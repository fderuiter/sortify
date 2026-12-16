"""In-memory transactional staging history (undo/redo) and deferred persistence queue."""

from __future__ import annotations

import copy
import logging
import os
from dataclasses import dataclass, field
from typing import Any

logger = logging.getLogger(__name__)

DEFAULT_MAX_STAGING_HISTORY = 100


def _normalize_relpath(path_value: str) -> str:
    """Return slash-normalized relative path without leading slashes."""
    return str(path_value or "").replace("\\", "/").lstrip("/")


def _normalize_abs_path(path_value: str) -> str:
    """Return case-normalized absolute path for cross-platform matching."""
    if not path_value:
        return ""
    return os.path.normcase(os.path.normpath(str(path_value)))


@dataclass
class PendingPersistenceQueue:
    """Session-scoped deferred persistence queue flushed only on plan execution."""

    verified_paths: dict[str, dict[str, Any]] = field(default_factory=dict)
    ratings: dict[str, dict[str, Any]] = field(default_factory=dict)
    learned_rules: list[dict[str, Any]] = field(default_factory=list)
    manual_folders_dirty: bool = False

    def has_pending(self) -> bool:
        """Return True when any deferred persistent update is queued."""
        return bool(
            self.verified_paths
            or self.ratings
            or self.learned_rules
            or self.manual_folders_dirty
        )

    def clear(self) -> None:
        """Discard all queued deferred persistence updates."""
        self.verified_paths.clear()
        self.ratings.clear()
        self.learned_rules.clear()
        self.manual_folders_dirty = False

    def queue_verified_target_path(
        self,
        scoped_key: str,
        db_base: str,
        doc_relpath: str,
        target_folder: str | None,
        *,
        target_name: str | None = None,
        abs_filepath: str = "",
    ) -> None:
        """Queue a deferred ``db.set_user_verified_target_path`` update."""
        if not scoped_key or not doc_relpath:
            return
        self.verified_paths[scoped_key] = {
            "mode": "path",
            "db_base": db_base,
            "doc_relpath": doc_relpath,
            "abs_filepath": abs_filepath,
            "target_folder": target_folder,
            "target_name": target_name,
        }

    def queue_verified_target_name(
        self,
        scoped_key: str,
        db_base: str,
        doc_relpath: str,
        target_name: str | None,
        *,
        abs_filepath: str = "",
    ) -> None:
        """Queue a deferred ``db.set_user_verified_target_name`` update."""
        if not scoped_key or not doc_relpath:
            return
        existing = self.verified_paths.get(scoped_key)
        if existing and existing.get("mode") == "path":
            existing["target_name"] = target_name
            if abs_filepath and not existing.get("abs_filepath"):
                existing["abs_filepath"] = abs_filepath
            return
        self.verified_paths[scoped_key] = {
            "mode": "name_only",
            "db_base": db_base,
            "doc_relpath": doc_relpath,
            "abs_filepath": abs_filepath,
            "target_folder": None,
            "target_name": target_name,
        }

    def queue_document_rating(
        self,
        scoped_key: str,
        db_base: str,
        doc_relpath: str,
        rating: str | None,
        *,
        abs_filepath: str = "",
    ) -> None:
        """Queue a deferred ``db.set_document_rating`` update."""
        if not scoped_key or not doc_relpath:
            return
        self.ratings[scoped_key] = {
            "db_base": db_base,
            "doc_relpath": doc_relpath,
            "abs_filepath": abs_filepath,
            "rating": rating,
        }

    def queue_learned_rule_upsert(
        self,
        scope_dir: str,
        pattern: str,
        target_folder: str,
        file_keys: set[str] | list[str],
    ) -> None:
        """Queue a deferred ``LEARNED_RULES`` insertion/update linked to ``file_keys``."""
        if not pattern or not target_folder:
            return
        norm_keys = {str(k) for k in file_keys if k}
        for existing in self.learned_rules:
            if (
                existing.get("kind") == "upsert"
                and existing.get("scope_dir") == scope_dir
                and existing.get("pattern") == pattern
            ):
                existing["target_folder"] = target_folder
                existing_keys = set(existing.get("file_keys") or set())
                existing_keys.update(norm_keys)
                existing["file_keys"] = existing_keys
                return
        self.learned_rules.append(
            {
                "kind": "upsert",
                "scope_dir": scope_dir,
                "pattern": pattern,
                "target_folder": target_folder,
                "file_keys": norm_keys,
            }
        )

    def queue_learned_rule_remap(
        self,
        old_folder: str,
        new_folder: str,
        *,
        base_dir: str | None = None,
        file_keys: set[str] | list[str] | None = None,
    ) -> None:
        """Queue a deferred ``LEARNED_RULES`` folder-rename remap."""
        if not old_folder or not new_folder or old_folder == new_folder:
            return
        norm_keys = {str(k) for k in (file_keys or ()) if k}
        self.learned_rules.append(
            {
                "kind": "remap",
                "old_folder": old_folder,
                "new_folder": new_folder,
                "base_dir": base_dir,
                "file_keys": norm_keys,
            }
        )

    def mark_manual_folders_dirty(self) -> None:
        """Mark manually created folders as needing persistence on execution."""
        self.manual_folders_dirty = True

    def reapply_to_host(self, host: Any) -> None:
        """Reapply queued ratings and verified locks onto in-memory TUI state after a rescan."""
        ratings_cache = getattr(host, "_ratings_cache", None)
        locked_files = getattr(host, "locked_files", None)
        plan_dict = getattr(host, "plan", None)

        file_nodes: list[dict[str, Any]] = []
        if isinstance(plan_dict, dict) and hasattr(
            host, "_collect_file_nodes_from_dict"
        ):
            file_nodes = host._collect_file_nodes_from_dict(plan_dict)

        nodes_by_rel: dict[str, list[dict[str, Any]]] = {}
        nodes_by_abs: dict[str, list[dict[str, Any]]] = {}
        for fi in file_nodes:
            src_rel = _normalize_relpath(str(fi.get("source_path") or ""))
            if src_rel:
                nodes_by_rel.setdefault(src_rel, []).append(fi)
            abs_norm = _normalize_abs_path(str(fi.get("filepath") or ""))
            if abs_norm:
                nodes_by_abs.setdefault(abs_norm, []).append(fi)

        if isinstance(ratings_cache, dict):
            for entry in self.ratings.values():
                doc_rel = _normalize_relpath(str(entry.get("doc_relpath") or ""))
                abs_fp = str(entry.get("abs_filepath") or "")
                rating_val = entry.get("rating")
                if rating_val:
                    if doc_rel:
                        ratings_cache[doc_rel] = str(rating_val)
                    if abs_fp:
                        ratings_cache[abs_fp] = str(rating_val)
                else:
                    if doc_rel:
                        ratings_cache.pop(doc_rel, None)
                    if abs_fp:
                        ratings_cache.pop(abs_fp, None)
                matched = list(nodes_by_rel.get(doc_rel, ()))
                if not matched and abs_fp:
                    matched = list(nodes_by_abs.get(_normalize_abs_path(abs_fp), ()))
                for fi in matched:
                    fi["rating"] = rating_val

        if isinstance(locked_files, dict):
            for entry in self.verified_paths.values():
                if entry.get("mode") != "path":
                    continue
                doc_rel = _normalize_relpath(str(entry.get("doc_relpath") or ""))
                abs_fp = str(entry.get("abs_filepath") or "")
                target_fld = entry.get("target_folder")
                if target_fld is None or str(target_fld).startswith("!"):
                    if doc_rel:
                        locked_files.pop(doc_rel, None)
                    if abs_fp:
                        locked_files.pop(abs_fp, None)
                else:
                    if doc_rel:
                        locked_files[doc_rel] = str(target_fld)

    def _matches_executed(
        self,
        scoped_key: str,
        entry: dict[str, Any],
        executed_keys: set[str],
        executed_relpaths: set[str],
        executed_abs_paths: set[str],
    ) -> bool:
        if scoped_key in executed_keys:
            return True
        e_rel = _normalize_relpath(str(entry.get("doc_relpath") or ""))
        if e_rel and e_rel in executed_relpaths:
            return True
        e_abs = _normalize_abs_path(str(entry.get("abs_filepath") or ""))
        return bool(e_abs and e_abs in executed_abs_paths)

    def flush_to_storage(
        self,
        host: Any,
        *,
        executed_keys: set[str] | None = None,
        executed_relpaths: set[str] | None = None,
        executed_abs_paths: set[str] | None = None,
        executed_empty_folders: set[str] | None = None,
        moved_relpath_map: dict[str, str] | None = None,
        trashed_relpaths: set[str] | None = None,
        flush_all: bool = True,
    ) -> dict[str, int]:
        """Flush queued persistence updates to SQLite, settings, and cache.

        When ``flush_all`` is False (partial execution), only entries belonging
        to executed files/folders are persisted and removed; all other queued
        updates remain in staging state.
        """
        counts = {"verified_paths": 0, "ratings": 0, "learned_rules": 0}
        exec_keys = set(executed_keys or ())
        exec_rels = {_normalize_relpath(p) for p in (executed_relpaths or ()) if p}
        exec_abs = {_normalize_abs_path(p) for p in (executed_abs_paths or ()) if p}
        exec_empty = set(executed_empty_folders or ())
        moved_map = {
            _normalize_relpath(k): _normalize_relpath(v)
            for k, v in (moved_relpath_map or {}).items()
            if k and v
        }
        trashed_rels = {_normalize_relpath(p) for p in (trashed_relpaths or ()) if p}

        session = getattr(host, "app_session", None)
        db = getattr(session, "db", None) if session is not None else None
        settings_obj = getattr(host, "settings", None)

        # 1. Flush verified target paths / target names
        for key in list(self.verified_paths.keys()):
            entry = self.verified_paths[key]
            if not flush_all and not self._matches_executed(
                key, entry, exec_keys, exec_rels, exec_abs
            ):
                continue
            if db is not None:
                db_base = str(
                    entry.get("db_base") or getattr(host, "base_dir", "") or ""
                )
                raw_rel = str(entry.get("doc_relpath") or "")
                norm_rel = _normalize_relpath(raw_rel)
                if raw_rel and norm_rel not in trashed_rels:
                    doc_rel = moved_map.get(norm_rel, raw_rel)
                    if entry.get("mode") == "name_only":
                        db.set_user_verified_target_name(
                            db_base, doc_rel, entry.get("target_name")
                        )
                    else:
                        target_folder = entry.get("target_folder")
                        target_name = entry.get("target_name")
                        if target_name is not None:
                            db.set_user_verified_target_path(
                                db_base,
                                doc_rel,
                                target_folder,
                                target_name=str(target_name),
                            )
                        else:
                            db.set_user_verified_target_path(
                                db_base, doc_rel, target_folder
                            )
                    counts["verified_paths"] += 1
            self.verified_paths.pop(key, None)

        # 2. Flush document ratings
        for key in list(self.ratings.keys()):
            entry = self.ratings[key]
            if not flush_all and not self._matches_executed(
                key, entry, exec_keys, exec_rels, exec_abs
            ):
                continue
            if db is not None:
                db_base = str(
                    entry.get("db_base") or getattr(host, "base_dir", "") or ""
                )
                raw_rel = str(entry.get("doc_relpath") or "")
                norm_rel = _normalize_relpath(raw_rel)
                if raw_rel and norm_rel not in trashed_rels:
                    doc_rel = moved_map.get(norm_rel, raw_rel)
                    db.set_document_rating(db_base, doc_rel, entry.get("rating"))
                    counts["ratings"] += 1
            self.ratings.pop(key, None)

        # 3. Flush learned rules (upserts and folder-rename remaps)
        if self.learned_rules and settings_obj is not None:
            from smart_autosorter.config import resolve_scoped_settings
            from smart_autosorter.ui.mixins.selection import (
                _remap_learned_rules_for_folder_rename,
            )

            remaining_rules: list[dict[str, Any]] = []
            settings_mutated = False
            for rule_entry in self.learned_rules:
                file_keys = set(rule_entry.get("file_keys") or ())
                kind = rule_entry.get("kind")
                should_flush = flush_all or (
                    bool(file_keys and (file_keys & exec_keys))
                    or (
                        not file_keys
                        and kind == "remap"
                        and str(rule_entry.get("new_folder") or "") in exec_empty
                    )
                )

                if not should_flush:
                    remaining_rules.append(rule_entry)
                    continue

                if kind == "upsert":
                    scope_dir = str(rule_entry.get("scope_dir") or "")
                    pat = str(rule_entry.get("pattern") or "")
                    dest = str(rule_entry.get("target_folder") or "")
                    if pat and dest:
                        scoped_view = resolve_scoped_settings(
                            settings_obj,
                            scope_dir if scope_dir else None,
                            fallback_to_global=True,
                        )
                        learned_map = dict(
                            getattr(scoped_view, "LEARNED_RULES", {}) or {}
                        )
                        dis_map = dict(
                            getattr(scoped_view, "DISABLED_LEARNED_RULES", {}) or {}
                        )
                        learned_map[pat] = dest
                        scoped_view.LEARNED_RULES = learned_map
                        if pat in dis_map:
                            dis_map.pop(pat, None)
                            scoped_view.DISABLED_LEARNED_RULES = dis_map
                        settings_mutated = True
                        counts["learned_rules"] += 1
                elif kind == "remap":
                    remapped = _remap_learned_rules_for_folder_rename(
                        settings_obj,
                        str(rule_entry.get("old_folder") or ""),
                        str(rule_entry.get("new_folder") or ""),
                        base_dir=rule_entry.get("base_dir"),
                    )
                    if remapped > 0:
                        counts["learned_rules"] += remapped

            self.learned_rules = remaining_rules
            if settings_mutated and hasattr(settings_obj, "flush"):
                settings_obj.flush()
        elif flush_all:
            self.learned_rules.clear()

        # 4. Flush manual folders to cache when dirty
        if self.manual_folders_dirty and (flush_all or exec_empty):
            from smart_autosorter.ui.mixins.selection import (
                _persist_manual_folders_to_cache,
            )

            _persist_manual_folders_to_cache(host)
            if flush_all:
                self.manual_folders_dirty = False

        return counts


@dataclass
class StagingSnapshot:
    """Deep-copied snapshot of mutable TUI staging state for transactional undo/redo."""

    plan: dict[str, Any]
    manual_plan_edits: dict[str, dict[str, Any]]
    manual_empty_folders: set[str]
    locked_files: dict[str, str]
    ratings_cache: dict[str, str]
    excluded_paths: set[str]
    selected_paths: set[str]
    pending_persistence: PendingPersistenceQueue


@dataclass
class StagingHistoryEntry:
    """Single reversible staging action recorded on the in-memory history stack."""

    action: str
    description: str
    before: StagingSnapshot
    after: StagingSnapshot


def capture_staging_snapshot(host: Any) -> StagingSnapshot:
    """Capture a deep copy of all mutable staging state on ``host``."""
    raw_pending = getattr(host, "_pending_persistence", None)
    pending_copy = (
        copy.deepcopy(raw_pending)
        if isinstance(raw_pending, PendingPersistenceQueue)
        else PendingPersistenceQueue()
    )
    return StagingSnapshot(
        plan=copy.deepcopy(getattr(host, "plan", {}) or {}),
        manual_plan_edits=copy.deepcopy(getattr(host, "_manual_plan_edits", {}) or {}),
        manual_empty_folders=set(getattr(host, "_manual_empty_folders", set()) or ()),
        locked_files=dict(getattr(host, "locked_files", {}) or {}),
        ratings_cache=dict(getattr(host, "_ratings_cache", {}) or {}),
        excluded_paths=set(getattr(host, "excluded_paths", set()) or ()),
        selected_paths=set(getattr(host, "selected_paths", set()) or ()),
        pending_persistence=pending_copy,
    )


def restore_staging_snapshot(host: Any, snapshot: StagingSnapshot) -> None:
    """Restore ``snapshot`` onto ``host`` in place."""
    host.plan = copy.deepcopy(snapshot.plan)

    edits_map = getattr(host, "_manual_plan_edits", None)
    if isinstance(edits_map, dict):
        edits_map.clear()
        edits_map.update(copy.deepcopy(snapshot.manual_plan_edits))
    else:
        host._manual_plan_edits = copy.deepcopy(snapshot.manual_plan_edits)

    manual_folders = getattr(host, "_manual_empty_folders", None)
    if isinstance(manual_folders, set):
        manual_folders.clear()
        manual_folders.update(snapshot.manual_empty_folders)
    else:
        host._manual_empty_folders = set(snapshot.manual_empty_folders)

    locked_map = getattr(host, "locked_files", None)
    if isinstance(locked_map, dict):
        locked_map.clear()
        locked_map.update(snapshot.locked_files)
    else:
        host.locked_files = dict(snapshot.locked_files)

    ratings_map = getattr(host, "_ratings_cache", None)
    if isinstance(ratings_map, dict):
        ratings_map.clear()
        ratings_map.update(snapshot.ratings_cache)
    else:
        host._ratings_cache = dict(snapshot.ratings_cache)

    excluded_set = getattr(host, "excluded_paths", None)
    if isinstance(excluded_set, set):
        excluded_set.clear()
        excluded_set.update(snapshot.excluded_paths)
    else:
        host.excluded_paths = set(snapshot.excluded_paths)

    selected_set = getattr(host, "selected_paths", None)
    if isinstance(selected_set, set):
        selected_set.clear()
        selected_set.update(snapshot.selected_paths)
    else:
        host.selected_paths = set(snapshot.selected_paths)

    host._pending_persistence = copy.deepcopy(snapshot.pending_persistence)
    host.visual_select_active = False
    host.visual_selected_nodes = []


class StagingHistoryManager:
    """Bounded in-memory undo/redo stack for pre-execution staging edits."""

    def __init__(self, max_entries: int = DEFAULT_MAX_STAGING_HISTORY) -> None:
        self.max_entries: int = max(1, int(max_entries))
        self.undo_stack: list[StagingHistoryEntry] = []
        self.redo_stack: list[StagingHistoryEntry] = []

    @property
    def undo_count(self) -> int:
        """Return number of undoable staged edits."""
        return len(self.undo_stack)

    @property
    def redo_count(self) -> int:
        """Return number of redoable staged edits."""
        return len(self.redo_stack)

    def can_undo(self) -> bool:
        """Return True if at least one staged edit can be undone."""
        return bool(self.undo_stack)

    def can_redo(self) -> bool:
        """Return True if at least one undone staged edit can be redone."""
        return bool(self.redo_stack)

    def record(
        self,
        action: str,
        description: str,
        before: StagingSnapshot,
        after: StagingSnapshot,
    ) -> StagingHistoryEntry:
        """Record a new reversible staging edit and clear the redo stack."""
        entry = StagingHistoryEntry(
            action=action,
            description=description,
            before=before,
            after=after,
        )
        self.undo_stack.append(entry)
        if len(self.undo_stack) > self.max_entries:
            overflow = len(self.undo_stack) - self.max_entries
            del self.undo_stack[:overflow]
        self.redo_stack.clear()
        return entry

    def undo(self, host: Any) -> StagingHistoryEntry | None:
        """Pop the latest staged edit, restore its ``before`` snapshot, and push to redo."""
        if not self.undo_stack:
            return None
        entry = self.undo_stack.pop()
        self.redo_stack.append(entry)
        restore_staging_snapshot(host, entry.before)
        return entry

    def redo(self, host: Any) -> StagingHistoryEntry | None:
        """Pop the latest undone edit, restore its ``after`` snapshot, and push to undo."""
        if not self.redo_stack:
            return None
        entry = self.redo_stack.pop()
        self.undo_stack.append(entry)
        if len(self.undo_stack) > self.max_entries:
            del self.undo_stack[: len(self.undo_stack) - self.max_entries]
        restore_staging_snapshot(host, entry.after)
        return entry

    def clear(self) -> None:
        """Clear both undo and redo stacks."""
        self.undo_stack.clear()
        self.redo_stack.clear()
