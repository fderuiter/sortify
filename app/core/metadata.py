"""Metadata pass for pre-evaluating files against rules before text extraction."""

import contextlib
import logging
import mimetypes
import os
import re
from collections.abc import Sequence
from typing import Any

from app.core.extractor import get_file_hash
from app.core.extractor_strategies import registry
from app.core.policy_engine import PolicyEngine, is_pre_learned_policy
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


def get_extension_category_target(item: str, settings) -> str | None:
    """Evaluate extension category mapping rules or MIME fallback categories for a file."""
    ext = os.path.splitext(item)[1].lower()
    if not ext:
        return None

    ext_no_dot = ext.lstrip(".")

    # 1. User-configured EXTENSION_CATEGORIES setting
    ext_categories = getattr(settings, "EXTENSION_CATEGORIES", {})
    if isinstance(ext_categories, dict):
        if ext in ext_categories and isinstance(ext_categories[ext], str):
            return ext_categories[ext]
        if ext_no_dot in ext_categories and isinstance(ext_categories[ext_no_dot], str):
            return ext_categories[ext_no_dot]
        for cat_folder, ext_list in ext_categories.items():
            if not isinstance(cat_folder, str):
                continue
            if _match_extension_in_collection(ext, ext_no_dot, ext_list):
                return cat_folder
            if isinstance(ext_list, dict):
                for sub_folder, sub_exts in ext_list.items():
                    if isinstance(sub_folder, str) and _match_extension_in_collection(
                        ext, ext_no_dot, sub_exts
                    ):
                        return f"{cat_folder.rstrip('/')}/{sub_folder.lstrip('/')}"

    # 2. Screenshot capture filename detection before generic Images fallback
    if _is_screenshot_capture_filename(item, ext):
        return "Screenshots"

    # 3. Built-in default extension mapping (runs before MIME zip/archive fallback)
    if ext in DEFAULT_EXTENSION_CATEGORIES:
        return DEFAULT_EXTENSION_CATEGORIES[ext]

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
        active_policies = PolicyEngine.sort_policies(valid_policies)
    else:
        active_policies = sorted_policies

    pre_learned_policies = [p for p in active_policies if is_pre_learned_policy(p)]
    post_learned_policies = [p for p in active_policies if not is_pre_learned_policy(p)]
    abs_fp = file_path if file_path and os.path.isfile(file_path) else None

    def _apply_matched_policy(pol: Any) -> tuple[str | None, bool]:
        m_target: str | None = None
        m_action = False
        if pol is not None:
            raw_target = pol.get("target_path")
            if raw_target:
                m_target = str(raw_target)
            raw_action = pol.get("action")
            if raw_action:
                m_action = PolicyEngine.validate_policy_action(str(raw_action))
        return m_target, m_action

    eval_out = PolicyEngine.evaluate_policies(
        file_path,
        "",
        static_status,
        pre_learned_policies,
        return_halting=True,
        is_sorted=True,
        abs_file_path=abs_fp,
    )
    matched_policy, halt_evaluation = (
        eval_out if isinstance(eval_out, tuple) else (eval_out, False)
    )
    matched_target, matched_action = _apply_matched_policy(matched_policy)

    if not halt_evaluation and not matched_target and not matched_action:
        learned_rules = getattr(settings, "LEARNED_RULES", {}) if settings else {}
        if isinstance(learned_rules, dict) and learned_rules:
            for keyword, target_folder in learned_rules.items():
                if not target_folder:
                    continue
                if matches_learned_rule_pattern(str(keyword), fn_lower):
                    matched_target = str(target_folder)
                    break

    if (
        not halt_evaluation
        and not matched_target
        and not matched_action
        and post_learned_policies
    ):
        post_out = PolicyEngine.evaluate_policies(
            file_path,
            "",
            static_status,
            post_learned_policies,
            return_halting=True,
            is_sorted=True,
            abs_file_path=abs_fp,
        )
        post_policy, post_halt = (
            post_out if isinstance(post_out, tuple) else (post_out, False)
        )
        matched_target, matched_action = _apply_matched_policy(post_policy)
        if post_halt:
            halt_evaluation = True

    if not halt_evaluation and not matched_target and not matched_action:
        kw_rules = getattr(settings, "KEYWORD_RULES", {}) if settings else {}
        if isinstance(kw_rules, dict):
            for keyword, target_folder in kw_rules.items():
                kw_str = str(keyword)
                if not kw_str.strip() or not target_folder:
                    continue
                if kw_str.lower() in fn_lower:
                    matched_target = str(target_folder)
                    break
                if is_supported and defer_content_inspection:
                    halt_evaluation = True
                    break

    if (
        not halt_evaluation
        and not matched_target
        and not matched_action
        and check_extension_categories
    ):
        matched_target = get_extension_category_target(file_path, settings)

    return matched_target, matched_action, halt_evaluation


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

        def _policy_field(pol: object, key: str, default: object = "") -> object:
            return (
                pol.get(key, default)
                if isinstance(pol, dict)
                else getattr(pol, key, default)
            )

        scope_bundle_cache: dict[str, tuple[Any, list[Any], bool]] = {}

        def _get_scope_bundle(root_dir: str) -> tuple[Any, list[Any], bool]:
            cache_key = root_dir or ""
            cached = scope_bundle_cache.get(cache_key)
            if cached is not None:
                return cached
            scoped_cfg = (
                resolve_scoped_settings(settings, cache_key, fallback_to_global=True)
                if cache_key
                else settings
            )
            raw_policies = getattr(scoped_cfg, "POLICIES", []) if scoped_cfg else []
            valid_pols = (
                [
                    p
                    for p in (raw_policies or [])
                    if isinstance(p, dict) or hasattr(p, "model_dump")
                ]
                if isinstance(raw_policies, (list, tuple))
                else []
            )
            sorted_pols = PolicyEngine.sort_policies(valid_pols)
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
            bundle = (scoped_cfg, sorted_pols, has_auto_quarantine)
            scope_bundle_cache[cache_key] = bundle
            return bundle

        if db and hasattr(db, "worker"):
            from app.core.db import DBWorker

            if isinstance(getattr(db, "worker", None), DBWorker):
                worker_q = getattr(db.worker, "q", None)
                if worker_q is None or getattr(worker_q, "unfinished_tasks", 1) > 0:
                    with contextlib.suppress(RuntimeError, OSError):
                        db.worker.execute_write(lambda: None)

        docs = db.get_all_documents(base_dir, source_dirs=source_dirs) if db else []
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
            if len(d) >= 4:
                fp_key = str(d[0]).replace("\\", "/")
                raw_t = str(d[3]) if d[3] else ""
                is_neg = (
                    str(doc_ratings.get(fp_key, doc_ratings.get(d[0], "")))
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
                if d[2] and d[3]:
                    hash_to_target[d[2]] = d[3]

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
            scoped_settings, sorted_policies, has_auto_quarantine = _get_scope_bundle(
                owning_root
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

            file_hash = get_file_hash(item_path)
            _, ext = os.path.splitext(rel_p)
            is_supported = registry.is_supported(ext)
            eval_status = "[STATUS:STATIC]" if is_supported else "[STATUS:UNSUPPORTED]"

            matched_target = None
            matched_policy_action = ""
            matched_from_policy = False
            matched_from_pre_policy = False
            unmatched_higher_content_policy = False

            fn_only_low = os.path.basename(rel_p).lower()
            norm_rel_p = rel_p.replace("\\", "/")
            rejected_set = rejected_by_doc.get(norm_rel_p, set())
            pre_pols = [p for p in sorted_policies if is_pre_learned_policy(p)]
            post_pols = [p for p in sorted_policies if not is_pre_learned_policy(p)]
            pre_halted = False
            post_halted = False
            for pol_cand in pre_pols:
                if not _policy_field(pol_cand, "enabled", True):
                    continue
                if PolicyEngine.match_policy(
                    pol_cand,
                    item_path,
                    "",
                    eval_status,
                    abs_file_path=item_path,
                ):
                    matched_from_policy = True
                    matched_from_pre_policy = True
                    raw_t = _policy_field(pol_cand, "target_path", "")
                    if raw_t:
                        matched_target = str(raw_t)
                    matched_policy_action = str(
                        _policy_field(pol_cand, "action", "") or ""
                    ).lower()
                    break
                if is_supported and PolicyEngine.rule_inspects_content(pol_cand):
                    unmatched_higher_content_policy = True
                    pre_halted = True
                    break
                if _policy_field(pol_cand, "halting", False):
                    pre_halted = True
                    break

            if not matched_from_policy and not pre_halted:
                matched_from_learned = False
                learned_cfg = (
                    getattr(scoped_settings, "LEARNED_RULES", {})
                    if scoped_settings
                    else {}
                )
                if isinstance(learned_cfg, dict) and learned_cfg:
                    for l_kw, l_target in learned_cfg.items():
                        if not l_target:
                            continue
                        lt_clean = str(l_target).replace("\\", "/").strip("/").lower()
                        if lt_clean in rejected_set or (
                            lt_clean.split("/")[0] in rejected_set
                        ):
                            continue
                        if matches_learned_rule_pattern(str(l_kw), fn_only_low):
                            matched_from_learned = True
                            matched_target = str(l_target)
                            break

                if not matched_from_learned:
                    for pol_cand in post_pols:
                        if not _policy_field(pol_cand, "enabled", True):
                            continue
                        if PolicyEngine.match_policy(
                            pol_cand,
                            item_path,
                            "",
                            eval_status,
                            abs_file_path=item_path,
                        ):
                            matched_from_policy = True
                            raw_t = _policy_field(pol_cand, "target_path", "")
                            if raw_t:
                                matched_target = str(raw_t)
                            matched_policy_action = str(
                                _policy_field(pol_cand, "action", "") or ""
                            ).lower()
                            break
                        if is_supported and PolicyEngine.rule_inspects_content(
                            pol_cand
                        ):
                            unmatched_higher_content_policy = True
                            post_halted = True
                            break
                        if _policy_field(pol_cand, "halting", False):
                            post_halted = True
                            break

                if (
                    not matched_from_learned
                    and not matched_from_policy
                    and not post_halted
                    and not unmatched_higher_content_policy
                ):
                    kw_halted = False
                    kw_cfg = (
                        getattr(scoped_settings, "KEYWORD_RULES", {})
                        if scoped_settings
                        else {}
                    )
                    if isinstance(kw_cfg, dict) and kw_cfg:
                        for kw_k, kw_target in kw_cfg.items():
                            kw_str = str(kw_k)
                            if not kw_str.strip() or not kw_target:
                                continue
                            kt_clean = (
                                str(kw_target).replace("\\", "/").strip("/").lower()
                            )
                            if kt_clean in rejected_set or (
                                kt_clean.split("/")[0] in rejected_set
                            ):
                                continue
                            if kw_str.lower() in fn_only_low:
                                matched_target = str(kw_target)
                                break
                            if is_supported:
                                unmatched_higher_content_policy = True
                                kw_halted = True
                                break
                    if (
                        not matched_target
                        and (
                            not is_supported
                            or _is_screenshot_capture_filename(rel_p, ext.lower())
                        )
                        and not kw_halted
                    ):
                        matched_target = get_extension_category_target(
                            item_path, scoped_settings
                        )

            if matched_target:
                mt_clean = str(matched_target).replace("\\", "/").strip("/").lower()
                if mt_clean in rejected_set or (mt_clean.split("/")[0] in rejected_set):
                    matched_target = None

            if (
                not matched_target
                and matched_policy_action not in ("unarchive", "trash")
                and not pre_halted
                and not post_halted
                and not unmatched_higher_content_policy
                and file_hash in hash_to_target
            ):
                cand_hist = hash_to_target[file_hash]
                ch_clean = str(cand_hist).replace("\\", "/").strip("/").lower()
                if ch_clean not in rejected_set and (
                    ch_clean.split("/")[0] not in rejected_set
                ):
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
                ephemeral_by_root.setdefault(owning_root, {})[norm_rel_p] = file_hash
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
                    (src_root, rel_p, file_hash, "[STATUS:UNSUPPORTED]")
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
