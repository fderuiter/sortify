"""Shared sample data generation engine for Smart AutoSorter AI Pro."""

import os
from typing import Any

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


def simulate_corpus_classification(
    selected_packs: list[str] | None = None,
    settings: Any | None = None,
) -> dict[str, dict[str, Any]]:
    """Run an in-memory classification dry-run against the sample document corpus.

    Evaluates keyword rules, extension categories, and compliance policies from
    selected starter template packs and/or application settings without writing
    any files to disk.

    Args:
        selected_packs: Optional list of starter template pack IDs to evaluate.
        settings: Optional application settings object.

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
    """
    from app.core.policy_engine import PolicyEngine
    from app.core.rule_templates import get_starter_template_by_id

    keyword_rules: dict[str, str] = {}
    policies: list[dict[str, Any]] = []
    extension_categories: dict[str, list[str]] = {}

    # Load base rules from settings if provided
    if settings is not None:
        if hasattr(settings, "KEYWORD_RULES") and settings.KEYWORD_RULES:
            keyword_rules.update(settings.KEYWORD_RULES)
        if hasattr(settings, "POLICIES") and settings.POLICIES:
            policies.extend([dict(p) for p in settings.POLICIES])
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
                for policy in pack.policies:
                    if policy not in policies:
                        policies.append(dict(policy))
                for cat, exts in pack.extension_categories.items():
                    if isinstance(exts, (list, tuple, set)):
                        merged_exts = list(extension_categories.get(str(cat), []))
                        for ext_item in exts:
                            ext_low = str(ext_item).lower()
                            if ext_low not in merged_exts:
                                merged_exts.append(ext_low)
                        extension_categories[str(cat)] = merged_exts

    sorted_policies = PolicyEngine.sort_policies(policies)
    sample_items = get_sample_corpus_items()
    results: dict[str, dict[str, Any]] = {}

    for filename, content in sample_items.items():
        matched_rule = "None"
        category = "Uncategorized"
        target_path = f"Uncategorized/{filename}"
        confidence = 0.0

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

        results[filename] = {
            "filename": filename,
            "content": content,
            "category": category,
            "target_path": target_path,
            "confidence": confidence,
            "matched_rule": matched_rule,
        }

    return results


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
