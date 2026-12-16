"""Unit and TUI integration tests for ExportRulesModal dialog."""

import asyncio
from unittest.mock import patch

from textual.widgets import Button, Input, Label, Select

from smart_autosorter.config import AppSettings
from smart_autosorter.ui.modals.rules import ExportRulesModal, TemplateGalleryModal
from smart_autosorter.ui.tui import AutoSorterTUI


def test_export_rules_modal_initial_state(tmp_path):
    """Verify ExportRulesModal instantiates with correct default widgets and counts."""

    async def _test():
        settings = AppSettings(filepath=str(tmp_path / "settings.json"))
        settings.AI_CONSENT_GRANTED = True
        settings.KEYWORD_RULES = {"invoice": "Financial/Invoices"}
        settings.POLICIES = [
            {
                "type": "keyword",
                "expression": "confidential tax",
                "target_path": "Taxes/Confidential",
                "priority": 90,
            }
        ]

        app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path))
        async with app.run_test() as pilot:
            await pilot.pause(0.1)
            modal = ExportRulesModal(settings)
            app.push_screen(modal)
            await pilot.pause(0.1)

            assert modal.settings is settings
            assert modal.query_one("#modal-title") is not None
            assert modal.query_one("#select-export-format", Select) is not None
            assert modal.query_one("#input-export-path", Input) is not None
            assert modal.query_one("#btn-do-export", Button) is not None
            assert modal.query_one("#btn-cancel-export", Button) is not None

    asyncio.run(_test())


def test_export_rules_modal_tui_interactions(tmp_path):
    """Verify ExportRulesModal format switching, validation, export execution, and announcements."""

    async def _test():
        settings = AppSettings(filepath=str(tmp_path / "settings.json"))
        settings.AI_CONSENT_GRANTED = True
        settings.KEYWORD_RULES = {
            "invoice": "Financial/Invoices",
            "receipt": "Financial/Receipts",
        }
        settings.POLICIES = [
            {
                "type": "keyword",
                "expression": "confidential tax",
                "target_path": "Taxes/Confidential",
                "priority": 90,
                "halting": False,
            }
        ]

        app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path))
        async with app.run_test() as pilot:
            await pilot.pause(0.1)

            export_modal = ExportRulesModal(settings)
            app.push_screen(export_modal)
            await pilot.pause(0.1)

            assert isinstance(app.screen, ExportRulesModal)

            # Check mount announcement
            announcements = [a["message"] for a in export_modal.announcements]
            assert any("Opened export rules modal" in m for m in announcements)

            # Check initial format and destination
            sel = export_modal.query_one("#select-export-format", Select)
            assert sel.value == "sortify_json"

            inp = export_modal.query_one("#input-export-path", Input)
            assert inp.value.endswith(".json")

            # Switch format to Hazel
            sel.value = "hazel"
            await pilot.pause(0.1)
            assert inp.value.endswith(".hazelrules")
            announcements = [a["message"] for a in export_modal.announcements]
            assert any("Hazel" in m for m in announcements)

            # Switch format to DropIt
            sel.value = "dropit_ini"
            await pilot.pause(0.1)
            assert inp.value.endswith(".ini")
            announcements = [a["message"] for a in export_modal.announcements]
            assert any("DropIt" in m for m in announcements)

            # Switch back to Sortify JSON
            sel.value = "sortify_json"
            await pilot.pause(0.1)
            assert inp.value.endswith(".json")

            # 1. Validation error: empty destination path
            inp.value = ""
            with patch.object(app, "notify") as mock_notify:
                export_modal.action_export()
                await pilot.pause(0.1)

                lbl_status = export_modal.query_one("#lbl-export-status", Label)
                assert "Please provide a valid destination" in str(lbl_status.render())
                mock_notify.assert_called_with(
                    "Please provide a valid destination file path.", severity="error"
                )

            # 2. Validation error: directory traversal
            inp.value = "../dangerous/rules.json"
            with patch.object(app, "notify") as mock_notify:
                export_modal.action_export()
                await pilot.pause(0.1)

                lbl_status = export_modal.query_one("#lbl-export-status", Label)
                assert "Directory traversal" in str(lbl_status.render())
                assert mock_notify.call_args[1].get("severity") == "error"

            # 3. Successful export
            valid_dest = tmp_path / "my_exported_rules.json"
            inp.value = str(valid_dest)

            with patch.object(app, "notify") as mock_notify:
                export_modal.action_export()
                await pilot.pause(0.1)

                assert valid_dest.exists()
                mock_notify.assert_called_once()
                assert (
                    "Successfully exported active rules" in mock_notify.call_args[0][0]
                )

    asyncio.run(_test())


def test_export_rules_modal_cancel_and_escape(tmp_path):
    """Verify cancelling or pressing Escape dismisses ExportRulesModal."""

    async def _test():
        settings = AppSettings(filepath=str(tmp_path / "settings.json"))
        settings.AI_CONSENT_GRANTED = True
        app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path))

        async with app.run_test() as pilot:
            await pilot.pause(0.1)

            # Test cancel button and action_cancel delegation
            modal1 = ExportRulesModal(settings)
            app.push_screen(modal1)
            await pilot.pause(0.1)
            assert isinstance(app.screen, ExportRulesModal)

            modal1.action_close()
            await pilot.pause(0.1)
            assert not isinstance(app.screen, ExportRulesModal)

            # Test action_cancel delegates to action_close
            modal_cancel = ExportRulesModal(settings)
            app.push_screen(modal_cancel)
            await pilot.pause(0.1)
            assert isinstance(app.screen, ExportRulesModal)

            modal_cancel.action_cancel()
            await pilot.pause(0.1)
            assert not isinstance(app.screen, ExportRulesModal)

            # Test escape key
            modal2 = ExportRulesModal(settings)
            app.push_screen(modal2)
            await pilot.pause(0.1)
            assert isinstance(app.screen, ExportRulesModal)

            await pilot.press("escape")
            await pilot.pause(0.1)
            assert not isinstance(app.screen, ExportRulesModal)

    asyncio.run(_test())


def test_template_gallery_launches_export_rules_modal(tmp_path):
    """Verify TemplateGalleryModal contains Export Rules button that opens ExportRulesModal."""

    async def _test():
        settings = AppSettings(filepath=str(tmp_path / "settings.json"))
        settings.AI_CONSENT_GRANTED = True
        app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path))

        async with app.run_test() as pilot:
            await pilot.pause(0.1)
            gallery_modal = TemplateGalleryModal(settings)
            app.push_screen(gallery_modal)
            await pilot.pause(0.1)

            assert isinstance(app.screen, TemplateGalleryModal)

            btn_export = gallery_modal.query_one("#btn-export-rules", Button)
            assert btn_export is not None
            assert "Export" in str(btn_export.label)

            # Click or press export button
            gallery_modal.action_export_rules()
            await pilot.pause(0.1)

            assert isinstance(app.screen, ExportRulesModal)

    asyncio.run(_test())


def test_export_rules_modal_preflight_summary_and_skipped_callout(tmp_path):
    """Verify ExportRulesModal refreshes preflight summary and renders skipped-rules callout on format change."""
    from textual.containers import VerticalScroll
    from textual.widgets import Static

    async def _test():
        settings = AppSettings(filepath=str(tmp_path / "preflight_modal.json"))
        settings.AI_CONSENT_GRANTED = True
        settings.KEYWORD_RULES = {
            "invoice": "Finance/Invoices",
            "receipt": "Finance/Receipts",
        }
        settings.LEARNED_RULES = {"agreement_v2": "Docs/Contracts"}
        settings.EXTENSION_CATEGORIES = {"Docs/Design": [".psd", ".ai"]}
        settings.POLICIES = [
            {
                "type": "pattern",
                "expression": "*.pdf",
                "target_path": "Docs/PDFs",
                "priority": 75,
            },
            {
                "type": "duplicate",
                "action": "trash",
                "expression": "*",
                "target_path": "",
                "priority": 80,
            },
            {
                "type": "size",
                "expression": "> 10MB",
                "target_path": "LargeFiles",
                "priority": 75,
            },
            {
                "type": "age",
                "expression": "older than 30d",
                "target_path": "Archive/Old",
                "priority": 75,
            },
            {
                "type": "pattern",
                "expression": "*.tmp",
                "target_path": "Temp",
                "enabled": False,
                "priority": 75,
            },
        ]

        app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path))
        async with app.run_test() as pilot:
            await pilot.pause(0.1)
            modal = ExportRulesModal(settings)
            app.push_screen(modal)
            await pilot.pause(0.1)

            sel = modal.query_one("#select-export-format", Select)
            summary = modal.query_one("#lbl-export-summary", Label)
            skipped_box = modal.query_one("#export-skipped-box", VerticalScroll)
            skipped_list = modal.query_one("#lbl-export-skipped-list", Static)
            btn_export = modal.query_one("#btn-do-export", Button)

            # Default Sortify JSON: all 9 rules written, skipped callout hidden
            assert "Will write 9 rules" in str(summary.render())
            assert skipped_box.display is False
            assert "Export 9 Rules" in str(btn_export.label)

            # Switch to DropIt INI: 5 active written, 4 skipped fail-closed
            sel.value = "dropit_ini"
            await pilot.pause(0.1)

            summary_text = str(summary.render())
            assert "Will write 5 active rules" in summary_text
            assert "and skip 4 rules" in summary_text
            assert skipped_box.display is True
            skipped_text = str(skipped_list.render())
            assert "DropIt INI has no byte-duplicate check" in skipped_text
            assert "DropIt INI masks only match filenames" in skipped_text
            assert "Disabled rule omitted in DropIt INI" in skipped_text
            assert "Export 5 Rules" in str(btn_export.label)

            # Switch to Hazel: all 9 active rules written, skipped callout hidden
            sel.value = "hazel"
            await pilot.pause(0.1)
            assert "Will write 9 active rules" in str(summary.render())
            assert skipped_box.display is False

            # Export as DropIt INI and verify exact written/skipped notification
            sel.value = "dropit_ini"
            await pilot.pause(0.1)
            out_ini = tmp_path / "modal_dropit.ini"
            modal.query_one("#input-export-path", Input).value = str(out_ini)
            with patch.object(app, "notify") as mock_notify:
                modal.action_export()
                await pilot.pause(0.1)
                assert out_ini.exists()
                mock_notify.assert_called_once()
                msg = mock_notify.call_args[0][0]
                assert "5 written, 4 skipped" in msg

    asyncio.run(_test())


def test_export_rules_modal_default_workspace_path_and_browse_picker(tmp_path):
    """Verify ExportRulesModal prefills workspace-rooted path and wires Save-As Browse picker with fallback."""
    from pathlib import Path

    from smart_autosorter.core.native_dialog import NativeDialogError

    async def _test():
        ws = tmp_path / "export_workspace"
        ws.mkdir()
        settings = AppSettings(filepath=str(tmp_path / "settings.json"))
        settings.AI_CONSENT_GRANTED = True
        settings.KEYWORD_RULES = {"invoice": "Finance/Invoices"}

        app = AutoSorterTUI(settings=settings, base_dir=str(ws))
        async with app.run_test() as pilot:
            await pilot.pause(0.1)
            modal = ExportRulesModal(settings)
            app.push_screen(modal)
            await pilot.pause(0.1)

            inp = modal.query_one("#input-export-path", Input)
            expected_default = str(ws.resolve() / "exported_rules.json")
            assert Path(inp.value).is_absolute()
            assert inp.value == expected_default

            btn_browse = modal.query_one("#btn-browse-export-path", Button)
            assert "Browse" in str(btn_browse.label)

            # 1. Native Save-As dialog succeeds and updates input path
            chosen = str(ws / "custom_backup.json")
            with patch(
                "smart_autosorter.core.native_dialog.select_native_save_file",
                return_value=chosen,
            ) as mock_save:
                modal.action_browse_export_path()
                await pilot.pause(0.15)
                mock_save.assert_called_once()
                assert inp.value == chosen

            # 2. Native Save-As dialog unavailable falls back cleanly to manual input
            with patch(
                "smart_autosorter.core.native_dialog.select_native_save_file",
                side_effect=NativeDialogError("headless environment"),
            ):
                modal.action_browse_export_path()
                await pilot.pause(0.15)
                status_text = str(modal.query_one("#lbl-export-status", Label).render())
                assert "Native Save-As picker unavailable" in status_text
                assert "manually" in status_text
                assert app.focused == inp

    asyncio.run(_test())
