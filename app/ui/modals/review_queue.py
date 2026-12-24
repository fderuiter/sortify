"""Review Queue modal for inspecting and resolving held ambiguous files."""

from __future__ import annotations

import logging
import os
import sqlite3
from contextlib import suppress
from typing import Any

from textual import on, work
from textual.app import AppError, ComposeResult, ScreenError
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.css.query import NoMatches, QueryError
from textual.widgets import Button, DataTable, Input, Label, Select, Static
from textual.worker import get_current_worker

from app.core.pipeline import approve_review_queue_items, dismiss_review_queue_items
from app.ui.heading import Heading
from app.ui.layout import ModalActionBar, ModalBox, ResponsiveModalScreen
from app.ui.markup_utils import escape_textual_markup

logger = logging.getLogger(__name__)

_REASON_LABELS: dict[str, str] = {
    "low_similarity_outlier": "Low similarity outlier",
    "low_cohesion_cluster": "Low cohesion cluster",
    "rejected_target": "Rejected target folder",
    "unsupported_fallback": "Unsupported / fallback file",
    "ambiguous": "Ambiguous routing",
}


def format_ambiguity_reason_label(raw_reason: Any) -> str:
    """Format an internal ambiguity reason code into a human-readable label."""
    key = str(raw_reason or "").strip().lower()
    if not key:
        return "Ambiguous routing"
    return _REASON_LABELS.get(key, key.replace("_", " ").capitalize())


class ReviewQueueModal(ResponsiveModalScreen[bool]):
    """Modal dialog for filtering, inspecting, approving, or bulk-dismissing held review items."""

    BINDINGS = [
        Binding("escape", "close_modal", "Close", show=True),
        Binding("space", "toggle_selected_row", "Select", show=True),
        Binding("question_mark", "open_help_overlay(True)", "Help", show=False),
        Binding("f1", "open_help_overlay(False)", "Help", show=False),
    ]

    MODAL_CSS = """
    .review-queue-box {
        border: thick $primary;
        width: 96;
        max-width: 96%;
        height: 88%;
        max-height: 94%;
        padding: 0 1;
        layout: vertical;
        overflow-y: hidden;
    }
    .review-queue-box .modal-body {
        height: 1fr;
    }
    .review-queue-title {
        text-style: bold;
        color: $primary;
        margin-bottom: 1;
    }
    .review-filter-bar {
        height: auto;
        width: 100%;
        margin-bottom: 1;
    }
    #review-status-filter {
        width: 22;
        margin-right: 1;
    }
    #review-search-input {
        width: 1fr;
    }
    #review-queue-table {
        height: 8;
        min-height: 5;
        margin-bottom: 1;
    }
    .review-detail-panel {
        height: auto;
        padding: 0 1;
        margin-bottom: 1;
        border: round $panel;
        color: $text;
    }
    .review-dest-bar {
        height: auto;
        width: 100%;
        margin-bottom: 1;
    }
    #review-folder-input {
        width: 1fr;
    }
    .review-status-line {
        height: auto;
        color: $text-muted;
        margin-bottom: 1;
    }
    .review-button-row {
        dock: bottom;
        width: 100%;
        margin-top: 1;
        layout: grid;
        grid-size: 3;
        grid-columns: 1fr 1fr 1fr;
        grid-gutter: 0 1;
        height: auto;
    }
    .review-button-row Button {
        width: 100%;
        min-width: 0;
        margin: 0;
    }
    ReviewQueueModal {
        &.compact .review-button-row {
            margin-top: 0;
        }
        &.narrow .review-button-row {
            grid-size: 2;
            grid-columns: 1fr 1fr;
        }
        &.compact .review-button-row Button {
            height: 1;
            min-height: 1;
            border: none;
            padding: 0 1;
        }
    }
    """

    _ACTION_CONTROL_SELECTORS: tuple[str, ...] = (
        "#btn-review-approve",
        "#btn-review-dismiss",
        "#btn-review-preview",
        "#btn-review-toggle-select",
        "#review-status-filter",
        "#review-search-input",
        "#review-folder-input",
    )

    def __init__(
        self,
        db: Any = None,
        base_dir: str | None = None,
        runtime_settings: Any = None,
    ) -> None:
        super().__init__()
        self.db = db
        self.base_dir = base_dir
        self.runtime_settings = runtime_settings
        self._items: list[dict[str, Any]] = []
        self._filtered_items: list[dict[str, Any]] = []
        self._selected_ids: set[int] = set()
        self._status_filter: str = "pending"
        self._search_query: str = ""
        self._changed: bool = False
        self._in_flight: bool = False
        self._active_busy_token: dict[str, Any] | None = None
        self._reload_epoch: int = 0
        self._last_highlighted_id: int | None = None

    def compose(self) -> ComposeResult:
        """Compose the Review Queue modal layout."""
        with ModalBox(classes="modal-box review-queue-box"):
            yield Heading(
                "Review Queue — Held Ambiguous Files", classes="review-queue-title"
            )
            with VerticalScroll(classes="modal-body"):
                with Horizontal(classes="review-filter-bar"):
                    sel_status = Select(
                        options=[
                            ("Pending", "pending"),
                            ("All", "all"),
                            ("Approved", "approved"),
                            ("Dismissed", "dismissed"),
                        ],
                        value="pending",
                        allow_blank=False,
                        id="review-status-filter",
                    )
                    sel_status.tooltip = "Filter review queue items by status"
                    yield sel_status
                    search_inp = Input(
                        placeholder="Filter by file path, reason, folder, or backend...",
                        id="review-search-input",
                    )
                    search_inp.tooltip = "Filter review queue entries by path, reason, folder, or routing provenance"
                    yield search_inp

                table: DataTable[str] = DataTable(
                    id="review-queue-table",
                    cursor_type="row",
                    zebra_stripes=True,
                )
                table.tooltip = "Held ambiguous files awaiting review (Space to select for bulk actions)"
                yield table

                yield Static(
                    "Select a row to inspect ambiguity details.",
                    id="review-detail-panel",
                    classes="review-detail-panel",
                )

                with Vertical(classes="review-dest-bar"):
                    yield Label(
                        "Destination folder (for Approve / Move):",
                        classes="field-label",
                    )
                    folder_inp = Input(
                        placeholder="e.g. Finance/Invoices (leave empty to use suggested folder)",
                        id="review-folder-input",
                    )
                    folder_inp.tooltip = "Target folder relative to workspace for approving selected item(s)"
                    yield folder_inp

                yield Static("", id="review-status-line", classes="review-status-line")

            btn_close = Button("Close", id="btn-review-close")
            btn_close.tooltip = "Close the Review Queue dialog"

            btn_toggle = Button(
                "Toggle Select",
                id="btn-review-toggle-select",
            )
            btn_toggle.tooltip = "Toggle bulk selection on the highlighted row"

            btn_preview = Button(
                "Preview File",
                id="btn-review-preview",
            )
            btn_preview.tooltip = "Preview the highlighted file in read-only mode"

            btn_dismiss = Button(
                "Dismiss",
                id="btn-review-dismiss",
                variant="warning",
            )
            btn_dismiss.tooltip = (
                "Dismiss selected or highlighted item(s) and keep files in place"
            )

            btn_approve = Button(
                "Approve / Move",
                id="btn-review-approve",
                variant="primary",
            )
            btn_approve.tooltip = (
                "Move selected or highlighted item(s) to the chosen folder"
            )

            yield ModalActionBar(
                left=[btn_close],
                center=[btn_toggle, btn_preview],
                right=[btn_dismiss, btn_approve],
                grid=True,
                classes="review-button-row",
            )

    def on_mount(self) -> None:
        """Initialize table columns and load review queue items."""
        super().on_mount()
        table = self.query_one("#review-queue-table", DataTable)
        table.add_columns(
            "Sel",
            "ID",
            "File Path",
            "Ambiguity Reason",
            "Suggested Folder",
            "Conf",
            "Status",
        )
        self._reload_items()

    def _set_busy_controls(self, busy: bool, status_text: str | None = None) -> None:
        """Toggle modal busy state via ``ResponsiveModalScreen.set_busy``."""
        if busy:
            self._in_flight = True
            token = self.set_busy(
                True,
                message=status_text or "",
                disable_selectors=self._ACTION_CONTROL_SELECTORS,
                banner_selector="#review-status-line" if status_text else None,
                toggle_banner_visibility=False,
                announce_message="",
            )
            self._active_busy_token = token
        else:
            token = self._active_busy_token
            self._active_busy_token = None
            if token is not None:
                self.set_busy(
                    False,
                    disable_selectors=self._ACTION_CONTROL_SELECTORS,
                    banner_selector=token.get("banner_selector"),
                    toggle_banner_visibility=False,
                    token=token,
                )
            elif self.is_busy:
                self.set_busy(
                    False,
                    disable_selectors=self._ACTION_CONTROL_SELECTORS,
                    toggle_banner_visibility=False,
                )
            self._in_flight = self.is_busy
            if status_text is not None and self.is_attached and self.is_mounted:
                with suppress(NoMatches, QueryError, AppError, ScreenError):
                    self.query_one("#review-status-line", Static).update(status_text)

    def _dispatch_to_ui(self, callback: Any, *args: Any) -> None:
        """Schedule a UI callback from a background worker thread if mounted."""
        self.dispatch_to_ui(callback, *args)

    def _reload_items(self) -> None:
        """Trigger a background reload of review queue items from SQLite."""
        if self._in_flight or self.is_busy:
            return
        self._reload_epoch += 1
        epoch = self._reload_epoch
        self._set_busy_controls(True, "Loading review queue items...")
        self._load_items_worker(
            epoch,
            self.db,
            self.base_dir or None,
            self._status_filter,
        )

    @work(thread=True, exclusive=True, group="review-queue-io")
    def _load_items_worker(
        self,
        epoch: int,
        db: Any,
        base_dir: str | None,
        status_filter: str,
    ) -> None:
        """Load review queue rows off the Textual UI thread."""
        worker = get_current_worker()
        if worker.is_cancelled or epoch != self._reload_epoch:
            return
        items: list[dict[str, Any]] = []
        error_msg: str | None = None
        if db is not None and hasattr(db, "list_review_queue_items"):
            try:
                items = list(
                    db.list_review_queue_items(
                        base_dir=base_dir,
                        status=status_filter,
                    )
                )
            except (sqlite3.Error, OSError, RuntimeError, ValueError) as exc:
                logger.warning("Failed to reload review queue items: %s", exc)
                error_msg = f"Failed to load review queue items: {exc}"
        if worker.is_cancelled or epoch != self._reload_epoch:
            return
        self._dispatch_to_ui(self._apply_loaded_items, epoch, items, error_msg)

    def _apply_loaded_items(
        self,
        epoch: int,
        items: list[dict[str, Any]],
        error_msg: str | None = None,
    ) -> None:
        """Apply items loaded on the worker thread to the table and restore controls."""
        if not self.is_attached or not self.is_mounted or epoch != self._reload_epoch:
            return
        self._items = items
        valid_ids = {int(it["id"]) for it in self._items if it.get("id") is not None}
        self._selected_ids.intersection_update(valid_ids)
        self._set_busy_controls(False)
        with suppress(NoMatches, QueryError, AppError, ScreenError):
            self._apply_filter()
        if error_msg:
            with suppress(AttributeError, AppError, ScreenError):
                self.notify(error_msg, severity="error")

    def _apply_filter(self) -> None:
        """Apply the text search filter and rebuild DataTable rows."""
        q = self._search_query.strip().lower()
        if not q:
            self._filtered_items = list(self._items)
        else:
            self._filtered_items = [
                it
                for it in self._items
                if q in str(it.get("source_path") or "").lower()
                or q in str(it.get("ambiguity_reason") or "").lower()
                or q
                in format_ambiguity_reason_label(it.get("ambiguity_reason")).lower()
                or q in str(it.get("suggested_folder") or "").lower()
                or q in str(it.get("status") or "").lower()
                or q in str(it.get("clustering_backend") or "").lower()
                or q in str(it.get("fallback_reason") or "").lower()
                or q in str(it.get("routed_by") or "").lower()
                or q in str(it.get("routing_match") or "").lower()
            ]
        self._render_table()

    def _render_table(self, *, preserve_cursor_row: int | None = None) -> None:
        """Render ``_filtered_items`` into the DataTable."""
        table = self.query_one("#review-queue-table", DataTable)
        table.clear(columns=False)
        for item in self._filtered_items:
            item_id = int(item["id"])
            sel_mark = "[x]" if item_id in self._selected_ids else "[ ]"
            reason_label = format_ambiguity_reason_label(item.get("ambiguity_reason"))
            suggested = str(item.get("suggested_folder") or "-")
            conf = (
                f"{float(item['confidence']):.2f}"
                if item.get("confidence") is not None
                else "-"
            )
            status_label = str(item.get("status") or "pending").capitalize()
            table.add_row(
                sel_mark,
                str(item_id),
                str(item.get("source_path") or ""),
                reason_label,
                suggested,
                conf,
                status_label,
                key=str(item_id),
            )
        if preserve_cursor_row is not None and self._filtered_items:
            target_row = min(max(preserve_cursor_row, 0), len(self._filtered_items) - 1)
            table.move_cursor(row=target_row)
        self._update_status_line()
        self._update_detail_panel()

    def _get_highlighted_item(self) -> dict[str, Any] | None:
        """Return the currently highlighted item dict, if any."""
        if not self._filtered_items:
            return None
        table = self.query_one("#review-queue-table", DataTable)
        row_idx = table.cursor_row
        if 0 <= row_idx < len(self._filtered_items):
            return self._filtered_items[row_idx]
        return self._filtered_items[0]

    def _clear_folder_input(self) -> None:
        """Clear the destination folder override input safely."""
        with suppress(NoMatches, QueryError):
            self.query_one("#review-folder-input", Input).value = ""

    def _update_detail_panel(self) -> None:
        """Update the detail panel and reset folder override input when the highlighted row changes."""
        panel = self.query_one("#review-detail-panel", Static)
        item = self._get_highlighted_item()
        if item is None:
            if self._last_highlighted_id is not None:
                self._last_highlighted_id = None
                self._clear_folder_input()
            panel.update("No held review items match the current filter.")
            return
        item_id = int(item["id"])
        if item_id != self._last_highlighted_id:
            self._last_highlighted_id = item_id
            self._clear_folder_input()
        src = escape_textual_markup(str(item.get("source_path") or ""))
        reason = escape_textual_markup(
            format_ambiguity_reason_label(item.get("ambiguity_reason"))
        )
        raw_reason = escape_textual_markup(str(item.get("ambiguity_reason") or ""))
        suggested = escape_textual_markup(str(item.get("suggested_folder") or "None"))
        conf = (
            f"{float(item['confidence']):.2f}"
            if item.get("confidence") is not None
            else "N/A"
        )
        lines = [
            f"File: {src} | Reason: {reason} ({raw_reason})",
            f"Suggested folder: {suggested} | Confidence: {conf} | Status: {item.get('status')}",
        ]
        prov_parts: list[str] = []
        if item.get("clustering_backend"):
            prov_parts.append(
                f"Backend: {escape_textual_markup(str(item['clustering_backend']))}"
            )
        if item.get("routed_by"):
            prov_parts.append(
                f"Routed by: {escape_textual_markup(str(item['routed_by']))}"
            )
        if item.get("routing_match"):
            prov_parts.append(
                f"Match: {escape_textual_markup(str(item['routing_match']))}"
            )
        if prov_parts:
            lines.append(" | ".join(prov_parts))
        if item.get("fallback_reason"):
            lines.append(
                f"Fallback reason: {escape_textual_markup(str(item['fallback_reason']))}"
            )
        panel.update("\n".join(lines))

    def _update_status_line(self) -> None:
        """Update the summary status line below the table."""
        status_widget = self.query_one("#review-status-line", Static)
        total = len(self._filtered_items)
        selected = len(self._selected_ids)
        status_widget.update(
            f"Showing {total} item(s) (filter: {self._status_filter}) | {selected} selected for bulk action."
        )

    def _get_target_items(self) -> list[dict[str, Any]]:
        """Return bulk-selected items, or the single highlighted item if none selected."""
        if self._selected_ids:
            return [
                it for it in self._filtered_items if int(it["id"]) in self._selected_ids
            ]
        highlighted = self._get_highlighted_item()
        return [highlighted] if highlighted is not None else []

    def action_close_modal(self) -> None:
        """Close the modal and return whether any queue items changed."""
        self.dismiss(self._changed)

    def action_toggle_selected_row(self) -> None:
        """Toggle bulk selection on the currently highlighted row while preserving cursor position."""
        if self._in_flight or self.is_busy:
            return
        item = self._get_highlighted_item()
        if item is None:
            return
        table = self.query_one("#review-queue-table", DataTable)
        prev_row = table.cursor_row
        item_id = int(item["id"])
        if item_id in self._selected_ids:
            self._selected_ids.remove(item_id)
        else:
            self._selected_ids.add(item_id)
        self._render_table(preserve_cursor_row=prev_row)

    def _resolve_item_file_path(self, item: dict[str, Any]) -> tuple[str, str | None]:
        """Resolve ``(file_path, base_dir)`` for a review queue item."""
        src = str(item.get("source_path") or "").strip()
        item_base = str(item.get("base_dir") or self.base_dir or "").strip() or None
        if not src:
            return "", item_base
        if os.path.isabs(src) or not item_base:
            return os.path.normpath(src), item_base
        return os.path.normpath(os.path.join(item_base, src)), item_base

    def _open_file_preview(self, trigger_widget: Button | None = None) -> None:
        """Launch ExtractionPreviewModal in read-only mode without triggering a workspace rescan."""
        from app.config import AppSettings
        from app.ui.modals.reports import ExtractionPreviewModal

        item = self._get_highlighted_item()
        if item is None:
            with suppress(AttributeError):
                self.notify(
                    "No review item highlighted to preview.", severity="warning"
                )
            return
        file_path, item_base = self._resolve_item_file_path(item)
        if not file_path:
            with suppress(AttributeError):
                self.notify("File path unavailable for preview.", severity="warning")
            return

        settings = (
            self.runtime_settings
            or getattr(self.app, "settings", None)
            or AppSettings()
        )
        db = self.db if self.db is not None else getattr(self.app, "db", None)
        base_dir = item_base or getattr(self.app, "base_dir", None)

        def _on_preview_closed(_result: int | None) -> None:
            if trigger_widget is not None:
                with suppress(NoMatches, QueryError, LookupError, AttributeError):
                    trigger_widget.focus()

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

    @on(Button.Pressed, "#btn-review-preview")
    def on_preview_pressed(self, event: Button.Pressed) -> None:
        """Open read-only ExtractionPreviewModal for the highlighted review item."""
        if self._in_flight:
            return
        self._open_file_preview(trigger_widget=event.button)

    @on(Select.Changed, "#review-status-filter")
    def on_status_filter_changed(self, event: Select.Changed) -> None:
        """Reload queue items when the status filter changes."""
        if self._in_flight:
            return
        val = str(event.value or "pending")
        if val != self._status_filter:
            self._status_filter = val
            self._reload_items()

    @on(Input.Changed, "#review-search-input")
    def on_search_input_changed(self, event: Input.Changed) -> None:
        """Filter displayed rows as the search query changes."""
        if self._in_flight or self.is_busy:
            return
        self._search_query = str(event.value or "")
        self._apply_filter()

    @on(DataTable.RowHighlighted, "#review-queue-table")
    def on_row_highlighted(self, _event: DataTable.RowHighlighted) -> None:
        """Refresh details when the cursor moves to a different row."""
        self._update_detail_panel()

    @on(Button.Pressed, "#btn-review-toggle-select")
    def on_toggle_select_pressed(self) -> None:
        """Handle Toggle Select button press."""
        self.action_toggle_selected_row()

    @on(Button.Pressed, "#btn-review-close")
    def on_close_pressed(self) -> None:
        """Handle Close button press."""
        self.action_close_modal()

    @on(Button.Pressed, "#btn-review-approve")
    def on_approve_pressed(self) -> None:
        """Approve and move selected or highlighted pending item(s) off the UI thread."""
        if self._in_flight or self.is_busy:
            return
        if self.db is None:
            self.notify("Review database is not available.", severity="error")
            return
        targets = [dict(it) for it in self._get_target_items()]
        if not targets:
            self.notify("No review item selected.", severity="warning")
            return
        pending_targets = [it for it in targets if it.get("status") == "pending"]
        non_pending_count = len(targets) - len(pending_targets)
        if not pending_targets:
            self.notify(
                "Selected review item(s) are not pending and cannot be approved.",
                severity="warning",
            )
            return
        if non_pending_count > 0:
            self.notify(
                f"Skipping {non_pending_count} non-pending item(s) during approval.",
                severity="warning",
            )

        folder_input = self.query_one("#review-folder-input", Input).value.strip()
        self._set_busy_controls(
            True, f"Approving {len(pending_targets)} review queue item(s)..."
        )
        self._approve_items_worker(
            pending_targets,
            folder_input,
            self.db,
            self.base_dir or None,
            self._status_filter,
            self.runtime_settings,
        )

    @work(thread=True, exclusive=True, group="review-queue-io")
    def _approve_items_worker(
        self,
        targets: list[dict[str, Any]],
        folder_input: str,
        db: Any,
        base_dir: str | None,
        status_filter: str,
        runtime_settings: Any,
    ) -> None:
        """Execute batched review approvals and reload queue rows on a background thread."""
        worker = get_current_worker()
        approved_ids: list[int] = []
        quarantined_messages: list[str] = []
        errors: list[str] = []
        refreshed_items: list[dict[str, Any]] | None = None
        try:
            pending_ids = [
                int(item["id"]) for item in targets if item.get("status") == "pending"
            ]
            if pending_ids and not worker.is_cancelled:
                try:
                    batch_res = approve_review_queue_items(
                        db,
                        pending_ids,
                        target_folder=folder_input or None,
                        settings=runtime_settings,
                        cancel_check=lambda: worker.is_cancelled,
                    )
                    approved_ids = [
                        int(iid) for iid in (batch_res.get("approved_ids") or [])
                    ]
                    quarantined_messages = [
                        str(msg)
                        for msg in (batch_res.get("quarantined_messages") or [])
                    ]
                    errors.extend(str(err) for err in (batch_res.get("errors") or []))
                except (sqlite3.Error, OSError, RuntimeError, ValueError) as exc:
                    errors.append(f"Failed to approve selected items: {exc}")

            if db is not None and hasattr(db, "list_review_queue_items"):
                try:
                    refreshed_items = list(
                        db.list_review_queue_items(
                            base_dir=base_dir,
                            status=status_filter,
                        )
                    )
                except (sqlite3.Error, OSError, RuntimeError, ValueError) as exc:
                    errors.append(f"Failed to refresh review queue: {exc}")
        finally:
            self._dispatch_to_ui(
                self._finish_approve_worker,
                approved_ids,
                quarantined_messages,
                errors,
                refreshed_items,
            )

    def _finish_approve_worker(
        self,
        approved_ids: list[int],
        quarantined_messages: list[str],
        errors: list[str],
        refreshed_items: list[dict[str, Any]] | None,
    ) -> None:
        """Apply bulk-approve results on the Textual UI thread and re-enable controls."""
        if not self.is_attached or not self.is_mounted:
            return
        self._reload_epoch += 1
        for item_id in approved_ids:
            self._selected_ids.discard(item_id)
            self._changed = True
        if approved_ids:
            self._clear_folder_input()
        if refreshed_items is not None:
            self._items = refreshed_items
            valid_ids = {
                int(it["id"]) for it in self._items if it.get("id") is not None
            }
            self._selected_ids.intersection_update(valid_ids)
        self._set_busy_controls(False)
        with suppress(NoMatches, QueryError, AppError, ScreenError):
            self._apply_filter()

        moved_normally = len(approved_ids) - len(quarantined_messages)
        if moved_normally > 0:
            with suppress(AttributeError, AppError, ScreenError):
                self.notify(
                    f"Approved and moved {moved_normally} item(s).",
                    severity="information",
                )
        if quarantined_messages:
            q_msg = (
                quarantined_messages[0]
                if len(quarantined_messages) == 1
                else f"{len(quarantined_messages)} item(s) quarantined: "
                + "; ".join(quarantined_messages)
            )
            with suppress(AttributeError, AppError, ScreenError):
                self.notify(q_msg, severity="warning")
        if errors:
            err_msg = (
                errors[0]
                if len(errors) == 1
                else f"{len(errors)} approval error(s): " + "; ".join(errors)
            )
            with suppress(AttributeError, AppError, ScreenError):
                self.notify(err_msg, severity="error")

    @on(Button.Pressed, "#btn-review-dismiss")
    def on_dismiss_pressed(self) -> None:
        """Dismiss selected or highlighted item(s) in bulk off the UI thread."""
        if self._in_flight or self.is_busy:
            return
        if self.db is None:
            self.notify("Review database is not available.", severity="error")
            return
        targets = [dict(it) for it in self._get_target_items()]
        if not targets:
            self.notify("No review item selected.", severity="warning")
            return
        pending_targets = [it for it in targets if it.get("status") == "pending"]
        non_pending_count = len(targets) - len(pending_targets)
        if not pending_targets:
            self.notify(
                "Selected review item(s) are not pending and cannot be dismissed.",
                severity="warning",
            )
            return
        if non_pending_count > 0:
            self.notify(
                f"Skipping {non_pending_count} non-pending item(s) during dismissal.",
                severity="warning",
            )

        self._set_busy_controls(
            True, f"Dismissing {len(pending_targets)} review queue item(s)..."
        )
        self._dismiss_items_worker(
            pending_targets,
            self.db,
            self.base_dir or None,
            self._status_filter,
        )

    @work(thread=True, exclusive=True, group="review-queue-io")
    def _dismiss_items_worker(
        self,
        targets: list[dict[str, Any]],
        db: Any,
        base_dir: str | None,
        status_filter: str,
    ) -> None:
        """Execute batched review dismissals and reload queue rows on a background thread."""
        worker = get_current_worker()
        dismissed_ids: list[int] = []
        errors: list[str] = []
        refreshed_items: list[dict[str, Any]] | None = None
        try:
            pending_ids = [int(item["id"]) for item in targets]
            if pending_ids and not worker.is_cancelled:
                try:
                    batch_res = dismiss_review_queue_items(db, pending_ids)
                    dismissed_ids = [
                        int(iid) for iid in (batch_res.get("dismissed_ids") or [])
                    ]
                    errors.extend(str(err) for err in (batch_res.get("errors") or []))
                except (sqlite3.Error, OSError, RuntimeError, ValueError) as exc:
                    errors.append(f"Failed to dismiss selected items: {exc}")

            if db is not None and hasattr(db, "list_review_queue_items"):
                try:
                    refreshed_items = list(
                        db.list_review_queue_items(
                            base_dir=base_dir,
                            status=status_filter,
                        )
                    )
                except (sqlite3.Error, OSError, RuntimeError, ValueError) as exc:
                    errors.append(f"Failed to refresh review queue: {exc}")
        finally:
            self._dispatch_to_ui(
                self._finish_dismiss_worker,
                dismissed_ids,
                errors,
                refreshed_items,
            )

    def _finish_dismiss_worker(
        self,
        dismissed_ids: list[int],
        errors: list[str],
        refreshed_items: list[dict[str, Any]] | None,
    ) -> None:
        """Apply bulk-dismiss results on the Textual UI thread and re-enable controls."""
        if not self.is_attached or not self.is_mounted:
            return
        self._reload_epoch += 1
        for item_id in dismissed_ids:
            self._selected_ids.discard(item_id)
            self._changed = True
        if refreshed_items is not None:
            self._items = refreshed_items
            valid_ids = {
                int(it["id"]) for it in self._items if it.get("id") is not None
            }
            self._selected_ids.intersection_update(valid_ids)
        self._set_busy_controls(False)
        with suppress(NoMatches, QueryError, AppError, ScreenError):
            self._apply_filter()

        if dismissed_ids or not errors:
            with suppress(AttributeError, AppError, ScreenError):
                self.notify(
                    f"Dismissed {len(dismissed_ids)} item(s); files kept in place.",
                    severity="information",
                )
        if errors:
            err_msg = (
                errors[0]
                if len(errors) == 1
                else f"{len(errors)} dismissal error(s): " + "; ".join(errors)
            )
            with suppress(AttributeError, AppError, ScreenError):
                self.notify(err_msg, severity="error")
