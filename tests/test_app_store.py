"""Tests for the one app store and its import of old session databases (ADR 0008)."""

import logging

import pytest

from smart_autosorter.core.cache import CacheManager
from smart_autosorter.core.db import Database
from smart_autosorter.core.db_conn import clear_connection_cache, get_db_connection
from smart_autosorter.core.db_worker import DBWorker
from smart_autosorter.core.history import HistoryManager
from smart_autosorter.core.migrations import StoreTooNewError, schema_version
from smart_autosorter.core.path_utils import resolve_db_crypto
from smart_autosorter.core.store import STORE_FILENAME, STORE_MIGRATIONS, open_store


@pytest.fixture
def worker():
    w = DBWorker()
    yield w
    w.stop()


@pytest.fixture
def base_dir(tmp_path):
    folder = tmp_path / "Downloads"
    folder.mkdir()
    (folder / "invoice.txt").write_text("invoice 42")
    return str(folder)


def _legacy_session(session_dir, worker, base_dir, text):
    """Write a session folder the way older versions did: one database of each kind."""
    import uuid

    session_dir.mkdir(parents=True)
    db = Database(session_dir / "autosorter.db", worker)
    cache = CacheManager(str(session_dir / "cache.db"), worker)
    history = HistoryManager(db, cache, str(session_dir / "history.db"))
    db.upsert_document(base_dir, "invoice.txt", "hash-1", text)
    db.set_user_verified_target_path(base_dir, "invoice.txt", "Finance")

    session_id = str(uuid.uuid4())
    session_crypto = resolve_db_crypto(session_dir / "autosorter.db")
    enc_text = session_crypto.encrypt_text(text)

    def _seed_legacy_history():
        conn = get_db_connection(history.db_path)
        with conn:
            conn.execute(
                "INSERT INTO sessions (session_id, timestamp, base_dir, status) "
                "VALUES (?, 100.0, ?, 'completed')",
                (session_id, base_dir),
            )
            conn.execute(
                "INSERT INTO snapshot_files (session_id, original_rel_path, inode, size, mtime) "
                "VALUES (?, 'invoice.txt', 1, 10, 100.0)",
                (session_id,),
            )
            conn.execute(
                "INSERT INTO snapshot_documents (session_id, filepath, file_hash, extracted_text, user_verified_target_path) "
                "VALUES (?, 'invoice.txt', 'hash-1', ?, 'Finance')",
                (session_id, enc_text),
            )
            conn.execute(
                "INSERT INTO step_ledger (session_id, source_path, target_path, original_path, timestamp) "
                "VALUES (?, ?, ?, ?, 100.0)",
                (
                    session_id,
                    f"{base_dir}/invoice.txt",
                    f"{base_dir}/Finance/x",
                    f"{base_dir}/invoice.txt",
                ),
            )

    worker.execute_write(_seed_legacy_history)
    return session_id


def _count(store, table):
    conn = get_db_connection(str(store.path))
    return conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]


def test_new_store_has_every_table_at_the_head_version(tmp_path):
    store = open_store(tmp_path / "app", legacy_session_root=tmp_path / "none")

    assert store.path == tmp_path / "app" / STORE_FILENAME
    conn = get_db_connection(str(store.path))
    assert schema_version(conn) == STORE_MIGRATIONS[-1].version
    tables = {
        r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }
    assert {
        "documents",
        "sessions",
        "snapshot_files",
        "step_ledger",
        "directory_cache",
        "quarantine_records",
        "legacy_imports",
        "key_audit_ledger",
    } <= tables


def test_managers_share_the_store_without_changing_its_version(tmp_path, worker):
    store = open_store(tmp_path / "app", legacy_session_root=tmp_path / "none")

    db = store.database(worker)
    cache = store.cache(worker)
    history = store.history(db, cache)

    assert db.db_path == cache.db_path == history.db_path == str(store.path)
    conn = get_db_connection(str(store.path))
    assert schema_version(conn) == STORE_MIGRATIONS[-1].version


def test_imports_old_sessions_once_and_reencrypts_text(tmp_path, worker, base_dir):
    sessions = tmp_path / "sessions"
    session_id = _legacy_session(sessions / "s1", worker, base_dir, "invoice 42")

    store = open_store(tmp_path / "app", legacy_session_root=sessions)
    db = store.database(worker)

    docs = {d[0]: d for d in db.get_all_documents(base_dir)}
    assert docs["invoice.txt"][1] == "invoice 42"

    conn = get_db_connection(str(store.path))
    assert conn.execute(
        "SELECT user_verified_target_path FROM documents WHERE filepath = 'invoice.txt'"
    ).fetchone() == ("Finance",)
    assert conn.execute(
        "SELECT status FROM sessions WHERE session_id = ?", (session_id,)
    ).fetchone()
    assert _count(store, "snapshot_files") == 1
    assert _count(store, "step_ledger") == 1

    store_crypto = resolve_db_crypto(store.path)
    (snapshot_text,) = conn.execute(
        "SELECT extracted_text FROM snapshot_documents WHERE session_id = ?",
        (session_id,),
    ).fetchone()
    assert store_crypto.decrypt_text(snapshot_text) == "invoice 42"

    open_store(tmp_path / "app", legacy_session_root=sessions)
    assert _count(store, "sessions") == 1
    assert _count(store, "snapshot_files") == 1
    assert _count(store, "step_ledger") == 1


def test_newer_session_wins_when_two_indexed_the_same_file(tmp_path, worker, base_dir):
    import os

    sessions = tmp_path / "sessions"
    _legacy_session(sessions / "old", worker, base_dir, "old text")
    _legacy_session(sessions / "new", worker, base_dir, "new text")
    for name, mtime in (("old", 1_000_000), ("new", 2_000_000)):
        for db_file in (sessions / name).glob("*.db"):
            os.utime(db_file, (mtime, mtime))

    store = open_store(tmp_path / "app", legacy_session_root=sessions)

    docs = {d[0]: d for d in store.database(worker).get_all_documents(base_dir)}
    assert docs["invoice.txt"][1] == "new text"
    assert _count(store, "sessions") == 2


def test_unreadable_session_database_is_skipped_and_retried(
    tmp_path, worker, base_dir, caplog
):
    sessions = tmp_path / "sessions"
    _legacy_session(sessions / "good", worker, base_dir, "invoice 42")
    broken = sessions / "broken"
    broken.mkdir()
    (broken / "history.db").write_bytes(b"not a database" * 100)

    with caplog.at_level(logging.WARNING):
        store = open_store(tmp_path / "app", legacy_session_root=sessions)

    assert _count(store, "sessions") == 1
    assert "Could not import" in caplog.text
    conn = get_db_connection(str(store.path))
    imported = {r[0] for r in conn.execute("SELECT source_path FROM legacy_imports")}
    assert str((broken / "history.db").resolve()) not in imported


def test_refuses_a_store_written_by_a_newer_version(tmp_path):
    store = open_store(tmp_path / "app", legacy_session_root=tmp_path / "none")
    conn = get_db_connection(str(store.path))
    conn.execute(f"PRAGMA user_version = {STORE_MIGRATIONS[-1].version + 1}")
    conn.commit()

    with pytest.raises(StoreTooNewError):
        open_store(tmp_path / "app", legacy_session_root=tmp_path / "none")


def test_text_without_its_key_is_left_for_re_extraction(tmp_path, worker, base_dir):
    sessions = tmp_path / "sessions"
    session_id = _legacy_session(sessions / "s1", worker, base_dir, "invoice 42")
    # Windows can't delete a database file while a connection to it is open.
    clear_connection_cache(only_current_and_inactive=False)
    (sessions / "s1" / "autosorter.db").unlink()

    store = open_store(tmp_path / "app", legacy_session_root=sessions)

    conn = get_db_connection(str(store.path))
    assert conn.execute(
        "SELECT 1 FROM sessions WHERE session_id = ?", (session_id,)
    ).fetchone()
    # Row metadata is preserved in snapshot_documents with extracted_text = None
    assert _count(store, "snapshot_documents") == 1
    (snapshot_text,) = conn.execute(
        "SELECT extracted_text FROM snapshot_documents WHERE session_id = ?",
        (session_id,),
    ).fetchone()
    assert snapshot_text is None
    # Audit record created in quarantine_records with status DECRYPTION_FAILED
    assert _count(store, "quarantine_records") == 1
    q_row = conn.execute(
        "SELECT status, policy_action, original_filepath FROM quarantine_records"
    ).fetchone()
    assert q_row[0] == "DECRYPTION_FAILED"
    assert q_row[1] == "legacy_migration_reencryption"
    assert q_row[2] == "invoice.txt"


def test_reencryption_failure_preserves_metadata_and_quarantines(
    tmp_path, worker, base_dir
):
    """Corrupted ciphertexts preserve metadata in documents/snapshot_documents and create quarantine records."""
    sessions = tmp_path / "sessions"
    session_id = _legacy_session(sessions / "s1", worker, base_dir, "good text")

    # Corrupt extracted_text in autosorter.db and history.db to cause CryptoError on decrypt
    clear_connection_cache(only_current_and_inactive=False)
    conn_main = get_db_connection(str(sessions / "s1" / "autosorter.db"))
    conn_main.execute("UPDATE documents SET extracted_text = X'1234567890ABCDEF'")
    conn_main.commit()

    conn_hist = get_db_connection(str(sessions / "s1" / "history.db"))
    conn_hist.execute(
        "UPDATE snapshot_documents SET extracted_text = X'1234567890ABCDEF'"
    )
    conn_hist.commit()
    clear_connection_cache(only_current_and_inactive=False)

    store = open_store(tmp_path / "app", legacy_session_root=sessions)
    conn = get_db_connection(str(store.path))

    # Verify documents metadata preserved
    doc_row = conn.execute(
        "SELECT filepath, file_hash, extracted_text, user_verified_target_path FROM documents WHERE filepath = 'invoice.txt'"
    ).fetchone()
    assert doc_row is not None
    assert doc_row[0] == "invoice.txt"
    assert doc_row[1] == "hash-1"
    assert doc_row[2] is None  # extracted_text set to None
    assert doc_row[3] == "Finance"  # user_verified_target_path intact

    # Verify snapshot_documents metadata preserved
    snap_row = conn.execute(
        "SELECT filepath, file_hash, extracted_text FROM snapshot_documents WHERE session_id = ?",
        (session_id,),
    ).fetchone()
    assert snap_row is not None
    assert snap_row[0] == "invoice.txt"
    assert snap_row[1] == "hash-1"
    assert snap_row[2] is None

    # Verify quarantine_records created for both decryption failures
    q_rows = conn.execute(
        "SELECT status, original_filepath, policy_action, error_message FROM quarantine_records WHERE status = 'DECRYPTION_FAILED'"
    ).fetchall()
    assert len(q_rows) == 2
    for r in q_rows:
        assert r[0] == "DECRYPTION_FAILED"
        assert r[1] == "invoice.txt"
        assert r[2] == "legacy_migration_reencryption"
        assert "Failed to decrypt extracted_text" in r[3]


def test_repeated_open_store_skips_legacy_imports_queries(
    tmp_path, worker, base_dir, monkeypatch
):
    from smart_autosorter.core import store as store_mod

    sessions = tmp_path / "sessions"
    _legacy_session(sessions / "s1", worker, base_dir, "invoice 1")
    _legacy_session(sessions / "s2", worker, base_dir, "invoice 2")

    app_dir = tmp_path / "app"
    store = open_store(app_dir, legacy_session_root=sessions)
    assert _count(store, "sessions") == 2

    traced_queries: list[str] = []
    conn = get_db_connection(str(store.path))
    conn.set_trace_callback(traced_queries.append)
    import_calls = 0
    real_import = store_mod.import_legacy_sessions

    def spy_import(s, root):
        nonlocal import_calls
        import_calls += 1
        return real_import(s, root)

    monkeypatch.setattr(store_mod, "import_legacy_sessions", spy_import)
    try:
        for _ in range(3):
            open_store(app_dir, legacy_session_root=sessions)
    finally:
        conn.set_trace_callback(None)

    assert import_calls == 0
    assert not any("legacy_imports" in q for q in traced_queries)


def test_open_store_cache_invalidates_on_new_folder_app_dir_file_and_store_recreate(
    tmp_path, worker, base_dir
):
    sessions = tmp_path / "sessions"
    _legacy_session(sessions / "s1", worker, base_dir, "invoice 1")

    app_dir = tmp_path / "app"
    store = open_store(app_dir, legacy_session_root=sessions)
    assert _count(store, "sessions") == 1

    # 1. New legacy subfolder invalidates cache.
    _legacy_session(sessions / "s2", worker, base_dir, "invoice 2")
    open_store(app_dir, legacy_session_root=sessions)
    assert _count(store, "sessions") == 2

    # 2. New legacy file dropped into app_dir invalidates cache.
    app_legacy_db = Database(app_dir / "autosorter.db", worker)
    app_legacy_db.upsert_document(base_dir, "report.txt", "hash-2", "quarterly report")
    open_store(app_dir, legacy_session_root=sessions)
    docs = {d[0]: d for d in store.database(worker).get_all_documents(base_dir)}
    assert "report.txt" in docs
    assert docs["report.txt"][1] == "quarterly report"

    # 3. Deleting and recreating sortify.db invalidates cache even if inode is reused.
    clear_connection_cache(only_current_and_inactive=False)
    store.path.unlink()
    recreated = open_store(app_dir, legacy_session_root=sessions)
    assert _count(recreated, "sessions") == 2


def test_failed_legacy_import_is_not_cached_and_retries_on_next_open(
    tmp_path, worker, base_dir, caplog
):
    sessions = tmp_path / "sessions"
    broken = sessions / "broken"
    broken.mkdir(parents=True)
    (broken / "history.db").write_bytes(b"not a database" * 100)

    app_dir = tmp_path / "app"
    with caplog.at_level(logging.WARNING):
        store = open_store(app_dir, legacy_session_root=sessions)
    assert _count(store, "sessions") == 0
    assert "Could not import" in caplog.text

    # Second open must still retry because the first scan had a failure.
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        open_store(app_dir, legacy_session_root=sessions)
    assert "Could not import" in caplog.text

    # Replacing the corrupt file inside the existing subfolder succeeds on next open.
    clear_connection_cache(only_current_and_inactive=False)
    (broken / "history.db").unlink()
    repaired_db = Database(broken / "autosorter.db", worker)
    repaired_db.upsert_document(base_dir, "recovered.txt", "hash-rec", "recovered")

    open_store(app_dir, legacy_session_root=sessions)
    docs = {d[0]: d for d in store.database(worker).get_all_documents(base_dir)}
    assert docs["recovered.txt"][1] == "recovered"


def test_direct_import_legacy_sessions_bypasses_open_store_cache(
    tmp_path, worker, base_dir
):
    from smart_autosorter.core.store import import_legacy_sessions

    sessions = tmp_path / "sessions"
    existing = sessions / "existing"
    existing.mkdir(parents=True)

    app_dir = tmp_path / "app"
    store = open_store(app_dir, legacy_session_root=sessions)
    assert _count(store, "documents") == 0

    # Drop a legacy DB into an already-existing subfolder without modifying session_root.
    legacy_db = Database(existing / "autosorter.db", worker)
    legacy_db.upsert_document(base_dir, "manual.txt", "hash-m", "manual import")

    imported = import_legacy_sessions(store, sessions)
    assert imported == 1
    docs = {d[0]: d for d in store.database(worker).get_all_documents(base_dir)}
    assert docs["manual.txt"][1] == "manual import"

    # Batched legacy_imports lookup skips already-imported DB on a second direct call.
    assert import_legacy_sessions(store, sessions) == 0
