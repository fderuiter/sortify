"""Plan tree rendering, search filtering and the inspector panel for the TUI."""

import contextlib
import logging
import os
import posixpath
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, NamedTuple

from rich.text import Text
from textual import work
from textual.app import ScreenStackError
from textual.widgets import Input, Static, Tree
from textual.widgets.tree import TreeNode
from textual.worker import get_current_worker

from app.core.path_utils import _is_absolute_path
from app.ui.markup_utils import (
    escape_textual_markup,
    format_file_inspector_lines,
    format_folder_inspector_lines,
    format_routing_explanation_lines,
)
from app.ui.protocols import TUIHostProtocol
from app.ui.widgets.path_diff import (
    format_folder_path_comparison,
    format_side_by_side_path_comparison,
)

logger = logging.getLogger(__name__)

_ROW_PREFIX_RE = re.compile(r"^\[[●◐x ]\]\s+(?:\[(?:✓|~|EXCLUDED)\]\s+)?")


def resolve_file_selection_id(
    host: TUIHostProtocol,
    file_info: Mapping[str, Any],
    file_key: str = "",
    folder: str = "",
) -> str:
    """Resolve a canonical path identifier for ``selected_paths`` and ``excluded_paths``."""
    eff_key = str(file_key or file_info.get("key") or "")
    eff_folder = str(folder or file_info.get("folder") or "")
    raw_fp = str(file_info.get("filepath") or "")
    if not raw_fp:
        raw_fp = TreeViewMixin._resolve_file_source_path(
            host, file_info, eff_key, eff_folder
        )
    if raw_fp:
        return os.path.normpath(raw_fp).replace("\\", "/")
    raw_sp = str(file_info.get("source_path") or "")
    if raw_sp:
        return os.path.normpath(raw_sp).replace("\\", "/")
    return f"{eff_folder}/{eff_key}".strip("/")


def compute_routing_badge(file_info: Mapping[str, Any]) -> tuple[str, str]:
    """Return ``(routing_badge, route_token)`` for a planned file dictionary."""
    routed_by = str(file_info.get("routed_by") or "").strip().lower()
    has_policy_prio = file_info.get("policy_priority") is not None
    if routed_by == "jev_classifier" or file_info.get("is_jev"):
        return "[CLASSIFIER]", "classifier"
    if has_policy_prio or routed_by in {
        "policy",
        "compliance",
        "override",
        "action",
        "unarchive",
        "duplicate",
        "secret",
        "credential",
        "age",
        "modified_date",
        "created_date",
        "exif_date",
        "size",
    }:
        return "[POLICY]", "policy"
    if routed_by == "keyword":
        return "[KEYWORD]", "keyword"
    if routed_by == "learned":
        return "[LEARNED]", "learned"
    if routed_by == "pattern":
        return "[PATTERN]", "pattern"
    if routed_by == "extension_category":
        return "[EXT]", "ext"
    if routed_by == "historical":
        return "[HIST]", "hist"
    if routed_by == "similarity":
        return "[SIM]", "sim"
    if routed_by == "existing_folder":
        return "[FOLDER]", "folder"
    if routed_by == "fallback":
        return "[FALLBACK]", "fallback"
    return "[CLUSTER]", "cluster"


def _is_structured_tree_query(query: str) -> bool:
    """Return True when ``query`` uses structured prefixes, OR clauses, or negation."""
    if not query:
        return False
    if "|" in query or query.startswith("!") or " !" in query:
        return True
    return any(prefix in query for prefix in ("status:", "route:", "ext:"))


def _query_depends_on_selection(query: str) -> bool:
    """Return True when normalized ``query`` can match or exclude files based on selection state."""
    if not query:
        return False
    for clause in query.split("|"):
        for raw_tok in clause.split():
            tok = raw_tok.lstrip("!").strip()
            if not tok:
                continue
            if tok.startswith("status:"):
                val = tok[7:].strip().strip("[]").replace("-", "_").replace(" ", "_")
                if val and val in "selected":
                    return True
            elif tok.startswith(("route:", "ext:")):
                continue
            elif tok in "[●] selected":
                return True
    return False


def _positive_term_matches_file(term: str, file_ctx: Mapping[str, Any]) -> bool:
    """Evaluate a single positive search token against precomputed ``file_ctx``."""
    if term.startswith("status:"):
        val = term[7:].strip().strip("[]").replace("-", "_").replace(" ", "_")
        if not val:
            return True
        status_tokens: set[str] = file_ctx["status_tokens"]
        return val in status_tokens or any(val in tok for tok in status_tokens)
    if term.startswith("route:"):
        val = term[6:].strip().strip("[]")
        if not val:
            return True
        route_tokens: set[str] = file_ctx["route_tokens"]
        return val in route_tokens or any(val in tok for tok in route_tokens)
    if term.startswith("ext:"):
        val = term[4:].strip().lstrip(".")
        if not val:
            return True
        exts: set[str] = file_ctx["exts"]
        return val in exts
    blob: str = file_ctx["searchable_blob"]
    return term in blob


def _clause_matches_file(clause: str, file_ctx: Mapping[str, Any]) -> bool:
    """Evaluate a single AND-conjoined search clause against ``file_ctx``."""
    if not clause:
        return True
    has_operators = (
        clause.startswith("!")
        or " !" in clause
        or any(prefix in clause for prefix in ("status:", "route:", "ext:"))
    )
    blob: str = file_ctx["searchable_blob"]
    if not has_operators and clause in blob:
        return True
    terms = [tok for tok in clause.split() if tok]
    for tok in terms:
        if tok.startswith("!") and len(tok) > 1:
            if _positive_term_matches_file(tok[1:], file_ctx):
                return False
        elif tok == "!":
            continue
        elif not _positive_term_matches_file(tok, file_ctx):
            return False
    return True


def _file_matches_tree_query(query: str, file_ctx: Mapping[str, Any]) -> bool:
    """Evaluate full search query (supporting ``|``, ``!``, ``status:``, ``route:``, ``ext:``)."""
    clauses = [c.strip() for c in query.split("|") if c.strip()]
    if not clauses:
        return True
    return any(_clause_matches_file(clause, file_ctx) for clause in clauses)


def _collect_visual_selected_file_ids(
    host: TUIHostProtocol,
    matching_ids: set[int] | None = None,
    query: str | None = None,
) -> set[int]:
    """Collect ``id(file_info)`` for files spanned by ``host.visual_selected_nodes``."""
    ids: set[int] = set()
    if not getattr(host, "visual_select_active", False):
        return ids
    eff_query = host._get_current_search_query() if query is None else query
    for node in getattr(host, "visual_selected_nodes", ()) or ():
        data = getattr(node, "data", None)
        if not isinstance(data, dict):
            continue
        if data.get("is_file"):
            info = data.get("info")
            if isinstance(info, dict):
                ids.add(id(info))
        else:
            info_dict = data.get("info")
            if isinstance(info_dict, dict):
                for fi in host._collect_visible_file_nodes_from_dict(
                    info_dict,
                    current_folder=str(data.get("folder") or ""),
                    query=eff_query,
                    matching_ids=matching_ids,
                ):
                    ids.add(id(fi))
    return ids


class PathLookupIndex(NamedTuple):
    """Pre-indexed lookup sets for exact O(1) file path and basename matching."""

    paths: set[str]
    basenames: set[str]

    def __contains__(self, item: object) -> bool:
        """Check if a path, basename, or separator-normalized variant exists in the index."""
        if not isinstance(item, str) or not item:
            return False
        return (
            item in self.paths
            or item in self.basenames
            or item.replace("\\", "/") in self.paths
            or item.replace("/", "\\") in self.paths
        )

    @classmethod
    def _coerce(cls, index: tuple[set[str], set[str]]) -> "PathLookupIndex":
        """Return ``index`` as a ``PathLookupIndex``, wrapping plain 2-tuples."""
        if isinstance(index, cls):
            return index
        return cls(paths=index[0], basenames=index[1])

    def _matches_path(self, raw_path: str | None) -> bool:
        """Check whether normalized or absolute variants of ``raw_path`` exist in ``self.paths``."""
        if not raw_path or not self.paths:
            return False
        norm_p = os.path.normpath(raw_path)
        if norm_p in self.paths or norm_p.replace("\\", "/") in self.paths:
            return True
        abs_p = os.path.normpath(os.path.abspath(raw_path))
        return abs_p in self.paths or abs_p.replace("\\", "/") in self.paths

    def _matches_node(self, filepath: str | None, key: str | None) -> bool:
        """Check whether ``filepath`` matches ``self.paths`` or ``norm_key`` is in the index."""
        if self._matches_path(filepath):
            return True
        norm_key = os.path.normpath(key) if key else ""
        return norm_key in self

    def _matches_collision(
        self,
        file_info: Mapping[str, Any],
        target_path: str | None,
        filepath: str | None,
        key: str | None,
    ) -> bool:
        """Check collision flags, ``target_path``, ``filepath``, and ``key`` against the index."""
        return bool(
            file_info.get("collision")
            or file_info.get("has_collision")
            or file_info.get("is_collision")
            or self._matches_path(target_path)
            or self._matches_node(filepath, key)
        )


@dataclass(slots=True)
class _TreeRenderContext:
    """Stateless per-render invariants and precomputed folder/file metadata."""

    crit_lookup: PathLookupIndex
    warn_lookup: PathLookupIndex
    col_lookup: PathLookupIndex
    invalid_locks: dict[str, Any]
    visual_file_ids: set[int]
    expansion_memory: dict[str, bool]
    matching_ids: set[int] | None
    folder_counts: dict[int, tuple[int, int, int]]
    file_selection_ids: dict[int, str]
    root_counts: tuple[int, int, int]
    visible_counts: tuple[int, int]
    all_files: list[dict[str, Any]]
    file_id_to_info: dict[int, dict[str, Any]] = field(default_factory=dict)
    file_id_to_ancestors: dict[int, tuple[int, ...]] = field(default_factory=dict)
    effective_selected_ids: set[int] = field(default_factory=set)
    file_id_to_node: dict[int, TreeNode[Any]] = field(default_factory=dict)
    folder_id_to_node: dict[int, TreeNode[Any]] = field(default_factory=dict)


@dataclass(slots=True)
class _TreeSelectionIndex:
    """Render-scoped cache enabling O(k + depth) incremental selection marker refreshes."""

    plan_id: int
    plan_top_len: int
    tree_root: TreeNode[Any]
    query: str
    matching_ids: set[int] | None
    file_selection_ids: dict[int, str]
    pid_to_file_ids: dict[str, list[int]]
    file_id_to_info: dict[int, dict[str, Any]]
    file_id_to_ancestors: dict[int, tuple[int, ...]]
    file_id_to_node: dict[int, TreeNode[Any]]
    folder_id_to_node: dict[int, TreeNode[Any]]
    folder_counts: dict[int, tuple[int, int, int]]
    root_counts: tuple[int, int, int]
    visible_counts: tuple[int, int]
    last_selected_paths: set[str]
    last_excluded_paths: set[str]
    last_visual_file_ids: set[int]
    last_effective_selected_ids: set[int]


def _build_selection_index(
    *,
    plan_dict: dict[str, Any],
    tree_root: TreeNode[Any],
    query: str,
    matching_ids: set[int] | None,
    file_selection_ids: dict[int, str],
    file_id_to_info: dict[int, dict[str, Any]],
    file_id_to_ancestors: dict[int, tuple[int, ...]],
    file_id_to_node: dict[int, TreeNode[Any]],
    folder_id_to_node: dict[int, TreeNode[Any]],
    folder_counts: dict[int, tuple[int, int, int]],
    root_counts: tuple[int, int, int],
    visible_counts: tuple[int, int],
    selected_paths: set[str],
    excluded_paths: set[str],
    visual_file_ids: set[int],
    effective_selected_ids: set[int],
) -> _TreeSelectionIndex:
    """Construct a render-scoped ``_TreeSelectionIndex`` from precomputed tree state."""
    pid_to_file_ids: dict[str, list[int]] = {}
    for file_id, pid in file_selection_ids.items():
        if file_id in file_id_to_info:
            pid_to_file_ids.setdefault(pid, []).append(file_id)
    return _TreeSelectionIndex(
        plan_id=id(plan_dict),
        plan_top_len=len(plan_dict),
        tree_root=tree_root,
        query=query,
        matching_ids=matching_ids,
        file_selection_ids=file_selection_ids,
        pid_to_file_ids=pid_to_file_ids,
        file_id_to_info=file_id_to_info,
        file_id_to_ancestors=file_id_to_ancestors,
        file_id_to_node=file_id_to_node,
        folder_id_to_node=folder_id_to_node,
        folder_counts=folder_counts,
        root_counts=root_counts,
        visible_counts=visible_counts,
        last_selected_paths=set(selected_paths),
        last_excluded_paths=set(excluded_paths),
        last_visual_file_ids=set(visual_file_ids),
        last_effective_selected_ids=set(effective_selected_ids),
    )


def _get_valid_selection_index_for_plan(
    host: TUIHostProtocol,
) -> _TreeSelectionIndex | None:
    """Return the cached ``_TreeSelectionIndex`` when it still matches ``host.plan``."""
    cache = getattr(host, "_tree_selection_index", None)
    plan_dict = getattr(host, "plan", None)
    if (
        isinstance(cache, _TreeSelectionIndex)
        and isinstance(plan_dict, dict)
        and plan_dict
        and cache.plan_id == id(plan_dict)
        and cache.plan_top_len == len(plan_dict)
    ):
        return cache
    return None


def _update_file_node_prefix(node: TreeNode[Any], is_sel: bool, is_inc: bool) -> bool:
    """Update a file ``TreeNode`` label prefix in place, preserving Text styles and spans."""
    plain_txt = node.label.plain if isinstance(node.label, Text) else str(node.label)
    new_prefix = f"{'[●]' if is_sel else '[ ]'} {'[✓]' if is_inc else '[EXCLUDED]'} "
    updated_txt = _ROW_PREFIX_RE.sub(new_prefix, plain_txt, count=1)
    if updated_txt == plain_txt:
        return False
    styles = list(node.label.spans) if isinstance(node.label, Text) else None
    base_style = node.label.style if isinstance(node.label, Text) else ""
    new_label = Text(updated_txt, style=base_style)
    if styles and len(updated_txt) == len(plain_txt):
        for sp in styles:
            new_label.stylize(sp.style, sp.start, sp.end)
    node.label = new_label
    return True


def _update_folder_node_prefix(
    node: TreeNode[Any], total_files: int, sel_c: int, inc_c: int
) -> bool:
    """Update a folder ``TreeNode`` label prefix in place from aggregate counts."""
    if total_files <= 0:
        return False
    plain_txt = node.label.plain if isinstance(node.label, Text) else str(node.label)
    f_sel = "[●]" if sel_c == total_files else ("[◐]" if sel_c > 0 else "[ ]")
    if inc_c == total_files:
        f_inc = "[✓]"
    elif inc_c > 0:
        f_inc = "[~]"
    else:
        f_inc = "[EXCLUDED]"
    updated_txt = _ROW_PREFIX_RE.sub(f"{f_sel} {f_inc} ", plain_txt, count=1)
    if updated_txt == plain_txt:
        return False
    base_style = node.label.style if isinstance(node.label, Text) else ""
    node.label = Text(updated_txt, style=base_style)
    return True


class TreeViewMixin:
    """Render the plan tree, filter it by search query and fill the inspector."""

    _tree_expansion_memory: dict[str, bool] | None = None
    _last_cursor_key: str | None = None

    def _build_path_lookup_index(
        self: TUIHostProtocol, paths: Any | None = None
    ) -> PathLookupIndex:
        """Build sets of normalized paths and filename basenames from input path collections.

        Pre-indexes path variants (raw, normalized, POSIX, Windows, absolute, and base_dir-joined)
        and filename basenames so subsequent node styling and building can perform exact O(1)
        set membership lookups without running synchronous generator scans over collections.
        """
        indexed_paths: set[str] = set()
        indexed_basenames: set[str] = set()

        if not paths:
            return PathLookupIndex(paths=indexed_paths, basenames=indexed_basenames)

        if isinstance(paths, (str, bytes, os.PathLike)):
            items = [paths]
        elif not hasattr(paths, "__iter__"):
            return PathLookupIndex(paths=indexed_paths, basenames=indexed_basenames)
        else:
            items = paths

        base_dir = getattr(self, "base_dir", None)

        for item in items:
            if item is None:
                continue
            p_str = str(item).strip()
            if not p_str:
                continue

            # Normalized path variants
            norm_p = os.path.normpath(p_str)
            posix_p = p_str.replace("\\", "/")
            norm_posix_p = os.path.normpath(posix_p)
            win_p = p_str.replace("/", "\\")
            norm_win_p = os.path.normpath(win_p)

            indexed_paths.add(p_str)
            indexed_paths.add(norm_p)
            indexed_paths.add(posix_p)
            indexed_paths.add(norm_posix_p)
            indexed_paths.add(win_p)
            indexed_paths.add(norm_win_p)

            try:
                abs_p = os.path.normpath(os.path.abspath(p_str))
                indexed_paths.add(abs_p)
                indexed_paths.add(abs_p.replace("\\", "/"))
                indexed_paths.add(abs_p.replace("/", "\\"))
            except Exception:
                pass

            if base_dir:
                try:
                    if not _is_absolute_path(p_str):
                        joined = os.path.normpath(os.path.join(base_dir, p_str))
                        indexed_paths.add(joined)
                        indexed_paths.add(joined.replace("\\", "/"))
                        indexed_paths.add(joined.replace("/", "\\"))
                        indexed_paths.add(os.path.normpath(os.path.abspath(joined)))
                except Exception:
                    pass

            # Basename extraction
            clean = p_str.rstrip("/\\")
            if clean:
                clean_posix = clean.replace("\\", "/")
                basename = clean_posix.rsplit("/", 1)[-1]
                if basename:
                    indexed_basenames.add(basename)
                    indexed_basenames.add(os.path.normpath(basename))

        return PathLookupIndex(paths=indexed_paths, basenames=indexed_basenames)

    def _resolve_node_target_path(
        self: TUIHostProtocol,
        file_info: Mapping[str, Any],
        folder: str,
        file_key: str,
    ) -> str | None:
        """Resolve destination path for a file node while preserving Windows drive separators."""
        override_dir = file_info.get("destination_override")
        eff_folder = str(override_dir) if override_dir else folder
        target_filename = str(file_info.get("target_filename") or file_key)
        if eff_folder and _is_absolute_path(eff_folder):
            if re.match(r"^[a-zA-Z]:[/\\]", eff_folder):
                sep = "\\" if "\\" in eff_folder else "/"
                return f"{eff_folder.rstrip('/\\')}{sep}{target_filename}"
            return os.path.normpath(os.path.join(eff_folder, target_filename))
        base_dir = getattr(self, "base_dir", None)
        if base_dir:
            return os.path.normpath(os.path.join(base_dir, eff_folder, target_filename))
        if eff_folder:
            return os.path.normpath(os.path.join(eff_folder, target_filename))
        return None

    def _resolve_file_source_path(
        self: TUIHostProtocol,
        file_info: Mapping[str, Any],
        file_key: str,
        current_folder: str = "",
    ) -> str:
        """Resolve real source path for a plan file node without fabricating destination folders."""
        raw_fp = file_info.get("filepath")
        if raw_fp is not None and str(raw_fp).strip():
            return str(raw_fp)

        raw_root = file_info.get("source_root")
        s_root = str(raw_root).strip() if raw_root is not None else ""

        raw_rel = file_info.get("relative_source")
        rel_src = str(raw_rel).strip() if raw_rel is not None else ""
        if "::" in rel_src:
            parsed_root, rel_src = rel_src.split("::", 1)
            if not s_root:
                s_root = parsed_root

        raw_sp = file_info.get("source_path")
        sp_str = str(raw_sp).strip() if raw_sp is not None else ""
        if "::" in sp_str:
            parsed_root, sp_str = sp_str.split("::", 1)
            if not s_root:
                s_root = parsed_root

        clean_key = str(file_key) if file_key else ""
        if "::" in clean_key:
            parsed_root, clean_key = clean_key.split("::", 1)
            if not s_root:
                s_root = parsed_root

        base_dir = str(getattr(self, "base_dir", "") or "")
        eff_base = s_root or base_dir
        folder_posix = (
            current_folder.replace("\\", "/")
            if current_folder and current_folder != "(Root)"
            else ""
        )

        if rel_src:
            rel_posix = rel_src.replace("\\", "/")
            if _is_absolute_path(rel_src):
                return posixpath.normpath(rel_posix)

            has_parent_seg = rel_posix == ".." or rel_posix.startswith("../")
            if eff_base:
                eff_posix = eff_base.replace("\\", "/")
                root_cand = posixpath.normpath(posixpath.join(eff_posix, rel_posix))
                if folder_posix:
                    folder_cand = posixpath.normpath(
                        posixpath.join(eff_posix, folder_posix, rel_posix)
                    )
                    if os.path.lexists(root_cand) and os.path.normcase(
                        os.path.abspath(root_cand)
                    ) != os.path.normcase(os.path.abspath(folder_cand)):
                        return root_cand
                    if os.path.lexists(folder_cand):
                        return folder_cand
                    if os.path.lexists(root_cand):
                        return root_cand
                    if sp_str:
                        sp_posix = sp_str.replace("\\", "/")
                        sp_cand = posixpath.normpath(
                            sp_posix
                            if _is_absolute_path(sp_str)
                            else posixpath.join(eff_posix, sp_posix)
                        )
                        if os.path.lexists(sp_cand) or not has_parent_seg:
                            return sp_cand
                    return folder_cand if has_parent_seg else root_cand

                if os.path.lexists(root_cand):
                    return root_cand
                if has_parent_seg:
                    if sp_str:
                        sp_posix = sp_str.replace("\\", "/")
                        return posixpath.normpath(
                            sp_posix
                            if _is_absolute_path(sp_str)
                            else posixpath.join(eff_posix, sp_posix)
                        )
                    if clean_key:
                        key_cand = posixpath.normpath(
                            posixpath.join(eff_posix, clean_key.replace("\\", "/"))
                        )
                        if os.path.lexists(key_cand):
                            return key_cand
                return root_cand

            if has_parent_seg:
                if folder_posix:
                    rel_cand = posixpath.normpath(
                        posixpath.join(folder_posix, rel_posix)
                    )
                    if rel_cand not in ("", ".") and not (
                        rel_cand == ".." or rel_cand.startswith("../")
                    ):
                        return rel_cand
            else:
                return posixpath.normpath(rel_posix)

        if sp_str:
            sp_posix = sp_str.replace("\\", "/")
            if _is_absolute_path(sp_str):
                return posixpath.normpath(sp_posix)
            if eff_base:
                return posixpath.normpath(
                    posixpath.join(eff_base.replace("\\", "/"), sp_posix)
                )
            return posixpath.normpath(sp_posix)

        if not clean_key:
            return ""
        key_posix = clean_key.replace("\\", "/")
        if _is_absolute_path(clean_key):
            return posixpath.normpath(key_posix)
        if eff_base:
            return (Path(eff_base.replace("\\", "/")) / key_posix).as_posix()
        return posixpath.normpath(key_posix)

    def _enrich_file_info_in_place(
        self: TUIHostProtocol,
        file_info: dict[str, Any],
        file_key: str,
        current_folder: str = "",
    ) -> dict[str, Any]:
        """Populate missing ``key``, ``folder``, and ``filepath`` metadata on ``file_info`` in place."""
        if not file_info.get("key") and file_key:
            file_info["key"] = file_key
        eff_folder = str(file_info.get("folder") or current_folder)
        if "folder" not in file_info or (
            not file_info.get("folder") and current_folder
        ):
            file_info["folder"] = eff_folder
        if not file_info.get("filepath"):
            eff_key = str(file_info.get("key") or file_key)
            file_info["filepath"] = TreeViewMixin._resolve_file_source_path(
                self, file_info, eff_key, eff_folder
            )
        return file_info

    def _get_plan_invalid_locks(self: TUIHostProtocol) -> dict[str, Any]:
        """Extract the ``invalid_locks`` mapping from ``SortingPlan`` or ``dict`` plans."""
        plan = getattr(self, "plan", None)
        invalid_locks = getattr(plan, "invalid_locks", None) or {}
        if not invalid_locks and isinstance(plan, dict):
            invalid_locks = plan.get("invalid_locks", {}) or {}
        return invalid_locks if isinstance(invalid_locks, dict) else {}

    @staticmethod
    def _invalid_lock_candidates(
        filepath: str | None, key: str | None
    ) -> tuple[str, ...]:
        """Build up to 4 normalized lookup keys for ``invalid_locks`` checks."""
        candidates: list[str] = []
        if filepath:
            candidates.append(filepath)
        if key:
            candidates.append(key)
        if filepath:
            candidates.append(filepath.replace("\\", "/"))
            candidates.append(os.path.normpath(filepath))
        return tuple(candidates)

    def _has_invalid_lock(
        self: TUIHostProtocol,
        filepath: str | None,
        key: str | None,
        invalid_locks: Mapping[str, Any] | None = None,
    ) -> bool:
        """Check whether any of the 4 path variants exists in ``invalid_locks``."""
        locks = (
            TreeViewMixin._get_plan_invalid_locks(self)
            if invalid_locks is None
            else invalid_locks
        )
        if not locks:
            return False
        return any(
            candidate in locks
            for candidate in TreeViewMixin._invalid_lock_candidates(filepath, key)
        )

    def _get_invalid_lock_error(
        self: TUIHostProtocol,
        filepath: str | None,
        key: str | None,
        invalid_locks: Mapping[str, Any] | None = None,
    ) -> str | None:
        """Return the first truthy ``invalid_locks`` error across 4 path variants."""
        locks = (
            TreeViewMixin._get_plan_invalid_locks(self)
            if invalid_locks is None
            else invalid_locks
        )
        if not locks:
            return None
        for candidate in TreeViewMixin._invalid_lock_candidates(filepath, key):
            err = locks.get(candidate)
            if err:
                return str(err)
        return None

    def _capture_tree_state(
        self: TUIHostProtocol, tree: Tree[Any], search_query: str = ""
    ) -> None:
        """Record node expansion status and cursor key prior to tree rebuild."""
        if (
            not hasattr(self, "_tree_expansion_memory")
            or self._tree_expansion_memory is None
        ):
            self._tree_expansion_memory = {}
        expansion_memory = self._tree_expansion_memory

        prev_query = getattr(self, "_last_rendered_search_query", "")
        last_snap: dict[str, bool] = (
            getattr(self, "_last_rendered_expansion_snapshot", None) or {}
        )

        def _walk(node: TreeNode):
            data = getattr(node, "data", {}) or {}
            if isinstance(data, dict):
                key = data.get("filepath") or data.get("folder") or data.get("key")
                if (
                    key
                    and not data.get("is_file")
                    and not search_query
                    and not prev_query
                ):
                    if key not in expansion_memory or node.is_expanded != last_snap.get(
                        key
                    ):
                        expansion_memory[key] = node.is_expanded
            for child in node.children:
                _walk(child)

        _walk(tree.root)

        node_for_cursor = tree.cursor_node or getattr(self, "active_tree_node", None)
        if node_for_cursor and getattr(node_for_cursor, "data", None):
            cdata = node_for_cursor.data
            if isinstance(cdata, dict):
                key = cdata.get("filepath") or cdata.get("folder") or cdata.get("key")
                if key:
                    self._last_cursor_key = key

    def _restore_tree_state(
        self: TUIHostProtocol, tree: Tree[Any], search_query: str = ""
    ) -> None:
        """Apply saved expansion states and restore cursor position after render."""
        target_cursor_node = None
        last_key = getattr(self, "_last_cursor_key", None)
        expansion_memory = getattr(self, "_tree_expansion_memory", {}) or {}

        def _walk(node: TreeNode):
            nonlocal target_cursor_node
            data = getattr(node, "data", {}) or {}
            if isinstance(data, dict):
                key = data.get("filepath") or data.get("folder") or data.get("key")

                if key and key == last_key:
                    target_cursor_node = node

                if not search_query:
                    folder_key = data.get("folder") or key
                    raw_name = data.get("key")
                    if folder_key in expansion_memory:
                        exp_state = expansion_memory[folder_key]
                    elif raw_name in expansion_memory:
                        exp_state = expansion_memory[str(raw_name)]
                    else:
                        exp_state = None
                    if exp_state is not None:
                        if exp_state:
                            node.expand()
                        else:
                            node.collapse()
            for child in node.children:
                _walk(child)

        _walk(tree.root)
        if target_cursor_node:
            if search_query:
                curr = target_cursor_node.parent
                while curr:
                    curr.expand()
                    curr = curr.parent
                tree.select_node(target_cursor_node)
                self.active_tree_node = target_cursor_node
            else:
                collapsed_ancestor: TreeNode[Any] | None = None
                curr = target_cursor_node.parent
                while curr and curr is not tree.root:
                    if not curr.is_expanded:
                        collapsed_ancestor = curr
                    curr = curr.parent
                chosen = collapsed_ancestor or target_cursor_node
                chosen_data = getattr(chosen, "data", None)
                if isinstance(chosen_data, dict) and not chosen_data.get("is_file"):
                    tree.move_cursor(chosen)
                else:
                    tree.select_node(chosen)
                self.active_tree_node = chosen
        elif search_query:
            self.active_tree_node = None

    def _apply_tree_node_styles(self: TUIHostProtocol) -> None:
        """Apply red/yellow styling to existing tree nodes and refresh collision labels."""
        try:
            tree = self.query_one("#plan-tree", Tree)

            crit_index = self._build_path_lookup_index(
                getattr(self, "critical_error_paths", set())
            )
            warn_index = self._build_path_lookup_index(
                getattr(self, "warning_paths", set())
            )
            collision_index = self._build_path_lookup_index(
                getattr(self, "collision_paths", set())
            )

            def _stylize_node(node: TreeNode) -> None:
                data = getattr(node, "data", None)
                if not data or not isinstance(data, dict):
                    for child in node.children:
                        _stylize_node(child)
                    return

                filepath = data.get("filepath", "")
                key = data.get("key", "")

                is_crit = crit_index._matches_node(filepath, key)
                is_warn = not is_crit and warn_index._matches_node(filepath, key)

                plain_txt = (
                    node.label.plain
                    if isinstance(node.label, Text)
                    else str(node.label)
                )
                plain_txt = re.sub(r"\[(ERR|WARN)\]\s*", "", plain_txt)

                if data.get("is_file"):
                    raw_info = data.get("info")
                    file_info = raw_info if isinstance(raw_info, Mapping) else {}
                    raw_tp = data.get("target_path")
                    target_path = (
                        raw_tp
                        if isinstance(raw_tp, str) and raw_tp
                        else TreeViewMixin._resolve_node_target_path(
                            self,
                            file_info,
                            str(data.get("folder") or ""),
                            str(key),
                        )
                    )
                    is_node_collision = collision_index._matches_collision(
                        file_info, target_path, filepath, key
                    )

                    pol = str(
                        getattr(self.settings, "CONFLICT_POLICY", "rename")
                    ).lower()
                    data["is_collision"] = is_node_collision
                    data["conflict_policy"] = pol
                    if target_path:
                        data["target_path"] = target_path

                    clean_txt = re.sub(r"\[COLLISION:\s*[^\]]+\]\s*", "", plain_txt)
                    if is_node_collision:
                        target_filename = file_info.get("target_filename") or key
                        if target_filename and target_filename != key:
                            suffix = f"{key} -> {target_filename}"
                        else:
                            suffix = f"{key}"
                        r_badge = data.get("routing_badge", "")
                        suffix_with_badge = f"{suffix} {r_badge}" if r_badge else suffix
                        if r_badge and clean_txt.endswith(suffix_with_badge):
                            prefix = clean_txt[: -len(suffix_with_badge)]
                            plain_txt = f"{prefix}[COLLISION: {pol.upper()}] {suffix_with_badge}"
                        elif clean_txt.endswith(suffix):
                            prefix = clean_txt[: -len(suffix)]
                            plain_txt = f"{prefix}[COLLISION: {pol.upper()}] {suffix}"
                        else:
                            plain_txt = f"{clean_txt} [COLLISION: {pol.upper()}]"
                    else:
                        plain_txt = clean_txt

                if is_crit:
                    if "📄 " in plain_txt:
                        plain_txt = plain_txt.replace("📄 ", "📄 [ERR] ", 1)
                    elif "📁 " in plain_txt:
                        plain_txt = plain_txt.replace("📁 ", "📁 [ERR] ", 1)
                    else:
                        plain_txt = f"[ERR] {plain_txt}"
                elif is_warn:
                    if "📄 " in plain_txt:
                        plain_txt = plain_txt.replace("📄 ", "📄 [WARN] ", 1)
                    elif "📁 " in plain_txt:
                        plain_txt = plain_txt.replace("📁 ", "📁 [WARN] ", 1)
                    else:
                        plain_txt = f"[WARN] {plain_txt}"

                new_txt = Text(plain_txt)
                if is_crit:
                    new_txt.stylize("bold red")
                elif is_warn:
                    new_txt.stylize("bold yellow")
                node.label = new_txt

                for child in node.children:
                    _stylize_node(child)

            _stylize_node(tree.root)
            active_node = getattr(self, "active_tree_node", None)
            if tree.cursor_node and tree.cursor_node.data:
                self._update_inspector(tree.cursor_node, announce=False)
            elif active_node is not None and getattr(active_node, "data", None):
                self._update_inspector(active_node, announce=False)
        except Exception as e:
            logger.debug(f"Error applying tree node styles: {e}")

    def _has_file_nodes(self: TUIHostProtocol, plan_dict: dict[str, Any]) -> bool:
        """Check if plan structure contains any document file nodes."""
        if not plan_dict or not isinstance(plan_dict, dict):
            return False
        for k, v in plan_dict.items():
            if isinstance(v, dict):
                if v.get("__type__") == "file":
                    return True
                if self._has_file_nodes(v):
                    return True
            elif (
                isinstance(v, list)
                and len(v) > 0
                or isinstance(v, str)
                and k != "action"
            ):
                return True
        return False

    def _has_folder_nodes(self: TUIHostProtocol, plan_dict: dict[str, Any]) -> bool:
        """Check if plan structure contains any folder category dictionaries (including empty ones)."""
        if not plan_dict or not isinstance(plan_dict, dict):
            return False
        for v in plan_dict.values():
            if isinstance(v, dict) and v.get("__type__") not in ("file", "directory"):
                return True
        return False

    def _get_current_search_query(self: TUIHostProtocol) -> str:
        """Return lowercased search query string if search input exists and contains text."""
        try:
            search_input = self.query_one("#tree-search-input", Input)
            return search_input.value.strip().lower()
        except Exception:
            return ""

    def _build_file_search_context(
        self: TUIHostProtocol,
        file_key: str,
        file_info: Mapping[str, Any],
        folder: str,
        *,
        crit_lookup: PathLookupIndex,
        warn_lookup: PathLookupIndex,
        col_lookup: PathLookupIndex,
        invalid_locks: Mapping[str, Any],
        selected_set: set[str],
        excluded_set: set[str],
        file_selection_ids: dict[int, str] | None = None,
    ) -> dict[str, Any]:
        """Build lowercased status, routing, extension, and badge tokens for search filtering."""
        filepath = TreeViewMixin._resolve_file_source_path(
            self, file_info, file_key, folder
        )
        target_filename = str(file_info.get("target_filename") or file_key)
        raw_sp = file_info.get("source_path")
        src_rel_lookup = (
            str(raw_sp).split("::", 1)[-1].replace("\\", "/") if raw_sp else ""
        )
        is_locked = (
            file_key in self.locked_files
            or filepath in self.locked_files
            or (bool(src_rel_lookup) and src_rel_lookup in self.locked_files)
            or bool(file_info.get("is_locked"))
        )
        is_invalid_lock = TreeViewMixin._has_invalid_lock(
            self, filepath, file_key, invalid_locks
        )
        rating = (
            self._ratings_cache.get(filepath)
            or (self._ratings_cache.get(src_rel_lookup) if src_rel_lookup else None)
            or file_info.get("rating")
        )
        file_obj_id = id(file_info)
        cached_pid = (
            file_selection_ids.get(file_obj_id)
            if file_selection_ids is not None
            else None
        )
        if cached_pid is not None:
            path_id = cached_pid
        else:
            path_id = resolve_file_selection_id(self, file_info, file_key, folder)
            if file_selection_ids is not None:
                file_selection_ids[file_obj_id] = path_id
        is_excluded = (
            bool(file_info.get("is_excluded", False))
            or file_info.get("is_checked") is False
            or (path_id in excluded_set and "is_excluded" not in file_info)
        )
        is_selected = path_id in selected_set or bool(
            file_info.get("is_selected", False)
        )
        is_crit_node = crit_lookup._matches_node(filepath, file_key)
        is_warn_node = not is_crit_node and warn_lookup._matches_node(
            filepath, file_key
        )
        target_path = TreeViewMixin._resolve_node_target_path(
            self, file_info, folder, file_key
        )
        is_collision = col_lookup._matches_collision(
            file_info, target_path, filepath, file_key
        )
        pol = str(getattr(self.settings, "CONFLICT_POLICY", "rename")).lower()
        routing_badge, route_token = compute_routing_badge(file_info)
        raw_routed_by = str(file_info.get("routed_by") or "").strip().lower()

        status_tokens: set[str] = set()
        badge_parts: list[str] = [routing_badge.lower()]
        if is_selected:
            status_tokens.add("selected")
            badge_parts.append("[●] selected")
        if is_excluded:
            status_tokens.add("excluded")
            badge_parts.append("[excluded]")
        else:
            status_tokens.add("included")
            badge_parts.append("[✓] included")
        if is_crit_node:
            status_tokens.update({"err", "error", "critical"})
            badge_parts.append("[err] error critical")
        elif is_warn_node:
            status_tokens.update({"warn", "warning"})
            badge_parts.append("[warn] warning")
        if is_invalid_lock:
            status_tokens.update({"lock_warning", "locked", "warn", "warning"})
            badge_parts.append("[lock warning] locked")
        elif is_locked:
            status_tokens.add("locked")
            badge_parts.append("[locked]")
        if is_collision:
            status_tokens.update({"collision", f"collision_{pol}"})
            badge_parts.append(f"[collision: {pol}]")
        if rating == "positive":
            status_tokens.update({"positive", "+", "rated"})
            badge_parts.append("[+] positive")
        elif rating == "negative":
            status_tokens.update({"negative", "-", "rated", "excluded"})
            badge_parts.append("[-] negative [excluded]")

        source_root = file_info.get("source_root")
        if source_root:
            root_name = os.path.basename(str(source_root)) or str(source_root)
            badge_parts.append(f"[root: {root_name.lower()}]")
        policy_action = file_info.get("policy_action")
        if policy_action:
            act_low = str(policy_action).lower()
            status_tokens.add(f"action_{act_low}")
            badge_parts.append(f"[action: {act_low}]")
        sens_rating = file_info.get("sensitivity_rating")
        if sens_rating:
            sens_low = str(sens_rating).lower()
            status_tokens.add(f"sens_{sens_low}")
            badge_parts.append(f"[sens: {sens_low}]")
        arch_prio = file_info.get("archival_priority")
        if arch_prio is not None:
            arch_str = (
                f"p{arch_prio}"
                if isinstance(arch_prio, int)
                or (
                    isinstance(arch_prio, str)
                    and not str(arch_prio).upper().startswith("P")
                )
                else str(arch_prio).lower()
            )
            status_tokens.add(f"arch_{arch_str}")
            badge_parts.append(f"[arch: {arch_str}]")

        route_tokens: set[str] = {route_token}
        if raw_routed_by:
            route_tokens.add(raw_routed_by)

        exts: set[str] = set()
        for candidate_name in (file_key, target_filename, filepath):
            if candidate_name:
                suffix = Path(str(candidate_name)).suffix.lower().lstrip(".")
                if suffix:
                    exts.add(suffix)

        searchable_blob = " ".join(
            [
                file_key.lower(),
                filepath.lower(),
                target_filename.lower(),
                folder.lower(),
                raw_routed_by,
                *badge_parts,
            ]
        )
        return {
            "status_tokens": status_tokens,
            "route_tokens": route_tokens,
            "exts": exts,
            "searchable_blob": searchable_blob,
        }

    def _build_matching_node_ids(
        self: TUIHostProtocol,
        plan_dict: dict[str, Any],
        query: str,
        current_folder: str = "",
        *,
        crit_lookup: PathLookupIndex | None = None,
        warn_lookup: PathLookupIndex | None = None,
        col_lookup: PathLookupIndex | None = None,
        invalid_locks: Mapping[str, Any] | None = None,
        file_selection_ids: dict[int, str] | None = None,
    ) -> set[int]:
        """Perform a single O(N) bottom-up pass returning a set of dictionary object IDs matching the query."""
        matching_ids: set[int] = set()
        clean_query = query.strip().lower() if query else ""
        if not clean_query or not isinstance(plan_dict, dict):
            return matching_ids

        eff_crit = (
            self._build_path_lookup_index(getattr(self, "critical_error_paths", set()))
            if crit_lookup is None
            else crit_lookup
        )
        eff_warn = (
            self._build_path_lookup_index(getattr(self, "warning_paths", set()))
            if warn_lookup is None
            else warn_lookup
        )
        eff_col = (
            self._build_path_lookup_index(getattr(self, "collision_paths", set()))
            if col_lookup is None
            else col_lookup
        )
        eff_invalid_locks = (
            TreeViewMixin._get_plan_invalid_locks(self)
            if invalid_locks is None
            else invalid_locks
        )
        selected_set: set[str] = set(getattr(self, "selected_paths", None) or set())
        excluded_set: set[str] = set(getattr(self, "excluded_paths", None) or set())
        is_structured = _is_structured_tree_query(clean_query)

        def _walk(d: dict[str, Any], folder: str) -> bool:
            has_match = False
            for k, v in d.items():
                if isinstance(v, dict):
                    if v.get("__type__") == "file":
                        file_ctx = TreeViewMixin._build_file_search_context(
                            self,
                            str(k),
                            v,
                            folder,
                            crit_lookup=eff_crit,
                            warn_lookup=eff_warn,
                            col_lookup=eff_col,
                            invalid_locks=eff_invalid_locks,
                            selected_set=selected_set,
                            excluded_set=excluded_set,
                            file_selection_ids=file_selection_ids,
                        )
                        if _file_matches_tree_query(clean_query, file_ctx):
                            matching_ids.add(id(v))
                            has_match = True
                    else:
                        sub_folder = (Path(folder) / k).as_posix() if folder else k
                        folder_direct_match = not is_structured and (
                            clean_query in k.lower()
                            or clean_query in sub_folder.lower()
                        )
                        child_match = _walk(v, sub_folder)
                        if folder_direct_match or child_match:
                            matching_ids.add(id(v))
                            has_match = True
            return has_match

        _walk(plan_dict, current_folder)
        return matching_ids

    def _precompute_tree_render_stats(
        self: TUIHostProtocol,
        plan_dict: dict[str, Any],
        *,
        current_folder: str = "",
        query: str = "",
        parent_folder_matches: bool = False,
        matching_ids: set[int] | None = None,
        visual_file_ids: set[int],
        file_selection_ids: dict[int, str],
        file_id_to_info: dict[int, dict[str, Any]] | None = None,
        file_id_to_ancestors: dict[int, tuple[int, ...]] | None = None,
        effective_selected_ids: set[int] | None = None,
    ) -> tuple[
        dict[int, tuple[int, int, int]],
        tuple[int, int, int],
        tuple[int, int],
        list[dict[str, Any]],
    ]:
        """Compute per-folder badge counts, root/visible totals, and enriched file metadata in one O(N + D) pass."""
        folder_counts: dict[int, tuple[int, int, int]] = {}
        all_files: list[dict[str, Any]] = []
        selected_paths: set[str] = getattr(self, "selected_paths", None) or set()
        excluded_paths: set[str] = getattr(self, "excluded_paths", None) or set()
        ratings_cache = getattr(self, "_ratings_cache", None) or {}
        is_structured = _is_structured_tree_query(query)
        visible_total = 0
        visible_included = 0

        def _walk(
            d: dict[str, Any],
            folder: str,
            parent_matches: bool,
            branch_visible: bool,
            ancestors: tuple[int, ...],
        ) -> tuple[int, int, int]:
            nonlocal visible_total, visible_included
            if not isinstance(d, dict):
                return (0, 0, 0)
            total = 0
            selected = 0
            included = 0
            for k, v in d.items():
                if not isinstance(v, dict):
                    continue
                if v.get("__type__") == "file":
                    TreeViewMixin._enrich_file_info_in_place(self, v, str(k), folder)
                    all_files.append(v)
                    v_id = id(v)
                    if file_id_to_info is not None:
                        file_id_to_info[v_id] = v
                    if file_id_to_ancestors is not None:
                        file_id_to_ancestors[v_id] = ancestors
                    pid = file_selection_ids.get(v_id)
                    if pid is None:
                        pid = resolve_file_selection_id(
                            self,
                            v,
                            str(v.get("key") or k),
                            str(v.get("folder") or folder),
                        )
                        file_selection_ids[v_id] = pid
                    raw_sp = v.get("source_path")
                    src_rel_lookup = (
                        str(raw_sp).split("::", 1)[-1].replace("\\", "/")
                        if raw_sp
                        else ""
                    )
                    filepath = str(v.get("filepath") or "")
                    rating = (
                        ratings_cache.get(filepath)
                        or (
                            ratings_cache.get(src_rel_lookup)
                            if src_rel_lookup
                            else None
                        )
                        or v.get("rating")
                    )
                    is_excl = (
                        bool(v.get("is_excluded", False))
                        or v.get("is_checked") is False
                        or (pid in excluded_paths and "is_excluded" not in v)
                        or str(rating or "").lower() == "negative"
                    )
                    total += 1
                    if not is_excl:
                        included += 1
                    if pid in selected_paths or v_id in visual_file_ids:
                        selected += 1
                        if effective_selected_ids is not None:
                            effective_selected_ids.add(v_id)
                    if query and branch_visible:
                        if parent_matches or (
                            matching_ids is not None and v_id in matching_ids
                        ):
                            visible_total += 1
                            if not is_excl:
                                visible_included += 1
                else:
                    sub_folder = (Path(folder) / k).as_posix() if folder else k
                    if query:
                        folder_matches = not is_structured and (
                            query in k.lower() or query in sub_folder.lower()
                        )
                        child_parent_matches = parent_matches or folder_matches
                        child_branch_visible = branch_visible and (
                            child_parent_matches
                            or (matching_ids is not None and id(v) in matching_ids)
                        )
                    else:
                        child_parent_matches = False
                        child_branch_visible = True
                    sub_total, sub_sel, sub_inc = _walk(
                        v,
                        sub_folder,
                        child_parent_matches,
                        child_branch_visible,
                        ancestors + (id(v),),
                    )
                    folder_counts[id(v)] = (sub_total, sub_sel, sub_inc)
                    total += sub_total
                    selected += sub_sel
                    included += sub_inc
            return (total, selected, included)

        root_counts = _walk(plan_dict, current_folder, parent_folder_matches, True, ())
        if not query:
            visible_total = root_counts[0]
            visible_included = root_counts[2]
        return (
            folder_counts,
            root_counts,
            (visible_total, visible_included),
            all_files,
        )

    def _create_render_context(
        self: TUIHostProtocol,
        node_dict: dict[str, Any],
        *,
        current_folder: str = "",
        query: str = "",
        parent_folder_matches: bool = False,
        matching_ids: set[int] | None = None,
        crit_index: tuple[set[str], set[str]] | None = None,
        warn_index: tuple[set[str], set[str]] | None = None,
        collision_index: tuple[set[str], set[str]] | None = None,
    ) -> _TreeRenderContext:
        """Build a stateless render-scoped context with precomputed invariants and counts."""
        if not hasattr(self, "selected_paths") or self.selected_paths is None:
            self.selected_paths = set()
        if not hasattr(self, "excluded_paths") or self.excluded_paths is None:
            self.excluded_paths = set()

        crit_lookup = (
            self._build_path_lookup_index(getattr(self, "critical_error_paths", set()))
            if crit_index is None
            else PathLookupIndex._coerce(crit_index)
        )
        warn_lookup = (
            self._build_path_lookup_index(getattr(self, "warning_paths", set()))
            if warn_index is None
            else PathLookupIndex._coerce(warn_index)
        )
        col_lookup = (
            self._build_path_lookup_index(getattr(self, "collision_paths", set()))
            if collision_index is None
            else PathLookupIndex._coerce(collision_index)
        )
        invalid_locks = TreeViewMixin._get_plan_invalid_locks(self)
        file_selection_ids: dict[int, str] = {}

        if query and matching_ids is None:
            matching_ids = TreeViewMixin._build_matching_node_ids(
                self,
                node_dict,
                query,
                current_folder=current_folder,
                crit_lookup=crit_lookup,
                warn_lookup=warn_lookup,
                col_lookup=col_lookup,
                invalid_locks=invalid_locks,
                file_selection_ids=file_selection_ids,
            )

        visual_file_ids = _collect_visual_selected_file_ids(
            self, matching_ids=matching_ids, query=query
        )
        expansion_memory = getattr(self, "_tree_expansion_memory", {}) or {}
        file_id_to_info: dict[int, dict[str, Any]] = {}
        file_id_to_ancestors: dict[int, tuple[int, ...]] = {}
        effective_selected_ids: set[int] = set()
        folder_counts, root_counts, visible_counts, all_files = (
            TreeViewMixin._precompute_tree_render_stats(
                self,
                node_dict,
                current_folder=current_folder,
                query=query,
                parent_folder_matches=parent_folder_matches,
                matching_ids=matching_ids,
                visual_file_ids=visual_file_ids,
                file_selection_ids=file_selection_ids,
                file_id_to_info=file_id_to_info,
                file_id_to_ancestors=file_id_to_ancestors,
                effective_selected_ids=effective_selected_ids,
            )
        )
        return _TreeRenderContext(
            crit_lookup=crit_lookup,
            warn_lookup=warn_lookup,
            col_lookup=col_lookup,
            invalid_locks=invalid_locks,
            visual_file_ids=visual_file_ids,
            expansion_memory=expansion_memory,
            matching_ids=matching_ids,
            folder_counts=folder_counts,
            file_selection_ids=file_selection_ids,
            root_counts=root_counts,
            visible_counts=visible_counts,
            all_files=all_files,
            file_id_to_info=file_id_to_info,
            file_id_to_ancestors=file_id_to_ancestors,
            effective_selected_ids=effective_selected_ids,
        )

    def render_tree(self: TUIHostProtocol, search_query: str | None = None) -> None:
        """Render Textual Tree widget from in-memory plan structure without running validation worker."""
        try:
            tree_matches = self.query("#plan-tree")
            if not tree_matches:
                return
            tree = tree_matches.first(Tree)
            if search_query is None:
                search_query = self._get_current_search_query()

            query = search_query.strip().lower() if search_query else ""
            setattr(self, "_last_rendered_search_query", query)

            self._capture_tree_state(tree, query)

            tree.reset("Proposed Organization Plan")

            render_ctx: _TreeRenderContext | None = None
            if not self._has_file_nodes(self.plan) and not self._has_folder_nodes(
                self.plan
            ):
                scan_diag = self._get_active_scan_diagnostics()
                from app.core.scanner import (
                    format_scan_diagnostics_items,
                    format_scan_diagnostics_summary,
                )

                diag_items = format_scan_diagnostics_items(scan_diag)
                diag_summary = format_scan_diagnostics_summary(scan_diag)
                if diag_summary:
                    eff_depth = scan_diag.get("effective_max_depth")
                    ws_label = getattr(self, "base_dir", "") or "target directory"
                    scope_word = "top-level files" if eff_depth == 0 else "files"
                    tree.root.add_leaf(
                        f"💡 0 {scope_word} matched in {ws_label}",
                        data={
                            "is_empty_state": True,
                            "action": "info",
                            "diag_summary": diag_summary,
                        },
                    )
                    tree.root.add_leaf(
                        "   Skipped by scan filters:",
                        data={
                            "is_empty_state": True,
                            "action": "info",
                            "diag_summary": diag_summary,
                        },
                    )
                    for idx, item_text in enumerate(diag_items):
                        branch = "└──" if idx == len(diag_items) - 1 else "├──"
                        tree.root.add_leaf(
                            f"     {branch} {item_text}",
                            data={
                                "is_empty_state": True,
                                "action": "info",
                                "diag_summary": diag_summary,
                            },
                        )
                    if int(scan_diag.get("max_depth") or 0) > 0:
                        tree.root.add_leaf(
                            "▶ Press [D] to Scan Subfolders (Depth 5)",
                            data={
                                "is_empty_state": True,
                                "action": "scan_subfolders",
                                "shortcut": "D",
                            },
                        )
                    q_held = int(scan_diag.get("quarantine_files") or 0)
                    if q_held > 0 or int(scan_diag.get("quarantine") or 0) > 0:
                        q_detail = (
                            f" ({q_held} held {'file' if q_held == 1 else 'files'})"
                            if q_held > 0
                            else ""
                        )
                        tree.root.add_leaf(
                            f"▶ Press [Ctrl+U] to Open Quarantine Vault{q_detail}",
                            data={
                                "is_empty_state": True,
                                "action": "open_quarantine_vault",
                                "shortcut": "Ctrl+U",
                                "quarantine_files": q_held,
                            },
                        )
                    tree.root.add_leaf(
                        "▶ Press [Ctrl+O] to Open Scan Filter Settings",
                        data={
                            "is_empty_state": True,
                            "action": "open_settings",
                            "shortcut": "Ctrl+O",
                        },
                    )
                    tree.root.add_leaf(
                        "▶ Press [Ctrl+B] to Select Different Directory",
                        data={
                            "is_empty_state": True,
                            "action": "select_dir",
                            "shortcut": "Ctrl+B",
                        },
                    )
                else:
                    tree.root.add_leaf(
                        "💡 Empty Workspace: No documents found in target directory",
                        data={"is_empty_state": True, "action": "info"},
                    )
                    tree.root.add_leaf(
                        "▶ Press [G] to Load Sample Dataset",
                        data={
                            "is_empty_state": True,
                            "action": "generate_sample_corpus",
                            "shortcut": "G",
                        },
                    )
                    tree.root.add_leaf(
                        "▶ Press [Ctrl+B] to Select Different Directory",
                        data={
                            "is_empty_state": True,
                            "action": "select_dir",
                            "shortcut": "Ctrl+B",
                        },
                    )
            else:
                render_ctx = TreeViewMixin._create_render_context(
                    self, self.plan, current_folder="", query=query
                )
                nodes_added = TreeViewMixin._build_tree_nodes(
                    self,
                    self.plan,
                    tree.root,
                    current_folder="",
                    query=query,
                    matching_ids=render_ctx.matching_ids,
                    crit_index=render_ctx.crit_lookup,
                    warn_index=render_ctx.warn_lookup,
                    collision_index=render_ctx.col_lookup,
                    render_ctx=render_ctx,
                )
                if query and nodes_added == 0:
                    tree.root.add_leaf(
                        f"🔍 No matching tree nodes found for '{search_query}'",
                        data={"is_empty_state": True, "action": "info"},
                    )
            if render_ctx is not None and isinstance(self.plan, dict) and self.plan:
                selection_index = _build_selection_index(
                    plan_dict=self.plan,
                    tree_root=tree.root,
                    query=query,
                    matching_ids=render_ctx.matching_ids,
                    file_selection_ids=render_ctx.file_selection_ids,
                    file_id_to_info=render_ctx.file_id_to_info,
                    file_id_to_ancestors=render_ctx.file_id_to_ancestors,
                    file_id_to_node=render_ctx.file_id_to_node,
                    folder_id_to_node=render_ctx.folder_id_to_node,
                    folder_counts=render_ctx.folder_counts,
                    root_counts=render_ctx.root_counts,
                    visible_counts=render_ctx.visible_counts,
                    selected_paths=set(getattr(self, "selected_paths", None) or set()),
                    excluded_paths=set(getattr(self, "excluded_paths", None) or set()),
                    visual_file_ids=render_ctx.visual_file_ids,
                    effective_selected_ids=render_ctx.effective_selected_ids,
                )
                setattr(self, "_tree_selection_index", selection_index)
            else:
                setattr(self, "_tree_selection_index", None)
            if query:
                tree.root.expand_all()
            else:
                tree.root.expand()
            self._restore_tree_state(tree, query)
            if not query:
                snap: dict[str, bool] = {}

                def _record_snap(n: TreeNode[Any]) -> None:
                    ndata = getattr(n, "data", None)
                    if isinstance(ndata, dict) and not ndata.get("is_file"):
                        nkey = (
                            ndata.get("filepath")
                            or ndata.get("folder")
                            or ndata.get("key")
                        )
                        if nkey:
                            snap[str(nkey)] = n.is_expanded
                    for ch in n.children:
                        _record_snap(ch)

                _record_snap(tree.root)
                setattr(self, "_last_rendered_expansion_snapshot", snap)
            if render_ctx is not None:
                TreeViewMixin._update_tree_summary_strip(
                    self,
                    root_counts=render_ctx.root_counts,
                    visual_file_ids=render_ctx.visual_file_ids,
                    visible_counts=render_ctx.visible_counts,
                    query=query,
                )
            else:
                TreeViewMixin._update_tree_summary_strip(
                    self,
                    root_counts=(0, 0, 0),
                    visual_file_ids=set(),
                    visible_counts=(0, 0),
                    query=query,
                )
            active_node = getattr(self, "active_tree_node", None)
            if tree.cursor_node and tree.cursor_node.data:
                self._update_inspector(tree.cursor_node, announce=False)
            elif active_node is not None and active_node.data:
                self._update_inspector(active_node, announce=False)
            else:
                TreeViewMixin._update_inspector(
                    self,
                    None,
                    announce=False,
                    _precollected_files=(
                        render_ctx.all_files if render_ctx is not None else []
                    ),
                )
        except Exception as e:
            logger.error(f"Error rendering tree: {e}")

    def rebuild_tree(
        self: TUIHostProtocol,
        search_query: str | None = None,
        run_validation: bool = True,
    ) -> None:
        """Rebuild Textual Tree widget from in-memory plan structure and optionally validate plan integrity."""
        self.render_tree(search_query=search_query)
        update_cta = getattr(self, "_update_onboarding_cta_visibility", None)
        if callable(update_cta):
            try:
                update_cta()
            except Exception:
                pass
        if run_validation:
            self.run_validation_worker()

    def _collect_file_nodes_from_dict(
        self: TUIHostProtocol, d: dict[str, Any], current_folder: str = ""
    ) -> list[dict[str, Any]]:
        """Collect all file info dicts nested within a plan directory subtree."""
        files: list[dict[str, Any]] = []
        if not isinstance(d, dict):
            return files
        for k, val in d.items():
            if isinstance(val, dict):
                if val.get("__type__") == "file":
                    TreeViewMixin._enrich_file_info_in_place(
                        self, val, str(k), current_folder
                    )
                    files.append(val)
                else:
                    sub_folder = (
                        (Path(current_folder) / k).as_posix() if current_folder else k
                    )
                    files.extend(
                        TreeViewMixin._collect_file_nodes_from_dict(
                            self, val, current_folder=sub_folder
                        )
                    )
        return files

    def _collect_visible_file_nodes_from_dict(
        self: TUIHostProtocol,
        node_dict: dict[str, Any],
        current_folder: str = "",
        query: str = "",
        parent_folder_matches: bool = False,
        matching_ids: set[int] | None = None,
    ) -> list[dict[str, Any]]:
        """Collect file info dicts for nodes visible under the active search query filter."""
        files: list[dict[str, Any]] = []
        if not isinstance(node_dict, dict):
            return files

        if not query:
            return TreeViewMixin._collect_file_nodes_from_dict(
                self, node_dict, current_folder=current_folder
            )

        if matching_ids is None and query:
            matching_ids = self._build_matching_node_ids(
                node_dict, query, current_folder=current_folder
            )

        for k, v in sorted(node_dict.items()):
            if isinstance(v, dict) and v.get("__type__") == "file":
                if parent_folder_matches or (
                    matching_ids is not None and id(v) in matching_ids
                ):
                    TreeViewMixin._enrich_file_info_in_place(
                        self, v, str(k), current_folder
                    )
                    files.append(v)
            elif isinstance(v, dict):
                sub_folder = (
                    (Path(current_folder) / k).as_posix() if current_folder else k
                )
                folder_matches = not _is_structured_tree_query(query) and (
                    query in k.lower() or query in sub_folder.lower()
                )
                if (
                    parent_folder_matches
                    or folder_matches
                    or (matching_ids is not None and id(v) in matching_ids)
                ):
                    files.extend(
                        self._collect_visible_file_nodes_from_dict(
                            v,
                            current_folder=sub_folder,
                            query=query,
                            parent_folder_matches=parent_folder_matches
                            or folder_matches,
                            matching_ids=matching_ids,
                        )
                    )
        return files

    def _node_matches_query(
        self: TUIHostProtocol,
        key: str,
        val: dict[str, Any],
        current_folder: str,
        query: str,
    ) -> bool:
        """Check if a node (file or directory) or any of its descendants match the search query."""
        if not query:
            return True
        matching_ids = self._build_matching_node_ids(
            {key: val}, query, current_folder=current_folder
        )
        return id(val) in matching_ids

    def _build_tree_nodes(
        self: TUIHostProtocol,
        node_dict: dict[str, Any],
        parent_item: TreeNode[Any],
        current_folder: str,
        query: str = "",
        parent_folder_matches: bool = False,
        matching_ids: set[int] | None = None,
        crit_index: tuple[set[str], set[str]] | None = None,
        warn_index: tuple[set[str], set[str]] | None = None,
        collision_index: tuple[set[str], set[str]] | None = None,
        render_ctx: _TreeRenderContext | None = None,
    ) -> int:
        """Recursively build tree nodes, filtering by search query if specified. Returns count of nodes added."""
        from app.core.pipeline import is_ambiguous_plan_node

        added_count = 0
        ambig_policy = (
            str(
                getattr(self.settings, "AMBIGUOUS_ROUTING_POLICY", "hold_in_place")
                or "hold_in_place"
            )
            .strip()
            .lower()
        )
        if render_ctx is None:
            render_ctx = TreeViewMixin._create_render_context(
                self,
                node_dict,
                current_folder=current_folder,
                query=query,
                parent_folder_matches=parent_folder_matches,
                matching_ids=matching_ids,
                crit_index=crit_index,
                warn_index=warn_index,
                collision_index=collision_index,
            )

        matching_ids = render_ctx.matching_ids
        crit_lookup = render_ctx.crit_lookup
        warn_lookup = render_ctx.warn_lookup
        col_lookup = render_ctx.col_lookup
        invalid_locks = render_ctx.invalid_locks
        visual_file_ids = render_ctx.visual_file_ids
        expansion_memory = render_ctx.expansion_memory
        folder_counts = render_ctx.folder_counts
        file_selection_ids = render_ctx.file_selection_ids
        is_structured = _is_structured_tree_query(query)

        for k, v in sorted(
            node_dict.items(),
            key=lambda x: (
                1 if isinstance(x[1], dict) and x[1].get("__type__") == "file" else 0,
                x[0],
            ),
        ):
            if isinstance(v, dict) and v.get("__type__") == "file":
                file_key = k
                file_info = v
                raw_sp = file_info.get("source_path")
                filepath = TreeViewMixin._resolve_file_source_path(
                    self, file_info, file_key, current_folder
                )
                file_info["filepath"] = filepath
                file_info["key"] = file_key
                file_info["folder"] = current_folder

                if query and not parent_folder_matches:
                    file_matches = matching_ids is not None and id(v) in matching_ids
                    if not file_matches:
                        continue

                src_rel_lookup = (
                    str(raw_sp).split("::", 1)[-1].replace("\\", "/") if raw_sp else ""
                )
                is_locked = (
                    file_key in self.locked_files
                    or filepath in self.locked_files
                    or (bool(src_rel_lookup) and src_rel_lookup in self.locked_files)
                    or bool(file_info.get("is_locked"))
                )
                rating = (
                    self._ratings_cache.get(filepath)
                    or (
                        self._ratings_cache.get(src_rel_lookup)
                        if src_rel_lookup
                        else None
                    )
                    or file_info.get("rating")
                )

                is_invalid_lock = TreeViewMixin._has_invalid_lock(
                    self, filepath, file_key, invalid_locks
                )

                path_id = file_selection_ids.get(id(file_info))
                if path_id is None:
                    path_id = resolve_file_selection_id(
                        self, file_info, file_key, current_folder
                    )
                    file_selection_ids[id(file_info)] = path_id
                explicit_excluded = file_info.get("is_excluded")
                if explicit_excluded is True:
                    is_excluded = True
                elif explicit_excluded is False:
                    is_excluded = False
                else:
                    is_excluded = path_id in self.excluded_paths
                if str(rating or "").lower() == "negative":
                    is_excluded = True

                if is_excluded:
                    self.excluded_paths.add(path_id)
                else:
                    self.excluded_paths.discard(path_id)

                is_checked = (
                    False if is_excluded else bool(file_info.get("is_checked", True))
                )
                is_included = is_checked and not is_excluded
                is_selected = (
                    path_id in self.selected_paths or id(file_info) in visual_file_ids
                )
                file_info["is_checked"] = is_checked
                file_info["is_excluded"] = is_excluded
                file_info["is_selected"] = is_selected

                is_crit_node = crit_lookup._matches_node(filepath, file_key)
                is_warn_node = not is_crit_node and warn_lookup._matches_node(
                    filepath, file_key
                )

                sel_marker = "[●]" if is_selected else "[ ]"
                inc_marker = "[✓]" if is_included else "[EXCLUDED]"
                prefix_str = f"{sel_marker} {inc_marker}"
                label_parts = [prefix_str]
                if is_crit_node:
                    label_parts.append("[ERR]")
                elif is_warn_node:
                    label_parts.append("[WARN]")
                if is_invalid_lock:
                    label_parts.append("[LOCK WARNING]")
                elif is_locked:
                    label_parts.append("[LOCKED]")

                source_root = file_info.get("source_root")
                if source_root:
                    root_name = os.path.basename(source_root) or source_root
                    label_parts.append(f"[ROOT: {root_name}]")

                if rating == "positive":
                    label_parts.append("[+]")
                elif rating == "negative":
                    label_parts.append("[-]")

                routing_badge, _ = compute_routing_badge(file_info)

                policy_action = file_info.get("policy_action")
                if policy_action:
                    label_parts.append(f"[ACTION: {str(policy_action).upper()}]")

                sens_rating = file_info.get("sensitivity_rating")
                if sens_rating:
                    label_parts.append(f"[SENS: {str(sens_rating).upper()}]")

                arch_prio = file_info.get("archival_priority")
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
                    label_parts.append(f"[ARCH: {arch_str}]")

                target_filename = file_info.get("target_filename") or file_key
                target_path = TreeViewMixin._resolve_node_target_path(
                    self, file_info, current_folder, file_key
                )
                is_collision = col_lookup._matches_collision(
                    file_info, target_path, filepath, file_key
                )

                pol = str(getattr(self.settings, "CONFLICT_POLICY", "rename")).lower()
                if is_collision:
                    label_parts.append(f"[COLLISION: {pol.upper()}]")

                is_held_for_review = (
                    ambig_policy != "move_to_folder"
                    and is_ambiguous_plan_node(current_folder, file_info)
                )
                if is_held_for_review:
                    label_parts.append("[HELD FOR REVIEW]")

                label_parts.append(file_key)
                if target_filename and target_filename != file_key:
                    label_parts.append(f"-> {target_filename}")
                label_parts.append(routing_badge)

                label_str = prefix_str + " 📄 " + " ".join(label_parts[1:])
                text_obj = Text(label_str)
                if is_crit_node:
                    text_obj.stylize("bold red")
                elif is_warn_node:
                    text_obj.stylize("bold yellow")

                node_data = {
                    "is_file": True,
                    "key": file_key,
                    "filepath": filepath,
                    "folder": current_folder,
                    "info": file_info,
                    "is_locked": is_locked,
                    "rating": rating,
                    "is_checked": is_checked,
                    "is_excluded": is_excluded,
                    "is_selected": is_selected,
                    "is_collision": is_collision,
                    "is_held_for_review": is_held_for_review,
                    "conflict_policy": pol,
                    "target_path": target_path,
                    "routing_badge": routing_badge,
                }
                leaf_node = parent_item.add_leaf(text_obj, data=node_data)
                render_ctx.file_id_to_node[id(file_info)] = leaf_node
                added_count += 1
            elif isinstance(v, dict):
                sub_folder = (
                    (Path(current_folder) / k).as_posix() if current_folder else k
                )
                folder_matches = (
                    (
                        not is_structured
                        and (query in k.lower() or query in sub_folder.lower())
                    )
                    if query
                    else True
                )

                if query and not (
                    parent_folder_matches
                    or folder_matches
                    or (matching_ids is not None and id(v) in matching_ids)
                ):
                    continue

                node_data = {
                    "is_file": False,
                    "key": k,
                    "folder": sub_folder,
                    "info": v,
                }
                total_files, sel_count, inc_count = folder_counts.get(id(v), (0, 0, 0))
                if total_files > 0:
                    if sel_count == total_files:
                        folder_sel = "[●]"
                    elif sel_count > 0:
                        folder_sel = "[◐]"
                    else:
                        folder_sel = "[ ]"
                    if inc_count == total_files:
                        folder_inc = "[✓]"
                    elif inc_count > 0:
                        folder_inc = "[~]"
                    else:
                        folder_inc = "[EXCLUDED]"
                    folder_cb = f"{folder_sel} {folder_inc} "
                else:
                    folder_cb = ""

                if query:
                    expand_folder = True
                elif sub_folder in expansion_memory:
                    expand_folder = bool(expansion_memory[sub_folder])
                elif k in expansion_memory:
                    expand_folder = bool(expansion_memory[k])
                else:
                    expand_folder = True

                child_tree_node = parent_item.add(
                    Text(f"{folder_cb}📁 {k}"),
                    data=node_data,
                    expand=expand_folder,
                )
                render_ctx.folder_id_to_node[id(v)] = child_tree_node
                child_added = TreeViewMixin._build_tree_nodes(
                    self,
                    v,
                    child_tree_node,
                    current_folder=sub_folder,
                    query=query,
                    parent_folder_matches=parent_folder_matches or folder_matches,
                    matching_ids=matching_ids,
                    crit_index=crit_lookup,
                    warn_index=warn_lookup,
                    collision_index=col_lookup,
                    render_ctx=render_ctx,
                )
                added_count += 1 + child_added

        return added_count

    def _update_inspector(
        self: TUIHostProtocol,
        node_or_data: Any = None,
        announce: bool = True,
        *,
        _precollected_files: list[dict[str, Any]] | None = None,
    ) -> str:
        """Update and return formatted metadata text for the inspector panel and path comparison pane."""
        TreeViewMixin._cancel_pending_file_explanation(self)
        update_cta = getattr(self, "_update_onboarding_cta_visibility", None)
        if callable(update_cta):
            try:
                update_cta()
            except Exception:
                pass

        if node_or_data is None:
            node_or_data = self.active_tree_node

        data = None
        if hasattr(node_or_data, "data"):
            data = getattr(node_or_data, "data", None)
        elif isinstance(node_or_data, dict):
            data = node_or_data

        path_comp_widget = None
        try:
            path_comp_widget = self.query_one("#path-comparison", Static)
        except Exception:
            pass

        if not data or not isinstance(data, dict):
            msg = (
                "Root folder of sorting plan."
                if getattr(self, "plan", None)
                else self._start_hint()
            )
            try:
                meta_widget = self.query_one("#meta-details", Static)
                meta_widget.update(escape_textual_markup(msg))
            except Exception:
                pass
            if path_comp_widget:
                if _precollected_files is not None:
                    all_files = _precollected_files
                else:
                    plan_dict = getattr(self, "plan", None)
                    all_files = (
                        TreeViewMixin._collect_file_nodes_from_dict(
                            self, plan_dict, current_folder=""
                        )
                        if isinstance(plan_dict, dict) and plan_dict
                        else []
                    )
                if all_files:
                    path_comp_widget.update(
                        format_folder_path_comparison(all_files, self.base_dir)
                    )
                else:
                    path_comp_widget.update(
                        "Select a file or folder in the tree to compare source and target paths."
                    )
            return msg

        if data.get("is_empty_state"):
            action = data.get("action")
            diag_summary = data.get("diag_summary")
            if action == "scan_subfolders":
                msg = "Filtered scan diagnostic action. Press [D] or [Enter] to rescan nested subfolders up to depth 5."
            elif action == "open_quarantine_vault":
                q_held = int(data.get("quarantine_files") or 0)
                if q_held > 0:
                    q_word = "file" if q_held == 1 else "files"
                    msg = f"Quarantine vault action ({q_held} held {q_word}). Press [Ctrl+U] or [Enter] to open the Quarantine Vault."
                else:
                    msg = "Quarantine vault action. Press [Ctrl+U] or [Enter] to open the Quarantine Vault."
            elif action == "open_settings":
                msg = "Filtered scan diagnostic action. Press [Ctrl+O] or [Enter] to open scan filter and depth settings."
            elif action == "generate_sample_corpus":
                msg = "Empty workspace node. Press [G] to create a sample dataset to try sorting on."
            elif action == "select_dir":
                msg = "Empty workspace node. Press [Ctrl+B] to select a different directory."
            elif diag_summary:
                msg = f"0 matched files. Skipped by scan filters: {diag_summary}."
            else:
                msg = "Empty workspace node. No documents found in target directory."
            if announce:
                self.announce(msg)
            try:
                meta_widget = self.query_one("#meta-details", Static)
                meta_widget.update(escape_textual_markup(msg))
            except Exception:
                pass
            if path_comp_widget:
                path_comp_widget.update("No documents available for path comparison.")
            return msg

        lines = []
        if data.get("is_file"):
            key = data.get("key", "")
            folder = data.get("folder") or "(Root)"
            locked = "Yes [LOCKED]" if data.get("is_locked") else "No"
            rating = data.get("rating") or "None"
            info = data.get("info") if isinstance(data.get("info"), dict) else {}

            target_fn = info.get("target_filename") or key
            target_folder = folder if folder != "(Root)" else ""
            src_filepath = (
                str(data["filepath"])
                if data.get("filepath")
                else TreeViewMixin._resolve_file_source_path(
                    self, info, str(key), target_folder
                )
            )
            raw_tp = data.get("target_path")
            resolved_tp = (
                str(raw_tp)
                if isinstance(raw_tp, str) and raw_tp
                else TreeViewMixin._resolve_node_target_path(
                    self, info, target_folder, str(key)
                )
            )
            if resolved_tp:
                target_filepath = resolved_tp
            elif self.base_dir and target_folder:
                target_filepath = os.path.join(self.base_dir, target_folder, target_fn)
            elif self.base_dir:
                target_filepath = os.path.join(self.base_dir, target_fn)
            else:
                target_filepath = (
                    os.path.join(target_folder, target_fn)
                    if target_folder
                    else target_fn
                )

            if path_comp_widget:
                table = format_side_by_side_path_comparison(
                    source_path=src_filepath,
                    target_path=target_filepath,
                    base_dir=self.base_dir,
                )
                path_comp_widget.update(table)

            lock_err = TreeViewMixin._get_invalid_lock_error(
                self, src_filepath, data.get("key")
            )
            lines = format_file_inspector_lines(
                key=key,
                path_display=src_filepath or data.get("filepath"),
                folder=folder,
                locked=locked,
                rating=rating,
                info=info,
                lock_error=lock_err,
                is_collision=bool(data.get("is_collision")),
                conflict_policy=(
                    data.get("conflict_policy")
                    or getattr(self.settings, "CONFLICT_POLICY", "rename")
                ),
            )

            if announce:
                routing_src = info.get("routed_by")
                pol_prio = info.get("policy_priority")
                match_val = info.get("match") or info.get("keyword")
                routing_detail = ""
                if routing_src:
                    routing_detail = f" Routed by {routing_src}"
                    if pol_prio is not None:
                        routing_detail += f" (priority {pol_prio})"
                    if match_val and str(match_val).strip().lower() != "none":
                        detail_lbl = (
                            "cluster keywords"
                            if str(routing_src).strip().lower() == "clustering"
                            else "matched rule"
                        )
                        routing_detail += f", {detail_lbl}: {match_val}"
                    routing_detail += "."
                self.announce(
                    f"Selected file '{key}' in folder '{folder}'. Locked: {locked}. Rating: {rating}.{routing_detail}"
                )
        else:
            key = data.get("key", "")
            folder = data.get("folder", "")
            folder_info = data.get("info", {})
            child_files = (
                TreeViewMixin._collect_file_nodes_from_dict(
                    self, folder_info, current_folder=folder
                )
                if isinstance(folder_info, dict)
                else []
            )

            if path_comp_widget:
                if child_files:
                    table = format_folder_path_comparison(
                        files_info=child_files,
                        base_dir=self.base_dir,
                    )
                    path_comp_widget.update(table)
                else:
                    path_comp_widget.update(
                        escape_textual_markup(
                            f"Folder category '{key}' contains no document items."
                        )
                    )

            lines = format_folder_inspector_lines(key=key, folder=folder)
            if announce:
                self.announce(f"Selected folder category '{key}' at path '{folder}'.")

        text = "\n".join(lines)
        try:
            meta_widget = self.query_one("#meta-details", Static)
            meta_widget.update(text)
        except Exception:
            pass

        return text

    def _get_active_scan_diagnostics(self: TUIHostProtocol) -> dict[str, Any]:
        """Retrieve structured scan filter diagnostics from pipeline, session, or plan."""
        pipeline = getattr(self, "pipeline", None)
        if pipeline is not None:
            p_diag = getattr(pipeline, "scan_diagnostics", None)
            if isinstance(p_diag, dict) and p_diag:
                return p_diag
        session = getattr(self, "app_session", None)
        if session is not None:
            s_diag = getattr(session, "last_scan_diagnostics", None)
            if isinstance(s_diag, dict) and s_diag:
                return s_diag
        plan_obj = getattr(self, "plan", None)
        if plan_obj is not None and not isinstance(plan_obj, dict):
            pl_diag = getattr(plan_obj, "scan_diagnostics", None)
            if isinstance(pl_diag, dict) and pl_diag:
                return pl_diag
        return {}

    def _update_tree_summary_strip(
        self: TUIHostProtocol,
        *,
        root_counts: tuple[int, int, int] | None = None,
        visual_file_ids: set[int] | None = None,
        visible_counts: tuple[int, int] | None = None,
        query: str | None = None,
    ) -> None:
        """Update compact selection and plan inclusion summary strip above ``#plan-tree``."""
        summary_matches = self.query("#tree-summary-label")
        if not summary_matches:
            return
        lbl = summary_matches.first(Static)
        plan_dict = getattr(self, "plan", None)
        excluded_set: set[str] = set(getattr(self, "excluded_paths", None) or set())

        if root_counts is not None:
            total_count, selected_count, included_count = root_counts
        else:
            all_files = (
                TreeViewMixin._collect_file_nodes_from_dict(self, plan_dict)
                if isinstance(plan_dict, dict) and plan_dict
                else []
            )
            selected_set: set[str] = set(getattr(self, "selected_paths", None) or set())
            visual_ids = (
                _collect_visual_selected_file_ids(self)
                if visual_file_ids is None
                else visual_file_ids
            )

            total_count = len(all_files)
            included_count = 0
            selected_count = 0
            for fi in all_files:
                pid = resolve_file_selection_id(
                    self,
                    fi,
                    str(fi.get("key") or ""),
                    str(fi.get("folder") or ""),
                )
                is_excl = (
                    bool(fi.get("is_excluded", False))
                    or fi.get("is_checked") is False
                    or (pid in excluded_set and "is_excluded" not in fi)
                    or str(fi.get("rating") or "").lower() == "negative"
                )
                if not is_excl:
                    included_count += 1
                if pid in selected_set or id(fi) in visual_ids:
                    selected_count += 1

        md_skipped = 0
        depth_note = ""
        if total_count > 0:
            scan_diag = self._get_active_scan_diagnostics()
            md_skipped = int((scan_diag or {}).get("max_depth") or 0)
            if md_skipped > 0:
                md_word = "subfolder" if md_skipped == 1 else "subfolders"
                depth_note = f" · {md_skipped} {md_word} skipped [D]"

        avail_width = getattr(getattr(lbl, "region", None), "width", 0) or 0
        eff_query = self._get_current_search_query() if query is None else query
        if eff_query:
            if visible_counts is not None:
                visible_count, visible_included_count = visible_counts
            else:
                visible_files = (
                    TreeViewMixin._collect_visible_file_nodes_from_dict(
                        self, plan_dict, query=eff_query
                    )
                    if isinstance(plan_dict, dict) and plan_dict
                    else []
                )
                visible_count = len(visible_files)
                visible_included_count = 0
                for fi in visible_files:
                    pid = resolve_file_selection_id(
                        self,
                        fi,
                        str(fi.get("key") or ""),
                        str(fi.get("folder") or ""),
                    )
                    is_excl = (
                        bool(fi.get("is_excluded", False))
                        or fi.get("is_checked") is False
                        or (pid in excluded_set and "is_excluded" not in fi)
                        or str(fi.get("rating") or "").lower() == "negative"
                    )
                    if not is_excl:
                        visible_included_count += 1
            summary_text = (
                f"Sel: {selected_count} · "
                f"Visible: {visible_count}/{total_count} ({visible_included_count} inc) · "
                f"Plan: {included_count}/{total_count} inc{depth_note}"
            )
            if md_skipped > 0 and avail_width > 0 and len(summary_text) > avail_width:
                summary_text = (
                    f"Sel: {selected_count} · "
                    f"Vis: {visible_count}/{total_count} · "
                    f"{md_skipped} skipped [D]"
                )
            lbl.update(summary_text)
        elif depth_note:
            summary_text = f"Sel: {selected_count} · Plan: {included_count}/{total_count}{depth_note}"
            if avail_width > 0 and len(summary_text) > avail_width:
                summary_text = (
                    f"Sel: {selected_count} · "
                    f"{included_count}/{total_count} · "
                    f"{md_skipped} skipped [D]"
                )
            lbl.update(summary_text)
        else:
            lbl.update(
                f"Selection: {selected_count} selected · Plan: {included_count} of {total_count} included"
            )

    def refresh_tree_selection_markers(self: TUIHostProtocol) -> None:
        """Refresh ``[●]``/``[ ]`` and ``[✓]``/``[EXCLUDED]`` row prefixes in place."""
        tree_matches = self.query("#plan-tree")
        if not tree_matches:
            return
        tree = tree_matches.first(Tree)
        selected_set: set[str] = set(getattr(self, "selected_paths", None) or set())
        excluded_set: set[str] = set(getattr(self, "excluded_paths", None) or set())
        raw_query = self._get_current_search_query()
        query = raw_query.strip().lower() if raw_query else ""
        plan_dict = getattr(self, "plan", None)
        selection_dependent_query = _query_depends_on_selection(query)

        cache = getattr(self, "_tree_selection_index", None)
        if (
            isinstance(cache, _TreeSelectionIndex)
            and isinstance(plan_dict, dict)
            and plan_dict
            and cache.plan_id == id(plan_dict)
            and cache.plan_top_len == len(plan_dict)
            and cache.tree_root is tree.root
            and cache.query == query
            and not selection_dependent_query
            and cache.last_excluded_paths == excluded_set
        ):
            visual_ids = _collect_visual_selected_file_ids(
                self, matching_ids=cache.matching_ids, query=query
            )
            if all(fid in cache.file_id_to_info for fid in visual_ids):
                changed_pids = selected_set ^ cache.last_selected_paths
                changed_visual_ids = visual_ids ^ cache.last_visual_file_ids
                candidate_file_ids: set[int] = set(changed_visual_ids)
                for pid in changed_pids:
                    candidate_file_ids.update(cache.pid_to_file_ids.get(pid, ()))

                changes: list[tuple[int, bool, int]] = []
                stale_exclusion = False
                for fid in candidate_file_ids:
                    pid = cache.file_selection_ids.get(fid)
                    was_sel = fid in cache.last_effective_selected_ids
                    is_sel = (pid in selected_set if pid is not None else False) or (
                        fid in visual_ids
                    )
                    if is_sel != was_sel:
                        node = cache.file_id_to_node.get(fid)
                        if node is not None:
                            data = getattr(node, "data", None)
                            info_dict = cache.file_id_to_info[fid]
                            if isinstance(data, dict):
                                is_excl = (
                                    bool(info_dict.get("is_excluded", False))
                                    or info_dict.get("is_checked") is False
                                    or (
                                        pid is not None
                                        and pid in excluded_set
                                        and "is_excluded" not in info_dict
                                    )
                                    or str(data.get("rating") or "").lower()
                                    == "negative"
                                )
                                is_chk = (
                                    False
                                    if is_excl
                                    else bool(info_dict.get("is_checked", True))
                                )
                                if is_excl != bool(
                                    data.get("is_excluded", False)
                                ) or is_chk != bool(data.get("is_checked", True)):
                                    stale_exclusion = True
                                    break
                        changes.append((fid, is_sel, 1 if is_sel else -1))

                if not stale_exclusion:
                    root_total, root_sel, root_inc = cache.root_counts
                    affected_folder_ids: set[int] = set()
                    for fid, is_sel, delta in changes:
                        if is_sel:
                            cache.last_effective_selected_ids.add(fid)
                        else:
                            cache.last_effective_selected_ids.discard(fid)
                        info_dict = cache.file_id_to_info[fid]
                        info_dict["is_selected"] = is_sel
                        root_sel += delta
                        for folder_id in cache.file_id_to_ancestors.get(fid, ()):
                            f_total, f_sel, f_inc = cache.folder_counts[folder_id]
                            cache.folder_counts[folder_id] = (
                                f_total,
                                f_sel + delta,
                                f_inc,
                            )
                            affected_folder_ids.add(folder_id)
                        node = cache.file_id_to_node.get(fid)
                        if node is not None:
                            data = getattr(node, "data", None)
                            if isinstance(data, dict):
                                data["is_selected"] = is_sel
                                is_inc = bool(
                                    data.get("is_checked", True)
                                ) and not bool(data.get("is_excluded", False))
                                _update_file_node_prefix(node, is_sel, is_inc)

                    for folder_id in affected_folder_ids:
                        f_node = cache.folder_id_to_node.get(folder_id)
                        if f_node is not None:
                            f_total, f_sel, f_inc = cache.folder_counts[folder_id]
                            _update_folder_node_prefix(f_node, f_total, f_sel, f_inc)

                    cache.root_counts = (root_total, root_sel, root_inc)
                    cache.last_selected_paths = set(selected_set)
                    cache.last_visual_file_ids = set(visual_ids)

                    if changes:
                        tree.refresh()
                    TreeViewMixin._update_tree_summary_strip(
                        self,
                        root_counts=cache.root_counts,
                        visual_file_ids=visual_ids,
                        visible_counts=cache.visible_counts,
                        query=query,
                    )
                    return

        file_selection_ids: dict[int, str] = {}
        matching_ids: set[int] | None = None
        if query and isinstance(plan_dict, dict) and plan_dict:
            matching_ids = TreeViewMixin._build_matching_node_ids(
                self,
                plan_dict,
                query,
                current_folder="",
                file_selection_ids=file_selection_ids,
            )
        visual_ids = _collect_visual_selected_file_ids(
            self, matching_ids=matching_ids, query=query
        )
        file_id_to_info: dict[int, dict[str, Any]] = {}
        file_id_to_ancestors: dict[int, tuple[int, ...]] = {}
        effective_selected_ids: set[int] = set()
        if isinstance(plan_dict, dict) and plan_dict:
            folder_counts, root_counts, visible_counts, _all_files = (
                TreeViewMixin._precompute_tree_render_stats(
                    self,
                    plan_dict,
                    current_folder="",
                    query=query,
                    matching_ids=matching_ids,
                    visual_file_ids=visual_ids,
                    file_selection_ids=file_selection_ids,
                    file_id_to_info=file_id_to_info,
                    file_id_to_ancestors=file_id_to_ancestors,
                    effective_selected_ids=effective_selected_ids,
                )
            )
        else:
            folder_counts = {}
            root_counts = (0, 0, 0)
            visible_counts = (0, 0)

        file_id_to_node: dict[int, TreeNode[Any]] = {}
        folder_id_to_node: dict[int, TreeNode[Any]] = {}

        def _refresh_node(node: TreeNode[Any]) -> None:
            data = getattr(node, "data", None)
            if isinstance(data, dict) and not data.get("is_empty_state"):
                if data.get("is_file"):
                    info = data.get("info")
                    info_dict = info if isinstance(info, dict) else {}
                    info_id = id(info_dict)
                    file_id_to_node[info_id] = node
                    pid = file_selection_ids.get(info_id)
                    if pid is None:
                        pid = resolve_file_selection_id(
                            self,
                            info_dict,
                            str(data.get("key") or ""),
                            str(data.get("folder") or ""),
                        )
                    is_excl = (
                        bool(data.get("is_excluded", False))
                        or bool(info_dict.get("is_excluded", False))
                        or (pid in excluded_set and "is_excluded" not in info_dict)
                        or str(data.get("rating") or "").lower() == "negative"
                    )
                    is_chk = (
                        False if is_excl else bool(info_dict.get("is_checked", True))
                    )
                    is_inc = is_chk and not is_excl
                    is_sel = pid in selected_set or info_id in visual_ids
                    data["is_selected"] = is_sel
                    data["is_excluded"] = is_excl
                    data["is_checked"] = is_chk
                    info_dict["is_selected"] = is_sel
                    _update_file_node_prefix(node, is_sel, is_inc)
                else:
                    info_dict = (
                        data.get("info") if isinstance(data.get("info"), dict) else {}
                    )
                    folder_id = id(info_dict)
                    folder_id_to_node[folder_id] = node
                    total_files, sel_c, inc_c = folder_counts.get(folder_id, (0, 0, 0))
                    _update_folder_node_prefix(node, total_files, sel_c, inc_c)
            for ch in node.children:
                _refresh_node(ch)

        _refresh_node(tree.root)
        if isinstance(plan_dict, dict) and plan_dict and not selection_dependent_query:
            setattr(
                self,
                "_tree_selection_index",
                _build_selection_index(
                    plan_dict=plan_dict,
                    tree_root=tree.root,
                    query=query,
                    matching_ids=matching_ids,
                    file_selection_ids=file_selection_ids,
                    file_id_to_info=file_id_to_info,
                    file_id_to_ancestors=file_id_to_ancestors,
                    file_id_to_node=file_id_to_node,
                    folder_id_to_node=folder_id_to_node,
                    folder_counts=folder_counts,
                    root_counts=root_counts,
                    visible_counts=visible_counts,
                    selected_paths=selected_set,
                    excluded_paths=excluded_set,
                    visual_file_ids=visual_ids,
                    effective_selected_ids=effective_selected_ids,
                ),
            )
        else:
            setattr(self, "_tree_selection_index", None)
        tree.refresh()
        TreeViewMixin._update_tree_summary_strip(
            self,
            root_counts=root_counts,
            visual_file_ids=visual_ids,
            visible_counts=visible_counts,
            query=query,
        )

    def _set_all_folders_expanded(self: TUIHostProtocol, expanded: bool) -> int:
        """Expand or collapse every destination folder node and persist in ``_tree_expansion_memory``."""
        if (
            not hasattr(self, "_tree_expansion_memory")
            or self._tree_expansion_memory is None
        ):
            self._tree_expansion_memory = {}
        expansion_memory = self._tree_expansion_memory

        def _record_plan_folders(d: dict[str, Any], prefix: str = "") -> None:
            for k, v in d.items():
                if isinstance(v, dict) and v.get("__type__") != "file":
                    sub = f"{prefix}/{k}" if prefix else k
                    expansion_memory[sub] = expanded
                    expansion_memory[str(k)] = expanded
                    _record_plan_folders(v, sub)

        if isinstance(self.plan, dict):
            _record_plan_folders(self.plan)

        tree_matches = self.query("#plan-tree")
        if not tree_matches:
            return 0
        tree = tree_matches.first(Tree)
        folder_count = 0
        snap: dict[str, bool] = {}

        def _apply_nodes(node: TreeNode[Any]) -> None:
            nonlocal folder_count
            ndata = getattr(node, "data", None)
            if (
                node is not tree.root
                and isinstance(ndata, dict)
                and not ndata.get("is_file")
                and not ndata.get("is_empty_state")
            ):
                folder_count += 1
                fkey = ndata.get("filepath") or ndata.get("folder") or ndata.get("key")
                if fkey:
                    expansion_memory[str(fkey)] = expanded
                    snap[str(fkey)] = expanded
                if expanded:
                    node.expand()
                else:
                    node.collapse()
            for ch in node.children:
                _apply_nodes(ch)

        tree.root.expand()
        _apply_nodes(tree.root)
        setattr(self, "_last_rendered_expansion_snapshot", snap)

        if not expanded and tree.cursor_node and tree.cursor_node is not tree.root:
            top_collapsed: TreeNode[Any] | None = None
            curr = tree.cursor_node.parent
            while curr and curr is not tree.root:
                if not curr.is_expanded:
                    top_collapsed = curr
                curr = curr.parent
            if top_collapsed is not None:
                tree.move_cursor(top_collapsed)
                self.active_tree_node = top_collapsed
        tree.refresh()
        return folder_count

    def action_collapse_all(self: TUIHostProtocol) -> None:
        """Collapse all destination folders in ``#plan-tree``."""
        count = TreeViewMixin._set_all_folders_expanded(self, expanded=False)
        self.announce(f"Collapsed {count} folder(s) in sorting plan.")

    def action_expand_all(self: TUIHostProtocol) -> None:
        """Expand all destination folders in ``#plan-tree``."""
        count = TreeViewMixin._set_all_folders_expanded(self, expanded=True)
        self.announce(f"Expanded {count} folder(s) in sorting plan.")

    def _cancel_pending_file_explanation(self: TUIHostProtocol) -> int:
        """Cancel any in-flight inline routing explanation worker and bump generation."""
        next_gen = int(getattr(self, "_explain_generation", 0)) + 1
        self._explain_generation = next_gen
        self._explain_target_key = None
        workers_mgr = getattr(self, "workers", None)
        if workers_mgr is not None:
            with contextlib.suppress(
                ScreenStackError, RuntimeError, LookupError, AttributeError
            ):
                workers_mgr.cancel_group(self, "plan-tree-explain")
        return next_gen

    def _resolve_focused_file_explain_context(
        self: TUIHostProtocol,
    ) -> dict[str, Any] | None:
        """Resolve focused file node metadata and paths for explanation or rule handoff."""
        active_node = self._get_active_node()
        if active_node is None:
            return None
        raw_data = getattr(active_node, "data", None)
        if not isinstance(raw_data, dict):
            return None
        data: dict[str, Any] = raw_data
        if not data.get("is_file"):
            return None
        key = str(data.get("key") or "")
        folder = str(data.get("folder") or "(Root)")
        target_folder = folder if folder != "(Root)" else ""
        raw_info = data.get("info")
        info: dict[str, Any] = dict(raw_info) if isinstance(raw_info, dict) else {}
        src_filepath = (
            str(data["filepath"])
            if data.get("filepath")
            else TreeViewMixin._resolve_file_source_path(self, info, key, target_folder)
        )
        source_root = str(
            info.get("source_root") or getattr(self, "base_dir", "") or ""
        )
        raw_sp = str(info.get("source_path") or key or "")
        if "::" in raw_sp:
            sp_root, rel_path = raw_sp.split("::", 1)
            source_root = sp_root or source_root
        else:
            rel_path = raw_sp
        abs_path: str | None = None
        if src_filepath and os.path.isabs(src_filepath):
            abs_path = os.path.abspath(src_filepath)
        elif source_root and rel_path:
            abs_path = os.path.abspath(os.path.join(source_root, rel_path))
        elif src_filepath:
            abs_path = os.path.abspath(src_filepath)
        return {
            "data": dict(data),
            "key": key,
            "folder": folder,
            "info": info,
            "src_filepath": src_filepath,
            "source_root": source_root,
            "rel_path": rel_path,
            "abs_path": abs_path,
            "target_key": src_filepath or key,
        }

    def action_explain_focused_file(
        self: TUIHostProtocol, from_character: bool = False
    ) -> None:
        """Run an asynchronous offline routing explanation for the focused plan file."""
        if from_character:
            if not self._tree_has_focus() or not self._character_shortcuts_enabled():
                return
        if self._is_text_control_focused(allow_tree_search=True):
            return
        ctx = TreeViewMixin._resolve_focused_file_explain_context(self)
        if ctx is None:
            self.notify(
                "Focus a file in the plan tree to explain its routing.",
                severity="information",
            )
            return

        generation = TreeViewMixin._cancel_pending_file_explanation(self)
        target_key = str(ctx["target_key"])
        self._explain_target_key = target_key

        data = ctx["data"]
        info = ctx["info"]
        lock_err = TreeViewMixin._get_invalid_lock_error(
            self, ctx["src_filepath"], ctx["key"]
        )
        base_lines = format_file_inspector_lines(
            key=ctx["key"],
            path_display=ctx["src_filepath"] or data.get("filepath"),
            folder=ctx["folder"],
            locked="Yes [LOCKED]" if data.get("is_locked") else "No",
            rating=data.get("rating") or "None",
            info=info,
            lock_error=lock_err,
            is_collision=bool(data.get("is_collision")),
            conflict_policy=(
                data.get("conflict_policy")
                or getattr(self.settings, "CONFLICT_POLICY", "rename")
            ),
        )
        base_lines.extend(["", "[dim]Running offline routing explanation...[/dim]"])
        with contextlib.suppress(Exception):
            meta_widget = self.query_one("#meta-details", Static)
            meta_widget.update("\n".join(base_lines))

        get_active_settings = getattr(self, "get_active_settings", None)
        eff_settings = (
            get_active_settings() if callable(get_active_settings) else self.settings
        )
        TreeViewMixin._run_focused_file_explain_worker(
            self,
            ctx,
            eff_settings,
            getattr(self, "db", None),
            generation,
        )

    @work(thread=True, exclusive=True, group="plan-tree-explain")
    def _run_focused_file_explain_worker(
        self: TUIHostProtocol,
        ctx: dict[str, Any],
        eff_settings: Any,
        eff_db: Any,
        generation: int,
    ) -> None:
        """Execute ``explain_file_routing`` off the UI thread for the focused tree node."""
        from app.core.metadata import explain_file_routing

        worker = get_current_worker()
        if worker.is_cancelled or generation != getattr(self, "_explain_generation", 0):
            return
        exp = explain_file_routing(
            str(ctx["rel_path"] or ctx["key"]),
            eff_settings,
            abs_file_path=ctx["abs_path"],
            db=eff_db,
            base_dir=ctx["source_root"] or getattr(self, "base_dir", None),
            plan_node_info=ctx["info"],
        )
        if worker.is_cancelled or generation != getattr(self, "_explain_generation", 0):
            return
        with contextlib.suppress(RuntimeError, ScreenStackError):
            self.call_from_thread(
                TreeViewMixin._apply_focused_file_explanation,
                self,
                ctx,
                exp,
                generation,
            )

    def _apply_focused_file_explanation(
        self: TUIHostProtocol,
        ctx: dict[str, Any],
        exp: Any,
        generation: int,
    ) -> None:
        """Render the completed routing trace inline in ``#meta-details`` on the UI thread."""
        if generation != getattr(self, "_explain_generation", 0):
            return
        if ctx["target_key"] != getattr(self, "_explain_target_key", None):
            return

        data = ctx["data"]
        info = ctx["info"]
        lock_err = TreeViewMixin._get_invalid_lock_error(
            self, ctx["src_filepath"], ctx["key"]
        )
        lines = format_file_inspector_lines(
            key=ctx["key"],
            path_display=ctx["src_filepath"] or data.get("filepath"),
            folder=ctx["folder"],
            locked="Yes [LOCKED]" if data.get("is_locked") else "No",
            rating=data.get("rating") or "None",
            info=info,
            lock_error=lock_err,
            is_collision=bool(data.get("is_collision")),
            conflict_policy=(
                data.get("conflict_policy")
                or getattr(self.settings, "CONFLICT_POLICY", "rename")
            ),
        )
        lines.extend(format_routing_explanation_lines(exp))
        text = "\n".join(lines)
        with contextlib.suppress(Exception):
            meta_widget = self.query_one("#meta-details", Static)
            meta_widget.update(text)
        if getattr(exp, "matched", False) and getattr(exp, "winning_rule", None):
            winner = exp.winning_rule
            self.announce(
                f"Routing trace for '{ctx['key']}': matched [{winner.tier}] '{winner.rule_label}'."
            )
        elif getattr(exp, "halted", False):
            self.announce(
                f"Routing trace for '{ctx['key']}': halted by '{exp.halted_by}'."
            )
        else:
            non_rule = getattr(exp, "non_rule_summary", None)
            if non_rule and getattr(non_rule, "routed_by", None):
                self.announce(
                    f"Routing trace for '{ctx['key']}': non-rule placement ({non_rule.routed_by})."
                )
            else:
                self.announce(
                    f"Routing trace for '{ctx['key']}': no static rule matched."
                )
