"""Unit and integration tests for persistent review queue, analyzer metadata, pipeline hold-in-place, and daemon behavior."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

from app.config import AppSettings
from app.core.analyzer_strategies import GenerativeNamingStrategy
from app.core.daemon import run_all_watch_directories
from app.core.db import Database
from app.core.db_worker import DBWorker
from app.core.pipeline import (
    SortPipeline,
    approve_review_queue_item,
    compute_review_file_hash,
    dismiss_review_queue_item,
    extract_ambiguous_items,
)
from app.core.services import acquire_services
from app.core.session import AppSession


def _make_db(tmp_path: Path) -> tuple[Database, DBWorker]:
    db_path = tmp_path / "sortify.db"
    worker = DBWorker()
    db = Database(db_path, worker)
    return db, worker


def test_review_queue_db_migration_dedup_and_quarantine_separation(tmp_path: Path):
    """Migration 11 creates review_queue, deduplicates unchanged pending/dismissed items, and stays separate from quarantine."""
    db, worker = _make_db(tmp_path)
    try:
        assert db.CURRENT_VERSION >= 11
        ws = str(tmp_path / "workspace")

        item1, created1 = db.upsert_review_queue_item(
            ws,
            "uncertain.bin",
            "hash_aaa",
            suggested_folder="Projects",
            ambiguity_reason="low_similarity_outlier",
            confidence=0.22,
        )
        assert created1 is True
        assert item1["status"] == "pending"
        assert item1["suggested_folder"] == "Projects"
        assert item1["ambiguity_reason"] == "low_similarity_outlier"
        assert db.count_pending_review_items(ws) == 1

        # Re-inserting unchanged pending file deduplicates
        item1_dup, created_dup = db.upsert_review_queue_item(
            ws,
            "uncertain.bin",
            "hash_aaa",
            suggested_folder="Projects",
            ambiguity_reason="low_similarity_outlier",
            confidence=0.22,
        )
        assert created_dup is False
        assert item1_dup["id"] == item1["id"]
        assert db.count_pending_review_items(ws) == 1

        # Dismissing keeps it from being re-queued while hash is unchanged
        dismissed = db.update_review_queue_status(item1["id"], "dismissed")
        assert dismissed is not None
        assert dismissed["status"] == "dismissed"
        assert db.count_pending_review_items(ws) == 0

        item1_after_dismiss, created_after_dismiss = db.upsert_review_queue_item(
            ws,
            "uncertain.bin",
            "hash_aaa",
            ambiguity_reason="low_similarity_outlier",
        )
        assert created_after_dismiss is False
        assert item1_after_dismiss["status"] == "dismissed"
        assert db.count_pending_review_items(ws) == 0

        # Changing file hash re-queues as a new pending item
        item2, created2 = db.upsert_review_queue_item(
            ws,
            "uncertain.bin",
            "hash_bbb",
            ambiguity_reason="low_cohesion_cluster",
            confidence=0.15,
        )
        assert created2 is True
        assert item2["status"] == "pending"
        assert item2["file_hash"] == "hash_bbb"
        assert db.count_pending_review_items(ws) == 1

        # Compliance quarantine table remains completely separate
        assert db.get_all_quarantine_records() == []
    finally:
        worker.stop()


def test_analyzer_marks_low_similarity_outliers_with_review_metadata():
    """GenerativeNamingStrategy vector similarity filter attaches structured review metadata and suggested folder."""
    strategy = GenerativeNamingStrategy()
    initial_plan = {
        "Finance": {
            "invoice1.txt": {"__type__": "file", "relative_source": "invoice1.txt"},
            "invoice2.txt": {"__type__": "file", "relative_source": "invoice2.txt"},
            "random_outlier.txt": {
                "__type__": "file",
                "relative_source": "random_outlier.txt",
            },
        }
    }
    filenames = ["invoice1.txt", "invoice2.txt", "random_outlier.txt"]
    documents = ["invoice payment tax", "invoice receipt tax", "quantum banana jazz"]
    vectors = [
        [1.0, 0.0, 0.0],
        [0.98, 0.02, 0.0],
        [0.0, 1.0, 0.0],
    ]

    from app.core.analyzer_strategies import RecursiveKMeansStrategy

    with patch.object(
        RecursiveKMeansStrategy,
        "generate_plan",
        return_value=(initial_plan, None),
    ):
        plan_obj, _ = strategy.generate_plan(
            filenames,
            documents,
            max_folders=3,
            stop_words=[],
            pre_fetched_vectors=vectors,
        )

    assert "Review Required" in plan_obj
    assert "random_outlier.txt" in plan_obj["Review Required"]
    node = plan_obj["Review Required"]["random_outlier.txt"]
    assert node["requires_review"] is True
    assert node["ambiguity_reason"] == "low_similarity_outlier"
    assert node["suggested_folder"] == "Finance"
    assert node["confidence"] is not None
    assert node["confidence"] < 0.7


def test_analyzer_marks_unsupported_fallback_with_review_metadata(tmp_path: Path):
    """Unsupported fallback files are marked with requires_review and ambiguity_reason='unsupported_fallback'."""
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "mystery.xyz123").write_bytes(b"\x00\x01\x02\x03")

    db_path = tmp_path / "sortify.db"
    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    lease = acquire_services(db_path=str(db_path))
    session = AppSession(settings, base_dir=str(ws), store=lease.store)
    try:
        pipeline = SortPipeline(session, base_dir=str(ws), settings=settings)
        plan = pipeline.plan()
    finally:
        session.close()
        lease.close()

    assert "Miscellaneous" in plan
    assert "mystery.xyz123" in plan["Miscellaneous"]
    node = plan["Miscellaneous"]["mystery.xyz123"]
    assert node["requires_review"] is True
    assert node["ambiguity_reason"] == "unsupported_fallback"


def test_pipeline_holds_ambiguous_files_in_place_by_default_and_move_to_folder_opt_in(
    tmp_path: Path,
):
    """Default hold_in_place leaves ambiguous files untouched, creates no fallback folders, and move_to_folder restores legacy moves."""
    ws = tmp_path / "workspace"
    ws.mkdir()
    confident_file = ws / "report_q4.txt"
    confident_file.write_text("Quarterly report", encoding="utf-8")
    outlier_file = ws / "weird_outlier.txt"
    outlier_file.write_text("Ambiguous notes", encoding="utf-8")
    unsupported_file = ws / "blob.xyz123"
    unsupported_file.write_bytes(b"binary-data")

    db_path = tmp_path / "sortify.db"
    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    assert settings.AMBIGUOUS_ROUTING_POLICY == "hold_in_place"

    plan = {
        "Reports": {
            "report_q4.txt": {
                "__type__": "file",
                "relative_source": "report_q4.txt",
                "routed_by": "keyword",
            }
        },
        "Review Required": {
            "weird_outlier.txt": {
                "__type__": "file",
                "relative_source": "weird_outlier.txt",
                "routed_by": "clustering",
                "requires_review": True,
                "ambiguity_reason": "low_similarity_outlier",
                "suggested_folder": "Reports",
                "confidence": 0.25,
            }
        },
        "Miscellaneous": {
            "blob.xyz123": {
                "__type__": "file",
                "relative_source": "blob.xyz123",
                "routed_by": "fallback",
                "requires_review": True,
                "ambiguity_reason": "unsupported_fallback",
                "confidence": 0.0,
            }
        },
    }

    lease = acquire_services(db_path=str(db_path))
    session = AppSession(settings, base_dir=str(ws), store=lease.store)
    try:
        pipeline = SortPipeline(session, base_dir=str(ws), settings=settings)
        pipeline.transition_to(pipeline.state.PLANNED)
        result = pipeline.execute(plan)

        # Confident file moved; ambiguous files held in place; NO fallback folders created
        assert (ws / "Reports" / "report_q4.txt").is_file()
        assert outlier_file.is_file()
        assert unsupported_file.is_file()
        assert not (ws / "Review Required").exists()
        assert not (ws / "Miscellaneous").exists()

        assert len(result.moved) == 1
        assert len(result.held) == 2
        assert "2 held for review" in result.describe()

        pending = session.db.list_review_queue_items(base_dir=str(ws), status="pending")
        assert len(pending) == 2
        by_src = {it["source_path"]: it for it in pending}
        assert (
            by_src["weird_outlier.txt"]["ambiguity_reason"] == "low_similarity_outlier"
        )
        assert by_src["weird_outlier.txt"]["suggested_folder"] == "Reports"
        assert by_src["blob.xyz123"]["ambiguity_reason"] == "unsupported_fallback"

        # Opt-in move_to_folder restores legacy moves
        settings.AMBIGUOUS_ROUTING_POLICY = "move_to_folder"
        pipeline2 = SortPipeline(session, base_dir=str(ws), settings=settings)
        pipeline2.transition_to(pipeline2.state.PLANNED)
        legacy_plan = {
            "Review Required": plan["Review Required"],
            "Miscellaneous": plan["Miscellaneous"],
        }
        result2 = pipeline2.execute(legacy_plan)
        assert len(result2.held) == 0
        assert (ws / "Review Required" / "weird_outlier.txt").is_file()
        assert (ws / "Miscellaneous" / "blob.xyz123").is_file()
    finally:
        session.close()
        lease.close()


def test_approve_review_item_moves_records_feedback_and_detects_stale_files(
    tmp_path: Path,
):
    """Approving validates path+hash, moves file, records verified target, and rejects stale/modified files clearly."""
    ws = tmp_path / "workspace"
    ws.mkdir()
    doc1 = ws / "invoice_ambig.txt"
    doc1.write_text("Invoice #42", encoding="utf-8")
    doc2 = ws / "moved_away.txt"
    doc2.write_text("Will be deleted", encoding="utf-8")
    doc3 = ws / "edited_externally.txt"
    doc3.write_text("Original content", encoding="utf-8")

    db_path = tmp_path / "sortify.db"
    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    lease = acquire_services(db_path=str(db_path))
    try:
        db = lease.db
        it1, _ = db.upsert_review_queue_item(
            str(ws),
            "invoice_ambig.txt",
            compute_review_file_hash(str(doc1)),
            suggested_folder="Finance",
            ambiguity_reason="low_similarity_outlier",
            confidence=0.31,
        )
        it2, _ = db.upsert_review_queue_item(
            str(ws),
            "moved_away.txt",
            compute_review_file_hash(str(doc2)),
            suggested_folder="Archive",
            ambiguity_reason="low_cohesion_cluster",
            confidence=0.2,
        )
        it3, _ = db.upsert_review_queue_item(
            str(ws),
            "edited_externally.txt",
            compute_review_file_hash(str(doc3)),
            suggested_folder="Notes",
            ambiguity_reason="low_cohesion_cluster",
            confidence=0.2,
        )

        # 1. Approve valid item -> moves on disk, updates status, records verified target
        res1 = approve_review_queue_item(db, it1["id"], settings=settings)
        assert res1["ok"] is True
        assert res1["destination_folder"] == "Finance"
        assert (ws / "Finance" / "invoice_ambig.txt").is_file()
        assert not doc1.exists()
        updated1 = db.get_review_queue_item(it1["id"])
        assert updated1 is not None
        assert updated1["status"] == "approved"
        assert updated1["resolved_folder"] == "Finance"

        # 2. Stale missing file -> clear recovery error, no move
        doc2.unlink()
        res2 = approve_review_queue_item(db, it2["id"], settings=settings)
        assert res2["ok"] is False
        assert res2["stale"] is True
        assert "no longer present" in res2["error"].lower()

        # 3. Stale modified file (hash mismatch) -> clear recovery error, no move
        doc3.write_text("Externally modified content!", encoding="utf-8")
        res3 = approve_review_queue_item(db, it3["id"], settings=settings)
        assert res3["ok"] is False
        assert res3["stale"] is True
        assert "modified externally" in res3["error"].lower()
        assert doc3.is_file()
        assert not (ws / "Notes" / "edited_externally.txt").exists()
    finally:
        lease.close()


def test_daemon_scheduled_sweep_holds_ambiguous_and_skips_dismissed_on_rerun(
    tmp_path: Path, monkeypatch
):
    """Unattended daemon sweep holds ambiguous files, reports pending count, and respects dismissed items on rerun."""
    monkeypatch.setenv("AUTOSORTER_APP_DIR", str(tmp_path / "app_dir"))
    ws = tmp_path / "watched"
    ws.mkdir()
    ambig_file = ws / "mystery_data.xyz999"
    ambig_file.write_bytes(b"unknown-binary-content")

    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    settings.WATCH_DIRECTORIES = [str(ws)]
    settings.AMBIGUOUS_ROUTING_POLICY = "prompt"  # Daemon must still hold_in_place!

    sweep1 = run_all_watch_directories(settings)
    assert sweep1["results"][0]["status"] == "ok"
    assert sweep1["results"][0]["held_count"] == 1
    assert sweep1["results"][0]["pending_review_count"] == 1
    assert ambig_file.is_file()
    assert not (ws / "Miscellaneous").exists()
    assert not (ws / "Review Required").exists()

    # Dismiss the held item and re-run sweep -> file stays in place and is NOT re-queued
    lease = acquire_services()
    try:
        pending = lease.db.list_review_queue_items(base_dir=str(ws), status="pending")
        assert len(pending) == 1
        dismiss_res = dismiss_review_queue_item(lease.db, pending[0]["id"])
        assert dismiss_res["ok"] is True
    finally:
        lease.close()

    sweep2 = run_all_watch_directories(settings)
    assert sweep2["results"][0]["held_count"] == 0
    assert sweep2["results"][0]["pending_review_count"] == 0
    assert ambig_file.is_file()
    assert not (ws / "Miscellaneous").exists()


def test_extract_ambiguous_items_preserves_confirmed_nodes(tmp_path: Path):
    """Confirmed or locked nodes in fallback folders are not held; unconfirmed ambiguous nodes are extracted."""
    plan = {
        "Miscellaneous": {
            "user_confirmed.bin": {
                "__type__": "file",
                "relative_source": "user_confirmed.bin",
                "is_confirmed": True,
            },
            "auto_fallback.bin": {
                "__type__": "file",
                "relative_source": "auto_fallback.bin",
                "routed_by": "fallback",
                "requires_review": True,
                "ambiguity_reason": "unsupported_fallback",
            },
        }
    }
    exec_plan, held = extract_ambiguous_items(str(tmp_path), plan)
    assert len(held) == 1
    assert held[0]["source_path"] == "auto_fallback.bin"
    assert "Miscellaneous" in exec_plan
    assert "user_confirmed.bin" in exec_plan["Miscellaneous"]
    assert "auto_fallback.bin" not in exec_plan["Miscellaneous"]


def test_review_queue_migration_13_backward_compat_and_provenance(tmp_path: Path):
    """Migration 13 adds nullable provenance columns without breaking pre-v13 rows."""
    import sqlite3
    import time

    from app.core.db import MAIN_DB_MIGRATIONS
    from app.core.migrations import migrate

    db_path = tmp_path / "legacy_v12.db"
    conn = sqlite3.connect(str(db_path))
    try:
        pre_v13 = tuple(m for m in MAIN_DB_MIGRATIONS if m.version <= 12)
        migrate(conn, pre_v13, label="legacy_v12")
        now = time.time()
        conn.execute(
            """
            INSERT INTO review_queue (
                base_dir, base_dir_norm, source_path, file_hash,
                suggested_folder, ambiguity_reason, confidence,
                status, resolved_folder, created_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', NULL, ?, ?)
            """,
            (
                str(tmp_path / "ws"),
                str(tmp_path / "ws").lower(),
                "legacy_item.txt",
                "legacy_hash",
                "Archive",
                "low_cohesion_cluster",
                0.21,
                now,
                now,
            ),
        )
        conn.commit()
    finally:
        conn.close()

    worker = DBWorker()
    db = Database(db_path, worker)
    try:
        assert db.CURRENT_VERSION >= 13
        items = db.list_review_queue_items(status="all")
        assert len(items) == 1
        legacy = items[0]
        assert legacy["source_path"] == "legacy_item.txt"
        assert legacy["clustering_backend"] is None
        assert legacy["fallback_reason"] is None
        assert legacy["routed_by"] is None
        assert legacy["routing_match"] is None

        created_item, created = db.upsert_review_queue_item(
            str(tmp_path / "ws"),
            "new_item.txt",
            "new_hash",
            suggested_folder="Finance",
            ambiguity_reason="low_similarity_outlier",
            confidence=0.33,
            clustering_backend="tfidf_fallback",
            fallback_reason="ONNX runtime unavailable",
            routed_by="clustering",
            routing_match="invoice, ledger",
        )
        assert created is True
        assert created_item["clustering_backend"] == "tfidf_fallback"
        assert created_item["fallback_reason"] == "ONNX runtime unavailable"
        assert created_item["routed_by"] == "clustering"
        assert created_item["routing_match"] == "invoice, ledger"

        fetched = db.get_review_queue_item(created_item["id"])
        assert fetched is not None
        assert fetched["clustering_backend"] == "tfidf_fallback"
        assert fetched["fallback_reason"] == "ONNX runtime unavailable"
        assert fetched["routed_by"] == "clustering"
        assert fetched["routing_match"] == "invoice, ledger"
    finally:
        worker.stop()


def test_extract_and_record_held_items_preserves_routing_provenance(tmp_path: Path):
    """extract_ambiguous_items and record_held_items persist clustering provenance in SQLite."""
    from app.core.pipeline import record_held_items

    ws = tmp_path / "ws"
    ws.mkdir()
    doc = ws / "ambig_report.txt"
    doc.write_text("Quarterly budget notes", encoding="utf-8")

    plan = {
        "Review Required": {
            "ambig_report.txt": {
                "__type__": "file",
                "relative_source": "ambig_report.txt",
                "requires_review": True,
                "ambiguity_reason": "low_similarity_outlier",
                "suggested_folder": "Finance",
                "confidence": 0.27,
                "clustering_backend": "tfidf_fallback",
                "fallback_reason": "Embeddings disabled by consent",
                "routed_by": "clustering",
                "match": "budget, quarterly",
            }
        }
    }
    exec_plan, held = extract_ambiguous_items(str(ws), plan)
    assert exec_plan == {}
    assert len(held) == 1
    assert held[0]["clustering_backend"] == "tfidf_fallback"
    assert held[0]["fallback_reason"] == "Embeddings disabled by consent"
    assert held[0]["routed_by"] == "clustering"
    assert held[0]["match"] == "budget, quarterly"

    db, worker = _make_db(tmp_path)
    try:
        recorded = record_held_items(db, str(ws), held)
        assert len(recorded) == 1
        assert recorded[0]["clustering_backend"] == "tfidf_fallback"
        assert recorded[0]["fallback_reason"] == "Embeddings disabled by consent"
        assert recorded[0]["routed_by"] == "clustering"
        assert recorded[0]["routing_match"] == "budget, quarterly"
    finally:
        worker.stop()


def test_approve_review_item_conflict_skip_leaves_pending_and_no_verified_feedback(
    tmp_path: Path,
):
    """Under CONFLICT_POLICY='skip' with an existing destination, approval returns ok=False and writes no feedback."""
    ws = tmp_path / "workspace"
    ws.mkdir()
    src = ws / "duplicate.txt"
    src.write_text("New incoming file", encoding="utf-8")
    dest_dir = ws / "Finance"
    dest_dir.mkdir()
    existing_dest = dest_dir / "duplicate.txt"
    existing_dest.write_text("Pre-existing destination file", encoding="utf-8")

    db_path = tmp_path / "sortify.db"
    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    settings.CONFLICT_POLICY = "skip"

    lease = acquire_services(db_path=str(db_path))
    try:
        db = lease.db
        item, _ = db.upsert_review_queue_item(
            str(ws),
            "duplicate.txt",
            compute_review_file_hash(str(src)),
            suggested_folder="Finance",
            ambiguity_reason="low_similarity_outlier",
            confidence=0.4,
        )
        with (
            patch.object(
                db, "set_user_verified_target", wraps=db.set_user_verified_target
            ) as mock_set_target,
            patch.object(
                db,
                "set_user_verified_target_path",
                wraps=db.set_user_verified_target_path,
            ) as mock_set_path,
        ):
            res = approve_review_queue_item(db, item["id"], settings=settings)

        assert res["ok"] is False
        assert res.get("skipped") is True
        assert "skip" in res["error"].lower()
        assert src.is_file()
        assert src.read_text(encoding="utf-8") == "New incoming file"
        assert (
            existing_dest.read_text(encoding="utf-8") == "Pre-existing destination file"
        )
        mock_set_target.assert_not_called()
        mock_set_path.assert_not_called()

        refreshed = db.get_review_queue_item(item["id"])
        assert refreshed is not None
        assert refreshed["status"] == "pending"
    finally:
        lease.close()


def test_approve_review_item_empty_audit_records_leaves_pending(tmp_path: Path):
    """If execute_moves returns empty audit_records, approve_review_queue_item returns ok=False and keeps item pending."""
    ws = tmp_path / "workspace"
    ws.mkdir()
    src = ws / "unmoved.txt"
    src.write_text("Unmoved content", encoding="utf-8")

    db_path = tmp_path / "sortify.db"
    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    lease = acquire_services(db_path=str(db_path))
    try:
        db = lease.db
        item, _ = db.upsert_review_queue_item(
            str(ws),
            "unmoved.txt",
            compute_review_file_hash(str(src)),
            suggested_folder="Archive",
            ambiguity_reason="ambiguous",
            confidence=0.2,
        )
        with (
            patch.object(
                AppSession,
                "execute_moves",
                return_value={
                    "audit_report": {"records": []},
                    "session_id": "sess-empty",
                },
            ),
            patch.object(db, "set_user_verified_target") as mock_set_target,
            patch.object(db, "set_user_verified_target_path") as mock_set_path,
        ):
            res = approve_review_queue_item(db, item["id"], settings=settings)

        assert res["ok"] is False
        assert res.get("skipped") is True
        assert src.is_file()
        mock_set_target.assert_not_called()
        mock_set_path.assert_not_called()
        refreshed = db.get_review_queue_item(item["id"])
        assert refreshed is not None
        assert refreshed["status"] == "pending"
    finally:
        lease.close()


def test_approve_review_item_high_sensitivity_intercepted_to_quarantine(
    tmp_path: Path,
):
    """HIGH/CRITICAL sensitive files are evaluated and redirected to _Compliance_Quarantine without recording verified feedback."""
    from tests.synthetic_secrets import make_stripe_key

    ws = tmp_path / "workspace"
    ws.mkdir()
    sensitive_doc = ws / "employee_payroll_pii.txt"
    sensitive_doc.write_text(
        f"Confidential payroll record SSN 123-45-6789 API token {make_stripe_key()}\n",
        encoding="utf-8",
    )

    db_path = tmp_path / "sortify.db"
    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    settings.AUTO_QUARANTINE_RATINGS = ["HIGH", "CRITICAL"]

    lease = acquire_services(db_path=str(db_path))
    try:
        db = lease.db
        item, _ = db.upsert_review_queue_item(
            str(ws),
            "employee_payroll_pii.txt",
            compute_review_file_hash(str(sensitive_doc)),
            suggested_folder="Shared/Public",
            ambiguity_reason="low_similarity_outlier",
            confidence=0.3,
        )
        with (
            patch.object(
                db, "set_user_verified_target", wraps=db.set_user_verified_target
            ) as mock_set_target,
            patch.object(
                db,
                "set_user_verified_target_path",
                wraps=db.set_user_verified_target_path,
            ) as mock_set_path,
        ):
            res = approve_review_queue_item(db, item["id"], settings=settings)

        assert res["ok"] is True
        assert res["quarantined"] is True
        assert res["destination_folder"] == "_Compliance_Quarantine"
        assert res["requested_folder"] == "Shared/Public"
        assert res["sensitivity_rating"] in ("HIGH", "CRITICAL")
        assert not sensitive_doc.exists()
        assert not (ws / "Shared" / "Public" / "employee_payroll_pii.txt").exists()
        assert (ws / "_Compliance_Quarantine" / "employee_payroll_pii.txt").is_file()
        mock_set_target.assert_not_called()
        mock_set_path.assert_not_called()
    finally:
        lease.close()


def test_approve_review_item_respects_approved_quarantine_release(tmp_path: Path):
    """Sensitive files already approved for release via _is_content_approved_for_release can move to the requested folder."""
    ws = tmp_path / "workspace"
    ws.mkdir()
    sensitive_doc = ws / "released_payroll.txt"
    sensitive_doc.write_text(
        "Confidential payroll record SSN 123-45-6789\n",
        encoding="utf-8",
    )

    db_path = tmp_path / "sortify.db"
    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    settings.AUTO_QUARANTINE_RATINGS = ["HIGH", "CRITICAL"]

    lease = acquire_services(db_path=str(db_path))
    try:
        db = lease.db
        item, _ = db.upsert_review_queue_item(
            str(ws),
            "released_payroll.txt",
            compute_review_file_hash(str(sensitive_doc)),
            suggested_folder="HR/Payroll",
            ambiguity_reason="low_similarity_outlier",
            confidence=0.35,
        )
        with patch(
            "app.core.quarantine_interceptor._is_content_approved_for_release",
            return_value=True,
        ):
            res = approve_review_queue_item(db, item["id"], settings=settings)

        assert res["ok"] is True
        assert res["quarantined"] is False
        assert res["destination_folder"] == "HR/Payroll"
        assert (ws / "HR" / "Payroll" / "released_payroll.txt").is_file()
        assert not (ws / "_Compliance_Quarantine" / "released_payroll.txt").exists()
    finally:
        lease.close()


def test_project_plan_and_dry_run_preview_separate_held_items(tmp_path: Path):
    """simulate_plan_preview and count_plan_actions report moved == 0 and held == 3 under hold_in_place."""
    from app.core.pipeline import project_plan_for_ambiguous_policy
    from app.core.plan_format import count_plan_actions, simulate_plan_preview

    ws = tmp_path / "workspace"
    ws.mkdir()
    for fname in ("a.txt", "b.txt", "c.bin"):
        (ws / fname).write_text("ambiguous content", encoding="utf-8")

    plan = {
        "Review Required": {
            "a.txt": {
                "__type__": "file",
                "relative_source": "a.txt",
                "source_path": str(ws / "a.txt"),
                "requires_review": True,
                "ambiguity_reason": "low_similarity_outlier",
                "suggested_folder": "Finance",
            },
            "b.txt": {
                "__type__": "file",
                "relative_source": "b.txt",
                "source_path": str(ws / "b.txt"),
                "ambiguity_reason": "low_cohesion_cluster",
            },
        },
        "Miscellaneous": {
            "c.bin": {
                "__type__": "file",
                "relative_source": "c.bin",
                "source_path": str(ws / "c.bin"),
                "routed_by": "fallback",
            },
        },
    }

    exec_plan, held = project_plan_for_ambiguous_policy(
        str(ws), plan, ambiguous_routing_policy="hold_in_place"
    )
    assert exec_plan == {}
    assert len(held) == 3

    counts_hold = count_plan_actions(
        plan, base_dir=str(ws), ambiguous_routing_policy="hold_in_place"
    )
    assert counts_hold["moved"] == 0
    assert counts_hold["held"] == 3

    preview_hold = simulate_plan_preview(
        str(ws), plan, conflict_policy="skip", ambiguous_routing_policy="hold_in_place"
    )
    assert preview_hold["would_move_count"] == 0
    assert preview_hold["held_count"] == 3
    assert len(preview_hold["held_items"]) == 3
    assert preview_hold["lines"] == []

    # Legacy move_to_folder preserves existing move behavior
    counts_legacy = count_plan_actions(
        plan, base_dir=str(ws), ambiguous_routing_policy="move_to_folder"
    )
    assert counts_legacy["moved"] == 3
    assert counts_legacy["held"] == 0

    preview_legacy = simulate_plan_preview(
        str(ws),
        plan,
        conflict_policy="skip",
        ambiguous_routing_policy="move_to_folder",
    )
    assert preview_legacy["would_move_count"] == 3
    assert preview_legacy["held_count"] == 0
    assert preview_legacy["held_items"] == []


def test_dismiss_review_queue_item_rejects_non_pending_status(tmp_path: Path):
    """dismiss_review_queue_item refuses to overwrite an already approved item."""
    ws = tmp_path / "workspace"
    ws.mkdir()
    doc = ws / "approved_doc.txt"
    doc.write_text("Approved content", encoding="utf-8")

    db_path = tmp_path / "sortify.db"
    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    lease = acquire_services(db_path=str(db_path))
    try:
        db = lease.db
        item, _ = db.upsert_review_queue_item(
            str(ws),
            "approved_doc.txt",
            compute_review_file_hash(str(doc)),
            suggested_folder="Finance",
            ambiguity_reason="low_similarity_outlier",
            confidence=0.4,
        )
        approve_res = approve_review_queue_item(db, item["id"], settings=settings)
        assert approve_res["ok"] is True

        dismiss_res = dismiss_review_queue_item(db, item["id"])
        assert dismiss_res["ok"] is False
        assert "approved" in str(dismiss_res.get("error", "")).lower()

        refreshed = db.get_review_queue_item(item["id"])
        assert refreshed is not None
        assert refreshed["status"] == "approved"
    finally:
        lease.close()


def test_cli_prompt_mode_skip_and_custom_path_validation(
    tmp_path: Path, monkeypatch, capsys
):
    """CLI prompt mode removes [s]kip files without queuing, rejects ../escape, and prunes nested buckets."""
    import argparse
    import sys

    from app.main import handle_sort_command

    monkeypatch.setenv("AUTOSORTER_APP_DIR", str(tmp_path / "app_dir"))
    monkeypatch.delenv("NON_INTERACTIVE", raising=False)
    ws = tmp_path / "workspace"
    ws.mkdir()
    f_skip = ws / "skip_me.txt"
    f_skip.write_text("skip content", encoding="utf-8")
    f_move = ws / "route_me.txt"
    f_move.write_text("move content", encoding="utf-8")

    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    settings.AMBIGUOUS_ROUTING_POLICY = "prompt"
    settings.PROTECT_PROJECT_DIRS = False

    nested_plan = {
        "Review Required": {
            "NestedBucket": {
                "skip_me.txt": {
                    "__type__": "file",
                    "relative_source": "skip_me.txt",
                    "source_path": str(f_skip),
                    "requires_review": True,
                    "ambiguity_reason": "low_similarity_outlier",
                },
                "route_me.txt": {
                    "__type__": "file",
                    "relative_source": "route_me.txt",
                    "source_path": str(f_move),
                    "requires_review": True,
                    "ambiguity_reason": "low_cohesion_cluster",
                },
            }
        }
    }

    args = argparse.Namespace(
        directory=str(ws),
        dest_dir=None,
        dry_run=False,
        json=False,
        yes=True,
        quiet=False,
        non_interactive=False,
        flush_trash=False,
        export_report=None,
        report_format=None,
        tui=False,
        interactive=False,
    )

    # First item -> 's' (skip); second item -> '../escape' (rejected) then 'Custom/Folder' (accepted)
    answers = iter(["s", "../escape", "Custom/Folder"])

    def _fake_input(_prompt: str = "") -> str:
        return next(answers)

    monkeypatch.setattr("builtins.input", _fake_input)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)

    def _fake_plan(self, *_a, **_kw):
        from app.core.pipeline import PipelineLifecycleState

        self.transition_to(PipelineLifecycleState.PLANNED)
        return nested_plan

    with (
        patch.object(SortPipeline, "plan", autospec=True, side_effect=_fake_plan),
        patch("app.main.sys.exit") as mock_exit,
    ):
        handle_sort_command(args, settings)
        mock_exit.assert_called_once_with(0)

    stderr = capsys.readouterr().err
    assert "Invalid target folder" in stderr

    # Skipped file remains untouched and is NOT queued in review_queue
    assert f_skip.is_file()
    # Custom-routed file moved to Custom/Folder and pruned from nested bucket
    assert not f_move.exists()
    assert (ws / "Custom" / "Folder" / "route_me.txt").is_file()
    assert not (ws / "Review Required").exists()

    # Verify zero rows inserted into review_queue
    sess = AppSession(settings, base_dir=str(ws))
    try:
        assert sess.db.list_review_queue_items(base_dir=str(ws), status="all") == []
    finally:
        sess.close()


def test_approve_review_queue_items_batches_per_workspace_and_single_db_write(
    tmp_path: Path, monkeypatch
):
    """approve_review_queue_items groups by workspace, executes one move batch per workspace, and commits in one DB write."""
    from app.core.pipeline import approve_review_queue_items

    monkeypatch.setenv("AUTOSORTER_APP_DIR", str(tmp_path / "app_dir"))
    ws_a = tmp_path / "ws_a"
    ws_b = tmp_path / "ws_b"
    ws_a.mkdir()
    ws_b.mkdir()

    db_path = tmp_path / "batch_approve_multi_ws.db"
    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    lease = acquire_services(db_path=str(db_path))
    try:
        db = lease.db
        ids: list[int] = []
        for idx in range(3):
            fp = ws_a / f"a_{idx}.txt"
            fp.write_text(f"Workspace A content {idx}", encoding="utf-8")
            row, _ = db.upsert_review_queue_item(
                str(ws_a),
                fp.name,
                compute_review_file_hash(str(fp)),
                suggested_folder="Finance/Invoices",
                ambiguity_reason="low_similarity_outlier",
                confidence=0.31,
            )
            ids.append(int(row["id"]))
        for idx in range(2):
            fp = ws_b / f"b_{idx}.txt"
            fp.write_text(f"Workspace B content {idx}", encoding="utf-8")
            row, _ = db.upsert_review_queue_item(
                str(ws_b),
                fp.name,
                compute_review_file_hash(str(fp)),
                suggested_folder="Legal/Contracts",
                ambiguity_reason="low_cohesion_cluster",
                confidence=0.28,
            )
            ids.append(int(row["id"]))

        execute_calls = 0
        orig_execute_moves = AppSession.execute_moves

        def _counting_execute_moves(self, *args, **kwargs):
            nonlocal execute_calls
            execute_calls += 1
            return orig_execute_moves(self, *args, **kwargs)

        commit_calls = 0
        commit_write_calls = 0
        orig_commit = db.commit_review_queue_approvals_batch
        orig_execute_write = db.worker.execute_write

        def _counting_commit(approvals):
            nonlocal commit_calls, commit_write_calls
            commit_calls += 1

            def _counting_write(*args, **kwargs):
                nonlocal commit_write_calls
                commit_write_calls += 1
                return orig_execute_write(*args, **kwargs)

            with patch.object(db.worker, "execute_write", side_effect=_counting_write):
                return orig_commit(approvals)

        with (
            patch.object(AppSession, "execute_moves", _counting_execute_moves),
            patch.object(
                db, "commit_review_queue_approvals_batch", side_effect=_counting_commit
            ),
        ):
            res = approve_review_queue_items(db, ids, settings=settings)

        assert res["ok"] is True
        assert res["approved_count"] == 5
        assert res["approved_ids"] == ids
        assert res["failed_ids"] == []
        assert execute_calls == 2
        assert commit_calls == 1
        assert commit_write_calls == 1

        for idx in range(3):
            assert (ws_a / "Finance" / "Invoices" / f"a_{idx}.txt").is_file()
            assert not (ws_a / f"a_{idx}.txt").exists()
        for idx in range(2):
            assert (ws_b / "Legal" / "Contracts" / f"b_{idx}.txt").is_file()
            assert not (ws_b / f"b_{idx}.txt").exists()

        for iid in ids:
            assert db.get_review_queue_item(iid)["status"] == "approved"

        verified_targets_a = {row[0]: row[3] for row in db.get_all_documents(str(ws_a))}
        assert verified_targets_a.get("Finance/Invoices/a_0.txt") == "Finance/Invoices"
    finally:
        lease.close()


def test_approve_review_queue_items_maps_mismatch_and_move_fail_individually(
    tmp_path: Path, monkeypatch
):
    """approve_review_queue_items keeps items with MISMATCH_FAIL or MOVE_FAIL pending while approving verified moves."""
    from app.core.pipeline import approve_review_queue_items

    monkeypatch.setenv("AUTOSORTER_APP_DIR", str(tmp_path / "app_dir"))
    ws = tmp_path / "workspace"
    ws.mkdir()
    f_ok = ws / "ok.txt"
    f_ok.write_text("Good file", encoding="utf-8")
    f_mismatch = ws / "mismatch.txt"
    f_mismatch.write_text("Mismatch file", encoding="utf-8")
    f_move_fail = ws / "move_fail.txt"
    f_move_fail.write_text("Move fail file", encoding="utf-8")

    db_path = tmp_path / "batch_audit_mapping.db"
    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    lease = acquire_services(db_path=str(db_path))
    try:
        db = lease.db
        it_ok, _ = db.upsert_review_queue_item(
            str(ws),
            "ok.txt",
            compute_review_file_hash(str(f_ok)),
            suggested_folder="Finance",
            ambiguity_reason="low_similarity_outlier",
            confidence=0.3,
        )
        it_mm, _ = db.upsert_review_queue_item(
            str(ws),
            "mismatch.txt",
            compute_review_file_hash(str(f_mismatch)),
            suggested_folder="Finance",
            ambiguity_reason="low_similarity_outlier",
            confidence=0.3,
        )
        it_mf, _ = db.upsert_review_queue_item(
            str(ws),
            "move_fail.txt",
            compute_review_file_hash(str(f_move_fail)),
            suggested_folder="Finance",
            ambiguity_reason="low_similarity_outlier",
            confidence=0.3,
        )

        def _fake_execute_moves(self, _plan, **_kwargs):
            dest_dir = ws / "Finance"
            dest_dir.mkdir(exist_ok=True)
            dest_ok = dest_dir / "ok.txt"
            f_ok.replace(dest_ok)
            return {
                "session_id": "sess-batch-test",
                "audit_report": {
                    "records": [
                        {
                            "relative_source": "ok.txt",
                            "source_path": str(f_ok),
                            "relative_destination": "Finance/ok.txt",
                            "destination_path": str(dest_ok),
                            "status": "VERIFIED_PASS",
                            "error": "",
                        },
                        {
                            "relative_source": "mismatch.txt",
                            "source_path": str(f_mismatch),
                            "relative_destination": "Finance/mismatch.txt",
                            "destination_path": str(dest_dir / "mismatch.txt"),
                            "status": "MISMATCH_FAIL",
                            "error": "SHA-256 mismatch",
                        },
                        {
                            "relative_source": "move_fail.txt",
                            "source_path": str(f_move_fail),
                            "relative_destination": "",
                            "destination_path": "",
                            "status": "MOVE_FAIL",
                            "error": "Permission denied",
                        },
                    ]
                },
            }

        with patch.object(AppSession, "execute_moves", _fake_execute_moves):
            res = approve_review_queue_items(
                db,
                [int(it_ok["id"]), int(it_mm["id"]), int(it_mf["id"])],
                settings=settings,
            )

        assert res["ok"] is False
        assert res["approved_ids"] == [int(it_ok["id"])]
        assert res["failed_ids"] == [int(it_mm["id"]), int(it_mf["id"])]
        assert db.get_review_queue_item(int(it_ok["id"]))["status"] == "approved"
        assert db.get_review_queue_item(int(it_mm["id"]))["status"] == "pending"
        assert db.get_review_queue_item(int(it_mf["id"]))["status"] == "pending"
    finally:
        lease.close()


def test_dismiss_review_queue_items_single_write_and_pending_guard(
    tmp_path: Path, monkeypatch
):
    """dismiss_review_queue_items commits in one SQLite write and enforces status == 'pending'."""
    from app.core.pipeline import dismiss_review_queue_items

    monkeypatch.setenv("AUTOSORTER_APP_DIR", str(tmp_path / "app_dir"))
    ws = tmp_path / "workspace"
    ws.mkdir()
    f1 = ws / "p1.txt"
    f1.write_text("one", encoding="utf-8")
    f2 = ws / "p2.txt"
    f2.write_text("two", encoding="utf-8")
    f3 = ws / "already_approved.txt"
    f3.write_text("three", encoding="utf-8")

    db_path = tmp_path / "batch_dismiss.db"
    lease = acquire_services(db_path=str(db_path))
    try:
        db = lease.db
        it1, _ = db.upsert_review_queue_item(
            str(ws),
            "p1.txt",
            compute_review_file_hash(str(f1)),
            suggested_folder="Finance",
            ambiguity_reason="low_similarity_outlier",
            confidence=0.2,
        )
        it2, _ = db.upsert_review_queue_item(
            str(ws),
            "p2.txt",
            compute_review_file_hash(str(f2)),
            suggested_folder="Finance",
            ambiguity_reason="low_similarity_outlier",
            confidence=0.2,
        )
        it3, _ = db.upsert_review_queue_item(
            str(ws),
            "already_approved.txt",
            compute_review_file_hash(str(f3)),
            suggested_folder="Finance",
            ambiguity_reason="low_similarity_outlier",
            confidence=0.2,
        )
        db.update_review_queue_status(
            int(it3["id"]), "approved", resolved_folder="Finance"
        )

        write_calls = 0
        orig_execute_write = db.worker.execute_write

        def _counting_write(fn):
            nonlocal write_calls
            write_calls += 1
            return orig_execute_write(fn)

        with patch.object(db.worker, "execute_write", side_effect=_counting_write):
            res = dismiss_review_queue_items(
                db, [int(it1["id"]), int(it2["id"]), int(it3["id"]), 999999]
            )

        assert write_calls == 1
        assert res["ok"] is False
        assert res["dismissed_ids"] == [int(it1["id"]), int(it2["id"])]
        assert res["failed_ids"] == [int(it3["id"]), 999999]
        assert db.get_review_queue_item(int(it1["id"]))["status"] == "dismissed"
        assert db.get_review_queue_item(int(it2["id"]))["status"] == "dismissed"
        assert db.get_review_queue_item(int(it3["id"]))["status"] == "approved"
        assert f1.is_file() and f2.is_file() and f3.is_file()
    finally:
        lease.close()


def test_approve_review_queue_item_commits_atomically_and_includes_item_id(
    tmp_path: Path, monkeypatch
):
    """approve_review_queue_item commits via commit_review_queue_approvals_batch and includes item_id on dry-run and errors."""
    monkeypatch.setenv("AUTOSORTER_APP_DIR", str(tmp_path / "app_dir"))
    ws = tmp_path / "workspace"
    ws.mkdir()
    doc = ws / "atomic_doc.txt"
    doc.write_text("Atomic approval content", encoding="utf-8")

    db_path = tmp_path / "single_atomic.db"
    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    lease = acquire_services(db_path=str(db_path))
    try:
        db = lease.db
        item, _ = db.upsert_review_queue_item(
            str(ws),
            "atomic_doc.txt",
            compute_review_file_hash(str(doc)),
            suggested_folder="Finance",
            ambiguity_reason="low_similarity_outlier",
            confidence=0.33,
        )
        iid = int(item["id"])

        # Dry-run includes item_id and leaves file/DB untouched
        dry_res = approve_review_queue_item(db, iid, settings=settings, dry_run=True)
        assert dry_res["ok"] is True
        assert dry_res["dry_run"] is True
        assert dry_res["item_id"] == iid
        assert doc.is_file()

        # Missing-item error includes item_id
        missing_res = approve_review_queue_item(db, 999999, settings=settings)
        assert missing_res["ok"] is False
        assert missing_res["item_id"] == 999999

        # Execution error includes item_id
        with patch.object(
            AppSession,
            "execute_moves",
            return_value={"error": "simulated move error"},
        ):
            err_res = approve_review_queue_item(db, iid, settings=settings)
        assert err_res["ok"] is False
        assert err_res["item_id"] == iid
        assert "simulated move error" in err_res["error"]

        # Normal approval commits atomically through commit_review_queue_approvals_batch
        with patch.object(
            db,
            "commit_review_queue_approvals_batch",
            wraps=db.commit_review_queue_approvals_batch,
        ) as mock_commit_batch:
            res = approve_review_queue_item(db, iid, settings=settings)

        assert res["ok"] is True
        assert res["item_id"] == iid
        assert mock_commit_batch.call_count == 1
        assert (ws / "Finance" / "atomic_doc.txt").is_file()
        assert db.get_review_queue_item(iid)["status"] == "approved"
    finally:
        lease.close()


def test_approve_review_queue_item_mock_fallback_db_uses_resolved_folder(
    tmp_path: Path, monkeypatch
):
    """approve_review_queue_item falls back cleanly on mock DBs without batch methods and passes resolved_folder."""
    monkeypatch.setenv("AUTOSORTER_APP_DIR", str(tmp_path / "app_dir"))
    ws = tmp_path / "workspace"
    ws.mkdir()
    doc = ws / "fallback_doc.txt"
    doc.write_text("Fallback DB content", encoding="utf-8")
    file_hash = compute_review_file_hash(str(doc))

    class _FallbackReviewDB:
        def __init__(self, db_path: Path) -> None:
            self.db_path = str(db_path)
            self.target_calls: list[tuple[str, str, str]] = []
            self.path_calls: list[tuple[str, str, str]] = []
            self.status_calls: list[tuple[int, str, str | None]] = []
            self._row: dict[str, object] = {
                "id": 7,
                "base_dir": str(ws),
                "source_path": "fallback_doc.txt",
                "file_hash": file_hash,
                "suggested_folder": "Archive/2026",
                "status": "pending",
            }

        def get_review_queue_item(self, item_id: int):
            return dict(self._row) if item_id == 7 else None

        def set_user_verified_target(
            self, base_dir: str, fhash: str, folder: str
        ) -> None:
            self.target_calls.append((base_dir, fhash, folder))

        def set_user_verified_target_path(
            self, base_dir: str, filepath: str, folder: str
        ) -> None:
            self.path_calls.append((base_dir, filepath, folder))

        def update_review_queue_status(
            self, item_id: int, status: str, resolved_folder: str | None = None
        ):
            self.status_calls.append((item_id, status, resolved_folder))
            self._row["status"] = status
            self._row["resolved_folder"] = resolved_folder
            return dict(self._row)

    mock_db = _FallbackReviewDB(tmp_path / "fallback.db")
    settings = AppSettings(filepath=str(tmp_path / "settings.json"))

    def _legacy_execute_moves(self, _move_plan, force=False):
        assert force is True
        dest_dir = ws / "Archive" / "2026"
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest_file = dest_dir / "fallback_doc.txt"
        doc.replace(dest_file)
        return {
            "session_id": "sess-fallback",
            "audit_report": {
                "records": [
                    {
                        "relative_source": "fallback_doc.txt",
                        "source_path": str(doc),
                        "relative_destination": "Archive/2026/fallback_doc.txt",
                        "destination_path": str(dest_file),
                        "status": "VERIFIED_PASS",
                        "error": "",
                    }
                ]
            },
        }

    with patch.object(AppSession, "execute_moves", _legacy_execute_moves):
        res = approve_review_queue_item(mock_db, 7, settings=settings)

    assert res["ok"] is True
    assert res["item_id"] == 7
    assert res["destination_folder"] == "Archive/2026"
    assert mock_db.target_calls == [(str(ws), file_hash, "Archive/2026")]
    assert mock_db.path_calls == [
        (str(ws), "Archive/2026/fallback_doc.txt", "Archive/2026")
    ]
    assert mock_db.status_calls == [(7, "approved", "Archive/2026")]
    assert res["item"]["status"] == "approved"


def test_dismiss_review_queue_item_uses_batch_and_fallback_without_recursion(
    tmp_path: Path, monkeypatch
):
    """dismiss_review_queue_item uses dismiss_review_queue_items_batch when present and falls back cleanly on mock DBs."""
    from app.core.pipeline import dismiss_review_queue_items

    monkeypatch.setenv("AUTOSORTER_APP_DIR", str(tmp_path / "app_dir"))
    ws = tmp_path / "workspace"
    ws.mkdir()
    doc = ws / "dismiss_batch.txt"
    doc.write_text("Dismiss me", encoding="utf-8")

    # 1. Real DB path uses dismiss_review_queue_items_batch
    lease = acquire_services(db_path=str(tmp_path / "dismiss_single_batch.db"))
    try:
        db = lease.db
        item, _ = db.upsert_review_queue_item(
            str(ws),
            "dismiss_batch.txt",
            compute_review_file_hash(str(doc)),
            suggested_folder="Finance",
            ambiguity_reason="low_similarity_outlier",
            confidence=0.25,
        )
        iid = int(item["id"])

        with patch.object(
            db,
            "dismiss_review_queue_items_batch",
            wraps=db.dismiss_review_queue_items_batch,
        ) as mock_dismiss_batch:
            res = dismiss_review_queue_item(db, iid)
            assert res["ok"] is True
            assert res["item_id"] == iid
            assert res["item"]["status"] == "dismissed"
            assert mock_dismiss_batch.call_count == 1

            # Already dismissed -> non-pending error with item_id
            again = dismiss_review_queue_item(db, iid)
            assert again["ok"] is False
            assert again["item_id"] == iid
            assert "already 'dismissed'" in again["error"]
            assert mock_dismiss_batch.call_count == 2

            # Missing item -> not found error with item_id
            missing = dismiss_review_queue_item(db, 999999)
            assert missing["ok"] is False
            assert missing["item_id"] == 999999
            assert "was not found" in missing["error"]
    finally:
        lease.close()

    # 2. Mock DB lacking dismiss_review_queue_items_batch falls back without recursion
    class _FallbackDismissDB:
        def __init__(self) -> None:
            self.rows: dict[int, dict[str, object]] = {
                1: {"id": 1, "status": "pending", "source_path": "a.txt"},
                2: {"id": 2, "status": "approved", "source_path": "b.txt"},
            }

        def get_review_queue_item(self, item_id: int):
            row = self.rows.get(item_id)
            return dict(row) if row is not None else None

        def update_review_queue_status(self, item_id: int, status: str):
            self.rows[item_id]["status"] = status
            return dict(self.rows[item_id])

    mock_db = _FallbackDismissDB()

    single_ok = dismiss_review_queue_item(mock_db, 1)
    assert single_ok["ok"] is True
    assert single_ok["item_id"] == 1
    assert single_ok["item"]["status"] == "dismissed"

    single_non_pending = dismiss_review_queue_item(mock_db, 2)
    assert single_non_pending["ok"] is False
    assert single_non_pending["item_id"] == 2
    assert "already 'approved'" in single_non_pending["error"]

    single_missing = dismiss_review_queue_item(mock_db, 404)
    assert single_missing["ok"] is False
    assert single_missing["item_id"] == 404
    assert "was not found" in single_missing["error"]

    # Batch call against the same mock DB also succeeds without recursion
    mock_db.rows[3] = {"id": 3, "status": "pending", "source_path": "c.txt"}
    batch_res = dismiss_review_queue_items(mock_db, [3, 2, 404])
    assert batch_res["ok"] is False
    assert batch_res["dismissed_ids"] == [3]
    assert batch_res["failed_ids"] == [2, 404]
    assert [r["item_id"] for r in batch_res["results"]] == [3, 2, 404]
