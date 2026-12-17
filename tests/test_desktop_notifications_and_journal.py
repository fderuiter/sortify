"""Unit tests for cross-platform OS desktop notifications, persistent daemon journal, and TUI alerts."""

from __future__ import annotations

import asyncio
import base64
import os
import subprocess
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from textual.widgets import Static

from app.config import AppSettings
from app.core.daemon import (
    ContinuousWatchdogDaemon,
    DaemonState,
    FileChangeEvent,
    run_all_watch_directories,
)
from app.core.ipc import DaemonActivityJournal, get_journal_file_path
from app.core.os_launcher import (
    DesktopNotificationRateLimiter,
    build_linux_notification_command,
    build_macos_notification_command,
    build_windows_notification_command,
    dispatch_desktop_notification,
    is_desktop_notification_allowed,
    reset_desktop_notification_rate_limiter,
)
from app.ui.notifications import NotificationManager, NotificationMode, notify
from app.ui.tui import AutoSorterTUI


@pytest.fixture(autouse=True)
def _reset_rate_limiter_and_notifications():
    """Ensure clean rate-limiter and NotificationManager state around every test."""
    reset_desktop_notification_rate_limiter()
    NotificationManager.reset_instance()
    yield
    reset_desktop_notification_rate_limiter()
    NotificationManager.reset_instance()


# ---------------------------------------------------------------------------
# 1. Cross-platform command builders & sanitization
# ---------------------------------------------------------------------------


def test_build_macos_notification_command_uses_argv_and_sanitizes():
    """macOS command uses osascript with argv to prevent injection and scrubs secrets."""
    secret = "-".join(("sk", "proj", "1234567890abcdef" * 2))
    cmd = build_macos_notification_command(
        'Alert "Quote"',
        f"Leak {secret}\nsecond line",
        severity="warning",
    )
    assert cmd[0] == "osascript"
    assert cmd[1] == "-e"
    assert "on run argv" in cmd[2]
    assert cmd[3] == "--"
    assert cmd[4] == 'Alert "Quote"'
    assert secret not in cmd[5]
    assert "\n" not in cmd[5]


def test_build_linux_notification_command_maps_urgency():
    """Linux notify-send command maps severity to low/normal/critical urgency."""
    cmd_err = build_linux_notification_command("Err", "Boom", severity="error")
    assert cmd_err[:4] == [
        "notify-send",
        "--app-name=Sortify",
        "--urgency=critical",
        "--",
    ]
    assert cmd_err[4:] == ["Err", "Boom"]

    cmd_warn = build_linux_notification_command("Warn", "Hold", severity="warning")
    assert "--urgency=normal" in cmd_warn

    cmd_info = build_linux_notification_command("Info", "Done", severity="info")
    assert "--urgency=low" in cmd_info


def test_build_windows_notification_command_uses_base64_utf8_payloads():
    """Windows PowerShell command encodes UTF-8 title/body as Base64 matching native_dialog.py."""
    title = "Sortify Alert — Café"
    body = "Held <sensitive> & 'file'"
    cmd = build_windows_notification_command(title, body, severity="error")
    assert cmd[:6] == [
        "powershell",
        "-NoProfile",
        "-NonInteractive",
        "-ExecutionPolicy",
        "Bypass",
        "-Command",
    ]
    script = cmd[6]
    expected_title_b64 = base64.b64encode(title.encode("utf-8")).decode("ascii")
    expected_body_b64 = base64.b64encode(body.encode("utf-8")).decode("ascii")
    assert expected_title_b64 in script
    assert expected_body_b64 in script
    assert "ToastNotificationManager" in script
    assert "SecurityElement]::Escape" in script
    assert "ToolTipIcon]::Error" in script


# ---------------------------------------------------------------------------
# 2. Headless fallback, missing binaries, timeouts, and rate limiting
# ---------------------------------------------------------------------------


def test_dispatch_desktop_notification_silent_headless_fallback():
    """Linux without DISPLAY or WAYLAND_DISPLAY returns silently without invoking runner."""
    runner = MagicMock()
    res = dispatch_desktop_notification(
        "Title",
        "Body",
        severity="error",
        platform="linux",
        env={"PATH": "/usr/bin"},
        which_fn=lambda name, path=None: f"/usr/bin/{name}",
        runner=runner,
        async_dispatch=False,
    )
    assert res.dispatched is False
    assert res.reason == "headless"
    runner.assert_not_called()


def test_dispatch_desktop_notification_missing_binary_fallback():
    """Missing OS notification binary fails silently across macOS, Linux, and Windows."""
    for plat, env in (
        ("darwin", {"PATH": "/usr/bin"}),
        ("linux", {"PATH": "/usr/bin", "DISPLAY": ":0"}),
        ("win32", {"PATH": "C:\\Windows"}),
    ):
        runner = MagicMock()
        res = dispatch_desktop_notification(
            "Title",
            "Body",
            severity="error",
            platform=plat,
            env=env,
            which_fn=lambda _name, path=None: None,
            runner=runner,
            async_dispatch=False,
            rate_limiter=DesktopNotificationRateLimiter(cooldown_seconds=0.0),
        )
        assert res.dispatched is False
        assert res.reason == "missing_binary"
        runner.assert_not_called()


def test_dispatch_desktop_notification_timeout_and_nonzero_exit_silent():
    """Subprocess timeouts and non-zero exits are caught silently without raising."""
    limiter = DesktopNotificationRateLimiter(cooldown_seconds=0.0)

    def _timeout_runner(*_args, **_kwargs):
        raise subprocess.TimeoutExpired(cmd=["notify-send"], timeout=1.0)

    res_timeout = dispatch_desktop_notification(
        "Title",
        "Body",
        severity="error",
        platform="linux",
        env={"PATH": "/usr/bin", "DISPLAY": ":0"},
        which_fn=lambda name, path=None: f"/usr/bin/{name}",
        runner=_timeout_runner,
        async_dispatch=False,
        rate_limiter=limiter,
    )
    assert res_timeout.dispatched is False
    assert res_timeout.reason == "execution_failed"

    res_nonzero = dispatch_desktop_notification(
        "Title",
        "Body",
        severity="error",
        platform="darwin",
        env={"PATH": "/usr/bin"},
        which_fn=lambda name, path=None: f"/usr/bin/{name}",
        runner=lambda *_a, **_kw: SimpleNamespace(returncode=1),
        async_dispatch=False,
        rate_limiter=limiter,
    )
    assert res_nonzero.dispatched is False
    assert res_nonzero.reason == "execution_failed"


def test_desktop_notification_rate_limiter_scopes_by_folder_and_event_type(tmp_path):
    """Rate limiter blocks bursts for the same (folder, event_type) and resets after cooldown."""
    now = 100.0
    limiter = DesktopNotificationRateLimiter(cooldown_seconds=30.0, clock=lambda: now)
    dir_a = str(tmp_path / "a")
    dir_b = str(tmp_path / "b")

    assert limiter.allow(dir_a, "quarantine") is True
    assert limiter.allow(dir_a, "quarantine") is False
    # Distinct event type in same folder is allowed
    assert limiter.allow(dir_a, "worker_error") is True
    # Same event type in distinct folder is allowed
    assert limiter.allow(dir_b, "quarantine") is True

    # Advancing clock past cooldown allows the original key again
    now = 131.0
    assert limiter.allow(dir_a, "quarantine") is True


# ---------------------------------------------------------------------------
# 3. AppSettings & NotificationManager integration
# ---------------------------------------------------------------------------


def test_app_settings_desktop_notification_controls_and_severity_filter():
    """AppSettings desktop notification toggles and severity filters work dynamically."""
    settings = AppSettings()
    assert settings.DAEMON_DESKTOP_NOTIFICATIONS_ENABLED is True
    assert settings.DAEMON_DESKTOP_NOTIFICATION_LEVEL == "warning"

    assert is_desktop_notification_allowed(settings, "info") == (
        False,
        "filtered_by_level",
    )
    assert is_desktop_notification_allowed(settings, "warning") == (True, "allowed")
    assert is_desktop_notification_allowed(settings, "error") == (True, "allowed")

    settings.DAEMON_DESKTOP_NOTIFICATION_LEVEL = "error"
    assert is_desktop_notification_allowed(settings, "warning") == (
        False,
        "filtered_by_level",
    )
    assert is_desktop_notification_allowed(settings, "error") == (True, "allowed")

    settings.DAEMON_DESKTOP_NOTIFICATIONS_ENABLED = False
    assert is_desktop_notification_allowed(settings, "error") == (False, "disabled")

    with pytest.raises(ValueError, match="DAEMON_DESKTOP_NOTIFICATION_LEVEL"):
        settings.DAEMON_DESKTOP_NOTIFICATION_LEVEL = "invalid_level"


def test_notification_manager_desktop_mode_and_flag():
    """NotificationManager dispatches OS alerts in DESKTOP mode or when desktop=True."""
    runner = MagicMock(return_value=SimpleNamespace(returncode=0))
    mgr = NotificationManager.get_instance()
    mgr.set_mode(NotificationMode.DESKTOP)

    res = notify(
        "Quarantined file.pdf",
        type="warning",
        caption="Sortify Quarantine",
        platform="linux",
        env={"PATH": "/usr/bin", "DISPLAY": ":0"},
        which_fn=lambda name, path=None: f"/usr/bin/{name}",
        runner=runner,
        async_dispatch=False,
        cooldown_seconds=0.0,
    )
    assert res["mode"] == "desktop"
    assert res["desktop"]["dispatched"] is True
    runner.assert_called_once()
    called_cmd = runner.call_args.args[0]
    assert called_cmd[0] == "notify-send"
    assert "--urgency=normal" in called_cmd


# ---------------------------------------------------------------------------
# 4. Persistent rotating JSONL journal & daemon restart hydration
# ---------------------------------------------------------------------------


def test_daemon_activity_journal_rotation_and_resilience(tmp_path, monkeypatch):
    """Journal rotates cleanly when max_bytes is exceeded and skips malformed lines."""
    monkeypatch.setenv("AUTOSORTER_APP_DIR", str(tmp_path / "app_state"))
    watch_dir = str(tmp_path / "watched")
    os.makedirs(watch_dir, exist_ok=True)

    journal = DaemonActivityJournal(watch_dir, max_bytes=320, max_backups=2)
    for i in range(12):
        journal.append(
            {
                "timestamp": f"2026-12-17T10:00:{i:02d}+00:00",
                "outcome": "quarantined" if i % 4 == 0 else "triaged",
                "file_path": os.path.join(watch_dir, f"doc_{i}.pdf"),
                "reason": f"Processed item #{i} with padding {'a' * 40}",
            }
        )

    active_path = get_journal_file_path(watch_dir, create_dir=False)
    assert os.path.isfile(active_path)
    assert os.path.isfile(f"{active_path}.1")
    # Backup count is bounded by max_backups=2 (no .3 file)
    assert not os.path.exists(f"{active_path}.3")

    # Inject a corrupted partial JSON line into the active file
    with open(active_path, "a", encoding="utf-8") as fh:
        fh.write("{corrupted json line\n")

    recent = journal.read_recent(limit=20)
    assert len(recent) >= 3
    assert recent[-1]["file_path"].endswith("doc_11.pdf")


def test_daemon_hydrates_activity_log_across_restarts(tmp_path, monkeypatch):
    """Restarting ContinuousWatchdogDaemon preserves prior activity in get_recent_events."""
    monkeypatch.setenv("AUTOSORTER_APP_DIR", str(tmp_path / "app_state"))
    watch_dir = tmp_path / "inbox"
    watch_dir.mkdir()
    settings = AppSettings()

    daemon1 = ContinuousWatchdogDaemon(settings, str(watch_dir))
    daemon1._record_activity(
        "quarantined",
        str(watch_dir / "secret.pdf"),
        "Quarantine interceptor status: QUARANTINED",
    )
    daemon1._record_activity(
        "triaged",
        str(watch_dir / "invoice.pdf"),
        "Fast-path: moved 1 file",
    )

    # Simulate restart by instantiating a brand new daemon for the same folder
    daemon2 = ContinuousWatchdogDaemon(settings, str(watch_dir))
    events = daemon2.get_recent_events()["events"]
    assert len(events) == 2
    assert events[0]["outcome"] == "triaged"
    assert events[0]["file_path"].endswith("invoice.pdf")
    assert events[1]["outcome"] == "quarantined"
    assert events[1]["file_path"].endswith("secret.pdf")


def test_daemon_quarantine_hold_dispatches_alert_and_honors_disable_setting(
    tmp_path, monkeypatch
):
    """Quarantine hold writes journal entry and dispatches alert only when enabled."""
    monkeypatch.setenv("AUTOSORTER_APP_DIR", str(tmp_path / "app_state"))
    watch_dir = tmp_path / "watch"
    watch_dir.mkdir()
    target_file = watch_dir / "pii.txt"
    target_file.write_text("DO NOT LEAK THIS FILE CONTENT", encoding="utf-8")

    settings = AppSettings()
    settings.DAEMON_DESKTOP_NOTIFICATIONS_ENABLED = True
    daemon = ContinuousWatchdogDaemon(settings, str(watch_dir))
    daemon.state = DaemonState.RUNNING

    fake_session = MagicMock()
    fake_session.db = MagicMock()
    fake_record = SimpleNamespace(
        status="QUARANTINED",
        job_id="job-1",
        file_hash="abc",
        original_relative_path="pii.txt",
        staged_filepath=str(tmp_path / "staged.txt"),
        matched_rules=[],
        severity="high",
    )

    with (
        patch.object(daemon, "_get_or_create_session", return_value=fake_session),
        patch.object(daemon, "_reload_settings_if_needed"),
        patch.object(daemon, "_wait_for_file_quiescence", return_value=(True, True)),
        patch(
            "app.core.daemon.QuarantineInterceptorService._stage_and_process_phase0",
            return_value=({"staged_filepath": None, "document_cached": False}, {}),
        ),
        patch("app.core.daemon.validate_quarantine_record", return_value=fake_record),
        patch("app.core.daemon.dispatch_desktop_notification") as mock_dispatch,
    ):
        ev = FileChangeEvent(
            event_type="created", file_path=str(target_file), timestamp=1.0
        )
        asyncio.run(daemon._process_single_event(ev))

    mock_dispatch.assert_called_once()
    args, kwargs = mock_dispatch.call_args
    assert "Quarantine" in args[0]
    assert "pii.txt" in args[1]
    assert "DO NOT LEAK THIS FILE CONTENT" not in args[1]
    assert kwargs["severity"] == "warning"

    # Journal entry was persisted even if desktop alerts are disabled next
    entries = DaemonActivityJournal(str(watch_dir)).read_recent(limit=10)
    assert any(e["outcome"] == "quarantined" for e in entries)

    # Disabling desktop notifications suppresses OS dispatch while still writing journal
    settings.DAEMON_DESKTOP_NOTIFICATIONS_ENABLED = False
    target_file_2 = watch_dir / "pii2.txt"
    target_file_2.write_text("SECRET BODY 2", encoding="utf-8")

    runner = MagicMock()
    with (
        patch.object(daemon, "_get_or_create_session", return_value=fake_session),
        patch.object(daemon, "_reload_settings_if_needed"),
        patch.object(daemon, "_wait_for_file_quiescence", return_value=(True, True)),
        patch(
            "app.core.daemon.QuarantineInterceptorService._stage_and_process_phase0",
            return_value=({"staged_filepath": None, "document_cached": False}, {}),
        ),
        patch("app.core.daemon.validate_quarantine_record", return_value=fake_record),
        patch("app.core.os_launcher.run_background_process", runner),
    ):
        ev2 = FileChangeEvent(
            event_type="created", file_path=str(target_file_2), timestamp=2.0
        )
        asyncio.run(daemon._process_single_event(ev2))

    runner.assert_not_called()
    entries_after = DaemonActivityJournal(str(watch_dir)).read_recent(limit=10)
    assert len([e for e in entries_after if e["outcome"] == "quarantined"]) == 2


def test_run_all_watch_directories_persists_journal_and_sends_one_grouped_alert(
    tmp_path, monkeypatch
):
    """Scheduled sweep writes per-folder journal summaries and sends one grouped desktop alert."""
    monkeypatch.setenv("AUTOSORTER_APP_DIR", str(tmp_path / "app_state"))
    dir_a = tmp_path / "dir_a"
    dir_b = tmp_path / "dir_b"
    dir_a.mkdir()
    dir_b.mkdir()

    settings = AppSettings()
    settings._settings_model.WATCH_DIRECTORIES = [str(dir_a), str(dir_b)]

    fake_outcome_a = SimpleNamespace(
        moved=[],
        quarantined=["secret.pdf"],
        staged=[],
        trashed=[],
        failed=[],
        session_id="sess-a",
        summary={"session_id": "sess-a"},
    )
    fake_outcome_b = SimpleNamespace(
        moved=[],
        quarantined=[],
        staged=[],
        trashed=[],
        failed=[("bad.pdf", "PermissionError")],
        session_id="sess-b",
        summary={"session_id": "sess-b"},
    )
    outcomes = iter([fake_outcome_a, fake_outcome_b])

    fake_pipeline = MagicMock()
    fake_pipeline.plan.return_value = {"Docs": ["file.pdf"]}
    fake_pipeline.execute.side_effect = lambda *_a, **_kw: next(outcomes)

    with (
        patch("app.core.daemon.AppSession", return_value=MagicMock()),
        patch("app.core.daemon.SortPipeline", return_value=fake_pipeline),
        patch("app.core.daemon.dispatch_desktop_notification") as mock_dispatch,
    ):
        summary = run_all_watch_directories(settings)

    assert summary["failed"] == 1
    assert summary["succeeded"] == 1
    # Exactly ONE grouped desktop alert for the entire sweep
    mock_dispatch.assert_called_once()
    alert_args, alert_kwargs = mock_dispatch.call_args
    assert "Scheduled Sweep" in alert_args[0]
    assert "1 failed folder(s)" in alert_args[1]
    assert "1 quarantined file(s)" in alert_args[1]
    assert alert_kwargs["severity"] == "error"

    # Both folders recorded persistent journal entries
    journal_a = DaemonActivityJournal(str(dir_a)).read_recent(limit=5)
    journal_b = DaemonActivityJournal(str(dir_b)).read_recent(limit=5)
    assert journal_a[-1]["outcome"] == "quarantined"
    assert journal_b[-1]["outcome"] == "failed"


# ---------------------------------------------------------------------------
# 5. TUI poller degraded-state transitions & unread journal alert badges
# ---------------------------------------------------------------------------


@pytest.mark.xdist_group(name="tui_scan_daemon")
def test_tui_poller_degraded_health_and_unread_journal_alerts(tmp_path, monkeypatch):
    """TUI poller surfaces [Daemon: Degraded], unread alert counts, and announces new alerts."""
    monkeypatch.setenv("AUTOSORTER_APP_DIR", str(tmp_path / "app_state"))
    workspace = tmp_path / "workspace"
    workspace.mkdir()

    # Pre-seed a persisted quarantine hold in the folder's journal
    DaemonActivityJournal(str(workspace)).append(
        {
            "timestamp": "2026-12-17T10:15:00+00:00",
            "outcome": "quarantined",
            "file_path": str(workspace / "ssn_scan.pdf"),
            "reason": "Quarantine interceptor status: QUARANTINED",
        }
    )

    async def _test():
        settings = AppSettings()
        settings._settings_model.AI_CONSENT_GRANTED = True
        app = AutoSorterTUI(
            settings=settings, base_dir=str(workspace), skip_wizard=True
        )

        fake_pid_info = {"pid": 99999, "socket_path": "/fake/socket"}

        async def fake_send(cmd, **kwargs):
            if cmd == "status":
                return {
                    "status": "running",
                    "is_running": True,
                    "is_paused": False,
                    "is_moving": False,
                }
            if cmd == "health":
                return {
                    "status": "degraded",
                    "queue_full": False,
                    "last_error": "RuntimeError: worker crashed",
                }
            return {}

        with (
            patch("app.core.ipc.read_pid_file", return_value=fake_pid_info),
            patch("app.core.ipc.is_process_alive", return_value=True),
            patch(
                "app.core.ipc.DaemonIPCClient.send_command",
                new_callable=AsyncMock,
                side_effect=fake_send,
            ),
        ):
            async with app.run_test() as pilot:
                await app.workers.wait_for_complete()
                await app._poll_daemon_status()
                await pilot.pause(0.05)

                badge = app._get_daemon_status_badge()
                assert badge == "[Daemon: Degraded | 1 alert]"
                sb = app.query_one("#status-bar", Static)
                assert "[Daemon: Degraded | 1 alert]" in str(sb.render())

                # Assertive announcements emitted for degraded state and quarantine alert
                messages = [a["message"] for a in app.announcements]
                assert any("degraded" in m.lower() for m in messages)
                assert any("ssn_scan.pdf" in m for m in messages)

    asyncio.run(_test())
