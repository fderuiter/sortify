"""Native OS directory and file selection dialog helpers using Base64-encoded communication.

Prevents character corruption, console codepage mismatches, and application crashes
when selecting folder or file paths containing non-ASCII, accented, or international characters on Windows.
"""

import base64
import binascii
import logging
import os
import subprocess
import sys
from collections.abc import Sequence

from app.core.env_helper import (
    get_cleaned_env,
    get_subprocess_startupinfo,
    run_background_process,
)

logger = logging.getLogger(__name__)

RULE_IMPORT_EXTENSIONS: tuple[str, ...] = (
    ".hazelrules",
    ".plist",
    ".ini",
    ".xml",
    ".json",
    ".dropit",
    ".yaml",
    ".yml",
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


def _resolve_initial_dir(initial_dir: str | None) -> str | None:
    """Return the normalized absolute path if ``initial_dir`` exists on disk."""
    if not initial_dir:
        return None
    raw_initial_dir = str(initial_dir).strip()
    if not raw_initial_dir:
        return None
    candidate = os.path.abspath(os.path.expanduser(raw_initial_dir))
    return candidate if os.path.isdir(candidate) else None


def _run_powershell_dialog(
    ps_script: str,
    dialog_label: str,
    exec_label: str,
) -> str | None:
    """Execute a Windows PowerShell dialog script and decode its Base64 UTF-8 output."""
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
            detail = (res.stderr or "").strip() or f"Exit code {res.returncode}"
            raise NativeDialogError(
                f"PowerShell {dialog_label} dialog failed: {detail}"
            )

        encoded_output = (res.stdout or "").strip()
        if not encoded_output:
            return None
        return decode_base64_to_path(encoded_output)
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
            f"Failed to execute native {exec_label} selection: {exc}"
        ) from exc


def _run_osascript_dialog(
    verb: str,
    prompt: str,
    dialog_label: str,
    initial_dir: str | None = None,
    default_filename: str | None = None,
) -> str | None:
    """Execute a macOS ``osascript`` file or folder picker with argv-safe options."""
    script_args: list[str] = []
    clauses: list[str] = [f'with prompt "{prompt}"']
    if initial_dir:
        script_args.append(initial_dir)
        clauses.append(
            f"default location (POSIX file (item {len(script_args)} of argv))"
        )
    if default_filename:
        script_args.append(default_filename)
        clauses.append(f"default name (item {len(script_args)} of argv)")

    clause_str = " ".join(clauses)
    if script_args:
        cmd = [
            "osascript",
            "-e",
            (f"on run argv\n    POSIX path of ({verb} {clause_str})\nend run"),
            "--",
            *script_args,
        ]
    else:
        cmd = [
            "osascript",
            "-e",
            f"POSIX path of ({verb} {clause_str})",
        ]

    try:
        res = run_background_process(
            cmd,
            sandbox=False,
            capture_output=True,
            text=True,
            env=get_cleaned_env(),
            timeout=60,
        )
        if res.returncode == 0:
            chosen = (res.stdout or "").strip()
            return chosen or None
        stderr_text = (res.stderr or "").strip()
        stderr_lower = stderr_text.lower()
        if "user canceled" in stderr_lower or "-128" in stderr_lower:
            return None
        raise NativeDialogError(
            f"macOS native {dialog_label} dialog failed: "
            f"{stderr_text or f'Exit code {res.returncode}'}"
        )
    except NativeDialogError:
        raise
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        raise NativeDialogError(
            f"macOS native {dialog_label} dialog failed: {exc}"
        ) from exc


def _run_zenity_dialog(
    extra_args: Sequence[str],
    title: str,
    dialog_label: str,
    initial_dir: str | None = None,
    default_filename: str | None = None,
    extensions: Sequence[str] = (),
) -> str | None:
    """Execute a Linux ``zenity`` file or folder selection dialog."""
    cmd = [
        "zenity",
        "--file-selection",
        *extra_args,
        f"--title={title}",
    ]
    if initial_dir and default_filename:
        cmd.append(f"--filename={os.path.join(initial_dir, default_filename)}")
    elif initial_dir:
        norm_dir = initial_dir.rstrip(os.sep) + os.sep
        cmd.append(f"--filename={norm_dir}")
    elif default_filename:
        cmd.append(f"--filename={default_filename}")
    if extensions:
        patterns = " ".join(f"*{ext}" for ext in extensions)
        cmd.append(f"--file-filter=Rule Files ({patterns}) | {patterns}")
        cmd.append("--file-filter=All Files | *")

    try:
        res = run_background_process(
            cmd,
            sandbox=False,
            capture_output=True,
            text=True,
            env=get_cleaned_env(),
            timeout=60,
        )
        if res.returncode == 0:
            chosen = (res.stdout or "").strip()
            return chosen or None
        stderr_text = (res.stderr or "").strip()
        stderr_lower = stderr_text.lower()
        is_display_error = (
            "cannot open display" in stderr_lower
            or "unable to init server" in stderr_lower
        )
        if res.returncode == 1 and not is_display_error:
            return None
        raise NativeDialogError(
            f"Linux native {dialog_label} dialog failed: "
            f"{stderr_text or f'Exit code {res.returncode}'}"
        )
    except NativeDialogError:
        raise
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        raise NativeDialogError(
            f"Linux native {dialog_label} dialog failed: {exc}"
        ) from exc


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

    return _run_powershell_dialog(ps_script, "folder", "directory")


def select_native_directory(initial_dir: str | None = None) -> str | None:
    """Launch platform native directory selection dialog.

    On Windows, invokes PowerShell FolderBrowserDialog with Base64 output.
    On macOS and Linux, invokes ``osascript`` or ``zenity`` with a sanitized
    environment and optional ``initial_dir`` when that directory exists on disk.
    On unsupported platforms or if the native tool fails, raises NativeDialogError.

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

    resolved_initial_dir = _resolve_initial_dir(initial_dir)

    if sys.platform == "darwin":
        return _run_osascript_dialog(
            verb="choose folder",
            prompt="Select Target Directory",
            dialog_label="folder",
            initial_dir=resolved_initial_dir,
        )

    if sys.platform == "linux":
        return _run_zenity_dialog(
            extra_args=("--directory",),
            title="Select Target Directory",
            dialog_label="folder",
            initial_dir=resolved_initial_dir,
        )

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

    return _run_powershell_dialog(ps_script, "file", "file")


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

    resolved_initial_dir = _resolve_initial_dir(initial_dir)

    if sys.platform == "darwin":
        return _run_osascript_dialog(
            verb="choose file",
            prompt=safe_title,
            dialog_label="file",
            initial_dir=resolved_initial_dir,
        )

    if sys.platform == "linux":
        return _run_zenity_dialog(
            extra_args=(),
            title=safe_title,
            dialog_label="file",
            initial_dir=resolved_initial_dir,
            extensions=clean_exts,
        )

    raise NativeDialogError(
        f"Native file selection not supported on platform '{sys.platform}'"
    )


def select_native_save_file_powershell(
    initial_dir: str | None = None,
    default_filename: str | None = None,
    title: str = "Export Rules",
    extensions: Sequence[str] | None = None,
) -> str | None:
    """Launch Windows native SaveFileDialog via PowerShell with Base64 UTF-8 communication.

    Parameters
    ----------
    initial_dir : str | None, optional
        Initial directory path to open in the save dialog.
    default_filename : str | None, optional
        Suggested default file name (e.g. ``exported_rules.json``).
    title : str, optional
        Dialog window title.
    extensions : Sequence[str] | None, optional
        Allowed file extensions for the dialog filter.

    Returns
    -------
    str | None
        Decoded UTF-8 destination file path if confirmed, or None if cancelled.

    Raises
    ------
    NativeDialogError
        If PowerShell fails to launch, exits with non-zero code, or encounters an error.
    """
    clean_exts = _normalize_extensions(extensions) if extensions is not None else []
    if clean_exts:
        wildcards = ";".join(f"*{ext}" for ext in clean_exts)
        filter_spec = f"Rule Files ({wildcards})|{wildcards}|All Files (*.*)|*.*"
        default_ext = clean_exts[0].lstrip(".")
    else:
        filter_spec = "All Files (*.*)|*.*"
        default_ext = ""

    init_b64 = encode_path_to_base64(initial_dir) if initial_dir else ""
    name_b64 = encode_path_to_base64(default_filename) if default_filename else ""
    title_b64 = encode_path_to_base64(title or "Export Rules")
    filter_b64 = encode_path_to_base64(filter_spec)
    default_ext_b64 = encode_path_to_base64(default_ext) if default_ext else ""

    ps_script = (
        "Add-Type -AssemblyName System.Windows.Forms; "
        "$dlg = New-Object System.Windows.Forms.SaveFileDialog; "
        "$dlg.OverwritePrompt = $true; "
        "$dlg.AddExtension = $true; "
        f"$titleBytes = [System.Convert]::FromBase64String('{title_b64}'); "
        "$dlg.Title = [System.Text.Encoding]::UTF8.GetString($titleBytes); "
        f"$filterBytes = [System.Convert]::FromBase64String('{filter_b64}'); "
        "$dlg.Filter = [System.Text.Encoding]::UTF8.GetString($filterBytes); "
        f"$extB64 = '{default_ext_b64}'; "
        "if ($extB64 -ne '') { "
        "  $dlg.DefaultExt = [System.Text.Encoding]::UTF8.GetString([System.Convert]::FromBase64String($extB64)) "
        "}; "
        f"$nameB64 = '{name_b64}'; "
        "if ($nameB64 -ne '') { "
        "  $dlg.FileName = [System.Text.Encoding]::UTF8.GetString([System.Convert]::FromBase64String($nameB64)) "
        "}; "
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

    return _run_powershell_dialog(ps_script, "save", "save file")


def select_native_save_file(
    initial_dir: str | None = None,
    default_filename: str | None = None,
    title: str = "Export Rules",
    extensions: Sequence[str] | None = None,
) -> str | None:
    """Launch platform native Save-As file selection dialog using offline local OS helpers.

    Parameters
    ----------
    initial_dir : str | None, optional
        Initial directory path to open in the save dialog.
    default_filename : str | None, optional
        Suggested default file name (e.g. ``exported_rules.json``).
    title : str, optional
        Dialog window title or prompt.
    extensions : Sequence[str] | None, optional
        Allowed file extensions for the dialog filter.

    Returns
    -------
    str | None
        Selected UTF-8 destination file path string, or None if cancelled by user.

    Raises
    ------
    NativeDialogError
        If native save dialog utility is unavailable or fails to launch.
    """
    clean_exts = _normalize_extensions(extensions) if extensions is not None else []
    safe_title = (title or "Export Rules").replace('"', "'").replace("\n", " ")
    clean_filename = (
        os.path.basename(str(default_filename).strip()) if default_filename else ""
    )

    if sys.platform == "win32":
        return select_native_save_file_powershell(
            initial_dir=initial_dir,
            default_filename=clean_filename or None,
            title=safe_title,
            extensions=clean_exts if extensions is not None else None,
        )

    resolved_initial_dir = _resolve_initial_dir(initial_dir)

    if sys.platform == "darwin":
        return _run_osascript_dialog(
            verb="choose file name",
            prompt=safe_title,
            dialog_label="save",
            initial_dir=resolved_initial_dir,
            default_filename=clean_filename or None,
        )

    if sys.platform == "linux":
        return _run_zenity_dialog(
            extra_args=("--save", "--confirm-overwrite"),
            title=safe_title,
            dialog_label="save",
            initial_dir=resolved_initial_dir,
            default_filename=clean_filename or None,
            extensions=clean_exts,
        )

    raise NativeDialogError(
        f"Native save file selection not supported on platform '{sys.platform}'"
    )
