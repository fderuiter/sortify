"""Unit tests for Base64-encoded communication channel and native directory selection dialog."""

import base64
import os
from unittest.mock import MagicMock, patch

import pytest

from app.core.native_dialog import (
    RULE_IMPORT_EXTENSIONS,
    NativeDialogError,
    decode_base64_to_path,
    encode_path_to_base64,
    select_native_directory,
    select_native_directory_powershell,
    select_native_file,
    select_native_file_powershell,
)

pytestmark = pytest.mark.cross_platform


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


def test_select_native_directory_macos_success_cancel_error_and_initial_dir(
    tmp_path, monkeypatch
):
    """Verify macOS select_native_directory handles success, cancel, errors, initial_dir, and cleaned env."""
    monkeypatch.setenv("_MEIPASS", "/tmp/pyinstaller_bundle")
    # Windows forbids double quotes in filesystem paths, so simulate an existing
    # quoted directory via os.path.isdir while still exercising argv quoting safety.
    quoted_dir = os.path.abspath(
        os.path.join(str(tmp_path.resolve()), 'folder "with" quotes')
    )
    real_isdir = os.path.isdir

    with patch("sys.platform", "darwin"):
        mock_ok = MagicMock(returncode=0, stdout="/Users/alice/Projects/\n", stderr="")
        with (
            patch(
                "app.core.native_dialog.os.path.isdir",
                side_effect=lambda p: p == quoted_dir or real_isdir(p),
            ),
            patch(
                "app.core.native_dialog.run_background_process", return_value=mock_ok
            ) as mock_run,
        ):
            assert select_native_directory(quoted_dir) == "/Users/alice/Projects/"
            cmd = mock_run.call_args.args[0]
            kwargs = mock_run.call_args.kwargs
            assert cmd[0] == "osascript"
            assert "on run argv" in cmd[2]
            assert "default location (POSIX file (item 1 of argv))" in cmd[2]
            assert quoted_dir not in cmd[2]
            assert cmd[-2:] == ["--", quoted_dir]
            assert "_MEIPASS" not in kwargs["env"]

        # Non-existent initial_dir should be omitted from osascript command
        with patch(
            "app.core.native_dialog.run_background_process", return_value=mock_ok
        ) as mock_run:
            assert select_native_directory(str(tmp_path / "missing_dir")) == (
                "/Users/alice/Projects/"
            )
            cmd = mock_run.call_args.args[0]
            assert cmd == [
                "osascript",
                "-e",
                'POSIX path of (choose folder with prompt "Select Target Directory")',
            ]
            assert "_MEIPASS" not in mock_run.call_args.kwargs["env"]

        # Confirmed user cancellation returns None
        for cancel_stderr in ("User canceled.", "execution error: (-128)"):
            mock_cancel = MagicMock(returncode=1, stdout="", stderr=cancel_stderr)
            with patch(
                "app.core.native_dialog.run_background_process",
                return_value=mock_cancel,
            ):
                assert select_native_directory() is None

        # Non-cancellation non-zero exit raises NativeDialogError
        mock_err = MagicMock(
            returncode=1, stdout="", stderr="WindowServer session unavailable"
        )
        with patch(
            "app.core.native_dialog.run_background_process", return_value=mock_err
        ):
            with pytest.raises(
                NativeDialogError,
                match="macOS native folder dialog failed: WindowServer session unavailable",
            ):
                select_native_directory()

        # Non-zero exit with empty stderr includes exit code
        mock_err_empty = MagicMock(returncode=2, stdout="", stderr="")
        with patch(
            "app.core.native_dialog.run_background_process", return_value=mock_err_empty
        ):
            with pytest.raises(
                NativeDialogError,
                match="macOS native folder dialog failed: Exit code 2",
            ):
                select_native_directory()


def test_select_native_directory_linux_success_cancel_error_and_initial_dir(
    tmp_path, monkeypatch
):
    """Verify Linux select_native_directory handles success, cancel, errors, initial_dir, and cleaned env."""
    monkeypatch.setenv("_MEIPASS", "/tmp/pyinstaller_bundle")
    start_dir = tmp_path / "Inbox"
    start_dir.mkdir()

    with patch("sys.platform", "linux"):
        mock_ok = MagicMock(returncode=0, stdout="/home/alice/Sorted\n", stderr="")
        with patch(
            "app.core.native_dialog.run_background_process", return_value=mock_ok
        ) as mock_run:
            assert select_native_directory(str(start_dir)) == "/home/alice/Sorted"
            cmd = mock_run.call_args.args[0]
            kwargs = mock_run.call_args.kwargs
            assert cmd[:4] == [
                "zenity",
                "--file-selection",
                "--directory",
                "--title=Select Target Directory",
            ]
            expected_filename = (
                f"--filename={str(start_dir.resolve()).rstrip(os.sep)}{os.sep}"
            )
            assert expected_filename in cmd
            assert "_MEIPASS" not in kwargs["env"]

        # Non-existent initial_dir should not be forwarded to zenity
        with patch(
            "app.core.native_dialog.run_background_process", return_value=mock_ok
        ) as mock_run:
            assert select_native_directory(str(tmp_path / "does_not_exist")) == (
                "/home/alice/Sorted"
            )
            cmd = mock_run.call_args.args[0]
            assert not any(arg.startswith("--filename=") for arg in cmd)
            assert "_MEIPASS" not in mock_run.call_args.kwargs["env"]

        # Exit code 1 without display error is user cancellation
        mock_cancel = MagicMock(returncode=1, stdout="", stderr="")
        with patch(
            "app.core.native_dialog.run_background_process", return_value=mock_cancel
        ):
            assert select_native_directory() is None

        # Exit code 1 with display error raises NativeDialogError
        mock_display_err = MagicMock(
            returncode=1,
            stdout="",
            stderr="Gtk-WARNING **: cannot open display: :0",
        )
        with patch(
            "app.core.native_dialog.run_background_process",
            return_value=mock_display_err,
        ):
            with pytest.raises(
                NativeDialogError,
                match="Linux native folder dialog failed: Gtk-WARNING",
            ):
                select_native_directory()

        # Other non-zero exit codes raise NativeDialogError
        mock_crash = MagicMock(returncode=255, stdout="", stderr="")
        with patch(
            "app.core.native_dialog.run_background_process", return_value=mock_crash
        ):
            with pytest.raises(
                NativeDialogError,
                match="Linux native folder dialog failed: Exit code 255",
            ):
                select_native_directory()

        # Missing zenity binary raises NativeDialogError
        with patch(
            "app.core.native_dialog.run_background_process",
            side_effect=FileNotFoundError("zenity not found"),
        ):
            with pytest.raises(
                NativeDialogError, match="Linux native folder dialog failed"
            ):
                select_native_directory()

    with patch("sys.platform", "freebsd14"):
        with pytest.raises(NativeDialogError, match="not supported on platform"):
            select_native_directory()


def test_rule_import_extensions_includes_yaml():
    """Verify RULE_IMPORT_EXTENSIONS includes .yaml and .yml for Organize configs."""
    assert ".yaml" in RULE_IMPORT_EXTENSIONS
    assert ".yml" in RULE_IMPORT_EXTENSIONS


def test_select_native_save_file_powershell_success_cancel_and_error():
    """Verify PowerShell SaveFileDialog returns UTF-8 path, handles cancel, and raises on error."""
    from app.core.native_dialog import select_native_save_file_powershell

    target_file = "C:\\Users\\Alice\\Données\\exported_rules.json"
    b64_file = base64.b64encode(target_file.encode("utf-8")).decode("ascii")

    mock_ok = MagicMock(returncode=0, stdout=f"{b64_file}\n", stderr="")
    with patch(
        "app.core.native_dialog.run_background_process", return_value=mock_ok
    ) as mock_run:
        res = select_native_save_file_powershell(
            initial_dir="C:\\Users\\Alice\\Workspace",
            default_filename="exported_rules.json",
            title="Export Active Rules",
            extensions=(".json",),
        )
        assert res == target_file
        cmd = mock_run.call_args[0][0]
        assert cmd[0] == "powershell"
        assert "SaveFileDialog" in cmd[-1]

    mock_cancel = MagicMock(returncode=0, stdout="\n", stderr="")
    with patch(
        "app.core.native_dialog.run_background_process", return_value=mock_cancel
    ):
        assert select_native_save_file_powershell() is None

    mock_fail = MagicMock(returncode=1, stdout="", stderr="STA thread unavailable")
    with patch("app.core.native_dialog.run_background_process", return_value=mock_fail):
        with pytest.raises(NativeDialogError, match="PowerShell save dialog failed"):
            select_native_save_file_powershell()


def test_select_native_save_file_platform_dispatch(tmp_path):
    """Verify select_native_save_file dispatches cleanly across Windows, macOS, Linux, and unsupported OS."""
    from app.core.native_dialog import select_native_save_file

    with patch("sys.platform", "win32"):
        with patch(
            "app.core.native_dialog.select_native_save_file_powershell",
            return_value="C:\\Rules\\exported_rules.json",
        ) as mock_ps:
            assert (
                select_native_save_file(
                    initial_dir=str(tmp_path),
                    default_filename="exported_rules.json",
                    extensions=(".json",),
                )
                == "C:\\Rules\\exported_rules.json"
            )
            mock_ps.assert_called_once()

    with patch("sys.platform", "darwin"):
        mock_mac_ok = MagicMock(
            returncode=0, stdout="/Users/alice/exported_rules.json\n", stderr=""
        )
        with patch(
            "app.core.native_dialog.run_background_process", return_value=mock_mac_ok
        ) as mock_run:
            assert (
                select_native_save_file(
                    initial_dir=str(tmp_path),
                    default_filename="exported_rules.json",
                )
                == "/Users/alice/exported_rules.json"
            )
            cmd = mock_run.call_args.args[0]
            assert cmd[0] == "osascript"
            assert "choose file name" in cmd[2]
            assert "default name" in cmd[2]

        mock_mac_cancel = MagicMock(
            returncode=1, stdout="", stderr="User canceled (-128)"
        )
        with patch(
            "app.core.native_dialog.run_background_process",
            return_value=mock_mac_cancel,
        ):
            assert select_native_save_file() is None

    with patch("sys.platform", "linux"):
        mock_lin_ok = MagicMock(
            returncode=0, stdout="/home/alice/exported_rules.json\n", stderr=""
        )
        with patch(
            "app.core.native_dialog.run_background_process", return_value=mock_lin_ok
        ) as mock_run:
            assert (
                select_native_save_file(
                    initial_dir=str(tmp_path),
                    default_filename="exported_rules.json",
                    extensions=(".json",),
                )
                == "/home/alice/exported_rules.json"
            )
            cmd = mock_run.call_args.args[0]
            assert cmd[0] == "zenity"
            assert "--save" in cmd
            assert "--confirm-overwrite" in cmd
            assert any(arg.endswith("exported_rules.json") for arg in cmd)

        mock_lin_cancel = MagicMock(returncode=1, stdout="", stderr="")
        with patch(
            "app.core.native_dialog.run_background_process",
            return_value=mock_lin_cancel,
        ):
            assert select_native_save_file() is None

        with patch(
            "app.core.native_dialog.run_background_process",
            side_effect=FileNotFoundError("zenity not installed"),
        ):
            with pytest.raises(
                NativeDialogError, match="Linux native save dialog failed"
            ):
                select_native_save_file()

    with patch("sys.platform", "freebsd14"):
        with pytest.raises(NativeDialogError, match="not supported on platform"):
            select_native_save_file()


def test_select_native_file_macos_initial_dir_and_missing_dir(tmp_path, monkeypatch):
    """Verify macOS select_native_file passes existing initial_dir via argv and omits missing dirs."""
    monkeypatch.setenv("_MEIPASS", "/tmp/pyinstaller_bundle")
    quoted_dir = os.path.abspath(
        os.path.join(str(tmp_path.resolve()), 'rules "quoted" dir')
    )
    real_isdir = os.path.isdir
    mock_ok = MagicMock(
        returncode=0, stdout="/Users/alice/Exported.hazelrules\n", stderr=""
    )

    with patch("sys.platform", "darwin"):
        with (
            patch(
                "app.core.native_dialog.os.path.isdir",
                side_effect=lambda p: p == quoted_dir or real_isdir(p),
            ),
            patch(
                "app.core.native_dialog.run_background_process", return_value=mock_ok
            ) as mock_run,
        ):
            assert (
                select_native_file(initial_dir=quoted_dir, title="Import Rules")
                == "/Users/alice/Exported.hazelrules"
            )
            cmd = mock_run.call_args.args[0]
            assert cmd[0] == "osascript"
            assert "on run argv" in cmd[2]
            assert 'choose file with prompt "Import Rules"' in cmd[2]
            assert "default location (POSIX file (item 1 of argv))" in cmd[2]
            assert quoted_dir not in cmd[2]
            assert cmd[-2:] == ["--", quoted_dir]
            assert "_MEIPASS" not in mock_run.call_args.kwargs["env"]

        with patch(
            "app.core.native_dialog.run_background_process", return_value=mock_ok
        ) as mock_run:
            assert (
                select_native_file(
                    initial_dir=str(tmp_path / "missing_dir"), title="Import Rules"
                )
                == "/Users/alice/Exported.hazelrules"
            )
            cmd = mock_run.call_args.args[0]
            assert cmd == [
                "osascript",
                "-e",
                'POSIX path of (choose file with prompt "Import Rules")',
            ]
            assert "_MEIPASS" not in mock_run.call_args.kwargs["env"]


def test_select_native_file_linux_initial_dir_validation_and_missing_dir(
    tmp_path, monkeypatch
):
    """Verify Linux select_native_file validates initial_dir and omits --filename= when missing."""
    monkeypatch.setenv("_MEIPASS", "/tmp/pyinstaller_bundle")
    start_dir = tmp_path / "Rules"
    start_dir.mkdir()
    mock_ok = MagicMock(returncode=0, stdout="/home/alice/profile.ini\n", stderr="")

    with patch("sys.platform", "linux"):
        with patch(
            "app.core.native_dialog.run_background_process", return_value=mock_ok
        ) as mock_run:
            assert select_native_file(initial_dir=str(start_dir)) == (
                "/home/alice/profile.ini"
            )
            cmd = mock_run.call_args.args[0]
            expected_filename = (
                f"--filename={str(start_dir.resolve()).rstrip(os.sep)}{os.sep}"
            )
            assert expected_filename in cmd
            assert "_MEIPASS" not in mock_run.call_args.kwargs["env"]

        with patch(
            "app.core.native_dialog.run_background_process", return_value=mock_ok
        ) as mock_run:
            assert select_native_file(initial_dir=str(tmp_path / "missing_dir")) == (
                "/home/alice/profile.ini"
            )
            cmd = mock_run.call_args.args[0]
            assert not any(arg.startswith("--filename=") for arg in cmd)


@pytest.mark.parametrize(
    ("picker_name", "expected_prefix"),
    [
        ("select_native_directory", "Linux native folder dialog failed"),
        ("select_native_file", "Linux native file dialog failed"),
        ("select_native_save_file", "Linux native save dialog failed"),
    ],
)
def test_linux_unable_to_init_server_raises_across_pickers(
    picker_name, expected_prefix
):
    """Verify Linux GTK 'unable to init server' errors raise NativeDialogError across all pickers."""
    from app.core import native_dialog

    picker = getattr(native_dialog, picker_name)
    mock_err = MagicMock(
        returncode=1,
        stdout="",
        stderr="Unable to init server: Could not connect: Connection refused",
    )
    with patch("sys.platform", "linux"):
        with patch(
            "app.core.native_dialog.run_background_process", return_value=mock_err
        ):
            with pytest.raises(NativeDialogError, match=expected_prefix):
                picker()


@pytest.mark.parametrize(
    ("picker_name", "macos_prefix", "linux_prefix", "ps_picker_name", "ps_prefix"),
    [
        (
            "select_native_directory",
            "macOS native folder dialog failed: Exit code 2",
            "Linux native folder dialog failed: Exit code 2",
            "select_native_directory_powershell",
            "PowerShell folder dialog failed: Exit code 2",
        ),
        (
            "select_native_file",
            "macOS native file dialog failed: Exit code 2",
            "Linux native file dialog failed: Exit code 2",
            "select_native_file_powershell",
            "PowerShell file dialog failed: Exit code 2",
        ),
        (
            "select_native_save_file",
            "macOS native save dialog failed: Exit code 2",
            "Linux native save dialog failed: Exit code 2",
            "select_native_save_file_powershell",
            "PowerShell save dialog failed: Exit code 2",
        ),
    ],
)
def test_none_stderr_handled_across_all_pickers(
    picker_name, macos_prefix, linux_prefix, ps_picker_name, ps_prefix
):
    """Verify None stderr values never raise AttributeError across macOS, Linux, and PowerShell pickers."""
    from app.core import native_dialog

    picker = getattr(native_dialog, picker_name)
    ps_picker = getattr(native_dialog, ps_picker_name)

    mock_err_none = MagicMock(returncode=2, stdout="", stderr=None)
    mock_cancel_none = MagicMock(returncode=1, stdout="", stderr=None)

    with patch("sys.platform", "darwin"):
        with patch(
            "app.core.native_dialog.run_background_process", return_value=mock_err_none
        ):
            with pytest.raises(NativeDialogError, match=macos_prefix):
                picker()

    with patch("sys.platform", "linux"):
        with patch(
            "app.core.native_dialog.run_background_process",
            return_value=mock_cancel_none,
        ):
            assert picker() is None

        with patch(
            "app.core.native_dialog.run_background_process", return_value=mock_err_none
        ):
            with pytest.raises(NativeDialogError, match=linux_prefix):
                picker()

    with patch(
        "app.core.native_dialog.run_background_process", return_value=mock_err_none
    ):
        with pytest.raises(NativeDialogError, match=ps_prefix):
            ps_picker()
