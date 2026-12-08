"""Centralized helper for child process environment sanitization and safe spawning.

Ensures that child processes spawned on Windows run without infinite subprocess
loops, use a clean environment stripped of PyInstaller reference variables,
can resolve decoupled modules from the local cache, and do not pop up terminal windows.
"""

import contextlib
import errno
import logging
import os
import shutil
import subprocess
import sys
from typing import Any

from app.config import get_app_dir

logger = logging.getLogger(__name__)

MACOS_SANDBOX_PROFILE = "(version 1)\n(allow default)\n(deny network-outbound)\n"


def check_linux_sandbox_support() -> bool:
    """Verify that unshare is available and can run successfully at startup."""
    if sys.platform != "linux":
        return False
    try:
        res = subprocess.run(
            ["unshare", "-n", "-r", "true"], capture_output=True, text=True, timeout=2
        )
        return res.returncode == 0
    except Exception:
        logger.debug("Linux sandbox probe failed", exc_info=True)
        return False


def check_macos_sandbox_support() -> bool:
    """Verify that sandbox-exec is available and works with our profile at startup."""
    if sys.platform != "darwin":
        return False
    try:
        res = subprocess.run(
            ["sandbox-exec", "-p", MACOS_SANDBOX_PROFILE, "true"],
            capture_output=True,
            text=True,
            timeout=2,
        )
        return res.returncode == 0
    except Exception:
        logger.debug("macOS sandbox probe failed", exc_info=True)
        return False


if sys.platform == "win32":
    import ctypes
    from ctypes import wintypes

    class SID_AND_ATTRIBUTES(ctypes.Structure):
        """Win32 SID_AND_ATTRIBUTES structure.

        Attributes
        ----------
        Sid : wintypes.LPVOID
            Pointer to a SID structure.
        Attributes : wintypes.DWORD
            Attributes of the SID.
        """

        _fields_ = [
            ("Sid", wintypes.LPVOID),
            ("Attributes", wintypes.DWORD),
        ]

    class PROCESS_INFORMATION(ctypes.Structure):
        """Win32 PROCESS_INFORMATION structure.

        Attributes
        ----------
        hProcess : wintypes.HANDLE
            Handle to the newly created process.
        hThread : wintypes.HANDLE
            Handle to the primary thread of the newly created process.
        dwProcessId : wintypes.DWORD
            Value identifying the process.
        dwThreadId : wintypes.DWORD
            Value identifying the thread.
        """

        _fields_ = [
            ("hProcess", wintypes.HANDLE),
            ("hThread", wintypes.HANDLE),
            ("dwProcessId", wintypes.DWORD),
            ("dwThreadId", wintypes.DWORD),
        ]

    class STARTUPINFOW(ctypes.Structure):
        """Win32 STARTUPINFOW structure.

        Attributes
        ----------
        cb : wintypes.DWORD
            Size of the structure, in bytes.
        lpReserved : wintypes.LPWSTR
            Reserved; must be NULL.
        lpDesktop : wintypes.LPWSTR
            Name of the desktop.
        lpTitle : wintypes.LPWSTR
            Title displayed in the title bar.
        dwX : wintypes.DWORD
            The x-offset of the window.
        dwY : wintypes.DWORD
            The y-offset of the window.
        dwXSize : wintypes.DWORD
            The width of the window.
        dwYSize : wintypes.DWORD
            The height of the window.
        dwXCountChars : wintypes.DWORD
            The screen buffer width in character columns.
        dwYCountChars : wintypes.DWORD
            The screen buffer height in character rows.
        dwFillAttribute : wintypes.DWORD
            The initial text and background colors.
        dwFlags : wintypes.DWORD
            Bitfield determining window properties.
        wShowWindow : wintypes.WORD
            Show window value.
        cbReserved2 : wintypes.WORD
            Reserved; must be 0.
        lpReserved2 : ctypes.POINTER(ctypes.c_byte)
            Reserved; must be NULL.
        hStdInput : wintypes.HANDLE
            Handle to the standard input device.
        hStdOutput : wintypes.HANDLE
            Handle to the standard output device.
        hStdError : wintypes.HANDLE
            Handle to the standard error device.
        """

        _fields_ = [
            ("cb", wintypes.DWORD),
            ("lpReserved", wintypes.LPWSTR),
            ("lpDesktop", wintypes.LPWSTR),
            ("lpTitle", wintypes.LPWSTR),
            ("dwX", wintypes.DWORD),
            ("dwY", wintypes.DWORD),
            ("dwXSize", wintypes.DWORD),
            ("dwYSize", wintypes.DWORD),
            ("dwXCountChars", wintypes.DWORD),
            ("dwYCountChars", wintypes.DWORD),
            ("dwFillAttribute", wintypes.DWORD),
            ("dwFlags", wintypes.DWORD),
            ("wShowWindow", wintypes.WORD),
            ("cbReserved2", wintypes.WORD),
            ("lpReserved2", ctypes.POINTER(ctypes.c_byte)),
            ("hStdInput", wintypes.HANDLE),
            ("hStdOutput", wintypes.HANDLE),
            ("hStdError", wintypes.HANDLE),
        ]

    def create_unicode_env_block(env_dict):
        """Create a Win32 unicode environment block from an environment dictionary.

        Parameters
        ----------
        env_dict : dict
            A dictionary of environment variables.

        Returns
        -------
        ctypes.Array or None
            A ctypes unicode character buffer, or None if the input dictionary is empty.
        """
        if not env_dict:
            return None
        block_elements = []
        for k, v in env_dict.items():
            block_elements.append(f"{k}={v}\0")
        block_str = "".join(block_elements) + "\0"
        return ctypes.create_unicode_buffer(block_str)

    class RestrictedPopen(subprocess.Popen):
        """A subclass of Popen that executes child processes under a restricted token on Windows."""

        def _close_pipe_fds(self, *args, **kwargs):
            close_pipe_fds = getattr(super(), "_close_pipe_fds", None)
            if callable(close_pipe_fds):
                with contextlib.suppress(OSError):
                    close_pipe_fds(*args, **kwargs)

        def _execute_child(self, *args, **kwargs):
            # Safe extraction helper for variable signatures across Python versions
            def get_arg(idx, name, default=None):
                if len(args) > idx:
                    return args[idx]
                return kwargs.get(name, default)

            child_args = get_arg(0, "args")
            executable = get_arg(1, "executable")
            _preexec_fn = get_arg(2, "preexec_fn")
            _close_fds = get_arg(3, "close_fds")
            _pass_fds = get_arg(4, "pass_fds")
            cwd = get_arg(5, "cwd")
            env = get_arg(6, "env")
            startupinfo = get_arg(7, "startupinfo")
            creationflags = get_arg(8, "creationflags", 0)
            _shell = get_arg(9, "shell", False)
            p2cread = get_arg(10, "p2cread")
            p2cwrite = get_arg(11, "p2cwrite")
            c2pread = get_arg(12, "c2pread")
            c2pwrite = get_arg(13, "c2pwrite")
            errread = get_arg(14, "errread")
            errwrite = get_arg(15, "errwrite")

            advapi32 = ctypes.windll.advapi32
            kernel32 = ctypes.windll.kernel32

            # Configure ctypes function signatures
            advapi32.ConvertStringSidToSidW.argtypes = [
                wintypes.LPCWSTR,
                ctypes.POINTER(wintypes.LPVOID),
            ]
            advapi32.ConvertStringSidToSidW.restype = wintypes.BOOL

            advapi32.CreateRestrictedToken.argtypes = [
                wintypes.HANDLE,
                wintypes.DWORD,
                wintypes.DWORD,
                ctypes.POINTER(SID_AND_ATTRIBUTES),
                wintypes.DWORD,
                wintypes.LPVOID,
                wintypes.DWORD,
                ctypes.POINTER(SID_AND_ATTRIBUTES),
                ctypes.POINTER(wintypes.HANDLE),
            ]
            advapi32.CreateRestrictedToken.restype = wintypes.BOOL

            advapi32.DuplicateTokenEx.argtypes = [
                wintypes.HANDLE,
                wintypes.DWORD,
                wintypes.LPVOID,
                ctypes.c_int,
                ctypes.c_int,
                ctypes.POINTER(wintypes.HANDLE),
            ]
            advapi32.DuplicateTokenEx.restype = wintypes.BOOL

            advapi32.CreateProcessAsUserW.argtypes = [
                wintypes.HANDLE,
                wintypes.LPCWSTR,
                wintypes.LPWSTR,
                wintypes.LPVOID,
                wintypes.LPVOID,
                wintypes.BOOL,
                wintypes.DWORD,
                wintypes.LPVOID,
                wintypes.LPCWSTR,
                ctypes.POINTER(STARTUPINFOW),
                ctypes.POINTER(PROCESS_INFORMATION),
            ]
            advapi32.CreateProcessAsUserW.restype = wintypes.BOOL

            # 1. Open current process token
            current_process = kernel32.GetCurrentProcess()
            token_handle = wintypes.HANDLE()
            # TOKEN_DUPLICATE (0x0002) | TOKEN_QUERY (0x0008)
            if not advapi32.OpenProcessToken(
                current_process, 0x0002 | 0x0008, ctypes.byref(token_handle)
            ):
                raise ctypes.WinError()

            # 2. Create restricting SID for S-1-5-12
            p_sid = wintypes.LPVOID()
            if not advapi32.ConvertStringSidToSidW("S-1-5-12", ctypes.byref(p_sid)):
                kernel32.CloseHandle(token_handle)
                raise ctypes.WinError()

            restricting_sid = SID_AND_ATTRIBUTES()
            restricting_sid.Sid = p_sid
            restricting_sid.Attributes = 0

            # 3. Call CreateRestrictedToken with DISABLE_MAX_PRIVILEGE (0x1)
            restricted_token = wintypes.HANDLE()
            if not advapi32.CreateRestrictedToken(
                token_handle,
                1,  # DISABLE_MAX_PRIVILEGE
                0,
                None,
                0,
                None,
                1,
                ctypes.byref(restricting_sid),
                ctypes.byref(restricted_token),
            ):
                kernel32.CloseHandle(token_handle)
                kernel32.LocalFree(p_sid)
                raise ctypes.WinError()

            # Duplicate the token as a primary token for CreateProcessAsUserW
            primary_token = wintypes.HANDLE()
            # SecurityImpersonation = 2, TokenPrimary = 1
            if not advapi32.DuplicateTokenEx(
                restricted_token,
                0,  # 0 or MAXIMUM_ALLOWED copies source token's access rights
                None,
                2,
                1,
                ctypes.byref(primary_token),
            ):
                kernel32.CloseHandle(restricted_token)
                kernel32.CloseHandle(token_handle)
                kernel32.LocalFree(p_sid)
                raise ctypes.WinError()

            # Clean up temporary handles
            kernel32.CloseHandle(restricted_token)
            kernel32.CloseHandle(token_handle)
            kernel32.LocalFree(p_sid)

            # 4. Build STARTUPINFOW
            si = STARTUPINFOW()
            si.cb = ctypes.sizeof(STARTUPINFOW)
            si.dwFlags = 0
            if startupinfo:
                si.dwFlags = startupinfo.dwFlags
                si.wShowWindow = startupinfo.wShowWindow

            # Redirect handles
            if p2cread is not None and p2cread != -1:
                si.hStdInput = int(p2cread)
                si.dwFlags |= 0x00000100  # STARTF_USESTDHANDLES
            elif startupinfo and startupinfo.hStdInput is not None:
                si.hStdInput = int(startupinfo.hStdInput)
                si.dwFlags |= 0x00000100

            if c2pwrite is not None and c2pwrite != -1:
                si.hStdOutput = int(c2pwrite)
                si.dwFlags |= 0x00000100
            elif startupinfo and startupinfo.hStdOutput is not None:
                si.hStdOutput = int(startupinfo.hStdOutput)
                si.dwFlags |= 0x00000100

            if errwrite is not None and errwrite != -1:
                si.hStdError = int(errwrite)
                si.dwFlags |= 0x00000100
            elif startupinfo and startupinfo.hStdError is not None:
                si.hStdError = int(startupinfo.hStdError)
                si.dwFlags |= 0x00000100

            # If STARTF_USESTDHANDLES is set, all standard handles must be valid and inheritable.
            # Fill any missing/None standard handles with a guaranteed valid and inheritable handle to NUL.
            null_fd = None
            if si.dwFlags & 0x00000100:  # STARTF_USESTDHANDLES
                import msvcrt

                try:
                    null_fd = os.open("NUL", os.O_RDWR)
                    os.set_inheritable(null_fd, True)
                    null_handle = msvcrt.get_osfhandle(null_fd)
                except OSError:
                    null_handle = None

                if not si.hStdInput:
                    si.hStdInput = null_handle
                if not si.hStdOutput:
                    si.hStdOutput = null_handle
                if not si.hStdError:
                    si.hStdError = null_handle

            inherit_handles = True if (si.dwFlags & 0x00000100) else False

            # Ensure all assigned standard handles are inheritable
            duplicated_handles = []
            if inherit_handles:
                try:
                    import _winapi

                    curr_proc_raw = kernel32.GetCurrentProcess()
                    # We can use _winapi.DuplicateHandle if available
                    for handle_name in ("hStdInput", "hStdOutput", "hStdError"):
                        h = getattr(si, handle_name, None)
                        if h and h != -1 and h != 0xFFFFFFFF:
                            try:
                                # DUPLICATE_SAME_ACCESS = 2
                                dup = _winapi.DuplicateHandle(
                                    curr_proc_raw,
                                    int(h),
                                    curr_proc_raw,
                                    0,
                                    True,  # bInheritHandle
                                    2,  # DUPLICATE_SAME_ACCESS
                                )
                                setattr(si, handle_name, dup)
                                duplicated_handles.append(dup)
                            except Exception:
                                logger.debug(
                                    f"Could not duplicate {handle_name} as inheritable",
                                    exc_info=True,
                                )
                except Exception:
                    logger.debug(
                        "Could not make standard handles inheritable", exc_info=True
                    )

            # Convert cmd line
            if isinstance(child_args, list):
                cmd_line = subprocess.list2cmdline(child_args)
            else:
                cmd_line = child_args

            # 5. Convert env and pass CREATE_UNICODE_ENVIRONMENT
            env_block = create_unicode_env_block(env)
            creationflags |= 0x00000400  # CREATE_UNICODE_ENVIRONMENT

            # 6. Execute CreateProcessAsUserW
            pi = PROCESS_INFORMATION()
            try:
                success = advapi32.CreateProcessAsUserW(
                    primary_token,
                    executable,
                    cmd_line,
                    None,
                    None,
                    inherit_handles,
                    creationflags,
                    env_block,
                    cwd,
                    ctypes.byref(si),
                    ctypes.byref(pi),
                )
            finally:
                if null_fd is not None:
                    with contextlib.suppress(OSError):
                        os.close(null_fd)
                for dup in duplicated_handles:
                    try:
                        kernel32.CloseHandle(dup)
                    except Exception:
                        logger.debug("Could not close duplicated handle", exc_info=True)

            # Close primary token as we no longer need it to spawn
            kernel32.CloseHandle(primary_token)

            if not success:
                raise ctypes.WinError()

            # 7. Handle process handle extraction, close thread handle, and close parent/child pipes
            if hasattr(subprocess, "Handle") and pi.hProcess is not None:
                self._handle = subprocess.Handle(pi.hProcess)
            else:
                self._handle = pi.hProcess

            self.pid = pi.dwProcessId
            if pi.hThread:
                kernel32.CloseHandle(pi.hThread)

            self._child_created = True

            # Use the safe _close_pipe_fds implementation to close child ends of pipes
            self._close_pipe_fds(
                p2cread, p2cwrite, c2pread, c2pwrite, errread, errwrite
            )


else:

    class RestrictedPopen:
        """Fallback mock/placeholder of RestrictedPopen for non-Windows platforms."""


def check_windows_sandbox_support() -> bool:
    """Verify that required Win32 APIs for restricted tokens are available and functional."""
    if sys.platform != "win32":
        return False
    try:
        import ctypes

        advapi32 = ctypes.windll.advapi32
        _ = advapi32.CreateRestrictedToken
        _ = advapi32.ConvertStringSidToSidW
        _ = advapi32.DuplicateTokenEx
        _ = advapi32.CreateProcessAsUserW

        # Live Probe / Test: Try spawning a tiny restricted subprocess with pipes to verify end-to-end functionality
        try:
            import subprocess

            cmd = ["cmd.exe", "/c", "exit 0"]
            startupinfo = subprocess.STARTUPINFO()
            startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
            startupinfo.wShowWindow = 0  # SW_HIDE

            proc = RestrictedPopen(
                cmd,
                startupinfo=startupinfo,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            try:
                proc.wait(timeout=1.0)
            finally:
                with contextlib.suppress(OSError):
                    if proc.stdout:
                        proc.stdout.close()
                with contextlib.suppress(OSError):
                    if proc.stderr:
                        proc.stderr.close()
            return True
        except Exception as probe_e:
            import logging

            logging.warning(
                f"Windows sandboxing live probe failed: {probe_e}. Disabling sandboxing.",
                exc_info=True,
            )
            return False

    except Exception:
        logger.debug("Windows sandbox API check failed", exc_info=True)
        return False


# OS Detection & Capability Check at Startup
SANDBOX_SUPPORTED = False

if sys.platform == "linux":
    SANDBOX_SUPPORTED = check_linux_sandbox_support()
elif sys.platform == "darwin":
    SANDBOX_SUPPORTED = check_macos_sandbox_support()
elif sys.platform == "win32":
    SANDBOX_SUPPORTED = check_windows_sandbox_support()


def get_cleaned_env(env: dict | None = None) -> dict:
    """Return a copy of the environment dictionary with PyInstaller-specific variables removed.

    This also explicitly injects the local cache directory into PYTHONPATH.

    Parameters
    ----------
    env : dict, optional
        An environment dictionary to clean. If None, copies and cleans os.environ.

    Returns
    -------
    dict
        A cleaned environment dictionary.
    """
    if env is None:
        env = os.environ.copy()
    else:
        env = env.copy()

    # Remove package-specific variables (such as _MEIPASS and PYTHONPATH)
    env.pop("_MEIPASS", None)
    env.pop("PYTHONPATH", None)

    # Explicitly inject the local cache directory into the search path (PYTHONPATH)
    cache_dir = get_app_dir() / "cache"
    cache_dir.mkdir(parents=True, exist_ok=True)
    env["PYTHONPATH"] = str(cache_dir)

    return env


def get_subprocess_startupinfo():
    """Return a STARTUPINFO object that hides the console window on Windows.

    Returns
    -------
    subprocess.STARTUPINFO or None
        The startupinfo object configuring a hidden window on Windows, or None on other platforms.
    """
    if sys.platform == "win32":
        if hasattr(subprocess, "STARTUPINFO"):
            startupinfo = subprocess.STARTUPINFO()
            startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
            startupinfo.wShowWindow = 0  # SW_HIDE
            return startupinfo
    return None


def _ensure_sandbox_executable(cmd: Any, env: dict[str, str] | None = None) -> None:
    """Verify the target command exists before wrapping in Linux ``unshare`` + ``sh``.

    Raises ``FileNotFoundError`` matching un-sandboxed ``subprocess.Popen``
    semantics so missing binaries do not silently exit with shell code 127.
    """
    if not cmd:
        return
    executable = str(cmd[0])
    if not executable:
        return
    if os.path.sep in executable or (os.path.altsep and os.path.altsep in executable):
        if os.path.isfile(executable) and os.access(executable, os.X_OK):
            return
        raise FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT), executable)
    search_path = (env or os.environ).get("PATH")
    if shutil.which(executable, path=search_path) is None:
        raise FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT), executable)


def spawn_background_process(cmd, sandbox: bool = SANDBOX_SUPPORTED, **kwargs):
    """Spawn a background process asynchronously with platform-specific sandboxing if sandbox=True.

    Parameters
    ----------
    cmd : list of str
        The command line arguments to execute.
    sandbox : bool, default=SANDBOX_SUPPORTED
        If True, executes under a platform-specific sandbox constraint (e.g. unshare on Linux, sandbox-exec on macOS, restricted token on Windows).
    **kwargs : dict
        Additional keyword arguments passed to subprocess.Popen.

    Returns
    -------
    subprocess.Popen or RestrictedPopen
        The spawned child process.

    Raises
    ------
    PermissionError
        If sandboxing is requested but not supported/initialized on the current platform.
    """
    if sandbox:
        if not SANDBOX_SUPPORTED:
            raise PermissionError(
                "Subprocess sandboxing is enabled but not supported or failed to initialize on this platform."
            )

        if sys.platform == "linux":
            effective_env = get_cleaned_env(kwargs.get("env"))
            _ensure_sandbox_executable(cmd, effective_env)
            cmd = [
                "unshare",
                "-n",
                "-r",
                "sh",
                "-c",
                'ip link set lo up && exec "$@"',
                "--",
            ] + list(cmd)
        elif sys.platform == "darwin":
            cmd = ["sandbox-exec", "-p", MACOS_SANDBOX_PROFILE] + list(cmd)
        elif sys.platform == "win32":
            if "env" not in kwargs:
                kwargs["env"] = get_cleaned_env()
            else:
                kwargs["env"] = get_cleaned_env(kwargs["env"])

            if "startupinfo" not in kwargs:
                kwargs["startupinfo"] = get_subprocess_startupinfo()

            return RestrictedPopen(cmd, **kwargs)

    # Un-sandboxed execution (or fallback / non-win32 non-sandbox)
    if "env" not in kwargs:
        kwargs["env"] = get_cleaned_env()
    else:
        kwargs["env"] = get_cleaned_env(kwargs["env"])

    if "startupinfo" not in kwargs and sys.platform == "win32":
        kwargs["startupinfo"] = get_subprocess_startupinfo()

    return subprocess.Popen(cmd, **kwargs)


def run_background_process(cmd, sandbox: bool = SANDBOX_SUPPORTED, **kwargs):
    """Run a background process synchronously with platform-specific sandboxing if sandbox=True.

    Parameters
    ----------
    cmd : list of str
        The command line arguments to execute.
    sandbox : bool, default=SANDBOX_SUPPORTED
        If True, executes under a platform-specific sandbox constraint (e.g. unshare on Linux, sandbox-exec on macOS, restricted token on Windows).
    **kwargs : dict
        Additional keyword arguments passed to subprocess.run.

    Returns
    -------
    subprocess.CompletedProcess
        The result of the synchronous run.

    Raises
    ------
    PermissionError
        If sandboxing is requested but not supported/initialized on the current platform.
    """
    if sandbox:
        if not SANDBOX_SUPPORTED:
            raise PermissionError(
                "Subprocess sandboxing is enabled but not supported or failed to initialize on this platform."
            )

        if sys.platform == "linux":
            effective_env = get_cleaned_env(kwargs.get("env"))
            _ensure_sandbox_executable(cmd, effective_env)
            cmd = [
                "unshare",
                "-n",
                "-r",
                "sh",
                "-c",
                'ip link set lo up && exec "$@"',
                "--",
            ] + list(cmd)
        elif sys.platform == "darwin":
            cmd = ["sandbox-exec", "-p", MACOS_SANDBOX_PROFILE] + list(cmd)
        elif sys.platform == "win32":
            if "env" not in kwargs:
                kwargs["env"] = get_cleaned_env()
            else:
                kwargs["env"] = get_cleaned_env(kwargs["env"])

            if "startupinfo" not in kwargs:
                kwargs["startupinfo"] = get_subprocess_startupinfo()

            orig_popen = subprocess.Popen
            try:
                setattr(subprocess, "Popen", RestrictedPopen)
                return subprocess.run(cmd, **kwargs)
            finally:
                setattr(subprocess, "Popen", orig_popen)

    # Un-sandboxed execution
    if "env" not in kwargs:
        kwargs["env"] = get_cleaned_env()
    else:
        kwargs["env"] = get_cleaned_env(kwargs["env"])

    if "startupinfo" not in kwargs and sys.platform == "win32":
        kwargs["startupinfo"] = get_subprocess_startupinfo()

    return subprocess.run(cmd, **kwargs)


def is_cuda_available() -> bool:
    """Check if PyTorch CUDA capability is available.

    Returns
    -------
    bool
        True if CUDA is available, False otherwise.
    """
    try:
        import torch

        return torch.cuda.is_available()
    except Exception:
        logger.debug("CUDA availability check failed", exc_info=True)
        return False


def is_mps_available() -> bool:
    """Check if PyTorch MPS capability is available.

    Returns
    -------
    bool
        True if MPS is available, False otherwise.
    """
    try:
        import torch

        return hasattr(torch.backends, "mps") and torch.backends.mps.is_available()
    except Exception:
        logger.debug("MPS availability check failed", exc_info=True)
        return False
