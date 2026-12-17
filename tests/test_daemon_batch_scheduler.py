"""Unit and integration tests for batch daemon CLI, OS autostart/schedule, and TUI controls."""

from __future__ import annotations

import asyncio
import json
import os
import plistlib
import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from textual.widgets import Button, Checkbox, Input, Select, Static

from app.config import AppSettings
from app.core.daemon import (
    control_all_daemons,
    resolve_watch_directories,
    run_all_watch_directories,
    start_all_daemons,
)
from app.core.folder_lock import FolderLock
from app.core.ipc import is_process_alive, list_active_daemons, read_pid_file
from app.core.os_scheduler import (
    AUTOSTART_LABEL,
    SCHEDULE_LABEL,
    SYSTEMD_AUTOSTART_SERVICE,
    SYSTEMD_SCHEDULE_SERVICE,
    SYSTEMD_SCHEDULE_TIMER,
    WINDOWS_AUTOSTART_TASK,
    WINDOWS_SCHEDULE_TASK,
    XDG_AUTOSTART_DESKTOP,
    build_cli_command,
    clear_schedule,
    disable_autostart,
    enable_autostart,
    get_autostart_status,
    get_schedule_status,
    set_schedule,
    validate_schedule_spec,
)
from app.ui.modals.daemon import DaemonWatchManagerModal
from app.ui.tui import AutoSorterTUI

pytestmark = pytest.mark.xdist_group(name="tui_scan_daemon")


def _run_cli(
    args: list[str],
    *,
    cwd: Path,
    app_dir: Path,
    extra_env: dict[str, str] | None = None,
    timeout: float = 25.0,
) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["AUTOSORTER_APP_DIR"] = str(app_dir)
    env["PYTHON_KEYRING_BACKEND"] = "keyring.backends.fail.Keyring"
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        [sys.executable, "-m", "app.main", *args],
        cwd=str(cwd),
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def _ok_runner(recorded: list[list[str]]):
    def _run(cmd: list[str]) -> subprocess.CompletedProcess[str]:
        recorded.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    return _run


# ---------------------------------------------------------------------------
# OS command builder & template generation (macOS, Linux, Windows)
# ---------------------------------------------------------------------------


def test_build_cli_command_packaged_and_source() -> None:
    """build_cli_command switches cleanly between packaged binary and python -m app.main."""
    src_cmd = build_cli_command(
        ["daemon", "start", "--all"],
        settings_file="/tmp/custom.json",
        packaged=False,
        executable="/usr/bin/python3",
    )
    assert src_cmd == [
        "/usr/bin/python3",
        "-m",
        "app.main",
        "daemon",
        "start",
        "--all",
        "--settings-file",
        "/tmp/custom.json",
    ]

    pkg_cmd = build_cli_command(
        ["daemon", "run-all"],
        packaged=True,
        executable="/Applications/Sortify/smart-autosorter",
    )
    assert pkg_cmd == [
        "/Applications/Sortify/smart-autosorter",
        "daemon",
        "run-all",
    ]


def test_validate_schedule_spec_rejects_invalid_inputs() -> None:
    """validate_schedule_spec enforces valid intervals, 24h HH:MM times, and weekdays."""
    assert validate_schedule_spec("daily", time_str="03:45", day="mon") == (
        "daily",
        3,
        45,
        "mon",
    )
    with pytest.raises(ValueError, match="Unsupported schedule interval"):
        validate_schedule_spec("yearly")
    with pytest.raises(ValueError, match="Invalid schedule time"):
        validate_schedule_spec("daily", time_str="25:00")
    with pytest.raises(ValueError, match="Invalid schedule day"):
        validate_schedule_spec("weekly", day="funday")


def test_macos_launchd_autostart_and_schedule(
    tmp_path: Path, isolated_app_dir: Path
) -> None:
    """macOS LaunchAgent templates are valid XML plists for autostart and all schedule cadences."""
    _ = isolated_app_dir
    recorded: list[list[str]] = []
    runner = _ok_runner(recorded)
    home = tmp_path / "mac_home"
    home.mkdir()

    # Autostart enable/status/disable
    res = enable_autostart(
        platform="darwin",
        home_dir=home,
        runner=runner,
        packaged=True,
        executable="/usr/local/bin/smart-autosorter",
    )
    assert res["enabled"] is True
    assert res["backend"] == "launchd"
    plist_path = home / "Library" / "LaunchAgents" / f"{AUTOSTART_LABEL}.plist"
    assert plist_path.is_file()
    parsed = plistlib.loads(plist_path.read_bytes())
    assert parsed["Label"] == AUTOSTART_LABEL
    assert parsed["RunAtLoad"] is True
    assert parsed["ProgramArguments"] == [
        "/usr/local/bin/smart-autosorter",
        "daemon",
        "start",
        "--all",
    ]
    assert ["launchctl", "load", "-w", str(plist_path)] in recorded

    status = get_autostart_status(platform="darwin", home_dir=home)
    assert status["enabled"] is True
    assert status["command"] == parsed["ProgramArguments"]

    dis = disable_autostart(platform="darwin", home_dir=home, runner=runner)
    assert dis["enabled"] is False
    assert not plist_path.exists()
    assert ["launchctl", "unload", "-w", str(plist_path)] in recorded

    # Schedule cadences
    sched_path = home / "Library" / "LaunchAgents" / f"{SCHEDULE_LABEL}.plist"
    for interval, expected_key, expected_val in (
        ("every-30m", "StartInterval", 1800),
        ("hourly", "StartCalendarInterval", {"Minute": 0}),
        ("daily", "StartCalendarInterval", {"Hour": 4, "Minute": 15}),
        ("weekly", "StartCalendarInterval", {"Weekday": 3, "Hour": 4, "Minute": 15}),
    ):
        set_res = set_schedule(
            interval,
            time_str="04:15",
            day="wed",
            platform="darwin",
            home_dir=home,
            runner=runner,
            packaged=False,
            executable="/usr/bin/python3",
        )
        assert set_res["enabled"] is True
        assert set_res["interval"] == interval
        sched_plist = plistlib.loads(sched_path.read_bytes())
        assert sched_plist["Label"] == SCHEDULE_LABEL
        assert sched_plist["ProgramArguments"][-2:] == ["daemon", "run-all"]
        assert sched_plist[expected_key] == expected_val

        st = get_schedule_status(platform="darwin", home_dir=home)
        assert st["enabled"] is True
        assert st["interval"] == interval

    clr = clear_schedule(platform="darwin", home_dir=home, runner=runner)
    assert clr["enabled"] is False
    assert not sched_path.exists()


def test_linux_systemd_and_xdg_autostart_and_schedule(
    tmp_path: Path, isolated_app_dir: Path
) -> None:
    """Linux writes user-scope systemd units/timers and XDG .desktop entries cleanly."""
    _ = isolated_app_dir
    recorded: list[list[str]] = []
    runner = _ok_runner(recorded)
    home = tmp_path / "linux_home"
    xdg_cfg = home / ".config"
    home.mkdir()

    # systemd autostart
    res = enable_autostart(
        backend="systemd",
        platform="linux",
        home_dir=home,
        xdg_config_home=xdg_cfg,
        runner=runner,
        packaged=False,
        executable="/usr/bin/python3",
    )
    assert res["enabled"] is True
    assert res["backend"] == "systemd"
    unit_path = xdg_cfg / "systemd" / "user" / SYSTEMD_AUTOSTART_SERVICE
    assert unit_path.is_file()
    unit_text = unit_path.read_text(encoding="utf-8")
    assert "Type=oneshot" in unit_text
    assert "daemon start --all" in unit_text
    assert ["systemctl", "--user", "enable", SYSTEMD_AUTOSTART_SERVICE] in recorded

    st = get_autostart_status(platform="linux", home_dir=home, xdg_config_home=xdg_cfg)
    assert st["enabled"] is True
    assert st["backend"] == "systemd"

    disable_autostart(
        platform="linux", home_dir=home, xdg_config_home=xdg_cfg, runner=runner
    )
    assert not unit_path.exists()

    # XDG autostart fallback
    xdg_res = enable_autostart(
        backend="xdg",
        platform="linux",
        home_dir=home,
        xdg_config_home=xdg_cfg,
        runner=runner,
        packaged=True,
        executable="/opt/sortify/smart-autosorter",
    )
    assert xdg_res["backend"] == "xdg"
    desktop_path = xdg_cfg / "autostart" / XDG_AUTOSTART_DESKTOP
    assert desktop_path.is_file()
    desktop_text = desktop_path.read_text(encoding="utf-8")
    assert "[Desktop Entry]" in desktop_text
    assert "daemon start --all" in desktop_text

    st_xdg = get_autostart_status(
        platform="linux", home_dir=home, xdg_config_home=xdg_cfg
    )
    assert st_xdg["enabled"] is True
    assert st_xdg["backend"] == "xdg"

    disable_autostart(
        platform="linux", home_dir=home, xdg_config_home=xdg_cfg, runner=runner
    )
    assert not desktop_path.exists()

    # systemd schedule timer
    set_res = set_schedule(
        "weekly",
        time_str="05:30",
        day="fri",
        platform="linux",
        home_dir=home,
        xdg_config_home=xdg_cfg,
        runner=runner,
        packaged=False,
        executable="/usr/bin/python3",
    )
    assert set_res["enabled"] is True
    timer_path = xdg_cfg / "systemd" / "user" / SYSTEMD_SCHEDULE_TIMER
    svc_path = xdg_cfg / "systemd" / "user" / SYSTEMD_SCHEDULE_SERVICE
    assert timer_path.is_file()
    assert svc_path.is_file()
    assert "OnCalendar=Fri *-*-* 05:30:00" in timer_path.read_text(encoding="utf-8")
    assert "daemon run-all" in svc_path.read_text(encoding="utf-8")
    assert [
        "systemctl",
        "--user",
        "enable",
        "--now",
        SYSTEMD_SCHEDULE_TIMER,
    ] in recorded

    sched_st = get_schedule_status(
        platform="linux", home_dir=home, xdg_config_home=xdg_cfg
    )
    assert sched_st["enabled"] is True
    assert sched_st["interval"] == "weekly"
    assert sched_st["time"] == "05:30"
    assert sched_st["day"] == "fri"

    clear_schedule(
        platform="linux", home_dir=home, xdg_config_home=xdg_cfg, runner=runner
    )
    assert not timer_path.exists()
    assert not svc_path.exists()


def test_windows_task_scheduler_autostart_and_schedule(
    tmp_path: Path, isolated_app_dir: Path
) -> None:
    """Windows generates least-privilege Task Scheduler XML and invokes schtasks.exe."""
    _ = isolated_app_dir
    recorded: list[list[str]] = []
    runner = _ok_runner(recorded)
    home = tmp_path / "win_home"
    home.mkdir()

    res = enable_autostart(
        platform="win32",
        home_dir=home,
        runner=runner,
        packaged=True,
        executable="C:\\Sortify\\smart-autosorter.exe",
    )
    assert res["enabled"] is True
    assert res["backend"] == "task_scheduler"
    xml_path = Path(res["path"])
    assert xml_path.is_file()
    xml_text = xml_path.read_text(encoding="utf-16")
    root = ET.fromstring(xml_text)
    assert root.tag.endswith("Task")
    assert "<LogonTrigger>" in xml_text
    assert "<RunLevel>LeastPrivilege</RunLevel>" in xml_text
    assert "daemon start --all" in xml_text
    assert [
        "schtasks",
        "/Create",
        "/TN",
        WINDOWS_AUTOSTART_TASK,
        "/XML",
        str(xml_path),
        "/F",
    ] in recorded

    assert get_autostart_status(platform="win32", home_dir=home)["enabled"] is True
    disable_autostart(platform="win32", home_dir=home, runner=runner)
    assert not xml_path.exists()
    assert [
        "schtasks",
        "/Delete",
        "/TN",
        WINDOWS_AUTOSTART_TASK,
        "/F",
    ] in recorded

    sched_res = set_schedule(
        "daily",
        time_str="02:30",
        platform="win32",
        home_dir=home,
        runner=runner,
        packaged=False,
        executable="C:\\Python312\\python.exe",
    )
    assert sched_res["enabled"] is True
    sched_xml = Path(sched_res["path"])
    assert sched_xml.is_file()
    sched_text = sched_xml.read_text(encoding="utf-16")
    ET.fromstring(sched_text)
    assert "<ScheduleByDay>" in sched_text
    assert "<RunLevel>LeastPrivilege</RunLevel>" in sched_text
    assert "daemon run-all" in sched_text
    assert [
        "schtasks",
        "/Create",
        "/TN",
        WINDOWS_SCHEDULE_TASK,
        "/XML",
        str(sched_xml),
        "/F",
    ] in recorded

    sched_st = get_schedule_status(platform="win32", home_dir=home)
    assert sched_st["enabled"] is True
    assert sched_st["interval"] == "daily"
    assert sched_st["time"] == "02:30"

    clear_schedule(platform="win32", home_dir=home, runner=runner)
    assert not sched_xml.exists()


# ---------------------------------------------------------------------------
# Batch daemon core + CLI --all & run-all integration tests
# ---------------------------------------------------------------------------


def test_resolve_watch_directories_deduplicates(tmp_path: Path) -> None:
    """resolve_watch_directories normalizes and deduplicates WATCH_DIRECTORIES."""
    d1 = tmp_path / "one"
    d2 = tmp_path / "two"
    d1.mkdir()
    d2.mkdir()
    settings = AppSettings()
    settings.WATCH_DIRECTORIES = [str(d1), str(d2), str(d1)]
    resolved = resolve_watch_directories(settings)
    assert resolved == [str(d1.resolve()), str(d2.resolve())]


def test_cli_daemon_batch_all_lifecycle_idempotent(tmp_path: Path) -> None:
    """CLI start/pause/resume/stop --all manages multiple isolated watchers idempotently."""
    app_dir = tmp_path / "app_state"
    d1 = tmp_path / "watch_one"
    d2 = tmp_path / "watch_two"
    d1.mkdir()
    d2.mkdir()

    settings_file = tmp_path / "settings.json"
    settings_file.write_text(
        json.dumps(
            {
                "AI_CONSENT_GRANTED": False,
                "WATCH_DIRECTORIES": [str(d1), str(d2)],
            }
        ),
        encoding="utf-8",
    )

    try:
        # Start d1 individually first to verify start --all skips already running watcher
        single = _run_cli(
            [
                "daemon",
                "start",
                str(d1),
                "--settings-file",
                str(settings_file),
                "--json",
            ],
            cwd=tmp_path,
            app_dir=app_dir,
        )
        assert single.returncode == 0, single.stderr
        d1_pid = json.loads(single.stdout)["pid"]

        # Start all: d1 skipped, d2 started
        start_all = _run_cli(
            [
                "daemon",
                "start",
                "--all",
                "--settings-file",
                str(settings_file),
                "--json",
            ],
            cwd=tmp_path,
            app_dir=app_dir,
        )
        assert start_all.returncode == 0, start_all.stderr
        payload = json.loads(start_all.stdout)
        assert payload["status"] == "success"
        assert payload["succeeded"] == 1
        assert payload["skipped"] == 1
        assert payload["failed"] == 0
        by_dir = {item["base_dir"]: item for item in payload["results"]}
        assert by_dir[str(d1.resolve())]["status"] == "skipped"
        assert by_dir[str(d1.resolve())]["reason"] == "already_running"
        assert by_dir[str(d1.resolve())]["pid"] == d1_pid
        assert by_dir[str(d2.resolve())]["status"] == "started"

        # Pause all
        pause_all = _run_cli(
            [
                "daemon",
                "pause",
                "--all",
                "--settings-file",
                str(settings_file),
                "--json",
            ],
            cwd=tmp_path,
            app_dir=app_dir,
        )
        assert pause_all.returncode == 0, pause_all.stderr
        pause_payload = json.loads(pause_all.stdout)
        assert pause_payload["succeeded"] == 2
        assert pause_payload["failed"] == 0

        # Resume all
        resume_all = _run_cli(
            [
                "daemon",
                "resume",
                "--all",
                "--settings-file",
                str(settings_file),
                "--json",
            ],
            cwd=tmp_path,
            app_dir=app_dir,
        )
        assert resume_all.returncode == 0, resume_all.stderr
        resume_payload = json.loads(resume_all.stdout)
        assert resume_payload["succeeded"] == 2
        assert resume_payload["failed"] == 0

        # Stop all
        stop_all = _run_cli(
            [
                "daemon",
                "stop",
                "--all",
                "--settings-file",
                str(settings_file),
                "--json",
            ],
            cwd=tmp_path,
            app_dir=app_dir,
        )
        assert stop_all.returncode == 0, stop_all.stderr
        stop_payload = json.loads(stop_all.stdout)
        assert stop_payload["succeeded"] == 2
        assert stop_payload["failed"] == 0
    finally:
        # Ensure no leaked daemon subprocesses remain if assertions fail
        _run_cli(
            ["daemon", "stop", "--all", "--settings-file", str(settings_file)],
            cwd=tmp_path,
            app_dir=app_dir,
        )
        assert not (
            (info := read_pid_file(str(d1)))
            and isinstance(info.get("pid"), int)
            and is_process_alive(info["pid"])
        )


def test_cli_daemon_all_flag_validation_and_os_commands(tmp_path: Path) -> None:
    """CLI rejects conflicting --all flags and runs autostart/schedule subcommands cleanly."""
    app_dir = tmp_path / "app_state"
    d1 = tmp_path / "folder"
    d1.mkdir()
    xdg_cfg = tmp_path / "xdg_config"
    xdg_cfg.mkdir()

    conflict = _run_cli(
        ["daemon", "start", "--all", str(d1), "--json"],
        cwd=tmp_path,
        app_dir=app_dir,
    )
    assert conflict.returncode == 2
    assert "Cannot combine '--all'" in conflict.stdout + conflict.stderr

    fg_conflict = _run_cli(
        ["daemon", "start", "--all", "--foreground", "--json"],
        cwd=tmp_path,
        app_dir=app_dir,
    )
    assert fg_conflict.returncode == 2
    assert "--foreground" in fg_conflict.stdout + fg_conflict.stderr

    # Test CLI autostart (using XDG backend on Linux to avoid touching host systemd)
    env_override = {"XDG_CONFIG_HOME": str(xdg_cfg), "HOME": str(tmp_path)}
    en = _run_cli(
        ["daemon", "autostart", "enable", "--backend", "xdg", "--json"],
        cwd=tmp_path,
        app_dir=app_dir,
        extra_env=env_override,
    )
    assert en.returncode == 0, en.stderr
    assert json.loads(en.stdout)["enabled"] is True

    st = _run_cli(
        ["daemon", "autostart", "status", "--json"],
        cwd=tmp_path,
        app_dir=app_dir,
        extra_env=env_override,
    )
    assert st.returncode == 0, st.stderr
    assert json.loads(st.stdout)["enabled"] is True

    dis = _run_cli(
        ["daemon", "autostart", "disable", "--json"],
        cwd=tmp_path,
        app_dir=app_dir,
        extra_env=env_override,
    )
    assert dis.returncode == 0, dis.stderr
    assert json.loads(dis.stdout)["enabled"] is False


def test_daemon_run_all_honors_folder_lock_and_scoped_settings(
    tmp_path: Path, isolated_app_dir: Path
) -> None:
    """run_all_watch_directories honors FolderLock and per-folder scoped keyword rules."""
    _ = isolated_app_dir
    d_locked = tmp_path / "locked_dir"
    d_active = tmp_path / "active_dir"
    d_locked.mkdir()
    d_active.mkdir()

    (d_locked / "invoice_locked.txt").write_text("locked invoice", encoding="utf-8")
    (d_active / "invoice_2026.txt").write_text("active invoice", encoding="utf-8")

    settings = AppSettings()
    settings._settings_model.AI_CONSENT_GRANTED = False
    settings._settings_model.WATCH_DIRECTORIES = [str(d_locked), str(d_active)]
    settings._settings_model.KEYWORD_RULES = {}
    settings._settings_model.FOLDER_RULE_SCOPES = {
        str(d_active.resolve()): {
            "KEYWORD_RULES": {"invoice": "ScopedInvoices"},
        }
    }

    with FolderLock(str(d_locked), timeout=0.0):
        result = run_all_watch_directories(settings, lock_timeout=0.0)

    assert result["action"] == "run-all"
    assert result["total"] == 2
    assert result["succeeded"] == 1
    assert result["skipped"] == 1
    assert result["failed"] == 0

    by_dir = {item["base_dir"]: item for item in result["results"]}
    assert by_dir[str(d_locked.resolve())]["status"] == "skipped"
    assert by_dir[str(d_locked.resolve())]["reason"] == "folder_locked"
    assert (d_locked / "invoice_locked.txt").exists()

    assert by_dir[str(d_active.resolve())]["status"] == "ok"
    assert by_dir[str(d_active.resolve())]["moved_count"] >= 1
    assert (d_active / "ScopedInvoices" / "invoice_2026.txt").exists()


# ---------------------------------------------------------------------------
# TUI DaemonWatchManagerModal batch controls, automation & 80-col layout tests
# ---------------------------------------------------------------------------


async def _wait_idle(pilot: Any, modal: DaemonWatchManagerModal) -> None:
    for _ in range(40):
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


def test_tui_modal_batch_actions_automation_and_start_on_add(
    tmp_path: Path, isolated_app_dir: Path
) -> None:
    """DaemonWatchManagerModal supports batch controls, autostart/schedule, and Start watcher now."""
    _ = isolated_app_dir
    d1 = tmp_path / "tui_one"
    d2 = tmp_path / "tui_two"
    d3 = tmp_path / "tui_three"
    for d in (d1, d2, d3):
        d.mkdir()

    settings = AppSettings()
    settings._settings_model.AI_CONSENT_GRANTED = False
    settings._settings_model.WATCH_DIRECTORIES = [str(d1), str(d2)]

    auto_state = {"enabled": False}
    sched_state: dict[str, Any] = {"enabled": False, "interval": None}
    batch_calls: list[str] = []
    spawn_calls: list[str] = []

    def _fake_start_all(_settings: Any, **_kw: Any) -> dict[str, Any]:
        batch_calls.append("start_all")
        return {
            "action": "start",
            "status": "ok",
            "total": 2,
            "succeeded": 2,
            "skipped": 0,
            "failed": 0,
            "results": [],
        }

    def _fake_control_all(
        action: str, _settings: Any = None, **_kw: Any
    ) -> dict[str, Any]:
        batch_calls.append(f"{action}_all")
        return {
            "action": action,
            "status": "ok",
            "total": 2,
            "succeeded": 2,
            "skipped": 0,
            "failed": 0,
            "results": [],
        }

    def _fake_spawn(
        target_dir: str, _settings: Any = None, **_kw: Any
    ) -> dict[str, Any]:
        spawn_calls.append(target_dir)
        return {"status": "started", "pid": 42424, "base_dir": target_dir}

    def _fake_enable_auto(_settings: Any = None, **_kw: Any) -> dict[str, Any]:
        auto_state["enabled"] = True
        return {"enabled": True, "backend": "systemd"}

    def _fake_disable_auto(**_kw: Any) -> dict[str, Any]:
        auto_state["enabled"] = False
        return {"enabled": False, "backend": "systemd"}

    def _fake_get_auto(**_kw: Any) -> dict[str, Any]:
        return {"enabled": auto_state["enabled"], "backend": "systemd"}

    def _fake_set_sched(
        interval: str, _settings: Any = None, **_kw: Any
    ) -> dict[str, Any]:
        sched_state["enabled"] = True
        sched_state["interval"] = interval
        return {"enabled": True, "interval": interval, "backend": "systemd"}

    def _fake_clear_sched(**_kw: Any) -> dict[str, Any]:
        sched_state["enabled"] = False
        sched_state["interval"] = None
        return {"enabled": False, "interval": None, "backend": "systemd"}

    def _fake_get_sched(**_kw: Any) -> dict[str, Any]:
        return dict(sched_state)

    async def _run() -> None:
        with (
            patch("app.core.daemon.start_all_daemons", side_effect=_fake_start_all),
            patch("app.core.daemon.control_all_daemons", side_effect=_fake_control_all),
            patch("app.core.daemon.spawn_detached_daemon", side_effect=_fake_spawn),
            patch(
                "app.core.os_scheduler.enable_autostart", side_effect=_fake_enable_auto
            ),
            patch(
                "app.core.os_scheduler.disable_autostart",
                side_effect=_fake_disable_auto,
            ),
            patch(
                "app.core.os_scheduler.get_autostart_status", side_effect=_fake_get_auto
            ),
            patch("app.core.os_scheduler.set_schedule", side_effect=_fake_set_sched),
            patch(
                "app.core.os_scheduler.clear_schedule", side_effect=_fake_clear_sched
            ),
            patch(
                "app.core.os_scheduler.get_schedule_status", side_effect=_fake_get_sched
            ),
        ):
            app = AutoSorterTUI(settings=settings, base_dir=str(d1), skip_wizard=True)
            async with app.run_test(size=(80, 24)) as pilot:
                modal = DaemonWatchManagerModal(settings=settings, current_dir=str(d1))
                app.push_screen(modal)
                await pilot.pause()
                await _wait_idle(pilot, modal)

                # Verify compact 80x24 layout and new widgets exist
                assert modal.has_class("compact")
                assert modal.region.width <= 80
                assert modal.query_one("#btn-daemon-start-all", Button) is not None
                assert modal.query_one("#btn-daemon-pause-all", Button) is not None
                assert modal.query_one("#btn-daemon-resume-all", Button) is not None
                assert modal.query_one("#btn-daemon-stop-all", Button) is not None

                # Trigger Start All
                await modal.action_start_all()
                await _wait_idle(pilot, modal)
                assert "start_all" in batch_calls

                # Trigger Pause All, Resume All, Stop All
                await modal.action_pause_all()
                await _wait_idle(pilot, modal)
                await modal.action_resume_all()
                await _wait_idle(pilot, modal)
                await modal.action_stop_all()
                await _wait_idle(pilot, modal)
                assert batch_calls == [
                    "start_all",
                    "pause_all",
                    "resume_all",
                    "stop_all",
                ]

                # Toggle OS login autostart
                chk_auto = modal.query_one("#chk-daemon-autostart", Checkbox)
                chk_auto.value = True
                await pilot.pause(0.1)
                await _wait_idle(pilot, modal)
                assert auto_state["enabled"] is True

                # Select daily schedule
                sel_sched = modal.query_one("#select-daemon-schedule", Select)
                sel_sched.value = "daily"
                await pilot.pause(0.1)
                await _wait_idle(pilot, modal)
                assert sched_state["enabled"] is True
                assert sched_state["interval"] == "daily"

                # Add folder with "Start watcher now" checked
                modal.query_one("#input-watch-dir", Input).value = str(d3)
                modal.query_one("#chk-start-on-add", Checkbox).value = True
                await modal.action_add_folder()
                await _wait_idle(pilot, modal)
                assert str(d3.resolve()) in spawn_calls
                assert str(d3.resolve()) in [
                    str(Path(p).resolve()) for p in modal._watch_dirs
                ]

    asyncio.run(_run())


def test_start_and_control_all_empty_watch_dirs(isolated_app_dir: Path) -> None:
    """start_all_daemons and control_all_daemons are idempotent when empty."""
    _ = isolated_app_dir
    settings = AppSettings()
    settings._settings_model.WATCH_DIRECTORIES = []
    assert list_active_daemons(prune_stale=True) == []

    start_res = start_all_daemons(settings)
    assert start_res["status"] == "success"
    assert start_res["total"] == 0

    stop_res = control_all_daemons("stop", settings)
    assert stop_res["status"] == "success"
    assert stop_res["total"] == 0


def test_os_scheduler_registered_flag_reflects_warnings(
    tmp_path: Path, isolated_app_dir: Path
) -> None:
    """enable_autostart and set_schedule roll back newly written files and report failed on registration errors."""
    _ = isolated_app_dir

    def _ok(_cmd: list[str]) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(_cmd, 0, stdout="", stderr="")

    def _fail(cmd: list[str]) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(
            cmd, 1, stdout="", stderr="Failed to connect to bus"
        )

    for plat in ("darwin", "win32", "linux"):
        home = tmp_path / f"sched_home_{plat}"
        xdg_cfg = home / ".config"
        home.mkdir()

        # First-time autostart failure removes newly written definition file
        fail_auto = enable_autostart(
            platform=plat,
            backend="systemd" if plat == "linux" else "auto",
            home_dir=home,
            xdg_config_home=xdg_cfg,
            runner=_fail,
            packaged=True,
            executable="/usr/local/bin/smart-autosorter",
        )
        assert fail_auto["status"] == "failed"
        assert fail_auto["enabled"] is False
        assert fail_auto["registered"] is False
        assert fail_auto["warnings"]
        assert not Path(fail_auto["path"]).exists()
        assert (
            get_autostart_status(platform=plat, home_dir=home, xdg_config_home=xdg_cfg)[
                "enabled"
            ]
            is False
        )

        # First-time schedule failure removes newly written definition file(s)
        fail_sched = set_schedule(
            "daily",
            platform=plat,
            home_dir=home,
            xdg_config_home=xdg_cfg,
            runner=_fail,
            packaged=True,
            executable="/usr/local/bin/smart-autosorter",
        )
        assert fail_sched["status"] == "failed"
        assert fail_sched["enabled"] is False
        assert fail_sched["registered"] is False
        assert fail_sched["warnings"]
        assert not Path(fail_sched["path"]).exists()
        if "service_path" in fail_sched:
            assert not Path(fail_sched["service_path"]).exists()
        assert (
            get_schedule_status(platform=plat, home_dir=home, xdg_config_home=xdg_cfg)[
                "enabled"
            ]
            is False
        )

        # Successful registration succeeds with registered=True and enabled=True
        ok_auto = enable_autostart(
            platform=plat,
            backend="systemd" if plat == "linux" else "auto",
            home_dir=home,
            xdg_config_home=xdg_cfg,
            runner=_ok,
            packaged=True,
            executable="/usr/local/bin/smart-autosorter",
        )
        assert ok_auto["status"] == "enabled"
        assert ok_auto["enabled"] is True
        assert ok_auto["warnings"] == []
        assert ok_auto["registered"] is True
        assert Path(ok_auto["path"]).is_file()

        ok_sched = set_schedule(
            "daily",
            platform=plat,
            home_dir=home,
            xdg_config_home=xdg_cfg,
            runner=_ok,
            packaged=True,
            executable="/usr/local/bin/smart-autosorter",
        )
        assert ok_sched["status"] == "scheduled"
        assert ok_sched["enabled"] is True
        assert ok_sched["warnings"] == []
        assert ok_sched["registered"] is True
        assert Path(ok_sched["path"]).is_file()

    # Linux XDG backend has no external registration command -> enabled=True, registered=True
    xdg_home = tmp_path / "xdg_home"
    xdg_cfg = xdg_home / ".config"
    xdg_home.mkdir()
    xdg_res = enable_autostart(
        platform="linux",
        backend="xdg",
        home_dir=xdg_home,
        xdg_config_home=xdg_cfg,
        runner=_fail,
        packaged=True,
        executable="/usr/local/bin/smart-autosorter",
    )
    assert xdg_res["status"] == "enabled"
    assert xdg_res["backend"] == "xdg"
    assert xdg_res["enabled"] is True
    assert xdg_res["warnings"] == []
    assert xdg_res["registered"] is True
    assert Path(xdg_res["path"]).is_file()


def test_os_scheduler_restores_prior_files_and_reloads_on_failure(
    tmp_path: Path, isolated_app_dir: Path
) -> None:
    """Overwriting an existing autostart or schedule restores prior files and reloads prior schedule on failure."""
    _ = isolated_app_dir

    def _ok(cmd: list[str]) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    for plat in ("darwin", "win32", "linux"):
        home = tmp_path / f"restore_home_{plat}"
        xdg_cfg = home / ".config"
        home.mkdir()

        # 1. Existing autostart entry is restored on failed overwrite
        prior_auto = enable_autostart(
            platform=plat,
            backend="systemd" if plat == "linux" else "auto",
            home_dir=home,
            xdg_config_home=xdg_cfg,
            runner=_ok,
            packaged=True,
            executable="/usr/local/bin/sortify-v1",
        )
        auto_path = Path(prior_auto["path"])
        prior_auto_bytes = auto_path.read_bytes()

        def _always_fail(cmd: list[str]) -> subprocess.CompletedProcess[str]:
            return subprocess.CompletedProcess(
                cmd, 1, stdout="", stderr="scheduler rejected update"
            )

        failed_auto = enable_autostart(
            platform=plat,
            backend="systemd" if plat == "linux" else "auto",
            home_dir=home,
            xdg_config_home=xdg_cfg,
            runner=_always_fail,
            packaged=True,
            executable="/usr/local/bin/sortify-v2",
        )
        assert failed_auto["status"] == "failed"
        assert failed_auto["enabled"] is False
        assert failed_auto["registered"] is False
        assert failed_auto["warnings"]
        assert auto_path.read_bytes() == prior_auto_bytes

        # 2. Existing daily schedule is restored and reloaded when weekly update fails
        prior_sched = set_schedule(
            "daily",
            time_str="02:00",
            platform=plat,
            home_dir=home,
            xdg_config_home=xdg_cfg,
            runner=_ok,
            packaged=True,
            executable="/usr/local/bin/sortify-v1",
        )
        sched_path = Path(prior_sched["path"])
        prior_sched_bytes = sched_path.read_bytes()
        prior_svc_path = (
            Path(prior_sched["service_path"]) if "service_path" in prior_sched else None
        )
        prior_svc_bytes = prior_svc_path.read_bytes() if prior_svc_path else None

        recorded_cmds: list[list[str]] = []
        fail_first_register = {"failed_once": False}

        def _fail_new_then_reload(cmd: list[str]) -> subprocess.CompletedProcess[str]:
            recorded_cmds.append(list(cmd))
            is_register = (
                (plat == "darwin" and cmd[:2] == ["launchctl", "load"])
                or (plat == "win32" and cmd[:2] == ["schtasks", "/Create"])
                or (plat == "linux" and "enable" in cmd)
            )
            if is_register and not fail_first_register["failed_once"]:
                fail_first_register["failed_once"] = True
                return subprocess.CompletedProcess(
                    cmd, 1, stdout="", stderr="rejected weekly schedule"
                )
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        failed_sched = set_schedule(
            "weekly",
            time_str="05:30",
            day="fri",
            platform=plat,
            home_dir=home,
            xdg_config_home=xdg_cfg,
            runner=_fail_new_then_reload,
            packaged=True,
            executable="/usr/local/bin/sortify-v2",
        )
        assert failed_sched["status"] == "failed"
        assert failed_sched["registered"] is False
        assert failed_sched["enabled"] is True
        assert failed_sched["warnings"]
        assert sched_path.read_bytes() == prior_sched_bytes
        if prior_svc_path is not None:
            assert prior_svc_path.read_bytes() == prior_svc_bytes

        # Prior registration reload was attempted after restoring files
        if plat == "darwin":
            load_cmds = [c for c in recorded_cmds if c[:2] == ["launchctl", "load"]]
            assert len(load_cmds) == 2
        elif plat == "win32":
            create_cmds = [c for c in recorded_cmds if c[:2] == ["schtasks", "/Create"]]
            assert len(create_cmds) == 2
        else:
            enable_cmds = [c for c in recorded_cmds if "enable" in c]
            assert len(enable_cmds) == 2

        status = get_schedule_status(
            platform=plat, home_dir=home, xdg_config_home=xdg_cfg
        )
        assert status["enabled"] is True
        assert status["interval"] == "daily"
        assert status["time"] == "02:00"


def test_cli_daemon_autostart_and_schedule_failure_exit_codes_and_output(
    capsys: pytest.CaptureFixture[str], isolated_app_dir: Path
) -> None:
    """CLI exits with code 1 on OS registration failure, omits stdout confirmation in text mode, and emits registered=false in JSON mode."""
    import argparse

    from app.main import handle_daemon_command

    _ = isolated_app_dir
    settings = AppSettings()

    failed_auto_res = {
        "status": "failed",
        "enabled": False,
        "registered": False,
        "platform": "linux",
        "backend": "systemd",
        "path": "/tmp/sortify-autostart.service",
        "command": ["smart-autosorter", "daemon", "start", "--all"],
        "warnings": ["systemctl notice: Failed to connect to bus"],
    }
    failed_sched_res = {
        "status": "failed",
        "enabled": False,
        "registered": False,
        "interval": "daily",
        "time": "02:00",
        "day": "sun",
        "platform": "linux",
        "backend": "systemd",
        "path": "/tmp/sortify-schedule.timer",
        "command": ["smart-autosorter", "daemon", "run-all"],
        "warnings": ["systemctl notice: Failed to connect to bus"],
    }

    with (
        patch("app.core.os_scheduler.enable_autostart", return_value=failed_auto_res),
        patch("app.core.os_scheduler.set_schedule", return_value=failed_sched_res),
    ):
        # 1. autostart enable (text mode) -> exit 1, empty stdout, failure on stderr
        args_auto_text = argparse.Namespace(
            action="autostart",
            directory="enable",
            value=None,
            target=None,
            all=False,
            json=False,
            backend="systemd",
            settings_file=None,
        )
        with pytest.raises(SystemExit) as exc_info:
            handle_daemon_command(args_auto_text, settings)
        assert exc_info.value.code == 1
        captured = capsys.readouterr()
        assert captured.out == ""
        assert "Failed to enable" in captured.err
        assert "Failed to connect to bus" in captured.err

        # 2. autostart enable (--json mode) -> exit 1, JSON with enabled=false, registered=false
        args_auto_json = argparse.Namespace(**vars(args_auto_text))
        args_auto_json.json = True
        with pytest.raises(SystemExit) as exc_info:
            handle_daemon_command(args_auto_json, settings)
        assert exc_info.value.code == 1
        captured = capsys.readouterr()
        payload = json.loads(captured.out)
        assert payload["status"] == "failed"
        assert payload["enabled"] is False
        assert payload["registered"] is False

        # 3. schedule set (text mode) -> exit 1, empty stdout, failure on stderr
        args_sched_text = argparse.Namespace(
            action="schedule",
            directory="set",
            value="daily",
            target=None,
            all=False,
            json=False,
            time="02:00",
            day="sun",
            settings_file=None,
        )
        with pytest.raises(SystemExit) as exc_info:
            handle_daemon_command(args_sched_text, settings)
        assert exc_info.value.code == 1
        captured = capsys.readouterr()
        assert captured.out == ""
        assert "Failed to schedule" in captured.err
        assert "Failed to connect to bus" in captured.err

        # 4. schedule set (--json mode) -> exit 1, JSON with enabled=false, registered=false
        args_sched_json = argparse.Namespace(**vars(args_sched_text))
        args_sched_json.json = True
        with pytest.raises(SystemExit) as exc_info:
            handle_daemon_command(args_sched_json, settings)
        assert exc_info.value.code == 1
        captured = capsys.readouterr()
        payload = json.loads(captured.out)
        assert payload["status"] == "failed"
        assert payload["enabled"] is False
        assert payload["registered"] is False


def test_tui_modal_warning_banner_on_scheduler_warnings_and_empty_watch_list(
    tmp_path: Path, isolated_app_dir: Path
) -> None:
    """DaemonWatchManagerModal reverts failed controls and shows amber #lbl-daemon-warning on scheduler failures or empty watch list."""
    _ = isolated_app_dir
    d1 = tmp_path / "watched_one"
    d1.mkdir()

    def _fake_get_auto(**_kw: Any) -> dict[str, Any]:
        return {"enabled": False, "backend": "systemd"}

    def _fake_get_sched(**_kw: Any) -> dict[str, Any]:
        return {"enabled": False, "interval": None, "backend": "systemd"}

    def _warn_enable_auto(_settings: Any = None, **_kw: Any) -> dict[str, Any]:
        return {
            "status": "failed",
            "enabled": False,
            "registered": False,
            "backend": "systemd",
            "warnings": ["systemctl notice: Failed to connect to bus"],
        }

    def _warn_set_sched(
        interval: str, _settings: Any = None, **_kw: Any
    ) -> dict[str, Any]:
        return {
            "status": "failed",
            "enabled": False,
            "registered": False,
            "interval": interval,
            "backend": "systemd",
            "warnings": ["systemctl notice: Failed to connect to bus"],
        }

    def _ok_enable_auto(_settings: Any = None, **_kw: Any) -> dict[str, Any]:
        return {
            "status": "enabled",
            "enabled": True,
            "registered": True,
            "backend": "systemd",
            "warnings": [],
        }

    def _ok_set_sched(
        interval: str, _settings: Any = None, **_kw: Any
    ) -> dict[str, Any]:
        return {
            "status": "scheduled",
            "enabled": True,
            "registered": True,
            "interval": interval,
            "backend": "systemd",
            "warnings": [],
        }

    async def _run_warnings_with_folders() -> None:
        settings = AppSettings()
        settings._settings_model.AI_CONSENT_GRANTED = False
        settings._settings_model.WATCH_DIRECTORIES = [str(d1)]

        with (
            patch(
                "app.core.os_scheduler.enable_autostart", side_effect=_warn_enable_auto
            ),
            patch("app.core.os_scheduler.set_schedule", side_effect=_warn_set_sched),
            patch(
                "app.core.os_scheduler.get_autostart_status", side_effect=_fake_get_auto
            ),
            patch(
                "app.core.os_scheduler.get_schedule_status", side_effect=_fake_get_sched
            ),
        ):
            app = AutoSorterTUI(settings=settings, base_dir=str(d1), skip_wizard=True)
            async with app.run_test(size=(80, 24)) as pilot:
                modal = DaemonWatchManagerModal(settings=settings, current_dir=str(d1))
                app.push_screen(modal)
                await pilot.pause()
                await _wait_idle(pilot, modal)

                # Toggle autostart -> reverts checkbox & _applied_autostart, warning banner visible
                chk = modal.query_one("#chk-daemon-autostart", Checkbox)
                chk.value = True
                await pilot.pause(0.1)
                await _wait_idle(pilot, modal)

                warn_lbl = modal.query_one("#lbl-daemon-warning", Static)
                status_lbl = modal.query_one("#lbl-daemon-status", Static)
                assert chk.value is False
                assert modal._applied_autostart is False
                assert not warn_lbl.has_class("hidden")
                assert status_lbl.has_class("hidden")
                assert "Failed to connect to bus" in str(warn_lbl.render())

                # Select schedule -> reverts selector & _applied_schedule, warning banner visible
                sel = modal.query_one("#select-daemon-schedule", Select)
                sel.value = "daily"
                await pilot.pause(0.1)
                await _wait_idle(pilot, modal)

                assert sel.value == "off"
                assert modal._applied_schedule == "off"
                assert not warn_lbl.has_class("hidden")
                assert status_lbl.has_class("hidden")
                assert "Failed to connect to bus" in str(warn_lbl.render())
                assert modal.has_class("compact")
                assert modal.region.width <= 80

                # _sync_automation_controls keeps controls reverted
                await modal._sync_automation_controls()
                await pilot.pause()
                assert chk.value is False
                assert modal._applied_autostart is False
                assert sel.value == "off"
                assert modal._applied_schedule == "off"

                # Resize to narrow 58x24 viewport -> warning banner stays visible and modal fits
                await pilot.resize_terminal(58, 24)
                await pilot.pause()
                assert modal.has_class("narrow")
                assert modal.region.width <= 58
                assert not warn_lbl.has_class("hidden")

    async def _run_empty_watch_list() -> None:
        settings = AppSettings()
        settings._settings_model.AI_CONSENT_GRANTED = False
        settings._settings_model.WATCH_DIRECTORIES = []

        with (
            patch(
                "app.core.os_scheduler.enable_autostart", side_effect=_ok_enable_auto
            ),
            patch("app.core.os_scheduler.set_schedule", side_effect=_ok_set_sched),
            patch(
                "app.core.os_scheduler.get_autostart_status", side_effect=_fake_get_auto
            ),
            patch(
                "app.core.os_scheduler.get_schedule_status", side_effect=_fake_get_sched
            ),
        ):
            app = AutoSorterTUI(settings=settings, base_dir=str(d1), skip_wizard=True)
            async with app.run_test(size=(80, 24)) as pilot:
                modal = DaemonWatchManagerModal(settings=settings, current_dir=str(d1))
                app.push_screen(modal)
                await pilot.pause()
                await _wait_idle(pilot, modal)
                assert modal._watch_dirs == []

                # Enabling autostart with empty watch list surfaces inline warning
                modal.query_one("#chk-daemon-autostart", Checkbox).value = True
                await pilot.pause(0.1)
                await _wait_idle(pilot, modal)

                warn_lbl = modal.query_one("#lbl-daemon-warning", Static)
                status_lbl = modal.query_one("#lbl-daemon-status", Static)
                assert not warn_lbl.has_class("hidden")
                assert status_lbl.has_class("hidden")
                warn_text = str(warn_lbl.render())
                assert "daemon start --all" in warn_text
                assert "daemon run-all" in warn_text

                # Selecting schedule with empty watch list also surfaces inline warning
                modal.query_one("#select-daemon-schedule", Select).value = "hourly"
                await pilot.pause(0.1)
                await _wait_idle(pilot, modal)

                assert not warn_lbl.has_class("hidden")
                assert status_lbl.has_class("hidden")
                sched_warn_text = str(warn_lbl.render())
                assert "daemon start --all" in sched_warn_text
                assert "daemon run-all" in sched_warn_text

    asyncio.run(_run_warnings_with_folders())
    asyncio.run(_run_empty_watch_list())


def test_tui_modal_rollback_stays_consistent_after_refresh_and_reopen(
    tmp_path: Path, isolated_app_dir: Path
) -> None:
    """Real file-backed rollback keeps DaemonWatchManagerModal consistent across refresh and reopen."""
    _ = isolated_app_dir
    d1 = tmp_path / "watched_dir"
    home = tmp_path / "tui_home"
    xdg_cfg = home / ".config"
    d1.mkdir()
    home.mkdir()

    def _ok(cmd: list[str]) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    def _fail(cmd: list[str]) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(
            cmd, 1, stdout="", stderr="systemctl unavailable"
        )

    # Seed an active daily schedule on disk before opening the modal
    seed = set_schedule(
        "daily",
        platform="linux",
        home_dir=home,
        xdg_config_home=xdg_cfg,
        runner=_ok,
        packaged=True,
        executable="/usr/local/bin/smart-autosorter",
    )
    assert seed["enabled"] is True
    assert seed["registered"] is True

    def _bound_enable(settings: Any = None, **_kw: Any) -> dict[str, Any]:
        return enable_autostart(
            settings,
            backend="systemd",
            platform="linux",
            home_dir=home,
            xdg_config_home=xdg_cfg,
            runner=_fail,
            packaged=True,
            executable="/usr/local/bin/smart-autosorter",
        )

    def _bound_set(interval: str, settings: Any = None, **_kw: Any) -> dict[str, Any]:
        return set_schedule(
            interval,
            settings,
            platform="linux",
            home_dir=home,
            xdg_config_home=xdg_cfg,
            runner=_fail,
            packaged=True,
            executable="/usr/local/bin/smart-autosorter",
        )

    def _bound_get_auto(**_kw: Any) -> dict[str, Any]:
        return get_autostart_status(
            platform="linux", home_dir=home, xdg_config_home=xdg_cfg
        )

    def _bound_get_sched(**_kw: Any) -> dict[str, Any]:
        return get_schedule_status(
            platform="linux", home_dir=home, xdg_config_home=xdg_cfg
        )

    async def _run() -> None:
        settings = AppSettings()
        settings._settings_model.AI_CONSENT_GRANTED = False
        settings._settings_model.WATCH_DIRECTORIES = [str(d1)]

        with (
            patch("app.core.os_scheduler.enable_autostart", side_effect=_bound_enable),
            patch("app.core.os_scheduler.set_schedule", side_effect=_bound_set),
            patch(
                "app.core.os_scheduler.get_autostart_status",
                side_effect=_bound_get_auto,
            ),
            patch(
                "app.core.os_scheduler.get_schedule_status",
                side_effect=_bound_get_sched,
            ),
        ):
            app = AutoSorterTUI(settings=settings, base_dir=str(d1), skip_wizard=True)
            async with app.run_test(size=(80, 24)) as pilot:
                modal = DaemonWatchManagerModal(settings=settings, current_dir=str(d1))
                app.push_screen(modal)
                await pilot.pause()
                await _wait_idle(pilot, modal)

                chk = modal.query_one("#chk-daemon-autostart", Checkbox)
                sel = modal.query_one("#select-daemon-schedule", Select)
                warn_lbl = modal.query_one("#lbl-daemon-warning", Static)
                assert chk.value is False
                assert sel.value == "daily"

                # Failed autostart enable reverts to False and removes unit file
                chk.value = True
                await pilot.pause(0.1)
                await _wait_idle(pilot, modal)
                assert chk.value is False
                assert modal._applied_autostart is False
                assert not warn_lbl.has_class("hidden")
                assert "systemctl unavailable" in str(warn_lbl.render())
                assert not (
                    xdg_cfg / "systemd" / "user" / SYSTEMD_AUTOSTART_SERVICE
                ).exists()

                # Failed schedule change (daily -> weekly) reverts to daily and restores files
                sel.value = "weekly"
                await pilot.pause(0.1)
                await _wait_idle(pilot, modal)
                assert sel.value == "daily"
                assert modal._applied_schedule == "daily"
                assert not warn_lbl.has_class("hidden")
                assert "systemctl unavailable" in str(warn_lbl.render())

                # Refresh keeps controls consistent with clean disk state
                await modal._sync_automation_controls()
                await pilot.pause()
                assert chk.value is False
                assert sel.value == "daily"

                # Reopen modal -> clean disk state shows autostart False and schedule daily
                modal.action_cancel()
                await pilot.pause()
                modal2 = DaemonWatchManagerModal(settings=settings, current_dir=str(d1))
                app.push_screen(modal2)
                await pilot.pause()
                await _wait_idle(pilot, modal2)
                assert (
                    modal2.query_one("#chk-daemon-autostart", Checkbox).value is False
                )
                assert (
                    modal2.query_one("#select-daemon-schedule", Select).value == "daily"
                )

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# Concurrent batch spawn and single-loop IPC fan-out unit & regression tests
# ---------------------------------------------------------------------------


def test_start_all_daemons_concurrent_mixed_outcomes_order_and_stderr_cleanup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """start_all_daemons validates up front, spawns concurrently, preserves order, and unlinks stderr files."""
    import time
    from types import SimpleNamespace

    d_running = tmp_path / "01_running"
    d_invalid = tmp_path / "02_missing_dir"
    d_premature = tmp_path / "03_premature"
    d_ok_a = tmp_path / "04_ok_a"
    d_ok_b = tmp_path / "05_ok_b"
    for folder in (d_running, d_premature, d_ok_a, d_ok_b):
        folder.mkdir()

    resolved_running = str(d_running.resolve())
    resolved_premature = str(d_premature.resolve())
    resolved_ok_a = str(d_ok_a.resolve())
    resolved_ok_b = str(d_ok_b.resolve())

    stderr_paths: list[str] = []
    launched_targets: list[str] = []
    ready_at: dict[str, float] = {}

    class _FakeProc:
        def __init__(self, target: str, exit_code: int | None) -> None:
            self.target = target
            self._exit_code = exit_code

        def poll(self) -> int | None:
            return self._exit_code

        def terminate(self) -> None:
            return None

        def wait(self, timeout: float = 1.0) -> int:
            _ = timeout
            return 0

    def _fake_popen(cmd: list[str], **kwargs: Any) -> _FakeProc:
        stderr_handle = kwargs["stderr"]
        stderr_paths.append(str(stderr_handle.name))
        target = cmd[cmd.index("--foreground") + 1]
        launched_targets.append(target)
        if target == resolved_premature:
            stderr_handle.write(b"fatal: bad daemon option\n")
            stderr_handle.flush()
            return _FakeProc(target, exit_code=2)
        ready_at[target] = time.monotonic() + 0.08
        return _FakeProc(target, exit_code=None)

    def _fake_read_pid_file(folder: str) -> dict[str, Any] | None:
        if folder == resolved_running:
            return {"pid": 70001, "socket_path": "/tmp/running.sock"}
        ts = ready_at.get(folder)
        if ts is not None and time.monotonic() >= ts:
            return {
                "pid": 70002 if folder == resolved_ok_a else 70003,
                "socket_path": f"/tmp/{Path(folder).name}.sock",
            }
        return None

    monkeypatch.setattr("subprocess.Popen", _fake_popen)
    monkeypatch.setattr("app.core.ipc.read_pid_file", _fake_read_pid_file)
    monkeypatch.setattr("app.core.ipc.is_process_alive", lambda _pid: True)

    settings = SimpleNamespace(
        WATCH_DIRECTORIES=[
            str(d_running),
            str(d_invalid),
            str(d_premature),
            str(d_ok_a),
            str(d_ok_b),
        ],
        PROTECTED_PATHS=[],
        filepath=None,
    )

    res = start_all_daemons(settings, startup_timeout=3.0)

    assert res["action"] == "start"
    assert res["status"] == "partial_success"
    assert res["total"] == 5
    assert res["succeeded"] == 2
    assert res["skipped"] == 1
    assert res["failed"] == 2
    assert launched_targets == [resolved_premature, resolved_ok_a, resolved_ok_b]

    items = res["results"]
    assert [item["status"] for item in items] == [
        "skipped",
        "failed",
        "failed",
        "started",
        "started",
    ]
    assert items[0]["base_dir"] == resolved_running
    assert items[0]["reason"] == "already_running"
    assert items[1]["base_dir"] == str(d_invalid.resolve())
    assert items[2]["base_dir"] == resolved_premature
    assert "exited prematurely (exit code 2)" in items[2]["error"]
    assert "fatal: bad daemon option" in items[2]["error"]
    assert items[3]["base_dir"] == resolved_ok_a
    assert items[3]["pid"] == 70002
    assert items[4]["base_dir"] == resolved_ok_b
    assert items[4]["pid"] == 70003

    assert len(stderr_paths) == 3
    for path in stderr_paths:
        assert not os.path.exists(path), f"Temp stderr file leaked: {path}"


def test_start_all_daemons_parallel_speedup_and_timeout_cleanup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Native start_all_daemons launches and polls concurrently faster than serial N*delay and cleans up timeouts."""
    import time
    from types import SimpleNamespace

    # Part 1: 6 daemons with 220ms boot delay (serial >= 1.32s, concurrent ~0.25s)
    dirs = [tmp_path / f"fast_{i}" for i in range(6)]
    for d in dirs:
        d.mkdir()
    resolved = [str(d.resolve()) for d in dirs]

    stderr_paths: list[str] = []
    ready_at: dict[str, float] = {}
    boot_delay = 0.22

    class _SlowBootProc:
        def poll(self) -> None:
            return None

        def terminate(self) -> None:
            return None

        def wait(self, timeout: float = 1.0) -> int:
            _ = timeout
            return 0

    def _fake_popen(cmd: list[str], **kwargs: Any) -> _SlowBootProc:
        stderr_paths.append(str(kwargs["stderr"].name))
        target = cmd[cmd.index("--foreground") + 1]
        ready_at[target] = time.monotonic() + boot_delay
        return _SlowBootProc()

    def _fake_read_pid_file(folder: str) -> dict[str, Any] | None:
        ts = ready_at.get(folder)
        if ts is not None and time.monotonic() >= ts:
            return {"pid": 71000 + resolved.index(folder), "socket_path": "/tmp/s.sock"}
        return None

    monkeypatch.setattr("subprocess.Popen", _fake_popen)
    monkeypatch.setattr("app.core.ipc.read_pid_file", _fake_read_pid_file)
    monkeypatch.setattr("app.core.ipc.is_process_alive", lambda _pid: True)

    settings = SimpleNamespace(
        WATCH_DIRECTORIES=resolved, PROTECTED_PATHS=[], filepath=None
    )
    t0 = time.perf_counter()
    res = start_all_daemons(settings, startup_timeout=5.0)
    elapsed = time.perf_counter() - t0

    assert res["succeeded"] == 6
    assert res["failed"] == 0
    assert [item["base_dir"] for item in res["results"]] == resolved
    assert elapsed < (len(dirs) * boot_delay) * 0.65, (
        f"Expected concurrent startup speedup, took {elapsed:.3f}s for {len(dirs)}x{boot_delay}s"
    )
    assert len(stderr_paths) == 6
    assert all(not os.path.exists(p) for p in stderr_paths)

    # Part 2: timeout path terminates processes and unlinks all stderr files
    timeout_dir = tmp_path / "never_boots"
    timeout_dir.mkdir()
    terminated = False
    timeout_stderr: list[str] = []

    class _HungProc:
        def poll(self) -> None:
            return None

        def terminate(self) -> None:
            nonlocal terminated
            terminated = True

        def wait(self, timeout: float = 1.0) -> int:
            _ = timeout
            return 0

    def _fake_hung_popen(cmd: list[str], **kwargs: Any) -> _HungProc:
        _ = cmd
        fh = kwargs["stderr"]
        timeout_stderr.append(str(fh.name))
        fh.write(b"still initializing...\n")
        fh.flush()
        return _HungProc()

    monkeypatch.setattr("subprocess.Popen", _fake_hung_popen)
    monkeypatch.setattr("app.core.ipc.read_pid_file", lambda _dir: None)

    timeout_settings = SimpleNamespace(
        WATCH_DIRECTORIES=[str(timeout_dir)], PROTECTED_PATHS=[], filepath=None
    )
    timeout_res = start_all_daemons(timeout_settings, startup_timeout=1.0)
    assert timeout_res["status"] == "failed"
    assert timeout_res["failed"] == 1
    assert "Timed out" in timeout_res["results"][0]["error"]
    assert "still initializing..." in timeout_res["results"][0]["error"]
    assert terminated is True
    assert len(timeout_stderr) == 1
    assert not os.path.exists(timeout_stderr[0])


def test_start_all_daemons_monkeypatched_spawn_uses_concurrent_thread_pool(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When spawn_detached_daemon is monkeypatched, start_all_daemons runs it concurrently via ThreadPoolExecutor."""
    import time
    from types import SimpleNamespace

    dirs = [tmp_path / f"mp_{i}" for i in range(5)]
    for d in dirs:
        d.mkdir()
    resolved = [str(d.resolve()) for d in dirs]
    delay = 0.15

    def _fake_spawn(
        target_dir: str,
        settings: Any = None,
        *,
        extra_args: list[str] | None = None,
        startup_timeout: float = 10.0,
    ) -> dict[str, Any]:
        _ = (settings, extra_args, startup_timeout)
        time.sleep(delay)
        if target_dir == resolved[2]:
            raise RuntimeError("simulated spawn failure")
        return {
            "status": "started",
            "pid": 72000 + resolved.index(target_dir),
            "base_dir": target_dir,
            "socket_path": f"/tmp/mp_{resolved.index(target_dir)}.sock",
        }

    monkeypatch.setattr("app.core.ipc.read_pid_file", lambda _dir: None)
    monkeypatch.setattr("app.core.daemon.spawn_detached_daemon", _fake_spawn)

    settings = SimpleNamespace(WATCH_DIRECTORIES=resolved, PROTECTED_PATHS=[])
    t0 = time.perf_counter()
    res = start_all_daemons(settings)
    elapsed = time.perf_counter() - t0

    assert res["status"] == "partial_success"
    assert res["succeeded"] == 4
    assert res["failed"] == 1
    assert [item["base_dir"] for item in res["results"]] == resolved
    assert [item["status"] for item in res["results"]] == [
        "started",
        "started",
        "failed",
        "started",
        "started",
    ]
    assert "simulated spawn failure" in res["results"][2]["error"]
    assert elapsed < (len(dirs) * delay) * 0.70, (
        f"Expected concurrent ThreadPoolExecutor speedup, took {elapsed:.3f}s"
    )


def test_control_all_daemons_single_loop_prefetched_pid_fallback_and_speedup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """control_all_daemons uses at most one asyncio.run, passes _prefetched_pid_info when complete, and fans out concurrently."""
    import time
    from types import SimpleNamespace

    from app.core.ipc import DaemonIPCClient

    dirs = [tmp_path / f"ctrl_{i}" for i in range(6)]
    for d in dirs:
        d.mkdir()
    resolved = [str(d.resolve()) for d in dirs]

    # First 5 active (idx 0..2 have auth_token, idx 3 has token, idx 4 omits auth_token), idx 5 stopped
    active_entries: list[dict[str, Any]] = [
        {
            "pid": 80000,
            "base_dir": resolved[0],
            "socket_path": "/tmp/c0.sock",
            "auth_token": "tok-0",
        },
        {
            "pid": 80001,
            "base_dir": resolved[1],
            "socket_path": "/tmp/c1.sock",
            "auth_token": "tok-1",
        },
        {
            "pid": 80002,
            "base_dir": resolved[2],
            "socket_path": "/tmp/c2.sock",
            "auth_token": "tok-2",
        },
        {
            "pid": 80003,
            "base_dir": resolved[3],
            "socket_path": "/tmp/c3.sock",
            "token": "legacy-tok-3",
        },
        {
            "pid": 80004,
            "base_dir": resolved[4],
            "socket_path": "/tmp/c4.sock",
        },
    ]

    real_asyncio_run = asyncio.run
    run_calls = 0

    def _counting_run(coro: Any) -> Any:
        nonlocal run_calls
        run_calls += 1
        return real_asyncio_run(coro)

    seen_prefetched: dict[str, dict[str, Any] | None] = {}
    delay = 0.14

    async def _fake_send(
        self: DaemonIPCClient,
        method: str,
        params: dict[str, Any] | None = None,
        timeout: float = 15.0,
    ) -> dict[str, Any]:
        _ = (params, timeout)
        assert method == "pause"
        seen_prefetched[self.base_dir] = self._prefetched_pid_info
        await asyncio.sleep(delay)
        if self.base_dir == resolved[2]:
            raise TimeoutError("daemon unresponsive")
        return {"status": "paused", "message": f"paused {Path(self.base_dir).name}"}

    monkeypatch.setattr("app.core.daemon.asyncio.run", _counting_run)
    monkeypatch.setattr(
        "app.core.ipc.list_active_daemons", lambda **_kw: active_entries
    )
    monkeypatch.setattr(DaemonIPCClient, "send_command", _fake_send)

    settings = SimpleNamespace(WATCH_DIRECTORIES=resolved)
    t0 = time.perf_counter()
    res = control_all_daemons("pause", settings, timeout=2.0)
    elapsed = time.perf_counter() - t0

    assert run_calls == 1
    assert res["status"] == "partial_success"
    assert res["total"] == 6
    assert res["succeeded"] == 4
    assert res["skipped"] == 1
    assert res["failed"] == 1
    assert [item["base_dir"] for item in res["results"]] == resolved
    assert [item["status"] for item in res["results"]] == [
        "paused",
        "paused",
        "failed",
        "paused",
        "paused",
        "skipped",
    ]
    assert "daemon unresponsive" in res["results"][2]["error"]
    assert res["results"][5]["reason"] == "not_running"

    # Prefetched PID metadata attached when socket_path + auth_token/token exist, None when missing
    assert seen_prefetched[resolved[0]] == active_entries[0]
    assert seen_prefetched[resolved[1]] == active_entries[1]
    assert seen_prefetched[resolved[2]] == active_entries[2]
    assert seen_prefetched[resolved[3]] == active_entries[3]
    assert seen_prefetched[resolved[4]] is None

    assert elapsed < (5 * delay) * 0.65, (
        f"Expected concurrent IPC speedup, took {elapsed:.3f}s for 5x{delay}s"
    )

    # Zero active daemons must call asyncio.run 0 times
    run_calls = 0
    monkeypatch.setattr("app.core.ipc.list_active_daemons", lambda **_kw: [])
    empty_res = control_all_daemons("stop", settings, timeout=2.0)
    assert run_calls == 0
    assert empty_res["skipped"] == 6
    assert empty_res["succeeded"] == 0


def test_cli_multi_daemon_telemetry_single_loop_prefetched_and_fail_fast(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Multi-daemon CLI status/health/metrics/events use one asyncio.run, reuse prefetched PID info, and fail fast."""
    import time
    from types import SimpleNamespace

    from app.core.ipc import DaemonIPCClient
    from app.main import build_parser, handle_daemon_command

    dirs = [tmp_path / f"cli_{i}" for i in range(5)]
    for d in dirs:
        d.mkdir()
    resolved = sorted(str(d.resolve()) for d in dirs)

    active_entries: list[dict[str, Any]] = [
        {
            "pid": 81000 + i,
            "base_dir": folder,
            "socket_path": f"/tmp/cli_{i}.sock",
            **({"auth_token": f"tok-{i}"} if i < 4 else {}),
        }
        for i, folder in enumerate(resolved)
    ]

    parser = build_parser()
    settings: Any = SimpleNamespace(WATCH_DIRECTORIES=resolved)
    real_asyncio_run = asyncio.run
    run_calls = 0

    def _counting_run(coro: Any) -> Any:
        nonlocal run_calls
        run_calls += 1
        return real_asyncio_run(coro)

    seen_prefetched: dict[str, dict[str, Any] | None] = {}
    seen_methods: list[tuple[str, dict[str, Any] | None]] = []
    delay = 0.14

    async def _fake_send(
        self: DaemonIPCClient,
        method: str,
        params: dict[str, Any] | None = None,
        timeout: float = 15.0,
    ) -> dict[str, Any]:
        _ = timeout
        seen_prefetched[self.base_dir] = self._prefetched_pid_info
        seen_methods.append((method, params))
        await asyncio.sleep(delay)
        idx = resolved.index(self.base_dir)
        if method == "recent_events":
            return {
                "events": [],
                "count": 0,
                "base_dir": self.base_dir,
                "pid": 81000 + idx,
            }
        return {
            "status": "running",
            "base_dir": self.base_dir,
            "pid": 81000 + idx,
            "uptime_seconds": 10.0,
            "queue_depth": 0,
            "queue_full": False,
        }

    monkeypatch.setattr("asyncio.run", _counting_run)
    monkeypatch.setattr(
        "app.core.ipc.list_active_daemons", lambda **_kw: active_entries
    )
    monkeypatch.setattr(DaemonIPCClient, "send_command", _fake_send)

    # 1. Multi-daemon status --json: single asyncio.run, sorted order, prefetched PID reuse, parallel speedup
    t0 = time.perf_counter()
    handle_daemon_command(parser.parse_args(["daemon", "status", "--json"]), settings)
    elapsed = time.perf_counter() - t0
    out_json = json.loads(capsys.readouterr().out)

    assert run_calls == 1
    assert out_json["count"] == 5
    assert [item["base_dir"] for item in out_json["daemons"]] == resolved
    for i in range(4):
        assert seen_prefetched[resolved[i]] == active_entries[i]
    assert seen_prefetched[resolved[4]] is None
    assert elapsed < (5 * delay) * 0.65, (
        f"Expected concurrent CLI status speedup, took {elapsed:.3f}s for 5x{delay}s"
    )

    # 2. Multi-daemon events --limit 5 --json: single asyncio.run with params forwarded
    run_calls = 0
    seen_methods.clear()
    handle_daemon_command(
        parser.parse_args(["daemon", "events", "--limit", "5", "--json"]), settings
    )
    events_json = json.loads(capsys.readouterr().out)
    assert run_calls == 1
    assert events_json["count"] == 5
    assert all(m == ("recent_events", {"limit": 5}) for m in seen_methods)

    # 3. Fail-fast error handling emits CLI error with exit code 1
    async def _failing_send(
        self: DaemonIPCClient,
        method: str,
        params: dict[str, Any] | None = None,
        timeout: float = 15.0,
    ) -> dict[str, Any]:
        _ = (method, params, timeout)
        if self.base_dir == resolved[1]:
            raise RuntimeError("socket refused")
        return {"status": "running", "base_dir": self.base_dir}

    monkeypatch.setattr(DaemonIPCClient, "send_command", _failing_send)
    with pytest.raises(SystemExit) as exc_info:
        handle_daemon_command(
            parser.parse_args(["daemon", "health", "--json"]), settings
        )
    assert exc_info.value.code == 1
    err_payload = json.loads(capsys.readouterr().out)
    assert err_payload["status"] == "error"
    assert "socket refused" in err_payload["message"]
