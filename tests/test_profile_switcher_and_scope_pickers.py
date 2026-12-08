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


@pytest.mark.anyio
async def test_profile_switcher_pins_and_highlights_custom_settings_file(
    tmp_path: Path,
) -> None:
    """Requirement 1 & AC 1: Custom --settings-file session is pinned at index 0 and highlighted on mount."""
    work_fp = resolve_profile_settings_path("work")
    work_fp.parent.mkdir(parents=True, exist_ok=True)
    work_fp.write_text("{}", encoding="utf-8")

    custom_fp = tmp_path / "custom-rules.json"
    custom_settings = AppSettings(filepath=str(custom_fp))
    custom_settings._settings_model.AI_CONSENT_GRANTED = True

    app = AutoSorterTUI(settings=custom_settings, skip_wizard=True)
    async with app.run_test(size=(110, 32)) as pilot:
        await pilot.pause()
        app.action_switch_profile()
        await pilot.pause()
        await pilot.pause()

        assert isinstance(app.screen, ProfileSwitcherModal)
        modal = app.screen
        opt_list = modal.query_one("#profile-option-list", OptionList)
        assert opt_list.highlighted == 0
        first_opt = opt_list.get_option_at_index(0)
        assert first_opt.id == "__custom__"
        assert "custom-rules.json (Custom · active)" in str(first_opt.prompt)
        assert modal.query_one("#btn-rename-profile", Button).disabled is True
        assert modal.query_one("#btn-delete-profile", Button).disabled is True
        assert modal.query_one("#btn-clone-profile", Button).disabled is False

        # Highlighting saved profile 'work' enables Rename and Delete
        work_idx = next(
            i
            for i in range(opt_list.option_count)
            if opt_list.get_option_at_index(i).id == "profile:work"
        )
        opt_list.highlighted = work_idx
        await pilot.pause()
        assert modal.query_one("#btn-rename-profile", Button).disabled is False
        assert modal.query_one("#btn-delete-profile", Button).disabled is False


@pytest.mark.anyio
async def test_profile_switcher_clone_rename_and_delete_atomic_and_in_place(
    tmp_path: Path,
) -> None:
    """Requirement 2 & AC 2: Clone, Rename, and Delete update ~/.autosorter/profiles/ atomically without closing modal."""
    import json

    from app.ui.modals.profile import (
        ProfileDeleteConfirmModal,
        ProfileNamePromptModal,
    )

    work_fp = resolve_profile_settings_path("work")
    work_fp.parent.mkdir(parents=True, exist_ok=True)
    work_fp.write_text(
        json.dumps({"KEYWORD_RULES": {"invoice": "Finance/Work"}}), encoding="utf-8"
    )

    default_settings = AppSettings()
    default_settings._settings_model.AI_CONSENT_GRANTED = True
    app = AutoSorterTUI(settings=default_settings, skip_wizard=True)

    async with app.run_test(size=(110, 32)) as pilot:
        await pilot.pause()
        app.action_switch_profile()
        await pilot.pause()
        assert isinstance(app.screen, ProfileSwitcherModal)
        modal = app.screen
        opt_list = modal.query_one("#profile-option-list", OptionList)

        # Default is protected from rename and delete
        assert opt_list.highlighted == 0
        assert modal.query_one("#btn-rename-profile", Button).disabled is True
        assert modal.query_one("#btn-delete-profile", Button).disabled is True

        # Select 'work' and Clone -> 'work-clone'
        work_idx = next(
            i
            for i in range(opt_list.option_count)
            if opt_list.get_option_at_index(i).id == "profile:work"
        )
        opt_list.highlighted = work_idx
        await pilot.pause()
        modal.query_one("#btn-clone-profile", Button).press()
        await pilot.pause()
        assert isinstance(app.screen, ProfileNamePromptModal)
        inp = app.screen.query_one("#input-profile-target-name", Input)
        inp.value = "work-clone"
        await pilot.pause()
        app.screen.query_one("#btn-confirm-profile-name", Button).press()
        await pilot.pause()
        await pilot.pause()

        # Modal stays open and shows cloned profile with copied contents
        assert isinstance(app.screen, ProfileSwitcherModal)
        clone_fp = resolve_profile_settings_path("work-clone")
        assert clone_fp.is_file()
        assert json.loads(clone_fp.read_text(encoding="utf-8"))["KEYWORD_RULES"] == {
            "invoice": "Finance/Work"
        }
        assert "work-clone" in list_profile_names()

        # Rename 'work-clone' -> 'work-renamed'
        clone_idx = next(
            i
            for i in range(opt_list.option_count)
            if opt_list.get_option_at_index(i).id == "profile:work-clone"
        )
        opt_list.highlighted = clone_idx
        await pilot.pause()
        modal.query_one("#btn-rename-profile", Button).press()
        await pilot.pause()
        assert isinstance(app.screen, ProfileNamePromptModal)
        inp = app.screen.query_one("#input-profile-target-name", Input)
        inp.value = "work-renamed"
        await pilot.pause()
        app.screen.query_one("#btn-confirm-profile-name", Button).press()
        await pilot.pause()
        await pilot.pause()

        assert isinstance(app.screen, ProfileSwitcherModal)
        renamed_fp = resolve_profile_settings_path("work-renamed")
        assert renamed_fp.is_file()
        assert not clone_fp.exists()
        assert "work-renamed" in list_profile_names()

        # Delete 'work-renamed' with confirmation
        renamed_idx = next(
            i
            for i in range(opt_list.option_count)
            if opt_list.get_option_at_index(i).id == "profile:work-renamed"
        )
        opt_list.highlighted = renamed_idx
        await pilot.pause()
        modal.query_one("#btn-delete-profile", Button).press()
        await pilot.pause()
        assert isinstance(app.screen, ProfileDeleteConfirmModal)
        app.screen.query_one("#btn-confirm-delete-profile", Button).press()
        await pilot.pause()
        await pilot.pause()

        assert isinstance(app.screen, ProfileSwitcherModal)
        assert not renamed_fp.exists()
        assert "work-renamed" not in list_profile_names()


def test_singleton_rebind_settings_model_registry_and_download_manager(
    tmp_path: Path,
) -> None:
    """Requirement 3 & AC 3: SharedModelRegistry and DownloadManager rebind settings, unload models, and swap PROXY observer."""
    from unittest.mock import MagicMock

    from app.core.downloader import DownloadManager
    from app.core.model_registry import SharedModelRegistry

    old_settings = AppSettings(filepath=str(tmp_path / "old.json"))
    old_settings._settings_model.AI_CONSENT_GRANTED = True
    old_settings._settings_model.MODEL_THREADS = 4

    new_settings = AppSettings(filepath=str(tmp_path / "new.json"))
    new_settings._settings_model.AI_CONSENT_GRANTED = False
    new_settings._settings_model.MODEL_THREADS = 1
    new_settings._settings_model.PROXY = "http://proxy.internal:8080"
    new_settings._settings_model.TRUSTED_MODEL_HOSTS = ["models.example.org"]

    registry = SharedModelRegistry.get_instance()
    dummy_model = MagicMock()
    registry._cached_settings = old_settings
    registry._models["dummy_onnx"] = dummy_model

    registry.rebind_settings(new_settings)
    assert registry._cached_settings is new_settings
    assert registry.get_thread_limit() == 1
    assert "dummy_onnx" not in registry._models
    dummy_model.unload.assert_called_once()

    DownloadManager.reset_instance()
    dm = DownloadManager(settings=old_settings)
    assert dm._settings is old_settings

    dm.rebind_settings(new_settings)
    assert dm._settings is new_settings
    assert dm._proxy == "http://proxy.internal:8080"
    assert "models.example.org" in dm._get_trusted_hosts()
    DownloadManager.reset_instance()


@pytest.mark.anyio
async def test_tui_profile_switch_rebinds_singletons_and_warns_about_active_daemons(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Requirement 4 & AC 3, AC 4: Switching profiles rebinds singletons, shows amber daemon warning banner, and announces active daemons."""
    from unittest.mock import MagicMock

    from app.core.downloader import DownloadManager
    from app.core.model_registry import SharedModelRegistry
    from app.ui.modals.daemon import DaemonWatchManagerModal

    workspace = tmp_path / "watched_inbox"
    workspace.mkdir()

    custom_fp = tmp_path / "custom-rules.json"
    custom_settings = AppSettings(filepath=str(custom_fp))
    custom_settings._settings_model.AI_CONSENT_GRANTED = True
    custom_settings.flush()

    target_fp = resolve_profile_settings_path("strict")
    target_settings = AppSettings(filepath=str(target_fp))
    target_settings._settings_model.AI_CONSENT_GRANTED = False
    target_settings._settings_model.PROXY = "http://strict.proxy:3128"
    target_settings.flush()

    registry = SharedModelRegistry.get_instance()
    dummy_model = MagicMock()
    registry._cached_settings = custom_settings
    registry._models["active_model"] = dummy_model

    DownloadManager.reset_instance()
    dm = DownloadManager.get_instance()
    dm.rebind_settings(custom_settings)

    app = AutoSorterTUI(
        settings=custom_settings, base_dir=str(workspace), skip_wizard=True
    )
    monkeypatch.setattr(app, "action_scan_directory", lambda: None)
    monkeypatch.setattr(app, "_collect_active_daemons", lambda: [str(workspace)])

    announcements: list[str] = []
    orig_announce = app.announce
    monkeypatch.setattr(
        app,
        "announce",
        lambda msg, priority="polite": (
            announcements.append(str(msg)),
            orig_announce(msg, priority=priority),
        ),
    )

    async with app.run_test(size=(110, 34)) as pilot:
        await pilot.pause()
        app.action_switch_profile()
        await pilot.pause()
        await pilot.pause()

        assert isinstance(app.screen, ProfileSwitcherModal)
        warning_text = str(app.screen.query_one("#lbl-daemon-warning", Static).render())
        assert "still uses custom-rules.json after switching" in warning_text

        # Clicking 'Open Daemon Manager' closes switcher and opens DaemonWatchManagerModal
        app.screen.query_one("#btn-open-daemon-manager", Button).press()
        await pilot.pause()
        await pilot.pause()
        assert isinstance(app.screen, DaemonWatchManagerModal)
        await pilot.press("escape")
        await pilot.pause()

        # Re-open switcher and switch to 'strict' (AI_CONSENT_GRANTED=False)
        app.action_switch_profile()
        await pilot.pause()
        assert isinstance(app.screen, ProfileSwitcherModal)
        opt_list = app.screen.query_one("#profile-option-list", OptionList)
        strict_idx = next(
            i
            for i in range(opt_list.option_count)
            if opt_list.get_option_at_index(i).id == "profile:strict"
        )
        opt_list.highlighted = strict_idx
        app.screen.query_one("#btn-switch-profile", Button).press()
        await pilot.pause()
        await pilot.pause()

        assert resolve_profile_display_label(app.settings) == "strict"
        assert registry._cached_settings is app.settings
        assert "active_model" not in registry._models
        dummy_model.unload.assert_called_once()
        assert dm._settings is app.settings
        assert dm._proxy == "http://strict.proxy:3128"
        assert any(
            "active daemon(s) still use 'custom-rules.json'" in msg
            for msg in announcements
        )

    DownloadManager.reset_instance()


def test_cli_missing_profile_exits_2_suggests_close_match_and_config_list_profiles(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Requirements 5, 6 & AC 5: Missing --profile exits 2 with suggestions and zero phantom files; config --list-profiles lists profiles."""
    import io
    import json
    from unittest.mock import MagicMock, patch

    app_dir = tmp_path / "cli_profile_home"
    app_dir.mkdir(parents=True)
    monkeypatch.setenv("AUTOSORTER_APP_DIR", str(app_dir))

    work_fp = resolve_profile_settings_path("work", app_dir=app_dir)
    work_fp.parent.mkdir(parents=True, exist_ok=True)
    work_fp.write_text("{}", encoding="utf-8")

    def _run_cli(argv: list[str]) -> tuple[int, str, str]:
        stdout_cap = io.StringIO()
        stderr_cap = io.StringIO()
        mock_stdin = MagicMock()
        mock_stdin.isatty.return_value = False
        mock_stdin.encoding = "utf-8"
        code = 0
        with (
            patch("sys.argv", ["smart-autosorter", *argv]),
            patch("sys.stdout", stdout_cap),
            patch("sys.stderr", stderr_cap),
            patch("sys.stdin", mock_stdin),
        ):
            try:
                from app.main import main

                main()
            except SystemExit as exc:
                code = (
                    exc.code
                    if isinstance(exc.code, int)
                    else (0 if exc.code is None else 1)
                )
        return code, stdout_cap.getvalue(), stderr_cap.getvalue()

    # Typo --profile wrk exits 2, suggests 'work', writes zero phantom file
    code_typo, _, err_typo = _run_cli(["--profile", "wrk", "config", "--show"])
    assert code_typo == 2
    assert "wrk" in err_typo
    assert "Did you mean: work" in err_typo
    assert not resolve_profile_settings_path("wrk", app_dir=app_dir).exists()

    # Nonexistent profile exits 2 and writes zero phantom file
    code_missing, _, err_missing = _run_cli(
        ["--profile", "nonexistent", "config", "--show"]
    )
    assert code_missing == 2
    assert "nonexistent" in err_missing
    assert not resolve_profile_settings_path("nonexistent", app_dir=app_dir).exists()

    # Explicit --create-profile allows creating a new profile
    code_create, _, err_create = _run_cli(
        ["--profile", "sandbox", "--create-profile", "config", "--show"]
    )
    assert code_create == 0, err_create
    assert resolve_profile_settings_path("sandbox", app_dir=app_dir).is_file()

    # Backward compatibility: explicit --settings-file still creates a new file
    custom_new = tmp_path / "explicit_new.json"
    code_sf, _, err_sf = _run_cli(
        ["--settings-file", str(custom_new), "config", "--show"]
    )
    assert code_sf == 0, err_sf
    assert custom_new.is_file()

    # config --list-profiles in text and --json modes
    code_list, out_list, _ = _run_cli(["config", "--list-profiles"])
    assert code_list == 0
    assert "work" in out_list
    assert "sandbox" in out_list

    code_json, out_json, _ = _run_cli(["config", "--list-profiles", "--json"])
    assert code_json == 0
    payload = json.loads(out_json)
    assert payload["active_profile"] == "Default"
    assert payload["profiles"] == ["sandbox", "work"]


@pytest.mark.anyio
async def test_active_rule_manager_folder_scope_preview_passes_scoped_workspace(
    tmp_path: Path,
) -> None:
    """Requirement 7 & AC 6: RuleEditModal scans the selected folder scope instead of app.base_dir."""
    from app.ui.modals.rules import RuleEditModal

    folder_a = tmp_path / "FolderA"
    folder_b = tmp_path / "FolderB"
    folder_a.mkdir()
    folder_b.mkdir()
    (folder_a / "alpha_invoice.pdf").write_text("alpha", encoding="utf-8")
    (folder_b / "beta_receipt.pdf").write_text("beta", encoding="utf-8")

    settings = AppSettings()
    settings._settings_model.AI_CONSENT_GRANTED = True
    settings.for_folder(str(folder_a)).KEYWORD_RULES = {"alpha": "Alpha/Docs"}
    settings.for_folder(str(folder_b)).KEYWORD_RULES = {"beta": "Beta/Receipts"}
    settings.flush()

    app = AutoSorterTUI(settings=settings, base_dir=str(folder_a), skip_wizard=True)
    async with app.run_test(size=(120, 36)) as pilot:
        await pilot.pause()
        modal = ActiveRuleManagerModal(app.get_active_settings())
        app.push_screen(modal)
        await pilot.pause()
        await pilot.pause()

        # Switch Target Scope to FolderB
        key_b = normalize_folder_scope_key(str(folder_b))
        scope_sel = modal.query_one("#select-rule-scope", Select)
        scope_sel.value = key_b
        await pilot.pause()
        await pilot.pause()

        # Open Add Rule -> RuleEditModal should target FolderB, not FolderA
        modal.action_add_rule()
        await pilot.pause()
        await pilot.pause()
        assert isinstance(app.screen, RuleEditModal)
        assert os.path.normcase(str(app.screen.base_dir)) == os.path.normcase(key_b)
        assert app.screen.source_dirs == [key_b]
        await pilot.press("escape")
        await pilot.pause()

        # Open Edit Rule -> RuleEditModal should also target FolderB
        assert isinstance(app.screen, ActiveRuleManagerModal)
        modal.action_edit_rule()
        await pilot.pause()
        await pilot.pause()
        assert isinstance(app.screen, RuleEditModal)
        assert os.path.normcase(str(app.screen.base_dir)) == os.path.normcase(key_b)
        assert app.screen.source_dirs == [key_b]
