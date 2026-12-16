"""CLI subcommand handler for headless rule management, import, and export workflows."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any, NoReturn

from app.cli.error_emitter import emit_cli_error
from app.cli.rules_crud import (
    handle_rules_crud_subcommand,
    register_crud_subparsers,
)
from app.cli.settings_args import build_global_subparser_parent

if TYPE_CHECKING:
    from app.config import AppSettings
    from app.core.rule_importers import ImportResult, RuleConflict

_VALID_CONFLICT_STRATEGIES = ("keep_existing", "overwrite", "skip_conflicting")
_RULES_SETTINGS_HELP = "Optional path to a specific Sortify settings.json file"


def _add_staging_args(
    target_parser: argparse.ArgumentParser,
    *,
    dry_run_help: str,
    disabled_help: str,
    enable_help: str,
) -> None:
    """Register shared staging, conflict-resolution, and activation CLI flags."""
    target_parser.add_argument(
        "--dry-run",
        action="store_true",
        help=dry_run_help,
    )
    target_parser.add_argument(
        "--conflict-strategy",
        type=str,
        choices=list(_VALID_CONFLICT_STRATEGIES),
        default="keep_existing",
        help="Default resolution strategy for rule collisions (default: keep_existing)",
    )
    target_parser.add_argument(
        "--resolve",
        action="append",
        default=[],
        metavar="IDENT=STRATEGY",
        help="Per-rule conflict override, e.g. --resolve invoice=overwrite (repeatable)",
    )
    state_group = target_parser.add_mutually_exclusive_group()
    state_group.add_argument(
        "--disabled",
        action="store_true",
        dest="force_disabled",
        help=disabled_help,
    )
    state_group.add_argument(
        "--enable",
        "--enabled",
        action="store_true",
        dest="force_enabled",
        help=enable_help,
    )


def register_subparser(subparsers: argparse._SubParsersAction) -> None:
    """Register the ``rules`` subcommand group for importing and exporting rule packages.

    Parameters
    ----------
    subparsers : argparse._SubParsersAction
        Root argument parser subparsers collection.
    """
    parser_rules = subparsers.add_parser(
        "rules",
        parents=[build_global_subparser_parent(settings_help=_RULES_SETTINGS_HELP)],
        help="Manage, import, or export routing rules (global or folder-scoped)",
    )
    parser_rules.add_argument(
        "--folder",
        type=str,
        default=None,
        help="Scope rule inspection or updates to a specific target directory",
    )
    rules_subparsers = parser_rules.add_subparsers(
        dest="rules_command",
        help="Rule management subcommands",
    )

    def add_rules_common(target_parser: argparse.ArgumentParser) -> None:
        target_parser.add_argument(
            "--folder",
            type=str,
            default=argparse.SUPPRESS,
            help="Scope rule operation to a specific target directory",
        )

    p_import = rules_subparsers.add_parser(
        "import",
        parents=[build_global_subparser_parent(settings_help=_RULES_SETTINGS_HELP)],
        help="Parse, preview, and merge external rule packages into Sortify settings",
    )
    add_rules_common(p_import)
    p_import.add_argument(
        "file_path",
        nargs="?",
        default=None,
        metavar="FILE",
        help="Path to rule file (.hazelrules, .plist, .ini, .xml, .json, .dropit, .yaml, .yml)",
    )
    p_import.add_argument(
        "-f",
        "--file",
        dest="file_opt",
        type=str,
        default=None,
        help="Path to rule file (.hazelrules, .plist, .ini, .xml, .json, .dropit, .yaml, .yml)",
    )
    _add_staging_args(
        p_import,
        dry_run_help="Preview extracted rules, path conversions, warnings, and conflicts without saving",
        disabled_help="Import new rules disabled for review (default)",
        enable_help="Activate newly imported rules immediately instead of staging disabled",
    )

    p_export = rules_subparsers.add_parser(
        "export",
        parents=[build_global_subparser_parent(settings_help=_RULES_SETTINGS_HELP)],
        help="Export active keyword rules and policies to Sortify JSON, Hazel, or DropIt INI",
    )
    add_rules_common(p_export)
    p_export.add_argument(
        "output_path",
        nargs="?",
        default=None,
        metavar="OUTPUT",
        help="Destination file path for exported rules",
    )
    p_export.add_argument(
        "-o",
        "--output",
        dest="output_opt",
        type=str,
        default=None,
        help="Destination file path for exported rules",
    )
    p_export.add_argument(
        "-f",
        "--format",
        dest="export_format",
        type=str,
        choices=["sortify_json", "hazel", "dropit_ini", "json", "hazelrules", "ini"],
        default=None,
        help="Target export format (inferred from file extension when omitted)",
    )
    p_export.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview rule counts and target format without writing export file",
    )

    p_templates = rules_subparsers.add_parser(
        "templates",
        parents=[build_global_subparser_parent(settings_help=_RULES_SETTINGS_HELP)],
        help="List, preview, and stage built-in starter rule template packs",
    )
    add_rules_common(p_templates)
    templates_subparsers = p_templates.add_subparsers(
        dest="templates_command",
        help="Starter rule template operations",
    )

    p_tpl_list = templates_subparsers.add_parser(
        "list",
        parents=[build_global_subparser_parent(settings_help=_RULES_SETTINGS_HELP)],
        help="List built-in starter rule template packs and their installation status",
    )
    add_rules_common(p_tpl_list)

    p_tpl_apply = templates_subparsers.add_parser(
        "apply",
        parents=[build_global_subparser_parent(settings_help=_RULES_SETTINGS_HELP)],
        help="Preview or stage built-in starter rule template packs",
    )
    add_rules_common(p_tpl_apply)
    p_tpl_apply.add_argument(
        "pack_ids",
        nargs="*",
        default=[],
        metavar="PACK_ID",
        help="Starter template pack ID(s) to preview or apply (or 'all')",
    )
    _add_staging_args(
        p_tpl_apply,
        dry_run_help="Preview extracted rules, notes, and conflicts without modifying settings",
        disabled_help="Stage new template rules disabled for review (default)",
        enable_help="Activate newly applied template rules immediately instead of staging disabled",
    )

    p_test = rules_subparsers.add_parser(
        "test",
        parents=[build_global_subparser_parent(settings_help=_RULES_SETTINGS_HELP)],
        help="Test a file or directory against active routing rules without modifying files",
    )
    add_rules_common(p_test)
    p_test.add_argument(
        "target_path",
        metavar="PATH",
        help="File or directory path to test against active routing rules",
    )
    p_test.add_argument(
        "--all-matches",
        action="store_true",
        help="Display full details for all shadowed/runner-up matching rules and nested clauses",
    )

    register_crud_subparsers(rules_subparsers, add_rules_common)


def _parse_resolution_overrides(
    raw_items: list[str], *, json_mode: bool
) -> dict[str, str]:
    """Parse ``IDENT=STRATEGY`` CLI arguments into a resolution lookup dictionary."""
    overrides: dict[str, str] = {}
    for entry in raw_items:
        if "=" not in entry:
            emit_cli_error(
                f"Error: Invalid --resolve value '{entry}'. Expected IDENT=STRATEGY.",
                json_mode=json_mode,
                exit_code=2,
            )
        ident_part, strat_part = entry.rsplit("=", 1)
        ident_clean = ident_part.strip()
        strat_clean = strat_part.strip().lower()
        if not ident_clean or strat_clean not in _VALID_CONFLICT_STRATEGIES:
            valid = ", ".join(_VALID_CONFLICT_STRATEGIES)
            emit_cli_error(
                f"Error: Invalid resolution '{entry}'. Strategy must be one of: {valid}.",
                json_mode=json_mode,
                exit_code=2,
            )
        overrides[ident_clean] = strat_clean
    return overrides


def _serialize_conflict(
    conflict: RuleConflict,
    overrides: dict[str, str],
    default_strategy: str,
) -> dict[str, Any]:
    """Build a serializable dictionary for a detected rule conflict with its effective resolution."""
    resolved = overrides.get(
        conflict.identifier,
        overrides.get(conflict.identifier.lower(), default_strategy),
    )
    return {
        "rule_type": conflict.rule_type,
        "identifier": conflict.identifier,
        "existing_target": conflict.existing_target,
        "imported_target": conflict.imported_target,
        "existing_priority": conflict.existing_priority,
        "imported_priority": conflict.imported_priority,
        "resolution": resolved,
    }


def _print_human_import_report(
    result: ImportResult,
    conflict_rows: list[dict[str, Any]],
    *,
    dry_run: bool,
    import_disabled: bool,
    force_enable: bool,
    quiet: bool,
    settings: Any,
    show_extension_categories: bool = False,
) -> None:
    """Render a readable CLI report for rule import preview or merge execution."""
    if quiet:
        return

    heading = "[DRY-RUN] Rule Import Preview" if dry_run else "Rule Import Summary"
    if import_disabled:
        stage_note = "disabled for review"
    elif result.preserve_states and not force_enable:
        stage_note = "preserved from backup"
    else:
        stage_note = "enabled immediately"
    print(f"{heading} ({result.source_format})")
    print(f"  New rule staging: {stage_note}")
    print(
        f"  Extracted: {len(result.keyword_rules)} keyword rule(s), "
        f"{len(result.policies)} policy rule(s)"
    )

    if result.keyword_rules:
        print("  Keyword Rules:")
        for kw, target in result.keyword_rules.items():
            print(f"    - {kw} -> {target}")

    if result.policies:
        print("  Policy Rules:")
        for pol in result.policies:
            p_type = pol.get("type", "keyword")
            act = pol.get("action")
            badges: list[str] = []
            if act:
                badges.append(str(act))
            conds = pol.get("conditions")
            if isinstance(conds, list) and conds:
                badges.append(f"mode={pol.get('match_mode', 'all')}")
                badges.append(f"{len(conds)} clauses")
            elif pol.get("match_mode"):
                badges.append(f"mode={pol['match_mode']}")
            if pol.get("negate"):
                badges.append("negate")
            if pol.get("regex"):
                badges.append("regex")
            if pol.get("case_sensitive"):
                badges.append("case-sensitive")
            badge_str = "".join(f" [{b}]" for b in badges)
            rename_pat = str(pol.get("rename_pattern") or "").strip()
            rename_str = f" [rename={rename_pat}]" if rename_pat else ""
            print(
                f"    - ({p_type}{badge_str}) {pol.get('expression', '')} -> "
                f"{pol.get('target_path', '')}{rename_str} [priority={pol.get('priority', 75)}]"
            )

    if conflict_rows:
        print(f"  Conflicts ({len(conflict_rows)}):")
        for row in conflict_rows:
            print(
                f"    - [{row['rule_type']}] {row['identifier']}: "
                f"existing='{row['existing_target']}' vs imported='{row['imported_target']}' "
                f"-> {row['resolution']}"
            )

    if result.warnings:
        print(f"  Warnings ({len(result.warnings)}):")
        for warn in result.warnings:
            print(f"    ! {warn}")

    if dry_run:
        print("  Dry-run complete: no settings were modified.")
    else:
        active_kw = len(getattr(settings, "KEYWORD_RULES", {}) or {})
        disabled_kw = len(getattr(settings, "DISABLED_KEYWORD_RULES", {}) or {})
        total_pol = len(getattr(settings, "POLICIES", []) or [])
        print(
            f"  Settings updated: {active_kw} active keyword(s), "
            f"{disabled_kw} disabled keyword(s), {total_pol} policy rule(s)."
        )

    if show_extension_categories and result.extension_categories:
        print("  Extension Categories:")
        for cat_folder, exts in result.extension_categories.items():
            ext_str = (
                ", ".join(str(e) for e in exts)
                if isinstance(exts, (list, tuple, set))
                else str(exts)
            )
            print(f"    - {ext_str} -> {cat_folder}")


def _stage_import_result(
    args: argparse.Namespace,
    import_res: ImportResult,
    *,
    root_settings: AppSettings,
    target_settings: Any,
    scope_label: str,
    is_json: bool,
    quiet: bool,
    merge_error_prefix: str,
    selected_packs: list[str] | None = None,
    include_backup_fields: bool = False,
    show_extension_categories: bool = False,
) -> NoReturn:
    """Resolve conflicts, optionally merge ``ImportResult`` into settings, and emit CLI output."""
    dry_run = bool(getattr(args, "dry_run", False))
    default_strategy = str(getattr(args, "conflict_strategy", "keep_existing"))
    raw_resolves = list(getattr(args, "resolve", None) or [])
    overrides = _parse_resolution_overrides(raw_resolves, json_mode=is_json)
    force_disabled = bool(getattr(args, "force_disabled", False))
    force_enabled = bool(getattr(args, "force_enabled", False))

    if force_disabled:
        import_disabled = True
        force_enable = False
    elif force_enabled:
        import_disabled = False
        force_enable = True
    elif import_res.preserve_states:
        import_disabled = False
        force_enable = False
    else:
        import_disabled = True
        force_enable = False

    from app.core.rule_importers import RuleConflictAnalyzer
    from app.core.rule_templates import build_starter_template_preview_rows

    preview_rows = (
        build_starter_template_preview_rows(
            selected_packs,
            target_settings,
            stage_disabled=import_disabled,
        )
        if selected_packs is not None
        else None
    )

    conflicts = RuleConflictAnalyzer.analyze(import_res, target_settings)
    conflict_rows = [
        _serialize_conflict(c, overrides, default_strategy) for c in conflicts
    ]

    effective_resolutions: dict[str, str] = dict(overrides)
    for c in conflicts:
        if (
            c.identifier not in effective_resolutions
            and c.identifier.lower() in overrides
        ):
            effective_resolutions[c.identifier] = overrides[c.identifier.lower()]

    if not dry_run:
        try:
            import_res.merge_into_settings(
                target_settings,
                resolutions=effective_resolutions,
                default_strategy=default_strategy,
                import_disabled=import_disabled,
                force_enable=force_enable,
            )
            root_settings.flush()
        except (OSError, ValueError) as exc:
            emit_cli_error(
                f"{merge_error_prefix}: {exc}",
                json_mode=is_json,
                exit_code=1,
            )

    summary: dict[str, Any] = {}
    if selected_packs is not None:
        summary["selected_packs"] = len(selected_packs)
    summary["extracted_keywords"] = len(import_res.keyword_rules)
    if include_backup_fields:
        summary["extracted_disabled_keywords"] = len(import_res.disabled_keyword_rules)
        summary["extracted_learned_rules"] = len(import_res.learned_rules)
        summary["extracted_disabled_learned_rules"] = len(
            import_res.disabled_learned_rules
        )
    summary["extracted_extension_categories"] = len(import_res.extension_categories)
    summary["extracted_policies"] = len(import_res.policies)
    if include_backup_fields:
        summary["extracted_folder_scopes"] = len(import_res.folder_rule_scopes)
    summary["conflicts"] = len(conflict_rows)
    summary["warnings"] = len(import_res.warnings)
    if include_backup_fields:
        summary["unsupported"] = len(import_res.unsupported)

    if not dry_run:
        summary["active_keyword_count"] = len(
            getattr(target_settings, "KEYWORD_RULES", {}) or {}
        )
        summary["disabled_keyword_count"] = len(
            getattr(target_settings, "DISABLED_KEYWORD_RULES", {}) or {}
        )
        if include_backup_fields:
            summary["learned_rule_count"] = len(
                getattr(target_settings, "LEARNED_RULES", {}) or {}
            )
            summary["disabled_learned_count"] = len(
                getattr(target_settings, "DISABLED_LEARNED_RULES", {}) or {}
            )
        summary["extension_category_count"] = len(
            getattr(target_settings, "EXTENSION_CATEGORIES", {}) or {}
        )
        summary["policy_count"] = len(getattr(target_settings, "POLICIES", []) or [])
        if include_backup_fields:
            summary["folder_scope_count"] = len(
                getattr(root_settings, "FOLDER_RULE_SCOPES", {}) or {}
            )

    payload: dict[str, Any] = {
        "status": "preview" if dry_run else "merged",
        "dry_run": dry_run,
        "scope": scope_label,
        "import_disabled": import_disabled,
    }
    if selected_packs is not None:
        payload["conflict_strategy"] = default_strategy
        payload["selected_packs"] = selected_packs
    if include_backup_fields:
        payload["preserve_states"] = import_res.preserve_states
    payload["source_format"] = import_res.source_format
    payload["keyword_rules"] = import_res.keyword_rules
    if include_backup_fields:
        payload["disabled_keyword_rules"] = import_res.disabled_keyword_rules
        payload["learned_rules"] = import_res.learned_rules
        payload["disabled_learned_rules"] = import_res.disabled_learned_rules
    payload["extension_categories"] = import_res.extension_categories
    payload["policies"] = import_res.policies
    if preview_rows is not None:
        payload["rules"] = preview_rows
    if include_backup_fields:
        payload["folder_rule_scopes"] = import_res.folder_rule_scopes
    payload["conflicts"] = conflict_rows
    payload["warnings"] = import_res.warnings
    if include_backup_fields:
        payload["unsupported"] = import_res.unsupported
    payload["summary"] = summary

    if is_json:
        sys.stdout.write(json.dumps(payload, indent=2) + "\n")
        sys.stdout.flush()
    else:
        _print_human_import_report(
            import_res,
            conflict_rows,
            dry_run=dry_run,
            import_disabled=import_disabled,
            force_enable=force_enable,
            quiet=quiet,
            settings=target_settings,
            show_extension_categories=show_extension_categories,
        )

    sys.exit(0)


def _infer_export_format(output_path: str, explicit_format: str | None) -> str:
    """Resolve canonical export format from explicit flag or destination file suffix."""
    if explicit_format:
        fmt_lower = explicit_format.strip().lower()
        if fmt_lower in ("json", "sortify_json"):
            return "sortify_json"
        if fmt_lower in ("hazel", "hazelrules"):
            return "hazel"
        if fmt_lower in ("ini", "dropit_ini"):
            return "dropit_ini"
        return fmt_lower

    suffix = Path(output_path).suffix.lower()
    if suffix in (".hazelrules", ".plist"):
        return "hazel"
    if suffix == ".ini":
        return "dropit_ini"
    return "sortify_json"


def _resolve_rules_target_settings(
    args: argparse.Namespace,
    default_settings: AppSettings,
    *,
    json_mode: bool,
) -> tuple[AppSettings, Any, str | None]:
    """Resolve root ``AppSettings``, optional ``ScopedSettingsView``, and canonical folder key."""
    from app.config import (
        AppSettings,
        normalize_folder_scope_key,
        resolve_cli_settings_filepath,
    )

    raw_sf = getattr(args, "settings_file", None)
    raw_prof = getattr(args, "profile", None)
    root_settings = default_settings
    if raw_sf is not None or raw_prof is not None:
        from app.core.rule_scopes import validate_cli_profile_exists

        try:
            resolved_fp = resolve_cli_settings_filepath(
                settings_file=raw_sf,
                profile=raw_prof,
            )
            if raw_prof is not None and str(raw_prof).strip() and resolved_fp:
                validate_cli_profile_exists(
                    str(raw_prof),
                    resolved_fp,
                    create_profile=bool(getattr(args, "create_profile", False)),
                )
        except ValueError as err:
            emit_cli_error(f"Error: {err}", json_mode=json_mode, exit_code=2)
        if resolved_fp:
            curr_fp = os.path.normcase(os.path.abspath(str(default_settings.filepath)))
            want_fp = os.path.normcase(os.path.abspath(resolved_fp))
            if curr_fp != want_fp:
                root_settings = AppSettings(filepath=resolved_fp)
                if getattr(default_settings, "_non_interactive", False):
                    object.__setattr__(root_settings, "_non_interactive", True)

    raw_folder = getattr(args, "folder", None)
    if raw_folder is not None and str(raw_folder).strip():
        try:
            scope_key = normalize_folder_scope_key(str(raw_folder).strip())
        except ValueError as err:
            emit_cli_error(f"Error: {err}", json_mode=json_mode, exit_code=2)
        rules_cmd = getattr(args, "rules_command", None)
        local_only = bool(getattr(args, "local_only", False))
        use_global_fallback = (
            (not local_only)
            if rules_cmd in ("list", "enable", "disable", "remove", "add")
            else False
        )
        target_view = root_settings.for_folder(
            scope_key, fallback_to_global=use_global_fallback
        )
        return root_settings, target_view, scope_key

    return root_settings, root_settings, None


def _format_clause_trace_lines(clauses: list[Any], *, indent: int = 4) -> list[str]:
    """Render per-clause evaluation traces into indented human-readable lines."""
    lines: list[str] = []
    pad = " " * indent
    for clause in clauses:
        status = "PASS" if clause.matched else "FAIL"
        neg_prefix = "NOT " if clause.negate else ""
        if clause.node_type == "group":
            lines.append(
                f"{pad}[{status}] {neg_prefix}group({clause.operator}) "
                f"observed={clause.observed}"
            )
            if clause.children:
                lines.extend(
                    _format_clause_trace_lines(clause.children, indent=indent + 2)
                )
        else:
            err_suffix = f" [error: {clause.error}]" if clause.error else ""
            lines.append(
                f"{pad}[{status}] {neg_prefix}{clause.field} {clause.operator} "
                f"'{clause.expected}' | observed: {clause.observed}{err_suffix}"
            )
    return lines


def _print_human_test_report(
    explanations: list[Any],
    *,
    scope_label: str,
    is_directory: bool,
    all_matches: bool,
    quiet: bool,
) -> None:
    """Render a human-readable CLI report for ``rules test``."""
    if quiet:
        return
    if is_directory:
        matched_cnt = sum(1 for item in explanations if item.matched)
        print(
            f"Rule Routing Test (scope: {scope_label}) — "
            f"{matched_cnt} of {len(explanations)} file(s) matched"
        )
    for exp in explanations:
        print(f"File: {exp.file_path}")
        if exp.matched and exp.winning_rule is not None:
            winner = exp.winning_rule
            dest = winner.target_path or "(no folder move)"
            act_suffix = f" [action={winner.action}]" if winner.action else ""
            print(
                f"  Winner: [{winner.tier}] {winner.rule_label} -> {dest}{act_suffix}"
            )
            if exp.clauses:
                print("  Clauses:")
                for line in _format_clause_trace_lines(exp.clauses):
                    print(line)
        elif exp.halted:
            print(f"  Winner: None (halted by '{exp.halted_by}')")
        else:
            print("  Winner: None (no active rule matched)")

        if exp.shadowed_matches:
            print(f"  Shadowed / Runner-Up Matches ({len(exp.shadowed_matches)}):")
            for cand in exp.shadowed_matches:
                c_dest = cand.target_path or "(no folder move)"
                c_act = f" [action={cand.action}]" if cand.action else ""
                blocked = " (blocked by halt)" if cand.blocked_by_halt else ""
                print(
                    f"    - [{cand.tier}] {cand.rule_label} -> {c_dest}{c_act}{blocked}"
                )
                if all_matches and cand.clauses:
                    for line in _format_clause_trace_lines(cand.clauses, indent=6):
                        print(line)


def _handle_rules_test(
    args: argparse.Namespace,
    *,
    root_settings: AppSettings,
    target_view: Any,
    scope_key: str | None,
    scope_label: str,
    is_json: bool,
    quiet: bool,
) -> NoReturn:
    """Execute ``smart-autosorter rules test <PATH>`` offline without modifying files."""
    from app.core.metadata import explain_file_routing
    from app.core.scanner import get_files_recursively

    raw_target = str(getattr(args, "target_path", "") or "").strip()
    if not raw_target:
        emit_cli_error(
            "Error: Missing file or directory path for 'rules test'.",
            json_mode=is_json,
            exit_code=2,
        )

    target_path = Path(raw_target).expanduser()
    if not target_path.exists():
        emit_cli_error(
            f"Error: Path does not exist: '{raw_target}'.",
            json_mode=is_json,
            exit_code=2,
        )

    all_matches = bool(getattr(args, "all_matches", False))
    resolved_target = target_path.resolve()

    if resolved_target.is_file():
        from app.core.rule_scopes import resolve_closest_folder_scope

        effective_folder = scope_key or resolve_closest_folder_scope(
            root_settings, resolved_target
        )
        effective_scope_label = effective_folder or "global"
        exp = explain_file_routing(
            str(resolved_target),
            root_settings,
            folder=effective_folder,
            abs_file_path=str(resolved_target),
        )
        exp_dict = exp.to_dict()
        payload: dict[str, Any] = {
            "status": "ok",
            "scope": effective_scope_label,
            "is_directory": False,
            "all_matches": all_matches,
            **exp_dict,
            "results": [exp_dict],
        }
        if is_json:
            sys.stdout.write(json.dumps(payload, indent=2) + "\n")
            sys.stdout.flush()
        else:
            _print_human_test_report(
                [exp],
                scope_label=effective_scope_label,
                is_directory=False,
                all_matches=all_matches,
                quiet=quiet,
            )
        sys.exit(0)

    if resolved_target.is_dir():
        dir_str = str(resolved_target)
        effective_folder = scope_key or dir_str
        discovered = sorted(get_files_recursively(dir_str, settings=target_view))
        explanations = [
            explain_file_routing(
                rel_p,
                root_settings,
                folder=effective_folder,
                abs_file_path=os.path.abspath(os.path.join(dir_str, rel_p)),
                base_dir=dir_str,
            )
            for rel_p in discovered
        ]
        result_dicts = [item.to_dict() for item in explanations]
        matched_files = sum(1 for item in explanations if item.matched)
        payload = {
            "status": "ok",
            "scope": scope_label if scope_key else effective_folder,
            "is_directory": True,
            "all_matches": all_matches,
            "directory": dir_str,
            "total_files": len(explanations),
            "matched_files": matched_files,
            "results": result_dicts,
        }
        if is_json:
            sys.stdout.write(json.dumps(payload, indent=2) + "\n")
            sys.stdout.flush()
        else:
            _print_human_test_report(
                explanations,
                scope_label=scope_label,
                is_directory=True,
                all_matches=all_matches,
                quiet=quiet,
            )
        sys.exit(0)

    emit_cli_error(
        f"Error: Unsupported path type for 'rules test': '{raw_target}'.",
        json_mode=is_json,
        exit_code=2,
    )


def handle_rules_command(args: argparse.Namespace, settings: AppSettings) -> bool:
    """Execute ``rules`` subcommands (``import``, ``export``, ``test``, ``list``, ``add``, ``remove``, ``enable``, ``disable``).

    Parameters
    ----------
    args : argparse.Namespace
        Parsed CLI arguments.
    settings : AppSettings
        Active application settings instance.

    Returns
    -------
    bool
        True if the ``rules`` subcommand was handled, False otherwise.
    """
    if getattr(args, "subcommand", None) != "rules":
        return False

    is_json = bool(getattr(args, "json", False))
    quiet = bool(getattr(args, "quiet", False))
    rules_cmd = getattr(args, "rules_command", None)

    if not rules_cmd:
        emit_cli_error(
            "Error: Missing rules subcommand. Use 'list', 'add', 'remove', 'enable', 'disable', 'templates', 'import', or 'export'.",
            json_mode=is_json,
            exit_code=2,
        )

    root_settings, target_view, scope_key = _resolve_rules_target_settings(
        args,
        settings,
        json_mode=is_json,
    )
    scope_label = scope_key or "global"

    if rules_cmd == "templates":
        tpl_cmd = getattr(args, "templates_command", None)
        if not tpl_cmd:
            emit_cli_error(
                "Error: Missing 'rules templates' subcommand. Use 'list' or 'apply'.",
                json_mode=is_json,
                exit_code=2,
            )

        effective_tpl_view = (
            root_settings.for_folder(scope_key, fallback_to_global=True)
            if scope_key is not None
            else root_settings
        )

        if tpl_cmd == "list":
            from app.core.rule_templates import (
                build_starter_template_preview_rows,
                get_starter_template_status,
                get_starter_templates,
            )

            packs = get_starter_templates()
            pack_rows: list[dict[str, Any]] = []
            for pack in packs:
                status = get_starter_template_status(pack, effective_tpl_view)
                preview_rows = build_starter_template_preview_rows(
                    [pack.id],
                    effective_tpl_view,
                    stage_disabled=True,
                )
                pack_rows.append(
                    {
                        "id": pack.id,
                        "title": pack.title,
                        "description": pack.description,
                        "icon": pack.icon,
                        "status": status,
                        "recommended_presets": list(pack.recommended_presets),
                        "keyword_count": len(pack.keyword_rules),
                        "policy_count": len(pack.policies),
                        "extension_category_count": len(pack.extension_categories),
                        "rules": preview_rows,
                    }
                )

            payload = {
                "status": "ok",
                "scope": scope_label,
                "count": len(pack_rows),
                "templates": pack_rows,
            }
            if is_json:
                sys.stdout.write(json.dumps(payload, indent=2) + "\n")
                sys.stdout.flush()
            elif not quiet:
                print(f"Starter Rule Template Packs (scope: {scope_label})")
                for item in pack_rows:
                    badge = str(item["status"]).upper()
                    print(
                        f"  - {item['id']} [{badge}]: {item['title']} "
                        f"({item['keyword_count']} keyword(s), {item['policy_count']} policy rule(s), "
                        f"{item['extension_category_count']} extension group(s))"
                    )
                    print(f"      {item['description']}")
            sys.exit(0)

        if tpl_cmd == "apply":
            raw_pack_args = list(getattr(args, "pack_ids", None) or [])
            requested_ids: list[str] = []
            for token in raw_pack_args:
                for part in str(token).split(","):
                    clean = part.strip()
                    if clean:
                        requested_ids.append(clean)

            if not requested_ids:
                emit_cli_error(
                    "Error: Specify at least one starter template PACK_ID (or 'all') for 'rules templates apply'.",
                    json_mode=is_json,
                    exit_code=2,
                )

            from app.core.rule_templates import (
                build_starter_template_import_result,
                get_starter_template_by_id,
                get_starter_templates,
            )

            all_packs = get_starter_templates()
            if len(requested_ids) == 1 and requested_ids[0].lower() == "all":
                selected_ids = [p.id for p in all_packs]
            else:
                unknown_ids = [
                    pid
                    for pid in requested_ids
                    if get_starter_template_by_id(pid) is None
                ]
                if unknown_ids:
                    valid_ids = ", ".join(p.id for p in all_packs)
                    emit_cli_error(
                        f"Error: Unknown starter template pack ID(s): {', '.join(unknown_ids)}. "
                        f"Available packs: {valid_ids}.",
                        json_mode=is_json,
                        exit_code=2,
                    )
                selected_ids = list(dict.fromkeys(requested_ids))

            import_res = build_starter_template_import_result(selected_ids)
            _stage_import_result(
                args,
                import_res,
                root_settings=root_settings,
                target_settings=effective_tpl_view,
                scope_label=scope_label,
                is_json=is_json,
                quiet=quiet,
                merge_error_prefix="Error applying starter templates",
                selected_packs=selected_ids,
                include_backup_fields=False,
                show_extension_categories=True,
            )

    if rules_cmd == "import":
        raw_file = getattr(args, "file_opt", None) or getattr(args, "file_path", None)
        if not raw_file or not str(raw_file).strip():
            emit_cli_error(
                "Error: Missing rule file path for 'rules import'.",
                json_mode=is_json,
                exit_code=2,
            )

        rule_path = Path(str(raw_file).strip()).expanduser()
        if not rule_path.exists() or not rule_path.is_file():
            emit_cli_error(
                f"Error: Rule file not found: '{rule_path}'",
                json_mode=is_json,
                exit_code=1,
            )

        from app.core.rule_importers import get_rule_importer

        try:
            importer = get_rule_importer(rule_path)
            import_res = importer.parse_file(rule_path)
        except (ValueError, OSError) as exc:
            emit_cli_error(
                f"Error: {exc}",
                json_mode=is_json,
                exit_code=1,
            )

        has_any_rules = bool(
            import_res.keyword_rules
            or import_res.disabled_keyword_rules
            or import_res.learned_rules
            or import_res.disabled_learned_rules
            or import_res.extension_categories
            or import_res.policies
            or import_res.folder_rule_scopes
        )
        has_fatal_parse_error = (
            not has_any_rules
            and not import_res.unsupported
            and any(
                w.startswith(
                    ("Failed to parse", "Failed to read", "Invalid ", "Unrecognized ")
                )
                for w in import_res.warnings
            )
        )
        if has_fatal_parse_error:
            emit_cli_error(
                f"Error: {import_res.warnings[0]}",
                json_mode=is_json,
                exit_code=1,
            )

        _stage_import_result(
            args,
            import_res,
            root_settings=root_settings,
            target_settings=target_view,
            scope_label=scope_label,
            is_json=is_json,
            quiet=quiet,
            merge_error_prefix="Error saving imported rules",
            include_backup_fields=True,
            show_extension_categories=False,
        )

    if rules_cmd == "export":
        raw_out = getattr(args, "output_opt", None) or getattr(
            args, "output_path", None
        )
        if not raw_out or not str(raw_out).strip():
            emit_cli_error(
                "Error: Missing destination file path for 'rules export'.",
                json_mode=is_json,
                exit_code=2,
            )

        out_str = str(raw_out).strip()
        resolved_fmt = _infer_export_format(
            out_str, getattr(args, "export_format", None)
        )
        dry_run = bool(getattr(args, "dry_run", False))

        from app.core.rule_templates import export_active_rules, plan_rule_export

        try:
            export_plan = plan_rule_export(
                root_settings, resolved_fmt, folder=scope_key
            )
        except ValueError as exc:
            emit_cli_error(
                f"Error planning rule export: {exc}",
                json_mode=is_json,
                exit_code=1,
            )

        skipped_payload = [s.to_dict() for s in export_plan.skipped_rules]

        def _print_export_summary(*, is_dry: bool, target_label: str) -> None:
            verb = "[DRY-RUN] Would export" if is_dry else "Exported"
            parts: list[str] = [
                f"{export_plan.keyword_count} keyword rule(s)",
                f"{export_plan.policy_count} policy rule(s)",
            ]
            if export_plan.learned_count:
                parts.append(f"{export_plan.learned_count} learned rule(s)")
            if export_plan.extension_count:
                parts.append(f"{export_plan.extension_count} extension group(s)")
            summary_line = (
                f"{verb} {export_plan.written_count} rule(s) "
                f"({', '.join(parts)}) as '{resolved_fmt}' to '{target_label}'."
            )
            if export_plan.skipped_count > 0:
                summary_line += (
                    f" Skipped {export_plan.skipped_count} incompatible rule(s)."
                )
            print(summary_line)
            for item in export_plan.skipped_rules:
                print(f"  - Skipped: {item.label} ({item.reason})")

        if dry_run:
            dest_preview = str(Path(out_str).expanduser())
            payload = {
                "status": "preview",
                "dry_run": True,
                "scope": scope_label,
                "format": resolved_fmt,
                "output_path": dest_preview,
                "keyword_count": export_plan.keyword_count,
                "learned_count": export_plan.learned_count,
                "extension_count": export_plan.extension_count,
                "policy_count": export_plan.policy_count,
                "written_count": export_plan.written_count,
                "skipped_count": export_plan.skipped_count,
                "skipped_rules": skipped_payload,
            }
            if is_json:
                sys.stdout.write(json.dumps(payload, indent=2) + "\n")
                sys.stdout.flush()
            elif not quiet:
                _print_export_summary(is_dry=True, target_label=dest_preview)
            sys.exit(0)

        try:
            written_path = export_active_rules(
                root_settings,
                resolved_fmt,
                out_str,
                folder=scope_key,
            )
        except (ValueError, OSError) as exc:
            emit_cli_error(
                f"Error exporting rules: {exc}",
                json_mode=is_json,
                exit_code=1,
            )

        payload = {
            "status": "exported",
            "dry_run": False,
            "scope": scope_label,
            "format": resolved_fmt,
            "output_path": str(written_path),
            "keyword_count": export_plan.keyword_count,
            "learned_count": export_plan.learned_count,
            "extension_count": export_plan.extension_count,
            "policy_count": export_plan.policy_count,
            "written_count": export_plan.written_count,
            "skipped_count": export_plan.skipped_count,
            "skipped_rules": skipped_payload,
        }
        if is_json:
            sys.stdout.write(json.dumps(payload, indent=2) + "\n")
            sys.stdout.flush()
        elif not quiet:
            _print_export_summary(is_dry=False, target_label=str(written_path))
        sys.exit(0)

    if rules_cmd == "test":
        _handle_rules_test(
            args,
            root_settings=root_settings,
            target_view=target_view,
            scope_key=scope_key,
            scope_label=scope_label,
            is_json=is_json,
            quiet=quiet,
        )

    return handle_rules_crud_subcommand(
        rules_cmd,
        args,
        root_settings=root_settings,
        target_view=target_view,
        scope_label=scope_label,
        is_json=is_json,
        quiet=quiet,
    )
