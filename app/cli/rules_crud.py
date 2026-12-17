"""CLI CRUD subcommand handlers (list, add, remove, enable, disable) for Sortify rules."""

from __future__ import annotations

import argparse
import copy
import fnmatch
import json
import re
import sys
from collections.abc import Callable, Iterator
from typing import TYPE_CHECKING, Any

from app.cli.confirmation import add_confirmation_args, require_confirmation
from app.cli.dry_run import build_dry_run_payload
from app.cli.error_emitter import emit_cli_error
from app.cli.settings_args import build_global_subparser_parent

if TYPE_CHECKING:
    from app.config import AppSettings

_NORM_LEARNED_KEY_RE = re.compile(r"[_\-\s.]+")

_RULES_CRUD_SETTINGS_HELP = "Optional path to a specific Sortify settings.json file"

_VALID_RULE_KINDS = ("keyword", "learned", "extension", "policy")
_VALID_POLICY_TYPES = (
    "keyword",
    "pattern",
    "override",
    "action",
    "compliance",
    "unarchive",
    "duplicate",
    "age",
    "modified_date",
    "created_date",
    "exif_date",
    "size",
    "glob",
    "regex",
    "extension",
)
_POLICY_TYPE_ALIASES = {
    "glob": "pattern",
    "regex": "pattern",
    "extension": "pattern",
    "duplicate": "duplicate",
}


class _SupportedPolicyActions:
    """Lazy container deriving CLI ``--action`` choices from ``PolicyEngine.SUPPORTED_ACTIONS``."""

    @staticmethod
    def _actions() -> tuple[str, ...]:
        from app.core.policy_engine import PolicyEngine

        return tuple(sorted(PolicyEngine.SUPPORTED_ACTIONS))

    def __iter__(self) -> Iterator[str]:
        return iter(self._actions())

    def __contains__(self, item: object) -> bool:
        return isinstance(item, str) and item in self._actions()

    def __bool__(self) -> bool:
        return True

    def __len__(self) -> int:
        return len(self._actions())

    def __repr__(self) -> str:
        return repr(self._actions())


_VALID_POLICY_ACTIONS = _SupportedPolicyActions()


def _normalize_policy_extension(raw_expr: str) -> str:
    """Normalize a ``--type extension`` policy expression to a leading-dot mask."""
    cleaned = raw_expr.strip()
    if "/" in cleaned or "\\" in cleaned:
        raise ValueError(
            f"Invalid extension expression '{raw_expr}': path separators are not allowed."
        )
    bare = cleaned.lstrip(".")
    if not bare:
        raise ValueError(
            "Extension expression must contain a non-empty file extension (e.g. 'pdf' or '.pdf')."
        )
    return f".{bare.lower()}"


def _format_validation_error(exc: ValueError) -> str:
    """Format a Pydantic ValidationError or ValueError into a concise message."""
    from pydantic import ValidationError

    if isinstance(exc, ValidationError):
        messages: list[str] = []
        for err in exc.errors():
            raw_msg = str(err.get("msg", "")).strip()
            if raw_msg.startswith("Value error, "):
                raw_msg = raw_msg[len("Value error, ") :].strip()
            if raw_msg and raw_msg not in messages:
                messages.append(raw_msg)
        if messages:
            return "; ".join(messages)
    return str(exc).strip() or type(exc).__name__


def register_crud_subparsers(
    rules_subparsers: argparse._SubParsersAction,
    add_rules_common: Callable[[argparse.ArgumentParser], None],
) -> None:
    """Register ``list``, ``add``, ``remove``, ``enable``, and ``disable`` subparsers."""
    p_list = rules_subparsers.add_parser(
        "list",
        parents=[
            build_global_subparser_parent(settings_help=_RULES_CRUD_SETTINGS_HELP)
        ],
        help="List active and disabled rules in global or folder-scoped settings",
    )
    add_rules_common(p_list)
    p_list.add_argument(
        "--kind",
        type=str,
        choices=["all", *_VALID_RULE_KINDS],
        default="all",
        help="Filter rules by kind (all, keyword, learned, extension, policy)",
    )
    p_list.add_argument(
        "--status",
        type=str,
        choices=["all", "active", "disabled"],
        default="all",
        help="Filter rules by state (all, active, disabled)",
    )
    p_list.add_argument(
        "--local-only",
        action="store_true",
        default=False,
        help="Inspect only raw folder-local overrides when --folder is specified (exclude inherited global rules)",
    )

    p_add = rules_subparsers.add_parser(
        "add",
        parents=[
            build_global_subparser_parent(settings_help=_RULES_CRUD_SETTINGS_HELP)
        ],
        help="Add or update a keyword, learned, extension, or policy rule",
    )
    add_rules_common(p_add)
    p_add.add_argument(
        "pattern_pos",
        nargs="?",
        default=None,
        metavar="PATTERN",
        help="Keyword, learned stem, comma-separated extensions, or policy expression",
    )
    p_add.add_argument(
        "target_pos",
        nargs="?",
        default=None,
        metavar="TARGET",
        help="Relative destination folder path (e.g. Finances/Invoices)",
    )
    p_add.add_argument(
        "--pattern",
        dest="pattern_opt",
        type=str,
        default=None,
        help="Rule pattern or expression",
    )
    p_add.add_argument(
        "--target",
        dest="target_opt",
        type=str,
        default=None,
        help="Relative destination folder path",
    )
    p_add.add_argument(
        "--kind",
        type=str,
        choices=list(_VALID_RULE_KINDS),
        default="keyword",
        help="Rule table kind (default: keyword)",
    )
    p_add.add_argument(
        "--type",
        dest="policy_type",
        type=str,
        choices=list(_VALID_POLICY_TYPES),
        default="keyword",
        help="Condition type when --kind=policy (default: keyword)",
    )
    p_add.add_argument(
        "--action",
        dest="policy_action",
        type=str,
        choices=_VALID_POLICY_ACTIONS,
        default=None,
        metavar="ACTION",
        help=(
            "Lifecycle action when --kind=policy "
            "(archive, quarantine, redact, retain, trash, unarchive; "
            "omit to route files to the destination folder)"
        ),
    )
    p_add.add_argument(
        "--priority",
        type=int,
        default=75,
        help="Evaluation priority (0-100) when --kind=policy (default: 75)",
    )
    halting_group = p_add.add_mutually_exclusive_group()
    halting_group.add_argument(
        "--halting",
        action="store_true",
        dest="halting",
        default=False,
        help="Stop evaluating lower-priority rules if this policy does not match (when --kind=policy)",
    )
    halting_group.add_argument(
        "--no-halting",
        action="store_false",
        dest="halting",
        default=argparse.SUPPRESS,
        help="Continue evaluating lower-priority rules if this policy does not match (default)",
    )
    p_add.add_argument(
        "--rename-pattern",
        type=str,
        default=None,
        help="Optional rename template when --kind=policy",
    )
    p_add.add_argument(
        "--match-mode",
        dest="match_mode",
        type=str,
        choices=["all", "any", "none"],
        default=None,
        help="Compound boolean combinator when --kind=policy with --condition (all, any, none)",
    )
    p_add.add_argument(
        "--condition",
        dest="conditions",
        action="append",
        default=None,
        metavar="FIELD:OPERATOR:VALUE",
        help=(
            "Repeatable compound condition clause when --kind=policy, formatted as "
            "'field:operator:value' (prefix with '!' to negate; e.g. 'extension:equals:pdf', "
            "'size:metadata:> 5MB')"
        ),
    )
    p_add.add_argument(
        "--disabled",
        action="store_true",
        default=False,
        help="Create the rule in disabled state",
    )

    p_remove = rules_subparsers.add_parser(
        "remove",
        parents=[
            build_global_subparser_parent(settings_help=_RULES_CRUD_SETTINGS_HELP)
        ],
        help="Remove a rule by pattern or expression",
    )
    add_rules_common(p_remove)
    p_remove.add_argument(
        "pattern_pos",
        nargs="?",
        default=None,
        metavar="PATTERN",
        help="Rule pattern, extension, category, or policy expression to remove",
    )
    p_remove.add_argument(
        "--pattern",
        dest="pattern_opt",
        type=str,
        default=None,
        help="Rule pattern, extension, category, or policy expression to remove",
    )
    p_remove.add_argument(
        "--kind",
        type=str,
        choices=["all", *_VALID_RULE_KINDS],
        default="all",
        help="Restrict removal to a specific rule kind (default: all)",
    )
    p_remove.add_argument(
        "--local-only",
        action="store_true",
        default=False,
        help="Restrict --folder removal to folder-local overrides only",
    )
    add_confirmation_args(
        p_remove,
        yes_help="Confirm removing matching rules without prompting",
        dry_run_help="Preview matching rules that would be removed without saving settings",
    )

    p_enable = rules_subparsers.add_parser(
        "enable",
        parents=[
            build_global_subparser_parent(settings_help=_RULES_CRUD_SETTINGS_HELP)
        ],
        help="Enable disabled keyword, learned, extension, or policy rules",
    )
    add_rules_common(p_enable)
    p_enable.add_argument(
        "pattern_pos",
        nargs="?",
        default=None,
        metavar="PATTERN",
        help="Rule pattern, wildcard (e.g. '*.log', 'invoice*'), or policy expression to enable",
    )
    p_enable.add_argument(
        "--pattern",
        dest="pattern_opt",
        type=str,
        default=None,
        help="Rule pattern, wildcard, or policy expression to enable",
    )
    p_enable.add_argument(
        "--all",
        action="store_true",
        dest="match_all",
        default=False,
        help="Enable all disabled rules matching the selected --kind",
    )
    p_enable.add_argument(
        "--kind",
        type=str,
        choices=["all", *_VALID_RULE_KINDS],
        default="all",
        help="Restrict enable operation to a specific rule kind (default: all)",
    )
    p_enable.add_argument(
        "--local-only",
        action="store_true",
        default=False,
        help="Restrict --folder enable operation to folder-local overrides only",
    )

    p_disable = rules_subparsers.add_parser(
        "disable",
        parents=[
            build_global_subparser_parent(settings_help=_RULES_CRUD_SETTINGS_HELP)
        ],
        help="Disable active keyword, learned, extension, or policy rules",
    )
    add_rules_common(p_disable)
    p_disable.add_argument(
        "pattern_pos",
        nargs="?",
        default=None,
        metavar="PATTERN",
        help="Rule pattern, wildcard (e.g. '*.log', 'invoice*'), or policy expression to disable",
    )
    p_disable.add_argument(
        "--pattern",
        dest="pattern_opt",
        type=str,
        default=None,
        help="Rule pattern, wildcard, or policy expression to disable",
    )
    p_disable.add_argument(
        "--all",
        action="store_true",
        dest="match_all",
        default=False,
        help="Disable all active rules matching the selected --kind",
    )
    p_disable.add_argument(
        "--kind",
        type=str,
        choices=["all", *_VALID_RULE_KINDS],
        default="all",
        help="Restrict disable operation to a specific rule kind (default: all)",
    )
    p_disable.add_argument(
        "--local-only",
        action="store_true",
        default=False,
        help="Restrict --folder disable operation to folder-local overrides only",
    )
    add_confirmation_args(
        p_disable,
        yes_help="Confirm bulk disabling rules without prompting",
        dry_run_help="Preview matching rules that would be disabled without saving settings",
    )


def _collect_rule_rows(
    view: Any,
    *,
    scope_label: str,
    kind_filter: str = "all",
    status_filter: str = "all",
) -> list[dict[str, Any]]:
    """Collect normalized rule rows in runtime evaluation order with disabled rows last."""
    from app.core.policy_engine import (
        compute_active_rule_masking,
        is_pre_learned_policy,
    )
    from app.core.rule_scopes import classify_rule_origin

    active_pre_policies: list[tuple[int, int, dict[str, Any]]] = []
    active_learned: list[dict[str, Any]] = []
    active_post_policies: list[tuple[int, int, dict[str, Any]]] = []
    active_keyword: list[dict[str, Any]] = []
    active_extension: list[dict[str, Any]] = []
    disabled_rows: list[dict[str, Any]] = []
    masked_map = compute_active_rule_masking(view)

    if kind_filter in ("all", "policy"):
        for idx, pol in enumerate(getattr(view, "POLICIES", []) or []):
            if not isinstance(pol, dict):
                continue
            enabled = pol.get("enabled") is not False
            status_str = "active" if enabled else "disabled"
            if status_filter not in ("all", status_str):
                continue
            prio = int(pol.get("priority", 75))
            pre_learned = is_pre_learned_policy(pol)
            masker = masked_map.get(("policy", idx)) if enabled else None
            row: dict[str, Any] = {
                "kind": "policy",
                "policy_type": str(pol.get("type", "keyword")),
                "pattern": str(pol.get("expression", "")),
                "target": str(pol.get("target_path", "")),
                "action": str(pol.get("action") or "move"),
                "priority": prio,
                "precedence": (
                    ("Pre-Policy" if pre_learned else "Policy")
                    if enabled
                    else "Disabled"
                ),
                "halting": bool(pol.get("halting", False)),
                "enabled": enabled,
                "status": status_str,
                "origin": classify_rule_origin(view, "policy", policy=pol),
                "masked_by": masker,
                "scope": scope_label,
            }
            rename_pat = str(pol.get("rename_pattern") or "").strip()
            if rename_pat:
                row["rename_pattern"] = rename_pat
            if "match_mode" in pol:
                row["match_mode"] = str(pol.get("match_mode", "all"))
            if isinstance(pol.get("conditions"), list) and pol.get("conditions"):
                row["conditions"] = list(pol["conditions"])
            if not enabled:
                disabled_rows.append(row)
            elif pre_learned:
                active_pre_policies.append((-prio, idx, row))
            else:
                active_post_policies.append((-prio, idx, row))

    if kind_filter in ("all", "learned"):
        if status_filter in ("all", "active"):
            for k, v in (getattr(view, "LEARNED_RULES", {}) or {}).items():
                active_learned.append(
                    {
                        "kind": "learned",
                        "pattern": str(k),
                        "target": str(v),
                        "enabled": True,
                        "status": "active",
                        "origin": classify_rule_origin(view, "learned", key=k),
                        "priority": 90,
                        "precedence": "Learned",
                        "masked_by": masked_map.get(("learned", k)),
                        "scope": scope_label,
                    }
                )
        if status_filter in ("all", "disabled"):
            for k, v in (getattr(view, "DISABLED_LEARNED_RULES", {}) or {}).items():
                disabled_rows.append(
                    {
                        "kind": "learned",
                        "pattern": str(k),
                        "target": str(v),
                        "enabled": False,
                        "status": "disabled",
                        "origin": classify_rule_origin(view, "learned", key=k),
                        "priority": 90,
                        "precedence": "Disabled",
                        "masked_by": None,
                        "scope": scope_label,
                    }
                )

    if kind_filter in ("all", "keyword"):
        if status_filter in ("all", "active"):
            for k, v in (getattr(view, "KEYWORD_RULES", {}) or {}).items():
                active_keyword.append(
                    {
                        "kind": "keyword",
                        "pattern": str(k),
                        "target": str(v),
                        "enabled": True,
                        "status": "active",
                        "origin": classify_rule_origin(view, "keyword", key=k),
                        "priority": 80,
                        "precedence": "Keyword",
                        "masked_by": masked_map.get(("keyword", k)),
                        "scope": scope_label,
                    }
                )
        if status_filter in ("all", "disabled"):
            for k, v in (getattr(view, "DISABLED_KEYWORD_RULES", {}) or {}).items():
                disabled_rows.append(
                    {
                        "kind": "keyword",
                        "pattern": str(k),
                        "target": str(v),
                        "enabled": False,
                        "status": "disabled",
                        "origin": classify_rule_origin(view, "keyword", key=k),
                        "priority": 80,
                        "precedence": "Disabled",
                        "masked_by": None,
                        "scope": scope_label,
                    }
                )

    if kind_filter in ("all", "extension"):

        def _append_ext_rows(
            ext_map: dict[str, Any], *, is_enabled: bool, status_str: str
        ) -> None:
            if not isinstance(ext_map, dict):
                return
            target_list = active_extension if is_enabled else disabled_rows
            precedence_str = "Extension" if is_enabled else "Disabled"
            for cat, raw_exts in ext_map.items():
                ext_origin = classify_rule_origin(view, "extension", key=cat)
                if isinstance(raw_exts, dict):
                    for subcat, sub_exts in raw_exts.items():
                        ext_list = [str(e) for e in (sub_exts or [])]
                        target_list.append(
                            {
                                "kind": "extension",
                                "pattern": ", ".join(ext_list),
                                "extensions": ext_list,
                                "target": f"{cat}/{subcat}",
                                "enabled": is_enabled,
                                "status": status_str,
                                "origin": ext_origin,
                                "priority": 50,
                                "precedence": precedence_str,
                                "masked_by": None,
                                "scope": scope_label,
                            }
                        )
                elif isinstance(raw_exts, list):
                    ext_list = [str(e) for e in raw_exts]
                    target_list.append(
                        {
                            "kind": "extension",
                            "pattern": ", ".join(ext_list),
                            "extensions": ext_list,
                            "target": str(cat),
                            "enabled": is_enabled,
                            "status": status_str,
                            "origin": ext_origin,
                            "priority": 50,
                            "precedence": precedence_str,
                            "masked_by": None,
                            "scope": scope_label,
                        }
                    )
                elif isinstance(raw_exts, str):
                    target_list.append(
                        {
                            "kind": "extension",
                            "pattern": str(cat),
                            "extensions": [str(cat)],
                            "target": str(raw_exts),
                            "enabled": is_enabled,
                            "status": status_str,
                            "origin": ext_origin,
                            "priority": 50,
                            "precedence": precedence_str,
                            "masked_by": None,
                            "scope": scope_label,
                        }
                    )

        if status_filter in ("all", "active"):
            _append_ext_rows(
                getattr(view, "EXTENSION_CATEGORIES", {}) or {},
                is_enabled=True,
                status_str="active",
            )
        if status_filter in ("all", "disabled"):
            _append_ext_rows(
                getattr(view, "DISABLED_EXTENSION_CATEGORIES", {}) or {},
                is_enabled=False,
                status_str="disabled",
            )

    active_pre_policies.sort(key=lambda item: (item[0], item[1]))
    active_post_policies.sort(key=lambda item: (item[0], item[1]))

    ordered_active: list[dict[str, Any]] = [
        *(row for _, _, row in active_pre_policies),
        *active_learned,
        *(row for _, _, row in active_post_policies),
        *active_keyword,
        *active_extension,
    ]
    for order_idx, row in enumerate(ordered_active, start=1):
        row["execution_order"] = order_idx
    for row in disabled_rows:
        row["execution_order"] = None

    return [*ordered_active, *disabled_rows]


def _parse_cli_condition(raw_clause: str) -> dict[str, Any]:
    """Parse a CLI ``--condition`` string formatted as ``[!]field:operator:value``."""
    cleaned = str(raw_clause or "").strip()
    if not cleaned:
        raise ValueError(
            "Condition clause cannot be empty. Expected 'field:operator:value'."
        )
    negate = False
    if cleaned.startswith("!"):
        negate = True
        cleaned = cleaned[1:].strip()
    parts = cleaned.split(":", 2)
    if len(parts) != 3:
        raise ValueError(
            f"Invalid --condition '{raw_clause}'. Expected 'field:operator:value' "
            "(e.g. 'extension:equals:pdf' or 'size:metadata:> 5MB')."
        )
    field_str, op_str, val_str = (
        parts[0].strip().lower(),
        parts[1].strip().lower(),
        parts[2].strip(),
    )
    if not field_str or not op_str or not val_str:
        raise ValueError(
            f"Invalid --condition '{raw_clause}'. Field, operator, and value must all be non-empty."
        )
    clause: dict[str, Any] = {
        "field": field_str,
        "operator": op_str,
        "value": val_str,
    }
    if negate:
        clause["negate"] = True
    return clause


def _extract_pattern_arg(
    args: argparse.Namespace, *, subcmd: str, json_mode: bool
) -> str:
    """Resolve ``PATTERN`` from ``--pattern`` or positional argument."""
    raw_pat = getattr(args, "pattern_opt", None)
    if raw_pat is None:
        raw_pat = getattr(args, "pattern_pos", None)
    if raw_pat is None or not str(raw_pat).strip():
        emit_cli_error(
            f"Error: Missing rule pattern for 'rules {subcmd}'.",
            json_mode=json_mode,
            exit_code=2,
        )
    return str(raw_pat).strip()


def _find_dict_key_case_insensitive(mapping: dict[str, str], query: str) -> str | None:
    """Find matching key in ``mapping`` by exact match first, then case-insensitive match."""
    if query in mapping:
        return query
    q_lower = query.lower()
    for k in mapping:
        if str(k).lower() == q_lower:
            return k
    return None


def _find_learned_keys(mapping: dict[str, str], query: str) -> list[str]:
    """Find matching keys in ``LEARNED_RULES`` / ``DISABLED_LEARNED_RULES``."""
    if query in mapping:
        return [query]
    norm_q = _NORM_LEARNED_KEY_RE.sub(" ", str(query).lower().strip()).strip()
    if not norm_q:
        return []
    return [
        k
        for k in mapping
        if _NORM_LEARNED_KEY_RE.sub(" ", str(k).lower().strip()).strip() == norm_q
    ]


def handle_rules_crud_subcommand(
    rules_cmd: str,
    args: argparse.Namespace,
    *,
    root_settings: AppSettings,
    target_view: Any,
    scope_label: str,
    is_json: bool,
    quiet: bool,
) -> bool:
    """Execute ``list``, ``add``, ``remove``, ``enable``, or ``disable`` rule subcommands."""
    if rules_cmd == "list":
        kind_filter = str(getattr(args, "kind", "all") or "all")
        status_filter = str(getattr(args, "status", "all") or "all")
        rows = _collect_rule_rows(
            target_view,
            scope_label=scope_label,
            kind_filter=kind_filter,
            status_filter=status_filter,
        )
        folder_scopes = sorted(
            (getattr(root_settings, "FOLDER_RULE_SCOPES", {}) or {}).keys()
        )
        payload = {
            "status": "success",
            "scope": scope_label,
            "count": len(rows),
            "rules": rows,
            "folder_scopes": folder_scopes,
        }
        if is_json:
            sys.stdout.write(json.dumps(payload, indent=2) + "\n")
            sys.stdout.flush()
        else:
            if not rows:
                if not quiet:
                    print(f"No rules configured for scope '{scope_label}'.")
            else:
                if not quiet:
                    print(f"Rules [{scope_label}] ({len(rows)} total):")
                for row in rows:
                    target_disp = row.get("target") or "(none)"
                    extra = ""
                    if row["kind"] == "policy":
                        conds = row.get("conditions")
                        if isinstance(conds, list) and conds:
                            mode_str = row.get("match_mode", "all")
                            extra = (
                                f" [{row['policy_type']}:{row['action']},"
                                f"mode={mode_str},{len(conds)} clauses]"
                            )
                        else:
                            extra = f" [{row['policy_type']}:{row['action']}]"
                    order_prefix = (
                        f"#{row['execution_order']}"
                        if row.get("execution_order") is not None
                        else "-"
                    )
                    prec_stage = row.get("precedence") or row["status"]
                    rename_suffix = (
                        f" [rename={row['rename_pattern']}]"
                        if row.get("rename_pattern")
                        else ""
                    )
                    mask_suffix = (
                        f" [masked by '{row['masked_by']}']"
                        if row.get("masked_by")
                        else ""
                    )
                    origin_label = row.get("origin", "global")
                    print(
                        f"  {order_prefix} [{row['status']}] [{origin_label}] [{prec_stage}] [{row['kind']}{extra}] "
                        f"{row['pattern']} -> {target_disp}{rename_suffix} "
                        f"(priority={row['priority']}){mask_suffix}"
                    )
        sys.exit(0)

    if rules_cmd == "add":
        kind = str(getattr(args, "kind", "keyword") or "keyword").lower()
        raw_conditions = getattr(args, "conditions", None)
        raw_match_mode = getattr(args, "match_mode", None)

        if (raw_conditions or raw_match_mode) and kind != "policy":
            emit_cli_error(
                "Error: --condition and --match-mode are only supported with --kind=policy.",
                json_mode=is_json,
                exit_code=2,
            )
        if raw_match_mode and not raw_conditions:
            emit_cli_error(
                "Error: --match-mode requires at least one --condition clause.",
                json_mode=is_json,
                exit_code=2,
            )

        is_compound_policy = kind == "policy" and bool(raw_conditions)
        if is_compound_policy:
            raw_pat = getattr(args, "pattern_opt", None)
            if raw_pat is None:
                raw_pat = getattr(args, "pattern_pos", None)
            pattern = str(raw_pat).strip() if raw_pat is not None else ""
        else:
            pattern = _extract_pattern_arg(args, subcmd="add", json_mode=is_json)
        raw_target = getattr(args, "target_opt", None)
        if raw_target is None:
            raw_target = getattr(args, "target_pos", None)
        target_str = str(raw_target).strip() if raw_target is not None else ""

        as_disabled = bool(getattr(args, "disabled", False))

        if kind == "extension" and as_disabled:
            emit_cli_error(
                "Error: Extension category rules cannot be added in disabled state.",
                json_mode=is_json,
                exit_code=2,
            )

        if kind in ("keyword", "learned", "extension") and not target_str:
            emit_cli_error(
                f"Error: Missing destination target folder for 'rules add' (--kind={kind}).",
                json_mode=is_json,
                exit_code=2,
            )

        created_entry: dict[str, Any]
        try:
            if kind == "keyword":
                kw_key = pattern.lower()
                active_kw = dict(getattr(target_view, "KEYWORD_RULES", {}) or {})
                disabled_kw = dict(
                    getattr(target_view, "DISABLED_KEYWORD_RULES", {}) or {}
                )
                ex_act = _find_dict_key_case_insensitive(active_kw, kw_key)
                ex_dis = _find_dict_key_case_insensitive(disabled_kw, kw_key)
                if ex_act is not None:
                    active_kw.pop(ex_act, None)
                if ex_dis is not None:
                    disabled_kw.pop(ex_dis, None)
                if as_disabled:
                    disabled_kw[kw_key] = target_str
                else:
                    active_kw[kw_key] = target_str
                target_view.KEYWORD_RULES = active_kw
                target_view.DISABLED_KEYWORD_RULES = disabled_kw
                created_entry = {
                    "kind": "keyword",
                    "pattern": kw_key,
                    "target": target_str,
                    "enabled": not as_disabled,
                    "status": "disabled" if as_disabled else "active",
                    "scope": scope_label,
                }
            elif kind == "learned":
                active_learned = dict(getattr(target_view, "LEARNED_RULES", {}) or {})
                disabled_learned = dict(
                    getattr(target_view, "DISABLED_LEARNED_RULES", {}) or {}
                )
                for k_old in _find_learned_keys(active_learned, pattern):
                    active_learned.pop(k_old, None)
                for k_old in _find_learned_keys(disabled_learned, pattern):
                    disabled_learned.pop(k_old, None)
                if as_disabled:
                    disabled_learned[pattern] = target_str
                else:
                    active_learned[pattern] = target_str
                target_view.LEARNED_RULES = active_learned
                target_view.DISABLED_LEARNED_RULES = disabled_learned
                created_entry = {
                    "kind": "learned",
                    "pattern": pattern,
                    "target": target_str,
                    "enabled": not as_disabled,
                    "status": "disabled" if as_disabled else "active",
                    "scope": scope_label,
                }
            elif kind == "extension":
                ext_tokens: list[str] = []
                for tok in pattern.split(","):
                    t_clean = tok.strip().lower()
                    if not t_clean:
                        continue
                    if not t_clean.startswith("."):
                        t_clean = f".{t_clean}"
                    if t_clean not in ext_tokens:
                        ext_tokens.append(t_clean)
                if not ext_tokens:
                    emit_cli_error(
                        "Error: At least one file extension is required for --kind=extension.",
                        json_mode=is_json,
                        exit_code=2,
                    )
                ext_table_name = (
                    "DISABLED_EXTENSION_CATEGORIES"
                    if as_disabled
                    else "EXTENSION_CATEGORIES"
                )
                ext_cats = copy.deepcopy(
                    dict(getattr(target_view, ext_table_name, {}) or {})
                )
                existing_list = ext_cats.get(target_str)
                if isinstance(existing_list, list):
                    merged_exts = list(existing_list)
                    for ext in ext_tokens:
                        if ext not in merged_exts:
                            merged_exts.append(ext)
                    ext_cats[target_str] = merged_exts
                else:
                    ext_cats[target_str] = ext_tokens
                setattr(target_view, ext_table_name, ext_cats)
                created_entry = {
                    "kind": "extension",
                    "pattern": ", ".join(ext_cats[target_str]),
                    "extensions": list(ext_cats[target_str]),
                    "target": target_str,
                    "enabled": not as_disabled,
                    "status": "disabled" if as_disabled else "active",
                    "scope": scope_label,
                }
            else:
                raw_pol_type = str(
                    getattr(args, "policy_type", "keyword") or "keyword"
                ).strip()
                raw_pol_type_lower = raw_pol_type.lower()
                pol_type = _POLICY_TYPE_ALIASES.get(
                    raw_pol_type_lower, raw_pol_type_lower
                )
                pol_action = getattr(args, "policy_action", None)
                allows_empty = (
                    str(pol_action or "").lower() == "trash"
                    or pol_type.lower() == "duplicate"
                )
                if not target_str and not allows_empty:
                    emit_cli_error(
                        "Error: Missing destination target folder for policy rule.",
                        json_mode=is_json,
                        exit_code=2,
                    )

                is_regex_policy = raw_pol_type_lower == "regex"
                policy_expression = pattern
                validated_conditions: list[dict[str, Any]] | None = None
                compound_match_mode: str | None = None
                if is_compound_policy:
                    from app.core.policy_engine import (
                        summarize_policy_conditions,
                        validate_policy_conditions,
                    )

                    compound_match_mode = str(raw_match_mode or "all").strip().lower()
                    try:
                        parsed_conds = [
                            _parse_cli_condition(c) for c in (raw_conditions or [])
                        ]
                        validated_conditions = validate_policy_conditions(parsed_conds)
                    except ValueError as exc:
                        emit_cli_error(
                            str(exc),
                            json_mode=is_json,
                            exit_code=2,
                        )
                    if not policy_expression:
                        policy_expression = summarize_policy_conditions(
                            validated_conditions,
                            match_mode=compound_match_mode,
                        )
                elif is_regex_policy:
                    from app.core.policy_engine import validate_safe_regex

                    try:
                        validate_safe_regex(policy_expression)
                    except ValueError as exc:
                        emit_cli_error(
                            str(exc),
                            json_mode=is_json,
                            exit_code=2,
                        )
                elif raw_pol_type_lower == "extension":
                    try:
                        policy_expression = _normalize_policy_extension(
                            policy_expression
                        )
                    except ValueError as exc:
                        emit_cli_error(
                            str(exc),
                            json_mode=is_json,
                            exit_code=2,
                        )

                pol_dict: dict[str, Any] = {
                    "type": pol_type,
                    "expression": policy_expression,
                    "target_path": target_str,
                    "priority": int(getattr(args, "priority", 75)),
                    "halting": bool(getattr(args, "halting", False)),
                    "enabled": not as_disabled,
                }
                if validated_conditions is not None and compound_match_mode is not None:
                    pol_dict["match_mode"] = compound_match_mode
                    pol_dict["conditions"] = validated_conditions
                elif is_regex_policy:
                    pol_dict["regex"] = True
                if pol_action:
                    pol_dict["action"] = str(pol_action)
                ren_pat = getattr(args, "rename_pattern", None)
                if ren_pat:
                    pol_dict["rename_pattern"] = str(ren_pat).strip()

                policies = [
                    dict(p) for p in (getattr(target_view, "POLICIES", []) or [])
                ]
                replaced = False
                for idx, ex_p in enumerate(policies):
                    if validated_conditions is not None:
                        if (
                            ex_p.get("conditions") == validated_conditions
                            and str(ex_p.get("match_mode", "all")).strip().lower()
                            == compound_match_mode
                            and str(ex_p.get("type", "")).strip().lower()
                            == pol_type.lower()
                        ):
                            policies[idx] = pol_dict
                            replaced = True
                            break
                    elif (
                        not ex_p.get("conditions")
                        and str(ex_p.get("type", "")).strip().lower()
                        == pol_type.lower()
                        and str(ex_p.get("expression", "")).strip().lower()
                        == policy_expression.lower()
                    ):
                        policies[idx] = pol_dict
                        replaced = True
                        break
                if not replaced:
                    policies.append(pol_dict)
                target_view.POLICIES = policies
                created_entry = {
                    "kind": "policy",
                    "policy_type": pol_type,
                    "pattern": policy_expression,
                    "target": target_str,
                    "action": str(pol_action or "move"),
                    "priority": pol_dict["priority"],
                    "enabled": not as_disabled,
                    "status": "disabled" if as_disabled else "active",
                    "scope": scope_label,
                }
                if validated_conditions is not None and compound_match_mode is not None:
                    created_entry["match_mode"] = compound_match_mode
                    created_entry["conditions"] = validated_conditions
                elif is_regex_policy:
                    created_entry["regex"] = True

            root_settings.flush()
        except ValueError as exc:
            emit_cli_error(
                _format_validation_error(exc),
                json_mode=is_json,
                exit_code=1,
            )

        payload = {
            "status": "added",
            "scope": scope_label,
            "rule": created_entry,
        }
        if is_json:
            sys.stdout.write(json.dumps(payload, indent=2) + "\n")
            sys.stdout.flush()
        elif not quiet:
            print(
                f"Added [{created_entry['status']}] {created_entry['kind']} rule "
                f"'{created_entry['pattern']}' -> '{created_entry['target']}' (scope: {scope_label})."
            )
        sys.exit(0)

    if rules_cmd == "remove":
        pattern = _extract_pattern_arg(args, subcmd="remove", json_mode=is_json)
        kind_filter = str(getattr(args, "kind", "all") or "all").lower()
        dry_run = bool(getattr(args, "dry_run", False))
        assume_yes = bool(getattr(args, "yes", False))
        removed_items: list[dict[str, Any]] = []
        pending_updates: dict[str, Any] = {}

        if kind_filter in ("all", "keyword"):
            active_kw = dict(getattr(target_view, "KEYWORD_RULES", {}) or {})
            disabled_kw = dict(getattr(target_view, "DISABLED_KEYWORD_RULES", {}) or {})
            k_act = _find_dict_key_case_insensitive(active_kw, pattern)
            if k_act is not None:
                tgt = active_kw.pop(k_act)
                pending_updates["KEYWORD_RULES"] = active_kw
                removed_items.append(
                    {
                        "kind": "keyword",
                        "pattern": k_act,
                        "target": tgt,
                        "status": "active",
                    }
                )
            k_dis = _find_dict_key_case_insensitive(disabled_kw, pattern)
            if k_dis is not None:
                tgt = disabled_kw.pop(k_dis)
                pending_updates["DISABLED_KEYWORD_RULES"] = disabled_kw
                removed_items.append(
                    {
                        "kind": "keyword",
                        "pattern": k_dis,
                        "target": tgt,
                        "status": "disabled",
                    }
                )

        if kind_filter in ("all", "learned"):
            active_learned = dict(getattr(target_view, "LEARNED_RULES", {}) or {})
            disabled_learned = dict(
                getattr(target_view, "DISABLED_LEARNED_RULES", {}) or {}
            )
            matched_act = _find_learned_keys(active_learned, pattern)
            if matched_act:
                for k_l in matched_act:
                    tgt = active_learned.pop(k_l)
                    removed_items.append(
                        {
                            "kind": "learned",
                            "pattern": k_l,
                            "target": tgt,
                            "status": "active",
                        }
                    )
                pending_updates["LEARNED_RULES"] = active_learned
            matched_dis = _find_learned_keys(disabled_learned, pattern)
            if matched_dis:
                for k_l in matched_dis:
                    tgt = disabled_learned.pop(k_l)
                    removed_items.append(
                        {
                            "kind": "learned",
                            "pattern": k_l,
                            "target": tgt,
                            "status": "disabled",
                        }
                    )
                pending_updates["DISABLED_LEARNED_RULES"] = disabled_learned

        if kind_filter in ("all", "extension"):
            for ext_attr, ext_status in (
                ("EXTENSION_CATEGORIES", "active"),
                ("DISABLED_EXTENSION_CATEGORIES", "disabled"),
            ):
                ext_cats = copy.deepcopy(dict(getattr(target_view, ext_attr, {}) or {}))
                cat_match = None
                for cat_k in ext_cats:
                    if str(cat_k).lower() == pattern.lower():
                        cat_match = cat_k
                        break
                if cat_match is not None:
                    old_exts = ext_cats.pop(cat_match)
                    pending_updates[ext_attr] = ext_cats
                    removed_items.append(
                        {
                            "kind": "extension",
                            "pattern": str(old_exts),
                            "target": cat_match,
                            "status": ext_status,
                        }
                    )
                else:
                    norm_ext = (
                        pattern.lower()
                        if pattern.startswith(".")
                        else f".{pattern.lower()}"
                    )
                    ext_changed = False
                    for cat_k in list(ext_cats.keys()):
                        val = ext_cats[cat_k]
                        if isinstance(val, list) and norm_ext in [
                            str(x).lower() for x in val
                        ]:
                            filtered = [x for x in val if str(x).lower() != norm_ext]
                            if filtered:
                                ext_cats[cat_k] = filtered
                            else:
                                ext_cats.pop(cat_k, None)
                            ext_changed = True
                            removed_items.append(
                                {
                                    "kind": "extension",
                                    "pattern": norm_ext,
                                    "target": cat_k,
                                    "status": ext_status,
                                }
                            )
                    if ext_changed:
                        pending_updates[ext_attr] = ext_cats

        if kind_filter in ("all", "policy"):
            policies = [dict(p) for p in (getattr(target_view, "POLICIES", []) or [])]
            kept_policies: list[dict[str, Any]] = []
            for pol in policies:
                expr = str(pol.get("expression", "")).strip()
                if expr == pattern or expr.lower() == pattern.lower():
                    removed_items.append(
                        {
                            "kind": "policy",
                            "pattern": expr,
                            "target": str(pol.get("target_path", "")),
                            "status": "active"
                            if pol.get("enabled") is not False
                            else "disabled",
                        }
                    )
                else:
                    kept_policies.append(pol)
            if len(kept_policies) != len(policies):
                pending_updates["POLICIES"] = kept_policies

        if not removed_items:
            emit_cli_error(
                f"Error: No matching rule found for '{pattern}' in scope '{scope_label}'.",
                json_mode=is_json,
                exit_code=1,
            )

        preview_lines = [
            f"  [{item['kind']}:{item['status']}] {item['pattern']} -> {item['target']}"
            for item in removed_items
        ]

        if dry_run:
            payload = build_dry_run_payload(
                scope=scope_label,
                pattern=pattern,
                matched_count=len(removed_items),
                matched=removed_items,
                removed_count=len(removed_items),
                removed=removed_items,
            )
            if is_json:
                sys.stdout.write(json.dumps(payload, indent=2) + "\n")
                sys.stdout.flush()
            elif not quiet:
                print(
                    f"Dry-run: would remove {len(removed_items)} rule(s) matching '{pattern}' (scope: {scope_label}):"
                )
                for line in preview_lines:
                    print(line)
            sys.exit(0)

        require_confirmation(
            f"Remove {len(removed_items)} rule(s) matching '{pattern}' (scope: {scope_label})? [y/N]: ",
            args=args,
            settings=root_settings,
            confirmed=assume_yes,
            is_json=is_json,
            non_interactive_message=(
                f"Removing {len(removed_items)} rule(s) matching '{pattern}' "
                f"(scope: {scope_label}) requires confirmation in non-interactive mode."
            ),
            hint="Re-run with --yes (-y) to confirm, or --dry-run to preview.",
            cancel_message="Rule removal cancelled.",
            preview_lines=[
                f"Rules to remove ({len(removed_items)}, scope: {scope_label}):",
                *preview_lines,
            ],
            quiet=quiet,
            extra={
                "scope": scope_label,
                "pattern": pattern,
                "removed_count": len(removed_items),
            },
        )

        for attr_name, attr_val in pending_updates.items():
            setattr(target_view, attr_name, attr_val)
        root_settings.flush()
        payload = {
            "status": "removed",
            "scope": scope_label,
            "pattern": pattern,
            "removed_count": len(removed_items),
            "removed": removed_items,
        }
        if is_json:
            sys.stdout.write(json.dumps(payload, indent=2) + "\n")
            sys.stdout.flush()
        elif not quiet:
            print(
                f"Removed {len(removed_items)} rule(s) matching '{pattern}' (scope: {scope_label})."
            )
        sys.exit(0)

    if rules_cmd in ("enable", "disable"):
        enable_mode = rules_cmd == "enable"
        match_all = bool(getattr(args, "match_all", False))
        dry_run = bool(getattr(args, "dry_run", False)) if not enable_mode else False
        assume_yes = bool(getattr(args, "yes", False)) if not enable_mode else False
        raw_pat_pos = getattr(args, "pattern_pos", None)
        raw_pat_opt = getattr(args, "pattern_opt", None)
        has_explicit_pattern = bool(
            (raw_pat_pos is not None and str(raw_pat_pos).strip())
            or (raw_pat_opt is not None and str(raw_pat_opt).strip())
        )
        if match_all and has_explicit_pattern:
            emit_cli_error(
                f"Error: Cannot combine --all with a pattern argument for 'rules {rules_cmd}'.",
                json_mode=is_json,
                exit_code=2,
            )
        if match_all:
            pattern = "*"
        else:
            pattern = _extract_pattern_arg(args, subcmd=rules_cmd, json_mode=is_json)
        has_wildcard = any(ch in pattern for ch in ("*", "?", "["))
        kind_filter = str(getattr(args, "kind", "all") or "all").lower()
        updated_items: list[dict[str, Any]] = []
        pending_updates = {}

        def _pattern_matches(candidate: str) -> bool:
            if match_all:
                return True
            cand_low = str(candidate).lower()
            pat_low = pattern.lower()
            if cand_low == pat_low:
                return True
            if has_wildcard:
                return fnmatch.fnmatchcase(cand_low, pat_low)
            return False

        def _ext_entry_matches(cat_key: str, ext_val: Any) -> bool:
            if match_all:
                return True
            if _pattern_matches(cat_key):
                return True
            if isinstance(ext_val, str):
                return _pattern_matches(ext_val)
            if isinstance(ext_val, (list, tuple, set)):
                for e_item in ext_val:
                    e_str = str(e_item)
                    if _pattern_matches(e_str) or _pattern_matches(e_str.lstrip(".")):
                        return True
            return False

        def _format_ext_pattern(cat_key: str, ext_val: Any) -> tuple[str, str]:
            if isinstance(ext_val, (list, tuple, set)):
                return ", ".join(str(e) for e in ext_val), str(cat_key)
            return str(cat_key), str(ext_val)

        def _merge_ext_into(dst: dict[str, Any], key: str, val: Any) -> None:
            if key in dst and isinstance(dst[key], list) and isinstance(val, list):
                merged = list(dst[key])
                for item in val:
                    if item not in merged:
                        merged.append(item)
                dst[key] = merged
            else:
                dst[key] = copy.deepcopy(val)

        if kind_filter in ("all", "keyword"):
            active_kw = dict(getattr(target_view, "KEYWORD_RULES", {}) or {})
            disabled_kw = dict(getattr(target_view, "DISABLED_KEYWORD_RULES", {}) or {})
            if enable_mode:
                matched_dis = [
                    k for k in list(disabled_kw.keys()) if _pattern_matches(k)
                ]
                if matched_dis:
                    for k_dis in matched_dis:
                        tgt = disabled_kw.pop(k_dis)
                        active_kw[k_dis] = tgt
                        updated_items.append(
                            {
                                "kind": "keyword",
                                "pattern": k_dis,
                                "target": tgt,
                                "enabled": True,
                                "status": "active",
                            }
                        )
                    pending_updates["KEYWORD_RULES"] = active_kw
                    pending_updates["DISABLED_KEYWORD_RULES"] = disabled_kw
                elif not match_all:
                    matched_act = [k for k in active_kw if _pattern_matches(k)]
                    for k_act in matched_act:
                        updated_items.append(
                            {
                                "kind": "keyword",
                                "pattern": k_act,
                                "target": active_kw[k_act],
                                "enabled": True,
                                "status": "active",
                            }
                        )
            else:
                matched_act = [k for k in list(active_kw.keys()) if _pattern_matches(k)]
                if matched_act:
                    for k_act in matched_act:
                        tgt = active_kw.pop(k_act)
                        disabled_kw[k_act] = tgt
                        updated_items.append(
                            {
                                "kind": "keyword",
                                "pattern": k_act,
                                "target": tgt,
                                "enabled": False,
                                "status": "disabled",
                            }
                        )
                    pending_updates["KEYWORD_RULES"] = active_kw
                    pending_updates["DISABLED_KEYWORD_RULES"] = disabled_kw
                elif not match_all:
                    matched_dis = [k for k in disabled_kw if _pattern_matches(k)]
                    for k_dis in matched_dis:
                        updated_items.append(
                            {
                                "kind": "keyword",
                                "pattern": k_dis,
                                "target": disabled_kw[k_dis],
                                "enabled": False,
                                "status": "disabled",
                            }
                        )

        if kind_filter in ("all", "learned"):
            active_learned = dict(getattr(target_view, "LEARNED_RULES", {}) or {})
            disabled_learned = dict(
                getattr(target_view, "DISABLED_LEARNED_RULES", {}) or {}
            )

            def _match_learned_dict(mapping: dict[str, Any]) -> list[str]:
                if match_all or has_wildcard:
                    return [k for k in mapping if _pattern_matches(k)]
                return _find_learned_keys(mapping, pattern)

            if enable_mode:
                matched_dis = _match_learned_dict(disabled_learned)
                if matched_dis:
                    for k_l in matched_dis:
                        tgt = disabled_learned.pop(k_l)
                        active_learned[k_l] = tgt
                        updated_items.append(
                            {
                                "kind": "learned",
                                "pattern": k_l,
                                "target": tgt,
                                "enabled": True,
                                "status": "active",
                            }
                        )
                    pending_updates["LEARNED_RULES"] = active_learned
                    pending_updates["DISABLED_LEARNED_RULES"] = disabled_learned
                elif not match_all:
                    matched_act = _match_learned_dict(active_learned)
                    for k_l in matched_act:
                        updated_items.append(
                            {
                                "kind": "learned",
                                "pattern": k_l,
                                "target": active_learned[k_l],
                                "enabled": True,
                                "status": "active",
                            }
                        )
            else:
                matched_act = _match_learned_dict(active_learned)
                if matched_act:
                    for k_l in matched_act:
                        tgt = active_learned.pop(k_l)
                        disabled_learned[k_l] = tgt
                        updated_items.append(
                            {
                                "kind": "learned",
                                "pattern": k_l,
                                "target": tgt,
                                "enabled": False,
                                "status": "disabled",
                            }
                        )
                    pending_updates["LEARNED_RULES"] = active_learned
                    pending_updates["DISABLED_LEARNED_RULES"] = disabled_learned
                elif not match_all:
                    matched_dis = _match_learned_dict(disabled_learned)
                    for k_l in matched_dis:
                        updated_items.append(
                            {
                                "kind": "learned",
                                "pattern": k_l,
                                "target": disabled_learned[k_l],
                                "enabled": False,
                                "status": "disabled",
                            }
                        )

        if kind_filter in ("all", "extension"):
            active_ext = copy.deepcopy(
                dict(getattr(target_view, "EXTENSION_CATEGORIES", {}) or {})
            )
            disabled_ext = copy.deepcopy(
                dict(getattr(target_view, "DISABLED_EXTENSION_CATEGORIES", {}) or {})
            )
            if enable_mode:
                matched_dis_ext = [
                    k for k, v in list(disabled_ext.items()) if _ext_entry_matches(k, v)
                ]
                if matched_dis_ext:
                    for k_e in matched_dis_ext:
                        val = disabled_ext.pop(k_e)
                        _merge_ext_into(active_ext, k_e, val)
                        pat_str, tgt_str = _format_ext_pattern(k_e, val)
                        updated_items.append(
                            {
                                "kind": "extension",
                                "pattern": pat_str,
                                "target": tgt_str,
                                "enabled": True,
                                "status": "active",
                            }
                        )
                    pending_updates["EXTENSION_CATEGORIES"] = active_ext
                    pending_updates["DISABLED_EXTENSION_CATEGORIES"] = disabled_ext
                elif not match_all:
                    for k_e, val in active_ext.items():
                        if _ext_entry_matches(k_e, val):
                            pat_str, tgt_str = _format_ext_pattern(k_e, val)
                            updated_items.append(
                                {
                                    "kind": "extension",
                                    "pattern": pat_str,
                                    "target": tgt_str,
                                    "enabled": True,
                                    "status": "active",
                                }
                            )
            else:
                matched_act_ext = [
                    k for k, v in list(active_ext.items()) if _ext_entry_matches(k, v)
                ]
                if matched_act_ext:
                    for k_e in matched_act_ext:
                        val = active_ext.pop(k_e)
                        _merge_ext_into(disabled_ext, k_e, val)
                        pat_str, tgt_str = _format_ext_pattern(k_e, val)
                        updated_items.append(
                            {
                                "kind": "extension",
                                "pattern": pat_str,
                                "target": tgt_str,
                                "enabled": False,
                                "status": "disabled",
                            }
                        )
                    pending_updates["EXTENSION_CATEGORIES"] = active_ext
                    pending_updates["DISABLED_EXTENSION_CATEGORIES"] = disabled_ext
                elif not match_all:
                    for k_e, val in disabled_ext.items():
                        if _ext_entry_matches(k_e, val):
                            pat_str, tgt_str = _format_ext_pattern(k_e, val)
                            updated_items.append(
                                {
                                    "kind": "extension",
                                    "pattern": pat_str,
                                    "target": tgt_str,
                                    "enabled": False,
                                    "status": "disabled",
                                }
                            )

        if kind_filter in ("all", "policy"):
            policies = [dict(p) for p in (getattr(target_view, "POLICIES", []) or [])]
            pol_changed = False
            for pol in policies:
                expr = str(pol.get("expression", "")).strip()
                if not _pattern_matches(expr):
                    continue
                curr_enabled = pol.get("enabled", True) is not False
                if match_all and curr_enabled == enable_mode:
                    continue
                if curr_enabled != enable_mode:
                    pol["enabled"] = enable_mode
                    pol_changed = True
                updated_items.append(
                    {
                        "kind": "policy",
                        "pattern": expr,
                        "target": str(pol.get("target_path", "")),
                        "enabled": enable_mode,
                        "status": "active" if enable_mode else "disabled",
                    }
                )
            if pol_changed:
                pending_updates["POLICIES"] = policies

        if not updated_items and not match_all:
            emit_cli_error(
                f"Error: No matching rule found for '{pattern}' in scope '{scope_label}'.",
                json_mode=is_json,
                exit_code=1,
            )

        status_verb = "enabled" if enable_mode else "disabled"
        if dry_run:
            payload = build_dry_run_payload(
                scope=scope_label,
                pattern=pattern,
                all=match_all,
                matched_count=len(updated_items),
                matched=updated_items,
                updated_count=len(updated_items),
                updated=updated_items,
            )
            if is_json:
                sys.stdout.write(json.dumps(payload, indent=2) + "\n")
                sys.stdout.flush()
            elif not quiet:
                if match_all:
                    print(
                        f"Dry-run: would disable {len(updated_items)} rule(s) (scope: {scope_label})."
                    )
                else:
                    print(
                        f"Dry-run: would disable {len(updated_items)} rule(s) matching '{pattern}' (scope: {scope_label})."
                    )
                for item in updated_items:
                    print(f"  [{item['kind']}] {item['pattern']} -> {item['target']}")
            sys.exit(0)

        if not enable_mode and (match_all or has_wildcard or len(updated_items) > 1):
            preview_lines = [
                f"  [{item['kind']}] {item['pattern']} -> {item['target']}"
                for item in updated_items
            ]
            scope_trigger = "with --all" if match_all else f"matching '{pattern}'"
            require_confirmation(
                f"Disable {len(updated_items)} active rule(s) (scope: {scope_label})? [y/N]: ",
                args=args,
                settings=root_settings,
                confirmed=assume_yes,
                is_json=is_json,
                non_interactive_message=(
                    f"Disabling {len(updated_items)} active rule(s) (scope: {scope_label}) "
                    f"{scope_trigger} requires confirmation in non-interactive mode."
                ),
                hint="Re-run with --yes (-y) to confirm, or --dry-run to preview.",
                cancel_message="Bulk rule disable cancelled.",
                preview_lines=[
                    f"Active rules to disable ({len(updated_items)}, scope: {scope_label}):",
                    *preview_lines,
                ],
                quiet=quiet,
                extra={
                    "scope": scope_label,
                    "pattern": pattern,
                    "all": match_all,
                    "updated_count": len(updated_items),
                },
            )

        for attr_name, attr_val in pending_updates.items():
            setattr(target_view, attr_name, attr_val)
        root_settings.flush()
        payload = {
            "status": status_verb,
            "scope": scope_label,
            "pattern": pattern,
            "all": match_all,
            "updated_count": len(updated_items),
            "updated": updated_items,
        }
        if is_json:
            sys.stdout.write(json.dumps(payload, indent=2) + "\n")
            sys.stdout.flush()
        elif not quiet:
            if match_all:
                print(
                    f"{status_verb.capitalize()} {len(updated_items)} rule(s) (scope: {scope_label})."
                )
            else:
                print(
                    f"{status_verb.capitalize()} {len(updated_items)} rule(s) matching '{pattern}' (scope: {scope_label})."
                )
        sys.exit(0)

    return False
