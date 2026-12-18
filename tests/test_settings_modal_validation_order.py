"""Tests for SettingsModal pre-purge validation order, dry-run, tab focus, and error clearing."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest
from textual.app import App, ComposeResult
from textual.widgets import Button, Input, Select, Static, Switch, TabbedContent

from app.config import AppSettings
from app.core.db import Database
from app.core.db_worker import DBWorker
from app.ui.modals.settings import (
    ConsentRevocationModal,
    SettingsModal,
    UnsavedSettingsModal,
)
from app.ui.tui import AutoSorterTUI

pytestmark = [
    pytest.mark.xdist_group(name="tui_settings"),
    pytest.mark.usefixtures("isolated_app_dir"),
]


async def _wait_for_screen(app: Any, screen_cls: type[Any], pilot: Any) -> Any:
    for _ in range(30):
        await pilot.pause(0.05)
        if isinstance(app.screen, screen_cls) and app.screen.is_mounted:
            await pilot.pause(0.05)
            return app.screen
    raise AssertionError(f"{screen_cls.__name__} did not mount in time")


POST_CONSENT_INVALID_FIELDS: list[tuple[str, str, str, str]] = [
    # (widget_id, widget_kind, bad_value, expected_tab)
    ("#input-watch-directories", "input", "relative/watch/path", "tab-daemon"),
    ("#input-debounce-delay", "input", "0", "tab-daemon"),
    ("#input-max-debounce-delay", "input", "-1", "tab-daemon"),
    ("#input-debounce-delay", "input", "99", "tab-daemon"),
    ("#input-snapshot-retention-days", "input", "0", "tab-general"),
    ("#input-max-depth", "input", "11", "tab-general"),
    ("#input-max-features", "input", "0", "tab-general"),
    ("#input-coherence-threshold", "input", "1.5", "tab-general"),
    ("#input-model-threads", "input", "33", "tab-ai-privacy"),
    ("#input-ocr-languages", "input", "en,fr!", "tab-extraction"),
    ("#input-visual-timeout", "input", "0", "tab-extraction"),
    ("#input-image-max-dimension", "input", "0", "tab-extraction"),
    ("#input-audio-max-workers", "input", "65", "tab-extraction"),
    ("#input-tabular-max-sheets", "input", "0", "tab-extraction"),
    ("#input-tabular-max-rows", "input", "-5", "tab-extraction"),
    ("#input-tabular-max-characters", "input", "0", "tab-extraction"),
]


@pytest.mark.parametrize(
    ("widget_id", "widget_kind", "bad_value", "expected_tab"),
    POST_CONSENT_INVALID_FIELDS,
)
def test_post_consent_validation_failure_blocks_purge_and_focuses_tab(
    tmp_path: Path,
    widget_id: str,
    widget_kind: str,
    bad_value: str,
    expected_tab: str,
) -> None:
    """Invalid post-consent fields keep purge uncalled, preserve staged revocation, switch tab, and focus control."""

    async def _run() -> None:
        settings = AppSettings(filepath=str(tmp_path / "settings.json"))
        settings.AI_CONSENT_GRANTED = True

        app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path), skip_wizard=True)
        with patch(
            "app.ui.modals.consent_coordinator.execute_scrub_and_purge"
        ) as mock_purge:
            async with app.run_test(size=(100, 38)) as pilot:
                app.action_open_settings()
                modal = await _wait_for_screen(app, SettingsModal, pilot)

                # Start on a different tab from expected_tab when possible
                tabs = modal.query_one("#settings-tabbed-content", TabbedContent)
                tabs.active = "tab-ai-privacy"
                await pilot.pause(0.05)

                # Stage consent revocation via switch + confirmation modal
                modal.query_one("#switch-ai-consent", Switch).value = False
                revoke_modal = await _wait_for_screen(
                    app, ConsentRevocationModal, pilot
                )
                revoke_modal.query_one("#btn-confirm-revoke", Button).press()
                modal = await _wait_for_screen(app, SettingsModal, pilot)
                assert modal._staged_consent_revocation is True

                # Ensure starting tab differs from expected_tab
                other_tab = (
                    "tab-general" if expected_tab != "tab-general" else "tab-ai-privacy"
                )
                tabs.active = other_tab
                await pilot.pause(0.05)

                if widget_kind == "input":
                    modal.query_one(widget_id, Input).value = bad_value
                await pilot.pause(0.05)

                modal.query_one("#btn-save", Button).press()
                await pilot.pause(0.05)

                mock_purge.assert_not_called()
                assert isinstance(app.screen, SettingsModal)
                assert modal._staged_consent_revocation is True
                assert settings.AI_CONSENT_GRANTED is True

                err_lbl = modal.query_one("#lbl-settings-error", Static)
                assert not err_lbl.has_class("hidden")
                assert tabs.active == expected_tab
                assert modal.focused is modal.query_one(widget_id)

    asyncio.run(_run())


@pytest.mark.cross_platform
def test_invalid_move_error_policy_and_vision_engine_block_purge_and_focus(
    tmp_path: Path,
) -> None:
    """Invalid select values for MOVE_ERROR_POLICY and VISION_ENGINE block purge and focus their Select widgets."""
    from tests.conftest import settle_tui

    async def _run() -> None:
        settings = AppSettings(filepath=str(tmp_path / "settings.json"))
        settings.AI_CONSENT_GRANTED = True

        app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path), skip_wizard=True)
        with patch(
            "app.ui.modals.consent_coordinator.execute_scrub_and_purge"
        ) as mock_purge:
            async with app.run_test(size=(100, 38)) as pilot:
                app.action_open_settings()
                modal = await _wait_for_screen(app, SettingsModal, pilot)
                await settle_tui(app, pilot)
                modal.query_one("#switch-ai-consent", Switch).value = False
                revoke_modal = await _wait_for_screen(
                    app, ConsentRevocationModal, pilot
                )
                revoke_modal.query_one("#btn-confirm-revoke", Button).press()
                modal = await _wait_for_screen(app, SettingsModal, pilot)
                await settle_tui(app, pilot)
                assert modal._staged_consent_revocation is True

                tabs = modal.query_one("#settings-tabbed-content", TabbedContent)
                tabs.active = "tab-daemon"
                await settle_tui(app, pilot, delay=0.05)

                with patch.object(
                    modal,
                    "_read_select_setting",
                    side_effect=lambda sel, attr, default: (
                        "invalid_policy"
                        if sel == "#select-move-error-policy"
                        else default
                    ),
                ):
                    modal.action_save()
                    await settle_tui(app, pilot, delay=0.05)

                mock_purge.assert_not_called()
                assert modal._staged_consent_revocation is True
                assert tabs.active == "tab-general"
                assert modal.focused is modal.query_one(
                    "#select-move-error-policy", Select
                )

                tabs.active = "tab-daemon"
                await settle_tui(app, pilot, delay=0.05)

                with patch.object(
                    modal,
                    "_read_select_setting",
                    side_effect=lambda sel, attr, default: (
                        "unknown_engine" if sel == "#select-vision-engine" else default
                    ),
                ):
                    modal.action_save()
                    await settle_tui(app, pilot, delay=0.05)

                mock_purge.assert_not_called()
                assert modal._staged_consent_revocation is True
                assert tabs.active == "tab-extraction"
                assert modal.focused is modal.query_one("#select-vision-engine", Select)

    asyncio.run(_run())


def test_pydantic_dry_run_failure_blocks_purge_and_reports_inline(
    tmp_path: Path,
) -> None:
    """A Pydantic ValidationError during model dry-run blocks purge, preserves staged revocation, and reports inline."""

    async def _run() -> None:
        settings = AppSettings(filepath=str(tmp_path / "settings.json"))
        settings.AI_CONSENT_GRANTED = True

        app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path), skip_wizard=True)
        with patch(
            "app.ui.modals.consent_coordinator.execute_scrub_and_purge"
        ) as mock_purge:
            async with app.run_test(size=(100, 38)) as pilot:
                app.action_open_settings()
                modal = await _wait_for_screen(app, SettingsModal, pilot)

                modal.query_one("#switch-ai-consent", Switch).value = False
                revoke_modal = await _wait_for_screen(
                    app, ConsentRevocationModal, pilot
                )
                revoke_modal.query_one("#btn-confirm-revoke", Button).press()
                modal = await _wait_for_screen(app, SettingsModal, pilot)
                assert modal._staged_consent_revocation is True

                tabs = modal.query_one("#settings-tabbed-content", TabbedContent)
                tabs.active = "tab-daemon"
                await pilot.pause(0.05)

                # Bypass field-level check for MAX_FOLDERS so Pydantic dry-run catches MAX_FOLDERS=999
                orig_parse_int = modal._parse_int_setting

                def _fake_parse_int(
                    selector: str, *args: Any, **kwargs: Any
                ) -> int | None:
                    if selector == "#input-max-folders":
                        return 999
                    return orig_parse_int(selector, *args, **kwargs)

                with patch.object(
                    modal, "_parse_int_setting", side_effect=_fake_parse_int
                ):
                    modal.query_one("#btn-save", Button).press()
                    await pilot.pause(0.05)

                mock_purge.assert_not_called()
                assert isinstance(app.screen, SettingsModal)
                assert modal._staged_consent_revocation is True
                assert settings.AI_CONSENT_GRANTED is True
                assert settings.MAX_FOLDERS == 12

                err_lbl = modal.query_one("#lbl-settings-error", Static)
                assert not err_lbl.has_class("hidden")
                assert "MAX_FOLDERS" in str(err_lbl.render())
                assert tabs.active == "tab-general"
                assert modal.focused is modal.query_one("#input-max-folders", Input)

    asyncio.run(_run())


def test_fix_invalid_field_and_resave_purges_once_and_persists_revocation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Failed save preserves disk artifacts; fixing field clears banner and saving purges once and persists."""
    monkeypatch.setenv("AUTOSORTER_APP_DIR", str(tmp_path))

    async def _run() -> None:
        settings = AppSettings(filepath=str(tmp_path / "settings.json"))
        settings.AI_CONSENT_GRANTED = True

        db_path = tmp_path / "autosorter.db"
        worker = DBWorker()
        try:
            db = Database(db_path, worker)
            db.upsert_document_vectors(str(tmp_path), [("doc_keep.txt", [0.1] * 64)])
            model_dir = tmp_path / "model"
            model_dir.mkdir(parents=True, exist_ok=True)
            model_file = model_dir / "model.onnx"
            model_file.write_bytes(b"weights")

            app = AutoSorterTUI(
                settings=settings, base_dir=str(tmp_path), skip_wizard=True, db=db
            )
            purge_calls = 0
            from app.ui.modals import consent_coordinator

            orig_exec = consent_coordinator.execute_scrub_and_purge

            def _counting_exec(*args: Any, **kwargs: Any) -> bool:
                nonlocal purge_calls
                purge_calls += 1
                return orig_exec(*args, **kwargs)

            with patch.object(
                consent_coordinator,
                "execute_scrub_and_purge",
                side_effect=_counting_exec,
            ):
                async with app.run_test(size=(100, 38)) as pilot:
                    app.action_open_settings()
                    modal = await _wait_for_screen(app, SettingsModal, pilot)

                    tabs = modal.query_one("#settings-tabbed-content", TabbedContent)
                    tabs.active = "tab-ai-privacy"
                    await pilot.pause(0.05)

                    modal.query_one("#switch-ai-consent", Switch).value = False
                    revoke_modal = await _wait_for_screen(
                        app, ConsentRevocationModal, pilot
                    )
                    revoke_modal.query_one("#btn-confirm-revoke", Button).press()
                    modal = await _wait_for_screen(app, SettingsModal, pilot)

                    # Put an invalid value on Watchers tab and try to save
                    watch_inp = modal.query_one("#input-watch-directories", Input)
                    watch_inp.value = "not/an/absolute/path"
                    await pilot.pause(0.05)

                    modal.query_one("#btn-save", Button).press()
                    await pilot.pause(0.1)

                    assert purge_calls == 0
                    assert isinstance(app.screen, SettingsModal)
                    assert modal._staged_consent_revocation is True
                    assert db.get_document_vectors_count() == 1
                    assert model_file.exists()
                    assert tabs.active == "tab-daemon"
                    assert modal.focused is watch_inp
                    err_lbl = modal.query_one("#lbl-settings-error", Static)
                    assert not err_lbl.has_class("hidden")

                    # Fix the invalid field -> error banner clears immediately
                    watch_inp.value = ""
                    await pilot.pause(0.05)
                    assert err_lbl.has_class("hidden")

                    # Save again -> purges once, dismisses, persists AI_CONSENT_GRANTED=False
                    modal.query_one("#btn-save", Button).press()
                    for _ in range(30):
                        if (
                            not isinstance(app.screen, SettingsModal)
                            and not model_file.exists()
                        ):
                            break
                        await pilot.pause(0.1)

                    assert purge_calls == 1
                    assert not isinstance(app.screen, SettingsModal)
                    assert settings.AI_CONSENT_GRANTED is False
                    assert db.get_document_vectors_count() == 0
                    assert not model_file.exists()
        finally:
            worker.stop()

    asyncio.run(_run())


def test_cancel_after_failed_save_preserves_vectors_and_model_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cancelling after a failed save with staged revocation resets flag and leaves disk artifacts intact."""
    monkeypatch.setenv("AUTOSORTER_APP_DIR", str(tmp_path))

    async def _run() -> None:
        settings = AppSettings(filepath=str(tmp_path / "settings.json"))
        settings.AI_CONSENT_GRANTED = True

        db_path = tmp_path / "autosorter.db"
        worker = DBWorker()
        try:
            db = Database(db_path, worker)
            db.upsert_document_vectors(str(tmp_path), [("doc_cancel2.txt", [0.2] * 64)])
            model_dir = tmp_path / "model"
            model_dir.mkdir(parents=True, exist_ok=True)
            model_file = model_dir / "model.onnx"
            model_file.write_bytes(b"weights")

            app = AutoSorterTUI(
                settings=settings, base_dir=str(tmp_path), skip_wizard=True, db=db
            )
            async with app.run_test(size=(100, 38)) as pilot:
                app.action_open_settings()
                modal = await _wait_for_screen(app, SettingsModal, pilot)

                modal.query_one("#switch-ai-consent", Switch).value = False
                revoke_modal = await _wait_for_screen(
                    app, ConsentRevocationModal, pilot
                )
                revoke_modal.query_one("#btn-confirm-revoke", Button).press()
                modal = await _wait_for_screen(app, SettingsModal, pilot)

                modal.query_one("#input-visual-timeout", Input).value = "0"
                await pilot.pause(0.05)

                modal.query_one("#btn-save", Button).press()
                await pilot.pause(0.1)

                assert isinstance(app.screen, SettingsModal)
                assert modal._staged_consent_revocation is True
                assert db.get_document_vectors_count() == 1
                assert model_file.exists()

                modal.query_one("#btn-cancel", Button).press()
                unsaved_modal = await _wait_for_screen(app, UnsavedSettingsModal, pilot)
                unsaved_modal.query_one("#btn-discard-changes", Button).press()
                await pilot.pause(0.1)

                assert not isinstance(app.screen, SettingsModal)
                assert not isinstance(app.screen, UnsavedSettingsModal)
                assert modal._staged_consent_revocation is False
                assert settings.AI_CONSENT_GRANTED is True
                assert db.get_document_vectors_count() == 1
                assert model_file.exists()
        finally:
            worker.stop()

    asyncio.run(_run())


def test_editing_input_select_or_switch_clears_error_and_respects_sync_flags(
    tmp_path: Path,
) -> None:
    """User edits to Input, Select, or Switch hide #lbl-settings-error; programmatic syncs do not."""

    async def _run() -> None:
        settings = AppSettings(filepath=str(tmp_path / "settings.json"))
        app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path), skip_wizard=True)
        async with app.run_test(size=(100, 38)) as pilot:
            app.action_open_settings()
            modal = await _wait_for_screen(app, SettingsModal, pilot)
            err_lbl = modal.query_one("#lbl-settings-error", Static)

            async def _wait_until_hidden() -> None:
                for _ in range(30):
                    await pilot.pause(0.05)
                    if err_lbl.has_class("hidden"):
                        return

            # 1. Input edit clears error
            modal._report_settings_error(
                "Test input error", widget_id="#input-max-folders"
            )
            await pilot.pause(0.05)
            assert not err_lbl.has_class("hidden")

            modal.query_one("#input-max-folders", Input).value = "15"
            await _wait_until_hidden()
            assert err_lbl.has_class("hidden")

            # 2. Select change clears error
            modal._report_settings_error(
                "Test select error", widget_id="#select-conflict-policy"
            )
            await pilot.pause(0.05)
            assert not err_lbl.has_class("hidden")

            modal.query_one("#select-conflict-policy", Select).value = "skip"
            await _wait_until_hidden()
            assert err_lbl.has_class("hidden")

            # 3. Switch toggle clears error
            modal._report_settings_error(
                "Test switch error", widget_id="#switch-ocr-gpu-enabled"
            )
            await pilot.pause(0.05)
            assert not err_lbl.has_class("hidden")

            modal.query_one("#switch-ocr-gpu-enabled", Switch).value = True
            await _wait_until_hidden()
            assert err_lbl.has_class("hidden")

            # 4. Programmatic sync flags do NOT clear error
            modal._report_settings_error("Sync guard error")
            await pilot.pause(0.05)
            assert not err_lbl.has_class("hidden")

            modal._set_ai_assisted_switch_enabled(True, value=True)
            modal._set_programmatic_scan_depth(
                modal.query_one("#input-scan-max-depth", Input), "5"
            )
            await pilot.pause(0.05)
            await pilot.pause()
            assert not err_lbl.has_class("hidden")

    asyncio.run(_run())


def test_standalone_settings_modal_without_autosorter_tui() -> None:
    """SettingsModal works standalone outside AutoSorterTUI with a lightweight settings object."""

    class _StandaloneApp(App[None]):
        def compose(self) -> ComposeResult:
            yield Static("host")

    async def _run() -> None:
        lightweight_settings = SimpleNamespace(
            PROTECTED_PATHS=[],
            IGNORED_DIRS=[],
            IGNORED_EXTENSIONS=[],
            PROTECT_PROJECT_DIRS=True,
            RESPECT_SORTIFYIGNORE=True,
            WATCH_DIRECTORIES=[],
            DEBOUNCE_DELAY=0.6,
            MAX_DEBOUNCE_DELAY=5.0,
            MAX_WORKERS=4,
            MAX_FOLDERS=12,
            MAX_DEPTH=5,
            MAX_FEATURES=3,
            COHERENCE_THRESHOLD=0.5,
            SNAPSHOT_RETENTION_DAYS=30,
            MODEL_THREADS=2,
            VISION_ENGINE="easyocr",
            OCR_LANGUAGES="en",
            OCR_GPU_ENABLED=False,
            VISUAL_TIMEOUT=30,
            IMAGE_MAX_DIMENSION=1000,
            PDF_TEXT_DENSITY_THRESHOLD=50,
            AUDIO_GPU_ENABLED=False,
            AUDIO_MAX_WORKERS=2,
            TABULAR_MAX_SHEETS=10,
            TABULAR_MAX_ROWS=10000,
            TABULAR_MAX_CHARACTERS=50000,
            CONFLICT_POLICY="rename",
            MOVE_ERROR_POLICY="rollback",
            DUPLICATE_ACTION="off",
            DETECT_ORIGINAL_BY="first_seen",
            SORTING_STRATEGY="default",
            AI_ASSISTED_NAMING=False,
            CLINICAL_SMART_RENAMING=False,
            CONTEXTUAL_RENAMING=False,
            RENAME_PATTERN="",
            AI_CONSENT_GRANTED=False,
            SPEAK_ANNOUNCEMENTS=False,
            ENABLE_CHARACTER_KEY_SHORTCUTS=True,
            CLEANUP_EMPTY_FOLDERS=True,
            PRESERVE_HIERARCHY=False,
            SCAN_MAX_DEPTH=0,
            AUTO_QUARANTINE_RATINGS=[],
            QUARANTINE_DIR_NAME="_Compliance_Quarantine",
        )
        results: list[dict[str, Any] | None] = []
        app = _StandaloneApp()
        async with app.run_test(size=(100, 38)) as pilot:
            modal = SettingsModal(lightweight_settings)
            app.push_screen(modal, results.append)
            await _wait_for_screen(app, SettingsModal, pilot)

            # Invalid value on inactive tab switches tab and focuses widget
            modal.query_one("#input-tabular-max-sheets", Input).value = "0"
            await pilot.pause(0.05)
            modal.query_one("#btn-save", Button).press()
            await pilot.pause(0.05)

            tabs = modal.query_one("#settings-tabbed-content", TabbedContent)
            assert tabs.active == "tab-extraction"
            assert modal.focused is modal.query_one("#input-tabular-max-sheets", Input)
            assert results == []

            # Fix and save cleanly
            modal.query_one("#input-tabular-max-sheets", Input).value = "12"
            await pilot.pause(0.05)
            modal.query_one("#btn-save", Button).press()
            await pilot.pause(0.1)

            assert len(results) == 1
            assert results[0] is not None
            assert results[0]["TABULAR_MAX_SHEETS"] == 12

    asyncio.run(_run())
