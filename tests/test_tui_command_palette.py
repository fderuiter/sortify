"""Unit tests for CommandPaletteModal overlay and Ctrl+K keybinding re-assignment."""

from unittest.mock import AsyncMock, patch

import pytest
from textual.widgets import Input, OptionList, Tree

from smart_autosorter.config import AppSettings, ScopedSettingsView
from smart_autosorter.ui.modals.command_palette import (
    DEFAULT_COMMAND_CATALOG,
    CommandPaletteModal,
)
from smart_autosorter.ui.modals.help import ShortcutCheatSheetModal
from smart_autosorter.ui.modals.models import ModelManagerModal
from smart_autosorter.ui.modals.rules import (
    ExportRulesModal,
    RuleImportModal,
    TemplateGalleryModal,
)
from smart_autosorter.ui.modals.settings import SettingsModal
from smart_autosorter.ui.tui import AutoSorterTUI

pytestmark = pytest.mark.xdist_group(name="tui_tree_filters")


@pytest.mark.anyio
async def test_command_palette_modal_mount_and_widgets(tmp_path):
    """Verify CommandPaletteModal mounts with input field, list, and status label."""
    settings = AppSettings()
    settings._settings_model.AI_CONSENT_GRANTED = True
    app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path))

    async with app.run_test() as pilot:
        await pilot.pause()
        app.action_open_command_palette()
        await pilot.pause()

        assert isinstance(app.screen, CommandPaletteModal)
        modal = app.screen
        inp = modal.query_one("#palette-input", Input)
        lst = modal.query_one("#palette-list", OptionList)

        assert inp.has_focus
        assert lst.option_count == len(DEFAULT_COMMAND_CATALOG)


@pytest.mark.anyio
async def test_command_palette_ctrl_k_binding(tmp_path):
    """Verify Ctrl+K keybinding triggers action_open_command_palette and ctrl+c is not bound."""
    settings = AppSettings()
    settings._settings_model.AI_CONSENT_GRANTED = True
    app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path))

    # Check class binding definition
    ctrl_k_bindings = [
        b
        for b in AutoSorterTUI.BINDINGS
        if hasattr(b, "key") and getattr(b, "key", None) == "ctrl+k"
    ]
    assert len(ctrl_k_bindings) == 1
    assert getattr(ctrl_k_bindings[0], "action", None) == "open_command_palette"

    # Verify ctrl+c is not globally bound
    ctrl_c_bindings = [
        b for b in AutoSorterTUI.BINDINGS if getattr(b, "key", None) == "ctrl+c"
    ]
    assert len(ctrl_c_bindings) == 0

    # Verify open_cro_forensic shortcut is cleared in catalog
    cro_cmd = next(c for c in DEFAULT_COMMAND_CATALOG if c.id == "open_cro_forensic")
    assert cro_cmd.shortcut == ""

    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.press("ctrl+k")
        await pilot.pause()

        assert isinstance(app.screen, CommandPaletteModal)


@pytest.mark.anyio
async def test_command_palette_cro_forensic_routing(tmp_path):
    """Verify CRO forensic ingest modal launches from command palette and not ctrl+c."""
    from smart_autosorter.plugins.clinical_compliance.tui_views import CROForensicModal

    settings = AppSettings()
    settings._settings_model.AI_CONSENT_GRANTED = True
    app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path))

    async with app.run_test() as pilot:
        await pilot.pause()

        # Pressing ctrl+c should not open CROForensicModal
        await pilot.press("ctrl+c")
        await pilot.pause()
        assert not isinstance(app.screen, CROForensicModal)

        # Open command palette and execute CRO forensic ingestion
        app.action_open_command_palette()
        await pilot.pause()
        assert isinstance(app.screen, CommandPaletteModal)

        await pilot.press("c", "r", "o")
        await pilot.pause()
        await pilot.press("enter")
        await pilot.pause()

        assert isinstance(app.screen, CROForensicModal)


@pytest.mark.anyio
async def test_command_palette_substring_search_filtering(tmp_path):
    """Verify typing query strings dynamically filters commands in real time."""
    modal = CommandPaletteModal()
    app = AutoSorterTUI(settings=AppSettings(), base_dir=str(tmp_path))

    async with app.run_test() as pilot:
        await pilot.pause()
        app.push_screen(modal)
        await pilot.pause()

        lst = modal.query_one("#palette-list", OptionList)
        initial_count = lst.option_count

        await pilot.press("s", "c", "a", "n")
        await pilot.pause()
        filtered_count = lst.option_count

        assert filtered_count < initial_count
        assert filtered_count >= 1

        # Check option label contains 'Scan'
        opt = lst.get_option_at_index(0)
        assert "scan" in str(opt.prompt).lower() or (
            opt.id and "scan" in opt.id.lower()
        )


@pytest.mark.anyio
async def test_command_palette_execute_action_via_enter(tmp_path):
    """Verify pressing Enter on highlighted palette option triggers corresponding action."""
    settings = AppSettings()
    settings._settings_model.AI_CONSENT_GRANTED = True
    app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path))

    async with app.run_test() as pilot:
        await pilot.pause()
        app.action_open_command_palette()
        await pilot.pause()

        # Type "settings" to filter down to Open Settings
        await pilot.press("s", "e", "t", "t", "i", "n", "g", "s")
        await pilot.pause()

        # Press Enter to select
        await pilot.press("enter")
        await pilot.pause()

        # CommandPaletteModal should be dismissed and SettingsModal opened
        assert isinstance(app.screen, SettingsModal)


@pytest.mark.anyio
async def test_command_palette_access_model_manager(tmp_path):
    """Verify searching 'model' in command palette launches ModelManagerModal."""
    settings = AppSettings()
    settings._settings_model.AI_CONSENT_GRANTED = True
    app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path))

    async with app.run_test() as pilot:
        await pilot.pause()
        app.action_open_command_palette()
        await pilot.pause()

        await pilot.press("m", "o", "d", "e", "l")
        await pilot.pause()
        await pilot.press("enter")
        await pilot.pause()

        assert isinstance(app.screen, ModelManagerModal)


@pytest.mark.anyio
async def test_command_palette_escape_dismissal(tmp_path):
    """Verify pressing Escape closes command palette without taking action."""
    settings = AppSettings()
    settings._settings_model.AI_CONSENT_GRANTED = True
    app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path))

    async with app.run_test() as pilot:
        await pilot.pause()
        app.action_open_command_palette()
        await pilot.pause()

        assert isinstance(app.screen, CommandPaletteModal)

        await pilot.press("escape")
        await pilot.pause()

        assert not isinstance(app.screen, CommandPaletteModal)


@pytest.mark.anyio
async def test_command_palette_arrow_navigation(tmp_path):
    """Verify Up/Down arrow keys move selection in the option list."""
    modal = CommandPaletteModal()
    app = AutoSorterTUI(settings=AppSettings(), base_dir=str(tmp_path))

    async with app.run_test() as pilot:
        await pilot.pause()
        app.push_screen(modal)
        await pilot.pause()

        lst = modal.query_one("#palette-list", OptionList)
        assert lst.highlighted == 0

        await pilot.press("down")
        await pilot.pause()
        assert lst.highlighted == 1

        await pilot.press("up")
        await pilot.pause()
        assert lst.highlighted == 0


@pytest.mark.anyio
async def test_shortcut_cheat_sheet_displays_command_palette_label():
    """Verify shortcut cheat sheet displays Ctrl+K for Command Palette Overlay."""
    sheet = ShortcutCheatSheetModal()
    app = AutoSorterTUI(settings=AppSettings())
    async with app.run_test() as pilot:
        await pilot.pause()
        app.push_screen(sheet)
        await pilot.pause()

        rendered_labels = " ".join([str(lbl.render()) for lbl in sheet.query("Label")])
        assert "Ctrl+K" in rendered_labels
        assert (
            "command palette" in rendered_labels.lower()
            or "palette" in rendered_labels.lower()
        )


@pytest.mark.anyio
async def test_command_palette_catalog_contains_rule_and_daemon_entries():
    """Verify DEFAULT_COMMAND_CATALOG includes template gallery, export rules, import rules, and daemon."""
    cmd_ids = {cmd.id: cmd for cmd in DEFAULT_COMMAND_CATALOG}

    assert "open_template_gallery" in cmd_ids
    gallery_cmd = cmd_ids["open_template_gallery"]
    assert gallery_cmd.category == "Rules"
    assert (
        "template" in gallery_cmd.title.lower()
        or "template" in gallery_cmd.description.lower()
    )
    assert gallery_cmd.action_name == "action_open_template_gallery"

    assert "export_rules" in cmd_ids
    export_cmd = cmd_ids["export_rules"]
    assert export_cmd.category == "Rules"
    assert "export" in export_cmd.title.lower()
    assert export_cmd.action_name == "action_export_rules"

    assert "import_rules" in cmd_ids
    import_cmd = cmd_ids["import_rules"]
    assert import_cmd.category == "Rules"
    assert "import" in import_cmd.title.lower()
    assert import_cmd.action_name == "action_import_rules"

    assert "toggle_daemon" in cmd_ids
    daemon_cmd = cmd_ids["toggle_daemon"]
    assert daemon_cmd.category in ("System", "Workspace")
    assert "daemon" in daemon_cmd.title.lower()
    assert daemon_cmd.shortcut == "p"
    assert "Ctrl+T" not in daemon_cmd.shortcut
    assert daemon_cmd.action_name == "action_toggle_daemon"

    assert "open_daemon_manager" in cmd_ids
    manager_cmd = cmd_ids["open_daemon_manager"]
    assert manager_cmd.category == "System"
    assert manager_cmd.title == "Open Daemon Manager"
    assert manager_cmd.shortcut == "Ctrl+T"
    assert manager_cmd.action_name == "action_open_daemon_manager"


@pytest.mark.anyio
async def test_command_palette_option_list_shows_daemon_shortcuts(tmp_path):
    """Verify daemon manager (Ctrl+T) and toggle daemon (p) render accurate shortcuts in OptionList."""
    modal = CommandPaletteModal()
    app = AutoSorterTUI(settings=AppSettings(), base_dir=str(tmp_path))

    async with app.run_test() as pilot:
        await pilot.pause()
        app.push_screen(modal)
        await pilot.pause()

        lst = modal.query_one("#palette-list", OptionList)
        prompts_by_id = {
            lst.get_option_at_index(i).id: str(lst.get_option_at_index(i).prompt)
            for i in range(lst.option_count)
        }
        assert "toggle_daemon" in prompts_by_id
        assert "(p)" in prompts_by_id["toggle_daemon"]
        assert "Ctrl+T" not in prompts_by_id["toggle_daemon"]

        assert "open_daemon_manager" in prompts_by_id
        assert "Ctrl+T" in prompts_by_id["open_daemon_manager"]
        assert "Open Daemon Manager" in prompts_by_id["open_daemon_manager"]


@pytest.mark.anyio
async def test_command_palette_launch_template_gallery(tmp_path):
    """Verify searching 'template' and pressing Enter directly opens TemplateGalleryModal with settings and restores focus on close."""
    settings = AppSettings()
    settings._settings_model.AI_CONSENT_GRANTED = True
    app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path))

    async with app.run_test() as pilot:
        await pilot.pause()
        app.action_open_command_palette()
        await pilot.pause()

        assert isinstance(app.screen, CommandPaletteModal)
        await pilot.press("t", "e", "m", "p", "l", "a", "t", "e")
        await pilot.pause()
        await pilot.press("enter")
        await pilot.pause()

        assert isinstance(app.screen, TemplateGalleryModal)
        assert isinstance(app.screen.settings, ScopedSettingsView)
        assert app.screen.settings.root_settings is app.settings

        # Closing modal returns focus to #plan-tree
        await pilot.press("escape")
        await pilot.pause()
        assert not isinstance(app.screen, TemplateGalleryModal)
        tree = app.query_one("#plan-tree", Tree)
        assert tree.has_focus


@pytest.mark.anyio
async def test_command_palette_launch_export_rules(tmp_path):
    """Verify searching 'export' and pressing Enter directly opens ExportRulesModal with settings and restores focus on close."""
    settings = AppSettings()
    settings._settings_model.AI_CONSENT_GRANTED = True
    app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path))

    async with app.run_test() as pilot:
        await pilot.pause()
        app.action_open_command_palette()
        await pilot.pause()

        assert isinstance(app.screen, CommandPaletteModal)
        await pilot.press("e", "x", "p", "o", "r", "t")
        await pilot.pause()
        await pilot.press("enter")
        await pilot.pause()

        assert isinstance(app.screen, ExportRulesModal)
        assert isinstance(app.screen.settings, ScopedSettingsView)
        assert app.screen.settings.root_settings is app.settings

        # Closing modal returns focus to #plan-tree
        await pilot.press("escape")
        await pilot.pause()
        assert not isinstance(app.screen, ExportRulesModal)
        tree = app.query_one("#plan-tree", Tree)
        assert tree.has_focus


@pytest.mark.anyio
async def test_command_palette_launch_import_rules(tmp_path):
    """Verify searching 'import' and pressing Enter directly opens RuleImportModal with settings and restores focus on close."""
    settings = AppSettings()
    settings._settings_model.AI_CONSENT_GRANTED = True
    app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path))

    async with app.run_test() as pilot:
        await pilot.pause()
        app.action_open_command_palette()
        await pilot.pause()

        assert isinstance(app.screen, CommandPaletteModal)
        await pilot.press("i", "m", "p", "o", "r", "t")
        await pilot.pause()
        await pilot.press("enter")
        await pilot.pause()

        assert isinstance(app.screen, RuleImportModal)
        assert isinstance(app.screen.settings, ScopedSettingsView)
        assert app.screen.settings.root_settings is app.settings

        # Closing modal returns focus to #plan-tree
        await pilot.press("escape")
        await pilot.pause()
        assert not isinstance(app.screen, RuleImportModal)
        tree = app.query_one("#plan-tree", Tree)
        assert tree.has_focus


@pytest.mark.anyio
async def test_command_palette_toggle_daemon_async_dispatch(tmp_path):
    """Verify searching 'daemon' and pressing Enter triggers async action_toggle_daemon via worker without warning."""
    settings = AppSettings()
    settings._settings_model.AI_CONSENT_GRANTED = True
    app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path))

    fake_pid_info = {"pid": 99999, "socket_path": "/fake/socket"}
    current_mock_status = {"status": "running", "is_running": True, "is_paused": False}

    async def fake_send_command(cmd, timeout=2.0):
        if cmd == "pause":
            current_mock_status["status"] = "paused"
            current_mock_status["is_paused"] = True
            return {"status": "paused", "message": "Daemon triage pipeline paused"}
        elif cmd == "resume":
            current_mock_status["status"] = "running"
            current_mock_status["is_paused"] = False
            return {"status": "resumed", "message": "Daemon triage pipeline resumed"}
        return dict(current_mock_status)

    mock_send_command = AsyncMock(side_effect=fake_send_command)

    with (
        patch("smart_autosorter.core.ipc.read_pid_file", return_value=fake_pid_info),
        patch("smart_autosorter.core.ipc.is_process_alive", return_value=True),
        patch(
            "smart_autosorter.core.ipc.DaemonIPCClient.send_command", mock_send_command
        ),
    ):
        async with app.run_test() as pilot:
            app._daemon_state = "active"
            app.update_status()
            await pilot.pause()

            app.action_open_command_palette()
            await pilot.pause()

            await pilot.press("d", "a", "e", "m", "o", "n")
            await pilot.pause()
            await pilot.press("enter")
            await pilot.pause()

            # Command palette dismissed
            assert not isinstance(app.screen, CommandPaletteModal)

            # Wait for worker coroutine to finish execution
            for _ in range(10):
                if app._daemon_state == "paused":
                    break
                await pilot.pause(delay=0.1)

            assert app._daemon_state == "paused"
            mock_send_command.assert_any_await("pause", timeout=2.0)
            assert any(
                "Watchdog daemon paused." in a["message"]
                and a["priority"] == "assertive"
                for a in app.announcements
            )


@pytest.mark.anyio
async def test_tui_direct_rule_actions(tmp_path):
    """Verify direct action methods on AutoSorterTUI open rule modals with settings."""
    settings = AppSettings()
    settings._settings_model.AI_CONSENT_GRANTED = True
    app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path))

    async with app.run_test() as pilot:
        await pilot.pause()

        # Template gallery action
        app.action_open_template_gallery()
        await pilot.pause()
        assert isinstance(app.screen, TemplateGalleryModal)
        assert isinstance(app.screen.settings, ScopedSettingsView)
        assert app.screen.settings.root_settings is app.settings
        await pilot.press("escape")
        await pilot.pause()

        # Export rules action
        app.action_export_rules()
        await pilot.pause()
        assert isinstance(app.screen, ExportRulesModal)
        assert isinstance(app.screen.settings, ScopedSettingsView)
        assert app.screen.settings.root_settings is app.settings
        await pilot.press("escape")
        await pilot.pause()

        # Import rules action
        app.action_import_rules()
        await pilot.pause()
        assert isinstance(app.screen, RuleImportModal)
        assert isinstance(app.screen.settings, ScopedSettingsView)
        assert app.screen.settings.root_settings is app.settings
        await pilot.press("escape")
        await pilot.pause()


@pytest.mark.anyio
async def test_model_manager_ctrl_g_binding_and_catalog_entry(tmp_path):
    """Verify Ctrl+G opens ModelManagerModal directly and is listed in palette and cheat sheet."""
    cmd = next(c for c in DEFAULT_COMMAND_CATALOG if c.id == "open_model_manager")
    assert cmd.shortcut == "Ctrl+G"

    ctrl_g = next((b for b in AutoSorterTUI.BINDINGS if b.key == "ctrl+g"), None)
    assert ctrl_g is not None
    assert ctrl_g.action == "open_model_manager"
    assert ctrl_g.show is False

    settings = AppSettings()
    settings._settings_model.AI_CONSENT_GRANTED = False
    app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path), skip_wizard=True)

    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.press("ctrl+g")
        await pilot.pause()
        assert isinstance(app.screen, ModelManagerModal)
        await pilot.press("escape")
        await pilot.pause()

        await pilot.press("?")
        await pilot.pause()
        assert isinstance(app.screen, ShortcutCheatSheetModal)
        rendered_labels = " ".join(
            str(lbl.render()) for lbl in app.screen.query("Label")
        )
        assert "Ctrl+G" in rendered_labels
        assert "Model Manager" in rendered_labels


@pytest.mark.anyio
async def test_command_palette_renders_literal_category_prefixes_for_all_entries(
    tmp_path,
):
    """Verify all registry entries in #palette-list preserve literal [Category] prefixes and filter across all fields."""
    import re

    from textual.content import Content

    from smart_autosorter.ui.command_registry import COMMAND_REGISTRY

    expected_palette_count = sum(1 for spec in COMMAND_REGISTRY if spec.show_in_palette)
    assert len(DEFAULT_COMMAND_CATALOG) == expected_palette_count

    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    settings._settings_model.AI_CONSENT_GRANTED = True
    app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path))

    def _svg_text() -> str:
        return re.sub(r"<[^>]+>", "", app.export_screenshot()).replace("&#160;", " ")

    async with app.run_test(size=(120, 45)) as pilot:
        await pilot.pause()
        app.action_open_command_palette()
        await pilot.pause()

        assert isinstance(app.screen, CommandPaletteModal)
        modal = app.screen
        inp = modal.query_one("#palette-input", Input)
        lst = modal.query_one("#palette-list", OptionList)
        assert lst.option_count == len(DEFAULT_COMMAND_CATALOG)

        for idx, cmd in enumerate(DEFAULT_COMMAND_CATALOG):
            opt = lst.get_option_at_index(idx)
            assert isinstance(opt.prompt, Content)
            assert opt.prompt.plain.startswith(f"[{cmd.category}]")
            assert cmd.title in opt.prompt.plain

        # Visible viewport renders literal bracketed categories instead of stripping them
        top_svg = _svg_text()
        assert "[Workspace]" in top_svg
        assert "[Settings]" in top_svg
        assert "[Rules]" in top_svg

        # Filter by title, category, description (including aligned undo copy), and shortcut
        queries_and_expected = [
            ("Starter Rule Templates", "open_template_gallery", "[Rules]"),
            ("Compliance", "open_cro_forensic", "[Compliance]"),
            ("undo sorts", "open_history", "[History]"),
            ("Ctrl+G", "open_model_manager", "[Models]"),
        ]
        for query, expected_id, expected_prefix in queries_and_expected:
            inp.value = query
            await pilot.pause()
            assert lst.option_count >= 1
            matched_ids = [
                lst.get_option_at_index(i).id for i in range(lst.option_count)
            ]
            assert expected_id in matched_ids
            first_opt = lst.get_option_at_index(0)
            assert isinstance(first_opt.prompt, Content)
            assert first_opt.prompt.plain.startswith(expected_prefix)
            rendered_svg = _svg_text().replace("&amp;", "&")
            assert expected_prefix in rendered_svg


@pytest.mark.anyio
async def test_registry_zero_drift_between_bindings_palette_and_cheat_sheet(tmp_path):
    """Verify every AutoSorterTUI.BINDINGS action has parity across palette and cheat sheet."""
    from textual.binding import Binding

    from smart_autosorter.ui.command_registry import (
        action_base_name,
        build_cheat_sheet_sections,
        build_default_palette_catalog,
    )

    binding_objs = [b for b in AutoSorterTUI.BINDINGS if isinstance(b, Binding)]
    live_actions = {action_base_name(b.action) for b in binding_objs}
    assert len(live_actions) == 39

    palette_catalog = build_default_palette_catalog()
    palette_actions = {
        cmd.action_name.removeprefix("action_") for cmd in palette_catalog
    }
    expected_palette_bound_actions = live_actions - {"open_command_palette"}
    missing_from_palette = expected_palette_bound_actions - palette_actions
    assert not missing_from_palette, f"Missing from palette: {missing_from_palette}"

    # Verify Ctrl+T -> open_daemon_manager and p -> toggle_daemon across all three surfaces
    ctrl_t = next(b for b in binding_objs if b.key == "ctrl+t")
    p_bind = next(b for b in binding_objs if b.key == "p")
    assert ctrl_t.action == "open_daemon_manager"
    assert action_base_name(p_bind.action) == "toggle_daemon"

    palette_by_id = {cmd.id: cmd for cmd in palette_catalog}
    assert palette_by_id["open_daemon_manager"].shortcut == "Ctrl+T"
    assert palette_by_id["toggle_daemon"].shortcut == "p"

    # Every bound command's shortcut appears in the cheat sheet
    sections = build_cheat_sheet_sections()
    all_sheet_shortcuts = {
        entry.shortcut for _, entries in sections for entry in entries
    }
    for cmd in palette_catalog:
        if cmd.shortcut:
            assert cmd.shortcut in all_sheet_shortcuts, (
                f"Shortcut {cmd.shortcut!r} for {cmd.id!r} missing from cheat sheet"
            )
    assert "Ctrl+K" in all_sheet_shortcuts

    # Verify modal shortcuts / under Quarantine Vault and Ctrl+U under Audit Report
    sections_by_title = dict(sections)
    quarantine_shortcuts = {e.shortcut for e in sections_by_title["Quarantine Vault"]}
    audit_shortcuts = {e.shortcut for e in sections_by_title["Audit Report"]}
    assert "/" in quarantine_shortcuts
    assert "Ctrl+U" in audit_shortcuts


@pytest.mark.anyio
async def test_command_palette_sample_dataset_opens_playground_without_disk_mutation(
    tmp_path,
):
    """Selecting Generate Sample Dataset in CommandPaletteModal opens SamplePlaygroundModal without writing files."""
    from smart_autosorter.ui.modals.sample_playground import SamplePlaygroundModal

    workspace = tmp_path / "clean_workspace"
    workspace.mkdir()
    settings = AppSettings()
    settings._settings_model.AI_CONSENT_GRANTED = True
    app = AutoSorterTUI(settings=settings, base_dir=str(workspace), skip_wizard=True)

    async with app.run_test() as pilot:
        await pilot.pause()
        app.action_open_command_palette()
        await pilot.pause()
        assert isinstance(app.screen, CommandPaletteModal)

        inp = app.screen.query_one("#palette-input", Input)
        inp.value = "Generate Sample Dataset"
        await pilot.pause()
        await pilot.press("enter")
        await pilot.pause()

        assert isinstance(app.screen, SamplePlaygroundModal)
        assert app.base_dir == str(workspace)
        assert list(workspace.iterdir()) == []


@pytest.mark.anyio
async def test_command_palette_hides_cro_forensic_when_clinical_plugin_disabled(
    tmp_path,
):
    """open_cro_forensic is hidden from CommandPaletteModal when clinical plugin is disabled."""
    from smart_autosorter.core.plugin_registry import PluginRegistry

    settings = AppSettings()
    settings._settings_model.AI_CONSENT_GRANTED = True
    app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path), skip_wizard=True)

    reg = PluginRegistry.get_instance()
    with patch.object(reg, "get_tui_view", return_value=None):
        async with app.run_test() as pilot:
            await pilot.pause()
            app.action_open_command_palette()
            await pilot.pause()

            assert isinstance(app.screen, CommandPaletteModal)
            lst = app.screen.query_one("#palette-list", OptionList)
            option_ids = [
                lst.get_option_at_index(i).id for i in range(lst.option_count)
            ]
            assert "open_cro_forensic" not in option_ids


@pytest.mark.anyio
async def test_command_palette_inline_preview_footer_updates_with_highlight(tmp_path):
    """Inline description preview footer shows highlighted command description and shortcut hint."""
    from textual.widgets import Label

    settings = AppSettings()
    settings._settings_model.AI_CONSENT_GRANTED = True
    app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path), skip_wizard=True)

    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.pause()
        app.action_open_command_palette()
        await pilot.pause()
        assert isinstance(app.screen, CommandPaletteModal)

        modal = app.screen
        preview = modal.query_one("#palette-preview", Label)
        first_cmd = modal._filtered_commands[0]
        assert first_cmd.description in str(preview.render())
        if first_cmd.shortcut:
            assert first_cmd.shortcut in str(preview.render())

        await pilot.press("down")
        await pilot.pause()
        second_cmd = modal._filtered_commands[1]
        assert second_cmd.description in str(preview.render())
        if second_cmd.shortcut:
            assert second_cmd.shortcut in str(preview.render())

        # Filter to Daemon Manager and confirm preview updates
        inp = modal.query_one("#palette-input", Input)
        inp.value = "Open Daemon Manager"
        await pilot.pause()
        assert "Daemon Watch Manager" in str(preview.render())
        assert "Ctrl+T" in str(preview.render())


@pytest.mark.anyio
async def test_shortcut_cheat_sheet_live_filter_and_modal_shortcuts(tmp_path):
    """ShortcutCheatSheetModal displays / under Quarantine Vault, Ctrl+U under Audit Report, and filters live."""
    from smart_autosorter.ui.heading import Heading

    settings = AppSettings()
    settings._settings_model.AI_CONSENT_GRANTED = True
    app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path), skip_wizard=True)

    async with app.run_test(size=(120, 45)) as pilot:
        await pilot.pause()
        app.action_open_cheat_sheet(False)
        await pilot.pause()
        assert isinstance(app.screen, ShortcutCheatSheetModal)
        sheet = app.screen

        filter_inp = sheet.query_one("#cheat-sheet-filter", Input)
        all_rows = list(sheet.query(".shortcut-row"))
        assert len(all_rows) > 0
        assert all(not r.has_class("hidden") for r in all_rows)

        # Verify Daemon Manager Ctrl+T and Toggle Daemon p are documented accurately
        all_text = "\n".join(str(r.render()) for r in all_rows)
        assert "Ctrl+T" in all_text
        assert "Daemon Watch Manager" in all_text
        assert "Ctrl+T / p" not in all_text
        assert "Search vault" in all_text
        assert "Quarantine Vault" in all_text

        # Filter live to Quarantine Vault
        filter_inp.value = "Quarantine Vault"
        await pilot.pause()
        visible_rows = [str(r.render()) for r in all_rows if not r.has_class("hidden")]
        assert len(visible_rows) < len(all_rows)
        assert any("/" in row and "Search vault" in row for row in visible_rows)
        visible_h2 = [
            str(h.render())
            for h in sheet.query(Heading)
            if getattr(h, "level", None) == 2 and not h.has_class("hidden")
        ]
        assert "Quarantine Vault:" in visible_h2
        assert "Rename:" not in visible_h2

        # Filter live to Audit Report
        filter_inp.value = "Audit Report"
        await pilot.pause()
        visible_rows = [str(r.render()) for r in all_rows if not r.has_class("hidden")]
        assert any(
            "Ctrl+U" in row and "Quarantine Vault" in row for row in visible_rows
        )

        # Unmatched query shows empty state
        filter_inp.value = "zzz_no_such_shortcut_zzz"
        await pilot.pause()
        assert all(r.has_class("hidden") for r in all_rows)
        assert not sheet.query_one("#cheat-sheet-empty").has_class("hidden")


@pytest.mark.anyio
async def test_daemon_toggle_warning_guides_to_ctrl_t_daemon_manager(tmp_path):
    """Warning when no daemon is running instructs user to press Ctrl+T to open Daemon Manager."""
    settings = AppSettings()
    settings._settings_model.AI_CONSENT_GRANTED = True
    app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path), skip_wizard=True)

    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.press("p")
        await pilot.pause()
        assert any(
            "Ctrl+T" in a["message"] and "Daemon Manager" in a["message"]
            for a in app.announcements
        )
