"""Tests for shared UnsavedChangesModal, RuleEditModal, and DaemonWatchManagerModal guards."""

from pathlib import Path
from typing import Any

import pytest
from textual.widgets import Button, Input, Label, Static

from app.config import AppSettings
from app.ui.modals.daemon import DaemonWatchManagerModal
from app.ui.modals.models import UnsavedModelManagerModal
from app.ui.modals.rules import RuleEditModal
from app.ui.modals.settings import UnsavedSettingsModal
from app.ui.modals.unsaved import UnsavedChangesModal
from app.ui.tui import AutoSorterTUI


async def _wait_for_screen(
    app: AutoSorterTUI,
    pilot: Any,
    screen_cls: type[Any],
    *,
    max_polls: int = 30,
) -> Any:
    """Wait until the active screen is an instance of ``screen_cls``."""
    for _ in range(max_polls):
        await pilot.pause(0.02)
        if isinstance(app.screen, screen_cls):
            return app.screen
    raise AssertionError(
        f"Expected active screen {screen_cls.__name__}, got {type(app.screen).__name__}"
    )


async def _wait_screen_gone(
    app: AutoSorterTUI,
    pilot: Any,
    screen_cls: type[Any] | tuple[type[Any], ...],
    *,
    max_polls: int = 30,
) -> None:
    """Wait until the active screen is no longer an instance of ``screen_cls``."""
    for _ in range(max_polls):
        await pilot.pause(0.02)
        if not isinstance(app.screen, screen_cls):
            await pilot.pause(0.02)
            return
    raise AssertionError(f"Screen {screen_cls!r} remained active")


async def _wait_for_result_count(
    pilot: Any,
    results: list[Any],
    expected: int,
    *,
    max_polls: int = 30,
) -> None:
    """Wait until ``results`` has reached ``expected`` length after modal dismissal."""
    for _ in range(max_polls):
        if len(results) >= expected:
            return
        await pilot.pause(0.02)
    raise AssertionError(f"Expected {expected} modal result(s), got {len(results)}")


async def _wait_daemon_idle(
    pilot: Any,
    modal: DaemonWatchManagerModal,
    *,
    max_polls: int = 40,
) -> None:
    """Wait until DaemonWatchManagerModal finishes background refresh workers."""
    for _ in range(max_polls):
        if not modal.is_attached or not modal.is_mounted:
            return
        busy_banner = modal.query_one("#lbl-daemon-busy", Static)
        workers_running = any(w.is_running for w in modal.workers)
        if (
            not modal.is_busy
            and not workers_running
            and busy_banner.has_class("hidden")
        ):
            break
        await pilot.pause(0.05)
    await pilot.pause()


@pytest.mark.anyio
async def test_unsaved_changes_modal_custom_copy_decisions_and_a11y(
    tmp_path: Path,
) -> None:
    """UnsavedChangesModal supports configurable copy/IDs, decisions, Escape->keep, and passes WCAG 2.1."""
    assert issubclass(UnsavedSettingsModal, UnsavedChangesModal)
    assert issubclass(UnsavedModelManagerModal, UnsavedChangesModal)

    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path), skip_wizard=True)
    decisions: list[str | None] = []

    async with app.run_test(size=(100, 32)) as pilot:
        await pilot.pause()

        def _make_custom() -> UnsavedChangesModal:
            return UnsavedChangesModal(
                title="Custom Unsaved Title",
                info_message="Custom info body.",
                warning_message="Custom warning body.",
                info_widget_id="lbl-custom-info",
                warning_widget_id="lbl-custom-warning",
                announcement_text="Custom announcement.",
            )

        # 1) Custom copy/IDs, WCAG audit, initial focus on Keep Editing, Escape -> "keep"
        app.push_screen(_make_custom(), decisions.append)
        modal = await _wait_for_screen(app, pilot, UnsavedChangesModal)
        assert modal.audit_a11y_compliance()["violations"] == []
        assert modal.focused is modal.query_one("#btn-keep-editing", Button)
        assert (
            str(modal.query_one("#lbl-custom-info", Static).render())
            == "Custom info body."
        )
        assert (
            str(modal.query_one("#lbl-custom-warning", Static).render())
            == "Custom warning body."
        )
        await pilot.press("escape")
        await _wait_screen_gone(app, pilot, UnsavedChangesModal)
        assert decisions[-1] == "keep"

        # 2) Button presses return "keep", "discard", and "save"
        for btn_id, expected in (
            ("#btn-keep-editing", "keep"),
            ("#btn-discard-changes", "discard"),
            ("#btn-save-and-close", "save"),
        ):
            app.push_screen(_make_custom(), decisions.append)
            modal = await _wait_for_screen(app, pilot, UnsavedChangesModal)
            modal.query_one(btn_id, Button).press()
            await _wait_screen_gone(app, pilot, UnsavedChangesModal)
            assert decisions[-1] == expected


@pytest.mark.anyio
async def test_rule_edit_modal_clean_dismissal_skips_confirmation(
    tmp_path: Path,
) -> None:
    """Opening RuleEditModal and pressing Escape or Cancel without edits dismisses with None immediately."""
    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path), skip_wizard=True)
    results: list[Any] = []

    async with app.run_test(size=(100, 34)) as pilot:
        await pilot.pause()

        # Escape when clean
        app.push_screen(
            RuleEditModal(
                pattern="invoice", target_folder="Finance", settings=settings
            ),
            results.append,
        )
        modal = await _wait_for_screen(app, pilot, RuleEditModal)
        assert modal._has_unsaved_changes() is False
        await pilot.press("escape")
        await _wait_screen_gone(app, pilot, RuleEditModal)
        assert not isinstance(app.screen, UnsavedChangesModal)
        assert results == [None]

        # Cancel button when clean
        app.push_screen(
            RuleEditModal(
                pattern="invoice", target_folder="Finance", settings=settings
            ),
            results.append,
        )
        modal = await _wait_for_screen(app, pilot, RuleEditModal)
        modal.query_one("#btn-cancel-edit-rule", Button).press()
        await _wait_screen_gone(app, pilot, RuleEditModal)
        assert not isinstance(app.screen, UnsavedChangesModal)
        assert results == [None, None]


@pytest.mark.anyio
async def test_rule_edit_modal_dirty_guard_keep_discard_and_save(
    tmp_path: Path,
) -> None:
    """Dirty RuleEditModal prompts UnsavedChangesModal for Keep Editing, Discard, and Save & Close."""
    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path), skip_wizard=True)
    results: list[Any] = []

    async with app.run_test(size=(100, 36)) as pilot:
        await pilot.pause()
        app.push_screen(
            RuleEditModal(
                pattern="invoice", target_folder="Finance", settings=settings
            ),
            results.append,
        )
        modal = await _wait_for_screen(app, pilot, RuleEditModal)

        # Edit pattern field -> dirty
        modal.query_one("#input-rule-pattern", Input).value = "receipt"
        await pilot.pause()
        assert modal._has_unsaved_changes() is True

        # Escape opens UnsavedChangesModal; Keep Editing preserves edits
        await pilot.press("escape")
        confirm = await _wait_for_screen(app, pilot, UnsavedChangesModal)
        assert confirm.audit_a11y_compliance()["violations"] == []
        confirm.query_one("#btn-keep-editing", Button).press()
        modal = await _wait_for_screen(app, pilot, RuleEditModal)
        assert modal.query_one("#input-rule-pattern", Input).value == "receipt"
        assert results == []

        # Pressing Escape on UnsavedChangesModal also keeps editing
        modal.query_one("#btn-cancel-edit-rule", Button).press()
        await _wait_for_screen(app, pilot, UnsavedChangesModal)
        await pilot.press("escape")
        modal = await _wait_for_screen(app, pilot, RuleEditModal)
        assert modal.query_one("#input-rule-pattern", Input).value == "receipt"

        # Save & Close with invalid target path keeps RuleEditModal open with validation error
        modal.query_one("#input-rule-target", Input).value = "../EscapeWorkspace"
        await pilot.pause()
        await pilot.press("escape")
        confirm = await _wait_for_screen(app, pilot, UnsavedChangesModal)
        confirm.query_one("#btn-save-and-close", Button).press()
        modal = await _wait_for_screen(app, pilot, RuleEditModal)
        err_text = str(modal.query_one("#lbl-rule-error", Label).render()).lower()
        assert "traversal" in err_text
        assert results == []

        # Save & Close with valid target saves and dismisses with rule payload
        modal.query_one("#input-rule-target", Input).value = "Finance/Receipts"
        await pilot.pause()
        await pilot.press("escape")
        confirm = await _wait_for_screen(app, pilot, UnsavedChangesModal)
        confirm.query_one("#btn-save-and-close", Button).press()
        await _wait_screen_gone(app, pilot, (UnsavedChangesModal, RuleEditModal))
        await _wait_for_result_count(pilot, results, 1)
        assert len(results) == 1
        assert isinstance(results[0], dict)
        assert results[0]["pattern"] == "receipt"
        assert results[0]["target"] == "Finance/Receipts"

        # Discard Changes dismisses with None
        app.push_screen(
            RuleEditModal(
                pattern="invoice", target_folder="Finance", settings=settings
            ),
            results.append,
        )
        modal = await _wait_for_screen(app, pilot, RuleEditModal)
        modal.query_one("#input-rule-pattern", Input).value = "discard-me"
        await pilot.pause()
        await pilot.press("escape")
        confirm = await _wait_for_screen(app, pilot, UnsavedChangesModal)
        confirm.query_one("#btn-discard-changes", Button).press()
        await _wait_screen_gone(app, pilot, (UnsavedChangesModal, RuleEditModal))
        await _wait_for_result_count(pilot, results, 2)
        assert results[-1] is None


@pytest.mark.anyio
async def test_rule_edit_modal_compound_clause_dirty_and_empty_clause_clean(
    tmp_path: Path,
) -> None:
    """Compound clause edits trigger dirty prompt; adding and removing an empty clause does not."""
    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path), skip_wizard=True)
    results: list[Any] = []
    initial_policy = {
        "type": "keyword",
        "expression": "invoice",
        "target_path": "Finance",
        "match_mode": "all",
        "conditions": [
            {"field": "filename", "operator": "contains", "value": "invoice"}
        ],
    }

    async with app.run_test(size=(100, 38)) as pilot:
        await pilot.pause()
        app.push_screen(
            RuleEditModal(policy=initial_policy, settings=settings),
            results.append,
        )
        modal = await _wait_for_screen(app, pilot, RuleEditModal)
        assert modal._has_unsaved_changes() is False

        # Add an empty clause and remove it -> transient clause_row_indices ignored
        modal.add_clause_row()
        await pilot.pause()
        assert modal._has_unsaved_changes() is False
        modal.query_one("#btn-remove-clause", Button).press()
        await pilot.pause()
        assert modal._has_unsaved_changes() is False

        # Edit existing clause value -> dirty
        clause_inp = modal.query_one(".clause-val-input", Input)
        clause_inp.value = "statement"
        await pilot.pause()
        assert modal._has_unsaved_changes() is True

        await pilot.press("escape")
        confirm = await _wait_for_screen(app, pilot, UnsavedChangesModal)
        confirm.query_one("#btn-discard-changes", Button).press()
        await _wait_screen_gone(app, pilot, (UnsavedChangesModal, RuleEditModal))
        await _wait_for_result_count(pilot, results, 1)
        assert results == [None]


@pytest.mark.anyio
async def test_rule_edit_modal_ctrl_s_and_enter_submit_all_inputs(
    tmp_path: Path,
) -> None:
    """Ctrl+S and Enter in all RuleEditModal and clause text inputs trigger action_save."""
    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path), skip_wizard=True)

    async with app.run_test(size=(100, 38)) as pilot:
        await pilot.pause()
        initial_policy = {
            "type": "keyword",
            "expression": "invoice",
            "target_path": "Finance",
            "match_mode": "all",
            "conditions": [
                {"field": "filename", "operator": "contains", "value": "invoice"}
            ],
        }
        modal = RuleEditModal(
            policy=initial_policy, rule_kind="policy", settings=settings
        )
        save_calls: list[str] = []
        modal.action_save = lambda: save_calls.append("save")  # type: ignore[method-assign]
        app.push_screen(modal)
        modal = await _wait_for_screen(app, pilot, RuleEditModal)

        # Ctrl+S triggers action_save
        await pilot.press("ctrl+s")
        await pilot.pause()
        assert len(save_calls) == 1

        # Enter in every rule & clause text input triggers action_save
        selectors = [
            "#input-rule-pattern",
            "#input-rule-target",
            "#input-rule-rename-pattern",
            "#input-policy-priority",
            "#input-policy-action",
            ".clause-val-input",
        ]
        for idx, selector in enumerate(selectors, start=2):
            inp = modal.query_one(selector, Input)
            inp.focus()
            await pilot.pause()
            await pilot.press("enter")
            await pilot.pause()
            assert len(save_calls) == idx, f"Enter in {selector} did not trigger save"


@pytest.mark.anyio
async def test_daemon_modal_clean_dismissal_ignores_prefilled_watch_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """DaemonWatchManagerModal with pre-filled #input-watch-dir dismisses cleanly on Escape/Close."""
    monkeypatch.setenv("AUTOSORTER_APP_DIR", str(tmp_path / "app_state"))
    watch_dir = tmp_path / "watched"
    watch_dir.mkdir()

    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    settings.WATCH_DIRECTORIES = [str(watch_dir)]
    app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path), skip_wizard=True)
    results: list[Any] = []

    async with app.run_test(size=(110, 38)) as pilot:
        await pilot.pause()

        # Escape when clean (even with current_dir pre-filled in #input-watch-dir)
        app.push_screen(
            DaemonWatchManagerModal(settings, current_dir=str(tmp_path)),
            results.append,
        )
        modal = await _wait_for_screen(app, pilot, DaemonWatchManagerModal)
        await _wait_daemon_idle(pilot, modal)
        assert modal.query_one("#input-watch-dir", Input).value == str(tmp_path)
        assert modal._has_unsaved_timing_changes() is False

        await pilot.press("escape")
        await _wait_screen_gone(app, pilot, DaemonWatchManagerModal)
        assert not isinstance(app.screen, UnsavedChangesModal)
        assert len(results) == 1
        assert "watch_directories" in results[0]

        # Close button when clean
        app.push_screen(
            DaemonWatchManagerModal(settings, current_dir=str(tmp_path)),
            results.append,
        )
        modal = await _wait_for_screen(app, pilot, DaemonWatchManagerModal)
        await _wait_daemon_idle(pilot, modal)
        modal.query_one("#btn-close", Button).press()
        await _wait_screen_gone(app, pilot, DaemonWatchManagerModal)
        assert not isinstance(app.screen, UnsavedChangesModal)
        assert len(results) == 2


@pytest.mark.anyio
async def test_daemon_modal_dirty_timing_guard_and_save_validation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Dirty debounce timing edits prompt UnsavedChangesModal; Save & Close persists valid timing and blocks invalid."""
    monkeypatch.setenv("AUTOSORTER_APP_DIR", str(tmp_path / "app_state"))
    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    settings.DEBOUNCE_DELAY = 0.6
    settings.MAX_DEBOUNCE_DELAY = 5.0
    app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path), skip_wizard=True)
    results: list[Any] = []

    async with app.run_test(size=(110, 38)) as pilot:
        await pilot.pause()
        app.push_screen(DaemonWatchManagerModal(settings), results.append)
        modal = await _wait_for_screen(app, pilot, DaemonWatchManagerModal)
        await _wait_daemon_idle(pilot, modal)
        assert modal.audit_a11y_compliance()["violations"] == []

        # Edit debounce delay -> dirty
        modal.query_one("#input-debounce-delay", Input).value = "1.5"
        await pilot.pause()
        assert modal._has_unsaved_timing_changes() is True

        # Escape opens UnsavedChangesModal; Keep Editing keeps edit
        await pilot.press("escape")
        confirm = await _wait_for_screen(app, pilot, UnsavedChangesModal)
        assert confirm.audit_a11y_compliance()["violations"] == []
        confirm.query_one("#btn-keep-editing", Button).press()
        modal = await _wait_for_screen(app, pilot, DaemonWatchManagerModal)
        assert modal.query_one("#input-debounce-delay", Input).value == "1.5"
        assert results == []

        # Save & Close with invalid timing (debounce > max_debounce) keeps modal open
        modal.query_one("#input-debounce-delay", Input).value = "9.0"
        await pilot.pause()
        modal.query_one("#btn-close", Button).press()
        confirm = await _wait_for_screen(app, pilot, UnsavedChangesModal)
        confirm.query_one("#btn-save-and-close", Button).press()
        modal = await _wait_for_screen(app, pilot, DaemonWatchManagerModal)
        err_text = str(modal.query_one("#lbl-daemon-error", Static).render()).lower()
        assert "invalid debounce timing" in err_text
        assert results == []
        assert settings.DEBOUNCE_DELAY == 0.6

        # Save & Close with valid timing persists and closes modal
        modal.query_one("#input-debounce-delay", Input).value = "1.25"
        modal.query_one("#input-max-debounce-delay", Input).value = "6.5"
        await pilot.pause()
        await pilot.press("escape")
        confirm = await _wait_for_screen(app, pilot, UnsavedChangesModal)
        confirm.query_one("#btn-save-and-close", Button).press()
        await _wait_screen_gone(
            app, pilot, (UnsavedChangesModal, DaemonWatchManagerModal)
        )
        await _wait_for_result_count(pilot, results, 1)
        assert len(results) == 1
        assert settings.DEBOUNCE_DELAY == 1.25
        assert settings.MAX_DEBOUNCE_DELAY == 6.5

        # Discard Changes closes without saving
        app.push_screen(DaemonWatchManagerModal(settings), results.append)
        modal = await _wait_for_screen(app, pilot, DaemonWatchManagerModal)
        await _wait_daemon_idle(pilot, modal)
        modal.query_one("#input-debounce-delay", Input).value = "2.5"
        await pilot.pause()
        await pilot.press("escape")
        confirm = await _wait_for_screen(app, pilot, UnsavedChangesModal)
        confirm.query_one("#btn-discard-changes", Button).press()
        await _wait_screen_gone(
            app, pilot, (UnsavedChangesModal, DaemonWatchManagerModal)
        )
        await _wait_for_result_count(pilot, results, 2)
        assert len(results) == 2
        assert settings.DEBOUNCE_DELAY == 1.25


@pytest.mark.anyio
async def test_daemon_modal_enter_and_ctrl_s_shortcuts_refresh_baseline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Enter in #input-watch-dir triggers add_folder; Enter in timing inputs or Ctrl+S saves timing and resets baseline."""
    monkeypatch.setenv("AUTOSORTER_APP_DIR", str(tmp_path / "app_state"))
    folder_to_add = tmp_path / "inbox"
    folder_to_add.mkdir()

    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    settings.DEBOUNCE_DELAY = 0.6
    settings.MAX_DEBOUNCE_DELAY = 5.0
    app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path), skip_wizard=True)

    async with app.run_test(size=(110, 38)) as pilot:
        await pilot.pause()
        app.push_screen(DaemonWatchManagerModal(settings))
        modal = await _wait_for_screen(app, pilot, DaemonWatchManagerModal)
        await _wait_daemon_idle(pilot, modal)

        # 1) Enter in #input-watch-dir triggers action_add_folder
        inp_watch = modal.query_one("#input-watch-dir", Input)
        inp_watch.value = str(folder_to_add)
        inp_watch.focus()
        await pilot.pause()
        await pilot.press("enter")
        await pilot.pause(0.05)
        await _wait_daemon_idle(pilot, modal)
        assert str(folder_to_add) in modal._watch_dirs

        # 2) Enter in #input-debounce-delay saves timing and refreshes clean baseline
        inp_deb = modal.query_one("#input-debounce-delay", Input)
        inp_deb.value = "1.1"
        inp_deb.focus()
        await pilot.pause()
        await pilot.press("enter")
        await pilot.pause()
        assert settings.DEBOUNCE_DELAY == 1.1
        assert modal._has_unsaved_timing_changes() is False

        # 3) Enter in #input-max-debounce-delay saves timing and refreshes clean baseline
        inp_max = modal.query_one("#input-max-debounce-delay", Input)
        inp_max.value = "7.5"
        inp_max.focus()
        await pilot.pause()
        await pilot.press("enter")
        await pilot.pause()
        assert settings.MAX_DEBOUNCE_DELAY == 7.5
        assert modal._has_unsaved_timing_changes() is False

        # 4) Ctrl+S saves timing and refreshes clean baseline so Escape closes immediately
        inp_deb.value = "1.4"
        await pilot.pause()
        assert modal._has_unsaved_timing_changes() is True
        await pilot.press("ctrl+s")
        await pilot.pause()
        assert settings.DEBOUNCE_DELAY == 1.4
        assert modal._has_unsaved_timing_changes() is False

        await pilot.press("escape")
        await _wait_screen_gone(app, pilot, DaemonWatchManagerModal)
        assert not isinstance(app.screen, UnsavedChangesModal)
