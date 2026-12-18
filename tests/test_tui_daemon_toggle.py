"""Tests for watchdog daemon status badge, async polling, and toggle hotkey in AutoSorterTUI."""

import asyncio
import tempfile
from unittest.mock import AsyncMock, patch

import pytest
from textual.widgets import Static

from app.config import AppSettings
from app.ui.tui import AutoSorterTUI

pytestmark = [
    pytest.mark.xdist_group(name="tui_scan_daemon"),
    pytest.mark.cross_platform,
]


@pytest.fixture
def temp_workspace():
    """Create a temporary workspace directory structure for TUI testing."""
    with tempfile.TemporaryDirectory() as tmpdir:
        yield tmpdir


def test_daemon_idle_badge_by_default(temp_workspace):
    """Criterion 1: Status bar displays an idle badge when no daemon runs in the workspace folder."""

    async def _test():
        settings = AppSettings()
        settings._settings_model.AI_CONSENT_GRANTED = True
        app = AutoSorterTUI(
            settings=settings, base_dir=temp_workspace, skip_wizard=True
        )

        async with app.run_test() as pilot:
            await pilot.pause()
            sb = app.query_one("#status-bar", Static)
            rendered = str(sb.render())
            assert "[Daemon: Idle]" in rendered
            assert app._get_daemon_status_badge() == "[Daemon: Idle]"

    asyncio.run(_test())


def test_daemon_active_badge_when_daemon_running(temp_workspace):
    """Criterion 2: Status bar displays an active badge when a background watchdog daemon runs."""

    async def _test():
        settings = AppSettings()
        settings._settings_model.AI_CONSENT_GRANTED = True
        app = AutoSorterTUI(
            settings=settings, base_dir=temp_workspace, skip_wizard=True
        )

        fake_pid_info = {"pid": 99999, "socket_path": "/fake/socket"}
        telemetry = {
            "status": "running",
            "is_running": True,
            "is_paused": False,
            "is_moving": False,
        }

        with (
            patch("app.core.ipc.read_pid_file", return_value=fake_pid_info),
            patch("app.core.ipc.is_process_alive", return_value=True),
            patch(
                "app.core.ipc.DaemonIPCClient.send_command",
                new_callable=AsyncMock,
                return_value=telemetry,
            ),
        ):
            async with app.run_test() as pilot:
                await app.workers.wait_for_complete()
                await app._poll_daemon_status()
                await pilot.pause()
                sb = app.query_one("#status-bar", Static)
                rendered = str(sb.render())
                assert "[Daemon: Active]" in rendered
                assert app._get_daemon_status_badge() == "[Daemon: Active]"

    asyncio.run(_test())


def test_daemon_toggle_hotkey_sends_pause_request(temp_workspace):
    """Criterion 3: Pressing the assigned toggle shortcut sends a pause request when the daemon runs."""

    async def _test():
        settings = AppSettings()
        settings._settings_model.AI_CONSENT_GRANTED = True
        app = AutoSorterTUI(
            settings=settings, base_dir=temp_workspace, skip_wizard=True
        )

        fake_pid_info = {"pid": 99999, "socket_path": "/fake/socket"}
        daemon_status = {"status": "running", "is_running": True, "is_paused": False}

        async def fake_send(cmd, **kwargs):
            nonlocal daemon_status
            if cmd == "status":
                return dict(daemon_status)
            if cmd == "pause":
                daemon_status = {
                    "status": "paused",
                    "is_running": True,
                    "is_paused": True,
                }
                return {
                    "status": "paused",
                    "message": "Daemon triage pipeline paused",
                }
            return {}

        mock_send_command = AsyncMock(side_effect=fake_send)

        with (
            patch("app.core.ipc.read_pid_file", return_value=fake_pid_info),
            patch("app.core.ipc.is_process_alive", return_value=True),
            patch("app.core.ipc.DaemonIPCClient.send_command", mock_send_command),
        ):
            async with app.run_test() as pilot:
                app._daemon_state = "active"
                app.update_status()
                await pilot.pause()

                # Press 'p' shortcut to pause running daemon
                await pilot.press("p")
                await pilot.pause()

                mock_send_command.assert_any_await("pause", timeout=2.0)
                assert app._daemon_state == "paused"
                sb = app.query_one("#status-bar", Static)
                assert "[Daemon: Paused]" in str(sb.render())
                assert any(
                    "Watchdog daemon paused." in a["message"]
                    and a["priority"] == "assertive"
                    for a in app.announcements
                )

    asyncio.run(_test())


def test_daemon_toggle_hotkey_sends_resume_request(temp_workspace):
    """Criterion 4: Pressing the assigned toggle shortcut sends a resume request when the daemon is paused."""

    async def _test():
        settings = AppSettings()
        settings._settings_model.AI_CONSENT_GRANTED = True
        app = AutoSorterTUI(
            settings=settings, base_dir=temp_workspace, skip_wizard=True
        )

        fake_pid_info = {"pid": 99999, "socket_path": "/fake/socket"}
        daemon_status = {"status": "paused", "is_running": True, "is_paused": True}

        async def fake_send(cmd, **kwargs):
            nonlocal daemon_status
            if cmd == "status":
                return dict(daemon_status)
            if cmd == "resume":
                daemon_status = {
                    "status": "running",
                    "is_running": True,
                    "is_paused": False,
                }
                return {
                    "status": "resumed",
                    "message": "Daemon triage pipeline resumed",
                }
            return {}

        mock_send_command = AsyncMock(side_effect=fake_send)

        with (
            patch("app.core.ipc.read_pid_file", return_value=fake_pid_info),
            patch("app.core.ipc.is_process_alive", return_value=True),
            patch("app.core.ipc.DaemonIPCClient.send_command", mock_send_command),
        ):
            async with app.run_test() as pilot:
                app._daemon_state = "paused"
                app.update_status()
                await pilot.pause()

                # Press 'p' shortcut (alternative toggle shortcut)
                await pilot.press("p")
                await pilot.pause()

                mock_send_command.assert_any_await("resume", timeout=2.0)
                assert app._daemon_state == "active"
                sb = app.query_one("#status-bar", Static)
                assert "[Daemon: Active]" in str(sb.render())
                assert any(
                    "Watchdog daemon resumed." in a["message"]
                    and a["priority"] == "assertive"
                    for a in app.announcements
                )

    asyncio.run(_test())


def test_screen_reader_assertive_announcements_on_transitions(temp_workspace):
    """Criterion 5: Screen readers receive assertive announcements when the daemon transitions between states."""

    async def _test():
        settings = AppSettings()
        settings._settings_model.AI_CONSENT_GRANTED = True
        app = AutoSorterTUI(
            settings=settings, base_dir=temp_workspace, skip_wizard=True
        )

        fake_pid_info = {"pid": 99999, "socket_path": "/fake/socket"}
        telemetry_paused = {"status": "paused", "is_paused": True, "is_running": True}
        telemetry_active = {"status": "running", "is_paused": False, "is_running": True}
        status_responses = iter([telemetry_active, telemetry_paused])

        async def fake_send(cmd, **kwargs):
            if cmd == "status":
                return next(status_responses)
            if cmd == "health":
                return {"status": "ok", "queue_full": False, "last_error": None}
            return {}

        async with app.run_test() as pilot:
            await app.workers.wait_for_complete()
            await pilot.pause(0.05)

            with (
                patch("app.core.ipc.read_pid_file", return_value=fake_pid_info),
                patch("app.core.ipc.is_process_alive", return_value=True),
                patch(
                    "app.core.ipc.DaemonIPCClient.send_command",
                    new_callable=AsyncMock,
                    side_effect=fake_send,
                ),
            ):
                app._daemon_initialized = True
                app._daemon_state = "idle"

                # Transition idle -> active
                await app._poll_daemon_status()
                await pilot.pause()

                active_announcements = [
                    a
                    for a in app.announcements
                    if "Watchdog daemon resumed." in a["message"]
                    or "Watchdog daemon active." in a["message"]
                ]
                assert len(active_announcements) > 0
                assert active_announcements[-1]["priority"] == "assertive"

                # Transition active -> paused
                await app._poll_daemon_status()
                await pilot.pause()

                paused_announcements = [
                    a
                    for a in app.announcements
                    if "Watchdog daemon paused." in a["message"]
                ]
                assert len(paused_announcements) > 0
                assert paused_announcements[-1]["priority"] == "assertive"

    asyncio.run(_test())


def test_pipeline_busy_guard_prevents_moves_when_daemon_is_moving(temp_workspace):
    """Requirement 5: Interactive scan and execute pipelines warn users when conflicts arise."""
    settings = AppSettings()
    settings._settings_model.AI_CONSENT_GRANTED = True
    app = AutoSorterTUI(settings=settings, base_dir=temp_workspace, skip_wizard=True)

    app._daemon_is_moving = True
    is_busy = app._announce_if_busy("execute the plan")
    assert is_busy is True

    conflict_announcements = [
        a
        for a in app.announcements
        if "Watchdog daemon is currently moving files" in a["message"]
    ]
    assert len(conflict_announcements) == 1
    assert conflict_announcements[0]["priority"] == "assertive"


def test_daemon_toggle_hotkey_idle_announces_no_daemon(temp_workspace):
    """Test pressing toggle hotkey when no daemon runs emits assertive announcement."""

    async def _test():
        settings = AppSettings()
        settings._settings_model.AI_CONSENT_GRANTED = True
        app = AutoSorterTUI(
            settings=settings, base_dir=temp_workspace, skip_wizard=True
        )

        async with app.run_test() as pilot:
            await pilot.pause()
            await pilot.press("p")
            await pilot.pause()

            idle_announcements = [
                a
                for a in app.announcements
                if "No background watchdog daemon is running for this workspace."
                in a["message"]
            ]
            assert len(idle_announcements) >= 1
            assert idle_announcements[-1]["priority"] == "assertive"

            # Pressing Ctrl+T opens DaemonWatchManagerModal
            from app.ui.modals.daemon import DaemonWatchManagerModal

            await pilot.press("ctrl+t")
            await pilot.pause()
            assert isinstance(app.screen, DaemonWatchManagerModal)

    asyncio.run(_test())


def test_scan_pipeline_aborts_when_daemon_is_moving(temp_workspace):
    """Requirement 5: Interactive scan pipeline refuses to start while daemon moves files."""

    async def _test():
        settings = AppSettings()
        settings._settings_model.AI_CONSENT_GRANTED = True
        app = AutoSorterTUI(
            settings=settings, base_dir=temp_workspace, skip_wizard=True
        )

        async with app.run_test() as pilot:
            await pilot.pause()
            app._daemon_is_moving = True
            app.action_scan_directory()
            await pilot.pause()

            conflict_announcements = [
                a
                for a in app.announcements
                if "Watchdog daemon is currently moving files" in a["message"]
            ]
            assert len(conflict_announcements) >= 1
            assert conflict_announcements[-1]["priority"] == "assertive"

    asyncio.run(_test())


def test_daemon_idle_poll_executes_zero_stat_calls(temp_workspace):
    """Background 1.0s daemon status polling and missing PID lookup execute zero stat/lexists/samefile calls."""
    from app.core.ipc import read_pid_file

    async def _test():
        settings = AppSettings()
        settings._settings_model.AI_CONSENT_GRANTED = True
        app = AutoSorterTUI(
            settings=settings, base_dir=temp_workspace, skip_wizard=True
        )

        async with app.run_test() as pilot:
            await pilot.pause(0.05)
            while list(app.workers):
                await app.workers.wait_for_complete()
                await pilot.pause()
            # Drain debounced AppSettings._save timers so background thread
            # os.path.exists/os.stat calls cannot race with the global os.stat patch.
            AppSettings._cancel_all_file_timers()

            with (
                patch("os.path.lexists") as mock_lexists,
                patch("os.path.samefile") as mock_samefile,
                patch("os.stat") as mock_stat,
                patch("os.lstat") as mock_lstat,
            ):
                assert read_pid_file(temp_workspace) is None
                await app._poll_daemon_status()
                await app._poll_daemon_status()

                assert mock_lexists.call_count == 0
                assert mock_samefile.call_count == 0
                assert mock_stat.call_count == 0
                assert mock_lstat.call_count == 0
                assert app._get_daemon_status_badge() == "[Daemon: Idle]"

    asyncio.run(_test())


def test_daemon_poll_skips_overlap_and_resets_guard_on_cancel_and_error(temp_workspace):
    """Overlapping _poll_daemon_status calls return early and finally always clears the guard."""

    async def _test():
        settings = AppSettings()
        settings._settings_model.AI_CONSENT_GRANTED = True
        app = AutoSorterTUI(
            settings=settings, base_dir=temp_workspace, skip_wizard=True
        )
        assert app._daemon_poll_in_flight is False

        started = asyncio.Event()
        release = asyncio.Event()
        call_count = 0

        async def blocked_send(self_client, cmd, **kwargs):
            nonlocal call_count
            if cmd == "status":
                call_count += 1
                started.set()
            await release.wait()
            if cmd == "health":
                return {"status": "ok", "queue_full": False, "last_error": None}
            return {"status": "running", "is_running": True, "is_paused": False}

        fake_pid_info = {"pid": 99999, "socket_path": "/fake/socket"}
        async with app.run_test() as pilot:
            await app.workers.wait_for_complete()
            await pilot.pause(0.05)

            with (
                patch("app.core.ipc.read_pid_file", return_value=fake_pid_info),
                patch("app.core.ipc.is_process_alive", return_value=True),
                patch(
                    "app.core.ipc.DaemonIPCClient.send_command",
                    autospec=True,
                    side_effect=blocked_send,
                ),
            ):
                first_task = asyncio.create_task(app._poll_daemon_status())
                await asyncio.wait_for(started.wait(), timeout=2.0)
                assert app._daemon_poll_in_flight is True

                # Second overlapping poll returns immediately without invoking IPC.
                await app._poll_daemon_status()
                assert call_count == 1

                # Cancelling the in-flight poll still resets _daemon_poll_in_flight.
                first_task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await first_task
                assert app._daemon_poll_in_flight is False

                # Subsequent poll runs normally after cancellation.
                release.set()
                await app._poll_daemon_status()
                assert call_count == 2
                assert app._daemon_poll_in_flight is False
                assert app._daemon_state == "active"

        # Unexpected exception inside _collect_watched_poll_dirs still resets the guard.
        with patch.object(
            app, "_collect_watched_poll_dirs", side_effect=RuntimeError("boom")
        ):
            with pytest.raises(RuntimeError, match="boom"):
                await app._poll_daemon_status()
        assert app._daemon_poll_in_flight is False

    asyncio.run(_test())


def test_daemon_poll_parallelizes_folders_and_attaches_prefetched_pid_info(tmp_path):
    """_poll_daemon_status polls candidate folders concurrently and attaches _prefetched_pid_info."""
    dir_a = tmp_path / "dir_a"
    dir_b = tmp_path / "dir_b"
    dir_a.mkdir()
    dir_b.mkdir()

    async def _test():
        settings = AppSettings()
        settings._settings_model.AI_CONSENT_GRANTED = True
        settings._settings_model.WATCH_DIRECTORIES = [str(dir_a), str(dir_b)]
        app = AutoSorterTUI(settings=settings, base_dir=str(dir_a), skip_wizard=True)

        both_started = asyncio.Event()
        in_flight = 0
        seen_prefetched: list[dict[str, object] | None] = []

        async def concurrent_send(self_client, method, timeout=15.0):
            nonlocal in_flight
            assert method in ("status", "health")
            assert timeout == 1.0
            if method == "health":
                return {"status": "ok", "queue_full": False, "last_error": None}
            seen_prefetched.append(self_client._prefetched_pid_info)
            in_flight += 1
            if in_flight == 2:
                both_started.set()
            await asyncio.wait_for(both_started.wait(), timeout=2.0)
            return {
                "status": "running",
                "is_running": True,
                "is_paused": False,
                "is_moving": False,
            }

        def fake_read_pid(folder: str) -> dict[str, object]:
            return {"pid": 42424, "socket_path": f"/fake/{folder}.sock"}

        with (
            patch("app.core.ipc.read_pid_file", side_effect=fake_read_pid),
            patch("app.core.ipc.is_process_alive", return_value=True),
            patch(
                "app.core.ipc.DaemonIPCClient.send_command",
                autospec=True,
                side_effect=concurrent_send,
            ),
        ):
            async with app.run_test() as pilot:
                await app.workers.wait_for_complete()
                await pilot.pause(0.05)

                seen_prefetched.clear()
                in_flight = 0
                both_started.clear()

                await app._poll_daemon_status()
                assert len(seen_prefetched) == 2
                assert all(
                    isinstance(info, dict) and info.get("pid") == 42424
                    for info in seen_prefetched
                )
                assert app._daemon_state == "active"

    asyncio.run(_test())
