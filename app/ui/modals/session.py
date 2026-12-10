"""Session history, rollback confirmation and interrupted-session recovery dialogs."""

import contextlib
import logging
import os
import tempfile
import time
from pathlib import Path
from typing import Any

from textual import on, work
from textual.app import AppError, ComposeResult, ScreenError
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.coordinate import Coordinate
from textual.css.query import QueryError
from textual.widgets import Button, Checkbox, DataTable, Input, Label, Select, Static

from app.config import get_app_dir
from app.core.path_utils import scrub_user_home_paths
from app.core.resilient_file_ops import _set_posix_mode
from app.core.text_utils import sanitize_secret_patterns
from app.log_filter import scrub_diagnostic_text
from app.ui.heading import Heading
from app.ui.layout import ModalActionBar, ModalBox, ResponsiveModalScreen
from app.ui.notifications import TROUBLESHOOTING_URL, notify

logger = logging.getLogger(__name__)

_MAX_RECOVERY_CONFLICT_PATHS = 5
_MAX_MULTI_RECOVERY_CONFLICT_PATHS = 3


def _format_conflict_paths(
    conflict_paths: Any,
    *,
    max_items: int = _MAX_RECOVERY_CONFLICT_PATHS,
    inline: bool = False,
) -> str | None:
    """Format scrubbed conflict paths capped at ``max_items`` with an overflow count."""
    if not isinstance(conflict_paths, (list, tuple, set)):
        return None
    cleaned: list[str] = []
    seen: set[str] = set()
    for raw in conflict_paths:
        text = scrub_user_home_paths(str(raw or "").strip())
        if text and text not in seen:
            seen.add(text)
            cleaned.append(text)
    if not cleaned:
        return None
    shown = cleaned[:max_items]
    overflow = len(cleaned) - len(shown)
    if inline:
        joined = ", ".join(shown)
        if overflow > 0:
            joined = f"{joined} (+{overflow} more)"
        return f"Modified files: {joined}"
    lines = [f"  - {path}" for path in shown]
    if overflow > 0:
        lines.append(f"  (+{overflow} more)")
    return "Modified files left in place:\n" + "\n".join(lines)


class SessionRecoveryModal(ResponsiveModalScreen[str | None]):
    """Modal dialog for recovering interrupted file sorting sessions."""

    HELP_URL = f"{TROUBLESHOOTING_URL}#session-recovery"
    SAFE_INITIAL_FOCUS = "#btn-cancel"

    BINDINGS = [
        Binding("escape", "cancel", "Cancel dialog", show=True),
        Binding("question_mark", "open_help_overlay(True)", "Help", show=False),
        Binding("f1", "open_help_overlay(False)", "Help", show=False),
    ]

    MODAL_CSS = """
    .modal-title {
        color: $error;
    }
    .conflict-reason {
        width: 100%;
        height: auto;
        color: $warning;
        text-style: bold;
        margin-top: 0;
        margin-bottom: 0;
    }
    .conflict-paths {
        width: 100%;
        height: auto;
        color: $text-muted;
        margin-top: 0;
        margin-bottom: 0;
    }
    Button:focus {
        border: heavy $accent;
        text-style: bold;
    }
    """

    def __init__(self, session_info: dict[str, Any]):
        super().__init__()
        self.session_info = session_info

    def _can_resume(self) -> bool:
        """Return True when this session supports resuming forward moves."""
        if self.session_info.get("can_resume") is False:
            return False
        if self.session_info.get("recovery_kind") == "incomplete_undo":
            return False
        return True

    def compose(self) -> ComposeResult:
        """Compose session recovery modal children."""
        can_resume = self._can_resume()
        is_incomplete_undo = (
            self.session_info.get("recovery_kind") == "incomplete_undo"
            or not can_resume
        )
        title_text = (
            "Incomplete Undo Detected"
            if is_incomplete_undo
            else "Interrupted Session Detected"
        )
        raw_conflict_summary = self.session_info.get("conflict_summary")
        conflict_summary = (
            scrub_user_home_paths(str(raw_conflict_summary))
            if raw_conflict_summary
            else None
        )
        conflict_paths_text = _format_conflict_paths(
            self.session_info.get("conflict_paths"),
            max_items=_MAX_RECOVERY_CONFLICT_PATHS,
        )
        btn_row_classes = None if can_resume else "no-resume"

        with ModalBox(classes="modal-box"):
            yield Heading(
                title_text,
                level=1,
                classes="modal-title",
                id="modal-title",
            )
            with Vertical(classes="modal-body"):
                yield Label(
                    f"Session ID: {self.session_info.get('session_id', 'Unknown')}"
                )
                yield Label(
                    f"Target Directory: {self.session_info.get('base_dir', 'Unknown')}"
                )
                yield Label(f"Status: {self.session_info.get('status', 'Unknown')}")
                if conflict_summary:
                    yield Label(
                        f"Conflict Cause: {conflict_summary}",
                        id="lbl-recovery-conflict",
                        classes="conflict-reason",
                    )
                if conflict_paths_text:
                    yield Label(
                        conflict_paths_text,
                        id="lbl-recovery-conflict-paths",
                        classes="conflict-paths",
                    )
                yield Heading("Select session recovery action:", level=2)

            btn_cancel = Button("Cancel", id="btn-cancel", variant="default")
            btn_cancel.tooltip = "Cancel recovery dialog without modifying files"

            btn_help = Button("Help", id="btn-help", variant="default")
            btn_help.tooltip = "Open session recovery troubleshooting guide"

            btn_clean = Button("Clean", id="btn-clean", variant="error")
            btn_clean.tooltip = "Discard session files and clean workspace"

            btn_rollback = Button(
                "Rollback",
                id="btn-rollback",
                variant="primary" if not can_resume else "warning",
            )
            btn_rollback.tooltip = (
                "Retry rolling back remaining unmodified files"
                if not can_resume
                else "Rollback partial file moves from interrupted run"
            )

            btn_resume = Button("Resume", id="btn-resume", variant="primary")
            btn_resume.tooltip = "Resume pending file moves for interrupted run"
            if not can_resume:
                btn_resume.disabled = True
                btn_resume.display = False

            yield ModalActionBar(
                left=[btn_cancel, btn_help],
                right=[btn_clean, btn_rollback, btn_resume],
                classes=btn_row_classes,
            )

    def on_mount(self) -> None:
        """Focus Cancel safely on mount and emit screen reader announcement."""
        super().on_mount()
        can_resume = self._can_resume()
        raw_conflict_summary = self.session_info.get("conflict_summary")
        conflict_summary = (
            scrub_user_home_paths(str(raw_conflict_summary))
            if raw_conflict_summary
            else None
        )
        if can_resume:
            msg = "Opened interrupted session recovery dialog."
            if conflict_summary:
                msg = f"{msg} {conflict_summary}"
            self.announce(msg)
        else:
            cause = (
                conflict_summary
                or "Undo stopped due to file conflicts. Resume is unavailable; choose Rollback or Clean."
            )
            self.announce(f"Opened incomplete undo recovery dialog. {cause}")

    @on(Button.Pressed, "#btn-resume")
    def action_resume(self) -> None:
        """Confirm resume action."""
        if not self._can_resume():
            self.announce(
                "Cannot resume an incomplete undo session. Choose Rollback or Clean."
            )
            return
        self.announce("Confirmed session resume.")
        self.dismiss("resume")

    @on(Button.Pressed, "#btn-rollback")
    def action_rollback(self) -> None:
        """Confirm rollback action."""
        self.announce("Confirmed session rollback.")
        self.dismiss("rollback")

    @on(Button.Pressed, "#btn-clean")
    def action_clean(self) -> None:
        """Confirm clean action."""
        self.announce("Confirmed session clean.")
        self.dismiss("clean")

    @on(Button.Pressed, "#btn-cancel")
    def action_cancel(self) -> None:
        """Cancel recovery dialog."""
        self.announce("Cancelled session recovery dialog.")
        self.dismiss(None)


class RecoveryResult(str):
    """Result returned when session recovery modal dismisses with an action."""

    action: str
    session: dict[str, Any] | None
    sessions: list[dict[str, Any]]

    def __new__(
        cls,
        action: str,
        session: dict[str, Any] | None = None,
        sessions: list[dict[str, Any]] | None = None,
    ):
        """Instantiate recovery result string with action and session context."""
        obj = super().__new__(cls, action)
        obj.action = action
        obj.session = session
        obj.sessions = sessions or []
        return obj


class MultiSessionRecoveryModal(ResponsiveModalScreen[Any | None]):
    """Modal dialog for recovering multiple interrupted file sorting sessions."""

    HELP_URL = f"{TROUBLESHOOTING_URL}#multi-session-recovery"
    SAFE_INITIAL_FOCUS = ("#sessions-table", "#btn-cancel")

    BINDINGS = [
        Binding("escape", "cancel", "Cancel dialog", show=True),
        Binding("question_mark", "open_help_overlay(True)", "Help", show=False),
        Binding("f1", "open_help_overlay(False)", "Help", show=False),
    ]

    MODAL_CSS = """
    .modal-title {
        color: $error;
        margin-bottom: 0;
    }
    .modal-subtitle {
        color: $text-muted;
        margin-bottom: 1;
    }
    #sessions-table {
        height: auto;
        min-height: 6;
        max-height: 10;
        border: solid $primary;
        margin-bottom: 1;
    }
    #lbl-selected-session {
        text-style: bold;
        color: $accent;
        margin-bottom: 0;
    }
    #lbl-selected-conflict-paths {
        width: 100%;
        height: auto;
        color: $warning;
        margin-bottom: 1;
        display: none;
    }
    .actions-heading {
        margin-top: 1;
        margin-bottom: 0;
    }
    .batch-button-row {
        layout: grid;
        grid-size: 2;
        grid-columns: 1fr 1fr;
        grid-gutter: 0 1;
    }
    .item-button-row {
        layout: grid;
        grid-size: 3;
        grid-columns: 1fr 1fr 1fr;
        grid-gutter: 0 1;
    }
    .button-row Button {
        width: 100%;
        min-width: 0;
        margin: 0;
    }
    Button:focus, DataTable:focus {
        border: heavy $accent;
        text-style: bold;
    }
    MultiSessionRecoveryModal {
        &.compact .modal-subtitle {
            margin-bottom: 0;
        }
        &.compact #sessions-table {
            margin-bottom: 0;
        }
        &.compact #lbl-selected-session {
            margin-bottom: 0;
        }
        &.compact .actions-heading {
            margin-top: 0;
        }
        &.compact .button-row {
            margin-top: 0;
        }
        &.compact .button-row Button {
            height: 1;
            min-height: 1;
            border: none;
        }
        &.narrow .item-button-row {
            grid-size: 2;
            grid-columns: 1fr 1fr;
        }
    }
    """

    def __init__(
        self,
        sessions: list[dict[str, Any]] | None = None,
        settings: Any | None = None,
    ):
        super().__init__()
        if sessions is None:
            sessions = []
        elif isinstance(sessions, dict):
            sessions = [sessions]
        self.sessions: list[dict[str, Any]] = list(sessions)
        self.settings = settings
        self.selected_index: int = 0
        self._rollback_in_progress: bool = False

    def compose(self) -> ComposeResult:
        """Compose multi-session recovery modal widgets."""
        with ModalBox(classes="modal-box"):
            yield Heading(
                "Multiple Interrupted Sessions Detected",
                level=1,
                classes="modal-title",
                id="modal-title",
            )
            with Vertical(classes="modal-body"):
                yield Label(
                    "Sortify detected multiple interrupted sessions. Review or perform batch recovery:",
                    classes="modal-subtitle",
                    id="modal-subtitle",
                )

                yield DataTable(id="sessions-table")

                yield Label(
                    "Selected: None",
                    id="lbl-selected-session",
                )
                yield Label(
                    "",
                    id="lbl-selected-conflict-paths",
                    classes="conflict-paths",
                )

            with Vertical(classes="modal-footer"):
                yield Heading("Batch Actions:", level=2, classes="actions-heading")
                with Horizontal(classes="button-row batch-button-row"):
                    btn_rollback_all = Button(
                        "Rollback All", id="btn-rollback-all", variant="warning"
                    )
                    btn_rollback_all.tooltip = (
                        "Rollback uncommitted operations across all abandoned sessions"
                    )
                    yield btn_rollback_all

                    btn_clean_all = Button(
                        "Clean All", id="btn-clean-all", variant="error"
                    )
                    btn_clean_all.tooltip = (
                        "Discard all abandoned sessions and clean records"
                    )
                    yield btn_clean_all

                yield Heading(
                    "Item Actions (Selected Session):",
                    level=2,
                    classes="actions-heading",
                )
                btn_cancel = Button("Cancel", id="btn-cancel", variant="default")
                btn_cancel.tooltip = "Cancel recovery dialog"

                btn_help = Button("Help", id="btn-help", variant="default")
                btn_help.tooltip = "Open session recovery troubleshooting guide"

                btn_clean = Button("Clean", id="btn-clean", variant="error")
                btn_clean.tooltip = "Discard selected session files and clean record"

                btn_rollback = Button("Rollback", id="btn-rollback", variant="warning")
                btn_rollback.tooltip = (
                    "Rollback partial file moves for selected session"
                )

                btn_resume = Button("Resume", id="btn-resume", variant="primary")
                btn_resume.tooltip = "Resume pending file moves for selected session"

                yield ModalActionBar(
                    left=[btn_cancel, btn_help],
                    right=[btn_clean, btn_rollback, btn_resume],
                    grid=True,
                    classes="item-button-row",
                )

    def on_mount(self) -> None:
        """Initialize table columns, populate rows, announce session count, and focus safely."""
        super().on_mount()
        table = self.query_one("#sessions-table", DataTable)
        table.cursor_type = "row"
        table.add_columns("Session ID", "Target Directory", "Step Count", "Status")
        self._refresh_table()
        count = len(self.sessions)
        selected = self.get_selected_session()
        raw_conflict = selected.get("conflict_summary") if selected else None
        conflict_note = (
            f" {scrub_user_home_paths(str(raw_conflict))}" if raw_conflict else ""
        )
        self.announce(
            f"Opened multi-session recovery dialog. Detected {count} abandoned sessions.{conflict_note}"
        )
        self._apply_safe_initial_focus()

    def _refresh_table(self) -> None:
        """Refresh DataTable rows from self.sessions."""
        try:
            table = self.query_one("#sessions-table", DataTable)
        except (QueryError, AppError, ScreenError):
            return
        table.clear()
        for idx, sess in enumerate(self.sessions):
            sid = str(sess.get("session_id", "Unknown"))
            b_dir = scrub_user_home_paths(str(sess.get("base_dir") or "Unknown"))
            steps = str(sess.get("step_count", 0))
            status = str(sess.get("status", "Unknown"))
            if sess.get("recovery_kind") == "incomplete_undo":
                status = f"{status} (incomplete undo)"
            table.add_row(sid, b_dir, steps, status, key=str(idx))
        if self.sessions:
            if self.selected_index >= len(self.sessions):
                self.selected_index = max(0, len(self.sessions) - 1)
            with contextlib.suppress(
                QueryError, AppError, ScreenError, LookupError, ValueError
            ):
                table.move_cursor(row=self.selected_index)
        self._update_selected_session_display()

    def get_selected_session(self) -> dict[str, Any] | None:
        """Return the currently selected session dictionary."""
        if not self.sessions:
            return None
        with contextlib.suppress(QueryError, AppError, ScreenError):
            table = self.query_one("#sessions-table", DataTable)
            row_idx = table.cursor_row
            if row_idx is not None and 0 <= row_idx < len(self.sessions):
                self.selected_index = row_idx
        if 0 <= self.selected_index < len(self.sessions):
            return self.sessions[self.selected_index]
        return self.sessions[0]

    @staticmethod
    def _session_can_resume(sess: dict[str, Any] | None) -> bool:
        if not sess:
            return False
        if sess.get("can_resume") is False:
            return False
        if sess.get("recovery_kind") == "incomplete_undo":
            return False
        return True

    def _update_selected_session_display(self) -> None:
        """Update selected session details label and action button states."""
        try:
            lbl = self.query_one("#lbl-selected-session", Label)
        except (QueryError, AppError, ScreenError):
            return
        sess = self.get_selected_session()
        if not sess:
            lbl.update("Selected: No sessions remaining.")
            with contextlib.suppress(QueryError, AppError, ScreenError):
                conflict_lbl = self.query_one("#lbl-selected-conflict-paths", Label)
                conflict_lbl.update("")
                conflict_lbl.display = False
            return
        sid = sess.get("session_id", "Unknown")
        b_dir = scrub_user_home_paths(str(sess.get("base_dir") or "Unknown"))
        steps = sess.get("step_count", 0)
        status = sess.get("status", "Unknown")
        raw_conflict = sess.get("conflict_summary")
        conflict = scrub_user_home_paths(str(raw_conflict)) if raw_conflict else None
        text = f"Selected: {sid} | Target: {b_dir} | Steps: {steps} | Status: {status}"
        if conflict:
            text = f"{text} | Cause: {conflict}"
        lbl.update(text)

        conflict_paths_text = _format_conflict_paths(
            sess.get("conflict_paths"),
            max_items=_MAX_MULTI_RECOVERY_CONFLICT_PATHS,
            inline=True,
        )
        with contextlib.suppress(QueryError, AppError, ScreenError):
            conflict_lbl = self.query_one("#lbl-selected-conflict-paths", Label)
            if conflict_paths_text:
                conflict_lbl.update(conflict_paths_text)
                conflict_lbl.display = True
            else:
                conflict_lbl.update("")
                conflict_lbl.display = False

        can_resume = self._session_can_resume(sess)
        with contextlib.suppress(QueryError, AppError, ScreenError):
            btn_resume = self.query_one("#btn-resume", Button)
            btn_rollback = self.query_one("#btn-rollback", Button)
            btn_resume.disabled = not can_resume
            btn_resume.display = can_resume
            btn_rollback.variant = "primary" if not can_resume else "warning"

    @on(DataTable.RowHighlighted, "#sessions-table")
    def _on_row_highlighted(self, event: DataTable.RowHighlighted) -> None:
        """Handle row cursor movement in sessions table."""
        if 0 <= event.cursor_row < len(self.sessions):
            self.selected_index = event.cursor_row
            self._update_selected_session_display()
            sess = self.sessions[self.selected_index]
            sid = sess.get("session_id", "Unknown")
            raw_conflict = sess.get("conflict_summary")
            conflict = (
                scrub_user_home_paths(str(raw_conflict)) if raw_conflict else None
            )
            if conflict:
                self.announce(f"Selected session '{sid}'. {conflict}")
            else:
                self.announce(f"Selected session '{sid}'.")

    @on(DataTable.RowSelected, "#sessions-table")
    def _on_row_selected(self, event: DataTable.RowSelected) -> None:
        """Handle row selection in sessions table."""
        if 0 <= event.cursor_row < len(self.sessions):
            self.selected_index = event.cursor_row
            self._update_selected_session_display()

    @on(Button.Pressed, "#btn-clean-all")
    def action_clean_all(self) -> None:
        """Confirm clean all action."""
        self.announce("Confirmed cleanup of all abandoned sessions.")
        self.dismiss(RecoveryResult("clean_all", sessions=list(self.sessions)))

    @on(Button.Pressed, "#btn-rollback-all")
    def action_rollback_all(self) -> None:
        """Confirm rollback all action."""
        self.announce("Confirmed rollback of all abandoned sessions.")
        self.dismiss(RecoveryResult("rollback_all", sessions=list(self.sessions)))

    @on(Button.Pressed, "#btn-resume")
    def action_resume(self) -> None:
        """Confirm resume action for the selected session."""
        selected = self.get_selected_session()
        if not selected:
            return
        if not self._session_can_resume(selected):
            self.announce(
                "Cannot resume an incomplete undo session. Choose Rollback or Clean."
            )
            return
        sid = selected.get("session_id", "Unknown")
        self.announce(f"Confirmed resume for session '{sid}'.")
        self.dismiss(
            RecoveryResult("resume", session=selected, sessions=list(self.sessions))
        )

    @on(Button.Pressed, "#btn-clean")
    def action_clean(self) -> None:
        """Clean currently selected session."""
        selected = self.get_selected_session()
        if not selected:
            return
        sid = selected.get("session_id", "Unknown")
        app_clean = getattr(self.app, "_do_recovery_clean", None)
        if callable(app_clean):
            try:
                app_clean(selected)
            except Exception as e:
                logger.error(f"Error cleaning session {sid}: {e}")
        else:
            from app.core.session_catalog import forget_abandoned_session

            try:
                forget_abandoned_session(selected)
            except Exception as e:
                logger.error(f"Error cleaning session {sid}: {e}")

        self.announce(f"Cleaned session files for '{sid}'.")
        self.sessions = [s for s in self.sessions if s.get("session_id") != sid]
        self._refresh_table()
        if not self.sessions:
            self.dismiss(RecoveryResult("clean", session=selected, sessions=[]))

    def _set_rollback_controls_disabled(self, disabled: bool) -> None:
        """Toggle rollback action buttons while a background rollback worker is running."""
        for btn_id in ("#btn-rollback", "#btn-rollback-all"):
            with contextlib.suppress(QueryError, AppError, ScreenError):
                self.query_one(btn_id, Button).disabled = disabled

    @on(Button.Pressed, "#btn-rollback")
    def action_rollback(self) -> None:
        """Rollback currently selected session."""
        if self._rollback_in_progress:
            return
        selected = self.get_selected_session()
        if not selected:
            return

        from app.core.session_catalog import session_requires_conflict_review

        if session_requires_conflict_review(selected):
            self._open_conflict_rollback_confirm(selected)
            return

        self._rollback_in_progress = True
        self._set_rollback_controls_disabled(True)
        self._run_single_rollback_worker(dict(selected))

    def _open_conflict_rollback_confirm(self, selected: dict[str, Any]) -> None:
        """Route conflicted or incomplete-undo session recovery through RollbackConfirmModal."""
        sid = str(selected.get("session_id") or "Unknown")

        def _on_confirm(result: dict[str, Any] | None) -> None:
            if not result or not result.get("confirmed"):
                return
            allow_missing = bool(
                result.get("allow_missing") or result.get("ignore_missing")
            )
            selected_step_ids = result.get("selected_step_ids")
            app_obj = getattr(self, "app", None)
            run_undo = getattr(app_obj, "run_undo_worker", None)
            if callable(run_undo):
                raw_base = selected.get("base_dir")
                if (
                    app_obj is not None
                    and not getattr(app_obj, "base_dir", None)
                    and isinstance(raw_base, str)
                    and raw_base
                ):
                    app_obj.base_dir = raw_base
                run_undo(
                    str(result.get("session_id") or sid),
                    ignore_missing=allow_missing,
                    allow_missing=allow_missing,
                    selected_step_ids=selected_step_ids,
                )
                self.sessions = [s for s in self.sessions if s.get("session_id") != sid]
                self._refresh_table()
                if not self.sessions:
                    self.dismiss(
                        RecoveryResult("rollback", session=selected, sessions=[])
                    )
            else:
                self._rollback_in_progress = True
                self._set_rollback_controls_disabled(True)
                self._run_single_rollback_worker(
                    dict(selected),
                    allow_missing=allow_missing,
                    selected_step_ids=selected_step_ids,
                )

        self.app.push_screen(
            RollbackConfirmModal(session_info=selected, auto_select_clean_only=True),
            _on_confirm,
        )

    @work(thread=True, exclusive=True, group="multi_recovery_rollback")
    def _run_single_rollback_worker(
        self,
        selected: dict[str, Any],
        *,
        allow_missing: bool = False,
        selected_step_ids: list[Any] | None = None,
    ) -> None:
        """Execute abandoned-session rollback off the UI thread."""
        from app.core.session_catalog import (
            RecoveryRollbackResult,
            roll_back_abandoned_session,
        )

        sid = str(selected.get("session_id") or "Unknown")
        app_obj = getattr(self, "app", None)
        settings = getattr(self, "settings", None) or getattr(app_obj, "settings", None)
        info = {
            **selected,
            "base_dir": selected.get("base_dir") or getattr(app_obj, "base_dir", None),
        }
        if settings is None:
            outcome = RecoveryRollbackResult(
                ok=False,
                session_id=sid,
                error_kind="invalid_session",
                message="Application settings are unavailable for session rollback.",
            )
        else:
            outcome = roll_back_abandoned_session(
                settings,
                info,
                allow_missing=allow_missing,
                selected_step_ids=selected_step_ids,
            )

        call_from_thread = getattr(app_obj, "call_from_thread", None)
        if callable(call_from_thread):
            with contextlib.suppress(AppError, ScreenError, RuntimeError, LookupError):
                call_from_thread(
                    self._on_single_rollback_complete,
                    selected,
                    outcome,
                )

    def _on_single_rollback_complete(
        self,
        selected: dict[str, Any],
        outcome: Any,
    ) -> None:
        """Handle single-session recovery rollback completion on the UI thread."""
        self._rollback_in_progress = False
        self._set_rollback_controls_disabled(False)
        if not self.is_mounted:
            return

        sid = str(selected.get("session_id") or "Unknown")
        succeeded = bool(outcome)
        if not succeeded:
            raw_reason = (
                getattr(outcome, "message", None) or "Rollback did not complete."
            )
            reason = scrub_user_home_paths(str(raw_reason))
            self.announce(
                f"Session recovery failed for '{sid}': {reason} Session files and safety storage preserved."
            )
            return

        action_scan = getattr(self.app, "action_scan_directory", None)
        if callable(action_scan) and getattr(self.app, "base_dir", None):
            with contextlib.suppress(AppError, ScreenError, RuntimeError, OSError):
                action_scan()

        self.announce(f"Rolled back session '{sid}'.")
        self.sessions = [s for s in self.sessions if s.get("session_id") != sid]
        self._refresh_table()
        if not self.sessions:
            self.dismiss(RecoveryResult("rollback", session=selected, sessions=[]))

    @on(Button.Pressed, "#btn-cancel")
    def action_cancel(self) -> None:
        """Cancel recovery dialog."""
        self.announce("Cancelled multi-session recovery dialog.")
        self.dismiss(None)


class RollbackConfirmModal(ResponsiveModalScreen[dict[str, Any] | None]):
    """Consolidated pre-flight review and confirmation dialog before executing session undo."""

    SAFE_INITIAL_FOCUS = "#btn-cancel-rollback"

    BINDINGS = [
        Binding("escape", "cancel", "Cancel rollback dialog", show=True),
        Binding("space", "toggle_current_row", "Toggle selection", show=False),
        Binding("question_mark", "open_help_overlay(True)", "Help", show=False),
        Binding("f1", "open_help_overlay(False)", "Help", show=False),
    ]

    MODAL_CSS = """
    .confirm-box {
        border: thick $warning;
        width: 94%;
        max-width: 108;
        height: 92%;
        max-height: 94%;
    }
    .modal-body {
        height: 1fr;
        overflow-y: auto;
    }
    .modal-title {
        color: $warning;
        margin-bottom: 0;
    }
    .error-banner {
        color: $error;
        background: $boost;
        border: solid $error;
        padding: 0 1;
        margin-top: 0;
        margin-bottom: 0;
        text-style: bold;
        display: none;
    }
    .controls-row {
        width: 100%;
        height: auto;
        margin-top: 0;
        margin-bottom: 1;
        layout: horizontal;
    }
    #rollback-search-input {
        width: 1fr;
        margin-right: 1;
    }
    .bulk-actions-row {
        width: auto;
        height: auto;
        layout: horizontal;
    }
    .bulk-btn {
        min-width: 10;
        margin-right: 1;
    }
    .summary-bar {
        width: 100%;
        height: auto;
        margin-top: 0;
        margin-bottom: 0;
        background: $surface;
        border: solid $accent;
        padding: 0 1;
        layout: grid;
        grid-size: 3;
        grid-columns: 1fr 1fr 1fr;
        grid-gutter: 0 2;
    }
    .summary-stat {
        width: auto;
        text-style: bold;
    }
    #lbl-selection-count {
        color: $accent;
    }
    .summary-stat.clean {
        color: $success;
    }
    .summary-stat.collision {
        color: $error;
    }
    .summary-stat.mismatch {
        color: $error;
    }
    .summary-stat.missing {
        color: $warning;
    }
    #rollback-items-table {
        width: 100%;
        height: 1fr;
        min-height: 6;
        border: solid $primary;
        margin-bottom: 0;
    }
    .warning-box {
        width: 100%;
        margin-top: 0;
        margin-bottom: 0;
        padding: 0 1;
        background: $boost;
        border: dashed $warning;
        color: $text;
        height: auto;
    }
    .warning-box Label {
        width: 100%;
    }
    #chk-ignore-missing {
        margin-top: 0;
        margin-bottom: 0;
    }
    .button-row {
        layout: grid;
        grid-size: 2;
        grid-columns: 1fr 1fr;
        grid-gutter: 0 1;
        margin-top: 0;
    }
    .button-row Button {
        width: 100%;
        min-width: 0;
        margin: 0;
    }
    Button:focus, Input:focus, DataTable:focus, Checkbox:focus {
        border: heavy $accent;
        text-style: bold;
    }
    RollbackConfirmModal {
        background: rgba(0, 0, 0, 0.7);
        &.compact .confirm-box, &.narrow .confirm-box {
            padding: 0 1;
            width: 98%;
            height: 96%;
            max-height: 98%;
        }
        &.compact .controls-row, &.narrow .controls-row {
            layout: vertical;
            margin-top: 0;
            margin-bottom: 0;
        }
        &.compact #rollback-search-input {
            width: 100%;
            margin-right: 0;
            height: 1;
            min-height: 1;
            border: none;
            padding: 0 1;
        }
        &.narrow #rollback-search-input {
            width: 100%;
            margin-right: 0;
        }
        &.compact .bulk-actions-row {
            width: 100%;
            layout: grid;
            grid-size: 4;
            grid-columns: 1fr 1fr 1fr 1fr;
            grid-gutter: 0 1;
        }
        &.narrow .bulk-actions-row {
            width: 100%;
            layout: grid;
            grid-size: 2;
            grid-columns: 1fr 1fr;
            grid-gutter: 0 1;
        }
        &.compact .bulk-btn, &.narrow .bulk-btn {
            width: 100%;
            min-width: 0;
            margin-right: 0;
            height: 1;
            min-height: 1;
            border: none;
        }
        &.compact .summary-bar {
            margin-top: 0;
            margin-bottom: 0;
            border: none;
            padding: 0;
            layout: grid;
            grid-size: 3;
            grid-columns: 1fr 1fr 1fr;
            grid-gutter: 0 1;
        }
        &.narrow .summary-bar {
            margin-top: 0;
            margin-bottom: 0;
            border: none;
            padding: 0;
            layout: grid;
            grid-size: 2;
            grid-columns: 1fr 1fr;
            grid-gutter: 0 1;
        }
        &.compact #rollback-items-table {
            margin-bottom: 0;
            min-height: 5;
        }
        &.compact .warning-box {
            margin-top: 0;
            margin-bottom: 0;
            border: none;
            padding: 0;
        }
        &.compact #chk-ignore-missing {
            height: 1;
            min-height: 1;
            border: none;
            padding: 0;
        }
        &.compact .button-row {
            margin-top: 0;
        }
        &.compact .button-row Button {
            height: 1;
            min-height: 1;
            border: none;
        }
    }
    """

    _STATUS_BADGE_MAP: dict[str, tuple[str, str]] = {
        "HASH_MISMATCH": ("Modified", "bold red"),
        "COLLISION": ("Collision", "bold red"),
        "MISSING_TARGET": ("Missing", "bold yellow"),
        "IDENTICAL_EXISTS": ("Identical", "bold cyan"),
        "CLEAN": ("Ready", "bold green"),
    }

    def __init__(
        self,
        session_info: dict[str, Any],
        *,
        auto_select_clean_only: bool = False,
    ):
        super().__init__()
        self.session_info = session_info
        self.auto_select_clean_only = bool(auto_select_clean_only)
        self.all_items: list[dict[str, Any]] = list(session_info.get("items") or [])
        self.selected_step_ids: set[Any] = set()
        self.filtered_items: list[dict[str, Any]] = []
        self.history_error: str | None = None
        self.preview_data: dict[str, Any] | None = None
        self._step_preview_by_id: dict[str, dict[str, Any]] = {}
        self._preflight_loading: bool = True
        self._preflight_generation: int = 0
        self._search_debounce_timer: Any = None

    def _is_trash_only_session(self) -> bool:
        step_cnt = int(self.session_info.get("step_count") or 0)
        trashed_cnt = int(self.session_info.get("trashed_count") or 0)
        return step_cnt == 0 and trashed_cnt > 0 and not self.all_items

    def compose(self) -> ComposeResult:
        """Compose unified pre-flight undo and recovery review widgets."""
        sid = self.session_info.get("session_id", "unknown")
        b_dir = self.session_info.get("base_dir") or "N/A"
        ts = self.session_info.get("timestamp")
        ts_str = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts)) if ts else "N/A"

        with ModalBox(classes="confirm-box modal-box"):
            yield Heading(
                "Pre-Flight Undo & Recovery Review",
                level=1,
                classes="modal-title",
                id="confirm-title",
            )
            yield Label(
                f"Session ID: {sid} | Base Dir: {b_dir} | Date: {ts_str}",
                id="lbl-confirm-sid",
            )
            yield Static("", id="rollback-error-banner", classes="error-banner")

            with Vertical(classes="modal-body"):
                with Horizontal(classes="controls-row"):
                    inp = Input(
                        placeholder="Filter steps by path or pre-flight status...",
                        id="rollback-search-input",
                    )
                    inp.tooltip = "Filter undo steps by source/target path or status"
                    yield inp
                    with Horizontal(classes="bulk-actions-row"):
                        btn_all = Button(
                            "Select All",
                            id="btn-select-all",
                            classes="bulk-btn",
                            variant="primary",
                        )
                        btn_all.tooltip = "Select all visible undo steps"
                        yield btn_all

                        btn_none = Button(
                            "Deselect All",
                            id="btn-deselect-all",
                            classes="bulk-btn",
                            variant="default",
                        )
                        btn_none.tooltip = "Deselect all visible undo steps"
                        yield btn_none

                        btn_inv = Button(
                            "Invert Selection",
                            id="btn-invert-selection",
                            classes="bulk-btn",
                            variant="default",
                        )
                        btn_inv.tooltip = "Invert selection across visible undo steps"
                        yield btn_inv

                        btn_clean = Button(
                            "Select Clean Only",
                            id="btn-select-clean",
                            classes="bulk-btn",
                            variant="success",
                        )
                        btn_clean.tooltip = "Select only clean unmodified steps (skip hash mismatches and missing targets)"
                        yield btn_clean

                with Horizontal(classes="summary-bar", id="preflight-summary-bar"):
                    yield Label(
                        "Selected for Undo: 0 items",
                        id="lbl-selection-count",
                        classes="summary-stat",
                    )
                    yield Label(
                        "Total: 0",
                        id="lbl-summary-total",
                        classes="summary-stat",
                    )
                    yield Label(
                        "Clean: 0",
                        id="lbl-summary-clean",
                        classes="summary-stat clean",
                    )
                    yield Label(
                        "Hash Mismatches: 0",
                        id="lbl-summary-hash-mismatches",
                        classes="summary-stat mismatch",
                    )
                    yield Label(
                        "Collisions: 0",
                        id="lbl-summary-collisions",
                        classes="summary-stat collision",
                    )
                    yield Label(
                        "Missing: 0",
                        id="lbl-summary-missing",
                        classes="summary-stat missing",
                    )

                table = DataTable(id="rollback-items-table")
                table.tooltip = (
                    "Pre-flight undo steps table (Space or Enter toggles selection)"
                )
                yield table

                with Vertical(classes="warning-box", id="rollback-guidance-box"):
                    yield Label(
                        "Checking target integrity, path collisions, and missing files...",
                        id="rollback-guidance-banner",
                    )
                    trashed_cnt = int(self.session_info.get("trashed_count") or 0)
                    if trashed_cnt > 0:
                        noun = "copy" if trashed_cnt == 1 else "copies"
                        verb_rem = "remains" if trashed_cnt == 1 else "remain"
                        yield Label(
                            f"⚠️ {trashed_cnt} duplicate {noun} in this session {verb_rem} in OS Trash and cannot be restored automatically.",
                            id="lbl-trashed-warning",
                        )

                if self._is_trash_only_session():
                    yield Label(
                        "Files that are no longer at their sorted location are skipped.",
                        id="lbl-confirm-missing",
                    )
                else:
                    chk = Checkbox(
                        "Allow missing targets (finalize undo and skip missing files)",
                        value=False,
                        id="chk-ignore-missing",
                    )
                    chk.tooltip = "When enabled, missing sorted files are skipped and the session transitions to Rolled Back"
                    yield chk

            btn_cancel = Button("Cancel", id="btn-cancel-rollback", variant="default")
            btn_cancel.tooltip = "Cancel and close pre-flight undo review"

            btn_confirm = Button(
                "Execute Undo",
                id="btn-confirm-rollback",
                variant="error",
                disabled=True,
            )
            btn_confirm.tooltip = "Running pre-flight safety checks..."

            yield ModalActionBar(left=[btn_cancel], right=[btn_confirm], grid=True)

    def on_mount(self) -> None:
        """Initialize table, focus safe controls, and launch background pre-flight worker."""
        super().on_mount()
        sid = self.session_info.get("session_id")
        self.selected_step_ids = {item["step_id"] for item in self.all_items}

        dt1 = self.query_one("#rollback-items-table", DataTable)
        dt1.cursor_type = "row"
        dt1.add_columns(
            "Sel",
            "ID",
            "Pre-Flight Status",
            "Original Source Path",
            "Target Sorted Path",
            "Restoration Path",
        )

        self._apply_safe_initial_focus()
        self._start_preflight_worker(
            load_moves=not self.all_items and bool(sid),
            is_initial_load=True,
        )

    def on_unmount(self) -> None:
        """Cancel any pending debounced search timer when the modal unmounts."""
        timer = self._search_debounce_timer
        if timer is not None:
            timer.stop()
            self._search_debounce_timer = None

    def _get_allow_missing_value(self) -> bool:
        checkboxes = self.query("#chk-ignore-missing").results(Checkbox)
        chk = next(iter(checkboxes), None)
        return bool(chk.value) if chk else False

    def _start_preflight_worker(
        self,
        *,
        load_moves: bool,
        is_initial_load: bool,
    ) -> None:
        """Disable confirm button and run move loading + pre-flight simulation off the UI thread."""
        self._preflight_generation += 1
        generation = self._preflight_generation
        self._preflight_loading = True

        with contextlib.suppress(QueryError, AppError, ScreenError):
            btn_confirm = self.query_one("#btn-confirm-rollback", Button)
            btn_confirm.disabled = True
            btn_confirm.tooltip = "Running pre-flight safety checks..."

        with contextlib.suppress(QueryError, AppError, ScreenError):
            guidance_lbl = self.query_one("#rollback-guidance-banner", Label)
            guidance_lbl.update(
                "Checking target integrity, path collisions, and missing files..."
            )

        sid = self.session_info.get("session_id")
        allow_missing = self._get_allow_missing_value()
        fallback_items = list(self.all_items)

        self._load_preflight_worker(
            generation=generation,
            sid=sid,
            allow_missing=allow_missing,
            load_moves=load_moves,
            is_initial_load=is_initial_load,
            fallback_items=fallback_items,
        )

    @work(thread=True, exclusive=True)
    def _load_preflight_worker(
        self,
        *,
        generation: int,
        sid: Any,
        allow_missing: bool,
        load_moves: bool,
        is_initial_load: bool,
        fallback_items: list[dict[str, Any]],
    ) -> None:
        """Load session moves and run pre-flight rollback simulation in a worker thread."""
        loaded_items = list(fallback_items)
        history_error: str | None = None

        if load_moves and sid:
            try:
                from app.core.session_catalog import get_session_moves

                loaded_items = list(get_session_moves(sid))
            except Exception as exc:
                logger.exception(
                    "Failed to load session history for rollback modal: %s", exc
                )
                loaded_items = []
                raw_msg = str(exc) or "Failed to load session history."
                sanitized_msg = sanitize_secret_patterns(scrub_user_home_paths(raw_msg))
                history_error = f"Error loading session history: {sanitized_msg}"

        if history_error is not None:
            step_map: dict[str, dict[str, Any]] = {}
        else:
            step_map = self._run_full_preflight(
                allow_missing=allow_missing,
                items=loaded_items,
            )

        if not (self.is_mounted or self.is_attached):
            return
        try:
            app_obj = self.app
        except (AppError, ScreenError, RuntimeError, LookupError):
            return
        if app_obj is not None and hasattr(app_obj, "call_from_thread"):
            with contextlib.suppress(AppError, ScreenError, RuntimeError, LookupError):
                app_obj.call_from_thread(
                    self._apply_preflight_result,
                    generation,
                    loaded_items,
                    step_map,
                    history_error,
                    load_moves,
                    is_initial_load,
                )

    def _apply_preflight_result(
        self,
        generation: int,
        loaded_items: list[dict[str, Any]],
        step_map: dict[str, dict[str, Any]],
        history_error: str | None,
        load_moves: bool,
        is_initial_load: bool,
    ) -> None:
        """Apply pre-flight worker results on the UI thread, discarding stale responses."""
        if not self.is_mounted or generation != self._preflight_generation:
            return

        self._preflight_loading = False

        if load_moves:
            self.all_items = list(loaded_items)
            self.selected_step_ids = {item["step_id"] for item in self.all_items}

        if history_error is not None:
            self.history_error = history_error
            with contextlib.suppress(QueryError, AppError, ScreenError):
                banner = self.query_one("#rollback-error-banner", Static)
                banner.update(f"⚠️ {self.history_error}")
                banner.display = True

            with contextlib.suppress(QueryError, AppError, ScreenError):
                btn_confirm = self.query_one("#btn-confirm-rollback", Button)
                btn_confirm.disabled = True
                btn_confirm.tooltip = (
                    "Cannot confirm undo because session history failed to load."
                )

            notify(self.history_error, type="error")
            self.announce(self.history_error, priority="assertive")

        self._step_preview_by_id = step_map
        auto_clean_applied = False
        if (
            is_initial_load
            and self.history_error is None
            and self.auto_select_clean_only
        ):
            self.selected_step_ids = self._compute_clean_step_ids()
            auto_clean_applied = True
        self._refresh_table()

        if is_initial_load and self.history_error is None:
            if auto_clean_applied:
                self.announce(
                    f"Opened pre-flight undo review with Select Clean Only applied: "
                    f"{len(self.selected_step_ids)} clean restorable item(s) selected."
                )
            else:
                raw_mount_summ = (self.preview_data or {}).get("summary")
                summ = raw_mount_summ if isinstance(raw_mount_summ, dict) else {}
                mismatch_cnt = int(summ.get("hash_mismatch") or 0)
                missing_cnt = int(summ.get("missing_target") or 0)
                collision_cnt = int(summ.get("collision") or 0)
                if mismatch_cnt or missing_cnt or collision_cnt:
                    self.announce(
                        f"Opened pre-flight undo review: {mismatch_cnt} hash mismatch(es), "
                        f"{missing_cnt} missing target(s), {collision_cnt} collision(s)."
                    )
                else:
                    self.announce("Opened undo confirmation modal dialog.")

    def _run_full_preflight(
        self,
        *,
        allow_missing: bool | None = None,
        items: list[dict[str, Any]] | None = None,
    ) -> dict[str, dict[str, Any]]:
        """Simulate pre-flight status across all session moves."""
        from app.core.session_catalog import preview_session_rollback

        sid = self.session_info.get("session_id")
        eff_allow_missing = (
            self._get_allow_missing_value()
            if allow_missing is None
            else bool(allow_missing)
        )
        eff_items = self.all_items if items is None else items
        try:
            full_preview = preview_session_rollback(
                sid,
                selected_step_ids=None,
                ignore_missing=eff_allow_missing,
                allow_missing=eff_allow_missing,
                fallback_items=eff_items,
            )
        except (OSError, ValueError, TypeError, RuntimeError):
            full_preview = {
                "steps": [],
                "summary": {
                    "total": 0,
                    "clean": 0,
                    "collision": 0,
                    "missing_target": 0,
                    "hash_mismatch": 0,
                    "identical_exists": 0,
                },
            }
        raw_steps = full_preview.get("steps")
        step_map: dict[str, dict[str, Any]] = {}
        if isinstance(raw_steps, list):
            for step in raw_steps:
                if isinstance(step, dict):
                    step_map[str(step.get("step_id"))] = step
        if items is None and allow_missing is None:
            self._step_preview_by_id = step_map
        return step_map

    def _compute_dryrun_preview(self) -> dict[str, Any]:
        """Compute dry-run simulation preview for the currently selected steps."""
        from app.core.session_catalog import preview_session_rollback

        sid = self.session_info.get("session_id")
        allow_missing = self._get_allow_missing_value()
        selected_ids = list(self.selected_step_ids) if self.selected_step_ids else []
        return preview_session_rollback(
            sid,
            selected_step_ids=selected_ids,
            ignore_missing=allow_missing,
            allow_missing=allow_missing,
            fallback_items=self.all_items,
        )

    @classmethod
    def _status_display_label(cls, status: str) -> str:
        label, _ = cls._STATUS_BADGE_MAP.get(
            str(status or "CLEAN").upper(), ("Ready", "bold green")
        )
        return label

    @classmethod
    def _format_status_badge(cls, status: str) -> str:
        label, style = cls._STATUS_BADGE_MAP.get(
            str(status or "CLEAN").upper(), ("Ready", "bold green")
        )
        return f"[{style}]{label}[/{style}]"

    def _flush_pending_search(self) -> None:
        """Immediately apply any pending debounced search filter before bulk actions."""
        timer = self._search_debounce_timer
        if timer is not None:
            timer.stop()
            self._search_debounce_timer = None
            if self.is_mounted:
                self._refresh_table_rows()

    def _refresh_table_rows(self) -> None:
        """Filter and repopulate pre-flight table rows without recomputing summary counts."""
        dt = self.query_one("#rollback-items-table", DataTable)
        dt.clear()

        query = ""
        with contextlib.suppress(QueryError, AppError, ScreenError):
            inp = self.query_one("#rollback-search-input", Input)
            query = inp.value.strip().lower()

        self.filtered_items = []
        for item in self.all_items:
            sid_str = str(item.get("step_id"))
            step_prev = self._step_preview_by_id.get(sid_str, {})
            src = str(item.get("source_path", ""))
            dst = str(item.get("target_path", ""))
            rest = str(step_prev.get("restoration_path") or src)
            pf_stat = str(step_prev.get("status") or "CLEAN")
            pf_label = self._status_display_label(pf_stat)
            raw_stat = str(item.get("status", ""))
            if not query or (
                query in src.lower()
                or query in dst.lower()
                or query in rest.lower()
                or query in pf_stat.lower()
                or query in pf_label.lower()
                or query in raw_stat.lower()
            ):
                self.filtered_items.append(item)

        base_dir = str(self.session_info.get("base_dir") or "").strip()

        def _compact_path(raw_p: str) -> str:
            if not raw_p or not base_dir:
                return raw_p
            with contextlib.suppress(ValueError):
                rel = os.path.relpath(raw_p, base_dir)
                if not rel.startswith(".."):
                    return rel
            return raw_p

        for item in self.filtered_items:
            sid = item["step_id"]
            sid_str = str(sid)
            step_prev = self._step_preview_by_id.get(sid_str, {})
            chk = "[X]" if sid in self.selected_step_ids else "[ ]"
            src = _compact_path(str(item.get("source_path", "")))
            dst = _compact_path(str(item.get("target_path", "")))
            rest = _compact_path(str(step_prev.get("restoration_path") or src))
            pf_stat = str(step_prev.get("status") or "CLEAN")

            dt.add_row(
                chk,
                sid_str,
                self._format_status_badge(pf_stat),
                src,
                dst,
                rest,
                key=sid_str,
            )

    def _refresh_table(self) -> None:
        self._refresh_table_rows()
        self._update_summary_and_guidance()

    def _update_summary_and_guidance(self) -> None:
        total_all = len(self.all_items)
        selected_cnt = len(self.selected_step_ids)
        with contextlib.suppress(QueryError, AppError, ScreenError):
            lbl = self.query_one("#lbl-selection-count", Label)
            lbl.update(f"Selected for Undo: {selected_cnt} / {total_all} items")

        allow_missing = self._get_allow_missing_value()
        selected_steps: list[dict[str, Any]] = []
        clean_only_cnt = 0
        identical_cnt = 0
        mismatch_cnt = 0
        collision_cnt = 0
        missing_cnt = 0

        for item in self.all_items:
            if item["step_id"] not in self.selected_step_ids:
                continue
            step_prev = self._step_preview_by_id.get(str(item["step_id"]))
            if step_prev is None:
                continue
            selected_steps.append(step_prev)
            st = str(step_prev.get("status") or "CLEAN").upper()
            if st == "HASH_MISMATCH":
                mismatch_cnt += 1
            elif st == "COLLISION":
                collision_cnt += 1
            elif st == "MISSING_TARGET":
                missing_cnt += 1
            elif st == "IDENTICAL_EXISTS":
                identical_cnt += 1
            else:
                clean_only_cnt += 1

        total_ops = len(selected_steps)
        clean_cnt = clean_only_cnt + identical_cnt

        self.preview_data = {
            "session_id": self.session_info.get("session_id"),
            "total_operations": total_ops,
            "summary": {
                "total": total_ops,
                "clean": clean_only_cnt,
                "identical_exists": identical_cnt,
                "collision": collision_cnt,
                "missing_target": missing_cnt,
                "hash_mismatch": mismatch_cnt,
            },
            "has_collisions": collision_cnt > 0,
            "has_missing": missing_cnt > 0,
            "has_hash_mismatches": mismatch_cnt > 0,
            "ignore_missing": allow_missing,
            "allow_missing": allow_missing,
            "steps": selected_steps,
        }

        for widget_id, text in (
            ("#lbl-summary-total", f"Total: {total_ops}"),
            ("#lbl-summary-clean", f"Clean: {clean_cnt}"),
            ("#lbl-summary-hash-mismatches", f"Hash Mismatches: {mismatch_cnt}"),
            ("#lbl-summary-collisions", f"Collisions: {collision_cnt}"),
            ("#lbl-summary-missing", f"Missing: {missing_cnt}"),
        ):
            with contextlib.suppress(QueryError, AppError, ScreenError):
                self.query_one(widget_id, Label).update(text)

        with contextlib.suppress(QueryError, AppError, ScreenError):
            guidance_lbl = self.query_one("#rollback-guidance-banner", Label)
            if self._preflight_loading:
                guidance_lbl.update(
                    "Checking target integrity, path collisions, and missing files..."
                )
            elif mismatch_cnt > 0:
                guidance_lbl.update(
                    f"⚠️ Safety Guard: {mismatch_cnt} modified file(s) have SHA-256 hash mismatches and will remain untouched. Use 'Select Clean Only' to restore unmodified files safely."
                )
            elif missing_cnt > 0 and not allow_missing:
                guidance_lbl.update(
                    f"⚠️ Missing Targets: {missing_cnt} file(s) are missing. Clean files restore while missing steps remain in Partially Rolled Back unless 'Allow missing targets' is enabled."
                )
            elif missing_cnt > 0 and allow_missing:
                guidance_lbl.update(
                    f"⚠️ Allow Missing Active: {missing_cnt} missing file(s) will be skipped and the session finalized as Rolled Back."
                )
            elif collision_cnt > 0:
                guidance_lbl.update(
                    f"⚠️ Collision Warning: {collision_cnt} original path(s) are occupied and will restore with non-destructive suffixes."
                )
            elif selected_cnt == 0 and total_all > 0:
                guidance_lbl.update(
                    "Select at least one step to undo, or press Cancel."
                )
            else:
                guidance_lbl.update(
                    "✅ Pre-flight simulation clean. Checked files will restore to their original locations."
                )

        with contextlib.suppress(QueryError, AppError, ScreenError):
            btn_confirm = self.query_one("#btn-confirm-rollback", Button)
            if self.history_error is not None:
                btn_confirm.disabled = True
                btn_confirm.tooltip = (
                    "Cannot confirm undo because session history failed to load."
                )
            elif self._preflight_loading:
                btn_confirm.disabled = True
                btn_confirm.tooltip = "Running pre-flight safety checks..."
            elif total_all > 0 and selected_cnt == 0:
                btn_confirm.disabled = True
                btn_confirm.tooltip = "Select at least one step to undo"
            else:
                btn_confirm.disabled = False
                btn_confirm.tooltip = "Execute undo for the selected steps"

    @on(Checkbox.Changed, "#chk-ignore-missing")
    def _on_allow_missing_changed(self, event: Checkbox.Changed) -> None:
        self._start_preflight_worker(load_moves=False, is_initial_load=False)

    @on(Input.Changed, "#rollback-search-input")
    def _on_search_changed(self, event: Input.Changed) -> None:
        timer = self._search_debounce_timer
        if timer is not None:
            timer.stop()

        def _apply_search() -> None:
            self._search_debounce_timer = None
            if not self.is_mounted:
                return
            self._refresh_table_rows()

        self._search_debounce_timer = self.set_timer(0.15, _apply_search)

    @on(Button.Pressed, "#btn-select-all")
    def action_select_all(self) -> None:
        """Select all items in filtered table view."""
        self._flush_pending_search()
        for item in getattr(self, "filtered_items", self.all_items):
            self.selected_step_ids.add(item["step_id"])
        self._refresh_table()
        self.announce("Selected all items for undo.")

    @on(Button.Pressed, "#btn-deselect-all")
    def action_deselect_all(self) -> None:
        """Deselect all items in filtered table view."""
        self._flush_pending_search()
        for item in getattr(self, "filtered_items", self.all_items):
            self.selected_step_ids.discard(item["step_id"])
        self._refresh_table()
        self.announce("Deselected all items for undo.")

    @on(Button.Pressed, "#btn-invert-selection")
    def action_invert_selection(self) -> None:
        """Invert selection state of all items in filtered table view."""
        self._flush_pending_search()
        for item in getattr(self, "filtered_items", self.all_items):
            sid = item["step_id"]
            if sid in self.selected_step_ids:
                self.selected_step_ids.remove(sid)
            else:
                self.selected_step_ids.add(sid)
        self._refresh_table()
        self.announce("Inverted item selection.")

    def _compute_clean_step_ids(self) -> set[Any]:
        """Return step IDs whose pre-flight status is clean, identical, or non-destructive collision."""
        clean_ids: set[Any] = set()
        for item in self.all_items:
            sid = item["step_id"]
            step_prev = self._step_preview_by_id.get(str(sid), {})
            st = str(step_prev.get("status") or "CLEAN").upper()
            if st in ("CLEAN", "IDENTICAL_EXISTS", "COLLISION"):
                clean_ids.add(sid)
        return clean_ids

    @on(Button.Pressed, "#btn-select-clean")
    def action_select_clean_only(self) -> None:
        """Select only steps without hash mismatches or missing targets."""
        clean_ids = self._compute_clean_step_ids()
        self.selected_step_ids = clean_ids
        self._refresh_table()
        self.announce(
            f"Selected {len(clean_ids)} clean restorable item(s); excluded conflicted and missing items."
        )

    @on(DataTable.RowSelected, "#rollback-items-table")
    def _on_row_selected(self, event: DataTable.RowSelected) -> None:
        row_key = event.row_key.value
        if not row_key:
            return
        self._toggle_item_by_key(str(row_key))

    def action_toggle_current_row(self) -> None:
        """Toggle selection state for the currently focused table row."""
        dt = self.query_one("#rollback-items-table", DataTable)
        if dt.has_focus and dt.cursor_row is not None:
            try:
                row_key, _ = dt.coordinate_to_cell_key(Coordinate(dt.cursor_row, 0))
                if row_key and row_key.value:
                    self._toggle_item_by_key(str(row_key.value))
            except Exception:
                pass

    def _toggle_item_by_key(self, key_str: str) -> None:
        target_id = None
        for item in self.all_items:
            if str(item["step_id"]) == key_str:
                target_id = item["step_id"]
                break

        if target_id is not None:
            if target_id in self.selected_step_ids:
                self.selected_step_ids.remove(target_id)
            else:
                self.selected_step_ids.add(target_id)
            self._refresh_table()

    @on(Button.Pressed, "#btn-confirm-rollback")
    def action_confirm(self) -> None:
        """Confirm rollback action and dismiss modal with parameters."""
        if self.history_error is not None or self._preflight_loading:
            return
        if self.all_items and not self.selected_step_ids:
            return
        with contextlib.suppress(QueryError, AppError, ScreenError):
            btn = self.query_one("#btn-confirm-rollback", Button)
            if btn.disabled:
                return

        allow_missing = self._get_allow_missing_value()

        selected_ids = None
        if self.all_items and len(self.selected_step_ids) < len(self.all_items):
            selected_ids = list(self.selected_step_ids)

        self.dismiss(
            {
                "confirmed": True,
                "session_id": self.session_info.get("session_id"),
                "ignore_missing": allow_missing,
                "allow_missing": allow_missing,
                "selected_step_ids": selected_ids,
            }
        )

    @on(Button.Pressed, "#btn-cancel-rollback")
    def action_cancel(self) -> None:
        """Cancel rollback confirmation dialog."""
        self.dismiss(None)


class RollbackErrorModal(ResponsiveModalScreen[None]):
    """Modal dialog displaying error messages encountered during session rollback."""

    HELP_URL = f"{TROUBLESHOOTING_URL}#session-recovery"

    BINDINGS = [
        Binding("escape", "close", "Close error dialog", show=True),
        Binding("question_mark", "open_help_overlay(True)", "Help", show=False),
        Binding("f1", "open_help_overlay(False)", "Help", show=False),
    ]

    MODAL_CSS = """
    .error-box {
        border: thick $error;
    }
    .modal-title {
        color: $error;
    }
    .error-text {
        margin-top: 1;
        margin-bottom: 1;
        color: $text;
    }
    .button-row Button {
        margin-left: 1;
    }
    Button:focus {
        border: heavy $accent;
        text-style: bold;
    }
    RollbackErrorModal {
        background: rgba(0, 0, 0, 0.7);
        &.compact .error-box, &.narrow .error-box {
            max-height: 96%;
        }
        &.compact .error-text {
            margin-top: 0;
            margin-bottom: 0;
        }
        &.narrow .button-row Button {
            min-width: 0;
            padding: 0 1;
        }
    }
    """

    def __init__(
        self,
        title: str = "Undo Failed",
        error_message: str = "",
        settings: Any = None,
    ):
        super().__init__()
        self.error_title = title
        self.error_message = error_message
        self.settings = settings
        self.help_url = f"{TROUBLESHOOTING_URL}#session-recovery"
        self.last_exported_diagnostics_path: str | None = None

    def compose(self) -> ComposeResult:
        """Compose error modal widgets."""
        with ModalBox(classes="error-box modal-box"):
            yield Heading(
                self.error_title, level=1, classes="modal-title", id="error-title"
            )
            with Vertical(classes="modal-body"):
                yield Label(
                    self.error_message, classes="error-text", id="lbl-error-message"
                )
            with Horizontal(classes="button-row"):
                btn_help = Button("Help", id="btn-help", variant="default")
                btn_help.tooltip = "Open session recovery troubleshooting guide"
                yield btn_help

                btn_export = Button(
                    "Export Diagnostics",
                    id="btn-export-diagnostics",
                    variant="warning",
                )
                btn_export.tooltip = "Export scrubbed diagnostic log report"
                yield btn_export

                btn_close = Button("Close", id="btn-close-error", variant="primary")
                btn_close.tooltip = "Close undo error dialog"
                yield btn_close

    def on_mount(self) -> None:
        """Focus close button and announce error message."""
        super().on_mount()
        self.query_one("#btn-close-error", Button).focus()
        self.announce(f"Error dialog: {self.error_title}")

    def _build_scrubbed_diagnostics_payload(self, settings_obj: Any) -> str:
        """Build a redacted diagnostic report from error context and ``settings.LOG_FILE``."""
        ts_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        clean_title = scrub_diagnostic_text(str(self.error_title or "Undo Failed"))
        clean_error = scrub_diagnostic_text(str(self.error_message or ""))

        lines = [
            "Sortify Undo Diagnostic Report",
            f"Generated: {ts_iso}",
            f"Title: {clean_title}",
            f"Error: {clean_error}",
            "",
            "--- Application Log Excerpt ---",
        ]

        log_file_val = (
            getattr(settings_obj, "LOG_FILE", None)
            if settings_obj is not None
            else None
        )
        log_loaded = False
        if log_file_val:
            try:
                log_path = Path(str(log_file_val))
                if log_path.is_file():
                    raw_lines = log_path.read_text(
                        encoding="utf-8", errors="replace"
                    ).splitlines()
                    for raw_line in raw_lines[-500:]:
                        if "enc:" in raw_line:
                            continue
                        lines.append(scrub_diagnostic_text(raw_line))
                    log_loaded = True
            except OSError:
                log_loaded = False

        if not log_loaded:
            lines.append("Application log file unavailable or absent on disk.")

        return "\n".join(lines) + "\n"

    def _write_secure_diagnostic_file(self, payload: str, app_obj: Any) -> str:
        """Write diagnostic payload with ``0o600`` permissions across fallback directories."""
        _ = app_obj
        stamp = time.strftime("%Y%m%d-%H%M%S", time.gmtime())
        filename = f"sortify-diagnostics-{stamp}.log"
        candidate_dirs: list[tuple[Path, bool]] = []

        try:
            app_dir = Path(get_app_dir())
            candidate_dirs.append((app_dir / "exports", True))
            candidate_dirs.append((app_dir, True))
        except Exception:
            pass

        for target_dir, allow_create in candidate_dirs:
            try:
                if allow_create:
                    target_dir.mkdir(parents=True, exist_ok=True)
                out_path = target_dir / filename
                fd = os.open(
                    str(out_path),
                    os.O_WRONLY | os.O_CREAT | os.O_TRUNC,
                    0o600,
                )
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    fh.write(payload)
                _set_posix_mode(str(out_path), 0o600)
                return str(out_path)
            except OSError:
                continue

        fd, tmp_path = tempfile.mkstemp(prefix="sortify-diagnostics-", suffix=".log")
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(payload)
        _set_posix_mode(tmp_path, 0o600)
        return tmp_path

    @on(Button.Pressed, "#btn-export-diagnostics")
    def action_export_diagnostics(self) -> str:
        """Export scrubbed diagnostic log report with ``0o600`` permissions."""
        app_obj = self._resolve_app_instance()
        settings_obj = getattr(self, "settings", None) or getattr(
            app_obj, "settings", None
        )
        payload = self._build_scrubbed_diagnostics_payload(settings_obj)
        out_path = self._write_secure_diagnostic_file(payload, app_obj)
        self.last_exported_diagnostics_path = out_path
        notify(f"Exported scrubbed diagnostics: {out_path}", type="positive")
        self.announce(f"Exported scrubbed diagnostics: {out_path}")
        return out_path

    @on(Button.Pressed, "#btn-close-error")
    def action_close(self) -> None:
        """Dismiss error modal dialog."""
        self.dismiss(None)


class HistoryModal(ResponsiveModalScreen[dict[str, Any] | None]):
    """Modal dialog for viewing session history records, exporting audit logs, and rolling back sessions."""

    BINDINGS = [
        Binding("escape", "cancel", "Cancel dialog", show=True),
        Binding("question_mark", "open_help_overlay(True)", "Help", show=False),
        Binding("f1", "open_help_overlay(False)", "Help", show=False),
    ]

    MODAL_CSS = """
    .modal-box {
        max-width: 90;
        min-width: 40;
        max-height: 92%;
    }
    .modal-subtitle {
        color: $text-muted;
        margin-bottom: 1;
    }
    .details-box {
        margin-top: 1;
        margin-bottom: 1;
        padding: 0 1;
        background: $boost;
        border: solid $accent;
        color: $text;
    }
    .button-row {
        layout: grid;
        grid-size: 3;
        grid-columns: 1fr 1fr 1fr;
        grid-gutter: 0 1;
    }
    .button-row Button {
        width: 100%;
        min-width: 0;
        margin: 0;
    }
    Button:focus, Input:focus, Select:focus {
        border: heavy $accent;
        text-style: bold;
    }
    HistoryModal {
        &.compact .modal-title {
            margin-bottom: 0;
        }
        &.compact .modal-subtitle {
            margin-bottom: 0;
        }
        &.compact .details-box {
            margin-top: 0;
            margin-bottom: 0;
        }
        &.narrow .button-row {
            grid-size: 2;
            grid-columns: 1fr 1fr;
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
        sessions: list[dict[str, Any]] | None = None,
        base_dir: str = "",
    ):
        super().__init__()
        if sessions is None:
            from app.core.session_catalog import list_sessions

            sessions = list_sessions()
        self.sessions = [
            s
            for s in (sessions or [])
            if str(s.get("status") or "").strip().lower() != "undo_snapshot"
        ]
        self.base_dir = base_dir
        self._default_export_dir = Path(get_app_dir()) / "exports"
        self._rollback_in_progress = False
        self._rollback_pipeline: Any = None

    def _build_session_select_options(self) -> list[tuple[str, str]]:
        """Build Select widget options for available historical sessions."""
        if not self.sessions:
            return [("No historical sessions found", "none")]
        options = [("All Sessions (Aggregate Audit Log)", "all")]
        for s in self.sessions:
            sid = s.get("session_id", "unknown")
            b_dir = s.get("base_dir") or "N/A"
            status = s.get("status") or "completed"
            step_cnt = s.get("step_count") or s.get("file_count") or 0
            options.append(
                (
                    f"{sid[:8]}... | {status.upper()} | {step_cnt} file(s) | {b_dir}",
                    sid,
                )
            )
        return options

    def compose(self) -> ComposeResult:
        """Compose history view, export, and undo modal widgets."""
        default_csv_path = str(self._default_export_dir / "audit_log.csv")
        with ModalBox(classes="modal-box"):
            yield Heading(
                "Session History & Undo Controls [Ctrl+Y]",
                level=1,
                classes="modal-title",
                id="modal-title",
            )
            with Vertical(classes="modal-body"):
                yield Label(
                    "Select a session row to export an audit record or undo a sort:",
                    classes="modal-subtitle",
                )

                options = self._build_session_select_options()

                select_sess = Select(
                    options,
                    value=options[0][1] if options else "none",
                    id="select-history-session",
                    allow_blank=False,
                )
                select_sess.tooltip = (
                    "Select historical session row for audit export or session undo"
                )
                yield select_sess

                yield Label("Session Details:", classes="modal-subtitle")
                yield Label(
                    "Select a session above to view details.",
                    id="lbl-session-details",
                    classes="details-box",
                )

                yield Label("Output File Path (Audit Log Export):")
                inp_path = Input(
                    value=default_csv_path,
                    placeholder=f"Enter export path (e.g. {default_csv_path})...",
                    id="input-history-path",
                )
                inp_path.tooltip = (
                    "Enter external output path for exported session audit file"
                )
                yield inp_path

                yield Label("Export Format:")
                fmt_select = Select(
                    [("CSV Format (*.csv)", "csv"), ("JSON Format (*.json)", "json")],
                    value="csv",
                    id="select-history-format",
                    allow_blank=False,
                )
                fmt_select.tooltip = "Select audit log output format"
                yield fmt_select

                yield Label("", id="lbl-rollback-status")

            with Horizontal(classes="button-row"):
                btn_cancel = Button("Cancel", id="btn-cancel", variant="default")
                btn_cancel.tooltip = "Cancel history dialog"
                yield btn_cancel

                btn_rollback = Button(
                    "Undo Session",
                    id="btn-rollback-session",
                    variant="warning",
                    disabled=True,
                )
                btn_rollback.tooltip = "Undo file moves for selected session"
                yield btn_rollback

                btn_export = Button(
                    "Export Audit Log", id="btn-export", variant="primary"
                )
                btn_export.tooltip = (
                    "Export audit log file for selected session history row"
                )
                yield btn_export

    def on_mount(self) -> None:
        """Focus session select widget on mount and emit accessibility announcement."""
        super().on_mount()
        select_widget = self.query_one("#select-history-session", Select)
        select_widget.focus()
        self._update_selected_session_view(select_widget.value)
        self.announce("Opened session history export and undo modal dialog.")

    @on(Select.Changed, "#select-history-format")
    def on_format_changed(self, event: Select.Changed) -> None:
        """Sync default export filename suffix when switching between CSV and JSON."""
        fmt_val = str(event.value or "").strip().lower()
        if fmt_val not in ("csv", "json"):
            return
        for inp_path in self.query("#input-history-path").results(Input):
            curr = inp_path.value.strip()
            default_stem = str(self._default_export_dir / "audit_log")
            if curr in (f"{default_stem}.csv", f"{default_stem}.json"):
                inp_path.value = f"{default_stem}.{fmt_val}"

    @on(Select.Changed, "#select-history-session")
    def on_session_changed(self, event: Select.Changed) -> None:
        """Update session details label and button state when session selection changes."""
        self._update_selected_session_view(event.value)

    def _update_selected_session_view(self, session_val: Any) -> None:
        """Update session details label and enable/disable rollback button based on selected session."""
        try:
            lbl_details = self.query_one("#lbl-session-details", Label)
            btn_rollback = self.query_one("#btn-rollback-session", Button)
        except Exception:
            return

        if not session_val or session_val in ("none", "all"):
            lbl_details.update(
                "Aggregate log across all historical sessions selected."
                if session_val == "all"
                else "No session selected."
            )
            btn_rollback.disabled = True
            btn_rollback.tooltip = "Select an individual session to enable undo"
            return

        target = None
        for s in self.sessions:
            if s.get("session_id") == session_val:
                target = s
                break

        if not target:
            lbl_details.update("Session information unavailable.")
            btn_rollback.disabled = True
            return

        sid = target.get("session_id", "N/A")
        status = target.get("status") or "completed"
        b_dir = target.get("base_dir") or "N/A"
        step_cnt = int(target.get("step_count") or 0)
        trashed_cnt = int(target.get("trashed_count") or 0)
        ts = target.get("timestamp")
        ts_str = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts)) if ts else "N/A"
        trashed_info = (
            f" | Trashed (OS Trash): {trashed_cnt}" if trashed_cnt > 0 else ""
        )

        details_str = (
            f"Session ID: {sid}\n"
            f"Status: {status.upper()} | Reversible Steps: {step_cnt}{trashed_info}\n"
            f"Timestamp: {ts_str}\n"
            f"Base Directory: {b_dir}"
        )
        lbl_details.update(details_str)

        from app.core.session_catalog import can_undo_session

        status_lower = status.lower()
        if not can_undo_session(target):
            btn_rollback.disabled = True
            if status_lower == "rolled_back":
                btn_rollback.tooltip = "Session has already been undone"
            elif status_lower in ("abandoned", "undo_snapshot"):
                btn_rollback.tooltip = "Session cannot be undone"
            else:
                btn_rollback.tooltip = "Session has no reversible file moves to undo"
        else:
            btn_rollback.disabled = False
            btn_rollback.tooltip = "Undo file moves for selected session"

    @on(Button.Pressed, "#btn-export")
    def action_export_audit(self) -> None:
        """Confirm session audit log export and dismiss modal screen."""
        session_val = self.query_one("#select-history-session", Select).value
        if not session_val or session_val == "none":
            self.announce("No session selected for audit log export.")
            return

        path_val = self.query_one("#input-history-path", Input).value.strip()
        if not path_val:
            self.announce("Output file path cannot be empty.")
            return

        format_val = self.query_one("#select-history-format", Select).value or "csv"

        self.dismiss(
            {
                "session_id": str(session_val),
                "output_path": path_val,
                "format": str(format_val),
            }
        )

    @on(Button.Pressed, "#btn-rollback-session")
    def action_rollback_session(self) -> None:
        """Prompt confirmation and initiate asynchronous session undo."""
        from app.core.session_catalog import can_undo_session

        session_val = self.query_one("#select-history-session", Select).value
        if not session_val or session_val in ("none", "all"):
            self.announce("Please select a specific session to undo.")
            return

        target_sess = None
        for s in self.sessions:
            if s.get("session_id") == session_val:
                target_sess = s
                break

        if not target_sess or not can_undo_session(target_sess):
            status_lower = (
                str(target_sess.get("status") or "").strip().lower()
                if target_sess
                else ""
            )
            if status_lower == "rolled_back":
                err_msg = "Selected session has already been undone."
            elif target_sess and int(target_sess.get("step_count") or 0) <= 0:
                err_msg = "Selected session has no reversible file moves to undo."
            else:
                err_msg = "Selected session cannot be undone."
            for status_lbl in self.query("#lbl-rollback-status").results(Label):
                status_lbl.update(f"⚠️ {err_msg}")
            self.announce(err_msg)
            return

        if (
            int(target_sess.get("step_count") or 0) <= 0
            and int(target_sess.get("trashed_count") or 0) > 0
        ):
            sid = str(target_sess["session_id"])
            self.query_one("#btn-rollback-session", Button).disabled = True
            self.query_one("#btn-export", Button).disabled = True
            self.query_one("#btn-cancel", Button).disabled = True
            self._rollback_in_progress = True
            self.run_rollback_worker(sid)
            return

        def handle_confirm_result(result: dict[str, Any] | None) -> None:
            if not result or not result.get("confirmed"):
                return

            sid = result["session_id"]
            selected_step_ids = result.get("selected_step_ids")

            self.query_one("#btn-rollback-session", Button).disabled = True
            self.query_one("#btn-export", Button).disabled = True
            self.query_one("#btn-cancel", Button).disabled = True
            self._rollback_in_progress = True

            lbl_status = self.query_one("#lbl-rollback-status", Label)
            allow_missing = bool(
                result.get("allow_missing") or result.get("ignore_missing")
            )
            lbl_status.update(f"⏳ Undoing session {sid[:8]}... Please wait.")
            self.announce(f"Executing undo for session {sid[:8]}...")

            self.run_rollback_worker(
                sid,
                ignore_missing=allow_missing,
                allow_missing=allow_missing,
                selected_step_ids=selected_step_ids,
            )

        self.app.push_screen(
            RollbackConfirmModal(session_info=target_sess),
            handle_confirm_result,
        )

    @work(thread=True)
    def run_rollback_worker(
        self,
        session_id: str,
        ignore_missing: bool = False,
        selected_step_ids: list[Any] | None = None,
        *,
        allow_missing: bool = False,
    ) -> None:
        """Execute session rollback asynchronously in background worker thread."""
        app_obj = getattr(self, "app", None)
        try:
            from app.core.pipeline import SortPipeline

            effective_allow_missing = bool(allow_missing or ignore_missing)
            app_session = getattr(app_obj, "app_session", None)
            settings = getattr(app_obj, "settings", None)
            pipeline = getattr(app_obj, "pipeline", None)
            if pipeline is None or pipeline.state.is_active:
                pipeline = SortPipeline(app_session, settings=settings)
                if app_obj is not None and getattr(app_obj, "pipeline", None) is None:
                    app_obj.pipeline = pipeline
                    state_hook = getattr(
                        app_obj, "_handle_pipeline_state_transition", None
                    )
                    tel_hook = getattr(app_obj, "_handle_pipeline_telemetry", None)
                    if callable(state_hook):
                        pipeline.add_state_change_hook(state_hook)
                    if callable(tel_hook):
                        pipeline.add_telemetry_hook(tel_hook)
            self._rollback_pipeline = pipeline

            undo_result = pipeline.undo(
                session_id,
                ignore_missing=effective_allow_missing,
                allow_missing=effective_allow_missing,
                selected_step_ids=selected_step_ids,
            )
            if "error" in undo_result.summary:
                raise RuntimeError(str(undo_result.summary["error"]))
            restored_count = int(
                undo_result.summary.get("restored", len(undo_result.moved))
            )
            trashed_remaining = int(
                undo_result.summary.get("trashed_unrestorable")
                or len(undo_result.trashed)
                or 0
            )
            missing_count = (
                0
                if undo_result.rollback_completed
                else int(undo_result.summary.get("missing_count") or 0)
            )

            if app_obj and hasattr(app_obj, "call_from_thread"):
                app_obj.call_from_thread(
                    self._on_rollback_success,
                    session_id,
                    restored_count,
                    trashed_remaining,
                    missing_count,
                )
            else:
                self._on_rollback_success(
                    session_id, restored_count, trashed_remaining, missing_count
                )
        except Exception as err:
            if app_obj and hasattr(app_obj, "call_from_thread"):
                app_obj.call_from_thread(self._on_rollback_failure, session_id, err)
            else:
                self._on_rollback_failure(session_id, err)
        finally:
            self._rollback_pipeline = None

    def _on_rollback_success(
        self,
        session_id: str,
        restored_count: int,
        trashed_remaining: int = 0,
        missing_count: int = 0,
    ) -> None:
        """Handle successful session rollback completion on main thread."""
        self._rollback_in_progress = False
        from app.core.plan_format import format_session_rollback_outcome
        from app.core.session_catalog import list_sessions

        self.sessions = list_sessions()
        self._refresh_session_options(selected_sid=session_id)

        msg, notif_type = format_session_rollback_outcome(
            session_id,
            restored_count,
            trashed_remaining,
            missing_count=missing_count,
        )
        lbl_status = self.query_one("#lbl-rollback-status", Label)
        if missing_count > 0:
            lbl_status.update(
                f"⚠️ Session partially undone ({restored_count} restored; {missing_count} missing target(s) kept in Partially Rolled Back)."
            )
        elif restored_count == 0 and trashed_remaining > 0:
            noun = "copy" if trashed_remaining == 1 else "copies"
            verb_rem = "remains" if trashed_remaining == 1 else "remain"
            lbl_status.update(
                f"⚠️ No reversible moves; {trashed_remaining} duplicate {noun} {verb_rem} in OS Trash."
            )
        elif trashed_remaining > 0:
            lbl_status.update(
                f"✅ Session undone ({restored_count} restored; {trashed_remaining} in OS Trash)."
            )
        else:
            lbl_status.update(
                f"✅ Session successfully undone. ({restored_count} operations restored)"
            )

        self.announce(msg)
        try:
            from app.ui.notifications import notify

            notify(msg, type=notif_type)
        except Exception:
            pass

        self.query_one("#btn-cancel", Button).disabled = False
        self.query_one("#btn-export", Button).disabled = False

    def _on_rollback_failure(self, session_id: str, err: Exception) -> None:
        """Handle session undo failure on main thread."""
        self._rollback_in_progress = False
        lbl_status = self.query_one("#lbl-rollback-status", Label)
        lbl_status.update(f"❌ Undo failed: {err}")

        msg = f"Undo failed for session {session_id[:8]}...: {err}"
        self.announce(msg)
        try:
            from app.ui.notifications import notify

            notify(msg, type="error")
        except Exception:
            pass

        self.query_one("#btn-cancel", Button).disabled = False
        self.query_one("#btn-export", Button).disabled = False
        self.query_one("#btn-rollback-session", Button).disabled = False

        self.app.push_screen(
            RollbackErrorModal(
                title="Undo Failed",
                error_message=str(err),
                settings=getattr(self.app, "settings", None),
            )
        )

    def _refresh_session_options(self, selected_sid: str | None = None) -> None:
        """Re-populate session select dropdown widget options after state update."""
        select_sess = self.query_one("#select-history-session", Select)
        options = self._build_session_select_options()

        select_sess.set_options(options)
        if selected_sid:
            select_sess.value = selected_sid
        self._update_selected_session_view(select_sess.value)

    @on(Button.Pressed, "#btn-cancel")
    def action_cancel(self) -> None:
        """Cancel history export modal, unless an undo is still running."""
        from app.core.pipeline import PipelineLifecycleState

        rb_pipe = getattr(self, "_rollback_pipeline", None)
        if self._rollback_in_progress or (
            rb_pipe is not None and rb_pipe.state == PipelineLifecycleState.ROLLING_BACK
        ):
            self.announce("Undo in progress. Please wait for it to finish.")
            return
        self.dismiss(None)
