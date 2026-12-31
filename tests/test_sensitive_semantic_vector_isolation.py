"""Regression tests for sensitive and quarantined semantic embedding vector isolation."""

from __future__ import annotations

import json
import os
from pathlib import Path
from unittest.mock import patch

from app.core.db import (
    _SENSITIVE_EXEMPLAR_RATINGS,
    MAIN_DB_MIGRATIONS,
    Database,
    _migrate_purge_sensitive_document_vectors,
)
from app.core.db_conn import clear_connection_cache, get_db_connection
from app.core.db_worker import DBWorker
from app.core.jev_classifier import JevClassificationResult, JevClassifierEngine
from app.core.migrations import schema_version
from app.core.semantic_embeddings import SemanticEmbeddingManager
from app.core.store import STORE_MIGRATIONS, open_store


def _make_db(tmp_path: Path) -> tuple[Database, DBWorker, Path]:
    db_path = tmp_path / "sensitive_vectors.db"
    worker = DBWorker()
    db = Database(db_path, worker)
    return db, worker, db_path


def _seed_doc(
    db: Database,
    worker: DBWorker,
    base_dir: str,
    rel_path: str,
    text: str,
) -> None:
    db.upsert_document(base_dir, rel_path, f"hash_{rel_path}", text)
    worker.q.join()


def _upsert_jev_rating(
    jev: JevClassifierEngine,
    worker: DBWorker,
    abs_path: str,
    rating: str,
) -> None:
    stat_key = (abs_path.replace("\\", "/"), 1700000000.0, 128)
    is_sensitive = rating.upper() in _SENSITIVE_EXEMPLAR_RATINGS
    result = JevClassificationResult(
        category="Financial" if is_sensitive else "General",
        sensitivity_rating=rating,
        sensitivity_score=0.95 if is_sensitive else 0.1,
        archival_priority=1 if is_sensitive else 3,
        archival_priority_score=0.95 if is_sensitive else 0.1,
        confidence=0.95,
        is_classified=True,
        metadata={"source": "vector_isolation_test"},
    )
    jev._save_to_db(stat_key, result)
    worker.q.join()


def _raw_insert_encrypted_vector(
    db: Database,
    base_dir: str,
    filepath: str,
    vector: list[float],
    model_signature: str | None = None,
) -> None:
    enc = db.crypto.encrypt_vector(json.dumps(vector)).decode("utf-8")
    conn = get_db_connection(db.db_path)
    with conn:
        conn.execute(
            """
            INSERT OR REPLACE INTO document_vectors (base_dir, filepath, vector, model_signature)
            VALUES (?, ?, ?, ?)
            """,
            (base_dir, filepath, enc, model_signature),
        )


def _fetch_vector_filepaths(db_path: Path, base_dir: str) -> set[str]:
    conn = get_db_connection(str(db_path))
    with conn:
        rows = conn.execute(
            "SELECT filepath FROM document_vectors WHERE base_dir = ?",
            (base_dir,),
        ).fetchall()
    return {row[0] for row in rows}


def test_sensitive_exemplar_ratings_includes_restricted() -> None:
    """_SENSITIVE_EXEMPLAR_RATINGS includes HIGH, CRITICAL, and RESTRICTED."""
    assert set(_SENSITIVE_EXEMPLAR_RATINGS) >= {"HIGH", "CRITICAL", "RESTRICTED"}


def test_get_documents_missing_vectors_filters_and_paginates_past_excluded_pages(
    tmp_path: Path,
) -> None:
    """get_documents_missing_vectors skips excluded rows without decrypting and never stalls."""
    db, worker, db_path = _make_db(tmp_path)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    base_dir = str(workspace)
    jev = JevClassifierEngine(db_path=str(db_path), worker=worker)

    try:
        # First 60 docs are all excluded (exceeding default page size of 50),
        # followed by 15 public docs.
        docs = [
            (base_dir, f"doc_{i:03d}.txt", f"hash_{i}", f"content for doc {i}")
            for i in range(75)
        ]
        db.upsert_documents(docs)
        worker.q.join()

        excluded_names: set[str] = set()
        for i in range(60):
            name = f"doc_{i:03d}.txt"
            excluded_names.add(name)
            abs_p = str(workspace / name)
            if i < 20:
                _upsert_jev_rating(jev, worker, abs_p, "HIGH")
            elif i < 40:
                _upsert_jev_rating(jev, worker, abs_p, "CRITICAL")
            elif i < 50:
                _upsert_jev_rating(jev, worker, abs_p, "RESTRICTED")
            else:
                db.stage_quarantine_record(
                    job_id=f"job-q-{i}",
                    base_dir=base_dir,
                    original_filepath=abs_p,
                    staged_filepath=str(workspace / ".quarantine" / name),
                    file_hash=f"hash_{i}",
                    policy_action="quarantine",
                )
        worker.q.join()

        decrypted_texts: list[str] = []
        original_decrypt = db.crypto.decrypt_text

        def spying_decrypt(blob):
            res = original_decrypt(blob)
            decrypted_texts.append(res)
            return res

        with patch.object(db.crypto, "decrypt_text", side_effect=spying_decrypt):
            collected: list[str] = []
            cursor: str | None = None
            while True:
                batch = db.get_documents_missing_vectors(
                    base_dir,
                    limit=10,
                    offset=0,
                    active_model_signature="sig_v1",
                    after_filepath=cursor,
                )
                if not batch:
                    break
                collected.extend(fp for fp, _ in batch)
                cursor = batch[-1][0]

        expected_public = [f"doc_{i:03d}.txt" for i in range(60, 75)]
        assert collected == expected_public
        # Excluded rows must never be decrypted.
        assert len(decrypted_texts) == len(expected_public)
        for text in decrypted_texts:
            doc_idx = int(text.rsplit(" ", 1)[-1])
            assert doc_idx >= 60

        # Offset compatibility on filtered eligible rows.
        offset_batch = db.get_documents_missing_vectors(
            base_dir,
            limit=5,
            offset=5,
            active_model_signature="sig_v1",
        )
        assert [fp for fp, _ in offset_batch] == expected_public[5:10]
    finally:
        worker.stop()
        clear_connection_cache(only_current_and_inactive=False)


def test_vector_reads_and_buffer_zeroing_purge_isolation(tmp_path: Path) -> None:
    """Vector reads hide excluded docs by default while purge paths use exclude_sensitive=False."""
    db, worker, db_path = _make_db(tmp_path)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    base_dir = str(workspace)
    jev = JevClassifierEngine(db_path=str(db_path), worker=worker)

    try:
        for name in (
            "public.txt",
            "high.txt",
            "critical.txt",
            "restricted.txt",
            "quarantined.txt",
        ):
            _seed_doc(db, worker, base_dir, name, f"text for {name}")

        _upsert_jev_rating(jev, worker, str(workspace / "high.txt"), "HIGH")
        _upsert_jev_rating(jev, worker, str(workspace / "critical.txt"), "CRITICAL")
        _upsert_jev_rating(jev, worker, str(workspace / "restricted.txt"), "RESTRICTED")
        db.stage_quarantine_record(
            job_id="job-read-q1",
            base_dir=base_dir,
            original_filepath=str(workspace / "quarantined.txt"),
            staged_filepath=str(workspace / ".quarantine" / "quarantined.txt"),
            file_hash="hash_quarantined.txt",
            policy_action="quarantine",
        )
        worker.q.join()

        # Simulate pre-existing vectors in SQLite for all five files.
        for idx, name in enumerate(
            (
                "public.txt",
                "high.txt",
                "critical.txt",
                "restricted.txt",
                "quarantined.txt",
            ),
            start=1,
        ):
            _raw_insert_encrypted_vector(
                db, base_dir, name, [float(idx), 0.5, 0.25], model_signature="sig_v1"
            )

        # Default exclude_sensitive=True hides all sensitive and quarantined vectors.
        assert db.get_document_vector(
            base_dir, "public.txt", active_model_signature="sig_v1"
        ) == [1.0, 0.5, 0.25]
        for excluded_name in (
            "high.txt",
            "critical.txt",
            "restricted.txt",
            "quarantined.txt",
        ):
            assert (
                db.get_document_vector(
                    base_dir, excluded_name, active_model_signature="sig_v1"
                )
                is None
            )

        batch = db.get_document_vectors_batch(
            base_dir,
            [
                "public.txt",
                "high.txt",
                "critical.txt",
                "restricted.txt",
                "quarantined.txt",
            ],
            active_model_signature="sig_v1",
        )
        assert list(batch.keys()) == ["public.txt"]

        # Explicit exclude_sensitive=False exposes vectors for buffer-zeroing purge callers.
        assert db.get_document_vector(
            base_dir,
            "quarantined.txt",
            active_model_signature="sig_v1",
            exclude_sensitive=False,
        ) == [5.0, 0.5, 0.25]
        batch_all = db.get_document_vectors_batch(
            base_dir,
            ["public.txt", "restricted.txt", "quarantined.txt"],
            active_model_signature="sig_v1",
            exclude_sensitive=False,
        )
        assert set(batch_all.keys()) == {
            "public.txt",
            "restricted.txt",
            "quarantined.txt",
        }

        # _purge_document_vector must still read & zero the buffer of a quarantined vector
        # before deleting the row.
        zeroed_vectors: list[list[float]] = []

        def spy_zero(buf):
            zeroed_vectors.append(list(buf))

        db.set_model_metadata("active_model_signature", "sig_v1")
        worker.q.join()
        with patch("app.core.crypto.zero_vector_buffer", side_effect=spy_zero):
            db._purge_document_vector(base_dir, "quarantined.txt")
            worker.q.join()

        assert zeroed_vectors == [[5.0, 0.5, 0.25]]
        assert "quarantined.txt" not in _fetch_vector_filepaths(db_path, base_dir)
    finally:
        worker.stop()
        clear_connection_cache(only_current_and_inactive=False)


def test_upsert_document_vectors_drops_excluded_paths_in_transaction(
    tmp_path: Path,
) -> None:
    """upsert_document_vectors filters out excluded paths inside the write transaction."""
    db, worker, db_path = _make_db(tmp_path)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    base_dir = str(workspace)
    jev = JevClassifierEngine(db_path=str(db_path), worker=worker)

    try:
        _upsert_jev_rating(
            jev, worker, str(workspace / "secret_restricted.txt"), "RESTRICTED"
        )
        db.stage_quarantine_record(
            job_id="job-upsert-q1",
            base_dir=base_dir,
            original_filepath=str(workspace / "staged_secret.txt"),
            staged_filepath=str(workspace / ".quarantine" / "staged_secret.txt"),
            file_hash="hash_staged",
            policy_action="quarantine",
        )
        worker.q.join()

        db.track_corrupted_vector(base_dir, "secret_restricted.txt")
        db.upsert_document_vectors(
            base_dir,
            [
                ("public.txt", [0.1, 0.2, 0.3]),
                ("secret_restricted.txt", [0.4, 0.5, 0.6]),
                ("staged_secret.txt", [0.7, 0.8, 0.9]),
            ],
            model_signature="sig_v1",
        )
        worker.q.join()

        assert _fetch_vector_filepaths(db_path, base_dir) == {"public.txt"}
        assert "secret_restricted.txt" not in db.get_corrupted_vectors_by_base_dir(
            base_dir
        )

        # Batch containing only excluded paths is a safe no-op.
        db.upsert_document_vectors(
            base_dir,
            [("secret_restricted.txt", [0.9, 0.9, 0.9])],
            model_signature="sig_v1",
        )
        worker.q.join()
        assert _fetch_vector_filepaths(db_path, base_dir) == {"public.txt"}
    finally:
        worker.stop()
        clear_connection_cache(only_current_and_inactive=False)


def test_semantic_embedding_manager_reconstruction_and_batch_regeneration_isolation(
    tmp_path: Path,
) -> None:
    """_run_reconstruction, corrupted-vector repair, and get_vectors_batch never embed excluded docs."""
    db, worker, db_path = _make_db(tmp_path)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    base_dir = str(workspace)
    jev = JevClassifierEngine(db_path=str(db_path), worker=worker)
    manager = SemanticEmbeddingManager(db, model_path=None)

    try:
        _seed_doc(db, worker, base_dir, "public_a.txt", "warehouse logistics manifest")
        _seed_doc(db, worker, base_dir, "public_b.txt", "quarterly supply chain plan")
        _seed_doc(
            db, worker, base_dir, "restricted_hr.txt", "confidential salary review"
        )
        _seed_doc(db, worker, base_dir, "critical_med.txt", "patient clinical chart")
        _seed_doc(
            db, worker, base_dir, "quarantined_tax.txt", "ssn payroll withholding"
        )

        _upsert_jev_rating(
            jev, worker, str(workspace / "restricted_hr.txt"), "RESTRICTED"
        )
        _upsert_jev_rating(jev, worker, str(workspace / "critical_med.txt"), "CRITICAL")
        db.stage_quarantine_record(
            job_id="job-sem-q1",
            base_dir=base_dir,
            original_filepath=str(workspace / "quarantined_tax.txt"),
            staged_filepath=str(workspace / ".quarantine" / "quarantined_tax.txt"),
            file_hash="hash_quarantined_tax.txt",
            policy_action="quarantine",
        )
        worker.q.join()

        # Seed warm _cached_documents (including sensitive docs) to verify get_vectors_batch
        # drops excluded paths BEFORE consulting _cached_documents.
        with db._cache_lock:
            db._cached_base_dir = base_dir
            db._cached_documents = {
                "public_a.txt": (
                    "public_a.txt",
                    "warehouse logistics manifest",
                    None,
                    None,
                ),
                "restricted_hr.txt": (
                    "restricted_hr.txt",
                    "confidential salary review",
                    None,
                    None,
                ),
                "critical_med.txt": (
                    "critical_med.txt",
                    "patient clinical chart",
                    None,
                    None,
                ),
                "quarantined_tax.txt": (
                    "quarantined_tax.txt",
                    "ssn payroll withholding",
                    None,
                    None,
                ),
            }

        embedded_texts: list[str] = []
        orig_gen_batch = manager.generate_embeddings_batch

        def spy_gen_batch(texts, batch_size=32):
            embedded_texts.extend(texts)
            return orig_gen_batch(texts, batch_size=batch_size)

        with patch.object(
            manager, "generate_embeddings_batch", side_effect=spy_gen_batch
        ):
            vecs = manager.get_vectors_batch(
                base_dir,
                [
                    "public_a.txt",
                    "public_b.txt",
                    "restricted_hr.txt",
                    "critical_med.txt",
                    "quarantined_tax.txt",
                ],
                regenerate=True,
            )
        worker.q.join()

        assert set(vecs.keys()) == {"public_a.txt", "public_b.txt"}
        assert _fetch_vector_filepaths(db_path, base_dir) == {
            "public_a.txt",
            "public_b.txt",
        }
        assert all(
            token not in " ".join(embedded_texts)
            for token in ("salary", "patient", "ssn")
        )

        # Clear vectors and verify _run_reconstruction + corrupted-vector repair also isolate.
        db.clear_all_document_vectors()
        worker.q.join()
        db.track_corrupted_vector(base_dir, "restricted_hr.txt")
        db.track_corrupted_vector(base_dir, "quarantined_tax.txt")

        with patch("app.core.semantic_embeddings.time.sleep"):
            manager._run_reconstruction(base_dir)
        worker.q.join()

        assert _fetch_vector_filepaths(db_path, base_dir) == {
            "public_a.txt",
            "public_b.txt",
        }
    finally:
        manager.stop()
        worker.stop()
        clear_connection_cache(only_current_and_inactive=False)


def test_transactional_eviction_on_quarantine_and_jev_transitions(
    tmp_path: Path,
) -> None:
    """Quarantine staging/status updates and sensitive JEV saves evict vectors and clear corrupted tracking."""
    db, worker, db_path = _make_db(tmp_path)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    base_dir = str(workspace)
    jev = JevClassifierEngine(db_path=str(db_path), worker=worker)

    try:
        # 1. Seed public docs and persist vectors for all of them.
        files = [
            "keep_public.txt",
            "stage_me.txt",
            "update_status_me.txt",
            "jev_high.txt",
            "jev_critical.txt",
            "jev_restricted.txt",
            "jev_low.txt",
            "sub/nested_win.txt",
        ]
        db.upsert_document_vectors(
            base_dir,
            [(fp, [0.1, 0.2, 0.3]) for fp in files],
            model_signature="sig_v1",
        )
        worker.q.join()
        assert _fetch_vector_filepaths(db_path, base_dir) == set(files)

        # Mark files in corrupted_vectors tracker to verify eviction clears tracking.
        for fp in files:
            db.track_corrupted_vector(base_dir, fp)

        # 2. stage_quarantine_record() immediately evicts vector and clears corrupted tracker.
        db.stage_quarantine_record(
            job_id="job-evict-1",
            base_dir=base_dir,
            original_filepath=str(workspace / "stage_me.txt"),
            staged_filepath=str(workspace / ".quarantine" / "stage_me.txt"),
            file_hash="h_stage",
            policy_action="quarantine",
        )
        worker.q.join()
        assert "stage_me.txt" not in _fetch_vector_filepaths(db_path, base_dir)
        assert "stage_me.txt" not in db.get_corrupted_vectors_by_base_dir(base_dir)

        # 3. update_quarantine_status() into active quarantine statuses
        # (MANUAL_REVIEW_REQUIRED and IN_INSPECTION -> QUARANTINED) evicts any
        # pre-existing vector row and clears corrupted-vector tracking.
        db.stage_quarantine_record(
            job_id="job-evict-2",
            base_dir=base_dir,
            original_filepath=str(workspace / "update_status_me.txt"),
            staged_filepath=str(workspace / ".quarantine" / "update_status_me.txt"),
            file_hash="h_upd",
            policy_action="quarantine",
        )
        worker.q.join()
        # Simulate pre-existing row present prior to transition into MANUAL_REVIEW_REQUIRED.
        _raw_insert_encrypted_vector(
            db,
            base_dir,
            "update_status_me.txt",
            [0.9, 0.8, 0.7],
            model_signature="sig_v1",
        )
        db.track_corrupted_vector(base_dir, "update_status_me.txt")
        db.update_quarantine_status("job-evict-2", "MANUAL_REVIEW_REQUIRED")
        worker.q.join()
        assert "update_status_me.txt" not in _fetch_vector_filepaths(db_path, base_dir)
        assert "update_status_me.txt" not in db.get_corrupted_vectors_by_base_dir(
            base_dir
        )

        # Also verify IN_INSPECTION -> QUARANTINED evicts pre-existing vectors.
        db.update_quarantine_status("job-evict-2", "IN_INSPECTION")
        worker.q.join()
        _raw_insert_encrypted_vector(
            db,
            base_dir,
            "update_status_me.txt",
            [0.9, 0.8, 0.7],
            model_signature="sig_v1",
        )
        db.track_corrupted_vector(base_dir, "update_status_me.txt")
        db.update_quarantine_status("job-evict-2", "QUARANTINED")
        worker.q.join()
        assert "update_status_me.txt" not in _fetch_vector_filepaths(db_path, base_dir)
        assert "update_status_me.txt" not in db.get_corrupted_vectors_by_base_dir(
            base_dir
        )

        # 4. JevClassifierEngine._save_to_db() with HIGH / CRITICAL / RESTRICTED evicts vectors
        # and clears corrupted tracking, whereas LOW leaves vectors intact.
        _upsert_jev_rating(
            jev, worker, os.path.abspath(str(workspace / "jev_low.txt")), "LOW"
        )
        assert "jev_low.txt" in _fetch_vector_filepaths(db_path, base_dir)

        for name, rating in (
            ("jev_high.txt", "HIGH"),
            ("jev_critical.txt", "CRITICAL"),
            ("jev_restricted.txt", "RESTRICTED"),
        ):
            _upsert_jev_rating(
                jev, worker, os.path.abspath(str(workspace / name)), rating
            )
            assert name not in _fetch_vector_filepaths(db_path, base_dir)
            assert name not in db.get_corrupted_vectors_by_base_dir(base_dir)

        # 5. Windows-style backslash path matching in JEV eviction.
        win_style_abs = str(workspace).replace("/", "\\") + "\\sub\\nested_win.txt"
        _upsert_jev_rating(jev, worker, win_style_abs, "RESTRICTED")
        assert "sub/nested_win.txt" not in _fetch_vector_filepaths(db_path, base_dir)
        assert "sub/nested_win.txt" not in db.get_corrupted_vectors_by_base_dir(
            base_dir
        )

        # Public and LOW documents remain intact.
        assert _fetch_vector_filepaths(db_path, base_dir) == {
            "keep_public.txt",
            "jev_low.txt",
        }
    finally:
        worker.stop()
        clear_connection_cache(only_current_and_inactive=False)


def test_startup_cleanup_migration_purges_legacy_sensitive_vectors_idempotently(
    tmp_path: Path,
) -> None:
    """Upgrading standalone Database and unified Store purges tainted legacy document_vectors rows."""
    db_file = tmp_path / "upgrade_main.db"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    base_dir = str(workspace)
    worker = DBWorker()

    try:
        db = Database(db_file, worker)
        jev = JevClassifierEngine(db_path=str(db_file), worker=worker)

        _upsert_jev_rating(jev, worker, str(workspace / "legacy_high.txt"), "HIGH")
        _upsert_jev_rating(jev, worker, str(workspace / "legacy_crit.txt"), "CRITICAL")
        _upsert_jev_rating(
            jev, worker, str(workspace / "legacy_rest.txt"), "RESTRICTED"
        )
        db.stage_quarantine_record(
            job_id="job-legacy-q",
            base_dir=base_dir,
            original_filepath=str(workspace / "legacy_quar.txt"),
            staged_filepath=str(workspace / ".quarantine" / "legacy_quar.txt"),
            file_hash="h_q",
            policy_action="quarantine",
        )
        db.stage_quarantine_record(
            job_id="job-legacy-rel",
            base_dir=base_dir,
            original_filepath=str(workspace / "legacy_released.txt"),
            staged_filepath=str(workspace / ".quarantine" / "legacy_released.txt"),
            file_hash="h_rel",
            policy_action="quarantine",
        )
        db.update_quarantine_status(
            "job-legacy-rel", "RELEASED", policy_action="release"
        )
        worker.q.join()

        # Simulate pre-upgrade v13 database containing tainted vector rows.
        for fp in (
            "public_ok.txt",
            "legacy_released.txt",
            "legacy_high.txt",
            "legacy_crit.txt",
            "legacy_rest.txt",
            "legacy_quar.txt",
        ):
            _raw_insert_encrypted_vector(
                db, base_dir, fp, [0.2, 0.4, 0.6], model_signature="sig_v1"
            )

        conn = get_db_connection(str(db_file))
        with conn:
            conn.execute("PRAGMA user_version = 13")
        clear_connection_cache(only_current_and_inactive=False)

        # Reopen Database to run v13 -> v14 cleanup migration.
        _db_upgraded = Database(db_file, worker)
        conn2 = get_db_connection(str(db_file))
        with conn2:
            assert schema_version(conn2) == MAIN_DB_MIGRATIONS[-1].version
            remaining = {
                row[0]
                for row in conn2.execute(
                    "SELECT filepath FROM document_vectors WHERE base_dir = ?",
                    (base_dir,),
                ).fetchall()
            }
            assert remaining == {"public_ok.txt", "legacy_released.txt"}

            # Idempotency: calling migration helper directly a second time keeps eligible rows.
            _migrate_purge_sensitive_document_vectors(conn2)
            remaining_again = {
                row[0]
                for row in conn2.execute(
                    "SELECT filepath FROM document_vectors WHERE base_dir = ?",
                    (base_dir,),
                ).fetchall()
            }
            assert remaining_again == {"public_ok.txt", "legacy_released.txt"}
        clear_connection_cache(only_current_and_inactive=False)

        # Also verify unified Store upgrade (v14 -> v15).
        store_dir = tmp_path / "app_store"
        store = open_store(store_dir, legacy_session_root=tmp_path / "no_legacy")
        store_db = store.database(worker)
        store_jev = JevClassifierEngine(db_path=str(store.path), worker=worker)
        _upsert_jev_rating(
            store_jev, worker, str(workspace / "store_restricted.txt"), "RESTRICTED"
        )
        _raw_insert_encrypted_vector(
            store_db, base_dir, "store_public.txt", [0.1, 0.2], model_signature="sig_v1"
        )
        _raw_insert_encrypted_vector(
            store_db,
            base_dir,
            "store_restricted.txt",
            [0.3, 0.4],
            model_signature="sig_v1",
        )
        store_conn = get_db_connection(str(store.path))
        with store_conn:
            store_conn.execute("PRAGMA user_version = 14")
        clear_connection_cache(only_current_and_inactive=False)

        store_reopened = open_store(
            store_dir, legacy_session_root=tmp_path / "no_legacy"
        )
        store_conn2 = get_db_connection(str(store_reopened.path))
        with store_conn2:
            assert schema_version(store_conn2) == STORE_MIGRATIONS[-1].version
            store_remaining = {
                row[0]
                for row in store_conn2.execute(
                    "SELECT filepath FROM document_vectors WHERE base_dir = ?",
                    (base_dir,),
                ).fetchall()
            }
            assert store_remaining == {"store_public.txt"}
    finally:
        worker.stop()
        clear_connection_cache(only_current_and_inactive=False)
