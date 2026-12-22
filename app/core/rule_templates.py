"""Starter rule template gallery and rule preset integration module.

Provides built-in starter rule template packs covering common document workflows
and safe merging utilities that preserve custom user rules.
"""

import configparser
import copy
import json
import logging
import os
import plistlib
import re
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from app.core.rule_importers import (
    ImportResult,
    RuleConflict,
    RuleConflictAnalyzer,
    _find_matching_policy_index,
)

logger = logging.getLogger(__name__)


@dataclass
class StarterTemplatePack:
    """Data container for a starter rule template pack."""

    id: str
    title: str
    description: str
    keyword_rules: dict[str, str] = field(default_factory=dict)
    policies: list[dict[str, Any]] = field(default_factory=list)
    icon: str = "📂"
    extension_categories: dict[str, Any] = field(default_factory=dict)
    notes: dict[str, str] = field(default_factory=dict)
    recommended_presets: list[str] = field(default_factory=list)


BUILTIN_STARTER_TEMPLATES: list[StarterTemplatePack] = [
    StarterTemplatePack(
        id="media_downloads",
        title="Media & Downloads",
        description="Route downloaded ebooks, fonts, torrents, podcasts, audiobooks, and media clips.",
        icon="📥",
        keyword_rules={
            "ebook": "Ebooks",
            "audiobook": "Media/Audiobooks",
            "podcast": "Media/Audio",
        },
        policies=[
            {
                "type": "pattern",
                "expression": "*.mp3",
                "target_path": "Media/Audio",
                "priority": 72,
                "halting": False,
            },
            {
                "type": "pattern",
                "expression": "*.mp4",
                "target_path": "Media/Video",
                "priority": 72,
                "halting": False,
            },
        ],
        extension_categories={
            "Ebooks": [".epub", ".mobi", ".azw3"],
            "Fonts": [".ttf", ".otf", ".woff", ".woff2"],
            "Torrents": [".torrent"],
        },
        notes={
            "ebook": "Routes ebook documents and study guides",
            "audiobook": "Separates spoken-word audiobooks from music",
            "podcast": "Groups downloaded podcast episodes",
            "*.mp3": "Moves MP3 audio downloads to Media/Audio",
            "*.mp4": "Moves MP4 video downloads to Media/Video",
            "Ebooks": "Overrides zip MIME fallback for EPUB/MOBI/AZW3",
            "Fonts": "Collects desktop and web font assets",
            "Torrents": "Isolates BitTorrent metadata files",
        },
        recommended_presets=["downloads"],
    ),
    StarterTemplatePack(
        id="developer_workspace",
        title="Developer Workspace",
        description="Organize patches, build logs, SQL/data exports, source tarballs, changelogs, and postmortems.",
        icon="💻",
        keyword_rules={
            "changelog": "Dev/Docs",
            "architecture_spec": "Dev/Specs",
            "postmortem": "Dev/Incidents",
        },
        policies=[
            {
                "type": "pattern",
                "expression": "*.patch",
                "target_path": "Dev/Patches",
                "priority": 78,
                "halting": False,
            },
            {
                "type": "pattern",
                "expression": "*.log",
                "target_path": "Dev/Logs",
                "priority": 74,
                "halting": False,
            },
        ],
        extension_categories={
            "Dev/Archives": [".tar.gz", ".tgz"],
            "Dev/Data": [".sql", ".sqlite", ".parquet"],
        },
        notes={
            "changelog": "Routes release notes and changelog files",
            "architecture_spec": "Collects engineering design specs",
            "postmortem": "Archives incident postmortem reports",
            "*.patch": "Collects git diff and patch artifacts",
            "*.log": "Separates build and runtime log files",
            "Dev/Archives": "Groups source tarballs separately from general archives",
            "Dev/Data": "Routes SQL dumps, SQLite DBs, and Parquet datasets",
        },
        recommended_presets=["developer"],
    ),
    StarterTemplatePack(
        id="screenshots_captures",
        title="Screenshots & Captures",
        description="Separate desktop screenshots, CleanShot captures, and screen recordings from general photos.",
        icon="📸",
        keyword_rules={
            "screen_recording": "Media/Recordings",
            "screencast": "Media/Recordings",
        },
        policies=[
            {
                "type": "pattern",
                "expression": "Screenshot*",
                "target_path": "Media/Screenshots",
                "priority": 82,
                "halting": False,
            },
            {
                "type": "pattern",
                "expression": "Screen Shot*",
                "target_path": "Media/Screenshots",
                "priority": 82,
                "halting": False,
            },
            {
                "type": "pattern",
                "expression": "CleanShot*",
                "target_path": "Media/Screenshots",
                "priority": 82,
                "halting": False,
            },
        ],
        notes={
            "screen_recording": "Routes desktop screen recording clips",
            "screencast": "Groups tutorial and demo screencasts",
            "Screenshot*": "Matches Linux, Windows, and modern macOS captures",
            "Screen Shot*": "Matches legacy macOS desktop screenshot filenames",
            "CleanShot*": "Matches CleanShot X capture filenames",
        },
        recommended_presets=["downloads"],
    ),
    StarterTemplatePack(
        id="installers_packages",
        title="Installers & Packages",
        description="Route macOS disk images, system packages, and setup binaries into dedicated installer folders.",
        icon="📦",
        keyword_rules={
            "setup": "Installers",
            "installer": "Installers",
        },
        policies=[
            {
                "type": "pattern",
                "expression": "*.dmg",
                "target_path": "Installers/macOS",
                "priority": 80,
                "halting": False,
            },
            {
                "type": "pattern",
                "expression": "*.pkg",
                "target_path": "Installers/macOS",
                "priority": 80,
                "halting": False,
            },
        ],
        extension_categories={
            "Installers": [
                ".dmg",
                ".pkg",
                ".exe",
                ".msi",
                ".deb",
                ".rpm",
                ".appimage",
            ],
        },
        notes={
            "setup": "Routes setup bundles and wizard binaries",
            "installer": "Routes installer packages and notes",
            "*.dmg": "Separates macOS disk images from Archives",
            "*.pkg": "Routes macOS installer packages",
            "Installers": "Groups cross-platform OS installer binaries",
        },
        recommended_presets=["downloads"],
    ),
    StarterTemplatePack(
        id="financial_tax",
        title="Financial & Tax Documents",
        description="Automatically route invoices, receipts, tax returns, W-2s, and bank statements.",
        icon="💰",
        keyword_rules={
            "invoice": "Financial/Invoices",
            "receipt": "Financial/Receipts",
            "tax": "Taxes/Returns",
            "w2": "Taxes/W2",
            "statement": "Financial/Statements",
        },
        policies=[
            {
                "type": "keyword",
                "expression": "confidential tax",
                "target_path": "Taxes/Confidential",
                "priority": 90,
                "halting": False,
            },
            {
                "type": "keyword",
                "expression": "1099",
                "target_path": "Taxes/1099",
                "priority": 85,
                "halting": False,
            },
        ],
        notes={
            "invoice": "Vendor and billing invoices",
            "receipt": "Purchase and expense receipts",
            "tax": "Annual tax return filings",
            "w2": "Employer W-2 wage statements",
            "statement": "Monthly bank and card statements",
            "confidential tax": "High-priority confidential tax records",
            "1099": "1099 contractor and investment tax forms",
        },
        recommended_presets=["documents"],
    ),
    StarterTemplatePack(
        id="medical_health",
        title="Medical & Health Records",
        description="Organize medical bills, prescription records, lab results, and insurance claims.",
        icon="🏥",
        keyword_rules={
            "prescription": "Medical/Prescriptions",
            "lab_result": "Medical/Lab_Results",
            "medical_bill": "Medical/Bills",
        },
        policies=[
            {
                "type": "keyword",
                "expression": "insurance claim",
                "target_path": "Medical/Insurance_Claims",
                "priority": 80,
                "halting": False,
            },
        ],
        notes={
            "prescription": "Pharmacy and medication records",
            "lab_result": "Diagnostic laboratory results",
            "medical_bill": "Clinic and hospital billing statements",
            "insurance claim": "Health insurance EOBs and claims",
        },
        recommended_presets=["documents"],
    ),
    StarterTemplatePack(
        id="legal_contracts",
        title="Legal & Contracts",
        description="Sort legal agreements, contracts, NDAs, leases, and court filings.",
        icon="⚖️",
        keyword_rules={
            "contract": "Legal/Contracts",
            "nda": "Legal/NDAs",
            "lease": "Legal/Leases",
        },
        policies=[
            {
                "type": "keyword",
                "expression": "confidential agreement",
                "target_path": "Legal/Confidential",
                "priority": 95,
                "halting": False,
            },
        ],
        notes={
            "contract": "Signed service and vendor contracts",
            "nda": "Non-disclosure agreements",
            "lease": "Property and equipment leases",
            "confidential agreement": "Restricted legal agreements",
        },
        recommended_presets=["documents"],
    ),
    StarterTemplatePack(
        id="personal_admin",
        title="Personal Admin & Utilities",
        description="Organize utility bills, passports, warranties, and vehicle registrations.",
        icon="📑",
        keyword_rules={
            "utility": "Personal/Utilities",
            "passport": "Personal/Identity",
            "warranty": "Personal/Warranties",
        },
        policies=[
            {
                "type": "keyword",
                "expression": "registration",
                "target_path": "Personal/Vehicles",
                "priority": 70,
                "halting": False,
            },
        ],
        notes={
            "utility": "Electric, water, and internet bills",
            "passport": "Identity and travel credentials",
            "warranty": "Appliance and device warranties",
            "registration": "Vehicle registration renewals",
        },
        recommended_presets=["documents"],
    ),
    StarterTemplatePack(
        id="work_projects",
        title="Work & Projects",
        description="Route project plans, meeting notes, specifications, and quarterly reports.",
        icon="💼",
        keyword_rules={
            "project_plan": "Work/Projects",
            "meeting_notes": "Work/Meetings",
            "specification": "Work/Specs",
        },
        policies=[
            {
                "type": "keyword",
                "expression": "quarterly report",
                "target_path": "Work/Reports",
                "priority": 75,
                "halting": False,
            },
        ],
        notes={
            "project_plan": "Roadmaps and project schedules",
            "meeting_notes": "Team meeting minutes and action items",
            "specification": "Product and technical specifications",
            "quarterly report": "Quarterly business review reports",
        },
        recommended_presets=["documents"],
    ),
    StarterTemplatePack(
        id="office_hr",
        title="Office & HR Records",
        description="Organize resumes, performance reviews, and employee handbooks.",
        icon="👥",
        keyword_rules={
            "resume": "HR/Resumes",
            "performance_review": "HR/Reviews",
        },
        policies=[
            {
                "type": "keyword",
                "expression": "employee handbook",
                "target_path": "HR/Handbooks",
                "priority": 65,
                "halting": False,
            },
        ],
        notes={
            "resume": "Candidate CVs and resumes",
            "performance_review": "Annual performance evaluations",
            "employee handbook": "Company onboarding and policy guides",
        },
        recommended_presets=["documents"],
    ),
]


def get_starter_templates() -> list[StarterTemplatePack]:
    """Return list of built-in starter rule template packs."""
    return list(BUILTIN_STARTER_TEMPLATES)


def get_starter_template_by_id(pack_id: str) -> StarterTemplatePack | None:
    """Find a starter template pack by unique ID."""
    for pack in BUILTIN_STARTER_TEMPLATES:
        if pack.id == pack_id:
            return pack
    return None


def get_recommended_starter_pack_ids(preset: str) -> list[str]:
    """Return starter template pack IDs recommended for a workspace preset (e.g. 'downloads', 'demo')."""
    preset_low = str(preset or "").strip().lower()
    if not preset_low:
        return []
    if preset_low == "demo":
        return [pack.id for pack in BUILTIN_STARTER_TEMPLATES]
    return [
        pack.id
        for pack in BUILTIN_STARTER_TEMPLATES
        if preset_low in {p.lower() for p in pack.recommended_presets}
    ]


def build_starter_template_import_result(pack_ids: list[str]) -> ImportResult:
    """Convert selected starter template packs into an ``ImportResult`` for preview or merging."""
    merged_keywords: dict[str, str] = {}
    seen_kw_lower: set[str] = set()
    merged_policies: list[dict[str, Any]] = []
    merged_ext_categories: dict[str, Any] = {}

    for pack_id in pack_ids:
        pack = get_starter_template_by_id(pack_id)
        if not pack:
            continue

        for kw, target_path in pack.keyword_rules.items():
            kw_low = kw.lower()
            if kw_low not in seen_kw_lower:
                seen_kw_lower.add(kw_low)
                merged_keywords[kw] = target_path

        for policy in pack.policies:
            if _find_matching_policy_index(merged_policies, policy) is None:
                merged_policies.append(copy.deepcopy(dict(policy)))

        for cat_key, ext_val in pack.extension_categories.items():
            if cat_key not in merged_ext_categories:
                merged_ext_categories[cat_key] = copy.deepcopy(ext_val)
            elif isinstance(merged_ext_categories[cat_key], list) and isinstance(
                ext_val, (list, tuple, set)
            ):
                existing_list = list(merged_ext_categories[cat_key])
                for item in ext_val:
                    if item not in existing_list:
                        existing_list.append(item)
                merged_ext_categories[cat_key] = existing_list

    return ImportResult(
        keyword_rules=merged_keywords,
        policies=merged_policies,
        extension_categories=merged_ext_categories,
        source_format="Starter Templates",
    )


def analyze_starter_template_conflicts(
    settings: Any,
    pack_ids: list[str],
    *,
    folder: str | Path | None = None,
) -> list[RuleConflict]:
    """Analyze conflicts between selected starter packs and active/staged rules in scope."""
    from app.core.rule_scopes import resolve_scoped_settings

    target_settings = (
        resolve_scoped_settings(settings, folder, fallback_to_global=True)
        if folder is not None
        else settings
    )
    import_res = build_starter_template_import_result(pack_ids)
    return RuleConflictAnalyzer.analyze(import_res, target_settings)


def _pack_extension_category_installed(
    cat_key: str, want_exts: Any, existing_ext_map: dict[str, Any]
) -> bool:
    """Return True if *cat_key*'s extensions from a starter pack are present in *existing_ext_map*."""
    if not isinstance(existing_ext_map, dict) or not existing_ext_map:
        return False
    if isinstance(want_exts, str):
        return existing_ext_map.get(cat_key) == want_exts
    if not isinstance(want_exts, (list, tuple, set)):
        return cat_key in existing_ext_map

    want_norm = {
        str(e).strip().lower().lstrip(".") for e in want_exts if str(e).strip()
    }
    if not want_norm:
        return cat_key in existing_ext_map

    existing_entry = existing_ext_map.get(cat_key)
    if isinstance(existing_entry, (list, tuple, set)):
        have_norm = {str(e).strip().lower().lstrip(".") for e in existing_entry}
        if want_norm.issubset(have_norm):
            return True

    covered: set[str] = set()
    for ex_key, ex_val in existing_ext_map.items():
        if isinstance(ex_val, str):
            covered.add(str(ex_key).strip().lower().lstrip("."))
        elif isinstance(ex_val, (list, tuple, set)):
            covered.update(str(e).strip().lower().lstrip(".") for e in ex_val)
    return want_norm.issubset(covered)


def get_starter_template_status(
    pack_or_id: StarterTemplatePack | str,
    settings: Any,
    *,
    folder: str | Path | None = None,
    fallback_to_global: bool = True,
) -> str:
    """Classify a starter template pack's installation state as ``none``, ``staged``, ``partial``, or ``active``."""
    from app.core.rule_scopes import resolve_scoped_settings

    pack = (
        pack_or_id
        if isinstance(pack_or_id, StarterTemplatePack)
        else get_starter_template_by_id(str(pack_or_id))
    )
    if pack is None or settings is None:
        return "none"

    target_settings = (
        resolve_scoped_settings(settings, folder, fallback_to_global=fallback_to_global)
        if folder is not None
        else settings
    )

    active_kw = {
        str(k).strip().lower()
        for k in (getattr(target_settings, "KEYWORD_RULES", {}) or {}).keys()
    }
    disabled_kw = {
        str(k).strip().lower()
        for k in (getattr(target_settings, "DISABLED_KEYWORD_RULES", {}) or {}).keys()
    }
    existing_policies = list(getattr(target_settings, "POLICIES", []) or [])
    existing_ext = dict(getattr(target_settings, "EXTENSION_CATEGORIES", {}) or {})
    disabled_ext = dict(
        getattr(target_settings, "DISABLED_EXTENSION_CATEGORIES", {}) or {}
    )

    total_rules = (
        len(pack.keyword_rules) + len(pack.policies) + len(pack.extension_categories)
    )
    active_count = 0
    staged_count = 0

    for kw in pack.keyword_rules:
        kw_low = kw.strip().lower()
        if kw_low in active_kw:
            active_count += 1
        elif kw_low in disabled_kw:
            staged_count += 1

    for pol in pack.policies:
        idx = _find_matching_policy_index(existing_policies, pol, match_signature=False)
        if idx is not None:
            if bool(existing_policies[idx].get("enabled", True)):
                active_count += 1
            else:
                staged_count += 1

    for cat_key, want_exts in pack.extension_categories.items():
        if _pack_extension_category_installed(cat_key, want_exts, existing_ext):
            active_count += 1
        elif _pack_extension_category_installed(cat_key, want_exts, disabled_ext):
            staged_count += 1

    if total_rules == 0 or (active_count == 0 and staged_count == 0):
        return "none"
    if active_count == total_rules:
        return "active"
    if staged_count == total_rules:
        return "staged"
    return "partial"


def get_starter_template_statuses(
    settings: Any,
    *,
    folder: str | Path | None = None,
    fallback_to_global: bool = True,
) -> dict[str, str]:
    """Return ``{pack_id: status}`` across all built-in starter template packs."""
    from app.core.rule_scopes import resolve_scoped_settings

    target_settings = (
        resolve_scoped_settings(settings, folder, fallback_to_global=fallback_to_global)
        if folder is not None and settings is not None
        else settings
    )
    return {
        pack.id: get_starter_template_status(pack, target_settings)
        for pack in BUILTIN_STARTER_TEMPLATES
    }


def build_starter_template_preview_rows(
    pack_ids: list[str],
    settings: Any | None = None,
    *,
    folder: str | Path | None = None,
    stage_disabled: bool = True,
) -> list[dict[str, str]]:
    """Build normalized rule inspector preview rows for selected starter template packs."""
    from app.core.rule_scopes import resolve_scoped_settings

    target_settings = (
        resolve_scoped_settings(settings, folder, fallback_to_global=True)
        if folder is not None and settings is not None
        else settings
    )

    active_kw: dict[str, str] = {}
    disabled_kw: dict[str, str] = {}
    existing_policies: list[dict[str, Any]] = []
    existing_ext: dict[str, Any] = {}
    disabled_ext: dict[str, Any] = {}
    conflict_lookup: dict[tuple[str, str], RuleConflict] = {}

    if target_settings is not None:
        active_kw = {
            str(k).strip().lower(): str(v)
            for k, v in (getattr(target_settings, "KEYWORD_RULES", {}) or {}).items()
        }
        disabled_kw = {
            str(k).strip().lower(): str(v)
            for k, v in (
                getattr(target_settings, "DISABLED_KEYWORD_RULES", {}) or {}
            ).items()
        }
        existing_policies = list(getattr(target_settings, "POLICIES", []) or [])
        existing_ext = dict(getattr(target_settings, "EXTENSION_CATEGORIES", {}) or {})
        disabled_ext = dict(
            getattr(target_settings, "DISABLED_EXTENSION_CATEGORIES", {}) or {}
        )
        import_res = build_starter_template_import_result(pack_ids)
        for conflict in RuleConflictAnalyzer.analyze(import_res, target_settings):
            conflict_lookup[(conflict.rule_type, conflict.identifier.lower())] = (
                conflict
            )

    planned_state = "Stage Disabled" if stage_disabled else "Enable Active"
    rows: list[dict[str, str]] = []

    for pack_id in pack_ids:
        pack = get_starter_template_by_id(pack_id)
        if pack is None:
            continue

        for kw, target_folder in pack.keyword_rules.items():
            kw_low = kw.strip().lower()
            conflict = conflict_lookup.get(("keyword", kw_low))
            if conflict is not None:
                status = f"Conflict ({conflict.existing_target})"
            elif kw_low in active_kw:
                status = "Active"
            elif kw_low in disabled_kw:
                status = "Staged"
            else:
                status = planned_state
            rows.append(
                {
                    "pack_id": pack.id,
                    "pack_title": pack.title,
                    "pattern": kw,
                    "kind": "Keyword",
                    "target_folder": target_folder,
                    "note": pack.notes.get(kw, pack.description),
                    "status": status,
                }
            )

        for pol in pack.policies:
            expr = str(pol.get("expression", "")).strip()
            p_type = str(pol.get("type", "keyword")).strip().lower()
            target_folder = str(pol.get("target_path", "")).strip()
            kind_label = (
                "Policy (glob)" if p_type == "pattern" else f"Policy ({p_type})"
            )
            pol_idx = _find_matching_policy_index(
                existing_policies, pol, match_signature=False
            )
            pol_conflict = None
            for (c_type, c_ident), c_obj in conflict_lookup.items():
                if c_type == "policy" and expr.lower() in c_ident:
                    pol_conflict = c_obj
                    break
            if pol_conflict is not None:
                status = f"Conflict ({pol_conflict.existing_target})"
            elif pol_idx is not None:
                status = (
                    "Active"
                    if bool(existing_policies[pol_idx].get("enabled", True))
                    else "Staged"
                )
            else:
                status = planned_state
            rows.append(
                {
                    "pack_id": pack.id,
                    "pack_title": pack.title,
                    "pattern": expr,
                    "kind": kind_label,
                    "target_folder": target_folder,
                    "note": pack.notes.get(expr, pack.description),
                    "status": status,
                }
            )

        for cat_folder, ext_val in pack.extension_categories.items():
            if isinstance(ext_val, (list, tuple, set)):
                pattern_str = ", ".join(str(e) for e in ext_val)
            else:
                pattern_str = str(ext_val)
            is_active = _pack_extension_category_installed(
                cat_folder, ext_val, existing_ext
            )
            is_staged = (not is_active) and _pack_extension_category_installed(
                cat_folder, ext_val, disabled_ext
            )
            if is_active:
                ext_status = "Active"
            elif is_staged:
                ext_status = "Staged"
            else:
                ext_status = planned_state
            rows.append(
                {
                    "pack_id": pack.id,
                    "pack_title": pack.title,
                    "pattern": pattern_str,
                    "kind": "Extension",
                    "target_folder": cat_folder,
                    "note": pack.notes.get(cat_folder, pack.description),
                    "status": ext_status,
                }
            )

    return rows


def apply_starter_templates(
    settings: Any,
    pack_ids: list[str],
    *,
    folder: str | Path | None = None,
    stage_disabled: bool = False,
    default_strategy: str = "keep_existing",
    resolutions: dict[str, str] | None = None,
    persist: bool = True,
) -> tuple[dict[str, str], list[dict[str, Any]]]:
    """Merge selected starter template packs into settings via ``ImportResult`` without overwriting custom rules.

    Args:
        settings: Application settings object (`AppSettings` or `ScopedSettingsView`).
        pack_ids: List of template pack IDs to apply.
        folder: Optional target workspace folder path to scope starter templates to.
        stage_disabled: When True, stage newly added keywords in ``DISABLED_KEYWORD_RULES``
            and newly added policies with ``enabled=False``.
        default_strategy: Bulk conflict resolution strategy (defaults to ``'keep_existing'``).
        resolutions: Optional per-rule conflict resolution overrides.
        persist: When True (default), save changes to ``settings.json``. When False,
            merge starter templates into the in-memory settings object only without
            writing ``settings.json``.

    Returns
    -------
        Tuple of updated (KEYWORD_RULES dict, POLICIES list).
    """
    from app.core.rule_scopes import resolve_scoped_settings

    target_settings = (
        resolve_scoped_settings(settings, folder, fallback_to_global=True)
        if folder is not None
        else settings
    )
    import_res = build_starter_template_import_result(pack_ids)
    new_keywords, new_policies = import_res.merge_into_settings(
        target_settings,
        resolutions=resolutions,
        default_strategy=default_strategy,
        import_disabled=stage_disabled,
        force_enable=not stage_disabled,
        persist=persist,
    )

    if persist and hasattr(target_settings, "_save"):
        target_settings._save()

    return new_keywords, new_policies


_BARE_EXT_PATTERN_RE = re.compile(r"^(?:\*\.|\.)([A-Za-z0-9]{1,16})$")
_CATCHALL_WILDCARDS = frozenset({"*", "*.*", "**", "**/*"})
_DROPIT_METADATA_POLICY_TYPES = frozenset(
    {"size", "age", "modified_date", "created_date", "exif_date"}
)
_DROPIT_UNSUPPORTED_CONDITION_FIELDS = frozenset({"content", "path"})


@dataclass(frozen=True)
class SkippedExportRule:
    """Description of a rule omitted during fail-closed export planning."""

    rule_type: str
    label: str
    reason: str

    def to_dict(self) -> dict[str, str]:
        """Serialize skipped rule details for CLI JSON output."""
        return {
            "rule_type": self.rule_type,
            "label": self.label,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class RuleExportPlan:
    """Preflight summary of rules that will be written or skipped for a target format."""

    target_format: str
    keyword_count: int = 0
    learned_count: int = 0
    extension_count: int = 0
    policy_count: int = 0
    disabled_keyword_count: int = 0
    disabled_learned_count: int = 0
    disabled_extension_count: int = 0
    folder_scope_count: int = 0
    written_count: int = 0
    skipped_rules: list[SkippedExportRule] = field(default_factory=list)

    @property
    def skipped_count(self) -> int:
        """Return total number of skipped rules."""
        return len(self.skipped_rules)


@dataclass(frozen=True)
class _ExportPolicyEntry:
    """Normalized policy fields prepared for Hazel and DropIt export."""

    index: int
    policy_type: str
    action: str
    expression: str
    target_path: str
    rename_pattern: str
    enabled: bool
    is_unarchive: bool
    is_trash: bool
    match_mode: str
    has_explicit_match_mode: bool
    negate: bool
    regex: bool
    case_sensitive: bool
    conditions: list[dict[str, Any]] | None
    priority: int = 75
    halting: bool = False


def _normalize_export_format(target_format: str) -> str:
    """Normalize a requested export format string to canonical form."""
    fmt_clean = str(target_format).strip().lower().replace(" ", "_").replace(".", "")
    if "sortify" in fmt_clean or fmt_clean in ("json", "sortify_json"):
        return "sortify_json"
    if "hazel" in fmt_clean or fmt_clean in ("hazelrules",):
        return "hazel"
    if "dropit" in fmt_clean or fmt_clean in ("ini", "dropit_ini"):
        return "dropit_ini"
    raise ValueError(
        f"Unsupported export format '{target_format}'. Supported formats: 'sortify_json', 'hazel', 'dropit_ini'."
    )


def _is_bare_extension_pattern(expr: str) -> bool:
    """Return True only when ``expr`` represents a bare file extension like ``*.pdf`` or ``.pdf``."""
    return bool(_BARE_EXT_PATTERN_RE.fullmatch(str(expr or "").strip()))


def _extract_bare_extension(expr: str) -> str:
    """Extract the alphanumeric extension stem from a bare extension pattern."""
    match = _BARE_EXT_PATTERN_RE.fullmatch(str(expr or "").strip())
    return match.group(1).lower() if match else ""


def _iter_export_keywords(keyword_rules: dict[str, str]) -> Iterator[tuple[str, str]]:
    """Yield stripped ``(keyword, target_dir)`` pairs for external export."""
    for kw, target_dir in keyword_rules.items():
        kw_clean = str(kw).strip()
        target_clean = str(target_dir).strip()
        if kw_clean and target_clean:
            yield kw_clean, target_clean


def _iter_export_extension_groups(
    extension_categories: dict[str, Any],
) -> Iterator[tuple[str, list[str]]]:
    """Yield normalized ``(target_folder, [bare_ext, ...])`` groups for external export.

    Supports both ``{"Category/Folder": [".pdf", ".docx"]}`` and ``{".xyz": "Category/Folder"}``
    mappings used in Sortify settings.
    """
    grouped: dict[str, list[str]] = {}
    for raw_key, raw_val in (extension_categories or {}).items():
        key_clean = str(raw_key).strip()
        if not key_clean:
            continue
        if isinstance(raw_val, list):
            exts = [
                ext_clean
                for item in raw_val
                if (ext_clean := str(item).strip().lstrip("*.").lstrip(".").lower())
            ]
            if exts:
                bucket = grouped.setdefault(key_clean, [])
                for ext_clean in exts:
                    if ext_clean not in bucket:
                        bucket.append(ext_clean)
        elif isinstance(raw_val, str):
            target_clean = raw_val.strip()
            ext_clean = key_clean.lstrip("*.").lstrip(".").lower()
            if target_clean and ext_clean:
                bucket = grouped.setdefault(target_clean, [])
                if ext_clean not in bucket:
                    bucket.append(ext_clean)

    for target_folder, exts in grouped.items():
        if target_folder and exts:
            yield target_folder, exts


def _conditions_use_fields(
    conditions: list[dict[str, Any]] | None, forbidden_fields: frozenset[str]
) -> bool:
    """Return True if any leaf in a compound condition tree references ``forbidden_fields``."""
    if not conditions:
        return False
    for node in conditions:
        if not isinstance(node, dict):
            continue
        sub = node.get("conditions")
        if isinstance(sub, list):
            if _conditions_use_fields(sub, forbidden_fields):
                return True
            continue
        if str(node.get("field", "name")).strip().lower() in forbidden_fields:
            return True
    return False


def _format_skipped_policy_label(entry: _ExportPolicyEntry) -> str:
    """Format a concise human-readable label for a skipped policy."""
    dest_label = "OS Trash" if entry.is_trash else (entry.target_path or "(no target)")
    expr_label = entry.expression or "*"
    type_labels = {
        "duplicate": "Duplicate disposal",
        "size": "Size filter",
        "age": "Age filter",
        "modified_date": "Modified date filter",
        "created_date": "Created date filter",
        "exif_date": "EXIF date filter",
        "content": "Content filter",
        "pattern": "Pattern filter",
        "keyword": "Keyword policy",
        "compliance": "Compliance policy",
        "unarchive": "Unarchive policy",
    }
    prefix = type_labels.get(
        entry.policy_type, f"{entry.policy_type.capitalize()} policy"
    )
    return f"{prefix} ({expr_label} -> {dest_label})"


def _dropit_policy_skip_reason(entry: _ExportPolicyEntry, rules_val: str) -> str | None:
    """Return a fail-closed skip reason when a policy cannot be safely represented in DropIt INI."""
    if not entry.enabled:
        return "Disabled rule omitted in DropIt INI"
    if entry.policy_type == "duplicate":
        return "DropIt INI has no byte-duplicate check"
    if entry.policy_type in _DROPIT_METADATA_POLICY_TYPES or _conditions_use_fields(
        entry.conditions, _DROPIT_METADATA_POLICY_TYPES
    ):
        return "DropIt INI masks only match filenames"
    if entry.policy_type == "content" or _conditions_use_fields(
        entry.conditions, _DROPIT_UNSUPPORTED_CONDITION_FIELDS
    ):
        return "DropIt INI cannot evaluate content or path filters"
    if entry.is_trash and str(rules_val or "").strip() in _CATCHALL_WILDCARDS:
        return "Refused to emit wildcard Delete rule in DropIt INI"
    return None


def _iter_export_policies(
    policies: list[dict[str, Any]],
) -> Iterator[_ExportPolicyEntry]:
    """Yield normalized exportable policy entries with non-empty expressions or conditions."""
    for idx, pol in enumerate(policies):
        p_type = str(pol.get("type", "keyword")).strip().lower()
        p_action = str(pol.get("action", "") or "").strip().lower()
        p_expr = str(pol.get("expression", "")).strip()
        p_target = str(pol.get("target_path", "")).strip()
        raw_conds = pol.get("conditions")
        conds = (
            raw_conds if (isinstance(raw_conds, list) and len(raw_conds) > 0) else None
        )
        if not p_expr and p_type == "duplicate":
            p_expr = "*"
        if not p_expr and conds is None:
            continue
        raw_prio = pol.get("priority", 75)
        try:
            prio_int = int(raw_prio) if raw_prio is not None else 75
        except (TypeError, ValueError):
            prio_int = 75
        yield _ExportPolicyEntry(
            index=idx,
            policy_type=p_type,
            action=p_action,
            expression=p_expr,
            target_path=p_target,
            rename_pattern=str(pol.get("rename_pattern", "") or "").strip(),
            enabled=bool(pol.get("enabled", True)),
            is_unarchive=(p_action == "unarchive" or p_type == "unarchive"),
            is_trash=(p_action == "trash" or (p_type == "duplicate" and not p_target)),
            match_mode=str(pol.get("match_mode", "all") or "all").strip().lower(),
            has_explicit_match_mode=("match_mode" in pol),
            negate=bool(pol.get("negate", False)),
            regex=bool(pol.get("regex", False)),
            case_sensitive=bool(pol.get("case_sensitive", False)),
            conditions=conds,
            priority=prio_int,
            halting=bool(pol.get("halting", False)),
        )


def _build_hazel_policy_condition(
    p_type: str, p_expr: str, *, regex: bool = False
) -> tuple[str, str, str]:
    """Map a Sortify policy type and expression to Hazel ``(target, operator, value)``."""
    if regex:
        return "Name", "matches regex", p_expr
    if p_type == "pattern":
        if _is_bare_extension_pattern(p_expr):
            return "Extension", "is", _extract_bare_extension(p_expr)
        return "Name", "matches", p_expr
    if p_type == "duplicate":
        return "Duplicate", "is", ("true" if p_expr in ("*", "") else p_expr)
    if p_type in ("size", "age", "modified_date", "created_date", "exif_date"):
        target_map = {
            "size": "Size",
            "age": "Age",
            "modified_date": "DateModified",
            "created_date": "DateCreated",
            "exif_date": "EXIFDate",
        }
        cond_target = target_map[p_type]
        expr_lower = p_expr.lower()
        if expr_lower.startswith("older than "):
            return cond_target, "older than", p_expr[len("older than ") :].strip()
        if expr_lower.startswith("in the last "):
            return cond_target, "in the last", p_expr[len("in the last ") :].strip()
        if p_expr.startswith((">=", "<=", "==")):
            cond_op = "=" if p_expr[:2] == "==" else p_expr[:2]
            return cond_target, cond_op, p_expr[2:].strip()
        if p_expr.startswith((">", "<", "=")):
            return cond_target, p_expr[:1], p_expr[1:].strip()
        return cond_target, "is", p_expr
    if p_type in ("keyword", "compliance"):
        return "Any", "contains", p_expr
    return "Any", "contains", p_expr


def _format_dropit_clause_mask(field_name: str, operator: str, value: str) -> str:
    """Format a leaf condition clause into a DropIt mask string."""
    if field_name == "extension":
        return f"*.{value.lstrip('.')}"
    if operator == "contains" and "*" not in value:
        return f"*{value}*"
    return value


def _format_dropit_compound_rules(entry: _ExportPolicyEntry) -> tuple[str, bool]:
    """Translate compound policy conditions into DropIt ``(rules_val, needs_structured_meta)``."""
    raw_conds = entry.conditions
    if not raw_conds:
        return entry.expression, False

    pos_masks: list[str] = []
    exc_masks: list[str] = []
    can_express_as_dropit_slash = entry.match_mode == "all" and not entry.negate

    for cond in raw_conds:
        if not isinstance(cond, dict):
            continue
        sub_conds = cond.get("conditions")
        if isinstance(sub_conds, list):
            if (
                cond.get("match_mode") == "any"
                and not cond.get("negate")
                and not pos_masks
            ):
                for sc in sub_conds:
                    if (
                        isinstance(sc, dict)
                        and sc.get("field") in ("name", "extension")
                        and sc.get("operator") in ("glob", "equals", "contains")
                        and not sc.get("negate")
                        and not sc.get("case_sensitive")
                    ):
                        pos_masks.append(
                            _format_dropit_clause_mask(
                                str(sc.get("field", "name")),
                                str(sc.get("operator", "contains")),
                                str(sc.get("value", "")),
                            )
                        )
                    else:
                        can_express_as_dropit_slash = False
            else:
                can_express_as_dropit_slash = False
            continue

        c_fld = str(cond.get("field", "name")).lower()
        c_op = str(cond.get("operator", "contains")).lower()
        c_val = str(cond.get("value", ""))
        if (
            c_fld in ("name", "extension")
            and c_op in ("glob", "equals", "contains")
            and not cond.get("case_sensitive")
            and "/" not in c_val
            and ";" not in c_val
        ):
            mask_repr = _format_dropit_clause_mask(c_fld, c_op, c_val)
            if c_op == "equals" and c_fld == "name":
                can_express_as_dropit_slash = False
            if cond.get("negate"):
                exc_masks.append(mask_repr)
            else:
                pos_masks.append(mask_repr)
        else:
            can_express_as_dropit_slash = False

    if can_express_as_dropit_slash and pos_masks and exc_masks:
        if len(pos_masks) == 1:
            return f"{pos_masks[0]}/{';'.join(exc_masks)}", False
        return f"{';'.join(pos_masks)}/{';'.join(exc_masks)}", False

    if pos_masks and exc_masks:
        return f"{';'.join(pos_masks)}/{';'.join(exc_masks)}", True
    if pos_masks:
        return ";".join(pos_masks), True
    return entry.expression, True


def _build_export_bundle(
    settings: Any,
    target_format: str,
    *,
    folder: str | Path | None = None,
) -> tuple[RuleExportPlan, Any]:
    """Build both the preflight ``RuleExportPlan`` and serialized payload for ``target_format``."""
    from app.core.rule_scopes import resolve_scoped_settings

    resolved_fmt = _normalize_export_format(target_format)

    if resolved_fmt == "sortify_json":
        if folder is not None and str(folder).strip():
            eff_source = resolve_scoped_settings(
                settings, folder, fallback_to_global=False
            )
            exported_scopes: dict[str, dict[str, Any]] = {}
        else:
            eff_source = getattr(settings, "root_settings", settings)
            raw_scopes = getattr(eff_source, "FOLDER_RULE_SCOPES", {}) or {}
            exported_scopes = (
                copy.deepcopy(dict(raw_scopes)) if isinstance(raw_scopes, dict) else {}
            )

        keyword_rules = dict(getattr(eff_source, "KEYWORD_RULES", {}) or {})
        disabled_keyword_rules = dict(
            getattr(eff_source, "DISABLED_KEYWORD_RULES", {}) or {}
        )
        learned_rules = dict(getattr(eff_source, "LEARNED_RULES", {}) or {})
        disabled_learned_rules = dict(
            getattr(eff_source, "DISABLED_LEARNED_RULES", {}) or {}
        )
        raw_ext_cats = getattr(eff_source, "EXTENSION_CATEGORIES", {}) or {}
        extension_categories = (
            copy.deepcopy(dict(raw_ext_cats)) if isinstance(raw_ext_cats, dict) else {}
        )
        raw_dis_ext_cats = (
            getattr(eff_source, "DISABLED_EXTENSION_CATEGORIES", {}) or {}
        )
        disabled_extension_categories = (
            copy.deepcopy(dict(raw_dis_ext_cats))
            if isinstance(raw_dis_ext_cats, dict)
            else {}
        )
        policies = [
            copy.deepcopy(dict(p)) for p in (getattr(eff_source, "POLICIES", []) or [])
        ]

        payload: dict[str, Any] = {
            "format": "sortify",
            "version": 2,
            "KEYWORD_RULES": keyword_rules,
            "DISABLED_KEYWORD_RULES": disabled_keyword_rules,
            "LEARNED_RULES": learned_rules,
            "DISABLED_LEARNED_RULES": disabled_learned_rules,
            "EXTENSION_CATEGORIES": extension_categories,
            "DISABLED_EXTENSION_CATEGORIES": disabled_extension_categories,
            "POLICIES": policies,
            "FOLDER_RULE_SCOPES": exported_scopes,
        }
        written_total = (
            len(keyword_rules)
            + len(learned_rules)
            + len(extension_categories)
            + len(policies)
            + len(disabled_keyword_rules)
            + len(disabled_learned_rules)
            + len(disabled_extension_categories)
        )
        plan = RuleExportPlan(
            target_format="sortify_json",
            keyword_count=len(keyword_rules),
            learned_count=len(learned_rules),
            extension_count=len(extension_categories),
            policy_count=len(policies),
            disabled_keyword_count=len(disabled_keyword_rules),
            disabled_learned_count=len(disabled_learned_rules),
            disabled_extension_count=len(disabled_extension_categories),
            folder_scope_count=len(exported_scopes),
            written_count=written_total,
            skipped_rules=[],
        )
        return plan, payload

    # Non-destructive: extract rules without mutating settings
    ext_source = (
        resolve_scoped_settings(settings, folder, fallback_to_global=True)
        if folder is not None and str(folder).strip()
        else settings
    )
    keyword_rules = dict(getattr(ext_source, "KEYWORD_RULES", {}) or {})
    learned_rules = dict(getattr(ext_source, "LEARNED_RULES", {}) or {})
    raw_ext_cats = getattr(ext_source, "EXTENSION_CATEGORIES", {}) or {}
    extension_categories = (
        copy.deepcopy(dict(raw_ext_cats)) if isinstance(raw_ext_cats, dict) else {}
    )
    policies = [
        copy.deepcopy(dict(p)) for p in (getattr(ext_source, "POLICIES", []) or [])
    ]

    if resolved_fmt == "hazel":
        hazel_field_map = {
            "name": "Name",
            "extension": "Extension",
            "content": "Contents",
            "path": "Full Path",
            "any_text": "Any",
        }
        hazel_op_map = {
            "contains": "contains",
            "equals": "is",
            "starts_with": "starts with",
            "ends_with": "ends with",
            "glob": "matches",
            "regex": "matches regex",
        }

        def _serialize_hazel_node(
            node: dict[str, Any], default_case: bool = False
        ) -> tuple[dict[str, Any] | None, str | None]:
            if isinstance(node.get("conditions"), list):
                grp_mode = str(node.get("match_mode", "all") or "all").lower()
                child_nodes: list[dict[str, Any]] = []
                for child in node["conditions"]:
                    if not isinstance(child, dict):
                        continue
                    serialized_child, child_err = _serialize_hazel_node(
                        child, default_case
                    )
                    if child_err is not None or serialized_child is None:
                        return None, child_err
                    child_nodes.append(serialized_child)
                grp_dict: dict[str, Any] = {
                    "NSRuleConditionMode": grp_mode,
                    "ConditionMode": grp_mode,
                    "NSRuleConditions": child_nodes,
                }
                if node.get("negate"):
                    grp_dict["negated"] = True
                    grp_dict["NSRuleConditionNegated"] = True
                return grp_dict, None

            fld = str(node.get("field", "name")).strip().lower()
            op = str(node.get("operator", "contains")).strip().lower()
            val = str(node.get("value", ""))

            if fld in _DROPIT_METADATA_POLICY_TYPES:
                hz_target, hz_op, hz_val = _build_hazel_policy_condition(
                    fld, val.strip()
                )
                if not hz_val:
                    return (
                        None,
                        f"Hazel export cannot serialize empty metadata condition on '{fld}'",
                    )
                if node.get("negate") and (
                    fld == "size" or "in the last" not in hz_op.lower()
                ):
                    return (
                        None,
                        f"Hazel export does not support negated metadata condition on '{fld}'",
                    )
                meta_entry: dict[str, Any] = {
                    "target": hz_target,
                    "operator": hz_op,
                    "value": hz_val,
                    "NSRuleConditionTarget": hz_target,
                    "NSRuleConditionOperator": hz_op,
                    "NSRuleConditionValue": hz_val,
                }
                if node.get("negate"):
                    meta_entry["negated"] = True
                    meta_entry["NSRuleConditionNegated"] = True
                return meta_entry, None

            if fld not in hazel_field_map:
                return (
                    None,
                    f"Hazel export does not support compound condition field '{fld}'",
                )
            if op not in hazel_op_map:
                return (
                    None,
                    f"Hazel export does not support compound condition operator '{op}'",
                )
            hz_target = hazel_field_map[fld]
            hz_op = hazel_op_map[op]
            cond_entry: dict[str, Any] = {
                "target": hz_target,
                "operator": hz_op,
                "value": val,
                "NSRuleConditionTarget": hz_target,
                "NSRuleConditionOperator": hz_op,
                "NSRuleConditionValue": val,
            }
            if node.get("negate"):
                cond_entry["negated"] = True
                cond_entry["NSRuleConditionNegated"] = True
            if op == "regex":
                cond_entry["regex"] = True
                cond_entry["NSRuleConditionRegex"] = True
            if node.get("case_sensitive") or (
                default_case and "case_sensitive" not in node
            ):
                cond_entry["caseSensitive"] = True
                cond_entry["NSRuleConditionCaseSensitive"] = True
            return cond_entry, None

        rules_list: list[dict[str, Any]] = []
        kw_written = 0
        for kw_clean, target_clean in _iter_export_keywords(keyword_rules):
            rules_list.append(
                {
                    "NSRuleName": f"Rule: {kw_clean}",
                    "NSRuleIsEnabled": True,
                    "SortifyRuleKind": "keyword",
                    "NSRuleConditions": [
                        {
                            "target": "Any",
                            "operator": "contains",
                            "value": kw_clean,
                            "NSRuleConditionTarget": "Any",
                            "NSRuleConditionOperator": "contains",
                            "NSRuleConditionValue": kw_clean,
                        }
                    ],
                    "NSRuleActions": [
                        {
                            "NSRuleActionType": "NSRuleActionMove",
                            "DestinationPath": target_clean,
                        }
                    ],
                }
            )
            kw_written += 1

        learned_written = 0
        for pat_clean, target_clean in _iter_export_keywords(learned_rules):
            rules_list.append(
                {
                    "NSRuleName": f"Learned: {pat_clean}",
                    "NSRuleIsEnabled": True,
                    "SortifyRuleKind": "learned",
                    "SortifyPriority": 90,
                    "NSRuleConditions": [
                        {
                            "target": "Any",
                            "operator": "contains",
                            "value": pat_clean,
                            "NSRuleConditionTarget": "Any",
                            "NSRuleConditionOperator": "contains",
                            "NSRuleConditionValue": pat_clean,
                        }
                    ],
                    "NSRuleActions": [
                        {
                            "NSRuleActionType": "NSRuleActionMove",
                            "DestinationPath": target_clean,
                        }
                    ],
                }
            )
            learned_written += 1

        ext_written = 0
        for target_folder, exts in _iter_export_extension_groups(extension_categories):
            ext_conds = [
                {
                    "target": "Extension",
                    "operator": "is",
                    "value": ext_clean,
                    "NSRuleConditionTarget": "Extension",
                    "NSRuleConditionOperator": "is",
                    "NSRuleConditionValue": ext_clean,
                }
                for ext_clean in exts
            ]
            ext_rule: dict[str, Any] = {
                "NSRuleName": f"Extensions: {target_folder}",
                "NSRuleIsEnabled": True,
                "SortifyRuleKind": "extension_category",
                "NSRuleConditions": ext_conds,
                "NSRuleActions": [
                    {
                        "NSRuleActionType": "NSRuleActionMove",
                        "DestinationPath": target_folder,
                    }
                ],
            }
            if len(ext_conds) > 1:
                ext_rule["NSRuleConditionMode"] = "any"
            rules_list.append(ext_rule)
            ext_written += 1

        pol_written = 0
        hazel_skipped_rules: list[SkippedExportRule] = []
        for entry in _iter_export_policies(policies):
            if entry.is_trash:
                hazel_act_type = "NSRuleActionTrash"
            elif entry.is_unarchive:
                hazel_act_type = "NSRuleActionUnarchive"
            else:
                hazel_act_type = "NSRuleActionMove"

            rule_actions: list[dict[str, Any]] = [
                {
                    "NSRuleActionType": hazel_act_type,
                    "DestinationPath": "" if entry.is_trash else entry.target_path,
                }
            ]
            if entry.rename_pattern and not entry.is_trash:
                rule_actions.append(
                    {
                        "NSRuleActionType": "NSRuleActionRename",
                        "RenamePattern": entry.rename_pattern,
                    }
                )

            def _attach_sortify_meta(
                rule_dict: dict[str, Any], pol_entry: _ExportPolicyEntry
            ) -> dict[str, Any]:
                rule_dict["SortifyPriority"] = pol_entry.priority
                rule_dict["SortifyHalting"] = pol_entry.halting
                if pol_entry.action:
                    rule_dict["SortifyAction"] = pol_entry.action
                if pol_entry.policy_type:
                    rule_dict["SortifyPolicyType"] = pol_entry.policy_type
                return rule_dict

            if entry.conditions is not None:
                hz_conds: list[dict[str, Any]] = []
                hazel_skip_reason: str | None = None
                for c in entry.conditions:
                    if not isinstance(c, dict):
                        continue
                    serialized_node, node_err = _serialize_hazel_node(
                        c, default_case=entry.case_sensitive
                    )
                    if node_err is not None or serialized_node is None:
                        hazel_skip_reason = (
                            node_err or "Unsupported compound condition in Hazel export"
                        )
                        break
                    hz_conds.append(serialized_node)
                if hazel_skip_reason is not None:
                    hazel_skipped_rules.append(
                        SkippedExportRule(
                            rule_type="policy",
                            label=_format_skipped_policy_label(entry),
                            reason=hazel_skip_reason,
                        )
                    )
                    continue
                rule_entry: dict[str, Any] = {
                    "NSRuleName": f"Policy {entry.index + 1}: {entry.expression}",
                    "NSRuleIsEnabled": entry.enabled,
                    "NSRuleConditionMode": entry.match_mode,
                    "NSRuleConditions": hz_conds,
                    "NSRuleActions": rule_actions,
                }
                if entry.negate:
                    rule_entry["NSRuleNegated"] = True
                rules_list.append(_attach_sortify_meta(rule_entry, entry))
                pol_written += 1
                continue

            cond_target, cond_op, cond_val = _build_hazel_policy_condition(
                entry.policy_type, entry.expression, regex=entry.regex
            )
            single_cond: dict[str, Any] = {
                "target": cond_target,
                "operator": cond_op,
                "value": cond_val,
                "NSRuleConditionTarget": cond_target,
                "NSRuleConditionOperator": cond_op,
                "NSRuleConditionValue": cond_val,
            }
            if entry.regex:
                single_cond["regex"] = True
                single_cond["NSRuleConditionRegex"] = True
            if entry.case_sensitive:
                single_cond["caseSensitive"] = True
                single_cond["NSRuleConditionCaseSensitive"] = True

            rule_entry = {
                "NSRuleName": f"Policy {entry.index + 1}: {entry.expression}",
                "NSRuleIsEnabled": entry.enabled,
                "NSRuleConditions": [single_cond],
                "NSRuleActions": rule_actions,
            }
            if entry.match_mode in ("all", "any", "none") and (
                entry.has_explicit_match_mode or entry.negate
            ):
                rule_entry["NSRuleConditionMode"] = (
                    "none"
                    if (entry.negate and entry.match_mode != "none")
                    else entry.match_mode
                )
            rules_list.append(_attach_sortify_meta(rule_entry, entry))
            pol_written += 1

        hazel_data = {"Rules": rules_list}
        plan = RuleExportPlan(
            target_format="hazel",
            keyword_count=kw_written,
            learned_count=learned_written,
            extension_count=ext_written,
            policy_count=pol_written,
            written_count=kw_written + learned_written + ext_written + pol_written,
            skipped_rules=hazel_skipped_rules,
        )
        return plan, hazel_data

    # DropIt INI (fail-closed)
    config = configparser.ConfigParser(interpolation=None)
    config.optionxform = lambda optionstr: optionstr  # type: ignore[method-assign]
    config["DropIt"] = {
        "Profile": "Sortify Exported Rules",
        "Version": "8.5",
    }
    assoc_idx = 1
    kw_written = 0
    for kw_clean, target_clean in _iter_export_keywords(keyword_rules):
        sec_name = f"Association_{assoc_idx}"
        config[sec_name] = {
            "Name": kw_clean,
            "Rules": kw_clean,
            "Action": "Move",
            "Destination": target_clean,
            "SortifyRuleKind": "keyword",
        }
        assoc_idx += 1
        kw_written += 1

    learned_written = 0
    for pat_clean, target_clean in _iter_export_keywords(learned_rules):
        sec_name = f"Association_{assoc_idx}"
        config[sec_name] = {
            "Name": pat_clean,
            "Rules": pat_clean,
            "Action": "Move",
            "Destination": target_clean,
            "SortifyRuleKind": "learned",
            "SortifyPriority": "90",
        }
        assoc_idx += 1
        learned_written += 1

    ext_written = 0
    for target_folder, exts in _iter_export_extension_groups(extension_categories):
        sec_name = f"Association_{assoc_idx}"
        config[sec_name] = {
            "Name": target_folder,
            "Rules": ";".join(f"*.{ext_clean}" for ext_clean in exts),
            "Action": "Move",
            "Destination": target_folder,
            "SortifyRuleKind": "extension_category",
        }
        assoc_idx += 1
        ext_written += 1

    pol_written = 0
    skipped_rules: list[SkippedExportRule] = []
    for entry in _iter_export_policies(policies):
        rules_val, needs_structured_meta = _format_dropit_compound_rules(entry)
        skip_reason = _dropit_policy_skip_reason(entry, rules_val)
        if skip_reason is not None:
            skipped_rules.append(
                SkippedExportRule(
                    rule_type="policy",
                    label=_format_skipped_policy_label(entry),
                    reason=skip_reason,
                )
            )
            continue

        if entry.is_trash:
            dropit_act = "Delete"
            dropit_dest = ""
        elif entry.is_unarchive:
            dropit_act = "Extract"
            dropit_dest = entry.target_path
        else:
            dropit_act = "Move"
            dropit_dest = entry.target_path

        has_conds = entry.conditions is not None

        sec_name = f"Association_{assoc_idx}"
        sec_dict: dict[str, str] = {
            "Name": entry.expression,
            "Rules": rules_val,
            "Action": dropit_act,
            "Destination": dropit_dest,
            "SortifyPriority": str(entry.priority),
            "SortifyHalting": "true" if entry.halting else "false",
        }
        if entry.action:
            sec_dict["SortifyAction"] = entry.action
        if entry.policy_type:
            sec_dict["SortifyPolicyType"] = entry.policy_type
        if entry.rename_pattern and not entry.is_trash:
            sec_dict["RenamePattern"] = entry.rename_pattern
        if entry.regex:
            sec_dict["Regex"] = "true"
        if entry.case_sensitive:
            sec_dict["CaseSensitive"] = "true"
        if entry.negate or (not has_conds and entry.match_mode == "none"):
            sec_dict["Negate"] = "true"
        if entry.conditions is not None and (
            needs_structured_meta
            or entry.match_mode != "all"
            or entry.negate
            or entry.case_sensitive
        ):
            sec_dict["MatchMode"] = entry.match_mode
            sec_dict["SortifyConditions"] = json.dumps(
                entry.conditions, ensure_ascii=False
            )
        config[sec_name] = sec_dict
        assoc_idx += 1
        pol_written += 1

    plan = RuleExportPlan(
        target_format="dropit_ini",
        keyword_count=kw_written,
        learned_count=learned_written,
        extension_count=ext_written,
        policy_count=pol_written,
        written_count=kw_written + learned_written + ext_written + pol_written,
        skipped_rules=skipped_rules,
    )
    return plan, config


def plan_rule_export(
    settings: Any,
    target_format: str,
    *,
    folder: str | Path | None = None,
) -> RuleExportPlan:
    """Compute exact written counts and fail-closed skipped rules before writing an export.

    Args:
        settings: Application settings object (``AppSettings`` or ``ScopedSettingsView``).
        target_format: Selected export format (``'sortify_json'``, ``'hazel'``, or ``'dropit_ini'``).
        folder: Optional workspace folder path to scope exported rules.

    Returns
    -------
        ``RuleExportPlan`` describing exact written counts and any skipped rules.
    """
    plan, _ = _build_export_bundle(settings, target_format, folder=folder)
    return plan


def export_active_rules(
    settings: Any,
    target_format: str,
    destination_path: str | Path,
    *,
    folder: str | Path | None = None,
) -> Path:
    """Serialize rules from active settings into the selected target format and save to disk.

    Args:
        settings: Application settings object (`AppSettings` or `ScopedSettingsView`).
        target_format: Selected export format ('sortify_json', 'hazel', or 'dropit_ini').
        destination_path: File path on disk where rules should be exported.
        folder: Optional workspace folder path to export folder-scoped rules for.

    Returns
    -------
        Path object pointing to the written exported rules file.

    Raises
    ------
        ValueError: If destination path is invalid, contains traversal segments, or format is unsupported.
        OSError: If destination path or parent directory cannot be written to.
    """
    if destination_path is None or not str(destination_path).strip():
        raise ValueError("Destination file path cannot be empty.")

    path_str = str(destination_path).strip()
    if "\0" in path_str:
        raise ValueError("Invalid destination path: contains null characters.")

    raw_path = Path(path_str)
    if ".." in raw_path.parts:
        raise ValueError(
            "Directory traversal segments ('..') are not allowed in export destination path."
        )

    dest_path = raw_path.expanduser().resolve()
    if dest_path.is_dir():
        raise ValueError(
            f"Destination path '{dest_path}' is an existing directory, not a file."
        )

    # Validate format and compute serialized payload before touching the filesystem
    plan, payload = _build_export_bundle(settings, target_format, folder=folder)

    # Guard and create parent directory
    try:
        dest_path.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise OSError(
            f"Cannot create destination directory '{dest_path.parent}': {exc}"
        ) from exc

    if not os.access(dest_path.parent, os.W_OK):
        raise OSError(f"Destination directory '{dest_path.parent}' is not writable.")
    if dest_path.exists() and not os.access(dest_path, os.W_OK):
        raise OSError(f"Destination file '{dest_path}' is not writable.")

    if plan.target_format == "sortify_json":
        dest_path.write_text(
            json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8"
        )
        return dest_path

    if plan.target_format == "hazel":
        with open(dest_path, "wb") as f:
            plistlib.dump(payload, f, sort_keys=True)
        return dest_path

    with open(dest_path, "w", encoding="utf-8") as f:
        payload.write(f)
    return dest_path
