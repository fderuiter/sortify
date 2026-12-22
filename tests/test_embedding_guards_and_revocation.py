"""Regression tests for fail-closed embedding guards and consent revocation stop."""

from __future__ import annotations

import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from app.config import AppSettings
from app.core.analyzer import IncrementalAnalyzer
from app.core.analyzer_strategies import GenerativeNamingStrategy
from app.core.consent import revoke_ai_consent_core
from app.core.db import Database
from app.core.db_worker import DBWorker
from app.core.model_registry import SharedModelRegistry
from app.core.semantic_embeddings import (
    ModelProperties,
    SemanticEmbeddingManager,
)

pytestmark = [
    pytest.mark.usefixtures("isolated_app_dir"),
]


def test_revoke_ai_consent_core_stops_active_reconstruction_and_leaves_zero_vectors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Revoking AI consent during active reconstruction stops the thread before scrubbing and leaves 0 vectors."""
    model_dir = tmp_path / "onnx_model"
    model_dir.mkdir()
    onnx_file = model_dir / "model.onnx"
    onnx_file.write_bytes(b"fake-onnx-model")

    monkeypatch.setattr(
        "app.core.downloader.resolve_default_model_dir", lambda: str(model_dir)
    )
    monkeypatch.setattr("app.core.downloader.is_readonly_bundle_dir", lambda _d: True)

    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    settings.AI_CONSENT_GRANTED = True
    settings.AI_ASSISTED_NAMING = True

    registry = SharedModelRegistry.get_instance()
    registry.bind_settings(settings)

    base_dir = str(tmp_path / "workspace")
    db_path = tmp_path / "revoke_reconstruct.db"
    worker = DBWorker()
    manager: SemanticEmbeddingManager | None = None
    try:
        db = Database(db_path, worker)
        db.upsert_documents(
            [
                (base_dir, f"doc_{i}.txt", f"hash_{i}", f"Sample document text {i}")
                for i in range(6)
            ]
        )

        with patch(
            "app.core.semantic_embeddings.get_active_model_properties",
            return_value=ModelProperties("sig_live", 4, "1.0.0", is_valid=True),
        ):
            manager = SemanticEmbeddingManager(
                db, model_path=str(onnx_file), bypass_validation=True
            )

        started = threading.Event()
        release = threading.Event()

        def slow_generate(_text: str | None) -> list[float]:
            started.set()
            release.wait(timeout=2.0)
            return [0.5, 0.5, 0.5, 0.5]

        with (
            patch.object(manager, "generate_embedding", side_effect=slow_generate),
            patch("app.core.semantic_embeddings.time.sleep"),
        ):
            manager.trigger_reconstruction(base_dir)
            assert started.wait(timeout=5.0)
            assert manager.is_reconstruction_active() is True

            # Release the worker while revocation stops and joins the thread before scrubbing.
            release.set()
            result = revoke_ai_consent_core(settings, db=db, async_purge=False)

            assert result.stopped_embeddings is True
            assert result.scrubbed_vectors is True
            assert manager.is_reconstruction_active() is False
            assert db.get_document_vectors_count() == 0

            # Give any stray background work a moment to prove nothing repopulates.
            time.sleep(0.05)
            assert db.get_document_vectors_count() == 0

            # Re-grant consent, re-trigger reconstruction, and verify a second revocation still tracks & stops it.
            settings.AI_CONSENT_GRANTED = True
            registry.bind_settings(settings)
            started.clear()
            release.clear()

            manager.trigger_reconstruction(base_dir)
            assert started.wait(timeout=5.0)
            release.set()
            second_result = revoke_ai_consent_core(settings, db=db, async_purge=False)

            assert second_result.stopped_embeddings is True
            assert manager.is_reconstruction_active() is False
            assert db.get_document_vectors_count() == 0
    finally:
        if manager is not None:
            manager.stop()
        registry.clear_cached_settings()
        worker.stop()


def test_is_mock_after_record_degraded_fallback_preserves_invalid_degraded_state(
    tmp_path: Path,
) -> None:
    """Calling is_mock after _record_degraded_fallback must keep is_model_valid=False and is_degraded=True."""
    onnx_file = tmp_path / "model.onnx"
    onnx_file.write_bytes(b"fake-onnx")

    db_path = tmp_path / "degraded_is_mock.db"
    worker = DBWorker()
    try:
        db = Database(db_path, worker)
        valid_props = ModelProperties("sig_valid", 4, "1.0.0", is_valid=True)
        with patch(
            "app.core.semantic_embeddings.get_active_model_properties",
            return_value=valid_props,
        ):
            manager = SemanticEmbeddingManager(
                db, model_path=str(onnx_file), bypass_validation=True
            )
            assert manager.is_model_valid is True
            assert manager.is_degraded is False
            assert manager.is_mock is False

            manager._record_degraded_fallback(error=RuntimeError("ONNX runtime crash"))
            assert manager.is_model_valid is False
            assert manager.is_degraded is True

            # Even though disk properties still report is_valid=True, is_mock must stay True
            # and must NOT reset is_model_valid back to True.
            assert manager.is_mock is True
            assert manager.is_model_valid is False
            assert manager.is_degraded is True
    finally:
        worker.stop()


def test_reconstruct_doc_batch_aborts_on_onnx_failure_and_persists_zero_vectors(
    tmp_path: Path,
) -> None:
    """_reconstruct_doc_batch aborts immediately when ONNX inference fails and writes 0 rows."""
    onnx_file = tmp_path / "model.onnx"
    onnx_file.write_bytes(b"fake-onnx")

    registry = SharedModelRegistry.get_instance()
    registry.bind_settings(SimpleNamespace(AI_CONSENT_GRANTED=True, MODEL_THREADS=2))

    base_dir = str(tmp_path / "workspace")
    db_path = tmp_path / "batch_abort.db"
    worker = DBWorker()
    try:
        db = Database(db_path, worker)
        docs = [
            ("a.txt", "First quarterly financial report"),
            ("b.txt", "Second quarterly financial report"),
        ]
        db.upsert_documents([(base_dir, fp, f"hash_{fp}", text) for fp, text in docs])

        with patch(
            "app.core.semantic_embeddings.get_active_model_properties",
            return_value=ModelProperties("sig_fail", 4, "1.0.0", is_valid=True),
        ):
            manager = SemanticEmbeddingManager(
                db, model_path=str(onnx_file), bypass_validation=True
            )

        with patch.object(
            manager,
            "_load_onnx_tokenizer_and_session",
            side_effect=RuntimeError("ONNX inference crashed"),
        ):
            ok = manager._reconstruct_doc_batch(base_dir, docs)

        assert ok is False
        assert manager.is_degraded is True
        assert manager.is_model_valid is False
        assert db.get_document_vectors_count() == 0

        # Subsequent trigger_reconstruction must also refuse to spawn while degraded.
        manager.trigger_reconstruction(base_dir)
        assert manager.is_reconstruction_active() is False
        assert db.get_document_vectors_count() == 0
    finally:
        registry.clear_cached_settings()
        worker.stop()


def test_historical_exemplar_matching_under_transient_onnx_failure_preserves_vectors_and_skips_reconstruction(
    tmp_path: Path,
) -> None:
    """Transient ONNX failure during historical matching must not delete vectors or trigger reconstruction."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "new_invoice.txt").write_text(
        "quarterly tax invoice statement payment due", encoding="utf-8"
    )
    onnx_file = tmp_path / "model.onnx"
    onnx_file.write_bytes(b"fake-onnx")

    registry = SharedModelRegistry.get_instance()
    registry.bind_settings(SimpleNamespace(AI_CONSENT_GRANTED=True, MODEL_THREADS=2))

    db_path = tmp_path / "hist_degraded.db"
    worker = DBWorker()
    analyzer: IncrementalAnalyzer | None = None
    try:
        db = Database(db_path, worker)
        base_dir = str(workspace)
        db.upsert_documents(
            [
                (
                    base_dir,
                    "old_invoice.txt",
                    "hist_hash_1",
                    "quarterly tax invoice statement payment due",
                ),
                (
                    base_dir,
                    "new_invoice.txt",
                    "new_hash_1",
                    "quarterly tax invoice statement payment due",
                ),
            ]
        )
        db.set_user_verified_target(base_dir, "hist_hash_1", "Taxes/Invoices")
        # Seed a valid historical vector that must NOT be deleted when ONNX degrades.
        db.upsert_document_vectors(
            base_dir,
            [("old_invoice.txt", [1.0, 0.0, 0.0, 0.0])],
            model_signature="sig_hist",
        )
        assert db.get_document_vectors_count() == 1

        with patch(
            "app.core.semantic_embeddings.get_active_model_properties",
            return_value=ModelProperties("sig_hist", 4, "1.0.0", is_valid=True),
        ):
            analyzer = IncrementalAnalyzer(
                max_folders=5,
                stop_words={"the"},
                db=db,
                model_path=str(onnx_file),
            )
            analyzer.embedding_manager.is_model_valid = True
            analyzer.embedding_manager.is_degraded = False
            analyzer.embedding_manager.dimensions = 4
            analyzer.embedding_manager.signature = "sig_hist"

            with (
                patch.object(
                    analyzer.embedding_manager,
                    "_load_onnx_tokenizer_and_session",
                    side_effect=RuntimeError("transient ONNX failure"),
                ),
                patch.object(
                    analyzer.embedding_manager, "trigger_reconstruction"
                ) as mock_trigger,
                patch.object(
                    db, "track_corrupted_vector", wraps=db.track_corrupted_vector
                ) as mock_track,
            ):
                plan = analyzer.generate_sorting_plan(base_dir)

            assert analyzer.embedding_manager.is_degraded is True
            mock_trigger.assert_not_called()
            mock_track.assert_not_called()
            # Existing valid historical vector must remain intact in SQLite.
            assert db.get_document_vector(base_dir, "old_invoice.txt") is not None
            assert db.get_document_vectors_count() == 1
            # Plan still completes via TF-IDF fallback.
            assert isinstance(plan, dict)
    finally:
        if analyzer is not None:
            analyzer.close()
        registry.clear_cached_settings()
        worker.stop()


def test_anchor_files_to_existing_folders_under_onnx_failure_clears_cache_and_uses_tfidf(
    tmp_path: Path,
) -> None:
    """Transient ONNX failure during folder anchoring clears stale cache, caches 0 fallback vectors, and uses TF-IDF."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "Invoices").mkdir()
    (workspace / "Recipes").mkdir()
    onnx_file = tmp_path / "model.onnx"
    onnx_file.write_bytes(b"fake-onnx")

    registry = SharedModelRegistry.get_instance()
    registry.bind_settings(SimpleNamespace(AI_CONSENT_GRANTED=True, MODEL_THREADS=2))

    db_path = tmp_path / "anchor_degraded.db"
    worker = DBWorker()
    analyzer: IncrementalAnalyzer | None = None
    try:
        db = Database(db_path, worker)
        base_dir = str(workspace)
        db.upsert_document(
            base_dir=base_dir,
            filepath="invoice_2026.txt",
            file_hash="inv_hash",
            extracted_text="invoice billing statement amount due",
        )
        # Seed a valid file vector so get_vectors_batch succeeds and degradation triggers in generate_embedding(fp).
        db.upsert_document_vectors(
            base_dir,
            [("invoice_2026.txt", [1.0, 0.0, 0.0, 0.0])],
            model_signature="sig_anchor",
        )

        with patch(
            "app.core.semantic_embeddings.get_active_model_properties",
            return_value=ModelProperties("sig_anchor", 4, "1.0.0", is_valid=True),
        ):
            analyzer = IncrementalAnalyzer(
                max_folders=5,
                stop_words={"the"},
                db=db,
                model_path=str(onnx_file),
            )
            analyzer.embedding_manager.is_model_valid = True
            analyzer.embedding_manager.is_degraded = False
            analyzer.embedding_manager.dimensions = 4
            analyzer.embedding_manager.signature = "sig_anchor"

            # Pre-populate a stale cache entry to verify it gets cleared on degradation.
            analyzer._folder_anchor_vec_cache = {
                (id(analyzer.embedding_manager), "stale"): [0.1, 0.2, 0.3, 0.4]
            }

            with patch.object(
                analyzer.embedding_manager,
                "_load_onnx_tokenizer_and_session",
                side_effect=RuntimeError("transient ONNX failure"),
            ):
                anchored, rem_files, _rem_docs = (
                    analyzer._anchor_files_to_existing_folders(
                        filenames=["invoice_2026.txt"],
                        documents=["invoice billing statement amount due"],
                        existing_folders=["Invoices", "Recipes"],
                        base_dir=base_dir,
                        dest_dir=base_dir,
                        is_rejected_fn=lambda _fn, _folder: False,
                    )
                )

            assert analyzer.embedding_manager.is_degraded is True
            assert analyzer._folder_anchor_vec_cache == {}
            assert len(anchored) == 1
            assert anchored[0][0] == "invoice_2026.txt"
            assert anchored[0][1] == "Invoices"
            assert rem_files == []
    finally:
        if analyzer is not None:
            analyzer.close()
        registry.clear_cached_settings()
        worker.stop()


def test_create_ready_embedding_manager_skips_degraded_manager(tmp_path: Path) -> None:
    """GenerativeNamingStrategy._create_ready_embedding_manager returns None when manager is degraded."""
    strategy = GenerativeNamingStrategy()
    fake_em = SimpleNamespace(
        is_mock=False,
        is_degraded=True,
        is_reconstruction_active=lambda: False,
    )
    with (
        patch.object(
            strategy, "_resolve_embedding_model_path", return_value=str(tmp_path)
        ),
        patch(
            "app.core.semantic_embeddings.SemanticEmbeddingManager",
            return_value=fake_em,
        ),
    ):
        assert strategy._create_ready_embedding_manager(MagicMock()) is None
