"""Regression tests for set-based execute_batch_updates and aggregated TF-IDF updates."""

import os
import threading
from collections import Counter
from unittest.mock import patch

import pytest

from app.core.db import Database, get_db_connection
from app.core.db_worker import DBWorker
from app.core.moves import _build_post_move_db_updates
from app.core.resilient_file_ops import resilient_file_hash


@pytest.fixture
def db_env(tmp_path):
    db_path = tmp_path / "batch_test.db"
    base_dir = tmp_path / "workspace"
    base_dir.mkdir()
    worker = DBWorker()
    db = Database(db_path, worker)
    try:
        yield db, str(base_dir), str(db_path), worker
    finally:
        worker.stop()


def _attach_sql_trace(db_path: str, worker: DBWorker, sink: list[str]) -> None:
    get_db_connection(db_path).set_trace_callback(sink.append)
    worker.execute_write(
        lambda: get_db_connection(db_path).set_trace_callback(sink.append)
    )


def _fetch_tfidf_snapshot(db_path: str, base_dir: str):
    conn = get_db_connection(db_path)
    doc_terms = {
        (fp, term): tf
        for fp, term, tf in conn.execute(
            "SELECT filepath, term, tf FROM tfidf_doc_terms WHERE base_dir = ?",
            (base_dir,),
        ).fetchall()
    }
    vocab = dict(
        conn.execute(
            "SELECT term, df FROM tfidf_vocab WHERE base_dir = ?",
            (base_dir,),
        ).fetchall()
    )
    return doc_terms, vocab


def test_200_file_bulk_move_and_undo_query_ceilings_and_tfidf_exactness(db_env):
    """Verify SQL statement ceilings, single decrypt/tokenize, zero renames, and exact TF-IDF state."""
    db, base_dir, db_path, worker = db_env
    n_files = 200
    chunk_size = 50

    expected_doc_terms: dict[tuple[str, str], int] = {}
    expected_vocab: Counter[str] = Counter()

    docs = []
    for i in range(n_files):
        text = (
            f"quarterly financial invoice report alpha_{i % 25} "
            f"beta_{i % 40} gamma_{i} delta_{i % 10} budget contract"
        )
        fp = f"file_{i:03d}.txt"
        folder = f"Folder_{i % 5}"
        new_fp = f"{folder}/{fp}"
        docs.append((base_dir, fp, f"hash_{i:03d}", text))

        tf_counts = db.compute_term_frequencies(text)
        for term, tf in tf_counts.items():
            expected_doc_terms[(new_fp, term)] = tf
            expected_vocab[term] += 1

    db.upsert_documents(docs)
    # Warm cache before chunk 1 like a real bulk sort
    db.get_all_documents(base_dir)

    move_chunks = []
    undo_chunks = []
    for start in range(0, n_files, chunk_size):
        m_batch = []
        u_batch = []
        for i in range(start, min(start + chunk_size, n_files)):
            folder = f"Folder_{i % 5}"
            old_fp = f"file_{i:03d}.txt"
            new_fp = f"{folder}/{old_fp}"
            m_batch.append(
                {
                    "type": "verified_target",
                    "args": (base_dir, f"hash_{i:03d}", folder),
                }
            )
            m_batch.append(
                {"type": "document_path", "args": (base_dir, old_fp, new_fp)}
            )
            u_batch.append(
                {
                    "type": "document_path",
                    "args": (base_dir, new_fp, old_fp),
                    "clear_verified_target": True,
                }
            )
        move_chunks.append(m_batch)
        undo_chunks.append(u_batch)

    sql_move: list[str] = []
    _attach_sql_trace(db_path, worker, sql_move)
    with (
        patch.object(
            db.crypto, "decrypt_text", wraps=db.crypto.decrypt_text
        ) as mock_decrypt,
        patch.object(
            db, "compute_term_frequencies", wraps=db.compute_term_frequencies
        ) as mock_tf,
    ):
        for chunk in move_chunks:
            db.execute_batch_updates(chunk)
        move_decrypt_calls = mock_decrypt.call_count
        move_tf_calls = mock_tf.call_count

    move_renames = sum(
        1 for sql in sql_move if "UPDATE tfidf_doc_terms SET filepath" in sql
    )
    move_cache_checks = sum(1 for sql in sql_move if "tfidf_matrix_cache" in sql)

    # Acceptance criteria ceilings:
    # - >= 80% drop from baseline (11,838 -> < 2,367; we expect ~460)
    assert len(sql_move) < 1000
    assert move_decrypt_calls <= n_files
    assert move_tf_calls <= n_files
    assert move_renames == 0
    assert move_cache_checks <= len(move_chunks)

    actual_doc_terms, actual_vocab = _fetch_tfidf_snapshot(db_path, base_dir)
    assert actual_doc_terms == expected_doc_terms
    assert actual_vocab == dict(expected_vocab)

    # Undo all 200 moves in 4 chunks of 50
    sql_undo: list[str] = []
    _attach_sql_trace(db_path, worker, sql_undo)
    with (
        patch.object(
            db.crypto, "decrypt_text", wraps=db.crypto.decrypt_text
        ) as mock_undo_decrypt,
        patch.object(
            db, "compute_term_frequencies", wraps=db.compute_term_frequencies
        ) as mock_undo_tf,
    ):
        for chunk in undo_chunks:
            db.execute_batch_updates(chunk)
        assert mock_undo_decrypt.call_count == 0
        assert mock_undo_tf.call_count == 0

    undo_cache_checks = sum(1 for sql in sql_undo if "tfidf_matrix_cache" in sql)
    # >= 80% drop from baseline (10,689 -> < 2,137; we expect ~240)
    assert len(sql_undo) < 600
    assert undo_cache_checks <= len(undo_chunks)

    undo_doc_terms, undo_vocab = _fetch_tfidf_snapshot(db_path, base_dir)
    assert undo_doc_terms == {}
    assert undo_vocab == {}


def test_duplicate_file_hash_sibling_rows(db_env):
    """verified_target updates all sibling rows sharing file_hash even when only one moves."""
    db, base_dir, db_path, _ = db_env
    text = "duplicate content invoice ledger"
    db.upsert_documents(
        [
            (base_dir, "doc_a.txt", "shared_hash", text),
            (base_dir, "doc_b.txt", "shared_hash", text),
        ]
    )

    db.execute_batch_updates(
        [
            {"type": "verified_target", "args": (base_dir, "shared_hash", "Invoices")},
            {
                "type": "document_path",
                "args": (base_dir, "doc_a.txt", "Invoices/doc_a.txt"),
            },
        ]
    )

    docs = {row[0]: row[3] for row in db.get_all_documents(base_dir)}
    assert docs["Invoices/doc_a.txt"] == "Invoices"
    assert docs["doc_b.txt"] == "Invoices"

    doc_terms, vocab = _fetch_tfidf_snapshot(db_path, base_dir)
    assert ("Invoices/doc_a.txt", "invoice") in doc_terms
    assert ("doc_b.txt", "invoice") in doc_terms
    assert vocab["invoice"] == 2

    # Undoing only doc_a decrements df from 2 to 1 and keeps doc_b indexed
    db.execute_batch_updates(
        [
            {
                "type": "document_path",
                "args": (base_dir, "Invoices/doc_a.txt", "doc_a.txt"),
                "clear_verified_target": True,
            }
        ]
    )
    doc_terms2, vocab2 = _fetch_tfidf_snapshot(db_path, base_dir)
    assert ("Invoices/doc_a.txt", "invoice") not in doc_terms2
    assert ("doc_a.txt", "invoice") not in doc_terms2
    assert ("doc_b.txt", "invoice") in doc_terms2
    assert vocab2["invoice"] == 1


def test_negative_bang_target_preserved_and_excluded_from_tfidf(db_env):
    """!Folder markers remain intact across moves and are excluded from TF-IDF."""
    db, base_dir, db_path, _ = db_env
    db.upsert_document(base_dir, "rejected.txt", "h_rej", "secret rejection notice")
    db.set_user_verified_target_path(base_dir, "rejected.txt", "!WrongFolder")

    db.execute_batch_updates(
        [
            {
                "type": "document_path",
                "args": (base_dir, "rejected.txt", "FolderA/rejected.txt"),
            },
            {
                "type": "document_path",
                "args": (base_dir, "FolderA/rejected.txt", "FolderB/rejected.txt"),
                "clear_verified_target": True,
            },
        ]
    )

    docs = {row[0]: row[3] for row in db.get_all_documents(base_dir)}
    assert docs == {"FolderB/rejected.txt": "!WrongFolder"}

    doc_terms, vocab = _fetch_tfidf_snapshot(db_path, base_dir)
    assert doc_terms == {}
    assert vocab == {}


def test_stale_destination_row_dropped_only_when_source_exists(db_env):
    """Stale destination row and its TF-IDF terms are dropped on collision, unless source is missing."""
    db, base_dir, db_path, _ = db_env
    db.upsert_documents(
        [
            (base_dir, "src.txt", "h_src", "freshword alpha"),
            (base_dir, "Target/dest.txt", "h_stale", "staleword beta"),
            (base_dir, "Target/keep.txt", "h_keep", "keepword gamma"),
        ]
    )
    # Index both destination rows first
    db.execute_batch_updates(
        [
            {"type": "verified_target", "args": (base_dir, "h_stale", "Target")},
            {"type": "verified_target", "args": (base_dir, "h_keep", "Target")},
        ]
    )

    # Move src.txt -> Target/dest.txt (drops stale row) and nonexistent ghost.txt -> Target/keep.txt (keeps keep.txt)
    db.execute_batch_updates(
        [
            {"type": "verified_target", "args": (base_dir, "h_src", "Target")},
            {
                "type": "document_path",
                "args": (base_dir, "src.txt", "Target/dest.txt"),
            },
            {
                "type": "document_path",
                "args": (base_dir, "ghost.txt", "Target/keep.txt"),
            },
        ]
    )

    docs = {row[0]: row[2] for row in db.get_all_documents(base_dir)}
    assert docs["Target/dest.txt"] == "h_src"
    assert docs["Target/keep.txt"] == "h_keep"
    assert "src.txt" not in docs

    doc_terms, vocab = _fetch_tfidf_snapshot(db_path, base_dir)
    assert ("Target/dest.txt", "freshword") in doc_terms
    assert ("Target/dest.txt", "staleword") not in doc_terms
    assert ("Target/keep.txt", "keepword") in doc_terms
    assert "staleword" not in vocab
    assert vocab["freshword"] == 1
    assert vocab["keepword"] == 1


def test_intra_batch_chains_clears_and_deletes(db_env):
    """Intra-batch chained moves, set-then-clear, and move-then-delete match sequential semantics."""
    db, base_dir, db_path, _ = db_env
    db.upsert_documents(
        [
            (base_dir, "chain.txt", "h_chain", "chainword alpha"),
            (base_dir, "toggle.txt", "h_toggle", "toggleword beta"),
            (base_dir, "doomed.txt", "h_doomed", "doomedword gamma"),
        ]
    )

    db.execute_batch_updates(
        [
            # Chained move A -> B -> C
            {"type": "verified_target", "args": (base_dir, "h_chain", "Mid")},
            {
                "type": "document_path",
                "args": (base_dir, "chain.txt", "Mid/chain.txt"),
            },
            {
                "type": "document_path",
                "args": (base_dir, "Mid/chain.txt", "Final/chain.txt"),
            },
            # Set then clear verified_target in same batch
            {"type": "verified_target", "args": (base_dir, "h_toggle", "Temp")},
            {"type": "verified_target", "args": (base_dir, "h_toggle", None)},
            # Move then delete in same batch
            {"type": "verified_target", "args": (base_dir, "h_doomed", "Trash")},
            {
                "type": "document_path",
                "args": (base_dir, "doomed.txt", "Trash/doomed.txt"),
            },
            {"type": "document_delete", "args": (base_dir, "Trash/doomed.txt")},
        ]
    )

    docs = {row[0]: row[3] for row in db.get_all_documents(base_dir)}
    assert docs == {
        "Final/chain.txt": "Final",
        "toggle.txt": None,
    }

    doc_terms, vocab = _fetch_tfidf_snapshot(db_path, base_dir)
    assert ("Final/chain.txt", "chainword") in doc_terms
    assert "toggleword" not in vocab
    assert "doomedword" not in vocab
    assert vocab == {"chainword": 1, "alpha": 1}


def test_backslash_legacy_path_and_missing_row_fallback(db_env):
    """Legacy backslash paths and missing-row fallback inserts work identically in batch mode."""
    db, base_dir, db_path, worker = db_env
    enc_text = db.crypto.encrypt_text("legacy backslash document")

    def _insert_legacy():
        conn = get_db_connection(db_path)
        with conn:
            conn.execute(
                "INSERT INTO documents (base_dir, filepath, file_hash, extracted_text, user_verified_target_path) VALUES (?, ?, ?, ?, NULL)",
                (base_dir, r"sub\legacy.txt", "h_leg", enc_text),
            )

    worker.execute_write(_insert_legacy)

    # Create a real file on disk for missing-row fallback insert
    sorted_dir = os.path.join(base_dir, "Sorted")
    os.makedirs(sorted_dir, exist_ok=True)
    disk_file = os.path.join(sorted_dir, "unindexed.txt")
    with open(disk_file, "w", encoding="utf-8") as f:
        f.write("brand new file on disk")

    db.execute_batch_updates(
        [
            {
                "type": "document_path",
                "args": (base_dir, r"sub\legacy.txt", "Sorted/legacy.txt"),
            },
            {
                "type": "document_path",
                "args": (base_dir, "unindexed.txt", "Sorted/unindexed.txt"),
            },
        ]
    )

    docs = {row[0]: (row[2], row[3]) for row in db.get_all_documents(base_dir)}
    assert "Sorted/legacy.txt" in docs
    assert docs["Sorted/legacy.txt"][1] == "Sorted"
    assert "Sorted/unindexed.txt" in docs
    assert docs["Sorted/unindexed.txt"][1] == "Sorted"
    assert docs["Sorted/unindexed.txt"][0] is not None

    doc_terms, vocab = _fetch_tfidf_snapshot(db_path, base_dir)
    assert ("Sorted/legacy.txt", "legacy") in doc_terms
    assert vocab["legacy"] == 1


def test_large_custom_batch_exceeding_sqlite_chunk_limit(db_env):
    """Batches larger than 500 items chunk IN (...) and VALUES queries without SQLite errors."""
    db, base_dir, db_path, _ = db_env
    n_files = 550
    docs = [
        (base_dir, f"big_{i:04d}.txt", f"h_{i:04d}", f"sharedterm unique_{i}")
        for i in range(n_files)
    ]
    db.upsert_documents(docs)

    move_batch = []
    undo_batch = []
    for i in range(n_files):
        old_fp = f"big_{i:04d}.txt"
        new_fp = f"Archive/big_{i:04d}.txt"
        move_batch.append(
            {"type": "verified_target", "args": (base_dir, f"h_{i:04d}", "Archive")}
        )
        move_batch.append({"type": "document_path", "args": (base_dir, old_fp, new_fp)})
        undo_batch.append(
            {
                "type": "document_path",
                "args": (base_dir, new_fp, old_fp),
                "clear_verified_target": True,
            }
        )

    db.execute_batch_updates(move_batch)
    _, vocab = _fetch_tfidf_snapshot(db_path, base_dir)
    assert vocab["sharedterm"] == n_files
    assert len(vocab) == n_files + 1

    db.execute_batch_updates(undo_batch)
    doc_terms_after, vocab_after = _fetch_tfidf_snapshot(db_path, base_dir)
    assert doc_terms_after == {}
    assert vocab_after == {}


def test_document_path_precomputed_file_hash_skips_disk_hashing_and_clears_ephemeral(
    db_env,
):
    """Caller-supplied file_hash avoids disk hashing on unindexed files and clears ephemeral state."""
    db, base_dir, _, _ = db_env
    sorted_dir = os.path.join(base_dir, "Sorted")
    os.makedirs(sorted_dir, exist_ok=True)
    disk_file = os.path.join(sorted_dir, "prehashed.bin")
    with open(disk_file, "wb") as f:
        f.write(b"binary payload")

    db._record_ephemeral_bypass({base_dir: {"prehashed.bin": "ephem_hash_value"}})
    assert (
        db._peek_ephemeral_bypass_hash(base_dir, "prehashed.bin") == "ephem_hash_value"
    )

    with patch(
        "app.core.resilient_file_ops.resilient_file_hash",
        wraps=resilient_file_hash,
    ) as mock_hash:
        db.execute_batch_updates(
            [
                {
                    "type": "document_path",
                    "args": (base_dir, "prehashed.bin", "Sorted/prehashed.bin"),
                    "file_hash": "caller_supplied_sha256",
                }
            ]
        )

    assert mock_hash.call_count == 0
    assert db._peek_ephemeral_bypass_hash(base_dir, "prehashed.bin") == ""
    docs = {row[0]: (row[2], row[3]) for row in db.get_all_documents(base_dir)}
    assert docs["Sorted/prehashed.bin"] == ("caller_supplied_sha256", "Sorted")


def test_document_path_omitted_hash_precomputes_outside_db_worker_and_transaction(
    db_env,
):
    """Omitted-hash fallback computes resilient_file_hash off DBWorkerThread and outside any SQLite tx."""
    db, base_dir, db_path, worker = db_env
    sorted_dir = os.path.join(base_dir, "Sorted")
    os.makedirs(sorted_dir, exist_ok=True)

    updates = []
    expected_hashes: dict[str, str] = {}
    for i in range(3):
        rel_dst = f"Sorted/unindexed_{i}.bin"
        disk_file = os.path.join(base_dir, rel_dst)
        with open(disk_file, "wb") as f:
            f.write(f"unindexed payload {i}".encode())
        expected_hashes[rel_dst] = resilient_file_hash(disk_file, skip_media_tags=True)
        updates.append(
            {
                "type": "document_path",
                "args": (base_dir, f"unindexed_{i}.bin", rel_dst),
            }
        )

    call_contexts: list[tuple[bool, bool]] = []

    def _recording_hash(path: str, *args, **kwargs) -> str:
        on_worker = threading.current_thread() is worker.thread
        in_tx = bool(get_db_connection(db_path).in_transaction)
        call_contexts.append((on_worker, in_tx))
        return resilient_file_hash(path, *args, **kwargs)

    with patch(
        "app.core.resilient_file_ops.resilient_file_hash",
        side_effect=_recording_hash,
    ):
        db.execute_batch_updates(updates)

    assert len(call_contexts) == 3
    assert all(not on_worker and not in_tx for on_worker, in_tx in call_contexts)

    docs = {row[0]: (row[2], row[3]) for row in db.get_all_documents(base_dir)}
    for rel_dst, expected_hash in expected_hashes.items():
        assert docs[rel_dst] == (expected_hash, "Sorted")


def test_document_path_prehash_edge_cases_clear_vt_chain_and_unreadable(db_env):
    """clear_verified_target skips pre-hashing, intra-batch chains avoid redundant hashing, OSError is suppressed."""
    db, base_dir, _, _ = db_env
    for sub in ("Mid", "Final", "Broken"):
        os.makedirs(os.path.join(base_dir, sub), exist_ok=True)

    undo_file = os.path.join(base_dir, "undo_unindexed.bin")
    with open(undo_file, "wb") as f:
        f.write(b"undo payload")

    mid_file = os.path.join(base_dir, "Mid", "chain_raw.bin")
    final_file = os.path.join(base_dir, "Final", "chain_raw.bin")
    with open(mid_file, "wb") as f:
        f.write(b"chain payload")
    with open(final_file, "wb") as f:
        f.write(b"chain payload")

    broken_file = os.path.join(base_dir, "Broken", "unreadable.bin")
    with open(broken_file, "wb") as f:
        f.write(b"broken payload")

    hashed_paths: list[str] = []

    def _selective_hash(path: str, *args, **kwargs) -> str:
        hashed_paths.append(os.path.normpath(path))
        if os.path.normpath(path) == os.path.normpath(broken_file):
            raise OSError("simulated unreadable file")
        return resilient_file_hash(path, *args, **kwargs)

    with patch(
        "app.core.resilient_file_ops.resilient_file_hash",
        side_effect=_selective_hash,
    ):
        db.execute_batch_updates(
            [
                {
                    "type": "document_path",
                    "args": (base_dir, "Mid/undo_unindexed.bin", "undo_unindexed.bin"),
                    "clear_verified_target": True,
                },
                {
                    "type": "document_path",
                    "args": (base_dir, "chain_raw.bin", "Mid/chain_raw.bin"),
                },
                {
                    "type": "document_path",
                    "args": (base_dir, "Mid/chain_raw.bin", "Final/chain_raw.bin"),
                },
                {
                    "type": "document_path",
                    "args": (base_dir, "unreadable.bin", "Broken/unreadable.bin"),
                },
            ]
        )

    assert os.path.normpath(undo_file) not in hashed_paths
    assert os.path.normpath(mid_file) in hashed_paths
    assert os.path.normpath(final_file) not in hashed_paths

    docs = {row[0]: (row[2], row[3]) for row in db.get_all_documents(base_dir)}
    assert "undo_unindexed.bin" not in docs
    assert "Final/chain_raw.bin" in docs
    assert docs["Final/chain_raw.bin"][0] == resilient_file_hash(
        mid_file, skip_media_tags=True
    )
    assert docs["Final/chain_raw.bin"][1] == "Final"
    assert docs["Broken/unreadable.bin"] == (None, "Broken")


def test_build_post_move_db_updates_attaches_file_hash():
    """_build_post_move_db_updates attaches file_hash when truthy while keeping 3-tuple args."""
    with_hash = _build_post_move_db_updates(
        "/base", "a.bin", "Sorted/a.bin", file_hash="deadbeef"
    )
    doc_upd = [u for u in with_hash if u["type"] == "document_path"][0]
    assert doc_upd["args"] == ("/base", "a.bin", "Sorted/a.bin")
    assert doc_upd["file_hash"] == "deadbeef"

    without_hash = _build_post_move_db_updates(
        "/base", "a.bin", "Sorted/a.bin", file_hash=None
    )
    doc_upd_none = [u for u in without_hash if u["type"] == "document_path"][0]
    assert doc_upd_none["args"] == ("/base", "a.bin", "Sorted/a.bin")
    assert "file_hash" not in doc_upd_none
