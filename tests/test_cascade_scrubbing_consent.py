"""Unit and integration tests for cascade scrubbing and interactive TUI consent controls."""

import pytest

from app.config import AppSettings
from app.core.db import Database
from app.core.db_worker import DBWorker
from app.core.shared_registry import SharedModelRegistry
from app.ui.tui import (
    AutoSorterTUI,
    Button,
    ConsentRevocationModal,
    ScrubArtifactsModal,
    SettingsModal,
    Switch,
    _get_model_cache_footprint_mb,
    _get_vector_count,
)


@pytest.fixture(autouse=True)
def clean_registry_and_env(tmp_path, monkeypatch):
    """Ensure SharedModelRegistry is cleared and AUTOSORTER_APP_DIR is isolated before each test."""
    monkeypatch.setenv("AUTOSORTER_APP_DIR", str(tmp_path))
    registry = SharedModelRegistry.get_instance()
    registry.unload_all_models()
    yield
    registry.unload_all_models()


def test_db_get_document_vectors_count_and_clear_all(tmp_path):
    """Verify get_document_vectors_count and clear_all_document_vectors work properly."""
    db_path = tmp_path / "autosorter.db"
    worker = DBWorker()
    try:
        db = Database(db_path, worker)
        base_dir = str(tmp_path)

        assert db.get_document_vectors_count() == 0

        vectors_data = [
            ("doc1.txt", [0.1, 0.2, 0.3]),
            ("doc2.txt", [0.4, 0.5, 0.6]),
            ("doc3.txt", [0.7, 0.8, 0.9]),
        ]
        db.upsert_document_vectors(base_dir, vectors_data)

        assert db.get_document_vectors_count() == 3

        db.clear_all_document_vectors()

        assert db.get_document_vectors_count() == 0
    finally:
        worker.stop()


def test_revoking_consent_triggers_database_vector_scrubbing(tmp_path):
    """Verify revoking AI consent in configuration triggers Database.scrub_all_vectors and clear_all_document_vectors."""
    settings_file = str(tmp_path / "settings.json")
    settings = AppSettings(filepath=settings_file)
    settings.AI_CONSENT_GRANTED = True

    db_path = tmp_path / "autosorter.db"
    worker = DBWorker()
    try:
        db = Database(db_path, worker)
        base_dir = str(tmp_path)

        # Upsert test vector records
        vectors_data = [
            ("docA.txt", [0.1, 0.2, 0.3]),
            ("docB.txt", [0.4, 0.5, 0.6]),
        ]
        db.upsert_document_vectors(base_dir, vectors_data)

        assert db.get_document_vectors_count() == 2

        # Revoke AI consent via AppSettings
        settings.AI_CONSENT_GRANTED = False

        # Verify document_vectors table is scrubbed completely
        assert db.get_document_vectors_count() == 0
    finally:
        worker.stop()


def test_get_vector_count_and_model_cache_footprint_helpers(tmp_path, monkeypatch):
    """Verify _get_vector_count and _get_model_cache_footprint_mb helper functions."""
    monkeypatch.setenv("AUTOSORTER_APP_DIR", str(tmp_path))

    db_path = tmp_path / "autosorter.db"
    worker = DBWorker()
    try:
        db = Database(db_path, worker)
        db.upsert_document_vectors(str(tmp_path), [("doc1.pdf", [1.0] * 384)])

        assert _get_vector_count(db) == 1

        model_dir = tmp_path / "model"
        model_dir.mkdir(parents=True, exist_ok=True)
        model_file = model_dir / "model.onnx"
        model_file.write_bytes(b"X" * (1024 * 1024 * 2))  # 2 MB

        footprint = _get_model_cache_footprint_mb()
        assert abs(footprint - 2.0) < 0.1
    finally:
        worker.stop()


async def _wait_for_screen(app, screen_cls, pilot, timeout_steps=50):
    """Wait asynchronously for app.screen to match the expected screen class."""
    for _ in range(timeout_steps):
        if isinstance(app.screen, screen_cls):
            return app.screen
        await pilot.pause(0.1)
    return app.screen


async def _wait_for_widget(
    container, selector, widget_type=None, pilot=None, timeout_steps=50
):
    """Wait asynchronously for a child widget matching selector to be mounted in container."""
    for _ in range(timeout_steps):
        try:
            if widget_type:
                return container.query_one(selector, widget_type)
            return container.query_one(selector)
        except Exception:
            if pilot:
                await pilot.pause(0.1)
            else:
                break
    if widget_type:
        return container.query_one(selector, widget_type)
    return container.query_one(selector)


@pytest.mark.anyio
async def test_tui_scrub_artifacts_button_and_confirmation_modal(tmp_path, monkeypatch):
    """Verify clicking Scrub AI Artifacts opens ScrubArtifactsModal and removes database vectors and model cache files."""
    monkeypatch.setenv("AUTOSORTER_APP_DIR", str(tmp_path))

    settings_file = str(tmp_path / "settings.json")
    settings = AppSettings(filepath=settings_file)
    settings.AI_CONSENT_GRANTED = True

    db_path = tmp_path / "autosorter.db"
    worker = DBWorker()
    try:
        db = Database(db_path, worker)
        db.upsert_document_vectors(str(tmp_path), [("doc_scrub.txt", [0.5] * 128)])

        model_dir = tmp_path / "model"
        model_dir.mkdir(parents=True, exist_ok=True)
        (model_dir / "weights.onnx").write_bytes(b"sample weights")

        assert db.get_document_vectors_count() == 1
        assert (model_dir / "weights.onnx").exists()

        app = AutoSorterTUI(
            settings=settings, base_dir=str(tmp_path), skip_wizard=True, db=db
        )
        async with app.run_test() as pilot:
            app.action_open_settings()
            await pilot.pause(0.2)

            modal = app.screen
            assert isinstance(modal, SettingsModal)

            # Switch to AI & Privacy Settings tab
            from textual.widgets import TabbedContent

            modal.query_one(
                "#settings-tabbed-content", TabbedContent
            ).active = "tab-ai-privacy"
            await pilot.pause(0.2)

            # Press Scrub AI Artifacts button
            btn_scrub = await _wait_for_widget(
                modal, "#btn-scrub-artifacts", Button, pilot=pilot
            )
            btn_scrub.press()

            scrub_modal = await _wait_for_screen(app, ScrubArtifactsModal, pilot=pilot)
            assert isinstance(scrub_modal, ScrubArtifactsModal)
            assert scrub_modal.vector_count == 1

            # Confirm scrub
            confirm_btn = await _wait_for_widget(
                scrub_modal, "#btn-confirm-scrub", Button, pilot=pilot
            )
            confirm_btn.press()
            for _ in range(30):
                if not (model_dir / "weights.onnx").exists():
                    break
                await pilot.pause(0.1)

            assert db.get_document_vectors_count() == 0
            assert not (model_dir / "weights.onnx").exists()
    finally:
        worker.stop()


@pytest.mark.anyio
async def test_tui_toggling_consent_off_presents_revocation_prompt(
    tmp_path, monkeypatch
):
    """Verify toggling off AI consent switch in TUI Settings presents ConsentRevocationModal and scrub options."""
    monkeypatch.setenv("AUTOSORTER_APP_DIR", str(tmp_path))

    settings_file = str(tmp_path / "settings.json")
    settings = AppSettings(filepath=settings_file)
    settings.AI_CONSENT_GRANTED = True

    db_path = tmp_path / "autosorter.db"
    worker = DBWorker()
    try:
        db = Database(db_path, worker)
        db.upsert_document_vectors(str(tmp_path), [("doc_toggle.txt", [0.2] * 64)])

        model_dir = tmp_path / "model"
        model_dir.mkdir(parents=True, exist_ok=True)
        (model_dir / "cached_model.bin").write_bytes(b"cached bytes")

        assert db.get_document_vectors_count() == 1

        app = AutoSorterTUI(
            settings=settings, base_dir=str(tmp_path), skip_wizard=True, db=db
        )
        async with app.run_test() as pilot:
            app.action_open_settings()
            await pilot.pause(0.2)

            modal = app.screen
            assert isinstance(modal, SettingsModal)

            from textual.widgets import TabbedContent

            modal.query_one(
                "#settings-tabbed-content", TabbedContent
            ).active = "tab-ai-privacy"
            await pilot.pause(0.2)

            sw = modal.query_one("#switch-ai-consent", Switch)
            assert sw.value is True

            # Toggle switch off
            sw.value = False

            revoke_modal = await _wait_for_screen(
                app, ConsentRevocationModal, pilot=pilot
            )
            assert isinstance(revoke_modal, ConsentRevocationModal)
            assert revoke_modal.vector_count == 1

            # Confirm consent revocation (stages revocation until Save Settings)
            confirm_btn = await _wait_for_widget(
                revoke_modal, "#btn-confirm-revoke", Button, pilot=pilot
            )
            confirm_btn.press()
            modal = await _wait_for_screen(app, SettingsModal, pilot=pilot)
            assert isinstance(modal, SettingsModal)

            # Before pressing Save Settings, consent and artifacts remain intact
            assert app.settings.AI_CONSENT_GRANTED is True
            assert db.get_document_vectors_count() == 1
            assert (model_dir / "cached_model.bin").exists()

            save_btn = await _wait_for_widget(modal, "#btn-save", Button, pilot=pilot)
            save_btn.press()
            for _ in range(30):
                if not (model_dir / "cached_model.bin").exists():
                    break
                await pilot.pause(0.1)

            assert app.settings.AI_CONSENT_GRANTED is False
            assert db.get_document_vectors_count() == 0
            assert not (model_dir / "cached_model.bin").exists()
    finally:
        worker.stop()


@pytest.mark.anyio
async def test_tui_confirming_revocation_then_cancelling_settings_preserves_consent(
    tmp_path, monkeypatch
):
    """Verify pressing Cancel on SettingsModal after confirming ConsentRevocationModal keeps consent, vectors, and cached models intact."""
    monkeypatch.setenv("AUTOSORTER_APP_DIR", str(tmp_path))

    settings_file = str(tmp_path / "settings.json")
    settings = AppSettings(filepath=settings_file)
    settings.AI_CONSENT_GRANTED = True

    db_path = tmp_path / "autosorter.db"
    worker = DBWorker()
    try:
        db = Database(db_path, worker)
        db.upsert_document_vectors(str(tmp_path), [("doc_cancel.txt", [0.3] * 64)])

        model_dir = tmp_path / "model"
        model_dir.mkdir(parents=True, exist_ok=True)
        (model_dir / "cached_model.bin").write_bytes(b"cached bytes")

        app = AutoSorterTUI(
            settings=settings, base_dir=str(tmp_path), skip_wizard=True, db=db
        )
        async with app.run_test() as pilot:
            app.action_open_settings()
            await pilot.pause(0.2)

            modal = app.screen
            assert isinstance(modal, SettingsModal)

            from textual.widgets import TabbedContent

            modal.query_one(
                "#settings-tabbed-content", TabbedContent
            ).active = "tab-ai-privacy"
            await pilot.pause(0.2)

            sw = modal.query_one("#switch-ai-consent", Switch)
            sw.value = False

            revoke_modal = await _wait_for_screen(
                app, ConsentRevocationModal, pilot=pilot
            )
            assert isinstance(revoke_modal, ConsentRevocationModal)

            confirm_btn = await _wait_for_widget(
                revoke_modal, "#btn-confirm-revoke", Button, pilot=pilot
            )
            confirm_btn.press()
            modal = await _wait_for_screen(app, SettingsModal, pilot=pilot)
            assert isinstance(modal, SettingsModal)

            cancel_btn = await _wait_for_widget(
                modal, "#btn-cancel", Button, pilot=pilot
            )
            cancel_btn.press()
            await pilot.pause(0.2)

            assert not isinstance(app.screen, SettingsModal)
            assert app.settings.AI_CONSENT_GRANTED is True
            assert db.get_document_vectors_count() == 1
            assert (model_dir / "cached_model.bin").exists()
    finally:
        worker.stop()


@pytest.mark.anyio
async def test_tui_staged_revocation_skips_purge_on_save_validation_error_and_reenable(
    tmp_path, monkeypatch
):
    """Verify staged consent revocation skips purging when a later save check fails and clears if consent is re-enabled before save."""
    from textual.widgets import Input, TabbedContent

    monkeypatch.setenv("AUTOSORTER_APP_DIR", str(tmp_path))

    settings_file = str(tmp_path / "settings.json")
    settings = AppSettings(filepath=settings_file)
    settings.AI_CONSENT_GRANTED = True

    db_path = tmp_path / "autosorter.db"
    worker = DBWorker()
    try:
        db = Database(db_path, worker)
        db.upsert_document_vectors(str(tmp_path), [("doc_edge.txt", [0.4] * 64)])

        model_dir = tmp_path / "model"
        model_dir.mkdir(parents=True, exist_ok=True)
        (model_dir / "cached_model.bin").write_bytes(b"cached bytes")

        app = AutoSorterTUI(
            settings=settings, base_dir=str(tmp_path), skip_wizard=True, db=db
        )
        async with app.run_test() as pilot:
            app.action_open_settings()
            await pilot.pause(0.2)

            modal = app.screen
            assert isinstance(modal, SettingsModal)

            modal.query_one(
                "#settings-tabbed-content", TabbedContent
            ).active = "tab-ai-privacy"
            await pilot.pause(0.2)

            sw = modal.query_one("#switch-ai-consent", Switch)
            sw.value = False

            revoke_modal = await _wait_for_screen(
                app, ConsentRevocationModal, pilot=pilot
            )
            assert isinstance(revoke_modal, ConsentRevocationModal)
            confirm_btn = await _wait_for_widget(
                revoke_modal, "#btn-confirm-revoke", Button, pilot=pilot
            )
            confirm_btn.press()
            modal = await _wait_for_screen(app, SettingsModal, pilot=pilot)
            assert isinstance(modal, SettingsModal)

            # Trigger a later check failure in action_save (invalid SCAN_MAX_DEPTH)
            modal.query_one("#input-scan-max-depth", Input).value = "99"
            save_btn = await _wait_for_widget(modal, "#btn-save", Button, pilot=pilot)
            save_btn.press()
            await pilot.pause(0.2)

            assert isinstance(app.screen, SettingsModal)
            assert "Settings error:" in modal.get_last_announcement()
            assert app.settings.AI_CONSENT_GRANTED is True
            assert db.get_document_vectors_count() == 1
            assert (model_dir / "cached_model.bin").exists()

            # Re-enable consent switch and fix SCAN_MAX_DEPTH, then save
            sw.value = True
            modal.query_one("#input-scan-max-depth", Input).value = "2"
            await pilot.pause(0.1)
            save_btn.press()
            await pilot.pause(0.2)

            assert not isinstance(app.screen, SettingsModal)
            assert app.settings.AI_CONSENT_GRANTED is True
            assert app.settings.SCAN_MAX_DEPTH == 2
            assert db.get_document_vectors_count() == 1
            assert (model_dir / "cached_model.bin").exists()
    finally:
        worker.stop()


@pytest.mark.anyio
async def test_tui_cancelling_consent_revocation_reverts_switch(tmp_path, monkeypatch):
    """Verify cancelling consent revocation modal reverts the switch state to True."""
    monkeypatch.setenv("AUTOSORTER_APP_DIR", str(tmp_path))

    settings_file = str(tmp_path / "settings.json")
    settings = AppSettings(filepath=settings_file)
    settings.AI_CONSENT_GRANTED = True

    app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path), skip_wizard=True)
    async with app.run_test() as pilot:
        app.action_open_settings()
        await pilot.pause(0.2)

        modal = app.screen
        assert isinstance(modal, SettingsModal)

        from textual.widgets import TabbedContent

        modal.query_one(
            "#settings-tabbed-content", TabbedContent
        ).active = "tab-ai-privacy"
        await pilot.pause(0.2)

        sw = await _wait_for_widget(modal, "#switch-ai-consent", Switch, pilot=pilot)
        assert sw.value is True

        # Toggle switch off
        sw.value = False

        revoke_modal = await _wait_for_screen(app, ConsentRevocationModal, pilot=pilot)
        assert isinstance(revoke_modal, ConsentRevocationModal)

        # Cancel revocation
        cancel_btn = await _wait_for_widget(
            revoke_modal, "#btn-cancel-revoke", Button, pilot=pilot
        )
        cancel_btn.press()
        await pilot.pause(0.2)

        # Switch should revert back to True and consent should remain True
        assert sw.value is True
        assert app.settings.AI_CONSENT_GRANTED is True


def test_consent_revocation_unloads_models_and_scrubs_vectors_once(
    tmp_path, monkeypatch
):
    """Revoking AI_CONSENT_GRANTED via setattr or override must unload models and scrub vectors once."""
    settings_file = str(tmp_path / "settings.json")
    settings = AppSettings(filepath=settings_file)
    settings.AI_CONSENT_GRANTED = True

    registry = SharedModelRegistry.get_instance()
    real_unload = registry.unload_all_models
    real_scrub = Database.scrub_all_vectors
    unload_calls = 0
    scrub_calls = 0

    def spy_unload() -> None:
        nonlocal unload_calls
        unload_calls += 1
        real_unload()

    def spy_scrub() -> None:
        nonlocal scrub_calls
        scrub_calls += 1
        real_scrub()

    monkeypatch.setattr(registry, "unload_all_models", spy_unload)
    monkeypatch.setattr(Database, "scrub_all_vectors", spy_scrub)

    db_path = tmp_path / "autosorter.db"
    worker = DBWorker()
    try:
        db = Database(db_path, worker)
        base_dir = str(tmp_path)
        db.upsert_document_vectors(base_dir, [("doc1.txt", [0.1, 0.2, 0.3])])
        assert db.get_document_vectors_count() == 1

        settings.AI_CONSENT_GRANTED = False
        assert unload_calls == 1
        assert scrub_calls == 1
        assert db.get_document_vectors_count() == 0

        settings.AI_CONSENT_GRANTED = True
        assert unload_calls == 1
        assert scrub_calls == 1

        db.upsert_document_vectors(base_dir, [("doc2.txt", [0.4, 0.5, 0.6])])
        assert db.get_document_vectors_count() == 1

        settings.override("AI_CONSENT_GRANTED", False)
        assert unload_calls == 2
        assert scrub_calls == 2
        assert db.get_document_vectors_count() == 0
    finally:
        if settings._save_timer:
            settings._save_timer.cancel()
        worker.stop()
