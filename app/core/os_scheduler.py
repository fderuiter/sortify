"""User-level OS login autostart and scheduled sweep registration.

Generates and manages user-scope startup definitions (invoking ``daemon start --all``)
and user-scope periodic sweep timers (invoking ``daemon run-all``) across:

- macOS (``darwin``): ``launchd`` LaunchAgents in ``~/Library/LaunchAgents``
- Linux (``linux``): ``systemd --user`` units/timers in ``~/.config/systemd/user``
  with XDG autostart (``~/.config/autostart``) fallback for login autostart
- Windows (``win32``): user-scope Task Scheduler XML definitions via ``schtasks.exe``

All operations run strictly at user scope without administrator or root privileges,
and support both packaged binaries (``is_packaged()``) and source installations
(``sys.executable -m app.main``).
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
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape as xml_escape

from app.core.ipc import get_daemons_dir
from app.core.path_utils import is_packaged

logger = logging.getLogger("app.os_scheduler")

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
    cmd: list[str] = [exe] if use_packaged else [exe, "-m", "app.main"]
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


def _render_launchd_plist(
    command: Sequence[str],
    *,
    label: str,
    working_dir: str,
    log_dir: str,
    log_prefix: str,
    extra: dict[str, Any] | None = None,
) -> bytes:
    """Render a macOS user LaunchAgent XML plist with common defaults."""
    payload: dict[str, Any] = {
        "Label": label,
        "ProgramArguments": list(command),
        "WorkingDirectory": working_dir,
        "StandardOutPath": os.path.join(log_dir, f"{log_prefix}.stdout.log"),
        "StandardErrorPath": os.path.join(log_dir, f"{log_prefix}.stderr.log"),
        "ProcessType": "Background",
    }
    if extra:
        payload.update(extra)
    return plistlib.dumps(payload, fmt=plistlib.FMT_XML, sort_keys=True)


def render_launchd_autostart_plist(
    command: Sequence[str],
    *,
    working_dir: str,
    log_dir: str,
    label: str = AUTOSTART_LABEL,
) -> bytes:
    """Render a macOS user LaunchAgent XML plist invoking daemon start --all."""
    return _render_launchd_plist(
        command,
        label=label,
        working_dir=working_dir,
        log_dir=log_dir,
        log_prefix="autostart",
        extra={"RunAtLoad": True},
    )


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
    extra: dict[str, Any] = {}
    if interval == "every-30m":
        extra["StartInterval"] = 1800
    elif interval == "hourly":
        extra["StartCalendarInterval"] = {"Minute": 0}
    elif interval == "daily":
        extra["StartCalendarInterval"] = {"Hour": hour, "Minute": minute}
    elif interval == "weekly":
        weekday_num, _, _ = WEEKDAY_MAP[day]
        extra["StartCalendarInterval"] = {
            "Weekday": weekday_num,
            "Hour": hour,
            "Minute": minute,
        }
    return _render_launchd_plist(
        command,
        label=label,
        working_dir=working_dir,
        log_dir=log_dir,
        log_prefix="schedule",
        extra=extra,
    )


def _render_systemd_service(
    command: Sequence[str],
    *,
    description: str,
    working_dir: str,
    after: str | None = None,
    remain_after_exit: bool | None = None,
    wanted_by: str | None = None,
) -> str:
    """Render a Linux systemd --user oneshot service unit."""
    exec_start = _format_exec_start(command)
    lines = ["[Unit]", f"Description={description}"]
    if after is not None:
        lines.append(f"After={after}")
    lines.extend(["", "[Service]", "Type=oneshot"])
    if remain_after_exit is not None:
        lines.append(f"RemainAfterExit={'yes' if remain_after_exit else 'no'}")
    lines.extend([f"WorkingDirectory={working_dir}", f"ExecStart={exec_start}"])
    if wanted_by is not None:
        lines.extend(["", "[Install]", f"WantedBy={wanted_by}"])
    return "\n".join(lines) + "\n"


def render_systemd_autostart_service(
    command: Sequence[str],
    *,
    working_dir: str,
) -> str:
    """Render a Linux systemd --user oneshot unit for login autostart."""
    return _render_systemd_service(
        command,
        description="Sortify Background Watchdog Autostart",
        working_dir=working_dir,
        after="default.target",
        remain_after_exit=False,
        wanted_by="default.target",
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
    return _render_systemd_service(
        command,
        description="Sortify Scheduled Multi-Folder Sweep",
        working_dir=working_dir,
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


def _render_windows_task_xml(
    command: Sequence[str],
    *,
    description: str,
    trigger_xml: str,
    working_dir: str,
    execution_time_limit: str,
    start_when_available: bool = False,
) -> str:
    """Render a user-scope Windows Task Scheduler XML envelope."""
    exe = xml_escape(command[0]) if command else ""
    args = xml_escape(_format_windows_args(command[1:])) if len(command) > 1 else ""
    work_dir = xml_escape(working_dir)
    start_when_avail_line = (
        "    <StartWhenAvailable>true</StartWhenAvailable>\n"
        if start_when_available
        else ""
    )
    return (
        '<?xml version="1.0" encoding="UTF-16"?>\n'
        f'<Task version="1.2" xmlns="{_WINDOWS_TASK_XMLNS}">\n'
        "  <RegistrationInfo>\n"
        f"    <Description>{description}</Description>\n"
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
        f"{start_when_avail_line}"
        f"    <ExecutionTimeLimit>{execution_time_limit}</ExecutionTimeLimit>\n"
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


def render_windows_autostart_xml(
    command: Sequence[str],
    *,
    working_dir: str,
) -> str:
    """Render a user-scope Windows Task Scheduler XML for login autostart."""
    trigger_xml = (
        "    <LogonTrigger>\n      <Enabled>true</Enabled>\n    </LogonTrigger>\n"
    )
    return _render_windows_task_xml(
        command,
        description="Start Sortify background watchdog daemons at user logon.",
        trigger_xml=trigger_xml,
        working_dir=working_dir,
        execution_time_limit="PT10M",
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
    start_boundary = f"2026-01-01T{hour:02d}:{minute:02d}:00"

    if interval in {"every-30m", "hourly"}:
        rep_interval = "PT30M" if interval == "every-30m" else "PT1H"
        trigger_xml = (
            "    <TimeTrigger>\n"
            "      <Repetition>\n"
            f"        <Interval>{rep_interval}</Interval>\n"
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

    return _render_windows_task_xml(
        command,
        description=(
            f"Sortify scheduled sweep ({interval} {hour:02d}:{minute:02d} {day})."
        ),
        trigger_xml=trigger_xml,
        working_dir=working_dir,
        execution_time_limit="PT1H",
        start_when_available=True,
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
# Shared cross-OS lifecycle helpers
# ---------------------------------------------------------------------------

_ScheduleTuple = tuple[str | None, str | None, str | None]


@dataclass(frozen=True)
class _FileWrite:
    """Target file path and encoded/raw content for an OS scheduler artifact."""

    path: Path
    content: bytes | str
    encoding: str | None = None


@dataclass(frozen=True)
class _TaskRegistrationSpec:
    """Declarative specification for installing and rolling back an OS task."""

    platform: str
    backend: str
    primary_path: Path
    command: list[str]
    writes: tuple[_FileWrite, ...]
    register_commands: tuple[tuple[str, tuple[str, ...]], ...] = ()
    pre_overwrite_commands: tuple[tuple[str, ...], ...] = ()
    success_status: str = "enabled"
    extra_result: dict[str, Any] = field(default_factory=dict)
    unload_before_overwrite: bool = False
    reload_prior_on_failure: bool = False
    recheck_status_on_failure: bool = False
    status_checker: Callable[[], dict[str, Any]] | None = None
    rollback_log_label: str = ""


def _write_task_files(writes: Sequence[_FileWrite]) -> None:
    """Ensure parent directories exist and write each task artifact."""
    for item in writes:
        item.path.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(item.content, bytes):
            item.path.write_bytes(item.content)
        else:
            item.path.write_text(item.content, encoding=item.encoding or "utf-8")


def _schtasks_create_cmd(task_name: str, xml_path: Path) -> tuple[str, ...]:
    return ("schtasks", "/Create", "/TN", task_name, "/XML", str(xml_path), "/F")


def _systemd_enable_cmds(*enable_args: str) -> tuple[tuple[str, tuple[str, ...]], ...]:
    return (
        ("systemctl notice", ("systemctl", "--user", "daemon-reload")),
        ("systemctl notice", ("systemctl", "--user", "enable", *enable_args)),
    )


def _install_task_registration(
    spec: _TaskRegistrationSpec,
    runner: CommandRunner,
) -> dict[str, Any]:
    """Install OS scheduler files, register them, and roll back on failure."""
    warnings: list[str] = []
    snapshots: dict[Path, bytes | None] = {}
    had_prior = False
    if spec.register_commands:
        snapshots = _snapshot_files([item.path for item in spec.writes])
        had_prior = any(data is not None for data in snapshots.values())
        if spec.unload_before_overwrite and had_prior:
            for pre_cmd in spec.pre_overwrite_commands:
                _run_best_effort(runner, list(pre_cmd))

    _write_task_files(spec.writes)

    for notice_prefix, cmd in spec.register_commands:
        warn = _run_best_effort(runner, list(cmd))
        if warn:
            warnings.append(f"{notice_prefix}: {warn}")

    if warnings:
        _restore_files(snapshots)
        if spec.reload_prior_on_failure and had_prior:
            for _, reload_cmd in spec.register_commands:
                reload_warn = _run_best_effort(runner, list(reload_cmd))
                if reload_warn:
                    logger.debug(
                        "Best-effort %s rollback reload failed: %s",
                        spec.rollback_log_label or spec.backend,
                        reload_warn,
                    )
        status = "failed"
        enabled = (
            bool(spec.status_checker().get("enabled", False))
            if spec.recheck_status_on_failure and spec.status_checker is not None
            else False
        )
        registered = False
    else:
        status = spec.success_status
        enabled = True
        registered = True

    return {
        "status": status,
        "enabled": enabled,
        "registered": registered,
        **spec.extra_result,
        "platform": spec.platform,
        "backend": spec.backend,
        "path": str(spec.primary_path),
        "command": spec.command,
        "warnings": warnings,
    }


def _teardown_task_registration(
    *,
    platform: str | None,
    home_dir: Path | None,
    xdg_config_home: Path | None,
    runner: CommandRunner | None,
    status_label: str,
    launchd_idx: int,
    windows_task_name: str,
    systemd_primary_key: str,
    systemd_disable_args: Sequence[str],
    systemd_extra_keys: Sequence[str] = (),
    xdg_desktop_key: str | None = None,
) -> dict[str, Any]:
    """Remove a user-level OS scheduler registration across macOS, Windows, or Linux."""
    plat = _resolve_platform(platform)
    home = _resolve_home(home_dir)
    run_cmd = runner or _default_runner
    removed: list[str] = []
    warnings: list[str] = []
    extra: dict[str, Any] = {}

    if plat == "darwin":
        backend = "launchd"
        plist_path = _launchd_paths(home)[launchd_idx]
        if plist_path.exists():
            warn = _run_best_effort(
                run_cmd, ["launchctl", "unload", "-w", str(plist_path)]
            )
            if warn:
                warnings.append(f"launchctl unload notice: {warn}")
            with contextlib.suppress(OSError):
                plist_path.unlink()
                removed.append(str(plist_path))
    elif plat == "win32":
        backend = "task_scheduler"
        extra["task_name"] = windows_task_name
        xml_path = _windows_xml_paths()[launchd_idx]
        warn = _run_best_effort(
            run_cmd, ["schtasks", "/Delete", "/TN", windows_task_name, "/F"]
        )
        if warn and xml_path.exists():
            warnings.append(f"schtasks delete notice: {warn}")
        if xml_path.exists():
            with contextlib.suppress(OSError):
                xml_path.unlink()
                removed.append(str(xml_path))
    else:
        paths = _linux_paths(home, xdg_config_home)
        primary = paths[systemd_primary_key]
        had_systemd_action = False
        if primary.exists():
            warn = _run_best_effort(
                run_cmd, ["systemctl", "--user", "disable", *systemd_disable_args]
            )
            if warn:
                warnings.append(f"systemctl disable notice: {warn}")
            with contextlib.suppress(OSError):
                primary.unlink()
                removed.append(str(primary))
            had_systemd_action = True
        for key in systemd_extra_keys:
            extra_path = paths[key]
            if extra_path.exists():
                with contextlib.suppress(OSError):
                    extra_path.unlink()
                    removed.append(str(extra_path))
                    had_systemd_action = True
        if had_systemd_action:
            _run_best_effort(run_cmd, ["systemctl", "--user", "daemon-reload"])
        if xdg_desktop_key is not None and paths[xdg_desktop_key].exists():
            with contextlib.suppress(OSError):
                paths[xdg_desktop_key].unlink()
                removed.append(str(paths[xdg_desktop_key]))
        backend = (
            "systemd"
            if xdg_desktop_key is None or any("systemd" in p for p in removed)
            else "xdg"
        )

    return {
        "status": status_label,
        "enabled": False,
        "platform": plat,
        "backend": backend,
        **extra,
        "removed": removed,
        "warnings": warnings,
    }


def _status_dict(
    enabled: bool,
    platform: str,
    backend: str,
    path: Path,
    command: list[str] | None = None,
    schedule: _ScheduleTuple | None = None,
    **extra: Any,
) -> dict[str, Any]:
    result: dict[str, Any] = {"enabled": enabled}
    if schedule is not None:
        result.update(
            {"interval": schedule[0], "time": schedule[1], "day": schedule[2]}
        )
    result.update(
        {
            "platform": platform,
            "backend": backend,
            **extra,
            "path": str(path),
            "command": command,
        }
    )
    return result


def _inspect_launchd_status(
    plist_path: Path,
    plat: str,
    schedule_parser: Callable[[dict[str, Any]], _ScheduleTuple] | None = None,
) -> dict[str, Any]:
    """Inspect a macOS LaunchAgent plist for status, command, and optional schedule."""
    enabled = plist_path.exists()
    command: list[str] | None = None
    schedule: _ScheduleTuple | None = (None, None, None) if schedule_parser else None
    if enabled:
        with contextlib.suppress(OSError, ValueError, plistlib.InvalidFileException):
            parsed = plistlib.loads(plist_path.read_bytes())
            if isinstance(parsed, dict):
                if isinstance(parsed.get("ProgramArguments"), list):
                    command = [str(x) for x in parsed["ProgramArguments"]]
                if schedule_parser is not None:
                    schedule = schedule_parser(parsed)
    return _status_dict(enabled, plat, "launchd", plist_path, command, schedule)


def _inspect_windows_status(
    xml_path: Path,
    task_name: str,
    plat: str,
    runner: CommandRunner | None,
    schedule_parser: Callable[[Path], _ScheduleTuple] | None = None,
) -> dict[str, Any]:
    """Inspect a Windows Task Scheduler XML/task for status and optional schedule."""
    exists = xml_path.exists()
    enabled = exists or (
        runner is not None
        and _run_best_effort(runner, ["schtasks", "/Query", "/TN", task_name]) is None
    )
    schedule = (
        (schedule_parser(xml_path) if exists else (None, None, None))
        if schedule_parser is not None
        else None
    )
    return _status_dict(
        enabled, plat, "task_scheduler", xml_path, None, schedule, task_name=task_name
    )


def _inspect_linux_status(
    primary_path: Path,
    plat: str,
    *,
    service_path: Path | None = None,
    xdg_desktop_path: Path | None = None,
    schedule_parser: Callable[[Path], _ScheduleTuple] | None = None,
) -> dict[str, Any]:
    """Inspect Linux systemd (and optional XDG) units for status and schedule."""
    if primary_path.exists():
        exec_source = service_path if service_path is not None else primary_path
        exec_cmd = (
            _extract_key_value(exec_source, "ExecStart=")
            if exec_source.exists()
            else None
        )
        extra = {"service_path": str(service_path)} if service_path is not None else {}
        schedule = schedule_parser(primary_path) if schedule_parser else None
        return _status_dict(
            True,
            plat,
            "systemd",
            primary_path,
            shlex.split(exec_cmd) if exec_cmd else None,
            schedule,
            **extra,
        )
    if xdg_desktop_path is not None and xdg_desktop_path.exists():
        exec_cmd = _extract_key_value(xdg_desktop_path, "Exec=")
        return _status_dict(
            True,
            plat,
            "xdg",
            xdg_desktop_path,
            shlex.split(exec_cmd) if exec_cmd else None,
        )
    backend = (
        _select_linux_autostart_backend("auto")
        if xdg_desktop_path is not None
        else "systemd"
    )
    schedule = (None, None, None) if schedule_parser is not None else None
    return _status_dict(False, plat, backend, primary_path, None, schedule)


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
    command = build_cli_command(
        ["daemon", "start", "--all"],
        settings_file=_resolve_settings_file(settings, settings_file),
        packaged=packaged,
        executable=executable,
    )

    if plat == "darwin":
        plist_path, _ = _launchd_paths(home)
        content = render_launchd_autostart_plist(
            command, working_dir=str(home), log_dir=get_daemons_dir(create=True)
        )
        spec = _TaskRegistrationSpec(
            plat,
            "launchd",
            plist_path,
            command,
            (_FileWrite(plist_path, content),),
            (("launchctl load notice", ("launchctl", "load", "-w", str(plist_path))),),
        )
    elif plat == "win32":
        xml_path, _ = _windows_xml_paths()
        xml_content = render_windows_autostart_xml(command, working_dir=str(home))
        spec = _TaskRegistrationSpec(
            plat,
            "task_scheduler",
            xml_path,
            command,
            (_FileWrite(xml_path, xml_content, "utf-16"),),
            (
                (
                    "schtasks notice",
                    _schtasks_create_cmd(WINDOWS_AUTOSTART_TASK, xml_path),
                ),
            ),
            extra_result={"task_name": WINDOWS_AUTOSTART_TASK},
        )
    else:
        paths = _linux_paths(home, xdg_config_home)
        if _select_linux_autostart_backend(backend) == "systemd":
            unit_path = paths["systemd_autostart"]
            svc = render_systemd_autostart_service(command, working_dir=str(home))
            spec = _TaskRegistrationSpec(
                plat,
                "systemd",
                unit_path,
                command,
                (_FileWrite(unit_path, svc, "utf-8"),),
                _systemd_enable_cmds(SYSTEMD_AUTOSTART_SERVICE),
            )
        else:
            desktop_path = paths["xdg_autostart"]
            spec = _TaskRegistrationSpec(
                plat,
                "xdg",
                desktop_path,
                command,
                (
                    _FileWrite(
                        desktop_path, render_xdg_autostart_desktop(command), "utf-8"
                    ),
                ),
            )

    return _install_task_registration(spec, runner or _default_runner)


def disable_autostart(
    *,
    platform: str | None = None,
    home_dir: Path | None = None,
    xdg_config_home: Path | None = None,
    runner: CommandRunner | None = None,
) -> dict[str, Any]:
    """Remove any user-level OS login startup entry for Sortify."""
    return _teardown_task_registration(
        platform=platform,
        home_dir=home_dir,
        xdg_config_home=xdg_config_home,
        runner=runner,
        status_label="disabled",
        launchd_idx=0,
        windows_task_name=WINDOWS_AUTOSTART_TASK,
        systemd_primary_key="systemd_autostart",
        systemd_disable_args=(SYSTEMD_AUTOSTART_SERVICE,),
        xdg_desktop_key="xdg_autostart",
    )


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
        return _inspect_launchd_status(_launchd_paths(home)[0], plat)
    if plat == "win32":
        return _inspect_windows_status(
            _windows_xml_paths()[0], WINDOWS_AUTOSTART_TASK, plat, runner
        )
    paths = _linux_paths(home, xdg_config_home)
    return _inspect_linux_status(
        paths["systemd_autostart"], plat, xdg_desktop_path=paths["xdg_autostart"]
    )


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
    plat = _resolve_platform(platform)
    home = _resolve_home(home_dir)
    command = build_cli_command(
        ["daemon", "run-all"],
        settings_file=_resolve_settings_file(settings, settings_file),
        packaged=packaged,
        executable=executable,
    )
    schedule_extra: dict[str, Any] = {
        "interval": norm_interval,
        "time": f"{hour:02d}:{minute:02d}",
        "day": norm_day,
    }
    pre_cmds: tuple[tuple[str, ...], ...] = ()

    if plat == "darwin":
        _, primary_path = _launchd_paths(home)
        content = render_launchd_schedule_plist(
            command,
            interval=norm_interval,
            hour=hour,
            minute=minute,
            day=norm_day,
            working_dir=str(home),
            log_dir=get_daemons_dir(create=True),
        )
        backend_name, rollback_label = "launchd", "launchd schedule"
        writes: tuple[_FileWrite, ...] = (_FileWrite(primary_path, content),)
        reg_cmds: tuple[tuple[str, tuple[str, ...]], ...] = (
            ("launchctl load notice", ("launchctl", "load", "-w", str(primary_path))),
        )
        pre_cmds = (("launchctl", "unload", "-w", str(primary_path)),)
        extra_result = schedule_extra
    elif plat == "win32":
        _, primary_path = _windows_xml_paths()
        xml_content = render_windows_schedule_xml(
            command,
            interval=norm_interval,
            hour=hour,
            minute=minute,
            day=norm_day,
            working_dir=str(home),
        )
        backend_name, rollback_label = "task_scheduler", "Task Scheduler"
        writes = (_FileWrite(primary_path, xml_content, "utf-16"),)
        reg_cmds = (
            (
                "schtasks notice",
                _schtasks_create_cmd(WINDOWS_SCHEDULE_TASK, primary_path),
            ),
        )
        extra_result = {**schedule_extra, "task_name": WINDOWS_SCHEDULE_TASK}
    else:
        paths = _linux_paths(home, xdg_config_home)
        service_path = paths["systemd_schedule_service"]
        primary_path = paths["systemd_schedule_timer"]
        backend_name, rollback_label = "systemd", "systemd schedule"
        writes = (
            _FileWrite(
                service_path,
                render_systemd_schedule_service(command, working_dir=str(home)),
                "utf-8",
            ),
            _FileWrite(
                primary_path,
                render_systemd_schedule_timer(
                    interval=norm_interval, hour=hour, minute=minute, day=norm_day
                ),
                "utf-8",
            ),
        )
        reg_cmds = _systemd_enable_cmds("--now", SYSTEMD_SCHEDULE_TIMER)
        extra_result = {**schedule_extra, "service_path": str(service_path)}

    spec = _TaskRegistrationSpec(
        platform=plat,
        backend=backend_name,
        primary_path=primary_path,
        command=command,
        writes=writes,
        register_commands=reg_cmds,
        pre_overwrite_commands=pre_cmds,
        success_status="scheduled",
        extra_result=extra_result,
        unload_before_overwrite=bool(pre_cmds),
        reload_prior_on_failure=True,
        recheck_status_on_failure=True,
        status_checker=lambda: get_schedule_status(
            platform=plat, home_dir=home, xdg_config_home=xdg_config_home
        ),
        rollback_log_label=rollback_label,
    )
    return _install_task_registration(spec, runner or _default_runner)


def clear_schedule(
    *,
    platform: str | None = None,
    home_dir: Path | None = None,
    xdg_config_home: Path | None = None,
    runner: CommandRunner | None = None,
) -> dict[str, Any]:
    """Remove any user-level OS scheduled sweep timer for Sortify."""
    return _teardown_task_registration(
        platform=platform,
        home_dir=home_dir,
        xdg_config_home=xdg_config_home,
        runner=runner,
        status_label="cleared",
        launchd_idx=1,
        windows_task_name=WINDOWS_SCHEDULE_TASK,
        systemd_primary_key="systemd_schedule_timer",
        systemd_disable_args=("--now", SYSTEMD_SCHEDULE_TIMER),
        systemd_extra_keys=("systemd_schedule_service",),
    )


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
        return _inspect_launchd_status(
            plist_path, plat, schedule_parser=_parse_schedule_from_launchd
        )
    if plat == "win32":
        _, xml_path = _windows_xml_paths()
        return _inspect_windows_status(
            xml_path,
            WINDOWS_SCHEDULE_TASK,
            plat,
            runner,
            schedule_parser=_parse_schedule_from_windows_xml,
        )

    paths = _linux_paths(home, xdg_config_home)
    return _inspect_linux_status(
        paths["systemd_schedule_timer"],
        plat,
        service_path=paths["systemd_schedule_service"],
        schedule_parser=_parse_schedule_from_systemd_timer,
    )
