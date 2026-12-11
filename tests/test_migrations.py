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
