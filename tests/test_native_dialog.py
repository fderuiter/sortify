"""Unit tests for Base64-encoded communication channel and native directory selection dialog."""

import base64
from unittest.mock import MagicMock, patch

import pytest

from app.core.native_dialog import (
    RULE_IMPORT_EXTENSIONS,
    NativeDialogError,
    decode_base64_to_path,
    encode_path_to_base64,
    open_path_in_os_viewer,
    reveal_path_in_file_manager,
    select_native_directory,
    select_native_directory_powershell,
    select_native_file,
    select_native_file_powershell,
)


def test_encode_decode_base64_path():
    """Test Base64 encoding and decoding for international non-ASCII folder paths."""
    test_paths = [
        "C:\\Users\\Test\\Données\\Projets",
        "C:\\Workspace\\日本語_Folder\\München",
        "/home/user/documentos_español/café_folder",
        "D:\\Archive\\Résumé_2026_📁",
    ]

    for orig_path in test_paths:
        encoded = encode_path_to_base64(orig_path)
        # Ensure encoded string contains only ASCII characters
        encoded.encode("ascii")

        decoded = decode_base64_to_path(encoded)
        assert decoded == orig_path


def test_select_native_directory_powershell_success():
    """Test PowerShell folder browser execution returning Base64-encoded UTF-8 path."""
    target_path = "C:\\Users\\User\\Données\\日本語_Projects"
    b64_path = base64.b64encode(target_path.encode("utf-8")).decode("ascii")

    mock_res = MagicMock()
    mock_res.returncode = 0
    mock_res.stdout = f"{b64_path}\n"
    mock_res.stderr = ""

    with patch(
        "app.core.native_dialog.run_background_process", return_value=mock_res
    ) as mock_run:
        result = select_native_directory_powershell(
            initial_dir="C:\\Users\\User\\Downloads"
        )
        assert result == target_path

        mock_run.assert_called_once()
        args, kwargs = mock_run.call_args
        cmd = args[0]
        assert cmd[0] == "powershell"
        assert "-ExecutionPolicy" in cmd
        assert "Bypass" in cmd

        # Verify environment variable sanitization
        env = kwargs.get("env", {})
        assert "_MEIPASS" not in env


def test_select_native_directory_powershell_cancelled():
    """Test PowerShell dialog cancellation by user (empty output)."""
    mock_res = MagicMock()
    mock_res.returncode = 0
    mock_res.stdout = "\n"
    mock_res.stderr = ""

    with patch("app.core.native_dialog.run_background_process", return_value=mock_res):
        result = select_native_directory_powershell()
        assert result is None


def test_select_native_directory_powershell_failure_raises_native_dialog_error():
    """Test PowerShell failure raises NativeDialogError for manual fallback trigger."""
    mock_res = MagicMock()
    mock_res.returncode = 1
    mock_res.stdout = ""
    mock_res.stderr = "PowerShell Execution Policy Restricted"

    with patch("app.core.native_dialog.run_background_process", return_value=mock_res):
        with pytest.raises(NativeDialogError) as exc_info:
            select_native_directory_powershell()
        assert "PowerShell folder dialog failed" in str(exc_info.value)


def test_select_native_directory_platform_dispatch():
    """Test platform dispatch for select_native_directory."""
    with patch("sys.platform", "win32"):
        with patch(
            "app.core.native_dialog.select_native_directory_powershell",
            return_value="C:\\DecodedPath",
        ) as mock_ps:
            res = select_native_directory()
            assert res == "C:\\DecodedPath"
            mock_ps.assert_called_once()


def test_downstream_path_validation_with_decoded_utf8_path(tmp_path):
    """Test that decoded UTF-8 path operates safely in file system operations."""
    test_dir_name = "Données_日本語_Tests"
    test_dir = tmp_path / test_dir_name
    test_dir.mkdir()

    orig_path = str(test_dir)
    encoded = encode_path_to_base64(orig_path)
    decoded = decode_base64_to_path(encoded)

    assert decoded == orig_path
    assert test_dir.exists()
    assert (test_dir / "test.txt").write_text("ok", encoding="utf-8") == 2


def test_select_native_file_powershell_success_cancel_and_error():
    """Verify PowerShell OpenFileDialog returns UTF-8 paths, handles cancel, and raises on error."""
    target_file = "C:\\Users\\Alice\\Données\\DropIt_Rules.ini"
    b64_file = base64.b64encode(target_file.encode("utf-8")).decode("ascii")

    mock_ok = MagicMock(returncode=0, stdout=f"{b64_file}\n", stderr="")
    with patch(
        "app.core.native_dialog.run_background_process", return_value=mock_ok
    ) as mock_run:
        res = select_native_file_powershell(
            initial_dir="C:\\Users\\Alice\\Downloads",
            title="Select Rule File",
            extensions=RULE_IMPORT_EXTENSIONS,
        )
        assert res == target_file
        cmd = mock_run.call_args[0][0]
        assert cmd[0] == "powershell"
        assert "OpenFileDialog" in cmd[-1]
        import re

        m_filter = re.search(
            r"\$filterBytes = \[System\.Convert\]::FromBase64String\('([^']+)'\)",
            cmd[-1],
        )
        assert m_filter is not None
        decoded_filter = decode_base64_to_path(m_filter.group(1))
        assert "*.ini" in decoded_filter
        assert "*.hazelrules" in decoded_filter

    mock_cancel = MagicMock(returncode=0, stdout="\n", stderr="")
    with patch(
        "app.core.native_dialog.run_background_process", return_value=mock_cancel
    ):
        assert select_native_file_powershell() is None

    mock_fail = MagicMock(returncode=1, stdout="", stderr="STA thread unavailable")
    with patch("app.core.native_dialog.run_background_process", return_value=mock_fail):
        with pytest.raises(NativeDialogError, match="PowerShell file dialog failed"):
            select_native_file_powershell()


def test_select_native_file_platform_dispatch():
    """Verify cross-platform native file picker dispatch across Windows, macOS, Linux, and unsupported OS."""
    with patch("sys.platform", "win32"):
        with patch(
            "app.core.native_dialog.select_native_file_powershell",
            return_value="C:\\Rules\\profile.ini",
        ) as mock_ps:
            assert select_native_file() == "C:\\Rules\\profile.ini"
            mock_ps.assert_called_once()

    with patch("sys.platform", "darwin"):
        mock_mac_ok = MagicMock(
            returncode=0, stdout="/Users/alice/Exported.hazelrules\n", stderr=""
        )
        with patch(
            "app.core.native_dialog.run_background_process", return_value=mock_mac_ok
        ):
            assert select_native_file() == "/Users/alice/Exported.hazelrules"

        mock_mac_cancel = MagicMock(
            returncode=1, stdout="", stderr="User canceled (-128)"
        )
        with patch(
            "app.core.native_dialog.run_background_process",
            return_value=mock_mac_cancel,
        ):
            assert select_native_file() is None

        mock_mac_err = MagicMock(returncode=1, stdout="", stderr="WindowServer error")
        with patch(
            "app.core.native_dialog.run_background_process", return_value=mock_mac_err
        ):
            with pytest.raises(
                NativeDialogError, match="macOS native file dialog failed"
            ):
                select_native_file()

    with patch("sys.platform", "linux"):
        mock_lin_ok = MagicMock(
            returncode=0, stdout="/home/alice/profile.ini\n", stderr=""
        )
        with patch(
            "app.core.native_dialog.run_background_process", return_value=mock_lin_ok
        ):
            assert select_native_file() == "/home/alice/profile.ini"

        mock_lin_cancel = MagicMock(returncode=1, stdout="", stderr="")
        with patch(
            "app.core.native_dialog.run_background_process",
            return_value=mock_lin_cancel,
        ):
            assert select_native_file() is None

        with patch(
            "app.core.native_dialog.run_background_process",
            side_effect=FileNotFoundError("zenity not installed"),
        ):
            with pytest.raises(
                NativeDialogError, match="Linux native file dialog failed"
            ):
                select_native_file()

    with patch("sys.platform", "freebsd14"):
        with pytest.raises(NativeDialogError, match="not supported on platform"):
            select_native_file()


def test_open_and_reveal_win32_dispatch(tmp_path, monkeypatch):
    """Verify win32 open_path_in_os_viewer uses os.startfile and reveal uses explorer.exe /select,."""
    unicode_dir = tmp_path / "Données_日本語"
    unicode_dir.mkdir()
    dash_file = unicode_dir / "-rapport_café.pdf"
    dash_file.write_text("pdf", encoding="utf-8")

    monkeypatch.setattr("sys.platform", "win32")
    monkeypatch.setenv("_MEIPASS", "C:\\Temp\\_MEI999")

    mock_startfile = MagicMock()
    monkeypatch.setattr("os.startfile", mock_startfile, raising=False)

    open_path_in_os_viewer(dash_file)
    mock_startfile.assert_called_once_with(str(dash_file))

    mock_startfile.side_effect = OSError("No association")
    with pytest.raises(NativeDialogError, match="Windows failed to open path"):
        open_path_in_os_viewer(dash_file)

    monkeypatch.delattr("os.startfile", raising=False)
    with pytest.raises(NativeDialogError, match="os.startfile is not supported"):
        open_path_in_os_viewer(dash_file)

    with patch("app.core.native_dialog.spawn_background_process") as mock_spawn:
        reveal_path_in_file_manager(dash_file)
        mock_spawn.assert_called_once()
        cmd, kwargs = mock_spawn.call_args[0][0], mock_spawn.call_args[1]
        assert cmd == ["explorer.exe", f"/select,{dash_file}"]
        assert kwargs["sandbox"] is False
        assert "_MEIPASS" not in kwargs["env"]


def test_open_and_reveal_darwin_dispatch(tmp_path, monkeypatch):
    """Verify darwin open and open -R pass '--' before normalized paths with dashes and Unicode."""
    sub = tmp_path / "München_資料"
    sub.mkdir()
    dash_file = sub / "-budget_2026.xlsx"
    dash_file.write_text("sheet", encoding="utf-8")

    monkeypatch.setattr("sys.platform", "darwin")
    monkeypatch.setenv("_MEIPASS", "/tmp/_MEI_mac")
    monkeypatch.chdir(sub)

    with patch("app.core.native_dialog.spawn_background_process") as mock_spawn:
        # Relative dash-prefixed filename normalizes to absolute path after '--'
        open_path_in_os_viewer("-budget_2026.xlsx")
        mock_spawn.assert_called_once()
        cmd, kwargs = mock_spawn.call_args[0][0], mock_spawn.call_args[1]
        assert cmd == ["open", "--", str(dash_file)]
        assert kwargs["sandbox"] is False
        assert "_MEIPASS" not in kwargs["env"]

    with patch("app.core.native_dialog.spawn_background_process") as mock_spawn:
        reveal_path_in_file_manager(dash_file)
        mock_spawn.assert_called_once()
        cmd, kwargs = mock_spawn.call_args[0][0], mock_spawn.call_args[1]
        assert cmd == ["open", "-R", "--", str(dash_file)]
        assert kwargs["sandbox"] is False
        assert "_MEIPASS" not in kwargs["env"]


def test_open_and_reveal_linux_xdg_dbus_and_headless(tmp_path, monkeypatch):
    """Verify Linux xdg-open, D-Bus FileManager1 (dbus-send/gdbus), folder fallback, and headless errors."""
    sub = tmp_path / "español_café"
    sub.mkdir()
    dash_file = sub / "-invoice.pdf"
    dash_file.write_text("pdf", encoding="utf-8")

    monkeypatch.setattr("sys.platform", "linux")

    # 1. Headless Linux (no DISPLAY, WAYLAND_DISPLAY, or DBUS_SESSION_BUS_ADDRESS) -> NativeDialogError
    monkeypatch.delenv("DISPLAY", raising=False)
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    monkeypatch.delenv("DBUS_SESSION_BUS_ADDRESS", raising=False)

    with pytest.raises(NativeDialogError, match="headless session"):
        open_path_in_os_viewer(dash_file)

    with pytest.raises(NativeDialogError, match="headless environment"):
        reveal_path_in_file_manager(dash_file)

    # 2. Graphical session with xdg-open missing -> NativeDialogError
    monkeypatch.setenv("DISPLAY", ":0")
    with patch("app.core.native_dialog.shutil.which", return_value=None):
        with pytest.raises(NativeDialogError, match="xdg-open"):
            open_path_in_os_viewer(dash_file)
        with pytest.raises(NativeDialogError, match="headless environment"):
            reveal_path_in_file_manager(dash_file)

    # 3. Graphical session with xdg-open -> opens file and falls back to parent folder for reveal
    with (
        patch("app.core.native_dialog.shutil.which", return_value="/usr/bin/xdg-open"),
        patch("app.core.native_dialog.spawn_background_process") as mock_spawn,
    ):
        open_path_in_os_viewer(dash_file)
        assert mock_spawn.call_args[0][0] == ["/usr/bin/xdg-open", str(dash_file)]
        assert mock_spawn.call_args[1]["sandbox"] is False

        mock_spawn.reset_mock()
        reveal_path_in_file_manager(dash_file)
        assert mock_spawn.call_args[0][0] == ["/usr/bin/xdg-open", str(sub)]
        assert mock_spawn.call_args[1]["sandbox"] is False

    # 4. D-Bus FileManager1 via dbus-send (percent-encoded file:// URI)
    monkeypatch.setenv("DBUS_SESSION_BUS_ADDRESS", "unix:path=/run/user/1000/bus")
    expected_uri = dash_file.as_uri()
    assert "%C3%A9" in expected_uri and "-invoice.pdf" in expected_uri

    def _which_dbus_send(binary, path=None):
        return "/usr/bin/dbus-send" if binary == "dbus-send" else None

    with (
        patch("app.core.native_dialog.shutil.which", side_effect=_which_dbus_send),
        patch("app.core.native_dialog.spawn_background_process") as mock_spawn,
    ):
        reveal_path_in_file_manager(dash_file)
        cmd = mock_spawn.call_args[0][0]
        assert cmd[0] == "/usr/bin/dbus-send"
        assert "org.freedesktop.FileManager1.ShowItems" in cmd
        assert f"array:string:{expected_uri}" in cmd
        assert mock_spawn.call_args[1]["sandbox"] is False

    # 5. D-Bus FileManager1 via gdbus fallback
    def _which_gdbus(binary, path=None):
        return "/usr/bin/gdbus" if binary == "gdbus" else None

    with (
        patch("app.core.native_dialog.shutil.which", side_effect=_which_gdbus),
        patch("app.core.native_dialog.spawn_background_process") as mock_spawn,
    ):
        reveal_path_in_file_manager(dash_file)
        cmd = mock_spawn.call_args[0][0]
        assert cmd[0] == "/usr/bin/gdbus"
        assert "org.freedesktop.FileManager1.ShowItems" in cmd
        assert f"['{expected_uri}']" in cmd


def test_open_and_reveal_path_validation_errors(tmp_path, monkeypatch):
    """Verify missing, empty, null-byte, and unsupported platform paths raise NativeDialogError."""
    missing = tmp_path / "does_not_exist.pdf"
    for fn in (open_path_in_os_viewer, reveal_path_in_file_manager):
        with pytest.raises(NativeDialogError, match="does not exist"):
            fn(missing)
        with pytest.raises(NativeDialogError, match="empty"):
            fn("   ")
        with pytest.raises(NativeDialogError, match="null byte"):
            fn("/tmp/bad\x00path.txt")

    valid_file = tmp_path / "ok.txt"
    valid_file.write_text("ok", encoding="utf-8")
    monkeypatch.setattr("sys.platform", "freebsd14")
    with pytest.raises(NativeDialogError, match="not supported on platform"):
        open_path_in_os_viewer(valid_file)
    with pytest.raises(NativeDialogError, match="not supported on platform"):
        reveal_path_in_file_manager(valid_file)
