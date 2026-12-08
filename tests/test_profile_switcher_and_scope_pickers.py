"""Tests for profile switcher modal, status bar profile badge, and inline scope pickers."""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from textual.widgets import Button, DataTable, Input, OptionList, Select, Static

from app.config import AppSettings
from app.core.rule_scopes import (
    ScopedSettingsView,
    list_profile_names,
    normalize_folder_scope_key,
    resolve_profile_display_label,
    resolve_profile_settings_path,
)
from app.ui.modals.command_palette import DEFAULT_COMMAND_CATALOG, CommandPaletteModal
from app.ui.modals.edit import DirectorySelectModal, UnsavedWorkspaceSwitchModal
from app.ui.modals.profile import ProfileSwitcherModal
from app.ui.modals.rules import ActiveRuleManagerModal
from app.ui.tui import AutoSorterTUI

pytestmark = pytest.mark.xdist_group(name="tui_modals_rules")


@pytest.fixture(autouse=True)
def _isolate_profile_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Isolate AUTOSORTER_APP_DIR and disable abandoned-session lookup for fast TUI tests."""
    import app.core.session_catalog

    app_dir = tmp_path / "autosorter_home"
    app_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("AUTOSORTER_APP_DIR", str(app_dir))
    monkeypatch.setenv("PYTHON_KEYRING_BACKEND", "keyring.backends.fail.Keyring")
    monkeypatch.setattr(
        app.core.session_catalog, "find_abandoned_sessions", lambda *a, **k: []
    )


def test_list_profile_names_and_display_labels(tmp_path: Path) -> None:
    """Requirement 1: Discover valid JSON profiles and resolve labels for default, named, and custom paths."""
    app_dir = tmp_path / "app_home"
    assert list_profile_names(app_dir=app_dir) == []

    profiles_dir = app_dir / "profiles"
    profiles_dir.mkdir(parents=True)
    (profiles_dir / "work.json").write_text("{}", encoding="utf-8")
    (profiles_dir / "Personal.json").write_text("{}", encoding="utf-8")
    (profiles_dir / "notes.txt").write_text("ignore", encoding="utf-8")
    (profiles_dir / ".json").write_text("{}", encoding="utf-8")
    (profiles_dir / "nested_dir.json").mkdir()

    assert list_profile_names(app_dir=app_dir) == ["Personal", "work"]

    default_path = app_dir / "settings.json"
    work_path = resolve_profile_settings_path("work", app_dir=app_dir)
    custom_path = tmp_path / "custom_config.json"

    assert resolve_profile_display_label(None, app_dir=app_dir) == "Default"
    assert resolve_profile_display_label(default_path, app_dir=app_dir) == "Default"
    assert resolve_profile_display_label(work_path, app_dir=app_dir) == "work"
    assert (
        resolve_profile_display_label(custom_path, app_dir=app_dir)
        == "custom_config.json"
    )

    default_settings = AppSettings(filepath=str(default_path))
    work_settings = AppSettings(filepath=str(work_path))
    custom_settings = AppSettings(filepath=str(custom_path))
    scoped_work = ScopedSettingsView(work_settings, str(tmp_path))

    assert resolve_profile_display_label(default_settings, app_dir=app_dir) == "Default"
    assert resolve_profile_display_label(work_settings, app_dir=app_dir) == "work"
    assert resolve_profile_display_label(scoped_work, app_dir=app_dir) == "work"
    assert (
        resolve_profile_display_label(custom_settings, app_dir=app_dir)
        == "custom_config.json"
    )


@pytest.mark.anyio
async def test_status_bar_shows_profile_badge_for_default_named_and_custom(
    tmp_path: Path,
) -> None:
    """Requirement 2 & AC 1: Status bar displays [Profile: ...] for default, --profile, and --settings-file."""
    # Default profile
    default_settings = AppSettings()
    default_settings._settings_model.AI_CONSENT_GRANTED = True
    app_default = AutoSorterTUI(settings=default_settings, skip_wizard=True)
    async with app_default.run_test(size=(110, 30)) as pilot:
        await pilot.pause()
        sb = app_default.query_one("#status-bar", Static)
        assert "[Profile: Default]" in str(sb.render())

    # Named profile
    work_fp = resolve_profile_settings_path("work")
    work_settings = AppSettings(filepath=str(work_fp))
    work_settings._settings_model.AI_CONSENT_GRANTED = True
    app_work = AutoSorterTUI(settings=work_settings, skip_wizard=True)
    async with app_work.run_test(size=(110, 30)) as pilot:
        await pilot.pause()
        sb = app_work.query_one("#status-bar", Static)
        assert "[Profile: work]" in str(sb.render())

    # Custom settings file
    custom_fp = tmp_path / "team_rules.json"
    custom_settings = AppSettings(filepath=str(custom_fp))
    custom_settings._settings_model.AI_CONSENT_GRANTED = True
    app_custom = AutoSorterTUI(settings=custom_settings, skip_wizard=True)
    async with app_custom.run_test(size=(110, 30)) as pilot:
        await pilot.pause()
        sb = app_custom.query_one("#status-bar", Static)
        assert "[Profile: team_rules.json]" in str(sb.render())


@pytest.mark.anyio
async def test_command_palette_opens_profile_switcher_and_creates_valid_profile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Requirements 3, 4, 5 & AC 2: Command palette opens ProfileSwitcherModal, rejects invalid names, and switches live."""
    assert any(
        c.id == "switch_profile"
        and c.title == "Switch Configuration Profile"
        and c.action_name == "action_switch_profile"
        for c in DEFAULT_COMMAND_CATALOG
    )

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    settings = AppSettings()
    settings._settings_model.AI_CONSENT_GRANTED = True
    app = AutoSorterTUI(settings=settings, base_dir=str(workspace), skip_wizard=True)

    scan_calls: list[str] = []
    monkeypatch.setattr(
        app,
        "action_scan_directory",
        lambda: scan_calls.append(resolve_profile_display_label(app.settings)),
    )
    app.pipeline = object()
    flushed_paths: list[str] = []
    orig_flush = AppSettings.flush

    def _spy_flush(self_inst: AppSettings) -> None:
        flushed_paths.append(self_inst._filepath)
        orig_flush(self_inst)

    monkeypatch.setattr(AppSettings, "flush", _spy_flush)

    async with app.run_test(size=(110, 30)) as pilot:
        await pilot.pause()

        # Open via Command Palette
        app.action_open_command_palette()
        await pilot.pause()
        assert isinstance(app.screen, CommandPaletteModal)

        inp_palette = app.screen.query_one("#palette-input", Input)
        inp_palette.value = "Switch Configuration Profile"
        await pilot.pause()
        await pilot.pause()
        await pilot.press("enter")
        await pilot.pause()
        await pilot.pause()

        assert isinstance(app.screen, ProfileSwitcherModal)
        modal = app.screen

        # Reject invalid profile names using resolve_profile_settings_path
        new_inp = modal.query_one("#input-new-profile", Input)
        new_inp.value = "../escape"
        await pilot.pause()
        modal.query_one("#btn-create-profile", Button).press()
        await pilot.pause()
        err_text = str(modal.query_one("#lbl-profile-error", Static).render())
        assert "Invalid profile name" in err_text
        assert isinstance(app.screen, ProfileSwitcherModal)

        # Create and activate valid named profile 'work'
        new_inp.value = "work"
        await pilot.pause()
        modal.query_one("#btn-create-profile", Button).press()
        await pilot.pause()
        await pilot.pause()

        assert not isinstance(app.screen, ProfileSwitcherModal)
        assert settings._filepath in flushed_paths
        assert resolve_profile_display_label(app.settings) == "work"
        assert app.pipeline is None
        assert app._active_folder_settings is None
        assert resolve_profile_settings_path("work").is_file()
        assert scan_calls == ["work"]

        sb = app.query_one("#status-bar", Static)
        assert "[Profile: work]" in str(sb.render())


@pytest.mark.anyio
async def test_profile_switch_guards_unsaved_manual_edits_with_confirmation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Requirement 5 & AC 3: Switching profiles with unsaved manual edits prompts UnsavedWorkspaceSwitchModal."""
    work_fp = resolve_profile_settings_path("work")
    work_fp.parent.mkdir(parents=True, exist_ok=True)
    work_fp.write_text("{}", encoding="utf-8")

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    settings = AppSettings()
    settings._settings_model.AI_CONSENT_GRANTED = True
    app = AutoSorterTUI(settings=settings, base_dir=str(workspace), skip_wizard=True)
    monkeypatch.setattr(app, "action_scan_directory", lambda: None)

    async with app.run_test(size=(110, 30)) as pilot:
        await pilot.pause()
        # Simulate unsaved manual plan edit
        app._manual_plan_edits["/tmp/a.pdf"] = {"target": "Finance"}

        app.action_switch_profile()
        await pilot.pause()
        assert isinstance(app.screen, ProfileSwitcherModal)
        opt_list = app.screen.query_one("#profile-option-list", OptionList)
        # Index 0 is Default, index 1 is 'work'
        opt_list.highlighted = 1
        app.screen.query_one("#btn-switch-profile", Button).press()
        await pilot.pause()
        await pilot.pause()

        # Guard modal should appear
        assert isinstance(app.screen, UnsavedWorkspaceSwitchModal)

        # Cancel keeps current profile and manual edits intact
        app.screen.query_one("#btn-cancel-switch", Button).press()
        await pilot.pause()
        await pilot.pause()
        assert resolve_profile_display_label(app.settings) == "Default"
        assert "/tmp/a.pdf" in app._manual_plan_edits

        # Trigger again and confirm discard & switch
        app.action_switch_profile()
        await pilot.pause()
        assert isinstance(app.screen, ProfileSwitcherModal)
        opt_list = app.screen.query_one("#profile-option-list", OptionList)
        opt_list.highlighted = 1
        app.screen.query_one("#btn-switch-profile", Button).press()
        await pilot.pause()
        await pilot.pause()
        assert isinstance(app.screen, UnsavedWorkspaceSwitchModal)

        app.screen.query_one("#btn-confirm-switch", Button).press()
        await pilot.pause()
        await pilot.pause()

        assert resolve_profile_display_label(app.settings) == "work"
        assert app._manual_plan_edits == {}


@pytest.mark.anyio
async def test_directory_select_modal_renders_and_validates_configured_scopes(
    tmp_path: Path,
) -> None:
    """Requirement 6 & AC 4: DirectorySelectModal renders saved scopes, stages valid ones, and errors on missing ones."""
    valid_dir = tmp_path / "InvoicesFolder"
    valid_dir.mkdir()
    missing_dir = tmp_path / "DeletedFolder"

    settings = AppSettings()
    settings._settings_model.AI_CONSENT_GRANTED = True
    settings.FOLDER_RULE_SCOPES = {
        normalize_folder_scope_key(str(valid_dir)): {
            "KEYWORD_RULES": {"invoice": "Finance"}
        },
        normalize_folder_scope_key(str(missing_dir)): {
            "KEYWORD_RULES": {"receipt": "Expenses"}
        },
    }

    app = AutoSorterTUI(settings=settings, skip_wizard=True)
    async with app.run_test(size=(110, 34)) as pilot:
        await pilot.pause()
        modal = DirectorySelectModal(current_dir="", settings=settings)
        app.push_screen(modal)
        await pilot.pause()
        await pilot.pause()

        scope_list = modal.query_one("#configured-scopes-list", OptionList)
        assert scope_list.option_count == 2

        # Find indices for missing vs valid scope
        valid_idx = next(
            i
            for i, p in enumerate(modal._configured_scopes)
            if os.path.normcase(p)
            == os.path.normcase(normalize_folder_scope_key(str(valid_dir)))
        )
        missing_idx = next(
            i
            for i, p in enumerate(modal._configured_scopes)
            if os.path.normcase(p)
            == os.path.normcase(normalize_folder_scope_key(str(missing_dir)))
        )

        # Selecting missing folder reports a clear error and does not stage it
        scope_list.highlighted = missing_idx
        scope_list.action_select()
        await pilot.pause()
        err_msg = str(modal.query_one("#lbl-error", Static).render())
        assert "does not exist" in err_msg
        assert modal.selected_sources == []

        # Selecting valid folder stages it in one action
        scope_list.highlighted = valid_idx
        scope_list.action_select()
        await pilot.pause()
        assert os.path.abspath(str(valid_dir)) in modal.selected_sources
        assert str(modal.query_one("#lbl-error", Static).render()) == ""


@pytest.mark.anyio
async def test_active_rule_manager_scope_selector_switches_and_persists(
    tmp_path: Path,
) -> None:
    """Requirement 7 & AC 5: ActiveRuleManagerModal switches between Global Rules, active folder, and saved scopes."""
    folder_a = tmp_path / "FolderA"
    folder_b = tmp_path / "FolderB"
    folder_a.mkdir()
    folder_b.mkdir()

    settings = AppSettings()
    settings._settings_model.AI_CONSENT_GRANTED = True
    settings.KEYWORD_RULES = {"global_kw": "Global/Docs"}
    settings.for_folder(str(folder_a)).KEYWORD_RULES = {"alpha_kw": "Alpha/Files"}
    settings.for_folder(str(folder_b)).KEYWORD_RULES = {"beta_kw": "Beta/Files"}
    settings.flush()

    app = AutoSorterTUI(settings=settings, base_dir=str(folder_a), skip_wizard=True)
    async with app.run_test(size=(120, 36)) as pilot:
        await pilot.pause()
        modal = ActiveRuleManagerModal(app.get_active_settings())
        app.push_screen(modal)
        await pilot.pause()
        await pilot.pause()

        scope_sel = modal.query_one("#select-rule-scope", Select)
        table = modal.query_one("#rules-table", DataTable)

        # Initially scoped to FolderA (sees global_kw + alpha_kw, not beta_kw)
        initial_patterns = {r["pattern"] for r in modal._rules_data}
        assert "alpha_kw" in initial_patterns
        assert "global_kw" in initial_patterns
        assert "beta_kw" not in initial_patterns

        # Switch to Global Rules
        scope_sel.value = "__global__"
        await pilot.pause()
        await pilot.pause()
        global_patterns = {r["pattern"] for r in modal._rules_data}
        assert "global_kw" in global_patterns
        assert "alpha_kw" not in global_patterns
        assert "beta_kw" not in global_patterns
        assert not isinstance(modal.settings, ScopedSettingsView)
        assert table.row_count == len(modal._filtered_rules_data)

        # Switch to FolderB (saved scope key)
        key_b = normalize_folder_scope_key(str(folder_b))
        scope_sel.value = key_b
        await pilot.pause()
        await pilot.pause()
        b_patterns = {r["pattern"] for r in modal._rules_data}
        assert "beta_kw" in b_patterns
        assert "global_kw" in b_patterns
        assert "alpha_kw" not in b_patterns
        assert isinstance(modal.settings, ScopedSettingsView)

        # Mutate a rule while in FolderB scope and verify persistence to FolderB only
        modal.settings.KEYWORD_RULES = {
            **modal.settings.KEYWORD_RULES,
            "gamma_kw": "Beta/Gamma",
        }
        settings.flush()

        assert "gamma_kw" in settings.for_folder(str(folder_b)).KEYWORD_RULES
        assert "gamma_kw" not in settings.KEYWORD_RULES
        assert "gamma_kw" not in settings.for_folder(str(folder_a)).KEYWORD_RULES
