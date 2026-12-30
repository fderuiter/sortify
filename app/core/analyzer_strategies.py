"""Defines clustering strategies for grouping documents."""

import atexit
import contextvars
import functools
import heapq
import logging
import math
import multiprocessing
import os
import queue
import re
import sys
import threading
import time
import uuid
import weakref
from collections import Counter, defaultdict
from collections.abc import Callable
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import Any, Protocol, cast

from app.core.crypto import (
    EphemeralSessionCrypto,
    VectorBuffer,
    decrypt_ipc_payload,
    encrypt_ipc_payload,
    zero_vector_buffer,
)
from app.core.db_conn import DB_ERRORS
from app.core.domain_contracts import (
    CorpusPreFetchBatchModel,
    validate_corpus_prefetch_batch,
)
from app.core.exceptions import (
    CryptoError,
    OfflineModelLoadError,
    SemanticEmbeddingError,
    SortifyBaseError,
)
from app.core.path_utils import (
    _get_long_path_name,
    scrub_user_home_paths,
)
from app.core.text_utils import sanitize_text

_IPC_IO_ERRORS = (OSError, EOFError, ValueError, RuntimeError, CryptoError)
_MODEL_LOAD_ERRORS = (
    ImportError,
    OSError,
    RuntimeError,
    ValueError,
    TypeError,
    AttributeError,
    KeyError,
    MemoryError,
    OfflineModelLoadError,
    SemanticEmbeddingError,
    SortifyBaseError,
)
_VECTOR_COMPUTE_ERRORS = (
    ImportError,
    OSError,
    RuntimeError,
    ValueError,
    TypeError,
    KeyError,
    IndexError,
    AttributeError,
    ZeroDivisionError,
    ArithmeticError,
    MemoryError,
    SemanticEmbeddingError,
    SortifyBaseError,
    *DB_ERRORS,
)
_DB_QUERY_ERRORS = (
    *DB_ERRORS,
    CryptoError,
    OSError,
    RuntimeError,
    ValueError,
    TypeError,
    KeyError,
    IndexError,
    AttributeError,
)
_WORKER_TASK_ERRORS = (
    ImportError,
    OSError,
    EOFError,
    RuntimeError,
    ValueError,
    TypeError,
    KeyError,
    IndexError,
    AttributeError,
    LookupError,
    ArithmeticError,
    MemoryError,
    SortifyBaseError,
    *DB_ERRORS,
)


def is_debug_active() -> bool:
    """Check if debug mode is active via the DEBUG environment variable."""
    return os.environ.get("DEBUG", "").strip().lower() in ("1", "true", "yes", "on")


def is_prompt_dump_enabled() -> bool:
    """Check if prompt dumping is enabled (requires active debug mode and PROMPT_DUMP_FILE)."""
    return is_debug_active() and bool(os.environ.get("PROMPT_DUMP_FILE"))


ILLEGAL_DUMP_PATH_CHARS = set('<>?*|"\0')


def _get_canonical_windows_path(p: str | Path) -> str:
    """Normalize and resolve Win32 short 8.3 paths and drive letter casing for Windows path comparison."""
    path_str = str(p)
    if sys.platform == "win32" or os.name == "nt":
        try:
            p_obj = Path(p)
            tail_parts = []
            curr = p_obj
            while not curr.exists() and curr.parent != curr:
                tail_parts.append(curr.name)
                curr = curr.parent

            long_base = _get_long_path_name(str(curr))
            if long_base:
                expanded_base = Path(long_base)
                for part in reversed(tail_parts):
                    expanded_base = expanded_base / part
                path_str = str(expanded_base)
            else:
                path_str = str(p_obj)
        except (OSError, RuntimeError, ValueError) as exc:
            logging.debug(
                "Could not expand Windows canonical path for '%s': %s", p, exc
            )
    return os.path.normpath(path_str).lower()


def validate_prompt_dump_path(dump_file: str | None) -> Path:
    """Validate requested dump path to ensure it resolves strictly within the designated debug log directory.

    Parameters
    ----------
    dump_file : str
        Requested prompt dump target path or filename.

    Returns
    -------
    Path
        Resolved Path strictly inside the designated debug log directory.

    Raises
    ------
    ValueError
        If dump_file path contains relative traversal sequences ('..'), illegal characters,
        or resolves outside the designated debug log directory.
    """
    if not isinstance(dump_file, str) or not dump_file.strip():
        raise ValueError("Prompt dump target path must be a non-empty string.")

    if any(c in ILLEGAL_DUMP_PATH_CHARS for c in dump_file):
        raise ValueError(
            f"Invalid prompt dump path '{dump_file}': contains illegal characters."
        )

    # Check for relative directory traversal segments ('..')
    normalized_path = dump_file.replace("\\", "/")
    segments = [s for s in normalized_path.split("/") if s]
    if ".." in segments:
        raise ValueError(
            f"Invalid prompt dump path '{dump_file}': relative directory traversal ('..') is prohibited."
        )

    from app.config import get_debug_log_dir

    debug_dir = get_debug_log_dir().resolve()

    is_absolute = os.path.isabs(dump_file) or bool(
        re.match(r"^[a-zA-Z]:", normalized_path)
    )

    try:
        if is_absolute:
            target_path = Path(dump_file).resolve()
        else:
            target_path = (debug_dir / dump_file).resolve()
    except Exception as e:
        raise ValueError(
            f"Invalid prompt dump path '{dump_file}': failed to resolve path ({e})."
        ) from e

    try:
        target_path.relative_to(debug_dir)
    except ValueError:
        is_windows_subpath = False
        if sys.platform == "win32" or os.name == "nt":
            try:
                norm_target = _get_canonical_windows_path(target_path)
                norm_debug = _get_canonical_windows_path(debug_dir)
                common_path = os.path.normpath(
                    os.path.commonpath([norm_target, norm_debug])
                ).lower()
                is_windows_subpath = common_path == norm_debug
            except (OSError, ValueError, TypeError):
                is_windows_subpath = False
        if not is_windows_subpath:
            raise ValueError(
                f"Invalid prompt dump path '{dump_file}': target path resolves outside designated debug log directory '{debug_dir}'."
            )

    return target_path


def redact_sensitive_text(text: str) -> str:
    """Replace raw document extracts and historical snippets in prompt text with structural placeholders."""
    if not isinstance(text, str) or not text:
        return text

    def redact_target_doc(match: re.Match) -> str:
        prefix = match.group(1)
        content = match.group(2)
        suffix = match.group(3)
        if content.startswith("[REDACTED_"):
            return match.group(0)
        return f"{prefix}[REDACTED_DOCUMENT_TEXT: {len(content)} chars]{suffix}"

    def redact_hist_snippet(match: re.Match) -> str:
        prefix = match.group(1)
        content = match.group(2)
        suffix = match.group(3)
        if content.startswith("[REDACTED_"):
            return match.group(0)
        return f"{prefix}[REDACTED_HISTORICAL_SNIPPET: {len(content)} chars]{suffix}"

    # First redact target document text extracts (Documents: <text>\nFolder Name:)
    text = re.sub(
        r"(Documents:\s*)([\s\S]+?)(\nFolder Name:|$)",
        redact_target_doc,
        text,
    )

    # Next redact historical snippets (Document: <text>\nFolder Name:)
    text = re.sub(
        r"(Document:\s*)([\s\S]+?)(\nFolder Name:|$)",
        redact_hist_snippet,
        text,
    )

    return text


def _scrub_user_home_paths(text: str) -> str:
    """Replace all forms of the current user's home directory path with <USER_HOME>."""
    return scrub_user_home_paths(text)


def scrub_prompt_text(text: str) -> str:
    """Scrub user home directory paths and replace sensitive document text with placeholders prior to writing to disk."""
    if not isinstance(text, str) or not text:
        return text

    text = redact_sensitive_text(text)
    text = _scrub_user_home_paths(text)

    from app.core.text_utils import sanitize_secret_patterns

    text = sanitize_secret_patterns(text, replacement="[REDACTED_SECRET]")

    return text


def scrub_inference_prompt(text: str) -> str:
    """Sanitize PII, clinical PHI, secret patterns, and user home paths from prompt text before model execution without structural document redaction."""
    if not isinstance(text, str) or not text:
        return text if text is not None else ""

    text = _scrub_user_home_paths(text)

    from app.core.text_utils import scrub_pii_and_phi

    return scrub_pii_and_phi(text)


def get_decryption_executor():
    """Retrieve the central shared background worker pool instance for strategy decryption."""
    from app.core.shared_registry import SharedWorkerPool

    return SharedWorkerPool.get_instance()


class InMemoryDBMock:
    """In-memory database mock for querying pre-fetched model metadata in strategy evaluation."""

    def __init__(self, meta: dict | None = None):
        self._meta = meta or {}

    def get_model_metadata(self, key: str):
        """Retrieve model metadata value for key."""
        return self._meta.get(key)

    def set_model_metadata(self, key: str, value):
        """Store model metadata key-value pair."""
        self._meta[key] = value


class IsolatedStrategyMixin:
    """Mixin class to isolate execution parameters, target paths, and active document maps to the executing thread/context."""

    _THREAD_ISOLATED_ATTRIBUTES = {
        "stop_words",
        "max_folders",
        "max_depth",
        "max_features",
        "_error",
        "_vector_map",
        "db",
        "base_dir",
        "pre_fetched_corpus",
        "_use_numpy_fast_path",
        "_cancel_check",
        "_historical_tfidf_cache",
    }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        object.__setattr__(
            self,
            "_local_state_var",
            contextvars.ContextVar(f"state_{id(self)}", default={}),
        )

    def _get_local_state(self):
        if not hasattr(self, "_local_state_var"):
            object.__setattr__(
                self,
                "_local_state_var",
                contextvars.ContextVar(f"state_{id(self)}", default={}),
            )
        return self._local_state_var.get()

    def _set_local_state(self, state):
        if not hasattr(self, "_local_state_var"):
            object.__setattr__(
                self,
                "_local_state_var",
                contextvars.ContextVar(f"state_{id(self)}", default={}),
            )
        self._local_state_var.set(state)

    def __getattribute__(self, name):
        """Get attribute, routing thread-isolated variables to contextvars."""
        if name in object.__getattribute__(self, "_THREAD_ISOLATED_ATTRIBUTES"):
            state = object.__getattribute__(self, "_get_local_state")()
            if name in state:
                return state[name]
            try:
                return object.__getattribute__(self, name)
            except AttributeError:
                raise AttributeError(
                    f"'{type(self).__name__}' object has no attribute '{name}'"
                )
        return object.__getattribute__(self, name)

    def __setattr__(self, name, value):
        """Set attribute, routing thread-isolated variables to contextvars."""
        if name in getattr(self, "_THREAD_ISOLATED_ATTRIBUTES", set()):
            state = dict(self._get_local_state())
            state[name] = value
            self._set_local_state(state)
        else:
            object.__setattr__(self, name, value)

    def __delattr__(self, name):
        """Delete attribute, routing thread-isolated variables to contextvars."""
        if name in getattr(self, "_THREAD_ISOLATED_ATTRIBUTES", set()):
            state = dict(self._get_local_state())
            if name in state:
                del state[name]
                self._set_local_state(state)
            else:
                try:
                    object.__delattr__(self, name)
                except AttributeError:
                    raise AttributeError(
                        f"'{type(self).__name__}' object has no attribute '{name}'"
                    )
        else:
            object.__delattr__(self, name)

    def clear_isolated_state(self):
        """Clean up the thread-isolated context variables to prevent memory leaks."""
        self._set_local_state({})


def thread_isolated_execution(func):
    """Track execution depth and automatically clean up isolated state at the outermost call."""

    @functools.wraps(func)
    def wrapper(self, *args, **kwargs):

        if not hasattr(self, "_local_state_var"):
            object.__setattr__(
                self,
                "_local_state_var",
                contextvars.ContextVar(f"state_{id(self)}", default={}),
            )
        state = self._local_state_var.get()
        depth = state.get("_execution_depth", 0)

        state = dict(state)
        state["_execution_depth"] = depth + 1
        self._local_state_var.set(state)

        try:
            return func(self, *args, **kwargs)
        finally:
            state = dict(self._local_state_var.get())
            current_depth = state.get("_execution_depth", 1) - 1
            if current_depth <= 0:
                if threading.current_thread() is not threading.main_thread():
                    self._local_state_var.set({})
                else:
                    state["_execution_depth"] = 0
                    self._local_state_var.set(state)
            else:
                state["_execution_depth"] = current_depth
                self._local_state_var.set(state)

    return wrapper


LANGUAGE_CHAR_MAP = {
    "en": "a-zA-Z0-9",
    "de": "a-zA-Z0-9äöüÄÖÜß",
    "fr": "a-zA-Z0-9âàæçéèêëîïôœùûüÿÂÀÆÇÉÈÊËÎÏÔŒÙÛÜŸ",
    "es": "a-zA-Z0-9áéíóúüñÁÉÍÓÚÜÑ",
    "it": "a-zA-Z0-9àèéìíîòóùúÀÈÉÌÍÎÒÓÙÚ",
    "pt": "a-zA-Z0-9áâãàçéêíóôõúÁÂÃÀÇÉÊÍÓÔÕÚ",
    "ru": "a-zA-Z0-9а-яА-ЯёЁ",
    "uk": "a-zA-Z0-9а-яА-ЯёЁіІїЇєЄґҐ",
    "bg": "a-zA-Z0-9а-яА-ЯёЁ",
    "el": "a-zA-Z0-9α-ωΑ-ΩάέίόύώήΆΈΊΌΎΏΉϊϋΐΰ",
    "ch_sim": "a-zA-Z0-9\u4e00-\u9fff",
    "ch_tra": "a-zA-Z0-9\u4e00-\u9fff",
    "ja": "a-zA-Z0-9\u3040-\u309f\u30a0-\u30ff\u4e00-\u9fff",
    "ko": "a-zA-Z0-9\uac00-\ud7af",
}


def cooperative_join(target, timeout=1.0):
    """Join a thread or process blockingly with cooperative GIL yielding to ensure complete termination."""
    import time

    start_time = time.time()
    join_fn = getattr(target, "join", None)
    is_alive_fn = getattr(target, "is_alive", None)

    if join_fn and is_alive_fn:
        while is_alive_fn() and (time.time() - start_time < timeout):
            try:
                join_fn(timeout=0.05)
            except (OSError, RuntimeError, ValueError) as exc:
                logging.debug("Safe join interrupted for %r: %s", target, exc)
                break
            time.sleep(0.01)
    elif join_fn:
        with suppress(OSError, RuntimeError, ValueError):
            join_fn(timeout=timeout)


@contextmanager
def block_external_network():
    """Block outgoing non-localhost network traffic during naming generation."""
    from app.core.shared_registry import (
        block_external_network as _block_external_network,
    )

    with _block_external_network(reason="folder naming"):
        yield


_NON_TEXT_MEDIA_EXTS: frozenset[str] = frozenset(
    {
        ".png",
        ".jpg",
        ".jpeg",
        ".bmp",
        ".tiff",
        ".webp",
        ".mp3",
        ".wav",
        ".m4a",
    }
)


def _is_supported_text_filepath(filepath: str, registry_obj: Any = None) -> bool:
    """Return True if ``filepath`` has a supported non-media text extension."""
    if not filepath:
        return False
    dot_idx = filepath.rfind(".")
    ext = filepath[dot_idx:].lower() if dot_idx != -1 else ""
    if ext in _NON_TEXT_MEDIA_EXTS:
        return False
    if registry_obj is None:
        from app.core.extractor_strategies import registry as registry_obj
    return bool(registry_obj.is_supported(ext))


def _unpack_worker_ipc_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """Unpack and validate the decrypted worker IPC payload dictionary."""
    stop_words_data = payload.get("stop_words")
    if isinstance(stop_words_data, (list, tuple)):
        stop_words = set(stop_words_data)
    else:
        stop_words = stop_words_data or set()
    raw_corpus = payload.get("pre_fetched_corpus")
    pre_fetched_corpus = (
        validate_corpus_prefetch_batch(raw_corpus) if raw_corpus is not None else None
    )
    return {
        "filenames": payload["filenames"],
        "documents": payload["documents"],
        "max_folders": payload["max_folders"],
        "stop_words": stop_words,
        "max_depth": payload.get("max_depth", 5),
        "max_features": payload.get("max_features", 3),
        "pre_fetched_vectors": payload.get("pre_fetched_vectors"),
        "strategy_class_name": payload.get(
            "strategy_class_name", "RecursiveKMeansStrategy"
        ),
        "thread_limit": payload.get("thread_limit"),
        "has_model_path": payload.get("has_model_path", False),
        "worker_model_path": payload.get("model_path"),
        "pre_fetched_corpus": pre_fetched_corpus,
    }


def _send_worker_ipc_response(
    data: dict[str, Any],
    *,
    conn: Any = None,
    out_q: Any = None,
    key: bytes | str | None = None,
    suppress_send_errors: bool = False,
) -> None:
    """Send an encrypted or plaintext IPC response over a pipe connection or queue."""
    if conn is not None:
        if suppress_send_errors:
            try:
                if key is not None:
                    conn.send_bytes(encrypt_ipc_payload(data, key))
                else:
                    conn.send(data)
            except _IPC_IO_ERRORS as exc:
                logging.debug("Failed sending worker IPC response: %s", exc)
        elif key is not None:
            conn.send_bytes(encrypt_ipc_payload(data, key))
        else:
            conn.send(data)
        with suppress(OSError, EOFError, ValueError, RuntimeError):
            conn.close()
    elif key is not None and out_q is not None:
        out_q.put(encrypt_ipc_payload(data, key))
    elif out_q is not None:
        out_q.put(data)


_DEFAULT_CLUSTERING_WORKER_IDLE_TIMEOUT = 60.0
_DEFAULT_CLUSTERING_WORKER_MAX_REQUESTS = 100
_WORKER_GRACEFUL_SHUTDOWN_TIMEOUT = 2.0
_WORKER_CANCEL_JOIN_TIMEOUT = 2.0
_ACTIVE_CONTROLLERS_LOCK = threading.Lock()
_ACTIVE_WORKER_CONTROLLERS: weakref.WeakSet["_PersistentClusteringWorkerController"] = (
    weakref.WeakSet()
)


def _configure_worker_runtime(thread_limit: int | None) -> int:
    """Configure thread limits and low OS priority for a clustering worker process."""
    if thread_limit is None:
        try:
            from app.core.shared_registry import SharedModelRegistry

            thread_limit = SharedModelRegistry.get_instance().get_thread_limit()
        except (ImportError, RuntimeError, AttributeError, ValueError):
            thread_limit = 2

    limit_str = str(thread_limit)
    os.environ["OMP_NUM_THREADS"] = limit_str
    os.environ["MKL_NUM_THREADS"] = limit_str
    os.environ["OPENBLAS_NUM_THREADS"] = limit_str
    os.environ["VECLIB_MAXIMUM_THREADS"] = limit_str
    os.environ["NUMEXPR_NUM_THREADS"] = limit_str

    if "torch" in sys.modules:
        with suppress(RuntimeError, AttributeError, ValueError, TypeError):
            sys.modules["torch"].set_num_threads(thread_limit)

    with suppress(ImportError, OSError, RuntimeError, AttributeError):
        from app.core.semantic_embeddings import set_low_priority

        set_low_priority()

    return thread_limit


def _execute_worker_clustering_request(payload: dict[str, Any]) -> dict[str, Any]:
    """Execute one decrypted clustering request and zero all temporary vector buffers."""
    strategy = None
    vector_buffers: list[VectorBuffer | None] = []
    pre_fetched_corpus = None
    strategy_class_name = "RecursiveKMeansStrategy"
    try:
        unpacked = _unpack_worker_ipc_payload(payload)
        filenames = unpacked["filenames"]
        documents = unpacked["documents"]
        max_folders = unpacked["max_folders"]
        stop_words = unpacked["stop_words"]
        max_depth = unpacked["max_depth"]
        max_features = unpacked["max_features"]
        pre_fetched_vectors = unpacked["pre_fetched_vectors"]
        strategy_class_name = unpacked["strategy_class_name"]
        has_model_path = unpacked["has_model_path"]
        worker_model_path = unpacked["worker_model_path"]
        pre_fetched_corpus = unpacked["pre_fetched_corpus"]

        strategy_cls = globals().get(strategy_class_name)
        if strategy_cls is not None:
            strategy = strategy_cls()
        else:
            strategy = RecursiveKMeansStrategy()

        # Prevent DB access in child process
        strategy.db = None
        strategy.base_dir = None
        strategy.pre_fetched_corpus = pre_fetched_corpus
        if has_model_path:
            strategy.model_path = worker_model_path

        strategy.stop_words = cast(set, stop_words)
        strategy.max_folders = cast(int, max_folders)
        strategy.max_depth = max_depth
        strategy.max_features = max_features
        strategy._error = 0.0

        if pre_fetched_vectors is not None:
            vector_buffers = [
                VectorBuffer(v) if v is not None else None for v in pre_fetched_vectors
            ]
            strategy._vector_map = dict(zip(filenames, vector_buffers))
        else:
            strategy._vector_map = {}

        if isinstance(strategy, RecursiveKMeansStrategy):
            strategy._term_count_index = _DocumentTermCountIndex.build(
                cast(list, documents),
                stop_words=strategy.stop_words,
            )
            strategy._historical_tfidf_cache = {}

        plan = strategy._cluster_recursive(
            filenames,
            cast(list, documents),
            depth=1,
        )

        return {
            "status": "success",
            "plan": plan,
            "error": strategy._error,
            "is_degraded": getattr(strategy, "is_degraded", False),
            "degradation_state": getattr(strategy, "degradation_state", "HEALTHY"),
            "degradation_reason": getattr(strategy, "degradation_reason", None),
            "suggested_recovery_action": getattr(
                strategy, "suggested_recovery_action", None
            ),
        }
    finally:
        with suppress(OSError, RuntimeError, ValueError, TypeError, AttributeError):
            zero_vector_buffer(vector_buffers)
        vector_buffers = []
        if strategy is not None:
            with suppress(OSError, RuntimeError, ValueError, TypeError, AttributeError):
                term_count_index = getattr(strategy, "_term_count_index", None)
                if term_count_index is not None:
                    term_count_index.clear()
                    strategy._term_count_index = None
                historical_tfidf_cache = getattr(
                    strategy, "_historical_tfidf_cache", None
                )
                if isinstance(historical_tfidf_cache, dict):
                    historical_tfidf_cache.clear()
                strategy._historical_tfidf_cache = None
                strategy.pre_fetched_corpus = None
                if hasattr(strategy, "_vector_map") and strategy._vector_map:
                    zero_vector_buffer(strategy._vector_map)
                    strategy._vector_map.clear()
            if strategy_class_name != "RecursiveKMeansStrategy" and hasattr(
                strategy, "unload"
            ):
                with suppress(OSError, RuntimeError, ValueError, AttributeError):
                    cast(Any, strategy).unload()
        pre_fetched_corpus = None


def _run_persistent_worker_loop(
    conn: Any,
    transport_key: bytes | str,
    *,
    thread_limit: int | None = None,
    idle_timeout: float = _DEFAULT_CLUSTERING_WORKER_IDLE_TIMEOUT,
) -> None:
    """Run a persistent clustering worker loop processing sequential encrypted requests."""
    import traceback

    worker_poll_timeout = (
        max(float(idle_timeout) + 5.0, 1.0) if idle_timeout > 0 else None
    )
    try:
        _configure_worker_runtime(thread_limit)

        # Pre-import heavy math/ML modules once at worker startup so warm requests
        # skip repeated Python startup and import overhead.
        with suppress(ImportError):
            import numpy as _np  # noqa: F401
            from sklearn.cluster import MiniBatchKMeans as _MBK  # noqa: F401
            from sklearn.feature_extraction.text import TfidfVectorizer as _TFV  # noqa: F401

        while True:
            if worker_poll_timeout is not None and not conn.poll(worker_poll_timeout):
                break
            try:
                raw_envelope = conn.recv_bytes()
            except (EOFError, OSError):
                break

            request_key: bytes | str | None = None
            payload: dict[str, Any] | None = None
            try:
                envelope = decrypt_ipc_payload(raw_envelope, transport_key)
                if not isinstance(envelope, dict):
                    break
                op = envelope.get("op")
                if op == "shutdown":
                    break
                if op != "cluster":
                    continue

                request_key = envelope.get("request_key")
                if not request_key:
                    break

                raw_payload = conn.recv_bytes()
                payload = decrypt_ipc_payload(raw_payload, request_key)
                res_data = _execute_worker_clustering_request(payload)
                conn.send_bytes(encrypt_ipc_payload(res_data, request_key))
            except (EOFError, OSError):
                break
            except (ValueError, KeyError, TypeError, RuntimeError) as exc:
                logging.error(
                    f"Error inside persistent clustering worker: {exc}\n"
                    f"{traceback.format_exc()}"
                )
                if request_key is not None:
                    with suppress(OSError, ValueError, RuntimeError):
                        conn.send_bytes(
                            encrypt_ipc_payload(
                                {"status": "error", "message": str(exc)},
                                request_key,
                            )
                        )
            finally:
                payload = None
                request_key = None
    finally:
        transport_key = b""
        with suppress(OSError, ValueError):
            conn.close()
        os._exit(0)


class _PersistentClusteringWorkerController:
    """Thread-safe lifecycle controller for a lazily spawned, idle-evicted clustering worker."""

    def __init__(
        self,
        *,
        idle_timeout: float = _DEFAULT_CLUSTERING_WORKER_IDLE_TIMEOUT,
        max_requests: int = _DEFAULT_CLUSTERING_WORKER_MAX_REQUESTS,
    ) -> None:
        self._lock = threading.Lock()
        self._idle_timeout = float(idle_timeout)
        self._max_requests = int(max_requests)
        self._process: Any = None
        self._parent_conn: Any = None
        self._transport_crypto: EphemeralSessionCrypto | None = None
        self._thread_limit: int | None = None
        self._request_count: int = 0
        self._request_seq: int = 0
        self._idle_timer: threading.Timer | None = None
        with _ACTIVE_CONTROLLERS_LOCK:
            _ACTIVE_WORKER_CONTROLLERS.add(self)

    @property
    def worker_pid(self) -> int | None:
        """Return the active child worker PID if alive, otherwise None."""
        with self._lock:
            if self._process is not None and self._process.is_alive():
                return self._process.pid
            return None

    def _cancel_idle_timer_locked(self) -> None:
        if self._idle_timer is not None:
            self._idle_timer.cancel()
            self._idle_timer = None

    def _schedule_idle_eviction_locked(self) -> None:
        self._cancel_idle_timer_locked()
        if self._idle_timeout <= 0 or self._process is None:
            return
        expected_seq = self._request_seq
        weak_self = weakref.ref(self)

        def _evict_callback() -> None:
            ctrl = weak_self()
            if ctrl is not None:
                ctrl._evict_if_idle(expected_seq)

        timer = threading.Timer(self._idle_timeout, _evict_callback)
        timer.daemon = True
        timer.start()
        self._idle_timer = timer

    def _evict_if_idle(self, expected_seq: int) -> None:
        with self._lock:
            if self._request_seq != expected_seq:
                return
            self._idle_timer = None
            self._stop_locked(graceful=True)

    def _spawn_locked(self, thread_limit: int | None) -> None:
        ctx = multiprocessing.get_context("spawn")
        parent_conn, child_conn = ctx.Pipe(duplex=True)
        transport_crypto = EphemeralSessionCrypto()
        worker_config = {
            "persistent": True,
            "thread_limit": thread_limit,
            "idle_timeout": self._idle_timeout,
        }
        process = ctx.Process(
            target=recursive_kmeans_worker_main,
            args=(child_conn, transport_crypto.session_key, worker_config),
        )
        try:
            process.start()
        except BaseException:
            transport_crypto.purge()
            with suppress(OSError, ValueError):
                parent_conn.close()
            with suppress(OSError, ValueError):
                child_conn.close()
            raise
        with suppress(OSError, ValueError):
            child_conn.close()

        self._process = process
        self._parent_conn = parent_conn
        self._transport_crypto = transport_crypto
        self._thread_limit = thread_limit
        self._request_count = 0

    def _stop_locked(self, *, graceful: bool) -> None:
        self._cancel_idle_timer_locked()
        process = self._process
        parent_conn = self._parent_conn
        transport_crypto = self._transport_crypto

        self._process = None
        self._parent_conn = None
        self._transport_crypto = None
        self._thread_limit = None
        self._request_count = 0

        if (
            graceful
            and process is not None
            and process.is_alive()
            and parent_conn is not None
            and transport_crypto is not None
            and transport_crypto.session_key is not None
        ):
            with suppress(OSError, ValueError, RuntimeError):
                parent_conn.send_bytes(
                    transport_crypto.encrypt_payload({"op": "shutdown"})
                )

        if transport_crypto is not None:
            with suppress(AttributeError, ValueError):
                transport_crypto.purge()

        if parent_conn is not None:
            with suppress(OSError, ValueError):
                parent_conn.close()

        if process is not None:
            if process.is_alive():
                if graceful:
                    cooperative_join(process, timeout=_WORKER_GRACEFUL_SHUTDOWN_TIMEOUT)
                if process.is_alive():
                    with suppress(OSError, ValueError):
                        process.terminate()
                    cooperative_join(process, timeout=_WORKER_CANCEL_JOIN_TIMEOUT)
                if process.is_alive():
                    with suppress(OSError, ValueError):
                        process.kill()
                    cooperative_join(process, timeout=0.2)
            else:
                with suppress(OSError, ValueError):
                    process.join(timeout=1.0)
            with suppress(OSError, ValueError):
                process.close()

    def stop(self) -> None:
        """Gracefully shut down the persistent worker if running."""
        with self._lock:
            self._request_seq += 1
            self._stop_locked(graceful=True)

    def execute(
        self,
        payload: dict[str, Any],
        *,
        thread_limit: int | None,
        cancel_check: Any = None,
        idle_timeout: float | None = None,
        max_requests: int | None = None,
    ) -> tuple[bool, dict[str, Any] | None]:
        """Run one encrypted clustering request on the persistent worker.

        Returns ``(cancelled, result_dict_or_none)``.
        """
        with self._lock:
            self._cancel_idle_timer_locked()
            self._request_seq += 1
            if idle_timeout is not None:
                self._idle_timeout = float(idle_timeout)
            if max_requests is not None:
                self._max_requests = int(max_requests)

            if cancel_check is not None and cancel_check():
                if self._process is not None and self._process.is_alive():
                    logging.info(
                        "Clustering cancellation requested. Terminating isolated child process..."
                    )
                    self._stop_locked(graceful=False)
                return True, None

            needs_restart = (
                self._process is None
                or not self._process.is_alive()
                or self._parent_conn is None
                or self._transport_crypto is None
                or self._thread_limit != thread_limit
            )
            reused_existing = not needs_restart
            if needs_restart:
                was_alive = self._process is not None and self._process.is_alive()
                self._stop_locked(graceful=was_alive)
                self._spawn_locked(thread_limit)

            for attempt in range(2):
                request_crypto = EphemeralSessionCrypto()
                raw_result: bytes | None = None
                try:
                    assert self._transport_crypto is not None
                    assert self._parent_conn is not None
                    assert self._process is not None
                    request_key = request_crypto.session_key
                    assert request_key is not None
                    control_frame = self._transport_crypto.encrypt_payload(
                        {
                            "op": "cluster",
                            "request_key": request_key.decode("ascii"),
                        }
                    )
                    encrypted_payload = request_crypto.encrypt_payload(payload)
                    self._parent_conn.send_bytes(control_frame)
                    self._parent_conn.send_bytes(encrypted_payload)

                    while True:
                        if cancel_check is not None and cancel_check():
                            logging.info(
                                "Clustering cancellation requested. Terminating isolated child process..."
                            )
                            self._stop_locked(graceful=False)
                            return True, None

                        if self._parent_conn.poll(0.01):
                            raw_result = self._parent_conn.recv_bytes()
                            break

                        if not self._process.is_alive():
                            if self._parent_conn.poll(0.05):
                                raw_result = self._parent_conn.recv_bytes()
                            break

                    if isinstance(raw_result, bytes):
                        try:
                            result = request_crypto.decrypt_payload(raw_result)
                        except (ValueError, RuntimeError) as exc:
                            logging.error(f"Failed to decrypt worker response: {exc}")
                            self._stop_locked(graceful=False)
                            return False, None
                    else:
                        self._stop_locked(graceful=False)
                        if reused_existing and attempt == 0:
                            reused_existing = False
                            self._spawn_locked(thread_limit)
                            continue
                        return False, None

                    if self._process is None or not self._process.is_alive():
                        self._stop_locked(graceful=False)
                    else:
                        self._request_count += 1
                        if (
                            self._max_requests > 0
                            and self._request_count >= self._max_requests
                        ):
                            self._stop_locked(graceful=True)
                        else:
                            self._schedule_idle_eviction_locked()

                    return False, result
                except (EOFError, OSError) as exc:
                    self._stop_locked(graceful=False)
                    if reused_existing and attempt == 0:
                        logging.warning(
                            f"Warm clustering worker disconnected ({exc}); respawning fresh worker."
                        )
                        reused_existing = False
                        self._spawn_locked(thread_limit)
                        continue
                    logging.error(
                        f"Error communicating with clustering child process: {exc}"
                    )
                    return False, None
                except (ValueError, RuntimeError) as exc:
                    logging.error(
                        f"Error communicating with clustering child process: {exc}"
                    )
                    self._stop_locked(graceful=False)
                    return False, None
                finally:
                    request_crypto.purge()

            return False, None

    def __del__(self) -> None:
        with suppress(OSError, RuntimeError, ValueError, TypeError, AttributeError):
            self.stop()


def _shutdown_all_clustering_workers() -> None:
    """Shut down all active persistent clustering workers at interpreter exit."""
    with _ACTIVE_CONTROLLERS_LOCK:
        controllers = list(_ACTIVE_WORKER_CONTROLLERS)
    for controller in controllers:
        with suppress(OSError, RuntimeError, ValueError, AttributeError):
            controller.stop()


atexit.register(_shutdown_all_clustering_workers)


def recursive_kmeans_worker_main(
    filenames_or_input_queue,
    documents_or_output_queue=None,
    max_folders_or_key=None,
    stop_words=None,
    max_depth=5,
    max_features=3,
    pre_fetched_vectors=None,
    output_queue=None,
    strategy_class_name: str = "RecursiveKMeansStrategy",
    thread_limit: int | None = None,
    pre_fetched_corpus: CorpusPreFetchBatchModel | None = None,
    session_key: bytes | str | None = None,
):
    """Worker process main loop that handles core recursive KMeans mathematical clustering calculations."""
    is_pipe = hasattr(filenames_or_input_queue, "recv_bytes")
    if (
        is_pipe
        and isinstance(max_folders_or_key, dict)
        and max_folders_or_key.get("persistent")
    ):
        transport_key = (
            documents_or_output_queue if session_key is None else session_key
        )
        _run_persistent_worker_loop(
            filenames_or_input_queue,
            cast("bytes | str", transport_key),
            thread_limit=max_folders_or_key.get("thread_limit", thread_limit),
            idle_timeout=float(
                max_folders_or_key.get(
                    "idle_timeout", _DEFAULT_CLUSTERING_WORKER_IDLE_TIMEOUT
                )
            ),
        )
        return

    is_ipc = is_pipe or hasattr(filenames_or_input_queue, "get")

    out_q = None
    conn = None
    key = None
    payload: dict[str, Any] | None = None

    try:
        if is_pipe:
            conn = filenames_or_input_queue
            key = documents_or_output_queue if session_key is None else session_key
            try:
                raw_encrypted = conn.recv_bytes()
                payload = decrypt_ipc_payload(raw_encrypted, cast("bytes | str", key))
            except _IPC_IO_ERRORS as e:
                err_data = {
                    "status": "error",
                    "message": f"Failed receiving IPC payload: {e}",
                }
                _send_worker_ipc_response(
                    err_data, conn=conn, key=key, suppress_send_errors=True
                )
                if is_ipc or is_pipe:
                    os._exit(0)
                return
        elif is_ipc:
            input_q = filenames_or_input_queue
            out_q = documents_or_output_queue
            key = max_folders_or_key if session_key is None else session_key
            raw_encrypted = input_q.get()
            payload = decrypt_ipc_payload(raw_encrypted, cast("bytes | str", key))
        else:
            out_q = output_queue
            key = session_key
            payload = {
                "filenames": filenames_or_input_queue,
                "documents": documents_or_output_queue,
                "max_folders": max_folders_or_key,
                "stop_words": stop_words,
                "max_depth": max_depth,
                "max_features": max_features,
                "pre_fetched_vectors": pre_fetched_vectors,
                "strategy_class_name": strategy_class_name,
                "thread_limit": thread_limit,
                "has_model_path": False,
                "model_path": None,
                "pre_fetched_corpus": pre_fetched_corpus,
            }

        _configure_worker_runtime(payload.get("thread_limit"))
        res_data = _execute_worker_clustering_request(payload)
        _send_worker_ipc_response(
            res_data,
            conn=conn,
            out_q=out_q,
            key=key,
            suppress_send_errors=False,
        )
    except _WORKER_TASK_ERRORS as e:
        import traceback

        logging.error(
            f"Error inside clustering child process: {e}\n{traceback.format_exc()}"
        )
        err_data = {"status": "error", "message": str(e)}
        _send_worker_ipc_response(
            err_data,
            conn=conn,
            out_q=out_q,
            key=key,
            suppress_send_errors=True,
        )
    finally:
        payload = None
        pre_fetched_corpus = None
        key = None
        if out_q is not None:
            try:
                out_q.close()
                out_q.join_thread()
            except (OSError, RuntimeError, ValueError) as exc:
                logging.debug("Failed closing clustering worker output queue: %s", exc)
        if is_ipc or is_pipe:
            os._exit(0)


class ClusteringStrategy(Protocol):
    """Protocol for defining document clustering strategies."""

    def generate_plan(
        self,
        filenames: list[str],
        documents: list[str],
        max_folders: int,
        stop_words: set,
        max_depth: int = 5,
        max_features: int = 3,
        pre_fetched_vectors: list[list[float] | None] | None = None,
        cancel_check=None,
        pre_fetched_corpus: CorpusPreFetchBatchModel | None = None,
    ) -> tuple[dict, float]:
        """Return the clustering plan and the total reconstruction error."""
        ...


_DEFAULT_INLINE_FAST_PATH_MAX_DOCS = 2000
_NUMPY_TFIDF_TOKEN_RE = re.compile(r"(?u)\b\w\w+\b")


class _InlineClusteringCancelled(Exception):
    """Internal control-flow signal raised when inline clustering is cancelled."""


class _DocumentTermCountIndex:
    """Per-run sanitized document term-count index for local-subset TF-IDF scoring."""

    __slots__ = (
        "vocab",
        "doc_term_items",
        "is_status_doc",
        "has_nonempty_text",
        "_doc_id_to_index",
        "_doc_text_to_index",
        "_scored_subset_cache",
    )

    def __init__(
        self,
        vocab: list[str],
        doc_term_items: list[tuple[tuple[int, int], ...]],
        is_status_doc: list[bool],
        has_nonempty_text: list[bool],
        doc_id_to_index: dict[int, int],
        doc_text_to_index: dict[str, int],
    ) -> None:
        self.vocab = vocab
        self.doc_term_items = doc_term_items
        self.is_status_doc = is_status_doc
        self.has_nonempty_text = has_nonempty_text
        self._doc_id_to_index = doc_id_to_index
        self._doc_text_to_index = doc_text_to_index
        self._scored_subset_cache: dict[
            tuple[tuple[int, ...], bool, int | None],
            tuple[list[str], list[str]],
        ] = {}

    @classmethod
    def build(
        cls,
        documents: list[Any],
        *,
        stop_words: set | list[str] | tuple[str, ...] | None = None,
        cancel_check: Callable[[], bool] | None = None,
    ) -> "_DocumentTermCountIndex":
        """Sanitize and tokenize each unique document once into a shared term-count index."""
        stop_set = (
            frozenset(str(word).lower() for word in stop_words)
            if stop_words
            else frozenset()
        )

        doc_raw_counts: list[Counter[str]] = []
        is_status_doc: list[bool] = []
        has_nonempty_text: list[bool] = []
        doc_id_to_index: dict[int, int] = {}
        doc_text_to_index: dict[str, int] = {}
        all_terms: set[str] = set()

        for doc_idx, doc in enumerate(documents):
            if cancel_check is not None and (doc_idx & 63) == 0 and cancel_check():
                raise _InlineClusteringCancelled()

            doc_key = doc if isinstance(doc, str) else (str(doc) if doc else "")
            existing_idx = doc_text_to_index.get(doc_key)
            if existing_idx is not None:
                doc_id_to_index[id(doc)] = existing_idx
                doc_raw_counts.append(doc_raw_counts[existing_idx])
                is_status_doc.append(is_status_doc[existing_idx])
                has_nonempty_text.append(has_nonempty_text[existing_idx])
                continue

            doc_text_to_index[doc_key] = doc_idx
            doc_id_to_index[id(doc)] = doc_idx
            status_flag = bool(doc) and doc_key.startswith("[STATUS:")
            sanitized = sanitize_text(doc_key) if doc_key else ""
            nonempty_flag = bool(sanitized.strip())

            if sanitized:
                tokens = [
                    tok
                    for tok in _NUMPY_TFIDF_TOKEN_RE.findall(sanitized.lower())
                    if tok not in stop_set
                ]
                counts = Counter(tokens)
                if counts:
                    all_terms.update(counts.keys())
            else:
                counts = Counter()

            doc_raw_counts.append(counts)
            is_status_doc.append(status_flag)
            has_nonempty_text.append(nonempty_flag)

        vocab = sorted(all_terms)
        term_to_id = {term: idx for idx, term in enumerate(vocab)}

        # Map each unique Counter once to sorted (term_id, count) tuples.
        encoded_by_counter_id: dict[int, tuple[tuple[int, int], ...]] = {}
        doc_term_items: list[tuple[tuple[int, int], ...]] = []
        for doc_idx, counts in enumerate(doc_raw_counts):
            if cancel_check is not None and (doc_idx & 63) == 0 and cancel_check():
                raise _InlineClusteringCancelled()
            cid = id(counts)
            encoded = encoded_by_counter_id.get(cid)
            if encoded is None:
                encoded = tuple(
                    sorted((term_to_id[term], count) for term, count in counts.items())
                )
                encoded_by_counter_id[cid] = encoded
            doc_term_items.append(encoded)

        return cls(
            vocab=vocab,
            doc_term_items=doc_term_items,
            is_status_doc=is_status_doc,
            has_nonempty_text=has_nonempty_text,
            doc_id_to_index=doc_id_to_index,
            doc_text_to_index=doc_text_to_index,
        )

    def resolve_doc_indices(self, documents: list[Any]) -> list[int] | None:
        """Resolve a document list to canonical indices in this index, or None on miss."""
        id_map = self._doc_id_to_index
        text_map = self._doc_text_to_index
        indices: list[int] = []
        for doc in documents:
            idx = id_map.get(id(doc))
            if idx is None:
                doc_key = doc if isinstance(doc, str) else (str(doc) if doc else "")
                idx = text_map.get(doc_key)
                if idx is None:
                    return None
            indices.append(idx)
        return indices

    def _select_subset_features(
        self,
        doc_indices: list[int],
        *,
        max_features: int | None,
        skip_status_docs: bool,
        cancel_check: Callable[[], bool] | None,
    ) -> tuple[list[int], dict[int, int], Any]:
        """Aggregate subset term counts, select features, and compute smooth IDF."""
        import numpy as np

        corpus_counts: dict[int, int] = {}
        doc_freq: dict[int, int] = {}
        term_items_all = self.doc_term_items
        status_flags = self.is_status_doc

        for pos, doc_idx in enumerate(doc_indices):
            if cancel_check is not None and (pos & 63) == 0 and cancel_check():
                raise _InlineClusteringCancelled()
            if skip_status_docs and status_flags[doc_idx]:
                continue
            for tid, count in term_items_all[doc_idx]:
                corpus_counts[tid] = corpus_counts.get(tid, 0) + count
                doc_freq[tid] = doc_freq.get(tid, 0) + 1

        if not corpus_counts:
            return [], {}, np.empty(0, dtype=np.float64)

        if (
            max_features is not None
            and max_features > 0
            and len(corpus_counts) > max_features
        ):
            top_items = heapq.nsmallest(
                max_features,
                corpus_counts.items(),
                key=lambda item: (-item[1], item[0]),
            )
            selected_tids = sorted(tid for tid, _ in top_items)
        else:
            selected_tids = sorted(corpus_counts.keys())

        col_map = {tid: col_idx for col_idx, tid in enumerate(selected_tids)}
        n_docs = len(doc_indices)
        df = np.array([float(doc_freq[tid]) for tid in selected_tids], dtype=np.float64)
        idf = np.log((1.0 + n_docs) / (1.0 + df)) + 1.0
        return selected_tids, col_map, idf

    def build_subset_tfidf_matrix(
        self,
        doc_indices: list[int],
        *,
        max_features: int | None = 1000,
        sparse: bool = False,
        cancel_check: Callable[[], bool] | None = None,
    ) -> tuple[Any, list[str]]:
        """Build an L2-normalized local-subset smooth TF-IDF matrix from indexed rows."""
        import numpy as np

        selected_tids, col_map, idf = self._select_subset_features(
            doc_indices,
            max_features=max_features,
            skip_status_docs=False,
            cancel_check=cancel_check,
        )
        if not selected_tids:
            raise ValueError(
                "empty vocabulary; perhaps the documents only contain stop words"
            )

        feature_names = [self.vocab[tid] for tid in selected_tids]
        n_docs = len(doc_indices)
        n_features = len(selected_tids)
        term_items_all = self.doc_term_items

        if sparse:
            from scipy.sparse import csr_matrix

            data: list[float] = []
            indices: list[int] = []
            indptr: list[int] = [0]
            idf_list = idf.tolist()

            for row_idx, doc_idx in enumerate(doc_indices):
                if cancel_check is not None and (row_idx & 63) == 0 and cancel_check():
                    raise _InlineClusteringCancelled()
                row_cols: list[int] = []
                row_vals: list[float] = []
                norm_sq = 0.0
                for tid, count in term_items_all[doc_idx]:
                    col_idx = col_map.get(tid)
                    if col_idx is not None:
                        val = float(count) * idf_list[col_idx]
                        row_cols.append(col_idx)
                        row_vals.append(val)
                        norm_sq += val * val
                if norm_sq > 0.0:
                    inv_norm = 1.0 / math.sqrt(norm_sq)
                    indices.extend(row_cols)
                    data.extend(v * inv_norm for v in row_vals)
                indptr.append(len(data))

            matrix = csr_matrix(
                (
                    np.asarray(data, dtype=np.float64),
                    np.asarray(indices, dtype=np.int32),
                    np.asarray(indptr, dtype=np.int32),
                ),
                shape=(n_docs, n_features),
                dtype=np.float64,
            )
            return matrix, feature_names

        tf = np.zeros((n_docs, n_features), dtype=np.float64)
        for row_idx, doc_idx in enumerate(doc_indices):
            if cancel_check is not None and (row_idx & 63) == 0 and cancel_check():
                raise _InlineClusteringCancelled()
            for tid, count in term_items_all[doc_idx]:
                col_idx = col_map.get(tid)
                if col_idx is not None:
                    tf[row_idx, col_idx] = float(count)

        tfidf = tf * idf
        norms = np.linalg.norm(tfidf, axis=1, keepdims=True)
        nonzero = norms > 0.0
        tfidf = np.where(nonzero, tfidf / np.where(nonzero, norms, 1.0), 0.0)
        return tfidf, feature_names

    def score_subset_terms(
        self,
        doc_indices: list[int],
        *,
        max_features: int | None,
        top_n: int,
        skip_status_docs: bool = False,
        require_positive_score: bool = False,
        cancel_check: Callable[[], bool] | None = None,
    ) -> list[str]:
        """Compute ranked local-subset TF-IDF terms with per-subset result caching."""
        if not doc_indices:
            return []

        has_status_in_subset = any(self.is_status_doc[idx] for idx in doc_indices)
        effective_skip_status = skip_status_docs and has_status_in_subset

        if skip_status_docs and not any(
            not self.is_status_doc[idx] and self.has_nonempty_text[idx]
            for idx in doc_indices
        ):
            return []

        cache_key = (tuple(doc_indices), effective_skip_status, max_features)
        cached = self._scored_subset_cache.get(cache_key)
        if cached is not None:
            all_ranked, positive_ranked = cached
            return (positive_ranked if require_positive_score else all_ranked)[:top_n]

        import numpy as np

        selected_tids, col_map, idf = self._select_subset_features(
            doc_indices,
            max_features=max_features,
            skip_status_docs=effective_skip_status,
            cancel_check=cancel_check,
        )
        if not selected_tids:
            self._scored_subset_cache[cache_key] = ([], [])
            return []

        n_features = len(selected_tids)
        scores = np.zeros(n_features, dtype=np.float64)
        idf_list = idf.tolist()
        term_items_all = self.doc_term_items
        status_flags = self.is_status_doc

        for row_idx, doc_idx in enumerate(doc_indices):
            if cancel_check is not None and (row_idx & 63) == 0 and cancel_check():
                raise _InlineClusteringCancelled()
            if effective_skip_status and status_flags[doc_idx]:
                continue
            row_cols: list[int] = []
            row_vals: list[float] = []
            norm_sq = 0.0
            for tid, count in term_items_all[doc_idx]:
                col_idx = col_map.get(tid)
                if col_idx is not None:
                    val = float(count) * idf_list[col_idx]
                    row_cols.append(col_idx)
                    row_vals.append(val)
                    norm_sq += val * val
            if norm_sq > 0.0:
                inv_norm = 1.0 / math.sqrt(norm_sq)
                for col_idx, val in zip(row_cols, row_vals):
                    scores[col_idx] += val * inv_norm

        ranked_indices = scores.argsort()[::-1]
        vocab = self.vocab
        all_ranked = [vocab[selected_tids[int(i)]] for i in ranked_indices]
        positive_ranked = [
            vocab[selected_tids[int(i)]] for i in ranked_indices if scores[int(i)] > 0
        ]
        self._scored_subset_cache[cache_key] = (all_ranked, positive_ranked)
        return (positive_ranked if require_positive_score else all_ranked)[:top_n]

    def clear(self) -> None:
        """Release all per-run sanitized text, vocabulary, and term-count buffers."""
        self.vocab.clear()
        self.doc_term_items.clear()
        self.is_status_doc.clear()
        self.has_nonempty_text.clear()
        self._doc_id_to_index.clear()
        self._doc_text_to_index.clear()
        self._scored_subset_cache.clear()


def _numpy_tfidf_fit_transform(
    documents: list[str],
    *,
    stop_words: set | list[str] | tuple[str, ...] | None = None,
    max_features: int | None = None,
    cancel_check: Callable[[], bool] | None = None,
) -> tuple[Any, list[str]]:
    """Compute L2-normalized smooth TF-IDF matrix using only stdlib and NumPy."""
    import numpy as np

    stop_set = (
        frozenset(str(word).lower() for word in stop_words)
        if stop_words
        else frozenset()
    )

    doc_term_counts: list[Counter[str]] = []
    corpus_counts: Counter[str] = Counter()
    doc_freq: Counter[str] = Counter()

    for doc_idx, doc in enumerate(documents):
        if cancel_check is not None and (doc_idx & 63) == 0 and cancel_check():
            raise _InlineClusteringCancelled()
        text = str(doc).lower() if doc else ""
        tokens = [
            tok for tok in _NUMPY_TFIDF_TOKEN_RE.findall(text) if tok not in stop_set
        ]
        counts = Counter(tokens)
        doc_term_counts.append(counts)
        if counts:
            corpus_counts.update(counts)
            doc_freq.update(counts.keys())

    if not corpus_counts:
        raise ValueError(
            "empty vocabulary; perhaps the documents only contain stop words"
        )

    if (
        max_features is not None
        and max_features > 0
        and len(corpus_counts) > max_features
    ):
        top_terms = sorted(
            corpus_counts.items(),
            key=lambda item: (-item[1], item[0]),
        )[:max_features]
        feature_names = sorted(term for term, _ in top_terms)
    else:
        feature_names = sorted(corpus_counts.keys())

    vocab_index = {term: idx for idx, term in enumerate(feature_names)}
    n_docs = len(documents)
    n_features = len(feature_names)

    tf = np.zeros((n_docs, n_features), dtype=np.float64)
    for row_idx, counts in enumerate(doc_term_counts):
        if cancel_check is not None and (row_idx & 63) == 0 and cancel_check():
            raise _InlineClusteringCancelled()
        for term, count in counts.items():
            col_idx = vocab_index.get(term)
            if col_idx is not None:
                tf[row_idx, col_idx] = float(count)

    df = np.array([float(doc_freq[term]) for term in feature_names], dtype=np.float64)
    idf = np.log((1.0 + n_docs) / (1.0 + df)) + 1.0
    tfidf = tf * idf

    norms = np.linalg.norm(tfidf, axis=1, keepdims=True)
    nonzero = norms > 0.0
    tfidf = np.where(nonzero, tfidf / np.where(nonzero, norms, 1.0), 0.0)
    return tfidf, feature_names


def _numpy_kmeans_fit_predict(
    X: Any,
    n_clusters: int,
    *,
    random_state: int = 42,
    max_iter: int = 100,
    n_init: int = 3,
    tol: float = 1e-4,
    cancel_check: Callable[[], bool] | None = None,
) -> tuple[Any, float]:
    """Deterministic pure-NumPy KMeans++ initialization and Lloyd iterations."""
    import numpy as np

    data = np.asarray(X, dtype=np.float64)
    n_samples, n_features = data.shape
    k = max(1, min(int(n_clusters), n_samples))

    rng = np.random.default_rng(random_state)
    x_sq = np.sum(data * data, axis=1, keepdims=True)

    best_labels: Any = None
    best_inertia = float("inf")

    for _ in range(max(1, n_init)):
        if cancel_check is not None and cancel_check():
            raise _InlineClusteringCancelled()

        centers = np.empty((k, n_features), dtype=np.float64)
        first_idx = int(rng.integers(0, n_samples))
        centers[0] = data[first_idx]
        closest_dist_sq = np.sum((data - centers[0]) ** 2, axis=1)

        for c_idx in range(1, k):
            if cancel_check is not None and cancel_check():
                raise _InlineClusteringCancelled()
            total_dist = float(np.sum(closest_dist_sq))
            if total_dist <= 1e-12:
                next_idx = int(rng.integers(0, n_samples))
            else:
                cumulative = np.cumsum(closest_dist_sq / total_dist)
                next_idx = int(
                    min(
                        int(np.searchsorted(cumulative, float(rng.random()))),
                        n_samples - 1,
                    )
                )
            centers[c_idx] = data[next_idx]
            new_dist_sq = np.sum((data - centers[c_idx]) ** 2, axis=1)
            closest_dist_sq = np.minimum(closest_dist_sq, new_dist_sq)

        labels = np.zeros(n_samples, dtype=np.int64)
        for _iter in range(max_iter):
            if cancel_check is not None and cancel_check():
                raise _InlineClusteringCancelled()
            c_sq = np.sum(centers * centers, axis=1)[np.newaxis, :]
            dists_sq = np.maximum(x_sq + c_sq - 2.0 * (data @ centers.T), 0.0)
            labels = np.argmin(dists_sq, axis=1)

            new_centers = centers.copy()
            for c_idx in range(k):
                mask = labels == c_idx
                if np.any(mask):
                    new_centers[c_idx] = np.mean(data[mask], axis=0)

            shift = float(np.sum((new_centers - centers) ** 2))
            centers = new_centers
            if shift <= tol:
                break

        c_sq = np.sum(centers * centers, axis=1)[np.newaxis, :]
        final_dists_sq = np.maximum(x_sq + c_sq - 2.0 * (data @ centers.T), 0.0)
        labels = np.argmin(final_dists_sq, axis=1)
        inertia = float(np.sum(final_dists_sq[np.arange(n_samples), labels]))

        if inertia < best_inertia:
            best_inertia = inertia
            best_labels = labels

    return best_labels, best_inertia


class RecursiveKMeansStrategy(IsolatedStrategyMixin):
    """Strategy that uses recursive KMeans to cluster documents."""

    # Clustering runs in a spawned child process so a cancel can kill it and
    # its memory is reclaimed. Set False to cluster in this process instead.
    run_in_subprocess: bool = True
    inline_fast_path_max_docs: int = _DEFAULT_INLINE_FAST_PATH_MAX_DOCS
    worker_idle_timeout: float = _DEFAULT_CLUSTERING_WORKER_IDLE_TIMEOUT
    worker_max_requests: int = _DEFAULT_CLUSTERING_WORKER_MAX_REQUESTS

    def _should_use_inline_numpy_fast_path(
        self,
        documents: list[str],
        pre_fetched_vectors: list[list[float] | None] | None,
    ) -> bool:
        """Return True when a small lexical-only batch can run inline with pure NumPy."""
        return (
            type(self) is RecursiveKMeansStrategy
            and pre_fetched_vectors is None
            and len(documents) <= self.inline_fast_path_max_docs
        )

    def _get_worker_controller(self) -> _PersistentClusteringWorkerController:
        """Lazily initialize and return the persistent clustering worker controller."""
        controller = getattr(self, "_worker_controller", None)
        if controller is None:
            init_lock = getattr(self, "_worker_controller_init_lock", None)
            if init_lock is None:
                init_lock = threading.Lock()
                object.__setattr__(self, "_worker_controller_init_lock", init_lock)
            with init_lock:
                controller = getattr(self, "_worker_controller", None)
                if controller is None:
                    controller = _PersistentClusteringWorkerController(
                        idle_timeout=self.worker_idle_timeout,
                        max_requests=self.worker_max_requests,
                    )
                    object.__setattr__(self, "_worker_controller", controller)
        return controller

    def unload(self) -> None:
        """Shut down the persistent clustering worker process if active."""
        controller = getattr(self, "_worker_controller", None)
        if controller is not None:
            controller.stop()

    def _generate_plan_inline(
        self,
        filenames: list[str],
        documents: list[str],
        max_folders: int,
        stop_words: set,
        max_depth: int = 5,
        max_features: int = 3,
        pre_fetched_vectors: list[list[float] | None] | None = None,
        cancel_check=None,
        use_numpy_fast_path: bool | None = None,
    ) -> tuple[dict, float]:
        """Original inline implementation of clustering."""
        self.stop_words = stop_words
        self.max_folders = max_folders
        self.max_depth = max_depth
        self.max_features = max_features
        self._error = 0.0
        self._cancel_check = cancel_check
        self._use_numpy_fast_path = (
            self._should_use_inline_numpy_fast_path(documents, pre_fetched_vectors)
            if use_numpy_fast_path is None
            else bool(use_numpy_fast_path)
        )

        if cancel_check is not None and cancel_check():
            self._cancel_check = None
            self._use_numpy_fast_path = False
            return {}, 0.0

        vector_buffers = []
        if pre_fetched_vectors is not None:
            vector_buffers = [
                VectorBuffer(v) if v is not None else None for v in pre_fetched_vectors
            ]
            self._vector_map = dict(zip(filenames, vector_buffers))
        else:
            self._vector_map = {}

        try:
            from app.core.analyzer import SortingPlan, _validate_sorting_plan_nodes

            self._term_count_index = _DocumentTermCountIndex.build(
                documents,
                stop_words=self.stop_words,
                cancel_check=cancel_check,
            )
            self._historical_tfidf_cache = {}
            plan = self._cluster_recursive(
                filenames,
                documents,
                depth=1,
            )
            validated_plan = _validate_sorting_plan_nodes(plan)
            return SortingPlan(plan=validated_plan), self._error
        except _InlineClusteringCancelled:
            return {}, 0.0
        finally:
            term_count_index = getattr(self, "_term_count_index", None)
            if term_count_index is not None:
                term_count_index.clear()
            self._term_count_index = None
            historical_tfidf_cache = getattr(self, "_historical_tfidf_cache", None)
            if isinstance(historical_tfidf_cache, dict):
                historical_tfidf_cache.clear()
            self._historical_tfidf_cache = None
            self._cancel_check = None
            self._use_numpy_fast_path = False
            zero_vector_buffer(vector_buffers)
            if getattr(self, "_vector_map", None):
                zero_vector_buffer(self._vector_map)
                self._vector_map.clear()

    @thread_isolated_execution
    def generate_plan(
        self,
        filenames: list[str],
        documents: list[str],
        max_folders: int,
        stop_words: set,
        max_depth: int = 5,
        max_features: int = 3,
        pre_fetched_vectors: list[list[float] | None] | None = None,
        cancel_check=None,
        pre_fetched_corpus: CorpusPreFetchBatchModel | None = None,
    ) -> tuple[dict, float]:
        """Return a hierarchical clustering plan and error using KMeans by delegating to a separate child process."""
        self.stop_words = stop_words
        self.max_folders = max_folders
        self.max_depth = max_depth
        self.max_features = max_features
        self._error = 0.0
        self.pre_fetched_corpus = pre_fetched_corpus

        vector_buffers = []
        if pre_fetched_vectors is not None:
            vector_buffers = [
                VectorBuffer(v) if v is not None else None for v in pre_fetched_vectors
            ]
            self._vector_map = dict(zip(filenames, vector_buffers))
        else:
            self._vector_map = {}

        try:
            use_numpy_fast_path = self._should_use_inline_numpy_fast_path(
                documents, pre_fetched_vectors
            )
            if not self.run_in_subprocess or use_numpy_fast_path:
                return self._generate_plan_inline(
                    filenames,
                    documents,
                    max_folders,
                    stop_words,
                    max_depth,
                    max_features,
                    pre_fetched_vectors,
                    cancel_check=cancel_check,
                    use_numpy_fast_path=use_numpy_fast_path,
                )

            # Retrieve the thread limit from the parent process global registry
            try:
                from app.core.shared_registry import SharedModelRegistry

                parent_thread_limit = (
                    SharedModelRegistry.get_instance().get_thread_limit()
                )
            except (ImportError, RuntimeError, AttributeError, ValueError):
                parent_thread_limit = None

            strategy_class_name = self.__class__.__name__

            payload = {
                "filenames": filenames,
                "documents": documents,
                "max_folders": max_folders,
                "stop_words": list(stop_words)
                if isinstance(stop_words, set)
                else stop_words,
                "max_depth": max_depth,
                "max_features": max_features,
                "pre_fetched_vectors": [
                    vb.to_list() if vb else None for vb in vector_buffers
                ]
                if vector_buffers
                else None,
                "strategy_class_name": strategy_class_name,
                "thread_limit": parent_thread_limit,
                "pre_fetched_corpus": pre_fetched_corpus,
                "has_model_path": hasattr(self, "model_path"),
                "model_path": getattr(self, "model_path", None),
            }

            controller = self._get_worker_controller()
            try:
                cancelled, result = controller.execute(
                    payload,
                    thread_limit=parent_thread_limit,
                    cancel_check=cancel_check,
                    idle_timeout=self.worker_idle_timeout,
                    max_requests=self.worker_max_requests,
                )
            finally:
                zero_vector_buffer(vector_buffers)
                if getattr(self, "_vector_map", None):
                    zero_vector_buffer(self._vector_map)
                    self._vector_map.clear()

            if cancelled:
                return {}, 0.0

            if result is None:
                logging.warning(
                    "Clustering child process did not return any result. Falling back to inline execution."
                )
                return self._generate_plan_inline(
                    filenames,
                    documents,
                    max_folders,
                    stop_words,
                    max_depth,
                    max_features,
                    pre_fetched_vectors,
                    cancel_check=cancel_check,
                    use_numpy_fast_path=False,
                )

            if result and result.get("status") == "success":
                if result.get("is_degraded") or result.get("degradation_state") in (
                    "DEGRADED_FALLBACK",
                    "FAILED",
                ):
                    reason = (
                        result.get("degradation_reason")
                        or "Generative naming model degraded to rule-based fallback"
                    )
                    recovery = result.get("suggested_recovery_action") or (
                        "CONFIGURE_GENERATIVE_MODEL"
                        if isinstance(self, GenerativeNamingStrategy)
                        else "RE_DOWNLOAD_MODEL"
                    )
                    if hasattr(self, "_record_degraded_fallback"):
                        cast(Any, self)._record_degraded_fallback(reason, recovery)
                    else:
                        self.is_degraded = True
                        self.degradation_state = "DEGRADED_FALLBACK"
                        self.degradation_reason = reason
                        self.suggested_recovery_action = recovery
                from app.core.analyzer import SortingPlan, _validate_sorting_plan_nodes

                validated_p = _validate_sorting_plan_nodes(result["plan"])
                return SortingPlan(plan=validated_p), result["error"]
            else:
                err_msg = (
                    result.get("message")
                    if isinstance(result, dict)
                    else "Unknown error"
                )
                logging.error(
                    f"Clustering child process failed: {err_msg}. Falling back to inline execution."
                )
                return self._generate_plan_inline(
                    filenames,
                    documents,
                    max_folders,
                    stop_words,
                    max_depth,
                    max_features,
                    pre_fetched_vectors,
                    cancel_check=cancel_check,
                    use_numpy_fast_path=False,
                )
        finally:
            zero_vector_buffer(vector_buffers)
            if getattr(self, "_vector_map", None):
                zero_vector_buffer(self._vector_map)
                self._vector_map.clear()
            historical_tfidf_cache = getattr(self, "_historical_tfidf_cache", None)
            if isinstance(historical_tfidf_cache, dict):
                historical_tfidf_cache.clear()
            self._historical_tfidf_cache = None
            self.pre_fetched_corpus = None

    def _score_cluster_tfidf_terms(
        self,
        documents: list,
        *,
        top_n: int,
        skip_status_docs: bool = False,
        require_positive_score: bool = False,
    ) -> list[str]:
        """Compute ranked sanitized TF-IDF terms for a document cluster."""
        if not documents:
            return []
        try:
            cancel_check = getattr(self, "_cancel_check", None)
            term_count_index: _DocumentTermCountIndex | None = getattr(
                self, "_term_count_index", None
            )
            if term_count_index is not None:
                doc_indices = term_count_index.resolve_doc_indices(documents)
                if doc_indices is not None:
                    return term_count_index.score_subset_terms(
                        doc_indices,
                        max_features=self.max_features,
                        top_n=top_n,
                        skip_status_docs=skip_status_docs,
                        require_positive_score=require_positive_score,
                        cancel_check=cancel_check,
                    )

            # Backward-compatible single-call fallback outside generate_plan()
            fallback_index = _DocumentTermCountIndex.build(
                documents,
                stop_words=getattr(self, "stop_words", None),
                cancel_check=cancel_check,
            )
            try:
                return fallback_index.score_subset_terms(
                    list(range(len(documents))),
                    max_features=getattr(self, "max_features", None),
                    top_n=top_n,
                    skip_status_docs=skip_status_docs,
                    require_positive_score=require_positive_score,
                    cancel_check=cancel_check,
                )
            finally:
                fallback_index.clear()
        except _InlineClusteringCancelled:
            raise
        except _VECTOR_COMPUTE_ERRORS as exc:
            logging.debug("TF-IDF keyword scoring failed: %s", exc)
            return []

    def _get_cluster_keywords(self, documents: list) -> str:
        terms = self._score_cluster_tfidf_terms(
            documents,
            top_n=2,
            skip_status_docs=False,
            require_positive_score=False,
        )
        if not terms:
            return "Miscellaneous"
        return "-".join(term.capitalize() for term in terms)

    def _get_cluster_top_terms(self, documents: list, top_n: int = 4) -> str:
        """Extract sanitized top TF-IDF keywords representing a document cluster."""
        terms = self._score_cluster_tfidf_terms(
            documents,
            top_n=top_n,
            skip_status_docs=True,
            require_positive_score=True,
        )
        return ", ".join(terms)

    def _populate_cluster_leaf_nodes(
        self,
        target: dict,
        filenames: list,
        documents: list,
        *,
        clustering_backend: str | None = None,
        fallback_reason: str | None = None,
    ) -> None:
        """Populate leaf file entries in ``target`` with cluster TF-IDF metadata and provenance."""
        cluster_terms = self._get_cluster_top_terms(documents)
        vector_map = getattr(self, "_vector_map", None) or {}
        if clustering_backend:
            backend = clustering_backend
        elif vector_map and any(vector_map.get(f) is not None for f in filenames):
            backend = "onnx_embeddings"
        else:
            backend = "tfidf_fallback"

        base_reason = str(fallback_reason).strip() if fallback_reason else None
        degraded_reason = (
            str(getattr(self, "degradation_reason", None) or "").strip() or None
        )
        missing_vec_msg = "Missing embedding vector for file; zero-vector padded during ONNX clustering"

        for f in filenames:
            leaf_reason = base_reason
            if (
                backend == "onnx_embeddings"
                and vector_map
                and vector_map.get(f) is None
            ):
                if leaf_reason and missing_vec_msg not in leaf_reason:
                    leaf_reason = f"{leaf_reason}; {missing_vec_msg}"
                elif not leaf_reason:
                    leaf_reason = missing_vec_msg
            if degraded_reason:
                if leaf_reason and degraded_reason not in leaf_reason:
                    leaf_reason = f"{leaf_reason}; {degraded_reason}"
                elif not leaf_reason:
                    leaf_reason = degraded_reason

            leaf: dict[str, Any] = {
                "__type__": "file",
                "relative_source": f,
                "source_path": f,
                "routed_by": "clustering",
                "match": cluster_terms or "none",
                "clustering_backend": backend,
            }
            if leaf_reason:
                leaf["fallback_reason"] = leaf_reason
            target[f] = leaf

    MIN_RECURSIVE_SPLIT_DOCS: int = 6

    @staticmethod
    def _normalize_label_tokens(label: str) -> frozenset[str]:
        """Return normalized lowercase token set for a cluster folder label."""
        return frozenset(
            tok for tok in re.split(r"[^a-z0-9]+", label.strip().lower()) if tok
        )

    @classmethod
    def _dedup_nested_labels(
        cls,
        parent_label: str,
        child_dict: dict,
        *,
        _ancestor_labels: frozenset[str] | None = None,
        _ancestor_token_sets: frozenset[frozenset[str]] | None = None,
    ) -> dict:
        """Collapse child folders matching any ancestor label or reordered token set."""
        if not isinstance(child_dict, dict):
            return child_dict

        def _deep_update(d: dict, u: dict) -> None:
            for k, v in u.items():
                if isinstance(v, dict) and k in d and isinstance(d[k], dict):
                    _deep_update(d[k], v)
                else:
                    d[k] = v

        norm_parent = parent_label.strip().lower()
        parent_tokens = cls._normalize_label_tokens(parent_label)
        ancestor_labels = (
            _ancestor_labels
            if _ancestor_labels is not None
            else frozenset({norm_parent})
        )
        ancestor_token_sets = (
            _ancestor_token_sets
            if _ancestor_token_sets is not None
            else (frozenset({parent_tokens}) if parent_tokens else frozenset())
        )

        deduped: dict = {}
        for k, v in child_dict.items():
            is_file_leaf = v is None or (
                isinstance(v, dict) and v.get("__type__") == "file"
            )
            if not is_file_leaf and isinstance(v, dict):
                norm_k = k.strip().lower()
                tokens_k = cls._normalize_label_tokens(k)
                is_duplicate = norm_k in ancestor_labels or (
                    bool(tokens_k) and tokens_k in ancestor_token_sets
                )
                next_labels = ancestor_labels | {norm_k}
                next_token_sets = (
                    ancestor_token_sets | {tokens_k}
                    if tokens_k
                    else ancestor_token_sets
                )
                v = cls._dedup_nested_labels(
                    k,
                    v,
                    _ancestor_labels=next_labels,
                    _ancestor_token_sets=next_token_sets,
                )
                if is_duplicate:
                    _deep_update(deduped, v)
                    continue
            if isinstance(v, dict) and k in deduped and isinstance(deduped[k], dict):
                _deep_update(deduped[k], v)
            else:
                deduped[k] = v
        return deduped

    def _cluster_recursive(
        self,
        filenames: list,
        documents: list,
        depth: int,
        *,
        _doc_indices: list[int] | None = None,
        _clustering_backend: str | None = None,
        _fallback_reason: str | None = None,
    ) -> dict:
        cancel_check = getattr(self, "_cancel_check", None)
        if cancel_check is not None and cancel_check():
            raise _InlineClusteringCancelled()

        plan = {}
        vector_map = getattr(self, "_vector_map", None)

        min_split_size = 3 if depth == 1 else self.MIN_RECURSIVE_SPLIT_DOCS
        if depth >= self.max_depth or len(documents) < min_split_size:
            base_backend = _clustering_backend
            base_reason = _fallback_reason
            if base_backend is None:
                if vector_map:
                    if any(vector_map.get(f) is not None for f in filenames):
                        base_backend = "onnx_embeddings"
                    else:
                        base_backend = "tfidf_fallback"
                        base_reason = (
                            base_reason
                            or "All documents in partition lacked embedding vectors; used TF-IDF fallback"
                        )
                else:
                    base_backend = "tfidf_fallback"
                    base_reason = (
                        base_reason
                        or "No ONNX embedding vectors available; used TF-IDF fallback"
                    )
            self._populate_cluster_leaf_nodes(
                plan,
                filenames,
                documents,
                clustering_backend=base_backend,
                fallback_reason=base_reason,
            )
            return {"Miscellaneous": plan} if depth == 1 else plan

        use_dense_vectors = False
        step_fallback_reason: str | None = _fallback_reason
        if vector_map:
            try:
                import numpy as np

                # Filter valid vectors (non-None elements)
                valid_vectors = [
                    vec
                    for vec in (vector_map.get(f) for f in filenames)
                    if vec is not None
                ]

                # We must only fall back to lexical TF-IDF clustering if 100% of the documents in the partition lack valid embeddings
                if len(valid_vectors) > 0:
                    dimension = len(valid_vectors[0])
                    X_list = []
                    for f in filenames:
                        v = vector_map.get(f)
                        if v is not None:
                            if isinstance(v, VectorBuffer):
                                float_vec = v.to_list()
                            else:
                                float_vec = list(v)
                            X_list.append(float_vec)
                        else:
                            # Generate a zero-filled vector of the exact matching dimension for any missing document embedding
                            zero_vector = [0.0] * dimension
                            X_list.append(zero_vector)

                    X = np.array(X_list)
                    use_dense_vectors = True
                    step_fallback_reason = None
                else:
                    step_fallback_reason = (
                        step_fallback_reason
                        or "All documents in partition lacked embedding vectors; used TF-IDF fallback"
                    )
            except _VECTOR_COMPUTE_ERRORS as e:
                logging.error(
                    f"Failed to prepare dense vectors for clustering step: {e}"
                )
                use_dense_vectors = False
                step_fallback_reason = f"Failed to prepare dense vectors: {e}"
        else:
            step_fallback_reason = (
                step_fallback_reason
                or "No ONNX embedding vectors available; used TF-IDF fallback"
            )

        step_backend = "onnx_embeddings" if use_dense_vectors else "tfidf_fallback"

        use_numpy_fast_path = not use_dense_vectors and bool(
            getattr(self, "_use_numpy_fast_path", False)
        )

        term_count_index: _DocumentTermCountIndex | None = getattr(
            self, "_term_count_index", None
        )
        if _doc_indices is None and term_count_index is not None:
            _doc_indices = term_count_index.resolve_doc_indices(documents)

        if not use_dense_vectors:
            try:
                if term_count_index is not None and _doc_indices is not None:
                    X, _ = term_count_index.build_subset_tfidf_matrix(
                        _doc_indices,
                        max_features=1000,
                        sparse=not use_numpy_fast_path,
                        cancel_check=cancel_check,
                    )
                else:
                    # Backward-compatible single-call fallback outside generate_plan()
                    fallback_index = _DocumentTermCountIndex.build(
                        documents,
                        stop_words=getattr(self, "stop_words", None),
                        cancel_check=cancel_check,
                    )
                    try:
                        X, _ = fallback_index.build_subset_tfidf_matrix(
                            list(range(len(documents))),
                            max_features=1000,
                            sparse=not use_numpy_fast_path,
                            cancel_check=cancel_check,
                        )
                    finally:
                        fallback_index.clear()
            except _InlineClusteringCancelled:
                raise
            except _VECTOR_COMPUTE_ERRORS as exc:
                self._populate_cluster_leaf_nodes(
                    plan,
                    filenames,
                    documents,
                    clustering_backend="tfidf_fallback",
                    fallback_reason=(
                        step_fallback_reason or f"TF-IDF vectorization failed: {exc}"
                    ),
                )
                return {"Miscellaneous": plan} if depth == 1 else plan

        actual_k = min(self.max_folders, len(documents) // 2)
        if actual_k < 2:
            actual_k = 2

        if use_numpy_fast_path:
            labels, inertia = _numpy_kmeans_fit_predict(
                X, actual_k, random_state=42, cancel_check=cancel_check
            )
            self._error += inertia
        else:
            from sklearn.cluster import MiniBatchKMeans

            kmeans = MiniBatchKMeans(
                n_clusters=actual_k, random_state=42, n_init="auto"
            )
            labels = kmeans.fit_predict(X)
            self._error += kmeans.inertia_

        topic_groups = defaultdict(list)
        if _doc_indices is not None:
            for i, label in enumerate(labels):
                topic_groups[label].append(
                    (filenames[i], documents[i], _doc_indices[i])
                )
        else:
            for i, label in enumerate(labels):
                topic_groups[label].append((filenames[i], documents[i], None))

        for topic_idx, group in topic_groups.items():
            sub_filenames = [item[0] for item in group]
            sub_documents = [item[1] for item in group]
            sub_indices = (
                [item[2] for item in group] if _doc_indices is not None else None
            )

            folder_name = self._get_cluster_keywords(sub_documents)

            from app.core.path_utils import sanitize_name

            folder_name = sanitize_name(folder_name)

            if len(group) == len(documents):
                # The partition can't be split any further. Below the top
                # level the caller already named this folder, so add the
                # files directly instead of nesting a same-named folder.
                target = plan.setdefault(folder_name, {}) if depth == 1 else plan
                self._populate_cluster_leaf_nodes(
                    target,
                    sub_filenames,
                    sub_documents,
                    clustering_backend=step_backend,
                    fallback_reason=step_fallback_reason,
                )
            else:
                if cancel_check is not None and cancel_check():
                    raise _InlineClusteringCancelled()
                sub_plan = self._cluster_recursive(
                    sub_filenames,
                    sub_documents,
                    depth + 1,
                    _doc_indices=sub_indices,
                    _clustering_backend=step_backend,
                    _fallback_reason=step_fallback_reason,
                )

                def deep_update(d, u):
                    for k, v in u.items():
                        if isinstance(v, dict) and k in d and isinstance(d[k], dict):
                            deep_update(d[k], v)
                        else:
                            d[k] = v

                sub_plan = self._dedup_nested_labels(folder_name, sub_plan)

                if folder_name not in plan:
                    plan[folder_name] = sub_plan
                else:
                    deep_update(plan[folder_name], sub_plan)

        return plan


def is_gguf_model_dir(model_path: str | None) -> bool:
    """Check recursively if the given path is or contains any GGUF files.

    Parameters
    ----------
    model_path : str
        The file or folder path to scan recursively.

    Returns
    -------
    bool
        True if at least one GGUF file is found, False otherwise.
    """
    if not model_path or not os.path.exists(model_path):
        return False
    if os.path.isfile(model_path):
        return model_path.lower().endswith(".gguf")
    for root, _, files in os.walk(model_path):
        for file in files:
            if file.lower().endswith(".gguf"):
                return True
    return False


def _should_bias_token(token_str: str) -> bool:
    """Check if token matches conversational suppression rules or punctuation."""
    if not isinstance(token_str, str) or not token_str:
        return False
    clean_str = token_str.replace("Ġ", "").replace(" ", "").replace("<unk>", "").strip()
    if not clean_str:
        return False

    import string

    if any(c in string.punctuation for c in clean_str):
        return True

    lower_str = clean_str.lower()
    if lower_str in {
        "sure",
        "here",
        "is",
        "a",
        "an",
        "the",
        "this",
        "these",
        "it",
        "they",
        "them",
        "there",
        "are",
        "of",
        "some",
        "document",
        "documents",
        "file",
        "files",
        "folder",
        "folders",
        "containing",
        "about",
        "for",
        "named",
        "associated",
        "with",
        "relating",
        "to",
        "and",
        "in",
        "at",
        "by",
        "from",
        "or",
        "as",
        "but",
        "so",
        "if",
        "then",
        "else",
        "under",
        "below",
        "above",
        "following",
        "list",
        "items",
        "content",
        "contents",
        "yes",
        "no",
        "ok",
        "okay",
        "hello",
        "hi",
        "hey",
        "please",
        "find",
        "attached",
        "generated",
        "name",
        "names",
        "title",
        "titles",
    }:
        return True

    return False


def _build_gguf_logit_biases(llm) -> dict[int, float]:
    """Map conversational suppression rules directly to local model vocabulary token IDs."""
    if hasattr(llm, "token_biases") and isinstance(getattr(llm, "token_biases"), dict):
        return getattr(llm, "token_biases")

    token_biases: dict[int, float] = {}
    try:
        vocab = None
        if hasattr(llm, "get_vocab") and callable(getattr(llm, "get_vocab")):
            try:
                vocab = llm.get_vocab()
            except (AttributeError, RuntimeError, TypeError, ValueError):
                vocab = None
        elif hasattr(llm, "vocab"):
            vocab = getattr(llm, "vocab")

        if isinstance(vocab, dict):
            for token_str, token_id in vocab.items():
                tok_text = (
                    token_str.decode("utf-8", errors="ignore")
                    if isinstance(token_str, bytes)
                    else str(token_str)
                )
                if _should_bias_token(tok_text):
                    token_biases[token_id] = -100.0
        elif isinstance(vocab, (list, tuple)):
            for token_id, token_str in enumerate(vocab):
                tok_text = (
                    token_str.decode("utf-8", errors="ignore")
                    if isinstance(token_str, bytes)
                    else str(token_str)
                )
                if _should_bias_token(tok_text):
                    token_biases[token_id] = -100.0
        else:
            vocab_size = None
            if hasattr(llm, "n_vocab"):
                n_v = getattr(llm, "n_vocab")
                vocab_size = n_v() if callable(n_v) else n_v
            elif hasattr(llm, "vocab_size"):
                v_s = getattr(llm, "vocab_size")
                vocab_size = v_s() if callable(v_s) else v_s

            if isinstance(vocab_size, int):
                for token_id in range(vocab_size):
                    token_str = None
                    if hasattr(llm, "token_to_piece") and callable(
                        getattr(llm, "token_to_piece")
                    ):
                        with suppress(
                            AttributeError, RuntimeError, TypeError, ValueError
                        ):
                            token_str = llm.token_to_piece(token_id)
                    elif hasattr(llm, "detokenize") and callable(
                        getattr(llm, "detokenize")
                    ):
                        try:
                            token_bytes = llm.detokenize([token_id])
                            token_str = (
                                token_bytes.decode("utf-8", errors="ignore")
                                if isinstance(token_bytes, bytes)
                                else str(token_bytes)
                            )
                        except (
                            AttributeError,
                            RuntimeError,
                            TypeError,
                            ValueError,
                        ) as exc:
                            logging.debug(
                                "Skipping GGUF token %s during detokenization: %s",
                                token_id,
                                exc,
                            )
                    if token_str is not None:
                        tok_text = (
                            token_str.decode("utf-8", errors="ignore")
                            if isinstance(token_str, bytes)
                            else str(token_str)
                        )
                        if _should_bias_token(tok_text):
                            token_biases[token_id] = -100.0
    except (AttributeError, RuntimeError, TypeError, ValueError, KeyError) as e:
        logging.error(f"Failed to build GGUF logit biases in worker: {e}")
    return token_biases


_GGUF_DEFAULT_N_CTX = 2048
_MAX_FEW_SHOT_FOLDER_NAME_CHARS = 120
_FEW_SHOT_TASK_MARKER = (
    "Now, generate a short, descriptive natural language folder name"
)


class _CorruptedWorkerFrameError(RuntimeError):
    """Raised when the GGUF worker returns a malformed or undecryptable IPC frame."""


def _estimate_prompt_tokens(prompt: str) -> int:
    """Estimate prompt token count using UTF-8 byte length for multi-byte safety.

    Pure ASCII prompts map 4 bytes per token (matching ``len(prompt) // 4``),
    while non-ASCII / multi-byte UTF-8 bytes are counted conservatively at
    1 token per byte so CJK and multilingual inputs do not under-estimate
    inference latency or context-window usage.
    """
    if not prompt:
        return 0
    utf8_bytes = len(prompt.encode("utf-8"))
    ascii_bytes = len(prompt.encode("ascii", "ignore"))
    non_ascii_bytes = utf8_bytes - ascii_bytes
    return (ascii_bytes // 4) + non_ascii_bytes


def _count_gguf_prompt_tokens(prompt: str, llm: Any) -> int:
    """Count prompt tokens via ``llm.tokenize`` with a deterministic UTF-8 fallback."""
    tokenize_fn = getattr(llm, "tokenize", None)
    if callable(tokenize_fn):
        try:
            tokens = tokenize_fn(prompt.encode("utf-8"))
            if isinstance(tokens, (list, tuple)) and (
                not tokens or isinstance(tokens[0], int)
            ):
                return len(tokens)
        except (TypeError, ValueError, RuntimeError, AttributeError):
            pass
    return _estimate_prompt_tokens(prompt)


def _binary_search_prefix_fit(
    text: str, suffix: str, llm: Any, token_budget: int
) -> str:
    """Return the longest prefix of ``text`` such that ``prefix + suffix`` fits in ``token_budget``."""
    lo = 0
    hi = len(text)
    best = 0
    while lo <= hi:
        mid = (lo + hi) // 2
        if _count_gguf_prompt_tokens(text[:mid] + suffix, llm) <= token_budget:
            best = mid
            lo = mid + 1
        else:
            hi = mid - 1
    return text[:best] + suffix


def _truncate_prompt_to_token_budget(
    prompt: str, llm: Any, n_ctx: int, max_tokens: int
) -> str:
    """Truncate excess prompt content so ``prompt`` fits inside ``n_ctx - max_tokens``."""
    safe_max_tokens = max(1, int(max_tokens or 15))
    token_budget = max(1, int(n_ctx) - safe_max_tokens)
    original_tokens = _count_gguf_prompt_tokens(prompt, llm)
    if original_tokens <= token_budget:
        return prompt

    candidate = prompt
    if _FEW_SHOT_TASK_MARKER in prompt:
        few_shot_part, main_tail = prompt.split(_FEW_SHOT_TASK_MARKER, 1)
        main_prompt = _FEW_SHOT_TASK_MARKER + main_tail
        if few_shot_part.strip():
            blocks = [b for b in few_shot_part.strip().split("\n\n") if b]
            header = blocks[0] if blocks else ""
            examples = blocks[1:] if len(blocks) > 1 else []
            fitted_few_shot: str | None = None
            for keep_count in range(len(examples) - 1, 0, -1):
                trial = (
                    "\n\n".join([header, *examples[:keep_count]]) + "\n\n" + main_prompt
                )
                if _count_gguf_prompt_tokens(trial, llm) <= token_budget:
                    fitted_few_shot = trial
                    break
            if fitted_few_shot is not None:
                candidate = fitted_few_shot
            else:
                candidate = main_prompt

    if _count_gguf_prompt_tokens(candidate, llm) > token_budget:
        suffix_marker = "\nFolder Name:"
        suffix_idx = candidate.rfind(suffix_marker)
        if suffix_idx != -1:
            body = candidate[:suffix_idx]
            suffix = candidate[suffix_idx:]
            if _count_gguf_prompt_tokens(suffix, llm) <= token_budget:
                candidate = _binary_search_prefix_fit(body, suffix, llm, token_budget)
            else:
                candidate = _binary_search_prefix_fit(candidate, "", llm, token_budget)
        else:
            candidate = _binary_search_prefix_fit(candidate, "", llm, token_budget)

    final_tokens = _count_gguf_prompt_tokens(candidate, llm)
    logging.warning(
        "Truncated GGUF prompt from %d to %d tokens to fit n_ctx=%d (max_tokens=%d)",
        original_tokens,
        final_tokens,
        n_ctx,
        safe_max_tokens,
    )
    return candidate


def gguf_worker_main(
    model_path,
    input_queue,
    output_queue,
    n_threads=None,
    session_key=None,
    max_grammar_cache_size=None,
):
    """Worker process main loop that handles local GGUF model generation.

    Parameters
    ----------
    model_path : str
        The folder path containing the GGUF model files.
    input_queue : multiprocessing.Queue
        Queue to receive tasks from the main process.
    output_queue : multiprocessing.Queue
        Queue to send results back to the main process.
    n_threads : int, optional
        Number of CPU threads to allocate for the model. If None, resolves from the registry thread limit.
    session_key : bytes | str, optional
        Ephemeral session key for decrypting input task and encrypting output results.
    max_grammar_cache_size : int, optional
        Maximum entries for the in-memory LRU grammar cache. Defaults to config setting or 16.
    """
    import hashlib
    import logging
    import os

    from app.core.cache import BoundedMemoryCache

    if max_grammar_cache_size is None:
        try:
            from app.config import Settings

            max_grammar_cache_size = Settings().GRAMMAR_CACHE_SIZE
        except (ImportError, OSError, RuntimeError, ValueError, AttributeError):
            max_grammar_cache_size = 16

    grammar_cache = BoundedMemoryCache(max_size=max_grammar_cache_size)

    gguf_file = None
    if (
        isinstance(model_path, str)
        and model_path.lower().endswith(".gguf")
        and os.path.isfile(model_path)
    ):
        gguf_file = model_path
    else:
        for root, _, files in os.walk(model_path):
            for file in files:
                if file.lower().endswith(".gguf"):
                    gguf_file = os.path.join(root, file)
                    break
            if gguf_file:
                break

    if not gguf_file:
        output_queue.put({"error": "No .gguf file found"})
        return

    try:
        from llama_cpp import Llama

        if n_threads is None:
            try:
                from app.core.shared_registry import SharedModelRegistry

                n_threads = SharedModelRegistry.get_instance().get_thread_limit()
            except (ImportError, OSError, RuntimeError, ValueError, AttributeError):
                import multiprocessing

                n_threads = os.cpu_count() or multiprocessing.cpu_count() or 2

        llm = Llama(
            model_path=gguf_file,
            n_ctx=_GGUF_DEFAULT_N_CTX,
            verbose=False,
            n_threads=n_threads,
        )
        worker_token_biases = _build_gguf_logit_biases(llm)
        output_queue.put({"status": "ready"})
    except _WORKER_TASK_ERRORS as e:
        output_queue.put({"error": str(e)})
        return

    while True:
        raw_task = None
        request_id: Any = None

        def _emit_response(
            payload: dict[str, Any],
            _raw_task: Any = None,
            _request_id: Any = None,
        ) -> None:
            if _request_id is not None:
                payload["request_id"] = _request_id
            if session_key is not None and isinstance(_raw_task, bytes):
                output_queue.put(encrypt_ipc_payload(payload, session_key))
            else:
                output_queue.put(payload)

        try:
            raw_task = input_queue.get()
            if raw_task is None:
                break

            if isinstance(raw_task, bytes) and session_key is not None:
                task = decrypt_ipc_payload(raw_task, session_key)
            elif isinstance(raw_task, dict):
                task = raw_task
            else:
                task = {}

            request_id = task.get("request_id") if isinstance(task, dict) else None
            prompt = task.get("prompt", "")
            max_tokens = task.get("max_tokens", 15)
            grammar_str = task.get("grammar")
            stop_seqs = task.get("stop")
            if stop_seqs is None:
                stop_seqs = task.get("stop_sequences")

            grammar = None
            if grammar_str:
                grammar_hash = hashlib.sha256(grammar_str.encode("utf-8")).hexdigest()
                grammar = grammar_cache.get(grammar_hash)
                if grammar is None:
                    try:
                        from llama_cpp import LlamaGrammar

                        grammar = LlamaGrammar.from_string(grammar_str)
                        grammar_cache.set(grammar_hash, grammar)
                    except _MODEL_LOAD_ERRORS as e:
                        logging.error(
                            f"Failed to compile grammar constraint in worker: {e}"
                        )
                        _emit_response(
                            {"error": f"Grammar compilation failed: {e}"},
                            raw_task,
                            request_id,
                        )
                        continue

            if isinstance(prompt, str):
                prompt = _truncate_prompt_to_token_budget(
                    prompt, llm, _GGUF_DEFAULT_N_CTX, max_tokens
                )

            gen_kwargs: dict[str, Any] = {"max_tokens": max_tokens, "echo": False}
            if stop_seqs is not None:
                gen_kwargs["stop"] = stop_seqs
            if worker_token_biases:
                gen_kwargs["logit_bias"] = worker_token_biases

            try:
                if grammar:
                    res = llm(prompt, grammar=grammar, **gen_kwargs)
                else:
                    res = llm(prompt, **gen_kwargs)
            except _WORKER_TASK_ERRORS as e:
                logging.error(f"Generation with model failed in worker: {e}")
                _emit_response(
                    {"error": f"Generation failed: {e}"},
                    raw_task,
                    request_id,
                )
                continue

            generated_text = cast(dict[str, Any], res)["choices"][0]["text"].strip()
            _emit_response({"text": generated_text}, raw_task, request_id)
        except _WORKER_TASK_ERRORS as e:
            _emit_response({"error": str(e)}, raw_task, request_id)


class _LogitsProcessor:
    """Fallback LogitsProcessor class when transformers is not available."""


class _LogitsProcessorList(list):
    """Fallback LogitsProcessorList list class when transformers is not available."""


class NegativeLogitBiasProcessor(_LogitsProcessor):
    """LogitsProcessor that applies negative logit biases to specified token IDs."""

    def __init__(self, token_biases: dict):
        self.token_biases = token_biases

    def __call__(self, input_ids, scores):
        """Apply negative logit biases to the specified tokens."""
        for token_id, bias in self.token_biases.items():
            if token_id < scores.shape[-1]:
                if len(scores.shape) == 1:
                    scores[token_id] += bias
                else:
                    scores[:, token_id] += bias
        return scores


def cooperative_queue_get(q, timeout=8.0):
    """Retrieve an item from a queue using a non-blocking cooperative polling loop."""
    import queue
    import time

    start_time = time.time()
    while time.time() - start_time < timeout:
        try:
            return q.get_nowait()
        except queue.Empty:
            pass
        time.sleep(0.01)  # Cooperative sleep to yield control to other threads / GIL
    raise queue.Empty


class GenerativeNamingStrategy(RecursiveKMeansStrategy):
    """Strategy that uses a generative model to create descriptive folder names."""

    _MAX_GGUF_WORKER_RESTARTS: int = 2

    @thread_isolated_execution
    def generate_plan(
        self,
        filenames: list[str],
        documents: list[str],
        max_folders: int,
        stop_words: set,
        max_depth: int = 5,
        max_features: int = 3,
        pre_fetched_vectors: list[list[float] | None] | None = None,
        cancel_check=None,
        pre_fetched_corpus: CorpusPreFetchBatchModel | None = None,
    ) -> tuple[dict, float]:
        """Generate a hierarchical plan of folder names using generative modeling."""
        self._refresh_implicit_model_path()
        self._reset_degradation_state()

        if (
            not getattr(self, "_model_initialized", False)
            and self._generator is None
            and not (self._gguf_active and not self._gguf_failed)
            and not is_prompt_dump_enabled()
        ):
            self._validate_generative_runtime_before_plan()

        plan, error = super().generate_plan(
            filenames,
            documents,
            max_folders,
            stop_words,
            max_depth,
            max_features,
            pre_fetched_vectors,
            cancel_check=cancel_check,
            pre_fetched_corpus=pre_fetched_corpus,
        )

        # Retrieve configurable similarity threshold
        threshold = getattr(self, "threshold", None)
        if threshold is None:
            settings_obj = getattr(self, "settings", None)
            if settings_obj is not None:
                threshold = getattr(settings_obj, "COHERENCE_THRESHOLD", 0.5)
            else:
                try:
                    from app.config import AppSettings

                    settings = AppSettings()
                    threshold = getattr(settings, "COHERENCE_THRESHOLD", 0.5)
                except (ImportError, OSError, RuntimeError, ValueError, AttributeError):
                    threshold = 0.5

        # 1. Gather all document vectors in filenames
        import numpy as np

        vector_dict = {}
        use_dense = False

        if getattr(self, "_vector_map", None):
            valid_vectors = {f: v for f, v in self._vector_map.items() if v is not None}
            if len(valid_vectors) > 0:
                vector_dict = dict(self._vector_map.items())
                use_dense = True

        db = getattr(self, "db", None)
        base_dir = getattr(self, "base_dir", None)
        if not use_dense and db and base_dir:
            try:
                embedding_manager = self._create_ready_embedding_manager(
                    db,
                    error_message="Failed to fetch vectors in GenerativeNamingStrategy",
                )
                if embedding_manager is not None:
                    fetched = embedding_manager.get_vectors_batch(
                        base_dir, filenames, regenerate=False
                    )
                    if (
                        fetched
                        and getattr(embedding_manager, "is_degraded", False) is not True
                    ):
                        vector_dict = {
                            f: v for f, v in fetched.items() if v is not None
                        }
                        if len(vector_dict) > 0:
                            use_dense = True
            except _VECTOR_COMPUTE_ERRORS as e:
                logging.error(
                    f"Failed to fetch vectors in GenerativeNamingStrategy: {e}"
                )

        # Fallback to TF-IDF if dense vectors are not available/mock
        if not use_dense:
            try:
                from sklearn.feature_extraction.text import TfidfVectorizer

                vectorizer = TfidfVectorizer(
                    stop_words=list(stop_words), max_features=1000
                )
                safe_docs = [sanitize_text(doc) if doc else "" for doc in documents]
                X = vectorizer.fit_transform(safe_docs)
                for i, f in enumerate(filenames):
                    vector_dict[f] = X[i].toarray()[0]
            except _VECTOR_COMPUTE_ERRORS as e:
                logging.error(f"Failed to generate TF-IDF vectors: {e}")
                for f in filenames:
                    vector_dict[f] = [0.0] * 384

        def get_recursive_files(n):
            res = []
            curr_dict = n.plan if hasattr(n, "plan") and isinstance(n.plan, dict) else n
            if not isinstance(curr_dict, dict):
                return res
            for key, val in curr_dict.items():
                is_file = (
                    val is None
                    or not isinstance(val, dict)
                    or (
                        hasattr(val, "node_type")
                        and getattr(val, "node_type") == "file"
                    )
                    or (isinstance(val, dict) and val.get("__type__") == "file")
                )
                if is_file:
                    res.append(key)
                else:
                    res.extend(get_recursive_files(val))
            return res

        def filter_plan_vector(node, current_folder: str = ""):
            new_node = {}
            low_confidence_files = {}

            # Separate files and subfolders in this node
            files = []
            subfolders = {}
            curr_node = (
                node.plan
                if hasattr(node, "plan") and isinstance(node.plan, dict)
                else node
            )
            if not isinstance(curr_node, dict):
                return new_node, low_confidence_files
            for k, v in curr_node.items():
                is_file = (
                    v is None
                    or not isinstance(v, dict)
                    or (hasattr(v, "node_type") and getattr(v, "node_type") == "file")
                    or (isinstance(v, dict) and v.get("__type__") == "file")
                )
                if is_file:
                    files.append((k, v))
                else:
                    subfolders[k] = v

            # 1. Process subfolders recursively
            for folder_name, folder_content in subfolders.items():
                next_folder = (
                    f"{current_folder}/{folder_name}"
                    if current_folder
                    else str(folder_name)
                )
                filtered_sub, lc_sub = filter_plan_vector(folder_content, next_folder)
                if filtered_sub:
                    new_node[folder_name] = filtered_sub
                low_confidence_files.update(lc_sub)

            # 2. Process files in current folder node
            sim_backend = "onnx_embeddings" if use_dense else "tfidf_fallback"
            sim_fallback_reason = (
                None
                if use_dense
                else "No ONNX embedding vectors available; used TF-IDF fallback"
            )
            degraded_reason = (
                str(getattr(self, "degradation_reason", None) or "").strip() or None
            )

            def _enrich_cluster_leaf(fname: str, raw_val: Any) -> dict[str, Any]:
                if isinstance(raw_val, dict) and raw_val.get("__type__") == "file":
                    leaf_data = dict(raw_val)
                elif hasattr(raw_val, "model_dump"):
                    leaf_data = dict(
                        raw_val.model_dump(by_alias=True, exclude_none=True)
                    )
                    leaf_data.setdefault("__type__", "file")
                else:
                    leaf_data = {
                        "__type__": "file",
                        "relative_source": fname,
                        "source_path": fname,
                        "routed_by": "clustering",
                    }
                if not leaf_data.get("clustering_backend"):
                    leaf_data["clustering_backend"] = sim_backend
                if (
                    leaf_data.get("clustering_backend") == "tfidf_fallback"
                    and not leaf_data.get("fallback_reason")
                    and sim_fallback_reason
                ):
                    leaf_data["fallback_reason"] = sim_fallback_reason
                if degraded_reason:
                    existing_reason = str(
                        leaf_data.get("fallback_reason") or ""
                    ).strip()
                    if existing_reason and degraded_reason not in existing_reason:
                        leaf_data["fallback_reason"] = (
                            f"{existing_reason}; {degraded_reason}"
                        )
                    elif not existing_reason:
                        leaf_data["fallback_reason"] = degraded_reason
                return leaf_data

            if files:
                all_recursive_files = get_recursive_files(node)
                vectors = [
                    vector_dict[f]
                    for f in all_recursive_files
                    if f in vector_dict and vector_dict[f] is not None
                ]
                if vectors:
                    centroid = np.array(
                        np.mean(cast("list[Any]", vectors), axis=0), dtype=np.float64
                    )
                    centroid_norm = float(np.linalg.norm(centroid))
                    for f, f_val in files:
                        leaf_info = _enrich_cluster_leaf(f, f_val)
                        f_vec = vector_dict.get(f)
                        if f_vec is not None:
                            if centroid_norm == 0:
                                sim = 0.0
                            else:
                                f_arr = np.array(f_vec, dtype=np.float64)
                                f_norm = float(np.linalg.norm(f_arr))
                                if f_norm == 0:
                                    sim = 0.0
                                else:
                                    sim = float(
                                        np.dot(f_arr, centroid)
                                        / (f_norm * centroid_norm)
                                    )
                            if sim < threshold:
                                outlier_info = dict(leaf_info)
                                outlier_info["requires_review"] = True
                                outlier_info["ambiguity_reason"] = (
                                    "low_similarity_outlier"
                                )
                                outlier_info["confidence"] = round(
                                    max(0.0, min(1.0, float(sim))), 4
                                )
                                if current_folder and current_folder not in (
                                    "Review Required",
                                    "Miscellaneous",
                                ):
                                    outlier_info["suggested_folder"] = current_folder
                                low_confidence_files[f] = outlier_info
                            else:
                                new_node[f] = leaf_info
                        else:
                            new_node[f] = leaf_info
                else:
                    for f, f_val in files:
                        leaf_info = _enrich_cluster_leaf(f, f_val)
                        new_node[f] = leaf_info

            return new_node, low_confidence_files

        # Run vector similarity filtering asynchronously (completely avoiding generative validation prompts)
        new_plan, lc_files = filter_plan_vector(plan)

        if lc_files:
            if "Review Required" not in new_plan:
                new_plan["Review Required"] = {}
            new_plan["Review Required"].update(lc_files)

        from app.core.analyzer import SortingPlan, _validate_sorting_plan_nodes

        validated_gen_plan = _validate_sorting_plan_nodes(
            new_plan.model_dump() if hasattr(new_plan, "model_dump") else new_plan
        )
        return (
            SortingPlan(
                plan=validated_gen_plan,
                model_status=getattr(self, "degradation_state", "HEALTHY"),
                degradation_reason=getattr(self, "degradation_reason", None),
                recovery_action=getattr(self, "suggested_recovery_action", None),
                suggested_recovery_action=getattr(
                    self, "suggested_recovery_action", None
                ),
            ),
            error,
        )

    def __init__(self, model_path: str | None = None):
        self._generator = None
        self._explicit_generator = False
        self.task = None
        self.token_biases = {}
        self._explicit_model_path = model_path
        resolved_default = (
            model_path if model_path is not None else self._resolve_default_model_path()
        )
        self._implicit_model_path = None if model_path is not None else resolved_default
        self.model_path = resolved_default
        self.embedding_model_path: str | None = None

        self._model_initialized = False
        self._gguf_active = False
        self._gguf_failed = False
        self._gguf_process = None
        self._gguf_input_queue = None
        self._gguf_output_queue = None
        self._gguf_restart_count = 0
        self._max_gguf_restarts = self._MAX_GGUF_WORKER_RESTARTS
        self.degradation_state = "HEALTHY"
        self.is_degraded = False
        self.degradation_reason = None
        self.suggested_recovery_action = None

    @staticmethod
    def _iter_generative_bundle_paths(
        *,
        include_model_bundles: bool = False,
        use_executable_when_packaged: bool = False,
    ) -> list[str]:
        """Return ordered candidate directories for local generative model bundles."""
        from app.config import get_app_dir
        from app.core.path_utils import get_base_path, get_meipass_dir, is_packaged

        if use_executable_when_packaged:
            if is_packaged():
                base_path = os.path.dirname(sys.executable)
            else:
                base_path = os.path.dirname(
                    os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
                )
        else:
            base_path = get_base_path(__file__)

        local_gen_path = os.path.join(base_path, "offline_bundle", "generative_naming")
        app_dir = get_app_dir()
        user_gen_path = str(app_dir / "generative_naming")
        user_models_gen_path = str(app_dir / "models" / "generative_naming")

        mei_dir = get_meipass_dir()
        candidates: list[str] = []
        if mei_dir:
            candidates.append(
                os.path.join(mei_dir, "offline_bundle", "generative_naming")
            )
        candidates.extend([local_gen_path, user_gen_path, user_models_gen_path])

        if include_model_bundles:
            if mei_dir:
                candidates.append(os.path.join(mei_dir, "offline_bundle", "model"))
            candidates.append(os.path.join(base_path, "offline_bundle", "model"))
            candidates.append(str(app_dir / "model"))

        return candidates

    @staticmethod
    def _resolve_default_model_path() -> str | None:
        """Resolve the default local generative model path from env, bundle, or app dir."""
        env_gen_path = os.environ.get("GENERATIVE_NAMING_PATH")
        if env_gen_path and os.path.exists(env_gen_path):
            return env_gen_path

        for candidate in GenerativeNamingStrategy._iter_generative_bundle_paths(
            include_model_bundles=False,
            use_executable_when_packaged=False,
        ):
            if candidate and os.path.exists(candidate):
                return candidate
        return None

    def _is_ai_consent_granted(self) -> bool:
        """Return True only when active registry settings explicitly grant AI consent."""
        from app.core.shared_registry import SharedModelRegistry

        return SharedModelRegistry.get_instance()._is_consent_granted()

    def _teardown_for_missing_consent(self) -> None:
        """Tear down active GGUF workers and clear cached generators when consent is absent."""
        self._teardown_gguf_worker(
            clear_session_keys=True,
            suppressed_exceptions=(OSError, RuntimeError, ValueError, AttributeError),
            log_failures=True,
        )
        self._generator = None
        self._explicit_generator = False
        self._model_initialized = False

    def _refresh_implicit_model_path(self) -> None:
        """Re-resolve ``self.model_path`` when no explicit ``model_path`` was supplied."""
        if not self._is_ai_consent_granted():
            self._teardown_for_missing_consent()
            if getattr(self, "_explicit_model_path", None) is None:
                self._implicit_model_path = None
                self.model_path = None
            return
        if getattr(self, "_explicit_model_path", None) is not None:
            return
        if getattr(self, "_explicit_generator", False):
            return
        if self.model_path != getattr(self, "_implicit_model_path", None):
            return
        env_gen_path = (os.environ.get("GENERATIVE_NAMING_PATH") or "").strip()
        if env_gen_path and os.path.exists(env_gen_path):
            resolved: str | None = env_gen_path
        elif self.model_path and os.path.exists(self.model_path):
            return
        else:
            resolved = self._resolve_default_model_path()
        self._implicit_model_path = resolved
        if resolved != self.model_path:
            self.model_path = resolved
            self._generator = None
            self._model_initialized = False

    def _reset_degradation_state(self) -> None:
        """Reset cached degradation state to HEALTHY prior to runtime validation."""
        self._gguf_restart_count = 0
        self.is_degraded = False
        self.degradation_state = "HEALTHY"
        self.degradation_reason = None
        self.suggested_recovery_action = None
        try:
            from app.core.shared_registry import SharedModelRegistry

            registry = SharedModelRegistry.get_instance()
            if registry.get_model_health("generative_naming").get("status") in (
                "DEGRADED_FALLBACK",
                "FAILED",
            ):
                registry.record_model_health(
                    "generative_naming",
                    status="HEALTHY",
                    failure_reason=None,
                    suggested_recovery_action=None,
                )
        except (OSError, RuntimeError, ValueError):
            return

    @property
    def generator(self):
        """Get or lazily initialize the generative text model generator."""
        if not self._is_ai_consent_granted():
            self._teardown_for_missing_consent()
            return None
        self._refresh_implicit_model_path()
        if self._generator is not None:
            return self._generator
        from app.core.shared_registry import SharedModelRegistry

        registry = SharedModelRegistry.get_instance()
        try:
            if not self.model_path or not os.path.exists(self.model_path):
                reason = f"Model path does not exist: '{self.model_path}'"
                self._record_degraded_fallback(reason, "CONFIGURE_GENERATIVE_MODEL")
                return None
            gen, task, tok = registry.get_generative_model(self.model_path)
            if gen is None:
                reason = f"Failed to initialize generative model at '{self.model_path}'"
                recovery = self._classify_generative_recovery_action(reason)
                self._record_degraded_fallback(reason, recovery)
                return None
            self.task = task
            if tok:
                self.token_biases = self._build_logit_biases(tok)
            self._generator = gen
            return gen
        except _MODEL_LOAD_ERRORS as e:
            recovery = self._classify_generative_recovery_action(str(e))
            self._record_degraded_fallback(str(e), recovery)
            logging.error(f"Failed to load generative model in generator property: {e}")
            return None

    @generator.setter
    def generator(self, value):
        self._generator = value
        self._explicit_generator = value is not None

    def _teardown_gguf_worker(
        self,
        *,
        clear_session_keys: bool = False,
        suppressed_exceptions: tuple[type[BaseException], ...] = (
            OSError,
            RuntimeError,
            ValueError,
            AttributeError,
        ),
        log_failures: bool = False,
    ) -> None:
        """Tear down GGUF IPC queues, worker process, and optional session keys."""
        self._gguf_active = False
        if clear_session_keys:
            self._gguf_session_crypto = None
            self._gguf_session_key = None

        for attr_name, label in (
            ("_gguf_input_queue", "input"),
            ("_gguf_output_queue", "output"),
        ):
            queue = getattr(self, attr_name, None)
            if queue:
                try:
                    cancel_join = getattr(queue, "cancel_join_thread", None)
                    if callable(cancel_join):
                        cancel_join()
                    close_fn = getattr(queue, "close", None)
                    if callable(close_fn):
                        close_fn()
                except suppressed_exceptions:
                    if log_failures:
                        logging.debug(
                            f"Closing GGUF {label} queue during unload failed",
                            exc_info=True,
                        )
                setattr(self, attr_name, None)

        gguf_proc = getattr(self, "_gguf_process", None)
        if gguf_proc:
            try:
                terminate_fn = getattr(gguf_proc, "terminate", None)
                if callable(terminate_fn):
                    terminate_fn()
                cooperative_join(gguf_proc, timeout=1.0)
                is_alive_fn = getattr(gguf_proc, "is_alive", None)
                if callable(is_alive_fn) and is_alive_fn():
                    kill_fn = getattr(gguf_proc, "kill", None)
                    if callable(kill_fn):
                        kill_fn()
                close_fn = getattr(gguf_proc, "close", None)
                if callable(close_fn):
                    close_fn()
            except suppressed_exceptions:
                if log_failures:
                    logging.debug(
                        "Terminating GGUF process during unload failed", exc_info=True
                    )
            self._gguf_process = None

    def unload(self):
        """Unload generative naming strategy model references and worker processes."""
        super().unload()
        self._gguf_failed = False
        self._gguf_restart_count = 0
        self._teardown_gguf_worker(
            clear_session_keys=True,
            suppressed_exceptions=(OSError, RuntimeError, ValueError, AttributeError),
            log_failures=True,
        )
        self._generator = None
        self._model_initialized = False

    def _handle_gguf_worker_failure(self, reason: str) -> None:
        """Tear down a timed-out or corrupted GGUF worker and apply bounded respawn."""
        self._teardown_gguf_worker(
            clear_session_keys=True,
            suppressed_exceptions=(OSError, RuntimeError, ValueError, AttributeError),
            log_failures=True,
        )
        restart_count = getattr(self, "_gguf_restart_count", 0) + 1
        self._gguf_restart_count = restart_count
        max_restarts = getattr(
            self, "_max_gguf_restarts", self._MAX_GGUF_WORKER_RESTARTS
        )
        if restart_count <= max_restarts:
            logging.warning(
                "Recycled GGUF worker after failure (%s); allowing respawn %d/%d on next cluster.",
                reason,
                restart_count,
                max_restarts,
            )
            self._model_initialized = False
            return

        degrade_reason = (
            f"GGUF worker failed repeatedly ({reason}); "
            f"degrading to fallback after {max_restarts} restarts."
        )
        logging.error(degrade_reason)
        self._record_degraded_fallback(degrade_reason, "CONFIGURE_GENERATIVE_MODEL")
        self._fallback_to_pytorch()

    def _is_custom_generative_path(self) -> bool:
        """Return True when ``self.model_path`` points to a user-supplied custom GGUF location."""
        if bool(getattr(self, "_custom_generative_path", False)):
            return True
        if not self.model_path:
            return False
        if os.path.isfile(self.model_path) and self.model_path.lower().endswith(
            ".gguf"
        ):
            return True
        env_gen_raw = (os.environ.get("GENERATIVE_NAMING_PATH") or "").strip()
        if env_gen_raw:
            try:
                resolved_self = os.path.abspath(str(self.model_path))
                resolved_env = os.path.abspath(env_gen_raw)
                if resolved_self == resolved_env or resolved_self.startswith(
                    resolved_env + os.sep
                ):
                    return True
            except (OSError, ValueError):
                return False
        return False

    def _classify_generative_recovery_action(self, error_msg: str = "") -> str:
        """Determine whether recovery requires installing ML extras or configuring local GGUF weights."""
        from app.core.downloader import (
            find_first_gguf_file,
            is_llama_cpp_available,
            validate_gguf_file,
        )

        lowered = (error_msg or "").lower()
        if any(
            token in lowered
            for token in (
                "no module named 'llama_cpp'",
                'no module named "llama_cpp"',
                "llama_cpp",
                "llama-cpp-python",
                "no module named 'transformers'",
                "no module named 'torch'",
            )
        ):
            return "INSTALL_ML_EXTRA"
        gguf_candidate = find_first_gguf_file(self.model_path)
        if gguf_candidate:
            valid_gguf, _ = validate_gguf_file(gguf_candidate)
            if valid_gguf and not is_llama_cpp_available():
                return "INSTALL_ML_EXTRA"
        return "CONFIGURE_GENERATIVE_MODEL"

    def _verify_gguf_weights_and_runtime(
        self, *, check_integrity: bool, raise_on_invalid: bool = False
    ) -> bool:
        """Validate local GGUF weights, optional registry integrity, and llama_cpp availability."""
        from app.core.downloader import (
            find_first_gguf_file,
            is_llama_cpp_available,
            validate_gguf_file,
        )
        from app.core.exceptions import ModelVerificationError

        gguf_file = find_first_gguf_file(self.model_path)
        valid_gguf, detail = validate_gguf_file(gguf_file)
        if not valid_gguf:
            if raise_on_invalid:
                raise ValueError(detail)
            self._record_degraded_fallback(detail, "CONFIGURE_GENERATIVE_MODEL")
            return False

        if check_integrity:
            from app.core.shared_registry import SharedModelRegistry

            if raise_on_invalid:
                SharedModelRegistry.get_instance().verify_integrity(
                    "generative_naming", str(self.model_path)
                )
            else:
                try:
                    SharedModelRegistry.get_instance().verify_integrity(
                        "generative_naming", self.model_path
                    )
                except (
                    ModelVerificationError,
                    OSError,
                    ValueError,
                    RuntimeError,
                ) as exc:
                    self._record_degraded_fallback(
                        str(exc), "CONFIGURE_GENERATIVE_MODEL"
                    )
                    return False

        if not is_llama_cpp_available():
            if raise_on_invalid:
                self._gguf_failed = True
            self._record_degraded_fallback(
                "Local GGUF weights verified, but llama-cpp-python is not installed. "
                "Install 'smart-autosorter[ml]'.",
                "INSTALL_ML_EXTRA",
            )
            return False

        return True

    def _validate_generative_runtime_before_plan(self) -> None:
        """Pre-validate local GGUF weights and runtime dependencies before plan generation."""
        from app.core.exceptions import ModelVerificationError

        self._refresh_implicit_model_path()
        self._reset_degradation_state()

        if not self.model_path or not os.path.exists(self.model_path):
            self._record_degraded_fallback(
                f"Generative GGUF model not configured or missing at '{self.model_path}'. "
                "Set GENERATIVE_NAMING_PATH to a local .gguf model.",
                "CONFIGURE_GENERATIVE_MODEL",
            )
            return

        if self._is_custom_generative_path():
            if not self._verify_gguf_weights_and_runtime(
                check_integrity=False, raise_on_invalid=False
            ):
                return
        elif is_gguf_model_dir(self.model_path):
            if not self._verify_gguf_weights_and_runtime(
                check_integrity=True, raise_on_invalid=False
            ):
                return
        else:
            try:
                from app.core.shared_registry import SharedModelRegistry

                SharedModelRegistry.get_instance().verify_integrity(
                    "generative_naming", self.model_path
                )
            except (ModelVerificationError, OSError, ValueError, RuntimeError) as exc:
                self._record_degraded_fallback(
                    str(exc), self._classify_generative_recovery_action(str(exc))
                )
                return

        self._gguf_failed = False
        try:
            from app.core.shared_registry import SharedModelRegistry

            registry = SharedModelRegistry.get_instance()
            if registry.get_model_health("generative_naming").get("status") in (
                "DEGRADED_FALLBACK",
                "FAILED",
            ):
                registry.record_model_health("generative_naming", status="HEALTHY")
        except (OSError, RuntimeError, ValueError):
            return

    def _record_degraded_fallback(
        self, reason: str, recovery_action: str = "CONFIGURE_GENERATIVE_MODEL"
    ) -> None:
        """Mark strategy and shared model registry health as DEGRADED_FALLBACK."""
        self.is_degraded = True
        self.degradation_state = "DEGRADED_FALLBACK"
        self.degradation_reason = reason
        self.suggested_recovery_action = recovery_action
        try:
            from app.core.shared_registry import SharedModelRegistry

            SharedModelRegistry.get_instance().record_model_health(
                "generative_naming",
                status="DEGRADED_FALLBACK",
                failure_reason=reason,
                suggested_recovery_action=recovery_action,
            )
        except (OSError, RuntimeError, ValueError):
            return

    def _init_model(self):
        if not self._is_ai_consent_granted():
            self._teardown_for_missing_consent()
            return
        self._model_initialized = True

        if not self._gguf_failed and is_gguf_model_dir(self.model_path):
            try:
                from app.core.shared_registry import SharedModelRegistry

                if not self._verify_gguf_weights_and_runtime(
                    check_integrity=not self._is_custom_generative_path(),
                    raise_on_invalid=True,
                ):
                    return

                self._gguf_active = True
                self._gguf_session_crypto = EphemeralSessionCrypto()
                self._gguf_session_key = self._gguf_session_crypto.session_key
                self._gguf_input_queue = multiprocessing.Queue()
                self._gguf_output_queue = multiprocessing.Queue()

                try:
                    n_threads = SharedModelRegistry.get_instance().get_thread_limit()
                except (OSError, RuntimeError, ValueError):
                    n_threads = os.cpu_count() or multiprocessing.cpu_count() or 2

                self._gguf_process = multiprocessing.Process(
                    target=gguf_worker_main,
                    args=(
                        self.model_path,
                        self._gguf_input_queue,
                        self._gguf_output_queue,
                        n_threads,
                        self._gguf_session_key,
                    ),
                )
                self._gguf_process.start()

                raw_res = cooperative_queue_get(self._gguf_output_queue, timeout=10.0)
                gguf_key = getattr(self, "_gguf_session_key", None)
                if isinstance(raw_res, bytes) and gguf_key:
                    res = decrypt_ipc_payload(raw_res, gguf_key)
                else:
                    res = raw_res
                if not isinstance(res, dict) or "error" in res:
                    raise RuntimeError(
                        res.get("error")
                        if isinstance(res, dict)
                        else "Unknown initialization error"
                    )
                self.is_degraded = False
                self.degradation_state = "HEALTHY"
                self.degradation_reason = None
                self.suggested_recovery_action = None
                SharedModelRegistry.get_instance().record_model_health(
                    "generative_naming", status="HEALTHY"
                )
                return
            except _MODEL_LOAD_ERRORS as e:
                logging.error(f"GGUF initialization failed: {e}")
                recovery = self._classify_generative_recovery_action(str(e))
                self._record_degraded_fallback(
                    f"GGUF initialization failed: {e}", recovery
                )
                self._fallback_to_pytorch()
                return

        self._init_pytorch_model()

    def _fallback_to_pytorch(self):
        self._gguf_failed = True
        self._teardown_gguf_worker(
            clear_session_keys=False,
            suppressed_exceptions=(Exception,),
            log_failures=False,
        )

        if (
            not self.model_path
            or (
                os.path.isdir(self.model_path)
                and not os.path.exists(os.path.join(self.model_path, "config.json"))
            )
            or os.path.isfile(self.model_path)
        ):
            from app.core.path_utils import get_meipass_dir

            candidates = self._iter_generative_bundle_paths(
                include_model_bundles=False,
                use_executable_when_packaged=True,
            )
            has_mei = bool(get_meipass_dir())
            if has_mei and candidates and os.path.exists(candidates[0]):
                self.model_path = candidates[0]

            fallback_candidates = candidates[1:] if has_mei else candidates
            if (
                not self.model_path
                or os.path.isfile(self.model_path)
                or not os.path.exists(os.path.join(self.model_path, "config.json"))
            ):
                for candidate in fallback_candidates:
                    if os.path.exists(candidate):
                        self.model_path = candidate
                        break
                else:
                    if not self._gguf_failed:
                        self.model_path = None

        self._init_pytorch_model()

    def _resolve_embedding_model_path(self) -> str | None:
        """Resolve the ONNX embedding directory without ever returning a GGUF path."""
        explicit_embedding = getattr(self, "embedding_model_path", None)
        if isinstance(explicit_embedding, str) and explicit_embedding.strip():
            return explicit_embedding

        from app.core.downloader import resolve_active_model_dir

        active_onnx_dir = resolve_active_model_dir()
        if active_onnx_dir:
            return active_onnx_dir

        legacy_path = getattr(self, "model_path", None)
        if (
            isinstance(legacy_path, str)
            and legacy_path.strip()
            and not self._is_custom_generative_path()
            and not legacy_path.lower().endswith(".gguf")
            and not is_gguf_model_dir(legacy_path)
        ):
            return legacy_path
        return None

    def _create_ready_embedding_manager(
        self,
        db: Any,
        *,
        error_message: str = "Failed to initialize SemanticEmbeddingManager for strategy",
    ) -> Any | None:
        """Create a SemanticEmbeddingManager if non-mock and not reconstructing."""
        embedding_path = self._resolve_embedding_model_path()
        if not embedding_path:
            return None
        try:
            from app.core.semantic_embeddings import SemanticEmbeddingManager

            embedding_manager = SemanticEmbeddingManager(db, model_path=embedding_path)
            if (
                not embedding_manager.is_mock
                and getattr(embedding_manager, "is_degraded", False) is not True
                and not embedding_manager.is_reconstruction_active()
            ):
                return embedding_manager
        except _MODEL_LOAD_ERRORS as e:
            logging.error(f"{error_message}: {e}")
        return None

    @staticmethod
    def _filter_cluster_documents(documents: list, *, sanitize: bool = False) -> list:
        """Filter out empty and ``[STATUS:`` documents, optionally sanitizing text."""
        if sanitize:
            filtered = [
                cleaned
                for doc in documents
                if doc
                and not doc.startswith("[STATUS:")
                and (cleaned := sanitize_text(doc)).strip()
            ]
            if not filtered:
                return [sanitize_text(doc) for doc in documents if doc]
            return filtered
        filtered = [
            doc
            for doc in documents
            if doc and not doc.startswith("[STATUS:") and doc.strip()
        ]
        return filtered if filtered else documents

    def _get_cached_all_documents(self, db: Any, base_dir: str) -> list[Any]:
        """Return verified non-sensitive documents from ``db.get_all_documents``, cached per plan when ``_historical_tfidf_cache`` is active."""
        cache = getattr(self, "_historical_tfidf_cache", None)
        cache_key = ("all_documents", id(db), base_dir, True, True)
        if cache is not None and cache_key in cache:
            return cache[cache_key]
        try:
            all_docs = list(
                db.get_all_documents(
                    base_dir, verified_only=True, exclude_sensitive=True
                )
            )
        except TypeError:
            try:
                all_docs = list(db.get_all_documents(base_dir, verified_only=True))
            except TypeError:
                all_docs = list(db.get_all_documents(base_dir))
        if cache is not None:
            cache[cache_key] = all_docs
        return all_docs

    @staticmethod
    def _get_excluded_exemplar_filepaths(db: Any, base_dir: str | None) -> set[str]:
        """Return normalized filepaths excluded from historical exemplars when DB supports it."""
        if not db or not base_dir:
            return set()
        getter = getattr(db, "get_excluded_exemplar_filepaths", None)
        if not callable(getter):
            return set()
        try:
            return set(getter(base_dir))
        except _DB_QUERY_ERRORS as e:
            logging.debug("Failed to load excluded exemplar filepaths: %s", e)
            return set()

    def _get_or_build_routing_tfidf_model(
        self,
        pre_fetched_corpus: Any,
        db: Any,
        base_dir: str | None,
    ) -> tuple[Any, list[str], Any, Any] | None:
        """Lazily fit and cache the routing historical TF-IDF vectorizer and folder centroids once per plan."""
        from collections import defaultdict

        import numpy as np

        cache = getattr(self, "_historical_tfidf_cache", None)
        cache_key = ("routing_tfidf", id(pre_fetched_corpus), id(db), base_dir)
        if cache is not None and cache_key in cache:
            return cache[cache_key]

        historical_folder_texts: dict[str, list[str]] = defaultdict(list)
        if pre_fetched_corpus is not None:
            excluded_fps = self._get_excluded_exemplar_filepaths(db, base_dir)
            for ex in pre_fetched_corpus.get("examples", []):
                fp = ex.get("filepath") or ""
                if excluded_fps and fp.replace("\\", "/") in excluded_fps:
                    continue
                folder = ex.get("user_verified_target_path")
                text = ex.get("text")
                if folder and text:
                    historical_folder_texts[folder].append(text)
        elif db and base_dir:
            try:
                all_docs = self._get_cached_all_documents(db, base_dir)
                for doc in all_docs:
                    if len(doc) > 3 and doc[1] and doc[3]:
                        folder = doc[3]
                        text = doc[1]
                        if folder and text and not text.startswith("[STATUS:"):
                            historical_folder_texts[folder].append(text)
            except _DB_QUERY_ERRORS as e:
                logging.error(f"Failed to query historical docs for TF-IDF: {e}")
                return None

        if not historical_folder_texts:
            if cache is not None:
                cache[cache_key] = None
            return None

        try:
            all_texts: list[str] = []
            folder_slices: list[tuple[str, int, int]] = []
            for folder, texts in historical_folder_texts.items():
                start_idx = len(all_texts)
                for text in texts:
                    sanitized_t = sanitize_text(text or "")
                    if sanitized_t and not sanitized_t.startswith("[STATUS:"):
                        all_texts.append(sanitized_t)
                if len(all_texts) > start_idx:
                    folder_slices.append((folder, start_idx, len(all_texts)))

            if not all_texts:
                if cache is not None:
                    cache[cache_key] = None
                return None

            from sklearn.feature_extraction.text import TfidfVectorizer

            hist_vectorizer = TfidfVectorizer(
                stop_words=list(self.stop_words)
                if getattr(self, "stop_words", None)
                else "english",
                max_features=1000,
            )
            hist_X = hist_vectorizer.fit_transform(all_texts)

            folders = [folder for folder, _, _ in folder_slices]
            centroids_matrix = np.array(
                [
                    np.asarray(hist_X[start:end].mean(axis=0), dtype=np.float32).ravel()
                    for _, start, end in folder_slices
                ],
                dtype=np.float32,
            )
            centroids_norms = np.linalg.norm(centroids_matrix, axis=1)
            result = (hist_vectorizer, folders, centroids_matrix, centroids_norms)
            if cache is not None:
                cache[cache_key] = result
            return result
        except _VECTOR_COMPUTE_ERRORS as e:
            logging.error(f"Failed to compute historical TF-IDF vectors: {e}")
            return None

    def _get_or_build_sqlite_tfidf_index(
        self,
        db: Any,
        base_dir: str,
    ) -> tuple[dict[str, int], dict[str, float], Any, list[dict[str, Any]]] | None:
        """Load and normalize the SQLite incremental TF-IDF index once per plan."""
        import math
        from collections import defaultdict

        import numpy as np

        cache = getattr(self, "_historical_tfidf_cache", None)
        cache_key = ("sqlite_tfidf_index", id(db), base_dir)
        if cache is not None and cache_key in cache:
            return cache[cache_key]

        # 1. Retrieve the incremental TF-IDF matrix cache before stats
        cached_matrix_rows = db.get_tfidf_matrix_cache(base_dir)
        if cached_matrix_rows:
            try:
                N, top_terms, doc_terms, doc_metadata = db._get_tfidf_stats_selective(
                    base_dir,
                    include_doc_terms=False,
                    include_metadata=True,
                    exclude_sensitive=True,
                )
            except TypeError:
                N, top_terms, doc_terms, doc_metadata = db._get_tfidf_stats_selective(
                    base_dir,
                    include_doc_terms=False,
                    include_metadata=True,
                )
        else:
            try:
                N, top_terms, doc_terms, doc_metadata = db.get_tfidf_stats(
                    base_dir, exclude_sensitive=True
                )
            except TypeError:
                N, top_terms, doc_terms, doc_metadata = db.get_tfidf_stats(base_dir)

        if not (N > 0 and top_terms):
            if cache is not None:
                cache[cache_key] = None
            return None

        # Build vocabulary mapping and IDF weights
        vocab = {term: idx for idx, (term, df) in enumerate(top_terms)}
        idf_weights = {term: math.log((1 + N) / (1 + df)) + 1 for term, df in top_terms}

        hist_vectors = []
        historical_examples_meta = []

        if cached_matrix_rows:
            doc_weights = defaultdict(list)
            for filepath, term, weight in cached_matrix_rows:
                doc_weights[filepath].append((term, weight))

            for filepath, target_path in doc_metadata.items():
                weights = doc_weights.get(filepath)
                if not weights:
                    continue
                vec = np.zeros(len(vocab))
                for term, weight in weights:
                    if term in vocab:
                        vec[vocab[term]] = weight
                norm = np.linalg.norm(vec)
                if norm > 0:
                    vec = vec / norm
                hist_vectors.append(vec)
                historical_examples_meta.append(
                    {"filepath": filepath, "target_path": target_path}
                )
        else:
            doc_tfs = defaultdict(list)
            for filepath, term, tf in doc_terms:
                doc_tfs[filepath].append((term, tf))

            for filepath, target_path in doc_metadata.items():
                tfs = doc_tfs.get(filepath)
                if not tfs:
                    continue
                vec = np.zeros(len(vocab))
                for term, tf in tfs:
                    if term in vocab:
                        idx = vocab[term]
                        tf_weight = 1 + math.log(tf)
                        vec[idx] = tf_weight * idf_weights[term]
                norm = np.linalg.norm(vec)
                if norm > 0:
                    vec = vec / norm
                hist_vectors.append(vec)
                historical_examples_meta.append(
                    {"filepath": filepath, "target_path": target_path}
                )
            db.update_tfidf_matrix_cache(base_dir)

        if not hist_vectors:
            if cache is not None:
                cache[cache_key] = None
            return None

        result = (
            vocab,
            idf_weights,
            np.array(hist_vectors),
            historical_examples_meta,
        )
        if cache is not None:
            cache[cache_key] = result
        return result

    def _rank_tfidf_historical_examples(
        self,
        historical_examples: list[dict[str, Any]],
        filtered_documents: list,
        *,
        error_context: str = "fallback",
        cache_key: Any = None,
    ) -> list[tuple[dict[str, Any], Any]]:
        """Rank historical examples against ``filtered_documents`` via sublinear TF-IDF cosine similarity."""
        if not historical_examples:
            return []
        try:
            from sklearn.feature_extraction.text import TfidfVectorizer
            from sklearn.metrics.pairwise import cosine_similarity

            cache = getattr(self, "_historical_tfidf_cache", None)
            full_cache_key = (
                ("rank_tfidf_model", cache_key)
                if cache is not None and cache_key is not None
                else None
            )
            cached_model = (
                cache.get(full_cache_key)
                if cache is not None and full_cache_key is not None
                else None
            )

            if cached_model is not None:
                vectorizer, hist_vectors = cached_model
            else:
                # Limit vocabulary features to 1,000 to keep CPU search speeds fast and minimize latency
                stop_words_list = (
                    list(self.stop_words)
                    if getattr(self, "stop_words", None)
                    else "english"
                )
                # Apply sublinear (logarithmic) term-frequency scaling to dampen highly repetitive terms
                vectorizer = TfidfVectorizer(
                    stop_words=stop_words_list,
                    max_features=1000,
                    sublinear_tf=True,
                )

                hist_texts = [
                    sanitize_text(ex["text"] or "") for ex in historical_examples
                ]
                # Fit vocabulary and IDF weights exclusively using historical document data to prevent target-driven weight warping
                hist_vectors = vectorizer.fit_transform(hist_texts)
                if cache is not None and full_cache_key is not None:
                    cache[full_cache_key] = (vectorizer, hist_vectors)

            target_text = sanitize_text(" ".join(filtered_documents or []))
            target_vector = vectorizer.transform([target_text])

            similarities = cosine_similarity(target_vector, hist_vectors).flatten()
            sorted_indices = similarities.argsort()[::-1]

            top_examples: list[tuple[dict[str, Any], Any]] = []
            for idx in sorted_indices:
                if similarities[idx] >= 0.1:
                    top_examples.append((historical_examples[idx], similarities[idx]))
                    if len(top_examples) >= 3:
                        break
            return top_examples
        except _VECTOR_COMPUTE_ERRORS as e:
            logging.error(
                f"Error querying TF-IDF historical examples in {error_context}: {e}"
            )
            return []

    @staticmethod
    def _format_few_shot_context(
        examples: list[tuple[dict[str, Any], Any]],
        *,
        fallback_to_basename: bool = False,
        folder_key: str = "target_path",
        doc_snippets: dict[str, Any] | None = None,
    ) -> str:
        """Format ranked historical exemplars into a few-shot prompt context block."""
        if not examples:
            return ""
        few_shot_lines = [
            "Here are some historical examples of documents and their corresponding user-corrected folder names:"
        ]
        for ex_idx, (ex, _sim) in enumerate(examples):
            if doc_snippets is not None:
                fp = ex["filepath"].replace("\\", "/")
                raw_snippet = doc_snippets.get(fp)
                snippet = (
                    raw_snippet[:500].replace("\n", " ").strip() if raw_snippet else ""
                )
            else:
                # Language model prompt context safety: truncate to 500 characters
                snippet = (ex.get("text") or "")[:500].replace("\n", " ").strip()
            if fallback_to_basename and not snippet:
                snippet = os.path.basename(ex["filepath"])

            raw_folder_name = str(ex[folder_key] or "")
            folder_name = " ".join(raw_folder_name.split())[
                :_MAX_FEW_SHOT_FOLDER_NAME_CHARS
            ].strip()
            few_shot_lines.append(
                f"Example {ex_idx + 1}:\nDocument: {snippet}\nFolder Name: {folder_name}"
            )
        return "\n\n".join(few_shot_lines) + "\n\n"

    def _sanitize_or_fallback_folder_name(self, candidate: str, documents: list) -> str:
        """Sanitize secrets, PII, and OS path characters, or fall back to TF-IDF keywords."""
        import string

        from app.core.path_utils import sanitize_name, scrub_pii_from_filename
        from app.core.text_utils import sanitize_secret_patterns

        cleaned = sanitize_secret_patterns(candidate)
        cleaned = scrub_pii_from_filename(cleaned)
        cleaned = " ".join(cleaned.split()).strip(string.punctuation).strip()
        if cleaned and len(cleaned) >= 2:
            safe_name = sanitize_name(cleaned)
            if safe_name and len(safe_name) >= 2 and safe_name != "Unnamed_safe":
                return safe_name
        return super()._get_cluster_keywords(documents)

    def _init_pytorch_model(self):
        if not self._is_ai_consent_granted():
            self._teardown_for_missing_consent()
            return
        self._model_initialized = True
        if self._generator is not None:
            return
        prior_gguf_recovery = (
            self.suggested_recovery_action
            if self._gguf_failed and self.is_degraded
            else None
        )
        prior_gguf_reason = (
            self.degradation_reason if self._gguf_failed and self.is_degraded else None
        )
        if (
            not self.model_path
            or not os.path.exists(self.model_path)
            or os.path.isfile(self.model_path)
        ):
            reason = prior_gguf_reason or (
                f"Offline model bundle not found: '{self.model_path}'."
                if self.model_path
                else "Offline generative model bundle not found in local or user directories."
            )
            logging.warning(reason)
            if not is_prompt_dump_enabled():
                self._record_degraded_fallback(
                    reason, prior_gguf_recovery or "CONFIGURE_GENERATIVE_MODEL"
                )
            return

        from app.core.shared_registry import SharedModelRegistry

        registry = SharedModelRegistry.get_instance()
        try:
            generator, task, tokenizer = registry.get_generative_model(self.model_path)
            if generator is None:
                if not is_prompt_dump_enabled():
                    fail_reason = (
                        prior_gguf_reason
                        or f"Failed to initialize generative model at '{self.model_path}'"
                    )
                    self._record_degraded_fallback(
                        fail_reason,
                        prior_gguf_recovery
                        or self._classify_generative_recovery_action(fail_reason),
                    )
                self._generator = None
                return
            self._generator = generator
            self.task = task
            if tokenizer:
                self.token_biases = self._build_logit_biases(tokenizer)
            self.is_degraded = False
            self.degradation_state = "HEALTHY"
            self.degradation_reason = None
            self.suggested_recovery_action = None
            registry.record_model_health("generative_naming", status="HEALTHY")
        except _MODEL_LOAD_ERRORS as e:
            logging.error(f"Failed to load generative model via shared registry: {e}")
            if not is_prompt_dump_enabled():
                fail_reason = prior_gguf_reason or str(e)
                self._record_degraded_fallback(
                    fail_reason,
                    prior_gguf_recovery
                    or self._classify_generative_recovery_action(str(e)),
                )
            self._generator = None

    def _run_prompt(
        self,
        prompt: str,
        max_tokens: int,
        grammar: str | None = None,
        stop: list[str] | str | None = None,
        stop_sequences: list[str] | str | None = None,
    ) -> str:
        stop_seqs = stop if stop is not None else stop_sequences

        if not self._is_ai_consent_granted():
            self._teardown_for_missing_consent()
            return ""

        if is_prompt_dump_enabled():
            dump_file = os.environ.get("PROMPT_DUMP_FILE")
            try:
                target_path = validate_prompt_dump_path(dump_file)
                scrubbed_prompt = scrub_prompt_text(prompt)
                parent_dir = target_path.parent
                if parent_dir:
                    parent_dir.mkdir(parents=True, exist_ok=True)
                with open(target_path, "a", encoding="utf-8") as f:
                    f.write(scrubbed_prompt + "\n===PROMPT_END===\n")
                return "Mock Generated Folder Name"
            except (OSError, ValueError, RuntimeError) as e:
                logging.warning(f"Failed to write prompt dump to '{dump_file}': {e}")

        prompt = scrub_inference_prompt(prompt)

        if self._gguf_active and not self._gguf_failed:
            if not self._gguf_process or not self._gguf_process.is_alive():
                logging.error("GGUF process died unexpectedly")
                self._fallback_to_pytorch()
            else:
                request_id = uuid.uuid4().hex
                try:
                    task_data: dict[str, Any] | bytes = {
                        "request_id": request_id,
                        "prompt": prompt,
                        "max_tokens": max_tokens,
                        "grammar": grammar,
                    }
                    if stop_seqs is not None:
                        task_data["stop"] = stop_seqs
                    gguf_key = getattr(self, "_gguf_session_key", None)
                    if gguf_key:
                        task_data = encrypt_ipc_payload(task_data, gguf_key)
                    # _init_model created the queue when it set _gguf_active.
                    cast("multiprocessing.Queue", self._gguf_input_queue).put(task_data)
                    estimated_tokens = _estimate_prompt_tokens(prompt)
                    timeout = max(8.0, min(60.0, 8.0 + (estimated_tokens / 20.0)))
                    deadline = time.monotonic() + timeout
                    remaining = timeout
                    while True:
                        raw_res = cooperative_queue_get(
                            self._gguf_output_queue, timeout=remaining
                        )
                        if isinstance(raw_res, bytes) and gguf_key:
                            try:
                                res = decrypt_ipc_payload(raw_res, gguf_key)
                            except (CryptoError, ValueError, TypeError) as dec_err:
                                raise _CorruptedWorkerFrameError(
                                    f"Failed to decrypt GGUF IPC response: {dec_err}"
                                ) from dec_err
                        else:
                            res = raw_res
                        if not isinstance(res, dict):
                            raise _CorruptedWorkerFrameError(
                                "Corrupted non-dict GGUF IPC response"
                            )
                        if "request_id" in res and res["request_id"] != request_id:
                            logging.warning(
                                "Discarding stale GGUF IPC response (expected=%s, got=%s)",
                                request_id,
                                res.get("request_id"),
                            )
                            remaining = deadline - time.monotonic()
                            if remaining <= 0:
                                raise queue.Empty
                            continue
                        break

                    if "error" in res:
                        err_msg = res.get("error") or "Unknown worker error"
                        raise RuntimeError(f"Worker constraint failure: {err_msg}")
                    if "text" not in res or not isinstance(res["text"], str):
                        raise _CorruptedWorkerFrameError(
                            "Null or incomplete GGUF IPC response"
                        )
                    return res["text"]
                except queue.Empty as e:
                    logging.error("GGUF worker timed out waiting for response")
                    self._handle_gguf_worker_failure("timeout waiting for GGUF worker")
                    raise RuntimeError(
                        "Generative naming worker failure: GGUF worker timed out"
                    ) from e
                except _CorruptedWorkerFrameError as e:
                    logging.error(f"GGUF worker returned corrupted IPC frame: {e}")
                    self._handle_gguf_worker_failure(str(e))
                    raise RuntimeError(f"Generative naming worker failure: {e}") from e
                except _IPC_IO_ERRORS as e:
                    if isinstance(e, RuntimeError) and str(e).startswith(
                        "Worker constraint failure:"
                    ):
                        logging.error(f"GGUF worker failed: {e}")
                        raise RuntimeError(
                            f"Generative naming worker failure: {e}"
                        ) from e
                    logging.error(f"GGUF worker IPC error: {e}")
                    self._handle_gguf_worker_failure(str(e))
                    raise RuntimeError(f"Generative naming worker failure: {e}") from e

        if self.generator is None:
            return ""

        try:
            torch = sys.modules.get("torch")
            if torch is None:
                import torch

            from app.core.shared_registry import SharedModelRegistry

            if hasattr(torch, "set_num_threads"):
                torch.set_num_threads(
                    SharedModelRegistry.get_instance().get_thread_limit()
                )
        except (ImportError, OSError, RuntimeError, ValueError, AttributeError):
            torch = None

        try:
            from transformers import LogitsProcessorList
        except (ImportError, OSError, RuntimeError, AttributeError):
            LogitsProcessorList = _LogitsProcessorList

        logits_processor = LogitsProcessorList()
        if getattr(self, "token_biases", None):
            logits_processor.append(NegativeLogitBiasProcessor(self.token_biases))

        if self.task == "text-generation":
            res = self.generator(
                prompt,
                max_new_tokens=max_tokens,
                num_return_sequences=1,
                return_full_text=False,
                logits_processor=logits_processor,
            )
        else:
            res = self.generator(
                prompt,
                max_new_tokens=max_tokens,
                num_return_sequences=1,
                logits_processor=logits_processor,
            )
        return res[0]["generated_text"]

    def _should_bias_token(self, token_str: str) -> bool:
        return _should_bias_token(token_str)

    def _build_logit_biases(self, tokenizer):
        token_biases = {}
        try:
            vocab = tokenizer.get_vocab()
            for token_str, token_id in vocab.items():
                if self._should_bias_token(token_str):
                    token_biases[token_id] = -100.0
        except (AttributeError, RuntimeError, TypeError, ValueError):
            try:
                vocab_size = getattr(tokenizer, "vocab_size", None)
                if vocab_size is None:
                    vocab_size = len(tokenizer)
                for token_id in range(vocab_size):
                    token_str = tokenizer.convert_ids_to_tokens(token_id)
                    if isinstance(token_str, str) and self._should_bias_token(
                        token_str
                    ):
                        token_biases[token_id] = -100.0
            except (AttributeError, RuntimeError, TypeError, ValueError) as e:
                logging.error(f"Failed to build logit biases: {e}")
        return token_biases

    def set_db_context(self, db, base_dir):
        """Set the database and base directory context for historical queries."""
        self.db = db
        self.base_dir = base_dir

    def _get_cluster_keywords(self, documents: list) -> str:
        from collections import defaultdict

        import numpy as np

        if not documents:
            return "Miscellaneous"

        # Coherence routing & Offline Similarity matching layer
        cached_decrypted_db_rows = None
        resolved_embedding_path = self._resolve_embedding_model_path()
        if resolved_embedding_path or getattr(self, "model_path", None):
            db = getattr(self, "db", None)
            base_dir = getattr(self, "base_dir", None)
            embedding_manager = None
            use_semantic = False

            pre_fetched_corpus = getattr(self, "pre_fetched_corpus", None)
            if pre_fetched_corpus is not None:
                model_metadata = pre_fetched_corpus.get("model_metadata")
                if model_metadata and resolved_embedding_path:
                    dummy_db = InMemoryDBMock(model_metadata)
                    embedding_manager = self._create_ready_embedding_manager(
                        dummy_db,
                        error_message="Failed to initialize SemanticEmbeddingManager in child process",
                    )
                    use_semantic = embedding_manager is not None
            elif db and resolved_embedding_path:
                embedding_manager = self._create_ready_embedding_manager(
                    db,
                    error_message="Failed to initialize SemanticEmbeddingManager for strategy",
                )
                use_semantic = embedding_manager is not None

            filtered_documents = self._filter_cluster_documents(
                documents, sanitize=True
            )

            cluster_vectors = []
            if use_semantic and embedding_manager:
                try:
                    cluster_vectors = [
                        embedding_manager.get_embedding(doc)
                        for doc in filtered_documents
                    ]
                except _VECTOR_COMPUTE_ERRORS as e:
                    logging.error(f"Failed to generate embeddings: {e}")
                    cluster_vectors = []

            if not use_semantic or not cluster_vectors:
                try:
                    from sklearn.feature_extraction.text import TfidfVectorizer

                    vectorizer = TfidfVectorizer(
                        stop_words=list(self.stop_words)
                        if getattr(self, "stop_words", None)
                        else "english",
                        max_features=1000,
                    )
                    safe_docs = [
                        sanitize_text(doc) if doc else "" for doc in filtered_documents
                    ]
                    X = vectorizer.fit_transform(safe_docs)
                    cluster_vectors = [row.toarray()[0] for row in X]
                except _VECTOR_COMPUTE_ERRORS as e:
                    logging.error(
                        f"Failed to generate TF-IDF vectors for coherence: {e}"
                    )
                    cluster_vectors = []

            if cluster_vectors:
                try:

                    def cosine_sim(v1, v2):
                        v1_arr = np.array(v1)
                        v2_arr = np.array(v2)
                        norm1 = np.linalg.norm(v1_arr)
                        norm2 = np.linalg.norm(v2_arr)
                        if norm1 == 0 or norm2 == 0:
                            return 0.0
                        return float(np.dot(v1_arr, v2_arr) / (norm1 * norm2))

                    # Calculate cluster centroid
                    cluster_centroid = np.mean(cluster_vectors, axis=0)

                    # Calculate cohesion score: average cosine similarity of each doc to the centroid
                    coherences = [
                        cosine_sim(v, cluster_centroid) for v in cluster_vectors
                    ]
                    cohesion_score = np.mean(coherences) if coherences else 1.0

                    # Check cohesion score threshold
                    if cohesion_score < 0.3:
                        self._last_cohesion_score = float(cohesion_score)
                        logging.info(
                            f"Cohesion score {cohesion_score:.4f} is below 0.3. Routing to 'Review Required' without initiating generative model."
                        )
                        return "Review Required"

                    # Compare against a history of user-verified folder vectors to determine semantic similarity
                    historical_folder_vectors = defaultdict(list)
                    if pre_fetched_corpus is not None:
                        excluded_fps = self._get_excluded_exemplar_filepaths(
                            db, base_dir
                        )
                        prefetched_sig = (
                            pre_fetched_corpus.get("model_metadata") or {}
                        ).get("active_model_signature")
                        prefetched_sig_matches = embedding_manager is not None and (
                            prefetched_sig is None
                            or prefetched_sig == embedding_manager.signature
                        )
                        for ex in pre_fetched_corpus.get("examples", []):
                            fp = ex.get("filepath") or ""
                            if excluded_fps and fp.replace("\\", "/") in excluded_fps:
                                continue
                            folder = ex.get("user_verified_target_path")
                            v = ex.get("vector")
                            if (
                                use_semantic
                                and embedding_manager is not None
                                and prefetched_sig_matches
                            ):
                                if folder and v:
                                    if embedding_manager.validate_vector_dimension(v):
                                        historical_folder_vectors[folder].append(v)
                    elif (
                        use_semantic
                        and embedding_manager is not None
                        and db
                        and base_dir
                        and callable(
                            getattr(db, "get_verified_historical_vectors", None)
                        )
                    ):
                        try:
                            try:
                                decrypted_results = list(
                                    db.get_verified_historical_vectors(
                                        base_dir,
                                        include_unvectorized=False,
                                        track_corrupted=True,
                                        exclude_sensitive=True,
                                        active_model_signature=embedding_manager.signature,
                                    )
                                )
                            except TypeError:
                                try:
                                    decrypted_results = list(
                                        db.get_verified_historical_vectors(
                                            base_dir,
                                            include_unvectorized=False,
                                            track_corrupted=True,
                                            exclude_sensitive=True,
                                        )
                                    )
                                except TypeError:
                                    decrypted_results = list(
                                        db.get_verified_historical_vectors(
                                            base_dir,
                                            include_unvectorized=False,
                                            track_corrupted=True,
                                        )
                                    )
                            cached_decrypted_db_rows = decrypted_results

                            for _filepath, folder, v in decrypted_results:
                                if (
                                    folder
                                    and v is not None
                                    and use_semantic
                                    and embedding_manager is not None
                                    and embedding_manager.validate_vector_dimension(v)
                                ):
                                    historical_folder_vectors[folder].append(v)
                        except _DB_QUERY_ERRORS as e:
                            logging.error(
                                f"Failed to query historical folder vectors: {e}"
                            )

                    # Calculate historical folder centroids and best match similarity
                    folders: list[str] = []
                    centroids_matrix: Any = None
                    centroids_norms: Any = None

                    if not use_semantic:
                        routing_tfidf = self._get_or_build_routing_tfidf_model(
                            pre_fetched_corpus, db, base_dir
                        )
                        if routing_tfidf is not None:
                            (
                                hist_vectorizer,
                                folders,
                                centroids_matrix,
                                centroids_norms,
                            ) = routing_tfidf
                            curr_X = hist_vectorizer.transform(
                                [sanitize_text(d) for d in filtered_documents]
                            )
                            cluster_centroid = np.asarray(curr_X.mean(axis=0)).ravel()
                    else:
                        historical_folder_centroids = {}
                        for folder, vecs in historical_folder_vectors.items():
                            if vecs:
                                historical_folder_centroids[folder] = np.asarray(
                                    vecs, dtype=np.float32
                                ).mean(axis=0)
                        if historical_folder_centroids:
                            folders = list(historical_folder_centroids.keys())
                            centroids_matrix = np.array(
                                [historical_folder_centroids[f] for f in folders],
                                dtype=np.float32,
                            )
                            centroids_norms = np.linalg.norm(centroids_matrix, axis=1)

                    best_match_folder = None
                    best_match_similarity = -1.0

                    if folders:
                        c_norm = float(np.linalg.norm(cluster_centroid))

                        if c_norm > 0:
                            dot_products = centroids_matrix @ np.asarray(
                                cluster_centroid, dtype=np.float32
                            )
                            denom = centroids_norms * c_norm
                            denom = np.where(denom == 0, 1.0, denom)
                            sims = dot_products / denom
                            sims = np.where(centroids_norms == 0, 0.0, sims)

                            best_idx = int(np.argmax(sims))
                            best_match_similarity = float(sims[best_idx])
                            best_match_folder = folders[best_idx]

                    # Apply thresholds to routing
                    if folders:
                        if best_match_similarity >= 0.85:
                            logging.info(
                                f"High-confidence match: {best_match_folder} (similarity {best_match_similarity:.4f} >= 0.85). Bypassing generative."
                            )
                            return self._sanitize_or_fallback_folder_name(
                                cast(str, best_match_folder), documents
                            )

                        if best_match_similarity < 0.3:
                            logging.info(
                                f"Similarity match {best_match_similarity:.4f} is below 0.3. Bypassing generative and fallback to TF-IDF naming."
                            )
                            return super()._get_cluster_keywords(documents)

                        logging.info(
                            f"Similarity match {best_match_similarity:.4f} falls between 0.3 and 0.85. Proceeding with generative model naming."
                        )
                    else:
                        logging.info("Proceeding with generative model naming.")
                except Exception as e:
                    logging.error(
                        f"Error in coherence/similarity routing layer: {e}",
                        exc_info=True,
                    )

        if not getattr(self, "_model_initialized", False):
            self._init_model()

        if (
            self.generator is None
            and not (self._gguf_active and not self._gguf_failed)
            and not is_prompt_dump_enabled()
        ):
            return super()._get_cluster_keywords(documents)

        db = getattr(self, "db", None)
        base_dir = getattr(self, "base_dir", None)
        use_semantic = False
        top_examples = []
        few_shot_context = ""
        # Filter out non-textual attachments and skipped/unsupported files from target documents
        filtered_documents = self._filter_cluster_documents(documents, sanitize=False)

        pre_fetched_corpus = getattr(self, "pre_fetched_corpus", None)
        if pre_fetched_corpus is not None:
            # In-memory pre-fetched few-shot logic
            excluded_fps = self._get_excluded_exemplar_filepaths(db, base_dir)
            model_metadata = pre_fetched_corpus.get("model_metadata")
            if model_metadata and self._resolve_embedding_model_path():
                dummy_db = InMemoryDBMock(model_metadata)
                embedding_manager = self._create_ready_embedding_manager(
                    dummy_db,
                    error_message="Failed to initialize SemanticEmbeddingManager in child process",
                )
                use_semantic = embedding_manager is not None

                if use_semantic and embedding_manager is not None:
                    try:
                        target_text = " ".join(filtered_documents)
                        target_vector = embedding_manager.get_embedding(target_text)
                        if (
                            target_vector
                            and embedding_manager.validate_vector_dimension(
                                target_vector
                            )
                        ):
                            hist_vectors = []
                            hist_meta = []
                            from app.core.extractor_strategies import registry

                            prefetched_sig = (
                                pre_fetched_corpus.get("model_metadata") or {}
                            ).get("active_model_signature")
                            prefetched_sig_matches = (
                                prefetched_sig is None
                                or prefetched_sig == embedding_manager.signature
                            )
                            for ex in (
                                pre_fetched_corpus.get("examples", [])
                                if prefetched_sig_matches
                                else ()
                            ):
                                filepath = ex["filepath"]
                                if (
                                    excluded_fps
                                    and filepath.replace("\\", "/") in excluded_fps
                                ):
                                    continue
                                user_verified_target = ex["user_verified_target_path"]
                                v = ex.get("vector")
                                if v:
                                    if not _is_supported_text_filepath(
                                        filepath, registry
                                    ):
                                        continue
                                    if embedding_manager.validate_vector_dimension(v):
                                        hist_vectors.append(v)
                                        hist_meta.append(
                                            {
                                                "filepath": filepath,
                                                "user_verified_target_path": user_verified_target,
                                                "text": ex.get("text", ""),
                                            }
                                        )

                            if hist_vectors:
                                import numpy as np
                                from sklearn.metrics.pairwise import cosine_similarity

                                target_vector_arr = np.array([target_vector])
                                hist_vectors_arr = np.array(hist_vectors)
                                similarities = cosine_similarity(
                                    target_vector_arr, hist_vectors_arr
                                ).flatten()

                                sorted_indices = similarities.argsort()[::-1]

                                for idx in sorted_indices:
                                    if similarities[idx] >= 0.1:
                                        top_examples.append(
                                            (hist_meta[idx], similarities[idx])
                                        )
                                        if len(top_examples) >= 3:
                                            break

                                if top_examples:
                                    few_shot_context = self._format_few_shot_context(
                                        top_examples,
                                        fallback_to_basename=True,
                                        folder_key="user_verified_target_path",
                                    )
                    except _VECTOR_COMPUTE_ERRORS as e:
                        logging.error(
                            f"Semantic historical matching failed in child process: {e}"
                        )
                        top_examples = []
                        few_shot_context = ""

            if not use_semantic or not top_examples:
                cache = getattr(self, "_historical_tfidf_cache", None)
                prefetched_examples_key = (
                    "fallback_examples_prefetched",
                    id(pre_fetched_corpus),
                )
                if cache is not None and prefetched_examples_key in cache:
                    historical_examples = cache[prefetched_examples_key]
                else:
                    historical_examples = []
                    from app.core.extractor_strategies import registry

                    for ex in pre_fetched_corpus.get("examples", []):
                        filepath = ex["filepath"]
                        if excluded_fps and filepath.replace("\\", "/") in excluded_fps:
                            continue
                        if not _is_supported_text_filepath(filepath, registry):
                            continue
                        decrypted_text = ex.get("text", "")
                        if decrypted_text.startswith("[STATUS:"):
                            continue

                        historical_examples.append(
                            {
                                "text": decrypted_text,
                                "target_path": ex["user_verified_target_path"],
                            }
                        )
                    if cache is not None:
                        cache[prefetched_examples_key] = historical_examples

                fallback_top_examples = self._rank_tfidf_historical_examples(
                    historical_examples,
                    filtered_documents,
                    error_context="child process fallback",
                    cache_key=("prefetched", id(pre_fetched_corpus)),
                )

                if fallback_top_examples:
                    try:
                        few_shot_context = self._format_few_shot_context(
                            fallback_top_examples,
                            fallback_to_basename=False,
                            folder_key="target_path",
                        )
                    except (ValueError, TypeError, KeyError, AttributeError) as e:
                        logging.error(
                            f"Error formatting few_shot_context in child process fallback: {e}"
                        )

        elif db and base_dir:
            embedding_manager = self._create_ready_embedding_manager(
                db,
                error_message="Failed to initialize SemanticEmbeddingManager for strategy",
            )
            use_semantic = embedding_manager is not None

            if use_semantic and embedding_manager is not None:
                try:
                    # 1. Compute Cluster Query Vector using full text to avoid truncation artifacts
                    target_text = " ".join(filtered_documents)
                    target_vector = embedding_manager.get_embedding(target_text)
                    if target_vector and embedding_manager.validate_vector_dimension(
                        target_vector
                    ):
                        hist_vectors = []
                        hist_meta = []
                        from app.core.extractor_strategies import registry

                        allowed_text_exts = {
                            ext
                            for ext in registry._extractors
                            if ext not in _NON_TEXT_MEDIA_EXTS
                            and registry.is_supported(ext)
                        }

                        if cached_decrypted_db_rows is not None:
                            decrypted_hist_results = [
                                (filepath, user_verified_target, v)
                                for filepath, user_verified_target, v in cached_decrypted_db_rows
                                if filepath
                                and (dot_idx := filepath.rfind(".")) != -1
                                and filepath[dot_idx:].lower() in allowed_text_exts
                            ]
                        elif callable(
                            getattr(db, "get_verified_historical_vectors", None)
                        ):
                            # 2. Query pre-computed historical vectors through Database
                            try:
                                decrypted_hist_results = list(
                                    db.get_verified_historical_vectors(
                                        base_dir,
                                        include_unvectorized=False,
                                        allowed_extensions=allowed_text_exts,
                                        track_corrupted=True,
                                        exclude_sensitive=True,
                                        active_model_signature=embedding_manager.signature,
                                    )
                                )
                            except TypeError:
                                try:
                                    decrypted_hist_results = list(
                                        db.get_verified_historical_vectors(
                                            base_dir,
                                            include_unvectorized=False,
                                            allowed_extensions=allowed_text_exts,
                                            track_corrupted=True,
                                            exclude_sensitive=True,
                                        )
                                    )
                                except TypeError:
                                    decrypted_hist_results = list(
                                        db.get_verified_historical_vectors(
                                            base_dir,
                                            include_unvectorized=False,
                                            allowed_extensions=allowed_text_exts,
                                            track_corrupted=True,
                                        )
                                    )
                            cached_decrypted_db_rows = decrypted_hist_results
                        else:
                            decrypted_hist_results = []

                        if decrypted_hist_results:
                            import numpy as np
                            from sklearn.metrics.pairwise import cosine_similarity

                            for (
                                filepath,
                                user_verified_target,
                                v,
                            ) in decrypted_hist_results:
                                if (
                                    filepath
                                    and v is not None
                                    and embedding_manager.validate_vector_dimension(v)
                                ):
                                    hist_vectors.append(v)
                                    hist_meta.append(
                                        {
                                            "filepath": filepath,
                                            "user_verified_target_path": user_verified_target,
                                        }
                                    )

                            if hist_vectors:
                                # 3. Cosine Similarity Calculation
                                hist_vectors_arr = np.asarray(
                                    hist_vectors, dtype=np.float32
                                )
                                target_vector_arr = np.asarray(
                                    target_vector, dtype=np.float32
                                )
                                target_norm = np.linalg.norm(target_vector_arr)
                                hist_norms = np.linalg.norm(hist_vectors_arr, axis=1)
                                denom = hist_norms * target_norm
                                denom[denom == 0] = 1e-9
                                similarities = (
                                    hist_vectors_arr @ target_vector_arr
                                ) / denom

                                sorted_indices = similarities.argsort()[::-1]

                                for idx in sorted_indices:
                                    if similarities[idx] >= 0.1:
                                        top_examples.append(
                                            (hist_meta[idx], float(similarities[idx]))
                                        )
                                        if len(top_examples) >= 3:
                                            break

                                if top_examples:
                                    # Fetch top exemplar texts efficiently in batch
                                    doc_snippets: dict[str, Any] = {}
                                    if db and base_dir and top_examples:
                                        try:
                                            target_fps = [
                                                ex["filepath"].replace("\\", "/")
                                                for ex, _ in top_examples
                                            ]
                                            # Check cache first
                                            cache_lock = getattr(
                                                db, "_cache_lock", None
                                            )
                                            if cache_lock is not None and hasattr(
                                                cache_lock, "__enter__"
                                            ):
                                                with cache_lock:
                                                    if (
                                                        getattr(
                                                            db, "_cached_base_dir", None
                                                        )
                                                        == base_dir
                                                        and getattr(
                                                            db,
                                                            "_cached_documents",
                                                            None,
                                                        )
                                                        is not None
                                                    ):
                                                        cached_docs = (
                                                            db._cached_documents
                                                        )
                                                        if hasattr(
                                                            cached_docs, "get"
                                                        ) and not isinstance(
                                                            cached_docs, list
                                                        ):
                                                            for fp in target_fps:
                                                                row = cached_docs.get(
                                                                    fp
                                                                )
                                                                if (
                                                                    row is not None
                                                                    and len(row) > 1
                                                                ):
                                                                    doc_snippets[fp] = (
                                                                        row[1]
                                                                    )
                                                        else:
                                                            target_fp_set = set(
                                                                target_fps
                                                            )
                                                            for row in cached_docs:
                                                                if (
                                                                    row
                                                                    and len(row) > 1
                                                                    and row[0].replace(
                                                                        "\\", "/"
                                                                    )
                                                                    in target_fp_set
                                                                ):
                                                                    doc_snippets[
                                                                        row[0].replace(
                                                                            "\\", "/"
                                                                        )
                                                                    ] = row[1]

                                            # Fetch any cache misses through chunked Database query
                                            missing_fps = [
                                                fp
                                                for fp in target_fps
                                                if fp not in doc_snippets
                                            ]
                                            if missing_fps and callable(
                                                getattr(
                                                    db,
                                                    "get_documents_by_filepaths",
                                                    None,
                                                )
                                            ):
                                                try:
                                                    fetched_snippets = (
                                                        db.get_documents_by_filepaths(
                                                            base_dir,
                                                            missing_fps,
                                                            exclude_sensitive=True,
                                                        )
                                                    )
                                                except TypeError:
                                                    fetched_snippets = (
                                                        db.get_documents_by_filepaths(
                                                            base_dir, missing_fps
                                                        )
                                                    )
                                                for (
                                                    fp,
                                                    decrypted,
                                                ) in fetched_snippets:
                                                    doc_snippets[
                                                        fp.replace("\\", "/")
                                                    ] = decrypted
                                        except _DB_QUERY_ERRORS as e:
                                            logging.error(
                                                f"Failed to fetch decrypted document snippets for semantic exemplars: {e}"
                                            )

                                    few_shot_context = self._format_few_shot_context(
                                        top_examples,
                                        fallback_to_basename=True,
                                        folder_key="user_verified_target_path",
                                        doc_snippets=doc_snippets,
                                    )
                except _VECTOR_COMPUTE_ERRORS as e:
                    logging.error(f"Semantic historical matching failed: {e}")
                    top_examples = []
                    few_shot_context = ""

        if (not pre_fetched_corpus) and (not use_semantic or not top_examples):
            # Fallback path (Keyword-Based Matching)
            few_shot_context = ""
            fallback_top_examples = []

            if db and base_dir:
                try:
                    import math

                    import numpy as np

                    sqlite_index = self._get_or_build_sqlite_tfidf_index(db, base_dir)
                    if sqlite_index is not None:
                        (
                            vocab,
                            idf_weights,
                            hist_vectors_arr,
                            historical_examples_meta,
                        ) = sqlite_index

                        # Tokenize target text
                        target_text = sanitize_text(" ".join(filtered_documents or []))
                        stop_words_list = (
                            list(self.stop_words)
                            if getattr(self, "stop_words", None)
                            else "english"
                        )

                        from collections import Counter

                        from sklearn.feature_extraction.text import TfidfVectorizer

                        try:
                            vectorizer = TfidfVectorizer(stop_words=stop_words_list)
                            analyzer = vectorizer.build_analyzer()
                            target_tokens = analyzer(target_text)
                        except _VECTOR_COMPUTE_ERRORS:
                            import re

                            target_tokens = re.findall(
                                r"\b\w\w+\b", target_text.lower()
                            )
                            from sklearn.feature_extraction import (
                                text as sklearn_text,
                            )

                            stops = set(sklearn_text.ENGLISH_STOP_WORDS)
                            if (
                                isinstance(stop_words_list, str)
                                and stop_words_list == "english"
                            ):
                                target_tokens = [
                                    t for t in target_tokens if t not in stops
                                ]
                            elif stop_words_list:
                                target_tokens = [
                                    t for t in target_tokens if t not in stop_words_list
                                ]

                        target_tfs = Counter(target_tokens)

                        # Build target vector
                        target_vec = np.zeros(len(vocab))
                        for term, tf in target_tfs.items():
                            if term in vocab:
                                idx = vocab[term]
                                tf_weight = 1 + math.log(tf)
                                target_vec[idx] = tf_weight * idf_weights[term]
                        target_norm = np.linalg.norm(target_vec)
                        if target_norm > 0:
                            target_vec = target_vec / target_norm

                        # Calculate cosine similarity using NumPy
                        similarities = np.dot(hist_vectors_arr, target_vec)

                        # Get indices sorted by similarity descending
                        sorted_indices = similarities.argsort()[::-1]

                        # Retrieve top matching examples (up to 3) with similarity >= 0.1
                        for idx in sorted_indices:
                            if similarities[idx] >= 0.1:
                                filepath = historical_examples_meta[idx]["filepath"]
                                target_path = historical_examples_meta[idx][
                                    "target_path"
                                ]

                                # Fetch decrypted text of only this matching document!
                                try:
                                    doc_info = db.get_document(
                                        base_dir, filepath, exclude_sensitive=True
                                    )
                                except TypeError:
                                    doc_info = db.get_document(base_dir, filepath)
                                if doc_info and doc_info.get("extracted_text"):
                                    text = doc_info["extracted_text"]
                                    fallback_top_examples.append(
                                        (
                                            {
                                                "text": text,
                                                "target_path": target_path,
                                            },
                                            similarities[idx],
                                        )
                                    )
                                if len(fallback_top_examples) >= 3:
                                    break
                except _VECTOR_COMPUTE_ERRORS as e:
                    logging.error(
                        f"Incremental TF-IDF similarity calculation failed: {e}. Falling back to standard."
                    )

            # Traditional fallback if incremental didn't return any top examples
            if not fallback_top_examples:
                historical_examples = []
                if db and base_dir:
                    cache = getattr(self, "_historical_tfidf_cache", None)
                    db_examples_key = ("fallback_examples_db", id(db), base_dir)
                    if cache is not None and db_examples_key in cache:
                        historical_examples = cache[db_examples_key]
                    else:
                        try:
                            from app.core.extractor_strategies import registry

                            all_docs = self._get_cached_all_documents(db, base_dir)
                            for doc in all_docs:
                                # doc is (filepath, decrypted_text, file_hash, user_verified_target_path)
                                if len(doc) > 3 and doc[1] and doc[3]:
                                    filepath = doc[0]
                                    if not _is_supported_text_filepath(
                                        filepath, registry
                                    ):
                                        continue
                                    decrypted_text = doc[1]
                                    if decrypted_text.startswith("[STATUS:"):
                                        continue

                                    historical_examples.append(
                                        {"text": decrypted_text, "target_path": doc[3]}
                                    )
                            if cache is not None:
                                cache[db_examples_key] = historical_examples
                        except _DB_QUERY_ERRORS as e:
                            logging.error(
                                f"Error reading historical documents from DB for fallback: {e}"
                            )

                fallback_top_examples = self._rank_tfidf_historical_examples(
                    historical_examples,
                    filtered_documents,
                    error_context="fallback",
                    cache_key=("db", id(db), base_dir) if db and base_dir else None,
                )

            if fallback_top_examples:
                try:
                    few_shot_context = self._format_few_shot_context(
                        fallback_top_examples,
                        fallback_to_basename=False,
                        folder_key="target_path",
                    )
                except (ValueError, TypeError, KeyError, AttributeError) as e:
                    logging.error(f"Error formatting few_shot_context: {e}")

        try:
            doc_text = " ".join(filtered_documents)[:1000]
            if few_shot_context:
                prompt = (
                    f"{few_shot_context}"
                    f"Now, generate a short, descriptive natural language folder name (1 to 4 words) "
                    f"for a folder containing these documents. Do not use hyphens. Return only the name.\n"
                    f"Documents: {doc_text}\n"
                    f"Folder Name:"
                )
            else:
                prompt = f"Generate a short, descriptive natural language folder name (1 to 4 words) for a folder containing these documents. Do not use hyphens. Return only the name.\nDocuments: {doc_text}\nFolder Name:"

            # Dynamic GBNF Grammar Generation
            try:
                from app.config import AppSettings

                settings = AppSettings()
                ocr_langs = getattr(settings, "OCR_LANGUAGES", "en")

                lang_codes = [
                    lang.strip().lower()
                    for lang in ocr_langs.split(",")
                    if lang.strip()
                ]
                if not lang_codes:
                    lang_codes = ["en"]

                has_en_ranges = False
                has_cjk = False
                has_kana = False
                has_hiragana = False
                has_hangul = False
                other_chars = set()

                for lang in lang_codes:
                    if lang not in LANGUAGE_CHAR_MAP:
                        raise ValueError(
                            f"Unsupported OCR language for grammar constraint: {lang}"
                        )

                    chars_str = LANGUAGE_CHAR_MAP[lang]
                    if "a-z" in chars_str or "A-Z" in chars_str or "0-9" in chars_str:
                        has_en_ranges = True
                    if "\u4e00-\u9fff" in chars_str:
                        has_cjk = True
                    if "\u3040-\u309f" in chars_str:
                        has_hiragana = True
                    if "\u30a0-\u30ff" in chars_str:
                        has_kana = True
                    if "\uac00-\ud7af" in chars_str:
                        has_hangul = True

                    cleaned = (
                        chars_str.replace("a-z", "")
                        .replace("A-Z", "")
                        .replace("0-9", "")
                    )
                    cleaned = (
                        cleaned.replace("\u4e00-\u9fff", "")
                        .replace("\u3040-\u309f", "")
                        .replace("\u30a0-\u30ff", "")
                        .replace("\uac00-\ud7af", "")
                    )
                    for char in cleaned:
                        other_chars.add(char)

                parts = []
                if has_en_ranges:
                    parts.append("a-zA-Z0-9")
                if has_hiragana:
                    parts.append("\u3040-\u309f")
                if has_kana:
                    parts.append("\u30a0-\u30ff")
                if has_hangul:
                    parts.append("\uac00-\ud7af")
                if has_cjk:
                    parts.append("\u4e00-\u9fff")

                sorted_others = "".join(sorted(other_chars))
                parts.append(sorted_others)

                combined_chars = "".join(parts)
                if not combined_chars:
                    combined_chars = "a-zA-Z0-9"

                naming_grammar = f'root ::= word (" " word)? (" " word)? (" " word)?\nword ::= [{combined_chars}]+'
            except (ValueError, TypeError, LookupError, RuntimeError) as e:
                logging.error(
                    f"Failed to generate dynamic GBNF grammar, falling back to English ASCII: {e}"
                )
                naming_grammar = 'root ::= word (" " word)? (" " word)? (" " word)?\nword ::= [a-zA-Z0-9]+'

            with block_external_network():
                name = self._run_prompt(
                    prompt, 15, grammar=naming_grammar, stop=["\n", "\n\n"]
                ).strip()

                # Cleanup the generated name
                name = name.replace('"', "").replace("-", " ").strip()

                # Replace duplicate whitespace
                name = " ".join(name.split())

                # Limit generated folder name to 1 to 4 words
                words = name.split()
                if len(words) > 4:
                    name = " ".join(words[:4])

                # Strip leading/trailing punctuation
                import string

                name = name.strip(string.punctuation).strip()

                # Centralized secret, PII, and OS-level path sanitization
                return self._sanitize_or_fallback_folder_name(name, documents)
        except _WORKER_TASK_ERRORS as e:
            logging.error(f"Generative naming failed: {e}")
            return super()._get_cluster_keywords(documents)


class ClusteringRegistry:
    """Registry for managing and resolving clustering strategies by name."""

    def __init__(self):
        """Initialize the clustering registry with an empty strategy map."""
        self._strategies = {}

    def register(self, name: str, strategy: ClusteringStrategy):
        """Register a new clustering strategy under the given name."""
        self._strategies[name] = strategy

    def get_strategy(self, name: str) -> ClusteringStrategy | None:
        """Retrieve a clustering strategy by name."""
        if name not in self._strategies:
            if name == "default":
                self._strategies["default"] = RecursiveKMeansStrategy()
            elif name == "generative":
                self._strategies["generative"] = GenerativeNamingStrategy()
            else:
                try:
                    from app.core.plugin_registry import PluginRegistry

                    registry = PluginRegistry.get_instance()
                    strat = registry.get_clustering_strategy(name)
                    if strat is not None:
                        self._strategies[name] = strat
                except (
                    ImportError,
                    OSError,
                    RuntimeError,
                    ValueError,
                    TypeError,
                    AttributeError,
                ) as e:
                    logging.warning(
                        f"Error querying PluginRegistry for strategy '{name}': {e}"
                    )
        return self._strategies.get(name)

    def unload_all(self) -> None:
        """Unload all cached clustering strategies to release model references and workers."""
        for name, strategy in list(self._strategies.items()):
            try:
                strategy.unload()
            except (OSError, RuntimeError, ValueError, AttributeError):
                logging.debug(
                    f"Failed to unload clustering strategy '{name}'",
                    exc_info=True,
                )

    def reset(self) -> None:
        """Clear all cached clustering strategies."""
        self._strategies.clear()


clustering_registry = ClusteringRegistry()
