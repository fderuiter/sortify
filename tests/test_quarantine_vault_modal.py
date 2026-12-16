"""Unit and integration tests for QuarantineVaultModal and quarantine review workflows in Textual TUI."""

import asyncio
import os
from unittest import mock

import pytest
from textual.widgets import Button, Checkbox, DataTable, Input, Label, Select, Static

from smart_autosorter.config import AppSettings
from smart_autosorter.core.db import Database
from smart_autosorter.core.db_conn import clear_connection_cache
from smart_autosorter.core.db_worker import DBWorker
from smart_autosorter.core.quarantine_interceptor import QuarantineInterceptorService
from smart_autosorter.ui.modals.quarantine import QuarantineDismissConfirmModal
from smart_autosorter.ui.tui import AutoSorterTUI, QuarantineVaultModal

pytestmark = pytest.mark.xdist_group(name="tui_recovery_quarantine")


@pytest.fixture
def temp_db(tmp_path):
    """Fixture creating a temporary database for quarantine tests."""
    db_path = str(tmp_path / "test_quarantine.db")
    worker = DBWorker()
    db = Database(db_path=db_path, worker=worker)
    yield db
    worker.stop()
    clear_connection_cache(only_current_and_inactive=False)


@pytest.fixture
def staged_quarantine_item(tmp_path, temp_db):
    """Fixture staging a sample file in quarantine for testing."""
    base_dir = str(tmp_path / "base")
    src_dir = tmp_path / "src"
    src_dir.mkdir(parents=True, exist_ok=True)
    src_file = src_dir / "confidential_record.pdf"
    src_file.write_text("CONFIDENTIAL CLINICAL STUDY DATA - SUBJECT 101")

    service = QuarantineInterceptorService(db=temp_db)
    staged = service.stage_incoming_file(
        source_path=str(src_file),
        base_dir=base_dir,
        original_relative_path="medical/confidential_record.pdf",
        policy_action="QUARANTINE_STAGING",
    )
    return staged, temp_db, base_dir


def test_quarantine_vault_modal_mount_and_a11y(temp_db, tmp_path):
    """Test QuarantineVaultModal composition, layout, controls, and accessibility compliance audit."""

    async def _test():
        modal = QuarantineVaultModal(db=temp_db, base_dir="")
        settings = AppSettings()
        settings._settings_model.AI_CONSENT_GRANTED = True
        app = AutoSorterTUI(settings=settings)

        async with app.run_test() as pilot:
            await app.push_screen(modal)
            await pilot.pause()

            # Verify presence of main UI controls
            table = modal.query_one("#quarantine-table", DataTable)
            assert table is not None

            search_inp = modal.query_one("#quarantine-search-input", Input)
            assert search_inp is not None

            status_sel = modal.query_one("#quarantine-status-filter", Select)
            assert status_sel is not None

            btn_rel = modal.query_one("#btn-quarantine-release", Button)
            assert btn_rel is not None

            btn_dis = modal.query_one("#btn-quarantine-dismiss", Button)
            assert btn_dis is not None

            btn_insp = modal.query_one("#btn-quarantine-reinspect", Button)
            assert btn_insp is not None

            # Verify WCAG accessibility audit compliance
            a11y_result = modal.audit_a11y_compliance()
            assert (
                a11y_result.get("violations") == [] or "violations" not in a11y_result
            )

            # Verify initial accessibility announcement
            last_ann = modal.get_last_announcement()
            assert last_ann is not None

    asyncio.run(_test())


def test_quarantine_vault_modal_records_loading_and_filtering(staged_quarantine_item):
    """Test loading staged items from SQLite, filtering by status/text, and viewing audit logs."""
    staged, db, base_dir = staged_quarantine_item
    job_id = staged["job_id"]

    async def _test():
        modal = QuarantineVaultModal(db=db, base_dir="")
        settings = AppSettings()
        settings._settings_model.AI_CONSENT_GRANTED = True
        app = AutoSorterTUI(settings=settings)

        async with app.run_test() as pilot:
            await app.push_screen(modal)
            await pilot.pause()
            await app.workers.wait_for_complete()
            await pilot.pause()

            table = modal.query_one("#quarantine-table", DataTable)
            assert table.row_count >= 1

            # Detail pane should render audit log timeline
            detail_content = modal.query_one("#quarantine-detail-content", Static)
            content_text = str(getattr(detail_content, "content", detail_content))
            assert job_id in content_text
            assert "Structured Audit Log Timeline" in content_text

            # Test text search filter
            search_inp = modal.query_one("#quarantine-search-input", Input)
            search_inp.value = "nonexistent_term_999"
            await pilot.pause(0.1)
            assert table.row_count == 0

            search_inp.value = "confidential"
            await pilot.pause(0.1)
            assert table.row_count == 1

            # Test status select filter
            status_sel = modal.query_one("#quarantine-status-filter", Select)
            status_sel.value = "RELEASED"
            await pilot.pause(0.1)
            assert table.row_count == 0

            status_sel.value = "STAGED"
            await pilot.pause(0.1)
            assert table.row_count == 1

    asyncio.run(_test())


def test_quarantine_vault_modal_release_action(staged_quarantine_item, tmp_path):
    """Test releasing a quarantined item atomically and checking DB status updated to RELEASED."""
    staged, db, base_dir = staged_quarantine_item
    job_id = staged["job_id"]
    staged_path = staged["staged_filepath"]
    assert os.path.exists(staged_path)

    dest_dir = tmp_path / "released_target"
    dest_file = dest_dir / "confidential_record.pdf"

    async def _test():
        modal = QuarantineVaultModal(db=db, base_dir="")
        settings = AppSettings()
        settings._settings_model.AI_CONSENT_GRANTED = True
        app = AutoSorterTUI(settings=settings)

        async with app.run_test() as pilot:
            await app.push_screen(modal)
            await pilot.pause()
            await app.workers.wait_for_complete()
            await pilot.pause()

            modal.execute_release_async(staged, str(dest_file))
            await app.workers.wait_for_complete()
            await pilot.pause()

            rec = db.get_quarantine_record(job_id)
            assert rec is not None
            assert rec["status"] == "RELEASED"
            assert os.path.exists(dest_file)
            assert not os.path.exists(staged_path)
            assert "Released from quarantine modal" in str(rec["audit_log"])

    asyncio.run(_test())


def test_quarantine_vault_release_button_opens_directory_picker(
    staged_quarantine_item, tmp_path
):
    """Pressing Release opens the folder picker and releases into the chosen folder."""
    from smart_autosorter.ui.tui import DirectorySelectModal

    staged, db, base_dir = staged_quarantine_item
    job_id = staged["job_id"]
    dest_dir = tmp_path / "released_target"
    dest_dir.mkdir()

    async def _test():
        modal = QuarantineVaultModal(db=db, base_dir="")
        settings = AppSettings()
        settings._settings_model.AI_CONSENT_GRANTED = True
        app = AutoSorterTUI(settings=settings)

        async with app.run_test() as pilot:
            await app.push_screen(modal)
            await pilot.pause()
            await app.workers.wait_for_complete()
            await pilot.pause()

            modal.selected_job_id = job_id
            modal.query_one("#btn-quarantine-release", Button).press()
            await pilot.pause()
            assert isinstance(app.screen, DirectorySelectModal)

            app.screen.dismiss(str(dest_dir))
            await pilot.pause()
            await app.workers.wait_for_complete()
            await pilot.pause()

            rec = db.get_quarantine_record(job_id)
            assert rec["status"] == "RELEASED"
            assert (dest_dir / "confidential_record.pdf").exists()

    asyncio.run(_test())


def test_quarantine_vault_modal_dismiss_action(staged_quarantine_item):
    """Test dismissing a quarantine item restores the file and removes the staged copy."""
    staged, db, base_dir = staged_quarantine_item
    job_id = staged["job_id"]
    staged_path = staged["staged_filepath"]
    assert os.path.exists(staged_path)

    async def _test():
        modal = QuarantineVaultModal(db=db, base_dir="")
        settings = AppSettings()
        settings._settings_model.AI_CONSENT_GRANTED = True
        app = AutoSorterTUI(settings=settings)

        async with app.run_test() as pilot:
            await app.push_screen(modal)
            await pilot.pause()
            await app.workers.wait_for_complete()
            await pilot.pause()

            modal.execute_dismiss_async(job_id)
            await app.workers.wait_for_complete()
            await pilot.pause()

            rec = db.get_quarantine_record(job_id)
            assert rec is not None
            assert rec["status"] == "DISMISSED"
            assert not os.path.exists(staged_path)
            assert os.path.exists(
                os.path.join(base_dir, "medical", "confidential_record.pdf")
            )
            assert "Dismissed manually via quarantine vault modal review" in str(
                rec["audit_log"]
            )

    asyncio.run(_test())


def test_quarantine_vault_modal_reinspect_action(staged_quarantine_item):
    """Test triggering forensic re-inspection scan on a quarantined item."""
    staged, db, base_dir = staged_quarantine_item
    job_id = staged["job_id"]

    async def _test():
        modal = QuarantineVaultModal(db=db, base_dir="")
        settings = AppSettings()
        settings._settings_model.AI_CONSENT_GRANTED = True
        app = AutoSorterTUI(settings=settings)

        async with app.run_test() as pilot:
            await app.push_screen(modal)
            await pilot.pause()
            await app.workers.wait_for_complete()
            await pilot.pause()

            modal.execute_reinspect_async(job_id)
            await app.workers.wait_for_complete()
            await pilot.pause()

            rec = db.get_quarantine_record(job_id)
            assert rec is not None
            assert rec["status"] in (
                "QUARANTINED",
                "CLEARED",
                "IN_INSPECTION",
                "RELEASED",
                "MANUAL_REVIEW_REQUIRED",
            )

    asyncio.run(_test())


def test_auto_sorter_tui_ctrl_u_binding():
    """Test pressing ctrl+u in AutoSorterTUI opens QuarantineVaultModal screen."""

    async def _test():
        settings = AppSettings()
        settings._settings_model.AI_CONSENT_GRANTED = True
        app = AutoSorterTUI(settings=settings)

        async with app.run_test() as pilot:
            await pilot.pause()
            await pilot.press("ctrl+u")
            await pilot.pause(0.3)

            assert isinstance(app.screen, QuarantineVaultModal)

    asyncio.run(_test())


def test_quarantine_vault_modal_update_table_selections(staged_quarantine_item):
    """Verify QuarantineVaultModal._update_table_selections updates Sel cells via RowKey membership."""
    staged, db, _base_dir = staged_quarantine_item
    job_id = str(staged["job_id"])

    async def _test() -> None:
        modal = QuarantineVaultModal(db=db, base_dir="")
        settings = AppSettings()
        settings._settings_model.AI_CONSENT_GRANTED = True
        app = AutoSorterTUI(settings=settings)

        async with app.run_test() as pilot:
            await app.push_screen(modal)
            await pilot.pause()
            await app.workers.wait_for_complete()
            await pilot.pause()

            table = modal.query_one("#quarantine-table", DataTable)
            assert table.row_count == 1
            assert str(table.get_cell(job_id, "Sel")) == "[ ]"

            modal.selected_job_ids = {job_id, "nonexistent-job-id"}
            modal._update_table_selections()
            assert str(table.get_cell(job_id, "Sel")) == "[x]"

            modal.selected_job_ids.clear()
            modal._update_table_selections()
            assert str(table.get_cell(job_id, "Sel")) == "[ ]"

            from textual.widgets import Checkbox

            chk = modal.query_one("#chk-select-all", Checkbox)
            chk.toggle()
            for _ in range(20):
                if job_id in modal.selected_job_ids:
                    break
                await pilot.pause(0.05)
            assert job_id in modal.selected_job_ids
            assert str(table.get_cell(job_id, "Sel")) == "[x]"

            chk.toggle()
            for _ in range(20):
                if job_id not in modal.selected_job_ids:
                    break
                await pilot.pause(0.05)
            assert job_id not in modal.selected_job_ids
            assert str(table.get_cell(job_id, "Sel")) == "[ ]"

    asyncio.run(_test())


def test_quarantine_vault_prunes_hidden_selections_and_syncs_controls(
    temp_db, tmp_path
):
    """Filtering removes hidden IDs from selected_job_ids and syncs count and Select All."""
    base_dir = str(tmp_path / "base")
    src_dir = tmp_path / "src"
    src_dir.mkdir(parents=True, exist_ok=True)
    f1 = src_dir / "alpha_report.pdf"
    f2 = src_dir / "beta_invoice.pdf"
    f1.write_text("alpha", encoding="utf-8")
    f2.write_text("beta", encoding="utf-8")

    service = QuarantineInterceptorService(db=temp_db)
    s1 = service.stage_incoming_file(
        source_path=str(f1),
        base_dir=base_dir,
        original_relative_path="docs/alpha_report.pdf",
        policy_action="QUARANTINE_STAGING",
    )
    s2 = service.stage_incoming_file(
        source_path=str(f2),
        base_dir=base_dir,
        original_relative_path="docs/beta_invoice.pdf",
        policy_action="QUARANTINE_STAGING",
    )
    job1 = str(s1["job_id"])
    job2 = str(s2["job_id"])

    async def _test() -> None:
        modal = QuarantineVaultModal(db=temp_db, base_dir="")
        settings = AppSettings()
        settings._settings_model.AI_CONSENT_GRANTED = True
        app = AutoSorterTUI(settings=settings)

        async with app.run_test() as pilot:
            await app.push_screen(modal)
            await pilot.pause()
            await app.workers.wait_for_complete()
            await pilot.pause()

            chk = modal.query_one("#chk-select-all", Checkbox)
            count_lbl = modal.query_one("#lbl-selection-count", Label)
            search_inp = modal.query_one("#quarantine-search-input", Input)

            # Select both records
            modal.selected_job_ids = {job1, job2}
            modal._update_table_selections()
            modal._update_selection_count_label()
            await pilot.pause()
            assert chk.value is True
            assert "Selected: 2/2" in str(count_lbl.render())

            # Filter to only alpha_report.pdf -> job2 is pruned, count is 1/1, Select All checked
            search_inp.value = "alpha_report"
            await pilot.pause(0.1)
            assert modal.selected_job_ids == {job1}
            assert "Selected: 1/1" in str(count_lbl.render())
            assert chk.value is True

            # Clear search -> job1 remains selected, job2 is unselected, Select All unchecked
            search_inp.value = ""
            await pilot.pause(0.1)
            assert modal.selected_job_ids == {job1}
            assert "Selected: 1/2" in str(count_lbl.render())
            assert chk.value is False

            # Filter to no matches -> selection cleared, count 0/0, Select All unchecked
            search_inp.value = "no_matching_record_xyz"
            await pilot.pause(0.1)
            assert modal.selected_job_ids == set()
            assert "Selected: 0/0" in str(count_lbl.render())
            assert chk.value is False

    asyncio.run(_test())


def test_quarantine_vault_batch_actions_target_only_visible_selected_records(
    temp_db, tmp_path
):
    """Release, Dismiss, and Re-inspect only execute on visible selected records in filtered_records."""
    base_dir = str(tmp_path / "base")
    src_dir = tmp_path / "src"
    src_dir.mkdir(parents=True, exist_ok=True)
    f1 = src_dir / "visible_doc.pdf"
    f2 = src_dir / "hidden_doc.pdf"
    f1.write_text("visible", encoding="utf-8")
    f2.write_text("hidden", encoding="utf-8")

    service = QuarantineInterceptorService(db=temp_db)
    s1 = service.stage_incoming_file(
        source_path=str(f1),
        base_dir=base_dir,
        original_relative_path="docs/visible_doc.pdf",
        policy_action="QUARANTINE_STAGING",
    )
    s2 = service.stage_incoming_file(
        source_path=str(f2),
        base_dir=base_dir,
        original_relative_path="docs/hidden_doc.pdf",
        policy_action="QUARANTINE_STAGING",
    )
    job1 = str(s1["job_id"])
    job2 = str(s2["job_id"])
    dest_dir = tmp_path / "release_dest"
    dest_dir.mkdir()

    async def _test() -> None:
        modal = QuarantineVaultModal(db=temp_db, base_dir="")
        settings = AppSettings()
        settings._settings_model.AI_CONSENT_GRANTED = True
        app = AutoSorterTUI(settings=settings)

        async with app.run_test() as pilot:
            await app.push_screen(modal)
            await pilot.pause()
            await app.workers.wait_for_complete()
            await pilot.pause()

            modal.selected_job_ids = {job1, job2}
            modal.query_one("#quarantine-search-input", Input).value = "visible_doc"
            await pilot.pause(0.1)

            # Even if a hidden ID is manually injected, _get_target_job_ids intersects with visible rows
            modal.selected_job_ids.add(job2)
            assert modal._get_target_job_ids() == [job1]

            with mock.patch.object(
                modal, "execute_batch_reinspect_async"
            ) as mock_reinspect:
                modal.action_reinspect_selected()
                mock_reinspect.assert_called_once_with([job1])

            with mock.patch.object(
                modal, "execute_batch_dismiss_async"
            ) as mock_dismiss:
                modal.action_dismiss_selected()
                await pilot.pause()
                assert isinstance(app.screen, QuarantineDismissConfirmModal)
                assert [r.get("job_id") for r in app.screen.target_records] == [job1]
                app.screen.query_one("#btn-dismiss-confirm", Button).press()
                await pilot.pause()
                mock_dismiss.assert_called_once_with([job1], disposition="restore")

            with mock.patch.object(
                modal, "execute_batch_release_async"
            ) as mock_release:
                modal.action_release_selected()
                await pilot.pause()
                app.screen.dismiss(str(dest_dir))
                await pilot.pause()
                mock_release.assert_called_once_with([job1], str(dest_dir))

    asyncio.run(_test())


def test_quarantine_vault_keyboard_navigation_updates_selection_and_actions(
    temp_db, tmp_path
):
    """Moving the row cursor updates selected_job_id, detail pane, and single-item actions."""
    base_dir = str(tmp_path / "base")
    src_dir = tmp_path / "src"
    src_dir.mkdir(parents=True, exist_ok=True)
    f1 = src_dir / "first_doc.pdf"
    f2 = src_dir / "second_doc.pdf"
    f1.write_text("first", encoding="utf-8")
    f2.write_text("second", encoding="utf-8")

    service = QuarantineInterceptorService(db=temp_db)
    service.stage_incoming_file(
        source_path=str(f1),
        base_dir=base_dir,
        original_relative_path="docs/first_doc.pdf",
        policy_action="QUARANTINE_STAGING",
    )
    service.stage_incoming_file(
        source_path=str(f2),
        base_dir=base_dir,
        original_relative_path="docs/second_doc.pdf",
        policy_action="QUARANTINE_STAGING",
    )
    dest_dir = tmp_path / "release_dest"
    dest_dir.mkdir()

    async def _test() -> None:
        modal = QuarantineVaultModal(db=temp_db, base_dir="")
        settings = AppSettings()
        settings._settings_model.AI_CONSENT_GRANTED = True
        app = AutoSorterTUI(settings=settings)

        async with app.run_test(size=(120, 35)) as pilot:
            await app.push_screen(modal)
            await pilot.pause()
            await app.workers.wait_for_complete()
            await pilot.pause()

            assert len(modal.filtered_records) == 2
            first_job = str(modal.filtered_records[0]["job_id"])
            second_job = str(modal.filtered_records[1]["job_id"])

            table = modal.query_one("#quarantine-table", DataTable)
            detail_title = modal.query_one("#quarantine-detail-title", Label)

            assert modal.selected_job_id == first_job
            assert first_job in str(detail_title.render())
            assert modal._get_target_job_ids() == [first_job]

            table.focus()
            await pilot.pause()
            await pilot.press("down")
            await pilot.pause()

            assert table.cursor_row == 1
            assert modal.selected_job_id == second_job
            assert second_job in str(detail_title.render())
            assert modal._get_target_job_ids() == [second_job]

            # Rebuilding the table via _apply_filters preserves cursor and selected_job_id
            modal._apply_filters()
            await pilot.pause()
            assert table.cursor_row == 1
            assert modal.selected_job_id == second_job
            assert second_job in str(detail_title.render())

            with mock.patch.object(
                modal, "execute_batch_reinspect_async"
            ) as mock_reinspect:
                modal.action_reinspect_selected()
                mock_reinspect.assert_called_once_with([second_job])

            with mock.patch.object(
                modal, "execute_batch_dismiss_async"
            ) as mock_dismiss:
                modal.action_dismiss_selected()
                await pilot.pause()
                assert isinstance(app.screen, QuarantineDismissConfirmModal)
                assert [r.get("job_id") for r in app.screen.target_records] == [
                    second_job
                ]
                app.screen.query_one("#btn-dismiss-confirm", Button).press()
                await pilot.pause()
                mock_dismiss.assert_called_once_with(
                    [second_job], disposition="restore"
                )

            with mock.patch.object(
                modal, "execute_batch_release_async"
            ) as mock_release:
                modal.action_release_selected()
                await pilot.pause()
                app.screen.dismiss(str(dest_dir))
                await pilot.pause()
                mock_release.assert_called_once_with([second_job], str(dest_dir))

    asyncio.run(_test())


def test_quarantine_vault_checked_rows_take_precedence_over_highlighted_row(
    temp_db, tmp_path
):
    """Checked rows in selected_job_ids take precedence over the highlighted row for actions."""
    base_dir = str(tmp_path / "base")
    src_dir = tmp_path / "src"
    src_dir.mkdir(parents=True, exist_ok=True)
    f1 = src_dir / "checked_doc.pdf"
    f2 = src_dir / "highlighted_doc.pdf"
    f1.write_text("checked", encoding="utf-8")
    f2.write_text("highlighted", encoding="utf-8")

    service = QuarantineInterceptorService(db=temp_db)
    service.stage_incoming_file(
        source_path=str(f1),
        base_dir=base_dir,
        original_relative_path="docs/checked_doc.pdf",
        policy_action="QUARANTINE_STAGING",
    )
    service.stage_incoming_file(
        source_path=str(f2),
        base_dir=base_dir,
        original_relative_path="docs/highlighted_doc.pdf",
        policy_action="QUARANTINE_STAGING",
    )

    async def _test() -> None:
        modal = QuarantineVaultModal(db=temp_db, base_dir="")
        settings = AppSettings()
        settings._settings_model.AI_CONSENT_GRANTED = True
        app = AutoSorterTUI(settings=settings)

        async with app.run_test(size=(120, 35)) as pilot:
            await app.push_screen(modal)
            await pilot.pause()
            await app.workers.wait_for_complete()
            await pilot.pause()

            assert len(modal.filtered_records) == 2
            first_job = str(modal.filtered_records[0]["job_id"])
            second_job = str(modal.filtered_records[1]["job_id"])

            table = modal.query_one("#quarantine-table", DataTable)
            detail_title = modal.query_one("#quarantine-detail-title", Label)

            # Toggle checkbox on first row via Enter, then move highlight cursor to second row
            table.focus()
            await pilot.pause()
            await pilot.press("enter")
            await pilot.pause()
            assert modal.selected_job_ids == {first_job}
            assert str(table.get_cell(first_job, "Sel")) == "[x]"

            await pilot.press("down")
            await pilot.pause()

            assert modal.selected_job_id == second_job
            assert second_job in str(detail_title.render())
            assert modal.selected_job_ids == {first_job}
            assert modal._get_target_job_ids() == [first_job]

            with mock.patch.object(
                modal, "execute_batch_reinspect_async"
            ) as mock_reinspect:
                modal.action_reinspect_selected()
                mock_reinspect.assert_called_once_with([first_job])

    asyncio.run(_test())


def test_quarantine_dismiss_confirm_modal_lists_targets_and_overflow():
    """QuarantineDismissConfirmModal lists all 3 filenames for 3 items and 5 + (+2 more) for 7 items."""
    three_records = [
        {"job_id": f"qjob_{i}", "original_filepath": f"/docs/file_{i}.pdf"}
        for i in range(1, 4)
    ]
    seven_records = [
        {"job_id": f"qjob_{i}", "original_filepath": f"/docs/file_{i}.pdf"}
        for i in range(1, 8)
    ]

    async def _test() -> None:
        settings = AppSettings()
        settings._settings_model.AI_CONSENT_GRANTED = True
        app = AutoSorterTUI(settings=settings)

        async with app.run_test() as pilot:
            modal_three = QuarantineDismissConfirmModal(three_records)
            await app.push_screen(modal_three)
            await pilot.pause()
            info_three = str(
                modal_three.query_one("#dismiss-target-info", Label).render()
            )
            for i in range(1, 4):
                assert f"file_{i}.pdf" in info_three
                assert f"qjob_{i}" in info_three
            assert "more)" not in info_three
            modal_three.dismiss(None)
            await pilot.pause()

            modal_seven = QuarantineDismissConfirmModal(seven_records)
            await app.push_screen(modal_seven)
            await pilot.pause()
            info_seven = str(
                modal_seven.query_one("#dismiss-target-info", Label).render()
            )
            for i in range(1, 6):
                assert f"file_{i}.pdf" in info_seven
                assert f"qjob_{i}" in info_seven
            assert "file_6.pdf" not in info_seven
            assert "file_7.pdf" not in info_seven
            assert "(+2 more)" in info_seven
            modal_seven.dismiss(None)
            await pilot.pause()

    asyncio.run(_test())


def test_quarantine_modals_escape_bracketed_markup_values(temp_db):
    """Bracketed paths, errors, and audit entries render literally without Rich markup errors."""
    bracketed_record = {
        "job_id": "qjob_[1]_test",
        "original_filepath": "/vault/[red]report[1].pdf",
        "staged_filepath": "/staged/[red]report[1].pdf",
        "status": "QUARANTINED",
        "policy_action": "sensitivity_hold",
        "file_hash": "hash_[1]",
        "base_dir": "/base/[red]dir",
        "error_message": "Scanner failed with [red]error[1]",
        "audit_log": [
            {
                "timestamp": 1700000000,
                "status": "QUARANTINED",
                "details": "Matched tag [red] and group [1]",
            },
            "Raw entry with [red] and [1]",
        ],
    }

    async def _test() -> None:
        modal = QuarantineVaultModal(db=temp_db, base_dir="")
        settings = AppSettings()
        settings._settings_model.AI_CONSENT_GRANTED = True
        app = AutoSorterTUI(settings=settings)

        async with app.run_test() as pilot:
            await app.push_screen(modal)
            await pilot.pause()
            await app.workers.wait_for_complete()
            await pilot.pause()

            modal.records = [bracketed_record]
            modal._apply_filters()
            await pilot.pause()

            title_rendered = str(
                modal.query_one("#quarantine-detail-title", Label).render()
            )
            content_rendered = str(
                modal.query_one("#quarantine-detail-content", Static).render()
            )
            assert "qjob_[1]_test" in title_rendered
            assert "/vault/[red]report[1].pdf" in content_rendered
            assert "Scanner failed with [red]error[1]" in content_rendered
            assert "Matched tag [red] and group [1]" in content_rendered
            assert "Raw entry with [red] and [1]" in content_rendered

            # Also verify QuarantineDismissConfirmModal renders bracketed filenames literally
            confirm = QuarantineDismissConfirmModal([bracketed_record])
            await app.push_screen(confirm)
            await pilot.pause()
            target_rendered = str(
                confirm.query_one("#dismiss-target-info", Label).render()
            )
            assert "[red]report[1].pdf" in target_rendered
            assert "qjob_[1]_test" in target_rendered

    asyncio.run(_test())


def test_quarantine_vault_load_error_panel_and_recovery(staged_quarantine_item):
    """DB fetch failures show escaped error + Ctrl+R hint and clear on successful reload."""
    staged, db, _base_dir = staged_quarantine_item
    job_id = str(staged["job_id"])

    class _FailingDB:
        def get_all_quarantine_records(self):
            raise RuntimeError("SQLite error [red]locked[1]")

        def get_quarantine_records_by_base_dir(self, _base_dir: str):
            raise RuntimeError("SQLite error [red]locked[1]")

    async def _test() -> None:
        modal = QuarantineVaultModal(db=_FailingDB(), base_dir="")
        settings = AppSettings()
        settings._settings_model.AI_CONSENT_GRANTED = True
        app = AutoSorterTUI(settings=settings)

        async with app.run_test() as pilot:
            await app.push_screen(modal)
            await pilot.pause()
            await app.workers.wait_for_complete()
            await pilot.pause()

            title_rendered = str(
                modal.query_one("#quarantine-detail-title", Label).render()
            )
            content_rendered = str(
                modal.query_one("#quarantine-detail-content", Static).render()
            )
            assert "No item selected" not in title_rendered
            assert "Failed to load quarantine records" in title_rendered
            assert "SQLite error [red]locked[1]" in content_rendered
            assert "Ctrl+R" in content_rendered

            # Recover with working DB and refresh
            modal.db = db
            modal.action_refresh_records()
            await pilot.pause()
            await app.workers.wait_for_complete()
            await pilot.pause()

            assert modal._load_error is None
            recovered_title = str(
                modal.query_one("#quarantine-detail-title", Label).render()
            )
            recovered_content = str(
                modal.query_one("#quarantine-detail-content", Static).render()
            )
            assert job_id in recovered_title
            assert "Structured Audit Log Timeline" in recovered_content

    asyncio.run(_test())


def test_quarantine_vault_modal_workspace_scope_badge_and_toggle(temp_db, tmp_path):
    """Non-empty base_dir defaults to Current Workspace, displays scope badge, and toggles to All Workspaces."""
    ws_a = tmp_path / "workspace_a"
    ws_b = tmp_path / "workspace_b"
    src_dir = tmp_path / "src"
    src_dir.mkdir(parents=True, exist_ok=True)
    f_a = src_dir / "alpha_ws_a.pdf"
    f_b = src_dir / "beta_ws_b.pdf"
    f_a.write_text("alpha", encoding="utf-8")
    f_b.write_text("beta", encoding="utf-8")

    service = QuarantineInterceptorService(db=temp_db)
    service.stage_incoming_file(
        source_path=str(f_a),
        base_dir=str(ws_a),
        original_relative_path="docs/alpha_ws_a.pdf",
        policy_action="QUARANTINE_STAGING",
    )
    service.stage_incoming_file(
        source_path=str(f_b),
        base_dir=str(ws_b),
        original_relative_path="docs/beta_ws_b.pdf",
        policy_action="QUARANTINE_STAGING",
    )

    async def _test() -> None:
        settings = AppSettings()
        settings._settings_model.AI_CONSENT_GRANTED = True
        app = AutoSorterTUI(settings=settings)
        modal = QuarantineVaultModal(db=temp_db, base_dir=str(ws_a))

        async with app.run_test(size=(120, 35)) as pilot:
            await app.push_screen(modal)
            await pilot.pause()
            await app.workers.wait_for_complete()
            await pilot.pause()

            scope_sel = modal.query_one("#quarantine-scope-filter", Select)
            badge = modal.query_one("#quarantine-scope-badge", Label)
            table = modal.query_one("#quarantine-table", DataTable)

            assert scope_sel.value == "CURRENT"
            badge_text = str(badge.render())
            assert "Current Workspace" in badge_text
            assert str(ws_a) in badge_text
            assert table.row_count == 1

            # Toggle to All Workspaces -> reloads records from both workspaces
            scope_sel.value = "ALL"
            await pilot.pause()
            await app.workers.wait_for_complete()
            await pilot.pause()

            assert "All Workspaces" in str(badge.render())
            assert table.row_count == 2

            # Toggle back to Current Workspace -> reloads only workspace_a
            scope_sel.value = "CURRENT"
            await pilot.pause()
            await app.workers.wait_for_complete()
            await pilot.pause()

            assert str(ws_a) in str(badge.render())
            assert table.row_count == 1

            # Verify empty base_dir defaults to All Workspaces
            modal_all = QuarantineVaultModal(db=temp_db, base_dir="")
            await app.push_screen(modal_all)
            await pilot.pause()
            await app.workers.wait_for_complete()
            await pilot.pause()

            assert (
                modal_all.query_one("#quarantine-scope-filter", Select).value == "ALL"
            )
            assert "All Workspaces" in str(
                modal_all.query_one("#quarantine-scope-badge", Label).render()
            )
            assert modal_all.query_one("#quarantine-table", DataTable).row_count == 2

    asyncio.run(_test())


def test_quarantine_vault_modal_scope_aware_empty_state(temp_db, tmp_path):
    """Empty scoped workspace names the active directory and guides switching to All Workspaces."""
    ws_empty = tmp_path / "empty_[red]ws"
    ws_other = tmp_path / "other_ws"
    src_dir = tmp_path / "src"
    src_dir.mkdir(parents=True, exist_ok=True)
    f_other = src_dir / "other_hold.pdf"
    f_other.write_text("other", encoding="utf-8")

    service = QuarantineInterceptorService(db=temp_db)
    staged_other = service.stage_incoming_file(
        source_path=str(f_other),
        base_dir=str(ws_other),
        original_relative_path="docs/other_hold.pdf",
        policy_action="QUARANTINE_STAGING",
    )

    async def _test() -> None:
        settings = AppSettings()
        settings._settings_model.AI_CONSENT_GRANTED = True
        app = AutoSorterTUI(settings=settings)
        modal = QuarantineVaultModal(db=temp_db, base_dir=str(ws_empty))

        async with app.run_test(size=(120, 35)) as pilot:
            await app.push_screen(modal)
            await pilot.pause()
            await app.workers.wait_for_complete()
            await pilot.pause()

            table = modal.query_one("#quarantine-table", DataTable)
            assert table.row_count == 0

            detail_title = str(
                modal.query_one("#quarantine-detail-title", Label).render()
            )
            detail_content = str(
                modal.query_one("#quarantine-detail-content", Static).render()
            )
            assert "current workspace" in detail_title.lower()
            assert str(ws_empty) in detail_content
            assert "All Workspaces" in detail_content

            # Switching to All Workspaces reveals the hold from ws_other
            modal.query_one("#quarantine-scope-filter", Select).value = "ALL"
            await pilot.pause()
            await app.workers.wait_for_complete()
            await pilot.pause()

            assert table.row_count == 1
            assert str(staged_other["job_id"]) in str(
                modal.query_one("#quarantine-detail-title", Label).render()
            )

    asyncio.run(_test())


def test_quarantine_vault_modal_uncaught_batch_exception_reports_visible_alert(
    staged_quarantine_item,
):
    """Uncaught batch worker exceptions unlock busy state, update summary banner, notify error, and announce assertively."""
    staged, db, base_dir = staged_quarantine_item
    job_id = str(staged["job_id"])

    async def _test() -> None:
        settings = AppSettings()
        settings._settings_model.AI_CONSENT_GRANTED = True
        app = AutoSorterTUI(settings=settings)
        modal = QuarantineVaultModal(db=db, base_dir=base_dir)

        with (
            mock.patch.object(
                QuarantineInterceptorService,
                "process_quarantine_batch",
                side_effect=RuntimeError("permission denied [red]EACCES[1]"),
            ),
            mock.patch("smart_autosorter.ui.notifications.notify") as mock_notify,
        ):
            async with app.run_test(size=(120, 35)) as pilot:
                await app.push_screen(modal)
                await pilot.pause()
                await app.workers.wait_for_complete()
                await pilot.pause()

                announce_calls: list[tuple[str, str]] = []
                orig_announce = modal.announce

                def _track_announce(message: str, priority: str = "polite") -> None:
                    announce_calls.append((message, priority))
                    orig_announce(message, priority=priority)

                modal.selected_job_id = job_id
                with mock.patch.object(modal, "announce", side_effect=_track_announce):
                    modal.action_reinspect_selected()
                    await app.workers.wait_for_complete()
                    await pilot.pause()

                assert not modal.is_busy
                for sel_id in (
                    "#btn-quarantine-release",
                    "#btn-quarantine-dismiss",
                    "#btn-quarantine-reinspect",
                    "#btn-quarantine-refresh",
                    "#quarantine-scope-filter",
                ):
                    assert modal.query_one(sel_id).disabled is False

                summary = modal.query_one("#quarantine-batch-summary", Static)
                assert summary.has_class("has-errors")
                assert summary.styles.display == "block"
                summary_text = str(summary.render())
                assert "Batch re-inspection failed:" in summary_text
                assert "permission denied [red]EACCES[1]" in summary_text

                mock_notify.assert_called_once()
                notify_args, notify_kwargs = mock_notify.call_args
                assert "Batch re-inspection failed:" in notify_args[0]
                assert notify_kwargs.get("type") == "error"

                assert any(
                    priority == "assertive" and "Batch re-inspection failed:" in msg
                    for msg, priority in announce_calls
                )

    asyncio.run(_test())


def test_quarantine_vault_release_real_directory_modal_with_base_dir(
    staged_quarantine_item, tmp_path
):
    """Pressing Release with a non-empty base_dir opens single-select DirectorySelectModal and releases into the chosen destination."""
    from smart_autosorter.ui.modals.edit import DirectorySelectModal

    staged, db, base_dir = staged_quarantine_item
    job_id = str(staged["job_id"])
    os.makedirs(base_dir, exist_ok=True)
    dest_dir = tmp_path / "chosen_release_dest"
    dest_dir.mkdir()

    async def _test() -> None:
        modal = QuarantineVaultModal(db=db, base_dir=base_dir)
        settings = AppSettings()
        settings._settings_model.AI_CONSENT_GRANTED = True
        app = AutoSorterTUI(settings=settings, base_dir=base_dir, skip_wizard=True)

        async with app.run_test(size=(100, 30)) as pilot:
            await app.push_screen(modal)
            await pilot.pause()
            await app.workers.wait_for_complete()
            await pilot.pause()

            modal.selected_job_id = job_id
            modal.query_one("#btn-quarantine-release", Button).press()
            await pilot.pause(0.1)

            picker = app.screen
            assert isinstance(picker, DirectorySelectModal)
            assert picker.multi_select is False
            assert list(picker.query("#btn-add-dir")) == []
            assert list(picker.query("#btn-clear-sources")) == []
            assert list(picker.query(".btn-remove-source")) == []

            picker.query_one("#input-dir", Input).value = str(dest_dir)
            picker.query_one("#btn-confirm", Button).press()
            await pilot.pause(0.1)
            await app.workers.wait_for_complete()
            await pilot.pause(0.1)

            rec = db.get_quarantine_record(job_id)
            assert rec is not None
            assert rec["status"] == "RELEASED"
            assert (dest_dir / "confidential_record.pdf").exists()
            assert not os.path.exists(os.path.join(base_dir, "confidential_record.pdf"))

    asyncio.run(_test())
