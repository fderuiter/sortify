"""Tests for offloaded lazy AppSession and JEV classifier initialization in ContinuousWatchdogDaemon."""

from __future__ import annotations

import asyncio
import threading
import time
from pathlib import Path
from typing import Any
from unittest import mock

import pytest

from app.config import AppSettings
from app.core.daemon import (
    ContinuousWatchdogDaemon,
    DaemonState,
    FileChangeEvent,
)


def _make_settings(tmp_path: Path) -> AppSettings:
    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    settings.DEBOUNCE_DELAY = 0.01
    settings.DEDUP_WINDOW = 0.0
    settings.MAX_QUEUE_CAPACITY = 1000
    return settings


class _FakeSession:
    def __init__(self, *, on_close: Any = None) -> None:
        self.db = mock.MagicMock()
        self.closed = False
        self.close_count = 0
        self._on_close = on_close

    def close(self) -> None:
        if self._on_close is not None:
            self._on_close()
        self.closed = True
        self.close_count += 1


def test_get_or_create_session_releases_daemon_lock_during_construction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """_get_or_create_session must not hold self._lock while AppSession is constructing."""
    ws = tmp_path / "workspace"
    ws.mkdir()
    sample = ws / "incoming.txt"
    sample.write_text("hello", encoding="utf-8")

    settings = _make_settings(tmp_path)
    daemon = ContinuousWatchdogDaemon(settings, str(ws))
    daemon.state = DaemonState.RUNNING

    entered_init = threading.Event()
    release_init = threading.Event()
    created_session = _FakeSession()

    def _blocking_app_session(*_args: Any, **_kwargs: Any) -> _FakeSession:
        entered_init.set()
        assert release_init.wait(timeout=5.0)
        return created_session

    monkeypatch.setattr("app.core.daemon.AppSession", _blocking_app_session)

    result_holder: list[Any] = []
    err_holder: list[BaseException] = []

    def _init_worker() -> None:
        try:
            result_holder.append(daemon._get_or_create_session())
        except BaseException as exc:  # pragma: no cover - assertion path
            err_holder.append(exc)

    worker = threading.Thread(target=_init_worker)
    worker.start()
    try:
        assert entered_init.wait(timeout=5.0)

        t0 = time.perf_counter()
        status = daemon.get_status_telemetry()
        daemon.enqueue_event(
            FileChangeEvent(
                event_type="created",
                file_path=str(sample),
                timestamp=time.time(),
            )
        )
        daemon.pause()
        paused_status = daemon.get_status_telemetry()
        daemon.resume()
        resumed_status = daemon.get_status_telemetry()
        elapsed = time.perf_counter() - t0

        assert elapsed < 0.5
        assert status["is_running"] is True
        assert paused_status["is_paused"] is True
        assert resumed_status["is_paused"] is False
    finally:
        release_init.set()
        worker.join(timeout=5.0)
        daemon.stop()

    assert not err_holder
    assert result_holder == [created_session]
    assert created_session.close_count == 1


@pytest.mark.anyio
async def test_concurrent_cold_triage_constructs_app_session_exactly_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Multiple concurrent workers entering _triage_file_path on a cold daemon construct AppSession once."""
    ws = tmp_path / "workspace"
    ws.mkdir()
    files = []
    for idx in range(3):
        p = ws / f"doc_{idx}.txt"
        p.write_text(f"payload {idx}", encoding="utf-8")
        files.append(p)

    settings = _make_settings(tmp_path)
    daemon = ContinuousWatchdogDaemon(settings, str(ws))
    daemon.state = DaemonState.RUNNING

    init_calls = 0
    init_calls_lock = threading.Lock()
    created_session = _FakeSession()
    seen_db_ids: list[int] = []

    def _slow_app_session(*_args: Any, **_kwargs: Any) -> _FakeSession:
        nonlocal init_calls
        with init_calls_lock:
            init_calls += 1
        time.sleep(0.05)
        return created_session

    class _RecordingInterceptor:
        def __init__(self, *, db: Any, **_kwargs: Any) -> None:
            seen_db_ids.append(id(db))

        def stage_incoming_file(self, **_kwargs: Any) -> dict[str, Any]:
            return {"job_id": "job-1", "staged_filepath": None}

        def process_quarantine_job(self, _job_id: str) -> None:
            return None

    monkeypatch.setattr("app.core.daemon.AppSession", _slow_app_session)
    monkeypatch.setattr(
        "app.core.daemon.QuarantineInterceptorService", _RecordingInterceptor
    )
    monkeypatch.setattr(daemon, "_reload_settings_if_needed", lambda: None)
    monkeypatch.setattr(daemon, "_is_file_actively_written", lambda _p: False)
    monkeypatch.setattr(daemon, "_load_jev_classifier", lambda: None)
    monkeypatch.setattr(daemon, "_load_sensitivity_evaluator", lambda: None)

    try:
        await asyncio.gather(*(daemon._triage_file_path(str(p)) for p in files))
        assert init_calls == 1
        assert daemon._app_session is created_session
        assert len(seen_db_ids) == 3
        assert set(seen_db_ids) == {id(created_session.db)}

        # Warm fast-path: once _app_session is populated, _triage_file_path must not call _get_or_create_session
        get_or_create_spy = mock.MagicMock(
            side_effect=AssertionError(
                "warm path should not call _get_or_create_session"
            )
        )
        monkeypatch.setattr(daemon, "_get_or_create_session", get_or_create_spy)
        await daemon._triage_file_path(str(files[0]))
        assert get_or_create_spy.call_count == 0
    finally:
        daemon.stop()


def test_concurrent_threads_get_or_create_session_constructs_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Concurrent threads calling _get_or_create_session() invoke AppSession(...) once and share it."""
    ws = tmp_path / "workspace"
    ws.mkdir()
    settings = _make_settings(tmp_path)
    daemon = ContinuousWatchdogDaemon(settings, str(ws))
    daemon.state = DaemonState.RUNNING

    init_calls = 0
    init_calls_lock = threading.Lock()
    created_session = _FakeSession()
    barrier = threading.Barrier(4)

    def _slow_app_session(*_args: Any, **_kwargs: Any) -> _FakeSession:
        nonlocal init_calls
        with init_calls_lock:
            init_calls += 1
        time.sleep(0.05)
        return created_session

    monkeypatch.setattr("app.core.daemon.AppSession", _slow_app_session)

    results: list[Any] = []
    results_lock = threading.Lock()

    def _worker() -> None:
        barrier.wait(timeout=5.0)
        sess = daemon._get_or_create_session()
        with results_lock:
            results.append(sess)

    threads = [threading.Thread(target=_worker) for _ in range(4)]
    for t in threads:
        t.start()
    try:
        for t in threads:
            t.join(timeout=5.0)
    finally:
        daemon.stop()

    assert init_calls == 1
    assert len(results) == 4
    assert all(s is created_session for s in results)


@pytest.mark.anyio
async def test_stop_during_in_flight_session_init_closes_and_clears_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Calling stop() while AppSession is constructing closes the session outside self._lock and leaves _app_session None."""
    ws = tmp_path / "workspace"
    ws.mkdir()
    sample = ws / "race.txt"
    sample.write_text("race payload", encoding="utf-8")

    settings = _make_settings(tmp_path)
    daemon = ContinuousWatchdogDaemon(settings, str(ws))
    daemon.state = DaemonState.RUNNING

    entered_init = threading.Event()
    release_init = threading.Event()
    close_lock_free = threading.Event()

    def _on_close() -> None:
        # Verify self._lock is not held while closing the discarded session
        probe_acquired = threading.Event()

        def _probe() -> None:
            with daemon._lock:
                probe_acquired.set()

        t = threading.Thread(target=_probe)
        t.start()
        t.join(timeout=2.0)
        if probe_acquired.is_set():
            close_lock_free.set()

    created_session = _FakeSession(on_close=_on_close)

    def _blocking_app_session(*_args: Any, **_kwargs: Any) -> _FakeSession:
        entered_init.set()
        assert release_init.wait(timeout=5.0)
        return created_session

    monkeypatch.setattr("app.core.daemon.AppSession", _blocking_app_session)

    triage_task = asyncio.create_task(daemon._triage_file_path(str(sample)))
    assert await asyncio.to_thread(entered_init.wait, 5.0)

    stop_thread = threading.Thread(target=daemon.stop)
    stop_thread.start()

    # Wait until stop() has transitioned the daemon to STOPPED before releasing construction
    deadline = time.perf_counter() + 5.0
    while time.perf_counter() < deadline:
        if not daemon.is_running:
            break
        await asyncio.sleep(0.005)
    assert not daemon.is_running

    release_init.set()
    await asyncio.to_thread(stop_thread.join, 5.0)
    assert not stop_thread.is_alive()

    # _triage_file_path must exit cleanly without propagating an unhandled error
    await triage_task

    assert created_session.closed is True
    assert created_session.close_count == 1
    assert close_lock_free.is_set()
    assert daemon._app_session is None


@pytest.mark.anyio
async def test_triage_file_path_does_not_block_event_loop_during_slow_session_init(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """_triage_file_path must offload cold _get_or_create_session off the asyncio event loop."""
    ws = tmp_path / "workspace"
    ws.mkdir()
    sample = ws / "slow_session.txt"
    sample.write_text("data", encoding="utf-8")

    settings = _make_settings(tmp_path)
    daemon = ContinuousWatchdogDaemon(settings, str(ws))
    daemon.state = DaemonState.RUNNING

    block_seconds = 0.20
    created_session = _FakeSession()

    def _slow_get_or_create() -> _FakeSession:
        time.sleep(block_seconds)
        monkeypatch.setattr(daemon, "_app_session", created_session)
        return created_session

    class _NoopInterceptor:
        def __init__(self, **_kwargs: Any) -> None:
            pass

        def stage_incoming_file(self, **_kwargs: Any) -> dict[str, Any]:
            return {"job_id": "job-noop", "staged_filepath": None}

        def process_quarantine_job(self, _job_id: str) -> None:
            return None

    monkeypatch.setattr(daemon, "_get_or_create_session", _slow_get_or_create)
    monkeypatch.setattr(
        "app.core.daemon.QuarantineInterceptorService", _NoopInterceptor
    )
    monkeypatch.setattr(daemon, "_reload_settings_if_needed", lambda: None)
    monkeypatch.setattr(daemon, "_is_file_actively_written", lambda _p: False)
    monkeypatch.setattr(daemon, "_load_jev_classifier", lambda: None)
    monkeypatch.setattr(daemon, "_load_sensitivity_evaluator", lambda: None)

    ticks = 0
    max_gap = 0.0
    stop_heartbeat = asyncio.Event()

    async def _heartbeat() -> None:
        nonlocal ticks, max_gap
        last = time.perf_counter()
        while not stop_heartbeat.is_set():
            await asyncio.sleep(0.01)
            now = time.perf_counter()
            max_gap = max(max_gap, now - last)
            last = now
            ticks += 1

    hb_task = asyncio.create_task(_heartbeat())
    try:
        await daemon._triage_file_path(str(sample))
    finally:
        stop_heartbeat.set()
        await hb_task
        daemon.stop()

    assert ticks >= 5, f"Event loop was blocked during session init (ticks={ticks})"
    assert max_gap < block_seconds * 0.75, (
        f"Event loop stalled for {max_gap:.3f}s during {block_seconds:.2f}s session init"
    )


@pytest.mark.anyio
async def test_triage_file_path_does_not_block_event_loop_during_slow_jev_load(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """_triage_file_path must offload both Phase 0 and Phase 1.5 _load_jev_classifier calls off the event loop."""
    ws = tmp_path / "workspace"
    ws.mkdir()
    sample = ws / "slow_jev.txt"
    sample.write_text("invoice data", encoding="utf-8")

    settings = _make_settings(tmp_path)
    daemon = ContinuousWatchdogDaemon(settings, str(ws))
    daemon.state = DaemonState.RUNNING
    monkeypatch.setattr(daemon, "_app_session", _FakeSession())

    block_seconds = 0.15
    jev_load_calls = 0

    class _FakeJevEngine:
        def classify(self, _path: str) -> None:
            return None

    def _slow_load_jev() -> Any:
        nonlocal jev_load_calls
        jev_load_calls += 1
        time.sleep(block_seconds)
        # First call (Phase 0) returns None so Phase 1.5 fallback also exercises _load_jev_classifier
        if jev_load_calls == 1:
            return None
        return _FakeJevEngine()

    class _ReleasedInterceptor:
        def __init__(self, **_kwargs: Any) -> None:
            pass

        def stage_incoming_file(self, **_kwargs: Any) -> dict[str, Any]:
            return {"job_id": "job-rel", "staged_filepath": None}

        def process_quarantine_job(self, _job_id: str) -> dict[str, Any]:
            return {
                "job_id": "job-rel",
                "status": "RELEASED",
                "policy_action": "allow",
                "audit_log": [],
            }

    monkeypatch.setattr(
        "app.core.daemon.QuarantineInterceptorService", _ReleasedInterceptor
    )
    monkeypatch.setattr(daemon, "_reload_settings_if_needed", lambda: None)
    monkeypatch.setattr(daemon, "_is_file_actively_written", lambda _p: False)
    monkeypatch.setattr(daemon, "_load_jev_classifier", _slow_load_jev)
    monkeypatch.setattr(daemon, "_load_sensitivity_evaluator", lambda: None)
    monkeypatch.setattr(
        daemon, "_run_triage_phase", lambda *_args, **_kwargs: (None, None)
    )

    ticks = 0
    max_gap = 0.0
    stop_heartbeat = asyncio.Event()

    async def _heartbeat() -> None:
        nonlocal ticks, max_gap
        last = time.perf_counter()
        while not stop_heartbeat.is_set():
            await asyncio.sleep(0.01)
            now = time.perf_counter()
            max_gap = max(max_gap, now - last)
            last = now
            ticks += 1

    hb_task = asyncio.create_task(_heartbeat())
    try:
        await daemon._triage_file_path(str(sample))
    finally:
        stop_heartbeat.set()
        await hb_task
        daemon.stop()

    assert jev_load_calls == 2
    assert ticks >= 8, f"Event loop was blocked during JEV init (ticks={ticks})"
    assert max_gap < block_seconds * 0.75, (
        f"Event loop stalled for {max_gap:.3f}s during {block_seconds:.2f}s JEV init"
    )


def test_daemon_start_preserves_lazy_session_initialization(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """start() must not construct AppSession when no file events arrive."""
    ws = tmp_path / "workspace"
    ws.mkdir()
    settings = _make_settings(tmp_path)
    daemon = ContinuousWatchdogDaemon(settings, str(ws))

    session_spy = mock.MagicMock(
        side_effect=AssertionError("AppSession should not be created during start()")
    )
    monkeypatch.setattr("app.core.daemon.AppSession", session_spy)

    try:
        daemon.start()
        time.sleep(0.05)
        assert daemon._app_session is None
        assert session_spy.call_count == 0
    finally:
        daemon.stop()
