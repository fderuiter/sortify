"""Tests for the numbered migration runner (ADR 0008)."""

import sqlite3
from contextlib import closing

import pytest

from app.core.db import MAIN_DB_MIGRATIONS
from app.core.migrations import (
    Migration,
    StoreTooNewError,
    migrate,
    schema_version,
    table_columns,
)


def _tables(conn):
    return {
        r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }


@pytest.fixture
def conn(tmp_path):
    with closing(sqlite3.connect(tmp_path / "store.db")) as c:
        yield c


def _create(name):
    return lambda c: c.execute(f"CREATE TABLE {name} (x INTEGER)")


def test_applies_pending_migrations_in_order_once(conn):
    applied = []

    def record(version):
        def apply(c):
            applied.append(version)
            c.execute(f"CREATE TABLE t{version} (x INTEGER)")

        return apply

    migrations = [Migration(v, f"m{v}", record(v)) for v in (1, 2, 3)]

    assert migrate(conn, migrations[:2], label="test") == 2
    assert migrate(conn, migrations, label="test") == 3
    assert migrate(conn, migrations, label="test") == 3

    assert applied == [1, 2, 3]
    assert schema_version(conn) == 3
    assert {"t1", "t2", "t3"} <= _tables(conn)


def test_failed_migration_rolls_back_and_keeps_version(conn):
    def half_then_fail(c):
        c.execute("CREATE TABLE half (x INTEGER)")
        raise RuntimeError("boom")

    migrations = [
        Migration(1, "ok", _create("ok")),
        Migration(2, "bad", half_then_fail),
    ]

    with pytest.raises(RuntimeError, match="boom"):
        migrate(conn, migrations, label="test")

    assert schema_version(conn) == 1
    assert "ok" in _tables(conn)
    assert "half" not in _tables(conn)


def test_refuses_store_newer_than_code(conn):
    conn.execute("PRAGMA user_version = 9")
    with pytest.raises(StoreTooNewError, match="version 9"):
        migrate(conn, [Migration(1, "a", _create("a"))], label="test")
    assert schema_version(conn) == 9
    assert "a" not in _tables(conn)


@pytest.mark.parametrize("versions", [[2, 1], [1, 1], [0, 1], []])
def test_rejects_badly_numbered_lists(conn, versions):
    migrations = [
        Migration(v, str(v), _create(f"t{i}")) for i, v in enumerate(versions)
    ]
    with pytest.raises(ValueError):
        migrate(conn, migrations, label="test")


def test_main_baseline_upgrades_legacy_v6_database(conn):
    # A version 6 database from before the rating and model_signature columns.
    conn.execute(
        "CREATE TABLE documents (base_dir TEXT, filepath TEXT, file_hash TEXT, "
        "extracted_text TEXT, user_verified_target_path TEXT, "
        "PRIMARY KEY (base_dir, filepath))"
    )
    conn.execute(
        "CREATE TABLE document_vectors (base_dir TEXT, filepath TEXT, vector TEXT, "
        "PRIMARY KEY (base_dir, filepath))"
    )
    conn.execute("INSERT INTO documents VALUES ('b', 'f.txt', 'h', 't', NULL)")
    conn.execute("PRAGMA user_version = 6")
    conn.commit()

    assert (
        migrate(conn, MAIN_DB_MIGRATIONS, label="main")
        == MAIN_DB_MIGRATIONS[-1].version
    )

    assert "rating" in table_columns(conn, "documents")
    assert "user_verified_target_name" in table_columns(conn, "documents")
    assert "model_signature" in table_columns(conn, "document_vectors")
    assert {"quarantine_records", "jev_classification_cache"} <= _tables(conn)
    assert conn.execute("SELECT filepath FROM documents").fetchall() == [("f.txt",)]


def test_history_baseline_completes_old_snapshot_tables(conn):
    from app.core.history import HISTORY_DB_MIGRATIONS

    # A history.db from before link metadata and hashes were recorded.
    conn.execute(
        "CREATE TABLE sessions (session_id TEXT PRIMARY KEY, timestamp REAL, "
        "base_dir TEXT, status TEXT)"
    )
    conn.execute(
        "CREATE TABLE snapshot_files (session_id TEXT, original_rel_path TEXT, "
        "inode INTEGER, size INTEGER, mtime REAL)"
    )
    conn.execute(
        "CREATE TABLE snapshot_documents (session_id TEXT, filepath TEXT, "
        "file_hash TEXT, extracted_text TEXT)"
    )
    conn.commit()

    assert migrate(conn, HISTORY_DB_MIGRATIONS, label="history") == (
        HISTORY_DB_MIGRATIONS[-1].version
    )

    assert {"is_symlink", "file_hash", "link_type", "window_mode"} <= table_columns(
        conn, "snapshot_files"
    )
    assert "user_verified_target_path" in table_columns(conn, "snapshot_documents")
    assert "step_ledger" in _tables(conn)


@pytest.mark.parametrize(
    "module, attr, table",
    [
        ("app.core.cache", "CACHE_DB_MIGRATIONS", "directory_cache"),
        ("app.core.ledger", "LEDGER_DB_MIGRATIONS", "key_audit_ledger"),
    ],
)
def test_sidecar_baselines_create_their_tables(conn, module, attr, table):
    import importlib

    migrations = getattr(importlib.import_module(module), attr)
    assert migrate(conn, migrations, label=module) == migrations[-1].version
    assert table in _tables(conn)


def test_purge_migration_failure_rolls_back_and_preserves_prior_version(conn):
    """A failure during the v8->v9 purge migration rolls back deletions and keeps user_version at 8."""
    assert migrate(conn, MAIN_DB_MIGRATIONS[:2], label="main-v8") == 8
    conn.execute(
        "INSERT INTO tfidf_doc_terms (base_dir, filepath, term, tf) VALUES ('/b', 'voice.mp3', 'audio', 1)"
    )
    conn.execute(
        "INSERT INTO tfidf_vocab (base_dir, term, df) VALUES ('/b', 'audio', 1)"
    )
    conn.execute(
        "INSERT INTO document_vectors (base_dir, filepath, vector) VALUES ('/b', 'doc.txt', '[0.1, 0.2]')"
    )
    # Trigger an atomic failure during the second half (vector deletion) after TF-IDF terms were deleted
    conn.execute(
        """
        CREATE TRIGGER fail_vector_delete
        BEFORE DELETE ON document_vectors
        BEGIN
            SELECT RAISE(ABORT, 'simulated vector purge failure');
        END
        """
    )
    conn.commit()

    with pytest.raises(sqlite3.IntegrityError, match="simulated vector purge failure"):
        migrate(conn, MAIN_DB_MIGRATIONS, label="main-v9")

    assert schema_version(conn) == 8
    # TF-IDF deletion from the same transaction must have been rolled back
    assert (
        conn.execute(
            "SELECT COUNT(*) FROM tfidf_doc_terms WHERE filepath = 'voice.mp3'"
        ).fetchone()[0]
        == 1
    )
    assert (
        conn.execute("SELECT df FROM tfidf_vocab WHERE term = 'audio'").fetchone()[0]
        == 1
    )
    assert conn.execute("SELECT COUNT(*) FROM document_vectors").fetchone()[0] == 1


def _indexes(conn):
    return {
        r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'")
    }


@pytest.mark.cross_platform
def test_quarantine_query_indexes_migration_upgrades_and_backfills(tmp_path):
    """Upgrading MAIN_DB, STORE, and HISTORY_DB adds normalized columns, backfills rows, and creates indexes."""
    import json

    from app.core.history import HISTORY_DB_MIGRATIONS
    from app.core.store import STORE_MIGRATIONS

    # 1. MAIN_DB_MIGRATIONS v9 -> v10
    with closing(sqlite3.connect(tmp_path / "main.db")) as main_conn:
        assert migrate(main_conn, MAIN_DB_MIGRATIONS[:3], label="main-v9") == 9
        assert "base_dir_norm" not in table_columns(main_conn, "quarantine_records")
        assert "approved_file_hash" not in table_columns(
            main_conn, "quarantine_records"
        )
        main_conn.execute(
            """
            INSERT INTO quarantine_records (
                job_id, base_dir, original_filepath, staged_filepath,
                file_hash, status, policy_action, audit_log, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "j_rel_audit",
                "C:\\Users\\Alice\\Docs\\",
                "secret.pdf",
                ".quarantine/secret.pdf",
                "orig_hash_1",
                "RELEASED",
                "release",
                json.dumps(
                    [{"status": "RELEASED", "approved_file_hash": "appr_hash_1"}]
                ),
                100.0,
                101.0,
            ),
        )
        main_conn.execute(
            """
            INSERT INTO quarantine_records (
                job_id, base_dir, original_filepath, staged_filepath,
                file_hash, status, policy_action, audit_log, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "j_rel_file",
                "/Tmp/Workspace/",
                "plain.pdf",
                ".quarantine/plain.pdf",
                "file_hash_2",
                "RELEASED",
                "release",
                json.dumps([{"status": "RELEASED"}]),
                102.0,
                103.0,
            ),
        )
        main_conn.execute(
            """
            INSERT INTO quarantine_records (
                job_id, base_dir, original_filepath, staged_filepath,
                file_hash, status, policy_action, audit_log, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "j_staged",
                "/Tmp/Workspace",
                "hold.pdf",
                ".quarantine/hold.pdf",
                "file_hash_3",
                "STAGED",
                "quarantine",
                json.dumps([{"status": "STAGED"}]),
                104.0,
                104.0,
            ),
        )
        main_conn.commit()

        assert (
            migrate(main_conn, MAIN_DB_MIGRATIONS, label="main-head")
            == MAIN_DB_MIGRATIONS[-1].version
        )
        assert {"base_dir_norm", "approved_file_hash"} <= table_columns(
            main_conn, "quarantine_records"
        )
        rows = {
            row[0]: (row[1], row[2])
            for row in main_conn.execute(
                "SELECT job_id, base_dir_norm, approved_file_hash FROM quarantine_records"
            ).fetchall()
        }
        assert rows["j_rel_audit"] == ("c:/users/alice/docs", "appr_hash_1")
        assert rows["j_rel_file"] == ("/tmp/workspace", "file_hash_2")
        assert rows["j_staged"] == ("/tmp/workspace", None)
        assert {
            "idx_quarantine_records_base_dir_status",
            "idx_quarantine_records_base_dir_created",
            "idx_quarantine_records_released_file_hash",
            "idx_quarantine_records_released_approved_hash",
        } <= _indexes(main_conn)

    # 2. STORE_MIGRATIONS v8 -> v9
    with closing(sqlite3.connect(tmp_path / "store.db")) as store_conn:
        assert migrate(store_conn, STORE_MIGRATIONS[:8], label="store-v8") == 8
        assert "idx_moves_completed_dst_lower" not in _indexes(store_conn)
        store_conn.execute(
            """
            INSERT INTO quarantine_records (
                job_id, base_dir, original_filepath, staged_filepath,
                file_hash, status, policy_action, audit_log, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "s_rel",
                "/Var/Sortify/Box/",
                "doc.txt",
                ".quarantine/doc.txt",
                "shash",
                "RELEASED",
                "release",
                json.dumps([{"approved_file_hash": "s_approved"}]),
                200.0,
                201.0,
            ),
        )
        store_conn.commit()

        assert (
            migrate(store_conn, STORE_MIGRATIONS, label="store-head")
            == STORE_MIGRATIONS[-1].version
        )
        assert {
            "idx_quarantine_records_base_dir_status",
            "idx_quarantine_records_base_dir_created",
            "idx_quarantine_records_released_file_hash",
            "idx_quarantine_records_released_approved_hash",
            "idx_moves_completed_dst_lower",
        } <= _indexes(store_conn)
        row = store_conn.execute(
            "SELECT base_dir_norm, approved_file_hash FROM quarantine_records WHERE job_id = 's_rel'"
        ).fetchone()
        assert row == ("/var/sortify/box", "s_approved")

    # 3. HISTORY_DB_MIGRATIONS v5 -> v6
    with closing(sqlite3.connect(tmp_path / "history.db")) as hist_conn:
        assert migrate(hist_conn, HISTORY_DB_MIGRATIONS[:5], label="hist-v5") == 5
        assert "idx_moves_completed_dst_lower" not in _indexes(hist_conn)
        assert (
            migrate(hist_conn, HISTORY_DB_MIGRATIONS, label="hist-head")
            == HISTORY_DB_MIGRATIONS[-1].version
        )
        assert "idx_moves_completed_dst_lower" in _indexes(hist_conn)


def test_moves_pending_state_index_migrations_and_auto_init(tmp_path):
    """Upgrading v9 store or v6 history DB and fresh MoveLedger init create idx_moves_pending_state."""
    from app.core.db_conn import get_db_connection
    from app.core.history import HISTORY_DB_MIGRATIONS
    from app.core.moves import MoveLedger, _migrate_moves_pending_state_index
    from app.core.store import STORE_MIGRATIONS

    # 1. STORE_MIGRATIONS v9 -> v10
    with closing(sqlite3.connect(tmp_path / "store_v9.db")) as store_conn:
        assert migrate(store_conn, STORE_MIGRATIONS[:9], label="store-v9") == 9
        assert "idx_moves_pending_state" not in _indexes(store_conn)
        assert (
            migrate(store_conn, STORE_MIGRATIONS, label="store-head")
            == STORE_MIGRATIONS[-1].version
        )
        assert "idx_moves_pending_state" in _indexes(store_conn)

    # 2. HISTORY_DB_MIGRATIONS v6 -> v7
    with closing(sqlite3.connect(tmp_path / "history_v6.db")) as hist_conn:
        assert migrate(hist_conn, HISTORY_DB_MIGRATIONS[:6], label="hist-v6") == 6
        assert "idx_moves_pending_state" not in _indexes(hist_conn)
        assert (
            migrate(hist_conn, HISTORY_DB_MIGRATIONS, label="hist-head")
            == HISTORY_DB_MIGRATIONS[-1].version
        )
        assert "idx_moves_pending_state" in _indexes(hist_conn)

    # 3. Legacy DB without moves table is a safe no-op
    with closing(sqlite3.connect(tmp_path / "legacy_empty.db")) as legacy_conn:
        _migrate_moves_pending_state_index(legacy_conn)
        assert "idx_moves_pending_state" not in _indexes(legacy_conn)

    # 4. Fresh MoveLedger(auto_init=True) creates idx_moves_pending_state
    fresh_path = tmp_path / "fresh_ledger.db"
    MoveLedger(str(fresh_path), auto_init=True)
    fresh_conn = get_db_connection(str(fresh_path))
    assert "idx_moves_pending_state" in _indexes(fresh_conn)


@pytest.mark.cross_platform
def test_normalize_quarantine_base_dir_preserves_posix_rooted_paths_without_windows_drive(
    monkeypatch,
):
    """POSIX-rooted paths must not receive a Windows drive prefix via os.path.abspath."""
    from app.core import db as db_mod

    def _windows_like_abspath(path: str) -> str:
        if path.startswith("/"):
            return "D:" + path.replace("/", "\\")
        return path

    monkeypatch.setattr(db_mod.os.path, "abspath", _windows_like_abspath)

    assert db_mod._normalize_quarantine_base_dir("/Tmp/Workspace/") == "/tmp/workspace"
    assert db_mod._normalize_quarantine_base_dir("/Tmp/a/../Workspace") == (
        "/tmp/workspace"
    )
    assert db_mod._normalize_quarantine_base_dir("/") == "/"
    assert (
        db_mod._normalize_quarantine_base_dir("C:\\Users\\Alice\\Docs\\")
        == "c:/users/alice/docs"
    )
    assert (
        db_mod._normalize_quarantine_base_dir("\\\\Server\\Share\\Folder\\")
        == "//server/share/folder"
    )


def test_moves_path_fts_migration_backfill_idempotency_and_missing_fts5_guard(
    tmp_path,
):
    """Migration 13 creates moves_path_fts + triggers, backfills existing moves, is idempotent, and guards missing FTS5."""
    from app.core.moves import _migrate_moves_path_fts
    from app.core.store import STORE_MIGRATIONS

    # 1. Upgrade STORE_MIGRATIONS v12 -> v13 with pre-existing moves rows
    with closing(sqlite3.connect(tmp_path / "store_v12.db")) as conn:
        assert migrate(conn, STORE_MIGRATIONS[:12], label="store-v12") == 12
        with conn:
            conn.execute(
                "INSERT INTO sessions (session_id, timestamp, base_dir, status) "
                "VALUES ('s1', 1700000001.0, '/ws', 'completed')"
            )
            conn.execute(
                "INSERT INTO moves (session_id, seq, src, dst, state, created_at, updated_at) "
                "VALUES ('s1', 1, 'C:\\ws\\CAFÉ\\legacy_backfill.pdf', 'C:\\ws\\Docs\\legacy_backfill.pdf', 'done', 1.0, 1.0)"
            )
        assert (
            conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='moves_path_fts'"
            ).fetchone()
            is None
        )

        assert (
            migrate(conn, STORE_MIGRATIONS, label="store-head")
            == STORE_MIGRATIONS[-1].version
        )
        assert (
            conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='moves_path_fts'"
            ).fetchone()
            is not None
        )
        # Backfilled row is immediately searchable via slash-normalized trigram MATCH
        rows = conn.execute(
            "SELECT rowid FROM moves_path_fts WHERE moves_path_fts MATCH ?",
            ('"café/legacy_backfill"',),
        ).fetchall()
        assert len(rows) == 1

        # Triggers exist
        triggers = {
            r[0]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='trigger' AND tbl_name='moves'"
            ).fetchall()
        }
        assert {
            "trg_moves_path_fts_ai",
            "trg_moves_path_fts_au",
            "trg_moves_path_fts_ad",
        }.issubset(triggers)

        # Re-running _migrate_moves_path_fts directly is idempotent
        _migrate_moves_path_fts(conn)
        count_row = conn.execute("SELECT COUNT(*) FROM moves_path_fts").fetchone()
        assert count_row == (1,)

    # 2. Missing moves table is a safe no-op
    with closing(sqlite3.connect(tmp_path / "empty.db")) as empty_conn:
        _migrate_moves_path_fts(empty_conn)
        assert (
            empty_conn.execute(
                "SELECT 1 FROM sqlite_master WHERE name='moves_path_fts'"
            ).fetchone()
            is None
        )

    # 3. Missing FTS5 module support is caught cleanly without raising
    from app.core.db_conn import sqlite3 as db_sqlite3

    class _NoFts5Conn:
        def __init__(self, inner: sqlite3.Connection) -> None:
            self._inner = inner

        def execute(self, sql: str, params=()):
            if "USING fts5" in sql:
                raise db_sqlite3.OperationalError("no such module: fts5")
            return self._inner.execute(sql, params)

    with closing(sqlite3.connect(tmp_path / "no_fts5.db")) as inner_conn:
        assert migrate(inner_conn, STORE_MIGRATIONS[:12], label="store-v12-nofts") == 12
        _migrate_moves_path_fts(_NoFts5Conn(inner_conn))
        assert (
            inner_conn.execute(
                "SELECT 1 FROM sqlite_master WHERE name='moves_path_fts'"
            ).fetchone()
            is None
        )
