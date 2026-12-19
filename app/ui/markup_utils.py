"""Literal square-bracket badge helpers and inspector markup formatting for Textual widgets."""

import os
from collections.abc import Mapping
from typing import Any

from textual.content import Content


def escape_textual_markup(value: object) -> str:
    """Escape square brackets so Textual markup renders badges and dynamic text literally."""
    return str(value).replace("[", "\\[")


def literal_content(text: str) -> Content:
    """Wrap plain text in ``textual.content.Content`` so brackets render without markup parsing."""
    return Content(text)


_ROUTING_SOURCE_LABELS: dict[str, str] = {
    "jev_classifier": "Compliance Classifier",
    "jev": "Compliance Classifier",
    "policy": "Compliance Policy",
    "compliance": "Compliance Policy",
    "override": "Policy Override",
    "action": "Policy Action",
    "unarchive": "Archive Policy",
    "duplicate": "Duplicate Policy",
    "secret": "Secret Detection Policy",
    "credential": "Credential Detection Policy",
    "age": "Policy (age)",
    "modified_date": "Policy (modified date)",
    "created_date": "Policy (created date)",
    "exif_date": "Policy (EXIF date)",
    "size": "Policy (file size)",
    "keyword": "Keyword Rule",
    "learned": "Learned Rule",
    "pattern": "Filename Pattern Rule",
    "extension_category": "Extension Category",
    "extension": "Extension Category",
    "historical": "Previous Location",
    "similarity": "Content Similarity",
    "existing_folder": "Existing Folder",
    "clustering": "Content Clustering",
    "fallback": "Default Fallback",
}

_POLICY_ACTION_LABELS: dict[str, str] = {
    "sensitivity_hold": "Sensitivity Hold",
    "quarantine": "Quarantine",
    "redact": "Redact",
    "archive": "Archive",
    "unarchive": "Unarchive",
    "release": "Release",
    "dismiss": "Dismiss",
    "trash": "Trash",
    "move": "Move",
    "skip": "Skip",
}

_CLUSTERING_BACKEND_LABELS: dict[str, str] = {
    "onnx_embeddings": "ONNX Embeddings",
    "tfidf_fallback": "TF-IDF Fallback",
}


def _format_mapped_label(raw_value: Any, mapping: dict[str, str]) -> str:
    """Map an internal token to its plain-language label using ``mapping``."""
    text = str(raw_value or "").strip()
    if not text:
        return ""
    return mapping.get(text.lower(), text)


def format_routing_source_label(raw_source: Any) -> str:
    """Map raw internal routing source tokens to plain-language labels."""
    return _format_mapped_label(raw_source, _ROUTING_SOURCE_LABELS)


def format_policy_action_label(raw_action: Any) -> str:
    """Map raw internal policy action tokens to plain-language labels."""
    return _format_mapped_label(raw_action, _POLICY_ACTION_LABELS)


def format_clustering_backend_label(raw_backend: Any) -> str:
    """Map raw clustering backend tokens to plain-language labels."""
    return _format_mapped_label(raw_backend, _CLUSTERING_BACKEND_LABELS)


def format_labeled_markup_line(
    label: str, value: object, *, label_style: str = "bold"
) -> str:
    """Format a styled ``Label: value`` markup line while escaping brackets in ``value``."""
    return f"[{label_style}]{label}:[/{label_style}] {escape_textual_markup(value)}"


def format_file_inspector_lines(
    *,
    key: object,
    path_display: object,
    folder: object,
    locked: object,
    rating: object,
    info: Mapping[str, Any],
    lock_error: str | None = None,
    is_collision: bool = False,
    conflict_policy: object = "rename",
) -> list[str]:
    """Build Rich/Textual markup lines for a file node in ``#meta-details`` with escaped values."""
    lines: list[str] = [
        format_labeled_markup_line("File", key, label_style="bold accent"),
        format_labeled_markup_line("Path", path_display),
        format_labeled_markup_line("Target Folder", folder),
    ]

    target_fn = info.get("target_filename")
    if target_fn:
        lines.append(format_labeled_markup_line("Target Filename", target_fn))

    explicit_rename_src = info.get("rename_source")
    raw_src_ref = str(
        info.get("source_path") or info.get("filepath") or key or ""
    ).replace("\\", "/")
    if "::" in raw_src_ref:
        raw_src_ref = raw_src_ref.split("::", 1)[1]
    src_basename = os.path.basename(raw_src_ref)

    rename_src_display: str | None = None
    if explicit_rename_src and str(explicit_rename_src).strip():
        rename_src_display = str(explicit_rename_src).strip()
    elif target_fn and src_basename and str(target_fn) != src_basename:
        routed_by_val = str(info.get("routed_by") or "").strip().lower()
        if info.get("is_locked") and info.get("confirmed"):
            rename_src_display = "Manual"
        elif info.get("is_confirmed") and routed_by_val not in (
            "",
            "clustering",
            "historical",
            "keyword",
            "learned",
            "extension",
        ):
            rename_src_display = "Policy Rule"
        else:
            rename_src_display = "Template"

    if rename_src_display:
        lines.append(format_labeled_markup_line("Rename Source", rename_src_display))

    lines.append(format_labeled_markup_line("Locked", locked))
    lines.append(format_labeled_markup_line("ML Rating", rating))

    raw_ext_status = info.get("extraction_status") or info.get("status")
    ext_status_str = str(raw_ext_status).strip() if raw_ext_status is not None else ""
    if ext_status_str and ext_status_str.upper() not in ("NONE", "SUCCESS", "OK"):
        upper_status = ext_status_str.upper()
        if upper_status == "ENCRYPTED":
            display_status = (
                "ENCRYPTED (Password-protected — unlock file to extract text)"
            )
            status_style = "bold error"
        elif upper_status.startswith("ERROR") or upper_status in (
            "FAILED",
            "TIMEOUT",
        ):
            display_status = ext_status_str
            status_style = "bold error"
        else:
            display_status = ext_status_str
            status_style = "bold warning"
        lines.append(
            format_labeled_markup_line(
                "Extraction Status", display_status, label_style=status_style
            )
        )

    if lock_error:
        lines.append(
            format_labeled_markup_line(
                "Lock Warning", lock_error, label_style="bold error"
            )
        )

    routing_src = info.get("routed_by")
    if routing_src:
        lines.append(
            format_labeled_markup_line(
                "Routing Source", format_routing_source_label(routing_src)
            )
        )

    pol_prio = info.get("policy_priority")
    if pol_prio is not None:
        lines.append(format_labeled_markup_line("Policy Priority", pol_prio))

    pol_action = info.get("policy_action")
    if pol_action:
        lines.append(
            format_labeled_markup_line(
                "Policy Action", format_policy_action_label(pol_action)
            )
        )

    match_val = info.get("match") or info.get("keyword")
    if match_val and str(match_val).strip().lower() != "none":
        match_label = (
            "Cluster Keywords"
            if str(routing_src or "").strip().lower() == "clustering"
            else "Matched Rule"
        )
        lines.append(format_labeled_markup_line(match_label, match_val))

    clustering_backend = info.get("clustering_backend")
    if clustering_backend and str(clustering_backend).strip():
        lines.append(
            format_labeled_markup_line(
                "Clustering Mode", format_clustering_backend_label(clustering_backend)
            )
        )

    fallback_reason = info.get("fallback_reason")
    if fallback_reason and str(fallback_reason).strip():
        lines.append(
            format_labeled_markup_line(
                "Fallback Reason", fallback_reason, label_style="bold warning"
            )
        )

    cat = info.get("category") or info.get("jev_category")
    if cat:
        lines.append(format_labeled_markup_line("Category", cat))

    sens_rating = info.get("sensitivity_rating")
    if sens_rating is not None:
        lines.append(format_labeled_markup_line("Sensitivity Rating", sens_rating))

    sens_score = info.get("sensitivity_score")
    if sens_score is not None:
        try:
            formatted_sens: object = f"{float(sens_score):.2f}"
        except (ValueError, TypeError):
            formatted_sens = sens_score
        lines.append(format_labeled_markup_line("Sensitivity Score", formatted_sens))

    arch_prio = info.get("archival_priority")
    if arch_prio is not None:
        arch_str = (
            f"P{arch_prio}"
            if isinstance(arch_prio, int)
            or (
                isinstance(arch_prio, str)
                and not str(arch_prio).upper().startswith("P")
            )
            else str(arch_prio).upper()
        )
        lines.append(format_labeled_markup_line("Archival Priority", arch_str))

    arch_score = info.get("archival_priority_score")
    if arch_score is not None:
        try:
            formatted_arch: object = f"{float(arch_score):.2f}"
        except (ValueError, TypeError):
            formatted_arch = arch_score
        lines.append(
            format_labeled_markup_line("Archival Priority Score", formatted_arch)
        )

    conf = info.get("confidence")
    if conf is not None:
        try:
            formatted_conf: object = f"{float(conf):.2%}"
        except (ValueError, TypeError):
            formatted_conf = conf
        lines.append(format_labeled_markup_line("Confidence", formatted_conf))

    if is_collision:
        pol_str = str(conflict_policy or "rename").upper()
        lines.append(
            format_labeled_markup_line(
                "Collision Indicator",
                f"[COLLISION: {pol_str}]",
                label_style="bold warning",
            )
        )

    return lines


def format_folder_inspector_lines(*, key: object, folder: object) -> list[str]:
    """Build Rich/Textual markup lines for a folder node in ``#meta-details`` with escaped values."""
    return [
        format_labeled_markup_line("Folder Category", key, label_style="bold accent"),
        format_labeled_markup_line("Relative Path", folder),
    ]


def format_routing_explanation_lines(exp: Any) -> list[str]:
    """Format a ``FileRoutingExplanation`` as escaped Textual markup lines for ``#meta-details``."""
    lines: list[str] = ["", "[bold accent]Routing Trace[/bold accent]"]

    matched = bool(getattr(exp, "matched", False))
    winning_rule = getattr(exp, "winning_rule", None)
    halted = bool(getattr(exp, "halted", False))
    halted_by = getattr(exp, "halted_by", None)
    clauses = list(getattr(exp, "clauses", None) or [])
    shadowed = list(getattr(exp, "shadowed_matches", None) or [])
    non_rule = getattr(exp, "non_rule_summary", None)

    if matched and winning_rule is not None:
        dest = winning_rule.target_path or "(no folder move)"
        act_part = f" | action: {winning_rule.action}" if winning_rule.action else ""
        lines.append(
            format_labeled_markup_line(
                "Winning Tier",
                f"[{winning_rule.tier}] '{winning_rule.rule_label}' -> {dest}{act_part}",
                label_style="bold success",
            )
        )
        if clauses:
            for cl in clauses[:6]:
                badge = "✓" if cl.matched else "✗"
                neg = "NOT " if cl.negate else ""
                cl_text = (
                    f"{badge} {neg}{cl.field} {cl.operator} '{cl.expected}' "
                    f"(obs: {cl.observed})"
                )
                lines.append(format_labeled_markup_line("Clause", cl_text))
            if len(clauses) > 6:
                lines.append(f"[dim]... +{len(clauses) - 6} more clause(s)[/dim]")
        if halted and halted_by:
            lines.append(
                format_labeled_markup_line(
                    "Halt State",
                    f"Halted by '{halted_by}'",
                    label_style="bold warning",
                )
            )
    elif halted:
        lines.append(
            format_labeled_markup_line(
                "Halt State",
                f"Halted by '{halted_by}' (no winning rule)",
                label_style="bold warning",
            )
        )
    else:
        lines.append(
            format_labeled_markup_line("Static Rules", "No active static rule matched.")
        )

    if not matched and non_rule is not None:
        routed_by = getattr(non_rule, "routed_by", None)
        if routed_by:
            lines.append(
                format_labeled_markup_line(
                    "Non-Rule Routing", format_routing_source_label(routed_by)
                )
            )
        cluster_keywords = getattr(non_rule, "cluster_keywords", None)
        if cluster_keywords:
            lines.append(
                format_labeled_markup_line("Cluster Keywords", cluster_keywords)
            )
        else:
            match_val = getattr(non_rule, "match", None)
            if match_val:
                lines.append(format_labeled_markup_line("Placement Detail", match_val))
        backend = getattr(non_rule, "clustering_backend", None)
        if backend:
            lines.append(
                format_labeled_markup_line(
                    "Clustering Mode", format_clustering_backend_label(backend)
                )
            )
        fallback_reason = getattr(non_rule, "fallback_reason", None)
        if fallback_reason:
            lines.append(
                format_labeled_markup_line(
                    "Fallback Reason", fallback_reason, label_style="bold warning"
                )
            )
        ambiguity_reason = getattr(non_rule, "ambiguity_reason", None)
        if ambiguity_reason:
            lines.append(
                format_labeled_markup_line(
                    "Review Reason", ambiguity_reason, label_style="bold warning"
                )
            )
        suggested_folder = getattr(non_rule, "suggested_folder", None)
        if suggested_folder:
            lines.append(
                format_labeled_markup_line("Suggested Folder", suggested_folder)
            )

    if shadowed:
        for cand in shadowed[:4]:
            s_dest = cand.target_path or cand.action or "(none)"
            blocked_suffix = " [blocked by halt]" if cand.blocked_by_halt else ""
            lines.append(
                format_labeled_markup_line(
                    "Shadowed Rule",
                    f"[{cand.tier}] '{cand.rule_label}' -> {s_dest}{blocked_suffix}",
                )
            )
        if len(shadowed) > 4:
            lines.append(f"[dim]... +{len(shadowed) - 4} more shadowed rule(s)[/dim]")

    lines.append("[dim]Press Ctrl+R to open Active Rule Manager for this file.[/dim]")
    return lines
