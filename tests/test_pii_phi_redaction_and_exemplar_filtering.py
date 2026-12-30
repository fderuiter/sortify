"""Unit tests for unified PII/PHI redaction and sensitive exemplar filtering."""

from __future__ import annotations

import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np
import pytest

from app.core import path_utils, quarantine_interceptor, text_utils
from app.core.analyzer import pre_fetch_historical_corpus
from app.core.analyzer_strategies import (
    GenerativeNamingStrategy,
    scrub_inference_prompt,
    scrub_prompt_text,
)
from app.core.db import Database
from app.core.db_conn import get_db_connection
from app.core.file_renamer import ContextExtractor
from app.core.model_registry import SharedModelRegistry
from app.core.path_utils import scrub_pii_from_filename
from app.core.quarantine_interceptor import scrub_pii_from_text
from tests.synthetic_secrets import make_stripe_key


@pytest.fixture(autouse=True)
def _bind_consented_settings():
    registry = SharedModelRegistry.get_instance()
    registry.bind_settings(SimpleNamespace(AI_CONSENT_GRANTED=True, MODEL_THREADS=2))
    yield
    registry.clear_cached_settings()


def _seed_exemplar_corpus(
    db: Database,
    base_dir: str,
    *,
    use_windows_slashes_in_records: bool = False,
) -> dict[str, str]:
    """Populate verified historical documents covering every quarantine and sensitivity state."""
    sep = "\\" if use_windows_slashes_in_records else "/"
    norm_base = base_dir.replace("\\", "/").rstrip("/")
    record_base = (
        norm_base.replace("/", "\\") if use_windows_slashes_in_records else norm_base
    )

    docs = {
        "safe_released_low": (
            "billing/invoice_released_low.txt",
            "quarterly billing invoice ledger payment summary alpha",
            "Billing Invoices",
            [0.9, 0.1, 0.0, 0.0],
        ),
        "safe_medium": (
            "billing/invoice_medium.txt",
            "quarterly billing invoice ledger payment summary beta",
            "Billing Invoices",
            [0.88, 0.12, 0.0, 0.0],
        ),
        "staged": (
            "clinical/staged_note.txt",
            "quarterly billing invoice ledger payment summary staged_secret_marker",
            "Quarantined Staged",
            [0.99, 0.01, 0.0, 0.0],
        ),
        "quarantined": (
            "clinical/quarantined_note.txt",
            "quarterly billing invoice ledger payment summary quarantined_secret_marker",
            "Quarantined Active",
            [0.99, 0.01, 0.0, 0.0],
        ),
        "manual_review": (
            "clinical/manual_review_note.txt",
            "quarterly billing invoice ledger payment summary manual_review_secret_marker",
            "Quarantined Manual",
            [0.99, 0.01, 0.0, 0.0],
        ),
        "high_jev": (
            "clinical/high_sensitivity.txt",
            "quarterly billing invoice ledger payment summary high_jev_secret_marker",
            "High Sensitivity Folder",
            [0.99, 0.01, 0.0, 0.0],
        ),
        "critical_jev": (
            "clinical/critical_sensitivity.txt",
            "quarterly billing invoice ledger payment summary critical_jev_secret_marker",
            "Critical Sensitivity Folder",
            [0.99, 0.01, 0.0, 0.0],
        ),
    }

    vectors_batch: list[tuple[str, list[float]]] = []
    for key, (fp, content, target_folder, vec) in docs.items():
        db.upsert_document(base_dir, fp, f"hash_{key}", content)
        db.set_user_verified_target_path(base_dir, fp, target_folder)
        vectors_batch.append((fp, vec))

    db.upsert_document_vectors(base_dir, vectors_batch, model_signature="test-sig")
    db.set_model_metadata("active_model_signature", "test-sig")
    db.set_model_metadata("active_model_dimensions", "4")
    db.set_model_metadata("active_model_version", "1")
    db.worker.q.join()

    now = time.time()
    conn = get_db_connection(db.db_path)
    with conn:
        # Quarantine records: RELEASED (eligible) + STAGED, QUARANTINED, MANUAL_REVIEW_REQUIRED (excluded)
        qr_rows = [
            ("job-released", docs["safe_released_low"][0], "RELEASED", False),
            ("job-staged", docs["staged"][0], "STAGED", False),
            ("job-quarantined", docs["quarantined"][0], "QUARANTINED", True),
            ("job-manual", docs["manual_review"][0], "MANUAL_REVIEW_REQUIRED", False),
        ]
        for job_id, rel_fp, status, use_abs in qr_rows:
            if use_abs:
                raw_fp = f"{record_base}{sep}{rel_fp.replace('/', sep)}"
            else:
                raw_fp = rel_fp.replace("/", sep)
            conn.execute(
                """
                INSERT INTO quarantine_records (
                    job_id, base_dir, original_filepath, staged_filepath,
                    file_hash, status, policy_action, audit_log, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, 'quarantine', '[]', ?, ?)
                """,
                (
                    job_id,
                    record_base,
                    raw_fp,
                    f"{record_base}{sep}.quarantine{sep}{job_id}",
                    f"hash_{job_id}",
                    status,
                    now,
                    now,
                ),
            )

        # JEV sensitivity records: LOW & MEDIUM (eligible), HIGH & CRITICAL (excluded)
        jev_rows = [
            (docs["safe_released_low"][0], "LOW", True),
            (docs["safe_medium"][0], "MEDIUM", False),
            (docs["high_jev"][0], "HIGH", True),
            (docs["critical_jev"][0], "CRITICAL", False),
        ]
        for rel_fp, rating, use_abs in jev_rows:
            if use_abs:
                raw_fp = f"{record_base}{sep}{rel_fp.replace('/', sep)}"
            else:
                raw_fp = rel_fp.replace("/", sep)
            conn.execute(
                """
                INSERT INTO jev_classification_cache (
                    file_path, mtime, size, category, sensitivity_rating,
                    sensitivity_score, archival_priority, archival_priority_score,
                    confidence, is_classified, metadata, updated_at
                ) VALUES (?, ?, ?, 'Clinical', ?, 0.9, 1, 0.9, 0.95, 1, '{}', ?)
                """,
                (raw_fp, now, 128, rating, now),
            )

    return {key: val[0] for key, val in docs.items()}


def test_shared_pii_phi_patterns_are_reused_across_modules():
    """Verify quarantine_interceptor and path_utils import shared patterns from text_utils."""
    assert quarantine_interceptor.SSN_PATTERN is text_utils.SSN_PATTERN
    assert quarantine_interceptor.CREDIT_CARD_PATTERN is text_utils.CREDIT_CARD_PATTERN
    assert quarantine_interceptor.PHONE_PATTERN is text_utils.PHONE_PATTERN
    assert quarantine_interceptor.EMAIL_PATTERN is text_utils.EMAIL_PATTERN
    assert (
        quarantine_interceptor.CLINICAL_PII_PATTERN is text_utils.CLINICAL_PII_PATTERN
    )
    assert (
        quarantine_interceptor.INLINE_SECRET_ASSIGNMENT_PATTERN
        is text_utils.INLINE_SECRET_ASSIGNMENT_PATTERN
    )
    assert quarantine_interceptor.MEDICAL_ID_PATTERN is text_utils.MEDICAL_ID_PATTERN
    assert (
        quarantine_interceptor.PATIENT_SUBJECT_ID_PATTERN
        is text_utils.PATIENT_SUBJECT_ID_PATTERN
    )

    assert path_utils.PII_FILENAME_PATTERNS is text_utils.PII_FILENAME_PATTERNS
    assert path_utils._PII_CANDIDATE_RE is text_utils._PII_CANDIDATE_RE

    sample_tokens = [
        "123-45-6789",
        "alice.smith@clinic.org",
        "555-867-5309",
        "MRN-998877",
        "PATIENT_ID: P4455",
        "SUBJECT_ID 7788",
        "MED_REC 33221",
        "HCID-112233",
        "Confidential Medical Report",
        "Subject 4092",
        "Diagnosis: Type 2 Diabetes Mellitus.",
    ]
    for token in sample_tokens:
        assert token not in scrub_pii_from_text(f"Note {token} summary")
        assert token not in scrub_pii_from_filename(f"Report {token} summary.pdf")
        assert token not in scrub_inference_prompt(
            f"Documents: {token} summary\nFolder Name:"
        )


def test_scrub_inference_prompt_redacts_pii_phi_and_preserves_structure():
    """Verify scrub_inference_prompt redacts all PII/PHI/secrets with typed placeholders while preserving prompt structure."""
    home_fwd = str(Path.home()).replace("\\", "/")
    synthetic_stripe_key = make_stripe_key("abcdef1234567890abcdef12")
    prompt = (
        "Here are some historical examples of documents and their corresponding user-corrected folder names:\n\n"
        "Example 1:\n"
        "Document: Clinic billing invoice for outpatient cardiology visit\n"
        "Folder Name: Clinic Invoices\n\n"
        "Now, generate a short, descriptive natural language folder name (1 to 4 words) "
        "for a folder containing these documents. Do not use hyphens. Return only the name.\n"
        f"Documents: Source {home_fwd}/clinic/summary.txt | "
        "SSN 123-45-6789 | Email jane.doe@hospital.org | Phone (555) 234-5678 | "
        "MRN-998877 | Confidential Medical Report for Subject 4092 | "
        f"api_key={synthetic_stripe_key} | "
        "Annual cardiology billing ledger and insurance receipts | "
        "Diagnosis: Type 2 Diabetes Mellitus.\n"
        "Folder Name:"
    )

    scrubbed = scrub_inference_prompt(prompt)

    # Prompt structure and non-sensitive topic words remain intact
    assert "Documents:" in scrubbed
    assert "Document:" in scrubbed
    assert "Folder Name:" in scrubbed
    assert "Annual cardiology billing ledger and insurance receipts" in scrubbed
    assert "Clinic billing invoice for outpatient cardiology visit" in scrubbed
    assert "[REDACTED_DOCUMENT_TEXT" not in scrubbed
    assert "[REDACTED_HISTORICAL_SNIPPET" not in scrubbed

    # Sensitive values are removed and replaced with typed placeholders
    for leaked in (
        home_fwd,
        "123-45-6789",
        "jane.doe@hospital.org",
        "(555) 234-5678",
        "MRN-998877",
        "Confidential Medical Report",
        "Subject 4092",
        "Diagnosis: Type 2 Diabetes Mellitus.",
        synthetic_stripe_key,
    ):
        assert leaked not in scrubbed

    assert "<USER_HOME>" in scrubbed
    assert "[REDACTED_SSN]" in scrubbed
    assert "[REDACTED_EMAIL]" in scrubbed
    assert "[REDACTED_PHONE]" in scrubbed
    assert "[REDACTED_PHI]" in scrubbed
    assert "[REDACTED_SECRET]" in scrubbed

    # Debug dump scrubber still performs structural block redaction
    dump_scrubbed = scrub_prompt_text(prompt)
    assert "[REDACTED_DOCUMENT_TEXT:" in dump_scrubbed
    assert "[REDACTED_HISTORICAL_SNIPPET:" in dump_scrubbed


def test_file_renamer_redacts_pii_phi_before_tfidf_and_embeddings():
    """Verify FileRenamerEngine/ContextExtractor never leaks PII/PHI or placeholders into keywords or embeddings."""
    sensitive_doc = (
        "Annual quarterly invoice statement for laboratory equipment procurement. "
        "Contact jane.doe@hospital.org or 555-234-5678. SSN 123-45-6789. "
        "MRN-998877 PATIENT_ID 554433 Confidential Medical Report Subject 4092 "
        "Diagnosis: Type 2 Diabetes Mellitus."
    )

    tfidf_keywords = ContextExtractor.extract_keywords_tfidf(
        sensitive_doc, max_keywords=10
    )
    assert tfidf_keywords
    forbidden_tokens = {
        "jane",
        "doe",
        "hospital",
        "org",
        "mrn",
        "confidential",
        "medical",
        "subject",
        "diagnosis",
        "diabetes",
        "mellitus",
        "redacted",
        "email",
        "phone",
        "phi",
    }
    assert not (set(tfidf_keywords) & forbidden_tokens)
    assert any(
        topic in tfidf_keywords
        for topic in ("invoice", "statement", "laboratory", "equipment", "procurement")
    )

    embedded_inputs: list[str] = []

    class _SpyEmbeddingManager:
        is_degraded = False

        def generate_embedding(self, text: str) -> list[float]:
            embedded_inputs.append(text)
            # Deterministic non-zero unit vector
            return [1.0, 0.5, 0.25, 0.1]

    semantic_terms = ContextExtractor.extract_keyphrases_semantic(
        sensitive_doc,
        _SpyEmbeddingManager(),
        max_keywords=5,
    )
    assert semantic_terms is not None
    assert semantic_terms
    assert embedded_inputs

    # Raw PII/PHI must never be sent to embedding_manager.generate_embedding
    for embedded in embedded_inputs:
        for leaked in (
            "jane.doe@hospital.org",
            "555-234-5678",
            "123-45-6789",
            "MRN-998877",
            "PATIENT_ID 554433",
            "Confidential Medical Report",
            "Subject 4092",
            "Diagnosis: Type 2 Diabetes Mellitus.",
            "REDACTED",
        ):
            assert leaked not in embedded

    semantic_words = {word for phrase in semantic_terms for word in phrase.split()}
    assert not (semantic_words & forbidden_tokens)


@pytest.mark.parametrize(
    ("base_dir", "use_windows_slashes"),
    [
        ("/tmp/sortify_posix_ws", False),
        ("C:\\Users\\tester\\sortify_win_ws", True),
    ],
)
def test_db_exemplar_exclusion_handles_posix_and_windows_paths(
    session_db: Database,
    base_dir: str,
    use_windows_slashes: bool,
):
    """Verify opt-in exclude_sensitive filters quarantined and HIGH/CRITICAL docs across POSIX and Windows paths."""
    fps = _seed_exemplar_corpus(
        session_db, base_dir, use_windows_slashes_in_records=use_windows_slashes
    )
    eligible_fps = {fps["safe_released_low"], fps["safe_medium"]}
    excluded_fps = {
        fps["staged"],
        fps["quarantined"],
        fps["manual_review"],
        fps["high_jev"],
        fps["critical_jev"],
    }

    # Populate in-memory document cache to verify exclude_sensitive=True cannot be bypassed by cache
    all_default = session_db.get_all_documents(base_dir)
    assert {row[0] for row in all_default} == eligible_fps | excluded_fps

    # 1. get_all_documents
    all_filtered = session_db.get_all_documents(
        base_dir, verified_only=True, exclude_sensitive=True
    )
    assert {row[0] for row in all_filtered} == eligible_fps

    # 2. get_all_document_metadata
    meta_default = session_db.get_all_document_metadata(base_dir, verified_only=True)
    assert {row[0] for row in meta_default} == eligible_fps | excluded_fps
    meta_filtered = session_db.get_all_document_metadata(
        base_dir, verified_only=True, exclude_sensitive=True
    )
    assert {row[0] for row in meta_filtered} == eligible_fps

    # 3. get_document
    for fp in excluded_fps:
        assert session_db.get_document(base_dir, fp) is not None
        assert session_db.get_document(base_dir, fp, exclude_sensitive=True) is None
    for fp in eligible_fps:
        assert session_db.get_document(base_dir, fp, exclude_sensitive=True) is not None

    # 4. get_documents_by_filepaths
    all_fps_list = list(eligible_fps | excluded_fps)
    by_fp_default = session_db.get_documents_by_filepaths(base_dir, all_fps_list)
    assert {row[0] for row in by_fp_default} == eligible_fps | excluded_fps
    by_fp_filtered = session_db.get_documents_by_filepaths(
        base_dir, all_fps_list, exclude_sensitive=True
    )
    assert {row[0] for row in by_fp_filtered} == eligible_fps

    # 5. get_verified_historical_vectors
    vecs_default = session_db.get_verified_historical_vectors(base_dir)
    assert {row[0] for row in vecs_default} == eligible_fps | excluded_fps
    vecs_filtered = session_db.get_verified_historical_vectors(
        base_dir, exclude_sensitive=True
    )
    assert {row[0] for row in vecs_filtered} == eligible_fps

    # 6. _get_tfidf_stats_selective / get_tfidf_stats
    n_def, _top_def, terms_def, meta_tfidf_def = session_db._get_tfidf_stats_selective(
        base_dir, include_doc_terms=True, include_metadata=True
    )
    assert n_def == len(eligible_fps | excluded_fps)
    assert set(meta_tfidf_def.keys()) == eligible_fps | excluded_fps
    assert {row[0] for row in terms_def} == eligible_fps | excluded_fps

    n_filt, _top_filt, terms_filt, meta_tfidf_filt = (
        session_db._get_tfidf_stats_selective(
            base_dir,
            include_doc_terms=True,
            include_metadata=True,
            exclude_sensitive=True,
        )
    )
    assert n_filt == len(eligible_fps)
    assert set(meta_tfidf_filt.keys()) == eligible_fps
    assert {row[0] for row in terms_filt} == eligible_fps


def _assert_prompt_excludes_sensitive_and_keeps_eligible(
    captured_prompts: list[str],
) -> None:
    assert len(captured_prompts) == 1
    prompt = captured_prompts[0]
    assert "Example 1:" in prompt
    assert "Billing Invoices" in prompt
    for secret_marker in (
        "staged_secret_marker",
        "quarantined_secret_marker",
        "manual_review_secret_marker",
        "high_jev_secret_marker",
        "critical_jev_secret_marker",
        "Quarantined Staged",
        "Quarantined Active",
        "Quarantined Manual",
        "High Sensitivity Folder",
        "Critical Sensitivity Folder",
    ):
        assert secret_marker not in prompt


def test_generative_naming_excludes_sensitive_exemplars_across_all_paths(
    session_db: Database,
):
    """End-to-end verification across semantic, incremental SQLite TF-IDF, pre-fetched, and fallback paths."""
    base_dir = "/tmp/sortify_e2e_exemplars"
    _seed_exemplar_corpus(session_db, base_dir, use_windows_slashes_in_records=False)

    # Similarity intentionally falls between 0.3 and 0.85 so routing proceeds to prompt generation.
    target_docs = [
        "quarterly billing invoice ledger payment summary gamma unique_topic_a unique_topic_b unique_topic_c"
    ]

    class _FakeEmbeddingManager:
        def get_embedding(self, _text: str) -> list[float]:
            # Cosine similarity with [0.9, 0.1, 0.0, 0.0] is ~0.70 (between 0.3 and 0.85)
            return [0.7, 0.0, 0.7141428, 0.0]

        def validate_vector_dimension(self, vec: list[float]) -> bool:
            return len(vec) == 4

    # 1. Semantic DB path
    semantic_prompts: list[str] = []
    strategy_sem = GenerativeNamingStrategy()
    strategy_sem.set_db_context(session_db, base_dir)
    strategy_sem._model_initialized = True
    strategy_sem.generator = np.ones(1)

    with (
        patch.object(
            strategy_sem, "_resolve_embedding_model_path", return_value="/fake/embed"
        ),
        patch.object(
            strategy_sem,
            "_create_ready_embedding_manager",
            return_value=_FakeEmbeddingManager(),
        ),
        patch.object(
            strategy_sem,
            "_run_prompt",
            side_effect=lambda p, *_a, **_kw: (
                semantic_prompts.append(p),
                "Billing Folder",
            )[1],
        ),
    ):
        strategy_sem._get_cluster_keywords(target_docs)
    _assert_prompt_excludes_sensitive_and_keeps_eligible(semantic_prompts)

    # 2. Incremental SQLite TF-IDF path (no semantic model)
    tfidf_prompts: list[str] = []
    strategy_tfidf = GenerativeNamingStrategy()
    strategy_tfidf.set_db_context(session_db, base_dir)
    strategy_tfidf._model_initialized = True
    strategy_tfidf.generator = np.ones(1)

    with (
        patch.object(
            strategy_tfidf, "_resolve_embedding_model_path", return_value=None
        ),
        patch.object(
            strategy_tfidf,
            "_run_prompt",
            side_effect=lambda p, *_a, **_kw: (
                tfidf_prompts.append(p),
                "Billing Folder",
            )[1],
        ),
    ):
        strategy_tfidf._get_cluster_keywords(target_docs)
    _assert_prompt_excludes_sensitive_and_keeps_eligible(tfidf_prompts)

    # 3. Traditional fallback path (incremental SQLite index disabled -> db.get_all_documents)
    fallback_prompts: list[str] = []
    strategy_fb = GenerativeNamingStrategy()
    strategy_fb.set_db_context(session_db, base_dir)
    strategy_fb._model_initialized = True
    strategy_fb.generator = np.ones(1)

    with (
        patch.object(strategy_fb, "_resolve_embedding_model_path", return_value=None),
        patch.object(
            strategy_fb, "_get_or_build_sqlite_tfidf_index", return_value=None
        ),
        patch.object(
            strategy_fb,
            "_run_prompt",
            side_effect=lambda p, *_a, **_kw: (
                fallback_prompts.append(p),
                "Billing Folder",
            )[1],
        ),
    ):
        strategy_fb._get_cluster_keywords(target_docs)
    _assert_prompt_excludes_sensitive_and_keeps_eligible(fallback_prompts)

    # 4. Pre-fetched corpus path (both semantic and TF-IDF assembly via pre_fetch_historical_corpus)
    prefetched_semantic = pre_fetch_historical_corpus(
        session_db,
        base_dir,
        target_docs,
        pre_fetched_vectors=[[0.7, 0.0, 0.7141428, 0.0]],
    )
    prefetched_fps_sem = {ex["filepath"] for ex in prefetched_semantic["examples"]}
    assert prefetched_fps_sem == {
        "billing/invoice_released_low.txt",
        "billing/invoice_medium.txt",
    }

    prefetched_tfidf = pre_fetch_historical_corpus(
        session_db, base_dir, target_docs, pre_fetched_vectors=None
    )
    prefetched_fps_tfidf = {ex["filepath"] for ex in prefetched_tfidf["examples"]}
    assert prefetched_fps_tfidf == {
        "billing/invoice_released_low.txt",
        "billing/invoice_medium.txt",
    }

    prefetch_prompts: list[str] = []
    strategy_pf = GenerativeNamingStrategy()
    strategy_pf.pre_fetched_corpus = prefetched_tfidf
    strategy_pf._model_initialized = True
    strategy_pf.generator = np.ones(1)

    with (
        patch.object(strategy_pf, "_resolve_embedding_model_path", return_value=None),
        patch.object(
            strategy_pf,
            "_run_prompt",
            side_effect=lambda p, *_a, **_kw: (
                prefetch_prompts.append(p),
                "Billing Folder",
            )[1],
        ),
    ):
        strategy_pf._get_cluster_keywords(target_docs)
    _assert_prompt_excludes_sensitive_and_keeps_eligible(prefetch_prompts)


def test_exemplar_exclusion_explain_query_plan_has_no_correlated_subqueries(
    session_db: Database,
):
    """Verify EXPLAIN QUERY PLAN contains zero CORRELATED SCALAR SUBQUERY nodes."""
    base_dir = "/tmp/sortify_eqp_ws"
    fps = _seed_exemplar_corpus(
        session_db, base_dir, use_windows_slashes_in_records=False
    )

    # Ensure cold document cache so metadata/document SQL queries execute
    session_db.invalidate_cache()

    captured_plans: list[tuple[str, list[str]]] = []
    real_get_db_connection = get_db_connection

    class _ExplainProxyConnection:
        def __init__(self, inner):
            self._inner = inner

        def __enter__(self):
            self._inner.__enter__()
            return self

        def __exit__(self, exc_type, exc_val, exc_tb):
            return self._inner.__exit__(exc_type, exc_val, exc_tb)

        def execute(self, sql, params=()):
            stripped = sql.lstrip()
            if stripped.upper().startswith("SELECT"):
                plan_rows = self._inner.execute(
                    f"EXPLAIN QUERY PLAN {sql}", params
                ).fetchall()
                details = [str(row[-1]) for row in plan_rows]
                captured_plans.append((stripped, details))
            return self._inner.execute(sql, params)

        def executemany(self, sql, seq_of_params):
            return self._inner.executemany(sql, seq_of_params)

        def __getattr__(self, name):
            return getattr(self._inner, name)

    with patch(
        "app.core.db.get_db_connection",
        side_effect=lambda path: _ExplainProxyConnection(real_get_db_connection(path)),
    ):
        session_db.get_tfidf_stats(base_dir, exclude_sensitive=True)
        session_db.get_all_document_metadata(
            base_dir, verified_only=True, exclude_sensitive=True
        )
        session_db.get_verified_historical_vectors(base_dir, exclude_sensitive=True)
        session_db.get_documents_by_filepaths(
            base_dir, list(fps.values()), exclude_sensitive=True
        )
        session_db.get_document(
            base_dir, fps["safe_released_low"], exclude_sensitive=True
        )
        session_db.get_all_documents(
            base_dir, verified_only=True, exclude_sensitive=True
        )

    assert captured_plans, (
        "Expected SELECT queries to be captured for EXPLAIN QUERY PLAN"
    )
    assert any("tfidf_doc_terms" in sql for sql, _ in captured_plans)
    assert any("document_vectors" in sql for sql, _ in captured_plans)
    assert any("FROM documents" in sql for sql, _ in captured_plans)

    for sql, details in captured_plans:
        for line in details:
            assert "CORRELATED SCALAR SUBQUERY" not in line.upper(), (
                f"Correlated scalar subquery detected in query:\n{sql}\nPlan: {details}"
            )


def test_exemplar_exclusion_reflects_direct_sql_mutations_with_warm_cache(
    session_db: Database,
):
    """Direct SQL mutations to quarantine_records and jev_classification_cache take effect immediately with warm cache."""
    base_dir = "/tmp/sortify_warm_cache_mutations"
    fps = _seed_exemplar_corpus(
        session_db, base_dir, use_windows_slashes_in_records=False
    )

    # Warm _cached_documents
    all_docs = session_db.get_all_documents(base_dir)
    assert len(all_docs) == len(fps)
    assert session_db._cached_base_dir == base_dir
    assert session_db._cached_documents is not None

    eligible_before = {fps["safe_released_low"], fps["safe_medium"]}
    assert {
        r[0]
        for r in session_db.get_all_document_metadata(
            base_dir, verified_only=True, exclude_sensitive=True
        )
    } == eligible_before

    # Verify warm single-root get_all_document_metadata serves from _cached_documents without scanning documents table
    real_get_db_connection = get_db_connection
    executed_sql: list[str] = []

    class _SqlSpyConnection:
        def __init__(self, inner):
            self._inner = inner

        def __enter__(self):
            self._inner.__enter__()
            return self

        def __exit__(self, exc_type, exc_val, exc_tb):
            return self._inner.__exit__(exc_type, exc_val, exc_tb)

        def execute(self, sql, params=()):
            executed_sql.append(sql)
            return self._inner.execute(sql, params)

        def __getattr__(self, name):
            return getattr(self._inner, name)

    with patch(
        "app.core.db.get_db_connection",
        side_effect=lambda path: _SqlSpyConnection(real_get_db_connection(path)),
    ):
        warm_meta = session_db.get_all_document_metadata(
            base_dir, verified_only=True, exclude_sensitive=True
        )
    assert {r[0] for r in warm_meta} == eligible_before
    assert not any("FROM documents" in sql for sql in executed_sql)

    # Direct SQL mutations WITHOUT calling session_db.invalidate_cache():
    # 1. Quarantine safe_released_low
    # 2. Escalate safe_medium to lowercase 'critical' (verifying case-insensitive matching)
    now = time.time()
    conn = get_db_connection(session_db.db_path)
    with conn:
        conn.execute(
            """
            INSERT INTO quarantine_records (
                job_id, base_dir, original_filepath, staged_filepath,
                file_hash, status, policy_action, audit_log, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, 'QUARANTINED', 'quarantine', '[]', ?, ?)
            """,
            (
                "job-direct-quarantine",
                base_dir,
                fps["safe_released_low"],
                f"{base_dir}/.quarantine/job-direct-quarantine",
                "hash_direct",
                now,
                now,
            ),
        )
        conn.execute(
            "UPDATE jev_classification_cache SET sensitivity_rating = 'critical' WHERE file_path = ?",
            (fps["safe_medium"],),
        )

    # Cache is still warm, yet all six read methods immediately exclude both mutated docs
    assert session_db._cached_documents is not None
    assert (
        session_db.get_document(
            base_dir, fps["safe_released_low"], exclude_sensitive=True
        )
        is None
    )
    assert (
        session_db.get_document(base_dir, fps["safe_medium"], exclude_sensitive=True)
        is None
    )
    assert (
        session_db.get_all_document_metadata(
            base_dir, verified_only=True, exclude_sensitive=True
        )
        == []
    )
    assert (
        session_db.get_all_documents(
            base_dir, verified_only=True, exclude_sensitive=True
        )
        == []
    )
    assert (
        session_db.get_documents_by_filepaths(
            base_dir, list(fps.values()), exclude_sensitive=True
        )
        == []
    )
    assert (
        session_db.get_verified_historical_vectors(base_dir, exclude_sensitive=True)
        == []
    )
    n_filt, top_filt, terms_filt, meta_filt = session_db.get_tfidf_stats(
        base_dir, exclude_sensitive=True
    )
    assert n_filt == 0
    assert top_filt == []
    assert terms_filt == []
    assert meta_filt == {}

    # Release safe_released_low via direct SQL and verify immediate re-inclusion while cache stays warm
    with conn:
        conn.execute(
            "UPDATE quarantine_records SET status = 'RELEASED' WHERE job_id = 'job-direct-quarantine'"
        )
    assert (
        session_db.get_document(
            base_dir, fps["safe_released_low"], exclude_sensitive=True
        )
        is not None
    )
    assert {
        r[0]
        for r in session_db.get_all_document_metadata(
            base_dir, verified_only=True, exclude_sensitive=True
        )
    } == {fps["safe_released_low"]}
    assert {
        r[0]
        for r in session_db.get_all_documents(
            base_dir, verified_only=True, exclude_sensitive=True
        )
    } == {fps["safe_released_low"]}


def test_exemplar_exclusion_handles_over_1000_excluded_filepaths(
    session_db: Database,
):
    """Verify workspaces with >1,000 excluded filepaths succeed without SQLite parameter-limit errors."""
    base_dir = "/tmp/sortify_many_exclusions"
    eligible_fps = {"docs/eligible_0.txt", "docs/eligible_1.txt", "docs/eligible_2.txt"}
    excluded_doc_fp = "docs/excluded_0.txt"

    vectors_batch: list[tuple[str, list[float]]] = []
    for i, fp in enumerate(sorted(eligible_fps)):
        session_db.upsert_document(
            base_dir, fp, f"hash_el_{i}", f"annual budget invoice summary token_{i}"
        )
        session_db.set_user_verified_target_path(base_dir, fp, "Finance")
        vectors_batch.append((fp, [0.9, 0.1, 0.0, 0.0]))

    session_db.upsert_document(
        base_dir, excluded_doc_fp, "hash_ex_0", "annual budget secret_marker"
    )
    session_db.set_user_verified_target_path(base_dir, excluded_doc_fp, "Restricted")
    vectors_batch.append((excluded_doc_fp, [0.95, 0.05, 0.0, 0.0]))

    session_db.upsert_document_vectors(base_dir, vectors_batch, model_signature="sig")
    session_db.worker.q.join()

    now = time.time()
    conn = get_db_connection(session_db.db_path)
    with conn:
        qr_batch = [
            (
                f"job-bulk-{i}",
                base_dir,
                f"docs/excluded_{i}.txt",
                f"{base_dir}/.quarantine/job-bulk-{i}",
                f"h_{i}",
                "QUARANTINED",
                now,
                now,
            )
            for i in range(600)
        ]
        conn.executemany(
            """
            INSERT INTO quarantine_records (
                job_id, base_dir, original_filepath, staged_filepath,
                file_hash, status, policy_action, audit_log, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, 'quarantine', '[]', ?, ?)
            """,
            qr_batch,
        )
        jev_batch = [
            (f"{base_dir}/docs/sensitive_{i}.txt", now, 64, "HIGH", now)
            for i in range(600)
        ]
        conn.executemany(
            """
            INSERT INTO jev_classification_cache (
                file_path, mtime, size, category, sensitivity_rating,
                sensitivity_score, archival_priority, archival_priority_score,
                confidence, is_classified, metadata, updated_at
            ) VALUES (?, ?, ?, 'Clinical', ?, 0.9, 1, 0.9, 0.95, 1, '{}', ?)
            """,
            jev_batch,
        )

    assert len(session_db.get_excluded_exemplar_filepaths(base_dir)) > 1000

    n_filt, _top, terms_filt, meta_filt = session_db.get_tfidf_stats(
        base_dir, exclude_sensitive=True
    )
    assert n_filt == len(eligible_fps)
    assert set(meta_filt.keys()) == eligible_fps
    assert {row[0] for row in terms_filt} == eligible_fps

    assert {
        r[0]
        for r in session_db.get_all_document_metadata(
            base_dir, verified_only=True, exclude_sensitive=True
        )
    } == eligible_fps
    assert {
        r[0]
        for r in session_db.get_all_documents(
            base_dir, verified_only=True, exclude_sensitive=True
        )
    } == eligible_fps
    assert {
        r[0]
        for r in session_db.get_documents_by_filepaths(
            base_dir, list(eligible_fps | {excluded_doc_fp}), exclude_sensitive=True
        )
    } == eligible_fps
    assert {
        r[0]
        for r in session_db.get_verified_historical_vectors(
            base_dir, exclude_sensitive=True
        )
    } == eligible_fps
    assert (
        session_db.get_document(base_dir, excluded_doc_fp, exclude_sensitive=True)
        is None
    )


def test_exemplar_exclusion_multi_root_applies_per_root(session_db: Database):
    """Multi-root source_dirs queries materialize and apply exclusions independently per doc_base root."""
    root_a = "/tmp/sortify_multi_a"
    root_b = "/tmp/sortify_multi_b"
    shared_fp = "shared/report.txt"

    for root, suffix in ((root_a, "a"), (root_b, "b")):
        session_db.upsert_document(root, shared_fp, f"h_{suffix}", f"report {suffix}")
        session_db.set_user_verified_target_path(root, shared_fp, f"Folder_{suffix}")
    session_db.worker.q.join()

    now = time.time()
    conn = get_db_connection(session_db.db_path)
    with conn:
        conn.execute(
            """
            INSERT INTO quarantine_records (
                job_id, base_dir, original_filepath, staged_filepath,
                file_hash, status, policy_action, audit_log, created_at, updated_at
            ) VALUES ('job-root-a', ?, ?, ?, 'h_a', 'QUARANTINED', 'quarantine', '[]', ?, ?)
            """,
            (root_a, shared_fp, f"{root_a}/.quarantine/job-root-a", now, now),
        )

    meta = session_db.get_all_document_metadata(
        root_a, source_dirs=[root_a, root_b], verified_only=True, exclude_sensitive=True
    )
    assert {r[0] for r in meta} == {f"{root_b}::{shared_fp}"}

    docs = session_db.get_all_documents(
        root_a, source_dirs=[root_a, root_b], verified_only=True, exclude_sensitive=True
    )
    assert {r[0] for r in docs} == {f"{root_b}::{shared_fp}"}
