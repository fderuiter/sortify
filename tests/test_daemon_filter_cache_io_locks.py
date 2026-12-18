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


@pytest.mark.cross_platform
@pytest.mark.anyio
async def test_handle_drop_rpc_200_files_off_loop_low_lag_and_reuses_filter(
    tmp_path: Path,
):
    """200-file drop RPC validates off the event loop concurrently and builds <=2 ScanFilters."""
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
    validate_started = threading.Event()
    allow_validate_finish = threading.Event()
    orig_validate = daemon._validate_drop_batch

    def _recording_validate(*args, **kwargs):
        validate_thread_ids.append(threading.get_ident())
        validate_started.set()
        assert allow_validate_finish.wait(timeout=5.0), (
            "Event loop did not progress concurrently while _validate_drop_batch ran"
        )
        return orig_validate(*args, **kwargs)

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
        rpc_task = asyncio.create_task(
            server._handle_drop_rpc({"paths": paths, "dry_run": True})
        )
        concurrent_ticks = 0
        try:
            deadline = time.monotonic() + 5.0
            while not validate_started.is_set():
                assert time.monotonic() < deadline, (
                    "_validate_drop_batch did not start in worker thread"
                )
                await asyncio.sleep(0)
            # While worker thread is blocked inside _validate_drop_batch, the event loop
            # must remain unblocked and execute concurrent coroutine turns cleanly.
            for _ in range(5):
                assert not rpc_task.done()
                concurrent_ticks += 1
                await asyncio.sleep(0)
        finally:
            allow_validate_finish.set()
        res = await rpc_task

    assert res["status"] == "success"
    assert len(res["validated_paths"]) == 200
    assert len(validate_thread_ids) == 1
    assert validate_thread_ids[0] != loop_thread_id
    assert concurrent_ticks == 5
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


@pytest.mark.cross_platform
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
        norm_shared = os.path.normcase(os.path.abspath(str(shared)))
        assert norm_shared in daemon._active_path_locks
        shared_lock = daemon._active_path_locks[norm_shared]
        second_waiting = asyncio.Event()
        orig_acquire = shared_lock.acquire

        async def _signal_second_waiting() -> bool:
            second_waiting.set()
            return await orig_acquire()

        with mock.patch.object(
            shared_lock, "acquire", side_effect=_signal_second_waiting
        ):
            task2 = asyncio.create_task(daemon._process_single_event(ev2))
            await asyncio.wait_for(second_waiting.wait(), timeout=5.0)
        # Lock must still exist while task1 holds it and task2 waits on it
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


@pytest.mark.anyio
async def test_slow_settings_reload_does_not_block_telemetry_on_event_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Slow settings disk I/O during reload must not hold self._lock or block IPC telemetry."""
    ws = tmp_path / "workspace"
    ws.mkdir()
    settings = _make_settings(tmp_path)
    settings._save()
    daemon = ContinuousWatchdogDaemon(settings, str(ws))
    daemon.state = DaemonState.RUNNING

    entered_load = threading.Event()
    release_load = threading.Event()
    orig_load = AppSettings.load

    def _slow_load(self: AppSettings) -> None:
        entered_load.set()
        assert release_load.wait(timeout=5.0), "Timed out waiting to release slow load"
        orig_load(self)

    monkeypatch.setattr(AppSettings, "load", _slow_load)

    reload_task = asyncio.create_task(
        asyncio.to_thread(daemon._reload_settings_if_needed)
    )
    assert await asyncio.to_thread(entered_load.wait, 5.0)

    # Telemetry methods acquire self._lock on the event loop; they must return immediately
    # while settings.load() is still blocked in the worker thread.
    t0 = time.perf_counter()
    status = daemon.get_status_telemetry()
    health = daemon.get_health_telemetry()
    metrics = daemon.get_metrics_telemetry()
    elapsed = time.perf_counter() - t0

    release_load.set()
    await reload_task

    assert elapsed < 0.5
    assert status["is_running"] is True
    assert health["status"] == "ok"
    assert metrics["queue_depth"] == 0
    assert daemon._scan_filter_cache is None


@pytest.mark.anyio
async def test_concurrent_settings_reloads_coalesce_and_keep_telemetry_responsive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Four concurrent worker reloads coalesce to one disk load while keeping telemetry unblocked."""
    ws = tmp_path / "workspace"
    ws.mkdir()
    settings = _make_settings(tmp_path)
    settings._save()
    daemon = ContinuousWatchdogDaemon(settings, str(ws))
    daemon.state = DaemonState.RUNNING

    # Prime initial stat cache
    daemon._reload_settings_if_needed()

    # Mutate settings on disk with a new DEDUP_WINDOW so stat changes
    updated = AppSettings(filepath=str(tmp_path / "settings.json"))
    updated.DEDUP_WINDOW = 1.25
    updated._save()
    # Ensure mtime_ns advances even on coarse filesystems
    settings_path = tmp_path / "settings.json"
    st = settings_path.stat()
    os.utime(settings_path, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))

    entered_load = threading.Event()
    release_load = threading.Event()
    load_calls = 0
    orig_load = AppSettings.load

    def _gated_load(self: AppSettings) -> None:
        nonlocal load_calls
        load_calls += 1
        entered_load.set()
        assert release_load.wait(timeout=5.0)
        orig_load(self)

    monkeypatch.setattr(AppSettings, "load", _gated_load)

    worker_tasks = [
        asyncio.create_task(asyncio.to_thread(daemon._reload_settings_if_needed))
        for _ in range(4)
    ]
    assert await asyncio.to_thread(entered_load.wait, 5.0)

    t0 = time.perf_counter()
    status = daemon.get_status_telemetry()
    health = daemon.get_health_telemetry()
    metrics = daemon.get_metrics_telemetry()
    elapsed = time.perf_counter() - t0

    release_load.set()
    await asyncio.gather(*worker_tasks)

    assert elapsed < 0.5
    assert status["is_running"] is True
    assert health["status"] == "ok"
    assert metrics["queue_depth"] == 0
    assert load_calls == 1
    assert daemon.dedup_window == pytest.approx(1.25)


@pytest.mark.anyio
async def test_slow_spawn_sorting_process_does_not_block_telemetry_and_clears_flag_on_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Slow proc.start() must not hold self._lock, queues concurrent runs, and clears _spawn_in_progress on error."""
    ws = tmp_path / "workspace"
    ws.mkdir()
    settings = _make_settings(tmp_path)
    daemon = ContinuousWatchdogDaemon(settings, str(ws))
    daemon.state = DaemonState.RUNNING

    entered_start = threading.Event()
    release_start = threading.Event()
    finish_proc = threading.Event()
    spawn_count = 0

    class _FakeProc:
        def __init__(self) -> None:
            self.exitcode: int | None = None
            self.closed = False
            self._alive = False

        def start(self) -> None:
            nonlocal spawn_count
            spawn_count += 1
            entered_start.set()
            assert release_start.wait(timeout=5.0)
            self._alive = True

        def is_alive(self) -> bool:
            return self._alive and not self.closed

        def join(self, timeout: float | None = None) -> None:
            finish_proc.wait(timeout=timeout if timeout is not None else 5.0)
            self._alive = False
            self.exitcode = 0

        def terminate(self) -> None:
            self._alive = False
            self.exitcode = -15
            finish_proc.set()

        def kill(self) -> None:
            self._alive = False
            self.exitcode = -9
            finish_proc.set()

        def close(self) -> None:
            self.closed = True

    class _FakeContext:
        def Event(self) -> threading.Event:
            return threading.Event()

        def Process(self, *args, **kwargs) -> _FakeProc:
            return _FakeProc()

    monkeypatch.setattr(
        "app.core.daemon.multiprocessing.get_context", lambda _mode: _FakeContext()
    )

    spawn_task = asyncio.create_task(
        asyncio.to_thread(daemon._schedule_run, threading.Event())
    )
    assert await asyncio.to_thread(entered_start.wait, 5.0)
    assert daemon._spawn_in_progress is True

    # Event-loop telemetry must stay responsive while proc.start() is blocked
    t0 = time.perf_counter()
    status = daemon.get_status_telemetry()
    health = daemon.get_health_telemetry()
    metrics = daemon.get_metrics_telemetry()
    elapsed = time.perf_counter() - t0

    # A second _schedule_run while spawn is in progress must coalesce into _rerun_pending
    daemon._schedule_run(threading.Event())
    assert daemon._rerun_pending is True

    release_start.set()
    await spawn_task
    assert daemon._spawn_in_progress is False
    assert spawn_count == 1
    assert elapsed < 0.5
    assert status["is_running"] is True
    assert health["status"] == "ok"
    assert metrics["queue_depth"] == 0

    # Let the fake monitor finish cleanly
    daemon._rerun_pending = False
    finish_proc.set()
    deadline = time.monotonic() + 5.0
    while daemon._sorting_process is not None and time.monotonic() < deadline:
        await asyncio.sleep(0.01)
    assert daemon._sorting_process is None

    # Verify _spawn_in_progress is always cleared if proc.start() raises
    class _FailingProc(_FakeProc):
        def start(self) -> None:
            raise OSError("simulated spawn failure")

    class _FailingContext(_FakeContext):
        def Process(self, *args, **kwargs) -> _FailingProc:
            return _FailingProc()

    monkeypatch.setattr(
        "app.core.daemon.multiprocessing.get_context", lambda _mode: _FailingContext()
    )
    with pytest.raises(OSError, match="simulated spawn failure"):
        daemon._spawn_sorting_process()
    assert daemon._spawn_in_progress is False
    assert daemon._sorting_process is None


def test_concurrent_stop_during_spawn_terminates_joins_and_closes_process(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Concurrent stop() during proc.start() records _stopped_proc_ids and cleans up proc outside self._lock."""
    ws = tmp_path / "workspace"
    ws.mkdir()
    settings = _make_settings(tmp_path)
    daemon = ContinuousWatchdogDaemon(settings, str(ws))
    daemon.state = DaemonState.RUNNING

    entered_start = threading.Event()
    release_start = threading.Event()
    created_events: list[threading.Event] = []
    lock_free_during_cleanup: dict[str, bool] = {}

    def _is_daemon_lock_free() -> bool:
        result = [False]

        def _probe() -> None:
            acquired = daemon._lock.acquire(blocking=False)
            if acquired:
                daemon._lock.release()
                result[0] = True

        t = threading.Thread(target=_probe)
        t.start()
        t.join(timeout=2.0)
        return result[0]

    class _FakeProc:
        def __init__(self) -> None:
            self.alive = False
            self.terminated = False
            self.joined = False
            self.closed = False
            self.exitcode: int | None = None

        def start(self) -> None:
            entered_start.set()
            assert release_start.wait(timeout=5.0)
            self.alive = True

        def is_alive(self) -> bool:
            return self.alive and not self.closed

        def terminate(self) -> None:
            lock_free_during_cleanup["terminate"] = _is_daemon_lock_free()
            self.terminated = True
            self.alive = False
            self.exitcode = -15

        def join(self, timeout: float | None = None) -> None:
            lock_free_during_cleanup["join"] = _is_daemon_lock_free()
            self.joined = True

        def kill(self) -> None:
            self.alive = False
            self.exitcode = -9

        def close(self) -> None:
            lock_free_during_cleanup["close"] = _is_daemon_lock_free()
            self.closed = True

    created_procs: list[_FakeProc] = []

    class _FakeContext:
        def Event(self) -> threading.Event:
            ev = threading.Event()
            created_events.append(ev)
            return ev

        def Process(self, *args, **kwargs) -> _FakeProc:
            p = _FakeProc()
            created_procs.append(p)
            return p

    monkeypatch.setattr(
        "app.core.daemon.multiprocessing.get_context", lambda _mode: _FakeContext()
    )

    spawn_thread = threading.Thread(target=daemon._spawn_sorting_process)
    spawn_thread.start()
    assert entered_start.wait(timeout=5.0)

    # stop() must complete promptly without waiting on proc.start()
    t0 = time.perf_counter()
    daemon.stop()
    stop_elapsed = time.perf_counter() - t0
    assert stop_elapsed < 1.0
    assert daemon.state == DaemonState.STOPPED

    release_start.set()
    spawn_thread.join(timeout=5.0)
    assert not spawn_thread.is_alive()

    assert len(created_procs) == 1
    fake_proc = created_procs[0]
    assert id(fake_proc) in daemon._stopped_proc_ids
    assert id(fake_proc) in daemon._closed_proc_ids
    assert fake_proc.terminated is True
    assert fake_proc.joined is True
    assert fake_proc.closed is True
    assert created_events[0].is_set() is True
    assert daemon._sorting_process is None
    assert daemon._proc_cancel_event is None
    assert daemon._spawn_in_progress is False
    assert lock_free_during_cleanup == {
        "terminate": True,
        "join": True,
        "close": True,
    }


def test_stop_closes_app_session_outside_daemon_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """stop() must detach _app_session under self._lock and call session.close() outside self._lock."""
    ws = tmp_path / "workspace"
    ws.mkdir()
    settings = _make_settings(tmp_path)
    daemon = ContinuousWatchdogDaemon(settings, str(ws))
    daemon.state = DaemonState.RUNNING

    entered_close = threading.Event()
    release_close = threading.Event()

    class _SlowSession:
        def __init__(self) -> None:
            self.closed = False

        def close(self) -> None:
            entered_close.set()
            assert release_close.wait(timeout=5.0)
            self.closed = True

    session = _SlowSession()
    monkeypatch.setattr(daemon, "_app_session", session)

    stop_thread = threading.Thread(target=daemon.stop)
    stop_thread.start()
    assert entered_close.wait(timeout=5.0)

    # Telemetry methods acquire self._lock and must not block while session.close() runs
    t0 = time.perf_counter()
    status = daemon.get_status_telemetry()
    health = daemon.get_health_telemetry()
    metrics = daemon.get_metrics_telemetry()
    elapsed = time.perf_counter() - t0

    release_close.set()
    stop_thread.join(timeout=5.0)
    assert not stop_thread.is_alive()

    assert elapsed < 0.5
    assert status["is_running"] is False
    assert health["status"] == "ok"
    assert metrics["queue_depth"] == 0
    assert session.closed is True
    assert daemon._app_session is None
