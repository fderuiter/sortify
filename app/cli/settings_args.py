"""Shared CLI parent parsers, subcommand scope rules, and argument helpers."""

from __future__ import annotations

import argparse
import contextlib
import os
import sys
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal

if TYPE_CHECKING:
    from app.config import AppSettings

_DEFAULT_SETTINGS_HELP = "Path to an explicit Sortify settings.json file"
DECLINE_AI_CONSENT_HELP = (
    "Decline AI consent and bypass onboarding wizard "
    "(disables AI, scrubs stored document vectors, and purges writable local model caches)"
)

_READONLY_MODEL_COMMANDS: frozenset[str | None] = frozenset({None, "status", "verify"})
_READONLY_DAEMON_ACTIONS: frozenset[str | None] = frozenset(
    {None, "status", "list", "health", "metrics", "events"}
)
_READONLY_LEDGER_COMMANDS: frozenset[str | None] = frozenset({None, "status", "export"})
_READONLY_QUARANTINE_COMMANDS: frozenset[str | None] = frozenset(
    {None, "list", "inspect"}
)
_READONLY_REVIEW_COMMANDS: frozenset[str | None] = frozenset({None, "list"})
_READONLY_RULES_COMMANDS: frozenset[str | None] = frozenset(
    {None, "list", "export", "test"}
)

SORT_OVERRIDE_SUBCOMMANDS: frozenset[str] = frozenset(
    {"sort", "scan", "drop", "daemon"}
)
DAEMON_SORT_OVERRIDE_ACTIONS: frozenset[str] = frozenset({"start", "run-all"})
TUI_SUPPORTED_SUBCOMMANDS: frozenset[str] = frozenset({"sort", "scan", "drop"})


@dataclass(frozen=True)
class SortOverrideFlagSpec:
    """Declarative specification for a transient CLI sort-override option.

    Parameters
    ----------
    attr : str
        Destination attribute name on the parsed ``argparse.Namespace``.
    flag : str
        Canonical CLI option string used when forwarding the flag.
    value_type : Literal["str", "int", "bool_true", "bool_tristate"]
        Value serialization kind:
        - ``"str"``: string option taking a non-empty value.
        - ``"int"``: integer option taking a value (including ``0``).
        - ``"bool_true"``: ``store_true`` flag forwarded when truthy.
        - ``"bool_tristate"``: tri-state boolean flag pair (``True`` -> ``flag``,
          ``False`` -> ``false_flag``, ``None`` -> omitted).
    daemon_forward : bool, optional
        Whether the flag is forwarded to detached daemon child processes.
    false_flag : str | None, optional
        Negated CLI option string for ``"bool_tristate"`` entries.
    aliases : tuple[str, ...], optional
        Additional CLI option aliases recognized by ``argparse``.
    in_sort_override_parent : bool, optional
        ``True`` when the option is registered by :func:`build_sort_override_parent`.
    """

    attr: str
    flag: str
    value_type: Literal["str", "int", "bool_true", "bool_tristate"]
    daemon_forward: bool = True
    false_flag: str | None = None
    aliases: tuple[str, ...] = ()
    in_sort_override_parent: bool = True

    def option_strings(self) -> tuple[str, ...]:
        """Return all CLI option strings covered by this specification."""
        opts = [self.flag, *self.aliases]
        if self.false_flag is not None:
            opts.append(self.false_flag)
        return tuple(opts)


SORT_OVERRIDE_FLAG_REGISTRY: tuple[SortOverrideFlagSpec, ...] = (
    SortOverrideFlagSpec(
        attr="log_file",
        flag="--log-file",
        value_type="str",
        daemon_forward=True,
        in_sort_override_parent=False,
    ),
    SortOverrideFlagSpec(
        attr="conflict_policy",
        flag="--conflict-policy",
        value_type="str",
        daemon_forward=True,
    ),
    SortOverrideFlagSpec(
        attr="strategy",
        flag="--strategy",
        value_type="str",
        daemon_forward=True,
    ),
    SortOverrideFlagSpec(
        attr="duplicates",
        flag="--duplicates",
        value_type="str",
        daemon_forward=True,
    ),
    SortOverrideFlagSpec(
        attr="detect_original_by",
        flag="--detect-original-by",
        value_type="str",
        daemon_forward=True,
    ),
    SortOverrideFlagSpec(
        attr="max_folders",
        flag="--max-folders",
        value_type="int",
        daemon_forward=True,
    ),
    SortOverrideFlagSpec(
        attr="max_workers",
        flag="--max-workers",
        value_type="int",
        daemon_forward=True,
        in_sort_override_parent=False,
    ),
    SortOverrideFlagSpec(
        attr="max_depth",
        flag="--max-depth",
        value_type="int",
        daemon_forward=True,
        aliases=("--scan-max-depth",),
    ),
    SortOverrideFlagSpec(
        attr="recursive",
        flag="--recursive",
        value_type="bool_true",
        daemon_forward=True,
    ),
    SortOverrideFlagSpec(
        attr="no_recursive",
        flag="--no-recursive",
        value_type="bool_true",
        daemon_forward=True,
    ),
    SortOverrideFlagSpec(
        attr="preserve_hierarchy",
        flag="--preserve-hierarchy",
        false_flag="--no-preserve-hierarchy",
        value_type="bool_tristate",
        daemon_forward=True,
    ),
    SortOverrideFlagSpec(
        attr="contextual_renaming",
        flag="--contextual-renaming",
        false_flag="--no-contextual-renaming",
        value_type="bool_tristate",
        daemon_forward=True,
    ),
    SortOverrideFlagSpec(
        attr="export_report",
        flag="--export-report",
        value_type="str",
        daemon_forward=False,
    ),
    SortOverrideFlagSpec(
        attr="report_format",
        flag="--report-format",
        value_type="str",
        daemon_forward=False,
    ),
)


def serialize_daemon_override_args(args: argparse.Namespace) -> list[str]:
    """Serialize daemon-eligible CLI overrides from ``SORT_OVERRIDE_FLAG_REGISTRY``.

    Parameters
    ----------
    args : argparse.Namespace
        Parsed CLI arguments from ``daemon start``.

    Returns
    -------
    list[str]
        Human-readable CLI arguments to forward to the detached daemon child.
    """
    forwarded: list[str] = []
    for spec in SORT_OVERRIDE_FLAG_REGISTRY:
        if not spec.daemon_forward:
            continue
        val = getattr(args, spec.attr, None)
        if spec.value_type == "str":
            if val is not None and str(val).strip():
                forwarded.extend([spec.flag, str(val)])
        elif spec.value_type == "int":
            if val is not None:
                forwarded.extend([spec.flag, str(val)])
        elif spec.value_type == "bool_true":
            if bool(val):
                forwarded.append(spec.flag)
        elif spec.value_type == "bool_tristate":
            if val is True:
                forwarded.append(spec.flag)
            elif val is False and spec.false_flag is not None:
                forwarded.append(spec.false_flag)
    return forwarded


def collect_non_daemon_override_flags(args: argparse.Namespace) -> list[str]:
    """Return canonical flag names for non-daemon overrides passed on ``args``.

    Parameters
    ----------
    args : argparse.Namespace
        Parsed CLI arguments from ``daemon start``.

    Returns
    -------
    list[str]
        CLI flag names marked ``daemon_forward=False`` that were supplied by the user.
    """
    ignored: list[str] = []
    for spec in SORT_OVERRIDE_FLAG_REGISTRY:
        if spec.daemon_forward:
            continue
        val = getattr(args, spec.attr, None)
        if spec.value_type == "str":
            if val is not None and str(val).strip():
                ignored.append(spec.flag)
        elif spec.value_type == "int":
            if val is not None:
                ignored.append(spec.flag)
        elif spec.value_type == "bool_true":
            if bool(val):
                ignored.append(spec.flag)
        elif spec.value_type == "bool_tristate":
            if val is True:
                ignored.append(spec.flag)
            elif val is False and spec.false_flag is not None:
                ignored.append(spec.false_flag)
    return ignored


def _parse_scan_max_depth(raw: str) -> int:
    """Parse and validate CLI ``--max-depth`` / ``--scan-max-depth`` integer bounds (``0..20``)."""
    try:
        value = int(raw)
    except (TypeError, ValueError) as exc:
        raise argparse.ArgumentTypeError(f"invalid int value: '{raw}'") from exc
    if value < 0 or value > 20:
        raise argparse.ArgumentTypeError(
            f"invalid --max-depth value '{raw}': must be between 0 and 20"
        )
    return value


def should_apply_sort_overrides(args: argparse.Namespace) -> bool:
    """Return ``True`` when the active CLI invocation accepts transient sort overrides."""
    subcmd = getattr(args, "subcommand", None)
    if subcmd == "daemon":
        return getattr(args, "action", None) in DAEMON_SORT_OVERRIDE_ACTIONS
    return subcmd is None or subcmd in SORT_OVERRIDE_SUBCOMMANDS


def validate_cross_level_cli_flags(
    parser: argparse.ArgumentParser,
    ns: argparse.Namespace,
) -> None:
    """Enforce cross-level mutual exclusion and sort-override subcommand scoping."""
    if bool(getattr(ns, "accept_ai_consent", False)) and bool(
        getattr(ns, "decline_ai_consent", False)
    ):
        parser.error(
            "argument --decline-ai-consent: not allowed with argument --accept-ai-consent"
        )

    subcmd = getattr(ns, "subcommand", None)
    if subcmd is not None and not should_apply_sort_overrides(ns):
        action = getattr(ns, "action", None) if subcmd == "daemon" else None
        scope_label = f"{subcmd} {action}" if action else subcmd
        if getattr(ns, "duplicates", None) is not None:
            parser.error(
                f"unrecognized arguments: --duplicates (not supported with '{scope_label}')"
            )
        if getattr(ns, "detect_original_by", None) is not None:
            parser.error(
                f"unrecognized arguments: --detect-original-by (not supported with '{scope_label}')"
            )
        if getattr(ns, "max_depth", None) is not None:
            parser.error(
                f"unrecognized arguments: --max-depth (not supported with '{scope_label}')"
            )
        if getattr(ns, "preserve_hierarchy", None) is not None:
            parser.error(
                f"unrecognized arguments: --preserve-hierarchy (not supported with '{scope_label}')"
            )
        if bool(getattr(ns, "recursive", False)):
            parser.error(
                f"unrecognized arguments: --recursive (not supported with '{scope_label}')"
            )
        if bool(getattr(ns, "no_recursive", False)):
            parser.error(
                f"unrecognized arguments: --no-recursive (not supported with '{scope_label}')"
            )


def _extract_bool_arg(
    args: argparse.Namespace, attr: str, default: bool = False
) -> bool:
    """Read a boolean flag from the CLI args namespace, defaulting when absent."""
    return bool(getattr(args, attr, default))


def _persist_settings_sync(settings: AppSettings) -> None:
    """Flush pending debounced save timer and persist settings synchronously."""
    timer = getattr(settings, "_save_timer", None)
    if timer is not None:
        with contextlib.suppress(RuntimeError, OSError, AttributeError):
            timer.cancel()
    if hasattr(settings, "_save"):
        settings._save()


def _is_readonly_cli_invocation(args: argparse.Namespace) -> bool:
    """Return ``True`` when ``args`` targets a read-only CLI subcommand or action."""
    subcmd = getattr(args, "subcommand", None)
    if subcmd is None:
        return False
    if subcmd == "scan":
        return True
    if subcmd == "config":
        return not bool(getattr(args, "set", None))
    if subcmd == "model":
        return getattr(args, "model_command", None) in _READONLY_MODEL_COMMANDS
    if subcmd == "daemon":
        action = getattr(args, "action", None)
        if action in _READONLY_DAEMON_ACTIONS:
            return True
        if action == "watch":
            return getattr(args, "watch_action", None) in (None, "list")
        if action == "autostart":
            return getattr(args, "autostart_action", None) in (None, "status")
        if action == "schedule":
            return getattr(args, "schedule_action", None) in (None, "status")
        return False
    if subcmd == "diagnostics":
        return True
    if subcmd == "ledger":
        return getattr(args, "ledger_command", None) in _READONLY_LEDGER_COMMANDS
    if subcmd == "quarantine":
        return (
            getattr(args, "quarantine_command", None) in _READONLY_QUARANTINE_COMMANDS
        )
    if subcmd == "review":
        return getattr(args, "review_command", None) in _READONLY_REVIEW_COMMANDS
    if subcmd == "rules":
        rules_cmd = getattr(args, "rules_command", None)
        if rules_cmd in _READONLY_RULES_COMMANDS:
            return True
        if rules_cmd == "templates":
            return getattr(args, "templates_command", None) in (None, "list")
        return False
    if subcmd == "undo":
        return bool(getattr(args, "list", False))
    return False


def _inspect_local_ai_artifacts() -> tuple[int, float, bool]:
    """Return ``(vector_count, model_cache_mb, has_artifacts)`` for local AI state."""
    from app.core.consent import get_model_cache_footprint_mb, get_vector_count

    vector_count = get_vector_count()
    footprint_mb = get_model_cache_footprint_mb()
    has_artifacts = vector_count > 0 or footprint_mb > 0.0
    return vector_count, footprint_mb, has_artifacts


def _apply_silent_transient_override(
    settings: AppSettings, name: str, value: Any
) -> None:
    """Apply an in-memory transient setting override without persisting or scrubbing vectors."""
    settings_model = getattr(settings, "_settings_model", None)
    if settings_model is None:
        return
    transient_values = getattr(settings, "_transient_values", None)
    if isinstance(transient_values, dict) and name not in transient_values:
        transient_values[name] = settings_model.model_dump(mode="json").get(name)
    setattr(settings_model, name, value)


def apply_transient_ai_disable(settings: AppSettings) -> None:
    """Disable AI consent and AI-assisted naming in memory without persisting or scrubbing vectors."""
    if hasattr(settings, "override"):
        settings.override("AI_CONSENT_GRANTED", False)
        settings.override("AI_ASSISTED_NAMING", False)
        return
    _apply_silent_transient_override(settings, "AI_CONSENT_GRANTED", False)
    _apply_silent_transient_override(settings, "AI_ASSISTED_NAMING", False)


def revoke_ai_consent_cli(
    settings: AppSettings,
    args: argparse.Namespace,
    *,
    source_label: str = "--decline-ai-consent",
    allow_readonly_skip: bool = True,
) -> bool:
    """Handle CLI AI consent revocation with dry-run, confirmation, and core cleanup.

    Returns ``True`` if persistent revocation was executed, or ``False`` if it was
    skipped because of ``--dry-run`` or a read-only CLI invocation.
    """
    is_dry_run = _extract_bool_arg(args, "dry_run")
    is_readonly = allow_readonly_skip and _is_readonly_cli_invocation(args)
    if is_dry_run or is_readonly:
        apply_transient_ai_disable(settings)
        if not _extract_bool_arg(args, "quiet"):
            mode_label = "dry-run preview" if is_dry_run else "read-only command"
            print(
                f"Note: {source_label} skipped persistent revocation during "
                f"{mode_label}; settings.json, SQLite vectors, and local model "
                f"weights were not modified.",
                file=sys.stderr,
            )
        return False

    vector_count, footprint_mb, has_artifacts = _inspect_local_ai_artifacts()
    if has_artifacts:
        from app.cli.confirmation import require_confirmation

        require_confirmation(
            "Revoke AI consent, scrub stored document vectors, and purge "
            "local model cache? [y/N]: ",
            args=args,
            settings=settings,
            non_interactive_message=(
                "Declining AI consent will disable AI, scrub stored document "
                "vectors, and purge writable local model cache files. "
                "Confirmation is required in non-interactive mode."
            ),
            hint=(
                "Re-run with --yes (-y) to confirm consent revocation and "
                "artifact removal, or --dry-run to preview without changes."
            ),
            cancel_message=(
                "AI consent revocation cancelled; existing settings and "
                "local AI artifacts were preserved."
            ),
            preview_lines=[
                f"Stored SQLite document vectors to scrub: {vector_count}",
                f"Local AI model cache to purge: {footprint_mb:.2f} MB",
            ],
            quiet=_extract_bool_arg(args, "quiet"),
            extra={
                "vector_count": vector_count,
                "model_cache_mb": round(footprint_mb, 2),
            },
        )
    from app.core.consent import revoke_ai_consent_core

    revoke_ai_consent_core(
        settings,
        persist_settings=lambda: _persist_settings_sync(settings),
        async_purge=False,
    )
    return True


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
        if not bool(getattr(settings, "_decline_ai_consent_handled", False)):
            revoke_ai_consent_cli(
                settings,
                args,
                source_label="--decline-ai-consent",
                allow_readonly_skip=True,
            )
            object.__setattr__(settings, "_decline_ai_consent_handled", True)
    elif env_consent is not None:
        env_consent_clean = env_consent.strip().lower()
        if env_consent_clean in ("1", "true", "yes", "on"):
            settings.override("AI_CONSENT_GRANTED", True)
        elif env_consent_clean in ("0", "false", "no", "off"):
            apply_transient_ai_disable(settings)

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
            apply_transient_ai_disable(settings)

    if non_interactive_flag or is_non_interactive_env:
        object.__setattr__(settings, "_non_interactive", True)


def apply_config_overrides(settings: AppSettings, args: argparse.Namespace) -> None:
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


def serialize_json_payload(obj: Any) -> Any:
    """Lazily delegate JSON serialization normalization to ``app.core.domain_contracts``."""
    from app.core.domain_contracts import _make_json_serializable

    return _make_json_serializable(obj)


def validate_headless_duplicate_mode(
    args: argparse.Namespace, settings: AppSettings
) -> None:
    """Reject ``--duplicates review`` (or configured ``review``) in headless CLI execution."""
    from app.cli.error_emitter import emit_cli_error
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


def add_settings_source_args(
    parser: argparse.ArgumentParser,
    *,
    suppress_default: bool = True,
    settings_help: str = _DEFAULT_SETTINGS_HELP,
) -> None:
    """Register mutually exclusive ``--settings-file`` and ``--profile`` CLI options.

    Parameters
    ----------
    parser : argparse.ArgumentParser
        Target argument parser receiving the settings-source group.
    suppress_default : bool, optional
        When ``True``, uses ``argparse.SUPPRESS`` so child subparsers do not
        overwrite values parsed on a parent parser.
    settings_help : str, optional
        Help text displayed for ``--settings-file``.
    """
    default_val = argparse.SUPPRESS if suppress_default else None
    group = parser.add_mutually_exclusive_group()
    group.add_argument(
        "--settings-file",
        type=str,
        default=default_val,
        help=settings_help,
    )
    group.add_argument(
        "--profile",
        type=str,
        default=default_val,
        help="Named configuration profile under ~/.autosorter/profiles/<name>.json",
    )
    parser.add_argument(
        "--create-profile",
        action="store_true",
        default=argparse.SUPPRESS if suppress_default else False,
        help="Allow creating a new named profile file if --profile does not exist yet",
    )


def build_global_subparser_parent(
    *,
    settings_help: str = _DEFAULT_SETTINGS_HELP,
) -> argparse.ArgumentParser:
    """Build a fresh parent parser carrying suppressed global CLI flags for subparsers.

    All global flags use ``default=argparse.SUPPRESS`` so flags supplied before a
    top-level or nested subcommand are preserved rather than overwritten by child
    subparser defaults, while the root parser retains deterministic defaults.

    Parameters
    ----------
    settings_help : str, optional
        Help text displayed for ``--settings-file``.

    Returns
    -------
    argparse.ArgumentParser
        Parent parser with ``add_help=False`` ready for ``parents=[...]``.
    """
    parent = argparse.ArgumentParser(add_help=False)
    add_settings_source_args(
        parent,
        suppress_default=True,
        settings_help=settings_help,
    )
    parent.add_argument(
        "-q",
        "--quiet",
        action="store_true",
        dest="quiet",
        default=argparse.SUPPRESS,
        help="Suppress informational prints and non-essential progress output",
    )
    parent.add_argument(
        "--no-color",
        action="store_true",
        dest="no_color",
        default=argparse.SUPPRESS,
        help="Disable ANSI color and style formatting",
    )
    parent.add_argument(
        "--json",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Output response in structured JSON format",
    )
    ai_consent_group = parent.add_mutually_exclusive_group()
    ai_consent_group.add_argument(
        "--accept-ai-consent",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Pre-configure AI consent as granted and bypass onboarding wizard",
    )
    ai_consent_group.add_argument(
        "--decline-ai-consent",
        action="store_true",
        default=argparse.SUPPRESS,
        help=DECLINE_AI_CONSENT_HELP,
    )
    from app.cli.model_cli import add_model_provisioning_args

    add_model_provisioning_args(parent, suppress_default=True)
    parent.add_argument(
        "--skip-wizard",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Bypass onboarding wizard modal during startup",
    )
    parent.add_argument(
        "--non-interactive",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Run in non-interactive mode and bypass interactive modal dialogs",
    )
    return parent


def build_tui_launch_parent() -> argparse.ArgumentParser:
    """Build a fresh parent parser carrying suppressed TUI launch flags.

    Intended strictly for interactive subcommands (``sort``, ``scan``, and
    ``drop``) so headless-only subcommands (``config``, ``daemon``, ``undo``,
    ``diagnostics``, ``ledger``, ``model``, ``quarantine``, and ``rules``)
    omit and reject ``--tui`` and ``--interactive``.

    Returns
    -------
    argparse.ArgumentParser
        Parent parser with ``add_help=False`` ready for ``parents=[...]``.
    """
    parent = argparse.ArgumentParser(add_help=False)
    parent.add_argument(
        "--tui",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Launch full-screen Textual TUI interface",
    )
    parent.add_argument(
        "--interactive",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Launch full-screen interactive TUI mode",
    )
    return parent


def build_sort_override_parent() -> argparse.ArgumentParser:
    """Build a fresh parent parser carrying transient sort-override flags.

    Intended strictly for sorting/triage commands (``sort``, ``scan``, ``drop``,
    and ``daemon``) so non-sorting commands (``config``, ``undo``, ``ledger``,
    ``quarantine``, ``model``, and ``rules``) omit and reject transient sort
    overrides.

    Returns
    -------
    argparse.ArgumentParser
        Parent parser with ``add_help=False`` ready for ``parents=[...]``.
    """
    parent = argparse.ArgumentParser(add_help=False)
    depth_group = parent.add_mutually_exclusive_group()
    depth_group.add_argument(
        "--max-depth",
        "--scan-max-depth",
        type=_parse_scan_max_depth,
        dest="max_depth",
        default=None,
        help="Maximum subfolder recursion depth for this run (0 to 20)",
    )
    depth_group.add_argument(
        "--recursive",
        action="store_true",
        default=False,
        help="Scan subfolders recursively for this run (up to depth 20)",
    )
    depth_group.add_argument(
        "--no-recursive",
        action="store_true",
        default=False,
        help="Scan top-level files only for this run (depth 0)",
    )
    preserve_group = parent.add_mutually_exclusive_group()
    preserve_group.add_argument(
        "--preserve-hierarchy",
        action="store_true",
        dest="preserve_hierarchy",
        default=None,
        help="Preserve relative subfolder paths beneath target categories (promotes depth 0 to 5)",
    )
    preserve_group.add_argument(
        "--no-preserve-hierarchy",
        action="store_false",
        dest="preserve_hierarchy",
        default=argparse.SUPPRESS,
        help="Flatten discovered subfolder files into top-level target categories",
    )
    parent.add_argument(
        "--max-folders",
        type=int,
        default=None,
        help="Maximum number of generated subfolders",
    )
    parent.add_argument(
        "--strategy",
        type=str,
        choices=["default", "generative", "clinical_tmf", "clinical_isf"],
        default=None,
        help="Sorting strategy",
    )
    parent.add_argument(
        "--conflict-policy",
        type=str,
        choices=["skip", "rename", "overwrite"],
        default=None,
        help="Conflict resolution policy",
    )
    parent.add_argument(
        "--duplicates",
        type=str,
        choices=["off", "review", "skip", "stage", "trash"],
        default=argparse.SUPPRESS,
        help="Byte-identical duplicate handling mode (off, review, skip, stage, trash; review requires --tui or --interactive)",
    )
    parent.add_argument(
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
        default=argparse.SUPPRESS,
        help="Criterion used to select the surviving original in duplicate clusters",
    )
    parent.add_argument(
        "--contextual-renaming",
        action="store_true",
        default=None,
        help="Enable AI contextual renaming",
    )
    parent.add_argument(
        "--no-contextual-renaming",
        action="store_false",
        dest="contextual_renaming",
        default=argparse.SUPPRESS,
        help="Disable AI contextual renaming",
    )
    parent.add_argument(
        "--export-report",
        type=str,
        default=None,
        help="Export dry-run simulation report to output file path",
    )
    parent.add_argument(
        "--report-format",
        type=str,
        choices=["html", "json"],
        default=None,
        help="Format for exported simulation report (html or json)",
    )
    return parent
