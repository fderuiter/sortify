"""Unit and integration tests for AI Consent Toggle Switch with Memory Unload."""

from unittest.mock import MagicMock

import pytest

from smart_autosorter.config import AppSettings
from smart_autosorter.core.file_renamer import FileRenamerEngine
from smart_autosorter.core.shared_registry import SharedModelRegistry
from smart_autosorter.ui.tui import AutoSorterTUI, SettingsModal, Switch

pytestmark = pytest.mark.usefixtures("isolated_app_dir")


@pytest.mark.anyio
async def test_settings_modal_has_ai_consent_toggle(tmp_path):
    """Verify Users can view their current AI consent status via a toggle switch in SettingsModal."""
    settings_file = str(tmp_path / "settings.json")
    settings = AppSettings(filepath=settings_file)
    settings.AI_CONSENT_GRANTED = True

    app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path), skip_wizard=True)
    async with app.run_test() as pilot:
        app.action_open_settings()
        await pilot.pause(0.1)

        modal = app.screen
        assert isinstance(modal, SettingsModal)

        sw = modal.query_one("#switch-ai-consent", Switch)
        assert sw.value is True


@pytest.mark.anyio
async def test_revoking_consent_unloads_in_memory_models_immediately(tmp_path):
    """Verify toggling AI consent switch off unloads all loaded AI models from RAM/VRAM immediately."""
    settings_file = str(tmp_path / "settings.json")
    settings = AppSettings(filepath=settings_file)
    settings.AI_CONSENT_GRANTED = True

    registry = SharedModelRegistry.get_instance()
    # Pre-populate active mock model instances in SharedModelRegistry
    mock_onnx = MagicMock()
    mock_ocr = MagicMock()
    registry._models["onnx_/fake/path.onnx"] = mock_onnx
    registry._models["easyocr"] = mock_ocr
    registry._models["easyocr_info"] = (["en"], False)

    assert registry.is_model_loaded("onnx") is True
    assert registry.is_model_loaded("easyocr") is True

    app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path), skip_wizard=True)
    async with app.run_test() as pilot:
        # Open settings and revoke AI consent
        app.action_open_settings()
        await pilot.pause(0.1)

        modal = app.screen
        assert isinstance(modal, SettingsModal)

        sw = modal.query_one("#switch-ai-consent", Switch)
        assert sw.value is True
        sw.value = False

        modal.action_save()
        await pilot.pause(0.2)

        # Verify settings state updated
        assert app.settings.AI_CONSENT_GRANTED is False

        # Verify in-memory models were immediately unloaded
        assert registry.is_model_loaded("onnx") is False
        assert registry.is_model_loaded("easyocr") is False
        assert len(registry._models) == 0


def test_consent_state_persists_across_restarts(tmp_path):
    """Verify toggling consent switch persists the new consent state across application restarts."""
    settings_file = str(tmp_path / "settings.json")
    settings = AppSettings(filepath=settings_file)

    # Enable and persist
    settings.AI_CONSENT_GRANTED = True
    if hasattr(settings, "_save"):
        settings._save()

    reloaded_settings = AppSettings(filepath=settings_file)
    assert reloaded_settings.AI_CONSENT_GRANTED is True

    # Revoke and persist
    reloaded_settings.AI_CONSENT_GRANTED = False
    if hasattr(reloaded_settings, "_save"):
        reloaded_settings._save()

    reloaded_settings_2 = AppSettings(filepath=settings_file)
    assert reloaded_settings_2.AI_CONSENT_GRANTED is False


def test_disabling_consent_prevents_ai_predictions_in_renamer(tmp_path):
    """Verify disabling consent prevents file renamer tasks from executing AI predictions."""
    settings_file = str(tmp_path / "settings.json")
    settings = AppSettings(filepath=settings_file)
    settings.CONTEXTUAL_RENAMING = True
    settings.AI_CONSENT_GRANTED = False
    settings.AI_ASSISTED_NAMING = True

    mock_embedding_mgr = MagicMock()
    mock_embedding_mgr.is_mock = False
    mock_embedding_mgr.is_reconstruction_active.return_value = False

    renamer = FileRenamerEngine(
        runtime_settings=settings, embedding_manager=mock_embedding_mgr
    )

    doc_text = "Detailed quarterly financial budget report analysis summary document."
    filename = "doc_001.docx"
    plan = {"Reports": {filename: None}}

    # Process sorting plan with consent = False
    updated = renamer.process_sorting_plan(
        plan,
        {filename: doc_text},
        base_dir=str(tmp_path),
        stop_words={"report", "docx", "document"},
    )
    result_name = updated["Reports"][filename]["target_filename"]

    # Embedding manager shouldn't receive batch prediction requests
    mock_embedding_mgr.get_vectors_batch.assert_not_called()
    assert result_name is not None
    assert isinstance(result_name, str)


def test_disabling_consent_leaves_cached_model_files_on_disk_untouched(tmp_path):
    """Verify disabling consent leaves cached model files on disk untouched while stopping in-memory execution."""
    settings_file = str(tmp_path / "settings.json")
    settings = AppSettings(filepath=settings_file)
    settings.AI_CONSENT_GRANTED = True

    # Setup dummy model cache file on disk
    model_dir = tmp_path / "model_cache"
    model_dir.mkdir()
    weight_file = model_dir / "pytorch_model.bin"
    weight_file.write_bytes(b"dummy binary weights content")

    registry = SharedModelRegistry.get_instance()
    registry._models["onnx_cached_model"] = MagicMock()
    assert registry.is_model_loaded("onnx") is True

    # Revoke consent
    settings.AI_CONSENT_GRANTED = False

    # In-memory models should be unloaded
    assert registry.is_model_loaded("onnx") is False
    assert len(registry._models) == 0

    # Model file on disk must remain untouched
    assert weight_file.exists()
    assert weight_file.read_bytes() == b"dummy binary weights content"


@pytest.mark.anyio
async def test_changing_consent_state_updates_status_bar_badge_and_announcements(
    tmp_path,
):
    """Verify changing consent state immediately updates header warning labels and status notifications."""
    settings_file = str(tmp_path / "settings.json")
    settings = AppSettings(filepath=settings_file)
    settings.AI_CONSENT_GRANTED = False

    app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path), skip_wizard=True)
    async with app.run_test() as pilot:
        from textual.widgets import Static

        sb = app.query_one("#status-bar", Static)
        assert "[AI: Disabled]" in str(sb.render())

        # Update settings consent to True without verified local weights -> Fallback
        app.settings.AI_CONSENT_GRANTED = True
        await app.workers.wait_for_complete()
        await pilot.pause()

        assert "[AI: Fallback]" in str(sb.render())

        # When local model bundle is verified without onnxruntime -> remains [AI: Fallback]
        from unittest.mock import patch

        with patch(
            "smart_autosorter.core.downloader.inspect_local_model_bundle",
            return_value={
                "status": "verified",
                "verified": True,
                "onnxruntime_available": False,
                "model_dir": str(tmp_path / "model"),
                "present_files": [],
                "missing_files": [],
                "detail": "Verified",
            },
        ):
            app.update_status()
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert "[AI: Fallback]" in str(sb.render())

        # When local model bundle is verified AND onnxruntime is available -> [AI: Active]
        with patch(
            "smart_autosorter.core.downloader.inspect_local_model_bundle",
            return_value={
                "status": "verified",
                "verified": True,
                "onnxruntime_available": True,
                "model_dir": str(tmp_path / "model"),
                "present_files": [],
                "missing_files": [],
                "detail": "Verified",
            },
        ):
            app._last_ai_poll_token = None
            app.update_status()
            await app.workers.wait_for_complete()
            await pilot.pause()
            assert "[AI: Active]" in str(sb.render())

        # Update settings consent back to False
        app.settings.AI_CONSENT_GRANTED = False
        await app.workers.wait_for_complete()
        await pilot.pause()

        assert "[AI: Disabled]" in str(sb.render())


@pytest.mark.anyio
async def test_unload_all_models_error_reports_failure_instead_of_unloaded_announcement(
    tmp_path, caplog, monkeypatch
):
    """Verify _on_ai_consent_changed logs and announces model unload errors instead of claiming models unloaded."""
    import logging
    from unittest.mock import patch

    settings_file = str(tmp_path / "settings.json")
    settings = AppSettings(filepath=settings_file)
    settings.AI_CONSENT_GRANTED = True

    app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path), skip_wizard=True)
    async with app.run_test() as pilot:
        await pilot.pause(0.05)
        announcements: list[tuple[str, dict]] = []
        orig_announce = app.announce

        def record_announce(message: str, **kwargs):
            announcements.append((message, kwargs))
            return orig_announce(message, **kwargs)

        monkeypatch.setattr(app, "announce", record_announce)
        notifications: list[tuple[str, dict]] = []
        orig_notify = app.notify

        def record_notify(message: str, **kwargs):
            notifications.append((str(message), kwargs))
            return orig_notify(message, **kwargs)

        monkeypatch.setattr(app, "notify", record_notify)

        caplog.set_level(logging.WARNING, logger="smart_autosorter.ui.tui")
        registry = SharedModelRegistry.get_instance()
        with patch.object(
            registry,
            "unload_all_models",
            side_effect=RuntimeError("VRAM context busy"),
        ):
            app._on_ai_consent_changed(False)
            await pilot.pause(0.05)

        assert not any(
            "In-memory AI models unloaded instantly" in msg for msg, _ in announcements
        )
        assert any(
            "failed to unload in-memory AI models" in msg and "VRAM context busy" in msg
            for msg, _ in announcements
        )
        assert any(
            "VRAM context busy" in msg and kw.get("severity") == "error"
            for msg, kw in notifications
        )
        assert any(
            "Failed to unload in-memory AI models" in r.getMessage()
            and r.exc_info is not None
            for r in caplog.records
        )


@pytest.mark.anyio
async def test_settings_on_saved_validation_error_notifies_and_skips_saved_announcement(
    tmp_path, caplog, monkeypatch
):
    """Verify SettingsModal on_saved catches Pydantic ValidationError, notifies user, and skips saved announcement."""
    import logging
    from unittest.mock import patch

    settings_file = str(tmp_path / "settings.json")
    settings = AppSettings(filepath=settings_file)

    app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path), skip_wizard=True)
    with patch.object(AppSettings, "_save") as mock_save:
        async with app.run_test() as pilot:
            app.action_open_settings()
            await pilot.pause(0.1)

            modal = app.screen
            assert isinstance(modal, SettingsModal)

            announcements: list[str] = []
            orig_announce = app.announce

            def record_announce(message: str, **kwargs):
                announcements.append(message)
                return orig_announce(message, **kwargs)

            monkeypatch.setattr(app, "announce", record_announce)
            notifications: list[tuple[str, dict]] = []
            orig_notify = app.notify

            def record_notify(message: str, **kwargs):
                notifications.append((str(message), kwargs))
                return orig_notify(message, **kwargs)

            monkeypatch.setattr(app, "notify", record_notify)

            caplog.set_level(logging.WARNING, logger="smart_autosorter.ui.tui")
            mock_save.reset_mock()
            modal.dismiss({"MAX_FOLDERS": 999, "SCAN_MAX_DEPTH": 99})
            await pilot.pause(0.1)

            mock_save.assert_not_called()
            assert "Settings updated and saved." not in announcements
            assert any("Failed to save settings" in msg for msg in announcements)
            assert any(
                "Failed to save settings" in msg
                and "MAX_FOLDERS" in msg
                and kw.get("severity") == "error"
                for msg, kw in notifications
            )
            assert any(
                "Settings validation failed" in r.getMessage()
                and r.exc_info is not None
                for r in caplog.records
            )
