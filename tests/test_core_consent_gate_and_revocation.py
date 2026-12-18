"""Unit and integration tests for core AI consent gates and unified revocation service."""

from __future__ import annotations

import ast
import asyncio
import io
import os
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from PIL import Image
from reportlab.pdfgen import canvas
from textual.widgets import Input, Switch

from app.cli.model_cli import handle_model_command
from app.config import AppSettings
from app.core.consent import (
    is_ai_consent_granted,
    revoke_ai_consent_core,
    scrub_and_purge_ai_artifacts,
)
from app.core.db import Database
from app.core.db_worker import DBWorker
from app.core.downloader import DownloadManager, remove_local_model_bundle
from app.core.extractor_strategies import (
    AudioExtractor,
    ImageExtractor,
    PdfExtractor,
    extract_text_from_image,
)
from app.core.model_registry import SharedModelRegistry
from app.core.verifier import check_ai_status
from app.main import apply_global_cli_flags, build_parser
from app.ui.modals.wizard import WizardModal
from app.ui.tui import AutoSorterTUI

pytestmark = [
    pytest.mark.usefixtures("isolated_app_dir"),
]


def _make_pdf_bytes(text: str) -> bytes:
    buf = io.BytesIO()
    c = canvas.Canvas(buf)
    c.drawString(50, 750, text)
    c.save()
    buf.seek(0)
    return buf.getvalue()


def test_core_consent_module_has_no_ui_or_textual_imports() -> None:
    """Requirement 1 & Guardrail: app/core/consent.py must not import textual or app.ui."""
    consent_path = (
        Path(__file__).resolve().parent.parent / "app" / "core" / "consent.py"
    )
    tree = ast.parse(consent_path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert not alias.name.startswith("textual")
                assert not alias.name.startswith("app.ui")
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            assert not mod.startswith("textual")
            assert not mod.startswith("app.ui")


@pytest.mark.parametrize(
    ("settings", "expected"),
    [
        (None, False),
        (SimpleNamespace(AI_CONSENT_GRANTED=None), False),
        (SimpleNamespace(AI_CONSENT_GRANTED=False), False),
        (SimpleNamespace(AI_CONSENT_GRANTED=1), False),
        (SimpleNamespace(AI_CONSENT_GRANTED="true"), False),
        (MagicMock(), False),
        (SimpleNamespace(AI_CONSENT_GRANTED=True), True),
    ],
)
def test_is_ai_consent_granted_is_strict_fail_closed(
    settings: object, expected: bool
) -> None:
    """Requirement 1: Strict fail-closed predicate requires AI_CONSENT_GRANTED is True."""
    assert is_ai_consent_granted(settings) is expected


@pytest.mark.parametrize("consent_value", [False, None])
def test_shared_model_registry_loaders_blocked_without_consent(
    consent_value: bool | None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Requirement 2: All 5 SharedModelRegistry loaders return safe disabled values without loading ML."""
    SharedModelRegistry._instance = None
    registry = SharedModelRegistry.get_instance()
    settings = SimpleNamespace(AI_CONSENT_GRANTED=consent_value, MODEL_THREADS=2)
    registry.bind_settings(settings)

    mock_ort = MagicMock()
    mock_easyocr = MagicMock()
    mock_transformers = MagicMock()
    monkeypatch.setitem(sys.modules, "onnxruntime", mock_ort)
    monkeypatch.setitem(sys.modules, "easyocr", mock_easyocr)
    monkeypatch.setitem(sys.modules, "transformers", mock_transformers)

    with (
        patch("app.core.jev_classifier.JevClassifierEngine") as mock_jev,
        patch("app.core.offline_loader.Florence2VisualProcessor") as mock_florence,
    ):
        assert registry.get_onnx_session(str(tmp_path / "model.onnx")) is None
        assert registry.get_ocr_reader(settings=settings) is None
        assert registry.get_generative_model(str(tmp_path)) == (None, None, None)
        assert registry.get_jev_classifier() is None
        assert registry.get_florence_processor() is None

        mock_ort.InferenceSession.assert_not_called()
        mock_easyocr.Reader.assert_not_called()
        mock_transformers.AutoTokenizer.from_pretrained.assert_not_called()
        mock_jev.assert_not_called()
        mock_florence.assert_not_called()

    registry.clear_cached_settings()


@pytest.mark.parametrize("new_consent", [False, None])
def test_shared_model_registry_rebind_settings_unloads_when_not_true(
    new_consent: bool | None,
) -> None:
    """Requirement 3: rebind_settings unloads models whenever AI_CONSENT_GRANTED is not True."""
    SharedModelRegistry._instance = None
    registry = SharedModelRegistry.get_instance()
    registry._models["onnx_dummy"] = MagicMock()
    registry._models["jev_classifier"] = MagicMock()

    registry.rebind_settings(SimpleNamespace(AI_CONSENT_GRANTED=new_consent))
    assert registry._models == {}

    # Also verify None settings object unloads models
    registry._models["onnx_dummy"] = MagicMock()
    registry.rebind_settings(None)
    assert registry._models == {}


@pytest.mark.parametrize("consent_value", [False, None])
def test_vision_pdf_image_audio_extractors_blocked_without_consent(
    consent_value: bool | None, tmp_path: Path
) -> None:
    """Requirement 4: Extractors skip Florence-2, EasyOCR, FFmpeg, and Whisper when consent is False/None."""
    settings = SimpleNamespace(
        AI_CONSENT_GRANTED=consent_value,
        VISION_ENGINE="florence-2",
        PDF_TEXT_DENSITY_THRESHOLD=50,
    )

    # 1. extract_text_from_image skips Florence-2 and EasyOCR
    img = Image.new("RGB", (64, 64), color="white")
    with (
        patch("app.core.extractor_strategies.get_ocr_reader") as mock_ocr,
        patch("app.core.shared_registry.SharedModelRegistry.get_instance") as mock_reg,
    ):
        assert extract_text_from_image(img, settings=settings) == ""
        mock_ocr.assert_not_called()
        mock_reg.assert_not_called()

    # 2. ImageExtractor skips vision models and returns consent-required status
    img_path = tmp_path / "sample.png"
    img.save(img_path)
    with patch("app.core.extractor_strategies.extract_text_from_image") as mock_ext_img:
        res = ImageExtractor().extract(str(img_path), settings=settings)
        assert res == "[STATUS:ERROR: AI Consent Required]"
        mock_ext_img.assert_not_called()

    # 3. PdfExtractor preserves embedded text and skips OCR fallback stages
    pdf_path = tmp_path / "short_embedded.pdf"
    pdf_path.write_bytes(_make_pdf_bytes("Short Header"))
    pdf_extractor = PdfExtractor()
    with (
        patch.object(pdf_extractor, "_rasterize_page_to_pil") as mock_rast,
        patch("app.core.extractor_strategies.extract_text_from_image") as mock_ocr_img,
    ):
        extracted = pdf_extractor.extract(str(pdf_path), settings=settings)
        assert "Short Header" in extracted
        mock_rast.assert_not_called()
        mock_ocr_img.assert_not_called()

        # Direct _ocr_rasterized_page call also fails closed
        page_text, status = pdf_extractor._ocr_rasterized_page(
            str(pdf_path), 0, 1, "Short Header", settings, None
        )
        assert page_text == "Short Header"
        assert status == "STANDARD"
        mock_rast.assert_not_called()

    # 4. AudioExtractor skips FFmpeg and Whisper subprocesses
    mp3_path = tmp_path / "clip.mp3"
    mp3_path.write_bytes(b"fake-mp3-data")
    with (
        patch("app.core.env_helper.run_background_process") as mock_run,
        patch("app.core.env_helper.spawn_background_process") as mock_spawn,
    ):
        audio_res = AudioExtractor().extract(str(mp3_path), settings=settings)
        assert audio_res == "[STATUS:ERROR: AI Consent Required]"
        mock_run.assert_not_called()
        mock_spawn.assert_not_called()


def test_audio_extractor_refuses_whisper_without_local_weights_even_when_unsandboxed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Requirement 5: AudioExtractor refuses Whisper execution when local weights are missing."""
    wav_file = tmp_path / "voice.wav"
    wav_file.write_bytes(b"")  # 0-byte dummy WAV passes is_compliant_wav

    empty_cache = tmp_path / "empty_cache"
    empty_cache.mkdir()
    monkeypatch.setenv("XDG_CACHE_HOME", str(empty_cache))
    monkeypatch.delenv("WHISPER_MODEL_DIR", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))

    settings = SimpleNamespace(
        AI_CONSENT_GRANTED=True,
        WHISPER_CMD="whisper",
        AUDIO_GPU_ENABLED=False,
    )

    with (
        patch("app.core.env_helper.SANDBOX_SUPPORTED", False),
        patch("app.core.env_helper.spawn_background_process") as mock_spawn,
    ):
        res = AudioExtractor().extract(str(wav_file), settings=settings)

    assert "Offline Whisper model weights not found" in res
    mock_spawn.assert_not_called()


def test_audio_extractor_passes_model_dir_and_offline_env_to_whisper(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Requirement 5: AudioExtractor passes --model_dir and offline env vars when local weights exist."""
    wav_file = tmp_path / "voice.wav"
    wav_file.write_bytes(b"")

    whisper_dir = tmp_path / "local_cache" / "whisper"
    whisper_dir.mkdir(parents=True)
    (whisper_dir / "base.pt").write_bytes(b"local-whisper-weights")
    monkeypatch.setenv("WHISPER_MODEL_DIR", str(whisper_dir))

    settings = SimpleNamespace(
        AI_CONSENT_GRANTED=True,
        WHISPER_CMD="whisper",
        AUDIO_GPU_ENABLED=False,
    )

    mock_proc = MagicMock()
    mock_proc.stdout.readline.side_effect = ["Transcribed local audio\n", ""]
    mock_proc.returncode = 0

    with (
        patch("app.core.env_helper.SANDBOX_SUPPORTED", False),
        patch(
            "app.core.env_helper.spawn_background_process", return_value=mock_proc
        ) as mock_spawn,
    ):
        res = AudioExtractor().extract(str(wav_file), settings=settings)

    assert "Transcribed local audio" in res
    mock_spawn.assert_called_once()
    cmd = mock_spawn.call_args.args[0]
    env = mock_spawn.call_args.kwargs["env"]
    assert "--model_dir" in cmd
    idx = cmd.index("--model_dir")
    assert cmd[idx + 1] == str(whisper_dir)
    assert env["HF_HUB_OFFLINE"] == "1"
    assert env["TRANSFORMERS_OFFLINE"] == "1"
    assert env["HF_DATASETS_OFFLINE"] == "1"
    assert env["WHISPER_CACHE_DIR"] == str(whisper_dir)
    assert env["XDG_CACHE_HOME"] == str(whisper_dir.parent)


def test_check_ai_status_returns_unhealthy_for_false_and_none() -> None:
    """Requirement 6: check_ai_status returns (False, ...) for both False and None consent."""
    healthy_false, msg_false = check_ai_status(
        SimpleNamespace(AI_CONSENT_GRANTED=False)
    )
    assert healthy_false is False
    assert msg_false is not None
    assert "revoked" in msg_false.lower()

    healthy_none, msg_none = check_ai_status(SimpleNamespace(AI_CONSENT_GRANTED=None))
    assert healthy_none is False
    assert msg_none is not None
    assert "consent" in msg_none.lower()

    healthy_missing, msg_missing = check_ai_status(None)
    assert healthy_missing is False
    assert msg_missing is not None
    assert "consent" in msg_missing.lower()


def test_cli_decline_ai_consent_revokes_scrubs_and_purges_while_transient_overrides_preserve_weights(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Requirement 9 & Guardrail: --decline-ai-consent performs full sync revocation; transient flags preserve disk weights."""
    model_dir = tmp_path / "models"
    model_dir.mkdir()
    weight_file = model_dir / "model.onnx"
    weight_file.write_bytes(b"onnx-weights-data")

    monkeypatch.setattr(
        "app.core.downloader.resolve_default_model_dir", lambda: str(model_dir)
    )
    monkeypatch.setattr("app.core.downloader.is_readonly_bundle_dir", lambda _d: False)

    # 1. Transient SORTIFY_AI_CONSENT=0 blocks runtime ML without deleting disk weights
    settings_env = AppSettings(filepath=str(tmp_path / "settings_env.json"))
    settings_env.AI_CONSENT_GRANTED = True
    parser = build_parser()
    with patch.dict(os.environ, {"SORTIFY_AI_CONSENT": "0"}):
        apply_global_cli_flags(settings_env, parser.parse_args([]))
    assert settings_env.AI_CONSENT_GRANTED is False
    assert weight_file.exists()

    # 2. Transient --skip-wizard defaults unconfigured consent to False without deleting disk weights
    settings_skip = AppSettings(filepath=str(tmp_path / "settings_skip.json"))
    settings_skip._settings_model.AI_CONSENT_GRANTED = None
    apply_global_cli_flags(settings_skip, parser.parse_args(["--skip-wizard"]))
    assert settings_skip.AI_CONSENT_GRANTED is False
    assert weight_file.exists()

    # 3. Explicit --decline-ai-consent disables AI_ASSISTED_NAMING, unloads models, scrubs SQLite vectors, and purges weights
    settings_decline = AppSettings(filepath=str(tmp_path / "settings_decline.json"))
    settings_decline.AI_CONSENT_GRANTED = True
    settings_decline.AI_ASSISTED_NAMING = True

    db_path = tmp_path / "autosorter.db"
    worker = DBWorker()
    try:
        db = Database(db_path, worker)
        db.upsert_document_vectors(str(tmp_path), [("doc.txt", [0.25] * 64)])
        assert db.get_document_vectors_count() == 1

        registry = SharedModelRegistry.get_instance()
        registry._models["onnx_test"] = MagicMock()

        with patch.object(DownloadManager, "cancel_download") as mock_cancel:
            apply_global_cli_flags(
                settings_decline, parser.parse_args(["--decline-ai-consent", "--yes"])
            )

        mock_cancel.assert_called()
        assert settings_decline.AI_CONSENT_GRANTED is False
        assert settings_decline.AI_ASSISTED_NAMING is False
        assert registry._models == {}
        assert db.get_document_vectors_count() == 0
        assert not weight_file.exists()
    finally:
        worker.stop()


def test_readonly_bundle_preserved_while_vectors_and_models_scrubbed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Guardrail: Read-only packaged model bundles are not deleted, while vectors/models/downloads still clean up."""
    ro_dir = tmp_path / "readonly_bundle"
    ro_dir.mkdir()
    ro_weight = ro_dir / "model.onnx"
    ro_weight.write_bytes(b"bundled-weights")

    monkeypatch.setattr(
        "app.core.downloader.resolve_default_model_dir", lambda: str(ro_dir)
    )
    monkeypatch.setattr("app.core.downloader.is_readonly_bundle_dir", lambda _d: True)

    db_path = tmp_path / "readonly_test.db"
    worker = DBWorker()
    try:
        db = Database(db_path, worker)
        db.upsert_document_vectors(str(tmp_path), [("doc.txt", [0.5] * 64)])
        assert db.get_document_vectors_count() == 1

        registry = SharedModelRegistry.get_instance()
        registry._models["onnx_ro"] = MagicMock()

        with patch.object(DownloadManager, "cancel_download") as mock_cancel:
            result = scrub_and_purge_ai_artifacts(db=db, async_purge=False)

        mock_cancel.assert_called_once()
        assert result.readonly_bundle is True
        assert result.cache_purged is False
        assert result.unloaded_models is True
        assert result.scrubbed_vectors is True
        assert registry._models == {}
        assert db.get_document_vectors_count() == 0
        assert ro_weight.exists()
    finally:
        worker.stop()


def test_wizard_modal_action_finish_decline_runs_core_revocation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Requirement 9: Declining consent in WizardModal.action_finish disables naming, scrubs vectors, and purges caches."""
    model_dir = tmp_path / "wizard_models"
    model_dir.mkdir()
    weight_file = model_dir / "model.onnx"
    weight_file.write_bytes(b"wizard-onnx-weights")

    monkeypatch.setattr(
        "app.core.downloader.resolve_default_model_dir", lambda: str(model_dir)
    )
    monkeypatch.setattr("app.core.downloader.is_readonly_bundle_dir", lambda _d: False)

    workspace = tmp_path / "workspace"
    workspace.mkdir()

    settings = AppSettings(filepath=str(tmp_path / "wizard_settings.json"))
    settings.AI_CONSENT_GRANTED = True
    settings.AI_ASSISTED_NAMING = True

    db_path = tmp_path / "wizard.db"
    worker = DBWorker()
    try:
        db = Database(db_path, worker)
        db.upsert_document_vectors(str(workspace), [("doc1.txt", [0.1] * 64)])
        assert db.get_document_vectors_count() == 1

        registry = SharedModelRegistry.get_instance()
        registry._models["onnx_wizard"] = MagicMock()

        async def _run() -> None:
            app = AutoSorterTUI(
                settings=settings, base_dir=str(workspace), skip_wizard=True, db=db
            )
            async with app.run_test(size=(120, 40)) as pilot:
                modal = WizardModal(settings=settings)
                app.push_screen(modal)
                await pilot.pause(0.1)

                modal.query_one("#input-dir", Input).value = str(workspace)
                modal.query_one("#switch-consent", Switch).value = False
                await pilot.pause(0.05)

                with patch.object(DownloadManager, "delete_model_async") as mock_delete:
                    from tests.conftest import settle_tui

                    modal.action_finish()
                    await settle_tui(app, pilot)
                    # ConsentRevocationModal must prompt before deleting anything
                    from textual.widgets import Button

                    from app.ui.modals.settings import ConsentRevocationModal

                    assert isinstance(app.screen, ConsentRevocationModal)
                    mock_delete.assert_not_called()
                    app.screen.query_one("#btn-confirm-revoke", Button).press()
                    await settle_tui(app, pilot)
                    mock_delete.assert_called_once()

        asyncio.run(_run())

        assert settings.AI_CONSENT_GRANTED is False
        assert settings.AI_ASSISTED_NAMING is False
        assert registry._models == {}
        assert db.get_document_vectors_count() == 0
    finally:
        worker.stop()


def test_model_remove_and_delete_local_bundle_scrub_sqlite_vectors(
    tmp_path: Path,
) -> None:
    """Requirement 10: smart-autosorter model remove and remove_local_model_bundle scrub SQLite document vectors."""
    model_dir = tmp_path / "managed_model"
    model_dir.mkdir()
    weight_file = model_dir / "model.onnx"
    weight_file.write_bytes(b"onnx-weights")

    db_path = tmp_path / "model_remove.db"
    worker = DBWorker()
    try:
        db = Database(db_path, worker)
        db.upsert_document_vectors(str(tmp_path), [("a.txt", [0.2] * 64)])
        assert db.get_document_vectors_count() == 1

        # Direct _delete_local_model_bundle_sync via remove_local_model_bundle
        res = remove_local_model_bundle(model_dir=str(model_dir))
        assert res["removed"] is True
        assert not weight_file.exists()
        assert db.get_document_vectors_count() == 0

        # Re-populate vectors and weights, then run CLI `model remove --yes`
        model_dir.mkdir(exist_ok=True)
        weight_file.write_bytes(b"onnx-weights-2")
        db.upsert_document_vectors(str(tmp_path), [("b.txt", [0.3] * 64)])
        assert db.get_document_vectors_count() == 1

        settings = AppSettings(filepath=str(tmp_path / "cli_model_settings.json"))
        args = build_parser().parse_args(
            [
                "model",
                "remove",
                "--model-dir",
                str(model_dir),
                "--yes",
                "--json",
                "--quiet",
            ]
        )
        with pytest.raises(SystemExit) as exc_info:
            handle_model_command(args, settings)
        assert exc_info.value.code == 0
        assert not weight_file.exists()
        assert db.get_document_vectors_count() == 0
    finally:
        worker.stop()


def test_revoke_ai_consent_core_sync_callback_invoked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Requirement 7: revoke_ai_consent_core supports synchronous cache purge and callback."""
    model_dir = tmp_path / "sync_purge_model"
    model_dir.mkdir()
    weight_file = model_dir / "model.onnx"
    weight_file.write_bytes(b"sync-weights")

    monkeypatch.setattr(
        "app.core.downloader.resolve_default_model_dir", lambda: str(model_dir)
    )
    monkeypatch.setattr("app.core.downloader.is_readonly_bundle_dir", lambda _d: False)

    settings = AppSettings(filepath=str(tmp_path / "sync_settings.json"))
    settings.AI_CONSENT_GRANTED = True
    settings.AI_ASSISTED_NAMING = True

    done_events: list[tuple[bool, Exception | None]] = []
    result = revoke_ai_consent_core(
        settings,
        async_purge=False,
        on_purge_done=lambda ok, err: done_events.append((ok, err)),
    )

    assert settings.AI_CONSENT_GRANTED is False
    assert settings.AI_ASSISTED_NAMING is False
    assert result.cache_purged is True
    assert result.readonly_bundle is False
    assert not weight_file.exists()
    assert done_events == [(True, None)]


@pytest.mark.parametrize("consent_value", [False, None])
def test_generative_naming_strategy_blocks_gguf_and_prompts_without_consent(
    consent_value: bool | None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """GenerativeNamingStrategy must block path discovery, GGUF spawn, and prompt execution when consent is not True."""
    import json
    import struct

    from app.core.analyzer_strategies import GenerativeNamingStrategy

    gguf_file = tmp_path / "local_model.gguf"
    gguf_file.write_bytes(b"GGUF" + struct.pack("<IQQ", 3, 1, 2) + b"weights")
    monkeypatch.setenv("GENERATIVE_NAMING_PATH", str(gguf_file))

    registry = SharedModelRegistry.get_instance()
    registry.bind_settings(
        SimpleNamespace(AI_CONSENT_GRANTED=consent_value, MODEL_THREADS=2)
    )

    strategy = GenerativeNamingStrategy()
    # 1. _refresh_implicit_model_path refuses to resolve GENERATIVE_NAMING_PATH
    strategy._refresh_implicit_model_path()
    assert strategy.model_path is None

    # 2. _init_model spawns zero GGUF worker processes even with explicit model_path
    explicit_strategy = GenerativeNamingStrategy(model_path=str(gguf_file))
    with (
        patch("app.core.analyzer_strategies.multiprocessing.Process") as mock_proc_cls,
        patch.object(
            registry, "get_generative_model", wraps=registry.get_generative_model
        ) as mock_get_gen,
    ):
        explicit_strategy._init_model()
        mock_proc_cls.assert_not_called()
        mock_get_gen.assert_not_called()
        assert explicit_strategy._gguf_active is False
        assert explicit_strategy._gguf_process is None
        assert explicit_strategy._generator is None

    # 3. _run_prompt tears down any pre-existing worker/generator and returns empty string
    fake_proc = MagicMock()
    fake_proc.is_alive.return_value = False
    explicit_strategy._gguf_active = True
    explicit_strategy._gguf_process = fake_proc
    explicit_strategy._generator = MagicMock()

    output = explicit_strategy._run_prompt("Name this folder", 15)
    assert output == ""
    fake_proc.terminate.assert_called_once()
    assert explicit_strategy._gguf_active is False
    assert explicit_strategy._gguf_process is None
    assert explicit_strategy._generator is None

    # 4. generator property returns None and clears cached generator
    explicit_strategy._generator = MagicMock()
    assert explicit_strategy.generator is None
    assert explicit_strategy._generator is None

    # 5. _get_cluster_keywords falls back deterministically to keyword naming
    folder = explicit_strategy._get_cluster_keywords(
        [
            "Quarterly tax invoice report 2026",
            "Annual tax invoice summary 2026",
        ]
    )
    assert isinstance(folder, str) and len(folder) >= 2
    assert json.dumps(folder)  # valid non-empty string

    registry.clear_cached_settings()


def test_revoke_ai_consent_core_tears_down_clustering_registry_gguf_worker_and_generator(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """revoke_ai_consent_core terminates active GGUF workers and clears _generator in clustering_registry."""
    from app.core.analyzer_strategies import (
        GenerativeNamingStrategy,
        clustering_registry,
    )

    model_dir = tmp_path / "revoke_cluster_model"
    model_dir.mkdir()
    monkeypatch.setattr(
        "app.core.downloader.resolve_default_model_dir", lambda: str(model_dir)
    )
    monkeypatch.setattr("app.core.downloader.is_readonly_bundle_dir", lambda _d: True)

    clustering_registry.reset()
    try:
        strategy = clustering_registry.get_strategy("generative")
        assert isinstance(strategy, GenerativeNamingStrategy)

        fake_proc = MagicMock()
        fake_proc.is_alive.return_value = False
        strategy._gguf_active = True
        strategy._gguf_process = fake_proc
        strategy._generator = MagicMock()

        settings = AppSettings(filepath=str(tmp_path / "revoke_cluster_settings.json"))
        settings.AI_CONSENT_GRANTED = True
        settings.AI_ASSISTED_NAMING = True

        revoke_ai_consent_core(settings, async_purge=False)

        assert fake_proc.terminate.call_count >= 1
        assert strategy._gguf_process is None
        assert strategy._gguf_active is False
        assert strategy._generator is None
    finally:
        clustering_registry.reset()


def test_shared_model_registry_unload_model_generative_naming_tears_down_clustering_strategy() -> (
    None
):
    """unload_model('generative_naming') tears down cached clustering_registry generative worker and _generator."""
    from app.core.analyzer_strategies import (
        GenerativeNamingStrategy,
        clustering_registry,
    )

    clustering_registry.reset()
    try:
        strategy = clustering_registry.get_strategy("generative")
        assert isinstance(strategy, GenerativeNamingStrategy)

        fake_proc = MagicMock()
        fake_proc.is_alive.return_value = False
        strategy._gguf_active = True
        strategy._gguf_process = fake_proc
        strategy._generator = MagicMock()

        registry = SharedModelRegistry.get_instance()
        assert registry.unload_model("generative_naming") is True
        fake_proc.terminate.assert_called_once()
        assert strategy._gguf_process is None
        assert strategy._gguf_active is False
        assert strategy._generator is None
        # Second unload with no active state returns False
        assert registry.unload_model("generative_naming") is False
    finally:
        clustering_registry.reset()


def test_app_settings_load_notifies_observers_on_changed_keys(tmp_path: Path) -> None:
    """AppSettings.load fires registered observers when reloaded values change on disk."""
    import json

    settings_path = tmp_path / "reload_observer_settings.json"
    settings = AppSettings(filepath=str(settings_path))
    settings.AI_CONSENT_GRANTED = True
    settings.flush()

    observed: list[tuple[str, object]] = []

    def _on_consent(key: str, val: object) -> None:
        observed.append((key, val))

    AppSettings.add_observer("AI_CONSENT_GRANTED", _on_consent)
    try:
        # Unchanged reload should not fire observer
        settings.load()
        assert observed == []

        # Disk edit revoking consent must fire observer
        raw = json.loads(settings_path.read_text(encoding="utf-8"))
        raw["AI_CONSENT_GRANTED"] = False
        settings_path.write_text(json.dumps(raw), encoding="utf-8")

        settings.load()
        assert observed == [("AI_CONSENT_GRANTED", False)]
        assert settings.AI_CONSENT_GRANTED is False
    finally:
        AppSettings.remove_observer("AI_CONSENT_GRANTED", _on_consent)


def test_daemon_reload_settings_locked_revokes_consent_unloads_models_and_resets_session(
    tmp_path: Path,
) -> None:
    """ContinuousWatchdogDaemon._reload_settings_locked notifies observers, unloads models/workers, and resets _app_session."""
    import json

    from app.core.analyzer_strategies import (
        GenerativeNamingStrategy,
        clustering_registry,
    )
    from app.core.daemon import ContinuousWatchdogDaemon

    settings_path = tmp_path / "daemon_settings.json"
    watch_dir = tmp_path / "watch"
    watch_dir.mkdir()

    settings = AppSettings(filepath=str(settings_path))
    settings.AI_CONSENT_GRANTED = True
    settings.flush()

    registry = SharedModelRegistry.get_instance()
    registry.bind_settings(settings)
    registry._models["onnx_dummy"] = MagicMock()

    clustering_registry.reset()
    strategy = clustering_registry.get_strategy("generative")
    assert isinstance(strategy, GenerativeNamingStrategy)
    fake_proc = MagicMock()
    fake_proc.is_alive.return_value = False
    strategy._gguf_active = True
    strategy._gguf_process = fake_proc
    strategy._generator = MagicMock()

    daemon = ContinuousWatchdogDaemon(settings, base_dir=str(watch_dir))
    fake_session = MagicMock()
    daemon._app_session = fake_session

    observed: list[tuple[str, object]] = []

    def _on_consent(key: str, val: object) -> None:
        observed.append((key, val))

    AppSettings.add_observer("AI_CONSENT_GRANTED", _on_consent)
    try:
        raw = json.loads(settings_path.read_text(encoding="utf-8"))
        raw["AI_CONSENT_GRANTED"] = False
        settings_path.write_text(json.dumps(raw), encoding="utf-8")

        with daemon._settings_reload_lock:
            daemon._reload_settings_locked()

        assert observed == [("AI_CONSENT_GRANTED", False)]
        assert settings.AI_CONSENT_GRANTED is False
        assert registry._models == {}
        assert registry._cached_settings is settings
        assert fake_proc.terminate.call_count >= 1
        assert strategy._gguf_process is None
        assert strategy._gguf_active is False
        assert strategy._generator is None
        assert daemon._app_session is None
        fake_session.close.assert_called_once()
    finally:
        AppSettings.remove_observer("AI_CONSENT_GRANTED", _on_consent)
        clustering_registry.reset()
        registry.clear_cached_settings()
