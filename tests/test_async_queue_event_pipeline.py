"""Unit and integration tests for the queue-based in-memory event pipeline with async triage workers."""

import asyncio
import os
import time
from unittest import mock

import pytest
from watchdog.events import FileCreatedEvent

from app.core.daemon import (
    ContinuousWatchdogDaemon,
    DaemonFolderHandler,
    DaemonState,
    FileChangeEvent,
)


class DummySettings:
    """Mock configuration settings for testing event pipeline."""

    def __init__(self):
        self.LOG_FILE = "test.log"
        self.CONFLICT_POLICY = "rename"
        self.MAX_FOLDERS = 10
        self.STOP_WORDS = set()
        self.DEBOUNCE_DELAY = 0.1
        self.MAX_DEBOUNCE_DELAY = 1.0
        self.MAX_QUEUE_CAPACITY = 10
        self.DEDUP_WINDOW = 0.2
        self.MAX_WORKERS = 2
        self.RECONCILIATION_INTERVAL = 0.5
        self.IGNORED_EXTENSIONS = [".crdownload", ".tmp"]

    def load(self):
        pass


def test_file_change_event_structure():
    """Verify FileChangeEvent contains event_type, file_path, timestamp, and optional dest_path."""
    t0 = time.time()
    event = FileChangeEvent(event_type="created", file_path="/tmp/test.txt")

    assert event.event_type == "created"
    assert event.file_path == "/tmp/test.txt"
    assert event.timestamp >= t0
    assert event.dest_path is None

    moved_event = FileChangeEvent(
        event_type="moved",
        file_path="/tmp/test.txt",
        dest_path="/tmp/dest.txt",
    )
    assert moved_event.dest_path == "/tmp/dest.txt"


def test_watchdog_handler_publishes_to_queue(tmp_path):
    """Verify Watchdog event handlers publish FileChangeEvent directly to asynchronous PriorityQueue."""
    settings = DummySettings()
    daemon = ContinuousWatchdogDaemon(settings, str(tmp_path))
    daemon.state = DaemonState.RUNNING

    loop = asyncio.new_event_loop()
    daemon._event_loop = loop
    daemon._event_queue = asyncio.PriorityQueue(maxsize=10)

    handler = DaemonFolderHandler(daemon)
    test_file = tmp_path / "stream_doc.pdf"
    test_file.write_text("stream content")

    event = FileCreatedEvent(str(test_file))
    handler.on_any_event(event)

    assert daemon._event_queue.qsize() == 1
    raw_item = daemon._event_queue.get_nowait()
    enqueued = raw_item[2] if isinstance(raw_item, tuple) else raw_item
    assert isinstance(enqueued, FileChangeEvent)
    assert enqueued.file_path == str(test_file)
    assert enqueued.event_type == "created"

    loop.close()


def test_event_pipeline_deduplication(tmp_path):
    """Verify deduplication discards redundant intermediate events for active or recent paths."""
    settings = DummySettings()
    settings.DEDUP_WINDOW = 0.5
    daemon = ContinuousWatchdogDaemon(settings, str(tmp_path))
    daemon.state = DaemonState.RUNNING

    daemon._event_queue = asyncio.PriorityQueue(maxsize=10)

    file1 = str(tmp_path / "burst_file.txt")
    e1 = FileChangeEvent(event_type="created", file_path=file1)
    e2 = FileChangeEvent(event_type="modified", file_path=file1)

    res1 = daemon.enqueue_event(e1)
    assert res1 is True
    assert daemon._event_queue.qsize() == 1

    res2 = daemon.enqueue_event(e2)
    assert res2 is False
    assert daemon._event_queue.qsize() == 1


def test_event_pipeline_max_queue_capacity(tmp_path):
    """Verify in-memory queue enforces maximum capacity to prevent unbounded memory growth."""
    settings = DummySettings()
    settings.MAX_QUEUE_CAPACITY = 3
    settings.DEDUP_WINDOW = 0.0

    daemon = ContinuousWatchdogDaemon(settings, str(tmp_path))
    daemon.state = DaemonState.RUNNING
    daemon._event_queue = asyncio.PriorityQueue(maxsize=3)

    for i in range(3):
        ev = FileChangeEvent(
            event_type="created", file_path=str(tmp_path / f"file_{i}.txt")
        )
        assert daemon.enqueue_event(ev) is True

    assert daemon._event_queue.full() is True

    overflow_ev = FileChangeEvent(
        event_type="created", file_path=str(tmp_path / "overflow.txt")
    )
    assert daemon.enqueue_event(overflow_ev) is False
    assert daemon._event_queue.qsize() == 3


@pytest.mark.anyio
async def test_per_path_locks_prevent_concurrent_collisions(tmp_path):
    """Verify worker tasks synchronize path locks so independent files run concurrently while same path is locked."""
    settings = DummySettings()
    daemon = ContinuousWatchdogDaemon(settings, str(tmp_path))
    daemon.state = DaemonState.RUNNING

    path_a = str(tmp_path / "a.txt")
    path_b = str(tmp_path / "b.txt")

    lock_a1 = daemon._get_path_lock(os.path.normcase(path_a))
    lock_a2 = daemon._get_path_lock(os.path.normcase(path_a))
    lock_b = daemon._get_path_lock(os.path.normcase(path_b))

    assert lock_a1 is lock_a2
    assert lock_a1 is not lock_b


@pytest.mark.anyio
async def test_targeted_triage_without_whole_directory_scans(tmp_path, session_db):
    """Verify async worker tasks consume queued events and execute targeted triage without full-directory scans."""
    file_a = tmp_path / "target_a.pdf"
    file_a.write_text("target pdf content")

    settings = DummySettings()
    daemon = ContinuousWatchdogDaemon(settings, str(tmp_path))
    daemon.state = DaemonState.RUNNING

    mock_session = mock.MagicMock()
    mock_session.db = session_db
    mock_session.generate_sorting_plan.side_effect = [
        {"target_a.pdf": "sorted/target_a.pdf"},
        {},
    ]
    mock_session.execute_moves.return_value = {"moved": 1}

    daemon._get_or_create_session = mock.MagicMock(return_value=mock_session)

    with (
        mock.patch("app.core.daemon.get_files_recursively") as mock_scan,
        mock.patch("app.core.metadata.MetadataPass.run", return_value=[]) as mock_meta,
    ):
        event = FileChangeEvent(event_type="created", file_path=str(file_a))
        await daemon._process_single_event(event)

        # Whole directory scanner MUST NOT have been invoked by targeted worker triage!
        mock_scan.assert_not_called()
        mock_meta.assert_called_once()
        meta_args = mock_meta.call_args[0]
        # MetadataPass should be called specifically for ["target_a.pdf"]
        assert meta_args[1] == ["target_a.pdf"]


@pytest.mark.anyio
async def test_background_reconciliation_audit(tmp_path):
    """Verify periodic background reconciliation audit enqueues untracked files during idle period."""
    untracked_file = tmp_path / "untracked.pdf"
    untracked_file.write_text("untracked document content")

    settings = DummySettings()
    settings.RECONCILIATION_INTERVAL = 0.1
    daemon = ContinuousWatchdogDaemon(settings, str(tmp_path))
    daemon.state = DaemonState.RUNNING
    daemon._event_queue = asyncio.PriorityQueue(maxsize=10)

    # Execute reconciliation audit
    await daemon._run_reconciliation_audit()

    assert daemon._event_queue.qsize() == 1
    raw_item = daemon._event_queue.get_nowait()
    enqueued = raw_item[2] if isinstance(raw_item, tuple) else raw_item
    assert enqueued.event_type == "reconciliation"
    assert os.path.basename(enqueued.file_path) == "untracked.pdf"


@pytest.mark.anyio
async def test_reconciliation_audit_does_not_stall_event_loop_and_preserves_priority(
    tmp_path,
):
    """Regression test: _run_reconciliation_audit keeps 10 ms heartbeat stall under 100 ms,
    reuses a single ScanFilter per pass, and matches sync enqueue_event priority keys."""
    from app.config import AppSettings
    from app.core.jev_classifier import JevClassifierEngine
    from app.core.scanner import ScanFilter

    ws = tmp_path / "workspace"
    ws.mkdir()
    templates = [
        ("invoice_{i}.csv", "Invoice ID,Amount\n{i},$500.00\n"),
        ("contract_{i}.txt", "Master Services Agreement legal contract clause {i}\n"),
        ("system_{i}.log", "INFO kernel daemon heartbeat {i}\n"),
        ("memo_{i}.txt", "General note number {i}\n"),
    ]
    file_count = 120
    for i in range(file_count):
        name_tpl, body_tpl = templates[i % len(templates)]
        (ws / name_tpl.format(i=i)).write_text(body_tpl.format(i=i), encoding="utf-8")

    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    settings.MAX_QUEUE_CAPACITY = file_count + 20
    settings.DEDUP_WINDOW = 0.0

    ref_engine = JevClassifierEngine(db_path=str(tmp_path / "ref_jev.db"))
    ref_daemon = ContinuousWatchdogDaemon(settings, str(ws))
    ref_daemon.state = DaemonState.RUNNING
    ref_daemon._event_queue = asyncio.PriorityQueue(maxsize=file_count + 20)
    with mock.patch.object(ref_daemon, "_load_jev_classifier", return_value=ref_engine):
        for p in sorted(ws.iterdir()):
            assert (
                ref_daemon.enqueue_event(FileChangeEvent("reconciliation", str(p)))
                is True
            )

    expected_priorities: dict[str, tuple[tuple[int, float] | None, int, float]] = {}
    while not ref_daemon._event_queue.empty():
        _prio, _seq, ev = ref_daemon._event_queue.get_nowait()
        expected_priorities[os.path.basename(ev.file_path)] = (
            ev.priority_key,
            ev.archival_priority,
            ev.archival_priority_score,
        )

    audit_engine = JevClassifierEngine(db_path=str(tmp_path / "audit_jev.db"))
    daemon = ContinuousWatchdogDaemon(settings, str(ws))
    daemon.state = DaemonState.RUNNING
    daemon._event_queue = asyncio.PriorityQueue(maxsize=file_count + 20)

    max_stall_ms = 0.0
    stop_heartbeat = False

    async def _heartbeat() -> None:
        nonlocal max_stall_ms
        interval = 0.010
        while not stop_heartbeat:
            t0 = time.perf_counter()
            await asyncio.sleep(interval)
            lag_ms = max(0.0, (time.perf_counter() - t0 - interval) * 1000.0)
            if lag_ms > max_stall_ms:
                max_stall_ms = lag_ms

    heartbeat_task = asyncio.create_task(_heartbeat())
    try:
        with (
            mock.patch.object(
                daemon, "_load_jev_classifier", return_value=audit_engine
            ),
            mock.patch.object(
                ScanFilter, "from_settings", wraps=ScanFilter.from_settings
            ) as mock_from_settings,
        ):
            await daemon._run_reconciliation_audit()
    finally:
        stop_heartbeat = True
        await heartbeat_task

    assert max_stall_ms < 100.0, (
        f"Event loop stalled for {max_stall_ms:.2f} ms during reconciliation audit (limit: 100 ms)"
    )
    assert mock_from_settings.call_count == 1
    assert daemon._event_queue.qsize() == file_count

    actual_priorities: dict[str, tuple[tuple[int, float] | None, int, float]] = {}
    while not daemon._event_queue.empty():
        _prio, _seq, ev = daemon._event_queue.get_nowait()
        actual_priorities[os.path.basename(ev.file_path)] = (
            ev.priority_key,
            ev.archival_priority,
            ev.archival_priority_score,
        )

    assert actual_priorities == expected_priorities


@pytest.mark.anyio
async def test_reconciliation_audit_cancellation_aborts_within_one_chunk(tmp_path):
    """Cancelling cancel_token mid-audit stops chunk processing within one chunk interval."""
    import threading
    from types import SimpleNamespace

    from app.config import AppSettings

    ws = tmp_path / "cancel_ws"
    ws.mkdir()
    total_files = 80
    for i in range(total_files):
        (ws / f"doc_{i:03d}.txt").write_text(f"doc content {i}", encoding="utf-8")

    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    settings.MAX_QUEUE_CAPACITY = 200
    settings.DEDUP_WINDOW = 0.0

    daemon = ContinuousWatchdogDaemon(settings, str(ws))
    daemon.state = DaemonState.RUNNING
    daemon._event_queue = asyncio.PriorityQueue(maxsize=200)

    cancel_token = threading.Event()
    classified_count = 0

    class _CancellingJev:
        def classify(self, _file_path: str):
            nonlocal classified_count
            classified_count += 1
            if classified_count == 5:
                cancel_token.set()
            return SimpleNamespace(archival_priority=2, archival_priority_score=0.75)

    with mock.patch.object(
        daemon, "_load_jev_classifier", return_value=_CancellingJev()
    ):
        await daemon._run_reconciliation_audit(cancel_token=cancel_token)

    assert classified_count <= daemon.RECONCILIATION_CHUNK_SIZE
    assert daemon._event_queue.qsize() == 0


@pytest.mark.anyio
async def test_enqueue_event_async_offloads_to_worker_thread_and_preserves_guards(
    tmp_path,
):
    """_enqueue_event_async runs ignore check and JEV classification off the event loop thread."""
    import threading
    from types import SimpleNamespace

    from app.config import AppSettings

    loop_thread_id = threading.get_ident()
    classify_threads: list[int] = []

    class _RecordingJev:
        def classify(self, _file_path: str):
            classify_threads.append(threading.get_ident())
            return SimpleNamespace(archival_priority=1, archival_priority_score=0.9)

    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    settings.MAX_QUEUE_CAPACITY = 1
    settings.DEDUP_WINDOW = 5.0

    daemon = ContinuousWatchdogDaemon(settings, str(tmp_path))
    daemon.state = DaemonState.RUNNING
    daemon._event_queue = asyncio.PriorityQueue(maxsize=1)

    f1 = tmp_path / "invoice_1.csv"
    f2 = tmp_path / "invoice_2.csv"
    f1.write_text("Invoice 1", encoding="utf-8")
    f2.write_text("Invoice 2", encoding="utf-8")

    with mock.patch.object(
        daemon, "_load_jev_classifier", return_value=_RecordingJev()
    ):
        ev1 = FileChangeEvent(event_type="created", file_path=str(f1))
        assert await daemon._enqueue_event_async(ev1) is True
        assert ev1.priority_key == (1, -0.9)
        assert classify_threads and classify_threads[0] != loop_thread_id

        # Duplicate within dedup window is skipped
        ev1_dup = FileChangeEvent(event_type="modified", file_path=str(f1))
        assert await daemon._enqueue_event_async(ev1_dup) is False

        # Distinct file when queue is full is dropped and logged
        ev2 = FileChangeEvent(event_type="created", file_path=str(f2))
        assert await daemon._enqueue_event_async(ev2) is False

    outcomes = [e["outcome"] for e in daemon.get_recent_events()["events"]]
    assert outcomes == ["dropped", "skipped"]


@pytest.mark.anyio
async def test_enqueue_unarchived_children_async(tmp_path):
    """_enqueue_unarchived_children asynchronously enqueues valid extracted children."""
    from types import SimpleNamespace

    from app.config import AppSettings

    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    daemon = ContinuousWatchdogDaemon(settings, str(tmp_path))
    daemon.state = DaemonState.RUNNING
    daemon._event_queue = asyncio.PriorityQueue(maxsize=10)

    child_ok = tmp_path / "extracted_invoice.txt"
    child_ok.write_text("Invoice body", encoding="utf-8")
    child_ignored = tmp_path / "partial.tmp"
    child_ignored.write_text("tmp", encoding="utf-8")
    child_missing = tmp_path / "missing.txt"

    outcome = SimpleNamespace(
        summary={
            "unarchived_children": [
                str(child_ok),
                str(child_ignored),
                str(child_missing),
            ]
        }
    )

    count = await daemon._enqueue_unarchived_children(outcome, "archive.zip")
    assert count == 1
    assert daemon._event_queue.qsize() == 1
    _prio, _seq, queued_event = daemon._event_queue.get_nowait()
    assert queued_event.file_path == str(child_ok)


@pytest.mark.anyio
async def test_schedule_quiescence_requeue_cancels_pending_tasks_on_stop(tmp_path):
    """stop() cancels pending deferred requeue tasks cleanly with no orphan tasks."""
    from app.config import AppSettings

    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    settings.DEBOUNCE_DELAY = 0.05
    daemon = ContinuousWatchdogDaemon(settings, str(tmp_path))
    daemon.state = DaemonState.RUNNING
    daemon._event_queue = asyncio.PriorityQueue(maxsize=10)

    target = tmp_path / "active_file.txt"
    target.write_text("still writing", encoding="utf-8")

    started = asyncio.Event()
    release = asyncio.Event()

    async def _slow_enqueue(_event: FileChangeEvent, **_kwargs: object) -> bool:
        started.set()
        await release.wait()
        return True

    with mock.patch.object(daemon, "_enqueue_event_async", side_effect=_slow_enqueue):
        assert daemon._schedule_quiescence_requeue(str(target)) is True
        await asyncio.wait_for(started.wait(), timeout=2.0)
        assert len(daemon._deferred_requeue_tasks) == 1
        tracked_task = next(iter(daemon._deferred_requeue_tasks))

        daemon.stop()
        await asyncio.sleep(0)

    assert tracked_task.cancelled() or tracked_task.done()
    assert len(daemon._deferred_requeue_tasks) == 0


@pytest.mark.anyio
async def test_observer_on_any_event_offloads_jev_classification_and_preserves_priority(
    tmp_path,
):
    """DaemonFolderHandler.on_any_event returns immediately on observer thread and preserves JEV priority."""
    import threading
    from types import SimpleNamespace

    from app.config import AppSettings

    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    settings.DEDUP_WINDOW = 0.0
    settings.MAX_QUEUE_CAPACITY = 16
    daemon = ContinuousWatchdogDaemon(settings, str(tmp_path))
    daemon.state = DaemonState.RUNNING
    loop = asyncio.get_running_loop()
    loop_thread_id = threading.get_ident()
    daemon._event_loop = loop
    daemon._event_queue = asyncio.PriorityQueue(maxsize=16)

    low_file = tmp_path / "notes.txt"
    high_file = tmp_path / "urgent_invoice.pdf"
    low_file.write_text("general notes", encoding="utf-8")
    high_file.write_text("urgent invoice", encoding="utf-8")

    classify_started = threading.Event()
    release_classify = threading.Event()
    classify_threads: list[int] = []

    class _BlockingJev:
        def classify(self, path: str) -> SimpleNamespace:
            classify_threads.append(threading.get_ident())
            classify_started.set()
            assert release_classify.wait(timeout=5.0)
            if os.path.basename(path) == "urgent_invoice.pdf":
                return SimpleNamespace(
                    archival_priority=1, archival_priority_score=0.95
                )
            return SimpleNamespace(archival_priority=5, archival_priority_score=0.2)

    handler = DaemonFolderHandler(daemon)
    observer_thread_ids: list[int] = []
    observer_done = threading.Event()
    observer_release = threading.Event()

    def _observer_emit() -> None:
        observer_thread_ids.append(threading.get_ident())
        handler.on_any_event(FileCreatedEvent(str(low_file)))
        handler.on_any_event(FileCreatedEvent(str(high_file)))
        observer_done.set()
        observer_release.wait(timeout=5.0)

    with mock.patch.object(daemon, "_load_jev_classifier", return_value=_BlockingJev()):
        observer_thread = threading.Thread(target=_observer_emit)
        observer_thread.start()
        try:
            # Observer thread returns immediately even while classification is blocked
            assert await asyncio.to_thread(observer_done.wait, 2.0)

            # Let event loop spawn tasks and enter blocked JEV classification
            deadline = time.monotonic() + 2.0
            while not classify_started.is_set() and time.monotonic() < deadline:
                await asyncio.sleep(0.01)
            assert classify_started.is_set()

            release_classify.set()
            deadline = time.monotonic() + 5.0
            while (
                daemon._event_queue.qsize() < 2 or daemon._observer_enqueue_tasks
            ) and time.monotonic() < deadline:
                await asyncio.sleep(0.01)
        finally:
            observer_release.set()
            await asyncio.to_thread(observer_thread.join, 2.0)

    assert daemon._event_queue.qsize() == 2
    assert len(daemon._observer_enqueue_tasks) == 0
    assert len(daemon._in_flight_enqueue_paths) == 0
    assert len(classify_threads) == 2
    assert observer_thread_ids[0] not in classify_threads
    assert loop_thread_id not in classify_threads

    prio1, _seq1, first_event = daemon._event_queue.get_nowait()
    prio2, _seq2, second_event = daemon._event_queue.get_nowait()
    assert first_event.file_path == str(high_file)
    assert prio1 == (1, -0.95)
    assert second_event.file_path == str(low_file)
    assert prio2 == (5, -0.2)


@pytest.mark.anyio
async def test_observer_on_any_event_deduplicates_in_flight_paths(tmp_path):
    """Duplicate observer events for an in-flight path do not spawn redundant classifications."""
    from app.config import AppSettings

    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    settings.DEDUP_WINDOW = 0.0
    settings.MAX_QUEUE_CAPACITY = 16
    daemon = ContinuousWatchdogDaemon(settings, str(tmp_path))
    daemon.state = DaemonState.RUNNING
    daemon._event_loop = asyncio.get_running_loop()
    daemon._event_queue = asyncio.PriorityQueue(maxsize=16)

    target = tmp_path / "burst_same.txt"
    target.write_text("payload", encoding="utf-8")

    started = asyncio.Event()
    release = asyncio.Event()
    enqueue_calls: list[str] = []
    real_enqueue_async = daemon._enqueue_event_async

    async def _gated_enqueue(
        event: FileChangeEvent, *, skip_ignore_check: bool = False
    ) -> bool:
        enqueue_calls.append(event.file_path)
        started.set()
        await release.wait()
        return await real_enqueue_async(event, skip_ignore_check=skip_ignore_check)

    handler = DaemonFolderHandler(daemon)
    with (
        mock.patch.object(daemon, "_enqueue_event_async", side_effect=_gated_enqueue),
        mock.patch.object(daemon, "_load_jev_classifier", return_value=None),
    ):
        handler.on_any_event(FileCreatedEvent(str(target)))
        handler.on_any_event(FileCreatedEvent(str(target)))
        handler.on_any_event(FileCreatedEvent(str(target)))

        await asyncio.wait_for(started.wait(), timeout=2.0)
        assert len(daemon._observer_enqueue_tasks) == 1
        assert len(daemon._in_flight_enqueue_paths) == 1

        release.set()
        deadline = time.monotonic() + 2.0
        while daemon._observer_enqueue_tasks and time.monotonic() < deadline:
            await asyncio.sleep(0.01)

    assert len(enqueue_calls) == 1
    assert daemon._event_queue.qsize() == 1
    assert len(daemon._in_flight_enqueue_paths) == 0
    outcomes = [e["outcome"] for e in daemon.get_recent_events()["events"]]
    assert outcomes.count("skipped") == 2


@pytest.mark.anyio
async def test_observer_on_any_event_enforces_overflow_capacity_cap(tmp_path):
    """Pending observer enqueue tasks are capped at max_queue_capacity and overflow is dropped."""
    from app.config import AppSettings

    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    settings.DEDUP_WINDOW = 0.0
    settings.MAX_QUEUE_CAPACITY = 2
    daemon = ContinuousWatchdogDaemon(settings, str(tmp_path))
    daemon.state = DaemonState.RUNNING
    daemon._event_loop = asyncio.get_running_loop()
    daemon._event_queue = asyncio.PriorityQueue(maxsize=2)

    files = []
    for idx in range(5):
        fp = tmp_path / f"burst_{idx}.txt"
        fp.write_text(f"payload {idx}", encoding="utf-8")
        files.append(fp)

    release = asyncio.Event()
    started_count = 0
    both_started = asyncio.Event()
    real_enqueue_async = daemon._enqueue_event_async

    async def _gated_enqueue(
        event: FileChangeEvent, *, skip_ignore_check: bool = False
    ) -> bool:
        nonlocal started_count
        started_count += 1
        if started_count >= 2:
            both_started.set()
        await release.wait()
        return await real_enqueue_async(event, skip_ignore_check=skip_ignore_check)

    handler = DaemonFolderHandler(daemon)
    with (
        mock.patch.object(daemon, "_enqueue_event_async", side_effect=_gated_enqueue),
        mock.patch.object(daemon, "_load_jev_classifier", return_value=None),
    ):
        for fp in files:
            handler.on_any_event(FileCreatedEvent(str(fp)))

        await asyncio.wait_for(both_started.wait(), timeout=2.0)
        assert len(daemon._observer_enqueue_tasks) == 2
        assert len(daemon._in_flight_enqueue_paths) == 2

        release.set()
        deadline = time.monotonic() + 2.0
        while daemon._observer_enqueue_tasks and time.monotonic() < deadline:
            await asyncio.sleep(0.01)

    assert started_count == 2
    assert daemon._event_queue.qsize() == 2
    assert len(daemon._in_flight_enqueue_paths) == 0
    outcomes = [e["outcome"] for e in daemon.get_recent_events()["events"]]
    assert outcomes.count("dropped") == 3


def test_observer_on_any_event_falls_back_synchronously_without_running_loop(tmp_path):
    """When _event_loop is None or not running, on_any_event falls back synchronously to enqueue_event."""
    from types import SimpleNamespace

    from app.config import AppSettings

    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    settings.DEDUP_WINDOW = 0.0
    daemon = ContinuousWatchdogDaemon(settings, str(tmp_path))
    daemon.state = DaemonState.RUNNING
    daemon._event_queue = asyncio.PriorityQueue(maxsize=10)

    f1 = tmp_path / "sync_none.txt"
    f2 = tmp_path / "sync_stopped.txt"
    f1.write_text("one", encoding="utf-8")
    f2.write_text("two", encoding="utf-8")

    fake_jev = mock.MagicMock()
    fake_jev.classify.return_value = SimpleNamespace(
        archival_priority=2, archival_priority_score=0.75
    )

    handler = DaemonFolderHandler(daemon)
    with mock.patch.object(daemon, "_load_jev_classifier", return_value=fake_jev):
        # Case 1: _event_loop is None
        daemon._event_loop = None
        handler.on_any_event(FileCreatedEvent(str(f1)))
        assert daemon._event_queue.qsize() == 1

        # Case 2: _event_loop exists but is not running
        stopped_loop = asyncio.new_event_loop()
        try:
            daemon._event_loop = stopped_loop
            handler.on_any_event(FileCreatedEvent(str(f2)))
            assert daemon._event_queue.qsize() == 2
        finally:
            stopped_loop.close()

    prio1, _seq1, ev1 = daemon._event_queue.get_nowait()
    prio2, _seq2, ev2 = daemon._event_queue.get_nowait()
    assert prio1 == (2, -0.75)
    assert prio2 == (2, -0.75)
    assert {ev1.file_path, ev2.file_path} == {str(f1), str(f2)}


def test_observer_enqueue_tasks_cancelled_on_stop_and_closed_loop_suppressed(
    tmp_path,
):
    """stop() cancels pending observer enqueue tasks and concurrent loop close suppresses RuntimeError."""
    import threading

    from app.config import AppSettings

    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    daemon = ContinuousWatchdogDaemon(settings, str(tmp_path))
    daemon.state = DaemonState.RUNNING

    bg_loop = asyncio.new_event_loop()
    loop_ready = threading.Event()
    started = threading.Event()

    def _run_bg_loop() -> None:
        asyncio.set_event_loop(bg_loop)
        daemon._event_loop = bg_loop
        daemon._event_queue = asyncio.PriorityQueue(maxsize=10)
        bg_loop.call_soon(loop_ready.set)
        try:
            bg_loop.run_forever()
        finally:
            pending = [t for t in asyncio.all_tasks(bg_loop) if not t.done()]
            for t in pending:
                t.cancel()
            if pending:
                bg_loop.run_until_complete(
                    asyncio.gather(*pending, return_exceptions=True)
                )
            bg_loop.close()

    bg_thread = threading.Thread(target=_run_bg_loop, daemon=True)
    bg_thread.start()
    assert loop_ready.wait(timeout=2.0)

    target = tmp_path / "cancel_me.txt"
    target.write_text("pending", encoding="utf-8")

    async def _slow_enqueue(_event: FileChangeEvent, **_kwargs: object) -> bool:
        started.set()
        await asyncio.sleep(30.0)
        return True

    handler = DaemonFolderHandler(daemon)
    try:
        with mock.patch.object(
            daemon, "_enqueue_event_async", side_effect=_slow_enqueue
        ):
            handler.on_any_event(FileCreatedEvent(str(target)))
            assert started.wait(timeout=2.0)
            with daemon._lock:
                assert len(daemon._observer_enqueue_tasks) == 1
                assert len(daemon._in_flight_enqueue_paths) == 1
                tracked_task = next(iter(daemon._observer_enqueue_tasks))

            daemon.stop()
    finally:
        if bg_loop.is_running():
            bg_loop.call_soon_threadsafe(bg_loop.stop)
        bg_thread.join(timeout=3.0)

    assert tracked_task.cancelled() or tracked_task.done()
    assert len(daemon._observer_enqueue_tasks) == 0
    assert len(daemon._in_flight_enqueue_paths) == 0

    # Concurrent loop close during call_soon_threadsafe suppresses RuntimeError cleanly
    daemon.state = DaemonState.RUNNING
    closing_loop = mock.MagicMock()
    closing_loop.is_closed.return_value = False
    closing_loop.is_running.return_value = True
    closing_loop.call_soon_threadsafe.side_effect = RuntimeError("Event loop is closed")
    daemon._event_loop = closing_loop

    assert (
        daemon._schedule_observer_enqueue(
            FileChangeEvent(event_type="created", file_path=str(target))
        )
        is False
    )
    assert len(daemon._in_flight_enqueue_paths) == 0
