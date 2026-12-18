"""Tests for expanded SettingsModal extraction, safety, clustering, and generative AI controls."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest
from textual.widgets import Button, Input, Select, Static, Switch, TabbedContent

from app.config import AppSettings
from app.ui.layout import ModalBox
from app.ui.modals.settings import SettingsModal
from app.ui.tui import AutoSorterTUI

pytestmark = pytest.mark.xdist_group(name="tui_settings")


async def _wait_for_modal(app: AutoSorterTUI, pilot: Any) -> SettingsModal:
    for _ in range(10):
        await pilot.pause()
        if isinstance(app.screen, SettingsModal) and app.screen.is_mounted:
            await pilot.pause()
            return app.screen
    raise AssertionError("SettingsModal did not mount in time")


def test_expanded_controls_present_and_roundtrip_persistence(tmp_path: Path) -> None:
    """All 16 new extraction, clustering, retention, and safety controls render, save, and reload."""

    async def _run() -> None:
        cfg_path = tmp_path / "settings.json"
        settings = AppSettings(filepath=str(cfg_path))
        settings.AI_CONSENT_GRANTED = True

        app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path), skip_wizard=True)
        async with app.run_test(size=(100, 38)) as pilot:
            app.action_open_settings()
            modal = await _wait_for_modal(app, pilot)

            # Verify defaults are rendered across all three tabs
            assert (
                modal.query_one("#select-move-error-policy", Select).value == "rollback"
            )
            assert (
                modal.query_one("#input-snapshot-retention-days", Input).value == "30"
            )
            assert modal.query_one("#input-max-depth", Input).value == "5"
            assert modal.query_one("#input-max-features", Input).value == "3"
            assert modal.query_one("#input-coherence-threshold", Input).value == "0.5"
            assert modal.query_one("#input-model-threads", Input).value == "2"

            assert modal.query_one("#select-vision-engine", Select).value == "easyocr"
            assert modal.query_one("#input-ocr-languages", Input).value == "en"
            assert modal.query_one("#switch-ocr-gpu-enabled", Switch).value is False
            assert modal.query_one("#input-visual-timeout", Input).value == "30"
            assert modal.query_one("#input-image-max-dimension", Input).value == "1000"
            assert modal.query_one("#input-pdf-density-threshold", Input).value == "50"
            assert modal.query_one("#switch-audio-gpu-enabled", Switch).value is False
            assert modal.query_one("#input-audio-max-workers", Input).value == "2"
            assert modal.query_one("#input-tabular-max-sheets", Input).value == "10"
            assert modal.query_one("#input-tabular-max-rows", Input).value == "10000"
            assert (
                modal.query_one("#input-tabular-max-characters", Input).value == "50000"
            )

            # Mutate all 16 newly exposed settings
            modal.query_one(
                "#select-move-error-policy", Select
            ).value = "partial_commit"
            modal.query_one("#input-snapshot-retention-days", Input).value = "60"
            modal.query_one("#input-max-depth", Input).value = "7"
            modal.query_one("#input-max-features", Input).value = "6"
            modal.query_one("#input-coherence-threshold", Input).value = "0.75"
            modal.query_one("#input-model-threads", Input).value = "8"

            vision_select = modal.query_one("#select-vision-engine", Select)
            assert [
                val for _label, val in vision_select._options if val is not Select.NULL
            ] == ["easyocr"]
            vision_select.value = "easyocr"
            modal.query_one("#input-ocr-languages", Input).value = "en,fr,de"
            modal.query_one("#switch-ocr-gpu-enabled", Switch).value = True
            modal.query_one("#input-visual-timeout", Input).value = "45"
            modal.query_one("#input-image-max-dimension", Input).value = "2048"
            modal.query_one("#switch-audio-gpu-enabled", Switch).value = True
            modal.query_one("#input-audio-max-workers", Input).value = "4"
            modal.query_one("#input-tabular-max-sheets", Input).value = "25"
            modal.query_one("#input-tabular-max-rows", Input).value = "25000"
            modal.query_one("#input-tabular-max-characters", Input).value = "120000"
            await pilot.pause()

            modal.query_one("#btn-save", Button).press()
            for _ in range(5):
                await pilot.pause()
                if not isinstance(app.screen, SettingsModal):
                    break

            assert not isinstance(app.screen, SettingsModal)
            assert settings.MOVE_ERROR_POLICY == "partial_commit"
            assert "MOVE_ERROR_POLICY" in settings._settings_model.model_fields_set
            assert settings.SNAPSHOT_RETENTION_DAYS == 60
            assert settings.MAX_DEPTH == 7
            assert settings.MAX_FEATURES == 6
            assert settings.COHERENCE_THRESHOLD == pytest.approx(0.75)
            assert settings.MODEL_THREADS == 8
            assert settings.VISION_ENGINE == "easyocr"
            assert settings.OCR_LANGUAGES == "en,fr,de"
            assert settings.OCR_GPU_ENABLED is True
            assert settings.VISUAL_TIMEOUT == 45
            assert settings.IMAGE_MAX_DIMENSION == 2048
            assert settings.AUDIO_GPU_ENABLED is True
            assert settings.AUDIO_MAX_WORKERS == 4
            assert settings.TABULAR_MAX_SHEETS == 25
            assert settings.TABULAR_MAX_ROWS == 25000
            assert settings.TABULAR_MAX_CHARACTERS == 120000

            # Reload from disk into a fresh AppSettings and reopen SettingsModal
            reloaded = AppSettings(filepath=str(cfg_path))
            app2 = AutoSorterTUI(
                settings=reloaded, base_dir=str(tmp_path), skip_wizard=True
            )
            async with app2.run_test(size=(100, 38)) as pilot2:
                app2.action_open_settings()
                modal2 = await _wait_for_modal(app2, pilot2)
                assert (
                    modal2.query_one("#select-move-error-policy", Select).value
                    == "partial_commit"
                )
                assert (
                    modal2.query_one("#input-snapshot-retention-days", Input).value
                    == "60"
                )
                assert modal2.query_one("#input-max-depth", Input).value == "7"
                assert modal2.query_one("#input-max-features", Input).value == "6"
                assert (
                    modal2.query_one("#input-coherence-threshold", Input).value
                    == "0.75"
                )
                assert modal2.query_one("#input-model-threads", Input).value == "8"
                assert (
                    modal2.query_one("#select-vision-engine", Select).value == "easyocr"
                )
                assert (
                    modal2.query_one("#input-ocr-languages", Input).value == "en,fr,de"
                )
                assert modal2.query_one("#switch-ocr-gpu-enabled", Switch).value is True
                assert modal2.query_one("#input-visual-timeout", Input).value == "45"
                assert (
                    modal2.query_one("#input-image-max-dimension", Input).value
                    == "2048"
                )
                assert (
                    modal2.query_one("#switch-audio-gpu-enabled", Switch).value is True
                )
                assert modal2.query_one("#input-audio-max-workers", Input).value == "4"
                assert (
                    modal2.query_one("#input-tabular-max-sheets", Input).value == "25"
                )
                assert (
                    modal2.query_one("#input-tabular-max-rows", Input).value == "25000"
                )
                assert (
                    modal2.query_one("#input-tabular-max-characters", Input).value
                    == "120000"
                )

    asyncio.run(_run())


def test_move_error_policy_rollback_marks_model_fields_set(tmp_path: Path) -> None:
    """Saving MOVE_ERROR_POLICY='rollback' marks it in _settings_model.model_fields_set."""

    async def _run() -> None:
        settings = AppSettings(filepath=str(tmp_path / "settings.json"))
        settings._settings_model.model_fields_set.discard("MOVE_ERROR_POLICY")
        assert "MOVE_ERROR_POLICY" not in settings._settings_model.model_fields_set

        app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path), skip_wizard=True)
        async with app.run_test(size=(100, 38)) as pilot:
            app.action_open_settings()
            modal = await _wait_for_modal(app, pilot)
            modal.query_one("#select-move-error-policy", Select).value = "rollback"
            await pilot.pause()

            modal.query_one("#btn-save", Button).press()
            for _ in range(5):
                await pilot.pause()
                if not isinstance(app.screen, SettingsModal):
                    break

            assert settings.MOVE_ERROR_POLICY == "rollback"
            assert "MOVE_ERROR_POLICY" in settings._settings_model.model_fields_set

    asyncio.run(_run())


@pytest.mark.parametrize(
    ("widget_id", "bad_value", "expected_substr"),
    [
        ("#input-ocr-languages", "", "OCR_LANGUAGES"),
        ("#input-ocr-languages", "en, ,fr", "empty language"),
        ("#input-ocr-languages", "en,fr!", "Invalid language code"),
        ("#input-visual-timeout", "0", "Visual Timeout"),
        ("#input-visual-timeout", "-5", "Visual Timeout"),
        ("#input-image-max-dimension", "0", "Image Max Dimension"),
        ("#input-audio-max-workers", "0", "Audio Max Workers"),
        ("#input-audio-max-workers", "65", "Audio Max Workers"),
        ("#input-tabular-max-sheets", "0", "Tabular Max Sheets"),
        ("#input-tabular-max-rows", "-1", "Tabular Max Rows"),
        ("#input-tabular-max-characters", "0", "Tabular Max Characters"),
        ("#input-snapshot-retention-days", "0", "Snapshot Retention Days"),
        ("#input-max-depth", "0", "Max Clustering Depth"),
        ("#input-max-depth", "11", "Max Clustering Depth"),
        ("#input-max-features", "0", "Max Folder Name Terms"),
        ("#input-max-features", "11", "Max Folder Name Terms"),
        ("#input-coherence-threshold", "1.5", "Coherence Threshold"),
        ("#input-coherence-threshold", "-0.1", "Coherence Threshold"),
        ("#input-coherence-threshold", "nan", "Coherence Threshold"),
        ("#input-model-threads", "0", "Model Inference Threads"),
        ("#input-model-threads", "33", "Model Inference Threads"),
    ],
)
def test_invalid_inputs_block_save_and_show_inline_error(
    tmp_path: Path, widget_id: str, bad_value: str, expected_substr: str
) -> None:
    """Invalid values keep SettingsModal open and populate #lbl-settings-error."""

    async def _run() -> None:
        settings = AppSettings(filepath=str(tmp_path / "settings.json"))
        app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path), skip_wizard=True)
        async with app.run_test(size=(100, 38)) as pilot:
            app.action_open_settings()
            modal = await _wait_for_modal(app, pilot)
            modal.query_one(widget_id, Input).value = bad_value
            await pilot.pause()

            modal.query_one("#btn-save", Button).press()
            await pilot.pause()

            assert isinstance(app.screen, SettingsModal)
            err_lbl = modal.query_one("#lbl-settings-error", Static)
            assert not err_lbl.has_class("hidden")
            assert expected_substr.lower() in str(err_lbl.render()).lower()

    asyncio.run(_run())


@pytest.mark.cross_platform
def test_generative_ai_messages_reference_model_manager_and_generative_model_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """All five generative AI readiness and error messages use Model Manager and GENERATIVE_MODEL_PATH."""
    monkeypatch.delenv("GENERATIVE_NAMING_PATH", raising=False)
    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    modal = SettingsModal(settings)

    onnx_state = {"verified": False, "onnxruntime_available": False}
    for status in ("MISSING_ML_EXTRA", "INVALID_WEIGHTS", "NOT_CONFIGURED"):
        _onnx, _gguf, guidance = modal._format_ai_readiness_texts(
            onnx_state,
            {"ready": False, "status": status, "detail": "Corrupt GGUF header."},
        )
        assert "Model Manager" in guidance
        assert "GENERATIVE_MODEL_PATH" in guidance
        assert "GENERATIVE_NAMING_PATH" not in guidance
        assert "smart-autosorter[ml]" in guidance

    async def _check_runtime_errors() -> None:
        from tests.conftest import settle_tui

        app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path), skip_wizard=True)
        async with app.run_test(size=(100, 38)) as pilot:
            app.action_open_settings()
            live_modal = await _wait_for_modal(app, pilot)
            await settle_tui(app, pilot)
            live_modal._generative_ready = False

            captured_msgs: list[str] = []
            orig_announce = live_modal.announce

            def _capture_announce(msg: str, *args: Any, **kwargs: Any) -> None:
                captured_msgs.append(msg)
                orig_announce(msg, *args, **kwargs)

            monkeypatch.setattr(live_modal, "announce", _capture_announce)

            # 4th message: selecting 'generative' while unavailable
            sel = live_modal.query_one("#select-strategy", Select)
            sel.value = "generative"
            await settle_tui(app, pilot)
            assert any(
                "Model Manager" in m
                and "GENERATIVE_MODEL_PATH" in m
                and "GENERATIVE_NAMING_PATH" not in m
                for m in captured_msgs
            )

            # 5th message: forcing save with 'generative' while unavailable
            live_modal._syncing_strategy_select = True
            sel.value = "generative"
            await settle_tui(app, pilot)
            live_modal._syncing_strategy_select = False
            live_modal.action_save()
            await settle_tui(app, pilot)
            err_text = str(live_modal.query_one("#lbl-settings-error", Static).render())
            assert "Model Manager" in err_text
            assert "GENERATIVE_MODEL_PATH" in err_text
            assert "GENERATIVE_NAMING_PATH" not in err_text

    asyncio.run(_check_runtime_errors())


def test_on_saved_atomic_rollback_restores_new_fields_and_fields_set(
    tmp_path: Path,
) -> None:
    """ValidationError during AutoSorterTUI.on_saved rolls back new fields and model_fields_set."""

    async def _run() -> None:
        settings = AppSettings(filepath=str(tmp_path / "settings.json"))
        settings._settings_model.model_fields_set.discard("MOVE_ERROR_POLICY")
        app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path), skip_wizard=True)
        async with app.run_test(size=(100, 38)) as pilot:
            app.action_open_settings()
            modal = await _wait_for_modal(app, pilot)

            # Dismiss directly with a payload containing valid new fields + an invalid MODEL_THREADS
            bad_payload = {
                "MOVE_ERROR_POLICY": "partial_commit",
                "OCR_LANGUAGES": "en,fr",
                "VISUAL_TIMEOUT": 45,
                "MODEL_THREADS": 999,
            }
            modal.dismiss(bad_payload)
            await pilot.pause()

            assert settings.MOVE_ERROR_POLICY == "rollback"
            assert settings.OCR_LANGUAGES == "en"
            assert settings.VISUAL_TIMEOUT == 30
            assert settings.MODEL_THREADS == 2
            assert "MOVE_ERROR_POLICY" not in settings._settings_model.model_fields_set

    asyncio.run(_run())


@pytest.mark.parametrize("size", [(100, 35), (80, 24), (58, 24)])
def test_extraction_tab_responsive_layout(
    tmp_path: Path, size: tuple[int, int]
) -> None:
    """Extraction & OCR tab fits within ModalBox with ModalBox.max_scroll_y == 0 across viewports."""

    async def _run() -> None:
        settings = AppSettings(filepath=str(tmp_path / "settings.json"))
        app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path), skip_wizard=True)
        async with app.run_test(size=size) as pilot:
            app.action_open_settings()
            modal = await _wait_for_modal(app, pilot)
            tabs = modal.query_one("#settings-tabbed-content", TabbedContent)
            tabs.active = "tab-extraction"
            await pilot.pause()
            await pilot.pause()

            box = modal.query_one(".modal-box", ModalBox)
            assert box.max_scroll_y == 0
            assert box.region.height <= size[1]
            assert box.region.width <= size[0]

    asyncio.run(_run())


def test_settings_modal_missing_widget_fallbacks(tmp_path: Path) -> None:
    """Private read and parse helpers fall back to self.settings when widgets are absent."""
    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    settings.OCR_GPU_ENABLED = True
    settings.MOVE_ERROR_POLICY = "partial_commit"
    settings.OCR_LANGUAGES = "en,fr"
    settings.MAX_WORKERS = 16
    settings.MAX_FOLDERS = 25
    settings.PDF_TEXT_DENSITY_THRESHOLD = 0
    settings.COHERENCE_THRESHOLD = 0.75
    settings.DEBOUNCE_DELAY = 1.25

    # Unmounted SettingsModal raises NoMatches on query_one, exercising all fallback paths
    modal = SettingsModal(settings)

    assert (
        modal._read_switch_value(
            "#switch-ocr-gpu-enabled", "OCR_GPU_ENABLED", default=False
        )
        is True
    )
    assert modal._read_switch_value("#switch-missing", default=True) is True
    assert (
        modal._read_select_setting(
            "#select-move-error-policy", "MOVE_ERROR_POLICY", "rollback"
        )
        == "partial_commit"
    )
    assert (
        modal._read_input_text("#input-ocr-languages", "OCR_LANGUAGES", default="en")
        == "en,fr"
    )
    assert (
        modal._read_input_text("#input-missing", default="fallback_val")
        == "fallback_val"
    )
    assert (
        modal._parse_int_setting(
            "#input-concurrency",
            "MAX_WORKERS",
            default=4,
            min_value=1,
            max_value=64,
            error_message="Worker concurrency must be between 1 and 64.",
        )
        == 16
    )
    assert (
        modal._parse_int_setting(
            "#input-max-folders",
            "MAX_FOLDERS",
            default=12,
            min_value=1,
            max_value=50,
            error_message="Max folders must be between 1 and 50.",
        )
        == 25
    )
    assert (
        modal._parse_int_setting(
            "#input-pdf-density-threshold",
            "PDF_TEXT_DENSITY_THRESHOLD",
            default=50,
            min_value=0,
            error_message="PDF text density threshold must be non-negative.",
        )
        == 0
    )
    assert modal._parse_float_setting(
        "#input-coherence-threshold",
        "COHERENCE_THRESHOLD",
        default=0.5,
        min_value=0.0,
        max_value=1.0,
        error_message="Coherence Threshold must be a number between 0.0 and 1.0.",
    ) == pytest.approx(0.75)
    assert modal._parse_float_setting(
        "#input-debounce-delay",
        "DEBOUNCE_DELAY",
        default=0.6,
        min_value=0.0,
        exclusive_min=True,
        error_message="Invalid daemon debounce timing: Debounce delays must be greater than 0.",
    ) == pytest.approx(1.25)


@pytest.mark.parametrize(
    ("widget_id", "bad_value", "expected_substr"),
    [
        ("#input-concurrency", "0", "Worker concurrency"),
        ("#input-concurrency", "65", "Worker concurrency"),
        ("#input-max-folders", "0", "Max folders"),
        ("#input-max-folders", "51", "Max folders"),
        ("#input-pdf-density-threshold", "-1", "PDF text density threshold"),
        ("#input-debounce-delay", "nan", "Invalid daemon debounce timing"),
        ("#input-max-debounce-delay", "inf", "Invalid daemon debounce timing"),
    ],
)
def test_numeric_helper_invalid_boundaries_block_save(
    tmp_path: Path, widget_id: str, bad_value: str, expected_substr: str
) -> None:
    """Out-of-range MAX_WORKERS, MAX_FOLDERS, PDF_TEXT_DENSITY_THRESHOLD, and non-finite debounce block save."""

    async def _run() -> None:
        settings = AppSettings(filepath=str(tmp_path / "settings.json"))
        app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path), skip_wizard=True)
        async with app.run_test(size=(100, 38)) as pilot:
            app.action_open_settings()
            modal = await _wait_for_modal(app, pilot)
            modal.query_one(widget_id, Input).value = bad_value
            await pilot.pause()

            modal.query_one("#btn-save", Button).press()
            await pilot.pause()

            assert isinstance(app.screen, SettingsModal)
            err_lbl = modal.query_one("#lbl-settings-error", Static)
            assert not err_lbl.has_class("hidden")
            assert expected_substr.lower() in str(err_lbl.render()).lower()

    asyncio.run(_run())


@pytest.mark.parametrize(
    ("workers", "folders", "density"),
    [
        (1, 1, 0),
        (64, 50, 500),
    ],
)
def test_numeric_helper_valid_boundaries_save(
    tmp_path: Path, workers: int, folders: int, density: int
) -> None:
    """Lower and upper boundary values for MAX_WORKERS, MAX_FOLDERS, and PDF_TEXT_DENSITY_THRESHOLD save."""

    async def _run() -> None:
        settings = AppSettings(filepath=str(tmp_path / "settings.json"))
        app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path), skip_wizard=True)
        async with app.run_test(size=(100, 38)) as pilot:
            app.action_open_settings()
            modal = await _wait_for_modal(app, pilot)
            modal.query_one("#input-concurrency", Input).value = str(workers)
            modal.query_one("#input-max-folders", Input).value = str(folders)
            modal.query_one("#input-pdf-density-threshold", Input).value = str(density)
            await pilot.pause()

            modal.query_one("#btn-save", Button).press()
            for _ in range(5):
                await pilot.pause()
                if not isinstance(app.screen, SettingsModal):
                    break

            assert not isinstance(app.screen, SettingsModal)
            assert settings.MAX_WORKERS == workers
            assert settings.MAX_FOLDERS == folders
            assert settings.PDF_TEXT_DENSITY_THRESHOLD == density

    asyncio.run(_run())
