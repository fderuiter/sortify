"""Regression tests for cached daemon ScanFilter, off-loop I/O offloading, and path-lock eviction."""

import asyncio
import concurrent.futures
import os
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest

from app.config import AppSettings
from app.core.daemon import (
    ContinuousWatchdogDaemon,
    DaemonFolderHandler,
    DaemonState,
    FileChangeEvent,
)
from app.core.ipc import DaemonIPCServer
from app.core.scanner import ScanFilter


def _make_settings(tmp_path: Path) -> AppSettings:
    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    settings.DEBOUNCE_DELAY = 0.01
    settings.DEDUP_WINDOW = 0.0
    settings.MAX_QUEUE_CAPACITY = 1000
    return settings


@pytest.mark.anyio
async def test_single_created_file_event_builds_scan_filter_at_most_once(
    tmp_path: Path,
):
    """A single created-file event across on_any_event -> enqueue_event -> _process_single_event -> _triage_file_path builds ScanFilter at most once."""
    ws = tmp_path / "workspace"
    ws.mkdir()
    sample = ws / "report.txt"
    sample.write_text("quarterly report", encoding="utf-8")

    settings = _make_settings(tmp_path)
    daemon = ContinuousWatchdogDaemon(settings, str(ws))
    daemon.state = DaemonState.RUNNING
    daemon._event_queue = asyncio.PriorityQueue(maxsize=32)

    handler = DaemonFolderHandler(daemon)
    fs_event = SimpleNamespace(
        is_directory=False,
        event_type="created",
        src_path=str(sample),
        dest_path=None,
    )

    mock_session = mock.MagicMock()
    mock_session.db = mock.MagicMock()

    with (
        mock.patch.object(
            ScanFilter, "from_settings", wraps=ScanFilter.from_settings
        ) as mock_from_settings,
        mock.patch.object(daemon, "_get_or_create_session", return_value=mock_session),
        mock.patch.object(daemon, "_reload_settings_if_needed"),
        mock.patch.object(daemon, "_is_file_actively_written", return_value=False),
        mock.patch.object(daemon, "_load_jev_classifier", return_value=None),
        mock.patch(
            "app.core.daemon.QuarantineInterceptorService"
        ) as mock_interceptor_cls,
        mock.patch.object(
            daemon,
            "_run_triage_phase",
            return_value=(
                {"report.txt": "Docs/report.txt"},
                mock.MagicMock(summary={}),
            ),
        ),
    ):
        mock_interceptor = mock_interceptor_cls.return_value
        mock_interceptor.stage_incoming_file.return_value = {
            "job_id": "job-1",
            "staged_filepath": None,
            "document_cached": False,
        }
        mock_interceptor._process_phase0_job.return_value = {
            "job_id": "job-1",
            "status": "RELEASED",
        }

        # Stage 1 & 2: on_any_event -> enqueue_event
        handler.on_any_event(fs_event)
        assert daemon._event_queue.qsize() == 1

        _prio, _seq, queued_event = daemon._event_queue.get_nowait()

        # Stage 3 & 4: _process_single_event -> _triage_file_path
        await daemon._process_single_event(queued_event)

        assert mock_from_settings.call_count <= 1


def test_should_ignore_path_200_files_reuses_cached_filter_and_matches_throughput(
    tmp_path: Path,
):
    """200 files with a 20-rule .sortifyignore builds ScanFilter once and runs near reused-filter speed."""
    ws = tmp_path / "workspace"
    ws.mkdir()

    rules = [f"*.rule{i}" for i in range(1, 21)]
    (ws / ".sortifyignore").write_text("\n".join(rules) + "\n", encoding="utf-8")

    file_paths: list[str] = []
    for i in range(200):
        ext = f".rule{(i % 20) + 1}" if i % 4 == 0 else ".txt"
        fp = ws / f"item_{i:03d}{ext}"
        fp.write_text("payload", encoding="utf-8")
        file_paths.append(str(fp))

    settings = _make_settings(tmp_path)
    daemon = ContinuousWatchdogDaemon(settings, str(ws))

    # Warm up OS page cache and verify exact decision parity with explicit reused ScanFilter
    explicit_sf = ScanFilter.from_settings(settings, base_dir=str(ws))
    expected = [
        daemon._should_ignore_path_with_filter(p, scan_filter=explicit_sf)
        for p in file_paths
    ]

    with mock.patch.object(
        ScanFilter, "from_settings", wraps=ScanFilter.from_settings
    ) as mock_from_settings:
        t0 = time.perf_counter()
        actual = [daemon.should_ignore_path(p) for p in file_paths]
        cached_elapsed = time.perf_counter() - t0

        assert mock_from_settings.call_count == 1
        assert actual == expected

    # Measure reused-filter baseline with a freshly built explicit filter
    baseline_sf = ScanFilter.from_settings(settings, base_dir=str(ws))
    t1 = time.perf_counter()
    for p in file_paths:
        daemon._should_ignore_path_with_filter(p, scan_filter=baseline_sf)
    reused_elapsed = time.perf_counter() - t1

    # Cached should_ignore_path should be comparable to explicit reused-filter throughput
    assert cached_elapsed <= max(reused_elapsed * 2.0, reused_elapsed + 0.05)


@pytest.mark.anyio
async def test_handle_drop_rpc_200_files_off_loop_low_lag_and_reuses_filter(
    tmp_path: Path,
):
    """200-file drop RPC validates off the event loop with <20 ms heartbeat lag and <=2 ScanFilter builds."""
    ws = tmp_path / "workspace"
    ws.mkdir()
    (ws / ".sortifyignore").write_text(
        "\n".join(f"*.skip{i}" for i in range(20)) + "\n", encoding="utf-8"
    )
    paths: list[str] = []
    for i in range(200):
        fp = ws / f"drop_{i:03d}.txt"
        fp.write_text(f"file {i}", encoding="utf-8")
        paths.append(str(fp))

    settings = _make_settings(tmp_path)
    daemon = ContinuousWatchdogDaemon(settings, str(ws))
    server = DaemonIPCServer(daemon)

    loop_thread_id = threading.get_ident()
    validate_thread_ids: list[int] = []
    orig_validate = daemon._validate_drop_batch

    def _recording_validate(*args, **kwargs):
        validate_thread_ids.append(threading.get_ident())
        return orig_validate(*args, **kwargs)

    max_lag_ms = 0.0
    stop_hb = False

    async def _heartbeat() -> None:
        nonlocal max_lag_ms
        interval = 0.005
        while not stop_hb:
            t0 = time.perf_counter()
            await asyncio.sleep(interval)
            lag_ms = max(0.0, (time.perf_counter() - t0 - interval) * 1000.0)
            if lag_ms > max_lag_ms:
                max_lag_ms = lag_ms

    hb_task = asyncio.create_task(_heartbeat())
    try:
        with (
            mock.patch.object(
                daemon, "_validate_drop_batch", side_effect=_recording_validate
            ),
            mock.patch.object(
                daemon,
                "_execute_dropped_items",
                return_value={"status": "success", "processed_count": 200},
            ),
            mock.patch.object(
                ScanFilter, "from_settings", wraps=ScanFilter.from_settings
            ) as mock_from_settings,
        ):
            res = await server._handle_drop_rpc({"paths": paths, "dry_run": True})
    finally:
        stop_hb = True
        await hb_task

    assert res["status"] == "success"
    assert len(res["validated_paths"]) == 200
    assert len(validate_thread_ids) == 1
    assert validate_thread_ids[0] != loop_thread_id
    assert max_lag_ms < 20.0, f"Event-loop heartbeat lagged {max_lag_ms:.2f} ms"
    assert mock_from_settings.call_count <= 2


@pytest.mark.anyio
async def test_handle_drop_rpc_preserves_duck_typed_daemon_and_value_error(
    tmp_path: Path,
):
    """_handle_drop_rpc offloads validation for duck-typed mocks and propagates ValueError."""
    valid_file = tmp_path / "ok.txt"
    valid_file.write_text("hello", encoding="utf-8")

    class DuckDaemon:
        base_dir = str(tmp_path)
        settings = None

        def process_dropped_items(self, paths, dry_run=False, dest_dir=None):
            return {"status": "success", "processed_count": len(paths)}

    server = DaemonIPCServer(DuckDaemon())
    res = await server._handle_drop_rpc({"paths": [str(valid_file)], "dry_run": True})
    assert res["status"] == "success"
    assert res["validated_paths"] == [str(valid_file.resolve())]

    with pytest.raises(ValueError, match="Path validation failed"):
        await server._handle_drop_rpc({"paths": [str(tmp_path / "missing.txt")]})


def test_validate_drop_batch_respects_monkeypatched_should_ignore_path(tmp_path: Path):
    """Monkeypatching daemon.should_ignore_path is respected by _validate_drop_batch."""
    ws = tmp_path / "workspace"
    ws.mkdir()
    keep = ws / "keep.txt"
    skip = ws / "skip_me.txt"
    keep.write_text("a", encoding="utf-8")
    skip.write_text("b", encoding="utf-8")

    settings = _make_settings(tmp_path)
    daemon = ContinuousWatchdogDaemon(settings, str(ws))
    calls: list[str] = []

    def _custom_ignore(path: str) -> bool:
        calls.append(path)
        return os.path.basename(path) == "skip_me.txt"

    daemon.should_ignore_path = _custom_ignore  # type: ignore[method-assign]
    validated, _dest, _errors, _coord, _err_resp = daemon._validate_drop_batch(
        [str(keep), str(skip)], caller_mode="daemon"
    )
    assert validated == [str(keep.resolve())]
    assert len(calls) == 2


@pytest.mark.anyio
async def test_triage_file_path_runs_blocking_io_off_event_loop_thread(tmp_path: Path):
    """should_ignore_path, _reload_settings_if_needed, and resilient_remove run off the asyncio event-loop thread."""
    ws = tmp_path / "workspace"
    ws.mkdir()
    sample = ws / "quarantine_me.txt"
    sample.write_text("sensitive payload", encoding="utf-8")

    settings = _make_settings(tmp_path)
    daemon = ContinuousWatchdogDaemon(settings, str(ws))
    daemon.state = DaemonState.RUNNING

    loop_thread_id = threading.get_ident()
    recorded_threads: dict[str, list[int]] = {
        "should_ignore_path": [],
        "_reload_settings_if_needed": [],
        "resilient_remove": [],
    }

    orig_ignore = daemon.should_ignore_path
    orig_reload = daemon._reload_settings_if_needed

    def _wrapped_ignore(path: str) -> bool:
        recorded_threads["should_ignore_path"].append(threading.get_ident())
        return orig_ignore(path)

    def _wrapped_reload() -> None:
        recorded_threads["_reload_settings_if_needed"].append(threading.get_ident())
        orig_reload()

    def _wrapped_remove(path: str, *args, **kwargs) -> bool:
        recorded_threads["resilient_remove"].append(threading.get_ident())
        if os.path.exists(path):
            os.remove(path)
        return True

    mock_session = mock.MagicMock()
    mock_session.db = mock.MagicMock()

    with (
        mock.patch.object(daemon, "should_ignore_path", side_effect=_wrapped_ignore),
        mock.patch.object(
            daemon, "_reload_settings_if_needed", side_effect=_wrapped_reload
        ),
        mock.patch("app.core.daemon.resilient_remove", side_effect=_wrapped_remove),
        mock.patch.object(daemon, "_get_or_create_session", return_value=mock_session),
        mock.patch.object(daemon, "_is_file_actively_written", return_value=False),
        mock.patch.object(daemon, "_load_jev_classifier", return_value=None),
        mock.patch(
            "app.core.daemon.QuarantineInterceptorService"
        ) as mock_interceptor_cls,
    ):
        mock_interceptor = mock_interceptor_cls.return_value
        mock_interceptor.stage_incoming_file.return_value = {
            "job_id": "job-q1",
            "staged_filepath": None,
            "document_cached": False,
        }
        mock_interceptor._process_phase0_job.return_value = {
            "job_id": "job-q1",
            "status": "QUARANTINED",
        }

        await daemon._triage_file_path(str(sample))

    for name, tids in recorded_threads.items():
        assert tids, f"Expected {name} to be called"
        assert all(tid != loop_thread_id for tid in tids), (
            f"{name} executed on the asyncio event-loop thread ({loop_thread_id})"
        )
    assert not sample.exists()


@pytest.mark.anyio
async def test_active_path_locks_evict_after_500_files_and_serialize_same_path(
    tmp_path: Path,
):
    """500 distinct files leave 0 entries in _active_path_locks, while concurrent events for one path serialize."""
    ws = tmp_path / "workspace"
    ws.mkdir()

    settings = _make_settings(tmp_path)
    daemon = ContinuousWatchdogDaemon(settings, str(ws))
    daemon.state = DaemonState.RUNNING

    files: list[Path] = []
    for i in range(500):
        fp = ws / f"doc_{i:03d}.txt"
        fp.write_text("x", encoding="utf-8")
        files.append(fp)

    with (
        mock.patch.object(
            daemon, "_wait_for_file_quiescence", return_value=(True, True)
        ),
        mock.patch.object(daemon, "_is_file_actively_written", return_value=False),
        mock.patch.object(daemon, "_triage_file_path", new_callable=mock.AsyncMock),
    ):
        for fp in files:
            await daemon._process_single_event(
                FileChangeEvent(event_type="created", file_path=str(fp))
            )

    assert len(daemon._active_path_locks) == 0
    assert len(daemon._active_path_lock_refs) == 0

    # Concurrent events for the exact same path must serialize cleanly without premature eviction
    shared = ws / "shared.txt"
    shared.write_text("shared", encoding="utf-8")
    in_flight = 0
    max_in_flight = 0
    first_entered = asyncio.Event()
    release_first = asyncio.Event()

    async def _serialized_triage(_abs_path: str, cancel_token=None) -> None:
        nonlocal in_flight, max_in_flight
        in_flight += 1
        max_in_flight = max(max_in_flight, in_flight)
        if not first_entered.is_set():
            first_entered.set()
            await release_first.wait()
        else:
            await asyncio.sleep(0.01)
        in_flight -= 1

    with (
        mock.patch.object(
            daemon, "_wait_for_file_quiescence", return_value=(True, True)
        ),
        mock.patch.object(daemon, "_is_file_actively_written", return_value=False),
        mock.patch.object(daemon, "_triage_file_path", side_effect=_serialized_triage),
    ):
        ev1 = FileChangeEvent(event_type="created", file_path=str(shared))
        ev2 = FileChangeEvent(event_type="modified", file_path=str(shared))
        task1 = asyncio.create_task(daemon._process_single_event(ev1))
        await first_entered.wait()
        task2 = asyncio.create_task(daemon._process_single_event(ev2))
        await asyncio.sleep(0.02)
        # Lock must still exist while task1 holds it and task2 waits on it
        norm_shared = os.path.normcase(os.path.abspath(str(shared)))
        assert norm_shared in daemon._active_path_locks
        assert daemon._active_path_lock_refs.get(norm_shared, 0) >= 2
        release_first.set()
        await asyncio.gather(task1, task2)

    assert max_in_flight == 1
    assert len(daemon._active_path_locks) == 0
    assert len(daemon._active_path_lock_refs) == 0


def test_sortifyignore_edit_and_settings_reload_invalidate_cached_scan_filter(
    tmp_path: Path,
):
    """Editing .sortifyignore or reloading settings invalidates the cached ScanFilter immediately."""
    ws = tmp_path / "workspace"
    ws.mkdir()
    target = ws / "secret.custom"
    target.write_text("data", encoding="utf-8")

    settings = _make_settings(tmp_path)
    settings._save()
    daemon = ContinuousWatchdogDaemon(settings, str(ws))
    handler = DaemonFolderHandler(daemon)

    # Initial check caches ScanFilter: secret.custom is NOT ignored
    assert daemon.should_ignore_path(str(target)) is False
    first_filter = daemon._scan_filter_cache
    assert first_filter is not None

    # Edit .sortifyignore and notify handler -> cache must be invalidated
    ignore_file = ws / ".sortifyignore"
    ignore_file.write_text("*.custom\n", encoding="utf-8")
    handler.on_any_event(
        SimpleNamespace(
            is_directory=False,
            event_type="modified",
            src_path=str(ignore_file),
            dest_path=None,
        )
    )
    assert daemon._scan_filter_cache is None
    assert daemon.should_ignore_path(str(target)) is True

    # Remove .sortifyignore rule, then test settings reload invalidation
    ignore_file.unlink()
    daemon._invalidate_scan_filter_cache()
    assert daemon.should_ignore_path(str(target)) is False

    # Mutate settings on disk (add .custom to IGNORED_EXTENSIONS) and call _reload_settings
    reloaded_settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    reloaded_settings.IGNORED_EXTENSIONS = list(
        reloaded_settings.IGNORED_EXTENSIONS
    ) + [".custom"]
    reloaded_settings._save()

    daemon._reload_settings()
    assert daemon._scan_filter_cache is None
    assert daemon.should_ignore_path(str(target)) is True


def test_scan_filter_concurrent_cache_lookups_are_thread_safe(tmp_path: Path):
    """Concurrent ScanFilter checks across multiple threads never race on internal caches."""
    ws = tmp_path / "workspace"
    ws.mkdir()
    (ws / ".sortifyignore").write_text("*.ignored\n", encoding="utf-8")
    sub = ws / "nested"
    sub.mkdir()
    files = []
    for i in range(40):
        fp = sub / f"f_{i}.{'ignored' if i % 2 == 0 else 'txt'}"
        fp.write_text("content", encoding="utf-8")
        files.append(str(fp))

    sf = ScanFilter(base_dir=str(ws))

    def _worker(idx: int) -> list[str | None]:
        return [sf.check_path(p, base_dir=str(ws)) for p in files]

    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(_worker, range(12)))

    expected = results[0]
    assert all(res == expected for res in results)
