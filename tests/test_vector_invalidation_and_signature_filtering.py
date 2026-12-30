"""Regression tests for atomic vector invalidation on upsert and model-signature read filtering."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from app.core.analyzer import IncrementalAnalyzer, pre_fetch_historical_corpus
from app.core.analyzer_strategies import GenerativeNamingStrategy
from app.core.db import Database
from app.core.db_conn import clear_connection_cache, get_db_connection
from app.core.db_conn import sqlite3 as db_sqlite3
from app.core.db_worker import DBWorker
from app.core.domain_contracts import validate_corpus_prefetch_batch
from app.core.semantic_embeddings import ModelProperties, SemanticEmbeddingManager


@pytest.fixture
def isolated_db(tmp_path: Path):
    """Provide an isolated Database + DBWorker pair."""
    worker = DBWorker()
    db_file = tmp_path / "vector_invalidation.db"
    database = Database(db_file, worker)
    base_dir = str(tmp_path / "workspace")
    try:
        yield base_dir, database
    finally:
        worker.stop()
        clear_connection_cache()


def _encrypt_vec(db: Database, vector: list[float]) -> str:
    return db.crypto.encrypt_vector(json.dumps(vector)).decode("utf-8")


def _raw_vector_rows(db: Database, base_dir: str) -> list[tuple[str, str | None]]:
    conn = get_db_connection(db.db_path)
    with conn:
        return list(
            conn.execute(
                "SELECT filepath, model_signature FROM document_vectors WHERE base_dir = ? ORDER BY filepath",
                (base_dir,),
            ).fetchall()
        )


def test_upsert_documents_invalidates_vector_on_hash_change_and_preserves_when_unchanged(
    isolated_db: tuple[str, Database],
) -> None:
    """Changing file_hash deletes document_vectors atomically; identical file_hash preserves it."""
    base_dir, db = isolated_db
    db.set_model_metadata("active_model_signature", "sig_v1")

    db.upsert_documents(
        [
            (base_dir, "alpha.txt", "hash_a1", "initial alpha content"),
            (base_dir, "beta.txt", "hash_b1", "initial beta content"),
        ]
    )
    db.upsert_document_vectors(
        base_dir,
        [
            ("alpha.txt", [1.0, 0.0, 0.0, 0.0]),
            ("beta.txt", [0.0, 1.0, 0.0, 0.0]),
        ],
        model_signature="sig_v1",
    )

    # Identical file_hash must preserve cached vectors.
    db.upsert_documents(
        [
            (base_dir, "alpha.txt", "hash_a1", "initial alpha content"),
            (base_dir, "beta.txt", "hash_b1", "initial beta content"),
        ]
    )
    assert db.get_document_vector(base_dir, "alpha.txt") == [1.0, 0.0, 0.0, 0.0]
    assert db.get_document_vector(base_dir, "beta.txt") == [0.0, 1.0, 0.0, 0.0]

    # Updating alpha's hash deletes alpha's vector while keeping beta's vector intact.
    db.upsert_documents(
        [
            (base_dir, "alpha.txt", "hash_a2", "updated alpha content"),
            (base_dir, "beta.txt", "hash_b1", "initial beta content"),
        ]
    )
    assert db.get_document_vector(base_dir, "alpha.txt") is None
    assert db.get_document_vector(base_dir, "beta.txt") == [0.0, 1.0, 0.0, 0.0]
    assert _raw_vector_rows(db, base_dir) == [("beta.txt", "sig_v1")]

    # Single-document upsert_document delegates to upsert_documents and also invalidates.
    db.upsert_document(base_dir, "beta.txt", "hash_b2", "updated beta content")
    assert db.get_document_vector(base_dir, "beta.txt") is None
    assert _raw_vector_rows(db, base_dir) == []


def test_upsert_documents_invalidates_mixed_posix_and_windows_separators(
    isolated_db: tuple[str, Database],
) -> None:
    """Mixed POSIX/Windows separator rows in document_vectors are all invalidated on hash change."""
    base_dir, db = isolated_db
    db.set_model_metadata("active_model_signature", "sig_v1")

    db.upsert_documents(
        [
            (base_dir, "sub/dir/report.txt", "hash_1", "v1 report"),
            (base_dir, "sub/dir/keep.txt", "hash_keep", "unchanged"),
        ]
    )

    conn = get_db_connection(db.db_path)
    with conn:
        # Seed POSIX, Windows, and mixed-slash vector rows for the same logical path.
        conn.executemany(
            """
            INSERT INTO document_vectors (base_dir, filepath, vector, model_signature)
            VALUES (?, ?, ?, ?)
            """,
            [
                (
                    base_dir,
                    "sub/dir/report.txt",
                    _encrypt_vec(db, [1.0, 0.0]),
                    "sig_v1",
                ),
                (
                    base_dir,
                    r"sub\dir\report.txt",
                    _encrypt_vec(db, [0.9, 0.1]),
                    "sig_v1",
                ),
                (
                    base_dir,
                    r"sub/dir\report.txt",
                    _encrypt_vec(db, [0.8, 0.2]),
                    "sig_v1",
                ),
                (
                    base_dir,
                    "sub/dir/keep.txt",
                    _encrypt_vec(db, [0.0, 1.0]),
                    "sig_v1",
                ),
            ],
        )

    # Upsert using Windows separators with identical hash preserves keep.txt vector.
    db.upsert_documents([(base_dir, r"sub\dir\keep.txt", "hash_keep", "unchanged")])
    assert db.get_document_vector(base_dir, "sub/dir/keep.txt") == [0.0, 1.0]

    # Upsert using Windows separators with a new hash removes all slash variants for report.txt.
    db.upsert_documents([(base_dir, r"sub\dir\report.txt", "hash_2", "v2 report")])
    assert _raw_vector_rows(db, base_dir) == [("sub/dir/keep.txt", "sig_v1")]


def test_upsert_documents_vector_invalidation_is_atomic_with_document_update(
    isolated_db: tuple[str, Database],
) -> None:
    """If the upsert transaction fails, both document update and vector deletion roll back."""
    base_dir, db = isolated_db
    db.set_model_metadata("active_model_signature", "sig_v1")

    db.upsert_document(base_dir, "atomic.txt", "hash_old", "old text")
    db.upsert_document_vectors(
        base_dir, [("atomic.txt", [1.0, 2.0, 3.0])], model_signature="sig_v1"
    )

    conn = get_db_connection(db.db_path)
    with conn:
        conn.execute(
            """
            CREATE TRIGGER abort_vector_delete
            BEFORE DELETE ON document_vectors
            BEGIN
                SELECT RAISE(ABORT, 'simulated failure');
            END;
            """
        )

    try:
        with pytest.raises(db_sqlite3.IntegrityError):
            db.upsert_document(base_dir, "atomic.txt", "hash_new", "new text")
    finally:
        with conn:
            conn.execute("DROP TRIGGER IF EXISTS abort_vector_delete")

    # Both the document hash and its vector must remain at their pre-transaction values.
    hashes = db.get_document_hashes(base_dir, ["atomic.txt"])
    assert hashes["atomic.txt"] == "hash_old"
    assert db.get_document_vector(base_dir, "atomic.txt") == [1.0, 2.0, 3.0]


def test_vector_read_queries_exclude_null_and_mismatched_model_signatures(
    isolated_db: tuple[str, Database],
) -> None:
    """All vector read APIs exclude NULL or mismatched signatures and default to model_metadata."""
    base_dir, db = isolated_db
    sig_a = "onnx_384_model_a"
    sig_b = "onnx_384_model_b"

    db.upsert_documents(
        [
            (base_dir, "doc_a.txt", "h_a", "content a"),
            (base_dir, "doc_b.txt", "h_b", "content b"),
            (base_dir, "doc_null.txt", "h_n", "content null"),
        ]
    )
    db.set_user_verified_target(base_dir, "h_a", "FolderA")
    db.set_user_verified_target(base_dir, "h_b", "FolderB")
    db.set_user_verified_target(base_dir, "h_n", "FolderNull")

    vec_a = [1.0] + [0.0] * 383
    vec_b = [0.0, 1.0] + [0.0] * 382
    vec_n = [0.0, 0.0, 1.0] + [0.0] * 381

    conn = get_db_connection(db.db_path)
    with conn:
        conn.executemany(
            """
            INSERT INTO document_vectors (base_dir, filepath, vector, model_signature)
            VALUES (?, ?, ?, ?)
            """,
            [
                (base_dir, "doc_a.txt", _encrypt_vec(db, vec_a), sig_a),
                (base_dir, "doc_b.txt", _encrypt_vec(db, vec_b), sig_b),
                (base_dir, "doc_null.txt", _encrypt_vec(db, vec_n), None),
            ],
        )

    # Set active_model_signature to sig_b (same 384-d dimension as sig_a).
    db.set_model_metadata("active_model_signature", sig_b)

    # 1. get_document_vector defaults to model_metadata['active_model_signature']
    assert db.get_document_vector(base_dir, "doc_b.txt") == vec_b
    assert db.get_document_vector(base_dir, "doc_a.txt") is None
    assert db.get_document_vector(base_dir, "doc_null.txt") is None
    # Explicit active_model_signature override
    assert (
        db.get_document_vector(base_dir, "doc_a.txt", active_model_signature=sig_a)
        == vec_a
    )
    assert (
        db.get_document_vector(base_dir, "doc_null.txt", active_model_signature=sig_a)
        is None
    )

    # 2. get_document_vectors_batch defaults to model_metadata['active_model_signature']
    batch_default = db.get_document_vectors_batch(
        base_dir, ["doc_a.txt", "doc_b.txt", "doc_null.txt"]
    )
    assert list(batch_default.keys()) == ["doc_b.txt"]
    assert batch_default["doc_b.txt"] == vec_b

    batch_sig_a = db.get_document_vectors_batch(
        base_dir,
        ["doc_a.txt", "doc_b.txt", "doc_null.txt"],
        active_model_signature=sig_a,
    )
    assert list(batch_sig_a.keys()) == ["doc_a.txt"]
    assert batch_sig_a["doc_a.txt"] == vec_a

    # 3. get_verified_historical_vectors (include_unvectorized=False)
    hist_inner = db.get_verified_historical_vectors(
        base_dir, include_unvectorized=False
    )
    assert [(fp, folder) for fp, folder, _ in hist_inner] == [("doc_b.txt", "FolderB")]
    assert hist_inner[0][2] == vec_b

    # 4. get_verified_historical_vectors (include_unvectorized=True) returns None vector for stale/NULL rows
    hist_left = db.get_verified_historical_vectors(base_dir, include_unvectorized=True)
    hist_left_map = {fp: (folder, vec) for fp, folder, vec in hist_left}
    assert hist_left_map == {
        "doc_a.txt": ("FolderA", None),
        "doc_b.txt": ("FolderB", vec_b),
        "doc_null.txt": ("FolderNull", None),
    }

    # Explicit override on get_verified_historical_vectors
    hist_sig_a = db.get_verified_historical_vectors(
        base_dir, include_unvectorized=False, active_model_signature=sig_a
    )
    assert [(fp, folder) for fp, folder, _ in hist_sig_a] == [("doc_a.txt", "FolderA")]


def test_file_overwrite_and_same_dim_model_swap_refresh_vectors_end_to_end(
    isolated_db: tuple[str, Database],
    tmp_path: Path,
) -> None:
    """Overwriting a file or swapping between two 384-d models refreshes all vector queries."""
    base_dir, db = isolated_db
    model_a_dir = tmp_path / "model_a"
    model_b_dir = tmp_path / "model_b"
    model_a_dir.mkdir()
    model_b_dir.mkdir()

    props_a = ModelProperties("sig_384_a", 384, "1.0.0", is_valid=True)
    props_b = ModelProperties("sig_384_b", 384, "2.0.0", is_valid=True)

    vec_a_v1 = [1.0] + [0.0] * 383
    vec_a_v2 = [0.0, 1.0] + [0.0] * 382
    vec_b_v2 = [0.0, 0.0, 1.0] + [0.0] * 381

    db.upsert_document(base_dir, "invoice.txt", "hash_v1", "invoice v1 text")
    db.set_user_verified_target(base_dir, "hash_v1", "Finance")

    with patch(
        "app.core.semantic_embeddings.get_active_model_properties",
        return_value=props_a,
    ):
        manager_a = SemanticEmbeddingManager(db, model_path=str(model_a_dir))
        with patch.object(manager_a, "generate_embedding", return_value=vec_a_v1):
            vecs = manager_a.get_vectors_batch(
                base_dir, ["invoice.txt"], regenerate=True
            )
            assert vecs["invoice.txt"] == vec_a_v1

        assert db.get_documents_missing_vectors(base_dir) == []
        assert len(db.get_verified_historical_vectors(base_dir)) == 1

        # 1. Overwrite file with new content and file_hash.
        db.upsert_document(base_dir, "invoice.txt", "hash_v2", "invoice v2 text")
        assert db.get_document_vector(base_dir, "invoice.txt") is None
        assert db.get_verified_historical_vectors(base_dir) == []
        assert [fp for fp, _ in db.get_documents_missing_vectors(base_dir)] == [
            "invoice.txt"
        ]

        with patch.object(manager_a, "generate_embedding", return_value=vec_a_v2):
            refreshed = manager_a.get_vectors_batch(
                base_dir, ["invoice.txt"], regenerate=True
            )
            assert refreshed["invoice.txt"] == vec_a_v2
        assert db.get_documents_missing_vectors(base_dir) == []

    # 2. Swap to another 384-dimension model (same dimension, new signature).
    with patch(
        "app.core.semantic_embeddings.get_active_model_properties",
        return_value=props_b,
    ):
        manager_b = SemanticEmbeddingManager(db, model_path=str(model_b_dir))
        # Startup must not purge document_vectors table synchronously.
        assert db.get_document_vectors_count() == 1
        assert db.get_model_metadata("active_model_signature") == "sig_384_b"

        # Reads must exclude old-model vectors; missing-vectors query must include the file.
        assert db.get_verified_historical_vectors(base_dir) == []
        assert [fp for fp, _ in db.get_documents_missing_vectors(base_dir)] == [
            "invoice.txt"
        ]
        assert (
            manager_b.get_vectors_batch(base_dir, ["invoice.txt"], regenerate=False)
            == {}
        )

        # Regenerating recomputes and stores fresh vector under sig_384_b.
        with patch.object(manager_b, "generate_embedding", return_value=vec_b_v2):
            rebuilt = manager_b.get_vectors_batch(
                base_dir, ["invoice.txt"], regenerate=True
            )
            assert rebuilt["invoice.txt"] == vec_b_v2

        assert db.get_documents_missing_vectors(base_dir) == []
        hist = db.get_verified_historical_vectors(base_dir)
        assert len(hist) == 1
        assert hist[0][2] == vec_b_v2


def test_downstream_anchor_routing_and_exemplar_strategies_never_use_stale_vectors(
    isolated_db: tuple[str, Database],
    tmp_path: Path,
) -> None:
    """Anchor routing, prefetched corpus, and exemplar strategies ignore stale-model vectors."""
    base_dir, db = isolated_db
    model_dir = tmp_path / "model_b"
    model_dir.mkdir()

    # Seed verified historical doc with old 384-d model signature sig_old.
    db.set_model_metadata("active_model_signature", "sig_old")
    db.upsert_document(base_dir, "hist.txt", "h_hist", "quarterly tax return")
    db.set_user_verified_target(base_dir, "h_hist", "Taxes")
    stale_vec = [1.0] + [0.0] * 383
    db.upsert_document_vectors(base_dir, [("hist.txt", stale_vec)], "sig_old")

    # Swap active model metadata to new 384-d signature sig_new.
    db.set_model_metadata("active_model_signature", "sig_new")
    db.set_model_metadata("active_model_dimensions", "384")
    db.set_model_metadata("active_model_version", "2.0.0")

    # 1. pre_fetch_historical_corpus must NOT include stale vectors from sig_old.
    prefetched = pre_fetch_historical_corpus(
        db=db,
        base_dir=base_dir,
        documents=["quarterly tax return"],
        pre_fetched_vectors=[[0.0, 1.0] + [0.0] * 382],
        max_examples=10,
    )
    assert prefetched["model_metadata"]["active_model_signature"] == "sig_new"
    assert len(prefetched["examples"]) == 1
    assert prefetched["examples"][0]["filepath"] == "hist.txt"
    assert prefetched["examples"][0]["vector"] is None

    # 2. GenerativeNamingStrategy must ignore prefetched vectors whose metadata signature mismatches.
    strategy = GenerativeNamingStrategy()
    strategy.stop_words = set()
    strategy.model_path = str(model_dir)
    strategy.generator = MagicMock()
    strategy._model_initialized = True
    strategy.set_db_context(db, base_dir)
    strategy.pre_fetched_corpus = validate_corpus_prefetch_batch(
        {
            "model_metadata": {
                "active_model_signature": "sig_old",
                "active_model_dimensions": "384",
                "active_model_version": "1.0.0",
            },
            "examples": [
                {
                    "filepath": "hist.txt",
                    "user_verified_target_path": "Taxes",
                    "vector": stale_vec,
                    "text": "quarterly tax return",
                }
            ],
        }
    )

    fake_em = MagicMock()
    fake_em.is_mock = False
    fake_em.is_degraded = False
    fake_em.is_reconstruction_active.return_value = False
    fake_em.signature = "sig_new"
    fake_em.dimensions = 384
    fake_em.validate_vector_dimension.return_value = True
    # Return vector identical to stale_vec; if stale_vec were used, similarity=1.0 -> "Taxes".
    fake_em.get_embedding.return_value = stale_vec

    with (
        patch.object(
            strategy,
            "_create_ready_embedding_manager",
            return_value=fake_em,
        ),
        patch.object(
            strategy,
            "_run_prompt",
            return_value="Fresh Generated Folder",
        ),
    ):
        chosen = strategy._get_cluster_keywords(["unrelated new document text"])
        assert chosen != "Taxes"

    # 3. Anchor routing cache must key by embedding manager signature and preserve TF-IDF fallback when degraded.
    analyzer = IncrementalAnalyzer(
        max_folders=3, stop_words=set(), db=db, model_path=None
    )
    try:
        mock_em = MagicMock()
        mock_em.is_mock = False
        mock_em.is_degraded = False
        mock_em.is_reconstruction_active.return_value = False
        mock_em.dimensions = 4
        mock_em.signature = "sig_1"
        mock_em.validate_vector_dimension.side_effect = lambda v: (
            isinstance(v, list) and len(v) == 4
        )
        mock_em.get_vectors_batch.return_value = {"doc.txt": [1.0, 0.0, 0.0, 0.0]}
        mock_em.generate_embedding.side_effect = lambda _text: (
            [1.0, 0.0, 0.0, 0.0]
            if mock_em.signature == "sig_1"
            else [0.0, 1.0, 0.0, 0.0]
        )
        analyzer.embedding_manager = mock_em

        matched_1, rem_1, _ = analyzer._anchor_files_to_existing_folders(
            ["doc.txt"],
            ["tax invoice"],
            ["Taxes"],
            base_dir=base_dir,
            dest_dir=None,
            is_rejected_fn=lambda _fn, _folder: False,
        )
        assert len(matched_1) == 1
        assert matched_1[0][1] == "Taxes"
        assert rem_1 == []

        # Swap signature on the same embedding manager instance -> folder profile must be re-embedded
        # and orthogonal vectors must not match.
        mock_em.signature = "sig_2"
        matched_2, rem_2, _ = analyzer._anchor_files_to_existing_folders(
            ["doc.txt"],
            ["unrelated alpha beta"],
            ["Taxes"],
            base_dir=base_dir,
            dest_dir=None,
            is_rejected_fn=lambda _fn, _folder: False,
        )
        assert matched_2 == []
        assert rem_2 == ["doc.txt"]

        # Degraded embedding manager must fall back cleanly to TF-IDF similarity.
        mock_em.is_degraded = True
        matched_tfidf, rem_tfidf, _ = analyzer._anchor_files_to_existing_folders(
            ["taxes_invoice.txt"],
            ["taxes annual return"],
            ["Taxes"],
            base_dir=base_dir,
            dest_dir=None,
            is_rejected_fn=lambda _fn, _folder: False,
        )
        assert len(matched_tfidf) == 1
        assert matched_tfidf[0][1] == "Taxes"
        assert rem_tfidf == []
    finally:
        analyzer.terminate()
