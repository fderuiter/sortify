"""Defines clustering strategies for grouping documents."""

import contextvars
import functools
import logging
import multiprocessing
import os
import re
import sys
import threading
from collections import defaultdict
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Protocol, cast

from app.core.crypto import (
    EphemeralSessionCrypto,
    VectorBuffer,
    decrypt_ipc_payload,
    encrypt_ipc_payload,
    zero_vector_buffer,
)
from app.core.domain_contracts import (
    CorpusPreFetchBatchModel,
    validate_corpus_prefetch_batch,
)
from app.core.path_utils import (
    _get_long_path_name,
    scrub_user_home_paths,
)
from app.core.text_utils import sanitize_text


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
        except Exception:
            pass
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
            except Exception:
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
    """Sanitize secret patterns and user home paths from prompt text before model execution without structural document redaction."""
    if not isinstance(text, str) or not text:
        return text if text is not None else ""

    text = _scrub_user_home_paths(text)

    from app.core.text_utils import sanitize_secret_patterns

    text = sanitize_secret_patterns(text, replacement="[REDACTED_SECRET]")

    return text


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
            except Exception:
                break
            time.sleep(0.01)
    elif join_fn:
        try:
            join_fn(timeout=timeout)
        except Exception:
            pass


@contextmanager
def block_external_network():
    """Block outgoing non-localhost network traffic during naming generation."""
    from app.core.shared_registry import (
        block_external_network as _block_external_network,
    )

    with _block_external_network(reason="folder naming"):
        yield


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
    import logging
    import os
    import sys

    is_pipe = hasattr(filenames_or_input_queue, "recv_bytes")
    is_ipc = is_pipe or hasattr(filenames_or_input_queue, "get")

    out_q = None
    conn = None
    key = None
    strategy = None
    vector_buffers = []
    has_model_path = False
    worker_model_path = None

    try:
        if is_pipe:
            conn = filenames_or_input_queue
            key = documents_or_output_queue if session_key is None else session_key
            try:
                raw_encrypted = conn.recv_bytes()
                payload = decrypt_ipc_payload(raw_encrypted, cast("bytes | str", key))
            except Exception as e:
                err_data = {
                    "status": "error",
                    "message": f"Failed receiving IPC payload: {e}",
                }
                try:
                    if key is not None:
                        conn.send_bytes(encrypt_ipc_payload(err_data, key))
                    else:
                        conn.send(err_data)
                except Exception:
                    pass
                try:
                    conn.close()
                except Exception:
                    pass
                if is_ipc or is_pipe:
                    os._exit(0)
                return

            filenames = payload["filenames"]
            documents = payload["documents"]
            max_folders = payload["max_folders"]
            stop_words_data = payload.get("stop_words")
            if isinstance(stop_words_data, (list, tuple)):
                stop_words = set(stop_words_data)
            else:
                stop_words = stop_words_data or set()
            max_depth = payload.get("max_depth", 5)
            max_features = payload.get("max_features", 3)
            pre_fetched_vectors = payload.get("pre_fetched_vectors")
            strategy_class_name = payload.get(
                "strategy_class_name", "RecursiveKMeansStrategy"
            )
            thread_limit = payload.get("thread_limit")
            has_model_path = payload.get("has_model_path", False)
            worker_model_path = payload.get("model_path")
            raw_corpus = payload.get("pre_fetched_corpus")
            pre_fetched_corpus = (
                validate_corpus_prefetch_batch(raw_corpus)
                if raw_corpus is not None
                else None
            )
        elif is_ipc:
            input_q = filenames_or_input_queue
            out_q = documents_or_output_queue
            key = max_folders_or_key if session_key is None else session_key
            raw_encrypted = input_q.get()
            payload = decrypt_ipc_payload(raw_encrypted, cast("bytes | str", key))

            filenames = payload["filenames"]
            documents = payload["documents"]
            max_folders = payload["max_folders"]
            stop_words_data = payload.get("stop_words")
            if isinstance(stop_words_data, (list, tuple)):
                stop_words = set(stop_words_data)
            else:
                stop_words = stop_words_data or set()
            max_depth = payload.get("max_depth", 5)
            max_features = payload.get("max_features", 3)
            pre_fetched_vectors = payload.get("pre_fetched_vectors")
            strategy_class_name = payload.get(
                "strategy_class_name", "RecursiveKMeansStrategy"
            )
            thread_limit = payload.get("thread_limit")
            has_model_path = payload.get("has_model_path", False)
            worker_model_path = payload.get("model_path")
            raw_corpus_ipc = payload.get("pre_fetched_corpus")
            pre_fetched_corpus = (
                validate_corpus_prefetch_batch(raw_corpus_ipc)
                if raw_corpus_ipc is not None
                else None
            )
        else:
            filenames = filenames_or_input_queue
            documents = documents_or_output_queue
            max_folders = max_folders_or_key
            out_q = output_queue
            key = session_key
            has_model_path = False
            worker_model_path = None

        # 1. Respect configured CPU thread limits from global registry
        if thread_limit is None:
            try:
                from app.core.shared_registry import SharedModelRegistry

                thread_limit = SharedModelRegistry.get_instance().get_thread_limit()
            except Exception:
                thread_limit = 2

        # Set thread limits for all math/vector libraries
        limit_str = str(thread_limit)
        os.environ["OMP_NUM_THREADS"] = limit_str
        os.environ["MKL_NUM_THREADS"] = limit_str
        os.environ["OPENBLAS_NUM_THREADS"] = limit_str
        os.environ["VECLIB_MAXIMUM_THREADS"] = limit_str
        os.environ["NUMEXPR_NUM_THREADS"] = limit_str

        if "torch" in sys.modules:
            try:
                sys.modules["torch"].set_num_threads(thread_limit)
            except Exception:
                pass

        # 2. Priority management
        try:
            from app.core.semantic_embeddings import set_low_priority

            set_low_priority()
        except Exception:
            pass

        # 3. Create the appropriate strategy instance and execute calculations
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

        # Callers always supply these, either directly or in the IPC payload.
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

        # Perform the actual clustering calculation
        plan = strategy._cluster_recursive(filenames, cast(list, documents), depth=1)

        res_data = {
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
        if conn is not None:
            if key is not None:
                conn.send_bytes(encrypt_ipc_payload(res_data, key))
            else:
                conn.send(res_data)
            try:
                conn.close()
            except Exception:
                pass
        elif key is not None and out_q is not None:
            out_q.put(encrypt_ipc_payload(res_data, key))
        elif out_q is not None:
            out_q.put(res_data)
    except Exception as e:
        import traceback

        logging.error(
            f"Error inside clustering child process: {e}\n{traceback.format_exc()}"
        )
        err_data = {"status": "error", "message": str(e)}
        if conn is not None:
            if key is not None:
                try:
                    conn.send_bytes(encrypt_ipc_payload(err_data, key))
                except Exception:
                    pass
            else:
                try:
                    conn.send(err_data)
                except Exception:
                    pass
            try:
                conn.close()
            except Exception:
                pass
        elif key is not None and out_q is not None:
            out_q.put(encrypt_ipc_payload(err_data, key))
        elif out_q is not None:
            out_q.put(err_data)
    finally:
        # Guarantee memory zeroing of vector byte buffers on completion or failure
        try:
            zero_vector_buffer(vector_buffers)
        except Exception:
            pass
        try:
            if strategy is not None:
                strategy.pre_fetched_corpus = None
                if hasattr(strategy, "_vector_map") and strategy._vector_map:
                    zero_vector_buffer(strategy._vector_map)
                    strategy._vector_map.clear()
        except Exception:
            pass
        pre_fetched_corpus = None
        key = None
        if out_q is not None:
            try:
                out_q.close()
                out_q.join_thread()
            except Exception:
                pass
        if is_ipc or is_pipe:
            import os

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


class RecursiveKMeansStrategy(IsolatedStrategyMixin):
    """Strategy that uses recursive KMeans to cluster documents."""

    # Clustering runs in a spawned child process so a cancel can kill it and
    # its memory is reclaimed. Set False to cluster in this process instead.
    run_in_subprocess: bool = True

    def _generate_plan_inline(
        self,
        filenames: list[str],
        documents: list[str],
        max_folders: int,
        stop_words: set,
        max_depth: int = 5,
        max_features: int = 3,
        pre_fetched_vectors: list[list[float] | None] | None = None,
    ) -> tuple[dict, float]:
        """Original inline implementation of clustering."""
        self.stop_words = stop_words
        self.max_folders = max_folders
        self.max_depth = max_depth
        self.max_features = max_features
        self._error = 0.0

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

            plan = self._cluster_recursive(filenames, documents, depth=1)
            validated_plan = _validate_sorting_plan_nodes(plan)
            return SortingPlan(plan=validated_plan), self._error
        finally:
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

        session_crypto = EphemeralSessionCrypto()
        session_key = session_crypto.session_key

        vector_buffers = []
        if pre_fetched_vectors is not None:
            vector_buffers = [
                VectorBuffer(v) if v is not None else None for v in pre_fetched_vectors
            ]
            self._vector_map = dict(zip(filenames, vector_buffers))
        else:
            self._vector_map = {}

        if not self.run_in_subprocess:
            return self._generate_plan_inline(
                filenames,
                documents,
                max_folders,
                stop_words,
                max_depth,
                max_features,
                pre_fetched_vectors,
            )

        import logging
        import multiprocessing

        # Retrieve the thread limit from the parent process global registry
        try:
            from app.core.shared_registry import SharedModelRegistry

            parent_thread_limit = SharedModelRegistry.get_instance().get_thread_limit()
        except Exception:
            parent_thread_limit = None

        ctx = multiprocessing.get_context("spawn")
        parent_conn, child_conn = ctx.Pipe(duplex=True)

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

        encrypted_input = session_crypto.encrypt_payload(payload)

        process = ctx.Process(
            target=recursive_kmeans_worker_main,
            args=(child_conn, session_key),
        )
        process.start()

        # Send payload through parent_conn
        parent_conn.send_bytes(encrypted_input)

        raw_result = None

        try:
            while True:
                if cancel_check is not None and cancel_check():
                    logging.info(
                        "Clustering cancellation requested. Terminating isolated child process..."
                    )
                    if process.is_alive():
                        process.terminate()
                        process.join(timeout=2.0)
                        if process.is_alive():
                            process.kill()
                            process.join(timeout=0.1)
                    return {}, 0.0

                if parent_conn.poll(0.01):
                    raw_result = parent_conn.recv_bytes()
                    break

                if not process.is_alive():
                    if parent_conn.poll(0.05):
                        raw_result = parent_conn.recv_bytes()
                    break

            if isinstance(raw_result, bytes):
                try:
                    result = session_crypto.decrypt_payload(raw_result)
                except Exception as e:
                    logging.error(f"Failed to decrypt worker response: {e}")
                    result = None
            else:
                result = raw_result
        except Exception as e:
            logging.error(f"Error while waiting for clustering child process: {e}")
            raise e
        finally:
            zero_vector_buffer(vector_buffers)
            if getattr(self, "_vector_map", None):
                zero_vector_buffer(self._vector_map)
                self._vector_map.clear()
            session_crypto.purge()

            try:
                parent_conn.close()
            except Exception:
                pass

            try:
                child_conn.close()
            except Exception:
                pass

            if process.is_alive():
                join_timeout = 5.0 if raw_result is not None else 1.0
                cooperative_join(process, timeout=join_timeout)
                if process.is_alive():
                    process.terminate()
                    cooperative_join(process, timeout=0.5)
                    if process.is_alive():
                        process.kill()
                        cooperative_join(process, timeout=0.2)
            else:
                process.join(timeout=1.0)

            try:
                process.close()
            except Exception:
                pass

        if result is None and raw_result is None:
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
                result.get("message") if isinstance(result, dict) else "Unknown error"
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
            )

    def _get_cluster_keywords(self, documents: list) -> str:
        if not documents:
            return "Miscellaneous"
        try:
            from sklearn.feature_extraction.text import TfidfVectorizer

            from app.core.text_utils import sanitize_secret_patterns

            sanitized_docs = [
                sanitize_secret_patterns(sanitize_text(doc)) if doc else ""
                for doc in documents
            ]

            vectorizer = TfidfVectorizer(
                stop_words=list(self.stop_words), max_features=self.max_features
            )
            X = vectorizer.fit_transform(sanitized_docs)
            feature_names = vectorizer.get_feature_names_out()
            if len(feature_names) == 0:
                return "Miscellaneous"

            import numpy as np

            scores = np.asarray(X.sum(axis=0)).ravel()
            top_indices = scores.argsort()[::-1][:2]
            top_terms = [feature_names[i].capitalize() for i in top_indices]
            return "-".join(top_terms)
        except Exception:
            return "Miscellaneous"

    def _get_cluster_top_terms(self, documents: list, top_n: int = 4) -> str:
        """Extract sanitized top TF-IDF keywords representing a document cluster."""
        if not documents:
            return ""
        try:
            import numpy as np
            from sklearn.feature_extraction.text import TfidfVectorizer

            from app.core.text_utils import sanitize_secret_patterns

            sanitized_docs = [
                sanitize_secret_patterns(sanitize_text(doc))
                if doc and not str(doc).startswith("[STATUS:")
                else ""
                for doc in documents
            ]
            if not any(d.strip() for d in sanitized_docs):
                return ""

            vectorizer = TfidfVectorizer(
                stop_words=list(self.stop_words), max_features=self.max_features
            )
            X = vectorizer.fit_transform(sanitized_docs)
            feature_names = vectorizer.get_feature_names_out()
            if len(feature_names) == 0:
                return ""

            scores = np.asarray(X.sum(axis=0)).ravel()
            nonzero_indices = [
                idx for idx in scores.argsort()[::-1] if scores[idx] > 0
            ][:top_n]
            if not nonzero_indices:
                return ""
            return ", ".join(str(feature_names[i]) for i in nonzero_indices)
        except Exception:
            return ""

    def _cluster_recursive(self, filenames: list, documents: list, depth: int) -> dict:
        plan = {}

        if depth >= self.max_depth or len(documents) < 3:
            cluster_terms = self._get_cluster_top_terms(documents)
            for f in filenames:
                plan[f] = {
                    "__type__": "file",
                    "relative_source": f,
                    "source_path": f,
                    "routed_by": "clustering",
                    "match": cluster_terms or "none",
                }
            return {"Miscellaneous": plan} if depth == 1 else plan

        use_dense_vectors = False
        if getattr(self, "_vector_map", None):
            try:
                import numpy as np

                # Filter valid vectors (non-None elements)
                valid_vectors = [
                    vec
                    for vec in (self._vector_map.get(f) for f in filenames)
                    if vec is not None
                ]

                # We must only fall back to lexical TF-IDF clustering if 100% of the documents in the partition lack valid embeddings
                if len(valid_vectors) > 0:
                    dimension = len(valid_vectors[0])
                    X_list = []
                    for f in filenames:
                        v = self._vector_map.get(f)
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
            except Exception as e:
                logging.error(
                    f"Failed to prepare dense vectors for clustering step: {e}"
                )
                use_dense_vectors = False

        if not use_dense_vectors:
            try:
                from sklearn.feature_extraction.text import TfidfVectorizer

                sanitized_docs = [
                    sanitize_text(doc) if doc else "" for doc in documents
                ]

                vectorizer = TfidfVectorizer(
                    stop_words=list(self.stop_words), max_features=1000
                )
                X = vectorizer.fit_transform(sanitized_docs)
            except Exception:
                cluster_terms = self._get_cluster_top_terms(documents)
                for f in filenames:
                    plan[f] = {
                        "__type__": "file",
                        "relative_source": f,
                        "source_path": f,
                        "routed_by": "clustering",
                        "match": cluster_terms or "none",
                    }
                return {"Miscellaneous": plan} if depth == 1 else plan

        actual_k = min(self.max_folders, len(documents) // 2)
        if actual_k < 2:
            actual_k = 2

        from sklearn.cluster import MiniBatchKMeans

        kmeans = MiniBatchKMeans(n_clusters=actual_k, random_state=42, n_init="auto")
        labels = kmeans.fit_predict(X)
        self._error += kmeans.inertia_

        topic_groups = defaultdict(list)
        for i, label in enumerate(labels):
            topic_groups[label].append((filenames[i], documents[i]))

        for topic_idx, group in topic_groups.items():
            sub_filenames = [item[0] for item in group]
            sub_documents = [item[1] for item in group]

            folder_name = self._get_cluster_keywords(sub_documents)

            from app.core.path_utils import sanitize_name

            folder_name = sanitize_name(folder_name)

            if len(group) == len(documents):
                # The partition can't be split any further. Below the top
                # level the caller already named this folder, so add the
                # files directly instead of nesting a same-named folder.
                cluster_terms = self._get_cluster_top_terms(sub_documents)
                target = plan.setdefault(folder_name, {}) if depth == 1 else plan
                for f in sub_filenames:
                    target[f] = {
                        "__type__": "file",
                        "relative_source": f,
                        "source_path": f,
                        "routed_by": "clustering",
                        "match": cluster_terms or "none",
                    }
            else:
                sub_plan = self._cluster_recursive(
                    sub_filenames, sub_documents, depth + 1
                )

                def deep_update(d, u):
                    for k, v in u.items():
                        if isinstance(v, dict) and k in d and isinstance(d[k], dict):
                            deep_update(d[k], v)
                        else:
                            d[k] = v

                def _dedup_nested_labels(parent_label: str, child_dict: dict) -> dict:
                    if not isinstance(child_dict, dict):
                        return child_dict
                    norm_parent = parent_label.strip().lower()
                    deduped: dict = {}
                    for k, v in child_dict.items():
                        is_file_leaf = v is None or (
                            isinstance(v, dict) and v.get("__type__") == "file"
                        )
                        if not is_file_leaf and isinstance(v, dict):
                            v = _dedup_nested_labels(k, v)
                            if k.strip().lower() == norm_parent:
                                deep_update(deduped, v)
                                continue
                        if (
                            isinstance(v, dict)
                            and k in deduped
                            and isinstance(deduped[k], dict)
                        ):
                            deep_update(deduped[k], v)
                        else:
                            deduped[k] = v
                    return deduped

                sub_plan = _dedup_nested_labels(folder_name, sub_plan)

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
            except Exception:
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
                        try:
                            token_str = llm.token_to_piece(token_id)
                        except Exception:
                            pass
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
                        except Exception:
                            pass
                    if token_str is not None:
                        tok_text = (
                            token_str.decode("utf-8", errors="ignore")
                            if isinstance(token_str, bytes)
                            else str(token_str)
                        )
                        if _should_bias_token(tok_text):
                            token_biases[token_id] = -100.0
    except Exception as e:
        import logging

        logging.error(f"Failed to build GGUF logit biases in worker: {e}")
    return token_biases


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
        except Exception:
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
            except Exception:
                import multiprocessing

                n_threads = os.cpu_count() or multiprocessing.cpu_count() or 2

        llm = Llama(
            model_path=gguf_file, n_ctx=2048, verbose=False, n_threads=n_threads
        )
        worker_token_biases = _build_gguf_logit_biases(llm)
        output_queue.put({"status": "ready"})
    except Exception as e:
        output_queue.put({"error": str(e)})
        return

    while True:
        raw_task = None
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
                    except Exception as e:
                        import logging

                        logging.error(
                            f"Failed to compile grammar constraint in worker: {e}"
                        )
                        err_obj = {"error": f"Grammar compilation failed: {e}"}
                        if session_key is not None and isinstance(raw_task, bytes):
                            output_queue.put(encrypt_ipc_payload(err_obj, session_key))
                        else:
                            output_queue.put(err_obj)
                        continue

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
            except Exception as e:
                import logging

                logging.error(f"Generation with model failed in worker: {e}")
                err_obj = {"error": f"Generation failed: {e}"}
                if session_key is not None and isinstance(raw_task, bytes):
                    output_queue.put(encrypt_ipc_payload(err_obj, session_key))
                else:
                    output_queue.put(err_obj)
                continue

            generated_text = cast(dict[str, Any], res)["choices"][0]["text"].strip()
            res_obj = {"text": generated_text}
            if session_key is not None and isinstance(raw_task, bytes):
                output_queue.put(encrypt_ipc_payload(res_obj, session_key))
            else:
                output_queue.put(res_obj)
        except Exception as e:
            err_obj = {"error": str(e)}
            if session_key is not None and isinstance(raw_task, bytes):
                output_queue.put(encrypt_ipc_payload(err_obj, session_key))
            else:
                output_queue.put(err_obj)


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
                except Exception:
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
                from app.core.semantic_embeddings import SemanticEmbeddingManager

                embedding_manager = SemanticEmbeddingManager(
                    db, model_path=getattr(self, "model_path", None)
                )
                if (
                    not embedding_manager.is_mock
                    and not embedding_manager.is_reconstruction_active()
                ):
                    fetched = embedding_manager.get_vectors_batch(
                        base_dir, filenames, regenerate=False
                    )
                    if fetched:
                        vector_dict = {
                            f: v for f, v in fetched.items() if v is not None
                        }
                        if len(vector_dict) > 0:
                            use_dense = True
            except Exception as e:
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
            except Exception as e:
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

        def filter_plan_vector(node):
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
                filtered_sub, lc_sub = filter_plan_vector(folder_content)
                if filtered_sub:
                    new_node[folder_name] = filtered_sub
                low_confidence_files.update(lc_sub)

            # 2. Process files in current folder node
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
                        leaf_info = (
                            f_val
                            if isinstance(f_val, dict)
                            and f_val.get("__type__") == "file"
                            else {
                                "__type__": "file",
                                "relative_source": f,
                                "source_path": f,
                                "routed_by": "clustering",
                            }
                        )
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
                                low_confidence_files[f] = leaf_info
                            else:
                                new_node[f] = leaf_info
                        else:
                            new_node[f] = leaf_info
                else:
                    for f, f_val in files:
                        leaf_info = (
                            f_val
                            if isinstance(f_val, dict)
                            and f_val.get("__type__") == "file"
                            else {
                                "__type__": "file",
                                "relative_source": f,
                                "source_path": f,
                                "routed_by": "clustering",
                            }
                        )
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

        self._model_initialized = False
        self._gguf_active = False
        self._gguf_failed = False
        self._gguf_process = None
        self._gguf_input_queue = None
        self._gguf_output_queue = None
        self.degradation_state = "HEALTHY"
        self.is_degraded = False
        self.degradation_reason = None
        self.suggested_recovery_action = None

    @staticmethod
    def _resolve_default_model_path() -> str | None:
        """Resolve the default local generative model path from env, bundle, or app dir."""
        env_gen_path = os.environ.get("GENERATIVE_NAMING_PATH")
        if env_gen_path and os.path.exists(env_gen_path):
            return env_gen_path

        from app.config import get_app_dir
        from app.core.path_utils import get_base_path, get_meipass_dir

        base_path = get_base_path(__file__)
        local_gen_path = os.path.join(base_path, "offline_bundle", "generative_naming")
        local_bundle_path = os.path.join(base_path, "offline_bundle", "model")

        app_dir = get_app_dir()
        user_gen_path = str(app_dir / "generative_naming")
        user_models_gen_path = str(app_dir / "models" / "generative_naming")
        user_bundle_path = str(app_dir / "model")

        mei_dir = get_meipass_dir()
        mei_bundle_path = None
        if mei_dir:
            mei_gen_path = os.path.join(mei_dir, "offline_bundle", "generative_naming")
            mei_bundle_path = os.path.join(mei_dir, "offline_bundle", "model")
            if os.path.exists(mei_gen_path):
                return mei_gen_path

        for candidate in (
            local_gen_path,
            user_gen_path,
            user_models_gen_path,
            mei_bundle_path,
            local_bundle_path,
            user_bundle_path,
        ):
            if candidate and os.path.exists(candidate):
                return candidate
        return None

    def _refresh_implicit_model_path(self) -> None:
        """Re-resolve ``self.model_path`` when no explicit ``model_path`` was supplied."""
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
        except Exception as e:
            recovery = self._classify_generative_recovery_action(str(e))
            self._record_degraded_fallback(str(e), recovery)
            logging.error(f"Failed to load generative model in generator property: {e}")
            return None

    @generator.setter
    def generator(self, value):
        self._generator = value
        self._explicit_generator = value is not None

    def unload(self):
        """Unload generative naming strategy model references and worker processes."""
        self._gguf_active = False
        self._gguf_failed = False
        self._gguf_session_crypto = None
        self._gguf_session_key = None
        input_queue = getattr(self, "_gguf_input_queue", None)
        if input_queue:
            try:
                input_queue.cancel_join_thread()
                input_queue.close()
            except (OSError, RuntimeError, ValueError, AttributeError):
                logging.debug(
                    "Closing GGUF input queue during unload failed", exc_info=True
                )
            self._gguf_input_queue = None

        output_queue = getattr(self, "_gguf_output_queue", None)
        if output_queue:
            try:
                output_queue.cancel_join_thread()
                output_queue.close()
            except (OSError, RuntimeError, ValueError, AttributeError):
                logging.debug(
                    "Closing GGUF output queue during unload failed", exc_info=True
                )
            self._gguf_output_queue = None

        gguf_proc = getattr(self, "_gguf_process", None)
        if gguf_proc:
            try:
                gguf_proc.terminate()
                cooperative_join(gguf_proc, timeout=1.0)
                if gguf_proc.is_alive():
                    gguf_proc.kill()
                gguf_proc.close()
            except (OSError, RuntimeError, ValueError, AttributeError):
                logging.debug(
                    "Terminating GGUF process during unload failed", exc_info=True
                )
            self._gguf_process = None

        self._generator = None
        self._model_initialized = False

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

    def _validate_generative_runtime_before_plan(self) -> None:
        """Pre-validate local GGUF weights and runtime dependencies before plan generation."""
        from app.core.downloader import (
            find_first_gguf_file,
            is_llama_cpp_available,
            validate_gguf_file,
        )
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
            gguf_file = find_first_gguf_file(self.model_path)
            valid_gguf, detail = validate_gguf_file(gguf_file)
            if not valid_gguf:
                self._record_degraded_fallback(detail, "CONFIGURE_GENERATIVE_MODEL")
                return
            if not is_llama_cpp_available():
                self._record_degraded_fallback(
                    "Local GGUF weights verified, but llama-cpp-python is not installed. "
                    "Install 'smart-autosorter[ml]'.",
                    "INSTALL_ML_EXTRA",
                )
                return
        elif is_gguf_model_dir(self.model_path):
            gguf_file = find_first_gguf_file(self.model_path)
            valid_gguf, detail = validate_gguf_file(gguf_file)
            if not valid_gguf:
                self._record_degraded_fallback(detail, "CONFIGURE_GENERATIVE_MODEL")
                return
            try:
                from app.core.shared_registry import SharedModelRegistry

                SharedModelRegistry.get_instance().verify_integrity(
                    "generative_naming", self.model_path
                )
            except (ModelVerificationError, OSError, ValueError, RuntimeError) as exc:
                self._record_degraded_fallback(str(exc), "CONFIGURE_GENERATIVE_MODEL")
                return
            if not is_llama_cpp_available():
                self._record_degraded_fallback(
                    "Local GGUF weights verified, but llama-cpp-python is not installed. "
                    "Install 'smart-autosorter[ml]'.",
                    "INSTALL_ML_EXTRA",
                )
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
        self._model_initialized = True

        if not self._gguf_failed and is_gguf_model_dir(self.model_path):
            try:
                from app.core.downloader import (
                    find_first_gguf_file,
                    is_llama_cpp_available,
                    validate_gguf_file,
                )
                from app.core.shared_registry import SharedModelRegistry

                gguf_file = find_first_gguf_file(self.model_path)
                valid_gguf, gguf_detail = validate_gguf_file(gguf_file)
                if not valid_gguf:
                    raise ValueError(gguf_detail)

                if not self._is_custom_generative_path():
                    SharedModelRegistry.get_instance().verify_integrity(
                        "generative_naming", str(self.model_path)
                    )

                if not is_llama_cpp_available():
                    self._gguf_failed = True
                    self._record_degraded_fallback(
                        "Local GGUF weights verified, but llama-cpp-python is not installed. "
                        "Install 'smart-autosorter[ml]'.",
                        "INSTALL_ML_EXTRA",
                    )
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
            except Exception as e:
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
        self._gguf_active = False
        input_queue = getattr(self, "_gguf_input_queue", None)
        if input_queue:
            try:
                input_queue.cancel_join_thread()
                input_queue.close()
            except Exception:
                pass
            self._gguf_input_queue = None

        output_queue = getattr(self, "_gguf_output_queue", None)
        if output_queue:
            try:
                output_queue.cancel_join_thread()
                output_queue.close()
            except Exception:
                pass
            self._gguf_output_queue = None

        if self._gguf_process:
            try:
                self._gguf_process.terminate()
                cooperative_join(self._gguf_process, timeout=1.0)
                if self._gguf_process.is_alive():
                    self._gguf_process.kill()
                self._gguf_process.close()
            except Exception:
                pass
            self._gguf_process = None

        from app.core.path_utils import is_packaged

        if is_packaged():
            base_path = os.path.dirname(sys.executable)
        else:
            base_path = os.path.dirname(
                os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
            )

        local_gen_path = os.path.join(base_path, "offline_bundle", "generative_naming")
        from app.config import get_app_dir

        user_gen_path = str(get_app_dir() / "generative_naming")
        user_models_gen_path = str(get_app_dir() / "models" / "generative_naming")

        if (
            not self.model_path
            or (
                os.path.isdir(self.model_path)
                and not os.path.exists(os.path.join(self.model_path, "config.json"))
            )
            or os.path.isfile(self.model_path)
        ):
            from app.core.path_utils import get_meipass_dir

            mei_dir = get_meipass_dir()
            if mei_dir:
                mei_gen_path = os.path.join(
                    mei_dir, "offline_bundle", "generative_naming"
                )
                if os.path.exists(mei_gen_path):
                    self.model_path = mei_gen_path

            if (
                not self.model_path
                or os.path.isfile(self.model_path)
                or not os.path.exists(os.path.join(self.model_path, "config.json"))
            ):
                if os.path.exists(local_gen_path):
                    self.model_path = local_gen_path
                elif os.path.exists(user_gen_path):
                    self.model_path = user_gen_path
                elif os.path.exists(user_models_gen_path):
                    self.model_path = user_models_gen_path
                elif not self._gguf_failed:
                    self.model_path = None

        self._init_pytorch_model()

    def _init_pytorch_model(self):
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
        except Exception as e:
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
            except Exception as e:
                logging.warning(f"Failed to write prompt dump to '{dump_file}': {e}")

        prompt = scrub_inference_prompt(prompt)

        if self._gguf_active and not self._gguf_failed:
            if not self._gguf_process or not self._gguf_process.is_alive():
                logging.error("GGUF process died unexpectedly")
                self._fallback_to_pytorch()
            else:
                try:
                    task_data = {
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
                    estimated_tokens = len(prompt) // 4
                    timeout = max(8.0, min(60.0, 8.0 + (estimated_tokens / 20.0)))
                    raw_res = cooperative_queue_get(
                        self._gguf_output_queue, timeout=timeout
                    )
                    if isinstance(raw_res, bytes) and gguf_key:
                        res = decrypt_ipc_payload(raw_res, gguf_key)
                    else:
                        res = raw_res
                    if not isinstance(res, dict) or "error" in res or "text" not in res:
                        err_msg = (
                            res.get("error")
                            if isinstance(res, dict)
                            else "Null or incomplete response"
                        )
                        raise RuntimeError(f"Worker constraint failure: {err_msg}")
                    return res["text"]
                except Exception as e:
                    logging.error(f"GGUF worker failed: {e}")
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
        except (ImportError, Exception):
            torch = None

        try:
            from transformers import LogitsProcessorList
        except (ImportError, Exception):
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
        except Exception:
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
            except Exception as e:
                logging.error(f"Failed to build logit biases: {e}")
        return token_biases

    def set_db_context(self, db, base_dir):
        """Set the database and base directory context for historical queries."""
        self.db = db
        self.base_dir = base_dir

    def _get_cluster_keywords(self, documents: list) -> str:
        import os
        from collections import defaultdict

        import numpy as np

        if not documents:
            return "Miscellaneous"

        # Coherence routing & Offline Similarity matching layer
        cached_decrypted_db_rows = None
        if getattr(self, "model_path", None):
            db = getattr(self, "db", None)
            base_dir = getattr(self, "base_dir", None)
            embedding_manager = None
            use_semantic = False

            pre_fetched_corpus = getattr(self, "pre_fetched_corpus", None)
            if pre_fetched_corpus is not None:
                model_metadata = pre_fetched_corpus.get("model_metadata")
                if model_metadata and getattr(self, "model_path", None):
                    try:
                        from app.core.semantic_embeddings import (
                            SemanticEmbeddingManager,
                        )

                        dummy_db = InMemoryDBMock(model_metadata)
                        embedding_manager = SemanticEmbeddingManager(
                            dummy_db, model_path=self.model_path
                        )
                        if (
                            not embedding_manager.is_mock
                            and not embedding_manager.is_reconstruction_active()
                        ):
                            use_semantic = True
                    except Exception as e:
                        logging.error(
                            f"Failed to initialize SemanticEmbeddingManager in child process: {e}"
                        )
            elif db:
                try:
                    from app.core.semantic_embeddings import SemanticEmbeddingManager

                    embedding_manager = SemanticEmbeddingManager(
                        db, model_path=getattr(self, "model_path", None)
                    )
                    if (
                        not embedding_manager.is_mock
                        and not embedding_manager.is_reconstruction_active()
                    ):
                        use_semantic = True
                except Exception as e:
                    logging.error(
                        f"Failed to initialize SemanticEmbeddingManager for strategy: {e}"
                    )

            filtered_documents = [
                sanitize_text(doc)
                for doc in documents
                if doc and not doc.startswith("[STATUS:") and sanitize_text(doc).strip()
            ]
            if not filtered_documents:
                filtered_documents = [sanitize_text(doc) for doc in documents if doc]

            cluster_vectors = []
            if use_semantic and embedding_manager:
                try:
                    cluster_vectors = [
                        embedding_manager.get_embedding(doc)
                        for doc in filtered_documents
                    ]
                except Exception as e:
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
                except Exception as e:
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
                        logging.info(
                            f"Cohesion score {cohesion_score:.4f} is below 0.3. Routing to 'Review Required' without initiating generative model."
                        )
                        return "Review Required"

                    # Compare against a history of user-verified folder vectors to determine semantic similarity
                    historical_folder_vectors = defaultdict(list)
                    if pre_fetched_corpus is not None:
                        for ex in pre_fetched_corpus.get("examples", []):
                            folder = ex.get("user_verified_target_path")
                            v = ex.get("vector")
                            if use_semantic and embedding_manager is not None:
                                if folder and v:
                                    if embedding_manager.validate_vector_dimension(v):
                                        historical_folder_vectors[folder].append(v)
                    elif (
                        db
                        and base_dir
                        and callable(
                            getattr(db, "get_verified_historical_vectors", None)
                        )
                    ):
                        try:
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
                        except Exception as e:
                            logging.error(
                                f"Failed to query historical folder vectors: {e}"
                            )

                    # If TF-IDF mode, vectorize historical documents using TF-IDF
                    if not use_semantic:
                        historical_folder_texts = defaultdict(list)
                        if pre_fetched_corpus is not None:
                            for ex in pre_fetched_corpus.get("examples", []):
                                folder = ex.get("user_verified_target_path")
                                text = ex.get("text")
                                if folder and text:
                                    historical_folder_texts[folder].append(text)
                        elif db and base_dir:
                            try:
                                all_docs = db.get_all_documents(base_dir)
                                for doc in all_docs:
                                    if len(doc) > 3 and doc[1] and doc[3]:
                                        folder = doc[3]
                                        text = doc[1]
                                        if (
                                            folder
                                            and text
                                            and not text.startswith("[STATUS:")
                                        ):
                                            historical_folder_texts[folder].append(text)
                            except Exception as e:
                                logging.error(
                                    f"Failed to query historical docs for TF-IDF: {e}"
                                )

                        if historical_folder_texts:
                            try:
                                all_texts = []
                                folder_indices = []
                                for folder, texts in historical_folder_texts.items():
                                    for text in texts:
                                        sanitized_t = sanitize_text(text or "")
                                        if sanitized_t and not sanitized_t.startswith(
                                            "[STATUS:"
                                        ):
                                            all_texts.append(sanitized_t)
                                            folder_indices.append(folder)

                                if all_texts:
                                    from sklearn.feature_extraction.text import (
                                        TfidfVectorizer,
                                    )

                                    hist_vectorizer = TfidfVectorizer(
                                        stop_words=list(self.stop_words)
                                        if getattr(self, "stop_words", None)
                                        else "english",
                                        max_features=1000,
                                    )
                                    hist_X = hist_vectorizer.fit_transform(all_texts)
                                    curr_X = hist_vectorizer.transform(
                                        [sanitize_text(d) for d in filtered_documents]
                                    )
                                    cluster_vectors_tfidf = [
                                        row.toarray()[0] for row in curr_X
                                    ]
                                    cluster_centroid_tfidf = np.mean(
                                        cluster_vectors_tfidf, axis=0
                                    )

                                    for idx, folder in enumerate(folder_indices):
                                        vec = hist_X[idx].toarray()[0]
                                        historical_folder_vectors[folder].append(vec)

                                    cluster_centroid = cluster_centroid_tfidf
                            except Exception as e:
                                logging.error(
                                    f"Failed to compute historical TF-IDF vectors: {e}"
                                )

                    # Calculate historical folder centroids and best match similarity
                    historical_folder_centroids = {}
                    for folder, vecs in historical_folder_vectors.items():
                        if vecs:
                            historical_folder_centroids[folder] = np.asarray(
                                vecs, dtype=np.float32
                            ).mean(axis=0)

                    best_match_folder = None
                    best_match_similarity = -1.0

                    if historical_folder_centroids:
                        folders = list(historical_folder_centroids.keys())
                        centroids_matrix = np.array(
                            [historical_folder_centroids[f] for f in folders],
                            dtype=np.float32,
                        )
                        centroids_norms = np.linalg.norm(centroids_matrix, axis=1)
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
                    if historical_folder_centroids:
                        if best_match_similarity >= 0.85:
                            logging.info(
                                f"High-confidence match: {best_match_folder} (similarity {best_match_similarity:.4f} >= 0.85). Bypassing generative."
                            )
                            import string

                            from app.core.path_utils import (
                                sanitize_name,
                                scrub_pii_from_filename,
                            )
                            from app.core.text_utils import sanitize_secret_patterns

                            clean_match = sanitize_secret_patterns(
                                cast(str, best_match_folder)
                            )
                            clean_match = scrub_pii_from_filename(clean_match)
                            clean_match = (
                                " ".join(clean_match.split())
                                .strip(string.punctuation)
                                .strip()
                            )
                            if clean_match and len(clean_match) >= 2:
                                safe_match = sanitize_name(clean_match)
                                if (
                                    safe_match
                                    and len(safe_match) >= 2
                                    and safe_match != "Unnamed_safe"
                                ):
                                    return safe_match
                            return super()._get_cluster_keywords(documents)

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
        filtered_documents = [
            doc
            for doc in documents
            if doc and not doc.startswith("[STATUS:") and doc.strip()
        ]
        if not filtered_documents:
            filtered_documents = documents

        pre_fetched_corpus = getattr(self, "pre_fetched_corpus", None)
        if pre_fetched_corpus is not None:
            # In-memory pre-fetched few-shot logic
            model_metadata = pre_fetched_corpus.get("model_metadata")
            if model_metadata and getattr(self, "model_path", None):
                try:
                    from app.core.semantic_embeddings import SemanticEmbeddingManager

                    dummy_db = InMemoryDBMock(model_metadata)
                    embedding_manager = SemanticEmbeddingManager(
                        dummy_db, model_path=self.model_path
                    )
                    if (
                        not embedding_manager.is_mock
                        and not embedding_manager.is_reconstruction_active()
                    ):
                        use_semantic = True
                except Exception as e:
                    logging.error(
                        f"Failed to initialize SemanticEmbeddingManager in child process: {e}"
                    )
                    use_semantic = False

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

                            non_text_media_exts = {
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
                            for ex in pre_fetched_corpus.get("examples", []):
                                filepath = ex["filepath"]
                                user_verified_target = ex["user_verified_target_path"]
                                v = ex.get("vector")
                                if v:
                                    dot_idx = filepath.rfind(".")
                                    ext = (
                                        filepath[dot_idx:].lower()
                                        if dot_idx != -1
                                        else ""
                                    )
                                    if (
                                        ext in non_text_media_exts
                                        or not registry.is_supported(ext)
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
                                    few_shot_lines = []
                                    few_shot_lines.append(
                                        "Here are some historical examples of documents and their corresponding user-corrected folder names:"
                                    )
                                    for ex_idx, (ex, sim) in enumerate(top_examples):
                                        snippet = (
                                            ex.get("text", "")[:500]
                                            .replace("\n", " ")
                                            .strip()
                                        )
                                        if not snippet:
                                            snippet = os.path.basename(ex["filepath"])

                                        folder_name = ex["user_verified_target_path"]
                                        few_shot_lines.append(
                                            f"Example {ex_idx + 1}:\nDocument: {snippet}\nFolder Name: {folder_name}"
                                        )
                                    few_shot_context = (
                                        "\n\n".join(few_shot_lines) + "\n\n"
                                    )
                    except Exception as e:
                        logging.error(
                            f"Semantic historical matching failed in child process: {e}"
                        )
                        top_examples = []
                        few_shot_context = ""

            if not use_semantic or not top_examples:
                fallback_top_examples = []
                historical_examples = []
                from app.core.extractor_strategies import registry

                non_text_media_exts = {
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
                for ex in pre_fetched_corpus.get("examples", []):
                    filepath = ex["filepath"]
                    ext_dot = filepath.rfind(".")
                    ext_check = filepath[ext_dot:].lower() if ext_dot != -1 else ""
                    if ext_check in non_text_media_exts or not registry.is_supported(
                        ext_check
                    ):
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

                if historical_examples:
                    try:
                        from sklearn.feature_extraction.text import TfidfVectorizer
                        from sklearn.metrics.pairwise import cosine_similarity

                        stop_words_list = (
                            list(self.stop_words)
                            if getattr(self, "stop_words", None)
                            else "english"
                        )
                        vectorizer = TfidfVectorizer(
                            stop_words=stop_words_list,
                            max_features=1000,
                            sublinear_tf=True,
                        )

                        hist_texts = [
                            sanitize_text(ex["text"] or "")
                            for ex in historical_examples
                        ]
                        target_text = sanitize_text(" ".join(filtered_documents or []))

                        hist_vectors = vectorizer.fit_transform(hist_texts)
                        target_vector = vectorizer.transform([target_text])

                        similarities = cosine_similarity(
                            target_vector, hist_vectors
                        ).flatten()

                        sorted_indices = similarities.argsort()[::-1]

                        for idx in sorted_indices:
                            if similarities[idx] >= 0.1:
                                fallback_top_examples.append(
                                    (historical_examples[idx], similarities[idx])
                                )
                                if len(fallback_top_examples) >= 3:
                                    break
                    except Exception as e:
                        logging.error(
                            f"Error querying TF-IDF historical examples in child process fallback: {e}"
                        )

                if fallback_top_examples:
                    try:
                        few_shot_lines = []
                        few_shot_lines.append(
                            "Here are some historical examples of documents and their corresponding user-corrected folder names:"
                        )
                        for ex_idx, (ex, sim) in enumerate(fallback_top_examples):
                            snippet = ex["text"][:500].replace("\n", " ").strip()
                            folder_name = ex["target_path"]
                            few_shot_lines.append(
                                f"Example {ex_idx + 1}:\nDocument: {snippet}\nFolder Name: {folder_name}"
                            )
                        few_shot_context = "\n\n".join(few_shot_lines) + "\n\n"
                    except Exception as e:
                        logging.error(
                            f"Error formatting few_shot_context in child process fallback: {e}"
                        )

        elif db and base_dir:
            try:
                from app.core.semantic_embeddings import SemanticEmbeddingManager

                embedding_manager = SemanticEmbeddingManager(
                    db, model_path=getattr(self, "model_path", None)
                )
                if (
                    not embedding_manager.is_mock
                    and not embedding_manager.is_reconstruction_active()
                ):
                    use_semantic = True
            except Exception as e:
                logging.error(
                    f"Failed to initialize SemanticEmbeddingManager for strategy: {e}"
                )
                use_semantic = False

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

                        non_text_media_exts = {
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
                        allowed_text_exts = {
                            ext
                            for ext in registry._extractors
                            if ext not in non_text_media_exts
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
                                    few_shot_lines = []
                                    few_shot_lines.append(
                                        "Here are some historical examples of documents and their corresponding user-corrected folder names:"
                                    )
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
                                                for (
                                                    fp,
                                                    decrypted,
                                                ) in db.get_documents_by_filepaths(
                                                    base_dir, missing_fps
                                                ):
                                                    doc_snippets[
                                                        fp.replace("\\", "/")
                                                    ] = decrypted
                                        except Exception as e:
                                            logging.error(
                                                f"Failed to fetch decrypted document snippets for semantic exemplars: {e}"
                                            )

                                    for ex_idx, (ex, sim) in enumerate(top_examples):
                                        import os

                                        fp = ex["filepath"].replace("\\", "/")
                                        raw_snippet = doc_snippets.get(fp)
                                        snippet = (
                                            raw_snippet[:500].replace("\n", " ").strip()
                                            if raw_snippet
                                            else None
                                        )
                                        if not snippet:
                                            snippet = os.path.basename(ex["filepath"])

                                        folder_name = ex["user_verified_target_path"]
                                        few_shot_lines.append(
                                            f"Example {ex_idx + 1}:\nDocument: {snippet}\nFolder Name: {folder_name}"
                                        )
                                    few_shot_context = (
                                        "\n\n".join(few_shot_lines) + "\n\n"
                                    )
                except Exception as e:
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

                    # 1. Retrieve the incremental TF-IDF statistics from DB
                    N, top_terms, doc_terms, doc_metadata = db.get_tfidf_stats(base_dir)

                    if N > 0 and top_terms and doc_terms:
                        # Build vocabulary mapping and IDF weights
                        vocab = {term: idx for idx, (term, df) in enumerate(top_terms)}
                        idf_weights = {
                            term: math.log((1 + N) / (1 + df)) + 1
                            for term, df in top_terms
                        }

                        from collections import defaultdict

                        hist_vectors = []
                        historical_examples_meta = []
                        cached_matrix_rows = db.get_tfidf_matrix_cache(base_dir)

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

                        if hist_vectors:
                            # Tokenize target text
                            target_text = sanitize_text(
                                " ".join(filtered_documents or [])
                            )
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
                            except Exception:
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
                                        t
                                        for t in target_tokens
                                        if t not in stop_words_list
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
                            hist_vectors_arr = np.array(hist_vectors)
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
                except Exception as e:
                    logging.error(
                        f"Incremental TF-IDF similarity calculation failed: {e}. Falling back to standard."
                    )

            # Traditional fallback if incremental didn't return any top examples
            if not fallback_top_examples:
                historical_examples = []
                if db and base_dir:
                    try:
                        import os

                        from app.core.extractor_strategies import registry

                        non_text_media_exts = {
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
                        all_docs = db.get_all_documents(base_dir)
                        for doc in all_docs:
                            # doc is (filepath, decrypted_text, file_hash, user_verified_target_path)
                            if len(doc) > 3 and doc[1] and doc[3]:
                                filepath = doc[0]
                                ext_dot = filepath.rfind(".")
                                ext_check = (
                                    filepath[ext_dot:].lower() if ext_dot != -1 else ""
                                )
                                if (
                                    ext_check in non_text_media_exts
                                    or not registry.is_supported(ext_check)
                                ):
                                    continue
                                decrypted_text = doc[1]
                                if decrypted_text.startswith("[STATUS:"):
                                    continue

                                historical_examples.append(
                                    {"text": decrypted_text, "target_path": doc[3]}
                                )
                    except Exception as e:
                        logging.error(
                            f"Error reading historical documents from DB for fallback: {e}"
                        )

                if historical_examples:
                    try:
                        from sklearn.feature_extraction.text import TfidfVectorizer
                        from sklearn.metrics.pairwise import cosine_similarity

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
                            sanitize_text(ex["text"] or "")
                            for ex in historical_examples
                        ]
                        target_text = sanitize_text(" ".join(filtered_documents or []))

                        # Fit vocabulary and IDF weights exclusively using historical document data to prevent target-driven weight warping
                        hist_vectors = vectorizer.fit_transform(hist_texts)
                        target_vector = vectorizer.transform([target_text])

                        similarities = cosine_similarity(
                            target_vector, hist_vectors
                        ).flatten()

                        # Get indices sorted by similarity descending
                        sorted_indices = similarities.argsort()[::-1]

                        # Retrieve top matching examples (up to 3) with similarity >= 0.1
                        for idx in sorted_indices:
                            if similarities[idx] >= 0.1:
                                fallback_top_examples.append(
                                    (historical_examples[idx], similarities[idx])
                                )
                                if len(fallback_top_examples) >= 3:
                                    break
                    except Exception as e:
                        logging.error(
                            f"Error querying TF-IDF historical examples in fallback: {e}"
                        )

            if fallback_top_examples:
                try:
                    few_shot_lines = []
                    few_shot_lines.append(
                        "Here are some historical examples of documents and their corresponding user-corrected folder names:"
                    )
                    for ex_idx, (ex, sim) in enumerate(fallback_top_examples):
                        # Language model prompt context safety: truncate to 500 characters
                        snippet = ex["text"][:500].replace("\n", " ").strip()
                        folder_name = ex["target_path"]
                        few_shot_lines.append(
                            f"Example {ex_idx + 1}:\nDocument: {snippet}\nFolder Name: {folder_name}"
                        )
                    few_shot_context = "\n\n".join(few_shot_lines) + "\n\n"
                except Exception as e:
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
            except Exception as e:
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

                # Centralized secret pattern sanitization before final OS path sanitization
                from app.core.path_utils import sanitize_name, scrub_pii_from_filename
                from app.core.text_utils import sanitize_secret_patterns

                name = sanitize_secret_patterns(name)
                name = scrub_pii_from_filename(name)
                name = " ".join(name.split()).strip(string.punctuation).strip()

                if not name or len(name) < 2:
                    return super()._get_cluster_keywords(documents)

                # Final OS-level path sanitization
                name = sanitize_name(name)

                if not name or len(name) < 2 or name == "Unnamed_safe":
                    return super()._get_cluster_keywords(documents)

                return name
        except Exception as e:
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
                except Exception as e:
                    logging.warning(
                        f"Error querying PluginRegistry for strategy '{name}': {e}"
                    )
        return self._strategies.get(name)


clustering_registry = ClusteringRegistry()
