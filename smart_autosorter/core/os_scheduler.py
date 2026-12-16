"""User-level OS login autostart and scheduled sweep registration.

Generates and manages user-scope startup definitions (invoking ``daemon start --all``)
and user-scope periodic sweep timers (invoking ``daemon run-all``) across:

- macOS (``darwin``): ``launchd`` LaunchAgents in ``~/Library/LaunchAgents``
- Linux (``linux``): ``systemd --user`` units/timers in ``~/.config/systemd/user``
  with XDG autostart (``~/.config/autostart``) fallback for login autostart
- Windows (``win32``): user-scope Task Scheduler XML definitions via ``schtasks.exe``

All operations run strictly at user scope without administrator or root privileges,
and support both packaged binaries (``is_packaged()``) and source installations
(``sys.executable -m smart_autosorter.main``).
"""

from __future__ import annotations

import contextlib
import logging
import os
import plistlib
import shlex
import shutil
import subprocess
import sys
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape as xml_escape

from smart_autosorter.core.ipc import get_daemons_dir
from smart_autosorter.core.path_utils import is_packaged

logger = logging.getLogger("smart_autosorter.os_scheduler")

AUTOSTART_LABEL = "com.sortify.autostart"
SCHEDULE_LABEL = "com.sortify.schedule"

SYSTEMD_AUTOSTART_SERVICE = "sortify-autostart.service"
SYSTEMD_SCHEDULE_SERVICE = "sortify-schedule.service"
SYSTEMD_SCHEDULE_TIMER = "sortify-schedule.timer"
XDG_AUTOSTART_DESKTOP = "sortify-autostart.desktop"

WINDOWS_AUTOSTART_TASK = "SortifyAutostart"
WINDOWS_SCHEDULE_TASK = "SortifyScheduledSweep"

SCHEDULE_INTERVALS: tuple[str, ...] = (
    "every-30m",
    "hourly",
    "daily",
    "weekly",
)

# Maps canonical lowercase weekday abbreviations to:
#   (launchd_weekday_0_is_sun, systemd_day, windows_xml_tag)
WEEKDAY_MAP: dict[str, tuple[int, str, str]] = {
    "sun": (0, "Sun", "Sunday"),
    "mon": (1, "Mon", "Monday"),
    "tue": (2, "Tue", "Tuesday"),
    "wed": (3, "Wed", "Wednesday"),
    "thu": (4, "Thu", "Thursday"),
    "fri": (5, "Fri", "Friday"),
    "sat": (6, "Sat", "Saturday"),
}

_WINDOWS_TASK_XMLNS = f"{'http'}://schemas.microsoft.com/windows/2004/02/mit/task"

CommandRunner = Callable[[list[str]], subprocess.CompletedProcess[str]]


def _default_runner(cmd: list[str]) -> subprocess.CompletedProcess[str]:
    """Run an OS service registration command without raising on non-zero exit."""
    return subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        timeout=15.0,
        check=False,
    )


def build_cli_command(
    subargs: Sequence[str],
    *,
    settings_file: str | None = None,
    packaged: bool | None = None,
    executable: str | None = None,
) -> list[str]:
    """Build the CLI invocation vector for packaged binaries or source checkouts."""
    exe = executable or sys.executable
    use_packaged = is_packaged() if packaged is None else bool(packaged)
    cmd: list[str] = [exe] if use_packaged else [exe, "-m", "smart_autosorter.main"]
    cmd.extend(str(arg) for arg in subargs)
    if settings_file and str(settings_file).strip():
        cmd.extend(["--settings-file", str(settings_file)])
    return cmd


def validate_schedule_spec(
    interval: str,
    *,
    time_str: str = "02:00",
    day: str = "sun",
) -> tuple[str, int, int, str]:
    """Validate and normalize schedule interval, HH:MM time, and weekday."""
    norm_interval = str(interval or "").strip().lower()
    if norm_interval not in SCHEDULE_INTERVALS:
        allowed = ", ".join(SCHEDULE_INTERVALS)
        raise ValueError(
            f"Unsupported schedule interval '{interval}'. Expected one of: {allowed}."
        )

    raw_time = str(time_str or "02:00").strip()
    parts = raw_time.split(":")
    if len(parts) != 2:
        raise ValueError(f"Invalid schedule time '{time_str}'. Expected HH:MM (24h).")
    try:
        hour = int(parts[0])
        minute = int(parts[1])
    except ValueError as err:
        raise ValueError(
            f"Invalid schedule time '{time_str}'. Expected HH:MM (24h)."
        ) from err
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError(
            f"Invalid schedule time '{time_str}'. Hour must be 00-23 and minute 00-59."
        )

    norm_day = str(day or "sun").strip().lower()[:3]
    if norm_day not in WEEKDAY_MAP:
        allowed_days = ", ".join(WEEKDAY_MAP.keys())
        raise ValueError(
            f"Invalid schedule day '{day}'. Expected one of: {allowed_days}."
        )

    return norm_interval, hour, minute, norm_day


def _resolve_platform(platform: str | None) -> str:
    plat = (platform or sys.platform).lower()
    if plat.startswith("darwin"):
        return "darwin"
    if plat.startswith("win"):
        return "win32"
    return "linux"


def _resolve_home(home_dir: Path | None) -> Path:
    return Path(home_dir) if home_dir is not None else Path.home()


def _resolve_xdg_config(home: Path, xdg_config_home: Path | None) -> Path:
    if xdg_config_home is not None:
        return Path(xdg_config_home)
    env_xdg = os.environ.get("XDG_CONFIG_HOME")
    if env_xdg:
        return Path(os.path.expanduser(env_xdg))
    return home / ".config"


def _resolve_settings_file(
    settings: Any | None, settings_file: str | None
) -> str | None:
    if settings_file and str(settings_file).strip():
        return str(settings_file)
    if settings is not None:
        fp = getattr(settings, "filepath", None)
        if isinstance(fp, str) and fp and os.path.isfile(fp):
            return fp
    return None


def _format_exec_start(command: Sequence[str]) -> str:
    return " ".join(shlex.quote(arg) for arg in command)


def _format_windows_args(args: Sequence[str]) -> str:
    return subprocess.list2cmdline(list(args))


# ---------------------------------------------------------------------------
# Pure OS template renderers
# ---------------------------------------------------------------------------


def render_launchd_autostart_plist(
    command: Sequence[str],
    *,
    working_dir: str,
    log_dir: str,
    label: str = AUTOSTART_LABEL,
) -> bytes:
    """Render a macOS user LaunchAgent XML plist invoking daemon start --all."""
    payload: dict[str, Any] = {
        "Label": label,
        "ProgramArguments": list(command),
        "RunAtLoad": True,
        "WorkingDirectory": working_dir,
        "StandardOutPath": os.path.join(log_dir, "autostart.stdout.log"),
        "StandardErrorPath": os.path.join(log_dir, "autostart.stderr.log"),
        "ProcessType": "Background",
    }
    return plistlib.dumps(payload, fmt=plistlib.FMT_XML, sort_keys=True)


def render_launchd_schedule_plist(
    command: Sequence[str],
    *,
    interval: str,
    hour: int = 2,
    minute: int = 0,
    day: str = "sun",
    working_dir: str,
    log_dir: str,
    label: str = SCHEDULE_LABEL,
) -> bytes:
    """Render a macOS user LaunchAgent XML plist for scheduled daemon run-all sweeps."""
    payload: dict[str, Any] = {
        "Label": label,
        "ProgramArguments": list(command),
        "WorkingDirectory": working_dir,
        "StandardOutPath": os.path.join(log_dir, "schedule.stdout.log"),
        "StandardErrorPath": os.path.join(log_dir, "schedule.stderr.log"),
        "ProcessType": "Background",
    }
    if interval == "every-30m":
        payload["StartInterval"] = 1800
    elif interval == "hourly":
        payload["StartCalendarInterval"] = {"Minute": 0}
    elif interval == "daily":
        payload["StartCalendarInterval"] = {"Hour": hour, "Minute": minute}
    elif interval == "weekly":
        weekday_num, _, _ = WEEKDAY_MAP[day]
        payload["StartCalendarInterval"] = {
            "Weekday": weekday_num,
            "Hour": hour,
            "Minute": minute,
        }
    return plistlib.dumps(payload, fmt=plistlib.FMT_XML, sort_keys=True)


def render_systemd_autostart_service(
    command: Sequence[str],
    *,
    working_dir: str,
) -> str:
    """Render a Linux systemd --user oneshot unit for login autostart."""
    exec_start = _format_exec_start(command)
    return (
        "[Unit]\n"
        "Description=Sortify Background Watchdog Autostart\n"
        "After=default.target\n"
        "\n"
        "[Service]\n"
        "Type=oneshot\n"
        "RemainAfterExit=no\n"
        f"WorkingDirectory={working_dir}\n"
        f"ExecStart={exec_start}\n"
        "\n"
        "[Install]\n"
        "WantedBy=default.target\n"
    )


def render_xdg_autostart_desktop(command: Sequence[str]) -> str:
    """Render a Linux XDG autostart .desktop entry for user login."""
    exec_line = _format_exec_start(command)
    return (
        "[Desktop Entry]\n"
        "Type=Application\n"
        "Version=1.0\n"
        "Name=Sortify Background Watchers\n"
        "Comment=Start Sortify background watchdog daemons for configured watch directories\n"
        f"Exec={exec_line}\n"
        "Terminal=false\n"
        "X-GNOME-Autostart-enabled=true\n"
    )


def render_systemd_schedule_service(
    command: Sequence[str],
    *,
    working_dir: str,
) -> str:
    """Render a Linux systemd --user oneshot service for scheduled sweeps."""
    exec_start = _format_exec_start(command)
    return (
        "[Unit]\n"
        "Description=Sortify Scheduled Multi-Folder Sweep\n"
        "\n"
        "[Service]\n"
        "Type=oneshot\n"
        f"WorkingDirectory={working_dir}\n"
        f"ExecStart={exec_start}\n"
    )


def render_systemd_schedule_timer(
    *,
    interval: str,
    hour: int = 2,
    minute: int = 0,
    day: str = "sun",
) -> str:
    """Render a Linux systemd --user timer for scheduled daemon run-all sweeps."""
    if interval == "every-30m":
        on_calendar = "*:0/30"
    elif interval == "hourly":
        on_calendar = "hourly"
    elif interval == "daily":
        on_calendar = f"*-*-* {hour:02d}:{minute:02d}:00"
    else:
        _, systemd_day, _ = WEEKDAY_MAP[day]
        on_calendar = f"{systemd_day} *-*-* {hour:02d}:{minute:02d}:00"

    return (
        "[Unit]\n"
        "Description=Sortify Scheduled Multi-Folder Sweep Timer\n"
        f"# sortify-interval={interval} time={hour:02d}:{minute:02d} day={day}\n"
        "\n"
        "[Timer]\n"
        f"OnCalendar={on_calendar}\n"
        "Persistent=true\n"
        f"Unit={SYSTEMD_SCHEDULE_SERVICE}\n"
        "\n"
        "[Install]\n"
        "WantedBy=timers.target\n"
    )


def render_windows_autostart_xml(
    command: Sequence[str],
    *,
    working_dir: str,
) -> str:
    """Render a user-scope Windows Task Scheduler XML for login autostart."""
    exe = xml_escape(command[0]) if command else ""
    args = xml_escape(_format_windows_args(command[1:])) if len(command) > 1 else ""
    work_dir = xml_escape(working_dir)
    return (
        '<?xml version="1.0" encoding="UTF-16"?>\n'
        f'<Task version="1.2" xmlns="{_WINDOWS_TASK_XMLNS}">\n'
        "  <RegistrationInfo>\n"
        "    <Description>Start Sortify background watchdog daemons at user logon.</Description>\n"
        "  </RegistrationInfo>\n"
        "  <Triggers>\n"
        "    <LogonTrigger>\n"
        "      <Enabled>true</Enabled>\n"
        "    </LogonTrigger>\n"
        "  </Triggers>\n"
        "  <Principals>\n"
        '    <Principal id="Author">\n'
        "      <LogonType>InteractiveToken</LogonType>\n"
        "      <RunLevel>LeastPrivilege</RunLevel>\n"
        "    </Principal>\n"
        "  </Principals>\n"
        "  <Settings>\n"
        "    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>\n"
        "    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>\n"
        "    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>\n"
        "    <ExecutionTimeLimit>PT10M</ExecutionTimeLimit>\n"
        "    <Enabled>true</Enabled>\n"
        "  </Settings>\n"
        '  <Actions Context="Author">\n'
        "    <Exec>\n"
        f"      <Command>{exe}</Command>\n"
        f"      <Arguments>{args}</Arguments>\n"
        f"      <WorkingDirectory>{work_dir}</WorkingDirectory>\n"
        "    </Exec>\n"
        "  </Actions>\n"
        "</Task>\n"
    )


def render_windows_schedule_xml(
    command: Sequence[str],
    *,
    interval: str,
    hour: int = 2,
    minute: int = 0,
    day: str = "sun",
    working_dir: str,
) -> str:
    """Render a user-scope Windows Task Scheduler XML for scheduled daemon run-all sweeps."""
    exe = xml_escape(command[0]) if command else ""
    args = xml_escape(_format_windows_args(command[1:])) if len(command) > 1 else ""
    work_dir = xml_escape(working_dir)
    start_boundary = f"2026-01-01T{hour:02d}:{minute:02d}:00"

    if interval == "every-30m":
        trigger_xml = (
            "    <TimeTrigger>\n"
            "      <Repetition>\n"
            "        <Interval>PT30M</Interval>\n"
            "        <StopAtDurationEnd>false</StopAtDurationEnd>\n"
            "      </Repetition>\n"
            "      <StartBoundary>2026-01-01T00:00:00</StartBoundary>\n"
            "      <Enabled>true</Enabled>\n"
            "    </TimeTrigger>\n"
        )
    elif interval == "hourly":
        trigger_xml = (
            "    <TimeTrigger>\n"
            "      <Repetition>\n"
            "        <Interval>PT1H</Interval>\n"
            "        <StopAtDurationEnd>false</StopAtDurationEnd>\n"
            "      </Repetition>\n"
            "      <StartBoundary>2026-01-01T00:00:00</StartBoundary>\n"
            "      <Enabled>true</Enabled>\n"
            "    </TimeTrigger>\n"
        )
    elif interval == "daily":
        trigger_xml = (
            "    <CalendarTrigger>\n"
            f"      <StartBoundary>{start_boundary}</StartBoundary>\n"
            "      <Enabled>true</Enabled>\n"
            "      <ScheduleByDay>\n"
            "        <DaysInterval>1</DaysInterval>\n"
            "      </ScheduleByDay>\n"
            "    </CalendarTrigger>\n"
        )
    else:
        _, _, win_day = WEEKDAY_MAP[day]
        trigger_xml = (
            "    <CalendarTrigger>\n"
            f"      <StartBoundary>{start_boundary}</StartBoundary>\n"
            "      <Enabled>true</Enabled>\n"
            "      <ScheduleByWeek>\n"
            "        <DaysOfWeek>\n"
            f"          <{win_day} />\n"
            "        </DaysOfWeek>\n"
            "        <WeeksInterval>1</WeeksInterval>\n"
            "      </ScheduleByWeek>\n"
            "    </CalendarTrigger>\n"
        )

    return (
        '<?xml version="1.0" encoding="UTF-16"?>\n'
        f'<Task version="1.2" xmlns="{_WINDOWS_TASK_XMLNS}">\n'
        "  <RegistrationInfo>\n"
        f"    <Description>Sortify scheduled sweep ({interval} {hour:02d}:{minute:02d} {day}).</Description>\n"
        "  </RegistrationInfo>\n"
        "  <Triggers>\n"
        f"{trigger_xml}"
        "  </Triggers>\n"
        "  <Principals>\n"
        '    <Principal id="Author">\n'
        "      <LogonType>InteractiveToken</LogonType>\n"
        "      <RunLevel>LeastPrivilege</RunLevel>\n"
        "    </Principal>\n"
        "  </Principals>\n"
        "  <Settings>\n"
        "    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>\n"
        "    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>\n"
        "    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>\n"
        "    <StartWhenAvailable>true</StartWhenAvailable>\n"
        "    <ExecutionTimeLimit>PT1H</ExecutionTimeLimit>\n"
        "    <Enabled>true</Enabled>\n"
        "  </Settings>\n"
        '  <Actions Context="Author">\n'
        "    <Exec>\n"
        f"      <Command>{exe}</Command>\n"
        f"      <Arguments>{args}</Arguments>\n"
        f"      <WorkingDirectory>{work_dir}</WorkingDirectory>\n"
        "    </Exec>\n"
        "  </Actions>\n"
        "</Task>\n"
    )


# ---------------------------------------------------------------------------
# Path helpers
# ---------------------------------------------------------------------------


def _launchd_paths(home: Path) -> tuple[Path, Path]:
    agents_dir = home / "Library" / "LaunchAgents"
    return (
        agents_dir / f"{AUTOSTART_LABEL}.plist",
        agents_dir / f"{SCHEDULE_LABEL}.plist",
    )


def _linux_paths(home: Path, xdg_config_home: Path | None) -> dict[str, Path]:
    cfg = _resolve_xdg_config(home, xdg_config_home)
    systemd_dir = cfg / "systemd" / "user"
    return {
        "systemd_autostart": systemd_dir / SYSTEMD_AUTOSTART_SERVICE,
        "xdg_autostart": cfg / "autostart" / XDG_AUTOSTART_DESKTOP,
        "systemd_schedule_service": systemd_dir / SYSTEMD_SCHEDULE_SERVICE,
        "systemd_schedule_timer": systemd_dir / SYSTEMD_SCHEDULE_TIMER,
    }


def _windows_xml_paths() -> tuple[Path, Path]:
    daemons_dir = Path(get_daemons_dir(create=False))
    return (
        daemons_dir / f"{WINDOWS_AUTOSTART_TASK}.xml",
        daemons_dir / f"{WINDOWS_SCHEDULE_TASK}.xml",
    )


def _select_linux_autostart_backend(backend: str) -> str:
    norm = (backend or "auto").strip().lower()
    if norm in {"systemd", "xdg"}:
        return norm
    if shutil.which("systemctl") is not None:
        return "systemd"
    return "xdg"


def _run_best_effort(
    runner: CommandRunner,
    cmd: list[str],
) -> str | None:
    """Invoke an OS control command, returning an error warning if unavailable/failed."""
    try:
        proc = runner(cmd)
    except (OSError, subprocess.SubprocessError) as err:
        return str(err)
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        return detail or f"Command exited with code {proc.returncode}"
    return None


def _snapshot_files(paths: Sequence[Path]) -> dict[Path, bytes | None]:
    """Capture existing file bytes in memory (or None if absent) before writing."""
    snapshots: dict[Path, bytes | None] = {}
    for path in paths:
        try:
            snapshots[path] = path.read_bytes()
        except FileNotFoundError:
            snapshots[path] = None
        except OSError:
            snapshots[path] = None
    return snapshots


def _restore_files(snapshots: dict[Path, bytes | None]) -> None:
    """Restore previously snapshotted files or remove newly created ones."""
    for path, content in snapshots.items():
        if content is None:
            with contextlib.suppress(OSError):
                path.unlink(missing_ok=True)
        else:
            with contextlib.suppress(OSError):
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(content)


# ---------------------------------------------------------------------------
# Autostart API: enable / disable / status
# ---------------------------------------------------------------------------


def enable_autostart(
    settings: Any | None = None,
    *,
    settings_file: str | None = None,
    backend: str = "auto",
    platform: str | None = None,
    home_dir: Path | None = None,
    xdg_config_home: Path | None = None,
    runner: CommandRunner | None = None,
    packaged: bool | None = None,
    executable: str | None = None,
) -> dict[str, Any]:
    """Install and enable a user-level OS login startup entry invoking daemon start --all."""
    plat = _resolve_platform(platform)
    home = _resolve_home(home_dir)
    run_cmd = runner or _default_runner
    resolved_settings_fp = _resolve_settings_file(settings, settings_file)
    command = build_cli_command(
        ["daemon", "start", "--all"],
        settings_file=resolved_settings_fp,
        packaged=packaged,
        executable=executable,
    )
    warnings: list[str] = []

    if plat == "darwin":
        plist_path, _ = _launchd_paths(home)
        snapshots = _snapshot_files([plist_path])
        plist_path.parent.mkdir(parents=True, exist_ok=True)
        log_dir = get_daemons_dir(create=True)
        content = render_launchd_autostart_plist(
            command, working_dir=str(home), log_dir=log_dir
        )
        plist_path.write_bytes(content)
        warn = _run_best_effort(run_cmd, ["launchctl", "load", "-w", str(plist_path)])
        if warn:
            warnings.append(f"launchctl load notice: {warn}")
            _restore_files(snapshots)
            return {
                "status": "failed",
                "enabled": False,
                "registered": False,
                "platform": plat,
                "backend": "launchd",
                "path": str(plist_path),
                "command": command,
                "warnings": warnings,
            }
        return {
            "status": "enabled",
            "enabled": True,
            "registered": True,
            "platform": plat,
            "backend": "launchd",
            "path": str(plist_path),
            "command": command,
            "warnings": warnings,
        }

    if plat == "win32":
        xml_path, _ = _windows_xml_paths()
        snapshots = _snapshot_files([xml_path])
        xml_path.parent.mkdir(parents=True, exist_ok=True)
        xml_content = render_windows_autostart_xml(command, working_dir=str(home))
        xml_path.write_text(xml_content, encoding="utf-16")
        warn = _run_best_effort(
            run_cmd,
            [
                "schtasks",
                "/Create",
                "/TN",
                WINDOWS_AUTOSTART_TASK,
                "/XML",
                str(xml_path),
                "/F",
            ],
        )
        if warn:
            warnings.append(f"schtasks notice: {warn}")
            _restore_files(snapshots)
            return {
                "status": "failed",
                "enabled": False,
                "registered": False,
                "platform": plat,
                "backend": "task_scheduler",
                "task_name": WINDOWS_AUTOSTART_TASK,
                "path": str(xml_path),
                "command": command,
                "warnings": warnings,
            }
        return {
            "status": "enabled",
            "enabled": True,
            "registered": True,
            "platform": plat,
            "backend": "task_scheduler",
            "task_name": WINDOWS_AUTOSTART_TASK,
            "path": str(xml_path),
            "command": command,
            "warnings": warnings,
        }

    # Linux
    paths = _linux_paths(home, xdg_config_home)
    chosen = _select_linux_autostart_backend(backend)
    if chosen == "systemd":
        unit_path = paths["systemd_autostart"]
        snapshots = _snapshot_files([unit_path])
        unit_path.parent.mkdir(parents=True, exist_ok=True)
        unit_path.write_text(
            render_systemd_autostart_service(command, working_dir=str(home)),
            encoding="utf-8",
        )
        for sysctl_args in (
            ["systemctl", "--user", "daemon-reload"],
            ["systemctl", "--user", "enable", SYSTEMD_AUTOSTART_SERVICE],
        ):
            warn = _run_best_effort(run_cmd, sysctl_args)
            if warn:
                warnings.append(f"systemctl notice: {warn}")
        if warnings:
            _restore_files(snapshots)
            return {
                "status": "failed",
                "enabled": False,
                "registered": False,
                "platform": plat,
                "backend": "systemd",
                "path": str(unit_path),
                "command": command,
                "warnings": warnings,
            }
        return {
            "status": "enabled",
            "enabled": True,
            "registered": True,
            "platform": plat,
            "backend": "systemd",
            "path": str(unit_path),
            "command": command,
            "warnings": warnings,
        }

    desktop_path = paths["xdg_autostart"]
    desktop_path.parent.mkdir(parents=True, exist_ok=True)
    desktop_path.write_text(render_xdg_autostart_desktop(command), encoding="utf-8")
    return {
        "status": "enabled",
        "enabled": True,
        "registered": not warnings,
        "platform": plat,
        "backend": "xdg",
        "path": str(desktop_path),
        "command": command,
        "warnings": warnings,
    }


def disable_autostart(
    *,
    platform: str | None = None,
    home_dir: Path | None = None,
    xdg_config_home: Path | None = None,
    runner: CommandRunner | None = None,
) -> dict[str, Any]:
    """Remove any user-level OS login startup entry for Sortify."""
    plat = _resolve_platform(platform)
    home = _resolve_home(home_dir)
    run_cmd = runner or _default_runner
    removed: list[str] = []
    warnings: list[str] = []

    if plat == "darwin":
        plist_path, _ = _launchd_paths(home)
        if plist_path.exists():
            warn = _run_best_effort(
                run_cmd, ["launchctl", "unload", "-w", str(plist_path)]
            )
            if warn:
                warnings.append(f"launchctl unload notice: {warn}")
            with contextlib.suppress(OSError):
                plist_path.unlink()
                removed.append(str(plist_path))
        return {
            "status": "disabled",
            "enabled": False,
            "platform": plat,
            "backend": "launchd",
            "removed": removed,
            "warnings": warnings,
        }

    if plat == "win32":
        xml_path, _ = _windows_xml_paths()
        warn = _run_best_effort(
            run_cmd,
            ["schtasks", "/Delete", "/TN", WINDOWS_AUTOSTART_TASK, "/F"],
        )
        if warn and xml_path.exists():
            warnings.append(f"schtasks delete notice: {warn}")
        if xml_path.exists():
            with contextlib.suppress(OSError):
                xml_path.unlink()
                removed.append(str(xml_path))
        return {
            "status": "disabled",
            "enabled": False,
            "platform": plat,
            "backend": "task_scheduler",
            "task_name": WINDOWS_AUTOSTART_TASK,
            "removed": removed,
            "warnings": warnings,
        }

    # Linux: remove both systemd and XDG entries if present
    paths = _linux_paths(home, xdg_config_home)
    unit_path = paths["systemd_autostart"]
    if unit_path.exists():
        warn = _run_best_effort(
            run_cmd, ["systemctl", "--user", "disable", SYSTEMD_AUTOSTART_SERVICE]
        )
        if warn:
            warnings.append(f"systemctl disable notice: {warn}")
        with contextlib.suppress(OSError):
            unit_path.unlink()
            removed.append(str(unit_path))
        _run_best_effort(run_cmd, ["systemctl", "--user", "daemon-reload"])

    desktop_path = paths["xdg_autostart"]
    if desktop_path.exists():
        with contextlib.suppress(OSError):
            desktop_path.unlink()
            removed.append(str(desktop_path))

    return {
        "status": "disabled",
        "enabled": False,
        "platform": plat,
        "backend": "systemd" if any("systemd" in p for p in removed) else "xdg",
        "removed": removed,
        "warnings": warnings,
    }


def get_autostart_status(
    *,
    platform: str | None = None,
    home_dir: Path | None = None,
    xdg_config_home: Path | None = None,
    runner: CommandRunner | None = None,
) -> dict[str, Any]:
    """Inspect whether a user-level OS login startup entry is currently installed."""
    plat = _resolve_platform(platform)
    home = _resolve_home(home_dir)

    if plat == "darwin":
        plist_path, _ = _launchd_paths(home)
        if not plist_path.exists():
            return {
                "enabled": False,
                "platform": plat,
                "backend": "launchd",
                "path": str(plist_path),
                "command": None,
            }
        command: list[str] | None = None
        with contextlib.suppress(OSError, ValueError, plistlib.InvalidFileException):
            parsed = plistlib.loads(plist_path.read_bytes())
            if isinstance(parsed, dict) and isinstance(
                parsed.get("ProgramArguments"), list
            ):
                command = [str(x) for x in parsed["ProgramArguments"]]
        return {
            "enabled": True,
            "platform": plat,
            "backend": "launchd",
            "path": str(plist_path),
            "command": command,
        }

    if plat == "win32":
        xml_path, _ = _windows_xml_paths()
        enabled = xml_path.exists()
        if not enabled and runner is not None:
            warn = _run_best_effort(
                runner, ["schtasks", "/Query", "/TN", WINDOWS_AUTOSTART_TASK]
            )
            enabled = warn is None
        return {
            "enabled": enabled,
            "platform": plat,
            "backend": "task_scheduler",
            "task_name": WINDOWS_AUTOSTART_TASK,
            "path": str(xml_path),
            "command": None,
        }

    paths = _linux_paths(home, xdg_config_home)
    unit_path = paths["systemd_autostart"]
    if unit_path.exists():
        exec_cmd = _extract_key_value(unit_path, "ExecStart=")
        return {
            "enabled": True,
            "platform": plat,
            "backend": "systemd",
            "path": str(unit_path),
            "command": shlex.split(exec_cmd) if exec_cmd else None,
        }
    desktop_path = paths["xdg_autostart"]
    if desktop_path.exists():
        exec_cmd = _extract_key_value(desktop_path, "Exec=")
        return {
            "enabled": True,
            "platform": plat,
            "backend": "xdg",
            "path": str(desktop_path),
            "command": shlex.split(exec_cmd) if exec_cmd else None,
        }
    return {
        "enabled": False,
        "platform": plat,
        "backend": _select_linux_autostart_backend("auto"),
        "path": str(unit_path),
        "command": None,
    }


def _extract_key_value(path: Path, prefix: str) -> str | None:
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            stripped = line.strip()
            if stripped.startswith(prefix):
                return stripped[len(prefix) :].strip()
    except OSError:
        return None
    return None


# ---------------------------------------------------------------------------
# Scheduled Sweep API: set / clear / status
# ---------------------------------------------------------------------------


def set_schedule(
    interval: str,
    settings: Any | None = None,
    *,
    time_str: str = "02:00",
    day: str = "sun",
    settings_file: str | None = None,
    platform: str | None = None,
    home_dir: Path | None = None,
    xdg_config_home: Path | None = None,
    runner: CommandRunner | None = None,
    packaged: bool | None = None,
    executable: str | None = None,
) -> dict[str, Any]:
    """Register a user-level OS timer invoking daemon run-all on the requested cadence."""
    norm_interval, hour, minute, norm_day = validate_schedule_spec(
        interval, time_str=time_str, day=day
    )
    norm_time = f"{hour:02d}:{minute:02d}"
    plat = _resolve_platform(platform)
    home = _resolve_home(home_dir)
    run_cmd = runner or _default_runner
    resolved_settings_fp = _resolve_settings_file(settings, settings_file)
    command = build_cli_command(
        ["daemon", "run-all"],
        settings_file=resolved_settings_fp,
        packaged=packaged,
        executable=executable,
    )
    warnings: list[str] = []

    if plat == "darwin":
        _, plist_path = _launchd_paths(home)
        snapshots = _snapshot_files([plist_path])
        had_prior = snapshots[plist_path] is not None
        plist_path.parent.mkdir(parents=True, exist_ok=True)
        log_dir = get_daemons_dir(create=True)
        if had_prior:
            _run_best_effort(run_cmd, ["launchctl", "unload", "-w", str(plist_path)])
        content = render_launchd_schedule_plist(
            command,
            interval=norm_interval,
            hour=hour,
            minute=minute,
            day=norm_day,
            working_dir=str(home),
            log_dir=log_dir,
        )
        plist_path.write_bytes(content)
        warn = _run_best_effort(run_cmd, ["launchctl", "load", "-w", str(plist_path)])
        if warn:
            warnings.append(f"launchctl load notice: {warn}")
            _restore_files(snapshots)
            if had_prior:
                reload_warn = _run_best_effort(
                    run_cmd, ["launchctl", "load", "-w", str(plist_path)]
                )
                if reload_warn:
                    logger.debug(
                        "Best-effort launchd schedule rollback reload failed: %s",
                        reload_warn,
                    )
            actual_enabled = bool(
                get_schedule_status(
                    platform=plat, home_dir=home, xdg_config_home=xdg_config_home
                ).get("enabled", False)
            )
            return {
                "status": "failed",
                "enabled": actual_enabled,
                "registered": False,
                "interval": norm_interval,
                "time": norm_time,
                "day": norm_day,
                "platform": plat,
                "backend": "launchd",
                "path": str(plist_path),
                "command": command,
                "warnings": warnings,
            }
        return {
            "status": "scheduled",
            "enabled": True,
            "registered": True,
            "interval": norm_interval,
            "time": norm_time,
            "day": norm_day,
            "platform": plat,
            "backend": "launchd",
            "path": str(plist_path),
            "command": command,
            "warnings": warnings,
        }

    if plat == "win32":
        _, xml_path = _windows_xml_paths()
        snapshots = _snapshot_files([xml_path])
        had_prior = snapshots[xml_path] is not None
        xml_path.parent.mkdir(parents=True, exist_ok=True)
        xml_content = render_windows_schedule_xml(
            command,
            interval=norm_interval,
            hour=hour,
            minute=minute,
            day=norm_day,
            working_dir=str(home),
        )
        xml_path.write_text(xml_content, encoding="utf-16")
        warn = _run_best_effort(
            run_cmd,
            [
                "schtasks",
                "/Create",
                "/TN",
                WINDOWS_SCHEDULE_TASK,
                "/XML",
                str(xml_path),
                "/F",
            ],
        )
        if warn:
            warnings.append(f"schtasks notice: {warn}")
            _restore_files(snapshots)
            if had_prior:
                reload_warn = _run_best_effort(
                    run_cmd,
                    [
                        "schtasks",
                        "/Create",
                        "/TN",
                        WINDOWS_SCHEDULE_TASK,
                        "/XML",
                        str(xml_path),
                        "/F",
                    ],
                )
                if reload_warn:
                    logger.debug(
                        "Best-effort Task Scheduler rollback reload failed: %s",
                        reload_warn,
                    )
            actual_enabled = bool(
                get_schedule_status(
                    platform=plat, home_dir=home, xdg_config_home=xdg_config_home
                ).get("enabled", False)
            )
            return {
                "status": "failed",
                "enabled": actual_enabled,
                "registered": False,
                "interval": norm_interval,
                "time": norm_time,
                "day": norm_day,
                "platform": plat,
                "backend": "task_scheduler",
                "task_name": WINDOWS_SCHEDULE_TASK,
                "path": str(xml_path),
                "command": command,
                "warnings": warnings,
            }
        return {
            "status": "scheduled",
            "enabled": True,
            "registered": True,
            "interval": norm_interval,
            "time": norm_time,
            "day": norm_day,
            "platform": plat,
            "backend": "task_scheduler",
            "task_name": WINDOWS_SCHEDULE_TASK,
            "path": str(xml_path),
            "command": command,
            "warnings": warnings,
        }

    # Linux systemd --user timer + service
    paths = _linux_paths(home, xdg_config_home)
    service_path = paths["systemd_schedule_service"]
    timer_path = paths["systemd_schedule_timer"]
    snapshots = _snapshot_files([service_path, timer_path])
    had_prior = any(data is not None for data in snapshots.values())
    service_path.parent.mkdir(parents=True, exist_ok=True)
    service_path.write_text(
        render_systemd_schedule_service(command, working_dir=str(home)),
        encoding="utf-8",
    )
    timer_path.write_text(
        render_systemd_schedule_timer(
            interval=norm_interval, hour=hour, minute=minute, day=norm_day
        ),
        encoding="utf-8",
    )
    for sysctl_args in (
        ["systemctl", "--user", "daemon-reload"],
        ["systemctl", "--user", "enable", "--now", SYSTEMD_SCHEDULE_TIMER],
    ):
        warn = _run_best_effort(run_cmd, sysctl_args)
        if warn:
            warnings.append(f"systemctl notice: {warn}")

    if warnings:
        _restore_files(snapshots)
        if had_prior:
            for reload_args in (
                ["systemctl", "--user", "daemon-reload"],
                ["systemctl", "--user", "enable", "--now", SYSTEMD_SCHEDULE_TIMER],
            ):
                reload_warn = _run_best_effort(run_cmd, reload_args)
                if reload_warn:
                    logger.debug(
                        "Best-effort systemd schedule rollback reload failed: %s",
                        reload_warn,
                    )
        actual_enabled = bool(
            get_schedule_status(
                platform=plat, home_dir=home, xdg_config_home=xdg_config_home
            ).get("enabled", False)
        )
        return {
            "status": "failed",
            "enabled": actual_enabled,
            "registered": False,
            "interval": norm_interval,
            "time": norm_time,
            "day": norm_day,
            "platform": plat,
            "backend": "systemd",
            "path": str(timer_path),
            "service_path": str(service_path),
            "command": command,
            "warnings": warnings,
        }

    return {
        "status": "scheduled",
        "enabled": True,
        "registered": True,
        "interval": norm_interval,
        "time": norm_time,
        "day": norm_day,
        "platform": plat,
        "backend": "systemd",
        "path": str(timer_path),
        "service_path": str(service_path),
        "command": command,
        "warnings": warnings,
    }


def clear_schedule(
    *,
    platform: str | None = None,
    home_dir: Path | None = None,
    xdg_config_home: Path | None = None,
    runner: CommandRunner | None = None,
) -> dict[str, Any]:
    """Remove any user-level OS scheduled sweep timer for Sortify."""
    plat = _resolve_platform(platform)
    home = _resolve_home(home_dir)
    run_cmd = runner or _default_runner
    removed: list[str] = []
    warnings: list[str] = []

    if plat == "darwin":
        _, plist_path = _launchd_paths(home)
        if plist_path.exists():
            warn = _run_best_effort(
                run_cmd, ["launchctl", "unload", "-w", str(plist_path)]
            )
            if warn:
                warnings.append(f"launchctl unload notice: {warn}")
            with contextlib.suppress(OSError):
                plist_path.unlink()
                removed.append(str(plist_path))
        return {
            "status": "cleared",
            "enabled": False,
            "platform": plat,
            "backend": "launchd",
            "removed": removed,
            "warnings": warnings,
        }

    if plat == "win32":
        _, xml_path = _windows_xml_paths()
        warn = _run_best_effort(
            run_cmd,
            ["schtasks", "/Delete", "/TN", WINDOWS_SCHEDULE_TASK, "/F"],
        )
        if warn and xml_path.exists():
            warnings.append(f"schtasks delete notice: {warn}")
        if xml_path.exists():
            with contextlib.suppress(OSError):
                xml_path.unlink()
                removed.append(str(xml_path))
        return {
            "status": "cleared",
            "enabled": False,
            "platform": plat,
            "backend": "task_scheduler",
            "task_name": WINDOWS_SCHEDULE_TASK,
            "removed": removed,
            "warnings": warnings,
        }

    paths = _linux_paths(home, xdg_config_home)
    timer_path = paths["systemd_schedule_timer"]
    service_path = paths["systemd_schedule_service"]
    if timer_path.exists():
        warn = _run_best_effort(
            run_cmd,
            ["systemctl", "--user", "disable", "--now", SYSTEMD_SCHEDULE_TIMER],
        )
        if warn:
            warnings.append(f"systemctl disable notice: {warn}")
        with contextlib.suppress(OSError):
            timer_path.unlink()
            removed.append(str(timer_path))
    if service_path.exists():
        with contextlib.suppress(OSError):
            service_path.unlink()
            removed.append(str(service_path))
    if removed:
        _run_best_effort(run_cmd, ["systemctl", "--user", "daemon-reload"])

    return {
        "status": "cleared",
        "enabled": False,
        "platform": plat,
        "backend": "systemd",
        "removed": removed,
        "warnings": warnings,
    }


def _parse_schedule_from_launchd(
    parsed: dict[str, Any],
) -> tuple[str | None, str | None, str | None]:
    if parsed.get("StartInterval") == 1800:
        return "every-30m", "00:00", "sun"
    cal = parsed.get("StartCalendarInterval")
    if isinstance(cal, dict):
        if "Weekday" in cal:
            wd_num = cal.get("Weekday")
            day = next(
                (k for k, (num, _, _) in WEEKDAY_MAP.items() if num == wd_num),
                "sun",
            )
            return (
                "weekly",
                f"{int(cal.get('Hour', 2)):02d}:{int(cal.get('Minute', 0)):02d}",
                day,
            )
        if "Hour" in cal:
            return (
                "daily",
                f"{int(cal.get('Hour', 2)):02d}:{int(cal.get('Minute', 0)):02d}",
                "sun",
            )
        return "hourly", "00:00", "sun"
    return None, None, None


def _parse_schedule_from_systemd_timer(
    timer_path: Path,
) -> tuple[str | None, str | None, str | None]:
    try:
        lines = timer_path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return None, None, None
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("# sortify-interval="):
            tokens = stripped[2:].split()
            meta: dict[str, str] = {}
            for tok in tokens:
                if "=" in tok:
                    k, v = tok.split("=", 1)
                    meta[k] = v
            return (
                meta.get("sortify-interval"),
                meta.get("time"),
                meta.get("day"),
            )
    on_cal = _extract_key_value(timer_path, "OnCalendar=")
    if on_cal == "*:0/30":
        return "every-30m", "00:00", "sun"
    if on_cal == "hourly":
        return "hourly", "00:00", "sun"
    if on_cal and on_cal.startswith("*-*-* "):
        return "daily", on_cal.split(" ", 1)[1][:5], "sun"
    if on_cal:
        parts = on_cal.split()
        if len(parts) >= 3:
            return "weekly", parts[2][:5], parts[0].lower()[:3]
    return None, None, None


def _parse_schedule_from_windows_xml(
    xml_path: Path,
) -> tuple[str | None, str | None, str | None]:
    try:
        text = xml_path.read_text(encoding="utf-16")
    except (OSError, UnicodeError):
        try:
            text = xml_path.read_text(encoding="utf-8")
        except OSError:
            return None, None, None
    marker = "Sortify scheduled sweep ("
    idx = text.find(marker)
    if idx != -1:
        end = text.find(")", idx)
        if end != -1:
            parts = text[idx + len(marker) : end].split()
            if len(parts) == 3:
                return parts[0], parts[1], parts[2]
    if "<Interval>PT30M</Interval>" in text:
        return "every-30m", "00:00", "sun"
    if "<Interval>PT1H</Interval>" in text:
        return "hourly", "00:00", "sun"
    if "<ScheduleByWeek>" in text:
        return "weekly", "02:00", "sun"
    if "<ScheduleByDay>" in text:
        return "daily", "02:00", "sun"
    return None, None, None


def get_schedule_status(
    *,
    platform: str | None = None,
    home_dir: Path | None = None,
    xdg_config_home: Path | None = None,
    runner: CommandRunner | None = None,
) -> dict[str, Any]:
    """Inspect the currently registered user-level OS scheduled sweep."""
    plat = _resolve_platform(platform)
    home = _resolve_home(home_dir)

    if plat == "darwin":
        _, plist_path = _launchd_paths(home)
        if not plist_path.exists():
            return {
                "enabled": False,
                "interval": None,
                "time": None,
                "day": None,
                "platform": plat,
                "backend": "launchd",
                "path": str(plist_path),
                "command": None,
            }
        command: list[str] | None = None
        interval: str | None = None
        time_val: str | None = None
        day_val: str | None = None
        with contextlib.suppress(OSError, ValueError, plistlib.InvalidFileException):
            parsed = plistlib.loads(plist_path.read_bytes())
            if isinstance(parsed, dict):
                if isinstance(parsed.get("ProgramArguments"), list):
                    command = [str(x) for x in parsed["ProgramArguments"]]
                interval, time_val, day_val = _parse_schedule_from_launchd(parsed)
        return {
            "enabled": True,
            "interval": interval,
            "time": time_val,
            "day": day_val,
            "platform": plat,
            "backend": "launchd",
            "path": str(plist_path),
            "command": command,
        }

    if plat == "win32":
        _, xml_path = _windows_xml_paths()
        if not xml_path.exists():
            enabled = False
            if runner is not None:
                warn = _run_best_effort(
                    runner, ["schtasks", "/Query", "/TN", WINDOWS_SCHEDULE_TASK]
                )
                enabled = warn is None
            return {
                "enabled": enabled,
                "interval": None,
                "time": None,
                "day": None,
                "platform": plat,
                "backend": "task_scheduler",
                "task_name": WINDOWS_SCHEDULE_TASK,
                "path": str(xml_path),
                "command": None,
            }
        interval, time_val, day_val = _parse_schedule_from_windows_xml(xml_path)
        return {
            "enabled": True,
            "interval": interval,
            "time": time_val,
            "day": day_val,
            "platform": plat,
            "backend": "task_scheduler",
            "task_name": WINDOWS_SCHEDULE_TASK,
            "path": str(xml_path),
            "command": None,
        }

    paths = _linux_paths(home, xdg_config_home)
    timer_path = paths["systemd_schedule_timer"]
    service_path = paths["systemd_schedule_service"]
    if not timer_path.exists():
        return {
            "enabled": False,
            "interval": None,
            "time": None,
            "day": None,
            "platform": plat,
            "backend": "systemd",
            "path": str(timer_path),
            "command": None,
        }
    interval, time_val, day_val = _parse_schedule_from_systemd_timer(timer_path)
    exec_cmd = (
        _extract_key_value(service_path, "ExecStart=")
        if service_path.exists()
        else None
    )
    return {
        "enabled": True,
        "interval": interval,
        "time": time_val,
        "day": day_val,
        "platform": plat,
        "backend": "systemd",
        "path": str(timer_path),
        "service_path": str(service_path),
        "command": shlex.split(exec_cmd) if exec_cmd else None,
    }
