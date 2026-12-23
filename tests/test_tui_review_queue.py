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
                "approved_ids": [1],
                "quarantined_ids": [1],
                "quarantined_messages": [
                    "Compliance hold redirected item to _Compliance_Quarantine."
                ],
                "failed_ids": [],
                "errors": [],
                "results": [],
                "approved_count": 1,
                "session_ids": [],
            }

        app = _ReviewModalTestApp(db=db, base_dir=str(ws), settings=settings)
        with patch(
            "app.ui.modals.review_queue.approve_review_queue_items",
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
                assert modal.is_busy is True
                assert approve_btn.disabled is True
                assert dismiss_btn.disabled is True

                release.set()
                await settle_tui(app, pilot)

                assert modal._in_flight is False
                assert modal.is_busy is False
                assert approve_btn.disabled is False
                assert dismiss_btn.disabled is False
    finally:
        lease.close()


@pytest.mark.anyio
async def test_tui_review_queue_clears_folder_input_preserves_cursor_and_opens_preview(
    tmp_path: Path, monkeypatch
):
    """Sequential approvals clear #review-folder-input, Space preserves cursor row, and Preview opens read-only modal."""
    from app.ui.modals.reports import ExtractionPreviewModal

    monkeypatch.setenv("AUTOSORTER_APP_DIR", str(tmp_path / "app_dir"))
    ws = tmp_path / "workspace"
    ws.mkdir()
    doc_a = ws / "item_a.txt"
    doc_a.write_text("Invoice alpha details", encoding="utf-8")
    doc_b = ws / "item_b.txt"
    doc_b.write_text("Contract beta details", encoding="utf-8")

    db_path = tmp_path / "tui_triage_hardening.db"
    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    lease = acquire_services(db_path=str(db_path))
    try:
        db = lease.db
        db.upsert_review_queue_item(
            str(ws),
            "item_a.txt",
            compute_review_file_hash(str(doc_a)),
            suggested_folder="General",
            ambiguity_reason="low_similarity_outlier",
            confidence=0.25,
        )
        db.upsert_review_queue_item(
            str(ws),
            "item_b.txt",
            compute_review_file_hash(str(doc_b)),
            suggested_folder="Legal/Contracts",
            ambiguity_reason="low_cohesion_cluster",
            confidence=0.41,
        )

        app = _ReviewModalTestApp(db=db, base_dir=str(ws), settings=settings)
        async with app.run_test(size=(120, 40)) as pilot:
            await settle_tui(app, pilot)
            modal = app.screen
            assert isinstance(modal, ReviewQueueModal)

            table = modal.query_one("#review-queue-table", DataTable)
            assert table.row_count == 2

            # Move cursor to row 1 and press Space -> cursor stays on row 1
            table.focus()
            table.move_cursor(row=1)
            await pilot.pause()
            assert table.cursor_row == 1
            await pilot.press("space")
            await pilot.pause()
            assert table.cursor_row == 1
            assert len(modal._selected_ids) == 1

            # Untoggle row 1 and test read-only ExtractionPreviewModal
            await pilot.press("space")
            await pilot.pause()
            assert table.cursor_row == 1
            assert len(modal._selected_ids) == 0

            modal.query_one("#btn-review-preview", Button).press()
            await settle_tui(app, pilot)
            assert isinstance(app.screen, ExtractionPreviewModal)
            assert app.screen.read_only is True
            app.pop_screen()
            await settle_tui(app, pilot)
            assert isinstance(app.screen, ReviewQueueModal)

            # Move back to row 0 (item_a.txt), set custom folder, approve
            table.move_cursor(row=0)
            await pilot.pause()
            folder_inp = modal.query_one("#review-folder-input", Input)
            folder_inp.value = "Finance/Invoices"
            modal.query_one("#btn-review-approve", Button).press()
            await settle_tui(app, pilot)

            assert (ws / "Finance" / "Invoices" / "item_a.txt").is_file()
            # Input MUST be cleared so item_b uses its own suggested_folder
            assert folder_inp.value == ""

            # Approve item_b without typing a custom folder -> routes to Legal/Contracts
            modal.query_one("#btn-review-approve", Button).press()
            await settle_tui(app, pilot)

            assert (ws / "Legal" / "Contracts" / "item_b.txt").is_file()
            assert not (ws / "Finance" / "Invoices" / "item_b.txt").exists()
    finally:
        lease.close()


@pytest.mark.anyio
async def test_tui_review_queue_surfaces_all_bulk_errors_and_warns_non_pending(
    tmp_path: Path, monkeypatch
):
    """ReviewQueueModal surfaces all bulk errors (not just errors[0]) and warns on non-pending clicks."""
    from textual.widgets import Select

    monkeypatch.setenv("AUTOSORTER_APP_DIR", str(tmp_path / "app_dir"))
    ws = tmp_path / "workspace"
    ws.mkdir()
    doc1 = ws / "err1.txt"
    doc1.write_text("One", encoding="utf-8")
    doc2 = ws / "err2.txt"
    doc2.write_text("Two", encoding="utf-8")

    db_path = tmp_path / "tui_errors.db"
    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    lease = acquire_services(db_path=str(db_path))
    try:
        db = lease.db
        it1, _ = db.upsert_review_queue_item(
            str(ws),
            "err1.txt",
            compute_review_file_hash(str(doc1)),
            suggested_folder="Finance",
            ambiguity_reason="low_similarity_outlier",
            confidence=0.2,
        )
        it2, _ = db.upsert_review_queue_item(
            str(ws),
            "err2.txt",
            compute_review_file_hash(str(doc2)),
            suggested_folder="Legal",
            ambiguity_reason="low_cohesion_cluster",
            confidence=0.2,
        )

        notifications: list[tuple[str, str]] = []

        app = _ReviewModalTestApp(db=db, base_dir=str(ws), settings=settings)
        async with app.run_test(size=(120, 40)) as pilot:
            await settle_tui(app, pilot)
            modal = app.screen
            assert isinstance(modal, ReviewQueueModal)

            orig_notify = modal.notify

            def _capture_notify(message: str, **kwargs) -> None:
                notifications.append((str(message), str(kwargs.get("severity", ""))))
                orig_notify(message, **kwargs)

            monkeypatch.setattr(modal, "notify", _capture_notify)

            # Bulk approve with two distinct failures -> BOTH errors must appear
            modal._selected_ids = {int(it1["id"]), int(it2["id"])}
            modal._render_table()
            await pilot.pause()

            with patch(
                "app.ui.modals.review_queue.approve_review_queue_items",
                return_value={
                    "ok": False,
                    "approved_ids": [],
                    "quarantined_ids": [],
                    "quarantined_messages": [],
                    "failed_ids": [int(it1["id"]), int(it2["id"])],
                    "errors": ["First failure reason", "Second failure reason"],
                    "results": [],
                    "approved_count": 0,
                    "session_ids": [],
                },
            ):
                modal.query_one("#btn-review-approve", Button).press()
                await settle_tui(app, pilot)

            err_messages = [m for m, sev in notifications if sev == "error"]
            assert any(
                "First failure reason" in m and "Second failure reason" in m
                for m in err_messages
            )

            # Mark item 1 dismissed, switch filter to 'dismissed', click Approve & Dismiss -> warning
            db.update_review_queue_status(it1["id"], "dismissed")
            modal._selected_ids.clear()
            sel = modal.query_one("#review-status-filter", Select)
            sel.value = "dismissed"
            await settle_tui(app, pilot)

            notifications.clear()
            modal.query_one("#btn-review-approve", Button).press()
            await pilot.pause()
            assert any(
                sev == "warning" and "not pending" in m.lower()
                for m, sev in notifications
            )

            notifications.clear()
            modal.query_one("#btn-review-dismiss", Button).press()
            await pilot.pause()
            assert any(
                sev == "warning" and "not pending" in m.lower()
                for m, sev in notifications
            )
    finally:
        lease.close()


@pytest.mark.anyio
async def test_tui_settings_modal_exposes_and_persists_ambiguous_routing_policy(
    tmp_path: Path, monkeypatch
):
    """SettingsModal displays AMBIGUOUS_ROUTING_POLICY options and returns updated policy on save."""
    from textual.widgets import Select

    from app.ui.modals.settings import SettingsModal

    monkeypatch.setenv("AUTOSORTER_APP_DIR", str(tmp_path / "app_dir"))
    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    settings.AMBIGUOUS_ROUTING_POLICY = "hold_in_place"

    saved_results: list[dict | None] = []

    class _SettingsHostApp(App[None]):
        def compose(self) -> ComposeResult:
            yield Static("Host", id="host-root")

        def on_mount(self) -> None:
            self.push_screen(
                SettingsModal(settings),
                callback=lambda res: saved_results.append(res),
            )

    app = _SettingsHostApp()
    async with app.run_test(size=(120, 40)) as pilot:
        await settle_tui(app, pilot)
        modal = app.screen
        assert isinstance(modal, SettingsModal)

        sel = modal.query_one("#select-ambiguous-routing-policy", Select)
        option_vals = [val for _lbl, val in sel._options if val != Select.NULL]
        assert "hold_in_place" in option_vals
        assert "prompt" in option_vals
        assert "move_to_folder" in option_vals
        assert sel.value == "hold_in_place"

        sel.value = "prompt"
        await pilot.pause()
        modal.query_one("#btn-save", Button).press()
        await settle_tui(app, pilot)

        assert saved_results and isinstance(saved_results[0], dict)
        assert saved_results[0]["AMBIGUOUS_ROUTING_POLICY"] == "prompt"


def test_tree_view_shows_held_for_review_badge_under_hold_policy(tmp_path: Path):
    """TreeViewMixin._build_tree_nodes adds [HELD FOR REVIEW] under hold_in_place and omits it under move_to_folder."""
    from typing import Any, cast

    from app.ui.mixins.tree_view import TreeViewMixin

    class _FakeTreeNode:
        def __init__(self, label: str = "root", data: dict[str, Any] | None = None):
            self.label = label
            self.data: dict[str, Any] = data if data is not None else {}
            self.children: list[_FakeTreeNode] = []

        def add_leaf(
            self, label: Any, data: dict[str, Any] | None = None
        ) -> _FakeTreeNode:
            child = _FakeTreeNode(str(label), data=data)
            self.children.append(child)
            return child

        def add(
            self,
            label: Any,
            data: dict[str, Any] | None = None,
            expand: bool = False,
        ) -> _FakeTreeNode:
            child = _FakeTreeNode(str(label), data=data)
            self.children.append(child)
            return child

    class _TreeHost(TreeViewMixin):
        def __init__(self, settings: AppSettings, base_dir: str) -> None:
            self.settings = settings
            self.base_dir = base_dir
            self.locked_files: set[str] = set()
            self._ratings_cache: dict[str, str] = {}
            self.excluded_paths: set[str] = set()
            self.selected_paths: set[str] = set()
            self.simulation_results: dict[str, Any] = {}
            self._tree_expansion_memory: dict[str, bool] | None = {}
            self._visual_anchor = None
            self._visual_active = False

    def _run_build(policy: str) -> _FakeTreeNode:
        settings = AppSettings(filepath=str(tmp_path / f"settings_{policy}.json"))
        settings.AMBIGUOUS_ROUTING_POLICY = policy
        host: Any = _TreeHost(settings=settings, base_dir=str(tmp_path))
        root = _FakeTreeNode("root")
        node_dict: dict[str, Any] = {
            "outlier.txt": {
                "__type__": "file",
                "relative_source": "outlier.txt",
                "source_path": str(tmp_path / "outlier.txt"),
                "requires_review": True,
                "ambiguity_reason": "low_similarity_outlier",
            }
        }
        host._build_tree_nodes(
            node_dict,
            cast(Any, root),
            "Review Required",
        )
        return root

    root_hold = _run_build("hold_in_place")
    assert len(root_hold.children) == 1
    assert "[HELD FOR REVIEW]" in root_hold.children[0].label
    assert root_hold.children[0].data["is_held_for_review"] is True

    root_legacy = _run_build("move_to_folder")
    assert len(root_legacy.children) == 1
    assert "[HELD FOR REVIEW]" not in root_legacy.children[0].label
    assert root_legacy.children[0].data["is_held_for_review"] is False


@pytest.mark.anyio
async def test_tui_review_queue_batched_approval_single_session_and_partial_failures(
    tmp_path: Path, monkeypatch
):
    """Bulk approve executes one AppSession.execute_moves batch per workspace and keeps invalid/stale items pending."""
    from app.core.session import AppSession

    monkeypatch.setenv("AUTOSORTER_APP_DIR", str(tmp_path / "app_dir"))
    ws = tmp_path / "workspace"
    ws.mkdir()
    valid_a = ws / "valid_a.txt"
    valid_a.write_text("Valid invoice alpha", encoding="utf-8")
    valid_b = ws / "valid_b.txt"
    valid_b.write_text("Valid receipt beta", encoding="utf-8")
    stale_c = ws / "stale_c.txt"
    stale_c.write_text("Original content", encoding="utf-8")
    no_folder_d = ws / "no_folder_d.txt"
    no_folder_d.write_text("No suggested folder", encoding="utf-8")

    db_path = tmp_path / "tui_batch_approve.db"
    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    lease = acquire_services(db_path=str(db_path))
    try:
        db = lease.db
        it_a, _ = db.upsert_review_queue_item(
            str(ws),
            "valid_a.txt",
            compute_review_file_hash(str(valid_a)),
            suggested_folder="Finance/Invoices",
            ambiguity_reason="low_similarity_outlier",
            confidence=0.35,
        )
        it_b, _ = db.upsert_review_queue_item(
            str(ws),
            "valid_b.txt",
            compute_review_file_hash(str(valid_b)),
            suggested_folder="Finance/Receipts",
            ambiguity_reason="low_similarity_outlier",
            confidence=0.36,
        )
        it_c, _ = db.upsert_review_queue_item(
            str(ws),
            "stale_c.txt",
            compute_review_file_hash(str(stale_c)),
            suggested_folder="Finance/Stale",
            ambiguity_reason="low_cohesion_cluster",
            confidence=0.22,
        )
        it_d, _ = db.upsert_review_queue_item(
            str(ws),
            "no_folder_d.txt",
            compute_review_file_hash(str(no_folder_d)),
            suggested_folder=None,
            ambiguity_reason="unsupported_fallback",
            confidence=0.0,
        )
        # Modify stale_c externally after queueing
        stale_c.write_text("Externally modified content!", encoding="utf-8")

        execute_calls = 0
        orig_execute_moves = AppSession.execute_moves

        def _counting_execute_moves(self, *args, **kwargs):
            nonlocal execute_calls
            execute_calls += 1
            return orig_execute_moves(self, *args, **kwargs)

        notifications: list[tuple[str, str]] = []
        app = _ReviewModalTestApp(db=db, base_dir=str(ws), settings=settings)
        with patch.object(AppSession, "execute_moves", _counting_execute_moves):
            async with app.run_test(size=(120, 40)) as pilot:
                await settle_tui(app, pilot)
                modal = app.screen
                assert isinstance(modal, ReviewQueueModal)

                orig_notify = modal.notify

                def _capture_notify(message: str, **kwargs) -> None:
                    notifications.append(
                        (str(message), str(kwargs.get("severity", "")))
                    )
                    orig_notify(message, **kwargs)

                monkeypatch.setattr(modal, "notify", _capture_notify)

                modal._selected_ids = {
                    int(it_a["id"]),
                    int(it_b["id"]),
                    int(it_c["id"]),
                    int(it_d["id"]),
                }
                modal._render_table()
                await pilot.pause()

                modal.query_one("#btn-review-approve", Button).press()
                await settle_tui(app, pilot)

                assert execute_calls == 1
                assert modal.is_busy is False
                assert modal._in_flight is False
                assert modal.query_one("#btn-review-approve", Button).disabled is False

                assert (ws / "Finance" / "Invoices" / "valid_a.txt").is_file()
                assert (ws / "Finance" / "Receipts" / "valid_b.txt").is_file()
                assert stale_c.is_file()
                assert no_folder_d.is_file()

                assert db.get_review_queue_item(int(it_a["id"]))["status"] == "approved"
                assert db.get_review_queue_item(int(it_b["id"]))["status"] == "approved"
                assert db.get_review_queue_item(int(it_c["id"]))["status"] == "pending"
                assert db.get_review_queue_item(int(it_d["id"]))["status"] == "pending"

                table = modal.query_one("#review-queue-table", DataTable)
                assert table.row_count == 2
                assert any(sev == "error" for _m, sev in notifications)
                assert any(
                    sev == "information" and "2 item(s)" in m
                    for m, sev in notifications
                )
    finally:
        lease.close()


@pytest.mark.anyio
async def test_tui_review_queue_close_modal_while_worker_in_flight_no_error(
    tmp_path: Path, monkeypatch
):
    """Closing ReviewQueueModal while a background worker finishes does not raise ScreenError or NoMatches."""
    monkeypatch.setenv("AUTOSORTER_APP_DIR", str(tmp_path / "app_dir"))
    ws = tmp_path / "workspace"
    ws.mkdir()
    doc = ws / "closing_item.txt"
    doc.write_text("Close mid-flight test", encoding="utf-8")

    db_path = tmp_path / "tui_close_mid_worker.db"
    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    lease = acquire_services(db_path=str(db_path))
    try:
        db = lease.db
        db.upsert_review_queue_item(
            str(ws),
            "closing_item.txt",
            compute_review_file_hash(str(doc)),
            suggested_folder="Finance",
            ambiguity_reason="low_similarity_outlier",
            confidence=0.3,
        )

        started = threading.Event()
        release = threading.Event()
        finished = threading.Event()

        def _slow_batch_approve(*_args, **_kwargs):
            started.set()
            release.wait(timeout=5.0)
            finished.set()
            return {
                "ok": True,
                "approved_ids": [1],
                "quarantined_ids": [],
                "quarantined_messages": [],
                "failed_ids": [],
                "errors": [],
                "results": [],
                "approved_count": 1,
                "session_ids": [],
            }

        app = _ReviewModalTestApp(db=db, base_dir=str(ws), settings=settings)
        with patch(
            "app.ui.modals.review_queue.approve_review_queue_items",
            side_effect=_slow_batch_approve,
        ):
            async with app.run_test(size=(120, 40)) as pilot:
                await settle_tui(app, pilot)
                modal = app.screen
                assert isinstance(modal, ReviewQueueModal)

                modal.query_one("#btn-review-approve", Button).press()
                await pilot.pause()
                assert started.wait(timeout=3.0)

                # Close modal before worker completes
                modal.action_close_modal()
                await pilot.pause()
                assert not isinstance(app.screen, ReviewQueueModal)

                # Allow worker to finish and attempt UI callback dispatch
                release.set()
                assert finished.wait(timeout=3.0)
                await settle_tui(app, pilot)
    finally:
        lease.close()


@pytest.mark.anyio
async def test_tui_review_queue_bulk_dismiss_single_transaction(
    tmp_path: Path, monkeypatch
):
    """Bulk dismissing selected items executes in a single SQLite write transaction off the UI thread."""
    monkeypatch.setenv("AUTOSORTER_APP_DIR", str(tmp_path / "app_dir"))
    ws = tmp_path / "workspace"
    ws.mkdir()

    db_path = tmp_path / "tui_bulk_dismiss.db"
    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    lease = acquire_services(db_path=str(db_path))
    try:
        db = lease.db
        item_ids: set[int] = set()
        for idx in range(25):
            fp = ws / f"item_{idx:03d}.bin"
            fp.write_bytes(f"payload-{idx}".encode())
            row, _ = db.upsert_review_queue_item(
                str(ws),
                fp.name,
                compute_review_file_hash(str(fp)),
                suggested_folder=None,
                ambiguity_reason="unsupported_fallback",
                confidence=0.0,
            )
            item_ids.add(int(row["id"]))

        write_calls = 0
        orig_execute_write = db.worker.execute_write

        def _counting_write(fn):
            nonlocal write_calls
            write_calls += 1
            return orig_execute_write(fn)

        app = _ReviewModalTestApp(db=db, base_dir=str(ws), settings=settings)
        async with app.run_test(size=(120, 40)) as pilot:
            await settle_tui(app, pilot)
            modal = app.screen
            assert isinstance(modal, ReviewQueueModal)

            modal._selected_ids = set(item_ids)
            modal._render_table()
            await pilot.pause()

            with patch.object(db.worker, "execute_write", side_effect=_counting_write):
                modal.query_one("#btn-review-dismiss", Button).press()
                await settle_tui(app, pilot)

            assert write_calls == 1
            assert db.count_pending_review_items(str(ws)) == 0
            assert (
                len(db.list_review_queue_items(base_dir=str(ws), status="dismissed"))
                == 25
            )
            assert modal.is_busy is False
            assert modal._in_flight is False
    finally:
        lease.close()
