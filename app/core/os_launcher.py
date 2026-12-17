"""Cross-platform OS file open and file manager reveal launcher utilities."""

from __future__ import annotations

import base64
import contextlib
import logging
import os
import shutil
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from app.core.env_helper import (
    get_cleaned_env,
    get_subprocess_startupinfo,
    run_background_process,
)
from app.core.path_utils import scrub_user_home_paths
from app.core.text_utils import sanitize_secret_patterns

logger = logging.getLogger(__name__)

WhichFn = Callable[..., str | None]
PopenFn = Callable[..., Any]
StartfileFn = Callable[[str], Any]
RunnerFn = Callable[..., Any]
ClockFn = Callable[[], float]

_LINUX_DBUS_REVEAL_TIMEOUT_SECONDS = 2.0
_DESKTOP_NOTIFICATION_TIMEOUT_SECONDS = 3.0
_DESKTOP_NOTIFICATION_RATE_LIMIT_SECONDS = 30.0
_DESKTOP_NOTIFICATION_MAX_TITLE_LENGTH = 120
_DESKTOP_NOTIFICATION_MAX_BODY_LENGTH = 280
_DESKTOP_NOTIFICATION_MAX_TRACKED_KEYS = 512

_SEVERITY_RANK: dict[str, int] = {
    "info": 10,
    "positive": 10,
    "success": 10,
    "warning": 20,
    "warn": 20,
    "quarantined": 20,
    "error": 30,
    "negative": 30,
    "critical": 30,
}


@dataclass(frozen=True)
class LaunchResult:
    """Structured outcome returned by OS open and reveal launcher helpers."""

    ok: bool
    message: str
    error_code: str | None = None
    target_path: str | None = None
    command: tuple[str, ...] | None = None


def _resolve_existing_path(
    path: str | os.PathLike[str] | None, action_verb: str
) -> tuple[str | None, LaunchResult | None]:
    """Validate and resolve a target path on disk before launching."""
    if path is None:
        return None, LaunchResult(
            ok=False,
            error_code="missing_path",
            message=f"Cannot {action_verb}: no path provided.",
        )

    raw = os.fspath(path).strip()
    if not raw:
        return None, LaunchResult(
            ok=False,
            error_code="missing_path",
            message=f"Cannot {action_verb}: no path provided.",
        )

    resolved = os.path.abspath(raw)
    if not os.path.exists(resolved):
        return None, LaunchResult(
            ok=False,
            error_code="missing_path",
            message=f"Cannot {action_verb}: path does not exist ({resolved}).",
            target_path=resolved,
        )

    return resolved, None


def _build_detached_popen_kwargs(
    target_platform: str, cleaned_env: dict[str, str]
) -> dict[str, Any]:
    """Build subprocess.Popen keyword arguments for detached, stdio-isolated launches."""
    kwargs: dict[str, Any] = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "env": cleaned_env,
    }
    if target_platform == "win32":
        startupinfo = get_subprocess_startupinfo()
        if startupinfo is not None:
            kwargs["startupinfo"] = startupinfo
        creationflags = (
            getattr(subprocess, "DETACHED_PROCESS", 0)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            | getattr(subprocess, "CREATE_NO_WINDOW", 0)
        )
        if creationflags:
            kwargs["creationflags"] = creationflags
    else:
        kwargs["start_new_session"] = True
        kwargs["close_fds"] = True
    return kwargs


def _has_linux_desktop_display(env: Mapping[str, str]) -> bool:
    """Return True when X11 or Wayland display environment variables are populated."""
    return bool(
        (env.get("DISPLAY") or "").strip() or (env.get("WAYLAND_DISPLAY") or "").strip()
    )


def _spawn_detached(
    cmd: list[str],
    *,
    target_platform: str,
    cleaned_env: dict[str, str],
    resolved_path: str,
    success_message: str,
    popen_fn: PopenFn,
) -> LaunchResult:
    """Spawn an external launcher command detached with stdio redirected to DEVNULL."""
    popen_kwargs = _build_detached_popen_kwargs(target_platform, cleaned_env)
    try:
        popen_fn(cmd, **popen_kwargs)
    except (OSError, ValueError) as exc:
        return LaunchResult(
            ok=False,
            error_code="launch_failed",
            message=f"Failed to launch external application: {exc}",
            target_path=resolved_path,
            command=tuple(cmd),
        )
    return LaunchResult(
        ok=True,
        message=success_message,
        target_path=resolved_path,
        command=tuple(cmd),
    )


def _run_dbus_reveal(
    *,
    resolved_path: str,
    display_name: str,
    cleaned_env: dict[str, str],
    popen_fn: PopenFn,
) -> LaunchResult:
    """Invoke org.freedesktop.FileManager1.ShowItems and verify reply within a short timeout."""
    file_uri = Path(resolved_path).as_uri().replace(",", "%2C")
    dbus_cmd = [
        "dbus-send",
        "--session",
        "--print-reply",
        "--dest=org.freedesktop.FileManager1",
        "--type=method_call",
        "/org/freedesktop/FileManager1",
        "org.freedesktop.FileManager1.ShowItems",
        f"array:string:{file_uri}",
        "string:",
    ]
    try:
        proc = popen_fn(
            dbus_cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            env=cleaned_env,
            close_fds=True,
        )
    except (OSError, ValueError) as exc:
        return LaunchResult(
            ok=False,
            error_code="launch_failed",
            message=f"Failed to launch 'dbus-send': {exc}",
            target_path=resolved_path,
            command=tuple(dbus_cmd),
        )

    try:
        _, stderr_data = proc.communicate(timeout=_LINUX_DBUS_REVEAL_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
        with contextlib.suppress(OSError):
            proc.kill()
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            proc.communicate(timeout=0.5)
        return LaunchResult(
            ok=False,
            error_code="dbus_timeout",
            message=(
                "Timed out waiting for D-Bus file manager reply after "
                f"{_LINUX_DBUS_REVEAL_TIMEOUT_SECONDS:g}s."
            ),
            target_path=resolved_path,
            command=tuple(dbus_cmd),
        )
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        return LaunchResult(
            ok=False,
            error_code="launch_failed",
            message=f"D-Bus file manager reveal failed: {exc}",
            target_path=resolved_path,
            command=tuple(dbus_cmd),
        )

    if proc.returncode == 0:
        return LaunchResult(
            ok=True,
            message=f"Revealed '{display_name}' in file manager.",
            target_path=resolved_path,
            command=tuple(dbus_cmd),
        )

    detail = ""
    if isinstance(stderr_data, bytes):
        detail = stderr_data.decode("utf-8", errors="replace").strip()
    elif isinstance(stderr_data, str):
        detail = stderr_data.strip()
    reason = detail or f"exit code {proc.returncode}"
    return LaunchResult(
        ok=False,
        error_code="dbus_failed",
        message=f"D-Bus file manager reveal failed ({reason}).",
        target_path=resolved_path,
        command=tuple(dbus_cmd),
    )


def open_path_externally(
    path: str | os.PathLike[str] | None,
    *,
    platform: str | None = None,
    env: Mapping[str, str] | None = None,
    which: WhichFn | None = None,
    popen: PopenFn | None = None,
    startfile: StartfileFn | None = None,
) -> LaunchResult:
    """Open a file or folder in the operating system's default application.

    Parameters
    ----------
    path : str or os.PathLike or None
        Target file or directory path to open.
    platform : str, optional
        Platform override (defaults to ``sys.platform``).
    env : Mapping[str, str], optional
        Base environment dictionary to sanitize via ``get_cleaned_env``.
    which : callable, optional
        Executable lookup function (defaults to ``shutil.which``).
    popen : callable, optional
        Subprocess launcher function (defaults to ``subprocess.Popen``).
    startfile : callable, optional
        Windows ``os.startfile`` callable override.

    Returns
    -------
    LaunchResult
        Structured outcome describing success or the specific failure reason.
    """
    resolved_path, err = _resolve_existing_path(path, "open")
    if err is not None or resolved_path is None:
        return err or LaunchResult(
            ok=False,
            error_code="missing_path",
            message="Cannot open: no path provided.",
        )

    target_platform = platform or sys.platform
    cleaned_env = get_cleaned_env(dict(env) if env is not None else None)
    search_path = cleaned_env.get("PATH")
    which_fn = which or shutil.which
    popen_fn = popen or subprocess.Popen
    display_name = os.path.basename(resolved_path) or resolved_path

    if target_platform == "darwin":
        if which_fn("open", path=search_path) is None:
            return LaunchResult(
                ok=False,
                error_code="missing_launcher",
                message="Cannot open file: macOS 'open' launcher was not found on PATH.",
                target_path=resolved_path,
            )
        return _spawn_detached(
            ["open", resolved_path],
            target_platform=target_platform,
            cleaned_env=cleaned_env,
            resolved_path=resolved_path,
            success_message=f"Opened '{display_name}' in default application.",
            popen_fn=popen_fn,
        )

    if target_platform == "win32":
        norm_path = os.path.normpath(resolved_path)
        startfile_fn = startfile or getattr(os, "startfile", None)
        if not callable(startfile_fn):
            return LaunchResult(
                ok=False,
                error_code="missing_launcher",
                message="Cannot open file: Windows os.startfile is unavailable.",
                target_path=norm_path,
            )
        try:
            startfile_fn(norm_path)
        except (OSError, ValueError) as exc:
            return LaunchResult(
                ok=False,
                error_code="launch_failed",
                message=f"Failed to open '{display_name}': {exc}",
                target_path=norm_path,
            )
        return LaunchResult(
            ok=True,
            message=f"Opened '{display_name}' in default application.",
            target_path=norm_path,
        )

    if target_platform.startswith("linux"):
        if not _has_linux_desktop_display(cleaned_env):
            return LaunchResult(
                ok=False,
                error_code="headless_session",
                message=(
                    "Cannot open file externally: no desktop session detected "
                    "(DISPLAY and WAYLAND_DISPLAY are unset)."
                ),
                target_path=resolved_path,
            )
        if which_fn("xdg-open", path=search_path) is None:
            return LaunchResult(
                ok=False,
                error_code="missing_launcher",
                message="Cannot open file: 'xdg-open' launcher was not found on PATH.",
                target_path=resolved_path,
            )
        return _spawn_detached(
            ["xdg-open", resolved_path],
            target_platform=target_platform,
            cleaned_env=cleaned_env,
            resolved_path=resolved_path,
            success_message=f"Opened '{display_name}' in default application.",
            popen_fn=popen_fn,
        )

    return LaunchResult(
        ok=False,
        error_code="unsupported_platform",
        message=f"Cannot open file: unsupported platform '{target_platform}'.",
        target_path=resolved_path,
    )


def reveal_path_in_file_manager(
    path: str | os.PathLike[str] | None,
    *,
    platform: str | None = None,
    env: Mapping[str, str] | None = None,
    which: WhichFn | None = None,
    popen: PopenFn | None = None,
) -> LaunchResult:
    """Reveal a file or folder in the operating system's file manager.

    Parameters
    ----------
    path : str or os.PathLike or None
        Target file or directory path to reveal.
    platform : str, optional
        Platform override (defaults to ``sys.platform``).
    env : Mapping[str, str], optional
        Base environment dictionary to sanitize via ``get_cleaned_env``.
    which : callable, optional
        Executable lookup function (defaults to ``shutil.which``).
    popen : callable, optional
        Subprocess launcher function (defaults to ``subprocess.Popen``).

    Returns
    -------
    LaunchResult
        Structured outcome describing success or the specific failure reason.
    """
    resolved_path, err = _resolve_existing_path(path, "reveal")
    if err is not None or resolved_path is None:
        return err or LaunchResult(
            ok=False,
            error_code="missing_path",
            message="Cannot reveal: no path provided.",
        )

    target_platform = platform or sys.platform
    cleaned_env = get_cleaned_env(dict(env) if env is not None else None)
    search_path = cleaned_env.get("PATH")
    which_fn = which or shutil.which
    popen_fn = popen or subprocess.Popen
    display_name = os.path.basename(resolved_path) or resolved_path

    if target_platform == "darwin":
        if which_fn("open", path=search_path) is None:
            return LaunchResult(
                ok=False,
                error_code="missing_launcher",
                message="Cannot reveal item: macOS 'open' launcher was not found on PATH.",
                target_path=resolved_path,
            )
        return _spawn_detached(
            ["open", "-R", resolved_path],
            target_platform=target_platform,
            cleaned_env=cleaned_env,
            resolved_path=resolved_path,
            success_message=f"Revealed '{display_name}' in Finder.",
            popen_fn=popen_fn,
        )

    if target_platform == "win32":
        norm_path = os.path.normpath(resolved_path)
        if which_fn("explorer", path=search_path) is None:
            return LaunchResult(
                ok=False,
                error_code="missing_launcher",
                message="Cannot reveal item: Windows 'explorer' was not found on PATH.",
                target_path=norm_path,
            )
        return _spawn_detached(
            ["explorer", f"/select,{norm_path}"],
            target_platform=target_platform,
            cleaned_env=cleaned_env,
            resolved_path=norm_path,
            success_message=f"Revealed '{display_name}' in File Explorer.",
            popen_fn=popen_fn,
        )

    if target_platform.startswith("linux"):
        if not _has_linux_desktop_display(cleaned_env):
            return LaunchResult(
                ok=False,
                error_code="headless_session",
                message=(
                    "Cannot reveal in file manager: no desktop session detected "
                    "(DISPLAY and WAYLAND_DISPLAY are unset)."
                ),
                target_path=resolved_path,
            )

        dbus_error: LaunchResult | None = None
        if which_fn("dbus-send", path=search_path) is not None:
            dbus_result = _run_dbus_reveal(
                resolved_path=resolved_path,
                display_name=display_name,
                cleaned_env=cleaned_env,
                popen_fn=popen_fn,
            )
            if dbus_result.ok:
                return dbus_result
            dbus_error = dbus_result

        if which_fn("xdg-open", path=search_path) is None:
            if dbus_error is not None:
                return LaunchResult(
                    ok=False,
                    error_code="launch_failed",
                    message=(
                        f"Cannot reveal '{display_name}': {dbus_error.message} "
                        "Fallback 'xdg-open' launcher was not found on PATH."
                    ),
                    target_path=resolved_path,
                    command=dbus_error.command,
                )
            return LaunchResult(
                ok=False,
                error_code="missing_launcher",
                message=(
                    "Cannot reveal item: neither 'dbus-send' nor 'xdg-open' "
                    "was found on PATH."
                ),
                target_path=resolved_path,
            )

        parent_dir = (
            resolved_path
            if os.path.isdir(resolved_path)
            else (os.path.dirname(resolved_path) or resolved_path)
        )
        xdg_result = _spawn_detached(
            ["xdg-open", parent_dir],
            target_platform=target_platform,
            cleaned_env=cleaned_env,
            resolved_path=parent_dir,
            success_message=f"Opened folder for '{display_name}' in file manager.",
            popen_fn=popen_fn,
        )
        if xdg_result.ok or dbus_error is None:
            return xdg_result
        return LaunchResult(
            ok=False,
            error_code=xdg_result.error_code or "launch_failed",
            message=(
                f"Cannot reveal '{display_name}': {dbus_error.message} "
                f"{xdg_result.message}"
            ),
            target_path=resolved_path,
            command=xdg_result.command,
        )

    return LaunchResult(
        ok=False,
        error_code="unsupported_platform",
        message=f"Cannot reveal item: unsupported platform '{target_platform}'.",
        target_path=resolved_path,
    )


@dataclass(frozen=True)
class DesktopNotificationResult:
    """Structured outcome returned by the cross-platform OS desktop notification dispatcher."""

    dispatched: bool
    reason: str
    title: str
    message: str
    severity: str
    command: tuple[str, ...] | None = None


def normalize_notification_severity(severity: str | None) -> str:
    """Normalize arbitrary notification severity labels into 'info', 'warning', or 'error'."""
    raw = str(severity or "info").strip().lower()
    if raw in ("error", "negative", "critical", "failed"):
        return "error"
    if raw in ("warning", "warn", "quarantined"):
        return "warning"
    return "info"


def sanitize_desktop_notification_text(
    text: Any,
    *,
    max_length: int = _DESKTOP_NOTIFICATION_MAX_BODY_LENGTH,
) -> str:
    """Sanitize and bound desktop alert text using secret and home-path scrubbers."""
    if text is None:
        return ""
    raw = str(text)
    if not raw:
        return ""
    scrubbed = sanitize_secret_patterns(scrub_user_home_paths(raw))
    collapsed = " ".join(scrubbed.replace("\x00", " ").split())
    if max_length > 3 and len(collapsed) > max_length:
        return collapsed[: max_length - 3].rstrip() + "..."
    return collapsed[:max_length] if max_length > 0 else ""


def is_desktop_notification_allowed(
    settings: Any | None,
    severity: str = "warning",
) -> tuple[bool, str]:
    """Check whether desktop alerts are enabled in settings and pass the severity threshold."""
    if settings is not None:
        enabled = getattr(settings, "DAEMON_DESKTOP_NOTIFICATIONS_ENABLED", True)
        if enabled is False:
            return False, "disabled"
        raw_level = getattr(settings, "DAEMON_DESKTOP_NOTIFICATION_LEVEL", "warning")
    else:
        raw_level = "warning"

    norm_severity = normalize_notification_severity(severity)
    norm_level = normalize_notification_severity(str(raw_level or "warning"))
    if _SEVERITY_RANK.get(norm_severity, 10) < _SEVERITY_RANK.get(norm_level, 20):
        return False, "filtered_by_level"
    return True, "allowed"


class DesktopNotificationRateLimiter:
    """Thread-safe per-(folder, event_type) cooldown rate limiter for OS desktop alerts."""

    def __init__(
        self,
        cooldown_seconds: float = _DESKTOP_NOTIFICATION_RATE_LIMIT_SECONDS,
        *,
        clock: ClockFn | None = None,
        max_keys: int = _DESKTOP_NOTIFICATION_MAX_TRACKED_KEYS,
    ) -> None:
        self._cooldown_seconds = max(0.0, float(cooldown_seconds))
        self._clock: ClockFn = clock or time.monotonic
        self._max_keys = max(1, int(max_keys))
        self._lock = threading.Lock()
        self._last_sent: dict[tuple[str, str], float] = {}

    @staticmethod
    def _make_key(folder: str | None, event_type: str | None) -> tuple[str, str]:
        norm_folder = (
            os.path.normcase(os.path.abspath(folder.strip()))
            if isinstance(folder, str) and folder.strip()
            else ""
        )
        norm_event = str(event_type or "general").strip().lower() or "general"
        return (norm_folder, norm_event)

    def allow(
        self,
        folder: str | None,
        event_type: str | None,
        *,
        cooldown_seconds: float | None = None,
    ) -> bool:
        """Return True and record the timestamp if this (folder, event_type) may fire now."""
        window = (
            self._cooldown_seconds
            if cooldown_seconds is None
            else max(0.0, float(cooldown_seconds))
        )
        if window <= 0.0:
            return True
        key = self._make_key(folder, event_type)
        now = self._clock()
        with self._lock:
            last = self._last_sent.get(key)
            if last is not None and (now - last) < window:
                return False
            self._last_sent[key] = now
            if len(self._last_sent) > self._max_keys:
                cutoff = now - window
                stale = [k for k, ts in self._last_sent.items() if ts < cutoff]
                for stale_key in stale:
                    self._last_sent.pop(stale_key, None)
                if len(self._last_sent) > self._max_keys:
                    oldest_key = min(self._last_sent, key=self._last_sent.__getitem__)
                    self._last_sent.pop(oldest_key, None)
            return True

    def reset(self) -> None:
        """Clear all recorded rate-limit timestamps."""
        with self._lock:
            self._last_sent.clear()


_DEFAULT_DESKTOP_RATE_LIMITER = DesktopNotificationRateLimiter()


def reset_desktop_notification_rate_limiter() -> None:
    """Reset the shared desktop notification rate limiter (useful for tests)."""
    _DEFAULT_DESKTOP_RATE_LIMITER.reset()


def build_macos_notification_command(
    title: str,
    message: str,
    *,
    severity: str = "info",
) -> list[str]:
    """Build an ``osascript`` command passing title and message safely via argv."""
    clean_title = (
        sanitize_desktop_notification_text(
            title, max_length=_DESKTOP_NOTIFICATION_MAX_TITLE_LENGTH
        )
        or "Sortify"
    )
    clean_message = sanitize_desktop_notification_text(
        message, max_length=_DESKTOP_NOTIFICATION_MAX_BODY_LENGTH
    )
    _ = normalize_notification_severity(severity)
    script = (
        "on run argv\n"
        "    display notification (item 2 of argv) with title (item 1 of argv)\n"
        "end run"
    )
    return ["osascript", "-e", script, "--", clean_title, clean_message]


def build_linux_notification_command(
    title: str,
    message: str,
    *,
    severity: str = "info",
) -> list[str]:
    """Build a ``notify-send`` command with urgency mapped from notification severity."""
    clean_title = (
        sanitize_desktop_notification_text(
            title, max_length=_DESKTOP_NOTIFICATION_MAX_TITLE_LENGTH
        )
        or "Sortify"
    )
    clean_message = sanitize_desktop_notification_text(
        message, max_length=_DESKTOP_NOTIFICATION_MAX_BODY_LENGTH
    )
    norm_sev = normalize_notification_severity(severity)
    if norm_sev == "error":
        urgency = "critical"
    elif norm_sev == "warning":
        urgency = "normal"
    else:
        urgency = "low"
    return [
        "notify-send",
        "--app-name=Sortify",
        f"--urgency={urgency}",
        "--",
        clean_title,
        clean_message,
    ]


def build_windows_notification_command(
    title: str,
    message: str,
    *,
    severity: str = "info",
    executable: str = "powershell",
) -> list[str]:
    """Build a PowerShell toast command using Base64 UTF-8 payloads matching native_dialog.py."""
    clean_title = (
        sanitize_desktop_notification_text(
            title, max_length=_DESKTOP_NOTIFICATION_MAX_TITLE_LENGTH
        )
        or "Sortify"
    )
    clean_message = sanitize_desktop_notification_text(
        message, max_length=_DESKTOP_NOTIFICATION_MAX_BODY_LENGTH
    )
    norm_sev = normalize_notification_severity(severity)
    title_b64 = base64.b64encode(clean_title.encode("utf-8")).decode("ascii")
    body_b64 = base64.b64encode(clean_message.encode("utf-8")).decode("ascii")
    tip_icon = (
        "Error"
        if norm_sev == "error"
        else ("Warning" if norm_sev == "warning" else "Info")
    )
    ps_script = (
        f"$title = [System.Text.Encoding]::UTF8.GetString([System.Convert]::FromBase64String('{title_b64}')); "
        f"$body = [System.Text.Encoding]::UTF8.GetString([System.Convert]::FromBase64String('{body_b64}')); "
        "$dispatched = $false; "
        "try { "
        "  [Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] | Out-Null; "
        "  [Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime] | Out-Null; "
        "  $escTitle = [System.Security.SecurityElement]::Escape($title); "
        "  $escBody = [System.Security.SecurityElement]::Escape($body); "
        '  $xmlStr = "<toast><visual><binding template=`"ToastText02`"><text id=`"1`">$escTitle</text><text id=`"2`">$escBody</text></binding></visual></toast>"; '
        "  $xml = New-Object Windows.Data.Xml.Dom.XmlDocument; "
        "  $xml.LoadXml($xmlStr); "
        "  $toast = [Windows.UI.Notifications.ToastNotification]::new($xml); "
        "  [Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier('Sortify').Show($toast); "
        "  $dispatched = $true; "
        "} catch {} "
        "if (-not $dispatched) { "
        "  try { "
        "    Add-Type -AssemblyName System.Windows.Forms; "
        "    $ni = New-Object System.Windows.Forms.NotifyIcon; "
        "    $ni.Icon = [System.Drawing.SystemIcons]::Information; "
        "    $ni.Visible = $true; "
        f"    $ni.ShowBalloonTip(3000, $title, $body, [System.Windows.Forms.ToolTipIcon]::{tip_icon}); "
        "    Start-Sleep -Milliseconds 250; "
        "    $ni.Dispose(); "
        "  } catch {} "
        "}"
    )
    return [
        executable,
        "-NoProfile",
        "-NonInteractive",
        "-ExecutionPolicy",
        "Bypass",
        "-Command",
        ps_script,
    ]


def dispatch_desktop_notification(
    title: str,
    message: str,
    *,
    severity: str = "warning",
    settings: Any | None = None,
    folder: str | None = None,
    event_type: str | None = None,
    timeout: float = _DESKTOP_NOTIFICATION_TIMEOUT_SECONDS,
    async_dispatch: bool = True,
    rate_limiter: DesktopNotificationRateLimiter | None = None,
    cooldown_seconds: float | None = None,
    platform: str | None = None,
    env: Mapping[str, str] | None = None,
    which_fn: WhichFn = shutil.which,
    runner: RunnerFn | None = None,
) -> DesktopNotificationResult:
    """Dispatch a sanitized, rate-limited native OS desktop notification with silent headless fallback.

    Runs asynchronously in a daemon thread by default with a short timeout so missing
    binaries, headless sessions, or slow notification daemons never block triage workers.
    """
    norm_sev = normalize_notification_severity(severity)
    clean_title = (
        sanitize_desktop_notification_text(
            title, max_length=_DESKTOP_NOTIFICATION_MAX_TITLE_LENGTH
        )
        or "Sortify"
    )
    clean_message = sanitize_desktop_notification_text(
        message, max_length=_DESKTOP_NOTIFICATION_MAX_BODY_LENGTH
    )

    allowed, policy_reason = is_desktop_notification_allowed(settings, norm_sev)
    if not allowed:
        return DesktopNotificationResult(
            dispatched=False,
            reason=policy_reason,
            title=clean_title,
            message=clean_message,
            severity=norm_sev,
        )

    limiter = (
        rate_limiter if rate_limiter is not None else _DEFAULT_DESKTOP_RATE_LIMITER
    )
    if not limiter.allow(folder, event_type, cooldown_seconds=cooldown_seconds):
        return DesktopNotificationResult(
            dispatched=False,
            reason="rate_limited",
            title=clean_title,
            message=clean_message,
            severity=norm_sev,
        )

    target_platform = (platform or sys.platform).lower()
    cleaned_env = dict(env) if env is not None else get_cleaned_env()
    search_path = cleaned_env.get("PATH")

    cmd: list[str]
    if target_platform == "darwin":
        if which_fn("osascript", path=search_path) is None:
            return DesktopNotificationResult(
                dispatched=False,
                reason="missing_binary",
                title=clean_title,
                message=clean_message,
                severity=norm_sev,
            )
        cmd = build_macos_notification_command(
            clean_title, clean_message, severity=norm_sev
        )
    elif target_platform.startswith("linux"):
        if not _has_linux_desktop_display(cleaned_env):
            return DesktopNotificationResult(
                dispatched=False,
                reason="headless",
                title=clean_title,
                message=clean_message,
                severity=norm_sev,
            )
        if which_fn("notify-send", path=search_path) is None:
            return DesktopNotificationResult(
                dispatched=False,
                reason="missing_binary",
                title=clean_title,
                message=clean_message,
                severity=norm_sev,
            )
        cmd = build_linux_notification_command(
            clean_title, clean_message, severity=norm_sev
        )
    elif target_platform == "win32":
        ps_exe = (
            "powershell"
            if which_fn("powershell", path=search_path) is not None
            else ("pwsh" if which_fn("pwsh", path=search_path) is not None else None)
        )
        if ps_exe is None:
            return DesktopNotificationResult(
                dispatched=False,
                reason="missing_binary",
                title=clean_title,
                message=clean_message,
                severity=norm_sev,
            )
        cmd = build_windows_notification_command(
            clean_title,
            clean_message,
            severity=norm_sev,
            executable=ps_exe,
        )
    else:
        return DesktopNotificationResult(
            dispatched=False,
            reason="unsupported_platform",
            title=clean_title,
            message=clean_message,
            severity=norm_sev,
        )

    effective_runner: RunnerFn = runner or run_background_process
    safe_timeout = max(0.2, float(timeout))
    startupinfo = get_subprocess_startupinfo() if target_platform == "win32" else None

    def _execute() -> bool:
        try:
            res = effective_runner(
                cmd,
                sandbox=False,
                capture_output=True,
                text=True,
                env=cleaned_env,
                startupinfo=startupinfo,
                timeout=safe_timeout,
            )
            returncode = getattr(res, "returncode", 0)
            if returncode != 0:
                logger.debug(
                    "Desktop notification command exited with code %s", returncode
                )
                return False
            return True
        except (OSError, subprocess.SubprocessError, ValueError, RuntimeError) as exc:
            logger.debug("Desktop notification dispatch skipped: %s", exc)
            return False

    if async_dispatch:
        worker = threading.Thread(
            target=_execute,
            name="sortify-desktop-notify",
            daemon=True,
        )
        worker.start()
        return DesktopNotificationResult(
            dispatched=True,
            reason="dispatched_async",
            title=clean_title,
            message=clean_message,
            severity=norm_sev,
            command=tuple(cmd),
        )

    ok = _execute()
    return DesktopNotificationResult(
        dispatched=ok,
        reason="dispatched" if ok else "execution_failed",
        title=clean_title,
        message=clean_message,
        severity=norm_sev,
        command=tuple(cmd),
    )
