import os
import stat
from unittest.mock import patch

import pytest

from smart_autosorter.core.resilient_file_ops import (
    _collect_open_write_inodes_linux,
    _collect_open_write_inodes_psutil,
    _darwin_fd_has_write_flag,
    _has_open_write_handle_linux,
    _has_open_write_handle_psutil,
    _has_open_write_handle_windows,
    has_open_write_handle,
    resilient_file_hash,
    resilient_move,
    resilient_remove,
    resilient_rmtree,
    snapshot_open_write_handles,
)

pytestmark = pytest.mark.cross_platform


def test_resilient_remove_success(tmp_path):
    # Test successful removal of a file
    f = tmp_path / "test_file.txt"
    f.write_text("hello")
    assert f.exists()
    resilient_remove(str(f))
    assert not f.exists()


def test_resilient_remove_dir_success(tmp_path):
    # Test successful removal of an empty directory
    d = tmp_path / "test_dir"
    d.mkdir()
    assert d.exists()
    resilient_remove(str(d))
    assert not d.exists()


@patch("smart_autosorter.core.resilient_file_ops.IS_WINDOWS", True)
@patch("smart_autosorter.core.resilient_file_ops.MAX_ATTEMPTS", 5)
@patch("smart_autosorter.core.resilient_file_ops.RETRY_DELAY", 0.01)
@patch("gc.collect")
@patch("time.sleep")
def test_resilient_remove_permission_error_chmod(mock_sleep, mock_collect, tmp_path):
    # Test that read-only permission issues are corrected dynamically
    f = tmp_path / "readonly_file.txt"
    f.write_text("cannot delete me easily")

    # Make it read-only
    f.chmod(stat.S_IREAD)

    # We mock os.remove to raise PermissionError first, then succeed after chmod
    original_remove = os.remove
    calls = []

    def mock_remove(path):
        calls.append(path)
        # Raise PermissionError on the first call
        if len(calls) == 1:
            raise PermissionError("Permission denied")
        return original_remove(path)

    with patch("os.remove", side_effect=mock_remove):
        resilient_remove(str(f))

    assert not f.exists()
    assert len(calls) == 2


@patch("smart_autosorter.core.resilient_file_ops.IS_WINDOWS", True)
@patch("smart_autosorter.core.resilient_file_ops.MAX_ATTEMPTS", 3)
@patch("smart_autosorter.core.resilient_file_ops.RETRY_DELAY", 0.01)
@patch("gc.collect")
@patch("time.sleep")
def test_resilient_remove_retry_gc_trigger(mock_sleep, mock_collect):
    # Test that garbage collection is triggered immediately before each retry
    # We raise OSError on all attempts
    with patch("os.remove", side_effect=OSError("Locked file")):
        with pytest.raises(OSError):
            resilient_remove("mock_locked_file.txt")

    # Max attempts = 3. First attempt fails. 2 retries are attempted.
    # Before each of the 2 retries, gc.collect() should be called.
    assert mock_collect.call_count == 2
    assert mock_sleep.call_count == 2


@patch("smart_autosorter.core.resilient_file_ops.IS_WINDOWS", False)
@patch("smart_autosorter.core.resilient_file_ops.MAX_ATTEMPTS", 1)
@patch("smart_autosorter.core.resilient_file_ops.RETRY_DELAY", 0.0)
@patch("gc.collect")
@patch("time.sleep")
def test_resilient_remove_non_windows_bypass_retry(mock_sleep, mock_collect):
    # On non-Windows platforms, retries and sleep are bypassed (MAX_ATTEMPTS = 1)
    with patch("os.remove", side_effect=OSError("Locked file")):
        with pytest.raises(OSError):
            resilient_remove("mock_locked_file.txt")

    assert mock_collect.call_count == 0
    assert mock_sleep.call_count == 0


@patch("smart_autosorter.core.resilient_file_ops.IS_WINDOWS", True)
@patch("smart_autosorter.core.resilient_file_ops.MAX_ATTEMPTS", 3)
@patch("smart_autosorter.core.resilient_file_ops.RETRY_DELAY", 0.01)
@patch("gc.collect")
@patch("time.sleep")
def test_resilient_move_success(mock_sleep, mock_collect, tmp_path):
    src = tmp_path / "src.txt"
    dst = tmp_path / "dst.txt"
    src.write_text("move me")

    resilient_move(str(src), str(dst))
    assert not src.exists()
    assert dst.exists()
    assert dst.read_text() == "move me"


@patch("smart_autosorter.core.resilient_file_ops.IS_WINDOWS", True)
@patch("smart_autosorter.core.resilient_file_ops.MAX_ATTEMPTS", 3)
@patch("smart_autosorter.core.resilient_file_ops.RETRY_DELAY", 0.01)
@patch("gc.collect")
@patch("time.sleep")
def test_resilient_move_retry_gc_trigger(mock_sleep, mock_collect):
    # Test that move failure triggers gc.collect and sleeps
    # We patch shutil.move with a regular python function, so it's not a Mock instance
    def fake_move(s, d):
        raise OSError("Locked")

    with patch("os.replace", side_effect=OSError("Locked")):
        with patch("shutil.move", new=fake_move):
            with pytest.raises(OSError):
                resilient_move("src.txt", "dst.txt")

    assert mock_collect.call_count == 2
    assert mock_sleep.call_count == 2


def test_resilient_file_hash_success(tmp_path):
    f = tmp_path / "sample.txt"
    f.write_text("test content")
    h = resilient_file_hash(str(f))
    # SHA-256 hash of "test content"
    import hashlib

    expected = hashlib.sha256(b"test content").hexdigest()
    assert h == expected


def test_resilient_file_hash_normalize_text(tmp_path):
    f = tmp_path / "script.py"
    # Write file with CRLF line endings
    f.write_bytes(b"line1\r\nline2\r\n")

    import hashlib

    # With normalize_text=False, hash includes \r\n
    raw_hash = resilient_file_hash(str(f), normalize_text=False)
    expected_raw = hashlib.sha256(b"line1\r\nline2\r\n").hexdigest()
    assert raw_hash == expected_raw

    # With normalize_text=True, hash normalizes \r\n to \n
    norm_hash = resilient_file_hash(str(f), normalize_text=True)
    expected_norm = hashlib.sha256(b"line1\nline2\n").hexdigest()
    assert norm_hash == expected_norm


def test_resilient_file_hash_skip_media_tags(tmp_path):
    # Construct a mock MP3 with ID3 header
    id3_header = (
        b"ID3\x03\x00\x00\x00\x00\x00\x0a" + b"1234567890"
    )  # 10 byte header + 10 byte tag
    audio_data = b"AUDIO_DATA_PAYLOAD_12345"
    mp3_file = tmp_path / "test.mp3"
    mp3_file.write_bytes(id3_header + audio_data)

    import hashlib

    # With skip_media_tags=False (default), hash computes full file hash
    full_hash = resilient_file_hash(str(mp3_file), skip_media_tags=False)
    assert full_hash == hashlib.sha256(id3_header + audio_data).hexdigest()

    # With skip_media_tags=True, hash computes audio payload only
    payload_hash = resilient_file_hash(str(mp3_file), skip_media_tags=True)
    assert payload_hash == hashlib.sha256(audio_data).hexdigest()
    assert full_hash != payload_hash


@patch("smart_autosorter.core.resilient_file_ops.IS_WINDOWS", True)
@patch("smart_autosorter.core.resilient_file_ops.MAX_ATTEMPTS", 5)
@patch("smart_autosorter.core.resilient_file_ops.RETRY_DELAY", 0.01)
@patch("gc.collect")
@patch("time.sleep")
def test_resilient_file_hash_transient_permission_error_recovery(
    mock_sleep, mock_collect, tmp_path
):
    f = tmp_path / "locked.bin"
    f.write_bytes(b"locked_content_payload")

    import builtins
    import hashlib

    expected_hash = hashlib.sha256(b"locked_content_payload").hexdigest()

    real_open = builtins.open
    calls = []

    def mock_open_func(file_path, *args, **kwargs):
        calls.append(file_path)
        if len(calls) < 3:
            raise PermissionError("File in use by another process")
        return real_open(file_path, *args, **kwargs)

    import builtins

    with patch("builtins.open", side_effect=mock_open_func):
        computed_hash = resilient_file_hash(str(f))

    assert computed_hash == expected_hash
    assert len(calls) == 3
    assert mock_collect.call_count == 2
    assert mock_sleep.call_count == 2


def test_scanner_and_extractor_hash_alignment(tmp_path):
    from smart_autosorter.core.extractor import get_file_hash
    from smart_autosorter.core.forensic_scanner import ForensicScanner

    # Standard file: ForensicScanner and extractor.get_file_hash return identical full-file hashes
    txt_file = tmp_path / "document.txt"
    txt_file.write_text("Hello World Forensic")

    scanner_hash = ForensicScanner.compute_sha256(str(txt_file))
    extractor_hash = get_file_hash(str(txt_file))

    assert scanner_hash == extractor_hash

    # Media file: ForensicScanner computes full-file hash, extractor.get_file_hash skips tags
    id3_header = b"ID3\x03\x00\x00\x00\x00\x00\x0a" + b"1234567890"
    audio_data = b"AUDIO_DATA"
    mp3_file = tmp_path / "song.mp3"
    mp3_file.write_bytes(id3_header + audio_data)

    scanner_mp3_hash = ForensicScanner.compute_sha256(str(mp3_file))
    extractor_mp3_hash = get_file_hash(str(mp3_file))

    import hashlib

    assert scanner_mp3_hash == hashlib.sha256(id3_header + audio_data).hexdigest()
    assert extractor_mp3_hash == hashlib.sha256(audio_data).hexdigest()


@patch("smart_autosorter.core.resilient_file_ops.IS_WINDOWS", True)
@patch("smart_autosorter.core.resilient_file_ops.MAX_ATTEMPTS", 3)
@patch("smart_autosorter.core.resilient_file_ops.RETRY_DELAY", 0.01)
@patch("gc.collect")
@patch("time.sleep")
def test_resilient_file_hash_retry_and_gc(mock_sleep, mock_collect):
    # Test hashing fails initially and retries
    calls = []

    def mock_open(*args, **kwargs):
        calls.append(args)
        raise OSError("Sharing violation")

    with patch("builtins.open", side_effect=mock_open):
        resilient_file_hash("test.txt")

    # We should have seen MAX_ATTEMPTS calls (3)
    assert len(calls) == 3
    # GC should be called before each of the 2 retry attempts
    assert mock_collect.call_count == 2
    assert mock_sleep.call_count == 2


@patch("smart_autosorter.core.resilient_file_ops.IS_WINDOWS", False)
@patch("smart_autosorter.core.resilient_file_ops.MAX_ATTEMPTS", 1)
@patch("smart_autosorter.core.resilient_file_ops.RETRY_DELAY", 0.0)
@patch("gc.collect")
@patch("time.sleep")
def test_resilient_file_hash_non_windows_no_retry(mock_sleep, mock_collect):
    calls = []

    def mock_open(*args, **kwargs):
        calls.append(args)
        raise OSError("Sharing violation")

    with patch("builtins.open", side_effect=mock_open):
        resilient_file_hash("test.txt")

    # On non-Windows, it should bypass retries entirely and try exactly once
    assert len(calls) == 1
    assert mock_collect.call_count == 0
    assert mock_sleep.call_count == 0


def test_resilient_rmtree_readonly_contents(tmp_path):
    sub = tmp_path / "sub"
    sub.mkdir()
    f = sub / "readonly.txt"
    f.write_text("read only content")
    f.chmod(stat.S_IREAD)

    assert f.exists()
    resilient_rmtree(str(tmp_path / "sub"))
    assert not sub.exists()


def test_resilient_rmtree_warning_logged_after_max_attempts(tmp_path, caplog):
    import logging

    d = tmp_path / "dummy_dir"
    d.mkdir()

    with caplog.at_level(logging.WARNING):
        with patch("shutil.rmtree", side_effect=OSError("Access denied")):
            with pytest.raises(OSError, match="Access denied"):
                resilient_rmtree(str(d))

    assert (
        f"Failed to rmtree {d} after" in caplog.text
        or f"Failed to rmtree <USER_HOME>/{d.name} after" in caplog.text
        or f"Failed to rmtree <USER_HOME>\\{d.name} after" in caplog.text
    )


def test_resilient_rmtree_ignore_errors(tmp_path, caplog):
    import logging

    d = tmp_path / "dummy_dir"
    d.mkdir()

    with caplog.at_level(logging.WARNING):
        with patch("shutil.rmtree", side_effect=OSError("Access denied")):
            resilient_rmtree(str(d), ignore_errors=True)

    assert (
        f"Failed to rmtree {d} after" in caplog.text
        or f"Failed to rmtree <USER_HOME>/{d.name} after" in caplog.text
        or f"Failed to rmtree <USER_HOME>\\{d.name} after" in caplog.text
    )


def test_has_open_write_handle_live_file_modes(tmp_path):
    assert has_open_write_handle("") is False
    assert has_open_write_handle(tmp_path / "nonexistent.bin") is False
    assert has_open_write_handle(tmp_path) is False

    target = tmp_path / "payload.bin"
    target.write_bytes(b"")
    assert has_open_write_handle(target) is False

    with open(target, "rb"):
        assert has_open_write_handle(target) is False

    with open(target, "wb"):
        assert has_open_write_handle(target) is True

    with open(target, "ab"):
        assert has_open_write_handle(target) is True

    with open(target, "r+b"):
        assert has_open_write_handle(target) is True

    assert has_open_write_handle(target) is False

    with (
        patch("smart_autosorter.core.resilient_file_ops.sys.platform", "win32"),
        patch(
            "smart_autosorter.core.resilient_file_ops._has_open_write_handle_windows",
            return_value=True,
        ) as mock_win,
    ):
        assert has_open_write_handle(target) is True
        mock_win.assert_called_once()

    with (
        patch("smart_autosorter.core.resilient_file_ops.sys.platform", "darwin"),
        patch(
            "smart_autosorter.core.resilient_file_ops._has_open_write_handle_psutil",
            return_value=False,
        ) as mock_psutil,
    ):
        assert has_open_write_handle(target) is False
        mock_psutil.assert_called_once()


@pytest.mark.skipif(
    os.name == "nt",
    reason="Tests Linux /proc/<pid>/fd symlink and lstat permission semantics",
)
def test_has_open_write_handle_linux_proc_tree_and_permissions(tmp_path):
    target = tmp_path / "download.bin"
    target.write_bytes(b"chunk")
    st = os.stat(target)

    assert (
        _has_open_write_handle_linux(
            st.st_dev, st.st_ino, proc_root=str(tmp_path / "no_proc")
        )
        is False
    )

    fake_proc = tmp_path / "proc"
    (fake_proc / "self").mkdir(parents=True)

    # Process 101: read-only fdinfo (O_RDONLY = 0)
    pid_ro = fake_proc / "101"
    (pid_ro / "fd").mkdir(parents=True)
    (pid_ro / "fdinfo").mkdir(parents=True)
    os.symlink(target, pid_ro / "fd" / "3")
    (pid_ro / "fdinfo" / "3").write_text("pos:\t0\nflags:\t0100000\n", encoding="utf-8")
    assert (
        _has_open_write_handle_linux(st.st_dev, st.st_ino, proc_root=str(fake_proc))
        is False
    )

    # Process 102: write fdinfo (O_WRONLY = 1)
    pid_rw = fake_proc / "102"
    (pid_rw / "fd").mkdir(parents=True)
    (pid_rw / "fdinfo").mkdir(parents=True)
    os.symlink(target, pid_rw / "fd" / "4")
    (pid_rw / "fdinfo" / "4").write_text("pos:\t0\nflags:\t0100001\n", encoding="utf-8")
    assert (
        _has_open_write_handle_linux(st.st_dev, st.st_ino, proc_root=str(fake_proc))
        is True
    )

    # Fallback to lstat mode bit when fdinfo is missing/unreadable
    (pid_rw / "fdinfo" / "4").unlink()
    assert (
        _has_open_write_handle_linux(st.st_dev, st.st_ino, proc_root=str(fake_proc))
        is True
    )


def test_has_open_write_handle_psutil_and_darwin_modes(tmp_path):
    import sys
    from types import SimpleNamespace

    import psutil

    target = tmp_path / "safari_item.pdf"
    target.write_bytes(b"")
    st = os.stat(target)

    class _FakeProc:
        def __init__(self, pid, files, err=None):
            self.pid = pid
            self._files = files
            self._err = err

        def open_files(self):
            if self._err is not None:
                raise self._err
            return self._files

    procs_readonly = [
        _FakeProc(10, [], err=psutil.AccessDenied(pid=10)),
        _FakeProc(11, [SimpleNamespace(path=str(target), fd=5, mode="r")]),
    ]
    with patch("psutil.process_iter", return_value=procs_readonly):
        assert _has_open_write_handle_psutil(str(target), st.st_dev, st.st_ino) is False

    procs_write_mode = [
        _FakeProc(12, [SimpleNamespace(path=str(target), fd=6, mode="w")]),
    ]
    with patch("psutil.process_iter", return_value=procs_write_mode):
        assert _has_open_write_handle_psutil(str(target), st.st_dev, st.st_ino) is True

    # macOS popenfile omits .mode; verify live same-PID fcntl check on POSIX
    if sys.platform != "win32":
        with open(target, "rb") as ro_fh:
            procs_darwin_ro = [
                _FakeProc(
                    os.getpid(), [SimpleNamespace(path=str(target), fd=ro_fh.fileno())]
                )
            ]
            with patch("psutil.process_iter", return_value=procs_darwin_ro):
                assert (
                    _has_open_write_handle_psutil(str(target), st.st_dev, st.st_ino)
                    is False
                )

        with open(target, "wb") as rw_fh:
            procs_darwin_rw = [
                _FakeProc(
                    os.getpid(), [SimpleNamespace(path=str(target), fd=rw_fh.fileno())]
                )
            ]
            with patch("psutil.process_iter", return_value=procs_darwin_rw):
                assert (
                    _has_open_write_handle_psutil(str(target), st.st_dev, st.st_ino)
                    is True
                )

    # Platform-independent fcntl stub and win32 fallback checks
    from types import ModuleType

    def _make_fake_fcntl(fn):
        mod = ModuleType("fcntl")
        setattr(mod, "F_GETFL", 3)
        setattr(mod, "fcntl", fn)
        return mod

    def _raise_ebadf(_fd: int, _cmd: int) -> int:
        raise OSError("bad fd")

    procs_same_pid = [_FakeProc(os.getpid(), [SimpleNamespace(path=str(target), fd=9)])]

    with (
        patch("smart_autosorter.core.resilient_file_ops.sys.platform", "darwin"),
        patch.dict(
            sys.modules, {"fcntl": _make_fake_fcntl(lambda _fd, _cmd: os.O_RDONLY)}
        ),
        patch("psutil.process_iter", return_value=procs_same_pid),
    ):
        assert _has_open_write_handle_psutil(str(target), st.st_dev, st.st_ino) is False

    with (
        patch("smart_autosorter.core.resilient_file_ops.sys.platform", "darwin"),
        patch.dict(
            sys.modules, {"fcntl": _make_fake_fcntl(lambda _fd, _cmd: os.O_WRONLY)}
        ),
        patch("psutil.process_iter", return_value=procs_same_pid),
    ):
        assert _has_open_write_handle_psutil(str(target), st.st_dev, st.st_ino) is True

    with (
        patch("smart_autosorter.core.resilient_file_ops.sys.platform", "darwin"),
        patch.dict(sys.modules, {"fcntl": _make_fake_fcntl(_raise_ebadf)}),
        patch("psutil.process_iter", return_value=procs_same_pid),
    ):
        assert _has_open_write_handle_psutil(str(target), st.st_dev, st.st_ino) is False

    with (
        patch("smart_autosorter.core.resilient_file_ops.sys.platform", "win32"),
        patch("ctypes.CDLL", side_effect=OSError("no libc on win32")),
        patch("psutil.process_iter", return_value=procs_same_pid),
    ):
        assert _has_open_write_handle_psutil(str(target), st.st_dev, st.st_ino) is False

    # Cross-PID proc_pidfdinfo path on Darwin
    class _FakeLibc:
        def __init__(self, flags_val: int, ret_val: int = 64):
            self._flags_val = flags_val
            self._ret_val = ret_val

        def proc_pidfdinfo(self, pid, fd, flavor, buf, size):
            if self._ret_val <= 0:
                return self._ret_val
            encoded = self._flags_val.to_bytes(4, byteorder=sys.byteorder)
            buf[:4] = encoded
            return self._ret_val

    with patch("ctypes.CDLL", return_value=_FakeLibc(0x0001)):  # FREAD only
        assert _darwin_fd_has_write_flag(os.getpid() + 99999, 7) is False

    with patch("ctypes.CDLL", return_value=_FakeLibc(0x0002)):  # FWRITE set
        assert _darwin_fd_has_write_flag(os.getpid() + 99999, 7) is True

    with patch("ctypes.CDLL", return_value=_FakeLibc(0x0002, ret_val=0)):  # EBADF/EPERM
        assert _darwin_fd_has_write_flag(os.getpid() + 99999, 7) is False

    procs_no_fd = [_FakeProc(88, [SimpleNamespace(path=str(target), fd=-1)])]
    with patch("psutil.process_iter", return_value=procs_no_fd):
        assert _has_open_write_handle_psutil(str(target), st.st_dev, st.st_ino) is False


def test_has_open_write_handle_windows_share_checks(tmp_path):
    import ctypes

    target = str(tmp_path / "edge_download.zip")
    closed_handles = []
    seen_share_modes = []

    class _FakeFunc:
        def __init__(self, fn):
            self._fn = fn
            self.argtypes = None
            self.restype = None

        def __call__(self, *args):
            return self._fn(*args)

    class _FakeKernel32:
        def __init__(self, handle_ret, err_obj=None):
            def _create(*args):
                seen_share_modes.append(args[2])
                if err_obj is not None:
                    raise err_obj
                return handle_ret

            def _close(h):
                closed_handles.append(h)
                return 1

            self.CreateFileW = _FakeFunc(_create)
            self.CloseHandle = _FakeFunc(_close)

    invalid_handle = ctypes.c_void_p(-1).value

    with patch("ctypes.WinDLL", None, create=True):
        assert _has_open_write_handle_windows(target) is False

    with (
        patch(
            "ctypes.WinDLL",
            return_value=_FakeKernel32(invalid_handle),
            create=True,
        ),
        patch("ctypes.get_last_error", return_value=32, create=True),
    ):
        assert _has_open_write_handle_windows(target) is True

    with (
        patch(
            "ctypes.WinDLL",
            return_value=_FakeKernel32(invalid_handle),
            create=True,
        ),
        patch("ctypes.get_last_error", return_value=2, create=True),
    ):
        assert _has_open_write_handle_windows(target) is False

    with patch(
        "ctypes.WinDLL",
        return_value=_FakeKernel32(12345),
        create=True,
    ):
        assert _has_open_write_handle_windows(target) is False
        assert closed_handles == [12345]

    win_share_err = OSError("sharing violation")
    setattr(win_share_err, "winerror", 32)
    with patch(
        "ctypes.WinDLL",
        return_value=_FakeKernel32(None, err_obj=win_share_err),
        create=True,
    ):
        assert _has_open_write_handle_windows(target) is True
    assert all(mode == (0x00000001 | 0x00000004) for mode in seen_share_modes)


@pytest.mark.skipif(
    os.name == "nt",
    reason="Tests Linux /proc/<pid>/fd symlink snapshot semantics",
)
def test_collect_open_write_inodes_linux_snapshot(tmp_path):
    ro_file = tmp_path / "readonly.bin"
    ro_file.write_bytes(b"ro")
    rw_file = tmp_path / "writing.bin"
    rw_file.write_bytes(b"rw")
    sub_dir = tmp_path / "subdir"
    sub_dir.mkdir()

    ro_st = os.stat(ro_file)
    rw_st = os.stat(rw_file)

    assert (
        _collect_open_write_inodes_linux(str(tmp_path / "missing_proc")) == frozenset()
    )

    fake_proc = tmp_path / "proc"
    (fake_proc / "self").mkdir(parents=True)

    pid_ro = fake_proc / "201"
    (pid_ro / "fd").mkdir(parents=True)
    (pid_ro / "fdinfo").mkdir(parents=True)
    os.symlink(ro_file, pid_ro / "fd" / "3")
    (pid_ro / "fdinfo" / "3").write_text("flags:\t0100000\n", encoding="utf-8")
    os.symlink(sub_dir, pid_ro / "fd" / "4")
    (pid_ro / "fdinfo" / "4").write_text("flags:\t0100001\n", encoding="utf-8")

    pid_rw = fake_proc / "202"
    (pid_rw / "fd").mkdir(parents=True)
    (pid_rw / "fdinfo").mkdir(parents=True)
    os.symlink(rw_file, pid_rw / "fd" / "5")
    (pid_rw / "fdinfo" / "5").write_text("flags:\t0100002\n", encoding="utf-8")

    snap = _collect_open_write_inodes_linux(str(fake_proc))
    assert (rw_st.st_dev, rw_st.st_ino) in snap
    assert (ro_st.st_dev, ro_st.st_ino) not in snap


def test_collect_open_write_inodes_psutil_and_dispatch(tmp_path):
    from types import SimpleNamespace

    import psutil

    ro_file = tmp_path / "ro.txt"
    ro_file.write_text("ro", encoding="utf-8")
    rw_file = tmp_path / "rw.txt"
    rw_file.write_text("rw", encoding="utf-8")
    darwin_file = tmp_path / "darwin_rw.txt"
    darwin_file.write_text("drw", encoding="utf-8")

    ro_st = os.stat(ro_file)
    rw_st = os.stat(rw_file)
    darwin_st = os.stat(darwin_file)

    class _FakeProc:
        def __init__(self, pid, files, err=None):
            self.pid = pid
            self._files = files
            self._err = err

        def open_files(self):
            if self._err is not None:
                raise self._err
            return self._files

    procs = [
        _FakeProc(10, [], err=psutil.AccessDenied(pid=10)),
        _FakeProc(11, [SimpleNamespace(path=str(ro_file), fd=3, mode="r")]),
        _FakeProc(12, [SimpleNamespace(path=str(rw_file), fd=4, mode="w")]),
        _FakeProc(13, [SimpleNamespace(path=str(darwin_file), fd=5)]),
    ]
    with (
        patch("psutil.process_iter", return_value=procs),
        patch(
            "smart_autosorter.core.resilient_file_ops._darwin_fd_has_write_flag",
            return_value=True,
        ),
    ):
        snap = _collect_open_write_inodes_psutil()
    assert (rw_st.st_dev, rw_st.st_ino) in snap
    assert (darwin_st.st_dev, darwin_st.st_ino) in snap
    assert (ro_st.st_dev, ro_st.st_ino) not in snap

    with patch("smart_autosorter.core.resilient_file_ops.sys.platform", "win32"):
        assert snapshot_open_write_handles() is None

    with (
        patch("smart_autosorter.core.resilient_file_ops.sys.platform", "linux"),
        patch(
            "smart_autosorter.core.resilient_file_ops._collect_open_write_inodes_linux",
            return_value=frozenset({(1, 2)}),
        ) as mock_linux,
    ):
        assert snapshot_open_write_handles() == frozenset({(1, 2)})
        mock_linux.assert_called_once()

    with (
        patch("smart_autosorter.core.resilient_file_ops.sys.platform", "darwin"),
        patch(
            "smart_autosorter.core.resilient_file_ops._collect_open_write_inodes_psutil",
            return_value=frozenset({(3, 4)}),
        ) as mock_psutil,
    ):
        assert snapshot_open_write_handles() == frozenset({(3, 4)})
        mock_psutil.assert_called_once()
