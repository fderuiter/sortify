"""Regression tests for ScanFilter active-write snapshot caching and mover filter reuse."""

from __future__ import annotations

import os
import sys
import threading
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from smart_autosorter.config import AppSettings
from smart_autosorter.core.db_conn import clear_connection_cache
from smart_autosorter.core.mover import execute_moves
from smart_autosorter.core.pipeline import validate_drop_paths
from smart_autosorter.core.scanner import (
    ScanFilter,
    get_files_recursively,
    has_active_companion_file,
)
from smart_autosorter.core.session import AppSession


def test_recursive_scan_500_files_single_scandir_and_single_process_walk(
    tmp_path: Path,
) -> None:
    """500-file recursive scan performs 1 os.scandir on target dir and <=1 process walk."""
    ws = tmp_path / "downloads"
    ws.mkdir()
    for idx in range(500):
        (ws / f"doc_{idx:04d}.txt").write_text("ready", encoding="utf-8")

    # Add an actively downloaded file with companion sidecar and a live open-write file
    active_companion = ws / "video.mp4"
    active_companion.write_text("partial", encoding="utf-8")
    (ws / "video.mp4.part").write_text("downloading", encoding="utf-8")

    open_write_file = ws / "recording.mkv"
    open_write_file.write_text("stream", encoding="utf-8")

    ws_abs = os.path.abspath(str(ws))
    real_scandir = os.scandir
    counts = {"dir": 0, "proc": 0}

    def counting_scandir(path: str | os.PathLike[str] = "."):
        p = os.path.abspath(os.fspath(path))
        if p == ws_abs:
            counts["dir"] += 1
        elif os.fspath(path) == "/proc":
            counts["proc"] += 1
        return real_scandir(path)

    scan_filter = ScanFilter(base_dir=str(ws), max_depth=0)
    with (
        open(open_write_file, "ab"),
        patch("os.scandir", side_effect=counting_scandir),
    ):
        files = get_files_recursively(str(ws), scan_filter=scan_filter)

    assert len(files) == 500
    assert "video.mp4" not in files
    assert "recording.mkv" not in files
    assert counts["dir"] == 1
    if sys.platform.startswith("linux"):
        assert counts["proc"] <= 1
    diag = scan_filter.diagnostics.to_dict()
    assert diag["active_write"] == 2
    assert diag["ignored_extension"] == 1


def test_validate_drop_paths_50_files_single_dir_scan_and_process_walk(
    tmp_path: Path,
) -> None:
    """validate_drop_paths on 50 files in one folder performs 1 dir scan and <=1 process walk."""
    ws = tmp_path / "drop_batch"
    ws.mkdir()
    dropped: list[str] = []
    for idx in range(50):
        p = ws / f"item_{idx:03d}.txt"
        p.write_text("ok", encoding="utf-8")
        dropped.append(str(p))

    active = ws / "in_progress.pdf"
    active.write_text("downloading", encoding="utf-8")
    (ws / "in_progress.pdf.crdownload").write_text("part", encoding="utf-8")
    dropped.append(str(active))

    ws_abs = os.path.abspath(str(ws))
    real_scandir = os.scandir
    counts = {"dir": 0, "proc": 0}

    def counting_scandir(path: str | os.PathLike[str] = "."):
        p = os.path.abspath(os.fspath(path))
        if p == ws_abs:
            counts["dir"] += 1
        elif os.fspath(path) == "/proc":
            counts["proc"] += 1
        return real_scandir(path)

    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    settings.PROTECTED_PATHS = []

    with patch("os.scandir", side_effect=counting_scandir):
        valid_paths, issues = validate_drop_paths(dropped, settings=settings)

    assert len(valid_paths) == 50
    assert len(issues) == 1
    assert issues[0].detail == "active_write"
    assert counts["dir"] == 1
    if sys.platform.startswith("linux"):
        assert counts["proc"] <= 1


def test_async_move_engine_reuses_scan_filter_and_refreshes_between_chunks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AsyncMoveEngine reuses one ScanFilter across items and refreshes snapshots per chunk."""
    ws = tmp_path / "workspace"
    ws.mkdir()
    monkeypatch.setenv("AUTOSORTER_APP_DIR", str(tmp_path / "app_data"))
    monkeypatch.setenv("PYTHON_KEYRING_BACKEND", "keyring.backends.fail.Keyring")

    dest_dir = ws / "Docs"
    dest_dir.mkdir()

    plan_docs: dict[str, Any] = {}
    for idx in range(5):
        name = f"file_{idx}.txt"
        (ws / name).write_text(f"payload {idx}", encoding="utf-8")
        plan_docs[name] = {
            "__type__": "file",
            "relative_source": name,
            "target_filename": name,
        }

    plan: dict[str, Any] = {"Docs": plan_docs}

    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    settings.PROTECTED_PATHS = []
    session = AppSession(settings, base_dir=str(ws))

    from_settings_calls = 0
    refresh_calls = 0
    orig_from_settings = ScanFilter.from_settings
    orig_refresh = ScanFilter.refresh_active_write_snapshots

    def counting_from_settings(cls, *args, **kwargs):
        nonlocal from_settings_calls
        from_settings_calls += 1
        return orig_from_settings(*args, **kwargs)

    def counting_refresh(self):
        nonlocal refresh_calls
        refresh_calls += 1
        return orig_refresh(self)

    try:
        with (
            patch.object(
                ScanFilter, "from_settings", classmethod(counting_from_settings)
            ),
            patch.object(
                ScanFilter, "refresh_active_write_snapshots", counting_refresh
            ),
        ):
            result = execute_moves(
                str(ws),
                plan,
                session.db,
                session.history_manager,
                runtime_settings=settings,
                chunk_size=2,
            )
    finally:
        session.close()
        clear_connection_cache(only_current_and_inactive=False)

    assert result["real_move_count"] == 5
    # 1 ScanFilter built for AsyncMoveEngine.execute (not 1 per item in _prepare_chunk_move_item)
    assert from_settings_calls == 1
    # 5 items with chunk size 2 -> 3 chunks -> refresh called before chunks 1 and 2
    assert refresh_calls == 2


def test_scan_filter_snapshot_thread_safety(tmp_path: Path) -> None:
    """Concurrent calls to is_actively_written build at most 1 snapshot and 1 dir scan."""
    ws = tmp_path / "concurrent"
    ws.mkdir()
    files = []
    for idx in range(16):
        p = ws / f"worker_{idx:02d}.txt"
        p.write_text("data", encoding="utf-8")
        files.append(str(p))

    ws_abs = os.path.abspath(str(ws))
    real_scandir = os.scandir
    counts = {"dir": 0, "snapshot": 0}
    count_lock = threading.Lock()

    def counting_scandir(path: str | os.PathLike[str] = "."):
        if os.path.abspath(os.fspath(path)) == ws_abs:
            with count_lock:
                counts["dir"] += 1
        return real_scandir(path)

    def fake_snapshot() -> frozenset[tuple[int, int]]:
        with count_lock:
            counts["snapshot"] += 1
        return frozenset()

    scan_filter = ScanFilter(base_dir=str(ws))
    barrier = threading.Barrier(8)
    errors: list[BaseException] = []

    def worker(slice_paths: list[str]) -> None:
        try:
            barrier.wait()
            for p in slice_paths:
                assert scan_filter.is_actively_written(p, base_dir=str(ws)) is False
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)

    with (
        patch("os.scandir", side_effect=counting_scandir),
        patch(
            "smart_autosorter.core.resilient_file_ops.snapshot_open_write_handles",
            side_effect=fake_snapshot,
        ),
    ):
        threads = [
            threading.Thread(target=worker, args=(files[i * 2 : (i + 1) * 2],))
            for i in range(8)
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

    assert not errors
    assert counts["dir"] == 1
    assert counts["snapshot"] == 1


def test_scan_filter_companion_parity_with_standalone(tmp_path: Path) -> None:
    """ScanFilter.has_active_companion_file matches standalone has_active_companion_file."""
    ws = tmp_path / "companions"
    ws.mkdir()

    # 1. Standard download sidecar
    vid = ws / "movie.mp4"
    vid.write_text("data", encoding="utf-8")
    (ws / "movie.mp4.part").write_text("part", encoding="utf-8")

    # 2. Zero-byte placeholder + custom ignored extension sidecar
    custom_zero = ws / "custom.dat"
    custom_zero.write_bytes(b"")
    (ws / "custom.dat.mytemp").write_text("tmp", encoding="utf-8")

    # 3. Zero-byte stem sidecar (report.pdf + report.foo.crdownload)
    stem_zero = ws / "report.pdf"
    stem_zero.write_bytes(b"")
    (ws / "report.1234.crdownload").write_text("dl", encoding="utf-8")

    # 4. Office 7-char and 8+ char truncated lock files
    doc7 = ws / "abcdefg.docx"
    doc7.write_text("doc7", encoding="utf-8")
    (ws / "~$bcdefg.docx").write_text("lock7", encoding="utf-8")

    doc8 = ws / "abcdefghij.xlsx"
    doc8.write_text("doc8", encoding="utf-8")
    (ws / "~$cdefghij.xlsx").write_text("lock8", encoding="utf-8")

    # 5. LibreOffice lock
    odt = ws / "notes.odt"
    odt.write_text("odt", encoding="utf-8")
    (ws / ".~lock.notes.odt#").write_text("lo-lock", encoding="utf-8")

    # 6. Ready file
    ready = ws / "clean.txt"
    ready.write_text("clean", encoding="utf-8")

    custom_exts = [".mytemp"]
    sf = ScanFilter(base_dir=str(ws), ignored_extensions=custom_exts)
    for target in (vid, custom_zero, stem_zero, doc7, doc8, odt, ready):
        expected = has_active_companion_file(target, ignored_extensions=custom_exts)
        actual = sf.has_active_companion_file(str(target))
        assert actual is expected, f"Mismatch for {target.name}"

    assert sf.has_active_companion_file(str(ready)) is False
    assert sf.has_active_companion_file(str(ws / "~$bcdefg.docx")) is False

    # Empty ignored_extensions falls back to DEFAULT_IGNORED_EXTENSIONS just like standalone
    sf_empty = ScanFilter(base_dir=str(ws), ignored_extensions=())
    zero_tmp = ws / "archive.zip"
    zero_tmp.write_bytes(b"")
    (ws / "archive.zip.tmp").write_text("tmp", encoding="utf-8")
    assert sf_empty.has_active_companion_file(str(zero_tmp)) is True
    assert has_active_companion_file(zero_tmp, ignored_extensions=()) is True


def test_scan_filter_bypasses_snapshot_when_patched_and_on_windows(
    tmp_path: Path,
) -> None:
    """Patched has_open_write_handle bypasses snapshot; Windows falls back to direct probe."""
    ws = tmp_path / "bypass"
    ws.mkdir()
    target = ws / "sample.bin"
    target.write_text("hello", encoding="utf-8")

    sf = ScanFilter(base_dir=str(ws))
    with (
        patch(
            "smart_autosorter.core.resilient_file_ops.snapshot_open_write_handles",
            side_effect=AssertionError("snapshot must not be called when patched"),
        ),
        patch(
            "smart_autosorter.core.resilient_file_ops.has_open_write_handle",
            return_value=True,
        ) as mock_probe,
    ):
        assert sf.has_open_write_handle(str(target), base_dir=str(ws)) is True
        mock_probe.assert_called_once_with(os.path.abspath(str(target)))

    sf.refresh_active_write_snapshots()
    with (
        patch("smart_autosorter.core.resilient_file_ops.sys.platform", "win32"),
        patch(
            "smart_autosorter.core.resilient_file_ops._has_open_write_handle_windows",
            return_value=True,
        ) as mock_win,
    ):
        assert sf.has_open_write_handle(str(target), base_dir=str(ws)) is True
        mock_win.assert_called_once()
