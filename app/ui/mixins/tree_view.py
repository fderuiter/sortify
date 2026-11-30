"""Plan tree rendering, search filtering and the inspector panel for the TUI."""

import logging
import os
import posixpath
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any, NamedTuple

from rich.text import Text
from textual.widgets import Input, Static, Tree
from textual.widgets.tree import TreeNode

from app.core.path_utils import _is_absolute_path
from app.ui.markup_utils import (
    escape_textual_markup,
    format_file_inspector_lines,
    format_folder_inspector_lines,
)
from app.ui.protocols import TUIHostProtocol
from app.ui.widgets.path_diff import (
    format_folder_path_comparison,
    format_side_by_side_path_comparison,
)

logger = logging.getLogger(__name__)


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


class TreeViewMixin:
    """Render the plan tree, filter it by search query and fill the inspector."""

    _tree_expansion_memory: dict[str, bool] = {}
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

        def _walk(node: TreeNode):
            data = getattr(node, "data", {}) or {}
            if isinstance(data, dict):
                key = data.get("filepath") or data.get("folder") or data.get("key")
                if key and not data.get("is_file") and not search_query:
                    self._tree_expansion_memory[key] = node.is_expanded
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

                if not search_query and key in expansion_memory:
                    if expansion_memory[key]:
                        node.expand()
                    else:
                        node.collapse()
            for child in node.children:
                _walk(child)

        _walk(tree.root)
        if target_cursor_node:
            curr = target_cursor_node.parent
            while curr:
                curr.expand()
                curr = curr.parent
            tree.select_node(target_cursor_node)
            self.active_tree_node = target_cursor_node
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

    def _build_matching_node_ids(
        self: TUIHostProtocol,
        plan_dict: dict[str, Any],
        query: str,
        current_folder: str = "",
    ) -> set[int]:
        """Perform a single O(N) bottom-up pass returning a set of dictionary object IDs matching the query."""
        matching_ids: set[int] = set()
        if not query or not isinstance(plan_dict, dict):
            return matching_ids

        def _walk(d: dict[str, Any], folder: str) -> bool:
            has_match = False
            for k, v in d.items():
                if isinstance(v, dict):
                    if v.get("__type__") == "file":
                        filepath = TreeViewMixin._resolve_file_source_path(
                            self, v, k, folder
                        )
                        target_filename = str(v.get("target_filename", ""))
                        if (
                            query in k.lower()
                            or query in filepath.lower()
                            or query in target_filename.lower()
                        ):
                            matching_ids.add(id(v))
                            has_match = True
                    else:
                        sub_folder = (Path(folder) / k).as_posix() if folder else k
                        folder_direct_match = (
                            query in k.lower() or query in sub_folder.lower()
                        )
                        child_match = _walk(v, sub_folder)
                        if folder_direct_match or child_match:
                            matching_ids.add(id(v))
                            has_match = True
            return has_match

        _walk(plan_dict, current_folder)
        return matching_ids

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

            if not self._has_file_nodes(self.plan) and not self._has_folder_nodes(
                self.plan
            ):
                scan_diag = self._get_active_scan_diagnostics()
                from app.core.scanner import format_scan_diagnostics_summary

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
                        f"   Skipped by scan filters: {diag_summary}",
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
                matching_ids = (
                    self._build_matching_node_ids(self.plan, query) if query else None
                )
                crit_index = self._build_path_lookup_index(
                    getattr(self, "critical_error_paths", set())
                )
                warn_index = self._build_path_lookup_index(
                    getattr(self, "warning_paths", set())
                )
                collision_index = self._build_path_lookup_index(
                    getattr(self, "collision_paths", set())
                )
                nodes_added = self._build_tree_nodes(
                    self.plan,
                    tree.root,
                    current_folder="",
                    query=query,
                    matching_ids=matching_ids,
                    crit_index=crit_index,
                    warn_index=warn_index,
                    collision_index=collision_index,
                )
                if query and nodes_added == 0:
                    tree.root.add_leaf(
                        f"🔍 No matching tree nodes found for '{search_query}'",
                        data={"is_empty_state": True, "action": "info"},
                    )
            tree.root.expand_all()
            self._restore_tree_state(tree, query)
            active_node = getattr(self, "active_tree_node", None)
            if tree.cursor_node and tree.cursor_node.data:
                self._update_inspector(tree.cursor_node, announce=False)
            elif active_node is not None and active_node.data:
                self._update_inspector(active_node, announce=False)
            else:
                self._update_inspector(None, announce=False)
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
                folder_matches = query in k.lower() or query in sub_folder.lower()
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
    ) -> int:
        """Recursively build tree nodes, filtering by search query if specified. Returns count of nodes added."""
        added_count = 0
        if query and matching_ids is None:
            matching_ids = self._build_matching_node_ids(
                node_dict, query, current_folder=current_folder
            )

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

                is_excluded = file_info.get("is_excluded", False)
                if "is_checked" not in file_info:
                    is_checked = not is_excluded
                else:
                    is_checked = file_info.get("is_checked", True)
                if is_excluded:
                    is_checked = False
                file_info["is_checked"] = is_checked
                file_info["is_excluded"] = is_excluded

                is_crit_node = crit_lookup._matches_node(filepath, file_key)
                is_warn_node = not is_crit_node and warn_lookup._matches_node(
                    filepath, file_key
                )

                cb_str = "[x]" if is_checked else "[ ]"
                label_parts = [cb_str]
                if is_crit_node:
                    label_parts.append("[ERR]")
                elif is_warn_node:
                    label_parts.append("[WARN]")
                if is_invalid_lock:
                    label_parts.append("[LOCK WARNING]")
                elif is_locked:
                    label_parts.append("[LOCKED]")
                if is_excluded:
                    label_parts.append("[EXCLUDED]")

                source_root = file_info.get("source_root")
                if source_root:
                    root_name = os.path.basename(source_root) or source_root
                    label_parts.append(f"[ROOT: {root_name}]")

                if rating == "positive":
                    label_parts.append("[+]")
                elif rating == "negative":
                    label_parts.append("[-]")

                routed_by = str(file_info.get("routed_by") or "").strip().lower()
                has_policy_prio = file_info.get("policy_priority") is not None
                if routed_by == "jev_classifier" or file_info.get("is_jev"):
                    routing_badge = "[JEV]"
                elif has_policy_prio or routed_by in {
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
                    routing_badge = "[POLICY]"
                elif routed_by == "keyword":
                    routing_badge = "[KEYWORD]"
                elif routed_by == "learned":
                    routing_badge = "[LEARNED]"
                elif routed_by == "pattern":
                    routing_badge = "[PATTERN]"
                elif routed_by == "extension_category":
                    routing_badge = "[EXT]"
                elif routed_by == "historical":
                    routing_badge = "[HIST]"
                elif routed_by == "similarity":
                    routing_badge = "[SIM]"
                elif routed_by == "existing_folder":
                    routing_badge = "[FOLDER]"
                elif routed_by == "fallback":
                    routing_badge = "[FALLBACK]"
                else:
                    routing_badge = "[CLUSTER]"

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

                label_parts.append(file_key)
                if target_filename and target_filename != file_key:
                    label_parts.append(f"-> {target_filename}")
                label_parts.append(routing_badge)

                label_str = cb_str + " 📄 " + " ".join(label_parts[1:])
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
                    "is_collision": is_collision,
                    "conflict_policy": pol,
                    "target_path": target_path,
                    "routing_badge": routing_badge,
                }
                parent_item.add_leaf(text_obj, data=node_data)
                added_count += 1
            elif isinstance(v, dict):
                sub_folder = (
                    (Path(current_folder) / k).as_posix() if current_folder else k
                )
                folder_matches = (
                    (query in k.lower() or query in sub_folder.lower())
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
                child_files = TreeViewMixin._collect_file_nodes_from_dict(
                    self, v, current_folder=sub_folder
                )
                if child_files:
                    checked_count = sum(
                        1
                        for f in child_files
                        if f.get("is_checked", True) and not f.get("is_excluded", False)
                    )
                    if checked_count == len(child_files):
                        folder_cb = "[x] "
                    elif checked_count > 0:
                        folder_cb = "[-] "
                    else:
                        folder_cb = "[ ] "
                else:
                    folder_cb = ""

                child_tree_node = parent_item.add(
                    Text(f"{folder_cb}📁 {k}"), data=node_data, expand=True
                )
                child_added = self._build_tree_nodes(
                    v,
                    child_tree_node,
                    current_folder=sub_folder,
                    query=query,
                    parent_folder_matches=parent_folder_matches or folder_matches,
                    matching_ids=matching_ids,
                    crit_index=crit_lookup,
                    warn_index=warn_lookup,
                    collision_index=col_lookup,
                )
                added_count += 1 + child_added

        return added_count

    def _update_inspector(
        self: TUIHostProtocol, node_or_data: Any = None, announce: bool = True
    ) -> str:
        """Update and return formatted metadata text for the inspector panel and path comparison pane."""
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
