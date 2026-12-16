"""Tests for character shortcut toggle and tree focus scoping (WCAG 2.1.4)."""

import asyncio
import os
import tempfile

import pytest
from pydantic import ValidationError
from textual.widgets import Input, Switch, Tree

from smart_autosorter.config import AppSettings, Settings
from smart_autosorter.ui.modals.help import ShortcutCheatSheetModal
from smart_autosorter.ui.modals.settings import SettingsModal
from smart_autosorter.ui.tui import AutoSorterTUI
from smart_autosorter.ui.widgets.vim_tree import VimTree


@pytest.fixture
def temp_workspace():
    """Create a temporary workspace directory structure for TUI testing."""
    with tempfile.TemporaryDirectory() as tmpdir:
        folder_a = os.path.join(tmpdir, "FolderA")
        os.makedirs(folder_a, exist_ok=True)
        file1 = os.path.join(tmpdir, "document_1.pdf")
        file2 = os.path.join(folder_a, "invoice_2026.docx")
        with open(file1, "w") as f:
            f.write("content 1")
        with open(file2, "w") as f:
            f.write("content 2")
        yield tmpdir


def test_settings_model_validates_enable_character_key_shortcuts():
    """Criterion 1: The Settings model validates ENABLE_CHARACTER_KEY_SHORTCUTS as a boolean with default True."""
    # Default is True
    settings = Settings()
    assert settings.ENABLE_CHARACTER_KEY_SHORTCUTS is True

    # Explicit False
    s_false = Settings(ENABLE_CHARACTER_KEY_SHORTCUTS=False)
    assert s_false.ENABLE_CHARACTER_KEY_SHORTCUTS is False

    # Explicit True
    s_true = Settings(ENABLE_CHARACTER_KEY_SHORTCUTS=True)
    assert s_true.ENABLE_CHARACTER_KEY_SHORTCUTS is True

    # Pydantic bool validation accepts valid bool-coercible values
    s_coerced = Settings(ENABLE_CHARACTER_KEY_SHORTCUTS="0")
    assert s_coerced.ENABLE_CHARACTER_KEY_SHORTCUTS is False

    # Invalid type raises ValidationError
    with pytest.raises(ValidationError):
        Settings(ENABLE_CHARACTER_KEY_SHORTCUTS="invalid_not_a_bool")


def test_settings_modal_exposes_toggle_switch_and_saves(temp_workspace):
    """Criterion 2: The settings dialog exposes a toggle switch that updates ENABLE_CHARACTER_KEY_SHORTCUTS."""
    settings = AppSettings()
    settings._settings_model.AI_CONSENT_GRANTED = True
    assert settings.ENABLE_CHARACTER_KEY_SHORTCUTS is True

    async def _test():
        app = AutoSorterTUI(settings=settings, base_dir=temp_workspace)
        async with app.run_test(size=(120, 60)) as pilot:
            results = []
            modal = SettingsModal(settings)
            await app.push_screen(modal, results.append)
            await pilot.pause()

            # Query switch control via either selector
            switch = modal.query_one("#switch-character-key-shortcuts", Switch)
            assert switch is not None
            assert switch.value is True

            # Also verify alias query works
            switch_alias = modal.query_one(
                "#switch-enable-character-key-shortcuts", Switch
            )
            assert switch_alias is switch

            # Toggle switch off
            switch.value = False
            await pilot.pause()

            # Check announcement on switch change (Requirement 5)
            assert any(
                "Character key shortcuts disabled." in str(a)
                for a in modal.announcements
            )

            # Save settings dialog
            modal.action_save()
            await pilot.pause()

            assert len(results) == 1
            assert results[0]["ENABLE_CHARACTER_KEY_SHORTCUTS"] is False

    asyncio.run(_test())


def test_key_bindings_do_not_fire_when_focus_outside_tree(temp_workspace):
    """Criterion 3: The key bindings do not fire character actions when focus is outside the tree widget."""
    settings = AppSettings()
    settings._settings_model.AI_CONSENT_GRANTED = True
    settings._settings_model.ENABLE_CHARACTER_KEY_SHORTCUTS = True

    async def _test():
        app = AutoSorterTUI(settings=settings, base_dir=temp_workspace)
        # Create a sample plan with checked files
        app.plan = {
            "Documents": {
                "sample.txt": {
                    "__type__": "file",
                    "filepath": os.path.join(temp_workspace, "sample.txt"),
                    "target_filename": "sample.txt",
                    "is_checked": True,
                    "is_excluded": False,
                }
            }
        }
        with open(os.path.join(temp_workspace, "sample.txt"), "w") as f:
            f.write("content")

        async with app.run_test() as pilot:
            app.rebuild_tree()
            await pilot.pause(0.05)

            tree = app.query_one("#plan-tree", Tree)
            file_node = tree.root.children[0].children[0]
            app.active_tree_node = file_node

            # Move focus away from tree to the search input
            search_input = app.query_one("#tree-search-input", Input)
            search_input.focus()
            await pilot.pause(0.05)

            assert app._tree_has_focus() is False
            assert tree.has_focus is False

            # Space key in search input types space instead of toggling selection
            await pilot.press("space")
            await pilot.pause(0.05)
            assert file_node.data["info"]["is_checked"] is True
            assert search_input.value == " "

            # 'x' key in search input types 'x' instead of excluding checked files
            await pilot.press("x")
            await pilot.pause(0.05)
            assert file_node.data["info"]["is_excluded"] is False
            assert search_input.value == " x"

            # '?' key in search input types '?' instead of opening cheat sheet
            await pilot.press("question_mark")
            await pilot.pause(0.05)
            assert not isinstance(app.screen, ShortcutCheatSheetModal)
            assert search_input.value == " x?"

    asyncio.run(_test())


def test_tree_widget_ignores_character_shortcuts_when_disabled(temp_workspace):
    """Criterion 4: VimTree gates character shortcuts (including j/k/h/l) while keeping Space and arrows active when ENABLE_CHARACTER_KEY_SHORTCUTS is False."""
    settings = AppSettings()
    settings._settings_model.AI_CONSENT_GRANTED = True
    settings._settings_model.ENABLE_CHARACTER_KEY_SHORTCUTS = False

    async def _test():
        app = AutoSorterTUI(settings=settings, base_dir=temp_workspace)
        file_a_path = os.path.join(temp_workspace, "file_a.txt")
        file_b_path = os.path.join(temp_workspace, "file_b.txt")
        app.plan = {
            "Documents": {
                "file_a.txt": {
                    "__type__": "file",
                    "filepath": file_a_path,
                    "target_filename": "file_a.txt",
                    "is_checked": True,
                    "is_excluded": False,
                },
                "file_b.txt": {
                    "__type__": "file",
                    "filepath": file_b_path,
                    "target_filename": "file_b.txt",
                    "is_checked": True,
                    "is_excluded": False,
                },
            }
        }
        with open(file_a_path, "w") as f:
            f.write("a")
        with open(file_b_path, "w") as f:
            f.write("b")

        async with app.run_test() as pilot:
            app.rebuild_tree()
            await pilot.pause(0.05)

            tree = app.query_one("#plan-tree", VimTree)
            tree.focus()
            await pilot.pause(0.05)

            assert app._tree_has_focus() is True
            doc_folder = tree.root.children[0]
            doc_folder.expand()
            await pilot.pause(0.05)
            file_node = doc_folder.children[0]
            app.active_tree_node = file_node
            tree.move_cursor(file_node)
            await pilot.pause(0.05)

            # Pressing Space while character shortcuts are disabled STILL toggles selection
            assert file_a_path not in app.selected_paths
            await pilot.press("space")
            await pilot.pause(0.05)
            assert file_a_path in app.selected_paths

            # Pressing Space again toggles selection back off
            await pilot.press("space")
            await pilot.pause(0.05)
            assert file_a_path not in app.selected_paths

            # Pressing 'x' does NOT exclude
            await pilot.press("x")
            await pilot.pause(0.05)
            assert app.plan["Documents"]["file_a.txt"]["is_excluded"] is False

            # Pressing 'a' does NOT select all
            await pilot.press("a")
            await pilot.pause(0.05)
            assert app.selected_paths == set()

            # Pressing '?' does NOT open cheat sheet
            await pilot.press("question_mark")
            await pilot.pause(0.05)
            assert not isinstance(app.screen, ShortcutCheatSheetModal)

            # Vim navigation keys j, k, h, l are blocked when shortcuts are disabled
            doc_folder = tree.root.children[0]
            doc_folder.expand()
            await pilot.pause(0.05)
            tree.move_cursor(doc_folder)
            await pilot.pause(0.05)
            cursor_before_vim = tree.cursor_node

            await pilot.press("j")
            await pilot.pause(0.05)
            assert tree.cursor_node == cursor_before_vim

            await pilot.press("k")
            await pilot.pause(0.05)
            assert tree.cursor_node == cursor_before_vim

            await pilot.press("h")
            await pilot.pause(0.05)
            assert doc_folder.is_expanded is True
            assert tree.cursor_node == cursor_before_vim

            doc_folder.collapse()
            await pilot.pause(0.05)
            await pilot.press("l")
            await pilot.pause(0.05)
            assert doc_folder.is_expanded is False

            # Arrow keys still work when character shortcuts are disabled
            doc_folder.expand()
            await pilot.pause(0.05)
            tree.move_cursor(doc_folder)
            await pilot.pause(0.05)
            await pilot.press("down")
            await pilot.pause(0.05)
            assert tree.cursor_node != doc_folder

    asyncio.run(_test())


def test_ctrl_alt_k_toggles_shortcuts_dynamically_and_announces(temp_workspace):
    """Criterion 5: Pressing ctrl+alt+k toggles the shortcut state dynamically and announces the new state."""
    settings = AppSettings()
    settings._settings_model.AI_CONSENT_GRANTED = True
    settings.ENABLE_CHARACTER_KEY_SHORTCUTS = True

    async def _test():
        app = AutoSorterTUI(settings=settings, base_dir=temp_workspace)
        async with app.run_test() as pilot:
            await pilot.pause(0.05)
            assert app.settings.ENABLE_CHARACTER_KEY_SHORTCUTS is True

            # Press ctrl+alt+k to disable
            await pilot.press("ctrl+alt+k")
            await pilot.pause(0.05)

            assert app.settings.ENABLE_CHARACTER_KEY_SHORTCUTS is False
            assert "Character key shortcuts disabled." in app.get_last_announcement()

            # Press ctrl+alt+k again to re-enable
            await pilot.press("ctrl+alt+k")
            await pilot.pause(0.05)

            assert app.settings.ENABLE_CHARACTER_KEY_SHORTCUTS is True
            assert "Character key shortcuts enabled." in app.get_last_announcement()

    asyncio.run(_test())


def test_help_dialog_documents_toggle_control(temp_workspace):
    """Criterion 6: The help dialog documents the toggle control (Ctrl+Alt+K)."""
    settings = AppSettings()
    settings._settings_model.AI_CONSENT_GRANTED = True

    async def _test():
        app = AutoSorterTUI(settings=settings, base_dir=temp_workspace)
        async with app.run_test(size=(120, 40)) as pilot:
            app.action_open_cheat_sheet()
            await pilot.pause(0.05)

            assert isinstance(app.screen, ShortcutCheatSheetModal)
            labels = [str(lbl.render()) for lbl in app.screen.query(".shortcut-row")]
            all_text = " ".join(labels)
            assert "Ctrl+Alt+K" in all_text

    asyncio.run(_test())


def test_f1_always_opens_cheat_sheet_regardless_of_shortcuts_state(temp_workspace):
    """Requirement 6: F1 continues to open cheat sheet even when character shortcuts are disabled."""
    settings = AppSettings()
    settings._settings_model.AI_CONSENT_GRANTED = True
    settings.ENABLE_CHARACTER_KEY_SHORTCUTS = False

    async def _test():
        app = AutoSorterTUI(settings=settings, base_dir=temp_workspace)
        async with app.run_test() as pilot:
            await pilot.pause(0.05)

            # Even with character shortcuts disabled and tree focused:
            await pilot.press("f1")
            await pilot.pause(0.05)

            assert isinstance(app.screen, ShortcutCheatSheetModal)

            # Dismiss
            await pilot.press("escape")
            await pilot.pause(0.05)
            assert not isinstance(app.screen, ShortcutCheatSheetModal)

            # Focus search input (outside tree)
            search_input = app.query_one("#tree-search-input", Input)
            search_input.focus()
            await pilot.pause(0.05)
            assert app._tree_has_focus() is False

            # F1 from outside tree still opens cheat sheet
            await pilot.press("f1")
            await pilot.pause(0.05)
            assert isinstance(app.screen, ShortcutCheatSheetModal)

    asyncio.run(_test())


def test_all_modal_subclasses_define_question_mark_and_f1_bindings():
    """Verify every ModalScreen subclass in smart_autosorter.ui and smart_autosorter.plugins binds question_mark and f1 with show=False."""
    import importlib
    import pkgutil

    from textual.binding import Binding
    from textual.screen import ModalScreen

    import smart_autosorter.plugins.clinical_compliance.tui_views  # noqa: F401
    import smart_autosorter.ui.modals as modals_pkg

    for mod_info in pkgutil.iter_modules(modals_pkg.__path__):
        importlib.import_module(f"smart_autosorter.ui.modals.{mod_info.name}")

    def _collect_subclasses(cls: type) -> set[type]:
        found: set[type] = set()
        for sub in cls.__subclasses__():
            found.add(sub)
            found.update(_collect_subclasses(sub))
        return found

    app_modals = [
        cls
        for cls in _collect_subclasses(ModalScreen)
        if cls.__module__.startswith(
            ("smart_autosorter.ui.", "smart_autosorter.plugins.")
        )
    ]
    assert len(app_modals) >= 33

    for modal_cls in app_modals:
        bindings = {
            b.key: b
            for b in getattr(modal_cls, "BINDINGS", [])
            if isinstance(b, Binding)
        }
        assert "question_mark" in bindings, (
            f"{modal_cls.__name__} missing question_mark binding"
        )
        assert "f1" in bindings, f"{modal_cls.__name__} missing f1 binding"
        assert bindings["question_mark"].show is False
        assert bindings["f1"].show is False


def test_f1_and_question_mark_across_non_text_controls_and_modals(temp_workspace):
    """Verify ? opens cheat sheet on non-text controls (main screen and modals) while Input/Select block ? and allow F1."""
    from textual.widgets import Button, Select

    from smart_autosorter.ui.modals.command_palette import CommandPaletteModal
    from smart_autosorter.ui.modals.reports import ExportReportModal

    settings = AppSettings()
    settings._settings_model.AI_CONSENT_GRANTED = True
    settings.ENABLE_CHARACTER_KEY_SHORTCUTS = True

    async def _test():
        app = AutoSorterTUI(settings=settings, base_dir=temp_workspace)
        async with app.run_test(size=(120, 45)) as pilot:
            await pilot.pause(0.05)

            # 1. Non-tree Button on main screen opens cheat sheet via ?
            main_buttons = [b for b in app.screen.query(Button) if b.display]
            assert main_buttons
            main_buttons[0].focus()
            await pilot.pause(0.05)
            assert app._tree_has_focus() is False
            await pilot.press("question_mark")
            await pilot.pause(0.05)
            assert isinstance(app.screen, ShortcutCheatSheetModal)
            await pilot.press("escape")
            await pilot.pause(0.05)
            assert not isinstance(app.screen, ShortcutCheatSheetModal)

            # 2. Inside CommandPaletteModal: Input focused blocks ? (types '?') and allows F1
            palette = CommandPaletteModal()
            app.push_screen(palette)
            await pilot.pause(0.05)
            palette_inp = palette.query_one("#palette-input", Input)
            palette_inp.focus()
            await pilot.pause(0.05)

            await pilot.press("question_mark")
            await pilot.pause(0.05)
            assert app.screen is palette
            assert palette_inp.value == "?"

            await pilot.press("f1")
            await pilot.pause(0.05)
            assert isinstance(app.screen, ShortcutCheatSheetModal)
            await pilot.press("escape")
            await pilot.pause(0.05)
            assert app.screen is palette

            await pilot.press("escape")
            await pilot.pause(0.05)

            # 3. Inside ExportReportModal: Select focused (closed & expanded) blocks ? and allows F1; Button focused allows ?
            export_modal = ExportReportModal()
            app.push_screen(export_modal)
            await pilot.pause(0.05)

            sel = export_modal.query_one("#select-export-format", Select)
            sel.focus()
            await pilot.pause(0.05)
            await pilot.press("question_mark")
            await pilot.pause(0.05)
            assert app.screen is export_modal

            # Expand Select dropdown so SelectOverlay holds focus
            await pilot.press("enter")
            await pilot.pause(0.05)
            await pilot.press("question_mark")
            await pilot.pause(0.05)
            assert app.screen is export_modal

            # F1 still opens cheat sheet while Select is expanded
            await pilot.press("f1")
            await pilot.pause(0.05)
            assert isinstance(app.screen, ShortcutCheatSheetModal)
            await pilot.press("escape")
            await pilot.pause(0.05)

            # Focus Cancel button on modal -> ? opens cheat sheet, Escape returns to modal
            btn_cancel = export_modal.query_one("#btn-cancel", Button)
            btn_cancel.focus()
            await pilot.pause(0.05)
            await pilot.press("question_mark")
            await pilot.pause(0.05)
            assert isinstance(app.screen, ShortcutCheatSheetModal)
            await pilot.press("escape")
            await pilot.pause(0.05)
            assert app.screen is export_modal

    asyncio.run(_test())


def test_tree_search_input_isolates_global_shortcuts_keeping_whitelisted_keys(
    temp_workspace,
):
    """When #tree-search-input holds focus, _is_text_control_focused returns True and check_action blocks tree/modal shortcuts while keeping Ctrl+K, F1, Ctrl+Alt+K, Ctrl+F, Esc, and Ctrl+Q."""
    from smart_autosorter.ui.modals.command_palette import CommandPaletteModal
    from smart_autosorter.ui.modals.rules import ActiveRuleManagerModal

    settings = AppSettings()
    settings._settings_model.AI_CONSENT_GRANTED = True
    settings.ENABLE_CHARACTER_KEY_SHORTCUTS = True

    async def _test():
        app = AutoSorterTUI(
            settings=settings, base_dir=temp_workspace, skip_wizard=True
        )
        async with app.run_test(size=(120, 40)) as pilot:
            app.plan = {
                "Finance": {
                    "doc1.txt": {
                        "__type__": "file",
                        "filepath": os.path.join(temp_workspace, "doc1.txt"),
                        "is_checked": True,
                        "is_excluded": False,
                    }
                }
            }
            app.rebuild_tree()
            await pilot.pause(0.05)

            search_input = app.query_one("#tree-search-input", Input)
            search_input.focus()
            await pilot.pause(0.05)

            # _is_text_control_focused returns True regardless of allow_tree_search
            assert app._is_text_control_focused(allow_tree_search=False) is True
            assert app._is_text_control_focused(allow_tree_search=True) is True

            # Blocked tree & modal actions in check_action
            for blocked_action, params in [
                ("rename_node", ()),
                ("open_active_rules", ()),
                ("scan_directory", ()),
                ("execute_sort", ()),
                ("select_dir", ()),
                ("open_settings", ()),
                ("toggle_lock", ()),
                ("new_folder", ()),
                ("undo_last_sort", ()),
                ("exclude_selected", ()),
                ("reassign_selected", ()),
                ("toggle_selection", ()),
                ("open_cheat_sheet", (True,)),
            ]:
                assert app.check_action(blocked_action, params) is False, (
                    f"{blocked_action} should be blocked in #tree-search-input"
                )

            # Allowed whitelisted actions in check_action (Ctrl+K, F1, Ctrl+Alt+K, Ctrl+F, Ctrl+Q)
            assert app.check_action("open_command_palette", ()) is True
            assert app.check_action("open_cheat_sheet", (False,)) is True
            assert app.check_action("toggle_character_shortcuts", ()) is True
            assert app.check_action("focus_search", ()) is True
            assert app.check_action("quit", ()) is True

            # Pressing F2 and Ctrl+R does NOT open RenameModal or ActiveRuleManagerModal
            await pilot.press("f2")
            await pilot.press("ctrl+r")
            await pilot.pause(0.05)
            assert not isinstance(app.screen, ActiveRuleManagerModal)
            assert app.focused is search_input

            # Typing '?' and 'x' enters text into search input instead of opening cheat sheet or excluding
            await pilot.press("question_mark")
            await pilot.press("x")
            await pilot.pause(0.05)
            assert search_input.value == "?x"
            assert app.plan["Finance"]["doc1.txt"]["is_excluded"] is False

            # Ctrl+Alt+K still toggles character shortcuts
            await pilot.press("ctrl+alt+k")
            await pilot.pause(0.05)
            assert app.settings.ENABLE_CHARACTER_KEY_SHORTCUTS is False

            # Ctrl+K opens CommandPaletteModal even from #tree-search-input
            await pilot.press("ctrl+k")
            await pilot.pause(0.05)
            assert isinstance(app.screen, CommandPaletteModal)
            await pilot.press("escape")
            await pilot.pause(0.05)

            # Refocus search input; F1 opens ShortcutCheatSheetModal
            search_input.focus()
            await pilot.pause(0.05)
            await pilot.press("f1")
            await pilot.pause(0.05)
            assert isinstance(app.screen, ShortcutCheatSheetModal)
            await pilot.press("escape")
            await pilot.pause(0.05)

            # First Esc moves focus from #tree-search-input to #plan-tree while keeping filter active
            search_input.focus()
            await pilot.pause(0.05)
            await pilot.press("escape")
            await pilot.pause(0.05)
            assert search_input.value == "?x"
            assert app._tree_has_focus() is True

            # Second Esc on #plan-tree clears #tree-search-input and restores full tree
            await pilot.press("escape")
            await pilot.pause(0.05)
            assert search_input.value == ""
            assert app._tree_has_focus() is True

    asyncio.run(_test())


def test_quarantine_modal_gates_character_shortcuts_when_disabled(
    temp_workspace, monkeypatch
):
    """QuarantineVaultModal blocks /, r, d, i when ENABLE_CHARACTER_KEY_SHORTCUTS is False while Ctrl+R and buttons work."""
    from textual.widgets import Button

    from smart_autosorter.ui.modals.quarantine import QuarantineVaultModal

    settings = AppSettings()
    settings._settings_model.AI_CONSENT_GRANTED = True
    settings._settings_model.ENABLE_CHARACTER_KEY_SHORTCUTS = False

    async def _test():
        app = AutoSorterTUI(
            settings=settings, base_dir=temp_workspace, skip_wizard=True
        )
        async with app.run_test(size=(120, 45)) as pilot:
            modal = QuarantineVaultModal(base_dir=temp_workspace)
            calls: list[str] = []
            monkeypatch.setattr(
                modal, "action_refresh_records", lambda: calls.append("refresh")
            )

            await app.push_screen(modal)
            await pilot.pause(0.1)
            calls.clear()
            modal.announcements.clear()

            search_inp = modal.query_one("#quarantine-search-input", Input)
            assert modal.focused is not search_inp

            for key in ("slash", "r", "d", "i"):
                await pilot.press(key)
                await pilot.pause(0.05)

            assert modal.focused is not search_inp
            assert calls == []
            assert modal.announcements == []

            # Ctrl+R still works
            await pilot.press("ctrl+r")
            await pilot.pause(0.05)
            assert calls == ["refresh"]

            # Buttons still work even with character shortcuts disabled
            release_btn = modal.query_one("#btn-quarantine-release", Button)
            release_btn.press()
            await pilot.pause(0.05)
            assert any(
                "No quarantine item selected for release." in str(a)
                for a in modal.announcements
            )

    asyncio.run(_test())


def test_active_rule_manager_modal_gates_character_shortcuts_when_disabled(
    temp_workspace,
):
    """ActiveRuleManagerModal blocks i, e, b when ENABLE_CHARACTER_KEY_SHORTCUTS is False while Ctrl+I/E/B and Space work."""
    from smart_autosorter.ui.modals.rules import (
        ActiveRuleManagerModal,
        ExportRulesModal,
        RuleImportModal,
        TemplateGalleryModal,
    )

    settings = AppSettings()
    settings._settings_model.AI_CONSENT_GRANTED = True
    settings._settings_model.ENABLE_CHARACTER_KEY_SHORTCUTS = False
    settings._settings_model.KEYWORD_RULES = {"invoice": "Finance"}

    async def _test():
        app = AutoSorterTUI(
            settings=settings, base_dir=temp_workspace, skip_wizard=True
        )
        async with app.run_test(size=(120, 45)) as pilot:
            modal = ActiveRuleManagerModal(settings=settings)
            await app.push_screen(modal)
            await pilot.pause(0.1)
            assert app.screen is modal

            # Single-character shortcuts i, e, b trigger no modal transitions
            for key in ("i", "e", "b"):
                await pilot.press(key)
                await pilot.pause(0.05)
                assert app.screen is modal

            # Space still toggles the selected rule
            before_enabled = dict(settings.KEYWORD_RULES)
            await pilot.press("space")
            await pilot.pause(0.1)
            assert dict(settings.KEYWORD_RULES) != before_enabled

            # Modifier shortcuts Ctrl+I, Ctrl+E, Ctrl+B still open their respective modals
            await pilot.press("ctrl+i")
            await pilot.pause(0.1)
            assert isinstance(app.screen, RuleImportModal)
            await pilot.press("escape")
            await pilot.pause(0.1)
            assert app.screen is modal

            await pilot.press("ctrl+e")
            await pilot.pause(0.1)
            assert isinstance(app.screen, ExportRulesModal)
            await pilot.press("escape")
            await pilot.pause(0.1)
            assert app.screen is modal

            await pilot.press("ctrl+b")
            await pilot.pause(0.1)
            assert isinstance(app.screen, TemplateGalleryModal)
            await pilot.press("escape")
            await pilot.pause(0.1)
            assert app.screen is modal

    asyncio.run(_test())


def test_help_modals_gate_question_mark_close_when_disabled(temp_workspace):
    """ShortcutCheatSheetModal and TroubleshootingHelpModal block ? close when disabled while Escape and F1 still close."""
    from smart_autosorter.ui.modals.help import TroubleshootingHelpModal

    settings = AppSettings()
    settings._settings_model.AI_CONSENT_GRANTED = True
    settings._settings_model.ENABLE_CHARACTER_KEY_SHORTCUTS = False

    async def _test():
        app = AutoSorterTUI(
            settings=settings, base_dir=temp_workspace, skip_wizard=True
        )
        async with app.run_test(size=(120, 45)) as pilot:
            for modal_cls in (ShortcutCheatSheetModal, TroubleshootingHelpModal):
                # Test ? blocked, Escape closes
                modal = modal_cls()
                await app.push_screen(modal)
                await pilot.pause(0.1)
                assert app.screen is modal

                await pilot.press("question_mark")
                await pilot.pause(0.05)
                assert app.screen is modal

                await pilot.press("escape")
                await pilot.pause(0.1)
                assert app.screen is not modal

                # Test ? blocked, F1 closes
                modal2 = modal_cls()
                await app.push_screen(modal2)
                await pilot.pause(0.1)
                assert app.screen is modal2

                await pilot.press("question_mark")
                await pilot.pause(0.05)
                assert app.screen is modal2

                await pilot.press("f1")
                await pilot.pause(0.1)
                assert app.screen is not modal2

    asyncio.run(_test())


def test_tui_unmount_removes_character_shortcuts_observer(temp_workspace):
    """AutoSorterTUI.on_unmount() detaches both AI_CONSENT_GRANTED and ENABLE_CHARACTER_KEY_SHORTCUTS observers."""
    settings = AppSettings()
    settings._settings_model.AI_CONSENT_GRANTED = True

    async def _test():
        app = AutoSorterTUI(
            settings=settings, base_dir=temp_workspace, skip_wizard=True
        )
        async with app.run_test(size=(120, 40)) as pilot:
            await pilot.pause(0.05)
            assert (
                app._on_ai_consent_changed
                in AppSettings._class_observers["AI_CONSENT_GRANTED"]
            )
            assert (
                app._on_character_shortcuts_changed
                in AppSettings._class_observers["ENABLE_CHARACTER_KEY_SHORTCUTS"]
            )

        assert app._on_ai_consent_changed not in AppSettings._class_observers.get(
            "AI_CONSENT_GRANTED", []
        )
        assert (
            app._on_character_shortcuts_changed
            not in AppSettings._class_observers.get(
                "ENABLE_CHARACTER_KEY_SHORTCUTS", []
            )
        )

    asyncio.run(_test())


def test_audit_a11y_compliance_flags_unguarded_single_character_binding(temp_workspace):
    """audit_a11y_compliance() passes on existing screens and flags unguarded single-character bindings."""
    from textual.app import ComposeResult
    from textual.binding import Binding

    from smart_autosorter.ui.heading import Heading
    from smart_autosorter.ui.layout import ModalBox, ResponsiveModalScreen
    from smart_autosorter.ui.modals.help import TroubleshootingHelpModal
    from smart_autosorter.ui.modals.quarantine import QuarantineVaultModal
    from smart_autosorter.ui.modals.rules import ActiveRuleManagerModal

    class UnguardedCharModal(ResponsiveModalScreen[None]):
        BINDINGS = [
            Binding("escape", "dismiss", "Close", show=True),
            Binding("z", "do_unguarded", "Unguarded action", show=False),
            Binding("question_mark", "open_help_overlay(True)", "Help", show=False),
            Binding("f1", "open_help_overlay(False)", "Help", show=False),
        ]

        def compose(self) -> ComposeResult:
            with ModalBox(classes="modal-box"):
                yield Heading("Synthetic Modal", level=1)

        def action_do_unguarded(self) -> None:
            pass

    settings = AppSettings()
    settings._settings_model.AI_CONSENT_GRANTED = True

    async def _test():
        app = AutoSorterTUI(
            settings=settings, base_dir=temp_workspace, skip_wizard=True
        )
        async with app.run_test(size=(120, 45)) as pilot:
            await pilot.pause(0.05)

            # Root app passes the single-character binding audit
            root_audit = app.audit_a11y_compliance()
            assert not any(
                v["rule"] == "A11Y_UNGUARDED_CHARACTER_BINDING"
                for v in root_audit["violations"]
            )

            # Existing updated modals pass the single-character binding audit
            for modal in (
                QuarantineVaultModal(base_dir=temp_workspace),
                ActiveRuleManagerModal(settings=settings),
                ShortcutCheatSheetModal(),
                TroubleshootingHelpModal(),
            ):
                audit = modal.audit_a11y_compliance()
                assert not any(
                    v["rule"] == "A11Y_UNGUARDED_CHARACTER_BINDING"
                    for v in audit["violations"]
                ), f"{type(modal).__name__} reported unguarded char binding: {audit}"

            # Synthetic unguarded modal is flagged
            synthetic = UnguardedCharModal()
            await app.push_screen(synthetic)
            await pilot.pause(0.05)
            synthetic_audit = synthetic.audit_a11y_compliance()
            assert synthetic_audit["compliant"] is False
            char_violations = [
                v
                for v in synthetic_audit["violations"]
                if v["rule"] == "A11Y_UNGUARDED_CHARACTER_BINDING"
            ]
            assert len(char_violations) == 1
            assert "'z'" in char_violations[0]["message"]

    asyncio.run(_test())
