"""Regression tests for incremental SQLite TF-IDF prefetch and verified-only DB queries."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from app.core.analyzer import pre_fetch_historical_corpus
from app.core.analyzer_strategies import GenerativeNamingStrategy
from app.core.db import Database
from app.core.db_conn import clear_connection_cache, get_db_connection
from app.core.db_worker import DBWorker
from app.core.model_registry import SharedModelRegistry

_TOPICS = (
    (
        "Finance",
        "quarterly financial invoice accounting balance sheet revenue audit tax",
    ),
    (
        "Engineering",
        "software engineering python database sqlite migration architecture query",
    ),
    (
        "Legal",
        "legal contract agreement compliance privacy policy nondisclosure clause",
    ),
    ("Medical", "medical clinical patient lab report diagnosis prescription pharmacy"),
)


@pytest.fixture(autouse=True)
def _bind_consented_settings():
    registry = SharedModelRegistry.get_instance()
    registry.bind_settings(SimpleNamespace(AI_CONSENT_GRANTED=True, MODEL_THREADS=2))
    yield
    registry.clear_cached_settings()


@pytest.fixture
def isolated_db(tmp_path: Path):
    """Provide an isolated Database and DBWorker backed by tmp_path."""
    worker = DBWorker()
    db = Database(tmp_path / "prefetch_perf.db", worker)
    base_dir = str(tmp_path / "workspace")
    try:
        yield base_dir, db
    finally:
        worker.stop()
        clear_connection_cache()


def _seed_mixed_corpus(
    db: Database,
    base_dir: str,
    *,
    n_verified: int,
    n_unverified: int = 0,
    with_vectors: bool = True,
) -> None:
    docs = []
    for i in range(n_verified):
        _folder, text = _TOPICS[i % len(_TOPICS)]
        docs.append(
            (base_dir, f"verified_{i:04d}.txt", f"vh_{i:04d}", f"{text} record {i}")
        )
    for i in range(n_unverified):
        _folder, text = _TOPICS[i % len(_TOPICS)]
        docs.append(
            (base_dir, f"unverified_{i:04d}.txt", f"uh_{i:04d}", f"{text} draft {i}")
        )
    db.upsert_documents(docs)

    updates = [
        {
            "type": "verified_target",
            "args": (base_dir, f"vh_{i:04d}", _TOPICS[i % len(_TOPICS)][0]),
        }
        for i in range(n_verified)
    ]
    if updates:
        db.execute_batch_updates(updates)

    if with_vectors and n_verified > 0:
        vecs = [
            (f"verified_{i:04d}.txt", [0.1, 0.2, 0.3, 0.4]) for i in range(n_verified)
        ]
        db.upsert_document_vectors(base_dir, vecs)

    db.invalidate_cache()
    db.matrix_lru_cache.invalidate(base_dir)


@pytest.mark.parametrize("empty_vectors", [None, [], [None, None]])
def test_offline_prefetch_skips_vectors_and_uses_sqlite_tfidf_index(
    isolated_db: tuple[str, Database],
    empty_vectors,
) -> None:
    """Offline pre_fetch_historical_corpus skips vector decryption and decrypts <= max_examples texts."""
    base_dir, db = isolated_db
    _seed_mixed_corpus(db, base_dir, n_verified=80, n_unverified=40, with_vectors=True)

    max_examples = 15
    with (
        patch.object(
            db,
            "get_verified_historical_vectors",
            wraps=db.get_verified_historical_vectors,
        ) as spy_vecs,
        patch.object(
            db,
            "get_documents_by_filepaths",
            wraps=db.get_documents_by_filepaths,
        ) as spy_by_fps,
        patch.object(
            db.crypto, "decrypt_text", wraps=db.crypto.decrypt_text
        ) as spy_text,
        patch.object(
            db.crypto,
            "decrypt_and_parse_vector",
            wraps=db.crypto.decrypt_and_parse_vector,
        ) as spy_vec_decrypt,
    ):
        batch = pre_fetch_historical_corpus(
            db,
            base_dir=base_dir,
            documents=["quarterly invoice tax revenue audit balance sheet"],
            pre_fetched_vectors=empty_vectors,
            max_examples=max_examples,
        )

    assert spy_vecs.call_count == 0
    assert spy_vec_decrypt.call_count == 0
    assert spy_by_fps.call_count == 1
    requested_fps = spy_by_fps.call_args[0][1]
    assert len(requested_fps) <= max_examples
    assert spy_text.call_count <= max_examples

    assert len(batch.examples) == max_examples
    assert all(ex.vector is None for ex in batch.examples)
    assert all(ex.text for ex in batch.examples)
    assert all(not ex.filepath.startswith("unverified_") for ex in batch.examples)
    # Top ranked examples should come from Finance
    top_folders = [ex.user_verified_target_path for ex in batch.examples[:5]]
    assert all(folder == "Finance" for folder in top_folders)


def test_offline_prefetch_empty_tfidf_tables_falls_back_to_verified_text_ranking(
    isolated_db: tuple[str, Database],
) -> None:
    """When SQLite TF-IDF tables have zero indexed terms, offline prefetch falls back to verified-only text ranking."""
    base_dir, db = isolated_db
    _seed_mixed_corpus(db, base_dir, n_verified=60, n_unverified=30, with_vectors=True)

    # Clear SQLite TF-IDF tables to simulate an unindexed workspace
    conn = get_db_connection(db.db_path)
    with conn:
        conn.execute("DELETE FROM tfidf_vocab WHERE base_dir = ?", (base_dir,))
        conn.execute("DELETE FROM tfidf_doc_terms WHERE base_dir = ?", (base_dir,))
        conn.execute("DELETE FROM tfidf_matrix_cache WHERE base_dir = ?", (base_dir,))
    db.matrix_lru_cache.invalidate(base_dir)

    max_examples = 10
    with (
        patch.object(
            db,
            "get_verified_historical_vectors",
            wraps=db.get_verified_historical_vectors,
        ) as spy_vecs,
        patch.object(
            db.crypto, "decrypt_text", wraps=db.crypto.decrypt_text
        ) as spy_text,
    ):
        batch = pre_fetch_historical_corpus(
            db,
            base_dir=base_dir,
            documents=["quarterly invoice tax revenue audit balance sheet"],
            pre_fetched_vectors=None,
            max_examples=max_examples,
        )

    assert spy_vecs.call_count == 0
    # Fallback decrypts only verified rows (60), never the 30 unverified rows
    assert spy_text.call_count == 60
    assert len(batch.examples) == max_examples
    assert all(ex.vector is None for ex in batch.examples)
    assert all(not ex.filepath.startswith("unverified_") for ex in batch.examples)
    assert all(ex.user_verified_target_path == "Finance" for ex in batch.examples[:5])


def test_semantic_prefetch_preserves_vector_ranking_and_corrupted_tracking(
    isolated_db: tuple[str, Database],
) -> None:
    """When pre_fetched_vectors is populated, semantic ranking and corrupted-vector tracking remain active."""
    base_dir, db = isolated_db
    _seed_mixed_corpus(db, base_dir, n_verified=60, n_unverified=20, with_vectors=False)

    vecs = []
    for i in range(59):
        if i == 42:
            vecs.append((f"verified_{i:04d}.txt", [1.0, 0.0, 0.0, 0.0]))
        else:
            vecs.append((f"verified_{i:04d}.txt", [0.0, 1.0, 0.0, 0.0]))
    db.upsert_document_vectors(base_dir, vecs)

    # Insert one corrupted vector blob for verified_0059.txt
    conn = get_db_connection(db.db_path)
    with conn:
        conn.execute(
            "INSERT INTO document_vectors (base_dir, filepath, vector) VALUES (?, ?, ?)",
            (base_dir, "verified_0059.txt", "corrupted-vector-blob"),
        )

    with (
        patch.object(
            db,
            "get_verified_historical_vectors",
            wraps=db.get_verified_historical_vectors,
        ) as spy_vecs,
        patch.object(
            db.crypto, "decrypt_text", wraps=db.crypto.decrypt_text
        ) as spy_text,
    ):
        batch = pre_fetch_historical_corpus(
            db,
            base_dir=base_dir,
            documents=["any query"],
            pre_fetched_vectors=[[1.0, 0.0, 0.0, 0.0]],
            max_examples=10,
        )

    assert spy_vecs.call_count == 1
    assert spy_text.call_count == 10
    assert len(batch.examples) == 10
    assert batch.examples[0].filepath == "verified_0042.txt"
    assert batch.examples[0].vector == [1.0, 0.0, 0.0, 0.0]
    assert "verified_0059.txt" in db.get_corrupted_vectors_by_base_dir(base_dir)


def test_get_all_documents_verified_only_sql_filter_index_and_cache(
    isolated_db: tuple[str, Database],
) -> None:
    """Database.get_all_documents(verified_only=True) uses the composite index and decrypts zero unverified rows."""
    base_dir, db = isolated_db
    _seed_mixed_corpus(db, base_dir, n_verified=10, n_unverified=90, with_vectors=False)

    conn = get_db_connection(db.db_path)
    idx_names = {
        row[0]
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'index' AND tbl_name = 'documents'"
        ).fetchall()
    }
    assert "idx_documents_verified_target" in idx_names

    plan_rows = conn.execute(
        "EXPLAIN QUERY PLAN "
        "SELECT base_dir, filepath, extracted_text, file_hash, user_verified_target_path "
        "FROM documents "
        "WHERE base_dir IN (?) AND user_verified_target_path IS NOT NULL "
        "AND user_verified_target_path != ''",
        (base_dir,),
    ).fetchall()
    plan_text = " ".join(str(r[-1]) for r in plan_rows)
    assert "idx_documents_verified_target" in plan_text

    # Cold cache: verified_only=True decrypts ONLY the 10 verified rows and does not populate full cache
    with patch.object(
        db.crypto, "decrypt_text", wraps=db.crypto.decrypt_text
    ) as spy_text:
        verified_rows = db.get_all_documents(base_dir, verified_only=True)

    assert len(verified_rows) == 10
    assert spy_text.call_count == 10
    assert all(row[3] for row in verified_rows)
    assert db._cached_documents is None

    # Backward compatible default: verified_only=False returns all 100 rows and populates warm cache
    all_rows = db.get_all_documents(base_dir)
    assert len(all_rows) == 100
    assert db._cached_documents is not None

    # Warm cache: verified_only=True filters in-memory with zero decryptions
    with patch.object(
        db.crypto, "decrypt_text", wraps=db.crypto.decrypt_text
    ) as spy_warm:
        warm_verified = db.get_all_documents(base_dir, verified_only=True)

    assert len(warm_verified) == 10
    assert spy_warm.call_count == 0
    assert all(row[3] for row in warm_verified)


def test_routing_tfidf_and_few_shot_fallback_decrypt_zero_unverified_rows(
    isolated_db: tuple[str, Database],
) -> None:
    """Routing TF-IDF and few-shot fallbacks in analyzer_strategies decrypt zero unverified rows."""
    base_dir, db = isolated_db
    _seed_mixed_corpus(
        db, base_dir, n_verified=20, n_unverified=180, with_vectors=False
    )

    strategy = GenerativeNamingStrategy()
    strategy.stop_words = {"the", "and"}
    strategy.set_db_context(db, base_dir)

    # 1. _get_or_build_routing_tfidf_model with cold cache decrypts only the 20 verified rows
    with patch.object(
        db.crypto, "decrypt_text", wraps=db.crypto.decrypt_text
    ) as spy_routing:
        routing_model = strategy._get_or_build_routing_tfidf_model(None, db, base_dir)

    assert routing_model is not None
    assert spy_routing.call_count == 20

    # 2. Few-shot traditional fallback (when SQLite TF-IDF tables are empty) decrypts only 20 verified rows
    conn = get_db_connection(db.db_path)
    with conn:
        conn.execute("DELETE FROM tfidf_vocab WHERE base_dir = ?", (base_dir,))
        conn.execute("DELETE FROM tfidf_doc_terms WHERE base_dir = ?", (base_dir,))
        conn.execute("DELETE FROM tfidf_matrix_cache WHERE base_dir = ?", (base_dir,))
    db.invalidate_cache()
    db.matrix_lru_cache.invalidate(base_dir)

    strategy.generator = MagicMock()
    strategy._model_initialized = True
    strategy.max_features = 5

    with (
        patch.object(
            db.crypto, "decrypt_text", wraps=db.crypto.decrypt_text
        ) as spy_fewshot,
        patch.object(strategy, "_run_prompt", return_value="Finance Reports"),
    ):
        folder_name = strategy._get_cluster_keywords(
            ["quarterly financial invoice tax revenue audit"]
        )

    assert folder_name == "Finance Reports"
    assert spy_fewshot.call_count == 20
