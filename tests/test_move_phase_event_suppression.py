"""Unit tests for Scoped Move Phase Event Suppression in ContinuousWatchdogDaemon."""

import asyncio
import threading
import time
from unittest import mock

from watchdog.events import FileModifiedEvent

from smart_autosorter.core.daemon import (
    ContinuousWatchdogDaemon,
    DaemonFolderHandler,
    DaemonState,
)
from smart_autosorter.core.db_conn import clear_connection_cache


class DummySettings:
    def __init__(self):
        self.LOG_FILE = "test.log"
        self.CONFLICT_POLICY = "rename"
        self.MAX_FOLDERS = 10
        self.STOP_WORDS = set()
        self.DEBOUNCE_DELAY = 0.1
        self.MAX_DEBOUNCE_DELAY = 1.0

    def load(self):
        self.loaded_ok = True


def test_move_phase_flag_initial_and_scoped_toggle(tmp_path):
    settings = DummySettings()
    daemon = ContinuousWatchdogDaemon(settings, str(tmp_path))

    try:
        # Initial state must be False
        assert daemon.is_moving is False

        # Within scoped move phase, state must be True
        with daemon.scoped_move_phase():
            assert daemon.is_moving is True

        # After exiting move phase, state must return to False
        assert daemon.is_moving is False
    finally:
        daemon.stop()
        clear_connection_cache(only_current_and_inactive=False)


def test_event_suppression_during_active_move_phase(tmp_path):
    settings = DummySettings()
    daemon = ContinuousWatchdogDaemon(settings, str(tmp_path))
    daemon.state = DaemonState.RUNNING
    handler = DaemonFolderHandler(daemon)

    initial_cancel_event = daemon._cancel_event

    try:
        with daemon.scoped_move_phase():
            # Simulate filesystem event while move is active
            event = FileModifiedEvent(str(tmp_path / "moved_file.txt"))
            handler.on_any_event(event)

            # Triggering recalculation directly during move phase must also be suppressed
            daemon.trigger_recalculation()

            # Cancellation event should NOT be set and debounce timer should NOT be created
            assert initial_cancel_event.is_set() is False
            assert daemon._debounce_timer is None
    finally:
        daemon.stop()
        clear_connection_cache(only_current_and_inactive=False)


def test_events_outside_move_phase_enqueue_change_event(tmp_path):
    settings = DummySettings()
    daemon = ContinuousWatchdogDaemon(settings, str(tmp_path))
    daemon.state = DaemonState.RUNNING
    daemon._event_queue = asyncio.Queue()
    handler = DaemonFolderHandler(daemon)

    try:
        # When not in move phase, event must enqueue FileChangeEvent without legacy global recalculation
        event = FileModifiedEvent(str(tmp_path / "new_file.txt"))
        handler.on_any_event(event)

        assert daemon._event_queue.qsize() == 1
        assert daemon._debounce_timer is None
    finally:
        daemon.stop()
        clear_connection_cache(only_current_and_inactive=False)


def test_exception_handling_releases_move_phase_flag(tmp_path):
    settings = DummySettings()
    daemon = ContinuousWatchdogDaemon(settings, str(tmp_path))
    daemon.state = DaemonState.RUNNING

    try:
        try:
            with daemon.scoped_move_phase():
                assert daemon.is_moving is True
                raise RuntimeError("Simulated error during file movement")
        except RuntimeError:
            pass

        # Flag must be released even after an exception
        assert daemon.is_moving is False

        # Subsequent event must enqueue FileChangeEvent properly
        daemon._event_queue = asyncio.Queue()
        handler = DaemonFolderHandler(daemon)
        event = FileModifiedEvent(str(tmp_path / "file_after_error.txt"))
        handler.on_any_event(event)

        assert daemon._event_queue.qsize() == 1
    finally:
        daemon.stop()
        clear_connection_cache(only_current_and_inactive=False)


def test_thread_safety_concurrent_access(tmp_path):
    settings = DummySettings()
    daemon = ContinuousWatchdogDaemon(settings, str(tmp_path))
    daemon.state = DaemonState.RUNNING

    results = []

    def move_worker():
        for _ in range(50):
            with daemon.scoped_move_phase():
                time.sleep(0.001)
                results.append(daemon.is_moving)

    def event_worker():
        handler = DaemonFolderHandler(daemon)
        event = FileModifiedEvent(str(tmp_path / "concurrent.txt"))
        for _ in range(50):
            handler.on_any_event(event)
            time.sleep(0.001)

    threads = [
        threading.Thread(target=move_worker),
        threading.Thread(target=event_worker),
        threading.Thread(target=move_worker),
    ]

    try:
        for t in threads:
            t.start()

        for t in threads:
            t.join()

        # Verify move_worker saw is_moving == True while in context
        assert all(r is True for r in results)
    finally:
        daemon.stop()
        clear_connection_cache(only_current_and_inactive=False)


def test_end_to_end_move_execution_suppresses_cancellation(tmp_path):
    settings = DummySettings()
    daemon = ContinuousWatchdogDaemon(settings, str(tmp_path))
    daemon.state = DaemonState.RUNNING

    handler = DaemonFolderHandler(daemon)

    mock_app_session_class = mock.MagicMock()
    mock_app_session_inst = mock.MagicMock()
    mock_app_session_class.return_value = mock_app_session_inst

    # Simulate execute_moves producing filesystem events during execution
    def side_effect_execute_moves(plan):
        # Fire watchdog event while moves are executing
        event = FileModifiedEvent(str(tmp_path / "sorted" / "doc.pdf"))
        handler.on_any_event(event)
        return {"moved": 1}

    mock_app_session_inst.execute_moves.side_effect = side_effect_execute_moves
    mock_app_session_inst.generate_sorting_plan.side_effect = [
        {"doc.pdf": "sorted/doc.pdf"},
        {},
    ]

    try:
        with (
            mock.patch(
                "smart_autosorter.core.daemon.AppSession", mock_app_session_class
            ),
            mock.patch(
                "smart_autosorter.core.daemon.get_files_recursively",
                return_value=["doc.pdf"],
            ),
            mock.patch(
                "smart_autosorter.core.metadata.MetadataPass.run", return_value=[]
            ),
        ):
            cancel_event = threading.Event()
            daemon._run_sorting_sync(cancel_event)

            # The active run must NOT have been canceled by the event emitted during execute_moves
            assert cancel_event.is_set() is False
            assert mock_app_session_inst.execute_moves.call_count == 1
    finally:
        daemon.stop()
        clear_connection_cache(only_current_and_inactive=False)


def test_external_event_during_move_sets_pending_dirty(tmp_path):
    settings = DummySettings()
    daemon = ContinuousWatchdogDaemon(settings, str(tmp_path))
    daemon.state = DaemonState.RUNNING
    handler = DaemonFolderHandler(daemon)

    plan = {"a.txt": "sorted/a.txt"}
    try:
        with daemon.scoped_move_phase(plan=plan):
            assert daemon.pending_dirty is False
            # External event occurs during move phase
            event = FileModifiedEvent(str(tmp_path / "external.txt"))
            handler.on_any_event(event)
            # Pending dirty flag must be set
            assert daemon.pending_dirty is True
            # Debounce timer should not be set yet while move is active
            assert daemon._debounce_timer is None

        # Exiting move phase must trigger recalculation and clear pending dirty flag
        assert daemon.pending_dirty is False
        assert daemon._debounce_timer is not None
    finally:
        daemon.stop()
        clear_connection_cache(only_current_and_inactive=False)


def test_self_generated_move_event_does_not_set_pending_dirty(tmp_path):
    settings = DummySettings()
    daemon = ContinuousWatchdogDaemon(settings, str(tmp_path))
    daemon.state = DaemonState.RUNNING
    handler = DaemonFolderHandler(daemon)

    plan = {"doc.pdf": "sorted/doc.pdf"}
    try:
        with daemon.scoped_move_phase(plan=plan):
            assert daemon.pending_dirty is False
            # Internal self-generated event for source
            event_src = FileModifiedEvent(str(tmp_path / "doc.pdf"))
            handler.on_any_event(event_src)
            # Internal self-generated event for target
            event_dst = FileModifiedEvent(str(tmp_path / "sorted" / "doc.pdf"))
            handler.on_any_event(event_dst)

            # Pending dirty flag must remain False
            assert daemon.pending_dirty is False

        # Exiting move phase without external events must not trigger recalculation
        assert daemon.pending_dirty is False
        assert daemon._debounce_timer is None
    finally:
        daemon.stop()
        clear_connection_cache(only_current_and_inactive=False)


def test_exit_move_phase_without_external_events_no_recalculation(tmp_path):
    settings = DummySettings()
    daemon = ContinuousWatchdogDaemon(settings, str(tmp_path))
    daemon.state = DaemonState.RUNNING

    try:
        with daemon.scoped_move_phase(plan={"doc.pdf": "sorted/doc.pdf"}):
            pass

        assert daemon.pending_dirty is False
        assert daemon._debounce_timer is None
    finally:
        daemon.stop()
        clear_connection_cache(only_current_and_inactive=False)


def test_directory_and_readonly_events_ignored_during_and_outside_move_phase(tmp_path):
    from typing import TYPE_CHECKING, cast

    from watchdog.events import (
        DirModifiedEvent,
        FileClosedNoWriteEvent,
        FileOpenedEvent,
    )

    if TYPE_CHECKING:
        from smart_autosorter.config import AppSettings

    settings = cast("AppSettings", DummySettings())
    daemon = ContinuousWatchdogDaemon(settings, str(tmp_path))
    daemon.state = DaemonState.RUNNING
    event_queue: asyncio.PriorityQueue = asyncio.PriorityQueue()
    daemon._event_queue = event_queue
    handler = DaemonFolderHandler(daemon)
    other_file = str(tmp_path / "other.txt")

    try:
        with daemon.scoped_move_phase(plan={"doc.pdf": "sorted/doc.pdf"}):
            handler.on_any_event(DirModifiedEvent(str(tmp_path)))
            handler.on_any_event(FileOpenedEvent(other_file))
            handler.on_any_event(FileClosedNoWriteEvent(other_file))
            assert daemon.pending_dirty is False

        assert daemon._debounce_timer is None

        handler.on_any_event(DirModifiedEvent(str(tmp_path)))
        handler.on_any_event(FileOpenedEvent(other_file))
        handler.on_any_event(FileClosedNoWriteEvent(other_file))
        assert event_queue.qsize() == 0
    finally:
        daemon.stop()
        clear_connection_cache(only_current_and_inactive=False)
