"""Continuous background watchdog service daemon."""

import asyncio
import concurrent.futures
import contextlib
import functools
import logging
import multiprocessing
import os
import sys
import threading
import time
from collections import deque
from collections.abc import AsyncGenerator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any, Literal

from watchdog.events import FileSystemEventHandler
from watchdog.observers import Observer

from app.config import AppSettings
from app.core.domain_contracts import validate_quarantine_record
from app.core.ipc import DaemonActivityJournal
from app.core.lifecycle import LifecycleTelemetryMixin
from app.core.mover import is_subpath_or_equal
from app.core.os_launcher import dispatch_desktop_notification
from app.core.path_utils import safe_relpath, scrub_user_home_paths
from app.core.pipeline import (
    DropBatchCoordinator,
    PipelineLifecycleState,
    SortPipeline,
    SortResult,
    validate_drop_destination,
)
from app.core.policy_engine import PolicyEngine
from app.core.quarantine_interceptor import QuarantineInterceptorService
from app.core.resilient_file_ops import resilient_remove
from app.core.rule_scopes import resolve_scoped_settings
from app.core.scanner import SORTIFYIGNORE_FILENAME, get_files_recursively
from app.core.session import AppSession
from app.core.text_utils import sanitize_secret_patterns

_DEFAULT_GET_FILES_RECURSIVELY = get_files_recursively

logger = logging.getLogger("app.daemon")


# Background worker processes drop to lowest priority so sorting never starves
# interactive desktop tasks. Tests turn this off when calling entry points
# in-process because OS priority lowering cannot be undone by unprivileged processes.
LOWER_PROCESS_PRIORITY = True


def lower_process_priority() -> None:
    """Immediately lower the scheduling priority of the current process across Linux, macOS, and Windows upon startup."""
    if not LOWER_PROCESS_PRIORITY:
        return
    try:
        import psutil

        p = psutil.Process()
        if sys.platform == "win32":
            p.nice(psutil.BELOW_NORMAL_PRIORITY_CLASS)
        else:
            p.nice(19)
        return
    except Exception:
        logger.debug("psutil priority lowering failed; trying fallback", exc_info=True)

    # Standard library fallback if psutil is not available or fails
    if sys.platform == "win32":
        try:
            import ctypes

            BELOW_NORMAL_PRIORITY_CLASS = 0x00004000
            handle = ctypes.windll.kernel32.GetCurrentProcess()
            ctypes.windll.kernel32.SetPriorityClass(handle, BELOW_NORMAL_PRIORITY_CLASS)
        except Exception:
            logger.debug("Win32 SetPriorityClass failed", exc_info=True)
    else:
        if hasattr(os, "nice"):
            try:
                current = os.nice(0)
                if current < 19:
                    os.nice(19 - current)
            except OSError:
                logger.debug("os.nice() failed", exc_info=True)


def _run_sorting_process_entry(
    base_dir: str,
    config_filepath: str | None = None,
    cancel_event: Any | None = None,
):
    """Entry point for the process-isolated background sorting worker subprocess."""
    lower_process_priority()
    try:
        from app.config import AppSettings
        from app.core.folder_lock import FolderLock

        settings = (
            AppSettings(filepath=config_filepath) if config_filepath else AppSettings()
        )
        settings.load()
        daemon = ContinuousWatchdogDaemon(settings, base_dir)
        daemon.state = DaemonState.RUNNING
        event_to_pass = cancel_event if cancel_event is not None else threading.Event()
        lock_timeout = float(getattr(AppSession, "folder_lock_timeout", 10.0) or 10.0)
        with FolderLock(daemon.base_dir, timeout=lock_timeout):
            daemon._run_sorting_sync(
                event_to_pass,
                acquire_locks=False,
                raise_on_error=True,
            )
    except Exception as e:
        logger.error(f"Error in process-isolated sorting worker: {e}", exc_info=True)
        sys.exit(1)


@dataclass
class FileChangeEvent:
    """Structured filesystem event message for async queue streaming."""

    event_type: str
    file_path: str
    timestamp: float = field(default_factory=time.time)
    dest_path: str | None = None
    priority_key: tuple[int, float] | None = None
    archival_priority: int = 5
    archival_priority_score: float = 0.0


def _extract_plan_destinations(plan, base_dir=None, current_dest="", dests_set=None):
    if dests_set is None:
        dests_set = set()
    if not isinstance(plan, dict):
        return dests_set
    if plan.get("__type__") in ("file", "directory"):
        return dests_set
    for key, content in plan.items():
        if isinstance(content, dict):
            if content.get("__type__") == "file":
                filename = content.get("target_filename") or os.path.basename(key)
                rel_dst = os.path.join(current_dest, filename).replace("\\", "/")
                dests_set.add(rel_dst)
            elif content.get("__type__") == "directory":
                continue
            else:
                _extract_plan_destinations(
                    content,
                    base_dir=base_dir,
                    current_dest=os.path.join(current_dest, key),
                    dests_set=dests_set,
                )
        elif isinstance(content, str):
            rel_dst = (
                safe_relpath(content, base_dir).replace("\\", "/")
                if base_dir and os.path.isabs(content)
                else content.replace("\\", "/")
            )
            dests_set.add(rel_dst)
    return dests_set


class DaemonFolderHandler(FileSystemEventHandler):
    """Handler for file system events inside monitored directory."""

    def __init__(self, daemon):
        self.daemon = daemon

    def on_any_event(self, event):
        """Handle any file system event, publish FileChangeEvent to queue and trigger recalculation if valid."""
        if getattr(event, "is_directory", False) is True:
            return

        event_type = getattr(event, "event_type", "modified")
        if event_type in ("opened", "closed_no_write"):
            return

        raw_src = getattr(event, "src_path", "")
        src_path = (
            os.fsdecode(raw_src)
            if isinstance(raw_src, (str, bytes, os.PathLike))
            else ""
        )
        raw_dest = getattr(event, "dest_path", None)
        dest_path = (
            os.fsdecode(raw_dest)
            if isinstance(raw_dest, (str, bytes, os.PathLike)) and raw_dest
            else None
        )

        if os.path.basename(src_path.rstrip("/\\")) == SORTIFYIGNORE_FILENAME or (
            dest_path is not None
            and os.path.basename(dest_path.rstrip("/\\")) == SORTIFYIGNORE_FILENAME
        ):
            invalidate_fn = getattr(self.daemon, "_invalidate_scan_filter_cache", None)
            if callable(invalidate_fn):
                invalidate_fn()

        if event_type == "moved" and dest_path:
            if self.daemon.should_ignore_path(dest_path):
                return
            target_path = dest_path
        else:
            if self.daemon.should_ignore_path(src_path):
                return
            if dest_path and self.daemon.should_ignore_path(dest_path):
                return
            target_path = src_path

        # Suppress self-generated events while file moves are actively running,
        # but mark dirty and enqueue external filesystem events onto the queue.
        if getattr(self.daemon, "is_moving", False):
            if self.daemon.is_self_generated_event(event):
                return
            self.daemon.mark_pending_dirty()

        change_event = FileChangeEvent(
            event_type=event_type if isinstance(event_type, str) else "modified",
            file_path=target_path,
            timestamp=time.time(),
            dest_path=dest_path,
        )
        self.daemon._schedule_observer_enqueue(change_event)


class DaemonState(StrEnum):
    """Operational lifecycle states of ContinuousWatchdogDaemon."""

    STOPPED = "stopped"
    RUNNING = "running"
    PAUSED = "paused"
    RECALCULATING = "recalculating"


class InvalidStateError(RuntimeError, ValueError):
    """Raised when an invalid daemon state transition is attempted."""


_VALID_TRANSITIONS: dict[DaemonState, set[DaemonState]] = {
    DaemonState.STOPPED: {DaemonState.STOPPED, DaemonState.RUNNING},
    DaemonState.RUNNING: {
        DaemonState.STOPPED,
        DaemonState.RUNNING,
        DaemonState.PAUSED,
        DaemonState.RECALCULATING,
    },
    DaemonState.PAUSED: {
        DaemonState.STOPPED,
        DaemonState.PAUSED,
        DaemonState.RUNNING,
    },
    DaemonState.RECALCULATING: {
        DaemonState.STOPPED,
        DaemonState.RUNNING,
        DaemonState.PAUSED,
        DaemonState.RECALCULATING,
    },
}


class ContinuousWatchdogDaemon(LifecycleTelemetryMixin):
    """Daemon that continuously monitors a folder using an async queue pipeline."""

    MAX_QUIESCENCE_RETRIES: int = 10
    ACTIVITY_BUFFER_CAPACITY: int = 200
    MAX_ACTIVITY_REASON_LENGTH: int = 240
    RECONCILIATION_CHUNK_SIZE: int = 24
    _SCAN_FILTER_CACHE_TTL_SECONDS: float = 2.0
    _SCAN_FILTER_WRITE_SNAPSHOT_TTL_SECONDS: float = 0.25

    def __init__(self, settings: AppSettings, base_dir: str):
        self.settings = settings
        self.base_dir = os.path.abspath(base_dir)
        self.observer = None

        self._state: DaemonState = DaemonState.STOPPED
        self._lock = threading.RLock()
        # Lock hierarchy: _settings_reload_lock and _session_init_lock are
        # strictly outer to _lock. Never acquire either while holding _lock,
        # and never nest them with each other.
        self._settings_reload_lock = threading.Lock()
        self._session_init_lock = threading.Lock()
        self._debounce_timer = None
        self._cancel_event = threading.Event()
        self._shutdown_event = threading.Event()
        self._scoped_run_token: threading.Event | None = None
        self._move_ref_count = 0
        self._pending_dirty = False
        self._active_move_paths = set()
        self._first_event_time = None

        # Configurable properties for async event pipeline
        self.max_queue_capacity = getattr(settings, "MAX_QUEUE_CAPACITY", 1000)
        self.dedup_window = getattr(settings, "DEDUP_WINDOW", 0.5)
        self.num_workers = getattr(settings, "MAX_WORKERS", 4)
        self.reconciliation_interval = getattr(
            settings, "RECONCILIATION_INTERVAL", 30.0
        )

        # Pipeline state
        self._event_loop: asyncio.AbstractEventLoop | None = None
        self._event_queue: asyncio.PriorityQueue | None = None
        self._recent_events: dict[str, float] = {}
        self._activity_journal = DaemonActivityJournal(self.base_dir)
        self._activity_log: deque[dict[str, Any]] = deque(
            self._activity_journal.read_recent(limit=self.ACTIVITY_BUFFER_CAPACITY),
            maxlen=self.ACTIVITY_BUFFER_CAPACITY,
        )
        self._active_path_locks: dict[str, asyncio.Lock] = {}
        self._active_path_lock_refs: dict[str, int] = {}
        self._scan_filter_cache: Any = None
        self._scan_filter_fingerprint: tuple[Any, ...] | None = None
        self._scan_filter_cached_at: float = 0.0
        self._scan_filter_write_snapshot_at: float = 0.0
        self._active_triage_paths: set[str] = set()
        self._queued_triage_paths: set[str] = set()
        self._pending_retriage_paths: set[str] = set()
        self._quiescence_retries: dict[str, int] = {}
        self._deferred_requeue_handles: dict[str, asyncio.TimerHandle] = {}
        self._deferred_requeue_tasks: set[asyncio.Task[Any]] = set()
        self._observer_enqueue_tasks: set[asyncio.Task[Any]] = set()
        self._in_flight_enqueue_paths: set[str] = set()
        self._last_settings_stat: tuple[int, int] | None = None
        self._last_warned_startup_overrides: dict[str, Any] = {}
        self._worker_tasks: list[asyncio.Task] = []
        self._reconciliation_task: asyncio.Task | None = None
        self._app_session: AppSession | None = None
        self._queue_sequence_counter: int = 0

        # Telemetry & IPC Server State
        self._events_enqueued_count: int = 0
        self._events_processed_count: int = 0
        self._start_time: float | None = None
        self._ipc_server: Any = None

        # We run the actual sorting loop on a dedicated background execution thread
        self._execution_thread = None

        # Triage's blocking work (staging, planning, moving, training) runs here,
        # one job at a time, so the event loop stays free for IPC and queueing
        # and the shared analyzer is never used from two threads at once (#717).
        self._sort_executor: concurrent.futures.ThreadPoolExecutor | None = None

        # Process-isolated worker management & health tracking
        self._sorting_process: multiprocessing.process.BaseProcess | None = None
        self._proc_cancel_event: Any | None = None
        self._spawn_in_progress: bool = False
        self._rerun_pending: bool = False
        self._recalc_in_progress: bool = False
        self._last_worker_error: str | None = None
        self._closed_proc_ids: set[int] = set()
        self._stopped_proc_ids: set[int] = set()

    @property
    def state(self) -> DaemonState:
        """Get the current operational lifecycle state of the daemon."""
        with self._lock:
            return self._state

    @state.setter
    def state(self, new_state: DaemonState) -> None:
        """Set daemon state through validated transition guards."""
        with self._lock:
            self._transition_to(new_state)

    def _transition_to(self, new_state: DaemonState) -> None:
        """Validate and transition to a new daemon state."""
        if not isinstance(new_state, DaemonState):
            try:
                new_state = DaemonState(new_state)
            except ValueError:
                raise InvalidStateError(f"Invalid daemon state: {new_state}")

        if new_state == self._state:
            return

        valid_targets = _VALID_TRANSITIONS.get(self._state, set())
        if new_state not in valid_targets:
            raise InvalidStateError(
                f"Cannot transition daemon state from {self._state.name} to {new_state.name}"
            )

        old_state = self._state
        self._state = new_state
        logger.info(f"Daemon state transitioned: {old_state.name} -> {new_state.name}")
        self._notify_lifecycle_listeners(
            old_state, new_state, event_type="DAEMON_STATE_CHANGED"
        )

    @property
    def is_running(self) -> bool:
        """Check if daemon is currently active (running, paused, or recalculating)."""
        with self._lock:
            return self._state != DaemonState.STOPPED

    @property
    def is_paused(self) -> bool:
        """Check if daemon triage processing is currently paused."""
        with self._lock:
            return self._state == DaemonState.PAUSED

    def _is_cancelled(self, token: threading.Event | None = None) -> bool:
        """Cooperatively check if lifecycle token or scoped run token is cancelled."""
        if not self.is_running or self._cancel_event.is_set():
            return True
        if token is not None and token.is_set():
            return True
        return False

    def pause(self):
        """Pause processing of queued file triage events."""
        with self._lock:
            self._transition_to(DaemonState.PAUSED)
        logger.info("Daemon triage processing paused.")

    def resume(self):
        """Resume processing of queued file triage events."""
        with self._lock:
            if self._state == DaemonState.PAUSED:
                self._transition_to(DaemonState.RUNNING)
            elif self._state == DaemonState.STOPPED:
                raise InvalidStateError("Cannot resume daemon when stopped")
        logger.info("Daemon triage processing resumed.")

    def get_status_telemetry(self) -> dict:
        """Get real-time operational status telemetry for IPC inspection."""
        queue_depth = self._event_queue.qsize() if self._event_queue is not None else 0
        active_workers = len([t for t in self._worker_tasks if not t.done()])
        uptime = time.time() - self._start_time if self._start_time else 0.0
        with self._lock:
            active_triages = list(self._active_triage_paths)
            curr_state = self._state
            paused = curr_state == DaemonState.PAUSED
            running = curr_state != DaemonState.STOPPED

        pending_review_count = 0
        app_session = getattr(self, "_app_session", None)
        db = getattr(app_session, "db", None) if app_session is not None else None
        if db is not None and hasattr(db, "count_pending_review_items"):
            with contextlib.suppress(OSError, RuntimeError, ValueError):
                pending_review_count = int(db.count_pending_review_items(self.base_dir))

        return {
            "status": curr_state.value,
            "is_paused": paused,
            "is_running": running,
            "pid": os.getpid(),
            "base_dir": self.base_dir,
            "queue_depth": queue_depth,
            "max_queue_capacity": self.max_queue_capacity,
            "active_workers": active_workers,
            "active_triage_paths": active_triages,
            "is_moving": self.is_moving,
            "pending_dirty": self.pending_dirty,
            "pending_review_count": pending_review_count,
            "uptime_seconds": round(uptime, 2),
        }

    def _record_worker_error(self, err: BaseException | str) -> None:
        """Record a background worker error for health telemetry reporting."""
        msg = (
            f"{type(err).__name__}: {err}"
            if isinstance(err, BaseException)
            else str(err)
        )
        with self._lock:
            self._last_worker_error = msg

    @staticmethod
    def _extract_worker_task_error(
        task: asyncio.Task[Any], *, unexpected_exit: bool
    ) -> BaseException | str | None:
        if not task.done() or task.cancelled():
            return None
        try:
            exc = task.exception()
        except asyncio.InvalidStateError:
            return None
        if exc is not None:
            return exc
        return "Background worker task exited unexpectedly" if unexpected_exit else None

    def _inspect_worker_failure_locked(self) -> str | None:
        """Return the latest worker failure message, inspecting background tasks under ``self._lock``."""
        if self._last_worker_error:
            return self._last_worker_error
        tasks_to_check = list(self._worker_tasks)
        if self._reconciliation_task is not None:
            tasks_to_check.append(self._reconciliation_task)
        for task in tasks_to_check:
            err = self._extract_worker_task_error(
                task, unexpected_exit=self._state != DaemonState.STOPPED
            )
            if err is not None:
                self._last_worker_error = (
                    f"{type(err).__name__}: {err}"
                    if isinstance(err, BaseException)
                    else err
                )
                return self._last_worker_error
        return None

    def _is_proc_alive_locked(self, proc: Any) -> bool:
        """Safely check ``proc.is_alive()`` while holding ``self._lock``."""
        if proc is None or id(proc) in self._closed_proc_ids:
            return False
        try:
            return bool(proc.is_alive())
        except (ValueError, OSError):
            self._closed_proc_ids.add(id(proc))
            return False

    def _close_proc_locked(self, proc: Any) -> None:
        """Safely close ``proc`` at most once while holding ``self._lock``."""
        if proc is None or id(proc) in self._closed_proc_ids:
            return
        try:
            proc.close()
            self._closed_proc_ids.add(id(proc))
        except ValueError:
            logger.debug("Worker process handle already closed or still active")
        except OSError:
            logger.debug("OS error closing worker process handle", exc_info=True)

    def get_health_telemetry(self) -> dict:
        """Get process health check telemetry for IPC monitoring."""
        queue_depth = self._event_queue.qsize() if self._event_queue is not None else 0
        queue_full = (
            self._event_queue.full() if self._event_queue is not None else False
        )
        uptime = time.time() - self._start_time if self._start_time else 0.0
        with self._lock:
            paused = self.is_paused
            last_error = self._inspect_worker_failure_locked()

        if last_error:
            status_str = "degraded"
        elif paused:
            status_str = "paused"
        elif queue_full:
            status_str = "degraded"
        else:
            status_str = "ok"
        return {
            "status": status_str,
            "uptime_seconds": round(uptime, 2),
            "queue_full": queue_full,
            "queue_depth": queue_depth,
            "pid": os.getpid(),
            "last_error": last_error,
        }

    def get_metrics_telemetry(self) -> dict:
        """Get cumulative performance and event metrics for IPC monitoring."""
        queue_depth = self._event_queue.qsize() if self._event_queue is not None else 0
        active_workers = len([t for t in self._worker_tasks if not t.done()])
        uptime = time.time() - self._start_time if self._start_time else 0.0
        with self._lock:
            enqueued = self._events_enqueued_count
            processed = self._events_processed_count

        return {
            "events_enqueued": enqueued,
            "events_processed": processed,
            "queue_depth": queue_depth,
            "max_queue_capacity": self.max_queue_capacity,
            "active_workers": active_workers,
            "uptime_seconds": round(uptime, 2),
        }

    @staticmethod
    def _format_sort_activity(stage: str, result: SortResult) -> tuple[str, str]:
        """Format a SortResult into an activity outcome label and plain-language reason."""
        failed = list(getattr(result, "failed", None) or [])
        cancelled = bool(getattr(result, "cancelled", False))
        state = getattr(result, "state", PipelineLifecycleState.COMPLETED)
        moved = list(getattr(result, "moved", None) or [])
        staged = list(getattr(result, "staged", None) or [])
        trashed = list(getattr(result, "trashed", None) or [])
        quarantined = list(getattr(result, "quarantined", None) or [])
        held = list(getattr(result, "held", None) or [])
        skipped = list(getattr(result, "skipped", None) or [])

        has_primary_action = bool(moved or staged or trashed)
        if failed or state == PipelineLifecycleState.FAILED:
            outcome_label = "failed"
        elif cancelled or state == PipelineLifecycleState.CANCELLED:
            outcome_label = "cancelled"
        elif quarantined and not has_primary_action and not skipped and not held:
            outcome_label = "quarantined"
        elif held and not has_primary_action and not quarantined:
            outcome_label = "held"
        elif skipped and not has_primary_action and not quarantined:
            outcome_label = "skipped"
        else:
            outcome_label = "triaged"

        description = " ".join(str(result.describe()).split())
        first_failure_detail = ""
        if failed:
            first_failure = failed[0]
            if isinstance(first_failure, (tuple, list)) and len(first_failure) >= 2:
                first_failure_detail = " ".join(str(first_failure[1]).split())
            else:
                first_failure_detail = " ".join(str(first_failure).split())

        if first_failure_detail:
            base_desc = description.rstrip(".")
            reason = f"{stage}: {base_desc} ({first_failure_detail})."
        else:
            reason = f"{stage}: {description}"

        return outcome_label, reason

    def _record_activity(
        self, outcome: str, file_path: str, reason: str = ""
    ) -> dict[str, Any]:
        """Record a bounded, sanitized activity entry in memory and the persistent JSONL journal."""
        raw_reason = (
            sanitize_secret_patterns(scrub_user_home_paths(str(reason)))
            if reason
            else ""
        )
        clean_reason = " ".join(raw_reason.split()) if raw_reason else ""
        if len(clean_reason) > self.MAX_ACTIVITY_REASON_LENGTH:
            clean_reason = (
                clean_reason[: self.MAX_ACTIVITY_REASON_LENGTH - 3].rstrip() + "..."
            )
        entry: dict[str, Any] = {
            "timestamp": datetime.now(UTC).isoformat(timespec="seconds"),
            "outcome": str(outcome),
            "file_path": str(file_path) if file_path else "",
            "reason": clean_reason,
        }
        with self._lock:
            self._activity_log.append(entry)
        journal = getattr(self, "_activity_journal", None)
        if journal is not None:
            journal.append(entry)
        return entry

    def _notify_desktop_alert(
        self,
        title: str,
        message: str,
        *,
        severity: str = "warning",
        event_type: str = "daemon_alert",
    ) -> None:
        """Dispatch a sanitized, rate-limited OS desktop alert honoring live AppSettings."""
        dispatch_desktop_notification(
            title,
            message,
            severity=severity,
            settings=self.settings,
            folder=self.base_dir,
            event_type=event_type,
        )

    def get_recent_events(self, limit: int | None = None) -> dict[str, Any]:
        """Return newest-first structured daemon activity entries from the bounded ring buffer."""
        with self._lock:
            capacity = self._activity_log.maxlen or self.ACTIVITY_BUFFER_CAPACITY
            total_buffered = len(self._activity_log)
            newest_first = list(reversed(self._activity_log))

        if limit is None:
            events = newest_first
        elif limit <= 0:
            events = []
        else:
            events = newest_first[:limit]

        return {
            "events": events,
            "count": len(events),
            "total_buffered": total_buffered,
            "capacity": capacity,
        }

    @property
    def is_moving(self) -> bool:
        """Thread-safe check if file relocation operations are actively executing."""
        with self._lock:
            return self._move_ref_count > 0

    @property
    def pending_dirty(self) -> bool:
        """Thread-safe check if external filesystem events occurred during active move operations."""
        with self._lock:
            return self._pending_dirty

    def mark_pending_dirty(self):
        """Thread-safe mark of pending dirty state."""
        with self._lock:
            if self.is_running and self._move_ref_count > 0:
                self._pending_dirty = True

    def _resolve_event_path(self, file_path: str) -> str:
        """Resolve relative event paths against ``self.base_dir`` rather than ``os.getcwd()``."""
        if not file_path:
            return ""
        if not os.path.isabs(file_path) and self.base_dir:
            return os.path.abspath(os.path.join(self.base_dir, file_path))
        return os.path.abspath(file_path)

    def is_self_generated_event(self, event) -> bool:
        """Check if filesystem event is generated by internal move operations."""
        with self._lock:
            if not self._active_move_paths:
                return False

            raw_src = getattr(event, "src_path", None) or getattr(
                event, "file_path", None
            )
            src = (
                os.path.normcase(self._resolve_event_path(raw_src)) if raw_src else None
            )
            raw_dst = getattr(event, "dest_path", None)
            dst = (
                os.path.normcase(self._resolve_event_path(raw_dst)) if raw_dst else None
            )

            if src and src in self._active_move_paths:
                return True
            if dst and dst in self._active_move_paths:
                return True

            return False

    def _add_parent_paths(self, path: str, paths_set: set):
        """Add parent directories of a path up to base_dir to paths_set."""
        if not path:
            return
        curr = os.path.dirname(os.path.normcase(os.path.abspath(path)))
        base = os.path.normcase(os.path.abspath(self.base_dir)) if self.base_dir else ""
        while curr:
            paths_set.add(curr)
            if not base or curr == base or len(curr) <= len(base):
                break
            parent = os.path.dirname(curr)
            if parent == curr:
                break
            curr = parent

    def _extract_plan_paths(self, plan: dict, current_dest: str = "") -> set:
        """Extract all source and destination paths (and parent directories) involved in a move plan."""
        paths = set()
        if not isinstance(plan, dict):
            return paths

        base = self.base_dir or ""

        for key, content in plan.items():
            if isinstance(content, str):
                src_path = (
                    os.path.join(base, key) if base and not os.path.isabs(key) else key
                )
                dst_path = (
                    os.path.join(base, content)
                    if base and not os.path.isabs(content)
                    else content
                )

                norm_src = os.path.normcase(os.path.abspath(src_path))
                norm_dst = os.path.normcase(os.path.abspath(dst_path))
                paths.add(norm_src)
                paths.add(norm_dst)
                self._add_parent_paths(norm_src, paths)
                self._add_parent_paths(norm_dst, paths)

            elif isinstance(content, dict):
                if content.get("__type__") == "file":
                    rel_src = content.get("relative_source") or key
                    filename = content.get("target_filename") or os.path.basename(key)
                    rel_dst = os.path.join(current_dest, filename)

                    src_path = (
                        os.path.join(base, rel_src)
                        if base and not os.path.isabs(rel_src)
                        else rel_src
                    )
                    dst_path = (
                        os.path.join(base, rel_dst)
                        if base and not os.path.isabs(rel_dst)
                        else rel_dst
                    )

                    norm_src = os.path.normcase(os.path.abspath(src_path))
                    norm_dst = os.path.normcase(os.path.abspath(dst_path))
                    paths.add(norm_src)
                    paths.add(norm_dst)
                    self._add_parent_paths(norm_src, paths)
                    self._add_parent_paths(norm_dst, paths)

                elif content.get("__type__") == "directory":
                    continue
                else:
                    sub_paths = self._extract_plan_paths(
                        content, current_dest=os.path.join(current_dest, key)
                    )
                    paths.update(sub_paths)

        return paths

    @contextlib.contextmanager
    def scoped_move_phase(self, plan=None, active_paths=None):
        """Context manager to scoped-suppress filesystem events during active file move execution."""
        paths_to_add = set()
        if active_paths:
            for p in active_paths:
                if p:
                    norm_p = os.path.normcase(os.path.abspath(p))
                    paths_to_add.add(norm_p)
                    self._add_parent_paths(norm_p, paths_to_add)
        if plan:
            try:
                from app.core.verifier import VerificationEngine

                moves = VerificationEngine.get_moves(self.base_dir, plan)
                for rel_src, src, dst in moves:
                    if src:
                        norm_s = os.path.normcase(os.path.abspath(src))
                        paths_to_add.add(norm_s)
                        self._add_parent_paths(norm_s, paths_to_add)
                    if dst:
                        norm_d = os.path.normcase(os.path.abspath(dst))
                        paths_to_add.add(norm_d)
                        self._add_parent_paths(norm_d, paths_to_add)
            except Exception:
                logger.debug(
                    "Could not resolve plan moves for the move guard", exc_info=True
                )
            paths_to_add.update(self._extract_plan_paths(plan))

        with self._lock:
            self._move_ref_count += 1
            self._active_move_paths.update(paths_to_add)

        try:
            yield
        finally:
            should_trigger = False
            with self._lock:
                self._move_ref_count = max(0, self._move_ref_count - 1)
                if self._move_ref_count == 0:
                    self._active_move_paths.clear()
                    if self._pending_dirty:
                        self._pending_dirty = False
                        should_trigger = True

            if should_trigger:
                loop = self._event_loop
                if loop is not None and loop.is_running():
                    with contextlib.suppress(RuntimeError):
                        loop.call_soon_threadsafe(
                            lambda: asyncio.create_task(
                                self._run_reconciliation_audit()
                            )
                        )
                else:
                    self.trigger_recalculation()

    def _compute_scan_filter_fingerprint(self) -> tuple[Any, ...]:
        """Return a hashable fingerprint of settings fields that affect ScanFilter."""
        settings = self.settings

        def _freeze_seq(value: Any) -> tuple[str, ...] | None:
            if isinstance(value, (list, tuple)):
                return tuple(str(item) for item in value)
            if isinstance(value, set):
                return tuple(sorted(str(item) for item in value))
            return None

        raw_protect_proj = getattr(settings, "PROTECT_PROJECT_DIRS", None)
        raw_respect_ignore = getattr(settings, "RESPECT_SORTIFYIGNORE", None)
        raw_max_depth = getattr(settings, "SCAN_MAX_DEPTH", None)
        raw_quarantine = getattr(settings, "QUARANTINE_DIR_NAME", None)

        return (
            _freeze_seq(getattr(settings, "PROTECTED_PATHS", None)),
            _freeze_seq(getattr(settings, "IGNORED_EXTENSIONS", None)),
            _freeze_seq(getattr(settings, "IGNORED_DIRS", None)),
            raw_protect_proj if isinstance(raw_protect_proj, bool) else None,
            raw_respect_ignore if isinstance(raw_respect_ignore, bool) else None,
            (
                raw_max_depth
                if isinstance(raw_max_depth, int)
                and not isinstance(raw_max_depth, bool)
                else None
            ),
            raw_quarantine if isinstance(raw_quarantine, str) else None,
            os.path.abspath(self.base_dir) if self.base_dir else None,
        )

    def _invalidate_scan_filter_cache(self) -> None:
        """Clear the cached ScanFilter so the next check rebuilds from current settings and rules."""
        with self._lock:
            self._scan_filter_cache = None
            self._scan_filter_fingerprint = None
            self._scan_filter_cached_at = 0.0
            self._scan_filter_write_snapshot_at = 0.0

    def _get_cached_scan_filter(self) -> Any:
        """Return a cached ScanFilter, rebuilding on settings fingerprint change or TTL expiry."""
        from app.core.scanner import ScanFilter

        needs_snapshot_refresh = False
        with self._lock:
            fingerprint = self._compute_scan_filter_fingerprint()
            now = time.monotonic()
            if (
                self._scan_filter_cache is not None
                and self._scan_filter_fingerprint == fingerprint
                and (now - self._scan_filter_cached_at)
                < self._SCAN_FILTER_CACHE_TTL_SECONDS
            ):
                sf = self._scan_filter_cache
                if (
                    now - self._scan_filter_write_snapshot_at
                    >= self._SCAN_FILTER_WRITE_SNAPSHOT_TTL_SECONDS
                ):
                    self._scan_filter_write_snapshot_at = now
                    needs_snapshot_refresh = True
            else:
                sf = ScanFilter.from_settings(
                    self.settings,
                    base_dir=self.base_dir,
                )
                self._scan_filter_cache = sf
                self._scan_filter_fingerprint = fingerprint
                self._scan_filter_cached_at = now
                self._scan_filter_write_snapshot_at = now

        if needs_snapshot_refresh:
            sf.refresh_active_write_snapshots()
        return sf

    def _should_ignore_path_with_filter(
        self,
        path: str,
        *,
        scan_filter: Any = None,
        session_base: Path | None = None,
        skip_scan_filter: bool = False,
    ) -> bool:
        """Check if path should be ignored, reusing a caller-supplied ScanFilter when provided."""
        if not path:
            return True
        norm_path = os.path.normpath(path).replace("\\", "/")

        # Ignore database files, cache/temp folders, and application metadata files
        quarantine_dir_name = (
            getattr(self.settings, "QUARANTINE_DIR_NAME", "_Compliance_Quarantine")
            or "_Compliance_Quarantine"
        )
        ignored_patterns = [
            ".autosorter",
            ".sortify_duplicates",
            ".sortify_overwritten",
            ".sortifyignore",
            "sortify.db",
            "autosorter.db",
            "history.db",
            "cache.db",
            "plan.json",
            ".git",
            ".branches",
            ".pytest_cache",
            "__pycache__",
            "settings.json",
            "autosorter.log",
            "_Quarantine_Staging",
            "_Compliance_Quarantine",
            quarantine_dir_name,
        ]

        for pattern in ignored_patterns:
            if pattern in norm_path:
                return True

        # Also ignore any temporary folder/session folders
        if session_base is None:
            from app.core.path_utils import get_session_base_dir

            session_base = get_session_base_dir()
        if session_base.name in norm_path or str(session_base) in norm_path:
            return True

        if skip_scan_filter:
            return False

        filter_target = (
            os.path.normpath(os.path.join(self.base_dir, path))
            if self.base_dir and not os.path.isabs(path)
            else norm_path
        )
        sf = scan_filter if scan_filter is not None else self._get_cached_scan_filter()
        reason = sf.check_path(
            filter_target,
            base_dir=self.base_dir,
            check_depth=bool(self.base_dir),
            check_hidden=True,
        )
        if reason is not None and reason != "active_write":
            return True

        return False

    def should_ignore_path(self, path: str) -> bool:
        """Check if path should be ignored to prevent infinite feedback loop."""
        return self._should_ignore_path_with_filter(path)

    @staticmethod
    def _load_jev_classifier() -> Any:
        from app.core.shared_registry import SharedModelRegistry

        return SharedModelRegistry.get_instance().get_jev_classifier()

    @staticmethod
    def _load_sensitivity_evaluator() -> Any:
        from app.core.model_registry import SharedModelRegistry

        return SharedModelRegistry.get_instance().get_sensitivity_evaluator()

    def _should_skip_event_locked(
        self,
        norm_p: str,
        change_event: FileChangeEvent,
        now: float,
        *,
        reset_stale_queue: bool = False,
    ) -> bool:
        if not self.is_running:
            return True
        if (
            reset_stale_queue
            and self._event_queue is not None
            and self._event_queue.empty()
            and (self._event_loop is None or not self._event_loop.is_running())
        ):
            self._queued_triage_paths.clear()
        file_path = change_event.file_path
        if norm_p in self._active_triage_paths:
            self._pending_retriage_paths.add(norm_p)
            self._record_activity(
                "skipped",
                file_path,
                "Already actively triaging; follow-up scheduled",
            )
            logger.debug(
                f"Path is actively being triaged, scheduling follow-up check: {file_path}"
            )
            return True
        last_time = self._recent_events.get(norm_p)
        if (
            change_event.event_type != "moved"
            and last_time is not None
            and (now - last_time) < self.dedup_window
        ):
            self._record_activity("skipped", file_path, "Deduplicated rapid event")
            logger.debug(f"Deduplicating rapid event for path: {file_path}")
            return True
        if norm_p in self._queued_triage_paths:
            self._record_activity("skipped", file_path, "Already queued for triage")
            logger.debug(f"Path is already queued, deduplicating event: {file_path}")
            return True
        return False

    def _classify_event_priority(
        self,
        change_event: FileChangeEvent,
        *,
        jev_engine: Any = None,
    ) -> None:
        """Populate JEV archival priority fields and priority_key on change_event."""
        if change_event.priority_key is not None:
            return
        file_path = change_event.file_path
        try:
            engine = (
                jev_engine if jev_engine is not None else self._load_jev_classifier()
            )
            jev_res = engine.classify(file_path)
            if jev_res:
                change_event.archival_priority = getattr(
                    jev_res, "archival_priority", 5
                )
                change_event.archival_priority_score = getattr(
                    jev_res, "archival_priority_score", 0.0
                )
        except Exception:
            logger.debug(
                f"Jev priority classification failed for {file_path}",
                exc_info=True,
            )
            change_event.archival_priority = 5
            change_event.archival_priority_score = 0.0

        change_event.priority_key = (
            change_event.archival_priority,
            -change_event.archival_priority_score,
        )

    def _commit_event_to_queue(
        self,
        change_event: FileChangeEvent,
        norm_p: str,
        now: float,
    ) -> bool:
        """Validate deduplication/capacity under lock and insert classified event into _event_queue."""
        file_path = change_event.file_path
        with self._lock:
            if self._should_skip_event_locked(norm_p, change_event, now):
                return False

            pending_timer = self._deferred_requeue_handles.pop(norm_p, None)
            if pending_timer is not None:
                with contextlib.suppress(RuntimeError):
                    pending_timer.cancel()

            self._recent_events[norm_p] = now
            if len(self._recent_events) > 2000:
                cutoff = now - (self.dedup_window * 5)
                self._recent_events = {
                    k: v for k, v in self._recent_events.items() if v > cutoff
                }

            queue = self._event_queue
            if queue is None:
                return False
            if queue.full():
                self._record_activity(
                    "dropped",
                    file_path,
                    f"Queue full (capacity {self.max_queue_capacity})",
                )
                logger.warning(
                    f"Queue full (capacity {self.max_queue_capacity}), dropping event for: {file_path}"
                )
                return False

            self._queued_triage_paths.add(norm_p)
            self._queue_sequence_counter += 1
            seq = self._queue_sequence_counter
            self._events_enqueued_count += 1

        queue_entry = (change_event.priority_key, seq, change_event)
        loop = self._event_loop
        try:
            running_loop: asyncio.AbstractEventLoop | None = asyncio.get_running_loop()
        except RuntimeError:
            running_loop = None

        if loop and loop.is_running() and loop is not running_loop:

            def _put_on_loop() -> None:
                if not queue.full():
                    queue.put_nowait(queue_entry)
                else:
                    with self._lock:
                        self._queued_triage_paths.discard(norm_p)
                    self._record_activity(
                        "dropped",
                        file_path,
                        f"Queue full (capacity {self.max_queue_capacity})",
                    )

            loop.call_soon_threadsafe(_put_on_loop)
            return True

        try:
            queue.put_nowait(queue_entry)
            return True
        except asyncio.QueueFull:
            with self._lock:
                self._queued_triage_paths.discard(norm_p)
            self._record_activity(
                "dropped",
                file_path,
                f"Queue full (capacity {self.max_queue_capacity})",
            )
            logger.warning(f"Queue full, dropping event: {file_path}")
            return False

    def enqueue_event(self, change_event: FileChangeEvent) -> bool:
        """Publish a FileChangeEvent directly to the asynchronous PriorityQueue with deduplication."""
        if not change_event or not change_event.file_path:
            return False

        file_path = self._resolve_event_path(change_event.file_path)
        if not file_path or self.should_ignore_path(file_path):
            return False
        change_event.file_path = file_path

        norm_p = os.path.normcase(file_path)
        now = time.time()

        with self._lock:
            if self._should_skip_event_locked(
                norm_p, change_event, now, reset_stale_queue=True
            ):
                return False

        self._classify_event_priority(change_event)
        return self._commit_event_to_queue(change_event, norm_p, now)

    async def _enqueue_event_async(
        self,
        change_event: FileChangeEvent,
        *,
        skip_ignore_check: bool = False,
        scan_filter: Any = None,
        jev_engine: Any = None,
    ) -> bool:
        """Asynchronously validate, classify, and enqueue a FileChangeEvent without blocking the event loop."""
        if not change_event or not change_event.file_path:
            return False

        file_path = self._resolve_event_path(change_event.file_path)
        if not file_path:
            return False
        if not skip_ignore_check:
            if scan_filter is not None and (
                getattr(self.should_ignore_path, "__func__", None)
                is ContinuousWatchdogDaemon.should_ignore_path
            ):
                is_ignored = await asyncio.to_thread(
                    self._should_ignore_path_with_filter,
                    file_path,
                    scan_filter=scan_filter,
                )
            else:
                is_ignored = await asyncio.to_thread(self.should_ignore_path, file_path)
            if is_ignored:
                return False
        change_event.file_path = file_path

        norm_p = os.path.normcase(file_path)
        now = time.time()

        with self._lock:
            if self._should_skip_event_locked(
                norm_p, change_event, now, reset_stale_queue=True
            ):
                return False

        if change_event.priority_key is None:
            await asyncio.to_thread(
                self._classify_event_priority,
                change_event,
                jev_engine=jev_engine,
            )

        return self._commit_event_to_queue(change_event, norm_p, time.time())

    def _on_observer_enqueue_task_done(
        self, task: asyncio.Task[Any], norm_p: str
    ) -> None:
        """Remove completed observer enqueue task and log unexpected failures."""
        with self._lock:
            self._observer_enqueue_tasks.discard(task)
            self._in_flight_enqueue_paths.discard(norm_p)
        if task.cancelled():
            return
        with contextlib.suppress(asyncio.InvalidStateError):
            exc = task.exception()
            if exc is not None:
                logger.debug(
                    "Observer enqueue task failed for %s: %s",
                    norm_p,
                    exc,
                    exc_info=exc,
                )

    def _schedule_observer_enqueue(self, change_event: FileChangeEvent) -> bool:
        """Hand off live Watchdog events to the event loop without blocking the observer thread."""
        if not change_event or not change_event.file_path:
            return False

        loop = self._event_loop
        if loop is None or loop.is_closed() or not loop.is_running():
            return self.enqueue_event(change_event)

        file_path = self._resolve_event_path(change_event.file_path)
        if not file_path:
            return False
        change_event.file_path = file_path
        norm_p = os.path.normcase(file_path)

        with self._lock:
            if not self.is_running:
                return False
            if norm_p in self._in_flight_enqueue_paths:
                self._record_activity(
                    "skipped",
                    file_path,
                    "Already classifying/enqueuing path",
                )
                logger.debug(
                    "Skipping duplicate in-flight observer event for path: %s",
                    file_path,
                )
                return False
            if (
                len(self._in_flight_enqueue_paths) >= self.max_queue_capacity
                or len(self._observer_enqueue_tasks) >= self.max_queue_capacity
            ):
                self._record_activity(
                    "dropped",
                    file_path,
                    f"Observer enqueue queue full (capacity {self.max_queue_capacity})",
                )
                logger.warning(
                    "Observer enqueue queue full (capacity %s), dropping event for: %s",
                    self.max_queue_capacity,
                    file_path,
                )
                return False
            self._in_flight_enqueue_paths.add(norm_p)

        async def _run_observer_enqueue() -> None:
            try:
                if not self.is_running or self._cancel_event.is_set():
                    return
                await self._enqueue_event_async(
                    change_event,
                    skip_ignore_check=True,
                )
            finally:
                with self._lock:
                    self._in_flight_enqueue_paths.discard(norm_p)

        def _spawn_enqueue_task() -> None:
            if loop.is_closed() or not self.is_running or self._cancel_event.is_set():
                with self._lock:
                    self._in_flight_enqueue_paths.discard(norm_p)
                return
            try:
                task = loop.create_task(_run_observer_enqueue())
            except RuntimeError:
                with self._lock:
                    self._in_flight_enqueue_paths.discard(norm_p)
                return
            with self._lock:
                if not self.is_running or self._cancel_event.is_set():
                    self._in_flight_enqueue_paths.discard(norm_p)
                    task.cancel()
                    return
                self._observer_enqueue_tasks.add(task)
            task.add_done_callback(
                lambda done_task: self._on_observer_enqueue_task_done(done_task, norm_p)
            )

        try:
            loop.call_soon_threadsafe(_spawn_enqueue_task)
        except RuntimeError:
            with self._lock:
                self._in_flight_enqueue_paths.discard(norm_p)
            return False
        return True

    def _get_path_lock(self, norm_path: str) -> asyncio.Lock:
        """Retrieve or create an asyncio.Lock for a specific normalized file path."""
        with self._lock:
            if norm_path not in self._active_path_locks:
                self._active_path_locks[norm_path] = asyncio.Lock()
            return self._active_path_locks[norm_path]

    @contextlib.asynccontextmanager
    async def _acquire_path_lock(self, norm_path: str) -> AsyncGenerator[asyncio.Lock]:
        """Acquire a per-path asyncio.Lock with reference-counted eviction when idle."""
        with self._lock:
            lock = self._active_path_locks.get(norm_path)
            if lock is None:
                lock = asyncio.Lock()
                self._active_path_locks[norm_path] = lock
            self._active_path_lock_refs[norm_path] = (
                self._active_path_lock_refs.get(norm_path, 0) + 1
            )
        try:
            async with lock:
                yield lock
        finally:
            with self._lock:
                remaining = self._active_path_lock_refs.get(norm_path, 1) - 1
                if remaining <= 0:
                    self._active_path_lock_refs.pop(norm_path, None)
                    if self._active_path_locks.get(norm_path) is lock:
                        self._active_path_locks.pop(norm_path, None)
                else:
                    self._active_path_lock_refs[norm_path] = remaining

    @staticmethod
    def _path_is_existing_file(path: str) -> bool:
        """Return True when path exists on disk and is a regular file."""
        return os.path.exists(path) and os.path.isfile(path)

    def _get_or_create_session(self) -> AppSession:
        """Thread-safe lazy initialization of the daemon AppSession."""
        with self._lock:
            session = getattr(self, "_app_session", None)
            if session is not None:
                return session
            was_running = self._state != DaemonState.STOPPED

        with self._session_init_lock:
            with self._lock:
                session = getattr(self, "_app_session", None)
                if session is not None:
                    return session
                if self._shutdown_event.is_set() or (
                    was_running and self._state == DaemonState.STOPPED
                ):
                    raise RuntimeError(
                        "Daemon stopped before AppSession initialization completed"
                    )

            new_session = AppSession(self.settings, self.base_dir)
            session_to_close: AppSession | None = None
            stopped_during_init = False
            with self._lock:
                existing = getattr(self, "_app_session", None)
                if self._shutdown_event.is_set() or (
                    was_running and self._state == DaemonState.STOPPED
                ):
                    stopped_during_init = True
                    session_to_close = new_session
                elif existing is not None:
                    session_to_close = new_session
                else:
                    self._app_session = new_session

            if session_to_close is not None:
                try:
                    session_to_close.close()
                except (OSError, RuntimeError, ValueError, AttributeError):
                    logger.debug(
                        "Failed to close discarded daemon app session",
                        exc_info=True,
                    )
            if stopped_during_init:
                raise RuntimeError("Daemon stopped during AppSession initialization")
            return existing if existing is not None else new_session

    def _start_pipeline_event_loop(self):
        """Initialize and launch the background asyncio event loop thread for streaming event processing."""
        from app.core.ipc import DaemonIPCServer
        from app.core.shared_registry import ContextPropagatingThread

        ready_event = threading.Event()

        def _loop_thread_main():
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            self._event_loop = loop
            self._event_queue = asyncio.PriorityQueue(maxsize=self.max_queue_capacity)
            self._start_time = time.time()

            # Initialize and launch the IPC server on the daemon event loop
            self._ipc_server = DaemonIPCServer(self)
            try:
                loop.run_until_complete(self._ipc_server.start())
            except Exception as e:
                logger.error(f"Failed to start daemon IPC server: {e}", exc_info=True)

            def _on_worker_task_done(done_task: asyncio.Task) -> None:
                err = self._extract_worker_task_error(
                    done_task, unexpected_exit=self.is_running
                )
                if err is not None:
                    self._record_worker_error(err)
                    err_text = (
                        f"{type(err).__name__}: {err}"
                        if isinstance(err, BaseException)
                        else str(err)
                    )
                    self._record_activity(
                        "error",
                        self.base_dir,
                        f"Worker crash: {err_text}",
                    )
                    folder_name = os.path.basename(self.base_dir) or self.base_dir
                    self._notify_desktop_alert(
                        "Sortify Daemon Worker Error",
                        f"{folder_name}: background worker crashed ({err_text})",
                        severity="error",
                        event_type="worker_crash",
                    )

            self._worker_tasks = [
                loop.create_task(self._triage_worker(i))
                for i in range(self.num_workers)
            ]
            for worker_task in self._worker_tasks:
                worker_task.add_done_callback(_on_worker_task_done)
            self._reconciliation_task = loop.create_task(self._reconciliation_worker())
            self._reconciliation_task.add_done_callback(_on_worker_task_done)

            loop.call_soon(ready_event.set)

            try:
                loop.run_forever()
            finally:
                if self._ipc_server:
                    try:
                        self._ipc_server.stop()
                    except Exception:
                        logger.debug(
                            "Failed to stop IPC server on loop exit", exc_info=True
                        )
                    self._ipc_server = None
                for task in self._worker_tasks:
                    task.cancel()
                if self._reconciliation_task:
                    self._reconciliation_task.cancel()
                with self._lock:
                    deferred_tasks = list(self._deferred_requeue_tasks)
                    self._deferred_requeue_tasks.clear()
                    observer_tasks = list(self._observer_enqueue_tasks)
                    self._observer_enqueue_tasks.clear()
                    self._in_flight_enqueue_paths.clear()
                for task in (*deferred_tasks, *observer_tasks):
                    task.cancel()

                pending = [t for t in asyncio.all_tasks(loop) if not t.done()]
                if pending:
                    loop.run_until_complete(
                        asyncio.gather(*pending, return_exceptions=True)
                    )

                # Don't close the session here: cancelling a task doesn't stop
                # the move it started on the sort thread. stop() closes it once
                # that thread has drained.
                loop.close()

        self._execution_thread = ContextPropagatingThread(
            target=_loop_thread_main, daemon=True
        )
        self._execution_thread.start()
        ready_event.wait(timeout=5.0)

    async def _triage_worker(
        self, worker_id: int, cancel_token: threading.Event | None = None
    ):
        """Async worker task that continuously consumes FileChangeEvents and triages paths."""
        logger.info(f"Async triage worker {worker_id} started.")
        token = cancel_token or self._cancel_event
        while self.is_running and not self._is_cancelled(token):
            if self.is_paused:
                await asyncio.sleep(0.05)
                continue
            try:
                if self._event_queue is None:
                    await asyncio.sleep(0.05)
                    continue
                raw_item = await self._event_queue.get()
            except (asyncio.CancelledError, RuntimeError):
                break

            if (
                isinstance(raw_item, tuple)
                and len(raw_item) == 3
                and isinstance(raw_item[2], FileChangeEvent)
            ):
                event = raw_item[2]
            elif isinstance(raw_item, FileChangeEvent):
                event = raw_item
            else:
                event = raw_item

            completed_dispatch = False
            try:
                while (
                    self.is_paused and self.is_running and not self._is_cancelled(token)
                ):
                    await asyncio.sleep(0.02)
                if not self.is_running or self._is_cancelled(token):
                    break
                await self._process_single_event(event, cancel_token=token)
                completed_dispatch = True
                with self._lock:
                    self._events_processed_count += 1
            except asyncio.CancelledError:
                break
            except Exception as e:
                self._record_worker_error(e)
                err_fp = getattr(event, "file_path", "") or ""
                self._record_activity(
                    "error",
                    err_fp,
                    f"Worker {worker_id}: {type(e).__name__}: {e}",
                )
                folder_name = os.path.basename(self.base_dir) or self.base_dir
                self._notify_desktop_alert(
                    "Sortify Daemon Worker Error",
                    f"{folder_name}: worker {worker_id} error ({type(e).__name__}: {e})",
                    severity="error",
                    event_type="worker_error",
                )
                logger.error(
                    f"Worker {worker_id} error processing event {event}: {e}",
                    exc_info=True,
                )
            finally:
                if not completed_dispatch:
                    raw_fp = getattr(event, "file_path", None)
                    if raw_fp:
                        resolved_fp = self._resolve_event_path(raw_fp)
                        if resolved_fp:
                            with self._lock:
                                self._queued_triage_paths.discard(
                                    os.path.normcase(resolved_fp)
                                )
                if self._event_queue is not None:
                    self._event_queue.task_done()

    async def _process_single_event(
        self, event: FileChangeEvent, cancel_token: threading.Event | None = None
    ):
        """Triage a single file event without whole-directory scans."""
        file_path = event.file_path
        if not file_path:
            return

        abs_path = self._resolve_event_path(file_path)
        norm_p = os.path.normcase(abs_path) if abs_path else ""
        if not abs_path or await asyncio.to_thread(self.should_ignore_path, abs_path):
            if norm_p:
                with self._lock:
                    self._queued_triage_paths.discard(norm_p)
            return

        if not await asyncio.to_thread(self._path_is_existing_file, abs_path):
            with self._lock:
                self._queued_triage_paths.discard(norm_p)
            return

        if self.is_moving and self.is_self_generated_event(event):
            with self._lock:
                self._queued_triage_paths.discard(norm_p)
            return

        async with self._acquire_path_lock(norm_p):
            with self._lock:
                self._active_triage_paths.add(norm_p)
                self._queued_triage_paths.discard(norm_p)
                self._pending_retriage_paths.discard(norm_p)
            deferred_requeue = False
            try:
                is_stable, file_exists = await self._wait_for_file_quiescence(
                    abs_path, cancel_token=cancel_token
                )
                if not file_exists:
                    with self._lock:
                        self._quiescence_retries.pop(norm_p, None)
                    return
                if not is_stable or await asyncio.to_thread(
                    self._is_file_actively_written, abs_path
                ):
                    deferred_requeue = True
                    self._schedule_quiescence_requeue(
                        abs_path, cancel_token=cancel_token
                    )
                    return
                with self._lock:
                    self._quiescence_retries.pop(norm_p, None)
                await self._triage_file_path(abs_path, cancel_token=cancel_token)
            finally:
                should_retriage = False
                with self._lock:
                    self._active_triage_paths.discard(norm_p)
                    if norm_p in self._pending_retriage_paths:
                        self._pending_retriage_paths.discard(norm_p)
                        should_retriage = not deferred_requeue
                if (
                    should_retriage
                    and self.is_running
                    and not self._is_cancelled(cancel_token)
                    and await asyncio.to_thread(os.path.isfile, abs_path)
                    and not (self.is_moving and self.is_self_generated_event(event))
                ):
                    with self._lock:
                        self._recent_events.pop(norm_p, None)
                    await self._enqueue_event_async(
                        FileChangeEvent(
                            event_type="modified",
                            file_path=abs_path,
                            timestamp=time.time(),
                        )
                    )

    @staticmethod
    def _stat_file_signature(abs_path: str) -> tuple[int, int, int] | None:
        """Return ``(st_size, st_mtime_ns, st_ino)`` for an existing regular file, or None."""
        try:
            st = os.stat(abs_path)
        except OSError:
            return None
        if not os.path.isfile(abs_path):
            return None
        return (st.st_size, st.st_mtime_ns, st.st_ino)

    def _is_file_actively_written(self, abs_path: str) -> bool:
        """Return True when abs_path has an open write handle or an active companion file."""
        from app.core.resilient_file_ops import has_open_write_handle
        from app.core.scanner import has_active_companion_file

        ignored_exts = getattr(self.settings, "IGNORED_EXTENSIONS", None)
        if has_active_companion_file(abs_path, ignored_extensions=ignored_exts):
            return True
        return has_open_write_handle(abs_path)

    _DEFAULT_IS_FILE_ACTIVELY_WRITTEN = _is_file_actively_written

    async def _wait_for_file_quiescence(
        self, abs_path: str, cancel_token: threading.Event | None = None
    ) -> tuple[bool, bool]:
        """Await DEBOUNCE_DELAY up to MAX_DEBOUNCE_DELAY and verify stable os.stat values."""
        prev_sig = await asyncio.to_thread(self._stat_file_signature, abs_path)
        if prev_sig is None:
            return False, False

        raw_debounce = getattr(self.settings, "DEBOUNCE_DELAY", 0.6)
        debounce_delay = (
            float(raw_debounce) if isinstance(raw_debounce, (int, float)) else 0.6
        )
        if debounce_delay <= 0.0:
            return True, True

        raw_max = getattr(self.settings, "MAX_DEBOUNCE_DELAY", 5.0)
        max_debounce_delay = (
            float(raw_max) if isinstance(raw_max, (int, float)) else 5.0
        )
        max_debounce_delay = max(debounce_delay, max_debounce_delay)

        norm_p = os.path.normcase(abs_path)
        start_mono = time.monotonic()
        accumulated_sleep = 0.0

        while True:
            if self._is_cancelled(cancel_token):
                return False, False
            elapsed = max(accumulated_sleep, time.monotonic() - start_mono)
            remaining = max_debounce_delay - elapsed
            if remaining <= 1e-6:
                return False, True
            step = min(debounce_delay, remaining)
            await asyncio.sleep(step)
            accumulated_sleep += step
            if self._is_cancelled(cancel_token):
                return False, False
            curr_sig = await asyncio.to_thread(self._stat_file_signature, abs_path)
            if curr_sig is None:
                return False, False
            if curr_sig == prev_sig:
                return True, True
            prev_sig = curr_sig
            with self._lock:
                self._pending_retriage_paths.discard(norm_p)

    def _register_requeue_timer(
        self,
        loop: asyncio.AbstractEventLoop,
        norm_p: str,
        retry_delay: float,
        callback: Any,
    ) -> None:
        """Schedule a delayed requeue callback on loop while tracking its TimerHandle."""
        if loop.is_closed() or not self.is_running:
            return
        handle = loop.call_later(retry_delay, callback)
        with self._lock:
            self._deferred_requeue_handles[norm_p] = handle

    def _on_deferred_requeue_task_done(self, task: asyncio.Task[Any]) -> None:
        """Remove completed deferred requeue task and log unexpected failures."""
        with self._lock:
            self._deferred_requeue_tasks.discard(task)
        if task.cancelled():
            return
        with contextlib.suppress(asyncio.InvalidStateError):
            exc = task.exception()
            if exc is not None:
                logger.debug(
                    "Deferred quiescence requeue task failed: %s",
                    exc,
                    exc_info=exc,
                )

    def _schedule_quiescence_requeue(
        self, abs_path: str, cancel_token: threading.Event | None = None
    ) -> bool:
        """Schedule a delayed re-queue via loop.call_later for an active or unstable file."""
        norm_p = os.path.normcase(abs_path)
        raw_delay = getattr(self.settings, "DEBOUNCE_DELAY", 0.6)
        retry_delay = (
            max(0.05, float(raw_delay)) if isinstance(raw_delay, (int, float)) else 0.6
        )

        with self._lock:
            if (
                not self.is_running
                or self._is_cancelled(cancel_token)
                or self._event_queue is None
            ):
                return False
            retries = self._quiescence_retries.get(norm_p, 0)
            if retries >= self.MAX_QUIESCENCE_RETRIES:
                self._quiescence_retries.pop(norm_p, None)
                self._record_activity(
                    "deferred",
                    abs_path,
                    f"File remained active after {self.MAX_QUIESCENCE_RETRIES} quiescence retries",
                )
                logger.warning(
                    "File %s remained active after %d quiescence retries; deferring until next event.",
                    abs_path,
                    self.MAX_QUIESCENCE_RETRIES,
                )
                return False
            self._quiescence_retries[norm_p] = retries + 1
            self._pending_retriage_paths.discard(norm_p)
            existing_handle = self._deferred_requeue_handles.pop(norm_p, None)
            if existing_handle is not None:
                with contextlib.suppress(RuntimeError):
                    existing_handle.cancel()

        try:
            running_loop: asyncio.AbstractEventLoop | None = asyncio.get_running_loop()
        except RuntimeError:
            running_loop = None

        target_loop = running_loop or self._event_loop
        if target_loop is None or target_loop.is_closed():
            return False

        async def _requeue_async() -> None:
            if not self.is_running or self._is_cancelled(cancel_token):
                return
            should_skip = await asyncio.to_thread(
                lambda: (
                    not os.path.isfile(abs_path) or self.should_ignore_path(abs_path)
                )
            )
            if should_skip:
                with self._lock:
                    self._quiescence_retries.pop(norm_p, None)
                return
            if not self.is_running or self._is_cancelled(cancel_token):
                return
            await self._enqueue_event_async(
                FileChangeEvent(
                    event_type="modified",
                    file_path=abs_path,
                    timestamp=time.time(),
                ),
                skip_ignore_check=True,
            )

        def _requeue() -> None:
            with self._lock:
                self._deferred_requeue_handles.pop(norm_p, None)
                if not self.is_running or self._is_cancelled(cancel_token):
                    return
                self._recent_events.pop(norm_p, None)
            if target_loop.is_closed():
                return
            task = target_loop.create_task(_requeue_async())
            with self._lock:
                self._deferred_requeue_tasks.add(task)
            task.add_done_callback(self._on_deferred_requeue_task_done)

        try:
            if running_loop is target_loop:
                self._register_requeue_timer(target_loop, norm_p, retry_delay, _requeue)
            else:
                target_loop.call_soon_threadsafe(
                    lambda: self._register_requeue_timer(
                        target_loop, norm_p, retry_delay, _requeue
                    )
                )
        except RuntimeError:
            return False
        return True

    def _ensure_sort_executor(self) -> concurrent.futures.ThreadPoolExecutor:
        """Lazily initialize and return the single-worker daemon sort executor."""
        if self._sort_executor is None:
            self._sort_executor = concurrent.futures.ThreadPoolExecutor(
                max_workers=1, thread_name_prefix="daemon-sort"
            )
        return self._sort_executor

    async def _in_sort_thread(self, fn, /, *args, **kwargs):
        """Run blocking sort work on the daemon's sort thread and await it."""
        executor = self._ensure_sort_executor()
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(
            executor, functools.partial(fn, *args, **kwargs)
        )

    def _settings_file_stat(self) -> tuple[int, int] | None:
        """Return ``(st_mtime_ns, st_size)`` for the backing settings file, if present."""
        filepath = getattr(self.settings, "_filepath", None) or getattr(
            self.settings, "filepath", None
        )
        if not filepath or not isinstance(filepath, (str, os.PathLike)):
            return None
        try:
            st = os.stat(filepath)
        except OSError:
            return None
        return (st.st_mtime_ns, st.st_size)

    def _reload_settings_if_needed(self) -> None:
        """Reload settings from disk only when a debounced save is pending or file stat changed."""
        with self._settings_reload_lock:
            has_pending_timer = getattr(self.settings, "_save_timer", None) is not None
            current_stat = self._settings_file_stat()
            with self._lock:
                last_stat = self._last_settings_stat
            if (
                not has_pending_timer
                and current_stat is not None
                and current_stat == last_stat
            ):
                return
            self._reload_settings_locked()
            updated_stat = self._settings_file_stat()
            with self._lock:
                self._last_settings_stat = updated_stat

    def _reload_settings(self, *, log_error: bool = False) -> None:
        """Flush any pending debounced settings save timer and reload settings from disk."""
        with self._settings_reload_lock:
            self._reload_settings_locked(log_error=log_error)

    def _reload_settings_locked(self, *, log_error: bool = False) -> None:
        """Reload settings while holding ``self._settings_reload_lock`` outside ``self._lock``."""
        try:
            transient_keys = set(getattr(self.settings, "_transient_values", {}) or {})
            transient_snapshot = {
                k: getattr(self.settings, k)
                for k in transient_keys
                if hasattr(self.settings, k)
            }
            prior_ai_consent = getattr(self.settings, "AI_CONSENT_GRANTED", None)
            save_timer = getattr(self.settings, "_save_timer", None)
            if save_timer is not None:
                try:
                    save_timer.cancel()
                except Exception:
                    logger.debug("Failed to cancel settings save timer", exc_info=True)
                self.settings._save()
            self.settings.load()
            for k, val in transient_snapshot.items():
                if hasattr(self.settings, "override"):
                    self.settings.override(k, val)
            new_ai_consent = getattr(self.settings, "AI_CONSENT_GRANTED", None)
            ai_consent_changed = (
                type(new_ai_consent) is not type(prior_ai_consent)
                or new_ai_consent != prior_ai_consent
            )
            try:
                from app.core.shared_registry import SharedModelRegistry

                SharedModelRegistry.get_instance().rebind_settings(self.settings)
            except (ImportError, OSError, RuntimeError, ValueError, AttributeError):
                logger.debug(
                    "Failed to rebind SharedModelRegistry after settings reload",
                    exc_info=True,
                )
            warnings_to_log: list[tuple[str, Any, Any]] = []
            session_to_close: AppSession | None = None
            with self._lock:
                self.dedup_window = getattr(
                    self.settings, "DEDUP_WINDOW", self.dedup_window
                )
                self.reconciliation_interval = getattr(
                    self.settings,
                    "RECONCILIATION_INTERVAL",
                    self.reconciliation_interval,
                )
                for key, active_val in (
                    ("MAX_QUEUE_CAPACITY", self.max_queue_capacity),
                    ("MAX_WORKERS", self.num_workers),
                ):
                    reloaded_val = getattr(self.settings, key, active_val)
                    if reloaded_val != active_val:
                        if self._last_warned_startup_overrides.get(key) != reloaded_val:
                            self._last_warned_startup_overrides[key] = reloaded_val
                            warnings_to_log.append((key, reloaded_val, active_val))
                    else:
                        self._last_warned_startup_overrides.pop(key, None)
                if ai_consent_changed:
                    session_to_close = getattr(self, "_app_session", None)
                    self._app_session = None
            if session_to_close is not None:
                try:
                    session_to_close.close()
                except (OSError, RuntimeError, ValueError, AttributeError):
                    logger.debug(
                        "Failed to close daemon app session after AI consent change",
                        exc_info=True,
                    )
            for key, reloaded_val, active_val in warnings_to_log:
                logger.warning(
                    "Setting %s changed to %r, but active daemon uses startup value %r; "
                    "restart the daemon for this change to take effect.",
                    key,
                    reloaded_val,
                    active_val,
                )
        except Exception as e:
            if log_error:
                logger.error(f"Error loading settings dynamically: {e}", exc_info=True)
            else:
                logger.debug("Failed to reload settings before triage", exc_info=True)
        finally:
            self._invalidate_scan_filter_cache()

    def _build_pipeline(self, app_session: Any) -> SortPipeline:
        """Build a SortPipeline bound to daemon settings, base_dir, and telemetry."""
        pipeline = SortPipeline(
            app_session, base_dir=self.base_dir, settings=self.settings
        )
        pipeline.add_state_change_hook(
            lambda old_s, new_s, _ctx=None: self.emit_telemetry(
                "pipeline_state_change",
                old_state=old_s.value,
                new_state=new_s.value,
                pipeline_state=new_s.value,
            )
        )
        return pipeline

    def _plan_and_execute_phase(
        self,
        pipeline: SortPipeline,
        items: list[str],
        *,
        acquire_locks: bool = True,
        **plan_kwargs: Any,
    ) -> tuple[Any, Any]:
        """Plan one phase via SortPipeline and execute moves inside scoped_move_phase."""
        plan = pipeline.plan(items, **plan_kwargs)
        if not plan:
            return plan, None
        cancel_check = plan_kwargs.get("cancel_check")
        if cancel_check and cancel_check():
            return plan, None
        exec_kwargs: dict[str, Any] = {}
        if not acquire_locks:
            exec_kwargs["acquire_locks"] = False
        raw_ambig = (
            str(
                getattr(self.settings, "AMBIGUOUS_ROUTING_POLICY", "hold_in_place")
                or "hold_in_place"
            )
            .strip()
            .lower()
        )
        exec_kwargs["ambiguous_routing_policy"] = (
            "move_to_folder" if raw_ambig == "move_to_folder" else "hold_in_place"
        )
        outcome = pipeline.execute(
            plan,
            move_context=self.scoped_move_phase,
            **exec_kwargs,
        )
        return plan, outcome

    def _run_triage_phase(
        self,
        app_session: Any,
        items: list[str],
        **plan_kwargs: Any,
    ) -> tuple[Any, Any]:
        """Construct an isolated SortPipeline on the sort thread and execute one triage phase."""
        pipeline = self._build_pipeline(app_session)
        pipeline._defer_unarchive_children = True
        return self._plan_and_execute_phase(pipeline, items, **plan_kwargs)

    async def _enqueue_unarchived_children(self, outcome: Any, rel_path: str) -> int:
        """Enqueue extracted archive children from a SortPipeline outcome onto the triage queue."""
        if outcome is None:
            return 0
        unpacked_files = list(
            (getattr(outcome, "summary", None) or {}).get("unarchived_children") or []
        )
        if not unpacked_files:
            return 0
        registered_count = 0
        for child_path in unpacked_files:
            resolved_child = self._resolve_event_path(child_path)
            if not resolved_child or not await asyncio.to_thread(
                os.path.isfile, resolved_child
            ):
                continue
            child_event = FileChangeEvent(
                event_type="created",
                file_path=resolved_child,
                timestamp=time.time(),
            )
            if await self._enqueue_event_async(child_event):
                registered_count += 1
        if registered_count > 0:
            logger.info(
                "SortPipeline unarchived %s: enqueued %d child files into triage loop",
                rel_path,
                registered_count,
            )
        return registered_count

    async def _triage_file_path(
        self, abs_path: str, cancel_token: threading.Event | None = None
    ):
        """Targeted triage on a single item path using QuarantineInterceptorService staging and compliance policy evaluation."""
        if not await asyncio.to_thread(os.path.exists, abs_path):
            logger.debug(f"Target file missing before triage: {abs_path}")
            return

        if await asyncio.to_thread(self.should_ignore_path, abs_path):
            return

        if self.base_dir and is_subpath_or_equal(abs_path, self.base_dir):
            try:
                rel_path = safe_relpath(abs_path, self.base_dir).replace("\\", "/")
            except ValueError:
                norm_abs = os.path.abspath(abs_path)
                norm_base = os.path.abspath(self.base_dir)
                if norm_abs.lower().startswith(norm_base.lower()):
                    rel_path = (
                        norm_abs[len(norm_base) :].lstrip("\\/").replace("\\", "/")
                    )
                else:
                    rel_path = os.path.basename(abs_path)
        else:
            rel_path = os.path.basename(abs_path)

        def cancel_check():
            return self._is_cancelled(cancel_token)

        with self._lock:
            app_session = getattr(self, "_app_session", None)
        if app_session is None:
            if cancel_check() or self._shutdown_event.is_set():
                return
            try:
                app_session = await self._in_sort_thread(self._get_or_create_session)
            except RuntimeError:
                if (
                    self._shutdown_event.is_set()
                    or not self.is_running
                    or cancel_check()
                ):
                    return
                raise

        await asyncio.to_thread(self._reload_settings_if_needed)

        if cancel_check():
            return

        if await asyncio.to_thread(self._is_file_actively_written, abs_path):
            logger.debug(
                "Skipping staging for actively written or companion-locked file: %s",
                abs_path,
            )
            self._schedule_quiescence_requeue(abs_path, cancel_token=cancel_token)
            return

        # Phase 0: Quarantine Interceptor Staging & Compliance Policy Evaluation
        scoped_settings = resolve_scoped_settings(self.settings, self.base_dir)
        policies = getattr(scoped_settings, "POLICIES", [])
        worker_timeout = getattr(self.settings, "WORKER_TIMEOUT", 300.0)
        auto_quarantine_ratings = [
            r
            for r in (getattr(scoped_settings, "AUTO_QUARANTINE_RATINGS", []) or [])
            if r
        ]
        has_compliance_content_policies = bool(auto_quarantine_ratings) or any(
            PolicyEngine.rule_inspects_content(p) for p in (policies or [])
        )
        shared_jev_classifier = None
        try:
            shared_jev_classifier = await asyncio.to_thread(self._load_jev_classifier)
        except (ImportError, RuntimeError, OSError, ValueError):
            shared_jev_classifier = None

        shared_sensitivity_evaluator = None
        try:
            shared_sensitivity_evaluator = self._load_sensitivity_evaluator()
        except (ImportError, RuntimeError, OSError, ValueError):
            shared_sensitivity_evaluator = None

        interceptor = QuarantineInterceptorService(
            db=app_session.db,
            policies=policies,
            worker_timeout=worker_timeout,
            jev_classifier=shared_jev_classifier,
            runtime_settings=scoped_settings,
            sensitivity_evaluator=shared_sensitivity_evaluator,
        )

        def _execute_phase0() -> tuple[dict[str, Any], Any]:
            combined_fn = getattr(interceptor, "_stage_and_process_phase0", None)
            if (
                callable(combined_fn)
                and getattr(interceptor.stage_incoming_file, "__func__", None)
                is QuarantineInterceptorService.stage_incoming_file
                and getattr(
                    getattr(interceptor, "_process_phase0_job", None), "__func__", None
                )
                is QuarantineInterceptorService._process_phase0_job
            ):
                return combined_fn(
                    source_path=abs_path,
                    base_dir=self.base_dir,
                    original_relative_path=rel_path,
                    cache_released_document=has_compliance_content_policies,
                )
            s_info = interceptor.stage_incoming_file(
                source_path=abs_path,
                base_dir=self.base_dir,
                original_relative_path=rel_path,
            )
            if cancel_check():
                return s_info, None
            p0_fn = getattr(
                interceptor, "_process_phase0_job", interceptor.process_quarantine_job
            )
            return s_info, p0_fn(s_info["job_id"])

        try:
            staged_info, raw_record = await self._in_sort_thread(_execute_phase0)
        except Exception as e:
            self._record_activity(
                "error",
                abs_path,
                f"Quarantine staging failed: {type(e).__name__}: {e}",
            )
            folder_name = os.path.basename(self.base_dir) or self.base_dir
            file_name = os.path.basename(abs_path) or rel_path
            self._notify_desktop_alert(
                "Sortify Quarantine Staging Error",
                f"{folder_name}: staging failed for '{file_name}' ({type(e).__name__})",
                severity="error",
                event_type="staging_error",
            )
            logger.error(
                f"Failed to stage incoming file {abs_path} in quarantine: {e}",
                exc_info=True,
            )
            return

        staged_filepath = staged_info.get("staged_filepath")
        doc_cached_in_phase0 = bool(staged_info.get("document_cached"))

        if raw_record is None or cancel_check():
            return

        quarantine_record = validate_quarantine_record(raw_record)

        status = quarantine_record.status

        # If file was quarantined or held for manual review / DLQ, triage is complete
        if status in (
            "QUARANTINED",
            "MANUAL_REVIEW_REQUIRED",
            "DEAD_LETTER_QUEUE",
        ):
            if await asyncio.to_thread(os.path.exists, abs_path):
                await asyncio.to_thread(resilient_remove, abs_path)
            self._record_activity(
                "quarantined",
                abs_path,
                f"Quarantine interceptor status: {status}",
            )
            folder_name = os.path.basename(self.base_dir) or self.base_dir
            file_name = os.path.basename(abs_path) or rel_path
            self._notify_desktop_alert(
                "Sortify Quarantine Hold",
                f"{folder_name}: held '{file_name}' ({status})",
                severity="warning",
                event_type=f"quarantine:{status.lower()}",
            )
            logger.info(
                f"Quarantine interceptor completed for {rel_path} with status {status}"
            )
            return

        # Cleanup staging copy if present after Phase 0 release
        if (
            staged_filepath
            and os.path.abspath(abs_path) != os.path.abspath(staged_filepath)
            and await asyncio.to_thread(os.path.exists, staged_filepath)
        ):
            await asyncio.to_thread(resilient_remove, staged_filepath)

        # Phase 1: Fast-Path Rule Evaluation via SortPipeline (skipped when content policies require text extraction)
        if not await asyncio.to_thread(os.path.exists, abs_path):
            return

        from app.core.extractor_strategies import registry

        is_supported_ext = registry.is_supported(os.path.splitext(rel_path)[1])
        raw_kw_rules = getattr(scoped_settings, "KEYWORD_RULES", {})
        has_active_keyword_rules = isinstance(raw_kw_rules, dict) and any(
            str(k).strip() and v for k, v in raw_kw_rules.items()
        )
        has_text_inspecting_policies = has_compliance_content_policies or (
            is_supported_ext
            and (
                any(PolicyEngine.rule_inspects_content(p) for p in (policies or []))
                or has_active_keyword_rules
            )
        )

        if not has_compliance_content_policies:
            _fast_plan, fast_outcome = await self._in_sort_thread(
                self._run_triage_phase,
                app_session,
                [rel_path],
                fast_path_only=True,
                target_paths=[rel_path],
                run_metadata_pass=True,
                cancel_check=cancel_check,
            )
            if fast_outcome is not None:
                await self._enqueue_unarchived_children(fast_outcome, rel_path)
                outcome_label, reason = self._format_sort_activity(
                    "Fast-path", fast_outcome
                )
                self._record_activity(outcome_label, abs_path, reason)
                logger.info(
                    f"Targeted Fast-Path triage completed for {rel_path}: {reason}"
                )
                return

        if cancel_check():
            return

        if not await asyncio.to_thread(os.path.exists, abs_path):
            logger.debug(f"Target file missing before triage: {abs_path}")
            return

        # Phase 1.5: Inline Non-Generative Jev Triage Phase
        deferred_jev_results: dict[str, Any] | None = None
        try:
            jev_engine = (
                shared_jev_classifier
                if shared_jev_classifier is not None
                else await asyncio.to_thread(self._load_jev_classifier)
            )
            jev_res = (
                await asyncio.to_thread(jev_engine.classify, abs_path)
                if jev_engine is not None
                else None
            )
            if (
                jev_res
                and getattr(jev_res, "is_classified", False)
                and getattr(jev_res, "confidence", 0.0) >= 0.5
            ):
                if has_text_inspecting_policies:
                    deferred_jev_results = {rel_path: jev_res, abs_path: jev_res}
                else:
                    _jev_plan, jev_outcome = await self._in_sort_thread(
                        self._run_triage_phase,
                        app_session,
                        [rel_path],
                        fast_path_only=True,
                        jev_results={rel_path: jev_res, abs_path: jev_res},
                        cancel_check=cancel_check,
                    )
                    if jev_outcome is not None:
                        await self._enqueue_unarchived_children(jev_outcome, rel_path)
                        outcome_label, reason = self._format_sort_activity(
                            "Jev fast-path", jev_outcome
                        )
                        self._record_activity(outcome_label, abs_path, reason)
                        logger.info(
                            f"Targeted Jev Fast-Path triage completed for {rel_path}: {reason}"
                        )
                        return
        except Exception as e:
            logger.warning(
                f"Jev fast-path triage failed for {rel_path}: {e}. Falling back to slow-path AI processing.",
                exc_info=True,
            )

        if cancel_check():
            return

        if not await asyncio.to_thread(os.path.exists, abs_path):
            return

        # Phase 2: Text Extraction, Incremental Model Training, and AI Planning via SortPipeline
        slow_plan_kwargs: dict[str, Any] = {
            "fast_path_only": False,
            "target_paths": [rel_path],
            "jev_results": deferred_jev_results,
            "run_metadata_pass": (
                has_compliance_content_policies
                and not is_supported_ext
                and not doc_cached_in_phase0
            ),
            "cancel_check": cancel_check,
        }
        if doc_cached_in_phase0:
            analyzer_obj = getattr(app_session, "analyzer", None)
            corpus_map = getattr(analyzer_obj, "corpus", None)
            if isinstance(corpus_map, dict):
                corpus_map[rel_path] = None
            slow_plan_kwargs["bypassed_items"] = [rel_path]

        _slow_plan, slow_outcome = await self._in_sort_thread(
            self._run_triage_phase,
            app_session,
            [rel_path],
            **slow_plan_kwargs,
        )
        if slow_outcome is not None:
            await self._enqueue_unarchived_children(slow_outcome, rel_path)
            outcome_label, reason = self._format_sort_activity(
                "Slow-path", slow_outcome
            )
            self._record_activity(outcome_label, abs_path, reason)
            logger.info(
                f"Targeted Slow-Path AI triage completed for {rel_path}: {reason}"
            )

    async def _reconciliation_worker(self, cancel_token: threading.Event | None = None):
        """Periodic background reconciliation task executing low-priority directory audits."""
        logger.info("Background reconciliation task started.")
        token = cancel_token or self._cancel_event
        while self.is_running and not self._is_cancelled(token):
            try:
                await asyncio.sleep(self.reconciliation_interval)
            except asyncio.CancelledError:
                break

            if self._is_cancelled(token):
                break

            await asyncio.to_thread(self._reload_settings_if_needed)

            if self._is_cancelled(token):
                break

            if (
                self._event_queue is not None
                and self._event_queue.empty()
                and not self.is_moving
            ):
                try:
                    await self._run_reconciliation_audit(cancel_token=token)
                except Exception as e:
                    self._record_worker_error(e)
                    self._record_activity(
                        "error",
                        self.base_dir,
                        f"Reconciliation: {type(e).__name__}: {e}",
                    )
                    folder_name = os.path.basename(self.base_dir) or self.base_dir
                    self._notify_desktop_alert(
                        "Sortify Reconciliation Error",
                        f"{folder_name}: reconciliation failed ({type(e).__name__}: {e})",
                        severity="error",
                        event_type="reconciliation_error",
                    )
                    logger.error(
                        f"Error during periodic background reconciliation: {e}",
                        exc_info=True,
                    )

    def _scan_filtered_workspace(
        self, *, scan_filter: Any = None, resolve_paths: bool = False
    ) -> list[str]:
        import app.core.scanner as scanner_mod
        from app.core.path_utils import get_session_base_dir
        from app.core.scanner import ScanFilter, active_scan_filter

        sf = scan_filter or ScanFilter.from_settings(
            self.settings, base_dir=self.base_dir
        )
        use_shared_filter = (
            getattr(self.should_ignore_path, "__func__", None)
            is ContinuousWatchdogDaemon.should_ignore_path
        )
        scanner_unpatched = (
            get_files_recursively is scanner_mod.get_files_recursively
            and get_files_recursively is _DEFAULT_GET_FILES_RECURSIVELY
        )
        active_write_unpatched = (
            getattr(self._is_file_actively_written, "__func__", None)
            is ContinuousWatchdogDaemon._DEFAULT_IS_FILE_ACTIVELY_WRITTEN
        )
        with active_scan_filter(sf):
            files = get_files_recursively(self.base_dir)
        if resolve_paths:
            files = [p for f in files if (p := self._resolve_event_path(f))]
        if not files:
            return []
        session_base = get_session_base_dir() if use_shared_filter else None
        if not scanner_unpatched and active_write_unpatched:
            sf.refresh_active_write_snapshots()
        skip_active_write_recheck = scanner_unpatched and active_write_unpatched
        filtered: list[str] = []
        for f in files:
            if (
                self._should_ignore_path_with_filter(
                    f,
                    scan_filter=sf,
                    session_base=session_base,
                    skip_scan_filter=scanner_unpatched,
                )
                if use_shared_filter
                else self.should_ignore_path(f)
            ):
                continue
            if not skip_active_write_recheck:
                abs_f = f if resolve_paths else self._resolve_event_path(f)
                if abs_f:
                    if active_write_unpatched:
                        if sf.is_actively_written(abs_f, base_dir=self.base_dir):
                            continue
                    elif self._is_file_actively_written(abs_f):
                        continue
            filtered.append(f)
        return filtered

    async def _run_reconciliation_audit(
        self, cancel_token: threading.Event | None = None
    ):
        """Low-priority directory audit to enqueue any untracked files missed during OS buffer overflows."""
        if not self.base_dir or not os.path.exists(self.base_dir):
            return

        token = cancel_token or self._cancel_event
        if self._is_cancelled(token):
            return

        def _scan_pass() -> list[str]:
            from app.core.scanner import ScanFilter

            scan_filter = ScanFilter.from_settings(
                self.settings, base_dir=self.base_dir
            )
            return self._scan_filtered_workspace(
                scan_filter=scan_filter, resolve_paths=True
            )

        scanned_files = await asyncio.to_thread(_scan_pass)
        if not scanned_files or self._is_cancelled(token):
            return

        audit_now = time.time()
        enqueued_count = 0
        chunk_size = self.RECONCILIATION_CHUNK_SIZE

        def _classify_chunk(
            chunk_events: list[tuple[str, FileChangeEvent]],
        ) -> None:
            for _norm_p, change_event in chunk_events:
                if self._is_cancelled(token):
                    break
                self._classify_event_priority(change_event)

        for start in range(0, len(scanned_files), chunk_size):
            if self._is_cancelled(token):
                break
            chunk = scanned_files[start : start + chunk_size]
            candidates: list[tuple[str, FileChangeEvent]] = []
            seen_in_chunk: set[str] = set()
            for file_path in chunk:
                if self._is_cancelled(token):
                    break
                abs_file = self._resolve_event_path(file_path)
                if not abs_file:
                    continue
                norm_p = os.path.normcase(abs_file)
                if norm_p in seen_in_chunk:
                    continue
                change_event = FileChangeEvent(
                    event_type="reconciliation",
                    file_path=abs_file,
                    timestamp=audit_now,
                )
                with self._lock:
                    if norm_p in self._active_triage_paths:
                        continue
                    last_t = self._recent_events.get(norm_p)
                    if (
                        last_t is not None
                        and (audit_now - last_t) < self.dedup_window * 2
                    ):
                        continue
                    if self._should_skip_event_locked(
                        norm_p, change_event, audit_now, reset_stale_queue=True
                    ):
                        continue
                seen_in_chunk.add(norm_p)
                candidates.append((norm_p, change_event))

            if self._is_cancelled(token):
                break

            if candidates:
                await asyncio.to_thread(_classify_chunk, candidates)

            if self._is_cancelled(token):
                break

            for norm_p, change_event in candidates:
                if self._is_cancelled(token):
                    break
                if change_event.priority_key is None:
                    continue
                if self._commit_event_to_queue(change_event, norm_p, time.time()):
                    enqueued_count += 1

            if self._is_cancelled(token):
                break

            await asyncio.sleep(0)

        if enqueued_count > 0:
            logger.info(
                f"Reconciliation audit enqueued {enqueued_count} untracked files."
            )

    @staticmethod
    def _build_drop_response(
        status: str,
        *,
        destination_dir: str | None = None,
        errors: list[str] | None = None,
        processed_items: list[dict[str, Any]] | None = None,
        batch_result: Any = None,
    ) -> dict[str, Any]:
        items = processed_items or []
        has_batch = batch_result is not None
        return {
            "status": status,
            "processed_count": len(items),
            "processed_items": items,
            "destination_dir": batch_result.resolved_dest
            if has_batch
            else destination_dir,
            "moved_count": batch_result.moved_count if has_batch else 0,
            "staged_count": batch_result.staged_count if has_batch else 0,
            "trashed_count": batch_result.trashed_count if has_batch else 0,
            "session_id": batch_result.session_id if has_batch else None,
            "results": batch_result.target_results if has_batch else [],
            "errors": errors if errors is not None else [],
        }

    def _validate_drop_batch(
        self,
        paths: list[str],
        *,
        dest_dir: str | None = None,
        caller_mode: Literal["daemon", "ipc"] = "daemon",
    ) -> tuple[
        list[str], str | None, list[str], DropBatchCoordinator, dict[str, Any] | None
    ]:
        coordinator = DropBatchCoordinator(getattr(self, "settings", None))
        should_ignore = getattr(self, "should_ignore_path", None)
        ignore_predicate = should_ignore
        if (
            callable(should_ignore)
            and getattr(should_ignore, "__func__", None)
            is ContinuousWatchdogDaemon.should_ignore_path
        ):
            sf = self._get_cached_scan_filter()
            ignore_predicate = functools.partial(
                self._should_ignore_path_with_filter, scan_filter=sf
            )
        validated_paths, issues, resolved_dest, dest_err = coordinator.validate(
            paths,
            dest_dir=dest_dir,
            ignore_predicate=ignore_predicate,
        )
        errors: list[str] = []
        for issue in issues:
            if issue.reason == "missing":
                errors.append(f"Path does not exist: {issue.clean_path}")
            elif issue.reason == "ignored":
                if caller_mode == "ipc":
                    errors.append(f"Ignored path pattern: {issue.clean_path}")
                else:
                    logger.info(f"Skipping ignored dropped path: {issue.abs_path}")
            elif issue.reason == "protected":
                label = issue.clean_path if caller_mode == "ipc" else issue.abs_path
                errors.append(f"Protected path blocked: {label}")

        if caller_mode == "ipc":
            if not validated_paths:
                reasons = "; ".join(errors) or "No valid file paths supplied."
                raise ValueError(f"Path validation failed: {reasons}")
            if dest_err == "protected":
                raise ValueError(f"Destination path blocked (protected): {dest_dir}")
            if dest_err == "not_directory":
                raise ValueError(f"Destination path is not a directory: {dest_dir}")
            return validated_paths, resolved_dest, errors, coordinator, None

        if dest_err in ("protected", "not_directory"):
            msg = (
                f"Protected destination path blocked: {dest_dir}"
                if dest_err == "protected"
                else f"Destination path is not a directory: {dest_dir}"
            )
            errors.append(msg)
            err_resp = ContinuousWatchdogDaemon._build_drop_response(
                "error", errors=errors
            )
            return validated_paths, resolved_dest, errors, coordinator, err_resp
        return validated_paths, resolved_dest, errors, coordinator, None

    def _execute_dropped_items(
        self,
        validated_paths: list[str],
        *,
        dry_run: bool = False,
        dest_dir: str | None = None,
        errors: list[str] | None = None,
        _resolved_dest: str | None = None,
        _dest_validated: bool = False,
        _coordinator: DropBatchCoordinator | None = None,
    ) -> dict[str, Any]:
        """Plan and execute pre-validated drop target paths through DropBatchCoordinator."""
        error_list = list(errors) if errors is not None else []
        coordinator = _coordinator or DropBatchCoordinator(self.settings)
        if _dest_validated:
            resolved_dest = _resolved_dest if _resolved_dest is not None else dest_dir
        else:
            resolved_dest, dest_err = validate_drop_destination(
                dest_dir, settings=self.settings
            )
            if dest_err in ("protected", "not_directory"):
                msg = (
                    f"Protected destination path blocked: {dest_dir}"
                    if dest_err == "protected"
                    else f"Destination path is not a directory: {dest_dir}"
                )
                error_list.append(msg)
                return self._build_drop_response("error", errors=error_list)

        existing_paths = [
            abs_path
            for abs_path in validated_paths
            if os.path.isdir(abs_path) or os.path.isfile(abs_path)
        ]
        dir_targets = {p for p in existing_paths if os.path.isdir(p)}
        if not existing_paths:
            return self._build_drop_response(
                "error" if error_list else "no_op",
                destination_dir=resolved_dest,
                errors=error_list,
            )

        try:
            batch_plan = coordinator._plan_validated_batch(
                existing_paths,
                resolved_dest=resolved_dest,
            )
            if dry_run:
                batch_result = coordinator.execute_batch(batch_plan, dry_run=True)
            else:
                guard_paths: list[str] = list(existing_paths)
                if batch_plan.resolved_dest:
                    guard_paths.append(batch_plan.resolved_dest)
                for item in batch_plan.items:
                    if item.source_path:
                        guard_paths.append(item.source_path)
                    if item.dest_path:
                        guard_paths.append(item.dest_path)
                with self.scoped_move_phase(
                    plan=batch_plan.unified_plan,
                    active_paths=guard_paths,
                ):
                    batch_result = coordinator.execute_batch(
                        batch_plan,
                        dry_run=False,
                    )
        except Exception as e:
            logger.error(f"Error processing dropped items: {e}", exc_info=True)
            error_list.append(f"Processing error: {e}")
            return self._build_drop_response(
                "error", destination_dir=resolved_dest, errors=error_list
            )

        processed_items = [
            {
                "path": tr["target"],
                "type": "directory" if tr["target"] in dir_targets else "file",
                "summary": tr["summary"],
                "plan": tr.get("plan"),
            }
            for tr in batch_result.target_results
        ]
        status_res = (
            "success" if processed_items else ("error" if error_list else "no_op")
        )
        return self._build_drop_response(
            status_res,
            processed_items=processed_items,
            batch_result=batch_result,
            errors=error_list,
        )

    def process_dropped_items(
        self,
        paths: list[str],
        dry_run: bool = False,
        dest_dir: str | None = None,
    ) -> dict[str, Any]:
        """Process dropped file or directory path payloads through active triage pipeline."""
        validated_paths, resolved_dest, errors, coordinator, error_response = (
            self._validate_drop_batch(paths, dest_dir=dest_dir, caller_mode="daemon")
        )
        if error_response is not None:
            return error_response

        run_drop = functools.partial(
            self._execute_dropped_items,
            validated_paths,
            dry_run=dry_run,
            dest_dir=resolved_dest,
            errors=errors,
            _resolved_dest=resolved_dest,
            _dest_validated=True,
            _coordinator=coordinator,
        )
        executor = self._ensure_sort_executor()
        if threading.current_thread().name.startswith("daemon-sort"):
            return run_drop()
        return executor.submit(run_drop).result()

    def start(self):
        """Start the continuous watchdog daemon, workers, event loop, and file system observer."""
        with self._lock:
            if self._state == DaemonState.RUNNING:
                return
            self._transition_to(DaemonState.RUNNING)
            self._queue_sequence_counter = 0
            self._move_ref_count = 0
            self._pending_dirty = False
            self._active_move_paths.clear()
            self._cancel_event.clear()
            self._shutdown_event.clear()
            self._scoped_run_token = None
            self._recent_events.clear()
            self._active_path_locks.clear()
            self._active_path_lock_refs.clear()
            self._invalidate_scan_filter_cache()
            self._active_triage_paths.clear()
            self._queued_triage_paths.clear()
            self._pending_retriage_paths.clear()
            self._quiescence_retries.clear()
            self._deferred_requeue_handles.clear()
            self._deferred_requeue_tasks.clear()
            self._observer_enqueue_tasks.clear()
            self._in_flight_enqueue_paths.clear()
            self._last_settings_stat = None
            self._sorting_process = None
            self._proc_cancel_event = None
            self._spawn_in_progress = False
            self._rerun_pending = False
            self._recalc_in_progress = False
            self._last_worker_error = None
            self._closed_proc_ids.clear()
            self._stopped_proc_ids.clear()

        logger.info(f"Starting continuous watchdog daemon for: {self.base_dir}")

        # Warm up heavy fast-path office/PDF parser imports off the startup critical path
        from app.core.sensitivity_evaluator import warmup_fast_snippet_parsers

        warmup_fast_snippet_parsers(background=True)

        # Launch background asyncio event loop & worker pool
        self._start_pipeline_event_loop()

        # Start watchdog observer
        self.observer = Observer()
        handler = DaemonFolderHandler(self)
        self.observer.schedule(handler, self.base_dir, recursive=True)
        self.observer.start()

        # Trigger initial low-priority reconciliation audit
        if self._event_loop and self._event_loop.is_running():
            self._event_loop.call_soon_threadsafe(
                lambda: asyncio.create_task(self._run_reconciliation_audit())
            )

    def stop(self):
        """Stop the continuous watchdog daemon, workers, observer, and event loop."""
        with self._lock:
            if self._state == DaemonState.STOPPED:
                return
            self._transition_to(DaemonState.STOPPED)
            self._move_ref_count = 0
            self._pending_dirty = False
            self._rerun_pending = False
            self._recalc_in_progress = False
            self._active_move_paths.clear()
            self._queued_triage_paths.clear()
            self._pending_retriage_paths.clear()
            for handle in list(self._deferred_requeue_handles.values()):
                with contextlib.suppress(RuntimeError):
                    handle.cancel()
            self._deferred_requeue_handles.clear()
            deferred_tasks = list(self._deferred_requeue_tasks)
            self._deferred_requeue_tasks.clear()
            observer_tasks = list(self._observer_enqueue_tasks)
            self._observer_enqueue_tasks.clear()
            self._in_flight_enqueue_paths.clear()
            try:
                running_loop: asyncio.AbstractEventLoop | None = (
                    asyncio.get_running_loop()
                )
            except RuntimeError:
                running_loop = None
            for task in (*deferred_tasks, *observer_tasks):
                task_loop = task.get_loop()
                if task_loop.is_closed():
                    continue
                if task_loop.is_running() and task_loop is not running_loop:
                    with contextlib.suppress(RuntimeError):
                        task_loop.call_soon_threadsafe(task.cancel)
                else:
                    task.cancel()
            self._quiescence_retries.clear()
            self._cancel_event.set()
            self._shutdown_event.set()
            if self._scoped_run_token is not None:
                self._scoped_run_token.set()
            if self._proc_cancel_event is not None:
                try:
                    self._proc_cancel_event.set()
                except Exception:
                    logger.debug("Failed to signal worker cancel event", exc_info=True)
            self._first_event_time = None

            if self._debounce_timer:
                self._debounce_timer.cancel()
                self._debounce_timer = None

            proc = self._sorting_process
            self._sorting_process = None
            self._proc_cancel_event = None
            proc_was_alive = False
            if proc is not None:
                self._stopped_proc_ids.add(id(proc))
                proc_was_alive = self._is_proc_alive_locked(proc)
                if proc_was_alive:
                    try:
                        proc.terminate()
                    except (ValueError, OSError) as e:
                        logger.error(
                            f"Error terminating background worker process: {e}",
                            exc_info=True,
                        )
                        proc_was_alive = False

        if proc is not None:
            if proc_was_alive:
                with contextlib.suppress(ValueError, OSError, RuntimeError):
                    proc.join(timeout=3.0)
                need_kill = False
                with self._lock:
                    if self._is_proc_alive_locked(proc):
                        need_kill = True
                        try:
                            proc.kill()
                        except (ValueError, OSError):
                            need_kill = False
                if need_kill:
                    with contextlib.suppress(ValueError, OSError, RuntimeError):
                        proc.join(timeout=1.0)
            else:
                already_closed = False
                with self._lock:
                    already_closed = id(proc) in self._closed_proc_ids
                if not already_closed:
                    with contextlib.suppress(ValueError, OSError, RuntimeError):
                        proc.join(timeout=1.0)
            with self._lock:
                self._close_proc_locked(proc)

        if self._ipc_server:
            try:
                self._ipc_server.stop()
            except Exception as e:
                logger.error(f"Error stopping IPC server: {e}", exc_info=True)
            finally:
                self._ipc_server = None

        if self.observer:
            try:
                self.observer.stop()
                self.observer.join()
            except Exception as e:
                logger.error(f"Error stopping observer: {e}", exc_info=True)
            finally:
                self.observer = None

        loop = self._event_loop
        if loop and loop.is_running():
            loop.call_soon_threadsafe(loop.stop)

        if self._execution_thread and self._execution_thread.is_alive():
            self._execution_thread.join(timeout=3.0)

        # Let an in-flight move finish before the session it uses is closed.
        executor, self._sort_executor = self._sort_executor, None
        if executor is not None:
            executor.shutdown(wait=True, cancel_futures=True)

        self._event_loop = None
        self._event_queue = None

        with self._lock:
            session = getattr(self, "_app_session", None)
            self._app_session = None

        if session:
            try:
                session.close()
            except Exception:
                logger.debug("Failed to close daemon app session", exc_info=True)

        self._shutdown_event.set()
        logger.info("Watchdog daemon stopped.")

    def wait_until_stopped(self, timeout: float | None = None) -> bool:
        """Wait until the daemon shutdown event is signaled."""
        return self._shutdown_event.wait(timeout=timeout)

    def trigger_recalculation(self):
        """Thread-safe and debounced trigger for sorting run."""
        with self._lock:
            if not self.is_running or self._move_ref_count > 0:
                return

            # Track the start time of the first event in a sequence
            now = time.time()
            first_event_time = getattr(self, "_first_event_time", None)
            if first_event_time is None:
                first_event_time = now
                self._first_event_time = first_event_time

            elapsed = now - first_event_time
            debounce_delay = getattr(self.settings, "DEBOUNCE_DELAY", 0.6)
            max_debounce_delay = getattr(self.settings, "MAX_DEBOUNCE_DELAY", 5.0)

            if elapsed >= max_debounce_delay:
                # Under continuous event traffic, if the max debounce delay has been reached,
                # we let the already scheduled timer execute rather than canceling and rescheduling it.
                # This guarantees that the run initiates and doesn't get starved by rapid events.
                return

            if self._state != DaemonState.RECALCULATING:
                self._transition_to(DaemonState.RECALCULATING)

            # Interrupt current run immediately by signaling active scoped run token
            if self._scoped_run_token is not None:
                self._scoped_run_token.set()
            if self._proc_cancel_event is not None:
                try:
                    self._proc_cancel_event.set()
                except Exception:
                    logger.debug("Failed to signal worker cancel event", exc_info=True)

            # Create a new scoped run token for the upcoming run without replacing daemon lifecycle token
            self._scoped_run_token = threading.Event()

            max_delay = max(0.0, max_debounce_delay - elapsed)
            delay = min(debounce_delay, max_delay)

            if self._debounce_timer:
                self._debounce_timer.cancel()

            self._debounce_timer = threading.Timer(
                delay, self._schedule_run, args=(self._scoped_run_token,)
            )
            self._debounce_timer.daemon = True
            self._debounce_timer.start()

    def _finish_recalculation_run(
        self,
        *,
        clear_recalc_flag: bool = False,
        completed_proc: Any = None,
        rerun_log_message: str,
    ) -> None:
        """Finalize a recalculation run under ``self._lock`` and trigger any queued rerun."""
        should_rerun = False
        with self._lock:
            if clear_recalc_flag:
                self._recalc_in_progress = False
            if completed_proc is not None:
                exitcode = None
                if id(completed_proc) not in self._closed_proc_ids:
                    with contextlib.suppress(ValueError, OSError):
                        exitcode = getattr(completed_proc, "exitcode", None)
                was_stopped = id(completed_proc) in self._stopped_proc_ids
                if exitcode is not None and exitcode != 0 and not was_stopped:
                    self._last_worker_error = (
                        f"Sorting worker process exited with code {exitcode}"
                    )
                self._close_proc_locked(completed_proc)
                if self._sorting_process is completed_proc:
                    self._sorting_process = None
                    self._proc_cancel_event = None

            if self.is_running and self._rerun_pending:
                self._rerun_pending = False
                should_rerun = True
            elif self._state == DaemonState.RECALCULATING:
                self._transition_to(DaemonState.RUNNING)

        if should_rerun:
            logger.info(rerun_log_message)
            self.trigger_recalculation()

    async def _run_recalculation_on_executor(
        self, cancel_event: threading.Event | None
    ) -> None:
        """Execute a debounced sorting run on ``_sort_executor`` when ``_event_loop`` is active."""
        event_to_pass = cancel_event if cancel_event is not None else threading.Event()
        try:
            await self._in_sort_thread(self._run_sorting_sync, event_to_pass)
        finally:
            self._finish_recalculation_run(
                clear_recalc_flag=True,
                rerun_log_message=(
                    "Active executor sorting run completed. Executing queued sorting run."
                ),
            )

    def _schedule_run(self, cancel_event):
        """Timer callback that routes sorting onto ``_sort_executor`` when active, or spawns a subprocess."""
        loop: asyncio.AbstractEventLoop | None = None
        should_spawn = False
        with self._lock:
            if not self.is_running or (
                cancel_event is not None and cancel_event.is_set()
            ):
                if (
                    self._state == DaemonState.RECALCULATING
                    and self._scoped_run_token is cancel_event
                ):
                    self._transition_to(DaemonState.RUNNING)
                return
            self._first_event_time = None

            if self._event_loop is not None and self._event_loop.is_running():
                if self._recalc_in_progress:
                    self._rerun_pending = True
                    logger.info(
                        "In-process sorting executor active; queueing subsequent run."
                    )
                    return
                self._recalc_in_progress = True
                self._rerun_pending = False
                loop = self._event_loop
            else:
                if self._spawn_in_progress or self._is_proc_alive_locked(
                    self._sorting_process
                ):
                    self._rerun_pending = True
                    logger.info(
                        "Background sorting worker process active; queueing subsequent run."
                    )
                    return

                should_spawn = True

        if should_spawn:
            self._spawn_sorting_process()
            return

        if loop is not None:
            try:
                loop.call_soon_threadsafe(
                    lambda: asyncio.create_task(
                        self._run_recalculation_on_executor(cancel_event)
                    )
                )
            except RuntimeError:
                with self._lock:
                    self._recalc_in_progress = False
                    if self._state == DaemonState.RECALCULATING:
                        self._transition_to(DaemonState.RUNNING)

    def _cleanup_stopped_process_unlocked(
        self, proc: Any, cancel_event: Any = None
    ) -> None:
        """Terminate, join, and close a worker subprocess stopped during startup outside ``self._lock``."""
        if cancel_event is not None:
            with contextlib.suppress(ValueError, OSError, RuntimeError):
                cancel_event.set()
        proc_was_alive = False
        with contextlib.suppress(ValueError, OSError):
            proc_was_alive = bool(proc.is_alive())
        if proc_was_alive:
            try:
                proc.terminate()
            except (ValueError, OSError) as e:
                logger.error(
                    f"Error terminating background worker process: {e}",
                    exc_info=True,
                )
                proc_was_alive = False
        if proc_was_alive:
            with contextlib.suppress(ValueError, OSError, RuntimeError):
                proc.join(timeout=3.0)
            need_kill = False
            with contextlib.suppress(ValueError, OSError):
                if proc.is_alive():
                    need_kill = True
                    proc.kill()
            if need_kill:
                with contextlib.suppress(ValueError, OSError, RuntimeError):
                    proc.join(timeout=1.0)
        else:
            with contextlib.suppress(ValueError, OSError, RuntimeError):
                proc.join(timeout=1.0)
        try:
            proc.close()
            with self._lock:
                self._closed_proc_ids.add(id(proc))
        except ValueError:
            logger.debug("Worker process handle already closed or still active")
        except OSError:
            logger.debug("OS error closing worker process handle", exc_info=True)

    def _spawn_sorting_process(self):
        """Spawn a process-isolated worker subprocess to execute the sorting routine."""
        with self._lock:
            if not self.is_running:
                return
            if self._spawn_in_progress or self._is_proc_alive_locked(
                self._sorting_process
            ):
                self._rerun_pending = True
                logger.info(
                    "Background sorting worker process active; queueing subsequent run."
                )
                return
            self._spawn_in_progress = True
            self._rerun_pending = False
            config_filepath = getattr(self.settings, "filepath", None)
            base_dir = self.base_dir

        proc: Any = None
        mp_cancel_event: Any = None
        stopped_during_spawn = False
        committed = False
        try:
            ctx = multiprocessing.get_context("spawn")
            mp_cancel_event = ctx.Event()
            proc = ctx.Process(
                target=_run_sorting_process_entry,
                args=(base_dir, config_filepath, mp_cancel_event),
                daemon=False,
            )
            proc.start()

            with self._lock:
                self._spawn_in_progress = False
                committed = True
                if not self.is_running:
                    self._stopped_proc_ids.add(id(proc))
                    stopped_during_spawn = True
                else:
                    self._proc_cancel_event = mp_cancel_event
                    self._sorting_process = proc
        finally:
            if not committed:
                with self._lock:
                    self._spawn_in_progress = False

        if stopped_during_spawn:
            self._cleanup_stopped_process_unlocked(proc, mp_cancel_event)
            return

        monitor_thread = threading.Thread(
            target=self._monitor_sorting_process, args=(proc,), daemon=True
        )
        monitor_thread.start()

    def _monitor_sorting_process(self, proc: Any):
        """Monitor the lifecycle of the worker subprocess and trigger queued runs upon completion."""
        already_closed = False
        with self._lock:
            already_closed = id(proc) in self._closed_proc_ids
        if not already_closed:
            with contextlib.suppress(ValueError, OSError, RuntimeError):
                proc.join()

        self._finish_recalculation_run(
            completed_proc=proc,
            rerun_log_message=(
                "Active sorting process completed. Executing queued sorting run."
            ),
        )

    def _run_sorting_sync(
        self,
        cancel_event,
        *,
        acquire_locks: bool = True,
        raise_on_error: bool = False,
    ):
        """Run the core synchronous sorting runner."""
        # Check if canceled before starting
        if cancel_event.is_set():
            with self._lock:
                if (
                    self._state == DaemonState.RECALCULATING
                    and self._scoped_run_token is cancel_event
                ):
                    self._transition_to(DaemonState.RUNNING)
            return

        logger.info("Executing background sorting run...")

        # Define the cancel check callback
        def cancel_check():
            return cancel_event.is_set() or self._is_cancelled()

        # Dynamic reload of settings
        self._reload_settings(log_error=True)

        app_session = None
        try:
            app_session = AppSession(self.settings, self.base_dir)
            pipeline = self._build_pipeline(app_session)

            from app.core.scanner import ScanFilter

            daemon_scan_filter = ScanFilter.from_settings(
                self.settings, base_dir=self.base_dir
            )

            # PHASE 1: Fast-Path (Deterministic Rules)
            if cancel_check():
                return
            files = self._scan_filtered_workspace(scan_filter=daemon_scan_filter)

            if not files:
                logger.info("No files found to organize.")
                return

            fast_path_plan, fast_outcome = self._plan_and_execute_phase(
                self._build_pipeline(app_session),
                files,
                acquire_locks=acquire_locks,
                fast_path_only=True,
                run_metadata_pass=True,
                cancel_check=cancel_check,
            )
            fast_path_moved_destinations: set[str] = set()

            if fast_outcome is not None:
                logger.info(f"Phase 1 (Fast-Path) completed: {fast_outcome.summary}")
                fast_path_moved_destinations = _extract_plan_destinations(
                    fast_path_plan, base_dir=self.base_dir
                )

            if cancel_check():
                return

            # REFRESH STATE: Refresh scanned directory state & update file paths in memory to prevent path corruption
            app_session.db.invalidate_cache()
            files = self._scan_filtered_workspace(scan_filter=daemon_scan_filter)

            if not files:
                logger.info("No remaining files to organize.")
                return

            # PHASE 2: Slow-Path (AI Classification & Clustering) via SortPipeline
            slow_path_plan = pipeline.plan(
                files,
                fast_path_only=False,
                run_metadata_pass=True,
                bypassed_items=fast_path_moved_destinations,
                cancel_check=cancel_check,
            )

            if cancel_check():
                return

            if not slow_path_plan:
                logger.info("No AI sorting actions needed.")
                return

            exec_kwargs: dict[str, Any] = {}
            if not acquire_locks:
                exec_kwargs["acquire_locks"] = False
            raw_ambig = (
                str(
                    getattr(self.settings, "AMBIGUOUS_ROUTING_POLICY", "hold_in_place")
                    or "hold_in_place"
                )
                .strip()
                .lower()
            )
            exec_kwargs["ambiguous_routing_policy"] = (
                "move_to_folder" if raw_ambig == "move_to_folder" else "hold_in_place"
            )
            slow_outcome = pipeline.execute(
                slow_path_plan,
                move_context=self.scoped_move_phase,
                **exec_kwargs,
            )
            held_count = len(getattr(slow_outcome, "held", None) or [])
            pending_review = 0
            if (
                app_session is not None
                and getattr(app_session, "db", None) is not None
                and hasattr(app_session.db, "count_pending_review_items")
            ):
                with contextlib.suppress(OSError, RuntimeError, ValueError):
                    pending_review = int(
                        app_session.db.count_pending_review_items(self.base_dir)
                    )
            if held_count > 0:
                self._record_activity(
                    "held",
                    self.base_dir,
                    f"Slow-path AI held {held_count} ambiguous file(s) in place "
                    f"({pending_review} pending review).",
                )
            logger.info(
                f"Phase 2 (Slow-Path AI) completed successfully: {slow_outcome.summary} "
                f"(held={held_count}, pending_review={pending_review})"
            )

        except Exception as e:
            self._record_worker_error(e)
            self._record_activity(
                "error",
                self.base_dir,
                f"Watchdog execution failed: {type(e).__name__}: {e}",
            )
            folder_name = os.path.basename(self.base_dir) or self.base_dir
            self._notify_desktop_alert(
                "Sortify Daemon Worker Error",
                f"{folder_name}: watchdog execution failed ({type(e).__name__}: {e})",
                severity="error",
                event_type="worker_error",
            )
            logger.error(
                f"Error during continuous watchdog execution run: {e}", exc_info=True
            )
            if raise_on_error:
                raise
        finally:
            with self._lock:
                if (
                    self._state == DaemonState.RECALCULATING
                    and self._scoped_run_token is cancel_event
                ):
                    self._transition_to(DaemonState.RUNNING)
            if app_session:
                app_session.close()


_PROTECTED_SYSTEM_ROOTS_POSIX: frozenset[str] = frozenset(
    {
        "/",
        "/bin",
        "/boot",
        "/dev",
        "/etc",
        "/lib",
        "/lib64",
        "/proc",
        "/sbin",
        "/sys",
        "/usr",
        "/system",
        "/library",
    }
)


def _is_same_or_subpath(candidate: str, root: str) -> bool:
    """Return True if candidate equals root or is located inside root."""
    norm_cand = os.path.normcase(os.path.abspath(candidate))
    norm_root = os.path.normcase(os.path.abspath(root))
    try:
        return os.path.commonpath([norm_cand, norm_root]) == norm_root
    except ValueError:
        return False


def validate_watch_directory(path: str, settings: Any | None = None) -> str:
    """Validate and resolve a directory path for watchdog daemon monitoring.

    Rejects missing paths, non-directories, filesystem roots, protected OS roots,
    and any path equal to or nested inside ``settings.PROTECTED_PATHS``.
    """
    if not isinstance(path, str) or not path.strip():
        raise ValueError("Target directory path cannot be empty.")
    raw = path.strip()
    if "\x00" in raw:
        raise ValueError("Target directory path cannot contain null bytes.")
    if any(ch in raw for ch in ("*", "?", "[", "]")):
        raise ValueError(
            f"Wildcard characters are not allowed in watched directory path: '{raw}'"
        )

    from pathlib import Path

    resolved_path = Path(os.path.expanduser(raw)).resolve()
    if not resolved_path.exists() or not resolved_path.is_dir():
        raise ValueError(
            f"Target directory '{raw}' does not exist or is not a directory."
        )

    if resolved_path == resolved_path.parent:
        raise ValueError(f"Refusing to watch filesystem root '{resolved_path}'.")

    resolved_str = str(resolved_path)
    norm_lower = os.path.normcase(resolved_str).rstrip("\\/")
    if sys.platform == "win32":
        win_sys = os.environ.get("SystemRoot", r"C:\Windows")
        win_prog = os.environ.get("ProgramFiles", r"C:\Program Files")
        win_prog86 = os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")
        for sys_root in (win_sys, win_prog, win_prog86):
            if sys_root and _is_same_or_subpath(resolved_str, sys_root):
                raise ValueError(
                    f"Refusing to watch protected system directory '{resolved_str}'."
                )
    else:
        for sys_root in _PROTECTED_SYSTEM_ROOTS_POSIX:
            if sys_root == "/":
                continue
            if norm_lower == sys_root or norm_lower.startswith(sys_root + "/"):
                raise ValueError(
                    f"Refusing to watch protected system directory '{resolved_str}'."
                )

    protected_paths = (
        getattr(settings, "PROTECTED_PATHS", None) if settings is not None else None
    )
    if isinstance(protected_paths, (list, tuple, set)):
        for prot in protected_paths:
            if not isinstance(prot, str) or not prot.strip():
                continue
            prot_resolved = str(Path(os.path.expanduser(prot.strip())).resolve())
            if _is_same_or_subpath(resolved_str, prot_resolved):
                raise ValueError(
                    f"Refusing to watch protected path '{resolved_str}' (matched PROTECTED_PATHS entry '{prot}')."
                )

    return resolved_str


_MAX_STARTUP_STDERR_BYTES = 4096
_MAX_BATCH_CONCURRENCY = 16


@dataclass
class _PendingDaemonLaunch:
    """In-flight detached daemon process tracked during concurrent batch startup."""

    idx: int
    base_dir: str
    proc: Any
    stderr_path: str
    deadline: float


def _cleanup_stderr_file(stderr_path: str) -> None:
    """Best-effort unlink of a temporary startup stderr capture file."""
    with contextlib.suppress(OSError):
        os.unlink(stderr_path)


def _has_settings_source_arg(extra_args: list[str] | None) -> bool:
    """Return True if extra_args already provides --settings-file or --profile."""
    if not extra_args:
        return False
    for arg in extra_args:
        if arg == "--":
            break
        if arg in ("--settings-file", "--profile") or arg.startswith(
            ("--settings-file=", "--profile=")
        ):
            return True
    return False


def _read_bounded_stderr(path: str, max_bytes: int = _MAX_STARTUP_STDERR_BYTES) -> str:
    """Read up to the last ``max_bytes`` of a startup stderr capture file."""
    try:
        with open(path, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            if size <= 0:
                return ""
            start = max(0, size - max_bytes)
            fh.seek(start)
            raw = fh.read(max_bytes)
    except OSError:
        return ""
    text = raw.decode("utf-8", errors="replace").strip()
    if start > 0 and text:
        return f"...{text}"
    return text


def _build_detached_daemon_command(
    resolved_dir: str,
    settings: Any | None = None,
    *,
    extra_args: list[str] | None = None,
) -> list[str]:
    """Assemble the CLI command for spawning a detached foreground daemon."""
    from app.core.path_utils import is_packaged

    if is_packaged():
        cmd: list[str] = [sys.executable]
    else:
        cmd = [sys.executable, "-m", "app.main"]

    cmd.extend(["daemon", "start", "--foreground", resolved_dir])

    if settings is not None and not _has_settings_source_arg(extra_args):
        settings_fp = getattr(settings, "filepath", None)
        if isinstance(settings_fp, str) and settings_fp and os.path.isfile(settings_fp):
            cmd.extend(["--settings-file", settings_fp])

    if extra_args:
        cmd.extend(extra_args)

    return cmd


def _launch_detached_daemon_process(
    resolved_dir: str,
    settings: Any | None = None,
    *,
    extra_args: list[str] | None = None,
) -> tuple[Any, str]:
    """Launch a detached daemon subprocess with a temporary stderr capture file."""
    import subprocess
    import tempfile

    cmd = _build_detached_daemon_command(resolved_dir, settings, extra_args=extra_args)

    stderr_file = tempfile.NamedTemporaryFile(
        mode="w+b",
        prefix="autosorter-daemon-stderr-",
        suffix=".log",
        delete=False,
    )
    stderr_path = stderr_file.name

    popen_kwargs: dict[str, Any] = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": stderr_file,
        "close_fds": True,
    }
    if sys.platform == "win32":
        detached = getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
        new_group = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
        popen_kwargs["creationflags"] = detached | new_group
    else:
        popen_kwargs["start_new_session"] = True

    try:
        proc = subprocess.Popen(cmd, **popen_kwargs)
    except BaseException:
        with contextlib.suppress(OSError):
            stderr_file.close()
        _cleanup_stderr_file(stderr_path)
        raise
    finally:
        with contextlib.suppress(OSError):
            stderr_file.close()

    return proc, stderr_path


def _format_premature_exit_error(
    resolved_dir: str,
    exit_code: int,
    stderr_path: str,
) -> str:
    """Read bounded stderr, unlink temp file, and format premature-exit error text."""
    stderr_excerpt = _read_bounded_stderr(stderr_path)
    _cleanup_stderr_file(stderr_path)
    detail = f" Stderr: {stderr_excerpt}" if stderr_excerpt else ""
    return f"Detached daemon process exited prematurely (exit code {exit_code}) for '{resolved_dir}'.{detail}"


def _format_startup_timeout_error(resolved_dir: str, stderr_path: str) -> str:
    """Read bounded stderr, unlink temp file, and format startup-timeout error text."""
    stderr_excerpt = _read_bounded_stderr(stderr_path)
    _cleanup_stderr_file(stderr_path)
    detail = f" Stderr: {stderr_excerpt}" if stderr_excerpt else ""
    return (
        f"Timed out waiting for detached daemon to start for '{resolved_dir}'.{detail}"
    )


def _terminate_timed_out_daemon(
    proc: Any,
    resolved_dir: str,
    stderr_path: str,
) -> str:
    """Terminate a timed-out detached daemon process, clean up stderr, and return error text."""
    import subprocess

    with contextlib.suppress(OSError):
        proc.terminate()
    with contextlib.suppress(subprocess.TimeoutExpired, OSError):
        proc.wait(timeout=1.0)
    return _format_startup_timeout_error(resolved_dir, stderr_path)


def spawn_detached_daemon(
    target_dir: str,
    settings: Any | None = None,
    *,
    extra_args: list[str] | None = None,
    startup_timeout: float = 10.0,
) -> dict[str, Any]:
    """Spawn an isolated detached ContinuousWatchdogDaemon process for target_dir."""
    from app.core.ipc import is_process_alive, read_pid_file

    resolved_dir = validate_watch_directory(target_dir, settings)

    existing_info = read_pid_file(resolved_dir)
    if existing_info:
        existing_pid = existing_info.get("pid")
        if isinstance(existing_pid, int) and is_process_alive(existing_pid):
            raise RuntimeError(
                f"Daemon is already running for directory '{resolved_dir}' (PID: {existing_pid})."
            )

    proc, stderr_path = _launch_detached_daemon_process(
        resolved_dir, settings, extra_args=extra_args
    )

    try:
        deadline = time.monotonic() + max(1.0, float(startup_timeout))
        while time.monotonic() < deadline:
            exit_code = proc.poll()
            if exit_code is not None:
                raise RuntimeError(
                    _format_premature_exit_error(resolved_dir, exit_code, stderr_path)
                )
            pid_info = read_pid_file(resolved_dir)
            if pid_info:
                pid = pid_info.get("pid")
                if isinstance(pid, int) and is_process_alive(pid):
                    _cleanup_stderr_file(stderr_path)
                    return {
                        "status": "started",
                        "pid": pid,
                        "base_dir": resolved_dir,
                        "socket_path": pid_info.get("socket_path"),
                    }
            time.sleep(0.05)

        raise RuntimeError(_terminate_timed_out_daemon(proc, resolved_dir, stderr_path))
    finally:
        _cleanup_stderr_file(stderr_path)


_DEFAULT_SPAWN_DETACHED_DAEMON = spawn_detached_daemon


def start_daemon(settings: AppSettings, base_dir: str | None = None):
    """Start the persistent directory-watching daemon service."""
    import signal

    if not base_dir or not str(base_dir).strip():
        raise ValueError(
            "An explicit target directory is required to start the daemon."
        )

    validated_dir = validate_watch_directory(str(base_dir), settings)
    daemon = ContinuousWatchdogDaemon(settings, validated_dir)

    prev_sigterm = None
    installed_sigterm = False
    if threading.current_thread() is threading.main_thread() and hasattr(
        signal, "SIGTERM"
    ):

        def _handle_sigterm(_signum: int, _frame: Any) -> None:
            daemon.stop()

        with contextlib.suppress(ValueError, OSError):
            prev_sigterm = signal.signal(signal.SIGTERM, _handle_sigterm)
            installed_sigterm = True

    daemon.start()

    # Wait cleanly on the shutdown event so IPC stop / SIGTERM exits immediately.
    try:
        while not daemon.wait_until_stopped(timeout=0.5):
            if not daemon.is_running:
                break
    except (KeyboardInterrupt, SystemExit):
        daemon.stop()
    finally:
        if daemon.is_running:
            daemon.stop()
        if installed_sigterm and prev_sigterm is not None:
            with contextlib.suppress(ValueError, OSError):
                signal.signal(signal.SIGTERM, prev_sigterm)


def resolve_watch_directories(settings: Any | None) -> list[str]:
    """Return deduplicated normalized directory paths configured in WATCH_DIRECTORIES."""
    from app.core.ipc import normalize_watch_path

    if settings is None:
        return []
    configured = getattr(settings, "WATCH_DIRECTORIES", None)
    if not isinstance(configured, (list, tuple, set)):
        return []

    seen: set[str] = set()
    resolved: list[str] = []
    for raw_path in configured:
        if not isinstance(raw_path, str) or not raw_path.strip():
            continue
        norm = normalize_watch_path(raw_path.strip())
        key = os.path.normcase(norm)
        if key not in seen:
            seen.add(key)
            resolved.append(norm)
    return resolved


_BATCH_STATUS_SUCCESS: str = "success"
_BATCH_STATUS_PARTIAL_SUCCESS: str = "partial_success"
_BATCH_STATUS_FAILED: str = "failed"


def _summarize_batch_status(
    succeeded: int,
    skipped: int,
    failed: int,
    total: int,
    *,
    partial_progress: int = 0,
) -> str:
    if total == 0 or failed <= 0:
        return _BATCH_STATUS_SUCCESS
    if succeeded > 0 or skipped > 0 or partial_progress > 0:
        return _BATCH_STATUS_PARTIAL_SUCCESS
    return _BATCH_STATUS_FAILED


def _format_ledger_retry_hint(session_id: str | None = None) -> str:
    """Format a ledger retry recovery hint matching the CLI batch outcome contract."""
    target = f"--session-id {session_id}" if session_id else "--latest"
    return f"Run 'sortify ledger retry {target}' to retry failed moves."


def start_all_daemons(
    settings: Any,
    *,
    extra_args: list[str] | None = None,
    startup_timeout: float = 10.0,
) -> dict[str, Any]:
    """Idempotently start isolated detached watchers for all configured WATCH_DIRECTORIES."""
    import subprocess

    from app.core.ipc import is_process_alive, read_pid_file

    watch_dirs = resolve_watch_directories(settings)
    slot_results: list[dict[str, Any] | None] = [None] * len(watch_dirs)
    pending: list[tuple[int, str]] = []
    started = 0
    skipped = 0
    failed = 0

    for idx, raw_dir in enumerate(watch_dirs):
        try:
            validated_dir = validate_watch_directory(raw_dir, settings)
        except ValueError as err:
            failed += 1
            slot_results[idx] = {
                "base_dir": raw_dir,
                "status": "failed",
                "error": str(err),
            }
            continue

        existing_info = read_pid_file(validated_dir)
        if existing_info:
            existing_pid = existing_info.get("pid")
            if isinstance(existing_pid, int) and is_process_alive(existing_pid):
                skipped += 1
                slot_results[idx] = {
                    "base_dir": validated_dir,
                    "status": "skipped",
                    "reason": "already_running",
                    "pid": existing_pid,
                    "socket_path": existing_info.get("socket_path"),
                }
                continue

        pending.append((idx, validated_dir))

    if pending:
        if spawn_detached_daemon is not _DEFAULT_SPAWN_DETACHED_DAEMON:
            # Preserve compatibility with tests that monkeypatch spawn_detached_daemon.
            max_workers = min(len(pending), _MAX_BATCH_CONCURRENCY)
            with concurrent.futures.ThreadPoolExecutor(
                max_workers=max_workers
            ) as executor:
                future_map = {
                    executor.submit(
                        spawn_detached_daemon,
                        validated_dir,
                        settings,
                        extra_args=extra_args,
                        startup_timeout=startup_timeout,
                    ): (idx, validated_dir)
                    for idx, validated_dir in pending
                }
                for future, (idx, validated_dir) in future_map.items():
                    try:
                        info = future.result()
                        started += 1
                        slot_results[idx] = {
                            "base_dir": str(info.get("base_dir", validated_dir)),
                            "status": "started",
                            "pid": info.get("pid"),
                            "socket_path": info.get("socket_path"),
                        }
                    except (ValueError, RuntimeError, OSError) as err:
                        failed += 1
                        slot_results[idx] = {
                            "base_dir": validated_dir,
                            "status": "failed",
                            "error": str(err),
                        }
        else:
            timeout_s = max(1.0, float(startup_timeout))
            queue: deque[tuple[int, str]] = deque(pending)
            in_flight: list[_PendingDaemonLaunch] = []

            def _refill_in_flight() -> None:
                nonlocal failed
                while queue and len(in_flight) < _MAX_BATCH_CONCURRENCY:
                    idx, validated_dir = queue.popleft()
                    try:
                        proc, stderr_path = _launch_detached_daemon_process(
                            validated_dir, settings, extra_args=extra_args
                        )
                    except (ValueError, RuntimeError, OSError) as err:
                        failed += 1
                        slot_results[idx] = {
                            "base_dir": validated_dir,
                            "status": "failed",
                            "error": str(err),
                        }
                        continue
                    in_flight.append(
                        _PendingDaemonLaunch(
                            idx=idx,
                            base_dir=validated_dir,
                            proc=proc,
                            stderr_path=stderr_path,
                            deadline=time.monotonic() + timeout_s,
                        )
                    )

            try:
                _refill_in_flight()
                while in_flight:
                    now = time.monotonic()
                    still_pending: list[_PendingDaemonLaunch] = []
                    timed_out: list[_PendingDaemonLaunch] = []

                    for entry in in_flight:
                        exit_code = entry.proc.poll()
                        if exit_code is not None:
                            failed += 1
                            slot_results[entry.idx] = {
                                "base_dir": entry.base_dir,
                                "status": "failed",
                                "error": _format_premature_exit_error(
                                    entry.base_dir, exit_code, entry.stderr_path
                                ),
                            }
                            continue

                        pid_info = read_pid_file(entry.base_dir)
                        if pid_info:
                            pid = pid_info.get("pid")
                            if isinstance(pid, int) and is_process_alive(pid):
                                _cleanup_stderr_file(entry.stderr_path)
                                started += 1
                                slot_results[entry.idx] = {
                                    "base_dir": entry.base_dir,
                                    "status": "started",
                                    "pid": pid,
                                    "socket_path": pid_info.get("socket_path"),
                                }
                                continue

                        if now >= entry.deadline:
                            timed_out.append(entry)
                        else:
                            still_pending.append(entry)

                    if timed_out:
                        for entry in timed_out:
                            with contextlib.suppress(OSError):
                                entry.proc.terminate()
                        for entry in timed_out:
                            with contextlib.suppress(
                                subprocess.TimeoutExpired, OSError
                            ):
                                entry.proc.wait(timeout=1.0)
                            failed += 1
                            slot_results[entry.idx] = {
                                "base_dir": entry.base_dir,
                                "status": "failed",
                                "error": _format_startup_timeout_error(
                                    entry.base_dir, entry.stderr_path
                                ),
                            }

                    in_flight = still_pending
                    _refill_in_flight()
                    if in_flight:
                        time.sleep(0.05)
            finally:
                for entry in in_flight:
                    _cleanup_stderr_file(entry.stderr_path)

    results = [item for item in slot_results if item is not None]
    return {
        "action": "start",
        "status": _summarize_batch_status(started, skipped, failed, len(results)),
        "total": len(results),
        "succeeded": started,
        "skipped": skipped,
        "failed": failed,
        "results": results,
    }


def control_all_daemons(
    action: str,
    settings: Any | None = None,
    *,
    timeout: float = 2.0,
) -> dict[str, Any]:
    """Send a lifecycle IPC action (stop, pause, resume) across all active/configured daemons."""
    from app.core.ipc import (
        _send_batch_ipc_commands,
        list_active_daemons,
        normalize_watch_path,
    )

    if action not in {"stop", "pause", "resume"}:
        raise ValueError(
            f"Unsupported batch control action '{action}'. Expected one of: stop, pause, resume."
        )

    active = list_active_daemons(prune_stale=True)
    active_by_key: dict[str, dict[str, Any]] = {}
    ordered_targets: list[str] = []
    seen_keys: set[str] = set()

    for entry in active:
        base_dir = entry.get("base_dir")
        if isinstance(base_dir, str) and base_dir:
            norm = normalize_watch_path(base_dir)
            key = os.path.normcase(norm)
            active_by_key[key] = entry
            if key not in seen_keys:
                seen_keys.add(key)
                ordered_targets.append(norm)

    for folder in resolve_watch_directories(settings):
        key = os.path.normcase(folder)
        if key not in seen_keys:
            seen_keys.add(key)
            ordered_targets.append(folder)

    slot_results: list[dict[str, Any] | None] = [None] * len(ordered_targets)
    active_dispatch: list[tuple[int, str, dict[str, Any]]] = []
    succeeded = 0
    skipped = 0
    failed = 0

    for idx, folder in enumerate(ordered_targets):
        key = os.path.normcase(folder)
        entry = active_by_key.get(key)
        if entry is None:
            skipped += 1
            slot_results[idx] = {
                "base_dir": folder,
                "status": "skipped",
                "reason": "not_running",
            }
            continue
        active_dispatch.append((idx, folder, entry))

    if active_dispatch:
        outcomes = asyncio.run(
            _send_batch_ipc_commands(
                [(folder, entry) for _, folder, entry in active_dispatch],
                action,
                timeout=timeout,
                return_exceptions=True,
            )
        )
        for (idx, folder, entry), outcome in zip(
            active_dispatch, outcomes, strict=True
        ):
            pid = entry.get("pid")
            if isinstance(outcome, (TimeoutError, OSError, RuntimeError, ValueError)):
                failed += 1
                slot_results[idx] = {
                    "base_dir": folder,
                    "status": "failed",
                    "pid": pid,
                    "error": str(outcome),
                }
            elif isinstance(outcome, BaseException):
                raise outcome
            else:
                succeeded += 1
                item: dict[str, Any] = {
                    "base_dir": folder,
                    "status": str(outcome.get("status", "ok")),
                    "pid": pid,
                }
                if "message" in outcome:
                    item["message"] = outcome["message"]
                slot_results[idx] = item

    results = [item for item in slot_results if item is not None]
    return {
        "action": action,
        "status": _summarize_batch_status(succeeded, skipped, failed, len(results)),
        "total": len(results),
        "succeeded": succeeded,
        "skipped": skipped,
        "failed": failed,
        "results": results,
    }


def run_all_watch_directories(
    settings: Any,
    *,
    dry_run: bool = False,
    flush_trash: bool = False,
    lock_timeout: float = 0.0,
) -> dict[str, Any]:
    """Execute a single bounded sorting pass across all directories in WATCH_DIRECTORIES.

    Honors per-folder ``FolderLock`` concurrency guards and per-folder scoped rules
    (``resolve_scoped_settings``), isolating failures so one folder cannot abort others.
    """
    from app.core.folder_lock import FolderBusyError, FolderLock

    watch_dirs = resolve_watch_directories(settings)
    results: list[dict[str, Any]] = []
    succeeded = 0
    skipped = 0
    failed = 0
    partial_progress = 0
    total_quarantined = 0
    failed_move_session_ids: list[str | None] = []

    def _record_sweep_journal(
        target_dir: str,
        outcome: str,
        reason: str,
    ) -> None:
        if dry_run:
            return
        DaemonActivityJournal(target_dir).append(
            {
                "timestamp": datetime.now(UTC).isoformat(timespec="seconds"),
                "outcome": outcome,
                "file_path": target_dir,
                "reason": reason,
            }
        )

    for raw_dir in watch_dirs:
        try:
            validated_dir = validate_watch_directory(raw_dir, settings)
        except ValueError as err:
            failed += 1
            results.append(
                {
                    "base_dir": raw_dir,
                    "status": "failed",
                    "error": str(err),
                }
            )
            _record_sweep_journal(
                raw_dir,
                "failed",
                f"Scheduled sweep validation failed: {err}",
            )
            continue

        app_session: AppSession | None = None
        try:
            with FolderLock(validated_dir, timeout=lock_timeout):
                scoped_settings = resolve_scoped_settings(settings, validated_dir)
                app_session = AppSession(scoped_settings, base_dir=validated_dir)
                pipeline = SortPipeline(app_session)
                plan = pipeline.plan()

                if dry_run:
                    succeeded += 1
                    results.append(
                        {
                            "base_dir": validated_dir,
                            "status": "dry_run",
                            "planned_groups": len(plan)
                            if isinstance(plan, dict)
                            else 0,
                        }
                    )
                elif not plan:
                    succeeded += 1
                    results.append(
                        {
                            "base_dir": validated_dir,
                            "status": "ok",
                            "moved_count": 0,
                            "quarantined_count": 0,
                            "held_count": 0,
                            "pending_review_count": (
                                int(
                                    app_session.db.count_pending_review_items(
                                        validated_dir
                                    )
                                )
                                if app_session is not None
                                and getattr(app_session, "db", None) is not None
                                and hasattr(
                                    app_session.db, "count_pending_review_items"
                                )
                                else 0
                            ),
                            "staged_count": 0,
                            "trashed_count": 0,
                            "failed_count": 0,
                            "message": "No files found to organize.",
                        }
                    )
                    _record_sweep_journal(
                        validated_dir,
                        "sweep",
                        "Scheduled sweep: no files found to organize.",
                    )
                else:
                    raw_sweep_ambig = (
                        str(
                            getattr(
                                settings, "AMBIGUOUS_ROUTING_POLICY", "hold_in_place"
                            )
                            or "hold_in_place"
                        )
                        .strip()
                        .lower()
                    )
                    sweep_ambig_policy = (
                        "move_to_folder"
                        if raw_sweep_ambig == "move_to_folder"
                        else "hold_in_place"
                    )
                    outcome = pipeline.execute(
                        plan,
                        flush_trash=flush_trash,
                        acquire_locks=False,
                        ambiguous_routing_policy=sweep_ambig_policy,
                    )
                    moved_count = len(outcome.moved)
                    quarantined_count = len(outcome.quarantined)
                    held_items = list(getattr(outcome, "held", None) or [])
                    held_count = len(held_items)
                    staged_count = len(outcome.staged)
                    trashed_count = len(outcome.trashed)
                    failed_count = len(outcome.failed)
                    total_quarantined += quarantined_count
                    pending_review_count = (
                        int(app_session.db.count_pending_review_items(validated_dir))
                        if app_session is not None
                        and getattr(app_session, "db", None) is not None
                        and hasattr(app_session.db, "count_pending_review_items")
                        else held_count
                    )
                    session_id = getattr(outcome, "session_id", None) or (
                        (outcome.summary or {}).get("session_id")
                        if isinstance(outcome.summary, dict)
                        else None
                    )
                    if failed_count > 0:
                        failed += 1
                        has_progress = (
                            moved_count
                            + quarantined_count
                            + staged_count
                            + trashed_count
                        ) > 0
                        if has_progress:
                            partial_progress += 1
                        folder_status = "partial" if has_progress else "failed"
                        failed_move_session_ids.append(session_id)
                        journal_outcome = "failed"
                    elif quarantined_count > 0:
                        succeeded += 1
                        folder_status = "ok"
                        journal_outcome = "quarantined"
                    else:
                        succeeded += 1
                        folder_status = "ok"
                        journal_outcome = "sweep"
                    folder_entry: dict[str, Any] = {
                        "base_dir": validated_dir,
                        "status": folder_status,
                        "session_id": session_id,
                        "moved_count": moved_count,
                        "quarantined_count": quarantined_count,
                        "held_count": held_count,
                        "held_for_review": held_items,
                        "pending_review_count": pending_review_count,
                        "staged_count": staged_count,
                        "trashed_count": trashed_count,
                        "failed_count": failed_count,
                    }
                    if failed_count > 0:
                        folder_entry["recovery_hint"] = _format_ledger_retry_hint(
                            session_id
                        )
                    results.append(folder_entry)
                    _record_sweep_journal(
                        validated_dir,
                        journal_outcome,
                        (
                            f"Scheduled sweep ({folder_status}): "
                            f"{moved_count} moved, {quarantined_count} quarantined, "
                            f"{held_count} held for review ({pending_review_count} pending), "
                            f"{failed_count} failed."
                        ),
                    )
        except FolderBusyError as err:
            skipped += 1
            results.append(
                {
                    "base_dir": validated_dir,
                    "status": "skipped",
                    "reason": "folder_locked",
                    "error": str(err),
                }
            )
            _record_sweep_journal(
                validated_dir,
                "skipped",
                f"Scheduled sweep skipped (folder locked): {err}",
            )
        except (OSError, RuntimeError, ValueError) as err:
            failed += 1
            results.append(
                {
                    "base_dir": validated_dir,
                    "status": "failed",
                    "error": str(err),
                }
            )
            _record_sweep_journal(
                validated_dir,
                "failed",
                f"Scheduled sweep error: {type(err).__name__}: {err}",
            )
        finally:
            if app_session is not None:
                app_session.close()

    if not dry_run and (failed > 0 or total_quarantined > 0):
        alert_parts: list[str] = []
        if failed > 0:
            alert_parts.append(f"{failed} failed folder(s)")
        if total_quarantined > 0:
            alert_parts.append(f"{total_quarantined} quarantined file(s)")
        summary_msg = (
            f"Scheduled sweep finished with {', '.join(alert_parts)} "
            f"across {len(results)} watched folder(s)."
        )
        dispatch_desktop_notification(
            "Sortify Scheduled Sweep Alert",
            summary_msg,
            severity="error" if failed > 0 else "warning",
            settings=settings,
            folder=None,
            event_type="scheduled_sweep",
        )

    payload: dict[str, Any] = {
        "action": "run-all",
        "dry_run": dry_run,
        "status": _summarize_batch_status(
            succeeded,
            skipped,
            failed,
            len(results),
            partial_progress=partial_progress,
        ),
        "total": len(results),
        "succeeded": succeeded,
        "skipped": skipped,
        "failed": failed,
        "results": results,
    }
    if failed_move_session_ids:
        unique_failed_sessions = {sid for sid in failed_move_session_ids if sid}
        top_session_id = (
            next(iter(unique_failed_sessions))
            if len(unique_failed_sessions) == 1
            and all(bool(sid) for sid in failed_move_session_ids)
            else None
        )
        payload["recovery_hint"] = _format_ledger_retry_hint(top_session_id)
    return payload
