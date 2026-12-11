"""Regression tests for lazy cache patching and primary-key lookups in Database."""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import patch

from app.core.db import Database, DBWorker, get_db_connection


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

        with patch("app.core.db.get_db_connection", side_effect=_wrapped_get_conn):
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
