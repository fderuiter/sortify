"""Tests for shared AI consent revocation and reactive SharedModelRegistry invalidation."""

from __future__ import annotations

import asyncio
import struct
import sys
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from textual.widgets import Button, Input, Switch

from app.config import AppSettings
from app.core.db import Database
from app.core.db_worker import DBWorker
from app.core.downloader import DownloadManager
from app.core.extractor_strategies import get_ocr_reader as extractor_get_ocr_reader
from app.core.model_registry import SharedModelRegistry
from app.ui.modals.models import ModelManagerModal
from app.ui.modals.settings import ConsentRevocationModal
from app.ui.tui import AutoSorterTUI
from tests.conftest import settle_tui

pytestmark = [
    pytest.mark.xdist_group(name="tui_onboarding_models"),
    pytest.mark.usefixtures("isolated_app_dir"),
]


def _write_valid_gguf(path: Path, version: int = 3) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"GGUF" + struct.pack("<IQQ", version, 1, 2) + b"custom-gguf")
    return path


async def _wait_for_screen(app, screen_cls, *, pilot, max_steps: int = 40):
    for _ in range(max_steps):
        if isinstance(app.screen, screen_cls) and app.screen.is_mounted:
            await pilot.pause(0.05)
            return app.screen
        await pilot.pause(0.05)
    return app.screen


def test_model_manager_consent_toggle_off_cancel_preserves_state_and_skips_rescan(
    tmp_path: Path,
) -> None:
    """Cancelling ConsentRevocationModal in ModelManagerModal reverts switch without side effects or rescan."""
    settings_path = str(tmp_path / "settings.json")
    settings = AppSettings(filepath=settings_path)
    settings.AI_CONSENT_GRANTED = True
    settings.AI_ASSISTED_NAMING = True

    model_dir = tmp_path / "model"
    model_dir.mkdir(parents=True, exist_ok=True)
    tracked_file = model_dir / "model.onnx"
    tracked_file.write_bytes(b"onnx-weights" * 1024)

    db_path = tmp_path / "autosorter.db"
    worker = DBWorker()
    try:
        db = Database(db_path, worker)
        db.upsert_document_vectors(str(tmp_path), [("doc1.txt", [0.1] * 64)])

        async def _run() -> None:
            app = AutoSorterTUI(
                settings=settings, base_dir=str(tmp_path), skip_wizard=True, db=db
            )
            async with app.run_test(size=(100, 34)) as pilot:
                with (
                    patch.object(app, "action_scan_directory") as mock_scan,
                    patch.object(DownloadManager, "cancel_download") as mock_cancel,
                    patch.object(DownloadManager, "delete_model_async") as mock_delete,
                ):
                    app.action_open_model_manager()
                    modal = await _wait_for_screen(app, ModelManagerModal, pilot=pilot)
                    assert isinstance(modal, ModelManagerModal)

                    sw = modal.query_one("#switch-ai-consent", Switch)
                    assert sw.value is True

                    sw.value = False
                    revoke_modal = await _wait_for_screen(
                        app, ConsentRevocationModal, pilot=pilot
                    )
                    assert isinstance(revoke_modal, ConsentRevocationModal)
                    assert revoke_modal.vector_count == 1
                    assert revoke_modal.cache_size_mb > 0.0

                    revoke_modal.query_one("#btn-cancel-revoke", Button).press()
                    modal = await _wait_for_screen(app, ModelManagerModal, pilot=pilot)
                    assert isinstance(modal, ModelManagerModal)

                    assert sw.value is True
                    assert settings.AI_CONSENT_GRANTED is True
                    assert settings.AI_ASSISTED_NAMING is True
                    assert db.get_document_vectors_count() == 1
                    assert tracked_file.exists()
                    mock_cancel.assert_not_called()
                    mock_delete.assert_not_called()

                    modal.action_close()
                    await pilot.pause(0.1)
                    mock_scan.assert_not_called()

        asyncio.run(_run())
    finally:
        worker.stop()


def test_model_manager_consent_toggle_off_confirm_revokes_cancels_scrubs_purges_and_rescans(
    tmp_path: Path,
) -> None:
    """Confirming ConsentRevocationModal in ModelManagerModal performs full revocation and rescans on close."""
    settings_path = str(tmp_path / "settings.json")
    settings = AppSettings(filepath=settings_path)
    settings.AI_CONSENT_GRANTED = True
    settings.AI_ASSISTED_NAMING = True

    model_dir = tmp_path / "model"
    model_dir.mkdir(parents=True, exist_ok=True)
    tracked_file = model_dir / "model.onnx"
    tracked_file.write_bytes(b"onnx-weights" * 1024)

    registry = SharedModelRegistry.get_instance()
    registry._models["easyocr"] = MagicMock()
    registry._models["easyocr_info"] = (["en"], False, str(tmp_path / "ocr"))

    db_path = tmp_path / "autosorter.db"
    worker = DBWorker()
    try:
        db = Database(db_path, worker)
        db.upsert_document_vectors(str(tmp_path), [("doc2.txt", [0.2] * 64)])
        assert db.get_document_vectors_count() == 1

        async def _run() -> None:
            app = AutoSorterTUI(
                settings=settings, base_dir=str(tmp_path), skip_wizard=True, db=db
            )
            async with app.run_test(size=(100, 34)) as pilot:
                with (
                    patch.object(app, "action_scan_directory") as mock_scan,
                    patch.object(
                        DownloadManager,
                        "cancel_download",
                        wraps=DownloadManager.get_instance().cancel_download,
                    ) as mock_cancel,
                ):
                    app.action_open_model_manager()
                    modal = await _wait_for_screen(app, ModelManagerModal, pilot=pilot)
                    assert isinstance(modal, ModelManagerModal)

                    sw = modal.query_one("#switch-ai-consent", Switch)
                    sw.value = False

                    revoke_modal = await _wait_for_screen(
                        app, ConsentRevocationModal, pilot=pilot
                    )
                    assert isinstance(revoke_modal, ConsentRevocationModal)
                    revoke_modal.query_one("#btn-confirm-revoke", Button).press()
                    modal = await _wait_for_screen(app, ModelManagerModal, pilot=pilot)
                    assert isinstance(modal, ModelManagerModal)

                    # Revocation is staged in memory until Save Settings is triggered
                    assert settings.AI_CONSENT_GRANTED is True
                    assert settings.AI_ASSISTED_NAMING is True
                    assert db.get_document_vectors_count() == 1
                    assert tracked_file.exists()

                    modal.query_one("#btn-save-settings", Button).press()
                    await pilot.pause(0.05)

                    for _ in range(30):
                        if not tracked_file.exists():
                            break
                        await pilot.pause(0.1)

                    assert settings.AI_CONSENT_GRANTED is False
                    assert settings.AI_ASSISTED_NAMING is False
                    reloaded = AppSettings(filepath=settings_path)
                    assert reloaded.AI_CONSENT_GRANTED is False
                    assert reloaded.AI_ASSISTED_NAMING is False
                    assert mock_cancel.call_count >= 1
                    assert not registry.is_model_loaded("easyocr")
                    assert db.get_document_vectors_count() == 0
                    assert not tracked_file.exists()

                    modal.action_close()
                    await pilot.pause(0.1)
                    mock_scan.assert_called_once()

        asyncio.run(_run())
    finally:
        worker.stop()


def test_model_manager_consent_revocation_discard_leaves_settings_vectors_and_weights_intact(
    tmp_path: Path,
) -> None:
    """Confirming ConsentRevocationModal and clicking Discard Changes leaves consent, vectors, and weights untouched."""
    from app.ui.modals.models import UnsavedModelManagerModal

    settings_path = str(tmp_path / "settings.json")
    settings = AppSettings(filepath=settings_path)
    settings.AI_CONSENT_GRANTED = True
    settings.AI_ASSISTED_NAMING = True

    model_dir = tmp_path / "model"
    model_dir.mkdir(parents=True, exist_ok=True)
    tracked_file = model_dir / "model.onnx"
    tracked_file.write_bytes(b"onnx-weights" * 1024)

    db_path = tmp_path / "autosorter.db"
    worker = DBWorker()
    try:
        db = Database(db_path, worker)
        db.upsert_document_vectors(str(tmp_path), [("doc_keep.txt", [0.4] * 64)])
        assert db.get_document_vectors_count() == 1

        async def _run() -> None:
            app = AutoSorterTUI(
                settings=settings, base_dir=str(tmp_path), skip_wizard=True, db=db
            )
            async with app.run_test(size=(100, 34)) as pilot:
                with (
                    patch.object(app, "action_scan_directory") as mock_scan,
                    patch.object(DownloadManager, "cancel_download") as mock_cancel,
                    patch.object(DownloadManager, "delete_model_async") as mock_delete,
                ):
                    app.action_open_model_manager()
                    modal = await _wait_for_screen(app, ModelManagerModal, pilot=pilot)
                    assert isinstance(modal, ModelManagerModal)

                    modal.query_one("#switch-ai-consent", Switch).value = False
                    revoke_modal = await _wait_for_screen(
                        app, ConsentRevocationModal, pilot=pilot
                    )
                    assert isinstance(revoke_modal, ConsentRevocationModal)
                    revoke_modal.query_one("#btn-confirm-revoke", Button).press()
                    modal = await _wait_for_screen(app, ModelManagerModal, pilot=pilot)
                    assert isinstance(modal, ModelManagerModal)

                    # Close without saving -> Discard Changes
                    modal.action_close()
                    unsaved_modal = await _wait_for_screen(
                        app, UnsavedModelManagerModal, pilot=pilot
                    )
                    assert isinstance(unsaved_modal, UnsavedModelManagerModal)
                    unsaved_modal.query_one("#btn-discard-changes", Button).press()
                    await pilot.pause(0.1)

                    assert settings.AI_CONSENT_GRANTED is True
                    assert settings.AI_ASSISTED_NAMING is True
                    assert db.get_document_vectors_count() == 1
                    assert tracked_file.exists()
                    mock_cancel.assert_not_called()
                    mock_delete.assert_not_called()
                    mock_scan.assert_not_called()

        asyncio.run(_run())
    finally:
        worker.stop()


def test_model_manager_consent_revocation_readonly_bundle_notifies_and_skips_delete(
    tmp_path: Path,
) -> None:
    """Read-only bundled model dirs cancel downloads, unload models, scrub vectors, notify, and skip deletion."""
    settings_path = str(tmp_path / "settings.json")
    settings = AppSettings(filepath=settings_path)
    settings.AI_CONSENT_GRANTED = True
    settings.AI_ASSISTED_NAMING = True

    registry = SharedModelRegistry.get_instance()
    registry._models["easyocr"] = MagicMock()

    db_path = tmp_path / "autosorter.db"
    worker = DBWorker()
    try:
        db = Database(db_path, worker)
        db.upsert_document_vectors(str(tmp_path), [("doc3.txt", [0.3] * 64)])

        async def _run() -> None:
            app = AutoSorterTUI(
                settings=settings, base_dir=str(tmp_path), skip_wizard=True, db=db
            )
            async with app.run_test(size=(100, 34)) as pilot:
                with (
                    patch(
                        "app.core.downloader.is_readonly_bundle_dir", return_value=True
                    ),
                    patch.object(DownloadManager, "cancel_download") as mock_cancel,
                    patch.object(DownloadManager, "delete_model_async") as mock_delete,
                    patch("app.ui.notifications.notify") as mock_notify,
                ):
                    app.action_open_model_manager()
                    modal = await _wait_for_screen(app, ModelManagerModal, pilot=pilot)
                    assert isinstance(modal, ModelManagerModal)

                    modal.query_one("#switch-ai-consent", Switch).value = False
                    revoke_modal = await _wait_for_screen(
                        app, ConsentRevocationModal, pilot=pilot
                    )
                    assert isinstance(revoke_modal, ConsentRevocationModal)
                    revoke_modal.query_one("#btn-confirm-revoke", Button).press()
                    modal = await _wait_for_screen(app, ModelManagerModal, pilot=pilot)
                    assert isinstance(modal, ModelManagerModal)

                    # Commit staged revocation via unified save
                    modal.action_save_all_settings()
                    await pilot.pause(0.05)

                    assert settings.AI_CONSENT_GRANTED is False
                    assert settings.AI_ASSISTED_NAMING is False
                    mock_cancel.assert_called_once()
                    assert not registry.is_model_loaded("easyocr")
                    assert db.get_document_vectors_count() == 0
                    mock_delete.assert_not_called()
                    assert any(
                        "read-only bundled model directory" in str(call.args[0]).lower()
                        for call in mock_notify.call_args_list
                        if call.args
                    )

        asyncio.run(_run())
    finally:
        worker.stop()


def test_model_manager_close_without_changes_does_not_rescan(tmp_path: Path) -> None:
    """Opening and closing ModelManagerModal without changes does not trigger a workspace rescan."""
    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    settings.AI_CONSENT_GRANTED = True

    async def _run() -> None:
        app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path), skip_wizard=True)
        async with app.run_test(size=(100, 34)) as pilot:
            with patch.object(app, "action_scan_directory") as mock_scan:
                app.action_open_model_manager()
                modal = await _wait_for_screen(app, ModelManagerModal, pilot=pilot)
                assert isinstance(modal, ModelManagerModal)
                modal.action_close()
                await pilot.pause(0.1)
                mock_scan.assert_not_called()

    asyncio.run(_run())


def test_model_manager_save_paths_invalidates_registry_and_rescans_on_close(
    tmp_path: Path,
) -> None:
    """Saving local model paths in ModelManagerModal invalidates stale models and rescans on close."""
    gguf_file = _write_valid_gguf(tmp_path / "models" / "local.gguf")
    ocr_dir = tmp_path / "easyocr_dir"
    ocr_dir.mkdir()
    (ocr_dir / "craft_mlt_25k.pth").write_bytes(b"pth")

    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    settings.AI_CONSENT_GRANTED = True

    registry = SharedModelRegistry.get_instance()
    registry._models["easyocr"] = MagicMock()
    registry._models["easyocr_info"] = (["en"], False, str(tmp_path / "old_ocr"))
    registry._models["generative_naming"] = (
        MagicMock(),
        "text-generation",
        MagicMock(),
    )
    registry._generative_model_path = str(tmp_path / "old_gguf")

    async def _run() -> None:
        app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path), skip_wizard=True)
        async with app.run_test(size=(100, 34)) as pilot:
            with patch.object(app, "action_scan_directory") as mock_scan:
                app.action_open_model_manager()
                modal = await _wait_for_screen(app, ModelManagerModal, pilot=pilot)
                assert isinstance(modal, ModelManagerModal)

                modal.query_one("#input-gguf-path", Input).value = str(gguf_file)
                modal.query_one("#input-easyocr-dir", Input).value = str(ocr_dir)
                modal.action_save_all_settings()
                await pilot.pause(0.05)

                assert not registry.is_model_loaded("easyocr")
                assert not registry.is_model_loaded("generative_naming")

                modal.action_close()
                await pilot.pause(0.1)
                mock_scan.assert_called_once()

    asyncio.run(_run())


def test_shared_registry_ocr_reader_cache_key_includes_easyocr_dir_and_no_stale_default_settings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """SharedModelRegistry does not retain default AppSettings and reloads EasyOCR when EASYOCR_MODEL_DIR changes."""
    dir_a = tmp_path / "ocr_a"
    dir_b = tmp_path / "ocr_b"
    dir_a.mkdir()
    dir_b.mkdir()

    reader_a = MagicMock(name="reader_a")
    reader_b = MagicMock(name="reader_b")
    mock_easyocr = MagicMock()
    mock_easyocr.Reader.side_effect = [reader_a, reader_b]
    mock_torch = MagicMock()

    monkeypatch.setitem(sys.modules, "easyocr", mock_easyocr)
    monkeypatch.setitem(sys.modules, "torch", mock_torch)

    registry = SharedModelRegistry.get_instance()
    registry._expected_hashes.pop("easyocr", None)

    # Calling get_thread_limit() must NOT cache a stale default AppSettings()
    assert registry.get_thread_limit() == 2
    assert registry._cached_settings is None

    settings_a = SimpleNamespace(
        AI_CONSENT_GRANTED=True,
        EASYOCR_MODEL_DIR=str(dir_a),
        OCR_LANGUAGES="en",
        OCR_GPU_ENABLED=False,
        MODEL_THREADS=2,
    )
    settings_b = SimpleNamespace(
        AI_CONSENT_GRANTED=True,
        EASYOCR_MODEL_DIR=str(dir_b),
        OCR_LANGUAGES="en",
        OCR_GPU_ENABLED=False,
        MODEL_THREADS=2,
    )

    first = registry.get_ocr_reader(settings=settings_a)
    assert first is reader_a
    assert registry._models["easyocr_info"] == (["en"], False, str(dir_a.resolve()))

    # Same directory hits cache
    assert registry.get_ocr_reader(settings=settings_a) is reader_a
    assert mock_easyocr.Reader.call_count == 1

    # Different directory via extractor_strategies.get_ocr_reader(settings=...) reloads from dir_b
    second = extractor_get_ocr_reader(settings=settings_b)
    assert second is reader_b
    assert registry._models["easyocr_info"] == (["en"], False, str(dir_b.resolve()))
    assert mock_easyocr.Reader.call_count == 2
    assert mock_easyocr.Reader.call_args_list[1].kwargs[
        "model_storage_directory"
    ] == str(dir_b.resolve())
    assert mock_easyocr.Reader.call_args_list[1].kwargs["download_enabled"] is False


def test_shared_registry_generative_model_reloads_on_path_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Calling get_generative_model with a new model_path unloads the previous entry and loads from new_path."""
    dir_a = tmp_path / "gen_a"
    dir_b = tmp_path / "gen_b"
    dir_a.mkdir()
    dir_b.mkdir()

    gen_a = MagicMock(name="gen_a")
    gen_b = MagicMock(name="gen_b")
    tok_a = MagicMock(name="tok_a")
    tok_b = MagicMock(name="tok_b")

    mock_torch = MagicMock()
    mock_torch.nn.Linear = object
    mock_torch.qint8 = "qint8"
    mock_torch.quantization.quantize_dynamic.side_effect = lambda m, *_a, **_kw: m

    mock_transformers = MagicMock()
    mock_transformers.AutoTokenizer.from_pretrained.side_effect = [tok_a, tok_b]
    mock_transformers.AutoModelForSeq2SeqLM.from_pretrained.side_effect = [
        MagicMock(name="model_a"),
        MagicMock(name="model_b"),
    ]
    mock_transformers.pipeline.side_effect = [gen_a, gen_b]

    monkeypatch.setitem(sys.modules, "torch", mock_torch)
    monkeypatch.setitem(sys.modules, "transformers", mock_transformers)

    registry = SharedModelRegistry.get_instance()
    registry.bind_settings(SimpleNamespace(AI_CONSENT_GRANTED=True, MODEL_THREADS=2))
    registry._expected_hashes.pop("generative_naming", None)

    res_a = registry.get_generative_model(str(dir_a))
    assert res_a[0] is gen_a
    assert res_a[2] is tok_a

    # Same path returns cached tuple
    assert registry.get_generative_model(str(dir_a)) is res_a
    assert mock_transformers.pipeline.call_count == 1

    # Different path unloads previous entry and loads from dir_b
    res_b = registry.get_generative_model(str(dir_b))
    assert res_b[0] is gen_b
    assert res_b[2] is tok_b
    assert mock_transformers.pipeline.call_count == 2
    assert mock_transformers.AutoTokenizer.from_pretrained.call_args_list[1].args[
        0
    ] == str(dir_b)


def test_app_settings_observers_invalidate_shared_model_registry(
    tmp_path: Path,
) -> None:
    """AppSettings changes for OCR, generative path, and MODEL_THREADS clear cached settings and unload stale models."""
    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    registry = SharedModelRegistry.get_instance()

    # 1. EASYOCR_MODEL_DIR unloads easyocr and clears bound settings
    ocr_dir = tmp_path / "new_ocr"
    ocr_dir.mkdir()
    registry.bind_settings(settings)
    registry._models["easyocr"] = MagicMock()
    registry._models["easyocr_info"] = (["en"], False, str(tmp_path / "old_ocr"))
    settings.EASYOCR_MODEL_DIR = str(ocr_dir)
    assert registry._cached_settings is None
    assert not registry.is_model_loaded("easyocr")

    # 2. OCR_LANGUAGES unloads easyocr
    registry._models["easyocr"] = MagicMock()
    settings.OCR_LANGUAGES = "en,fr"
    assert not registry.is_model_loaded("easyocr")

    # 3. OCR_GPU_ENABLED unloads easyocr
    registry._models["easyocr"] = MagicMock()
    settings.OCR_GPU_ENABLED = True
    assert not registry.is_model_loaded("easyocr")

    # 4. GENERATIVE_MODEL_PATH unloads generative_naming
    gguf_file = _write_valid_gguf(tmp_path / "models" / "other.gguf")
    registry.bind_settings(settings)
    registry._models["generative_naming"] = (
        MagicMock(),
        "text-generation",
        MagicMock(),
    )
    registry._generative_model_path = str(tmp_path / "old.gguf")
    settings.GENERATIVE_MODEL_PATH = str(gguf_file)
    assert registry._cached_settings is None
    assert not registry.is_model_loaded("generative_naming")
    assert registry._generative_model_path is None

    # 5. MODEL_THREADS unloads onnx, easyocr, and generative_naming
    registry.bind_settings(settings)
    registry._models["onnx_test.onnx"] = MagicMock()
    registry._models["easyocr"] = MagicMock()
    registry._models["generative_naming"] = (
        MagicMock(),
        "text-generation",
        MagicMock(),
    )
    settings.MODEL_THREADS = 4
    assert registry._cached_settings is None
    assert not registry.is_model_loaded("onnx")
    assert not registry.is_model_loaded("easyocr")
    assert not registry.is_model_loaded("generative_naming")


def test_prompt_consent_revocation_runs_off_thread_and_skips_stale_dismissed_screen(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Consent revocation inspection runs off the UI thread and cancels cleanly if the screen is dismissed."""
    import app.core.downloader as downloader_mod
    import app.ui.modals.consent_coordinator as coord_mod

    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    settings.AI_CONSENT_GRANTED = True

    # 1. Off-thread vector count and local model bundle inspection
    observed_threads: dict[str, list[int]] = {"vectors": [], "bundle": []}

    def _fake_vector_count(_db: Any = None) -> int:
        observed_threads["vectors"].append(threading.get_ident())
        return 7

    def _fake_inspect_bundle(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        observed_threads["bundle"].append(threading.get_ident())
        return {"size_bytes": 4 * 1024 * 1024, "verified": True}

    monkeypatch.setattr(coord_mod, "get_vector_count", _fake_vector_count)
    monkeypatch.setattr(
        downloader_mod, "inspect_local_model_bundle", _fake_inspect_bundle
    )

    async def _run_off_thread() -> None:
        ui_thread_id = threading.get_ident()
        app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path), skip_wizard=True)
        async with app.run_test(size=(100, 34)) as pilot:
            await settle_tui(app, pilot)
            app.action_open_model_manager()
            await settle_tui(app, pilot)
            modal = app.screen
            assert isinstance(modal, ModelManagerModal)

            modal.query_one("#switch-ai-consent", Switch).value = False
            await settle_tui(app, pilot)

            revoke_modal = app.screen
            assert isinstance(revoke_modal, ConsentRevocationModal)
            assert revoke_modal.vector_count == 7
            assert revoke_modal.cache_size_mb == pytest.approx(4.0)
            assert observed_threads["vectors"]
            assert observed_threads["bundle"]
            assert observed_threads["vectors"][0] != ui_thread_id
            assert observed_threads["bundle"][0] != ui_thread_id

    asyncio.run(_run_off_thread())

    # 2. Dismissing ModelManagerModal while inspection is in flight prevents stale ConsentRevocationModal push
    started = threading.Event()
    release = threading.Event()

    def _blocking_vector_count(_db: Any = None) -> int:
        started.set()
        release.wait(timeout=5.0)
        return 3

    monkeypatch.setattr(coord_mod, "get_vector_count", _blocking_vector_count)

    async def _run_dismissed() -> None:
        app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path), skip_wizard=True)
        async with app.run_test(size=(100, 34)) as pilot:
            await settle_tui(app, pilot)
            app.action_open_model_manager()
            await settle_tui(app, pilot)
            modal = app.screen
            assert isinstance(modal, ModelManagerModal)

            modal.query_one("#switch-ai-consent", Switch).value = False
            assert await asyncio.to_thread(started.wait, 5.0)

            modal.dismiss(None)
            release.set()
            await settle_tui(app, pilot)

            assert not isinstance(app.screen, ConsentRevocationModal)
            assert not isinstance(app.screen, ModelManagerModal)

    asyncio.run(_run_dismissed())
