"""Sortify's one app store (ADR 0008).

All state lives in one encrypted SQLite file under the app directory, with one
list of numbered migrations. The per-session databases that older versions left
in the session folder are copied in once, the first time the store opens.
"""

import contextlib
import json
import logging
import os
import stat
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from app.core.cache import CacheManager, _cache_db_baseline
from app.core.db import (
    Database,
    _backfill_quarantine_query_columns,
    _main_db_baseline,
    _migrate_create_review_queue_table,
    _migrate_purge_legacy_index_and_plaintext_vectors,
    _migrate_purge_sensitive_document_vectors,
    _migrate_quarantine_query_indexes,
    _migrate_review_queue_provenance_columns,
    _normalize_quarantine_base_dir,
    migrate_add_user_verified_target_name,
)
from app.core.db_conn import DB_ERRORS, get_db_connection
from app.core.exceptions import CryptoError
from app.core.history import HistoryManager, _history_db_baseline
from app.core.ledger import _create_key_audit_ledger_schema, _flush_buffered_key_audits
from app.core.migrations import (
    Migration,
    _is_migrated_in_scope,
    _mark_migrated_in_scope,
    migrate,
)
from app.core.moves import (
    _migrate_moves_dst_index,
    _migrate_moves_path_fts,
    _migrate_moves_pending_state_index,
    _migrate_moves_retry_dead_letter,
    _migrate_session_summary_meta,
    import_sidecar_ledger,
    import_step_ledger,
    import_transaction_ledger,
    migrate_add_moves,
    migrate_import_legacy_moves,
    migrate_moves_exported_to_trash,
)

STORE_FILENAME = "sortify.db"

# Per-session files older versions wrote, in import order.
LEGACY_HISTORY_DB = "history.db"
LEGACY_MAIN_DB = "autosorter.db"
LEGACY_SIDECAR_LEDGER_DB = "transaction_ledger.db"
_LEGACY_FILENAMES = (
    LEGACY_HISTORY_DB,
    LEGACY_MAIN_DB,
    LEGACY_SIDECAR_LEDGER_DB,
)

_LegacyAppFileFingerprint = tuple[str, bool, int, int, int, int]
_LegacyRootFingerprint = tuple[bool, int, int, int, tuple[str, ...]]
_LegacyScanFingerprint = tuple[
    tuple[int, int],
    tuple[_LegacyAppFileFingerprint, ...],
    _LegacyRootFingerprint,
]

_legacy_scan_cache_lock = threading.Lock()
_legacy_scan_cache: dict[tuple[str, str], _LegacyScanFingerprint] = {}
_legacy_scan_state = threading.local()


def _normalize_cache_path(path: Path) -> str:
    return os.path.normcase(str(path.expanduser().resolve()))


def _legacy_scan_fingerprint(
    store: "Store", session_root: Path
) -> _LegacyScanFingerprint | None:
    try:
        store_stat = os.stat(store.path)
    except OSError:
        return None
    store_identity = (store_stat.st_dev, store_stat.st_ino)

    app_files: list[_LegacyAppFileFingerprint] = []
    for name in _LEGACY_FILENAMES:
        candidate = store.app_dir / name
        try:
            st = os.stat(candidate)
        except OSError:
            app_files.append((name, False, 0, 0, 0, 0))
        else:
            if stat.S_ISREG(st.st_mode):
                app_files.append(
                    (name, True, st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)
                )
            else:
                app_files.append((name, False, 0, 0, 0, 0))

    try:
        root_stat = os.stat(session_root)
    except OSError:
        root_fp: _LegacyRootFingerprint = (False, 0, 0, 0, ())
    else:
        if not stat.S_ISDIR(root_stat.st_mode):
            root_fp = (False, 0, 0, 0, ())
        else:
            try:
                with os.scandir(session_root) as entries:
                    subfolders = tuple(
                        sorted(entry.name for entry in entries if entry.is_dir())
                    )
            except OSError:
                return None
            root_fp = (
                True,
                root_stat.st_dev,
                root_stat.st_ino,
                root_stat.st_mtime_ns,
                subfolders,
            )

    return (store_identity, tuple(app_files), root_fp)


def _store_initial(conn) -> None:
    """Create the documents, history and directory-cache tables in one file."""
    _main_db_baseline(conn)
    _history_db_baseline(conn)
    _cache_db_baseline(conn)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS legacy_imports (
            source_path TEXT PRIMARY KEY,
            imported_at REAL NOT NULL,
            row_count INTEGER NOT NULL
        )
    """)


def _migrate_key_audit_ledger(conn) -> None:
    """Create key_audit_ledger in sortify.db and import sidecar key_audit_ledger rows."""
    _create_key_audit_ledger_schema(conn)
    db_rows = conn.execute("PRAGMA database_list").fetchall()
    main_file = next((row[2] for row in db_rows if row[1] == "main" and row[2]), "")
    if not main_file:
        return
    main_path = Path(main_file)
    sidecar = main_path.parent / LEGACY_SIDECAR_LEDGER_DB
    if not sidecar.is_file():
        return
    try:
        if sidecar.resolve() == main_path.resolve():
            return
        src = get_db_connection(str(sidecar))
        _copy_table(src, conn, "key_audit_ledger")
    except (*DB_ERRORS, OSError, CryptoError, ValueError) as exc:
        logging.warning(
            f"Could not import key_audit_ledger from {sidecar} into {main_path}: {exc}"
        )


def _migrate_quarantine_and_moves_query_indexes(conn) -> None:
    """Add quarantine normalized columns/indexes and moves completed dst index."""
    for step in (_migrate_quarantine_query_indexes, _migrate_moves_dst_index):
        step(conn)


# Ordered schema migrations for the app store. Never edit one after release.
STORE_MIGRATIONS = (
    Migration(1, "initial", _store_initial),
    Migration(2, "moves", migrate_add_moves),
    Migration(3, "legacy_moves", migrate_import_legacy_moves),
    Migration(4, "moves_exported_to_trash", migrate_moves_exported_to_trash),
    Migration(5, "user_verified_target_name", migrate_add_user_verified_target_name),
    Migration(6, "key_audit_ledger", _migrate_key_audit_ledger),
    Migration(7, "session_summary_meta", _migrate_session_summary_meta),
    Migration(
        8,
        "purge_legacy_index_and_plaintext_vectors",
        _migrate_purge_legacy_index_and_plaintext_vectors,
    ),
    Migration(
        9,
        "quarantine_and_moves_query_indexes",
        _migrate_quarantine_and_moves_query_indexes,
    ),
    Migration(
        10,
        "moves_pending_state_index",
        _migrate_moves_pending_state_index,
    ),
    Migration(
        11,
        "review_queue_table",
        _migrate_create_review_queue_table,
    ),
    Migration(
        12,
        "moves_retry_dead_letter",
        _migrate_moves_retry_dead_letter,
    ),
    Migration(
        13,
        "moves_path_fts",
        _migrate_moves_path_fts,
    ),
    Migration(
        14,
        "review_queue_provenance_columns",
        _migrate_review_queue_provenance_columns,
    ),
    Migration(
        15,
        "purge_sensitive_document_vectors",
        _migrate_purge_sensitive_document_vectors,
    ),
)


@dataclass(frozen=True)
class Store:
    """The app store file and factories for the managers that read and write it."""

    app_dir: Path
    path: Path

    def database(self, worker) -> Database:
        """Return a Database on the store."""
        return Database(self.path, worker, migrations=STORE_MIGRATIONS)

    def cache(self, worker) -> CacheManager:
        """Return a CacheManager on the store."""
        return CacheManager(str(self.path), worker, migrations=STORE_MIGRATIONS)

    def history(self, db: Database, cache_manager: CacheManager) -> HistoryManager:
        """Return a HistoryManager on the store."""
        return HistoryManager(
            db, cache_manager, db_path=str(self.path), migrations=STORE_MIGRATIONS
        )


def open_store(
    app_dir: Path | str | None = None, legacy_session_root: Path | None = None
) -> Store:
    """Open (creating or migrating) the app store, then import old session databases.

    ``legacy_session_root`` is the folder whose subfolders hold per-session
    databases; it defaults to the session folder older versions used.
    """
    if app_dir is None:
        from app.config import get_app_dir

        app_dir = get_app_dir()
    app_dir = Path(app_dir)
    app_dir.mkdir(parents=True, exist_ok=True)
    store = Store(app_dir=app_dir, path=app_dir / STORE_FILENAME)
    store_existed = store.path.exists()

    conn = get_db_connection(str(store.path))
    if not _is_migrated_in_scope(store.path, STORE_MIGRATIONS):
        migrate(conn, STORE_MIGRATIONS, label=f"Store {store.path}")
        _mark_migrated_in_scope(store.path, STORE_MIGRATIONS)
    _flush_buffered_key_audits(store.path, conn=conn)

    if legacy_session_root is None:
        from app.core.path_utils import get_session_base_dir

        legacy_session_root = get_session_base_dir()
    session_root_path = Path(legacy_session_root)
    cache_key = (
        _normalize_cache_path(store.path),
        _normalize_cache_path(session_root_path),
    )
    fingerprint = _legacy_scan_fingerprint(store, session_root_path)
    if store_existed and fingerprint is not None:
        with _legacy_scan_cache_lock:
            if _legacy_scan_cache.get(cache_key) == fingerprint:
                return store

    _legacy_scan_state.last_had_failure = False
    import_legacy_sessions(store, session_root_path)
    had_failure = bool(getattr(_legacy_scan_state, "last_had_failure", False))
    with _legacy_scan_cache_lock:
        if not had_failure and fingerprint is not None:
            _legacy_scan_cache[cache_key] = fingerprint
        else:
            _legacy_scan_cache.pop(cache_key, None)
    return store


def import_legacy_sessions(store: Store, session_root: Path) -> int:
    """Copy every not-yet-imported old database into the store.

    Old databases sit in each subfolder of ``session_root`` and in the app
    directory itself. Newer files go first, so when two of them indexed the same
    document, the newer row is the one kept. A database that fails to import is
    logged and left in place, and the next open tries it again. Returns the
    number of databases imported.
    """
    folders = [store.app_dir]
    with contextlib.suppress(OSError):
        with os.scandir(session_root) as entries:
            folders.extend(Path(entry.path) for entry in entries if entry.is_dir())

    already_imported: set[str] = set()
    had_failure = False
    try:
        store_conn = get_db_connection(str(store.path))
        already_imported = {
            row[0]
            for row in store_conn.execute(
                "SELECT source_path FROM legacy_imports"
            ).fetchall()
        }
    except DB_ERRORS as exc:
        logging.warning(f"Could not read legacy_imports from {store.path}: {exc}")
        had_failure = True

    def _is_already_imported(candidate: Path) -> bool:
        try:
            return str(candidate.resolve()) in already_imported
        except OSError:
            return False

    sources: list[tuple[Path, Callable]] = []
    for folder in folders:
        for name, copy in (
            (LEGACY_HISTORY_DB, _copy_history),
            (LEGACY_MAIN_DB, _copy_main),
        ):
            candidate = folder / name
            if candidate.is_file() and not _is_already_imported(candidate):
                sources.append((candidate, copy))
        sidecar = folder / LEGACY_SIDECAR_LEDGER_DB
        if sidecar.is_file() and not _is_already_imported(sidecar):
            has_moves = _check_sidecar_moves(sidecar)
            if has_moves is None:
                had_failure = True
            elif has_moves:
                sources.append((sidecar, _copy_sidecar_ledger))

    sources.sort(key=lambda source: _mtime(source[0]), reverse=True)
    imported = 0
    for source, copy in sources:
        status = _import_one(store, source, copy)
        if status == "imported":
            imported += 1
        elif status == "failed":
            had_failure = True
    _legacy_scan_state.last_had_failure = had_failure
    return imported


def _mtime(path: Path) -> float:
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0


def _import_one(
    store: Store, source: Path, copy: Callable
) -> Literal["imported", "skipped", "failed"]:
    from app.core.path_utils import resolve_db_crypto

    source_key = str(source.resolve())
    conn = get_db_connection(str(store.path))
    if conn.in_transaction:
        conn.commit()
    already = conn.execute(
        "SELECT 1 FROM legacy_imports WHERE source_path = ?", (source_key,)
    ).fetchone()
    if already:
        return "skipped"

    try:
        legacy = get_db_connection(source_key)
        # Old versions encrypted document text, including the copies in history
        # snapshots, with the key of the main database next to it.
        main_db = source.parent / LEGACY_MAIN_DB
        crypto = (
            resolve_db_crypto(main_db) if main_db.is_file() else None,
            resolve_db_crypto(store.path),
        )
        conn.execute("BEGIN IMMEDIATE")
        try:
            row_count = copy(legacy, conn, *crypto)
            conn.execute(
                "INSERT INTO legacy_imports (source_path, imported_at, row_count) VALUES (?, ?, ?)",
                (source_key, time.time(), row_count),
            )
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
    except (*DB_ERRORS, OSError, CryptoError, ValueError) as e:
        logging.warning(f"Could not import {source} into the app store: {e}")
        return "failed"
    logging.info(f"Imported {row_count} rows from {source} into the app store.")
    return "imported"


def _columns(conn, table: str) -> list[str]:
    return [row[1] for row in conn.execute(f'PRAGMA table_info("{table}")')]


def _copy_table(
    src,
    dst,
    table: str,
    *,
    skip: tuple[str, ...] = (),
    transform: Callable[[dict], dict | None] | None = None,
) -> int:
    """Copy the columns ``table`` shares in both databases; existing keys win."""
    src_columns = set(_columns(src, table))
    if not src_columns:
        return 0
    columns = [c for c in _columns(dst, table) if c in src_columns and c not in skip]
    column_sql = ", ".join(f'"{c}"' for c in columns)
    rows = src.execute(f'SELECT {column_sql} FROM "{table}" ORDER BY rowid').fetchall()

    values = []
    for row in rows:
        record = dict(zip(columns, row))
        if transform is not None:
            record = transform(record)
            if record is None:
                continue
        values.append(tuple(record[c] for c in columns))
    if values:
        dst.executemany(
            f'INSERT OR IGNORE INTO "{table}" ({column_sql}) '
            f"VALUES ({', '.join('?' for _ in columns)})",
            values,
        )
    return len(values)


def _insert_decryption_quarantine_record(dst, record: dict, column: str) -> None:
    job_id = f"qjob_decryption_{uuid.uuid4().hex[:12]}"
    now = time.time()
    base_dir = record.get("base_dir") or record.get("session_id") or ""
    orig_path = record.get("filepath") or ""
    file_hash = record.get("file_hash")
    err_msg = f"Failed to decrypt {column} during legacy store migration"
    audit_log = json.dumps(
        [
            {
                "timestamp": now,
                "event": "DECRYPTION_FAILED",
                "status": "DECRYPTION_FAILED",
                "details": err_msg,
            }
        ]
    )
    base_dir_norm = _normalize_quarantine_base_dir(base_dir)
    dst.execute(
        """
        INSERT INTO quarantine_records (
            job_id, base_dir, base_dir_norm, original_filepath, staged_filepath,
            file_hash, approved_file_hash, status, policy_action, audit_log,
            created_at, updated_at, error_message
        ) VALUES (?, ?, ?, ?, ?, ?, NULL, 'DECRYPTION_FAILED', 'legacy_migration_reencryption', ?, ?, ?, ?)
        """,
        (
            job_id,
            base_dir,
            base_dir_norm,
            orig_path,
            orig_path,
            file_hash,
            audit_log,
            now,
            now,
            err_msg,
        ),
    )


def _reencrypt(
    column: str, old_crypto, new_crypto, dst=None
) -> Callable[[dict], dict | None]:
    """Re-encrypt ``column`` from the session key to the store key.

    If re-encryption fails due to a missing key or CryptoError, the row metadata is
    preserved with ``column`` set to None and an audit entry is created in
    ``quarantine_records`` with status DECRYPTION_FAILED.
    """

    def transform(record: dict) -> dict | None:
        cipher = record.get(column)
        if cipher is None:
            return record

        failed = False
        if old_crypto is None:
            failed = True
        else:
            try:
                record[column] = new_crypto.encrypt_text(
                    old_crypto.decrypt_text(cipher)
                )
            except CryptoError as e:
                logging.warning(
                    f"Decryption failed for {record.get('filepath')} in column '{column}': {e}"
                )
                failed = True

        if failed:
            record[column] = None
            if dst is not None:
                _insert_decryption_quarantine_record(dst, record, column)

        return record

    return transform


def _snapshot_session_ids(conn) -> set[str]:
    """Return session IDs marked with legacy ``undo_snapshot`` status in ``conn``."""
    cols = set(_columns(conn, "sessions"))
    if not {"session_id", "status"} <= cols:
        return set()
    rows = conn.execute(
        "SELECT session_id FROM sessions WHERE LOWER(COALESCE(status, '')) = 'undo_snapshot'"
    ).fetchall()
    return {str(r[0]) for r in rows if r[0] is not None}


def _copy_history(src, dst, old_crypto, new_crypto) -> int:
    snapshot_sids = _snapshot_session_ids(src)

    def _skip_snapshot_session(record: dict) -> dict | None:
        status_val = str(record.get("status") or "").strip().lower()
        sid_val = record.get("session_id")
        if status_val == "undo_snapshot" or (
            sid_val is not None and str(sid_val) in snapshot_sids
        ):
            return None
        return record

    def _skip_snapshot_children(record: dict) -> dict | None:
        sid_val = record.get("session_id")
        if sid_val is not None and str(sid_val) in snapshot_sids:
            return None
        return record

    reencrypt_doc = _reencrypt("extracted_text", old_crypto, new_crypto, dst=dst)

    def _transform_snapshot_doc(record: dict) -> dict | None:
        if _skip_snapshot_children(record) is None:
            return None
        return reencrypt_doc(record)

    count = _copy_table(src, dst, "sessions", transform=_skip_snapshot_session)
    count += _copy_table(src, dst, "snapshot_files", transform=_skip_snapshot_children)
    count += _copy_table(src, dst, "snapshot_cache", transform=_skip_snapshot_children)
    count += _copy_table(
        src,
        dst,
        "snapshot_documents",
        transform=_transform_snapshot_doc,
    )
    # step_id is a store-wide sequence; the copied steps get new ids in their old order.
    count += _copy_table(
        src,
        dst,
        "step_ledger",
        skip=("step_id",),
        transform=_skip_snapshot_children,
    )
    # The move ledger (ADR 0006): copy it where the old file has one, and build
    # it from the copied steps for the sessions it lacks.
    count += _copy_table(
        src,
        dst,
        "moves",
        skip=("id",),
        transform=_skip_snapshot_children,
    )
    count += import_step_ledger(dst)
    return count


def _copy_main(src, dst, old_crypto, new_crypto) -> int:
    count = _copy_table(
        src,
        dst,
        "documents",
        transform=_reencrypt("extracted_text", old_crypto, new_crypto, dst=dst),
    )
    count += _copy_table(src, dst, "transaction_ledger", skip=("id",))
    count += import_transaction_ledger(dst)
    count += _copy_table(src, dst, "quarantine_records")
    _backfill_quarantine_query_columns(dst)
    # Vectors, TF-IDF tables, model metadata and classification caches are
    # derived from the documents and rebuilt on the next analysis.
    return count


def _check_sidecar_moves(path: Path) -> bool | None:
    try:
        conn = get_db_connection(str(path))
        for table in ("transaction_ledger", "key_audit_ledger"):
            has_table = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                (table,),
            ).fetchone()
            if (
                has_table
                and conn.execute(f'SELECT 1 FROM "{table}" LIMIT 1').fetchone()
                is not None
            ):
                return True
        return False
    except (*DB_ERRORS, OSError, CryptoError, ValueError):
        return None


def _has_sidecar_moves(path: Path) -> bool:
    return bool(_check_sidecar_moves(path))


def _copy_sidecar_ledger(src, dst, old_crypto, new_crypto) -> int:
    del old_crypto, new_crypto
    count = import_sidecar_ledger(src, dst)
    count += _copy_table(src, dst, "key_audit_ledger")
    return count
