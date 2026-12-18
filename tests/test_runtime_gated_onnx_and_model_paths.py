"""Tests for runtime-gated ONNX downloads and persisted model path settings."""

from __future__ import annotations

import asyncio
import hashlib
import json
import stat
import struct
import sys
import types
from pathlib import Path
from unittest.mock import patch

import pytest
from pydantic import ValidationError
from textual.widgets import Button, Checkbox, Input, Label, Static, Switch

from app.cli.model_cli import (
    handle_model_command,
    maybe_provision_model_for_cli_consent,
)
from app.config import AppSettings, Settings, get_app_dir
from app.core.downloader import (
    _VERIFICATION_CACHE,
    DownloadManager,
    get_ai_runtime_state,
    inspect_generative_runtime_state,
)
from app.core.model_registry import (
    inspect_easyocr_runtime_state,
    inspect_whisper_runtime_state,
    resolve_easyocr_model_dir,
)
from app.core.shared_registry import SharedModelRegistry
from app.main import build_parser
from app.ui.modals.models import ModelManagerModal
from app.ui.modals.wizard import WizardModal
from app.ui.tui import AutoSorterTUI

pytestmark = pytest.mark.xdist_group(name="tui_onboarding_models")


def _write_valid_gguf(path: Path, version: int = 3) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"GGUF" + struct.pack("<IQQ", version, 1, 2) + b"custom-gguf")
    return path


def _make_executable(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


def _populate_verified_onnx_bundle(model_dir: Path) -> None:
    model_dir.mkdir(parents=True, exist_ok=True)
    payloads = {
        "model.onnx": b"onnx-weights-bytes",
        "config.json": b'{"model_type": "bert"}',
        "tokenizer.json": b'{"version": "1.0"}',
        "tokenizer_config.json": b'{"do_lower_case": true}',
        "special_tokens_map.json": b'{"cls_token": "[CLS]"}',
        "vocab.txt": b"[PAD]\n[CLS]\n",
        "version.txt": b"1.0.0",
    }
    hashes = {k: hashlib.sha256(v).hexdigest() for k, v in payloads.items()}
    for fname, data in payloads.items():
        (model_dir / fname).write_bytes(data)
    SharedModelRegistry.get_instance().register_expected_hashes(
        "model_download", hashes
    )
    _VERIFICATION_CACHE.clear()


@pytest.fixture(autouse=True)
def _isolate_env(isolated_app_dir: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("GENERATIVE_NAMING_PATH", raising=False)
    monkeypatch.delenv("EASYOCR_MODULE_PATH", raising=False)
    DownloadManager.reset_instance()
    _VERIFICATION_CACHE.clear()
    yield
    DownloadManager.reset_instance()
    _VERIFICATION_CACHE.clear()


# ---------------------------------------------------------------------------
# Requirement 1: WizardModal runtime gating & settings forwarding
# ---------------------------------------------------------------------------


def test_wizard_skips_download_without_onnxruntime_and_shows_install_guidance(
    tmp_path: Path,
) -> None:
    """When onnxruntime is absent, WizardModal skips background download and shows [AI: Fallback] + smart-autosorter[ml]."""
    workspace = tmp_path / "ws"
    workspace.mkdir()
    settings = AppSettings(filepath=str(tmp_path / "settings.json"))

    async def _run() -> None:
        app = AutoSorterTUI(
            settings=settings, base_dir=str(workspace), skip_wizard=True
        )
        async with app.run_test(size=(100, 32)) as pilot:
            with patch(
                "app.core.downloader.is_onnxruntime_available", return_value=False
            ):
                modal = WizardModal(settings, current_dir=str(workspace))
                app.push_screen(modal)
                await pilot.pause(0.05)
                await app.workers.wait_for_complete()
                await pilot.pause()

                modal.query_one("#switch-consent", Switch).value = True
                await pilot.pause(0.05)
                await app.workers.wait_for_complete()
                await pilot.pause()

                status_text = str(
                    modal.query_one("#lbl-wizard-model-status", Label).render()
                )
                assert "[AI: Fallback]" in status_text
                assert "smart-autosorter[ml]" in status_text
                assert "skipping" in status_text.lower()

                dm = DownloadManager.get_instance()
                with (
                    patch.object(dm, "start_download") as mock_start,
                    patch.object(app, "action_scan_directory"),
                ):
                    modal.query_one("#btn-finish", Button).press()
                    await pilot.pause(0.1)
                    mock_start.assert_not_called()

                assert settings.AI_CONSENT_GRANTED is True
                assert any(
                    "smart-autosorter[ml]" in a["message"] for a in modal.announcements
                )

    asyncio.run(_run())


def test_wizard_passes_settings_to_start_download_when_onnxruntime_present(
    tmp_path: Path,
) -> None:
    """When onnxruntime is present, WizardModal.action_finish passes settings=self.settings to DownloadManager.start_download."""
    workspace = tmp_path / "ws"
    workspace.mkdir()
    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    settings.TRUSTED_MODEL_HOSTS = ["models.corp.internal"]
    settings.SECURITY_ADVISORY_FALLBACK_POLICY = "permissive"

    async def _run() -> None:
        app = AutoSorterTUI(
            settings=settings, base_dir=str(workspace), skip_wizard=True
        )
        async with app.run_test(size=(100, 32)) as pilot:
            with patch(
                "app.core.downloader.is_onnxruntime_available", return_value=True
            ):
                modal = WizardModal(settings, current_dir=str(workspace))
                app.push_screen(modal)
                await pilot.pause(0.05)
                await app.workers.wait_for_complete()
                await pilot.pause()

                modal.query_one("#switch-consent", Switch).value = True
                await pilot.pause(0.05)
                await app.workers.wait_for_complete()
                await pilot.pause()

                dm = DownloadManager.get_instance()
                with (
                    patch.object(dm, "start_download") as mock_start,
                    patch.object(app, "action_scan_directory"),
                ):
                    modal.query_one("#btn-finish", Button).press()
                    await pilot.pause(0.1)
                    mock_start.assert_called_once()
                    assert mock_start.call_args.kwargs["settings"] is settings

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# Requirement 2: CLI runtime gating & --prefetch-without-runtime
# ---------------------------------------------------------------------------


def test_cli_model_download_skips_without_onnxruntime_unless_prefetch_flag(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """`smart-autosorter model download` skips without onnxruntime and downloads only with --prefetch-without-runtime."""
    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    settings.AI_CONSENT_GRANTED = True
    parser = build_parser()

    with (
        patch("app.cli.model_cli.is_onnxruntime_available", return_value=False),
        patch("app.cli.model_cli.provision_model_cli") as mock_prov,
    ):
        # Human output: exits 0, skips download, prints install guidance
        args_human = parser.parse_args(["model", "download"])
        with pytest.raises(SystemExit) as exc_human:
            handle_model_command(args_human, settings)
        assert exc_human.value.code == 0
        mock_prov.assert_not_called()
        captured_human = capsys.readouterr()
        assert "smart-autosorter[ml]" in captured_human.err
        assert "--prefetch-without-runtime" in captured_human.err

        # JSON output: exits 0 with structured skipped payload
        args_json = parser.parse_args(["model", "download", "--json"])
        with pytest.raises(SystemExit) as exc_json:
            handle_model_command(args_json, settings)
        assert exc_json.value.code == 0
        mock_prov.assert_not_called()
        payload = json.loads(capsys.readouterr().out)
        assert payload["status"] == "skipped"
        assert payload["downloaded"] is False
        assert payload["onnxruntime_available"] is False

        # Explicit --prefetch-without-runtime allows download
        mock_prov.return_value = {
            "status": "verified",
            "downloaded": True,
            "verified": True,
            "model_dir": str(tmp_path / "model"),
        }
        args_prefetch = parser.parse_args(
            ["model", "download", "--prefetch-without-runtime", "--json"]
        )
        with pytest.raises(SystemExit) as exc_prefetch:
            handle_model_command(args_prefetch, settings)
        assert exc_prefetch.value.code == 0
        mock_prov.assert_called_once()
        prefetch_out = json.loads(capsys.readouterr().out)
        assert prefetch_out["downloaded"] is True


def test_cli_consent_provisioning_skips_without_onnxruntime_unless_prefetch(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """`sort --accept-ai-consent` skips ONNX download without onnxruntime unless --prefetch-without-runtime is passed."""
    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    parser = build_parser()

    with (
        patch("app.cli.model_cli.is_onnxruntime_available", return_value=False),
        patch("app.core.downloader.provision_model_cli") as mock_prov,
    ):
        args_skip = parser.parse_args(["sort", str(tmp_path), "--accept-ai-consent"])
        maybe_provision_model_for_cli_consent(args_skip, settings)
        mock_prov.assert_not_called()
        err = capsys.readouterr().err
        assert "smart-autosorter[ml]" in err

        args_prefetch = parser.parse_args(
            [
                "sort",
                str(tmp_path),
                "--accept-ai-consent",
                "--prefetch-without-runtime",
            ]
        )
        maybe_provision_model_for_cli_consent(args_prefetch, settings)
        mock_prov.assert_called_once()


# ---------------------------------------------------------------------------
# Requirements 3 & 4: ModelManagerModal focus, AI consent toggle & gating
# ---------------------------------------------------------------------------


def test_model_manager_initial_focus_consent_toggle_and_download_gating(
    tmp_path: Path,
) -> None:
    """ModelManagerModal focuses AI Consent switch, toggles consent to reach [AI: Active], and gates downloads."""
    settings_path = str(tmp_path / "settings.json")
    settings = AppSettings(filepath=settings_path)
    settings.AI_CONSENT_GRANTED = False

    async def _run() -> None:
        app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path), skip_wizard=True)
        async with app.run_test(size=(100, 34)) as pilot:
            with patch(
                "app.core.downloader.is_onnxruntime_available", return_value=False
            ):
                app.action_open_model_manager()
                await pilot.pause(0.1)
                modal = app.screen
                assert isinstance(modal, ModelManagerModal)

                # Initial focus lands on #switch-ai-consent, NOT #input-proxy
                sw_consent = modal.query_one("#switch-ai-consent", Switch)
                assert modal.focused is sw_consent
                assert modal.focused is not modal.query_one("#input-proxy", Input)

                # Attempting Start/Retry while consent is False blocks download
                with patch.object(DownloadManager, "start_download") as mock_start:
                    modal.action_start_download()
                    await pilot.pause(0.05)
                    mock_start.assert_not_called()
                    assert (
                        "consent"
                        in str(
                            modal.query_one("#lbl-progress-status", Label).content
                        ).lower()
                    )

                    modal.action_retry_download()
                    await pilot.pause(0.05)
                    mock_start.assert_not_called()

                # Enable consent inside the modal -> staged in memory until saved or download launches
                sw_consent.value = True
                await pilot.pause(0.05)
                assert settings.AI_CONSENT_GRANTED is False

                # Without onnxruntime and without prefetch checkbox -> still blocked
                with patch.object(DownloadManager, "start_download") as mock_start:
                    modal.action_start_download()
                    await pilot.pause(0.05)
                    mock_start.assert_not_called()
                    assert "smart-autosorter[ml]" in str(
                        modal.query_one("#lbl-progress-status", Label).content
                    )

                # Checking prefetch override commits staged consent and allows download without onnxruntime
                chk_prefetch = modal.query_one(
                    "#chk-prefetch-without-runtime", Checkbox
                )
                assert chk_prefetch.display is True
                chk_prefetch.value = True
                await pilot.pause(0.05)
                with patch.object(DownloadManager, "start_download") as mock_start:
                    modal.action_start_download()
                    await pilot.pause(0.05)
                    mock_start.assert_called_once()
                    assert settings.AI_CONSENT_GRANTED is True
                    assert (
                        AppSettings(filepath=settings_path).AI_CONSENT_GRANTED is True
                    )

            # With verified weights + onnxruntime present -> [AI: Active]
            _populate_verified_onnx_bundle(get_app_dir() / "model")
            with patch(
                "app.core.downloader.is_onnxruntime_available", return_value=True
            ):
                rt = get_ai_runtime_state(settings=settings)
                assert rt["badge"] == "[AI: Active]"
                modal._refresh_ui_state()
                modal._refresh_app_status()
                await app.workers.wait_for_complete()
                await pilot.pause(0.05)
                assert "[AI: Active]" in str(
                    app.query_one("#status-bar", Static).render()
                )

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# Requirements 5 & 6: Settings schema validation & persisted path precedence
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "field_name,bad_value",
    [
        ("GENERATIVE_MODEL_PATH", "/tmp/bad\x00model.gguf"),
        ("GENERATIVE_MODEL_PATH", "/tmp/bad\nmodel.gguf"),
        ("GENERATIVE_MODEL_PATH", "/tmp/models/*.gguf"),
        ("GENERATIVE_MODEL_PATH", "/tmp/../secret/model.gguf"),
        ("EASYOCR_MODEL_DIR", "/tmp/ocr\x00dir"),
        ("EASYOCR_MODEL_DIR", "/tmp/ocr/../other"),
        ("WHISPER_CMD", "whisper\x00--help"),
        ("WHISPER_CMD", "whisper; rm -rf /"),
        ("FFMPEG_PATH", "/usr/bin/ffmpeg\x00"),
        ("FFMPEG_PATH", "ffmpeg | cat"),
    ],
)
def test_model_path_settings_reject_null_bytes_and_malformed_values(
    field_name: str, bad_value: str
) -> None:
    """Settings rejects null bytes, control chars, wildcards, traversal, and shell metacharacters."""
    with pytest.raises((ValidationError, ValueError)):
        Settings.model_validate({field_name: bad_value})


def test_persisted_model_paths_take_precedence_over_env_and_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Persisted Settings fields take precedence over GENERATIVE_NAMING_PATH, EASYOCR_MODULE_PATH, and PATH."""
    settings_gguf = _write_valid_gguf(tmp_path / "from_settings" / "settings.gguf")
    env_gguf = _write_valid_gguf(tmp_path / "from_env" / "env.gguf")

    settings_ocr = tmp_path / "ocr_settings"
    settings_ocr.mkdir()
    (settings_ocr / "english_g2.pth").write_bytes(b"ocr-weights")

    env_ocr_root = tmp_path / "ocr_env"
    (env_ocr_root / "model").mkdir(parents=True)
    (env_ocr_root / "model" / "env.pth").write_bytes(b"env-weights")

    custom_whisper = _make_executable(tmp_path / "bin" / "custom-whisper")
    custom_ffmpeg = _make_executable(tmp_path / "bin" / "custom-ffmpeg")

    monkeypatch.setenv("GENERATIVE_NAMING_PATH", str(env_gguf))
    monkeypatch.setenv("EASYOCR_MODULE_PATH", str(env_ocr_root))
    monkeypatch.setitem(sys.modules, "llama_cpp", types.ModuleType("llama_cpp"))

    settings_path = str(tmp_path / "settings.json")
    settings = AppSettings(filepath=settings_path)
    settings.GENERATIVE_MODEL_PATH = str(settings_gguf)
    settings.EASYOCR_MODEL_DIR = str(settings_ocr)
    settings.WHISPER_CMD = str(custom_whisper)
    settings.FFMPEG_PATH = str(custom_ffmpeg)
    settings._save()

    # Reload from disk to verify persistence across restarts
    reloaded = AppSettings(filepath=settings_path)
    assert reloaded.GENERATIVE_MODEL_PATH == str(settings_gguf)
    assert reloaded.EASYOCR_MODEL_DIR == str(settings_ocr)
    assert reloaded.WHISPER_CMD == str(custom_whisper)
    assert reloaded.FFMPEG_PATH == str(custom_ffmpeg)

    # 1. Generative GGUF prefers Settings over GENERATIVE_NAMING_PATH
    gen_state = inspect_generative_runtime_state(settings=reloaded)
    assert gen_state["ready"] is True
    assert gen_state["status"] == "READY"
    assert gen_state["source"] == "settings"
    assert gen_state["gguf_file"] == str(settings_gguf)

    # 2. EasyOCR prefers Settings over EASYOCR_MODULE_PATH
    resolved_ocr = resolve_easyocr_model_dir(settings=reloaded)
    assert resolved_ocr == str(settings_ocr)
    with patch("importlib.util.find_spec", return_value=object()):
        ocr_state = inspect_easyocr_runtime_state(settings=reloaded)
    assert ocr_state["ready"] is True
    assert ocr_state["status"] == "READY"
    assert ocr_state["source"] == "settings"

    # 3. Whisper & FFmpeg prefer Settings over system PATH
    with patch("shutil.which", return_value=None):
        whisper_state = inspect_whisper_runtime_state(settings=reloaded)
    assert whisper_state["ready"] is True
    assert whisper_state["status"] == "READY"
    assert whisper_state["whisper_available"] is True
    assert whisper_state["ffmpeg_available"] is True
    assert whisper_state["configured_whisper_cmd"] == str(custom_whisper)
    assert whisper_state["configured_ffmpeg_path"] == str(custom_ffmpeg)

    # 4. `smart-autosorter model status --json` exposes matching configured fields
    parser = build_parser()
    args = parser.parse_args(["model", "status", "--json"])
    with patch("shutil.which", return_value=None):
        with pytest.raises(SystemExit) as exc_info:
            handle_model_command(args, reloaded)
    assert exc_info.value.code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["generative_naming"]["configured_path"] == str(settings_gguf)
    assert payload["generative_naming"]["source"] == "settings"
    assert payload["easyocr"]["configured_dir"] == str(settings_ocr)
    assert payload["easyocr"]["source"] == "settings"
    assert payload["whisper"]["configured_whisper_cmd"] == str(custom_whisper)
    assert payload["whisper"]["configured_ffmpeg_path"] == str(custom_ffmpeg)
    assert payload["whisper"]["ready"] is True


# ---------------------------------------------------------------------------
# Requirement 7: ModelManagerModal path editing, validation & 80x24 persistence
# ---------------------------------------------------------------------------


def test_model_manager_edits_validates_and_persists_model_paths_in_80x24(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Saving valid GGUF, EasyOCR, Whisper, and FFmpeg paths in ModelManagerModal persists them, updates badges to READY, and rejects malformed values inline."""
    gguf_file = _write_valid_gguf(tmp_path / "models" / "local.gguf")
    ocr_dir = tmp_path / "easyocr_weights"
    ocr_dir.mkdir()
    (ocr_dir / "craft_mlt_25k.pth").write_bytes(b"pth-data")
    whisper_bin = _make_executable(tmp_path / "tools" / "whisper")
    ffmpeg_bin = _make_executable(tmp_path / "tools" / "ffmpeg")

    monkeypatch.setitem(sys.modules, "llama_cpp", types.ModuleType("llama_cpp"))

    settings_path = str(tmp_path / "settings.json")
    settings = AppSettings(filepath=settings_path)
    settings.AI_CONSENT_GRANTED = True

    async def _run() -> None:
        app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path), skip_wizard=True)
        async with app.run_test(size=(80, 24)) as pilot:
            app.action_open_model_manager()
            await pilot.pause(0.1)
            modal = app.screen
            assert isinstance(modal, ModelManagerModal)

            # 1. Invalid path triggers inline validation error and does not persist
            modal.query_one("#input-gguf-path", Input).value = "/tmp/bad*.gguf"
            modal.action_save_all_settings()
            await pilot.pause(0.05)
            lbl_err = modal.query_one("#lbl-gguf-validation", Label)
            assert lbl_err.display is True
            assert "invalid" in str(lbl_err.content).lower()
            assert settings.GENERATIVE_MODEL_PATH == ""

            # 2. Valid paths persist to settings.json and refresh readiness badges to Ready
            modal.query_one("#input-gguf-path", Input).value = str(gguf_file)
            modal.query_one("#input-easyocr-dir", Input).value = str(ocr_dir)
            modal.query_one("#input-whisper-cmd", Input).value = str(whisper_bin)
            modal.query_one("#input-ffmpeg-path", Input).value = str(ffmpeg_bin)

            with (
                patch("importlib.util.find_spec", return_value=object()),
                patch("shutil.which", return_value=None),
            ):
                modal.action_save_all_settings()
                await pilot.pause(0.05)
                await app.workers.wait_for_complete()
                await pilot.pause()

                assert "Ready" in str(
                    modal.query_one("#lbl-gguf-status", Label).content
                )
                assert "Ready" in str(modal.query_one("#lbl-ocr-status", Label).content)
                assert "Ready" in str(
                    modal.query_one("#lbl-whisper-status", Label).content
                )

    asyncio.run(_run())

    # 3. Persisted values survive application restart
    reloaded = AppSettings(filepath=settings_path)
    assert reloaded.GENERATIVE_MODEL_PATH == str(gguf_file)
    assert reloaded.EASYOCR_MODEL_DIR == str(ocr_dir)
    assert reloaded.WHISPER_CMD == str(whisper_bin)
    assert reloaded.FFMPEG_PATH == str(ffmpeg_bin)
