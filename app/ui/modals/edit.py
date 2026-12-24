"""Dialogs for editing the plan tree: rename, new folder, reassign, directory pickers and duplicate review."""

import contextlib
import logging
import os
import re
from dataclasses import replace
from datetime import datetime
from typing import Any

from rich.text import Text
from textual import on, work
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.css.query import NoMatches
from textual.widgets import Button, Checkbox, Input, Label, OptionList, Select, Static
from textual.widgets.option_list import Option

from app.core.metadata import (
    derive_learned_pattern_for_files,
    matches_learned_rule_pattern,
)
from app.core.path_utils import (
    _is_absolute_path,
    resolve_plan_folder_dict,
    validate_target_path,
)
from app.core.rule_scopes import resolve_scoped_settings
from app.ui.heading import Heading
from app.ui.layout import ModalActionBar, ModalBox, ResponsiveModalScreen

logger = logging.getLogger(__name__)

_PATH_SEGMENT_SPLIT_RE = re.compile(r"[/\\]+")
_DRIVE_PREFIX_RE = re.compile(r"^[a-zA-Z]:")
_EXPLICIT_EXT_RE = re.compile(r"(\.[a-zA-Z0-9]*[a-zA-Z][a-zA-Z0-9]*)$")
_TRAILING_EXT_TOKEN_RE = re.compile(r"(?:\.?\{extension\})+$", re.IGNORECASE)

_WORKSPACE_BOUNDARY_ERROR = (
    "Destination must stay inside the current workspace. "
    "Use Ctrl+B to switch workspaces."
)
_BATCH_PREVIEW_DEBOUNCE_THRESHOLD = 50
_BATCH_PREVIEW_DEBOUNCE_SECONDS = 0.15


def resolve_workspace_subfolder(
    path_str: str, base_dir: str | None
) -> tuple[str | None, str | None]:
    """Validate and normalize a destination folder path within ``base_dir``.

    Returns ``(normalized_relative_path, error_message)``. Absolute paths inside
    ``base_dir`` are converted to normalized relative subfolder paths; paths outside
    ``base_dir`` return an inline error message.
    """
    cleaned = (path_str or "").strip()
    if not cleaned:
        return "", None
    if "\x00" in cleaned:
        return None, "Null bytes are not permitted in paths."
    if ".." in _PATH_SEGMENT_SPLIT_RE.split(cleaned):
        return None, "Directory traversal ('..') segments are not permitted."

    s_check = _DRIVE_PREFIX_RE.sub("", cleaned)
    if any(c in s_check for c in '<>"|?*\x00'):
        return None, "Destination path contains illegal characters."

    if _is_absolute_path(cleaned):
        from app.core.mover import is_subpath_or_equal
        from app.core.path_utils import safe_relpath

        is_win_abs_on_posix = os.name != "nt" and bool(_DRIVE_PREFIX_RE.match(cleaned))
        if (
            is_win_abs_on_posix
            or not base_dir
            or not is_subpath_or_equal(cleaned, base_dir)
        ):
            return None, _WORKSPACE_BOUNDARY_ERROR
        rel = (
            safe_relpath(os.path.abspath(cleaned), os.path.abspath(base_dir))
            .replace("\\", "/")
            .strip("/")
        )
        if rel in ("", "."):
            return None, "Please specify a subfolder inside the current workspace."
        try:
            validate_target_path(rel)
        except ValueError as ve:
            return None, str(ve)
        return rel, None

    try:
        validate_target_path(cleaned)
    except ValueError as ve:
        return None, str(ve)
    norm = "/".join(
        seg for seg in cleaned.replace("\\", "/").split("/") if seg and seg != "."
    )
    if not norm:
        return None, "Please specify a subfolder inside the current workspace."
    return norm, None


def _check_extension_modification(
    pattern_str: str,
    formatted_name: str,
    orig_ext: str,
    orig_stem: str = "",
) -> str | None:
    """Return an inline validation error when a rename attempts to alter ``orig_ext``."""
    expected_ext = orig_ext or ""
    actual_ext = os.path.splitext(formatted_name)[1] if formatted_name else ""
    if formatted_name and actual_ext.lower() != expected_ext.lower():
        if expected_ext:
            return (
                f"Extension '{expected_ext}' is locked and cannot be changed "
                f"to '{actual_ext or '(none)'}'."
            )
        return (
            f"Original file has no extension; adding extension '{actual_ext}' "
            "is not allowed."
        )

    raw = (pattern_str or "").strip()
    if raw and raw != orig_stem:
        without_ext_tok = _TRAILING_EXT_TOKEN_RE.sub("", raw).strip()
        ext_match = _EXPLICIT_EXT_RE.search(without_ext_tok)
        if ext_match:
            typed_ext = ext_match.group(1)
            if len(typed_ext) <= 9 and typed_ext.lower() != expected_ext.lower():
                if expected_ext:
                    return (
                        f"Extension '{expected_ext}' is locked and cannot be changed "
                        f"to '{typed_ext}'."
                    )
                return (
                    f"Original file has no extension; adding extension '{typed_ext}' "
                    "is not allowed."
                )
    return None


class RenameResult(str):
    """String subclass representing rename outcome with optional destination override."""

    destination_override: str | None = None
    batch_items: list[dict[str, Any]] | None = None
    is_batch: bool = False
    is_reset: bool = False

    def __new__(
        cls,
        value: str,
        destination_override: str | None = None,
        batch_items: list[dict[str, Any]] | None = None,
        is_batch: bool = False,
        is_reset: bool = False,
    ):
        """Instantiate string value with optional destination path override."""
        instance = super().__new__(cls, value)
        instance.destination_override = destination_override
        instance.batch_items = batch_items
        instance.is_batch = is_batch
        instance.is_reset = is_reset
        return instance

    @property
    def name(self) -> str:
        """Return base string name value."""
        return str(self)

    def to_tuple(self) -> tuple[str, str | None]:
        """Return (name, destination_override) tuple representation."""
        return (str(self), self.destination_override)


class ReassignResult(str):
    """String subclass representing reassigned target folder with optional learned rule."""

    learn_rule: bool = False
    learned_pattern: str | None = None

    def __new__(
        cls,
        value: str,
        learn_rule: bool = False,
        learned_pattern: str | None = None,
    ):
        """Instantiate target folder string with rule-learning decision."""
        instance = super().__new__(cls, value)
        instance.learn_rule = bool(learn_rule)
        instance.learned_pattern = learned_pattern
        return instance


def _set_collision_warning_helper(modal: Any, msg: str, is_error: bool = False) -> None:
    """Update collision warning label widget text and styles on a modal screen."""
    try:
        lbl = modal.query_one("#warning-collision", Label)
        lbl.update(msg)
        if is_error:
            lbl.remove_class("modal-warning")
            lbl.add_class("modal-error")
        else:
            lbl.remove_class("modal-error")
            lbl.add_class("modal-warning")
    except Exception:
        pass


_set_collision_warning = _set_collision_warning_helper
_update_collision_warning = _set_collision_warning_helper


class _SubmittableModalMixin:
    """Mixin forwarding Enter submission on modal Input fields to ``action_confirm``."""

    @on(Input.Submitted)
    def action_submit(self) -> None:
        """Submit input on Enter key press."""
        getattr(self, "action_confirm")()


class _CollisionWarningMixin:
    """Mixin updating ``#warning-collision`` inline feedback state."""

    def _set_collision_warning(self, msg: str, is_error: bool = False) -> None:
        """Update collision warning label widget text and styles."""
        _set_collision_warning_helper(self, msg, is_error=is_error)


class RenameModal(
    _CollisionWarningMixin,
    _SubmittableModalMixin,
    ResponsiveModalScreen[str | RenameResult | None],
):
    """Modal dialog for renaming a file or folder node with pattern token formatting and destination path override support."""

    BINDINGS = [
        Binding("escape", "cancel", "Cancel dialog", show=True),
        Binding("alt+r", "reset_original", "Reset to Original", show=False),
        Binding("question_mark", "open_help_overlay(True)", "Help", show=False),
        Binding("f1", "open_help_overlay(False)", "Help", show=False),
    ]

    MODAL_CSS = """
    .modal-subtitle {
        width: 100%;
        color: $text-muted;
        margin-bottom: 1;
    }
    .token-help {
        width: 100%;
        color: $text-muted;
        margin-bottom: 1;
    }
    .modal-warning {
        color: $warning;
        text-style: bold;
        margin-top: 1;
        margin-bottom: 1;
    }
    .modal-error {
        color: $error;
        text-style: bold;
        margin-top: 1;
        margin-bottom: 1;
    }
    .workspace-hint {
        width: 100%;
        color: $text-muted;
        margin-bottom: 0;
    }
    .modal-preview {
        color: $accent;
        margin-top: 1;
        margin-bottom: 1;
        text-style: bold;
    }
    .batch-preview-list {
        width: 100%;
        height: auto;
        min-height: 4;
        max-height: 10;
        border: solid $secondary;
        margin-bottom: 1;
    }
    .button-row {
        min-height: 3;
    }
    .button-row Button {
        margin-left: 1;
    }
    RenameModal {
        &.compact .modal-title,
        &.compact .modal-subtitle,
        &.compact .token-help,
        &.compact .modal-warning,
        &.compact .modal-error,
        &.compact .modal-preview {
            margin-top: 0;
            margin-bottom: 0;
        }
        &.compact .batch-preview-list {
            min-height: 3;
            max-height: 6;
            margin-bottom: 0;
        }
        &.compact .workspace-hint {
            display: none;
        }
        &.narrow .button-row {
            layout: grid;
            grid-size: 2;
            grid-gutter: 0 1;
        }
        &.narrow .button-row Button {
            width: 100%;
            min-width: 0;
            margin-left: 0;
        }
    }
    Button:focus, Input:focus, OptionList:focus {
        border: heavy $accent;
        text-style: bold;
    }
    """

    def __init__(
        self,
        title: str,
        current_name: str = "",
        extension: str = "",
        category: str = "",
        file_date: str = "",
        seq: int = 1,
        destination_override: str = "",
        is_folder: bool = False,
        plan: dict[str, Any] | None = None,
        base_dir: str | None = None,
        source_path: str | None = None,
        files: list[Any] | None = None,
        original_name: str = "",
        keywords: str = "",
    ):
        super().__init__()
        self.modal_title = title
        self.files = list(files) if files is not None else None
        self.current_name = current_name
        self.extension = extension
        self.category = category
        self.file_date = file_date
        self.seq = seq
        self.destination_override = destination_override
        self.is_folder = is_folder
        self.plan = plan
        self.base_dir = base_dir
        self.source_path = source_path
        if original_name:
            self.original_name = original_name
        elif not is_folder and source_path:
            clean_sp = str(source_path).split("::", 1)[-1].replace("\\", "/")
            sp_stem = os.path.splitext(os.path.basename(clean_sp))[0]
            self.original_name = sp_stem if sp_stem else current_name
        else:
            self.original_name = current_name
        self.keywords = keywords
        if not self.file_date and not self.is_folder and self.source_path:
            from app.core.pattern_formatter import resolve_disk_file_date

            self.file_date = resolve_disk_file_date(
                self.source_path, base_dir=self.base_dir
            )
        self._last_collision_state: str | None = None
        self._batch_cache_key: tuple[int, int, int] | None = None
        self._batch_items_cache: list[
            tuple[
                dict[str, Any],
                str,
                str,
                str,
                dict[str, Any] | None,
                str | None,
                str | None,
            ]
        ] = []
        self._batch_info_ids: set[int] = set()
        self._batch_fps_norm: set[str] = set()
        self._plan_cache_id: int | None = None
        self._plan_sibling_cache: dict[str, set[str]] = {}
        self._disk_dir_cache: dict[str, set[str]] = {}
        self._batch_refresh_timer: Any = None

    def _extract_file_metadata(
        self, f: Any, seq: int
    ) -> tuple[dict[str, Any], str, str, str, dict[str, Any] | None]:
        """Extract metadata dict, fallback filename, key, folder, and info dict from a file item."""
        from app.core.pattern_formatter import resolve_disk_file_date

        if isinstance(f, str):
            key = f
            stem, ext = os.path.splitext(os.path.basename(f))
            cat = self.category
            date = self.file_date or resolve_disk_file_date(f, base_dir=self.base_dir)
            info = None
            folder = self.category
            fallback = f"{stem}{ext}" if ext else stem
            meta = {
                "original": stem,
                "stem": stem,
                "extension": ext,
                "category": cat,
                "date": date,
                "seq": seq,
                "base_dir": self.base_dir,
                "filepath": f,
            }
            return meta, fallback, key, folder, info

        if isinstance(f, dict):
            key = (
                f.get("key")
                or f.get("target_filename")
                or f.get("name")
                or f.get("original")
                or ""
            )
            info = f.get("info") if isinstance(f.get("info"), dict) else f
            if not key and info and isinstance(info, dict):
                key = info.get("target_filename") or info.get("key", "")

            item_fp = (
                f.get("filepath")
                or f.get("source_path")
                or (
                    (info.get("filepath") or info.get("source_path"))
                    if isinstance(info, dict)
                    else None
                )
            )
            if not item_fp and key and self.base_dir:
                item_fp = os.path.join(self.base_dir, str(key))

            immutable_src = (
                f.get("source_path")
                or (info.get("source_path") if isinstance(info, dict) else None)
                or f.get("filepath")
                or (info.get("filepath") if isinstance(info, dict) else None)
            )
            imm_stem = ""
            imm_ext: str | None = None
            if immutable_src:
                clean_imm = str(immutable_src).split("::", 1)[-1].replace("\\", "/")
                imm_stem, imm_ext = os.path.splitext(os.path.basename(clean_imm))

            stem = (
                f.get("original") or f.get("current_name") or f.get("stem") or imm_stem
            )
            ext = f.get("extension") if f.get("extension") is not None else f.get("ext")
            if ext is None and imm_stem and imm_ext is not None:
                ext = imm_ext
            if not stem or ext is None:
                base = os.path.basename(str(key or (item_fp or "")).replace("\\", "/"))
                base_stem, base_ext = os.path.splitext(base)
                if not stem:
                    stem = base_stem
                if ext is None:
                    ext = base_ext

            folder = (
                f.get("folder")
                or f.get("category")
                or (info.get("folder") if isinstance(info, dict) else None)
                or self.category
            )
            date = (
                f.get("date")
                or f.get("file_date")
                or (
                    (info.get("date") or info.get("file_date"))
                    if isinstance(info, dict)
                    else None
                )
                or resolve_disk_file_date(
                    str(item_fp) if item_fp else None,
                    base_dir=(
                        info.get("source_root")
                        if isinstance(info, dict) and info.get("source_root")
                        else self.base_dir
                    ),
                )
                or self.file_date
            )
            item_kw = str(
                f.get("keywords")
                or (info.get("keywords") if isinstance(info, dict) else "")
                or ""
            )
            seq_val = f.get("seq", seq)
            fallback = f"{stem}{ext}" if ext else stem
            meta = {
                "original": stem,
                "stem": stem,
                "keywords": item_kw,
                "extension": ext,
                "category": folder,
                "date": date,
                "seq": seq_val,
                "base_dir": self.base_dir,
                "filepath": item_fp,
            }
            return meta, fallback, key, folder, info

        key_str = str(f)
        stem, ext = os.path.splitext(os.path.basename(key_str))
        meta = {
            "original": stem,
            "stem": stem,
            "extension": ext,
            "category": self.category,
            "date": self.file_date,
            "seq": seq,
            "base_dir": self.base_dir,
        }
        return meta, key_str, key_str, self.category, None

    def _ensure_batch_cache(
        self,
    ) -> list[
        tuple[
            dict[str, Any],
            str,
            str,
            str,
            dict[str, Any] | None,
            str | None,
            str | None,
        ]
    ]:
        """Populate and return cached batch metadata, source paths, and identity sets."""
        if not self.files:
            if self._batch_cache_key is not None:
                self._batch_cache_key = None
                self._batch_items_cache = []
                self._batch_info_ids = set()
                self._batch_fps_norm = set()
                self._plan_sibling_cache.clear()
                self._plan_cache_id = None
            return []

        cache_key = (id(self.files), len(self.files), self.seq)
        if self._batch_cache_key == cache_key:
            return self._batch_items_cache

        cached_items: list[
            tuple[
                dict[str, Any],
                str,
                str,
                str,
                dict[str, Any] | None,
                str | None,
                str | None,
            ]
        ] = []
        batch_info_ids: set[int] = set()
        batch_fps_norm: set[str] = set()

        for idx, item in enumerate(self.files):
            file_seq = self.seq + idx
            meta, fallback, key, item_folder, item_info = self._extract_file_metadata(
                item, file_seq
            )
            item_fp_raw = meta.get("filepath")
            item_fp_str = str(item_fp_raw) if item_fp_raw else None
            item_fp_abs_norm = (
                os.path.normcase(os.path.abspath(item_fp_str)) if item_fp_str else None
            )
            if isinstance(item_info, dict):
                batch_info_ids.add(id(item_info))
                for src_k in ("filepath", "source_path"):
                    if item_info.get(src_k):
                        batch_fps_norm.add(
                            os.path.normcase(os.path.normpath(str(item_info[src_k])))
                        )
            if isinstance(item, dict):
                for src_k in ("filepath", "source_path"):
                    if item.get(src_k):
                        batch_fps_norm.add(
                            os.path.normcase(os.path.normpath(str(item[src_k])))
                        )
            if item_fp_str:
                batch_fps_norm.add(os.path.normcase(os.path.normpath(item_fp_str)))

            cached_items.append(
                (
                    meta,
                    fallback,
                    key,
                    item_folder,
                    item_info,
                    item_fp_str,
                    item_fp_abs_norm,
                )
            )

        self._batch_cache_key = cache_key
        self._batch_items_cache = cached_items
        self._batch_info_ids = batch_info_ids
        self._batch_fps_norm = batch_fps_norm
        self._plan_sibling_cache.clear()
        self._plan_cache_id = None
        return cached_items

    def _get_plan_siblings(self, folder: str) -> set[str]:
        """Lazily index non-batch sibling keys and target filenames for a plan folder."""
        if not self.plan:
            return set()
        plan_id = id(self.plan)
        if self._plan_cache_id != plan_id:
            self._plan_sibling_cache.clear()
            self._plan_cache_id = plan_id

        cached = self._plan_sibling_cache.get(folder)
        if cached is not None:
            return cached

        siblings: set[str] = set()
        folder_dict = resolve_plan_folder_dict(self.plan, folder, create=False)
        if isinstance(folder_dict, dict):
            batch_info_ids = self._batch_info_ids
            batch_fps_norm = self._batch_fps_norm
            for sib_key, sib_node in folder_dict.items():
                if isinstance(sib_node, dict):
                    if id(sib_node) in batch_info_ids:
                        continue
                    sib_fp = sib_node.get("filepath") or sib_node.get("source_path")
                    if (
                        sib_fp
                        and os.path.normcase(os.path.normpath(str(sib_fp)))
                        in batch_fps_norm
                    ):
                        continue
                    siblings.add(sib_key.lower())
                    sib_tf = sib_node.get("target_filename")
                    if sib_tf:
                        siblings.add(str(sib_tf).lower())
                else:
                    siblings.add(sib_key.lower())

        self._plan_sibling_cache[folder] = siblings
        return siblings

    def _get_disk_dir_entries(self, dest_dir: str) -> set[str]:
        """Lazily scan and cache lowercase filenames present in a destination directory."""
        norm_dir = os.path.normcase(os.path.normpath(dest_dir))
        cached = self._disk_dir_cache.get(norm_dir)
        if cached is not None:
            return cached

        entries: set[str] = set()
        try:
            with os.scandir(dest_dir) as it:
                for entry in it:
                    entries.add(entry.name.lower())
        except OSError:
            entries = set()
        self._disk_dir_cache[norm_dir] = entries
        return entries

    def _cancel_batch_refresh_timer(self) -> None:
        """Cancel any pending debounced batch preview refresh timer."""
        timer = self._batch_refresh_timer
        if timer is not None:
            timer.stop()
            self._batch_refresh_timer = None

    def get_batch_previews(self, pattern_str: str) -> list[str]:
        """Calculate sequential seq numbering and preview token substitution for each checked file."""
        cached_items = self._ensure_batch_cache()
        if not cached_items:
            return []
        from app.core.pattern_formatter import PatternTokenFormatter

        previews: list[str] = []
        for idx, (
            meta,
            fallback,
            _key,
            _folder,
            _info,
            item_fp,
            _item_fp_abs,
        ) in enumerate(cached_items):
            file_seq = self.seq + idx
            formatted = PatternTokenFormatter.format_pattern(
                pattern=pattern_str,
                metadata=meta,
                seq=file_seq,
                fallback_original=fallback,
                file_path=item_fp,
            )
            previews.append(formatted)
        return previews

    def get_batch_preview_entries(
        self, pattern_str: str, dest_override: str = ""
    ) -> list[dict[str, Any]]:
        """Return full source-to-target batch rename preview entries with collision flags."""
        cached_items = self._ensure_batch_cache()
        if not cached_items:
            return []
        from app.core.pattern_formatter import PatternTokenFormatter

        norm_dest = ""
        if dest_override:
            resolved_dest, dest_err = resolve_workspace_subfolder(
                dest_override, self.base_dir
            )
            if not dest_err and resolved_dest is not None:
                norm_dest = resolved_dest

        raw_entries: list[dict[str, Any]] = []
        entry_fp_abs_norms: list[str | None] = []

        for idx, (
            meta,
            fallback,
            key,
            item_folder,
            _item_info,
            item_fp_str,
            item_fp_abs_norm,
        ) in enumerate(cached_items):
            file_seq = self.seq + idx
            source_name = str(key or fallback)
            target_name = PatternTokenFormatter.format_pattern(
                pattern=pattern_str,
                metadata=meta,
                seq=file_seq,
                fallback_original=fallback,
                file_path=item_fp_str,
            )
            eff_folder = str(norm_dest if norm_dest else (item_folder or ""))
            norm_folder = (
                eff_folder
                if _is_absolute_path(eff_folder)
                else eff_folder.replace("\\", "/").strip("/")
            )

            raw_entries.append(
                {
                    "index": idx + 1,
                    "source_name": source_name,
                    "target_name": target_name,
                    "folder": eff_folder,
                    "norm_folder": norm_folder,
                    "filepath": item_fp_str,
                    "has_collision": False,
                    "collision_reason": None,
                }
            )
            entry_fp_abs_norms.append(item_fp_abs_norm)

        # 1. Detect intra-batch duplicates per destination folder
        counts_per_folder: dict[tuple[str, str], int] = {}
        for entry in raw_entries:
            bucket_key = (
                entry["norm_folder"].lower(),
                entry["target_name"].lower(),
            )
            counts_per_folder[bucket_key] = counts_per_folder.get(bucket_key, 0) + 1

        for entry in raw_entries:
            bucket_key = (
                entry["norm_folder"].lower(),
                entry["target_name"].lower(),
            )
            if counts_per_folder.get(bucket_key, 0) > 1:
                entry["has_collision"] = True
                entry["collision_reason"] = "duplicate"

        # 2. Detect collisions against existing non-batch plan siblings
        if self.plan:
            for entry in raw_entries:
                if entry["has_collision"]:
                    continue
                target_low = entry["target_name"].lower()
                if target_low in self._get_plan_siblings(entry["folder"]):
                    entry["has_collision"] = True
                    entry["collision_reason"] = "plan"

        # 3. Detect collisions against existing files on disk
        for idx, entry in enumerate(raw_entries):
            if entry["has_collision"]:
                continue
            eff_folder = entry["folder"]
            if not (self.base_dir or (eff_folder and _is_absolute_path(eff_folder))):
                continue
            if eff_folder and _is_absolute_path(eff_folder):
                dest_dir = eff_folder
            elif self.base_dir:
                dest_dir = (
                    os.path.join(self.base_dir, eff_folder)
                    if eff_folder
                    else self.base_dir
                )
            else:
                dest_dir = None
            if not dest_dir:
                continue

            target_name = entry["target_name"]
            if not target_name:
                continue
            dir_entries = self._get_disk_dir_entries(dest_dir)
            if target_name.lower() not in dir_entries:
                continue

            dest_file_path = os.path.normpath(os.path.join(dest_dir, target_name))
            if os.path.lexists(dest_file_path):
                is_same = False
                item_fp_str = entry["filepath"]
                item_fp_abs_norm = entry_fp_abs_norms[idx]
                dest_abs_norm = os.path.normcase(os.path.abspath(dest_file_path))
                if item_fp_abs_norm and dest_abs_norm == item_fp_abs_norm:
                    is_same = True
                elif item_fp_str and os.path.lexists(item_fp_str):
                    try:
                        is_same = os.path.samefile(dest_file_path, item_fp_str)
                    except OSError:
                        is_same = False
                if not is_same:
                    entry["has_collision"] = True
                    entry["collision_reason"] = "disk"

        return raw_entries

    def _refresh_batch_preview_list(
        self,
        pattern_str: str,
        dest_override: str = "",
        *,
        entries: list[dict[str, Any]] | None = None,
    ) -> None:
        """Populate the scrollable batch preview OptionList with all source-to-target pairs."""
        if not self.files:
            return
        try:
            preview_list = self.query_one("#batch-preview-list", OptionList)
        except (LookupError, RuntimeError):
            return
        if entries is None:
            entries = self.get_batch_preview_entries(
                pattern_str, dest_override=dest_override
            )
        collision_count = sum(1 for e in entries if e["has_collision"])
        with contextlib.suppress(Exception):
            lbl = self.query_one("#label-preview", Label)
            if collision_count > 0:
                lbl.update(
                    f"Batch Preview ({len(entries)} files • {collision_count} collision(s)):"
                )
            else:
                lbl.update(f"Batch Preview ({len(entries)} files):")
        options: list[Option] = []
        width = max(2, len(str(len(entries))))
        for entry in entries:
            idx_str = str(entry["index"]).rjust(width, "0")
            row_text = Text()
            row_text.append(f"{idx_str}. ", style="dim")
            row_text.append(str(entry["source_name"]))
            row_text.append(" → ", style="dim")
            if entry["has_collision"]:
                row_text.append(str(entry["target_name"]), style="bold yellow")
                row_text.append("  [COLLISION]", style="bold yellow")
            else:
                row_text.append(str(entry["target_name"]), style="bold")
            options.append(Option(row_text, id=f"batch-preview-{entry['index']}"))
        preview_list.set_options(options)

    def _evaluate_preview(self, pattern_str: str) -> str:
        """Evaluate formatted pattern string for live preview."""
        if self.files:
            previews = self.get_batch_previews(pattern_str)
            if not previews:
                return ""
            return ", ".join(previews)

        from app.core.pattern_formatter import PatternTokenFormatter

        source_stem = (
            self.current_name
            if self.is_folder
            else (self.original_name or self.current_name)
        )
        metadata = {
            "original": source_stem,
            "stem": source_stem,
            "keywords": self.keywords,
            "extension": self.extension,
            "category": self.category,
            "date": self.file_date,
            "seq": self.seq,
            "base_dir": self.base_dir,
        }
        fallback = f"{source_stem}{self.extension}" if self.extension else source_stem
        if self.is_folder and ("/" in pattern_str or "\\" in pattern_str):
            if _is_absolute_path(pattern_str):
                return pattern_str
            segments = [
                seg for seg in pattern_str.replace("\\", "/").split("/") if seg != ""
            ]
            rendered_segments: list[str] = []
            for seg in segments:
                if PatternTokenFormatter.parse_tokens(seg):
                    rendered_segments.append(
                        PatternTokenFormatter.format_pattern(
                            pattern=seg,
                            metadata=metadata,
                            seq=self.seq,
                            fallback_original=fallback,
                            file_path=None,
                        )
                    )
                else:
                    rendered_segments.append(seg)
            return "/".join(rendered_segments)

        return PatternTokenFormatter.format_pattern(
            pattern=pattern_str,
            metadata=metadata,
            seq=self.seq,
            fallback_original=fallback,
            file_path=None if self.is_folder else self.source_path,
        )

    def compose(self) -> ComposeResult:
        """Compose modal dialog children."""
        with ModalBox(classes="modal-box"):
            with Vertical(classes="modal-body"):
                yield Heading(
                    self.modal_title,
                    level=1,
                    classes="modal-title",
                    id="modal-title",
                )
                if self.files:
                    batch_exts: set[str] = set()
                    for item_meta, _, _, _, _, _, _ in self._ensure_batch_cache():
                        batch_exts.add(str(item_meta.get("extension") or "").lower())
                    non_empty_exts = {e for e in batch_exts if e}
                    if len(batch_exts) == 1 and len(non_empty_exts) == 1:
                        only_ext = next(iter(non_empty_exts))
                        batch_subtitle = (
                            f"Batch renaming {len(self.files)} files • "
                            f"Sequential index starts at {self.seq:02d} • "
                            f"Extension '{only_ext}' is locked"
                        )
                    else:
                        batch_subtitle = (
                            f"Batch renaming {len(self.files)} files • "
                            f"Sequential index starts at {self.seq:02d} • "
                            "Original extensions are locked"
                        )
                    yield Label(batch_subtitle, classes="modal-subtitle")
                elif not self.is_folder:
                    orig_full = (
                        f"{self.original_name}{self.extension}"
                        if self.original_name
                        else ""
                    )
                    if orig_full and self.original_name != self.current_name:
                        subtitle_txt = (
                            f"Original file: {orig_full} • Extension '{self.extension}' is locked"
                            if self.extension
                            else f"Original file: {orig_full}"
                        )
                        yield Label(subtitle_txt, classes="modal-subtitle")
                    elif self.extension:
                        yield Label(
                            f"Extension '{self.extension}' is locked",
                            classes="modal-subtitle",
                        )
                yield Label(
                    "Tokens: {date}, {year}, {month}, {day}, {category}, {stem}, {keywords}, {original}, {extension}, {seq}",
                    classes="token-help",
                )
                inp = Input(
                    value=self.current_name,
                    placeholder="Enter new name or pattern (e.g. {date}_{keywords})...",
                    id="input-name",
                )
                inp.tooltip = "Enter new file or folder name or pattern template"
                yield inp

                yield Heading(
                    "Optional Workspace Subfolder (relative):",
                    level=2,
                )
                dest_inp = Input(
                    value=self.destination_override,
                    placeholder="e.g. Financial/Payroll or Archive/2026...",
                    id="input-destination",
                )
                dest_inp.tooltip = (
                    "Enter optional relative subfolder inside current workspace "
                    "(use Ctrl+B to switch workspaces)"
                )
                yield dest_inp
                yield Label(
                    "Must stay inside current workspace. Use Ctrl+B to switch workspaces.",
                    id="label-workspace-hint",
                    classes="workspace-hint",
                )

                yield Label("", id="warning-collision", classes="modal-warning")

                if self.files:
                    yield Label(
                        f"Batch Preview ({len(self.files)} files):",
                        id="label-preview",
                        classes="modal-preview",
                    )
                    preview_list = OptionList(
                        id="batch-preview-list",
                        classes="batch-preview-list",
                    )
                    preview_list.tooltip = "Scrollable preview of all source-to-target filenames in this batch"
                    yield preview_list
                else:
                    yield Label(
                        f"Preview: {self._evaluate_preview(self.current_name)}",
                        id="label-preview",
                        classes="modal-preview",
                    )
            with Horizontal(classes="button-row"):
                if not self.is_folder:
                    btn_reset = Button(
                        "Reset to Original",
                        id="btn-reset-original",
                        variant="default",
                    )
                    btn_reset.tooltip = (
                        "Restore original source filename(s) and clear rename "
                        "suggestions [Alt+R]"
                    )
                    yield btn_reset
                btn_cancel = Button("Cancel", id="btn-cancel", variant="default")
                btn_cancel.tooltip = "Cancel rename action and close dialog"
                yield btn_cancel
                btn_confirm = Button("Rename", id="btn-confirm", variant="primary")
                btn_confirm.tooltip = "Confirm renaming action"
                yield btn_confirm

    def on_mount(self) -> None:
        """Focus input field on mount and emit screen reader announcement."""
        super().on_mount()
        self.query_one("#input-name", Input).focus()
        self.announce(
            f"Opened rename dialog for '{self.modal_title}'. Enter new name or pattern and press Enter or click Rename."
        )
        if self.files:
            self._refresh_batch_ui(
                self.current_name, dest_override=self.destination_override
            )
        else:
            self._check_collision_and_update_ui()

    def on_unmount(self) -> None:
        """Cancel pending debounce timers when modal unmounts."""
        self._cancel_batch_refresh_timer()
        super().on_unmount()

    def _validate_path_security(self, path_str: str) -> str | None:
        """Validate path string for directory traversal and illegal characters."""
        if not path_str:
            return None
        if "\x00" in path_str:
            return "Null bytes are not permitted in paths."
        segments = _PATH_SEGMENT_SPLIT_RE.split(path_str)
        if ".." in segments:
            return "Directory traversal ('..') segments are not permitted."
        return None

    def _refresh_batch_ui(
        self,
        pattern_str: str | None = None,
        dest_override: str | None = None,
    ) -> tuple[bool, str | None]:
        """Evaluate batch entries once and update both preview list and collision banner."""
        if pattern_str is None:
            try:
                name_val = self.query_one("#input-name", Input).value.strip()
            except (LookupError, RuntimeError):
                name_val = ""
        else:
            name_val = pattern_str.strip()

        if dest_override is None:
            try:
                dest_val = self.query_one("#input-destination", Input).value.strip()
            except (LookupError, RuntimeError):
                dest_val = ""
        else:
            dest_val = dest_override.strip()

        entries = self.get_batch_preview_entries(name_val, dest_override=dest_val)
        self._refresh_batch_preview_list(
            name_val, dest_override=dest_val, entries=entries
        )
        return self._check_collision_and_update_ui(batch_entries=entries)

    def _schedule_or_run_batch_refresh(
        self,
        *,
        pattern_str: str | None = None,
        dest_override: str | None = None,
    ) -> None:
        """Run unified batch refresh immediately for small batches or debounced for large batches."""
        self._cancel_batch_refresh_timer()
        if not self.files or len(self.files) <= _BATCH_PREVIEW_DEBOUNCE_THRESHOLD:
            self._refresh_batch_ui(pattern_str=pattern_str, dest_override=dest_override)
            return

        def _run_debounced() -> None:
            self._batch_refresh_timer = None
            if not self.is_attached:
                return
            self._refresh_batch_ui()

        self._batch_refresh_timer = self.set_timer(
            _BATCH_PREVIEW_DEBOUNCE_SECONDS, _run_debounced
        )

    def _check_collision_and_update_ui(
        self, *, batch_entries: list[dict[str, Any]] | None = None
    ) -> tuple[bool, str | None]:
        """Run live collision check and path validation across plan and filesystem.

        Returns (is_blocked, message).
        """
        try:
            name_inp = self.query_one("#input-name", Input)
            name_val = name_inp.value.strip()
        except Exception:
            return False, None

        try:
            dest_inp = self.query_one("#input-destination", Input)
            dest_val = dest_inp.value.strip()
        except Exception:
            dest_val = ""

        # Check directory traversal segments (..) and null bytes
        err = self._validate_path_security(name_val) or self._validate_path_security(
            dest_val
        )
        if err:
            msg = f"⚠️ Security Error: {err}"
            self._set_collision_warning(msg, is_error=True)
            if self._last_collision_state != msg:
                self.announce(msg)
                self._last_collision_state = msg
            return True, err

        # Check unrecognized brace tokens in pattern
        if name_val and "{" in name_val:
            from app.core.pattern_formatter import PatternTokenFormatter

            unknown_tokens = PatternTokenFormatter.find_unknown_tokens(name_val)
            if unknown_tokens:
                bad_list = ", ".join(unknown_tokens)
                msg = (
                    f"Unrecognized token(s): {bad_list}. "
                    "Use {date}, {year}, {month}, {day}, {category}, {stem}, "
                    "{keywords}, {original}, {extension}, or {seq}."
                )
                self._set_collision_warning(f"⚠️ Validation Error: {msg}", is_error=True)
                return True, msg

        # Check illegal characters and locked extensions in filename
        resolved_batch_entries: list[dict[str, Any]] = []
        formatted_name = ""
        if self.files:
            cached_items = self._ensure_batch_cache()
            if name_val:
                resolved_batch_entries = (
                    batch_entries
                    if batch_entries is not None
                    else self.get_batch_preview_entries(
                        name_val, dest_override=dest_val
                    )
                )
                for idx, entry in enumerate(resolved_batch_entries):
                    formatted_item = str(entry["target_name"])
                    if any(c in formatted_item for c in '<>:"/\\|?*\x00'):
                        msg = "Filename contains illegal filesystem characters."
                        self._set_collision_warning(
                            f"⚠️ Validation Error: {msg}", is_error=True
                        )
                        return True, msg
                    if idx < len(cached_items):
                        item_meta = cached_items[idx][0]
                        ext_err = _check_extension_modification(
                            name_val,
                            formatted_item,
                            str(item_meta.get("extension") or ""),
                            str(item_meta.get("original") or ""),
                        )
                        if ext_err:
                            self._set_collision_warning(
                                f"⚠️ Validation Error: {ext_err}", is_error=True
                            )
                            return True, ext_err
        else:
            formatted = self._evaluate_preview(name_val) if name_val else ""
            if (
                self.extension
                and formatted
                and not formatted.lower().endswith(self.extension.lower())
            ):
                formatted_name = f"{formatted}{self.extension}"
            else:
                formatted_name = formatted

            if not self.is_folder and formatted_name:
                if any(c in formatted_name for c in '<>:"/\\|?*\x00'):
                    msg = "Filename contains illegal filesystem characters."
                    self._set_collision_warning(
                        f"⚠️ Validation Error: {msg}", is_error=True
                    )
                    return True, msg
                ext_err = _check_extension_modification(
                    name_val,
                    formatted,
                    self.extension,
                    self.original_name or self.current_name,
                )
                if ext_err:
                    self._set_collision_warning(
                        f"⚠️ Validation Error: {ext_err}", is_error=True
                    )
                    return True, ext_err

        norm_dest_val = ""
        if dest_val:
            resolved_dest, dest_err = resolve_workspace_subfolder(
                dest_val, self.base_dir
            )
            if dest_err or resolved_dest is None:
                err_msg = dest_err or _WORKSPACE_BOUNDARY_ERROR
                self._set_collision_warning(
                    f"⚠️ Validation Error: {err_msg}", is_error=True
                )
                return True, err_msg
            norm_dest_val = resolved_dest

        collision_msg: str | None = None

        if self.is_folder:
            if not norm_dest_val and name_val:
                resolved_name, name_err = resolve_workspace_subfolder(
                    name_val, self.base_dir
                )
                if name_err or resolved_name is None:
                    err_msg = name_err or _WORKSPACE_BOUNDARY_ERROR
                    self._set_collision_warning(
                        f"⚠️ Validation Error: {err_msg}", is_error=True
                    )
                    return True, err_msg
                formatted_name = resolved_name
            raw_target = norm_dest_val if norm_dest_val else formatted_name
            if raw_target:
                resolved_raw, raw_err = resolve_workspace_subfolder(
                    raw_target, self.base_dir
                )
                if raw_err or resolved_raw is None:
                    err_msg = raw_err or _WORKSPACE_BOUNDARY_ERROR
                    self._set_collision_warning(
                        f"⚠️ Validation Error: {err_msg}", is_error=True
                    )
                    return True, err_msg
                raw_target = resolved_raw

            if raw_target:
                if norm_dest_val or "/" in raw_target or "\\" in raw_target:
                    target_folder = raw_target.replace("\\", "/").strip("/")
                elif (
                    "/" in self.category
                    and not _is_absolute_path(self.category)
                    and not (self.plan and self.category in self.plan)
                ):
                    parent_prefix = self.category.rsplit("/", 1)[0]
                    target_folder = f"{parent_prefix}/{raw_target}"
                else:
                    target_folder = raw_target
            else:
                target_folder = ""

            orig_folder = self.category or self.current_name
            if target_folder and target_folder != orig_folder:
                if (
                    self.plan
                    and resolve_plan_folder_dict(self.plan, target_folder, create=False)
                    is not None
                ):
                    collision_msg = (
                        f"Folder '{target_folder}' already exists in plan. "
                        "Confirming will merge folder contents safely."
                    )
                elif self.base_dir:
                    disk_path = os.path.join(self.base_dir, target_folder)
                    if os.path.isdir(disk_path):
                        collision_msg = (
                            f"Target folder '{target_folder}' exists on disk. "
                            "Contents will merge safely."
                        )
        elif self.files:
            if resolved_batch_entries:
                first_dup: dict[str, Any] | None = None
                first_plan: dict[str, Any] | None = None
                first_disk: dict[str, Any] | None = None
                for entry in resolved_batch_entries:
                    reason = entry.get("collision_reason")
                    if reason == "duplicate":
                        first_dup = entry
                        break
                    if reason == "plan" and first_plan is None:
                        first_plan = entry
                    elif reason == "disk" and first_disk is None:
                        first_disk = entry

                if first_dup is not None:
                    collision_msg = (
                        f"Collision detected: Multiple files resolve to duplicate name '{first_dup['target_name']}' "
                        f"in '{first_dup['folder'] or 'root'}'. Names will be disambiguated upon renaming."
                    )
                elif first_plan is not None:
                    collision_msg = (
                        f"Collision detected: '{first_plan['target_name']}' already exists in "
                        f"'{first_plan['folder'] or 'root'}'. Overwrite will be blocked (names disambiguated)."
                    )
                elif first_disk is not None:
                    collision_msg = (
                        f"Collision detected: File '{first_disk['target_name']}' exists on disk at destination. "
                        "Overwrite will be blocked (names disambiguated)."
                    )
        else:
            target_folder = norm_dest_val if norm_dest_val else self.category
            if formatted_name:
                if self.plan:
                    folder_dict = resolve_plan_folder_dict(
                        self.plan, target_folder, create=False
                    )
                    if isinstance(folder_dict, dict):
                        for sib_key, existing_node in folder_dict.items():
                            if isinstance(existing_node, dict):
                                sib_fp = existing_node.get(
                                    "filepath"
                                ) or existing_node.get("source_path")
                                if (
                                    sib_fp
                                    and self.source_path
                                    and os.path.normcase(os.path.normpath(str(sib_fp)))
                                    == os.path.normcase(
                                        os.path.normpath(str(self.source_path))
                                    )
                                ):
                                    continue
                                sib_tf = existing_node.get("target_filename")
                                if sib_key.lower() == formatted_name.lower() or (
                                    sib_tf
                                    and str(sib_tf).lower() == formatted_name.lower()
                                ):
                                    collision_msg = (
                                        f"Collision detected: '{formatted_name}' already exists in "
                                        f"'{target_folder or 'root'}'. Overwrite will be blocked (names disambiguated)."
                                    )
                                    break
                            elif sib_key.lower() == formatted_name.lower():
                                collision_msg = (
                                    f"Collision detected: '{formatted_name}' already exists in "
                                    f"'{target_folder or 'root'}'. Overwrite will be blocked (names disambiguated)."
                                )
                                break

                if not collision_msg and (
                    self.base_dir
                    or (target_folder and _is_absolute_path(target_folder))
                ):
                    if target_folder and _is_absolute_path(target_folder):
                        dest_file_path = os.path.normpath(
                            os.path.join(target_folder, formatted_name)
                        )
                    elif self.base_dir:
                        dest_file_path = os.path.normpath(
                            os.path.join(self.base_dir, target_folder, formatted_name)
                        )
                    else:
                        dest_file_path = None

                    if dest_file_path and os.path.lexists(dest_file_path):
                        is_same = False
                        if self.source_path and os.path.lexists(self.source_path):
                            try:
                                is_same = os.path.samefile(
                                    dest_file_path, self.source_path
                                )
                            except OSError:
                                is_same = os.path.normcase(
                                    os.path.abspath(dest_file_path)
                                ) == os.path.normcase(os.path.abspath(self.source_path))
                        if not is_same:
                            collision_msg = (
                                f"Collision detected: File '{formatted_name}' exists on disk at destination. "
                                "Overwrite will be blocked (names disambiguated)."
                            )

        if collision_msg:
            full_warn = f"⚠️ {collision_msg}"
            self._set_collision_warning(full_warn, is_error=False)
            if self._last_collision_state != full_warn:
                self.announce(full_warn)
                self._last_collision_state = full_warn
            return False, collision_msg
        else:
            self._set_collision_warning("", is_error=False)
            self._last_collision_state = None
            return False, None

    @on(Input.Changed, "#input-name")
    def on_input_changed(self, event: Input.Changed) -> None:
        """Update live preview and collision status on input value change."""
        if self.files:
            self._schedule_or_run_batch_refresh(pattern_str=event.value)
            return
        with contextlib.suppress(Exception):
            preview_str = self._evaluate_preview(event.value)
            lbl = self.query_one("#label-preview", Label)
            lbl.update(f"Preview: {preview_str}")
        self._check_collision_and_update_ui()

    @on(Input.Changed, "#input-destination")
    def on_destination_changed(self, event: Input.Changed) -> None:
        """Update collision status on destination path override change."""
        if self.files:
            self._schedule_or_run_batch_refresh(dest_override=event.value)
            return
        self._check_collision_and_update_ui()

    @on(Button.Pressed, "#btn-confirm")
    def action_confirm(self) -> None:
        """Confirm renaming action."""
        self._cancel_batch_refresh_timer()
        self._disk_dir_cache.clear()
        is_blocked, err = self._check_collision_and_update_ui()
        if is_blocked:
            self.announce(f"Cannot confirm rename: {err}")
            return

        val = self.query_one("#input-name", Input).value.strip()
        raw_dest_val = self.query_one("#input-destination", Input).value.strip()
        dest_val = ""
        if raw_dest_val:
            resolved_dest, dest_err = resolve_workspace_subfolder(
                raw_dest_val, self.base_dir
            )
            if dest_err or resolved_dest is None:
                self.announce(f"Cannot confirm rename: {dest_err}")
                return
            dest_val = resolved_dest

        if self.files:
            if not val and not dest_val:
                self.announce("Cancelled rename action.")
                self.dismiss(None)
                return

            cached_items = self._ensure_batch_cache()
            batch_previews = self.get_batch_previews(val)
            batch_items = []
            for idx, (
                _meta,
                fallback,
                key,
                folder,
                info,
                _fp,
                _fp_abs,
            ) in enumerate(cached_items):
                f = self.files[idx]
                formatted_name = (
                    batch_previews[idx] if idx < len(batch_previews) else fallback
                )
                target_folder = dest_val if dest_val else folder
                batch_items.append(
                    {
                        "file": f,
                        "key": key,
                        "old_name": key,
                        "new_name": formatted_name,
                        "folder": target_folder,
                        "old_folder": folder,
                        "info": info,
                    }
                )
            result = RenameResult(
                val,
                destination_override=dest_val if dest_val else None,
                batch_items=batch_items,
                is_batch=True,
            )
            dest_desc = f" with destination override '{dest_val}'" if dest_val else ""
            self.announce(
                f"Confirmed batch rename for {len(batch_items)} files{dest_desc}."
            )
            self.dismiss(result)
            return

        formatted = self._evaluate_preview(val) if val else ""
        if self.is_folder and formatted and _is_absolute_path(formatted):
            resolved_fld, fld_err = resolve_workspace_subfolder(
                formatted, self.base_dir
            )
            if fld_err or resolved_fld is None:
                self.announce(f"Cannot confirm rename: {fld_err}")
                return
            formatted = resolved_fld

        if formatted:
            result = RenameResult(
                formatted, destination_override=dest_val if dest_val else None
            )
            dest_desc = f" with destination override '{dest_val}'" if dest_val else ""
            self.announce(f"Confirmed rename to '{formatted}'{dest_desc}.")
            self.dismiss(result)
        else:
            self.announce("Cancelled rename action.")
            self.dismiss(None)

    @on(Button.Pressed, "#btn-reset-original")
    def action_reset_original(self) -> None:
        """Reset single or batch rename input to original source filename(s) and confirm revert."""
        if self.is_folder:
            return
        self._cancel_batch_refresh_timer()
        if self.files:
            cached_items = self._ensure_batch_cache()
            batch_items = []
            for idx, (
                _meta,
                fallback,
                key,
                folder,
                info,
                _fp,
                _fp_abs,
            ) in enumerate(cached_items):
                f = self.files[idx]
                batch_items.append(
                    {
                        "file": f,
                        "key": key,
                        "old_name": key,
                        "new_name": fallback,
                        "folder": folder,
                        "old_folder": folder,
                        "info": info,
                    }
                )
            with contextlib.suppress(Exception):
                self.query_one("#input-name", Input).value = "{original}"
                self.query_one("#input-destination", Input).value = ""
                self._refresh_batch_preview_list("{original}", dest_override="")
            result = RenameResult(
                "{original}",
                destination_override=None,
                batch_items=batch_items,
                is_batch=True,
                is_reset=True,
            )
            self.announce(
                f"Reset {len(batch_items)} filename(s) to original source names."
            )
            self.dismiss(result)
            return

        orig_stem = self.original_name or self.current_name
        if not orig_stem:
            return
        with contextlib.suppress(Exception):
            self.query_one("#input-name", Input).value = orig_stem
            self.query_one("#input-destination", Input).value = ""
            lbl = self.query_one("#label-preview", Label)
            lbl.update(f"Preview: {self._evaluate_preview(orig_stem)}")
        restored = f"{orig_stem}{self.extension}" if self.extension else orig_stem
        result = RenameResult(
            restored,
            destination_override=None,
            is_reset=True,
        )
        self.announce(f"Reset filename to original '{restored}'.")
        self.dismiss(result)

    @on(Button.Pressed, "#btn-cancel")
    def action_cancel(self) -> None:
        """Cancel renaming action."""
        self._cancel_batch_refresh_timer()
        self.announce("Cancelled rename action.")
        self.dismiss(None)


class NewFolderModal(
    _CollisionWarningMixin,
    _SubmittableModalMixin,
    ResponsiveModalScreen[str | None],
):
    """Modal dialog for creating a new folder node in the plan."""

    BINDINGS = [
        Binding("escape", "cancel", "Cancel dialog", show=True),
        Binding("question_mark", "open_help_overlay(True)", "Help", show=False),
        Binding("f1", "open_help_overlay(False)", "Help", show=False),
    ]

    MODAL_CSS = """
    .modal-warning {
        color: $warning;
        text-style: bold;
        margin-top: 1;
        margin-bottom: 1;
    }
    .modal-error {
        color: $error;
        text-style: bold;
        margin-top: 1;
        margin-bottom: 1;
    }
    .button-row {
        min-height: 3;
    }
    .button-row Button {
        margin-left: 1;
    }
    Button:focus, Input:focus {
        border: heavy $accent;
        text-style: bold;
    }
    """

    def compose(self) -> ComposeResult:
        """Compose modal dialog children."""
        with ModalBox(classes="modal-box"):
            with Vertical(classes="modal-body"):
                yield Heading(
                    "Create New Target Folder",
                    level=1,
                    classes="modal-title",
                    id="modal-title",
                )
                inp = Input(
                    placeholder="e.g. Financials, Financial/Audits, Contracts",
                    id="input-folder-name",
                )
                inp.tooltip = "Enter new target folder category name"
                yield inp
                yield Label("", id="warning-collision", classes="modal-warning")
            with Horizontal(classes="button-row"):
                btn_cancel = Button("Cancel", id="btn-cancel", variant="default")
                btn_cancel.tooltip = "Cancel folder creation and close dialog"
                yield btn_cancel
                btn_confirm = Button("Create", id="btn-confirm", variant="primary")
                btn_confirm.tooltip = "Confirm new folder category creation"
                yield btn_confirm

    def on_mount(self) -> None:
        """Focus input field on mount and emit screen reader announcement."""
        super().on_mount()
        self.query_one("#input-folder-name", Input).focus()
        self.announce("Opened create new target folder dialog.")

    @on(Input.Changed, "#input-folder-name")
    def on_input_changed(self, event: Input.Changed) -> None:
        """Validate folder path inline as user types."""
        val = event.value.strip()
        if not val:
            self._set_collision_warning("", is_error=False)
            return
        try:
            validate_target_path(val)
            self._set_collision_warning("", is_error=False)
        except ValueError as ve:
            self._set_collision_warning(f"⚠️ Validation Error: {ve}", is_error=True)

    @on(Button.Pressed, "#btn-confirm")
    def action_confirm(self) -> None:
        """Confirm folder creation action."""
        val = self.query_one("#input-folder-name", Input).value.strip()
        if not val:
            self.announce("Cancelled folder creation.")
            self.dismiss(None)
            return
        try:
            validate_target_path(val)
        except ValueError as ve:
            self._set_collision_warning(f"⚠️ Validation Error: {ve}", is_error=True)
            self.announce(f"Cannot create folder: {ve}")
            return
        clean_val = "/".join(
            p for p in val.replace("\\", "/").strip("/").split("/") if p
        )
        self.announce(f"Confirmed folder creation for '{clean_val}'.")
        self.dismiss(clean_val)

    @on(Button.Pressed, "#btn-cancel")
    def action_cancel(self) -> None:
        """Cancel folder creation action."""
        self.announce("Cancelled folder creation.")
        self.dismiss(None)


class ReassignModal(
    _CollisionWarningMixin,
    _SubmittableModalMixin,
    ResponsiveModalScreen[str | None],
):
    """Modal dialog for reassigning checked file nodes to a target category folder."""

    BINDINGS = [
        Binding("escape", "cancel", "Cancel dialog", show=True),
        Binding("question_mark", "open_help_overlay(True)", "Help", show=False),
        Binding("f1", "open_help_overlay(False)", "Help", show=False),
    ]

    MODAL_CSS = """
    .reassign-subtitle {
        color: $text-muted;
        margin-bottom: 1;
    }
    .modal-warning {
        width: 100%;
        height: auto;
        color: $warning;
        text-style: bold;
        margin-top: 1;
        margin-bottom: 1;
    }
    .modal-error {
        width: 100%;
        height: auto;
        color: $error;
        text-style: bold;
        margin-top: 1;
        margin-bottom: 1;
    }
    .rule-preview-card {
        border: round $primary-darken-1;
        background: $surface;
        padding: 1;
        margin-top: 1;
        height: auto;
    }
    .rule-header-row {
        width: 100%;
        height: auto;
        align: left middle;
    }
    #chk-learn-rule {
        width: 1fr;
        border: none;
        padding: 0;
        background: transparent;
    }
    .rule-priority-badge {
        color: $accent;
        background: $boost;
        text-style: bold;
        padding: 0 1;
        width: auto;
    }
    #input-learned-pattern.rule-disabled {
        opacity: 0.6;
    }
    .rule-tokens-preview {
        width: 100%;
        height: auto;
        color: $text;
        margin-top: 0;
    }
    .rule-tokens-warning {
        color: $warning;
        text-style: bold;
    }
    .rule-match-count {
        width: 100%;
        height: auto;
        color: $success;
        text-style: bold;
        margin-top: 0;
    }
    .rule-scope-note {
        width: 100%;
        height: auto;
        color: $text-muted;
        margin-top: 0;
    }
    .button-row {
        min-height: 3;
    }
    .button-row Button {
        margin-left: 1;
    }
    Button:focus, Input:focus, Select:focus, Checkbox:focus {
        border: heavy $accent;
        text-style: bold;
    }
    ReassignModal {
        .modal-box {
            width: 86;
            max-width: 96%;
        }
        &.compact .modal-box, &.narrow .modal-box {
            width: 96%;
            max-height: 96%;
        }
        &.compact .modal-title {
            margin-bottom: 0;
        }
        &.compact .reassign-subtitle,
        &.compact .rule-scope-note {
            display: none;
        }
        &.compact .modal-warning,
        &.compact .modal-error {
            margin-top: 0;
            margin-bottom: 0;
        }
        &.compact .rule-preview-card {
            margin-top: 0;
            padding: 0 1;
        }
        &.compact .button-row {
            margin-top: 0;
            min-height: 1;
        }
        &.compact .button-row Button {
            height: 1;
            min-height: 1;
            border: none;
            padding: 0 1;
        }
        &.narrow .button-row Button {
            min-width: 0;
            padding: 0 1;
        }
    }
    """

    def __init__(
        self,
        existing_folders: list[str],
        count: int = 1,
        plan: dict[str, Any] | None = None,
        base_dir: str | None = None,
        target_files: list[dict[str, Any]] | None = None,
        dest_dir: str | None = None,
        settings: Any = None,
    ):
        super().__init__()
        from app.core.scanner import discover_existing_folders

        disk_folders = discover_existing_folders(
            base_dir, dest_dir=dest_dir, settings=settings
        )
        merged: list[str] = []
        seen_lower: set[str] = set()
        for folder in list(existing_folders or []) + disk_folders:
            if not folder:
                continue
            key = folder.lower()
            if key not in seen_lower:
                seen_lower.add(key)
                merged.append(folder)
        self.existing_folders = merged
        self.count = count
        self.plan = plan
        self.base_dir = base_dir
        self.dest_dir = dest_dir
        self.settings = settings
        self.target_files = target_files or []
        self._last_collision_state: str | None = None

        raw_sources: list[str] = []
        display_sources: list[str] = []
        for fi in self.target_files:
            if isinstance(fi, dict):
                raw_fn = (
                    fi.get("source_path")
                    or fi.get("source")
                    or fi.get("filepath")
                    or fi.get("key")
                    or fi.get("target_filename")
                )
            else:
                raw_fn = str(fi) if fi else None
            if raw_fn:
                s_fn = str(raw_fn)
                raw_sources.append(s_fn)
                clean_s = s_fn.split("::", 1)[1] if "::" in s_fn else s_fn
                display_sources.append(os.path.basename(clean_s.replace("\\", "/")))

        self._source_filenames = display_sources
        (
            self._initial_learned_pattern,
            self._stripped_stopwords,
            self._is_generic_only,
        ) = derive_learned_pattern_for_files(raw_sources)
        self._default_learn_rule = bool(
            self._initial_learned_pattern and not self._is_generic_only
        )
        self._user_toggled_rule = False
        self._syncing_rule_checkbox = False
        self._syncing_target_controls = False

    def _collect_plan_filenames(self) -> list[str]:
        """Collect distinct source filenames across ``self.plan`` (or ``target_files`` fallback)."""
        collected: list[str] = []

        def _walk(node_dict: dict[str, Any]) -> None:
            for k, v in node_dict.items():
                if not isinstance(v, dict):
                    continue
                if v.get("__type__") == "file":
                    raw = (
                        v.get("source_path")
                        or v.get("source")
                        or v.get("filepath")
                        or v.get("target_filename")
                        or k
                    )
                    clean = str(raw).split("::", 1)[1] if "::" in str(raw) else str(raw)
                    base = os.path.basename(clean.replace("\\", "/"))
                    if base:
                        collected.append(base)
                else:
                    _walk(v)

        if isinstance(self.plan, dict) and self.plan:
            _walk(self.plan)
        if not collected and self._source_filenames:
            collected.extend(self._source_filenames)
        return collected

    def _resolve_current_target_value(self) -> str:
        """Read trimmed destination folder from manual input or dropdown select."""
        target = ""
        with contextlib.suppress(Exception):
            target = self.query_one("#input-target-folder", Input).value.strip()
        if not target:
            with contextlib.suppress(Exception):
                sel = self.query_one("#select-folder", Select)
                if sel.value != Select.NULL and sel.value:
                    target = str(sel.value).strip()
        return target

    def _update_rule_preview_ui(self) -> None:
        """Refresh rule toggle state, token preview chips, and live plan match count."""
        try:
            chk = self.query_one("#chk-learn-rule", Checkbox)
            pat_inp = self.query_one("#input-learned-pattern", Input)
            lbl_tokens = self.query_one("#lbl-rule-tokens", Label)
            lbl_matches = self.query_one("#lbl-rule-matches", Label)
        except Exception:
            return

        target = self._resolve_current_target_value()
        _resolved_target, target_err = (
            resolve_workspace_subfolder(target, self.base_dir) if target else ("", None)
        )
        is_external = bool(
            target and target_err is not None and _is_absolute_path(target)
        )
        pat_val = pat_inp.value.strip()

        self._syncing_rule_checkbox = True
        try:
            if is_external:
                chk.value = False
                chk.disabled = True
            else:
                chk.disabled = False
                if not self._user_toggled_rule:
                    chk.value = bool(self._default_learn_rule and pat_val)
        finally:
            self._syncing_rule_checkbox = False

        if chk.value:
            pat_inp.remove_class("rule-disabled")
        else:
            pat_inp.add_class("rule-disabled")

        if is_external:
            lbl_tokens.update(
                "Outside current workspace — use Ctrl+B to switch workspaces."
            )
            lbl_tokens.add_class("rule-tokens-warning")
            lbl_matches.update("Matches 0 files in current plan (blocked)")
            return

        if not pat_val:
            lbl_tokens.add_class("rule-tokens-warning")
            if self._is_generic_only and self._stripped_stopwords:
                stops_fmt = ", ".join(f"'{s}'" for s in self._stripped_stopwords[:3])
                lbl_tokens.update(
                    f"Generic stem {stops_fmt} stripped — rule learning disabled by default."
                )
            else:
                lbl_tokens.update(
                    "No generalized filename tokens — enter a pattern to save a rule."
                )
            lbl_matches.update("Matches 0 files in current plan (file move only)")
            return

        lbl_tokens.remove_class("rule-tokens-warning")
        tokens = [tok for tok in re.split(r"[_\-\s.]+", pat_val.lower().strip()) if tok]
        chips = " + ".join(f"[{tok}]" for tok in tokens) if tokens else f"[{pat_val}]"
        regex_expr = (
            "".join(f"(?=.*{re.escape(tok)})" for tok in tokens)
            if len(tokens) > 1
            else (re.escape(tokens[0]) if tokens else re.escape(pat_val))
        )
        lbl_tokens.update(f"Tokens: {chips}   Pattern: (?i){regex_expr}")

        candidates = self._collect_plan_filenames()
        matched_files = [
            fn for fn in candidates if matches_learned_rule_pattern(pat_val, fn)
        ]

        overridden_kw: list[str] = []
        if matched_files and self.settings is not None:
            scoped_cfg = resolve_scoped_settings(
                self.settings, self.base_dir, fallback_to_global=True
            )
            kw_rules = getattr(scoped_cfg, "KEYWORD_RULES", {}) or {}
            if isinstance(kw_rules, dict):
                for kw in kw_rules:
                    kw_s = str(kw).strip().lower()
                    if kw_s and any(kw_s in fn.lower() for fn in matched_files):
                        overridden_kw.append(str(kw))

        override_note = (
            f" • Overrides '{overridden_kw[0]}' keyword rule (priority 80)"
            if overridden_kw
            else ""
        )
        prefix = "Rule active:" if chk.value else "Rule off (move only):"
        lbl_matches.update(
            f"{prefix} Matches {len(matched_files)} file(s) in current plan{override_note}"
        )

    def compose(self) -> ComposeResult:
        """Compose modal dialog children."""
        with ModalBox(classes="modal-box"):
            with Vertical(classes="modal-body"):
                yield Heading(
                    f"Reassign {self.count} Selected File(s)",
                    level=1,
                    classes="modal-title",
                    id="modal-title",
                )
                if self._source_filenames:
                    if len(self._source_filenames) == 1:
                        src_desc = f"Source file: {self._source_filenames[0]}"
                    elif len(self._source_filenames) <= 2:
                        src_desc = "Source files: " + ", ".join(self._source_filenames)
                    else:
                        shown = ", ".join(self._source_filenames[:2])
                        src_desc = (
                            f"Source files: {shown} "
                            f"(+{len(self._source_filenames) - 2} more)"
                        )
                    yield Label(
                        src_desc,
                        id="lbl-reassign-source",
                        classes="reassign-subtitle",
                    )
                yield Heading("Select Existing Target Folder:", level=2)
                options = [(f, f) for f in sorted(self.existing_folders)]
                if options:
                    sel = Select(options, prompt="Choose folder...", id="select-folder")
                    sel.tooltip = (
                        "Choose an existing destination folder from workspace or plan"
                    )
                    yield sel
                yield Heading("Or Enter Workspace Subfolder (relative):", level=2)
                inp = Input(
                    placeholder="e.g. Clients/Acme or Financial/Payroll",
                    id="input-target-folder",
                )
                inp.tooltip = (
                    "Enter a relative subfolder within the active workspace "
                    "(use Ctrl+B to switch workspaces)"
                )
                yield inp
                yield Label("", id="warning-collision", classes="modal-warning")

                with Vertical(id="rule-preview-card", classes="rule-preview-card"):
                    with Horizontal(classes="rule-header-row"):
                        chk = Checkbox(
                            "Save as filename rule",
                            value=self._default_learn_rule,
                            id="chk-learn-rule",
                        )
                        chk.tooltip = (
                            "Toggle saving a priority-90 normalized filename rule"
                        )
                        yield chk
                        yield Label(
                            "PRIORITY: 90",
                            id="lbl-rule-priority",
                            classes="rule-priority-badge",
                        )
                    pat_inp = Input(
                        value=self._initial_learned_pattern,
                        placeholder="Enter generalized filename tokens (e.g. invoice acme)...",
                        id="input-learned-pattern",
                    )
                    pat_inp.tooltip = (
                        "Edit normalized filename tokens matched during future sorts"
                    )
                    yield pat_inp
                    yield Label(
                        "",
                        id="lbl-rule-tokens",
                        classes="rule-tokens-preview",
                        markup=False,
                    )
                    yield Label(
                        "",
                        id="lbl-rule-matches",
                        classes="rule-match-count",
                        markup=False,
                    )
                    yield Label(
                        "Evaluated on normalized filenames only (never document body text).",
                        id="lbl-rule-scope-note",
                        classes="rule-scope-note",
                    )
            with Horizontal(classes="button-row"):
                btn_cancel = Button("Cancel", id="btn-cancel", variant="default")
                btn_cancel.tooltip = "Cancel reassign dialog"
                yield btn_cancel
                btn_confirm = Button("Reassign", id="btn-confirm", variant="primary")
                btn_confirm.tooltip = "Confirm bulk reassignment"
                yield btn_confirm

    def on_mount(self) -> None:
        """Focus input field on mount and emit announcement."""
        super().on_mount()
        self.query_one("#input-target-folder", Input).focus()
        self.announce(f"Opened bulk reassign dialog for {self.count} items.")
        self._check_collision_and_update_ui()
        self._update_rule_preview_ui()

    def _check_collision_and_update_ui(self) -> tuple[bool, str | None]:
        """Run live collision check and path validation across plan and filesystem."""
        target = self._resolve_current_target_value()

        if not target:
            self._set_collision_warning("", is_error=False)
            self._last_collision_state = None
            return False, None

        if "\x00" in target:
            msg = "Null bytes are not permitted in paths."
            self._set_collision_warning(f"⚠️ Security Error: {msg}", is_error=True)
            return True, msg

        segments = _PATH_SEGMENT_SPLIT_RE.split(target)
        if ".." in segments:
            msg = "Directory traversal ('..') segments are not permitted."
            self._set_collision_warning(f"⚠️ Security Error: {msg}", is_error=True)
            if self._last_collision_state != msg:
                self.announce(f"⚠️ Security Error: {msg}")
                self._last_collision_state = msg
            return True, msg

        resolved_target, target_err = resolve_workspace_subfolder(target, self.base_dir)
        if target_err or resolved_target is None:
            err_msg = target_err or _WORKSPACE_BOUNDARY_ERROR
            self._set_collision_warning(f"⚠️ Validation Error: {err_msg}", is_error=True)
            if self._last_collision_state != err_msg:
                self.announce(f"⚠️ Validation Error: {err_msg}")
                self._last_collision_state = err_msg
            return True, err_msg
        target = resolved_target

        # Check collision across staging plan and filesystem
        collisions = []
        resolved_target_dict = (
            resolve_plan_folder_dict(self.plan, target, create=False)
            if self.plan
            else None
        )
        target_dict = (
            resolved_target_dict if isinstance(resolved_target_dict, dict) else {}
        )

        for fi in self.target_files:
            fn = (
                fi.get("target_filename")
                or fi.get("key")
                or (
                    os.path.basename(str(fi["source_path"]))
                    if fi.get("source_path")
                    else None
                )
                or (
                    os.path.basename(str(fi["filepath"]))
                    if fi.get("filepath")
                    else None
                )
            )
            src_fp = fi.get("filepath")
            if not fn:
                continue

            if fn in target_dict:
                existing_item = target_dict[fn]
                if (
                    isinstance(existing_item, dict)
                    and existing_item is not fi
                    and existing_item.get("filepath") != src_fp
                ):
                    collisions.append(fn)
            elif self.base_dir or _is_absolute_path(target):
                if _is_absolute_path(target):
                    dst_disk = os.path.normpath(os.path.join(target, fn))
                elif self.base_dir:
                    dst_disk = os.path.normpath(os.path.join(self.base_dir, target, fn))
                else:
                    dst_disk = None

                if dst_disk and os.path.lexists(dst_disk):
                    is_same = False
                    if src_fp and os.path.lexists(src_fp):
                        try:
                            is_same = os.path.samefile(dst_disk, src_fp)
                        except OSError:
                            is_same = os.path.normcase(
                                os.path.abspath(dst_disk)
                            ) == os.path.normcase(os.path.abspath(src_fp))
                    if not is_same:
                        collisions.append(fn)

        if collisions:
            preview_files = ", ".join(f"'{c}'" for c in collisions[:3])
            more = f" and {len(collisions) - 3} more" if len(collisions) > 3 else ""
            warn_msg = (
                f"Collision detected: File(s) {preview_files}{more} already exist in '{target}'. "
                "Accidental overwrites blocked (will disambiguate)."
            )
            full_warn = f"⚠️ {warn_msg}"
            self._set_collision_warning(full_warn, is_error=False)
            if self._last_collision_state != full_warn:
                self.announce(full_warn)
                self._last_collision_state = full_warn
            return False, warn_msg
        else:
            self._set_collision_warning("", is_error=False)
            self._last_collision_state = None
            return False, None

    @on(Input.Changed, "#input-target-folder")
    def on_input_changed(self, event: Input.Changed) -> None:
        """Update collision status and rule preview on manual target folder input change."""
        if self._syncing_target_controls:
            return
        if event.value.strip():
            self._syncing_target_controls = True
            try:
                with contextlib.suppress(NoMatches):
                    sel = self.query_one("#select-folder", Select)
                    if sel.value != Select.NULL:
                        sel.value = Select.NULL
            finally:
                self._syncing_target_controls = False
        self._check_collision_and_update_ui()
        self._update_rule_preview_ui()

    @on(Select.Changed, "#select-folder")
    def on_select_changed(self, event: Select.Changed) -> None:
        """Update collision status and rule preview on select folder change."""
        if self._syncing_target_controls:
            return
        if (
            event.value != Select.NULL
            and event.value is not None
            and str(event.value).strip()
        ):
            self._syncing_target_controls = True
            try:
                with contextlib.suppress(NoMatches):
                    inp = self.query_one("#input-target-folder", Input)
                    if inp.value:
                        inp.value = ""
            finally:
                self._syncing_target_controls = False
        self._check_collision_and_update_ui()
        self._update_rule_preview_ui()

    @on(Input.Changed, "#input-learned-pattern")
    def on_learned_pattern_changed(self, event: Input.Changed) -> None:
        """Refresh live token chips and plan match count when learned pattern is edited."""
        self._update_rule_preview_ui()

    @on(Checkbox.Changed, "#chk-learn-rule")
    def on_learn_rule_toggled(self, event: Checkbox.Changed) -> None:
        """Record explicit user opt-in/opt-out decision for saving filename rule."""
        if not self._syncing_rule_checkbox:
            self._user_toggled_rule = True
        self._update_rule_preview_ui()

    @on(Button.Pressed, "#btn-confirm")
    def action_confirm(self) -> None:
        """Confirm reassign action."""
        is_blocked, err = self._check_collision_and_update_ui()
        if is_blocked:
            self.announce(f"Cannot confirm reassignment: {err}")
            return

        val = self._resolve_current_target_value()
        if not val:
            msg = "Please select or enter a destination folder."
            self._set_collision_warning(f"⚠️ Validation Error: {msg}", is_error=True)
            self.announce(f"Cannot confirm reassignment: {msg}")
            return

        resolved_val, val_err = resolve_workspace_subfolder(val, self.base_dir)
        if val_err or resolved_val is None:
            self.announce(f"Cannot confirm reassignment: {val_err}")
            return
        val = resolved_val

        learn_checked = False
        learned_pat: str | None = None
        with contextlib.suppress(Exception):
            chk = self.query_one("#chk-learn-rule", Checkbox)
            pat_inp = self.query_one("#input-learned-pattern", Input)
            raw_pat = re.sub(r"[_\-\s.]+", " ", pat_inp.value.strip().lower()).strip()
            if chk.value and raw_pat and not _is_absolute_path(val):
                learn_checked = True
                learned_pat = raw_pat

        self.announce(f"Reassigning to target folder '{val}'.")
        self.dismiss(
            ReassignResult(
                val,
                learn_rule=learn_checked,
                learned_pattern=learned_pat,
            )
        )

    @on(Button.Pressed, "#btn-cancel")
    def action_cancel(self) -> None:
        """Cancel reassign action."""
        self.announce("Cancelled bulk reassign.")
        self.dismiss(None)


class DirectorySelectModal(
    _SubmittableModalMixin,
    ResponsiveModalScreen[str | list[str] | None],
):
    """Modal dialog for choosing target base directory or presets."""

    BINDINGS = [
        Binding("escape", "cancel", "Cancel dialog", show=True),
        Binding("question_mark", "open_help_overlay(True)", "Help", show=False),
        Binding("f1", "open_help_overlay(False)", "Help", show=False),
    ]

    MODAL_CSS = """
    .error-banner {
        color: $error;
        text-style: bold;
    }
    .preset-row {
        width: 100%;
        layout: grid;
        grid-size: 3;
        grid-gutter: 0 1;
        margin-top: 1;
        margin-bottom: 1;
        height: auto;
        min-height: 3;
    }
    .preset-row Button {
        width: 100%;
        min-width: 0;
    }
    .configured-scopes-list {
        width: 100%;
        height: auto;
        max-height: 6;
        margin-top: 0;
        margin-bottom: 1;
        border: solid $primary;
    }
    .sources-list {
        margin-top: 1;
        margin-bottom: 1;
        color: $text;
        border: solid $primary;
        padding: 0 1;
    }
    .sources-rows-container {
        width: 100%;
        height: auto;
        margin-top: 1;
        margin-bottom: 1;
        border: solid $primary;
        padding: 0 1;
    }
    .source-item-row {
        width: 100%;
        height: auto;
        min-height: 1;
        align-vertical: middle;
    }
    .source-item-path {
        width: 1fr;
        height: auto;
        content-align: left middle;
    }
    .btn-remove-source {
        width: auto;
        min-width: 10;
        height: 1;
        min-height: 1;
        border: none;
        margin-left: 1;
    }
    .source-actions-row {
        width: 100%;
        layout: grid;
        grid-size: 2;
        grid-gutter: 0 1;
        margin-bottom: 1;
        height: auto;
        min-height: 3;
    }
    .source-actions-row Button {
        width: 100%;
        min-width: 0;
    }
    .button-row {
        layout: grid;
        grid-size: 3;
        grid-gutter: 0 1;
        min-height: 3;
    }
    .button-row Button {
        width: 100%;
        min-width: 0;
    }
    Button:focus, Input:focus, OptionList:focus {
        border: heavy $accent;
        text-style: bold;
    }
    .btn-remove-source:focus {
        height: 1;
        min-height: 1;
        border: none;
        background: $accent;
        color: $text;
        text-style: bold reverse;
    }
    DirectorySelectModal {
        &.compact .preset-row {
            margin-top: 0;
            margin-bottom: 0;
            min-height: 1;
        }
        &.compact .configured-scopes-list {
            max-height: 4;
            margin-bottom: 0;
        }
        &.compact .preset-row Button,
        &.compact .source-actions-row Button {
            height: 1;
            min-height: 1;
            border: none;
        }
        &.compact .sources-list,
        &.compact .sources-rows-container {
            margin-top: 0;
            margin-bottom: 0;
        }
        &.compact .source-actions-row {
            margin-bottom: 0;
            min-height: 1;
        }
        &.compact .button-row {
            grid-size: 3;
        }
        &.narrow .preset-row {
            grid-size: 2;
        }
        &.narrow .button-row {
            grid-size: 2;
        }
    }
    """

    def __init__(
        self,
        current_dir: str = "",
        source_dirs: list[str] | None = None,
        settings: Any = None,
        multi_select: bool = True,
    ):
        """Initialize directory selection modal.

        Args:
            current_dir: Current active directory to pre-populate.
            source_dirs: Optional list of active workspace roots.
            settings: Optional AppSettings instance for validation and saved scopes.
            multi_select: When False, hides multi-root controls and always dismisses
                with a single directory path ``str`` or ``None``.
        """
        super().__init__()
        self.current_dir = current_dir
        self.settings = settings
        self.multi_select: bool = bool(multi_select)
        self._source_row_seq: int = 0
        self._pending_demo_paths: set[str] = set()
        self._configured_scopes: list[str] = (
            sorted((getattr(settings, "FOLDER_RULE_SCOPES", {}) or {}).keys())
            if settings is not None
            else []
        )
        if source_dirs:
            self.selected_sources: list[str] = []
            for raw_dir in source_dirs:
                if raw_dir:
                    norm_dir = os.path.abspath(os.path.expanduser(str(raw_dir)))
                    if norm_dir not in self.selected_sources:
                        self.selected_sources.append(norm_dir)
        elif current_dir:
            self.selected_sources = [
                os.path.abspath(os.path.expanduser(str(current_dir)))
            ]
        else:
            self.selected_sources = []
        if not self.multi_select and len(self.selected_sources) > 1:
            self.selected_sources = [self.selected_sources[0]]
        self._initial_sources_untouched: bool = True

    @staticmethod
    def _validate_directory_path(path_str: str, settings: Any = None) -> str | None:
        """Validate existence, directory type, read access, and ScanFilter safety guards.

        Returns error message string if invalid, or None if valid.
        """
        if not path_str or not path_str.strip():
            return "Directory path cannot be empty."

        clean_path = path_str.strip()
        expanded = os.path.abspath(os.path.expanduser(clean_path))

        try:
            if not os.path.exists(expanded):
                return f"Target directory does not exist: {clean_path}"

            if not os.path.isdir(expanded):
                return f"Path is not a directory: {clean_path}"

            if not os.access(expanded, os.R_OK):
                return f"Permission denied for directory: {clean_path}"
        except Exception as exc:
            return f"Invalid directory path: {exc}"

        from app.config import AppSettings
        from app.core.scanner import ScanFilter

        eff_settings = (
            settings
            if settings is not None
            else getattr(AppSettings, "_instance", None)
        )
        parent_dir = os.path.dirname(expanded) or expanded
        scan_filter = ScanFilter.from_settings(
            settings=eff_settings,
            base_dir=parent_dir,
        )
        if scan_filter.is_quarantine(expanded, base_dir=parent_dir):
            return (
                f"Protected path cannot be scanned: {clean_path} "
                "(quarantine directory excluded by safety policy)"
            )
        bundle_reason = scan_filter._bundle_exclusion_reason(
            expanded, base_dir=parent_dir
        )
        if bundle_reason == "app_bundle":
            return (
                f"Protected path cannot be scanned: {clean_path} "
                "(.app bundle excluded by safety policy)"
            )
        if bundle_reason == "package_bundle":
            return (
                f"Protected path cannot be scanned: {clean_path} "
                "(macOS document package excluded by safety policy)"
            )
        if scan_filter.is_project_dir(expanded, base_dir=parent_dir):
            return (
                f"Code repository cannot be scanned: {clean_path} "
                "(protected by PROTECT_PROJECT_DIRS; disable Protect Code Repositories "
                "in Settings [Ctrl+O] to override)"
            )
        if scan_filter.is_protected(expanded, base_dir=parent_dir):
            return (
                f"Protected path cannot be scanned: {clean_path} "
                "(excluded by PROTECTED_PATHS safety policy)"
            )

        return None

    def _show_error(self, message: str) -> None:
        """Display inline error banner, announce message, and focus input."""
        try:
            lbl = self.query_one("#lbl-error", Static)
            lbl.update(message)
        except Exception:
            pass
        self.announce(message, priority="assertive")
        try:
            self.query_one("#input-dir", Input).focus()
        except Exception:
            pass

    @on(Input.Changed, "#input-dir")
    def on_input_changed(self, event: Input.Changed) -> None:
        """Clear error banner when user changes input text."""
        try:
            lbl = self.query_one("#lbl-error", Static)
            lbl.update("")
        except Exception:
            pass

    def _should_replace_selection(self) -> bool:
        """Return True when a direct folder choice should replace staged sources."""
        return (not self.multi_select) or self._initial_sources_untouched

    def _apply_source_path(self, abs_path: str, *, is_demo: bool = False) -> bool:
        """Replace or append a validated path in selected_sources.

        Returns True when an existing selection was replaced by ``abs_path``.
        """
        if self._should_replace_selection():
            replaced = bool(self.selected_sources) and self.selected_sources != [
                abs_path
            ]
            self.selected_sources = [abs_path]
            if is_demo:
                self._pending_demo_paths = {abs_path}
            else:
                self._pending_demo_paths.clear()
            return replaced

        if abs_path not in self.selected_sources:
            self.selected_sources.append(abs_path)
        if is_demo:
            self._pending_demo_paths.add(abs_path)
        return False

    def _format_sources_heading(self) -> str:
        if not self.multi_select:
            return "Selected Destination:"
        count = len(self.selected_sources)
        if count == 0:
            return "Selected Sources:"
        noun = "root" if count == 1 else "roots"
        if self._initial_sources_untouched:
            return f"Selected Sources: ({count} {noun}; pick replaces)"
        return f"Selected Sources: ({count} {noun} staged)"

    def _format_presets_heading(self) -> str:
        if not self.multi_select:
            return "Quick Presets (sets destination):"
        if self._initial_sources_untouched:
            return "Quick Presets (replaces selection):"
        return "Quick Presets (stages selection):"

    def _format_scopes_heading(self) -> str:
        if not self.multi_select:
            return "Configured Folder Scopes (sets destination):"
        if self._initial_sources_untouched:
            return "Configured Folder Scopes (replaces selection):"
        return "Configured Folder Scopes (stages selection):"

    def _format_confirm_label(self) -> str:
        if not self.multi_select:
            return "Select"
        count = len(self.selected_sources)
        if count > 1:
            return f"Select ({count} Folders)"
        return "Select"

    def _build_source_row_widget(self, idx: int, src: str) -> Horizontal:
        row_id = self._source_row_seq
        self._source_row_seq += 1
        path_lbl = Static(
            f"{idx + 1:02d}  {src}",
            classes="source-item-path",
            markup=False,
        )
        btn_rm = Button(
            "Remove",
            id=f"btn-remove-source-{row_id}",
            classes="btn-remove-source",
            variant="default",
        )
        btn_rm.tooltip = f"Remove source directory {src}"
        setattr(btn_rm, "_source_path", src)
        return Horizontal(path_lbl, btn_rm, classes="source-item-row")

    def compose(self) -> ComposeResult:
        """Compose modal dialog children."""
        title_text = (
            "Select Target Directory"
            if self.multi_select
            else "Select Destination Directory"
        )
        input_placeholder = (
            "Enter absolute directory path..."
            if self.multi_select
            else "Enter destination directory path..."
        )
        input_tooltip = (
            "Enter absolute target directory path to scan"
            if self.multi_select
            else "Enter destination directory path"
        )
        with ModalBox(classes="modal-box"):
            with Vertical(classes="modal-body"):
                yield Heading(
                    title_text,
                    level=1,
                    classes="modal-title",
                    id="modal-title",
                )
                inp = Input(
                    value="",
                    placeholder=input_placeholder,
                    id="input-dir",
                )
                inp.tooltip = input_tooltip
                yield inp
                yield Static("", id="lbl-error", classes="error-banner")
                yield Label(self._format_sources_heading(), id="lbl-sources")
                empty_list = Static(
                    self._format_sources_display(),
                    id="static-sources-list",
                    classes="sources-list",
                    markup=False,
                )
                empty_list.display = (
                    True if not self.multi_select else len(self.selected_sources) == 0
                )
                yield empty_list
                if self.multi_select:
                    rows_container = Vertical(
                        *[
                            self._build_source_row_widget(idx, src)
                            for idx, src in enumerate(self.selected_sources)
                        ],
                        id="sources-rows-container",
                        classes="sources-rows-container",
                    )
                    rows_container.display = len(self.selected_sources) > 0
                    yield rows_container
                    with Horizontal(classes="source-actions-row"):
                        btn_add = Button(
                            "Add Path", id="btn-add-dir", variant="default"
                        )
                        btn_add.tooltip = "Add current path to multi-root source list"
                        yield btn_add
                        btn_clear = Button(
                            "Clear Sources", id="btn-clear-sources", variant="default"
                        )
                        btn_clear.tooltip = "Clear staged multi-root source directories"
                        yield btn_clear
                yield Label(self._format_presets_heading(), id="lbl-presets")
                with Horizontal(classes="preset-row"):
                    p_demo = Button(
                        "Demo Workspace", id="preset-demo", variant="default"
                    )
                    p_demo.tooltip = (
                        "Select sandbox demo workspace quick preset"
                        if self.multi_select
                        else "Set sandbox demo workspace as destination"
                    )
                    yield p_demo
                    p_dl = Button("Downloads", id="preset-downloads", variant="default")
                    p_dl.tooltip = (
                        "Select user Downloads folder quick preset"
                        if self.multi_select
                        else "Set user Downloads folder as destination"
                    )
                    yield p_dl
                    p_docs = Button(
                        "Documents", id="preset-documents", variant="default"
                    )
                    p_docs.tooltip = (
                        "Select user Documents folder quick preset"
                        if self.multi_select
                        else "Set user Documents folder as destination"
                    )
                    yield p_docs
                if self._configured_scopes:
                    yield Label(
                        self._format_scopes_heading(),
                        id="lbl-configured-scopes",
                    )
                    scope_list = OptionList(
                        *[
                            Option(
                                Text(scope_path),
                                id=f"configured-scope-{idx}",
                            )
                            for idx, scope_path in enumerate(self._configured_scopes)
                        ],
                        id="configured-scopes-list",
                        classes="configured-scopes-list",
                    )
                    scope_list.tooltip = (
                        "Select a previously configured folder scope for scanning"
                        if self.multi_select
                        else "Select a previously configured folder scope as destination"
                    )
                    yield scope_list
            with Horizontal(classes="button-row"):
                btn_browse = Button("Native Browse", id="btn-browse", variant="default")
                btn_browse.tooltip = "Launch native OS directory browser dialog"
                yield btn_browse
                btn_cancel = Button("Cancel", id="btn-cancel", variant="default")
                btn_cancel.tooltip = "Cancel directory selection and close dialog"
                yield btn_cancel
                btn_confirm = Button(
                    self._format_confirm_label(), id="btn-confirm", variant="primary"
                )
                btn_confirm.tooltip = (
                    "Confirm directory selection"
                    if self.multi_select
                    else "Confirm destination directory"
                )
                yield btn_confirm

    def _format_sources_display(self) -> str:
        if not self.selected_sources:
            return (
                "(No source directories selected)"
                if self.multi_select
                else "(No destination directory selected)"
            )
        if not self.multi_select:
            return self.selected_sources[0]
        return "\n".join(f"• {d}" for d in self.selected_sources)

    def _update_sources_widget(self) -> None:
        with contextlib.suppress(Exception):
            lbl_src = self.query_one("#lbl-sources", Label)
            lbl_src.update(self._format_sources_heading())
        with contextlib.suppress(Exception):
            lbl_presets = self.query_one("#lbl-presets", Label)
            lbl_presets.update(self._format_presets_heading())
        with contextlib.suppress(Exception):
            lbl_scopes = self.query_one("#lbl-configured-scopes", Label)
            lbl_scopes.update(self._format_scopes_heading())
        with contextlib.suppress(Exception):
            st = self.query_one("#static-sources-list", Static)
            st.update(self._format_sources_display())
            st.display = (
                True if not self.multi_select else len(self.selected_sources) == 0
            )
        if self.multi_select:
            with contextlib.suppress(Exception):
                rows_box = self.query_one("#sources-rows-container", Vertical)
                rows_box.remove_children()
                if self.selected_sources:
                    rows_box.display = True
                    for idx, src in enumerate(self.selected_sources):
                        rows_box.mount(self._build_source_row_widget(idx, src))
                else:
                    rows_box.display = False
        with contextlib.suppress(Exception):
            btn_confirm = self.query_one("#btn-confirm", Button)
            btn_confirm.label = self._format_confirm_label()

    def _clear_input_dir(self) -> None:
        with contextlib.suppress(Exception):
            self.query_one("#input-dir", Input).value = ""

    def _stage_source_path(
        self, abs_path: str, announcement_label: str, *, is_demo: bool = False
    ) -> None:
        replaced = self._apply_source_path(abs_path, is_demo=is_demo)
        self._clear_input_dir()
        self._update_sources_widget()
        with contextlib.suppress(Exception):
            self.query_one("#lbl-error", Static).update("")
        if not self.multi_select:
            self.announce(f"Selected destination {announcement_label}: {abs_path}")
        elif replaced:
            self.announce(f"Replaced selection with {announcement_label}: {abs_path}")
        else:
            self.announce(f"Staged {announcement_label}: {abs_path}")

    def on_mount(self) -> None:
        """Focus input field on mount and emit screen reader announcement."""
        super().on_mount()
        try:
            self.query_one("#input-dir", Input).focus()
        except Exception:
            return
        if self.multi_select:
            self.announce("Opened target directory selection dialog.")
        else:
            self.announce("Opened destination directory selection dialog.")

    @on(Button.Pressed, ".btn-remove-source")
    def on_remove_source_pressed(self, event: Button.Pressed) -> None:
        """Remove an individual staged root from selected_sources."""
        event.stop()
        if not self.multi_select:
            return
        target_src = getattr(event.button, "_source_path", None)
        if not target_src or target_src not in self.selected_sources:
            return
        self._initial_sources_untouched = False
        self.selected_sources = [s for s in self.selected_sources if s != target_src]
        self._pending_demo_paths.discard(target_src)
        with contextlib.suppress(Exception):
            inp = self.query_one("#input-dir", Input)
            raw_val = inp.value.strip()
            if raw_val and os.path.abspath(os.path.expanduser(raw_val)) == target_src:
                inp.value = ""
        self._update_sources_widget()
        self.announce(f"Removed source directory: {target_src}")

    @on(Button.Pressed, "#btn-add-dir")
    def action_add_dir(self) -> None:
        """Add input directory path to selected source list and clear #input-dir."""
        if not self.multi_select:
            return
        val = self.query_one("#input-dir", Input).value.strip()
        if not val:
            return
        err = self._validate_directory_path(val, settings=self.settings)
        if err:
            self._show_error(err)
            return

        abs_p = os.path.abspath(os.path.expanduser(val))
        self._initial_sources_untouched = False
        if abs_p not in self.selected_sources:
            self.selected_sources.append(abs_p)
            self.announce(f"Added directory path: {abs_p}")
        self._clear_input_dir()
        self._update_sources_widget()
        with contextlib.suppress(Exception):
            self.query_one("#lbl-error", Static).update("")

    @on(Button.Pressed, "#btn-clear-sources")
    def action_clear_sources(self) -> None:
        """Clear staged source directories and clear #input-dir."""
        if not self.multi_select:
            return
        self._initial_sources_untouched = False
        self.selected_sources.clear()
        self._pending_demo_paths.clear()
        self._clear_input_dir()
        self._update_sources_widget()
        with contextlib.suppress(Exception):
            self.query_one("#lbl-error", Static).update("")
        self.announce("Cleared selected source directories.")

    @on(Button.Pressed, "#preset-demo")
    def action_demo(self) -> None:
        """Stage app-dir demo workspace preset in memory without writing to disk."""
        from app.demo import get_demo_workspace_dir

        path = str(get_demo_workspace_dir())
        if os.path.exists(path):
            err = self._validate_directory_path(path, settings=self.settings)
            if err:
                self._show_error(err)
                return
        self._stage_source_path(path, "demo workspace preset", is_demo=True)

    @on(Button.Pressed, "#preset-downloads")
    def action_downloads(self) -> None:
        """Stage user Downloads directory preset without auto-dismissing."""
        path = os.path.abspath(os.path.expanduser("~/Downloads"))
        err = self._validate_directory_path(path, settings=self.settings)
        if err:
            self._show_error(err)
            return
        self._stage_source_path(path, "Downloads preset")

    @on(Button.Pressed, "#preset-documents")
    def action_documents(self) -> None:
        """Stage user Documents directory preset without auto-dismissing."""
        path = os.path.abspath(os.path.expanduser("~/Documents"))
        err = self._validate_directory_path(path, settings=self.settings)
        if err:
            self._show_error(err)
            return
        self._stage_source_path(path, "Documents preset")

    @on(OptionList.OptionSelected, "#configured-scopes-list")
    def on_configured_scope_selected(self, event: OptionList.OptionSelected) -> None:
        """Validate and stage the chosen configured folder scope."""
        event.stop()
        idx = event.option_index
        if not (0 <= idx < len(self._configured_scopes)):
            return
        scope_path = self._configured_scopes[idx]
        err = self._validate_directory_path(scope_path, settings=self.settings)
        if err:
            self._show_error(err)
            return
        abs_p = os.path.abspath(os.path.expanduser(scope_path))
        self._stage_source_path(abs_p, "configured folder scope")

    @on(Button.Pressed, "#btn-confirm")
    def action_confirm(self) -> None:
        """Confirm staged directory selection."""
        val = self.query_one("#input-dir", Input).value.strip()
        if val:
            err = self._validate_directory_path(val, settings=self.settings)
            if err:
                self._show_error(err)
                return

            abs_p = os.path.abspath(os.path.expanduser(val))
            self._apply_source_path(abs_p)
            self._update_sources_widget()

        if self.selected_sources:
            from app.demo import bootstrap_demo_workspace
            from app.ui.notifications import notify

            for source in list(self.selected_sources):
                if source in self._pending_demo_paths:
                    if not os.path.exists(source):
                        try:
                            os.makedirs(source, exist_ok=True)
                            created_msg = f"Created demo workspace directory: {source}"
                            self.announce(created_msg)
                            notify(created_msg, type="info")
                        except Exception as exc:
                            err_msg = f"Failed to create directory '{source}': {exc}"
                            self.selected_sources = [
                                s for s in self.selected_sources if s != source
                            ]
                            self._pending_demo_paths.discard(source)
                            self._update_sources_widget()
                            self._show_error(err_msg)
                            notify(err_msg, type="error")
                            return

                    err = self._validate_directory_path(source, settings=self.settings)
                    if err:
                        self.selected_sources = [
                            s for s in self.selected_sources if s != source
                        ]
                        self._pending_demo_paths.discard(source)
                        self._update_sources_widget()
                        self._show_error(err)
                        return

                    try:
                        _, seeded_files = bootstrap_demo_workspace(
                            self.settings,
                            source,
                            activate_packs=True,
                            save_settings=True,
                        )
                        if seeded_files:
                            sample_msg = (
                                f"Generated sample corpus documents in '{source}'."
                            )
                            self.announce(sample_msg)
                            notify(sample_msg, type="info")
                        else:
                            reuse_msg = (
                                f"Using the existing sample dataset in '{source}'."
                            )
                            self.announce(reuse_msg)
                            notify(reuse_msg, type="info")
                    except Exception as exc:
                        logger.error(
                            f"Failed to generate sample corpus in '{source}': {exc}"
                        )
                        err_msg = f"Failed to generate sample corpus: {exc}"
                        self.selected_sources = [
                            s for s in self.selected_sources if s != source
                        ]
                        self._pending_demo_paths.discard(source)
                        self._update_sources_widget()
                        self._show_error(err_msg)
                        notify(err_msg, type="error")
                        return
                    self._pending_demo_paths.discard(source)
                else:
                    err = self._validate_directory_path(source, settings=self.settings)
                    if err:
                        self._show_error(err)
                        return

            if not self.multi_select:
                target = self.selected_sources[0]
                self.announce(f"Confirmed destination directory: {target}")
                self.dismiss(target)
                return

            formatted_sources = (
                self.selected_sources[0]
                if len(self.selected_sources) == 1
                else ", ".join(self.selected_sources)
            )
            self.announce(f"Confirmed directory selection: {formatted_sources}")
            res: str | list[str] = (
                list(self.selected_sources)
                if len(self.selected_sources) > 1
                else self.selected_sources[0]
            )
            self.dismiss(res)
        else:
            self.announce("Cancelled directory selection.")
            self.dismiss(None)

    @on(Button.Pressed, "#btn-cancel")
    def action_cancel(self) -> None:
        """Cancel directory selection."""
        self.announce("Cancelled directory selection.")
        self.dismiss(None)

    @on(Button.Pressed, "#btn-browse")
    @work(thread=True)
    def action_native_browse(self) -> None:
        """Launch native OS directory browser dialog in background worker thread."""
        from app.core.native_dialog import NativeDialogError, select_native_directory

        curr_val = ""
        try:
            inp = self.query_one("#input-dir", Input)
            curr_val = inp.value.strip()
        except Exception:
            pass

        initial_dir = curr_val or self.current_dir

        try:
            chosen = select_native_directory(initial_dir)
            if chosen:
                self.app.call_from_thread(self._on_native_dir_selected, chosen)
        except NativeDialogError as exc:
            self.app.call_from_thread(self._on_native_dir_failed, str(exc))
        except Exception as exc:
            self.app.call_from_thread(self._on_native_dir_failed, str(exc))

    def _on_native_dir_selected(self, path: str) -> None:
        """Handle decoded UTF-8 path string from native folder browser."""
        abs_p = os.path.abspath(os.path.expanduser(path))
        with contextlib.suppress(Exception):
            inp = self.query_one("#input-dir", Input)
            inp.value = abs_p
        err = self._validate_directory_path(abs_p, settings=self.settings)
        if err is None:
            replaced = self._apply_source_path(abs_p)
            self._update_sources_widget()
            if not self.multi_select:
                self.announce(f"Selected native destination folder: {abs_p}")
            elif replaced:
                self.announce(f"Replaced selection with native folder: {abs_p}")
            else:
                self.announce(f"Selected native folder path: {abs_p}")
        elif os.path.exists(abs_p):
            self._show_error(err)
        else:
            self.announce(f"Selected native folder path: {abs_p}")

    def _on_native_dir_failed(self, reason: str) -> None:
        """Handle native folder dialog failure by falling back to manual path entry."""
        from app.ui.notifications import notify

        msg = "Native folder browser failed to launch. Please enter path manually."
        self.announce(msg, priority="assertive")
        notify(msg, type="warning")
        try:
            inp = self.query_one("#input-dir", Input)
            inp.focus()
        except Exception:
            pass


class UnsavedWorkspaceSwitchModal(ResponsiveModalScreen[bool]):
    """Confirmation dialog protecting unsaved manual plan edits, empty folders, or file locks before switching workspaces."""

    BINDINGS = [
        Binding("escape", "cancel", "Keep current workspace", show=True),
        Binding("question_mark", "open_help_overlay(True)", "Help", show=False),
        Binding("f1", "open_help_overlay(False)", "Help", show=False),
    ]

    MODAL_CSS = """
    .modal-box {
        border: thick $warning;
        max-width: 72;
    }
    .modal-title {
        color: $warning;
    }
    .switch-warning-detail {
        margin-top: 1;
        margin-bottom: 1;
        color: $text;
    }
    .button-row {
        layout: grid;
        grid-size: 2;
        grid-columns: 1fr 1fr;
        grid-gutter: 0 1;
        min-height: 3;
    }
    .button-row Button {
        width: 100%;
        min-width: 0;
        margin: 0;
    }
    Button:focus {
        border: heavy $accent;
        text-style: bold;
    }
    UnsavedWorkspaceSwitchModal {
        .modal-body {
            height: auto;
            overflow-y: auto;
        }
        .button-row {
            dock: none;
        }
        &.compact .switch-warning-detail {
            margin-top: 0;
            margin-bottom: 0;
        }
        &.compact .button-row Button {
            height: 1;
            min-height: 1;
            border: none;
        }
    }
    """

    def __init__(
        self,
        new_sources: list[str] | None = None,
        modification_summary: str = "",
        *,
        title: str | None = None,
        detail: str | None = None,
        confirm_label: str | None = None,
        cancel_label: str | None = None,
        escape_label: str | None = None,
        mount_announcement: str | None = None,
        confirm_announcement: str | None = None,
        cancel_announcement: str | None = None,
    ):
        super().__init__()
        self.new_sources: list[str] = list(new_sources or [])
        self.modification_summary = modification_summary
        self.dialog_title = title or "Discard Unsaved Plan Edits?"
        self.dialog_detail = detail
        self.confirm_label = confirm_label or "Discard & Switch"
        self.cancel_label = cancel_label or "Keep Current"
        self.escape_label = escape_label or "Keep current workspace"
        self.mount_announcement = (
            mount_announcement
            or "Unsaved manual plan modifications detected. Confirm before switching workspaces."
        )
        self.confirm_announcement = (
            confirm_announcement
            or "Confirmed discarding unsaved plan edits and switching workspace."
        )
        self.cancel_announcement = (
            cancel_announcement
            or "Cancelled workspace switch; kept unsaved plan edits."
        )
        existing_escape = self._bindings.key_to_bindings.get("escape")
        if existing_escape:
            self._bindings.key_to_bindings["escape"] = [
                replace(binding, description=self.escape_label)
                if binding.action == "cancel"
                else binding
                for binding in existing_escape
            ]

    def compose(self) -> ComposeResult:
        """Compose unsaved workspace switch confirmation dialog."""
        target_str = (
            ", ".join(self.new_sources) if self.new_sources else "selected workspace"
        )
        if self.dialog_detail:
            detail = self.dialog_detail
        elif self.modification_summary:
            detail = (
                f"Switching to {target_str} will clear {self.modification_summary}. "
                "Deferred locks, ratings, and learned rules will not persist unless executed."
            )
        else:
            detail = (
                f"Switching to {target_str} will clear unsaved manual plan edits, "
                "manual empty folders, and deferred locks, ratings, and learned rules."
            )
        with ModalBox(classes="modal-box"):
            with Vertical(classes="modal-body"):
                yield Heading(
                    self.dialog_title,
                    level=1,
                    classes="modal-title",
                    id="modal-title",
                )
                yield Static(
                    detail,
                    id="lbl-switch-warning",
                    classes="switch-warning-detail",
                    markup=False,
                )
            with Horizontal(classes="button-row"):
                btn_cancel = Button(
                    self.cancel_label,
                    id="btn-cancel-switch",
                    variant="default",
                )
                btn_cancel.tooltip = (
                    "Cancel action and preserve current staged plan edits"
                )
                yield btn_cancel
                btn_confirm = Button(
                    self.confirm_label,
                    id="btn-confirm-switch",
                    variant="warning",
                )
                btn_confirm.tooltip = "Confirm discarding unsaved staged plan edits"
                yield btn_confirm

    def on_mount(self) -> None:
        """Focus cancel button by default and emit screen reader announcement."""
        super().on_mount()
        with contextlib.suppress(Exception):
            self.query_one("#btn-cancel-switch", Button).focus()
        self.announce(
            self.mount_announcement,
            priority="assertive",
        )

    @on(Button.Pressed, "#btn-confirm-switch")
    def action_confirm(self) -> None:
        """Confirm discarding unsaved manual edits."""
        self.announce(self.confirm_announcement)
        self.dismiss(True)

    @on(Button.Pressed, "#btn-cancel-switch")
    def action_cancel(self) -> None:
        """Cancel pending action and preserve current manual edits."""
        self.announce(self.cancel_announcement)
        self.dismiss(False)


class ManualPathFallbackModal(ResponsiveModalScreen[str | None]):
    """Fallback modal dialog for manual directory path entry when native selection fails."""

    BINDINGS = [
        Binding("escape", "cancel", "Cancel dialog", show=True),
        Binding("question_mark", "open_help_overlay(True)", "Help", show=False),
        Binding("f1", "open_help_overlay(False)", "Help", show=False),
    ]

    MODAL_CSS = """
    .modal-box {
        border: thick $warning;
        max-width: 70;
    }
    .button-row {
        min-height: 3;
    }
    .button-row Button {
        margin-left: 1;
    }
    """

    def __init__(self, current_dir: str = "", reason: str = ""):
        super().__init__()
        self.current_dir = current_dir
        self.reason = reason

    def compose(self) -> ComposeResult:
        """Compose modal fallback UI children."""
        with ModalBox(classes="modal-box"):
            with Vertical(classes="modal-body"):
                yield Heading("Manual Directory Entry", level=1, classes="modal-title")
                if self.reason:
                    yield Label(f"Native tool notice: {self.reason}", id="lbl-reason")
                yield Label("Please enter target directory path manually:")
                inp = Input(
                    value=self.current_dir,
                    placeholder="Enter absolute folder path...",
                    id="input-fallback-dir",
                )
                yield inp
            with Horizontal(classes="button-row"):
                btn_cancel = Button(
                    "Cancel", id="btn-cancel-fallback", variant="default"
                )
                yield btn_cancel
                btn_confirm = Button(
                    "Confirm", id="btn-confirm-fallback", variant="primary"
                )
                yield btn_confirm

    def on_mount(self) -> None:
        """Focus input field on mount and announce screen reader alert."""
        super().on_mount()
        self.query_one("#input-fallback-dir", Input).focus()
        self.announce("Opened manual directory entry fallback dialog.")

    @on(Button.Pressed, "#btn-confirm-fallback")
    @on(Input.Submitted, "#input-fallback-dir")
    def action_confirm(self) -> None:
        """Confirm manual path entry."""
        val = self.query_one("#input-fallback-dir", Input).value.strip()
        if val:
            abs_p = os.path.abspath(os.path.expanduser(val))
            self.announce(f"Confirmed manual directory entry: '{abs_p}'")
            self.dismiss(abs_p)
        else:
            self.announce("Cancelled manual directory entry.")
            self.dismiss(None)

    @on(Button.Pressed, "#btn-cancel-fallback")
    def action_cancel(self) -> None:
        """Cancel manual path entry."""
        self.announce("Cancelled manual directory entry.")
        self.dismiss(None)


_UPPER_MARKUP_TAG_RE = re.compile(r"(\\*)\[([A-Z][^[]*?)\]")


def _escape_modal_markup(value: object) -> str:
    """Escape Rich/Textual markup brackets so filenames and badges render literally."""
    from rich.markup import escape as rich_escape

    escaped = rich_escape(str(value))
    return _UPPER_MARKUP_TAG_RE.sub(lambda m: f"{m.group(1)}\\[{m.group(2)}]", escaped)


def _format_file_size(size_bytes: int | None) -> str:
    """Format size in bytes to human readable string, or ``Unknown`` when unavailable."""
    if size_bytes is None or isinstance(size_bytes, bool):
        return "Unknown"
    if size_bytes <= 0:
        return "0 B"
    size = float(size_bytes)
    for unit in ["B", "KB", "MB", "GB", "TB"]:
        if size < 1024.0 or unit == "TB":
            if unit == "B":
                return f"{int(size)} B"
            return f"{size:.1f} {unit}"
        size /= 1024.0
    return f"{size:.1f} TB"


def _format_mtime(mtime: float | int | None) -> str:
    """Format POSIX modification timestamp as ``YYYY-MM-DD HH:MM`` or ``Unknown``."""
    if mtime is None or isinstance(mtime, bool):
        return "Unknown"
    try:
        return datetime.fromtimestamp(float(mtime)).strftime("%Y-%m-%d %H:%M")
    except (OSError, ValueError, OverflowError, TypeError):
        return "Unknown"


def _resolve_file_metadata(
    path: str,
    byte_size: int | None = None,
    mtime: float | int | None = None,
) -> tuple[str, str]:
    """Resolve human-readable ``(size_str, mtime_str)`` with graceful ``os.stat`` fallback."""
    resolved_size: int | None = (
        byte_size
        if isinstance(byte_size, int) and not isinstance(byte_size, bool)
        else None
    )
    resolved_mtime: float | int | None = (
        mtime
        if isinstance(mtime, (int, float)) and not isinstance(mtime, bool)
        else None
    )
    if (resolved_size is None or resolved_mtime is None) and path:
        try:
            st = os.stat(path)
            if resolved_size is None:
                resolved_size = int(st.st_size)
            if resolved_mtime is None:
                resolved_mtime = float(st.st_mtime)
        except OSError:
            pass
    return _format_file_size(resolved_size), _format_mtime(resolved_mtime)


class _BaseGroupSelectionModal(ResponsiveModalScreen[dict[str, Any] | None]):
    """Shared base modal screen for per-group collision and duplicate review dialogs."""

    NARROW_WIDTH_BREAKPOINT = 60

    BINDINGS = [
        Binding("escape", "cancel", "Cancel dialog", show=True),
        Binding("question_mark", "open_help_overlay(True)", "Help", show=False),
        Binding("f1", "open_help_overlay(False)", "Help", show=False),
    ]

    MODAL_CSS = """
    .modal-box {
        max-width: 96;
        min-width: 40;
    }
    .modal-subtitle {
        color: $text-muted;
        margin-bottom: 1;
        width: 100%;
        height: auto;
    }
    .filter-bar {
        height: 3;
        align: left middle;
        margin-bottom: 1;
    }
    .filter-input {
        width: 1fr;
        margin-right: 1;
    }
    .filter-count {
        width: auto;
        color: $text-muted;
        padding: 0 1;
    }
    .filter-empty {
        color: $text-muted;
        text-style: italic;
        margin: 1 0;
    }
    .filter-empty.hidden, .duplicate-card.hidden {
        display: none;
    }
    .batch-bar {
        margin-top: 0;
        margin-bottom: 1;
        height: 3;
        align: left middle;
    }
    .batch-select {
        width: 1fr;
        margin-right: 1;
    }
    #btn-apply-all {
        min-width: 16;
    }
    .duplicate-card {
        background: $surface;
        border: solid $accent;
        padding: 1;
        margin-bottom: 1;
    }
    .card-title {
        text-style: bold;
        color: $accent;
    }
    .card-subtitle {
        color: $text-muted;
    }
    .file-row {
        height: auto;
        min-height: 1;
        align: left middle;
        margin-left: 1;
    }
    .source-item {
        color: $text;
        margin-left: 1;
        width: 1fr;
        height: auto;
    }
    .existing-disk-item {
        color: $warning;
        text-style: bold;
    }
    .preview-btn {
        width: auto;
        min-width: 9;
        height: 1;
        min-height: 1;
        border: none;
        padding: 0 1;
        margin-left: 1;
    }
    .original-select {
        margin-top: 1;
        width: 100%;
    }
    .action-select {
        margin-top: 1;
        width: 100%;
    }
    #duplicate-groups-list {
        height: auto;
    }
    .trash-warning-banner {
        color: $warning;
        background: $boost;
        border: dashed $warning;
        padding: 0 1;
        margin-bottom: 1;
        text-style: bold;
        width: 100%;
        height: auto;
    }
    .trash-warning-banner.hidden {
        display: none;
    }
    .button-row {
        min-height: 3;
    }
    .button-row Button {
        margin-left: 1;
    }
    Button:focus, Select:focus, Input:focus {
        border: heavy $accent;
        text-style: bold;
    }
    InteractiveCollisionResolverModal, DuplicateReviewModal {
        background: rgba(0, 0, 0, 0.65);
        &.compact .modal-title {
            margin-bottom: 0;
        }
        &.compact .modal-subtitle {
            margin-bottom: 0;
        }
        &.compact .filter-bar {
            height: 1;
            margin-bottom: 0;
        }
        &.compact .filter-input {
            height: 1;
            border: none;
        }
        &.compact .trash-warning-banner {
            margin-bottom: 0;
        }
        &.compact .batch-bar {
            margin-top: 0;
            margin-bottom: 0;
            height: auto;
        }
        &.compact SelectCurrent {
            border: none;
            height: 1;
            padding: 0 1;
        }
        &.compact #btn-apply-all {
            height: 1;
            min-height: 1;
            border: none;
        }
        &.compact .duplicate-card {
            padding: 0 1;
            margin-bottom: 0;
        }
        &.compact .original-select {
            margin-top: 0;
        }
        &.compact .action-select {
            margin-top: 0;
        }
        &.compact .button-row {
            margin-top: 0;
            min-height: 1;
        }
        &.compact .button-row Button {
            height: 1;
            min-height: 1;
            border: none;
        }
        &.narrow .filter-bar {
            layout: vertical;
            height: auto;
        }
        &.narrow .filter-input {
            width: 100%;
            margin-right: 0;
        }
        &.narrow .batch-bar {
            layout: vertical;
            height: auto;
        }
        &.narrow .batch-select {
            width: 100%;
            margin-right: 0;
        }
        &.narrow .button-row Button {
            min-width: 0;
            padding: 0 1;
        }
    }
    """

    DEFAULT_BATCH_ACTION: str = "rename"
    ACTION_OPTIONS: list[tuple[str, str]] = []
    WARNING_ACTION: str = ""
    WARNING_BANNER_ID: str = ""
    WARNING_TEXT: str = ""
    MODAL_TITLE: str = ""
    MODAL_SUBTITLE: str = ""
    BATCH_SELECT_TOOLTIP: str = ""
    BATCH_SELECT_ARIA_LABEL: str = ""
    APPLY_ALL_TOOLTIP: str = ""
    APPLY_ALL_ARIA_LABEL: str = ""
    FILTER_EMPTY_TEXT: str = ""
    CANCEL_TOOLTIP: str = ""
    CONFIRM_LABEL: str = ""
    CONFIRM_TOOLTIP: str = ""
    ACTION_SELECT_TOOLTIP_TEMPLATE: str = "Select action for {target}"
    ACTION_SELECT_ARIA_TEMPLATE: str = "Action for {target}"
    OPEN_ANNOUNCEMENT: str = ""
    APPLY_ALL_SCOPE_LABEL: str = "groups"
    CONFIRM_ANNOUNCEMENT: str = ""
    CANCEL_ANNOUNCEMENT: str = ""
    PRIMARY_HONORING_ACTIONS: frozenset[str] = frozenset({"rename", "keep"})
    DISK_SELECTOR_ACTIONS: frozenset[str] = frozenset()
    DISK_PRIMARY_ROLE_TAG: str = "[Existing on Disk - Primary]"
    DISK_NON_PRIMARY_ROLE_TAG: str = "[Existing on Disk]"
    DISK_OVERWRITE_WINNER_ROLE_TAG: str = "[Overwrite Winner]"
    DISK_OVERWRITE_SECONDARY_ROLE_TAG: str = "[Auto-Renamed]"
    PRIMARY_ROLE_TAG: str = "[Primary]"
    SECONDARY_ROLE_TAG: str = "[Colliding]"
    INCOMING_ON_DISK_ROLE_TAG: str = ""
    PRIMARY_OPTION_PREFIX: str = "Keep Primary:"
    DISK_OVERWRITE_OPTION_PREFIX: str = "Overwrite With:"
    PRIMARY_SELECT_TOOLTIP_TEMPLATE: str = "Choose primary file for {target}"
    PRIMARY_SELECT_ARIA_TEMPLATE: str = "Primary file for {target}"
    PRIMARY_CHANGE_ANNOUNCEMENT_TEMPLATE: str = (
        "Selected primary file for target: {rel_src}"
    )
    DISK_OVERWRITE_SELECT_TOOLTIP_TEMPLATE: str = (
        "Choose incoming file to overwrite {target}"
    )
    DISK_OVERWRITE_SELECT_ARIA_TEMPLATE: str = "Overwrite winner file for {target}"
    DISK_OVERWRITE_CHANGE_ANNOUNCEMENT_TEMPLATE: str = (
        "Selected overwrite winner for target: {rel_src}"
    )

    duplicate_groups: list[dict[str, Any]]
    user_selections: dict[str, str]
    selected_originals: dict[str, str]
    primary_overrides: dict[str, str]
    _group_item_meta: dict[str, list[dict[str, str]]]
    _group_disk_meta: dict[str, dict[str, str]]
    _group_existing_on_disk: dict[str, bool]
    _initial_originals: dict[str, str]
    _visible_group_ids: set[str]
    _preview_paths: dict[str, str]
    _active_filter_query: str

    def __init__(self) -> None:
        super().__init__()
        self.selected_originals = {}
        self.primary_overrides = {}
        self._group_item_meta = {}
        self._group_disk_meta = {}
        self._group_existing_on_disk = {}
        self._initial_originals = {}
        self._visible_group_ids = set()
        self._preview_paths = {}
        self._active_filter_query = ""

    def _action_honors_primary(self, action: str | None) -> bool:
        """Return True when ``action`` honors a primary/original file selection."""
        return bool(action) and str(action) in self.PRIMARY_HONORING_ACTIONS

    def _action_uses_disk_incoming_selector(self, action: str | None) -> bool:
        """Return True when ``action`` activates incoming winner selection on disk-collision groups."""
        return bool(action) and str(action) in self.DISK_SELECTOR_ACTIONS

    def _supports_disk_incoming_selector(
        self, existing_on_disk: bool, item_count: int
    ) -> bool:
        """Return True when a disk-collision group supports selecting an incoming winner."""
        return bool(self.DISK_SELECTOR_ACTIONS) and existing_on_disk and item_count >= 2

    def _action_honors_incoming_override(
        self, gid: str, action: str | None = None
    ) -> bool:
        """Return True when ``gid``'s active action honors an incoming-file selector choice."""
        active_action = action if action is not None else self.user_selections.get(gid)
        if self._group_existing_on_disk.get(gid):
            return self._action_uses_disk_incoming_selector(active_action)
        return self._action_honors_primary(active_action)

    def _valid_action_values(self) -> set[str]:
        """Return valid action option values for this modal."""
        return {opt[1] for opt in self.ACTION_OPTIONS}

    def _options_for_group(self, group: dict[str, Any]) -> list[tuple[str, str]]:
        """Return valid action ``(label, value)`` options for ``group``."""
        return list(self.ACTION_OPTIONS)

    def _valid_action_values_for_group(self, group: dict[str, Any]) -> set[str]:
        """Return valid action option values for ``group``."""
        return {opt[1] for opt in self._options_for_group(group)}

    def _fallback_batch_action(self) -> str:
        """Return fallback default action when no group provides a valid default_action."""
        return self.DEFAULT_BATCH_ACTION

    def _resolve_default_action(self, group: dict[str, Any]) -> str:
        """Return a valid default action for ``group``, falling back safely."""
        valid_values = self._valid_action_values_for_group(group)
        raw_default = group.get("default_action")
        if raw_default in valid_values:
            return str(raw_default)
        fallback = self._fallback_batch_action()
        if fallback in valid_values:
            return fallback
        return self.DEFAULT_BATCH_ACTION

    def _init_user_selections(self, groups: list[dict[str, Any]]) -> dict[str, str]:
        """Build initial per-group action selection mapping."""
        return {g["group_id"]: self._resolve_default_action(g) for g in groups}

    @staticmethod
    def _item_original_value(item: dict[str, Any], idx: int) -> str:
        """Return stable option value identifying a group member as the active primary file."""
        return str(
            item.get("source_path")
            or item.get("node_key")
            or item.get("relative_source")
            or f"item_{idx}"
        )

    def _init_primary_selections(self, groups: list[dict[str, Any]]) -> None:
        """Initialize default primary/winner selections for multi-source groups."""
        self.selected_originals = {}
        self.primary_overrides = {}
        self._initial_originals = {}
        self._group_existing_on_disk = {}
        for g in groups:
            gid = str(g["group_id"])
            existing_on_disk = bool(g.get("existing_file_on_disk"))
            self._group_existing_on_disk[gid] = existing_on_disk
            items = g.get("items", [])
            if not items:
                continue
            if existing_on_disk:
                if not self._supports_disk_incoming_selector(True, len(items)):
                    continue
                default_primary = self._item_original_value(items[0], 0)
            else:
                default_primary = ""
                for idx, item in enumerate(items):
                    cand_val = self._item_original_value(item, idx)
                    if item.get("is_primary") or (idx == 0 and not default_primary):
                        default_primary = cand_val
                        if item.get("is_primary"):
                            break
            if default_primary:
                self.selected_originals[gid] = default_primary
                self._initial_originals[gid] = default_primary

    def _has_warning_selection(self) -> bool:
        """Return True if any group currently selects the warning-triggering action."""
        return bool(self.WARNING_ACTION) and any(
            val == self.WARNING_ACTION for val in self.user_selections.values()
        )

    def _sync_action_warning(self, announce_warning: bool = False) -> None:
        """Toggle the action warning banner and optionally announce it."""
        if not self.WARNING_ACTION or not self.WARNING_BANNER_ID:
            return
        has_warning = self._has_warning_selection()
        with contextlib.suppress(LookupError, AttributeError):
            warn_lbl = self.query_one(f"#{self.WARNING_BANNER_ID}", Label)
            if has_warning:
                warn_lbl.remove_class("hidden")
            else:
                warn_lbl.add_class("hidden")
        if has_warning and announce_warning and self.WARNING_TEXT:
            self.announce(self.WARNING_TEXT)

    def _prepare_compose(self) -> None:
        """Reset per-compose state before yielding widgets."""
        self._group_item_meta = {}
        self._group_disk_meta = {}
        self._group_existing_on_disk = {}

    def _initial_batch_action(self) -> str:
        """Derive initial ``#batch-action-select`` value from the first group's valid default_action."""
        if self.duplicate_groups:
            first_def = self.duplicate_groups[0].get("default_action")
            if first_def in self._valid_action_values():
                return str(first_def)
        return self._fallback_batch_action()

    def _compose_group_card(self, group: dict[str, Any]) -> ComposeResult:
        """Yield a single group card inside ``#duplicate-groups-list``."""
        raise NotImplementedError

    def _compose_disk_file_row(
        self,
        gid: str,
        disk_path: str,
        tag_text: str,
        preview_label: str,
        *,
        byte_size: Any = None,
        mtime: Any = None,
    ) -> ComposeResult:
        """Yield a file row for an existing destination file on disk."""
        disk_size, disk_mtime = _resolve_file_metadata(
            disk_path,
            byte_size=byte_size,
            mtime=mtime,
        )
        raw_disk_meta = f" ({disk_size}, modified {disk_mtime})"
        self._group_disk_meta[gid] = {
            "disk_path": disk_path,
            "meta_text": raw_disk_meta,
            "label_id": f"lbl-disk-{gid}",
        }
        disk_tag = _escape_modal_markup(tag_text)
        disk_meta = _escape_modal_markup(raw_disk_meta)
        with Horizontal(classes="file-row"):
            yield Label(
                f"• {disk_tag} {_escape_modal_markup(disk_path)}{disk_meta}",
                id=f"lbl-disk-{gid}",
                classes="source-item existing-disk-item",
            )
            yield self._make_preview_button(
                f"btn-preview-disk-{gid}",
                disk_path,
                preview_label,
            )

    def _compose_source_item_row(
        self,
        gid: str,
        idx: int,
        rel_src: str,
        src_path: str,
        meta_text: str,
        *,
        role_tag: str = "",
    ) -> ComposeResult:
        """Yield a source file row with optional role prefix and Preview button."""
        prefix = f"{_escape_modal_markup(role_tag)} " if role_tag else ""
        with Horizontal(classes="file-row"):
            yield Label(
                f"• {prefix}{_escape_modal_markup(rel_src)}{_escape_modal_markup(meta_text)}",
                id=f"lbl-item-{gid}-{idx}",
                classes="source-item",
            )
            if src_path:
                yield self._make_preview_button(
                    f"btn-preview-src-{gid}-{idx}",
                    src_path,
                    rel_src or os.path.basename(src_path),
                )

    def _compose_group_source_rows_and_primary_select(
        self,
        gid: str,
        target_name: str,
        items: list[dict[str, Any]],
        *,
        existing_on_disk: bool,
        action: str | None = None,
    ) -> ComposeResult:
        """Yield source file rows with role badges and, for multi-source groups, a primary/winner selector."""
        self._group_existing_on_disk[gid] = existing_on_disk
        active_action = action if action is not None else self.user_selections.get(gid)
        honors_primary = self._action_honors_primary(active_action)
        supports_disk_selector = self._supports_disk_incoming_selector(
            existing_on_disk, len(items)
        )
        disk_overwrite_active = (
            supports_disk_selector
            and self._action_uses_disk_incoming_selector(active_action)
        )
        selected_orig = self.selected_originals.get(gid, "")
        option_prefix = (
            self.DISK_OVERWRITE_OPTION_PREFIX
            if existing_on_disk
            else self.PRIMARY_OPTION_PREFIX
        )
        original_options: list[tuple[str, str]] = []
        seen_opt_vals: set[str] = set()
        item_meta_entries: list[dict[str, str]] = []

        for idx, item in enumerate(items):
            rel_src = str(item.get("relative_source") or item.get("source_path", ""))
            src_p = str(item.get("source_path") or "")
            opt_val = self._item_original_value(item, idx)
            if opt_val in seen_opt_vals:
                opt_val = f"{opt_val}#{idx}"
            seen_opt_vals.add(opt_val)

            if existing_on_disk:
                if disk_overwrite_active:
                    is_winner = (bool(selected_orig) and opt_val == selected_orig) or (
                        not selected_orig and idx == 0
                    )
                    role_label = (
                        self.DISK_OVERWRITE_WINNER_ROLE_TAG
                        if is_winner
                        else self.DISK_OVERWRITE_SECONDARY_ROLE_TAG
                    )
                else:
                    role_label = self.INCOMING_ON_DISK_ROLE_TAG
            elif not honors_primary:
                role_label = self.SECONDARY_ROLE_TAG
            else:
                is_primary = (selected_orig and opt_val == selected_orig) or (
                    not selected_orig and (bool(item.get("is_primary")) or idx == 0)
                )
                role_label = (
                    self.PRIMARY_ROLE_TAG if is_primary else self.SECONDARY_ROLE_TAG
                )

            item_size, item_mtime = _resolve_file_metadata(
                src_p,
                byte_size=item.get("byte_size"),
                mtime=item.get("mtime"),
            )
            meta_text = f" ({item_size}, modified {item_mtime})"
            item_meta_entries.append(
                {
                    "opt_val": opt_val,
                    "rel_src": rel_src,
                    "meta_text": meta_text,
                    "label_id": f"lbl-item-{gid}-{idx}",
                }
            )
            original_options.append(
                (
                    f"{option_prefix} {rel_src} (modified {item_mtime})",
                    opt_val,
                )
            )
            yield from self._compose_source_item_row(
                gid,
                idx,
                rel_src,
                src_p,
                meta_text,
                role_tag=role_label,
            )

        self._group_item_meta[gid] = item_meta_entries

        should_mount_selector = len(original_options) >= 2 and (
            not existing_on_disk or supports_disk_selector
        )
        if should_mount_selector:
            selector_active = (
                disk_overwrite_active if existing_on_disk else honors_primary
            )
            initial_orig_val = (
                selected_orig
                if any(v == selected_orig for _, v in original_options)
                else original_options[0][1]
            )
            orig_sel = Select(
                original_options,
                value=initial_orig_val,
                id=f"select-original-{gid}",
                classes=(
                    "original-select" if selector_active else "original-select hidden"
                ),
                allow_blank=False,
                disabled=not selector_active,
            )
            tooltip_tmpl = (
                self.DISK_OVERWRITE_SELECT_TOOLTIP_TEMPLATE
                if existing_on_disk
                else self.PRIMARY_SELECT_TOOLTIP_TEMPLATE
            )
            aria_tmpl = (
                self.DISK_OVERWRITE_SELECT_ARIA_TEMPLATE
                if existing_on_disk
                else self.PRIMARY_SELECT_ARIA_TEMPLATE
            )
            orig_sel.tooltip = tooltip_tmpl.format(target=target_name)
            setattr(
                orig_sel,
                "aria_label",
                aria_tmpl.format(target=target_name),
            )
            yield orig_sel

    def _refresh_group_role_labels(
        self,
        gid: str,
        chosen_orig: str | None = None,
        *,
        announce: bool = True,
    ) -> None:
        """Update primary/secondary/disk role labels immediately for a group."""
        active_action = self.user_selections.get(gid)
        honors_primary = self._action_honors_primary(active_action)
        disk_meta = self._group_disk_meta.get(gid)
        if disk_meta is not None:
            disk_tag = _escape_modal_markup(
                self.DISK_PRIMARY_ROLE_TAG
                if honors_primary
                else self.DISK_NON_PRIMARY_ROLE_TAG
            )
            disk_text = (
                f"• {disk_tag} {_escape_modal_markup(disk_meta['disk_path'])}"
                f"{_escape_modal_markup(disk_meta['meta_text'])}"
            )
            with contextlib.suppress(LookupError, AttributeError):
                for disk_lbl in self.query(f"#{disk_meta['label_id']}").results(Label):
                    disk_lbl.update(disk_text)

        entries = self._group_item_meta.get(gid, [])
        if self._group_existing_on_disk.get(gid):
            if not self._supports_disk_incoming_selector(True, len(entries)):
                return
            disk_overwrite_active = self._action_uses_disk_incoming_selector(
                active_action
            )
            active_orig = (
                chosen_orig
                if chosen_orig is not None
                else self.selected_originals.get(gid, "")
            )
            chosen_rel = ""
            for idx, entry in enumerate(entries):
                if disk_overwrite_active:
                    is_winner = (
                        bool(active_orig) and entry["opt_val"] == active_orig
                    ) or (not active_orig and idx == 0)
                    if is_winner:
                        chosen_rel = entry["rel_src"]
                    raw_role_tag = (
                        self.DISK_OVERWRITE_WINNER_ROLE_TAG
                        if is_winner
                        else self.DISK_OVERWRITE_SECONDARY_ROLE_TAG
                    )
                else:
                    raw_role_tag = self.INCOMING_ON_DISK_ROLE_TAG
                prefix = (
                    f"{_escape_modal_markup(raw_role_tag)} " if raw_role_tag else ""
                )
                new_text = (
                    f"• {prefix}{_escape_modal_markup(entry['rel_src'])}"
                    f"{_escape_modal_markup(entry['meta_text'])}"
                )
                with contextlib.suppress(LookupError, AttributeError):
                    for lbl in self.query(f"#{entry['label_id']}").results(Label):
                        lbl.update(new_text)
            if (
                announce
                and disk_overwrite_active
                and chosen_rel
                and self.DISK_OVERWRITE_CHANGE_ANNOUNCEMENT_TEMPLATE
            ):
                self.announce(
                    self.DISK_OVERWRITE_CHANGE_ANNOUNCEMENT_TEMPLATE.format(
                        rel_src=chosen_rel
                    )
                )
            return

        active_orig = (
            chosen_orig
            if chosen_orig is not None
            else self.selected_originals.get(gid, "")
        )
        chosen_rel = ""
        for idx, entry in enumerate(entries):
            is_primary = honors_primary and (
                (bool(active_orig) and entry["opt_val"] == active_orig)
                or (not active_orig and idx == 0)
            )
            if is_primary:
                chosen_rel = entry["rel_src"]
            role_tag = _escape_modal_markup(
                self.PRIMARY_ROLE_TAG if is_primary else self.SECONDARY_ROLE_TAG
            )
            new_text = (
                f"• {role_tag} {_escape_modal_markup(entry['rel_src'])}"
                f"{_escape_modal_markup(entry['meta_text'])}"
            )
            with contextlib.suppress(LookupError, AttributeError):
                for lbl in self.query(f"#{entry['label_id']}").results(Label):
                    lbl.update(new_text)
        if announce and chosen_rel and self.PRIMARY_CHANGE_ANNOUNCEMENT_TEMPLATE:
            self.announce(
                self.PRIMARY_CHANGE_ANNOUNCEMENT_TEMPLATE.format(rel_src=chosen_rel)
            )

    def _sync_group_action_controls(self, gid: str) -> None:
        """Enable/show the primary or overwrite-winner picker and sync role badges for ``gid``."""
        selector_active = self._action_honors_incoming_override(gid)
        with contextlib.suppress(LookupError, AttributeError):
            for orig_sel in self.query(f"#select-original-{gid}").results(Select):
                orig_sel.disabled = not selector_active
                if selector_active:
                    orig_sel.remove_class("hidden")
                else:
                    orig_sel.add_class("hidden")
        self._refresh_group_role_labels(gid, announce=False)

    def _compose_action_select(
        self,
        gid: str,
        default_action: str,
        target_name: str,
        *,
        options: list[tuple[str, str]] | None = None,
    ) -> Select[str]:
        """Create the per-group action Select control with accessible tooltip and label."""
        sel = Select(
            options if options is not None else self.ACTION_OPTIONS,
            value=default_action,
            id=f"select-action-{gid}",
            classes="action-select",
            allow_blank=False,
        )
        sel.tooltip = self.ACTION_SELECT_TOOLTIP_TEMPLATE.format(target=target_name)
        setattr(
            sel,
            "aria_label",
            self.ACTION_SELECT_ARIA_TEMPLATE.format(target=target_name),
        )
        return sel

    def compose(self) -> ComposeResult:
        """Compose shared modal chrome, batch bar, warning banner, group cards, and footer."""
        warn_cls = (
            "trash-warning-banner"
            if self._has_warning_selection()
            else "trash-warning-banner hidden"
        )
        self._preview_paths = {}
        self._prepare_compose()

        with ModalBox(classes="modal-box"):
            with Vertical(classes="modal-body"):
                yield Heading(
                    self.MODAL_TITLE,
                    level=1,
                    classes="modal-title",
                    id="modal-title",
                )
                yield Label(
                    self.MODAL_SUBTITLE,
                    classes="modal-subtitle",
                )

                yield from self._compose_filter_bar(len(self.duplicate_groups))

                with Horizontal(classes="batch-bar", id="batch-action-bar"):
                    batch_sel = Select(
                        self.ACTION_OPTIONS,
                        value=self._initial_batch_action(),
                        id="batch-action-select",
                        classes="batch-select",
                        allow_blank=False,
                    )
                    batch_sel.tooltip = self.BATCH_SELECT_TOOLTIP
                    setattr(
                        batch_sel,
                        "aria_label",
                        self.BATCH_SELECT_ARIA_LABEL,
                    )
                    yield batch_sel

                    btn_apply = Button("Apply to All", id="btn-apply-all")
                    btn_apply.tooltip = self.APPLY_ALL_TOOLTIP
                    setattr(
                        btn_apply,
                        "aria_label",
                        self.APPLY_ALL_ARIA_LABEL,
                    )
                    yield btn_apply

                if self.WARNING_BANNER_ID:
                    yield Label(
                        self.WARNING_TEXT,
                        id=self.WARNING_BANNER_ID,
                        classes=warn_cls,
                    )

                yield Label(
                    self.FILTER_EMPTY_TEXT,
                    id="lbl-filter-empty",
                    classes="filter-empty hidden",
                )

                with Vertical(id="duplicate-groups-list"):
                    for group in self.duplicate_groups:
                        yield from self._compose_group_card(group)

            btn_cancel = Button("Cancel", id="btn-cancel-duplicates")
            btn_cancel.tooltip = self.CANCEL_TOOLTIP
            setattr(
                btn_cancel,
                "aria_label",
                self.CANCEL_TOOLTIP,
            )

            btn_confirm = Button(
                self.CONFIRM_LABEL,
                variant="primary",
                id="btn-confirm-duplicates",
            )
            btn_confirm.tooltip = self.CONFIRM_TOOLTIP
            setattr(
                btn_confirm,
                "aria_label",
                self.CONFIRM_TOOLTIP,
            )

            yield ModalActionBar(left=[btn_cancel], right=[btn_confirm])

    def _compose_filter_bar(self, total_count: int) -> ComposeResult:
        """Yield shared live filter bar and count indicator."""
        with Horizontal(classes="filter-bar", id="group-filter-bar"):
            filter_inp = Input(
                value="",
                placeholder="Filter by filename, source path, or folder...",
                id="group-filter-input",
                classes="filter-input",
            )
            filter_inp.tooltip = (
                "Filter groups live by target filename, source path, or target folder"
            )
            setattr(filter_inp, "label", "Filter groups")
            setattr(
                filter_inp,
                "aria_label",
                "Filter groups by target filename, source path, or target directory",
            )
            yield filter_inp
            yield Label(
                f"Showing {total_count} of {total_count}",
                id="lbl-filter-count",
                classes="filter-count",
            )

    def _make_preview_button(
        self, btn_id: str, file_path: str, display_label: str
    ) -> Button:
        """Create an accessible compact Preview button and register its target file path."""
        self._preview_paths[btn_id] = file_path
        btn = Button("Preview", id=btn_id, classes="preview-btn", variant="default")
        btn.tooltip = f"Preview sanitized document text for {display_label}"
        setattr(
            btn,
            "aria_label",
            f"Preview sanitized document text for {display_label}",
        )
        return btn

    def _group_matches_filter(self, group: dict[str, Any], query: str) -> bool:
        """Return True if ``query`` matches the group's filename, target directory, or source paths."""
        if not query:
            return True
        tokens: list[str] = [
            str(group.get("target_filename") or ""),
            str(group.get("target_dir") or ""),
            str(group.get("target_path") or ""),
            str(group.get("primary_source_path") or ""),
        ]
        for item in group.get("items", []):
            tokens.append(str(item.get("relative_source") or ""))
            tokens.append(str(item.get("source_path") or ""))
            tokens.append(str(item.get("target_filename") or ""))
        haystack = " ".join(tokens).lower()
        return query in haystack

    def _apply_group_filter(self, raw_query: str) -> None:
        """Filter rendered group cards live while preserving selections on hidden cards."""
        query = raw_query.strip().lower()
        self._active_filter_query = query
        total_count = len(self.duplicate_groups)
        visible_ids: set[str] = set()

        for group in self.duplicate_groups:
            gid = str(group["group_id"])
            matched = self._group_matches_filter(group, query)
            if matched:
                visible_ids.add(gid)
            with contextlib.suppress(LookupError, AttributeError):
                card = self.query_one(f"#card-{gid}", Vertical)
                if matched:
                    card.remove_class("hidden")
                else:
                    card.add_class("hidden")

        self._visible_group_ids = visible_ids
        visible_count = len(visible_ids)

        with contextlib.suppress(LookupError, AttributeError):
            count_lbl = self.query_one("#lbl-filter-count", Label)
            suffix = " (filtered)" if query else ""
            count_lbl.update(f"Showing {visible_count} of {total_count}{suffix}")

        with contextlib.suppress(LookupError, AttributeError):
            empty_lbl = self.query_one("#lbl-filter-empty", Label)
            if visible_count == 0 and total_count > 0:
                empty_lbl.remove_class("hidden")
            else:
                empty_lbl.add_class("hidden")

        with contextlib.suppress(LookupError, AttributeError):
            btn_apply = self.query_one("#btn-apply-all", Button)
            if query and visible_count < total_count:
                btn_apply.label = "Apply to Visible"
                btn_apply.tooltip = (
                    f"Apply selected action to the {visible_count} visible "
                    f"{self.APPLY_ALL_SCOPE_LABEL}"
                )
            else:
                btn_apply.label = "Apply to All"
                btn_apply.tooltip = (
                    f"Apply selected action to all {self.APPLY_ALL_SCOPE_LABEL}"
                )

    @on(Input.Changed, "#group-filter-input")
    def _on_group_filter_changed(self, event: Input.Changed) -> None:
        """Update visible group cards live as the user types in the filter input."""
        self._apply_group_filter(event.value)

    @on(Button.Pressed, ".preview-btn")
    def _on_preview_button_pressed(self, event: Button.Pressed) -> None:
        """Open read-only ExtractionPreviewModal for the clicked file row."""
        btn_id = event.button.id or ""
        file_path = self._preview_paths.get(btn_id, "")
        self._open_file_preview(file_path, trigger_widget=event.button)

    def _open_file_preview(
        self, file_path: str, trigger_widget: Button | None = None
    ) -> None:
        """Launch ExtractionPreviewModal in read-only mode without triggering a workspace rescan."""
        from app.config import AppSettings
        from app.ui.modals.reports import ExtractionPreviewModal

        if not file_path:
            self.announce("File path unavailable for preview.")
            return

        settings = getattr(self.app, "settings", None) or AppSettings()
        db = getattr(self.app, "db", None)
        base_dir = getattr(self.app, "base_dir", None)

        def _on_preview_closed(_result: int | None) -> None:
            if trigger_widget is not None:
                with contextlib.suppress(LookupError, AttributeError):
                    trigger_widget.focus()
            self.announce(
                f"Closed document preview for '{os.path.basename(file_path)}'."
            )

        self.app.push_screen(
            ExtractionPreviewModal(
                file_path,
                settings,
                db=db,
                base_dir=base_dir,
                read_only=True,
            ),
            _on_preview_closed,
        )

    def on_mount(self) -> None:
        """Focus initial widget on mount and announce to screen reader."""
        super().on_mount()
        self._visible_group_ids = {str(g["group_id"]) for g in self.duplicate_groups}
        try:
            self.query_one("#batch-action-select", Select).focus()
        except (NoMatches, LookupError, AttributeError):
            if self.duplicate_groups:
                first_gid = self.duplicate_groups[0]["group_id"]
                try:
                    self.query_one(f"#select-action-{first_gid}", Select).focus()
                except (NoMatches, LookupError, AttributeError):
                    with contextlib.suppress(NoMatches, LookupError, AttributeError):
                        self.query_one("#btn-cancel-duplicates", Button).focus()
            else:
                with contextlib.suppress(NoMatches, LookupError, AttributeError):
                    self.query_one("#btn-cancel-duplicates", Button).focus()
        if self.OPEN_ANNOUNCEMENT:
            self.announce(self.OPEN_ANNOUNCEMENT)

    @on(Button.Pressed, "#btn-apply-all")
    def action_apply_to_all(self) -> None:
        """Apply the selected batch action to visible groups (or all groups when unfiltered)."""
        try:
            batch_sel = self.query_one("#batch-action-select", Select)
            batch_value = (
                str(batch_sel.value)
                if batch_sel.value is not None
                else self._fallback_batch_action()
            )
        except (LookupError, AttributeError):
            batch_value = self._fallback_batch_action()

        all_groups = self.duplicate_groups
        filter_active = bool(self._active_filter_query)
        target_groups = (
            [g for g in all_groups if str(g["group_id"]) in self._visible_group_ids]
            if filter_active
            else all_groups
        )

        applied_count = 0
        skipped_incompatible_count = 0
        for group in target_groups:
            if batch_value not in self._valid_action_values_for_group(group):
                skipped_incompatible_count += 1
                continue
            gid = group["group_id"]
            self.user_selections[gid] = batch_value
            with contextlib.suppress(LookupError, AttributeError):
                sel_widget = self.query_one(f"#select-action-{gid}", Select)
                sel_widget.value = batch_value
            self._sync_group_action_controls(str(gid))
            applied_count += 1

        if skipped_incompatible_count > 0:
            applied_word = "group" if applied_count == 1 else "groups"
            unchanged_word = "group" if skipped_incompatible_count == 1 else "groups"
            if filter_active:
                hidden_count = len(all_groups) - len(target_groups)
                self.announce(
                    f"Applied '{batch_value}' action to {applied_count} visible "
                    f"disk-collision {applied_word} ({skipped_incompatible_count} "
                    f"incoming-only {unchanged_word} unchanged, {hidden_count} hidden unchanged)."
                )
            else:
                self.announce(
                    f"Applied '{batch_value}' action to {applied_count} disk-collision "
                    f"{applied_word} ({skipped_incompatible_count} incoming-only "
                    f"{unchanged_word} unchanged)."
                )
        elif filter_active:
            hidden_count = len(all_groups) - len(target_groups)
            self.announce(
                f"Applied '{batch_value}' action to {applied_count} visible "
                f"{self.APPLY_ALL_SCOPE_LABEL} ({hidden_count} hidden unchanged)."
            )
        else:
            self.announce(
                f"Applied '{batch_value}' action to all {applied_count} "
                f"{self.APPLY_ALL_SCOPE_LABEL}."
            )
        self._sync_action_warning(announce_warning=True)

    @on(Select.Changed)
    def on_select_changed(self, event: Select.Changed) -> None:
        """Record user selection updates for per-group action and primary Select controls."""
        sel_id = event.select.id or ""
        if sel_id.startswith("select-action-"):
            gid = sel_id.removeprefix("select-action-")
            if event.value is not None:
                self.user_selections[gid] = str(event.value)
            self._sync_group_action_controls(gid)
            self._sync_action_warning(
                announce_warning=(
                    bool(self.WARNING_ACTION)
                    and str(event.value) == self.WARNING_ACTION
                )
            )
        elif sel_id.startswith("select-original-") and event.value is not None:
            gid = sel_id.removeprefix("select-original-")
            chosen = str(event.value)
            self.selected_originals[gid] = chosen
            if self._initial_originals.get(gid) == chosen:
                self.primary_overrides.pop(gid, None)
            else:
                self.primary_overrides[gid] = chosen
            self._refresh_group_role_labels(gid, chosen)

    @on(Button.Pressed, "#btn-confirm-duplicates")
    def action_confirm(self) -> None:
        """Confirm selections (including any per-group primary overrides) and dismiss dialog."""
        if self.CONFIRM_ANNOUNCEMENT:
            self.announce(self.CONFIRM_ANNOUNCEMENT)
        effective_overrides = {
            gid: chosen
            for gid, chosen in self.primary_overrides.items()
            if self._action_honors_incoming_override(gid)
        }
        if effective_overrides:
            self.dismiss(
                {
                    "actions": dict(self.user_selections),
                    "primary_overrides": effective_overrides,
                }
            )
        else:
            self.dismiss(self.user_selections)

    @on(Button.Pressed, "#btn-cancel-duplicates")
    def action_cancel(self) -> None:
        """Cancel dialog and abort execution."""
        if self.CANCEL_ANNOUNCEMENT:
            self.announce(self.CANCEL_ANNOUNCEMENT)
        self.dismiss(None)


class InteractiveCollisionResolverModal(_BaseGroupSelectionModal):
    """Interactive per-file collision resolution modal before execution."""

    DEFAULT_BATCH_ACTION = "rename"
    OPEN_ANNOUNCEMENT = "Opened interactive collision resolver modal."
    APPLY_ALL_SCOPE_LABEL = "collision groups"
    CONFIRM_ANNOUNCEMENT = "Applied collision resolution selections."
    CANCEL_ANNOUNCEMENT = "Cancelled collision resolver dialog."
    OVERWRITE_WARNING_TEXT = (
        "Warning: Overwriting replaces the existing destination file on disk "
        "and may permanently lose its previous contents."
    )
    WARNING_ACTION = "overwrite"
    WARNING_BANNER_ID = "lbl-overwrite-warning"
    WARNING_TEXT = OVERWRITE_WARNING_TEXT
    MODAL_TITLE = "Interactive Collision Resolver"
    MODAL_SUBTITLE = "Distinct files share a proposed destination filename. Select per-target resolution actions:"
    BATCH_SELECT_TOOLTIP = (
        "Select batch collision action to apply to all colliding destination targets"
    )
    BATCH_SELECT_ARIA_LABEL = (
        "Batch resolution action for all destination collision groups"
    )
    APPLY_ALL_TOOLTIP = "Apply selected collision resolution action to all groups"
    APPLY_ALL_ARIA_LABEL = "Apply selected collision resolution action to all groups"
    FILTER_EMPTY_TEXT = "No collision groups match the current filter."
    CANCEL_TOOLTIP = "Cancel collision resolution and abort execution"
    CONFIRM_LABEL = "Apply & Execute Moves"
    CONFIRM_TOOLTIP = "Confirm collision resolution selections and continue execution"
    ACTION_SELECT_TOOLTIP_TEMPLATE = "Select collision resolution action for {target}"
    ACTION_SELECT_ARIA_TEMPLATE = "Collision resolution action for {target}"
    DISK_SELECTOR_ACTIONS = frozenset({"overwrite"})
    DISK_OVERWRITE_WINNER_ROLE_TAG = "[Overwrite Winner]"
    DISK_OVERWRITE_SECONDARY_ROLE_TAG = "[Auto-Renamed]"
    DISK_OVERWRITE_OPTION_PREFIX = "Overwrite With:"
    DISK_OVERWRITE_SELECT_TOOLTIP_TEMPLATE = (
        "Choose incoming file to overwrite collision target {target}"
    )
    DISK_OVERWRITE_SELECT_ARIA_TEMPLATE = (
        "Overwrite winner file for collision target {target}"
    )
    DISK_OVERWRITE_CHANGE_ANNOUNCEMENT_TEMPLATE = (
        "Selected overwrite winner for collision target: {rel_src}"
    )
    PRIMARY_ROLE_TAG = "[Primary]"
    SECONDARY_ROLE_TAG = "[Colliding]"
    INCOMING_ON_DISK_ROLE_TAG = "[Incoming]"
    PRIMARY_OPTION_PREFIX = "Keep Primary:"
    PRIMARY_SELECT_TOOLTIP_TEMPLATE = (
        "Choose primary file for collision target {target}"
    )
    PRIMARY_SELECT_ARIA_TEMPLATE = "Primary file for collision target {target}"
    PRIMARY_CHANGE_ANNOUNCEMENT_TEMPLATE = (
        "Selected primary file for collision target: {rel_src}"
    )

    RESOLVER_OPTIONS = [
        ("Rename (auto-number colliding files)", "rename"),
        ("Overwrite (replace target file)", "overwrite"),
        ("Skip (exclude colliding file)", "skip"),
        ("Keep Both (preserve destination & prefix source)", "keep_both"),
        ("Keep Primary File Only", "keep"),
    ]
    INCOMING_ONLY_RESOLVER_OPTIONS = [
        opt for opt in RESOLVER_OPTIONS if opt[1] != "overwrite"
    ]
    ACTION_OPTIONS = RESOLVER_OPTIONS

    def __init__(
        self,
        duplicate_groups: list[dict[str, Any]] | None = None,
        collision_groups: list[dict[str, Any]] | None = None,
        conflict_policy: str | None = None,
    ):
        super().__init__()
        raw_policy = str(conflict_policy or "").strip().lower()
        self._conflict_policy_default: str | None = (
            raw_policy if raw_policy in ("skip", "rename", "overwrite") else None
        )
        groups = (
            collision_groups if collision_groups is not None else duplicate_groups
        ) or []
        self.collision_groups = groups
        self.duplicate_groups = groups
        self.user_selections = self._init_user_selections(self.collision_groups)
        self._init_primary_selections(self.collision_groups)

    def _options_for_group(self, group: dict[str, Any]) -> list[tuple[str, str]]:
        """Restrict overwrite to collision groups with an existing file on disk."""
        if group.get("existing_file_on_disk"):
            return list(self.RESOLVER_OPTIONS)
        return list(self.INCOMING_ONLY_RESOLVER_OPTIONS)

    def _fallback_batch_action(self) -> str:
        """Use the configured CONFLICT_POLICY before falling back to DEFAULT_BATCH_ACTION."""
        return self._conflict_policy_default or self.DEFAULT_BATCH_ACTION

    def _compose_group_card(self, group: dict[str, Any]) -> ComposeResult:
        """Compose a single collision target group card."""
        gid = str(group["group_id"])
        tf_name = str(group.get("target_filename", "Collision"))
        t_dir = str(group.get("target_dir", ""))
        t_path = str(group.get("target_path") or "")
        items = group.get("items", [])
        existing_on_disk = bool(group.get("existing_file_on_disk"))
        default_action = self._resolve_default_action(group)

        tf_escaped = _escape_modal_markup(tf_name)
        t_dir_escaped = _escape_modal_markup(t_dir)
        if existing_on_disk:
            incoming_word = (
                "1 incoming file" if len(items) == 1 else f"{len(items)} incoming files"
            )
            subtitle_text = (
                f"Destination file already exists on disk ({incoming_word}):"
            )
        else:
            subtitle_text = f"Colliding distinct source files ({len(items)}):"

        with Vertical(classes="duplicate-card", id=f"card-{gid}"):
            yield Label(
                f"Destination Target: {tf_escaped} ({t_dir_escaped})",
                classes="card-title",
            )
            yield Label(
                subtitle_text,
                classes="card-subtitle",
            )
            if existing_on_disk:
                disk_display = t_path or (
                    os.path.join(t_dir, tf_name) if t_dir else tf_name
                )
                disk_tag = (
                    self.DISK_PRIMARY_ROLE_TAG
                    if self._action_honors_primary(default_action)
                    else self.DISK_NON_PRIMARY_ROLE_TAG
                )
                yield from self._compose_disk_file_row(
                    gid,
                    disk_display,
                    disk_tag,
                    f"existing disk file {tf_name}",
                    byte_size=group.get("existing_file_size"),
                    mtime=group.get("existing_file_mtime"),
                )

            yield from self._compose_group_source_rows_and_primary_select(
                gid,
                tf_name,
                items,
                existing_on_disk=existing_on_disk,
                action=default_action,
            )

            yield self._compose_action_select(
                gid,
                default_action,
                tf_name,
                options=self._options_for_group(group),
            )


class DuplicateReviewModal(_BaseGroupSelectionModal):
    """Dedicated review modal for exact byte-verified duplicate file clusters."""

    DEFAULT_BATCH_ACTION = "stage"
    OPEN_ANNOUNCEMENT = "Opened byte-verified duplicate review modal."
    APPLY_ALL_SCOPE_LABEL = "duplicate clusters"
    CONFIRM_ANNOUNCEMENT = "Applied duplicate cleanup selections."
    CANCEL_ANNOUNCEMENT = "Cancelled duplicate review dialog."
    TRASH_WARNING_TEXT = (
        "Warning: Exporting duplicate copies to the OS Trash cannot be undone "
        "automatically by Sortify."
    )
    WARNING_ACTION = "trash"
    WARNING_BANNER_ID = "lbl-trash-warning"
    WARNING_TEXT = TRASH_WARNING_TEXT
    MODAL_TITLE = "Byte-Verified Duplicate Review"
    MODAL_SUBTITLE = "Exact byte-identical copies detected. Redundant copies move only after the surviving original is verified:"
    BATCH_SELECT_TOOLTIP = (
        "Select batch cleanup action to apply to all byte-identical duplicate clusters"
    )
    BATCH_SELECT_ARIA_LABEL = (
        "Batch cleanup action for all byte-identical duplicate clusters"
    )
    APPLY_ALL_TOOLTIP = "Apply selected duplicate cleanup action to all clusters"
    APPLY_ALL_ARIA_LABEL = "Apply selected duplicate cleanup action to all clusters"
    FILTER_EMPTY_TEXT = "No duplicate clusters match the current filter."
    CANCEL_TOOLTIP = "Cancel duplicate review and abort execution"
    CONFIRM_LABEL = "Confirm Duplicate Cleanup"
    CONFIRM_TOOLTIP = "Confirm duplicate cleanup actions and continue execution"
    ACTION_SELECT_TOOLTIP_TEMPLATE = "Select duplicate cleanup action for {target}"
    ACTION_SELECT_ARIA_TEMPLATE = "Duplicate cleanup action for cluster {target}"
    PRIMARY_HONORING_ACTIONS = frozenset({"stage", "trash", "keep", "rename"})
    DISK_PRIMARY_ROLE_TAG = "[Original on Disk]"
    DISK_NON_PRIMARY_ROLE_TAG = "[Existing on Disk]"
    PRIMARY_ROLE_TAG = "[Original]"
    SECONDARY_ROLE_TAG = "[Duplicate]"
    INCOMING_ON_DISK_ROLE_TAG = "[Duplicate]"
    PRIMARY_OPTION_PREFIX = "Keep Original:"
    PRIMARY_SELECT_TOOLTIP_TEMPLATE = (
        "Choose surviving original copy for cluster {target}"
    )
    PRIMARY_SELECT_ARIA_TEMPLATE = (
        "Surviving original copy for duplicate cluster {target}"
    )
    PRIMARY_CHANGE_ANNOUNCEMENT_TEMPLATE = (
        "Selected surviving original for duplicate cluster: {rel_src}"
    )

    DUPLICATE_OPTIONS = [
        ("Stage Duplicates for Undo (.sortify_duplicates)", "stage"),
        ("Move Duplicates to OS Trash (via staging)", "trash"),
        ("Keep Primary File Only (skip copies)", "keep"),
        ("Rename Copies (keep all with _1 suffix)", "rename"),
        ("Skip Cluster (leave all untouched)", "skip"),
    ]
    ACTION_OPTIONS = DUPLICATE_OPTIONS

    def __init__(
        self,
        duplicate_groups: list[dict[str, Any]] | None = None,
    ):
        super().__init__()
        self.duplicate_groups = duplicate_groups or []
        self.user_selections = self._init_user_selections(self.duplicate_groups)
        self._init_primary_selections(self.duplicate_groups)

    def _compose_group_card(self, group: dict[str, Any]) -> ComposeResult:
        """Compose a single byte-verified duplicate cluster card."""
        gid = str(group["group_id"])
        tf_name = str(group.get("target_filename", "Duplicate"))
        tf_escaped = _escape_modal_markup(tf_name)
        items = group.get("items", [])
        existing_on_disk = bool(group.get("existing_file_on_disk"))
        default_action = self._resolve_default_action(group)
        byte_size = group.get("byte_size")
        sha_val = str(group.get("sha256") or "")
        sel_mode = _escape_modal_markup(
            str(group.get("detect_original_by") or "first_seen")
        )
        meta_parts: list[str] = []
        if isinstance(byte_size, int) and byte_size >= 0:
            meta_parts.append(_format_file_size(byte_size))
        if sha_val:
            meta_parts.append(f"sha256:{sha_val[:12]}")
        meta_suffix = (
            _escape_modal_markup(f" ({', '.join(meta_parts)})") if meta_parts else ""
        )

        with Vertical(classes="duplicate-card", id=f"card-{gid}"):
            yield Label(
                f"Duplicate Cluster: {tf_escaped}{meta_suffix}",
                classes="card-title",
            )
            yield Label(
                f"Verified identical copies ({len(items)}) — original selector: {sel_mode}",
                classes="card-subtitle",
            )
            if existing_on_disk and group.get("primary_source_path"):
                disk_path = str(group["primary_source_path"])
                disk_tag = (
                    self.DISK_PRIMARY_ROLE_TAG
                    if self._action_honors_primary(default_action)
                    else self.DISK_NON_PRIMARY_ROLE_TAG
                )
                yield from self._compose_disk_file_row(
                    gid,
                    disk_path,
                    disk_tag,
                    f"original disk file {tf_name}",
                    byte_size=(
                        group.get("existing_file_size")
                        if group.get("existing_file_size") is not None
                        else byte_size
                    ),
                    mtime=group.get("existing_file_mtime"),
                )

            yield from self._compose_group_source_rows_and_primary_select(
                gid,
                tf_name,
                items,
                existing_on_disk=existing_on_disk,
                action=default_action,
            )

            yield self._compose_action_select(gid, default_action, tf_name)


DirectoryModal = DirectorySelectModal


class FilteredExecutionConfirmModal(ResponsiveModalScreen[str | None]):
    """Confirmation dialog shown when Ctrl+E runs while search hides included plan files."""

    BINDINGS = [
        Binding("escape", "cancel", "Cancel dialog", show=True),
        Binding("question_mark", "open_help_overlay(True)", "Help", show=False),
        Binding("f1", "open_help_overlay(False)", "Help", show=False),
    ]

    MODAL_CSS = """
    .filtered-exec-box {
        width: 88%;
        max-width: 86;
    }
    .filtered-exec-warning {
        width: 100%;
        color: $warning;
        text-style: bold;
        margin-top: 1;
        margin-bottom: 1;
    }
    .filtered-exec-summary {
        width: 100%;
        border: solid $primary;
        padding: 1 2;
        margin-bottom: 1;
        height: auto;
        background: $boost;
    }
    .filtered-exec-stat {
        width: 100%;
        color: $text;
    }
    .filtered-exec-note {
        width: 100%;
        color: $text-muted;
    }
    .button-row {
        min-height: 3;
    }
    .button-row Button {
        min-width: 0;
        width: auto;
        padding: 0 1;
        margin-left: 1;
    }
    Button:focus {
        border: heavy $accent;
        text-style: bold;
    }
    FilteredExecutionConfirmModal {
        &.compact .filtered-exec-box {
            width: 96%;
        }
        &.compact .filtered-exec-warning {
            margin-top: 0;
            margin-bottom: 0;
        }
        &.compact .filtered-exec-summary {
            padding: 0 1;
            margin-bottom: 0;
        }
        &.narrow .modal-action-bar.modal-action-flex .modal-action-slot {
            layout: vertical;
            width: 100%;
            height: auto;
        }
        &.narrow .modal-action-bar.modal-action-flex Button {
            width: 100%;
            height: 1;
            min-height: 1;
            border: none;
            margin: 0;
            padding: 0 1;
        }
    }
    """

    SAFE_INITIAL_FOCUS = "#btn-filtered-exec-cancel"

    def __init__(
        self,
        filter_query: str = "route:fallback",
        visible_included_count: int = 3,
        hidden_included_count: int = 4,
        total_included_count: int | None = None,
        hidden_folders: list[str] | None = None,
    ) -> None:
        super().__init__()
        self.filter_query = filter_query
        self.visible_included_count = max(0, int(visible_included_count))
        self.hidden_included_count = max(0, int(hidden_included_count))
        self.total_included_count = (
            max(0, int(total_included_count))
            if total_included_count is not None
            else self.visible_included_count + self.hidden_included_count
        )
        self.hidden_folders = [f for f in (hidden_folders or []) if f]

    def compose(self) -> ComposeResult:
        """Compose filtered execution confirmation dialog."""
        if self.hidden_folders:
            shown_folders = ", ".join(self.hidden_folders[:3])
            extra = (
                f" (+{len(self.hidden_folders) - 3} more)"
                if len(self.hidden_folders) > 3
                else ""
            )
            folder_clause = f" in {shown_folders}{extra}"
        else:
            folder_clause = ""

        warn_text = (
            f"Search filter hides {self.hidden_included_count} included file(s)"
            f"{folder_clause}."
        )

        with ModalBox(classes="modal-box filtered-exec-box"):
            with Vertical(classes="modal-body"):
                yield Heading(
                    "Confirm Filtered Execution",
                    level=1,
                    classes="modal-title",
                    id="modal-title",
                )
                yield Label(
                    warn_text,
                    id="lbl-filtered-exec-warning",
                    classes="filtered-exec-warning",
                    markup=False,
                )
                with Vertical(
                    id="filtered-exec-summary", classes="filtered-exec-summary"
                ):
                    yield Label(
                        f"Filter Query: {self.filter_query}",
                        id="lbl-filtered-exec-query",
                        classes="filtered-exec-stat",
                        markup=False,
                    )
                    yield Label(
                        f"Matching visible included files: {self.visible_included_count}",
                        id="lbl-filtered-exec-visible",
                        classes="filtered-exec-stat",
                        markup=False,
                    )
                    yield Label(
                        f"Hidden included files: {self.hidden_included_count} "
                        f"(Total included: {self.total_included_count})",
                        id="lbl-filtered-exec-hidden",
                        classes="filtered-exec-stat",
                        markup=False,
                    )
                yield Label(
                    "Choose whether to move only the visible included files or execute the full plan.",
                    id="lbl-filtered-exec-note",
                    classes="filtered-exec-note",
                    markup=False,
                )
            btn_cancel = Button(
                "Cancel",
                id="btn-filtered-exec-cancel",
                variant="default",
            )
            btn_cancel.tooltip = "Cancel execution and return to filtered plan tree"

            has_visible_files = self.visible_included_count > 0

            btn_full = Button(
                f"Execute Full Plan ({self.total_included_count})",
                id="btn-filtered-exec-full",
                variant="default" if has_visible_files else "primary",
            )
            btn_full.tooltip = f"Execute all {self.total_included_count} included files in the full plan"

            btn_visible = Button(
                f"Execute Visible Only ({self.visible_included_count})",
                id="btn-filtered-exec-visible",
                variant="primary" if has_visible_files else "default",
                disabled=not has_visible_files,
            )
            btn_visible.tooltip = (
                f"Execute only the {self.visible_included_count} visible included files"
                if has_visible_files
                else "Disabled: No visible included files match the active search filter"
            )

            yield ModalActionBar(left=[btn_cancel], right=[btn_full, btn_visible])

    def on_mount(self) -> None:
        """Focus Cancel safely and announce filtered execution dialog."""
        super().on_mount()
        if self.visible_included_count <= 0:
            self.announce(
                f"Confirm Filtered Execution: 0 visible included files match the active filter; "
                f"Execute Visible Only is disabled. {self.hidden_included_count} included file(s) hidden by search filter."
            )
        else:
            self.announce(
                f"Confirm Filtered Execution: {self.hidden_included_count} included file(s) hidden by search filter."
            )

    @on(Button.Pressed, "#btn-filtered-exec-visible")
    def action_execute_visible(self) -> None:
        """Confirm executing visible included files only."""
        if self.visible_included_count <= 0:
            self.announce(
                "Execute Visible Only is disabled: no visible included files match the active filter."
            )
            return
        self.announce(
            f"Confirmed executing {self.visible_included_count} visible included file(s)."
        )
        self.dismiss("visible")

    @on(Button.Pressed, "#btn-filtered-exec-full")
    def action_execute_full(self) -> None:
        """Confirm executing the full unfiltered plan."""
        self.announce(
            f"Confirmed executing full plan ({self.total_included_count} included file(s))."
        )
        self.dismiss("full")

    @on(Button.Pressed, "#btn-filtered-exec-cancel")
    def action_cancel(self) -> None:
        """Cancel filtered execution confirmation dialog."""
        self.announce("Cancelled filtered execution.")
        self.dismiss(None)
