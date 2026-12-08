"""Unit tests for cross-platform OS file open and file manager reveal launcher."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from typing import Any

from app.core.os_launcher import (
    LaunchResult,
    open_path_externally,
    reveal_path_in_file_manager,
)


def _recording_popen(calls: list[tuple[list[str], dict[str, Any]]]):
    def _popen(cmd: list[str], **kwargs: Any) -> object:
        calls.append((list(cmd), dict(kwargs)))
        return object()

    return _popen


def test_open_macos_constructs_detached_open_command(tmp_path: Path) -> None:
    """macOS open runs ['open', path] detached with DEVNULL stdio and cleaned env."""
    sample = tmp_path / "photo.png"
    sample.write_bytes(b"\x89PNG")
    calls: list[tuple[list[str], dict[str, Any]]] = []

    res = open_path_externally(
        sample,
        platform="darwin",
        env={"PATH": "/usr/bin", "_MEIPASS": "/tmp/pyi"},
        which=lambda name, path=None: f"/usr/bin/{name}" if name == "open" else None,
        popen=_recording_popen(calls),
    )

    assert res.ok is True
    assert res.error_code is None
    assert res.command == ("open", str(sample.resolve()))
    assert len(calls) == 1
    cmd, kwargs = calls[0]
    assert cmd == ["open", str(sample.resolve())]
    assert kwargs.get("shell") is not True
    assert kwargs["stdin"] == subprocess.DEVNULL
    assert kwargs["stdout"] == subprocess.DEVNULL
    assert kwargs["stderr"] == subprocess.DEVNULL
    assert kwargs["start_new_session"] is True
    assert kwargs["close_fds"] is True
    assert "_MEIPASS" not in kwargs["env"]


def test_reveal_macos_constructs_open_dash_r_command(tmp_path: Path) -> None:
    """macOS reveal runs ['open', '-R', path] detached."""
    sample = tmp_path / "archive.zip"
    sample.write_bytes(b"PK\x03\x04")
    calls: list[tuple[list[str], dict[str, Any]]] = []

    res = reveal_path_in_file_manager(
        sample,
        platform="darwin",
        env={"PATH": "/usr/bin"},
        which=lambda name, path=None: f"/usr/bin/{name}" if name == "open" else None,
        popen=_recording_popen(calls),
    )

    assert res.ok is True
    assert len(calls) == 1
    cmd, kwargs = calls[0]
    assert cmd == ["open", "-R", str(sample.resolve())]
    assert kwargs.get("shell") is not True
    assert kwargs["stdin"] == subprocess.DEVNULL
    assert kwargs["stdout"] == subprocess.DEVNULL
    assert kwargs["stderr"] == subprocess.DEVNULL


def test_open_windows_invokes_startfile(tmp_path: Path) -> None:
    """Windows open calls os.startfile with normalized path."""
    sample = tmp_path / "report.bin"
    sample.write_bytes(b"\x00\x01")
    started: list[str] = []

    res = open_path_externally(
        sample,
        platform="win32",
        env={"PATH": "C:\\Windows"},
        startfile=lambda p: started.append(p),
    )

    assert res.ok is True
    assert started == [os.path.normpath(str(sample.resolve()))]


def test_reveal_windows_constructs_explorer_select_command(
    tmp_path: Path, monkeypatch
) -> None:
    """Windows reveal runs ['explorer', '/select,<norm_path>'] with startupinfo."""
    sample = tmp_path / "deck.pptx"
    sample.write_bytes(b"data")
    calls: list[tuple[list[str], dict[str, Any]]] = []
    fake_startupinfo = object()
    monkeypatch.setattr(
        "app.core.os_launcher.get_subprocess_startupinfo",
        lambda: fake_startupinfo,
    )

    res = reveal_path_in_file_manager(
        sample,
        platform="win32",
        env={"PATH": "C:\\Windows"},
        which=lambda name, path=None: (
            "C:\\Windows\\explorer.exe" if name == "explorer" else None
        ),
        popen=_recording_popen(calls),
    )

    assert res.ok is True
    assert len(calls) == 1
    cmd, kwargs = calls[0]
    norm = os.path.normpath(str(sample.resolve()))
    assert cmd == ["explorer", f"/select,{norm}"]
    assert kwargs.get("shell") is not True
    assert kwargs["startupinfo"] is fake_startupinfo
    assert kwargs["stdin"] == subprocess.DEVNULL
    assert kwargs["stdout"] == subprocess.DEVNULL
    assert kwargs["stderr"] == subprocess.DEVNULL


def test_open_linux_constructs_xdg_open_command(tmp_path: Path) -> None:
    """Linux open runs ['xdg-open', path] when DISPLAY is present."""
    sample = tmp_path / "diagram.png"
    sample.write_bytes(b"\x89PNG")
    calls: list[tuple[list[str], dict[str, Any]]] = []

    res = open_path_externally(
        sample,
        platform="linux",
        env={"PATH": "/usr/bin", "DISPLAY": ":0", "_MEIPASS": "/tmp/pyi"},
        which=lambda name, path=None: (
            "/usr/bin/xdg-open" if name == "xdg-open" else None
        ),
        popen=_recording_popen(calls),
    )

    assert res.ok is True
    assert len(calls) == 1
    cmd, kwargs = calls[0]
    assert cmd == ["xdg-open", str(sample.resolve())]
    assert kwargs.get("shell") is not True
    assert kwargs["stdin"] == subprocess.DEVNULL
    assert kwargs["stdout"] == subprocess.DEVNULL
    assert kwargs["stderr"] == subprocess.DEVNULL
    assert kwargs["start_new_session"] is True
    assert "_MEIPASS" not in kwargs["env"]


def test_reveal_linux_prefers_dbus_send_and_escapes_commas(tmp_path: Path) -> None:
    """Linux reveal invokes org.freedesktop.FileManager1.ShowItems via dbus-send."""
    sample = tmp_path / "a,b.png"
    sample.write_bytes(b"img")
    calls: list[tuple[list[str], dict[str, Any]]] = []

    res = reveal_path_in_file_manager(
        sample,
        platform="linux",
        env={"PATH": "/usr/bin", "WAYLAND_DISPLAY": "wayland-0"},
        which=lambda name, path=None: (
            f"/usr/bin/{name}" if name in {"dbus-send", "xdg-open"} else None
        ),
        popen=_recording_popen(calls),
    )

    assert res.ok is True
    assert len(calls) == 1
    cmd, kwargs = calls[0]
    expected_uri = sample.resolve().as_uri().replace(",", "%2C")
    assert cmd == [
        "dbus-send",
        "--session",
        "--dest=org.freedesktop.FileManager1",
        "--type=method_call",
        "/org/freedesktop/FileManager1",
        "org.freedesktop.FileManager1.ShowItems",
        f"array:string:{expected_uri}",
        "string:",
    ]
    assert "%2C" in cmd[6]
    assert kwargs["stdin"] == subprocess.DEVNULL
    assert kwargs["stdout"] == subprocess.DEVNULL
    assert kwargs["stderr"] == subprocess.DEVNULL


def test_reveal_linux_falls_back_to_xdg_open_parent_dir(tmp_path: Path) -> None:
    """Linux reveal falls back to ['xdg-open', parent_dir] when dbus-send is missing."""
    sample = tmp_path / "photo.jpg"
    sample.write_bytes(b"jpg")
    calls: list[tuple[list[str], dict[str, Any]]] = []

    res = reveal_path_in_file_manager(
        sample,
        platform="linux",
        env={"PATH": "/usr/bin", "DISPLAY": ":1"},
        which=lambda name, path=None: (
            "/usr/bin/xdg-open" if name == "xdg-open" else None
        ),
        popen=_recording_popen(calls),
    )

    assert res.ok is True
    assert len(calls) == 1
    cmd, _ = calls[0]
    assert cmd == ["xdg-open", str(tmp_path.resolve())]


def test_reveal_linux_directory_fallback_opens_directory(tmp_path: Path) -> None:
    """Linux reveal fallback opens the directory itself when target is already a folder."""
    folder = tmp_path / "Finance"
    folder.mkdir()
    calls: list[tuple[list[str], dict[str, Any]]] = []

    res = reveal_path_in_file_manager(
        folder,
        platform="linux",
        env={"PATH": "/usr/bin", "DISPLAY": ":0"},
        which=lambda name, path=None: (
            "/usr/bin/xdg-open" if name == "xdg-open" else None
        ),
        popen=_recording_popen(calls),
    )

    assert res.ok is True
    assert calls[0][0] == ["xdg-open", str(folder.resolve())]


def test_headless_linux_session_returns_structured_error(tmp_path: Path) -> None:
    """Linux without DISPLAY or WAYLAND_DISPLAY returns headless_session without spawning."""
    sample = tmp_path / "file.bin"
    sample.write_bytes(b"123")
    calls: list[tuple[list[str], dict[str, Any]]] = []

    open_res = open_path_externally(
        sample,
        platform="linux",
        env={"PATH": "/usr/bin"},
        which=lambda name, path=None: f"/usr/bin/{name}",
        popen=_recording_popen(calls),
    )
    reveal_res = reveal_path_in_file_manager(
        sample,
        platform="linux",
        env={"PATH": "/usr/bin"},
        which=lambda name, path=None: f"/usr/bin/{name}",
        popen=_recording_popen(calls),
    )

    assert open_res.ok is False
    assert open_res.error_code == "headless_session"
    assert reveal_res.ok is False
    assert reveal_res.error_code == "headless_session"
    assert calls == []


def test_missing_path_returns_structured_error(tmp_path: Path) -> None:
    """Missing target path returns missing_path error without spawning."""
    missing = tmp_path / "does_not_exist.png"
    calls: list[tuple[list[str], dict[str, Any]]] = []

    res = open_path_externally(
        missing,
        platform="darwin",
        env={"PATH": "/usr/bin"},
        which=lambda name, path=None: f"/usr/bin/{name}",
        popen=_recording_popen(calls),
    )

    assert isinstance(res, LaunchResult)
    assert res.ok is False
    assert res.error_code == "missing_path"
    assert calls == []


def test_missing_launcher_binary_returns_structured_error(tmp_path: Path) -> None:
    """Missing launcher binary returns missing_launcher error without spawning."""
    sample = tmp_path / "image.png"
    sample.write_bytes(b"png")
    calls: list[tuple[list[str], dict[str, Any]]] = []

    res = open_path_externally(
        sample,
        platform="linux",
        env={"PATH": "/usr/bin", "DISPLAY": ":0"},
        which=lambda name, path=None: None,
        popen=_recording_popen(calls),
    )

    assert res.ok is False
    assert res.error_code == "missing_launcher"
    assert calls == []


def test_popen_oserror_returns_structured_launch_failed(tmp_path: Path) -> None:
    """Subprocess OSError is caught and returned as launch_failed without raising."""
    sample = tmp_path / "image.png"
    sample.write_bytes(b"png")

    def _boom(cmd: list[str], **kwargs: Any) -> None:
        raise OSError("permission denied")

    res = open_path_externally(
        sample,
        platform="darwin",
        env={"PATH": "/usr/bin"},
        which=lambda name, path=None: "/usr/bin/open",
        popen=_boom,
    )

    assert res.ok is False
    assert res.error_code == "launch_failed"
    assert "permission denied" in res.message
