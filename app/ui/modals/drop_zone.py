"""Drop zone dialog for sorting dropped files, with its plan confirmation."""

import logging
import os
import re
import shlex
import threading
from collections.abc import Iterable
from contextlib import suppress
from datetime import datetime
from typing import Any, ClassVar

from rich.text import Text
from textual import events, on, work
from textual.app import ComposeResult, ScreenStackError
from textual.binding import Binding
from textual.containers import Container, Horizontal, Vertical
from textual.css.query import NoMatches, QueryError
from textual.dom import NoScreen
from textual.widgets import Button, DataTable, Input, Label, Select, Static
from textual.worker import get_current_worker

from app.core.exceptions import SortifyBaseError
from app.ui.heading import Heading
from app.ui.layout import ModalBox, ResponsiveModalScreen
from app.ui.markup_utils import (
    escape_textual_markup,
    format_policy_action_label,
    format_routing_source_label,
)
from app.ui.notifications import (
    TROUBLESHOOTING_URL,
    notify,
    sanitize_notification_text,
)

logger = logging.getLogger(__name__)

_UI_QUERY_ERRORS: tuple[type[Exception], ...] = (
    NoMatches,
    QueryError,
    ScreenStackError,
    NoScreen,
    LookupError,
    RuntimeError,
)

_WIN_DRIVE_RE = re.compile(r"^[a-zA-Z]:[/\\]")
_CONFLICT_POLICY_CYCLE: tuple[str, ...] = ("rename", "overwrite", "skip")
_PLAN_TABLE_COLUMNS: tuple[tuple[str, str], ...] = (
    ("sel", "Sel"),
    ("state", "State"),
    ("file", "File"),
    ("target_folder", "Target Folder"),
    ("policy", "Policy"),
)


class DropPlanConfirmModal(ResponsiveModalScreen[bool]):
    """Show the DropZone plan, surface collision warnings, and apply user overrides before moving."""

    CHARACTER_ONLY_ACTIONS: ClassVar[frozenset[str]] = frozenset(
        {
            "select_all_rows",
            "clear_row_selection",
            "toggle_exclude",
            "focus_folder_override",
            "focus_filename_rename",
            "cycle_conflict_policy",
        }
    )

    BINDINGS = [
        Binding("escape", "cancel", "Cancel dialog", show=True),
        Binding("space", "toggle_row_selection", "Select row", show=False),
        Binding("a", "select_all_rows", "Select all", show=False),
        Binding("c", "clear_row_selection", "Clear selection", show=False),
        Binding("x", "toggle_exclude", "Exclude", show=False),
        Binding("f", "focus_folder_override", "Folder", show=False),
        Binding("r", "focus_filename_rename", "Rename", show=False),
        Binding("p", "cycle_conflict_policy", "Policy", show=False),
        Binding("question_mark", "open_help_overlay(True)", "Help", show=False),
        Binding("f1", "open_help_overlay(False)", "Help", show=False),
    ]

    MODAL_CSS = """
    .modal-box {
        max-width: 112;
        max-height: 95%;
    }
    #lbl-drop-plan-summary {
        width: 100%;
        height: auto;
    }
    #drop-plan-warnings {
        height: auto;
        max-height: 5;
        overflow-y: auto;
        border: solid $warning;
        color: $warning;
        padding: 0 1;
        margin-bottom: 0;
    }
    #drop-plan-warnings.hidden {
        display: none;
    }
    #drop-plan-error-banner {
        width: 100%;
        height: auto;
        max-height: 4;
        overflow-y: auto;
        border: solid $error;
        background: $error 15%;
        color: $error;
        text-style: bold;
        padding: 0 1;
        margin-bottom: 0;
    }
    #drop-plan-error-banner.hidden {
        display: none;
    }
    #drop-plan-tree {
        height: auto;
        max-height: 6;
        overflow-y: auto;
        border: solid $secondary;
        padding: 0 1;
    }
    #drop-plan-items-table {
        height: 8;
        min-height: 6;
        max-height: 10;
        border: solid $accent;
        margin-top: 0;
        margin-bottom: 0;
    }
    #drop-plan-rationale {
        width: 100%;
        height: auto;
        max-height: 4;
        border: solid $primary;
        background: $surface;
        color: $text;
        padding: 0 1;
        margin-top: 0;
        margin-bottom: 0;
    }
    .plan-scope-row {
        width: 100%;
        height: auto;
        layout: grid;
        grid-size: 2;
        grid-columns: 1fr 1fr;
        grid-gutter: 0 1;
        margin-top: 0;
        margin-bottom: 0;
    }
    .plan-scope-row Button {
        width: 100%;
        min-width: 0;
        margin: 0;
    }
    .plan-policy-row {
        width: 100%;
        height: auto;
        layout: grid;
        grid-size: 4;
        grid-columns: 1fr 1fr 1fr 1fr;
        grid-gutter: 0 1;
        margin-top: 0;
        margin-bottom: 0;
    }
    .plan-policy-row Button {
        width: 100%;
        min-width: 0;
        margin: 0;
    }
    .plan-override-row {
        width: 100%;
        height: auto;
        margin-top: 0;
        margin-bottom: 0;
        align: left middle;
    }
    #select-plan-folder-override {
        width: 1fr;
        margin: 0 1 0 0;
    }
    #input-plan-folder-override {
        width: 1fr;
        margin: 0;
    }
    #btn-apply-folder-override {
        width: auto;
        min-width: 12;
        margin: 0 0 0 1;
    }
    .plan-rename-row {
        width: 100%;
        height: auto;
        margin-top: 0;
        margin-bottom: 0;
        align: left middle;
    }
    #input-plan-filename-override {
        width: 1fr;
        margin: 0;
    }
    #btn-apply-filename-override {
        width: auto;
        min-width: 12;
        margin: 0 0 0 1;
    }
    #lbl-drop-plan-hidden-note {
        width: 100%;
        color: $text-muted;
        height: auto;
        margin-top: 0;
        margin-bottom: 0;
    }
    #lbl-drop-plan-hidden-note.hidden {
        display: none;
    }
    #lbl-drop-plan-shortcuts {
        width: 100%;
        color: $text-muted;
        height: auto;
        margin-top: 0;
        margin-bottom: 0;
    }
    DropPlanConfirmModal {
        &.compact #drop-plan-tree {
            max-height: 4;
        }
        &.compact #drop-plan-items-table {
            height: 6;
            min-height: 4;
            max-height: 6;
        }
        &.compact .plan-scope-row Button,
        &.compact .plan-policy-row Button,
        &.compact .plan-override-row Button,
        &.compact .plan-rename-row Button,
        &.compact .button-row Button {
            height: 1;
            min-height: 1;
            border: none;
        }
        &.compact .plan-override-row Input,
        &.compact .plan-rename-row Input {
            height: 1;
            border: none;
        }
        &.narrow .plan-policy-row {
            grid-size: 2;
            grid-columns: 1fr 1fr;
        }
        &.narrow .plan-override-row {
            layout: vertical;
            height: auto;
        }
        &.narrow #select-plan-folder-override {
            width: 100%;
            margin: 0;
        }
        &.narrow #input-plan-folder-override {
            width: 100%;
            margin: 0;
        }
        &.narrow #btn-apply-folder-override {
            width: 100%;
            margin: 0;
        }
    }
    """

    def __init__(
        self,
        summary: str,
        plan_lines: list[str],
        *,
        warnings: list[str] | None = None,
        batch_plan: Any = None,
        coordinator: Any = None,
        flush_trash: bool = False,
        hidden_staged_count: int = 0,
    ):
        super().__init__()
        self.summary = summary
        self.plan_lines = list(plan_lines)
        self._base_warnings: list[str] = list(
            warnings
            if warnings is not None
            else (getattr(batch_plan, "warnings", None) or [])
        )
        self.warnings: list[str] = list(self._base_warnings)
        self.batch_plan = batch_plan
        self.coordinator = coordinator
        self.flush_trash = bool(flush_trash)
        self.hidden_staged_count = max(0, int(hidden_staged_count))
        self._selected_item_ids: set[str] = set()
        self._policy_scope: str = "selected"
        self._validation_error: str = ""
        self._cached_disk_folders: list[str] = []
        self._cached_disk_folders_key: tuple[str, ...] | None = None
        self._disk_folders_loaded: bool = False
        self._folder_scan_epoch: int = 0
        self._last_folder_picker_options: list[tuple[str, str]] | None = None
        self._table_item_ids: list[str] = []
        self._table_row_cache: dict[str, tuple[bool, str, str, str, str]] = {}
        self._table_keyed: bool = False

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        """Gate keyboard triage actions when batch_plan is absent or an input/select has focus."""
        if action == "toggle_row_selection" and (
            self.batch_plan is None or self._is_character_input_focused()
        ):
            return False
        if action in self.CHARACTER_ONLY_ACTIONS and self.batch_plan is None:
            return False
        return super().check_action(action, parameters)

    def _format_warnings_text(self) -> str:
        if not self.warnings:
            return ""
        return "\n".join(f"! {w}" for w in self.warnings)

    def _collect_destination_base_dirs(self) -> list[str]:
        """Collect unique normalized base directories referenced by the current batch plan."""
        base_dirs: set[str] = set()
        if self.batch_plan is not None:
            resolved_dest = getattr(self.batch_plan, "resolved_dest", None)
            if resolved_dest:
                base_dirs.add(os.path.normpath(str(resolved_dest)))
            for it in getattr(self.batch_plan, "items", None) or []:
                dbase = getattr(it, "dest_base_dir", None)
                if dbase:
                    base_dirs.add(os.path.normpath(str(dbase)))
        return sorted(base_dirs)

    @staticmethod
    def _scan_disk_destination_folders(
        base_dirs: list[str], settings: Any
    ) -> list[str]:
        """Scan up to two directory levels on disk for destination folder picker options."""
        folders: set[str] = set()
        scan_filter: Any = None
        with suppress(ImportError, AttributeError, TypeError):
            from app.core.scanner import ScanFilter

            scan_filter = ScanFilter.from_settings(settings=settings)

        discovered_on_disk = 0
        max_disk_folders = 60
        for bdir in base_dirs:
            if not bdir or not os.path.isdir(bdir):
                continue
            with suppress(OSError):
                for entry in sorted(os.scandir(bdir), key=lambda e: e.name.lower()):
                    if discovered_on_disk >= max_disk_folders:
                        break
                    if not entry.is_dir(follow_symlinks=False):
                        continue
                    if entry.name.startswith("."):
                        continue
                    if scan_filter is not None and scan_filter.is_protected(entry.path):
                        continue
                    rel_l1 = entry.name
                    folders.add(rel_l1)
                    discovered_on_disk += 1
                    with suppress(OSError):
                        for sub in sorted(
                            os.scandir(entry.path), key=lambda e: e.name.lower()
                        ):
                            if discovered_on_disk >= max_disk_folders:
                                break
                            if not sub.is_dir(follow_symlinks=False):
                                continue
                            if sub.name.startswith("."):
                                continue
                            if scan_filter is not None and scan_filter.is_protected(
                                sub.path
                            ):
                                continue
                            folders.add(f"{rel_l1}/{sub.name}")
                            discovered_on_disk += 1
        return sorted(folders)

    def _discover_destination_folder_options(self) -> list[tuple[str, str]]:
        """Merge cached disk destination folders with in-memory planned target folders."""
        base_dirs_key = tuple(self._collect_destination_base_dirs())
        cached_disk = (
            self._cached_disk_folders
            if self._cached_disk_folders_key is None
            or self._cached_disk_folders_key == base_dirs_key
            else []
        )
        folders: set[str] = {".", *cached_disk}
        if self.batch_plan is not None:
            for it in getattr(self.batch_plan, "items", None) or []:
                tf = str(getattr(it, "target_folder", "") or "").strip()
                if tf:
                    folders.add(tf.replace("\\", "/"))

        options: list[tuple[str, str]] = [("Root (.)", ".")]
        for folder in sorted(f for f in folders if f != "."):
            options.append((folder, folder))
        return options

    def _ensure_disk_folders_loaded(self) -> None:
        """Start or invalidate the background disk folder scan when base_dirs changes."""
        base_dirs = self._collect_destination_base_dirs()
        base_dirs_key = tuple(base_dirs)
        if self._cached_disk_folders_key == base_dirs_key and (
            self._disk_folders_loaded or not base_dirs
        ):
            return
        if self._cached_disk_folders_key != base_dirs_key:
            self._cached_disk_folders = []
            self._disk_folders_loaded = False
            self._cached_disk_folders_key = base_dirs_key
        if base_dirs:
            self._folder_scan_epoch += 1
            settings = getattr(self.coordinator, "settings", None)
            self._load_disk_folders_worker(self._folder_scan_epoch, base_dirs, settings)
        else:
            self._disk_folders_loaded = True

    @work(exclusive=True, thread=True, group="drop-plan-folders")
    def _load_disk_folders_worker(
        self, epoch: int, base_dirs: list[str], settings: Any
    ) -> None:
        """Scan disk destination folders once off the UI thread and apply if modal is open."""
        worker = get_current_worker()
        if worker.is_cancelled or epoch != self._folder_scan_epoch:
            return
        base_dirs_key = tuple(base_dirs)
        disk_folders = self._scan_disk_destination_folders(base_dirs, settings)
        if (
            worker.is_cancelled
            or epoch != self._folder_scan_epoch
            or not self.is_attached
        ):
            return
        app_ref = getattr(self, "app", None)
        if app_ref is not None:
            with suppress(RuntimeError):
                app_ref.call_from_thread(
                    self._apply_disk_folder_options,
                    epoch,
                    disk_folders,
                    base_dirs_key,
                )

    def _apply_disk_folder_options(
        self,
        epoch: int,
        disk_folders: list[str],
        base_dirs_key: tuple[str, ...] | None = None,
    ) -> None:
        """Cache disk destination folder options and refresh picker if modal is still active."""
        if not self.is_attached or epoch != self._folder_scan_epoch:
            return
        if (
            base_dirs_key is not None
            and self._cached_disk_folders_key is not None
            and base_dirs_key != self._cached_disk_folders_key
        ):
            return
        self._cached_disk_folders = list(disk_folders)
        if base_dirs_key is not None:
            self._cached_disk_folders_key = base_dirs_key
        self._disk_folders_loaded = True
        self._sync_folder_picker_options()

    @staticmethod
    def _format_rationale_markup(item: Any) -> str:
        """Format a compact routing rationale line for ``item``."""
        if item is None:
            return "[bold primary]Rationale:[/bold primary] No planned item selected."
        node_ref = getattr(item, "node_ref", None)
        info: dict[str, Any] = node_ref if isinstance(node_ref, dict) else {}

        parts: list[str] = []
        routing_src = info.get("routed_by")
        pol_prio = info.get("policy_priority")
        match_val = info.get("match") or info.get("keyword")
        pol_act = info.get("policy_action")
        dup_act = info.get("duplicate_action")

        if routing_src:
            src_label = format_routing_source_label(routing_src)
            segment = f"Routed by {src_label}"
            if match_val and str(match_val).strip().lower() != "none":
                if str(routing_src).strip().lower() == "clustering":
                    segment += f" (keywords: {match_val})"
                else:
                    segment += f" '{match_val}'"
            if pol_prio is not None:
                segment += f" (priority {pol_prio})"
            parts.append(segment)
        elif match_val and str(match_val).strip().lower() != "none":
            parts.append(f"Matched rule '{match_val}'")

        if pol_act:
            parts.append(f"Action: {format_policy_action_label(pol_act)}")
        elif dup_act:
            parts.append(f"Duplicate: {format_policy_action_label(dup_act)}")

        if getattr(item, "is_excluded", False):
            parts.append("Excluded")
        elif info.get("rename_source"):
            parts.append(f"Rename: {info.get('rename_source')}")

        tf = str(getattr(item, "target_folder", "") or "").strip()
        fn = str(getattr(item, "target_filename", "") or "").strip()
        if fn:
            dest_display = fn if tf in ("", ".") else f"{tf}/{fn}"
        else:
            dest_display = str(getattr(item, "dest_path", "") or "")

        lead = "; ".join(parts) if parts else "Planned destination"
        return (
            f"[bold primary]Rationale:[/bold primary] "
            f"{escape_textual_markup(lead)} -> "
            f"[bold]{escape_textual_markup(dest_display)}[/bold]"
        )

    def compose(self) -> ComposeResult:
        """Compose the plan preview, collision warnings, override controls, and action buttons."""
        with ModalBox(classes="modal-box"):
            yield Heading("Review DropZone Plan", level=1, classes="modal-title")
            with Vertical(classes="modal-body"):
                yield Label(self.summary, id="lbl-drop-plan-summary")
                warn_classes = "" if self.warnings else "hidden"
                yield Static(
                    self._format_warnings_text(),
                    id="drop-plan-warnings",
                    classes=warn_classes,
                    markup=False,
                )
                yield Static(
                    "",
                    id="drop-plan-error-banner",
                    classes="hidden",
                    markup=False,
                )
                yield Static(
                    "\n".join(self.plan_lines), id="drop-plan-tree", markup=False
                )
                if self.batch_plan is not None:
                    items_table = DataTable(id="drop-plan-items-table")
                    items_table.cursor_type = "row"
                    items_table.tooltip = (
                        "Planned drop items; press Space to select rows, A for all, "
                        "X to exclude, F for folder, R to rename, P to cycle policy"
                    )
                    yield items_table

                    yield Static(
                        self._format_rationale_markup(None),
                        id="drop-plan-rationale",
                        markup=True,
                    )

                    with Horizontal(classes="plan-scope-row"):
                        btn_scope_sel = Button(
                            "Scope: Selected (1)",
                            id="btn-policy-scope-selected",
                            variant="primary",
                        )
                        btn_scope_sel.tooltip = (
                            "Apply conflict policy buttons only to marked rows "
                            "(or the highlighted row when none are marked)"
                        )
                        yield btn_scope_sel

                        btn_scope_all = Button(
                            f"All ({len(getattr(self.batch_plan, 'items', []) or [])})",
                            id="btn-policy-scope-all",
                            variant="default",
                        )
                        btn_scope_all.tooltip = (
                            "Apply conflict policy buttons to every item in the batch"
                        )
                        yield btn_scope_all

                    with Horizontal(classes="plan-policy-row"):
                        btn_ren = Button(
                            "Policy: Rename",
                            id="btn-policy-rename",
                            variant="default",
                        )
                        btn_ren.tooltip = "Auto-rename colliding files while keeping clean filenames for higher queue priority"
                        yield btn_ren

                        btn_ovr = Button(
                            "Policy: Overwrite",
                            id="btn-policy-overwrite",
                            variant="warning",
                        )
                        btn_ovr.tooltip = "Overwrite colliding destination files (displaced originals are backed up for undo)"
                        yield btn_ovr

                        btn_skp = Button(
                            "Policy: Skip",
                            id="btn-policy-skip",
                            variant="default",
                        )
                        btn_skp.tooltip = (
                            "Skip moving files whose destination path already exists"
                        )
                        yield btn_skp

                        btn_exc = Button(
                            "Toggle Exclude",
                            id="btn-toggle-plan-exclude",
                            variant="error",
                        )
                        btn_exc.tooltip = "Exclude or re-include the selected file(s) from this drop execution"
                        yield btn_exc

                    with Horizontal(classes="plan-override-row"):
                        folder_options = self._discover_destination_folder_options()
                        self._last_folder_picker_options = list(folder_options)
                        folder_select: Select[str] = Select(
                            folder_options,
                            allow_blank=True,
                            prompt="Existing destination folder...",
                            id="select-plan-folder-override",
                        )
                        folder_select.tooltip = "Choose an existing destination folder for the selected item(s)"
                        yield folder_select

                        folder_inp = Input(
                            placeholder="Custom subfolder (e.g. Finance/Q1 or .)...",
                            id="input-plan-folder-override",
                        )
                        folder_inp.tooltip = (
                            "Enter a custom subfolder override for the selected item(s)"
                        )
                        yield folder_inp

                        btn_folder = Button(
                            "Set Folder",
                            id="btn-apply-folder-override",
                            variant="primary",
                        )
                        btn_folder.tooltip = "Apply the chosen or entered target folder override to the selected item(s)"
                        yield btn_folder

                    with Horizontal(classes="plan-rename-row"):
                        rename_inp = Input(
                            placeholder="Rename target filename for highlighted item...",
                            id="input-plan-filename-override",
                        )
                        rename_inp.tooltip = (
                            "Enter a new target filename for the highlighted item"
                        )
                        yield rename_inp

                        btn_rename = Button(
                            "Rename",
                            id="btn-apply-filename-override",
                            variant="default",
                        )
                        btn_rename.tooltip = (
                            "Apply the target filename rename to the highlighted item"
                        )
                        yield btn_rename

                    yield Label(
                        "[Space] Select  [A] All  [C] Clear  [X] Exclude  "
                        "[F] Folder  [R] Rename  [P] Policy  [Esc] Cancel",
                        id="lbl-drop-plan-shortcuts",
                        markup=False,
                    )

                hidden_note_text = (
                    f"Filtered run: {self.hidden_staged_count} hidden staged item(s) "
                    "will remain in DropZone after this batch."
                    if self.hidden_staged_count > 0
                    else ""
                )
                hidden_note_classes = "" if self.hidden_staged_count > 0 else "hidden"
                yield Label(
                    hidden_note_text,
                    id="lbl-drop-plan-hidden-note",
                    classes=hidden_note_classes,
                )

            with Horizontal(classes="button-row"):
                btn_cancel = Button("Cancel", id="btn-cancel-drop-plan")
                btn_cancel.tooltip = "Close without moving any files"
                yield btn_cancel
                btn_move = Button(
                    "Move Files", id="btn-confirm-drop-plan", variant="success"
                )
                btn_move.tooltip = "Move the files as shown. You can undo it with Ctrl+Z or History (Ctrl+Y)."
                yield btn_move

    def on_mount(self) -> None:
        """Populate item table and focus Cancel so Enter never moves files by accident."""
        super().on_mount()
        if self.batch_plan is not None:
            self._refresh_plan_view()
            self._ensure_disk_folders_loaded()
        elif self.flush_trash and "trash" in self.summary.lower():
            self._sync_confirm_button(trashed_count=1)
        self.query_one("#btn-cancel-drop-plan", Button).focus()

    @staticmethod
    def _item_action_kind(item: Any) -> str:
        """Classify a planned item as 'excluded', 'trash', 'stage', or 'move'."""
        if getattr(item, "is_excluded", False):
            return "excluded"
        node_ref = getattr(item, "node_ref", None)
        if isinstance(node_ref, dict):
            dup_act = str(node_ref.get("duplicate_action") or "").strip().lower()
            pol_act = str(node_ref.get("policy_action") or "").strip().lower()
            if dup_act == "trash" or pol_act == "trash":
                return "trash"
            if dup_act == "stage":
                return "stage"
        return "move"

    def _sync_confirm_button(self, *, trashed_count: int) -> None:
        """Update confirmation button label and variant based on active trash count."""
        with suppress(NoMatches):
            confirm_btn = self.query_one("#btn-confirm-drop-plan", Button)
            if trashed_count > 0:
                confirm_btn.label = "Move & Trash Files"
                confirm_btn.variant = "warning"
            else:
                confirm_btn.label = "Move Files"
                confirm_btn.variant = "success"

    def _selected_plan_item(self) -> Any:
        if self.batch_plan is None or not getattr(self.batch_plan, "items", None):
            return None
        try:
            table = self.query_one("#drop-plan-items-table", DataTable)
            row_idx = table.cursor_row
        except _UI_QUERY_ERRORS:
            row_idx = 0
        items = list(self.batch_plan.items)
        if row_idx is not None and 0 <= row_idx < len(items):
            return items[row_idx]
        return items[0] if items else None

    def _target_plan_items(self) -> list[Any]:
        """Return marked items when a selection exists, or the single highlighted item."""
        if self.batch_plan is None or not getattr(self.batch_plan, "items", None):
            return []
        items = list(self.batch_plan.items)
        marked = [it for it in items if it.item_id in self._selected_item_ids]
        if marked:
            return marked
        sel = self._selected_plan_item()
        return [sel] if sel is not None else []

    def _sync_scope_buttons(self) -> None:
        """Update policy scope toggle labels and active button styling."""
        if self.batch_plan is None:
            return
        total_count = len(getattr(self.batch_plan, "items", []) or [])
        target_count = len(self._target_plan_items())
        with suppress(NoMatches):
            btn_sel = self.query_one("#btn-policy-scope-selected", Button)
            btn_all = self.query_one("#btn-policy-scope-all", Button)
            btn_sel.label = f"Scope: Selected ({target_count})"
            btn_all.label = f"All ({total_count})"
            if self._policy_scope == "selected":
                btn_sel.variant = "primary"
                btn_all.variant = "default"
            else:
                btn_sel.variant = "default"
                btn_all.variant = "primary"

    def _sync_highlighted_item_details(self, *, sync_rename_input: bool = True) -> None:
        """Update the routing rationale panel and rename input for the highlighted row."""
        item = self._selected_plan_item()
        with suppress(NoMatches):
            self.query_one("#drop-plan-rationale", Static).update(
                self._format_rationale_markup(item)
            )
        if sync_rename_input:
            with suppress(NoMatches):
                rename_inp = self.query_one("#input-plan-filename-override", Input)
                if not rename_inp.has_focus:
                    rename_inp.value = (
                        str(getattr(item, "target_filename", "") or "")
                        if item is not None
                        else ""
                    )

    def _sync_folder_picker_options(self) -> None:
        """Refresh the destination folder picker options while keeping current choice if valid."""
        if (
            self.is_attached
            and self._cached_disk_folders_key is not None
            and tuple(self._collect_destination_base_dirs())
            != self._cached_disk_folders_key
        ):
            self._ensure_disk_folders_loaded()
        with suppress(NoMatches):
            folder_select = self.query_one("#select-plan-folder-override", Select)
            options = self._discover_destination_folder_options()
            if self._last_folder_picker_options == options:
                return
            prev_val = None if folder_select.is_blank() else folder_select.value
            valid_values = {val for _lbl, val in options}
            folder_select.set_options(options)
            self._last_folder_picker_options = list(options)
            if prev_val is not None and prev_val in valid_values:
                folder_select.value = prev_val

    @staticmethod
    def _format_sel_cell(is_marked: bool) -> Text:
        """Format the fixed-width selection indicator cell."""
        return Text("[x]", style="bold cyan") if is_marked else Text("[ ]", style="dim")

    def _build_plan_row_cells(
        self, it: Any
    ) -> tuple[
        tuple[Text, str | Text, str, str, str],
        tuple[bool, str, str, str, str],
    ]:
        """Build rendered cells and a lightweight comparison signature for a plan item."""
        is_marked = it.item_id in self._selected_item_ids
        sel_cell = self._format_sel_cell(is_marked)
        kind = self._item_action_kind(it)
        if kind == "excluded":
            state: str | Text = Text("Excluded", style="dim")
            state_sig = "excluded"
            target_col = it.target_folder
        elif kind == "trash":
            state = Text("Trash", style="bold red")
            state_sig = "trash"
            target_col = "Trash"
        elif kind == "stage":
            state = Text("Stage", style="bold cyan")
            state_sig = "stage"
            target_col = "Staged"
        elif it.has_collision:
            state = Text("Collision", style="bold yellow")
            state_sig = "collision"
            target_col = it.target_folder
        else:
            state = Text("Include", style="green")
            state_sig = "include"
            target_col = it.target_folder
        src_name = os.path.basename(it.source_path)
        tgt_name = str(getattr(it, "target_filename", "") or src_name)
        file_col = f"{src_name} -> {tgt_name}" if tgt_name != src_name else src_name
        file_cell = escape_textual_markup(file_col)
        target_cell = escape_textual_markup(target_col)
        policy_cell = it.conflict_policy
        return (
            (sel_cell, state, file_cell, target_cell, policy_cell),
            (is_marked, state_sig, file_cell, target_cell, policy_cell),
        )

    def _sync_plan_table(self, table: DataTable) -> None:
        """Update #drop-plan-items-table cells in place when item IDs are unchanged."""
        items = list(self.batch_plan.items)
        item_ids = [it.item_id for it in items]
        can_update_in_place = (
            self._table_keyed
            and item_ids == self._table_item_ids
            and table.row_count == len(item_ids)
            and len(table.columns) == len(_PLAN_TABLE_COLUMNS)
        )
        if can_update_in_place:
            for it in items:
                cells, sig = self._build_plan_row_cells(it)
                prev = self._table_row_cache.get(it.item_id)
                if prev is None or prev[0] != sig[0]:
                    table.update_cell(it.item_id, "sel", cells[0], update_width=False)
                if prev is None or prev[1] != sig[1]:
                    table.update_cell(it.item_id, "state", cells[1], update_width=True)
                if prev is None or prev[2] != sig[2]:
                    table.update_cell(it.item_id, "file", cells[2], update_width=True)
                if prev is None or prev[3] != sig[3]:
                    table.update_cell(
                        it.item_id, "target_folder", cells[3], update_width=True
                    )
                if prev is None or prev[4] != sig[4]:
                    table.update_cell(it.item_id, "policy", cells[4], update_width=True)
                self._table_row_cache[it.item_id] = sig
            return

        prev_cursor = table.cursor_row or 0
        table.clear(columns=True)
        for col_key, col_label in _PLAN_TABLE_COLUMNS:
            table.add_column(col_label, key=col_key)

        has_unique_ids = len(item_ids) == len(set(item_ids))
        new_cache: dict[str, tuple[bool, str, str, str, str]] = {}
        for it in items:
            cells, sig = self._build_plan_row_cells(it)
            if has_unique_ids:
                table.add_row(*cells, key=it.item_id)
                new_cache[it.item_id] = sig
            else:
                table.add_row(*cells)

        if has_unique_ids:
            self._table_item_ids = item_ids
            self._table_row_cache = new_cache
            self._table_keyed = True
        else:
            self._table_item_ids = []
            self._table_row_cache = {}
            self._table_keyed = False

        if items:
            table.move_cursor(row=min(prev_cursor, len(items) - 1))

    def _update_selection_cells(self, item_ids: Iterable[str]) -> bool:
        """Fast-path update of only the 'sel' column for toggled item IDs."""
        if self.batch_plan is None or not self._table_keyed:
            return False
        current_ids = [it.item_id for it in self.batch_plan.items]
        if current_ids != self._table_item_ids:
            return False
        try:
            table = self.query_one("#drop-plan-items-table", DataTable)
        except NoMatches:
            return True
        if table.row_count != len(self._table_item_ids) or len(table.columns) != len(
            _PLAN_TABLE_COLUMNS
        ):
            return False
        for item_id in item_ids:
            prev = self._table_row_cache.get(item_id)
            if prev is None:
                continue
            is_marked = item_id in self._selected_item_ids
            if prev[0] == is_marked:
                continue
            table.update_cell(
                item_id, "sel", self._format_sel_cell(is_marked), update_width=False
            )
            self._table_row_cache[item_id] = (
                is_marked,
                prev[1],
                prev[2],
                prev[3],
                prev[4],
            )
        return True

    def _refresh_plan_view(self) -> None:
        """Synchronize summary, warnings, plan lines, and interactive item table from batch_plan."""
        trashed_count = 0
        if self.batch_plan is not None:
            valid_ids = {it.item_id for it in self.batch_plan.items}
            self._selected_item_ids.intersection_update(valid_ids)
            base_warnings = list(getattr(self.batch_plan, "warnings", None) or [])
            self.plan_lines = list(
                getattr(self.batch_plan, "plan_lines", None) or self.plan_lines
            )
            move_items: list[Any] = []
            staged_count = 0
            for it in self.batch_plan.items:
                kind = self._item_action_kind(it)
                if kind == "trash":
                    trashed_count += 1
                elif kind == "stage":
                    staged_count += 1
                elif kind == "move":
                    move_items.append(it)

            effective_warnings = list(base_warnings)
            if trashed_count > 0:
                trash_warning = (
                    f"{trashed_count} file(s) will be sent to Trash on confirmation."
                    if self.flush_trash
                    else f"{trashed_count} file(s) will be staged for Trash on confirmation."
                )
                if trash_warning not in effective_warnings:
                    effective_warnings.append(trash_warning)
            self.warnings = effective_warnings

            folders = {(it.dest_base_dir, it.target_folder) for it in move_items}
            dup_parts: list[str] = []
            if staged_count > 0:
                dup_parts.append(f"{staged_count} staged")
            if trashed_count > 0:
                dup_parts.append(
                    f"{trashed_count} trashed"
                    if self.flush_trash
                    else f"{trashed_count} staged for trash"
                )
            dup_note = f" ({', '.join(dup_parts)})" if dup_parts else ""
            warn_suffix = (
                f" ({len(self.warnings)} warning(s) detected)" if self.warnings else ""
            )
            self.summary = (
                f"Move {len(move_items)} file(s) into {len(folders)} folder(s)"
                f"{dup_note}?{warn_suffix} "
                f"[Conflict policy: {self.batch_plan.conflict_policy}] "
                "Nothing has been moved yet."
            )

        with suppress(*_UI_QUERY_ERRORS):
            self.query_one("#lbl-drop-plan-summary", Label).update(self.summary)

        with suppress(*_UI_QUERY_ERRORS):
            warn_widget = self.query_one("#drop-plan-warnings", Static)
            warn_widget.update(self._format_warnings_text())
            if self.warnings:
                warn_widget.remove_class("hidden")
            else:
                warn_widget.add_class("hidden")

        with suppress(*_UI_QUERY_ERRORS):
            self.query_one("#drop-plan-tree", Static).update("\n".join(self.plan_lines))

        if self.batch_plan is not None:
            self._sync_confirm_button(trashed_count=trashed_count)
            with suppress(*_UI_QUERY_ERRORS):
                table = self.query_one("#drop-plan-items-table", DataTable)
                self._sync_plan_table(table)
            self._sync_scope_buttons()
            self._sync_folder_picker_options()
            self._sync_highlighted_item_details()

    def _show_validation_error(self, message: str) -> None:
        """Display a sanitized inline validation error banner and announce it."""
        clean_msg = sanitize_notification_text(message)
        self._validation_error = clean_msg
        with suppress(NoMatches):
            banner = self.query_one("#drop-plan-error-banner", Static)
            banner.update(clean_msg)
            banner.remove_class("hidden")
        self.announce(clean_msg, priority="assertive")

    def _clear_validation_error(self) -> None:
        """Clear and hide the inline validation error banner."""
        self._validation_error = ""
        with suppress(NoMatches):
            banner = self.query_one("#drop-plan-error-banner", Static)
            banner.update("")
            banner.add_class("hidden")

    def toggle_row_selection(self) -> None:
        """Toggle multi-row selection state for the currently highlighted plan item."""
        if self.batch_plan is None:
            return
        sel = self._selected_plan_item()
        if sel is None:
            return
        if sel.item_id in self._selected_item_ids:
            self._selected_item_ids.discard(sel.item_id)
            verb = "Deselected"
        else:
            self._selected_item_ids.add(sel.item_id)
            verb = "Selected"
        self._clear_validation_error()
        if self._update_selection_cells((sel.item_id,)):
            self._sync_scope_buttons()
        else:
            self._refresh_plan_view()
        self.announce(
            f"{verb} '{os.path.basename(sel.source_path)}' "
            f"({len(self._selected_item_ids)} selected)."
        )

    def select_all_rows(self) -> None:
        """Mark all planned items in the table as selected."""
        if self.batch_plan is None or not getattr(self.batch_plan, "items", None):
            return
        all_ids = [it.item_id for it in self.batch_plan.items]
        changed_ids = [
            item_id for item_id in all_ids if item_id not in self._selected_item_ids
        ]
        self._selected_item_ids = set(all_ids)
        self._clear_validation_error()
        if self._update_selection_cells(changed_ids):
            self._sync_scope_buttons()
        else:
            self._refresh_plan_view()
        self.announce(f"Selected all {len(self._selected_item_ids)} item(s).")

    def clear_row_selection(self) -> None:
        """Clear all multi-row selection marks."""
        if self.batch_plan is None:
            return
        changed_ids = list(self._selected_item_ids)
        self._selected_item_ids.clear()
        self._clear_validation_error()
        if self._update_selection_cells(changed_ids):
            self._sync_scope_buttons()
        else:
            self._refresh_plan_view()
        self.announce("Cleared row selection.")

    def set_policy_scope(self, scope: str) -> None:
        """Switch conflict policy scope between 'selected' and 'all'."""
        norm = str(scope).strip().lower()
        if norm not in ("selected", "all"):
            return
        self._policy_scope = norm
        self._clear_validation_error()
        self._sync_scope_buttons()
        label = "Selected" if norm == "selected" else "All"
        self.announce(f"Conflict policy scope set to {label}.")

    def set_conflict_policy(self, policy: str, *, selected_only: bool = False) -> None:
        """Apply ``policy`` ('rename', 'overwrite', 'skip') globally or to targeted item(s)."""
        if self.batch_plan is None or self.coordinator is None:
            return
        if selected_only:
            targets = self._target_plan_items()
            if not targets:
                return
            self.coordinator.apply_user_overrides(
                self.batch_plan,
                item_overrides={
                    it.item_id: {"conflict_policy": policy} for it in targets
                },
            )
            self._clear_validation_error()
            self._refresh_plan_view()
            self.announce(
                f"Set conflict policy to '{policy}' for {len(targets)} item(s)."
            )
        else:
            self.coordinator.apply_user_overrides(
                self.batch_plan, conflict_policy=policy
            )
            self._clear_validation_error()
            self._refresh_plan_view()
            self.announce(f"Set drop conflict policy to '{policy}'.")

    def toggle_selected_exclusion(self) -> None:
        """Toggle ``is_excluded`` on marked plan items (or the highlighted item)."""
        if self.batch_plan is None or self.coordinator is None:
            return
        targets = self._target_plan_items()
        if not targets:
            return
        new_excl = any(not bool(it.is_excluded) for it in targets)
        self.coordinator.apply_user_overrides(
            self.batch_plan,
            item_overrides={it.item_id: {"is_excluded": new_excl} for it in targets},
        )
        self._clear_validation_error()
        self._refresh_plan_view()
        verb = "Excluded" if new_excl else "Included"
        if len(targets) == 1:
            self.announce(f"{verb} '{os.path.basename(targets[0].source_path)}'.")
        else:
            self.announce(f"{verb} {len(targets)} item(s).")

    def _resolve_folder_override_input(self) -> str:
        """Combine destination folder picker selection and custom subfolder input."""
        custom_val = ""
        try:
            inp = self.query_one("#input-plan-folder-override", Input)
            custom_val = inp.value.strip()
        except _UI_QUERY_ERRORS:
            custom_val = ""

        picked_val = ""
        with suppress(NoMatches):
            folder_select = self.query_one("#select-plan-folder-override", Select)
            if not folder_select.is_blank() and folder_select.value is not None:
                picked_val = str(folder_select.value).strip()

        if custom_val and picked_val and picked_val != ".":
            if os.path.isabs(custom_val) or custom_val == ".":
                return custom_val
            return f"{picked_val}/{custom_val}"
        return custom_val or picked_val

    def apply_folder_override(self, folder: str | None = None) -> None:
        """Override the target category folder of marked plan item(s) (or highlighted item)."""
        if self.batch_plan is None or self.coordinator is None:
            return
        targets = self._target_plan_items()
        if not targets:
            return
        raw_folder = (
            folder.strip()
            if folder is not None
            else self._resolve_folder_override_input()
        )
        if not raw_folder:
            return
        try:
            self.coordinator.apply_user_overrides(
                self.batch_plan,
                item_overrides={
                    it.item_id: {"target_folder": raw_folder} for it in targets
                },
            )
            with suppress(*_UI_QUERY_ERRORS):
                self.query_one("#input-plan-folder-override", Input).value = ""
            self._clear_validation_error()
            self._refresh_plan_view()
            if len(targets) == 1:
                self.announce(
                    f"Overrode folder for '{os.path.basename(targets[0].source_path)}' to '{raw_folder}'."
                )
            else:
                self.announce(
                    f"Overrode folder for {len(targets)} item(s) to '{raw_folder}'."
                )
        except (ValueError, PermissionError) as exc:
            self._show_validation_error(f"Invalid folder override: {exc}")

    def apply_filename_override(self, filename: str | None = None) -> None:
        """Override the target filename of the currently highlighted plan item."""
        if self.batch_plan is None or self.coordinator is None:
            return
        sel = self._selected_plan_item()
        if sel is None:
            return
        raw_fn = filename.strip() if filename is not None else ""
        if filename is None:
            with suppress(NoMatches):
                raw_fn = self.query_one(
                    "#input-plan-filename-override", Input
                ).value.strip()
        if not raw_fn:
            self._show_validation_error(
                "Invalid filename override: filename cannot be empty."
            )
            return
        try:
            self.coordinator.apply_user_overrides(
                self.batch_plan,
                item_overrides={sel.item_id: {"target_filename": raw_fn}},
            )
            self._clear_validation_error()
            self._refresh_plan_view()
            self.announce(
                f"Renamed target filename for '{os.path.basename(sel.source_path)}' to '{raw_fn}'."
            )
        except (ValueError, PermissionError) as exc:
            self._show_validation_error(f"Invalid filename override: {exc}")

    @on(DataTable.RowHighlighted, "#drop-plan-items-table")
    def _on_plan_row_highlighted(self, _event: DataTable.RowHighlighted) -> None:
        self._sync_highlighted_item_details()
        self._sync_scope_buttons()

    @on(Button.Pressed, "#btn-policy-scope-selected")
    def _on_scope_selected(self) -> None:
        self.set_policy_scope("selected")

    @on(Button.Pressed, "#btn-policy-scope-all")
    def _on_scope_all(self) -> None:
        self.set_policy_scope("all")

    @on(Button.Pressed, "#btn-policy-rename")
    def _on_policy_rename(self) -> None:
        self.set_conflict_policy(
            "rename", selected_only=self._policy_scope == "selected"
        )

    @on(Button.Pressed, "#btn-policy-overwrite")
    def _on_policy_overwrite(self) -> None:
        self.set_conflict_policy(
            "overwrite", selected_only=self._policy_scope == "selected"
        )

    @on(Button.Pressed, "#btn-policy-skip")
    def _on_policy_skip(self) -> None:
        self.set_conflict_policy("skip", selected_only=self._policy_scope == "selected")

    @on(Button.Pressed, "#btn-toggle-plan-exclude")
    def _on_toggle_exclude(self) -> None:
        self.toggle_selected_exclusion()

    @on(Button.Pressed, "#btn-apply-folder-override")
    def _on_apply_folder_override(self) -> None:
        self.apply_folder_override()

    @on(Input.Submitted, "#input-plan-folder-override")
    def _on_submit_folder_override(self, event: Input.Submitted) -> None:
        if event.value.strip():
            self.apply_folder_override()

    @on(Button.Pressed, "#btn-apply-filename-override")
    def _on_apply_filename_override(self) -> None:
        self.apply_filename_override()

    @on(Input.Submitted, "#input-plan-filename-override")
    def _on_submit_filename_override(self, event: Input.Submitted) -> None:
        self.apply_filename_override(event.value.strip())

    def action_toggle_row_selection(self) -> None:
        """Keyboard action (Space): toggle selection on the highlighted row."""
        self.toggle_row_selection()

    def action_select_all_rows(self) -> None:
        """Keyboard action (a): select all planned rows."""
        self.select_all_rows()

    def action_clear_row_selection(self) -> None:
        """Keyboard action (c): clear all row selection marks."""
        self.clear_row_selection()

    def action_toggle_exclude(self) -> None:
        """Keyboard action (x): toggle exclusion for targeted row(s)."""
        self.toggle_selected_exclusion()

    def action_focus_folder_override(self) -> None:
        """Keyboard action (f): focus the custom folder override input."""
        with suppress(NoMatches):
            self.query_one("#input-plan-folder-override", Input).focus()

    def action_focus_filename_rename(self) -> None:
        """Keyboard action (r): focus the per-item filename rename input."""
        self._sync_highlighted_item_details(sync_rename_input=True)
        with suppress(NoMatches):
            self.query_one("#input-plan-filename-override", Input).focus()

    def action_cycle_conflict_policy(self) -> None:
        """Keyboard action (p): cycle conflict policy for the current scope."""
        if self.batch_plan is None or self.coordinator is None:
            return
        selected_only = self._policy_scope == "selected"
        if selected_only:
            targets = self._target_plan_items()
            if not targets:
                return
            current_pol = str(
                getattr(targets[0], "conflict_policy", "rename") or "rename"
            ).lower()
        else:
            current_pol = str(
                getattr(self.batch_plan, "conflict_policy", "rename") or "rename"
            ).lower()
        try:
            next_idx = (_CONFLICT_POLICY_CYCLE.index(current_pol) + 1) % len(
                _CONFLICT_POLICY_CYCLE
            )
        except ValueError:
            next_idx = 0
        self.set_conflict_policy(
            _CONFLICT_POLICY_CYCLE[next_idx], selected_only=selected_only
        )

    @on(Button.Pressed, "#btn-confirm-drop-plan")
    def action_confirm(self) -> None:
        """Confirm the moves."""
        if self.batch_plan is not None:
            active_items = [
                it
                for it in self.batch_plan.items
                if not getattr(it, "is_excluded", False)
            ]
            if not active_items:
                self._show_validation_error(
                    "All items are excluded; cancel or include at least one item."
                )
                return
        self.dismiss(True)

    @on(Button.Pressed, "#btn-cancel-drop-plan")
    def action_cancel(self) -> None:
        """Cancel without moving anything."""
        self.dismiss(False)


class DropZoneModal(ResponsiveModalScreen[dict[str, Any] | None]):
    """Floating overlay modal dialog for quick drag-and-drop or paste file triage."""

    HELP_URL = f"{TROUBLESHOOTING_URL}#dropzone-errors"
    _STAGING_TABLE_COLUMNS = ("Status", "Filename", "Extension", "Size", "Full Path")

    BINDINGS = [
        Binding("escape", "cancel", "Cancel dialog", show=True),
        Binding("question_mark", "open_help_overlay(True)", "Help", show=False),
        Binding("f1", "open_help_overlay(False)", "Help", show=False),
    ]

    MODAL_CSS = """
    .modal-box {
        border: double $accent;
        width: 92%;
        max-width: 100;
        min-width: 40;
        max-height: 95%;
    }
    .modal-title {
        margin-bottom: 0;
    }
    .dropzone-target {
        border: dashed $primary;
        background: $surface;
        padding: 0 1;
        margin-top: 0;
        margin-bottom: 0;
        align: center middle;
        height: auto;
    }
    .dropzone-instructions {
        text-style: bold;
        color: $primary;
        text-align: center;
        margin-bottom: 0;
    }
    .dropzone-subinstructions {
        color: $text-muted;
        text-align: center;
    }
    #input-queue-filter {
        margin-top: 0;
        margin-bottom: 0;
    }
    .dest-row {
        width: 100%;
        height: auto;
        margin-top: 0;
        margin-bottom: 0;
        align: left middle;
    }
    #input-dest-dir {
        width: 1fr;
        margin-top: 0;
        margin-bottom: 0;
    }
    #btn-browse-dest {
        width: auto;
        min-width: 12;
        margin: 0 0 0 1;
    }
    .dropzone-split-container {
        height: auto;
        min-height: 7;
        layout: horizontal;
        margin-top: 0;
        margin-bottom: 0;
    }
    #dropzone-staging-table {
        width: 60%;
        height: 7;
        min-height: 6;
        margin-top: 0;
        margin-bottom: 0;
        border: solid $accent;
    }
    #dropzone-metadata-preview {
        width: 40%;
        height: 7;
        min-height: 6;
        border: solid $primary;
        background: $surface;
        padding: 0 1;
        margin-left: 1;
        overflow-x: hidden;
        overflow-y: auto;
    }
    .preview-header {
        text-style: bold;
        color: $accent;
        margin-bottom: 0;
    }
    .preview-field {
        color: $text;
    }
    .status-text {
        color: $accent;
        margin-top: 0;
        margin-bottom: 0;
        text-style: italic;
    }
    .button-row {
        margin-top: 0;
    }
    #btn-process {
        width: auto;
        min-width: 16;
    }
    .queue-row {
        width: 100%;
        margin-top: 0;
        layout: grid;
        grid-size: 3;
        grid-columns: 1fr 1fr 1fr;
        grid-gutter: 0 1;
        height: auto;
    }
    .queue-row Button {
        width: 100%;
        min-width: 0;
        margin: 0;
    }
    Button:focus, Input:focus, DataTable:focus {
        border: heavy $accent;
        text-style: bold;
    }
    DropZoneModal {
        background: rgba(0, 0, 0, 0.7);
        &.compact .modal-box, &.narrow .modal-box {
            width: 98%;
            max-height: 96%;
        }
        &.compact .dropzone-target {
            border: none;
            padding: 0;
        }
        &.compact .dropzone-subinstructions {
            display: none;
        }
        &.compact Input, &.compact Input:focus {
            height: 1;
            border: none;
        }
        &.compact .dest-row Button {
            height: 1;
            min-height: 1;
            border: none;
            min-width: 10;
        }
        &.compact .dropzone-split-container {
            min-height: 6;
        }
        &.compact #dropzone-staging-table {
            height: 6;
            min-height: 6;
        }
        &.compact #dropzone-metadata-preview {
            height: 6;
            min-height: 6;
        }
        &.compact .button-row Button {
            height: 1;
            min-height: 1;
            border: none;
        }
        &.compact .queue-row Button {
            height: 1;
            min-height: 1;
            border: none;
            padding: 0;
        }
        &.narrow .dropzone-split-container {
            layout: vertical;
            min-height: 0;
        }
        &.narrow #dropzone-staging-table {
            width: 100%;
            height: 6;
            min-height: 6;
        }
        &.narrow #dropzone-metadata-preview {
            width: 100%;
            height: 4;
            min-height: 4;
            margin-left: 0;
            margin-top: 0;
        }
        &.narrow .queue-row {
            grid-size: 2;
            grid-columns: 1fr 1fr;
        }
        &.narrow .button-row Button {
            min-width: 0;
            padding: 0 1;
        }
    }
    """

    def __init__(
        self,
        settings: Any = None,
        base_dir: str | None = None,
        initial_paths: list[str] | None = None,
        initial_dest_dir: str | None = None,
    ):
        super().__init__()
        self.settings = settings
        self.base_dir = base_dir
        self.initial_dest_dir = initial_dest_dir
        self.initial_paths: list[str] = list(initial_paths) if initial_paths else []
        self.processed_result: dict[str, Any] | None = None
        self.staged_items: list[dict[str, Any]] = []
        self._staged_by_path: dict[str, dict[str, Any]] = {}
        self._coordinator: Any | None = None
        self._pending_batch_plan: Any | None = None
        self._pending_drop: list[dict[str, Any]] = []
        self._submitted_paths: set[str] = set()
        self._last_completed_result: dict[str, Any] | None = None
        self._staging_lock = threading.Lock()
        self._pending_stage_raw_items: list[str] = []
        self._staging_cancel_event = threading.Event()
        self._staging_active: bool = False
        self._pending_triage_after_staging: bool = False
        self._pending_triage_dest_dir: str | None = None
        self._drop_plan_epoch: int = 0

    def compose(self) -> ComposeResult:
        """Compose floating dropzone modal overlay controls."""
        with ModalBox(classes="modal-box"):
            yield Heading(
                "Floating DropZone - Quick File Triage",
                level=1,
                classes="modal-title",
                id="modal-title",
            )
            with Vertical(classes="modal-body"):
                with Vertical(classes="dropzone-target"):
                    yield Label(
                        "📥 Drop or Paste File / Folder Paths Here",
                        classes="dropzone-instructions",
                    )
                    yield Label(
                        "Drag items onto terminal or paste absolute file paths to organize automatically",
                        classes="dropzone-subinstructions",
                    )
                inp = Input(
                    placeholder="Paste or drop file / directory paths here...",
                    id="input-drop-paths",
                )
                inp.tooltip = "Enter or drop target file or folder paths to trigger automated sorting"
                yield inp

                with Horizontal(classes="dest-row"):
                    dest_inp = Input(
                        value=self.initial_dest_dir or "",
                        placeholder="Destination folder (optional, leave blank to sort in place)...",
                        id="input-dest-dir",
                    )
                    dest_inp.tooltip = (
                        "Destination directory where sorted files will be placed "
                        "(leave empty to sort each item inside its own folder)"
                    )
                    yield dest_inp

                    btn_browse = Button(
                        "Browse", id="btn-browse-dest", variant="default"
                    )
                    btn_browse.tooltip = (
                        "Browse for a destination directory using native folder dialog"
                    )
                    yield btn_browse

                filter_inp = Input(
                    placeholder="Filter staged queue...",
                    id="input-queue-filter",
                )
                filter_inp.tooltip = "Filter staged queue items by typing keywords (filename, path, status, extension)"
                yield filter_inp

                with Container(classes="dropzone-split-container"):
                    table = DataTable(id="dropzone-staging-table")
                    table.cursor_type = "row"
                    table.tooltip = (
                        "Interactive staging queue displaying file status and details"
                    )
                    yield table

                    with Vertical(id="dropzone-metadata-preview"):
                        yield Label("📋 Metadata Preview", classes="preview-header")
                        yield Label(
                            "Path: N/A", id="preview-path", classes="preview-field"
                        )
                        yield Label(
                            "Size: N/A", id="preview-size", classes="preview-field"
                        )
                        yield Label(
                            "Modified: N/A", id="preview-mtime", classes="preview-field"
                        )
                        yield Label(
                            "Status: N/A", id="preview-status", classes="preview-field"
                        )

                with Horizontal(classes="queue-row"):
                    btn_filter = Button(
                        "Filter Unsupported",
                        id="btn-filter-unsupported",
                        variant="warning",
                    )
                    btn_filter.tooltip = (
                        "Remove unsupported file formats from the queue"
                    )
                    yield btn_filter

                    btn_remove = Button(
                        "Remove Item", id="btn-remove-item", variant="error"
                    )
                    btn_remove.tooltip = (
                        "Remove the selected row from the staging table"
                    )
                    yield btn_remove

                    btn_up = Button("Move Up", id="btn-move-up", variant="default")
                    btn_up.tooltip = "Move selected item up in queue priority"
                    yield btn_up

                    btn_down = Button(
                        "Move Down", id="btn-move-down", variant="default"
                    )
                    btn_down.tooltip = "Move selected item down in queue priority"
                    yield btn_down

                    btn_clear = Button(
                        "Clear Queue", id="btn-clear-queue", variant="default"
                    )
                    btn_clear.tooltip = "Clear all staged items from the modal"
                    yield btn_clear

                status_lbl = Label(
                    "Ready. Drop or enter paths above.",
                    id="dropzone-status",
                    classes="status-text",
                )
                status_lbl.tooltip = (
                    "Live visual progress indicators and classification status messages"
                )
                yield status_lbl

            with Horizontal(classes="button-row"):
                btn_cancel = Button("Cancel", id="btn-cancel", variant="default")
                btn_cancel.tooltip = "Cancel dropzone triage operation and close dialog"
                yield btn_cancel

                btn_help = Button("Help", id="btn-help", variant="warning")
                btn_help.tooltip = (
                    "Open troubleshooting documentation for dropzone errors"
                )
                yield btn_help

                btn_process = Button("Sort Items", id="btn-process", variant="primary")
                btn_process.tooltip = (
                    "Start automated classification and relocation on dropped paths"
                )
                yield btn_process

    def _format_size(self, size_bytes: int) -> str:
        """Format size in bytes to human readable string."""
        if size_bytes <= 0:
            return "0 B"
        units = ["B", "KB", "MB", "GB", "TB"]
        size = float(size_bytes)
        idx = 0
        while size >= 1024.0 and idx < len(units) - 1:
            size /= 1024.0
            idx += 1
        if idx == 0:
            return f"{int(size)} B"
        return f"{size:.1f} {units[idx]}"

    def get_filter_query(self) -> str:
        """Get lowercase trimmed search query from input-queue-filter field."""
        try:
            inp = self.query_one("#input-queue-filter", Input)
            return inp.value.strip().lower()
        except _UI_QUERY_ERRORS:
            return ""

    def _rebuild_staged_index(self) -> None:
        """Rebuild the persistent path-to-entry index from ``self.staged_items``."""
        self._staged_by_path = {
            item["path"]: item for item in self.staged_items if "path" in item
        }

    @staticmethod
    def _matches_filter_query(item: dict[str, Any], query: str) -> bool:
        """Return True when ``item`` matches the normalized search query."""
        if not query:
            return True
        return (
            query in item["filename"].lower()
            or query in item["path"].lower()
            or query in item["extension"].lower()
            or query in item["status"].lower()
            or query in str(item.get("error") or "").lower()
        )

    def get_filtered_items(self) -> list[dict[str, Any]]:
        """Return list of staged items filtered by search query."""
        query = self.get_filter_query()
        if not query:
            return list(self.staged_items)
        return [
            item
            for item in self.staged_items
            if self._matches_filter_query(item, query)
        ]

    @staticmethod
    def _norm_path(path: str) -> str:
        """Normalize a filesystem path for stable deduplication and pruning."""
        return os.path.normcase(os.path.abspath(path))

    def _update_filter_controls(self, *, update_status: bool = False) -> None:
        """Keep #btn-process label and optional status text synchronized with active queue filter."""
        query = self.get_filter_query()
        total = len(self.staged_items)
        if not query and not update_status:
            with suppress(NoMatches):
                btn_process = self.query_one("#btn-process", Button)
                btn_process.label = "Sort Items"
            return
        filtered = self.get_filtered_items()
        visible = len(filtered)
        with suppress(NoMatches):
            btn_process = self.query_one("#btn-process", Button)
            if query and total > 0:
                btn_process.label = f"Sort Visible ({visible}/{total})"
            else:
                btn_process.label = "Sort Items"
        if update_status:
            if query:
                hidden = max(0, total - visible)
                ready_vis = sum(1 for item in filtered if item["status"] == "Ready")
                self.update_status_msg(
                    f"Filter active: showing {visible}/{total} staged item(s) "
                    f"({ready_vis} ready, {hidden} hidden)."
                )
            else:
                ready_cnt = sum(
                    1 for item in self.staged_items if item["status"] == "Ready"
                )
                self.update_status_msg(
                    f"Filter cleared: showing all {total} staged item(s) ({ready_cnt} ready)."
                )

    @staticmethod
    def _build_table_row(
        item: dict[str, Any],
    ) -> tuple[str | Text, str, str, str, str]:
        """Build the display row cells for a staged queue item."""
        status_val = str(item.get("status") or "")
        err_detail = sanitize_notification_text(item.get("error") or "")
        if status_val == "Failed":
            status_cell: str | Text = Text(
                f"Failed: {err_detail}" if err_detail else "Failed",
                style="bold red",
            )
        else:
            status_cell = status_val
        return (
            status_cell,
            item["filename"],
            item["extension"],
            item["size_str"],
            item["path"],
        )

    def _append_staged_rows(self, items: list[dict[str, Any]]) -> None:
        """Append newly staged items matching the active filter without clearing the table."""
        if not items:
            return
        try:
            table = self.query_one("#dropzone-staging-table", DataTable)
        except NoMatches:
            return
        if not table.columns:
            table.add_columns(*self._STAGING_TABLE_COLUMNS)
        query = self.get_filter_query()
        for item in items:
            if self._matches_filter_query(item, query):
                table.add_row(*self._build_table_row(item))
        self._update_filter_controls(update_status=False)

    def _refresh_table(self) -> None:
        """Re-render staging table with items matching active search filter."""
        try:
            table = self.query_one("#dropzone-staging-table", DataTable)
        except _UI_QUERY_ERRORS:
            return
        table.clear(columns=True)
        table.add_columns(*self._STAGING_TABLE_COLUMNS)
        filtered = self.get_filtered_items()
        for item in filtered:
            table.add_row(*self._build_table_row(item))
        self._update_filter_controls(update_status=False)
        self.update_active_metadata_preview()

    def update_metadata_preview(self, item: dict[str, Any] | None = None) -> None:
        """Update metadata preview card panel for given staged item."""
        if item is None:
            path_str = "N/A"
            size_str = "N/A"
            mtime_str = "N/A"
            status_str = "N/A"
        else:
            path_str = item.get("path", "N/A")
            size_str = item.get("size_str", "N/A")
            status_str = str(item.get("status", "N/A"))
            err_detail = sanitize_notification_text(item.get("error") or "")
            if err_detail:
                status_str = f"{status_str} - {err_detail}"
            if path_str and path_str != "N/A" and os.path.exists(path_str):
                try:
                    mtime = os.path.getmtime(path_str)
                    mtime_str = datetime.fromtimestamp(mtime).strftime(
                        "%Y-%m-%d %H:%M:%S"
                    )
                except (OSError, ValueError, OverflowError):
                    mtime_str = "Error reading timestamp"
            else:
                mtime_str = "N/A"

        with suppress(*_UI_QUERY_ERRORS):
            self.query_one("#preview-path", Label).update(
                f"Path: {escape_textual_markup(str(path_str))}"
            )
            self.query_one("#preview-size", Label).update(f"Size: {size_str}")
            self.query_one("#preview-mtime", Label).update(f"Modified: {mtime_str}")
            self.query_one("#preview-status", Label).update(
                f"Status: {escape_textual_markup(status_str)}"
            )

    def update_active_metadata_preview(self) -> None:
        """Fetch item corresponding to current table cursor row and update metadata preview."""
        try:
            table = self.query_one("#dropzone-staging-table", DataTable)
            row_idx = table.cursor_row
            filtered = self.get_filtered_items()
            if row_idx is not None and 0 <= row_idx < len(filtered):
                self.update_metadata_preview(filtered[row_idx])
            else:
                self.update_metadata_preview(None)
        except _UI_QUERY_ERRORS:
            self.update_metadata_preview(None)

    @on(Input.Changed, "#input-queue-filter")
    def on_queue_filter_changed(self, event: Input.Changed) -> None:
        """Handle search filter text changes to dynamically update visible table rows."""
        self._refresh_table()
        self._update_filter_controls(update_status=True)

    @on(DataTable.RowHighlighted)
    @on(DataTable.RowSelected)
    @on(DataTable.CellHighlighted)
    def _on_table_row_highlighted(
        self,
        event: DataTable.RowHighlighted
        | DataTable.RowSelected
        | DataTable.CellHighlighted,
    ) -> None:
        """Update metadata preview panel on table row or cell focus/selection."""
        if self._staging_active:
            return
        self.update_active_metadata_preview()

    @staticmethod
    def _decode_path_token(token: str) -> str:
        """Strip outer quotes, decode file:// URIs, and expand user home."""
        cleaned = token.strip()
        if len(cleaned) >= 2 and cleaned[0] == cleaned[-1] and cleaned[0] in ("'", '"'):
            cleaned = cleaned[1:-1].strip()
        if cleaned.lower().startswith("file://"):
            rest = cleaned[7:]
            if rest.lower().startswith("localhost/"):
                raw_url_path = rest[9:]
            elif rest.startswith("/"):
                raw_url_path = rest
            else:
                raw_url_path = f"//{rest}"
            decoded = re.sub(
                r"(?:%[0-9a-fA-F]{2})+",
                lambda m: bytes.fromhex(m.group(0).replace("%", "")).decode(
                    "utf-8", errors="replace"
                ),
                raw_url_path,
            )
            if re.match(r"^/[a-zA-Z]:[/\\]", decoded):
                decoded = decoded[1:]
            if os.sep == "\\":
                decoded = decoded.replace("/", "\\")
            return os.path.expanduser(decoded)
        return os.path.expanduser(cleaned)

    @staticmethod
    def _looks_like_standalone_path(token: str) -> bool:
        """Return True when a shell token begins with an explicit path or URI prefix."""
        t = token.strip()
        return bool(
            t.startswith(("/", "~", "./", "../", ".\\", "..\\"))
            or t.lower().startswith("file://")
            or _WIN_DRIVE_RE.match(t)
        )

    def _parse_raw_drop_input(self, raw_text: str) -> list[str]:
        """Parse pasted or dropped text into individual filesystem path strings."""
        parsed_paths: list[str] = []
        for raw_line in raw_text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
            line = raw_line.strip()
            if not line:
                continue

            has_quotes = "'" in line or '"' in line
            has_escaped_space = "\\ " in line
            file_uri_count = line.lower().count("file://")

            whole_candidate = self._decode_path_token(line)
            if not has_quotes and file_uri_count <= 1:
                if os.path.exists(os.path.abspath(whole_candidate)):
                    parsed_paths.append(whole_candidate)
                    continue

            use_posix = not bool(re.search(r"""(?:^|\s|["'])[a-zA-Z]:\\""", line))
            try:
                tokens = shlex.split(line, posix=use_posix)
            except ValueError:
                tokens = [line]

            if not tokens:
                continue

            if len(tokens) == 1:
                decoded_single = self._decode_path_token(tokens[0])
                if decoded_single:
                    parsed_paths.append(decoded_single)
                continue

            decoded_tokens = [self._decode_path_token(tok) for tok in tokens]
            decoded_tokens = [tok for tok in decoded_tokens if tok]
            if not decoded_tokens:
                continue

            if (
                not has_quotes
                and not has_escaped_space
                and file_uri_count == 0
                and not all(self._looks_like_standalone_path(tok) for tok in tokens[1:])
                and not any(
                    os.path.exists(os.path.abspath(tok)) for tok in decoded_tokens
                )
            ):
                parsed_paths.append(whole_candidate)
            else:
                parsed_paths.extend(decoded_tokens)

        return parsed_paths

    def _is_supported_file(self, abs_p: str) -> bool:
        """Check whether the sorting pipeline can classify or route ``abs_p``.

        Accepts all non-ignored file extensions so uncategorized files route cleanly
        into ``Miscellaneous`` unless explicitly ignored or halted by policy.
        """
        from app.core.metadata import evaluate_static_file_routing
        from app.core.scanner import ScanFilter

        scan_filter = ScanFilter.from_settings(settings=self.settings)
        if scan_filter.has_ignored_extension(abs_p) or scan_filter.is_transient_lock(
            abs_p
        ):
            return False

        _, _, halt_evaluation = evaluate_static_file_routing(
            abs_p,
            self.settings,
            check_extension_categories=True,
            defer_content_inspection=True,
        )
        if halt_evaluation:
            policies = getattr(self.settings, "POLICIES", None) or []
            has_halting_policy = any(
                isinstance(p, dict)
                and bool(p.get("halting"))
                and p.get("enabled", True)
                for p in policies
            )
            if not has_halting_policy:
                return True
            _, _, strict_halt = evaluate_static_file_routing(
                abs_p,
                self.settings,
                check_extension_categories=True,
                defer_content_inspection=False,
            )
            if strict_halt:
                return False
        return True

    def _build_rejected_entry(
        self,
        abs_p: str,
        *,
        issue: Any = None,
        is_protected: bool = False,
    ) -> dict[str, Any]:
        """Build a staging queue entry dict for a blocked, missing, or ignored path."""
        cleaned_abs = abs_p.rstrip("/\\") or abs_p
        filename = os.path.basename(cleaned_abs) or abs_p
        ext = os.path.splitext(cleaned_abs)[1].lower()
        group_root = os.path.dirname(cleaned_abs) or cleaned_abs
        detail = getattr(issue, "detail", None)
        reason = getattr(issue, "reason", None)

        block_reason: str | None = None
        if is_protected or reason == "protected":
            status = "BLOCKED"
            block_reason = "protected"
        elif detail in (
            "app_bundle",
            "package_bundle",
            "project_dir",
            "ignored_dir",
            "sortifyignore",
            "active_write",
            "quarantine",
        ):
            status = "BLOCKED"
            block_reason = str(detail)
        elif reason == "missing" or not os.path.exists(abs_p):
            status = "Not Found"
        else:
            status = "Unsupported"

        size_bytes = 0
        if os.path.exists(abs_p) and os.path.isfile(abs_p):
            with suppress(OSError):
                size_bytes = os.path.getsize(abs_p)
        entry: dict[str, Any] = {
            "path": abs_p,
            "filename": filename,
            "extension": ext,
            "size": size_bytes,
            "size_str": self._format_size(size_bytes),
            "status": status,
            "group_root": group_root,
        }
        if block_reason:
            entry["block_reason"] = block_reason
        return entry

    def _build_single_file_entry(
        self,
        abs_p: str,
        protected: list[str] | None = None,
        root_dir: str | None = None,
    ) -> tuple[dict[str, Any], str | None]:
        """Validate a single file path and build its staging entry dict without mutating UI state."""
        from app.core.mover import is_subpath_or_equal
        from app.core.pipeline import validate_drop_paths

        _, issues = validate_drop_paths([abs_p], settings=self.settings)
        issue = issues[0] if issues else None
        issue_reason = issue.reason if issue else None
        issue_detail = issue.detail if issue else None
        is_prot = issue_reason == "protected" or any(
            prot and is_subpath_or_equal(abs_p, prot) for prot in (protected or ())
        )

        filename = os.path.basename(abs_p) or abs_p
        ext = os.path.splitext(abs_p)[1].lower()
        group_root = root_dir or os.path.dirname(abs_p)

        block_reason: str | None = None
        if is_prot:
            status = "BLOCKED"
            block_reason = "protected"
            size_bytes = os.path.getsize(abs_p) if os.path.isfile(abs_p) else 0
        elif issue_detail in (
            "app_bundle",
            "package_bundle",
            "project_dir",
            "ignored_dir",
            "sortifyignore",
            "active_write",
            "quarantine",
        ):
            status = "BLOCKED"
            block_reason = str(issue_detail)
            size_bytes = os.path.getsize(abs_p) if os.path.isfile(abs_p) else 0
        elif issue_reason == "missing" or not os.path.exists(abs_p):
            status = "Not Found"
            size_bytes = 0
        elif issue_reason == "ignored" or not self._is_supported_file(abs_p):
            status = "Unsupported"
            size_bytes = os.path.getsize(abs_p) if os.path.isfile(abs_p) else 0
        else:
            status = "Ready"
            size_bytes = os.path.getsize(abs_p)

        entry: dict[str, Any] = {
            "path": abs_p,
            "filename": filename,
            "extension": ext,
            "size": size_bytes,
            "size_str": self._format_size(size_bytes),
            "status": status,
            "group_root": group_root,
        }
        if block_reason:
            entry["block_reason"] = block_reason
        return entry, root_dir

    def _merge_staged_entries(
        self, entries: list[tuple[dict[str, Any], str | None]]
    ) -> list[dict[str, Any]]:
        """Merge built staging entries into ``self.staged_items`` on the UI thread."""
        from app.core.mover import is_subpath_or_equal

        if len(self._staged_by_path) != len(self.staged_items):
            self._rebuild_staged_index()

        added: list[dict[str, Any]] = []
        for entry, root_dir in entries:
            abs_p = entry["path"]
            existing = self._staged_by_path.get(abs_p)
            if existing is None:
                self.staged_items.append(entry)
                self._staged_by_path[abs_p] = entry
                added.append(entry)
            elif root_dir and is_subpath_or_equal(abs_p, root_dir):
                existing["group_root"] = root_dir
        return added

    def _apply_staged_batch(
        self,
        entries: list[tuple[dict[str, Any], str | None]],
        status_msg: str | None = None,
    ) -> None:
        """Apply a worker-produced batch of staged entries and append rows on the UI thread."""
        if entries:
            added = self._merge_staged_entries(entries)
            if added:
                self._append_staged_rows(added)
        if status_msg:
            self.update_status_msg(status_msg)

    def _finish_staging(
        self,
        entries: list[tuple[dict[str, Any], str | None]],
        new_count: int,
        depth_skipped: int,
        effective_max_depth: int | None,
    ) -> None:
        """Commit final staged batch and update status with queue totals and depth-limit warning."""
        added: list[dict[str, Any]] = []
        if entries:
            added = self._merge_staged_entries(entries)

        has_more_pending = False
        with self._staging_lock:
            has_more_pending = bool(self._pending_stage_raw_items)
        if (
            has_more_pending
            and not self._staging_cancel_event.is_set()
            and getattr(self, "_app_ref", None) is not None
            and self.is_attached
        ):
            if added:
                self._append_staged_rows(added)
            self._stage_paths_worker()
            return

        if added:
            self._append_staged_rows(added)
        self._staging_active = False
        self.update_active_metadata_preview()
        ready_cnt = sum(1 for item in self.staged_items if item["status"] == "Ready")
        msg = (
            f"Staged {new_count} item(s). Queue total: "
            f"{len(self.staged_items)} ({ready_cnt} ready)."
        )
        if depth_skipped > 0:
            depth_label = (
                f"SCAN_MAX_DEPTH={effective_max_depth}"
                if effective_max_depth is not None
                else "SCAN_MAX_DEPTH"
            )
            msg += (
                f" Warning: skipped {depth_skipped} deeper folder(s) "
                f"due to {depth_label}."
            )
        self.update_status_msg(msg)

        if self._pending_triage_after_staging:
            pending_dest = self._pending_triage_dest_dir
            self._pending_triage_after_staging = False
            self._pending_triage_dest_dir = None
            if not self._staging_cancel_event.is_set() and self.is_attached:
                self._start_drop_triage_from_staged(resolved_dest=pending_dest)

    def _stage_items_sync(self, raw_items: list[str]) -> None:
        """Expand and stage raw paths synchronously (used when unmounted or draining before triage)."""
        from app.core.mover import is_subpath_or_equal
        from app.core.pipeline import (
            drop_scope,
            expand_drop_scope_files,
            validate_drop_paths,
        )
        from app.core.scanner import get_last_scan_diagnostics

        protected = (
            getattr(self.settings, "PROTECTED_PATHS", []) if self.settings else []
        )
        entries: list[tuple[dict[str, Any], str | None]] = []
        new_count = 0
        depth_skipped = 0
        effective_max_depth: int | None = None

        for item in raw_items:
            abs_p = os.path.abspath(item)
            _, issues = validate_drop_paths([abs_p], settings=self.settings)
            issue = issues[0] if issues else None
            is_prot = (issue is not None and issue.reason == "protected") or any(
                prot and is_subpath_or_equal(abs_p, prot) for prot in (protected or ())
            )
            if is_prot or issue is not None:
                entries.append(
                    (
                        self._build_rejected_entry(
                            abs_p, issue=issue, is_protected=is_prot
                        ),
                        None,
                    )
                )
                new_count += 1
                continue

            scope_dir, scope_files = drop_scope(abs_p)
            if scope_files is None:
                _, files = expand_drop_scope_files(abs_p, settings=self.settings)
                diag = get_last_scan_diagnostics()
                depth_skipped += int(diag.get("max_depth") or 0)
                if (
                    effective_max_depth is None
                    and diag.get("effective_max_depth") is not None
                ):
                    effective_max_depth = int(diag["effective_max_depth"])
                for f_path in files:
                    entries.append(
                        self._build_single_file_entry(
                            os.path.join(scope_dir, f_path),
                            protected,
                            root_dir=scope_dir,
                        )
                    )
                    new_count += 1
            else:
                entries.append(self._build_single_file_entry(abs_p, protected))
                new_count += 1

        self._finish_staging(entries, new_count, depth_skipped, effective_max_depth)

    def stage_paths(self, raw_text: str) -> None:
        """Parse raw input string and stage dropped paths in a background worker thread."""
        raw_items = self._parse_raw_drop_input(raw_text)
        if not raw_items:
            return

        with suppress(*_UI_QUERY_ERRORS):
            inp = self.query_one("#input-drop-paths", Input)
            inp.value = ""

        self._staging_cancel_event.clear()
        with self._staging_lock:
            self._pending_stage_raw_items.extend(raw_items)

        app_ref = getattr(self, "_app_ref", None)
        if app_ref is not None and self.is_attached:
            self._staging_active = True
            self.update_status_msg(f"Staging {len(raw_items)} dropped path(s)...")
            self._stage_paths_worker()
        else:
            with self._staging_lock:
                drained = list(self._pending_stage_raw_items)
                self._pending_stage_raw_items.clear()
            if drained:
                self._stage_items_sync(drained)

    @work(exclusive=True, thread=True, group="dropzone-staging")
    def _stage_paths_worker(self) -> None:
        """Expand directories and validate dropped files off the UI thread with batched updates."""
        from app.core.mover import is_subpath_or_equal
        from app.core.pipeline import (
            drop_scope,
            expand_drop_scope_files,
            validate_drop_paths,
        )
        from app.core.scanner import get_last_scan_diagnostics

        app_ref = getattr(self, "_app_ref", None)
        worker = get_current_worker()
        protected = (
            getattr(self.settings, "PROTECTED_PATHS", []) if self.settings else []
        )
        batch_size = 25
        pending_batch: list[tuple[dict[str, Any], str | None]] = []
        new_count = 0
        depth_skipped = 0
        effective_max_depth: int | None = None

        def _is_cancelled() -> bool:
            return bool(worker.is_cancelled or self._staging_cancel_event.is_set())

        def _flush_progress(progress_msg: str) -> None:
            nonlocal pending_batch
            if not pending_batch and not progress_msg:
                return
            to_send = pending_batch
            pending_batch = []
            if app_ref is not None:
                app_ref.call_from_thread(
                    self._apply_staged_batch, to_send, progress_msg
                )
            else:
                self._apply_staged_batch(to_send, progress_msg)

        while not _is_cancelled():
            with self._staging_lock:
                if not self._pending_stage_raw_items:
                    break
                item = self._pending_stage_raw_items[0]

            abs_p = os.path.abspath(item)
            _, issues = validate_drop_paths([abs_p], settings=self.settings)
            if _is_cancelled():
                return
            issue = issues[0] if issues else None
            is_prot = (issue is not None and issue.reason == "protected") or any(
                prot and is_subpath_or_equal(abs_p, prot) for prot in (protected or ())
            )

            if is_prot or issue is not None:
                pending_batch.append(
                    (
                        self._build_rejected_entry(
                            abs_p, issue=issue, is_protected=is_prot
                        ),
                        None,
                    )
                )
                new_count += 1
            else:
                scope_dir, scope_files = drop_scope(abs_p)
                if scope_files is None:
                    if app_ref is not None:
                        app_ref.call_from_thread(
                            self.update_status_msg,
                            f"Scanning folder '{os.path.basename(scope_dir) or scope_dir}'...",
                        )
                    _, files = expand_drop_scope_files(abs_p, settings=self.settings)
                    if _is_cancelled():
                        return
                    diag = get_last_scan_diagnostics()
                    depth_skipped += int(diag.get("max_depth") or 0)
                    if (
                        effective_max_depth is None
                        and diag.get("effective_max_depth") is not None
                    ):
                        effective_max_depth = int(diag["effective_max_depth"])
                    total_in_dir = len(files)
                    for idx, f_path in enumerate(files, start=1):
                        if _is_cancelled():
                            return
                        pending_batch.append(
                            self._build_single_file_entry(
                                os.path.join(scope_dir, f_path),
                                protected,
                                root_dir=scope_dir,
                            )
                        )
                        new_count += 1
                        if len(pending_batch) >= batch_size:
                            _flush_progress(
                                f"Staging folder files ({idx}/{total_in_dir})..."
                            )
                else:
                    pending_batch.append(
                        self._build_single_file_entry(abs_p, protected)
                    )
                    new_count += 1

            if len(pending_batch) >= batch_size:
                _flush_progress(f"Staging dropped items ({new_count} processed)...")

            with self._staging_lock:
                if (
                    self._pending_stage_raw_items
                    and self._pending_stage_raw_items[0] == item
                ):
                    self._pending_stage_raw_items.pop(0)

        if _is_cancelled():
            return

        if app_ref is not None:
            app_ref.call_from_thread(
                self._finish_staging,
                pending_batch,
                new_count,
                depth_skipped,
                effective_max_depth,
            )
        else:
            self._finish_staging(
                pending_batch, new_count, depth_skipped, effective_max_depth
            )

    def filter_unsupported_items(self) -> None:
        """Remove items with 'Unsupported' status from the queue."""
        before = len(self.staged_items)
        self.staged_items = [
            item for item in self.staged_items if item["status"] != "Unsupported"
        ]
        self._rebuild_staged_index()
        removed = before - len(self.staged_items)
        self._refresh_table()
        remaining = len(self.staged_items)
        visible = len(self.get_filtered_items())
        hidden = max(0, remaining - visible)
        if self.get_filter_query() and hidden > 0:
            msg = (
                f"Filtered {removed} unsupported item(s) from queue. "
                f"{remaining} item(s) remaining ({visible} visible, {hidden} hidden by filter)."
            )
        else:
            msg = f"Filtered {removed} unsupported item(s) from queue. {remaining} item(s) remaining."
        self.update_status_msg(msg)

    def remove_selected_item(self) -> None:
        """Remove currently selected row from the staging table."""
        try:
            table = self.query_one("#dropzone-staging-table", DataTable)
            row_idx = table.cursor_row
        except _UI_QUERY_ERRORS:
            row_idx = None

        filtered = self.get_filtered_items()
        if row_idx is not None and 0 <= row_idx < len(filtered):
            removed_item = filtered[row_idx]
            if removed_item in self.staged_items:
                self.staged_items.remove(removed_item)
                self._staged_by_path.pop(removed_item.get("path", ""), None)
            self._refresh_table()
            msg = f"Removed '{removed_item['filename']}' from queue. {len(self.staged_items)} item(s) remaining."
            self.update_status_msg(msg)
            new_filtered = self.get_filtered_items()
            if new_filtered:
                new_idx = min(row_idx, len(new_filtered) - 1)
                with suppress(*_UI_QUERY_ERRORS, IndexError, KeyError):
                    table.move_cursor(row=new_idx)
            self.update_active_metadata_preview()
        else:
            self.update_status_msg("No item selected to remove.")

    def move_selected_item_up(self) -> None:
        """Move selected queue item up in priority."""
        try:
            table = self.query_one("#dropzone-staging-table", DataTable)
            row_idx = table.cursor_row
        except _UI_QUERY_ERRORS:
            row_idx = None

        filtered = self.get_filtered_items()
        if row_idx is not None and 0 < row_idx < len(filtered):
            item_curr = filtered[row_idx]
            item_prev = filtered[row_idx - 1]
            idx_curr = self.staged_items.index(item_curr)
            idx_prev = self.staged_items.index(item_prev)
            self.staged_items[idx_curr], self.staged_items[idx_prev] = (
                self.staged_items[idx_prev],
                self.staged_items[idx_curr],
            )
            self._refresh_table()
            with suppress(*_UI_QUERY_ERRORS, IndexError, KeyError):
                table.move_cursor(row=row_idx - 1)
            self.update_active_metadata_preview()
            self.update_status_msg(
                f"Moved '{item_curr['filename']}' up in queue priority."
            )

    def move_selected_item_down(self) -> None:
        """Move selected queue item down in priority."""
        try:
            table = self.query_one("#dropzone-staging-table", DataTable)
            row_idx = table.cursor_row
        except _UI_QUERY_ERRORS:
            row_idx = None

        filtered = self.get_filtered_items()
        if row_idx is not None and 0 <= row_idx < len(filtered) - 1:
            item_curr = filtered[row_idx]
            item_next = filtered[row_idx + 1]
            idx_curr = self.staged_items.index(item_curr)
            idx_next = self.staged_items.index(item_next)
            self.staged_items[idx_curr], self.staged_items[idx_next] = (
                self.staged_items[idx_next],
                self.staged_items[idx_curr],
            )
            self._refresh_table()
            with suppress(*_UI_QUERY_ERRORS, IndexError, KeyError):
                table.move_cursor(row=row_idx + 1)
            self.update_active_metadata_preview()
            self.update_status_msg(
                f"Moved '{item_curr['filename']}' down in queue priority."
            )

    def clear_queue(self) -> None:
        """Clear all staged items from modal queue."""
        self.staged_items.clear()
        self._staged_by_path.clear()
        self._refresh_table()
        self.update_status_msg("Cleared all staged items from the queue.")

    def on_mount(self) -> None:
        """Focus input on mount, stage initial paths if any, and announce modal opening."""
        self._app_ref = self.app
        super().on_mount()
        self._refresh_table()
        with suppress(*_UI_QUERY_ERRORS):
            self.query_one("#input-drop-paths", Input).focus()
        self.announce("Opened floating dropzone overlay for quick file triage.")
        if self.initial_paths:
            self.stage_paths("\n".join(str(p) for p in self.initial_paths))

    def on_paste(self, event: events.Paste) -> None:
        """Handle clipboard paste event for dropped path payloads."""
        focused = getattr(self, "focused", None)
        if focused is not None and getattr(focused, "id", None) in (
            "input-dest-dir",
            "input-queue-filter",
        ):
            return
        if event.text:
            event.stop()
            with suppress(*_UI_QUERY_ERRORS):
                inp = self.query_one("#input-drop-paths", Input)
                inp.value = event.text.strip()
            self.stage_paths(event.text)

    @on(Button.Pressed, "#btn-browse-dest")
    def on_btn_browse_dest_pressed(self, event: Button.Pressed) -> None:
        """Open native directory picker to populate the destination folder input."""
        curr_val = ""
        with suppress(*_UI_QUERY_ERRORS):
            curr_val = self.query_one("#input-dest-dir", Input).value.strip()
        initial_dir = curr_val or self.base_dir
        self._browse_dest_worker(initial_dir)

    @work(thread=True)
    def _browse_dest_worker(self, initial_dir: str | None) -> None:
        """Launch native folder selection dialog in a background thread."""
        from app.core.native_dialog import NativeDialogError, select_native_directory

        app_ref = getattr(self, "_app_ref", None)
        try:
            chosen = select_native_directory(initial_dir)
            if chosen:
                if app_ref:
                    app_ref.call_from_thread(self._on_dest_dir_selected, chosen)
                else:
                    self._on_dest_dir_selected(chosen)
        except (
            NativeDialogError,
            OSError,
            RuntimeError,
            ValueError,
            ImportError,
            AttributeError,
        ) as exc:
            if app_ref:
                app_ref.call_from_thread(self._on_dest_dir_failed, str(exc))
            else:
                self._on_dest_dir_failed(str(exc))

    def _on_dest_dir_selected(self, path: str) -> None:
        """Set destination input from native folder browser selection."""
        abs_p = os.path.abspath(os.path.expanduser(path))
        with suppress(*_UI_QUERY_ERRORS):
            inp = self.query_one("#input-dest-dir", Input)
            inp.value = abs_p
        self.update_status_msg(f"Destination folder set to: {abs_p}")

    def _on_dest_dir_failed(self, reason: str) -> None:
        """Notify user and focus manual destination input when native dialog fails."""
        from app.ui.notifications import notify

        msg = "Native folder browser unavailable; enter destination path manually."
        notify(f"{msg} ({reason})", type="warning")
        self.update_status_msg(msg)
        with suppress(*_UI_QUERY_ERRORS):
            self.query_one("#input-dest-dir", Input).focus()

    @on(Input.Submitted, "#input-drop-paths")
    def on_input_submitted(self, event: Input.Submitted) -> None:
        """Handle enter key in drop paths input field to stage items or process queue."""
        if event.value.strip():
            self.stage_paths(event.value)

    @on(Button.Pressed, "#btn-filter-unsupported")
    def on_btn_filter_unsupported_pressed(self, event: Button.Pressed) -> None:
        """Filter unsupported file formats button handler."""
        self.filter_unsupported_items()

    @on(Button.Pressed, "#btn-remove-item")
    def on_btn_remove_pressed(self, event: Button.Pressed) -> None:
        """Remove selected item button handler."""
        self.remove_selected_item()

    @on(Button.Pressed, "#btn-move-up")
    def on_btn_move_up_pressed(self, event: Button.Pressed) -> None:
        """Move item up button handler."""
        self.move_selected_item_up()

    @on(Button.Pressed, "#btn-move-down")
    def on_btn_move_down_pressed(self, event: Button.Pressed) -> None:
        """Move item down button handler."""
        self.move_selected_item_down()

    @on(Button.Pressed, "#btn-clear-queue")
    def on_btn_clear_pressed(self, event: Button.Pressed) -> None:
        """Clear queue button handler."""
        self.clear_queue()

    @on(Button.Pressed, "#btn-process")
    def on_btn_process_pressed(self, event: Button.Pressed) -> None:
        """Handle Sort Items button press."""
        self.trigger_drop_triage()

    @on(Button.Pressed, "#btn-cancel")
    def action_cancel(self) -> None:
        """Cancel any active staging/planning and dismiss dropzone modal."""
        self._staging_cancel_event.set()
        self._staging_active = False
        self._pending_triage_after_staging = False
        self._pending_triage_dest_dir = None
        self._drop_plan_epoch += 1
        with self._staging_lock:
            self._pending_stage_raw_items.clear()
        self.workers.cancel_group(self, "dropzone-staging")
        self.workers.cancel_group(self, "dropzone-dup-check")
        self.workers.cancel_group(self, "dropzone-refresh")
        self._close_pending_drop()
        if self._last_completed_result is not None:
            self.announce("Closed dropzone modal dialog.")
            self.dismiss(self._last_completed_result)
        else:
            self.announce("Cancelled dropzone modal dialog.")
            self.dismiss(None)

    def trigger_drop_triage(self) -> None:
        """Parse input paths if any, chain async staging when needed, and trigger triage worker."""
        try:
            inp = self.query_one("#input-drop-paths", Input)
            raw_text = inp.value.strip()
        except _UI_QUERY_ERRORS:
            raw_text = ""

        parsed: list[str] = []
        if raw_text:
            parsed = self._parse_raw_drop_input(raw_text)
            with suppress(NoMatches):
                self.query_one("#input-drop-paths", Input).value = ""

        help_url = f"{TROUBLESHOOTING_URL}#dropzone-errors"

        raw_dest: str | None = None
        try:
            dest_inp = self.query_one("#input-dest-dir", Input)
            raw_dest = dest_inp.value.strip()
        except _UI_QUERY_ERRORS:
            raw_dest = (self.initial_dest_dir or "").strip()

        resolved_dest: str | None = None
        if raw_dest:
            from app.core.pipeline import validate_drop_destination
            from app.ui.notifications import notify

            decoded_dest = self._decode_path_token(raw_dest)
            resolved_dest, dest_err = validate_drop_destination(
                decoded_dest, settings=self.settings
            )
            if dest_err in ("protected", "not_directory"):
                err_text = (
                    f"Protected destination blocked: {resolved_dest}"
                    if dest_err == "protected"
                    else f"Destination path is not a folder: {resolved_dest}"
                )
                self._show_help_button(help_url)
                notify(f"DropZone error: {err_text}", type="error", help_url=help_url)
                self.update_status_msg(err_text, help_url=help_url)
                return

        with self._staging_lock:
            if parsed:
                self._pending_stage_raw_items.extend(parsed)
            has_pending_stage = bool(self._pending_stage_raw_items)

        app_ref = getattr(self, "_app_ref", None)
        if has_pending_stage or self._staging_active:
            if app_ref is not None and self.is_attached:
                self._pending_triage_after_staging = True
                self._pending_triage_dest_dir = resolved_dest
                if not self._staging_active:
                    self._staging_cancel_event.clear()
                    self._staging_active = True
                    self.update_status_msg(
                        f"Staging {len(parsed)} dropped path(s) before triage..."
                        if parsed
                        else "Finishing staging before triage..."
                    )
                    self._stage_paths_worker()
                else:
                    self.update_status_msg("Finishing staging before triage...")
                return
            with self._staging_lock:
                drained = list(self._pending_stage_raw_items)
                self._pending_stage_raw_items.clear()
            if drained:
                self._stage_items_sync(drained)

        self._start_drop_triage_from_staged(resolved_dest=resolved_dest)

    def _start_drop_triage_from_staged(
        self, *, resolved_dest: str | None = None
    ) -> None:
        """Validate currently staged queue items and launch the DropZone planning worker."""
        help_url = f"{TROUBLESHOOTING_URL}#dropzone-errors"

        filtered = self.get_filtered_items()
        ready_paths = [
            item["path"] for item in filtered if item["status"] in ("Ready", "Failed")
        ]
        self._submitted_paths = {self._norm_path(p) for p in ready_paths}

        if not ready_paths:
            blocked_items = [
                item for item in filtered if item["status"] == "BLOCKED"
            ] or [item for item in self.staged_items if item["status"] == "BLOCKED"]
            status_err_detail: str | None = None
            if blocked_items:
                first_blk = blocked_items[0]
                blk_reason = first_blk.get("block_reason")
                if blk_reason == "app_bundle":
                    err_text = f"Application bundle blocked: {first_blk['filename']}"
                    status_err_detail = (
                        f"Application bundle blocked: {first_blk['path']}"
                    )
                elif blk_reason == "package_bundle":
                    err_text = (
                        f"macOS document package blocked: {first_blk['filename']}"
                    )
                    status_err_detail = (
                        f"macOS document package blocked: {first_blk['path']}"
                    )
                elif blk_reason == "project_dir":
                    err_text = f"Code repository blocked: {first_blk['filename']}"
                    status_err_detail = (
                        f"Code repository blocked: {first_blk['path']} "
                        "(disable Protect Code Repositories in Settings to override)"
                    )
                elif blk_reason == "ignored_dir":
                    err_text = f"Ignored directory blocked: {first_blk['filename']}"
                    status_err_detail = (
                        f"Ignored directory blocked: {first_blk['path']}"
                    )
                elif blk_reason == "sortifyignore":
                    err_text = f".sortifyignore rule blocked: {first_blk['filename']}"
                    status_err_detail = (
                        f".sortifyignore rule blocked: {first_blk['path']}"
                    )
                elif blk_reason == "active_write":
                    err_text = (
                        f"Active write in progress blocked: {first_blk['filename']}"
                    )
                    status_err_detail = (
                        f"Active write in progress blocked: {first_blk['path']}"
                    )
                elif blk_reason == "quarantine":
                    err_text = f"Quarantine folder blocked: {first_blk['filename']}"
                    status_err_detail = (
                        f"Quarantine folder blocked: {first_blk['path']}"
                    )
                else:
                    err_text = f"Protected path blocked: {first_blk['filename']}"
                    status_err_detail = f"Protected path blocked: {first_blk['path']}"
            elif self.staged_items:
                err_text = "No ready files to sort in queue."
            else:
                err_text = "No file or folder paths provided."

            self._show_help_button(help_url)
            from app.ui.notifications import notify

            notify(f"DropZone error: {err_text}", type="error", help_url=help_url)
            self.update_status_msg(
                status_err_detail if status_err_detail else f"Error: {err_text}",
                help_url=help_url,
            )
            return

        self.update_status_msg(f"Processing {len(ready_paths)} dropped item(s)...")
        self.run_drop_worker(ready_paths, dest_dir=resolved_dest)

    def update_status_msg(self, msg: str, help_url: str | None = None) -> None:
        """Update live status message region and screen reader announcement."""
        display_msg = f"{msg} [Help: {help_url}]" if help_url else msg
        with suppress(*_UI_QUERY_ERRORS):
            lbl = self.query_one("#dropzone-status", Label)
            lbl.update(display_msg)
        self.announce(msg, help_url=help_url)

    def _close_pending_drop(self) -> None:
        """Close the sessions of a planned but unexecuted drop."""
        from app.core.db_conn import DB_ERRORS

        close_errors = (
            OSError,
            RuntimeError,
            ValueError,
            AttributeError,
            SortifyBaseError,
            *DB_ERRORS,
        )
        batch_plan = getattr(self, "_pending_batch_plan", None)
        coord = getattr(self, "_coordinator", None)
        if batch_plan is not None and coord is not None:
            try:
                coord.close_batch(batch_plan)
            except close_errors as err:
                logger.debug(
                    "Failed to close pending drop batch (%s)", type(err).__name__
                )
        self._pending_batch_plan = None
        for item in getattr(self, "_pending_drop", []):
            try:
                item["session"].close()
            except close_errors as err:
                logger.debug(
                    "Failed to close pending drop session (%s)", type(err).__name__
                )
        self._pending_drop = []

    @staticmethod
    def _collect_drop_duplicate_groups(
        batch_plan: Any,
        pending_drop: list[dict[str, Any]],
        detect_original_by: str,
        *,
        cancel_check: Any = None,
    ) -> dict[str, Any]:
        """Compute duplicate groups across DropZone plan targets using a shared raw hash cache."""
        from app.core.verifier import VerificationEngine

        raw_hash_cache: dict[str, str] = {}
        plan_targets: list[tuple[str, dict[str, Any]]] = []
        if batch_plan is not None:
            if batch_plan.resolved_dest and batch_plan.unified_plan is not None:
                plan_targets.append((batch_plan.resolved_dest, batch_plan.unified_plan))
            else:
                for grp in batch_plan.groups:
                    plan_targets.append((grp.source_root, grp.plan))
        else:
            for item in pending_drop:
                if isinstance(item.get("plan"), dict):
                    plan_targets.append((item["session"].base_dir, item["plan"]))

        dup_groups: list[dict[str, Any]] = []
        target_groups: list[tuple[str, dict[str, Any], list[dict[str, Any]]]] = []
        seen_gids: set[str] = set()
        for p_base, p_dict in plan_targets:
            if cancel_check is not None and cancel_check():
                return {"dup_groups": [], "target_groups": [], "sub_group_dups": []}
            local_groups = VerificationEngine.get_duplicate_groups(
                p_base,
                p_dict,
                detect_original_by=detect_original_by,
                cancel_check=cancel_check,
                precomputed_raw_hashes=raw_hash_cache,
            )
            if local_groups:
                target_groups.append((p_base, p_dict, local_groups))
                for dg in local_groups:
                    gid = str(dg.get("group_id") or "")
                    if gid and gid not in seen_gids:
                        seen_gids.add(gid)
                        dup_groups.append(dg)

        sub_group_dups: list[tuple[str, dict[str, Any], list[dict[str, Any]]]] = []
        if (
            dup_groups
            and batch_plan is not None
            and batch_plan.unified_plan is not None
        ):
            for grp in batch_plan.groups:
                if cancel_check is not None and cancel_check():
                    return {"dup_groups": [], "target_groups": [], "sub_group_dups": []}
                grp_base = batch_plan.resolved_dest or grp.source_root
                grp_groups = VerificationEngine.get_duplicate_groups(
                    grp_base,
                    grp.plan,
                    detect_original_by=detect_original_by,
                    cancel_check=cancel_check,
                    precomputed_raw_hashes=raw_hash_cache,
                )
                if grp_groups:
                    sub_group_dups.append((grp_base, grp.plan, grp_groups))

        return {
            "dup_groups": dup_groups,
            "target_groups": target_groups,
            "sub_group_dups": sub_group_dups,
        }

    @work(exclusive=True, thread=True, group="dropzone-dup-check")
    def _run_drop_duplicate_check_worker(
        self, epoch: int, detect_original_by: str
    ) -> None:
        """Compute DropZone duplicate groups off the UI thread when invoked directly."""
        app_ref = getattr(self, "_app_ref", None)
        worker = get_current_worker()

        def _is_cancelled() -> bool:
            return bool(
                worker.is_cancelled
                or self._staging_cancel_event.is_set()
                or epoch != self._drop_plan_epoch
                or (app_ref is not None and not self.is_attached)
            )

        cached_dup_data = self._collect_drop_duplicate_groups(
            getattr(self, "_pending_batch_plan", None),
            list(getattr(self, "_pending_drop", [])),
            detect_original_by,
            cancel_check=_is_cancelled,
        )
        if _is_cancelled():
            return
        if app_ref is not None:
            with suppress(RuntimeError):
                app_ref.call_from_thread(
                    self._confirm_pending_drop,
                    cached_dup_data=cached_dup_data,
                    plan_epoch=epoch,
                )
        else:
            self._confirm_pending_drop(
                cached_dup_data=cached_dup_data, plan_epoch=epoch
            )

    @work(exclusive=True, thread=True, group="dropzone-refresh")
    def _run_post_review_refresh_worker(
        self, batch_plan: Any, coordinator: Any, epoch: int
    ) -> None:
        """Run DropBatchCoordinator.refresh_verification off the UI thread after duplicate review."""
        app_ref = getattr(self, "_app_ref", None)
        worker = get_current_worker()
        if (
            worker.is_cancelled
            or self._staging_cancel_event.is_set()
            or epoch != self._drop_plan_epoch
        ):
            return
        coordinator.refresh_verification(batch_plan)
        if (
            worker.is_cancelled
            or self._staging_cancel_event.is_set()
            or epoch != self._drop_plan_epoch
            or (app_ref is not None and not self.is_attached)
        ):
            return
        if app_ref is not None:
            with suppress(RuntimeError):
                app_ref.call_from_thread(self._confirm_pending_drop, plan_epoch=epoch)
        else:
            self._confirm_pending_drop(plan_epoch=epoch)

    @work(exclusive=True, thread=True)
    def run_drop_worker(
        self, target_paths: list[str], dest_dir: str | None = None
    ) -> None:
        """Plan the dropped items via DropBatchCoordinator in a worker thread, then ask before moving."""
        app_ref = getattr(self, "_app_ref", None)
        worker = get_current_worker()
        self._drop_plan_epoch += 1
        epoch = self._drop_plan_epoch
        self._close_pending_drop()

        def _is_cancelled() -> bool:
            return bool(
                worker.is_cancelled
                or self._staging_cancel_event.is_set()
                or epoch != self._drop_plan_epoch
                or (app_ref is not None and not self.is_attached)
            )

        try:
            from app.core.pipeline import DropBatchCoordinator
            from app.core.plan_format import normalize_duplicate_mode

            staged_roots = {
                item["path"]: item.get("group_root")
                for item in list(self.staged_items)
                if isinstance(item, dict) and "path" in item
            }
            coordinator = DropBatchCoordinator(self.settings)

            def _on_plan_progress(info: Any) -> None:
                if app_ref is None or _is_cancelled():
                    return
                stage = (
                    info.get("stage") if isinstance(info, dict) else None
                ) or "Classifying dropped items..."
                app_ref.call_from_thread(self.update_status_msg, str(stage))

            batch_plan = coordinator.plan_batch(
                target_paths,
                dest_dir=dest_dir,
                staged_roots=staged_roots,
                progress_callback=_on_plan_progress if app_ref else None,
            )
            if _is_cancelled():
                coordinator.close_batch(batch_plan)
                return

            pending_drop = [
                {
                    "path": grp.source_root,
                    "session": grp.session,
                    "plan": grp.plan,
                    "file_count": len(grp.rel_files),
                    "re_rooted": grp.re_rooted,
                }
                for grp in batch_plan.groups
            ]
            self._coordinator = coordinator
            self._pending_batch_plan = batch_plan
            self._pending_drop = pending_drop

            cached_dup_data: dict[str, Any] | None = None
            dup_mode = normalize_duplicate_mode(
                getattr(self.settings, "DUPLICATE_ACTION", "off")
            )
            if dup_mode == "review":
                detect_original_by = str(
                    getattr(self.settings, "DETECT_ORIGINAL_BY", "first_seen")
                    or "first_seen"
                )
                if app_ref is not None and not _is_cancelled():
                    app_ref.call_from_thread(
                        self.update_status_msg,
                        "Checking dropped files for duplicates...",
                    )
                cached_dup_data = self._collect_drop_duplicate_groups(
                    batch_plan,
                    pending_drop,
                    detect_original_by,
                    cancel_check=_is_cancelled,
                )
                if _is_cancelled():
                    self._close_pending_drop()
                    return

            if app_ref:
                app_ref.call_from_thread(
                    self._confirm_pending_drop,
                    cached_dup_data=cached_dup_data,
                    plan_epoch=epoch,
                )
            else:
                self._confirm_pending_drop(
                    cached_dup_data=cached_dup_data, plan_epoch=epoch
                )
        except Exception as e:
            logger.exception(f"Error during dropzone classification: {e}")
            self._close_pending_drop()
            if app_ref and self.is_attached:
                app_ref.call_from_thread(
                    self.update_status_msg, f"Dropzone triage error: {e}"
                )

    def _confirm_pending_drop(
        self,
        *,
        cached_dup_data: dict[str, Any] | None = None,
        plan_epoch: int | None = None,
    ) -> None:
        """Show what the drop would do, including collision warnings and overrides, and wait for go-ahead."""
        if plan_epoch is not None and plan_epoch != self._drop_plan_epoch:
            return
        if getattr(self, "_app_ref", None) is not None and not self.is_attached:
            return

        from app.core.domain_contracts import _make_json_serializable
        from app.core.plan_format import (
            count_plan_actions,
            format_plan_tree,
            normalize_duplicate_mode,
        )
        from app.core.verifier import VerificationEngine
        from app.ui.modals.edit import DuplicateReviewModal

        batch_plan = getattr(self, "_pending_batch_plan", None)
        coordinator = getattr(self, "_coordinator", None)

        dup_mode = normalize_duplicate_mode(
            getattr(self.settings, "DUPLICATE_ACTION", "off")
        )
        detect_original_by = str(
            getattr(self.settings, "DETECT_ORIGINAL_BY", "first_seen") or "first_seen"
        )

        if dup_mode == "review" and not getattr(
            self, "_drop_duplicates_reviewed", False
        ):
            self._pending_drop_flush_trash = False
            if cached_dup_data is None:
                self.update_status_msg("Checking dropped files for duplicates...")
                self._run_drop_duplicate_check_worker(
                    self._drop_plan_epoch, detect_original_by
                )
                return

            dup_groups: list[dict[str, Any]] = list(
                cached_dup_data.get("dup_groups") or []
            )
            target_groups: list[tuple[str, dict[str, Any], list[dict[str, Any]]]] = (
                list(cached_dup_data.get("target_groups") or [])
            )
            sub_group_dups: list[tuple[str, dict[str, Any], list[dict[str, Any]]]] = (
                list(cached_dup_data.get("sub_group_dups") or [])
            )

            if dup_groups:
                current_epoch = self._drop_plan_epoch

                def _on_dup_review(selections: dict[str, Any] | None) -> None:
                    if selections is None:
                        self._drop_duplicates_reviewed = False
                        self._pending_drop_flush_trash = False
                        self._close_pending_drop()
                        self.update_status_msg(
                            "Cancelled duplicate review. No files were moved."
                        )
                        return

                    action_map, primary_overrides = (
                        VerificationEngine.extract_selection_payload(selections)
                    )
                    self._drop_duplicates_reviewed = True
                    self._pending_drop_flush_trash = any(
                        val == "trash" for val in action_map.values()
                    )
                    for p_base, p_dict, local_groups in target_groups:
                        if local_groups:
                            VerificationEngine.apply_deduplication_selections(
                                p_base,
                                p_dict,
                                action_map,
                                groups=local_groups,
                                detect_original_by=detect_original_by,
                                primary_overrides=primary_overrides or None,
                            )
                    for grp_base, grp_plan, grp_groups in sub_group_dups:
                        if grp_groups:
                            VerificationEngine.apply_deduplication_selections(
                                grp_base,
                                grp_plan,
                                action_map,
                                groups=grp_groups,
                                detect_original_by=detect_original_by,
                                primary_overrides=primary_overrides or None,
                            )
                    if batch_plan is not None and coordinator is not None:
                        self.update_status_msg("Refreshing plan verification...")
                        self._run_post_review_refresh_worker(
                            batch_plan, coordinator, current_epoch
                        )
                        return
                    self._confirm_pending_drop(plan_epoch=current_epoch)

                self.app.push_screen(
                    DuplicateReviewModal(duplicate_groups=dup_groups),
                    _on_dup_review,
                )
                return
        elif not getattr(self, "_drop_duplicates_reviewed", False):
            self._pending_drop_flush_trash = dup_mode == "trash"

        lines: list[str] = []
        total_files = total_folders = total_staged = total_trashed = 0
        for item in self._pending_drop:
            plan = _make_json_serializable(item["plan"])
            tree, n_files, n_folders = format_plan_tree(plan)
            p_counts = count_plan_actions(plan)
            item_staged = p_counts["staged"]
            item_trashed = p_counts["trashed"]
            if not (n_files or item_staged or item_trashed):
                continue
            total_files += n_files
            total_folders += n_folders
            total_staged += item_staged
            total_trashed += item_trashed
            lines.append(f"In {item['session'].base_dir}:")
            lines.extend(f"  {line}" for line in tree)

        if batch_plan is not None and batch_plan.plan_lines and not lines:
            lines = list(batch_plan.plan_lines)
            for it in batch_plan.items:
                if getattr(it, "is_excluded", False):
                    continue
                dup_act = str(it.node_ref.get("duplicate_action") or "").strip().lower()
                pol_act = str(it.node_ref.get("policy_action") or "").strip().lower()
                if dup_act == "trash" or pol_act == "trash":
                    total_trashed += 1
                elif dup_act == "stage":
                    total_staged += 1
                else:
                    total_files += 1
            total_folders = len(
                {
                    (it.dest_base_dir, it.target_folder)
                    for it in batch_plan.items
                    if not getattr(it, "is_excluded", False)
                    and str(it.node_ref.get("duplicate_action") or "").strip().lower()
                    not in ("stage", "trash")
                    and str(it.node_ref.get("policy_action") or "").strip().lower()
                    != "trash"
                }
            )

        if not (total_files or total_staged or total_trashed):
            self._drop_duplicates_reviewed = False
            self._pending_drop_flush_trash = False
            self._close_pending_drop()
            self.update_status_msg("Nothing to sort: no files could be classified.")
            return

        warnings = list(getattr(batch_plan, "warnings", None) or [])
        warn_suffix = f" ({len(warnings)} warning(s) detected)" if warnings else ""
        dup_parts: list[str] = []
        if total_staged > 0:
            dup_parts.append(f"{total_staged} staged")
        if total_trashed > 0:
            dup_parts.append(
                f"{total_trashed} trashed"
                if getattr(self, "_pending_drop_flush_trash", False)
                else f"{total_trashed} staged for trash"
            )
        dup_note = f" ({', '.join(dup_parts)})" if dup_parts else ""
        summary = (
            f"Move {total_files} file(s) into {total_folders} folder(s){dup_note}?{warn_suffix} "
            "Nothing has been moved yet."
        )
        self.update_status_msg(f"Review the plan: {summary}")

        def _on_answer(confirmed: bool | None) -> None:
            self._drop_duplicates_reviewed = False
            if confirmed:
                self.update_status_msg(
                    "Relocating items according to generated sorting plan..."
                )
                self.run_drop_execute_worker()
            else:
                self._pending_drop_flush_trash = False
                self._close_pending_drop()
                self.update_status_msg("Cancelled. No files were moved.")

        hidden_staged_count = (
            sum(
                1
                for item in self.staged_items
                if self._norm_path(item["path"]) not in self._submitted_paths
            )
            if self.get_filter_query() and self._submitted_paths
            else 0
        )
        self.app.push_screen(
            DropPlanConfirmModal(
                summary,
                lines,
                warnings=warnings,
                batch_plan=batch_plan,
                coordinator=coordinator,
                flush_trash=bool(getattr(self, "_pending_drop_flush_trash", False)),
                hidden_staged_count=hidden_staged_count,
            ),
            _on_answer,
        )

    @staticmethod
    def _format_failure_summary(
        failed_items: list[dict[str, Any]], max_items: int = 3
    ) -> str:
        """Format a concise, sanitized summary of per-file failure reasons."""
        parts: list[str] = []
        for entry in failed_items[:max_items]:
            src = str(entry.get("source") or entry.get("path") or "item")
            name = os.path.basename(src) or src
            reason = sanitize_notification_text(
                entry.get("reason") or entry.get("error") or "Move failed"
            )
            parts.append(f"{name}: {reason}")
        if len(failed_items) > max_items:
            parts.append(f"+{len(failed_items) - max_items} more")
        return "; ".join(parts)

    @classmethod
    def _resolve_failed_source_path(cls, raw_source: str, batch_plan: Any) -> str:
        """Resolve a failure source entry to an absolute planned source path when possible."""
        src = str(raw_source or "").strip()
        if not src:
            return ""
        plan_items = list(getattr(batch_plan, "items", None) or [])
        if os.path.isabs(src):
            norm_src = cls._norm_path(src)
            for it in plan_items:
                it_src = str(getattr(it, "source_path", "") or "")
                if it_src and cls._norm_path(it_src) == norm_src:
                    return it_src
            return os.path.abspath(src)

        norm_rel = src.replace("\\", "/").lstrip("./")
        for it in plan_items:
            it_src = str(getattr(it, "source_path", "") or "")
            it_root = str(getattr(it, "source_root", "") or "")
            if not it_src:
                continue
            if it_root:
                with suppress(ValueError):
                    rel_candidate = os.path.relpath(it_src, it_root).replace("\\", "/")
                    if os.path.normcase(rel_candidate) == os.path.normcase(norm_rel):
                        return it_src
            if os.path.normcase(os.path.basename(it_src)) == os.path.normcase(
                os.path.basename(norm_rel)
            ):
                return it_src

        resolved_dest = getattr(batch_plan, "resolved_dest", None)
        if resolved_dest:
            return os.path.abspath(os.path.join(str(resolved_dest), src))
        groups = list(getattr(batch_plan, "groups", None) or [])
        if groups and getattr(groups[0], "source_root", None):
            return os.path.abspath(os.path.join(str(groups[0].source_root), src))
        return src

    def _finalize_drop_execution(
        self,
        result_dict: dict[str, Any],
        final_msg: str,
        warn_note: str | None = None,
        *,
        excluded_paths: list[str] | None = None,
        active_paths: list[str] | None = None,
    ) -> None:
        """Prune succeeded paths, retain failed/excluded/hidden items, and notify or dismiss."""
        from app.core.mover import is_subpath_or_equal

        submitted = set(self._submitted_paths)
        self._submitted_paths.clear()

        status = str(result_dict.get("status") or "success").lower()
        processed_count = int(result_dict.get("processed_count", 0) or 0)
        raw_failed = list(result_dict.get("failed_items") or [])

        failed_entries: list[tuple[str, str, str]] = []
        for entry in raw_failed:
            if not isinstance(entry, dict):
                continue
            src = str(entry.get("source") or entry.get("path") or "").strip()
            reason = sanitize_notification_text(
                entry.get("reason") or entry.get("error") or "Move failed"
            )
            if src:
                failed_entries.append((src, self._norm_path(src), reason))

        excluded_entries: list[tuple[str, str]] = [
            (p, self._norm_path(p)) for p in (excluded_paths or []) if p
        ]
        active_entries: list[tuple[str, str]] = [
            (p, self._norm_path(p)) for p in (active_paths or []) if p
        ]
        fallback_reason = sanitize_notification_text(
            failed_entries[0][2] if failed_entries else "Move failed"
        )

        if self.staged_items and (
            submitted or failed_entries or excluded_entries or active_entries
        ):
            retained: list[dict[str, Any]] = []
            for item in self.staged_items:
                staged_path = str(item.get("path") or "")
                norm_staged = self._norm_path(staged_path) if staged_path else ""

                if submitted and norm_staged not in submitted:
                    retained.append(item)
                    continue

                matched_failures: list[tuple[str, str]] = []
                for f_path, f_norm, f_reason in failed_entries:
                    if norm_staged and (
                        f_norm == norm_staged
                        or is_subpath_or_equal(f_path, staged_path)
                    ):
                        matched_failures.append((f_path, f_reason))

                if matched_failures:
                    item["status"] = "Failed"
                    if len(matched_failures) == 1 and (
                        self._norm_path(matched_failures[0][0]) == norm_staged
                    ):
                        item["error"] = matched_failures[0][1]
                    else:
                        summary_parts = [
                            f"{os.path.basename(fp) or fp}: {fr}"
                            for fp, fr in matched_failures[:3]
                        ]
                        if len(matched_failures) > 3:
                            summary_parts.append(f"+{len(matched_failures) - 3} more")
                        item["error"] = sanitize_notification_text(
                            "; ".join(summary_parts)
                        )
                    retained.append(item)
                    continue

                matched_excluded = any(
                    norm_staged
                    and (
                        e_norm == norm_staged
                        or is_subpath_or_equal(e_path, staged_path)
                    )
                    for e_path, e_norm in excluded_entries
                )
                if matched_excluded:
                    item.pop("error", None)
                    retained.append(item)
                    continue

                matched_active = any(
                    norm_staged
                    and (
                        a_norm == norm_staged
                        or is_subpath_or_equal(a_path, staged_path)
                    )
                    for a_path, a_norm in active_entries
                )
                if (
                    status == "failed"
                    and processed_count == 0
                    and (matched_active or norm_staged in submitted)
                ):
                    item["status"] = "Failed"
                    item["error"] = fallback_reason
                    retained.append(item)
                    continue

                if not submitted and not matched_active:
                    retained.append(item)

            self.staged_items = retained
            self._rebuild_staged_index()

        self.processed_result = result_dict
        self._last_completed_result = result_dict

        clean_final_msg = sanitize_notification_text(final_msg)

        if warn_note:
            notify(warn_note, type="warning")

        if status == "partial":
            self._show_help_button(self.HELP_URL)
            notify(
                clean_final_msg,
                type="warning",
                caption="DropZone Partial Failure",
                help_url=self.HELP_URL,
            )
        elif status == "failed":
            self._show_help_button(self.HELP_URL)
            notify(
                clean_final_msg,
                type="error",
                caption="DropZone Failed",
                help_url=self.HELP_URL,
            )

        if status == "success" and not self.staged_items:
            self.update_status_msg(clean_final_msg)
            self.dismiss(result_dict)
            return

        self._refresh_table()
        if self.staged_items:
            remaining = len(self.staged_items)
            self.update_status_msg(
                f"{clean_final_msg} {remaining} staged item(s) remain in queue."
            )
        else:
            self.update_status_msg(clean_final_msg)

    @work(exclusive=True, thread=True)
    def run_drop_execute_worker(self) -> None:
        """Execute the confirmed drop batch under one undo session in a worker thread."""
        app_ref = getattr(self, "_app_ref", None)
        batch_plan = getattr(self, "_pending_batch_plan", None)
        coordinator = getattr(self, "_coordinator", None)
        flush_trash = bool(getattr(self, "_pending_drop_flush_trash", False))
        self._pending_drop_flush_trash = False
        self._drop_duplicates_reviewed = False

        if batch_plan is not None and coordinator is not None:
            self._pending_batch_plan = None
            self._pending_drop = []
            try:
                batch_result = coordinator.execute_batch(
                    batch_plan,
                    flush_trash=flush_trash,
                    flush_trashed_only=flush_trash,
                )
                active_items = [
                    it
                    for it in batch_plan.items
                    if not getattr(it, "is_excluded", False)
                ]
                excluded_paths = [
                    str(it.source_path)
                    for it in batch_plan.items
                    if getattr(it, "is_excluded", False)
                    and getattr(it, "source_path", None)
                ]
                active_paths = [
                    str(it.source_path)
                    for it in active_items
                    if getattr(it, "source_path", None)
                ]
                handled_total = (
                    batch_result.moved_count
                    + batch_result.staged_count
                    + batch_result.trashed_count
                )
                succeeded_files = handled_total or (
                    len(active_items)
                    if batch_result.failed_count == 0
                    and batch_result.skipped_count == 0
                    else 0
                )
                failed_items: list[dict[str, Any]] = []
                for raw_fail in getattr(batch_result, "failed", None) or []:
                    if not isinstance(raw_fail, dict):
                        continue
                    raw_src = str(
                        raw_fail.get("source")
                        or raw_fail.get("source_path")
                        or raw_fail.get("path")
                        or ""
                    )
                    resolved_src = self._resolve_failed_source_path(raw_src, batch_plan)
                    clean_reason = sanitize_notification_text(
                        raw_fail.get("reason") or raw_fail.get("error") or "Move failed"
                    )
                    failed_items.append(
                        {
                            "source": resolved_src,
                            "path": resolved_src,
                            "reason": clean_reason,
                            "error": clean_reason,
                            "status": "failed",
                        }
                    )
                failed_files = max(
                    int(batch_result.failed_count or 0), len(failed_items)
                )
                processed_items = [
                    {
                        "path": tr.get("base_dir"),
                        "summary": tr.get("summary"),
                        "file_count": len(grp.rel_files),
                        "status": "success",
                    }
                    for grp, tr in zip(batch_plan.groups, batch_result.target_results)
                ]
                count_parts = [f"{batch_result.moved_count} moved"]
                if batch_result.staged_count > 0:
                    count_parts.append(f"{batch_result.staged_count} staged")
                if batch_result.trashed_count > 0:
                    count_parts.append(f"{batch_result.trashed_count} trashed")
                counts_detail = ", ".join(count_parts)
                from app.core.plan_format import format_trash_handoff_warning

                warn_note = format_trash_handoff_warning(batch_result.trash_handoff)
                err_note = f" {warn_note}" if warn_note else ""
                fail_summary = self._format_failure_summary(failed_items)
                if failed_files == 0:
                    status = "success"
                    final_msg = (
                        f"Completed triage of {succeeded_files} dropped item(s) "
                        f"({counts_detail}).{err_note}"
                    )
                elif succeeded_files > 0:
                    status = "partial"
                    err_detail = f" Errors: {fail_summary}" if fail_summary else ""
                    final_msg = (
                        f"Completed triage of {succeeded_files} item(s) "
                        f"({counts_detail}, {failed_files} failed).{err_note}{err_detail}"
                    )
                else:
                    status = "failed"
                    final_msg = (
                        f"Dropzone triage failed for {failed_files} item(s): {fail_summary}"
                        if fail_summary
                        else f"Dropzone triage failed for {failed_files} item(s)."
                    )

                result_dict = {
                    "status": status,
                    "session_id": batch_result.session_id,
                    "destination_dir": batch_result.resolved_dest,
                    "processed_count": succeeded_files,
                    "moved_count": batch_result.moved_count,
                    "staged_count": batch_result.staged_count,
                    "trashed_count": batch_result.trashed_count,
                    "trash_handoff": batch_result.trash_handoff,
                    "failed_files": failed_files,
                    "items": processed_items,
                    "failed_items": failed_items,
                    "succeeded_count": len(processed_items),
                    "failed_count": int(batch_result.failed_count or failed_files),
                    "total_count": len(batch_plan.groups),
                }
                self.processed_result = result_dict
                with suppress(*_UI_QUERY_ERRORS):
                    if app_ref:
                        app_ref.call_from_thread(
                            self._finalize_drop_execution,
                            result_dict,
                            final_msg,
                            warn_note,
                            excluded_paths=excluded_paths,
                            active_paths=active_paths,
                        )
                    else:
                        self._finalize_drop_execution(
                            result_dict,
                            final_msg,
                            warn_note,
                            excluded_paths=excluded_paths,
                            active_paths=active_paths,
                        )
            except Exception as e:
                logger.exception(f"Error during dropzone relocation: {e}")
                coordinator.close_batch(batch_plan)
                if app_ref:
                    app_ref.call_from_thread(
                        self.update_status_msg, f"Dropzone triage error: {e}"
                    )
            return

        pending = list(getattr(self, "_pending_drop", []))
        self._pending_drop = []
        processed_items = []
        failed_items = []
        outcomes = []
        try:
            from app.core.pipeline import SortPipeline, restore_rerooted_source_dir

            for item in pending:
                try:
                    src_dir = item.get("path")
                    src_dir_was_dir = bool(src_dir and os.path.isdir(src_dir))
                    outcome = SortPipeline(item["session"]).execute(
                        item["plan"],
                        flush_trash=flush_trash,
                        flush_trashed_only=flush_trash,
                    )
                    restore_rerooted_source_dir(
                        src_dir,
                        was_dir=src_dir_was_dir,
                        re_rooted=bool(item.get("re_rooted")),
                    )
                    outcomes.append(outcome)
                    processed_items.append(
                        {
                            "path": item["path"],
                            "summary": outcome.summary,
                            "file_count": item.get("file_count", 1),
                            "status": "success",
                        }
                    )
                except Exception as e:
                    logger.exception(
                        f"Error during dropzone relocation for {item.get('path')}: {e}"
                    )
                    failed_items.append(
                        {
                            "path": item.get("path"),
                            "error": str(e),
                            "file_count": item.get("file_count", 1),
                            "status": "failed",
                        }
                    )
                finally:
                    from app.core.db_conn import DB_ERRORS

                    try:
                        item["session"].close()
                    except (
                        OSError,
                        RuntimeError,
                        ValueError,
                        AttributeError,
                        SortifyBaseError,
                        *DB_ERRORS,
                    ) as close_err:
                        logger.debug(
                            "Failed to close drop item session (%s)",
                            type(close_err).__name__,
                        )

            succeeded_files = sum(
                int(fc) if isinstance(fc := i.get("file_count"), (int, str)) else 0
                for i in processed_items
            )
            failed_files = sum(
                int(fc) if isinstance(fc := i.get("file_count"), (int, str)) else 0
                for i in failed_items
            )
            total_items = len(pending)

            fallback_trash_errors: dict[str, str] = {}
            for o in outcomes:
                th = (o.summary or {}).get("trash_handoff") if o.summary else None
                if isinstance(th, dict):
                    fallback_trash_errors.update(th.get("errors") or {})
            from app.core.plan_format import format_trash_handoff_warning

            fb_warn = format_trash_handoff_warning({"errors": fallback_trash_errors})
            fb_err_note = f" {fb_warn}" if fb_warn else ""

            if not failed_items:
                status = "success"
                final_msg = (
                    f"Completed triage of {succeeded_files} dropped item(s): "
                    + " ".join(o.describe() for o in outcomes)
                    + fb_err_note
                )
            elif processed_items:
                status = "partial"
                err_summary = "; ".join(
                    f"{item['path']}: {item['error']}" for item in failed_items
                )
                descriptions = " ".join(o.describe() for o in outcomes)
                final_msg = (
                    f"Completed triage of {succeeded_files} item(s) "
                    f"({len(processed_items)} succeeded, {len(failed_items)} failed): "
                    f"{descriptions} Errors: {err_summary}{fb_err_note}"
                )
            else:
                status = "failed"
                err_summary = "; ".join(
                    f"{item['path']}: {item['error']}" for item in failed_items
                )
                final_msg = f"Dropzone triage failed for all {len(failed_items)} item(s): {err_summary}"

            result_dict = {
                "status": status,
                "processed_count": succeeded_files,
                "failed_files": failed_files,
                "items": processed_items,
                "failed_items": failed_items,
                "succeeded_count": len(processed_items),
                "failed_count": len(failed_items),
                "total_count": total_items,
            }
            self.processed_result = result_dict
            with suppress(*_UI_QUERY_ERRORS):
                if app_ref:
                    app_ref.call_from_thread(
                        self._finalize_drop_execution,
                        result_dict,
                        final_msg,
                        fb_warn,
                    )
                else:
                    self._finalize_drop_execution(result_dict, final_msg, fb_warn)
        except Exception as e:
            logger.exception(f"Error during dropzone relocation: {e}")
            from app.core.db_conn import DB_ERRORS

            for item in pending:
                try:
                    item["session"].close()
                except (
                    OSError,
                    RuntimeError,
                    ValueError,
                    AttributeError,
                    SortifyBaseError,
                    *DB_ERRORS,
                ) as close_err:
                    logger.debug(
                        "Failed to close drop session after error (%s)",
                        type(close_err).__name__,
                    )
            if app_ref:
                app_ref.call_from_thread(
                    self.update_status_msg, f"Dropzone triage error: {e}"
                )
