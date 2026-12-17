import math
import os
import subprocess
import sys
import tempfile
import textwrap
from collections import Counter
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np
import pytest
from sklearn.feature_extraction.text import ENGLISH_STOP_WORDS, TfidfVectorizer

from app.core.analyzer import IncrementalAnalyzer
from app.core.analyzer_strategies import GenerativeNamingStrategy
from app.core.db import _ENGLISH_STOP_WORDS, Database
from app.core.db_conn import clear_connection_cache, get_db_connection
from app.core.db_worker import DBWorker
from app.core.model_registry import SharedModelRegistry
from app.core.text_utils import sanitize_text


@pytest.fixture(autouse=True)
def _bind_consented_settings():
    registry = SharedModelRegistry.get_instance()
    registry.bind_settings(SimpleNamespace(AI_CONSENT_GRANTED=True, MODEL_THREADS=2))
    yield
    registry.clear_cached_settings()


@contextmanager
def managed_sqlite_db(tmp_dir, db_filename="test.db"):
    """Context manager to reliably manage and teardown SQLite test database connections and workers."""
    db_worker = DBWorker()
    try:
        db_path = Path(tmp_dir) / db_filename
        db = Database(db_path, db_worker)
        yield db, db_path, db_worker
    finally:
        db_worker.stop()
        clear_connection_cache(only_current_and_inactive=False)


def test_sqlite_incremental_tfidf_lifecycle():
    """Test the full lifecycle of the incremental TF-IDF engine."""
    with tempfile.TemporaryDirectory() as tmp_dir:
        with managed_sqlite_db(tmp_dir, "test_tfidf.db") as (db, db_path, db_worker):
            base_dir = "my_base"
            filepath = "folder/doc1.txt"
            doc_content = "baking delicious chocolate cakes and sweet cupcakes"

            # 1. Initially upserting a document without a verified target should NOT index it in TF-IDF
            db.upsert_document(base_dir, filepath, "hash1", doc_content)

            N, top_terms, doc_terms, doc_metadata = db.get_tfidf_stats(base_dir)
            assert N == 0
            assert len(top_terms) == 0
            assert len(doc_terms) == 0

            # 2. Setting a user verified target should trigger incremental TF-IDF indexing
            db.set_user_verified_target_path(base_dir, filepath, "Baking Recipes")

            # Wait for any async db write to complete
            db_worker.q.join()

            N, top_terms, doc_terms, doc_metadata = db.get_tfidf_stats(base_dir)
            assert N == 1
            assert len(top_terms) > 0
            assert doc_metadata[filepath] == "Baking Recipes"

            # Verify that words like "baking", "chocolate", "cakes" are in the vocab with df = 1
            vocab_dict = dict(top_terms)
            assert vocab_dict["baking"] == 1
            assert vocab_dict["chocolate"] == 1

            # 3. Updating the document content should update TF-IDF term frequencies
            # Let's update the content to add "extra sweet cookies" and remove "cupcakes"
            new_content = "baking delicious chocolate cakes and extra sweet cookies"
            db.upsert_document(base_dir, filepath, "hash1_updated", new_content)

            db_worker.q.join()

            N, top_terms, doc_terms, doc_metadata = db.get_tfidf_stats(base_dir)
            assert N == 1
            vocab_dict = dict(top_terms)
            assert "cookies" in vocab_dict
            assert "cupcakes" not in vocab_dict

            # 4. Moving the document should preserve the statistics but update the path
            new_filepath = "new_folder/doc1_moved.txt"
            db.update_document_path(base_dir, filepath, new_filepath)

            db_worker.q.join()

            N, top_terms, doc_terms, doc_metadata = db.get_tfidf_stats(base_dir)
            assert N == 1
            assert new_filepath in doc_metadata
            assert filepath not in doc_metadata

            # Verify doc_terms now references the new filepath
            assert all(row[0] == new_filepath for row in doc_terms)

            # 5. Reverting/clearing the manual folder assignment should remove it and decrement counters
            db.set_user_verified_target_path(base_dir, new_filepath, "")

            db_worker.q.join()

            N, top_terms, doc_terms, doc_metadata = db.get_tfidf_stats(base_dir)
            assert N == 0
            assert len(top_terms) == 0
            assert len(doc_terms) == 0

            # 6. Re-enabling verified target, then testing clearing
            db.set_user_verified_target_path(base_dir, new_filepath, "Baking Recipes")
            db_worker.q.join()

            N, top_terms, doc_terms, doc_metadata = db.get_tfidf_stats(base_dir)
            assert N == 1

            db.clear(base_dir)
            db_worker.q.join()

            N, top_terms, doc_terms, doc_metadata = db.get_tfidf_stats(base_dir)
            assert N == 0
            assert len(top_terms) == 0
            assert len(doc_terms) == 0


def test_mathematical_equivalence():
    """Verify that incremental TF-IDF and traditional TfidfVectorizer produce identical mathematical results."""
    with tempfile.TemporaryDirectory() as tmp_dir:
        with managed_sqlite_db(tmp_dir, "test_math.db") as (db, db_path, db_worker):
            base_dir = "math_base"

            # Simple 3-document corpus
            corpus = {
                "file1.txt": "the baking recipe for sweet cookies",
                "file2.txt": "corporate finance reports and balance sheets",
                "file3.txt": "sweet corporate earnings showing quarterly sheets of baking finance",
            }

            for filepath, content in corpus.items():
                db.upsert_document(base_dir, filepath, filepath + "_hash", content)
                db.set_user_verified_target_path(base_dir, filepath, "Some Folder")

            db_worker.q.join()

            # Retrieve from DB
            N, top_terms, doc_terms, doc_metadata = db.get_tfidf_stats(base_dir)
            assert N == 3

            # Compute TF-IDF manually using the DB-backed stats
            vocab = {term: idx for idx, (term, df) in enumerate(top_terms)}
            idf_weights = {
                term: math.log((1 + N) / (1 + df)) + 1 for term, df in top_terms
            }

            from collections import defaultdict

            doc_tfs = defaultdict(list)
            for filepath, term, tf in doc_terms:
                doc_tfs[filepath].append((term, tf))

            manual_vectors = {}
            for filepath in corpus:
                vec = np.zeros(len(vocab))
                for term, tf in doc_tfs[filepath]:
                    if term in vocab:
                        idx = vocab[term]
                        tf_weight = 1 + math.log(tf)
                        vec[idx] = tf_weight * idf_weights[term]
                norm = np.linalg.norm(vec)
                if norm > 0:
                    vec = vec / norm
                manual_vectors[filepath] = vec

            # Compute TF-IDF using scikit-learn's TfidfVectorizer
            vectorizer = TfidfVectorizer(
                stop_words="english", max_features=1000, sublinear_tf=True
            )
            hist_texts = list(corpus.values())
            sklearn_matrix = vectorizer.fit_transform(hist_texts).toarray()
            sklearn_vocab = vectorizer.vocabulary_
            sklearn_idf = vectorizer.idf_

            # Match and assert vocabulary values
            for term, idx in vocab.items():
                if term in sklearn_vocab:
                    sk_idx = sklearn_vocab[term]
                    # Check IDF weights are identical
                    assert (
                        pytest.approx(idf_weights[term], rel=1e-5)
                        == sklearn_idf[sk_idx]
                    )

            # Let's perform a query and check similarity rankings
            strategy = GenerativeNamingStrategy()
            strategy.set_db_context(db, base_dir)

            target_docs = ["baking sweet cookies with corporate finance sheets"]
            # We will patch self._run_prompt to inspect the prompt generated
            captured_prompts = []

            def mock_run_prompt(prompt, max_tokens, grammar=None, **kwargs):
                captured_prompts.append(prompt)
                return "Mock Folder"

            strategy._model_initialized = True
            strategy.generator = np.ones(1)  # dummy
            strategy._run_prompt = mock_run_prompt

            res = strategy._get_cluster_keywords(target_docs)
            assert len(captured_prompts) == 1
            prompt = captured_prompts[0]

            # Since the query contains "baking", "sweet", "cookies", "corporate", "finance", "sheets",
            # the highest similarity should be file3.txt (which contains almost all of them),
            # followed by file1.txt and file2.txt.
            # Let's check that the matched examples appear in the prompt context.
            assert "file3.txt" in prompt or "sheets of baking finance" in prompt


def test_batch_tfidf_vocab_large_vocabulary():
    """Verify term counter accuracy with large document vocabularies batched via executemany."""
    with tempfile.TemporaryDirectory() as tmp_dir:
        with managed_sqlite_db(tmp_dir, "test_large_vocab.db") as (
            db,
            db_path,
            db_worker,
        ):
            base_dir = "large_base"
            doc_count = 5
            common_terms = [f"commonword{i:03d}" for i in range(200)]
            shared_terms = [f"sharedword{i:03d}" for i in range(100)]

            for doc_idx in range(doc_count):
                filepath = f"docs/doc_{doc_idx}.txt"
                unique_terms = [f"uniqueword{doc_idx}_{i:03d}" for i in range(200)]
                words = list(common_terms) + unique_terms
                if doc_idx < 2:
                    words.extend(shared_terms)
                content = " ".join(words)
                db.upsert_document(base_dir, filepath, f"hash_{doc_idx}", content)
                db.set_user_verified_target_path(base_dir, filepath, "VerifiedFolder")

            db_worker.q.join()

            conn = get_db_connection(db_path)
            with conn:
                cursor = conn.execute(
                    "SELECT term, df FROM tfidf_vocab WHERE base_dir = ?",
                    (base_dir,),
                )
                vocab = dict(cursor.fetchall())

            # Verify total vocabulary count: 200 common + 100 shared + 5*200 unique = 1300 terms
            assert len(vocab) == 1300
            for term in common_terms:
                assert vocab[term] == doc_count
            for term in shared_terms:
                assert vocab[term] == 2
            for doc_idx in range(doc_count):
                for i in range(200):
                    term = f"uniqueword{doc_idx}_{i:03d}"
                    assert vocab[term] == 1

            # Verify tfidf_doc_terms row count:
            # 5 docs * (200 common + 200 unique) + 2 docs * 100 shared = 2000 + 200 = 2200
            with conn:
                cursor = conn.execute(
                    "SELECT COUNT(*) FROM tfidf_doc_terms WHERE base_dir = ?",
                    (base_dir,),
                )
                assert cursor.fetchone()[0] == 2200


def test_batch_tfidf_vocab_incremental_updates_and_deletions():
    """Verify vocabulary counter decrements, conflict increments, and df<=0 cleanups under batch executemany."""
    with tempfile.TemporaryDirectory() as tmp_dir:
        with managed_sqlite_db(tmp_dir, "test_vocab_updates.db") as (
            db,
            db_path,
            db_worker,
        ):
            base_dir = "update_base"
            doc1 = "folder/doc1.txt"
            doc2 = "folder/doc2.txt"

            doc1_initial = [f"term{i:03d}" for i in range(300)]
            doc2_initial = [f"term{i:03d}" for i in range(100, 300)]

            db.upsert_document(base_dir, doc1, "hash1", " ".join(doc1_initial))
            db.set_user_verified_target_path(base_dir, doc1, "Folder1")

            db.upsert_document(base_dir, doc2, "hash2", " ".join(doc2_initial))
            db.set_user_verified_target_path(base_dir, doc2, "Folder2")

            db_worker.q.join()

            conn = get_db_connection(db_path)
            with conn:
                cursor = conn.execute(
                    "SELECT term, df FROM tfidf_vocab WHERE base_dir = ?",
                    (base_dir,),
                )
                vocab = dict(cursor.fetchall())

            assert len(vocab) == 300
            for i in range(100):
                assert vocab[f"term{i:03d}"] == 1
            for i in range(100, 300):
                assert vocab[f"term{i:03d}"] == 2

            # Now update doc1: remove term000-term049, keep term050-term299, add newterm000-newterm099
            doc1_updated = [f"term{i:03d}" for i in range(50, 300)] + [
                f"newterm{i:03d}" for i in range(100)
            ]
            db.upsert_document(base_dir, doc1, "hash1_v2", " ".join(doc1_updated))
            db_worker.q.join()

            with conn:
                cursor = conn.execute(
                    "SELECT term, df FROM tfidf_vocab WHERE base_dir = ?",
                    (base_dir,),
                )
                vocab = dict(cursor.fetchall())

            # term000-term049 were only in doc1, so their df became 0 and were deleted
            for i in range(50):
                assert f"term{i:03d}" not in vocab
            # term050-term099 are still only in doc1
            for i in range(50, 100):
                assert vocab[f"term{i:03d}"] == 1
            # term100-term299 are in both doc1 and doc2
            for i in range(100, 300):
                assert vocab[f"term{i:03d}"] == 2
            # newterm000-newterm099 are new in doc1
            for i in range(100):
                assert vocab[f"newterm{i:03d}"] == 1

            # Clear doc2 verified target path
            db.set_user_verified_target_path(base_dir, doc2, "")
            db_worker.q.join()

            with conn:
                cursor = conn.execute(
                    "SELECT term, df FROM tfidf_vocab WHERE base_dir = ?",
                    (base_dir,),
                )
                vocab = dict(cursor.fetchall())

            # Now term100-term299 should have df decremented from 2 to 1
            for i in range(100, 300):
                assert vocab[f"term{i:03d}"] == 1

            # Clear doc1 target path (setting it to empty)
            db.set_user_verified_target_path(base_dir, doc1, "")
            db_worker.q.join()

            with conn:
                cursor = conn.execute(
                    "SELECT COUNT(*) FROM tfidf_vocab WHERE base_dir = ?",
                    (base_dir,),
                )
                assert cursor.fetchone()[0] == 0
                cursor = conn.execute(
                    "SELECT COUNT(*) FROM tfidf_doc_terms WHERE base_dir = ?",
                    (base_dir,),
                )
                assert cursor.fetchone()[0] == 0


def test_batch_tfidf_vocab_empty_edge_cases():
    """Verify that empty documents and documents with no eligible terms execute cleanly."""
    with tempfile.TemporaryDirectory() as tmp_dir:
        with managed_sqlite_db(tmp_dir, "test_vocab_empty.db") as (
            db,
            db_path,
            db_worker,
        ):
            base_dir = "empty_base"
            filepath = "empty.txt"

            # 1. Empty string document
            db.upsert_document(base_dir, filepath, "empty_hash", "")
            db.set_user_verified_target_path(base_dir, filepath, "EmptyFolder")
            db_worker.q.join()

            N, top_terms, doc_terms, doc_metadata = db.get_tfidf_stats(base_dir)
            assert N == 0
            assert len(top_terms) == 0
            assert len(doc_terms) == 0

            # 2. Update to only stop words
            db.upsert_document(base_dir, filepath, "stops_hash", "the and of in for")
            db_worker.q.join()

            N, top_terms, doc_terms, doc_metadata = db.get_tfidf_stats(base_dir)
            assert N == 0
            assert len(top_terms) == 0

            # 3. Add actual terms
            db.upsert_document(
                base_dir,
                filepath,
                "valid_hash",
                "machine learning artificial intelligence",
            )
            db_worker.q.join()

            N, top_terms, doc_terms, doc_metadata = db.get_tfidf_stats(base_dir)
            assert N == 1
            assert len(top_terms) == 4

            # 4. Update back to empty content
            db.upsert_document(base_dir, filepath, "empty_again_hash", "")
            db_worker.q.join()

            N, top_terms, doc_terms, doc_metadata = db.get_tfidf_stats(base_dir)
            assert N == 0
            assert len(top_terms) == 0
            assert len(doc_terms) == 0


def test_tfidf_matrix_cache_invalidated_on_document_move_and_custom_stopwords():
    """Verify moving an indexed document invalidates stale tfidf_matrix_cache rows and custom stop words bypass the default analyzer cache."""
    with tempfile.TemporaryDirectory() as tmp_dir:
        with managed_sqlite_db(tmp_dir, "test_matrix_invalidation.db") as (
            db,
            _db_path,
            db_worker,
        ):
            base_dir = "matrix_inval_base"
            db.upsert_document(
                base_dir, "old/doc.txt", "hash_doc", "quantum photonics laser research"
            )
            db.set_user_verified_target_path(base_dir, "old/doc.txt", "Physics")
            db_worker.q.join()

            db.update_tfidf_matrix_cache(base_dir)
            cached_before = db.get_tfidf_matrix_cache(base_dir)
            assert any(r[0] == "old/doc.txt" for r in cached_before)

            db.update_document_path(base_dir, "old/doc.txt", "Physics/doc_moved.txt")
            db_worker.q.join()

            assert db.get_tfidf_matrix_cache(base_dir) == []
            db.update_tfidf_matrix_cache(base_dir)
            cached_after = db.get_tfidf_matrix_cache(base_dir)
            assert all(r[0] == "Physics/doc_moved.txt" for r in cached_after)

            custom_counts = db.compute_term_frequencies(
                "quantum photonics laser", stop_words_list=["quantum"]
            )
            assert "quantum" not in custom_counts
            assert custom_counts["photonics"] == 1


def test_compute_term_frequencies_matches_tfidf_vectorizer_parity(
    monkeypatch: pytest.MonkeyPatch,
):
    """Verify static regex + stopword analyzer matches TfidfVectorizer across edge cases."""
    assert len(_ENGLISH_STOP_WORDS) == 318
    assert _ENGLISH_STOP_WORDS == ENGLISH_STOP_WORDS

    prev_cached = Database._default_tfidf_analyzer
    try:
        Database._default_tfidf_analyzer = None
        default_none = Database._get_tfidf_analyzer(None)
        default_implicit = Database._get_tfidf_analyzer()
        default_english = Database._get_tfidf_analyzer("english")
        assert default_none is default_implicit is default_english
        assert default_none is Database._default_tfidf_analyzer

        custom_analyzer = Database._get_tfidf_analyzer(["quantum"])
        assert custom_analyzer is not default_none
        assert Database._default_tfidf_analyzer is default_none
    finally:
        Database._default_tfidf_analyzer = prev_cached

    samples = [
        "The Quick BROWN Fox Jumps Over THE Lazy Dog, and the FOX ran!",
        "don't email-address foo_bar 2025 v2 a_b 42! (hello, world)",
        "Café naïve résumé Über München 日本語 テスト Straße",
        "a b c x y z I 1 2 9 ok go",
        "the and of to in is it that for on with",
        "Quantum Photonics LASER quantum laser research and the lab",
    ]

    with tempfile.TemporaryDirectory() as tmp_dir:
        with managed_sqlite_db(tmp_dir, "test_parity.db") as (db, _db_path, _db_worker):
            english_analyzer = TfidfVectorizer(stop_words="english").build_analyzer()
            empty_sw_analyzer = TfidfVectorizer(stop_words=[]).build_analyzer()
            custom_sw_analyzer = TfidfVectorizer(
                stop_words=["quantum", "laser"]
            ).build_analyzer()

            for sample in samples:
                cleaned = sanitize_text(sample)
                expected_english = dict(Counter(english_analyzer(cleaned)))
                assert db.compute_term_frequencies(sample) == expected_english
                assert (
                    db.compute_term_frequencies(sample, stop_words_list=None)
                    == expected_english
                )
                assert (
                    db.compute_term_frequencies(sample, stop_words_list="english")
                    == expected_english
                )

                expected_no_sw = dict(Counter(empty_sw_analyzer(cleaned)))
                assert (
                    db.compute_term_frequencies(sample, stop_words_list=[])
                    == expected_no_sw
                )

                expected_custom = dict(Counter(custom_sw_analyzer(cleaned)))
                assert (
                    db.compute_term_frequencies(
                        sample, stop_words_list=["quantum", "laser"]
                    )
                    == expected_custom
                )
                assert (
                    db.compute_term_frequencies(
                        sample, stop_words_list=("quantum", "laser")
                    )
                    == expected_custom
                )
                assert (
                    db.compute_term_frequencies(
                        sample, stop_words_list={"quantum", "laser"}
                    )
                    == expected_custom
                )
                assert (
                    db.compute_term_frequencies(
                        sample, stop_words_list=(w for w in ("quantum", "laser"))
                    )
                    == expected_custom
                )

            assert db.compute_term_frequencies(None) == {}
            assert db.compute_term_frequencies("") == {}
            assert db.compute_term_frequencies("   \t\n  ") == {}

            monkeypatch.setattr("app.core.text_utils.sanitize_text", lambda _text: "")
            assert db.compute_term_frequencies("redacted secret payload") == {}


def test_compute_term_frequencies_and_sort_pipeline_execute_avoid_sklearn_and_scipy(
    isolated_app_dir: Path, tmp_path: Path
):
    """Verify Database.compute_term_frequencies and SortPipeline.execute never import sklearn or scipy."""
    work_dir = tmp_path / "workspace"
    work_dir.mkdir()
    (work_dir / "invoice_alpha.txt").write_text(
        "Quarterly invoice ledger payment reconciliation alpha", encoding="utf-8"
    )
    (work_dir / "invoice_beta.txt").write_text(
        "Quarterly invoice ledger payment reconciliation beta", encoding="utf-8"
    )
    (work_dir / "quantum_notes.txt").write_text(
        "Quantum photonics laser spectroscopy laboratory notes", encoding="utf-8"
    )

    script = textwrap.dedent(
        """
        import sys
        from pathlib import Path

        from app.config import AppSettings
        from app.core.db import Database
        from app.core.db_conn import clear_connection_cache
        from app.core.db_worker import DBWorker
        from app.core.pipeline import SortPipeline
        from app.core.session import AppSession


        def assert_no_ml_imports(stage: str) -> None:
            loaded = sorted(
                mod
                for mod in sys.modules
                if mod == "sklearn"
                or mod.startswith("sklearn.")
                or mod == "scipy"
                or mod.startswith("scipy.")
            )
            assert not loaded, f"Unexpected sklearn/scipy imports after {stage}: {loaded}"


        work_dir = Path(sys.argv[1])
        db_path = Path(sys.argv[2])

        worker = DBWorker()
        try:
            db = Database(db_path, worker)
            assert db.compute_term_frequencies("The quantum laser lab") == {
                "quantum": 1,
                "laser": 1,
                "lab": 1,
            }
            assert db.compute_term_frequencies(
                "The quantum laser lab", stop_words_list=[]
            ) == {
                "the": 1,
                "quantum": 1,
                "laser": 1,
                "lab": 1,
            }
            assert db.compute_term_frequencies(
                "The quantum laser lab", stop_words_list=["quantum"]
            ) == {
                "the": 1,
                "laser": 1,
                "lab": 1,
            }
            assert_no_ml_imports("Database.compute_term_frequencies")
        finally:
            worker.stop()
            clear_connection_cache(only_current_and_inactive=False)

        settings = AppSettings()
        settings.AI_CONSENT_GRANTED = False
        session = AppSession(settings, str(work_dir))
        try:
            pipeline = SortPipeline(session)
            plan = pipeline.plan()
            assert plan, "Expected non-empty sort plan"
            assert_no_ml_imports("SortPipeline.plan")

            outcome = pipeline.execute(plan)
            assert outcome.ok, f"SortPipeline.execute failed: {outcome}"
            assert len(outcome.moved) == 3

            session.db_worker.q.join()
            doc_count, top_terms, _doc_terms, _doc_metadata = session.db.get_tfidf_stats(
                str(work_dir)
            )
            assert doc_count == 3
            assert any(term == "quantum" for term, _df in top_terms)
            assert_no_ml_imports("SortPipeline.execute")
        finally:
            session.close()
            clear_connection_cache(only_current_and_inactive=False)
        """
    )

    env = os.environ.copy()
    proc = subprocess.run(
        [sys.executable, "-c", script, str(work_dir), str(tmp_path / "direct.db")],
        check=False,
        capture_output=True,
        text=True,
        env=env,
    )
    assert proc.returncode == 0, (
        f"Subprocess failed (rc={proc.returncode}):\n"
        f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    )


def test_get_tfidf_stats_selective_skips_unused_scans():
    """Verify _get_tfidf_stats_selective skips doc_terms and metadata SQL scans when disabled."""
    with tempfile.TemporaryDirectory() as tmp_dir:
        with managed_sqlite_db(tmp_dir, "test_selective.db") as (
            db,
            db_path,
            db_worker,
        ):
            base_dir = "selective_base"

            # Empty workspace returns immediately after COUNT query
            conn = get_db_connection(db_path)
            empty_sql: list[str] = []
            conn.set_trace_callback(empty_sql.append)
            try:
                assert db._get_tfidf_stats_selective(
                    base_dir, include_doc_terms=False, include_metadata=False
                ) == (0, [], [], {})
            finally:
                conn.set_trace_callback(None)
            assert any("COUNT(DISTINCT filepath)" in q for q in empty_sql)
            assert not any("FROM documents" in q for q in empty_sql)

            # Populate workspace
            db.upsert_document(
                base_dir, "docs/doc1.txt", "h1", "quantum photonics laser optics"
            )
            db.set_user_verified_target_path(base_dir, "docs/doc1.txt", "Physics")
            db.upsert_document(
                base_dir, "docs/doc2.txt", "h2", "baking chocolate cake recipe"
            )
            db.set_user_verified_target_path(base_dir, "docs/doc2.txt", "Recipes")
            db_worker.q.join()

            full_n, full_top, full_doc_terms, full_meta = db.get_tfidf_stats(base_dir)
            assert full_n == 2
            assert len(full_top) > 0
            assert len(full_doc_terms) > 0
            assert full_meta == {
                "docs/doc1.txt": "Physics",
                "docs/doc2.txt": "Recipes",
            }

            # Skip both doc_terms and metadata scans
            warm_sql: list[str] = []
            conn.set_trace_callback(warm_sql.append)
            try:
                n, top, doc_terms, meta = db._get_tfidf_stats_selective(
                    base_dir, include_doc_terms=False, include_metadata=False
                )
            finally:
                conn.set_trace_callback(None)
            assert (n, top, doc_terms, meta) == (full_n, full_top, [], {})
            assert not any(
                "SELECT filepath, term, tf FROM tfidf_doc_terms" in q for q in warm_sql
            )
            assert not any("FROM documents" in q for q in warm_sql)

            # Skip doc_terms only (keep metadata)
            meta_only_sql: list[str] = []
            conn.set_trace_callback(meta_only_sql.append)
            try:
                n, top, doc_terms, meta = db._get_tfidf_stats_selective(
                    base_dir, include_doc_terms=False, include_metadata=True
                )
            finally:
                conn.set_trace_callback(None)
            assert (n, top, doc_terms, meta) == (full_n, full_top, [], full_meta)
            assert not any(
                "SELECT filepath, term, tf FROM tfidf_doc_terms" in q
                for q in meta_only_sql
            )
            assert any("FROM documents" in q for q in meta_only_sql)

            # Skip metadata only (keep doc_terms)
            terms_only_sql: list[str] = []
            conn.set_trace_callback(terms_only_sql.append)
            try:
                n, top, doc_terms, meta = db._get_tfidf_stats_selective(
                    base_dir, include_doc_terms=True, include_metadata=False
                )
            finally:
                conn.set_trace_callback(None)
            assert (n, top, doc_terms, meta) == (full_n, full_top, full_doc_terms, {})
            assert any(
                "SELECT filepath, term, tf FROM tfidf_doc_terms" in q
                for q in terms_only_sql
            )
            assert not any("FROM documents" in q for q in terms_only_sql)


def test_generate_sorting_plan_warm_cache_skips_unused_scans_and_matches_cold():
    """Verify generate_sorting_plan checks cache first, skips unused scans on warm hits, and matches cold scores."""
    with tempfile.TemporaryDirectory() as tmp_dir:
        with managed_sqlite_db(tmp_dir, "test_plan_warm.db") as (
            db,
            db_path,
            db_worker,
        ):
            base_dir = "plan_warm_base"
            corpus = {
                "hist/file1.txt": "apple banana orange orange citrus",
                "hist/file2.txt": "banana grape grape orange melon",
                "hist/file3.txt": "quarterly ledger invoice balance sheet",
            }
            targets = {
                "hist/file1.txt": "Fruit Basket",
                "hist/file2.txt": "Fruit Basket",
                "hist/file3.txt": "Finance",
            }
            for filepath, content in corpus.items():
                db.upsert_document(base_dir, filepath, f"{filepath}_hash", content)
                db.set_user_verified_target_path(base_dir, filepath, targets[filepath])
            db_worker.q.join()

            candidate_corpus = {"candidate.txt": "apple banana orange citrus"}
            conn = get_db_connection(db_path)

            # 1. Cold cache run: cache is empty, should fetch doc_terms=True, metadata=False and warm the cache
            cold_calls: list[tuple[bool, bool]] = []
            cold_sql: list[str] = []
            orig_selective = db._get_tfidf_stats_selective

            def spy_cold(
                b_dir: str,
                *,
                include_doc_terms: bool = True,
                include_metadata: bool = True,
            ):
                cold_calls.append((include_doc_terms, include_metadata))
                conn.set_trace_callback(cold_sql.append)
                try:
                    return orig_selective(
                        b_dir,
                        include_doc_terms=include_doc_terms,
                        include_metadata=include_metadata,
                    )
                finally:
                    conn.set_trace_callback(None)

            cold_analyzer = IncrementalAnalyzer(
                max_folders=3, stop_words={"the", "and"}, db=db, strategy_name=""
            )
            cold_analyzer.partial_fit(base_dir, candidate_corpus)
            with patch.object(db, "_get_tfidf_stats_selective", side_effect=spy_cold):
                cold_plan = cold_analyzer.generate_sorting_plan(base_dir)
            db_worker.q.join()

            assert cold_calls == [(True, False)]
            assert any(
                "SELECT filepath, term, tf FROM tfidf_doc_terms" in q for q in cold_sql
            )
            assert not any("FROM documents" in q for q in cold_sql)
            assert len(db.get_tfidf_matrix_cache(base_dir)) > 0

            # 2. Warm cache run: should skip both doc_terms and metadata scans and produce identical plan
            warm_calls: list[tuple[bool, bool]] = []
            warm_sql: list[str] = []

            def spy_warm(
                b_dir: str,
                *,
                include_doc_terms: bool = True,
                include_metadata: bool = True,
            ):
                warm_calls.append((include_doc_terms, include_metadata))
                conn.set_trace_callback(warm_sql.append)
                try:
                    return orig_selective(
                        b_dir,
                        include_doc_terms=include_doc_terms,
                        include_metadata=include_metadata,
                    )
                finally:
                    conn.set_trace_callback(None)

            warm_analyzer = IncrementalAnalyzer(
                max_folders=3, stop_words={"the", "and"}, db=db, strategy_name=""
            )
            warm_analyzer.partial_fit(base_dir, candidate_corpus)
            with patch.object(db, "_get_tfidf_stats_selective", side_effect=spy_warm):
                warm_plan = warm_analyzer.generate_sorting_plan(base_dir)

            assert warm_calls == [(False, False)]
            assert not any(
                "SELECT filepath, term, tf FROM tfidf_doc_terms" in q for q in warm_sql
            )
            assert not any("FROM documents" in q for q in warm_sql)
            assert warm_plan == cold_plan
            assert "Fruit Basket" in warm_plan
            assert (
                warm_plan["Fruit Basket"]["candidate.txt"]["routed_by"] == "similarity"
            )


def test_cluster_keywords_warm_cache_skips_doc_terms_and_matches_cold():
    """Verify _get_cluster_keywords uses selective stats on warm hits, preserves cold spy, and matches cold prompts."""
    with tempfile.TemporaryDirectory() as tmp_dir:
        with managed_sqlite_db(tmp_dir, "test_keywords_warm.db") as (
            db,
            db_path,
            db_worker,
        ):
            base_dir = "keywords_warm_base"
            corpus = {
                "file1.txt": "baking recipe sweet cookies chocolate cake",
                "file2.txt": "corporate finance reports balance sheets quarterly",
                "file3.txt": "sweet corporate earnings quarterly sheets baking finance",
            }
            for filepath, content in corpus.items():
                db.upsert_document(base_dir, filepath, f"{filepath}_hash", content)
                db.set_user_verified_target_path(
                    base_dir, filepath, "Historical Folder"
                )
            db_worker.q.join()

            strategy = GenerativeNamingStrategy()
            strategy.set_db_context(db, base_dir)
            strategy._model_initialized = True
            strategy.generator = np.ones(1)

            target_docs = ["baking sweet cookies corporate finance sheets"]
            conn = get_db_connection(db_path)

            # 1. Cold run: calls db.get_tfidf_stats and populates matrix cache
            cold_prompts: list[str] = []

            def capture_cold(prompt, max_tokens, grammar=None, **kwargs):
                cold_prompts.append(prompt)
                return "Mock Folder"

            with (
                patch.object(
                    db, "get_tfidf_stats", wraps=db.get_tfidf_stats
                ) as spy_cold_stats,
                patch.object(strategy, "_run_prompt", side_effect=capture_cold),
            ):
                assert strategy._get_cluster_keywords(target_docs) == "Mock Folder"
            db_worker.q.join()

            assert spy_cold_stats.call_count == 1
            assert len(cold_prompts) == 1
            assert len(db.get_tfidf_matrix_cache(base_dir)) > 0

            # 2. Warm run: skips db.get_tfidf_stats and doc_terms scan, produces identical prompt
            warm_prompts: list[str] = []
            warm_calls: list[tuple[bool, bool]] = []
            warm_sql: list[str] = []
            orig_selective = db._get_tfidf_stats_selective

            def spy_warm_selective(
                b_dir: str,
                *,
                include_doc_terms: bool = True,
                include_metadata: bool = True,
            ):
                warm_calls.append((include_doc_terms, include_metadata))
                conn.set_trace_callback(warm_sql.append)
                try:
                    return orig_selective(
                        b_dir,
                        include_doc_terms=include_doc_terms,
                        include_metadata=include_metadata,
                    )
                finally:
                    conn.set_trace_callback(None)

            def capture_warm(prompt, max_tokens, grammar=None, **kwargs):
                warm_prompts.append(prompt)
                return "Mock Folder"

            with (
                patch.object(
                    db, "get_tfidf_stats", wraps=db.get_tfidf_stats
                ) as spy_warm_stats,
                patch.object(
                    db, "_get_tfidf_stats_selective", side_effect=spy_warm_selective
                ),
                patch.object(strategy, "_run_prompt", side_effect=capture_warm),
            ):
                assert strategy._get_cluster_keywords(target_docs) == "Mock Folder"

            assert spy_warm_stats.call_count == 0
            assert warm_calls == [(False, True)]
            assert not any(
                "SELECT filepath, term, tf FROM tfidf_doc_terms" in q for q in warm_sql
            )
            assert any("FROM documents" in q for q in warm_sql)
            assert warm_prompts == cold_prompts

            # 3. Edge case: warm cache rows exist, but doc_metadata is empty
            empty_meta_prompts: list[str] = []

            def capture_empty_meta(prompt, max_tokens, grammar=None, **kwargs):
                empty_meta_prompts.append(prompt)
                return "Fallback Folder"

            def selective_empty_meta(
                b_dir: str,
                *,
                include_doc_terms: bool = True,
                include_metadata: bool = True,
            ):
                n, top, doc_terms, _meta = orig_selective(
                    b_dir,
                    include_doc_terms=include_doc_terms,
                    include_metadata=include_metadata,
                )
                return n, top, doc_terms, {}

            with (
                patch.object(
                    db, "_get_tfidf_stats_selective", side_effect=selective_empty_meta
                ),
                patch.object(strategy, "_run_prompt", side_effect=capture_empty_meta),
            ):
                assert strategy._get_cluster_keywords(target_docs) == "Fallback Folder"
            assert len(empty_meta_prompts) == 1


def _build_multi_cluster_tfidf_fixture():
    """Create a deterministic multi-topic historical and candidate corpus that exercises routing and fallback."""
    topics = [
        ("Finance", "quarterly ledger invoice balance sheet revenue audit tax fiscal"),
        (
            "Physics",
            "quantum photonics laser optics spectroscopy wavelength diffraction",
        ),
        ("Recipes", "baking chocolate cake cookies frosting flour sugar oven"),
        ("Legal", "contract agreement clause indemnity liability arbitration counsel"),
    ]
    historical_docs = []
    for i in range(40):
        folder, words = topics[i % len(topics)]
        historical_docs.append(
            (
                f"hist/doc_{i}.txt",
                f"{words} historical archive record {i} note {i % 7}",
                folder,
            )
        )
    # Include an unsupported media file and a [STATUS: document to verify edge-case filtering parity
    historical_docs.append(("hist/photo.jpg", "quarterly ledger invoice", "Finance"))
    historical_docs.append(("hist/status.txt", "[STATUS: skipped file]", "Finance"))

    filenames = []
    documents = []
    for i in range(24):
        folder, words = topics[i % len(topics)]
        filenames.append(f"cand_{i}.txt")
        if i % 4 in (0, 2):
            # Strong overlap -> high-confidence routing or mid-confidence generative naming
            documents.append(f"{words} candidate summary {i}")
        else:
            # Partial overlap -> exercises generative fallback exemplar retrieval
            partial_words = " ".join(words.split()[:3])
            documents.append(f"{partial_words} novel draft memo topic{i % 4} item{i}")
    return historical_docs, filenames, documents


def test_generate_plan_caches_historical_tfidf_and_matches_modes():
    """Verify generate_plan builds historical TF-IDF models and SQLite stats at most once per plan and matches across modes."""
    historical_docs, filenames, documents = _build_multi_cluster_tfidf_fixture()

    with tempfile.TemporaryDirectory() as tmp_dir:
        with managed_sqlite_db(tmp_dir, "test_plan_cache.db") as (
            db,
            _db_path,
            db_worker,
        ):
            base_dir = "plan_cache_base"
            prefetched_examples = []
            for filepath, content, folder in historical_docs:
                db.upsert_document(base_dir, filepath, f"{filepath}_hash", content)
                db.set_user_verified_target_path(base_dir, filepath, folder)
                prefetched_examples.append(
                    {
                        "filepath": filepath,
                        "user_verified_target_path": folder,
                        "text": content,
                        "vector": None,
                    }
                )
            db_worker.q.join()

            def _make_strategy() -> GenerativeNamingStrategy:
                strat = GenerativeNamingStrategy(model_path="dummy_model.gguf")
                strat.run_in_subprocess = False
                strat._model_initialized = True
                strat.generator = np.ones(1)
                return strat

            orig_fit = TfidfVectorizer.fit_transform

            # 1. Pre-fetched corpus mode
            prefetched_strategy = _make_strategy()
            prefetched_routing_fits = 0
            prefetched_fallback_fits = 0

            def spy_prefetched_fit(self, raw_documents, y=None):
                nonlocal prefetched_routing_fits, prefetched_fallback_fits
                if len(raw_documents) >= 30:
                    if getattr(self, "sublinear_tf", False):
                        prefetched_fallback_fits += 1
                    else:
                        prefetched_routing_fits += 1
                return orig_fit(self, raw_documents, y=y)

            with (
                patch.object(TfidfVectorizer, "fit_transform", spy_prefetched_fit),
                patch.object(
                    prefetched_strategy,
                    "_run_prompt",
                    return_value="Generated Cluster",
                ),
            ):
                prefetched_plan, _ = prefetched_strategy.generate_plan(
                    filenames,
                    documents,
                    max_folders=4,
                    stop_words={"the", "and"},
                    max_depth=3,
                    pre_fetched_corpus={
                        "examples": prefetched_examples,
                        "model_metadata": None,
                    },
                )

            assert prefetched_routing_fits == 1
            assert prefetched_fallback_fits <= 1
            assert getattr(prefetched_strategy, "_historical_tfidf_cache", None) is None

            # 2. SQLite cold cache mode
            sqlite_strategy = _make_strategy()
            sqlite_strategy.set_db_context(db, base_dir)
            cold_routing_fits = 0
            cold_fallback_fits = 0

            def spy_cold_fit(self, raw_documents, y=None):
                nonlocal cold_routing_fits, cold_fallback_fits
                if len(raw_documents) >= 30:
                    if getattr(self, "sublinear_tf", False):
                        cold_fallback_fits += 1
                    else:
                        cold_routing_fits += 1
                return orig_fit(self, raw_documents, y=y)

            with (
                patch.object(TfidfVectorizer, "fit_transform", spy_cold_fit),
                patch.object(
                    sqlite_strategy,
                    "_run_prompt",
                    return_value="Generated Cluster",
                ),
                patch.object(
                    db,
                    "get_verified_historical_vectors",
                    wraps=db.get_verified_historical_vectors,
                ) as spy_verified_vecs,
                patch.object(
                    db, "get_all_documents", wraps=db.get_all_documents
                ) as spy_all_docs,
                patch.object(
                    db, "get_tfidf_stats", wraps=db.get_tfidf_stats
                ) as spy_tfidf_stats,
                patch.object(
                    db, "get_tfidf_matrix_cache", wraps=db.get_tfidf_matrix_cache
                ) as spy_matrix_cache,
            ):
                cold_sqlite_plan, _ = sqlite_strategy.generate_plan(
                    filenames,
                    documents,
                    max_folders=4,
                    stop_words={"the", "and"},
                    max_depth=3,
                )
            db_worker.q.join()

            assert spy_verified_vecs.call_count == 0
            assert spy_all_docs.call_count == 1
            assert spy_tfidf_stats.call_count <= 1
            assert spy_matrix_cache.call_count <= 1
            assert cold_routing_fits == 1
            assert cold_fallback_fits <= 1
            assert getattr(sqlite_strategy, "_historical_tfidf_cache", None) is None

            # 3. SQLite warm cache mode (matrix cache already populated by cold run)
            warm_routing_fits = 0

            def spy_warm_fit(self, raw_documents, y=None):
                nonlocal warm_routing_fits
                if len(raw_documents) >= 30 and not getattr(
                    self, "sublinear_tf", False
                ):
                    warm_routing_fits += 1
                return orig_fit(self, raw_documents, y=y)

            with (
                patch.object(TfidfVectorizer, "fit_transform", spy_warm_fit),
                patch.object(
                    sqlite_strategy,
                    "_run_prompt",
                    return_value="Generated Cluster",
                ),
                patch.object(
                    db,
                    "get_verified_historical_vectors",
                    wraps=db.get_verified_historical_vectors,
                ) as spy_warm_verified_vecs,
                patch.object(
                    db, "get_all_documents", wraps=db.get_all_documents
                ) as spy_warm_all_docs,
                patch.object(
                    db, "get_tfidf_stats", wraps=db.get_tfidf_stats
                ) as spy_warm_stats,
                patch.object(
                    db,
                    "_get_tfidf_stats_selective",
                    wraps=db._get_tfidf_stats_selective,
                ) as spy_warm_selective,
                patch.object(
                    db, "get_tfidf_matrix_cache", wraps=db.get_tfidf_matrix_cache
                ) as spy_warm_matrix_cache,
            ):
                warm_sqlite_plan, _ = sqlite_strategy.generate_plan(
                    filenames,
                    documents,
                    max_folders=4,
                    stop_words={"the", "and"},
                    max_depth=3,
                )

            assert spy_warm_verified_vecs.call_count == 0
            assert spy_warm_all_docs.call_count == 1
            assert spy_warm_stats.call_count == 0
            assert spy_warm_selective.call_count <= 1
            assert spy_warm_matrix_cache.call_count <= 1
            assert warm_routing_fits == 1
            assert getattr(sqlite_strategy, "_historical_tfidf_cache", None) is None

            # Cold SQLite, warm SQLite, and pre-fetched plans must be identical
            assert warm_sqlite_plan == cold_sqlite_plan
            assert cold_sqlite_plan == prefetched_plan


def test_historical_tfidf_cache_cleared_on_cancel_error_and_standalone_uncached():
    """Verify _historical_tfidf_cache is cleared on cancel/error and standalone direct calls remain uncached."""
    strategy = GenerativeNamingStrategy(model_path="dummy_model.gguf")
    strategy.run_in_subprocess = False
    strategy._model_initialized = True
    strategy.generator = np.ones(1)

    examples = [
        {
            "text": "quantum photonics laser optics research",
            "target_path": "Physics",
        },
        {
            "text": "baking chocolate cake sweet cookies",
            "target_path": "Recipes",
        },
    ]

    # 1. Standalone direct calls to _rank_tfidf_historical_examples remain uncached
    orig_fit = TfidfVectorizer.fit_transform
    direct_fits = 0

    def spy_direct_fit(self, raw_documents, y=None):
        nonlocal direct_fits
        direct_fits += 1
        return orig_fit(self, raw_documents, y=y)

    with patch.object(TfidfVectorizer, "fit_transform", spy_direct_fit):
        first = strategy._rank_tfidf_historical_examples(
            examples, ["quantum laser"], cache_key="standalone"
        )
        second = strategy._rank_tfidf_historical_examples(
            examples, ["chocolate cake"], cache_key="standalone"
        )

    assert direct_fits == 2
    assert first[0][0]["target_path"] == "Physics"
    assert second[0][0]["target_path"] == "Recipes"
    assert getattr(strategy, "_historical_tfidf_cache", None) is None

    # 2. Cache is cleared when generate_plan is cancelled
    call_count = 0

    def cancel_after_start() -> bool:
        nonlocal call_count
        call_count += 1
        return call_count >= 2

    plan, err = strategy.generate_plan(
        ["a.txt", "b.txt"],
        ["quantum laser", "chocolate cake"],
        max_folders=2,
        stop_words=set(),
        cancel_check=cancel_after_start,
        pre_fetched_corpus={
            "examples": [
                {
                    "filepath": "h1.txt",
                    "user_verified_target_path": "Physics",
                    "text": "quantum photonics laser",
                    "vector": None,
                }
            ],
            "model_metadata": None,
        },
    )
    assert plan == {}
    assert err == 0.0
    assert getattr(strategy, "_historical_tfidf_cache", None) is None

    # 3. Cache is cleared when _cluster_recursive raises an unexpected error
    with (
        patch.object(strategy, "_cluster_recursive", side_effect=RuntimeError("boom")),
        pytest.raises(RuntimeError, match="boom"),
    ):
        strategy.generate_plan(
            ["a.txt", "b.txt"],
            ["quantum laser", "chocolate cake"],
            max_folders=2,
            stop_words=set(),
        )
    assert getattr(strategy, "_historical_tfidf_cache", None) is None
