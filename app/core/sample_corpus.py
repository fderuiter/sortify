"""Shared sample data generation engine for Smart AutoSorter AI Pro."""

import os
from dataclasses import dataclass
from typing import Any

SAMPLE_DATASET_DIRNAME = "sortify-sample-dataset"
_DEMO_WORKSPACE_SUFFIX = os.path.normpath("sandbox/demo_workspace")

SAMPLE_CORPUS_ITEMS: dict[str, str] = {
    "demo_finance.txt": (
        "Quarterly vendor invoice and payment receipt summary for finance and banking review. "
        "Includes annual 1099 tax form totals and monthly account statement reconciliation."
    ),
    "demo_tech.txt": (
        "Software engineering architecture specification, sprint meeting_notes, and milestone "
        "project_plan for the computer platform. Summarized in the engineering quarterly report."
    ),
    "demo_health.txt": (
        "Clinical patient healthcare summary from doctor visit with pharmacy prescription "
        "renewal notes, lab_result panel, medical_bill breakdown, and insurance claim record."
    ),
    "demo_legal.txt": (
        "Executed commercial property lease and mutual nda contract between partner firms. "
        "Governed by a binding confidential agreement for intellectual property protection."
    ),
    "demo_personal.txt": (
        "Household utility billing notice, home appliance warranty certificate, and passport "
        "renewal checklist. Includes annual residential vehicle registration confirmation."
    ),
    "demo_hr.txt": (
        "Candidate resume packet, annual department performance_review rubric, and staff "
        "onboarding acknowledgement for the updated employee handbook."
    ),
    "demo_downloads_audio.txt": (
        "Downloaded podcast episode transcript and audiobook chapter notes from consumer feed."
    ),
    "demo_dev_release.patch": (
        "Release changelog diff and postmortem hotfix patch for developer workspace build."
    ),
    "Screenshot_2026-02-14.txt": (
        "Captured desktop screen_recording annotation and UI screencast review notes."
    ),
    "demo_setup_bundle.txt": (
        "Desktop application setup and package installer release verification notes."
    ),
    "empty.txt": "",
}


def get_sample_corpus_items() -> dict[str, str]:
    """Return dictionary of sample corpus file names mapped to their text content.

    Returns
    -------
        Dict[str, str]: Mapping of filename to text content.
    """
    return dict(SAMPLE_CORPUS_ITEMS)


def resolve_sample_dataset_dir(folder: str) -> str:
    """Resolve where sample corpus files should be written without mixing into user files.

    Returns ``folder`` unchanged when ``folder`` is empty, missing, named
    ``sortify-sample-dataset``, or ends with ``sandbox/demo_workspace``.
    Otherwise returns ``os.path.join(folder, SAMPLE_DATASET_DIRNAME)``.

    Args:
        folder: Candidate target directory path.

    Returns
    -------
        str: Safe directory path for sample corpus generation.
    """
    if not folder or not str(folder).strip():
        return folder
    normalized = os.path.normpath(folder)
    if os.path.basename(normalized) == SAMPLE_DATASET_DIRNAME:
        return folder
    if normalized == _DEMO_WORKSPACE_SUFFIX or normalized.endswith(
        os.sep + _DEMO_WORKSPACE_SUFFIX
    ):
        return folder
    expanded = os.path.expanduser(folder)
    try:
        with os.scandir(expanded) as entries:
            is_empty = not any(entries)
    except (FileNotFoundError, NotADirectoryError, PermissionError):
        return folder
    return folder if is_empty else os.path.join(folder, SAMPLE_DATASET_DIRNAME)


def simulate_corpus_classification(
    selected_packs: list[str] | None = None,
    settings: Any | None = None,
    *,
    stage_disabled: bool = False,
) -> dict[str, dict[str, Any]]:
    """Run an in-memory classification dry-run against the sample document corpus.

    Evaluates keyword rules, extension categories, and compliance policies from
    selected starter template packs and/or application settings without writing
    any files to disk.

    Args:
        selected_packs: Optional list of starter template pack IDs to evaluate.
        settings: Optional application settings object.
        stage_disabled: When True, mark rules contributed by ``selected_packs`` as
            staged disabled (``rule_state="staged"``, ``staged_disabled=True``)
            rather than immediately active.

    Returns
    -------
        Dict[str, Dict[str, Any]]: Mapping of sample document filename to its
        predicted classification result dictionary containing:
        - filename: str
        - content: str
        - category: str
        - target_path: str
        - confidence: float
        - matched_rule: str
        - rule_state: str ("staged", "active", or "none")
        - staged_disabled: bool
        - from_selected_pack: bool
    """
    from app.core.policy_engine import PolicyEngine
    from app.core.rule_templates import get_starter_template_by_id

    keyword_rules: dict[str, str] = {}
    policies: list[dict[str, Any]] = []
    extension_categories: dict[str, list[str]] = {}
    pack_keyword_keys: set[str] = set()
    pack_policy_ids: set[int] = set()
    pack_ext_pairs: set[tuple[str, str]] = set()

    # Load base rules from settings if provided
    if settings is not None:
        raw_kw = getattr(settings, "KEYWORD_RULES", None)
        if isinstance(raw_kw, dict) and raw_kw:
            keyword_rules.update(raw_kw)
        raw_policies = getattr(settings, "POLICIES", None)
        if raw_policies:
            policies.extend([dict(p) for p in raw_policies])
        raw_ext_cats = getattr(settings, "EXTENSION_CATEGORIES", None)
        if isinstance(raw_ext_cats, dict):
            for cat, exts in raw_ext_cats.items():
                if isinstance(exts, (list, tuple, set)):
                    extension_categories[str(cat)] = [str(e).lower() for e in exts]

    # Merge rules from selected starter template packs
    if selected_packs:
        for pack_id in selected_packs:
            pack = get_starter_template_by_id(pack_id)
            if pack:
                for kw, path in pack.keyword_rules.items():
                    if kw not in keyword_rules:
                        keyword_rules[kw] = path
                        pack_keyword_keys.add(kw)
                for policy in pack.policies:
                    if policy not in policies:
                        copied_policy = dict(policy)
                        policies.append(copied_policy)
                        pack_policy_ids.add(id(copied_policy))
                for cat, exts in pack.extension_categories.items():
                    if isinstance(exts, (list, tuple, set)):
                        cat_key = str(cat)
                        merged_exts = list(extension_categories.get(cat_key, []))
                        for ext_item in exts:
                            ext_low = str(ext_item).lower()
                            if ext_low not in merged_exts:
                                merged_exts.append(ext_low)
                                pack_ext_pairs.add((cat_key, ext_low))
                        extension_categories[cat_key] = merged_exts

    sorted_policies = PolicyEngine.sort_policies(policies)
    sample_items = get_sample_corpus_items()
    results: dict[str, dict[str, Any]] = {}

    for filename, content in sample_items.items():
        matched_rule = "None"
        category = "Uncategorized"
        target_path = f"Uncategorized/{filename}"
        confidence = 0.0
        from_selected_pack = False

        # 1. Evaluate compliance policies (highest priority)
        matched_policy = None
        for policy in sorted_policies:
            if PolicyEngine.match_policy(policy, filename, content, None):
                matched_policy = policy
                break

        if matched_policy:
            raw_target = str(matched_policy.get("target_path", "Compliance"))
            category = raw_target.split("/")[0] if "/" in raw_target else raw_target
            target_path = (
                raw_target
                if raw_target.endswith(filename)
                else os.path.join(raw_target, filename)
            )
            expr = matched_policy.get("expression", "policy")
            matched_rule = f"Policy ({expr})"
            confidence = 0.95
            from_selected_pack = id(matched_policy) in pack_policy_ids
        else:
            # 2. Evaluate keyword rules
            matched_kw = None
            matched_folder = None
            content_lower = content.lower() if content else ""
            filename_lower = filename.lower()

            for kw, folder in keyword_rules.items():
                kw_lower = str(kw).lower()
                if kw_lower and (
                    kw_lower in filename_lower or kw_lower in content_lower
                ):
                    matched_kw = kw
                    matched_folder = folder
                    break

            if matched_kw and matched_folder:
                category = (
                    matched_folder.split("/")[0]
                    if "/" in matched_folder
                    else matched_folder
                )
                target_path = (
                    matched_folder
                    if matched_folder.endswith(filename)
                    else os.path.join(matched_folder, filename)
                )
                matched_rule = f"Keyword ({matched_kw})"
                confidence = 0.88
                from_selected_pack = matched_kw in pack_keyword_keys
            else:
                # 3. Evaluate configured extension category mappings
                ext = os.path.splitext(filename_lower)[1]
                ext_no_dot = ext.lstrip(".")
                matched_ext_folder = None
                if ext:
                    for cat_folder, ext_list in extension_categories.items():
                        if ext in ext_list or ext_no_dot in ext_list:
                            matched_ext_folder = cat_folder
                            break
                if matched_ext_folder:
                    category = (
                        matched_ext_folder.split("/")[0]
                        if "/" in matched_ext_folder
                        else matched_ext_folder
                    )
                    target_path = os.path.join(matched_ext_folder, filename)
                    matched_rule = f"Extension ({ext})"
                    confidence = 0.85
                    from_selected_pack = (
                        matched_ext_folder,
                        ext,
                    ) in pack_ext_pairs or (
                        matched_ext_folder,
                        ext_no_dot,
                    ) in pack_ext_pairs
                # 4. Fallback semantic heuristics
                elif (
                    "finance" in filename_lower
                    or "finance" in content_lower
                    or "money" in content_lower
                ):
                    category = "Financial"
                    target_path = f"Financial/Invoices/{filename}"
                    confidence = 0.75
                    matched_rule = "Semantic (finance)"
                elif (
                    "tech" in filename_lower
                    or "software" in content_lower
                    or "computer" in content_lower
                ):
                    category = "Technology"
                    target_path = f"Technology/Notes/{filename}"
                    confidence = 0.75
                    matched_rule = "Semantic (technology)"
                elif (
                    "health" in filename_lower
                    or "medical" in content_lower
                    or "doctor" in content_lower
                ):
                    category = "Medical"
                    target_path = f"Medical/Records/{filename}"
                    confidence = 0.75
                    matched_rule = "Semantic (medical)"

        is_staged = bool(stage_disabled and from_selected_pack)
        if is_staged:
            rule_state = "staged"
        elif matched_rule != "None":
            rule_state = "active"
        else:
            rule_state = "none"

        results[filename] = {
            "filename": filename,
            "content": content,
            "category": category,
            "target_path": target_path,
            "confidence": confidence,
            "matched_rule": matched_rule,
            "rule_state": rule_state,
            "staged_disabled": is_staged,
            "from_selected_pack": from_selected_pack,
        }

    return results


@dataclass(frozen=True)
class SampleWorkspaceCommitResult:
    """Structured outcome of committing sample files and starter packs to a workspace."""

    target_dir: str
    created_files: list[str]
    reused_existing_files: bool
    applied_packs: list[str]
    stage_disabled: bool
    added_keywords: int
    added_policies: int
    total_keywords: int
    total_policies: int


def _validate_sample_workspace_path(
    target_dir: str,
    settings: Any,
    *,
    require_exists: bool = False,
) -> str:
    """Validate sample workspace path safety guards and return its normalized absolute path."""
    if not target_dir or not str(target_dir).strip():
        raise ValueError("Directory path cannot be empty.")

    clean_path = str(target_dir).strip()
    resolved = os.path.abspath(os.path.expanduser(clean_path))

    if os.path.exists(resolved):
        if not os.path.isdir(resolved):
            raise NotADirectoryError(f"Path is not a directory: {clean_path}")
        if not os.access(resolved, os.R_OK):
            raise PermissionError(f"Permission denied for directory: {clean_path}")
    elif require_exists:
        raise FileNotFoundError(f"Target directory does not exist: {clean_path}")

    from app.config import AppSettings
    from app.core.scanner import ScanFilter

    eff_settings = (
        settings if settings is not None else getattr(AppSettings, "_instance", None)
    )
    parent_dir = os.path.dirname(resolved) or resolved
    scan_filter = ScanFilter.from_settings(settings=eff_settings, base_dir=parent_dir)
    if scan_filter.is_quarantine(resolved, base_dir=parent_dir):
        raise ValueError(
            f"Protected path cannot be scanned: {clean_path} "
            "(quarantine directory excluded by safety policy)"
        )
    bundle_reason = scan_filter._bundle_exclusion_reason(resolved, base_dir=parent_dir)
    if bundle_reason == "app_bundle":
        raise ValueError(
            f"Protected path cannot be scanned: {clean_path} "
            "(.app bundle excluded by safety policy)"
        )
    if bundle_reason == "package_bundle":
        raise ValueError(
            f"Protected path cannot be scanned: {clean_path} "
            "(macOS document package excluded by safety policy)"
        )
    if scan_filter.is_project_dir(resolved, base_dir=parent_dir):
        raise ValueError(
            f"Code repository cannot be scanned: {clean_path} "
            "(protected by PROTECT_PROJECT_DIRS; disable Protect Code Repositories "
            "in Settings [Ctrl+O] to override)"
        )
    if scan_filter.is_protected(resolved, base_dir=parent_dir):
        raise ValueError(
            f"Protected path cannot be scanned: {clean_path} "
            "(excluded by PROTECTED_PATHS safety policy)"
        )

    return resolved


def commit_sample_workspace(
    target_dir: str,
    settings: Any,
    selected_packs: list[str] | None = None,
    *,
    stage_disabled: bool = True,
    generate_files: bool = True,
    save_settings: bool = True,
    validate_path: bool = True,
) -> SampleWorkspaceCommitResult:
    """Validate target path, write sample files non-destructively, apply packs, and save settings.

    Args:
        target_dir: Workspace directory where sample files and scoped rules are committed.
        settings: Application settings object (`AppSettings`).
        selected_packs: Optional list of starter template pack IDs to apply.
        stage_disabled: When True, stage newly added starter rules disabled for review.
        generate_files: When True, generate sample corpus files with ``overwrite=False``
            (reusing existing files on ``FileExistsError``).
        save_settings: When True, persist settings via ``settings._save()``.
        validate_path: When True, validate target path and ScanFilter safety guards first.

    Returns
    -------
        SampleWorkspaceCommitResult: Structured summary of files created/reused and rules applied.
    """
    from app.config import resolve_scoped_settings
    from app.core.rule_templates import (
        apply_starter_templates,
        get_starter_template_by_id,
    )

    if validate_path:
        resolved_dir = _validate_sample_workspace_path(
            target_dir,
            settings,
            require_exists=not generate_files,
        )
    else:
        if not target_dir or not str(target_dir).strip():
            raise ValueError("Directory path cannot be empty.")
        resolved_dir = os.path.abspath(os.path.expanduser(str(target_dir).strip()))

    created_files: list[str] = []
    reused_existing_files = False
    if generate_files:
        try:
            created_files = generate_sample_corpus(resolved_dir, overwrite=False)
        except FileExistsError:
            reused_existing_files = True

    packs = list(selected_packs or [])
    added_keywords = 0
    added_policies = 0
    total_keywords = 0
    total_policies = 0

    if packs:
        scoped_settings = resolve_scoped_settings(
            settings, resolved_dir, fallback_to_global=True
        )
        prev_kw_count = len(getattr(scoped_settings, "KEYWORD_RULES", {}) or {}) + len(
            getattr(scoped_settings, "DISABLED_KEYWORD_RULES", {}) or {}
        )
        prev_pol_count = len(getattr(scoped_settings, "POLICIES", []) or [])
        new_keywords, new_policies = apply_starter_templates(
            scoped_settings,
            packs,
            stage_disabled=stage_disabled,
        )
        after_kw_count = len(new_keywords) + len(
            getattr(scoped_settings, "DISABLED_KEYWORD_RULES", {}) or {}
        )
        added_keywords = max(0, after_kw_count - prev_kw_count)
        added_policies = max(0, len(new_policies) - prev_pol_count)
        for pack_id in packs:
            pack = get_starter_template_by_id(pack_id)
            if pack:
                total_keywords += len(pack.keyword_rules)
                total_policies += len(pack.policies)

    if save_settings:
        save_fn = getattr(settings, "_save", None)
        if callable(save_fn):
            save_fn()

    return SampleWorkspaceCommitResult(
        target_dir=resolved_dir,
        created_files=created_files,
        reused_existing_files=reused_existing_files,
        applied_packs=packs,
        stage_disabled=stage_disabled,
        added_keywords=added_keywords,
        added_policies=added_policies,
        total_keywords=total_keywords,
        total_policies=total_policies,
    )


def generate_sample_corpus(base_dir: str, overwrite: bool = False) -> list[str]:
    """Generate a sample corpus with categorized text documents (finance, tech, health, empty).

    Args:
        base_dir: Target directory path where sample documents will be created.
        overwrite: If False and any sample files exist in base_dir, raises FileExistsError.

    Returns
    -------
        List of created relative file names.
    """
    os.makedirs(base_dir, exist_ok=True)
    sample_files = get_sample_corpus_items()

    if not overwrite:
        existing = [
            f for f in sample_files if os.path.exists(os.path.join(base_dir, f))
        ]
        if existing:
            raise FileExistsError(
                f"Sample files already exist in {base_dir}: {', '.join(existing)}"
            )

    for filename, content in sample_files.items():
        filepath = os.path.join(base_dir, filename)
        with open(filepath, "w", encoding="utf-8") as f:
            f.write(content)

    return list(sample_files.keys())
