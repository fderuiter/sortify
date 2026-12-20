"""Model downloader module with sandbox bypass, proxy support, and real-time tracking."""

import contextlib
import json
import logging
import os
import shutil
import tempfile
import threading
import urllib.error
import urllib.parse
import urllib.request
from enum import StrEnum
from typing import Any

from app.core.exceptions import DownloaderError, ModelVerificationError
from app.core.lifecycle import LifecycleTelemetryMixin
from app.core.network_guard import (
    _DEFAULT_TRUSTED_HOSTS,
    _build_proxy_opener,
    _is_allowed_outbound_host,
    _resolve_trusted_hosts,
    _validate_outbound_https_url,
)
from app.core.progress import ProgressUpdate, emit_progress
from app.core.text_utils import redact_proxy_url

logger = logging.getLogger(__name__)

DEFAULT_MODEL_URL = (
    "https://huggingface.co/Xenova/all-MiniLM-L6-v2/resolve/main/onnx/model.onnx"
)

_REQUIRED_BUNDLE_FILES: tuple[str, ...] = (
    "model.onnx",
    "config.json",
    "tokenizer.json",
    "tokenizer_config.json",
    "special_tokens_map.json",
    "vocab.txt",
    "version.txt",
)


class DownloadError(DownloaderError):
    """Base class for download exceptions."""


ALLOWED_MODEL_HOSTS: frozenset[str] = _DEFAULT_TRUSTED_HOSTS


def _validate_url(url: str, trusted_hosts=None) -> None:
    """Validate that the model download URL uses HTTPS and points to an allowed model host."""
    return _validate_outbound_https_url(
        url,
        trusted_hosts=trusted_hosts,
        default_hosts=ALLOWED_MODEL_HOSTS,
        error_cls=DownloadError,
        endpoint_label="model download",
        trusted_label="model",
    )


class InvalidStateTransitionError(DownloadError, ValueError):
    """Raised when an invalid lifecycle state transition is attempted."""


class NetworkError(DownloadError):
    """Raised when a network/connection error occurs."""


class DiskSpaceError(DownloadError):
    """Raised when there is insufficient disk space."""


class DownloadCancelledError(DownloadError):
    """Raised when the download is cancelled by the user."""


class DownloadState(StrEnum):
    """Lifecycle states for model downloads."""

    IDLE = "IDLE"
    DOWNLOADING = "DOWNLOADING"
    CANCELLED = "CANCELLED"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"


_VALID_TRANSITIONS: dict[DownloadState, set[DownloadState]] = {
    DownloadState.IDLE: {DownloadState.DOWNLOADING, DownloadState.IDLE},
    DownloadState.DOWNLOADING: {
        DownloadState.COMPLETED,
        DownloadState.FAILED,
        DownloadState.CANCELLED,
    },
    DownloadState.COMPLETED: {DownloadState.DOWNLOADING, DownloadState.IDLE},
    DownloadState.FAILED: {DownloadState.DOWNLOADING, DownloadState.IDLE},
    DownloadState.CANCELLED: {
        DownloadState.DOWNLOADING,
        DownloadState.IDLE,
        DownloadState.CANCELLED,
    },
}


class ThreadSafeState:
    """A thread-safe state container.

    Provides synchronized dictionary-like access to internal state keys.
    """

    def __init__(self, **kwargs):
        self._lock = threading.Lock()
        self._state = kwargs

    def __getitem__(self, key):
        """Retrieve a value thread-safely."""
        with self._lock:
            return self._state[key]

    def __setitem__(self, key, value):
        """Store a value thread-safely."""
        with self._lock:
            self._state[key] = value

    def get(self, key, default=None):
        """Get a value safely with fallback."""
        with self._lock:
            return self._state.get(key, default)


class DownloadManager(LifecycleTelemetryMixin):
    """Centralized manager coordinating model downloads and progress sharing."""

    DownloadState = DownloadState
    InvalidStateTransitionError = InvalidStateTransitionError

    _instance = None
    _lock = threading.Lock()

    @classmethod
    def get_instance(cls):
        """Retrieve the singleton instance of DownloadManager."""
        with cls._lock:
            instance = cls._instance
        if instance is None:
            # Construct outside cls._lock so AppSettings() disk I/O and
            # observer callbacks never execute while holding the singleton lock.
            candidate = cls()
            discarded = None
            with cls._lock:
                if cls._instance is None:
                    cls._instance = candidate
                    instance = candidate
                else:
                    instance = cls._instance
                    discarded = candidate
            if discarded is not None:
                try:
                    from app.config import AppSettings

                    if discarded._settings is not None and hasattr(
                        discarded._settings, "remove_observer"
                    ):
                        discarded._settings.remove_observer(
                            "PROXY", discarded._on_proxy_changed
                        )
                    AppSettings.remove_observer("PROXY", discarded._on_proxy_changed)
                except Exception:
                    logger.debug(
                        "Could not detach unused candidate proxy observer",
                        exc_info=True,
                    )
        try:
            from app.config import AppSettings

            AppSettings.add_observer("PROXY", instance._on_proxy_changed)
        except Exception:
            logger.debug("Could not register proxy observer", exc_info=True)
        return instance

    @classmethod
    def reset_instance(cls):
        """Reset the singleton instance of DownloadManager."""
        with cls._lock:
            instance = cls._instance
            cls._instance = None
        if instance is not None:
            try:
                from app.config import AppSettings

                if instance._settings is not None and hasattr(
                    instance._settings, "remove_observer"
                ):
                    instance._settings.remove_observer(
                        "PROXY", instance._on_proxy_changed
                    )
                AppSettings.remove_observer("PROXY", instance._on_proxy_changed)
            except Exception:
                logger.debug("Could not remove proxy observer", exc_info=True)
        with _RUNTIME_PROBE_LOCK:
            _RUNTIME_PROBE_CACHE.clear()

    def __init__(self, settings=None):
        self._status = DownloadState.IDLE
        self.state = ThreadSafeState(
            progress=0.0,
            status_text="Idle",
            error=None,
            success=False,
            is_downloading=False,
            status=DownloadState.IDLE,
            download_state=DownloadState.IDLE,
        )
        self.cancel_event = threading.Event()
        self.current_thread = None
        self._manager_lock = threading.Lock()
        self._opener_lock = threading.Lock()

        # Dynamic Proxy & Opener State
        self._settings = settings
        self._proxy = ""
        self._proxy_error = None
        self._opener = None

        self._initialize_proxy_observer()

    @property
    def current_state(self) -> DownloadState:
        """Retrieve current lifecycle state thread-safely."""
        with self._manager_lock:
            return self._status

    @property
    def status(self) -> DownloadState:
        """Alias for current lifecycle state."""
        with self._manager_lock:
            return self._status

    def _transition_to_locked(self, new_state: DownloadState) -> None:
        """Validate and apply lifecycle state transition under lock."""
        current = self._status
        valid_targets = _VALID_TRANSITIONS.get(current, set())
        if new_state not in valid_targets:
            raise InvalidStateTransitionError(
                f"Invalid state transition from {current} to {new_state}."
            )
        old_state = current
        self._status = new_state
        self.state["status"] = new_state
        self.state["download_state"] = new_state
        if new_state == DownloadState.DOWNLOADING:
            self.state["is_downloading"] = True
            self.state["success"] = False
        elif new_state == DownloadState.COMPLETED:
            self.state["is_downloading"] = False
            self.state["success"] = True
        elif new_state in (
            DownloadState.CANCELLED,
            DownloadState.FAILED,
            DownloadState.IDLE,
        ):
            self.state["is_downloading"] = False
            self.state["success"] = False

        self._notify_lifecycle_listeners(
            old_state, new_state, event_type="DOWNLOAD_STATE_CHANGED"
        )

    def transition_to(self, new_state: DownloadState) -> None:
        """Atomically transition manager to a new lifecycle state."""
        with self._manager_lock:
            self._transition_to_locked(new_state)

    @property
    def _current_proxy(self):
        return self._proxy

    @_current_proxy.setter
    def _current_proxy(self, val):
        self._proxy = val or ""

    @property
    def _active_proxy_str(self):
        return self._proxy

    def _initialize_proxy_observer(self):
        """Subscribe DownloadManager to AppSettings proxy configuration changes."""
        try:
            from app.config import AppSettings

            if self._settings is None:
                self._settings = AppSettings()

            initial_proxy = getattr(self._settings, "PROXY", "")
            self.update_proxy(initial_proxy)

            # Register setting change listener during initialization
            self._settings.add_observer("PROXY", self._on_proxy_changed)
        except Exception as e:
            logger.warning(
                f"Failed to initialize proxy setting observer in DownloadManager: {e}",
                exc_info=True,
            )

    def rebind_settings(self, new_settings: Any) -> None:
        """Detach old PROXY observers, bind new AppSettings, and refresh proxy and trusted hosts."""
        old_settings = self._settings
        if old_settings is not None and hasattr(old_settings, "remove_observer"):
            try:
                old_settings.remove_observer("PROXY", self._on_proxy_changed)
            except Exception:
                logger.debug(
                    "Could not detach PROXY observer from previous settings",
                    exc_info=True,
                )
        try:
            from app.config import AppSettings

            AppSettings.remove_observer("PROXY", self._on_proxy_changed)
        except Exception:
            logger.debug(
                "Could not detach class PROXY observer on rebind", exc_info=True
            )

        self._settings = new_settings

        if new_settings is not None and hasattr(new_settings, "add_observer"):
            try:
                new_settings.add_observer("PROXY", self._on_proxy_changed)
            except Exception:
                logger.warning(
                    "Failed to attach PROXY observer to rebound settings",
                    exc_info=True,
                )

        new_proxy = (
            getattr(new_settings, "PROXY", "") if new_settings is not None else ""
        )
        self.update_proxy(new_proxy)
        self._trusted_hosts = self._get_trusted_hosts()

    def _on_proxy_changed(self, new_proxy: str):
        """Observer callback executed synchronously when PROXY configuration mutates."""
        logger.info(
            f"DownloadManager notified of proxy setting modification: '{redact_proxy_url(new_proxy)}'"
        )
        self.update_proxy(new_proxy)

    def update_proxy(self, proxy_str: str):
        """Invalidate cached network handlers and reconstruct opener using updated proxy URL."""
        with self._opener_lock:
            self._proxy = proxy_str or ""
            self._proxy_error = None
            try:
                self._opener = _build_proxy_opener(self._proxy, error_cls=NetworkError)
            except NetworkError as err:
                self._proxy_error = str(err)
                self._opener = None

    def get_opener(self, proxy: str | None = None) -> urllib.request.OpenerDirector:
        """Retrieve the active cached opener or raise NetworkError if proxy configuration is invalid."""
        with self._opener_lock:
            if proxy is not None and proxy != "":
                return _build_proxy_opener(proxy, error_cls=NetworkError)

            if self._proxy_error:
                raise NetworkError(self._proxy_error)

            self._opener = _build_proxy_opener(self._proxy, error_cls=NetworkError)
            return self._opener

    def _get_trusted_hosts(self) -> frozenset[str]:
        """Return normalized trusted model download hostnames including configured mirrors."""
        return _resolve_trusted_hosts(self._settings, default_hosts=ALLOWED_MODEL_HOSTS)

    def start_download(
        self, url: str, model_dir: str, proxy: str = "", settings: Any = None
    ):
        """Initiate model download thread-safely if not already downloading."""
        with self._manager_lock:
            if (
                self._status == DownloadState.DOWNLOADING
                or self.state["is_downloading"]
            ):
                raise DownloadError("An installation is already underway.")

            if settings is not None:
                self._settings = settings

            _validate_url(url, trusted_hosts=self._get_trusted_hosts())

            self.cancel_event.clear()
            self._transition_to_locked(DownloadState.DOWNLOADING)
            self.state["progress"] = 0.0
            self.state["status_text"] = "Starting background download..."
            self.state["error"] = None
            self.state["success"] = False
            self.state["is_downloading"] = True

            # Sync proxy parameter if explicitly provided and different
            if proxy and proxy.strip() and proxy != self._proxy:
                self.update_proxy(proxy)

            effective_proxy = proxy or self._proxy

            def on_success_wrapper():
                with self._manager_lock:
                    if (
                        self._status == DownloadState.CANCELLED
                        or self.cancel_event.is_set()
                    ):
                        logger.debug(
                            "Download completed callback ignored because download was cancelled."
                        )
                        return
                    if self._status != DownloadState.DOWNLOADING:
                        logger.warning(
                            f"Download completed callback ignored due to unexpected state: {self._status}"
                        )
                        return
                    self._transition_to_locked(DownloadState.COMPLETED)
                    self.state["status_text"] = "Download complete!"
                    self.current_thread = None

            def on_failure_wrapper(err):
                with self._manager_lock:
                    if (
                        self._status == DownloadState.CANCELLED
                        or self.cancel_event.is_set()
                        or isinstance(err, DownloadCancelledError)
                    ):
                        logger.debug("Download failure callback received cancellation.")
                        if self._status != DownloadState.CANCELLED:
                            self._transition_to_locked(DownloadState.CANCELLED)
                        self.state["status_text"] = "Download cancelled."
                        self.current_thread = None
                        return
                    if self._status != DownloadState.DOWNLOADING:
                        logger.warning(
                            f"Download failure callback ignored due to unexpected state: {self._status}"
                        )
                        return
                    self._transition_to_locked(DownloadState.FAILED)
                    self.state["error"] = err
                    self.state["status_text"] = f"Download failed: {err}"
                    self.current_thread = None

            def progress_callback_wrapper(update: ProgressUpdate):
                with self._manager_lock:
                    if (
                        self._status == DownloadState.CANCELLED
                        or self.cancel_event.is_set()
                    ):
                        return
                    if self._status != DownloadState.DOWNLOADING:
                        return
                    self.state["progress"] = update.progress
                    if update.stage:
                        self.state["status_text"] = update.stage
                    else:
                        dl_mb = (update.unit_count or 0) / (1024 * 1024)
                        self.state["status_text"] = f"Downloaded {dl_mb:.2f}MB..."

            self.current_thread = run_background_download(
                url=url,
                model_dir=model_dir,
                proxy=effective_proxy,
                progress_callback=progress_callback_wrapper,
                on_success=on_success_wrapper,
                on_failure=on_failure_wrapper,
                cancel_event=self.cancel_event,
                download_manager=self,
                settings=self._settings,
            )
            return self.current_thread

    def cancel_download(self):
        """Cancel the active background download process."""
        with self._manager_lock:
            if (
                self._status == DownloadState.DOWNLOADING
                or self.state["is_downloading"]
            ):
                self.cancel_event.set()
                if self._status == DownloadState.DOWNLOADING:
                    self._transition_to_locked(DownloadState.CANCELLED)
                else:
                    self.state["is_downloading"] = False
                self.state["status_text"] = "Download cancelled."
                self.current_thread = None

    def delete_model_async(self, model_dir: str, on_done=None):
        """Asynchronously delete tracked model files securely in a separate thread."""

        def delete_target():
            from app.core.network_guard import unblock_external_network

            with unblock_external_network(reason="model deletion execution"):
                try:
                    resolved_dir = os.path.abspath(model_dir)
                    _delete_local_model_bundle_sync(
                        self,
                        resolved_dir,
                        readonly_error_cls=PermissionError,
                        log_unload_error=True,
                    )
                    if on_done:
                        on_done(True, None)
                except Exception as e:
                    logger.debug("Model deletion failed", exc_info=True)
                    if on_done:
                        on_done(False, e)

        from app.core.shared_registry import ContextPropagatingThread

        t = ContextPropagatingThread(target=delete_target, daemon=True)
        t.start()
        return t


def verify_temp_file_hash(temp_path: str, target_path: str) -> bool:
    """Calculate SHA-256 hash of the temp file and verify it against the central registry.

    Raises ModelVerificationError if verification fails.
    """
    if not os.path.exists(temp_path):
        raise ModelVerificationError("Temporary download file does not exist.")

    from app.core.resilient_file_ops import resilient_file_hash

    # Requirement 1: Calculate the SHA-256 hash using low-memory chunked streaming
    # Keeping memory footprint under 100MB of RAM even for large files.
    try:
        actual_hash = resilient_file_hash(temp_path, chunk_size=65536)
    except OSError as e:
        raise ModelVerificationError(
            f"Failed to read temporary file during hash calculation: {e}"
        ) from e

    # Requirement 2: Validate computed hash against central registry
    from app.core.shared_registry import SharedModelRegistry

    registry = SharedModelRegistry.get_instance()

    filename = os.path.basename(target_path)
    expected_hashes = registry.get_expected_hashes_for_file(filename)

    if not expected_hashes:
        raise ModelVerificationError(
            f"No cryptographic hash registered in the central registry for {filename}. "
            "Verification cannot proceed."
        )

    if actual_hash not in expected_hashes:
        # Requirement 3: Block finalization and immediately discard the temporary file
        if os.path.exists(temp_path):
            try:
                os.remove(temp_path)
            except OSError as e:
                logger.error(
                    f"Failed to immediately delete temporary file {temp_path}: {e}"
                )

        expected_str = (
            ", ".join(expected_hashes)
            if len(expected_hashes) > 1
            else expected_hashes[0]
        )
        raise ModelVerificationError(
            f"Cryptographic signature verification failed for {filename}.\n"
            f"Expected: {expected_str}\n"
            f"Actual: {actual_hash}\n"
            "This file may be corrupted, incomplete, or tampered with."
        )

    return True


def _inspect_model_bundle(model_dir: str) -> tuple[str, str]:
    """Inspect a local model directory and return `(status_code, detail_message)`.

    Status codes are `'missing'`, `'incomplete'`, `'corrupted'`, or `'valid'`.
    """
    if not model_dir or not os.path.isdir(model_dir):
        return ("missing", "Model directory does not exist.")

    onnx_file = os.path.join(model_dir, "model.onnx")
    if not os.path.isfile(onnx_file) or os.path.getsize(onnx_file) == 0:
        return ("missing", "Model weights (model.onnx) are missing or empty.")

    from app.core.shared_registry import SharedModelRegistry

    registry = SharedModelRegistry.get_instance()
    expected_hashes = registry.get_expected_hashes("model_download")

    # Preserve explicit single-file test overrides while enforcing the full 7-file bundle by default
    if expected_hashes and set(expected_hashes.keys()) == {"model.onnx"}:
        required_files: tuple[str, ...] = ("model.onnx", "config.json")
    else:
        combined_req = list(_REQUIRED_BUNDLE_FILES)
        for fname in expected_hashes:
            if fname not in combined_req:
                combined_req.append(fname)
        required_files = tuple(combined_req)

    missing_files = [
        fname
        for fname in required_files
        if not os.path.isfile(os.path.join(model_dir, fname))
        or os.path.getsize(os.path.join(model_dir, fname)) == 0
    ]
    if missing_files:
        return (
            "incomplete",
            f"Missing required files: {', '.join(missing_files)}",
        )

    config_file = os.path.join(model_dir, "config.json")
    try:
        with open(config_file, encoding="utf-8") as cf:
            cfg_obj = json.load(cf)
        if not isinstance(cfg_obj, dict):
            return ("corrupted", "config.json must contain a JSON object.")
    except (OSError, ValueError):
        return ("corrupted", "config.json is unreadable or invalid JSON.")

    if expected_hashes:
        from app.core.resilient_file_ops import resilient_file_hash

        for fname, exp_hash in expected_hashes.items():
            fpath = os.path.join(model_dir, fname)
            if not os.path.isfile(fpath):
                return ("incomplete", f"Missing required file: {fname}")
            try:
                actual_hash = resilient_file_hash(fpath, chunk_size=65536)
            except OSError:
                return (
                    "corrupted",
                    f"Could not read {fname} for SHA-256 verification.",
                )
            if actual_hash != exp_hash:
                return ("corrupted", f"SHA-256 digest mismatch for {fname}.")

    return ("valid", "All model and tokenizer files passed verification.")


def verify_downloaded_model(model_dir: str) -> bool:
    """Verify integrity of the completed model bundle download.

    Returns True only when `model.onnx`, `config.json`, and all required tokenizer
    and bundle files exist and pass cryptographic SHA-256 verification.
    """
    status_code, _ = _inspect_model_bundle(model_dir)
    return status_code == "valid"


def _derive_repo_resolve_base(model_url: str) -> str:
    """Derive the repository `/resolve/<revision>` base URL from a model weight URL."""
    clean = model_url.strip()
    parsed = urllib.parse.urlsplit(clean)
    path = parsed.path or ""
    if path.endswith("/onnx/model.onnx"):
        base_path = path[: -len("/onnx/model.onnx")]
    elif path.endswith("/model.onnx"):
        base_path = path[: -len("/model.onnx")]
    else:
        base_path = path.rsplit("/", 1)[0]
    return urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, base_path, "", ""))


def _resolve_bundle_plan(
    url: str,
) -> tuple[dict[str, str], dict[str, str], dict[str, str]]:
    """Build `(remote_files, generated_files, expected_hashes)` for `run_background_download`."""
    from app.core.shared_registry import SharedModelRegistry

    expected_hashes = dict(
        SharedModelRegistry.get_instance().get_expected_hashes("model_download") or {}
    )

    if expected_hashes and set(expected_hashes.keys()) == {"model.onnx"}:
        return (
            {"model.onnx": url},
            {"config.json": json.dumps({"model_type": "onnx", "dimensions": 384})},
            expected_hashes,
        )

    base_url = _derive_repo_resolve_base(url)
    remote_files: dict[str, str] = {"model.onnx": url}
    companion_names = (
        "config.json",
        "tokenizer.json",
        "tokenizer_config.json",
        "special_tokens_map.json",
        "vocab.txt",
    )
    for fname in companion_names:
        if not expected_hashes or fname in expected_hashes:
            remote_files[fname] = f"{base_url}/{fname}"

    for fname in expected_hashes:
        if fname not in remote_files and fname != "version.txt":
            remote_files[fname] = f"{base_url}/{fname}"

    generated_files: dict[str, str] = {}
    if not expected_hashes or "version.txt" in expected_hashes:
        generated_files["version.txt"] = "1.0.0"

    return (remote_files, generated_files, expected_hashes)


def _activate_staged_bundle(staging_dir: str, model_dir: str) -> None:
    """Atomically promote a verified `staging_dir` bundle to `model_dir`."""
    if not os.path.exists(model_dir):
        os.replace(staging_dir, model_dir)
        return

    backup_dir = f"{staging_dir}_prev"
    try:
        os.replace(model_dir, backup_dir)
        try:
            os.replace(staging_dir, model_dir)
        except OSError:
            with contextlib.suppress(OSError):
                os.replace(backup_dir, model_dir)
            raise
        shutil.rmtree(backup_dir, ignore_errors=True)
    except PermissionError:
        moved_targets: list[str] = []
        try:
            for entry in os.listdir(staging_dir):
                src = os.path.join(staging_dir, entry)
                dst = os.path.join(model_dir, entry)
                os.replace(src, dst)
                moved_targets.append(dst)
        except OSError:
            for dst in moved_targets:
                with contextlib.suppress(OSError):
                    os.remove(dst)
            raise


def run_background_download(
    url: str,
    model_dir: str,
    proxy: str = "",
    progress_callback=None,
    on_success=None,
    on_failure=None,
    cancel_event=None,
    download_manager=None,
    initial_delay: float = 1.0,
    backoff_factor: float = 2.0,
    max_retries: int = 3,
    settings: Any = None,
):
    """Run model bundle download in a dedicated background thread that bypasses sandboxing."""
    if cancel_event is None:
        cancel_event = threading.Event()

    def thread_target():
        dm = download_manager
        effective_settings = (
            settings if settings is not None else getattr(dm, "_settings", None)
        )
        if settings is not None:
            trusted_hosts = _resolve_trusted_hosts(
                effective_settings,
                default_hosts=ALLOWED_MODEL_HOSTS,
            )
        elif dm is not None and hasattr(dm, "_get_trusted_hosts"):
            trusted_hosts = dm._get_trusted_hosts()
        else:
            trusted_hosts = _resolve_trusted_hosts(
                effective_settings,
                default_hosts=ALLOWED_MODEL_HOSTS,
            )

        # Validate primary URL and derived bundle URLs before security advisory check or sandbox unblocking
        try:
            _validate_url(url, trusted_hosts=trusted_hosts)
            remote_files, generated_files, expected_hashes = _resolve_bundle_plan(url)
            for remote_url in remote_files.values():
                _validate_url(remote_url, trusted_hosts=trusted_hosts)
        except Exception as val_err:
            logger.warning(
                "Model download URL validation failed: %s",
                val_err,
                exc_info=True,
            )
            err = (
                val_err
                if isinstance(val_err, (DownloadError, DownloaderError))
                else DownloadError(str(val_err))
            )
            if on_failure:
                on_failure(err)
            return

        # Pre-download security advisory check before un-sandboxing or allocating disk space.
        # Skip default Hugging Face advisory queries for allowlisted custom mirrors unless
        # SECURITY_ADVISORY_ENDPOINT overrides the default Hugging Face host.
        try:
            from app.core.security_advisory import (
                DEFAULT_ADVISORY_ENDPOINT,
                SecurityAdvisoryClient,
            )

            advisory_client = SecurityAdvisoryClient.get_instance()
            url_host = (
                (urllib.parse.urlsplit(url.strip()).hostname or "")
                .strip()
                .lower()
                .rstrip(".")
            )
            is_default_hf_url = _is_allowed_outbound_host(
                url_host, default_hosts=ALLOWED_MODEL_HOSTS
            )

            if effective_settings is not None and hasattr(
                effective_settings, "SECURITY_ADVISORY_ENDPOINT"
            ):
                effective_adv_endpoint = (
                    str(
                        getattr(
                            effective_settings,
                            "SECURITY_ADVISORY_ENDPOINT",
                            DEFAULT_ADVISORY_ENDPOINT,
                        )
                        or DEFAULT_ADVISORY_ENDPOINT
                    ).strip()
                    or DEFAULT_ADVISORY_ENDPOINT
                )
            else:
                effective_adv_endpoint = advisory_client.endpoint

            adv_host = (
                (urllib.parse.urlsplit(effective_adv_endpoint).hostname or "")
                .strip()
                .lower()
                .rstrip(".")
            )
            is_default_hf_advisory = _is_allowed_outbound_host(
                adv_host, default_hosts=ALLOWED_MODEL_HOSTS
            )

            if not is_default_hf_url and is_default_hf_advisory:
                logger.info(
                    "Skipping default Hugging Face security advisory query for allowlisted mirror host '%s'.",
                    url_host,
                )
            elif effective_settings is not None:
                advisory_client.check_advisory(repo_id=url, settings=effective_settings)
            else:
                advisory_client.check_advisory(repo_id=url)
        except Exception as adv_err:
            logger.warning(
                "Pre-download security advisory check failed: %s",
                adv_err,
                exc_info=True,
            )
            if isinstance(adv_err, (DownloadError, DownloaderError)):
                err = adv_err
            else:
                err = ModelVerificationError(str(adv_err))
                err.__cause__ = adv_err
            if on_failure:
                on_failure(err)
            return

        from app.core.network_guard import unblock_external_network

        staging_dir: str | None = None
        abs_model_dir = os.path.abspath(model_dir)
        parent_dir = os.path.dirname(abs_model_dir) or "."

        # Bypass application sandboxing on this dedicated thread after advisory check passes
        try:
            with unblock_external_network(reason="model download execution"):
                if dm is None:
                    try:
                        dm = DownloadManager.get_instance()
                    except Exception:
                        logger.debug(
                            "DownloadManager unavailable; using direct opener",
                            exc_info=True,
                        )
                        dm = None

                def get_current_opener():
                    if dm is not None:
                        return dm.get_opener(proxy)
                    return _build_proxy_opener(proxy, error_cls=NetworkError)

                os.makedirs(parent_dir, exist_ok=True)
                staging_dir = tempfile.mkdtemp(prefix=".model_staging_", dir=parent_dir)

                disk_probe_path = (
                    abs_model_dir if os.path.exists(abs_model_dir) else parent_dir
                )
                chunk_size = 1024 * 64
                total_files_count = max(len(remote_files), 1)
                cumulative_bytes = 0

                for file_idx, (fname, file_url) in enumerate(remote_files.items()):
                    staged_target = os.path.join(staging_dir, fname)
                    staged_tmp = f"{staged_target}.tmp"
                    retries = 0

                    while True:
                        try:
                            if cancel_event.is_set():
                                raise DownloadCancelledError(
                                    "Download was cancelled by the user."
                                )

                            opener = get_current_opener()
                            req = urllib.request.Request(
                                file_url,
                                headers={"User-Agent": "Smart-AutoSorter/1.0"},
                            )

                            file_bytes = 0
                            with opener.open(req, timeout=15) as response:
                                total_size = int(
                                    response.info().get("Content-Length", 0) or 0
                                )

                                if total_size > 0:
                                    try:
                                        _, _, free = shutil.disk_usage(disk_probe_path)
                                        if free < total_size:
                                            raise DiskSpaceError(
                                                f"Insufficient disk space. Required: {total_size} bytes, Free: {free} bytes."
                                            )
                                    except OSError as e:
                                        logger.warning(
                                            "Could not retrieve disk usage: %s", e
                                        )

                                with open(staged_tmp, "wb") as f:
                                    while True:
                                        if cancel_event.is_set():
                                            raise DownloadCancelledError(
                                                "Download was cancelled by the user."
                                            )

                                        try:
                                            chunk = response.read(chunk_size)
                                        except Exception as e:
                                            raise NetworkError(
                                                f"Network error during read: {e}"
                                            ) from e

                                        if not chunk:
                                            break

                                        try:
                                            f.write(chunk)
                                        except OSError as e:
                                            if e.errno == 28 or "No space" in str(e):
                                                raise DiskSpaceError(
                                                    "Insufficient disk space on the target drive."
                                                ) from e
                                            raise DiskSpaceError(
                                                f"Local file write error: {e}"
                                            ) from e

                                        file_bytes += len(chunk)
                                        file_ratio = (
                                            (file_bytes / total_size)
                                            if total_size > 0
                                            else 0.0
                                        )
                                        if total_files_count == 1:
                                            overall_ratio = file_ratio
                                        elif fname == "model.onnx":
                                            overall_ratio = 0.85 * file_ratio
                                        else:
                                            rem_count = max(total_files_count - 1, 1)
                                            overall_ratio = 0.85 + 0.14 * (
                                                (max(file_idx - 1, 0) + file_ratio)
                                                / rem_count
                                            )

                                        msg = (
                                            f"Downloaded {file_bytes / (1024 * 1024):.2f}MB of {total_size / (1024 * 1024):.2f}MB ({overall_ratio * 100:.1f}%) [{fname}]"
                                            if total_size > 0
                                            else f"Downloaded {file_bytes / (1024 * 1024):.2f}MB [{fname}]..."
                                        )
                                        emit_progress(
                                            progress_callback,
                                            progress_or_update=min(
                                                0.99, max(0.0, overall_ratio)
                                            ),
                                            stage=msg,
                                            unit_count=cumulative_bytes + file_bytes,
                                            unit_type="bytes",
                                        )

                            cumulative_bytes += file_bytes
                            break

                        except (DownloadCancelledError, DiskSpaceError):
                            raise
                        except Exception as net_err:
                            if os.path.exists(staged_tmp):
                                with contextlib.suppress(OSError):
                                    os.remove(staged_tmp)

                            if cancel_event.is_set():
                                raise DownloadCancelledError(
                                    "Download was cancelled by the user."
                                ) from net_err
                            if isinstance(net_err, DownloadError) and not isinstance(
                                net_err, NetworkError
                            ):
                                raise
                            if isinstance(
                                net_err, NetworkError
                            ) and "Invalid proxy configuration" in str(net_err):
                                raise net_err

                            retries += 1
                            if retries > max_retries:
                                if isinstance(net_err, DownloadError):
                                    raise net_err
                                raise NetworkError(str(net_err)) from net_err

                            delay = initial_delay * (backoff_factor ** (retries - 1))
                            logger.info(
                                "Retrying download operation (%d/%d) for %s after %.2fs delay: %s",
                                retries,
                                max_retries,
                                fname,
                                delay,
                                net_err,
                            )

                            if cancel_event.wait(delay) or cancel_event.is_set():
                                raise DownloadCancelledError(
                                    "Download was cancelled by the user."
                                )

                    # Verify cryptographic SHA-256 digest of each staged file before promoting
                    verify_temp_file_hash(
                        staged_tmp, os.path.join(abs_model_dir, fname)
                    )
                    if expected_hashes and fname in expected_hashes:
                        from app.core.resilient_file_ops import resilient_file_hash

                        actual_digest = resilient_file_hash(
                            staged_tmp, chunk_size=65536
                        )
                        if actual_digest != expected_hashes[fname]:
                            with contextlib.suppress(OSError):
                                os.remove(staged_tmp)
                            raise ModelVerificationError(
                                f"Cryptographic signature verification failed for {fname}.\n"
                                f"Expected: {expected_hashes[fname]}\n"
                                f"Actual: {actual_digest}"
                            )
                    os.replace(staged_tmp, staged_target)

                # Stage local metadata files (e.g., version.txt) and verify their SHA-256 digests
                for gen_name, gen_content in generated_files.items():
                    if cancel_event.is_set():
                        raise DownloadCancelledError(
                            "Download was cancelled by the user."
                        )
                    gen_tmp = os.path.join(staging_dir, f"{gen_name}.tmp")
                    gen_target = os.path.join(staging_dir, gen_name)
                    with open(gen_tmp, "w", encoding="utf-8", newline="\n") as gf:
                        gf.write(gen_content)
                    if expected_hashes and gen_name in expected_hashes:
                        verify_temp_file_hash(
                            gen_tmp, os.path.join(abs_model_dir, gen_name)
                        )
                    os.replace(gen_tmp, gen_target)

                # Verify full staged bundle integrity before atomic activation
                if not verify_downloaded_model(staging_dir):
                    raise DownloadError(
                        "Integrity verification failed for the staged model bundle."
                    )

                if cancel_event and cancel_event.is_set():
                    raise DownloadCancelledError("Download was cancelled by the user.")

                _activate_staged_bundle(staging_dir, abs_model_dir)
                _clear_stale_redownload_health()

                if on_success:
                    on_success()

        except DownloadCancelledError as e:
            if staging_dir and os.path.exists(staging_dir):
                shutil.rmtree(staging_dir, ignore_errors=True)
            temp_path = os.path.join(abs_model_dir, "model.onnx.tmp")
            if os.path.exists(temp_path):
                with contextlib.suppress(OSError):
                    os.remove(temp_path)
            if on_failure:
                on_failure(e)

        except DiskSpaceError as e:
            if staging_dir and os.path.exists(staging_dir):
                shutil.rmtree(staging_dir, ignore_errors=True)
            temp_path = os.path.join(abs_model_dir, "model.onnx.tmp")
            if os.path.exists(temp_path):
                with contextlib.suppress(OSError):
                    os.remove(temp_path)
            if on_failure:
                on_failure(e)

        except Exception as e:
            logger.debug("Model download failed", exc_info=True)
            if staging_dir and os.path.exists(staging_dir):
                shutil.rmtree(staging_dir, ignore_errors=True)
            temp_path = os.path.join(abs_model_dir, "model.onnx.tmp")
            if os.path.exists(temp_path):
                try:
                    os.remove(temp_path)
                except OSError as cleanup_err:
                    logger.warning(
                        "Failed to clean up temporary file %s: %s",
                        temp_path,
                        cleanup_err,
                    )
            if isinstance(e, (DownloadError, DownloaderError)):
                err = e
            else:
                err = NetworkError(str(e))
                err.__cause__ = e
            if on_failure:
                on_failure(err)
        finally:
            if staging_dir and os.path.exists(staging_dir):
                shutil.rmtree(staging_dir, ignore_errors=True)

    from app.core.shared_registry import ContextPropagatingThread

    thread = ContextPropagatingThread(target=thread_target, daemon=True)
    thread.start()
    return thread


_VERIFICATION_CACHE_LOCK = threading.Lock()
_VERIFICATION_CACHE: dict[str, tuple[tuple[Any, ...], bool, str, str]] = {}
_RUNTIME_PROBE_LOCK = threading.Lock()
_RUNTIME_PROBE_CACHE: dict[tuple[str, tuple[str, ...], int], bool] = {}


def _is_optional_runtime_available(module_name: str) -> bool:
    """Lazily probe whether an optional runtime package can be imported and cache the result."""
    import importlib
    import importlib.util
    import sys

    if module_name in sys.modules:
        return sys.modules[module_name] is not None

    cache_key = (module_name, tuple(sys.path), id(importlib.util.find_spec))
    with _RUNTIME_PROBE_LOCK:
        cached = _RUNTIME_PROBE_CACHE.get(cache_key)
    if cached is not None:
        return cached

    available = False
    try:
        spec = importlib.util.find_spec(module_name)
    except (ImportError, ValueError, AttributeError):
        spec = None

    if spec is not None:
        if getattr(spec, "loader", None) is None:
            available = True
        else:
            try:
                importlib.import_module(module_name)
                available = True
            except (ImportError, OSError, RuntimeError, ValueError):
                available = False

    with _RUNTIME_PROBE_LOCK:
        _RUNTIME_PROBE_CACHE[cache_key] = available
    return available


def _clear_stale_redownload_health() -> None:
    """Clear stale RE_DOWNLOAD_MODEL health once verified model weights are active."""
    from app.core.shared_registry import SharedModelRegistry

    registry = SharedModelRegistry._instance
    if registry is None:
        return
    health = registry.get_model_health("onnx_embeddings")
    if (
        health.get("status") == "DEGRADED_FALLBACK"
        and health.get("suggested_recovery_action") == "RE_DOWNLOAD_MODEL"
    ):
        with registry._lock:
            registry._model_health.pop("onnx_embeddings", None)


def is_onnxruntime_available() -> bool:
    """Return True when ``onnxruntime`` is importable and ONNX embedding health is not degraded by missing ML extras.

    Probes ``onnxruntime`` lazily inside the function body and caches negative/positive
    lookup results by ``(module_name, tuple(sys.path), id(importlib.util.find_spec))`` so repeated
    idle TUI status polls execute zero filesystem ``stat`` calls.

    Returns
    -------
    bool
        True when ONNX semantic inference runtime is ready, False when falling back to TF-IDF.
    """
    from app.core.shared_registry import SharedModelRegistry

    registry = SharedModelRegistry._instance
    if registry is not None:
        health = registry.get_model_health("onnx_embeddings")
        if (
            health.get("status") == "DEGRADED_FALLBACK"
            and health.get("suggested_recovery_action") == "INSTALL_ML_EXTRA"
        ):
            return False

    return _is_optional_runtime_available("onnxruntime")


def get_user_model_dir() -> str:
    """Return the canonical writable user model directory (`get_app_dir() / "model"`)."""
    try:
        from app.config import get_app_dir

        return str(get_app_dir() / "model")
    except (OSError, ValueError, RuntimeError):
        return os.path.expanduser("~/.autosorter/model")


def _get_tracked_onnx_filenames() -> set[str]:
    """Return the set of tracked ONNX bundle filenames eligible for deletion."""
    from app.core.shared_registry import SharedModelRegistry

    expected_hashes = SharedModelRegistry.get_instance().get_expected_hashes(
        "model_download"
    )
    return set(_REQUIRED_BUNDLE_FILES) | set(expected_hashes.keys())


def _get_readonly_bundle_candidates() -> list[str]:
    """Return ordered read-only packaged/install offline bundle model directories."""
    from app.core.path_utils import get_base_path, get_meipass_dir

    candidates: list[str] = []
    mei_dir = get_meipass_dir()
    if mei_dir:
        candidates.append(os.path.join(mei_dir, "offline_bundle", "model"))
        candidates.append(os.path.join(mei_dir, "model"))

    with contextlib.suppress(OSError):
        base_path = get_base_path(__file__)
        candidates.append(os.path.join(base_path, "offline_bundle", "model"))

    return [os.path.abspath(p) for p in candidates]


def is_readonly_bundle_dir(model_dir: str) -> bool:
    """Return True when ``model_dir`` points to a read-only packaged or offline bundle directory."""
    if not model_dir:
        return False
    norm_target = os.path.normcase(os.path.abspath(model_dir))
    norm_user = os.path.normcase(os.path.abspath(get_user_model_dir()))
    if norm_target == norm_user:
        return False

    from app.core.path_utils import get_meipass_dir

    mei_dir = get_meipass_dir()
    if mei_dir:
        norm_mei = os.path.normcase(os.path.abspath(mei_dir))
        if norm_target == norm_mei or norm_target.startswith(norm_mei + os.sep):
            return True

    for cand in _get_readonly_bundle_candidates():
        if norm_target == os.path.normcase(cand):
            return True
    return False


def _migrate_legacy_offline_model_dir(target_dir: str | None = None) -> bool:
    """Migrate verified ONNX weights from legacy ``~/.smart-autosorter/offline_bundle/model`` to canonical storage."""
    legacy_dir = os.path.abspath(
        os.path.expanduser("~/.smart-autosorter/offline_bundle/model")
    )
    dest_dir = os.path.abspath(target_dir or get_user_model_dir())
    if os.path.normcase(legacy_dir) == os.path.normcase(dest_dir):
        return False
    if not os.path.isdir(legacy_dir):
        return False
    if verify_downloaded_model(dest_dir):
        return False
    if not verify_downloaded_model(legacy_dir):
        return False

    tracked_names = _get_tracked_onnx_filenames()
    parent_dir = os.path.dirname(dest_dir) or "."
    staging_dir: str | None = None
    try:
        os.makedirs(parent_dir, exist_ok=True)
        staging_dir = tempfile.mkdtemp(prefix=".model_migrate_", dir=parent_dir)
        copied_any = False
        for fname in tracked_names:
            src_path = os.path.join(legacy_dir, fname)
            if os.path.isfile(src_path):
                shutil.copy2(src_path, os.path.join(staging_dir, fname))
                copied_any = True
        if not copied_any or not verify_downloaded_model(staging_dir):
            return False

        os.makedirs(dest_dir, exist_ok=True)
        for fname in os.listdir(staging_dir):
            os.replace(os.path.join(staging_dir, fname), os.path.join(dest_dir, fname))

        with _VERIFICATION_CACHE_LOCK:
            _VERIFICATION_CACHE.pop(dest_dir, None)
        logger.info(
            "Migrated verified ONNX model bundle from legacy '%s' to '%s'.",
            legacy_dir,
            dest_dir,
        )
        return True
    except OSError as exc:
        logger.warning(
            "Failed to migrate legacy offline model bundle from '%s' to '%s': %s",
            legacy_dir,
            dest_dir,
            exc,
        )
        return False
    finally:
        if staging_dir and os.path.exists(staging_dir):
            shutil.rmtree(staging_dir, ignore_errors=True)


def _delete_tracked_model_files(resolved_dir: str) -> tuple[list[str], int]:
    """Delete only tracked ONNX bundle files and ``.tmp`` files from ``resolved_dir``."""
    removed_files: list[str] = []
    freed_bytes = 0
    if not os.path.isdir(resolved_dir):
        return removed_files, freed_bytes

    tracked_names = _get_tracked_onnx_filenames()
    for entry in os.listdir(resolved_dir):
        fpath = os.path.join(resolved_dir, entry)
        if not (os.path.isfile(fpath) or os.path.islink(fpath)):
            continue
        if entry in tracked_names or entry.endswith(".tmp"):
            with contextlib.suppress(OSError):
                if not os.path.islink(fpath):
                    freed_bytes += os.path.getsize(fpath)
            try:
                os.remove(fpath)
                removed_files.append(entry)
            except OSError as exc:
                logger.warning(
                    "Failed to remove tracked model file '%s': %s", fpath, exc
                )

    # Remove directory only if completely empty (untracked files remain preserved)
    with contextlib.suppress(OSError):
        if os.path.isdir(resolved_dir) and not os.listdir(resolved_dir):
            os.rmdir(resolved_dir)

    return removed_files, freed_bytes


def resolve_active_model_dir() -> str | None:
    """Resolve the first existing ONNX model directory across packaged, offline, and user paths.

    Checks ``_MEIPASS``, ``<base_path>/offline_bundle/model``, and ``get_app_dir() / "model"``
    (migrating verified legacy ``~/.smart-autosorter/offline_bundle/model`` weights if needed).
    Never inspects the current working directory.
    """
    for cand in _get_readonly_bundle_candidates():
        if os.path.isfile(os.path.join(cand, "model.onnx")):
            return cand

    user_model_dir = get_user_model_dir()
    _migrate_legacy_offline_model_dir(user_model_dir)
    if os.path.exists(user_model_dir):
        return user_model_dir
    return None


def resolve_default_model_dir() -> str:
    """Resolve the active local model directory path across packaged and user installs.

    Checks embedded PyInstaller bundle paths and ``<base_path>/offline_bundle/model``
    when weights are present, otherwise migrates any verified legacy sidecar weights and
    defaults to ``get_app_dir() / "model"``. Never inspects the working directory ``./model``.

    Returns
    -------
    str
        Resolved filesystem path to the model directory.
    """
    for cand in _get_readonly_bundle_candidates():
        if os.path.isfile(os.path.join(cand, "model.onnx")):
            return cand

    user_model_dir = get_user_model_dir()
    _migrate_legacy_offline_model_dir(user_model_dir)
    return user_model_dir


def inspect_local_model_bundle(model_dir: str | None = None) -> dict[str, Any]:
    """Inspect local model directory and active ``DownloadManager`` state with stat-keyed caching.

    Parameters
    ----------
    model_dir : str | None, optional
        Model directory to inspect. Resolves default application model path when omitted.

    Returns
    -------
    dict[str, Any]
        Structured inspection dictionary containing ``model_dir``, ``verified``,
        ``bundle_status``, ``detail``, ``is_downloading``, ``progress_percent``,
        ``status_text``, ``error``, ``size_bytes``, and ``files``.
    """
    resolved_dir = os.path.abspath(model_dir or resolve_default_model_dir())
    dm = DownloadManager.get_instance()
    is_downloading = bool(dm.state.get("is_downloading", False))
    raw_progress = float(dm.state.get("progress", 0.0) or 0.0)
    progress_percent = min(100.0, max(0.0, raw_progress * 100.0))
    status_text = str(dm.state.get("status_text") or "")
    err_obj = dm.state.get("error")
    error_str = str(err_obj) if err_obj else None

    from app.core.shared_registry import SharedModelRegistry

    expected_hashes = SharedModelRegistry.get_instance().get_expected_hashes(
        "model_download"
    )
    tracked_names = sorted(set(_REQUIRED_BUNDLE_FILES) | set(expected_hashes.keys()))

    file_stats: list[tuple[str, int, int]] = []
    files_report: dict[str, dict[str, Any]] = {}
    total_size_bytes = 0

    if os.path.isdir(resolved_dir):
        for fname in tracked_names:
            fpath = os.path.join(resolved_dir, fname)
            try:
                st = os.stat(fpath)
                if os.path.isfile(fpath):
                    file_stats.append((fname, int(st.st_size), int(st.st_mtime_ns)))
                    files_report[fname] = {
                        "exists": True,
                        "size_bytes": int(st.st_size),
                    }
                    total_size_bytes += int(st.st_size)
                else:
                    file_stats.append((fname, -1, -1))
                    files_report[fname] = {"exists": False, "size_bytes": 0}
            except OSError:
                file_stats.append((fname, -1, -1))
                files_report[fname] = {"exists": False, "size_bytes": 0}
    else:
        for fname in tracked_names:
            file_stats.append((fname, -1, -1))
            files_report[fname] = {"exists": False, "size_bytes": 0}

    fingerprint = (
        tuple(file_stats),
        tuple(sorted(expected_hashes.items())),
    )

    with _VERIFICATION_CACHE_LOCK:
        cached = _VERIFICATION_CACHE.get(resolved_dir)

    if cached is not None and cached[0] == fingerprint:
        verified, bundle_status, detail = cached[1], cached[2], cached[3]
    else:
        bundle_status, detail = _inspect_model_bundle(resolved_dir)
        verified = bundle_status == "valid"
        with _VERIFICATION_CACHE_LOCK:
            _VERIFICATION_CACHE[resolved_dir] = (
                fingerprint,
                verified,
                bundle_status,
                detail,
            )

    onnx_available = is_onnxruntime_available()

    return {
        "model_dir": resolved_dir,
        "verified": verified,
        "onnxruntime_available": onnx_available,
        "bundle_status": "downloading" if is_downloading else bundle_status,
        "disk_bundle_status": bundle_status,
        "detail": detail,
        "is_downloading": is_downloading,
        "progress_percent": progress_percent,
        "status_text": status_text,
        "error": error_str,
        "size_bytes": total_size_bytes,
        "files": files_report,
    }


def get_ai_runtime_state(
    settings: Any = None, model_dir: str | None = None
) -> dict[str, Any]:
    """Compute truthful four-state AI runtime status and status-bar badge string.

    Distinguishes:
    - ``disabled``: AI consent is False or unset -> ``[AI: Disabled]``
    - ``downloading``: AI consent is True and model transfer is active -> ``[AI: Downloading XX%]``
    - ``active``: AI consent is True, verified model weights exist on disk, and ``onnxruntime`` is healthy -> ``[AI: Active]``
    - ``fallback``: AI consent is True, but verified weights or ``onnxruntime`` are unavailable -> ``[AI: Fallback]``

    Parameters
    ----------
    settings : Any, optional
        Application settings instance exposing ``AI_CONSENT_GRANTED``.
    model_dir : str | None, optional
        Explicit model directory override.

    Returns
    -------
    dict[str, Any]
        Dictionary containing ``state``, ``badge``, ``consent_granted``, ``onnxruntime_available``, and bundle metadata.
    """
    from app.core.shared_registry import SharedModelRegistry

    consent = getattr(settings, "AI_CONSENT_GRANTED", None) if settings else None
    bundle = inspect_local_model_bundle(model_dir=model_dir)
    onnx_available = bool(bundle.get("onnxruntime_available", False))
    registry = SharedModelRegistry._instance
    onnx_degraded = (
        registry is not None
        and registry.get_model_health("onnx_embeddings").get("status")
        == "DEGRADED_FALLBACK"
    )

    if consent is not True:
        state = "disabled"
        badge = "[AI: Disabled]"
    elif bundle.get("is_downloading", False):
        state = "downloading"
        pct = int(round(float(bundle.get("progress_percent", 0.0) or 0.0)))
        badge = f"[AI: Downloading {pct}%]" if pct > 0 else "[AI: Downloading]"
    elif bundle.get("verified", False) and onnx_available and not onnx_degraded:
        state = "active"
        badge = "[AI: Active]"
    else:
        state = "fallback"
        badge = "[AI: Fallback]"

    return {
        "state": state,
        "badge": badge,
        "consent_granted": consent is True,
        **bundle,
    }


def provision_model_cli(
    model_dir: str | None = None,
    url: str = DEFAULT_MODEL_URL,
    proxy: str = "",
    force: bool = False,
    quiet: bool = False,
    stream: Any = None,
    settings: Any = None,
) -> dict[str, Any]:
    """Verify or download model weights synchronously with terminal progress output.

    Parameters
    ----------
    model_dir : str | None, optional
        Destination directory for model files. Defaults to ``resolve_default_model_dir()``.
    url : str, optional
        HTTPS allowlisted model URL. Defaults to ``DEFAULT_MODEL_URL``.
    proxy : str, optional
        Optional HTTP/HTTPS proxy URL.
    force : bool, optional
        Re-download even if verified model files already exist on disk.
    quiet : bool, optional
        Suppress terminal progress messages when True.
    stream : Any, optional
        Output stream for progress updates (defaults to ``sys.stderr``).
    settings : Any, optional
        Optional active ``AppSettings`` instance providing mirror and advisory policy settings.

    Returns
    -------
    dict[str, Any]
        Result dictionary with ``status``, ``downloaded``, ``verified``, and ``model_dir``.

    Raises
    ------
    DownloaderError
        If network transfer, URL validation, or SHA-256 verification fails.
    """
    import sys

    from app.core.consent import is_ai_consent_granted

    if not is_ai_consent_granted(settings):
        raise DownloadError(
            "Model download blocked: AI consent is not granted. "
            "Pass --accept-ai-consent or enable AI consent in settings first."
        )

    out = stream if stream is not None else sys.stderr
    resolved_dir = os.path.abspath(model_dir or resolve_default_model_dir())

    if not force and verify_downloaded_model(resolved_dir):
        _clear_stale_redownload_health()
        if not quiet and out is not None:
            print(
                f"AI model weights verified at '{resolved_dir}'.",
                file=out,
            )
        return {
            "status": "verified",
            "downloaded": False,
            "verified": True,
            "model_dir": resolved_dir,
        }

    done_event = threading.Event()
    failure_holder: list[BaseException] = []
    last_bucket = [-1]
    is_tty = bool(out is not None and hasattr(out, "isatty") and out.isatty())

    def _on_progress(update: ProgressUpdate) -> None:
        if quiet or out is None:
            return
        pct = min(100, max(0, int(round((update.progress or 0.0) * 100))))
        stage = update.stage or f"Downloading model weights ({pct}%)"
        if is_tty:
            out.write(f"\r{stage:<72}")
            out.flush()
        else:
            bucket = pct // 25
            if bucket != last_bucket[0]:
                last_bucket[0] = bucket
                print(stage, file=out)

    def _on_success() -> None:
        done_event.set()

    def _on_failure(err: BaseException) -> None:
        failure_holder.append(err)
        done_event.set()

    if not quiet and out is not None:
        print(
            f"Provisioning local AI model weights into '{resolved_dir}'...",
            file=out,
        )

    dm = DownloadManager.get_instance()
    if settings is not None:
        dm._settings = settings
    if proxy and proxy.strip():
        dm.update_proxy(proxy.strip())

    worker = run_background_download(
        url=url,
        model_dir=resolved_dir,
        progress_callback=_on_progress,
        on_success=_on_success,
        on_failure=_on_failure,
        proxy=proxy.strip() if proxy else "",
        download_manager=dm,
        settings=settings,
    )
    worker.join()
    done_event.wait(timeout=1.0)

    if is_tty and not quiet and out is not None:
        out.write("\n")
        out.flush()

    with _VERIFICATION_CACHE_LOCK:
        _VERIFICATION_CACHE.pop(resolved_dir, None)

    if failure_holder:
        err = failure_holder[0]
        if isinstance(err, DownloaderError):
            raise err
        raise DownloadError(str(err)) from err

    if not verify_downloaded_model(resolved_dir):
        _, detail = _inspect_model_bundle(resolved_dir)
        raise ModelVerificationError(
            f"Model verification failed after download: {detail}"
        )

    _clear_stale_redownload_health()
    if not quiet and out is not None:
        print(
            f"AI model weights downloaded and verified at '{resolved_dir}'.",
            file=out,
        )

    return {
        "status": "verified",
        "downloaded": True,
        "verified": True,
        "model_dir": resolved_dir,
    }


def _delete_local_model_bundle_sync(
    manager: DownloadManager,
    resolved_dir: str,
    *,
    readonly_error_cls: type[Exception],
    log_unload_error: bool,
) -> dict[str, Any]:
    """Unload in-memory models, delete tracked bundle files, evict cache, and reset manager state."""
    if is_readonly_bundle_dir(resolved_dir):
        raise readonly_error_cls(
            f"Refusing to delete read-only bundled model directory: {resolved_dir}"
        )

    manager.cancel_download()

    try:
        from app.core.shared_registry import SharedModelRegistry

        SharedModelRegistry.get_instance().unload_all_models()
    except Exception as e:
        if log_unload_error:
            logger.warning(
                f"Failed to unload in-memory model instances during deletion: {e}",
                exc_info=True,
            )

    dir_existed = os.path.exists(resolved_dir)
    removed_files, freed_bytes = _delete_tracked_model_files(resolved_dir)

    try:
        from app.core.db import Database

        Database.scrub_all_vectors()
    except (RuntimeError, OSError, AttributeError) as e:
        logger.debug(
            f"Failed to scrub database vectors during model bundle deletion: {e}",
            exc_info=True,
        )

    with _VERIFICATION_CACHE_LOCK:
        _VERIFICATION_CACHE.pop(resolved_dir, None)

    with manager._manager_lock:
        manager.cancel_event.clear()
        manager._transition_to_locked(DownloadState.IDLE)
        manager.state["progress"] = 0.0
        manager.state["status_text"] = "Model deleted."
        manager.state["success"] = False
        manager.state["error"] = None
        manager.state["is_downloading"] = False

    return {
        "model_dir": resolved_dir,
        "removed": bool(removed_files) or not dir_existed,
        "removed_files": sorted(removed_files),
        "freed_bytes": freed_bytes,
    }


def remove_local_model_bundle(model_dir: str | None = None) -> dict[str, Any]:
    """Unload in-memory AI models and remove tracked local model files safely.

    Only tracked ONNX bundle filenames and ``.tmp`` files are removed; untracked files
    are preserved. Refuses deletion of read-only packaged or offline bundle directories.

    Parameters
    ----------
    model_dir : str | None, optional
        Target model directory to remove tracked files from. Defaults to ``resolve_default_model_dir()``.

    Returns
    -------
    dict[str, Any]
        Dictionary containing ``model_dir``, ``removed``, ``removed_files``, and ``freed_bytes``.
    """
    resolved_dir = os.path.abspath(model_dir or resolve_default_model_dir())
    dm = DownloadManager.get_instance()
    return _delete_local_model_bundle_sync(
        dm,
        resolved_dir,
        readonly_error_cls=DownloadError,
        log_unload_error=False,
    )


def is_llama_cpp_available() -> bool:
    """Return True when ``llama_cpp`` (``llama-cpp-python``) is importable.

    Probes ``llama_cpp`` lazily inside the function body and caches lookup
    results by ``(module_name, tuple(sys.path), id(importlib.util.find_spec))`` so TUI
    modals and CLI status checks never import optional ML packages at module
    import time.

    Returns
    -------
    bool
        True when ``llama_cpp`` is available for local GGUF inference.
    """
    return _is_optional_runtime_available("llama_cpp")


def find_first_gguf_file(model_path: str | None) -> str | None:
    """Locate a ``.gguf`` model file from a direct file path or directory tree.

    Parameters
    ----------
    model_path : str | None
        Path to either a ``.gguf`` file or a directory containing ``.gguf`` weights.

    Returns
    -------
    str | None
        Absolute path to the first ``.gguf`` file found, or ``None``.
    """
    if not model_path or not os.path.exists(model_path):
        return None
    if os.path.isfile(model_path):
        return (
            os.path.abspath(model_path)
            if model_path.lower().endswith(".gguf")
            else None
        )
    if os.path.isdir(model_path):
        for root, dirs, files in os.walk(model_path):
            dirs.sort()
            for fname in sorted(files):
                if fname.lower().endswith(".gguf"):
                    return os.path.abspath(os.path.join(root, fname))
    return None


def validate_gguf_file(file_path: str | None) -> tuple[bool, str]:
    """Validate that ``file_path`` is a readable ``.gguf`` binary with a valid GGUF header.

    Checks the 24-byte GGUF preamble (4-byte ``GGUF`` ASCII magic, 4-byte uint32
    format version in ``1..10``, 8-byte tensor count, and 8-byte metadata KV count)
    without comparing against pinned remote SHA-256 digests.

    Parameters
    ----------
    file_path : str | None
        Filesystem path to inspect.

    Returns
    -------
    tuple[bool, str]
        ``(is_valid, detail_message)``.
    """
    import struct

    if not file_path:
        return False, "No .gguf file configured."
    if not file_path.lower().endswith(".gguf"):
        return False, f"File does not have a .gguf extension: '{file_path}'."
    if not os.path.isfile(file_path):
        return False, f"GGUF file not found on disk: '{file_path}'."
    try:
        size_bytes = os.path.getsize(file_path)
        if size_bytes < 24:
            return (
                False,
                f"Invalid GGUF file '{os.path.basename(file_path)}' (truncated header: {size_bytes} bytes).",
            )
        with open(file_path, "rb") as fh:
            header = fh.read(24)
    except OSError as exc:
        return False, f"Cannot read GGUF file '{file_path}': {exc}"

    if len(header) < 24 or header[:4] != b"GGUF":
        return (
            False,
            f"Invalid GGUF magic header in '{os.path.basename(file_path)}' (expected 'GGUF').",
        )
    (version,) = struct.unpack("<I", header[4:8])
    if version < 1 or version > 10:
        return (
            False,
            f"Unsupported GGUF format version {version} in '{os.path.basename(file_path)}'.",
        )
    return True, f"Valid GGUF v{version} weights ({os.path.basename(file_path)})."


def inspect_generative_runtime_state(
    model_path: str | None = None,
    settings: Any = None,
) -> dict[str, Any]:
    """Inspect local GGUF generative folder-naming readiness and ``llama_cpp`` availability.

    Custom paths supplied via persisted ``Settings.GENERATIVE_MODEL_PATH`` or
    ``GENERATIVE_NAMING_PATH`` (file or directory) are validated structurally via
    :func:`validate_gguf_file` without failing against pinned
    ``HASHES["generative_naming"]`` digests. Managed bundle directories also
    verify ``SharedModelRegistry.verify_integrity("generative_naming", ...)``.

    Parameters
    ----------
    model_path : str | None, optional
        Explicit generative model path override. When omitted, resolves
        ``settings.GENERATIVE_MODEL_PATH`` followed by ``GENERATIVE_NAMING_PATH``
        and local/user ``generative_naming`` directories.
    settings : Any, optional
        Optional active ``AppSettings`` instance providing ``GENERATIVE_MODEL_PATH``.

    Returns
    -------
    dict[str, Any]
        Structured readiness report with ``ready``, ``status``, ``gguf_valid``,
        ``llama_cpp_available``, ``is_custom_path``, ``source``, ``model_path``,
        ``configured_path``, ``gguf_file``, ``size_bytes``, ``recovery_action``,
        and ``detail``.
    """
    from app.core.path_utils import get_base_path, get_meipass_dir
    from app.core.shared_registry import SharedModelRegistry

    llama_available = is_llama_cpp_available()
    raw_settings_gen = (
        getattr(settings, "GENERATIVE_MODEL_PATH", "") if settings is not None else ""
    )
    settings_gen_raw = (
        raw_settings_gen.strip() if isinstance(raw_settings_gen, str) else ""
    )
    env_gen_raw = (os.environ.get("GENERATIVE_NAMING_PATH") or "").strip()

    is_custom = False
    source = "unconfigured"
    resolved_path: str | None = None

    if model_path:
        resolved_path = os.path.abspath(os.path.expanduser(model_path))
        if settings_gen_raw and resolved_path == os.path.abspath(
            os.path.expanduser(settings_gen_raw)
        ):
            is_custom = True
            source = "settings"
        elif env_gen_raw and resolved_path == os.path.abspath(
            os.path.expanduser(env_gen_raw)
        ):
            is_custom = True
            source = "custom_env"
        elif os.path.isfile(resolved_path) and resolved_path.lower().endswith(".gguf"):
            is_custom = True
            source = "custom_file"
        else:
            source = "managed_bundle"
    elif settings_gen_raw:
        resolved_path = os.path.abspath(os.path.expanduser(settings_gen_raw))
        is_custom = True
        source = "settings"
    elif env_gen_raw:
        resolved_path = os.path.abspath(os.path.expanduser(env_gen_raw))
        is_custom = True
        source = "custom_env"
    else:
        candidates: list[str] = []
        meipass = get_meipass_dir()
        if meipass:
            candidates.append(
                os.path.join(meipass, "offline_bundle", "generative_naming")
            )
        base_path = get_base_path(__file__)
        candidates.append(
            os.path.join(base_path, "offline_bundle", "generative_naming")
        )
        try:
            from app.config import get_app_dir

            app_dir = get_app_dir()
            candidates.append(str(app_dir / "generative_naming"))
            default_gen_dir = str(app_dir / "models" / "generative_naming")
            candidates.append(default_gen_dir)
        except (OSError, ValueError, RuntimeError):
            default_gen_dir = os.path.expanduser(
                "~/.smart-autosorter/models/generative_naming"
            )
            candidates.append(default_gen_dir)

        for cand in candidates:
            if cand and os.path.exists(cand):
                resolved_path = os.path.abspath(cand)
                source = "managed_bundle"
                break
        if resolved_path is None:
            resolved_path = os.path.abspath(default_gen_dir)

    gguf_file: str | None = None
    size_bytes = 0
    gguf_valid = False
    status = "NOT_CONFIGURED"
    recovery_action: str | None = "CONFIGURE_GENERATIVE_MODEL"
    source_label = (
        "GENERATIVE_MODEL_PATH" if source == "settings" else "GENERATIVE_NAMING_PATH"
    )
    detail = (
        "Not configured. Configure a local .gguf path in Model Manager "
        "(or set GENERATIVE_NAMING_PATH=/path/to/model.gguf) "
        "and install 'smart-autosorter[ml]'."
    )

    if not resolved_path or not os.path.exists(resolved_path):
        if is_custom:
            detail = (
                f"{source_label} does not exist: '{resolved_path}'. "
                f"Point {source_label} to a valid local .gguf file or directory "
                "and install 'smart-autosorter[ml]'."
            )
    else:
        gguf_file = find_first_gguf_file(resolved_path)
        if not gguf_file:
            detail = (
                f"No .gguf weights found in '{resolved_path}'. "
                f"Set {source_label} (or GENERATIVE_NAMING_PATH) to a valid local .gguf file or directory "
                "and install 'smart-autosorter[ml]'."
            )
        else:
            with contextlib.suppress(OSError):
                size_bytes = int(os.path.getsize(gguf_file))
            header_ok, header_detail = validate_gguf_file(gguf_file)
            if not header_ok:
                status = "INVALID_WEIGHTS"
                detail = (
                    f"{header_detail} Supply valid .gguf weights via "
                    f"{source_label} (or GENERATIVE_NAMING_PATH) and install 'smart-autosorter[ml]'."
                )
            elif not is_custom:
                bundle_dir = (
                    resolved_path
                    if os.path.isdir(resolved_path)
                    else os.path.dirname(resolved_path)
                )
                try:
                    SharedModelRegistry.get_instance().verify_integrity(
                        "generative_naming", bundle_dir
                    )
                    gguf_valid = True
                    detail = header_detail
                except (ModelVerificationError, OSError, ValueError) as exc:
                    status = "INVALID_WEIGHTS"
                    detail = (
                        f"Generative bundle verification failed: {exc}. "
                        "Supply valid local .gguf weights via GENERATIVE_MODEL_PATH or GENERATIVE_NAMING_PATH."
                    )
            else:
                gguf_valid = True
                detail = header_detail

    if gguf_valid and llama_available:
        ready = True
        status = "READY"
        recovery_action = None
        detail = (
            f"Ready — {os.path.basename(gguf_file or resolved_path or 'model.gguf')} "
            "verified and llama-cpp-python available."
        )
    elif gguf_valid and not llama_available:
        from app.core.model_registry import get_ml_extra_install_hint

        ready = False
        status = "MISSING_ML_EXTRA"
        recovery_action = "INSTALL_ML_EXTRA"
        detail = (
            f"Local GGUF weights verified ({os.path.basename(gguf_file or 'model.gguf')}), "
            f"but llama-cpp-python is missing. Run: {get_ml_extra_install_hint()}."
        )
    else:
        ready = False

    return {
        "ready": ready,
        "status": status,
        "gguf_valid": gguf_valid,
        "llama_cpp_available": llama_available,
        "is_custom_path": is_custom,
        "source": source,
        "model_path": resolved_path,
        "configured_path": settings_gen_raw,
        "gguf_file": gguf_file,
        "size_bytes": size_bytes,
        "recovery_action": recovery_action,
        "detail": detail,
    }
