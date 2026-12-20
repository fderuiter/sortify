"""CLI subcommand handler for local AI model status, download, verification, and removal."""

from __future__ import annotations

import argparse
import json
import logging
import sys
from typing import TYPE_CHECKING, Any

from app.cli.confirmation import add_confirmation_args, require_confirmation
from app.cli.dry_run import build_dry_run_payload
from app.cli.error_emitter import emit_cli_error
from app.cli.settings_args import (
    DAEMON_SORT_OVERRIDE_ACTIONS,
    build_global_subparser_parent,
)

if TYPE_CHECKING:
    from app.config import AppSettings

logger = logging.getLogger(__name__)

# Resolved lazily from app.core.downloader.DEFAULT_MODEL_URL during `model download`
# so parser construction does not import downloader or duplicate outbound URLs.
DEFAULT_MODEL_URL: str | None = None

_DAEMON_IPC_CONTROL_ACTIONS: frozenset[str] = frozenset(
    {
        "status",
        "stop",
        "pause",
        "resume",
        "health",
        "metrics",
        "events",
        "list",
        "watch",
        "autostart",
        "schedule",
    }
)

_LAZY_DOWNLOADER_EXPORTS: frozenset[str] = frozenset(
    {
        "is_onnxruntime_available",
        "provision_model_cli",
    }
)


def __getattr__(name: str) -> Any:
    """Lazily expose downloader attributes for backward-compatible patching."""
    if name in _LAZY_DOWNLOADER_EXPORTS:
        from app.core import downloader

        return getattr(downloader, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def _resolve_downloader_attr(name: str) -> Any:
    """Resolve a downloader callable, honoring module-level test monkeypatches."""
    override = globals().get(name)
    if override is not None:
        return override
    from app.core import downloader

    return getattr(downloader, name)


def _flag_enabled(args: argparse.Namespace, attr_name: str) -> bool:
    """Return True only when an explicit boolean CLI flag attribute is True."""
    return getattr(args, attr_name, False) is True


def add_model_provisioning_args(
    parser: argparse.ArgumentParser,
    *,
    suppress_default: bool = False,
) -> None:
    """Register ``--defer-model-download`` and ``--prefetch-without-runtime`` on CLI parsers."""
    default_val: object = argparse.SUPPRESS if suppress_default else False
    parser.add_argument(
        "--defer-model-download",
        action="store_true",
        default=default_val,
        help="Skip automatic AI model download and use local keyword/TF-IDF fallback",
    )
    parser.add_argument(
        "--prefetch-without-runtime",
        action="store_true",
        default=default_val,
        help="Allow downloading ONNX model weights even when optional 'onnxruntime' is not installed",
    )


def maybe_provision_model_for_cli_consent(
    args: argparse.Namespace, settings: AppSettings
) -> None:
    """Verify or download model weights on CLI ``--accept-ai-consent`` operational runs."""
    if not _flag_enabled(args, "accept_ai_consent"):
        return
    subcommand = getattr(args, "subcommand", None)
    if subcommand not in (None, "scan", "sort", "drop", "daemon"):
        return
    if subcommand == "daemon":
        daemon_action = str(getattr(args, "action", "") or "").strip().lower()
        if daemon_action and (
            daemon_action in _DAEMON_IPC_CONTROL_ACTIONS
            or daemon_action not in DAEMON_SORT_OVERRIDE_ACTIONS
        ):
            return
    if (
        _flag_enabled(args, "defer_model_download")
        or _flag_enabled(args, "tui")
        or _flag_enabled(args, "interactive")
    ):
        return
    if getattr(args, "_cli_consent_model_checked", False):
        return
    object.__setattr__(args, "_cli_consent_model_checked", True)

    quiet = bool(getattr(args, "quiet", False))
    prefetch_without_runtime = _flag_enabled(args, "prefetch_without_runtime")
    check_onnx = _resolve_downloader_attr("is_onnxruntime_available")
    if not check_onnx() and not prefetch_without_runtime:
        from app.core.model_registry import get_ml_extra_install_hint

        skip_msg = (
            "Warning: Skipping automatic ONNX model download because optional 'onnxruntime' "
            "is not installed. Proceeding with local keyword/TF-IDF fallback. "
            f"Run: {get_ml_extra_install_hint()} to enable semantic vectors, "
            "or pass '--prefetch-without-runtime' to pre-stage weights."
        )
        logger.warning(skip_msg)
        if not quiet:
            print(skip_msg, file=sys.stderr)
        return

    run_provision_model_cli = _resolve_downloader_attr("provision_model_cli")
    from app.core.exceptions import DownloaderError

    proxy = str(getattr(settings, "PROXY", "") or "").strip()
    try:
        run_provision_model_cli(
            proxy=proxy, quiet=quiet, stream=sys.stderr, settings=settings
        )
    except DownloaderError as exc:
        logger.warning(
            "Could not download AI model weights (%s); proceeding with local keyword/TF-IDF fallback.",
            exc,
        )
        if not quiet:
            print(
                f"Warning: Could not download AI model weights ({exc}). "
                "Proceeding with local keyword/TF-IDF fallback. "
                "Retry anytime with 'sortify model download'.",
                file=sys.stderr,
            )
    except (OSError, ValueError, RuntimeError, TypeError) as exc:
        logger.warning(
            "Model provisioning check encountered an error (%s); proceeding with local keyword/TF-IDF fallback.",
            exc,
        )
        if not quiet:
            print(
                f"Warning: Model provisioning check encountered an error ({exc}). "
                "Proceeding with local keyword/TF-IDF fallback.",
                file=sys.stderr,
            )


def register_subparser(subparsers: argparse._SubParsersAction) -> None:
    """Register the ``model`` CLI subcommand group."""
    parser_model = subparsers.add_parser(
        "model",
        parents=[build_global_subparser_parent()],
        help="Inspect, download, verify, or remove local AI model weights",
    )
    model_subparsers = parser_model.add_subparsers(
        dest="model_command", help="Model management subcommands"
    )

    def add_model_common(p: argparse.ArgumentParser) -> None:
        p.add_argument(
            "--model-dir",
            type=str,
            default=None,
            help="Explicit local model directory path override",
        )

    p_status = model_subparsers.add_parser(
        "status",
        parents=[build_global_subparser_parent()],
        help="Display AI consent state, local model bundle readiness, and verification status",
    )
    add_model_common(p_status)

    p_download = model_subparsers.add_parser(
        "download",
        parents=[build_global_subparser_parent()],
        help="Download and cryptographically verify local ONNX model weights",
    )
    add_model_common(p_download)
    p_download.add_argument(
        "--url",
        type=str,
        default=DEFAULT_MODEL_URL,
        help="HTTPS allowlisted model weights URL",
    )
    p_download.add_argument(
        "--proxy",
        type=str,
        default=None,
        help="HTTP/HTTPS proxy URL for model download transfers",
    )
    p_download.add_argument(
        "--force",
        action="store_true",
        help="Re-download model weights even if verified files already exist",
    )

    p_verify = model_subparsers.add_parser(
        "verify",
        parents=[build_global_subparser_parent()],
        help="Verify SHA-256 hashes and integrity of local model bundle files",
    )
    add_model_common(p_verify)

    p_remove = model_subparsers.add_parser(
        "remove",
        aliases=["delete"],
        parents=[build_global_subparser_parent()],
        help="Unload in-memory AI models and delete local cached model files",
    )
    add_model_common(p_remove)
    add_confirmation_args(
        p_remove,
        yes_help="Confirm deleting cached model files without prompting",
        dry_run_help="Preview local model bundle path and size without deleting files",
    )


def _persist_setting_immediately(settings: AppSettings) -> None:
    """Persist settings immediately to disk if supported."""
    timer = getattr(settings, "_save_timer", None)
    if timer is not None:
        try:
            timer.cancel()
        except (AttributeError, RuntimeError) as exc:
            logger.debug("Could not cancel settings timer: %s", exc)
    if hasattr(settings, "_save"):
        settings._save()


def handle_model_command(args: argparse.Namespace, settings: AppSettings) -> bool:
    """Execute ``model`` CLI subcommands and exit with appropriate status code."""
    action = getattr(args, "model_command", None) or "status"
    is_json = bool(getattr(args, "json", False))
    quiet = bool(getattr(args, "quiet", False))
    model_dir = getattr(args, "model_dir", None)

    if action == "status":
        from app.core.downloader import inspect_generative_runtime_state
        from app.core.model_registry import (
            inspect_easyocr_runtime_state,
            inspect_whisper_runtime_state,
        )

        get_ai_runtime_state = _resolve_downloader_attr("get_ai_runtime_state")
        runtime = get_ai_runtime_state(settings=settings, model_dir=model_dir)
        gen_runtime = inspect_generative_runtime_state(settings=settings)
        ocr_runtime = inspect_easyocr_runtime_state(settings=settings)
        whisper_runtime = inspect_whisper_runtime_state(settings=settings)
        onnx_ready = bool(runtime["onnxruntime_available"])
        onnx_capability_ready = bool(runtime["verified"] and onnx_ready)
        if onnx_capability_ready:
            onnx_cap_status = "READY"
        elif runtime["verified"] and not onnx_ready:
            onnx_cap_status = "MISSING_ML_EXTRA"
        else:
            onnx_cap_status = str(runtime["bundle_status"]).upper()

        payload = {
            "status": "ok",
            "ai_state": runtime["state"],
            "badge": runtime["badge"],
            "ai_consent_granted": getattr(settings, "AI_CONSENT_GRANTED", None),
            "verified": runtime["verified"],
            "bundle_status": runtime["bundle_status"],
            "detail": runtime["detail"],
            "model_dir": runtime["model_dir"],
            "size_bytes": runtime["size_bytes"],
            "onnxruntime_available": onnx_ready,
            "proxy_configured": bool(getattr(settings, "PROXY", "")),
            "files": runtime["files"],
            "onnx_embeddings": {
                "ready": onnx_capability_ready,
                "status": onnx_cap_status,
                "verified": bool(runtime["verified"]),
                "onnxruntime_available": onnx_ready,
                "model_dir": runtime["model_dir"],
                "size_bytes": runtime["size_bytes"],
                "detail": runtime["detail"],
            },
            "generative_naming": {
                "ready": bool(gen_runtime["ready"]),
                "status": gen_runtime["status"],
                "gguf_valid": bool(gen_runtime["gguf_valid"]),
                "llama_cpp_available": bool(gen_runtime["llama_cpp_available"]),
                "source": gen_runtime["source"],
                "model_path": gen_runtime["model_path"],
                "configured_path": gen_runtime.get("configured_path", ""),
                "gguf_file": gen_runtime["gguf_file"],
                "size_bytes": gen_runtime["size_bytes"],
                "recovery_action": gen_runtime["recovery_action"],
                "detail": gen_runtime["detail"],
            },
            "easyocr": {
                "ready": bool(ocr_runtime["ready"]),
                "status": ocr_runtime["status"],
                "package_available": bool(ocr_runtime["package_available"]),
                "weights_present": bool(ocr_runtime["weights_present"]),
                "model_dir": ocr_runtime["display_dir"],
                "configured_dir": ocr_runtime.get("configured_dir", ""),
                "source": ocr_runtime.get("source", "default"),
                "languages": ocr_runtime["languages"],
                "detail": ocr_runtime["detail"],
            },
            "whisper": {
                "ready": bool(whisper_runtime["ready"]),
                "status": whisper_runtime["status"],
                "whisper_available": bool(whisper_runtime["whisper_available"]),
                "ffmpeg_available": bool(whisper_runtime["ffmpeg_available"]),
                "whisper_path": whisper_runtime["whisper_path"],
                "configured_whisper_cmd": whisper_runtime.get(
                    "configured_whisper_cmd", ""
                ),
                "ffmpeg_path": whisper_runtime["ffmpeg_path"],
                "configured_ffmpeg_path": whisper_runtime.get(
                    "configured_ffmpeg_path", ""
                ),
                "detail": whisper_runtime["detail"],
            },
        }
        if is_json:
            print(json.dumps(payload, indent=2))
        elif not quiet:
            size_mb = runtime["size_bytes"] / (1024 * 1024)
            print(f"AI Runtime Status: {runtime['badge']} ({runtime['state']})")
            print(
                f"AI Consent Granted: {getattr(settings, 'AI_CONSENT_GRANTED', None)}"
            )
            print(f"Model Directory:   {runtime['model_dir']}")
            print(
                f"Bundle Integrity:  {runtime['bundle_status']} ({runtime['detail']})"
            )
            print(f"Size on Disk:      {size_mb:.2f} MB")
            onnx_text = (
                "Available"
                if onnx_ready
                else "Not installed — install smart-autosorter[ml] (offline TF-IDF fallback)"
            )
            print(f"ONNX Runtime:      {onnx_text}")
            onnx_row_text = (
                "Ready (semantic clustering & AI Assisted Naming)"
                if onnx_capability_ready
                else f"{onnx_cap_status} ({runtime['detail']})"
            )
            print(f"ONNX Embeddings:   {onnx_row_text}")
            llama_text = (
                "Available"
                if gen_runtime["llama_cpp_available"]
                else "Not installed — install smart-autosorter[ml]"
            )
            print(
                f"Generative GGUF:   {gen_runtime['status']} ({gen_runtime['detail']})"
            )
            print(
                f"GGUF Location:     {gen_runtime['gguf_file'] or gen_runtime['model_path']}"
            )
            print(f"llama.cpp Runtime: {llama_text}")
            print(
                f"EasyOCR (OCR):     {ocr_runtime['status']} ({ocr_runtime['detail']})"
            )
            print(
                f"Whisper (Audio):   {whisper_runtime['status']} ({whisper_runtime['detail']})"
            )
        sys.exit(0)

    if action == "download":
        from app.core.consent import is_ai_consent_granted

        if not is_ai_consent_granted(settings):
            emit_cli_error(
                "Error: Model download requires AI consent. AI consent is currently "
                "disabled or unset.",
                json_mode=is_json,
                exit_code=1,
                error_code="AI_CONSENT_REQUIRED",
                hint=(
                    "Re-run with --accept-ai-consent or enable AI consent in settings "
                    "(for example: 'sortify --accept-ai-consent' or "
                    "'sortify config --set AI_CONSENT_GRANTED true')."
                ),
            )

        explicit_proxy = getattr(args, "proxy", None)
        if explicit_proxy is not None:
            settings.PROXY = explicit_proxy.strip()
            _persist_setting_immediately(settings)
        effective_proxy = (
            explicit_proxy.strip()
            if explicit_proxy is not None
            else str(getattr(settings, "PROXY", "") or "").strip()
        )
        raw_url = getattr(args, "url", None) or DEFAULT_MODEL_URL
        if not raw_url:
            from app.core.downloader import (
                DEFAULT_MODEL_URL as _downloader_default_model_url,
            )

            raw_url = _downloader_default_model_url
        url = str(raw_url)
        force = bool(getattr(args, "force", False))
        prefetch_without_runtime = bool(
            getattr(args, "prefetch_without_runtime", False)
        )

        check_onnx = _resolve_downloader_attr("is_onnxruntime_available")
        if not check_onnx() and not prefetch_without_runtime:
            from app.core.model_registry import get_ml_extra_install_hint

            detail = (
                "Skipped ONNX model download because optional 'onnxruntime' is not installed. "
                f"Local keyword/TF-IDF fallback is active. Run: {get_ml_extra_install_hint()} "
                "to enable semantic vectors, or pass "
                "'--prefetch-without-runtime' to pre-stage weights for offline machines."
            )
            skipped_payload = {
                "status": "skipped",
                "skipped": True,
                "downloaded": False,
                "verified": False,
                "onnxruntime_available": False,
                "reason": "missing_onnxruntime",
                "detail": detail,
            }
            if is_json:
                print(json.dumps(skipped_payload, indent=2))
            elif not quiet:
                print(detail, file=sys.stderr)
            sys.exit(0)

        from app.core.exceptions import DownloaderError

        run_provision_model_cli = _resolve_downloader_attr("provision_model_cli")
        try:
            result = run_provision_model_cli(
                model_dir=model_dir,
                url=url,
                proxy=effective_proxy,
                force=force,
                quiet=quiet,
                stream=sys.stderr,
                settings=settings,
            )
        except DownloaderError as exc:
            emit_cli_error(
                f"Error: Model download failed: {exc}",
                json_mode=is_json,
                exit_code=1,
            )
        except (OSError, ValueError, RuntimeError) as exc:
            emit_cli_error(
                f"Error: Unexpected model provisioning failure: {exc}",
                json_mode=is_json,
                exit_code=1,
            )

        if is_json:
            print(json.dumps(result, indent=2))
        sys.exit(0)

    if action == "verify":
        inspect_local_model_bundle = _resolve_downloader_attr(
            "inspect_local_model_bundle"
        )
        bundle = inspect_local_model_bundle(model_dir=model_dir)
        if not bundle["verified"]:
            emit_cli_error(
                f"Error: Model verification failed ({bundle['disk_bundle_status']}): {bundle['detail']}",
                json_mode=is_json,
                exit_code=1,
            )
        payload = {
            "status": "verified",
            "verified": True,
            "bundle_status": bundle["disk_bundle_status"],
            "detail": bundle["detail"],
            "model_dir": bundle["model_dir"],
            "size_bytes": bundle["size_bytes"],
        }
        if is_json:
            print(json.dumps(payload, indent=2))
        elif not quiet:
            print(
                f"Verified local AI model bundle at '{bundle['model_dir']}': {bundle['detail']}"
            )
        sys.exit(0)

    if action in ("remove", "delete"):
        from app.core.exceptions import DownloaderError

        dry_run = bool(getattr(args, "dry_run", False))
        assume_yes = bool(getattr(args, "yes", False))

        inspect_local_model_bundle = _resolve_downloader_attr(
            "inspect_local_model_bundle"
        )
        bundle = inspect_local_model_bundle(model_dir=model_dir)
        bundle_dir = str(bundle.get("model_dir") or model_dir or "")
        size_bytes = int(bundle.get("size_bytes") or 0)
        size_mb = size_bytes / (1024 * 1024)
        bundle_status = bundle.get("disk_bundle_status") or bundle.get("bundle_status")

        if dry_run:
            payload = build_dry_run_payload(
                removed=False,
                model_dir=bundle_dir,
                size_bytes=size_bytes,
                freed_bytes=0,
                estimated_freed_bytes=size_bytes,
                bundle_status=bundle_status,
                files=bundle.get("files", {}),
            )
            if is_json:
                print(json.dumps(payload, indent=2))
            elif not quiet:
                print(
                    f"Dry-run: would remove local model files at '{bundle_dir}' "
                    f"({size_mb:.2f} MB, {size_bytes} bytes)."
                )
            sys.exit(0)

        require_confirmation(
            f"Remove local model files at '{bundle_dir}' ({size_mb:.2f} MB)? [y/N]: ",
            args=args,
            settings=settings,
            confirmed=assume_yes,
            is_json=is_json,
            non_interactive_message=(
                f"Removing local model bundle at '{bundle_dir}' ({size_mb:.2f} MB) "
                "requires confirmation in non-interactive mode."
            ),
            hint="Re-run with --yes (-y) to confirm, or --dry-run to preview.",
            cancel_message="Model removal cancelled.",
            preview_lines=[
                f"Model bundle directory: {bundle_dir}",
                f"Estimated size: {size_mb:.2f} MB ({size_bytes} bytes)",
            ],
            quiet=quiet,
            extra={"model_dir": bundle_dir, "size_bytes": size_bytes},
        )

        remove_local_model_bundle = _resolve_downloader_attr(
            "remove_local_model_bundle"
        )
        try:
            removed = remove_local_model_bundle(model_dir=model_dir)
        except (DownloaderError, PermissionError) as exc:
            emit_cli_error(
                f"Error: Cannot remove model bundle: {exc}",
                json_mode=is_json,
                exit_code=1,
            )
        try:
            from app.core.db import Database

            Database.scrub_all_vectors()
        except (RuntimeError, OSError, AttributeError):
            pass
        payload = {
            "status": "removed",
            **removed,
        }
        if is_json:
            print(json.dumps(payload, indent=2))
        elif not quiet:
            freed_mb = removed["freed_bytes"] / (1024 * 1024)
            print(
                f"Removed local model files from '{removed['model_dir']}' ({freed_mb:.2f} MB freed)."
            )
        sys.exit(0)

    emit_cli_error(
        f"Error: Unknown model subcommand '{action}'.",
        json_mode=is_json,
        exit_code=2,
    )
    return True
