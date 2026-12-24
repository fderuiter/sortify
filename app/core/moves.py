"""The move ledger: one append-only ``moves`` table per database (ADR 0006).

Each move a sort makes is one row, numbered per session by ``seq``. The mover
records an ``intent`` row and waits for it to commit before it touches the
filesystem, then moves the row to ``done`` (with the final destination and any
file it displaced, ADR 0005), ``verified`` once the destination's hash matches
the source's, or ``failed``. Writes go through the database's single writer
(ADR 0003) and do no file I/O.
"""

import gc
import hashlib
import logging
import os
import time
from collections.abc import Callable, Generator, Iterable, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from typing import Any, Literal, NamedTuple, Protocol, overload

from app.core.cache import BoundedMemoryCache
from app.core.db_conn import DB_ERRORS, get_db_connection
from app.core.lifecycle import LifecycleTelemetryMixin
from app.core.recovery_errors import (
    STRUCTURED_RECOVERY_CODES,
    classify_move_error,
    get_classification_for_code,
)

logger = logging.getLogger(__name__)

DEFAULT_MAX_RETRY_ATTEMPTS = 3

INTENT = "intent"
DONE = "done"
VERIFIED = "verified"
FAILED = "failed"
EXPORTED_TO_TRASH = "exported_to_trash"

STATUS_PENDING = "PENDING"
STATUS_ABORTED = "ABORTED"
STATUS_FAILED_CONFLICT = "FAILED_CONFLICT"
STATUS_FAILED_MISSING = "FAILED_MISSING"
STATUS_FAILED = "FAILED"

FAILURE_REASONS = {
    STATUS_ABORTED: (
        "Move aborted prior to physical file move; source file preserved at origin."
    ),
    STATUS_FAILED_CONFLICT: (
        "Destination file exists and content differs from source; both files preserved."
    ),
    STATUS_FAILED_MISSING: "Neither source nor destination file exists.",
}

_STRUCTURED_FAILURE_PREFIXES = tuple(
    dict.fromkeys(
        (
            STATUS_ABORTED,
            STATUS_FAILED_CONFLICT,
            STATUS_FAILED_MISSING,
            *STRUCTURED_RECOVERY_CODES,
        )
    )
)

_LEGACY_DONE_STATUSES = ("MOVED_PHYSICAL", "COMPLETED", "RECONCILED_SUCCESS")

# The states each state may follow. An intent row stays an intent while its
# displacement is recorded.
_ALLOWED_FROM = {
    INTENT: (INTENT,),
    DONE: (INTENT,),
    VERIFIED: (DONE,),
    FAILED: (INTENT,),
    EXPORTED_TO_TRASH: (DONE, VERIFIED),
}

# Batch completion commits a move's post-chunk terminal state in one write, so a
# verified move transitions directly from ``intent`` (or ``done``) to ``verified``.
_BATCH_ALLOWED_FROM = {
    INTENT: (INTENT,),
    DONE: (INTENT, DONE),
    VERIFIED: (INTENT, DONE, VERIFIED),
    FAILED: (INTENT, FAILED),
    EXPORTED_TO_TRASH: (DONE, VERIFIED, EXPORTED_TO_TRASH),
}


class _Writer(Protocol):
    def execute_write(self, func: Callable, *args, **kwargs): ...


@dataclass(frozen=True)
class Move:
    """One row of the move ledger."""

    session_id: str
    seq: int
    src: str
    dst: str
    src_sha256: str | None
    size: int | None
    displaced: str | None
    state: str
    error: str | None
    created_at: float | None
    updated_at: float | None
    retry_count: int = 0
    dead_lettered_at: float | None = None


_COLUMNS = (
    "session_id, seq, src, dst, src_sha256, size, displaced, state, error, "
    "created_at, updated_at"
)


def format_move_failure(status_code: str, reason: str | None = None) -> str:
    """Encode a structured reconciliation or move failure code and reason for ``moves.error``."""
    resolved_reason = reason if reason is not None else FAILURE_REASONS.get(status_code)
    if status_code in _STRUCTURED_FAILURE_PREFIXES:
        return f"{status_code}: {resolved_reason}" if resolved_reason else status_code
    return resolved_reason or status_code


def decode_move_failure(error: str | None) -> tuple[str, str | None]:
    """Decode ``moves.error`` into a CLI-compatible ``(status, failure_reason)`` pair."""
    if not error:
        return STATUS_FAILED, None
    for code in _STRUCTURED_FAILURE_PREFIXES:
        prefix = f"{code}:"
        if error.startswith(prefix):
            reason = error[len(prefix) :].strip() or FAILURE_REASONS.get(code)
            return code, reason
        if error == code:
            return code, FAILURE_REASONS.get(code)
    return STATUS_FAILED, error


def create_moves_table(conn) -> None:
    """Create the ``moves`` table. For use inside a migration only."""
    conn.execute("""
        CREATE TABLE moves (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            session_id TEXT NOT NULL,
            seq INTEGER NOT NULL,
            src TEXT NOT NULL,
            dst TEXT NOT NULL,
            src_sha256 TEXT,
            size INTEGER,
            displaced TEXT,
            state TEXT NOT NULL
                CHECK (state IN ('intent', 'done', 'verified', 'failed', 'exported_to_trash')),
            error TEXT,
            created_at REAL,
            updated_at REAL,
            UNIQUE (session_id, seq)
        )
    """)
    conn.execute("CREATE INDEX idx_moves_session ON moves(session_id, state, src)")


def _table_columns(conn: Any, table: str) -> set[str]:
    return {row[1] for row in conn.execute(f'PRAGMA table_info("{table}")')}


def _map_legacy_status(
    status_raw: Any, *, accept_intent_alias: bool = True
) -> tuple[str, str | None]:
    status_upper = str(status_raw or "").upper()
    if status_upper == STATUS_PENDING or (
        accept_intent_alias and status_upper == "INTENT"
    ):
        return INTENT, None
    if status_upper in _LEGACY_DONE_STATUSES:
        return DONE, None
    if status_upper in _STRUCTURED_FAILURE_PREFIXES:
        return FAILED, format_move_failure(status_upper)
    return FAILED, str(status_raw) if status_raw else None


def _legacy_move(
    sid: str,
    seq: int,
    src: str,
    dst: str,
    fhash: Any,
    state: str,
    error: str | None,
    c_at: Any,
    u_at: Any,
) -> Move:
    return Move(
        session_id=sid,
        seq=seq,
        src=src,
        dst=dst,
        src_sha256=fhash or None,
        size=None,
        displaced=None,
        state=state,
        error=error,
        created_at=float(c_at) if c_at is not None else None,
        updated_at=float(u_at) if u_at is not None else None,
    )


def _query_legacy_sidecar_rows(
    conn: Any,
    tx_cols: set[str],
    *,
    session_id: str | None = None,
    session_ids: Sequence[str] | None = None,
    default_status: str = "'COMPLETED'",
    require_non_null_paths: bool = True,
    order_by: str = "rowid ASC",
    allow_destination_path_fallback: bool = False,
    default_base_dir_sql: str = "NULL",
) -> list[tuple[Any, ...]]:
    has_dest = "dest_path" in tx_cols
    if "current_dest" in tx_cols and (has_dest or not allow_destination_path_fallback):
        dst_expr = "COALESCE(current_dest, dest_path)"
    elif has_dest or not allow_destination_path_fallback:
        dst_expr = "dest_path"
    else:
        dst_expr = "destination_path"
    bdir_expr = (
        (
            f"COALESCE(base_dir, {default_base_dir_sql})"
            if default_base_dir_sql != "NULL"
            else "base_dir"
        )
        if "base_dir" in tx_cols
        else default_base_dir_sql
    )
    where_clauses: list[str] = []
    params: list[Any] = []
    if session_id is not None:
        where_clauses.append("session_id = ?")
        params.append(str(session_id))
    elif session_ids is not None:
        if not session_ids:
            return []
        placeholders = ",".join("?" for _ in session_ids)
        where_clauses.append(f"session_id IN ({placeholders})")
        params.extend(str(sid) for sid in session_ids)
    elif require_non_null_paths:
        where_clauses.append("session_id IS NOT NULL")
    if require_non_null_paths:
        where_clauses.extend(["source_path IS NOT NULL", "dest_path IS NOT NULL"])
    where_sql = f" WHERE {' AND '.join(where_clauses)}" if where_clauses else ""
    return conn.execute(
        f"SELECT session_id, rowid, {bdir_expr}, source_path, {dst_expr}, "
        f"{'file_hash' if 'file_hash' in tx_cols else 'NULL'}, "
        f"{'status' if 'status' in tx_cols else default_status}, "
        f"{'created_at' if 'created_at' in tx_cols else 'NULL'}, "
        f"{'updated_at' if 'updated_at' in tx_cols else 'NULL'} "
        f"FROM transaction_ledger{where_sql} ORDER BY {order_by}",
        params,
    ).fetchall()


def _query_legacy_main_tx_rows(
    conn: Any,
    tx_cols: set[str],
    *,
    session_id: str | None = None,
    session_ids: Sequence[str] | None = None,
    filter_file_item_type: bool = False,
    order_by: str,
) -> list[tuple[Any, ...]]:
    where_clauses = ["source_path IS NOT NULL", "destination_path IS NOT NULL"]
    params: list[Any] = []
    if session_id is not None:
        where_clauses.insert(0, "session_id = ?")
        params.append(str(session_id))
    elif session_ids is not None:
        if not session_ids:
            return []
        placeholders = ",".join("?" for _ in session_ids)
        where_clauses.insert(0, f"session_id IN ({placeholders})")
        params.extend(str(sid) for sid in session_ids)
    else:
        where_clauses.insert(0, "session_id IS NOT NULL")
    if filter_file_item_type and "item_type" in tx_cols:
        where_clauses.append("COALESCE(item_type, 'file') = 'file'")
    return conn.execute(
        f"SELECT session_id, {'base_dir' if 'base_dir' in tx_cols else 'NULL'}, "
        f"source_path, destination_path, "
        f"{'file_hash' if 'file_hash' in tx_cols else 'NULL'}, "
        f"{'timestamp' if 'timestamp' in tx_cols else 'NULL'} "
        f"FROM transaction_ledger WHERE {' AND '.join(where_clauses)} ORDER BY {order_by}",
        params,
    ).fetchall()


def _insert_legacy_moves_and_sessions(
    conn: Any,
    to_insert: list[tuple[Any, ...]],
    session_rows: Sequence[tuple[str, float, str, str]],
) -> int:
    if not to_insert:
        return 0
    conn.executemany(
        "INSERT INTO moves ("
        "session_id, seq, src, dst, src_sha256, size, displaced, state, "
        "error, created_at, updated_at"
        ") VALUES (?, ?, ?, ?, ?, NULL, NULL, ?, ?, ?, ?)",
        to_insert,
    )
    if session_rows and _table_columns(conn, "sessions"):
        conn.executemany(
            "INSERT OR IGNORE INTO sessions (session_id, timestamp, base_dir, status) "
            "VALUES (?, ?, ?, ?)",
            session_rows,
        )
    return len(to_insert)


def import_step_ledger(conn) -> int:
    """Copy ``step_ledger`` rows into ``moves`` as ``done``, for sessions with no moves yet.

    Each session's steps keep their order. Returns the number of rows copied.
    Runs inside the caller's transaction.
    """
    if not _table_columns(conn, "step_ledger"):
        return 0
    has_sessions = bool(_table_columns(conn, "sessions"))
    snapshot_filter = (
        "AND session_id NOT IN ("
        "SELECT session_id FROM sessions "
        "WHERE LOWER(COALESCE(status, '')) = 'undo_snapshot'"
        ") "
        if has_sessions
        else ""
    )
    cursor = conn.execute(
        f"""
        INSERT INTO moves (
            session_id, seq, src, dst, src_sha256, size, displaced, state,
            error, created_at, updated_at
        )
        SELECT session_id,
               ROW_NUMBER() OVER (PARTITION BY session_id ORDER BY step_id),
               COALESCE(source_path, original_path),
               target_path,
               file_hash,
               NULL, NULL, 'done', NULL, timestamp, timestamp
        FROM step_ledger
        WHERE session_id IS NOT NULL
          AND COALESCE(source_path, original_path) IS NOT NULL
          AND target_path IS NOT NULL
          AND session_id NOT IN (SELECT DISTINCT session_id FROM moves)
          {snapshot_filter}
        ORDER BY session_id, step_id
        """
    )
    return max(cursor.rowcount, 0)


def _resolve_legacy_path(base_dir: str | None, path_value: str) -> str:
    if base_dir and not os.path.isabs(path_value):
        return os.path.normpath(os.path.join(base_dir, path_value))
    return path_value


def import_sidecar_ledger(src_conn, dst_conn) -> int:
    """Copy sidecar ``transaction_ledger`` rows from ``src_conn`` into ``dst_conn.moves``.

    Only sessions that do not already have rows in ``dst_conn.moves`` are imported.
    Returns the number of rows inserted.
    """
    src_columns = _table_columns(src_conn, "transaction_ledger")
    if not {"session_id", "source_path", "dest_path", "status"} <= src_columns:
        return 0
    if not _table_columns(dst_conn, "moves"):
        return 0

    existing_sessions = {
        row[0] for row in dst_conn.execute("SELECT DISTINCT session_id FROM moves")
    }
    order_by = (
        f"session_id, {'created_at, ' if 'created_at' in src_columns else ''}rowid"
    )
    rows = _query_legacy_sidecar_rows(
        src_conn,
        src_columns,
        require_non_null_paths=True,
        order_by=order_by,
    )
    if not rows:
        return 0

    seq_by_session: dict[str, int] = {}
    session_meta: dict[str, tuple[float, str, list[str]]] = {}
    to_insert: list[tuple[Any, ...]] = []

    for (
        sid_raw,
        _rid,
        base_dir,
        src,
        dst,
        fhash,
        status_raw,
        created_at,
        updated_at,
    ) in rows:
        sid = str(sid_raw)
        if sid in existing_sessions:
            continue
        seq = seq_by_session.get(sid, 0) + 1
        seq_by_session[sid] = seq

        state, error = _map_legacy_status(status_raw, accept_intent_alias=False)
        ts = float(created_at if created_at is not None else time.time())
        uts = float(updated_at if updated_at is not None else ts)
        resolved_src = _resolve_legacy_path(base_dir, str(src))
        resolved_dst = _resolve_legacy_path(base_dir, str(dst))
        to_insert.append(
            (sid, seq, resolved_src, resolved_dst, fhash or None, state, error, ts, uts)
        )
        if sid not in session_meta:
            session_meta[sid] = (ts, str(base_dir or ""), [state])
        else:
            session_meta[sid][2].append(state)

    if not to_insert:
        return 0
    session_rows = [
        (
            sid,
            ts,
            bdir,
            "active"
            if INTENT in states
            else ("failed" if all(st == FAILED for st in states) else "completed"),
        )
        for sid, (ts, bdir, states) in session_meta.items()
    ]
    return _insert_legacy_moves_and_sessions(dst_conn, to_insert, session_rows)


def import_transaction_ledger(conn) -> int:
    """Copy legacy ``transaction_ledger`` rows in ``conn`` into ``moves``.

    Supports both the main-database ``transaction_ledger`` schema (with
    ``step_number`` and ``destination_path``) and the sidecar schema (with
    ``dest_path`` and ``status``), importing only sessions that have no rows in
    ``moves`` yet.
    """
    columns = _table_columns(conn, "transaction_ledger")
    if not columns:
        return 0

    if "dest_path" in columns and "status" in columns:
        return import_sidecar_ledger(conn, conn)

    if not {"session_id", "source_path", "destination_path"} <= columns:
        return 0

    existing_sessions = {
        row[0] for row in conn.execute("SELECT DISTINCT session_id FROM moves")
    }
    order_parts = ["session_id"]
    if "step_number" in columns:
        order_parts.append("step_number")
    order_parts.append("id" if "id" in columns else "rowid")

    rows = _query_legacy_main_tx_rows(
        conn,
        columns,
        filter_file_item_type=True,
        order_by=", ".join(order_parts),
    )
    if not rows:
        return 0

    seq_by_session: dict[str, int] = {}
    session_meta: dict[str, tuple[float, str]] = {}
    to_insert: list[tuple[Any, ...]] = []

    for sid_raw, base_dir, src_rel, dst_rel, fhash, ts_raw in rows:
        sid = str(sid_raw)
        if sid in existing_sessions:
            continue
        seq = seq_by_session.get(sid, 0) + 1
        seq_by_session[sid] = seq
        ts = float(ts_raw if ts_raw is not None else time.time())
        resolved_src = _resolve_legacy_path(base_dir, str(src_rel))
        resolved_dst = _resolve_legacy_path(base_dir, str(dst_rel))
        to_insert.append(
            (sid, seq, resolved_src, resolved_dst, fhash or None, DONE, None, ts, ts)
        )
        if sid not in session_meta:
            session_meta[sid] = (ts, str(base_dir or ""))

    return _insert_legacy_moves_and_sessions(
        conn,
        to_insert,
        [(sid, ts, bdir, "completed") for sid, (ts, bdir) in session_meta.items()],
    )


def migrate_add_moves(conn) -> None:
    """Migration: add the ``moves`` table and import the old step ledger into it."""
    create_moves_table(conn)
    import_step_ledger(conn)


def migrate_import_legacy_moves(conn) -> None:
    """Migration: import remaining historical ``step_ledger`` and ``transaction_ledger`` rows into ``moves``."""
    import_step_ledger(conn)
    import_transaction_ledger(conn)


def migrate_moves_exported_to_trash(conn) -> None:
    """Migration 4: widen ``moves.state`` CHECK constraint to include ``exported_to_trash``."""
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='moves'"
    ).fetchone()
    if not row:
        create_moves_table(conn)
        return
    ddl = str(row[0] or "")
    if "exported_to_trash" in ddl:
        return
    conn.execute("DROP INDEX IF EXISTS idx_moves_session")
    conn.execute("ALTER TABLE moves RENAME TO _moves_v3_old")
    create_moves_table(conn)
    conn.execute(
        """
        INSERT INTO moves (
            id, session_id, seq, src, dst, src_sha256, size, displaced,
            state, error, created_at, updated_at
        )
        SELECT id, session_id, seq, src, dst, src_sha256, size, displaced,
               state, error, created_at, updated_at
        FROM _moves_v3_old
        ORDER BY id
        """
    )
    conn.execute("DROP TABLE _moves_v3_old")


def _migrate_session_summary_meta(conn) -> None:
    """Add ``session_summary_meta`` revision tracking and covering move-summary index."""
    has_moves = bool(
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='moves'"
        ).fetchone()
    )
    if has_moves:
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_moves_active_summary "
            "ON moves(session_id, src, state) "
            "WHERE state IN ('done', 'verified', 'intent', 'exported_to_trash')"
        )
    has_sessions = bool(
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='sessions'"
        ).fetchone()
    )
    if not (has_sessions and has_moves):
        return
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS session_summary_meta (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            epoch TEXT NOT NULL,
            rev INTEGER NOT NULL
        ) WITHOUT ROWID
        """
    )
    if (
        conn.execute("SELECT 1 FROM sessions LIMIT 1").fetchone()
        or conn.execute("SELECT 1 FROM moves LIMIT 1").fetchone()
    ):
        conn.execute(
            "INSERT OR IGNORE INTO session_summary_meta (id, epoch, rev) "
            "VALUES (1, lower(hex(randomblob(8))), 1)"
        )
    for table in ("sessions", "moves"):
        for op, suffix in (("INSERT", "ai"), ("UPDATE", "au"), ("DELETE", "ad")):
            conn.execute(
                f"""
                CREATE TRIGGER IF NOT EXISTS trg_{table}_summary_{suffix}
                AFTER {op} ON {table}
                BEGIN
                    INSERT INTO session_summary_meta (id, epoch, rev)
                    VALUES (1, lower(hex(randomblob(8))), 1)
                    ON CONFLICT(id) DO UPDATE
                    SET rev = session_summary_meta.rev + 1;
                END
                """
            )


def _migrate_moves_dst_index(conn) -> None:
    """Add partial expression index on ``moves(LOWER(dst))`` for completed moves."""
    has_moves = bool(
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='moves'"
        ).fetchone()
    )
    if not has_moves:
        return
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_moves_completed_dst_lower "
        "ON moves (LOWER(dst)) "
        "WHERE state IN ('done', 'verified')"
    )


def _migrate_moves_pending_state_index(conn) -> None:
    """Add partial index on ``moves(state, created_at, id, session_id)`` for pending/failed moves."""
    has_moves = bool(
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='moves'"
        ).fetchone()
    )
    if not has_moves:
        return
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_moves_pending_state "
        "ON moves(state, created_at, id, session_id) "
        "WHERE state IN ('intent', 'failed')"
    )


def _migrate_moves_retry_dead_letter(conn) -> None:
    """Add additive ``retry_count`` and ``dead_lettered_at`` columns to ``moves``."""
    has_moves = bool(
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='moves'"
        ).fetchone()
    )
    if not has_moves:
        return
    cols = _table_columns(conn, "moves")
    if "retry_count" not in cols:
        conn.execute(
            "ALTER TABLE moves ADD COLUMN retry_count INTEGER NOT NULL DEFAULT 0"
        )
    if "dead_lettered_at" not in cols:
        conn.execute("ALTER TABLE moves ADD COLUMN dead_lettered_at REAL")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_moves_dead_letter "
        "ON moves(state, dead_lettered_at) "
        "WHERE state = 'failed'"
    )


def _migrate_moves_path_fts(conn) -> None:
    """Add trigger-synced FTS5 trigram index ``moves_path_fts`` on slash-normalized move paths."""
    has_moves = bool(
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='moves'"
        ).fetchone()
    )
    if not has_moves:
        return
    if "id" not in _table_columns(conn, "moves"):
        return

    already_existed = bool(
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='moves_path_fts'"
        ).fetchone()
    )
    try:
        conn.execute(
            "CREATE VIRTUAL TABLE IF NOT EXISTS moves_path_fts "
            "USING fts5(src, dst, tokenize='trigram')"
        )
    except DB_ERRORS as exc:
        logger.warning(
            "Skipping moves_path_fts migration because FTS5 trigram is unavailable: %s",
            exc,
        )
        return

    if not already_existed:
        conn.execute(
            "INSERT INTO moves_path_fts(rowid, src, dst) "
            "SELECT id, REPLACE(COALESCE(src, ''), '\\', '/'), "
            "REPLACE(COALESCE(dst, ''), '\\', '/') "
            "FROM moves"
        )
    else:
        conn.execute(
            "INSERT INTO moves_path_fts(rowid, src, dst) "
            "SELECT id, REPLACE(COALESCE(src, ''), '\\', '/'), "
            "REPLACE(COALESCE(dst, ''), '\\', '/') "
            "FROM moves "
            "WHERE NOT EXISTS ("
            "SELECT 1 FROM moves_path_fts f WHERE f.rowid = moves.id"
            ")"
        )

    conn.execute(
        """
        CREATE TRIGGER IF NOT EXISTS trg_moves_path_fts_ai
        AFTER INSERT ON moves
        BEGIN
            INSERT INTO moves_path_fts(rowid, src, dst)
            VALUES (
                NEW.id,
                REPLACE(COALESCE(NEW.src, ''), '\\', '/'),
                REPLACE(COALESCE(NEW.dst, ''), '\\', '/')
            );
        END
        """
    )
    conn.execute(
        """
        CREATE TRIGGER IF NOT EXISTS trg_moves_path_fts_au
        AFTER UPDATE OF src, dst ON moves
        BEGIN
            DELETE FROM moves_path_fts WHERE rowid = OLD.id;
            INSERT INTO moves_path_fts(rowid, src, dst)
            VALUES (
                NEW.id,
                REPLACE(COALESCE(NEW.src, ''), '\\', '/'),
                REPLACE(COALESCE(NEW.dst, ''), '\\', '/')
            );
        END
        """
    )
    conn.execute(
        """
        CREATE TRIGGER IF NOT EXISTS trg_moves_path_fts_ad
        AFTER DELETE ON moves
        BEGIN
            DELETE FROM moves_path_fts WHERE rowid = OLD.id;
        END
        """
    )


_SQLITE_IN_CHUNK_SIZE = 500


def _iter_chunks(items: Sequence[str], size: int | None = None) -> list[Sequence[str]]:
    chunk_size = _SQLITE_IN_CHUNK_SIZE if size is None else size
    return [items[i : i + chunk_size] for i in range(0, len(items), chunk_size)]


class SessionSummaryRow(NamedTuple):
    """Named summary tuple for one session's reversible and trashed move counts."""

    session_id: str
    timestamp: float | None
    base_dir: str | None
    status: str | None
    step_count: int
    file_count: int
    trashed_count: int
    completed_move_count: int = 0


_META_SESSION_SUMMARY_QUERY = (
    "SELECT "
    "meta.epoch, meta.rev, s.rowid, "
    "s.session_id, s.timestamp, s.base_dir, s.status, "
    "COALESCE(m.step_count, 0) AS step_count, "
    "COALESCE(m.file_count, 0) AS file_count, "
    "COALESCE(m.trashed_count, 0) AS trashed_count, "
    "COALESCE(m.completed_move_count, 0) AS completed_move_count "
    "FROM session_summary_meta meta "
    "LEFT JOIN ("
    "SELECT rowid, session_id, timestamp, base_dir, status "
    "FROM sessions "
    "WHERE (SELECT (epoch != ?1 OR rev != ?2) FROM session_summary_meta WHERE id = 1) "
    "AND (status IS NULL OR status != 'undo_snapshot' COLLATE NOCASE)"
    ") s ON 1 "
    "LEFT JOIN ("
    "SELECT session_id, "
    "SUM(state != 'exported_to_trash') AS step_count, "
    "COUNT(DISTINCT CASE WHEN state != 'exported_to_trash' THEN src END) AS file_count, "
    "SUM(state = 'exported_to_trash') AS trashed_count, "
    "SUM(state IN ('done', 'verified')) AS completed_move_count "
    "FROM moves "
    "WHERE (SELECT (epoch != ?1 OR rev != ?2) FROM session_summary_meta WHERE id = 1) "
    "AND state IN ('done', 'verified', 'intent', 'exported_to_trash') "
    "GROUP BY session_id"
    ") m ON s.session_id = m.session_id "
    "WHERE meta.id = 1 "
    "ORDER BY s.timestamp DESC"
)

_DIRECT_SESSION_SUMMARY_QUERY = (
    "SELECT "
    "s.session_id, s.timestamp, s.base_dir, s.status, "
    "COALESCE(m.step_count, 0) AS step_count, "
    "COALESCE(m.file_count, 0) AS file_count, "
    "COALESCE(m.trashed_count, 0) AS trashed_count, "
    "COALESCE(m.completed_move_count, 0) AS completed_move_count "
    "FROM sessions s "
    "LEFT JOIN ("
    "SELECT session_id, "
    "SUM(state != 'exported_to_trash') AS step_count, "
    "COUNT(DISTINCT CASE WHEN state != 'exported_to_trash' THEN src END) AS file_count, "
    "SUM(state = 'exported_to_trash') AS trashed_count, "
    "SUM(state IN ('done', 'verified')) AS completed_move_count "
    "FROM moves "
    "WHERE state IN ('done', 'verified', 'intent', 'exported_to_trash') "
    "GROUP BY session_id"
    ") m ON s.session_id = m.session_id "
    "WHERE (s.status IS NULL OR s.status != 'undo_snapshot' COLLATE NOCASE) "
    "ORDER BY s.timestamp DESC"
)

_LEGACY_SESSION_SUMMARY_QUERIES = (
    (
        "SELECT s.session_id, s.timestamp, s.base_dir, s.status, "
        "COUNT(m.step_id) AS step_count, "
        "COUNT(DISTINCT COALESCE(m.source_path, m.original_path)) AS file_count, "
        "0 AS trashed_count "
        "FROM sessions s "
        "LEFT JOIN step_ledger m ON s.session_id = m.session_id "
        "WHERE (s.status IS NULL OR s.status != 'undo_snapshot' COLLATE NOCASE) "
        "GROUP BY s.session_id ORDER BY s.timestamp DESC"
    ),
    (
        "SELECT s.session_id, s.timestamp, s.base_dir, s.status, "
        "COUNT(m.rowid) AS step_count, "
        "COUNT(DISTINCT m.source_path) AS file_count, "
        "0 AS trashed_count "
        "FROM sessions s "
        "LEFT JOIN transaction_ledger m ON s.session_id = m.session_id "
        "WHERE (s.status IS NULL OR s.status != 'undo_snapshot' COLLATE NOCASE) "
        "GROUP BY s.session_id ORDER BY s.timestamp DESC"
    ),
)

_FALLBACK_SESSIONS_ONLY_QUERY = (
    "SELECT s.session_id, s.timestamp, s.base_dir, s.status, "
    "0 AS step_count, 0 AS file_count, 0 AS trashed_count "
    "FROM sessions s "
    "WHERE (s.status IS NULL OR s.status != 'undo_snapshot' COLLATE NOCASE) "
    "ORDER BY s.timestamp DESC"
)

_session_summary_cache: BoundedMemoryCache[
    str,
    tuple[
        str,
        int,
        tuple[SessionSummaryRow, ...],
        dict[str | None, tuple[dict[str, Any], ...]],
    ],
] = BoundedMemoryCache(max_size=32)


def _execute_session_summary_cursor(db_path: str) -> Any:
    """Execute the un-gated session summary query (with legacy fallbacks) and return its cursor."""
    conn = get_db_connection(db_path)
    try:
        return conn.execute(_DIRECT_SESSION_SUMMARY_QUERY)
    except DB_ERRORS:
        for legacy_query in _LEGACY_SESSION_SUMMARY_QUERIES:
            try:
                return conn.execute(legacy_query)
            except DB_ERRORS:
                continue
        return conn.execute(_FALLBACK_SESSIONS_ONLY_QUERY)


def _load_session_summary_entry(
    db_path: str,
) -> (
    tuple[tuple[SessionSummaryRow, ...], dict[str | None, tuple[dict[str, Any], ...]]]
    | None
):
    """Fetch or validate cached session summaries using one revision-gated SQL query."""
    conn = get_db_connection(db_path)
    raw_path = os.fspath(db_path)
    cache_key = os.path.normcase(
        raw_path
        if isinstance(raw_path, str) and os.path.isabs(raw_path)
        else os.path.abspath(raw_path)
    )
    use_cache = not conn.in_transaction
    cached = _session_summary_cache.get(cache_key) if use_cache else None
    if cached is not None:
        c_epoch, c_rev, c_rows, c_dict_map = cached
    else:
        c_epoch, c_rev, c_rows, c_dict_map = "", -1, (), {}

    try:
        rows = conn.execute(_META_SESSION_SUMMARY_QUERY, (c_epoch, c_rev)).fetchall()
    except DB_ERRORS:
        return None

    if not rows:
        return (), {}
    r_epoch, r_rev, first_rowid = rows[0][0], rows[0][1], rows[0][2]
    if cached is not None and r_epoch == c_epoch and r_rev == c_rev:
        return c_rows, c_dict_map

    if first_rowid is None:
        summary_rows: tuple[SessionSummaryRow, ...] = ()
    else:
        summary_rows = tuple(
            SessionSummaryRow(sid, ts, bdir, st, sc, fc, tc, cmc)
            for _, _, _, sid, ts, bdir, st, sc, fc, tc, cmc in rows
        )
    dict_map: dict[str | None, tuple[dict[str, Any], ...]] = {}
    if use_cache:
        _session_summary_cache[cache_key] = (r_epoch, r_rev, summary_rows, dict_map)
    return summary_rows, dict_map


@contextmanager
def _gc_disabled() -> Generator[None]:
    gc_enabled = gc.isenabled()
    if gc_enabled:
        gc.disable()
    try:
        yield
    finally:
        if gc_enabled:
            gc.enable()


def _build_summary_dicts(
    rows: Iterable[tuple[Any, ...]], history_db_path: str | None
) -> list[dict[str, Any]]:
    extra = {"history_db_path": history_db_path} if history_db_path is not None else {}
    summaries: list[dict[str, Any]] = []
    for row in rows:
        sid, ts, bdir, st, sc, fc, tc = row[:7]
        item: dict[str, Any] = {
            "session_id": sid,
            "timestamp": ts,
            "base_dir": bdir,
            "status": st,
            "step_count": sc,
            "file_count": fc,
            "trashed_count": tc,
            **extra,
        }
        if len(row) > 7:
            item["completed_move_count"] = row[7]
        summaries.append(item)
    return summaries


def session_summary_dicts(
    db_path: str, *, history_db_path: str | None = None
) -> list[dict[str, Any]]:
    """Return standard session summary dicts newest first, counting reversible moves separately from OS Trash exports."""
    with _gc_disabled():
        entry = _load_session_summary_entry(db_path)
        if entry is not None:
            summary_rows, dict_map = entry
            proto = dict_map.get(history_db_path)
            if proto is None:
                proto = tuple(_build_summary_dicts(summary_rows, history_db_path))
                if len(dict_map) < 4:
                    dict_map[history_db_path] = proto
            return list(map(dict.copy, proto))

        return _build_summary_dicts(
            _execute_session_summary_cursor(db_path), history_db_path
        )


def _read_legacy_moves_for_session(conn: Any, session_id: str) -> list[Move]:
    """Read legacy ``step_ledger`` or ``transaction_ledger`` rows without mutating ``conn``."""
    sid = str(session_id)
    step_cols = _table_columns(conn, "step_ledger")
    if step_cols and "session_id" in step_cols and "target_path" in step_cols:
        src_expr = (
            "COALESCE(source_path, original_path)"
            if "original_path" in step_cols
            else "source_path"
        )
        step_rows = conn.execute(
            f"SELECT {src_expr}, target_path, "
            f"{'file_hash' if 'file_hash' in step_cols else 'NULL'}, "
            f"{'timestamp' if 'timestamp' in step_cols else 'NULL'} "
            f"FROM step_ledger WHERE session_id = ? "
            f"AND {src_expr} IS NOT NULL AND target_path IS NOT NULL "
            f"ORDER BY {'step_id' if 'step_id' in step_cols else 'rowid'} ASC",
            (sid,),
        ).fetchall()
        if step_rows:
            return [
                _legacy_move(sid, idx, str(src), str(dst), fhash, DONE, None, ts, ts)
                for idx, (src, dst, fhash, ts) in enumerate(step_rows, start=1)
            ]

    tx_cols = _table_columns(conn, "transaction_ledger")
    if not tx_cols or "session_id" not in tx_cols or "source_path" not in tx_cols:
        return []

    if "dest_path" in tx_cols:
        rows = _query_legacy_sidecar_rows(conn, tx_cols, session_id=sid)
        return [
            _legacy_move(
                sid,
                idx,
                _resolve_legacy_path(bdir, str(src)),
                _resolve_legacy_path(bdir, str(dst)),
                fhash,
                *_map_legacy_status(status_raw, accept_intent_alias=True),
                c_at,
                u_at,
            )
            for idx, (
                _s,
                _r,
                bdir,
                src,
                dst,
                fhash,
                status_raw,
                c_at,
                u_at,
            ) in enumerate(rows, start=1)
        ]

    if "destination_path" in tx_cols:
        order_col = "step_number" if "step_number" in tx_cols else "rowid"
        rows = _query_legacy_main_tx_rows(
            conn, tx_cols, session_id=sid, order_by=f"{order_col} ASC, rowid ASC"
        )
        return [
            _legacy_move(
                sid,
                idx,
                _resolve_legacy_path(bdir, str(src)),
                _resolve_legacy_path(bdir, str(dst)),
                fhash,
                DONE,
                None,
                ts,
                ts,
            )
            for idx, (_s, bdir, src, dst, fhash, ts) in enumerate(rows, start=1)
        ]

    return []


def _table_has_rows(conn: Any, table: str) -> bool:
    try:
        return conn.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone() is not None
    except DB_ERRORS:
        return False


def _path_matches_needle(src: Any, dst: Any, needle_norm: str) -> bool:
    return (
        needle_norm in (src or "").replace("\\", "/").lower()
        or needle_norm in (dst or "").replace("\\", "/").lower()
    )


def _search_legacy_moves_batch(
    conn: Any,
    needle_norm: str,
    *,
    candidate_sids: Sequence[str] | None,
    excluded_sids: set[str],
    matches: dict[str, list[dict[str, Any]]],
) -> None:
    """Batch-search legacy ``step_ledger`` and ``transaction_ledger`` rows without mutating ``conn``."""
    if candidate_sids is not None and not candidate_sids:
        return

    step_found_sids: set[str] = set()
    if _table_has_rows(conn, "step_ledger"):
        with suppress(*DB_ERRORS):
            step_cols = _table_columns(conn, "step_ledger")
            if step_cols and "session_id" in step_cols and "target_path" in step_cols:
                if candidate_sids is not None:
                    step_sids = list(candidate_sids)
                else:
                    raw_sids = conn.execute(
                        "SELECT DISTINCT session_id FROM step_ledger WHERE session_id IS NOT NULL"
                    ).fetchall()
                    step_sids = sorted(
                        {
                            str(r[0])
                            for r in raw_sids
                            if r[0] is not None
                            and str(r[0])
                            and str(r[0]) not in excluded_sids
                        }
                    )
                if step_sids:
                    src_expr = (
                        "COALESCE(source_path, original_path)"
                        if "original_path" in step_cols
                        else "source_path"
                    )
                    hash_expr = "file_hash" if "file_hash" in step_cols else "NULL"
                    ts_expr = "timestamp" if "timestamp" in step_cols else "NULL"
                    order_col = "step_id" if "step_id" in step_cols else "rowid"
                    seq_by_session: dict[str, int] = {}
                    for chunk in _iter_chunks(step_sids):
                        placeholders = ",".join("?" for _ in chunk)
                        step_rows = conn.execute(
                            f"SELECT session_id, {src_expr}, target_path, "
                            f"{hash_expr}, {ts_expr} "
                            f"FROM step_ledger WHERE session_id IN ({placeholders}) "
                            f"AND {src_expr} IS NOT NULL AND target_path IS NOT NULL "
                            f"ORDER BY session_id ASC, {order_col} ASC",
                            chunk,
                        ).fetchall()
                        for raw_sid, src, dst, fhash, ts in step_rows:
                            sid = str(raw_sid)
                            step_found_sids.add(sid)
                            seq = seq_by_session.get(sid, 0) + 1
                            seq_by_session[sid] = seq
                            src_str = str(src)
                            dst_str = str(dst)
                            if _path_matches_needle(src_str, dst_str, needle_norm):
                                move = _legacy_move(
                                    sid,
                                    seq,
                                    src_str,
                                    dst_str,
                                    fhash,
                                    DONE,
                                    None,
                                    ts,
                                    ts,
                                )
                                matches.setdefault(sid, []).append(
                                    _move_to_detail_dict(move)
                                )

    remaining_sids = (
        [sid for sid in candidate_sids if sid not in step_found_sids]
        if candidate_sids is not None
        else None
    )
    if remaining_sids is not None and not remaining_sids:
        return

    if not _table_has_rows(conn, "transaction_ledger"):
        return

    with suppress(*DB_ERRORS):
        tx_cols = _table_columns(conn, "transaction_ledger")
        if not tx_cols or "session_id" not in tx_cols or "source_path" not in tx_cols:
            return
        has_sidecar = "dest_path" in tx_cols
        has_main_tx = "destination_path" in tx_cols
        if not (has_sidecar or has_main_tx):
            return

        if remaining_sids is not None:
            tx_sids = remaining_sids
        else:
            tx_excluded = excluded_sids | step_found_sids
            raw_tx_sids = conn.execute(
                "SELECT DISTINCT session_id FROM transaction_ledger WHERE session_id IS NOT NULL"
            ).fetchall()
            tx_sids = sorted(
                {
                    str(r[0])
                    for r in raw_tx_sids
                    if r[0] is not None and str(r[0]) and str(r[0]) not in tx_excluded
                }
            )
        if not tx_sids:
            return

        tx_seq_by_session: dict[str, int] = {}
        if has_sidecar:
            for chunk in _iter_chunks(tx_sids):
                rows = _query_legacy_sidecar_rows(
                    conn,
                    tx_cols,
                    session_ids=chunk,
                    order_by="session_id ASC, rowid ASC",
                )
                for (
                    raw_sid,
                    _r,
                    bdir,
                    src,
                    dst,
                    fhash,
                    status_raw,
                    c_at,
                    u_at,
                ) in rows:
                    sid = str(raw_sid)
                    seq = tx_seq_by_session.get(sid, 0) + 1
                    tx_seq_by_session[sid] = seq
                    src_str = _resolve_legacy_path(bdir, str(src))
                    dst_str = _resolve_legacy_path(bdir, str(dst))
                    if _path_matches_needle(src_str, dst_str, needle_norm):
                        state, error = _map_legacy_status(
                            status_raw, accept_intent_alias=True
                        )
                        move = _legacy_move(
                            sid, seq, src_str, dst_str, fhash, state, error, c_at, u_at
                        )
                        matches.setdefault(sid, []).append(_move_to_detail_dict(move))
        elif has_main_tx:
            order_col = "step_number" if "step_number" in tx_cols else "rowid"
            for chunk in _iter_chunks(tx_sids):
                rows = _query_legacy_main_tx_rows(
                    conn,
                    tx_cols,
                    session_ids=chunk,
                    order_by=f"session_id ASC, {order_col} ASC, rowid ASC",
                )
                for raw_sid, bdir, src, dst, fhash, ts in rows:
                    sid = str(raw_sid)
                    seq = tx_seq_by_session.get(sid, 0) + 1
                    tx_seq_by_session[sid] = seq
                    src_str = _resolve_legacy_path(bdir, str(src))
                    dst_str = _resolve_legacy_path(bdir, str(dst))
                    if _path_matches_needle(src_str, dst_str, needle_norm):
                        move = _legacy_move(
                            sid, seq, src_str, dst_str, fhash, DONE, None, ts, ts
                        )
                        matches.setdefault(sid, []).append(_move_to_detail_dict(move))


def _move_to_detail_dict(move: Move) -> dict[str, Any]:
    """Serialize a :class:`Move` row into a read-only UI/audit detail dictionary."""
    return {
        "step_id": move.seq,
        "session_id": move.session_id,
        "source_path": move.src,
        "target_path": move.dst,
        "size": move.size,
        "recorded_size": move.size,
        "src_sha256": move.src_sha256,
        "displaced": move.displaced,
        "status": move.state,
        "error": move.error,
    }


def list_session_moves_readonly(db_path: str, session_id: str) -> list[dict[str, Any]]:
    """Read all recorded moves for ``session_id`` (any state) without mutating the database.

    Queries the canonical ``moves`` table first and falls back to legacy
    ``step_ledger`` / ``transaction_ledger`` tables when no canonical rows exist.
    """
    if not db_path or not session_id or not os.path.exists(db_path):
        return []
    sid = str(session_id)
    try:
        conn = get_db_connection(db_path)
    except (*DB_ERRORS, OSError, RuntimeError, ValueError):
        return []

    rows: list[Any] = []
    try:
        rows = conn.execute(
            f"SELECT {_COLUMNS} FROM moves WHERE session_id = ? ORDER BY seq ASC",
            (sid,),
        ).fetchall()
    except DB_ERRORS:
        rows = []

    if rows:
        return [_move_to_detail_dict(Move(*row)) for row in rows]

    try:
        legacy_moves = _read_legacy_moves_for_session(conn, sid)
    except DB_ERRORS:
        return []
    return [_move_to_detail_dict(m) for m in legacy_moves]


_FTS5_MIN_QUERY_LEN = 3

_PREFIXED_COLUMNS = (
    "m.session_id, m.seq, m.src, m.dst, m.src_sha256, m.size, m.displaced, "
    "m.state, m.error, m.created_at, m.updated_at"
)


def _has_moves_path_fts(conn: Any) -> bool:
    """Return True if the ``moves_path_fts`` virtual table exists on ``conn``."""
    try:
        return (
            conn.execute(
                "SELECT 1 FROM sqlite_master "
                "WHERE type='table' AND name='moves_path_fts' LIMIT 1"
            ).fetchone()
            is not None
        )
    except DB_ERRORS:
        return False


def _build_fts5_trigram_query(needle_norm: str) -> str:
    """Escape a normalized substring as an FTS5 trigram phrase literal."""
    escaped = needle_norm.replace('"', '""')
    return f'"{escaped}"'


def _can_use_fts5_trigram(conn: Any, needle_norm: str) -> bool:
    """Return True when ``needle_norm`` can be accelerated via ``moves_path_fts``."""
    return (
        len(needle_norm) >= _FTS5_MIN_QUERY_LEN
        and "\x00" not in needle_norm
        and _has_moves_path_fts(conn)
    )


def _prepare_path_search_context(
    db_path: str,
    query: str,
    *,
    session_ids: Iterable[str] | None,
    exclude_snapshot_sessions: bool,
) -> tuple[Any, str, set[str] | None, set[str], list[str] | None] | None:
    """Validate inputs, open a read-only connection, and resolve snapshot/session filters."""
    needle = (query or "").strip()
    if not needle or not db_path or not os.path.exists(db_path):
        return None

    needle_norm = needle.replace("\\", "/").lower()
    allowed_sids = (
        {str(sid) for sid in session_ids if sid} if session_ids is not None else None
    )
    if allowed_sids is not None and not allowed_sids:
        return None

    try:
        conn = get_db_connection(db_path)
    except (*DB_ERRORS, OSError, RuntimeError, ValueError):
        return None

    snapshot_sids: set[str] = set()
    if exclude_snapshot_sessions:
        try:
            snap_rows = conn.execute(
                "SELECT session_id FROM sessions "
                "WHERE LOWER(COALESCE(status, '')) = 'undo_snapshot'"
            ).fetchall()
            snapshot_sids = {str(r[0]) for r in snap_rows if r[0] is not None}
        except DB_ERRORS:
            snapshot_sids = set()

    target_sids: list[str] | None = None
    if allowed_sids is not None:
        target_sids = sorted(allowed_sids - snapshot_sids)
        if not target_sids:
            return None

    return conn, needle_norm, allowed_sids, snapshot_sids, target_sids


def _collect_canonical_moves_sids(conn: Any, target_sids: list[str] | None) -> set[str]:
    """Return session IDs present in canonical ``moves`` (scoped to ``target_sids`` if given)."""
    moves_sids: set[str] = set()
    try:
        if target_sids is not None:
            for chunk in _iter_chunks(target_sids):
                placeholders = ",".join("?" for _ in chunk)
                for (raw_sid,) in conn.execute(
                    f"SELECT DISTINCT session_id FROM moves WHERE session_id IN ({placeholders})",
                    chunk,
                ):
                    if raw_sid is not None:
                        moves_sids.add(str(raw_sid))
        else:
            for (raw_sid,) in conn.execute(
                "SELECT DISTINCT session_id FROM moves WHERE session_id IS NOT NULL"
            ):
                if raw_sid is not None:
                    moves_sids.add(str(raw_sid))
    except DB_ERRORS:
        return set()
    return moves_sids


def _count_legacy_moves_batch(
    conn: Any,
    needle_norm: str,
    *,
    candidate_sids: Sequence[str] | None,
    excluded_sids: set[str],
    counts: dict[str, int],
) -> None:
    """Count matching legacy ``step_ledger`` and ``transaction_ledger`` rows without building dicts."""
    if candidate_sids is not None and not candidate_sids:
        return

    step_found_sids: set[str] = set()
    if _table_has_rows(conn, "step_ledger"):
        with suppress(*DB_ERRORS):
            step_cols = _table_columns(conn, "step_ledger")
            if step_cols and "session_id" in step_cols and "target_path" in step_cols:
                if candidate_sids is not None:
                    step_sids = list(candidate_sids)
                else:
                    raw_sids = conn.execute(
                        "SELECT DISTINCT session_id FROM step_ledger WHERE session_id IS NOT NULL"
                    ).fetchall()
                    step_sids = sorted(
                        {
                            str(r[0])
                            for r in raw_sids
                            if r[0] is not None
                            and str(r[0])
                            and str(r[0]) not in excluded_sids
                        }
                    )
                if step_sids:
                    src_expr = (
                        "COALESCE(source_path, original_path)"
                        if "original_path" in step_cols
                        else "source_path"
                    )
                    for chunk in _iter_chunks(step_sids):
                        placeholders = ",".join("?" for _ in chunk)
                        cursor = conn.execute(
                            f"SELECT session_id, {src_expr}, target_path "
                            f"FROM step_ledger WHERE session_id IN ({placeholders}) "
                            f"AND {src_expr} IS NOT NULL AND target_path IS NOT NULL",
                            chunk,
                        )
                        for raw_sid, src, dst in cursor:
                            sid = str(raw_sid)
                            step_found_sids.add(sid)
                            if _path_matches_needle(str(src), str(dst), needle_norm):
                                counts[sid] = counts.get(sid, 0) + 1

    remaining_sids = (
        [sid for sid in candidate_sids if sid not in step_found_sids]
        if candidate_sids is not None
        else None
    )
    if remaining_sids is not None and not remaining_sids:
        return

    if not _table_has_rows(conn, "transaction_ledger"):
        return

    with suppress(*DB_ERRORS):
        tx_cols = _table_columns(conn, "transaction_ledger")
        if not tx_cols or "session_id" not in tx_cols or "source_path" not in tx_cols:
            return
        has_sidecar = "dest_path" in tx_cols
        has_main_tx = "destination_path" in tx_cols
        if not (has_sidecar or has_main_tx):
            return

        if remaining_sids is not None:
            tx_sids = remaining_sids
        else:
            tx_excluded = excluded_sids | step_found_sids
            raw_tx_sids = conn.execute(
                "SELECT DISTINCT session_id FROM transaction_ledger WHERE session_id IS NOT NULL"
            ).fetchall()
            tx_sids = sorted(
                {
                    str(r[0])
                    for r in raw_tx_sids
                    if r[0] is not None and str(r[0]) and str(r[0]) not in tx_excluded
                }
            )
        if not tx_sids:
            return

        dst_col = "dest_path" if has_sidecar else "destination_path"
        bdir_expr = "base_dir" if "base_dir" in tx_cols else "''"
        for chunk in _iter_chunks(tx_sids):
            placeholders = ",".join("?" for _ in chunk)
            cursor = conn.execute(
                f"SELECT session_id, {bdir_expr}, source_path, {dst_col} "
                f"FROM transaction_ledger "
                f"WHERE session_id IN ({placeholders}) "
                f"AND source_path IS NOT NULL AND {dst_col} IS NOT NULL",
                chunk,
            )
            for raw_sid, bdir, src, dst in cursor:
                sid = str(raw_sid)
                src_str = _resolve_legacy_path(bdir, str(src))
                dst_str = _resolve_legacy_path(bdir, str(dst))
                if _path_matches_needle(src_str, dst_str, needle_norm):
                    counts[sid] = counts.get(sid, 0) + 1


def _stream_search_rows(
    cursor: Any,
    *,
    needle_norm: str,
    is_ascii: bool,
    allowed_sids: set[str] | None,
    snapshot_sids: set[str],
    matches: dict[str, list[dict[str, Any]]],
) -> None:
    """Append matching canonical ``moves`` rows from ``cursor`` into ``matches``."""
    for row in cursor:
        sid = str(row[0])
        if sid in snapshot_sids:
            continue
        if allowed_sids is not None and sid not in allowed_sids:
            continue
        if not is_ascii and not _path_matches_needle(row[2], row[3], needle_norm):
            continue
        matches.setdefault(sid, []).append(_move_to_detail_dict(Move(*row)))


def search_moves_by_path(
    db_path: str,
    query: str,
    *,
    session_ids: Iterable[str] | None = None,
    exclude_snapshot_sessions: bool = True,
) -> dict[str, list[dict[str, Any]]]:
    """Search moves across sessions by case-insensitive substring on ``src`` and ``dst``.

    Queries the canonical ``moves`` table first (using the ``moves_path_fts``
    trigram index for queries of 3+ characters when present) and falls back to
    legacy ``step_ledger`` / ``transaction_ledger`` tables for sessions without
    canonical rows. Never mutates the database.
    """
    ctx = _prepare_path_search_context(
        db_path,
        query,
        session_ids=session_ids,
        exclude_snapshot_sessions=exclude_snapshot_sessions,
    )
    if ctx is None:
        return {}
    conn, needle_norm, allowed_sids, snapshot_sids, target_sids = ctx

    matches: dict[str, list[dict[str, Any]]] = {}
    is_ascii = needle_norm.isascii()
    fts_executed = False

    if _can_use_fts5_trigram(conn, needle_norm):
        fts_query = _build_fts5_trigram_query(needle_norm)
        try:
            use_in_filter = (
                target_sids is not None and len(target_sids) <= _SQLITE_IN_CHUNK_SIZE
            )
            where_parts = ["moves_path_fts MATCH ?"]
            params: list[Any] = [fts_query]
            if use_in_filter and target_sids is not None:
                placeholders = ",".join("?" for _ in target_sids)
                where_parts.append(f"m.session_id IN ({placeholders})")
                params.extend(target_sids)
            if is_ascii:
                where_parts.append(
                    "(INSTR(LOWER(REPLACE(m.src, '\\', '/')), ?) > 0 "
                    "OR INSTR(LOWER(REPLACE(m.dst, '\\', '/')), ?) > 0)"
                )
                params.extend((needle_norm, needle_norm))
            cursor = conn.execute(
                f"SELECT {_PREFIXED_COLUMNS} "
                "FROM moves_path_fts "
                "JOIN moves AS m ON m.id = moves_path_fts.rowid "
                f"WHERE {' AND '.join(where_parts)} "
                "ORDER BY m.session_id ASC, m.seq ASC",
                params,
            )
            _stream_search_rows(
                cursor,
                needle_norm=needle_norm,
                is_ascii=is_ascii,
                allowed_sids=allowed_sids,
                snapshot_sids=snapshot_sids,
                matches=matches,
            )
            fts_executed = True
        except DB_ERRORS:
            matches.clear()
            fts_executed = False

    if not fts_executed:
        try:
            if target_sids is not None:
                for chunk in _iter_chunks(target_sids):
                    placeholders = ",".join("?" for _ in chunk)
                    if is_ascii:
                        cursor = conn.execute(
                            f"SELECT {_COLUMNS} FROM moves "
                            f"WHERE session_id IN ({placeholders}) "
                            "AND (INSTR(LOWER(REPLACE(src, '\\', '/')), ?) > 0 "
                            "OR INSTR(LOWER(REPLACE(dst, '\\', '/')), ?) > 0) "
                            "ORDER BY session_id ASC, seq ASC",
                            (*chunk, needle_norm, needle_norm),
                        )
                    else:
                        cursor = conn.execute(
                            f"SELECT {_COLUMNS} FROM moves "
                            f"WHERE session_id IN ({placeholders}) "
                            "ORDER BY session_id ASC, seq ASC",
                            chunk,
                        )
                    _stream_search_rows(
                        cursor,
                        needle_norm=needle_norm,
                        is_ascii=is_ascii,
                        allowed_sids=allowed_sids,
                        snapshot_sids=snapshot_sids,
                        matches=matches,
                    )
            elif is_ascii:
                cursor = conn.execute(
                    f"SELECT {_COLUMNS} FROM moves "
                    "WHERE INSTR(LOWER(REPLACE(src, '\\', '/')), ?) > 0 "
                    "OR INSTR(LOWER(REPLACE(dst, '\\', '/')), ?) > 0 "
                    "ORDER BY session_id ASC, seq ASC",
                    (needle_norm, needle_norm),
                )
                _stream_search_rows(
                    cursor,
                    needle_norm=needle_norm,
                    is_ascii=is_ascii,
                    allowed_sids=allowed_sids,
                    snapshot_sids=snapshot_sids,
                    matches=matches,
                )
            else:
                cursor = conn.execute(
                    f"SELECT {_COLUMNS} FROM moves ORDER BY session_id ASC, seq ASC"
                )
                _stream_search_rows(
                    cursor,
                    needle_norm=needle_norm,
                    is_ascii=is_ascii,
                    allowed_sids=allowed_sids,
                    snapshot_sids=snapshot_sids,
                    matches=matches,
                )
        except DB_ERRORS:
            pass

    # Read-only legacy fallback for sessions without canonical moves rows.
    if _table_has_rows(conn, "step_ledger") or _table_has_rows(
        conn, "transaction_ledger"
    ):
        moves_sids = _collect_canonical_moves_sids(conn, target_sids)
        candidate_legacy_sids: list[str] | None = (
            [sid for sid in target_sids if sid not in moves_sids]
            if target_sids is not None
            else None
        )
        _search_legacy_moves_batch(
            conn,
            needle_norm,
            candidate_sids=candidate_legacy_sids,
            excluded_sids=moves_sids | snapshot_sids,
            matches=matches,
        )

    return matches


def _accumulate_grouped_counts(
    cursor: Any,
    *,
    allowed_sids: set[str] | None,
    snapshot_sids: set[str],
    counts: dict[str, int],
) -> None:
    """Merge ``(session_id, count)`` rows from a SQL ``GROUP BY`` cursor into ``counts``."""
    for raw_sid, raw_count in cursor:
        if raw_sid is None:
            continue
        sid = str(raw_sid)
        if sid in snapshot_sids:
            continue
        if allowed_sids is not None and sid not in allowed_sids:
            continue
        cnt = int(raw_count or 0)
        if cnt > 0:
            counts[sid] = counts.get(sid, 0) + cnt


def _accumulate_streamed_counts(
    cursor: Any,
    *,
    needle_norm: str,
    allowed_sids: set[str] | None,
    snapshot_sids: set[str],
    counts: dict[str, int],
) -> None:
    """Stream ``(session_id, src, dst)`` rows and count normalized path matches."""
    for raw_sid, src, dst in cursor:
        if raw_sid is None:
            continue
        sid = str(raw_sid)
        if sid in snapshot_sids:
            continue
        if allowed_sids is not None and sid not in allowed_sids:
            continue
        if _path_matches_needle(src, dst, needle_norm):
            counts[sid] = counts.get(sid, 0) + 1


def count_moves_by_path(
    db_path: str,
    query: str,
    *,
    session_ids: Iterable[str] | None = None,
    exclude_snapshot_sessions: bool = True,
) -> dict[str, int]:
    """Count matching moves per session by case-insensitive substring on ``src`` and ``dst``.

    Aggregates counts in SQL with ``GROUP BY session_id`` (using ``moves_path_fts``
    for queries of 3+ characters when present), streams non-ASCII candidates
    without ``.fetchall()``, and counts legacy ``step_ledger`` /
    ``transaction_ledger`` rows without materializing move detail dicts. Never
    mutates the database.
    """
    ctx = _prepare_path_search_context(
        db_path,
        query,
        session_ids=session_ids,
        exclude_snapshot_sessions=exclude_snapshot_sessions,
    )
    if ctx is None:
        return {}
    conn, needle_norm, allowed_sids, snapshot_sids, target_sids = ctx

    counts: dict[str, int] = {}
    is_ascii = needle_norm.isascii()
    fts_executed = False

    if _can_use_fts5_trigram(conn, needle_norm):
        fts_query = _build_fts5_trigram_query(needle_norm)
        try:
            use_in_filter = (
                target_sids is not None and len(target_sids) <= _SQLITE_IN_CHUNK_SIZE
            )
            where_parts = ["moves_path_fts MATCH ?"]
            params: list[Any] = [fts_query]
            if use_in_filter and target_sids is not None:
                placeholders = ",".join("?" for _ in target_sids)
                where_parts.append(f"m.session_id IN ({placeholders})")
                params.extend(target_sids)
            if is_ascii:
                where_parts.append(
                    "(INSTR(LOWER(REPLACE(m.src, '\\', '/')), ?) > 0 "
                    "OR INSTR(LOWER(REPLACE(m.dst, '\\', '/')), ?) > 0)"
                )
                params.extend((needle_norm, needle_norm))
                cursor = conn.execute(
                    "SELECT m.session_id, COUNT(*) "
                    "FROM moves_path_fts "
                    "JOIN moves AS m ON m.id = moves_path_fts.rowid "
                    f"WHERE {' AND '.join(where_parts)} "
                    "GROUP BY m.session_id",
                    params,
                )
                _accumulate_grouped_counts(
                    cursor,
                    allowed_sids=allowed_sids,
                    snapshot_sids=snapshot_sids,
                    counts=counts,
                )
            else:
                cursor = conn.execute(
                    "SELECT m.session_id, m.src, m.dst "
                    "FROM moves_path_fts "
                    "JOIN moves AS m ON m.id = moves_path_fts.rowid "
                    f"WHERE {' AND '.join(where_parts)}",
                    params,
                )
                _accumulate_streamed_counts(
                    cursor,
                    needle_norm=needle_norm,
                    allowed_sids=allowed_sids,
                    snapshot_sids=snapshot_sids,
                    counts=counts,
                )
            fts_executed = True
        except DB_ERRORS:
            counts.clear()
            fts_executed = False

    if not fts_executed:
        try:
            if target_sids is not None:
                for chunk in _iter_chunks(target_sids):
                    placeholders = ",".join("?" for _ in chunk)
                    if is_ascii:
                        cursor = conn.execute(
                            "SELECT session_id, COUNT(*) FROM moves "
                            f"WHERE session_id IN ({placeholders}) "
                            "AND (INSTR(LOWER(REPLACE(src, '\\', '/')), ?) > 0 "
                            "OR INSTR(LOWER(REPLACE(dst, '\\', '/')), ?) > 0) "
                            "GROUP BY session_id",
                            (*chunk, needle_norm, needle_norm),
                        )
                        _accumulate_grouped_counts(
                            cursor,
                            allowed_sids=allowed_sids,
                            snapshot_sids=snapshot_sids,
                            counts=counts,
                        )
                    else:
                        cursor = conn.execute(
                            "SELECT session_id, src, dst FROM moves "
                            f"WHERE session_id IN ({placeholders})",
                            chunk,
                        )
                        _accumulate_streamed_counts(
                            cursor,
                            needle_norm=needle_norm,
                            allowed_sids=allowed_sids,
                            snapshot_sids=snapshot_sids,
                            counts=counts,
                        )
            elif is_ascii:
                cursor = conn.execute(
                    "SELECT session_id, COUNT(*) FROM moves "
                    "WHERE INSTR(LOWER(REPLACE(src, '\\', '/')), ?) > 0 "
                    "OR INSTR(LOWER(REPLACE(dst, '\\', '/')), ?) > 0 "
                    "GROUP BY session_id",
                    (needle_norm, needle_norm),
                )
                _accumulate_grouped_counts(
                    cursor,
                    allowed_sids=allowed_sids,
                    snapshot_sids=snapshot_sids,
                    counts=counts,
                )
            else:
                cursor = conn.execute("SELECT session_id, src, dst FROM moves")
                _accumulate_streamed_counts(
                    cursor,
                    needle_norm=needle_norm,
                    allowed_sids=allowed_sids,
                    snapshot_sids=snapshot_sids,
                    counts=counts,
                )
        except DB_ERRORS:
            pass

    if _table_has_rows(conn, "step_ledger") or _table_has_rows(
        conn, "transaction_ledger"
    ):
        moves_sids = _collect_canonical_moves_sids(conn, target_sids)
        candidate_legacy_sids: list[str] | None = (
            [sid for sid in target_sids if sid not in moves_sids]
            if target_sids is not None
            else None
        )
        _count_legacy_moves_batch(
            conn,
            needle_norm,
            candidate_sids=candidate_legacy_sids,
            excluded_sids=moves_sids | snapshot_sids,
            counts=counts,
        )

    return counts


def _build_post_move_db_updates(
    base_dir: str,
    src_rel: str,
    dst_rel: str,
    *,
    file_hash: str | None = None,
    root_folder_as_none: bool = False,
    exclude_verified_folder: str | None = None,
) -> list[dict[str, Any]]:
    raw_folder = os.path.dirname(dst_rel).replace("\\", "/")
    if root_folder_as_none:
        stripped = raw_folder.strip("/")
        target_folder: str | None = stripped if stripped and stripped != "." else None
    else:
        target_folder = raw_folder
    updates: list[dict[str, Any]] = []
    if file_hash and (
        exclude_verified_folder is None or target_folder != exclude_verified_folder
    ):
        updates.append(
            {"type": "verified_target", "args": (base_dir, file_hash, target_folder)}
        )
    doc_update: dict[str, Any] = {
        "type": "document_path",
        "args": (base_dir, src_rel, dst_rel),
    }
    if file_hash:
        doc_update["file_hash"] = file_hash
    updates.append(doc_update)
    return updates


def _apply_document_path_update(db: Any, upd: dict[str, Any]) -> None:
    if upd.get("clear_verified_target"):
        try:
            db.update_document_path(*upd["args"], clear_verified_target=True)
        except TypeError:
            db.update_document_path(*upd["args"])
    else:
        db.update_document_path(*upd["args"])


def _flush_db_batch_updates(
    db: Any,
    db_path: str | None,
    batch: list[dict[str, Any]],
    *,
    extra_conn_ops: Callable[[Any], None] | None = None,
    require_extra_for_coalesce: bool = False,
    disallowed_db_overrides: Sequence[str] = ("execute_batch_updates",),
    owner: Any = None,
    disallowed_owner_overrides: Sequence[str] = (),
    catch_coalesce_error: bool = False,
    coalesce_error_msg: str | None = None,
    batch_error_msg: str | None = None,
    include_verified_target: bool = False,
    per_item_error_msg: str | None = None,
    log: logging.Logger = logger,
) -> tuple[bool, bool]:
    db_dict = getattr(db, "__dict__", {}) if db is not None else {}
    owner_dict = getattr(owner, "__dict__", {}) if owner is not None else {}
    shares_store = (
        db is not None
        and bool(db_path)
        and hasattr(db, "execute_batch_updates")
        and not any(a in db_dict for a in disallowed_db_overrides)
        and hasattr(db, "db_path")
        and os.path.abspath(str(db.db_path)) == os.path.abspath(str(db_path))
        and not any(a in owner_dict for a in disallowed_owner_overrides)
    )
    if shares_store and (extra_conn_ops is not None or not require_extra_for_coalesce):
        if not catch_coalesce_error:
            db.execute_batch_updates(batch, extra_conn_ops=extra_conn_ops)
            return True, True
        try:
            db.execute_batch_updates(batch, extra_conn_ops=extra_conn_ops)
            return True, True
        except Exception as exc:  # noqa: BLE001 - fall back to independent commits if DB sync fails
            if coalesce_error_msg:
                log.warning(coalesce_error_msg, exc)

    handled_batch_directly = False
    if db is not None and batch:
        can_use_batch = hasattr(db, "execute_batch_updates") and (
            "update_document_path" not in disallowed_db_overrides
            or "update_document_path" not in db_dict
        )
        if can_use_batch:
            try:
                db.execute_batch_updates(batch)
                handled_batch_directly = True
            except Exception as exc:  # noqa: BLE001 - best-effort DB sync on recovery/undo
                if batch_error_msg:
                    log.warning(batch_error_msg, exc)
        else:
            for upd in batch:
                try:
                    utype = upd.get("type")
                    if (
                        include_verified_target
                        and utype == "verified_target"
                        and hasattr(db, "set_user_verified_target")
                    ):
                        db.set_user_verified_target(*upd["args"])
                    elif utype == "document_path" and hasattr(
                        db, "update_document_path"
                    ):
                        _apply_document_path_update(db, upd)
                except Exception as exc:  # noqa: BLE001 - best-effort DB sync on recovery/undo
                    if per_item_error_msg:
                        log.debug(per_item_error_msg, exc)
                    elif batch_error_msg:
                        log.warning(batch_error_msg, exc)
                        break

    return False, handled_batch_directly


def _update_move_state_on_conn(
    conn: Any,
    session_id: str,
    seq: int,
    state: str,
    allowed: tuple[str, ...],
    *,
    dst: str | None = None,
    displaced: str | None = None,
    error: str | None = None,
    updated_at: float,
    retry_count: int | None = None,
    dead_lettered_at: float | None = None,
) -> int:
    set_clauses = [
        "state = ?",
        "dst = COALESCE(?, dst)",
        "displaced = COALESCE(?, displaced)",
        "error = COALESCE(?, error)",
        "updated_at = ?",
    ]
    params: list[Any] = [state, dst, displaced, error, updated_at]
    if retry_count is not None or dead_lettered_at is not None:
        cols = _table_columns(conn, "moves")
        if retry_count is not None and "retry_count" in cols:
            set_clauses.append("retry_count = ?")
            params.append(int(retry_count))
        if dead_lettered_at is not None and "dead_lettered_at" in cols:
            set_clauses.append("dead_lettered_at = ?")
            params.append(float(dead_lettered_at))
    params.extend([session_id, seq, *allowed])
    cursor = conn.execute(
        f"""
        UPDATE moves
        SET {", ".join(set_clauses)}
        WHERE session_id = ? AND seq = ?
          AND state IN ({", ".join("?" for _ in allowed)})
        """,
        tuple(params),
    )
    return cursor.rowcount


class _InlineWriter:
    """Runs writes on the calling thread, for a database with no DBWorker."""

    def execute_write(self, func, *args, **kwargs):
        return func(*args, **kwargs)


class MoveLedger(LifecycleTelemetryMixin):
    """Records a session's moves in the ``moves`` table of one database.

    ``writer`` is the database's single writer (a ``DBWorker``); without one,
    writes run on the calling thread.
    """

    def __init__(
        self,
        db_path: str,
        writer: _Writer | None = None,
        *,
        auto_init: bool = False,
    ):
        super().__init__()
        self.db_path = db_path
        self._writer = writer or _InlineWriter()
        if auto_init:
            self._writer.execute_write(self._ensure_schema)

    def _ensure_schema(self) -> None:
        conn = get_db_connection(self.db_path)
        with conn:
            has_moves = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='moves'"
            ).fetchone()
            if not has_moves:
                create_moves_table(conn)
            else:
                migrate_moves_exported_to_trash(conn)
            _migrate_moves_pending_state_index(conn)
            _migrate_moves_retry_dead_letter(conn)
            migrate_import_legacy_moves(conn)

    def record_intent(
        self,
        session_id: str,
        src: str,
        dst: str,
        src_sha256: str | None = None,
        size: int | None = None,
    ) -> int:
        """Record a move about to happen and return its ``seq``; committed on return."""
        if not session_id:
            raise ValueError("A move needs a session id.")
        return self._writer.execute_write(
            self._insert_intent, str(session_id), src, dst, src_sha256 or None, size
        )

    def record_intents(
        self,
        session_id: str,
        intents: Sequence[tuple[str, str, str | None, int | None]],
    ) -> list[int]:
        """Record a batch of pre-move ``intent`` rows in one commit and return their ``seq`` list."""
        if not session_id:
            raise ValueError("A move needs a session id.")
        items = list(intents)
        if not items:
            return []
        if "record_intent" in self.__dict__:
            return [
                self.record_intent(session_id, src, dst, src_sha256=sha, size=sz)
                for src, dst, sha, sz in items
            ]
        return self._writer.execute_write(self._insert_intents, str(session_id), items)

    def _has_failed_move(self, session_id: str, src: str) -> bool:
        """Check whether ``session_id`` already has a ``failed`` row for ``src`` via ``idx_moves_session``."""
        if not session_id or not src:
            return False
        conn = get_db_connection(self.db_path)
        return self._has_failed_move_on_conn(conn, str(session_id), src)

    def _record_failed_moves(
        self,
        session_id: str,
        failures: Sequence[tuple[str, str, str | None, int | None, str | None]],
    ) -> list[int]:
        """Record a batch of ``failed`` moves in one commit, skipping sources already marked failed."""
        if not session_id:
            raise ValueError("A move needs a session id.")
        items = list(failures)
        if not items:
            return []
        if "record_intent" in self.__dict__ or "mark_failed" in self.__dict__:
            seqs: list[int] = []
            seen_batch: set[str] = set()
            for src, dst, sha, sz, err_msg in items:
                norm_src = _norm_ledger_path(src)
                if norm_src in seen_batch:
                    continue
                if self._has_failed_move(session_id, src):
                    seen_batch.add(norm_src)
                    continue
                seq = self.record_intent(
                    session_id, src, dst, src_sha256=sha or None, size=sz
                )
                self.mark_failed(session_id, seq, error=err_msg)
                seqs.append(seq)
                seen_batch.add(norm_src)
            return seqs
        return self._writer.execute_write(
            self._insert_failed_moves, str(session_id), items
        )

    def complete_moves(
        self,
        session_id: str,
        completions: Sequence[dict[str, Any]],
    ) -> None:
        """Apply a batch of post-move state transitions (``done``, ``verified``, ``failed``) in one commit."""
        items = list(completions)
        if not items:
            return
        if (
            "mark_done" in self.__dict__
            or "mark_verified" in self.__dict__
            or "mark_failed" in self.__dict__
            or "mark_exported_to_trash" in self.__dict__
        ):
            for item in items:
                sid = str(item.get("session_id") or session_id)
                seq = int(item["seq"])
                st = str(item["state"])
                if st == VERIFIED:
                    self.mark_done(
                        sid, seq, item.get("dst") or "", displaced=item.get("displaced")
                    )
                    self.mark_verified(sid, seq)
                elif st == DONE:
                    self.mark_done(
                        sid, seq, item.get("dst") or "", displaced=item.get("displaced")
                    )
                elif st == FAILED:
                    self.mark_failed(sid, seq, error=item.get("error"))
                elif st == EXPORTED_TO_TRASH:
                    self.mark_exported_to_trash(sid, seq)
            return
        self._writer.execute_write(self._complete_batch, str(session_id), items)

    def mark_done(
        self, session_id: str, seq: int, dst: str, displaced: str | None = None
    ) -> None:
        """Record that the move finished at ``dst``, having moved ``displaced`` aside."""
        self._change_state(session_id, seq, DONE, dst=dst, displaced=displaced)

    def record_displacement(self, session_id: str, seq: int, displaced: str) -> None:
        """Record, before it happens, where the file at the move's ``dst`` is moved aside to."""
        self._change_state(session_id, seq, INTENT, displaced=displaced)

    def mark_verified(self, session_id: str, seq: int) -> None:
        """Record that the file at the move's destination has the source's hash."""
        self._change_state(session_id, seq, VERIFIED)

    def mark_failed(self, session_id: str, seq: int, error: str | None = None) -> None:
        """Record that the move did not happen."""
        self._change_state(session_id, seq, FAILED, error=error)

    def record_retry_failure(
        self,
        session_id: str,
        seq: int,
        *,
        error: str | None = None,
        failure_code: str | None = None,
        max_retries: int = DEFAULT_MAX_RETRY_ATTEMPTS,
    ) -> dict[str, Any]:
        """Increment ``retry_count`` on a failed move and dead-letter it on cap or terminal error."""
        return self._writer.execute_write(
            self._record_retry_failure_on_conn,
            str(session_id),
            int(seq),
            error,
            failure_code,
            max(1, int(max_retries)),
        )

    def _record_retry_failure_on_conn(
        self,
        session_id: str,
        seq: int,
        error: str | None,
        failure_code: str | None,
        max_retries: int,
    ) -> dict[str, Any]:
        conn = get_db_connection(self.db_path)
        now = time.time()
        classification = (
            get_classification_for_code(failure_code)
            if failure_code
            else classify_move_error(error)
        )
        formatted_error = (
            format_move_failure(classification.code, error)
            if error
            else format_move_failure(classification.code)
        )
        with conn:
            cols = _table_columns(conn, "moves")
            has_retry_cols = "retry_count" in cols and "dead_lettered_at" in cols
            prev_retry = 0
            if has_retry_cols:
                row = conn.execute(
                    "SELECT COALESCE(retry_count, 0) FROM moves WHERE session_id = ? AND seq = ?",
                    (session_id, seq),
                ).fetchone()
                if row is not None:
                    prev_retry = int(row[0] or 0)
            new_retry = prev_retry + 1
            dead_lettered_at = (
                now
                if (not classification.retryable or new_retry >= max_retries)
                else None
            )
            if has_retry_cols:
                conn.execute(
                    """
                    UPDATE moves
                    SET state = ?,
                        error = ?,
                        retry_count = ?,
                        dead_lettered_at = COALESCE(?, dead_lettered_at),
                        updated_at = ?
                    WHERE session_id = ? AND seq = ?
                      AND state IN (?, ?)
                    """,
                    (
                        FAILED,
                        formatted_error,
                        new_retry,
                        dead_lettered_at,
                        now,
                        session_id,
                        seq,
                        INTENT,
                        FAILED,
                    ),
                )
            else:
                conn.execute(
                    """
                    UPDATE moves
                    SET state = ?, error = ?, updated_at = ?
                    WHERE session_id = ? AND seq = ?
                      AND state IN (?, ?)
                    """,
                    (FAILED, formatted_error, now, session_id, seq, INTENT, FAILED),
                )
        return {
            "session_id": session_id,
            "seq": seq,
            "retry_count": new_retry,
            "dead_lettered_at": dead_lettered_at,
            "is_dead_letter": dead_lettered_at is not None,
            "failure_code": classification.code,
            "failure_category": classification.category,
            "retryable": classification.retryable,
            "remediation": classification.remediation,
            "remediation_steps": list(classification.remediation_steps),
        }

    def reset_dead_letter_entries(
        self,
        *,
        session_id: str | None = None,
        entry_ids: Sequence[str] | None = None,
    ) -> int:
        """Clear ``dead_lettered_at`` and reset ``retry_count`` to ``0`` for matching failed moves."""
        return int(
            self._writer.execute_write(
                self._reset_dead_letter_on_conn,
                session_id,
                list(entry_ids) if entry_ids is not None else None,
            )
        )

    def _reset_dead_letter_on_conn(
        self,
        session_id: str | None,
        entry_ids: list[str] | None,
    ) -> int:
        conn = get_db_connection(self.db_path)
        cols = _table_columns(conn, "moves")
        if "dead_lettered_at" not in cols or "retry_count" not in cols:
            return 0
        now = time.time()
        with conn:
            if entry_ids is not None:
                pairs: list[tuple[str, int]] = []
                for raw_eid in entry_ids:
                    eid = str(raw_eid or "").strip()
                    if ":" not in eid:
                        continue
                    sid_part, seq_part = eid.rsplit(":", 1)
                    try:
                        seq_val = int(seq_part)
                    except ValueError:
                        continue
                    if session_id is not None and sid_part != str(session_id):
                        continue
                    pairs.append((sid_part, seq_val))
                if not pairs:
                    return 0
                total_reset = 0
                for sid_part, seq_val in pairs:
                    cur = conn.execute(
                        """
                        UPDATE moves
                        SET retry_count = 0, dead_lettered_at = NULL, updated_at = ?
                        WHERE session_id = ? AND seq = ?
                          AND state = ? AND dead_lettered_at IS NOT NULL
                        """,
                        (now, sid_part, seq_val, FAILED),
                    )
                    total_reset += int(cur.rowcount or 0)
                return total_reset

            if session_id is not None:
                cur = conn.execute(
                    """
                    UPDATE moves
                    SET retry_count = 0, dead_lettered_at = NULL, updated_at = ?
                    WHERE session_id = ? AND state = ? AND dead_lettered_at IS NOT NULL
                    """,
                    (now, str(session_id), FAILED),
                )
                return int(cur.rowcount or 0)

            cur = conn.execute(
                """
                UPDATE moves
                SET retry_count = 0, dead_lettered_at = NULL, updated_at = ?
                WHERE state = ? AND dead_lettered_at IS NOT NULL
                """,
                (now, FAILED),
            )
            return int(cur.rowcount or 0)

    def mark_exported_to_trash(self, session_id: str, seq: int) -> None:
        """Record that a verified staged duplicate was handed off to native OS Trash."""
        self._change_state(session_id, seq, EXPORTED_TO_TRASH)

    def list_moves(self, session_id: str) -> list[Move]:
        """Return the session's moves in the order they were recorded, with read-only legacy fallback."""
        conn = get_db_connection(self.db_path)
        with conn:
            try:
                cols = _table_columns(conn, "moves")
                if "retry_count" in cols and "dead_lettered_at" in cols:
                    rows = conn.execute(
                        f"SELECT {_COLUMNS}, COALESCE(retry_count, 0), dead_lettered_at "
                        "FROM moves WHERE session_id = ? ORDER BY seq",
                        (str(session_id),),
                    ).fetchall()
                else:
                    rows = conn.execute(
                        f"SELECT {_COLUMNS} FROM moves WHERE session_id = ? ORDER BY seq",
                        (str(session_id),),
                    ).fetchall()
            except DB_ERRORS:
                rows = []
            if rows:
                return [Move(*row) for row in rows]
            try:
                return _read_legacy_moves_for_session(conn, session_id)
            except DB_ERRORS:
                return []

    def get_pending_entries(
        self,
        session_id: str | None = None,
        include_failed: bool = True,
        failed_only: bool = False,
        aborted_only: bool = False,
    ) -> list[dict[str, Any]]:
        """Retrieve incomplete (``intent``) and/or ``failed`` move entries."""
        conn = get_db_connection(self.db_path)
        has_moves = bool(
            conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='moves'"
            ).fetchone()
        )
        rows: list[Any] = []
        if has_moves:
            has_sessions = bool(
                conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='sessions'"
                ).fetchone()
            )
            join_sql = (
                "LEFT JOIN sessions s ON m.session_id = s.session_id"
                if has_sessions
                else ""
            )
            bdir_col = "COALESCE(s.base_dir, '')" if has_sessions else "''"

            if aborted_only or failed_only:
                state_clause = "m.state IN ('intent', 'failed') AND m.state = 'failed'"
            elif include_failed:
                state_clause = "m.state IN ('intent', 'failed')"
            else:
                state_clause = "m.state IN ('intent', 'failed') AND m.state = 'intent'"

            params: list[Any] = []
            session_clause = ""
            if session_id is not None:
                session_clause = " AND m.session_id = ?"
                params.append(str(session_id))

            moves_cols = _table_columns(conn, "moves")
            retry_col = (
                "COALESCE(m.retry_count, 0)" if "retry_count" in moves_cols else "0"
            )
            dead_letter_col = (
                "m.dead_lettered_at" if "dead_lettered_at" in moves_cols else "NULL"
            )

            rows = conn.execute(
                f"""
                SELECT m.session_id, m.seq, m.src, m.dst, m.src_sha256,
                       m.displaced, m.state, m.error, m.created_at, m.updated_at,
                       {bdir_col} AS base_dir,
                       {retry_col} AS retry_count,
                       {dead_letter_col} AS dead_lettered_at
                FROM moves m
                {join_sql}
                WHERE {state_clause}{session_clause}
                ORDER BY m.created_at ASC, m.id ASC
                """,
                params,
            ).fetchall()

        if not rows:
            tx_cols = _table_columns(conn, "transaction_ledger")
            if tx_cols and "session_id" in tx_cols and "source_path" in tx_cols:
                tx_rows = _query_legacy_sidecar_rows(
                    conn,
                    tx_cols,
                    session_id=session_id,
                    default_status="'PENDING'",
                    require_non_null_paths=False,
                    order_by="rowid ASC",
                    allow_destination_path_fallback=True,
                    default_base_dir_sql="''",
                )
                for sid, rid, bdir, src, dst, fhash, st_raw, c_at, u_at in tx_rows:
                    mapped_state, mapped_err = _map_legacy_status(
                        st_raw, accept_intent_alias=True
                    )
                    if mapped_state == DONE:
                        continue
                    if (aborted_only or failed_only) and mapped_state != FAILED:
                        continue
                    if not include_failed and mapped_state != INTENT:
                        continue
                    rows.append(
                        (
                            sid,
                            int(rid),
                            _resolve_legacy_path(bdir, str(src or "")),
                            _resolve_legacy_path(bdir, str(dst or "")),
                            fhash,
                            None,
                            mapped_state,
                            mapped_err,
                            c_at,
                            u_at,
                            bdir or "",
                            0,
                            None,
                        )
                    )

        results: list[dict[str, Any]] = []
        for (
            sid,
            seq,
            src,
            dst,
            src_sha256,
            displaced,
            state,
            error,
            created_at,
            updated_at,
            base_dir,
            retry_count,
            dead_lettered_at,
        ) in rows:
            if state == INTENT:
                status = STATUS_PENDING
                reason = None
                failure_code: str | None = None
                failure_category: str | None = None
                retryable = True
                remediation: str | None = None
                remediation_steps: list[str] = []
            else:
                status, reason = decode_move_failure(error)
                if aborted_only and status != STATUS_ABORTED:
                    continue
                classification = classify_move_error(error or reason)
                failure_code = classification.code
                failure_category = classification.category
                retryable = classification.retryable
                remediation = classification.remediation
                remediation_steps = list(classification.remediation_steps)

            src_rel = src
            dst_rel = dst
            if base_dir:
                try:
                    src_rel = os.path.relpath(src, base_dir)
                    dst_rel = os.path.relpath(dst, base_dir)
                except ValueError:
                    pass

            results.append(
                {
                    "entry_id": f"{sid}:{seq}",
                    "session_id": sid,
                    "seq": int(seq),
                    "base_dir": base_dir,
                    "source_path": src,
                    "dest_path": dst,
                    "source_rel_path": src_rel,
                    "dest_rel_path": dst_rel,
                    "displaced": displaced,
                    "file_hash": src_sha256 or "",
                    "status": status,
                    "failure_reason": reason,
                    "failure_code": failure_code,
                    "failure_category": failure_category,
                    "retryable": retryable,
                    "remediation": remediation,
                    "remediation_steps": remediation_steps,
                    "retry_count": int(retry_count or 0),
                    "dead_lettered_at": dead_lettered_at,
                    "is_dead_letter": dead_lettered_at is not None,
                    "created_at": created_at,
                    "updated_at": updated_at,
                }
            )
        return results

    @staticmethod
    def _preview_reconcile_entries(
        incomplete: list[dict[str, Any]],
        *,
        is_entry_locked: Callable[[str, str, str], bool],
        sha256_file: Callable[[str], str],
        same_file_content_fn: Callable[[str, str], bool],
    ) -> dict[str, Any]:
        """Classify incomplete moves for reconciliation dry-run without mutating disk or SQLite."""
        entries: list[dict[str, Any]] = []
        locked_skipped_count = 0
        pending_moves_count = 0
        displaced_restorations_count = 0
        duplicate_removals_count = 0
        conflicts_count = 0
        missing_count = 0

        for entry in incomplete:
            entry_id = entry["entry_id"]
            sid = entry["session_id"]
            seq = entry["seq"]
            base_dir = entry["base_dir"]
            src = entry["source_path"]
            dst = entry["dest_path"]
            displaced = entry.get("displaced")
            expected_hash = entry.get("file_hash") or None

            if is_entry_locked(base_dir, src, dst):
                locked_skipped_count += 1
                continue

            src_exists = os.path.exists(src) or os.path.islink(src)
            dst_exists = os.path.exists(dst) or os.path.islink(dst)

            if dst_exists and not src_exists:
                hash_ok = True
                verified = False
                if expected_hash and not os.path.islink(dst) and os.path.isfile(dst):
                    try:
                        actual_hash = sha256_file(dst)
                    except OSError:
                        actual_hash = None
                    if actual_hash == expected_hash:
                        verified = True
                    else:
                        hash_ok = False
                if not hash_ok:
                    action = "mark_failed_conflict"
                    conflicts_count += 1
                else:
                    action = "complete_move_verified" if verified else "complete_move"
                    pending_moves_count += 1
            elif src_exists and not dst_exists:
                if displaced and (
                    os.path.exists(displaced) or os.path.islink(displaced)
                ):
                    action = "restore_displaced"
                    displaced_restorations_count += 1
                else:
                    action = "mark_aborted"
                    pending_moves_count += 1
            elif src_exists and dst_exists:
                if same_file_content_fn(src, dst):
                    action = "remove_duplicate"
                    duplicate_removals_count += 1
                else:
                    action = "mark_failed_conflict"
                    conflicts_count += 1
            else:
                action = "mark_failed_missing"
                missing_count += 1

            entries.append(
                {
                    "entry_id": entry_id,
                    "session_id": sid,
                    "seq": seq,
                    "source_path": src,
                    "dest_path": dst,
                    "displaced": displaced,
                    "action": action,
                }
            )

        return {
            "total_incomplete": len(incomplete),
            "reconcilable_count": len(entries),
            "locked_skipped_count": locked_skipped_count,
            "pending_moves_count": pending_moves_count,
            "displaced_restorations_count": displaced_restorations_count,
            "duplicate_removals_count": duplicate_removals_count,
            "conflicts_count": conflicts_count,
            "missing_count": missing_count,
            "entries": entries,
        }

    @overload
    def reconcile_incomplete_transactions(
        self, db: Any = None, *, dry_run: Literal[False] = False
    ) -> int: ...

    @overload
    def reconcile_incomplete_transactions(
        self, db: Any = None, *, dry_run: Literal[True]
    ) -> dict[str, Any]: ...

    def reconcile_incomplete_transactions(
        self, db: Any = None, *, dry_run: bool = False
    ) -> int | dict[str, Any]:
        """Resolve in-flight ``intent`` rows in ``moves`` by inspecting filesystem paths and hashes.

        When ``dry_run=True``, classifies pending moves, displaced restorations,
        duplicate removals, conflicts, and missing entries without mutating disk or SQLite.
        """
        from app.core.folder_lock import FolderBusyError, FolderLock, _lock_path
        from app.core.resilient_file_ops import (
            resilient_move,
            resilient_remove,
            same_file_content,
        )

        locked_folder_cache: dict[str, bool] = {}

        def _is_folder_locked(folder_path: str) -> bool:
            if not folder_path:
                return False
            canon = os.path.normcase(os.path.realpath(os.path.abspath(folder_path)))
            cached = locked_folder_cache.get(canon)
            if cached is not None:
                return cached
            try:
                lock_file = _lock_path(folder_path, None)
                if not lock_file.exists():
                    locked_folder_cache[canon] = False
                    return False
                with FolderLock(folder_path, timeout=0.0):
                    locked_folder_cache[canon] = False
                    return False
            except FolderBusyError:
                locked_folder_cache[canon] = True
                return True
            except OSError:
                locked_folder_cache[canon] = False
                return False

        def _is_entry_locked(base_dir_val: str, src_path: str, dst_path: str) -> bool:
            candidates: list[str] = []
            if base_dir_val:
                candidates.append(base_dir_val)
            for p_raw in (src_path, dst_path):
                if not p_raw:
                    continue
                curr = os.path.dirname(os.path.abspath(p_raw))
                while curr:
                    candidates.append(curr)
                    parent = os.path.dirname(curr)
                    if parent == curr:
                        break
                    curr = parent
            for cand in candidates:
                if _is_folder_locked(cand):
                    return True
            return False

        def _sha256_file(filepath: str) -> str:
            digest = hashlib.sha256()
            with open(filepath, "rb") as fh:
                while chunk := fh.read(65536):
                    digest.update(chunk)
            return digest.hexdigest()

        incomplete = self.get_pending_entries(include_failed=False)
        if dry_run:
            return self._preview_reconcile_entries(
                incomplete,
                is_entry_locked=_is_entry_locked,
                sha256_file=_sha256_file,
                same_file_content_fn=same_file_content,
            )

        if not incomplete:
            return 0

        self.emit_telemetry(
            "reconciliation_start",
            {"total_incomplete": len(incomplete), "timestamp": time.time()},
        )

        logger.info(
            "Automated headless reconciliation scanning %d incomplete move(s)...",
            len(incomplete),
        )
        reconciled_count = 0
        batch_size = 50
        pending_completions: list[dict[str, Any]] = []
        pending_db_updates: list[dict[str, Any]] = []

        def _flush_reconcile_batch() -> None:
            if not pending_completions and not pending_db_updates:
                return
            completions_to_commit = list(pending_completions)
            db_updates_to_commit = list(pending_db_updates)
            pending_completions.clear()
            pending_db_updates.clear()

            coalesced, _ = _flush_db_batch_updates(
                db,
                self.db_path,
                db_updates_to_commit,
                extra_conn_ops=lambda conn: self._apply_completions_on_conn(
                    conn, "", completions_to_commit
                ),
                owner=self,
                disallowed_owner_overrides=(
                    "mark_done",
                    "mark_verified",
                    "mark_failed",
                ),
                catch_coalesce_error=True,
                coalesce_error_msg="Coalesced reconciliation batch failed (%s); retrying ledger update separately.",
                batch_error_msg="Reconciliation batch DB roll-forward failed: %s",
                include_verified_target=True,
                per_item_error_msg="Reconciliation DB update skipped: %s",
                log=logger,
            )
            if not coalesced and completions_to_commit:
                self.complete_moves("", completions_to_commit)

        def _queue_failed(
            sid_val: str, seq_val: int, code: str, reason: str | None = None
        ) -> None:
            pending_completions.append(
                {
                    "session_id": sid_val,
                    "seq": seq_val,
                    "state": FAILED,
                    "error": format_move_failure(code, reason),
                }
            )

        def _queue_reset_doc_path(bdir: str, s_rel: str) -> None:
            if db and bdir:
                pending_db_updates.append(
                    {
                        "type": "document_path",
                        "args": (bdir, s_rel, s_rel),
                        "clear_verified_target": True,
                    }
                )

        for entry in incomplete:
            entry_id = entry["entry_id"]
            sid = entry["session_id"]
            seq = entry["seq"]
            base_dir = entry["base_dir"]
            src = entry["source_path"]
            dst = entry["dest_path"]
            src_rel = entry["source_rel_path"]
            dst_rel = entry["dest_rel_path"]
            displaced = entry.get("displaced")
            expected_hash = entry.get("file_hash") or None

            if _is_entry_locked(base_dir, src, dst):
                logger.debug(
                    "Skipping reconciliation of in-flight move %s on locked folder.",
                    entry_id,
                )
                continue

            src_exists = os.path.exists(src) or os.path.islink(src)
            dst_exists = os.path.exists(dst) or os.path.islink(dst)

            if dst_exists and not src_exists:
                hash_ok = True
                verified = False
                if expected_hash and not os.path.islink(dst) and os.path.isfile(dst):
                    try:
                        actual_hash = _sha256_file(dst)
                    except OSError:
                        actual_hash = None
                    if actual_hash == expected_hash:
                        verified = True
                    else:
                        hash_ok = False

                if not hash_ok:
                    _queue_failed(
                        sid,
                        seq,
                        STATUS_FAILED_CONFLICT,
                        "Destination file content does not match recorded source hash; file preserved.",
                    )
                else:
                    if db and base_dir:
                        pending_db_updates.extend(
                            _build_post_move_db_updates(
                                base_dir,
                                src_rel,
                                dst_rel,
                                file_hash=expected_hash,
                                root_folder_as_none=True,
                            )
                        )
                    pending_completions.append(
                        {
                            "session_id": sid,
                            "seq": seq,
                            "state": VERIFIED if verified else DONE,
                            "dst": dst,
                            "displaced": displaced,
                        }
                    )
                reconciled_count += 1

            elif src_exists and not dst_exists:
                if displaced and (
                    os.path.exists(displaced) or os.path.islink(displaced)
                ):
                    try:
                        resilient_move(displaced, dst)
                    except OSError as exc:
                        logger.warning(
                            "Could not restore displaced file %s -> %s during reconciliation: %s",
                            displaced,
                            dst,
                            exc,
                        )
                _queue_reset_doc_path(base_dir, src_rel)
                _queue_failed(sid, seq, STATUS_ABORTED)
                reconciled_count += 1

            elif src_exists and dst_exists:
                if same_file_content(src, dst):
                    try:
                        if os.path.samefile(src, dst):
                            os.unlink(dst)
                        else:
                            resilient_remove(dst)
                        _queue_reset_doc_path(base_dir, src_rel)
                        _queue_failed(
                            sid,
                            seq,
                            STATUS_ABORTED,
                            "Incomplete move left duplicate destination; duplicate removed and source preserved.",
                        )
                    except OSError as exc:
                        logger.warning(
                            "Could not remove duplicate destination during reconciliation: %s",
                            exc,
                        )
                        _queue_failed(
                            sid,
                            seq,
                            STATUS_FAILED_CONFLICT,
                            f"Reconciliation conflict for {entry_id}: duplicate destination could not be removed: {exc}",
                        )
                else:
                    logger.warning(
                        "Reconciliation conflict for %s: %s differs from %s; keeping both files.",
                        entry_id,
                        dst,
                        src,
                    )
                    _queue_reset_doc_path(base_dir, src_rel)
                    _queue_failed(sid, seq, STATUS_FAILED_CONFLICT)
                reconciled_count += 1

            else:
                _queue_failed(sid, seq, STATUS_FAILED_MISSING)
                reconciled_count += 1

            if len(pending_completions) >= batch_size:
                _flush_reconcile_batch()

            self.emit_telemetry(
                "reconciliation_progress",
                {
                    "entry_id": entry_id,
                    "reconciled_count": reconciled_count,
                    "total_incomplete": len(incomplete),
                    "timestamp": time.time(),
                },
            )

        _flush_reconcile_batch()

        self.emit_telemetry(
            "reconciliation_finish",
            {
                "reconciled_count": reconciled_count,
                "total_incomplete": len(incomplete),
                "timestamp": time.time(),
            },
        )
        logger.info(
            "Headless reconciliation complete. %d entries reconciled.", reconciled_count
        )
        return reconciled_count

    def count_purge_session(self, session_id: str) -> int:
        """Count all move records that ``purge_session`` would delete for ``session_id``."""
        return self._count_where("session_id = ?", (str(session_id),))

    def count_purge_completed(self, session_id: str | None = None) -> int:
        """Count completed move records that ``purge_completed`` would delete."""
        where = "state IN ('done', 'verified', 'exported_to_trash')"
        params: tuple[Any, ...] = ()
        if session_id is not None:
            where += " AND session_id = ?"
            params = (str(session_id),)
        return self._count_where(where, params)

    def count_purge_failed(
        self, session_id: str | None = None, status_filter: str | None = None
    ) -> int:
        """Count ``failed`` move records that ``purge_failed`` would delete."""
        clauses = ["state = 'failed'"]
        params: list[Any] = []
        if session_id is not None:
            clauses.append("session_id = ?")
            params.append(str(session_id))
        if status_filter:
            clauses.append("(error = ? OR error LIKE ?)")
            params.extend([status_filter, f"{status_filter}:%"])
        return self._count_where(" AND ".join(clauses), tuple(params))

    def _build_purge_filter_where(
        self,
        *,
        session_id: str | None = None,
        include_completed: bool = False,
        include_failed: bool = False,
        include_aborted: bool = False,
    ) -> tuple[str, tuple[Any, ...]]:
        """Build a composable SQL WHERE clause for multi-status purge queries."""
        status_clauses: list[str] = []
        params: list[Any] = []
        if include_completed:
            status_clauses.append("state IN ('done', 'verified', 'exported_to_trash')")
        if include_failed:
            status_clauses.append("state = 'failed'")
        elif include_aborted:
            status_clauses.append("(state = 'failed' AND (error = ? OR error LIKE ?))")
            params.extend(["ABORTED", "ABORTED:%"])

        if status_clauses:
            where_sql = (
                f"({' OR '.join(status_clauses)})"
                if len(status_clauses) > 1
                else status_clauses[0]
            )
            if session_id is not None:
                where_sql = f"{where_sql} AND session_id = ?"
                params.append(str(session_id))
            return where_sql, tuple(params)

        if session_id is not None:
            return "session_id = ?", (str(session_id),)
        return "state IN ('done', 'verified', 'exported_to_trash', 'failed')", ()

    def count_purge_by_filters(
        self,
        *,
        session_id: str | None = None,
        include_completed: bool = False,
        include_failed: bool = False,
        include_aborted: bool = False,
    ) -> int:
        """Count move records matching the union of requested purge status filters."""
        where_sql, params = self._build_purge_filter_where(
            session_id=session_id,
            include_completed=include_completed,
            include_failed=include_failed,
            include_aborted=include_aborted,
        )
        return self._count_where(where_sql, params)

    def count_purge_all(self) -> int:
        """Count all completed and failed move records that an unfiltered purge would delete."""
        return self._count_where(
            "state IN ('done', 'verified', 'exported_to_trash', 'failed')", ()
        )

    def _count_where(self, where_sql: str, params: tuple[Any, ...]) -> int:
        conn = get_db_connection(self.db_path)
        row = conn.execute(
            f"SELECT COUNT(*) FROM moves WHERE {where_sql}", params
        ).fetchone()
        return int(row[0]) if row else 0

    def purge_by_filters(
        self,
        *,
        session_id: str | None = None,
        include_completed: bool = False,
        include_failed: bool = False,
        include_aborted: bool = False,
    ) -> int:
        """Delete move records matching the union of requested purge status filters."""
        where_sql, params = self._build_purge_filter_where(
            session_id=session_id,
            include_completed=include_completed,
            include_failed=include_failed,
            include_aborted=include_aborted,
        )
        return self._writer.execute_write(self._delete_where, where_sql, params)

    def purge_session(self, session_id: str) -> int:
        """Delete all move records for ``session_id``."""
        return self._writer.execute_write(
            self._delete_where, "session_id = ?", (str(session_id),)
        )

    def purge_completed(self, session_id: str | None = None) -> int:
        """Delete completed (``done``, ``verified``, and ``exported_to_trash``) move records."""
        where = "state IN ('done', 'verified', 'exported_to_trash')"
        params: tuple[Any, ...] = ()
        if session_id is not None:
            where += " AND session_id = ?"
            params = (str(session_id),)
        return self._writer.execute_write(self._delete_where, where, params)

    def purge_failed(
        self, session_id: str | None = None, status_filter: str | None = None
    ) -> int:
        """Delete ``failed`` move records, optionally restricted by session or failure code."""
        clauses = ["state = 'failed'"]
        params: list[Any] = []
        if session_id is not None:
            clauses.append("session_id = ?")
            params.append(str(session_id))
        if status_filter:
            clauses.append("(error = ? OR error LIKE ?)")
            params.extend([status_filter, f"{status_filter}:%"])
        return self._writer.execute_write(
            self._delete_where, " AND ".join(clauses), tuple(params)
        )

    def _delete_where(self, where_sql: str, params: tuple[Any, ...]) -> int:
        conn = get_db_connection(self.db_path)
        with conn:
            cursor = conn.execute(f"DELETE FROM moves WHERE {where_sql}", params)
        return max(cursor.rowcount, 0)

    def _insert_intent(self, session_id, src, dst, src_sha256, size) -> int:
        now = time.time()
        conn = get_db_connection(self.db_path)
        with conn:
            cursor = conn.execute(
                """
                INSERT INTO moves (
                    session_id, seq, src, dst, src_sha256, size, state,
                    created_at, updated_at
                )
                SELECT ?, COALESCE(MAX(seq), 0) + 1, ?, ?, ?, ?, 'intent', ?, ?
                FROM moves WHERE session_id = ?
                """,
                (session_id, src, dst, src_sha256, size, now, now, session_id),
            )
            row = conn.execute(
                "SELECT seq FROM moves WHERE id = ?", (cursor.lastrowid,)
            ).fetchone()
        return int(row[0])

    def _insert_intents(
        self,
        session_id: str,
        items: list[tuple[str, str, str | None, int | None]],
    ) -> list[int]:
        now = time.time()
        conn = get_db_connection(self.db_path)
        with conn:
            row = conn.execute(
                "SELECT COALESCE(MAX(seq), 0) FROM moves WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            base_seq = int(row[0]) if row else 0
            seqs: list[int] = []
            rows_to_insert: list[tuple[Any, ...]] = []
            for offset, (src, dst, src_sha256, size) in enumerate(items, start=1):
                seq = base_seq + offset
                seqs.append(seq)
                rows_to_insert.append(
                    (session_id, seq, src, dst, src_sha256 or None, size, now, now)
                )
            conn.executemany(
                """
                INSERT INTO moves (
                    session_id, seq, src, dst, src_sha256, size, state,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, 'intent', ?, ?)
                """,
                rows_to_insert,
            )
        return seqs

    @staticmethod
    def _has_failed_move_on_conn(conn: Any, session_id: str, src: str) -> bool:
        if os.path.normcase("A") == "A":
            abs_src = os.path.abspath(src)
            if abs_src == src:
                row = conn.execute(
                    "SELECT 1 FROM moves WHERE session_id = ? AND state = ? AND src = ? LIMIT 1",
                    (session_id, FAILED, src),
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT 1 FROM moves WHERE session_id = ? AND state = ? AND src IN (?, ?) LIMIT 1",
                    (session_id, FAILED, src, abs_src),
                ).fetchone()
            return row is not None
        norm_src = _norm_ledger_path(src)
        rows = conn.execute(
            "SELECT src FROM moves WHERE session_id = ? AND state = ?",
            (session_id, FAILED),
        ).fetchall()
        return any(_norm_ledger_path(str(r[0] or "")) == norm_src for r in rows)

    def _insert_failed_moves(
        self,
        session_id: str,
        items: list[tuple[str, str, str | None, int | None, str | None]],
    ) -> list[int]:
        now = time.time()
        conn = get_db_connection(self.db_path)
        with conn:
            to_insert: list[tuple[str, str, str | None, int | None, str | None]] = []
            if len(items) == 1:
                src, dst, src_sha256, size, err_msg = items[0]
                if not self._has_failed_move_on_conn(conn, session_id, src):
                    to_insert.append((src, dst, src_sha256, size, err_msg))
            else:
                existing_rows = conn.execute(
                    "SELECT src FROM moves WHERE session_id = ? AND state = ?",
                    (session_id, FAILED),
                ).fetchall()
                existing_failed = {
                    _norm_ledger_path(str(r[0] or "")) for r in existing_rows
                }
                for src, dst, src_sha256, size, err_msg in items:
                    norm_src = _norm_ledger_path(src)
                    if norm_src in existing_failed:
                        continue
                    existing_failed.add(norm_src)
                    to_insert.append((src, dst, src_sha256, size, err_msg))
            if not to_insert:
                return []
            row = conn.execute(
                "SELECT COALESCE(MAX(seq), 0) FROM moves WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            base_seq = int(row[0]) if row else 0
            seqs: list[int] = []
            rows_to_insert: list[tuple[Any, ...]] = []
            for offset, (src, dst, src_sha256, size, err_msg) in enumerate(
                to_insert, start=1
            ):
                seq = base_seq + offset
                seqs.append(seq)
                rows_to_insert.append(
                    (
                        session_id,
                        seq,
                        src,
                        dst,
                        src_sha256 or None,
                        size,
                        FAILED,
                        err_msg,
                        now,
                        now,
                    )
                )
            conn.executemany(
                """
                INSERT INTO moves (
                    session_id, seq, src, dst, src_sha256, size, state, error,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                rows_to_insert,
            )
        return seqs

    def _complete_batch(
        self, session_id: str, completions: list[dict[str, Any]]
    ) -> None:
        conn = get_db_connection(self.db_path)
        with conn:
            self._apply_completions_on_conn(conn, session_id, completions)

    def _apply_completions_on_conn(
        self,
        conn: Any,
        session_id: str,
        completions: Sequence[dict[str, Any]],
    ) -> None:
        now = time.time()
        for item in completions:
            sid = str(item.get("session_id") or session_id)
            seq = int(item["seq"])
            state = str(item["state"])
            allowed = _BATCH_ALLOWED_FROM[state]
            rowcount = _update_move_state_on_conn(
                conn,
                sid,
                seq,
                state,
                allowed,
                dst=item.get("dst"),
                displaced=item.get("displaced"),
                error=item.get("error"),
                updated_at=now,
                retry_count=item.get("retry_count"),
                dead_lettered_at=item.get("dead_lettered_at"),
            )
            if rowcount != 1 and item.get("required", True):
                raise ValueError(
                    f"Move {sid}#{seq} cannot become {state!r}: "
                    f"it is missing or not in {allowed}."
                )

    def _change_state(self, session_id, seq, state, **fields) -> None:
        # Raised here, not on the writer, where an exception rolls back its open session.
        changed = self._writer.execute_write(
            self._transition, str(session_id), int(seq), state, **fields
        )
        if not changed:
            raise ValueError(
                f"Move {session_id}#{seq} cannot become {state!r}: "
                f"it is missing or not in {_ALLOWED_FROM[state]}."
            )

    def _transition(
        self, session_id, seq, state, dst=None, displaced=None, error=None
    ) -> bool:
        conn = get_db_connection(self.db_path)
        with conn:
            rowcount = _update_move_state_on_conn(
                conn,
                session_id,
                seq,
                state,
                _ALLOWED_FROM[state],
                dst=dst,
                displaced=displaced,
                error=error,
                updated_at=time.time(),
            )
        return rowcount == 1


def _norm_ledger_path(path: str) -> str:
    """Normalize a filesystem path for cross-entry ledger matching."""
    return os.path.normcase(os.path.abspath(path)) if path else ""


def filter_unresolved_failed_entries(
    ledger: MoveLedger,
    pending_failed: list[dict[str, Any]],
    *,
    entry_ids: Sequence[str] | None = None,
    latest: bool = False,
    include_dead_letter: bool = False,
    dead_letter_only: bool = False,
) -> list[dict[str, Any]]:
    """Filter failed ledger entries to unresolved items lacking a newer verified move.

    Parameters
    ----------
    ledger : MoveLedger
        Ledger instance used to inspect session moves for newer verified outcomes.
    pending_failed : list[dict[str, Any]]
        Failed entries returned by ``MoveLedger.get_pending_entries(failed_only=True)``.
    entry_ids : Sequence[str] | None, optional
        Explicit entry IDs (``<session_id>:<seq>``) to retain without deduplication.
    latest : bool, optional
        When ``True``, restrict results to the most recent session with failures.
    include_dead_letter : bool, optional
        When ``True``, include dead-lettered entries alongside retryable entries.
        Defaults to ``False`` so dead-lettered entries are excluded from default retry runs.
    dead_letter_only : bool, optional
        When ``True``, return only unresolved dead-lettered entries.

    Returns
    -------
    list[dict[str, Any]]
        Unresolved failed ledger entries ordered from oldest to newest.
    """
    if not pending_failed:
        return []

    max_verified_seq: dict[tuple[str, str], int] = {}
    session_ids: list[str] = []
    seen_sessions: set[str] = set()
    for entry in pending_failed:
        sid = str(entry.get("session_id") or "")
        if not sid or sid in seen_sessions:
            continue
        seen_sessions.add(sid)
        session_ids.append(sid)

    if session_ids:
        use_batched_sql = (
            isinstance(ledger, MoveLedger) and "list_moves" not in ledger.__dict__
        )
        if use_batched_sql:
            conn = get_db_connection(ledger.db_path)
            sessions_with_moves: set[str] = set()
            moves_table_available = True
            for chunk in _iter_chunks(session_ids):
                placeholders = ", ".join("?" for _ in chunk)
                try:
                    present_rows = conn.execute(
                        f"SELECT DISTINCT session_id FROM moves "
                        f"WHERE session_id IN ({placeholders})",
                        tuple(chunk),
                    ).fetchall()
                except DB_ERRORS:
                    moves_table_available = False
                    break
                sessions_with_moves.update(str(row[0]) for row in present_rows)

            present_sids = (
                [sid for sid in session_ids if sid in sessions_with_moves]
                if moves_table_available
                else []
            )
            for chunk in _iter_chunks(present_sids):
                placeholders = ", ".join("?" for _ in chunk)
                try:
                    verified_rows = conn.execute(
                        f"SELECT session_id, src, MAX(seq) FROM moves "
                        f"WHERE session_id IN ({placeholders}) "
                        f"AND state IN (?, ?) "
                        f"GROUP BY session_id, src",
                        (*chunk, VERIFIED, EXPORTED_TO_TRASH),
                    ).fetchall()
                except DB_ERRORS:
                    break
                for sid_val, src_val, max_seq in verified_rows:
                    if max_seq is None:
                        continue
                    key = (str(sid_val), _norm_ledger_path(str(src_val or "")))
                    seq_int = int(max_seq)
                    if seq_int > max_verified_seq.get(key, -1):
                        max_verified_seq[key] = seq_int

            legacy_sids = [sid for sid in session_ids if sid not in sessions_with_moves]
            for sid in legacy_sids:
                try:
                    legacy_moves = _read_legacy_moves_for_session(conn, sid)
                except DB_ERRORS:
                    legacy_moves = []
                for move in legacy_moves:
                    if move.state in (VERIFIED, EXPORTED_TO_TRASH):
                        key = (sid, _norm_ledger_path(move.src))
                        prev = max_verified_seq.get(key, -1)
                        if move.seq > prev:
                            max_verified_seq[key] = move.seq
        else:
            for sid in session_ids:
                for move in ledger.list_moves(sid):
                    if move.state in (VERIFIED, EXPORTED_TO_TRASH):
                        key = (sid, _norm_ledger_path(move.src))
                        prev = max_verified_seq.get(key, -1)
                        if move.seq > prev:
                            max_verified_seq[key] = move.seq

    unresolved: list[dict[str, Any]] = []
    for entry in pending_failed:
        sid = str(entry.get("session_id") or "")
        src = str(entry.get("source_path") or "")
        seq = int(entry.get("seq", -1))
        if max_verified_seq.get((sid, _norm_ledger_path(src)), -1) > seq:
            continue
        unresolved.append(entry)

    if entry_ids:
        wanted = {str(eid).strip() for eid in entry_ids if str(eid).strip()}
        unresolved = [e for e in unresolved if str(e.get("entry_id") or "") in wanted]
    else:
        latest_by_src: dict[tuple[str, str], dict[str, Any]] = {}
        order: list[tuple[str, str]] = []
        for entry in unresolved:
            key = (
                str(entry.get("session_id") or ""),
                _norm_ledger_path(str(entry.get("source_path") or "")),
            )
            if key not in latest_by_src:
                order.append(key)
            latest_by_src[key] = entry
        unresolved = [latest_by_src[k] for k in order]

    if dead_letter_only:
        unresolved = [
            e
            for e in unresolved
            if e.get("dead_lettered_at") is not None or bool(e.get("is_dead_letter"))
        ]
    elif not include_dead_letter:
        unresolved = [
            e
            for e in unresolved
            if e.get("dead_lettered_at") is None and not bool(e.get("is_dead_letter"))
        ]

    if latest and unresolved:
        latest_sid = str(unresolved[-1].get("session_id") or "")
        unresolved = [
            e for e in unresolved if str(e.get("session_id") or "") == latest_sid
        ]

    return unresolved


def get_unresolved_failed_entries(
    ledger: MoveLedger | None = None,
    *,
    db_path: str | None = None,
    session_id: str | None = None,
    entry_ids: Sequence[str] | None = None,
    latest: bool = False,
    include_dead_letter: bool = False,
    dead_letter_only: bool = False,
) -> list[dict[str, Any]]:
    """Query ``MoveLedger`` for unresolved failed move entries shared by CLI and TUI.

    Parameters
    ----------
    ledger : MoveLedger | None, optional
        Existing ledger instance. When omitted, opens a read-only ``MoveLedger``
        pointing at ``db_path`` or the default app store database.
    db_path : str | None, optional
        Explicit SQLite store path when ``ledger`` is not supplied.
    session_id : str | None, optional
        Optional session ID filter.
    entry_ids : Sequence[str] | None, optional
        Optional explicit entry IDs to retain.
    latest : bool, optional
        When ``True``, restrict to the latest session with unresolved failures.
    include_dead_letter : bool, optional
        When ``True``, include dead-lettered entries alongside retryable entries.
    dead_letter_only : bool, optional
        When ``True``, return only unresolved dead-lettered entries.

    Returns
    -------
    list[dict[str, Any]]
        Deduplicated unresolved failed ledger entries.
    """
    active_ledger = ledger
    if active_ledger is None:
        if db_path is None:
            from app.config import get_app_dir
            from app.core.store import STORE_FILENAME

            resolved_path = str(get_app_dir() / STORE_FILENAME)
        else:
            resolved_path = db_path
        if not resolved_path or not os.path.exists(resolved_path):
            return []
        active_ledger = MoveLedger(db_path=resolved_path, auto_init=False)

    raw_failed = active_ledger.get_pending_entries(
        session_id=session_id,
        failed_only=True,
    )
    return filter_unresolved_failed_entries(
        active_ledger,
        raw_failed,
        entry_ids=entry_ids,
        latest=latest,
        include_dead_letter=include_dead_letter,
        dead_letter_only=dead_letter_only,
    )
