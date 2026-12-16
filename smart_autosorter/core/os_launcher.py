"""Cross-platform OS file open and file manager reveal launcher utilities."""

from __future__ import annotations

import contextlib
import os
import shutil
import subprocess
import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from smart_autosorter.core.env_helper import get_cleaned_env, get_subprocess_startupinfo

WhichFn = Callable[..., str | None]
PopenFn = Callable[..., Any]
StartfileFn = Callable[[str], Any]

_LINUX_DBUS_REVEAL_TIMEOUT_SECONDS = 2.0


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
