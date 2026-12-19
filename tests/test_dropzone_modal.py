"""Unit tests for DropZoneModal floating overlay and TUI integration."""

import os

import pytest
from textual.app import App
from textual.events import Paste
from textual.widgets import Button
from textual.worker import WorkerCancelled

from app.ui.tui import AutoSorterTUI, DropPlanConfirmModal, DropZoneModal


class DummySettings:
    """Dummy settings for testing DropZoneModal."""

    def __init__(self, tmp_path):
        self.MAX_QUEUE_CAPACITY = 100
        self.MAX_WORKERS = 2
        self.DEDUP_WINDOW = 0.1
        self.RECONCILIATION_INTERVAL = 60.0
        self.LOG_FILE = str(tmp_path / "test.log")
        self.CONFLICT_POLICY = "rename"
        self.MAX_FOLDERS = 10
        self.STOP_WORDS = set()
        self.AI_CONSENT_GRANTED = False
        self.KEYWORD_RULES: dict[str, str] = {}
        self.POLICIES = []
        self.PROTECTED_PATHS = [str(tmp_path / "protected")]
        self.IGNORED_EXTENSIONS = [".tmp"]
        self.SORTING_STRATEGY = "default"

    def load(self):
        pass


class ModalTestApp(App):
    """Test harness App for mounting DropZoneModal."""

    def __init__(self, settings, base_dir):
        super().__init__()
        self.settings = settings
        self.base_dir = base_dir

    def compose(self):
        from textual.widgets import Label

        yield Label("Base Screen")

    def on_mount(self) -> None:
        self.push_screen(DropZoneModal(settings=self.settings, base_dir=self.base_dir))


async def _wait_for(app, pilot, condition) -> None:
    """Let the drop workers run until ``condition()`` holds.

    The workers hand results to the UI with ``call_from_thread``, which
    blocks until the UI has applied them, so each round waits for running
    workers to finish rather than for a fixed time. That keeps a slow
    runner from timing out, while the round limit stops a broken flow
    from hanging the test.
    """
    for _ in range(50):
        await pilot.pause()
        for worker in list(app.workers):
            try:
                await worker.wait()
            except WorkerCancelled:
                # The execute worker dismisses its own screen once the
                # result is set, which cancels it: it has still finished.
                pass
        if condition():
            await pilot.pause()
            return
    pytest.fail("Drop flow never reached the expected state")


@pytest.mark.anyio
async def test_dropzone_modal_a11y_compliance(tmp_path):
    """Verify DropZoneModal satisfies WCAG 2.1 accessibility requirements."""
    settings = DummySettings(tmp_path)

    app = ModalTestApp(settings=settings, base_dir=str(tmp_path))
    async with app.run_test() as pilot:
        await pilot.pause()
        active_modal = app.screen
        assert isinstance(active_modal, DropZoneModal)
        audit = active_modal.audit_a11y_compliance()
        assert audit["compliant"] is True, (
            f"A11y violations found: {audit['violations']}"
        )


@pytest.mark.anyio
async def test_dropzone_modal_paste_and_trigger(tmp_path):
    """Test pasting file path into DropZoneModal and executing sorting worker."""
    settings = DummySettings(tmp_path)
    test_dir = tmp_path / "incoming"
    test_dir.mkdir()
    sample_file = test_dir / "invoice_123.txt"
    sample_file.write_text("Invoice details for customer 123")

    app = ModalTestApp(settings=settings, base_dir=str(test_dir))

    async with app.run_test() as pilot:
        await pilot.pause()
        active_modal = app.screen
        assert isinstance(active_modal, DropZoneModal)

        # Simulate paste event
        paste_evt = Paste(text=str(sample_file))
        active_modal.on_paste(paste_evt)
        await pilot.pause()

        # Trigger triage: it plans first and asks before moving anything.
        active_modal.trigger_drop_triage()
        await _wait_for(
            app, pilot, lambda: isinstance(app.screen, DropPlanConfirmModal)
        )
        assert isinstance(app.screen, DropPlanConfirmModal)
        assert active_modal.processed_result is None
        assert sample_file.exists()

        app.screen.query_one("#btn-confirm-drop-plan", Button).press()

        await _wait_for(app, pilot, lambda: active_modal.processed_result is not None)

        assert active_modal.processed_result is not None
        assert active_modal.processed_result["status"] == "success"
        assert active_modal.processed_result["processed_count"] == 1


@pytest.mark.anyio
async def test_dropzone_cancel_at_review_moves_nothing(tmp_path):
    """Cancelling the plan review leaves every dropped file where it was."""
    settings = DummySettings(tmp_path)
    test_dir = tmp_path / "incoming"
    test_dir.mkdir()
    for i in range(3):
        (test_dir / f"invoice_{i}.txt").write_text(f"Invoice total due {i}")
        (test_dir / f"notes_{i}.txt").write_text(f"Python server deploy {i}")
    before = sorted(p.name for p in test_dir.iterdir())

    app = ModalTestApp(settings=settings, base_dir=str(tmp_path))

    async with app.run_test() as pilot:
        await pilot.pause()
        dropzone = app.screen
        dropzone.on_paste(
            Paste(text="\n".join(str(p) for p in sorted(test_dir.iterdir())))
        )
        await pilot.pause()
        dropzone.trigger_drop_triage()
        await _wait_for(
            app, pilot, lambda: isinstance(app.screen, DropPlanConfirmModal)
        )
        review = app.screen
        assert isinstance(review, DropPlanConfirmModal)
        assert "Nothing has been moved yet" in review.summary
        audit = review.audit_a11y_compliance()
        assert audit["compliant"] is True, audit["violations"]
        assert app.focused is review.query_one("#btn-cancel-drop-plan", Button)

        await pilot.press("escape")
        await pilot.pause()
        await app.workers.wait_for_complete()

        assert app.screen is dropzone
        assert dropzone.processed_result is None
        assert dropzone._pending_drop == []
        assert sorted(p.name for p in test_dir.iterdir()) == before


@pytest.mark.anyio
async def test_dropzone_modal_protected_path_rejection(tmp_path):
    """Test that DropZoneModal rejects protected paths."""
    settings = DummySettings(tmp_path)
    protected_dir = tmp_path / "protected"
    protected_dir.mkdir()
    prot_file = protected_dir / "secret.txt"
    prot_file.write_text("protected content")

    app = ModalTestApp(settings=settings, base_dir=str(tmp_path))

    async with app.run_test() as pilot:
        await pilot.pause()
        active_modal = app.screen
        assert isinstance(active_modal, DropZoneModal)

        # Input protected path
        inp = active_modal.query_one("#input-drop-paths")
        inp.value = str(prot_file)
        active_modal.trigger_drop_triage()
        await pilot.pause()

        status_lbl = active_modal.query_one("#dropzone-status")
        assert "Protected path blocked" in str(status_lbl.render())
        assert active_modal.processed_result is None


@pytest.mark.anyio
async def test_autosorter_tui_dropzone_action(tmp_path):
    """Test pressing ctrl+d or calling action_open_dropzone in AutoSorterTUI."""
    settings = DummySettings(tmp_path)
    tui = AutoSorterTUI(settings=settings, base_dir=str(tmp_path))

    async with tui.run_test() as pilot:
        await pilot.pause()
        tui.action_open_dropzone()
        await pilot.pause()

        # Check that DropZoneModal is active on top of screen stack
        assert isinstance(tui.screen, DropZoneModal)
        await pilot.press("escape")
        await pilot.pause()
        assert not isinstance(tui.screen, DropZoneModal)


@pytest.mark.anyio
async def test_dropzone_staging_table_population_and_filtering(tmp_path):
    """Test staging table population, columns, universal formats, and filtering unsupported types."""
    from textual.widgets import Button, DataTable

    settings = DummySettings(tmp_path)
    test_dir = tmp_path / "staging_test"
    test_dir.mkdir()

    valid_doc = test_dir / "report.pdf"
    valid_doc.write_text("PDF content")

    image_file = test_dir / "image.png"
    image_file.write_text("PNG image data")

    media_file = test_dir / "clip.mp4"
    media_file.write_bytes(b"\x00\x00\x00\x18ftypmp42")

    archive_file = test_dir / "bundle.zip"
    archive_file.write_bytes(b"PK\x03\x04")

    ignored_file = test_dir / "scratch.tmp"
    ignored_file.write_text("temp scratch")

    unsupported_file = test_dir / "mystery.xyz123"
    unsupported_file.write_text("unknown format")

    app = ModalTestApp(settings=settings, base_dir=str(test_dir))

    async with app.run_test(size=(100, 50)) as pilot:
        await pilot.pause()
        active_modal = app.screen
        assert isinstance(active_modal, DropZoneModal)

        # Stage supported (documents, images, media, archives), ignored, and unknown files
        active_modal.stage_paths(
            "\n".join(
                str(p)
                for p in (
                    valid_doc,
                    image_file,
                    media_file,
                    archive_file,
                    ignored_file,
                    unsupported_file,
                )
            )
        )
        await _wait_for(app, pilot, lambda: not active_modal._staging_active)

        table = active_modal.query_one("#dropzone-staging-table", DataTable)
        assert len(active_modal.staged_items) == 6
        assert table.row_count == 6

        # Check column headers
        col_labels = [str(col.label) for col in table.columns.values()]
        assert col_labels == ["Status", "Filename", "Extension", "Size", "Full Path"]

        # Check item statuses
        status_by_name = {
            item["filename"]: item["status"] for item in active_modal.staged_items
        }
        assert status_by_name == {
            "report.pdf": "Ready",
            "image.png": "Ready",
            "clip.mp4": "Ready",
            "bundle.zip": "Ready",
            "scratch.tmp": "Unsupported",
            "mystery.xyz123": "Ready",
        }

        # Press Filter Unsupported button (removes ignored extensions like .tmp, keeps all non-ignored files)
        active_modal.query_one("#btn-filter-unsupported", Button).press()
        await pilot.pause()

        assert len(active_modal.staged_items) == 5
        assert table.row_count == 5
        assert all(item["status"] == "Ready" for item in active_modal.staged_items)
        assert [item["filename"] for item in active_modal.staged_items] == [
            "report.pdf",
            "image.png",
            "clip.mp4",
            "bundle.zip",
            "mystery.xyz123",
        ]


@pytest.mark.anyio
async def test_dropzone_remove_and_clear_queue(tmp_path):
    """Test removing selected item, reordering items, and clearing queue."""
    from textual.widgets import Button, DataTable

    settings = DummySettings(tmp_path)
    test_dir = tmp_path / "queue_test"
    test_dir.mkdir()

    file1 = test_dir / "doc1.txt"
    file1.write_text("doc 1")
    file2 = test_dir / "doc2.csv"
    file2.write_text("col1,col2")
    file3 = test_dir / "doc3.docx"
    file3.write_text("doc 3")

    app = ModalTestApp(settings=settings, base_dir=str(test_dir))

    async with app.run_test(size=(100, 50)) as pilot:
        await pilot.pause()
        active_modal = app.screen
        assert isinstance(active_modal, DropZoneModal)

        active_modal.stage_paths(f"{file1}\n{file2}\n{file3}")
        await _wait_for(app, pilot, lambda: not active_modal._staging_active)

        table = active_modal.query_one("#dropzone-staging-table", DataTable)
        assert table.row_count == 3

        # Select first row and move down
        table.move_cursor(row=0)
        await pilot.pause()
        await pilot.click("#btn-move-down")
        await pilot.pause()

        assert active_modal.staged_items[0]["filename"] == "doc2.csv"
        assert active_modal.staged_items[1]["filename"] == "doc1.txt"

        # Remove item at cursor (row 1)
        table.move_cursor(row=1)
        await pilot.pause()
        await pilot.click("#btn-remove-item")
        await pilot.pause()

        assert len(active_modal.staged_items) == 2
        filenames = [item["filename"] for item in active_modal.staged_items]
        assert "doc1.txt" not in filenames

        # Clear queue
        active_modal.query_one("#btn-clear-queue", Button).press()
        await pilot.pause()

        assert len(active_modal.staged_items) == 0
        assert table.row_count == 0


@pytest.mark.anyio
async def test_dropzone_empty_queue_blocking(tmp_path):
    """Test that trying to sort an empty queue blocks execution with error message."""
    from textual.widgets import Button

    settings = DummySettings(tmp_path)
    app = ModalTestApp(settings=settings, base_dir=str(tmp_path))

    async with app.run_test() as pilot:
        await pilot.pause()
        active_modal = app.screen
        assert isinstance(active_modal, DropZoneModal)

        # Click Sort Items on empty queue
        active_modal.query_one("#btn-process", Button).press()
        await pilot.pause()

        status_lbl = active_modal.query_one("#dropzone-status")
        assert "No file or folder paths provided" in str(
            status_lbl.render()
        ) or "No ready files to sort" in str(status_lbl.render())
        assert active_modal.processed_result is None


@pytest.mark.anyio
async def test_dropzone_search_filter_and_metadata_preview(tmp_path):
    """Test interactive search filter input and metadata preview card in DropZoneModal."""
    from textual.widgets import DataTable, Input, Label

    settings = DummySettings(tmp_path)
    test_dir = tmp_path / "search_preview_test"
    test_dir.mkdir()

    file_alpha = test_dir / "alpha_invoice.pdf"
    file_alpha.write_text("Invoice Alpha content")

    file_beta = test_dir / "beta_report.txt"
    file_beta.write_text("Report Beta text")

    file_gamma = test_dir / "gamma_invoice.docx"
    file_gamma.write_text("Docx Gamma content")

    app = ModalTestApp(settings=settings, base_dir=str(test_dir))

    async with app.run_test(size=(100, 50)) as pilot:
        await pilot.pause()
        active_modal = app.screen
        assert isinstance(active_modal, DropZoneModal)

        # Stage all 3 files
        active_modal.stage_paths(f"{file_alpha}\n{file_beta}\n{file_gamma}")
        await _wait_for(app, pilot, lambda: not active_modal._staging_active)

        table = active_modal.query_one("#dropzone-staging-table", DataTable)
        filter_inp = active_modal.query_one("#input-queue-filter", Input)
        preview_card = active_modal.query_one("#dropzone-metadata-preview")

        assert table.row_count == 3
        assert preview_card is not None

        # Verify initial metadata preview for active row (row 0: alpha_invoice.pdf)
        table.move_cursor(row=0)
        await pilot.pause()

        lbl_path = active_modal.query_one("#preview-path", Label)
        lbl_size = active_modal.query_one("#preview-size", Label)
        lbl_mtime = active_modal.query_one("#preview-mtime", Label)
        lbl_status = active_modal.query_one("#preview-status", Label)

        assert str(file_alpha) in str(lbl_path.render())
        assert "Ready" in str(lbl_status.render())
        assert "Modified:" in str(lbl_mtime.render())
        assert "N/A" not in str(lbl_mtime.render())

        # Type filter query "invoice"
        filter_inp.value = "invoice"
        await pilot.pause()

        # Should show 2 rows (alpha_invoice and gamma_invoice)
        assert table.row_count == 2

        # Check metadata preview updates on row 1 (gamma_invoice)
        table.move_cursor(row=1)
        await pilot.pause()
        assert str(file_gamma) in str(lbl_path.render())

        # Clear search filter
        filter_inp.value = ""
        await pilot.pause()

        # Should restore all 3 rows
        assert table.row_count == 3


@pytest.mark.anyio
async def test_dropzone_responsive_narrow_layout(tmp_path):
    """Test that narrow viewport under 80 columns applies narrow CSS class for stacked preview."""
    settings = DummySettings(tmp_path)
    app = ModalTestApp(settings=settings, base_dir=str(tmp_path))

    async with app.run_test(size=(75, 40)) as pilot:
        await pilot.pause()
        active_modal = app.screen
        assert isinstance(active_modal, DropZoneModal)

        # Should have .narrow class applied
        assert active_modal.has_class("narrow")


@pytest.mark.cross_platform
@pytest.mark.anyio
async def test_dropzone_folder_drop_stages_and_moves_its_files(tmp_path):
    """Dropping a folder stages every file in it as Ready and sorts them together."""
    from tests.conftest import settle_tui

    settings = DummySettings(tmp_path)
    test_dir = tmp_path / "incoming"
    test_dir.mkdir()
    for i in range(3):
        (test_dir / f"invoice_{i}.txt").write_text(f"Invoice total due {i}")
        (test_dir / f"notes_{i}.txt").write_text(f"Python server deploy {i}")

    app = ModalTestApp(settings=settings, base_dir=str(tmp_path))

    async with app.run_test() as pilot:
        await settle_tui(app, pilot)
        dropzone = app.screen
        dropzone.on_paste(Paste(text=str(test_dir)))
        await settle_tui(app, pilot)

        statuses = [item["status"] for item in dropzone.staged_items]
        assert statuses == ["Ready"] * 6
        assert all(os.path.isabs(item["path"]) for item in dropzone.staged_items)

        dropzone.trigger_drop_triage()
        await _wait_for(
            app, pilot, lambda: isinstance(app.screen, DropPlanConfirmModal)
        )
        review = app.screen
        assert isinstance(review, DropPlanConfirmModal)
        assert "Move 6 file(s)" in review.summary
        # One planning session for the whole folder, not one per file.
        assert len(dropzone._pending_drop) == 1

        review.query_one("#btn-confirm-drop-plan", Button).press()
        await _wait_for(app, pilot, lambda: dropzone.processed_result is not None)

        assert dropzone.processed_result["status"] == "success"
        assert dropzone.processed_result["processed_count"] == 6
        loose = [p for p in test_dir.iterdir() if p.is_file()]
        assert loose == []


def test_dropzone_worker_batch_error_isolation(mocker, tmp_path):
    """Verify mid-batch move failures let remaining items execute and close all sessions."""
    settings = DummySettings(tmp_path)
    dropzone = DropZoneModal(settings=settings, base_dir=str(tmp_path))

    session1 = mocker.MagicMock()
    session2 = mocker.MagicMock()
    session3 = mocker.MagicMock()

    item1 = {
        "path": "/path/item1.txt",
        "session": session1,
        "plan": {"moves": []},
        "file_count": 1,
    }
    item2 = {
        "path": "/path/item2.txt",
        "session": session2,
        "plan": {"moves": []},
        "file_count": 2,
    }
    item3 = {
        "path": "/path/item3.txt",
        "session": session3,
        "plan": {"moves": []},
        "file_count": 1,
    }

    dropzone._pending_drop = [item1, item2, item3]

    outcome1 = mocker.MagicMock()
    outcome1.summary = {"moved": 1}
    outcome1.describe.return_value = "1 moved."

    outcome3 = mocker.MagicMock()
    outcome3.summary = {"moved": 1}
    outcome3.describe.return_value = "1 moved."

    def mock_pipeline_init(session):
        pipeline = mocker.MagicMock()
        if session is session2:
            pipeline.execute.side_effect = RuntimeError("Permission denied during move")
        elif session is session1:
            pipeline.execute.return_value = outcome1
        elif session is session3:
            pipeline.execute.return_value = outcome3
        return pipeline

    mocker.patch("app.core.pipeline.SortPipeline", side_effect=mock_pipeline_init)
    mocker.patch.object(dropzone, "dismiss")
    mocker.patch.object(dropzone, "update_status_msg")

    dropzone.run_drop_execute_worker.__wrapped__(dropzone)

    session1.close.assert_called_once()
    session2.close.assert_called_once()
    session3.close.assert_called_once()

    res = dropzone.processed_result
    assert res is not None
    assert res["status"] == "partial"
    assert res["processed_count"] == 2
    assert res["succeeded_count"] == 2
    assert res["failed_count"] == 1
    assert res["total_count"] == 3
    assert len(res["items"]) == 2
    assert len(res["failed_items"]) == 1
    assert res["failed_items"][0]["path"] == "/path/item2.txt"
    assert "Permission denied during move" in res["failed_items"][0]["error"]


def test_dropzone_worker_total_failure_and_cleanup(mocker, tmp_path):
    """Verify total batch move failure closes all sessions and reports failure status."""
    settings = DummySettings(tmp_path)
    dropzone = DropZoneModal(settings=settings, base_dir=str(tmp_path))

    session1 = mocker.MagicMock()
    session2 = mocker.MagicMock()

    item1 = {
        "path": "/path/item1.txt",
        "session": session1,
        "plan": {"moves": []},
        "file_count": 1,
    }
    item2 = {
        "path": "/path/item2.txt",
        "session": session2,
        "plan": {"moves": []},
        "file_count": 1,
    }

    dropzone._pending_drop = [item1, item2]

    def mock_pipeline_init(session):
        pipeline = mocker.MagicMock()
        pipeline.execute.side_effect = OSError("Disk full")
        return pipeline

    mocker.patch("app.core.pipeline.SortPipeline", side_effect=mock_pipeline_init)
    mocker.patch.object(dropzone, "dismiss")
    mocker.patch.object(dropzone, "update_status_msg")

    dropzone.run_drop_execute_worker.__wrapped__(dropzone)

    session1.close.assert_called_once()
    session2.close.assert_called_once()

    res = dropzone.processed_result
    assert res is not None
    assert res["status"] == "failed"
    assert res["processed_count"] == 0
    assert res["succeeded_count"] == 0
    assert res["failed_count"] == 2
    assert res["total_count"] == 2
    assert len(res["items"]) == 0
    assert len(res["failed_items"]) == 2


@pytest.mark.anyio
async def test_dropzone_multipath_quotes_uris_and_unquoted_spaces(tmp_path):
    """stage_paths handles unquoted existing spaces, quoted multi-paths, file:// URIs, and rule matches."""
    settings = DummySettings(tmp_path)
    settings.KEYWORD_RULES = {"ledger": "Finance"}

    dir_spaces = tmp_path / "my folder"
    dir_spaces.mkdir()
    spaced_doc = dir_spaces / "annual report.pdf"
    spaced_doc.write_text("Annual report content")

    dir_one = tmp_path / "dir one"
    dir_one.mkdir()
    deck_file = dir_one / "pitch deck.pptx"
    deck_file.write_bytes(b"PK\x03\x04")

    dir_two = tmp_path / "dir two"
    dir_two.mkdir()
    audio_file = dir_two / "voice note.mp3"
    audio_file.write_bytes(b"ID3")

    uri_dir = tmp_path / "uri folder"
    uri_dir.mkdir()
    uri_zip = uri_dir / "archive bundle.zip"
    uri_zip.write_bytes(b"PK\x03\x04")
    uri_str = uri_zip.resolve().as_uri()

    rule_file = tmp_path / "q4_ledger.customext"
    rule_file.write_text("custom ledger")

    app = ModalTestApp(settings=settings, base_dir=str(tmp_path))
    async with app.run_test(size=(100, 50)) as pilot:
        await pilot.pause()
        modal = app.screen
        assert isinstance(modal, DropZoneModal)

        payload = f"{spaced_doc}\n\"{deck_file}\" '{audio_file}'\n{uri_str} {rule_file}"
        modal.stage_paths(payload)
        await _wait_for(app, pilot, lambda: not modal._staging_active)

        assert [item["filename"] for item in modal.staged_items] == [
            "annual report.pdf",
            "pitch deck.pptx",
            "voice note.mp3",
            "archive bundle.zip",
            "q4_ledger.customext",
        ]
        assert all(item["status"] == "Ready" for item in modal.staged_items)


@pytest.mark.anyio
async def test_dropzone_nested_folder_routes_to_selected_destination(
    tmp_path, monkeypatch
):
    """Dropping a folder with nested subfolders plans in one session and routes into destination."""
    from textual.widgets import Input

    monkeypatch.setenv("AUTOSORTER_APP_DIR", str(tmp_path / "app_dir"))
    settings = DummySettings(tmp_path)
    incoming = tmp_path / "incoming_nested"
    (incoming / "sub_a").mkdir(parents=True)
    (incoming / "sub_b").mkdir(parents=True)
    (incoming / "sub_a" / "invoice_1.txt").write_text("Invoice total due 100")
    (incoming / "sub_b" / "bundle_2.zip").write_bytes(b"PK\x03\x04")

    dest_dir = tmp_path / "chosen_dest"
    dest_dir.mkdir()

    app = ModalTestApp(settings=settings, base_dir=str(tmp_path))
    async with app.run_test(size=(100, 50)) as pilot:
        await pilot.pause()
        dropzone = app.screen
        assert isinstance(dropzone, DropZoneModal)

        dest_inp = dropzone.query_one("#input-dest-dir", Input)
        assert dest_inp.value == ""

        # Focused paste on #input-dest-dir must NOT stage the destination path
        dest_inp.focus()
        await pilot.pause()
        dropzone.on_paste(Paste(text=str(dest_dir)))
        await pilot.pause()
        assert dropzone.staged_items == []

        dest_inp.value = str(dest_dir)
        dropzone.query_one("#input-drop-paths", Input).focus()
        await pilot.pause()
        dropzone.on_paste(Paste(text=str(incoming)))
        await _wait_for(app, pilot, lambda: not dropzone._staging_active)

        assert len(dropzone.staged_items) == 2
        assert all(
            item["group_root"] == str(incoming) for item in dropzone.staged_items
        )

        dropzone.trigger_drop_triage()
        await _wait_for(
            app, pilot, lambda: isinstance(app.screen, DropPlanConfirmModal)
        )
        assert len(dropzone._pending_drop) == 1
        session_obj = dropzone._pending_drop[0]["session"]
        assert session_obj.source_dirs == [str(incoming)]
        assert session_obj.base_dir == str(dest_dir.resolve())

        app.screen.query_one("#btn-confirm-drop-plan", Button).press()
        await _wait_for(app, pilot, lambda: dropzone.processed_result is not None)

        assert dropzone.processed_result["status"] == "success"
        assert dropzone.processed_result["processed_count"] == 2
        assert dropzone.processed_result["destination_dir"] == str(dest_dir.resolve())
        assert dropzone.processed_result["session_id"]
        moved_names = {p.name for p in dest_dir.rglob("*") if p.is_file()}
        assert moved_names == {"invoice_1.txt", "bundle_2.zip"}


@pytest.mark.anyio
async def test_dropzone_browse_button_and_native_dialog_error_fallback(
    tmp_path, mocker
):
    """Browse populates #input-dest-dir on selection and keeps manual input active on NativeDialogError."""
    from textual.widgets import Input, Label

    from app.core.native_dialog import NativeDialogError

    settings = DummySettings(tmp_path)
    chosen_dir = tmp_path / "picked_dest"
    chosen_dir.mkdir()

    app = ModalTestApp(settings=settings, base_dir=str(tmp_path))
    async with app.run_test(size=(100, 50)) as pilot:
        await pilot.pause()
        modal = app.screen
        assert isinstance(modal, DropZoneModal)

        mocker.patch(
            "app.core.native_dialog.select_native_directory",
            return_value=str(chosen_dir),
        )
        modal.query_one("#btn-browse-dest", Button).press()
        await _wait_for(
            app,
            pilot,
            lambda: (
                modal.query_one("#input-dest-dir", Input).value
                == str(chosen_dir.resolve())
            ),
        )

        mocker.patch(
            "app.core.native_dialog.select_native_directory",
            side_effect=NativeDialogError("No GUI available on headless Linux"),
        )
        modal.query_one("#btn-browse-dest", Button).press()
        await _wait_for(
            app,
            pilot,
            lambda: (
                "unavailable"
                in str(modal.query_one("#dropzone-status", Label).render()).lower()
            ),
        )
        dest_inp = modal.query_one("#input-dest-dir", Input)
        assert app.focused is dest_inp
        assert dest_inp.disabled is False


@pytest.mark.anyio
async def test_dropzone_blocks_protected_destination_path(tmp_path):
    """Setting destination inside PROTECTED_PATHS blocks triage and reveals Help button."""
    from textual.widgets import Input, Label

    settings = DummySettings(tmp_path)
    src_dir = tmp_path / "src"
    src_dir.mkdir()
    doc = src_dir / "invoice.txt"
    doc.write_text("Invoice 42")

    protected_dest = tmp_path / "protected" / "out"

    app = ModalTestApp(settings=settings, base_dir=str(src_dir))
    async with app.run_test(size=(100, 50)) as pilot:
        await pilot.pause()
        modal = app.screen
        assert isinstance(modal, DropZoneModal)

        modal.stage_paths(str(doc))
        modal.query_one("#input-dest-dir", Input).value = str(protected_dest)
        await _wait_for(app, pilot, lambda: not modal._staging_active)

        modal.trigger_drop_triage()
        await pilot.pause()

        status_text = str(modal.query_one("#dropzone-status", Label).render())
        assert "Protected destination blocked" in status_text
        assert not modal.query_one("#btn-help", Button).has_class("hidden")
        assert doc.exists()


@pytest.mark.anyio
async def test_tui_open_dropzone_stages_initial_paths_on_mount(tmp_path, monkeypatch):
    """AutoSorterTUI(open_dropzone=True, initial_drop_paths=[...]) opens DropZoneModal with staged paths."""
    from textual.widgets import Input

    monkeypatch.setenv("AUTOSORTER_APP_DIR", str(tmp_path / "app_dir"))
    settings = DummySettings(tmp_path)
    settings.AI_CONSENT_GRANTED = True
    src_dir = tmp_path / "src"
    src_dir.mkdir()
    sample = src_dir / "photo.png"
    sample.write_text("image bytes")
    dest_dir = tmp_path / "dest"
    dest_dir.mkdir()

    tui = AutoSorterTUI(
        settings=settings,
        base_dir=str(dest_dir),
        skip_wizard=True,
        open_dropzone=True,
        initial_drop_paths=[str(sample)],
    )
    async with tui.run_test(size=(100, 40)) as pilot:
        await pilot.pause()
        assert isinstance(tui.screen, DropZoneModal)
        modal = tui.screen
        assert modal.query_one("#input-dest-dir", Input).value == ""
        assert len(modal.staged_items) == 1
        assert modal.staged_items[0]["filename"] == "photo.png"
        assert modal.staged_items[0]["status"] == "Ready"

    tui_with_dest = AutoSorterTUI(
        settings=settings,
        base_dir=str(dest_dir),
        skip_wizard=True,
        open_dropzone=True,
        initial_drop_paths=[str(sample)],
        initial_dest_dir=str(dest_dir),
    )
    async with tui_with_dest.run_test(size=(100, 40)) as pilot:
        await pilot.pause()
        assert isinstance(tui_with_dest.screen, DropZoneModal)
        modal_with_dest = tui_with_dest.screen
        assert modal_with_dest.query_one("#input-dest-dir", Input).value == str(
            dest_dir.resolve()
        )


@pytest.mark.anyio
async def test_dropzone_blocks_app_bundle_and_quarantine_and_routes_sketch_fig_to_misc(
    tmp_path, monkeypatch
):
    """Dropping Calculator.app or _Compliance_Quarantine marks BLOCKED with 0 internal files while .sketch/.fig sort to Miscellaneous."""
    monkeypatch.setenv("AUTOSORTER_APP_DIR", str(tmp_path / "app_dir"))
    settings = DummySettings(tmp_path)
    work = tmp_path / "work"
    work.mkdir()

    calc_app = work / "Calculator.app"
    (calc_app / "Contents" / "MacOS").mkdir(parents=True)
    app_exe = calc_app / "Contents" / "MacOS" / "Calculator"
    app_exe.write_text("binary")

    quarantine = work / "_Compliance_Quarantine"
    quarantine.mkdir()
    quarantine_doc = quarantine / "quarantined.pdf"
    quarantine_doc.write_text("sensitive")

    sketch_file = work / "ui_kit.sketch"
    sketch_file.write_bytes(b"\x89SKETCH")
    fig_file = work / "flow.fig"
    fig_file.write_bytes(b"\x89FIGMA")

    app = ModalTestApp(settings=settings, base_dir=str(work))
    async with app.run_test(size=(110, 50)) as pilot:
        await pilot.pause()
        modal = app.screen
        assert isinstance(modal, DropZoneModal)

        modal.stage_paths(
            "\n".join(str(p) for p in (calc_app, quarantine, sketch_file, fig_file))
        )
        await _wait_for(app, pilot, lambda: not modal._staging_active)

        by_name = {it["filename"]: it["status"] for it in modal.staged_items}
        assert by_name == {
            "Calculator.app": "BLOCKED",
            "_Compliance_Quarantine": "BLOCKED",
            "ui_kit.sketch": "Ready",
            "flow.fig": "Ready",
        }
        # Zero internal files from Calculator.app or _Compliance_Quarantine were staged
        assert len(modal.staged_items) == 4

        modal.trigger_drop_triage()
        await _wait_for(
            app, pilot, lambda: isinstance(app.screen, DropPlanConfirmModal)
        )
        app.screen.query_one("#btn-confirm-drop-plan", Button).press()
        await _wait_for(app, pilot, lambda: modal.processed_result is not None)

        assert modal.processed_result["status"] == "success"
        assert (work / "Miscellaneous" / "ui_kit.sketch").exists()
        assert (work / "Miscellaneous" / "flow.fig").exists()
        assert app_exe.exists()
        assert quarantine_doc.exists()


@pytest.mark.anyio
async def test_dropzone_queue_priority_preview_overrides_workspace_sync_and_ctrl_z_undo(
    tmp_path, monkeypatch
):
    """Moving a colliding item up wins clean name; confirm modal renders warnings/overrides; destination_dir syncs empty base_dir; Ctrl+Z undoes multi-folder drop."""
    from textual.widgets import DataTable, Input, Static

    monkeypatch.setenv("AUTOSORTER_APP_DIR", str(tmp_path / "app_dir"))
    settings = DummySettings(tmp_path)
    settings.AI_CONSENT_GRANTED = True

    folder_1 = tmp_path / "folder_1"
    folder_2 = tmp_path / "folder_2"
    dest_dir = tmp_path / "shared_dest"
    folder_1.mkdir()
    folder_2.mkdir()
    dest_dir.mkdir()

    col_1 = folder_1 / "mockup.sketch"
    col_2 = folder_2 / "mockup.sketch"
    override_doc = folder_1 / "brand.fig"
    exclude_doc = folder_2 / "draft.fig"
    col_1.write_text("first_staged")
    col_2.write_text("moved_up_winner")
    override_doc.write_text("custom_folder")
    exclude_doc.write_text("stay_put")

    # Start AutoSorterTUI with empty base_dir to verify AC 9 workspace sync
    tui = AutoSorterTUI(
        settings=settings,
        base_dir="",
        skip_wizard=True,
    )
    scan_calls: list[str] = []
    orig_scan = tui.action_scan_directory

    def spy_scan():
        scan_calls.append(tui.base_dir)
        return orig_scan()

    monkeypatch.setattr(tui, "action_scan_directory", spy_scan)

    async with tui.run_test(size=(120, 50)) as pilot:
        await pilot.pause()
        tui.action_open_dropzone()
        await _wait_for(tui, pilot, lambda: isinstance(tui.screen, DropZoneModal))
        dropzone = tui.screen
        assert isinstance(dropzone, DropZoneModal)
        assert dropzone.query_one("#input-dest-dir", Input).value == ""

        dropzone.stage_paths(
            "\n".join(str(p) for p in (col_1, col_2, override_doc, exclude_doc))
        )
        await _wait_for(tui, pilot, lambda: not dropzone._staging_active)

        # Move col_2 (row index 1) up above col_1 (row index 0)
        staging_table = dropzone.query_one("#dropzone-staging-table", DataTable)
        staging_table.move_cursor(row=1)
        await pilot.pause()
        dropzone.move_selected_item_up()
        await pilot.pause()
        assert dropzone.staged_items[0]["path"] == str(col_2.resolve())
        assert dropzone.staged_items[1]["path"] == str(col_1.resolve())

        dropzone.query_one("#input-dest-dir", Input).value = str(dest_dir)
        await pilot.pause()
        dropzone.trigger_drop_triage()
        await _wait_for(
            tui, pilot, lambda: isinstance(tui.screen, DropPlanConfirmModal)
        )

        confirm_modal = tui.screen
        assert isinstance(confirm_modal, DropPlanConfirmModal)
        warnings_banner = confirm_modal.query_one("#drop-plan-warnings", Static)
        assert not warnings_banner.has_class("hidden")
        assert "mockup.sketch" in str(warnings_banner.render())

        # Override brand.fig (row 2) folder to CustomBrand and exclude draft.fig (row 3)
        plan_table = confirm_modal.query_one("#drop-plan-items-table", DataTable)
        plan_table.move_cursor(row=2)
        await pilot.pause()
        confirm_modal.query_one(
            "#input-plan-folder-override", Input
        ).value = "CustomBrand"
        await pilot.pause()
        confirm_modal.apply_folder_override()
        await pilot.pause()

        plan_table.move_cursor(row=3)
        await pilot.pause()
        confirm_modal.toggle_selected_exclusion()
        await pilot.pause()

        confirm_modal.query_one("#btn-confirm-drop-plan", Button).press()
        await _wait_for(
            tui,
            pilot,
            lambda: (
                isinstance(tui.screen, DropZoneModal)
                and dropzone.processed_result is not None
            ),
        )
        await pilot.pause()

        # Excluded draft.fig is retained in DropZoneModal until dismissed
        assert isinstance(tui.screen, DropZoneModal)
        assert [item["path"] for item in dropzone.staged_items] == [
            str(exclude_doc.resolve())
        ]
        await pilot.press("escape")
        await _wait_for(
            tui,
            pilot,
            lambda: (
                not isinstance(tui.screen, DropZoneModal)
                and not isinstance(tui.screen, DropPlanConfirmModal)
            ),
        )
        await pilot.pause()

        # AC 6: Higher-ranked col_2 won clean mockup.sketch
        assert (
            dest_dir / "Miscellaneous" / "mockup.sketch"
        ).read_text() == "moved_up_winner"
        assert (
            dest_dir / "Miscellaneous" / "mockup_1.sketch"
        ).read_text() == "first_staged"
        # AC 7: Folder override and exclusion applied
        assert (dest_dir / "CustomBrand" / "brand.fig").read_text() == "custom_folder"
        assert exclude_doc.exists()
        # AC 9: Empty base_dir updated to destination_dir and action_scan_directory triggered
        assert tui.base_dir == str(dest_dir.resolve())
        assert str(dest_dir.resolve()) in scan_calls

        # Wait for background scan worker if active before testing Ctrl+Z undo
        await _wait_for(tui, pilot, lambda: not any(w.is_running for w in tui.workers))

        # AC 2 & AC 8: Multi-folder in-place drop (blank #input-dest-dir) + single Ctrl+Z undo
        in_a = tmp_path / "inplace_a"
        in_b = tmp_path / "inplace_b"
        in_a.mkdir()
        in_b.mkdir()
        f_a = in_a / "one.sketch"
        f_b = in_b / "two.fig"
        f_a.write_text("one")
        f_b.write_text("two")

        tui.action_open_dropzone()
        await _wait_for(tui, pilot, lambda: isinstance(tui.screen, DropZoneModal))
        dz2 = tui.screen
        assert isinstance(dz2, DropZoneModal)
        assert dz2.query_one("#input-dest-dir", Input).value == ""
        dz2.stage_paths(f"{f_a}\n{f_b}")
        await _wait_for(tui, pilot, lambda: not dz2._staging_active)
        dz2.trigger_drop_triage()
        await _wait_for(
            tui, pilot, lambda: isinstance(tui.screen, DropPlanConfirmModal)
        )
        tui.screen.query_one("#btn-confirm-drop-plan", Button).press()
        await _wait_for(
            tui,
            pilot,
            lambda: (
                not isinstance(tui.screen, DropZoneModal)
                and not isinstance(tui.screen, DropPlanConfirmModal)
            ),
        )
        await pilot.pause()

        assert (in_a / "Miscellaneous" / "one.sketch").exists()
        assert (in_b / "Miscellaneous" / "two.fig").exists()

        # Press Ctrl+Z to undo the multi-folder drop in one step
        from app.ui.tui import RollbackConfirmModal

        await pilot.press("ctrl+z")
        await _wait_for(
            tui, pilot, lambda: isinstance(tui.screen, RollbackConfirmModal)
        )
        tui.screen.query_one("#btn-confirm-rollback", Button).press()
        await _wait_for(tui, pilot, lambda: f_a.exists() and f_b.exists())
        assert f_a.read_text() == "one"
        assert f_b.read_text() == "two"


@pytest.mark.anyio
async def test_drop_plan_confirm_modal_live_trash_stage_summary_and_exclusion_recalc(
    tmp_path,
):
    """DropPlanConfirmModal renders Trash/Stage states, live warning counts, and recalculates on exclusion."""
    from types import SimpleNamespace

    from textual.coordinate import Coordinate
    from textual.widgets import DataTable, Label, Static

    from app.core.pipeline import DropBatchPlan, DropBatchPlanItem

    items = [
        DropBatchPlanItem(
            item_id="1",
            queue_priority=0,
            source_root=str(tmp_path),
            source_path=str(tmp_path / "old_invoice_dup.pdf"),
            dest_base_dir=str(tmp_path),
            target_folder="Finance",
            target_filename="old_invoice_dup.pdf",
            dest_path=str(tmp_path / "Finance" / "old_invoice_dup.pdf"),
            conflict_policy="rename",
            is_excluded=False,
            has_collision=False,
            node_ref={"duplicate_action": "trash"},
        ),
        DropBatchPlanItem(
            item_id="2",
            queue_priority=1,
            source_root=str(tmp_path),
            source_path=str(tmp_path / "notes_dup.md"),
            dest_base_dir=str(tmp_path),
            target_folder="Notes",
            target_filename="notes_dup.md",
            dest_path=str(tmp_path / "Notes" / "notes_dup.md"),
            conflict_policy="rename",
            is_excluded=False,
            has_collision=False,
            node_ref={"duplicate_action": "stage"},
        ),
        DropBatchPlanItem(
            item_id="3",
            queue_priority=2,
            source_root=str(tmp_path),
            source_path=str(tmp_path / "q4_report.pdf"),
            dest_base_dir=str(tmp_path),
            target_folder="Finance",
            target_filename="q4_report.pdf",
            dest_path=str(tmp_path / "Finance" / "q4_report.pdf"),
            conflict_policy="rename",
            is_excluded=False,
            has_collision=True,
            node_ref={},
        ),
    ]
    batch_plan = DropBatchPlan(
        validated_paths=[it.source_path for it in items],
        issues=[],
        resolved_dest=str(tmp_path),
        conflict_policy="rename",
        groups=[],
        items=items,
        warnings=["Destination collision on q4_report.pdf (policy: rename)."],
        plan_lines=[
            "[DUPLICATE: trash] old_invoice_dup.pdf -> OS Trash",
            "[DUPLICATE: stage] notes_dup.md -> .sortify_duplicates/",
            "q4_report.pdf -> Finance/q4_report.pdf [COLLISION: rename]",
        ],
    )

    class _StubCoordinator:
        def apply_user_overrides(
            self,
            plan: DropBatchPlan,
            *,
            conflict_policy: str | None = None,
            item_overrides: dict | None = None,
        ) -> DropBatchPlan:
            if conflict_policy is not None:
                plan.conflict_policy = conflict_policy
                for it in plan.items:
                    it.conflict_policy = conflict_policy
            if item_overrides:
                for it in plan.items:
                    ov = item_overrides.get(it.item_id)
                    if ov and "is_excluded" in ov:
                        it.is_excluded = bool(ov["is_excluded"])
            return plan

    modal = DropPlanConfirmModal(
        summary="initial",
        plan_lines=list(batch_plan.plan_lines),
        warnings=list(batch_plan.warnings),
        batch_plan=batch_plan,
        coordinator=_StubCoordinator(),
        flush_trash=True,
        hidden_staged_count=2,
    )

    class _ConfirmApp(App):
        def on_mount(self) -> None:
            self.push_screen(modal)

    app = _ConfirmApp()
    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.pause()
        summary_text = str(modal.query_one("#lbl-drop-plan-summary", Label).render())
        assert "Move 1 file(s) into 1 folder(s)" in summary_text
        assert "1 staged" in summary_text
        assert "1 trashed" in summary_text
        assert "2 warning(s) detected" in summary_text

        warn_widget = modal.query_one("#drop-plan-warnings", Static)
        assert not warn_widget.has_class("hidden")
        warn_text = str(warn_widget.render())
        assert "1 file(s) will be sent to Trash on confirmation." in warn_text
        assert "Destination collision on q4_report.pdf" in warn_text

        confirm_btn = modal.query_one("#btn-confirm-drop-plan", Button)
        assert str(confirm_btn.label) == "Move & Trash Files"
        assert confirm_btn.variant == "warning"

        hidden_note = modal.query_one("#lbl-drop-plan-hidden-note", Label)
        assert not hidden_note.has_class("hidden")
        assert "2 hidden staged item(s)" in str(hidden_note.render())

        table = modal.query_one("#drop-plan-items-table", DataTable)
        assert str(table.get_cell_at(Coordinate(0, 0))) == "[ ]"
        assert str(table.get_cell_at(Coordinate(0, 1))) == "Trash"
        assert str(table.get_cell_at(Coordinate(0, 3))) == "Trash"
        assert str(table.get_cell_at(Coordinate(1, 1))) == "Stage"
        assert str(table.get_cell_at(Coordinate(1, 3))) == "Staged"
        assert str(table.get_cell_at(Coordinate(2, 1))) == "Collision"

        # Exclude row 0 (the trashed item): trash count drops to 0 and button reverts
        table.move_cursor(row=0)
        await pilot.pause()
        modal.toggle_selected_exclusion()
        await pilot.pause()

        updated_summary = str(modal.query_one("#lbl-drop-plan-summary", Label).render())
        assert "trashed" not in updated_summary
        assert "1 staged" in updated_summary
        assert "1 warning(s) detected" in updated_summary
        assert str(confirm_btn.label) == "Move Files"
        assert confirm_btn.variant == "success"
        assert str(table.get_cell_at(Coordinate(0, 1))) == "Excluded"

        # Re-include row 0 restores trash count and warning button
        modal.toggle_selected_exclusion()
        await pilot.pause()
        assert str(confirm_btn.label) == "Move & Trash Files"
        assert confirm_btn.variant == "warning"

        # Also test policy_action == 'trash' detection
        assert (
            DropPlanConfirmModal._item_action_kind(
                SimpleNamespace(is_excluded=False, node_ref={"policy_action": "trash"})
            )
            == "trash"
        )


@pytest.mark.anyio
async def test_dropzone_filtered_triage_retains_hidden_items_and_syncs_on_close(
    tmp_path, monkeypatch
):
    """Filtered triage sorts only visible items, retains hidden items, updates button label, and syncs TUI on close."""
    from textual.widgets import DataTable, Input, Label

    monkeypatch.setenv("AUTOSORTER_APP_DIR", str(tmp_path / "app_dir"))
    settings = DummySettings(tmp_path)
    settings.AI_CONSENT_GRANTED = True
    work = tmp_path / "filtered_work"
    work.mkdir()
    dest = tmp_path / "filtered_dest"
    dest.mkdir()

    pdf1 = work / "report_a.pdf"
    pdf2 = work / "report_b.pdf"
    txt1 = work / "notes_c.txt"
    tmp_ignored = work / "scratch.tmp"
    pdf1.write_text("PDF A")
    pdf2.write_text("PDF B")
    txt1.write_text("Notes C")
    tmp_ignored.write_text("temp")

    tui = AutoSorterTUI(settings=settings, base_dir=str(dest), skip_wizard=True)
    scan_calls: list[str] = []
    orig_scan = tui.action_scan_directory

    def _spy_scan():
        scan_calls.append(tui.base_dir)
        return orig_scan()

    monkeypatch.setattr(tui, "action_scan_directory", _spy_scan)

    async with tui.run_test(size=(120, 45)) as pilot:
        await pilot.pause()
        tui.action_open_dropzone()
        await _wait_for(tui, pilot, lambda: isinstance(tui.screen, DropZoneModal))
        dropzone = tui.screen
        assert isinstance(dropzone, DropZoneModal)

        dropzone.query_one("#input-dest-dir", Input).value = str(dest)
        dropzone.stage_paths("\n".join(str(p) for p in (pdf1, pdf2, txt1, tmp_ignored)))
        await _wait_for(tui, pilot, lambda: len(dropzone.staged_items) == 4)

        # Activate filter for ".pdf"
        filter_inp = dropzone.query_one("#input-queue-filter", Input)
        filter_inp.value = ".pdf"
        await pilot.pause()

        btn_process = dropzone.query_one("#btn-process", Button)
        assert str(btn_process.label) == "Sort Visible (2/4)"

        # Filtering unsupported items reports hidden items clearly
        dropzone.filter_unsupported_items()
        await pilot.pause()
        assert len(dropzone.staged_items) == 3
        status_after_filter = str(
            dropzone.query_one("#dropzone-status", Label).render()
        )
        assert "hidden by filter" in status_after_filter
        assert str(btn_process.label) == "Sort Visible (2/3)"

        # Run triage on visible PDFs only
        dropzone.trigger_drop_triage()
        await _wait_for(
            tui, pilot, lambda: isinstance(tui.screen, DropPlanConfirmModal)
        )
        confirm = tui.screen
        assert isinstance(confirm, DropPlanConfirmModal)
        assert confirm.hidden_staged_count == 1
        confirm.query_one("#btn-confirm-drop-plan", Button).press()

        await _wait_for(
            tui,
            pilot,
            lambda: (
                isinstance(tui.screen, DropZoneModal)
                and dropzone.processed_result is not None
            ),
        )

        # DropZoneModal stayed open with the hidden txt item retained
        assert isinstance(tui.screen, DropZoneModal)
        assert len(dropzone.staged_items) == 1
        assert dropzone.staged_items[0]["filename"] == "notes_c.txt"
        assert txt1.exists()
        moved_names = {p.name for p in dest.rglob("*") if p.is_file()}
        assert moved_names == {"report_a.pdf", "report_b.pdf"}

        # Clear filter: hidden item becomes visible and button label resets
        filter_inp.value = ""
        await pilot.pause()
        table = dropzone.query_one("#dropzone-staging-table", DataTable)
        assert table.row_count == 1
        assert str(btn_process.label) == "Sort Items"

        # Closing DropZoneModal via Escape still triggers on_drop_done with last session_id
        await pilot.press("escape")
        await _wait_for(tui, pilot, lambda: not isinstance(tui.screen, DropZoneModal))
        assert dropzone.processed_result is not None
        assert (
            getattr(tui, "_last_drop_session_id", None)
            == dropzone.processed_result["session_id"]
        )
        assert str(dest) in scan_calls


@pytest.mark.anyio
async def test_dropzone_async_directory_staging_enforces_max_depth_and_cancel(
    tmp_path, mocker
):
    """Nested folder drop stages in a worker thread, honors SCAN_MAX_DEPTH, defers content inspection, and cancels on Escape."""
    import threading
    import time

    from textual.widgets import Label

    from app.core.metadata import evaluate_static_file_routing

    settings = DummySettings(tmp_path)
    setattr(settings, "SCAN_MAX_DEPTH", 1)
    settings.KEYWORD_RULES = {"secret_body_token": "SecretFolder"}

    nested_root = tmp_path / "deep_drop"
    (nested_root / "level1" / "level2").mkdir(parents=True)
    top_file = nested_root / "top.pdf"
    l1_file = nested_root / "level1" / "mid.pdf"
    l2_file = nested_root / "level1" / "level2" / "too_deep.pdf"
    top_file.write_text("top")
    l1_file.write_text("mid")
    l2_file.write_text("deep")

    worker_threads: set[int] = set()
    main_thread_id = threading.get_ident()
    defer_flags: list[bool] = []

    orig_eval = evaluate_static_file_routing

    def _spy_eval(*args, **kwargs):
        worker_threads.add(threading.get_ident())
        defer_flags.append(bool(kwargs.get("defer_content_inspection")))
        return orig_eval(*args, **kwargs)

    mocker.patch(
        "app.core.metadata.evaluate_static_file_routing", side_effect=_spy_eval
    )

    app = ModalTestApp(settings=settings, base_dir=str(tmp_path))
    async with app.run_test(size=(110, 45)) as pilot:
        await pilot.pause()
        modal = app.screen
        assert isinstance(modal, DropZoneModal)

        modal.stage_paths(str(nested_root))
        await _wait_for(
            app,
            pilot,
            lambda: not modal._staging_active and len(modal.staged_items) == 2,
        )

        # Ran off the UI thread and passed defer_content_inspection=True
        assert any(tid != main_thread_id for tid in worker_threads)
        assert defer_flags and all(defer_flags)

        staged_names = {item["filename"] for item in modal.staged_items}
        assert staged_names == {"top.pdf", "mid.pdf"}
        assert "too_deep.pdf" not in staged_names
        assert all(item["status"] == "Ready" for item in modal.staged_items)

        status_text = str(modal.query_one("#dropzone-status", Label).render())
        assert "SCAN_MAX_DEPTH=1" in status_text
        assert "skipped 1 deeper folder(s)" in status_text

    # Verify Escape cancels an in-flight directory staging cleanly
    slow_dir = tmp_path / "slow_drop"
    slow_dir.mkdir()
    for i in range(10):
        (slow_dir / f"item_{i}.txt").write_text(f"payload {i}")

    started = threading.Event()
    orig_expand = __import__(
        "app.core.pipeline", fromlist=["expand_drop_scope_files"]
    ).expand_drop_scope_files

    def _slow_expand(path, *, settings=None, group_root=None):
        started.set()
        time.sleep(0.2)
        return orig_expand(path, settings=settings, group_root=group_root)

    mocker.patch("app.core.pipeline.expand_drop_scope_files", side_effect=_slow_expand)

    cancel_app = ModalTestApp(settings=settings, base_dir=str(tmp_path))
    async with cancel_app.run_test(size=(110, 45)) as pilot:
        await pilot.pause()
        cancel_modal = cancel_app.screen
        assert isinstance(cancel_modal, DropZoneModal)

        cancel_modal.stage_paths(str(slow_dir))
        await _wait_for(
            cancel_app,
            pilot,
            lambda: started.is_set() or not cancel_modal._staging_active,
        )
        await pilot.press("escape")
        await pilot.pause()
        assert not isinstance(cancel_app.screen, DropZoneModal)
        assert cancel_modal._staging_cancel_event.is_set()


def test_drop_batch_coordinator_apply_user_overrides_target_filename_validation_and_execution(
    tmp_path, monkeypatch
):
    """DropBatchCoordinator.apply_user_overrides validates target_filename, re-verifies collisions, and moves using the new name."""
    from app.core.pipeline import DropBatchCoordinator

    monkeypatch.setenv("AUTOSORTER_APP_DIR", str(tmp_path / "app_dir"))
    settings = DummySettings(tmp_path)
    settings.KEYWORD_RULES = {"invoice": "Finance"}

    src_dir = tmp_path / "src"
    dest_dir = tmp_path / "dest"
    src_dir.mkdir()
    (dest_dir / "Finance").mkdir(parents=True)

    # Pre-existing file at destination creates a collision with invoice.pdf
    existing = dest_dir / "Finance" / "invoice.pdf"
    existing.write_text("existing-on-disk")

    src_file = src_dir / "invoice.pdf"
    src_file.write_text("new-invoice-payload")

    coordinator = DropBatchCoordinator(settings=settings)
    batch_plan = coordinator.plan_batch([str(src_file)], dest_dir=str(dest_dir))
    try:
        assert len(batch_plan.items) == 1
        item = batch_plan.items[0]
        assert item.has_collision is True
        assert any("invoice.pdf" in w for w in batch_plan.warnings)

        # Invalid filenames must be rejected with ValueError
        for bad_name in (
            "",
            "   ",
            "sub/invoice.pdf",
            "sub\\invoice.pdf",
            "..",
            ".",
            "../invoice.pdf",
            "C:invoice.pdf",
            "bad<name>.pdf",
            "CON.pdf",
            "trailing_dot.",
        ):
            with pytest.raises(ValueError):
                coordinator.apply_user_overrides(
                    batch_plan,
                    item_overrides={item.item_id: {"target_filename": bad_name}},
                )

        # Protected path must be rejected with PermissionError
        settings.PROTECTED_PATHS = [
            str(dest_dir / "Protected"),
            str(dest_dir / "Finance" / "protected_target.pdf"),
        ]
        with pytest.raises(PermissionError):
            coordinator.apply_user_overrides(
                batch_plan,
                item_overrides={item.item_id: {"target_folder": "Protected"}},
            )
        with pytest.raises(PermissionError):
            coordinator.apply_user_overrides(
                batch_plan,
                item_overrides={
                    item.item_id: {"target_filename": "protected_target.pdf"}
                },
            )

        # Valid rename clears the destination collision immediately on re-verification
        coordinator.apply_user_overrides(
            batch_plan,
            item_overrides={item.item_id: {"target_filename": "invoice_q1.pdf"}},
        )
        updated_item = batch_plan.items[0]
        assert updated_item.target_filename == "invoice_q1.pdf"
        assert updated_item.has_collision is False
        assert not any("already exists on disk" in w for w in batch_plan.warnings)
        assert any("invoice_q1.pdf" in line for line in batch_plan.plan_lines)

        # Execute the batch and verify the renamed file is written on disk
        result = coordinator.execute_batch(batch_plan, close_sessions=False)
        assert result.moved_count == 1
        assert (
            dest_dir / "Finance" / "invoice_q1.pdf"
        ).read_text() == "new-invoice-payload"
        assert existing.read_text() == "existing-on-disk"
    finally:
        coordinator.close_batch(batch_plan)


@pytest.mark.anyio
async def test_drop_plan_confirm_modal_batch_selection_scope_picker_rename_rationale_and_shortcuts(
    tmp_path,
):
    """DropPlanConfirmModal supports multi-row selection, scoped policies, folder picker, rename, rationale, and keyboard shortcuts."""
    from textual.coordinate import Coordinate
    from textual.widgets import DataTable, Input, Select, Static

    from app.core.pipeline import DropBatchPlan, DropBatchPlanItem

    dest_dir = tmp_path / "dest"
    (dest_dir / "Finance" / "Invoices").mkdir(parents=True)
    (dest_dir / "Receipts").mkdir(parents=True)
    (dest_dir / "Contracts").mkdir(parents=True)

    items = [
        DropBatchPlanItem(
            item_id="item_1",
            queue_priority=0,
            source_root=str(tmp_path),
            source_path=str(tmp_path / "invoice_jan.pdf"),
            dest_base_dir=str(dest_dir),
            target_folder="Miscellaneous",
            target_filename="invoice_jan.pdf",
            dest_path=str(dest_dir / "Miscellaneous" / "invoice_jan.pdf"),
            conflict_policy="rename",
            is_excluded=False,
            has_collision=False,
            node_ref={
                "routed_by": "keyword",
                "match": "Invoices",
                "policy_priority": 10,
            },
        ),
        DropBatchPlanItem(
            item_id="item_2",
            queue_priority=1,
            source_root=str(tmp_path),
            source_path=str(tmp_path / "invoice_feb.pdf"),
            dest_base_dir=str(dest_dir),
            target_folder="Miscellaneous",
            target_filename="invoice_feb.pdf",
            dest_path=str(dest_dir / "Miscellaneous" / "invoice_feb.pdf"),
            conflict_policy="rename",
            is_excluded=False,
            has_collision=True,
            node_ref={
                "routed_by": "keyword",
                "match": "Invoices",
                "policy_priority": 10,
            },
        ),
        DropBatchPlanItem(
            item_id="item_3",
            queue_priority=2,
            source_root=str(tmp_path),
            source_path=str(tmp_path / "receipt_aws.pdf"),
            dest_base_dir=str(dest_dir),
            target_folder="Receipts",
            target_filename="receipt_aws.pdf",
            dest_path=str(dest_dir / "Receipts" / "receipt_aws.pdf"),
            conflict_policy="rename",
            is_excluded=False,
            has_collision=False,
            node_ref={
                "routed_by": "clustering",
                "keyword": "aws, cloud",
            },
        ),
    ]
    batch_plan = DropBatchPlan(
        validated_paths=[it.source_path for it in items],
        issues=[],
        resolved_dest=str(dest_dir),
        conflict_policy="rename",
        groups=[],
        items=items,
        warnings=[
            "Destination collision: 'Miscellaneous/invoice_feb.pdf' already exists on disk."
        ],
        plan_lines=[
            "invoice_jan.pdf -> Miscellaneous/invoice_jan.pdf",
            "invoice_feb.pdf -> Miscellaneous/invoice_feb.pdf [COLLISION: rename]",
            "receipt_aws.pdf -> Receipts/receipt_aws.pdf",
        ],
    )

    class _StubBatchCoordinator:
        def apply_user_overrides(
            self,
            plan: DropBatchPlan,
            *,
            conflict_policy: str | None = None,
            item_overrides: dict | None = None,
        ) -> DropBatchPlan:
            if conflict_policy is not None:
                plan.conflict_policy = conflict_policy
                for it in plan.items:
                    it.conflict_policy = conflict_policy
            if item_overrides:
                for it in plan.items:
                    ov = item_overrides.get(it.item_id)
                    if not ov:
                        continue
                    if "is_excluded" in ov:
                        it.is_excluded = bool(ov["is_excluded"])
                    if "conflict_policy" in ov:
                        it.conflict_policy = str(ov["conflict_policy"])
                    if "target_folder" in ov:
                        tf = str(ov["target_folder"])
                        if ".." in tf:
                            raise ValueError("Cannot traverse parent directories.")
                        it.target_folder = tf
                        it.dest_path = str(dest_dir / tf / it.target_filename)
                    if "target_filename" in ov:
                        fn = str(ov["target_filename"])
                        if "/" in fn or "\\" in fn or ".." in fn:
                            raise ValueError("Invalid filename.")
                        it.target_filename = fn
                        it.dest_path = str(dest_dir / it.target_folder / fn)
                        it.has_collision = False
                        plan.warnings = []
                        plan.plan_lines = [
                            f"{it_p.target_filename} -> {it_p.target_folder}/{it_p.target_filename}"
                            for it_p in plan.items
                        ]
            return plan

    modal = DropPlanConfirmModal(
        summary="initial",
        plan_lines=list(batch_plan.plan_lines),
        warnings=list(batch_plan.warnings),
        batch_plan=batch_plan,
        coordinator=_StubBatchCoordinator(),
    )

    class _ConfirmApp(App):
        def on_mount(self) -> None:
            self.push_screen(modal)

    app = _ConfirmApp()
    async with app.run_test(size=(120, 44)) as pilot:
        await pilot.pause()

        # Default focus stays on Cancel button for safety
        assert app.focused is modal.query_one("#btn-cancel-drop-plan", Button)

        table = modal.query_one("#drop-plan-items-table", DataTable)
        rationale = modal.query_one("#drop-plan-rationale", Static)

        # Rationale shows row 0 routing details initially
        r0 = str(rationale.render())
        assert "Keyword Rule" in r0
        assert "Invoices" in r0
        assert "priority 10" in r0
        assert "invoice_jan.pdf" in r0

        # Moving cursor to row 2 updates rationale and rename input
        table.focus()
        table.move_cursor(row=2)
        await pilot.pause()
        r2 = str(rationale.render())
        assert "Content Clustering" in r2
        assert "aws, cloud" in r2
        assert "receipt_aws.pdf" in r2
        assert (
            modal.query_one("#input-plan-filename-override", Input).value
            == "receipt_aws.pdf"
        )

        # Space toggles selection on row 0 and row 1
        table.move_cursor(row=0)
        await pilot.pause()
        await pilot.press("space")
        await pilot.pause()
        table.move_cursor(row=1)
        await pilot.pause()
        await pilot.press("space")
        await pilot.pause()

        assert str(table.get_cell_at(Coordinate(0, 0))) == "[x]"
        assert str(table.get_cell_at(Coordinate(1, 0))) == "[x]"
        assert str(table.get_cell_at(Coordinate(2, 0))) == "[ ]"
        assert (
            str(modal.query_one("#btn-policy-scope-selected", Button).label)
            == "Scope: Selected (2)"
        )
        assert str(modal.query_one("#btn-policy-scope-all", Button).label) == "All (3)"

        # Folder picker populates existing destination folders and applies to both marked rows
        folder_select = modal.query_one("#select-plan-folder-override", Select)
        folder_select.value = "Finance/Invoices"
        await pilot.pause()
        modal.query_one("#btn-apply-folder-override", Button).press()
        await pilot.pause()
        assert batch_plan.items[0].target_folder == "Finance/Invoices"
        assert batch_plan.items[1].target_folder == "Finance/Invoices"
        assert batch_plan.items[2].target_folder == "Receipts"

        # Invalid folder override announces error without crashing
        modal.apply_folder_override("../escape")
        await pilot.pause()
        assert modal.last_announcement is not None
        assert "Invalid folder override" in modal.last_announcement

        # Scoped conflict policy (Selected) updates only the 2 marked rows
        modal.query_one("#btn-policy-skip", Button).press()
        await pilot.pause()
        assert batch_plan.items[0].conflict_policy == "skip"
        assert batch_plan.items[1].conflict_policy == "skip"
        assert batch_plan.items[2].conflict_policy == "rename"

        # Switching to All scope updates every row in the batch
        modal.query_one("#btn-policy-scope-all", Button).press()
        await pilot.pause()
        modal.query_one("#btn-policy-overwrite", Button).press()
        await pilot.pause()
        assert all(it.conflict_policy == "overwrite" for it in batch_plan.items)

        # Keyboard shortcuts: 'c' clears selection, 'a' selects all, 'c' clears again
        table.focus()
        await pilot.press("c")
        await pilot.pause()
        assert len(modal._selected_item_ids) == 0
        await pilot.press("a")
        await pilot.pause()
        assert len(modal._selected_item_ids) == 3
        await pilot.press("c")
        await pilot.pause()
        assert len(modal._selected_item_ids) == 0

        # 'x' excludes highlighted row (row 1), 'p' cycles policy in Selected scope
        modal.set_policy_scope("selected")
        table.move_cursor(row=1)
        await pilot.pause()
        await pilot.press("x")
        await pilot.pause()
        assert batch_plan.items[1].is_excluded is True
        assert batch_plan.items[0].is_excluded is False
        await pilot.press("x")
        await pilot.pause()
        assert batch_plan.items[1].is_excluded is False

        await pilot.press("p")
        await pilot.pause()
        assert batch_plan.items[1].conflict_policy == "skip"
        assert batch_plan.items[0].conflict_policy == "overwrite"

        # 'r' focuses filename rename input; typing triage letters into Input does NOT trigger shortcuts
        await pilot.press("r")
        await pilot.pause()
        rename_inp = modal.query_one("#input-plan-filename-override", Input)
        assert app.focused is rename_inp

        # 'f' focuses folder override input; typing 'a', 'c', 'x', 'p', ' ' inserts text into Input
        table.focus()
        await pilot.press("f")
        await pilot.pause()
        folder_inp = modal.query_one("#input-plan-folder-override", Input)
        assert app.focused is folder_inp
        for ch in ("a", "x", "p", "c", " "):
            await pilot.press(ch)
        await pilot.pause()
        assert folder_inp.value == "axpc "
        assert len(modal._selected_item_ids) == 0
        assert batch_plan.items[1].is_excluded is False

        # Per-item filename rename updates collision warnings and plan lines immediately
        folder_inp.value = ""
        rename_inp.value = "invoice_feb_clean.pdf"
        await pilot.pause()
        modal.query_one("#btn-apply-filename-override", Button).press()
        await pilot.pause()
        assert batch_plan.items[1].target_filename == "invoice_feb_clean.pdf"
        assert batch_plan.items[1].has_collision is False
        assert modal.query_one("#drop-plan-warnings", Static).has_class("hidden")
        assert "invoice_feb_clean.pdf" in str(
            modal.query_one("#drop-plan-tree", Static).render()
        )


@pytest.mark.anyio
async def test_dropzone_primary_coordinator_partial_failure_retains_failed_and_excluded(
    tmp_path, monkeypatch
):
    """Primary DropBatchCoordinator partial failure propagates failed_items, keeps modal open, and surfaces reasons."""
    from typing import Any, cast

    from textual.coordinate import Coordinate
    from textual.widgets import DataTable, Label

    from app.core.pipeline import (
        DropBatchGroupPlan,
        DropBatchPlan,
        DropBatchPlanItem,
        DropBatchResult,
    )
    from app.ui.notifications import NotificationManager

    settings = DummySettings(tmp_path)
    src_dir = tmp_path / "src"
    dest_dir = tmp_path / "dest"
    src_dir.mkdir()
    dest_dir.mkdir()

    ok_file = src_dir / "ok.pdf"
    fail_file = src_dir / "locked.pdf"
    excl_file = src_dir / "keep_me.pdf"
    ok_file.write_text("ok")
    fail_file.write_text("locked")
    excl_file.write_text("excluded")

    home_dir = os.path.expanduser("~")
    raw_reason = f"[Errno 13] Permission denied: {home_dir}/secret.pdf"

    batch_plan = DropBatchPlan(
        validated_paths=[str(ok_file), str(fail_file), str(excl_file)],
        issues=[],
        resolved_dest=str(dest_dir),
        groups=[
            DropBatchGroupPlan(
                source_root=str(src_dir),
                rel_files=["ok.pdf", "locked.pdf", "keep_me.pdf"],
                target_paths=[str(ok_file), str(fail_file), str(excl_file)],
                session=None,
                pipeline=cast(Any, None),
                plan={},
            )
        ],
        items=[
            DropBatchPlanItem(
                item_id="i1",
                queue_priority=0,
                source_root=str(src_dir),
                source_path=str(ok_file.resolve()),
                dest_base_dir=str(dest_dir),
                target_folder="Documents",
                target_filename="ok.pdf",
                dest_path=str(dest_dir / "Documents" / "ok.pdf"),
            ),
            DropBatchPlanItem(
                item_id="i2",
                queue_priority=1,
                source_root=str(src_dir),
                source_path=str(fail_file.resolve()),
                dest_base_dir=str(dest_dir),
                target_folder="Documents",
                target_filename="locked.pdf",
                dest_path=str(dest_dir / "Documents" / "locked.pdf"),
            ),
            DropBatchPlanItem(
                item_id="i3",
                queue_priority=2,
                source_root=str(src_dir),
                source_path=str(excl_file.resolve()),
                dest_base_dir=str(dest_dir),
                target_folder="Documents",
                target_filename="keep_me.pdf",
                dest_path=str(dest_dir / "Documents" / "keep_me.pdf"),
                is_excluded=True,
            ),
        ],
    )

    class _StubPartialCoordinator:
        def execute_batch(self, plan, **_kwargs):
            return DropBatchResult(
                session_id="sess-partial-1",
                resolved_dest=str(dest_dir),
                moved_count=1,
                failed_count=1,
                failed=[{"source": str(fail_file.resolve()), "reason": raw_reason}],
                target_results=[{"base_dir": str(src_dir), "summary": {"moved": 1}}],
            )

        def close_batch(self, plan):
            pass

    events_captured: list[dict] = []
    nm = NotificationManager.get_instance()
    monkeypatch.setattr(nm, "_custom_handlers", [events_captured.append])

    app = ModalTestApp(settings=settings, base_dir=str(tmp_path))
    async with app.run_test(size=(120, 44)) as pilot:
        await pilot.pause()
        modal = app.screen
        assert isinstance(modal, DropZoneModal)

        modal.stage_paths(f"{ok_file}\n{fail_file}\n{excl_file}")
        await _wait_for(app, pilot, lambda: not modal._staging_active)

        modal._submitted_paths = {
            modal._norm_path(str(ok_file.resolve())),
            modal._norm_path(str(fail_file.resolve())),
            modal._norm_path(str(excl_file.resolve())),
        }
        modal._coordinator = _StubPartialCoordinator()
        modal._pending_batch_plan = batch_plan

        modal.run_drop_execute_worker()
        await _wait_for(app, pilot, lambda: modal.processed_result is not None)
        await pilot.pause()

        # Modal stays open with failed + excluded items retained and succeeded item pruned
        assert app.screen is modal
        res = modal.processed_result
        assert res is not None
        assert res["status"] == "partial"
        assert res["processed_count"] == 1
        assert res["failed_count"] == 1
        assert res["failed_files"] == 1
        assert len(res["failed_items"]) == 1
        assert res["failed_items"][0]["source"] == str(fail_file.resolve())
        assert "Permission denied" in res["failed_items"][0]["reason"]
        assert home_dir not in res["failed_items"][0]["reason"]

        retained_by_name = {item["filename"]: item for item in modal.staged_items}
        assert set(retained_by_name.keys()) == {"locked.pdf", "keep_me.pdf"}
        assert retained_by_name["locked.pdf"]["status"] == "Failed"
        assert "Permission denied" in retained_by_name["locked.pdf"]["error"]
        assert home_dir not in retained_by_name["locked.pdf"]["error"]
        assert retained_by_name["keep_me.pdf"]["status"] == "Ready"

        # Table and metadata preview surface failure reason cleanly
        table = modal.query_one("#dropzone-staging-table", DataTable)
        status_cell = str(table.get_cell_at(Coordinate(0, 0)))
        assert "Failed" in status_cell
        assert "Permission denied" in status_cell
        preview_status = str(modal.query_one("#preview-status", Label).render())
        assert "Failed" in preview_status
        assert "Permission denied" in preview_status

        # Warning toast emitted and status updated
        assert any(
            ev.get("type") == "warning" and "locked.pdf" in ev.get("message", "")
            for ev in events_captured
        )
        status_text = str(modal.query_one("#dropzone-status", Label).render())
        assert "locked.pdf" in status_text
        assert "2 staged item(s) remain" in status_text


@pytest.mark.anyio
async def test_dropzone_primary_coordinator_total_failure_stays_open_and_emits_error_toast(
    tmp_path, monkeypatch
):
    """Primary DropBatchCoordinator total failure emits error toast, retains all failed items, and stays open."""
    from typing import Any, cast

    from app.core.pipeline import (
        DropBatchGroupPlan,
        DropBatchPlan,
        DropBatchPlanItem,
        DropBatchResult,
    )
    from app.ui.notifications import NotificationManager

    settings = DummySettings(tmp_path)
    src_dir = tmp_path / "src"
    dest_dir = tmp_path / "dest"
    src_dir.mkdir()
    dest_dir.mkdir()

    f1 = src_dir / "a.pdf"
    f2 = src_dir / "b.pdf"
    f1.write_text("a")
    f2.write_text("b")

    batch_plan = DropBatchPlan(
        validated_paths=[str(f1), str(f2)],
        issues=[],
        resolved_dest=str(dest_dir),
        groups=[
            DropBatchGroupPlan(
                source_root=str(src_dir),
                rel_files=["a.pdf", "b.pdf"],
                target_paths=[str(f1), str(f2)],
                session=None,
                pipeline=cast(Any, None),
                plan={},
            )
        ],
        items=[
            DropBatchPlanItem(
                item_id="i1",
                queue_priority=0,
                source_root=str(src_dir),
                source_path=str(f1.resolve()),
                dest_base_dir=str(dest_dir),
                target_folder="Documents",
                target_filename="a.pdf",
                dest_path=str(dest_dir / "Documents" / "a.pdf"),
            ),
            DropBatchPlanItem(
                item_id="i2",
                queue_priority=1,
                source_root=str(src_dir),
                source_path=str(f2.resolve()),
                dest_base_dir=str(dest_dir),
                target_folder="Documents",
                target_filename="b.pdf",
                dest_path=str(dest_dir / "Documents" / "b.pdf"),
            ),
        ],
    )

    class _StubFailCoordinator:
        def execute_batch(self, plan, **_kwargs):
            return DropBatchResult(
                session_id=None,
                resolved_dest=str(dest_dir),
                moved_count=0,
                failed_count=2,
                failed=[
                    {"source": "a.pdf", "reason": "Disk full"},
                    {"source": str(f2.resolve()), "reason": "Access denied"},
                ],
                target_results=[{"base_dir": str(src_dir), "summary": {"moved": 0}}],
            )

        def close_batch(self, plan):
            pass

    events_captured: list[dict] = []
    nm = NotificationManager.get_instance()
    monkeypatch.setattr(nm, "_custom_handlers", [events_captured.append])

    app = ModalTestApp(settings=settings, base_dir=str(tmp_path))
    async with app.run_test(size=(120, 44)) as pilot:
        await pilot.pause()
        modal = app.screen
        assert isinstance(modal, DropZoneModal)

        modal.stage_paths(f"{f1}\n{f2}")
        await _wait_for(app, pilot, lambda: not modal._staging_active)

        modal._submitted_paths = {
            modal._norm_path(str(f1.resolve())),
            modal._norm_path(str(f2.resolve())),
        }
        modal._coordinator = _StubFailCoordinator()
        modal._pending_batch_plan = batch_plan

        modal.run_drop_execute_worker()
        await _wait_for(app, pilot, lambda: modal.processed_result is not None)
        await pilot.pause()

        assert app.screen is modal
        res = modal.processed_result
        assert res is not None
        assert res["status"] == "failed"
        assert res["processed_count"] == 0
        assert res["failed_count"] == 2
        assert res["failed_files"] == 2
        assert len(res["failed_items"]) == 2
        assert res["failed_items"][0]["source"] == str(f1.resolve())
        assert all(item["status"] == "Failed" for item in modal.staged_items)
        assert len(modal.staged_items) == 2

        assert any(
            ev.get("type") == "error" and "Disk full" in ev.get("message", "")
            for ev in events_captured
        )


def test_dropzone_finalize_matches_dropped_directories_for_failed_excluded_and_succeeded(
    tmp_path, mocker
):
    """_finalize_drop_execution retains dropped directory entries when any child fails or is excluded, and prunes succeeded ones."""
    settings = DummySettings(tmp_path)
    modal = DropZoneModal(settings=settings, base_dir=str(tmp_path))

    dir_ok = tmp_path / "dir_ok"
    dir_fail = tmp_path / "dir_fail"
    dir_excl = tmp_path / "dir_excl"
    for d in (dir_ok, dir_fail, dir_excl):
        d.mkdir()
    ok_child = dir_ok / "ok.pdf"
    fail_child = dir_fail / "bad.pdf"
    excl_child = dir_excl / "skip.pdf"
    ok_child.write_text("ok")
    fail_child.write_text("bad")
    excl_child.write_text("skip")

    modal.staged_items = [
        {
            "path": str(dir_ok),
            "filename": "dir_ok",
            "extension": "",
            "size": 0,
            "size_str": "0 B",
            "status": "Ready",
        },
        {
            "path": str(dir_fail),
            "filename": "dir_fail",
            "extension": "",
            "size": 0,
            "size_str": "0 B",
            "status": "Ready",
        },
        {
            "path": str(dir_excl),
            "filename": "dir_excl",
            "extension": "",
            "size": 0,
            "size_str": "0 B",
            "status": "Ready",
        },
    ]
    modal._submitted_paths = {
        modal._norm_path(str(dir_ok)),
        modal._norm_path(str(dir_fail)),
        modal._norm_path(str(dir_excl)),
    }

    dismiss_mock = mocker.patch.object(modal, "dismiss")
    mocker.patch.object(modal, "_refresh_table")
    mocker.patch.object(modal, "update_status_msg")
    mocker.patch("app.ui.modals.drop_zone.notify")

    modal._finalize_drop_execution(
        {
            "status": "partial",
            "processed_count": 1,
            "failed_files": 1,
            "failed_count": 1,
            "failed_items": [
                {"source": str(fail_child), "reason": "Permission denied"}
            ],
        },
        "Partial failure",
        excluded_paths=[str(excl_child)],
        active_paths=[str(ok_child), str(fail_child)],
    )

    dismiss_mock.assert_not_called()
    by_name = {item["filename"]: item for item in modal.staged_items}
    assert set(by_name.keys()) == {"dir_fail", "dir_excl"}
    assert by_name["dir_fail"]["status"] == "Failed"
    assert "bad.pdf: Permission denied" in by_name["dir_fail"]["error"]
    assert by_name["dir_excl"]["status"] == "Ready"


@pytest.mark.anyio
async def test_tui_on_drop_done_handles_partial_and_failed_status_and_rescan(
    tmp_path, monkeypatch
):
    """AutoSorterTUI.action_open_dropzone on_drop_done reports failure counts accurately and skips rescan when processed_count == 0."""
    from app.ui.notifications import NotificationManager

    settings = DummySettings(tmp_path)
    tui = AutoSorterTUI(settings=settings, base_dir=str(tmp_path), skip_wizard=True)

    scan_calls: list[str] = []
    monkeypatch.setattr(tui, "action_scan_directory", lambda: scan_calls.append("scan"))

    events_captured: list[dict] = []
    nm = NotificationManager.get_instance()
    monkeypatch.setattr(nm, "_custom_handlers", [events_captured.append])

    async with tui.run_test(size=(120, 44)) as pilot:
        await pilot.pause()

        # Total failure: error toast, assertive announcement with failure count, NO rescan
        tui.action_open_dropzone()
        await _wait_for(tui, pilot, lambda: isinstance(tui.screen, DropZoneModal))
        dz1 = tui.screen
        assert isinstance(dz1, DropZoneModal)
        dz1._last_completed_result = {
            "status": "failed",
            "processed_count": 0,
            "failed_files": 2,
            "failed_count": 2,
            "failed_items": [
                {"source": str(tmp_path / "a.pdf"), "reason": "Disk full"},
                {"source": str(tmp_path / "b.pdf"), "reason": "Permission denied"},
            ],
            "destination_dir": str(tmp_path),
        }
        await pilot.press("escape")
        await _wait_for(tui, pilot, lambda: not isinstance(tui.screen, DropZoneModal))
        await pilot.pause()

        assert scan_calls == []
        assert tui.last_announcement is not None
        assert "failed" in tui.last_announcement.lower()
        assert "2" in tui.last_announcement
        assert "organized" not in tui.last_announcement.lower()
        assert any(ev.get("type") == "error" for ev in events_captured)

        # Partial failure: warning toast, announcement with both counts, DOES rescan
        events_captured.clear()
        tui.action_open_dropzone()
        await _wait_for(tui, pilot, lambda: isinstance(tui.screen, DropZoneModal))
        dz2 = tui.screen
        assert isinstance(dz2, DropZoneModal)
        dz2._last_completed_result = {
            "status": "partial",
            "processed_count": 1,
            "failed_files": 1,
            "failed_count": 1,
            "failed_items": [
                {"source": str(tmp_path / "b.pdf"), "reason": "Permission denied"}
            ],
            "destination_dir": str(tmp_path),
        }
        await pilot.press("escape")
        await _wait_for(tui, pilot, lambda: not isinstance(tui.screen, DropZoneModal))
        await pilot.pause()

        assert len(scan_calls) == 1
        assert tui.last_announcement is not None
        assert "1 item(s) organized" in tui.last_announcement
        assert "1 item(s) failed" in tui.last_announcement
        assert any(ev.get("type") == "warning" for ev in events_captured)


@pytest.mark.anyio
async def test_drop_plan_confirm_modal_inline_error_banner_and_clearing(tmp_path):
    """DropPlanConfirmModal renders visible inline error banner for invalid overrides and all-excluded confirm, and clears on valid edits."""
    from textual.app import App
    from textual.widgets import Button, Static

    from app.core.pipeline import DropBatchPlan, DropBatchPlanItem

    src_dir = tmp_path / "src"
    dest_dir = tmp_path / "dest"
    src_dir.mkdir()
    dest_dir.mkdir()

    f1 = src_dir / "report.pdf"
    f1.write_text("report")

    batch_plan = DropBatchPlan(
        validated_paths=[str(f1)],
        issues=[],
        resolved_dest=str(dest_dir),
        groups=[],
        items=[
            DropBatchPlanItem(
                item_id="item-1",
                queue_priority=0,
                source_root=str(src_dir),
                source_path=str(f1),
                dest_base_dir=str(dest_dir),
                target_folder="Documents",
                target_filename="report.pdf",
                dest_path=str(dest_dir / "Documents" / "report.pdf"),
            )
        ],
        plan_lines=["report.pdf -> Documents/report.pdf"],
    )

    class _StubCoord:
        def apply_user_overrides(
            self, plan, *, conflict_policy=None, item_overrides=None
        ):
            if conflict_policy is not None:
                plan.conflict_policy = conflict_policy
                for it in plan.items:
                    it.conflict_policy = conflict_policy
            if item_overrides:
                for it in plan.items:
                    ov = item_overrides.get(it.item_id)
                    if not ov:
                        continue
                    if "is_excluded" in ov:
                        it.is_excluded = bool(ov["is_excluded"])
                    if "conflict_policy" in ov:
                        it.conflict_policy = str(ov["conflict_policy"])
                    if "target_folder" in ov:
                        tf = str(ov["target_folder"])
                        if ".." in tf:
                            raise ValueError("Cannot traverse parent directories.")
                        it.target_folder = tf
                    if "target_filename" in ov:
                        fn = str(ov["target_filename"])
                        if "/" in fn or "\\" in fn:
                            raise ValueError("Filename cannot contain path separators.")
                        it.target_filename = fn
            return plan

    modal = DropPlanConfirmModal(
        summary="Move 1 file(s)?",
        plan_lines=list(batch_plan.plan_lines),
        batch_plan=batch_plan,
        coordinator=_StubCoord(),
    )

    class _BannerApp(App):
        def on_mount(self) -> None:
            self.push_screen(modal)

    app = _BannerApp()
    async with app.run_test(size=(100, 40)) as pilot:
        await pilot.pause()

        banner = modal.query_one("#drop-plan-error-banner", Static)
        assert banner.has_class("hidden")

        # 1. Invalid folder override shows inline banner + announcement
        modal.apply_folder_override("../escape")
        await pilot.pause()
        assert not banner.has_class("hidden")
        assert "Invalid folder override" in str(banner.render())
        assert modal.last_announcement is not None
        assert "Invalid folder override" in modal.last_announcement

        # Valid policy update clears banner
        modal.set_conflict_policy("skip")
        await pilot.pause()
        assert banner.has_class("hidden")

        # 2. Empty filename override shows inline banner
        modal.apply_filename_override("")
        await pilot.pause()
        assert not banner.has_class("hidden")
        assert "filename cannot be empty" in str(banner.render()).lower()

        # Selection toggle clears banner
        modal.toggle_row_selection()
        await pilot.pause()
        assert banner.has_class("hidden")

        # 3. Invalid filename override shows inline banner
        modal.apply_filename_override("nested/bad.pdf")
        await pilot.pause()
        assert not banner.has_class("hidden")
        assert "Invalid filename override" in str(banner.render())

        # Valid filename rename clears banner
        modal.apply_filename_override("clean_report.pdf")
        await pilot.pause()
        assert banner.has_class("hidden")

        # 4. Confirming with all items excluded shows inline banner and blocks dismissal
        modal.toggle_selected_exclusion()
        await pilot.pause()
        modal.query_one("#btn-confirm-drop-plan", Button).press()
        await pilot.pause()
        assert app.screen is modal
        assert not banner.has_class("hidden")
        assert "All items are excluded" in str(banner.render())
        assert modal.last_announcement is not None
        assert "All items are excluded" in modal.last_announcement

        # Re-including item clears banner
        modal.toggle_selected_exclusion()
        await pilot.pause()
        assert banner.has_class("hidden")


@pytest.mark.anyio
async def test_drop_plan_confirm_modal_in_place_selection_and_override_updates(
    tmp_path,
):
    """Selection toggles and item overrides update DataTable cells in place with zero clear/add_row/scandir calls."""
    from unittest import mock

    from textual.coordinate import Coordinate
    from textual.widgets import DataTable, Select

    from app.core.pipeline import DropBatchPlan, DropBatchPlanItem

    dest_dir = tmp_path / "dest"
    (dest_dir / "Finance" / "Invoices").mkdir(parents=True)
    (dest_dir / "Receipts").mkdir(parents=True)

    items = [
        DropBatchPlanItem(
            item_id="item_1",
            queue_priority=0,
            source_root=str(tmp_path),
            source_path=str(tmp_path / "alpha.pdf"),
            dest_base_dir=str(dest_dir),
            target_folder="Finance",
            target_filename="alpha.pdf",
            dest_path=str(dest_dir / "Finance" / "alpha.pdf"),
            conflict_policy="rename",
        ),
        DropBatchPlanItem(
            item_id="item_2",
            queue_priority=1,
            source_root=str(tmp_path),
            source_path=str(tmp_path / "beta.pdf"),
            dest_base_dir=str(dest_dir),
            target_folder="Receipts",
            target_filename="beta.pdf",
            dest_path=str(dest_dir / "Receipts" / "beta.pdf"),
            conflict_policy="rename",
        ),
        DropBatchPlanItem(
            item_id="item_3",
            queue_priority=2,
            source_root=str(tmp_path),
            source_path=str(tmp_path / "gamma.pdf"),
            dest_base_dir=str(dest_dir),
            target_folder="Receipts",
            target_filename="gamma.pdf",
            dest_path=str(dest_dir / "Receipts" / "gamma.pdf"),
            conflict_policy="rename",
        ),
    ]
    batch_plan = DropBatchPlan(
        validated_paths=[it.source_path for it in items],
        issues=[],
        resolved_dest=str(dest_dir),
        conflict_policy="rename",
        groups=[],
        items=items,
        warnings=[],
        plan_lines=[f"{it.target_filename} -> {it.target_folder}" for it in items],
    )

    class _StubCoord:
        def apply_user_overrides(
            self,
            plan: DropBatchPlan,
            *,
            conflict_policy: str | None = None,
            item_overrides: dict | None = None,
        ) -> DropBatchPlan:
            if conflict_policy is not None:
                plan.conflict_policy = conflict_policy
                for it in plan.items:
                    it.conflict_policy = conflict_policy
            if item_overrides:
                for it in plan.items:
                    ov = item_overrides.get(it.item_id)
                    if not ov:
                        continue
                    if "is_excluded" in ov:
                        it.is_excluded = bool(ov["is_excluded"])
                    if "conflict_policy" in ov:
                        it.conflict_policy = str(ov["conflict_policy"])
                    if "target_folder" in ov:
                        it.target_folder = str(ov["target_folder"])
                    if "target_filename" in ov:
                        it.target_filename = str(ov["target_filename"])
            return plan

    modal = DropPlanConfirmModal(
        summary="Move 3 file(s)?",
        plan_lines=list(batch_plan.plan_lines),
        batch_plan=batch_plan,
        coordinator=_StubCoord(),
    )

    class _InPlaceApp(App):
        def on_mount(self) -> None:
            self.push_screen(modal)

    app = _InPlaceApp()
    async with app.run_test(size=(120, 44)) as pilot:
        await app.workers.wait_for_complete()
        await pilot.pause(0.05)

        table = modal.query_one("#drop-plan-items-table", DataTable)
        folder_select = modal.query_one("#select-plan-folder-override", Select)
        assert modal._disk_folders_loaded is True
        assert "Finance/Invoices" in modal._cached_disk_folders

        table.focus()
        table.move_cursor(row=1)
        await pilot.pause()
        assert table.cursor_row == 1

        with (
            mock.patch.object(
                DataTable, "clear", autospec=True, wraps=DataTable.clear
            ) as spy_clear,
            mock.patch.object(
                DataTable, "add_row", autospec=True, wraps=DataTable.add_row
            ) as spy_add_row,
            mock.patch.object(
                DataTable, "update_cell", autospec=True, wraps=DataTable.update_cell
            ) as spy_update_cell,
            mock.patch.object(
                Select, "set_options", autospec=True, wraps=Select.set_options
            ) as spy_set_options,
            mock.patch(
                "app.ui.modals.drop_zone.os.scandir",
                side_effect=AssertionError("os.scandir must not run during toggles"),
            ),
        ):
            # Selection toggle updates only the highlighted row's 'sel' cell
            modal.toggle_row_selection()
            await pilot.pause()
            assert spy_clear.call_count == 0
            assert spy_add_row.call_count == 0
            assert spy_set_options.call_count == 0
            assert table.cursor_row == 1
            assert str(table.get_cell_at(Coordinate(0, 0))) == "[ ]"
            assert str(table.get_cell_at(Coordinate(1, 0))) == "[x]"
            assert str(table.get_cell_at(Coordinate(2, 0))) == "[ ]"
            assert (
                str(modal.query_one("#btn-policy-scope-selected", Button).label)
                == "Scope: Selected (1)"
            )
            assert spy_update_cell.call_count == 1
            _, args, kwargs = spy_update_cell.mock_calls[0]
            assert args[1] == "item_2"
            assert args[2] == "sel"
            assert kwargs.get("update_width") is False

            # Select all updates only previously unselected rows
            spy_update_cell.reset_mock()
            modal.select_all_rows()
            await pilot.pause()
            assert spy_clear.call_count == 0
            assert spy_add_row.call_count == 0
            assert spy_set_options.call_count == 0
            assert table.cursor_row == 1
            assert spy_update_cell.call_count == 2
            assert str(table.get_cell_at(Coordinate(0, 0))) == "[x]"
            assert str(table.get_cell_at(Coordinate(1, 0))) == "[x]"
            assert str(table.get_cell_at(Coordinate(2, 0))) == "[x]"
            assert (
                str(modal.query_one("#btn-policy-scope-selected", Button).label)
                == "Scope: Selected (3)"
            )

            # Clear selection updates only previously selected rows
            spy_update_cell.reset_mock()
            modal.clear_row_selection()
            await pilot.pause()
            assert spy_clear.call_count == 0
            assert spy_add_row.call_count == 0
            assert spy_set_options.call_count == 0
            assert table.cursor_row == 1
            assert spy_update_cell.call_count == 3
            assert str(table.get_cell_at(Coordinate(0, 0))) == "[ ]"
            assert str(table.get_cell_at(Coordinate(1, 0))) == "[ ]"
            assert str(table.get_cell_at(Coordinate(2, 0))) == "[ ]"

            # Non-folder overrides update changed cells in place and skip set_options
            spy_update_cell.reset_mock()
            modal.set_conflict_policy("skip", selected_only=True)
            await pilot.pause()
            assert spy_clear.call_count == 0
            assert spy_add_row.call_count == 0
            assert spy_set_options.call_count == 0
            assert table.cursor_row == 1
            assert str(table.get_cell_at(Coordinate(1, 4))) == "skip"
            assert spy_update_cell.call_count == 1
            _, args, kwargs = spy_update_cell.mock_calls[0]
            assert args[1] == "item_2"
            assert args[2] == "policy"
            assert kwargs.get("update_width") is True

            modal.toggle_selected_exclusion()
            await pilot.pause()
            assert spy_clear.call_count == 0
            assert spy_add_row.call_count == 0
            assert spy_set_options.call_count == 0
            assert str(table.get_cell_at(Coordinate(1, 1))) == "Excluded"

            modal.apply_filename_override("beta_renamed.pdf")
            await pilot.pause()
            assert spy_clear.call_count == 0
            assert spy_add_row.call_count == 0
            assert spy_set_options.call_count == 0
            assert "beta_renamed.pdf" in str(table.get_cell_at(Coordinate(1, 2)))

            # Custom folder override updates target_folder cell in place and adds option without rescanning disk
            modal.apply_folder_override("CustomNew/Sub")
            await pilot.pause()
            assert spy_clear.call_count == 0
            assert spy_add_row.call_count == 0
            assert spy_set_options.call_count == 1
            assert str(table.get_cell_at(Coordinate(1, 3))) == "CustomNew/Sub"
            folder_select.value = "CustomNew/Sub"
            assert folder_select.value == "CustomNew/Sub"

            # Re-applying the same folder leaves options unchanged and skips set_options
            modal.apply_folder_override("CustomNew/Sub")
            await pilot.pause()
            assert spy_set_options.call_count == 1


@pytest.mark.anyio
async def test_drop_plan_confirm_modal_table_rebuild_fallback_on_length_reorder_and_duplicates(
    tmp_path,
):
    """_refresh_plan_view falls back safely to full rebuild when item IDs reorder, resize, or duplicate."""
    from textual.coordinate import Coordinate
    from textual.widgets import DataTable

    from app.core.pipeline import DropBatchPlan, DropBatchPlanItem

    dest_dir = tmp_path / "dest"
    dest_dir.mkdir()

    def _make_item(item_id: str, name: str) -> DropBatchPlanItem:
        return DropBatchPlanItem(
            item_id=item_id,
            queue_priority=0,
            source_root=str(tmp_path),
            source_path=str(tmp_path / name),
            dest_base_dir=str(dest_dir),
            target_folder="Docs",
            target_filename=name,
            dest_path=str(dest_dir / "Docs" / name),
            conflict_policy="rename",
        )

    item_1 = _make_item("item_1", "one.pdf")
    item_2 = _make_item("item_2", "two.pdf")
    item_3 = _make_item("item_3", "three.pdf")

    batch_plan = DropBatchPlan(
        validated_paths=[item_1.source_path, item_2.source_path],
        issues=[],
        resolved_dest=str(dest_dir),
        conflict_policy="rename",
        groups=[],
        items=[item_1, item_2],
        warnings=[],
        plan_lines=["one.pdf -> Docs", "two.pdf -> Docs"],
    )
    modal = DropPlanConfirmModal(
        summary="Move 2 file(s)?",
        plan_lines=list(batch_plan.plan_lines),
        batch_plan=batch_plan,
    )

    class _FallbackApp(App):
        def on_mount(self) -> None:
            self.push_screen(modal)

    app = _FallbackApp()
    async with app.run_test(size=(120, 44)) as pilot:
        await app.workers.wait_for_complete()
        await pilot.pause(0.05)

        table = modal.query_one("#drop-plan-items-table", DataTable)
        assert modal._table_keyed is True
        assert modal._table_item_ids == ["item_1", "item_2"]

        # 1. Reorder triggers full rebuild and preserves keyed mode
        batch_plan.items = [item_2, item_1]
        modal._refresh_plan_view()
        await pilot.pause()
        assert modal._table_keyed is True
        assert modal._table_item_ids == ["item_2", "item_1"]
        assert str(table.get_cell_at(Coordinate(0, 2))) == "two.pdf"

        # 2. Length change triggers full rebuild
        batch_plan.items = [item_2, item_1, item_3]
        modal._refresh_plan_view()
        await pilot.pause()
        assert modal._table_keyed is True
        assert table.row_count == 3
        assert str(table.get_cell_at(Coordinate(2, 2))) == "three.pdf"

        # 3. Duplicate item_ids fall back to unkeyed rows without DuplicateKey errors
        dup_a = _make_item("dup_id", "dup_a.pdf")
        dup_b = _make_item("dup_id", "dup_b.pdf")
        batch_plan.items = [dup_a, dup_b]
        modal._refresh_plan_view()
        await pilot.pause()
        assert modal._table_keyed is False
        assert table.row_count == 2

        # Selection operations still succeed via fallback rebuild when unkeyed
        modal.toggle_row_selection()
        await pilot.pause()
        assert str(table.get_cell_at(Coordinate(0, 0))) == "[x]"
        modal.select_all_rows()
        await pilot.pause()
        assert str(table.get_cell_at(Coordinate(1, 0))) == "[x]"
        modal.clear_row_selection()
        await pilot.pause()
        assert str(table.get_cell_at(Coordinate(0, 0))) == "[ ]"


@pytest.mark.anyio
async def test_drop_plan_confirm_modal_invalidates_disk_folder_cache_when_base_dirs_change(
    tmp_path,
):
    """Changing batch_plan destination base_dirs invalidates cached disk folders and rescans."""
    from textual.widgets import Select

    from app.core.pipeline import DropBatchPlan, DropBatchPlanItem

    dest_a = tmp_path / "dest_a"
    dest_b = tmp_path / "dest_b"
    (dest_a / "AlphaFolder").mkdir(parents=True)
    (dest_b / "BetaFolder").mkdir(parents=True)

    item = DropBatchPlanItem(
        item_id="item_1",
        queue_priority=0,
        source_root=str(tmp_path),
        source_path=str(tmp_path / "doc.pdf"),
        dest_base_dir=str(dest_a),
        target_folder="Docs",
        target_filename="doc.pdf",
        dest_path=str(dest_a / "Docs" / "doc.pdf"),
        conflict_policy="rename",
    )
    batch_plan = DropBatchPlan(
        validated_paths=[item.source_path],
        issues=[],
        resolved_dest=str(dest_a),
        conflict_policy="rename",
        groups=[],
        items=[item],
        warnings=[],
        plan_lines=["doc.pdf -> Docs"],
    )
    modal = DropPlanConfirmModal(
        summary="Move 1 file(s)?",
        plan_lines=list(batch_plan.plan_lines),
        batch_plan=batch_plan,
    )

    class _BaseDirApp(App):
        def on_mount(self) -> None:
            self.push_screen(modal)

    app = _BaseDirApp()
    async with app.run_test(size=(120, 44)) as pilot:
        await app.workers.wait_for_complete()
        await pilot.pause(0.05)

        assert "AlphaFolder" in modal._cached_disk_folders
        assert "BetaFolder" not in modal._cached_disk_folders

        # Switch base_dirs to dest_b and refresh
        batch_plan.resolved_dest = str(dest_b)
        item.dest_base_dir = str(dest_b)
        stale_opts = {val for _lbl, val in modal._discover_destination_folder_options()}
        assert "AlphaFolder" not in stale_opts
        assert "Docs" in stale_opts

        modal._refresh_plan_view()
        await app.workers.wait_for_complete()
        await pilot.pause(0.05)

        assert "BetaFolder" in modal._cached_disk_folders
        assert "AlphaFolder" not in modal._cached_disk_folders
        folder_select = modal.query_one("#select-plan-folder-override", Select)
        folder_select.value = "BetaFolder"
        assert folder_select.value == "BetaFolder"


@pytest.mark.anyio
async def test_dropzone_multi_batch_staging_appends_incrementally(tmp_path, mocker):
    """Multi-batch directory staging appends rows linearly without per-batch table clears or preview rebuilds."""
    from textual.widgets import DataTable, Label

    from tests.conftest import settle_tui

    settings = DummySettings(tmp_path)
    batch_dir = tmp_path / "batch_60"
    batch_dir.mkdir()
    file_count = 60
    for idx in range(file_count):
        (batch_dir / f"doc_{idx:03d}.txt").write_text(f"document {idx}")

    app = ModalTestApp(settings=settings, base_dir=str(tmp_path))
    async with app.run_test() as pilot:
        await settle_tui(app, pilot)
        modal = app.screen
        assert isinstance(modal, DropZoneModal)
        table = modal.query_one("#dropzone-staging-table", DataTable)

        add_row_spy = mocker.spy(table, "add_row")
        clear_spy = mocker.spy(table, "clear")
        preview_spy = mocker.spy(modal, "update_active_metadata_preview")

        modal.stage_paths(str(batch_dir))
        await settle_tui(app, pilot, passes=4)
        assert not modal._staging_active

        assert len(modal.staged_items) == file_count
        assert len(modal._staged_by_path) == file_count
        assert table.row_count == file_count
        assert add_row_spy.call_count == file_count
        assert clear_spy.call_count == 0
        assert preview_spy.call_count == 1

        preview_path = str(modal.query_one("#preview-path", Label).render())
        preview_mtime = str(modal.query_one("#preview-mtime", Label).render())
        preview_status = str(modal.query_one("#preview-status", Label).render())
        assert modal.staged_items[0]["path"] in preview_path
        assert "N/A" not in preview_mtime
        assert "Ready" in preview_status


@pytest.mark.anyio
async def test_dropzone_duplicate_drop_updates_group_root_and_syncs_index(tmp_path):
    """Duplicate drops update group_root without duplicate rows, and mutations keep _staged_by_path in sync."""
    from textual.widgets import DataTable

    from tests.conftest import settle_tui

    settings = DummySettings(tmp_path)
    root_dir = tmp_path / "drop_root"
    sub_dir = root_dir / "nested"
    sub_dir.mkdir(parents=True)
    report_file = sub_dir / "report.txt"
    report_file.write_text("quarterly report")
    ignored_file = root_dir / "scratch.tmp"
    ignored_file.write_text("temporary")

    app = ModalTestApp(settings=settings, base_dir=str(tmp_path))
    async with app.run_test() as pilot:
        await settle_tui(app, pilot)
        modal = app.screen
        assert isinstance(modal, DropZoneModal)
        table = modal.query_one("#dropzone-staging-table", DataTable)

        # Stage individual file first (group_root is nested dir)
        modal.stage_paths(str(report_file))
        await settle_tui(app, pilot, passes=4)
        assert len(modal.staged_items) == 1
        assert modal.staged_items[0]["group_root"] == str(sub_dir)
        assert table.row_count == 1

        # Stage parent directory containing report_file + another supported file
        extra_file = root_dir / "summary.txt"
        extra_file.write_text("summary")
        modal.stage_paths(str(root_dir))
        await settle_tui(app, pilot, passes=4)
        assert len(modal.staged_items) == 2
        assert len(modal._staged_by_path) == 2
        assert table.row_count == 2
        report_entry = modal._staged_by_path[str(report_file)]
        assert report_entry["group_root"] == str(root_dir)

        # Stage ignored file directly so it enters the queue as Unsupported, then filter it out
        modal.stage_paths(str(ignored_file))
        await settle_tui(app, pilot, passes=4)
        assert len(modal.staged_items) == 3
        assert str(ignored_file) in modal._staged_by_path

        modal.filter_unsupported_items()
        await settle_tui(app, pilot)
        assert len(modal.staged_items) == 2
        assert set(modal._staged_by_path.keys()) == {str(report_file), str(extra_file)}

        # remove_selected_item removes one item from staged_items and index
        modal.remove_selected_item()
        await settle_tui(app, pilot)
        assert len(modal.staged_items) == 1
        assert len(modal._staged_by_path) == 1
        assert modal.staged_items[0]["path"] in modal._staged_by_path

        # clear_queue clears remaining item from both staged_items and _staged_by_path
        modal.clear_queue()
        await settle_tui(app, pilot)
        assert modal.staged_items == []
        assert modal._staged_by_path == {}

        # Defensive rebuild when modal.staged_items is assigned directly in tests
        manual_entry = {
            "path": str(report_file),
            "filename": "report.txt",
            "extension": ".txt",
            "size": 16,
            "size_str": "16 B",
            "status": "Ready",
            "group_root": str(sub_dir),
        }
        modal.staged_items = [manual_entry]
        assert modal._staged_by_path == {}
        added = modal._merge_staged_entries([(dict(manual_entry), str(root_dir))])
        assert added == []
        assert len(modal.staged_items) == 1
        assert modal.staged_items[0]["group_root"] == str(root_dir)
        assert set(modal._staged_by_path.keys()) == {str(report_file)}

        # clear_queue clears both staged_items and _staged_by_path
        modal.clear_queue()
        await settle_tui(app, pilot)
        assert modal.staged_items == []
        assert modal._staged_by_path == {}


@pytest.mark.anyio
async def test_dropzone_incremental_staging_respects_active_filter_query(
    tmp_path, mocker
):
    """Active queue filter restricts incrementally appended rows and keeps #btn-process counts accurate."""
    from textual.widgets import DataTable, Input

    from tests.conftest import settle_tui

    settings = DummySettings(tmp_path)
    batch_dir = tmp_path / "filtered_batch"
    batch_dir.mkdir()
    for idx in range(10):
        (batch_dir / f"invoice_{idx:02d}.txt").write_text(f"invoice {idx}")
    for idx in range(25):
        (batch_dir / f"notes_{idx:02d}.txt").write_text(f"notes {idx}")

    app = ModalTestApp(settings=settings, base_dir=str(tmp_path))
    async with app.run_test() as pilot:
        await settle_tui(app, pilot)
        modal = app.screen
        assert isinstance(modal, DropZoneModal)
        table = modal.query_one("#dropzone-staging-table", DataTable)
        filter_inp = modal.query_one("#input-queue-filter", Input)

        filter_inp.value = "invoice"
        await settle_tui(app, pilot)

        add_row_spy = mocker.spy(table, "add_row")
        clear_spy = mocker.spy(table, "clear")

        modal.stage_paths(str(batch_dir))
        await settle_tui(app, pilot, passes=4)
        assert not modal._staging_active

        assert len(modal.staged_items) == 35
        assert table.row_count == 10
        assert add_row_spy.call_count == 10
        assert clear_spy.call_count == 0
        btn_process = modal.query_one("#btn-process", Button)
        assert str(btn_process.label) == "Sort Visible (10/35)"

        # Clearing the filter reveals all staged items
        filter_inp.value = ""
        await settle_tui(app, pilot)
        assert table.row_count == 35
        assert str(btn_process.label) == "Sort Items"


@pytest.mark.anyio
async def test_dropzone_append_staged_rows_initializes_columns_when_empty(tmp_path):
    """_append_staged_rows initializes the five standard columns once if table columns are not yet set."""
    from textual.widgets import DataTable

    from tests.conftest import settle_tui

    settings = DummySettings(tmp_path)
    sample_file = tmp_path / "early.txt"
    sample_file.write_text("early")

    app = ModalTestApp(settings=settings, base_dir=str(tmp_path))
    async with app.run_test() as pilot:
        await settle_tui(app, pilot)
        modal = app.screen
        assert isinstance(modal, DropZoneModal)
        table = modal.query_one("#dropzone-staging-table", DataTable)

        table.clear(columns=True)
        assert len(table.columns) == 0

        entry = {
            "path": str(sample_file),
            "filename": "early.txt",
            "extension": ".txt",
            "size": 5,
            "size_str": "5 B",
            "status": "Ready",
            "group_root": str(tmp_path),
        }
        modal.staged_items.append(entry)
        modal._staged_by_path[entry["path"]] = entry
        modal._append_staged_rows([entry])
        await settle_tui(app, pilot)

        assert len(table.columns) == 5
        assert table.row_count == 1
