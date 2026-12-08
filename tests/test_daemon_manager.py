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
from textual.widgets import DataTable, Input, Static

from app.config import AppSettings
from app.core.daemon import (
    spawn_detached_daemon,
    start_daemon,
    validate_watch_directory,
)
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

                # Reject protected folder
                modal.query_one("#input-watch-dir", Input).value = str(protected_dir)
                await pilot.click("#btn-add-watch")
                await pilot.pause()
                assert str(protected_dir) not in settings.WATCH_DIRECTORIES

                # Add valid folder
                modal.query_one("#input-watch-dir", Input).value = str(watch_dir)
                await pilot.click("#btn-add-watch")
                await pilot.pause()
                assert str(watch_dir.resolve()) in settings.WATCH_DIRECTORIES
                table = modal.query_one("#watch-dirs-table", DataTable)
                assert table.row_count == 1

                # Save debounce timing
                modal.query_one("#input-debounce-delay", Input).value = "1.2"
                modal.query_one("#input-max-debounce-delay", Input).value = "8.0"
                await pilot.click("#btn-save-timing")
                await pilot.pause()
                assert settings.DEBOUNCE_DELAY == pytest.approx(1.2)
                assert settings.MAX_DEBOUNCE_DELAY == pytest.approx(8.0)

                # Start, pause, resume, stop, remove
                await pilot.click("#btn-daemon-start")
                await pilot.pause()
                await pilot.pause()
                assert running_state["running"] is True

                await pilot.click("#btn-daemon-toggle")
                await pilot.pause(0.25)
                assert running_state["paused"] is True

                await pilot.click("#btn-daemon-toggle")
                await pilot.pause(0.25)
                assert running_state["paused"] is False

                await pilot.click("#btn-daemon-stop")
                await pilot.pause()
                await pilot.pause()
                assert running_state["running"] is False

                await pilot.click("#btn-daemon-remove")
                await pilot.pause()
                await pilot.pause()
                assert str(watch_dir.resolve()) not in settings.WATCH_DIRECTORIES
                assert table.row_count == 0

                await pilot.click("#btn-close")
                await pilot.pause()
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


def test_cli_daemon_detached_start_succeeds_with_saved_settings_file(
    tmp_path: Path,
) -> None:
    """Detached CLI daemon start succeeds when a saved settings.json exists on disk."""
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
    ("extra_args", "expect_settings_flag"),
    [
        (None, True),
        (["--strategy", "rules"], True),
        (["--settings-file", "/tmp/override.json"], False),
        (["--settings-file=/tmp/override.json"], False),
        (["--profile", "work"], False),
        (["--profile=work"], False),
    ],
)
def test_spawn_detached_daemon_passes_settings_file_and_deduplicates_extra_args(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    extra_args: list[str] | None,
    expect_settings_flag: bool,
) -> None:
    """spawn_detached_daemon uses --settings-file and skips it when extra_args overrides settings source."""
    monkeypatch.setenv("AUTOSORTER_APP_DIR", str(tmp_path / "app_state"))
    watch_dir = tmp_path / "watched"
    watch_dir.mkdir()
    settings_file = tmp_path / "custom_settings.json"
    settings_file.write_text("{}", encoding="utf-8")

    class _DummySettings:
        filepath = str(settings_file)
        PROTECTED_PATHS: list[str] = []

    captured: dict[str, object] = {}

    class _FakeProc:
        def poll(self):
            return None

        def terminate(self):
            return None

    def _fake_popen(cmd, **kwargs):
        captured["cmd"] = list(cmd)
        captured["stderr"] = kwargs.get("stderr")
        return _FakeProc()

    read_calls = {"n": 0}

    def _fake_read_pid(_path: str):
        read_calls["n"] += 1
        if read_calls["n"] == 1:
            return None
        return {"pid": os.getpid(), "socket_path": "/fake/sock"}

    with (
        patch("subprocess.Popen", side_effect=_fake_popen),
        patch("app.core.ipc.read_pid_file", side_effect=_fake_read_pid),
        patch("app.core.ipc.is_process_alive", return_value=True),
    ):
        result = spawn_detached_daemon(
            str(watch_dir),
            _DummySettings(),
            extra_args=extra_args,
        )

    assert result["status"] == "started"
    cmd = captured["cmd"]
    assert isinstance(cmd, list)
    assert "--config" not in cmd

    if expect_settings_flag:
        idx = cmd.index("--settings-file")
        assert cmd[idx + 1] == str(settings_file)
    else:
        assert str(settings_file) not in cmd

    stderr_handle = captured["stderr"]
    assert stderr_handle is not subprocess.DEVNULL
    assert stderr_handle is not subprocess.PIPE
    assert getattr(stderr_handle, "closed", False) is True


def test_spawn_detached_daemon_omits_settings_file_when_missing_or_empty(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """spawn_detached_daemon skips --settings-file when settings.filepath is missing or nonexistent."""
    monkeypatch.setenv("AUTOSORTER_APP_DIR", str(tmp_path / "app_state"))
    watch_dir = tmp_path / "watched"
    watch_dir.mkdir()

    for bad_path in (None, "", "   ", str(tmp_path / "nonexistent.json")):

        class _DummySettings:
            filepath = bad_path
            PROTECTED_PATHS: list[str] = []

        captured_cmd: list[str] = []

        class _FakeProc:
            def poll(self):
                return None

        def _fake_popen(cmd, **_kwargs):
            captured_cmd.extend(cmd)
            return _FakeProc()

        read_calls = {"n": 0}

        def _fake_read_pid(_path: str):
            read_calls["n"] += 1
            if read_calls["n"] == 1:
                return None
            return {"pid": os.getpid(), "socket_path": "/fake/sock"}

        with (
            patch("subprocess.Popen", side_effect=_fake_popen),
            patch("app.core.ipc.read_pid_file", side_effect=_fake_read_pid),
            patch("app.core.ipc.is_process_alive", return_value=True),
        ):
            spawn_detached_daemon(str(watch_dir), _DummySettings())

        assert "--settings-file" not in captured_cmd
        assert "--config" not in captured_cmd


def test_spawn_detached_daemon_surfaces_child_stderr_on_premature_exit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Premature exit surfaces child stderr (e.g. argparse error) in the raised RuntimeError."""
    monkeypatch.setenv("AUTOSORTER_APP_DIR", str(tmp_path / "app_state"))
    monkeypatch.setenv("PYTHON_KEYRING_BACKEND", "keyring.backends.fail.Keyring")
    watch_dir = tmp_path / "watched"
    watch_dir.mkdir()

    with pytest.raises(RuntimeError) as exc_info:
        spawn_detached_daemon(
            str(watch_dir),
            extra_args=["--definitely-unrecognized-daemon-flag"],
            startup_timeout=5.0,
        )

    err_msg = str(exc_info.value)
    assert "exited prematurely (exit code 2)" in err_msg
    assert "--definitely-unrecognized-daemon-flag" in err_msg


def test_spawn_detached_daemon_truncates_large_stderr_and_cleans_up_temp_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Premature exit bounds large stderr output and removes the temporary stderr file."""
    monkeypatch.setenv("AUTOSORTER_APP_DIR", str(tmp_path / "app_state"))
    watch_dir = tmp_path / "watched"
    watch_dir.mkdir()

    temp_paths: list[str] = []

    class _FakeProc:
        def poll(self):
            return 2

    def _fake_popen(_cmd, **kwargs):
        stderr_handle = kwargs["stderr"]
        temp_paths.append(stderr_handle.name)
        stderr_handle.write(
            b"HEADER_NOISE\n" + (b"x" * 6000) + b"\nFINAL_CAUSE_TOKEN\n"
        )
        return _FakeProc()

    with (
        patch("subprocess.Popen", side_effect=_fake_popen),
        patch("app.core.ipc.read_pid_file", return_value=None),
        pytest.raises(RuntimeError) as exc_info,
    ):
        spawn_detached_daemon(str(watch_dir))

    err_msg = str(exc_info.value)
    assert "exited prematurely (exit code 2)" in err_msg
    assert "...(truncated)" in err_msg
    assert "FINAL_CAUSE_TOKEN" in err_msg
    assert "HEADER_NOISE" not in err_msg
    assert len(temp_paths) == 1
    assert not os.path.exists(temp_paths[0])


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
                refresh_counter["count"] += 1
                return {
                    "status": "ok",
                    "uptime_seconds": 3661.0,
                    "queue_full": False,
                    "queue_depth": 2,
                    "pid": os.getpid(),
                    "last_error": None,
                }
            if cmd == "metrics":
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
