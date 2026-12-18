"""Review Queue modal for inspecting and resolving held ambiguous files."""

from __future__ import annotations

import logging
from contextlib import suppress
from typing import Any

from textual import on
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.widgets import Button, DataTable, Input, Label, Select, Static

from app.core.pipeline import approve_review_queue_item, dismiss_review_queue_item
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
    """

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
                        placeholder="Filter by file path, reason, or suggested folder...",
                        id="review-search-input",
                    )
                    search_inp.tooltip = (
                        "Filter review queue entries by path, reason, or folder"
                    )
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

            with ModalActionBar():
                btn_approve = Button(
                    "Approve / Move",
                    id="btn-review-approve",
                    variant="primary",
                )
                btn_approve.tooltip = (
                    "Move selected or highlighted item(s) to the chosen folder"
                )
                yield btn_approve

                btn_toggle = Button(
                    "Toggle Select",
                    id="btn-review-toggle-select",
                )
                btn_toggle.tooltip = "Toggle bulk selection on the highlighted row"
                yield btn_toggle

                btn_dismiss = Button(
                    "Dismiss",
                    id="btn-review-dismiss",
                    variant="warning",
                )
                btn_dismiss.tooltip = (
                    "Dismiss selected or highlighted item(s) and keep files in place"
                )
                yield btn_dismiss

                btn_close = Button("Close", id="btn-review-close")
                btn_close.tooltip = "Close the Review Queue dialog"
                yield btn_close

    def on_mount(self) -> None:
        """Initialize table columns and load review queue items."""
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

    def _reload_items(self) -> None:
        """Reload items from the local database and re-render the table."""
        if self.db is not None and hasattr(self.db, "list_review_queue_items"):
            self._items = list(
                self.db.list_review_queue_items(
                    base_dir=self.base_dir or None,
                    status=self._status_filter,
                )
            )
        else:
            self._items = []
        valid_ids = {int(it["id"]) for it in self._items if it.get("id") is not None}
        self._selected_ids.intersection_update(valid_ids)
        self._apply_filter()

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
            ]
        self._render_table()

    def _render_table(self) -> None:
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

    def _update_detail_panel(self) -> None:
        """Update the detail panel and suggested folder input for the highlighted row."""
        panel = self.query_one("#review-detail-panel", Static)
        item = self._get_highlighted_item()
        if item is None:
            panel.update("No held review items match the current filter.")
            return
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
        panel.update(
            f"File: {src} | Reason: {reason} ({raw_reason})\n"
            f"Suggested folder: {suggested} | Confidence: {conf} | Status: {item.get('status')}"
        )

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
        """Toggle bulk selection on the currently highlighted row."""
        item = self._get_highlighted_item()
        if item is None:
            return
        item_id = int(item["id"])
        if item_id in self._selected_ids:
            self._selected_ids.remove(item_id)
        else:
            self._selected_ids.add(item_id)
        self._render_table()

    @on(Select.Changed, "#review-status-filter")
    def on_status_filter_changed(self, event: Select.Changed) -> None:
        """Reload queue items when the status filter changes."""
        val = str(event.value or "pending")
        if val != self._status_filter:
            self._status_filter = val
            self._reload_items()

    @on(Input.Changed, "#review-search-input")
    def on_search_input_changed(self, event: Input.Changed) -> None:
        """Filter displayed rows as the search query changes."""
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
        """Approve and move selected or highlighted pending item(s)."""
        if self.db is None:
            self.notify("Review database is not available.", severity="error")
            return
        targets = self._get_target_items()
        if not targets:
            self.notify("No review item selected.", severity="warning")
            return

        folder_input = self.query_one("#review-folder-input", Input).value.strip()
        approved_count = 0
        errors: list[str] = []
        for item in targets:
            if item.get("status") != "pending":
                continue
            item_id = int(item["id"])
            chosen = folder_input or item.get("suggested_folder")
            res = approve_review_queue_item(
                self.db,
                item_id,
                target_folder=chosen,
                settings=self.runtime_settings,
            )
            if res.get("ok"):
                approved_count += 1
                self._selected_ids.discard(item_id)
                self._changed = True
            else:
                errors.append(str(res.get("error") or f"Failed to approve #{item_id}"))

        self._reload_items()
        if approved_count > 0:
            self.notify(
                f"Approved and moved {approved_count} item(s).",
                severity="information",
            )
        if errors:
            self.notify(errors[0], severity="error")

    @on(Button.Pressed, "#btn-review-dismiss")
    def on_dismiss_pressed(self) -> None:
        """Dismiss selected or highlighted item(s) in bulk, keeping files in place."""
        if self.db is None:
            self.notify("Review database is not available.", severity="error")
            return
        targets = self._get_target_items()
        if not targets:
            self.notify("No review item selected.", severity="warning")
            return

        dismissed_count = 0
        for item in targets:
            item_id = int(item["id"])
            res = dismiss_review_queue_item(self.db, item_id)
            if res.get("ok"):
                dismissed_count += 1
                self._selected_ids.discard(item_id)
                self._changed = True

        self._reload_items()
        with suppress(AttributeError):
            self.notify(
                f"Dismissed {dismissed_count} item(s); files kept in place.",
                severity="information",
            )
