"""TUI tests for ReviewQueueModal filtering, inspection, approval, and bulk dismissal."""

from __future__ import annotations

import threading
from pathlib import Path
from unittest.mock import patch

import pytest
from textual.app import App, ComposeResult
from textual.widgets import Button, DataTable, Input, Static

from app.config import AppSettings
from app.core.pipeline import compute_review_file_hash
from app.core.services import acquire_services
from app.ui.modals.review_queue import ReviewQueueModal
from tests.conftest import settle_tui


class _ReviewModalTestApp(App[None]):
    def __init__(self, db, base_dir: str, settings: AppSettings) -> None:
        super().__init__()
        self._db = db
        self._base_dir = base_dir
        self._settings = settings

    def compose(self) -> ComposeResult:
        yield Static("Host", id="host-root")

    def on_mount(self) -> None:
        self.push_screen(
            ReviewQueueModal(
                db=self._db,
                base_dir=self._base_dir,
                runtime_settings=self._settings,
            )
        )


@pytest.mark.anyio
async def test_tui_review_queue_modal_filter_approve_and_bulk_dismiss(
    tmp_path: Path, monkeypatch
):
    """ReviewQueueModal filters items, displays ambiguity reasons, approves moves, and bulk-dismisses items."""
    monkeypatch.setenv("AUTOSORTER_APP_DIR", str(tmp_path / "app_dir"))
    ws = tmp_path / "workspace"
    ws.mkdir()
    f1 = ws / "alpha_outlier.txt"
    f1.write_text("Alpha invoice", encoding="utf-8")
    f2 = ws / "beta_unknown.bin"
    f2.write_bytes(b"\x01\x02")
    f3 = ws / "gamma_unknown.bin"
    f3.write_bytes(b"\x03\x04")

    db_path = tmp_path / "tui_review.db"
    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    lease = acquire_services(db_path=str(db_path))
    try:
        db = lease.db
        db.upsert_review_queue_item(
            str(ws),
            "alpha_outlier.txt",
            compute_review_file_hash(str(f1)),
            suggested_folder="Finance",
            ambiguity_reason="low_similarity_outlier",
            confidence=0.29,
            clustering_backend="tfidf_fallback",
            fallback_reason="ONNX runtime unavailable",
            routed_by="clustering",
            routing_match="invoice, alpha",
        )
        it2, _ = db.upsert_review_queue_item(
            str(ws),
            "beta_unknown.bin",
            compute_review_file_hash(str(f2)),
            suggested_folder=None,
            ambiguity_reason="unsupported_fallback",
            confidence=0.0,
        )
        it3, _ = db.upsert_review_queue_item(
            str(ws),
            "gamma_unknown.bin",
            compute_review_file_hash(str(f3)),
            suggested_folder=None,
            ambiguity_reason="low_cohesion_cluster",
            confidence=0.12,
        )

        app = _ReviewModalTestApp(db=db, base_dir=str(ws), settings=settings)
        async with app.run_test(size=(120, 40)) as pilot:
            await settle_tui(app, pilot)
            modal = app.screen
            assert isinstance(modal, ReviewQueueModal)

            table = modal.query_one("#review-queue-table", DataTable)
            assert table.row_count == 3

            # Filter by provenance (clustering_backend / fallback_reason)
            search_inp = modal.query_one("#review-search-input", Input)
            search_inp.value = "tfidf_fallback"
            await pilot.pause()
            assert table.row_count == 1

            # Inspect detail panel includes routing provenance
            detail = modal.query_one("#review-detail-panel", Static)
            rendered = str(detail.render())
            assert "alpha_outlier.txt" in rendered
            assert "low_similarity_outlier" in rendered
            assert "tfidf_fallback" in rendered
            assert "ONNX runtime unavailable" in rendered
            assert "invoice, alpha" in rendered

            # Pick destination folder and approve
            folder_inp = modal.query_one("#review-folder-input", Input)
            folder_inp.value = "Accounting/2026"
            modal.query_one("#btn-review-approve", Button).press()
            await settle_tui(app, pilot)

            assert (ws / "Accounting" / "2026" / "alpha_outlier.txt").is_file()
            assert not f1.exists()
            assert table.row_count == 0

            # Clear search filter -> 2 remaining pending items
            search_inp.value = ""
            await pilot.pause()
            assert table.row_count == 2

            # Bulk select both remaining items and dismiss
            modal._selected_ids = {int(it2["id"]), int(it3["id"])}
            modal._render_table()
            await pilot.pause()
            modal.query_one("#btn-review-dismiss", Button).press()
            await settle_tui(app, pilot)

            assert table.row_count == 0
            assert f2.is_file()
            assert f3.is_file()
            assert db.count_pending_review_items(str(ws)) == 0
            dismissed_items = db.list_review_queue_items(
                base_dir=str(ws), status="dismissed"
            )
            assert len(dismissed_items) == 2
    finally:
        lease.close()


@pytest.mark.anyio
async def test_tui_review_queue_workers_run_off_ui_thread_and_disable_controls(
    tmp_path: Path, monkeypatch
):
    """ReviewQueueModal bulk approve runs on a background thread and disables action controls while in-flight."""
    monkeypatch.setenv("AUTOSORTER_APP_DIR", str(tmp_path / "app_dir"))
    ws = tmp_path / "workspace"
    ws.mkdir()
    doc = ws / "slow_item.txt"
    doc.write_text("Worker test content", encoding="utf-8")

    db_path = tmp_path / "tui_worker.db"
    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    lease = acquire_services(db_path=str(db_path))
    try:
        db = lease.db
        db.upsert_review_queue_item(
            str(ws),
            "slow_item.txt",
            compute_review_file_hash(str(doc)),
            suggested_folder="Finance",
            ambiguity_reason="low_similarity_outlier",
            confidence=0.3,
        )

        ui_thread_id = threading.get_ident()
        started = threading.Event()
        release = threading.Event()
        worker_thread_ids: list[int] = []

        def _slow_approve(*_args, **_kwargs):
            worker_thread_ids.append(threading.get_ident())
            started.set()
            release.wait(timeout=5.0)
            return {
                "ok": True,
                "quarantined": True,
                "destination_folder": "_Compliance_Quarantine",
                "message": "Compliance hold redirected item to _Compliance_Quarantine.",
            }

        app = _ReviewModalTestApp(db=db, base_dir=str(ws), settings=settings)
        with patch(
            "app.ui.modals.review_queue.approve_review_queue_item",
            side_effect=_slow_approve,
        ):
            async with app.run_test(size=(120, 40)) as pilot:
                await settle_tui(app, pilot)
                modal = app.screen
                assert isinstance(modal, ReviewQueueModal)

                approve_btn = modal.query_one("#btn-review-approve", Button)
                dismiss_btn = modal.query_one("#btn-review-dismiss", Button)
                assert approve_btn.disabled is False
                assert dismiss_btn.disabled is False

                approve_btn.press()
                await pilot.pause()

                assert started.wait(timeout=3.0), (
                    "Background approve worker did not start"
                )
                assert worker_thread_ids
                assert worker_thread_ids[0] != ui_thread_id
                assert modal._in_flight is True
                assert approve_btn.disabled is True
                assert dismiss_btn.disabled is True

                release.set()
                await settle_tui(app, pilot)

                assert modal._in_flight is False
                assert approve_btn.disabled is False
                assert dismiss_btn.disabled is False
    finally:
        lease.close()
