"""Native OS directory and file selection dialog helpers using Base64-encoded communication.

Prevents character corruption, console codepage mismatches, and application crashes
when selecting folder or file paths containing non-ASCII, accented, or international characters on Windows.
"""

import base64
import binascii
import logging
import os
import shutil
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path

from app.core.env_helper import (
    get_cleaned_env,
    get_subprocess_startupinfo,
    run_background_process,
    spawn_background_process,
)

logger = logging.getLogger(__name__)

RULE_IMPORT_EXTENSIONS: tuple[str, ...] = (
    ".hazelrules",
    ".plist",
    ".ini",
    ".xml",
    ".json",
    ".dropit",
)


class NativeDialogError(Exception):
    """Raised when a native directory or file selection dialog fails to launch or run."""


def encode_path_to_base64(path: str) -> str:
    """Encode a UTF-8 path string into a Base64 ASCII string."""
    if not path:
        return ""
    utf8_bytes = path.encode("utf-8")
    base64_bytes = base64.b64encode(utf8_bytes)
    return base64_bytes.decode("ascii")


def decode_base64_to_path(base64_str: str) -> str:
    """Decode a Base64 ASCII string back into a UTF-8 path string."""
    clean_str = base64_str.strip()
    if not clean_str:
        return ""
    decoded_bytes = base64.b64decode(clean_str)
    return decoded_bytes.decode("utf-8")


def _normalize_extensions(extensions: Sequence[str] | None) -> list[str]:
    """Normalize file extension filters into lowercase leading-dot suffixes."""
    raw = extensions if extensions is not None else RULE_IMPORT_EXTENSIONS
    cleaned: list[str] = []
    for ext in raw:
        item = str(ext).strip().lower()
        if not item:
            continue
        if not item.startswith("."):
            item = f".{item}"
        if all(ch.isalnum() or ch in "._-" for ch in item) and item not in cleaned:
            cleaned.append(item)
    return cleaned


def select_native_directory_powershell(
    initial_dir: str | None = None,
) -> str | None:
    """Launch Windows native FolderBrowserDialog via PowerShell with Base64 ASCII output.

    Parameters
    ----------
    initial_dir : str | None, optional
        Initial directory path to open in the folder browser.

    Returns
    -------
    str | None
        Decoded UTF-8 directory path string if selected, or None if cancelled by user.

    Raises
    ------
    NativeDialogError
        If PowerShell fails to launch, exits with non-zero code, or encounters error.
    """
    initial_dir_b64 = encode_path_to_base64(initial_dir) if initial_dir else ""

    # PowerShell script that uses System.Windows.Forms.FolderBrowserDialog and returns Base64 UTF-8 path
    ps_script = (
        "Add-Type -AssemblyName System.Windows.Forms; "
        "$dialog = New-Object System.Windows.Forms.FolderBrowserDialog; "
        "$dialog.Description = 'Select Target Directory'; "
        "$dialog.ShowNewFolderButton = $true; "
        f"$initB64 = '{initial_dir_b64}'; "
        "if ($initB64 -ne '') { "
        "  try { "
        "    $initBytes = [System.Convert]::FromBase64String($initB64); "
        "    $initPath = [System.Text.Encoding]::UTF8.GetString($initBytes); "
        "    if (Test-Path -Path $initPath) { $dialog.SelectedPath = $initPath } "
        "  } catch {} "
        "}; "
        "$res = $dialog.ShowDialog(); "
        "if ($res -eq [System.Windows.Forms.DialogResult]::OK) { "
        "  $bytes = [System.Text.Encoding]::UTF8.GetBytes($dialog.SelectedPath); "
        "  $base64 = [System.Convert]::ToBase64String($bytes); "
        "  Write-Output $base64 "
        "}"
    )

    cmd = [
        "powershell",
        "-NoProfile",
        "-NonInteractive",
        "-ExecutionPolicy",
        "Bypass",
        "-Command",
        ps_script,
    ]

    try:
        # Sanitize PyInstaller environment variables
        env = get_cleaned_env()
        startupinfo = get_subprocess_startupinfo()

        res = run_background_process(
            cmd,
            sandbox=False,
            capture_output=True,
            text=True,
            env=env,
            startupinfo=startupinfo,
            timeout=120,
        )

        if res.returncode != 0:
            err_msg = (
                res.stderr.strip() if res.stderr else f"Exit code {res.returncode}"
            )
            raise NativeDialogError(f"PowerShell folder dialog failed: {err_msg}")

        b64_output = res.stdout.strip()
        if not b64_output:
            # User cancelled selection
            return None

        decoded_path = decode_base64_to_path(b64_output)
        return decoded_path

    except NativeDialogError:
        raise
    except (
        OSError,
        subprocess.SubprocessError,
        UnicodeError,
        binascii.Error,
        ValueError,
    ) as exc:
        raise NativeDialogError(
            f"Failed to execute native directory selection: {exc}"
        ) from exc


def select_native_directory(initial_dir: str | None = None) -> str | None:
    """Launch platform native directory selection dialog using Base64 ASCII communication.

    On Windows, invokes PowerShell FolderBrowserDialog with Base64 output.
    On other platforms or if native tool fails, raises NativeDialogError.

    Parameters
    ----------
    initial_dir : str | None, optional
        Initial directory path to open in the folder browser.

    Returns
    -------
    str | None
        Decoded UTF-8 directory path string if selected, or None if cancelled by user.

    Raises
    ------
    NativeDialogError
        If native folder dialog utility is unsupported or fails to launch.
    """
    if sys.platform == "win32":
        return select_native_directory_powershell(initial_dir)
    else:
        if sys.platform == "darwin":
            try:
                cmd = [
                    "osascript",
                    "-e",
                    'POSIX path of (choose folder with prompt "Select Target Directory")',
                ]
                res = run_background_process(
                    cmd, sandbox=False, capture_output=True, text=True, timeout=60
                )
                if res.returncode == 0 and res.stdout.strip():
                    return res.stdout.strip()
                return None
            except (OSError, subprocess.SubprocessError, ValueError) as exc:
                raise NativeDialogError(
                    f"macOS native folder dialog failed: {exc}"
                ) from exc
        elif sys.platform == "linux":
            try:
                cmd = [
                    "zenity",
                    "--file-selection",
                    "--directory",
                    "--title=Select Target Directory",
                ]
                res = run_background_process(
                    cmd, sandbox=False, capture_output=True, text=True, timeout=60
                )
                if res.returncode == 0 and res.stdout.strip():
                    return res.stdout.strip()
                return None
            except (OSError, subprocess.SubprocessError, ValueError) as exc:
                raise NativeDialogError(
                    f"Linux native folder dialog failed: {exc}"
                ) from exc

        raise NativeDialogError(
            f"Native folder selection not supported on platform '{sys.platform}'"
        )


def select_native_file_powershell(
    initial_dir: str | None = None,
    title: str = "Select Rule File",
    extensions: Sequence[str] | None = None,
) -> str | None:
    """Launch Windows native OpenFileDialog via PowerShell with Base64 UTF-8 communication.

    Parameters
    ----------
    initial_dir : str | None, optional
        Initial directory path to open in the file dialog.
    title : str, optional
        Dialog window title.
    extensions : Sequence[str] | None, optional
        Allowed file extensions (defaults to ``RULE_IMPORT_EXTENSIONS``).

    Returns
    -------
    str | None
        Decoded UTF-8 file path string if selected, or None if cancelled by user.

    Raises
    ------
    NativeDialogError
        If PowerShell fails to launch, exits with non-zero code, or encounters an error.
    """
    clean_exts = _normalize_extensions(extensions)
    if clean_exts:
        wildcards = ";".join(f"*{ext}" for ext in clean_exts)
        filter_spec = f"Rule Files ({wildcards})|{wildcards}|All Files (*.*)|*.*"
    else:
        filter_spec = "All Files (*.*)|*.*"

    init_b64 = encode_path_to_base64(initial_dir) if initial_dir else ""
    title_b64 = encode_path_to_base64(title or "Select Rule File")
    filter_b64 = encode_path_to_base64(filter_spec)

    ps_script = (
        "Add-Type -AssemblyName System.Windows.Forms; "
        "$dlg = New-Object System.Windows.Forms.OpenFileDialog; "
        "$dlg.CheckFileExists = $true; "
        "$dlg.Multiselect = $false; "
        f"$titleBytes = [System.Convert]::FromBase64String('{title_b64}'); "
        "$dlg.Title = [System.Text.Encoding]::UTF8.GetString($titleBytes); "
        f"$filterBytes = [System.Convert]::FromBase64String('{filter_b64}'); "
        "$dlg.Filter = [System.Text.Encoding]::UTF8.GetString($filterBytes); "
        f"$dirB64 = '{init_b64}'; "
        "if ($dirB64 -ne '') { "
        "  try { "
        "    $dirBytes = [System.Convert]::FromBase64String($dirB64); "
        "    $dirPath = [System.Text.Encoding]::UTF8.GetString($dirBytes); "
        "    if (Test-Path -Path $dirPath) { $dlg.InitialDirectory = $dirPath } "
        "  } catch {} "
        "}; "
        "$choice = $dlg.ShowDialog(); "
        "if ($choice -eq [System.Windows.Forms.DialogResult]::OK) { "
        "  $outBytes = [System.Text.Encoding]::UTF8.GetBytes($dlg.FileName); "
        "  Write-Output ([System.Convert]::ToBase64String($outBytes)) "
        "}"
    )

    cmd = [
        "powershell",
        "-NoProfile",
        "-NonInteractive",
        "-ExecutionPolicy",
        "Bypass",
        "-Command",
        ps_script,
    ]

    try:
        res = run_background_process(
            cmd,
            sandbox=False,
            capture_output=True,
            text=True,
            env=get_cleaned_env(),
            startupinfo=get_subprocess_startupinfo(),
            timeout=120,
        )
        if res.returncode != 0:
            detail = res.stderr.strip() if res.stderr else f"Exit code {res.returncode}"
            raise NativeDialogError(f"PowerShell file dialog failed: {detail}")

        encoded_file = res.stdout.strip()
        if not encoded_file:
            return None
        return decode_base64_to_path(encoded_file)
    except NativeDialogError:
        raise
    except (
        OSError,
        subprocess.SubprocessError,
        UnicodeError,
        binascii.Error,
        ValueError,
    ) as exc:
        raise NativeDialogError(
            f"Failed to execute native file selection: {exc}"
        ) from exc


def select_native_file(
    initial_dir: str | None = None,
    title: str = "Select Rule File",
    extensions: Sequence[str] | None = None,
) -> str | None:
    """Launch platform native file selection dialog using offline local OS helpers.

    Parameters
    ----------
    initial_dir : str | None, optional
        Initial directory path to open in the file picker.
    title : str, optional
        Dialog window title or prompt.
    extensions : Sequence[str] | None, optional
        Allowed file extensions (defaults to ``RULE_IMPORT_EXTENSIONS``).

    Returns
    -------
    str | None
        Selected UTF-8 file path string, or None if cancelled by user.

    Raises
    ------
    NativeDialogError
        If native file dialog utility is unavailable or fails to launch.
    """
    clean_exts = _normalize_extensions(extensions)
    safe_title = (title or "Select Rule File").replace('"', "'").replace("\n", " ")

    if sys.platform == "win32":
        return select_native_file_powershell(
            initial_dir=initial_dir,
            title=safe_title,
            extensions=clean_exts,
        )

    env = get_cleaned_env()

    if sys.platform == "darwin":
        script = f'POSIX path of (choose file with prompt "{safe_title}")'
        try:
            res = run_background_process(
                ["osascript", "-e", script],
                sandbox=False,
                capture_output=True,
                text=True,
                env=env,
                timeout=60,
            )
            if res.returncode == 0:
                chosen = res.stdout.strip()
                return chosen or None
            stderr_lower = (res.stderr or "").lower()
            if "user canceled" in stderr_lower or "-128" in stderr_lower:
                return None
            raise NativeDialogError(
                f"macOS native file dialog failed: {res.stderr.strip() or f'Exit code {res.returncode}'}"
            )
        except NativeDialogError:
            raise
        except (OSError, subprocess.SubprocessError, ValueError) as exc:
            raise NativeDialogError(f"macOS native file dialog failed: {exc}") from exc

    if sys.platform == "linux":
        zenity_cmd = [
            "zenity",
            "--file-selection",
            f"--title={safe_title}",
        ]
        if initial_dir:
            norm_dir = os.path.abspath(initial_dir).rstrip(os.sep) + os.sep
            zenity_cmd.append(f"--filename={norm_dir}")
        if clean_exts:
            patterns = " ".join(f"*{ext}" for ext in clean_exts)
            zenity_cmd.append(f"--file-filter=Rule Files ({patterns}) | {patterns}")
            zenity_cmd.append("--file-filter=All Files | *")

        try:
            res = run_background_process(
                zenity_cmd,
                sandbox=False,
                capture_output=True,
                text=True,
                env=env,
                timeout=60,
            )
            if res.returncode == 0:
                chosen = res.stdout.strip()
                return chosen or None
            if res.returncode == 1 and not (
                res.stderr and "cannot open display" in res.stderr.lower()
            ):
                return None
            raise NativeDialogError(
                f"Linux native file dialog failed: {res.stderr.strip() or f'Exit code {res.returncode}'}"
            )
        except NativeDialogError:
            raise
        except (OSError, subprocess.SubprocessError, ValueError) as exc:
            raise NativeDialogError(f"Linux native file dialog failed: {exc}") from exc

    raise NativeDialogError(
        f"Native file selection not supported on platform '{sys.platform}'"
    )


def _validate_existing_os_path(
    path: str | os.PathLike[str] | None,
    action_label: str,
) -> str:
    """Validate and normalize an existing local filesystem path for OS launch actions.

    Parameters
    ----------
    path : str | os.PathLike[str] | None
        Target file or directory path to validate.
    action_label : str
        Human-readable verb phrase for error messages (e.g., ``"open path"``).

    Returns
    -------
    str
        Normalized absolute filesystem path verified to exist on disk.

    Raises
    ------
    NativeDialogError
        If the path is empty, contains null bytes, or does not exist on disk.
    """
    if path is None:
        raise NativeDialogError(f"Cannot {action_label}: target path is empty.")

    try:
        raw_str = os.fspath(path)
    except TypeError as exc:
        raise NativeDialogError(
            f"Cannot {action_label}: invalid path value {path!r}."
        ) from exc

    if not isinstance(raw_str, str):
        raise NativeDialogError(f"Cannot {action_label}: path must be a UTF-8 string.")

    cleaned = raw_str.strip()
    if not cleaned:
        raise NativeDialogError(f"Cannot {action_label}: target path is empty.")
    if "\x00" in cleaned:
        raise NativeDialogError(
            f"Cannot {action_label}: target path contains null byte."
        )

    norm_path = os.path.normpath(os.path.abspath(os.path.expanduser(cleaned)))
    if not os.path.isabs(norm_path):
        raise NativeDialogError(
            f"Cannot {action_label}: path is not absolute: {norm_path}"
        )
    if not os.path.exists(norm_path):
        raise NativeDialogError(
            f"Cannot {action_label}: path does not exist: {norm_path}"
        )
    return norm_path


def open_path_in_os_viewer(path: str | os.PathLike[str]) -> None:
    """Open an existing file or folder in the platform's default desktop application.

    Parameters
    ----------
    path : str | os.PathLike[str]
        Existing file or directory path to launch externally.

    Raises
    ------
    NativeDialogError
        If the path is invalid or missing, or if the OS desktop launcher is unavailable
        or fails to start.
    """
    norm_path = _validate_existing_os_path(path, "open path in OS viewer")

    if sys.platform == "win32":
        startfile_fn = getattr(os, "startfile", None)
        if not callable(startfile_fn):
            raise NativeDialogError(
                "Windows default viewer unavailable: os.startfile is not supported."
            )
        try:
            startfile_fn(norm_path)
            return
        except OSError as exc:
            raise NativeDialogError(
                f"Windows failed to open path '{norm_path}': {exc}"
            ) from exc

    env = get_cleaned_env()

    if sys.platform == "darwin":
        try:
            spawn_background_process(
                ["open", "--", norm_path],
                sandbox=False,
                env=env,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            return
        except (OSError, subprocess.SubprocessError, ValueError) as exc:
            raise NativeDialogError(
                f"macOS failed to open path '{norm_path}': {exc}"
            ) from exc

    if sys.platform == "linux":
        if not (env.get("DISPLAY") or env.get("WAYLAND_DISPLAY")):
            raise NativeDialogError(
                "Linux desktop viewer unavailable: headless session has no DISPLAY or WAYLAND_DISPLAY."
            )
        xdg_open = shutil.which("xdg-open", path=env.get("PATH"))
        if not xdg_open:
            raise NativeDialogError(
                "Linux desktop viewer unavailable: 'xdg-open' was not found on PATH."
            )
        try:
            spawn_background_process(
                [xdg_open, norm_path],
                sandbox=False,
                env=env,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            return
        except (OSError, subprocess.SubprocessError, ValueError) as exc:
            raise NativeDialogError(
                f"Linux failed to open path '{norm_path}': {exc}"
            ) from exc

    raise NativeDialogError(
        f"Opening files in OS viewer is not supported on platform '{sys.platform}'."
    )


def reveal_path_in_file_manager(path: str | os.PathLike[str]) -> None:
    """Reveal an existing file or folder in the platform's native file manager.

    Parameters
    ----------
    path : str | os.PathLike[str]
        Existing file or directory path to reveal in Explorer, Finder, or Linux file manager.

    Raises
    ------
    NativeDialogError
        If the path is invalid or missing, or if no native file manager helper is available.
    """
    norm_path = _validate_existing_os_path(path, "reveal path in file manager")
    env = get_cleaned_env()

    if sys.platform == "win32":
        try:
            spawn_background_process(
                ["explorer.exe", f"/select,{norm_path}"],
                sandbox=False,
                env=env,
                startupinfo=get_subprocess_startupinfo(),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            return
        except (OSError, subprocess.SubprocessError, ValueError) as exc:
            raise NativeDialogError(
                f"Windows Explorer failed to reveal path '{norm_path}': {exc}"
            ) from exc

    if sys.platform == "darwin":
        try:
            spawn_background_process(
                ["open", "-R", "--", norm_path],
                sandbox=False,
                env=env,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            return
        except (OSError, subprocess.SubprocessError, ValueError) as exc:
            raise NativeDialogError(
                f"macOS Finder failed to reveal path '{norm_path}': {exc}"
            ) from exc

    if sys.platform == "linux":
        has_dbus = bool(env.get("DBUS_SESSION_BUS_ADDRESS"))
        has_display = bool(env.get("DISPLAY") or env.get("WAYLAND_DISPLAY"))
        path_env = env.get("PATH")

        if has_dbus:
            file_uri = Path(norm_path).as_uri()
            dbus_send = shutil.which("dbus-send", path=path_env)
            gdbus = shutil.which("gdbus", path=path_env) if not dbus_send else None
            dbus_cmd: list[str] | None = None
            if dbus_send:
                dbus_cmd = [
                    dbus_send,
                    "--session",
                    "--dest=org.freedesktop.FileManager1",
                    "--type=method_call",
                    "/org/freedesktop/FileManager1",
                    "org.freedesktop.FileManager1.ShowItems",
                    f"array:string:{file_uri}",
                    "string:",
                ]
            elif gdbus:
                dbus_cmd = [
                    gdbus,
                    "call",
                    "--session",
                    "--dest",
                    "org.freedesktop.FileManager1",
                    "--object-path",
                    "/org/freedesktop/FileManager1",
                    "--method",
                    "org.freedesktop.FileManager1.ShowItems",
                    f"['{file_uri}']",
                    "",
                ]
            if dbus_cmd is not None:
                try:
                    spawn_background_process(
                        dbus_cmd,
                        sandbox=False,
                        env=env,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                    )
                    return
                except (OSError, subprocess.SubprocessError, ValueError) as exc:
                    if not has_display:
                        raise NativeDialogError(
                            f"Linux D-Bus FileManager1 failed to reveal '{norm_path}': {exc}"
                        ) from exc

        if has_display:
            xdg_open = shutil.which("xdg-open", path=path_env)
            if xdg_open:
                folder_target = (
                    norm_path
                    if os.path.isdir(norm_path)
                    else (os.path.dirname(norm_path) or "/")
                )
                try:
                    spawn_background_process(
                        [xdg_open, folder_target],
                        sandbox=False,
                        env=env,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                    )
                    return
                except (OSError, subprocess.SubprocessError, ValueError) as exc:
                    raise NativeDialogError(
                        f"Linux failed to reveal folder '{folder_target}': {exc}"
                    ) from exc

        raise NativeDialogError(
            "Linux file manager unavailable: headless environment lacks D-Bus FileManager1 and 'xdg-open'."
        )

    raise NativeDialogError(
        f"Revealing paths in file manager is not supported on platform '{sys.platform}'."
    )
