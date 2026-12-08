"""Comprehensive tests for unified model storage, tracked deletion, offline hydration, and mirror controls."""

import asyncio
import hashlib
import io
import json
import os
import threading
import zipfile
from pathlib import Path
from unittest.mock import patch

import pytest
from textual.widgets import Input, Select

from app.cli.model_cli import handle_model_command
from app.config import AppSettings, get_app_dir
from app.core.downloader import (
    _VERIFICATION_CACHE,
    DownloadError,
    DownloadManager,
    get_ai_runtime_state,
    inspect_local_model_bundle,
    is_readonly_bundle_dir,
    remove_local_model_bundle,
    resolve_active_model_dir,
    resolve_default_model_dir,
)
from app.core.offline_loader import OfflineModelLoader
from app.core.security_advisory import SecurityAdvisoryClient
from app.core.session import AppSession
from app.core.shared_registry import SharedModelRegistry
from app.main import build_parser
from app.ui.modals.settings import _get_model_cache_footprint_mb
from app.ui.tui import AutoSorterTUI, ModelManagerModal

pytestmark = pytest.mark.xdist_group(name="tui_onboarding_models")


def _make_verified_bundle_payloads() -> tuple[dict[str, bytes], dict[str, str]]:
    payloads = {
        "model.onnx": b"verified-onnx-weights-payload",
        "config.json": b'{"model_type": "bert", "hidden_size": 384}',
        "tokenizer.json": b'{"version": "1.0"}',
        "tokenizer_config.json": b'{"do_lower_case": true}',
        "special_tokens_map.json": b'{"cls_token": "[CLS]"}',
        "vocab.txt": b"[PAD]\n[UNK]\n[CLS]\n[SEP]\n",
        "version.txt": b"1.0.0",
    }
    hashes = {k: hashlib.sha256(v).hexdigest() for k, v in payloads.items()}
    return payloads, hashes


def _write_verified_bundle(target_dir: Path) -> tuple[dict[str, bytes], dict[str, str]]:
    payloads, hashes = _make_verified_bundle_payloads()
    target_dir.mkdir(parents=True, exist_ok=True)
    for fname, data in payloads.items():
        (target_dir / fname).write_bytes(data)
    SharedModelRegistry.get_instance().register_expected_hashes(
        "model_download", hashes
    )
    _VERIFICATION_CACHE.clear()
    return payloads, hashes


@pytest.fixture(autouse=True)
def _reset_singletons(monkeypatch, tmp_path):
    app_dir = tmp_path / "autosorter_app"
    monkeypatch.setenv("AUTOSORTER_APP_DIR", str(app_dir))
    home_dir = tmp_path / "home"
    home_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(home_dir))
    monkeypatch.setenv("USERPROFILE", str(home_dir))
    DownloadManager.reset_instance()
    SecurityAdvisoryClient.reset_instance()
    SharedModelRegistry._instance = None
    _VERIFICATION_CACHE.clear()
    yield
    DownloadManager.reset_instance()
    SecurityAdvisoryClient.reset_instance()
    SharedModelRegistry._instance = None
    _VERIFICATION_CACHE.clear()


def test_working_directory_model_folder_is_ignored_and_preserved_on_remove(
    tmp_path, monkeypatch
):
    """AC 1: `smart-autosorter model remove` inside a project with `./model` preserves all `./model` files."""
    project_dir = tmp_path / "my_project"
    cwd_model_dir = project_dir / "model"
    cwd_model_dir.mkdir(parents=True)
    (cwd_model_dir / "model.onnx").write_bytes(b"user-project-model-weights")
    (cwd_model_dir / "user_notes.txt").write_text("do not delete me", encoding="utf-8")
    monkeypatch.chdir(project_dir)

    # resolve_default_model_dir must NEVER return ./model
    resolved = Path(resolve_default_model_dir()).resolve()
    assert resolved == (get_app_dir() / "model").resolve()
    assert resolved != cwd_model_dir.resolve()

    # Populate canonical app model dir with tracked + untracked files
    canonical_dir = get_app_dir() / "model"
    _write_verified_bundle(canonical_dir)
    untracked_file = canonical_dir / "custom_readme.txt"
    untracked_file.write_text("keep untracked file", encoding="utf-8")
    tmp_partial = canonical_dir / "model.onnx.tmp"
    tmp_partial.write_bytes(b"partial-download")

    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    parser = build_parser()
    args_rm = parser.parse_args(["model", "remove", "--json"])
    with pytest.raises(SystemExit) as exc_info:
        handle_model_command(args_rm, settings)
    assert exc_info.value.code == 0

    # Working directory ./model is completely untouched
    assert (cwd_model_dir / "model.onnx").read_bytes() == b"user-project-model-weights"
    assert (cwd_model_dir / "user_notes.txt").read_text(
        encoding="utf-8"
    ) == "do not delete me"

    # Canonical dir had tracked ONNX + .tmp files removed, untracked file preserved
    assert not (canonical_dir / "model.onnx").exists()
    assert not (canonical_dir / "vocab.txt").exists()
    assert not tmp_partial.exists()
    assert untracked_file.exists()
    assert untracked_file.read_text(encoding="utf-8") == "keep untracked file"


def test_delete_model_async_preserves_untracked_and_refuses_readonly_bundle(
    tmp_path, monkeypatch
):
    """AC 2 & Req 3: delete_model_async preserves untracked files and refuses read-only bundles."""
    canonical_dir = get_app_dir() / "model"
    _write_verified_bundle(canonical_dir)
    keep_file = canonical_dir / "notes.md"
    keep_file.write_text("user notes", encoding="utf-8")

    dm = DownloadManager.get_instance()
    done = threading.Event()
    results: list[tuple[bool, Exception | None]] = []

    def _cb(ok, err):
        results.append((ok, err))
        done.set()

    dm.delete_model_async(str(canonical_dir), on_done=_cb)
    assert done.wait(timeout=10)
    assert results == [(True, None)]
    assert not (canonical_dir / "model.onnx").exists()
    assert keep_file.exists()

    # Read-only bundled model directory inside _MEIPASS must be refused
    fake_meipass = tmp_path / "meipass"
    ro_model_dir = fake_meipass / "offline_bundle" / "model"
    _write_verified_bundle(ro_model_dir)
    monkeypatch.setattr(
        "app.core.path_utils.get_meipass_dir", lambda: str(fake_meipass)
    )

    assert is_readonly_bundle_dir(str(ro_model_dir)) is True
    with pytest.raises(DownloadError, match="read-only"):
        remove_local_model_bundle(str(ro_model_dir))
    assert (ro_model_dir / "model.onnx").exists()

    done2 = threading.Event()
    results2: list[tuple[bool, Exception | None]] = []

    def _cb2(ok, err):
        results2.append((ok, err))
        done2.set()

    dm.delete_model_async(str(ro_model_dir), on_done=_cb2)
    assert done2.wait(timeout=10)
    assert results2[0][0] is False
    assert isinstance(results2[0][1], PermissionError)
    assert (ro_model_dir / "model.onnx").exists()

    # Settings cache footprint helper aligns with tracked ONNX bundle bytes
    assert _get_model_cache_footprint_mb() > 0.0


def test_prepare_offline_and_hydrate_yields_verified_and_ai_active_in_session(
    tmp_path, monkeypatch
):
    """AC 3: prepare_offline bundles verified ONNX weights, and hydrate_sidecar_models yields verified + [AI: Active]."""
    from scripts.prepare_offline import stage_verified_onnx_model

    source_model_dir = tmp_path / "source_verified_model"
    _write_verified_bundle(source_model_dir)

    bundle_dir = tmp_path / "offline_bundle"
    bundle_dir.mkdir()
    staged_dir = stage_verified_onnx_model(
        bundle_dir, model_source_dir=source_model_dir
    )
    assert (staged_dir / "model.onnx").is_file()
    assert (staged_dir / "vocab.txt").is_file()

    # Package as offline_bundle.zip (simulating prepare_offline.py zip output)
    zip_path = tmp_path / "offline_bundle.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("wheels/dummy-1.0.0-py3-none-any.whl", b"wheel-bytes")
        zf.writestr("requirements.txt", "dummy==1.0.0\n")
        for fpath in staged_dir.iterdir():
            zf.write(fpath, arcname=f"model/{fpath.name}")

    # Hydrate into canonical get_app_dir() / "model"
    assert (
        OfflineModelLoader.hydrate_sidecar_models(sidecar_zip_path=str(zip_path))
        is True
    )
    canonical_model_dir = get_app_dir() / "model"
    assert (canonical_model_dir / "model.onnx").is_file()
    assert not (get_app_dir() / "wheels").exists()
    assert not (get_app_dir() / "requirements.txt").exists()

    bundle_info = inspect_local_model_bundle()
    assert bundle_info["verified"] is True
    assert Path(bundle_info["model_dir"]).resolve() == canonical_model_dir.resolve()

    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    settings.AI_CONSENT_GRANTED = True
    with patch("app.core.downloader.is_onnxruntime_available", return_value=True):
        runtime = get_ai_runtime_state(settings=settings)
        assert runtime["verified"] is True
        assert runtime["badge"] == "[AI: Active]"

    # AppSession resolves the hydrated canonical path
    assert (
        Path(resolve_active_model_dir() or "").resolve()
        == canonical_model_dir.resolve()
    )
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    session = AppSession(settings=settings, base_dir=str(workspace))
    try:
        assert session.analyzer is not None
        assert (
            Path(resolve_active_model_dir() or "").resolve()
            == canonical_model_dir.resolve()
        )
    finally:
        session.close()


def test_legacy_sidecar_model_dir_migrates_to_canonical_storage(tmp_path):
    """Req 5: Verified legacy ~/.smart-autosorter/offline_bundle/model migrates to get_app_dir() / model."""
    legacy_dir = Path(os.path.expanduser("~/.smart-autosorter/offline_bundle/model"))
    _write_verified_bundle(legacy_dir)

    canonical_dir = get_app_dir() / "model"
    assert not canonical_dir.exists()

    resolved = resolve_default_model_dir()
    assert Path(resolved).resolve() == canonical_dir.resolve()
    assert (canonical_dir / "model.onnx").is_file()
    assert inspect_local_model_bundle()["verified"] is True


def test_cli_download_custom_mirror_succeeds_when_huggingface_unreachable(
    tmp_path, capsys
):
    """AC 4: `smart-autosorter model download --settings-file <path> --url https://<mirror>/...` succeeds when HF is unreachable."""
    payloads, hashes = _make_verified_bundle_payloads()
    SharedModelRegistry.get_instance().register_expected_hashes(
        "model_download", hashes
    )

    settings_file = tmp_path / "corp_settings.json"
    settings = AppSettings(filepath=str(settings_file))
    settings.TRUSTED_MODEL_HOSTS = ["models.corp.internal"]
    settings.SECURITY_ADVISORY_FALLBACK_POLICY = "strict"
    settings._save()

    mirror_url = "https://models.corp.internal/Xenova/all-MiniLM-L6-v2/resolve/main/onnx/model.onnx"

    class _FakeResp:
        def __init__(self, data: bytes):
            self._buf = io.BytesIO(data)
            self._len = len(data)

        def info(self):
            return {"Content-Length": str(self._len)}

        def read(self, n=-1):
            return self._buf.read(n)

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    class _FakeOpener:
        def open(self, req, timeout=15):
            req_url = req.full_url if hasattr(req, "full_url") else str(req)
            if "huggingface.co" in req_url:
                raise OSError("huggingface.co is blocked by corporate firewall")
            fname = req_url.rsplit("/", 1)[-1]
            return _FakeResp(payloads[fname])

    parser = build_parser()
    args = parser.parse_args(["model", "download", "--url", mirror_url, "--json"])
    loaded_settings = AppSettings(filepath=str(settings_file))

    with (
        patch.object(DownloadManager, "get_opener", return_value=_FakeOpener()),
        patch.object(
            SecurityAdvisoryClient,
            "check_advisory",
            side_effect=AssertionError(
                "HF advisory query must be skipped for allowlisted mirror"
            ),
        ) as mock_adv,
    ):
        with pytest.raises(SystemExit) as exc_info:
            handle_model_command(args, loaded_settings)
        assert exc_info.value.code == 0
        mock_adv.assert_not_called()

    out = json.loads(capsys.readouterr().out)
    assert out["verified"] is True
    assert out["downloaded"] is True
    assert (get_app_dir() / "model" / "model.onnx").is_file()


def test_tui_model_manager_mirror_controls_and_offline_zip_hydration(tmp_path):
    """AC 5: Users configure mirror hosts, advisory settings, and offline zip hydration inside ModelManagerModal."""
    payloads, hashes = _make_verified_bundle_payloads()
    SharedModelRegistry.get_instance().register_expected_hashes(
        "model_download", hashes
    )

    zip_path = tmp_path / "offline_bundle.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        for fname, data in payloads.items():
            zf.writestr(f"model/{fname}", data)

    workspace = tmp_path / "workspace"
    workspace.mkdir()

    async def _test():
        settings = AppSettings(filepath=str(tmp_path / "tui_settings.json"))
        settings._settings_model.AI_CONSENT_GRANTED = True
        app = AutoSorterTUI(settings=settings, base_dir=str(workspace))

        async with app.run_test(size=(120, 36)) as pilot:
            app.action_open_model_manager()
            await pilot.pause(0.1)

            modal = app.screen
            assert isinstance(modal, ModelManagerModal)

            # Configure mirror URL, trusted hosts, advisory endpoint, policy, proxy
            modal.query_one(
                "#input-model-url", Input
            ).value = "https://models.corp.internal/Xenova/all-MiniLM-L6-v2/resolve/main/onnx/model.onnx"
            modal.query_one(
                "#input-trusted-hosts", Input
            ).value = "models.corp.internal, artifacts.corp.internal"
            modal.query_one(
                "#input-advisory-endpoint", Input
            ).value = "https://models.corp.internal/api/advisories"
            modal.query_one("#select-advisory-policy", Select).value = "permissive"
            modal.query_one(
                "#input-proxy", Input
            ).value = "http://proxy.corp.internal:8080"

            with patch.object(DownloadManager, "start_download") as mock_start:
                modal.action_start_download()
                await pilot.pause(0.05)

                assert settings.TRUSTED_MODEL_HOSTS == [
                    "models.corp.internal",
                    "artifacts.corp.internal",
                ]
                assert (
                    settings.SECURITY_ADVISORY_ENDPOINT
                    == "https://models.corp.internal/api/advisories"
                )
                assert settings.SECURITY_ADVISORY_FALLBACK_POLICY == "permissive"
                assert settings.PROXY == "http://proxy.corp.internal:8080"
                mock_start.assert_called_once()
                call_args, call_kwargs = mock_start.call_args
                assert call_args[0] == (
                    "https://models.corp.internal/Xenova/all-MiniLM-L6-v2/resolve/main/onnx/model.onnx"
                )
                assert call_kwargs["settings"] is settings

            # Hydrate offline zip directly from ModelManagerModal
            modal.query_one("#input-offline-zip", Input).value = str(zip_path)
            modal.action_hydrate_offline_zip()
            await pilot.pause(0.1)

            assert (get_app_dir() / "model" / "model.onnx").is_file()
            assert inspect_local_model_bundle()["verified"] is True
            assert "hydrated" in modal.get_last_announcement().lower()

    asyncio.run(_test())


def test_get_user_model_dir_falls_back_when_app_config_import_fails(
    tmp_path, monkeypatch
):
    """get_user_model_dir falls back cleanly when app.config cannot be imported (e.g. --no-project without pydantic)."""
    import builtins

    from app.core.downloader import get_user_model_dir

    real_import = builtins.__import__

    def _blocking_import(name, globals=None, locals=None, fromlist=(), level=0):
        if name == "app.config":
            raise ModuleNotFoundError("No module named 'pydantic'")
        return real_import(name, globals, locals, fromlist, level)

    custom_app_dir = tmp_path / "offline_app_dir"
    monkeypatch.setenv("AUTOSORTER_APP_DIR", str(custom_app_dir))
    monkeypatch.setattr(builtins, "__import__", _blocking_import)

    assert Path(get_user_model_dir()).resolve() == (custom_app_dir / "model").resolve()
    assert custom_app_dir.is_dir()

    monkeypatch.delenv("AUTOSORTER_APP_DIR", raising=False)
    assert get_user_model_dir() == os.path.expanduser("~/.autosorter/model")
