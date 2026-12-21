"""Unified Offline Model Loading and Resolution Utility.

Handles local-only path resolution fallback directories, offline-enforced
sandboxed loading, graceful failure exceptions, and Florence-2 visual
processing with coordinate/text sanitization.
"""

import contextlib
import inspect
import logging
import os
import re
import socket
import sys
from collections.abc import Callable
from typing import Any

from app.core.exceptions import (
    ArchiveCorruptionError,
    HashVerificationError,
    ModelVerificationError,
    ModelWeightsNotFoundError,
    OfflineModelLoadError,
)
from app.core.path_utils import safe_extract_path
from app.core.shared_registry import block_external_network
from app.core.text_utils import sanitize_text

logger = logging.getLogger(__name__)

LOC_BOX_PATTERN = re.compile(
    r"<loc_(\d{1,4})>\s*<loc_(\d{1,4})>\s*<loc_(\d{1,4})>\s*<loc_(\d{1,4})>"
)


class OfflineModelLoader:
    """Centralized loader utility to resolve, verify, and load models offline.

    Enforces local-only loading policies by running standard loader functions inside
    a sandboxed network context.
    """

    _registered_models: dict[str, dict[str, Any]] = {}

    @classmethod
    def register_model(
        cls, model_id: str, expected_files: list[str] | None = None
    ) -> None:
        """Register a model's expected files to enable automatic resolution and integrity verification.

        Parameters
        ----------
        model_id : str
            Unique identifier of the model (e.g., 'florence-2', 'easyocr').
        expected_files : list of str, optional
            List of files that must exist in the model directory.
        """
        cls._registered_models[model_id] = {"expected_files": expected_files or []}

    @staticmethod
    def _integrity_id(model_id: str) -> str:
        """Return the hash registry key for a model ID."""
        if model_id == "model":
            from app.core.shared_registry import SharedModelRegistry

            gen_hashes = (
                SharedModelRegistry.get_instance().get_expected_hashes(
                    "generative_naming"
                )
                or {}
            )
            if "model.onnx" in gen_hashes:
                return "generative_naming"
            return "model_download"
        return model_id

    @staticmethod
    def _deduplicate_paths(paths: list[str]) -> list[str]:
        """Return order-preserving absolute paths with duplicates removed."""
        unique_paths: list[str] = []
        for p in paths:
            normalized = os.path.abspath(p)
            if normalized not in unique_paths:
                unique_paths.append(normalized)
        return unique_paths

    @classmethod
    def _verify_pinned_hashes(
        cls, model_id: str, model_path: str, *, log_failures: bool = False
    ) -> bool:
        """Verify ``model_path`` against pinned SHA-256 digests in SharedModelRegistry."""
        from app.core.shared_registry import SharedModelRegistry

        registry = SharedModelRegistry.get_instance()
        integrity_id = cls._integrity_id(model_id)
        if not registry.get_expected_hashes(integrity_id):
            if log_failures:
                logger.error(
                    f"Refusing model folder '{model_path}' for '{model_id}': "
                    "no registered hashes to verify it against."
                )
            return False
        try:
            registry.verify_integrity(integrity_id, model_path)
        except (HashVerificationError, OSError) as e:
            if log_failures:
                logger.error(
                    f"Refusing model folder '{model_path}' for '{model_id}': {e}"
                )
            return False
        return True

    @classmethod
    def _verify_candidate(cls, model_id: str, path: str) -> bool:
        """Return True only if every registered file in `path` matches its hash.

        Folders for models with no registered hashes are refused, since there
        is nothing to verify them against.
        """
        return cls._verify_pinned_hashes(model_id, path, log_failures=True)

    @classmethod
    def _local_files_match_pinned_hashes(cls, model_id: str, model_path: str) -> bool:
        """Return True when every registered file for `model_id` matches its pinned SHA-256 digest."""
        if not model_path or not os.path.isdir(model_path):
            return False
        return cls._verify_pinned_hashes(model_id, model_path, log_failures=False)

    @classmethod
    def _find_existing_sidecar_zip(cls) -> str | None:
        """Return the first existing sidecar model archive file, or None."""
        for cand in cls._find_sidecar_zip_candidates():
            if os.path.exists(cand) and os.path.isfile(cand):
                return cand
        return None

    @classmethod
    def _compute_advisory_file_hash(cls, model_path: str) -> str | None:
        """Return a cached SHA-256 digest of the primary weight file for advisory checks."""
        from app.core.shared_registry import SharedModelRegistry

        registry = SharedModelRegistry.get_instance()
        if os.path.isdir(model_path):
            for cand in ("model.onnx", "model.safetensors", "pytorch_model.bin"):
                cand_p = os.path.join(model_path, cand)
                if os.path.isfile(cand_p):
                    try:
                        return registry._get_cached_file_hash(cand_p)
                    except Exception:
                        logger.warning(
                            f"Could not hash model file '{cand_p}' for advisory check",
                            exc_info=True,
                        )
        elif os.path.isfile(model_path):
            try:
                return registry._get_cached_file_hash(model_path)
            except Exception:
                logger.warning(
                    f"Could not hash model file '{model_path}' for advisory check",
                    exc_info=True,
                )
        return None

    @classmethod
    def _find_sidecar_zip_candidates(cls) -> list[str]:
        """Find potential filesystem paths where smart-autosorter-models.zip may reside."""
        candidates = []

        # Environment variables
        for env_key in ("SMART_AUTOSORTER_MODELS_ZIP", "MODELS_ZIP_PATH"):
            p = os.environ.get(env_key)
            if p:
                candidates.append(p)

        from app.core.path_utils import get_base_path, get_meipass_dir, is_packaged

        if is_packaged() and hasattr(sys, "executable"):
            exe_dir = os.path.dirname(sys.executable)
            candidates.append(os.path.join(exe_dir, "smart-autosorter-models.zip"))

        mei_dir = get_meipass_dir()
        if mei_dir:
            candidates.append(os.path.join(mei_dir, "smart-autosorter-models.zip"))

        # The working directory is deliberately not searched: it is often a
        # folder of untrusted files (Downloads) that this app is sorting.

        # An unresolvable base path (e.g. deleted cwd) just drops these candidates.
        with contextlib.suppress(OSError):
            base_dir = get_base_path()
            candidates.append(os.path.join(base_dir, "smart-autosorter-models.zip"))
            candidates.append(
                os.path.join(base_dir, "dist", "smart-autosorter-models.zip")
            )

        try:
            from app.config import get_app_dir

            candidates.append(str(get_app_dir() / "smart-autosorter-models.zip"))
        except (OSError, ValueError, RuntimeError):
            pass

        candidates.append(
            os.path.expanduser("~/.smart-autosorter/smart-autosorter-models.zip")
        )
        candidates.append(
            os.path.expanduser(
                "~/.smart-autosorter/offline_bundle/smart-autosorter-models.zip"
            )
        )

        return cls._deduplicate_paths(candidates)

    @classmethod
    def _resolve_active_settings(cls, settings: Any = None) -> Any:
        """Return explicit or active settings, failing closed to ``None`` on errors."""
        if settings is not None:
            return settings
        try:
            from app.core.shared_registry import SharedModelRegistry

            return SharedModelRegistry.get_instance()._resolve_settings(None)
        except (ImportError, OSError, RuntimeError, ValueError, AttributeError):
            return None

    @classmethod
    def hydrate_sidecar_models(
        cls,
        sidecar_zip_path: str | None = None,
        target_dir: str | None = None,
        progress_callback: Callable[..., Any] | None = None,
        settings: Any = None,
    ) -> bool:
        """Extract and verify sidecar model weights archive into local user profile directory.

        Parameters
        ----------
        sidecar_zip_path : str, optional
            Path to the ``smart-autosorter-models.zip`` or ``offline_bundle.zip`` archive.
        target_dir : str, optional
            Destination extraction directory (defaults to ``get_app_dir()`` so verified
            ONNX weights hydrate into ``get_app_dir() / "model"``).
        progress_callback : Callable, optional
            Callback for reporting hydration progress and status updates.
        settings : Any, optional
            Active ``AppSettings`` instance used to enforce fail-closed AI consent.
            Falls back to the active registry/default settings when omitted.

        Returns
        -------
        bool
            True if hydration and hash verification succeeded.
        """
        from app.core.consent import is_ai_consent_granted
        from app.core.progress import emit_progress

        active_settings = cls._resolve_active_settings(settings)
        if not is_ai_consent_granted(active_settings):
            raise OfflineModelLoadError(
                "Offline sidecar model hydration blocked: AI consent is not granted. "
                "Pass --accept-ai-consent or enable AI consent in settings first."
            )

        if target_dir is None:
            try:
                from app.config import get_app_dir

                target_dir = str(get_app_dir())
            except (OSError, ValueError, RuntimeError):
                target_dir = os.path.expanduser("~/.autosorter")

        target_path = os.path.abspath(target_dir)
        os.makedirs(target_path, exist_ok=True)

        if sidecar_zip_path is None or not os.path.exists(sidecar_zip_path):
            found_zip = cls._find_existing_sidecar_zip()
            if not found_zip:
                logger.error(
                    "No sidecar model archive (smart-autosorter-models.zip) found for hydration."
                )
                return False
            sidecar_zip_path = found_zip

        emit_progress(
            progress_callback,
            progress=0.1,
            stage="Verifying sidecar model package...",
        )

        # Extract into a sibling staging folder and only move verified models
        # into place, so weights that fail verification are never resolvable.
        import shutil
        import tempfile

        staging_path = tempfile.mkdtemp(
            prefix=".hydrate-", dir=os.path.dirname(target_path)
        )
        try:
            cls._extract_and_verify(sidecar_zip_path, staging_path, progress_callback)
            staged_items = [
                item
                for item in os.listdir(staging_path)
                if os.path.isdir(os.path.join(staging_path, item))
            ]
            # If caller explicitly targeted a ".../model" directory and archive staged "model/",
            # promote the contents directly into target_path instead of nesting "model/model/".
            if os.path.basename(target_path) == "model" and staged_items == ["model"]:
                staged_model_dir = os.path.join(staging_path, "model")
                for fname in os.listdir(staged_model_dir):
                    src_f = os.path.join(staged_model_dir, fname)
                    dst_f = os.path.join(target_path, fname)
                    if os.path.isdir(dst_f) and not os.path.islink(dst_f):
                        shutil.rmtree(dst_f)
                    elif os.path.lexists(dst_f):
                        os.remove(dst_f)
                    os.replace(src_f, dst_f)
            else:
                for item in staged_items:
                    src_dir = os.path.join(staging_path, item)
                    dest = os.path.join(target_path, item)
                    if os.path.isdir(dest) and not os.path.islink(dest):
                        # Preserve any untracked files inside existing destination directory
                        for fname in os.listdir(src_dir):
                            src_f = os.path.join(src_dir, fname)
                            dst_f = os.path.join(dest, fname)
                            if os.path.isdir(dst_f) and not os.path.islink(dst_f):
                                shutil.rmtree(dst_f)
                            elif os.path.lexists(dst_f):
                                os.remove(dst_f)
                            os.replace(src_f, dst_f)
                    else:
                        if os.path.lexists(dest):
                            os.remove(dest)
                        os.replace(src_dir, dest)

            # Invalidate downloader verification cache so runtime status immediately reflects hydrated weights
            with contextlib.suppress(ImportError, AttributeError, RuntimeError):
                from app.core.downloader import (
                    _VERIFICATION_CACHE,
                    _VERIFICATION_CACHE_LOCK,
                )

                with _VERIFICATION_CACHE_LOCK:
                    _VERIFICATION_CACHE.clear()
        finally:
            shutil.rmtree(staging_path, ignore_errors=True)

        emit_progress(
            progress_callback,
            progress=1.0,
            stage="Sidecar model hydration complete.",
        )

        return True

    @classmethod
    def _extract_and_verify(
        cls,
        sidecar_zip_path: str,
        target_path: str,
        progress_callback: Callable[..., Any] | None = None,
    ) -> None:
        """Extract the sidecar archive into `target_path` and verify every model in it."""
        import zipfile

        from app.core.progress import emit_progress
        from app.core.shared_registry import SharedModelRegistry

        _non_model_top_dirs = {"wheels", "__macosx"}
        _non_model_root_files = {"requirements.txt", "app_wheel.txt"}

        try:
            with zipfile.ZipFile(sidecar_zip_path, "r") as zip_file:
                file_list = [f for f in zip_file.infolist() if not f.is_dir()]
                total_files = len(file_list)

                # Detect whether archive has flat ONNX bundle files directly at root
                root_filenames = {
                    f.filename.replace("\\", "/").lstrip("/")
                    for f in file_list
                    if "/" not in f.filename.replace("\\", "/").strip("/")
                }
                is_flat_onnx_archive = "model.onnx" in root_filenames

                for idx, zip_info in enumerate(file_list):
                    raw_name = zip_info.filename.replace("\\", "/")
                    # Validate original path against traversal before any remapping
                    safe_extract_path(target_path, zip_info.filename)

                    rel_name = raw_name.lstrip("/").removeprefix("offline_bundle/")
                    if not rel_name:
                        continue

                    top_segment = rel_name.split("/", 1)[0]
                    if top_segment.lower() in _non_model_top_dirs:
                        continue
                    if "/" not in rel_name:
                        if rel_name.lower() in _non_model_root_files:
                            continue
                        if is_flat_onnx_archive:
                            rel_name = f"model/{rel_name}"

                    dest_path = safe_extract_path(target_path, rel_name)
                    os.makedirs(os.path.dirname(dest_path), exist_ok=True)
                    with (
                        zip_file.open(zip_info, "r") as src_f,
                        open(dest_path, "wb") as dst_f,
                    ):
                        while True:
                            chunk = src_f.read(65536)
                            if not chunk:
                                break
                            dst_f.write(chunk)

                    current_progress = 0.1 + (0.6 * ((idx + 1) / max(total_files, 1)))
                    emit_progress(
                        progress_callback,
                        progress=current_progress,
                        stage=f"Hydrating sidecar model weights ({idx + 1}/{total_files})...",
                    )
        except Exception as e:
            logger.error(
                f"Failed to extract sidecar model zip archive '{sidecar_zip_path}': {e}"
            )
            SharedModelRegistry.get_instance().record_model_health(
                "sidecar_archive",
                status="FAILED",
                failure_reason=f"Corrupted sidecar model archive '{sidecar_zip_path}': {e}",
                suggested_recovery_action="RE_DOWNLOAD_MODEL",
            )
            SharedModelRegistry.get_instance().record_model_health(
                "sidecar_bundle",
                status="FAILED",
                failure_reason=f"Corrupted sidecar model archive '{sidecar_zip_path}': {e}",
                suggested_recovery_action="RE_DOWNLOAD_MODEL",
            )
            raise ArchiveCorruptionError(
                f"Failed to extract sidecar model package '{sidecar_zip_path}': {e}"
            ) from e

        emit_progress(
            progress_callback,
            progress=0.8,
            stage="Verifying model cryptographic SHA-256 hashes...",
        )

        registry = SharedModelRegistry.get_instance()
        verified_any = False
        try:
            for item in os.listdir(target_path):
                subpath = os.path.join(target_path, item)
                if os.path.isdir(subpath):
                    registry.verify_integrity(cls._integrity_id(item), subpath)
                    verified_any = True
            if not verified_any:
                raise HashVerificationError(
                    "Sidecar archive did not contain any verifiable model directories."
                )
        except HashVerificationError:
            raise
        except Exception as err:
            logger.error(
                f"Cryptographic hash verification failed after hydration: {err}"
            )
            registry.record_model_health(
                "sidecar_archive",
                status="FAILED",
                failure_reason=f"Hydrated sidecar weights failed integrity check: {err}",
                suggested_recovery_action="RE_DOWNLOAD_MODEL",
            )
            raise HashVerificationError(
                f"Hydrated sidecar weights failed integrity check: {err}"
            ) from err

    @classmethod
    def resolve_model_path(
        cls,
        model_id: str,
        progress_callback: Callable[..., Any] | None = None,
        settings: Any = None,
    ) -> str:
        """Resolve the local path of a model by checking pre-defined fallback search directories.

        Parameters
        ----------
        model_id : str
            The model ID to locate.
        progress_callback : Callable, optional
            Optional callback to report hydration/verification progress.
        settings : Any, optional
            Active ``AppSettings`` instance used to guard dynamic sidecar hydration.
            Falls back to the active registry/default settings when omitted.

        Returns
        -------
        str
            The absolute resolved path of the model.

        Raises
        ------
        ModelWeightsNotFoundError
            If the model cannot be resolved in any search paths.
        """
        folder_name = (
            "model" if model_id in ("generative_naming", "model") else model_id
        )
        searched_paths = []

        # Precedence 1: Environment variable custom path
        env_var_name = f"{model_id.upper().replace('-', '_')}_PATH"
        env_path = os.environ.get(env_var_name)
        if not env_path and folder_name != model_id:
            env_var_name_alt = f"{folder_name.upper().replace('-', '_')}_PATH"
            env_path = os.environ.get(env_var_name_alt)
        if env_path:
            searched_paths.append(env_path)

        # Precedence 2: PyInstaller temporary execution directory
        from app.core.path_utils import get_meipass_dir

        mei_dir = get_meipass_dir()
        if mei_dir:
            meipass_path = os.path.join(mei_dir, "offline_bundle", folder_name)
            searched_paths.append(meipass_path)

        # Precedence 3: The app's own install or checkout directory (never the
        # working directory, which may hold untrusted files)
        try:
            from app.core.path_utils import get_base_path

            base_dir = get_base_path()
            workspace_base_path = os.path.join(base_dir, "offline_bundle", folder_name)
            if workspace_base_path not in searched_paths:
                searched_paths.append(workspace_base_path)
        except OSError as e:
            logger.debug(f"Could not resolve base path for model '{model_id}': {e}")

        # Precedence 4: Canonical user app model directory
        try:
            from app.config import get_app_dir

            canonical_user_path = str(get_app_dir() / folder_name)
            searched_paths.append(canonical_user_path)
        except (OSError, ValueError, RuntimeError):
            pass

        # Precedence 5: Legacy user home directory fallback
        home_path = os.path.expanduser(
            f"~/.smart-autosorter/offline_bundle/{folder_name}"
        )
        searched_paths.append(home_path)

        # Helper to test path existence
        def check_paths(paths: list[str]) -> str | None:
            for path in cls._deduplicate_paths(paths):
                if os.path.exists(path) and os.path.isdir(path):
                    meta = cls._registered_models.get(model_id, {})
                    expected_files = meta.get("expected_files", [])

                    if expected_files:
                        present = all(
                            os.path.exists(os.path.join(path, f))
                            for f in expected_files
                        )
                    else:
                        try:
                            present = bool(os.listdir(path))
                        except OSError as e:
                            logger.debug(f"Could not list directory '{path}': {e}")
                            present = False
                    if present and cls._verify_candidate(model_id, path):
                        return path
            return None

        found_path = check_paths(searched_paths)
        if found_path:
            return found_path

        # If model weights missing from all searched locations, attempt dynamic sidecar hydration
        found_zip = cls._find_existing_sidecar_zip()

        if found_zip:
            from app.core.consent import is_ai_consent_granted

            active_settings = cls._resolve_active_settings(settings)
            if not is_ai_consent_granted(active_settings):
                logger.warning(
                    "Skipping dynamic sidecar model hydration for '%s': AI consent is not granted.",
                    model_id,
                )
            else:
                logger.info(
                    f"Sidecar package detected at '{found_zip}'. Hydrating model weights..."
                )
                try:
                    hydrated = cls.hydrate_sidecar_models(
                        sidecar_zip_path=found_zip,
                        progress_callback=progress_callback,
                        settings=active_settings,
                    )
                    if hydrated:
                        found_path = check_paths(searched_paths)
                        if found_path:
                            return found_path
                except Exception as e:
                    logger.error(f"Sidecar model hydration failed: {e}", exc_info=True)

        raise ModelWeightsNotFoundError(
            model_id, cls._deduplicate_paths(searched_paths)
        )

    @classmethod
    def load_model(
        cls, model_id: str, loader_fn: Callable[..., Any], *args: Any, **kwargs: Any
    ) -> Any:
        """Execute the loading callable within the restricted network sandbox.

        Automatically injects `local_files_only=True` and enforces `trust_remote_code=False`.

        Parameters
        ----------
        model_id : str
            The model ID to load.
        loader_fn : Callable
            The loader function that performs model initialization.
        *args : tuple
            Positional arguments for the loader function.
        **kwargs : dict
            Keyword arguments for the loader function.

        Returns
        -------
        Any
            The initialized model or pipeline object.

        Raises
        ------
        OfflineModelLoadError
            If loading fails due to network sandboxing or errors during initialization,
            or if trust_remote_code=True is requested.
        """
        # Reject attempts to enable trust_remote_code
        if kwargs.get("trust_remote_code"):
            raise OfflineModelLoadError(
                f"Execution of remote code (trust_remote_code=True) is strictly prohibited for model '{model_id}'."
            )

        progress_callback = kwargs.pop("progress_callback", None)

        # 1. Resolve path first
        try:
            model_path = cls.resolve_model_path(
                model_id, progress_callback=progress_callback
            )
        except ModelWeightsNotFoundError as e:
            logger.error(f"Failed to resolve path for offline model '{model_id}': {e}")
            raise

        # 2. Automatically inject local_files_only=True and trust_remote_code=False if applicable
        sig = inspect.signature(loader_fn)
        has_kwargs = any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
        )
        if "trust_remote_code" in sig.parameters or has_kwargs:
            kwargs["trust_remote_code"] = False
        if "local_files_only" in sig.parameters or has_kwargs:
            kwargs["local_files_only"] = True

        # 3. Supply model_path as first positional argument if none given
        if not args:
            args = (model_path,)

        # 4. Verify advisory status for target model files before loading model weights into memory
        from app.core.security_advisory import SecurityAdvisoryClient

        advisory_client = SecurityAdvisoryClient.get_instance()
        file_hash = cls._compute_advisory_file_hash(model_path)

        cached_advisory = advisory_client.get_cached_advisory(
            model_id, file_hash
        ) or advisory_client.get_cached_advisory(model_id, None)
        if cached_advisory is not None and cached_advisory.has_advisory:
            details_msg = (
                f"Active security advisory '{cached_advisory.advisory_id or 'FLAGGED'}' "
                f"detected for asset '{model_id}' (severity: {cached_advisory.severity or 'CRITICAL'}): "
                f"{cached_advisory.details or 'Security alert issued.'}"
            )
            logger.critical(
                f"Security advisory flag blocked offline model loading for '{model_id}': {details_msg}"
            )
            raise ModelVerificationError(details_msg)

        if not cls._local_files_match_pinned_hashes(model_id, model_path):
            try:
                advisory_client.check_advisory(
                    repo_id=model_id,
                    file_hash=file_hash,
                )
            except ModelVerificationError as adv_err:
                logger.critical(
                    f"Security advisory flag blocked offline model loading for '{model_id}': {adv_err}"
                )
                raise

        # 5. Enforce sandboxed loading
        try:
            with block_external_network(reason=f"loading offline model {model_id}"):
                return loader_fn(*args, **kwargs)
        except (PermissionError, socket.gaierror) as e:
            logger.critical(
                f"Network request blocked during sandboxed loading of model '{model_id}': {e}"
            )
            raise OfflineModelLoadError(
                f"Model loading for '{model_id}' failed due to prohibited network access. "
                f"Verify that all model configuration and weight files are present locally in '{model_path}'."
            ) from e
        except Exception as e:
            logger.error(f"Error loading model '{model_id}' from '{model_path}': {e}")
            if not isinstance(e, OfflineModelLoadError):
                raise OfflineModelLoadError(
                    f"Failed to load offline model '{model_id}' from '{model_path}': {e}"
                ) from e
            raise


class Florence2VisualProcessor:
    """Local visual analysis processor wrapper for the Florence-2 model.

    Provides end-to-end local inference, robust coordinate extraction, and
    text sanitization.
    """

    def __init__(self, model_id: str = "florence-2"):
        self.model_id = model_id
        self.model: Any = None
        self.processor: Any = None
        self._model_path: str | None = None

    def load(self) -> None:
        """Load the Florence-2 model and processor safely offline.

        Raises
        ------
        OfflineModelLoadError
            If loading weights, configuration, or processor fails.
        """
        if self.model is not None and self.processor is not None:
            return

        # Register Florence-2 standard configuration files and model weights
        OfflineModelLoader.register_model(
            self.model_id,
            ["config.json", "model.safetensors"],
        )

        try:
            self._model_path = OfflineModelLoader.resolve_model_path(self.model_id)
        except ModelWeightsNotFoundError as e:
            logger.error(f"Florence-2 resolution failed: {e}")
            raise

        # Enforce pre-execution cryptographic integrity check before code execution or model loading
        from app.core.shared_registry import SharedModelRegistry

        try:
            SharedModelRegistry.get_instance().verify_integrity(
                self.model_id, self._model_path
            )
        except Exception as e:
            logger.error(
                f"Florence-2 integrity check failed for '{self.model_id}': {e}"
            )
            if not isinstance(e, OfflineModelLoadError):
                raise OfflineModelLoadError(
                    f"Florence-2 model load failed: Integrity check failed for '{self.model_id}': {e}"
                ) from e
            raise

        def load_florence_model(path: str, **kwargs: Any) -> Any:
            import torch
            from transformers import (
                AutoModelForCausalLM,
                Florence2ForConditionalGeneration,
            )

            from app.core.shared_registry import SharedModelRegistry

            # Limit torch threads to configured limit
            try:
                limit = SharedModelRegistry.get_instance().get_thread_limit()
                torch.set_num_threads(limit)
            except Exception:
                logger.debug("Could not apply torch thread limit", exc_info=True)

            kwargs["trust_remote_code"] = False
            try:
                return Florence2ForConditionalGeneration.from_pretrained(path, **kwargs)
            except Exception:
                logger.debug(
                    "Florence2ForConditionalGeneration load failed; "
                    "falling back to AutoModelForCausalLM",
                    exc_info=True,
                )
                return AutoModelForCausalLM.from_pretrained(path, **kwargs)

        def load_florence_processor(path: str, **kwargs: Any) -> Any:
            from transformers import AutoProcessor, Florence2Processor

            kwargs["trust_remote_code"] = False
            try:
                return Florence2Processor.from_pretrained(path, **kwargs)
            except Exception:
                logger.debug(
                    "Florence2Processor load failed; falling back to AutoProcessor",
                    exc_info=True,
                )
                return AutoProcessor.from_pretrained(path, **kwargs)

        try:
            self.model = OfflineModelLoader.load_model(
                self.model_id, load_florence_model
            )
            self.processor = OfflineModelLoader.load_model(
                self.model_id, load_florence_processor
            )
        except Exception as e:
            logger.error(
                f"Failed to load local Florence-2 processor/model components: {e}"
            )
            raise OfflineModelLoadError(f"Florence-2 model load failed: {e}") from e

    def unload(self) -> None:
        """Explicitly unload Florence-2 model and processor instances from memory."""
        self.model = None
        self.processor = None
        from app.core.shared_registry import SharedModelRegistry

        SharedModelRegistry.get_instance()._free_memory()

    def process_image(
        self,
        image_path: Any,
        task_prompt: str = "<OD>",
        image_size: tuple[int, int] | None = None,
    ) -> dict[str, Any]:
        """Perform visual analysis task on local image and return parsed results.

        Parameters
        ----------
        image_path : str, Path, or PIL.Image.Image
            The path to the input image or PIL Image object.
        task_prompt : str
            The prompt instructing the model (e.g., '<OD>', '<CAPTION>', '<OCR>').
        image_size : tuple of (int, int), optional
            The original size of the image as (width, height).

        Returns
        -------
        dict
            Contains parsed, cleaned coordinates and text elements.
        """
        import torch
        from PIL import Image

        self.load()

        if isinstance(image_path, Image.Image):
            image = image_path.convert("RGB")
        elif isinstance(image_path, (str, os.PathLike)):
            if not os.path.exists(image_path):
                raise FileNotFoundError(f"Visual asset file not found: {image_path}")
            image = Image.open(image_path).convert("RGB")
        else:
            raise ValueError(
                f"Invalid image type passed to process_image: {type(image_path)}"
            )

        if image_size is None:
            image_size = image.size

        # 1. Local sandboxed inference execution
        try:
            with block_external_network(
                reason=f"Florence-2 local inference ({task_prompt})"
            ):
                inputs = self.processor(
                    text=task_prompt, images=image, return_tensors="pt"
                )

                with torch.no_grad():
                    generated_ids = self.model.generate(
                        input_ids=inputs["input_ids"],
                        pixel_values=inputs["pixel_values"],
                        max_new_tokens=1024,
                        num_beams=3,
                        do_sample=False,
                    )

                generated_text = self.processor.batch_decode(
                    generated_ids, skip_special_tokens=False
                )[0]
        except Exception as e:
            logger.error(f"Inference processing failed for visual task: {e}")
            raise OfflineModelLoadError(f"Visual inference task failed: {e}") from e

        # 2. Parse and sanitize coordinate/text results
        return self.parse_and_sanitize(generated_text, image_size)

    @classmethod
    def parse_and_sanitize(
        cls, text: str, image_size: tuple[int, int]
    ) -> dict[str, Any]:
        """Parse coordinate coordinates, strip markup tags, normalize, and sanitize text.

        Parameters
        ----------
        text : str
            Raw textual output from Florence-2.
        image_size : tuple of (int, int)
            The (width, height) of the analyzed image.

        Returns
        -------
        dict
            Formatted parsed results.
        """
        width, height = image_size
        coordinates = []

        # Split output text by location box matches to isolate text labels
        matches = list(LOC_BOX_PATTERN.finditer(text))

        # We have len(matches) boxes, resulting in len(matches) + 1 textual segments.
        segments = []
        last_idx = 0
        for match in matches:
            segments.append(text[last_idx : match.start()])
            last_idx = match.end()
        segments.append(text[last_idx:])

        # Clean all segments
        clean_segs = [sanitize_text(s) for s in segments]
        used_segs = [False] * len(clean_segs)

        for i, match in enumerate(matches):
            ymin_raw, xmin_raw, ymax_raw, xmax_raw = map(int, match.groups())

            # Normalize coordinates into relative dimensions (0 to 1)
            ymin_rel = ymin_raw / 1000.0
            xmin_rel = xmin_raw / 1000.0
            ymax_rel = ymax_raw / 1000.0
            xmax_rel = xmax_raw / 1000.0

            # Scale to original image dimensions
            ymin_scaled = ymin_rel * height
            xmin_scaled = xmin_rel * width
            ymax_scaled = ymax_rel * height
            xmax_scaled = xmax_rel * width

            # Heuristically associate label from adjacent segments
            label = ""
            # Try preceding segment first if not empty, not already used, and doesn't end with a colon
            if (
                i < len(clean_segs)
                and clean_segs[i]
                and not clean_segs[i].endswith(":")
                and not used_segs[i]
            ):
                label = clean_segs[i]
                used_segs[i] = True
            # Otherwise try succeeding segment
            elif i + 1 < len(clean_segs) and clean_segs[i + 1] and not used_segs[i + 1]:
                label = clean_segs[i + 1]
                used_segs[i + 1] = True
            # Fallback to preceding even if it ends with a colon (stripping it) if we have nothing else
            elif i < len(clean_segs) and clean_segs[i] and not used_segs[i]:
                label = clean_segs[i].rstrip(":").strip()
                used_segs[i] = True
            else:
                label = "detected_object"

            coordinates.append(
                {
                    "box_2d_relative": [ymin_rel, xmin_rel, ymax_rel, xmax_rel],
                    "box_2d_scaled": [
                        ymin_scaled,
                        xmin_scaled,
                        ymax_scaled,
                        xmax_scaled,
                    ],
                    "label": label,
                }
            )

        sanitized_text = sanitize_text(text)

        return {
            "raw_output": text,
            "sanitized_text": sanitized_text,
            "coordinates": coordinates,
        }
