"""Entry point for the Sortify application.

This script imports and runs the main application GUI or CLI demo.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import logging
import logging.handlers
import os
import re
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any, NoReturn

from app.cli.batch_outcome import (
    EXIT_SUCCESS,
    STATUS_SUCCESS,
    build_ledger_retry_hint,
    resolve_batch_outcome,
)
from app.cli.error_emitter import emit_cli_error
from app.cli.settings_args import (
    TUI_SUPPORTED_SUBCOMMANDS,
    add_settings_source_args,
    build_global_subparser_parent,
    build_sort_override_parent,
    build_tui_launch_parent,
    collect_non_daemon_override_flags,
    serialize_daemon_override_args,
    should_apply_sort_overrides,
    validate_cross_level_cli_flags,
)

if TYPE_CHECKING:
    from app.config import AppSettings
    from app.log_filter import LogScrubbingFilter

_LAZY_PLAN_FORMAT_EXPORTS: frozenset[str] = frozenset(
    {
        "count_plan_actions",
        "format_plan_tree",
        "simulate_plan_preview",
        "validate_duplicate_mode_for_headless",
    }
)


def __getattr__(name: str) -> Any:
    """Lazily expose runtime symbols for backward-compatible imports and test patches."""
    if name == "AppSettings":
        from app.config import AppSettings

        return AppSettings
    if name == "_make_json_serializable":
        from app.core.domain_contracts import _make_json_serializable

        return _make_json_serializable
    if name in ("reroot_plan", "_reroot_plan"):
        from app.core.pipeline import reroot_plan

        return reroot_plan
    if name in _LAZY_PLAN_FORMAT_EXPORTS:
        from app.core import plan_format

        return getattr(plan_format, name)
    if name == "list_sessions":
        from app.core.session_catalog import list_sessions

        return list_sessions
    if name == "is_packaged":
        from app.core.path_utils import is_packaged

        return is_packaged
    if name == "prepare_frozen_windows_runtime":
        from app.frozen_runtime import prepare_frozen_windows_runtime

        return prepare_frozen_windows_runtime
    if name == "LogScrubbingFilter":
        from app.log_filter import LogScrubbingFilter

        return LogScrubbingFilter
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def _get_app_settings_cls() -> type[AppSettings]:
    """Resolve ``AppSettings``, honoring module-level test monkeypatches."""
    override = globals().get("AppSettings")
    if override is not None:
        return override
    from app.config import AppSettings as _AppSettings

    return _AppSettings


def _serialize_json_payload(obj: Any) -> Any:
    """Lazily delegate JSON serialization normalization to ``app.core.domain_contracts``."""
    from app.core.domain_contracts import _make_json_serializable

    return _make_json_serializable(obj)


def _prepare_frozen_windows_runtime() -> None:
    """Run frozen Windows runtime preparation only in packaged Windows builds."""
    if sys.platform == "win32":
        from app.core.path_utils import is_packaged

        if is_packaged():
            from app.frozen_runtime import prepare_frozen_windows_runtime

            prepare_frozen_windows_runtime()


ANSI_ESCAPE_REGEX = re.compile(r"\x1B(?:[@-Z\\-_]|\[[0-?]*[ -/]*[@-~])")


def strip_ansi_codes(text: str) -> str:
    """Strip ANSI escape sequences from text string."""
    if not text:
        return text
    return ANSI_ESCAPE_REGEX.sub("", text)


class ANSIStrippingWriter:
    """Stream wrapper that strips ANSI escape sequences before writing."""

    def __init__(self, stream):
        """Initialize stream wrapper."""
        self.stream = stream

    def write(self, text):
        """Strip ANSI codes and write text to wrapped stream."""
        if text:
            self.stream.write(strip_ansi_codes(text))

    def flush(self):
        """Flush the wrapped stream if flush method is available."""
        if hasattr(self.stream, "flush"):
            self.stream.flush()

    def isatty(self):
        """Return isatty status of wrapped stream."""
        return getattr(self.stream, "isatty", lambda: False)()

    def __getattr__(self, attr):
        """Delegate missing stream attributes to wrapped stream."""
        return getattr(self.stream, attr)


def write_smoke_test_error(message, include_traceback=False):
    """Write smoke test diagnostic error message and traceback to file."""
    import logging
    import os
    import sys
    import tempfile
    import traceback
    from pathlib import Path

    from app.config import get_app_dir
    from app.log_filter import scrub_diagnostic_text

    logger = logging.getLogger("app.main")

    err_str = message
    if include_traceback:
        err_str += "\n" + traceback.format_exc()

    # Perform inline synchronous scrubbing of diagnostic error text prior to disk output
    err_str = scrub_diagnostic_text(err_str)

    # Define primary locations
    primary_paths = []
    primary_paths.append(("current working directory", Path("smoke_test_error.txt")))
    from app.core.path_utils import is_packaged

    if is_packaged():
        exe_dir = os.path.dirname(sys.executable)
        if exe_dir:
            primary_paths.append(
                ("executable directory", Path(exe_dir) / "smoke_test_error.txt")
            )

    # Try writing to primary paths
    primary_success = False
    for desc, path in primary_paths:
        try:
            abs_path = path.resolve()
            with open(abs_path, "w", encoding="utf-8") as f:
                f.write(err_str)
            primary_success = True
            logger.info(
                f"Successfully wrote diagnostic report to primary location ({desc}): {abs_path}"
            )
        except Exception as e:
            logger.warning(
                f"Failed to write diagnostic report to primary location ({desc}) at {path}: {e}"
            )

    # Fallback writing sequence
    if not primary_success:
        fallback_success = False

        # 1. Try writing to user home configuration directory
        try:
            app_dir = get_app_dir()
            app_path = (app_dir / "smoke_test_error.txt").resolve()
            with open(app_path, "w", encoding="utf-8") as f:
                f.write(err_str)
            fallback_success = True
            logger.warning(
                f"Diagnostic log fallback write succeeded. Saved to: {app_path}"
            )
        except Exception as e:
            logger.warning(
                f"Failed to write fallback diagnostic report to user home configuration directory: {e}"
            )

        # 2. Try writing to system temporary directory with atomic mkstemp and strict 0o600 permissions
        if not fallback_success:
            try:
                sys_temp_dir = tempfile.gettempdir()
                fd, path_str = tempfile.mkstemp(
                    prefix="smoke_test_error_", suffix=".txt", dir=sys_temp_dir
                )
                abs_path = Path(path_str).resolve()
                try:
                    if hasattr(os, "fchmod"):
                        os.fchmod(fd, 0o600)
                    else:
                        os.chmod(abs_path, 0o600)
                except (OSError, AttributeError, TypeError):
                    try:
                        os.chmod(abs_path, 0o600)
                    except (OSError, AttributeError, TypeError):
                        pass

                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    f.write(err_str)

                fallback_success = True
                logger.warning(
                    f"Diagnostic log fallback write succeeded. Saved to: {abs_path}"
                )
            except Exception as e:
                logger.warning(
                    f"Failed to write fallback diagnostic report to system temporary directory: {e}"
                )

        if not fallback_success:
            logger.error("All diagnostic log write options failed.")


_SMOKE_TEST_ML_MODULES: tuple[str, ...] = (
    "torch",
    "easyocr",
    "transformers",
    "onnxruntime",
    "llama_cpp",
    "scipy",
    "sklearn",
    "numpy",
    "pandas",
    "PIL",
)


def _has_build_marker(marker_name: str) -> bool:
    """Return True if an environment flag or packaged build marker file is active."""
    if os.environ.get(marker_name) == "1":
        return True

    from app.core.path_utils import get_base_path, get_meipass_dir, is_packaged

    mei = get_meipass_dir() or ""
    try:
        base = get_base_path(__file__)
    except OSError:
        base = ""
    exe_dir = os.path.dirname(sys.executable) if is_packaged() else ""

    candidates = [
        os.path.join(mei, marker_name) if mei else "",
        os.path.join(mei, "_internal", marker_name) if mei else "",
        os.path.join(base, marker_name) if base else "",
        os.path.join(base, "_internal", marker_name) if base else "",
        os.path.join(exe_dir, marker_name) if exe_dir else "",
        os.path.join(exe_dir, "_internal", marker_name) if exe_dir else "",
    ]
    return any(c and os.path.exists(c) for c in candidates)


def _verify_smoke_test_ml(*, require_cpu_torch: bool) -> None:
    """Verify core ML module imports, ML availability, and optional CPU-only PyTorch."""
    import importlib

    for module_name in _SMOKE_TEST_ML_MODULES:
        try:
            importlib.import_module(module_name)
        except (ImportError, OSError, RuntimeError) as exc:
            raise RuntimeError(
                f"Required ML module '{module_name}' failed to import: {exc}"
            ) from exc

    from app.core.verifier import is_ml_available

    if not is_ml_available():
        raise RuntimeError("is_ml_available() returned False in non-lite smoke test.")
    print("Verified core ML imports and is_ml_available() == True.")

    if require_cpu_torch:
        import torch

        if torch.cuda.is_available():
            raise RuntimeError(
                "Expected CPU-only PyTorch, but torch.cuda.is_available() returned True."
            )
        torch_version = str(getattr(torch, "__version__", ""))
        if sys.platform in ("linux", "win32") and "+cpu" not in torch_version:
            raise RuntimeError(
                f"Expected CPU-only PyTorch (+cpu) on {sys.platform}, got: {torch_version}"
            )
        if "+cu" in torch_version or "cuda" in torch_version.lower():
            raise RuntimeError(
                f"Unexpected CUDA PyTorch build detected: {torch_version}"
            )
        print(f"Verified CPU-only PyTorch: {torch_version}")


def _verify_smoke_test_cli_and_tui(*, packaged: bool | None = None) -> None:
    """Verify headless CLI parser construction and TUI module import readiness."""
    import importlib
    import importlib.util

    parser = build_parser()
    parsed = parser.parse_args(["--smoke-test"])
    if not getattr(parsed, "smoke_test", False):
        raise RuntimeError("CLI parser failed to parse --smoke-test flag.")

    if packaged is None:
        from app.core.path_utils import is_packaged

        packaged = is_packaged()

    if packaged:
        tui_module = importlib.import_module("app.ui.tui")
        if not callable(getattr(tui_module, "run_tui", None)):
            raise RuntimeError("TUI module app.ui.tui is missing callable run_tui.")
    else:
        if importlib.util.find_spec("app.ui.tui") is None:
            raise RuntimeError("TUI module app.ui.tui spec could not be found.")
        if importlib.util.find_spec("textual") is None:
            raise RuntimeError(
                "Required TUI dependency 'textual' spec could not be found."
            )
    print("Verified headless CLI parser and TUI module import readiness.")


def run_smoke_test():
    """Run a complete smoke test verifying SQLCipher, ML runtime (when non-lite), and CLI/TUI readiness."""
    print("Starting automated database connection and encryption smoke test...")
    import tempfile

    # Create a temporary directory for testing to avoid side effects
    temp_dir = tempfile.mkdtemp()
    conn = None
    try:
        from app.core.db_conn import clear_connection_cache

        # Pre-flight check: try importing sqlcipher3 directly to log any specific DLL load failures
        try:
            from sqlcipher3 import dbapi2 as sqlite3_direct  # noqa: F401

            print("Direct sqlcipher3 import successful.")
        except Exception as import_err:
            import traceback  # noqa: F401

            write_smoke_test_error(
                f"Pre-flight import of sqlcipher3 failed with exception: {import_err}",
                include_traceback=True,
            )

        db_path = os.path.join(temp_dir, "smoke_test.db")
        print(f"Temporary database path: {db_path}")

        # Connect to the database using our actual connection function
        from app.core.db_conn import HAS_SQLCIPHER, get_db_connection

        if not HAS_SQLCIPHER:
            err_msg = "Error: SQLCipher driver is missing from runtime environment!"
            print(err_msg)
            write_smoke_test_error(err_msg, include_traceback=False)
            sys.exit(1)

        conn = get_db_connection(db_path)
        print("Successfully opened connection and verified SQLCipher driver.")

        # Create a test table, insert and read values
        with conn:
            cursor = conn.cursor()
            cursor.execute(
                "CREATE TABLE test_smoke (id INTEGER PRIMARY KEY, secret_val TEXT)"
            )
            cursor.execute(
                "INSERT INTO test_smoke (secret_val) VALUES (?)", ("SuperSecretData",)
            )

            cursor.execute("SELECT secret_val FROM test_smoke WHERE id = 1")
            row = cursor.fetchone()
            if not row or row[0] != "SuperSecretData":
                err_msg = "Error: Data validation failed inside the encrypted database!"
                print(err_msg)
                write_smoke_test_error(err_msg, include_traceback=False)
                sys.exit(1)

            # Double check cipher version via PRAGMA
            cursor.execute("PRAGMA cipher_version;")
            ver = cursor.fetchone()
            if not ver or not ver[0]:
                err_msg = (
                    "Error: PRAGMA cipher_version is empty! SQLCipher is not active."
                )
                print(err_msg)
                write_smoke_test_error(err_msg, include_traceback=False)
                sys.exit(1)
            print(f"Verified SQLCipher active version: {ver[0]}")

        from app.core.path_utils import is_packaged

        packaged = is_packaged()
        is_lite_build = _has_build_marker("LITE_BUILD")
        is_cpu_build = _has_build_marker("CPU_BUILD")
        require_ml = not is_lite_build and (packaged or is_cpu_build)

        if require_ml:
            _verify_smoke_test_ml(require_cpu_torch=is_cpu_build)
        else:
            print("Skipping ML smoke test assertions (lite or unpackaged environment).")

        _verify_smoke_test_cli_and_tui(packaged=packaged)

        print("Smoke test successfully completed. Encryption is active and verified!")
        sys.exit(0)
    except Exception as e:
        err_msg = f"Smoke test failed with exception: {e}"
        print(err_msg)
        write_smoke_test_error(err_msg, include_traceback=True)
        sys.exit(1)
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
            conn = None
        try:
            from app.core.db_conn import clear_connection_cache

            clear_connection_cache(only_current_and_inactive=False)
        except Exception:
            pass
        try:
            from app.core.resilient_file_ops import resilient_rmtree

            resilient_rmtree(temp_dir, ignore_errors=True)
        except Exception:
            pass


def _extract_bool_arg(
    args: argparse.Namespace, attr: str, default: bool = False
) -> bool:
    """Read a boolean flag from the CLI args namespace, defaulting when absent."""
    return bool(getattr(args, attr, default))


def _persist_settings_sync(settings: AppSettings) -> None:
    """Flush pending debounced save timer and persist settings synchronously."""
    timer = getattr(settings, "_save_timer", None)
    if timer is not None:
        try:
            timer.cancel()
        except Exception:
            pass
    if hasattr(settings, "_save"):
        settings._save()


def apply_global_cli_flags(settings: AppSettings, args: argparse.Namespace) -> None:
    """Apply global AI consent, wizard-bypass, and non-interactive CLI/env flags."""
    accept_consent = _extract_bool_arg(args, "accept_ai_consent")
    decline_consent = _extract_bool_arg(args, "decline_ai_consent")
    skip_wizard = _extract_bool_arg(args, "skip_wizard")
    non_interactive_flag = _extract_bool_arg(args, "non_interactive")

    env_consent = os.environ.get("SORTIFY_AI_CONSENT")
    env_non_interactive = os.environ.get("NON_INTERACTIVE")

    # CLI consent flags persist to user settings and take precedence over env vars
    if accept_consent:
        settings.AI_CONSENT_GRANTED = True
        _persist_settings_sync(settings)
    elif decline_consent:
        from app.core.consent import revoke_ai_consent_core

        revoke_ai_consent_core(
            settings,
            persist_settings=lambda: _persist_settings_sync(settings),
            async_purge=False,
        )
    elif env_consent is not None:
        env_consent_clean = env_consent.strip().lower()
        if env_consent_clean in ("1", "true", "yes", "on"):
            settings.override("AI_CONSENT_GRANTED", True)
        elif env_consent_clean in ("0", "false", "no", "off"):
            settings.override("AI_CONSENT_GRANTED", False)

    # Bypass TUI onboarding wizard when consent or skip flags are provided,
    # while only enabling non-interactive mode when explicitly requested.
    is_non_interactive_env = bool(
        env_non_interactive
        and env_non_interactive.strip().lower() in ("1", "true", "yes", "on")
    )
    if (
        skip_wizard
        or non_interactive_flag
        or is_non_interactive_env
        or accept_consent
        or decline_consent
    ):
        object.__setattr__(settings, "_skip_wizard", True)
        if settings.AI_CONSENT_GRANTED is None:
            settings.override("AI_CONSENT_GRANTED", False)

    if non_interactive_flag or is_non_interactive_env:
        object.__setattr__(settings, "_non_interactive", True)


def apply_config_overrides(settings: AppSettings, args: argparse.Namespace):
    """Apply command-line argument overrides and persist explicit CLI consent flags."""
    max_folders = getattr(args, "max_folders", None)
    if max_folders is not None:
        settings.override("MAX_FOLDERS", max_folders)

    strategy = getattr(args, "strategy", None)
    if strategy is not None:
        settings.override("SORTING_STRATEGY", strategy)

    conflict_policy = getattr(args, "conflict_policy", None)
    if conflict_policy is not None:
        settings.override("CONFLICT_POLICY", conflict_policy)

    contextual_renaming = getattr(args, "contextual_renaming", None)
    if contextual_renaming is not None:
        settings.override("CONTEXTUAL_RENAMING", contextual_renaming)

    duplicates = getattr(args, "duplicates", None)
    if duplicates is not None:
        settings.override("DUPLICATE_ACTION", duplicates)

    detect_original_by = getattr(args, "detect_original_by", None)
    if detect_original_by is not None:
        settings.override("DETECT_ORIGINAL_BY", detect_original_by)

    preserve_hierarchy = getattr(args, "preserve_hierarchy", None)
    if preserve_hierarchy is not None:
        settings.override("PRESERVE_HIERARCHY", preserve_hierarchy)

    max_depth = getattr(args, "max_depth", None)
    has_recursive = _extract_bool_arg(args, "recursive")
    has_no_recursive = _extract_bool_arg(args, "no_recursive")
    explicit_depth_flag = max_depth is not None or has_recursive or has_no_recursive
    if max_depth is not None:
        settings.override("SCAN_MAX_DEPTH", max_depth)
    elif has_recursive:
        settings.override("SCAN_MAX_DEPTH", 20)
    elif has_no_recursive:
        settings.override("SCAN_MAX_DEPTH", 0)

    if getattr(settings, "PRESERVE_HIERARCHY", False):
        current_depth = getattr(settings, "SCAN_MAX_DEPTH", 0)
        if current_depth == 0:
            if preserve_hierarchy is True and not explicit_depth_flag:
                settings.override("SCAN_MAX_DEPTH", 5)
            elif not getattr(args, "quiet", False):
                print(
                    "Warning: Preserve Folder Hierarchy is enabled while Max Scan Depth is 0; "
                    "no nested subfolders will be scanned. Pass --max-depth 5 to include subfolders.",
                    file=sys.stderr,
                )

    apply_global_cli_flags(settings, args)


def _maybe_provision_model_for_cli_consent(
    args: argparse.Namespace, settings: AppSettings
) -> None:
    """Initiate model verification/download with terminal progress on --accept-ai-consent CLI runs."""
    from app.cli.model_cli import maybe_provision_model_for_cli_consent

    maybe_provision_model_for_cli_consent(args, settings)


def _prompt_workspace_selection(
    args: argparse.Namespace,
    settings: AppSettings | None = None,
) -> Path:
    """Prompt user for target workspace selection when CLI arguments are absent.

    Parameters
    ----------
    args : argparse.Namespace
        Command-line arguments namespace.
    settings : AppSettings | None, optional
        Active application settings for activating workspace-scoped demo starter
        packs when the Demo Workspace option is selected.

    Returns
    -------
    Path
        Resolved and verified target directory path.

    Raises
    ------
    ValueError
        If the selection is cancelled or input stream is closed.
    """
    quiet = bool(getattr(args, "quiet", False))
    no_color = bool(getattr(args, "no_color", False) or os.environ.get("NO_COLOR"))

    def _style(text: str, code: str) -> str:
        if no_color:
            return text
        return f"\033[{code}m{text}\033[0m"

    title = _style("Sortify - Workspace Onboarding", "1;36")
    prompt_str = _style("Select an option [1-5, q]: ", "1;32")

    if not quiet:
        print(f"\n{title}")
        print("No target directory specified. Please choose a workspace to proceed:\n")
    print("  [1] Demo Workspace         (sandbox/demo_workspace)")
    print(f"  [2] Downloads              ({Path.home() / 'Downloads'})")
    print(f"  [3] Documents              ({Path.home() / 'Documents'})")
    print("  [4] Native Folder Picker   (browse with file dialog)")
    print("  [5] Custom Directory       (enter path manually)")
    print("  [q] Quit\n")

    while True:
        try:
            choice = input(prompt_str).strip()
        except (KeyboardInterrupt, EOFError):
            raise ValueError("Directory selection cancelled.") from None

        choice_lower = choice.lower()
        if choice_lower in ("q", "quit", "exit"):
            raise ValueError("Directory selection cancelled.")

        if choice in ("1", "demo"):
            from app.demo import activate_demo_starter_packs, ensure_demo_workspace

            target, _seeded = ensure_demo_workspace("sandbox/demo_workspace")
            if settings is not None:
                activate_demo_starter_packs(settings, target)
            return target

        if choice in ("2", "downloads"):
            target = (Path.home() / "Downloads").resolve()
            if not target.exists() or not target.is_dir():
                print(
                    f"Error: Target directory '{target}' does not exist or is not a directory.",
                    file=sys.stderr,
                )
                continue
            return target

        if choice in ("3", "documents"):
            target = (Path.home() / "Documents").resolve()
            if not target.exists() or not target.is_dir():
                print(
                    f"Error: Target directory '{target}' does not exist or is not a directory.",
                    file=sys.stderr,
                )
                continue
            return target

        if choice in ("4", "browse", "native", "picker", "dialog"):
            try:
                from app.core.native_dialog import (
                    NativeDialogError,
                    select_native_directory,
                )

                selected = select_native_directory()
            except NativeDialogError as exc:
                print(
                    f"Native folder dialog unavailable: {exc}. Please enter path manually.",
                    file=sys.stderr,
                )
                continue
            except Exception as exc:
                print(
                    f"Error opening folder dialog: {exc}.",
                    file=sys.stderr,
                )
                continue

            if not selected:
                print("Directory selection cancelled.", file=sys.stderr)
                continue

            target = Path(selected).expanduser().resolve()
            if not target.exists() or not target.is_dir():
                print(
                    f"Error: Selected directory '{target}' does not exist or is not a directory.",
                    file=sys.stderr,
                )
                continue
            return target

        if choice in ("5", "custom", "path"):
            try:
                path_input = input("Enter directory path: ").strip()
            except (KeyboardInterrupt, EOFError):
                raise ValueError("Directory selection cancelled.") from None

            if not path_input:
                continue

            target = Path(path_input).expanduser().resolve()
            if not target.exists() or not target.is_dir():
                print(
                    f"Error: Target directory '{target}' does not exist or is not a directory.",
                    file=sys.stderr,
                )
                continue
            return target

        print(
            f"Invalid selection '{choice}'. Please choose 1-5 or 'q' to quit.",
            file=sys.stderr,
        )


def resolve_preset_and_directory(
    args: argparse.Namespace, settings: AppSettings | None = None
) -> Path:
    """Resolve preset choice or target directory path from CLI arguments."""
    preset = getattr(args, "preset", None)
    directory = getattr(args, "directory", None)

    if preset and directory:
        raise ValueError(
            f"Cannot specify both target directory '{directory}' and '--preset {preset}'."
        )

    if preset:
        preset_str = str(preset).lower()
        if preset_str == "demo":
            from app.demo import activate_demo_starter_packs, ensure_demo_workspace

            target, _seeded = ensure_demo_workspace("sandbox/demo_workspace")
            if settings is not None:
                activate_demo_starter_packs(settings, target)
            return target
        elif preset_str == "downloads":
            return (Path.home() / "Downloads").resolve()
        elif preset_str == "documents":
            return (Path.home() / "Documents").resolve()
        else:
            raise ValueError(
                f"Unknown preset choice '{preset}'. Choices are: demo, downloads, documents."
            )

    if directory:
        return Path(directory).resolve()

    # Determine non-interactive status via settings or fallback
    is_non_interactive = False
    if settings is not None:
        try:
            is_non_interactive = bool(settings.NON_INTERACTIVE)
        except AttributeError:
            is_non_interactive = bool(getattr(settings, "_non_interactive", False))
    else:
        is_non_interactive = bool(
            getattr(args, "non_interactive", False)
            or (
                os.environ.get("NON_INTERACTIVE", "").strip().lower()
                in ("1", "true", "yes", "on")
            )
        )

    if getattr(args, "non_interactive", False):
        is_non_interactive = True

    is_tty = bool(
        sys.stdin is not None and hasattr(sys.stdin, "isatty") and sys.stdin.isatty()
    )

    if not is_tty or is_non_interactive:
        raise ValueError("Either target directory or --preset must be specified.")

    target = _prompt_workspace_selection(args, settings=settings)
    args.directory = str(target)
    return target


def _emit_quarantine_hint_stderr(
    scan_diagnostics: dict[str, Any] | None,
) -> None:
    """Print held-file count and quarantine CLI hint to stderr when holds exist."""
    if not isinstance(scan_diagnostics, dict):
        return
    q_files = int(scan_diagnostics.get("quarantine_files") or 0)
    q_dirs = int(scan_diagnostics.get("quarantine") or 0)
    if q_files > 0:
        noun = "file" if q_files == 1 else "files"
        print(
            f"Quarantine holds: {q_files} held {noun} skipped. "
            "Run 'smart-autosorter quarantine list' to review or release.",
            file=sys.stderr,
        )
    elif q_dirs > 0:
        print(
            "Tip: Run 'smart-autosorter quarantine list' to review quarantined items.",
            file=sys.stderr,
        )


_MAX_SUPPORTED_SCAN_DEPTH = 20


def _recommended_rescan_depth(effective_max_depth: Any) -> int | None:
    """Return a supported --max-depth greater than effective_max_depth, or None at the ceiling."""
    if effective_max_depth is None:
        return 5
    try:
        eff = int(effective_max_depth)
    except (TypeError, ValueError):
        return 5
    if eff >= _MAX_SUPPORTED_SCAN_DEPTH:
        return None
    if eff < 5:
        return 5
    return min(_MAX_SUPPORTED_SCAN_DEPTH, eff + 5)


def _emit_depth_hint_stderr(
    scan_diagnostics: dict[str, Any] | None,
) -> None:
    """Print skipped-subfolder count, samples, nested-file count, and --max-depth tip to stderr."""
    if not isinstance(scan_diagnostics, dict):
        return
    skipped_dirs = int(scan_diagnostics.get("max_depth") or 0)
    if skipped_dirs <= 0:
        return
    samples_map = (
        scan_diagnostics.get("samples")
        if isinstance(scan_diagnostics.get("samples"), dict)
        else {}
    )
    s_list = (samples_map or {}).get("max_depth") or []
    nested_files = int(scan_diagnostics.get("max_depth_files") or 0)
    nested_capped = bool(scan_diagnostics.get("max_depth_files_capped", False))
    eff_depth = scan_diagnostics.get("effective_max_depth")

    dir_noun = "subfolder" if skipped_dirs == 1 else "subfolders"
    sample_part = f" ({', '.join(s_list)})" if s_list else ""
    if nested_files > 0 or nested_capped:
        if nested_capped:
            nested_str = f"{nested_files}+ nested files"
        else:
            nf_word = "nested file" if nested_files == 1 else "nested files"
            nested_str = f"{nested_files} {nf_word}"
        nested_part = f" containing {nested_str}"
    else:
        nested_part = ""
    depth_part = (
        f" at Max Scan Depth {eff_depth}"
        if eff_depth is not None
        else " due to Max Scan Depth"
    )
    recommended_depth = _recommended_rescan_depth(eff_depth)
    tip_part = (
        f" Tip: Pass --max-depth {recommended_depth} to include nested subfolders."
        if recommended_depth is not None
        else ""
    )
    print(
        f"Skipped {skipped_dirs} {dir_noun}{sample_part}{nested_part}{depth_part}.{tip_part}",
        file=sys.stderr,
    )


def _emit_scan_filter_diagnostics_stderr(
    scan_diagnostics: dict[str, Any] | None,
) -> None:
    """Print human-readable scan filter exclusion counts and subfolder tip to stderr."""
    from app.core.scanner import format_scan_diagnostics_summary

    diag_summary = format_scan_diagnostics_summary(scan_diagnostics)
    if not diag_summary:
        return
    print(f"Skipped by scan filters: {diag_summary}.", file=sys.stderr)
    if int((scan_diagnostics or {}).get("max_depth") or 0) > 0:
        recommended_depth = _recommended_rescan_depth(
            (scan_diagnostics or {}).get("effective_max_depth")
        )
        if recommended_depth is not None:
            print(
                f"Tip: Pass --max-depth {recommended_depth} to include nested subfolders.",
                file=sys.stderr,
            )
    _emit_quarantine_hint_stderr(scan_diagnostics)


def _emit_simulation_warnings_stderr(warnings: list[str] | None) -> None:
    """Print simulation integrity and collision warnings to stderr."""
    for raw_warn in warnings or []:
        msg = str(raw_warn).strip()
        if not msg:
            continue
        prefix = "" if msg.startswith("Warning:") else "Warning: "
        print(f"{prefix}{msg}", file=sys.stderr)


def _print_plan_for_humans(
    plan: dict,
    target_path: Path,
    verb: str,
    quiet: bool = False,
    scan_diagnostics: dict[str, Any] | None = None,
    simulation: dict[str, Any] | None = None,
) -> None:
    """Print the plan tree to stdout and a one-line summary to stderr."""
    from app.core.plan_format import count_plan_actions, format_plan_tree

    plan_counts = count_plan_actions(plan)
    if simulation is not None:
        lines = list(simulation.get("lines") or [])
        n_files = int(simulation.get("would_move_count") or 0)
        n_folders = int(simulation.get("folder_count") or 0)
        skipped_total = int(simulation.get("would_skip_count") or 0)
    else:
        lines, n_files, n_folders = format_plan_tree(plan)
        skipped_total = plan_counts["skipped"]

    if not lines:
        print(f"Nothing to sort in '{target_path}'.", file=sys.stderr)
        if not quiet:
            _emit_scan_filter_diagnostics_stderr(scan_diagnostics)
            if skipped_total > 0:
                print(
                    f"0 moved, {skipped_total} skipped.",
                    file=sys.stderr,
                )
        if simulation is not None:
            _emit_simulation_warnings_stderr(simulation.get("warnings"))
        return
    if not quiet:
        dup_parts: list[str] = []
        if plan_counts["staged"] > 0:
            dup_parts.append(f"{plan_counts['staged']} staged")
        if plan_counts["trashed"] > 0:
            dup_parts.append(f"{plan_counts['trashed']} staged for trash")
        if skipped_total > 0:
            dup_parts.append(f"{skipped_total} skipped")
        dup_note = f" ({', '.join(dup_parts)})" if dup_parts else ""
        print(
            f"{verb} {n_files} file(s) into {n_folders} folder(s){dup_note} in '{target_path}':",
            file=sys.stderr,
        )
        _emit_quarantine_hint_stderr(scan_diagnostics)
        _emit_depth_hint_stderr(scan_diagnostics)
    print("\n".join(lines))
    if simulation is not None:
        _emit_simulation_warnings_stderr(simulation.get("warnings"))


def _validate_headless_duplicate_mode(
    args: argparse.Namespace, settings: AppSettings
) -> None:
    """Reject ``--duplicates review`` (or configured ``review``) in headless CLI execution."""
    from app.core.plan_format import validate_duplicate_mode_for_headless

    err_msg = validate_duplicate_mode_for_headless(
        getattr(settings, "DUPLICATE_ACTION", "off"),
        is_tui=False,
    )
    if err_msg:
        emit_cli_error(
            err_msg,
            json_mode=bool(getattr(args, "json", False)),
            exit_code=2,
        )


def _maybe_launch_tui(
    args: argparse.Namespace,
    settings: AppSettings,
    initial_dir: str | None = None,
    *,
    open_dropzone: bool = False,
    initial_drop_paths: list[str] | None = None,
    initial_dest_dir: str | None = None,
) -> None:
    """Launch the interactive TUI and exit when ``--tui`` or ``--interactive`` is set."""
    if getattr(args, "tui", False) or getattr(args, "interactive", False):
        from app.core.plan_format import validate_duplicate_mode_for_headless

        err_msg = validate_duplicate_mode_for_headless(
            getattr(settings, "DUPLICATE_ACTION", "off"),
            is_tui=True,
            non_interactive=_extract_bool_arg(args, "non_interactive"),
        )
        if err_msg:
            emit_cli_error(
                err_msg,
                json_mode=bool(getattr(args, "json", False)),
                exit_code=2,
            )
        from app.ui.tui import run_tui

        tui_kwargs: dict[str, Any] = {
            "skip_wizard": _extract_bool_arg(args, "skip_wizard"),
            "non_interactive": _extract_bool_arg(args, "non_interactive"),
        }
        if open_dropzone:
            tui_kwargs["open_dropzone"] = True
        if initial_drop_paths is not None:
            tui_kwargs["initial_drop_paths"] = initial_drop_paths
        if initial_dest_dir is not None:
            tui_kwargs["initial_dest_dir"] = initial_dest_dir
        run_tui(
            settings,
            initial_dir,
            **tui_kwargs,
        )
        sys.exit(0)


def _prepare_cli_target_directory(
    args: argparse.Namespace,
    settings: AppSettings,
    *,
    warn_if_ml_unavailable: bool = False,
    block_project_root: bool = False,
):
    """Apply CLI overrides once, optionally launch TUI, and validate the target folder."""
    apply_config_overrides(settings, args)

    if warn_if_ml_unavailable:
        from app.core.verifier import is_ml_available

        if not is_ml_available():
            requested_ml = (
                getattr(args, "strategy", None) == "generative"
                or getattr(settings, "SORTING_STRATEGY", None) == "generative"
                or getattr(settings, "AI_ASSISTED_NAMING", False)
            )
            if requested_ml:
                print(
                    "Warning: Machine learning features requested, but ML dependencies are not installed.\n"
                    "To enable ML features, please install the 'ml' extra group: uv sync --extra ml (or pip install '.[ml]')\n"
                    "Proceeding in offline fallback mode.",
                    file=sys.stderr,
                )

    is_json = bool(getattr(args, "json", False))

    def _resolve_and_validate_target() -> Path:
        try:
            resolved = resolve_preset_and_directory(args, settings)
        except ValueError as err:
            emit_cli_error(
                f"Error: {err}",
                json_mode=is_json,
                exit_code=1,
            )

        if not resolved.exists() or not resolved.is_dir():
            emit_cli_error(
                f"Error: Target directory '{resolved}' does not exist or is not a directory.",
                json_mode=is_json,
                exit_code=1,
            )
        return resolved

    if getattr(args, "tui", False) or getattr(args, "interactive", False):
        has_explicit_target = bool(
            getattr(args, "preset", None) or getattr(args, "directory", None)
        )
        tui_initial_dir = (
            str(_resolve_and_validate_target()) if has_explicit_target else None
        )
        _maybe_launch_tui(args, settings, tui_initial_dir)

    _validate_headless_duplicate_mode(args, settings)
    target_path = _resolve_and_validate_target()

    if block_project_root:
        from app.core.scanner import ScanFilter

        root_filter = ScanFilter.from_settings(
            settings=settings, base_dir=str(target_path)
        )
        if root_filter.is_project_dir(str(target_path), base_dir=str(target_path)):
            emit_cli_error(
                f"Error: Target directory '{target_path}' is a protected code repository "
                "(PROTECT_PROJECT_DIRS is enabled). Disable Protect Code Repositories in "
                "Settings or set PROTECT_PROJECT_DIRS=false to override.",
                json_mode=is_json,
                exit_code=1,
            )

    args.directory = str(target_path)
    return target_path


def _maybe_export_simulation_report(
    args: argparse.Namespace,
    plan: Any,
    base_dir: str,
    *,
    settings: AppSettings | None = None,
    simulation_results: dict[str, Any] | None = None,
) -> None:
    """Export a JSON or HTML simulation report when ``--export-report`` is provided."""
    export_report_path = getattr(args, "export_report", None)
    if not export_report_path:
        return

    from app.core.simulation_exporter import SimulationExporter

    fmt = getattr(args, "report_format", None)
    if not fmt:
        fmt = "json" if str(export_report_path).lower().endswith(".json") else "html"
    fmt = str(fmt).lower()

    conflict_pol = str(getattr(settings, "CONFLICT_POLICY", "skip") or "skip")
    exporter = SimulationExporter(
        plan,
        base_dir=base_dir,
        simulation_results=simulation_results,
        conflict_policy=conflict_pol,
    )
    if fmt == "json":
        exporter.export_json(export_report_path)
    else:
        exporter.export_html(export_report_path)

    if not getattr(args, "quiet", False):
        print(
            f"Exported simulation report ({fmt.upper()}) to '{export_report_path}'.",
            file=sys.stderr,
        )


def handle_sort_command(args: argparse.Namespace, settings: AppSettings):
    """Execute document batch sorting or launch interactive TUI."""
    import json
    from pathlib import Path

    target_path = _prepare_cli_target_directory(
        args, settings, warn_if_ml_unavailable=True, block_project_root=True
    )

    session = None
    try:
        from app.core.pipeline import SortPipeline, reroot_plan
        from app.core.session import AppSession

        dest_dir = getattr(args, "dest_dir", None)
        dest_abs = str(Path(dest_dir).resolve()) if dest_dir else None
        dry_run = getattr(args, "dry_run", False)
        json_output = getattr(args, "json", False)

        session = AppSession(settings, base_dir=str(target_path))
        pipeline = SortPipeline(session)
        plan = pipeline.plan(dest_dir=dest_abs)
        scan_diagnostics = pipeline.scan_diagnostics
        plan_health = _extract_plan_health_telemetry(plan)

        if dest_dir and dest_abs:
            plan = reroot_plan(
                plan,
                dest_dir,
                source_dir=str(target_path),
                create_dest_dir=False,
            )
            session.base_dir = dest_abs

        effective_base_dir = dest_abs if (dest_dir and dest_abs) else str(target_path)
        serializable_plan = _serialize_json_payload(plan)
        sim_preview: dict[str, Any] | None = None

        exit_code = 0
        recovery_hint: str | None = None

        if dry_run:
            from app.core.plan_format import simulate_plan_preview

            sim_preview = simulate_plan_preview(
                effective_base_dir,
                plan,
                conflict_policy=str(
                    getattr(settings, "CONFLICT_POLICY", "skip") or "skip"
                ),
            )
            _maybe_export_simulation_report(
                args,
                plan,
                base_dir=effective_base_dir,
                settings=settings,
                simulation_results=sim_preview["verification"],
            )
            result = {
                "status": "success",
                "dry_run": True,
                "target_directory": str(target_path),
                "destination_directory": effective_base_dir,
                "conflict_policy": sim_preview["conflict_policy"],
                "safety_status": sim_preview["safety_status"],
                "collisions": _serialize_json_payload(sim_preview["collisions"]),
                "warnings": list(sim_preview["warnings"]),
                "scan_diagnostics": scan_diagnostics,
                "model_status": plan_health["model_status"],
                "degradation_reason": plan_health["degradation_reason"],
                "recovery_action": plan_health["recovery_action"],
                "plan": serializable_plan,
            }
        else:
            from app.cli.confirmation import require_confirmation
            from app.core.plan_format import count_plan_actions

            action_counts = count_plan_actions(serializable_plan)
            planned_actions = (
                action_counts["moved"]
                + action_counts["staged"]
                + action_counts["trashed"]
            )
            if planned_actions > 0:
                summary_parts: list[str] = []
                if action_counts["moved"] > 0:
                    summary_parts.append(f"{action_counts['moved']} move(s)")
                if action_counts["staged"] > 0:
                    summary_parts.append(f"{action_counts['staged']} staged")
                if action_counts["trashed"] > 0:
                    summary_parts.append(f"{action_counts['trashed']} trashed")
                summary_text = ", ".join(summary_parts)
                require_confirmation(
                    f"Sort {planned_actions} file(s) in '{target_path}' ({summary_text})? [y/N]: ",
                    args=args,
                    settings=settings,
                    confirmed=bool(getattr(args, "yes", False)),
                    is_json=json_output,
                    non_interactive_message=(
                        f"Sorting {planned_actions} file(s) in '{target_path}' "
                        "requires confirmation in non-interactive mode."
                    ),
                    hint="Re-run with --yes (-y) to confirm, or --dry-run to preview planned moves.",
                    cancel_message="Sort operation cancelled.",
                    preview_lines=[
                        f"Target directory: {target_path}",
                        f"Destination directory: {effective_base_dir}",
                        f"Planned actions ({planned_actions}): {summary_text}",
                    ],
                    quiet=bool(getattr(args, "quiet", False)),
                    extra={
                        "target_directory": str(target_path),
                        "destination_directory": effective_base_dir,
                        "planned_count": planned_actions,
                    },
                )

            if dest_dir and dest_abs:
                Path(dest_abs).mkdir(parents=True, exist_ok=True)

            _maybe_export_simulation_report(
                args,
                plan,
                base_dir=effective_base_dir,
                settings=settings,
            )
            flush_trash = bool(getattr(args, "flush_trash", False))
            outcome = pipeline.execute(plan, flush_trash=flush_trash)
            moved_count = len(outcome.moved)
            quarantined_count = len(outcome.quarantined)
            staged_count = len(outcome.staged)
            trashed_count = len(outcome.trashed)
            succeeded_count = (
                moved_count + quarantined_count + staged_count + trashed_count
            )
            failed_entries = [
                {"source": source, "reason": reason}
                for source, reason in outcome.failed
            ]
            session_id = getattr(outcome, "session_id", None) or (
                (outcome.summary or {}).get("session_id")
                if isinstance(outcome.summary, dict)
                else None
            )
            batch_outcome = resolve_batch_outcome(
                succeeded_count=succeeded_count,
                failed_count=len(failed_entries),
            )
            sort_status = batch_outcome.status
            exit_code = batch_outcome.exit_code
            recovery_hint = (
                build_ledger_retry_hint(session_id) if failed_entries else None
            )

            trash_handoff = (outcome.summary or {}).get("trash_handoff") or {}
            trash_errors = dict(trash_handoff.get("errors") or {})
            result = {
                "status": sort_status,
                "dry_run": False,
                "target_directory": str(target_path),
                "destination_directory": (
                    str(Path(dest_dir).resolve()) if dest_dir else str(target_path)
                ),
                "moved_count": moved_count,
                "quarantined_count": quarantined_count,
                "staged_count": staged_count,
                "trashed_count": trashed_count,
                "quarantined": list(outcome.quarantined),
                "staged": list(outcome.staged),
                "trashed": list(outcome.trashed),
                "scan_diagnostics": scan_diagnostics,
                "model_status": plan_health["model_status"],
                "degradation_reason": plan_health["degradation_reason"],
                "recovery_action": plan_health["recovery_action"],
                "plan": serializable_plan,
                "summary": outcome.summary,
            }
            if failed_entries:
                result["failed_count"] = len(failed_entries)
                result["failed"] = failed_entries
                result["session_id"] = session_id
                result["recovery_hint"] = recovery_hint
            if trash_errors:
                result["trash_errors"] = trash_errors

        quiet = getattr(args, "quiet", False)
        if json_output:
            sys.stdout.write(json.dumps(result, indent=2) + "\n")
            sys.stdout.flush()
        else:
            _emit_cli_degraded_warning_if_needed(plan_health)
            if dry_run:
                _print_plan_for_humans(
                    serializable_plan,
                    target_path,
                    "Would move",
                    quiet=quiet,
                    scan_diagnostics=scan_diagnostics,
                    simulation=sim_preview,
                )
                if not quiet:
                    print(
                        "Dry run: no files were moved. Run again without --dry-run "
                        "to move them, or add --json for machine-readable output.",
                        file=sys.stderr,
                    )
            else:
                reversible_count = moved_count + quarantined_count + staged_count
                total_handled = (
                    moved_count + quarantined_count + staged_count + trashed_count
                )
                if total_handled == 0 and not outcome.failed:
                    print(
                        f"Nothing to sort in '{target_path}'.",
                        file=sys.stderr,
                    )
                    if not quiet:
                        _emit_scan_filter_diagnostics_stderr(scan_diagnostics)
                        if outcome.skipped:
                            print(outcome.describe(), file=sys.stderr)
                else:
                    from app.core.plan_format import format_plan_tree

                    lines, _n_files, n_folders = format_plan_tree(serializable_plan)
                    if lines:
                        if not quiet:
                            extra_counts: list[str] = []
                            if quarantined_count > 0:
                                extra_counts.append(f"{quarantined_count} quarantined")
                            if staged_count > 0:
                                extra_counts.append(f"{staged_count} staged")
                            if trashed_count > 0:
                                extra_counts.append(f"{trashed_count} trashed")
                            extra_note = (
                                f" ({', '.join(extra_counts)})" if extra_counts else ""
                            )
                            print(
                                f"Moved {moved_count} file(s) into {n_folders} folder(s){extra_note} in '{target_path}':",
                                file=sys.stderr,
                            )
                        print("\n".join(lines))
                    elif total_handled == 0:
                        print(
                            f"Nothing to sort in '{target_path}'.",
                            file=sys.stderr,
                        )
                    if not quiet:
                        print(outcome.describe(), file=sys.stderr)
                        if quarantined_count > 0:
                            print(
                                "To review quarantined files, run: smart-autosorter quarantine list",
                                file=sys.stderr,
                            )
                        else:
                            _emit_quarantine_hint_stderr(scan_diagnostics)
                        _emit_depth_hint_stderr(scan_diagnostics)
                    for source, reason in outcome.failed:
                        print(f"  Failed: {source}: {reason}", file=sys.stderr)
                    if not quiet and outcome.failed and recovery_hint:
                        print(f"Hint: {recovery_hint}", file=sys.stderr)
                    for staged_p, err_msg in trash_errors.items():
                        print(
                            f"Warning: OS Trash handoff failed for '{staged_p}': {err_msg} (kept in reversible staging).",
                            file=sys.stderr,
                        )
                    if not quiet and reversible_count > 0 and outcome.session_id:
                        print(
                            "To undo this sort, run: smart-autosorter undo --latest",
                            file=sys.stderr,
                        )

        sys.exit(exit_code)
    except Exception as e:
        emit_cli_error(
            f"Error during sorting operation: {e}",
            json_mode=getattr(args, "json", False),
            exit_code=1,
        )
    finally:
        if session is not None:
            session.close()


def _extract_plan_health_telemetry(plan: Any) -> dict[str, str | None]:
    """Extract model fallback health telemetry fields from a ``SortingPlan`` or mapping."""
    model_status = getattr(plan, "model_status", None)
    degradation_reason = getattr(plan, "degradation_reason", None)
    recovery_action = getattr(plan, "recovery_action", None) or getattr(
        plan, "suggested_recovery_action", None
    )
    if isinstance(plan, dict):
        if model_status is None:
            model_status = plan.get("model_status")
        if degradation_reason is None:
            degradation_reason = plan.get("degradation_reason")
        if recovery_action is None:
            recovery_action = plan.get("recovery_action") or plan.get(
                "suggested_recovery_action"
            )
    return {
        "model_status": str(model_status) if model_status else "HEALTHY",
        "degradation_reason": (str(degradation_reason) if degradation_reason else None),
        "recovery_action": str(recovery_action) if recovery_action else None,
    }


def _emit_cli_degraded_warning_if_needed(plan_health: dict[str, str | None]) -> None:
    """Print a human-readable stderr warning when a sorting strategy degraded to fallback mode."""
    if plan_health.get("model_status") != "DEGRADED_FALLBACK":
        return
    reason = plan_health.get("degradation_reason") or "AI model unavailable"
    recovery = plan_health.get("recovery_action")
    recovery_suffix = f" Recovery action: {recovery}." if recovery else ""
    print(
        f"Warning: Sorting strategy degraded to fallback mode ({reason}).{recovery_suffix}",
        file=sys.stderr,
    )


def handle_scan_command(args: argparse.Namespace, settings: AppSettings):
    """Execute directory scanning and sorting analysis or launch interactive TUI."""
    import json

    target_path = _prepare_cli_target_directory(args, settings)

    session = None
    try:
        from app.core.pipeline import SortPipeline
        from app.core.scanner import (
            ScanDiagnostics,
            get_files_recursively,
            get_last_scan_diagnostics,
        )
        from app.core.session import AppSession

        session = AppSession(settings, base_dir=str(target_path))
        files = get_files_recursively(str(target_path), settings=settings)
        scan_diag_tracker = ScanDiagnostics(
            effective_max_depth=getattr(settings, "SCAN_MAX_DEPTH", 0)
        )
        scan_diag_tracker.merge(get_last_scan_diagnostics())
        pipeline = SortPipeline(session)
        plan = pipeline.plan(files)
        scan_diag_tracker.merge(pipeline.scan_diagnostics)
        scan_diagnostics = scan_diag_tracker.to_dict()
        plan_health = _extract_plan_health_telemetry(plan)
        serializable_plan = _serialize_json_payload(plan)
        from app.core.plan_format import simulate_plan_preview

        sim_preview = simulate_plan_preview(
            str(target_path),
            plan,
            conflict_policy=str(getattr(settings, "CONFLICT_POLICY", "skip") or "skip"),
        )

        _maybe_export_simulation_report(
            args,
            plan,
            base_dir=str(target_path),
            settings=settings,
            simulation_results=sim_preview["verification"],
        )

        result = {
            "status": "success",
            "target_directory": str(target_path),
            "files_scanned": len(files),
            "conflict_policy": sim_preview["conflict_policy"],
            "safety_status": sim_preview["safety_status"],
            "collisions": _serialize_json_payload(sim_preview["collisions"]),
            "warnings": list(sim_preview["warnings"]),
            "scan_diagnostics": scan_diagnostics,
            "model_status": plan_health["model_status"],
            "degradation_reason": plan_health["degradation_reason"],
            "recovery_action": plan_health["recovery_action"],
            "plan": serializable_plan,
        }

        quiet = getattr(args, "quiet", False)
        if getattr(args, "json", False):
            sys.stdout.write(json.dumps(result, indent=2) + "\n")
            sys.stdout.flush()
        else:
            _emit_cli_degraded_warning_if_needed(plan_health)
            if not quiet:
                print(
                    f"Scanned {len(files)} file(s) in '{target_path}'. No files were moved.",
                    file=sys.stderr,
                )
            _print_plan_for_humans(
                serializable_plan,
                target_path,
                "Would move",
                quiet=quiet,
                scan_diagnostics=scan_diagnostics,
                simulation=sim_preview,
            )

        sys.exit(0)
    except Exception as e:
        emit_cli_error(
            f"Error during scan operation: {e}",
            json_mode=getattr(args, "json", False),
            exit_code=1,
        )
    finally:
        if session is not None:
            session.close()


def _parse_config_cli_value(key_upper: str, raw_value: str, curr_val: Any) -> Any:
    """Parse a raw CLI string value for `config --set` based on field schema metadata."""
    import json
    import types
    import typing

    from app.config import Settings

    field_info = Settings.model_fields.get(key_upper)
    annotation = field_info.annotation if field_info is not None else type(curr_val)
    origin = typing.get_origin(annotation)
    args = typing.get_args(annotation)

    is_optional_bool = origin in (typing.Union, types.UnionType) and (
        bool in args and type(None) in args
    )

    if is_optional_bool:
        val_lower = raw_value.strip().lower()
        if val_lower in ("null", "none"):
            return None
        if val_lower in ("true", "1", "yes", "on"):
            return True
        if val_lower in ("false", "0", "no", "off"):
            return False
        raise ValueError(
            f"Invalid optional boolean value '{raw_value}'. Use true, false, or null."
        )

    if annotation is bool or isinstance(curr_val, bool):
        val_lower = raw_value.strip().lower()
        if val_lower in ("true", "1", "yes", "on"):
            return True
        if val_lower in ("false", "0", "no", "off"):
            return False
        raise ValueError(f"Invalid boolean value '{raw_value}'. Use true or false.")

    if origin in (set, list) or isinstance(curr_val, (set, list)):
        target_is_set = origin is set or isinstance(curr_val, set)
        stripped = raw_value.strip()
        if stripped.startswith("["):
            parsed = json.loads(stripped)
            if not isinstance(parsed, list):
                raise ValueError("JSON collection input must be a JSON array.")
            return set(parsed) if target_is_set else parsed
        items = [item.strip() for item in raw_value.split(",") if item.strip()]
        return set(items) if target_is_set else items

    if origin is dict or annotation is dict or isinstance(curr_val, dict):
        parsed = json.loads(raw_value.strip())
        if not isinstance(parsed, dict):
            raise ValueError("Mapping configuration input must be a JSON object.")
        return parsed

    if annotation is int or (
        isinstance(curr_val, int) and not isinstance(curr_val, bool)
    ):
        return int(raw_value)

    if annotation is float or isinstance(curr_val, float):
        return float(raw_value)

    return raw_value


def handle_config_command(args: argparse.Namespace, settings: AppSettings):
    """View or update application settings."""
    import json

    from app.core.text_utils import redact_proxy_url, sanitize_secret_patterns

    apply_global_cli_flags(settings, args)
    json_output = bool(getattr(args, "json", False))

    if getattr(args, "list_profiles", False):
        from app.core.rule_scopes import (
            list_profile_names,
            resolve_profile_display_label,
        )

        profiles = list_profile_names()
        active_label = resolve_profile_display_label(settings)
        if json_output:
            payload = {
                "active_profile": active_label,
                "profiles": profiles,
            }
            sys.stdout.write(json.dumps(payload, indent=2) + "\n")
            sys.stdout.flush()
        else:
            quiet = getattr(args, "quiet", False)
            if not quiet:
                print(
                    f"Active Profile: {active_label}",
                    file=sys.stderr,
                )
            if profiles:
                for name in profiles:
                    marker = " (active)" if name.lower() == active_label.lower() else ""
                    print(f"{name}{marker}")
            elif not quiet:
                print("No named configuration profiles found.")
        sys.exit(0)

    restart_required_keys: list[str] = []
    if getattr(args, "set", None):
        from app.config import DAEMON_RESTART_REQUIRED_KEYS

        for key, value in args.set:
            key_upper = key.upper()
            if hasattr(settings._settings_model, key_upper):
                curr_val = getattr(settings, key_upper)
                try:
                    new_val = _parse_config_cli_value(key_upper, value, curr_val)
                    setattr(settings, key_upper, new_val)
                    settings.flush()
                    if (
                        key_upper in DAEMON_RESTART_REQUIRED_KEYS
                        and key_upper not in restart_required_keys
                    ):
                        restart_required_keys.append(key_upper)
                except Exception as ex:
                    if key_upper == "PROXY":
                        display_value = redact_proxy_url(value)
                        err_text = sanitize_secret_patterns(str(ex))
                        if value and display_value != value:
                            err_text = err_text.replace(value, display_value)
                    else:
                        display_value = value
                        err_text = str(ex)
                    emit_cli_error(
                        f"Error: Failed to set configuration key '{key_upper}' to '{display_value}': {err_text}",
                        json_mode=json_output,
                        exit_code=1,
                    )
            else:
                emit_cli_error(
                    f"Error: Unknown configuration key '{key}'.",
                    json_mode=json_output,
                    exit_code=1,
                )

    quiet = getattr(args, "quiet", False)
    if restart_required_keys and not quiet:
        keys_str = ", ".join(restart_required_keys)
        print(
            f"Note: Changes to {keys_str} require restarting any running daemon to take effect.",
            file=sys.stderr,
        )
    settings_dict = settings._settings_model.model_dump(mode="json")
    if isinstance(settings_dict.get("PROXY"), str) and settings_dict["PROXY"]:
        settings_dict["PROXY"] = redact_proxy_url(settings_dict["PROXY"])
    if json_output:
        sys.stdout.write(json.dumps(settings_dict, indent=2) + "\n")
        sys.stdout.flush()
    else:
        if not quiet:
            print("Application Settings:", file=sys.stderr)
        for k, v in settings_dict.items():
            print(f"  {k}: {v}")

    sys.exit(0)


def _collect_daemon_forward_args(args: argparse.Namespace) -> list[str]:
    """Build CLI override flags to forward to a detached daemon child process."""
    return serialize_daemon_override_args(args)


def _print_daemon_control_result(action: str, res: dict[str, Any]) -> None:
    """Print human-readable output for a single daemon control RPC response."""
    import json

    if action == "status":
        print(f"Daemon Status (PID: {res.get('pid')}):")
        print(f"  Status: {str(res.get('status', '')).upper()}")
        print(f"  Base Directory: {res.get('base_dir')}")
        print(f"  Uptime: {res.get('uptime_seconds')}s")
        print(
            f"  Queue Depth: {res.get('queue_depth')} / {res.get('max_queue_capacity')}"
        )
        print(f"  Active Workers: {res.get('active_workers')}")
        print(f"  Relocating Files: {res.get('is_moving')}")
        print(f"  Active Triage Paths: {res.get('active_triage_paths') or 'None'}")
    elif action == "health":
        print("Daemon Health Check:")
        print(f"  Health Status: {str(res.get('status', '')).upper()}")
        print(f"  PID: {res.get('pid')}")
        print(f"  Queue Depth: {res.get('queue_depth')}")
        print(f"  Queue Full: {res.get('queue_full')}")
        print(f"  Uptime: {res.get('uptime_seconds')}s")
        last_error = res.get("last_error")
        if last_error:
            print(f"  Last Error: {last_error}")
    elif action == "metrics":
        print("Daemon Metrics:")
        print(f"  Events Enqueued: {res.get('events_enqueued')}")
        print(f"  Events Processed: {res.get('events_processed')}")
        print(f"  Queue Depth: {res.get('queue_depth')}")
        print(f"  Active Workers: {res.get('active_workers')}")
        print(f"  Uptime: {res.get('uptime_seconds')}s")
    elif action == "events":
        events = res.get("events") or []
        if not events:
            print("No recent daemon events.")
            return
        total_buffered = res.get("total_buffered", len(events))
        print(f"Recent Daemon Events ({len(events)} of {total_buffered} buffered):")
        for entry in events:
            if not isinstance(entry, dict):
                continue
            ts = str(entry.get("timestamp", "") or "")
            outcome = str(entry.get("outcome", "unknown") or "unknown").upper()
            fp = str(entry.get("file_path", "") or "")
            reason = str(entry.get("reason", "") or "")
            parts = [f"[{ts}] {outcome}" if ts else outcome]
            if fp:
                parts.append(fp)
            if reason:
                parts.append(reason)
            print(f"  {' | '.join(parts)}")
    elif action == "pause":
        print(f"Daemon paused successfully ({res.get('message')}).")
    elif action == "resume":
        print(f"Daemon resumed successfully ({res.get('message')}).")
    elif action == "stop":
        print(f"Daemon shutdown initiated ({res.get('message')}).")
    else:
        print(json.dumps(_serialize_json_payload(res), indent=2))


def _print_daemon_batch_result(result: dict[str, Any]) -> None:
    """Print human-readable per-folder output for batch daemon commands."""
    action = str(result.get("action", "daemon"))
    total = int(result.get("total", 0))
    succeeded = int(result.get("succeeded", 0))
    skipped = int(result.get("skipped", 0))
    failed = int(result.get("failed", 0))
    items = result.get("results") or []

    if total == 0:
        if action in {"start", "run-all"}:
            print("No watched directories configured in WATCH_DIRECTORIES.")
        else:
            print("No active or configured watchdog daemons found.")
        return

    print(
        f"Daemon {action} --all summary: {succeeded} succeeded, {skipped} skipped, {failed} failed (total {total}):"
    )
    for item in items:
        if not isinstance(item, dict):
            continue
        folder = item.get("base_dir", "")
        status = str(item.get("status", "unknown")).upper()
        pid = item.get("pid")
        reason = item.get("reason")
        error = item.get("error")
        details: list[str] = []
        if pid is not None:
            details.append(f"PID {pid}")
        if action == "run-all" and "moved_count" in item:
            details.append(f"moved={item.get('moved_count', 0)}")
        if reason:
            details.append(str(reason))
        if error:
            details.append(f"error: {error}")
        suffix = f" ({', '.join(details)})" if details else ""
        print(f"  [{status}] {folder}{suffix}")
    recovery_hint = result.get("recovery_hint")
    if isinstance(recovery_hint, str) and recovery_hint:
        print(f"Hint: {recovery_hint}", file=sys.stderr)


def _emit_daemon_batch_result(
    batch_res: dict[str, Any],
    *,
    json_output: bool,
) -> None:
    """Emit a daemon batch result payload and exit according to the shared batch outcome contract."""
    succeeded = max(0, int(batch_res.get("succeeded", 0) or 0))
    skipped = max(0, int(batch_res.get("skipped", 0) or 0))
    failed = max(0, int(batch_res.get("failed", 0) or 0))
    items = batch_res.get("results") or []
    partial_folders = sum(
        1
        for item in items
        if isinstance(item, dict)
        and (
            item.get("status") == "partial"
            or (
                int(item.get("failed_count", 0) or 0) > 0
                and (
                    int(item.get("moved_count", 0) or 0)
                    + int(item.get("quarantined_count", 0) or 0)
                    + int(item.get("staged_count", 0) or 0)
                    + int(item.get("trashed_count", 0) or 0)
                )
                > 0
            )
        )
    )
    batch_outcome = resolve_batch_outcome(
        succeeded_count=succeeded + skipped + partial_folders,
        failed_count=failed,
    )
    payload = dict(batch_res)
    payload["status"] = batch_outcome.status
    if json_output:
        sys.stdout.write(json.dumps(_serialize_json_payload(payload), indent=2) + "\n")
        sys.stdout.flush()
    else:
        _print_daemon_batch_result(payload)
    if batch_outcome.exit_code != EXIT_SUCCESS:
        sys.exit(batch_outcome.exit_code)


def _print_autostart_result(subaction: str, res: dict[str, Any]) -> None:
    """Print human-readable output for daemon autostart commands."""
    enabled = bool(res.get("enabled", False))
    backend = res.get("backend", "unknown")
    path = res.get("path")
    failed = subaction == "enable" and (
        res.get("status") == "failed" or res.get("registered") is False
    )
    if subaction == "status":
        state = "ENABLED" if enabled else "DISABLED"
        print(f"Daemon Login Autostart: {state} (backend: {backend})")
        if enabled and path:
            print(f"  Definition: {path}")
        if enabled and res.get("command"):
            print(f"  Command: {' '.join(str(x) for x in res['command'])}")
    elif subaction == "enable":
        if failed:
            print(
                f"Failed to enable user-level daemon login autostart ({backend}).",
                file=sys.stderr,
            )
        else:
            print(f"Enabled user-level daemon login autostart ({backend}).")
            if path:
                print(f"  Definition: {path}")
    else:
        print(f"Disabled user-level daemon login autostart ({backend}).")
    for warn in res.get("warnings") or []:
        print(f"  Warning: {warn}", file=sys.stderr)


def _print_schedule_result(subaction: str, res: dict[str, Any]) -> None:
    """Print human-readable output for daemon schedule commands."""
    enabled = bool(res.get("enabled", False))
    backend = res.get("backend", "unknown")
    path = res.get("path")
    failed = subaction == "set" and (
        res.get("status") == "failed" or res.get("registered") is False
    )
    if subaction == "status":
        state = "ENABLED" if enabled else "DISABLED"
        print(f"Daemon Scheduled Sweep: {state} (backend: {backend})")
        if enabled:
            print(
                f"  Cadence: {res.get('interval')} (time: {res.get('time')}, day: {res.get('day')})"
            )
            if path:
                print(f"  Definition: {path}")
    elif subaction == "set":
        if failed:
            print(
                f"Failed to schedule user-level daemon sweep ({backend}).",
                file=sys.stderr,
            )
        else:
            print(
                f"Scheduled user-level daemon sweep: {res.get('interval')} "
                f"(time: {res.get('time')}, day: {res.get('day')}, backend: {backend})."
            )
            if path:
                print(f"  Definition: {path}")
    else:
        print(f"Cleared user-level daemon scheduled sweep ({backend}).")
    for warn in res.get("warnings") or []:
        print(f"  Warning: {warn}", file=sys.stderr)


def _persist_watch_directory_entry(
    validated_dir: str,
    settings: AppSettings,
) -> tuple[bool, list[str]]:
    """Add validated_dir to settings.WATCH_DIRECTORIES deduplicated and flush if changed."""
    from app.core.daemon import resolve_watch_directories
    from app.core.ipc import normalize_watch_path

    norm_dir = normalize_watch_path(validated_dir)
    norm_key = os.path.normcase(norm_dir)
    current = resolve_watch_directories(settings)
    if any(os.path.normcase(p) == norm_key for p in current):
        return False, current
    updated = [*current, norm_dir]
    settings.WATCH_DIRECTORIES = updated
    if hasattr(settings, "flush") and callable(settings.flush):
        settings.flush()
    return True, updated


def handle_daemon_command(args: argparse.Namespace, settings: AppSettings):
    """Launch or send control commands to persistent directory-watching daemon."""
    import asyncio
    import json
    import time
    from pathlib import Path

    apply_config_overrides(settings, args)
    json_output = bool(getattr(args, "json", False))

    known_actions = (
        "start",
        "stop",
        "status",
        "pause",
        "resume",
        "health",
        "metrics",
        "events",
        "list",
        "watch",
        "run-all",
        "autostart",
        "schedule",
    )
    known_action_set = set(known_actions)

    first_arg = getattr(args, "action", None)
    positional_dir = getattr(args, "directory", None)
    extra_value = getattr(args, "value", None)
    target_flag = getattr(args, "target", None)
    use_all = bool(getattr(args, "all", False))

    if not first_arg:
        emit_cli_error(
            f"Error: Missing daemon action. Expected one of: {', '.join(known_actions)}.",
            json_mode=json_output,
            exit_code=1,
        )
        return

    if first_arg not in known_action_set:
        emit_cli_error(
            f"Error: Unknown daemon action '{first_arg}'. Expected one of: {', '.join(known_actions)}.",
            json_mode=json_output,
            exit_code=1,
        )
        return

    action = str(first_arg)

    if action == "watch":
        subaction = str(positional_dir or "").strip().lower()
        if subaction not in {"list", "add", "remove"}:
            emit_cli_error(
                "Error: 'daemon watch' requires one of: list, add, remove.",
                json_mode=json_output,
                exit_code=1,
            )
            return
        from app.core.daemon import (
            resolve_watch_directories,
            validate_watch_directory,
        )
        from app.core.ipc import normalize_watch_path

        if subaction == "list":
            watch_dirs = resolve_watch_directories(settings)
            if json_output:
                sys.stdout.write(
                    json.dumps(
                        _serialize_json_payload(
                            {
                                "action": "watch",
                                "subaction": "list",
                                "watch_directories": watch_dirs,
                                "count": len(watch_dirs),
                            }
                        ),
                        indent=2,
                    )
                    + "\n"
                )
                sys.stdout.flush()
                return
            if not watch_dirs:
                print("No watched directories configured in WATCH_DIRECTORIES.")
                return
            print(f"Configured Watched Directories ({len(watch_dirs)}):")
            for entry in watch_dirs:
                print(f"  {entry}")
            return

        raw_dir = str(extra_value or target_flag or "").strip()
        if not raw_dir:
            emit_cli_error(
                f"Error: 'daemon watch {subaction}' requires a target directory.",
                json_mode=json_output,
                exit_code=1,
            )
            return

        if subaction == "add":
            try:
                validated_dir = validate_watch_directory(raw_dir, settings)
                added, updated = _persist_watch_directory_entry(validated_dir, settings)
            except (ValueError, OSError, RuntimeError) as err:
                emit_cli_error(f"Error: {err}", json_mode=json_output, exit_code=1)
                return
            norm_dir = normalize_watch_path(validated_dir)
            if json_output:
                sys.stdout.write(
                    json.dumps(
                        _serialize_json_payload(
                            {
                                "action": "watch",
                                "subaction": "add",
                                "directory": norm_dir,
                                "added": added,
                                "watch_directories": updated,
                                "count": len(updated),
                            }
                        ),
                        indent=2,
                    )
                    + "\n"
                )
                sys.stdout.flush()
                return
            if added:
                print(f"Added watched directory: {norm_dir}")
            else:
                print(f"Watched directory already configured: {norm_dir}")
            return

        # subaction == "remove"
        norm_dir = normalize_watch_path(raw_dir)
        norm_key = os.path.normcase(norm_dir)
        current = resolve_watch_directories(settings)
        updated = [p for p in current if os.path.normcase(p) != norm_key]
        removed = len(updated) != len(current)
        if removed:
            try:
                settings.WATCH_DIRECTORIES = updated
                if hasattr(settings, "flush") and callable(settings.flush):
                    settings.flush()
            except (ValueError, OSError, RuntimeError) as err:
                emit_cli_error(f"Error: {err}", json_mode=json_output, exit_code=1)
                return
        if json_output:
            sys.stdout.write(
                json.dumps(
                    _serialize_json_payload(
                        {
                            "action": "watch",
                            "subaction": "remove",
                            "directory": norm_dir,
                            "removed": removed,
                            "watch_directories": updated,
                            "count": len(updated),
                        }
                    ),
                    indent=2,
                )
                + "\n"
            )
            sys.stdout.flush()
            return
        if removed:
            print(f"Removed watched directory: {norm_dir}")
        else:
            print(f"Watched directory not configured: {norm_dir}")
        return

    if action == "autostart":
        subaction = str(positional_dir or "").strip().lower()
        if subaction not in {"enable", "disable", "status"}:
            emit_cli_error(
                "Error: 'daemon autostart' requires one of: enable, disable, status.",
                json_mode=json_output,
                exit_code=1,
            )
            return
        from app.core.os_scheduler import (
            disable_autostart,
            enable_autostart,
            get_autostart_status,
        )

        backend = str(getattr(args, "backend", "auto") or "auto")
        settings_file = getattr(args, "settings_file", None)
        try:
            if subaction == "enable":
                res = enable_autostart(
                    settings,
                    settings_file=settings_file,
                    backend=backend,
                )
            elif subaction == "disable":
                res = disable_autostart()
            else:
                res = get_autostart_status()
        except (OSError, ValueError, RuntimeError) as err:
            emit_cli_error(f"Error: {err}", json_mode=json_output, exit_code=1)
            return
        failed = subaction == "enable" and (
            res.get("status") == "failed" or res.get("registered") is False
        )
        if json_output:
            sys.stdout.write(json.dumps(_serialize_json_payload(res), indent=2) + "\n")
            sys.stdout.flush()
            if failed:
                sys.exit(1)
            return
        _print_autostart_result(subaction, res)
        if failed:
            sys.exit(1)
        return

    if action == "schedule":
        subaction = str(positional_dir or "").strip().lower()
        if subaction not in {"set", "clear", "status"}:
            emit_cli_error(
                "Error: 'daemon schedule' requires one of: set, clear, status.",
                json_mode=json_output,
                exit_code=1,
            )
            return
        from app.core.os_scheduler import (
            clear_schedule,
            get_schedule_status,
            set_schedule,
        )

        settings_file = getattr(args, "settings_file", None)
        try:
            if subaction == "set":
                interval = str(extra_value or "").strip()
                if not interval:
                    emit_cli_error(
                        "Error: 'daemon schedule set' requires an interval (every-30m, hourly, daily, weekly).",
                        json_mode=json_output,
                        exit_code=1,
                    )
                    return
                res = set_schedule(
                    interval,
                    settings,
                    time_str=str(getattr(args, "time", "02:00") or "02:00"),
                    day=str(getattr(args, "day", "sun") or "sun"),
                    settings_file=settings_file,
                )
            elif subaction == "clear":
                res = clear_schedule()
            else:
                res = get_schedule_status()
        except (OSError, ValueError, RuntimeError) as err:
            emit_cli_error(f"Error: {err}", json_mode=json_output, exit_code=1)
            return
        failed = subaction == "set" and (
            res.get("status") == "failed" or res.get("registered") is False
        )
        if json_output:
            sys.stdout.write(json.dumps(_serialize_json_payload(res), indent=2) + "\n")
            sys.stdout.flush()
            if failed:
                sys.exit(1)
            return
        _print_schedule_result(subaction, res)
        if failed:
            sys.exit(1)
        return

    if action == "run-all":
        _validate_headless_duplicate_mode(args, settings)
        from app.core.daemon import run_all_watch_directories

        dry_run = bool(getattr(args, "dry_run", False))
        flush_trash = bool(getattr(args, "flush_trash", False))
        batch_res = run_all_watch_directories(
            settings,
            dry_run=dry_run,
            flush_trash=flush_trash,
        )
        _emit_daemon_batch_result(batch_res, json_output=json_output)
        return

    explicit_dir: str | None = None
    if target_flag and positional_dir:
        resolved_flag = Path(os.path.expanduser(str(target_flag))).resolve()
        resolved_pos = Path(os.path.expanduser(str(positional_dir))).resolve()
        if resolved_flag != resolved_pos:
            emit_cli_error(
                f"Error: Conflicting target directories '{positional_dir}' and '--target {target_flag}'.",
                json_mode=json_output,
                exit_code=1,
            )
            return
        explicit_dir = str(resolved_flag)
    elif target_flag:
        explicit_dir = str(target_flag)
    elif positional_dir:
        explicit_dir = str(positional_dir)

    if use_all:
        if explicit_dir:
            emit_cli_error(
                "Error: Cannot combine '--all' with an explicit target directory.",
                json_mode=json_output,
                exit_code=1,
            )
            return
        if action == "start":
            _validate_headless_duplicate_mode(args, settings)
            if bool(getattr(args, "foreground", False)):
                emit_cli_error(
                    "Error: '--foreground' cannot be used with 'daemon start --all'.",
                    json_mode=json_output,
                    exit_code=1,
                )
                return
            ignored_flags = collect_non_daemon_override_flags(args)
            if ignored_flags:
                joined = ", ".join(ignored_flags)
                verb = "has" if len(ignored_flags) == 1 else "have"
                print(
                    f"Warning: {joined} {verb} no effect with 'daemon start' and will be ignored.",
                    file=sys.stderr,
                )
            forwarded = _collect_daemon_forward_args(args)
            from app.core.daemon import start_all_daemons

            batch_res = start_all_daemons(settings, extra_args=forwarded)
            _emit_daemon_batch_result(batch_res, json_output=json_output)
            return
        if action in {"stop", "pause", "resume"}:
            from app.core.daemon import control_all_daemons

            batch_res = control_all_daemons(action, settings)
            _emit_daemon_batch_result(batch_res, json_output=json_output)
            return
        emit_cli_error(
            f"Error: '--all' is only supported with start, stop, pause, or resume (not '{action}').",
            json_mode=json_output,
            exit_code=1,
        )
        return

    if action == "list":
        from app.core.ipc import list_active_daemons

        active = list_active_daemons(prune_stale=True)
        if json_output:
            sys.stdout.write(
                json.dumps(
                    _serialize_json_payload({"daemons": active, "count": len(active)}),
                    indent=2,
                )
                + "\n"
            )
            sys.stdout.flush()
            return
        if not active:
            print("No active watchdog daemons running.")
            return
        print(f"Active Watchdog Daemons ({len(active)}):")
        for entry in active:
            print(f"  PID {entry.get('pid')} | {entry.get('base_dir')}")
        return

    if action == "start":
        _validate_headless_duplicate_mode(args, settings)
        if not explicit_dir:
            emit_cli_error(
                "Error: 'daemon start' requires an explicit target directory (e.g. 'smart-autosorter daemon start ~/Downloads' or '--target ~/Downloads').",
                json_mode=json_output,
                exit_code=1,
            )
            return
        from app.core.daemon import (
            spawn_detached_daemon,
            start_daemon,
            validate_watch_directory,
        )

        try:
            validated_dir = validate_watch_directory(explicit_dir, settings)
        except ValueError as err:
            emit_cli_error(
                f"Error: {err}",
                json_mode=json_output,
                exit_code=1,
            )
            return

        if not bool(getattr(args, "no_save", False)):
            try:
                _persist_watch_directory_entry(validated_dir, settings)
            except (ValueError, OSError, RuntimeError) as err:
                emit_cli_error(
                    f"Error: Failed to persist watched directory: {err}",
                    json_mode=json_output,
                    exit_code=1,
                )
                return

        ignored_flags = collect_non_daemon_override_flags(args)
        if ignored_flags:
            joined = ", ".join(ignored_flags)
            verb = "has" if len(ignored_flags) == 1 else "have"
            print(
                f"Warning: {joined} {verb} no effect with 'daemon start' and will be ignored.",
                file=sys.stderr,
            )

        if bool(getattr(args, "foreground", False)):
            if json_output:
                sys.stdout.write(
                    json.dumps(
                        _serialize_json_payload(
                            {
                                "status": "starting",
                                "mode": "foreground",
                                "pid": os.getpid(),
                                "base_dir": validated_dir,
                            }
                        ),
                        indent=2,
                    )
                    + "\n"
                )
                sys.stdout.flush()
            else:
                print(
                    f"Daemon starting in foreground (PID: {os.getpid()}) watching '{validated_dir}'.",
                    flush=True,
                )
            try:
                start_daemon(settings, validated_dir)
            except (ValueError, RuntimeError, OSError) as err:
                emit_cli_error(
                    f"Error: {err}",
                    json_mode=json_output,
                    exit_code=1,
                )
            return

        try:
            forwarded = _collect_daemon_forward_args(args)
            if "--no-save" not in forwarded:
                forwarded = [*forwarded, "--no-save"]
            started_info = spawn_detached_daemon(
                validated_dir, settings, extra_args=forwarded
            )
        except (ValueError, RuntimeError, OSError) as err:
            emit_cli_error(
                f"Error: {err}",
                json_mode=json_output,
                exit_code=1,
            )
            return

        if json_output:
            sys.stdout.write(
                json.dumps(_serialize_json_payload(started_info), indent=2) + "\n"
            )
            sys.stdout.flush()
        else:
            print(
                f"Daemon started (PID: {started_info.get('pid')}) watching '{started_info.get('base_dir')}'."
            )
        return

    is_watch = bool(getattr(args, "watch", False))

    events_limit: int | None = None
    if action == "events":
        raw_limit = getattr(args, "limit", None)
        if raw_limit is not None:
            if (
                isinstance(raw_limit, bool)
                or not isinstance(raw_limit, int)
                or raw_limit < 0
            ):
                emit_cli_error(
                    "Error: '--limit' must be a non-negative integer.",
                    json_mode=json_output,
                    exit_code=1,
                )
                return
            events_limit = raw_limit

    from app.core.ipc import (
        DaemonIPCClient,
        _apply_prefetched_pid_info,
        _send_batch_ipc_commands,
        list_active_daemons,
    )

    active_records: list[dict[str, Any] | None]
    if explicit_dir:
        target_paths = [Path(os.path.expanduser(explicit_dir)).resolve()]
        active_records = [None]
    else:
        active = list_active_daemons(prune_stale=True)
        if not active:
            emit_cli_error(
                "No active watchdog daemons found.",
                json_mode=json_output,
                exit_code=1,
            )
            return
        if len(active) == 1:
            target_paths = [Path(str(active[0]["base_dir"]))]
            active_records = [active[0]]
        elif action in {"status", "health", "metrics", "events"} and not is_watch:
            target_paths = [Path(str(entry["base_dir"])) for entry in active]
            active_records = list(active)
        else:
            active_dirs = ", ".join(str(entry["base_dir"]) for entry in active)
            emit_cli_error(
                f"Multiple active watchdog daemons found ({active_dirs}). Specify one with --target <directory>.",
                json_mode=json_output,
                exit_code=1,
            )
            return

    if action == "status" and is_watch:
        target_path = target_paths[0]
        client = DaemonIPCClient(str(target_path))
        if not json_output:
            print(
                f"Monitoring daemon status telemetry for '{target_path}' (Press Ctrl+C to exit)..."
            )
        try:
            while True:
                try:
                    res = asyncio.run(client.send_command("status"))
                    if json_output:
                        sys.stdout.write(
                            json.dumps(_serialize_json_payload(res)) + "\n"
                        )
                        sys.stdout.flush()
                    else:
                        status_str = str(res.get("status", "unknown")).upper()
                        pid = res.get("pid", "unknown")
                        qd = res.get("queue_depth", 0)
                        max_cap = res.get("max_queue_capacity", 1000)
                        workers = res.get("active_workers", 0)
                        uptime = res.get("uptime_seconds", 0)
                        triages = res.get("active_triage_paths", [])
                        print(
                            f"[{time.strftime('%H:%M:%S')}] Status: {status_str} (PID {pid}) | Queue: {qd}/{max_cap} | Workers: {workers} | Uptime: {uptime}s | Active Triage: {len(triages)}"
                        )
                except Exception as err:
                    print(f"Error querying daemon status: {err}", file=sys.stderr)
                time.sleep(1.0)
        except KeyboardInterrupt:
            if not json_output:
                print("\nStopped watch monitoring.")
            sys.exit(0)

    rpc_method = "recent_events" if action == "events" else action
    rpc_params: dict[str, Any] | None = (
        {"limit": events_limit}
        if action == "events" and events_limit is not None
        else None
    )

    try:
        if len(target_paths) == 1:
            client = DaemonIPCClient(str(target_paths[0]))
            _apply_prefetched_pid_info(client, active_records[0])
            res = asyncio.run(
                client.send_command(rpc_method, params=rpc_params)
                if rpc_params is not None
                else client.send_command(rpc_method)
            )
            if json_output:
                sys.stdout.write(
                    json.dumps(_serialize_json_payload(res), indent=2) + "\n"
                )
                sys.stdout.flush()
                return
            _print_daemon_control_result(action, res)
        else:
            batch_targets = [
                (str(tp), record)
                for tp, record in zip(target_paths, active_records, strict=True)
            ]
            results: list[dict[str, Any]] = asyncio.run(
                _send_batch_ipc_commands(
                    batch_targets,
                    rpc_method,
                    params=rpc_params,
                )
            )
            if json_output:
                sys.stdout.write(
                    json.dumps(
                        _serialize_json_payload(
                            {"daemons": results, "count": len(results)}
                        ),
                        indent=2,
                    )
                    + "\n"
                )
                sys.stdout.flush()
                return
            for idx, item in enumerate(results):
                if idx > 0:
                    print()
                _print_daemon_control_result(action, item)
    except Exception as e:
        emit_cli_error(
            str(e),
            json_mode=json_output,
            exit_code=1,
        )


def handle_undo_command(args: argparse.Namespace, settings: AppSettings):
    """Execute undo subcommand for session rollback or listing history records."""
    from app.cli.undo_cli import execute_undo_command
    from app.core.session_catalog import list_sessions as _list_sessions

    list_sessions_fn = globals().get("list_sessions") or _list_sessions

    execute_undo_command(
        args,
        settings,
        apply_overrides_fn=apply_global_cli_flags,
        list_sessions_fn=list_sessions_fn,
    )


def handle_drop_command(args: argparse.Namespace, settings: AppSettings):
    """Execute drop triage on specified target files or directories or launch TUI dropzone."""
    import json

    apply_config_overrides(settings, args)
    json_output = getattr(args, "json", False)

    raw_p = getattr(args, "paths", None)
    dest_arg = getattr(args, "dest_dir", None)
    dir_arg = getattr(args, "directory", None)
    resolved_dest_arg: str | None = (
        str(Path(dest_arg).expanduser().resolve())
        if dest_arg and str(dest_arg).strip()
        else None
    )
    init_dir: str | None = None
    if resolved_dest_arg:
        init_dir = resolved_dest_arg
    elif dir_arg:
        abs_dir = os.path.abspath(os.path.expanduser(str(dir_arg)))
        init_dir = abs_dir if os.path.isdir(abs_dir) else os.path.dirname(abs_dir)
    elif raw_p:
        first_clean = str(raw_p[0]).strip().strip("'\"")
        if first_clean:
            abs_first = os.path.abspath(os.path.expanduser(first_clean))
            init_dir = (
                abs_first if os.path.isdir(abs_first) else os.path.dirname(abs_first)
            )

    _maybe_launch_tui(
        args,
        settings,
        init_dir,
        open_dropzone=True,
        initial_drop_paths=list(raw_p) if raw_p else [],
        initial_dest_dir=resolved_dest_arg,
    )
    _validate_headless_duplicate_mode(args, settings)

    if getattr(args, "preset", None):
        print(
            "Warning: --preset has no effect with drop; it sorts the paths you give it.",
            file=sys.stderr,
        )

    raw_paths = getattr(args, "paths", [])
    if not raw_paths:
        emit_cli_error(
            "Headless 'drop' requires at least one target path.",
            json_mode=json_output,
            exit_code=2,
            hint=(
                "Provide one or more file/directory paths, or run "
                "'smart-autosorter drop --tui' to open the DropZone."
            ),
        )

    from app.core.pipeline import DropBatchCoordinator

    coordinator = DropBatchCoordinator(settings)
    dest_dir = getattr(args, "dest_dir", None)
    validated_paths, issues, resolved_dest, dest_err = coordinator.validate(
        raw_paths, dest_dir=dest_dir
    )
    missing_issue = next((i for i in issues if i.reason == "missing"), None)
    if missing_issue is not None:
        emit_cli_error(
            f"Error: Target path '{missing_issue.clean_path}' does not exist.",
            json_mode=json_output,
            exit_code=1,
        )
    protected_issue = next((i for i in issues if i.reason == "protected"), None)
    if protected_issue is not None:
        emit_cli_error(
            f"Error: Target path '{protected_issue.clean_path}' is protected.",
            json_mode=json_output,
            exit_code=1,
        )

    if not validated_paths:
        blocked_detail = next(
            (
                i
                for i in issues
                if i.detail
                in (
                    "app_bundle",
                    "package_bundle",
                    "project_dir",
                    "ignored_dir",
                    "sortifyignore",
                    "active_write",
                    "transient_lock",
                    "quarantine",
                    "ignored_extension",
                )
            ),
            None,
        )
        reason_msg = "Error: No valid target paths to process."
        if blocked_detail is not None:
            if blocked_detail.detail == "app_bundle":
                reason_msg = f"Error: Application bundle '{blocked_detail.clean_path}' cannot be sorted."
            elif blocked_detail.detail == "package_bundle":
                reason_msg = f"Error: macOS document package '{blocked_detail.clean_path}' cannot be sorted."
            elif blocked_detail.detail == "project_dir":
                reason_msg = (
                    f"Error: Code repository '{blocked_detail.clean_path}' cannot be sorted "
                    "while PROTECT_PROJECT_DIRS is enabled."
                )
            elif blocked_detail.detail == "ignored_dir":
                reason_msg = f"Error: Ignored directory '{blocked_detail.clean_path}' cannot be sorted."
            elif blocked_detail.detail == "sortifyignore":
                reason_msg = f"Error: Path '{blocked_detail.clean_path}' is excluded by .sortifyignore."
            elif blocked_detail.detail == "active_write":
                reason_msg = (
                    f"Error: File '{blocked_detail.clean_path}' is currently being written to "
                    "and cannot be sorted."
                )
            elif blocked_detail.detail == "transient_lock":
                reason_msg = f"Error: Transient lock file '{blocked_detail.clean_path}' cannot be sorted."
            elif blocked_detail.detail == "quarantine":
                reason_msg = f"Error: Quarantine folder '{blocked_detail.clean_path}' cannot be sorted."
            elif blocked_detail.detail == "ignored_extension":
                reason_msg = f"Error: Ignored file extension '{blocked_detail.clean_path}' cannot be sorted."
        emit_cli_error(
            reason_msg,
            json_mode=json_output,
            exit_code=1,
        )

    if dest_err == "protected":
        emit_cli_error(
            f"Error: Destination path '{dest_dir}' is protected.",
            json_mode=json_output,
            exit_code=1,
        )
    if dest_err == "not_directory":
        emit_cli_error(
            f"Error: Destination path '{dest_dir}' is not a directory.",
            json_mode=json_output,
            exit_code=1,
        )

    dry_run = getattr(args, "dry_run", False)
    flush_trash = bool(getattr(args, "flush_trash", False))
    quiet = getattr(args, "quiet", False)

    batch_plan = coordinator.plan_batch(validated_paths, dest_dir=resolved_dest)
    if getattr(args, "export_report", None):
        from app.core.pipeline import _merge_rerooted_plans_into_dest

        if batch_plan.resolved_dest and batch_plan.unified_plan is not None:
            export_plan: Any = batch_plan.unified_plan
            export_base_dir = batch_plan.resolved_dest
        elif len(batch_plan.groups) == 1:
            export_plan = batch_plan.groups[0].plan
            export_base_dir = batch_plan.groups[0].source_root
        elif batch_plan.groups:
            export_plan = _merge_rerooted_plans_into_dest(batch_plan.groups)
            export_base_dir = batch_plan.groups[0].source_root
        else:
            export_plan = {}
            export_base_dir = resolved_dest or ""
        _maybe_export_simulation_report(
            args,
            export_plan,
            base_dir=export_base_dir,
            settings=settings,
        )

    batch_result = coordinator.execute_batch(
        batch_plan, dry_run=dry_run, flush_trash=flush_trash
    )
    processed_results = batch_result.target_results
    drop_trash_errors = dict((batch_result.trash_handoff or {}).get("errors") or {})
    failed_entries = list(batch_result.failed)
    failed_count = (
        0 if dry_run else max(int(batch_result.failed_count or 0), len(failed_entries))
    )
    if dry_run:
        drop_status = STATUS_SUCCESS
        exit_code = EXIT_SUCCESS
        recovery_hint: str | None = None
    else:
        succeeded_count = (
            batch_result.moved_count
            + batch_result.staged_count
            + batch_result.trashed_count
        )
        batch_outcome = resolve_batch_outcome(
            succeeded_count=succeeded_count,
            failed_count=failed_count,
        )
        drop_status = batch_outcome.status
        exit_code = batch_outcome.exit_code
        recovery_hint = (
            build_ledger_retry_hint(batch_result.session_id)
            if failed_count > 0
            else None
        )

    result: dict[str, Any] = {
        "status": drop_status,
        "command": "drop",
        "dry_run": dry_run,
        "session_id": batch_result.session_id,
        "destination_dir": batch_result.resolved_dest,
        "processed_count": len(processed_results),
        "moved_count": batch_result.moved_count,
        "staged_count": batch_result.staged_count,
        "trashed_count": batch_result.trashed_count,
        "results": processed_results,
    }
    if dry_run:
        result["conflict_policy"] = batch_plan.conflict_policy
        result["would_move_count"] = batch_result.would_move_count
        result["would_skip_count"] = batch_result.would_skip_count
        result["warnings"] = list(batch_result.warnings)
        result["collisions"] = _serialize_json_payload(batch_result.collisions)
    elif failed_count > 0:
        result["failed_count"] = failed_count
        result["failed"] = failed_entries
        result["recovery_hint"] = recovery_hint
    if batch_result.trash_handoff:
        result["trash_handoff"] = batch_result.trash_handoff
    if drop_trash_errors:
        result["trash_errors"] = drop_trash_errors

    if json_output:
        sys.stdout.write(json.dumps(result, indent=2) + "\n")
        sys.stdout.flush()
    elif dry_run:
        if batch_result.plan_lines:
            if not quiet:
                extra_parts: list[str] = []
                if batch_result.staged_count > 0:
                    extra_parts.append(f"{batch_result.staged_count} staged")
                if batch_result.trashed_count > 0:
                    extra_parts.append(f"{batch_result.trashed_count} staged for trash")
                if batch_result.would_skip_count > 0:
                    extra_parts.append(f"{batch_result.would_skip_count} skipped")
                extra_note = f" ({', '.join(extra_parts)})" if extra_parts else ""
                print(
                    f"Would move {batch_result.would_move_count} file(s) across {len(processed_results)} target item(s){extra_note}:",
                    file=sys.stderr,
                )
            print("\n".join(batch_result.plan_lines))
        else:
            print("Nothing to sort for dropped target(s).", file=sys.stderr)
        _emit_simulation_warnings_stderr(batch_result.warnings)
        if not quiet:
            print(
                "Dry run: no files were moved. Run again without --dry-run "
                "to move them, or add --json for machine-readable output.",
                file=sys.stderr,
            )
    else:
        reversible_count = batch_result.moved_count + batch_result.staged_count
        total_handled = (
            batch_result.moved_count
            + batch_result.staged_count
            + batch_result.trashed_count
        )
        if total_handled == 0 and failed_count == 0:
            print("Nothing to sort for dropped target(s).", file=sys.stderr)
        else:
            count_parts = [f"{batch_result.moved_count} moved"]
            if batch_result.staged_count > 0:
                count_parts.append(f"{batch_result.staged_count} staged")
            if batch_result.trashed_count > 0:
                count_parts.append(f"{batch_result.trashed_count} trashed")
            if failed_count > 0:
                count_parts.append(f"{failed_count} failed")
            if batch_result.plan_lines:
                if not quiet:
                    print(
                        f"Drop triage finished ({drop_status}) for {len(processed_results)} target item(s) ({', '.join(count_parts)}):",
                        file=sys.stderr,
                    )
                print("\n".join(batch_result.plan_lines))
            elif not quiet:
                print(
                    f"Drop triage finished ({drop_status}) for {len(processed_results)} target item(s) ({', '.join(count_parts)}).",
                    file=sys.stderr,
                )
            for entry in failed_entries:
                print(
                    f"  Failed: {entry.get('source', '')}: {entry.get('reason', '')}",
                    file=sys.stderr,
                )
        for staged_p, err_msg in drop_trash_errors.items():
            print(
                f"Warning: OS Trash handoff failed for '{staged_p}': {err_msg} (kept in reversible staging).",
                file=sys.stderr,
            )
        if not quiet:
            if failed_count > 0 and recovery_hint:
                print(f"Hint: {recovery_hint}", file=sys.stderr)
            if reversible_count > 0 and batch_result.session_id:
                print(
                    "To undo this sort, run: smart-autosorter undo --latest",
                    file=sys.stderr,
                )

    sys.exit(exit_code)


_CLI_EXAMPLES = """\
examples:
  smart-autosorter                         open the full-screen TUI
  smart-autosorter sort ~/Downloads --dry-run
                                           preview the plan without moving files
  smart-autosorter sort ~/Downloads        sort the folder
  smart-autosorter undo --latest           move the last sort's files back
  smart-autosorter undo --list             list past sorts you can undo

Run 'smart-autosorter <command> --help' for a command's options.
"""


class SortifyArgumentParser(argparse.ArgumentParser):
    """Argument parser that emits structured JSON errors when --json is requested."""

    _active_cli_args: Any = None

    @staticmethod
    def _normalize_dash_option_values(raw_args: list[str]) -> list[str]:
        """Allow '--detect-original-by -created' alongside '--detect-original-by=-created'."""
        normalized: list[str] = []
        idx = 0
        while idx < len(raw_args):
            token = raw_args[idx]
            if token == "--":
                normalized.extend(raw_args[idx:])
                break
            if (
                token in ("--detect-original-by", "--max-depth", "--scan-max-depth")
                and idx + 1 < len(raw_args)
                and raw_args[idx + 1].startswith("-")
                and not raw_args[idx + 1].startswith("--")
            ):
                normalized.append(f"{token}={raw_args[idx + 1]}")
                idx += 2
                continue
            normalized.append(token)
            idx += 1
        return normalized

    def parse_known_args(
        self,
        args: Any = None,
        namespace: Any = None,
    ) -> tuple[Any, list[str]]:
        """Normalize dash-prefixed option values and validate cross-level flag rules."""
        raw_list = list(sys.argv[1:]) if args is None else list(args)
        normalized = self._normalize_dash_option_values(raw_list)
        if SortifyArgumentParser._active_cli_args is None:
            SortifyArgumentParser._active_cli_args = normalized
        ns, remaining = super().parse_known_args(args=normalized, namespace=namespace)
        validate_cross_level_cli_flags(self, ns)
        return ns, remaining

    def parse_args(
        self,
        args: Any = None,
        namespace: Any = None,
    ) -> Any:
        """Parse CLI arguments and record active arguments for error handling."""
        raw_list = list(sys.argv[1:]) if args is None else list(args)
        normalized = self._normalize_dash_option_values(raw_list)
        SortifyArgumentParser._active_cli_args = normalized
        return super().parse_args(args=normalized, namespace=namespace)

    def error(self, message: str) -> NoReturn:
        """Emit structured JSON error or standard argparse text error.

        Parameters
        ----------
        message : str
            The parser error message describing the syntax or option error.
        """
        active_args = SortifyArgumentParser._active_cli_args
        has_json = (active_args is not None and "--json" in active_args) or (
            "--json" in sys.argv
        )
        if has_json:
            emit_cli_error(message, json_mode=True, exit_code=2)
        super().error(message)


def build_parser(prog: str | None = "smart-autosorter") -> argparse.ArgumentParser:
    """Build and return the main command-line argument parser for Sortify."""
    parser = SortifyArgumentParser(
        prog=prog,
        description=(
            "Sortify: sort a folder of documents into topic\n"
            "folders, offline. Every move can be undone."
        ),
        epilog=_CLI_EXAMPLES,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "-q",
        "--quiet",
        action="store_true",
        dest="quiet",
        default=False,
        help="Suppress informational prints and non-essential progress output",
    )
    parser.add_argument(
        "--no-color",
        action="store_true",
        dest="no_color",
        default=False,
        help="Disable ANSI color and style formatting",
    )
    parser.add_argument(
        "--demo",
        action="store_true",
        default=False,
        help="Run interactive CLI demo mode",
    )
    parser.add_argument(
        "--smoke-test",
        action="store_true",
        default=False,
        help="Run automated database smoke test and exit",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        default=False,
        help="Output in structured JSON format",
    )
    parser.add_argument(
        "--daemon",
        action="store_true",
        default=False,
        help="Launch the persistent directory-watching daemon",
    )
    parser.add_argument(
        "--debug-layout",
        action="store_true",
        default=False,
        help=argparse.SUPPRESS,  # developer tool: outline UI elements
    )
    parser.add_argument(
        "--tui",
        action="store_true",
        default=False,
        help="Launch full-screen Textual TUI interface",
    )
    parser.add_argument(
        "--interactive",
        action="store_true",
        default=False,
        help="Same as --tui",
    )
    ai_consent_group = parser.add_mutually_exclusive_group()
    ai_consent_group.add_argument(
        "--accept-ai-consent",
        action="store_true",
        default=False,
        help="Pre-configure AI consent as granted and bypass onboarding wizard",
    )
    ai_consent_group.add_argument(
        "--decline-ai-consent",
        action="store_true",
        default=False,
        help="Pre-configure AI consent as declined and bypass onboarding wizard",
    )
    from app.cli.model_cli import add_model_provisioning_args

    add_model_provisioning_args(parser, suppress_default=False)
    parser.add_argument(
        "--skip-wizard",
        action="store_true",
        default=False,
        help="Bypass onboarding wizard modal during startup",
    )
    parser.add_argument(
        "--non-interactive",
        action="store_true",
        default=False,
        help="Run in non-interactive mode and bypass interactive modal dialogs",
    )
    add_settings_source_args(parser, suppress_default=False)
    parser.add_argument(
        "--duplicates",
        type=str,
        choices=["off", "review", "skip", "stage", "trash"],
        default=None,
        help="Byte-identical duplicate handling mode (off, review, skip, stage, trash; review requires --tui or --interactive)",
    )
    parser.add_argument(
        "--detect-original-by",
        type=str,
        choices=[
            "first_seen",
            "-first_seen",
            "name",
            "-name",
            "created",
            "-created",
            "lastmodified",
            "-lastmodified",
        ],
        default=None,
        help="Criterion used to select the surviving original in duplicate clusters",
    )

    subparsers: argparse._SubParsersAction = parser.add_subparsers(
        dest="subcommand", help="Available subcommands"
    )

    # Subcommand: sort
    parser_sort = subparsers.add_parser(
        "sort",
        parents=[
            build_global_subparser_parent(),
            build_sort_override_parent(),
            build_tui_launch_parent(),
        ],
        help="Run document sorting in headless batch processing mode",
    )
    parser_sort.add_argument(
        "directory", nargs="?", default=None, type=str, help="Target directory to sort"
    )
    parser_sort.add_argument(
        "--preset",
        type=str,
        choices=["demo", "downloads", "documents"],
        default=None,
        help="Use standard workspace preset directory (demo, downloads, documents)",
    )
    parser_sort.add_argument(
        "--dest-dir",
        type=str,
        default=None,
        help="Destination directory for sorted files",
    )
    from app.cli.confirmation import add_confirmation_args

    add_confirmation_args(
        parser_sort,
        yes_help="Confirm sorting and moving files without prompting",
        dry_run_help="Perform dry run analysis without executing physical moves",
    )
    parser_sort.add_argument(
        "--flush-trash",
        action="store_true",
        default=False,
        help="Export staged duplicate copies to the OS Trash after move verification",
    )

    # Subcommand: scan
    parser_scan = subparsers.add_parser(
        "scan",
        parents=[
            build_global_subparser_parent(),
            build_sort_override_parent(),
            build_tui_launch_parent(),
        ],
        help="Run directory scanning and analysis without moving files",
    )
    parser_scan.add_argument(
        "directory", nargs="?", default=None, type=str, help="Target directory to scan"
    )
    parser_scan.add_argument(
        "--preset",
        type=str,
        choices=["demo", "downloads", "documents"],
        default=None,
        help="Use standard workspace preset directory (demo, downloads, documents)",
    )

    # Subcommand: config (global flags only; rejects transient sort overrides)
    parser_config = subparsers.add_parser(
        "config",
        parents=[build_global_subparser_parent()],
        help="View or update application configuration settings",
    )
    parser_config.add_argument(
        "--show",
        action="store_true",
        help="Display current configuration settings (the default)",
    )
    parser_config.add_argument(
        "--set",
        nargs=2,
        action="append",
        metavar=("KEY", "VALUE"),
        help="Set configuration KEY to VALUE",
    )
    parser_config.add_argument(
        "--list-profiles",
        action="store_true",
        default=False,
        help="List available named configuration profiles under ~/.autosorter/profiles/",
    )

    # Subcommand: daemon
    parser_daemon = subparsers.add_parser(
        "daemon",
        parents=[build_global_subparser_parent(), build_sort_override_parent()],
        help="Launch or control persistent directory-watching daemon",
    )
    parser_daemon.add_argument(
        "action",
        nargs="?",
        default=None,
        help="Action (start, stop, status, pause, resume, health, metrics, events, list, watch, run-all, autostart, schedule)",
    )
    parser_daemon.add_argument(
        "directory",
        nargs="?",
        default=None,
        help="Directory to watch/control, or subaction for watch (list|add|remove) / autostart (enable|disable|status) / schedule (set|clear|status)",
    )
    parser_daemon.add_argument(
        "value",
        nargs="?",
        default=None,
        help="Optional subcommand value (e.g., target directory for watch add/remove, or schedule interval: every-30m, hourly, daily, weekly)",
    )
    parser_daemon.add_argument(
        "--target",
        type=str,
        default=None,
        help="Target directory to watch or control",
    )
    parser_daemon.add_argument(
        "--all",
        action="store_true",
        help="Apply start, stop, pause, or resume across all WATCH_DIRECTORIES / active daemons",
    )
    parser_daemon.add_argument(
        "--foreground",
        action="store_true",
        help="Run daemon in the foreground instead of detaching into the background",
    )
    parser_daemon.add_argument(
        "--no-save",
        action="store_true",
        default=False,
        help="Do not save the started directory to WATCH_DIRECTORIES during 'daemon start'",
    )
    parser_daemon.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Maximum number of recent daemon activity events to return for 'daemon events'",
    )
    parser_daemon.add_argument(
        "--watch",
        action="store_true",
        help="Continuously monitor status telemetry in real time",
    )
    parser_daemon.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview daemon run-all sweep without executing file moves",
    )
    parser_daemon.add_argument(
        "--flush-trash",
        action="store_true",
        default=False,
        help="Export staged duplicate copies to OS Trash during daemon run-all",
    )
    parser_daemon.add_argument(
        "--time",
        type=str,
        default="02:00",
        help="24-hour HH:MM time for daily or weekly daemon schedule set (default: 02:00)",
    )
    parser_daemon.add_argument(
        "--day",
        type=str,
        default="sun",
        help="Weekday (sun..sat) for weekly daemon schedule set (default: sun)",
    )
    parser_daemon.add_argument(
        "--backend",
        type=str,
        choices=["auto", "systemd", "xdg"],
        default="auto",
        help="Linux autostart backend override (auto, systemd, xdg)",
    )

    # Subcommand: undo (consolidated in app.cli.undo_cli; global flags only)
    from app.cli.undo_cli import register_subparser as register_undo_subparser

    register_undo_subparser(subparsers)

    # Subcommand: drop
    parser_drop = subparsers.add_parser(
        "drop",
        parents=[
            build_global_subparser_parent(),
            build_sort_override_parent(),
            build_tui_launch_parent(),
        ],
        help="Quick file drop triage receiver for target files or directories",
    )
    parser_drop.add_argument(
        "paths",
        nargs="*",
        default=[],
        type=str,
        help="Target file or directory paths to process",
    )
    parser_drop.add_argument(
        "--preset",
        type=str,
        choices=["demo", "downloads", "documents"],
        default=None,
        # drop sorts the paths it is given; --preset is accepted only so
        # existing scripts don't break, and it warns when used.
        help=argparse.SUPPRESS,
    )
    parser_drop.add_argument(
        "--dest-dir",
        type=str,
        default=None,
        help="Destination directory for sorted files",
    )
    parser_drop.add_argument(
        "--dry-run",
        action="store_true",
        help="Perform dry run analysis without executing physical moves",
    )
    parser_drop.add_argument(
        "--flush-trash",
        action="store_true",
        default=False,
        help="Export staged duplicate copies to the OS Trash after move verification",
    )

    # Register modular domain subcommands
    from app.cli import register_cli_subcommands

    register_cli_subcommands(subparsers)

    return parser


def _main_impl():
    """Execute the internal application GUI, CLI, or Demo routing logic."""
    import sys

    _prepare_frozen_windows_runtime()
    if sys.platform == "win32":
        from app.core.path_utils import is_packaged

        if is_packaged():
            import multiprocessing

            multiprocessing.freeze_support()

    parser = build_parser()

    known_subcommands = (
        "sort",
        "scan",
        "config",
        "daemon",
        "diagnostics",
        "ledger",
        "model",
        "quarantine",
        "rules",
        "undo",
        "drop",
    )
    # `smart-autosorter [flags] DIR`: a directory with no subcommand. Skip
    # values belonging to top-level options so flag arguments are not mistaken
    # for the legacy positional directory.
    top_level_value_flags = {
        "--settings-file",
        "--profile",
        "--duplicates",
        "--detect-original-by",
    }
    legacy_directory = None
    skip_next = False
    for index, arg in enumerate(sys.argv[1:], start=1):
        if skip_next:
            skip_next = False
            continue
        if arg == "--":
            break
        if arg in top_level_value_flags:
            skip_next = True
            continue
        if arg.startswith("-"):
            continue
        if arg not in known_subcommands:
            legacy_directory = sys.argv.pop(index)
        break

    args = parser.parse_args()
    if legacy_directory and not getattr(args, "directory", None):
        args.directory = legacy_directory
    if not hasattr(args, "directory"):
        args.directory = None

    if not hasattr(args, "quiet"):
        args.quiet = False
    if not hasattr(args, "no_color"):
        args.no_color = False

    no_color = getattr(args, "no_color", False) or bool(os.environ.get("NO_COLOR"))
    if no_color:
        if sys.stdout is not None:
            sys.stdout = ANSIStrippingWriter(sys.stdout)
        if sys.stderr is not None:
            sys.stderr = ANSIStrippingWriter(sys.stderr)

    if getattr(args, "smoke_test", False) is True:
        run_smoke_test()

    added_handlers: list[logging.Handler] = []
    added_filters: list[tuple[logging.Filterer, logging.Filter]] = []
    settings = _configure_settings_and_logging(
        args,
        tracked_handlers=added_handlers,
        tracked_filters=added_filters,
    )
    try:
        _run_configured_main(args, parser, settings)
    finally:
        _close_tracked_log_handlers(added_handlers, added_filters)


def _attach_scrubber_filter(
    target: logging.Filterer,
    scrubber: LogScrubbingFilter,
    tracked_filters: list[tuple[logging.Filterer, logging.Filter]] | None = None,
) -> None:
    """Attach ``scrubber`` to ``target`` if an equivalent scrubber is not already present."""
    from app.log_filter import LogScrubbingFilter

    if any(
        isinstance(existing, LogScrubbingFilter)
        and getattr(existing, "home_dir", None) == scrubber.home_dir
        for existing in target.filters
    ):
        return
    target.addFilter(scrubber)
    if tracked_filters is not None:
        tracked_filters.append((target, scrubber))


def _close_tracked_log_handlers(
    handlers: list[logging.Handler],
    tracked_filters: list[tuple[logging.Filterer, logging.Filter]] | None = None,
) -> None:
    """Flush, detach, and close log handlers and filters added for the current CLI run."""
    if tracked_filters:
        for filter_target, flt in tracked_filters:
            filter_target.removeFilter(flt)
    root_logger = logging.getLogger()
    for handler in handlers:
        try:
            handler.flush()
        except Exception:
            pass
        root_logger.removeHandler(handler)
        try:
            handler.close()
        except Exception:
            pass


def _run_configured_main(args: Any, parser: Any, settings: AppSettings) -> None:
    """Run configured CLI subcommands, headless modes, daemon, or interactive TUI."""
    subcmd = getattr(args, "subcommand", None)
    tui_requested = bool(getattr(args, "tui", False))
    interactive_requested = bool(getattr(args, "interactive", False))
    if (
        (tui_requested or interactive_requested)
        and subcmd is not None
        and subcmd not in TUI_SUPPORTED_SUBCOMMANDS
    ):
        used_flag = "--tui" if tui_requested else "--interactive"
        emit_cli_error(
            f"Subcommand '{subcmd}' does not support {used_flag} mode.",
            exit_code=2,
            json_mode=bool(getattr(args, "json", False)),
            error_code="TUI_UNSUPPORTED_SUBCOMMAND",
            hint=(
                "Run 'smart-autosorter --tui' to launch the full-screen interface, "
                "or use --tui/--interactive with 'sort', 'scan', or 'drop'."
            ),
        )

    _maybe_provision_model_for_cli_consent(args, settings)

    # Direct subcommand execution
    if getattr(args, "subcommand", None) == "sort":
        handle_sort_command(args, settings)
    elif getattr(args, "subcommand", None) == "scan":
        handle_scan_command(args, settings)
    elif getattr(args, "subcommand", None) == "config":
        handle_config_command(args, settings)
    elif getattr(args, "subcommand", None) == "daemon":
        handle_daemon_command(args, settings)
        return
    elif getattr(args, "subcommand", None) == "undo":
        handle_undo_command(args, settings)
    elif getattr(args, "subcommand", None) == "drop":
        handle_drop_command(args, settings)
    else:
        apply_global_cli_flags(settings, args)
        from app.cli import handle_cli_command

        if handle_cli_command(args, settings):
            return

    has_explicit_consent_flag = _extract_bool_arg(
        args, "accept_ai_consent"
    ) or _extract_bool_arg(args, "decline_ai_consent")
    is_non_interactive_mode = bool(
        getattr(settings, "_non_interactive", False)
        or _extract_bool_arg(args, "non_interactive")
        or (
            os.environ.get("NON_INTERACTIVE", "").strip().lower()
            in ("1", "true", "yes", "on")
        )
    )

    # Explicit Headless Guard for non-interactive streams without subcommands
    is_interactive = sys.stdin is not None and sys.stdin.isatty()
    is_explicit_ui = (
        getattr(args, "tui", False)
        or getattr(args, "interactive", False)
        or getattr(args, "demo", False)
        or getattr(args, "daemon", False)
    )

    if (not is_interactive or is_non_interactive_mode) and not is_explicit_ui:
        if getattr(args, "directory", None):
            # A bare directory opens the TUI, where the user confirms the plan.
            # With no terminal (cron, pipes, CI) nobody can confirm, so only
            # preview; moving files requires the explicit `sort` subcommand.
            args.dry_run = True
            if not getattr(args, "quiet", False):
                print(
                    "No interactive terminal detected: previewing the plan only. "
                    f"Run 'sort {args.directory}' to move files.",
                    file=sys.stderr,
                )
            handle_sort_command(args, settings)
        elif has_explicit_consent_flag:
            is_json = bool(getattr(args, "json", False) or "--json" in sys.argv)
            consent_state = bool(getattr(settings, "AI_CONSENT_GRANTED", False))
            if is_json:
                print(
                    json.dumps(
                        {
                            "status": "success",
                            "ai_consent_granted": consent_state,
                        },
                        indent=2,
                    )
                )
            elif not getattr(args, "quiet", False):
                state_label = "granted" if consent_state else "declined"
                print(
                    f"Saved AI consent preference: {state_label}.",
                    file=sys.stderr,
                )
            return
        else:
            if getattr(args, "json", False) or "--json" in sys.argv:
                emit_cli_error(
                    "Error: No target directory or subcommand specified.",
                    json_mode=True,
                    exit_code=2,
                )
            parser.print_help(sys.stderr)
            sys.exit(2)

    if (
        has_explicit_consent_flag
        and is_interactive
        and not is_non_interactive_mode
        and not getattr(args, "directory", None)
        and not getattr(args, "preset", None)
        and not getattr(args, "demo", False)
        and not getattr(args, "daemon", False)
    ):
        try:
            target_path = resolve_preset_and_directory(args, settings)
            args.directory = str(target_path)
        except ValueError as err:
            emit_cli_error(
                f"Error: {err}",
                json_mode=bool(getattr(args, "json", False)),
                exit_code=1,
            )

    # Verify embedded model integrity upfront if packaged / sandboxed
    from app.core.path_utils import is_packaged

    if is_packaged():
        print("Verifying integrity of embedded model weights...", file=sys.stderr)
        try:
            from app.core.verifier import check_ai_status

            check_ai_status(settings)
            print("Model weights integrity verified successfully.", file=sys.stderr)
        except Exception as e:
            print(f"Startup verification failed: {e}", file=sys.stderr)
            write_smoke_test_error(
                f"Startup verification failed: {e}", include_traceback=True
            )
            sys.exit(1)

    # Automated headless startup reconciliation scan for incomplete file relocations
    try:
        from app.core.moves import MoveLedger
        from app.core.store import open_store

        ledger = MoveLedger(str(open_store().path), auto_init=True)
        ledger.reconcile_incomplete_transactions()
    except Exception as exc:
        logging.warning(
            f"Headless transaction ledger reconciliation on startup failed: {exc}"
        )

    if getattr(args, "daemon", False) is True:
        _validate_headless_duplicate_mode(args, settings)
        from app.core.daemon import start_daemon

        start_daemon(settings, args.directory)
    elif args.demo:
        apply_config_overrides(settings, args)
        from app.demo import run_demo

        run_demo(settings, args)
    else:
        from app.ui.tui import run_tui

        run_tui(
            settings,
            args.directory,
            skip_wizard=_extract_bool_arg(args, "skip_wizard"),
            non_interactive=_extract_bool_arg(args, "non_interactive"),
        )


_LOG_MAX_BYTES = 10 * 1024 * 1024  # 10 MiB
_LOG_BACKUP_COUNT = 3


class _SafeRotatingFileHandler(logging.handlers.RotatingFileHandler):
    """RotatingFileHandler that tolerates concurrent-process rollover OSErrors."""

    def doRollover(self) -> None:
        try:
            super().doRollover()
        except OSError:
            if self.stream is None and not self.delay:
                with contextlib.suppress(OSError):
                    self.stream = self._open()


def _configure_settings_and_logging(
    args: Any,
    tracked_handlers: list[logging.Handler] | None = None,
    *,
    tracked_filters: list[tuple[logging.Filterer, logging.Filter]] | None = None,
) -> AppSettings:
    """Load AppSettings while buffering early warnings into the configured log file."""

    class _StartupLogBuffer(logging.Handler):
        def __init__(self) -> None:
            super().__init__(level=logging.INFO)
            self.records: list[logging.LogRecord] = []

        def emit(self, record: logging.LogRecord) -> None:
            self.records.append(record)

    raw_sf = getattr(args, "settings_file", None)
    raw_prof = getattr(args, "profile", None)
    settings_filepath: str | None = None
    if raw_sf is not None or raw_prof is not None:
        from app.config import resolve_cli_settings_filepath
        from app.core.rule_scopes import validate_cli_profile_exists

        try:
            settings_filepath = resolve_cli_settings_filepath(
                settings_file=raw_sf,
                profile=raw_prof,
            )
            if raw_prof is not None and str(raw_prof).strip() and settings_filepath:
                validate_cli_profile_exists(
                    str(raw_prof),
                    settings_filepath,
                    create_profile=bool(getattr(args, "create_profile", False)),
                )
        except ValueError as err:
            is_json = bool(getattr(args, "json", False) or "--json" in sys.argv)
            emit_cli_error(f"Error: {err}", json_mode=is_json, exit_code=2)

    root_logger = logging.getLogger()
    pre_existing_handlers = set(root_logger.handlers)
    prev_root_level = root_logger.level
    startup_buffer = _StartupLogBuffer()
    root_logger.addHandler(startup_buffer)
    if not pre_existing_handlers and (
        prev_root_level == logging.NOTSET or prev_root_level > logging.INFO
    ):
        root_logger.setLevel(logging.INFO)
    try:
        app_settings_cls = _get_app_settings_cls()
        existed_before_load = (
            os.path.exists(settings_filepath) if settings_filepath else True
        )
        settings = (
            app_settings_cls(filepath=settings_filepath)
            if settings_filepath
            else app_settings_cls()
        )
        if settings_filepath and not existed_before_load and hasattr(settings, "flush"):
            settings.flush()
        if should_apply_sort_overrides(args):
            apply_config_overrides(settings, args)
        else:
            apply_global_cli_flags(settings, args)
    finally:
        root_logger.removeHandler(startup_buffer)
        if not pre_existing_handlers:
            root_logger.setLevel(prev_root_level)

    if settings.LOG_FILE:
        log_path = Path(settings.LOG_FILE)
        try:
            log_path.parent.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass

    log_format = "%(asctime)s - %(levelname)s - [%(filename)s:%(lineno)d] - %(message)s"
    if not root_logger.handlers:
        root_logger.setLevel(logging.INFO)

    if settings.LOG_FILE:
        norm_log_file = os.path.normcase(os.path.abspath(settings.LOG_FILE))
        has_target_file_handler = any(
            isinstance(h, logging.FileHandler)
            and os.path.normcase(os.path.abspath(getattr(h, "baseFilename", "")))
            == norm_log_file
            for h in root_logger.handlers
        )
        if not has_target_file_handler:
            try:
                file_handler = _SafeRotatingFileHandler(
                    settings.LOG_FILE,
                    maxBytes=_LOG_MAX_BYTES,
                    backupCount=_LOG_BACKUP_COUNT,
                    encoding="utf-8",
                )
                file_handler.setLevel(logging.INFO)
                file_handler.setFormatter(logging.Formatter(log_format))
                root_logger.addHandler(file_handler)
            except OSError:
                pass

    from app.log_filter import LogScrubbingFilter

    scrubber = LogScrubbingFilter(str(Path.home()))
    _attach_scrubber_filter(root_logger, scrubber, tracked_filters)
    new_handlers: list[logging.Handler] = []
    for handler in root_logger.handlers:
        _attach_scrubber_filter(handler, scrubber, tracked_filters)
        if handler not in pre_existing_handlers:
            new_handlers.append(handler)
            if tracked_handlers is not None:
                tracked_handlers.append(handler)

    for record in startup_buffer.records:
        if scrubber.filter(record):
            for handler in new_handlers:
                if record.levelno >= handler.level:
                    handler.handle(record)

    return settings


def main():
    """Execute the main application GUI or Demo with CLI exception boundary."""
    try:
        _main_impl()
    except (SystemExit, KeyboardInterrupt):
        raise
    except Exception as exc:
        active_args = getattr(SortifyArgumentParser, "_active_cli_args", None)
        has_json = (active_args is not None and "--json" in active_args) or (
            "--json" in sys.argv
        )
        logging.getLogger(__name__).exception(
            "Unhandled exception in CLI entrypoint: %s", exc
        )
        debug_enabled = os.environ.get("SORTIFY_DEBUG", "").strip().lower() in (
            "1",
            "true",
            "yes",
            "on",
        )
        if debug_enabled and not has_json:
            raise
        log_file = None
        for handler in logging.getLogger().handlers:
            if isinstance(handler, logging.FileHandler):
                log_file = getattr(handler, "baseFilename", None)
                if log_file:
                    break
        log_ref = f"log file '{log_file}'" if log_file else "the application log file"
        hint = (
            f"Inspect {log_ref} for the full traceback, or run "
            "'smart-autosorter ledger status --failed' to review failed moves."
        )
        emit_cli_error(
            str(exc) or type(exc).__name__,
            error_code="UNEXPECTED_ERROR",
            hint=hint,
            json_mode=has_json,
            exit_code=1,
        )


if __name__ == "__main__":
    _prepare_frozen_windows_runtime()
    if sys.platform == "win32":
        from app.core.path_utils import is_packaged

        if is_packaged():
            import multiprocessing

            multiprocessing.freeze_support()
    main()
