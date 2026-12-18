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
