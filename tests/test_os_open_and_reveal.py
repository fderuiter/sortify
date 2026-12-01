"""Integration tests for inline OS open and reveal controls across TUI tree, inspector, palette, modals, and catalog."""

from __future__ import annotations

import os
from pathlib import Path
from unittest.mock import patch

import pytest
from textual.widgets import Button, DataTable, Input, Select, Static, Tree

from app.config import AppSettings
from app.core.audit_reporter import generate_audit_report
from app.core.native_dialog import NativeDialogError
from app.ui.catalog import run_catalog_audit
from app.ui.modals.command_palette import CommandPaletteModal
from app.ui.modals.edit import (
    DuplicateReviewModal,
    InteractiveCollisionResolverModal,
)
from app.ui.modals.help import ShortcutCheatSheetModal
from app.ui.modals.reports import AuditReportModal, ExtractionPreviewModal
from app.ui.modals.session import HistoryModal
from app.ui.tui import AutoSorterTUI

pytestmark = pytest.mark.xdist_group(name="tui")


@pytest.mark.anyio
async def test_tree_shortcuts_inspector_buttons_and_character_gating(tmp_path: Path):
    """Verify Enter on file leaf vs folder, o/Shift+O bindings, inspector buttons, Space toggle, and character gating."""
    ws = tmp_path / "workspace"
    ws.mkdir()
    doc_file = ws / "invoice_2026.txt"
    doc_file.write_text("Quarterly invoice summary", encoding="utf-8")

    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    settings._settings_model.AI_CONSENT_GRANTED = True
    app = AutoSorterTUI(settings=settings, base_dir=str(ws), skip_wizard=True)

    async with app.run_test(size=(120, 40)) as pilot:
        app.plan = {
            "Finance": {
                "invoice_2026.txt": {
                    "__type__": "file",
                    "filepath": str(doc_file),
                    "target_filename": "invoice_2026.txt",
                }
            }
        }
        app.rebuild_tree(run_validation=False)
        await pilot.pause()

        tree = app.query_one("#plan-tree", Tree)
        folder_node = tree.root.children[0]
        file_node = folder_node.children[0]
        tree.focus()

        with (
            patch("app.core.native_dialog.open_path_in_os_viewer") as mock_open,
            patch("app.core.native_dialog.reveal_path_in_file_manager") as mock_reveal,
        ):
            # 1. Enter on folder node toggles expansion without launching external viewer
            tree.move_cursor(folder_node)
            await pilot.pause()
            was_expanded = folder_node.is_expanded
            await pilot.press("enter")
            await pilot.pause()
            assert folder_node.is_expanded != was_expanded
            mock_open.assert_not_called()
            if not folder_node.is_expanded:
                folder_node.expand()
                await pilot.pause()

            # 2. Shift+O on proposed folder reveals existing source parent / workspace directory
            await pilot.press("O")
            await pilot.pause()
            mock_reveal.assert_called_once_with(str(ws))
            mock_reveal.reset_mock()

            # 3. Move cursor to file leaf: Space toggles selection without opening
            tree.move_cursor(file_node)
            app.active_tree_node = file_node
            await pilot.pause()
            await pilot.press("space")
            await pilot.pause()
            assert len(app.selected_paths) == 1
            mock_open.assert_not_called()

            # 4. 'o' opens focused file; 'Shift+O' reveals focused file; 'Enter' on file leaf opens file
            await pilot.press("o")
            await pilot.pause()
            mock_open.assert_called_once_with(str(doc_file))
            mock_open.reset_mock()

            await pilot.press("O")
            await pilot.pause()
            mock_reveal.assert_called_once_with(str(doc_file))
            mock_reveal.reset_mock()

            await pilot.press("enter")
            await pilot.pause()
            mock_open.assert_called_once_with(str(doc_file))
            mock_open.reset_mock()

            # 5. Disable single-character shortcuts: 'o' and 'O' blocked, while Enter and inspector buttons work
            app.settings.ENABLE_CHARACTER_KEY_SHORTCUTS = False
            await pilot.pause()
            assert app.check_action("open_in_os_viewer", (True,)) is False
            assert app.check_action("reveal_in_file_manager", (True,)) is False

            await pilot.press("o")
            await pilot.press("O")
            await pilot.pause()
            mock_open.assert_not_called()
            mock_reveal.assert_not_called()

            await pilot.press("enter")
            await pilot.pause()
            mock_open.assert_called_once_with(str(doc_file))
            mock_open.reset_mock()

            app.query_one("#btn-inspector-open", Button).press()
            await pilot.pause()
            mock_open.assert_called_once_with(str(doc_file))

            app.query_one("#btn-inspector-reveal", Button).press()
            await pilot.pause()
            mock_reveal.assert_called_once_with(str(doc_file))

        # 6. NativeDialogError surfaces non-crashing TUI announcement
        with patch(
            "app.core.native_dialog.open_path_in_os_viewer",
            side_effect=NativeDialogError("headless Linux lacks xdg-open"),
        ):
            app.action_open_in_os_viewer(False)
            await pilot.pause()
            assert "Unable to open in default app" in (app.last_announcement or "")


@pytest.mark.anyio
async def test_command_palette_cheat_sheet_and_unsupported_extraction_preview(
    tmp_path: Path,
):
    """Verify CommandPaletteModal, ShortcutCheatSheetModal, and Ctrl+X on unsupported binary files."""
    ws = tmp_path / "workspace"
    ws.mkdir()
    bin_file = ws / "diagram_archive.zip"
    bin_file.write_bytes(b"PK\x03\x04binarypayload")

    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    settings._settings_model.AI_CONSENT_GRANTED = True
    app = AutoSorterTUI(settings=settings, base_dir=str(ws), skip_wizard=True)

    async with app.run_test(size=(120, 40)) as pilot:
        app.plan = {
            "Archives": {
                "diagram_archive.zip": {
                    "__type__": "file",
                    "filepath": str(bin_file),
                    "target_filename": "diagram_archive.zip",
                }
            }
        }
        app.rebuild_tree(run_validation=False)
        await pilot.pause()

        tree = app.query_one("#plan-tree", Tree)
        file_node = tree.root.children[0].children[0]
        tree.focus()
        tree.move_cursor(file_node)
        app.active_tree_node = file_node
        await pilot.pause()

        # Shortcut cheat sheet includes Enter / o and Shift+O
        app.action_open_cheat_sheet(False)
        await pilot.pause()
        assert isinstance(app.screen, ShortcutCheatSheetModal)
        cheat_text = " ".join(
            str(lbl.render()) for lbl in app.screen.query(".shortcut-row")
        )
        assert "Enter / o" in cheat_text
        assert "Shift+O" in cheat_text
        await pilot.press("escape")
        await pilot.pause()

        # Command palette dispatches Open File in Default App
        with patch("app.core.native_dialog.open_path_in_os_viewer") as mock_open:
            app.action_open_command_palette()
            await pilot.pause()
            assert isinstance(app.screen, CommandPaletteModal)
            app.screen.query_one(
                "#palette-input", Input
            ).value = "Open File in Default App"
            await pilot.pause()
            await pilot.press("enter")
            await pilot.pause()
            mock_open.assert_called_once_with(str(bin_file))

        # Ctrl+X opens ExtractionPreviewModal directly for unsupported binary file with Open in Default App button
        await pilot.press("ctrl+x")
        await pilot.pause()
        assert isinstance(app.screen, ExtractionPreviewModal)
        preview_modal = app.screen
        assert os.path.normpath(preview_modal.file_path) == os.path.normpath(
            str(bin_file)
        )
        txt = str(preview_modal.query_one("#preview-extracted-text", Static).render())
        assert "Inline text extraction is not supported" in txt
        assert "Open in Default App" in txt

        with patch("app.core.native_dialog.open_path_in_os_viewer") as mock_open:
            preview_modal.query_one("#btn-preview-open-external", Button).press()
            await pilot.pause()
            mock_open.assert_called_once_with(str(bin_file))


@pytest.mark.anyio
async def test_collision_duplicate_audit_and_history_modal_os_controls(tmp_path: Path):
    """Verify inline Open/Reveal buttons on collision/duplicate modals and footer actions on Audit and History modals."""
    ws = tmp_path / "workspace"
    ws.mkdir()
    f1 = ws / "draft_a.pdf"
    f2 = ws / "draft_b.pdf"
    f1.write_text("alpha", encoding="utf-8")
    f2.write_text("beta", encoding="utf-8")

    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    settings._settings_model.AI_CONSENT_GRANTED = True
    app = AutoSorterTUI(settings=settings, base_dir=str(ws), skip_wizard=True)

    async with app.run_test(size=(120, 40)) as pilot:
        # 1. InteractiveCollisionResolverModal inline Open & Reveal buttons
        collision_modal = InteractiveCollisionResolverModal(
            collision_groups=[
                {
                    "group_id": "cg_1",
                    "target_filename": "report.pdf",
                    "target_dir": "Finance",
                    "items": [
                        {"source_path": str(f1), "relative_source": "draft_a.pdf"},
                        {"source_path": str(f2), "relative_source": "draft_b.pdf"},
                    ],
                }
            ]
        )
        await app.push_screen(collision_modal)
        await pilot.pause()

        open_btns = list(collision_modal.query(".btn-candidate-open").results(Button))
        reveal_btns = list(
            collision_modal.query(".btn-candidate-reveal").results(Button)
        )
        assert len(open_btns) == 2
        assert len(reveal_btns) == 2

        with (
            patch("app.core.native_dialog.open_path_in_os_viewer") as mock_open,
            patch("app.core.native_dialog.reveal_path_in_file_manager") as mock_reveal,
        ):
            open_btns[0].press()
            await pilot.pause()
            mock_open.assert_called_once_with(str(f1))

            reveal_btns[1].press()
            await pilot.pause()
            mock_reveal.assert_called_once_with(str(f2))

        app.pop_screen()
        await pilot.pause()

        # 2. DuplicateReviewModal inline Open & Reveal buttons (including Original on Disk)
        dup_modal = DuplicateReviewModal(
            duplicate_groups=[
                {
                    "group_id": "dg_1",
                    "target_filename": "report.pdf",
                    "existing_file_on_disk": True,
                    "primary_source_path": str(f1),
                    "items": [
                        {"source_path": str(f2), "relative_source": "draft_b.pdf"},
                    ],
                }
            ]
        )
        await app.push_screen(dup_modal)
        await pilot.pause()

        dup_open_btns = list(dup_modal.query(".btn-candidate-open").results(Button))
        dup_reveal_btns = list(dup_modal.query(".btn-candidate-reveal").results(Button))
        assert len(dup_open_btns) == 2
        assert len(dup_reveal_btns) == 2

        with (
            patch("app.core.native_dialog.open_path_in_os_viewer") as mock_open,
            patch("app.core.native_dialog.reveal_path_in_file_manager") as mock_reveal,
        ):
            dup_open_btns[0].press()
            await pilot.pause()
            mock_open.assert_called_once_with(str(f1))

            dup_reveal_btns[1].press()
            await pilot.pause()
            mock_reveal.assert_called_once_with(str(f2))

        app.pop_screen()
        await pilot.pause()

        # 3. AuditReportModal footer Open File & Reveal Folder buttons
        sorted_dir = ws / "Sorted"
        sorted_dir.mkdir()
        moved_file = sorted_dir / "draft_a.pdf"
        moved_file.write_text("alpha", encoding="utf-8")
        report_data = generate_audit_report(
            str(ws),
            [
                {
                    "source_path": str(f1),
                    "destination_path": str(moved_file),
                    "pre_hash": "1111",
                    "post_hash": "1111",
                }
            ],
        )
        audit_modal = AuditReportModal(report_data)
        await app.push_screen(audit_modal)
        await pilot.pause()

        audit_table = audit_modal.query_one("#audit-table", DataTable)
        assert audit_table.row_count == 1

        with (
            patch("app.core.native_dialog.open_path_in_os_viewer") as mock_open,
            patch("app.core.native_dialog.reveal_path_in_file_manager") as mock_reveal,
        ):
            audit_modal.query_one("#btn-audit-open-file", Button).press()
            await pilot.pause()
            mock_open.assert_called_once_with(str(moved_file))

            audit_modal.query_one("#btn-audit-reveal-folder", Button).press()
            await pilot.pause()
            mock_reveal.assert_called_once_with(str(moved_file))

        app.pop_screen()
        await pilot.pause()

        # 4. HistoryModal footer Open Export & Reveal Folder buttons
        exported_csv = tmp_path / "audit_log.csv"
        exported_csv.write_text("session_id,src,dst\n", encoding="utf-8")
        history_modal = HistoryModal(
            sessions=[
                {
                    "session_id": "sess-12345678",
                    "base_dir": str(ws),
                    "status": "completed",
                    "step_count": 1,
                }
            ],
            base_dir=str(ws),
        )
        await app.push_screen(history_modal)
        await pilot.pause()

        history_modal.query_one(
            "#select-history-session", Select
        ).value = "sess-12345678"
        history_modal.query_one("#input-history-path", Input).value = str(exported_csv)
        await pilot.pause()

        with (
            patch("app.core.native_dialog.open_path_in_os_viewer") as mock_open,
            patch("app.core.native_dialog.reveal_path_in_file_manager") as mock_reveal,
        ):
            history_modal.query_one("#btn-history-open-export", Button).press()
            await pilot.pause()
            mock_open.assert_called_once_with(str(exported_csv))

            history_modal.query_one("#btn-history-reveal-folder", Button).press()
            await pilot.pause()
            mock_reveal.assert_called_once_with(str(ws))


def test_catalog_accessibility_audit_includes_os_controls():
    """Verify component catalog accessibility audit reports zero violations with new OS open/reveal buttons."""
    scanned_count, violations = run_catalog_audit()
    assert scanned_count > 0
    assert violations == []
