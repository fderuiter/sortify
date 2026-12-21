"""Plan tree selection, include/exclude, reassign, rename, lock and rating actions."""

import contextlib
import logging
import os
from typing import TYPE_CHECKING, Any

from textual.app import AppError, ScreenError
from textual.css.query import QueryError
from textual.widgets.tree import TreeNode

from app.ui.mixins.tree_view import (
    _get_valid_selection_index_for_plan,
    _is_structured_tree_query,
    resolve_file_selection_id,
)
from app.ui.protocols import TUIHostProtocol
from app.ui.tree_search import collect_scoped_file_nodes

logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from app.ui.modals.edit import RenameResult


def _resolve_plan_folder_dict(
    plan: dict[str, Any], folder_path: str, *, create: bool = False
) -> dict[str, Any] | None:
    """Resolve a flat or slash-delimited nested folder dictionary inside ``plan``."""
    from app.core.path_utils import resolve_plan_folder_dict

    return resolve_plan_folder_dict(plan, folder_path, create=create)


def _resolve_item_keywords(
    host: Any,
    info_dict: dict[str, Any],
    db_base: str,
    doc_relpath: str,
) -> str:
    """Resolve extracted document keywords from plan node metadata or persisted document text."""
    if not isinstance(info_dict, dict):
        return ""

    from app.core.sensitivity_evaluator import (
        SENSITIVITY_TIER_RANK,
        sensitivity_tier_rank,
    )

    policy_action = str(info_dict.get("policy_action") or "").strip().lower()
    sens_rating = str(info_dict.get("sensitivity_rating") or "").strip().upper()
    sens_eval_status = (
        str(info_dict.get("sensitivity_evaluation_status") or "").strip().upper()
    )
    if (
        bool(info_dict.get("is_excluded"))
        or bool(info_dict.get("excluded"))
        or info_dict.get("is_checked") is False
        or policy_action
        in ("trash", "quarantine", "unarchive", "sensitivity_hold", "redact")
        or sensitivity_tier_rank(sens_rating) >= SENSITIVITY_TIER_RANK["HIGH"]
        or sens_rating == "UNVERIFIED"
        or sens_eval_status in ("ERROR", "TRUNCATED")
    ):
        return ""

    existing = str(info_dict.get("keywords") or "").strip()
    if existing:
        return existing

    app_session = getattr(host, "app_session", None)
    db = getattr(app_session, "db", None) if app_session is not None else None
    if db is None or not doc_relpath or not callable(getattr(db, "get_document", None)):
        return ""

    try:
        doc = db.get_document(db_base, doc_relpath)
    except (OSError, RuntimeError, ValueError, TypeError):
        return ""
    if not isinstance(doc, dict):
        return ""
    raw_text = doc.get("extracted_text")
    if (
        not isinstance(raw_text, str)
        or not raw_text.strip()
        or raw_text.startswith("[STATUS:")
    ):
        return ""

    from app.core.file_renamer import FileRenamerEngine

    renamer = FileRenamerEngine(runtime_settings=getattr(host, "settings", None))
    safe_kw, _ = renamer._extract_contextual_keywords(raw_text)
    if safe_kw:
        info_dict["keywords"] = safe_kw
    return safe_kw


def _resolve_source_disk_path(
    base_dir: str | None,
    key_val: str,
    folder_val: str,
    info_dict: dict[str, Any],
    explicit_fp: str | None = None,
) -> str | None:
    """Locate the physical source file on disk before or after moves execute."""
    src_root = str(info_dict.get("source_root") or base_dir or "")
    candidates: list[str] = []

    info_fp = info_dict.get("filepath")
    if isinstance(info_fp, str) and info_fp.strip():
        candidates.append(info_fp.strip())

    src_rel = info_dict.get("source_path")
    if isinstance(src_rel, str) and src_rel.strip():
        eff_root = src_root
        clean_rel = src_rel.strip()
        if "::" in clean_rel:
            eff_root, clean_rel = clean_rel.split("::", 1)
        candidates.append(
            os.path.join(eff_root, clean_rel)
            if eff_root and not os.path.isabs(clean_rel)
            else clean_rel
        )

    rel_src = info_dict.get("relative_source")
    if isinstance(rel_src, str) and rel_src.strip():
        eff_root = src_root
        clean_rs = rel_src.strip()
        if "::" in clean_rs:
            eff_root, clean_rs = clean_rs.split("::", 1)
        if eff_root:
            if folder_val:
                candidates.append(
                    os.path.normpath(os.path.join(eff_root, folder_val, clean_rs))
                )
            candidates.append(os.path.normpath(os.path.join(eff_root, clean_rs)))
        else:
            candidates.append(clean_rs)

    if key_val:
        eff_root = src_root
        clean_key = key_val
        if "::" in clean_key:
            eff_root, clean_key = clean_key.split("::", 1)
        if eff_root and not os.path.isabs(clean_key):
            candidates.append(os.path.join(eff_root, clean_key))
        else:
            candidates.append(clean_key)

    if isinstance(explicit_fp, str) and explicit_fp.strip():
        candidates.append(explicit_fp.strip())

    for cand in candidates:
        if cand and os.path.isfile(cand):
            return cand
    return candidates[0] if candidates else None


def _find_file_in_plan(
    plan: dict[str, Any],
    file_key: str,
    target_info: Any = None,
    current_folder: str = "",
) -> tuple[str, dict[str, Any] | None, Any]:
    """Recursively locate ``file_key`` (or ``target_info``) inside a nested ``plan``."""
    for k, v in plan.items():
        if isinstance(v, dict) and v.get("__type__") == "file":
            if (target_info is not None and v is target_info) or (
                bool(file_key) and k == file_key
            ):
                return current_folder, plan, v
        elif isinstance(v, dict):
            sub_folder = f"{current_folder}/{k}" if current_folder else k
            found_folder, found_container, found_val = _find_file_in_plan(
                v, file_key, target_info=target_info, current_folder=sub_folder
            )
            if found_container is not None:
                return found_folder, found_container, found_val
    return "", None, None


def _find_key_for_info(plan: dict[str, Any], target_info: Any) -> tuple[str, str]:
    """Return ``(folder_path, key)`` for ``target_info`` object identity inside ``plan``."""
    for k, v in plan.items():
        if v is target_info:
            return "", k
        if isinstance(v, dict) and v.get("__type__") != "file":
            sub_folder, sub_key = _find_key_for_info(v, target_info)
            if sub_key:
                full_folder = f"{k}/{sub_folder}" if sub_folder else k
                return full_folder, sub_key
    return "", ""


def _build_info_key_index(plan: dict[str, Any] | None) -> dict[int, tuple[str, str]]:
    """Walk ``plan`` once and map ``id(node)`` to ``(folder_path, key)``."""
    index: dict[int, tuple[str, str]] = {}
    if not isinstance(plan, dict):
        return index

    def _walk(node: dict[str, Any], prefix: str) -> None:
        for k, v in node.items():
            if k:
                index.setdefault(id(v), (prefix, k))
            if isinstance(v, dict) and v.get("__type__") != "file":
                sub_prefix = f"{prefix}/{k}" if prefix else k
                _walk(v, sub_prefix)

    _walk(plan, "")
    return index


def _collect_plan_folders(plan: dict[str, Any], prefix: str = "") -> list[str]:
    """Recursively collect slash-delimited folder paths present in ``plan``."""
    from app.core.path_utils import collect_plan_folder_paths

    return collect_plan_folder_paths(plan, prefix=prefix)


def _make_manual_edit_key(db_base_dir: str, doc_relpath: str) -> str:
    """Build canonical lookup key for ``_manual_plan_edits``."""
    norm_rel = doc_relpath.replace("\\", "/").lstrip("/")
    if db_base_dir:
        norm_base = os.path.normcase(os.path.normpath(os.path.abspath(db_base_dir)))
        return f"{norm_base}::{norm_rel}"
    return norm_rel


def _resolve_source_identity(
    host: Any,
    file_key: str | None = None,
    filepath: str | None = None,
    info: dict[str, Any] | None = None,
) -> tuple[str, str, str]:
    """Resolve ``(db_base_dir, doc_relpath, abs_filepath)`` for a plan file node."""
    from app.core.path_utils import safe_relpath

    info_dict = info if isinstance(info, dict) else {}
    host_base = str(getattr(host, "base_dir", "") or "")

    db_base_dir = str(info_dict.get("source_root") or "")
    if not db_base_dir and isinstance(file_key, str) and "::" in file_key:
        db_base_dir = file_key.split("::", 1)[0]
    if (
        not db_base_dir
        and isinstance(info_dict.get("source_path"), str)
        and "::" in str(info_dict["source_path"])
    ):
        db_base_dir = str(info_dict["source_path"]).split("::", 1)[0]
    if not db_base_dir:
        db_base_dir = host_base

    raw_src: Any = (
        info_dict.get("source_path")
        or info_dict.get("filepath")
        or filepath
        or file_key
        or ""
    )
    raw_src_str = str(raw_src)
    if "::" in raw_src_str:
        parsed_root, raw_src_str = raw_src_str.split("::", 1)
        if not info_dict.get("source_root") and parsed_root:
            db_base_dir = parsed_root

    if not raw_src_str:
        return db_base_dir, "", ""

    if os.path.isabs(raw_src_str):
        abs_fp = os.path.normpath(raw_src_str)
        if db_base_dir:
            rel = safe_relpath(abs_fp, db_base_dir).replace("\\", "/")
            if not rel.startswith(".."):
                return db_base_dir, rel, abs_fp
        if host_base:
            rel_host = safe_relpath(abs_fp, host_base).replace("\\", "/")
            if not rel_host.startswith(".."):
                return host_base, rel_host, abs_fp
        return db_base_dir, os.path.basename(abs_fp), abs_fp

    doc_relpath = raw_src_str.replace("\\", "/").lstrip("/")
    abs_fp = (
        os.path.normpath(os.path.join(db_base_dir, doc_relpath))
        if db_base_dir
        else doc_relpath
    )
    return db_base_dir, doc_relpath, abs_fp


def _get_pending_persistence(host: Any) -> Any:
    """Return or lazily initialize ``host._pending_persistence``."""
    from app.ui.staging_history import PendingPersistenceQueue

    queue = getattr(host, "_pending_persistence", None)
    if queue is None:
        queue = PendingPersistenceQueue()
        setattr(host, "_pending_persistence", queue)
    return queue


def _commit_staging_edit(
    host: Any, action: str, description: str, before_snapshot: Any
) -> None:
    """Record a completed staging edit on ``host._staging_history`` and refresh status."""
    from app.ui.staging_history import StagingHistoryManager, capture_staging_snapshot

    history = getattr(host, "_staging_history", None)
    if history is None:
        history = StagingHistoryManager()
        setattr(host, "_staging_history", history)
    history.record(action, description, before_snapshot, capture_staging_snapshot(host))
    update_status = getattr(host, "update_status", None)
    if callable(update_status):
        update_status()
    refresh_bindings = getattr(host, "refresh_bindings", None)
    if callable(refresh_bindings):
        with contextlib.suppress(RuntimeError, LookupError):
            refresh_bindings()


def _record_manual_edit(
    host: Any,
    db_base_dir: str,
    doc_relpath: str,
    abs_filepath: str = "",
    **updates: Any,
) -> None:
    """Persist manual node edits in ``host._manual_plan_edits`` keyed by source ``doc_relpath``."""
    if not doc_relpath:
        return
    edits_map = getattr(host, "_manual_plan_edits", None)
    if not isinstance(edits_map, dict):
        return
    key = _make_manual_edit_key(db_base_dir, doc_relpath)
    entry = edits_map.setdefault(
        key,
        {
            "db_base_dir": db_base_dir,
            "doc_relpath": doc_relpath,
            "abs_filepath": abs_filepath,
        },
    )
    if abs_filepath and not entry.get("abs_filepath"):
        entry["abs_filepath"] = abs_filepath
    for k, v in updates.items():
        if v is None and k in ("folder", "target_filename", "rename_source"):
            entry.pop(k, None)
        else:
            entry[k] = v


def _normalize_validated_folder(raw_folder: str) -> str:
    """Validate relative ``raw_folder`` with ``validate_target_path`` and return slash-normalized string."""
    from app.core.path_utils import validate_target_path

    validate_target_path(raw_folder)
    return "/".join(p for p in raw_folder.replace("\\", "/").strip("/").split("/") if p)


def _update_node_relative_source(
    info_dict: dict[str, Any],
    db_base_dir: str,
    abs_filepath: str,
    target_folder: str,
) -> None:
    """Refresh ``relative_source`` on ``info_dict`` after moving to ``target_folder``."""
    if not abs_filepath or not db_base_dir:
        return
    from app.core.path_utils import _is_absolute_path, safe_relpath

    dest_base = (
        target_folder
        if _is_absolute_path(target_folder)
        else (
            os.path.join(db_base_dir, target_folder) if target_folder else db_base_dir
        )
    )
    try:
        info_dict["relative_source"] = safe_relpath(abs_filepath, dest_base).replace(
            "\\", "/"
        )
    except ValueError:
        info_dict["relative_source"] = abs_filepath


def _persist_manual_folders_to_cache(host: Any) -> None:
    """Persist ``host._manual_empty_folders`` to workspace ``CacheManager``."""
    manual_folders = getattr(host, "_manual_empty_folders", set())
    source_dirs = getattr(host, "source_dirs", None) or (
        [host.base_dir] if getattr(host, "base_dir", None) else []
    )
    valid_dirs = [str(s_dir) for s_dir in source_dirs if s_dir]
    if not valid_dirs:
        return
    session = getattr(host, "app_session", None)
    cache_mgr = getattr(session, "cache_manager", None) if session is not None else None
    if cache_mgr is not None:
        for s_dir in valid_dirs:
            cache_mgr.save_manual_folders(s_dir, manual_folders)
        return
    try:
        from app.core.db_conn import DB_ERRORS
        from app.core.services import acquire_services

        with acquire_services() as lease:
            for s_dir in valid_dirs:
                lease.cache.save_manual_folders(s_dir, manual_folders)
    except (*DB_ERRORS, OSError, RuntimeError, ValueError, TypeError):
        return


def _remap_learned_rules_for_folder_rename(
    settings_obj: Any,
    old_folder_path: str,
    new_folder_path: str,
    base_dir: str | None = None,
) -> int:
    """Remap ``LEARNED_RULES`` and ``DISABLED_LEARNED_RULES`` destinations after folder rename."""
    if settings_obj is None:
        return 0
    from app.core.path_utils import _is_absolute_path

    if _is_absolute_path(old_folder_path) or _is_absolute_path(new_folder_path):
        return 0
    old_norm = old_folder_path.replace("\\", "/").strip("/")
    new_norm = new_folder_path.replace("\\", "/").strip("/")
    if not old_norm or not new_norm or old_norm == new_norm:
        return 0

    def _remap_mapping(mapping: dict[str, str]) -> tuple[dict[str, str], int]:
        updated: dict[str, str] = {}
        count = 0
        for pat, dest in mapping.items():
            dest_norm = str(dest).replace("\\", "/").strip("/")
            if dest_norm == old_norm:
                updated[pat] = new_norm
                count += 1
            elif dest_norm.startswith(f"{old_norm}/"):
                suffix = dest_norm[len(old_norm) + 1 :]
                updated[pat] = f"{new_norm}/{suffix}"
                count += 1
            else:
                updated[pat] = dest
        return updated, count

    total_remapped = 0
    views_to_check: list[Any] = [settings_obj]
    from app.config import resolve_scoped_settings

    raw_scopes = getattr(settings_obj, "FOLDER_RULE_SCOPES", {}) or {}
    scope_dirs: list[str] = []
    if isinstance(raw_scopes, dict):
        scope_dirs.extend(str(k) for k in raw_scopes if k)
    if base_dir and str(base_dir) not in scope_dirs:
        scope_dirs.append(str(base_dir))
    for s_dir in scope_dirs:
        scoped_v = resolve_scoped_settings(
            settings_obj, s_dir, fallback_to_global=False
        )
        if scoped_v is not None and scoped_v is not settings_obj:
            views_to_check.append(scoped_v)

    for view in views_to_check:
        active_map = dict(getattr(view, "LEARNED_RULES", {}) or {})
        if active_map:
            new_active, c_act = _remap_mapping(active_map)
            if c_act > 0:
                view.LEARNED_RULES = new_active
                total_remapped += c_act
        dis_map = dict(getattr(view, "DISABLED_LEARNED_RULES", {}) or {})
        if dis_map:
            new_dis, c_dis = _remap_mapping(dis_map)
            if c_dis > 0:
                view.DISABLED_LEARNED_RULES = new_dis
                total_remapped += c_dis

    if total_remapped > 0 and hasattr(settings_obj, "flush"):
        settings_obj.flush()
    return total_remapped


class SelectionActionsMixin:
    """Key-bound actions that select, edit and rate nodes in the plan tree."""

    def _reset_shift_range_anchor(self: TUIHostProtocol) -> None:
        """Reset anchor state used for reversible Shift+Up/Down range selection."""
        setattr(self, "_shift_range_anchor_node", None)
        setattr(self, "_shift_range_base_selected", None)
        setattr(self, "_shift_range_last_target_node", None)

    def _clear_transient_selection(self: TUIHostProtocol) -> bool:
        """Reset ``selected_paths``, visual range mode, shift anchor, and ``is_selected`` flags."""
        had_selection = bool(getattr(self, "selected_paths", None))
        had_visual = bool(getattr(self, "visual_select_active", False)) or bool(
            getattr(self, "visual_selected_nodes", None)
        )
        if hasattr(self, "selected_paths") and self.selected_paths is not None:
            self.selected_paths.clear()
        self.visual_select_active = False
        self.visual_selected_nodes = []
        SelectionActionsMixin._reset_shift_range_anchor(self)
        if isinstance(getattr(self, "plan", None), dict):
            for fi in self._collect_file_nodes_from_dict(self.plan):
                if fi.get("is_selected"):
                    fi["is_selected"] = False
        return had_selection or had_visual

    def action_clear_selection(self: TUIHostProtocol) -> None:
        """Clear active transient edit selections and visual range mode."""
        prev_count = len(getattr(self, "selected_paths", None) or ())
        cleared = SelectionActionsMixin._clear_transient_selection(self)
        self.refresh_tree_selection_markers()
        if cleared:
            if prev_count > 0:
                self.announce(f"Cleared selection ({prev_count} file item(s)).")
            else:
                self.announce("Cleared active selection.")
        else:
            self.announce("No active selection to clear.")

    def register_visual_selected_node(
        self: TUIHostProtocol, node: TreeNode[Any]
    ) -> None:
        """Register node into visual range selection list when visual selection is active."""
        if not self.visual_select_active or not node:
            return
        if node not in self.visual_selected_nodes:
            self.visual_selected_nodes.append(node)

    def extend_shift_range_selection(
        self: TUIHostProtocol,
        anchor_node: TreeNode[Any] | None,
        target_node: TreeNode[Any] | None,
    ) -> None:
        """Extend or shrink transient edit selection between anchor and ``target_node`` [Shift+Up/Down]."""
        if not hasattr(self, "selected_paths") or self.selected_paths is None:
            self.selected_paths = set()
        query = self._get_current_search_query()
        info_index: dict[int, tuple[str, str]] | None = None

        def _collect_node_file_ids(node: TreeNode[Any] | None) -> set[str]:
            nonlocal info_index
            if node is None:
                return set()
            data = getattr(node, "data", None)
            if not isinstance(data, dict) or data.get("is_empty_state"):
                return set()
            if data.get("is_file"):
                info = data.get("info")
                file_infos = [info] if isinstance(info, dict) else []
            else:
                file_infos = collect_scoped_file_nodes(
                    self,
                    data.get("info", {}),
                    current_folder=str(data.get("folder") or ""),
                    query=query,
                )
            pids: set[str] = set()
            for fi in file_infos:
                file_key = str(fi.get("key") or "")
                if not file_key:
                    if info_index is None:
                        info_index = _build_info_key_index(self.plan)
                    file_key = info_index.get(id(fi), ("", ""))[1]
                pid = resolve_file_selection_id(
                    self,
                    fi,
                    file_key,
                    str(fi.get("folder") or ""),
                )
                if pid:
                    pids.add(pid)
            return pids

        visible_nodes: list[TreeNode[Any]] = []
        try:
            from textual.css.query import NoMatches
            from textual.widgets import Tree

            tree_matches = self.query("#plan-tree")
            if tree_matches:
                tree = tree_matches.first(Tree)

                def _walk_visible(n: TreeNode[Any]) -> None:
                    for ch in n.children:
                        cdata = getattr(ch, "data", None)
                        if isinstance(cdata, dict) and not cdata.get("is_empty_state"):
                            visible_nodes.append(ch)
                        if ch.is_expanded:
                            _walk_visible(ch)

                _walk_visible(tree.root)
        except (NoMatches, AttributeError, RuntimeError):
            visible_nodes = []

        stored_anchor = getattr(self, "_shift_range_anchor_node", None)
        stored_base = getattr(self, "_shift_range_base_selected", None)
        last_target = getattr(self, "_shift_range_last_target_node", None)

        if (
            stored_anchor is None
            or stored_base is None
            or last_target is not anchor_node
            or (visible_nodes and stored_anchor not in visible_nodes)
        ):
            stored_anchor = anchor_node
            stored_base = set(self.selected_paths)
            setattr(self, "_shift_range_anchor_node", stored_anchor)
            setattr(self, "_shift_range_base_selected", stored_base)

        range_nodes: list[TreeNode[Any]] = []
        if (
            visible_nodes
            and stored_anchor in visible_nodes
            and target_node in visible_nodes
        ):
            idx_a = visible_nodes.index(stored_anchor)
            idx_t = visible_nodes.index(target_node)
            lo, hi = (idx_a, idx_t) if idx_a <= idx_t else (idx_t, idx_a)
            range_nodes = visible_nodes[lo : hi + 1]
        else:
            range_nodes = [n for n in (stored_anchor, target_node) if n is not None]

        range_pids: set[str] = set()
        for rn in range_nodes:
            range_pids.update(_collect_node_file_ids(rn))

        prev_selected = set(self.selected_paths)
        new_selected = set(stored_base) | range_pids
        self.selected_paths.clear()
        self.selected_paths.update(new_selected)
        setattr(self, "_shift_range_last_target_node", target_node)

        changed_pids = prev_selected ^ self.selected_paths
        if not changed_pids:
            return

        if isinstance(getattr(self, "plan", None), dict):
            selection_index = _get_valid_selection_index_for_plan(self)
            if selection_index is not None:
                for pid in changed_pids:
                    is_sel = pid in self.selected_paths
                    for file_id in selection_index.pid_to_file_ids.get(pid, ()):
                        fi = selection_index.file_id_to_info.get(file_id)
                        if fi is not None:
                            fi["is_selected"] = is_sel
            else:
                for fi in self._collect_file_nodes_from_dict(self.plan):
                    file_key = str(fi.get("key") or "")
                    if not file_key:
                        if info_index is None:
                            info_index = _build_info_key_index(self.plan)
                        file_key = info_index.get(id(fi), ("", ""))[1]
                    pid = resolve_file_selection_id(
                        self,
                        fi,
                        file_key,
                        str(fi.get("folder") or ""),
                    )
                    fi["is_selected"] = pid in self.selected_paths

        self.refresh_tree_selection_markers()
        verb = (
            "Reduced" if len(self.selected_paths) < len(prev_selected) else "Extended"
        )
        self.announce(f"{verb} selection to {len(self.selected_paths)} file item(s).")

    def action_visual_range_select(self: TUIHostProtocol) -> None:
        """Toggle visual range selection mode [V]."""
        if self._is_text_control_focused():
            return
        SelectionActionsMixin._reset_shift_range_anchor(self)
        self.visual_select_active = not self.visual_select_active
        if self.visual_select_active:
            self.visual_selected_nodes = []
            node = self._get_active_node()
            if node:
                self.visual_selected_nodes.append(node)
            self.refresh_tree_selection_markers()
            self.announce(
                "Visual range selection mode enabled. Move cursor [j/k/Up/Down] to extend range."
            )
        else:
            self.visual_selected_nodes = []
            self.refresh_tree_selection_markers()
            self.announce("Visual range selection mode disabled.")

    def action_toggle_selection(self: TUIHostProtocol) -> None:
        """Toggle transient edit selection ``[●]``/``[ ]`` for active node, folder, or visual range [Space]."""
        if self._is_text_control_focused():
            return
        SelectionActionsMixin._reset_shift_range_anchor(self)
        if not hasattr(self, "selected_paths") or self.selected_paths is None:
            self.selected_paths = set()

        nodes_to_toggle = []
        if self.visual_select_active and self.visual_selected_nodes:
            nodes_to_toggle = list(self.visual_selected_nodes)
            self.visual_select_active = False
            self.visual_selected_nodes = []
        else:
            active_node = self._get_active_node()
            if active_node:
                nodes_to_toggle = [active_node]

        if not nodes_to_toggle:
            self.announce("Select a tree node to toggle edit selection [Space].")
            return

        query = self._get_current_search_query()
        file_infos_to_toggle: list[dict[str, Any]] = []
        seen_ids: set[int] = set()
        for n in nodes_to_toggle:
            data = getattr(n, "data", None)
            if not data or not isinstance(data, dict) or data.get("is_empty_state"):
                continue
            if data.get("is_file"):
                fi = data["info"]
                if isinstance(fi, dict) and id(fi) not in seen_ids:
                    seen_ids.add(id(fi))
                    file_infos_to_toggle.append(fi)
            else:
                info_dict = data.get("info", {})
                for fi in collect_scoped_file_nodes(
                    self,
                    info_dict,
                    current_folder=str(data.get("folder") or ""),
                    query=query,
                ):
                    if id(fi) not in seen_ids:
                        seen_ids.add(id(fi))
                        file_infos_to_toggle.append(fi)

        if not file_infos_to_toggle:
            self.announce("No file nodes found to toggle.")
            return

        toggle_pids: list[tuple[dict[str, Any], str]] = []
        info_index: dict[int, tuple[str, str]] | None = None
        for fi in file_infos_to_toggle:
            file_key = str(fi.get("key") or "")
            if not file_key:
                if info_index is None:
                    info_index = _build_info_key_index(self.plan)
                file_key = info_index.get(id(fi), ("", ""))[1]
            pid = resolve_file_selection_id(
                self,
                fi,
                file_key,
                str(fi.get("folder") or ""),
            )
            toggle_pids.append((fi, pid))

        all_selected = all(pid in self.selected_paths for _, pid in toggle_pids)
        new_selected = not all_selected

        for fi, pid in toggle_pids:
            fi["is_selected"] = new_selected
            if new_selected:
                self.selected_paths.add(pid)
            else:
                self.selected_paths.discard(pid)

        self.refresh_tree_selection_markers()
        status_str = "selected [●]" if new_selected else "unselected [ ]"
        self.announce(
            f"Toggled {len(file_infos_to_toggle)} document item(s) to {status_str}."
        )

    def _commit_visual_range_selection(self: TUIHostProtocol) -> list[dict[str, Any]]:
        """Commit active ``visual_selected_nodes`` into ``selected_paths`` and clear visual mode."""
        if not (self.visual_select_active and self.visual_selected_nodes):
            return []
        if not hasattr(self, "selected_paths") or self.selected_paths is None:
            self.selected_paths = set()
        query = self._get_current_search_query()
        committed: list[dict[str, Any]] = []
        seen_ids: set[int] = set()
        info_index: dict[int, tuple[str, str]] | None = None
        for n in list(self.visual_selected_nodes):
            data = getattr(n, "data", None)
            if not isinstance(data, dict) or data.get("is_empty_state"):
                continue
            if data.get("is_file"):
                fi = data.get("info")
                candidates = [fi] if isinstance(fi, dict) else []
            else:
                candidates = collect_scoped_file_nodes(
                    self,
                    data.get("info", {}),
                    current_folder=str(data.get("folder") or ""),
                    query=query,
                )
            for fi in candidates:
                if id(fi) not in seen_ids:
                    seen_ids.add(id(fi))
                    file_key = str(fi.get("key") or "")
                    if not file_key:
                        if info_index is None:
                            info_index = _build_info_key_index(self.plan)
                        file_key = info_index.get(id(fi), ("", ""))[1]
                    pid = resolve_file_selection_id(
                        self,
                        fi,
                        file_key,
                        str(fi.get("folder") or ""),
                    )
                    if pid:
                        self.selected_paths.add(pid)
                    fi["is_selected"] = True
                    committed.append(fi)
        self.visual_select_active = False
        self.visual_selected_nodes = []
        return committed

    def _resolve_target_file_infos(
        self: TUIHostProtocol, *, include_excluded_on_root: bool = False
    ) -> list[dict[str, Any]]:
        """Resolve edit targets from ``selected_paths``/visual range, else focused file/folder subtree."""
        if not hasattr(self, "selected_paths") or self.selected_paths is None:
            self.selected_paths = set()
        committed_visual = SelectionActionsMixin._commit_visual_range_selection(self)
        query = self._get_current_search_query()
        visible_files = collect_scoped_file_nodes(self, self.plan, query=query)

        if self.selected_paths:
            selected_visible: list[dict[str, Any]] = []
            info_index: dict[int, tuple[str, str]] | None = None
            for f in visible_files:
                file_key = str(f.get("key") or "")
                if not file_key:
                    if info_index is None:
                        info_index = _build_info_key_index(self.plan)
                    file_key = info_index.get(id(f), ("", ""))[1]
                pid = resolve_file_selection_id(
                    self,
                    f,
                    file_key,
                    str(f.get("folder") or ""),
                )
                if pid in self.selected_paths or bool(f.get("is_selected")):
                    selected_visible.append(f)
            if selected_visible:
                return selected_visible
            if committed_visual:
                return committed_visual
            if not query:
                all_plan_files = self._collect_file_nodes_from_dict(self.plan)
                selected_all = [
                    f
                    for f in all_plan_files
                    if resolve_file_selection_id(
                        self,
                        f,
                        str(f.get("key") or ""),
                        str(f.get("folder") or ""),
                    )
                    in self.selected_paths
                ]
                if selected_all:
                    return selected_all

        active_node = self._get_active_node()
        if active_node is not None:
            data = getattr(active_node, "data", None)
            if isinstance(data, dict) and not data.get("is_empty_state"):
                if data.get("is_file"):
                    info = data["info"]
                    if (
                        query
                        and visible_files
                        and all(info is not f for f in visible_files)
                    ):
                        return []
                    return [info]
                folder_files = collect_scoped_file_nodes(
                    self,
                    data.get("info", {}),
                    current_folder=str(data.get("folder") or ""),
                    query=query,
                )
                return folder_files

        if include_excluded_on_root:
            return visible_files
        included_visible = [
            f
            for f in visible_files
            if f.get("is_checked", True) and not f.get("is_excluded", False)
        ]
        return included_visible if included_visible else visible_files

    def _get_target_file_infos(self: TUIHostProtocol) -> list[dict[str, Any]]:
        """Return selected file info dicts, or focused file/folder subtree when none selected."""
        return SelectionActionsMixin._resolve_target_file_infos(self)

    def action_exclude_selected(self: TUIHostProtocol) -> None:
        """Exclude selected items or focused file/folder from sorting plan [X]."""
        if self._is_text_control_focused():
            return
        if not hasattr(self, "excluded_paths") or self.excluded_paths is None:
            self.excluded_paths = set()

        target_files = self._get_target_file_infos()
        if not target_files:
            self.announce("No file items available to exclude.")
            return

        from app.ui.staging_history import capture_staging_snapshot

        before_snap = capture_staging_snapshot(self)
        info_index = _build_info_key_index(self.plan)
        for fi in target_files:
            fi["is_checked"] = False
            fi["is_excluded"] = True
            _, found_k = info_index.get(id(fi), ("", ""))
            pid = resolve_file_selection_id(
                self,
                fi,
                str(fi.get("key") or found_k or ""),
                str(fi.get("folder") or ""),
            )
            if pid:
                self.excluded_paths.add(pid)
            db_b, doc_rel, abs_fp = _resolve_source_identity(
                self, file_key=found_k, filepath=fi.get("filepath"), info=fi
            )
            _record_manual_edit(
                self,
                db_b,
                doc_rel,
                abs_fp,
                is_checked=False,
                is_excluded=True,
            )

        SelectionActionsMixin._clear_transient_selection(self)
        _commit_staging_edit(
            self, "exclude", f"exclude {len(target_files)} file(s)", before_snap
        )
        self.rebuild_tree()
        self.announce(f"Excluded {len(target_files)} file(s) from sorting plan.")

    def action_include_selected(self: TUIHostProtocol) -> None:
        """Include selected items or focused file/folder in sorting plan [I]."""
        if self._is_text_control_focused():
            return
        if not hasattr(self, "excluded_paths") or self.excluded_paths is None:
            self.excluded_paths = set()

        target_files = SelectionActionsMixin._resolve_target_file_infos(
            self, include_excluded_on_root=True
        )
        if not target_files:
            self.announce("No file items available to include.")
            return

        from app.ui.staging_history import capture_staging_snapshot

        before_snap = capture_staging_snapshot(self)
        info_index = _build_info_key_index(self.plan)
        for fi in target_files:
            fi["is_checked"] = True
            fi["is_excluded"] = False
            _, found_k = info_index.get(id(fi), ("", ""))
            pid = resolve_file_selection_id(
                self,
                fi,
                str(fi.get("key") or found_k or ""),
                str(fi.get("folder") or ""),
            )
            if pid:
                self.excluded_paths.discard(pid)
            db_b, doc_rel, abs_fp = _resolve_source_identity(
                self, file_key=found_k, filepath=fi.get("filepath"), info=fi
            )
            _record_manual_edit(
                self,
                db_b,
                doc_rel,
                abs_fp,
                is_checked=True,
                is_excluded=False,
            )

        SelectionActionsMixin._clear_transient_selection(self)
        _commit_staging_edit(
            self, "include", f"include {len(target_files)} file(s)", before_snap
        )
        self.rebuild_tree()
        self.announce(f"Included {len(target_files)} file(s) in sorting plan.")

    def action_reassign_selected(self: TUIHostProtocol) -> None:
        """Bulk reassign checked file items or active node to target category [R]."""
        if self._is_text_control_focused():
            return

        target_files = self._get_target_file_infos()
        if not target_files:
            self.announce("No file items available to reassign.")
            return

        from app.core.scanner import discover_existing_folders

        plan_folders = _collect_plan_folders(self.plan)
        disk_folders = discover_existing_folders(
            getattr(self, "base_dir", None),
            settings=getattr(self, "settings", None),
        )
        existing_folders: list[str] = []
        seen_folders: set[str] = set()
        for folder in plan_folders + disk_folders:
            if folder and folder.lower() not in seen_folders:
                seen_folders.add(folder.lower())
                existing_folders.append(folder)

        def on_reassigned(raw_target_folder: str | None) -> None:
            if not raw_target_folder:
                return

            from app.core.metadata import derive_learned_pattern_for_files
            from app.core.path_utils import (
                _disambiguate_key,
                prune_empty_plan_ancestors,
            )

            has_explicit_rule_choice = hasattr(raw_target_folder, "learn_rule")
            explicit_learn_rule = bool(getattr(raw_target_folder, "learn_rule", False))
            explicit_learned_pattern = str(
                getattr(raw_target_folder, "learned_pattern", "") or ""
            ).strip()
            target_folder = str(raw_target_folder)

            from app.ui.modals.edit import resolve_workspace_subfolder

            host: Any = self
            can_learn_rule = False
            resolved_tf, tf_err = resolve_workspace_subfolder(
                target_folder, getattr(host, "base_dir", None)
            )
            if tf_err or not resolved_tf:
                host.announce(
                    f"Invalid destination folder: {tf_err or 'Empty destination folder'}",
                    priority="assertive",
                )
                return
            try:
                target_folder = _normalize_validated_folder(resolved_tf)
                can_learn_rule = True
            except ValueError as err:
                host.announce(
                    f"Invalid destination folder: {err}", priority="assertive"
                )
                return

            from app.ui.staging_history import capture_staging_snapshot

            before_snap = capture_staging_snapshot(host)
            pending_q = _get_pending_persistence(host)
            settings_obj = getattr(host, "settings", None)
            scoped_learned_updates: dict[str, dict[str, str]] = {}
            rule_file_keys: dict[tuple[str, str], set[str]] = {}
            manual_folders = getattr(host, "_manual_empty_folders", set())

            fallback_shared_pattern = ""
            if not has_explicit_rule_choice and can_learn_rule:
                cand_names = [
                    str(
                        fi.get("source_path")
                        or fi.get("source")
                        or fi.get("filepath")
                        or fi.get("target_filename")
                        or fi.get("key")
                        or ""
                    )
                    for fi in target_files
                    if isinstance(fi, dict)
                ]
                fallback_shared_pattern, _stops, is_gen_only = (
                    derive_learned_pattern_for_files(cand_names)
                )
                if is_gen_only:
                    fallback_shared_pattern = ""

            reassigned_count = 0
            for fi in target_files:
                found_folder, old_container, _ = _find_file_in_plan(
                    host.plan,
                    str(fi.get("target_filename") or fi.get("key") or ""),
                    target_info=fi,
                )
                file_key = None
                if old_container is not None:
                    for k, v in list(old_container.items()):
                        if v is fi:
                            file_key = k
                            break
                if not file_key:
                    file_key = fi.get("target_filename") or fi.get("key")
                old_folder = found_folder or fi.get("folder", "")
                if old_container is None and old_folder:
                    old_container = _resolve_plan_folder_dict(host.plan, old_folder)

                if file_key and old_container is not None:
                    db_base, doc_relpath, abs_fp = _resolve_source_identity(
                        host,
                        file_key=str(file_key),
                        filepath=fi.get("filepath"),
                        info=fi,
                    )
                    if doc_relpath and not fi.get("source_path"):
                        fi["source_path"] = doc_relpath
                    if abs_fp and not fi.get("filepath"):
                        fi["filepath"] = abs_fp

                    old_container.pop(file_key, None)
                    if old_folder and old_folder != target_folder:
                        prune_empty_plan_ancestors(
                            host.plan, old_folder, preserve_folders=manual_folders
                        )
                    target_container = _resolve_plan_folder_dict(
                        host.plan, target_folder, create=True
                    )
                    if target_container is None:
                        host.plan[target_folder] = {}
                        target_container = host.plan[target_folder]

                    # Non-clobbering mutation with automatic numeric disambiguation
                    if (
                        file_key in target_container
                        and target_container[file_key] is not fi
                    ):
                        dest_key = _disambiguate_key(
                            target_container, file_key, is_file=True
                        )
                        fi["target_filename"] = dest_key
                        fi["confirmed"] = True
                    else:
                        dest_key = file_key

                    target_container[dest_key] = fi
                    fi["folder"] = target_folder
                    fi["is_locked"] = True
                    _update_node_relative_source(fi, db_base, abs_fp, target_folder)
                    host.locked_files[dest_key] = target_folder

                    if doc_relpath:
                        host.locked_files[doc_relpath] = target_folder
                        persisted_tf = (
                            str(fi["target_filename"])
                            if fi.get("target_filename")
                            else None
                        )
                        scoped_key = _make_manual_edit_key(db_base, doc_relpath)
                        pending_q.queue_verified_target_path(
                            scoped_key,
                            db_base,
                            doc_relpath,
                            target_folder,
                            target_name=persisted_tf,
                            abs_filepath=abs_fp,
                        )
                        edit_kwargs: dict[str, Any] = {
                            "folder": target_folder,
                            "is_locked": True,
                        }
                        if fi.get("target_filename"):
                            edit_kwargs["target_filename"] = fi["target_filename"]
                            edit_kwargs["confirmed"] = True
                        _record_manual_edit(
                            host, db_base, doc_relpath, abs_fp, **edit_kwargs
                        )

                    if can_learn_rule and settings_obj is not None:
                        pattern_to_save = ""
                        if has_explicit_rule_choice:
                            if explicit_learn_rule and explicit_learned_pattern:
                                pattern_to_save = explicit_learned_pattern.lower()
                        else:
                            pattern_to_save = fallback_shared_pattern
                        if pattern_to_save:
                            scope_dir = str(
                                db_base or getattr(host, "base_dir", "") or ""
                            )
                            scoped_learned_updates.setdefault(scope_dir, {})[
                                pattern_to_save
                            ] = target_folder
                            if doc_relpath:
                                rule_file_keys.setdefault(
                                    (scope_dir, pattern_to_save), set()
                                ).add(_make_manual_edit_key(db_base, doc_relpath))

                    reassigned_count += 1

            saved_rule_patterns: list[str] = []
            if scoped_learned_updates and settings_obj is not None:
                for scope_dir, updates in scoped_learned_updates.items():
                    for pat, dest in updates.items():
                        pending_q.queue_learned_rule_upsert(
                            scope_dir,
                            pat,
                            dest,
                            rule_file_keys.get((scope_dir, pat), set()),
                        )
                        if pat not in saved_rule_patterns:
                            saved_rule_patterns.append(pat)

            SelectionActionsMixin._clear_transient_selection(host)
            if reassigned_count > 0:
                _commit_staging_edit(
                    host,
                    "reassign",
                    f"reassign {reassigned_count} file(s) to '{target_folder}'",
                    before_snap,
                )
            host.rebuild_tree()
            if saved_rule_patterns:
                host.announce(
                    f"Reassigned {reassigned_count} file(s) to folder '{target_folder}' "
                    f"and queued filename rule '{saved_rule_patterns[0]}' (priority 90, applies on execute)."
                )
            else:
                host.announce(
                    f"Reassigned {reassigned_count} file(s) to folder '{target_folder}'."
                )

        from app.ui.modals.edit import ReassignModal

        self.push_screen(
            ReassignModal(
                existing_folders,
                count=len(target_files),
                plan=self.plan,
                base_dir=self.base_dir,
                target_files=target_files,
                settings=getattr(self, "settings", None),
            ),
            on_reassigned,
        )

    def action_toggle_select_all(self: TUIHostProtocol) -> None:
        """Toggle Select All / Deselect All transient edit selection in plan [A]."""
        if self._is_text_control_focused():
            return
        SelectionActionsMixin._reset_shift_range_anchor(self)
        if not hasattr(self, "selected_paths") or self.selected_paths is None:
            self.selected_paths = set()

        all_files = self._collect_file_nodes_from_dict(self.plan)
        if not all_files:
            self.announce("No file items available to select/deselect.")
            return

        query = self._get_current_search_query()
        if query:
            target_files = self._collect_visible_file_nodes_from_dict(
                self.plan, query=query
            )
        else:
            target_files = all_files

        if not target_files:
            self.announce(
                f"No visible file items matching '{query}' to select/deselect."
            )
            return

        target_pids: list[tuple[dict[str, Any], str]] = []
        info_index: dict[int, tuple[str, str]] | None = None
        for f in target_files:
            file_key = str(f.get("key") or "")
            if not file_key:
                if info_index is None:
                    info_index = _build_info_key_index(self.plan)
                file_key = info_index.get(id(f), ("", ""))[1]
            pid = resolve_file_selection_id(
                self,
                f,
                file_key,
                str(f.get("folder") or ""),
            )
            target_pids.append((f, pid))

        all_selected = all(pid in self.selected_paths for _, pid in target_pids)
        new_state = not all_selected

        for f, pid in target_pids:
            f["is_selected"] = new_state
            if new_state:
                self.selected_paths.add(pid)
            else:
                self.selected_paths.discard(pid)

        self.refresh_tree_selection_markers()

        if query:
            hidden_count = len(all_files) - len(target_files)
            status_str = "Selected" if new_state else "Deselected"
            if hidden_count > 0:
                self.announce(
                    f"{status_str} {len(target_files)} visible file item(s) ({hidden_count} hidden files unchanged)."
                )
            else:
                self.announce(f"{status_str} {len(target_files)} visible file item(s).")
        else:
            status_str = "Selected all" if new_state else "Deselected all"
            self.announce(f"{status_str} {len(all_files)} file item(s).")

    def action_invert_selection(self: TUIHostProtocol) -> None:
        """Invert transient edit selection across visible file items in ``#plan-tree``."""
        SelectionActionsMixin._reset_shift_range_anchor(self)
        if not hasattr(self, "selected_paths") or self.selected_paths is None:
            self.selected_paths = set()

        all_files = self._collect_file_nodes_from_dict(self.plan)
        if not all_files:
            self.announce("No file items available to invert selection.")
            return

        query = self._get_current_search_query()
        target_files = (
            self._collect_visible_file_nodes_from_dict(self.plan, query=query)
            if query
            else all_files
        )
        if not target_files:
            self.announce(
                f"No visible file items matching '{query}' to invert selection."
            )
            return

        now_selected = 0
        info_index: dict[int, tuple[str, str]] | None = None
        for f in target_files:
            file_key = str(f.get("key") or "")
            if not file_key:
                if info_index is None:
                    info_index = _build_info_key_index(self.plan)
                file_key = info_index.get(id(f), ("", ""))[1]
            pid = resolve_file_selection_id(
                self,
                f,
                file_key,
                str(f.get("folder") or ""),
            )
            if pid in self.selected_paths:
                self.selected_paths.discard(pid)
                f["is_selected"] = False
            else:
                self.selected_paths.add(pid)
                f["is_selected"] = True
                now_selected += 1

        self.refresh_tree_selection_markers()
        self.announce(
            f"Inverted selection: {now_selected} of {len(target_files)} visible file item(s) selected."
        )

    def _get_executable_plan(
        self: TUIHostProtocol,
        plan_dict: dict[str, Any] | None = None,
        _prefix: str = "",
        *,
        visible_only: bool = False,
        _visible_ids: set[int] | None = None,
    ) -> dict[str, Any]:
        """Return filtered plan dictionary containing included files and manual empty folders."""
        root_call = plan_dict is None
        if plan_dict is None:
            plan_dict = self.plan

        query = self._get_current_search_query() if visible_only else ""
        if visible_only and query and root_call and _visible_ids is None:
            _visible_ids = {
                id(f)
                for f in self._collect_visible_file_nodes_from_dict(
                    plan_dict, query=query
                )
            }

        manual_folders: set[str] = set(
            getattr(self, "_manual_empty_folders", None) or set()
        )
        result: dict[str, Any] = {}
        for k, v in plan_dict.items():
            if isinstance(v, dict) and v.get("__type__") == "file":
                if _visible_ids is not None and id(v) not in _visible_ids:
                    continue
                is_checked = v.get("is_checked", True)
                is_excluded = v.get("is_excluded", False)
                is_neg_rated = str(v.get("rating") or "").lower() == "negative"
                if is_checked and not is_excluded and not is_neg_rated:
                    result[k] = v
            elif isinstance(v, dict):
                sub_path = f"{_prefix}/{k}" if _prefix else k
                sub = SelectionActionsMixin._get_executable_plan(
                    self,
                    v,
                    _prefix=sub_path,
                    visible_only=visible_only,
                    _visible_ids=_visible_ids,
                )
                manual_match = sub_path in manual_folders and (
                    not query
                    or (
                        not _is_structured_tree_query(query)
                        and query in sub_path.lower()
                    )
                )
                if sub or manual_match:
                    result[k] = sub
            else:
                result[k] = v
        return result

    def action_toggle_lock(self: TUIHostProtocol) -> None:
        """Toggle node lock state for selected files or focused file/folder [Ctrl+L]."""
        if self._is_text_control_focused(allow_tree_search=True):
            return

        SelectionActionsMixin._commit_visual_range_selection(self)
        node = self._get_active_node()
        has_selection = bool(getattr(self, "selected_paths", None))

        target_files: list[dict[str, Any]] = []
        if has_selection:
            target_files = self._get_target_file_infos()
        elif (
            node and isinstance(node.data, dict) and not node.data.get("is_empty_state")
        ):
            if node.data.get("is_file"):
                info_obj = node.data.get("info")
                if isinstance(info_obj, dict):
                    target_files = [info_obj]
            else:
                query = self._get_current_search_query()
                target_files = collect_scoped_file_nodes(
                    self,
                    node.data.get("info", {}),
                    current_folder=str(node.data.get("folder") or ""),
                    query=query,
                )

        if not target_files:
            self.announce("Select a file or folder node to toggle lock [Ctrl+L].")
            return

        info_index = _build_info_key_index(self.plan)

        def _is_info_locked(fi: dict[str, Any]) -> bool:
            _, found_k = info_index.get(id(fi), ("", ""))
            fkey = str(fi.get("key") or found_k or "")
            fp = str(fi.get("filepath") or "")
            _, d_rel, _ = _resolve_source_identity(
                self, file_key=fkey, filepath=fp or None, info=fi
            )
            return (
                bool(fi.get("is_locked"))
                or (bool(fkey) and fkey in self.locked_files)
                or (bool(fp) and fp in self.locked_files)
                or (bool(d_rel) and d_rel in self.locked_files)
                or (
                    not has_selection
                    and len(target_files) == 1
                    and node is not None
                    and isinstance(node.data, dict)
                    and node.data.get("is_file")
                    and bool(node.data.get("is_locked"))
                )
            )

        from app.ui.staging_history import capture_staging_snapshot

        before_snap = capture_staging_snapshot(self)
        pending_q = _get_pending_persistence(self)
        all_locked = all(_is_info_locked(fi) for fi in target_files)
        should_lock = not all_locked

        last_key = ""
        last_folder = ""
        for fi in target_files:
            found_folder, found_k = info_index.get(id(fi), ("", ""))
            file_key = str(
                found_k
                or fi.get("key")
                or (
                    node.data.get("key")
                    if (
                        not has_selection
                        and len(target_files) == 1
                        and node
                        and isinstance(node.data, dict)
                    )
                    else ""
                )
                or ""
            )
            folder = str(
                found_folder
                or fi.get("folder")
                or (
                    node.data.get("folder")
                    if (
                        not has_selection
                        and len(target_files) == 1
                        and node
                        and isinstance(node.data, dict)
                    )
                    else ""
                )
                or ""
            )
            filepath = str(
                fi.get("filepath")
                or (
                    node.data.get("filepath")
                    if (
                        not has_selection
                        and len(target_files) == 1
                        and node
                        and isinstance(node.data, dict)
                    )
                    else ""
                )
                or ""
            )
            last_key = file_key
            last_folder = folder
            db_base, doc_relpath, abs_fp = _resolve_source_identity(
                self, file_key=file_key, filepath=filepath or None, info=fi
            )
            if not should_lock:
                self.locked_files.pop(file_key, None)
                if filepath:
                    self.locked_files.pop(filepath, None)
                if doc_relpath:
                    self.locked_files.pop(doc_relpath, None)
                fi["is_locked"] = False
                if doc_relpath:
                    pending_q.queue_verified_target_path(
                        _make_manual_edit_key(db_base, doc_relpath),
                        db_base,
                        doc_relpath,
                        None,
                        abs_filepath=abs_fp,
                    )
                _record_manual_edit(
                    self,
                    db_base,
                    doc_relpath,
                    abs_fp,
                    folder=None,
                    target_filename=None,
                    is_locked=False,
                )
            else:
                if file_key:
                    self.locked_files[file_key] = folder
                if doc_relpath:
                    self.locked_files[doc_relpath] = folder
                fi["is_locked"] = True
                locked_tf = (
                    str(fi["target_filename"]) if fi.get("target_filename") else None
                )
                if doc_relpath:
                    pending_q.queue_verified_target_path(
                        _make_manual_edit_key(db_base, doc_relpath),
                        db_base,
                        doc_relpath,
                        folder,
                        target_name=locked_tf,
                        abs_filepath=abs_fp,
                    )
                edit_kwargs: dict[str, Any] = {"folder": folder, "is_locked": True}
                if locked_tf:
                    edit_kwargs["target_filename"] = locked_tf
                    edit_kwargs["confirmed"] = True
                _record_manual_edit(self, db_base, doc_relpath, abs_fp, **edit_kwargs)

        if (
            node is not None
            and isinstance(node.data, dict)
            and node.data.get("is_file")
            and node.data.get("info") in target_files
        ):
            node.data["is_locked"] = should_lock

        if len(target_files) == 1:
            msg = (
                f"Locked file '{last_key}' to folder '{last_folder}'"
                if should_lock
                else f"Unlocked file '{last_key}'"
            )
        else:
            action_word = "Locked" if should_lock else "Unlocked"
            msg = f"{action_word} {len(target_files)} file(s) in sorting plan."

        SelectionActionsMixin._clear_transient_selection(self)
        _commit_staging_edit(
            self,
            "lock",
            f"{'lock' if should_lock else 'unlock'} {len(target_files)} file(s)",
            before_snap,
        )
        self.announce(msg)
        self.rebuild_tree()

    def _get_checked_file_keys(self: TUIHostProtocol) -> list[str]:
        """Collect keys of checked, non-excluded file nodes."""
        entries = self._get_checked_file_entries()
        return [e["key"] for e in entries if e.get("key")]

    def _get_checked_file_entries(self: TUIHostProtocol) -> list[dict[str, Any]]:
        """Collect full metadata entries for checked, non-excluded file nodes."""
        entries: list[dict[str, Any]] = []

        # 1. First attempt to gather from tree widget to preserve visual display order
        try:
            from textual.widgets import Tree

            from app.core.pattern_formatter import resolve_disk_file_date

            tree = self.query_one("#plan-tree", Tree)
            seen_ids = set()

            def _resolve_fp_and_date(
                key_val: str,
                folder_val: str,
                info_dict: dict[str, Any],
                explicit_fp: str | None = None,
            ) -> tuple[str | None, str]:
                fp = _resolve_source_disk_path(
                    getattr(self, "base_dir", None),
                    key_val,
                    folder_val,
                    info_dict,
                    explicit_fp=explicit_fp,
                )
                f_date = str(
                    info_dict.get("date")
                    or info_dict.get("file_date")
                    or resolve_disk_file_date(
                        fp, base_dir=getattr(self, "base_dir", None)
                    )
                    or ""
                )
                return fp, f_date

            def _walk(node: TreeNode) -> None:
                data = getattr(node, "data", None)
                if data and isinstance(data, dict) and data.get("is_file"):
                    info = data.get("info", {})
                    if not isinstance(info, dict):
                        info = {}
                    is_checked = data.get("is_checked", True)
                    is_excluded = data.get("is_excluded", False)
                    if is_checked and not is_excluded:
                        info_id = id(info) if info else id(data)
                        if info_id not in seen_ids:
                            seen_ids.add(info_id)
                            entry_key = (
                                data.get("key") or info.get("target_filename") or ""
                            )
                            entry_folder = str(
                                data.get("folder") or info.get("folder", "")
                            )
                            resolved_fp, resolved_date = _resolve_fp_and_date(
                                str(entry_key),
                                entry_folder,
                                info,
                                data.get("filepath"),
                            )
                            _, doc_rel, _ = _resolve_source_identity(
                                self,
                                file_key=str(entry_key),
                                filepath=resolved_fp,
                                info=info,
                            )
                            entries.append(
                                {
                                    "key": entry_key,
                                    "folder": data.get("folder")
                                    or info.get("folder", ""),
                                    "info": info,
                                    "filepath": resolved_fp,
                                    "source_path": info.get("source_path") or doc_rel,
                                    "date": resolved_date,
                                    "file_date": resolved_date,
                                    "category": data.get("folder")
                                    or info.get("folder", ""),
                                }
                            )
                for child in node.children:
                    _walk(child)

            _walk(tree.root)
            if entries:
                return entries
        except (
            QueryError,
            AppError,
            ScreenError,
            LookupError,
            RuntimeError,
            AttributeError,
            TypeError,
            OSError,
        ) as err:
            logger.debug(
                "Plan tree traversal failed (%s); falling back to plan dict",
                type(err).__name__,
            )

        # 2. Fall back to traversing self.plan dictionary
        if not hasattr(self, "plan") or not isinstance(self.plan, dict):
            return entries

        from app.core.pattern_formatter import resolve_disk_file_date

        seen_plan_ids = set()

        def _walk_plan(d: dict[str, Any], current_folder: str = "") -> None:
            for k, v in d.items():
                if isinstance(v, dict):
                    if v.get("__type__") == "file":
                        is_checked = v.get("is_checked", True)
                        is_excluded = v.get("is_excluded", False)
                        if is_checked and not is_excluded:
                            v_id = id(v)
                            if v_id not in seen_plan_ids:
                                seen_plan_ids.add(v_id)
                                fp = _resolve_source_disk_path(
                                    getattr(self, "base_dir", None),
                                    k,
                                    str(v.get("folder") or current_folder),
                                    v,
                                    explicit_fp=v.get("filepath"),
                                )
                                resolved_date = str(
                                    v.get("date")
                                    or v.get("file_date")
                                    or resolve_disk_file_date(
                                        fp, base_dir=getattr(self, "base_dir", None)
                                    )
                                    or ""
                                )
                                _, doc_rel_p, _ = _resolve_source_identity(
                                    self,
                                    file_key=k,
                                    filepath=fp,
                                    info=v,
                                )
                                entries.append(
                                    {
                                        "key": k,
                                        "folder": v.get("folder") or current_folder,
                                        "info": v,
                                        "filepath": fp,
                                        "source_path": v.get("source_path")
                                        or doc_rel_p,
                                        "date": resolved_date,
                                        "file_date": resolved_date,
                                        "category": v.get("folder") or current_folder,
                                    }
                                )
                    else:
                        sub = f"{current_folder}/{k}" if current_folder else k
                        _walk_plan(v, sub)

        _walk_plan(self.plan)
        return entries

    def _get_selected_file_entries(self: TUIHostProtocol) -> list[dict[str, Any]]:
        """Collect metadata entries for files in ``selected_paths`` (scoped to active filter)."""
        selected_set: set[str] = set(getattr(self, "selected_paths", None) or set())
        if not selected_set:
            return []

        from textual.widgets import Tree

        from app.core.pattern_formatter import resolve_disk_file_date

        entries: list[dict[str, Any]] = []
        query = self._get_current_search_query()
        visible_id_set: set[int] | None = None
        if query and isinstance(self.plan, dict):
            visible_id_set = {
                id(f)
                for f in self._collect_visible_file_nodes_from_dict(
                    self.plan, query=query
                )
            }

        tree_matches = self.query("#plan-tree")
        if tree_matches:
            tree = tree_matches.first(Tree)
            seen_ids: set[int] = set()

            def _walk_sel(node: TreeNode[Any]) -> None:
                data = getattr(node, "data", None)
                if isinstance(data, dict) and data.get("is_file"):
                    info = data.get("info")
                    info_dict = info if isinstance(info, dict) else {}
                    if (
                        visible_id_set is not None
                        and id(info_dict) not in visible_id_set
                    ):
                        return
                    entry_key = str(
                        data.get("key") or info_dict.get("target_filename") or ""
                    )
                    entry_folder = str(
                        data.get("folder") or info_dict.get("folder", "")
                    )
                    pid = resolve_file_selection_id(
                        self, info_dict, entry_key, entry_folder
                    )
                    if pid in selected_set or bool(info_dict.get("is_selected")):
                        info_id = id(info_dict) if info_dict else id(data)
                        if info_id not in seen_ids:
                            seen_ids.add(info_id)
                            resolved_fp = _resolve_source_disk_path(
                                getattr(self, "base_dir", None),
                                entry_key,
                                entry_folder,
                                info_dict,
                                explicit_fp=data.get("filepath"),
                            )
                            resolved_date = str(
                                info_dict.get("date")
                                or info_dict.get("file_date")
                                or resolve_disk_file_date(
                                    resolved_fp,
                                    base_dir=getattr(self, "base_dir", None),
                                )
                                or ""
                            )
                            db_b_sel, doc_rel, _ = _resolve_source_identity(
                                self,
                                file_key=entry_key,
                                filepath=resolved_fp,
                                info=info_dict,
                            )
                            resolved_kw = _resolve_item_keywords(
                                self, info_dict, db_b_sel, doc_rel
                            )
                            entries.append(
                                {
                                    "key": entry_key,
                                    "folder": entry_folder,
                                    "info": info_dict,
                                    "filepath": resolved_fp,
                                    "source_path": info_dict.get("source_path")
                                    or doc_rel,
                                    "date": resolved_date,
                                    "file_date": resolved_date,
                                    "category": entry_folder,
                                    "keywords": resolved_kw,
                                    "node_data": data,
                                }
                            )
                for child in node.children:
                    _walk_sel(child)

            _walk_sel(tree.root)
            if entries:
                return entries

        if not isinstance(self.plan, dict):
            return entries

        seen_plan_ids: set[int] = set()

        def _walk_plan_sel(d: dict[str, Any], current_folder: str = "") -> None:
            for k, v in d.items():
                if isinstance(v, dict):
                    if v.get("__type__") == "file":
                        if visible_id_set is not None and id(v) not in visible_id_set:
                            continue
                        pid = resolve_file_selection_id(
                            self, v, k, str(v.get("folder") or current_folder)
                        )
                        if pid in selected_set or bool(v.get("is_selected")):
                            vid = id(v)
                            if vid not in seen_plan_ids:
                                seen_plan_ids.add(vid)
                                fp = _resolve_source_disk_path(
                                    getattr(self, "base_dir", None),
                                    k,
                                    str(v.get("folder") or current_folder),
                                    v,
                                    explicit_fp=v.get("filepath"),
                                )
                                resolved_date = str(
                                    v.get("date")
                                    or v.get("file_date")
                                    or resolve_disk_file_date(
                                        fp,
                                        base_dir=getattr(self, "base_dir", None),
                                    )
                                    or ""
                                )
                                db_b_plan, doc_rel_p, _ = _resolve_source_identity(
                                    self, file_key=k, filepath=fp, info=v
                                )
                                resolved_kw = _resolve_item_keywords(
                                    self, v, db_b_plan, doc_rel_p
                                )
                                fld = str(v.get("folder") or current_folder)
                                entries.append(
                                    {
                                        "key": k,
                                        "folder": fld,
                                        "info": v,
                                        "filepath": fp,
                                        "source_path": v.get("source_path")
                                        or doc_rel_p,
                                        "date": resolved_date,
                                        "file_date": resolved_date,
                                        "category": fld,
                                        "keywords": resolved_kw,
                                    }
                                )
                    else:
                        sub = f"{current_folder}/{k}" if current_folder else k
                        _walk_plan_sel(v, sub)

        _walk_plan_sel(self.plan)
        return entries

    def action_rename_node(self: TUIHostProtocol) -> None:
        """Rename selected file(s) or focused file/folder category node [F2]."""
        if self._is_text_control_focused(allow_tree_search=True):
            return

        SelectionActionsMixin._commit_visual_range_selection(self)
        selected_entries = SelectionActionsMixin._get_selected_file_entries(self)
        selected_keys = [e["key"] for e in selected_entries if e.get("key")]
        node = self._get_active_node()

        is_focused_folder = (
            node is not None
            and isinstance(node.data, dict)
            and not node.data.get("is_file")
            and not node.data.get("is_empty_state")
        )
        folder_has_selected_child = False
        if is_focused_folder and selected_keys and node is not None:
            selected_set = set(getattr(self, "selected_paths", None) or set())
            folder_info = node.data.get("info", {})
            folder_path = str(node.data.get("folder") or "")
            if isinstance(folder_info, dict):
                folder_children = self._collect_file_nodes_from_dict(folder_info)
                info_index: dict[int, tuple[str, str]] | None = None
                for cf in folder_children:
                    file_key = str(cf.get("key") or "")
                    if not file_key:
                        if info_index is None:
                            info_index = _build_info_key_index(self.plan)
                        file_key = info_index.get(id(cf), ("", ""))[1]
                    pid = resolve_file_selection_id(
                        self,
                        cf,
                        file_key,
                        str(cf.get("folder") or folder_path),
                    )
                    if pid in selected_set or bool(cf.get("is_selected")):
                        folder_has_selected_child = True
                        break

        # Rename focused folder when no child in that folder belongs to selected_paths
        if is_focused_folder and (not selected_keys or not folder_has_selected_child):
            from app.ui.modals.edit import RenameModal, resolve_workspace_subfolder

            data = node.data
            old_name = str(data.get("key") or "")
            old_folder_path = str(data.get("folder") or old_name)
            modal = RenameModal(
                title=f"Rename Folder: {old_folder_path}",
                current_name=old_name,
                category=old_folder_path,
                is_folder=True,
                plan=self.plan,
                base_dir=self.base_dir,
            )

            def on_folder_renamed(new_name: str | Any | None) -> None:
                if not new_name:
                    return

                from app.core.path_utils import (
                    _is_absolute_path,
                    _merge_plan_dicts,
                    prune_empty_plan_ancestors,
                )

                dest_override = getattr(new_name, "destination_override", None)
                if isinstance(new_name, tuple):
                    new_name_str = str(new_name[0])
                else:
                    new_name_str = str(new_name)
                raw_target = str(dest_override if dest_override else new_name_str)
                if not raw_target:
                    return

                resolved_raw, raw_err = resolve_workspace_subfolder(
                    raw_target, getattr(self, "base_dir", None)
                )
                if raw_err or not resolved_raw:
                    self.announce(
                        f"Invalid folder path: {raw_err or 'Empty folder path'}",
                        priority="assertive",
                    )
                    return
                raw_target = resolved_raw

                if dest_override or "/" in raw_target or "\\" in raw_target:
                    eff_folder_path = raw_target.replace("\\", "/").strip("/")
                elif (
                    "/" in old_folder_path
                    and not _is_absolute_path(old_folder_path)
                    and old_folder_path not in self.plan
                ):
                    parent_prefix = old_folder_path.rsplit("/", 1)[0]
                    eff_folder_path = f"{parent_prefix}/{raw_target}"
                else:
                    eff_folder_path = raw_target

                try:
                    eff_folder_path = _normalize_validated_folder(eff_folder_path)
                except ValueError as err:
                    self.announce(f"Invalid folder path: {err}", priority="assertive")
                    return

                if not eff_folder_path or eff_folder_path == old_folder_path:
                    return

                from app.ui.staging_history import capture_staging_snapshot

                before_snap = capture_staging_snapshot(self)
                pending_q = _get_pending_persistence(self)
                manual_folders = getattr(self, "_manual_empty_folders", set())
                old_content: dict[str, Any] | None = None
                popped_parent_prefix = ""
                if old_folder_path in self.plan and isinstance(
                    self.plan[old_folder_path], dict
                ):
                    old_content = self.plan.pop(old_folder_path)
                elif "/" in old_folder_path and not _is_absolute_path(old_folder_path):
                    parent_prefix, leaf_name = old_folder_path.rsplit("/", 1)
                    parent_dict = _resolve_plan_folder_dict(self.plan, parent_prefix)
                    if parent_dict is not None and isinstance(
                        parent_dict.get(leaf_name), dict
                    ):
                        old_content = parent_dict.pop(leaf_name)
                        popped_parent_prefix = parent_prefix
                elif old_name in self.plan and isinstance(self.plan[old_name], dict):
                    old_content = self.plan.pop(old_name)

                if old_content is None:
                    return

                if manual_folders:
                    updated_manual: set[str] = set()
                    changed_manual = False
                    for mf in manual_folders:
                        if mf == old_folder_path:
                            updated_manual.add(eff_folder_path)
                            changed_manual = True
                        elif mf.startswith(f"{old_folder_path}/"):
                            suffix = mf[len(old_folder_path) + 1 :]
                            updated_manual.add(f"{eff_folder_path}/{suffix}")
                            changed_manual = True
                        else:
                            updated_manual.add(mf)
                    if changed_manual:
                        self._manual_empty_folders = updated_manual
                        manual_folders = updated_manual
                        pending_q.mark_manual_folders_dirty()

                if popped_parent_prefix:
                    prune_empty_plan_ancestors(
                        self.plan,
                        popped_parent_prefix,
                        preserve_folders=manual_folders,
                    )

                folder_file_keys: set[str] = set()

                def _recursively_update_folder(
                    content_dict: dict[str, Any], parent_folder: str
                ) -> None:
                    for k, v in content_dict.items():
                        if isinstance(v, dict):
                            if v.get("__type__") == "file":
                                db_b, doc_rel, abs_fp = _resolve_source_identity(
                                    self,
                                    file_key=k,
                                    filepath=v.get("filepath"),
                                    info=v,
                                )
                                if doc_rel and not v.get("source_path"):
                                    v["source_path"] = doc_rel
                                if abs_fp and not v.get("filepath"):
                                    v["filepath"] = abs_fp
                                v["folder"] = parent_folder
                                v["is_locked"] = True
                                _update_node_relative_source(
                                    v, db_b, abs_fp, parent_folder
                                )
                                self.locked_files[k] = parent_folder
                                if doc_rel:
                                    self.locked_files[doc_rel] = parent_folder
                                    persisted_tf = (
                                        str(v["target_filename"])
                                        if v.get("target_filename")
                                        else None
                                    )
                                    scoped_key = _make_manual_edit_key(db_b, doc_rel)
                                    folder_file_keys.add(scoped_key)
                                    pending_q.queue_verified_target_path(
                                        scoped_key,
                                        db_b,
                                        doc_rel,
                                        parent_folder,
                                        target_name=persisted_tf,
                                        abs_filepath=abs_fp,
                                    )
                                    edit_kwargs: dict[str, Any] = {
                                        "folder": parent_folder,
                                        "is_locked": True,
                                    }
                                    if persisted_tf:
                                        edit_kwargs["target_filename"] = persisted_tf
                                        edit_kwargs["confirmed"] = True
                                    _record_manual_edit(
                                        self,
                                        db_b,
                                        doc_rel,
                                        abs_fp,
                                        **edit_kwargs,
                                    )
                            else:
                                sub = f"{parent_folder}/{k}" if parent_folder else k
                                _recursively_update_folder(v, sub)

                existing_dest = _resolve_plan_folder_dict(
                    self.plan, eff_folder_path, create=False
                )
                if existing_dest is not None:
                    _merge_plan_dicts(existing_dest, old_content)
                    _recursively_update_folder(existing_dest, eff_folder_path)
                    pending_q.queue_learned_rule_remap(
                        old_folder_path,
                        eff_folder_path,
                        base_dir=getattr(self, "base_dir", None),
                        file_keys=folder_file_keys,
                    )
                    SelectionActionsMixin._clear_transient_selection(self)
                    _commit_staging_edit(
                        self,
                        "folder_merge",
                        f"merge folder '{old_folder_path}' into '{eff_folder_path}'",
                        before_snap,
                    )
                    self.rebuild_tree(run_validation=True)
                    self.announce(
                        f"Merged folder category '{old_folder_path}' into '{eff_folder_path}'"
                    )
                else:
                    dest_dict = _resolve_plan_folder_dict(
                        self.plan, eff_folder_path, create=True
                    )
                    if dest_dict is None:
                        self.plan[eff_folder_path] = old_content
                        dest_dict = self.plan[eff_folder_path]
                    else:
                        dest_dict.update(old_content)
                    _recursively_update_folder(dest_dict, eff_folder_path)
                    pending_q.queue_learned_rule_remap(
                        old_folder_path,
                        eff_folder_path,
                        base_dir=getattr(self, "base_dir", None),
                        file_keys=folder_file_keys,
                    )
                    SelectionActionsMixin._clear_transient_selection(self)
                    _commit_staging_edit(
                        self,
                        "folder_rename",
                        f"rename folder '{old_folder_path}' to '{eff_folder_path}'",
                        before_snap,
                    )
                    self.rebuild_tree(run_validation=True)
                    self.announce(
                        f"Renamed folder category '{old_folder_path}' -> '{eff_folder_path}'"
                    )

            self.push_screen(modal, on_folder_renamed)
            return

        checked_entries = selected_entries
        checked_keys = selected_keys

        # Branch to batch rename when multiple files are selected for edit
        if len(checked_keys) > 1:
            from app.ui.modals.edit import RenameModal, resolve_workspace_subfolder

            first_folder = checked_entries[0].get("folder", "")
            default_batch_pattern = (
                str(
                    getattr(getattr(self, "settings", None), "RENAME_PATTERN", "") or ""
                ).strip()
                or "{category}_{original}"
            )
            modal = RenameModal(
                title=f"Batch Rename ({len(checked_entries)} files)",
                current_name=default_batch_pattern,
                category=first_folder,
                file_date=str(checked_entries[0].get("date") or ""),
                is_folder=False,
                plan=self.plan,
                base_dir=self.base_dir,
                files=checked_entries,
            )

            def on_batch_renamed(result: "str | RenameResult | None") -> None:
                if not result:
                    return

                from app.core.path_utils import (
                    _disambiguate_key,
                    prune_empty_plan_ancestors,
                )

                is_batch_reset = bool(getattr(result, "is_reset", False))
                dest_override = getattr(result, "destination_override", None)
                if dest_override:
                    resolved_dest, dest_err = resolve_workspace_subfolder(
                        str(dest_override), getattr(self, "base_dir", None)
                    )
                    if dest_err or not resolved_dest:
                        self.announce(
                            f"Invalid destination folder: {dest_err or 'Empty destination'}",
                            priority="assertive",
                        )
                        return
                    try:
                        dest_override = _normalize_validated_folder(resolved_dest)
                    except ValueError as err:
                        self.announce(
                            f"Invalid destination folder: {err}", priority="assertive"
                        )
                        return
                batch_items = getattr(result, "batch_items", None)

                if not batch_items:
                    pattern_str = str(result)
                    previews = modal.get_batch_previews(pattern_str)
                    batch_items = []
                    for idx, entry in enumerate(checked_entries):
                        _meta, fallback, key, folder, info = (
                            modal._extract_file_metadata(entry, modal.seq + idx)
                        )
                        target_fn = previews[idx] if idx < len(previews) else fallback
                        target_fld = dest_override if dest_override else folder
                        batch_items.append(
                            {
                                "key": key,
                                "folder": target_fld,
                                "new_name": target_fn,
                                "info": info or entry.get("info", {}),
                                "old_folder": entry.get("folder", ""),
                                "filepath": entry.get("filepath"),
                            }
                        )

                from app.ui.staging_history import capture_staging_snapshot

                before_snap = capture_staging_snapshot(self)
                pending_q = _get_pending_persistence(self)
                manual_folders = getattr(self, "_manual_empty_folders", set())
                renamed_count = 0
                reverted_count = 0
                for item in batch_items:
                    old_name = str(item.get("key") or item.get("old_name") or "")
                    new_filename = str(item.get("new_name") or "")
                    old_folder = str(item.get("old_folder") or item.get("folder") or "")
                    target_folder = str(
                        dest_override
                        if dest_override
                        else (item.get("folder") or old_folder)
                    )
                    if target_folder:
                        resolved_tf, tf_err = resolve_workspace_subfolder(
                            target_folder, getattr(self, "base_dir", None)
                        )
                        if tf_err or resolved_tf is None:
                            continue
                        try:
                            target_folder = _normalize_validated_folder(resolved_tf)
                        except ValueError:
                            continue
                    data_info = item.get("info")

                    if not old_name or not new_filename:
                        continue

                    old_container = _resolve_plan_folder_dict(self.plan, old_folder)
                    if old_container is None or old_name not in old_container:
                        found_folder, found_container, found_val = _find_file_in_plan(
                            self.plan,
                            old_name,
                            target_info=data_info
                            if isinstance(data_info, dict)
                            else None,
                        )
                        if found_container is not None:
                            old_container = found_container
                            if not item.get("folder") and not dest_override:
                                target_folder = found_folder
                            old_folder = found_folder
                            if not isinstance(data_info, dict) and isinstance(
                                found_val, dict
                            ):
                                data_info = found_val

                    if not isinstance(data_info, dict) and old_container is not None:
                        existing_val = old_container.get(old_name)
                        if isinstance(existing_val, dict):
                            data_info = existing_val

                    raw_item_fp = item.get("filepath")
                    db_base, doc_relpath, abs_fp = _resolve_source_identity(
                        self,
                        file_key=old_name,
                        filepath=raw_item_fp if isinstance(raw_item_fp, str) else None,
                        info=data_info if isinstance(data_info, dict) else None,
                    )
                    item_orig_basename = os.path.basename(
                        str(doc_relpath or abs_fp or old_name or "").replace("\\", "/")
                    )
                    is_item_revert = is_batch_reset or (
                        not dest_override
                        and bool(item_orig_basename)
                        and new_filename == item_orig_basename
                        and target_folder == old_folder
                    )
                    if is_item_revert and item_orig_basename:
                        restored_key = item_orig_basename
                        if old_container is not None:
                            if old_name in old_container and old_name != restored_key:
                                old_container.pop(old_name, None)
                            if (
                                restored_key in old_container
                                and old_container[restored_key] is not data_info
                            ):
                                restored_key = _disambiguate_key(
                                    old_container, restored_key, is_file=True
                                )
                            if isinstance(data_info, dict):
                                old_container[restored_key] = data_info
                        if isinstance(data_info, dict):
                            if doc_relpath and not data_info.get("source_path"):
                                data_info["source_path"] = doc_relpath
                            if abs_fp and not data_info.get("filepath"):
                                data_info["filepath"] = abs_fp
                            data_info["key"] = restored_key
                            data_info.pop("target_filename", None)
                            data_info.pop("rename_source", None)
                            data_info.pop("confirmed", None)
                            data_info.pop("is_confirmed", None)
                            data_info.pop("user_confirmed", None)
                        if old_name and old_name != restored_key:
                            self.locked_files.pop(old_name, None)
                        if doc_relpath:
                            pending_q.queue_verified_target_name(
                                _make_manual_edit_key(db_base, doc_relpath),
                                db_base,
                                doc_relpath,
                                item_orig_basename,
                                abs_filepath=abs_fp,
                            )
                            _record_manual_edit(
                                self,
                                db_base,
                                doc_relpath,
                                abs_fp,
                                target_filename=None,
                                rename_source=None,
                                confirmed=False,
                                reverted_target_name=True,
                            )
                        reverted_count += 1
                        continue

                    # Remove from old location in self.plan
                    if old_container is not None and old_name in old_container:
                        old_container.pop(old_name, None)
                        if old_folder and old_folder != target_folder:
                            prune_empty_plan_ancestors(
                                self.plan, old_folder, preserve_folders=manual_folders
                            )

                    target_container = _resolve_plan_folder_dict(
                        self.plan, target_folder, create=True
                    )
                    if target_container is None:
                        self.plan[target_folder] = {}
                        target_container = self.plan[target_folder]

                    # Collision check & numeric disambiguation
                    if (
                        new_filename in target_container
                        and target_container[new_filename] is not data_info
                    ):
                        new_filename = _disambiguate_key(
                            target_container, new_filename, is_file=True
                        )

                    if isinstance(data_info, dict):
                        if doc_relpath and not data_info.get("source_path"):
                            data_info["source_path"] = doc_relpath
                        if abs_fp and not data_info.get("filepath"):
                            data_info["filepath"] = abs_fp
                        target_container[new_filename] = data_info
                        data_info["key"] = new_filename
                        data_info["target_filename"] = new_filename
                        data_info["rename_source"] = "Manual"
                        data_info["folder"] = target_folder
                        data_info["is_locked"] = True
                        data_info["confirmed"] = True
                        _update_node_relative_source(
                            data_info, db_base, abs_fp, target_folder
                        )
                    else:
                        new_info: dict[str, Any] = {
                            "__type__": "file",
                            "key": new_filename,
                            "target_filename": new_filename,
                            "rename_source": "Manual",
                            "folder": target_folder,
                            "is_locked": True,
                            "confirmed": True,
                        }
                        if doc_relpath:
                            new_info["source_path"] = doc_relpath
                        if abs_fp:
                            new_info["filepath"] = abs_fp
                        _update_node_relative_source(
                            new_info, db_base, abs_fp, target_folder
                        )
                        target_container[new_filename] = new_info

                    if old_name != new_filename:
                        self.locked_files.pop(old_name, None)
                    self.locked_files[new_filename] = target_folder
                    if doc_relpath:
                        self.locked_files[doc_relpath] = target_folder
                        pending_q.queue_verified_target_path(
                            _make_manual_edit_key(db_base, doc_relpath),
                            db_base,
                            doc_relpath,
                            target_folder,
                            target_name=new_filename,
                            abs_filepath=abs_fp,
                        )
                        _record_manual_edit(
                            self,
                            db_base,
                            doc_relpath,
                            abs_fp,
                            target_filename=new_filename,
                            rename_source="Manual",
                            reverted_target_name=False,
                            folder=target_folder,
                            is_locked=True,
                            confirmed=True,
                        )
                    renamed_count += 1

                SelectionActionsMixin._clear_transient_selection(self)
                if renamed_count > 0 or reverted_count > 0:
                    desc = (
                        f"restore filenames for {reverted_count} file(s)"
                        if (reverted_count and not renamed_count)
                        else f"batch rename {renamed_count} file(s)"
                    )
                    _commit_staging_edit(self, "batch_rename", desc, before_snap)
                self.rebuild_tree(run_validation=True)
                if reverted_count and not renamed_count:
                    self.announce(
                        f"Restored original filenames for {reverted_count} file(s)"
                    )
                else:
                    self.announce(f"Batch renamed {renamed_count} files [Locked]")

            self.push_screen(modal, on_batch_renamed)
            return

        # Single file rename workflow (either 1 selected file or focused file node)
        raw_data: dict[str, Any] | None = None
        if len(checked_entries) == 1:
            single_entry = checked_entries[0]
            existing_node_data = single_entry.get("node_data")
            if isinstance(existing_node_data, dict):
                raw_data = existing_node_data
            else:
                raw_data = {
                    "is_file": True,
                    "key": single_entry.get("key"),
                    "folder": single_entry.get("folder", ""),
                    "filepath": single_entry.get("filepath"),
                    "date": single_entry.get("date"),
                    "file_date": single_entry.get("file_date"),
                    "info": single_entry.get("info", {}),
                }
        elif (
            node and isinstance(node.data, dict) and not node.data.get("is_empty_state")
        ):
            raw_data = node.data

        if not raw_data:
            self.announce("Select a file or folder node to rename [F2].")
            return

        data: dict[str, Any] = raw_data
        is_file = data.get("is_file")
        old_name = str(data.get("key") or "")

        if is_file:
            from app.core.pattern_formatter import resolve_disk_file_date

            folder_cat = data.get("folder", "")
            raw_info = data.get("info")
            info_dict: dict[str, Any] = raw_info if isinstance(raw_info, dict) else {}
            filepath = _resolve_source_disk_path(
                getattr(self, "base_dir", None),
                str(old_name or ""),
                str(folder_cat or ""),
                info_dict,
                explicit_fp=data.get("filepath"),
            )
            db_base_init, doc_relpath_init, _ = _resolve_source_identity(
                self,
                file_key=str(old_name or ""),
                filepath=filepath,
                info=info_dict,
            )
            orig_basename = os.path.basename(
                str(doc_relpath_init or filepath or old_name or "").replace("\\", "/")
            )
            orig_stem, orig_ext = os.path.splitext(orig_basename)
            active_target_name = str(info_dict.get("target_filename") or old_name or "")
            active_stem, active_ext = os.path.splitext(active_target_name)
            ext = active_ext or orig_ext

            resolved_file_date = str(
                data.get("file_date")
                or data.get("date")
                or info_dict.get("file_date")
                or info_dict.get("date")
                or resolve_disk_file_date(filepath, base_dir=self.base_dir)
                or ""
            )
            resolved_keywords = _resolve_item_keywords(
                self, info_dict, db_base_init, doc_relpath_init
            )
            from app.ui.modals.edit import RenameModal, resolve_workspace_subfolder

            modal = RenameModal(
                title=f"Rename File: {orig_basename or old_name}",
                current_name=active_stem,
                extension=ext,
                category=folder_cat,
                file_date=resolved_file_date,
                is_folder=False,
                plan=self.plan,
                base_dir=self.base_dir,
                source_path=filepath,
                original_name=orig_stem,
                keywords=resolved_keywords,
            )

            def on_renamed(new_formatted: str | Any | None) -> None:
                if not new_formatted:
                    return

                from app.core.path_utils import (
                    _disambiguate_key,
                    prune_empty_plan_ancestors,
                )

                is_reset = bool(getattr(new_formatted, "is_reset", False))
                dest_override = getattr(new_formatted, "destination_override", None)
                if isinstance(new_formatted, tuple):
                    new_formatted_str, dest_override = new_formatted
                else:
                    new_formatted_str = str(new_formatted)

                if dest_override:
                    resolved_dest, dest_err = resolve_workspace_subfolder(
                        str(dest_override), getattr(self, "base_dir", None)
                    )
                    if dest_err or not resolved_dest:
                        self.announce(
                            f"Invalid destination folder: {dest_err or 'Empty destination'}",
                            priority="assertive",
                        )
                        return
                    try:
                        dest_override = _normalize_validated_folder(resolved_dest)
                    except ValueError as err:
                        self.announce(
                            f"Invalid destination folder: {err}", priority="assertive"
                        )
                        return

                if ext and not new_formatted_str.lower().endswith(ext.lower()):
                    new_filename = f"{new_formatted_str}{ext}"
                else:
                    new_filename = new_formatted_str

                target_folder = str(dest_override if dest_override else folder_cat)
                if target_folder:
                    resolved_tf, tf_err = resolve_workspace_subfolder(
                        target_folder, getattr(self, "base_dir", None)
                    )
                    if tf_err or resolved_tf is None:
                        self.announce(
                            f"Invalid destination folder: {tf_err or 'Empty destination'}",
                            priority="assertive",
                        )
                        return
                    try:
                        target_folder = _normalize_validated_folder(resolved_tf)
                    except ValueError as err:
                        self.announce(
                            f"Invalid destination folder: {err}", priority="assertive"
                        )
                        return

                is_revert = is_reset or (
                    not dest_override
                    and bool(orig_basename)
                    and new_filename == orig_basename
                )
                if is_revert:
                    existing_tf = info_dict.get("target_filename")
                    has_active_rename = (old_name != orig_basename) or (
                        bool(existing_tf) and str(existing_tf) != orig_basename
                    )
                    if not has_active_rename and not is_reset:
                        return

                    from app.ui.staging_history import capture_staging_snapshot

                    before_snap = capture_staging_snapshot(self)
                    pending_q = _get_pending_persistence(self)
                    old_folder = str(folder_cat or "")
                    old_container = _resolve_plan_folder_dict(self.plan, old_folder)
                    if old_container is None or old_name not in old_container:
                        found_folder, found_container, _ = _find_file_in_plan(
                            self.plan,
                            old_name,
                            target_info=data.get("info")
                            if isinstance(data.get("info"), dict)
                            else None,
                        )
                        if found_container is not None:
                            old_container = found_container
                            old_folder = found_folder

                    file_info = data.get("info")
                    db_base, doc_relpath, abs_fp = _resolve_source_identity(
                        self,
                        file_key=old_name,
                        filepath=filepath,
                        info=file_info if isinstance(file_info, dict) else None,
                    )
                    restored_key = orig_basename
                    if old_container is not None:
                        if old_name in old_container and old_name != restored_key:
                            old_container.pop(old_name, None)
                        if (
                            restored_key in old_container
                            and old_container[restored_key] is not file_info
                        ):
                            restored_key = _disambiguate_key(
                                old_container, restored_key, is_file=True
                            )
                        if isinstance(file_info, dict):
                            old_container[restored_key] = file_info

                    if isinstance(file_info, dict):
                        if doc_relpath and not file_info.get("source_path"):
                            file_info["source_path"] = doc_relpath
                        if abs_fp and not file_info.get("filepath"):
                            file_info["filepath"] = abs_fp
                        file_info["key"] = restored_key
                        file_info.pop("target_filename", None)
                        file_info.pop("rename_source", None)
                        file_info.pop("confirmed", None)
                        file_info.pop("is_confirmed", None)
                        file_info.pop("user_confirmed", None)

                    if old_name and old_name != restored_key:
                        self.locked_files.pop(old_name, None)
                    if doc_relpath:
                        pending_q.queue_verified_target_name(
                            _make_manual_edit_key(db_base, doc_relpath),
                            db_base,
                            doc_relpath,
                            orig_basename or restored_key,
                            abs_filepath=abs_fp,
                        )
                        _record_manual_edit(
                            self,
                            db_base,
                            doc_relpath,
                            abs_fp,
                            target_filename=None,
                            rename_source=None,
                            confirmed=False,
                            reverted_target_name=True,
                        )
                    data["key"] = restored_key
                    SelectionActionsMixin._clear_transient_selection(self)
                    _commit_staging_edit(
                        self,
                        "rename",
                        f"restore filename '{restored_key}'",
                        before_snap,
                    )
                    self.rebuild_tree(run_validation=True)
                    self.announce(f"Restored original filename '{restored_key}'")
                    return

                if (
                    not dest_override
                    and new_filename == old_name
                    and bool(info_dict.get("confirmed"))
                ):
                    return

                from app.ui.staging_history import capture_staging_snapshot

                before_snap = capture_staging_snapshot(self)
                pending_q = _get_pending_persistence(self)
                manual_folders = getattr(self, "_manual_empty_folders", set())
                old_folder = str(folder_cat or "")

                # Remove from old location in self.plan
                old_container = _resolve_plan_folder_dict(self.plan, old_folder)
                if old_container is None or old_name not in old_container:
                    found_folder, found_container, _ = _find_file_in_plan(
                        self.plan,
                        old_name,
                        target_info=data.get("info")
                        if isinstance(data.get("info"), dict)
                        else None,
                    )
                    if found_container is not None:
                        old_container = found_container
                        old_folder = found_folder
                if old_container is not None and old_name in old_container:
                    old_container.pop(old_name, None)
                    if old_folder and old_folder != target_folder:
                        prune_empty_plan_ancestors(
                            self.plan, old_folder, preserve_folders=manual_folders
                        )

                target_container = _resolve_plan_folder_dict(
                    self.plan, target_folder, create=True
                )
                if target_container is None:
                    self.plan[target_folder] = {}
                    target_container = self.plan[target_folder]

                # Collision check & numeric disambiguation
                file_info = data.get("info")
                db_base, doc_relpath, abs_fp = _resolve_source_identity(
                    self,
                    file_key=old_name,
                    filepath=filepath,
                    info=file_info if isinstance(file_info, dict) else None,
                )
                if (
                    new_filename in target_container
                    and target_container[new_filename] is not file_info
                ):
                    new_filename = _disambiguate_key(
                        target_container, new_filename, is_file=True
                    )

                if isinstance(file_info, dict):
                    if doc_relpath and not file_info.get("source_path"):
                        file_info["source_path"] = doc_relpath
                    if abs_fp and not file_info.get("filepath"):
                        file_info["filepath"] = abs_fp
                    target_container[new_filename] = file_info
                    file_info["key"] = new_filename
                    file_info["target_filename"] = new_filename
                    file_info["rename_source"] = "Manual"
                    file_info["folder"] = target_folder
                    file_info["is_locked"] = True
                    file_info["confirmed"] = True
                    _update_node_relative_source(
                        file_info, db_base, abs_fp, target_folder
                    )
                else:
                    file_info = {
                        "__type__": "file",
                        "key": new_filename,
                        "target_filename": new_filename,
                        "rename_source": "Manual",
                        "folder": target_folder,
                        "is_locked": True,
                        "confirmed": True,
                    }
                    if doc_relpath:
                        file_info["source_path"] = doc_relpath
                    if abs_fp:
                        file_info["filepath"] = abs_fp
                    _update_node_relative_source(
                        file_info, db_base, abs_fp, target_folder
                    )
                    data["info"] = file_info
                    target_container[new_filename] = file_info
                if old_name and old_name != new_filename:
                    self.locked_files.pop(old_name, None)
                data["key"] = new_filename
                data["folder"] = target_folder
                data["is_locked"] = True
                self.locked_files[new_filename] = target_folder
                if doc_relpath:
                    self.locked_files[doc_relpath] = target_folder
                    pending_q.queue_verified_target_path(
                        _make_manual_edit_key(db_base, doc_relpath),
                        db_base,
                        doc_relpath,
                        target_folder,
                        target_name=new_filename,
                        abs_filepath=abs_fp,
                    )
                    _record_manual_edit(
                        self,
                        db_base,
                        doc_relpath,
                        abs_fp,
                        target_filename=new_filename,
                        rename_source="Manual",
                        reverted_target_name=False,
                        folder=target_folder,
                        is_locked=True,
                        confirmed=True,
                    )
                SelectionActionsMixin._clear_transient_selection(self)
                _commit_staging_edit(
                    self,
                    "rename",
                    f"rename '{old_name}' to '{new_filename}'",
                    before_snap,
                )
                self.rebuild_tree(run_validation=True)
                self.announce(f"Renamed target file to '{new_filename}' [Locked]")

            self.push_screen(modal, on_renamed)

    def action_new_folder(self: TUIHostProtocol) -> None:
        """Create a new folder category node [Ctrl+N]."""
        if self._is_text_control_focused(allow_tree_search=True):
            return

        def on_created(folder_name: str | None) -> None:
            if not folder_name:
                return
            try:
                clean_folder = _normalize_validated_folder(folder_name)
            except ValueError as err:
                self.announce(
                    f"Invalid folder name '{folder_name}': {err}",
                    priority="assertive",
                )
                return

            existing = _resolve_plan_folder_dict(self.plan, clean_folder, create=False)
            if existing is None:
                from app.ui.staging_history import capture_staging_snapshot

                before_snap = capture_staging_snapshot(self)
                pending_q = _get_pending_persistence(self)
                created = _resolve_plan_folder_dict(
                    self.plan, clean_folder, create=True
                )
                if created is None:
                    self.plan[clean_folder] = {}
                self._manual_empty_folders.add(clean_folder)
                pending_q.mark_manual_folders_dirty()
                _commit_staging_edit(
                    self,
                    "new_folder",
                    f"create folder '{clean_folder}'",
                    before_snap,
                )
                self.rebuild_tree()
                self.announce(f"Created new folder category: '{clean_folder}'")
            else:
                if clean_folder not in self._manual_empty_folders:
                    from app.ui.staging_history import capture_staging_snapshot

                    before_snap = capture_staging_snapshot(self)
                    pending_q = _get_pending_persistence(self)
                    self._manual_empty_folders.add(clean_folder)
                    pending_q.mark_manual_folders_dirty()
                    _commit_staging_edit(
                        self,
                        "new_folder",
                        f"pin folder '{clean_folder}'",
                        before_snap,
                    )
                self.announce(f"Folder category '{clean_folder}' already exists.")

        from app.ui.modals.edit import NewFolderModal

        self.push_screen(NewFolderModal(), on_created)

    def action_rate_positive(self: TUIHostProtocol) -> None:
        """Set positive ML rating feedback [+] for selected node."""
        if self._is_text_control_focused():
            return
        self._set_rating_for_selected("positive")

    def action_rate_negative(self: TUIHostProtocol) -> None:
        """Set negative ML rating feedback [-] for selected node."""
        if self._is_text_control_focused():
            return
        self._set_rating_for_selected("negative")

    def _set_rating_for_selected(self: TUIHostProtocol, rating: str) -> None:
        host: Any = self
        if not hasattr(host, "excluded_paths") or host.excluded_paths is None:
            host.excluded_paths = set()

        SelectionActionsMixin._commit_visual_range_selection(host)
        node = host._get_active_node()
        has_selection = bool(getattr(host, "selected_paths", None))

        target_files: list[dict[str, Any]] = []
        if has_selection:
            target_files = host._get_target_file_infos()
        elif (
            node and isinstance(node.data, dict) and not node.data.get("is_empty_state")
        ):
            if node.data.get("is_file"):
                info_obj = node.data.get("info")
                if isinstance(info_obj, dict):
                    target_files = [info_obj]
            else:
                query = host._get_current_search_query()
                target_files = collect_scoped_file_nodes(
                    host,
                    node.data.get("info", {}),
                    current_folder=str(node.data.get("folder") or ""),
                    query=query,
                )

        if not target_files:
            host.announce("Select a file or folder node to rate [+][-].")
            return

        from app.core.path_utils import safe_relpath

        info_index = _build_info_key_index(host.plan)

        def _resolve_rating_context(
            fi: dict[str, Any],
        ) -> tuple[str, str, str, str, Any]:
            found_folder, found_k = info_index.get(id(fi), ("", ""))
            fkey = str(
                found_k
                or fi.get("key")
                or (
                    node.data.get("key")
                    if (
                        not has_selection
                        and len(target_files) == 1
                        and node
                        and isinstance(node.data, dict)
                    )
                    else ""
                )
                or ""
            )
            ffolder = str(
                found_folder
                or fi.get("folder")
                or (
                    node.data.get("folder")
                    if (
                        not has_selection
                        and len(target_files) == 1
                        and node
                        and isinstance(node.data, dict)
                    )
                    else ""
                )
                or ""
            )
            fp = str(
                fi.get("filepath")
                or (
                    node.data.get("filepath")
                    if (
                        not has_selection
                        and len(target_files) == 1
                        and node
                        and isinstance(node.data, dict)
                    )
                    else ""
                )
                or ""
            )
            raw_src = fi.get("source_path") or fkey or fp
            if isinstance(raw_src, str) and "::" in raw_src:
                raw_src = raw_src.split("::", 1)[1]
            if (
                getattr(host, "base_dir", None)
                and isinstance(raw_src, str)
                and os.path.isabs(raw_src)
            ):
                rel = safe_relpath(raw_src, host.base_dir)
                doc_rel = (
                    rel.replace("\\", "/")
                    if not rel.startswith("..")
                    else str(fkey or fp)
                )
            else:
                doc_rel = str(raw_src).replace("\\", "/")
            curr = (
                (host._ratings_cache.get(fp) if fp else None)
                or (host._ratings_cache.get(doc_rel) if doc_rel else None)
                or fi.get("rating")
                or (
                    node.data.get("rating")
                    if (
                        not has_selection
                        and len(target_files) == 1
                        and node
                        and isinstance(node.data, dict)
                        and node.data.get("is_file")
                    )
                    else None
                )
            )
            return fkey, ffolder, fp, doc_rel if doc_rel else "", curr

        from app.ui.staging_history import capture_staging_snapshot

        before_snap = capture_staging_snapshot(host)
        pending_q = _get_pending_persistence(host)
        contexts = [(fi, *_resolve_rating_context(fi)) for fi in target_files]
        all_already_rated = all(ctx[5] == rating for ctx in contexts)
        rating_to_set = None if all_already_rated else rating

        last_key = ""
        for fi, fkey, current_folder, filepath, doc_relpath, current in contexts:
            last_key = fkey
            if rating_to_set:
                if filepath:
                    host._ratings_cache[filepath] = rating_to_set
                if doc_relpath:
                    host._ratings_cache[doc_relpath] = rating_to_set
            else:
                if filepath:
                    host._ratings_cache.pop(filepath, None)
                if doc_relpath:
                    host._ratings_cache.pop(doc_relpath, None)
            fi["rating"] = rating_to_set

            pid = resolve_file_selection_id(host, fi, fkey, current_folder)
            db_b, doc_rel_ident, abs_fp = _resolve_source_identity(
                host,
                file_key=fkey,
                filepath=filepath or None,
                info=fi,
            )
            if rating_to_set == "negative":
                if fkey:
                    host.locked_files.pop(fkey, None)
                if doc_relpath:
                    host.locked_files.pop(doc_relpath, None)
                if filepath:
                    host.locked_files.pop(filepath, None)
                fi["is_locked"] = False
                fi["is_checked"] = False
                fi["is_excluded"] = True
                if pid:
                    host.excluded_paths.add(pid)
                _record_manual_edit(
                    host,
                    db_b,
                    doc_rel_ident or doc_relpath,
                    abs_fp,
                    is_checked=False,
                    is_excluded=True,
                    is_locked=False,
                )
            elif current == "negative" and rating_to_set != "negative":
                fi["is_excluded"] = False
                fi["is_checked"] = True
                if pid:
                    host.excluded_paths.discard(pid)
                _record_manual_edit(
                    host,
                    db_b,
                    doc_rel_ident or doc_relpath,
                    abs_fp,
                    is_checked=True,
                    is_excluded=False,
                )

            if doc_relpath:
                effective_base = str(db_b or getattr(host, "base_dir", "") or "")
                scoped_key = _make_manual_edit_key(
                    effective_base, doc_rel_ident or doc_relpath
                )
                pending_q.queue_document_rating(
                    scoped_key,
                    effective_base,
                    doc_relpath,
                    rating_to_set,
                    abs_filepath=abs_fp,
                )
                if rating_to_set == "negative" and current_folder:
                    pending_q.queue_verified_target_path(
                        scoped_key,
                        effective_base,
                        doc_relpath,
                        f"!{current_folder}",
                        abs_filepath=abs_fp,
                    )
                elif current == "negative" and rating_to_set != "negative":
                    restored_target = (
                        current_folder
                        if rating_to_set == "positive" and current_folder
                        else None
                    )
                    pending_q.queue_verified_target_path(
                        scoped_key,
                        effective_base,
                        doc_relpath,
                        restored_target,
                        abs_filepath=abs_fp,
                    )

        if (
            node is not None
            and isinstance(node.data, dict)
            and node.data.get("is_file")
            and node.data.get("info") in target_files
        ):
            node.data["rating"] = rating_to_set
            if rating_to_set == "negative":
                node.data["is_locked"] = False
                node.data["is_checked"] = False
                node.data["is_excluded"] = True
            elif node.data.get("is_excluded"):
                node.data["is_excluded"] = False
                node.data["is_checked"] = True

        SelectionActionsMixin._clear_transient_selection(host)
        _commit_staging_edit(
            host,
            "rating",
            f"set rating '{rating_to_set or 'cleared'}' for {len(target_files)} file(s)",
            before_snap,
        )
        host.rebuild_tree()
        if len(target_files) == 1:
            msg = f"Set rating '{rating_to_set or 'cleared'}' for '{last_key}'"
        else:
            msg = f"Set rating '{rating_to_set or 'cleared'}' for {len(target_files)} file(s)."
        host.announce(msg)
