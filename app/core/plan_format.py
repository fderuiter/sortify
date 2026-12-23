"""Human-readable rendering and duplicate/trash workflow helpers for sorting plans."""

from __future__ import annotations

import copy
import os
from collections.abc import Mapping
from pathlib import Path
from typing import Any


def normalize_conflict_policy(value: object) -> str:
    """Normalize a configured or CLI ``CONFLICT_POLICY`` value to lowercase."""
    raw = str(value or "skip").strip().lower()
    return raw if raw in ("skip", "rename", "overwrite") else "skip"


def format_rule_tag(info: Any) -> str:
    """Format a ``[RULE: <routed_by> "<match>"]`` attribution badge when routing metadata exists."""
    if info is None:
        return ""
    if isinstance(info, Mapping):
        routed_raw = info.get("routed_by")
        raw_match = info.get("match")
        if raw_match is None:
            raw_match = info.get("keyword")
    else:
        from app.core.domain_contracts import _get_val

        routed_raw = _get_val(info, "routed_by")
        raw_match = _get_val(info, "match")
        if raw_match is None:
            raw_match = _get_val(info, "keyword")

    routed_by = str(routed_raw or "").strip()
    if not routed_by:
        return ""
    match_str = str(raw_match).strip() if raw_match is not None else ""
    if match_str and match_str.lower() != "none":
        return f'[RULE: {routed_by} "{match_str}"]'
    return f"[RULE: {routed_by}]"


def preview_safe_rename_filename(
    dest_dir: str,
    filename: str,
    *,
    moving_sources: set[str] | None = None,
    reserved_paths: set[str] | None = None,
    source_path: str | None = None,
) -> str:
    """Preview the ``stem_1.ext`` safe filename produced by ``get_safe_path`` under ``rename`` policy."""
    moving = moving_sources or set()
    reserved = reserved_paths if reserved_paths is not None else set()
    base, extension = os.path.splitext(filename)
    counter = 1
    candidate = os.path.join(dest_dir, filename)
    norm_src = os.path.normcase(os.path.abspath(source_path)) if source_path else None

    def _is_occupied(cand_path: str) -> bool:
        norm_cand = os.path.normcase(os.path.abspath(cand_path))
        if norm_cand in reserved:
            return True
        if not os.path.lexists(cand_path):
            return False
        if norm_cand in moving:
            return False
        if norm_src and norm_cand == norm_src:
            return False
        if source_path and os.path.lexists(source_path):
            try:
                if os.path.samefile(cand_path, source_path):
                    return False
            except OSError:
                pass
        return True

    while _is_occupied(candidate):
        candidate = os.path.join(dest_dir, f"{base}_{counter}{extension}")
        counter += 1

    reserved.add(os.path.normcase(os.path.abspath(candidate)))
    return os.path.basename(candidate)


def compute_simulation_safety_status(
    verification: Mapping[str, Any] | None,
    *,
    conflict_policy: str = "skip",
    sensitivity_holds_count: int = 0,
) -> str:
    """Compute unified simulation safety status honoring ``conflict_policy``."""
    from app.core.verifier import _RECOVERABLE_COLLISION_TYPES, VerificationEngine

    if not isinstance(verification, Mapping):
        return "SAFETY_HOLD"

    pol = normalize_conflict_policy(conflict_policy)
    raw_ver = dict(verification)
    if VerificationEngine.is_critical_error(raw_ver):
        return "SAFETY_HOLD"
    if raw_ver.get("broken_links"):
        return "SAFETY_HOLD"

    collisions = list(raw_ver.get("collisions") or [])
    recoverable = list(raw_ver.get("recoverable_collisions") or [])
    non_recoverable = [
        c for c in collisions if c.get("type") not in _RECOVERABLE_COLLISION_TYPES
    ]
    if non_recoverable:
        return "SAFETY_HOLD"

    has_recoverable = bool(recoverable) or any(
        c.get("type") in _RECOVERABLE_COLLISION_TYPES for c in collisions
    )
    if has_recoverable:
        if pol in ("rename", "overwrite"):
            return "WARNINGS_DETECTED"
        return "SAFETY_HOLD"

    if "has_critical_errors" not in raw_ver and not raw_ver.get("success", True):
        return "SAFETY_HOLD"

    if (
        raw_ver.get("warnings")
        or raw_ver.get("unconfirmed_renames")
        or sensitivity_holds_count > 0
    ):
        return "WARNINGS_DETECTED"
    return "PASSED_SAFETY_CHECK"


def normalize_duplicate_mode(value: object) -> str:
    """Normalize a configured or CLI ``DUPLICATE_ACTION`` value to lowercase."""
    raw = str(value or "off").strip().lower()
    return raw if raw in ("off", "skip", "stage", "trash", "review") else "off"


def validate_duplicate_mode_for_headless(
    dup_mode: object,
    *,
    is_tui: bool = False,
    non_interactive: bool = False,
) -> str | None:
    """Return a CLI validation error string when ``review`` mode lacks interactive TUI."""
    if normalize_duplicate_mode(dup_mode) != "review":
        return None
    if is_tui:
        if non_interactive:
            return "Validation error: Duplicate mode 'review' cannot be combined with --non-interactive."
        return None
    return (
        "Validation error: Duplicate mode 'review' requires an interactive TUI session "
        "(--tui or --interactive). Choose one of: off, skip, stage, trash for headless execution."
    )


def format_trash_handoff_warning(
    trash_handoff: Mapping[str, Any] | None,
) -> str | None:
    """Build a concise user-facing warning when OS Trash handoff kept staged fallback copies."""
    if not isinstance(trash_handoff, Mapping):
        return None
    trash_errors = dict(trash_handoff.get("errors") or {})
    if not trash_errors:
        return None
    first_err = next(iter(trash_errors.values()))
    return (
        f"Warning: OS Trash handoff failed for {len(trash_errors)} duplicate "
        f"item(s) ({first_err}); kept in reversible staging."
    )


def format_trashed_unrestorable_warning(
    trashed_count: int, *, session_id: str | None = None
) -> str | None:
    """Build a user-facing warning when a session includes copies already handed to OS Trash."""
    if trashed_count <= 0:
        return None
    noun = "copy" if trashed_count == 1 else "copies"
    verb_be = "was" if trashed_count == 1 else "were"
    verb_rem = "remains" if trashed_count == 1 else "remain"
    if session_id:
        return (
            f"Warning: {trashed_count} duplicate {noun} in session '{session_id}' "
            f"{verb_be} exported to OS Trash and {verb_rem} in OS Trash "
            "(cannot be restored automatically)."
        )
    return (
        f"Warning: {trashed_count} duplicate {noun} {verb_rem} in OS Trash "
        "(cannot be restored automatically)."
    )


def format_session_rollback_outcome(
    session_id: str,
    restored_count: int,
    trashed_remaining: int = 0,
    missing_count: int = 0,
) -> tuple[str, str]:
    """Return ``(announcement_message, notification_type)`` for TUI session rollback."""
    short_sid = f"{session_id[:8]}..."
    if missing_count > 0:
        noun = "target" if missing_count == 1 else "targets"
        msg = (
            f"Session {short_sid} partially undone ({restored_count} file(s) restored; "
            f"{missing_count} missing {noun} kept in Partially Rolled Back)."
        )
        if trashed_remaining > 0:
            warn = format_trashed_unrestorable_warning(trashed_remaining)
            if warn:
                msg = f"{msg} {warn}"
        return (msg, "warning")
    if restored_count == 0 and trashed_remaining > 0:
        noun = "copy" if trashed_remaining == 1 else "copies"
        verb_rem = "remains" if trashed_remaining == 1 else "remain"
        return (
            f"No reversible moves in session {short_sid}; "
            f"{trashed_remaining} duplicate {noun} {verb_rem} in OS Trash "
            "(cannot be restored automatically).",
            "warning",
        )
    if trashed_remaining > 0:
        warn = format_trashed_unrestorable_warning(trashed_remaining)
        return (
            f"Session {short_sid} undone ({restored_count} file(s) restored). {warn}",
            "warning",
        )
    return (
        f"Session {short_sid} successfully undone ({restored_count} file(s) restored).",
        "info",
    )


def _unwrap_plan_mapping(plan: Any) -> dict[str, Any]:
    """Extract the underlying dictionary from a ``SortingPlan`` or mapping."""
    if hasattr(plan, "plan") and isinstance(plan.plan, dict):
        return plan.plan
    if isinstance(plan, dict):
        return plan
    return {}


def _node_as_mapping(node: Any) -> Mapping[str, Any]:
    """Normalize a file node (dict or Pydantic model) into a read-only mapping."""
    if isinstance(node, Mapping):
        return node
    if hasattr(node, "model_dump"):
        dumped = node.model_dump(by_alias=True)
        if isinstance(dumped, Mapping):
            return dumped
    return {}


def count_plan_actions(
    plan: dict[str, Any] | Any | None,
    *,
    base_dir: str = "",
    ambiguous_routing_policy: str | None = None,
) -> dict[str, int]:
    """Count planned regular moves, staged duplicates, trashed items, skipped duplicates, and held review items."""
    from app.core.pipeline import project_plan_for_ambiguous_policy

    raw_plan = _unwrap_plan_mapping(plan)
    executable_plan, held_candidates = project_plan_for_ambiguous_policy(
        base_dir,
        raw_plan,
        ambiguous_routing_policy=ambiguous_routing_policy,
    )
    totals = {
        "moved": 0,
        "staged": 0,
        "trashed": 0,
        "skipped": 0,
        "held": len(held_candidates),
    }

    def _walk(tree: Any) -> None:
        if not isinstance(tree, dict):
            return
        for name, node in tree.items():
            if str(name).startswith("__"):
                continue
            info = _node_as_mapping(node)
            is_file = node is None or (
                bool(info)
                and (
                    info.get("__type__") == "file"
                    or info.get("node_type") == "file"
                    or (
                        info.get("node_type") != "directory"
                        and (
                            "relative_source" in info
                            or "target_filename" in info
                            or "source_path" in info
                        )
                    )
                )
            )
            if is_file:
                dup_act = str(info.get("duplicate_action") or "").strip().lower()
                pol_act = str(info.get("policy_action") or "").strip().lower()
                is_excl = bool(
                    info.get("is_excluded")
                    or info.get("excluded")
                    or info.get("is_checked") is False
                )
                if is_excl:
                    if dup_act == "skip" or info.get("is_duplicate"):
                        totals["skipped"] += 1
                    continue
                if pol_act == "trash" or dup_act == "trash":
                    totals["trashed"] += 1
                elif dup_act == "stage":
                    totals["staged"] += 1
                else:
                    totals["moved"] += 1
            elif isinstance(node, dict):
                _walk(node)

    _walk(executable_plan)
    return totals


def format_plan_tree(
    plan: dict[str, Any] | Any,
    *,
    collision_annotations: Mapping[tuple[str, ...], Mapping[str, Any]] | None = None,
) -> tuple[list[str], int, int]:
    """Render a sorting plan as indented folder/file lines for humans.

    Returns the lines plus the number of non-disposal moved files and folders in
    the plan (staged/trashed items and skipped collisions are rendered with
    explicit tags and not inflated into moved folder/file counts).
    """
    lines: list[str] = []
    counts = {"files": 0, "folders": 0}
    raw_plan = _unwrap_plan_mapping(plan)

    def _is_file(node: Any) -> bool:
        if node is None:
            return True
        info = _node_as_mapping(node)
        return bool(info) and (
            info.get("__type__") == "file" or info.get("node_type") == "file"
        )

    def _walk(tree: dict[str, Any], depth: int, prefix: tuple[str, ...]) -> None:
        indent = "  " * depth
        for name in sorted(k for k in tree if not str(k).startswith("__")):
            node = tree[name]
            node_path = (*prefix, str(name))
            if _is_file(node):
                info = _node_as_mapping(node)
                is_excl = bool(
                    info.get("is_excluded")
                    or info.get("excluded")
                    or info.get("is_checked") is False
                )
                dup_action = str(info.get("duplicate_action") or "").strip().lower()
                policy_action = str(info.get("policy_action") or "").strip()
                is_dup = bool(info.get("is_duplicate"))
                target = str(info.get("target_filename") or name)
                source = info.get("relative_source") or info.get("source_path")
                rule_tag = format_rule_tag(info)
                rule_suffix = f"  {rule_tag}" if rule_tag else ""

                if is_excl:
                    if dup_action == "skip" or is_dup:
                        lines.append(
                            f"{indent}{source or target}  [DUPLICATE: skip]{rule_suffix}"
                        )
                    continue

                if policy_action.lower() == "trash" and not is_dup:
                    lines.append(
                        f"{indent}{source or target}  [POLICY: trash]{rule_suffix}"
                    )
                    continue
                if dup_action == "trash" or policy_action.lower() == "trash":
                    lines.append(
                        f"{indent}{source or target}  [DUPLICATE: trash]{rule_suffix}"
                    )
                    continue
                if dup_action == "stage":
                    lines.append(
                        f"{indent}{source or target}  [DUPLICATE: stage]{rule_suffix}"
                    )
                    continue

                col_ann = (
                    collision_annotations.get(node_path)
                    if collision_annotations is not None
                    else None
                )
                col_res = (
                    str(col_ann.get("resolution") or "").strip().lower()
                    if isinstance(col_ann, Mapping)
                    else ""
                )
                col_suffix = ""
                if col_res == "skip":
                    col_suffix = "  [COLLISION: skip]"
                elif col_res == "blocked":
                    col_suffix = "  [COLLISION: blocked]"
                elif col_res == "rename":
                    resolved_fn = str(
                        (col_ann or {}).get("resolved_filename") or target
                    )
                    if resolved_fn != target:
                        col_suffix = f"  [COLLISION: rename -> {resolved_fn}]"
                    else:
                        col_suffix = "  [COLLISION: rename]"
                elif col_res == "overwrite":
                    col_suffix = "  [COLLISION: overwrite]"

                if col_res not in ("skip", "blocked"):
                    counts["files"] += 1

                renamed = bool(source and Path(str(source)).name != target)
                action_suffix = f"  [ACTION: {policy_action}]" if policy_action else ""
                raw_ext_status = str(
                    info.get("extraction_status") or info.get("status") or ""
                ).strip()
                ext_upper = raw_ext_status.upper()
                extraction_suffix = ""
                if raw_ext_status and ext_upper not in (
                    "SUCCESS",
                    "OK",
                    "NONE",
                    "BYPASSED",
                    "UNSUPPORTED",
                ):
                    extraction_suffix = f"  [EXTRACTION: {raw_ext_status}]"
                base_line = (
                    f"{indent}{target}  (was {source})"
                    if renamed
                    else f"{indent}{target}"
                )
                lines.append(
                    f"{base_line}{col_suffix}{action_suffix}{extraction_suffix}{rule_suffix}"
                )
            elif isinstance(node, dict):
                sub_before = len(lines)
                files_before = counts["files"]
                folders_before = counts["folders"]
                header_idx = len(lines)
                lines.append(f"{indent}{name}/")
                _walk(node, depth + 1, node_path)
                if len(lines) == sub_before + 1:
                    lines.pop(header_idx)
                elif (
                    counts["files"] > files_before or counts["folders"] > folders_before
                ):
                    counts["folders"] += 1

    if raw_plan:
        _walk(raw_plan, 0, ())
    return lines, counts["files"], counts["folders"]


def simulate_plan_preview(
    base_dir: str,
    plan: Any,
    *,
    conflict_policy: str = "skip",
    ambiguous_routing_policy: str = "hold_in_place",
) -> dict[str, Any]:
    """Run policy-aware VFS verification and render human-readable preview metadata."""
    from app.core.domain_contracts import _get_val, _make_json_serializable
    from app.core.pipeline import project_plan_for_ambiguous_policy
    from app.core.verifier import _RECOVERABLE_COLLISION_TYPES, VerificationEngine

    pol = normalize_conflict_policy(conflict_policy)
    ambig_pol = str(ambiguous_routing_policy or "hold_in_place").strip().lower()
    raw_plan = _unwrap_plan_mapping(plan)
    plan_copy = copy.deepcopy(_make_json_serializable(raw_plan))
    if not isinstance(plan_copy, dict):
        plan_copy = {}

    executable_plan, held_candidates = project_plan_for_ambiguous_policy(
        base_dir,
        plan_copy,
        ambiguous_routing_policy=ambig_pol,
    )

    verification = VerificationEngine.verify_plan_integrity(
        base_dir, executable_plan, conflict_policy=pol
    )
    move_entries = VerificationEngine.get_move_entries(base_dir, executable_plan)
    collision_groups = VerificationEngine.get_collision_groups(
        base_dir, executable_plan, include_resolved=True
    )

    dict_paths: dict[int, tuple[str, ...]] = {}

    def _index_dicts(curr: dict[str, Any], prefix: tuple[str, ...]) -> None:
        dict_paths[id(curr)] = prefix
        for k, v in curr.items():
            if str(k).startswith("__"):
                continue
            info = _node_as_mapping(v)
            is_leaf = v is None or (
                bool(info)
                and (info.get("__type__") == "file" or info.get("node_type") == "file")
            )
            if not is_leaf and isinstance(v, dict):
                _index_dicts(v, (*prefix, str(k)))

    _index_dicts(executable_plan, ())

    moving_sources: set[str] = set()
    active_entries: list[dict[str, Any]] = []
    for ent in move_entries:
        parent_prefix = dict_paths.get(id(ent.get("parent_dict")), ())
        ent["tree_path"] = (*parent_prefix, str(ent["node_key"]))
        norm_src = os.path.normcase(os.path.abspath(str(ent["source_path"])))
        moving_sources.add(norm_src)
        content = ent.get("content")
        if (
            _get_val(content, "duplicate_action") in ("stage", "trash", "skip")
            or _get_val(content, "policy_action") == "trash"
        ):
            continue
        active_entries.append(ent)

    covered_dest_norms = {
        os.path.normcase(os.path.abspath(str(cg.get("target_path") or "")))
        for cg in collision_groups
        if cg.get("target_path")
    }
    raw_all_cols = list(verification.get("collisions") or []) + list(
        verification.get("recoverable_collisions") or []
    )

    effective_groups = list(collision_groups)
    for col in raw_all_cols:
        c_type = col.get("type")
        c_path = col.get("path")
        if c_type not in _RECOVERABLE_COLLISION_TYPES or not c_path:
            continue
        norm_c_path = os.path.normcase(os.path.abspath(str(c_path)))
        if norm_c_path in covered_dest_norms:
            continue
        matching_ents = [
            ent
            for ent in active_entries
            if os.path.normcase(os.path.abspath(str(ent["planned_dest_path"])))
            == norm_c_path
        ]
        if not matching_ents:
            continue
        covered_dest_norms.add(norm_c_path)
        existing_on_disk = bool(
            c_type == "target_collision"
            or (
                os.path.lexists(str(c_path))
                and not os.path.isdir(str(c_path))
                and norm_c_path not in moving_sources
            )
        )
        effective_groups.append(
            {
                "group_kind": "collision",
                "target_path": os.path.abspath(str(c_path)),
                "target_filename": os.path.basename(str(c_path)),
                "target_dir": os.path.dirname(os.path.abspath(str(c_path))),
                "existing_file_on_disk": existing_on_disk,
                "items": [
                    {
                        "node_key": ent["node_key"],
                        "source_path": ent["source_path"],
                        "target_filename": os.path.basename(str(c_path)),
                        "target_path": os.path.abspath(str(c_path)),
                    }
                    for ent in matching_ents
                ],
            }
        )

    collision_annotations: dict[tuple[str, ...], dict[str, Any]] = {}
    collision_skip_count = 0

    # Mark critical (non-recoverable) collisions as blocked
    critical_src_dest: set[tuple[str, str]] = set()
    for col in verification.get("collisions") or []:
        if col.get("type") in _RECOVERABLE_COLLISION_TYPES:
            continue
        c_src = col.get("source")
        c_dst = col.get("path")
        if c_src and c_dst:
            critical_src_dest.add(
                (
                    os.path.normcase(os.path.abspath(str(c_src))),
                    os.path.normcase(os.path.abspath(str(c_dst))),
                )
            )

    for ent in active_entries:
        pair = (
            os.path.normcase(os.path.abspath(str(ent["source_path"]))),
            os.path.normcase(os.path.abspath(str(ent["planned_dest_path"]))),
        )
        if pair in critical_src_dest:
            collision_annotations[ent["tree_path"]] = {
                "resolution": "blocked",
                "target_path": ent["planned_dest_path"],
            }
            collision_skip_count += 1

    # Seed reserved_paths with non-colliding planned destinations so rename previews avoid them
    reserved_paths: set[str] = set()
    for ent in active_entries:
        norm_dst = os.path.normcase(os.path.abspath(str(ent["planned_dest_path"])))
        if (
            norm_dst not in covered_dest_norms
            and ent["tree_path"] not in collision_annotations
        ):
            reserved_paths.add(norm_dst)

    resolutions_by_src: dict[str, dict[str, str]] = {}
    used_tree_paths: set[tuple[str, ...]] = set()

    for cg in effective_groups:
        existing_on_disk = bool(cg.get("existing_file_on_disk"))
        target_path = str(cg.get("target_path") or "")
        target_dir = str(cg.get("target_dir") or os.path.dirname(target_path))
        items = list(cg.get("items") or [])
        for idx, item in enumerate(items):
            src_p = str(item.get("source_path") or "")
            norm_src = os.path.normcase(os.path.abspath(src_p)) if src_p else ""
            item_fn = str(item.get("target_filename") or os.path.basename(target_path))
            matched_ent = next(
                (
                    ent
                    for ent in active_entries
                    if ent["tree_path"] not in used_tree_paths
                    and os.path.normcase(os.path.abspath(str(ent["source_path"])))
                    == norm_src
                    and os.path.normcase(os.path.abspath(str(ent["planned_dest_path"])))
                    == os.path.normcase(os.path.abspath(target_path))
                ),
                None,
            )
            if matched_ent is None:
                continue
            tpath = matched_ent["tree_path"]
            used_tree_paths.add(tpath)
            if tpath in collision_annotations:
                continue

            if pol == "skip":
                if existing_on_disk or idx > 0:
                    collision_annotations[tpath] = {
                        "resolution": "skip",
                        "target_path": target_path,
                    }
                    resolutions_by_src[norm_src] = {
                        "resolution": "skip",
                        "resolved_filename": item_fn,
                        "resolved_path": target_path,
                    }
                    collision_skip_count += 1
                else:
                    reserved_paths.add(os.path.normcase(os.path.abspath(target_path)))
                    resolutions_by_src[norm_src] = {
                        "resolution": "move",
                        "resolved_filename": item_fn,
                        "resolved_path": target_path,
                    }
            elif pol == "rename":
                resolved_fn = preview_safe_rename_filename(
                    target_dir,
                    item_fn,
                    moving_sources=moving_sources,
                    reserved_paths=reserved_paths,
                    source_path=src_p,
                )
                resolved_path = os.path.normpath(os.path.join(target_dir, resolved_fn))
                resolutions_by_src[norm_src] = {
                    "resolution": "rename" if resolved_fn != item_fn else "move",
                    "resolved_filename": resolved_fn,
                    "resolved_path": resolved_path,
                }
                if resolved_fn != item_fn:
                    collision_annotations[tpath] = {
                        "resolution": "rename",
                        "resolved_filename": resolved_fn,
                        "resolved_path": resolved_path,
                        "target_path": target_path,
                    }
            else:  # overwrite
                if existing_on_disk or idx > 0:
                    collision_annotations[tpath] = {
                        "resolution": "overwrite",
                        "target_path": target_path,
                    }
                resolutions_by_src[norm_src] = {
                    "resolution": "overwrite"
                    if (existing_on_disk or idx > 0)
                    else "move",
                    "resolved_filename": item_fn,
                    "resolved_path": target_path,
                }

    # Build deduplicated, policy-annotated collisions list for JSON output
    seen_col_keys: set[tuple[Any, ...]] = set()
    collisions_out: list[dict[str, Any]] = []
    for col in raw_all_cols:
        c_type = str(col.get("type") or "")
        c_path = str(col.get("path") or "")
        c_src = str(col.get("source") or "")
        c_srcs = tuple(str(s) for s in (col.get("sources") or ()))
        dedup_key = (c_type, c_path, c_src, c_srcs)
        if dedup_key in seen_col_keys:
            continue
        seen_col_keys.add(dedup_key)
        entry_dict = dict(col)
        entry_dict["conflict_policy"] = pol
        if c_type not in _RECOVERABLE_COLLISION_TYPES:
            entry_dict["resolution"] = "blocked"
        else:
            entry_dict["resolution"] = pol
            if c_src:
                norm_c_src = os.path.normcase(os.path.abspath(c_src))
                res_meta = resolutions_by_src.get(norm_c_src)
                if res_meta and pol == "rename":
                    entry_dict["resolved_filename"] = res_meta["resolved_filename"]
                    entry_dict["resolved_path"] = res_meta["resolved_path"]
            elif c_srcs and pol == "rename":
                entry_dict["resolved_targets"] = [
                    {
                        "source": s,
                        **(
                            resolutions_by_src.get(os.path.normcase(os.path.abspath(s)))
                            or {}
                        ),
                    }
                    for s in c_srcs
                ]
        collisions_out.append(entry_dict)

    warnings_out = list(dict.fromkeys(verification.get("warnings") or []))
    lines, would_move_count, folder_count = format_plan_tree(
        executable_plan, collision_annotations=collision_annotations
    )
    plan_counts = count_plan_actions(
        executable_plan,
        base_dir=base_dir,
        ambiguous_routing_policy="move_to_folder",
    )
    would_skip_count = plan_counts["skipped"] + collision_skip_count
    safety_status = compute_simulation_safety_status(verification, conflict_policy=pol)

    return {
        "conflict_policy": pol,
        "ambiguous_routing_policy": ambig_pol,
        "safety_status": safety_status,
        "collisions": collisions_out,
        "warnings": warnings_out,
        "lines": lines,
        "would_move_count": would_move_count,
        "would_skip_count": would_skip_count,
        "held_count": len(held_candidates),
        "held_items": held_candidates,
        "folder_count": folder_count,
        "collision_annotations": collision_annotations,
        "verification": verification,
    }
