"""Regression tests for lazy cache patching and primary-key lookups in Database."""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import patch

from smart_autosorter.core.db import Database, DBWorker, get_db_connection


def _make_db(
    tmp_path: Path, name: str = "lazy_cache_test.sqlite"
) -> tuple[Database, DBWorker]:
    worker = DBWorker()
    db = Database(tmp_path / name, worker)
    return db, worker


def _flush(worker: DBWorker) -> None:
    worker.execute_write(lambda: None)


def _explain_plan_details(conn: Any, sql: str, params: tuple[Any, ...]) -> list[str]:
    rows = conn.execute(f"EXPLAIN QUERY PLAN {sql}", params).fetchall()
    return [str(row[-1]) for row in rows]


def test_cold_cache_set_verified_target_zero_workspace_decryptions(
    tmp_path: Path,
) -> None:
    """20 new-file updates run 0 decryptions and 1 existing eligible file runs <= 1."""
    db, worker = _make_db(tmp_path, "cold_decrypt.sqlite")
    root = str(tmp_path / "ws_1000")
    try:
        docs = [
            (
                root,
                f"doc_{i:04d}.txt",
                f"hash_{i:04d}",
                f"Quarterly financial statement report number {i} for Acme Corp",
            )
            for i in range(1000)
        ]
        db.upsert_documents(docs)
        _flush(worker)

        db.invalidate_cache()
        assert db._cached_documents is None

        with patch.object(
            db.crypto, "decrypt_text", wraps=db.crypto.decrypt_text
        ) as spy_decrypt:
            for i in range(20):
                fp = f"new_{i:02d}.txt" if i % 2 == 0 else f"nested/new_{i:02d}.txt"
                db.set_user_verified_target_path(
                    root,
                    fp,
                    f"Target/Batch_{i % 4}",
                    target_name=f"Renamed_{i:02d}.txt",
                )

            assert spy_decrypt.call_count == 0
            assert db._cached_documents is None

        with patch.object(
            db.crypto, "decrypt_text", wraps=db.crypto.decrypt_text
        ) as spy_decrypt:
            db.set_user_verified_target_path(root, "doc_0000.txt", "Finance/Verified")
            assert spy_decrypt.call_count <= 1
            assert db._cached_documents is None

        conn = get_db_connection(db.db_path)
        with conn:
            tfidf_row = conn.execute(
                "SELECT 1 FROM tfidf_doc_terms WHERE base_dir = ? AND filepath = ? LIMIT 1",
                (root, "doc_0000.txt"),
            ).fetchone()
            assert tfidf_row is not None
    finally:
        worker.stop()


def test_cold_cache_non_tfidf_extension_skips_get_document(tmp_path: Path) -> None:
    """Non-TF-IDF-eligible extensions skip get_document precomputation."""
    db, worker = _make_db(tmp_path, "non_tfidf.sqlite")
    root = str(tmp_path / "ws_media")
    try:
        db.upsert_documents([(root, "song.mp3", "hash_mp3", None)])
        _flush(worker)
        db.invalidate_cache()

        with (
            patch.object(db, "get_document", wraps=db.get_document) as spy_get_doc,
            patch.object(
                db.crypto, "decrypt_text", wraps=db.crypto.decrypt_text
            ) as spy_decrypt,
        ):
            db.set_user_verified_target_path(root, "song.mp3", "Media/Audio")
            assert spy_get_doc.call_count == 0
            assert spy_decrypt.call_count == 0
            assert db._cached_documents is None
    finally:
        worker.stop()


def test_explain_query_plan_uses_primary_key_index_across_all_four_sites(
    tmp_path: Path,
) -> None:
    """All four SQL sites use sqlite_autoindex_documents_1 on (base_dir, filepath)."""
    db, worker = _make_db(tmp_path, "eqp.sqlite")
    root = str(tmp_path / "ws_eqp")
    captured: list[tuple[str, tuple[Any, ...]]] = []

    class _CapturingConn:
        def __init__(self, inner: Any) -> None:
            self._inner = inner

        def __enter__(self) -> _CapturingConn:
            self._inner.__enter__()
            return self

        def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> Any:
            return self._inner.__exit__(exc_type, exc, tb)

        def execute(self, sql: str, params: Any = ()) -> Any:
            if "FROM documents" in sql or "UPDATE documents" in sql:
                captured.append((sql, tuple(params)))
            return self._inner.execute(sql, params)

        def __getattr__(self, name: str) -> Any:
            return getattr(self._inner, name)

    def _wrapped_get_conn(path: str) -> Any:
        return _CapturingConn(get_db_connection(path))

    try:
        db.upsert_documents(
            [
                (root, "exact.pdf", "h1", "Exact doc"),
                (root, "sub/nested.pdf", "h2", "Nested doc"),
            ]
        )
        _flush(worker)

        with patch(
            "smart_autosorter.core.db.get_db_connection", side_effect=_wrapped_get_conn
        ):
            for fp in ("exact.pdf", "sub/nested.pdf"):
                db.set_user_verified_target_name(root, fp, "NameA.pdf")
                assert db.get_user_verified_target_name(root, fp) == "NameA.pdf"
                db.set_user_verified_target_path(
                    root, fp, "FolderA", target_name="NameB.pdf"
                )
                db.set_user_verified_target_path(root, fp, "FolderB")
                db.set_user_verified_target_path(root, fp, None)
                db.execute_batch_updates(
                    [{"type": "document_delete", "args": (root, fp)}]
                )
                _flush(worker)

        checked_sites: set[str] = set()
        conn = get_db_connection(db.db_path)
        with conn:
            for sql, params in captured:
                norm_sql = " ".join(sql.split())
                if norm_sql.startswith(
                    "SELECT user_verified_target_name FROM documents"
                ):
                    checked_sites.add("get_user_verified_target_name")
                elif norm_sql.startswith(
                    "UPDATE documents SET user_verified_target_name = ?"
                ):
                    checked_sites.add("set_user_verified_target_name")
                elif norm_sql.startswith(
                    "UPDATE documents SET user_verified_target_path = ?"
                ):
                    checked_sites.add("set_user_verified_target_path")
                elif norm_sql.startswith("DELETE FROM documents WHERE"):
                    checked_sites.add("document_delete")
                else:
                    continue

                assert "REPLACE(" not in norm_sql
                plans = _explain_plan_details(conn, sql, params)
                plan_text = " | ".join(plans)
                assert "sqlite_autoindex_documents_1" in plan_text, (
                    f"Expected PK index search for `{norm_sql}`, got: {plan_text}"
                )
                assert "base_dir=? AND filepath=?" in plan_text, (
                    f"Expected (base_dir, filepath) index lookup for `{norm_sql}`, got: {plan_text}"
                )
                assert "SCAN documents" not in plan_text, (
                    f"Unexpected table scan for `{norm_sql}`: {plan_text}"
                )

        assert checked_sites == {
            "get_user_verified_target_name",
            "set_user_verified_target_name",
            "set_user_verified_target_path",
            "document_delete",
        }
    finally:
        worker.stop()


def test_missing_row_insert_preserves_warm_dict_and_list_caches(tmp_path: Path) -> None:
    """Missing-row inserts patch warm dict-like and list caches without invalidation."""
    db, worker = _make_db(tmp_path, "warm_insert.sqlite")
    ws = tmp_path / "ws_warm"
    ws.mkdir()
    root = str(ws)
    new_disk_file = ws / "new_on_disk.txt"
    new_disk_file.write_text("hello world", encoding="utf-8")
    try:
        db.upsert_documents([(root, "existing.txt", "h_existing", "Existing body")])
        _flush(worker)

        # 1. Warm dict-like BoundedMemoryCache
        _ = db.get_all_documents(root)
        dict_cache = db._cached_documents
        assert dict_cache is not None
        assert db._cached_base_dir == root

        db.set_user_verified_target_path(
            root, "new_on_disk.txt", "Docs/New", target_name="Renamed_New.txt"
        )
        assert db._cached_documents is dict_cache
        assert db._cached_base_dir == root
        cached_entry = dict_cache.get("new_on_disk.txt")
        assert cached_entry is not None
        assert cached_entry[0] == "new_on_disk.txt"
        assert cached_entry[1] is None
        assert bool(cached_entry[2])  # hashed from disk
        assert cached_entry[3] == "Docs/New"

        # 2. Warm list cache
        list_cache: list[tuple[Any, ...]] = [
            ("existing.txt", "Existing body", "h_existing", None)
        ]
        db._cached_base_dir = root
        db._cached_documents = list_cache

        db.set_user_verified_target_path(root, "virtual/missing.txt", "Docs/Virtual")
        assert isinstance(db._cached_documents, list)
        assert db._cached_base_dir == root
        assert (
            "existing.txt",
            "Existing body",
            "h_existing",
            None,
        ) in db._cached_documents
        assert ("virtual/missing.txt", None, "", "Docs/Virtual") in db._cached_documents
    finally:
        worker.stop()


def test_forward_and_backslash_rows_and_target_clearing_semantics(
    tmp_path: Path,
) -> None:
    """Forward-slash and backslash DB rows work across all four sites and preserve semantics."""
    db, worker = _make_db(tmp_path, "slashes.sqlite")
    root = str(tmp_path / "ws_slashes")
    try:
        conn = get_db_connection(db.db_path)
        with conn:
            conn.execute(
                """
                INSERT INTO documents (
                    base_dir, filepath, file_hash, extracted_text,
                    user_verified_target_path, user_verified_target_name
                )
                VALUES (?, ?, ?, NULL, NULL, NULL), (?, ?, ?, NULL, NULL, NULL)
                """,
                (
                    root,
                    "sub/fwd.txt",
                    "h_fwd",
                    root,
                    "sub\\back.txt",
                    "h_back",
                ),
            )

        for query_fp, stored_fp in (
            ("sub/fwd.txt", "sub/fwd.txt"),
            ("sub/back.txt", "sub\\back.txt"),
        ):
            # set/get verified target name
            db.set_user_verified_target_name(root, query_fp, "First_Name.txt")
            assert db.get_user_verified_target_name(root, query_fp) == "First_Name.txt"

            # set target_path with target_name=None preserves user_verified_target_name
            db.set_user_verified_target_path(root, query_fp, "Finance/2025")
            assert db.get_user_verified_target_name(root, query_fp) == "First_Name.txt"

            # set target_path with target_name updates both
            db.set_user_verified_target_path(
                root, query_fp, "Taxes/2025", target_name="Second_Name.txt"
            )
            assert db.get_user_verified_target_name(root, query_fp) == "Second_Name.txt"

            # '!' target_path clears target_name and persists '!...'
            db.set_user_verified_target_path(root, query_fp, "!Excluded")
            assert db.get_user_verified_target_name(root, query_fp) is None
            with conn:
                row = conn.execute(
                    "SELECT user_verified_target_path, user_verified_target_name FROM documents WHERE base_dir = ? AND filepath = ?",
                    (root, stored_fp),
                ).fetchone()
                assert row == ("!Excluded", None)

            # None target_path clears both columns
            db.set_user_verified_target_path(
                root, query_fp, "Finance/Restored", target_name="Third_Name.txt"
            )
            db.set_user_verified_target_path(root, query_fp, None)
            with conn:
                row = conn.execute(
                    "SELECT user_verified_target_path, user_verified_target_name FROM documents WHERE base_dir = ? AND filepath = ?",
                    (root, stored_fp),
                ).fetchone()
                assert row == (None, None)

            # Batch document_delete removes both forward-slash and backslash rows
            db.execute_batch_updates(
                [{"type": "document_delete", "args": (root, query_fp)}]
            )
            _flush(worker)
            with conn:
                remaining = conn.execute(
                    "SELECT 1 FROM documents WHERE base_dir = ? AND filepath = ?",
                    (root, stored_fp),
                ).fetchone()
                assert remaining is None
    finally:
        worker.stop()


def test_filepath_where_clause_normalizes_and_reexports() -> None:
    """Shared filepath_where_clause normalizes backslashes and is re-exported by db."""
    from smart_autosorter.core.db import _filepath_where_clause
    from smart_autosorter.core.db_conn import filepath_where_clause

    assert _filepath_where_clause is filepath_where_clause
    assert filepath_where_clause("plain.txt") == (
        "base_dir = ? AND filepath = ?",
        ("plain.txt",),
    )
    assert filepath_where_clause("sub/nested.txt") == (
        "base_dir = ? AND filepath IN (?, ?)",
        ("sub/nested.txt", "sub\\nested.txt"),
    )
    assert filepath_where_clause("sub\\nested.txt") == (
        "base_dir = ? AND filepath IN (?, ?)",
        ("sub/nested.txt", "sub\\nested.txt"),
    )


def _assert_indexed_documents_plan(
    conn: Any, sql: str, params: tuple[Any, ...]
) -> None:
    norm_sql = " ".join(sql.split())
    assert "REPLACE(" not in norm_sql, f"Unexpected REPLACE() in SQL: {norm_sql}"
    plans = _explain_plan_details(conn, sql, params)
    plan_text = " | ".join(plans)
    assert "sqlite_autoindex_documents_1" in plan_text, (
        f"Expected PK index search for `{norm_sql}`, got: {plan_text}"
    )
    assert "base_dir=? AND filepath=?" in plan_text, (
        f"Expected (base_dir, filepath) index lookup for `{norm_sql}`, got: {plan_text}"
    )
    assert "SCAN documents" not in plan_text, (
        f"Unexpected table scan for `{norm_sql}`: {plan_text}"
    )


def test_explain_query_plan_indexed_across_db_history_and_mover_sites(
    tmp_path: Path,
) -> None:
    """All ten replaced SQL sites across db.py, history.py, and mover.py use PK lookups."""
    import threading
    import zipfile

    from smart_autosorter.core.history import (
        HistoryManager,
        _move_aside_blocking_parents,
    )
    from smart_autosorter.core.mover import _execute_special_policy_move

    db, worker = _make_db(tmp_path, "eqp_all_ten.sqlite")
    ws = tmp_path / "ws_all_ten"
    ws.mkdir()
    root = str(ws)
    captured: list[tuple[str, tuple[Any, ...]]] = []

    class _CapturingConn:
        def __init__(self, inner: Any) -> None:
            self._inner = inner

        def __enter__(self) -> _CapturingConn:
            self._inner.__enter__()
            return self

        def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> Any:
            return self._inner.__exit__(exc_type, exc, tb)

        def execute(self, sql: str, params: Any = ()) -> Any:
            if "FROM documents" in sql or "UPDATE documents" in sql:
                captured.append((sql, tuple(params)))
            return self._inner.execute(sql, params)

        def __getattr__(self, name: str) -> Any:
            return getattr(self._inner, name)

    def _wrapped_get_conn(path: str) -> Any:
        return _CapturingConn(get_db_connection(path))

    try:
        conn = get_db_connection(db.db_path)
        with conn:
            conn.executemany(
                """
                INSERT INTO documents (
                    base_dir, filepath, file_hash, extracted_text,
                    user_verified_target_path, user_verified_target_name
                ) VALUES (?, ?, ?, NULL, NULL, NULL)
                """,
                [
                    (root, "legacy\\drop_src.txt", "h1"),
                    (root, "dst/drop_dst.txt", "h2"),
                    (root, "legacy\\single_upd.txt", "h3"),
                    (root, "legacy\\batch_upd.txt", "h4"),
                    (root, "sub\\blocker_tx", "h5"),
                    (root, "sub\\blocker_autocommit", "h6"),
                    (root, "sub\\undo_del.txt", "h7"),
                    (root, "sub\\arch.zip", "h8"),
                    (root, "sub\\redact_coalesced.txt", "h9"),
                    (root, "sub\\redact_fallback.txt", "h10"),
                ],
            )

        with (
            patch(
                "smart_autosorter.core.db.get_db_connection",
                side_effect=_wrapped_get_conn,
            ),
            patch(
                "smart_autosorter.core.history.get_db_connection",
                side_effect=_wrapped_get_conn,
            ),
        ):
            # 1 & 2. db._drop_stale_destination_row_conn & db.update_document_path
            # (legacy backslash row + stale destination, plus unindexed file)
            db.update_document_path(root, "legacy/drop_src.txt", "dst/drop_dst.txt")
            db.update_document_path(root, "legacy/single_upd.txt", "out/single_upd.txt")
            db.update_document_path(root, "unindexed/missing.txt", "out/missing.txt")
            _flush(worker)

            # 3 & 4. db._apply_batch_updates_on_conn (preloaded legacy backslash row + unindexed fallback)
            db.execute_batch_updates(
                [
                    {
                        "type": "document_path",
                        "args": (root, "legacy/batch_upd.txt", "out/batch_upd.txt"),
                    },
                    {
                        "type": "document_path",
                        "args": (
                            root,
                            "unindexed/batch_missing.txt",
                            "out/batch_missing.txt",
                        ),
                    },
                ]
            )
            _flush(worker)

            # 5 & 6. history._move_aside_blocking_parents (in-transaction & non-transaction)
            sub_dir = ws / "sub"
            sub_dir.mkdir(exist_ok=True)
            blocker_tx = sub_dir / "blocker_tx"
            blocker_tx.write_text("block1", encoding="utf-8")
            cap_conn = _CapturingConn(conn)
            with conn:
                _move_aside_blocking_parents(
                    str(sub_dir / "blocker_tx" / "child.txt"),
                    root,
                    db_conn=cap_conn,
                )

            blocker_auto = sub_dir / "blocker_autocommit"
            blocker_auto.write_text("block2", encoding="utf-8")
            _move_aside_blocking_parents(
                str(sub_dir / "blocker_autocommit" / "child.txt"),
                root,
                db_conn=cap_conn,
            )

            # 7. history pending_deletes fallback DELETE during rollback
            from smart_autosorter.core.mover import overwrite_backup_dir

            hm = HistoryManager(
                db, cache_manager=None, db_path=str(tmp_path / "history_eqp.db")
            )
            sid_undo = hm.start_session(root)
            src_undo = (
                Path(overwrite_backup_dir(root, sid_undo))
                / "unarchive_children"
                / "undo_del.txt"
            )
            dst_undo = ws / "sub" / "undo_del.txt"
            dst_undo.write_text("undo content", encoding="utf-8")
            seq = hm.moves.record_intent(sid_undo, str(src_undo), str(dst_undo))
            hm.moves.mark_done(sid_undo, seq, str(dst_undo))
            hm.complete_session(sid_undo)

            class _NonBatchDB:
                def __init__(self, inner: Database) -> None:
                    self.db_path = inner.db_path
                    self.worker = inner.worker

            hm.unwind_session(sid_undo, db=_NonBatchDB(db))
            _flush(worker)

            # 8. mover._execute_special_policy_move (unarchive -> _delete_archive_doc)
            arch_path = sub_dir / "arch.zip"
            with zipfile.ZipFile(arch_path, "w") as zf:
                zf.writestr("inside.txt", "archive payload")
            sid_arch = hm.start_session(root)
            unarchive_dest = ws / "Unpacked"
            unarchive_dest.mkdir(exist_ok=True)
            _execute_special_policy_move(
                base_dir=root,
                prepared={
                    "source_path": str(arch_path),
                    "filename": "arch.zip",
                    "dest_dir": str(unarchive_dest),
                    "conflict_policy": "rename",
                    "collision": False,
                    "source_rel_path": "sub/arch.zip",
                    "quarantine_dir_name": "_Quarantine",
                    "file_hash": "h8",
                    "pre_hash": "h8",
                    "policy_action": "unarchive",
                    "post_unarchive_action": "delete",
                    "post_unarchive_target": None,
                    "content": {},
                },
                target_path=str(unarchive_dest / "arch.zip"),
                db=db,
                path_map={},
                session_id=sid_arch,
                history_manager=hm,
                db_lock=threading.Lock(),
                db_updates_batch=[],
                audit_records=None,
                unarchived_children_out=[],
            )
            _flush(worker)

            # 9 & 10. mover._execute_special_policy_move (redact coalesced + fallback delete)
            redact_dest = ws / "Redacted"
            redact_dest.mkdir(exist_ok=True)
            for fname, rel_fp, use_fallback in (
                ("redact_coalesced.txt", "sub/redact_coalesced.txt", False),
                ("redact_fallback.txt", "sub/redact_fallback.txt", True),
            ):
                src_r = sub_dir / fname
                src_r.write_text(
                    "Contact SSN 123-45-6789 confidential", encoding="utf-8"
                )
                sid_r = hm.start_session(root)

                if use_fallback:

                    class _FallbackDB(Database):
                        def upsert_document(self, *args: Any, **kwargs: Any) -> Any:
                            return super().upsert_document(*args, **kwargs)

                    db_arg: Any = _FallbackDB(Path(db.db_path), worker)
                else:
                    db_arg = db

                _execute_special_policy_move(
                    base_dir=root,
                    prepared={
                        "source_path": str(src_r),
                        "filename": fname,
                        "dest_dir": str(redact_dest),
                        "conflict_policy": "rename",
                        "collision": False,
                        "source_rel_path": rel_fp,
                        "quarantine_dir_name": "_Quarantine",
                        "file_hash": "h9",
                        "pre_hash": "h9",
                        "policy_action": "redact",
                        "content": {"match": "123-45-6789", "policy_regex": True},
                    },
                    target_path=str(redact_dest / fname),
                    db=db_arg,
                    path_map={},
                    session_id=sid_r,
                    history_manager=hm,
                    db_lock=threading.Lock(),
                    db_updates_batch=[],
                    audit_records=None,
                    unarchived_children_out=None,
                )
                _flush(worker)

        assert captured, "Expected document SQL queries to be captured"
        delete_queries = 0
        update_queries = 0
        select_queries = 0
        with conn:
            for sql, params in captured:
                norm_sql = " ".join(sql.split())
                if "WHERE base_dir = ? AND filepath" not in norm_sql:
                    assert "REPLACE(" not in norm_sql
                    continue
                _assert_indexed_documents_plan(conn, sql, params)
                if norm_sql.startswith("DELETE FROM documents"):
                    delete_queries += 1
                elif norm_sql.startswith("UPDATE documents"):
                    update_queries += 1
                elif norm_sql.startswith("SELECT "):
                    select_queries += 1

        assert select_queries >= 3
        assert update_queries >= 4
        assert delete_queries >= 4

        # Verify legacy backslash rows were actually updated / deleted
        with conn:
            assert conn.execute(
                "SELECT filepath FROM documents WHERE base_dir = ? AND file_hash = ?",
                (root, "h1"),
            ).fetchone() == ("dst/drop_dst.txt",)
            assert conn.execute(
                "SELECT filepath FROM documents WHERE base_dir = ? AND file_hash = ?",
                (root, "h3"),
            ).fetchone() == ("out/single_upd.txt",)
            assert conn.execute(
                "SELECT filepath FROM documents WHERE base_dir = ? AND file_hash = ?",
                (root, "h4"),
            ).fetchone() == ("out/batch_upd.txt",)
            for deleted_fp in (
                "sub\\undo_del.txt",
                "sub\\arch.zip",
                "sub\\redact_coalesced.txt",
                "sub\\redact_fallback.txt",
            ):
                assert (
                    conn.execute(
                        "SELECT 1 FROM documents WHERE base_dir = ? AND filepath = ?",
                        (root, deleted_fp),
                    ).fetchone()
                    is None
                )
    finally:
        worker.stop()


def test_dual_slash_rows_update_without_unique_constraint_error(
    tmp_path: Path,
) -> None:
    """When both forward-slash and backslash rows exist, UPDATEs avoid UNIQUE violations."""
    from smart_autosorter.core.history import _move_aside_blocking_parents

    db, worker = _make_db(tmp_path, "dual_rows.sqlite")
    ws = tmp_path / "ws_dual"
    ws.mkdir()
    root = str(ws)
    try:
        conn = get_db_connection(db.db_path)
        with conn:
            conn.executemany(
                """
                INSERT INTO documents (
                    base_dir, filepath, file_hash, extracted_text,
                    user_verified_target_path, user_verified_target_name
                ) VALUES (?, ?, ?, NULL, NULL, NULL)
                """,
                [
                    (root, "sub/single.txt", "h_s_fwd"),
                    (root, "sub\\single.txt", "h_s_back"),
                    (root, "sub/batch.txt", "h_b_fwd"),
                    (root, "sub\\batch.txt", "h_b_back"),
                    (root, "sub/blocker", "h_h_fwd"),
                    (root, "sub\\blocker", "h_h_back"),
                ],
            )

        db.update_document_path(root, "sub/single.txt", "out/single.txt")
        db.execute_batch_updates(
            [
                {
                    "type": "document_path",
                    "args": (root, "sub/batch.txt", "out/batch.txt"),
                }
            ]
        )
        _flush(worker)

        sub_dir = ws / "sub"
        sub_dir.mkdir(exist_ok=True)
        (sub_dir / "blocker").write_text("dual blocker", encoding="utf-8")
        _move_aside_blocking_parents(
            str(sub_dir / "blocker" / "child.txt"),
            root,
            db_conn=conn,
        )

        with conn:
            assert conn.execute(
                "SELECT file_hash FROM documents WHERE base_dir = ? AND filepath = ?",
                (root, "out/single.txt"),
            ).fetchone() == ("h_s_fwd",)
            assert conn.execute(
                "SELECT file_hash FROM documents WHERE base_dir = ? AND filepath = ?",
                (root, "out/batch.txt"),
            ).fetchone() == ("h_b_fwd",)
            assert (
                conn.execute(
                    "SELECT 1 FROM documents WHERE base_dir = ? AND filepath = ?",
                    (root, "sub/blocker"),
                ).fetchone()
                is None
            )
    finally:
        worker.stop()
