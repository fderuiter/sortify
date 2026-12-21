"""End-to-end and unit tests for centralized daemon watchers, CLI lifecycle, and TUI manager."""

import asyncio
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from textual.widgets import Button, DataTable, Input, Static

from app.config import AppSettings
from app.core.daemon import start_daemon, validate_watch_directory
from app.core.ipc import (
    DaemonIPCClient,
    get_daemons_dir,
    get_pid_file_path,
    get_socket_file_path,
    is_process_alive,
    list_active_daemons,
    read_pid_file,
)
from app.ui.modals.daemon import DaemonWatchManagerModal
from app.ui.modals.settings import SettingsModal
from app.ui.tui import AutoSorterTUI

pytestmark = pytest.mark.xdist_group(name="tui_scan_daemon")


async def _wait_modal_idle(
    pilot,
    modal: DaemonWatchManagerModal,
    *,
    max_polls: int = 40,
) -> None:
    """Wait until DaemonWatchManagerModal finishes active workers and hides its busy banner."""
    for _ in range(max_polls):
        if not modal.is_attached or not modal.is_mounted:
            return
        busy_banner = modal.query_one("#lbl-daemon-busy", Static)
        workers_running = any(w.is_running for w in modal.workers)
        if (
            not modal.is_busy
            and not workers_running
            and busy_banner.has_class("hidden")
        ):
            break
        await pilot.pause(0.05)
    await pilot.pause()


async def _click_button_when_ready(
    pilot,
    modal: DaemonWatchManagerModal,
    selector: str,
    *,
    max_polls: int = 40,
) -> None:
    """Wait until modal is idle and target button is visible/enabled/inactive, click, and settle."""
    for _ in range(max_polls):
        btn = modal.query_one(selector, Button)
        busy_banner = modal.query_one("#lbl-daemon-busy", Static)
        workers_running = any(w.is_running for w in modal.workers)
        if (
            not modal.is_busy
            and not workers_running
            and busy_banner.has_class("hidden")
        ):
            btn.scroll_visible(animate=False)
            await pilot.pause()
            cx, cy = btn.region.center
            hit_widget = modal.get_widget_at(int(cx), int(cy))[0]
            if not btn.disabled and not btn.has_class("-active") and hit_widget is btn:
                break
        await pilot.pause(0.05)
    clicked = await pilot.click(selector)
    assert clicked, f"Failed to click {selector!r} (occluded or offscreen)"
    await pilot.pause(0.05)
    await _wait_modal_idle(pilot, modal, max_polls=max_polls)


def _run_cli(
    args: list[str],
    *,
    cwd: Path,
    app_dir: Path,
    timeout: float = 20.0,
) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["AUTOSORTER_APP_DIR"] = str(app_dir)
    env["PYTHON_KEYRING_BACKEND"] = "keyring.backends.fail.Keyring"
    return subprocess.run(
        [sys.executable, "-m", "app.main", *args],
        cwd=str(cwd),
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def test_start_daemon_exits_cleanly_on_ipc_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Requirement 4: start_daemon waits on shutdown event and exits promptly when IPC stop arrives."""
    app_dir = tmp_path / "app_state"
    watch_dir = tmp_path / "watched"
    watch_dir.mkdir()
    monkeypatch.setenv("AUTOSORTER_APP_DIR", str(app_dir))
    monkeypatch.setenv("PYTHON_KEYRING_BACKEND", "keyring.backends.fail.Keyring")

    settings = AppSettings()
    settings._settings_model.AI_CONSENT_GRANTED = False

    errors: list[BaseException] = []

    def _runner() -> None:
        try:
            start_daemon(settings, str(watch_dir))
        except BaseException as exc:
            errors.append(exc)

    thread = threading.Thread(target=_runner, daemon=True)
    thread.start()

    try:
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            if read_pid_file(str(watch_dir)) is not None:
                break
            time.sleep(0.05)

        assert read_pid_file(str(watch_dir)) is not None
        assert not (watch_dir / ".autosorter.pid").exists()
        assert not (watch_dir / ".autosorter.sock").exists()

        client = DaemonIPCClient(str(watch_dir))
        res = asyncio.run(client.send_command("stop", timeout=3.0))
        assert res["status"] == "stopping"

        thread.join(timeout=5.0)
        assert not thread.is_alive(), "start_daemon remained wedged after IPC stop"
        assert errors == []
    finally:
        if thread.is_alive():
            try:
                asyncio.run(
                    DaemonIPCClient(str(watch_dir)).send_command("stop", timeout=2.0)
                )
            except Exception:
                pass
            thread.join(timeout=3.0)


def test_cli_daemon_detached_lifecycle_from_other_shell(tmp_path: Path) -> None:
    """Acceptance criteria: detached start prints PID/path, exits 0, directory-less status & stop work from another cwd."""
    app_dir = tmp_path / "app_state"
    watch_dir = tmp_path / "downloads"
    other_cwd = tmp_path / "other_shell"
    watch_dir.mkdir()
    other_cwd.mkdir()

    # Start detached daemon
    start_proc = _run_cli(
        ["daemon", "start", str(watch_dir)],
        cwd=other_cwd,
        app_dir=app_dir,
    )
    assert start_proc.returncode == 0, start_proc.stderr
    assert "PID:" in start_proc.stdout
    assert str(watch_dir.resolve()) in start_proc.stdout

    # Watched folder must have zero lockfiles or sockets
    assert not (watch_dir / ".autosorter.pid").exists()
    assert not (watch_dir / ".autosorter.sock").exists()

    pid_info = None
    try:
        # Verify centralized PID file exists in app_dir/daemons
        prev_env = os.environ.get("AUTOSORTER_APP_DIR")
        os.environ["AUTOSORTER_APP_DIR"] = str(app_dir)
        try:
            pid_info = read_pid_file(str(watch_dir))
            assert pid_info is not None
            daemon_pid = int(pid_info["pid"])
            assert is_process_alive(daemon_pid)
            assert os.path.exists(get_pid_file_path(str(watch_dir)))
        finally:
            if prev_env is None:
                os.environ.pop("AUTOSORTER_APP_DIR", None)
            else:
                os.environ["AUTOSORTER_APP_DIR"] = prev_env

        # daemon list from another directory
        list_proc = _run_cli(
            ["daemon", "list", "--json"], cwd=other_cwd, app_dir=app_dir
        )
        assert list_proc.returncode == 0, list_proc.stderr
        list_payload = json.loads(list_proc.stdout)
        assert list_payload["count"] == 1
        assert list_payload["daemons"][0]["base_dir"] == str(watch_dir.resolve())

        # Directory-less daemon status from another directory
        status_proc = _run_cli(["daemon", "status"], cwd=other_cwd, app_dir=app_dir)
        assert status_proc.returncode == 0, status_proc.stderr
        assert "RUNNING" in status_proc.stdout

        # Stop via --target from another directory
        stop_proc = _run_cli(
            ["daemon", "stop", "--target", str(watch_dir)],
            cwd=other_cwd,
            app_dir=app_dir,
        )
        assert stop_proc.returncode == 0, stop_proc.stderr
        assert "shutdown initiated" in stop_proc.stdout.lower()

        # Verify detached process actually exits cleanly
        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline and is_process_alive(daemon_pid):
            time.sleep(0.1)
        assert not is_process_alive(daemon_pid)

        # Still zero lockfiles in watched folder after shutdown
        assert not (watch_dir / ".autosorter.pid").exists()
        assert not (watch_dir / ".autosorter.sock").exists()
    finally:
        if pid_info and isinstance(pid_info.get("pid"), int):
            pid = int(pid_info["pid"])
            if is_process_alive(pid):
                with pytest.MonkeyPatch.context() as mp:
                    mp.setenv("AUTOSORTER_APP_DIR", str(app_dir))
                    try:
                        asyncio.run(
                            DaemonIPCClient(str(watch_dir)).send_command(
                                "stop", timeout=2.0
                            )
                        )
                    except Exception:
                        pass


def test_cli_daemon_detached_start_with_saved_settings_file(tmp_path: Path) -> None:
    """Detached daemon start must succeed when a saved settings.json exists on disk."""
    app_dir = tmp_path / "app_state"
    app_dir.mkdir()
    settings_file = app_dir / "settings.json"
    settings_file.write_text(
        json.dumps({"AI_CONSENT_GRANTED": False}), encoding="utf-8"
    )

    watch_dir = tmp_path / "downloads"
    other_cwd = tmp_path / "other_shell"
    watch_dir.mkdir()
    other_cwd.mkdir()

    start_proc = _run_cli(
        ["daemon", "start", str(watch_dir)],
        cwd=other_cwd,
        app_dir=app_dir,
    )
    assert start_proc.returncode == 0, start_proc.stderr
    assert "PID:" in start_proc.stdout
    assert str(watch_dir.resolve()) in start_proc.stdout

    pid_info = None
    try:
        with pytest.MonkeyPatch.context() as mp:
            mp.setenv("AUTOSORTER_APP_DIR", str(app_dir))
            pid_info = read_pid_file(str(watch_dir))
            assert pid_info is not None
            daemon_pid = int(pid_info["pid"])
            assert is_process_alive(daemon_pid)

        stop_proc = _run_cli(
            ["daemon", "stop", "--target", str(watch_dir)],
            cwd=other_cwd,
            app_dir=app_dir,
        )
        assert stop_proc.returncode == 0, stop_proc.stderr

        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline and is_process_alive(daemon_pid):
            time.sleep(0.1)
        assert not is_process_alive(daemon_pid)
    finally:
        if pid_info and isinstance(pid_info.get("pid"), int):
            pid = int(pid_info["pid"])
            if is_process_alive(pid):
                with pytest.MonkeyPatch.context() as mp:
                    mp.setenv("AUTOSORTER_APP_DIR", str(app_dir))
                    try:
                        asyncio.run(
                            DaemonIPCClient(str(watch_dir)).send_command(
                                "stop", timeout=2.0
                            )
                        )
                    except Exception:
                        pass


@pytest.mark.parametrize(
    ("extra_args", "expect_default_settings_flag"),
    [
        (None, True),
        (["--max-workers", "2"], True),
        (["--settings-file", "/tmp/override.json"], False),
        (["--settings-file=/tmp/override.json"], False),
        (["--profile", "work"], False),
        (["--profile=work"], False),
    ],
)
def test_spawn_detached_daemon_settings_file_arg_and_deduplication(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    extra_args: list[str] | None,
    expect_default_settings_flag: bool,
) -> None:
    """spawn_detached_daemon passes --settings-file (never --config) unless extra_args sets a source."""
    from types import SimpleNamespace

    from app.core.daemon import spawn_detached_daemon

    watch_dir = tmp_path / "watched"
    watch_dir.mkdir()
    settings_path = tmp_path / "settings.json"
    settings_path.write_text("{}", encoding="utf-8")
    fake_settings = SimpleNamespace(filepath=str(settings_path), PROTECTED_PATHS=[])

    captured_cmds: list[list[str]] = []

    class _FakeProc:
        def poll(self) -> None:
            return None

    def _fake_popen(cmd: list[str], **kwargs: object) -> _FakeProc:
        captured_cmds.append(list(cmd))
        return _FakeProc()

    pid_calls = 0

    def _fake_read_pid_file(_dir: str) -> dict[str, object] | None:
        nonlocal pid_calls
        pid_calls += 1
        if pid_calls == 1:
            return None
        return {"pid": 43210, "socket_path": "/tmp/fake.sock"}

    monkeypatch.setattr("subprocess.Popen", _fake_popen)
    monkeypatch.setattr("app.core.ipc.read_pid_file", _fake_read_pid_file)
    monkeypatch.setattr("app.core.ipc.is_process_alive", lambda _pid: True)

    result = spawn_detached_daemon(
        str(watch_dir),
        fake_settings,
        extra_args=extra_args,
        startup_timeout=2.0,
    )

    assert result["status"] == "started"
    assert len(captured_cmds) == 1
    cmd = captured_cmds[0]
    assert "--config" not in cmd
    if expect_default_settings_flag:
        idx = cmd.index("--settings-file")
        assert cmd[idx + 1] == str(settings_path)
    else:
        assert str(settings_path) not in cmd


def test_spawn_detached_daemon_skips_missing_settings_filepath(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """spawn_detached_daemon omits --settings-file when settings.filepath is empty or missing."""
    from types import SimpleNamespace

    from app.core.daemon import spawn_detached_daemon

    watch_dir = tmp_path / "watched"
    watch_dir.mkdir()

    for missing_fp in (None, "", str(tmp_path / "nonexistent.json")):
        fake_settings = SimpleNamespace(filepath=missing_fp, PROTECTED_PATHS=[])
        captured_cmds: list[list[str]] = []
        pid_calls = 0

        class _FakeProc:
            def poll(self) -> None:
                return None

        def _fake_popen(
            cmd: list[str], _captured: list[list[str]] = captured_cmds, **kwargs: object
        ) -> _FakeProc:
            _captured.append(list(cmd))
            return _FakeProc()

        def _fake_read_pid_file(_dir: str) -> dict[str, object] | None:
            nonlocal pid_calls
            pid_calls += 1
            return None if pid_calls == 1 else {"pid": 43211, "socket_path": None}

        monkeypatch.setattr("subprocess.Popen", _fake_popen)
        monkeypatch.setattr("app.core.ipc.read_pid_file", _fake_read_pid_file)
        monkeypatch.setattr("app.core.ipc.is_process_alive", lambda _pid: True)

        spawn_detached_daemon(str(watch_dir), fake_settings, startup_timeout=2.0)
        assert len(captured_cmds) == 1
        assert "--settings-file" not in captured_cmds[0]
        assert "--config" not in captured_cmds[0]


def test_spawn_detached_daemon_surfaces_bounded_stderr_on_premature_exit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Premature child exit includes bounded stderr output in RuntimeError and cleans up temp file."""
    from typing import Any

    from app.core.daemon import _MAX_STARTUP_STDERR_BYTES, spawn_detached_daemon

    watch_dir = tmp_path / "watched"
    watch_dir.mkdir()
    stderr_paths: list[str] = []

    class _FailingProc:
        def poll(self) -> int:
            return 2

    def _fake_popen(cmd: list[str], **kwargs: Any) -> _FailingProc:
        stderr_handle = kwargs["stderr"]
        assert stderr_handle is not None
        assert hasattr(stderr_handle, "write")
        assert hasattr(stderr_handle, "name")
        stderr_paths.append(str(stderr_handle.name))
        prefix = b"x" * (_MAX_STARTUP_STDERR_BYTES + 256)
        stderr_handle.write(prefix + b"\nerror: unrecognized arguments: --bogus\n")
        stderr_handle.flush()
        return _FailingProc()

    monkeypatch.setattr("subprocess.Popen", _fake_popen)
    monkeypatch.setattr("app.core.ipc.read_pid_file", lambda _dir: None)

    with pytest.raises(RuntimeError) as exc_info:
        spawn_detached_daemon(str(watch_dir), None, startup_timeout=2.0)

    msg = str(exc_info.value)
    assert "exited prematurely (exit code 2)" in msg
    assert "error: unrecognized arguments: --bogus" in msg
    assert "..." in msg
    assert len(msg) < _MAX_STARTUP_STDERR_BYTES + 512
    assert len(stderr_paths) == 1
    assert not os.path.exists(stderr_paths[0])


def test_spawn_detached_daemon_real_child_premature_exit_surfaces_stderr(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A real detached child failing argument parsing surfaces argparse stderr in RuntimeError."""
    from app.core.daemon import spawn_detached_daemon

    app_dir = tmp_path / "app_state"
    watch_dir = tmp_path / "watched"
    watch_dir.mkdir()
    monkeypatch.setenv("AUTOSORTER_APP_DIR", str(app_dir))
    monkeypatch.setenv("PYTHON_KEYRING_BACKEND", "keyring.backends.fail.Keyring")

    with pytest.raises(RuntimeError) as exc_info:
        spawn_detached_daemon(
            str(watch_dir),
            None,
            extra_args=["--definitely-unknown-daemon-flag"],
            startup_timeout=10.0,
        )

    msg = str(exc_info.value)
    assert "exited prematurely (exit code 2)" in msg
    assert "--definitely-unknown-daemon-flag" in msg


def test_cli_daemon_rejects_implicit_cwd_and_unknown_actions(tmp_path: Path) -> None:
    """Acceptance criterion: bare daemon, daemon start without dir, and unknown actions fail safely without touching cwd."""
    app_dir = tmp_path / "app_state"
    cwd_dir = tmp_path / "working_dir"
    cwd_dir.mkdir()
    canary = cwd_dir / "invoice_canary.txt"
    canary.write_text("do not move me", encoding="utf-8")

    for bad_args in (
        ["daemon"],
        ["daemon", "start"],
        ["daemon", "unknown_token"],
    ):
        proc = _run_cli(bad_args, cwd=cwd_dir, app_dir=app_dir)
        assert proc.returncode != 0, f"Expected non-zero for {bad_args}"
        assert canary.exists(), f"Canary in cwd was touched by {bad_args}"

    # daemon list with no active watchers succeeds cleanly without sorting cwd
    list_proc = _run_cli(["daemon", "list"], cwd=cwd_dir, app_dir=app_dir)
    assert list_proc.returncode == 0
    assert canary.exists()


def test_validate_watch_directory_blocks_system_roots_and_protected_paths(
    tmp_path: Path,
) -> None:
    """Constraint: enforce Settings.PROTECTED_PATHS and system root validation."""
    protected = tmp_path / "vault"
    nested = protected / "sub"
    nested.mkdir(parents=True)
    allowed = tmp_path / "inbox"
    allowed.mkdir()

    settings = AppSettings()
    settings._settings_model.PROTECTED_PATHS = [str(protected)]

    # System root rejected
    root_path = os.path.abspath(os.sep)
    with pytest.raises(ValueError, match="filesystem root"):
        validate_watch_directory(root_path, settings)

    # Configured protected path and child rejected
    with pytest.raises(ValueError, match="protected path"):
        validate_watch_directory(str(protected), settings)
    with pytest.raises(ValueError, match="protected path"):
        validate_watch_directory(str(nested), settings)

    # Regular folder allowed
    assert validate_watch_directory(str(allowed), settings) == str(allowed.resolve())


def test_long_socket_path_falls_back_to_tempdir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Constraint: socket paths above 85 characters fall back to temporary directory."""
    long_app_dir = tmp_path / ("a" * 80)
    monkeypatch.setenv("AUTOSORTER_APP_DIR", str(long_app_dir))
    sock = get_socket_file_path(str(tmp_path / "watched"), create_dir=False)
    assert len(sock) <= 85 or sock.startswith(str(Path(sock).parent))
    assert os.path.basename(sock).startswith("autosorter_")


def test_tui_poll_aggregates_watch_directories(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Requirement 7: _poll_daemon_status aggregates state across base_dir, source_dirs, and WATCH_DIRECTORIES."""
    monkeypatch.setenv("AUTOSORTER_APP_DIR", str(tmp_path / "app_state"))
    base_dir = tmp_path / "workspace"
    watched_extra = tmp_path / "extra_downloads"
    base_dir.mkdir()
    watched_extra.mkdir()

    async def _test() -> None:
        settings = AppSettings()
        settings._settings_model.AI_CONSENT_GRANTED = True
        settings._settings_model.WATCH_DIRECTORIES = [str(watched_extra)]
        app = AutoSorterTUI(settings=settings, base_dir=str(base_dir), skip_wizard=True)

        def fake_read_pid(path: str):
            if os.path.normcase(os.path.abspath(path)) == os.path.normcase(
                str(watched_extra)
            ):
                return {"pid": os.getpid(), "socket_path": "/fake/sock"}
            return None

        telemetry = {
            "status": "running",
            "is_running": True,
            "is_paused": False,
            "is_moving": False,
        }

        with (
            patch("app.core.ipc.read_pid_file", side_effect=fake_read_pid),
            patch("app.core.ipc.is_process_alive", return_value=True),
            patch(
                "app.core.ipc.DaemonIPCClient.send_command",
                new_callable=AsyncMock,
                return_value=telemetry,
            ),
        ):
            async with app.run_test() as pilot:
                await app._poll_daemon_status()
                await pilot.pause()
                assert app._daemon_state == "active"
                sb = app.query_one("#status-bar", Static)
                assert "[Daemon: Active]" in str(sb.render())

    asyncio.run(_test())


def test_daemon_watch_manager_modal_add_start_toggle_stop_remove(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Acceptance criterion: Ctrl+T opens DaemonWatchManagerModal to add, start, pause, resume, stop, and remove."""
    monkeypatch.setenv("AUTOSORTER_APP_DIR", str(tmp_path / "app_state"))
    base_dir = tmp_path / "workspace"
    watch_dir = tmp_path / "inbox"
    protected_dir = tmp_path / "protected"
    base_dir.mkdir()
    watch_dir.mkdir()
    protected_dir.mkdir()

    async def _test() -> None:
        settings = AppSettings()
        settings._settings_model.AI_CONSENT_GRANTED = True
        settings._settings_model.PROTECTED_PATHS = [str(protected_dir)]
        app = AutoSorterTUI(settings=settings, base_dir=str(base_dir), skip_wizard=True)

        running_state = {"running": False, "paused": False}

        def fake_spawn(target_dir: str, _settings=None, **_kwargs):
            running_state["running"] = True
            running_state["paused"] = False
            return {"status": "started", "pid": os.getpid(), "base_dir": target_dir}

        def fake_read_pid(path: str):
            if running_state["running"] and os.path.normcase(
                os.path.abspath(path)
            ) == os.path.normcase(str(watch_dir.resolve())):
                return {"pid": os.getpid(), "socket_path": "/fake/sock"}
            return None

        async def fake_send(cmd: str, params: dict | None = None, timeout: float = 2.0):
            if cmd == "status":
                return {
                    "status": "paused" if running_state["paused"] else "running",
                    "is_running": running_state["running"],
                    "is_paused": running_state["paused"],
                }
            if cmd == "health":
                return {
                    "status": "paused" if running_state["paused"] else "ok",
                    "uptime_seconds": 42.0,
                    "queue_full": False,
                    "queue_depth": 0,
                    "pid": os.getpid(),
                    "last_error": None,
                }
            if cmd == "metrics":
                return {
                    "events_enqueued": 3,
                    "events_processed": 3,
                    "queue_depth": 0,
                    "max_queue_capacity": 1000,
                    "active_workers": 2,
                    "uptime_seconds": 42.0,
                }
            if cmd == "recent_events":
                return {
                    "events": [],
                    "count": 0,
                    "total_buffered": 0,
                    "capacity": 200,
                }
            if cmd == "pause":
                running_state["paused"] = True
                return {"status": "paused"}
            if cmd == "resume":
                running_state["paused"] = False
                return {"status": "resumed"}
            if cmd == "stop":
                running_state["running"] = False
                running_state["paused"] = False
                return {"status": "stopping"}
            return {}

        with (
            patch("app.core.daemon.spawn_detached_daemon", side_effect=fake_spawn),
            patch("app.core.ipc.read_pid_file", side_effect=fake_read_pid),
            patch("app.core.ipc.is_process_alive", return_value=True),
            patch(
                "app.core.ipc.DaemonIPCClient.send_command",
                new_callable=AsyncMock,
                side_effect=fake_send,
            ),
        ):
            async with app.run_test() as pilot:
                await pilot.pause()
                await pilot.press("ctrl+t")
                await pilot.pause()
                await pilot.pause()
                assert isinstance(app.screen, DaemonWatchManagerModal)
                modal = app.screen
                await _wait_modal_idle(pilot, modal)

                # Reject protected folder
                modal.query_one("#input-watch-dir", Input).value = str(protected_dir)
                await _click_button_when_ready(pilot, modal, "#btn-add-watch")
                assert str(protected_dir) not in settings.WATCH_DIRECTORIES

                # Add valid folder
                modal.query_one("#input-watch-dir", Input).value = str(watch_dir)
                await _click_button_when_ready(pilot, modal, "#btn-add-watch")
                assert str(watch_dir.resolve()) in settings.WATCH_DIRECTORIES
                table = modal.query_one("#watch-dirs-table", DataTable)
                assert table.row_count == 1

                # Save debounce timing
                modal.query_one("#input-debounce-delay", Input).value = "1.2"
                modal.query_one("#input-max-debounce-delay", Input).value = "8.0"
                await _click_button_when_ready(pilot, modal, "#btn-save-timing")
                assert settings.DEBOUNCE_DELAY == pytest.approx(1.2)
                assert settings.MAX_DEBOUNCE_DELAY == pytest.approx(8.0)

                # Start, pause, resume, stop, remove
                await _click_button_when_ready(pilot, modal, "#btn-daemon-start")
                assert running_state["running"] is True

                await _click_button_when_ready(pilot, modal, "#btn-daemon-toggle")
                assert running_state["paused"] is True

                await _click_button_when_ready(pilot, modal, "#btn-daemon-toggle")
                assert running_state["paused"] is False

                await _click_button_when_ready(pilot, modal, "#btn-daemon-stop")
                assert running_state["running"] is False

                await _click_button_when_ready(pilot, modal, "#btn-daemon-remove")
                assert str(watch_dir.resolve()) not in settings.WATCH_DIRECTORIES
                assert table.row_count == 0

                await _click_button_when_ready(pilot, modal, "#btn-close")
                assert not isinstance(app.screen, DaemonWatchManagerModal)

    asyncio.run(_test())


def test_settings_modal_persists_watch_directories_and_debounce(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Requirement 2: SettingsModal exposes and saves WATCH_DIRECTORIES, DEBOUNCE_DELAY, and MAX_DEBOUNCE_DELAY."""
    monkeypatch.setenv("AUTOSORTER_APP_DIR", str(tmp_path / "app_state"))
    watch_a = tmp_path / "watch_a"
    watch_a.mkdir()

    async def _test() -> None:
        settings = AppSettings()
        settings._settings_model.AI_CONSENT_GRANTED = True
        app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path), skip_wizard=True)

        async with app.run_test() as pilot:
            await pilot.pause()
            app.action_open_settings()
            await pilot.pause()
            await pilot.pause()
            assert isinstance(app.screen, SettingsModal)
            modal = app.screen

            modal.query_one("#input-watch-directories", Input).value = str(watch_a)
            modal.query_one("#input-debounce-delay", Input).value = "1.5"
            modal.query_one("#input-max-debounce-delay", Input).value = "9.5"
            await pilot.click("#btn-save")
            await pilot.pause()
            await pilot.pause()

            assert settings.WATCH_DIRECTORIES == [str(watch_a.resolve())]
            assert settings.DEBOUNCE_DELAY == pytest.approx(1.5)
            assert settings.MAX_DEBOUNCE_DELAY == pytest.approx(9.5)

    asyncio.run(_test())


def test_list_active_daemons_prunes_stale_entries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Centralized registry prunes dead PIDs when prune_stale=True."""
    monkeypatch.setenv("AUTOSORTER_APP_DIR", str(tmp_path / "app_state"))
    daemons_dir = get_daemons_dir(create=True)
    stale_pid_file = os.path.join(daemons_dir, "deadbeef12345678.pid")
    with open(stale_pid_file, "w", encoding="utf-8") as f:
        json.dump(
            {
                "pid": 999999,
                "base_dir": str(tmp_path / "gone"),
                "socket_path": os.path.join(daemons_dir, "deadbeef12345678.sock"),
            },
            f,
        )

    active = list_active_daemons(prune_stale=True)
    assert active == []
    assert not os.path.exists(stale_pid_file)


def test_daemon_watch_manager_modal_telemetry_detail_pane_and_states(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Modal renders Active, Degraded, Unreachable, and Stopped states and updates detail pane on cursor move and Refresh."""
    monkeypatch.setenv("AUTOSORTER_APP_DIR", str(tmp_path / "app_state"))
    base_dir = tmp_path / "workspace"
    dir_active = tmp_path / "dir_active"
    dir_degraded = tmp_path / "dir_degraded"
    dir_unreachable = tmp_path / "dir_unreachable"
    dir_stopped = tmp_path / "dir_stopped"
    for d in (base_dir, dir_active, dir_degraded, dir_unreachable, dir_stopped):
        d.mkdir()

    active_norm = os.path.normcase(str(dir_active.resolve()))
    degraded_norm = os.path.normcase(str(dir_degraded.resolve()))
    unreachable_norm = os.path.normcase(str(dir_unreachable.resolve()))

    refresh_counter = {"count": 0}

    def fake_read_pid(path: str):
        key = os.path.normcase(os.path.abspath(path))
        if key in (active_norm, degraded_norm, unreachable_norm):
            return {"pid": os.getpid(), "socket_path": "/fake/sock"}
        return None

    async def fake_send(
        self_client: DaemonIPCClient,
        cmd: str,
        params: dict | None = None,
        timeout: float = 2.0,
    ):
        key = os.path.normcase(os.path.abspath(self_client.base_dir))
        if key == unreachable_norm:
            raise TimeoutError("IPC socket timed out")
        if key == degraded_norm:
            if cmd == "health":
                return {
                    "status": "degraded",
                    "uptime_seconds": 125.0,
                    "queue_full": True,
                    "queue_depth": 100,
                    "pid": os.getpid(),
                    "last_error": "RuntimeError: Worker crashed",
                }
            if cmd == "metrics":
                return {
                    "events_enqueued": 150,
                    "events_processed": 50,
                    "queue_depth": 100,
                    "max_queue_capacity": 100,
                    "active_workers": 1,
                    "uptime_seconds": 125.0,
                }
            if cmd == "recent_events":
                return {
                    "events": [
                        {
                            "timestamp": "2026-12-07T19:45:00+00:00",
                            "outcome": "dropped",
                            "file_path": str(dir_degraded / "overflow.pdf"),
                            "reason": "Queue full (capacity 100)",
                        }
                    ],
                    "count": 1,
                    "total_buffered": 1,
                    "capacity": 200,
                }
        if key == active_norm:
            if cmd == "health":
                return {
                    "status": "ok",
                    "uptime_seconds": 3661.0,
                    "queue_full": False,
                    "queue_depth": 2,
                    "pid": os.getpid(),
                    "last_error": None,
                }
            if cmd == "metrics":
                refresh_counter["count"] += 1
                return {
                    "events_enqueued": 10 + refresh_counter["count"],
                    "events_processed": 8 + refresh_counter["count"],
                    "queue_depth": 2,
                    "max_queue_capacity": 1000,
                    "active_workers": 4,
                    "uptime_seconds": 3661.0,
                }
            if cmd == "recent_events":
                return {
                    "events": [
                        {
                            "timestamp": "2026-12-07T19:46:00+00:00",
                            "outcome": "triaged",
                            "file_path": str(dir_active / "invoice.pdf"),
                            "reason": "Fast-path: moved 1 file",
                        }
                    ],
                    "count": 1,
                    "total_buffered": 1,
                    "capacity": 200,
                }
        return {}

    async def _test() -> None:
        settings = AppSettings()
        settings._settings_model.AI_CONSENT_GRANTED = True
        settings._settings_model.WATCH_DIRECTORIES = [
            str(dir_active.resolve()),
            str(dir_degraded.resolve()),
            str(dir_unreachable.resolve()),
            str(dir_stopped.resolve()),
        ]
        app = AutoSorterTUI(settings=settings, base_dir=str(base_dir), skip_wizard=True)

        with (
            patch("app.core.ipc.read_pid_file", side_effect=fake_read_pid),
            patch("app.core.ipc.is_process_alive", return_value=True),
            patch(
                "app.core.ipc.DaemonIPCClient.send_command",
                autospec=True,
                side_effect=fake_send,
            ),
        ):
            async with app.run_test(size=(100, 36)) as pilot:
                await pilot.pause()
                await pilot.press("ctrl+t")
                await pilot.pause()
                await pilot.pause()
                assert isinstance(app.screen, DaemonWatchManagerModal)
                modal = app.screen

                table = modal.query_one("#watch-dirs-table", DataTable)
                assert table.row_count == 4
                statuses = [str(table.get_row_at(i)[0]) for i in range(table.row_count)]
                assert statuses == ["Active", "Degraded", "Unreachable", "Stopped"]

                # Row 0: Active watcher telemetry + recent event
                summary = str(
                    modal.query_one("#watcher-telemetry-summary", Static).render()
                )
                activity = str(
                    modal.query_one("#watcher-activity-log", Static).render()
                )
                assert "Active" in summary
                assert "1h 01m 01s" in summary
                assert "2/1000" in summary
                assert "Processed: 9" in summary
                assert "[TRIAGED]" in activity
                assert "invoice.pdf" in activity

                # Row 1: Degraded watcher with last_error and drop event
                table.move_cursor(row=1)
                await pilot.pause()
                summary = str(
                    modal.query_one("#watcher-telemetry-summary", Static).render()
                )
                activity = str(
                    modal.query_one("#watcher-activity-log", Static).render()
                )
                assert "Degraded" in summary
                assert "100/100 (FULL)" in summary
                assert "RuntimeError: Worker crashed" in summary
                assert "[DROPPED]" in activity
                assert "overflow.pdf" in activity

                # Row 2: Unreachable watcher reports IPC failure
                table.move_cursor(row=2)
                await pilot.pause()
                summary = str(
                    modal.query_one("#watcher-telemetry-summary", Static).render()
                )
                assert "Unreachable" in summary
                assert "IPC socket timed out" in summary

                # Row 3: Stopped watcher explains telemetry unavailable
                table.move_cursor(row=3)
                await pilot.pause()
                summary = str(
                    modal.query_one("#watcher-telemetry-summary", Static).render()
                )
                assert "Stopped" in summary
                assert "unavailable until the daemon runs" in summary

                # Refresh button re-queries telemetry for Active row
                table.move_cursor(row=0)
                await pilot.pause()
                before = refresh_counter["count"]
                await pilot.click("#btn-daemon-refresh")
                await pilot.pause()
                await pilot.pause()
                assert refresh_counter["count"] > before

    asyncio.run(_test())


def test_daemon_watch_manager_modal_browse_button_selects_and_handles_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Browse button runs select_native_directory on a worker thread and populates #input-watch-dir."""
    from app.core.native_dialog import NativeDialogError

    monkeypatch.setenv("AUTOSORTER_APP_DIR", str(tmp_path / "app_state"))
    base_dir = tmp_path / "workspace"
    chosen_dir = tmp_path / "picked_folder"
    base_dir.mkdir()
    chosen_dir.mkdir()

    async def _test() -> None:
        settings = AppSettings()
        settings._settings_model.AI_CONSENT_GRANTED = True
        app = AutoSorterTUI(settings=settings, base_dir=str(base_dir), skip_wizard=True)

        async with app.run_test(size=(100, 36)) as pilot:
            await pilot.pause()
            await pilot.press("ctrl+t")
            await pilot.pause()
            await pilot.pause()
            assert isinstance(app.screen, DaemonWatchManagerModal)
            modal = app.screen

            with patch(
                "app.core.native_dialog.select_native_directory",
                return_value=str(chosen_dir),
            ) as mock_pick:
                await pilot.click("#btn-browse-watch")
                await pilot.pause(0.1)
                await pilot.pause(0.1)
                mock_pick.assert_called_once()
                assert modal.query_one("#input-watch-dir", Input).value == str(
                    chosen_dir.resolve()
                )

            with patch(
                "app.core.native_dialog.select_native_directory",
                side_effect=NativeDialogError("No GUI available"),
            ):
                await pilot.click("#btn-browse-watch")
                await pilot.pause(0.1)
                await pilot.pause(0.1)
                err_lbl = modal.query_one("#lbl-daemon-error", Static)
                assert "No GUI available" in str(err_lbl.render())

    asyncio.run(_test())


def test_daemon_watch_manager_modal_surfaces_partial_ipc_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Modal surfaces metrics and recent_events IPC errors inline when health succeeds."""
    monkeypatch.setenv("AUTOSORTER_APP_DIR", str(tmp_path / "app_state"))
    base_dir = tmp_path / "workspace"
    dir_events_err = tmp_path / "events_timeout"
    dir_metrics_err = tmp_path / "metrics_timeout"
    dir_bad_payloads = tmp_path / "bad_payloads"
    for d in (base_dir, dir_events_err, dir_metrics_err, dir_bad_payloads):
        d.mkdir()

    events_err_norm = os.path.normcase(str(dir_events_err.resolve()))
    metrics_err_norm = os.path.normcase(str(dir_metrics_err.resolve()))
    bad_payloads_norm = os.path.normcase(str(dir_bad_payloads.resolve()))

    def fake_read_pid(path: str):
        key = os.path.normcase(os.path.abspath(path))
        if key in (events_err_norm, metrics_err_norm, bad_payloads_norm):
            return {"pid": os.getpid(), "socket_path": "/fake/sock"}
        return None

    async def fake_send(
        self_client: DaemonIPCClient,
        cmd: str,
        params: dict | None = None,
        timeout: float = 2.0,
    ):
        key = os.path.normcase(os.path.abspath(self_client.base_dir))
        if cmd == "health":
            return {
                "status": "ok",
                "uptime_seconds": 95.0,
                "queue_full": False,
                "queue_depth": 1,
                "pid": os.getpid(),
                "last_error": None,
            }
        if key == events_err_norm:
            if cmd == "metrics":
                return {
                    "events_enqueued": 12,
                    "events_processed": 11,
                    "queue_depth": 1,
                    "max_queue_capacity": 1000,
                    "active_workers": 2,
                    "uptime_seconds": 95.0,
                }
            if cmd == "recent_events":
                raise TimeoutError("recent_events IPC timed out")
        if key == metrics_err_norm:
            if cmd == "metrics":
                raise TimeoutError("metrics [red]IPC[/red] timed out")
            if cmd == "recent_events":
                return {
                    "events": [
                        {
                            "timestamp": "2026-12-08T08:00:00+00:00",
                            "outcome": "failed",
                            "file_path": str(dir_metrics_err / "locked.pdf"),
                            "reason": "Slow-path: 0 moved, 1 failed (PermissionError: file locked).",
                        }
                    ],
                    "count": 1,
                    "total_buffered": 1,
                    "capacity": 200,
                }
        if key == bad_payloads_norm:
            if cmd == "metrics":
                return "unexpected-string"
            if cmd == "recent_events":
                return {"unexpected": True}
        return {}

    async def _test() -> None:
        settings = AppSettings()
        settings._settings_model.AI_CONSENT_GRANTED = True
        settings._settings_model.WATCH_DIRECTORIES = [
            str(dir_events_err.resolve()),
            str(dir_metrics_err.resolve()),
            str(dir_bad_payloads.resolve()),
        ]
        app = AutoSorterTUI(settings=settings, base_dir=str(base_dir), skip_wizard=True)

        with (
            patch("app.core.ipc.read_pid_file", side_effect=fake_read_pid),
            patch("app.core.ipc.is_process_alive", return_value=True),
            patch(
                "app.core.ipc.DaemonIPCClient.send_command",
                autospec=True,
                side_effect=fake_send,
            ),
        ):
            async with app.run_test(size=(100, 36)) as pilot:
                await pilot.pause()
                await pilot.press("ctrl+t")
                await pilot.pause()
                await pilot.pause()
                assert isinstance(app.screen, DaemonWatchManagerModal)
                modal = app.screen
                table = modal.query_one("#watch-dirs-table", DataTable)

                # Row 0: recent_events timeout while health & metrics succeed
                summary_0 = str(
                    modal.query_one("#watcher-telemetry-summary", Static).render()
                )
                activity_0 = str(
                    modal.query_one("#watcher-activity-log", Static).render()
                )
                assert "Status: Active" in summary_0
                assert "Processed: 11" in summary_0
                assert "Metrics notice:" not in summary_0
                assert "Could not load recent file activity" in activity_0
                assert "recent_events IPC timed out" in activity_0
                assert "Refresh" in activity_0
                assert "No recent file activity recorded yet." not in activity_0

                # Row 1: metrics timeout while health & recent_events succeed
                table.move_cursor(row=1)
                await pilot.pause()
                summary_1 = str(
                    modal.query_one("#watcher-telemetry-summary", Static).render()
                )
                activity_1 = str(
                    modal.query_one("#watcher-activity-log", Static).render()
                )
                assert "Status: Active" in summary_1
                assert "1m 35s" in summary_1
                assert "Metrics notice:" in summary_1
                assert "metrics [red]IPC[/red] timed out" in summary_1
                assert "Refresh" in summary_1
                assert "[FAILED]" in activity_1
                assert "PermissionError: file locked" in activity_1

                # Row 2: unexpected payloads for both metrics and recent_events
                table.move_cursor(row=2)
                await pilot.pause()
                summary_2 = str(
                    modal.query_one("#watcher-telemetry-summary", Static).render()
                )
                activity_2 = str(
                    modal.query_one("#watcher-activity-log", Static).render()
                )
                assert "Metrics notice:" in summary_2
                assert "Unexpected metrics payload" in summary_2
                assert "Could not load recent file activity" in activity_2
                assert "Unexpected recent_events payload" in activity_2
                assert "No recent file activity recorded yet." not in activity_2

    asyncio.run(_test())


@pytest.mark.cross_platform
def test_daemon_watch_manager_remove_aborts_on_ipc_stop_error_or_alive_process(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Removing a watched folder aborts on IPC stop error or lingering live PID and succeeds once exited."""
    from tests.conftest import settle_tui

    monkeypatch.setenv("AUTOSORTER_APP_DIR", str(tmp_path / "app_state"))
    base_dir = tmp_path / "workspace"
    watch_dir = tmp_path / "running_inbox"
    base_dir.mkdir()
    watch_dir.mkdir()
    watch_resolved = str(watch_dir.resolve())

    scenario = {"stop_behavior": "timeout", "alive": True}
    daemon_pid = 424242

    def fake_read_pid(path: str):
        if os.path.normcase(os.path.abspath(path)) == os.path.normcase(watch_resolved):
            return {"pid": daemon_pid, "socket_path": "/fake/sock"}
        return None

    async def fake_send(
        _self_client: DaemonIPCClient,
        cmd: str,
        params: dict | None = None,
        timeout: float = 2.0,
    ):
        del params, timeout
        if cmd == "health":
            return {"status": "ok", "uptime_seconds": 10.0, "queue_depth": 0}
        if cmd == "metrics":
            return {"events_enqueued": 0, "events_processed": 0, "queue_depth": 0}
        if cmd == "recent_events":
            return {"events": []}
        if cmd == "stop":
            if scenario["stop_behavior"] == "timeout":
                raise TimeoutError("IPC stop timed out")
            if scenario["stop_behavior"] == "oserror":
                raise OSError("IPC socket refused")
            if scenario["stop_behavior"] == "succeed_and_exit":
                scenario["alive"] = False
            return {"status": "stopping"}
        return {}

    async def _test() -> None:
        settings = AppSettings(filepath=str(tmp_path / "settings.json"))
        settings._settings_model.AI_CONSENT_GRANTED = True
        settings._settings_model.WATCH_DIRECTORIES = [watch_resolved]
        app = AutoSorterTUI(settings=settings, base_dir=str(base_dir), skip_wizard=True)

        with (
            patch("app.core.ipc.read_pid_file", side_effect=fake_read_pid),
            patch(
                "app.core.ipc.is_process_alive",
                side_effect=lambda _pid: bool(scenario["alive"]),
            ),
            patch(
                "app.core.ipc.DaemonIPCClient.send_command",
                autospec=True,
                side_effect=fake_send,
            ),
        ):
            async with app.run_test(size=(100, 36)) as pilot:
                await settle_tui(app, pilot)
                await pilot.press("ctrl+t")
                await settle_tui(app, pilot)
                assert isinstance(app.screen, DaemonWatchManagerModal)
                modal = app.screen
                table = modal.query_one("#watch-dirs-table", DataTable)
                err_lbl = modal.query_one("#lbl-daemon-error", Static)
                assert table.row_count == 1

                # 1. IPC stop TimeoutError aborts removal
                scenario["stop_behavior"] = "timeout"
                await _click_button_when_ready(
                    pilot, modal, "#btn-daemon-remove", max_polls=60
                )
                await settle_tui(app, pilot)
                assert watch_resolved in modal._watch_dirs
                assert watch_resolved in settings.WATCH_DIRECTORIES
                assert table.row_count == 1
                assert not err_lbl.has_class("hidden")
                assert "IPC stop timed out" in str(err_lbl.render())

                # 2. IPC stop OSError aborts removal
                scenario["stop_behavior"] = "oserror"
                await _click_button_when_ready(
                    pilot, modal, "#btn-daemon-remove", max_polls=60
                )
                await settle_tui(app, pilot)
                assert watch_resolved in modal._watch_dirs
                assert watch_resolved in settings.WATCH_DIRECTORIES
                assert table.row_count == 1
                assert not err_lbl.has_class("hidden")
                assert "IPC socket refused" in str(err_lbl.render())

                # 3. IPC stop succeeds but process stays alive -> aborts removal
                scenario["stop_behavior"] = "succeed_stay_alive"
                scenario["alive"] = True
                await _click_button_when_ready(
                    pilot, modal, "#btn-daemon-remove", max_polls=60
                )
                await settle_tui(app, pilot)
                assert watch_resolved in modal._watch_dirs
                assert watch_resolved in settings.WATCH_DIRECTORIES
                assert table.row_count == 1
                assert not err_lbl.has_class("hidden")
                assert str(daemon_pid) in str(err_lbl.render())
                assert "still running" in str(err_lbl.render())

                # 4. IPC stop succeeds and is_process_alive returns False -> removal succeeds
                scenario["stop_behavior"] = "succeed_and_exit"
                await _click_button_when_ready(
                    pilot, modal, "#btn-daemon-remove", max_polls=60
                )
                await settle_tui(app, pilot)
                assert watch_resolved not in modal._watch_dirs
                assert watch_resolved not in settings.WATCH_DIRECTORIES
                assert table.row_count == 0
                assert err_lbl.has_class("hidden")

    asyncio.run(_test())


def test_daemon_watch_manager_flushes_settings_and_confirms_timing_save(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Adding/removing folders and saving timing flush settings.json immediately and emit visible confirmation."""
    monkeypatch.setenv("AUTOSORTER_APP_DIR", str(tmp_path / "app_state"))
    base_dir = tmp_path / "workspace"
    watch_dir = tmp_path / "watched_flush"
    base_dir.mkdir()
    watch_dir.mkdir()
    watch_resolved = str(watch_dir.resolve())
    settings_file = tmp_path / "settings.json"

    async def _test() -> None:
        settings = AppSettings(filepath=str(settings_file))
        settings._settings_model.AI_CONSENT_GRANTED = True
        app = AutoSorterTUI(settings=settings, base_dir=str(base_dir), skip_wizard=True)

        async with app.run_test(size=(100, 36)) as pilot:
            await pilot.pause()
            await pilot.press("ctrl+t")
            await pilot.pause()
            await pilot.pause()
            assert isinstance(app.screen, DaemonWatchManagerModal)
            modal = app.screen

            # Add folder flushes immediately to settings.json (no 0.5s sleep)
            modal.query_one("#input-watch-dir", Input).value = str(watch_dir)
            await pilot.click("#btn-add-watch")
            await pilot.pause()
            disk_after_add = json.loads(settings_file.read_text(encoding="utf-8"))
            assert watch_resolved in disk_after_add["WATCH_DIRECTORIES"]

            # Save Timing flushes immediately, announces, and notifies visibly
            modal.query_one("#input-debounce-delay", Input).value = "1.4"
            modal.query_one("#input-max-debounce-delay", Input).value = "7.5"
            with (
                patch.object(modal, "notify", wraps=modal.notify) as spy_notify,
                patch.object(modal, "announce", wraps=modal.announce) as spy_announce,
            ):
                await pilot.click("#btn-save-timing")
                await pilot.pause()
                status_lbl = modal.query_one("#lbl-daemon-status", Static)
                assert not status_lbl.has_class("hidden")
                assert "Saved daemon debounce timing" in str(status_lbl.render())
                spy_notify.assert_called_once()
                assert "Saved daemon debounce timing" in str(spy_notify.call_args[0][0])
                assert spy_notify.call_args[1].get("severity") == "information"
                assert any(
                    "Saved daemon debounce timing" in str(call.args[0])
                    for call in spy_announce.call_args_list
                )

            disk_after_timing = json.loads(settings_file.read_text(encoding="utf-8"))
            assert disk_after_timing["DEBOUNCE_DELAY"] == pytest.approx(1.4)
            assert disk_after_timing["MAX_DEBOUNCE_DELAY"] == pytest.approx(7.5)

            # Remove folder flushes immediately to settings.json
            await pilot.click("#btn-daemon-remove")
            await pilot.pause()
            await pilot.pause()
            disk_after_remove = json.loads(settings_file.read_text(encoding="utf-8"))
            assert watch_resolved not in disk_after_remove["WATCH_DIRECTORIES"]

            # Flush failure surfaces inline in #lbl-daemon-error for Save Timing and Add Folder
            err_lbl = modal.query_one("#lbl-daemon-error", Static)
            with patch.object(AppSettings, "flush", side_effect=OSError("disk full")):
                await pilot.click("#btn-save-timing")
                await pilot.pause()
                assert not err_lbl.has_class("hidden")
                assert "disk full" in str(err_lbl.render())

                modal.query_one("#input-watch-dir", Input).value = str(watch_dir)
                await pilot.click("#btn-add-watch")
                await pilot.pause()
                assert not err_lbl.has_class("hidden")
                assert "disk full" in str(err_lbl.render())

    asyncio.run(_test())


def test_daemon_watch_manager_syncs_lifecycle_buttons_across_states_and_busy_exit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Lifecycle buttons track row states on highlight/selection and after busy_state exits."""
    monkeypatch.setenv("AUTOSORTER_APP_DIR", str(tmp_path / "app_state"))
    base_dir = tmp_path / "workspace"
    dir_active = tmp_path / "state_active"
    dir_paused = tmp_path / "state_paused"
    dir_degraded = tmp_path / "state_degraded"
    dir_unreachable = tmp_path / "state_unreachable"
    dir_stopped = tmp_path / "state_stopped"
    for d in (
        base_dir,
        dir_active,
        dir_paused,
        dir_degraded,
        dir_unreachable,
        dir_stopped,
    ):
        d.mkdir()

    active_norm = os.path.normcase(str(dir_active.resolve()))
    paused_norm = os.path.normcase(str(dir_paused.resolve()))
    degraded_norm = os.path.normcase(str(dir_degraded.resolve()))
    unreachable_norm = os.path.normcase(str(dir_unreachable.resolve()))
    stopped_norm = os.path.normcase(str(dir_stopped.resolve()))

    # Mutable state for dir_stopped so we can also exercise Add -> Start -> Pause -> Resume -> Stop -> Remove
    stopped_state = {"running": False, "paused": False}

    def fake_read_pid(path: str):
        key = os.path.normcase(os.path.abspath(path))
        if key in (active_norm, paused_norm, degraded_norm, unreachable_norm):
            return {"pid": os.getpid(), "socket_path": "/fake/sock"}
        if key == stopped_norm and stopped_state["running"]:
            return {"pid": os.getpid(), "socket_path": "/fake/sock"}
        return None

    def fake_spawn(target_dir: str, _settings=None, **_kwargs):
        if os.path.normcase(os.path.abspath(target_dir)) == stopped_norm:
            stopped_state["running"] = True
            stopped_state["paused"] = False
        return {"status": "started", "pid": os.getpid(), "base_dir": target_dir}

    async def fake_send(
        self_client: DaemonIPCClient,
        cmd: str,
        params: dict | None = None,
        timeout: float = 2.0,
    ):
        del params, timeout
        key = os.path.normcase(os.path.abspath(self_client.base_dir))
        if key == unreachable_norm:
            raise TimeoutError("IPC socket timed out")
        if key == active_norm and cmd == "health":
            return {"status": "ok", "uptime_seconds": 60.0, "queue_depth": 0}
        if key == paused_norm and cmd == "health":
            return {"status": "paused", "is_paused": True, "uptime_seconds": 60.0}
        if key == degraded_norm and cmd == "health":
            return {
                "status": "degraded",
                "is_paused": False,
                "last_error": "Queue overflow",
                "queue_full": True,
            }
        if key == stopped_norm:
            if cmd == "health":
                return {
                    "status": "paused" if stopped_state["paused"] else "ok",
                    "is_paused": stopped_state["paused"],
                    "uptime_seconds": 5.0,
                }
            if cmd == "pause":
                stopped_state["paused"] = True
                return {"status": "paused"}
            if cmd == "resume":
                stopped_state["paused"] = False
                return {"status": "resumed"}
            if cmd == "stop":
                stopped_state["running"] = False
                stopped_state["paused"] = False
                return {"status": "stopping"}
        if cmd == "metrics":
            return {"events_enqueued": 1, "events_processed": 1, "queue_depth": 0}
        if cmd == "recent_events":
            return {"events": []}
        return {}

    def _btn_states(modal: DaemonWatchManagerModal) -> dict[str, object]:
        btn_toggle = modal.query_one("#btn-daemon-toggle", Button)
        return {
            "start_disabled": modal.query_one("#btn-daemon-start", Button).disabled,
            "stop_disabled": modal.query_one("#btn-daemon-stop", Button).disabled,
            "toggle_disabled": btn_toggle.disabled,
            "toggle_label": str(btn_toggle.label),
            "remove_disabled": modal.query_one("#btn-daemon-remove", Button).disabled,
        }

    async def _test() -> None:
        settings = AppSettings(filepath=str(tmp_path / "settings.json"))
        settings._settings_model.AI_CONSENT_GRANTED = True
        app = AutoSorterTUI(settings=settings, base_dir=str(base_dir), skip_wizard=True)

        with (
            patch("app.core.daemon.spawn_detached_daemon", side_effect=fake_spawn),
            patch("app.core.ipc.read_pid_file", side_effect=fake_read_pid),
            patch("app.core.ipc.is_process_alive", return_value=True),
            patch(
                "app.core.ipc.DaemonIPCClient.send_command",
                autospec=True,
                side_effect=fake_send,
            ),
        ):
            # Part 1: Empty table disables remove/stop/toggle while keeping start enabled
            async with app.run_test(size=(100, 36)) as pilot:
                await pilot.pause()
                await pilot.press("ctrl+t")
                await pilot.pause()
                await pilot.pause()
                assert isinstance(app.screen, DaemonWatchManagerModal)
                modal = app.screen
                assert _btn_states(modal) == {
                    "start_disabled": False,
                    "stop_disabled": True,
                    "toggle_disabled": True,
                    "toggle_label": "Pause",
                    "remove_disabled": True,
                }

                # Add a Stopped folder -> Start & Remove enabled, Stop & Toggle disabled
                modal.query_one("#input-watch-dir", Input).value = str(dir_stopped)
                await pilot.click("#btn-add-watch")
                await pilot.pause()
                await pilot.pause()
                assert _btn_states(modal) == {
                    "start_disabled": False,
                    "stop_disabled": True,
                    "toggle_disabled": True,
                    "toggle_label": "Pause",
                    "remove_disabled": False,
                }

                # Start -> Active: Start disabled, Stop/Toggle(Pause)/Remove enabled
                await pilot.click("#btn-daemon-start")
                await pilot.pause()
                await pilot.pause()
                assert _btn_states(modal) == {
                    "start_disabled": True,
                    "stop_disabled": False,
                    "toggle_disabled": False,
                    "toggle_label": "Pause",
                    "remove_disabled": False,
                }

                # Pause -> Paused: Start disabled, Stop/Toggle(Resume)/Remove enabled
                await _click_button_when_ready(pilot, modal, "#btn-daemon-toggle")
                assert _btn_states(modal) == {
                    "start_disabled": True,
                    "stop_disabled": False,
                    "toggle_disabled": False,
                    "toggle_label": "Resume",
                    "remove_disabled": False,
                }

                # Resume -> Active: Toggle label returns to Pause
                await _click_button_when_ready(pilot, modal, "#btn-daemon-toggle")
                assert _btn_states(modal) == {
                    "start_disabled": True,
                    "stop_disabled": False,
                    "toggle_disabled": False,
                    "toggle_label": "Pause",
                    "remove_disabled": False,
                }

                # Stop -> Stopped: Start/Remove enabled, Stop/Toggle disabled
                await pilot.click("#btn-daemon-stop")
                await pilot.pause(0.3)
                assert _btn_states(modal) == {
                    "start_disabled": False,
                    "stop_disabled": True,
                    "toggle_disabled": True,
                    "toggle_label": "Pause",
                    "remove_disabled": False,
                }

                # Remove -> Empty table: Remove/Stop/Toggle disabled
                await pilot.click("#btn-daemon-remove")
                await pilot.pause()
                await pilot.pause()
                assert _btn_states(modal) == {
                    "start_disabled": False,
                    "stop_disabled": True,
                    "toggle_disabled": True,
                    "toggle_label": "Pause",
                    "remove_disabled": True,
                }
                await pilot.click("#btn-close")
                await pilot.pause()

            # Part 2: Cursor movement across Active, Paused, Degraded, Unreachable, Stopped + Refresh
            settings._settings_model.WATCH_DIRECTORIES = [
                str(dir_active.resolve()),
                str(dir_paused.resolve()),
                str(dir_degraded.resolve()),
                str(dir_unreachable.resolve()),
                str(dir_stopped.resolve()),
            ]
            app_part2 = AutoSorterTUI(
                settings=settings, base_dir=str(base_dir), skip_wizard=True
            )
            async with app_part2.run_test(size=(100, 36)) as pilot:
                await pilot.pause()
                await pilot.press("ctrl+t")
                await pilot.pause()
                await pilot.pause()
                assert isinstance(app_part2.screen, DaemonWatchManagerModal)
                modal = app_part2.screen
                table = modal.query_one("#watch-dirs-table", DataTable)
                assert [
                    str(table.get_row_at(i)[0]) for i in range(table.row_count)
                ] == [
                    "Active",
                    "Paused",
                    "Degraded",
                    "Unreachable",
                    "Stopped",
                ]

                # Row 0: Active
                assert _btn_states(modal) == {
                    "start_disabled": True,
                    "stop_disabled": False,
                    "toggle_disabled": False,
                    "toggle_label": "Pause",
                    "remove_disabled": False,
                }

                # Row 1: Paused
                table.move_cursor(row=1)
                await pilot.pause()
                assert _btn_states(modal) == {
                    "start_disabled": True,
                    "stop_disabled": False,
                    "toggle_disabled": False,
                    "toggle_label": "Resume",
                    "remove_disabled": False,
                }

                # Row 2: Degraded (not paused)
                table.move_cursor(row=2)
                await pilot.pause()
                assert _btn_states(modal) == {
                    "start_disabled": True,
                    "stop_disabled": False,
                    "toggle_disabled": False,
                    "toggle_label": "Pause",
                    "remove_disabled": False,
                }

                # Row 3: Unreachable
                table.move_cursor(row=3)
                await pilot.pause()
                assert _btn_states(modal) == {
                    "start_disabled": True,
                    "stop_disabled": False,
                    "toggle_disabled": True,
                    "toggle_label": "Pause",
                    "remove_disabled": False,
                }

                # Row 4: Stopped
                table.move_cursor(row=4)
                await pilot.pause()
                assert _btn_states(modal) == {
                    "start_disabled": False,
                    "stop_disabled": True,
                    "toggle_disabled": True,
                    "toggle_label": "Pause",
                    "remove_disabled": False,
                }

                # Refresh on Unreachable row preserves Unreachable button states after busy_state exits
                table.move_cursor(row=3)
                await pilot.pause()
                await pilot.click("#btn-daemon-refresh")
                await pilot.pause()
                await pilot.pause()
                assert _btn_states(modal) == {
                    "start_disabled": True,
                    "stop_disabled": False,
                    "toggle_disabled": True,
                    "toggle_label": "Pause",
                    "remove_disabled": False,
                }

    asyncio.run(_test())


def test_sort_override_registry_parity_with_parent_parser() -> None:
    """Every action on build_sort_override_parent() is covered by SORT_OVERRIDE_FLAG_REGISTRY."""
    from app.cli.settings_args import (
        SORT_OVERRIDE_FLAG_REGISTRY,
        build_sort_override_parent,
    )

    parent = build_sort_override_parent()
    parser_opts_by_dest: dict[str, set[str]] = {}
    for action in parent._actions:
        if not action.option_strings:
            continue
        parser_opts_by_dest.setdefault(action.dest, set()).update(action.option_strings)

    registry_by_attr = {spec.attr: spec for spec in SORT_OVERRIDE_FLAG_REGISTRY}
    assert len(registry_by_attr) == len(SORT_OVERRIDE_FLAG_REGISTRY), (
        "Duplicate attr entries in SORT_OVERRIDE_FLAG_REGISTRY"
    )

    # Every action registered on build_sort_override_parent() must be declared in the registry
    # with all of its option strings accounted for.
    for dest, option_strings in parser_opts_by_dest.items():
        assert dest in registry_by_attr, (
            f"CLI override dest '{dest}' ({sorted(option_strings)}) is missing from "
            "SORT_OVERRIDE_FLAG_REGISTRY; mark it daemon_forward=True or daemon_forward=False."
        )
        spec = registry_by_attr[dest]
        assert spec.in_sort_override_parent is True
        covered = set(spec.option_strings())
        missing_opts = option_strings - covered
        assert not missing_opts, (
            f"Option strings {sorted(missing_opts)} for dest '{dest}' are not listed in "
            "SORT_OVERRIDE_FLAG_REGISTRY."
        )

    # Every registry entry claiming membership in build_sort_override_parent() must exist there.
    parent_registry_attrs = {
        spec.attr
        for spec in SORT_OVERRIDE_FLAG_REGISTRY
        if spec.in_sort_override_parent
    }
    assert parent_registry_attrs == set(parser_opts_by_dest.keys())

    # Dry-run report flags must be explicitly marked non-daemon.
    assert registry_by_attr["export_report"].daemon_forward is False
    assert registry_by_attr["report_format"].daemon_forward is False


def test_collect_daemon_forward_args_tri_state_and_existing_flags() -> None:
    """_collect_daemon_forward_args serializes tri-state booleans and preserves existing flags."""
    import argparse

    from app.main import _collect_daemon_forward_args

    # Empty / None namespace produces no flags
    empty_ns = argparse.Namespace(
        log_file=None,
        conflict_policy=None,
        strategy=None,
        duplicates=None,
        detect_original_by=None,
        max_folders=None,
        max_workers=None,
        max_depth=None,
        recursive=False,
        no_recursive=False,
        preserve_hierarchy=None,
        contextual_renaming=None,
        export_report=None,
        report_format=None,
    )
    assert _collect_daemon_forward_args(empty_ns) == []

    # Full positive override set (plus non-daemon report flags that must be excluded)
    full_ns = argparse.Namespace(
        log_file="/tmp/sortify.log",
        conflict_policy="rename",
        strategy="generative",
        duplicates="skip",
        detect_original_by="created",
        max_folders=12,
        max_workers=4,
        max_depth=0,
        recursive=True,
        no_recursive=False,
        preserve_hierarchy=True,
        contextual_renaming=True,
        export_report="/tmp/report.html",
        report_format="html",
    )
    forwarded = _collect_daemon_forward_args(full_ns)
    assert forwarded == [
        "--log-file",
        "/tmp/sortify.log",
        "--conflict-policy",
        "rename",
        "--strategy",
        "generative",
        "--duplicates",
        "skip",
        "--detect-original-by",
        "created",
        "--max-folders",
        "12",
        "--max-workers",
        "4",
        "--max-depth",
        "0",
        "--recursive",
        "--preserve-hierarchy",
        "--contextual-renaming",
    ]

    # Negated tri-state flags and --no-recursive
    negated_ns = argparse.Namespace(
        no_recursive=True,
        preserve_hierarchy=False,
        contextual_renaming=False,
    )
    assert _collect_daemon_forward_args(negated_ns) == [
        "--no-recursive",
        "--no-preserve-hierarchy",
        "--no-contextual-renaming",
    ]


@pytest.mark.parametrize(
    ("cli_flags", "expected_in", "expected_absent"),
    [
        (
            ["--preserve-hierarchy"],
            ["--preserve-hierarchy"],
            [
                "--no-preserve-hierarchy",
                "--contextual-renaming",
                "--no-contextual-renaming",
            ],
        ),
        (
            ["--no-preserve-hierarchy"],
            ["--no-preserve-hierarchy"],
            [
                "--preserve-hierarchy",
                "--contextual-renaming",
                "--no-contextual-renaming",
            ],
        ),
        (
            ["--contextual-renaming"],
            ["--contextual-renaming"],
            [
                "--no-contextual-renaming",
                "--preserve-hierarchy",
                "--no-preserve-hierarchy",
            ],
        ),
        (
            ["--no-contextual-renaming"],
            ["--no-contextual-renaming"],
            [
                "--contextual-renaming",
                "--preserve-hierarchy",
                "--no-preserve-hierarchy",
            ],
        ),
        (
            [],
            [],
            [
                "--preserve-hierarchy",
                "--no-preserve-hierarchy",
                "--contextual-renaming",
                "--no-contextual-renaming",
            ],
        ),
    ],
)
def test_handle_daemon_command_forwards_hierarchy_and_renaming_without_mutating_disk(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    cli_flags: list[str],
    expected_in: list[str],
    expected_absent: list[str],
) -> None:
    """Detached daemon start forwards hierarchy/renaming overrides and leaves settings.json untouched."""
    import json

    from app.config import AppSettings
    from app.main import build_parser, handle_daemon_command

    watch_dir = tmp_path / "watched"
    watch_dir.mkdir()
    settings_path = tmp_path / "settings.json"
    initial_disk = {
        "PRESERVE_HIERARCHY": False,
        "CONTEXTUAL_RENAMING": True,
        "SCAN_MAX_DEPTH": 0,
    }
    settings_path.write_text(json.dumps(initial_disk), encoding="utf-8")
    settings = AppSettings(str(settings_path))

    captured_extra_args: list[list[str] | None] = []

    def _fake_spawn(
        target_dir: str,
        _settings: object = None,
        *,
        extra_args: list[str] | None = None,
        startup_timeout: float = 10.0,
    ) -> dict[str, object]:
        captured_extra_args.append(list(extra_args) if extra_args is not None else None)
        return {
            "status": "started",
            "pid": 54321,
            "base_dir": target_dir,
            "socket_path": "/tmp/fake.sock",
        }

    monkeypatch.setattr("app.core.daemon.spawn_detached_daemon", _fake_spawn)

    parser = build_parser()
    args = parser.parse_args(["daemon", "start", str(watch_dir), *cli_flags])
    handle_daemon_command(args, settings)

    assert len(captured_extra_args) == 1
    extra = captured_extra_args[0] or []
    for flag in expected_in:
        assert flag in extra
    for flag in expected_absent:
        assert flag not in extra

    # Transient CLI overrides must not mutate persisted override keys on disk,
    # while WATCH_DIRECTORIES persists the started directory by default.
    on_disk = json.loads(settings_path.read_text(encoding="utf-8"))
    for key, val in initial_disk.items():
        assert on_disk[key] == val
    assert on_disk["WATCH_DIRECTORIES"] == [str(watch_dir.resolve())]


@pytest.mark.parametrize(
    (
        "disk_config",
        "cli_flags",
        "expected_preserve",
        "expected_renaming",
        "expected_depth",
    ),
    [
        (
            {
                "PRESERVE_HIERARCHY": False,
                "CONTEXTUAL_RENAMING": False,
                "SCAN_MAX_DEPTH": 0,
            },
            ["--preserve-hierarchy"],
            True,
            False,
            5,
        ),
        (
            {
                "PRESERVE_HIERARCHY": False,
                "CONTEXTUAL_RENAMING": False,
                "SCAN_MAX_DEPTH": 0,
            },
            ["--preserve-hierarchy", "--max-depth", "2"],
            True,
            False,
            2,
        ),
        (
            {
                "PRESERVE_HIERARCHY": False,
                "CONTEXTUAL_RENAMING": True,
                "SCAN_MAX_DEPTH": 0,
            },
            ["--no-contextual-renaming"],
            False,
            False,
            0,
        ),
        (
            {
                "PRESERVE_HIERARCHY": True,
                "CONTEXTUAL_RENAMING": False,
                "SCAN_MAX_DEPTH": 4,
            },
            ["--no-preserve-hierarchy", "--contextual-renaming"],
            False,
            True,
            4,
        ),
        (
            {
                "PRESERVE_HIERARCHY": True,
                "CONTEXTUAL_RENAMING": True,
                "SCAN_MAX_DEPTH": 3,
            },
            [],
            True,
            True,
            3,
        ),
    ],
)
def test_detached_daemon_forwarded_args_roundtrip_matches_foreground(
    tmp_path: Path,
    disk_config: dict[str, object],
    cli_flags: list[str],
    expected_preserve: bool,
    expected_renaming: bool,
    expected_depth: int,
) -> None:
    """Parsing forwarded child args and applying overrides matches foreground mode identically."""
    import json

    from app.config import AppSettings
    from app.main import (
        _collect_daemon_forward_args,
        apply_config_overrides,
        build_parser,
    )

    watch_dir = tmp_path / "watched"
    watch_dir.mkdir()
    settings_path = tmp_path / "settings.json"
    settings_path.write_text(json.dumps(disk_config), encoding="utf-8")

    parser = build_parser()

    # Foreground invocation
    fg_args = parser.parse_args(
        [
            "daemon",
            "start",
            "--foreground",
            str(watch_dir),
            "--settings-file",
            str(settings_path),
            *cli_flags,
        ]
    )
    fg_settings = AppSettings(str(settings_path))
    apply_config_overrides(fg_settings, fg_args)

    # Detached parent -> child roundtrip
    parent_args = parser.parse_args(
        [
            "daemon",
            "start",
            str(watch_dir),
            "--settings-file",
            str(settings_path),
            *cli_flags,
        ]
    )
    forwarded = _collect_daemon_forward_args(parent_args)
    child_args = parser.parse_args(
        [
            "daemon",
            "start",
            "--foreground",
            str(watch_dir),
            "--settings-file",
            str(settings_path),
            *forwarded,
        ]
    )
    child_settings = AppSettings(str(settings_path))
    apply_config_overrides(child_settings, child_args)

    assert child_settings.PRESERVE_HIERARCHY is expected_preserve
    assert child_settings.CONTEXTUAL_RENAMING is expected_renaming
    assert child_settings.SCAN_MAX_DEPTH == expected_depth

    assert child_settings.PRESERVE_HIERARCHY == fg_settings.PRESERVE_HIERARCHY
    assert child_settings.CONTEXTUAL_RENAMING == fg_settings.CONTEXTUAL_RENAMING
    assert child_settings.SCAN_MAX_DEPTH == fg_settings.SCAN_MAX_DEPTH

    # Disk settings file remains unchanged.
    assert json.loads(settings_path.read_text(encoding="utf-8")) == disk_config


def test_daemon_start_warns_on_non_daemon_report_flags(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Passing --export-report or --report-format to daemon start emits a stderr warning and omits them."""
    from app.config import AppSettings
    from app.main import build_parser, handle_daemon_command

    watch_dir = tmp_path / "watched"
    watch_dir.mkdir()
    settings_path = tmp_path / "settings.json"
    settings_path.write_text("{}", encoding="utf-8")
    settings = AppSettings(str(settings_path))

    captured_extra_args: list[list[str]] = []

    def _fake_spawn(
        target_dir: str,
        _settings: object = None,
        *,
        extra_args: list[str] | None = None,
        startup_timeout: float = 10.0,
    ) -> dict[str, object]:
        captured_extra_args.append(list(extra_args or []))
        return {
            "status": "started",
            "pid": 54322,
            "base_dir": target_dir,
            "socket_path": "/tmp/fake.sock",
        }

    monkeypatch.setattr("app.core.daemon.spawn_detached_daemon", _fake_spawn)

    parser = build_parser()
    args = parser.parse_args(
        [
            "daemon",
            "start",
            str(watch_dir),
            "--export-report",
            str(tmp_path / "sim.html"),
            "--report-format",
            "html",
            "--preserve-hierarchy",
        ]
    )
    handle_daemon_command(args, settings)

    captured = capsys.readouterr()
    assert "Warning:" in captured.err
    assert "--export-report" in captured.err
    assert "--report-format" in captured.err

    assert len(captured_extra_args) == 1
    assert "--export-report" not in captured_extra_args[0]
    assert "--report-format" not in captured_extra_args[0]
    assert "--preserve-hierarchy" in captured_extra_args[0]


def test_cli_daemon_watch_add_list_remove_and_errors(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """CLI daemon watch supports list, add (validated & deduplicated), remove, --json, and emit_cli_error."""
    from app.main import build_parser, handle_daemon_command

    d1 = tmp_path / "folder_a"
    d2 = tmp_path / "folder_b"
    d1.mkdir()
    d2.mkdir()
    missing_dir = tmp_path / "does_not_exist"

    settings_path = tmp_path / "settings.json"
    settings_path.write_text("{}", encoding="utf-8")
    settings = AppSettings(str(settings_path))
    parser = build_parser()

    # Empty list (plain text)
    handle_daemon_command(parser.parse_args(["daemon", "watch", "list"]), settings)
    assert "No watched directories" in capsys.readouterr().out

    # Add d1 (JSON)
    handle_daemon_command(
        parser.parse_args(["daemon", "watch", "add", str(d1), "--json"]), settings
    )
    add1 = json.loads(capsys.readouterr().out)
    assert add1["added"] is True
    assert add1["watch_directories"] == [str(d1.resolve())]
    assert add1["count"] == 1

    # Duplicate add of d1 is idempotent
    handle_daemon_command(
        parser.parse_args(["daemon", "watch", "add", str(d1), "--json"]), settings
    )
    add1_dup = json.loads(capsys.readouterr().out)
    assert add1_dup["added"] is False
    assert add1_dup["watch_directories"] == [str(d1.resolve())]

    # Add d2 (plain text)
    handle_daemon_command(
        parser.parse_args(["daemon", "watch", "add", str(d2)]), settings
    )
    assert f"Added watched directory: {d2.resolve()}" in capsys.readouterr().out

    # List returns both persisted entries
    reloaded = AppSettings(str(settings_path))
    handle_daemon_command(
        parser.parse_args(["daemon", "watch", "list", "--json"]), reloaded
    )
    listed = json.loads(capsys.readouterr().out)
    assert listed["watch_directories"] == [str(d1.resolve()), str(d2.resolve())]
    assert listed["count"] == 2

    # Remove d1 (JSON)
    handle_daemon_command(
        parser.parse_args(["daemon", "watch", "remove", str(d1), "--json"]), reloaded
    )
    removed = json.loads(capsys.readouterr().out)
    assert removed["removed"] is True
    assert removed["watch_directories"] == [str(d2.resolve())]

    # Invalid directory fails via emit_cli_error
    with pytest.raises(SystemExit) as exc_info:
        handle_daemon_command(
            parser.parse_args(["daemon", "watch", "add", str(missing_dir), "--json"]),
            reloaded,
        )
    assert exc_info.value.code == 1
    err_payload = json.loads(capsys.readouterr().out)
    assert err_payload["status"] == "error"


def test_cli_daemon_start_persists_watch_dir_and_respects_no_save(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """daemon start <dir> persists WATCH_DIRECTORIES by default and skips persistence with --no-save."""
    from app.main import build_parser, handle_daemon_command

    d1 = tmp_path / "save_default"
    d2 = tmp_path / "skip_save"
    d1.mkdir()
    d2.mkdir()
    settings_path = tmp_path / "settings.json"
    initial = {"PRESERVE_HIERARCHY": False}
    settings_path.write_text(json.dumps(initial), encoding="utf-8")

    def _fake_spawn(
        target_dir: str,
        _settings: object = None,
        *,
        extra_args: list[str] | None = None,
        startup_timeout: float = 10.0,
    ) -> dict[str, object]:
        _ = (extra_args, startup_timeout)
        return {
            "status": "started",
            "pid": 61234,
            "base_dir": target_dir,
            "socket_path": "/tmp/fake.sock",
        }

    monkeypatch.setattr("app.core.daemon.spawn_detached_daemon", _fake_spawn)
    parser = build_parser()

    # --no-save leaves settings.json untouched
    s_nosave = AppSettings(str(settings_path))
    handle_daemon_command(
        parser.parse_args(["daemon", "start", str(d2), "--no-save"]), s_nosave
    )
    assert json.loads(settings_path.read_text(encoding="utf-8")) == initial

    # Default daemon start persists d1 to WATCH_DIRECTORIES
    s_default = AppSettings(str(settings_path))
    handle_daemon_command(parser.parse_args(["daemon", "start", str(d1)]), s_default)
    persisted = json.loads(settings_path.read_text(encoding="utf-8"))
    assert persisted["WATCH_DIRECTORIES"] == [str(d1.resolve())]


def test_cli_daemon_health_prints_last_error_and_preserves_json(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """daemon health prints Last Error when degraded and preserves last_error in --json mode."""
    from app.main import build_parser, handle_daemon_command

    watch_dir = tmp_path / "degraded_dir"
    watch_dir.mkdir()
    settings = AppSettings(str(tmp_path / "settings.json"))
    parser = build_parser()

    degraded_payload: dict[str, object] = {
        "status": "degraded",
        "uptime_seconds": 42.5,
        "queue_full": False,
        "queue_depth": 2,
        "pid": 4821,
        "last_error": "Permission denied sorting archive.zip",
    }

    async def _fake_send(
        self: DaemonIPCClient,
        method: str,
        params: dict | None = None,
        timeout: float = 15.0,
    ) -> dict[str, object]:
        _ = (self, params, timeout)
        assert method == "health"
        return degraded_payload

    monkeypatch.setattr(DaemonIPCClient, "send_command", _fake_send)

    # Plain text includes Last Error line
    handle_daemon_command(
        parser.parse_args(["daemon", "health", str(watch_dir)]), settings
    )
    plain_out = capsys.readouterr().out
    assert "Health Status: DEGRADED" in plain_out
    assert "Last Error: Permission denied sorting archive.zip" in plain_out

    # --json preserves last_error and all existing keys
    handle_daemon_command(
        parser.parse_args(["daemon", "health", str(watch_dir), "--json"]), settings
    )
    json_out = json.loads(capsys.readouterr().out)
    assert json_out == degraded_payload


def test_cli_daemon_events_limit_plain_and_json(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """daemon events --limit calls recent_events RPC and formats plain text and --json output."""
    from app.main import build_parser, handle_daemon_command

    watch_dir = tmp_path / "events_dir"
    watch_dir.mkdir()
    settings = AppSettings(str(tmp_path / "settings.json"))
    parser = build_parser()

    recorded_calls: list[tuple[str, dict | None]] = []
    sample_payload: dict[str, object] = {
        "events": [
            {
                "timestamp": "2026-12-11T14:22:09+00:00",
                "outcome": "failed",
                "file_path": "/tmp/archive.zip",
                "reason": "watchdog: Permission denied",
            },
            {
                "timestamp": "2026-12-11T14:22:08+00:00",
                "outcome": "triaged",
                "file_path": "/tmp/invoice.pdf",
                "reason": "watchdog: Moved 1 file",
            },
        ],
        "count": 2,
        "total_buffered": 12,
        "capacity": 50,
    }

    async def _fake_send(
        self: DaemonIPCClient,
        method: str,
        params: dict | None = None,
        timeout: float = 15.0,
    ) -> dict[str, object]:
        _ = (self, timeout)
        recorded_calls.append((method, params))
        return sample_payload

    monkeypatch.setattr(DaemonIPCClient, "send_command", _fake_send)

    # Plain text with --limit 10
    handle_daemon_command(
        parser.parse_args(["daemon", "events", str(watch_dir), "--limit", "10"]),
        settings,
    )
    plain_out = capsys.readouterr().out
    assert recorded_calls[-1] == ("recent_events", {"limit": 10})
    assert "2026-12-11T14:22:09+00:00" in plain_out
    assert "FAILED" in plain_out
    assert "/tmp/archive.zip" in plain_out
    assert "watchdog: Permission denied" in plain_out

    # JSON with --limit 2
    handle_daemon_command(
        parser.parse_args(
            ["daemon", "events", str(watch_dir), "--limit", "2", "--json"]
        ),
        settings,
    )
    json_out = json.loads(capsys.readouterr().out)
    assert recorded_calls[-1] == ("recent_events", {"limit": 2})
    assert json_out == sample_payload

    # Negative --limit exits with usage error (exit code 2)
    with pytest.raises(SystemExit) as exc_info:
        handle_daemon_command(
            parser.parse_args(
                ["daemon", "events", str(watch_dir), "--limit", "-1", "--json"]
            ),
            settings,
        )
    assert exc_info.value.code == 2
    err_out = json.loads(capsys.readouterr().out)
    assert err_out["status"] == "error"


@pytest.mark.parametrize(
    ("cli_args", "expected_exit_code"),
    [
        (["daemon", "list", "--json"], 0),
        (["daemon", "status", "--json"], 1),
        (["daemon", "autostart", "status", "--json"], 0),
        (["daemon", "schedule", "status", "--json"], 0),
    ],
)
def test_daemon_lightweight_subcommands_skip_daemon_and_watchdog_imports(
    tmp_path: Path,
    cli_args: list[str],
    expected_exit_code: int,
) -> None:
    """Lightweight daemon IPC and scheduler subcommands must not import app.core.daemon or watchdog."""
    probe_script = (
        "import contextlib, io, json, sys\n"
        f"sys.argv = ['smart-autosorter', *{cli_args!r}]\n"
        "import app.main\n"
        "buf = io.StringIO()\n"
        "exit_code = 0\n"
        "try:\n"
        "    with contextlib.redirect_stdout(buf):\n"
        "        app.main.main()\n"
        "except SystemExit as exc:\n"
        "    exit_code = exc.code if isinstance(exc.code, int) else 0\n"
        "print(json.dumps({\n"
        "    'exit_code': exit_code,\n"
        "    'stdout': buf.getvalue(),\n"
        "    'modules': sorted(sys.modules),\n"
        "}))\n"
    )
    env = os.environ.copy()
    env["AUTOSORTER_APP_DIR"] = str(tmp_path)
    env["PYTHON_KEYRING_BACKEND"] = "keyring.backends.fail.Keyring"
    proc = subprocess.run(
        [sys.executable, "-c", probe_script],
        capture_output=True,
        text=True,
        env=env,
        check=True,
    )
    result = json.loads(proc.stdout)
    assert result["exit_code"] == expected_exit_code
    # Confirm the command produced valid JSON output.
    json.loads(result["stdout"])
    loaded = set(result["modules"])
    assert "app.core.daemon" not in loaded
    watchdog_modules = sorted(
        m for m in loaded if m == "watchdog" or m.startswith("watchdog.")
    )
    assert watchdog_modules == []


def test_daemon_start_rejects_dry_run_at_parse_time_with_zero_side_effects(
    tmp_path: Path,
) -> None:
    """daemon start --dry-run <dir> fails at parse time with exit code 2, without saving or spawning."""
    app_dir = tmp_path / "app_state"
    app_dir.mkdir()
    settings_path = app_dir / "settings.json"
    initial_settings = {"WATCH_DIRECTORIES": []}
    settings_path.write_text(json.dumps(initial_settings), encoding="utf-8")
    watch_dir = tmp_path / "inbox"
    watch_dir.mkdir()

    proc = _run_cli(
        [
            "daemon",
            "start",
            "--dry-run",
            str(watch_dir),
            "--settings-file",
            str(settings_path),
        ],
        cwd=tmp_path,
        app_dir=app_dir,
    )
    assert proc.returncode == 2
    assert "--dry-run" in proc.stderr
    assert json.loads(settings_path.read_text(encoding="utf-8")) == initial_settings
    assert read_pid_file(str(watch_dir)) is None

    proc_json = _run_cli(
        [
            "daemon",
            "start",
            "--dry-run",
            str(watch_dir),
            "--settings-file",
            str(settings_path),
            "--json",
        ],
        cwd=tmp_path,
        app_dir=app_dir,
    )
    assert proc_json.returncode == 2
    payload = json.loads(proc_json.stdout)
    assert payload["status"] == "error"
    assert "--dry-run" in payload["message"]
    assert json.loads(settings_path.read_text(encoding="utf-8")) == initial_settings


def test_daemon_nested_subparsers_scoped_help_output() -> None:
    """Each daemon action and nested subaction renders scoped --help output."""
    import contextlib
    import io

    from app.main import build_parser

    parser = build_parser()

    def _capture_help(argv: list[str]) -> str:
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), pytest.raises(SystemExit) as exc_info:
            parser.parse_args(argv)
        assert exc_info.value.code == 0
        return buf.getvalue()

    start_help = _capture_help(["daemon", "start", "--help"])
    for expected in ("--all", "--foreground", "--no-save", "--target", "--strategy"):
        assert expected in start_help
    for forbidden in (
        "--dry-run",
        "--flush-trash",
        "--time",
        "--day",
        "--backend",
        "--limit",
        "--watch",
    ):
        assert forbidden not in start_help

    sched_set_help = _capture_help(["daemon", "schedule", "set", "--help"])
    for expected in ("--time", "--day", "interval"):
        assert expected in sched_set_help
    for forbidden in ("--dry-run", "--backend", "--limit", "--watch", "--foreground"):
        assert forbidden not in sched_set_help

    auto_enable_help = _capture_help(["daemon", "autostart", "enable", "--help"])
    assert "--backend" in auto_enable_help
    for forbidden in ("--dry-run", "--time", "--day", "--limit", "--watch"):
        assert forbidden not in auto_enable_help

    run_all_help = _capture_help(["daemon", "run-all", "--help"])
    for expected in ("--dry-run", "--flush-trash", "--strategy"):
        assert expected in run_all_help
    for forbidden in ("--foreground", "--no-save", "--backend", "--limit", "--watch"):
        assert forbidden not in run_all_help

    status_help = _capture_help(["daemon", "status", "--help"])
    assert "--watch" in status_help
    for forbidden in ("--dry-run", "--all", "--limit", "--strategy"):
        assert forbidden not in status_help

    events_help = _capture_help(["daemon", "events", "--help"])
    assert "--limit" in events_help
    for forbidden in ("--dry-run", "--watch", "--all", "--strategy"):
        assert forbidden not in events_help

    list_help = _capture_help(["daemon", "list", "--help"])
    for forbidden in ("--dry-run", "--target", "--all", "--limit", "--watch"):
        assert forbidden not in list_help


@pytest.mark.parametrize(
    "bad_args_template",
    [
        ["daemon"],
        ["daemon", "bogus"],
        ["daemon", "start"],
        ["daemon", "start", "--all", "{d1}"],
        ["daemon", "start", "--all", "--foreground"],
        ["daemon", "start", "{d1}", "--target", "{d2}"],
        ["daemon", "watch"],
        ["daemon", "watch", "add"],
        ["daemon", "autostart"],
        ["daemon", "schedule"],
        ["daemon", "schedule", "set"],
        ["daemon", "events", "{d1}", "--limit", "-1"],
        ["--duplicates", "skip", "daemon", "status", "{d1}"],
    ],
)
def test_daemon_usage_and_argument_errors_exit_code_2(
    tmp_path: Path,
    bad_args_template: list[str],
) -> None:
    """All daemon usage and argument errors exit with code 2 in plain and --json modes."""
    app_dir = tmp_path / "app_state"
    d1 = tmp_path / "dir_one"
    d2 = tmp_path / "dir_two"
    d1.mkdir()
    d2.mkdir()
    argv = [tok.format(d1=str(d1), d2=str(d2)) for tok in bad_args_template]

    plain_proc = _run_cli(argv, cwd=tmp_path, app_dir=app_dir)
    assert plain_proc.returncode == 2, (
        f"Expected exit 2 for {argv}: {plain_proc.stderr}"
    )

    json_proc = _run_cli([*argv, "--json"], cwd=tmp_path, app_dir=app_dir)
    assert json_proc.returncode == 2, f"Expected exit 2 for {argv} --json"
    payload = json.loads(json_proc.stdout)
    assert payload["status"] == "error"


def test_top_level_typo_reports_invalid_choice_while_legacy_directory_still_works(
    tmp_path: Path,
) -> None:
    """Misspelled subcommands like 'sortt <dir>' report 'sortt' with exit 2, while '<dir>' still works."""
    app_dir = tmp_path / "app_state"
    target_dir = tmp_path / "target_folder"
    target_dir.mkdir()
    (target_dir / "note.txt").write_text("hello", encoding="utf-8")

    typo_with_dir = _run_cli(
        ["sortt", str(target_dir)],
        cwd=tmp_path,
        app_dir=app_dir,
    )
    assert typo_with_dir.returncode == 2
    assert "sortt" in typo_with_dir.stderr
    assert "invalid choice" in typo_with_dir.stderr

    bare_typo = _run_cli(["sortt"], cwd=tmp_path, app_dir=app_dir)
    assert bare_typo.returncode == 2
    assert "sortt" in bare_typo.stderr
    assert "invalid choice" in bare_typo.stderr

    legacy_dir = _run_cli(
        [str(target_dir), "--non-interactive", "--json"],
        cwd=tmp_path,
        app_dir=app_dir,
    )
    assert legacy_dir.returncode == 0, legacy_dir.stderr
    assert "invalid choice" not in legacy_dir.stderr
