"""Robust Local Verification with Automatic Reconstruction for ONNX Semantic Embeddings."""

import contextlib
import hashlib
import logging
import os
import random
import sys
import threading
import time
import weakref
from collections.abc import Sequence
from typing import Any, cast

import numpy as np

from app.core.cache import BoundedMemoryCache
from app.core.exceptions import SemanticEmbeddingError


class ModelValidationError(SemanticEmbeddingError, ValueError):
    """Raised when the active model configuration contract or SHA-256 validation fails."""


# Embedding work drops its thread to the lowest priority so sorting never
# starves the desktop. Tests turn this off; the change can't be undone in-thread.
LOWER_THREAD_PRIORITY = True


def set_low_priority():
    """Set the current thread to low priority in a platform-independent way."""
    if not LOWER_THREAD_PRIORITY:
        return
    try:
        if sys.platform != "win32":
            os.nice(19)  # Lowest priority on Unix
        else:
            import ctypes

            # GetCurrentThread returns a pseudo-handle for the current thread
            handle = ctypes.windll.kernel32.GetCurrentThread()
            # THREAD_PRIORITY_BELOW_NORMAL is -1. Using ctypes is extremely robust and does not depend on pywin32
            ctypes.windll.kernel32.SetThreadPriority(handle, -1)
    except Exception:
        logging.debug("Could not lower thread priority", exc_info=True)


class ModelProperties(tuple):
    """Subclass of tuple to hold signature, dimensions, and version while tracking validity."""

    is_valid: bool
    _onnx_file: str | None = None

    def __new__(
        cls, signature: str, dimensions: int, version: str, is_valid: bool = True
    ):
        """Create a new instance of ModelProperties."""
        obj = super().__new__(cls, (signature, dimensions, version))
        obj.is_valid = is_valid
        obj._onnx_file = None
        return obj


def _find_onnx_model_file(model_path: str | None) -> str | None:
    """Locate the first ONNX model file within a file or directory path."""
    if not model_path or not os.path.exists(model_path):
        return None
    if os.path.isdir(model_path):
        for root, _, files in os.walk(model_path):
            for f in files:
                if f.lower().endswith(".onnx"):
                    return os.path.join(root, f)
        return None
    if model_path.lower().endswith(".onnx"):
        return model_path
    return None


def _l2_normalize_vector(vector: np.ndarray) -> list[float]:
    """Return a unit L2-normalized vector as a plain Python float list."""
    norm = np.linalg.norm(vector)
    if norm > 0:
        return (vector / norm).tolist()
    return vector.tolist()


def _parse_onnx_type(node_type_str) -> type:
    """Parse the ONNX type string (e.g., 'tensor(int64)') to a numpy dtype."""
    if not isinstance(node_type_str, str):
        try:
            node_type_str = str(node_type_str)
        except Exception:
            logging.debug("Could not stringify ONNX node type", exc_info=True)
            return np.int64

    lower_type = node_type_str.lower()
    if "int64" in lower_type:
        return np.int64
    elif "int32" in lower_type:
        return np.int32
    elif "int16" in lower_type:
        return np.int16
    elif "int8" in lower_type:
        return np.int8
    elif "uint64" in lower_type:
        return np.uint64
    elif "uint32" in lower_type:
        return np.uint32
    elif "uint16" in lower_type:
        return np.uint16
    elif "uint8" in lower_type:
        return np.uint8
    elif "float16" in lower_type:
        return np.float16
    elif "float" in lower_type:
        return np.float32
    elif "double" in lower_type:
        return np.float64

    return np.int64


_model_properties_cache = BoundedMemoryCache(max_size=500)
_model_properties_cache_lock = threading.Lock()


def get_active_model_properties(model_path: str | None) -> tuple[str, int, str]:
    """Get active model signature (SHA-256 hash), dimensions, and version.

    Returns (signature, dimensions, version).
    """
    signature = "default_onnx_sig"
    dimensions = 384
    version = "1.0.0"
    is_valid = True

    if model_path is None:
        return ModelProperties(signature, dimensions, version, is_valid)

    # Fast path: check if we can resolve the onnx file and retrieve its modification time
    onnx_file = _find_onnx_model_file(model_path)

    if onnx_file and os.path.exists(onnx_file):
        try:
            mtime = os.path.getmtime(onnx_file)
        except OSError:
            mtime = 0.0

        cache_key = (model_path, onnx_file, mtime)
        with _model_properties_cache_lock:
            if cache_key in _model_properties_cache:
                return _model_properties_cache[cache_key]

        # Cache miss: compute properties by reading and parsing the file
        from app.core.shared_registry import SharedModelRegistry

        registry = SharedModelRegistry.get_instance()
        try:
            signature = registry._get_cached_file_hash(onnx_file)
        except Exception:
            logging.debug("Could not hash ONNX model %s", onnx_file, exc_info=True)
            signature = f"sig_{os.path.basename(onnx_file)}"

        # Try reading dimensions from the model if onnxruntime is available
        try:
            dimensions = registry._probe_onnx_output_dimensions(
                onnx_file,
                strict_positive_int=False,
                default_dimensions=384,
            )
        except Exception:
            logging.debug(
                "Could not read ONNX model dimensions for %s", onnx_file, exc_info=True
            )
            is_valid = False

        version_file = os.path.join(os.path.dirname(onnx_file), "version.txt")
        if os.path.exists(version_file):
            with contextlib.suppress(OSError, UnicodeDecodeError):
                with open(version_file) as vf:
                    version = vf.read().strip()

        props = ModelProperties(signature, dimensions, version, is_valid)
        props._onnx_file = onnx_file
        with _model_properties_cache_lock:
            _model_properties_cache[cache_key] = props
        return props
    else:
        is_valid = False
        return ModelProperties(signature, dimensions, version, is_valid)


class SemanticEmbeddingManager:
    """Manages active ONNX model profiles and schedules background vector reconstruction."""

    _active_instances = weakref.WeakSet()
    _instances_lock = threading.Lock()
    # Check the model files on disk when a manager is built. Tests that use
    # stand-in models turn this off and pass force_validation=True to opt back in.
    validate_on_init: bool = True

    @classmethod
    def stop_all(cls):
        """Stop all active SemanticEmbeddingManager threads gracefully."""
        with cls._instances_lock:
            instances = list(cls._active_instances)
        for inst in instances:
            try:
                inst.stop()
            except Exception:
                logging.debug("Failed to stop embedding manager", exc_info=True)

    def __init__(
        self,
        db,
        model_path: str | None = None,
        bypass_validation: bool = False,
        force_validation: bool = False,
    ):
        self.db = db
        self.model_path = model_path
        self._initial_model_path: str | None = model_path
        self._reconstruction_thread = None
        self._stop_requested = False
        self._lock = threading.Lock()

        with self._instances_lock:
            self._active_instances.add(self)

        # Load active model properties from disk/file
        properties = get_active_model_properties(model_path)
        self.signature = properties[0]
        self.dimensions = properties[1]
        self.version = properties[2]
        self.is_model_valid = getattr(properties, "is_valid", True)
        self._resolved_onnx_model_path: str | None = model_path
        self._resolved_onnx_file: str | None = getattr(properties, "_onnx_file", None)
        self._session_input_specs_cache: tuple[Any, list[tuple[str, type]]] | None = (
            None
        )

        self.validation_error_message = None

        self.force_validation = force_validation
        self.degradation_state = "HEALTHY"
        self.is_degraded = False
        self.degradation_reason = None
        self.suggested_recovery_action = None

        if self.model_path is not None and not bypass_validation:
            if force_validation or self.validate_on_init:
                try:
                    self.validate_model_assets()
                except Exception as e:
                    err_msg, _ = self._record_degraded_fallback(error=e)
                    if force_validation:
                        raise
                    logging.warning(
                        "Semantic embedding validation failed (%s); falling back to TF-IDF keyword clustering.",
                        err_msg,
                    )
                    self.model_path = None
                    self._resolved_onnx_model_path = None
                    self._resolved_onnx_file = None
                    fallback_props = get_active_model_properties(None)
                    self.signature = fallback_props[0]
                    self.dimensions = fallback_props[1]
                    self.version = fallback_props[2]

        # Initialize global metadata and verify profile
        self.verify_active_model()

    def _resolve_onnx_file(self) -> str | None:
        """Return the cached ONNX file for ``self.model_path`` or discover it on disk."""
        if (
            self._resolved_onnx_file
            and self._resolved_onnx_model_path == self.model_path
            and os.path.exists(self._resolved_onnx_file)
        ):
            return self._resolved_onnx_file
        onnx_file = _find_onnx_model_file(self.model_path)
        self._resolved_onnx_model_path = self.model_path
        self._resolved_onnx_file = onnx_file
        return onnx_file

    def _classify_degraded_fallback(
        self,
        error: Exception | None = None,
        message: str | None = None,
    ) -> tuple[str, str]:
        """Classify failure reason and recovery guidance without overwriting prior weight errors."""
        if error is not None:
            err_msg = message or str(error)
            err_lower = err_msg.lower()
            missing_ml_extra = (
                isinstance(error, (ImportError, ModuleNotFoundError))
                or isinstance(error.__cause__, (ImportError, ModuleNotFoundError))
                or "onnxruntime" in err_lower
                or "transformers" in err_lower
            )
            recovery_action = (
                "INSTALL_ML_EXTRA" if missing_ml_extra else "RE_DOWNLOAD_MODEL"
            )
            return err_msg, recovery_action

        default_msg = "Model validation failed or files are missing."
        existing_msg = getattr(self, "validation_error_message", None)
        existing_action = getattr(self, "suggested_recovery_action", None)
        msg = message or existing_msg or default_msg
        msg_lower = msg.lower()

        if existing_action == "RE_DOWNLOAD_MODEL":
            return msg, "RE_DOWNLOAD_MODEL"

        has_prior_error = bool(message or existing_msg)
        if has_prior_error:
            missing_ml_runtime = (
                existing_action == "INSTALL_ML_EXTRA"
                or "onnxruntime" in msg_lower
                or "transformers" in msg_lower
            )
            return (
                msg,
                "INSTALL_ML_EXTRA" if missing_ml_runtime else "RE_DOWNLOAD_MODEL",
            )

        import importlib.util

        missing_ml_runtime = bool(
            self.model_path
            and os.path.exists(self.model_path)
            and (
                existing_action == "INSTALL_ML_EXTRA"
                or importlib.util.find_spec("onnxruntime") is None
            )
        )
        if missing_ml_runtime:
            return (
                "Optional 'onnxruntime' package is not installed.",
                "INSTALL_ML_EXTRA",
            )
        return msg, "RE_DOWNLOAD_MODEL"

    def _should_report_global_onnx_health(self) -> bool:
        """Return True only when this manager targets the active ONNX bundle path."""
        candidate = self._initial_model_path or self.model_path
        if not candidate:
            return True
        if str(candidate).lower().endswith(".gguf"):
            return False
        if os.path.isdir(candidate):
            try:
                entries = os.listdir(candidate)
            except OSError:
                entries = []
            has_gguf = any(fn.lower().endswith(".gguf") for fn in entries)
            has_onnx = any(fn.lower().endswith(".onnx") for fn in entries)
            if has_gguf and not has_onnx:
                return False

        from app.core.downloader import resolve_active_model_dir

        active_dir = resolve_active_model_dir()
        if active_dir:
            norm_active = os.path.abspath(os.path.expanduser(active_dir))
            norm_candidate = os.path.abspath(os.path.expanduser(candidate))
            if (
                norm_candidate != norm_active
                and os.path.dirname(norm_candidate) != norm_active
            ):
                return False
        return True

    def _record_degraded_fallback(
        self,
        error: Exception | None = None,
        message: str | None = None,
    ) -> tuple[str, str]:
        """Mark the manager invalid/degraded and report health to SharedModelRegistry."""
        err_msg, recovery_action = self._classify_degraded_fallback(
            error=error, message=message
        )
        self.is_model_valid = False
        self.is_degraded = True
        self.degradation_state = "DEGRADED_FALLBACK"
        self.degradation_reason = err_msg
        self.suggested_recovery_action = recovery_action
        self.validation_error_message = err_msg

        if self._should_report_global_onnx_health():
            from app.core.shared_registry import SharedModelRegistry

            SharedModelRegistry.get_instance().record_model_health(
                "onnx_embeddings",
                status="DEGRADED_FALLBACK",
                failure_reason=err_msg,
                suggested_recovery_action=recovery_action,
            )
        return err_msg, recovery_action

    @property
    def is_mock(self) -> bool:
        """Returns True if the engine is running in mock state (no valid physical model file exists)."""
        if not self.model_path:
            return True

        if getattr(self, "is_degraded", False):
            return True

        properties = get_active_model_properties(self.model_path)
        is_valid = getattr(properties, "is_valid", False)

        if is_valid != self.is_model_valid:
            self.signature = properties[0]
            self.dimensions = properties[1]
            self.version = properties[2]
            self.is_model_valid = is_valid
            if is_valid:
                self.verify_active_model()

        return not self.is_model_valid

    def verify_active_model(self):
        """Check active ONNX model signature/dimensions against stored metadata.

        If mismatch is found, update stored active model metadata without executing
        a full-database purge of old vectors.
        """
        stored_signature = self.db.get_model_metadata("active_model_signature")
        stored_dimensions_str = self.db.get_model_metadata("active_model_dimensions")
        stored_version = self.db.get_model_metadata("active_model_version")

        try:
            stored_dimensions = (
                int(stored_dimensions_str) if stored_dimensions_str else None
            )
        except ValueError:
            stored_dimensions = None

        mismatch = (
            stored_signature != self.signature
            or stored_dimensions != self.dimensions
            or stored_version != self.version
        )

        if mismatch:
            # Record new active model signature and settings
            self.db.set_model_metadata("active_model_signature", self.signature)
            self.db.set_model_metadata("active_model_dimensions", str(self.dimensions))
            self.db.set_model_metadata("active_model_version", self.version)

    def validate_model_assets(self):
        """Validate model properties against a strict configuration contract."""
        if not self.model_path:
            return

        # 1. Check if model path exists
        if not os.path.exists(self.model_path):
            raise ModelValidationError(f"Model path does not exist: {self.model_path}")

        # 2. Find the ONNX file
        onnx_file = self._resolve_onnx_file()

        if not onnx_file or not os.path.exists(onnx_file):
            raise ModelValidationError(
                f"Model path does not contain a valid ONNX model file: {self.model_path}"
            )

        # 3. Compute SHA-256 signature of the ONNX file via cached registry helper
        from app.core.shared_registry import SharedModelRegistry

        registry = SharedModelRegistry.get_instance()
        try:
            computed_sig = registry._get_cached_file_hash(onnx_file)
        except Exception as e:
            raise ModelValidationError(
                f"Failed to read or compute SHA-256 signature of ONNX model: {e}"
            ) from e

        # 4. Check signature against hashes registry
        from app.core.hashes_registry import HASHES

        valid_onnx_hashes = set()
        for category, files in HASHES.items():
            if "model.onnx" in files:
                valid_onnx_hashes.add(files["model.onnx"])

        if computed_sig not in valid_onnx_hashes:
            raise ModelValidationError(
                f"Model SHA-256 signature mismatch or unrecognized: '{computed_sig}'. "
                f"Expected one of: {list(valid_onnx_hashes)}"
            )

        # 5. Check tokenizer files exist
        model_dir = (
            os.path.dirname(onnx_file)
            if not os.path.isdir(self.model_path)
            else self.model_path
        )
        required_tokenizer_files = ["vocab.txt", "tokenizer_config.json"]
        for tf in required_tokenizer_files:
            tf_path = os.path.join(model_dir, tf)
            if not os.path.exists(tf_path):
                raise ModelValidationError(f"Required tokenizer file is missing: {tf}")

        # 6. Check ONNX session initialization and dimensions
        try:
            registry._probe_onnx_output_dimensions(onnx_file, strict_positive_int=True)
        except ValueError as e:
            raise ModelValidationError(str(e)) from e
        except (ImportError, ModuleNotFoundError) as e:
            raise ModelValidationError(
                f"Optional ML dependency 'onnxruntime' is not installed ({e}). "
                "Install 'smart-autosorter[ml]' to enable semantic embeddings."
            ) from e
        except Exception as e:
            raise ModelValidationError(
                f"ONNX session initialization or dimension extraction failed: {e}"
            ) from e

    def is_reconstruction_active(self) -> bool:
        """Return whether background reconstruction is currently running."""
        with self._lock:
            if self._reconstruction_thread and self._reconstruction_thread.is_alive():
                return True
            return False

    def _has_reconstruction_consent(self) -> bool:
        """Return True when background vector reconstruction is permitted under AI consent."""
        from app.core.shared_registry import SharedModelRegistry

        registry = SharedModelRegistry.get_instance()
        if self.model_path is not None:
            return registry._is_consent_granted()
        active_settings = registry._resolve_settings()
        return getattr(active_settings, "AI_CONSENT_GRANTED", None) is not False

    def _can_reconstruct(self) -> bool:
        """Return True if the manager is healthy and permitted by AI consent to persist vectors."""
        if getattr(self, "is_degraded", False):
            return False
        return self._has_reconstruction_consent()

    def trigger_reconstruction(self, base_dir: str):
        """Schedule non-blocking asynchronous background reconstruction if not already running."""
        if not self._can_reconstruct():
            return
        with self._instances_lock:
            self._active_instances.add(self)
        with self._lock:
            if self._reconstruction_thread and self._reconstruction_thread.is_alive():
                return
            self._stop_requested = False
            from app.core.shared_registry import ContextPropagatingThread

            self._reconstruction_thread = ContextPropagatingThread(
                target=self._run_reconstruction,
                args=(base_dir,),
                name="VectorReconstructionThread",
                daemon=True,
            )
            self._reconstruction_thread.start()

    def stop(self):
        """Stop background reconstruction thread gracefully."""
        with self._lock:
            self._stop_requested = True
        if self._reconstruction_thread and self._reconstruction_thread.is_alive():
            self._reconstruction_thread.join(timeout=10.0)

    def _reconstruct_doc_batch(
        self, base_dir: str, docs: list[tuple[str, str]]
    ) -> bool:
        """Embed and upsert a chunk of documents; return False if stopped, degraded, or unconsented."""
        if not self._can_reconstruct():
            return False
        batch = []
        for filepath, text in docs:
            with self._lock:
                if self._stop_requested:
                    return False
            if not self._can_reconstruct():
                return False
            vector = self.generate_embedding(text)
            if not self._can_reconstruct():
                return False
            batch.append((filepath, vector))

        with self._lock:
            if self._stop_requested:
                return False
        if not self._can_reconstruct():
            return False
        self.db.upsert_document_vectors(base_dir, batch, model_signature=self.signature)

        # Cooperative pause to ensure UI thread remains highly responsive
        time.sleep(0.02)
        return True

    def _run_reconstruction(self, base_dir: str):
        """Background thread target for embedding generation."""
        if not self._can_reconstruct():
            return
        set_low_priority()
        logging.info(
            "Starting background vector reconstruction for active model profile."
        )

        try:
            from app.core.shared_registry import block_external_network

            with block_external_network(reason="background vector reconstruction"):
                last_filepath: str | None = None
                while True:
                    with self._lock:
                        if self._stop_requested:
                            break
                    if not self._can_reconstruct():
                        break
                    # Memory Footprint Throttling: load no more than 50 records at once
                    docs = self.db.get_documents_missing_vectors(
                        base_dir,
                        limit=50,
                        offset=0,
                        active_model_signature=self.signature,
                        after_filepath=last_filepath,
                    )
                    if not docs:
                        break
                    if not self._reconstruct_doc_batch(base_dir, docs):
                        break
                    last_filepath = docs[-1][0]

                # Process in-memory tracked corrupted vectors for this base_dir
                with self._lock:
                    stop_now = self._stop_requested
                if not stop_now and self._can_reconstruct():
                    corrupted_paths = self.db.get_corrupted_vectors_by_base_dir(
                        base_dir
                    )
                    if corrupted_paths:
                        chunk_size = 50
                        for i in range(0, len(corrupted_paths), chunk_size):
                            with self._lock:
                                if self._stop_requested:
                                    break
                            if not self._can_reconstruct():
                                break
                            chunk = corrupted_paths[i : i + chunk_size]
                            # Fetch extracted_text of only these corrupt file paths
                            try:
                                docs = self.db.get_documents_by_filepaths(
                                    base_dir, chunk, exclude_sensitive=True
                                )
                            except TypeError:
                                docs = self.db.get_documents_by_filepaths(
                                    base_dir, chunk
                                )
                            if not docs:
                                continue
                            if not self._reconstruct_doc_batch(base_dir, docs):
                                break
        except Exception as e:
            logging.error(
                f"Error during background vector reconstruction: {e}", exc_info=True
            )
        finally:
            logging.info("Background vector reconstruction finished.")
            try:
                from app.core.db_conn import _cache_lock, _connection_cache

                tid = threading.get_ident()
                with _cache_lock:
                    for key in list(_connection_cache.keys()):
                        if key[1] == tid:
                            conn = _connection_cache.pop(key, None)
                            if conn:
                                try:
                                    conn.close()
                                except Exception:
                                    logging.debug(
                                        "Failed to close DB connection",
                                        exc_info=True,
                                    )
            except Exception:
                logging.debug("Failed to release thread DB connections", exc_info=True)

    def _generate_fallback_embedding(self, text: str | None) -> list[float]:
        """Generate deterministic, unit L2-normalized fallback vector embedding."""
        from app.core.text_utils import sanitize_text

        text = sanitize_text(text or "")
        text_cleaned = "".join((text or "").split())
        h = hashlib.sha256(text_cleaned.encode("utf-8")).digest()
        rng = random.Random(h)
        raw_vec = np.array(
            [rng.uniform(-1.0, 1.0) for _ in range(self.dimensions)],
            dtype=np.float32,
        )
        return _l2_normalize_vector(raw_vec)

    def get_embedding(self, text: str | None) -> list[float]:
        """Generate vector embedding of active model dimensions (alias for generate_embedding)."""
        return self.generate_embedding(text)

    def _get_session_input_specs(self, session: Any) -> list[tuple[str, type]]:
        """Resolve and cache ONNX session input names and numpy dtypes per session."""
        cached = getattr(self, "_session_input_specs_cache", None)
        if cached is not None and cached[0] is session:
            return cached[1]
        specs: list[tuple[str, type]] = []
        for node in session.get_inputs():
            node_name = node.name
            node_type_str = getattr(node, "type", "tensor(int64)")
            specs.append((node_name, _parse_onnx_type(node_type_str)))
        self._session_input_specs_cache = (session, specs)
        return specs

    def _build_session_inputs(
        self, session: Any, inputs: dict[str, Any]
    ) -> dict[str, Any]:
        """Build typed numpy input feed dictionary for an ONNX session run."""
        session_inputs: dict[str, Any] = {}
        ref_shape = None
        if "input_ids" in inputs and hasattr(inputs["input_ids"], "shape"):
            ref_shape = inputs["input_ids"].shape
        else:
            for v in inputs.values():
                if hasattr(v, "shape"):
                    ref_shape = v.shape
                    break

        for node_name, target_dtype in self._get_session_input_specs(session):
            if node_name in inputs:
                val = inputs[node_name]
                if hasattr(val, "astype"):
                    session_inputs[node_name] = val.astype(target_dtype)
                else:
                    session_inputs[node_name] = np.array(val).astype(target_dtype)
            elif ref_shape is not None:
                if node_name == "attention_mask":
                    arr = np.ones(ref_shape, dtype=target_dtype)
                else:
                    arr = np.zeros(ref_shape, dtype=target_dtype)
                session_inputs[node_name] = arr
        return session_inputs

    def _load_onnx_tokenizer_and_session(self) -> tuple[Any, Any]:
        """Load or retrieve cached tokenizer and ONNX session for the active model."""
        onnx_file = self._resolve_onnx_file()
        if not onnx_file or not os.path.exists(onnx_file):
            raise ModelValidationError("Model ONNX file not found.")

        model_path = self.model_path
        tokenizer_path = (
            model_path
            if (model_path is not None and os.path.isdir(model_path))
            else os.path.dirname(model_path or onnx_file)
        )

        # Ensure offline boundaries using block_external_network
        from app.core.shared_registry import (
            SharedModelRegistry,
            block_external_network,
        )

        registry = SharedModelRegistry.get_instance()

        # Load/get ONNX session from registry first so fail-closed AI consent
        # blocks before importing transformers or loading/caching tokenizer files.
        session = registry.get_onnx_session(onnx_file)
        if session is None:
            raise PermissionError("AI consent is required before loading ONNX models.")

        # Cache tokenizer in the shared registry to avoid heavy disk loads per text
        tokenizer_key = f"tokenizer_{tokenizer_path}"
        tokenizer: Any = registry._models.get(tokenizer_key)

        if tokenizer is None:
            with block_external_network(reason="tokenizer initialization"):
                from transformers import AutoTokenizer

                tokenizer = cast(
                    Any,
                    AutoTokenizer.from_pretrained(
                        tokenizer_path, local_files_only=True
                    ),
                )
            registry._models[tokenizer_key] = tokenizer

        return tokenizer, session

    @staticmethod
    def _mean_pool_embeddings(
        token_embeddings: np.ndarray,
        inputs: dict[str, Any],
        session_inputs: dict[str, Any],
    ) -> np.ndarray:
        """Apply attention-masked mean pooling over axis=1 on token embeddings."""
        if "attention_mask" in inputs:
            attention_mask = inputs["attention_mask"]
        elif "attention_mask" in session_inputs:
            attention_mask = session_inputs["attention_mask"]
        else:
            attention_mask = np.ones(token_embeddings.shape[:2], dtype=np.int64)

        input_mask_expanded = np.expand_dims(attention_mask, axis=-1)
        sum_embeddings = np.sum(token_embeddings * input_mask_expanded, axis=1)
        sum_mask = np.sum(input_mask_expanded, axis=1)
        sum_mask = np.clip(sum_mask, a_min=1, a_max=None)
        return sum_embeddings / sum_mask

    def generate_embedding(self, text: str | None) -> list[float]:
        """Generate vector embedding of active model dimensions."""
        from app.core.text_utils import sanitize_text

        text = sanitize_text(text or "")
        if not text or not text.strip():
            return self._generate_fallback_embedding(text)

        # If model_path is provided, we must check local ONNX model
        if self.model_path is not None:
            if not getattr(self, "is_model_valid", True):
                if getattr(self, "is_degraded", False) and not getattr(
                    self, "force_validation", False
                ):
                    return self._generate_fallback_embedding(text)
                msg, _ = self._record_degraded_fallback()
                if getattr(self, "force_validation", False):
                    raise ModelValidationError(msg)
                return self._generate_fallback_embedding(text)

            try:
                tokenizer, session = self._load_onnx_tokenizer_and_session()

                # Tokenize input text
                inputs = tokenizer(
                    text, padding=True, truncation=True, return_tensors="np"
                )
                session_inputs = self._build_session_inputs(session, inputs)

                # Run model session inference
                outputs = session.run(None, session_inputs)
                token_embeddings = outputs[0]

                # Standard Mean Pooling & L2 Normalization
                embedding = self._mean_pool_embeddings(
                    token_embeddings, inputs, session_inputs
                )
                return _l2_normalize_vector(embedding[0])

            except Exception as e:
                self._record_degraded_fallback(error=e)
                if isinstance(e, ModelValidationError) and getattr(
                    self, "force_validation", False
                ):
                    raise e
                msg = f"Local ONNX embedding generation failed: {e}"
                logging.error(msg)
                if getattr(self, "force_validation", False):
                    raise ModelValidationError(msg) from e
                return self._generate_fallback_embedding(text)

        # If model_path is None, we run standard deterministic dummy generator (mock/test mode)
        return self._generate_fallback_embedding(text)

    @staticmethod
    def _is_static_batch_error(error: Exception) -> bool:
        """Return True when an ONNX error indicates batch_size > 1 shape incompatibility."""
        msg = str(error).lower()
        return any(
            token in msg
            for token in (
                "invalid dimensions",
                "batch output size mismatch",
                "expected 1",
                "broadcast",
                "shape",
            )
        )

    def generate_embeddings_batch(
        self, texts: Sequence[str | None], batch_size: int = 32
    ) -> list[list[float]]:
        """Generate L2-normalized vector embeddings for a sequence of texts in batches."""
        if not texts:
            return []

        from app.core.text_utils import sanitize_text

        results: list[list[float]] = [[] for _ in range(len(texts))]
        non_empty_indices: list[int] = []
        non_empty_texts: list[str] = []

        for idx, raw_text in enumerate(texts):
            cleaned = sanitize_text(raw_text or "")
            if not cleaned or not cleaned.strip():
                results[idx] = self._generate_fallback_embedding(cleaned)
            else:
                non_empty_indices.append(idx)
                non_empty_texts.append(cleaned)

        if not non_empty_texts:
            return results

        if len(non_empty_texts) == 1:
            results[non_empty_indices[0]] = self.generate_embedding(non_empty_texts[0])
            return results

        if self.model_path is None:
            for idx, cleaned in zip(non_empty_indices, non_empty_texts, strict=True):
                results[idx] = self._generate_fallback_embedding(cleaned)
            return results

        if not getattr(self, "is_model_valid", True):
            if getattr(self, "is_degraded", False) and not getattr(
                self, "force_validation", False
            ):
                for idx, cleaned in zip(
                    non_empty_indices, non_empty_texts, strict=True
                ):
                    results[idx] = self._generate_fallback_embedding(cleaned)
                return results
            msg, _ = self._record_degraded_fallback()
            if getattr(self, "force_validation", False):
                raise ModelValidationError(msg)
            for idx, cleaned in zip(non_empty_indices, non_empty_texts, strict=True):
                results[idx] = self._generate_fallback_embedding(cleaned)
            return results

        chunk_size = max(1, int(batch_size))
        try:
            tokenizer, session = self._load_onnx_tokenizer_and_session()

            for start in range(0, len(non_empty_texts), chunk_size):
                chunk_texts = non_empty_texts[start : start + chunk_size]
                chunk_indices = non_empty_indices[start : start + chunk_size]

                inputs = tokenizer(
                    chunk_texts, padding=True, truncation=True, return_tensors="np"
                )
                session_inputs = self._build_session_inputs(session, inputs)

                try:
                    outputs = session.run(None, session_inputs)
                    token_embeddings = outputs[0]
                    if len(chunk_texts) > 1 and token_embeddings.shape[0] != len(
                        chunk_texts
                    ):
                        raise RuntimeError(
                            f"ONNX batch output size mismatch: expected {len(chunk_texts)}, "
                            f"got {token_embeddings.shape[0]}"
                        )
                except Exception as batch_err:
                    if len(chunk_texts) > 1 and self._is_static_batch_error(batch_err):
                        logging.warning(
                            "ONNX batched inference (batch_size=%d) failed (%s); "
                            "falling back to single-string generate_embedding().",
                            len(chunk_texts),
                            type(batch_err).__name__,
                        )
                        for rem_idx, rem_text in zip(
                            non_empty_indices[start:],
                            non_empty_texts[start:],
                            strict=True,
                        ):
                            results[rem_idx] = self.generate_embedding(rem_text)
                        return results
                    raise

                embeddings = self._mean_pool_embeddings(
                    token_embeddings, inputs, session_inputs
                )
                for row_i, out_idx in enumerate(chunk_indices):
                    results[out_idx] = _l2_normalize_vector(embeddings[row_i])

            return results

        except Exception as e:
            self._record_degraded_fallback(error=e)
            if isinstance(e, ModelValidationError) and getattr(
                self, "force_validation", False
            ):
                raise e
            msg = f"Local ONNX batch embedding generation failed: {e}"
            logging.error(msg)
            if getattr(self, "force_validation", False):
                raise ModelValidationError(msg) from e
            for idx, cleaned in zip(non_empty_indices, non_empty_texts, strict=True):
                if not results[idx]:
                    results[idx] = self._generate_fallback_embedding(cleaned)
            return results

    def get_vectors_batch(
        self, base_dir: str, filepaths: list[str], regenerate: bool = True
    ) -> dict[str, list[float]]:
        """Retrieve decoupled vectors for a list of document filepaths in batched format.

        Handles missing vectors or invalid dimensions by reconstructing them on-the-fly,
        prioritizing O(M) lookups in the local thread-locked decrypted document cache.
        """
        if not base_dir or not filepaths:
            return {}

        filepaths_norm = [fp.replace("\\", "/") for fp in filepaths]

        get_excluded = getattr(self.db, "get_excluded_exemplar_filepaths", None)
        excluded = get_excluded(base_dir) if callable(get_excluded) else set()
        if isinstance(excluded, (set, frozenset)) and excluded:
            from app.core.db import _is_exemplar_path_excluded

            norm_base = base_dir.replace("\\", "/").rstrip("/")
            filepaths_norm = [
                fp
                for fp in filepaths_norm
                if not _is_exemplar_path_excluded(fp, norm_base, excluded)
            ]
            if not filepaths_norm:
                return {}

        # 1. Chunk the query to the DB's batch vector retrieval in groups of 50
        retrieved_vectors = {}
        chunk_size = 50
        for i in range(0, len(filepaths_norm), chunk_size):
            chunk = filepaths_norm[i : i + chunk_size]
            try:
                batch_result = self.db.get_document_vectors_batch(
                    base_dir, chunk, active_model_signature=self.signature
                )
            except TypeError:
                batch_result = self.db.get_document_vectors_batch(base_dir, chunk)
            retrieved_vectors.update(batch_result)

        # 2. Identify missing or invalid vectors (deduplicated, preserving order)
        missing_or_invalid: list[str] = []
        seen_missing: set[str] = set()
        for fp in filepaths_norm:
            vec = retrieved_vectors.get(fp)
            if not self.validate_vector_dimension(vec) and fp not in seen_missing:
                seen_missing.add(fp)
                missing_or_invalid.append(fp)

        if not missing_or_invalid:
            return retrieved_vectors

        if not regenerate or getattr(self, "is_degraded", False):
            for fp in missing_or_invalid:
                retrieved_vectors.pop(fp, None)
            return retrieved_vectors

        # 3. Targeted O(M) lookup in the local thread-locked decrypted cache without hydrating it
        resolved_texts: dict[str, str | None] = {}
        still_missing: list[str] = []
        with self.db._cache_lock:
            cached_docs = (
                self.db._cached_documents
                if self.db._cached_base_dir == base_dir
                else None
            )
            if cached_docs is not None:
                cache_get = getattr(cached_docs, "get", None)
                if callable(cache_get) and not isinstance(cached_docs, list):
                    for fp in missing_or_invalid:
                        row = cache_get(fp)
                        if row is not None:
                            resolved_texts[fp] = row[1]
                        else:
                            still_missing.append(fp)
                else:
                    missing_set = set(missing_or_invalid)
                    found_in_list: dict[str, str | None] = {}
                    for row in cached_docs:
                        row_fp = row[0].replace("\\", "/")
                        if row_fp in missing_set:
                            found_in_list[row_fp] = row[1]
                    for fp in missing_or_invalid:
                        if fp in found_in_list:
                            resolved_texts[fp] = found_in_list[fp]
                        else:
                            still_missing.append(fp)
            else:
                still_missing = list(missing_or_invalid)

        # 4. For any files still missing from cache, load them from disk in chunks of 50
        if still_missing:
            for i in range(0, len(still_missing), chunk_size):
                chunk = still_missing[i : i + chunk_size]
                try:
                    disk_docs = self.db.get_documents_by_filepaths(
                        base_dir, chunk, exclude_sensitive=True
                    )
                except TypeError:
                    disk_docs = self.db.get_documents_by_filepaths(base_dir, chunk)
                for dfp, text in disk_docs:
                    resolved_texts[dfp.replace("\\", "/")] = text

        # 5. Generate vector embeddings locally in batches (batch_size=32)
        # 6. Securely upsert newly generated embeddings back to the database in chunks of 50
        new_vectors_to_upsert: list[tuple[str, list[float]]] = []
        if resolved_texts:
            fps_to_embed = list(resolved_texts.keys())
            texts_to_embed = [resolved_texts[fp] for fp in fps_to_embed]
            try:
                generated_vectors = self.generate_embeddings_batch(
                    texts_to_embed, batch_size=32
                )
            except Exception as e:
                logging.error(
                    "Failed to generate embeddings batch (%s)",
                    type(e).__name__,
                    exc_info=True,
                )
                generated_vectors = []

            if not getattr(self, "is_degraded", False) and len(
                generated_vectors
            ) == len(fps_to_embed):
                for fp, vec in zip(fps_to_embed, generated_vectors, strict=True):
                    if vec and self.validate_vector_dimension(vec):
                        retrieved_vectors[fp] = vec
                        new_vectors_to_upsert.append((fp, vec))

        # Remove any invalid-dimension entries that could not be regenerated
        for fp in missing_or_invalid:
            if not self.validate_vector_dimension(retrieved_vectors.get(fp)):
                retrieved_vectors.pop(fp, None)

        if new_vectors_to_upsert:
            for i in range(0, len(new_vectors_to_upsert), chunk_size):
                chunk_upsert = new_vectors_to_upsert[i : i + chunk_size]
                self.db.upsert_document_vectors(
                    base_dir, chunk_upsert, model_signature=self.signature
                )

        return retrieved_vectors

    def validate_vector_dimension(self, vector: list[float] | None) -> bool:
        """Validate vector dimension matches active model dimension."""
        if not vector:
            return False
        if len(vector) != self.dimensions:
            return False
        return True
