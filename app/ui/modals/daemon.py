"""Background watchdog daemon manager modal for AutoSorterTUI."""

import asyncio
import contextlib
import logging
import os
import time
from typing import Any

from textual import on, work
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.css.query import NoMatches
from textual.widgets import Button, Checkbox, DataTable, Input, Label, Select, Static

from app.ui.heading import Heading
from app.ui.layout import ModalActionBar, ModalBox, ResponsiveModalScreen
from app.ui.modals.unsaved import UnsavedChangesModal, _UnsavedChangesGuardMixin

logger = logging.getLogger(__name__)


def _format_uptime(seconds: Any) -> str:
    """Format an uptime duration in seconds as a compact human-readable string."""
    if not isinstance(seconds, (int, float)) or seconds < 0:
        return "-"
    total = int(seconds)
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours > 0:
        return f"{hours}h {minutes:02d}m {secs:02d}s"
    if minutes > 0:
        return f"{minutes}m {secs:02d}s"
    return f"{secs}s"


class DaemonWatchManagerModal(
    _UnsavedChangesGuardMixin, ResponsiveModalScreen[dict[str, Any] | None]
):
    """Modal dialog for managing background watched folders and daemon timing."""

    BINDINGS = [
        Binding("ctrl+s", "save_timing", "Save timing", show=True),
        Binding("escape", "cancel", "Close dialog", show=True),
        Binding("question_mark", "open_help_overlay(True)", "Help", show=False),
        Binding("f1", "open_help_overlay(False)", "Help", show=False),
    ]

    MODAL_CSS = """
    .modal-box {
        padding: 0 1;
        width: 94%;
        max-width: 96;
        max-height: 92%;
    }
    .modal-title {
        margin-bottom: 0;
    }
    .field-label {
        margin-top: 0;
        color: $text;
        text-style: bold;
    }
    #watch-dirs-table {
        height: 6;
        min-height: 6;
        width: 100%;
        margin-bottom: 1;
        border: solid $primary;
    }
    .detail-header-row {
        layout: horizontal;
        height: auto;
        width: 100%;
        align: left middle;
        margin-bottom: 0;
    }
    .detail-header-label {
        width: 1fr;
        color: $text;
        text-style: bold;
    }
    #btn-daemon-refresh {
        width: auto;
        min-width: 10;
        margin-left: 1;
    }
    #watcher-detail-pane {
        border: solid $primary;
        padding: 0 1;
        height: auto;
        width: 100%;
        margin-bottom: 1;
    }
    #watcher-telemetry-summary {
        width: 100%;
        height: auto;
    }
    #watcher-activity-scroll {
        height: 5;
        min-height: 3;
        width: 100%;
        margin-top: 0;
    }
    #watcher-activity-log {
        width: 100%;
        height: auto;
    }
    .add-row {
        layout: horizontal;
        height: auto;
        width: 100%;
        margin-bottom: 0;
    }
    #chk-start-on-add {
        width: auto;
        height: auto;
        margin-bottom: 0;
    }
    .batch-row {
        layout: grid;
        grid-size: 4;
        grid-columns: 1fr 1fr 1fr 1fr;
        grid-gutter: 0 1;
        height: auto;
        width: 100%;
        margin-bottom: 1;
    }
    .batch-row Button {
        width: 100%;
        min-width: 0;
        margin: 0;
    }
    .automation-row {
        layout: horizontal;
        height: auto;
        width: 100%;
        align: left middle;
        margin-bottom: 1;
    }
    #chk-daemon-autostart {
        width: auto;
        height: auto;
        margin-right: 1;
    }
    #select-daemon-schedule {
        width: 1fr;
    }
    #input-watch-dir {
        width: 1fr;
    }
    #btn-browse-watch {
        width: auto;
        min-width: 10;
        margin-left: 1;
    }
    #btn-add-watch {
        width: auto;
        min-width: 12;
        margin-left: 1;
    }
    .timing-row {
        layout: horizontal;
        height: auto;
        width: 100%;
        margin-top: 0;
    }
    .timing-field {
        width: 1fr;
        height: auto;
        margin-right: 1;
    }
    #btn-save-timing {
        width: auto;
        min-width: 13;
        margin-top: 1;
    }
    .daemon-error {
        color: $error;
        margin-top: 0;
        width: 100%;
    }
    .daemon-warning {
        color: $warning;
        border: solid $warning;
        padding: 0 1;
        margin-top: 0;
        width: 100%;
        height: auto;
    }
    .daemon-status {
        color: $success;
        margin-top: 0;
        width: 100%;
    }
    .hidden {
        display: none;
    }
    .button-row {
        layout: grid;
        grid-size: 5;
        grid-columns: 1fr 1fr 1fr 1fr 1fr;
        grid-gutter: 0 1;
        margin-top: 1;
    }
    .button-row Button {
        width: 100%;
        min-width: 0;
        margin: 0;
    }
    Button:focus, Input:focus, DataTable:focus, Checkbox:focus, Select:focus {
        border: heavy $accent;
        text-style: bold;
    }
    DaemonWatchManagerModal {
        &.compact .button-row {
            margin-top: 0;
        }
        &.compact .batch-row {
            margin-bottom: 0;
        }
        &.compact .batch-row Button {
            height: 1;
            min-height: 1;
            border: none;
        }
        &.compact .automation-row {
            margin-bottom: 0;
        }
        &.compact #watch-dirs-table {
            height: 6;
            min-height: 6;
            margin-bottom: 0;
        }
        &.compact #watcher-detail-pane {
            border: none;
            padding: 0;
            margin-bottom: 0;
        }
        &.compact #watcher-activity-scroll {
            height: 2;
            min-height: 2;
        }
        &.compact #btn-daemon-refresh {
            height: 1;
            min-height: 1;
            border: none;
        }
        &.narrow .button-row {
            grid-size: 2;
            grid-columns: 1fr 1fr;
        }
        &.narrow .batch-row {
            grid-size: 2;
            grid-columns: 1fr 1fr;
        }
        &.narrow .detail-header-row,
        &.narrow .add-row,
        &.narrow .timing-row,
        &.narrow .automation-row {
            layout: vertical;
        }
        &.narrow #chk-daemon-autostart,
        &.narrow #select-daemon-schedule {
            width: 100%;
            margin-right: 0;
        }
        &.narrow #btn-daemon-refresh,
        &.narrow #btn-browse-watch,
        &.narrow #btn-add-watch,
        &.narrow #btn-save-timing {
            width: 100%;
            margin-left: 0;
            margin-top: 0;
        }
        &.compact .button-row Button {
            height: 1;
            min-height: 1;
            border: none;
        }
    }
    """

    _BUSY_CONTROL_SELECTORS: tuple[str, ...] = (
        "#btn-daemon-refresh",
        "#btn-add-watch",
        "#btn-daemon-start",
        "#btn-daemon-toggle",
        "#btn-daemon-stop",
        "#btn-daemon-remove",
        "#btn-daemon-start-all",
        "#btn-daemon-pause-all",
        "#btn-daemon-resume-all",
        "#btn-daemon-stop-all",
        "#chk-daemon-autostart",
        "#select-daemon-schedule",
    )
    _SCHEDULE_OPTIONS: tuple[tuple[str, str], ...] = (
        ("Schedule: Off", "off"),
        ("Schedule: Every 30 min", "every-30m"),
        ("Schedule: Hourly", "hourly"),
        ("Schedule: Daily (02:00)", "daily"),
        ("Schedule: Weekly (Sun 02:00)", "weekly"),
    )
    _LOADING_TARGET_SELECTORS: tuple[str, ...] = (
        "#watch-dirs-table",
        "#watcher-detail-pane",
    )

    def __init__(
        self,
        settings: Any = None,
        *,
        current_dir: str | None = None,
    ) -> None:
        super().__init__()
        self.settings = settings
        self.current_dir = (
            os.path.abspath(os.path.expanduser(current_dir)) if current_dir else None
        )
        self._watch_dirs: list[str] = []
        self._row_paths: list[str] = []
        self._row_states: dict[str, dict[str, Any]] = {}
        self._applied_autostart: bool = False
        self._applied_schedule: str = "off"
        self._baseline_timing: tuple[str, str] | None = None

    def _load_initial_watch_dirs(self) -> list[str]:
        """Collect deduplicated watched directories from settings and active daemons."""
        from app.core.ipc import list_active_daemons, normalize_watch_path

        seen: set[str] = set()
        result: list[str] = []

        def _add(raw_path: str | None) -> None:
            if not raw_path or not isinstance(raw_path, str):
                return
            norm = normalize_watch_path(raw_path)
            key = os.path.normcase(norm)
            if key not in seen:
                seen.add(key)
                result.append(norm)

        configured = (
            getattr(self.settings, "WATCH_DIRECTORIES", None)
            if self.settings is not None
            else None
        )
        if isinstance(configured, (list, tuple, set)):
            for p in configured:
                _add(p)

        for entry in list_active_daemons():
            _add(entry.get("base_dir"))

        return result

    def _persist_watch_dirs(self) -> bool:
        """Persist updated WATCH_DIRECTORIES to settings and flush immediately."""
        if self.settings is None:
            return True
        try:
            self.settings.WATCH_DIRECTORIES = list(self._watch_dirs)
            if hasattr(self.settings, "flush") and callable(self.settings.flush):
                self.settings.flush()
            elif hasattr(self.settings, "save") and callable(self.settings.save):
                self.settings.save()
        except (OSError, ValueError, RuntimeError, AttributeError) as err:
            self._set_error(f"Failed to save watched folders: {err}")
            return False
        return True

    def _set_error(self, message: str) -> None:
        """Display or hide inline validation/IPC error text."""
        if message:
            self._set_status("")
            self._set_warning("")
        with contextlib.suppress(NoMatches, LookupError, AttributeError):
            lbl = self.query_one("#lbl-daemon-error", Static)
            lbl.update(message)
            if message:
                lbl.remove_class("hidden")
            else:
                lbl.add_class("hidden")
        if message:
            self.announce(message, priority="assertive")

    def _set_warning(self, message: str) -> None:
        """Display or hide the inline amber warning banner."""
        if message:
            self._set_status("")
        with contextlib.suppress(NoMatches, LookupError, AttributeError):
            lbl = self.query_one("#lbl-daemon-warning", Static)
            lbl.update(message)
            if message:
                lbl.remove_class("hidden")
                lbl.scroll_visible(animate=False)
            else:
                lbl.add_class("hidden")
        if message:
            self.announce(message, priority="assertive")

    def _set_status(self, message: str) -> None:
        """Display or hide inline success/status confirmation text."""
        if message:
            self._set_warning("")
        with contextlib.suppress(NoMatches, LookupError, AttributeError):
            lbl = self.query_one("#lbl-daemon-status", Static)
            lbl.update(message)
            if message:
                lbl.remove_class("hidden")
            else:
                lbl.add_class("hidden")

    def compose(self) -> ComposeResult:
        """Compose the watched folders table, add/timing inputs, and lifecycle controls."""
        debounce_val = getattr(self.settings, "DEBOUNCE_DELAY", 0.6)
        max_debounce_val = getattr(self.settings, "MAX_DEBOUNCE_DELAY", 5.0)

        with ModalBox(classes="modal-box"):
            yield Heading(
                "Background Watchers & Daemon Manager [Ctrl+T]",
                level=1,
                classes="modal-title",
                id="modal-title",
            )

            with Vertical(classes="modal-body"):
                yield Label(
                    "Watched Folders (select a row to start, pause, resume, stop, or remove):",
                    classes="field-label",
                )
                table: DataTable[str] = DataTable(
                    id="watch-dirs-table", cursor_type="row"
                )
                table.add_columns("Status", "PID", "Directory")
                yield table

                with Horizontal(classes="batch-row"):
                    btn_start_all = Button(
                        "Start All", id="btn-daemon-start-all", variant="success"
                    )
                    btn_start_all.tooltip = "Start detached background watchers for all configured watched folders"
                    yield btn_start_all
                    btn_pause_all = Button(
                        "Pause All", id="btn-daemon-pause-all", variant="warning"
                    )
                    btn_pause_all.tooltip = (
                        "Pause all currently active background watchers"
                    )
                    yield btn_pause_all
                    btn_resume_all = Button(
                        "Resume All", id="btn-daemon-resume-all", variant="default"
                    )
                    btn_resume_all.tooltip = (
                        "Resume all currently paused background watchers"
                    )
                    yield btn_resume_all
                    btn_stop_all = Button(
                        "Stop All", id="btn-daemon-stop-all", variant="error"
                    )
                    btn_stop_all.tooltip = (
                        "Stop all currently running background watchers"
                    )
                    yield btn_stop_all

                yield Label(
                    "OS Login Autostart & Scheduled Sweeps:",
                    classes="field-label",
                )
                with Horizontal(classes="automation-row"):
                    chk_autostart = Checkbox(
                        "Start at OS Login",
                        value=False,
                        id="chk-daemon-autostart",
                    )
                    chk_autostart.tooltip = "Register a user-level OS startup entry to run daemon start --all on login"
                    yield chk_autostart
                    sel_schedule: Select[str] = Select(
                        self._SCHEDULE_OPTIONS,
                        value="off",
                        allow_blank=False,
                        id="select-daemon-schedule",
                    )
                    sel_schedule.tooltip = "Configure a user-level OS timer to run periodic daemon run-all sweeps"
                    yield sel_schedule

                with Horizontal(classes="detail-header-row"):
                    yield Label(
                        "Selected Watcher Telemetry & Recent Activity:",
                        classes="detail-header-label",
                    )
                    btn_refresh = Button(
                        "Refresh", id="btn-daemon-refresh", variant="default"
                    )
                    btn_refresh.tooltip = (
                        "Refresh live watcher health, metrics, and recent file events"
                    )
                    yield btn_refresh

                with Vertical(id="watcher-detail-pane"):
                    yield Static(
                        "Loading watched folders...",
                        id="watcher-telemetry-summary",
                        markup=False,
                    )
                    with VerticalScroll(id="watcher-activity-scroll"):
                        yield Static(
                            "No recent activity.",
                            id="watcher-activity-log",
                            markup=False,
                        )

                yield Label(
                    "Add Folder to Watch:",
                    classes="field-label",
                )
                with Horizontal(classes="add-row"):
                    inp_watch = Input(
                        value=self.current_dir or "",
                        placeholder="/path/to/Downloads",
                        id="input-watch-dir",
                    )
                    inp_watch.tooltip = "Absolute directory path to add to background watchdog monitoring"
                    yield inp_watch
                    btn_browse = Button(
                        "Browse", id="btn-browse-watch", variant="default"
                    )
                    btn_browse.tooltip = (
                        "Browse for a folder to watch using the native folder dialog"
                    )
                    yield btn_browse
                    btn_add = Button(
                        "Add Folder", id="btn-add-watch", variant="primary"
                    )
                    btn_add.tooltip = "Validate and add folder to watched directories"
                    yield btn_add
                chk_start_now = Checkbox(
                    "Start watcher now",
                    value=False,
                    id="chk-start-on-add",
                )
                chk_start_now.tooltip = (
                    "Immediately launch a background watcher when adding this folder"
                )
                yield chk_start_now

                with Horizontal(classes="timing-row"):
                    with Vertical(classes="timing-field"):
                        yield Label(
                            "Debounce Delay (sec):",
                            classes="field-label",
                        )
                        inp_debounce = Input(
                            value=str(debounce_val),
                            placeholder="0.6",
                            id="input-debounce-delay",
                        )
                        inp_debounce.tooltip = "Initial debounce delay in seconds (> 0 and <= Max Debounce)"
                        yield inp_debounce
                    with Vertical(classes="timing-field"):
                        yield Label(
                            "Max Debounce (sec):",
                            classes="field-label",
                        )
                        inp_max_debounce = Input(
                            value=str(max_debounce_val),
                            placeholder="5.0",
                            id="input-max-debounce-delay",
                        )
                        inp_max_debounce.tooltip = (
                            "Maximum debounce ceiling in seconds (>= Debounce Delay)"
                        )
                        yield inp_max_debounce
                    btn_timing = Button(
                        "Save Timing", id="btn-save-timing", variant="default"
                    )
                    btn_timing.tooltip = (
                        "Validate and save daemon debounce timing settings"
                    )
                    yield btn_timing

                yield Static(
                    "",
                    id="lbl-daemon-error",
                    classes="daemon-error hidden",
                    markup=False,
                )
                yield Static(
                    "",
                    id="lbl-daemon-warning",
                    classes="daemon-warning hidden",
                    markup=False,
                )
                yield Static(
                    "",
                    id="lbl-daemon-status",
                    classes="daemon-status hidden",
                    markup=False,
                )

            yield Static(
                "",
                id="lbl-daemon-busy",
                classes="modal-busy-banner hidden",
                markup=False,
            )

            btn_close = Button("Close", id="btn-close", variant="primary")
            btn_close.tooltip = "Close the daemon watch manager dialog"
            btn_remove = Button("Remove", id="btn-daemon-remove", variant="default")
            btn_remove.tooltip = (
                "Stop (if active) and remove the selected folder from WATCH_DIRECTORIES"
            )
            btn_stop = Button("Stop", id="btn-daemon-stop", variant="error")
            btn_stop.tooltip = (
                "Stop the running background watcher for the selected folder"
            )
            btn_toggle = Button(
                "Pause/Resume", id="btn-daemon-toggle", variant="warning"
            )
            btn_toggle.tooltip = (
                "Pause or resume background watching for the selected folder"
            )
            btn_start = Button("Start", id="btn-daemon-start", variant="success")
            btn_start.tooltip = (
                "Start a detached background watcher for the selected folder"
            )
            yield ModalActionBar(
                left=[btn_close],
                center=[btn_remove, btn_stop, btn_toggle],
                right=[btn_start],
                grid=True,
            )

    def on_mount(self) -> None:
        """Populate initial watched folders table and query live watcher status."""
        super().on_mount()
        self._baseline_timing = self._capture_timing_snapshot()
        self._watch_dirs = self._load_initial_watch_dirs()
        self.run_worker(
            self._refresh_watchers(busy_message="Loading watched folders..."),
            exclusive=False,
        )

    def _capture_timing_snapshot(self) -> tuple[str, str]:
        """Capture current stripped debounce delay and max debounce delay input values."""
        try:
            deb = self.query_one("#input-debounce-delay", Input).value.strip()
            max_deb = self.query_one("#input-max-debounce-delay", Input).value.strip()
            return (deb, max_deb)
        except (NoMatches, LookupError, AttributeError):
            return self._baseline_timing or ("", "")

    def _has_unsaved_timing_changes(self) -> bool:
        """Return True when deferred debounce timing inputs differ from the saved baseline."""
        if self._baseline_timing is None:
            return False
        return self._capture_timing_snapshot() != self._baseline_timing

    def _get_selected_dir(self) -> str | None:
        """Return the currently highlighted directory path from the table, if any."""
        if not self._row_paths:
            return None
        with contextlib.suppress(NoMatches, LookupError, AttributeError):
            table = self.query_one("#watch-dirs-table", DataTable)
            if table.row_count > 0:
                idx = int(table.cursor_row)
                if 0 <= idx < len(self._row_paths):
                    return self._row_paths[idx]
        return self._row_paths[0] if self._row_paths else None

    async def _query_watcher_state(self, folder: str) -> dict[str, Any]:
        """Inspect PID lockfile and live IPC health, metrics, and recent_events for a watched folder."""
        from app.core.ipc import (
            DaemonActivityJournal,
            DaemonIPCClient,
            is_process_alive,
            read_pid_file,
        )

        pid_info = await asyncio.to_thread(read_pid_file, folder)
        if not pid_info:
            persisted = list(
                reversed(
                    await asyncio.to_thread(
                        DaemonActivityJournal(folder).read_recent, 50
                    )
                )
            )
            return {
                "status": "Stopped",
                "pid": "-",
                "running": False,
                "paused": False,
                "reachable": False,
                "health": None,
                "metrics": None,
                "recent_events": persisted,
                "error": None,
                "metrics_error": None,
                "events_error": None,
            }

        pid = pid_info.get("pid")
        if not isinstance(pid, int) or not is_process_alive(pid):
            persisted = list(
                reversed(
                    await asyncio.to_thread(
                        DaemonActivityJournal(folder).read_recent, 50
                    )
                )
            )
            return {
                "status": "Stopped",
                "pid": "-",
                "running": False,
                "paused": False,
                "reachable": False,
                "health": None,
                "metrics": None,
                "recent_events": persisted,
                "error": None,
                "metrics_error": None,
                "events_error": None,
            }

        client = DaemonIPCClient(folder)
        health_res, metrics_res, events_res = await asyncio.gather(
            client.send_command("health", timeout=1.0),
            client.send_command("metrics", timeout=1.0),
            client.send_command("recent_events", params={"limit": 50}, timeout=1.0),
            return_exceptions=True,
        )

        if isinstance(health_res, BaseException):
            return {
                "status": "Unreachable",
                "pid": str(pid),
                "running": True,
                "paused": False,
                "reachable": False,
                "health": None,
                "metrics": None,
                "recent_events": [],
                "error": str(health_res) or type(health_res).__name__,
                "metrics_error": None,
                "events_error": None,
            }

        health_dict: dict[str, Any] = health_res if isinstance(health_res, dict) else {}

        metrics_dict: dict[str, Any] | None = None
        metrics_error: str | None = None
        if isinstance(metrics_res, BaseException):
            metrics_error = str(metrics_res).strip() or type(metrics_res).__name__
        elif isinstance(metrics_res, dict):
            metrics_dict = metrics_res
        else:
            metrics_error = f"Unexpected metrics payload ({type(metrics_res).__name__})"

        recent_events: list[dict[str, Any]] = []
        events_error: str | None = None
        if isinstance(events_res, BaseException):
            events_error = str(events_res).strip() or type(events_res).__name__
        elif isinstance(events_res, dict):
            raw_events = events_res.get("events")
            if isinstance(raw_events, list):
                recent_events = raw_events
            else:
                events_error = "Unexpected recent_events payload (missing events list)"
        elif isinstance(events_res, list):
            recent_events = events_res
        else:
            events_error = (
                f"Unexpected recent_events payload ({type(events_res).__name__})"
            )

        raw_status = str(health_dict.get("status", "ok")).lower()
        last_error = health_dict.get("last_error")
        queue_full = bool(health_dict.get("queue_full", False))

        if raw_status == "degraded" or bool(last_error) or queue_full:
            status_label = "Degraded"
            paused = raw_status == "paused" or health_dict.get("is_paused") is True
        elif raw_status == "paused" or health_dict.get("is_paused") is True:
            status_label = "Paused"
            paused = True
        else:
            status_label = "Active"
            paused = False

        return {
            "status": status_label,
            "pid": str(pid),
            "running": True,
            "paused": paused,
            "reachable": True,
            "health": health_dict,
            "metrics": metrics_dict,
            "recent_events": recent_events,
            "error": last_error,
            "metrics_error": metrics_error,
            "events_error": events_error,
        }

    def _render_detail_pane(self, folder: str | None = None) -> None:
        """Render live telemetry summary and recent activity log for the selected watcher."""
        target = folder if folder is not None else self._get_selected_dir()
        if not target or target not in self._row_states:
            summary_text = (
                "No watched folder selected. Add a folder below to inspect telemetry."
            )
            activity_text = "No recent activity."
        else:
            state = self._row_states[target]
            status_label = str(state.get("status", "Stopped"))
            pid_str = str(state.get("pid", "-"))

            if status_label == "Stopped":
                summary_text = (
                    f"Folder: {target}\n"
                    "Status: Stopped | Live telemetry is unavailable until the daemon runs."
                )
                activity_text = "No live activity while watcher is stopped."
            elif status_label == "Unreachable":
                err_msg = str(state.get("error") or "IPC connection failed")
                summary_text = (
                    f"Folder: {target}\n"
                    f"Status: Unreachable (PID {pid_str}) | IPC connection failed: {err_msg}\n"
                    "Live telemetry is unavailable until the daemon responds."
                )
                activity_text = "Recent activity unavailable (IPC unreachable)."
            else:
                health = state.get("health") or {}
                metrics = state.get("metrics") or {}
                uptime = _format_uptime(
                    metrics.get("uptime_seconds", health.get("uptime_seconds"))
                )
                q_depth = metrics.get("queue_depth", health.get("queue_depth", 0))
                q_cap = metrics.get("max_queue_capacity")
                queue_str = f"{q_depth}/{q_cap}" if q_cap is not None else str(q_depth)
                if health.get("queue_full"):
                    queue_str = f"{queue_str} (FULL)"
                enqueued = metrics.get("events_enqueued", "-")
                processed = metrics.get("events_processed", "-")
                last_error = health.get("last_error") or state.get("error")
                metrics_error = state.get("metrics_error")
                events_error = state.get("events_error")

                summary_lines = [
                    (
                        f"Status: {status_label} (PID {pid_str}) | "
                        f"Uptime: {uptime} | Queue: {queue_str}"
                    ),
                    (
                        f"Enqueued: {enqueued} | Processed: {processed} | "
                        f"Folder: {target}"
                    ),
                ]
                if last_error:
                    summary_lines.append(f"Last Error: {last_error}")
                if metrics_error:
                    clean_metrics_err = " ".join(str(metrics_error).split())
                    summary_lines.append(
                        f"Metrics notice: failed to load live metrics ({clean_metrics_err}). "
                        "Press Refresh to retry."
                    )
                summary_text = "\n".join(summary_lines)

                events = state.get("recent_events") or []
                if events_error:
                    clean_events_err = " ".join(str(events_error).split())
                    activity_text = (
                        f"Could not load recent file activity ({clean_events_err}). "
                        "Press Refresh to retry."
                    )
                elif not events:
                    activity_text = "No recent file activity recorded yet."
                else:
                    formatted_events: list[str] = []
                    for ev in events:
                        if not isinstance(ev, dict):
                            continue
                        ts = str(ev.get("timestamp", ""))
                        outcome = str(ev.get("outcome", "event")).upper()
                        fp = str(ev.get("file_path", ""))
                        reason = str(ev.get("reason", "")).strip()
                        if reason:
                            formatted_events.append(f"{ts} [{outcome}] {fp} - {reason}")
                        else:
                            formatted_events.append(f"{ts} [{outcome}] {fp}")
                    activity_text = (
                        "\n".join(formatted_events)
                        if formatted_events
                        else "No recent file activity recorded yet."
                    )

        with contextlib.suppress(NoMatches, LookupError, AttributeError):
            self.query_one("#watcher-telemetry-summary", Static).update(summary_text)
        with contextlib.suppress(NoMatches, LookupError, AttributeError):
            self.query_one("#watcher-activity-log", Static).update(activity_text)

    def _sync_lifecycle_buttons(self, folder: str | None = None) -> None:
        """Synchronize lifecycle button disabled states and toggle label with the selected row."""
        if self.is_busy:
            return

        target = folder if folder is not None else self._get_selected_dir()
        if not target or target not in self._row_states:
            start_disabled = False
            remove_disabled = True
            stop_disabled = True
            toggle_disabled = True
            toggle_label = "Pause"
        else:
            state = self._row_states[target]
            status_label = str(state.get("status", "Stopped"))
            is_paused = bool(state.get("paused", False))

            if status_label == "Stopped":
                start_disabled = False
                remove_disabled = False
                stop_disabled = True
                toggle_disabled = True
                toggle_label = "Pause"
            elif status_label == "Unreachable":
                start_disabled = True
                remove_disabled = False
                stop_disabled = False
                toggle_disabled = True
                toggle_label = "Pause"
            elif status_label == "Paused" or is_paused:
                start_disabled = True
                remove_disabled = False
                stop_disabled = False
                toggle_disabled = False
                toggle_label = "Resume"
            else:
                # Active or Degraded (not paused)
                start_disabled = True
                remove_disabled = False
                stop_disabled = False
                toggle_disabled = False
                toggle_label = "Pause"

        with contextlib.suppress(NoMatches, LookupError, AttributeError):
            self.query_one("#btn-daemon-start", Button).disabled = start_disabled
            self.query_one("#btn-daemon-remove", Button).disabled = remove_disabled
            self.query_one("#btn-daemon-stop", Button).disabled = stop_disabled
            btn_toggle = self.query_one("#btn-daemon-toggle", Button)
            btn_toggle.disabled = toggle_disabled
            btn_toggle.label = toggle_label

        any_stopped = any(
            not bool(st.get("running", False)) for st in self._row_states.values()
        )
        any_running = any(
            bool(st.get("running", False)) for st in self._row_states.values()
        )
        any_active_unpaused = any(
            bool(st.get("running", False))
            and bool(st.get("reachable", False))
            and not bool(st.get("paused", False))
            for st in self._row_states.values()
        )
        any_paused = any(
            bool(st.get("running", False)) and bool(st.get("paused", False))
            for st in self._row_states.values()
        )
        with contextlib.suppress(NoMatches, LookupError, AttributeError):
            self.query_one("#btn-daemon-start-all", Button).disabled = (
                not self._watch_dirs or not any_stopped
            )
            self.query_one(
                "#btn-daemon-pause-all", Button
            ).disabled = not any_active_unpaused
            self.query_one("#btn-daemon-resume-all", Button).disabled = not any_paused
            self.query_one("#btn-daemon-stop-all", Button).disabled = not any_running

    async def _sync_automation_controls(self) -> None:
        """Query OS autostart and schedule status without triggering change handlers."""
        from app.core.os_scheduler import get_autostart_status, get_schedule_status

        auto_info, sched_info = await asyncio.gather(
            asyncio.to_thread(get_autostart_status),
            asyncio.to_thread(get_schedule_status),
        )
        if not self.is_mounted:
            return

        autostart_enabled = bool(auto_info.get("enabled", False))
        sched_interval = (
            str(sched_info.get("interval") or "off")
            if sched_info.get("enabled")
            else "off"
        )
        valid_values = {val for _, val in self._SCHEDULE_OPTIONS}
        if sched_interval not in valid_values:
            sched_interval = "off"

        self._applied_autostart = autostart_enabled
        self._applied_schedule = sched_interval

        with contextlib.suppress(NoMatches, LookupError, AttributeError):
            chk = self.query_one("#chk-daemon-autostart", Checkbox)
            if chk.value != autostart_enabled:
                chk.value = autostart_enabled
        with contextlib.suppress(NoMatches, LookupError, AttributeError):
            sel = self.query_one("#select-daemon-schedule", Select)
            if sel.value != sched_interval:
                sel.value = sched_interval

    async def _refresh_watchers(
        self, *, busy_message: str = "Refreshing watched folders..."
    ) -> None:
        """Reload watcher status rows in the DataTable and update the detail pane."""
        try:
            async with self.busy_state(
                busy_message,
                disable_selectors=self._BUSY_CONTROL_SELECTORS,
                loading_selectors=self._LOADING_TARGET_SELECTORS,
                banner_selector="#lbl-daemon-busy",
            ):
                prev_selected = self._get_selected_dir()
                table = self.query_one("#watch-dirs-table", DataTable)
                table.clear()
                self._row_paths = list(self._watch_dirs)
                self._row_states.clear()

                if self._row_paths:
                    states = await asyncio.gather(
                        *(
                            self._query_watcher_state(folder)
                            for folder in self._row_paths
                        )
                    )
                    if not self.is_mounted:
                        return
                    for folder, state in zip(self._row_paths, states, strict=True):
                        self._row_states[folder] = state
                        table.add_row(state["status"], state["pid"], folder)

                if not self.is_mounted:
                    return

                selected_target: str | None = None
                if prev_selected and prev_selected in self._row_paths:
                    idx = self._row_paths.index(prev_selected)
                    selected_target = prev_selected
                    with contextlib.suppress(IndexError, ValueError, AttributeError):
                        table.move_cursor(row=idx)
                elif self._row_paths:
                    selected_target = self._row_paths[0]

                self._render_detail_pane(selected_target)
                await self._sync_automation_controls()
        finally:
            if self.is_mounted:
                self._sync_lifecycle_buttons()

    @on(DataTable.RowHighlighted, "#watch-dirs-table")
    def on_watch_row_highlighted(self, event: DataTable.RowHighlighted) -> None:
        """Update the detail pane and lifecycle buttons when the user moves the table cursor."""
        idx = int(event.cursor_row)
        target = self._row_paths[idx] if 0 <= idx < len(self._row_paths) else None
        self._render_detail_pane(target)
        self._sync_lifecycle_buttons(target)

    @on(DataTable.RowSelected, "#watch-dirs-table")
    def on_watch_row_selected(self, event: DataTable.RowSelected) -> None:
        """Update the detail pane and lifecycle buttons when the user selects a table row."""
        idx = int(event.cursor_row)
        target = self._row_paths[idx] if 0 <= idx < len(self._row_paths) else None
        self._render_detail_pane(target)
        self._sync_lifecycle_buttons(target)

    @on(Button.Pressed, "#btn-daemon-refresh")
    async def action_refresh_watchers(self) -> None:
        """Manually refresh all watcher telemetry rows and the detail pane."""
        if self.is_busy:
            return
        self._set_error("")
        await self._refresh_watchers(busy_message="Refreshing watched folders...")
        self.announce("Refreshed watcher telemetry.", priority="polite")

    @on(Button.Pressed, "#btn-browse-watch")
    def action_browse_watch_folder(self) -> None:
        """Open native directory picker on a background thread to populate the watch folder input."""
        self._set_error("")
        curr_val = ""
        with contextlib.suppress(NoMatches, LookupError, AttributeError):
            curr_val = self.query_one("#input-watch-dir", Input).value.strip()
        initial_dir = curr_val or self.current_dir
        self._browse_watch_dir_worker(initial_dir)

    @work(thread=True)
    def _browse_watch_dir_worker(self, initial_dir: str | None) -> None:
        """Launch native folder selection dialog in a background thread."""
        from app.core.native_dialog import NativeDialogError, select_native_directory

        def _dispatch(fn: Any, arg: str) -> None:
            if not self.is_mounted:
                return
            try:
                self.app.call_from_thread(fn, arg)
            except (RuntimeError, LookupError):
                fn(arg)

        try:
            chosen = select_native_directory(initial_dir)
            if chosen:
                _dispatch(self._on_watch_dir_selected, chosen)
        except (NativeDialogError, OSError, RuntimeError, ValueError) as exc:
            _dispatch(self._on_watch_dir_failed, str(exc))

    def _on_watch_dir_selected(self, path: str) -> None:
        """Populate #input-watch-dir with the chosen directory path."""
        abs_p = os.path.abspath(os.path.expanduser(path))
        self._set_error("")
        with contextlib.suppress(NoMatches, LookupError, AttributeError):
            inp = self.query_one("#input-watch-dir", Input)
            inp.value = abs_p
        self.announce(f"Selected folder: {abs_p}", priority="polite")

    def _on_watch_dir_failed(self, reason: str) -> None:
        """Surface inline error and focus manual input when native folder dialog fails."""
        msg = (
            f"Native folder browser unavailable ({reason}); enter folder path manually."
        )
        self._set_error(msg)
        with contextlib.suppress(NoMatches, LookupError, AttributeError):
            self.query_one("#input-watch-dir", Input).focus()

    @on(Button.Pressed, "#btn-add-watch")
    async def action_add_folder(self) -> None:
        """Validate and add a folder from the input field into WATCH_DIRECTORIES."""
        from app.core.daemon import spawn_detached_daemon, validate_watch_directory

        if self.is_busy:
            return
        self._set_error("")
        inp = self.query_one("#input-watch-dir", Input)
        raw = inp.value.strip()
        try:
            validated = validate_watch_directory(raw, self.settings)
        except ValueError as err:
            self._set_error(str(err))
            return

        start_now = False
        with contextlib.suppress(NoMatches, LookupError, AttributeError):
            start_now = bool(self.query_one("#chk-start-on-add", Checkbox).value)

        persisted = True
        started_pid: int | None = None
        start_error: str | None = None
        try:
            async with self.busy_state(
                f"Adding watched folder {validated}... Press Esc to close.",
                disable_selectors=self._BUSY_CONTROL_SELECTORS,
                loading_selectors=self._LOADING_TARGET_SELECTORS,
                banner_selector="#lbl-daemon-busy",
            ):
                norm_key = os.path.normcase(validated)
                if not any(os.path.normcase(p) == norm_key for p in self._watch_dirs):
                    self._watch_dirs.append(validated)
                    persisted = self._persist_watch_dirs()
                inp.value = ""
                if persisted and start_now:
                    try:
                        info = await asyncio.to_thread(
                            spawn_detached_daemon, validated, self.settings
                        )
                        pid_val = info.get("pid")
                        if isinstance(pid_val, int):
                            started_pid = pid_val
                    except (ValueError, RuntimeError, OSError) as err:
                        start_error = str(err)
                await self._refresh_watchers(
                    busy_message=f"Adding watched folder {validated}... Press Esc to close."
                )
        finally:
            if self.is_mounted:
                self._sync_lifecycle_buttons()
        if start_error:
            self._set_error(f"Added folder, but failed to start watcher: {start_error}")
        elif persisted and started_pid is not None:
            msg = f"Added and started watcher (PID {started_pid}) for {validated}."
            self._set_status(msg)
            self.announce(msg, priority="assertive")
        elif persisted:
            self.announce(f"Added watched folder: {validated}", priority="assertive")

    @on(Input.Submitted, "#input-watch-dir")
    async def _on_watch_dir_submitted(self) -> None:
        """Add the entered watch directory when pressing Enter in #input-watch-dir."""
        await self.action_add_folder()

    @on(Input.Submitted, "#input-debounce-delay")
    @on(Input.Submitted, "#input-max-debounce-delay")
    def _on_timing_input_submitted(self) -> None:
        """Save debounce timing settings when pressing Enter in timing inputs."""
        self.action_save_timing()

    @on(Button.Pressed, "#btn-save-timing")
    def action_save_timing(self) -> bool:
        """Validate and persist DEBOUNCE_DELAY and MAX_DEBOUNCE_DELAY."""
        self._set_error("")
        self._set_status("")
        deb_str = self.query_one("#input-debounce-delay", Input).value.strip()
        max_deb_str = self.query_one("#input-max-debounce-delay", Input).value.strip()
        try:
            debounce = float(deb_str)
            max_debounce = float(max_deb_str)
            if debounce <= 0.0:
                raise ValueError("Debounce delay must be greater than 0.")
            if max_debounce <= 0.0:
                raise ValueError("Max debounce delay must be greater than 0.")
            if debounce > max_debounce:
                raise ValueError("Debounce delay cannot exceed Max Debounce delay.")
        except ValueError as err:
            self._set_error(f"Invalid debounce timing: {err}")
            return False

        if self.settings is not None:
            try:
                # Assign MAX_DEBOUNCE_DELAY first when increasing so cross-field validator passes
                current_max = float(getattr(self.settings, "MAX_DEBOUNCE_DELAY", 5.0))
                if max_debounce >= current_max:
                    self.settings.MAX_DEBOUNCE_DELAY = max_debounce
                    self.settings.DEBOUNCE_DELAY = debounce
                else:
                    self.settings.DEBOUNCE_DELAY = debounce
                    self.settings.MAX_DEBOUNCE_DELAY = max_debounce
                if hasattr(self.settings, "flush") and callable(self.settings.flush):
                    self.settings.flush()
                elif hasattr(self.settings, "save") and callable(self.settings.save):
                    self.settings.save()
            except (OSError, ValueError, RuntimeError, AttributeError) as err:
                self._set_error(f"Failed to save timing settings: {err}")
                return False

        self._baseline_timing = self._capture_timing_snapshot()
        msg = f"Saved daemon debounce timing ({debounce:g}s / max {max_debounce:g}s)."
        self._set_status(msg)
        self.announce(msg, priority="assertive")
        self.notify(msg, severity="information")
        return True

    @on(Button.Pressed, "#btn-daemon-start")
    async def action_start_selected(self) -> None:
        """Start a detached background watcher for the selected or entered folder."""
        from app.core.daemon import spawn_detached_daemon, validate_watch_directory

        if self.is_busy:
            return
        self._set_error("")
        target = self._get_selected_dir()
        if not target:
            raw_input = self.query_one("#input-watch-dir", Input).value.strip()
            if raw_input:
                try:
                    target = validate_watch_directory(raw_input, self.settings)
                except ValueError as err:
                    self._set_error(str(err))
                    return
                self._watch_dirs.append(target)
                self._persist_watch_dirs()
        if not target:
            self._set_error("Select or add a folder to start watching.")
            return

        busy_msg = f"Starting daemon for {target}... Press Esc to close."
        try:
            async with self.busy_state(
                busy_msg,
                disable_selectors=self._BUSY_CONTROL_SELECTORS,
                loading_selectors=self._LOADING_TARGET_SELECTORS,
                banner_selector="#lbl-daemon-busy",
            ):
                try:
                    info = await asyncio.to_thread(
                        spawn_detached_daemon, target, self.settings
                    )
                except (ValueError, RuntimeError, OSError) as err:
                    self._set_error(f"Failed to start daemon: {err}")
                    return

                norm_key = os.path.normcase(target)
                if not any(os.path.normcase(p) == norm_key for p in self._watch_dirs):
                    self._watch_dirs.append(target)
                    self._persist_watch_dirs()

                await self._refresh_watchers(busy_message=busy_msg)
        finally:
            if self.is_mounted:
                self._sync_lifecycle_buttons()
        self.announce(
            f"Started watchdog daemon (PID {info.get('pid')}) for {target}.",
            priority="assertive",
        )

    @on(Button.Pressed, "#btn-daemon-toggle")
    async def action_toggle_selected(self) -> None:
        """Pause or resume the selected watcher via IPC."""
        from app.core.ipc import DaemonIPCClient

        if self.is_busy:
            return
        self._set_error("")
        target = self._get_selected_dir()
        if not target:
            self._set_error("Select a watched folder first.")
            return

        cached_state = self._row_states.get(target)
        verb = (
            "Resuming" if (cached_state and cached_state.get("paused")) else "Pausing"
        )
        busy_msg = f"{verb} daemon for {target}... Press Esc to close."
        try:
            async with self.busy_state(
                busy_msg,
                disable_selectors=self._BUSY_CONTROL_SELECTORS,
                loading_selectors=self._LOADING_TARGET_SELECTORS,
                banner_selector="#lbl-daemon-busy",
            ):
                state = await self._query_watcher_state(target)
                if not state.get("running"):
                    self._set_error(
                        f"No running watcher for '{target}'. Click Start first."
                    )
                    return

                client = DaemonIPCClient(target)
                cmd = "resume" if state.get("paused") else "pause"
                try:
                    await client.send_command(cmd, timeout=2.0)
                except (TimeoutError, OSError, RuntimeError, ValueError) as err:
                    self._set_error(f"Failed to {cmd} daemon: {err}")
                    return

                await self._refresh_watchers(busy_message=busy_msg)
        finally:
            if self.is_mounted:
                self._sync_lifecycle_buttons()
        msg = (
            "Watchdog daemon resumed." if cmd == "resume" else "Watchdog daemon paused."
        )
        self.announce(msg, priority="assertive")

    @on(Button.Pressed, "#btn-daemon-stop")
    async def action_stop_selected(self) -> None:
        """Stop the selected watcher via IPC."""
        from app.core.ipc import DaemonIPCClient

        if self.is_busy:
            return
        self._set_error("")
        target = self._get_selected_dir()
        if not target:
            self._set_error("Select a watched folder first.")
            return

        busy_msg = f"Stopping daemon for {target}... Press Esc to close."
        try:
            async with self.busy_state(
                busy_msg,
                disable_selectors=self._BUSY_CONTROL_SELECTORS,
                loading_selectors=self._LOADING_TARGET_SELECTORS,
                banner_selector="#lbl-daemon-busy",
            ):
                state = self._row_states.get(target) or await self._query_watcher_state(
                    target
                )
                if not state.get("running"):
                    self._set_error(f"Watcher is already stopped for '{target}'.")
                    return

                client = DaemonIPCClient(target)
                try:
                    await client.send_command("stop", timeout=2.0)
                except (TimeoutError, OSError, RuntimeError, ValueError) as err:
                    self._set_error(f"Failed to stop daemon: {err}")
                    return

                await asyncio.sleep(0.15)
                await self._refresh_watchers(busy_message=busy_msg)
        finally:
            if self.is_mounted:
                self._sync_lifecycle_buttons()
        self.announce(f"Stopped watchdog daemon for {target}.", priority="assertive")

    @on(Button.Pressed, "#btn-daemon-remove")
    async def action_remove_selected(self) -> None:
        """Stop if active and remove the selected folder from WATCH_DIRECTORIES."""
        from app.core.ipc import DaemonIPCClient, is_process_alive, read_pid_file

        if self.is_busy:
            return
        self._set_error("")
        target = self._get_selected_dir()
        if not target:
            self._set_error("Select a watched folder to remove.")
            return

        busy_msg = f"Removing watched folder {target}... Press Esc to close."
        persisted = True
        try:
            async with self.busy_state(
                busy_msg,
                disable_selectors=self._BUSY_CONTROL_SELECTORS,
                loading_selectors=self._LOADING_TARGET_SELECTORS,
                banner_selector="#lbl-daemon-busy",
            ):
                state = self._row_states.get(target) or await self._query_watcher_state(
                    target
                )
                if state.get("running"):
                    try:
                        await DaemonIPCClient(target).send_command("stop", timeout=2.0)
                    except (TimeoutError, OSError, RuntimeError, ValueError) as err:
                        self._set_error(
                            f"Cannot remove '{target}': failed to stop running watcher ({err}). "
                            "Stop the daemon manually or retry."
                        )
                        return

                    deadline = time.monotonic() + 1.5
                    alive_pid: int | None = None
                    while True:
                        pid_info = await asyncio.to_thread(read_pid_file, target)
                        if not pid_info:
                            alive_pid = None
                            break
                        pid = pid_info.get("pid")
                        if not isinstance(pid, int) or not is_process_alive(pid):
                            alive_pid = None
                            break
                        alive_pid = pid
                        if time.monotonic() >= deadline:
                            break
                        await asyncio.sleep(0.15)

                    if alive_pid is not None:
                        self._set_error(
                            f"Cannot remove '{target}': watcher (PID {alive_pid}) is still running "
                            "after stop request. Stop the process manually and try again."
                        )
                        return

                norm_key = os.path.normcase(target)
                self._watch_dirs = [
                    p for p in self._watch_dirs if os.path.normcase(p) != norm_key
                ]
                persisted = self._persist_watch_dirs()
                await self._refresh_watchers(busy_message=busy_msg)
        finally:
            if self.is_mounted:
                self._sync_lifecycle_buttons()
        if persisted:
            self.announce(f"Removed watched folder: {target}.", priority="assertive")

    @on(Button.Pressed, "#btn-daemon-start-all")
    async def action_start_all(self) -> None:
        """Start detached background watchers for all configured WATCH_DIRECTORIES."""
        from app.core.daemon import start_all_daemons

        if self.is_busy:
            return
        self._set_error("")
        self._set_status("")
        if not self._watch_dirs:
            self._set_error("No watched folders configured to start.")
            return

        busy_msg = "Starting all watched folders... Press Esc to close."
        res: dict[str, Any] = {}
        try:
            async with self.busy_state(
                busy_msg,
                disable_selectors=self._BUSY_CONTROL_SELECTORS,
                loading_selectors=self._LOADING_TARGET_SELECTORS,
                banner_selector="#lbl-daemon-busy",
            ):
                self._persist_watch_dirs()
                res = await asyncio.to_thread(start_all_daemons, self.settings)
                await self._refresh_watchers(busy_message=busy_msg)
        finally:
            if self.is_mounted:
                self._sync_lifecycle_buttons()

        started = int(res.get("succeeded", 0))
        skipped = int(res.get("skipped", 0))
        failed = int(res.get("failed", 0))
        summary = f"Start All: {started} started, {skipped} skipped, {failed} failed."
        if failed > 0:
            self._set_error(summary)
        else:
            self._set_status(summary)
            self.announce(summary, priority="assertive")

    async def _run_batch_control(self, action: str, label: str) -> None:
        """Execute pause/resume/stop across all active watchers and refresh table."""
        from app.core.daemon import control_all_daemons

        if self.is_busy:
            return
        self._set_error("")
        self._set_status("")
        busy_msg = f"{label}... Press Esc to close."
        res: dict[str, Any] = {}
        try:
            async with self.busy_state(
                busy_msg,
                disable_selectors=self._BUSY_CONTROL_SELECTORS,
                loading_selectors=self._LOADING_TARGET_SELECTORS,
                banner_selector="#lbl-daemon-busy",
            ):
                res = await asyncio.to_thread(
                    control_all_daemons, action, self.settings
                )
                if action == "stop":
                    await asyncio.sleep(0.15)
                await self._refresh_watchers(busy_message=busy_msg)
        finally:
            if self.is_mounted:
                self._sync_lifecycle_buttons()

        succeeded = int(res.get("succeeded", 0))
        skipped = int(res.get("skipped", 0))
        failed = int(res.get("failed", 0))
        summary = f"{label}: {succeeded} succeeded, {skipped} skipped, {failed} failed."
        if failed > 0:
            self._set_error(summary)
        else:
            self._set_status(summary)
            self.announce(summary, priority="assertive")

    @on(Button.Pressed, "#btn-daemon-pause-all")
    async def action_pause_all(self) -> None:
        """Pause all active background watchers."""
        await self._run_batch_control("pause", "Pause All")

    @on(Button.Pressed, "#btn-daemon-resume-all")
    async def action_resume_all(self) -> None:
        """Resume all paused background watchers."""
        await self._run_batch_control("resume", "Resume All")

    @on(Button.Pressed, "#btn-daemon-stop-all")
    async def action_stop_all(self) -> None:
        """Stop all running background watchers."""
        await self._run_batch_control("stop", "Stop All")

    @staticmethod
    def _empty_watch_list_notice() -> str:
        """Return inline warning text explaining that empty WATCH_DIRECTORIES has no automation targets."""
        return (
            "No watched folders are configured in WATCH_DIRECTORIES; "
            "daemon start --all and daemon run-all will have no target folders "
            "until a directory is added."
        )

    @on(Checkbox.Changed, "#chk-daemon-autostart")
    async def on_autostart_toggled(self, event: Checkbox.Changed) -> None:
        """Enable or disable user-level OS login autostart when checkbox changes."""
        from app.core.os_scheduler import disable_autostart, enable_autostart

        desired = bool(event.value)
        if desired == self._applied_autostart:
            return
        prev_autostart = self._applied_autostart
        self._set_error("")
        self._set_warning("")
        self._set_status("")
        empty_watch_list = desired and not self._watch_dirs
        busy_msg = (
            "Enabling OS login autostart..."
            if desired
            else "Disabling OS login autostart..."
        )
        try:
            async with self.busy_state(
                busy_msg,
                disable_selectors=self._BUSY_CONTROL_SELECTORS,
                loading_selectors=self._LOADING_TARGET_SELECTORS,
                banner_selector="#lbl-daemon-busy",
            ):
                if desired:
                    res = await asyncio.to_thread(enable_autostart, self.settings)
                else:
                    res = await asyncio.to_thread(disable_autostart)
        except (OSError, ValueError, RuntimeError) as err:
            self._set_error(f"Failed to update autostart: {err}")
            with contextlib.suppress(NoMatches, LookupError, AttributeError):
                self.query_one(
                    "#chk-daemon-autostart", Checkbox
                ).value = self._applied_autostart
            return
        finally:
            if self.is_mounted:
                self._sync_lifecycle_buttons()

        if not self.is_mounted:
            return

        warnings = [
            str(w).strip() for w in (res.get("warnings") or []) if str(w).strip()
        ]
        registered = res.get("registered", not warnings)
        failed = desired and (res.get("status") == "failed" or registered is False)
        if failed or warnings or registered is False:
            detail = (
                "; ".join(warnings) if warnings else "OS registration did not complete"
            )
            if desired:
                self._applied_autostart = prev_autostart
                with contextlib.suppress(NoMatches, LookupError, AttributeError):
                    chk = self.query_one("#chk-daemon-autostart", Checkbox)
                    if chk.value != prev_autostart:
                        chk.value = prev_autostart
                warn_msg = (
                    f"Warning: OS login autostart registration failed ({detail}). "
                    "Changes were rolled back."
                )
            else:
                self._applied_autostart = bool(res.get("enabled", False))
                warn_msg = (
                    f"Warning: OS login autostart disabled with notices ({detail})."
                )
            if empty_watch_list:
                warn_msg = f"{warn_msg} {self._empty_watch_list_notice()}"
            self._set_warning(warn_msg)
            return

        self._applied_autostart = bool(res.get("enabled", desired))
        msg = (
            f"Enabled OS login autostart ({res.get('backend', 'os')})."
            if self._applied_autostart
            else "Disabled OS login autostart."
        )
        if empty_watch_list:
            self._set_warning(f"Warning: {msg} {self._empty_watch_list_notice()}")
            return
        self._set_status(msg)
        self.announce(msg, priority="assertive")

    @on(Select.Changed, "#select-daemon-schedule")
    async def on_schedule_changed(self, event: Select.Changed) -> None:
        """Register or clear user-level OS scheduled sweeps when selector changes."""
        from app.core.os_scheduler import clear_schedule, set_schedule

        val = str(event.value) if event.value is not None else "off"
        if val == self._applied_schedule:
            return
        prev_schedule = self._applied_schedule
        self._set_error("")
        self._set_warning("")
        self._set_status("")
        empty_watch_list = val != "off" and not self._watch_dirs
        busy_msg = (
            "Clearing scheduled sweep..."
            if val == "off"
            else f"Setting scheduled sweep ({val})..."
        )
        try:
            async with self.busy_state(
                busy_msg,
                disable_selectors=self._BUSY_CONTROL_SELECTORS,
                loading_selectors=self._LOADING_TARGET_SELECTORS,
                banner_selector="#lbl-daemon-busy",
            ):
                if val == "off":
                    res = await asyncio.to_thread(clear_schedule)
                    msg = "Cleared OS scheduled sweep."
                else:
                    res = await asyncio.to_thread(set_schedule, val, self.settings)
                    applied_interval = str(res.get("interval", val))
                    msg = f"Scheduled OS sweep: {applied_interval} ({res.get('backend', 'os')})."
        except (OSError, ValueError, RuntimeError) as err:
            self._set_error(f"Failed to update schedule: {err}")
            with contextlib.suppress(NoMatches, LookupError, AttributeError):
                self.query_one(
                    "#select-daemon-schedule", Select
                ).value = self._applied_schedule
            return
        finally:
            if self.is_mounted:
                self._sync_lifecycle_buttons()

        if not self.is_mounted:
            return

        warnings = [
            str(w).strip() for w in (res.get("warnings") or []) if str(w).strip()
        ]
        registered = res.get("registered", not warnings)
        failed = val != "off" and (res.get("status") == "failed" or registered is False)
        if failed or warnings or registered is False:
            detail = (
                "; ".join(warnings) if warnings else "OS registration did not complete"
            )
            if val != "off":
                self._applied_schedule = prev_schedule
                with contextlib.suppress(NoMatches, LookupError, AttributeError):
                    sel = self.query_one("#select-daemon-schedule", Select)
                    if sel.value != prev_schedule:
                        sel.value = prev_schedule
                if prev_schedule != "off":
                    warn_msg = (
                        f"Warning: Scheduled sweep registration failed ({detail}). "
                        "Previous schedule restored."
                    )
                else:
                    warn_msg = (
                        f"Warning: Scheduled sweep registration failed ({detail}). "
                        "Changes were rolled back."
                    )
            else:
                self._applied_schedule = "off"
                warn_msg = (
                    f"Warning: OS scheduled sweep cleared with notices ({detail})."
                )
            if empty_watch_list:
                warn_msg = f"{warn_msg} {self._empty_watch_list_notice()}"
            self._set_warning(warn_msg)
            return

        self._applied_schedule = (
            "off" if val == "off" else str(res.get("interval", val))
        )
        if empty_watch_list:
            self._set_warning(f"Warning: {msg} {self._empty_watch_list_notice()}")
            return
        self._set_status(msg)
        self.announce(msg, priority="assertive")

    @staticmethod
    def _build_unsaved_modal() -> UnsavedChangesModal:
        """Build the unsaved-changes confirmation dialog for DaemonWatchManagerModal."""
        return UnsavedChangesModal(
            title="Unsaved Daemon Timing Changes",
            info_message="You have unsaved debounce timing edits in Daemon Watch Manager.",
            warning_message=(
                "Choose Save & Close to apply them, Discard Changes to close without saving, "
                "or Keep Editing to stay in Daemon Watch Manager."
            ),
            info_widget_id="lbl-unsaved-daemon-info",
            warning_widget_id="lbl-unsaved-daemon-warning",
            announcement_text=(
                "Unsaved daemon timing changes. Choose Save & Close, Discard Changes, or Keep Editing."
            ),
        )

    def _dismiss_modal(self) -> None:
        """Dismiss DaemonWatchManagerModal with the current watched directories payload."""
        self.dismiss({"watch_directories": list(self._watch_dirs)})

    @on(Button.Pressed, "#btn-close")
    def action_cancel(self) -> None:
        """Close the daemon watch manager modal, prompting confirmation if timing edits are unsaved."""
        self._confirm_or_dismiss_unsaved(
            has_unsaved=self._has_unsaved_timing_changes,
            modal_factory=self._build_unsaved_modal,
            on_save=self.action_save_timing,
            on_dismiss=self._dismiss_modal,
            keep_editing_announcement="Returned to Daemon Watch Manager with edits intact.",
            dismiss_after_save=True,
        )
