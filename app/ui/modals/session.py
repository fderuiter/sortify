"""Session history, rollback confirmation and interrupted-session recovery dialogs."""

import asyncio
import contextlib
import logging
import os
import re
import time
from pathlib import Path
from typing import Any, ClassVar

from textual import on, work
from textual.app import AppError, ComposeResult, ScreenError
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.coordinate import Coordinate
from textual.css.query import QueryError
from textual.widgets import Button, Checkbox, DataTable, Input, Label, Select, Static
from textual.widgets.data_table import CellDoesNotExist

from app.core.exceptions import SortifyBaseError
from app.core.path_utils import get_app_dir, scrub_user_home_paths
from app.core.text_utils import sanitize_secret_patterns
from app.ui.heading import Heading
from app.ui.layout import ModalActionBar, ModalBox, ResponsiveModalScreen
from app.ui.markup_utils import escape_textual_markup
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
    handled: bool

    def __new__(
        cls,
        action: str,
        session: dict[str, Any] | None = None,
        sessions: list[dict[str, Any]] | None = None,
        *,
        handled: bool = False,
    ):
        """Instantiate recovery result string with action and session context."""
        obj = super().__new__(cls, action)
        obj.action = action
        obj.session = session
        obj.sessions = sessions or []
        obj.handled = bool(handled)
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
        from app.core.db_conn import DB_ERRORS

        app_clean = getattr(self.app, "_do_recovery_clean", None)
        if callable(app_clean):
            try:
                app_clean(selected)
            except (
                SortifyBaseError,
                *DB_ERRORS,
                OSError,
                ValueError,
                TypeError,
                RuntimeError,
                LookupError,
            ) as e:
                logger.error(f"Error cleaning session {sid}: {e}")
        else:
            from app.core.session_catalog import forget_abandoned_session

            try:
                forget_abandoned_session(selected)
            except (
                SortifyBaseError,
                *DB_ERRORS,
                OSError,
                ValueError,
                TypeError,
                RuntimeError,
                LookupError,
            ) as e:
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

        def _on_confirm(result: dict[str, Any] | None) -> None:
            if not result or not result.get("confirmed"):
                return
            allow_missing = bool(
                result.get("allow_missing") or result.get("ignore_missing")
            )
            selected_step_ids = result.get("selected_step_ids")
            app_obj = getattr(self, "app", None)
            raw_base = selected.get("base_dir")
            if (
                app_obj is not None
                and not getattr(app_obj, "base_dir", None)
                and isinstance(raw_base, str)
                and raw_base
            ):
                app_obj.base_dir = raw_base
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
        import sqlite3

        from app.core.session_catalog import (
            RecoveryRollbackResult,
            find_abandoned_sessions,
            list_sessions,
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

        fully_rolled_back = bool(outcome) and bool(
            getattr(outcome, "rollback_completed", bool(outcome))
        )
        refreshed_session: dict[str, Any] | None = None
        if not fully_rolled_back:
            with contextlib.suppress(
                OSError, RuntimeError, ValueError, LookupError, sqlite3.Error
            ):
                abandoned_now = find_abandoned_sessions()
                for cand in abandoned_now:
                    if str(cand.get("session_id") or "") == sid:
                        refreshed_session = dict(cand)
                        break
            if refreshed_session is None:
                with contextlib.suppress(
                    OSError, RuntimeError, ValueError, LookupError, sqlite3.Error
                ):
                    for cand in list_sessions():
                        if str(cand.get("session_id") or "") == sid:
                            merged = dict(selected)
                            if cand.get("status"):
                                merged["status"] = cand["status"]
                            if cand.get("step_count") is not None:
                                merged["step_count"] = cand["step_count"]
                            refreshed_session = merged
                            break

        call_from_thread = getattr(app_obj, "call_from_thread", None)
        if callable(call_from_thread):
            with contextlib.suppress(AppError, ScreenError, RuntimeError, LookupError):
                call_from_thread(
                    self._on_single_rollback_complete,
                    selected,
                    outcome,
                    refreshed_session,
                )

    def _on_single_rollback_complete(
        self,
        selected: dict[str, Any],
        outcome: Any,
        refreshed_session: dict[str, Any] | None = None,
    ) -> None:
        """Handle single-session recovery rollback completion on the UI thread."""
        self._rollback_in_progress = False
        self._set_rollback_controls_disabled(False)
        if not self.is_mounted:
            return

        sid = str(selected.get("session_id") or "Unknown")
        succeeded = bool(outcome)
        rollback_completed = bool(getattr(outcome, "rollback_completed", succeeded))
        restored_count = int(getattr(outcome, "restored_count", 0) or 0)
        fully_rolled_back = succeeded and rollback_completed

        if not fully_rolled_back:
            updated_sessions: list[dict[str, Any]] = []
            outcome_status = str(getattr(outcome, "session_status", "") or "").strip()
            for sess in self.sessions:
                if str(sess.get("session_id") or "") == sid:
                    if refreshed_session is not None:
                        updated_sessions.append(dict(refreshed_session))
                    elif outcome_status:
                        updated_sessions.append({**sess, "status": outcome_status})
                    else:
                        updated_sessions.append(sess)
                else:
                    updated_sessions.append(sess)
            self.sessions = updated_sessions
            self._refresh_table()

            if restored_count > 0:
                action_scan = getattr(self.app, "action_scan_directory", None)
                if callable(action_scan) and getattr(self.app, "base_dir", None):
                    with contextlib.suppress(
                        AppError, ScreenError, RuntimeError, OSError
                    ):
                        action_scan()

            if not succeeded:
                raw_reason = (
                    getattr(outcome, "message", None) or "Rollback did not complete."
                )
                reason = scrub_user_home_paths(str(raw_reason))
                if restored_count > 0:
                    self.announce(
                        f"Session recovery partially failed for '{sid}' ({restored_count} file(s) restored): {reason} Session files and safety storage preserved."
                    )
                else:
                    self.announce(
                        f"Session recovery failed for '{sid}': {reason} Session files and safety storage preserved."
                    )
            else:
                self.announce(
                    f"Partially rolled back session '{sid}' ({restored_count} file(s) restored). Remaining conflicted items kept in recovery."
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
            self.dismiss(
                RecoveryResult(
                    "rollback",
                    session=selected,
                    sessions=[],
                    handled=True,
                )
            )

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

    def _is_preflight_ui_active(self) -> bool:
        """Return True while the modal is attached and not being pruned."""
        return bool(self.is_attached and not getattr(self, "_pruning", False))

    def on_unmount(self) -> None:
        """Cancel any pending debounced search timer and pre-flight workers on unmount."""
        self._preflight_generation += 1
        timer = self._search_debounce_timer
        if timer is not None:
            timer.stop()
            self._search_debounce_timer = None
        with contextlib.suppress(AppError, ScreenError, RuntimeError, LookupError):
            self.workers.cancel_group(self, "rollback-preflight")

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

    @work(thread=True, exclusive=True, group="rollback-preflight")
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

        if (
            not self._is_preflight_ui_active()
            or generation != self._preflight_generation
        ):
            return
        try:
            app_obj = self.app
        except (AppError, ScreenError, RuntimeError, LookupError):
            return
        if app_obj is not None and hasattr(app_obj, "call_from_thread"):
            with contextlib.suppress(
                QueryError, AppError, ScreenError, RuntimeError, LookupError
            ):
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
        if (
            not self._is_preflight_ui_active()
            or generation != self._preflight_generation
        ):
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
        if not self._is_preflight_ui_active():
            return
        try:
            dt = self.query_one("#rollback-items-table", DataTable)
        except (QueryError, AppError, ScreenError):
            return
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
            with contextlib.suppress(
                CellDoesNotExist,
                QueryError,
                LookupError,
                ValueError,
                TypeError,
                RuntimeError,
                AttributeError,
            ):
                row_key, _ = dt.coordinate_to_cell_key(Coordinate(dt.cursor_row, 0))
                if row_key and row_key.value:
                    self._toggle_item_by_key(str(row_key.value))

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


class RollbackErrorModal(ResponsiveModalScreen[dict[str, Any] | None]):
    """Modal dialog displaying classified rollback errors, remediation guidance, and recovery handoff actions."""

    HELP_URL = f"{TROUBLESHOOTING_URL}#session-recovery"

    BINDINGS = [
        Binding("escape", "close", "Close error dialog", show=True),
        Binding("question_mark", "open_help_overlay(True)", "Help", show=False),
        Binding("f1", "open_help_overlay(False)", "Help", show=False),
    ]

    MODAL_CSS = """
    .error-box {
        border: thick $error;
        max-width: 88;
    }
    .modal-title {
        color: $error;
    }
    .error-cause {
        color: $warning;
        text-style: bold;
        margin-top: 1;
    }
    .error-counts {
        color: $text-muted;
        margin-top: 0;
    }
    .error-text {
        margin-top: 1;
        margin-bottom: 1;
        color: $text;
    }
    .error-remediation {
        margin-bottom: 1;
        padding: 0 1;
        border: solid $warning;
        color: $text;
    }
    .recovery-actions-row {
        width: 100%;
        height: auto;
        margin-bottom: 1;
        layout: grid;
        grid-size: 2;
        grid-columns: 1fr 1fr;
        grid-gutter: 0 1;
    }
    .recovery-actions-row Button {
        width: 100%;
        min-width: 0;
        margin: 0;
    }
    .button-row {
        width: 100%;
        height: auto;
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
    Button:focus {
        border: heavy $accent;
        text-style: bold;
    }
    RollbackErrorModal {
        background: rgba(0, 0, 0, 0.7);
        &.compact .error-box, &.narrow .error-box {
            max-height: 96%;
            padding: 0 1;
        }
        &.compact .error-cause, &.compact .error-text, &.compact .error-remediation {
            margin-top: 0;
            margin-bottom: 0;
        }
        &.compact .error-remediation {
            border: none;
            padding: 0;
        }
        &.compact .recovery-actions-row {
            margin-bottom: 0;
        }
        &.narrow .recovery-actions-row, &.narrow .button-row {
            grid-size: 2;
            grid-columns: 1fr 1fr;
        }
        &.compact .recovery-actions-row Button, &.compact .button-row Button {
            height: 1;
            min-height: 1;
            border: none;
            padding: 0 1;
        }
        &.narrow .recovery-actions-row Button, &.narrow .button-row Button {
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
        *,
        session_id: str | None = None,
        outcome: Any = None,
    ):
        super().__init__()
        from app.core.path_utils import scrub_user_home_paths
        from app.core.recovery_errors import (
            classify_rollback_error,
            get_classification_for_code,
        )

        self.error_title = title
        self.session_id = session_id
        self.outcome = outcome
        raw_message = (
            error_message
            or (
                outcome.format_failure_message()
                if outcome is not None and hasattr(outcome, "format_failure_message")
                else ""
            )
            or ""
        )
        self.error_message = scrub_user_home_paths(raw_message) if raw_message else ""
        self.settings = settings
        self.help_url = f"{TROUBLESHOOTING_URL}#session-recovery"
        self.last_exported_diagnostics_path: str | None = None
        self._diagnostics_export_in_flight: bool = False

        missing_count = int(getattr(outcome, "missing_count", 0) or 0)
        outcome_code = getattr(outcome, "failure_code", None)
        if isinstance(outcome_code, str) and outcome_code.strip():
            classification = get_classification_for_code(
                outcome_code, context="rollback"
            )
        else:
            classification = classify_rollback_error(
                raw_message, missing_count=missing_count
            )
        self.failure_code = classification.code
        self.failure_category = str(
            getattr(outcome, "failure_category", None) or classification.category
        )
        self.remediation = str(
            getattr(outcome, "remediation", None) or classification.remediation
        )
        raw_steps = getattr(outcome, "remediation_steps", None)
        self.remediation_steps: tuple[str, ...] = (
            tuple(raw_steps)
            if isinstance(raw_steps, (list, tuple)) and raw_steps
            else classification.remediation_steps
        )

    def _format_counts_summary(self) -> str:
        """Return a concise summary of partial restoration counts when outcome is available."""
        if self.outcome is None:
            return ""
        restored = int(getattr(self.outcome, "restored_count", 0) or 0)
        failed = int(getattr(self.outcome, "failed_count", 0) or 0)
        missing = int(getattr(self.outcome, "missing_count", 0) or 0)
        trashed = int(getattr(self.outcome, "trashed_remaining", 0) or 0)
        parts = [f"Restored: {restored}", f"Failed: {failed}"]
        if missing > 0:
            parts.append(f"Missing: {missing}")
        if trashed > 0:
            parts.append(f"In OS Trash: {trashed}")
        return " | ".join(parts)

    def compose(self) -> ComposeResult:
        """Compose error modal widgets with classified guidance and recovery handoff controls."""
        with ModalBox(classes="error-box modal-box"):
            yield Heading(
                self.error_title, level=1, classes="modal-title", id="error-title"
            )
            with Vertical(classes="modal-body"):
                yield Label(
                    f"Cause: {self.failure_category} [{self.failure_code}]",
                    classes="error-cause",
                    id="lbl-error-category",
                    markup=False,
                )
                counts_summary = self._format_counts_summary()
                if counts_summary:
                    yield Label(
                        counts_summary,
                        classes="error-counts",
                        id="lbl-error-counts",
                    )
                yield Label(
                    self.error_message,
                    classes="error-text",
                    id="lbl-error-message",
                    markup=False,
                )
                remediation_lines = [f"Next steps: {self.remediation}"]
                for idx, step in enumerate(self.remediation_steps, start=1):
                    remediation_lines.append(f"  {idx}. {step}")
                yield Static(
                    "\n".join(remediation_lines),
                    classes="error-remediation",
                    id="lbl-error-remediation",
                    markup=False,
                )

            can_handoff = bool(self.session_id)
            with Horizontal(classes="recovery-actions-row"):
                btn_skip_missing = Button(
                    "Retry Skipping Missing",
                    id="btn-retry-skip-missing",
                    variant="warning",
                    disabled=not can_handoff,
                )
                btn_skip_missing.tooltip = (
                    "Re-run undo while skipping missing target files"
                    if can_handoff
                    else "Session context unavailable for direct retry"
                )
                yield btn_skip_missing

                btn_selective = Button(
                    "Review Selective Undo",
                    id="btn-review-selective-undo",
                    variant="success",
                    disabled=not can_handoff,
                )
                btn_selective.tooltip = (
                    "Open pre-flight undo review with clean unmodified files pre-selected"
                    if can_handoff
                    else "Session context unavailable for selective undo review"
                )
                yield btn_selective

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
        self.announce(
            f"Error dialog: {self.error_title}. Cause: {self.failure_category}."
        )

    def _build_scrubbed_diagnostics_payload(self, settings_obj: Any) -> str:
        """Build a redacted diagnostic report from error context and ``settings.LOG_FILE``."""
        from app.core.diagnostics import build_scrubbed_diagnostics_payload

        summary_parts = [
            f"Cause: {self.failure_category} [{self.failure_code}]",
            str(self.error_message or ""),
            f"Remediation: {self.remediation}",
        ]
        counts_summary = self._format_counts_summary()
        if counts_summary:
            summary_parts.insert(1, counts_summary)

        payload, _ = build_scrubbed_diagnostics_payload(
            settings=settings_obj,
            report_title="Sortify Undo Diagnostic Report",
            event_title=str(self.error_title or "Undo Failed"),
            error_summary="\n".join(part for part in summary_parts if part),
        )
        return payload

    def _write_secure_diagnostic_file(self, payload: str, app_obj: Any) -> str:
        """Write diagnostic payload with ``0o600`` permissions across fallback directories."""
        from app.core.diagnostics import write_secure_diagnostic_file

        _ = app_obj
        resolved_app_dir: Path | None = None
        try:
            resolved_app_dir = Path(get_app_dir())
        except (OSError, ValueError, RuntimeError):
            resolved_app_dir = None
        return write_secure_diagnostic_file(payload, app_dir=resolved_app_dir)

    @on(Button.Pressed, "#btn-retry-skip-missing")
    def action_retry_skip_missing(self) -> None:
        """Hand off to re-run session rollback with missing targets skipped."""
        if not self.session_id:
            self.dismiss(None)
            return
        self.dismiss({"action": "retry_skip_missing", "session_id": self.session_id})

    @on(Button.Pressed, "#btn-review-selective-undo")
    def action_review_selective_undo(self) -> None:
        """Hand off to RollbackConfirmModal with clean steps pre-selected."""
        if not self.session_id:
            self.dismiss(None)
            return
        self.dismiss({"action": "review_selective_undo", "session_id": self.session_id})

    @on(Button.Pressed, "#btn-export-diagnostics")
    async def action_export_diagnostics(self) -> str | None:
        """Export scrubbed diagnostic log report with ``0o600`` permissions."""
        if getattr(self, "_diagnostics_export_in_flight", False):
            return None
        self._diagnostics_export_in_flight = True
        try:
            app_obj = self._resolve_app_instance()
            settings_obj = getattr(self, "settings", None) or getattr(
                app_obj, "settings", None
            )
            payload = await asyncio.to_thread(
                self._build_scrubbed_diagnostics_payload, settings_obj
            )
            out_path = await asyncio.to_thread(
                self._write_secure_diagnostic_file, payload, app_obj
            )
        except OSError as exc:
            err_msg = f"Failed to export diagnostics: {exc}"
            notify(err_msg, type="error")
            self.announce(err_msg, priority="assertive")
            return None
        finally:
            self._diagnostics_export_in_flight = False
        self.last_exported_diagnostics_path = out_path
        notify(f"Exported scrubbed diagnostics: {out_path}", type="positive")
        self.announce(f"Exported scrubbed diagnostics: {out_path}")
        return out_path

    @on(Button.Pressed, "#btn-close-error")
    def action_close(self) -> None:
        """Dismiss error modal dialog."""
        self.dismiss(None)


class HistoryModal(ResponsiveModalScreen[dict[str, Any] | None]):
    """Modal dialog for inspecting session history timelines, searching moved files, exporting audit logs, and undoing sessions."""

    CHARACTER_ONLY_ACTIONS: ClassVar[frozenset[str]] = frozenset({"focus_search"})

    BINDINGS = [
        Binding("escape", "cancel", "Cancel dialog", show=True),
        Binding("slash", "focus_search", "Search moves", show=False),
        Binding("question_mark", "open_help_overlay(True)", "Help", show=False),
        Binding("f1", "open_help_overlay(False)", "Help", show=False),
    ]

    _MOVE_STATE_BADGES: dict[str, tuple[str, str]] = {
        "verified": ("Verified", "bold green"),
        "done": ("Moved", "green"),
        "intent": ("Pending", "yellow"),
        "failed": ("Failed", "bold red"),
        "exported_to_trash": ("OS Trash", "magenta"),
    }

    MODAL_CSS = """
    .history-modal-box {
        width: 96%;
        max-width: 132;
        min-width: 40;
        height: 92%;
        max-height: 92%;
    }
    .modal-body {
        height: 1fr;
    }
    .modal-subtitle {
        color: $text-muted;
        margin-bottom: 1;
    }
    .history-filter-row {
        width: 100%;
        height: auto;
        margin-bottom: 1;
        layout: horizontal;
    }
    #history-search-input {
        width: 2fr;
        margin-right: 1;
    }
    #history-status-filter {
        width: 1fr;
    }
    .history-content-split {
        height: 1fr;
        min-height: 10;
        layout: horizontal;
    }
    #history-table-pane {
        width: 48%;
        height: 100%;
        min-height: 7;
        border: solid $primary;
        margin-right: 1;
    }
    #history-sessions-table {
        width: 100%;
        height: 1fr;
        min-height: 4;
    }
    #history-detail-pane {
        width: 52%;
        height: 100%;
        min-height: 10;
        border: solid $secondary;
        padding: 0 1;
    }
    .details-box {
        margin-top: 0;
        margin-bottom: 0;
        padding: 0 1;
        background: $boost;
        color: $text;
        height: auto;
    }
    .history-moves-header {
        text-style: bold;
        color: $accent;
        margin-top: 0;
        margin-bottom: 0;
    }
    #history-moves-table {
        width: 100%;
        height: 1fr;
        min-height: 4;
    }
    .history-export-row {
        width: 100%;
        height: auto;
        margin-top: 0;
        layout: horizontal;
    }
    #select-history-export-scope {
        width: 24;
        margin-right: 1;
    }
    #input-history-path {
        width: 1fr;
        margin-right: 1;
    }
    #select-history-format {
        width: 25;
    }
    #lbl-rollback-status {
        height: auto;
    }
    .button-row {
        dock: bottom;
        width: 100%;
        margin-top: 1;
        layout: grid;
        grid-size: 3;
        grid-columns: 1fr 1fr 1fr;
        grid-gutter: 0 1;
        height: auto;
    }
    .button-row Button {
        width: 100%;
        min-width: 0;
        margin: 0;
    }
    Button:focus, Input:focus, Select:focus, DataTable:focus {
        border: heavy $accent;
        text-style: bold;
    }
    #history-table-pane:focus-within {
        border: heavy $accent;
    }
    #history-sessions-table:focus {
        border: none;
    }
    HistoryModal {
        &.compact .history-modal-box, &.narrow .history-modal-box {
            padding: 0 1;
            width: 98%;
            height: 96%;
            max-height: 96%;
        }
        &.compact .modal-title {
            margin-bottom: 0;
        }
        &.compact .modal-subtitle {
            margin-bottom: 0;
        }
        &.compact .history-filter-row {
            margin-bottom: 0;
        }
        &.compact .details-box {
            margin-top: 0;
            margin-bottom: 0;
            border: none;
        }
        &.compact .history-content-split {
            height: auto;
            min-height: 10;
        }
        &.compact #history-table-pane {
            height: 10;
            min-height: 7;
        }
        &.compact #history-detail-pane {
            height: auto;
            min-height: 10;
        }
        &.compact #history-moves-table {
            height: 5;
            min-height: 4;
        }
        &.narrow .history-filter-row {
            layout: vertical;
        }
        &.narrow #history-search-input {
            width: 100%;
            margin-right: 0;
        }
        &.narrow #history-status-filter {
            width: 100%;
        }
        &.narrow .history-content-split {
            layout: vertical;
            height: auto;
            min-height: 14;
        }
        &.narrow #history-table-pane {
            width: 100%;
            height: 7;
            min-height: 6;
            margin-right: 0;
            margin-bottom: 0;
        }
        &.narrow #history-detail-pane {
            width: 100%;
            height: auto;
            min-height: 10;
        }
        &.narrow #history-moves-table {
            height: 5;
            min-height: 4;
        }
        &.narrow .history-export-row {
            layout: vertical;
            margin-top: 0;
        }
        &.narrow #select-history-export-scope,
        &.narrow #input-history-path,
        &.narrow #select-history-format {
            width: 100%;
            margin-right: 0;
        }
        &.compact .button-row {
            margin-top: 0;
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

    @staticmethod
    def _filter_visible_sessions(
        sessions: list[dict[str, Any]] | None,
    ) -> list[dict[str, Any]]:
        """Exclude internal ``undo_snapshot`` rows from user-facing session lists."""
        return [
            s
            for s in (sessions or [])
            if str(s.get("status") or "").strip().lower() != "undo_snapshot"
        ]

    @staticmethod
    def _format_session_timestamp(session: dict[str, Any]) -> str:
        """Format a session timestamp in local time, falling back to ``created_at`` or ``N/A``."""
        raw_ts = session.get("timestamp")
        if isinstance(raw_ts, (int, float)) and raw_ts > 0:
            try:
                return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(float(raw_ts)))
            except (OSError, OverflowError, ValueError):
                pass
        created = session.get("created_at")
        if created:
            return str(created)
        return "N/A"

    @classmethod
    def _format_move_state_badge(cls, state: str, *, is_match: bool = False) -> str:
        """Format a read-only move state cell with optional search-match indicator."""
        norm = str(state or "done").strip().lower()
        label, style = cls._MOVE_STATE_BADGES.get(norm, (norm.upper(), "dim"))
        prefix = "[bold yellow]* [/bold yellow]" if is_match else ""
        return f"{prefix}[{style}]{label}[/{style}]"

    @staticmethod
    def _compact_move_path(raw_path: str, base_dir: str) -> str:
        """Shorten paths under ``base_dir`` to relative paths for compact table display."""
        if not raw_path or not base_dir:
            return raw_path
        with contextlib.suppress(ValueError):
            rel = os.path.relpath(raw_path, base_dir)
            if not rel.startswith(".."):
                return rel
        return raw_path

    @classmethod
    def _format_highlighted_path(
        cls,
        raw_path: str,
        base_dir: str,
        query: str,
    ) -> str:
        """Escape path markup and highlight case-insensitive matches of ``query``."""

        def _escape_segment(segment: str, *, before_tag: bool) -> str:
            escaped = re.sub(
                r"(\\*)(\[)",
                lambda m: m.group(1) * 2 + r"\[",
                segment,
            )
            if before_tag:
                trailing_bs = len(escaped) - len(escaped.rstrip("\\"))
                if trailing_bs:
                    escaped += "\\" * trailing_bs
            return escaped

        display_path = cls._compact_move_path(str(raw_path or ""), base_dir)
        needle = (query or "").strip()
        if not needle:
            return _escape_segment(display_path, before_tag=False)
        lower_text = display_path.replace("\\", "/").lower()
        lower_needle = needle.replace("\\", "/").lower()
        if lower_needle not in lower_text:
            return _escape_segment(display_path, before_tag=False)
        parts: list[str] = []
        pos = 0
        n_len = len(needle)
        while True:
            idx = lower_text.find(lower_needle, pos)
            if idx < 0:
                parts.append(_escape_segment(display_path[pos:], before_tag=False))
                break
            if idx > pos:
                parts.append(_escape_segment(display_path[pos:idx], before_tag=True))
            matched_chunk = _escape_segment(
                display_path[idx : idx + n_len], before_tag=True
            )
            parts.append(
                f"[bold black on yellow]{matched_chunk}[/bold black on yellow]"
            )
            pos = idx + n_len
        return "".join(parts)

    def __init__(
        self,
        sessions: list[dict[str, Any]] | None = None,
        base_dir: str = "",
    ):
        super().__init__()
        self._sessions_loading: bool = sessions is None
        self._sessions_generation: int = 0
        self.sessions = (
            [] if sessions is None else self._filter_visible_sessions(sessions)
        )
        self.filtered_sessions: list[dict[str, Any]] = list(self.sessions)
        self.selected_session_id: str | None = None
        self.has_mutations: bool = False
        self.base_dir = base_dir
        self._default_export_dir = Path(get_app_dir()) / "exports"
        self._rollback_in_progress = False
        self._rollback_pipeline: Any = None
        self._search_query: str = ""
        self._status_filter: str = "ALL"
        self._search_match_counts_by_session: dict[str, int] | None = None
        self._session_moves_cache: dict[str, list[dict[str, Any]]] = {}
        self._search_debounce_timer: Any = None
        self._search_generation: int = 0
        self._moves_generation: int = 0
        self._rebuilding_sessions_table: bool = False

    def compose(self) -> ComposeResult:
        """Compose master-detail session timeline, move inspector, search bar, and audit export controls."""
        default_csv_path = str(self._default_export_dir / "audit_log.csv")
        with ModalBox(classes="history-modal-box modal-box"):
            yield Heading(
                "Session History & Undo Controls [Ctrl+Y]",
                level=1,
                classes="modal-title",
                id="modal-title",
            )
            yield Label(
                "Browse sorting sessions chronologically, search moved files across runs, inspect moves, or undo:",
                classes="modal-subtitle",
            )
            with Vertical(classes="modal-body"):
                with Horizontal(classes="history-filter-row"):
                    inp_search = Input(
                        placeholder="Search moved files by name or path... (/)",
                        id="history-search-input",
                    )
                    inp_search.tooltip = "Search moved file paths across historical sessions (press / to focus)"
                    yield inp_search

                    status_select = Select(
                        [
                            ("All Statuses", "ALL"),
                            ("Completed", "completed"),
                            ("Cancelled", "cancelled"),
                            ("Partially Rolled Back", "partially_rolled_back"),
                            ("Rolled Back", "rolled_back"),
                            ("Abandoned", "abandoned"),
                            ("Failed", "failed"),
                            ("Active / Uncommitted", "unfinished"),
                        ],
                        value="ALL",
                        id="history-status-filter",
                        allow_blank=False,
                    )
                    status_select.tooltip = "Filter session timeline by session status"
                    yield status_select

                with Horizontal(classes="history-content-split"):
                    with Vertical(id="history-table-pane"):
                        dt_sessions = DataTable(id="history-sessions-table")
                        dt_sessions.cursor_type = "row"
                        dt_sessions.tooltip = (
                            "Chronological timeline of sorting sessions (newest first)"
                        )
                        yield dt_sessions

                    with Vertical(id="history-detail-pane"):
                        lbl_details = Label(
                            "Select a session to view details.",
                            id="lbl-session-details",
                            classes="details-box",
                        )
                        lbl_details.tooltip = (
                            "Metadata summary for the selected session"
                        )
                        yield lbl_details

                        moves_heading = Heading(
                            "Recorded File Moves (Read-Only)",
                            level=2,
                            classes="history-moves-header",
                            id="history-moves-header",
                        )
                        moves_heading.tooltip = (
                            "Itemized read-only move records for the selected session"
                        )
                        yield moves_heading

                        dt_moves = DataTable(id="history-moves-table")
                        dt_moves.cursor_type = "row"
                        dt_moves.tooltip = "Read-only table of moved files recorded for the selected session"
                        yield dt_moves

                with Horizontal(classes="history-export-row"):
                    scope_select = Select(
                        [
                            ("Selected Session", "selected"),
                            ("All Sessions", "all"),
                        ],
                        value="selected",
                        id="select-history-export-scope",
                        allow_blank=False,
                    )
                    scope_select.tooltip = (
                        "Choose whether to export the selected session or all sessions"
                    )
                    yield scope_select

                    inp_path = Input(
                        value=default_csv_path,
                        placeholder=f"Enter export path (e.g. {default_csv_path})...",
                        id="input-history-path",
                    )
                    inp_path.tooltip = (
                        "Enter external output path for exported session audit file"
                    )
                    yield inp_path

                    fmt_select = Select(
                        [
                            ("CSV Format (*.csv)", "csv"),
                            ("JSON Format (*.json)", "json"),
                        ],
                        value="csv",
                        id="select-history-format",
                        allow_blank=False,
                    )
                    fmt_select.tooltip = "Select audit log output format"
                    yield fmt_select

                yield Label("", id="lbl-rollback-status")

            with Horizontal(classes="button-row"):
                btn_cancel = Button("Cancel", id="btn-cancel", variant="default")
                btn_cancel.tooltip = "Close session history dialog"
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
                    "Export audit log file for selected session or all sessions"
                )
                yield btn_export

    def on_mount(self) -> None:
        """Initialize timeline and move detail tables, select newest session, and focus timeline."""
        super().on_mount()
        dt_sessions = self.query_one("#history-sessions-table", DataTable)
        dt_sessions.add_columns(
            "Timestamp",
            "Session",
            "Status",
            "Files",
            "Base Directory",
        )
        dt_moves = self.query_one("#history-moves-table", DataTable)
        dt_moves.add_columns(
            "Step",
            "State",
            "Original Path",
            "Sorted Path",
        )
        if self._sessions_loading:
            self._update_selected_session_view(None)
            self._sessions_generation += 1
            self._load_sessions_worker(self._sessions_generation)
        else:
            self._rebuild_sessions_table()
        dt_sessions.focus()
        self.announce("Opened session history timeline and undo modal dialog.")

    @work(thread=True, exclusive=True, group="history-sessions")
    def _load_sessions_worker(self, generation: int) -> None:
        """Load historical session summaries off the UI thread."""
        from app.core.db_conn import DB_ERRORS
        from app.core.session_catalog import list_sessions

        loaded: list[dict[str, Any]] = []
        error_msg: str | None = None
        try:
            loaded = list_sessions()
        except (*DB_ERRORS, OSError, RuntimeError, ValueError, TypeError) as exc:
            logger.debug("Failed to load session history in worker: %s", exc)
            error_msg = str(exc)

        if not (self.is_mounted or self.is_attached):
            return
        try:
            app_obj = self.app
        except (AppError, ScreenError, RuntimeError, LookupError):
            return
        if app_obj is not None and getattr(app_obj, "call_from_thread", None):
            with contextlib.suppress(AppError, ScreenError, RuntimeError, LookupError):
                app_obj.call_from_thread(
                    self._apply_loaded_sessions,
                    generation,
                    loaded,
                    error_msg,
                )

    def _apply_loaded_sessions(
        self,
        generation: int,
        loaded_sessions: list[dict[str, Any]],
        error_msg: str | None = None,
    ) -> None:
        """Apply asynchronously loaded session summaries on the UI thread."""
        if (
            not (self.is_mounted and self.is_attached)
            or generation != self._sessions_generation
        ):
            return
        self._sessions_loading = False
        if error_msg is not None:
            with contextlib.suppress(QueryError, AppError, ScreenError):
                self.query_one("#lbl-session-details", Label).update(
                    f"Failed to load session history: {error_msg}"
                )
            self.announce(f"Failed to load session history: {error_msg}")
            return
        self.sessions = self._filter_visible_sessions(loaded_sessions)
        self._rebuild_sessions_table(preferred_sid=self.selected_session_id)
        if self._search_query:
            self._execute_move_search(self._search_query)

    def on_unmount(self) -> None:
        """Cancel any pending debounced search timer and clear cached moves on unmount."""
        self._sessions_generation += 1
        self._search_generation += 1
        self._moves_generation += 1
        timer = self._search_debounce_timer
        if timer is not None:
            timer.stop()
            self._search_debounce_timer = None
        self._session_moves_cache.clear()

    def action_focus_search(self) -> None:
        """Focus the move search input when '/' is pressed."""
        with contextlib.suppress(QueryError, AppError, ScreenError):
            self.query_one("#history-search-input", Input).focus()

    def _find_session(self, session_id: str | None) -> dict[str, Any] | None:
        if not session_id:
            return None
        for s in self.sessions:
            if str(s.get("session_id") or "") == str(session_id):
                return s
        return None

    def _session_matches_status_filter(self, session: dict[str, Any]) -> bool:
        flt = self._status_filter
        if not flt or flt == "ALL":
            return True
        st = str(session.get("status") or "completed").strip().lower()
        if flt == "unfinished":
            return st in ("active", "uncommitted")
        return st == flt

    def _rebuild_sessions_table(self, preferred_sid: str | None = None) -> None:
        """Filter sessions, repopulate the timeline table, and select a session row."""
        try:
            dt = self.query_one("#history-sessions-table", DataTable)
        except (QueryError, AppError, ScreenError):
            return

        match_counts = self._search_match_counts_by_session
        visible: list[dict[str, Any]] = []
        for s in self.sessions:
            if not self._session_matches_status_filter(s):
                continue
            sid = str(s.get("session_id") or "")
            if match_counts is not None and match_counts.get(sid, 0) <= 0:
                continue
            visible.append(s)
        self.filtered_sessions = visible

        self._rebuilding_sessions_table = True
        try:
            dt.clear()
            for s in visible:
                sid = str(s.get("session_id") or "unknown")
                ts_str = self._format_session_timestamp(s)
                short_sid = f"{sid[:8]}..." if len(sid) > 8 else sid
                status_str = str(s.get("status") or "completed").upper()
                step_cnt = int(s.get("step_count") or s.get("file_count") or 0)
                trashed_cnt = int(s.get("trashed_count") or 0)
                files_str = (
                    f"{step_cnt} (+{trashed_cnt} trash)"
                    if trashed_cnt > 0
                    else str(step_cnt)
                )
                b_dir = str(s.get("base_dir") or "N/A")
                dt.add_row(
                    escape_textual_markup(ts_str),
                    escape_textual_markup(short_sid),
                    escape_textual_markup(status_str),
                    escape_textual_markup(files_str),
                    escape_textual_markup(b_dir),
                    key=sid,
                )

            target_sid = preferred_sid or self.selected_session_id
            visible_sids = [str(s.get("session_id") or "") for s in visible]
            if target_sid and target_sid in visible_sids:
                row_idx = visible_sids.index(target_sid)
                dt.move_cursor(row=row_idx, animate=False)
                chosen_sid: str | None = target_sid
            elif visible_sids:
                dt.move_cursor(row=0, animate=False)
                chosen_sid = visible_sids[0]
            else:
                chosen_sid = None
        finally:
            self._rebuilding_sessions_table = False

        self.selected_session_id = chosen_sid
        self._update_selected_session_view(chosen_sid)

    def select_session(self, session_id: str) -> bool:
        """Select ``session_id`` in the timeline table and refresh the detail pane."""
        sid = str(session_id or "")
        visible_sids = [str(s.get("session_id") or "") for s in self.filtered_sessions]
        if sid not in visible_sids:
            return False
        row_idx = visible_sids.index(sid)
        with contextlib.suppress(QueryError, AppError, ScreenError):
            dt = self.query_one("#history-sessions-table", DataTable)
            self._rebuilding_sessions_table = True
            try:
                dt.move_cursor(row=row_idx, animate=False)
            finally:
                self._rebuilding_sessions_table = False
        self.selected_session_id = sid
        self._update_selected_session_view(sid)
        return True

    @on(DataTable.RowHighlighted, "#history-sessions-table")
    def _on_session_row_highlighted(self, event: DataTable.RowHighlighted) -> None:
        if self._rebuilding_sessions_table:
            return
        row_key = event.row_key.value if event.row_key is not None else None
        if not row_key:
            return
        sid = str(row_key)
        if sid != self.selected_session_id:
            self.selected_session_id = sid
            self._update_selected_session_view(sid)

    @on(DataTable.RowSelected, "#history-sessions-table")
    def _on_session_row_selected(self, event: DataTable.RowSelected) -> None:
        row_key = event.row_key.value if event.row_key is not None else None
        if not row_key:
            return
        sid = str(row_key)
        self.selected_session_id = sid
        self._update_selected_session_view(sid)

    @on(Select.Changed, "#history-status-filter")
    def _on_status_filter_changed(self, event: Select.Changed) -> None:
        self._status_filter = str(event.value or "ALL")
        self._rebuild_sessions_table(preferred_sid=self.selected_session_id)

    @on(Input.Changed, "#history-search-input")
    def _on_search_input_changed(self, event: Input.Changed) -> None:
        timer = self._search_debounce_timer
        if timer is not None:
            timer.stop()
            self._search_debounce_timer = None
        pending_query = str(event.value or "").strip()

        def _trigger_search() -> None:
            self._search_debounce_timer = None
            if not self.is_mounted:
                return
            self._execute_move_search(pending_query)

        self._search_debounce_timer = self.set_timer(0.15, _trigger_search)

    def _collect_search_db_paths(self) -> tuple[str, ...]:
        paths: list[str] = []
        seen: set[str] = set()
        for s in self.sessions:
            raw_p = s.get("history_db_path")
            if isinstance(raw_p, str) and raw_p and raw_p not in seen:
                seen.add(raw_p)
                paths.append(raw_p)
        return tuple(paths)

    def _execute_move_search(self, query: str) -> None:
        """Run or clear cross-session move path search."""
        self._search_query = query
        self._search_generation += 1
        generation = self._search_generation

        if not query:
            self._search_match_counts_by_session = None
            self._rebuild_sessions_table(preferred_sid=self.selected_session_id)
            return

        db_paths = self._collect_search_db_paths()
        session_ids = tuple(
            str(s.get("session_id") or "") for s in self.sessions if s.get("session_id")
        )
        self._run_move_search_worker(generation, query, db_paths, session_ids)

    @work(thread=True, exclusive=True, group="history-search")
    def _run_move_search_worker(
        self,
        generation: int,
        query: str,
        db_paths: tuple[str, ...],
        session_ids: tuple[str, ...],
    ) -> None:
        """Count matching canonical ``moves`` (with legacy fallback) off the UI thread."""
        from app.core.session_catalog import count_session_moves

        combined: dict[str, int] = {}
        try:
            if db_paths:
                for db_p in db_paths:
                    part = count_session_moves(
                        query,
                        history_db_path=db_p,
                        session_ids=session_ids,
                    )
                    for sid, count in part.items():
                        if count > 0:
                            combined[sid] = combined.get(sid, 0) + count
            else:
                combined = count_session_moves(
                    query,
                    session_ids=session_ids if session_ids else None,
                )
        except (OSError, RuntimeError, ValueError, TypeError) as exc:
            logger.debug("History move search failed: %s", exc)
            combined = {}

        if not (self.is_mounted or self.is_attached):
            return
        try:
            app_obj = self.app
        except (AppError, ScreenError, RuntimeError, LookupError):
            return
        if app_obj is not None and getattr(app_obj, "call_from_thread", None):
            with contextlib.suppress(AppError, ScreenError, RuntimeError, LookupError):
                app_obj.call_from_thread(
                    self._apply_search_result,
                    generation,
                    query,
                    combined,
                )

    def _apply_search_result(
        self,
        generation: int,
        query: str,
        match_counts_by_session: dict[str, int],
    ) -> None:
        """Apply background move search counts on the UI thread."""
        if (
            not (self.is_mounted and self.is_attached)
            or generation != self._search_generation
        ):
            return
        self._search_match_counts_by_session = match_counts_by_session
        self._rebuild_sessions_table(preferred_sid=self.selected_session_id)
        match_sessions = len(self.filtered_sessions)
        visible_sids = {str(s.get("session_id") or "") for s in self.filtered_sessions}
        total_moves = sum(
            count
            for sid, count in match_counts_by_session.items()
            if sid in visible_sids
        )
        self.announce(
            f"Search '{query}' matched {total_moves} move(s) across {match_sessions} session(s)."
        )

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

    @staticmethod
    def _is_session_undoable_summary(session_entry: dict[str, Any] | None) -> bool:
        """Evaluate undo eligibility purely from in-memory session summary fields."""
        if not session_entry or not isinstance(session_entry, dict):
            return False
        if not session_entry.get("session_id"):
            return False
        from app.core.session_catalog import UNDOABLE_SESSION_STATUSES

        status = str(session_entry.get("status") or "").strip().lower()
        if status not in UNDOABLE_SESSION_STATUSES:
            return False
        if status == "completed" and int(session_entry.get("trashed_count") or 0) > 0:
            return True
        return int(session_entry.get("step_count") or 0) > 0

    def _update_selected_session_view(self, session_val: Any) -> None:
        """Update session details label, undo button state, and read-only move detail table."""
        try:
            lbl_details = self.query_one("#lbl-session-details", Label)
            btn_rollback = self.query_one("#btn-rollback-session", Button)
        except (QueryError, AppError, ScreenError):
            return

        if not session_val or session_val in ("none", "all"):
            if self._sessions_loading:
                lbl_details.update("Loading session history...")
            elif self._search_query:
                lbl_details.update(
                    f"No sessions matched search '{self._search_query}'."
                )
            elif not self.sessions:
                lbl_details.update("No historical sessions found.")
            else:
                lbl_details.update("No sessions match the current filter.")
            btn_rollback.disabled = True
            btn_rollback.tooltip = "Select an individual session to enable undo"
            self._populate_moves_table(None, [])
            return

        target = self._find_session(str(session_val))
        if not target:
            lbl_details.update("Session information unavailable.")
            btn_rollback.disabled = True
            self._populate_moves_table(None, [])
            return

        sid = str(target.get("session_id") or "N/A")
        status = str(target.get("status") or "completed")
        b_dir = str(target.get("base_dir") or "N/A")
        step_cnt = int(target.get("step_count") or 0)
        trashed_cnt = int(target.get("trashed_count") or 0)
        ts_str = self._format_session_timestamp(target)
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

        status_lower = status.lower()
        if not self._is_session_undoable_summary(target):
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

        cached_moves = self._session_moves_cache.get(sid)
        if cached_moves is not None:
            self._populate_moves_table(sid, cached_moves)
            return

        self._moves_generation += 1
        generation = self._moves_generation
        self._populate_moves_table(sid, [], loading=True)
        raw_db_path = target.get("history_db_path")
        db_path_str = (
            str(raw_db_path) if isinstance(raw_db_path, str) and raw_db_path else None
        )
        self._load_session_moves_worker(generation, sid, db_path_str)

    @work(thread=True, exclusive=True, group="history-moves")
    def _load_session_moves_worker(
        self,
        generation: int,
        session_id: str,
        history_db_path: str | None,
    ) -> None:
        """Load read-only move records for the selected session off the UI thread."""
        from app.core.session_catalog import get_session_move_details

        try:
            moves = get_session_move_details(
                session_id,
                history_db_path=history_db_path,
            )
        except (OSError, RuntimeError, ValueError, TypeError) as exc:
            logger.debug(
                "Failed to load read-only moves for session %s: %s",
                session_id,
                exc,
            )
            moves = []

        if not (self.is_mounted or self.is_attached):
            return
        try:
            app_obj = self.app
        except (AppError, ScreenError, RuntimeError, LookupError):
            return
        if app_obj is not None and getattr(app_obj, "call_from_thread", None):
            with contextlib.suppress(AppError, ScreenError, RuntimeError, LookupError):
                app_obj.call_from_thread(
                    self._apply_session_moves_result,
                    generation,
                    session_id,
                    moves,
                )

    def _apply_session_moves_result(
        self,
        generation: int,
        session_id: str,
        moves: list[dict[str, Any]],
    ) -> None:
        """Apply loaded move rows on the UI thread, discarding stale worker responses."""
        if not (self.is_mounted and self.is_attached):
            return
        self._session_moves_cache[session_id] = list(moves)
        if (
            generation != self._moves_generation
            or session_id != self.selected_session_id
        ):
            return
        self._populate_moves_table(session_id, moves)

    def _populate_moves_table(
        self,
        session_id: str | None,
        moves: list[dict[str, Any]],
        *,
        loading: bool = False,
    ) -> None:
        """Render read-only move rows in the detail DataTable with search highlighting."""
        try:
            dt_moves = self.query_one("#history-moves-table", DataTable)
            header = self.query_one("#history-moves-header", Heading)
        except (QueryError, AppError, ScreenError):
            return

        dt_moves.clear()
        if not session_id:
            header.update("Recorded File Moves (Read-Only)")
            return
        if loading:
            header.update("Recorded File Moves (Loading...)")
            return

        target = self._find_session(session_id)
        sess_base_dir = str(
            (target or {}).get("base_dir") or self.base_dir or ""
        ).strip()
        query = self._search_query.strip()
        query_norm = query.replace("\\", "/").lower()

        matched_step_ids: set[str] = set()
        if query_norm:
            for item in moves:
                src_s = str(item.get("source_path") or "").replace("\\", "/").lower()
                dst_s = str(item.get("target_path") or "").replace("\\", "/").lower()
                if query_norm in src_s or query_norm in dst_s:
                    matched_step_ids.add(str(item.get("step_id")))

        if query:
            ordered_moves = sorted(
                moves,
                key=lambda item: (
                    0 if str(item.get("step_id")) in matched_step_ids else 1
                ),
            )
            header.update(
                f"Recorded File Moves ({len(matched_step_ids)} of {len(moves)} matching '{query}')"
            )
        else:
            ordered_moves = moves
            header.update(f"Recorded File Moves ({len(moves)} recorded, Read-Only)")

        for item in ordered_moves:
            step_str = str(item.get("step_id", ""))
            is_match = bool(query and step_str in matched_step_ids)
            state_badge = self._format_move_state_badge(
                str(item.get("status") or "done"),
                is_match=is_match,
            )
            src_disp = self._format_highlighted_path(
                str(item.get("source_path") or ""),
                sess_base_dir,
                query,
            )
            dst_disp = self._format_highlighted_path(
                str(item.get("target_path") or ""),
                sess_base_dir,
                query,
            )
            dt_moves.add_row(
                escape_textual_markup(step_str),
                state_badge,
                src_disp,
                dst_disp,
                key=f"{session_id}:{step_str}",
            )

    @on(Button.Pressed, "#btn-export")
    def action_export_audit(self) -> None:
        """Confirm session audit log export and dismiss modal screen."""
        scope_val = "selected"
        with contextlib.suppress(QueryError, AppError, ScreenError):
            scope_val = str(
                self.query_one("#select-history-export-scope", Select).value
                or "selected"
            )

        if scope_val == "all":
            export_session_id = "all"
        else:
            if not self.selected_session_id:
                self.announce("No session selected for audit log export.")
                return
            export_session_id = str(self.selected_session_id)

        path_val = self.query_one("#input-history-path", Input).value.strip()
        if not path_val:
            self.announce("Output file path cannot be empty.")
            return

        format_val = self.query_one("#select-history-format", Select).value or "csv"

        self.dismiss(
            {
                "action": "export",
                "has_mutations": self.has_mutations,
                "session_id": export_session_id,
                "output_path": path_val,
                "format": str(format_val),
            }
        )

    @on(Button.Pressed, "#btn-rollback-session")
    def action_rollback_session(self) -> None:
        """Prompt confirmation and initiate asynchronous session undo."""
        session_val = self.selected_session_id
        if not session_val or session_val in ("none", "all"):
            self.announce("Please select a specific session to undo.")
            return

        target_sess = self._find_session(session_val)

        if not target_sess or not self._is_session_undoable_summary(target_sess):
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

    @work(thread=True, exclusive=True, group="history-rollback")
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
        import sqlite3

        from app.core.db_conn import DB_ERRORS

        try:
            from app.core.pipeline import (
                RollbackOutcome,
                SortPipeline,
                parse_rollback_outcome,
            )
            from app.core.session_catalog import list_sessions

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
            outcome = parse_rollback_outcome(undo_result)
            refreshed_sessions: list[dict[str, Any]] | None = None
            with contextlib.suppress(
                OSError, RuntimeError, ValueError, LookupError, sqlite3.Error
            ):
                refreshed_sessions = list_sessions()

            if not (self.is_mounted or self.is_attached):
                return
            if outcome.succeeded:
                if app_obj and getattr(app_obj, "call_from_thread", None):
                    with contextlib.suppress(
                        AppError, ScreenError, RuntimeError, LookupError
                    ):
                        app_obj.call_from_thread(
                            self._on_rollback_success,
                            session_id,
                            outcome.restored_count,
                            outcome.trashed_remaining,
                            outcome.missing_count,
                            refreshed_sessions,
                        )
                else:
                    self._on_rollback_success(
                        session_id,
                        outcome.restored_count,
                        outcome.trashed_remaining,
                        outcome.missing_count,
                        refreshed_sessions,
                    )
            elif app_obj and getattr(app_obj, "call_from_thread", None):
                with contextlib.suppress(
                    AppError, ScreenError, RuntimeError, LookupError
                ):
                    app_obj.call_from_thread(
                        self._on_rollback_failure,
                        session_id,
                        outcome,
                        refreshed_sessions,
                    )
            else:
                self._on_rollback_failure(session_id, outcome, refreshed_sessions)
        except (
            SortifyBaseError,
            *DB_ERRORS,
            sqlite3.Error,
            OSError,
            ValueError,
            TypeError,
            RuntimeError,
            LookupError,
        ) as err:
            if not (self.is_mounted or self.is_attached):
                return
            from app.core.pipeline import RollbackOutcome

            err_outcome = RollbackOutcome.from_exception(err)
            if app_obj and getattr(app_obj, "call_from_thread", None):
                with contextlib.suppress(
                    AppError, ScreenError, RuntimeError, LookupError
                ):
                    app_obj.call_from_thread(
                        self._on_rollback_failure, session_id, err_outcome, None
                    )
            else:
                self._on_rollback_failure(session_id, err_outcome, None)
        finally:
            self._rollback_pipeline = None

    def _apply_rollback_session_refresh(
        self,
        session_id: str,
        *,
        restored_count: int,
        refreshed_sessions: list[dict[str, Any]] | None,
        outcome_status: str = "",
    ) -> None:
        """Refresh sessions table, move cache, active search, and mutation flag on UI thread."""
        prev_sess = self._find_session(session_id)
        prev_status = (
            str(prev_sess.get("status") or "").strip().lower()
            if prev_sess is not None
            else None
        )
        prev_steps = (
            int(prev_sess.get("step_count") or 0) if prev_sess is not None else None
        )

        if refreshed_sessions is not None:
            self.sessions = self._filter_visible_sessions(refreshed_sessions)
        self._session_moves_cache.pop(session_id, None)

        new_sess = self._find_session(session_id)
        new_status = (
            str(new_sess.get("status") or "").strip().lower()
            if new_sess is not None
            else (outcome_status.strip().lower() or None)
        )
        new_steps = (
            int(new_sess.get("step_count") or 0) if new_sess is not None else None
        )
        status_changed = (
            prev_status is not None
            and new_status is not None
            and new_status != prev_status
        )
        steps_changed = (
            prev_steps is not None and new_steps is not None and new_steps != prev_steps
        )
        if restored_count > 0 or status_changed or steps_changed:
            self.has_mutations = True

        self._rebuild_sessions_table(preferred_sid=session_id)
        if self._search_query:
            self._execute_move_search(self._search_query)

    def _on_rollback_success(
        self,
        session_id: str,
        restored_count: int,
        trashed_remaining: int = 0,
        missing_count: int = 0,
        refreshed_sessions: list[dict[str, Any]] | None = None,
    ) -> None:
        """Handle successful session rollback completion on main thread."""
        self._rollback_in_progress = False
        if not (self.is_mounted and self.is_attached):
            return
        from app.core.plan_format import format_session_rollback_outcome

        self._apply_rollback_session_refresh(
            session_id,
            restored_count=restored_count,
            refreshed_sessions=refreshed_sessions,
        )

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
        with contextlib.suppress(
            AppError, ScreenError, QueryError, RuntimeError, LookupError, AttributeError
        ):
            from app.ui.notifications import notify

            notify(msg, type=notif_type)

        self.query_one("#btn-cancel", Button).disabled = False
        self.query_one("#btn-export", Button).disabled = False

    def _on_rollback_failure(
        self,
        session_id: str,
        err: Any,
        refreshed_sessions: list[dict[str, Any]] | None = None,
    ) -> None:
        """Handle session undo failure on main thread."""
        from app.core.pipeline import RollbackOutcome

        self._rollback_in_progress = False
        if not (self.is_mounted and self.is_attached):
            return

        if isinstance(err, RollbackOutcome):
            restored_count = err.restored_count
            outcome_status = err.session_status
            display_error = err.format_failure_message()
        else:
            restored_count = 0
            outcome_status = ""
            display_error = str(err)

        self._apply_rollback_session_refresh(
            session_id,
            restored_count=restored_count,
            refreshed_sessions=refreshed_sessions,
            outcome_status=outcome_status,
        )

        lbl_status = self.query_one("#lbl-rollback-status", Label)
        lbl_status.update(f"❌ Undo failed: {display_error}")

        msg = f"Undo failed for session {session_id[:8]}...: {display_error}"
        self.announce(msg)
        with contextlib.suppress(
            AppError, ScreenError, QueryError, RuntimeError, LookupError, AttributeError
        ):
            from app.ui.notifications import notify

            notify(msg, type="error")

        self.query_one("#btn-cancel", Button).disabled = False
        self.query_one("#btn-export", Button).disabled = False

        outcome_obj = err if isinstance(err, RollbackOutcome) else None

        def _handle_error_action(result: dict[str, Any] | None) -> None:
            if not result or not (self.is_mounted and self.is_attached):
                return
            action = result.get("action")
            target_sid = str(result.get("session_id") or session_id)
            if action == "retry_skip_missing":
                self._rollback_in_progress = True
                self.query_one("#btn-cancel", Button).disabled = True
                self.query_one("#btn-export", Button).disabled = True
                lbl_s = self.query_one("#lbl-rollback-status", Label)
                lbl_s.update(
                    f"⏳ Retrying undo (skipping missing) for session {target_sid[:8]}..."
                )
                self.announce(
                    f"Retrying undo skipping missing targets for session {target_sid[:8]}..."
                )
                self.run_rollback_worker(
                    target_sid,
                    ignore_missing=True,
                    allow_missing=True,
                )
            elif action == "review_selective_undo":
                target_sess = self._find_session(target_sid) or {
                    "session_id": target_sid,
                }

                def _handle_selective_confirm(
                    confirm_res: dict[str, Any] | None,
                ) -> None:
                    if not confirm_res or not confirm_res.get("confirmed"):
                        return
                    sid = str(confirm_res.get("session_id") or target_sid)
                    allow_missing = bool(
                        confirm_res.get("allow_missing")
                        or confirm_res.get("ignore_missing")
                    )
                    selected_step_ids = confirm_res.get("selected_step_ids")
                    self._rollback_in_progress = True
                    self.query_one("#btn-cancel", Button).disabled = True
                    self.query_one("#btn-export", Button).disabled = True
                    lbl_s = self.query_one("#lbl-rollback-status", Label)
                    lbl_s.update(f"⏳ Undoing session {sid[:8]}... Please wait.")
                    self.announce(f"Executing selective undo for session {sid[:8]}...")
                    self.run_rollback_worker(
                        sid,
                        ignore_missing=allow_missing,
                        allow_missing=allow_missing,
                        selected_step_ids=selected_step_ids,
                    )

                self.app.push_screen(
                    RollbackConfirmModal(
                        session_info=target_sess, auto_select_clean_only=True
                    ),
                    _handle_selective_confirm,
                )

        self.app.push_screen(
            RollbackErrorModal(
                title="Undo Failed",
                error_message=display_error,
                settings=getattr(self.app, "settings", None),
                session_id=session_id,
                outcome=outcome_obj,
            ),
            _handle_error_action,
        )

    @on(Button.Pressed, "#btn-cancel")
    def action_cancel(self) -> None:
        """Close history modal with mutation status, unless an undo is still running."""
        from app.core.pipeline import PipelineLifecycleState

        rb_pipe = getattr(self, "_rollback_pipeline", None)
        if self._rollback_in_progress or (
            rb_pipe is not None and rb_pipe.state == PipelineLifecycleState.ROLLING_BACK
        ):
            self.announce("Undo in progress. Please wait for it to finish.")
            return
        self.dismiss({"action": "cancel", "has_mutations": self.has_mutations})
