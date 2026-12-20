"""Shared model registry.

``SharedModelRegistry`` loads each model's weights once per process and hands
the same instance to every caller (ONNX, OCR, GGUF, Jev and Florence models),
with integrity checks and offline enforcement on load.
"""

import importlib.util
import logging
import os
import shutil
import sys
import threading
from typing import Any

from app.core.consent import is_ai_consent_granted
from app.core.network_guard import block_external_network
from app.core.network_guard import install as apply_global_socket_sandbox
from app.core.path_utils import scrub_user_home_paths

_PACKAGE_SPEC_LOCK = threading.Lock()
_PACKAGE_SPEC_CACHE: dict[tuple[str, tuple[str, ...], int], bool] = {}

ML_EXTRA_INSTALL_COMMAND: str = "uv tool install 'smart-autosorter[ml]'"
_ML_EXTRA_INSTALL_ALTERNATIVES: str = (
    "uv tool install 'smart-autosorter[ml]' (or pipx install 'smart-autosorter[ml]')"
)


def get_ml_extra_install_hint(*, include_alternatives: bool = False) -> str:
    """Return a concise, PyPI-compatible command hint for installing the optional ML extra."""
    if include_alternatives:
        return _ML_EXTRA_INSTALL_ALTERNATIVES
    return ML_EXTRA_INSTALL_COMMAND


def _is_package_spec_available(module_name: str) -> bool:
    """Check whether a module spec is discoverable without importing the module."""
    cache_key = (module_name, tuple(sys.path), id(importlib.util.find_spec))
    with _PACKAGE_SPEC_LOCK:
        cached = _PACKAGE_SPEC_CACHE.get(cache_key)
    if cached is not None:
        return cached

    try:
        available = importlib.util.find_spec(module_name) is not None
    except (ImportError, ValueError, AttributeError):
        available = False

    with _PACKAGE_SPEC_LOCK:
        _PACKAGE_SPEC_CACHE[cache_key] = available
    return available


def _read_str_setting(settings: Any, attr_name: str) -> str:
    """Safely read a non-empty string setting value from an AppSettings or mock object."""
    if settings is None:
        return ""
    val = getattr(settings, attr_name, None)
    if isinstance(val, str):
        return val.strip()
    return ""


def _resolve_executable_path(executable: str) -> str | None:
    """Resolve an executable path or command name without spawning subprocesses."""
    expanded = os.path.expanduser(executable.strip())
    if not expanded:
        return None
    if os.path.sep in expanded or (os.path.altsep and os.path.altsep in expanded):
        return (
            expanded
            if os.path.isfile(expanded) and os.access(expanded, os.X_OK)
            else None
        )
    return shutil.which(expanded)


def resolve_easyocr_model_dir(settings: Any = None) -> str | None:
    """Resolve the offline EasyOCR weight directory without triggering downloads."""
    configured_dir = _read_str_setting(settings, "EASYOCR_MODEL_DIR")
    if configured_dir:
        return os.path.abspath(os.path.expanduser(configured_dir))

    try:
        from app.core.offline_loader import OfflineModelLoader

        return OfflineModelLoader.resolve_model_path("easyocr")
    except (ImportError, OSError, RuntimeError, ValueError) as e:
        from app.core.path_utils import get_base_path, is_packaged

        # A packaged build only loads weights that passed verification (#722).
        if is_packaged():
            logging.error(
                f"OCR is unavailable: no verified EasyOCR model: {e}",
                exc_info=True,
            )
            return None
        logging.debug(
            "No verified EasyOCR model; searching fallback paths", exc_info=True
        )
        try:
            base_path = get_base_path(__file__)
        except (OSError, ValueError, RuntimeError):
            logging.debug(
                "Could not resolve base path; using package parent", exc_info=True
            )
            base_path = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        # The working directory is deliberately not searched: it is often
        # a folder of untrusted files that this app is sorting.
        local_easyocr_path = os.path.join(base_path, "offline_bundle", "easyocr")
        easyocr_path = os.environ.get("EASYOCR_MODULE_PATH")
        if os.path.exists(local_easyocr_path):
            return local_easyocr_path
        if easyocr_path:
            return os.path.join(easyocr_path, "model")
        return os.path.expanduser("~/.EasyOCR/model")


def _find_easyocr_weight_files(model_dir: str | None) -> list[str]:
    """Return sorted ``.pth`` weight filenames present in ``model_dir``."""
    if not model_dir or not os.path.isdir(model_dir):
        return []
    try:
        return sorted(
            entry
            for entry in os.listdir(model_dir)
            if entry.lower().endswith(".pth")
            and os.path.isfile(os.path.join(model_dir, entry))
            and os.path.getsize(os.path.join(model_dir, entry)) > 0
        )
    except OSError:
        return []


def inspect_easyocr_runtime_state(settings: Any = None) -> dict[str, Any]:
    """Inspect offline EasyOCR package and local weight readiness without network calls."""
    raw_langs = getattr(settings, "OCR_LANGUAGES", "en") if settings else "en"
    if not isinstance(raw_langs, str):
        raw_langs = "en"
    langs = [lang.strip() for lang in raw_langs.split(",") if lang.strip()] or ["en"]

    configured_dir = _read_str_setting(settings, "EASYOCR_MODEL_DIR")
    env_easyocr = (os.environ.get("EASYOCR_MODULE_PATH") or "").strip()
    if configured_dir:
        source = "settings"
    elif env_easyocr:
        source = "custom_env"
    else:
        source = "default"

    package_available = _is_package_spec_available("easyocr")
    model_dir = resolve_easyocr_model_dir(settings=settings)
    display_dir = scrub_user_home_paths(model_dir) if model_dir else "~/.EasyOCR/model"
    weight_files = _find_easyocr_weight_files(model_dir)
    weights_present = bool(weight_files)

    if package_available and weights_present:
        status = "READY"
        ready = True
        detail = f"Ready ({len(weight_files)} weight file(s) in {display_dir})."
    elif not package_available and not weights_present:
        status = "MISSING_ML_EXTRA"
        ready = False
        detail = (
            f"EasyOCR package not installed and no weights found in {display_dir}. "
            f"Run: {get_ml_extra_install_hint()} and provision "
            f"EasyOCR .pth weights into {display_dir} (or configure EasyOCR directory / EASYOCR_MODULE_PATH)."
        )
    elif not package_available:
        status = "MISSING_ML_EXTRA"
        ready = False
        detail = (
            f"EasyOCR weights found in {display_dir}, but the 'easyocr' package is not installed. "
            f"Run: {get_ml_extra_install_hint()} to enable OCR."
        )
    else:
        status = "WEIGHTS_MISSING"
        ready = False
        detail = (
            f"EasyOCR weights not found in {display_dir}. "
            "EasyOCR runs strictly offline (download_enabled=False); place pre-downloaded "
            f".pth weights in {display_dir} or configure EasyOCR directory / EASYOCR_MODULE_PATH."
        )

    return {
        "ready": ready,
        "status": status,
        "package_available": package_available,
        "weights_present": weights_present,
        "weight_files": weight_files,
        "model_dir": model_dir or "",
        "configured_dir": configured_dir,
        "source": source,
        "display_dir": display_dir,
        "languages": langs,
        "detail": detail,
    }


def inspect_whisper_runtime_state(settings: Any = None) -> dict[str, Any]:
    """Inspect offline Whisper CLI and FFmpeg binary readiness without spawning subprocesses."""
    whisper_cmd: Any = ""
    configured_whisper_cmd = ""
    if settings is not None:
        raw_whisper = getattr(settings, "WHISPER_CMD", None)
        if isinstance(raw_whisper, list):
            whisper_cmd = raw_whisper
            configured_whisper_cmd = str(raw_whisper[0]).strip() if raw_whisper else ""
        elif isinstance(raw_whisper, str) and raw_whisper.strip():
            whisper_cmd = raw_whisper.strip()
            configured_whisper_cmd = whisper_cmd

    if isinstance(whisper_cmd, list):
        whisper_exe = str(whisper_cmd[0]) if whisper_cmd else "whisper"
    else:
        whisper_exe = str(whisper_cmd or "whisper")

    configured_ffmpeg_path = _read_str_setting(settings, "FFMPEG_PATH")
    ffmpeg_exe = configured_ffmpeg_path or "ffmpeg"

    whisper_path = _resolve_executable_path(whisper_exe)
    ffmpeg_path = _resolve_executable_path(ffmpeg_exe)
    whisper_available = whisper_path is not None
    ffmpeg_available = ffmpeg_path is not None
    package_available = _is_package_spec_available("whisper")

    if whisper_available and ffmpeg_available:
        status = "READY"
        ready = True
        detail = "Ready (whisper CLI and ffmpeg available)."
    elif not whisper_available and not ffmpeg_available:
        status = "MISSING_WHISPER_AND_FFMPEG"
        ready = False
        detail = (
            f"Whisper CLI ('{whisper_exe}') and FFmpeg ('{ffmpeg_exe}') not found. "
            f"Run: {get_ml_extra_install_hint()} to install openai-whisper and install FFmpeg "
            "via your OS package manager (e.g. apt/brew/winget install ffmpeg), or configure custom paths."
        )
    elif not whisper_available:
        status = "MISSING_WHISPER"
        ready = False
        detail = (
            f"Whisper CLI ('{whisper_exe}') not found. "
            f"Run: {get_ml_extra_install_hint()} (installs openai-whisper) and ensure 'whisper' is on PATH or configured."
        )
    else:
        status = "MISSING_FFMPEG"
        ready = False
        detail = (
            f"FFmpeg binary ('{ffmpeg_exe}') not found (required for audio transcoding). "
            "Install FFmpeg via your OS package manager (e.g. apt/brew/winget install ffmpeg) or configure FFMPEG_PATH."
        )

    return {
        "ready": ready,
        "status": status,
        "whisper_available": whisper_available,
        "whisper_package_available": package_available,
        "whisper_path": scrub_user_home_paths(whisper_path) if whisper_path else None,
        "configured_whisper_cmd": configured_whisper_cmd,
        "ffmpeg_available": ffmpeg_available,
        "ffmpeg_path": scrub_user_home_paths(ffmpeg_path) if ffmpeg_path else None,
        "configured_ffmpeg_path": configured_ffmpeg_path,
        "detail": detail,
    }


_REGISTRY_OBSERVER_LOCK = threading.Lock()
_OBSERVED_MODEL_SETTINGS: tuple[str, ...] = (
    "EASYOCR_MODEL_DIR",
    "GENERATIVE_MODEL_PATH",
    "OCR_LANGUAGES",
    "OCR_GPU_ENABLED",
    "MODEL_THREADS",
)


def _on_model_registry_setting_changed(key: str, _value: Any) -> None:
    """Invalidate cached settings and stale models when observed model settings change."""
    instance = SharedModelRegistry._instance
    if instance is None:
        return
    instance.handle_setting_changed(key)


def _register_model_registry_settings_observers() -> None:
    """Idempotently register AppSettings observers for model-related configuration keys."""
    with _REGISTRY_OBSERVER_LOCK:
        try:
            from app.config import AppSettings

            for setting_key in _OBSERVED_MODEL_SETTINGS:
                AppSettings.add_observer(
                    setting_key, _on_model_registry_setting_changed
                )
        except Exception:
            logging.debug(
                "Could not register SharedModelRegistry AppSettings observers",
                exc_info=True,
            )


def _easyocr_cache_matches(
    current_info: Any,
    langs: list[str],
    use_gpu: bool,
    easyocr_dir: str,
) -> bool:
    """Return True when cached EasyOCR metadata matches the requested parameters."""
    if current_info == (langs, use_gpu, easyocr_dir):
        return True
    return (
        isinstance(current_info, tuple)
        and len(current_info) == 2
        and current_info == (langs, use_gpu)
    )


class SharedModelRegistry:
    """Centralized registry for caching heavy model references (e.g. generative model, EasyOCR reader)."""

    _instance = None

    @classmethod
    def get_instance(cls):
        """Retrieve the singleton instance of SharedModelRegistry."""
        if cls._instance is None:
            cls._instance = cls()
        return cls._instance

    def __init__(self):
        apply_global_socket_sandbox()
        self._lock = threading.RLock()
        self._per_model_locks = {}
        self._models = {}
        self._expected_hashes = {}
        self._model_health = {}
        self._file_hash_cache: dict[tuple[str, int, int, Any], str] = {}
        self._cached_settings = None
        self._generative_model_path: str | None = None
        self.apply_onnx_thread_limits()
        _register_model_registry_settings_observers()
        try:
            from app.core.hashes_registry import HASHES

            for model_id, file_hashes in HASHES.items():
                self.register_expected_hashes(model_id, file_hashes)
        except ImportError:
            pass

    def _get_model_lock(self, model_id: str) -> threading.Lock:
        """Get or create a per-model initialization lock."""
        with self._lock:
            if model_id not in self._per_model_locks:
                self._per_model_locks[model_id] = threading.Lock()
            return self._per_model_locks[model_id]

    def record_model_health(
        self,
        model_id: str,
        status: str,
        failure_reason: str | None = None,
        suggested_recovery_action: str | None = None,
    ) -> dict:
        """Record diagnostic health status for a model in the shared registry."""
        import time

        with self._lock:
            record = {
                "model_id": model_id,
                "status": status,
                "failure_reason": failure_reason,
                "suggested_recovery_action": suggested_recovery_action,
                "timestamp": time.time(),
            }
            self._model_health[model_id] = record
            return record

    def get_model_health(self, model_id: str) -> dict:
        """Retrieve diagnostic health status for a specific model."""
        import time

        with self._lock:
            if model_id in self._model_health:
                return dict(self._model_health[model_id])
            return {
                "model_id": model_id,
                "status": "UNINITIALIZED",
                "failure_reason": None,
                "suggested_recovery_action": None,
                "timestamp": time.time(),
            }

    def get_all_model_health(self) -> dict:
        """Retrieve diagnostic health status mapping for all registered models."""
        with self._lock:
            return {k: dict(v) for k, v in self._model_health.items()}

    def bind_settings(self, settings: Any) -> None:
        """Bind an active settings object for registry lookups."""
        with self._lock:
            self._cached_settings = settings

    def rebind_settings(self, new_settings: Any) -> None:
        """Rebind cached AppSettings in place and unload active models when AI consent is not granted."""
        self.bind_settings(new_settings)

        if not is_ai_consent_granted(new_settings):
            self.unload_all_models()

    def clear_cached_settings(self) -> None:
        """Clear any bound settings reference so lookups read fresh settings."""
        with self._lock:
            self._cached_settings = None

    def handle_setting_changed(self, key: str) -> None:
        """Clear cached settings and unload models affected by a changed setting key."""
        self.clear_cached_settings()
        if key in ("EASYOCR_MODEL_DIR", "OCR_LANGUAGES", "OCR_GPU_ENABLED"):
            self.unload_model("easyocr")
        elif key == "GENERATIVE_MODEL_PATH":
            self.unload_model("generative_naming")
        elif key == "MODEL_THREADS":
            self.unload_model("onnx")
            self.unload_model("easyocr")
            self.unload_model("generative_naming")

    def _resolve_settings(self, settings: Any = None) -> Any:
        """Return explicit or bound settings, or a fresh AppSettings without retaining it."""
        if settings is not None:
            return settings
        bound = getattr(self, "_cached_settings", None)
        if bound is not None:
            return bound
        from app.config import AppSettings

        return AppSettings()

    def get_thread_limit(self, settings: Any = None) -> int:
        """Get the current thread limit from configuration, falling back to 2."""
        try:
            active_settings = self._resolve_settings(settings)
            limit = getattr(active_settings, "MODEL_THREADS", 2)
            if not isinstance(limit, int) or limit < 1 or limit > 32:
                return 2
            return limit
        except Exception:
            logging.debug(
                "Could not read MODEL_THREADS; using 2 threads", exc_info=True
            )
            return 2

    def apply_onnx_thread_limits(self):
        """Apply thread limits dynamically to all initialized ONNX runtime sessions."""
        try:
            import onnxruntime as ort

            if not hasattr(ort.InferenceSession, "_original_init"):
                original_init = ort.InferenceSession.__init__
                setattr(ort.InferenceSession, "_original_init", original_init)

                registry_instance = self

                def wrapped_init(sess, model_path, sess_options=None, *args, **kwargs):
                    thread_limit = registry_instance.get_thread_limit()
                    if sess_options is None:
                        sess_options = ort.SessionOptions()
                    sess_options.intra_op_num_threads = thread_limit
                    sess_options.inter_op_num_threads = thread_limit
                    original_init(sess, model_path, sess_options, *args, **kwargs)

                setattr(ort.InferenceSession, "__init__", wrapped_init)
        except ImportError:
            pass

    def _is_consent_granted(self, settings: Any = None) -> bool:
        """Return True only when active or explicit settings grant AI consent."""
        return is_ai_consent_granted(self._resolve_settings(settings))

    def get_onnx_session(self, model_path: str, sess_options=None):
        """Lazily load and return an ONNX InferenceSession with configured thread limits."""
        if not self._is_consent_granted():
            return None
        model_id = f"onnx_{model_path}"
        if model_id in self._models and self._models[model_id] is not None:
            return self._models[model_id]

        model_lock = self._get_model_lock(model_id)
        with model_lock:
            if model_id in self._models and self._models[model_id] is not None:
                return self._models[model_id]

            import onnxruntime as ort

            if sess_options is None:
                sess_options = ort.SessionOptions()

            thread_limit = self.get_thread_limit()
            sess_options.intra_op_num_threads = thread_limit
            sess_options.inter_op_num_threads = thread_limit

            session = ort.InferenceSession(model_path, sess_options)
            with self._lock:
                self._models[model_id] = session
            return session

    def _get_cached_file_hash(self, file_path: str) -> str:
        """Compute or return a cached SHA-256 digest keyed by path, size, mtime, and hash callable.

        Hashing always runs outside ``self._lock`` so concurrent callers are not blocked.
        """
        from app.core.resilient_file_ops import resilient_file_hash

        abs_path = os.path.abspath(file_path)
        try:
            stat_result = os.stat(abs_path)
        except OSError:
            return resilient_file_hash(file_path)

        hash_callable_key: Any = resilient_file_hash
        try:
            hash(hash_callable_key)
        except TypeError:
            hash_callable_key = id(resilient_file_hash)

        cache_key = (
            abs_path,
            stat_result.st_size,
            stat_result.st_mtime_ns,
            hash_callable_key,
        )
        with self._lock:
            cached = self._file_hash_cache.get(cache_key)
        if cached is not None:
            return cached

        digest = resilient_file_hash(file_path)
        with self._lock:
            if len(self._file_hash_cache) >= 512:
                self._file_hash_cache.clear()
            self._file_hash_cache[cache_key] = digest
        return digest

    def _probe_onnx_output_dimensions(
        self,
        onnx_file: str,
        *,
        strict_positive_int: bool = True,
        default_dimensions: int = 384,
    ) -> int:
        """Load an ONNX session, verify >=2D output shape, and return output dimensions.

        Unloads the cached ONNX session whenever session loading or output validation fails.
        """
        try:
            sess = self.get_onnx_session(onnx_file)
            if sess is None:
                raise PermissionError(
                    "AI consent is required before loading ONNX models."
                )
            out = sess.get_outputs()[0]
            if not out.shape or len(out.shape) < 2:
                raise ValueError(
                    "ONNX model output shape is incompatible (must be at least 2D)."
                )
            dimensions = out.shape[-1]
            if not isinstance(dimensions, int) or (
                strict_positive_int and dimensions <= 0
            ):
                if strict_positive_int:
                    raise ValueError(f"Invalid model dimensions: {dimensions}")
                return default_dimensions
            return dimensions
        except Exception:
            try:
                self.unload_model(f"onnx_{onnx_file}")
            except Exception:
                logging.debug("Could not unload ONNX model", exc_info=True)
            raise

    def register_expected_hashes(self, model_id: str, hashes: dict[str, str]):
        """Register expected SHA-256 hashes for files of a model."""
        with self._lock:
            self._expected_hashes[model_id] = hashes

    def get_expected_hashes(self, category: str | None = None) -> dict:
        """Retrieve expected hashes for a specific category or all registered categories."""
        with self._lock:
            if category is None:
                return {k: dict(v) for k, v in self._expected_hashes.items()}
            if category in self._expected_hashes:
                return dict(self._expected_hashes[category])
            return {}

    def get_expected_hashes_for_file(self, filename: str) -> list[str]:
        """Search across all registered categories to retrieve all expected SHA-256 hashes for a filename."""
        with self._lock:
            expected_hashes = []
            for cat_hashes in self._expected_hashes.values():
                if filename in cat_hashes:
                    h = cat_hashes[filename]
                    if h not in expected_hashes:
                        expected_hashes.append(h)
            return expected_hashes

    def get_expected_hash(
        self, filename: str, category: str | None = None
    ) -> str | None:
        """Retrieve the expected SHA-256 hash for a filename, optionally scoped to a category."""
        with self._lock:
            if category is not None:
                return self._expected_hashes.get(category, {}).get(filename)
            for cat_hashes in self._expected_hashes.values():
                if filename in cat_hashes:
                    return cat_hashes[filename]
            return None

    def has_expected_hash_for_file(self, filename: str) -> bool:
        """Check if any registered category contains an expected hash for the given filename."""
        return len(self.get_expected_hashes_for_file(filename)) > 0

    def verify_integrity(self, model_id: str, model_path: str) -> bool:
        """Verify model files against expected hashes if they are registered."""
        from app.core.exceptions import HashVerificationError

        with self._lock:
            expected = self._expected_hashes.get(model_id)

        if expected:
            from app.core.path_utils import is_packaged

            if not model_path or not os.path.exists(model_path):
                if not is_packaged():
                    logging.warning(
                        f"Model path {model_path} does not exist. Skipping integrity check in non-packaged mode."
                    )
                    return True
                reason = f"Model path {model_path} does not exist for integrity check."
                self.record_model_health(
                    model_id,
                    status="FAILED",
                    failure_reason=reason,
                    suggested_recovery_action="RE_DOWNLOAD_MODEL",
                )
                raise FileNotFoundError(reason)

            if os.path.isdir(model_path):
                for filename, expected_hash in expected.items():
                    file_path = os.path.join(model_path, filename)
                    if not os.path.exists(file_path):
                        # A missing registered file is a failure in every mode:
                        # returning early here used to skip the remaining files.
                        reason = f"Required model file {file_path} is missing."
                        self.record_model_health(
                            model_id,
                            status="FAILED",
                            failure_reason=reason,
                            suggested_recovery_action="RE_DOWNLOAD_MODEL",
                        )
                        raise FileNotFoundError(reason)

                    actual_hash = self._get_cached_file_hash(file_path)
                    if actual_hash != expected_hash:
                        reason = f"Integrity check failed for {filename}. Expected {expected_hash}, got {actual_hash}"
                        self.record_model_health(
                            model_id,
                            status="FAILED",
                            failure_reason=reason,
                            suggested_recovery_action="RE_DOWNLOAD_MODEL",
                        )
                        raise HashVerificationError(reason)
            else:
                # Single file
                basename = os.path.basename(model_path)
                expected_hash = expected.get(basename)
                if expected_hash is None:
                    if len(expected) == 1:
                        expected_hash = next(iter(expected.values()))
                    else:
                        reason = (
                            f"Integrity check failed for {basename}: file is not registered "
                            f"in expected hashes for '{model_id}'."
                        )
                        self.record_model_health(
                            model_id,
                            status="FAILED",
                            failure_reason=reason,
                            suggested_recovery_action="RE_DOWNLOAD_MODEL",
                        )
                        raise HashVerificationError(reason)
                actual_hash = self._get_cached_file_hash(model_path)
                if actual_hash != expected_hash:
                    reason = (
                        f"Integrity check failed for {basename}. "
                        f"Expected {expected_hash}, got {actual_hash}"
                    )
                    self.record_model_health(
                        model_id,
                        status="FAILED",
                        failure_reason=reason,
                        suggested_recovery_action="RE_DOWNLOAD_MODEL",
                    )
                    raise HashVerificationError(reason)

        self.record_model_health(model_id, status="HEALTHY")
        return True

    def get_ocr_reader(self, settings: Any = None):
        """Lazily load and return the EasyOCR Reader from registry."""
        model_id = "easyocr"

        active_settings = self._resolve_settings(settings)
        if not is_ai_consent_granted(active_settings):
            return None

        easyocr_dir = resolve_easyocr_model_dir(settings=active_settings)
        if easyocr_dir is None:
            return None

        # Safely retrieve OCR_LANGUAGES and OCR_GPU_ENABLED, handling mocks/missing attributes
        raw_langs = getattr(active_settings, "OCR_LANGUAGES", "en")
        if not isinstance(raw_langs, str):
            raw_langs = "en"

        langs = [lang.strip() for lang in raw_langs.split(",") if lang.strip()]
        if not langs:
            langs = ["en"]

        ocr_gpu_enabled = getattr(active_settings, "OCR_GPU_ENABLED", False)
        if not isinstance(ocr_gpu_enabled, bool):
            ocr_gpu_enabled = False

        if ocr_gpu_enabled:
            from app.core.env_helper import is_cuda_available, is_mps_available

            use_gpu = bool(is_cuda_available() or is_mps_available())
        else:
            use_gpu = False

        current_reader_info = self._models.get("easyocr_info")
        reader = self._models.get(model_id)
        if reader is not None and _easyocr_cache_matches(
            current_reader_info, langs, use_gpu, easyocr_dir
        ):
            return reader

        model_lock = self._get_model_lock(model_id)
        with model_lock:
            current_reader_info = self._models.get("easyocr_info")
            reader = self._models.get(model_id)
            if reader is not None and _easyocr_cache_matches(
                current_reader_info, langs, use_gpu, easyocr_dir
            ):
                return reader

            if reader is not None:
                with self._lock:
                    old_reader = self._models.pop(model_id, None)
                    self._models.pop("easyocr_info", None)
                if old_reader is not None:
                    if hasattr(old_reader, "unload") and callable(
                        getattr(old_reader, "unload")
                    ):
                        try:
                            old_reader.unload()
                        except Exception:
                            logging.debug(
                                "Unloading previous EasyOCR reader failed",
                                exc_info=True,
                            )
                    self._free_memory()

            # Check integrity if expected hashes are registered
            if model_id in self._expected_hashes:
                self.verify_integrity(model_id, easyocr_dir)

            try:
                with block_external_network():
                    import easyocr
                    import torch

                    torch.set_num_threads(self.get_thread_limit(active_settings))
                    logging.info(
                        f"Initializing EasyOCR reader with languages {langs} and gpu={use_gpu}"
                    )
                    reader = easyocr.Reader(
                        langs,
                        gpu=use_gpu,
                        model_storage_directory=easyocr_dir,
                        download_enabled=False,
                    )
                    info = (langs, use_gpu, easyocr_dir)
            except ImportError as imp_err:
                if not getattr(self, "_easyocr_missing_logged", False):
                    logging.info(
                        f"Optional EasyOCR package not installed ({imp_err}); OCR reader unavailable."
                    )
                    self._easyocr_missing_logged = True
                reader = None
                info = (None, None, None)
            except Exception as e:
                logging.error(
                    f"Failed to load EasyOCR reader with languages {langs} and gpu={use_gpu}: {e}. Falling back to 'en' and cpu.",
                    exc_info=True,
                )
                try:
                    with block_external_network():
                        import easyocr
                        import torch

                        torch.set_num_threads(self.get_thread_limit(active_settings))
                        reader = easyocr.Reader(
                            ["en"],
                            gpu=False,
                            model_storage_directory=easyocr_dir,
                            download_enabled=False,
                        )
                        info = (["en"], False, easyocr_dir)
                except Exception as ex:
                    logging.critical(
                        f"Critical: Fallback EasyOCR initialization failed: {ex}",
                        exc_info=True,
                    )
                    reader = None
                    info = (None, None, None)

            with self._lock:
                self._models[model_id] = reader
                self._models["easyocr_info"] = info

            return reader

    def _verify_pytorch_generative_integrity(self, model_path: str) -> bool:
        """Verify a HuggingFace/PyTorch generative directory against non-GGUF hashes."""
        from app.core.exceptions import HashVerificationError

        model_id = "generative_naming"
        with self._lock:
            pytorch_expected = self._expected_hashes.get("generative_naming_pytorch")
            if pytorch_expected is None:
                raw_expected = self._expected_hashes.get(model_id) or {}
                pytorch_expected = {
                    fname: fhash
                    for fname, fhash in raw_expected.items()
                    if not fname.lower().endswith(".gguf")
                }

        for filename, expected_hash in pytorch_expected.items():
            file_path = os.path.join(model_path, filename)
            if not os.path.exists(file_path):
                reason = f"Required model file {file_path} is missing."
                self.record_model_health(
                    model_id,
                    status="FAILED",
                    failure_reason=reason,
                    suggested_recovery_action="RE_DOWNLOAD_MODEL",
                )
                raise FileNotFoundError(reason)

            actual_hash = self._get_cached_file_hash(file_path)
            if actual_hash != expected_hash:
                reason = (
                    f"Integrity check failed for {filename}. "
                    f"Expected {expected_hash}, got {actual_hash}"
                )
                self.record_model_health(
                    model_id,
                    status="FAILED",
                    failure_reason=reason,
                    suggested_recovery_action="RE_DOWNLOAD_MODEL",
                )
                raise HashVerificationError(reason)

        self.record_model_health(model_id, status="HEALTHY")
        return True

    def get_generative_model(self, model_path: str):
        """Lazily load and return the generative naming model from registry."""
        if not self._is_consent_granted():
            return None, None, None
        if model_path and str(model_path).lower().endswith(".gguf"):
            raise ValueError(
                "SharedModelRegistry.get_generative_model() only supports "
                f"HuggingFace/PyTorch model directories, not GGUF files ('{model_path}'). "
                "Load GGUF weights via llama_cpp in GenerativeNamingStrategy."
            )
        model_id = "generative_naming"
        normalized_path = (
            os.path.abspath(os.path.expanduser(model_path)) if model_path else ""
        )
        cached = self._models.get(model_id)
        cached_path = getattr(self, "_generative_model_path", None)
        if cached is not None and (
            cached_path is None or cached_path == normalized_path
        ):
            return cached

        model_lock = self._get_model_lock(model_id)
        with model_lock:
            cached = self._models.get(model_id)
            cached_path = getattr(self, "_generative_model_path", None)
            if cached is not None and (
                cached_path is None or cached_path == normalized_path
            ):
                return cached

            if (
                cached is not None
                and cached_path is not None
                and cached_path != normalized_path
            ):
                with self._lock:
                    old_obj = self._models.pop(model_id, None)
                    self._generative_model_path = None
                if old_obj is not None:
                    if hasattr(old_obj, "unload") and callable(
                        getattr(old_obj, "unload")
                    ):
                        try:
                            old_obj.unload()
                        except Exception:
                            logging.debug(
                                f"Unloading model '{model_id}' failed", exc_info=True
                            )
                    self._free_memory()

            if not model_path or not os.path.exists(model_path):
                logging.warning("Offline model bundle path not found.")
                return None, None, None

            if os.path.isfile(model_path):
                raise ValueError(
                    "SharedModelRegistry.get_generative_model() requires a "
                    f"HuggingFace/PyTorch model directory, not a file ('{model_path}')."
                )

            # Models loaded by the shared registry successfully pass SHA-256 integrity checks before execution [cite:cf_009]
            self._verify_pytorch_generative_integrity(model_path)

            try:
                # Use block_external_network to ensure offline execution boundaries
                with block_external_network():
                    import torch
                    from transformers import (
                        AutoModelForCausalLM,
                        AutoModelForSeq2SeqLM,
                        AutoTokenizer,
                        pipeline,
                    )

                    torch.set_num_threads(self.get_thread_limit())

                    tokenizer = AutoTokenizer.from_pretrained(
                        model_path, local_files_only=True
                    )
                    try:
                        model = AutoModelForSeq2SeqLM.from_pretrained(
                            model_path, local_files_only=True
                        )
                        task = "text2text-generation"
                    except Exception:
                        logging.debug(
                            "Not a seq2seq model; loading as causal LM", exc_info=True
                        )
                        model = AutoModelForCausalLM.from_pretrained(
                            model_path, local_files_only=True
                        )
                        task = "text-generation"

                    quantize_dynamic: Any = getattr(
                        torch.quantization, "quantize_dynamic"
                    )
                    quantized_model = quantize_dynamic(
                        model, {torch.nn.Linear}, dtype=torch.qint8
                    )

                    hf_pipeline: Any = pipeline
                    generator = hf_pipeline(
                        task, model=quantized_model, tokenizer=tokenizer, device=-1
                    )

                    gen_tuple = (generator, task, tokenizer)
                    with self._lock:
                        self._models[model_id] = gen_tuple
                        self._generative_model_path = normalized_path
            except Exception as e:
                logging.error(f"Failed to load generative model in registry: {e}")
                raise e

            return self._models.get(model_id, (None, None, None))

    def get_jev_classifier(self):
        """Lazily load and return the cached singleton JevClassifierEngine instance."""
        if not self._is_consent_granted():
            return None
        model_id = "jev_classifier"
        if model_id in self._models and self._models[model_id] is not None:
            return self._models[model_id]

        model_lock = self._get_model_lock(model_id)
        with model_lock:
            if model_id in self._models and self._models[model_id] is not None:
                return self._models[model_id]

            from app.core.jev_classifier import JevClassifierEngine
            from app.core.sensitivity_evaluator import warmup_fast_snippet_parsers

            engine = JevClassifierEngine()
            warmup_fast_snippet_parsers(background=True)
            with self._lock:
                self._models[model_id] = engine
            return engine

    def get_sensitivity_evaluator(self):
        """Lazily initialize and return the cached singleton SensitivityEvaluator instance."""
        model_id = "sensitivity_evaluator"
        if model_id in self._models and self._models[model_id] is not None:
            return self._models[model_id]

        model_lock = self._get_model_lock(model_id)
        with model_lock:
            if model_id in self._models and self._models[model_id] is not None:
                return self._models[model_id]

            from app.core.sensitivity_evaluator import SensitivityEvaluator

            evaluator = SensitivityEvaluator()
            with self._lock:
                self._models[model_id] = evaluator
            return evaluator

    def get_florence_processor(self):
        """Lazily load and return the Florence-2 visual processor wrapper from registry."""
        if not self._is_consent_granted():
            return None
        model_id = "florence-2"
        if model_id in self._models and self._models[model_id] is not None:
            return self._models[model_id]

        model_lock = self._get_model_lock(model_id)
        with model_lock:
            if model_id in self._models and self._models[model_id] is not None:
                return self._models[model_id]

            from app.core.offline_loader import Florence2VisualProcessor

            processor = Florence2VisualProcessor(model_id=model_id)
            processor.load()
            with self._lock:
                self._models[model_id] = processor
            return processor

    def _free_memory(self):
        """Drop object references, run garbage collection, and clear hardware acceleration buffers."""
        import gc

        gc.collect()
        try:
            import torch

            if torch.cuda.is_available():
                torch.cuda.empty_cache()
                if hasattr(torch.cuda, "ipc_collect"):
                    torch.cuda.ipc_collect()
            if hasattr(torch.backends, "mps") and torch.backends.mps.is_available():
                if hasattr(torch.mps, "empty_cache"):
                    torch.mps.empty_cache()
        except Exception:
            logging.debug("Torch device cache cleanup failed", exc_info=True)

    def is_model_loaded(self, model_id: str) -> bool:
        """Check if a specific model or model type is currently loaded in memory."""
        with self._lock:
            if model_id in self._models and self._models[model_id] is not None:
                return True
            if model_id == "onnx":
                return any(
                    (k.startswith(("onnx_", "tokenizer_"))) and v is not None
                    for k, v in self._models.items()
                )
            if model_id == "easyocr":
                return "easyocr" in self._models and self._models["easyocr"] is not None
            return False

    def _unload_clustering_generative_strategy(self) -> bool:
        """Unload any cached generative strategy in clustering_registry without instantiating one."""
        try:
            from app.core.analyzer_strategies import clustering_registry

            strategy = clustering_registry._strategies.get("generative")
            if strategy is None:
                return False
            had_active_state = bool(
                getattr(strategy, "_gguf_active", False)
                or getattr(strategy, "_gguf_process", None) is not None
                or getattr(strategy, "_generator", None) is not None
            )
            strategy.unload()
            return had_active_state
        except (ImportError, OSError, RuntimeError, ValueError, AttributeError):
            logging.debug(
                "Unloading cached generative clustering strategy failed",
                exc_info=True,
            )
            return False

    def unload_model(self, model_id: str) -> bool:
        """Explicitly unload a specific machine learning model from active memory in a thread-safe manner.

        Drops object references, runs garbage collection, and clears hardware acceleration buffers.
        """
        with self._lock:
            keys_to_remove = []

            if model_id == "easyocr":
                keys_to_remove = ["easyocr", "easyocr_info"]
            elif model_id == "onnx":
                keys_to_remove = [
                    k
                    for k in set(self._models.keys())
                    | set(self._per_model_locks.keys())
                    if k.startswith(("onnx_", "tokenizer_"))
                ]
            else:
                keys_to_remove = [
                    k
                    for k in set(self._models.keys())
                    | set(self._per_model_locks.keys())
                    if k == model_id or k.startswith(f"{model_id}_")
                ]

            lock_keys = [k for k in keys_to_remove if k != "easyocr_info"]

        unloaded = False
        for lock_key in lock_keys:
            lock = self._get_model_lock(lock_key)
            with lock:
                with self._lock:
                    obj = self._models.pop(lock_key, None)
                    if lock_key == "easyocr":
                        self._models.pop("easyocr_info", None)
                    elif lock_key == "generative_naming":
                        self._generative_model_path = None
                    self._per_model_locks.pop(lock_key, None)

                if obj is not None:
                    unloaded = True
                    if hasattr(obj, "unload") and callable(getattr(obj, "unload")):
                        try:
                            obj.unload()
                        except Exception:
                            logging.debug(
                                f"Unloading model '{lock_key}' failed", exc_info=True
                            )

        if model_id == "generative_naming":
            with self._lock:
                self._generative_model_path = None
            if self._unload_clustering_generative_strategy():
                unloaded = True

        if unloaded:
            self._free_memory()

        return unloaded

    def unload_all_models(self) -> None:
        """Explicitly unload all machine learning models from active memory in a thread-safe manner."""
        with self._lock:
            lock_keys = [
                k
                for k in set(self._models.keys()) | set(self._per_model_locks.keys())
                if k != "easyocr_info"
            ]

        for lock_key in lock_keys:
            lock = self._get_model_lock(lock_key)
            with lock:
                with self._lock:
                    obj = self._models.pop(lock_key, None)
                    self._per_model_locks.pop(lock_key, None)

                if obj is not None:
                    if hasattr(obj, "unload") and callable(getattr(obj, "unload")):
                        try:
                            obj.unload()
                        except Exception:
                            logging.debug(
                                f"Unloading model '{lock_key}' failed", exc_info=True
                            )

        with self._lock:
            self._models.clear()
            self._per_model_locks.clear()
            self._file_hash_cache.clear()
            self._generative_model_path = None

        try:
            from app.core.analyzer_strategies import clustering_registry

            clustering_registry.unload_all()
        except (ImportError, OSError, RuntimeError, ValueError, AttributeError):
            logging.debug(
                "Unloading clustering strategies during unload_all_models failed",
                exc_info=True,
            )

        self._free_memory()
