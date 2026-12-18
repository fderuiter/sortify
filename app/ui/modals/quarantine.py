"""Quarantine vault dialog."""

import logging
import os
import time
from collections.abc import Callable
from contextlib import contextmanager, suppress
from typing import Any, ClassVar

from textual import on, work
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.widgets import (
    Button,
    Checkbox,
    DataTable,
    Input,
    Label,
    RadioButton,
    RadioSet,
    Select,
    Static,
)
from textual.widgets.data_table import ColumnKey, RowKey

from app.core.domain_contracts import (
    TERMINAL_QUARANTINE_STATES,
    UI_VISIBLE_QUARANTINE_STATES,
)
from app.core.mover import is_subpath_or_equal
from app.core.path_utils import safe_relpath
from app.ui.heading import Heading
from app.ui.layout import ModalActionBar, ModalBox, ResponsiveModalScreen
from app.ui.markup_utils import (
    escape_textual_markup,
    format_labeled_markup_line,
    format_policy_action_label,
    literal_content,
)
from app.ui.modals.edit import DirectorySelectModal

logger = logging.getLogger(__name__)

_QUARANTINE_STATUS_LABELS: dict[str, str] = {
    "STAGED": "Staged",
    "QUARANTINED": "Quarantined",
    "MANUAL_REVIEW_REQUIRED": "Manual Review",
    "IN_INSPECTION": "In Inspection",
    "REDACTED": "Redacted",
    "ARCHIVED": "Archived",
    "UNARCHIVED": "Unarchived",
    "RELEASED": "Released",
    "DISMISSED": "Dismissed",
    "DEAD_LETTER_QUEUE": "Failed Queue",
}


def format_quarantine_status_label(raw_status: Any) -> str:
    """Format a quarantine DB status constant into a plain-language UI label."""
    text = str(raw_status or "").strip()
    if not text:
        return "-"
    upper = text.upper()
    if upper in _QUARANTINE_STATUS_LABELS:
        return _QUARANTINE_STATUS_LABELS[upper]
    return text.replace("_", " ").title()


def format_quarantine_job_label(raw_job_id: Any) -> str:
    """Format a quarantine job identifier for table display without internal mover prefixes."""
    text = str(raw_job_id or "").strip()
    if not text:
        return "-"
    for prefix in ("qjob_mover_", "qjob_"):
        if text.startswith(prefix):
            return f"Hold {text.removeprefix(prefix)}"
    return text


def format_quarantine_workspace_label(raw_base_dir: Any) -> str:
    """Format a quarantine record base directory into a compact workspace label for table display."""
    text = str(raw_base_dir or "").strip()
    if not text:
        return "-"
    stripped = text.rstrip("/\\")
    if not stripped:
        return text
    name = os.path.basename(stripped)
    return name or stripped


class QuarantineReleaseConfirmModal(ResponsiveModalScreen[dict[str, Any] | None]):
    """Confirmation dialog for releasing quarantined items to original workspaces or a custom folder."""

    BINDINGS = [
        Binding("escape", "cancel", "Cancel release", show=True),
        Binding("question_mark", "open_help_overlay(True)", "Help", show=False),
        Binding("f1", "open_help_overlay(False)", "Help", show=False),
    ]

    MODAL_CSS = """
    .release-confirm-box {
        border: thick $success;
        width: 74;
        max-width: 94%;
        height: auto;
        max-height: 92%;
        padding: 1 2;
        layout: vertical;
        overflow-y: hidden;
    }
    .release-confirm-title {
        text-style: bold;
        color: $success;
        margin-bottom: 1;
    }
    .release-target-info {
        margin-bottom: 1;
        color: $text;
    }
    .release-mode-label {
        text-style: bold;
        color: $text-muted;
        margin-bottom: 0;
    }
    #release-mode-radioset {
        width: 100%;
        height: auto;
        margin-bottom: 1;
        border: solid $primary;
        padding: 0 1;
    }
    #release-custom-controls {
        display: none;
        width: 100%;
        height: auto;
        margin-bottom: 1;
        layout: vertical;
    }
    #release-custom-controls.visible {
        display: block;
    }
    .release-custom-dir-row {
        width: 100%;
        height: auto;
        margin-bottom: 1;
        layout: horizontal;
        align: left middle;
    }
    #release-custom-dir-label {
        width: 1fr;
        color: $text;
        margin-right: 1;
    }
    #btn-release-choose-dir {
        width: auto;
        min-width: 16;
    }
    .release-warning-banner {
        display: none;
        width: 100%;
        height: auto;
        border: solid $warning;
        padding: 0 1;
        margin-bottom: 1;
        color: $warning;
    }
    .release-warning-banner.visible {
        display: block;
    }
    .release-warning-banner.info {
        border: solid $primary;
        color: $text-muted;
    }
    QuarantineReleaseConfirmModal {
        background: rgba(0, 0, 0, 0.75);
        &.compact .release-confirm-box, &.narrow .release-confirm-box {
            width: 96%;
            max-height: 96%;
            padding: 0 1;
        }
        &.compact .release-confirm-title,
        &.compact .release-target-info,
        &.compact #release-mode-radioset,
        &.compact #release-custom-controls,
        &.compact .release-custom-dir-row,
        &.compact .release-warning-banner {
            margin-bottom: 0;
        }
        &.narrow .release-custom-dir-row {
            layout: vertical;
            align: left top;
        }
        &.narrow #release-custom-dir-label {
            width: 100%;
            margin-right: 0;
        }
        &.compact #btn-release-choose-dir {
            height: 1;
            min-height: 1;
            border: none;
        }
    }
    """

    _MAX_PREVIEW_ITEMS: ClassVar[int] = 5

    def __init__(
        self,
        target_records: list[dict[str, Any]] | None = None,
        *,
        fallback_base_dir: str = "",
    ) -> None:
        super().__init__()
        self.target_records: list[dict[str, Any]] = list(target_records or [])
        self.fallback_base_dir: str = fallback_base_dir
        self.custom_dir: str | None = None

    def _compute_seed_dir(self) -> str:
        """Return shared workspace base_dir if all selected records share one, else fallback_base_dir."""
        record_bases = [
            str(rec.get("base_dir") or "").strip() for rec in self.target_records
        ]
        non_empty = [b for b in record_bases if b]
        if non_empty and len(non_empty) == len(self.target_records):
            normalized = {os.path.normcase(os.path.abspath(b)) for b in non_empty}
            if len(normalized) == 1:
                return non_empty[0]
        return self.fallback_base_dir or "."

    @classmethod
    def _format_target_preview(cls, target_records: list[dict[str, Any]]) -> str:
        """Format single- or multi-item release target summary with workspace context."""
        count = max(len(target_records), 1)
        if len(target_records) == 1:
            single = target_records[0]
            orig_path = str(single.get("original_filepath") or "")
            fname = os.path.basename(orig_path) if orig_path else ""
            job_id = str(single.get("job_id") or "")
            ws_label = format_quarantine_workspace_label(single.get("base_dir"))
            base_part = f"{fname or job_id} ({job_id})" if job_id else (fname or "-")
            if ws_label != "-":
                return f"Target file: {base_part} [Workspace: {ws_label}]"
            return f"Target file: {base_part}"

        if not target_records:
            noun = "item" if count == 1 else "items"
            return f"Target selection: {count} quarantined {noun}"

        unique_ws = list(
            dict.fromkeys(
                ws
                for rec in target_records
                if (ws := format_quarantine_workspace_label(rec.get("base_dir"))) != "-"
            )
        )
        ws_suffix = f" across {len(unique_ws)} workspace(s)" if unique_ws else ""
        lines = [f"Target selection: {count} quarantined items{ws_suffix}"]
        for rec in target_records[: cls._MAX_PREVIEW_ITEMS]:
            rec_orig = str(rec.get("original_filepath") or "")
            rec_job_id = str(rec.get("job_id") or "")
            rec_fname = os.path.basename(rec_orig) if rec_orig else rec_job_id
            ws_label = format_quarantine_workspace_label(rec.get("base_dir"))
            ws_tag = f" [{ws_label}]" if ws_label != "-" else ""
            if rec_job_id and rec_fname != rec_job_id:
                lines.append(f"- {rec_fname} ({rec_job_id}){ws_tag}")
            else:
                lines.append(f"- {rec_fname or rec_job_id or '-'}{ws_tag}")
        overflow = len(target_records) - cls._MAX_PREVIEW_ITEMS
        if overflow > 0:
            lines.append(f"(+{overflow} more)")
        return "\n".join(lines)

    @staticmethod
    def _record_has_nested_subpath(rec: dict[str, Any]) -> bool:
        """Return True if the record's original path contains a nested relative subdirectory."""
        orig = str(rec.get("original_filepath") or "").strip()
        if not orig:
            return False
        base_dir = str(rec.get("base_dir") or "").strip()
        effective_base = os.path.abspath(base_dir) if base_dir else ""
        if os.path.isabs(orig):
            if effective_base and is_subpath_or_equal(orig, effective_base):
                rel_candidate = safe_relpath(orig, effective_base)
            else:
                return False
        else:
            rel_candidate = orig
        norm_rel = rel_candidate.replace("\\", "/").lstrip("/")
        return "/" in norm_rel

    def _analyze_custom_target(self, target_dir: str) -> tuple[int, int]:
        """Return (cross_workspace_count, flattened_subpath_count) for a chosen custom folder."""
        norm_target = os.path.normcase(os.path.abspath(target_dir))
        cross_workspace = 0
        flattened = 0
        for rec in self.target_records:
            base_dir = str(rec.get("base_dir") or "").strip()
            effective_base = os.path.abspath(base_dir) if base_dir else ""
            differs_from_base = (
                bool(effective_base) and os.path.normcase(effective_base) != norm_target
            )
            if differs_from_base:
                cross_workspace += 1
                if self._record_has_nested_subpath(rec):
                    flattened += 1
        return cross_workspace, flattened

    def compose(self) -> ComposeResult:
        """Compose release confirmation dialog widgets."""
        count = max(len(self.target_records), 1)
        noun = "item" if count == 1 else "items"

        with ModalBox(classes="release-confirm-box modal-box"):
            yield Heading(
                f"Confirm Quarantine Release ({count} {noun})",
                level=1,
                classes="release-confirm-title",
                id="release-modal-title",
            )
            with Vertical(classes="modal-body"):
                target_text = self._format_target_preview(self.target_records)
                yield Label(
                    literal_content(target_text),
                    classes="release-target-info",
                    id="release-target-info",
                )
                yield Label(
                    "Select release destination:",
                    classes="release-mode-label",
                )
                with RadioSet(id="release-mode-radioset") as rset:
                    rset.tooltip = "Choose whether to release each file to its original workspace or a custom folder"
                    yield RadioButton(
                        "Release to each item's original workspace (preserves subpaths)",
                        value=True,
                        id="radio-release-original",
                    )
                    yield RadioButton(
                        "Release to a custom folder...",
                        id="radio-release-custom",
                    )

                with Vertical(id="release-custom-controls"):
                    with Horizontal(classes="release-custom-dir-row"):
                        yield Label(
                            literal_content("Custom folder: (not selected)"),
                            id="release-custom-dir-label",
                        )
                        btn_choose = Button(
                            "Choose Folder...",
                            id="btn-release-choose-dir",
                            variant="primary",
                        )
                        btn_choose.tooltip = "Browse for a custom destination directory"
                        yield btn_choose
                    yield Static(
                        "",
                        id="release-warning-banner",
                        classes="release-warning-banner",
                    )

            btn_cancel = Button("Cancel (Esc)", id="btn-release-cancel")
            btn_cancel.tooltip = "Abort release and return to quarantine vault"

            btn_confirm = Button(
                "Confirm Release",
                id="btn-release-confirm",
                variant="success",
            )
            btn_confirm.tooltip = (
                "Release selected quarantine item(s) using the chosen destination mode"
            )

            yield ModalActionBar(
                left=[btn_cancel],
                right=[btn_confirm],
                classes="release-button-row",
            )

    def on_mount(self) -> None:
        """Focus the release mode radio set and announce the confirmation dialog."""
        super().on_mount()
        self.query_one("#release-mode-radioset", RadioSet).focus()
        self._sync_custom_mode_ui()
        count = max(len(self.target_records), 1)
        self.announce(
            f"Confirm release of {count} quarantine item(s). Choose original workspace or a custom folder."
        )

    def _selected_mode(self) -> str:
        rset = self.query_one("#release-mode-radioset", RadioSet)
        if rset.pressed_index == 1:
            return "custom"
        return "original"

    def _sync_custom_mode_ui(self) -> None:
        """Show or hide custom folder controls and update cross-workspace/flattening warnings."""
        is_custom = self._selected_mode() == "custom"
        controls = self.query_one("#release-custom-controls", Vertical)
        controls.set_class(is_custom, "visible")
        warning = self.query_one("#release-warning-banner", Static)
        dir_label = self.query_one("#release-custom-dir-label", Label)

        if not is_custom:
            warning.set_class(False, "visible")
            warning.set_class(False, "info")
            return

        if not self.custom_dir:
            dir_label.update(literal_content("Custom folder: (not selected)"))
            warning.update(
                literal_content(
                    "Choose a custom destination folder. Releasing to a folder other than an item's "
                    "original workspace will move files across workspaces and flatten relative subpaths."
                )
            )
            warning.set_class(True, "visible")
            warning.set_class(False, "info")
            return

        dir_label.update(literal_content(f"Custom folder: {self.custom_dir}"))
        cross_ws, flattened = self._analyze_custom_target(self.custom_dir)
        if cross_ws > 0 or flattened > 0:
            parts: list[str] = []
            if cross_ws > 0:
                parts.append(f"moves {cross_ws} item(s) across workspace boundaries")
            if flattened > 0:
                parts.append(f"flattens relative subpaths for {flattened} item(s)")
            else:
                parts.append("flattens relative subpaths into a single folder")
            warning_msg = (
                f"Warning: Releasing to '{self.custom_dir}' "
                + " and ".join(parts)
                + ". Confirm to proceed."
            )
            warning.update(literal_content(warning_msg))
            warning.set_class(True, "visible")
            warning.set_class(False, "info")
        else:
            warning.update(
                literal_content(
                    "Target folder matches the original workspace; relative subpaths will be preserved."
                )
            )
            warning.set_class(True, "visible")
            warning.set_class(True, "info")

    @on(RadioSet.Changed, "#release-mode-radioset")
    def _on_mode_changed(self, _event: RadioSet.Changed) -> None:
        self._sync_custom_mode_ui()
        if self._selected_mode() == "custom":
            self.announce(
                "Custom folder release selected. Choose a destination folder and review any cross-workspace warning before confirming."
            )
        else:
            self.announce(
                "Original workspace release selected. Each item will restore to its own workspace."
            )

    @on(Button.Pressed, "#btn-release-choose-dir")
    def action_choose_custom_dir(self) -> None:
        """Open DirectorySelectModal seeded with the shared workspace or fallback base_dir."""
        seed_dir = self.custom_dir or self._compute_seed_dir()

        def _on_dir_selected(target_dir: str | list[str] | None) -> None:
            if not isinstance(target_dir, str) or not target_dir:
                self.announce("Custom folder selection cancelled.")
                return
            if not os.path.exists(target_dir) or not os.path.isdir(target_dir):
                from app.ui.notifications import notify

                err_msg = f"Target directory does not exist: {target_dir}"
                self.announce(err_msg, priority="assertive")
                notify(err_msg, type="error")
                return
            self.custom_dir = target_dir
            self._sync_custom_mode_ui()
            cross_ws, flattened = self._analyze_custom_target(target_dir)
            if cross_ws > 0 or flattened > 0:
                self.announce(
                    f"Selected custom folder {target_dir}. Warning: files will move across workspaces or flatten relative subpaths. Press Confirm Release to proceed.",
                    priority="assertive",
                )
            else:
                self.announce(
                    f"Selected custom folder {target_dir}. Press Confirm Release to proceed."
                )

        self.app.push_screen(
            DirectorySelectModal(current_dir=seed_dir, multi_select=False),
            _on_dir_selected,
        )

    @on(Button.Pressed, "#btn-release-cancel")
    def action_cancel(self) -> None:
        """Cancel quarantine release."""
        self.dismiss(None)

    @on(Button.Pressed, "#btn-release-confirm")
    def action_confirm(self) -> None:
        """Confirm quarantine release using the selected destination mode."""
        if self._selected_mode() == "original":
            self.dismiss(
                {
                    "mode": "original",
                    "dest_dir": None,
                    "allow_external": False,
                }
            )
            return

        if not self.custom_dir:
            self.action_choose_custom_dir()
            return

        if not os.path.exists(self.custom_dir) or not os.path.isdir(self.custom_dir):
            from app.ui.notifications import notify

            err_msg = f"Target directory does not exist: {self.custom_dir}"
            self.announce(err_msg, priority="assertive")
            notify(err_msg, type="error")
            return

        self.dismiss(
            {
                "mode": "custom",
                "dest_dir": self.custom_dir,
                "allow_external": True,
            }
        )


class QuarantineDismissConfirmModal(ResponsiveModalScreen[str | None]):
    """Confirmation dialog for permanent quarantine dismissal with explicit file disposition."""

    BINDINGS = [
        Binding("escape", "cancel", "Cancel dismissal", show=True),
        Binding("question_mark", "open_help_overlay(True)", "Help", show=False),
        Binding("f1", "open_help_overlay(False)", "Help", show=False),
    ]

    MODAL_CSS = """
    .dismiss-confirm-box {
        border: thick $warning;
        width: 72;
        max-width: 92%;
        height: auto;
        max-height: 90%;
        padding: 1 2;
        layout: vertical;
        overflow-y: auto;
    }
    .dismiss-confirm-title {
        text-style: bold;
        color: $warning;
        margin-bottom: 1;
    }
    .dismiss-warning-banner {
        border: solid $warning;
        padding: 0 1;
        margin-bottom: 1;
        color: $warning;
    }
    .dismiss-target-info {
        margin-bottom: 1;
        color: $text;
    }
    .dismiss-strategy-label {
        text-style: bold;
        color: $text-muted;
        margin-bottom: 0;
    }
    #dismiss-strategy-radioset {
        width: 100%;
        height: auto;
        margin-bottom: 1;
        border: solid $primary;
        padding: 0 1;
    }
    .dismiss-sync-note {
        color: $text-muted;
        margin-bottom: 1;
    }
    .dismiss-button-row {
        width: 100%;
        height: auto;
        align: right middle;
        layout: horizontal;
    }
    .dismiss-button-row Button {
        margin-left: 1;
    }
    QuarantineDismissConfirmModal {
        background: rgba(0, 0, 0, 0.75);
        &.compact .dismiss-confirm-box, &.narrow .dismiss-confirm-box {
            width: 96%;
            max-height: 96%;
            padding: 0 1;
        }
        &.compact .dismiss-confirm-title,
        &.compact .dismiss-warning-banner,
        &.compact .dismiss-target-info,
        &.compact #dismiss-strategy-radioset,
        &.compact .dismiss-sync-note {
            margin-bottom: 0;
        }
        &.compact .dismiss-button-row Button {
            height: 1;
            min-height: 1;
            border: none;
        }
    }
    """

    _MAX_PREVIEW_ITEMS: ClassVar[int] = 5

    def __init__(self, target_records: list[dict[str, Any]] | None = None):
        super().__init__()
        self.target_records: list[dict[str, Any]] = list(target_records or [])

    @classmethod
    def _format_target_preview(cls, target_records: list[dict[str, Any]]) -> str:
        """Format single- or multi-item dismissal target summary with overflow cap."""
        count = max(len(target_records), 1)
        if len(target_records) == 1:
            single = target_records[0]
            orig_path = str(single.get("original_filepath") or "")
            fname = os.path.basename(orig_path) if orig_path else ""
            job_id = str(single.get("job_id") or "")
            return f"Target file: {fname or job_id} ({job_id})"

        if not target_records:
            noun = "item" if count == 1 else "items"
            return f"Target selection: {count} quarantined {noun}"

        lines = [f"Target selection: {count} quarantined items"]
        for rec in target_records[: cls._MAX_PREVIEW_ITEMS]:
            rec_orig = str(rec.get("original_filepath") or "")
            rec_job_id = str(rec.get("job_id") or "")
            rec_fname = os.path.basename(rec_orig) if rec_orig else rec_job_id
            if rec_job_id and rec_fname != rec_job_id:
                lines.append(f"- {rec_fname} ({rec_job_id})")
            else:
                lines.append(f"- {rec_fname or rec_job_id or '-'}")
        overflow = len(target_records) - cls._MAX_PREVIEW_ITEMS
        if overflow > 0:
            lines.append(f"(+{overflow} more)")
        return "\n".join(lines)

    def compose(self) -> ComposeResult:
        """Compose dismissal confirmation dialog widgets."""
        count = max(len(self.target_records), 1)
        noun = "item" if count == 1 else "items"
        single = self.target_records[0] if len(self.target_records) == 1 else None
        orig_path = str(single.get("original_filepath") or "") if single else ""

        with ModalBox(classes="dismiss-confirm-box modal-box"):
            yield Heading(
                f"Confirm Quarantine Dismissal ({count} {noun})",
                level=1,
                classes="dismiss-confirm-title",
                id="dismiss-modal-title",
            )
            yield Static(
                "Warning: DISMISSED is permanent. The staged file will be unlinked from the quarantine index and cannot be auto-recovered.",
                classes="dismiss-warning-banner",
                id="dismiss-warning-banner",
            )
            target_text = self._format_target_preview(self.target_records)
            yield Label(
                literal_content(target_text),
                classes="dismiss-target-info",
                id="dismiss-target-info",
            )
            yield Label(
                "Select file disposition:",
                classes="dismiss-strategy-label",
            )
            restore_label = (
                f"Restore file to original path ({orig_path})"
                if orig_path
                else "Restore file(s) to original path"
            )
            with RadioSet(id="dismiss-strategy-radioset") as rset:
                rset.tooltip = "Choose whether to restore staged files to their original path or move them to OS Trash"
                yield RadioButton(
                    literal_content(restore_label),
                    value=True,
                    id="radio-dismiss-restore",
                )
                yield RadioButton(
                    "Move staged copy to OS Trash (destructive)",
                    id="radio-dismiss-trash",
                )
            yield Static(
                "Updates linked sort session undo record so rollback stays clean.",
                classes="dismiss-sync-note",
                id="dismiss-sync-note",
            )
            with Horizontal(classes="dismiss-button-row"):
                btn_cancel = Button("Cancel (Esc)", id="btn-dismiss-cancel")
                btn_cancel.tooltip = "Abort dismissal and return to quarantine vault"
                yield btn_cancel

                btn_confirm = Button(
                    "Confirm Dismiss",
                    id="btn-dismiss-confirm",
                    variant="warning",
                )
                btn_confirm.tooltip = "Permanently dismiss selected quarantine item(s) with the chosen disposition"
                yield btn_confirm

    def on_mount(self) -> None:
        """Focus the disposition radio set and announce the confirmation dialog."""
        super().on_mount()
        self.query_one("#dismiss-strategy-radioset", RadioSet).focus()
        count = max(len(self.target_records), 1)
        self.announce(
            f"Confirm permanent dismissal of {count} quarantine item(s). Choose restore or OS Trash."
        )

    def _selected_disposition(self) -> str:
        rset = self.query_one("#dismiss-strategy-radioset", RadioSet)
        if rset.pressed_index == 1:
            return "trash"
        return "restore"

    @on(Button.Pressed, "#btn-dismiss-cancel")
    def action_cancel(self) -> None:
        """Cancel quarantine dismissal."""
        self.dismiss(None)

    @on(Button.Pressed, "#btn-dismiss-confirm")
    def action_confirm(self) -> None:
        """Confirm quarantine dismissal with the selected disposition."""
        self.dismiss(self._selected_disposition())


class QuarantineVaultModal(ResponsiveModalScreen[bool | None]):
    """Interactive Modal Screen for Compliance Quarantine Vault & Audit Log Review."""

    AUTO_FOCUS = "#quarantine-table"

    CHARACTER_ONLY_ACTIONS: ClassVar[frozenset[str]] = frozenset(
        {
            "focus_search",
            "release_selected",
            "dismiss_selected",
            "reinspect_selected",
        }
    )

    BINDINGS = [
        Binding("escape", "cancel", "Close quarantine vault", show=True),
        Binding("slash", "focus_search", "Search vault", show=False),
        Binding("r", "release_selected", "Release file", show=True),
        Binding("d", "dismiss_selected", "Dismiss item", show=True),
        Binding("i", "reinspect_selected", "Re-inspect item", show=True),
        Binding("ctrl+r", "refresh_records", "Refresh vault", show=True),
        Binding("question_mark", "open_help_overlay(True)", "Help", show=False),
        Binding("f1", "open_help_overlay(False)", "Help", show=False),
    ]

    MODAL_CSS = """
    .quarantine-modal-box {
        border: thick $warning;
        width: 95%;
        max-width: 110;
        min-width: 40;
        height: 92%;
        max-height: 92%;
        min-height: 20;
        layout: vertical;
    }
    .modal-body {
        height: 1fr;
    }
    .quarantine-title {
        text-style: bold;
        color: $warning;
        margin-bottom: 0;
    }
    .quarantine-subtitle {
        color: $text-muted;
        margin-bottom: 1;
    }
    .quarantine-filter-row {
        width: 100%;
        height: auto;
        margin-bottom: 1;
        layout: horizontal;
    }
    #quarantine-search-input {
        width: 1fr;
        min-width: 14;
        margin-right: 1;
    }
    #quarantine-scope-filter {
        width: 26;
        min-width: 16;
        margin-right: 1;
    }
    #quarantine-status-filter {
        width: 20;
        min-width: 14;
        margin-right: 1;
    }
    #chk-select-all {
        width: auto;
        min-width: 16;
        height: 3;
    }
    #lbl-selection-count {
        width: 100%;
        text-style: bold;
        color: $accent;
    }
    .quarantine-content-split {
        height: 1fr;
        min-height: 8;
        layout: horizontal;
    }
    #quarantine-table-pane {
        width: 55%;
        height: 100%;
        min-height: 6;
        border: solid $primary;
        margin-right: 1;
    }
    #quarantine-table {
        width: 100%;
        height: 1fr;
        min-height: 5;
    }
    #quarantine-detail-pane {
        width: 45%;
        height: 100%;
        min-height: 6;
        border: solid $secondary;
        padding: 0 1;
        overflow-y: auto;
    }
    .quarantine-detail-header {
        text-style: bold;
        color: $accent;
        margin-bottom: 1;
    }
    .quarantine-detail-line {
        margin-bottom: 1;
    }
    .quarantine-audit-header {
        text-style: bold;
        color: $primary;
        margin-top: 1;
        margin-bottom: 1;
    }
    .quarantine-batch-summary {
        display: none;
        width: 100%;
        height: auto;
        margin-top: 1;
        padding: 0 1;
        border: solid $success;
        color: $text;
    }
    .quarantine-batch-summary.has-errors {
        border: solid $error;
    }
    .quarantine-button-row {
        dock: bottom;
        width: 100%;
        margin-top: 1;
        layout: grid;
        grid-size: 3;
        grid-columns: 1fr 1fr 1fr;
        grid-gutter: 0 1;
        height: auto;
    }
    .quarantine-button-row Button {
        width: 100%;
        min-width: 0;
        margin: 0;
    }
    Button:focus, Input:focus, Select:focus, DataTable:focus, Checkbox:focus {
        border: heavy $accent;
        text-style: bold;
    }
    #quarantine-table-pane:focus-within {
        border: heavy $accent;
    }
    #quarantine-table:focus {
        border: none;
    }
    QuarantineVaultModal {
        background: rgba(0, 0, 0, 0.7);
        &.compact .quarantine-modal-box, &.narrow .quarantine-modal-box {
            padding: 0 1;
            width: 98%;
            height: 96%;
            max-height: 96%;
        }
        &.compact .quarantine-subtitle {
            margin-bottom: 0;
        }
        &.compact .quarantine-filter-row {
            margin-bottom: 0;
        }
        &.compact #quarantine-search-input {
            width: 1fr;
            min-width: 11;
        }
        &.compact #quarantine-scope-filter {
            width: 23;
            min-width: 16;
        }
        &.compact #quarantine-status-filter {
            width: 18;
            min-width: 14;
        }
        &.compact #chk-select-all {
            min-width: 14;
        }
        &.narrow .quarantine-filter-row {
            layout: grid;
            grid-size: 2;
            grid-columns: 1fr 1fr;
            grid-gutter: 0 1;
            margin-bottom: 0;
        }
        &.narrow #quarantine-search-input,
        &.narrow #quarantine-scope-filter,
        &.narrow #quarantine-status-filter,
        &.narrow #chk-select-all {
            width: 100%;
            min-width: 0;
            margin-right: 0;
        }
        &.narrow .quarantine-content-split {
            layout: vertical;
            min-height: 0;
        }
        &.narrow #quarantine-table-pane {
            width: 100%;
            height: 60%;
            min-height: 6;
            margin-right: 0;
            margin-bottom: 0;
        }
        &.narrow #quarantine-detail-pane {
            width: 100%;
            height: 40%;
            min-height: 4;
        }
        &.compact .quarantine-button-row {
            margin-top: 0;
        }
        &.narrow .quarantine-button-row {
            grid-size: 2;
            grid-columns: 1fr 1fr;
        }
        &.compact .quarantine-button-row Button {
            height: 1;
            min-height: 1;
            border: none;
        }
    }
    """

    _LOADING_TARGET_SELECTORS: tuple[str, ...] = (
        "#quarantine-table",
        "#quarantine-detail-content",
    )
    _BATCH_DISABLE_SELECTORS: tuple[str, ...] = (
        "#btn-quarantine-release",
        "#btn-quarantine-dismiss",
        "#btn-quarantine-reinspect",
        "#btn-quarantine-refresh",
        "#quarantine-scope-filter",
    )

    def __init__(
        self,
        db: Any | None = None,
        base_dir: str = "",
        policies: list[dict[str, Any]] | None = None,
        runtime_settings: Any | None = None,
    ):
        super().__init__()
        self.db = db
        self.base_dir = base_dir
        self.policies: list[dict[str, Any]] | None = (
            list(policies) if policies is not None else None
        )
        self.runtime_settings = runtime_settings
        self.records: list[dict[str, Any]] = []
        self.filtered_records: list[dict[str, Any]] = []
        self.selected_job_ids: set[str] = set()
        self.selected_job_id: str | None = None
        self._updating_select_all: bool = False
        self.has_mutations: bool = False
        self._scope_mode: str = "CURRENT" if self.base_dir else "ALL"
        self._refresh_busy_token: dict[str, Any] | None = None
        self._batch_busy_token: dict[str, Any] | None = None
        self._load_error: str | None = None

    def _is_scoped_to_current_workspace(self) -> bool:
        """Return True when the modal is scoped to a non-empty current workspace."""
        return self._scope_mode == "CURRENT" and bool(self.base_dir)

    def _format_scope_badge_text(self) -> str:
        """Return the plain-text label describing the active workspace scope."""
        if self._is_scoped_to_current_workspace():
            return f"Active Scope: Current Workspace ({self.base_dir})"
        return "Active Scope: All Workspaces"

    def _update_scope_badge(self) -> None:
        """Update the active workspace scope badge label."""
        matches = self.query("#quarantine-scope-badge")
        if matches:
            matches.first(Label).update(
                literal_content(self._format_scope_badge_text())
            )

    def compose(self) -> ComposeResult:
        """Compose quarantine vault modal widgets."""
        with ModalBox(classes="quarantine-modal-box modal-box"):
            yield Heading(
                "Quarantine Vault & Compliance Audit Review [Ctrl+U]",
                level=1,
                classes="quarantine-title",
                id="modal-title",
            )
            yield Label(
                literal_content(self._format_scope_badge_text()),
                classes="quarantine-subtitle",
                id="quarantine-scope-badge",
            )

            with Vertical(classes="modal-body"):
                with Horizontal(classes="quarantine-filter-row"):
                    inp = Input(
                        placeholder="Search job ID, filename, workspace, policy... (/)",
                        id="quarantine-search-input",
                    )
                    inp.tooltip = "Filter quarantine records by job ID, filename, workspace, or policy reason (press / to focus)"
                    yield inp

                    scope_sel = Select(
                        [
                            ("Current Workspace", "CURRENT"),
                            ("All Workspaces", "ALL"),
                        ],
                        value=self._scope_mode,
                        id="quarantine-scope-filter",
                        allow_blank=False,
                    )
                    scope_sel.tooltip = (
                        "Switch between Current Workspace and All Workspaces"
                    )
                    yield scope_sel

                    sel = Select(
                        [
                            ("Active Holds", "ACTIVE"),
                            ("All Statuses", "ALL"),
                            *(
                                (format_quarantine_status_label(st), st)
                                for st in UI_VISIBLE_QUARANTINE_STATES
                            ),
                        ],
                        value="ACTIVE",
                        id="quarantine-status-filter",
                        allow_blank=False,
                    )
                    sel.tooltip = "Filter quarantine records by status"
                    yield sel

                    chk_all = Checkbox("Select All", id="chk-select-all", value=False)
                    chk_all.tooltip = (
                        "Select or deselect all visible quarantine records"
                    )
                    yield chk_all

                with Horizontal(classes="quarantine-content-split"):
                    dt = DataTable(id="quarantine-table")
                    dt.tooltip = "Table of staged quarantine compliance records"
                    dt.cursor_type = "row"
                    with Vertical(id="quarantine-table-pane"):
                        yield dt

                    with Vertical(id="quarantine-detail-pane"):
                        lbl = Heading(
                            "Select an item to view audit log & details",
                            level=2,
                            classes="quarantine-detail-header",
                            id="quarantine-detail-title",
                        )
                        lbl.tooltip = "Audit log and metadata details panel"
                        yield lbl
                        st = Static(
                            "Loading quarantine records...",
                            id="quarantine-detail-content",
                        )
                        st.tooltip = "Structured audit log timeline view"
                        yield st

                summary_banner = Static(
                    "",
                    id="quarantine-batch-summary",
                    classes="quarantine-batch-summary",
                )
                summary_banner.tooltip = "Summary of the most recent quarantine batch action, including destinations and errors"
                yield summary_banner

            btn_close = Button("Close (Esc)", id="btn-quarantine-close")
            btn_close.tooltip = "Close quarantine vault dialog"

            lbl_cnt = Label("Selected: 0/0", id="lbl-selection-count")
            lbl_cnt.tooltip = "Count of currently selected quarantine records"

            btn_ref = Button("Refresh", id="btn-quarantine-refresh")
            btn_ref.tooltip = "Refresh quarantine vault records from database"

            btn_dis = Button(
                "Dismiss (d)", id="btn-quarantine-dismiss", variant="warning"
            )
            btn_dis.tooltip = (
                "Confirm dismissal and restore or trash staged quarantine item(s)"
            )

            btn_insp = Button(
                "Re-inspect (i)", id="btn-quarantine-reinspect", variant="primary"
            )
            btn_insp.tooltip = "Trigger background forensic scan and policy evaluation for selected item(s)"

            btn_rel = Button(
                "Release (r)", id="btn-quarantine-release", variant="success"
            )
            btn_rel.tooltip = (
                "Release selected quarantined item(s) to destination directory"
            )

            yield ModalActionBar(
                left=[btn_close],
                center=[lbl_cnt, btn_ref],
                right=[btn_dis, btn_insp, btn_rel],
                grid=True,
                classes="quarantine-button-row",
            )

    def on_mount(self) -> None:
        """Initialize data table columns and trigger initial record fetch on mount."""
        super().on_mount()
        dt = self.query_one("#quarantine-table", DataTable)
        dt.add_columns(
            ("Sel", "Sel"),
            "Job ID",
            "Filename",
            "Status",
            "Policy Action",
            "Workspace",
            "Created",
        )
        dt.focus()
        self.announce("Opened Quarantine Vault modal.")
        self.action_refresh_records()

    def action_focus_search(self) -> None:
        """Focus the quarantine search input when '/' is pressed."""
        self.query_one("#quarantine-search-input", Input).focus()

    @on(Button.Pressed, "#btn-quarantine-close")
    def action_cancel(self) -> None:
        """Close quarantine vault modal on Escape key or Close button press."""
        self.dismiss(True if self.has_mutations else None)

    action_close_button = action_cancel

    @contextmanager
    def _open_db(self):
        if self.db is not None:
            yield self.db
        else:
            from app.core.services import acquire_services

            with acquire_services() as services:
                yield services.db

    @on(Button.Pressed, "#btn-quarantine-refresh")
    def action_refresh_records(self) -> None:
        """Refresh quarantine records from database."""
        if self.is_busy:
            return
        self._refresh_busy_token = self.set_busy(
            True,
            disable_selectors=self._BATCH_DISABLE_SELECTORS,
            loading_selectors=self._LOADING_TARGET_SELECTORS,
            announce_message="",
        )
        self.fetch_records_async()

    @work(thread=True)
    def fetch_records_async(self) -> None:
        """Fetch quarantine records asynchronously on background worker thread."""
        try:
            scoped = self._is_scoped_to_current_workspace()
            with self._open_db() as db_inst:
                if scoped:
                    recs = db_inst.get_quarantine_records_by_base_dir(self.base_dir)
                else:
                    recs = db_inst.get_all_quarantine_records()
                self.dispatch_to_ui(self._on_records_loaded, recs)
        except Exception as e:
            logger.exception(f"Failed to fetch quarantine records: {e}")
            self.dispatch_to_ui(self._on_records_loaded, [], str(e))

    def _on_records_loaded(
        self,
        records: list[dict[str, Any]],
        error_message: str | None = None,
    ) -> None:
        token = self._refresh_busy_token
        self._refresh_busy_token = None
        if token is not None:
            self.set_busy(
                False,
                disable_selectors=self._BATCH_DISABLE_SELECTORS,
                loading_selectors=self._LOADING_TARGET_SELECTORS,
                token=token,
            )
        self._load_error = error_message
        self.records = records
        self._apply_filters()
        if error_message is not None:
            self.announce(f"Error loading quarantine records: {error_message}")
        else:
            self.announce(f"Loaded {len(records)} quarantine record(s).")

    @on(Select.Changed, "#quarantine-scope-filter")
    def _on_scope_changed(self, event: Select.Changed) -> None:
        new_scope = str(event.value or "ALL")
        if new_scope == self._scope_mode:
            return
        if self.is_busy:
            return
        self._scope_mode = new_scope
        self._update_scope_badge()
        self.action_refresh_records()

    @on(Input.Changed, "#quarantine-search-input")
    @on(Select.Changed, "#quarantine-status-filter")
    def _on_filter_changed(self) -> None:
        self._apply_filters()

    @on(Checkbox.Changed, "#chk-select-all")
    def _on_select_all_changed(self, event: Checkbox.Changed) -> None:
        if self._updating_select_all:
            return
        if event.value:
            for r in self.filtered_records:
                if r.get("job_id"):
                    self.selected_job_ids.add(r["job_id"])
        else:
            self.selected_job_ids.clear()
        self._update_table_selections()
        self._update_selection_count_label()

    def _update_selection_count_label(self) -> None:
        try:
            lbl = self.query_one("#lbl-selection-count", Label)
            visible_ids = {
                jid for r in self.filtered_records if (jid := r.get("job_id"))
            }
            count = sum(1 for jid in self.selected_job_ids if jid in visible_ids)
            total = len(self.filtered_records)
            lbl.update(f"Selected: {count}/{total}")
        except Exception:
            pass

    def _sync_select_all_checkbox(self) -> None:
        try:
            chk = self.query_one("#chk-select-all", Checkbox)
            all_selected = len(self.filtered_records) > 0 and all(
                r.get("job_id") in self.selected_job_ids for r in self.filtered_records
            )
            if chk.value != all_selected:
                self._updating_select_all = True
                try:
                    with chk.prevent(Checkbox.Changed):
                        chk.value = all_selected
                finally:
                    self._updating_select_all = False
        except Exception:
            pass

    def _update_table_selections(self) -> None:
        try:
            dt = self.query_one("#quarantine-table", DataTable)
            for r in self.filtered_records:
                job_id = r.get("job_id")
                if job_id and RowKey(job_id) in dt.rows and dt.ordered_columns:
                    sel_str = "[x]" if job_id in self.selected_job_ids else "[ ]"
                    col_key = (
                        "Sel"
                        if ColumnKey("Sel") in dt.columns
                        else dt.ordered_columns[0].key
                    )
                    dt.update_cell(job_id, col_key, sel_str)
        except Exception:
            pass

        self._sync_select_all_checkbox()

    def _apply_filters(self) -> None:
        search_term = ""
        status_term = "ACTIVE"
        try:
            search_term = (
                self.query_one("#quarantine-search-input", Input).value.strip().lower()
            )
            status_term = str(
                self.query_one("#quarantine-status-filter", Select).value or "ACTIVE"
            )
        except Exception:
            pass

        filtered = []
        for r in self.records:
            st = str(r.get("status") or "")
            st_upper = st.upper()
            if status_term == "ACTIVE":
                if st_upper in TERMINAL_QUARANTINE_STATES:
                    continue
            elif status_term != "ALL" and st_upper != status_term:
                continue

            if search_term:
                job_id = (r.get("job_id") or "").lower()
                orig_file = (r.get("original_filepath") or "").lower()
                staged_file = (r.get("staged_filepath") or "").lower()
                base_dir_text = (r.get("base_dir") or "").lower()
                workspace_label = format_quarantine_workspace_label(
                    r.get("base_dir")
                ).lower()
                action = (r.get("policy_action") or "").lower()
                status_label = format_quarantine_status_label(st).lower()
                action_label = format_policy_action_label(action).lower()
                if (
                    search_term not in job_id
                    and search_term not in orig_file
                    and search_term not in staged_file
                    and search_term not in base_dir_text
                    and search_term not in workspace_label
                    and search_term not in action
                    and search_term not in action_label
                    and search_term not in st.lower()
                    and search_term not in status_label
                ):
                    continue
            filtered.append(r)

        self.filtered_records = filtered
        visible_job_ids = {jid for r in filtered if (jid := r.get("job_id"))}
        self.selected_job_ids.intersection_update(visible_job_ids)
        dt = self.query_one("#quarantine-table", DataTable)
        dt.clear()

        for r in filtered:
            job_id = r.get("job_id", "")
            job_display = format_quarantine_job_label(job_id)
            orig_path = r.get("original_filepath", "")
            fname = os.path.basename(orig_path) if orig_path else job_display
            workspace_display = format_quarantine_workspace_label(r.get("base_dir"))
            st = format_quarantine_status_label(r.get("status", ""))
            raw_act = r.get("policy_action") or ""
            act = format_policy_action_label(raw_act) if raw_act else "-"
            created_ts = r.get("created_at", 0)
            created_str = (
                time.strftime("%Y-%m-%d %H:%M", time.localtime(created_ts))
                if created_ts
                else "-"
            )
            sel_str = "[x]" if job_id in self.selected_job_ids else "[ ]"
            dt.add_row(
                sel_str,
                escape_textual_markup(job_display),
                escape_textual_markup(fname),
                st,
                act,
                escape_textual_markup(workspace_display),
                created_str,
                key=job_id,
            )

        self._sync_select_all_checkbox()
        self._update_selection_count_label()

        if filtered:
            target_idx = (
                next(
                    (
                        idx
                        for idx, record in enumerate(filtered)
                        if record.get("job_id") == self.selected_job_id
                    ),
                    None,
                )
                if self.selected_job_id
                else None
            )
            if target_idx is None:
                target_idx = 0
                self.selected_job_id = filtered[0].get("job_id")
            with suppress(IndexError, ValueError, AttributeError):
                dt.move_cursor(row=target_idx)
            self._render_detail_pane(self.selected_job_id)
        else:
            self.selected_job_id = None
            self._render_detail_pane(None)

    @on(DataTable.RowSelected)
    def _on_row_selected(self, event: DataTable.RowSelected) -> None:
        if event.row_key and event.row_key.value:
            job_id = event.row_key.value
            self.selected_job_id = job_id
            if job_id in self.selected_job_ids:
                self.selected_job_ids.remove(job_id)
            else:
                self.selected_job_ids.add(job_id)
            self._update_table_selections()
            self._update_selection_count_label()
            self._render_detail_pane(job_id)

    @on(DataTable.RowHighlighted, "#quarantine-table")
    def _on_row_highlighted(self, event: DataTable.RowHighlighted) -> None:
        if event.row_key and event.row_key.value:
            self.selected_job_id = event.row_key.value
            self._render_detail_pane(self.selected_job_id)

    def _get_selected_record(self, job_id: str | None) -> dict[str, Any] | None:
        if not job_id:
            return None
        for r in self.records:
            if r.get("job_id") == job_id:
                return r
        return None

    def _get_target_job_ids(self) -> list[str]:
        visible_ids = [jid for r in self.filtered_records if (jid := r.get("job_id"))]
        visible_id_set = set(visible_ids)
        if self.selected_job_ids:
            return [jid for jid in visible_ids if jid in self.selected_job_ids]
        if self.selected_job_id and self.selected_job_id in visible_id_set:
            return [self.selected_job_id]
        return []

    def _render_detail_pane(self, job_id: str | None) -> None:
        try:
            title_lbl = self.query_one("#quarantine-detail-title", Label)
            content_st = self.query_one("#quarantine-detail-content", Static)
        except Exception:
            return

        record = self._get_selected_record(job_id)
        if not record:
            if self._load_error is not None:
                title_lbl.update(literal_content("Failed to load quarantine records"))
                error_lines = [
                    format_labeled_markup_line(
                        "Error",
                        self._load_error or "Unknown error",
                        label_style="bold red",
                    ),
                    "",
                    "Press Refresh (Ctrl+R) to retry loading quarantine records.",
                ]
                content_st.update("\n".join(error_lines))
                return
            if not self.filtered_records and self._is_scoped_to_current_workspace():
                title_lbl.update(
                    literal_content("No quarantine records in current workspace")
                )
                empty_lines = [
                    format_labeled_markup_line(
                        "Active Workspace Filter", self.base_dir
                    ),
                    "",
                    "No matching quarantine records were found for this workspace directory.",
                    "Switch the workspace scope selector to All Workspaces to inspect holds in other directories.",
                ]
                content_st.update("\n".join(empty_lines))
                return
            title_lbl.update("No item selected")
            content_st.update(
                "Select a row in the quarantine table to view its detailed structured audit log."
            )
            return

        title_lbl.update(literal_content(f"Job Details: {record.get('job_id')}"))

        raw_status = record.get("status", "")
        status_display = format_quarantine_status_label(raw_status)
        raw_action = record.get("policy_action") or ""
        action_display = format_policy_action_label(raw_action) if raw_action else "-"
        lines = [
            format_labeled_markup_line("Job ID", record.get("job_id", "-")),
            format_labeled_markup_line(
                "Original Path", record.get("original_filepath", "-")
            ),
            format_labeled_markup_line(
                "Staged Path", record.get("staged_filepath", "-")
            ),
            format_labeled_markup_line("Status", status_display),
            format_labeled_markup_line("Policy Action", action_display),
            format_labeled_markup_line("File Hash", record.get("file_hash") or "-"),
            format_labeled_markup_line("Base Directory", record.get("base_dir", "-")),
        ]
        if err := record.get("error_message"):
            lines.append(
                format_labeled_markup_line("Error", err, label_style="bold red")
            )

        lines.append("")
        lines.append("[bold cyan]Structured Audit Log Timeline:[/bold cyan]")
        audit_log = record.get("audit_log", [])
        if audit_log:
            for entry in audit_log:
                if isinstance(entry, dict):
                    ts = entry.get("timestamp", 0)
                    ts_str = (
                        time.strftime("%H:%M:%S", time.localtime(ts))
                        if ts
                        else "--:--:--"
                    )
                    st = format_quarantine_status_label(entry.get("status", ""))
                    det = entry.get("details", "")
                    lines.append(
                        f"  [dim]{escape_textual_markup(ts_str)}[/dim] "
                        f"[bold]{escape_textual_markup(st)}[/bold]: "
                        f"{escape_textual_markup(det)}"
                    )
                else:
                    lines.append(f"  • {escape_textual_markup(entry)}")
        else:
            lines.append("  (No audit log entries recorded)")

        content_st.update("\n".join(lines))

    def _begin_batch_busy(self) -> bool:
        """Acquire the batch busy lock on the UI thread; return False if already busy."""
        if self.is_busy:
            return False
        self._batch_busy_token = self.set_busy(
            True,
            disable_selectors=self._BATCH_DISABLE_SELECTORS,
            loading_selectors=self._LOADING_TARGET_SELECTORS,
            announce_message="",
        )
        return True

    def _release_batch_busy(self) -> None:
        """Release the active batch busy lock if held."""
        token = self._batch_busy_token
        self._batch_busy_token = None
        if token is not None:
            self.set_busy(
                False,
                disable_selectors=self._BATCH_DISABLE_SELECTORS,
                loading_selectors=self._LOADING_TARGET_SELECTORS,
                token=token,
            )

    @on(Button.Pressed, "#btn-quarantine-release")
    def action_release_selected(self) -> None:
        """Open workspace-aware release confirmation modal and trigger batch release."""
        if self.is_busy:
            return
        job_ids = self._get_target_job_ids()
        if not job_ids:
            self.announce("No quarantine item selected for release.")
            return

        target_records = [
            rec
            for jid in job_ids
            if (rec := self._get_selected_record(jid)) is not None
        ]
        if not target_records:
            target_records = [{"job_id": jid} for jid in job_ids]

        def _release_confirmed_callback(choice: dict[str, Any] | None) -> None:
            if self.is_busy:
                return
            if not isinstance(choice, dict):
                self.announce("Release operation cancelled.")
                return
            mode = choice.get("mode")
            dest_dir = choice.get("dest_dir")
            allow_external = bool(choice.get("allow_external", False))
            if mode == "custom":
                if not isinstance(dest_dir, str) or not dest_dir:
                    self.announce("Release operation cancelled.")
                    return
                if not os.path.exists(dest_dir) or not os.path.isdir(dest_dir):
                    from app.ui.notifications import notify

                    err_msg = f"Target directory does not exist: {dest_dir}"
                    self.announce(err_msg, priority="assertive")
                    notify(err_msg, type="error")
                    return
                self.announce(f"Releasing {len(job_ids)} quarantine item(s)...")
                self.execute_batch_release_async(
                    job_ids, dest_dir, allow_external=allow_external
                )
                return

            self.announce(f"Releasing {len(job_ids)} quarantine item(s)...")
            self.execute_batch_release_async(job_ids, None, allow_external=False)

        self.app.push_screen(
            QuarantineReleaseConfirmModal(
                target_records, fallback_base_dir=self.base_dir
            ),
            _release_confirmed_callback,
        )

    @staticmethod
    def _normalize_batch_job_ids(job_ids: Any) -> list[str]:
        """Normalize single or iterable job identifiers into a clean list of job IDs."""
        raw_list = [job_ids] if isinstance(job_ids, (str, dict)) else list(job_ids)
        return [
            str(j.get("job_id")) if isinstance(j, dict) else str(j)
            for j in raw_list
            if j and (not isinstance(j, dict) or j.get("job_id"))
        ]

    def _on_batch_error(self, error_announce_label: str, error_detail: str) -> None:
        """Surface an uncaught batch worker exception on the UI thread and release busy lock."""
        self._release_batch_busy()
        msg = f"{error_announce_label} failed: {error_detail}"
        summary_matches = self.query("#quarantine-batch-summary")
        if summary_matches:
            summary_widget = summary_matches.first(Static)
            summary_widget.update(literal_content(msg))
            summary_widget.set_class(True, "has-errors")
            summary_widget.styles.display = "block"
        self.announce(msg, priority="assertive")
        from app.ui.notifications import notify

        notify(msg, type="error")

    def _run_batch_operation(
        self,
        job_ids: Any,
        *,
        action_fn: Callable[[Any, list[str]], list[Any]],
        on_complete: Callable[[list[Any]], None],
        error_log_label: str,
        error_announce_label: str,
        include_policies: bool = True,
    ) -> None:
        """Execute a quarantine batch service action and dispatch UI completion."""
        try:
            clean_job_ids = self._normalize_batch_job_ids(job_ids)
            with self._open_db() as db_inst:
                from app.core.quarantine_interceptor import QuarantineInterceptorService

                runtime_settings = self.runtime_settings or getattr(
                    getattr(self, "app", None), "settings", None
                )
                if include_policies:
                    service = QuarantineInterceptorService(
                        db=db_inst,
                        policies=self.policies,
                        runtime_settings=runtime_settings,
                    )
                else:
                    service = QuarantineInterceptorService(
                        db=db_inst,
                        runtime_settings=runtime_settings,
                    )
                results = action_fn(service, clean_job_ids)
                self.dispatch_to_ui(on_complete, results)
        except Exception as e:
            logger.error(f"Failed {error_log_label}: {e}", exc_info=True)
            self.dispatch_to_ui(self._on_batch_error, error_announce_label, str(e))

    @staticmethod
    def _format_batch_item_details(
        results: list[Any],
        is_success: Callable[[dict[str, Any]], bool],
        max_items: int = 3,
    ) -> str:
        """Format concise per-item destination paths and error reasons for batch summaries."""
        parts: list[str] = []
        for raw in results:
            item = raw if isinstance(raw, dict) else {}
            jid = str(item.get("job_id") or "")
            if is_success(item):
                dest = item.get("destination")
                trashed = item.get("trashed_path")
                if dest:
                    parts.append(f"{os.path.basename(str(dest))} -> {dest}")
                elif trashed:
                    parts.append(f"{jid or os.path.basename(str(trashed))} -> OS Trash")
                elif item.get("details"):
                    parts.append(f"{jid}: {item['details']}")
            else:
                reason = (
                    item.get("error")
                    or item.get("details")
                    or item.get("status")
                    or "failed"
                )
                parts.append(f"{jid}: {reason}" if jid else str(reason))
        if not parts:
            return ""
        shown = parts[:max_items]
        extra = len(parts) - len(shown)
        detail_str = "; ".join(shown)
        if extra > 0:
            detail_str = f"{detail_str} (+{extra} more)"
        return detail_str

    def _complete_batch_operation(
        self,
        results: list[Any],
        *,
        title: str,
        is_success: Callable[[dict[str, Any]], bool],
        ok_notify_type: str,
    ) -> None:
        """Announce batch completion summary, notify user, clear selection, and refresh."""
        success_count = sum(1 for r in results if is_success(r))
        fail_count = len(results) - success_count
        if success_count > 0:
            self.has_mutations = True
        details = self._format_batch_item_details(results, is_success)
        msg = f"{title}: {success_count} succeeded, {fail_count} failed."
        if details:
            msg = f"{msg} {details}"
        summary_matches = self.query("#quarantine-batch-summary")
        if summary_matches:
            summary_widget = summary_matches.first(Static)
            summary_widget.update(literal_content(msg))
            summary_widget.set_class(fail_count > 0, "has-errors")
            summary_widget.styles.display = "block"
        self.announce(msg)
        try:
            from app.ui.notifications import notify

            notify(msg, type=ok_notify_type if fail_count == 0 else "warning")
        except Exception:
            pass
        self.selected_job_ids.clear()
        self._release_batch_busy()
        self.action_refresh_records()

    def execute_batch_release_async(
        self,
        job_ids: Any,
        target_dir: str | None = None,
        allow_external: bool = False,
    ) -> Any:
        """Asynchronously release batch of quarantine items on background worker thread."""
        if not self._begin_batch_busy():
            return None
        return self._run_batch_release_worker(
            job_ids, target_dir, allow_external=allow_external
        )

    @work(thread=True)
    def _run_batch_release_worker(
        self,
        job_ids: Any,
        target_dir: str | None = None,
        allow_external: bool = False,
    ) -> None:
        self._run_batch_operation(
            job_ids,
            action_fn=lambda service, ids: service.release_quarantine_batch(
                ids, dest_dir=target_dir, allow_external=allow_external
            ),
            on_complete=self._on_batch_release_complete,
            error_log_label="batch quarantine release",
            error_announce_label="Batch release",
        )

    def execute_release_async(
        self,
        job_id: Any,
        dest_dir: str | None = None,
        allow_external: bool = True,
    ) -> None:
        """Compatibility helper for single item release."""
        self.execute_batch_release_async(
            [job_id], dest_dir, allow_external=allow_external
        )

    def _on_batch_release_complete(self, results: list[dict[str, Any]]) -> None:
        self._complete_batch_operation(
            results,
            title="Batch Release Complete",
            is_success=lambda r: r.get("status") == "RELEASED",
            ok_notify_type="success",
        )

    @on(Button.Pressed, "#btn-quarantine-dismiss")
    def action_dismiss_selected(self) -> None:
        """Prompt user to confirm permanent dismissal and choose file disposition."""
        if self.is_busy:
            return
        job_ids = self._get_target_job_ids()
        if not job_ids:
            self.announce("No quarantine item selected for dismissal.")
            return

        target_records = [
            rec
            for jid in job_ids
            if (rec := self._get_selected_record(jid)) is not None
        ]
        if not target_records:
            target_records = [{"job_id": jid} for jid in job_ids]

        def _dismiss_confirmed_callback(choice: str | None) -> None:
            if self.is_busy:
                return
            if choice not in ("restore", "trash"):
                self.announce("Dismiss operation cancelled.")
                return
            self.announce(f"Dismissing {len(job_ids)} quarantine item(s)...")
            self.execute_batch_dismiss_async(job_ids, disposition=choice)

        self.app.push_screen(
            QuarantineDismissConfirmModal(target_records),
            _dismiss_confirmed_callback,
        )

    def execute_batch_dismiss_async(
        self, job_ids: Any, disposition: str = "restore"
    ) -> Any:
        """Asynchronously dismiss quarantine items with explicit file disposition on background worker thread."""
        if not self._begin_batch_busy():
            return None
        return self._run_batch_dismiss_worker(job_ids, disposition=disposition)

    @work(thread=True)
    def _run_batch_dismiss_worker(
        self, job_ids: Any, disposition: str = "restore"
    ) -> None:
        self._run_batch_operation(
            job_ids,
            action_fn=lambda service, ids: service.dismiss_quarantine_batch(
                ids, disposition=disposition
            ),
            on_complete=self._on_batch_dismiss_complete,
            error_log_label="batch quarantine dismiss",
            error_announce_label="Batch dismiss",
            include_policies=False,
        )

    def execute_dismiss_async(self, job_id: Any, disposition: str = "restore") -> None:
        """Compatibility helper for single item dismissal."""
        self.execute_batch_dismiss_async([job_id], disposition=disposition)

    def _on_batch_dismiss_complete(self, results: list[dict[str, Any]]) -> None:
        self._complete_batch_operation(
            results,
            title="Batch Dismiss Complete",
            is_success=lambda r: r.get("status") == "DISMISSED",
            ok_notify_type="info",
        )

    @on(Button.Pressed, "#btn-quarantine-reinspect")
    def action_reinspect_selected(self) -> None:
        """Trigger background forensic re-inspection scan for selected items."""
        if self.is_busy:
            return
        job_ids = self._get_target_job_ids()
        if not job_ids:
            self.announce("No quarantine item selected for re-inspection.")
            return

        self.announce(
            f"Initiating background forensic re-inspection for {len(job_ids)} item(s)..."
        )
        self.execute_batch_reinspect_async(job_ids)

    def execute_batch_reinspect_async(self, job_ids: Any) -> Any:
        """Asynchronously re-inspect batch of quarantine items on worker thread."""
        if not self._begin_batch_busy():
            return None
        return self._run_batch_reinspect_worker(job_ids)

    @work(thread=True)
    def _run_batch_reinspect_worker(self, job_ids: Any) -> None:
        self._run_batch_operation(
            job_ids,
            action_fn=lambda service, ids: service.process_quarantine_batch(ids),
            on_complete=self._on_batch_reinspect_complete,
            error_log_label="batch re-inspection",
            error_announce_label="Batch re-inspection",
        )

    def execute_reinspect_async(self, job_id: Any) -> None:
        """Compatibility helper for single item re-inspection."""
        self.execute_batch_reinspect_async([job_id])

    def _on_batch_reinspect_complete(self, results: list[Any]) -> None:
        self._complete_batch_operation(
            results,
            title="Batch Re-inspection Complete",
            is_success=lambda r: (
                (r.get("status") or "").upper() not in ("FAILED", "ERROR")
            ),
            ok_notify_type="info",
        )
