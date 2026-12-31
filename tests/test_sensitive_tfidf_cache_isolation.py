"""Regression tests for sensitive-free TF-IDF cache and similarity filtering."""

from __future__ import annotations

import math
import os
import time
from pathlib import Path

import pytest

from app.core.analyzer import IncrementalAnalyzer
from app.core.db import Database
from app.core.db_conn import clear_connection_cache, get_db_connection
from app.core.db_worker import DBWorker
from app.core.jev_classifier import JevClassificationResult, JevClassifierEngine


def _make_db(tmp_path: Path) -> tuple[Database, DBWorker, Path]:
    db_path = tmp_path / "sensitive_tfidf.db"
    worker = DBWorker()
    db = Database(db_path, worker)
    return db, worker, db_path


def _seed_doc(
    db: Database,
    worker: DBWorker,
    base_dir: str,
    rel_path: str,
    text: str,
    target_folder: str,
) -> None:
    db.upsert_document(base_dir, rel_path, f"hash_{rel_path}", text)
    db.set_user_verified_target_path(base_dir, rel_path, target_folder)
    worker.q.join()


def _upsert_jev_rating(
    jev: JevClassifierEngine,
    worker: DBWorker,
    abs_path: str,
    rating: str,
) -> None:
    stat_key = (abs_path.replace("\\", "/"), 1700000000.0, 128)
    result = JevClassificationResult(
        category="Financial" if rating in ("HIGH", "CRITICAL") else "General",
        sensitivity_rating=rating,
        sensitivity_score=0.9 if rating in ("HIGH", "CRITICAL") else 0.1,
        archival_priority=1 if rating in ("HIGH", "CRITICAL") else 3,
        archival_priority_score=0.9 if rating in ("HIGH", "CRITICAL") else 0.1,
        confidence=0.95,
        is_classified=True,
        metadata={"source": "regression_test"},
    )
    jev._save_to_db(stat_key, result)
    worker.q.join()


def test_tfidf_matrix_cache_excludes_sensitive_and_quarantined_and_rejects_legacy_rows(
    tmp_path: Path,
) -> None:
    """Sensitive/quarantined docs never enter tfidf_matrix_cache; legacy tainted rows are rejected."""
    db, worker, db_path = _make_db(tmp_path)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    base_dir = str(workspace)
    jev = JevClassifierEngine(db_path=str(db_path), worker=worker)

    try:
        _seed_doc(
            db,
            worker,
            base_dir,
            "ordinary_ops.txt",
            "quarterly logistics schedule warehouse inventory",
            "Operations",
        )
        _seed_doc(
            db,
            worker,
            base_dir,
            "exec_comp.txt",
            "executive compensation bonus equity package quarterly",
            "Executive_Compensation",
        )
        _seed_doc(
            db,
            worker,
            base_dir,
            "medical_record.txt",
            "patient diagnosis clinical laboratory quarterly",
            "Medical_Records",
        )
        _seed_doc(
            db,
            worker,
            base_dir,
            "quarantined_payroll.txt",
            "confidential payroll withholding ssn quarterly",
            "HR_Restricted",
        )

        _upsert_jev_rating(jev, worker, str(workspace / "exec_comp.txt"), "HIGH")
        _upsert_jev_rating(
            jev, worker, str(workspace / "medical_record.txt"), "CRITICAL"
        )
        db.stage_quarantine_record(
            job_id="job-q1",
            base_dir=base_dir,
            original_filepath=str(workspace / "quarantined_payroll.txt"),
            staged_filepath=str(workspace / ".quarantine" / "quarantined_payroll.txt"),
            file_hash="hash_quarantined_payroll.txt",
            policy_action="quarantine",
        )
        worker.q.join()

        db.update_tfidf_matrix_cache(base_dir)
        worker.q.join()

        conn = get_db_connection(str(db_path))
        with conn:
            table_rows = conn.execute(
                "SELECT filepath, term, weight FROM tfidf_matrix_cache WHERE base_dir = ?",
                (base_dir,),
            ).fetchall()

        assert table_rows
        assert {row[0] for row in table_rows} == {"ordinary_ops.txt"}
        # Single eligible document (N=1), each term appears once (tf=1, df=1) -> weight == 1.0
        for _fp, _term, weight in table_rows:
            assert weight == pytest.approx(1.0, abs=1e-6)

        # Explicitly requesting unfiltered statistics bypasses the sensitive-free cache.
        assert db.get_tfidf_matrix_cache(base_dir, exclude_sensitive=False) == []

        # Warm lookup is served from matrix_lru_cache in well under 5ms.
        t0 = time.perf_counter()
        warm_rows = db.get_tfidf_matrix_cache(base_dir)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        assert {row[0] for row in warm_rows} == {"ordinary_ops.txt"}
        assert elapsed_ms < 50.0  # Generous CI ceiling; LRU lookup is sub-ms

        # Simulate pre-upgrade / tainted rows in SQLite tfidf_matrix_cache.
        with conn:
            conn.execute(
                "INSERT OR REPLACE INTO tfidf_matrix_cache (base_dir, filepath, term, weight) VALUES (?, ?, ?, ?)",
                (base_dir, "exec_comp.txt", "executive", 1.693147),
            )
        db.matrix_lru_cache.invalidate(base_dir)

        assert db.get_tfidf_matrix_cache(base_dir) == []
        assert db.matrix_lru_cache.get(base_dir) is None
    finally:
        worker.stop()
        clear_connection_cache(only_current_and_inactive=False)


def test_get_tfidf_stats_selective_filtered_df_and_unskewed_weights(
    tmp_path: Path,
) -> None:
    """Filtered TF-IDF stats compute df <= N from excluded doc_terms without weight drift."""
    db, worker, db_path = _make_db(tmp_path)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    base_dir = str(workspace)
    jev = JevClassifierEngine(db_path=str(db_path), worker=worker)

    try:
        # Three documents share the terms "quarterly" and "summary".
        _seed_doc(
            db,
            worker,
            base_dir,
            "ordinary_summary.txt",
            "quarterly summary logistics operations",
            "Operations",
        )
        _seed_doc(
            db,
            worker,
            base_dir,
            "high_exec.txt",
            "quarterly summary executive compensation",
            "Executive_Compensation",
        )
        _seed_doc(
            db,
            worker,
            base_dir,
            "critical_med.txt",
            "quarterly summary patient medical",
            "Medical_Records",
        )

        _upsert_jev_rating(jev, worker, str(workspace / "high_exec.txt"), "HIGH")
        _upsert_jev_rating(jev, worker, str(workspace / "critical_med.txt"), "CRITICAL")

        # Unfiltered stats include all 3 docs (N=3, df=3 for shared terms).
        n_all, top_all, _terms_all, _meta_all = db._get_tfidf_stats_selective(
            base_dir,
            include_doc_terms=True,
            include_metadata=False,
            exclude_sensitive=False,
        )
        assert n_all == 3
        top_all_map = dict(top_all)
        assert top_all_map["quarterly"] == 3
        assert top_all_map["summary"] == 3

        # Filtered stats exclude sensitive docs: N=1 and every term has df <= N.
        n_filt, top_filt, terms_filt, _meta_filt = db._get_tfidf_stats_selective(
            base_dir,
            include_doc_terms=True,
            include_metadata=False,
            exclude_sensitive=True,
        )
        assert n_filt == 1
        assert top_filt
        assert {fp for fp, _t, _tf in terms_filt} == {"ordinary_summary.txt"}
        for term, df in top_filt:
            assert df <= n_filt, f"Term {term!r} has df={df} > N={n_filt}"
            idf = math.log((1 + n_filt) / (1 + df)) + 1.0
            assert idf == pytest.approx(1.0, abs=1e-6)
    finally:
        worker.stop()
        clear_connection_cache(only_current_and_inactive=False)


def test_generate_sorting_plan_does_not_route_ordinary_files_to_sensitive_or_quarantined_folders(
    tmp_path: Path,
) -> None:
    """Ordinary incoming files never auto-route to folders owned by sensitive or quarantined docs."""
    db, worker, db_path = _make_db(tmp_path)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    base_dir = str(workspace)
    jev = JevClassifierEngine(db_path=str(db_path), worker=worker)

    try:
        _seed_doc(
            db,
            worker,
            base_dir,
            "ordinary_ops.txt",
            "warehouse shipping manifest pallet tracking delivery schedule",
            "Operations",
        )
        _seed_doc(
            db,
            worker,
            base_dir,
            "exec_comp_2025.txt",
            "executive compensation bonus equity vesting board salary review",
            "Executive_Compensation",
        )
        _seed_doc(
            db,
            worker,
            base_dir,
            "patient_chart.txt",
            "patient clinical diagnosis prescription pathology hospital discharge",
            "Medical_Records",
        )
        _seed_doc(
            db,
            worker,
            base_dir,
            "staged_legal.txt",
            "privileged litigation settlement subpoena counsel deposition",
            "Restricted_Legal",
        )

        _upsert_jev_rating(jev, worker, str(workspace / "exec_comp_2025.txt"), "HIGH")
        _upsert_jev_rating(
            jev, worker, str(workspace / "patient_chart.txt"), "CRITICAL"
        )
        db.stage_quarantine_record(
            job_id="job-legal-1",
            base_dir=base_dir,
            original_filepath=str(workspace / "staged_legal.txt"),
            staged_filepath=str(workspace / ".quarantine" / "staged_legal.txt"),
            file_hash="hash_staged_legal.txt",
            policy_action="quarantine",
        )
        worker.q.join()

        # Build warm cache before generating plan (and verify cache is sensitive-free).
        db.update_tfidf_matrix_cache(base_dir)
        worker.q.join()
        assert {row[0] for row in db.get_tfidf_matrix_cache(base_dir)} == {
            "ordinary_ops.txt"
        }

        incoming_corpus = {
            "incoming_comp_note.txt": "executive compensation bonus equity vesting board salary review",
            "incoming_med_note.txt": "patient clinical diagnosis prescription pathology hospital discharge",
            "incoming_legal_note.txt": "privileged litigation settlement subpoena counsel deposition",
            "incoming_ops_note.txt": "warehouse shipping manifest pallet tracking delivery schedule",
        }

        analyzer = IncrementalAnalyzer(
            max_folders=4, stop_words={"the", "and"}, db=db, strategy_name=""
        )
        analyzer.partial_fit(base_dir, incoming_corpus)
        plan = analyzer.generate_sorting_plan(base_dir)

        restricted_folders = {
            "Executive_Compensation",
            "Medical_Records",
            "Restricted_Legal",
        }
        incoming_names = set(incoming_corpus.keys())
        for folder in restricted_folders:
            leaked = incoming_names.intersection(plan.get(folder, {}).keys())
            assert not leaked, (
                f"Incoming files leaked into restricted folder {folder!r}: {sorted(leaked)}"
            )

        assert "Operations" in plan
        assert "incoming_ops_note.txt" in plan["Operations"]
        assert plan["Operations"]["incoming_ops_note.txt"]["routed_by"] == "similarity"
    finally:
        worker.stop()
        clear_connection_cache(only_current_and_inactive=False)


def test_quarantine_stage_and_release_invalidates_caches_and_rejoins_similarity(
    tmp_path: Path,
) -> None:
    """Staging and releasing quarantine records immediately invalidate caches and allow rejoining."""
    db, worker, db_path = _make_db(tmp_path)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    base_dir = str(workspace)

    try:
        _seed_doc(
            db,
            worker,
            base_dir,
            "doc_alpha.txt",
            "warehouse logistics shipping manifest tracking",
            "Operations",
        )
        _seed_doc(
            db,
            worker,
            base_dir,
            "doc_beta.txt",
            "quarterly marketing campaign newsletter engagement",
            "Marketing",
        )

        # Populate SQLite + LRU caches.
        db.update_tfidf_matrix_cache(base_dir)
        worker.q.join()
        assert {row[0] for row in db.get_tfidf_matrix_cache(base_dir)} == {
            "doc_alpha.txt",
            "doc_beta.txt",
        }
        assert db.matrix_lru_cache.get(base_dir) is not None

        # Staging quarantine immediately clears both SQLite cache and LRU cache.
        db.stage_quarantine_record(
            job_id="job-beta-1",
            base_dir=base_dir,
            original_filepath=str(workspace / "doc_beta.txt"),
            staged_filepath=str(workspace / ".quarantine" / "doc_beta.txt"),
            file_hash="hash_doc_beta.txt",
            policy_action="quarantine",
        )
        worker.q.join()

        conn = get_db_connection(str(db_path))
        with conn:
            assert (
                conn.execute(
                    "SELECT COUNT(*) FROM tfidf_matrix_cache WHERE base_dir = ?",
                    (base_dir,),
                ).fetchone()[0]
                == 0
            )
            # tfidf_doc_terms remains intact so released files can rejoin without re-indexing.
            assert (
                conn.execute(
                    "SELECT COUNT(*) FROM tfidf_doc_terms WHERE base_dir = ? AND filepath = ?",
                    (base_dir, "doc_beta.txt"),
                ).fetchone()[0]
                > 0
            )
        assert db.matrix_lru_cache.get(base_dir) is None

        # Rebuild excludes quarantined doc_beta.txt.
        db.update_tfidf_matrix_cache(base_dir)
        worker.q.join()
        assert {row[0] for row in db.get_tfidf_matrix_cache(base_dir)} == {
            "doc_alpha.txt"
        }

        # Transition STAGED -> MANUAL_REVIEW_REQUIRED -> RELEASED clears both caches.
        db.update_quarantine_status("job-beta-1", "MANUAL_REVIEW_REQUIRED")
        worker.q.join()
        assert db.matrix_lru_cache.get(base_dir) is None

        db.update_tfidf_matrix_cache(base_dir)
        worker.q.join()
        assert db.matrix_lru_cache.get(base_dir) is not None

        db.update_quarantine_status("job-beta-1", "RELEASED", policy_action="release")
        worker.q.join()
        assert db.matrix_lru_cache.get(base_dir) is None
        with conn:
            assert (
                conn.execute(
                    "SELECT COUNT(*) FROM tfidf_matrix_cache WHERE base_dir = ?",
                    (base_dir,),
                ).fetchone()[0]
                == 0
            )

        # Next rebuild brings released doc_beta.txt back into cache and similarity matching.
        db.update_tfidf_matrix_cache(base_dir)
        worker.q.join()
        assert {row[0] for row in db.get_tfidf_matrix_cache(base_dir)} == {
            "doc_alpha.txt",
            "doc_beta.txt",
        }

        analyzer = IncrementalAnalyzer(
            max_folders=4, stop_words={"the", "and"}, db=db, strategy_name=""
        )
        analyzer.partial_fit(
            base_dir,
            {
                "new_campaign.txt": "quarterly marketing campaign newsletter engagement",
            },
        )
        plan = analyzer.generate_sorting_plan(base_dir)
        assert "Marketing" in plan
        assert "new_campaign.txt" in plan["Marketing"]
        assert plan["Marketing"]["new_campaign.txt"]["routed_by"] == "similarity"
    finally:
        worker.stop()
        clear_connection_cache(only_current_and_inactive=False)


def test_jev_classifier_save_to_db_invalidates_caches_on_enter_and_leave_sensitive(
    tmp_path: Path,
) -> None:
    """Upserting JEV rows entering or leaving _SENSITIVE_EXEMPLAR_RATINGS invalidates caches."""
    db, worker, db_path = _make_db(tmp_path)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    base_dir = str(workspace)
    jev = JevClassifierEngine(db_path=str(db_path), worker=worker)
    target_abs = os.path.abspath(str(workspace / "doc_gamma.txt")).replace("\\", "/")

    try:
        _seed_doc(
            db,
            worker,
            base_dir,
            "doc_alpha.txt",
            "warehouse logistics shipping manifest tracking",
            "Operations",
        )
        _seed_doc(
            db,
            worker,
            base_dir,
            "doc_gamma.txt",
            "budget forecast revenue ledger accounting",
            "Finance_General",
        )

        db.update_tfidf_matrix_cache(base_dir)
        worker.q.join()
        assert db.matrix_lru_cache.get(base_dir) is not None

        # Saving LOW -> LOW does not invalidate the warm cache.
        _upsert_jev_rating(jev, worker, target_abs, "LOW")
        assert db.matrix_lru_cache.get(base_dir) is not None

        # Entering _SENSITIVE_EXEMPLAR_RATINGS (LOW -> HIGH) immediately clears both caches.
        _upsert_jev_rating(jev, worker, target_abs, "HIGH")
        assert db.matrix_lru_cache.get(base_dir) is None
        conn = get_db_connection(str(db_path))
        with conn:
            assert (
                conn.execute(
                    "SELECT COUNT(*) FROM tfidf_matrix_cache WHERE base_dir = ?",
                    (base_dir,),
                ).fetchone()[0]
                == 0
            )

        # Rebuild excludes HIGH-sensitivity doc_gamma.txt while preserving tfidf_doc_terms.
        db.update_tfidf_matrix_cache(base_dir)
        worker.q.join()
        assert {row[0] for row in db.get_tfidf_matrix_cache(base_dir)} == {
            "doc_alpha.txt"
        }

        # Leaving _SENSITIVE_EXEMPLAR_RATINGS (HIGH -> LOW) immediately clears both caches.
        _upsert_jev_rating(jev, worker, target_abs, "LOW")
        assert db.matrix_lru_cache.get(base_dir) is None
        with conn:
            assert (
                conn.execute(
                    "SELECT COUNT(*) FROM tfidf_matrix_cache WHERE base_dir = ?",
                    (base_dir,),
                ).fetchone()[0]
                == 0
            )

        # Rebuild brings downgraded doc_gamma.txt back into cache and similarity matching.
        db.update_tfidf_matrix_cache(base_dir)
        worker.q.join()
        assert {row[0] for row in db.get_tfidf_matrix_cache(base_dir)} == {
            "doc_alpha.txt",
            "doc_gamma.txt",
        }

        analyzer = IncrementalAnalyzer(
            max_folders=4, stop_words={"the", "and"}, db=db, strategy_name=""
        )
        analyzer.partial_fit(
            base_dir,
            {
                "new_budget.txt": "budget forecast revenue ledger accounting",
            },
        )
        plan = analyzer.generate_sorting_plan(base_dir)
        assert "Finance_General" in plan
        assert "new_budget.txt" in plan["Finance_General"]
        assert plan["Finance_General"]["new_budget.txt"]["routed_by"] == "similarity"
    finally:
        worker.stop()
        clear_connection_cache(only_current_and_inactive=False)
