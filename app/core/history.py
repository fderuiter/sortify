"""Session history, lifecycle state machine, and reverse-replay undo (ADR 0006)."""

import contextlib
import csv
import json
import logging
import os
import time
import uuid
from collections.abc import Callable, Collection, Generator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from app.core.db_conn import DB_ERRORS, filepath_where_clause, get_db_connection
from app.core.exceptions import (
    InvalidStateTransitionError,
    PartialMoveError,
    SortifyBaseError,
)
from app.core.lifecycle import LifecycleTelemetryMixin
from app.core.migrations import (
    Migration,
    _is_migrated_in_scope,
    _mark_migrated_in_scope,
    add_missing_columns,
    migrate,
)
from app.core.moves import (
    EXPORTED_TO_TRASH,
    FAILED,
    INTENT,
    Move,
    MoveLedger,
    _flush_db_batch_updates,
    _migrate_moves_dst_index,
    _migrate_moves_pending_state_index,
    _migrate_session_summary_meta,
    _read_legacy_moves_for_session,
    migrate_add_moves,
    migrate_import_legacy_moves,
    migrate_moves_exported_to_trash,
    session_summary_dicts,
)
from app.core.path_utils import RunScopedPathResolver, safe_relpath

UNDO_BATCH_SIZE = 50
_ACTIVE_RUNTIME_SETTINGS: ContextVar[Any] = ContextVar(
    "_ACTIVE_RUNTIME_SETTINGS", default=None
)

# Valid session lifecycle statuses
ACTIVE = "active"
COMPLETED = "completed"
CANCELLED = "cancelled"
ROLLED_BACK = "rolled_back"
PARTIALLY_ROLLED_BACK = "partially_rolled_back"
FAILED_STATUS = "failed"
ABANDONED = "abandoned"
UNCOMMITTED = "uncommitted"

# Explicit transition matrix: current_status -> set of allowed target statuses
TRANSITION_MATRIX: dict[str, set[str]] = {
    ACTIVE: {
        ACTIVE,
        COMPLETED,
        CANCELLED,
        ROLLED_BACK,
        PARTIALLY_ROLLED_BACK,
        FAILED_STATUS,
        ABANDONED,
    },
    COMPLETED: {
        COMPLETED,
        ROLLED_BACK,
        PARTIALLY_ROLLED_BACK,
        FAILED_STATUS,
        ABANDONED,
    },
    CANCELLED: {
        CANCELLED,
        ROLLED_BACK,
        PARTIALLY_ROLLED_BACK,
        FAILED_STATUS,
        ABANDONED,
    },
    PARTIALLY_ROLLED_BACK: {
        PARTIALLY_ROLLED_BACK,
        ROLLED_BACK,
        FAILED_STATUS,
        ABANDONED,
    },
    FAILED_STATUS: {
        FAILED_STATUS,
        ROLLED_BACK,
        PARTIALLY_ROLLED_BACK,
        ABANDONED,
        ACTIVE,
        COMPLETED,
    },
    ABANDONED: {
        ABANDONED,
        ROLLED_BACK,
        PARTIALLY_ROLLED_BACK,
        FAILED_STATUS,
    },
    ROLLED_BACK: {
        # Terminal state: only idempotent self-transition is permitted
        ROLLED_BACK,
    },
    UNCOMMITTED: {
        UNCOMMITTED,
        COMPLETED,
        ROLLED_BACK,
        PARTIALLY_ROLLED_BACK,
        FAILED_STATUS,
        ABANDONED,
    },
}


def _ensure_lifecycle_audit_schema(conn) -> None:
    """Ensure the session lifecycle audit ledger exists."""
    conn.execute("""
        CREATE TABLE IF NOT EXISTS session_lifecycle_audit (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            session_id TEXT NOT NULL,
            previous_status TEXT,
            new_status TEXT NOT NULL,
            timestamp REAL NOT NULL,
            error_details TEXT,
            metadata TEXT
        )
    """)
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_session_lifecycle_audit_sid ON session_lifecycle_audit (session_id)"
    )


class SessionStateMachine(LifecycleTelemetryMixin):
    """Enforces lifecycle transition rules and records structured audit and telemetry events."""

    CANCELLED = CANCELLED

    def __init__(self, db_path: str | None = None):
        self.db_path = db_path

    @staticmethod
    def validate_transition(current_status: str | None, new_status: str) -> None:
        """Validate whether a status transition is permitted by the explicit transition matrix.

        Raises InvalidStateTransitionError if the transition is disallowed.
        Executes within microseconds (<5ms constraint).
        """
        curr = (current_status or ACTIVE).lower()
        target = new_status.lower()

        allowed = TRANSITION_MATRIX.get(curr)
        if allowed is None or target not in allowed:
            raise InvalidStateTransitionError(
                f"Invalid session lifecycle transition from '{curr}' to '{target}'. "
                f"Allowed transitions from '{curr}': {sorted(allowed) if allowed else []}"
            )

    def transition(
        self,
        session_id: str,
        new_status: str,
        conn=None,
        *,
        error_details: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> tuple[str, str]:
        """Atomically validate and execute a session status transition in the database.

        Records audit logs and structured telemetry events.
        Returns (previous_status, new_status).
        """
        if conn is None:
            if not self.db_path:
                raise ValueError(
                    "db_path or an active SQLite connection must be provided to transition session status."
                )
            managed_conn = get_db_connection(self.db_path)
            with managed_conn:
                return self._execute_transition(
                    managed_conn,
                    session_id,
                    new_status,
                    error_details=error_details,
                    metadata=metadata,
                )
        else:
            return self._execute_transition(
                conn,
                session_id,
                new_status,
                error_details=error_details,
                metadata=metadata,
            )

    def _execute_transition(
        self,
        conn,
        session_id: str,
        new_status: str,
        *,
        error_details: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> tuple[str, str]:
        cur = conn.execute(
            "SELECT status FROM sessions WHERE session_id = ?",
            (session_id,),
        )
        row = cur.fetchone()
        if not row:
            previous_status = UNCOMMITTED
            self.validate_transition(previous_status, new_status)
            conn.execute(
                "INSERT OR REPLACE INTO sessions (session_id, timestamp, base_dir, status) VALUES (?, ?, ?, ?)",
                (session_id, time.time(), "", new_status),
            )
        else:
            previous_status = row[0] or ACTIVE
            self.validate_transition(previous_status, new_status)
            conn.execute(
                "UPDATE sessions SET status = ? WHERE session_id = ?",
                (new_status, session_id),
            )

        now = time.time()
        meta_json = json.dumps(metadata) if metadata else None

        # Write durable audit ledger record
        try:
            _ensure_lifecycle_audit_schema(conn)
            conn.execute(
                """
                INSERT INTO session_lifecycle_audit (session_id, previous_status, new_status, timestamp, error_details, metadata)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    session_id,
                    previous_status,
                    new_status,
                    now,
                    error_details,
                    meta_json,
                ),
            )
        except DB_ERRORS as audit_exc:
            logging.warning(
                "Failed to write session lifecycle audit ledger: %s", audit_exc
            )

        # Structured audit log
        logging.info(
            "AUDIT: Session %s status transitioned from '%s' to '%s'%s",
            session_id,
            previous_status,
            new_status,
            f" [error: {error_details}]" if error_details else "",
        )

        # Structured telemetry event
        telemetry_event = {
            "event_type": "SESSION_STATUS_CHANGED",
            "session_id": session_id,
            "previous_status": previous_status,
            "new_status": new_status,
            "timestamp": now,
            "error_details": error_details,
            "metadata": metadata or {},
        }
        logging.debug("TELEMETRY: %s", telemetry_event)

        return previous_status, new_status


def _robust_move(src, dst):
    """Safely move a file, retrying on temporary Windows sharing violations and file locks."""
    from app.core.resilient_file_ops import resilient_move

    resilient_move(src, dst)


def _remove_staging_leftovers(base_dir: str) -> None:
    """Delete transient ``.tmp_stage_*`` files left by interrupted moves, and nothing else."""
    from app.core.resilient_file_ops import resilient_remove

    for root, _dirs, files in os.walk(base_dir):
        for name in files:
            if name.startswith(".tmp_stage_"):
                try:
                    resilient_remove(os.path.join(root, name))
                except OSError as exc:
                    logging.warning(f"Could not remove staging file {name}: {exc}")


def _purge_session_dir(
    base_dir: str,
    target_dir: str,
    parent_dirname: str,
    label: str,
) -> None:
    """Delete a per-session recovery/staging directory and prune its parent if empty."""
    from app.core.resilient_file_ops import resilient_rmtree

    if not os.path.isdir(target_dir) or os.path.islink(target_dir):
        return
    try:
        resilient_rmtree(target_dir)
        root = os.path.join(base_dir, parent_dirname)
        if os.path.isdir(root) and not os.listdir(root):
            os.rmdir(root)
    except OSError as err:
        logging.warning(f"Could not purge {label} in {target_dir}: {err}")


def _purge_overwrite_backups(base_dir: str, session_id: str) -> None:
    """Delete the files a pruned session's overwrites displaced (ADR 0005 point 3)."""
    from app.core.mover import OVERWRITE_BACKUP_DIR, overwrite_backup_dir

    if not base_dir:
        return
    _purge_session_dir(
        base_dir,
        overwrite_backup_dir(base_dir, session_id),
        OVERWRITE_BACKUP_DIR,
        "overwrite backups",
    )


def _purge_duplicate_staging(base_dir: str, session_id: str) -> None:
    """Delete staged duplicate files belonging to a pruned session."""
    from app.core.mover import DUPLICATE_STAGING_DIR, duplicate_staging_dir

    if not base_dir:
        return
    _purge_session_dir(
        base_dir,
        duplicate_staging_dir(base_dir, session_id),
        DUPLICATE_STAGING_DIR,
        "duplicate staging",
    )


def _filter_rollback_steps(
    steps: Sequence[dict[str, Any]],
    selected_step_ids: Collection[int | str] | None,
) -> list[dict[str, Any]]:
    """Filter rollback step dicts to ``selected_step_ids`` when provided."""
    if selected_step_ids is None:
        return list(steps)
    sel_set = {str(x) for x in selected_step_ids}
    return [item for item in steps if str(item.get("step_id")) in sel_set]


def _move_aside_blocking_parents(
    path: str,
    base_dir: str,
    db_conn=None,
    doc_updates: list[dict[str, Any]] | None = None,
    *,
    path_resolver: RunScopedPathResolver | None = None,
) -> None:
    """Move any file standing where a parent folder of ``path`` must go.

    The user may have saved a file named like a folder that a sort emptied and
    removed; undo moves it to a free name instead of failing to recreate the folder.
    """
    if not path or not base_dir:
        return
    from app.core.mover import get_safe_path

    rel_str = (
        path_resolver.safe_relpath(path, base_dir)
        if path_resolver is not None
        else safe_relpath(path, base_dir)
    ).replace("\\", "/")
    parts = [p for p in rel_str.split("/") if p and p != "."]
    if not parts or ".." in parts or os.path.isabs(rel_str):
        return
    current = base_dir
    for part in parts[:-1]:
        current = os.path.join(current, part)
        if not os.path.exists(current) or os.path.isdir(current):
            continue
        safe_current = get_safe_path(
            os.path.dirname(current), os.path.basename(current)
        )
        _robust_move(current, safe_current)
        if path_resolver is not None:
            path_resolver.invalidate(current)
        rel_current = (
            path_resolver.safe_relpath(current, base_dir)
            if path_resolver is not None
            else safe_relpath(current, base_dir)
        ).replace("\\", "/")
        rel_safe = (
            path_resolver.safe_relpath(safe_current, base_dir)
            if path_resolver is not None
            else safe_relpath(safe_current, base_dir)
        ).replace("\\", "/")
        if doc_updates is not None:
            doc_updates.append(
                {
                    "type": "document_path",
                    "args": (base_dir, rel_current, rel_safe),
                }
            )
        elif db_conn is not None:

            def _update_blocking_parent_doc() -> None:
                upd_cur = db_conn.execute(
                    "UPDATE documents SET filepath = ? WHERE base_dir = ? AND filepath = ?",
                    (rel_safe, base_dir, rel_current),
                )
                if upd_cur is not None and upd_cur.rowcount == 0 and "/" in rel_current:
                    db_conn.execute(
                        "UPDATE documents SET filepath = ? WHERE base_dir = ? AND filepath = ?",
                        (rel_safe, base_dir, rel_current.replace("/", "\\")),
                    )

            if getattr(db_conn, "in_transaction", False) or not hasattr(
                db_conn, "__enter__"
            ):
                _update_blocking_parent_doc()
            else:
                with db_conn:
                    _update_blocking_parent_doc()


def _normalize_restored_path(path: str) -> str:
    return os.path.normcase(os.path.abspath(path))


def _is_same_restored_path(actual: str, expected: str) -> bool:
    return _normalize_restored_path(actual) == _normalize_restored_path(expected)


def _holds_bytes(path: str, sha256: str | None) -> bool:
    """Return whether ``path`` exists and, when a hash is known, has those bytes."""
    if not os.path.lexists(path):
        return False
    if not sha256 or os.path.islink(path) or not os.path.isfile(path):
        return True
    from app.core.extractor import get_file_hash

    try:
        return get_file_hash(path) == sha256
    except OSError:
        return False


def _find_moved_file(move: Move, claimed: set[str]) -> str | None:
    """Return where ``move`` left its file, or None if it never moved or is gone.

    A ``done`` or ``verified`` row names the path. An ``intent`` row was cut off
    by a crash: the file is still at ``src`` if the move never ran, at ``dst``
    if it did, or at a suffixed name next to ``dst`` if the move had to pick
    another name. ``claimed`` holds paths other rows account for.
    """
    if move.state in (FAILED, EXPORTED_TO_TRASH):
        return None
    if move.state != INTENT:
        return move.dst if os.path.lexists(move.dst) else None
    if os.path.lexists(move.src):
        return None
    if move.dst not in claimed and _holds_bytes(move.dst, move.src_sha256):
        return move.dst
    if not move.src_sha256:
        return None
    folder = os.path.dirname(move.dst)
    stem = os.path.splitext(os.path.basename(move.dst))[0]
    try:
        names = sorted(os.listdir(folder))
    except OSError:
        return None
    for name in names:
        candidate = os.path.join(folder, name)
        if (
            name.startswith(stem)
            and candidate not in claimed
            and _holds_bytes(candidate, move.src_sha256)
        ):
            return candidate
    return None


def _restore_trapped_branch_files(
    base_dir: str,
    session_id: str,
    docs_conn,
    failures: list[Exception],
    doc_updates: list[dict[str, Any]] | None = None,
    *,
    path_resolver: RunScopedPathResolver | None = None,
) -> int:
    """Restore any files parked in ``<base_dir>/.branches/<session_id>`` back into ``base_dir``."""
    from app.core.resilient_file_ops import resilient_move, resilient_rmtree

    branch_dir = os.path.join(base_dir, ".branches", session_id)
    if not os.path.isdir(branch_dir) or os.path.islink(branch_dir):
        return 0

    restored_count = 0
    for root, _dirs, files in os.walk(branch_dir):
        for fname in files:
            trapped_src = os.path.join(root, fname)
            rel_path = os.path.relpath(trapped_src, branch_dir)
            restore_dst = os.path.join(base_dir, rel_path)
            try:
                _move_aside_blocking_parents(
                    restore_dst,
                    base_dir,
                    docs_conn,
                    doc_updates=doc_updates,
                    path_resolver=path_resolver,
                )
                os.makedirs(os.path.dirname(restore_dst), exist_ok=True)
                resilient_move(trapped_src, restore_dst)
                restored_count += 1
            except (
                OSError,
                PartialMoveError,
                RuntimeError,
                ValueError,
                *DB_ERRORS,
            ) as err:
                logging.error(
                    f"Failed to restore trapped branch file {trapped_src}: {err}"
                )
                failures.append(err)

    if not failures:
        try:
            resilient_rmtree(branch_dir)
            branches_root = os.path.join(base_dir, ".branches")
            if os.path.isdir(branches_root) and not os.listdir(branches_root):
                os.rmdir(branches_root)
        except OSError as err:
            logging.warning(f"Could not clean up safety branch {branch_dir}: {err}")
    return restored_count


def _history_db_baseline(conn) -> None:
    """Create the history schema, or complete one left by the old upgrade code."""
    conn.execute("""
        CREATE TABLE IF NOT EXISTS sessions (
            session_id TEXT PRIMARY KEY,
            timestamp REAL,
            base_dir TEXT,
            status TEXT
        )
    """)
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_sessions_summary "
        "ON sessions(timestamp DESC, session_id, base_dir, status)"
    )
    conn.execute("""
        CREATE TABLE IF NOT EXISTS snapshot_files (
            session_id TEXT,
            original_rel_path TEXT,
            inode INTEGER,
            size INTEGER,
            mtime REAL,
            is_symlink INTEGER DEFAULT 0,
            symlink_target TEXT,
            link_type TEXT,
            arguments TEXT,
            description TEXT,
            icon_file TEXT,
            icon_index INTEGER,
            work_dir TEXT,
            window_mode INTEGER,
            file_hash TEXT,
            FOREIGN KEY(session_id) REFERENCES sessions(session_id)
        )
    """)
    add_missing_columns(
        conn,
        "snapshot_files",
        {
            "is_symlink": "INTEGER DEFAULT 0",
            "symlink_target": "TEXT",
            "file_hash": "TEXT",
            "link_type": "TEXT",
            "arguments": "TEXT",
            "description": "TEXT",
            "icon_file": "TEXT",
            "icon_index": "INTEGER",
            "work_dir": "TEXT",
            "window_mode": "INTEGER",
        },
    )
    conn.execute("""
        CREATE TABLE IF NOT EXISTS snapshot_cache (
            session_id TEXT PRIMARY KEY,
            corpus TEXT,
            locked_files TEXT,
            index_to_word TEXT,
            manual_folders TEXT,
            FOREIGN KEY(session_id) REFERENCES sessions(session_id)
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS snapshot_documents (
            session_id TEXT,
            filepath TEXT,
            file_hash TEXT,
            extracted_text TEXT,
            user_verified_target_path TEXT,
            FOREIGN KEY(session_id) REFERENCES sessions(session_id)
        )
    """)
    add_missing_columns(
        conn, "snapshot_documents", {"user_verified_target_path": "TEXT"}
    )
    conn.execute("""
        CREATE TABLE IF NOT EXISTS step_ledger (
            step_id INTEGER PRIMARY KEY AUTOINCREMENT,
            session_id TEXT,
            source_path TEXT,
            target_path TEXT,
            original_path TEXT,
            original_filename TEXT,
            is_cross_volume INTEGER DEFAULT 0,
            is_collision_renamed INTEGER DEFAULT 0,
            file_hash TEXT,
            timestamp REAL,
            status TEXT DEFAULT 'completed',
            FOREIGN KEY(session_id) REFERENCES sessions(session_id)
        )
    """)
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_step_ledger_session ON step_ledger(session_id)"
    )


# Ordered schema migrations for history.db. Never edit one after release.
HISTORY_DB_MIGRATIONS = (
    Migration(1, "baseline", _history_db_baseline),
    Migration(2, "moves", migrate_add_moves),
    Migration(3, "legacy_moves", migrate_import_legacy_moves),
    Migration(4, "moves_exported_to_trash", migrate_moves_exported_to_trash),
    Migration(5, "session_summary_meta", _migrate_session_summary_meta),
    Migration(6, "moves_dst_index", _migrate_moves_dst_index),
    Migration(7, "moves_pending_state_index", _migrate_moves_pending_state_index),
)


class HistoryManager:
    """Manages sort session registration, canonical move queries, and replay-based undo."""

    def __init__(
        self, db, cache_manager, db_path=None, migrations=HISTORY_DB_MIGRATIONS
    ):
        self.db = db
        self.cache_manager = cache_manager
        self.db_path = db_path or str(Path(db.db_path).parent / "history.db")
        self.migrations = migrations
        self._init_db()
        self.state_machine = SessionStateMachine(self.db_path)
        # The move ledger (ADR 0006) lives in this database and writes through its worker.
        self.moves = MoveLedger(self.db_path, getattr(db, "worker", None))

    def _init_db(self):
        def _write() -> None:
            if _is_migrated_in_scope(self.db_path, self.migrations):
                return
            conn = get_db_connection(self.db_path)
            with conn:
                migrate(conn, self.migrations, label=f"History {self.db_path}")
            _mark_migrated_in_scope(self.db_path, self.migrations)

        self._run_write(_write)

    def _run_write(self, fn: Callable[[], Any]) -> Any:
        worker = getattr(self.db, "worker", None)
        if worker is not None and hasattr(worker, "execute_write"):
            return worker.execute_write(fn)
        return fn()

    def _transition_session_status(
        self,
        session_id: str,
        new_status: str,
        conn=None,
        *,
        error_details: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> tuple[str, str]:
        """Atomically validate and execute a session status transition."""
        if conn is not None:
            return self.state_machine.transition(
                session_id,
                new_status,
                conn=conn,
                error_details=error_details,
                metadata=metadata,
            )

        def _write() -> tuple[str, str]:
            managed_conn = get_db_connection(self.db_path)
            with managed_conn:
                return self.state_machine.transition(
                    session_id,
                    new_status,
                    conn=managed_conn,
                    error_details=error_details,
                    metadata=metadata,
                )

        return self._run_write(_write)

    def _start_session_internal(
        self,
        base_dir: str,
        session_id: str | None = None,
        runtime_settings: Any = None,
    ) -> str:
        if not base_dir or not os.path.isdir(base_dir):
            raise OSError(f"Base directory does not exist: {base_dir}")

        sid = str(session_id) if session_id else str(uuid.uuid4())
        timestamp = time.time()

        policies = None
        retention_days = None
        settings_obj = runtime_settings
        if settings_obj is None:
            try:
                from app.config import AppSettings

                settings_obj = AppSettings()
            except (ImportError, OSError, ValueError, TypeError, RuntimeError) as exc:
                logging.debug(
                    "Falling back to default retention settings on session start: %s",
                    exc,
                )
                settings_obj = None
        if settings_obj is not None:
            policies = getattr(settings_obj, "RETENTION_POLICIES", None)
            retention_days = getattr(settings_obj, "SNAPSHOT_RETENTION_DAYS", None)
        if retention_days is None:
            retention_days = 30

        conn = get_db_connection(self.db_path)
        with conn:
            conn.execute(
                "INSERT INTO sessions (session_id, timestamp, base_dir, status) VALUES (?, ?, ?, ?)",
                (sid, timestamp, base_dir, ACTIVE),
            )
            self._prune_snapshots(
                conn, retention_days=retention_days, policies=policies
            )
        return sid

    def start_session(self, base_dir: str, session_id: str | None = None) -> str:
        """Register a new sort session in ``sessions`` without walking ``base_dir``."""
        active_settings = _ACTIVE_RUNTIME_SETTINGS.get()

        def _write() -> str:
            return self._start_session_internal(
                base_dir,
                session_id=session_id,
                runtime_settings=active_settings,
            )

        return self.db.worker.execute_write(_write)

    def complete_session(
        self, session_id: str, metadata: dict[str, Any] | None = None
    ) -> None:
        """Mark ``session_id`` as ``completed`` while keeping its ``moves`` ledger intact."""
        if not session_id:
            return

        def _write() -> None:
            conn = get_db_connection(self.db_path)
            with conn:
                self._transition_session_status(
                    session_id, COMPLETED, conn=conn, metadata=metadata
                )

        self.db.worker.execute_write(_write)

    def cancel_session(
        self, session_id: str, metadata: dict[str, Any] | None = None
    ) -> None:
        """Mark ``session_id`` as ``cancelled`` while keeping its ``moves`` ledger intact."""
        if not session_id:
            return

        def _write() -> None:
            conn = get_db_connection(self.db_path)
            with conn:
                self._transition_session_status(
                    session_id, CANCELLED, conn=conn, metadata=metadata
                )

        self.db.worker.execute_write(_write)

    def _prune_snapshots(self, conn, retention_days=None, policies=None):
        if retention_days is None:
            try:
                from app.config import AppSettings

                app_settings = AppSettings()
                retention_days = getattr(app_settings, "SNAPSHOT_RETENTION_DAYS", 30)
            except (ImportError, OSError, ValueError, TypeError, RuntimeError) as exc:
                logging.debug(
                    "Falling back to default snapshot retention days: %s", exc
                )
                retention_days = 30

        cutoff_timestamp = time.time() - (float(retention_days) * 86400.0)
        cur = conn.execute(
            "SELECT session_id, base_dir, status FROM sessions WHERE timestamp IS NOT NULL AND timestamp < ?",
            (cutoff_timestamp,),
        )
        old_sessions = cur.fetchall()
        compiled_retention_rules = []
        policy_engine_cls = None
        lazy_attrs_cls = None
        if policies and old_sessions:
            try:
                from app.core.policy_engine import PolicyEngine, _LazyFileAttributes

                policy_engine_cls = PolicyEngine
                lazy_attrs_cls = _LazyFileAttributes
                for rule in policies:
                    act = (
                        str(rule.get("action", "") or "").lower()
                        if isinstance(rule, dict)
                        else str(getattr(rule, "action", "") or "").lower()
                    )
                    if act in ("retain", "archive"):
                        expr = (
                            rule.get("expression", "")
                            if isinstance(rule, dict)
                            else getattr(rule, "expression", "")
                        )
                        if not expr:
                            continue
                        compiled_retention_rules.append(PolicyEngine.compile_rule(rule))
            except (ValueError, TypeError, AttributeError) as ex:
                logging.warning(
                    f"Error compiling policies during session pruning: {ex}"
                )

        for sid, base_dir, status in old_sessions:
            if status and str(status).lower() in (
                "active",
                "retain",
                "retained",
                "archive",
                "archived",
            ):
                continue

            if base_dir:
                branch_dir = os.path.join(base_dir, ".branches", sid)
                if os.path.exists(branch_dir) and os.listdir(branch_dir):
                    continue

            if compiled_retention_rules and policy_engine_cls is not None:
                retained_by_policy = False
                try:
                    cur_moves = conn.execute(
                        "SELECT src, dst FROM moves WHERE session_id = ?",
                        (sid,),
                    ).fetchall()
                    file_paths: list[str] = []
                    for src_p, dst_p in cur_moves:
                        if src_p:
                            file_paths.append(src_p)
                        if dst_p:
                            file_paths.append(dst_p)
                    if not file_paths and base_dir:
                        file_paths = [base_dir]

                    for fp in file_paths:
                        fp_attrs = (
                            lazy_attrs_cls(fp) if lazy_attrs_cls is not None else None
                        )
                        for compiled_rule in compiled_retention_rules:
                            if policy_engine_cls.match_policy(
                                compiled_rule, fp, "", "", _attrs=fp_attrs
                            ):
                                retained_by_policy = True
                                break
                        if retained_by_policy:
                            break
                except (
                    *DB_ERRORS,
                    OSError,
                    ValueError,
                    TypeError,
                    AttributeError,
                    RuntimeError,
                ) as ex:
                    logging.warning(
                        f"Error evaluating policies during session pruning: {ex}"
                    )
                if retained_by_policy:
                    continue

            for legacy_table in (
                "snapshot_files",
                "snapshot_cache",
                "snapshot_documents",
                "step_ledger",
            ):
                with contextlib.suppress(*DB_ERRORS):
                    conn.execute(
                        f"DELETE FROM {legacy_table} WHERE session_id = ?", (sid,)
                    )
            conn.execute("DELETE FROM moves WHERE session_id = ?", (sid,))
            conn.execute("DELETE FROM sessions WHERE session_id = ?", (sid,))
            _purge_overwrite_backups(base_dir, sid)
            _purge_duplicate_staging(base_dir, sid)

    def get_sessions(self) -> list[dict[str, Any]]:
        """Retrieve a list of all historical sessions, newest first, with canonical move counts."""
        return session_summary_dicts(self.db_path)

    def get_session_moves(self, session_id: str) -> list[dict[str, Any]]:
        """Retrieve itemized reversible file moves for ``session_id`` from canonical ``moves``."""
        moves = self.moves.list_moves(session_id)
        active_moves = [
            m for m in moves if m.state not in (INTENT, FAILED, EXPORTED_TO_TRASH)
        ]
        items = []
        for m in active_moves:
            recorded_size = m.size
            sz = recorded_size
            if sz is None and m.dst and os.path.exists(m.dst):
                try:
                    sz = os.path.getsize(m.dst)
                except OSError:
                    sz = None
            items.append(
                {
                    "step_id": m.seq,
                    "source_path": m.src,
                    "target_path": m.dst,
                    "size": sz,
                    "recorded_size": recorded_size,
                    "src_sha256": m.src_sha256,
                    "displaced": m.displaced,
                    "status": m.state,
                }
            )
        return items

    def export_audit_log(
        self,
        output_path: str,
        session_id: Any = None,
        format: Any = None,
        base_dir: str | None = None,
    ) -> dict[str, Any]:
        """Export canonical session and move records into standard CSV or JSON audit log formats."""
        sessions_map: dict[str, dict[str, Any]] = {}
        steps: list[dict[str, Any]] = []

        if self.db_path:
            db_p = str(Path(self.db_path).resolve())
            conn = None
            snapshot_sids: set[str] = set()
            try:
                conn = get_db_connection(db_p)
                try:
                    snap_rows = conn.execute(
                        "SELECT session_id FROM sessions WHERE LOWER(COALESCE(status, '')) = 'undo_snapshot'"
                    ).fetchall()
                    snapshot_sids = {str(r[0]) for r in snap_rows if r[0] is not None}
                except DB_ERRORS:
                    snapshot_sids = set()

                try:
                    if session_id:
                        cur_sess = conn.execute(
                            "SELECT session_id, timestamp, base_dir, status FROM sessions "
                            "WHERE session_id = ? AND LOWER(COALESCE(status, '')) != 'undo_snapshot'",
                            (session_id,),
                        )
                    else:
                        cur_sess = conn.execute(
                            "SELECT session_id, timestamp, base_dir, status FROM sessions "
                            "WHERE LOWER(COALESCE(status, '')) != 'undo_snapshot' ORDER BY timestamp DESC"
                        )
                    for row in cur_sess.fetchall():
                        sid = row[0]
                        if sid and sid not in sessions_map:
                            sessions_map[sid] = {
                                "session_id": sid,
                                "timestamp": row[1],
                                "base_dir": row[2],
                                "status": row[3],
                            }
                except DB_ERRORS:
                    pass

                def _append_step_row(
                    seq_val: int,
                    sid_val: str,
                    src_val: str | None,
                    dst_val: str | None,
                    sha_val: str | None,
                    state_val: str,
                    c_at: float | None,
                    u_at: float | None,
                ) -> None:
                    ts = u_at if u_at is not None else (c_at or 0.0)
                    ts_iso = ""
                    if ts:
                        try:
                            ts_iso = datetime.fromtimestamp(ts, tz=UTC).isoformat()
                        except (OSError, OverflowError, ValueError, TypeError) as exc:
                            logging.debug(
                                "Could not format audit timestamp %r: %s", ts, exc
                            )
                    if state_val in ("done", "verified"):
                        audit_status = "completed"
                    elif state_val == EXPORTED_TO_TRASH:
                        audit_status = EXPORTED_TO_TRASH
                    elif state_val == INTENT:
                        audit_status = "pending"
                    else:
                        audit_status = "failed"

                    src_str = src_val or ""
                    dst_str = dst_val or ""
                    steps.append(
                        {
                            "step_id": int(seq_val),
                            "session_id": sid_val,
                            "source_path": src_str,
                            "target_path": dst_str,
                            "original_path": src_str,
                            "original_filename": os.path.basename(src_str),
                            "is_cross_volume": False,
                            "is_collision_renamed": os.path.basename(src_str)
                            != os.path.basename(dst_str),
                            "file_hash": sha_val or "",
                            "timestamp": ts,
                            "timestamp_iso": ts_iso,
                            "status": audit_status,
                        }
                    )

                moves_sids: set[str] = set()
                try:
                    if session_id:
                        cur_moves = conn.execute(
                            """
                            SELECT seq, session_id, src, dst, src_sha256, state,
                                   created_at, updated_at
                            FROM moves
                            WHERE session_id = ?
                            ORDER BY seq ASC
                            """,
                            (session_id,),
                        )
                    else:
                        cur_moves = conn.execute(
                            """
                            SELECT seq, session_id, src, dst, src_sha256, state,
                                   created_at, updated_at
                            FROM moves
                            ORDER BY created_at ASC, session_id ASC, seq ASC
                            """
                        )
                    for (
                        seq,
                        sid,
                        src,
                        dst,
                        src_sha256,
                        state,
                        created_at,
                        updated_at,
                    ) in cur_moves.fetchall():
                        if str(sid) in snapshot_sids:
                            continue
                        moves_sids.add(str(sid))
                        _append_step_row(
                            seq,
                            sid,
                            src,
                            dst,
                            src_sha256,
                            state,
                            created_at,
                            updated_at,
                        )
                except DB_ERRORS:
                    pass

                # Read-only legacy fallback for step_ledger / transaction_ledger sessions.
                candidate_legacy_sids: list[str] = []
                if session_id:
                    if (
                        str(session_id) not in moves_sids
                        and str(session_id) not in snapshot_sids
                    ):
                        candidate_legacy_sids.append(str(session_id))
                else:
                    for sid in sessions_map:
                        if sid not in moves_sids and sid not in snapshot_sids:
                            candidate_legacy_sids.append(sid)
                    for legacy_table in ("step_ledger", "transaction_ledger"):
                        try:
                            lrows = conn.execute(
                                f"SELECT DISTINCT session_id FROM {legacy_table} WHERE session_id IS NOT NULL"
                            ).fetchall()
                            for (lsid,) in lrows:
                                lsid_str = str(lsid)
                                if (
                                    lsid_str not in moves_sids
                                    and lsid_str not in snapshot_sids
                                    and lsid_str not in candidate_legacy_sids
                                ):
                                    candidate_legacy_sids.append(lsid_str)
                        except DB_ERRORS:
                            pass

                for lsid in candidate_legacy_sids:
                    for lm in _read_legacy_moves_for_session(conn, lsid):
                        _append_step_row(
                            lm.seq,
                            lm.session_id,
                            lm.src,
                            lm.dst,
                            lm.src_sha256,
                            lm.state,
                            lm.created_at,
                            lm.updated_at,
                        )
            except DB_ERRORS:
                pass

        sessions = sorted(
            sessions_map.values(), key=lambda s: s.get("timestamp") or 0.0, reverse=True
        )
        steps.sort(key=lambda s: (s.get("timestamp") or 0.0, s.get("step_id") or 0))

        if session_id and not sessions and not steps:
            raise ValueError(f"Session '{session_id}' not found in history database.")

        fmt = (format or "").lower().strip()
        if not fmt:
            if output_path.lower().endswith(".csv"):
                fmt = "csv"
            else:
                fmt = "json"

        if fmt not in ("csv", "json"):
            raise ValueError(
                f"Unsupported export format '{fmt}'. Supported formats are 'csv' and 'json'."
            )

        from app.core.audit_reporter import (
            _open_secure_export_file,
            _validate_and_resolve_export_path,
        )

        abs_output_path = _validate_and_resolve_export_path(
            output_path, base_dir=base_dir
        )

        if fmt == "csv":
            fieldnames = [
                "session_id",
                "step_id",
                "timestamp",
                "timestamp_iso",
                "source_path",
                "target_path",
                "original_path",
                "original_filename",
                "file_hash",
                "status",
            ]
            with _open_secure_export_file(abs_output_path, "w", newline="") as f:
                writer = csv.DictWriter(f, fieldnames=fieldnames, extrasaction="ignore")
                writer.writeheader()
                for step in steps:
                    writer.writerow(step)
        else:
            export_payload = {
                "export_timestamp": datetime.now(UTC).isoformat(),
                "session_id": session_id,
                "sessions": sessions,
                "total_steps": len(steps),
                "steps": steps,
            }
            with _open_secure_export_file(abs_output_path, "w") as f:
                json.dump(export_payload, f, indent=2)

        return {
            "status": "success",
            "session_id": session_id,
            "output_path": abs_output_path,
            "format": fmt,
            "count": len(steps),
        }

    def unwind_session(
        self,
        session_id: str,
        db=None,
        selected_step_ids: Collection[int | str] | None = None,
        *,
        ignore_missing: bool = False,
        allow_missing: bool = False,
    ) -> int:
        """Unwind completed relocation steps in reverse order using the canonical move ledger."""
        return self._unwind_session_internal(
            session_id,
            db=db,
            selected_step_ids=selected_step_ids,
            ignore_missing=ignore_missing,
            allow_missing=allow_missing,
        )

    def _unwind_session_internal(
        self,
        session_id: str,
        db=None,
        selected_step_ids: Collection[int | str] | None = None,
        *,
        ignore_missing: bool = False,
        allow_missing: bool = False,
    ) -> int:
        effective_allow_missing = bool(allow_missing or ignore_missing)
        if db and hasattr(db, "invalidate_cache"):
            db.invalidate_cache()
        moves = self.moves.list_moves(session_id)
        reversible_moves = [m for m in moves if m.state != EXPORTED_TO_TRASH]
        trashed_moves = [m for m in moves if m.state == EXPORTED_TO_TRASH]
        active_moves = [m for m in reversible_moves if m.state not in (INTENT, FAILED)]
        if selected_step_ids is not None:
            sel_set = {str(x) for x in selected_step_ids}
            if not sel_set:
                return 0
            moves_to_unwind = [m for m in reversible_moves if str(m.seq) in sel_set]
            if not moves_to_unwind:
                conn = get_db_connection(self.db_path)
                row = conn.execute(
                    "SELECT status FROM sessions WHERE session_id = ?",
                    (session_id,),
                ).fetchone()
                curr_status = row[0] if row else None
                target_status = (
                    ROLLED_BACK
                    if (curr_status == PARTIALLY_ROLLED_BACK and not active_moves)
                    else PARTIALLY_ROLLED_BACK
                )
                self._transition_session_status(session_id, target_status)
                return 0
            unwound_seq_set = {m.seq for m in moves_to_unwind}
            remaining_active = [m for m in active_moves if m.seq not in unwound_seq_set]
            is_partial = len(remaining_active) > 0
            delete_unwound = True
        else:
            moves_to_unwind = reversible_moves
            is_partial = False
            delete_unwound = False

        if not moves_to_unwind and trashed_moves:
            logging.warning(
                "Session %s has %d duplicate(s) already handed off to OS Trash that cannot be restored automatically.",
                session_id,
                len(trashed_moves),
            )
            self._transition_session_status(session_id, ROLLED_BACK)
            return 0

        if trashed_moves:
            logging.warning(
                "Session %s includes %d duplicate(s) exported to OS Trash; undo restores reversible moves only.",
                session_id,
                len(trashed_moves),
            )

        return self._replay_moves_backwards(
            session_id,
            moves_to_unwind,
            db=db,
            is_partial=is_partial,
            delete_unwound=delete_unwound,
            allow_missing=effective_allow_missing,
        )

    def _replay_moves_backwards(
        self,
        session_id: str,
        moves: list[Move],
        db=None,
        is_partial: bool = False,
        delete_unwound: bool | None = None,
        allow_missing: bool = False,
    ) -> int:
        """Undo a session by walking its ``moves`` rows from last to first (ADR 0006).

        Each moved file goes back to ``src``, and any file its move displaced
        goes back to ``dst``. A file that is gone is skipped, and one that changed
        since the sort is left in place and reported as a conflict. If something
        else now occupies ``src``, the file is restored next to it under a
        suffixed name, so nothing is overwritten. Returns the number of files
        moved back.
        """
        from app.core.mover import (
            _prune_emptied_dirs,
            overwrite_backup_dir,
        )
        from app.core.resilient_file_ops import (
            resilient_move,
            resilient_remove,
            same_file_content,
        )

        conn = get_db_connection(self.db_path)
        row = conn.execute(
            "SELECT base_dir FROM sessions WHERE session_id = ?", (session_id,)
        ).fetchone()
        base_dir = row[0] if row else None

        claimed = {
            m.dst for m in moves if m.state not in (INTENT, FAILED, EXPORTED_TO_TRASH)
        }
        docs_db_path = getattr(self.db, "db_path", None) or self.db_path
        docs_conn = get_db_connection(docs_db_path) if docs_db_path else None

        candidate_roots: list[str] = []
        seen_root_keys: set[str] = set()

        def _add_candidate_root(raw_root: str | None) -> None:
            if not raw_root or not isinstance(raw_root, str):
                return
            norm_root = os.path.normpath(os.path.abspath(raw_root))
            key = os.path.normcase(norm_root)
            if key not in seen_root_keys:
                seen_root_keys.add(key)
                candidate_roots.append(norm_root)

        _add_candidate_root(base_dir)
        try:
            for (raw_meta,) in conn.execute(
                "SELECT metadata FROM session_lifecycle_audit WHERE session_id = ? AND metadata IS NOT NULL ORDER BY id ASC",
                (session_id,),
            ).fetchall():
                meta = json.loads(raw_meta) if isinstance(raw_meta, str) else {}
                if isinstance(meta, dict):
                    for br in meta.get("batch_roots") or []:
                        _add_candidate_root(br)
        except (*DB_ERRORS, json.JSONDecodeError, TypeError, ValueError) as exc:
            logging.debug(
                "Could not read batch_roots from lifecycle audit for session %s: %s",
                session_id,
                exc,
            )
        if docs_conn is not None:
            try:
                doc_base_rows = docs_conn.execute(
                    "SELECT DISTINCT base_dir FROM documents WHERE base_dir IS NOT NULL"
                ).fetchall()
                for (doc_bdir,) in doc_base_rows:
                    if not doc_bdir:
                        continue
                    norm_db = os.path.normcase(
                        os.path.normpath(os.path.abspath(doc_bdir))
                    )
                    prefix = norm_db.rstrip("/\\") + os.sep
                    for m in moves:
                        for p_cand in (m.src, m.dst):
                            if p_cand:
                                norm_p = os.path.normcase(
                                    os.path.normpath(os.path.abspath(p_cand))
                                )
                                if norm_p == norm_db or norm_p.startswith(prefix):
                                    _add_candidate_root(doc_bdir)
                                    break
            except DB_ERRORS:
                pass

        effective_roots = candidate_roots or ([base_dir] if base_dir else [])
        path_resolver = RunScopedPathResolver.current() or RunScopedPathResolver(
            base_dir or (effective_roots[0] if effective_roots else None)
        )
        session_backup_roots = [
            overwrite_backup_dir(r, session_id) for r in effective_roots if r
        ]

        def _is_in_session_backup(path_str: str | None) -> bool:
            if not path_str:
                return False
            return any(
                path_resolver.is_subpath_or_equal(path_str, b_root)
                for b_root in session_backup_roots
            )

        def _best_root_for(path_str: str) -> str | None:
            if not path_str:
                return base_dir
            norm_p = os.path.normcase(os.path.normpath(os.path.abspath(path_str)))
            best: str | None = None
            for cand in candidate_roots:
                norm_c = os.path.normcase(cand)
                prefix = norm_c.rstrip("/\\") + os.sep
                if norm_p == norm_c or norm_p.startswith(prefix):
                    if best is None or len(norm_c) > len(os.path.normcase(best)):
                        best = cand
            return best or base_dir

        dirs_to_prune = set()
        restored = 0
        conflicts: list[str] = []
        missing_targets: list[str] = []
        unwound_quarantine_moves: list[tuple[str, str, str]] = []
        unwound_seqs: list[int] = []
        failures: list[Exception] = []
        doc_path_updates: list[dict[str, Any]] = []

        def _flush_doc_updates(
            *, extra_conn_ops: Callable[[Any], None] | None = None
        ) -> None:
            batch = list(doc_path_updates)
            doc_path_updates.clear()
            if not batch and extra_conn_ops is None:
                return

            coalesced, handled_deletes = _flush_db_batch_updates(
                db,
                self.db_path,
                batch,
                extra_conn_ops=extra_conn_ops,
                require_extra_for_coalesce=True,
                disallowed_db_overrides=(
                    "execute_batch_updates",
                    "update_document_path",
                ),
                catch_coalesce_error=False,
                batch_error_msg="Could not batch-update document paths during undo: %s",
                include_verified_target=False,
                log=logging.getLogger(),
            )
            if coalesced:
                return

            pending_deletes = (
                []
                if handled_deletes
                else [u["args"] for u in batch if u.get("type") == "document_delete"]
            )
            if extra_conn_ops is not None or pending_deletes:

                def _write_extra() -> None:
                    del_db_path = (
                        getattr(db, "db_path", None)
                        or getattr(self.db, "db_path", None)
                        or self.db_path
                    )
                    if pending_deletes and del_db_path:
                        dconn = get_db_connection(del_db_path)
                        with dconn:
                            for del_base, del_rel in pending_deletes:
                                where_clause, fp_params = filepath_where_clause(del_rel)
                                with contextlib.suppress(*DB_ERRORS):
                                    dconn.execute(
                                        f"DELETE FROM documents WHERE {where_clause}",
                                        (del_base, *fp_params),
                                    )
                    if extra_conn_ops is not None:
                        wconn = get_db_connection(self.db_path)
                        with wconn:
                            extra_conn_ops(wconn)

                self._run_write(_write_extra)

        for move in reversed(moves):
            if move.state == EXPORTED_TO_TRASH:
                continue
            # The sort may have created the destination folder even if the move failed.
            dirs_to_prune.add(os.path.dirname(move.dst))
            try:
                moved = _find_moved_file(move, claimed)
                is_conflict = False
                # Rows the mover wrote carry the size of the bytes it hashed; rows
                # imported from step_ledger may hold a text hash instead (#844).
                if (
                    moved
                    and move.size is not None
                    and not _holds_bytes(moved, move.src_sha256)
                ):
                    logging.error(
                        f"Undo conflict: {moved} changed since the sort; left it in place."
                    )
                    conflicts.append(moved)
                    is_conflict = True
                    moved = None
                if moved:
                    claimed.add(moved)
                    dirs_to_prune.add(os.path.dirname(moved))
                    is_synthetic_src = _is_in_session_backup(move.src)
                    if is_synthetic_src:
                        resilient_remove(moved)
                        restored += 1
                        unwound_seqs.append(move.seq)
                        doc_root = _best_root_for(moved)
                        if doc_root:
                            rel_moved = path_resolver.safe_relpath(
                                moved, doc_root
                            ).replace("\\", "/")
                            doc_path_updates.append(
                                {
                                    "type": "document_delete",
                                    "args": (doc_root, rel_moved),
                                }
                            )
                            if len(doc_path_updates) >= UNDO_BATCH_SIZE:
                                _flush_doc_updates()
                    else:
                        src_root = _best_root_for(move.src)
                        if src_root:
                            _move_aside_blocking_parents(
                                move.src,
                                src_root,
                                None,
                                doc_updates=doc_path_updates if db else None,
                                path_resolver=path_resolver,
                            )
                        os.makedirs(os.path.dirname(move.src), exist_ok=True)
                        restored_to = move.src
                        if os.path.lexists(move.src) and same_file_content(
                            move.src, moved
                        ):
                            # An identical copy is already back in place.
                            resilient_remove(moved)
                        else:
                            restored_to = resilient_move(moved, move.src)
                            if not _is_same_restored_path(restored_to, move.src):
                                logging.warning(
                                    f"Undo conflict: {move.src} is occupied by a different file; "
                                    f"restored {moved} to {restored_to} instead."
                                )
                        if _is_in_session_backup(move.dst):
                            dirs_to_prune.add(os.path.dirname(move.dst))
                        restored += 1
                        unwound_seqs.append(move.seq)
                        unwound_quarantine_moves.append((moved, restored_to, move.dst))
                        doc_root = _best_root_for(restored_to) or _best_root_for(moved)
                        if db and doc_root:
                            doc_path_updates.append(
                                {
                                    "type": "document_path",
                                    "args": (
                                        doc_root,
                                        path_resolver.safe_relpath(
                                            moved, doc_root
                                        ).replace("\\", "/"),
                                        path_resolver.safe_relpath(
                                            restored_to, doc_root
                                        ).replace("\\", "/"),
                                    ),
                                    "clear_verified_target": True,
                                }
                            )
                            if len(doc_path_updates) >= UNDO_BATCH_SIZE:
                                _flush_doc_updates()
                elif not is_conflict:
                    if move.state in (INTENT, FAILED):
                        # Never completed a sort move on disk; keep terminal failed rows auditable.
                        pass
                    elif allow_missing:
                        unwound_seqs.append(move.seq)
                    else:
                        missing_targets.append(move.dst)
                if (
                    not is_conflict
                    and move.displaced
                    and os.path.lexists(move.displaced)
                ):
                    dirs_to_prune.add(os.path.dirname(move.displaced))
                    put_back = resilient_move(move.displaced, move.dst)
                    if not _is_same_restored_path(put_back, move.dst):
                        logging.warning(
                            f"Undo conflict: {move.dst} is occupied; restored the file "
                            f"an overwrite displaced to {put_back} instead."
                        )
            except (
                OSError,
                PartialMoveError,
                SortifyBaseError,
                RuntimeError,
                ValueError,
                *DB_ERRORS,
            ) as err:
                logging.error(f"Failed to undo move {session_id}#{move.seq}: {err}")
                failures.append(err)

        has_remaining_missing = bool(missing_targets and not allow_missing)
        for root_dir in effective_roots:
            if not root_dir:
                continue
            if not is_partial and not has_remaining_missing:
                restored += _restore_trapped_branch_files(
                    root_dir,
                    session_id,
                    None,
                    failures,
                    doc_updates=doc_path_updates if db else None,
                    path_resolver=path_resolver,
                )
            if os.path.exists(root_dir):
                _remove_staging_leftovers(root_dir)
                _prune_emptied_dirs(
                    dirs_to_prune, root_dir, path_resolver=path_resolver
                )
                if (
                    not failures
                    and not conflicts
                    and not is_partial
                    and not has_remaining_missing
                ):
                    _purge_overwrite_backups(root_dir, session_id)

        def _delete_unwound_rows(wconn) -> int:
            prev_row = wconn.execute(
                "SELECT status FROM sessions WHERE session_id = ?", (session_id,)
            ).fetchone()
            prev_status = prev_row[0] if prev_row else None
            has_unprocessed = bool(
                is_partial or has_remaining_missing or conflicts or failures
            )
            should_delete = (
                bool(has_unprocessed or prev_status == PARTIALLY_ROLLED_BACK)
                if delete_unwound is None
                else bool(
                    delete_unwound
                    or has_unprocessed
                    or prev_status == PARTIALLY_ROLLED_BACK
                )
            )
            if should_delete and unwound_seqs:
                placeholders = ",".join("?" for _ in unwound_seqs)
                wconn.execute(
                    f"DELETE FROM moves WHERE session_id = ? AND seq IN ({placeholders})",
                    [session_id] + unwound_seqs,
                )
            rem_row = wconn.execute(
                "SELECT COUNT(*) FROM moves WHERE session_id = ? AND state IN ('done', 'verified')",
                (session_id,),
            ).fetchone()
            return int(rem_row[0]) if rem_row else 0

        def _sync_quarantine_records(wconn) -> None:
            if not unwound_quarantine_moves:
                return
            path_to_restored: dict[str, str] = {}
            for moved_p, restored_p, orig_dst in unwound_quarantine_moves:
                if moved_p:
                    path_to_restored[os.path.normcase(os.path.abspath(moved_p))] = (
                        restored_p
                    )
                if orig_dst:
                    path_to_restored[os.path.normcase(os.path.abspath(orig_dst))] = (
                        restored_p
                    )
            if not path_to_restored:
                return
            try:
                q_rows = wconn.execute(
                    "SELECT job_id, base_dir, staged_filepath, status, audit_log "
                    "FROM quarantine_records WHERE status NOT IN ('RELEASED', 'DISMISSED')"
                ).fetchall()
            except DB_ERRORS:
                return
            now = time.time()
            for q_job_id, q_base_dir, q_staged, q_status, q_audit_raw in q_rows:
                if not q_staged:
                    continue
                q_staged_abs = (
                    os.path.abspath(q_staged)
                    if os.path.isabs(q_staged)
                    else os.path.normpath(
                        os.path.join(os.path.abspath(q_base_dir or ""), q_staged)
                    )
                )
                restored_to = path_to_restored.get(os.path.normcase(q_staged_abs))
                if not restored_to:
                    continue
                try:
                    audit_entries = json.loads(q_audit_raw) if q_audit_raw else []
                    if not isinstance(audit_entries, list):
                        audit_entries = []
                except (ValueError, TypeError):
                    audit_entries = []
                audit_entries.append(
                    {
                        "timestamp": now,
                        "status": "RELEASED",
                        "previous_status": q_status,
                        "policy_action": "session_undo",
                        "details": f"Restored to {restored_to} by session undo ({session_id})",
                    }
                )
                wconn.execute(
                    "UPDATE quarantine_records "
                    "SET status = 'RELEASED', policy_action = 'session_undo', "
                    "audit_log = ?, updated_at = ?, error_message = NULL "
                    "WHERE job_id = ?",
                    (json.dumps(audit_entries), now, q_job_id),
                )

        if failures:

            def _fail_ops(wconn) -> None:
                _delete_unwound_rows(wconn)
                _sync_quarantine_records(wconn)
                try:
                    self._transition_session_status(
                        session_id,
                        FAILED_STATUS,
                        conn=wconn,
                        error_details=str(failures[0]),
                        metadata={
                            "failures_count": len(failures),
                            "incomplete_undo": True,
                        },
                    )
                except (
                    InvalidStateTransitionError,
                    *DB_ERRORS,
                    RuntimeError,
                    ValueError,
                ) as st_err:
                    logging.warning(
                        f"Could not transition session {session_id} to failed: {st_err}"
                    )

            _flush_doc_updates(extra_conn_ops=_fail_ops)
            perm_err = PermissionError(
                f"Recovery incomplete: {len(failures)} move(s) failed to undo. "
                f"Error: {failures[0]}"
            )
            setattr(perm_err, "_session_marked_failed", True)
            raise perm_err
        if conflicts:
            conflict_err_msg = (
                f"Rollback incomplete: file hash mismatch for {len(conflicts)} file(s) "
                f"that changed since the sort, left in place (e.g. {conflicts[0]})."
            )

            def _conflict_ops(wconn) -> None:
                _delete_unwound_rows(wconn)
                _sync_quarantine_records(wconn)
                try:
                    self._transition_session_status(
                        session_id,
                        PARTIALLY_ROLLED_BACK,
                        conn=wconn,
                        error_details=conflict_err_msg,
                        metadata={
                            "conflicts_count": len(conflicts),
                            "conflict_paths": list(conflicts[:10]),
                            "missing_targets_count": len(missing_targets),
                            "incomplete_undo": True,
                        },
                    )
                except (
                    InvalidStateTransitionError,
                    *DB_ERRORS,
                    RuntimeError,
                    ValueError,
                ) as st_err:
                    logging.warning(
                        f"Could not transition session {session_id} to partially_rolled_back: {st_err}"
                    )

            _flush_doc_updates(extra_conn_ops=_conflict_ops)
            val_err = ValueError(conflict_err_msg)
            setattr(val_err, "_session_marked_failed", True)
            raise val_err

        def _finish_session_status(wconn) -> None:
            remaining_active = _delete_unwound_rows(wconn)
            _sync_quarantine_records(wconn)
            must_stay_partial = bool(
                has_remaining_missing or (is_partial and remaining_active > 0)
            )
            status_to_set = PARTIALLY_ROLLED_BACK if must_stay_partial else ROLLED_BACK
            meta: dict[str, Any] | None = None
            if has_remaining_missing:
                meta = {
                    "missing_targets_count": len(missing_targets),
                    "missing_targets": list(missing_targets[:10]),
                }
            self._transition_session_status(
                session_id, status_to_set, conn=wconn, metadata=meta
            )

        _flush_doc_updates(extra_conn_ops=_finish_session_status)

        if db and hasattr(db, "invalidate_cache"):
            db.invalidate_cache()
        try:
            from app.core.shared_registry import SharedModelRegistry

            jev_engine = SharedModelRegistry.get_instance().get_jev_classifier()
            if jev_engine and hasattr(jev_engine, "clear_cache"):
                jev_engine.clear_cache()
            sens_evaluator = (
                SharedModelRegistry.get_instance().get_sensitivity_evaluator()
            )
            if sens_evaluator and hasattr(sens_evaluator, "clear_cache"):
                sens_evaluator.clear_cache()
        except (ImportError, AttributeError, RuntimeError, SortifyBaseError) as exc:
            logging.debug(
                "Skipped clearing shared classifier/evaluator caches after undo: %s",
                exc,
            )
        return restored

    def rollback(
        self,
        session_id: str,
        selected_step_ids: Collection[int | str] | None = None,
        ignore_missing: bool = False,
        *,
        allow_missing: bool = False,
    ):
        """Undo a session solely by replaying its recorded moves backwards (ADR 0006)."""
        if hasattr(self.db, "invalidate_cache"):
            self.db.invalidate_cache()

        conn = get_db_connection(self.db_path)
        row = conn.execute(
            "SELECT base_dir, status FROM sessions WHERE session_id = ?", (session_id,)
        ).fetchone()
        if not row:
            raise ValueError("Session not found")
        if str(row[1] or "").strip().lower() == "undo_snapshot":
            raise ValueError(
                f"Session '{session_id}' is an internal undo snapshot and cannot be undone."
            )

        try:
            return self._unwind_session_internal(
                session_id,
                db=self.db,
                selected_step_ids=selected_step_ids,
                ignore_missing=ignore_missing,
                allow_missing=allow_missing,
            )
        except Exception as exc:
            if not getattr(exc, "_session_marked_failed", False):
                try:
                    self._transition_session_status(
                        session_id, FAILED_STATUS, error_details=str(exc)
                    )
                except (
                    InvalidStateTransitionError,
                    *DB_ERRORS,
                    RuntimeError,
                    ValueError,
                ) as st_err:
                    logging.debug(
                        "Failed to mark session %s as failed after rollback error: %s",
                        session_id,
                        st_err,
                    )
            raise

    def flush_staged_duplicates(
        self,
        session_id: str | None = None,
        *,
        base_dir: str | None = None,
        max_age_days: float | None = None,
        trashed_only: bool = False,
        trash_fn: Any | None = None,
        audit_ledger: Any | None = None,
    ) -> dict[str, Any]:
        """Export staged duplicates in ``.sortify_duplicates/<session>/`` to native OS Trash.

        Parameters
        ----------
        session_id : str | None, optional
            Specific session to flush; flushes all sessions under ``base_dir`` when omitted.
        base_dir : str | None, optional
            Workspace root containing ``.sortify_duplicates``; inferred from ``session_id`` when omitted.
        max_age_days : float | None, optional
            Only export staged files older than ``max_age_days`` days when set.
        trashed_only : bool, optional
            When True, only export staged files inside the ``_trash`` subfolder.
        trash_fn : Callable[[str], Any] | None, optional
            Injectable ``send2trash`` callable for testing or custom Trash backends.
        audit_ledger : KeyAuditLedger | None, optional
            Optional audit ledger instance; defaults to ``KeyAuditLedger()``.

        Returns
        -------
        dict[str, Any]
            Summary containing ``exported``, ``kept_staged``, and ``errors``.
        """
        from app.core.ledger import KeyAuditLedger
        from app.core.mover import (
            DUPLICATE_STAGING_DIR,
            _prune_emptied_dirs,
            duplicate_staging_dir,
        )
        from app.core.resilient_file_ops import send_to_os_trash

        target_sessions: list[tuple[str, str]] = []
        if session_id:
            resolved_base = base_dir
            if not resolved_base:
                conn = get_db_connection(self.db_path)
                row = conn.execute(
                    "SELECT base_dir FROM sessions WHERE session_id = ?",
                    (session_id,),
                ).fetchone()
                resolved_base = row[0] if row else None
            if resolved_base:
                target_sessions.append((session_id, resolved_base))
        elif base_dir:
            dup_root = os.path.join(base_dir, DUPLICATE_STAGING_DIR)
            if os.path.isdir(dup_root) and not os.path.islink(dup_root):
                for entry_name in sorted(os.listdir(dup_root)):
                    cand = os.path.join(dup_root, entry_name)
                    if os.path.isdir(cand) and not os.path.islink(cand):
                        target_sessions.append((entry_name, base_dir))

        ledger = audit_ledger or KeyAuditLedger()
        exported_paths: list[str] = []
        kept_staged_paths: list[str] = []
        errors: dict[str, str] = {}
        now = time.time()

        for sid, b_dir in target_sessions:
            stage_root = duplicate_staging_dir(b_dir, sid)
            scan_root = (
                os.path.join(stage_root, "_trash") if trashed_only else stage_root
            )
            if not os.path.isdir(scan_root) or os.path.islink(scan_root):
                continue

            move_by_dst: dict[str, Move] = {}
            for m in self.moves.list_moves(sid):
                if m.dst:
                    move_by_dst[os.path.normcase(os.path.abspath(m.dst))] = m

            flushed_seqs: list[int] = []
            pending_audit_entries: list[dict[str, Any]] = []
            dirs_to_prune: set[str] = set()

            for root, _dirs, files in os.walk(scan_root):
                for fname in sorted(files):
                    fpath = os.path.normpath(os.path.abspath(os.path.join(root, fname)))
                    if max_age_days is not None:
                        try:
                            age_days = (now - os.stat(fpath).st_mtime) / 86400.0
                            if age_days < max_age_days:
                                kept_staged_paths.append(fpath)
                                continue
                        except OSError:
                            continue

                    matched_move = move_by_dst.get(os.path.normcase(fpath))
                    orig_src = matched_move.src if matched_move else ""
                    sha_val = (matched_move.src_sha256 or "") if matched_move else ""

                    ok, err_reason = send_to_os_trash(fpath, trash_fn=trash_fn)
                    if ok:
                        exported_paths.append(fpath)
                        dirs_to_prune.add(os.path.dirname(fpath))
                        if matched_move is not None:
                            flushed_seqs.append(matched_move.seq)
                        logging.info(
                            "Irreversible OS Trash handoff: exported staged duplicate '%s' (original source: '%s', session: %s) to native OS Trash.",
                            fpath,
                            orig_src or "<unknown>",
                            sid,
                        )
                        pending_audit_entries.append(
                            {
                                "session_id": sid,
                                "staged_path": fpath,
                                "original_source": orig_src,
                                "sha256": sha_val,
                                "status": "EXPORTED_TO_OS_TRASH",
                                "db_path": self.db_path,
                            }
                        )
                    else:
                        kept_staged_paths.append(fpath)
                        errors[fpath] = err_reason or "OS Trash unavailable"
                        pending_audit_entries.append(
                            {
                                "session_id": sid,
                                "staged_path": fpath,
                                "original_source": orig_src,
                                "sha256": sha_val,
                                "status": "KEPT_STAGED_FALLBACK",
                                "reason": err_reason,
                                "db_path": self.db_path,
                            }
                        )

            if pending_audit_entries:
                if hasattr(ledger, "_log_trash_handoffs_batch"):
                    ledger._log_trash_handoffs_batch(
                        pending_audit_entries, db_path=self.db_path
                    )
                else:
                    for audit_entry in pending_audit_entries:
                        kwargs: dict[str, Any] = {
                            "session_id": audit_entry["session_id"],
                            "staged_path": audit_entry["staged_path"],
                            "original_source": audit_entry["original_source"],
                            "sha256": audit_entry["sha256"],
                            "status": audit_entry["status"],
                            "db_path": audit_entry["db_path"],
                        }
                        if "reason" in audit_entry:
                            kwargs["reason"] = audit_entry["reason"]
                        ledger.log_trash_handoff(**kwargs)

            if flushed_seqs:
                if hasattr(self.moves, "complete_moves"):
                    self.moves.complete_moves(
                        sid,
                        [
                            {"seq": seq, "state": EXPORTED_TO_TRASH}
                            for seq in flushed_seqs
                        ],
                    )
                else:
                    for seq in flushed_seqs:
                        self.moves.mark_exported_to_trash(sid, seq)

            if dirs_to_prune:
                _prune_emptied_dirs(dirs_to_prune, b_dir)
                dup_parent = os.path.join(b_dir, DUPLICATE_STAGING_DIR)
                if os.path.isdir(dup_parent) and not os.listdir(dup_parent):
                    with contextlib.suppress(OSError):
                        os.rmdir(dup_parent)

        return {
            "exported": exported_paths,
            "kept_staged": kept_staged_paths,
            "errors": errors,
        }

    @staticmethod
    def simulate_rollback_steps(
        steps_to_analyze: Sequence[dict[str, Any]],
        *,
        session_id: str | None = None,
        ignore_missing: bool = False,
        allow_missing: bool = False,
    ) -> dict[str, Any]:
        """Simulate pre-flight rollback outcomes for a sequence of move step records."""
        from app.core.mover import get_safe_path
        from app.core.resilient_file_ops import same_file_content

        effective_allow_missing = bool(allow_missing or ignore_missing)
        analyzed_steps = []
        clean_count = 0
        identical_count = 0
        collision_count = 0
        missing_count = 0
        hash_mismatch_count = 0

        for step in steps_to_analyze:
            step_id = step.get("step_id")
            source_path = step.get("source_path") or step.get("original_path") or ""
            target_path = step.get("target_path") or step.get("dst") or ""
            size = step.get("size")
            recorded_size = (
                step.get("recorded_size")
                if "recorded_size" in step
                else step.get("size")
            )
            src_sha256 = step.get("src_sha256")

            target_exists = bool(target_path and os.path.lexists(target_path))
            source_exists = bool(source_path and os.path.lexists(source_path))

            if not target_exists:
                st = "MISSING_TARGET"
                is_coll = False
                restoration_path = source_path
                if effective_allow_missing:
                    det = "Sorted target file is missing; will be skipped (allow_missing enabled)"
                else:
                    det = "Sorted target file is missing; session will stay partially_rolled_back until remounted"
                missing_count += 1
            elif (
                recorded_size is not None
                and src_sha256
                and not _holds_bytes(target_path, str(src_sha256))
            ):
                st = "HASH_MISMATCH"
                is_coll = False
                restoration_path = target_path
                det = "File modified after sort (SHA-256 mismatch); protected and left in place"
                hash_mismatch_count += 1
            elif source_exists:
                if same_file_content(source_path, target_path):
                    st = "IDENTICAL_EXISTS"
                    is_coll = False
                    restoration_path = source_path
                    det = "Identical copy exists at original path; sorted file will be removed"
                    identical_count += 1
                else:
                    st = "COLLISION"
                    is_coll = True
                    dest_dir = os.path.dirname(source_path) or "."
                    orig_filename = os.path.basename(source_path)
                    restoration_path = os.path.normpath(
                        get_safe_path(dest_dir, orig_filename, target_path)
                    )
                    det = f"Original path is occupied by a different file; will restore as {os.path.basename(restoration_path)}"
                    collision_count += 1
            else:
                st = "CLEAN"
                is_coll = False
                restoration_path = source_path
                det = "Ready for clean restoration"
                clean_count += 1

            if size is None and target_exists:
                try:
                    size = os.path.getsize(target_path)
                except OSError:
                    size = None

            analyzed_steps.append(
                {
                    "step_id": step_id,
                    "source_path": source_path,
                    "target_path": target_path,
                    "restoration_path": restoration_path,
                    "status": st,
                    "collision": is_coll,
                    "size": size,
                    "src_sha256": src_sha256,
                    "detail": det,
                }
            )

        total = len(analyzed_steps)
        return {
            "session_id": session_id,
            "total_operations": total,
            "summary": {
                "total": total,
                "clean": clean_count,
                "identical_exists": identical_count,
                "collision": collision_count,
                "missing_target": missing_count,
                "hash_mismatch": hash_mismatch_count,
            },
            "has_collisions": collision_count > 0,
            "has_missing": missing_count > 0,
            "has_hash_mismatches": hash_mismatch_count > 0,
            "ignore_missing": effective_allow_missing,
            "allow_missing": effective_allow_missing,
            "steps": analyzed_steps,
        }

    def preview_rollback(
        self,
        session_id: str,
        selected_step_ids: Collection[int | str] | None = None,
        ignore_missing: bool = False,
        *,
        allow_missing: bool = False,
    ) -> dict[str, Any]:
        """Simulate pre-flight session rollback without making any disk modifications."""
        all_moves = self.get_session_moves(session_id)
        steps_to_analyze = _filter_rollback_steps(all_moves, selected_step_ids)

        effective_allow_missing = bool(allow_missing or ignore_missing)
        return self.simulate_rollback_steps(
            steps_to_analyze,
            session_id=session_id,
            ignore_missing=effective_allow_missing,
            allow_missing=effective_allow_missing,
        )


@contextmanager
def open_session_history(store=None) -> Generator[HistoryManager]:
    """Yield shared history services without taking ownership of their writer."""
    from app.core.services import acquire_services

    with acquire_services(store) as services:
        yield services.history
