"""Tests for SettingsModal sync on ModelManagerModal close and unsaved dismissal guard."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from textual.widgets import Button, Input, Label, Select, Static, Switch
from textual.widgets._select import SelectOverlay

from smart_autosorter.config import AppSettings
from smart_autosorter.ui.modals.models import ModelManagerModal
from smart_autosorter.ui.modals.settings import (
    _GEN_STRATEGY_READY_LABEL,
    _GEN_STRATEGY_UNAVAILABLE_LABEL,
    _SETTING_KEY_TO_WIDGET_ID,
    ConsentRevocationModal,
    SettingsModal,
    UnsavedSettingsModal,
)
from smart_autosorter.ui.tui import AutoSorterTUI

pytestmark = [
    pytest.mark.usefixtures("isolated_app_dir"),
    pytest.mark.xdist_group(name="tui_settings"),
]


async def _wait_for_screen(app: AutoSorterTUI, pilot: Any, screen_type: type) -> Any:
    for _ in range(15):
        await pilot.pause()
        if isinstance(app.screen, screen_type) and app.screen.is_mounted:
            await pilot.pause()
            return app.screen
    raise AssertionError(
        f"{screen_type.__name__} did not mount in time (active: {type(app.screen).__name__})"
    )


def _mock_gen_state(ready: bool) -> dict[str, Any]:
    if ready:
        return {
            "ready": True,
            "status": "READY",
            "gguf_file": "/models/qwen2.5-3b.gguf",
            "model_path": "/models/qwen2.5-3b.gguf",
            "detail": "",
        }
    return {
        "ready": False,
        "status": "NOT_CONFIGURED",
        "gguf_file": "",
        "model_path": "",
        "detail": "",
    }


def _mock_onnx_state(verified: bool = True, runtime: bool = True) -> dict[str, Any]:
    state = "READY" if (verified and runtime) else "MISSING"
    return {
        "verified": verified,
        "onnxruntime_available": runtime,
        "status": state,
        "state": state,
        "badge": "AI: Ready" if state == "READY" else "AI: Offline",
        "reason": "",
    }


def test_enable_consent_in_model_manager_syncs_and_saves_without_purge(
    tmp_path: Path,
) -> None:
    """Granting AI consent in ModelManagerModal syncs SettingsModal and avoids silent purge on Save."""

    async def _run() -> None:
        cfg_path = tmp_path / "settings.json"
        settings = AppSettings(filepath=str(cfg_path))
        settings.AI_CONSENT_GRANTED = False
        settings.AI_ASSISTED_NAMING = False
        settings.MAX_FOLDERS = 12

        app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path), skip_wizard=True)
        with (
            patch(
                "smart_autosorter.core.downloader.get_ai_runtime_state",
                return_value=_mock_onnx_state(True, True),
            ),
            patch(
                "smart_autosorter.core.downloader.inspect_generative_runtime_state",
                return_value=_mock_gen_state(False),
            ),
            patch.object(
                SettingsModal,
                "_execute_scrub_and_purge",
                autospec=True,
            ) as mock_purge,
        ):
            async with app.run_test(size=(100, 38)) as pilot:
                app.action_open_settings()
                modal = await _wait_for_screen(app, pilot, SettingsModal)

                assert modal.query_one("#switch-ai-consent", Switch).value is False
                assert (
                    modal.query_one("#switch-ai-assisted-naming", Switch).disabled
                    is True
                )
                assert (
                    modal.query_one("#lbl-model-manager-sync", Label).display is False
                )

                # Open ModelManagerModal, enable AI consent, and save
                modal.query_one("#btn-model-mgr", Button).press()
                mm_modal = await _wait_for_screen(app, pilot, ModelManagerModal)
                mm_modal.query_one("#switch-ai-consent", Switch).value = True
                await pilot.pause(0.05)
                mm_modal.action_save_all_settings()
                await pilot.pause(0.1)
                assert settings.AI_CONSENT_GRANTED is True

                # Close ModelManagerModal and return to SettingsModal
                mm_modal.action_close()
                modal = await _wait_for_screen(app, pilot, SettingsModal)

                assert modal.query_one("#switch-ai-consent", Switch).value is True
                assert (
                    modal.query_one("#switch-ai-assisted-naming", Switch).disabled
                    is False
                )
                sync_lbl = modal.query_one("#lbl-model-manager-sync", Label)
                assert sync_lbl.display is True
                assert "Synced from Model Manager" in str(sync_lbl.render())

                # Edit an unrelated setting and save
                modal.query_one("#input-max-folders", Input).value = "18"
                await pilot.pause()
                modal.query_one("#btn-save", Button).press()
                for _ in range(10):
                    await pilot.pause()
                    if not isinstance(app.screen, SettingsModal):
                        break

                assert not isinstance(app.screen, SettingsModal)
                assert settings.AI_CONSENT_GRANTED is True
                assert settings.MAX_FOLDERS == 18
                mock_purge.assert_not_called()

    asyncio.run(_run())


def test_revoke_consent_in_model_manager_syncs_without_duplicate_modal_or_reversal(
    tmp_path: Path,
) -> None:
    """Revoking AI consent in ModelManagerModal syncs SettingsModal off without duplicate confirmation or reversal on Save."""

    async def _run() -> None:
        cfg_path = tmp_path / "settings.json"
        settings = AppSettings(filepath=str(cfg_path))
        settings.AI_CONSENT_GRANTED = True
        settings.AI_ASSISTED_NAMING = True
        settings.MAX_FOLDERS = 12

        app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path), skip_wizard=True)
        with (
            patch(
                "smart_autosorter.core.downloader.get_ai_runtime_state",
                return_value=_mock_onnx_state(True, True),
            ),
            patch(
                "smart_autosorter.core.downloader.inspect_generative_runtime_state",
                return_value=_mock_gen_state(False),
            ),
            patch(
                "smart_autosorter.ui.modals.consent_coordinator.revoke_ai_consent",
                side_effect=lambda _screen, s, persist_settings=None, on_purge_done=None: (
                    setattr(s, "AI_CONSENT_GRANTED", False),
                    setattr(s, "AI_ASSISTED_NAMING", False),
                    persist_settings() if callable(persist_settings) else None,
                    on_purge_done(True, None) if callable(on_purge_done) else None,
                ),
            ),
        ):
            async with app.run_test(size=(100, 38)) as pilot:
                app.action_open_settings()
                modal = await _wait_for_screen(app, pilot, SettingsModal)

                assert modal.query_one("#switch-ai-consent", Switch).value is True
                assert (
                    modal.query_one("#switch-ai-assisted-naming", Switch).value is True
                )

                # Open ModelManagerModal and revoke AI consent
                modal.query_one("#btn-model-mgr", Button).press()
                mm_modal = await _wait_for_screen(app, pilot, ModelManagerModal)
                mm_modal.query_one("#switch-ai-consent", Switch).value = False
                confirm_modal = await _wait_for_screen(
                    app, pilot, ConsentRevocationModal
                )
                confirm_modal.action_confirm()
                mm_modal = await _wait_for_screen(app, pilot, ModelManagerModal)
                mm_modal.action_save_all_settings()
                await pilot.pause(0.1)

                assert settings.AI_CONSENT_GRANTED is False
                assert settings.AI_ASSISTED_NAMING is False

                # Close ModelManagerModal: SettingsModal must sync without opening a second ConsentRevocationModal
                mm_modal.action_close()
                modal = await _wait_for_screen(app, pilot, SettingsModal)
                await pilot.pause(0.1)

                assert isinstance(app.screen, SettingsModal)
                assert not isinstance(app.screen, ConsentRevocationModal)
                assert modal.query_one("#switch-ai-consent", Switch).value is False
                sw_assisted = modal.query_one("#switch-ai-assisted-naming", Switch)
                assert sw_assisted.value is False
                assert sw_assisted.disabled is True
                assert modal._staged_consent_revocation is False

                # Save an unrelated change: consent must remain False
                modal.query_one("#input-max-folders", Input).value = "20"
                await pilot.pause()
                modal.query_one("#btn-save", Button).press()
                for _ in range(10):
                    await pilot.pause()
                    if not isinstance(app.screen, SettingsModal):
                        break

                assert not isinstance(app.screen, SettingsModal)
                assert settings.AI_CONSENT_GRANTED is False
                assert settings.AI_ASSISTED_NAMING is False
                assert settings.MAX_FOLDERS == 20

    asyncio.run(_run())


def test_gguf_readiness_change_refreshes_strategy_label_and_preserves_selection(
    tmp_path: Path,
) -> None:
    """Becoming GGUF-ready via ModelManagerModal updates #select-strategy label, enables option, and preserves selection."""

    async def _run() -> None:
        cfg_path = tmp_path / "settings.json"
        settings = AppSettings(filepath=str(cfg_path))
        settings.AI_CONSENT_GRANTED = True
        settings.SORTING_STRATEGY = "default"
        gen_state_holder = {"ready": False}

        app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path), skip_wizard=True)
        with (
            patch(
                "smart_autosorter.core.downloader.get_ai_runtime_state",
                return_value=_mock_onnx_state(True, True),
            ),
            patch(
                "smart_autosorter.core.downloader.inspect_generative_runtime_state",
                side_effect=lambda **_kw: _mock_gen_state(gen_state_holder["ready"]),
            ),
        ):
            async with app.run_test(size=(100, 38)) as pilot:
                app.action_open_settings()
                modal = await _wait_for_screen(app, pilot, SettingsModal)

                sel = modal.query_one("#select-strategy", Select)
                gen_prompt_before = next(
                    str(prompt) for prompt, val in sel._options if val == "generative"
                )
                assert gen_prompt_before == _GEN_STRATEGY_UNAVAILABLE_LABEL
                assert sel.value == "default"

                # Simulate ModelManagerModal configuring valid GGUF weights
                gen_state_holder["ready"] = True
                modal._sync_from_model_manager(
                    {"changed": True, "fields": ["GENERATIVE_MODEL_PATH"]}
                )
                await pilot.pause()

                gen_prompt_after = next(
                    str(prompt) for prompt, val in sel._options if val == "generative"
                )
                assert gen_prompt_after == _GEN_STRATEGY_READY_LABEL
                assert sel.value == "default"

                # Verify generative option is now enabled and selectable
                overlay = sel.query_one(SelectOverlay)
                gen_idx = next(
                    idx
                    for idx, (_p, val) in enumerate(sel._options)
                    if val == "generative"
                )
                assert overlay.get_option_at_index(gen_idx).disabled is False
                sel.value = "generative"
                await pilot.pause()
                assert sel.value == "generative"

                # Simulate GGUF becoming unavailable again -> label reverts
                gen_state_holder["ready"] = False
                modal._sync_from_model_manager(
                    {"changed": True, "fields": ["GENERATIVE_MODEL_PATH"]}
                )
                await pilot.pause()
                gen_prompt_reverted = next(
                    str(prompt) for prompt, val in sel._options if val == "generative"
                )
                assert gen_prompt_reverted == _GEN_STRATEGY_UNAVAILABLE_LABEL
                assert sel.value == "generative"
                overlay = sel.query_one(SelectOverlay)
                assert overlay.get_option_at_index(gen_idx).disabled is True

    asyncio.run(_run())


def test_clean_cancel_and_model_manager_only_sync_dismiss_immediately(
    tmp_path: Path,
) -> None:
    """Pressing Esc or Cancel with no form edits dismisses SettingsModal immediately without confirmation."""

    async def _run() -> None:
        cfg_path = tmp_path / "settings.json"
        settings = AppSettings(filepath=str(cfg_path))
        settings.AI_CONSENT_GRANTED = False

        app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path), skip_wizard=True)
        async with app.run_test(size=(100, 38)) as pilot:
            # 1) Clean Esc dismissal
            app.action_open_settings()
            modal = await _wait_for_screen(app, pilot, SettingsModal)
            assert len(modal._baseline_snapshot) >= len(_SETTING_KEY_TO_WIDGET_ID) - 1
            assert modal._has_unsaved_changes() is False

            await pilot.press("escape")
            for _ in range(5):
                await pilot.pause()
                if not isinstance(app.screen, SettingsModal):
                    break
            assert not isinstance(app.screen, SettingsModal)
            assert not isinstance(app.screen, UnsavedSettingsModal)

            # 2) Model Manager sync updates baseline so Cancel still dismisses cleanly
            app.action_open_settings()
            modal = await _wait_for_screen(app, pilot, SettingsModal)
            settings.AI_CONSENT_GRANTED = True
            modal._sync_from_model_manager(
                {"changed": True, "fields": ["AI_CONSENT_GRANTED"]}
            )
            await pilot.pause()
            assert modal._has_unsaved_changes() is False

            modal.query_one("#btn-cancel", Button).press()
            for _ in range(5):
                await pilot.pause()
                if not isinstance(app.screen, SettingsModal):
                    break
            assert not isinstance(app.screen, SettingsModal)
            assert not isinstance(app.screen, UnsavedSettingsModal)

    asyncio.run(_run())


def test_dirty_dismissal_prompts_keep_editing_and_discard_changes(
    tmp_path: Path,
) -> None:
    """Editing any setting and pressing Esc/Cancel opens UnsavedSettingsModal with Keep Editing and Discard Changes."""

    async def _run() -> None:
        cfg_path = tmp_path / "settings.json"
        settings = AppSettings(filepath=str(cfg_path))
        settings.AI_CONSENT_GRANTED = True
        settings.MAX_FOLDERS = 12
        dismissed_results: list[Any] = []

        app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path), skip_wizard=True)
        async with app.run_test(size=(100, 38)) as pilot:
            app.push_screen(
                SettingsModal(settings),
                lambda res: dismissed_results.append(res),
            )
            modal = await _wait_for_screen(app, pilot, SettingsModal)

            # Edit a setting field
            modal.query_one("#input-max-folders", Input).value = "25"
            await pilot.pause()
            assert modal._has_unsaved_changes() is True

            # Pressing Esc opens UnsavedSettingsModal
            await pilot.press("escape")
            confirm = await _wait_for_screen(app, pilot, UnsavedSettingsModal)

            # Choosing Keep Editing returns to SettingsModal with edit intact
            confirm.query_one("#btn-keep-editing", Button).press()
            modal = await _wait_for_screen(app, pilot, SettingsModal)
            assert modal.query_one("#input-max-folders", Input).value == "25"
            assert dismissed_results == []

            # Clicking Cancel opens UnsavedSettingsModal again; Discard Changes dismisses with None
            modal.query_one("#btn-cancel", Button).press()
            confirm = await _wait_for_screen(app, pilot, UnsavedSettingsModal)
            confirm.query_one("#btn-discard-changes", Button).press()
            for _ in range(10):
                await pilot.pause()
                if dismissed_results:
                    break

            assert dismissed_results == [None]
            assert not isinstance(app.screen, SettingsModal)
            assert not isinstance(app.screen, UnsavedSettingsModal)
            assert settings.MAX_FOLDERS == 12

    asyncio.run(_run())


def test_dirty_detection_covers_quarantine_high_switch(tmp_path: Path) -> None:
    """Toggling #switch-quarantine-high (part of AUTO_QUARANTINE_RATINGS) triggers UnsavedSettingsModal."""

    async def _run() -> None:
        cfg_path = tmp_path / "settings.json"
        settings = AppSettings(filepath=str(cfg_path))
        settings.AI_CONSENT_GRANTED = True

        app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path), skip_wizard=True)
        async with app.run_test(size=(100, 38)) as pilot:
            app.action_open_settings()
            modal = await _wait_for_screen(app, pilot, SettingsModal)

            sw_high = modal.query_one("#switch-quarantine-high", Switch)
            sw_high.value = not sw_high.value
            await pilot.pause()
            assert modal._has_unsaved_changes() is True

            await pilot.press("escape")
            confirm = await _wait_for_screen(app, pilot, UnsavedSettingsModal)
            # Pressing Esc on UnsavedSettingsModal acts as Keep Editing
            await pilot.press("escape")
            modal = await _wait_for_screen(app, pilot, SettingsModal)
            assert isinstance(modal, SettingsModal)

    asyncio.run(_run())


def test_ctrl_s_saves_settings_without_triggering_main_scan(tmp_path: Path) -> None:
    """Pressing Ctrl+S inside SettingsModal saves settings and does not trigger main-screen scan."""

    async def _run() -> None:
        cfg_path = tmp_path / "settings.json"
        settings = AppSettings(filepath=str(cfg_path))
        settings.AI_CONSENT_GRANTED = True
        settings.MAX_FOLDERS = 12
        dismissed_results: list[Any] = []

        app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path), skip_wizard=True)
        async with app.run_test(size=(100, 38)) as pilot:
            with patch.object(app, "action_scan_directory") as mock_scan:
                app.push_screen(
                    SettingsModal(settings),
                    lambda res: dismissed_results.append(res),
                )
                modal = await _wait_for_screen(app, pilot, SettingsModal)

                inp = modal.query_one("#input-max-folders", Input)
                inp.focus()
                inp.value = "25"
                await pilot.pause()

                await pilot.press("ctrl+s")
                for _ in range(15):
                    await pilot.pause()
                    if dismissed_results:
                        break

                assert len(dismissed_results) == 1
                assert isinstance(dismissed_results[0], dict)
                assert dismissed_results[0]["MAX_FOLDERS"] == 25
                assert not isinstance(app.screen, SettingsModal)
                mock_scan.assert_not_called()

    asyncio.run(_run())


def test_enter_in_settings_input_saves_settings(tmp_path: Path) -> None:
    """Pressing Enter in a settings Input validates and saves settings."""

    async def _run() -> None:
        cfg_path = tmp_path / "settings.json"
        settings = AppSettings(filepath=str(cfg_path))
        settings.AI_CONSENT_GRANTED = True
        settings.MAX_FOLDERS = 12
        dismissed_results: list[Any] = []

        app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path), skip_wizard=True)
        async with app.run_test(size=(100, 38)) as pilot:
            app.push_screen(
                SettingsModal(settings),
                lambda res: dismissed_results.append(res),
            )
            modal = await _wait_for_screen(app, pilot, SettingsModal)

            inp = modal.query_one("#input-max-folders", Input)
            inp.focus()
            inp.value = "21"
            await pilot.pause()

            await pilot.press("enter")
            for _ in range(15):
                await pilot.pause()
                if dismissed_results:
                    break

            assert len(dismissed_results) == 1
            assert isinstance(dismissed_results[0], dict)
            assert dismissed_results[0]["MAX_FOLDERS"] == 21
            assert not isinstance(app.screen, SettingsModal)

    asyncio.run(_run())


def test_unsaved_settings_save_and_close_commits_changes(tmp_path: Path) -> None:
    """Choosing Save & Close in UnsavedSettingsModal saves edits and closes SettingsModal."""

    async def _run() -> None:
        cfg_path = tmp_path / "settings.json"
        settings = AppSettings(filepath=str(cfg_path))
        settings.AI_CONSENT_GRANTED = True
        settings.MAX_FOLDERS = 12
        dismissed_results: list[Any] = []

        app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path), skip_wizard=True)
        async with app.run_test(size=(100, 38)) as pilot:
            app.push_screen(
                SettingsModal(settings),
                lambda res: dismissed_results.append(res),
            )
            modal = await _wait_for_screen(app, pilot, SettingsModal)

            modal.query_one("#input-max-folders", Input).value = "27"
            await pilot.pause()
            assert modal._has_unsaved_changes() is True

            await pilot.press("escape")
            confirm = await _wait_for_screen(app, pilot, UnsavedSettingsModal)
            confirm.query_one("#btn-save-and-close", Button).press()

            for _ in range(15):
                await pilot.pause()
                if dismissed_results:
                    break

            assert len(dismissed_results) == 1
            assert isinstance(dismissed_results[0], dict)
            assert dismissed_results[0]["MAX_FOLDERS"] == 27
            assert not isinstance(app.screen, SettingsModal)
            assert not isinstance(app.screen, UnsavedSettingsModal)

    asyncio.run(_run())


def test_unsaved_settings_save_and_close_validation_failure_keeps_modal_open(
    tmp_path: Path,
) -> None:
    """Save & Close with an invalid field reports the error and keeps SettingsModal open with edits intact."""

    async def _run() -> None:
        cfg_path = tmp_path / "settings.json"
        settings = AppSettings(filepath=str(cfg_path))
        settings.AI_CONSENT_GRANTED = True
        settings.MAX_FOLDERS = 12
        dismissed_results: list[Any] = []

        app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path), skip_wizard=True)
        async with app.run_test(size=(100, 38)) as pilot:
            app.push_screen(
                SettingsModal(settings),
                lambda res: dismissed_results.append(res),
            )
            modal = await _wait_for_screen(app, pilot, SettingsModal)

            modal.query_one("#input-max-folders", Input).value = "0"
            await pilot.pause()
            assert modal._has_unsaved_changes() is True

            await pilot.press("escape")
            confirm = await _wait_for_screen(app, pilot, UnsavedSettingsModal)
            confirm.query_one("#btn-save-and-close", Button).press()

            modal = await _wait_for_screen(app, pilot, SettingsModal)
            await pilot.pause()

            assert isinstance(app.screen, SettingsModal)
            assert not isinstance(app.screen, UnsavedSettingsModal)
            assert dismissed_results == []
            assert modal.query_one("#input-max-folders", Input).value == "0"
            err_lbl = modal.query_one("#lbl-settings-error", Static)
            assert err_lbl.display is True
            assert str(err_lbl.content).strip() != ""

    asyncio.run(_run())
