"""Unified Resilient File Operations Module.

Provides a centralized, single standardized retry timing and count profile on Windows
for moving, deleting, hashing, and cleaning up directories.
"""

import ctypes
import errno
import gc
import hashlib
import logging
import os
import shutil
import stat
import sys
import threading
import time
import uuid
import zlib
from collections.abc import Callable, Mapping, Sequence
from contextlib import contextmanager, suppress
from typing import Any

from app.core.exceptions import PartialMoveError
from app.core.path_utils import is_junction_path

# Centralized Retry Engine configuration
IS_WINDOWS = sys.platform == "win32"

# Single standardized retry timing and count profile on Windows:
# 15 attempts with 0.05 seconds sleep delay.
# macOS and Linux bypass retry cycles entirely (1 attempt, 0.0s delay).
MAX_ATTEMPTS = 15 if IS_WINDOWS else 1
RETRY_DELAY = 0.05 if IS_WINDOWS else 0.0


def _is_same_path(p1: str, p2: str) -> bool:
    if p1 is None or p2 is None:
        return p1 == p2
    try:
        if os.path.lexists(p1) and os.path.lexists(p2):
            return os.path.samefile(p1, p2)
    except OSError:
        pass
    return os.path.normcase(os.path.abspath(p1)) == os.path.normcase(
        os.path.abspath(p2)
    )


_RENAME_NOREPLACE_LINUX = 1
_RENAME_EXCL_DARWIN = 0x4
_AT_FDCWD = -100
_native_noreplace_fn = None
_native_noreplace_loaded = False
# Serialises the last-resort check-then-rename within this process.
_noreplace_fallback_lock = threading.Lock()
_LINK_UNSUPPORTED = {
    errno.EPERM,
    errno.EMLINK,
    getattr(errno, "ENOTSUP", errno.EPERM),
    getattr(errno, "EOPNOTSUPP", errno.EPERM),
}
_NOREPLACE_UNSUPPORTED = {
    errno.EINVAL,
    errno.ENOSYS,
    getattr(errno, "ENOTSUP", errno.EINVAL),
    getattr(errno, "EOPNOTSUPP", errno.EINVAL),
}


def _load_native_noreplace():
    """Return a callable ``(src_bytes, dst_bytes) -> errno`` for an exclusive rename, or None."""
    global _native_noreplace_fn, _native_noreplace_loaded
    if _native_noreplace_loaded:
        return _native_noreplace_fn
    _native_noreplace_loaded = True
    try:
        libc = ctypes.CDLL(None, use_errno=True)
        if sys.platform.startswith("linux") and hasattr(libc, "renameat2"):
            fn = libc.renameat2
            fn.argtypes = [
                ctypes.c_int,
                ctypes.c_char_p,
                ctypes.c_int,
                ctypes.c_char_p,
                ctypes.c_uint,
            ]
            fn.restype = ctypes.c_int

            def _call(src: bytes, dst: bytes) -> int:
                if fn(_AT_FDCWD, src, _AT_FDCWD, dst, _RENAME_NOREPLACE_LINUX) == 0:
                    return 0
                return ctypes.get_errno()

            _native_noreplace_fn = _call
        elif sys.platform == "darwin" and hasattr(libc, "renamex_np"):
            fn = libc.renamex_np
            fn.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint]
            fn.restype = ctypes.c_int

            def _call(src: bytes, dst: bytes) -> int:
                if fn(src, dst, _RENAME_EXCL_DARWIN) == 0:
                    return 0
                return ctypes.get_errno()

            _native_noreplace_fn = _call
    except (OSError, AttributeError, ValueError, TypeError) as exc:
        logging.debug("Native exclusive rename unavailable: %s", exc)
        _native_noreplace_fn = None
    return _native_noreplace_fn


def _rename_noreplace(src: str, dst: str) -> None:
    """Rename ``src`` to ``dst`` atomically, never replacing an existing ``dst``.

    Raises FileExistsError if ``dst`` exists, and OSError with ``errno.EXDEV``
    when the paths are on different filesystems.
    """
    if IS_WINDOWS:
        # Windows MoveFile semantics already refuse to replace an existing target.
        os.rename(src, dst)
        return

    native = _load_native_noreplace()
    if native is not None:
        err = native(os.fsencode(src), os.fsencode(dst))
        if err == 0:
            return
        if err == errno.EEXIST:
            raise FileExistsError(err, os.strerror(err), dst)
        if err not in _NOREPLACE_UNSUPPORTED:
            raise OSError(err, os.strerror(err), src, None, dst)
        # The filesystem does not support exclusive rename; fall back below.

    if os.path.isdir(src) and not os.path.islink(src):
        # Directories cannot be hard-linked. Reserve the name with an exclusive
        # mkdir, then rename over the empty reservation.
        os.mkdir(dst)
        try:
            os.rename(src, dst)
        except OSError:
            with suppress(OSError):
                os.rmdir(dst)
            raise
        return

    # link() fails with EEXIST if dst exists and EXDEV across filesystems.
    try:
        os.link(src, dst, follow_symlinks=False)
    except OSError as err:
        if err.errno not in _LINK_UNSUPPORTED:
            raise
        # No hard links either (e.g. FAT/exFAT): check-then-rename, serialised
        # so this process's own workers can't race each other.
        with _noreplace_fallback_lock:
            if os.path.lexists(dst):
                raise FileExistsError(errno.EEXIST, os.strerror(errno.EEXIST), dst)
            os.rename(src, dst)
        return
    try:
        os.unlink(src)
    except OSError:
        os.unlink(dst)
        raise


def _is_cross_device_error(err: OSError) -> bool:
    return err.errno == errno.EXDEV or getattr(err, "winerror", None) == 17


_PREFIX_HASH_BYTES = 65536


class _HashingCancelledError(Exception):
    """Internal signal raised when a file hash operation is cancelled mid-stream."""


def _hash_file(
    path: str,
    *,
    cancel_check: Callable[[], bool] | None = None,
    progress_callback: Callable[[int, int], None] | None = None,
) -> str:
    if cancel_check is not None and cancel_check():
        raise _HashingCancelledError("Hashing cancelled")
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        total_bytes = (
            os.fstat(fh.fileno()).st_size if progress_callback is not None else 0
        )
        bytes_read = 0
        while True:
            if cancel_check is not None and cancel_check():
                raise _HashingCancelledError("Hashing cancelled")
            block = fh.read(1024 * 1024)
            if not block:
                break
            digest.update(block)
            if progress_callback is not None:
                bytes_read += len(block)
                progress_callback(bytes_read, total_bytes)
    return digest.hexdigest()


def _hash_file_prefix(
    path: str,
    prefix_bytes: int = _PREFIX_HASH_BYTES,
    *,
    cancel_check: Callable[[], bool] | None = None,
) -> str:
    if cancel_check is not None and cancel_check():
        raise _HashingCancelledError("Hashing cancelled")
    with open(path, "rb") as fh:
        chunk = fh.read(prefix_bytes)
    if cancel_check is not None and cancel_check():
        raise _HashingCancelledError("Hashing cancelled")
    return hashlib.sha256(chunk).hexdigest()


def _fsync_path(path: str) -> None:
    """Flush a file, or a directory entry on POSIX, to disk; best effort."""
    if IS_WINDOWS and os.path.isdir(path):
        return
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def _cross_volume_atomic_move(src: str, dst: str) -> None:
    """Perform atomic non-clobber cross-volume file transfer with transient staging and target verification."""
    dst_dir = os.path.dirname(dst)
    if dst_dir and not os.path.exists(dst_dir):
        os.makedirs(dst_dir, exist_ok=True)

    if os.path.lexists(dst):
        if _is_same_path(src, dst):
            return
        raise FileExistsError(f"Target path already exists: {dst}")

    stage_path = os.path.join(dst_dir, f".tmp_stage_{uuid.uuid4().hex}")
    published = False
    removing_source_tree = False

    try:
        if os.path.isdir(src) and not os.path.islink(src):
            shutil.copytree(src, stage_path)
        elif os.path.islink(src):
            shutil.copy2(src, stage_path, follow_symlinks=False)
        else:
            shutil.copy2(src, stage_path)
            _fsync_path(stage_path)
            # Verify the durable copy before it becomes visible at dst.
            if _hash_file(src) != _hash_file(stage_path):
                raise RuntimeError(
                    f"Target verification failed: copy of {src} does not match the source."
                )

        # Stage and target share a directory, so this rename never crosses devices
        # and fails instead of replacing a file that appeared meanwhile.
        _rename_noreplace(stage_path, dst)
        published = True
        _fsync_path(dst_dir or ".")

        if not os.path.lexists(dst):
            raise RuntimeError(
                f"Target verification failed: {dst} does not exist after move."
            )

        # Target verified! Now safely remove source file/directory.
        if os.path.isdir(src) and not os.path.islink(src):
            removing_source_tree = True
            resilient_rmtree(src)
        else:
            resilient_remove(src)

    except Exception as err:
        # Clean up transient staging file upon failure
        if os.path.lexists(stage_path):
            try:
                if os.path.isdir(stage_path) and not os.path.islink(stage_path):
                    resilient_rmtree(stage_path, ignore_errors=True)
                else:
                    resilient_remove(stage_path)
            except (OSError, RuntimeError) as cleanup_err:
                logging.debug(
                    "Failed to clean up staging path (%s)",
                    type(cleanup_err).__name__,
                )
        # Files rmtree already removed from src exist only in dst now, so keep it.
        if removing_source_tree:
            raise PartialMoveError(
                f"Moved {src} to {dst}, but part of the source could not be removed. "
                f"{dst} is complete; the leftover files are still in {src}."
            ) from err
        # Remove a published copy that failed verification; the source is untouched.
        if published and os.path.lexists(src) and os.path.lexists(dst):
            try:
                if os.path.isdir(dst) and not os.path.islink(dst):
                    resilient_rmtree(dst, ignore_errors=True)
                else:
                    resilient_remove(dst)
            except (OSError, RuntimeError) as cleanup_err:
                logging.debug(
                    "Failed to clean up unverified target (%s)",
                    type(cleanup_err).__name__,
                )
        raise


def atomic_move_non_clobber(src: str, dst: str) -> None:
    """Atomically move src to dst without modifying or replacing target files if dst exists."""
    if _is_same_path(src, dst):
        return

    if os.path.lexists(dst):
        raise FileExistsError(f"Target path already exists: {dst}")

    dst_dir = os.path.dirname(dst)
    if dst_dir and not os.path.exists(dst_dir):
        os.makedirs(dst_dir, exist_ok=True)

    try:
        _rename_noreplace(src, dst)
    except FileExistsError:
        raise
    except OSError as err:
        if not _is_cross_device_error(err):
            raise
        _cross_volume_atomic_move(src, dst)


def resilient_move(src: str, dst: str) -> str:
    """Resiliently move a file or directory using atomic non-clobber moves with dynamic target retry.

    Returns the actual target path where the file was moved.
    """
    if _is_same_path(src, dst):
        return dst

    current_dst = dst
    dest_dir = os.path.dirname(dst) or "."
    orig_filename = os.path.basename(dst)

    from app.core.mover import get_safe_path

    max_attempts = MAX_ATTEMPTS if IS_WINDOWS else 15

    for attempt in range(max_attempts):
        try:
            if not os.path.lexists(src):
                raise FileNotFoundError(f"Source file does not exist: {src}")

            atomic_move_non_clobber(src, current_dst)
            return current_dst

        except FileExistsError as fe:
            current_dst = os.path.normpath(get_safe_path(dest_dir, orig_filename, src))
            if attempt == max_attempts - 1:
                logging.warning(
                    f"Target collision retry limit reached ({max_attempts}) moving {src} to {current_dst}: {fe}"
                )
                raise FileExistsError(f"Target collision retry limit reached: {fe}")

        except (OSError, PermissionError) as e:
            if attempt == max_attempts - 1:
                logging.warning(
                    f"Unrecoverable move conflict moving {src} to {current_dst} after {max_attempts} attempts: {e}"
                )
                raise e

            gc.collect()
            retry_delay = RETRY_DELAY if RETRY_DELAY > 0 else 0.05
            time.sleep(retry_delay)

    return current_dst


_WIN32_GENERIC_READ = 0x80000000
_WIN32_FILE_SHARE_READ = 0x00000001
_WIN32_FILE_SHARE_DELETE = 0x00000004
_WIN32_OPEN_EXISTING = 3
_WIN32_FILE_ATTRIBUTE_NORMAL = 0x00000080
_WIN32_SHARING_VIOLATION_CODES = (32, 33)
_DARWIN_PROC_PIDFDVNODEINFO = 1
_DARWIN_VNODE_FDINFO_SIZE = 256
_DARWIN_FWRITE = 0x0002


def _linux_fd_has_write_flag(
    pid_str: str, fd_name: str, fd_path: str, proc_root: str = "/proc"
) -> bool:
    """Return True when /proc/<pid>/fdinfo/<fd> (or fd lstat fallback) indicates write access."""
    accmode = getattr(os, "O_ACCMODE", 3)
    fdinfo_path = os.path.join(proc_root, pid_str, "fdinfo", fd_name)
    try:
        with open(fdinfo_path, encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if line.startswith("flags:"):
                    raw_flags = line.partition(":")[2].strip()
                    flags = int(raw_flags, 8)
                    return (flags & accmode) in (os.O_WRONLY, os.O_RDWR)
    except (OSError, ValueError):
        try:
            fd_lstat = os.lstat(fd_path)
        except OSError:
            return False
        return bool(fd_lstat.st_mode & stat.S_IWUSR)
    return False


def _has_open_write_handle_linux(
    target_dev: int, target_ino: int, proc_root: str = "/proc"
) -> bool:
    """Inspect /proc/<pid>/fd and /proc/<pid>/fdinfo on Linux for open write descriptors."""
    try:
        proc_entries = os.scandir(proc_root)
    except OSError:
        return False
    with proc_entries:
        for proc_entry in proc_entries:
            pid_name = proc_entry.name
            if not pid_name.isdigit():
                continue
            fd_dir = os.path.join(proc_root, pid_name, "fd")
            try:
                fd_entries = os.scandir(fd_dir)
            except OSError:
                continue
            with fd_entries:
                for fd_entry in fd_entries:
                    try:
                        fd_st = os.stat(fd_entry.path)
                    except OSError:
                        continue
                    if fd_st.st_ino == target_ino and fd_st.st_dev == target_dev:
                        if _linux_fd_has_write_flag(
                            pid_name, fd_entry.name, fd_entry.path, proc_root=proc_root
                        ):
                            return True
    return False


def _darwin_fd_has_write_flag(pid: int, fd_num: int) -> bool:
    """Return True when file descriptor fd_num on macOS process pid is open for writing."""
    if pid == os.getpid() and sys.platform != "win32":
        import fcntl

        accmode = getattr(os, "O_ACCMODE", 3)
        try:
            flags = fcntl.fcntl(fd_num, fcntl.F_GETFL)
        except OSError:
            return False
        return (flags & accmode) in (os.O_WRONLY, os.O_RDWR)

    try:
        libc = ctypes.CDLL(None)
        proc_pidfdinfo = getattr(libc, "proc_pidfdinfo", None)
        if proc_pidfdinfo is not None:
            buf = ctypes.create_string_buffer(_DARWIN_VNODE_FDINFO_SIZE)
            ret = int(
                proc_pidfdinfo(
                    ctypes.c_int(pid),
                    ctypes.c_int(fd_num),
                    ctypes.c_int(_DARWIN_PROC_PIDFDVNODEINFO),
                    buf,
                    ctypes.c_int(_DARWIN_VNODE_FDINFO_SIZE),
                )
            )
            if ret >= 4:
                open_flags = int.from_bytes(buf.raw[:4], byteorder=sys.byteorder)
                return bool(open_flags & _DARWIN_FWRITE)
            return False
    except (OSError, ValueError, TypeError):
        return False
    return False


def _has_open_write_handle_psutil(
    target_path: str, target_dev: int, target_ino: int
) -> bool:
    """Inspect open process descriptors via psutil on macOS and non-Linux POSIX."""
    import psutil

    norm_target = os.path.normcase(os.path.abspath(target_path))
    try:
        real_target = os.path.normcase(os.path.realpath(target_path))
    except OSError:
        real_target = norm_target

    try:
        proc_iter = psutil.process_iter(["pid"])
    except (psutil.Error, OSError):
        return False

    for proc in proc_iter:
        try:
            open_files = proc.open_files()
        except (psutil.Error, OSError):
            continue
        for of in open_files:
            of_path = getattr(of, "path", "")
            if not of_path:
                continue
            matched = os.path.normcase(os.path.abspath(of_path)) in (
                norm_target,
                real_target,
            )
            if not matched:
                try:
                    of_st = os.stat(of_path)
                    matched = of_st.st_ino == target_ino and of_st.st_dev == target_dev
                except OSError:
                    matched = False
            if not matched:
                continue
            raw_mode = getattr(of, "mode", None)
            if isinstance(raw_mode, str) and raw_mode:
                if any(ch in raw_mode for ch in ("w", "a", "+")):
                    return True
                continue
            fd_num = getattr(of, "fd", -1)
            proc_pid = int(getattr(proc, "pid", -1))
            if (
                isinstance(fd_num, int)
                and fd_num >= 0
                and _darwin_fd_has_write_flag(proc_pid, fd_num)
            ):
                return True
    return False


def _has_open_write_handle_windows(target_path: str) -> bool:
    """Probe Windows file share flags via CreateFileW omitting FILE_SHARE_WRITE."""
    win_dll_cls = getattr(ctypes, "WinDLL", None)
    if win_dll_cls is None:
        return False
    try:
        kernel32 = win_dll_cls("kernel32", use_last_error=True)
        create_file = kernel32.CreateFileW
        create_file.argtypes = [
            ctypes.c_wchar_p,
            ctypes.c_uint32,
            ctypes.c_uint32,
            ctypes.c_void_p,
            ctypes.c_uint32,
            ctypes.c_uint32,
            ctypes.c_void_p,
        ]
        create_file.restype = ctypes.c_void_p
        close_handle = kernel32.CloseHandle
        close_handle.argtypes = [ctypes.c_void_p]
        close_handle.restype = ctypes.c_int

        handle = create_file(
            target_path,
            _WIN32_GENERIC_READ,
            _WIN32_FILE_SHARE_READ | _WIN32_FILE_SHARE_DELETE,
            None,
            _WIN32_OPEN_EXISTING,
            _WIN32_FILE_ATTRIBUTE_NORMAL,
            None,
        )
        invalid_handle = ctypes.c_void_p(-1).value
        if handle is None or handle == invalid_handle:
            get_last_err = getattr(ctypes, "get_last_error", None)
            last_err = int(get_last_err()) if callable(get_last_err) else 0
            return last_err in _WIN32_SHARING_VIOLATION_CODES
        close_handle(handle)
        return False
    except OSError as exc:
        return getattr(exc, "winerror", None) in _WIN32_SHARING_VIOLATION_CODES


def _collect_open_write_inodes_linux(
    proc_root: str = "/proc",
) -> frozenset[tuple[int, int]]:
    """Collect (st_dev, st_ino) pairs for regular files open for writing under proc_root."""
    open_inodes: set[tuple[int, int]] = set()
    try:
        proc_entries = os.scandir(proc_root)
    except OSError:
        return frozenset()
    with proc_entries:
        for proc_entry in proc_entries:
            pid_name = proc_entry.name
            if not pid_name.isdigit():
                continue
            fd_dir = os.path.join(proc_root, pid_name, "fd")
            try:
                fd_entries = os.scandir(fd_dir)
            except OSError:
                continue
            with fd_entries:
                for fd_entry in fd_entries:
                    try:
                        fd_st = os.stat(fd_entry.path)
                    except OSError:
                        continue
                    if not stat.S_ISREG(fd_st.st_mode):
                        continue
                    if _linux_fd_has_write_flag(
                        pid_name, fd_entry.name, fd_entry.path, proc_root=proc_root
                    ):
                        open_inodes.add((fd_st.st_dev, fd_st.st_ino))
    return frozenset(open_inodes)


def _collect_open_write_inodes_psutil() -> frozenset[tuple[int, int]]:
    """Collect (st_dev, st_ino) pairs for regular files open for writing via one psutil pass."""
    import psutil

    open_inodes: set[tuple[int, int]] = set()
    try:
        proc_iter = psutil.process_iter(["pid"])
    except (psutil.Error, OSError):
        return frozenset()

    for proc in proc_iter:
        try:
            open_files = proc.open_files()
        except (psutil.Error, OSError):
            continue
        for of in open_files:
            of_path = getattr(of, "path", "")
            if not of_path:
                continue
            is_write = False
            raw_mode = getattr(of, "mode", None)
            if isinstance(raw_mode, str) and raw_mode:
                is_write = any(ch in raw_mode for ch in ("w", "a", "+"))
            else:
                fd_num = getattr(of, "fd", -1)
                proc_pid = int(getattr(proc, "pid", -1))
                if (
                    isinstance(fd_num, int)
                    and fd_num >= 0
                    and _darwin_fd_has_write_flag(proc_pid, fd_num)
                ):
                    is_write = True
            if not is_write:
                continue
            try:
                of_st = os.stat(of_path)
            except OSError:
                continue
            if stat.S_ISREG(of_st.st_mode):
                open_inodes.add((of_st.st_dev, of_st.st_ino))
    return frozenset(open_inodes)


def snapshot_open_write_handles() -> frozenset[tuple[int, int]] | None:
    """Capture a point-in-time set of (st_dev, st_ino) pairs for open write handles.

    Returns None on Windows where per-file CreateFileW share-mode probing is O(1).
    """
    if sys.platform == "win32":
        return None
    if sys.platform.startswith("linux"):
        return _collect_open_write_inodes_linux()
    return _collect_open_write_inodes_psutil()


def has_open_write_handle(path: str | os.PathLike[str]) -> bool:
    """Return True when any process currently holds an open write handle on path."""
    if not path:
        return False
    target_path = os.path.abspath(os.fspath(path))
    try:
        st = os.stat(target_path)
    except OSError:
        return False
    if not stat.S_ISREG(st.st_mode):
        return False

    if sys.platform == "win32":
        return _has_open_write_handle_windows(target_path)
    if sys.platform.startswith("linux"):
        return _has_open_write_handle_linux(st.st_dev, st.st_ino)
    return _has_open_write_handle_psutil(target_path, st.st_dev, st.st_ino)


_DEFAULT_HAS_OPEN_WRITE_HANDLE = has_open_write_handle


@contextmanager
def atomic_quarantine_relocation(
    staged_path: str | os.PathLike | None,
    dest_file_path: str | os.PathLike,
):
    """Context-managed resilient file relocation with automatic rollback.

    Relocates a file from `staged_path` to `dest_file_path` on context entry using `resilient_move`.
    If an exception is raised within the context block (e.g., database update failure),
    the file is automatically moved back to `staged_path` before re-raising the exception.
    """
    moved = False
    actual_dest = str(dest_file_path)
    src_str = str(staged_path) if staged_path else None

    if (
        src_str
        and os.path.exists(src_str)
        and os.path.abspath(src_str) != os.path.abspath(actual_dest)
    ):
        actual_dest = resilient_move(src_str, actual_dest)
        moved = True

    try:
        yield actual_dest
    except Exception:
        if moved and os.path.exists(actual_dest) and src_str:
            if not os.path.exists(src_str) or os.path.abspath(
                src_str
            ) != os.path.abspath(actual_dest):
                try:
                    resilient_move(actual_dest, src_str)
                except (OSError, PartialMoveError, RuntimeError) as rollback_err:
                    logging.error(
                        f"Failed to rollback file relocation from {actual_dest} to {src_str}: {rollback_err}"
                    )
        raise


def resilient_remove(path):
    """Resiliently delete a file, symlink, junction, or empty directory.

    During deletion failures caused by read-only permission locks, the system
    must dynamically adjust file permission attributes to allow successful cleanup.
    """
    for attempt in range(MAX_ATTEMPTS):
        try:
            if is_junction_path(path) or os.path.islink(path):
                try:
                    os.unlink(path)
                except OSError:
                    os.rmdir(path)
            elif os.path.isdir(path):
                os.rmdir(path)
            else:
                os.remove(path)
            return
        except (OSError, PermissionError) as e:
            # During deletion failures caused by read-only permission locks,
            # dynamically adjust file permission attributes.
            with suppress(OSError):
                os.chmod(path, stat.S_IWRITE)

            try:
                # Try again immediately after chmod within the same attempt
                if is_junction_path(path) or os.path.islink(path):
                    try:
                        os.unlink(path)
                    except OSError:
                        os.rmdir(path)
                elif os.path.isdir(path):
                    os.rmdir(path)
                else:
                    os.remove(path)
                return
            except (OSError, PermissionError):
                pass

            if attempt == MAX_ATTEMPTS - 1:
                logging.error(
                    f"Failed to remove path {path} after {MAX_ATTEMPTS} attempts: {e}"
                )
                raise e

            # Force a garbage collection cycle immediately before every retry attempt
            gc.collect()
            if RETRY_DELAY > 0:
                time.sleep(RETRY_DELAY)


def resilient_rmtree(path, ignore_errors=False):
    """Resiliently delete a directory tree, adjusting permissions on write-permission locks."""
    if not os.path.lexists(path):
        return

    if is_junction_path(path) or os.path.islink(path):
        try:
            resilient_remove(path)
        except Exception:
            if not ignore_errors:
                raise
        return

    def _handle_error(func, p, exc_info):
        with suppress(OSError):
            os.chmod(p, stat.S_IWRITE | stat.S_IREAD | stat.S_IEXEC)
        parent = os.path.dirname(p)
        if parent and os.path.exists(parent):
            with suppress(OSError):
                os.chmod(parent, stat.S_IWRITE | stat.S_IREAD | stat.S_IEXEC)
        with suppress(OSError):
            func(p)

    max_attempts = 1 if ignore_errors else MAX_ATTEMPTS
    for attempt in range(max_attempts):
        try:
            shutil.rmtree(path, onexc=_handle_error)
            if not os.path.lexists(path):
                return
            raise OSError(f"Directory {path} was not deleted")
        except (OSError, PermissionError) as e:
            if attempt == max_attempts - 1:
                logging.warning(
                    f"Failed to rmtree {path} after {max_attempts} attempts: {e}"
                )
                if ignore_errors:
                    return
                raise e

            gc.collect()
            if RETRY_DELAY > 0:
                time.sleep(RETRY_DELAY)


def resilient_file_hash(
    file_path: str | os.PathLike,
    skip_media_tags: bool = False,
    chunk_size: int = 65536,
    normalize_text: bool = False,
) -> str:
    """Resiliently calculate SHA-256 hash of a file with unified retry schedule.

    File hashing operations bypass retry cycles entirely on macOS and Linux.
    For MP3 and M4A files, optionally skips metadata headers and structural atoms
    to isolate raw audio payload.
    """
    import hashlib
    import struct

    str_path = os.fspath(file_path)

    for attempt in range(MAX_ATTEMPTS):
        hasher = hashlib.sha256()
        success = False

        try:
            if normalize_text:
                try:
                    with open(str_path, encoding="utf-8-sig", newline=None) as f:
                        content = f.read()
                    normalized_bytes = content.replace("\r\n", "\n").encode("utf-8")
                    hasher.update(normalized_bytes)
                    success = True
                except UnicodeDecodeError:
                    with open(str_path, "rb") as f:
                        while True:
                            chunk = f.read(chunk_size)
                            if not chunk:
                                break
                            hasher.update(chunk)
                    success = True
            elif skip_media_tags:
                ext = os.path.splitext(str_path)[1].lower()

                if ext in (".docx", ".xlsx"):
                    import zipfile

                    with zipfile.ZipFile(str_path, "r") as zf:
                        entries = [
                            info
                            for info in zf.infolist()
                            if not info.is_dir()
                            and not info.filename.replace("\\", "/")
                            .lower()
                            .lstrip("/")
                            .startswith("docprops/")
                            and info.filename.replace("\\", "/").lower().lstrip("/")
                            != "docprops"
                        ]
                        entries.sort(key=lambda x: x.filename)
                        for info in entries:
                            hasher.update(info.filename.encode("utf-8"))
                            hasher.update(zf.read(info.filename))
                    success = True
                else:
                    offset = 0
                    size_to_hash = -1  # -1 means hash to EOF

                    if ext == ".mp3":
                        with open(str_path, "rb") as f:
                            while True:
                                header = f.read(10)
                                if len(header) >= 10 and header[:3] == b"ID3":
                                    flags = header[5]
                                    size = (
                                        (header[6] << 21)
                                        | (header[7] << 14)
                                        | (header[8] << 7)
                                        | header[9]
                                    )
                                    has_footer = (flags & 0x10) != 0
                                    tag_size = 10 + size + (10 if has_footer else 0)
                                    offset += tag_size
                                    f.seek(tag_size - 10, 1)
                                else:
                                    break
                    elif ext == ".m4a":
                        with open(str_path, "rb") as f:
                            while True:
                                header = f.read(8)
                                if len(header) < 8:
                                    break
                                box_size, box_type = struct.unpack(">I4s", header)
                                header_size = 8

                                if box_size == 1:
                                    box_size = struct.unpack(">Q", f.read(8))[0]
                                    header_size = 16
                                elif box_size == 0:
                                    if box_type == b"mdat":
                                        offset = f.tell()
                                        size_to_hash = -1
                                    break

                                if box_type == b"mdat":
                                    offset = f.tell()
                                    size_to_hash = box_size - header_size
                                    break

                                f.seek(box_size - header_size, os.SEEK_CUR)

                    with open(str_path, "rb") as f:
                        if offset > 0:
                            f.seek(offset)

                        bytes_remaining = size_to_hash

                        while True:
                            if bytes_remaining != -1:
                                read_size = min(chunk_size, bytes_remaining)
                                if read_size <= 0:
                                    break
                            else:
                                read_size = chunk_size

                            chunk = f.read(read_size)
                            if not chunk:
                                break

                            hasher.update(chunk)
                            if bytes_remaining != -1:
                                bytes_remaining -= len(chunk)
                    success = True
            else:
                with open(str_path, "rb") as f:
                    while True:
                        chunk = f.read(chunk_size)
                        if not chunk:
                            break
                        hasher.update(chunk)
                success = True
        except (OSError, PermissionError) as e:
            if attempt == MAX_ATTEMPTS - 1:
                logging.error(
                    f"Failed to calculate hash of {file_path} after {MAX_ATTEMPTS} attempts: {e}"
                )
                break

            gc.collect()
            if RETRY_DELAY > 0:
                time.sleep(RETRY_DELAY)
            continue
        except (
            zipfile.BadZipFile,
            zipfile.LargeZipFile,
            zlib.error,
            struct.error,
            ValueError,
            EOFError,
            RuntimeError,
        ) as parse_err:
            logging.debug(
                "Media/archive header parsing failed (%s); falling back to whole-file hash.",
                type(parse_err).__name__,
            )
            # Fallback to standard whole-file hashing if parsing fails
            try:
                hasher = hashlib.sha256()
                with open(str_path, "rb") as f:
                    while True:
                        chunk = f.read(chunk_size)
                        if not chunk:
                            break
                        hasher.update(chunk)
                success = True
            except (OSError, PermissionError) as e:
                if attempt == MAX_ATTEMPTS - 1:
                    logging.error(
                        f"Failed to calculate fallback hash of {file_path} after {MAX_ATTEMPTS} attempts: {e}"
                    )
                    break

                gc.collect()
                if RETRY_DELAY > 0:
                    time.sleep(RETRY_DELAY)
                continue

        if success:
            return hasher.hexdigest()

    return hashlib.sha256().hexdigest()


def same_file_content(
    path_a: str,
    path_b: str,
    *,
    cancel_check: Callable[[], bool] | None = None,
    progress_callback: Callable[[int, int], None] | None = None,
    precomputed_raw_hashes: dict[str, str] | None = None,
) -> bool:
    """Return True only when both paths are one file or regular files with identical bytes.

    Compares raw bytes, not the metadata-insensitive digest ``get_file_hash`` uses,
    and returns False whenever either file cannot be read or when cancelled.
    """
    if cancel_check is not None and cancel_check():
        return False
    try:
        if os.path.samefile(path_a, path_b):
            return True
    except OSError:
        return False
    if os.path.islink(path_a) or os.path.islink(path_b):
        return False
    if not (os.path.isfile(path_a) and os.path.isfile(path_b)):
        return False
    try:
        size_a = os.path.getsize(path_a)
        if size_a != os.path.getsize(path_b):
            return False

        norm_a = (
            os.path.normpath(os.path.abspath(os.fspath(path_a)))
            if precomputed_raw_hashes is not None
            else ""
        )
        norm_b = (
            os.path.normpath(os.path.abspath(os.fspath(path_b)))
            if precomputed_raw_hashes is not None
            else ""
        )
        digest_a = (
            precomputed_raw_hashes.get(norm_a)
            if precomputed_raw_hashes is not None
            else None
        )
        digest_b = (
            precomputed_raw_hashes.get(norm_b)
            if precomputed_raw_hashes is not None
            else None
        )

        if digest_a is not None and digest_b is not None:
            return digest_a == digest_b

        if (
            size_a > _PREFIX_HASH_BYTES
            and digest_a is None
            and digest_b is None
            and _hash_file_prefix(path_a, cancel_check=cancel_check)
            != _hash_file_prefix(path_b, cancel_check=cancel_check)
        ):
            return False

        if digest_a is None:
            digest_a = _hash_file(
                path_a,
                cancel_check=cancel_check,
                progress_callback=progress_callback,
            )
            if precomputed_raw_hashes is not None:
                precomputed_raw_hashes[norm_a] = digest_a

        if digest_b is None:
            digest_b = _hash_file(
                path_b,
                cancel_check=cancel_check,
                progress_callback=progress_callback,
            )
            if precomputed_raw_hashes is not None:
                precomputed_raw_hashes[norm_b] = digest_b

        return digest_a == digest_b
    except (OSError, _HashingCancelledError):
        return False


_DEFAULT_SAME_FILE_CONTENT = same_file_content


def _call_same_file_content(
    path_a: str,
    path_b: str,
    *,
    cancel_check: Callable[[], bool] | None = None,
    precomputed_raw_hashes: dict[str, str] | None = None,
) -> bool:
    """Invoke ``same_file_content`` with optional kwargs, falling back to 2-arg calls if monkeypatched."""
    if same_file_content is _DEFAULT_SAME_FILE_CONTENT:
        return same_file_content(
            path_a,
            path_b,
            cancel_check=cancel_check,
            precomputed_raw_hashes=precomputed_raw_hashes,
        )
    if cancel_check is None and precomputed_raw_hashes is None:
        return same_file_content(path_a, path_b)
    try:
        return same_file_content(
            path_a,
            path_b,
            cancel_check=cancel_check,
            precomputed_raw_hashes=precomputed_raw_hashes,
        )
    except TypeError:
        return same_file_content(path_a, path_b)


MEDIA_TAG_SKIP_EXTENSIONS: frozenset[str] = frozenset(
    {".docx", ".xlsx", ".mp3", ".m4a"}
)

DETECT_ORIGINAL_BY_MODES: tuple[str, ...] = (
    "first_seen",
    "name",
    "created",
    "lastmodified",
    "-first_seen",
    "-name",
    "-created",
    "-lastmodified",
)


def raw_file_hash(
    filepath: str | os.PathLike,
    algorithm: str = "sha256",
    *,
    cancel_check: Callable[[], bool] | None = None,
    progress_callback: Callable[[int, int], None] | None = None,
) -> str:
    """Compute a raw byte digest without stripping Office or media metadata headers.

    Parameters
    ----------
    filepath : str | os.PathLike
        Path to the regular file to hash.
    algorithm : str, optional
        Hash algorithm name, by default ``"sha256"``.
    cancel_check : Callable[[], bool] | None, optional
        Optional callback returning True to abort hashing early.
    progress_callback : Callable[[int, int], None] | None, optional
        Optional callback receiving ``(bytes_read, total_bytes)`` per chunk.

    Returns
    -------
    str
        Hexadecimal digest of the exact file bytes.
    """
    if algorithm.lower() == "sha256":
        return _hash_file(
            os.fspath(filepath),
            cancel_check=cancel_check,
            progress_callback=progress_callback,
        )
    if cancel_check is not None and cancel_check():
        raise _HashingCancelledError("Hashing cancelled")
    hasher = hashlib.new(algorithm)
    with open(os.fspath(filepath), "rb") as f:
        total_bytes = (
            os.fstat(f.fileno()).st_size if progress_callback is not None else 0
        )
        bytes_read = 0
        while True:
            if cancel_check is not None and cancel_check():
                raise _HashingCancelledError("Hashing cancelled")
            chunk = f.read(65536)
            if not chunk:
                break
            hasher.update(chunk)
            if progress_callback is not None:
                bytes_read += len(chunk)
                progress_callback(bytes_read, total_bytes)
    return hasher.hexdigest()


_DEFAULT_RAW_FILE_HASH = raw_file_hash


def _call_raw_file_hash(
    path: str,
    *,
    cancel_check: Callable[[], bool] | None = None,
) -> str:
    """Invoke ``raw_file_hash`` forwarding ``cancel_check`` when set, with 1-arg fallback if monkeypatched."""
    if cancel_check is None:
        return raw_file_hash(path)
    if raw_file_hash is _DEFAULT_RAW_FILE_HASH:
        return raw_file_hash(path, cancel_check=cancel_check)
    try:
        return raw_file_hash(path, cancel_check=cancel_check)
    except TypeError:
        return raw_file_hash(path)


def _file_created_timestamp(filepath: str) -> float:
    """Return filesystem creation timestamp (birth time when supported, else ctime)."""
    st = os.stat(filepath)
    birth = getattr(st, "st_birthtime", None)
    if isinstance(birth, (int, float)):
        return float(birth)
    ctime_ns = getattr(st, "st_ctime_ns", None)
    if isinstance(ctime_ns, int):
        return float(ctime_ns) / 1_000_000_000.0
    return float(st.st_mtime)


def select_original_from_cluster(
    paths: Sequence[str], mode: str = "first_seen"
) -> tuple[str, list[str]]:
    """Select the surviving original and ordered duplicates from a byte-identical cluster.

    Parameters
    ----------
    paths : Sequence[str]
        Candidate paths belonging to one verified byte-identical cluster.
    mode : str, optional
        Selection mode matching Organize duplicate filter selectors:
        ``"first_seen"``, ``"name"``, ``"created"``, ``"lastmodified"``, or
        reverse variants prefixed with ``"-"``.

    Returns
    -------
    tuple[str, list[str]]
        ``(selected_original, remaining_duplicates)`` ordered deterministically.

    Raises
    ------
    ValueError
        If ``paths`` is empty or ``mode`` is not recognized.
    """
    if not paths:
        raise ValueError("Cannot select an original from an empty cluster.")

    norm_mode = str(mode or "first_seen").strip().lower()
    if norm_mode not in DETECT_ORIGINAL_BY_MODES:
        raise ValueError(
            f"Unsupported detect_original_by mode '{mode}'. "
            f"Expected one of: {', '.join(DETECT_ORIGINAL_BY_MODES)}."
        )

    reverse = norm_mode.startswith("-")
    base_mode = norm_mode[1:] if reverse else norm_mode
    indexed = list(enumerate(paths))

    if base_mode == "first_seen":
        ordered = [p for _, p in (reversed(indexed) if reverse else indexed)]
    elif base_mode == "name":
        ordered = [
            p
            for _, p in sorted(
                indexed,
                key=lambda item: (
                    os.path.splitext(os.path.basename(item[1]))[0].casefold(),
                    os.path.splitext(os.path.basename(item[1]))[1].casefold(),
                    item[1].casefold(),
                    item[0],
                ),
                reverse=reverse,
            )
        ]
    elif base_mode == "created":

        def _created_key(item: tuple[int, str]) -> tuple[float, str, int]:
            idx, path = item
            try:
                ts = _file_created_timestamp(path)
            except OSError:
                ts = float("inf")
            return (ts, os.path.basename(path).casefold(), idx)

        ordered = [p for _, p in sorted(indexed, key=_created_key, reverse=reverse)]
    else:  # lastmodified

        def _mtime_key(item: tuple[int, str]) -> tuple[float, str, int]:
            idx, path = item
            try:
                ts = float(os.path.getmtime(path))
            except OSError:
                ts = float("inf")
            return (ts, os.path.basename(path).casefold(), idx)

        ordered = [p for _, p in sorted(indexed, key=_mtime_key, reverse=reverse)]

    return ordered[0], ordered[1:]


def group_byte_identical_files(
    file_paths: Sequence[str],
    detect_original_by: str = "first_seen",
    precomputed_raw_hashes: Mapping[str, str] | None = None,
    *,
    cancel_check: Callable[[], bool] | None = None,
    progress_callback: Callable[..., Any] | None = None,
) -> list[dict[str, Any]]:
    """Group regular files with identical raw bytes using size pre-filtering and byte verification.

    Parameters
    ----------
    file_paths : Sequence[str]
        Candidate file paths in scan order.
    detect_original_by : str, optional
        Selector mode for choosing the primary surviving file per cluster,
        by default ``"first_seen"``.
    precomputed_raw_hashes : Mapping[str, str] | None, optional
        Optional mapping of file paths to precomputed raw-byte SHA-256 digests.
        Callers must only include full raw-byte digests (never tag-stripped
        media/document digests). When a mutable ``dict`` is supplied, newly
        computed raw SHA-256 digests are recorded back into it for reuse.
    cancel_check : Callable[[], bool] | None, optional
        Optional callback returning True to abort grouping early.
    progress_callback : Callable[..., Any] | None, optional
        Optional callback invoked with ``(processed_count, total_candidates)`` as
        same-size candidate files are evaluated.

    Returns
    -------
    list[dict[str, Any]]
        Verified duplicate clusters, each containing ``original``, ``duplicates``,
        ``paths``, ``byte_size``, and ``sha256``.
    """
    norm_mode = str(detect_original_by or "first_seen").strip().lower()
    if norm_mode not in DETECT_ORIGINAL_BY_MODES:
        raise ValueError(
            f"Unsupported detect_original_by mode '{detect_original_by}'. "
            f"Expected one of: {', '.join(DETECT_ORIGINAL_BY_MODES)}."
        )

    if cancel_check is not None and cancel_check():
        return []

    norm_precomputed: dict[str, str] = {}
    mutable_precomputed = (
        precomputed_raw_hashes if isinstance(precomputed_raw_hashes, dict) else None
    )
    if precomputed_raw_hashes:
        for raw_key, raw_digest in precomputed_raw_hashes.items():
            if raw_key and raw_digest:
                norm_precomputed[
                    os.path.normpath(os.path.abspath(os.fspath(raw_key)))
                ] = str(raw_digest)

    size_buckets: dict[int, list[str]] = {}
    seen_inodes: set[tuple[int, int]] = set()
    seen_fallback_paths: set[str] = set()

    for raw_path in file_paths:
        if cancel_check is not None and cancel_check():
            return []
        if not raw_path:
            continue
        path = os.path.abspath(os.fspath(raw_path))
        try:
            st = os.lstat(path)
        except OSError:
            continue
        if not stat.S_ISREG(st.st_mode):
            continue
        # Skip duplicate references to the exact same inode / path in input list
        if st.st_ino != 0:
            inode_key = (st.st_dev, st.st_ino)
            if inode_key in seen_inodes:
                continue
            seen_inodes.add(inode_key)
        else:
            norm_path = os.path.normcase(path)
            if norm_path in seen_fallback_paths:
                continue
            seen_fallback_paths.add(norm_path)
        size_buckets.setdefault(st.st_size, []).append(path)

    total_candidates = sum(
        len(paths) for paths in size_buckets.values() if len(paths) >= 2
    )
    processed_candidates = 0

    def _report_progress() -> None:
        if progress_callback is not None and total_candidates > 0:
            progress_callback(processed_candidates, total_candidates)

    clusters: list[dict[str, Any]] = []
    for byte_size, same_size_paths in size_buckets.items():
        if len(same_size_paths) < 2:
            continue
        if cancel_check is not None and cancel_check():
            return []

        all_precomputed = bool(norm_precomputed) and all(
            os.path.normpath(path) in norm_precomputed for path in same_size_paths
        )

        if byte_size > _PREFIX_HASH_BYTES and not all_precomputed:
            prefix_buckets: dict[str, list[str]] = {}
            for path in same_size_paths:
                if cancel_check is not None and cancel_check():
                    return []
                try:
                    prefix_digest = _hash_file_prefix(path, cancel_check=cancel_check)
                except _HashingCancelledError:
                    return []
                except OSError:
                    processed_candidates += 1
                    _report_progress()
                    continue
                prefix_buckets.setdefault(prefix_digest, []).append(path)

            full_hash_groups: list[list[str]] = []
            for p_paths in prefix_buckets.values():
                if len(p_paths) < 2:
                    processed_candidates += len(p_paths)
                    _report_progress()
                else:
                    full_hash_groups.append(p_paths)
        else:
            full_hash_groups = [same_size_paths]

        digest_buckets: dict[str, list[str]] = {}
        for sub_paths in full_hash_groups:
            for path in sub_paths:
                if cancel_check is not None and cancel_check():
                    return []
                norm_path = os.path.normpath(path)
                digest = norm_precomputed.get(norm_path)
                if not digest:
                    try:
                        digest = _call_raw_file_hash(path, cancel_check=cancel_check)
                    except _HashingCancelledError:
                        return []
                    except OSError:
                        processed_candidates += 1
                        _report_progress()
                        continue
                    norm_precomputed[norm_path] = digest
                    if mutable_precomputed is not None:
                        mutable_precomputed[norm_path] = digest
                digest_buckets.setdefault(digest, []).append(path)
                processed_candidates += 1
                _report_progress()

        for digest, candidate_paths in digest_buckets.items():
            if len(candidate_paths) < 2:
                continue
            if cancel_check is not None and cancel_check():
                return []
            primary, rest = select_original_from_cluster(
                candidate_paths, mode=norm_mode
            )
            verified_rest = [
                cand
                for cand in rest
                if _call_same_file_content(
                    primary,
                    cand,
                    cancel_check=cancel_check,
                    precomputed_raw_hashes=norm_precomputed,
                )
            ]
            if cancel_check is not None and cancel_check():
                return []
            if not verified_rest:
                continue
            clusters.append(
                {
                    "original": primary,
                    "duplicates": verified_rest,
                    "paths": [primary, *verified_rest],
                    "byte_size": byte_size,
                    "sha256": digest,
                    "detect_original_by": norm_mode,
                }
            )

    return clusters


def duplicate_staging_relpath(
    source_path: str | os.PathLike,
    base_dir: str | os.PathLike,
    source_root: str | os.PathLike | None = None,
) -> str:
    """Compute a collision-free relative path under ``.sortify_duplicates/<session>/`` for a source file.

    Parameters
    ----------
    source_path : str | os.PathLike
        Original source path of the redundant or trashed file.
    base_dir : str | os.PathLike
        Session base directory where ``.sortify_duplicates`` resides.
    source_root : str | os.PathLike | None, optional
        Optional multi-root origin directory when ``source_path`` comes from an external root.

    Returns
    -------
    str
        Safe relative path guaranteed not to escape the session staging folder.
    """
    abs_src = os.path.normpath(os.path.abspath(os.fspath(source_path)))
    abs_base = os.path.normpath(os.path.abspath(os.fspath(base_dir)))
    effective_root = (
        os.path.normpath(os.path.abspath(os.fspath(source_root)))
        if source_root
        else abs_base
    )

    try:
        rel = os.path.relpath(abs_src, effective_root)
    except ValueError:
        rel = abs_src

    rel_norm = rel.replace("\\", "/")
    if (
        rel_norm.startswith("../")
        or rel_norm == ".."
        or os.path.isabs(rel)
        or ":" in rel_norm
    ):
        digest_prefix = hashlib.sha256(
            os.path.dirname(abs_src).encode("utf-8", errors="replace")
        ).hexdigest()[:8]
        rel_norm = f"_ext_{digest_prefix}/{os.path.basename(abs_src)}"
    elif os.path.normcase(effective_root) != os.path.normcase(abs_base):
        root_prefix = hashlib.sha256(
            effective_root.encode("utf-8", errors="replace")
        ).hexdigest()[:8]
        rel_norm = f"_root_{root_prefix}/{rel_norm.lstrip('/')}"

    return os.path.normpath(rel_norm.lstrip("/\\"))


def send_to_os_trash(
    path: str | os.PathLike,
    *,
    trash_fn: Callable[[str], Any] | None = None,
) -> tuple[bool, str | None]:
    """Export a confirmed staged file to native OS Trash with graceful headless fallback.

    Parameters
    ----------
    path : str | os.PathLike
        Path to the staged duplicate file to send to OS Trash.
    trash_fn : Callable[[str], Any] | None, optional
        Injectable Trash callable; defaults to ``send2trash.send2trash``.

    Returns
    -------
    tuple[bool, str | None]
        ``(True, None)`` when exported to OS Trash; ``(False, reason)`` when OS Trash
        is unavailable or fails (leaving the staged file intact on disk).
    """
    target = os.path.abspath(os.fspath(path))
    if not os.path.lexists(target):
        return False, f"Staged path does not exist: {target}"

    effective_trash_fn = trash_fn
    if effective_trash_fn is None:
        try:
            from send2trash import send2trash as _send2trash

            effective_trash_fn = _send2trash
        except ImportError as exc:
            logging.warning(
                "send2trash is unavailable (%s); keeping staged copy at %s.",
                exc,
                target,
            )
            return False, f"send2trash unavailable: {exc}"

    try:
        effective_trash_fn(target)
        return True, None
    except (OSError, RuntimeError, ValueError, TypeError) as exc:
        logging.warning(
            "OS Trash unavailable or failed for %s (%s); keeping staged copy active.",
            target,
            exc,
        )
        return False, str(exc)


def _set_posix_mode(path: str, mode: int) -> None:
    """Set POSIX file permissions mode if on non-Windows platform."""
    if sys.platform != "win32":
        with suppress(OSError):
            os.chmod(path, mode)
