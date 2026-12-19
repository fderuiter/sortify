"""Metadata pass for pre-evaluating files against rules before text extraction."""

import contextlib
import logging
import mimetypes
import os
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from types import SimpleNamespace
from typing import Any

from app.core.extractor import get_file_hash
from app.core.extractor_strategies import registry
from app.core.network_guard import block_external_network
from app.core.policy_engine import (
    CompiledPolicyRule,
    CompiledPolicySet,
    PolicyClauseTrace,
    PolicyEngine,
    _extract_observed_snippet,
    _LazyFileAttributes,
    is_pre_learned_policy,
    sanitize_observed_value,
)
from app.core.progress import emit_progress
from app.core.rule_scopes import resolve_scoped_settings

_LEARNED_SEP_RE = re.compile(r"[_\-\s.]+")
_FILENAME_SPLIT_RE = re.compile(r"[^a-z0-9]+")
_COUNTER_TOKEN_RE = re.compile(
    r"^(?:v|ver|rev|p|pg|pt|part|seq|num|no|copy)\d+$|^q[1-4]$"
)
_HEX_HASH_TOKEN_RE = re.compile(r"^[0-9a-f]{8,}$")
_FILE_EXT_RE = re.compile(r"^\.[a-z0-9]{1,8}$")

GENERIC_FILENAME_STOPWORDS: frozenset[str] = frozenset(
    {
        "scan",
        "scanned",
        "scanner",
        "scans",
        "img",
        "image",
        "images",
        "dsc",
        "dscn",
        "dcim",
        "screenshot",
        "screenshots",
        "screen",
        "photo",
        "photos",
        "pic",
        "pics",
        "picture",
        "pictures",
        "doc",
        "docs",
        "document",
        "documents",
        "file",
        "files",
        "untitled",
        "new",
        "copy",
        "final",
        "draft",
        "temp",
        "tmp",
        "download",
        "downloaded",
        "export",
        "exported",
        "output",
        "page",
        "attachment",
    }
)


def _extract_filename_stem_and_base(raw_name: str) -> tuple[str, str]:
    """Return lowercase ``(stem, basename)`` stripped of ``::`` root prefix and path dirs."""
    clean_raw = raw_name.split("::", 1)[1] if "::" in raw_name else raw_name
    base = os.path.basename(clean_raw.replace("\\", "/")).lower()
    stem, ext = os.path.splitext(base)
    if stem and _FILE_EXT_RE.match(ext):
        return stem, base
    return base, base


def tokenize_filename_for_rule(raw_name: str) -> tuple[list[str], list[str]]:
    """Extract generalized filename tokens and any stripped generic stopwords.

    Strips dates, numeric counters, version/quarter markers, hex hashes, and
    generic stopwords such as ``scan`` or ``img``.
    """
    if not raw_name or not str(raw_name).strip():
        return [], []
    stem, _ = _extract_filename_stem_and_base(str(raw_name))
    raw_tokens = [tok for tok in _FILENAME_SPLIT_RE.split(stem) if tok]
    meaningful: list[str] = []
    seen_meaningful: set[str] = set()
    stopwords_found: list[str] = []
    seen_stopwords: set[str] = set()

    for tok in raw_tokens:
        if tok.isdigit() or len(tok) < 2:
            continue
        if _COUNTER_TOKEN_RE.match(tok):
            continue
        if _HEX_HASH_TOKEN_RE.match(tok) and any(ch.isdigit() for ch in tok):
            continue
        if tok in GENERIC_FILENAME_STOPWORDS:
            if tok not in seen_stopwords:
                seen_stopwords.add(tok)
                stopwords_found.append(tok)
            continue
        if tok not in seen_meaningful:
            seen_meaningful.add(tok)
            meaningful.append(tok)

    return meaningful, stopwords_found


def derive_learned_pattern_for_files(
    file_names: Sequence[str],
) -> tuple[str, list[str], bool]:
    """Derive a generalized filename rule pattern across one or more filenames.

    Returns ``(pattern, stripped_stopwords, is_generic_only)`` where
    ``is_generic_only`` is True when tokenization produced no meaningful tokens
    because only generic stopwords/counters were present (e.g. ``scan_001.pdf``).
    """
    valid_names = [str(fn) for fn in file_names if fn and str(fn).strip()]
    if not valid_names:
        return "", [], False

    per_file_tokens: list[list[str]] = []
    all_stopwords: list[str] = []
    seen_stop: set[str] = set()

    for fn in valid_names:
        toks, stops = tokenize_filename_for_rule(fn)
        per_file_tokens.append(toks)
        for st in stops:
            if st not in seen_stop:
                seen_stop.add(st)
                all_stopwords.append(st)

    if len(per_file_tokens) == 1:
        shared = per_file_tokens[0]
    else:
        common_sets = [set(toks) for toks in per_file_tokens[1:]]
        shared = [
            tok
            for tok in per_file_tokens[0]
            if all(tok in other_set for other_set in common_sets)
        ]

    pattern = " ".join(shared)
    is_generic_only = not pattern and bool(all_stopwords)
    return pattern, all_stopwords, is_generic_only


def matches_learned_rule_pattern(
    pattern: str,
    text_to_search: str,
    norm_search: str | None = None,
) -> bool:
    """Return True if ``pattern`` matches the normalized filename in ``text_to_search``."""
    kw_low = str(pattern).lower().strip()
    if not kw_low or not text_to_search:
        return False
    stem_low, base_low = _extract_filename_stem_and_base(str(text_to_search))
    target_low = base_low if "." in kw_low else stem_low
    if not target_low:
        return False
    if kw_low in target_low:
        return True
    norm_kw = _LEARNED_SEP_RE.sub(" ", kw_low).strip()
    if len(norm_kw) < 3:
        return False
    effective_norm = (
        norm_search
        if (norm_search is not None and target_low == str(text_to_search).lower())
        else _LEARNED_SEP_RE.sub(" ", target_low).strip()
    )
    if norm_kw in effective_norm:
        return True
    kw_tokens = [tok for tok in norm_kw.split() if tok]
    if len(kw_tokens) >= 2:
        return all(tok in effective_norm for tok in kw_tokens)
    return False


DEFAULT_EXTENSION_CATEGORIES = {
    # Archives / Compressed
    ".zip": "Archives",
    ".tar": "Archives",
    ".gz": "Archives",
    ".tgz": "Archives",
    ".7z": "Archives",
    ".rar": "Archives",
    ".bz2": "Archives",
    ".xz": "Archives",
    ".iso": "Archives",
    # Installers / Disk Images / Packages
    ".dmg": "Installers",
    ".pkg": "Installers",
    # Executables / Binaries
    ".exe": "Executables",
    ".msi": "Executables",
    ".apk": "Executables",
    ".deb": "Executables",
    ".rpm": "Executables",
    ".appimage": "Executables",
    ".bin": "Executables",
    # Ebooks
    ".epub": "Ebooks",
    ".mobi": "Ebooks",
    ".azw3": "Ebooks",
    # Fonts
    ".ttf": "Fonts",
    ".otf": "Fonts",
    ".woff": "Fonts",
    ".woff2": "Fonts",
    # Torrents
    ".torrent": "Torrents",
    # Design / CAD / Graphics
    ".cad": "Design",
    ".dwg": "Design",
    ".dxf": "Design",
    ".psd": "Design",
    ".ai": "Design",
    ".blend": "Design",
    # Media
    ".mp4": "Media",
    ".mkv": "Media",
    ".avi": "Media",
    ".mov": "Media",
    ".flv": "Media",
    ".wmv": "Media",
}

_SCREENSHOT_FILENAME_PREFIXES = (
    "screenshot",
    "screen shot",
    "screen_shot",
    "screen-shot",
    "cleanshot",
    "scrnli",
)
_SCREENSHOT_IMAGE_EXTENSIONS = frozenset(
    {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".tiff", ".tif", ".heic"}
)


def _is_screenshot_capture_filename(item: str, ext: str) -> bool:
    """Return True when *item* is an image file with an OS/tool screenshot naming prefix."""
    if ext not in _SCREENSHOT_IMAGE_EXTENSIONS:
        return False
    stem_lower = os.path.splitext(os.path.basename(item))[0].strip().lower()
    return any(
        stem_lower.startswith(prefix) for prefix in _SCREENSHOT_FILENAME_PREFIXES
    )


def _match_extension_in_collection(
    ext: str, ext_no_dot: str, raw_collection: object
) -> bool:
    """Return True if *ext* (with or without leading dot) is in *raw_collection*."""
    if not isinstance(raw_collection, (list, tuple, set)):
        return False
    for raw_ext in raw_collection:
        clean_ext = str(raw_ext).strip().lower()
        if clean_ext in (ext, ext_no_dot):
            return True
    return False


def _iter_candidate_extensions(item: str) -> list[str]:
    """Return candidate lowercase file extensions ordered longest-first.

    Supports multi-part archive suffixes such as ``.tar.gz`` or ``.tar.bz2``
    before falling back to single-dot suffixes, while returning an empty list
    for extensionless names and dotfiles such as ``.gitignore``.
    """
    base = os.path.basename(item).strip()
    _, single_ext = os.path.splitext(base)
    if not single_ext or single_ext == ".":
        return []
    single_ext_low = single_ext.lower()
    trimmed = base.lstrip(".")
    parts = trimmed.split(".")
    candidates: list[str] = []
    if len(parts) > 2:
        max_parts = min(len(parts) - 1, 3)
        for count in range(max_parts, 1, -1):
            suffix = "." + ".".join(parts[-count:]).lower()
            if suffix not in candidates:
                candidates.append(suffix)
    if single_ext_low not in candidates:
        candidates.append(single_ext_low)
    return candidates


def get_extension_category_target(item: str, settings) -> str | None:
    """Evaluate extension category mapping rules or MIME fallback categories for a file."""
    candidate_exts = _iter_candidate_extensions(item)
    if not candidate_exts:
        return None
    ext = candidate_exts[-1]

    # 1. User-configured EXTENSION_CATEGORIES setting (longest multi-part suffix first)
    ext_categories = getattr(settings, "EXTENSION_CATEGORIES", {})
    if isinstance(ext_categories, dict):
        for cand_ext in candidate_exts:
            cand_no_dot = cand_ext.lstrip(".")
            if cand_ext in ext_categories and isinstance(ext_categories[cand_ext], str):
                return ext_categories[cand_ext]
            if cand_no_dot in ext_categories and isinstance(
                ext_categories[cand_no_dot], str
            ):
                return ext_categories[cand_no_dot]
            for cat_folder, ext_list in ext_categories.items():
                if not isinstance(cat_folder, str):
                    continue
                if _match_extension_in_collection(cand_ext, cand_no_dot, ext_list):
                    return cat_folder
                if isinstance(ext_list, dict):
                    for sub_folder, sub_exts in ext_list.items():
                        if isinstance(
                            sub_folder, str
                        ) and _match_extension_in_collection(
                            cand_ext, cand_no_dot, sub_exts
                        ):
                            return f"{cat_folder.rstrip('/')}/{sub_folder.lstrip('/')}"

    # 2. Screenshot capture filename detection before generic Images fallback
    if _is_screenshot_capture_filename(item, ext):
        return "Screenshots"

    # 3. Built-in default extension mapping (runs before MIME zip/archive fallback)
    for cand_ext in candidate_exts:
        if cand_ext in DEFAULT_EXTENSION_CATEGORIES:
            return DEFAULT_EXTENSION_CATEGORIES[cand_ext]

    # 4. Fallback MIME-type evaluation
    mime_type, _ = mimetypes.guess_type(item)
    if mime_type:
        mime_low = mime_type.lower()
        main_type = mime_low.split("/")[0]
        if main_type == "font" or "font" in mime_low:
            return "Fonts"
        if "epub" in mime_low:
            return "Ebooks"
        if "bittorrent" in mime_low:
            return "Torrents"
        if any(
            k in mime_low
            for k in (
                "apple-diskimage",
                "x-apple-diskimage",
                "x-newton-compatible-pkg",
                "x-installshield",
            )
        ):
            return "Installers"
        if main_type == "image":
            return "Images"
        elif main_type == "audio":
            return "Audio"
        elif main_type == "video":
            return "Media"
        elif main_type == "application":
            if any(
                k in mime_low
                for k in (
                    "zip",
                    "tar",
                    "compressed",
                    "archive",
                    "7z",
                    "rar",
                    "iso",
                    "diskimage",
                )
            ):
                return "Archives"
            if any(
                k in mime_low
                for k in ("executable", "x-msdownload", "x-msi", "x-deb", "x-rpm")
            ):
                return "Executables"

    return None


def _policy_field(pol: object, key: str, default: object = "") -> object:
    """Read *key* from a policy dict or model instance with *default* fallback."""
    return (
        pol.get(key, default) if isinstance(pol, dict) else getattr(pol, key, default)
    )


def _sort_and_partition_policies(
    settings: object,
    sorted_policies: Sequence[Any] | None = None,
) -> tuple[list[Any], list[Any], list[Any]]:
    """Sort active policies from *settings* and partition pre/post-learned tiers."""
    if sorted_policies is None:
        raw_policies = getattr(settings, "POLICIES", []) if settings else []
        valid_policies = (
            [
                p
                for p in (raw_policies or [])
                if isinstance(p, dict) or hasattr(p, "model_dump")
            ]
            if isinstance(raw_policies, (list, tuple))
            else []
        )
        active_policies: list[Any] = PolicyEngine.sort_policies(valid_policies)
    else:
        active_policies = list(sorted_policies)
    pre_learned = [p for p in active_policies if is_pre_learned_policy(p)]
    post_learned = [p for p in active_policies if not is_pre_learned_policy(p)]
    return active_policies, pre_learned, post_learned


def _evaluate_metadata_policy_tier(
    policies: Sequence[Any] | CompiledPolicySet,
    item_path: str,
    eval_status: str,
    *,
    is_supported: bool,
    _attrs: _LazyFileAttributes | None = None,
) -> tuple[bool, str | None, str, bool, bool]:
    """Evaluate one pre-pass policy tier and return match, target, action, halt, and defer flags."""
    attrs = _attrs if _attrs is not None else _LazyFileAttributes(item_path)
    for pol_cand in policies:
        if isinstance(pol_cand, CompiledPolicyRule):
            if not pol_cand.enabled:
                continue
            if PolicyEngine.match_policy(
                pol_cand,
                item_path,
                "",
                eval_status,
                abs_file_path=item_path,
                _attrs=attrs,
            ):
                return True, pol_cand.target_path, pol_cand.action, False, False
            if is_supported and pol_cand.inspects_content:
                return False, None, "", True, True
            if pol_cand.halting:
                return False, None, "", True, False
            continue
        if not _policy_field(pol_cand, "enabled", True):
            continue
        if PolicyEngine.match_policy(
            pol_cand,
            item_path,
            "",
            eval_status,
            abs_file_path=item_path,
            _attrs=attrs,
        ):
            raw_t = _policy_field(pol_cand, "target_path", "")
            matched_target = str(raw_t) if raw_t else None
            matched_action = str(_policy_field(pol_cand, "action", "") or "").lower()
            return True, matched_target, matched_action, False, False
        if is_supported and PolicyEngine.rule_inspects_content(pol_cand):
            return False, None, "", True, True
        if _policy_field(pol_cand, "halting", False):
            return False, None, "", True, False
    return False, None, "", False, False


def _snapshot_scoped_post_tier_rules(scoped_cfg: object) -> SimpleNamespace | None:
    """Materialize post-sensitivity rule tables once for read-only per-root reuse."""
    if scoped_cfg is None:
        return None
    return SimpleNamespace(
        LEARNED_RULES=getattr(scoped_cfg, "LEARNED_RULES", {}),
        KEYWORD_RULES=getattr(scoped_cfg, "KEYWORD_RULES", {}),
        EXTENSION_CATEGORIES=getattr(scoped_cfg, "EXTENSION_CATEGORIES", {}),
    )


def _evaluate_post_sensitivity_tiers(
    file_path: str,
    filename_lower: str,
    settings: object,
    *,
    doc_text_lower: str | None = None,
    defer_on_unmatched_keyword: bool = False,
    allow_extension_category: bool = True,
    skip_empty_target: bool = False,
    is_target_rejected: Callable[[Any], bool] | None = None,
    evaluate_post_policies: (
        Callable[[], tuple[bool, str | None, Any, bool, bool]] | None
    ) = None,
) -> tuple[str | None, Any, Any, bool, bool]:
    """Evaluate learned rules, post-learned policies, keyword rules, and extension categories."""
    learned_rules = getattr(settings, "LEARNED_RULES", {}) if settings else {}
    if isinstance(learned_rules, dict) and learned_rules:
        for keyword, target_folder in learned_rules.items():
            if (skip_empty_target and not target_folder) or not str(keyword).strip():
                continue
            if is_target_rejected is not None and is_target_rejected(target_folder):
                continue
            if matches_learned_rule_pattern(str(keyword), filename_lower):
                tgt = str(target_folder) if skip_empty_target else target_folder
                return "learned", tgt, keyword, False, False

    if evaluate_post_policies is not None:
        m_pol, p_tgt, p_payload, p_halt, p_defer = evaluate_post_policies()
        if m_pol or p_halt or p_defer:
            return ("policy" if m_pol else None), p_tgt, p_payload, p_halt, p_defer

    kw_rules = getattr(settings, "KEYWORD_RULES", {}) if settings else {}
    if isinstance(kw_rules, dict) and kw_rules:
        text_to_search = (
            f"{filename_lower} {doc_text_lower}"
            if doc_text_lower is not None
            else filename_lower
        )
        for keyword, target_folder in kw_rules.items():
            kw_str = str(keyword)
            if not kw_str.strip() or (skip_empty_target and not target_folder):
                continue
            if is_target_rejected is not None and is_target_rejected(target_folder):
                continue
            if kw_str.lower() in text_to_search:
                tgt = str(target_folder) if skip_empty_target else target_folder
                return "keyword", tgt, keyword, False, False
            if defer_on_unmatched_keyword:
                return None, None, None, True, True

    if allow_extension_category:
        cat_target = get_extension_category_target(file_path, settings)
        if cat_target:
            return "extension_category", cat_target, None, False, False
        if cat_target is not None and skip_empty_target:
            return None, cat_target, None, False, False

    return None, None, None, False, False


def _is_in_rejected_set(candidate: object, rejected_set: set[str]) -> bool:
    """Return True if *candidate* or its top-level folder segment is in *rejected_set*."""
    if not rejected_set:
        return False
    clean = str(candidate).replace("\\", "/").strip("/").lower()
    return clean in rejected_set or clean.split("/")[0] in rejected_set


def evaluate_static_file_routing(
    file_path: str,
    settings: object,
    *,
    filename_only: str | None = None,
    check_extension_categories: bool = True,
    sorted_policies: list[dict] | None = None,
    defer_content_inspection: bool = True,
) -> tuple[str | None, bool, bool]:
    """Evaluate static policies, keyword/learned rules, and extension categories.

    Parameters
    ----------
    file_path : str
        File path to evaluate against static rules.
    settings : object
        Application settings containing ``POLICIES``, ``KEYWORD_RULES``,
        ``LEARNED_RULES``, and ``EXTENSION_CATEGORIES``.
    filename_only : str | None, optional
        Pre-computed lowercase basename of ``file_path``.
    check_extension_categories : bool, optional
        Whether to evaluate ``get_extension_category_target`` when no policy
        or keyword/learned rule matches.
    sorted_policies : list[dict] | None, optional
        Pre-sorted policy definitions to avoid re-sorting on every file.
    defer_content_inspection : bool, optional
        When ``True`` (default), halt static fallback on supported document
        types whenever an earlier unmatched rule inspects extracted text.

    Returns
    -------
    tuple[str | None, bool, bool]
        ``(matched_target, matched_action, halt_evaluation)`` describing any
        matched destination folder, whether a valid policy action matched,
        and whether a halting or content-deferring rule stopped downstream evaluation.
    """
    fn_lower = (
        filename_only
        if filename_only is not None
        else os.path.basename(file_path).lower()
    )
    _, ext = os.path.splitext(file_path)
    is_supported = registry.is_supported(ext)
    static_status = (
        "[STATUS:STATIC]"
        if (is_supported and defer_content_inspection)
        else "[STATUS:UNSUPPORTED]"
    )

    _, pre_learned_policies, post_learned_policies = _sort_and_partition_policies(
        settings, sorted_policies
    )
    abs_fp = file_path if file_path and os.path.isfile(file_path) else None

    def _eval_policies(
        policies: list[Any],
    ) -> tuple[bool, str | None, bool, bool, bool]:
        eval_out = PolicyEngine.evaluate_policies(
            file_path,
            "",
            static_status,
            policies,
            return_halting=True,
            is_sorted=True,
            abs_file_path=abs_fp,
        )
        pol, halted = eval_out if isinstance(eval_out, tuple) else (eval_out, False)
        raw_t = pol.get("target_path") if pol is not None else None
        raw_a = pol.get("action") if pol is not None else None
        m_target = str(raw_t) if raw_t else None
        m_action = PolicyEngine.validate_policy_action(str(raw_a)) if raw_a else False
        return bool(m_target or m_action), m_target, m_action, bool(halted), False

    _, matched_target, matched_action, halt_evaluation, _ = _eval_policies(
        pre_learned_policies
    )

    if not halt_evaluation and not matched_target and not matched_action:
        tier, matched_target, pol_act, post_halt, _ = _evaluate_post_sensitivity_tiers(
            file_path,
            fn_lower,
            settings,
            doc_text_lower=None,
            defer_on_unmatched_keyword=(is_supported and defer_content_inspection),
            allow_extension_category=check_extension_categories,
            skip_empty_target=True,
            is_target_rejected=None,
            evaluate_post_policies=(
                (lambda: _eval_policies(post_learned_policies))
                if post_learned_policies
                else None
            ),
        )
        if tier == "policy":
            matched_action = bool(pol_act)
        if post_halt:
            halt_evaluation = True

    return matched_target, matched_action, halt_evaluation


@dataclass
class RuleMatchCandidate:
    """Single matching rule candidate captured during five-tier routing explanation."""

    tier: (
        str  # "pre_learned", "learned", "post_learned", "keyword", "extension_category"
    )
    rule_kind: str  # "policy", "learned", "keyword", "extension"
    rule_label: str
    target_path: str | None
    action: str | None = None
    priority: int = 0
    halting: bool = False
    policy_index: int | None = None
    rule_key: str | None = None
    is_draft: bool = False
    blocked_by_halt: bool = False
    clauses: list[PolicyClauseTrace] = field(default_factory=list)
    rule_dict: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        """Serialize this match candidate to a JSON-compatible dictionary."""
        data: dict[str, Any] = {
            "tier": self.tier,
            "rule_kind": self.rule_kind,
            "rule_label": self.rule_label,
            "target_path": self.target_path,
            "action": self.action,
            "priority": self.priority,
            "halting": self.halting,
            "clauses": [c.to_dict() for c in self.clauses],
        }
        if self.policy_index is not None:
            data["policy_index"] = self.policy_index
        if self.rule_key is not None:
            data["rule_key"] = self.rule_key
        if self.is_draft:
            data["is_draft"] = True
        if self.blocked_by_halt:
            data["blocked_by_halt"] = True
        return data


@dataclass
class NonRulePlacementSummary:
    """Structured provenance summary for files placed without a static rule match."""

    routed_by: str | None = None
    cluster_keywords: str | None = None
    clustering_backend: str | None = None
    fallback_reason: str | None = None
    match: str | None = None
    ambiguity_reason: str | None = None
    suggested_folder: str | None = None

    def to_dict(self) -> dict[str, Any]:
        """Serialize this non-rule placement summary to a JSON-compatible dictionary."""
        data: dict[str, Any] = {
            "routed_by": self.routed_by,
            "cluster_keywords": self.cluster_keywords,
            "clustering_backend": self.clustering_backend,
            "fallback_reason": self.fallback_reason,
        }
        if self.match is not None:
            data["match"] = self.match
        if self.ambiguity_reason is not None:
            data["ambiguity_reason"] = self.ambiguity_reason
        if self.suggested_folder is not None:
            data["suggested_folder"] = self.suggested_folder
        return data


@dataclass
class FileRoutingExplanation:
    """Complete offline explanation of how a file routes through Sortify's five rule tiers."""

    file_path: str
    scope: str
    matched: bool
    winning_tier: str | None = None
    winning_rule: RuleMatchCandidate | None = None
    target_path: str | None = None
    action: str | None = None
    halted: bool = False
    halted_by: str | None = None
    shadowed_matches: list[RuleMatchCandidate] = field(default_factory=list)
    clauses: list[PolicyClauseTrace] = field(default_factory=list)
    non_rule_summary: NonRulePlacementSummary | None = None

    def to_dict(self) -> dict[str, Any]:
        """Serialize this routing explanation to a JSON-compatible dictionary."""
        return {
            "file_path": sanitize_observed_value(self.file_path, max_len=260),
            "scope": sanitize_observed_value(self.scope, max_len=260),
            "matched": self.matched,
            "winning_tier": self.winning_tier,
            "winning_rule": (
                self.winning_rule.to_dict() if self.winning_rule is not None else None
            ),
            "target_path": self.target_path,
            "action": self.action,
            "halted": self.halted,
            "halted_by": self.halted_by,
            "shadowed_matches": [m.to_dict() for m in self.shadowed_matches],
            "clauses": [c.to_dict() for c in self.clauses],
            "non_rule_summary": (
                self.non_rule_summary.to_dict()
                if self.non_rule_summary is not None
                else None
            ),
        }


def _match_user_extension_category(
    item: str, settings: object
) -> tuple[str | None, str | None, str | None]:
    """Return ``(target_folder, matched_ext, rule_key)`` from user ``EXTENSION_CATEGORIES``."""
    candidate_exts = _iter_candidate_extensions(item)
    if not candidate_exts:
        return None, None, None
    ext_categories = getattr(settings, "EXTENSION_CATEGORIES", {})
    if not isinstance(ext_categories, dict):
        return None, None, None
    for cand_ext in candidate_exts:
        cand_no_dot = cand_ext.lstrip(".")
        if cand_ext in ext_categories and isinstance(ext_categories[cand_ext], str):
            return ext_categories[cand_ext], cand_ext, cand_ext
        if cand_no_dot in ext_categories and isinstance(
            ext_categories[cand_no_dot], str
        ):
            return ext_categories[cand_no_dot], cand_ext, cand_no_dot
        for cat_folder, ext_list in ext_categories.items():
            if not isinstance(cat_folder, str):
                continue
            if _match_extension_in_collection(cand_ext, cand_no_dot, ext_list):
                return cat_folder, cand_ext, cat_folder
            if isinstance(ext_list, dict):
                for sub_folder, sub_exts in ext_list.items():
                    if isinstance(sub_folder, str) and _match_extension_in_collection(
                        cand_ext, cand_no_dot, sub_exts
                    ):
                        return (
                            f"{cat_folder.rstrip('/')}/{sub_folder.lstrip('/')}",
                            cand_ext,
                            cat_folder,
                        )
    return None, None, None


def _format_policy_rule_label(pol: dict[str, Any]) -> str:
    """Format a concise human-readable label for a policy rule."""
    expr = str(pol.get("expression") or "").strip()
    if expr:
        return expr
    p_type = str(pol.get("type") or "policy").strip()
    action = str(pol.get("action") or "").strip()
    return f"{p_type}:{action}" if action else p_type


def _build_non_rule_placement_summary(
    plan_node_info: Any,
) -> NonRulePlacementSummary | None:
    """Extract a structured non-rule placement summary from a plan leaf payload."""
    if plan_node_info is None:
        return None
    if hasattr(plan_node_info, "model_dump"):
        info: dict[str, Any] = plan_node_info.model_dump(
            by_alias=True, exclude_none=True
        )
    elif isinstance(plan_node_info, dict):
        info = plan_node_info
    elif hasattr(plan_node_info, "items"):
        info = dict(plan_node_info.items())
    else:
        return None

    routed_by_raw = info.get("routed_by")
    routed_by = str(routed_by_raw).strip() if routed_by_raw else None
    raw_match = info.get("match") or info.get("keyword")
    match_str = str(raw_match).strip() if raw_match else None
    if match_str and match_str.lower() == "none":
        match_str = None

    cluster_keywords = (
        match_str if (routed_by or "").lower() == "clustering" and match_str else None
    )
    backend_raw = info.get("clustering_backend")
    clustering_backend = str(backend_raw).strip() if backend_raw else None
    fallback_raw = info.get("fallback_reason")
    fallback_reason = str(fallback_raw).strip() if fallback_raw else None
    ambiguity_raw = info.get("ambiguity_reason")
    ambiguity_reason = str(ambiguity_raw).strip() if ambiguity_raw else None
    suggested_raw = info.get("suggested_folder")
    suggested_folder = str(suggested_raw).strip() if suggested_raw else None

    if not any(
        (
            routed_by,
            cluster_keywords,
            clustering_backend,
            fallback_reason,
            match_str,
            ambiguity_reason,
            suggested_folder,
        )
    ):
        return None

    return NonRulePlacementSummary(
        routed_by=routed_by,
        cluster_keywords=cluster_keywords,
        clustering_backend=clustering_backend,
        fallback_reason=fallback_reason,
        match=match_str,
        ambiguity_reason=ambiguity_reason,
        suggested_folder=suggested_folder,
    )


def explain_file_routing(
    file_path: str,
    settings: object,
    *,
    folder: str | None = None,
    doc_text: str | None = None,
    status_match: str | None = None,
    abs_file_path: str | None = None,
    extract_text: bool = True,
    db: Any = None,
    base_dir: str | None = None,
    check_extension_categories: bool = True,
    include_default_extension_categories: bool = True,
    defer_content_inspection: bool = False,
    now: datetime | None = None,
    is_duplicate: bool = False,
    plan_node_info: Any = None,
) -> FileRoutingExplanation:
    """Explain how a file routes through Sortify's five-tier precedence stack offline.

    Mirrors runtime routing precedence in ``app/core/metadata.py``:
    1. ``pre_learned`` policies (sorted by priority descending)
    2. ``LEARNED_RULES``
    3. ``post_learned`` policies (sorted by priority descending)
    4. ``KEYWORD_RULES``
    5. ``EXTENSION_CATEGORIES`` (user-configured and optional built-in/MIME defaults)

    Runs completely offline inside :func:`block_external_network` without moving,
    renaming, or mutating any files on disk.
    """
    with block_external_network("rule routing explanation"):
        scoped_settings = (
            resolve_scoped_settings(settings, folder, fallback_to_global=True)
            if folder
            else settings
        )
        scope_label = folder if folder else "global"

        fp_str = str(file_path or "")
        clean_fp = fp_str.split("::", 1)[1] if "::" in fp_str else fp_str
        basename_raw = os.path.basename(clean_fp)
        fn_lower = basename_raw.lower()
        _, ext = os.path.splitext(clean_fp)
        is_supported = registry.is_supported(ext)

        resolved_abs: str | None = abs_file_path
        if resolved_abs is None:
            if fp_str and os.path.isfile(fp_str):
                resolved_abs = os.path.abspath(fp_str)
            elif folder and clean_fp:
                cand_abs = os.path.abspath(os.path.join(folder, clean_fp))
                if os.path.isfile(cand_abs):
                    resolved_abs = cand_abs
            elif base_dir and clean_fp:
                cand_abs = os.path.abspath(os.path.join(base_dir, clean_fp))
                if os.path.isfile(cand_abs):
                    resolved_abs = cand_abs

        # Resolve document text and status tag offline
        resolved_status = status_match
        if doc_text is not None:
            resolved_text = str(doc_text)
        elif defer_content_inspection:
            resolved_text = ""
            if resolved_status is None:
                resolved_status = (
                    "[STATUS:STATIC]" if is_supported else "[STATUS:UNSUPPORTED]"
                )
        elif extract_text and resolved_abs and os.path.isfile(resolved_abs):
            from app.core.extractor import _read_preview_text_offline

            raw_text, _src = _read_preview_text_offline(
                resolved_abs,
                settings=scoped_settings,
                db=db,
                base_dir=folder or base_dir,
                fast_preview=True,
            )
            resolved_text = raw_text or ""
            if resolved_status is None and resolved_text:
                status_re = re.match(r"^\[STATUS:(.*?)\]$", resolved_text.strip())
                if status_re:
                    resolved_status = status_re.group(0)
        else:
            resolved_text = ""

        has_extracted_text = not bool(resolved_status)
        is_static = PolicyEngine.is_static_status(resolved_status)
        attrs = _LazyFileAttributes(resolved_abs)

        # Partition policies with original settings indices preserved
        raw_policies = (
            getattr(scoped_settings, "POLICIES", []) if scoped_settings else []
        )
        indexed_policies: list[tuple[int, dict[str, Any]]] = []
        if isinstance(raw_policies, (list, tuple)):
            for idx, pol in enumerate(raw_policies):
                if isinstance(pol, dict):
                    indexed_policies.append((idx, pol))
                elif hasattr(pol, "model_dump"):
                    indexed_policies.append((idx, pol.model_dump()))

        sorted_indexed = sorted(
            indexed_policies,
            key=lambda item: int(item[1].get("priority", 0) or 0),
            reverse=True,
        )
        pre_learned_pols = [
            item for item in sorted_indexed if is_pre_learned_policy(item[1])
        ]
        post_learned_pols = [
            item for item in sorted_indexed if not is_pre_learned_policy(item[1])
        ]

        winner: RuleMatchCandidate | None = None
        halted = False
        halted_by: str | None = None
        shadowed: list[RuleMatchCandidate] = []

        def _record_candidate(cand: RuleMatchCandidate) -> None:
            nonlocal winner
            if winner is None and not halted:
                winner = cand
            else:
                if halted and winner is None:
                    cand.blocked_by_halt = True
                shadowed.append(cand)

        def _evaluate_policy_tier(
            tier_name: str, tier_policies: list[tuple[int, dict[str, Any]]]
        ) -> None:
            nonlocal halted, halted_by
            for pol_idx, pol in tier_policies:
                if pol.get("enabled", True) is False:
                    continue
                exp = PolicyEngine.explain_policy(
                    pol,
                    fp_str,
                    resolved_text,
                    resolved_status,
                    abs_file_path=resolved_abs,
                    now=now,
                    _attrs=attrs,
                    is_duplicate=is_duplicate,
                )
                raw_t = pol.get("target_path")
                raw_a = pol.get("action")
                m_target = str(raw_t) if raw_t else None
                valid_action = (
                    str(raw_a).strip()
                    if raw_a and PolicyEngine.validate_policy_action(str(raw_a))
                    else None
                )
                if exp.matched and (m_target or valid_action):
                    cand = RuleMatchCandidate(
                        tier=tier_name,
                        rule_kind="policy",
                        rule_label=_format_policy_rule_label(pol),
                        target_path=m_target,
                        action=valid_action,
                        priority=int(pol.get("priority", 0) or 0),
                        halting=bool(pol.get("halting", False)),
                        policy_index=pol_idx,
                        is_draft=bool(pol.get("_is_draft", False)),
                        clauses=exp.clauses,
                        rule_dict=pol,
                    )
                    _record_candidate(cand)
                else:
                    if winner is None and not halted:
                        is_halting = bool(pol.get("halting", False))
                        if is_halting or (
                            is_static
                            and defer_content_inspection
                            and is_supported
                            and PolicyEngine.rule_inspects_content(pol)
                        ):
                            halted = True
                            halted_by = _format_policy_rule_label(pol)

        # Tier 1: pre_learned policies
        _evaluate_policy_tier("pre_learned", pre_learned_pols)

        # Tier 2: LEARNED_RULES
        learned_rules = (
            getattr(scoped_settings, "LEARNED_RULES", {}) if scoped_settings else {}
        )
        if isinstance(learned_rules, dict) and learned_rules:
            for kw, target_folder in learned_rules.items():
                kw_str = str(kw)
                if not kw_str.strip() or not target_folder:
                    continue
                if matches_learned_rule_pattern(kw_str, fn_lower):
                    _record_candidate(
                        RuleMatchCandidate(
                            tier="learned",
                            rule_kind="learned",
                            rule_label=kw_str,
                            target_path=str(target_folder),
                            priority=90,
                            rule_key=kw_str,
                            clauses=[
                                PolicyClauseTrace(
                                    node_type="clause",
                                    field="name",
                                    operator="learned_pattern",
                                    expected=kw_str,
                                    negate=False,
                                    raw_matched=True,
                                    matched=True,
                                    observed=sanitize_observed_value(basename_raw),
                                )
                            ],
                        )
                    )

        # Tier 3: post_learned policies
        _evaluate_policy_tier("post_learned", post_learned_pols)

        # Tier 4: KEYWORD_RULES
        kw_rules = (
            getattr(scoped_settings, "KEYWORD_RULES", {}) if scoped_settings else {}
        )
        if isinstance(kw_rules, dict) and kw_rules:
            doc_lower = resolved_text.lower() if resolved_text else ""
            text_to_search = (
                f"{fn_lower} {doc_lower}" if has_extracted_text else fn_lower
            )
            for kw, target_folder in kw_rules.items():
                kw_str = str(kw)
                if not kw_str.strip() or not target_folder:
                    continue
                if kw_str.lower() in text_to_search:
                    obs_val = (
                        sanitize_observed_value(basename_raw)
                        if kw_str.lower() in fn_lower
                        else _extract_observed_snippet(resolved_text, kw_str)
                    )
                    _record_candidate(
                        RuleMatchCandidate(
                            tier="keyword",
                            rule_kind="keyword",
                            rule_label=kw_str,
                            target_path=str(target_folder),
                            priority=80,
                            rule_key=kw_str,
                            clauses=[
                                PolicyClauseTrace(
                                    node_type="clause",
                                    field="any_text",
                                    operator="contains",
                                    expected=kw_str,
                                    negate=False,
                                    raw_matched=True,
                                    matched=True,
                                    observed=obs_val,
                                )
                            ],
                        )
                    )
                elif (
                    winner is None
                    and not halted
                    and defer_content_inspection
                    and is_supported
                ):
                    halted = True
                    halted_by = f"keyword:{kw_str} (deferred for content)"

        # Tier 5: EXTENSION_CATEGORIES
        if check_extension_categories:
            user_ext_target, matched_ext, ext_rule_key = _match_user_extension_category(
                clean_fp, scoped_settings
            )
            if user_ext_target:
                _record_candidate(
                    RuleMatchCandidate(
                        tier="extension_category",
                        rule_kind="extension",
                        rule_label=str(matched_ext or ext or ""),
                        target_path=str(user_ext_target),
                        priority=50,
                        rule_key=ext_rule_key,
                        clauses=[
                            PolicyClauseTrace(
                                node_type="clause",
                                field="extension",
                                operator="equals",
                                expected=str(matched_ext or ext or ""),
                                negate=False,
                                raw_matched=True,
                                matched=True,
                                observed=ext.lstrip(".") if ext else "(none)",
                            )
                        ],
                    )
                )
            elif include_default_extension_categories:
                cat_target = get_extension_category_target(clean_fp, scoped_settings)
                if cat_target:
                    _record_candidate(
                        RuleMatchCandidate(
                            tier="extension_category",
                            rule_kind="extension",
                            rule_label=ext.lower() if ext else "default",
                            target_path=str(cat_target),
                            priority=50,
                            clauses=[
                                PolicyClauseTrace(
                                    node_type="clause",
                                    field="extension",
                                    operator="default_category",
                                    expected=ext.lower() if ext else "(none)",
                                    negate=False,
                                    raw_matched=True,
                                    matched=True,
                                    observed=ext.lstrip(".") if ext else "(none)",
                                )
                            ],
                        )
                    )

        non_rule_summary = (
            _build_non_rule_placement_summary(plan_node_info)
            if winner is None
            else None
        )

        return FileRoutingExplanation(
            file_path=fp_str,
            scope=scope_label,
            matched=winner is not None,
            winning_tier=winner.tier if winner is not None else None,
            winning_rule=winner,
            target_path=winner.target_path if winner is not None else None,
            action=winner.action if winner is not None else None,
            halted=halted,
            halted_by=halted_by,
            shadowed_matches=shadowed,
            clauses=list(winner.clauses) if winner is not None else [],
            non_rule_summary=non_rule_summary,
        )


class MetadataPass:
    """Component to execute static rule matching logic prior to heavy ingestion."""

    @staticmethod
    def run(
        base_dir: str,
        items_to_sort: list,
        settings,
        db,
        callback=None,
        cancel_check=None,
        progress_callback=None,
        source_dirs=None,
        computed_hashes: dict[str, str] | None = None,
    ) -> list:
        """Run an initial sequential metadata pass to bypass text extraction for matching files."""
        if not base_dir and not source_dirs:
            return []

        from app.core.scanner import parse_item_identifier

        effective_callback = progress_callback or callback

        auto_quarantine_ratings = [
            r
            for r in (getattr(settings, "AUTO_QUARANTINE_RATINGS", None) or [])
            if isinstance(r, str) and r.strip()
        ]

        scope_bundle_cache: dict[
            str, tuple[Any, CompiledPolicySet, CompiledPolicySet, bool]
        ] = {}

        def _get_scope_bundle(
            root_dir: str,
        ) -> tuple[Any, CompiledPolicySet, CompiledPolicySet, bool]:
            cache_key = root_dir or ""
            cached = scope_bundle_cache.get(cache_key)
            if cached is not None:
                return cached
            scoped_cfg = (
                resolve_scoped_settings(settings, cache_key, fallback_to_global=True)
                if cache_key
                else settings
            )
            _, pre_pols, post_pols = _sort_and_partition_policies(scoped_cfg)
            compiled_pre_pols = PolicyEngine.compile_policies(pre_pols, is_sorted=True)
            compiled_post_pols = PolicyEngine.compile_policies(
                post_pols, is_sorted=True
            )
            raw_scoped_aq = (
                getattr(scoped_cfg, "AUTO_QUARANTINE_RATINGS", None)
                if scoped_cfg
                else None
            )
            scoped_aq = (
                [r for r in raw_scoped_aq if isinstance(r, str) and r.strip()]
                if isinstance(raw_scoped_aq, (list, tuple, set))
                else auto_quarantine_ratings
            )
            has_auto_quarantine = bool(scoped_aq)
            scoped_post_rules = _snapshot_scoped_post_tier_rules(scoped_cfg)
            bundle = (
                scoped_post_rules,
                compiled_pre_pols,
                compiled_post_pols,
                has_auto_quarantine,
            )
            scope_bundle_cache[cache_key] = bundle
            return bundle

        if db and hasattr(db, "worker"):
            from app.core.db import DBWorker

            if isinstance(getattr(db, "worker", None), DBWorker):
                worker_q = getattr(db.worker, "q", None)
                if worker_q is None or getattr(worker_q, "unfinished_tasks", 1) > 0:
                    with contextlib.suppress(RuntimeError, OSError):
                        db.worker.execute_write(lambda: None)

        use_metadata_query = False
        docs = []
        if db:
            meta_fn = getattr(db, "get_all_document_metadata", None)
            if callable(meta_fn):
                candidate_docs = meta_fn(
                    base_dir, source_dirs=source_dirs, verified_only=True
                )
                if isinstance(candidate_docs, (list, tuple)):
                    docs = candidate_docs
                    use_metadata_query = True
            if not use_metadata_query:
                docs = db.get_all_documents(base_dir, source_dirs=source_dirs)
        doc_ratings = (
            db.get_all_document_ratings(base_dir)
            if db and hasattr(db, "get_all_document_ratings")
            else {}
        )
        if not isinstance(doc_ratings, dict):
            doc_ratings = {}
        hash_to_target = {}
        rejected_by_doc: dict[str, set[str]] = {}
        for d in docs:
            if use_metadata_query:
                if len(d) < 3:
                    continue
                fp_raw, f_hash, verified_target = d[0], d[1], d[2]
            else:
                if len(d) < 4:
                    continue
                fp_raw, f_hash, verified_target = d[0], d[2], d[3]
            fp_key = str(fp_raw).replace("\\", "/")
            raw_t = str(verified_target) if verified_target else ""
            is_neg = (
                str(doc_ratings.get(fp_key, doc_ratings.get(fp_raw, "")))
                .lower()
                .startswith("negative")
            )
            if raw_t.startswith("!"):
                rej = raw_t[1:].strip().replace("\\", "/").strip("/").lower()
                if rej:
                    rejected_by_doc.setdefault(fp_key, set()).add(rej)
                continue
            if is_neg:
                if raw_t:
                    rej = raw_t.strip().replace("\\", "/").strip("/").lower()
                    if rej:
                        rejected_by_doc.setdefault(fp_key, set()).add(rej)
                continue
            if f_hash and verified_target:
                hash_to_target[f_hash] = verified_target

        bypassed_files = []
        docs_to_upsert = []
        ephemeral_by_root: dict[str, dict[str, str]] = {}
        touched_roots: set[str] = set()
        if base_dir:
            touched_roots.add(base_dir)
        if isinstance(source_dirs, (list, tuple, set)):
            for s_dir in source_dirs:
                if isinstance(s_dir, str) and s_dir:
                    touched_roots.add(s_dir)

        total_items = len(items_to_sort)
        for idx, item in enumerate(items_to_sort):
            if cancel_check and cancel_check():
                break

            progress_ratio = (idx + 1) / total_items if total_items > 0 else 1.0

            src_root, rel_p = parse_item_identifier(item, default_base_dir=base_dir)
            owning_root = src_root or base_dir or ""
            if owning_root:
                touched_roots.add(owning_root)
            scoped_settings, pre_pols, post_pols, has_auto_quarantine = (
                _get_scope_bundle(owning_root)
            )
            item_path = os.path.join(src_root, rel_p) if src_root else item
            try:
                if not os.path.isfile(item_path):
                    continue
                # Ensure the file is readable
                with open(item_path, "rb"):
                    pass
            except (OSError, PermissionError, FileNotFoundError) as e:
                logging.warning(
                    f"Could not read/process file {item_path} due to access errors: {e}"
                )
                continue

            file_hash: str | None = None

            def _ensure_file_hash(
                _item_path: str = item_path,
            ) -> str:
                nonlocal file_hash
                if file_hash is None:
                    norm_abs = os.path.normpath(os.path.abspath(_item_path))
                    existing_hash = (
                        computed_hashes.get(norm_abs)
                        if computed_hashes is not None
                        else None
                    )
                    if existing_hash:
                        file_hash = existing_hash
                    else:
                        file_hash = get_file_hash(_item_path)
                        if computed_hashes is not None and file_hash:
                            computed_hashes[norm_abs] = file_hash
                return file_hash

            _, ext = os.path.splitext(rel_p)
            is_supported = registry.is_supported(ext)
            eval_status = "[STATUS:STATIC]" if is_supported else "[STATUS:UNSUPPORTED]"

            fn_only_low = os.path.basename(rel_p).lower()
            norm_rel_p = rel_p.replace("\\", "/")
            rejected_set = rejected_by_doc.get(norm_rel_p, set())
            file_attrs = _LazyFileAttributes(item_path)
            (
                matched_from_policy,
                matched_target,
                matched_policy_action,
                pre_halted,
                unmatched_higher_content_policy,
            ) = _evaluate_metadata_policy_tier(
                pre_pols,
                item_path,
                eval_status,
                is_supported=is_supported,
                _attrs=file_attrs,
            )
            matched_from_pre_policy = matched_from_policy
            post_halted = False

            if not matched_from_policy and not pre_halted:
                tier, matched_target, pol_act, post_halted, post_defer = (
                    _evaluate_post_sensitivity_tiers(
                        item_path,
                        fn_only_low,
                        scoped_settings,
                        doc_text_lower=None,
                        defer_on_unmatched_keyword=is_supported,
                        allow_extension_category=(
                            not is_supported
                            or _is_screenshot_capture_filename(rel_p, ext.lower())
                        ),
                        skip_empty_target=True,
                        is_target_rejected=(
                            (lambda cand: _is_in_rejected_set(cand, rejected_set))
                            if rejected_set
                            else None
                        ),
                        evaluate_post_policies=(
                            (
                                lambda: _evaluate_metadata_policy_tier(
                                    post_pols,
                                    item_path,
                                    eval_status,
                                    is_supported=is_supported,
                                    _attrs=file_attrs,
                                )
                            )
                            if post_pols
                            else None
                        ),
                    )
                )
                if tier == "policy":
                    matched_from_policy = True
                    matched_policy_action = str(pol_act or "")
                if post_defer:
                    unmatched_higher_content_policy = True

            if matched_target and _is_in_rejected_set(matched_target, rejected_set):
                matched_target = None

            if (
                not matched_target
                and matched_policy_action not in ("unarchive", "trash")
                and not pre_halted
                and not post_halted
                and not unmatched_higher_content_policy
                and hash_to_target
            ):
                resolved_hash = _ensure_file_hash()
                if resolved_hash in hash_to_target:
                    cand_hist = hash_to_target[resolved_hash]
                    if not _is_in_rejected_set(cand_hist, rejected_set):
                        matched_target = cand_hist

            matched_static_rule = bool(
                matched_target or matched_policy_action in ("unarchive", "trash")
            )
            if matched_static_rule and (
                not is_supported
                or (
                    (matched_from_pre_policy or not has_auto_quarantine)
                    and matched_static_rule
                    and not unmatched_higher_content_policy
                )
            ):
                bypassed_files.append(item)
                ephemeral_by_root.setdefault(owning_root, {})[norm_rel_p] = (
                    _ensure_file_hash()
                )
                emit_progress(
                    effective_callback,
                    progress_or_update=progress_ratio,
                    stage=f"Bypassed {item} via rule match",
                    unit_count=idx + 1,
                    unit_type="files",
                )
            elif not is_supported:
                # Unsupported extension format without matching rules: mark as UNSUPPORTED and bypass heavy text extraction
                bypassed_files.append(item)
                docs_to_upsert.append(
                    (src_root, rel_p, _ensure_file_hash(), "[STATUS:UNSUPPORTED]")
                )
                emit_progress(
                    effective_callback,
                    progress_or_update=progress_ratio,
                    stage=f"Bypassed {item} (unsupported format)",
                    unit_count=idx + 1,
                    unit_type="files",
                )
            else:
                emit_progress(
                    effective_callback,
                    progress_or_update=progress_ratio,
                    stage=f"Scanning {item}",
                    unit_count=idx + 1,
                    unit_type="files",
                )

        if db is not None and hasattr(db, "_record_ephemeral_bypass"):
            db._record_ephemeral_bypass(ephemeral_by_root, touched_roots=touched_roots)

        if docs_to_upsert and db:
            db.upsert_documents(docs_to_upsert)

        return bypassed_files
