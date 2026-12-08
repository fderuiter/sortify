"""Background watchdog daemon manager modal for AutoSorterTUI."""

import asyncio
import contextlib
import logging
import os
from typing import Any

from textual import on
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.css.query import NoMatches
from textual.widgets import Button, DataTable, Input, Label, Static

from app.ui.heading import Heading
from app.ui.layout import ModalBox, ResponsiveModalScreen

logger = logging.getLogger(__name__)


class DaemonWatchManagerModal(ResponsiveModalScreen[dict[str, Any] | None]):
    """Modal dialog for managing background watched folders and daemon timing."""

    BINDINGS = [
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
        height: 8;
        min-height: 5;
        width: 100%;
        margin-bottom: 1;
        border: solid $primary;
    }
    .add-row {
        layout: horizontal;
        height: auto;
        width: 100%;
        margin-bottom: 0;
    }
    #input-watch-dir {
        width: 1fr;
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
    Button:focus, Input:focus, DataTable:focus {
        border: heavy $accent;
        text-style: bold;
    }
    DaemonWatchManagerModal {
        &.compact .button-row {
            margin-top: 0;
        }
        &.compact #watch-dirs-table {
            height: 5;
            min-height: 4;
            margin-bottom: 0;
        }
        &.narrow .button-row {
            grid-size: 2;
            grid-columns: 1fr 1fr;
        }
        &.narrow .add-row,
        &.narrow .timing-row {
            layout: vertical;
        }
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

    def _persist_watch_dirs(self) -> None:
        """Persist updated WATCH_DIRECTORIES to settings."""
        if self.settings is None:
            return
        try:
            self.settings.WATCH_DIRECTORIES = list(self._watch_dirs)
            if hasattr(self.settings, "save") and callable(self.settings.save):
                self.settings.save()
        except (OSError, ValueError, RuntimeError, AttributeError) as err:
            self._set_error(f"Failed to save watched folders: {err}")

    def _set_error(self, message: str) -> None:
        """Display or hide inline validation/IPC error text."""
        with contextlib.suppress(NoMatches, LookupError, AttributeError):
            lbl = self.query_one("#lbl-daemon-error", Static)
            lbl.update(message)
            if message:
                lbl.remove_class("hidden")
            else:
                lbl.add_class("hidden")
        if message:
            self.announce(message, priority="assertive")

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
                    btn_add = Button(
                        "Add Folder", id="btn-add-watch", variant="primary"
                    )
                    btn_add.tooltip = "Validate and add folder to watched directories"
                    yield btn_add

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

            with Horizontal(classes="button-row"):
                btn_start = Button("Start", id="btn-daemon-start", variant="success")
                btn_start.tooltip = (
                    "Start a detached background watcher for the selected folder"
                )
                yield btn_start
                btn_toggle = Button(
                    "Pause/Resume", id="btn-daemon-toggle", variant="warning"
                )
                btn_toggle.tooltip = (
                    "Pause or resume background watching for the selected folder"
                )
                yield btn_toggle
                btn_stop = Button("Stop", id="btn-daemon-stop", variant="error")
                btn_stop.tooltip = (
                    "Stop the running background watcher for the selected folder"
                )
                yield btn_stop
                btn_remove = Button("Remove", id="btn-daemon-remove", variant="default")
                btn_remove.tooltip = "Stop (if active) and remove the selected folder from WATCH_DIRECTORIES"
                yield btn_remove
                btn_close = Button("Close", id="btn-close", variant="primary")
                btn_close.tooltip = "Close the daemon watch manager dialog"
                yield btn_close

    def on_mount(self) -> None:
        """Populate initial watched folders table and query live watcher status."""
        super().on_mount()
        self._watch_dirs = self._load_initial_watch_dirs()
        self.run_worker(self._refresh_watchers(), exclusive=False)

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
        """Inspect PID lockfile and live IPC status for a single watched folder."""
        from app.core.ipc import DaemonIPCClient, is_process_alive, read_pid_file

        pid_info = await asyncio.to_thread(read_pid_file, folder)
        if not pid_info:
            return {"status": "Stopped", "pid": "-", "running": False, "paused": False}

        pid = pid_info.get("pid")
        if not isinstance(pid, int) or not is_process_alive(pid):
            return {"status": "Stopped", "pid": "-", "running": False, "paused": False}

        try:
            client = DaemonIPCClient(folder)
            res = await client.send_command("status", timeout=1.0)
            if res.get("is_paused") is True or res.get("status") == "paused":
                return {
                    "status": "Paused",
                    "pid": str(pid),
                    "running": True,
                    "paused": True,
                }
            return {
                "status": "Active",
                "pid": str(pid),
                "running": True,
                "paused": False,
            }
        except (TimeoutError, OSError, RuntimeError, ValueError):
            return {
                "status": "Active",
                "pid": str(pid),
                "running": True,
                "paused": False,
            }

    async def _refresh_watchers(self) -> None:
        """Reload watcher status rows in the DataTable."""
        prev_selected = self._get_selected_dir()
        table = self.query_one("#watch-dirs-table", DataTable)
        table.clear()
        self._row_paths = list(self._watch_dirs)
        self._row_states.clear()

        for folder in self._row_paths:
            state = await self._query_watcher_state(folder)
            self._row_states[folder] = state
            table.add_row(state["status"], state["pid"], folder)

        if prev_selected and prev_selected in self._row_paths:
            idx = self._row_paths.index(prev_selected)
            with contextlib.suppress(IndexError, ValueError, AttributeError):
                table.move_cursor(row=idx)

    @on(Button.Pressed, "#btn-add-watch")
    async def action_add_folder(self) -> None:
        """Validate and add a folder from the input field into WATCH_DIRECTORIES."""
        from app.core.daemon import validate_watch_directory

        self._set_error("")
        inp = self.query_one("#input-watch-dir", Input)
        raw = inp.value.strip()
        try:
            validated = validate_watch_directory(raw, self.settings)
        except ValueError as err:
            self._set_error(str(err))
            return

        norm_key = os.path.normcase(validated)
        if not any(os.path.normcase(p) == norm_key for p in self._watch_dirs):
            self._watch_dirs.append(validated)
            self._persist_watch_dirs()
        inp.value = ""
        await self._refresh_watchers()
        self.announce(f"Added watched folder: {validated}", priority="assertive")

    @on(Button.Pressed, "#btn-save-timing")
    def action_save_timing(self) -> None:
        """Validate and persist DEBOUNCE_DELAY and MAX_DEBOUNCE_DELAY."""
        self._set_error("")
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
            return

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
                if hasattr(self.settings, "save") and callable(self.settings.save):
                    self.settings.save()
            except (OSError, ValueError, RuntimeError, AttributeError) as err:
                self._set_error(f"Failed to save timing settings: {err}")
                return

        self.announce("Saved daemon debounce timing.", priority="assertive")

    @on(Button.Pressed, "#btn-daemon-start")
    async def action_start_selected(self) -> None:
        """Start a detached background watcher for the selected or entered folder."""
        from app.core.daemon import spawn_detached_daemon, validate_watch_directory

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

        try:
            info = await asyncio.to_thread(spawn_detached_daemon, target, self.settings)
        except (ValueError, RuntimeError, OSError) as err:
            self._set_error(f"Failed to start daemon: {err}")
            return

        norm_key = os.path.normcase(target)
        if not any(os.path.normcase(p) == norm_key for p in self._watch_dirs):
            self._watch_dirs.append(target)
            self._persist_watch_dirs()

        await self._refresh_watchers()
        self.announce(
            f"Started watchdog daemon (PID {info.get('pid')}) for {target}.",
            priority="assertive",
        )

    @on(Button.Pressed, "#btn-daemon-toggle")
    async def action_toggle_selected(self) -> None:
        """Pause or resume the selected watcher via IPC."""
        from app.core.ipc import DaemonIPCClient

        self._set_error("")
        target = self._get_selected_dir()
        if not target:
            self._set_error("Select a watched folder first.")
            return

        state = await self._query_watcher_state(target)
        if not state.get("running"):
            self._set_error(f"No running watcher for '{target}'. Click Start first.")
            return

        client = DaemonIPCClient(target)
        cmd = "resume" if state.get("paused") else "pause"
        try:
            await client.send_command(cmd, timeout=2.0)
        except (TimeoutError, OSError, RuntimeError, ValueError) as err:
            self._set_error(f"Failed to {cmd} daemon: {err}")
            return

        await self._refresh_watchers()
        msg = (
            "Watchdog daemon resumed." if cmd == "resume" else "Watchdog daemon paused."
        )
        self.announce(msg, priority="assertive")

    @on(Button.Pressed, "#btn-daemon-stop")
    async def action_stop_selected(self) -> None:
        """Stop the selected watcher via IPC."""
        from app.core.ipc import DaemonIPCClient

        self._set_error("")
        target = self._get_selected_dir()
        if not target:
            self._set_error("Select a watched folder first.")
            return

        state = self._row_states.get(target) or await self._query_watcher_state(target)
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
        await self._refresh_watchers()
        self.announce(f"Stopped watchdog daemon for {target}.", priority="assertive")

    @on(Button.Pressed, "#btn-daemon-remove")
    async def action_remove_selected(self) -> None:
        """Stop if active and remove the selected folder from WATCH_DIRECTORIES."""
        from app.core.ipc import DaemonIPCClient

        self._set_error("")
        target = self._get_selected_dir()
        if not target:
            self._set_error("Select a watched folder to remove.")
            return

        state = self._row_states.get(target) or await self._query_watcher_state(target)
        if state.get("running"):
            with contextlib.suppress(TimeoutError, OSError, RuntimeError, ValueError):
                await DaemonIPCClient(target).send_command("stop", timeout=2.0)
                await asyncio.sleep(0.15)

        norm_key = os.path.normcase(target)
        self._watch_dirs = [
            p for p in self._watch_dirs if os.path.normcase(p) != norm_key
        ]
        self._persist_watch_dirs()
        await self._refresh_watchers()
        self.announce(f"Removed watched folder: {target}.", priority="assertive")

    @on(Button.Pressed, "#btn-close")
    def action_cancel(self) -> None:
        """Close the daemon watch manager modal."""
        self.dismiss({"watch_directories": list(self._watch_dirs)})
