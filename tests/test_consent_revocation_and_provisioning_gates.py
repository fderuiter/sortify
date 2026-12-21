"""Tests for guarded AI consent revocation and fail-closed provisioning consent gates."""

from __future__ import annotations

import asyncio
import json
import sys
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from textual.widgets import Button, Input, Label, Switch

from app.cli.model_cli import handle_model_command
from app.cli.settings_args import apply_global_cli_flags
from app.config import AppSettings
from app.core.consent import RevocationResult
from app.core.db import Database
from app.core.db_worker import DBWorker
from app.core.downloader import (
    DownloadError,
    DownloadManager,
    provision_model_cli,
)
from app.main import _main_impl, build_parser
from app.ui.modals.consent_coordinator import execute_scrub_and_purge
from app.ui.modals.models import ModelManagerModal
from app.ui.modals.settings import ConsentRevocationModal
from app.ui.modals.wizard import WizardModal
from app.ui.tui import AutoSorterTUI
from tests.conftest import settle_tui

pytestmark = [
    pytest.mark.usefixtures("isolated_app_dir"),
]


def _seed_local_ai_artifacts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[Path, Path, Database, DBWorker]:
    """Create a writable local model file and a SQLite DB containing 1 document vector."""
    model_dir = tmp_path / "models"
    model_dir.mkdir(parents=True, exist_ok=True)
    weight_file = model_dir / "model.onnx"
    weight_file.write_bytes(b"0" * (2 * 1024 * 1024))

    monkeypatch.setattr(
        "app.core.downloader.resolve_default_model_dir", lambda: str(model_dir)
    )
    monkeypatch.setattr("app.core.downloader.is_readonly_bundle_dir", lambda _d: False)

    db_path = tmp_path / "autosorter.db"
    worker = DBWorker()
    db = Database(db_path, worker)
    db.upsert_document_vectors(str(tmp_path), [("doc.txt", [0.25] * 64)])
    assert db.get_document_vectors_count() == 1
    monkeypatch.setattr(
        "app.core.consent.get_vector_count",
        lambda _db=None: db.get_document_vectors_count(),
    )
    return model_dir, weight_file, db, worker


def test_decline_ai_consent_help_text_warns_about_scrub_and_purge() -> None:
    """Requirement 3: --decline-ai-consent help text mentions disabling AI, scrubbing vectors, and purging caches."""
    parser = build_parser()
    root_help = parser.format_help().lower()
    assert "--decline-ai-consent" in root_help
    assert "disables ai" in root_help
    assert "scrubs stored document vectors" in root_help
    assert "purges writable local model caches" in root_help

    # Verify subcommand help carries the same warning
    subparsers_actions = [
        action
        for action in parser._actions
        if hasattr(action, "choices") and isinstance(action.choices, dict)
    ]
    assert subparsers_actions
    choices = subparsers_actions[0].choices
    assert isinstance(choices, dict)
    sort_parser = choices["sort"]
    sort_help = sort_parser.format_help().lower()
    assert "scrubs stored document vectors" in sort_help
    assert "purges writable local model caches" in sort_help


@pytest.mark.parametrize(
    "argv_factory",
    [
        lambda ws: ["sort", str(ws), "--dry-run", "--decline-ai-consent", "--json"],
        lambda _ws: ["model", "status", "--decline-ai-consent", "--json"],
        lambda _ws: ["model", "verify", "--decline-ai-consent"],
        lambda ws: ["scan", str(ws), "--decline-ai-consent"],
        lambda _ws: ["config", "--show", "--decline-ai-consent"],
    ],
)
def test_decline_ai_consent_dry_run_and_readonly_preserve_settings_weights_and_vectors(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    argv_factory: Callable[[Path], list[str]],
) -> None:
    """Requirement 1: --decline-ai-consent never mutates settings.json, vectors, or weights in dry-run/read-only commands."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "notes.txt").write_text("Quarterly finance memo", encoding="utf-8")

    _model_dir, weight_file, db, worker = _seed_local_ai_artifacts(
        tmp_path, monkeypatch
    )
    try:
        settings_file = tmp_path / "settings.json"
        settings = AppSettings(filepath=str(settings_file))
        settings.AI_CONSENT_GRANTED = True
        settings.AI_ASSISTED_NAMING = True
        settings.flush()
        original_settings_text = settings_file.read_text(encoding="utf-8")

        parser = build_parser()
        args = parser.parse_args(argv_factory(workspace))

        apply_global_cli_flags(settings, args)

        assert settings_file.read_text(encoding="utf-8") == original_settings_text
        assert AppSettings(filepath=str(settings_file)).AI_CONSENT_GRANTED is True
        assert weight_file.exists()
        assert db.get_document_vectors_count() == 1
        err_out = capsys.readouterr().err.lower()
        assert "skipped persistent revocation" in err_out
    finally:
        worker.stop()


def test_cli_sort_dry_run_and_model_status_end_to_end_preserve_artifacts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Acceptance Criterion 1: End-to-end sort --dry-run and model status with --decline-ai-consent --json leave everything untouched."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "report.txt").write_text("Quarterly budget summary", encoding="utf-8")

    _model_dir, weight_file, db, worker = _seed_local_ai_artifacts(
        tmp_path, monkeypatch
    )
    try:
        settings_file = tmp_path / "settings.json"
        settings = AppSettings(filepath=str(settings_file))
        settings.AI_CONSENT_GRANTED = True
        settings.flush()

        for argv in (
            [
                "sortify",
                "sort",
                str(workspace),
                "--dry-run",
                "--decline-ai-consent",
                "--json",
                "--settings-file",
                str(settings_file),
            ],
            [
                "sortify",
                "model",
                "status",
                "--decline-ai-consent",
                "--json",
                "--settings-file",
                str(settings_file),
            ],
        ):
            with (
                patch.object(sys, "argv", argv),
                pytest.raises(SystemExit) as exc_info,
            ):
                _main_impl()
            assert exc_info.value.code == 0
            out = capsys.readouterr().out
            assert json.loads(out)  # valid JSON stdout
            assert AppSettings(filepath=str(settings_file)).AI_CONSENT_GRANTED is True
            assert weight_file.exists()
            assert db.get_document_vectors_count() == 1
    finally:
        worker.stop()


def test_decline_ai_consent_non_interactive_without_yes_requires_confirmation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Requirement 2 & AC 2: Non-interactive --decline-ai-consent without --yes exits 2 with CONFIRMATION_REQUIRED and deletes nothing."""
    _model_dir, weight_file, db, worker = _seed_local_ai_artifacts(
        tmp_path, monkeypatch
    )
    try:
        settings_file = tmp_path / "settings.json"
        settings = AppSettings(filepath=str(settings_file))
        settings.AI_CONSENT_GRANTED = True
        settings.flush()

        parser = build_parser()
        args = parser.parse_args(
            ["--decline-ai-consent", "--non-interactive", "--json"]
        )

        with pytest.raises(SystemExit) as exc_info:
            apply_global_cli_flags(settings, args)

        assert exc_info.value.code == 2
        payload = json.loads(capsys.readouterr().out)
        assert payload["error_code"] == "CONFIRMATION_REQUIRED"
        assert "--yes" in payload.get("hint", "")
        assert AppSettings(filepath=str(settings_file)).AI_CONSENT_GRANTED is True
        assert weight_file.exists()
        assert db.get_document_vectors_count() == 1
    finally:
        worker.stop()


def test_decline_ai_consent_interactive_preview_cancel_and_confirm(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Requirement 2 & AC 3: Interactive TTY shows vector count and cache size preview; 'n' preserves, 'y' revokes."""
    _model_dir, weight_file, db, worker = _seed_local_ai_artifacts(
        tmp_path, monkeypatch
    )
    try:
        settings_file = tmp_path / "settings.json"
        settings = AppSettings(filepath=str(settings_file))
        settings.AI_CONSENT_GRANTED = True
        settings.flush()

        parser = build_parser()

        # Cancel interactively
        args_cancel = parser.parse_args(["--decline-ai-consent"])
        with (
            patch("app.cli.confirmation._stdin_is_tty", return_value=True),
            patch("builtins.input", return_value="n"),
            pytest.raises(SystemExit) as exc_cancel,
        ):
            apply_global_cli_flags(settings, args_cancel)

        assert exc_cancel.value.code == 1
        err_cancel = capsys.readouterr().err
        assert "1" in err_cancel  # vector count
        assert "2.00 MB" in err_cancel  # model cache footprint
        assert weight_file.exists()
        assert db.get_document_vectors_count() == 1
        assert AppSettings(filepath=str(settings_file)).AI_CONSENT_GRANTED is True

        # Confirm interactively
        settings2 = AppSettings(filepath=str(settings_file))
        args_confirm = parser.parse_args(["--decline-ai-consent"])
        with (
            patch("app.cli.confirmation._stdin_is_tty", return_value=True),
            patch("builtins.input", return_value="y"),
        ):
            apply_global_cli_flags(settings2, args_confirm)

        assert settings2.AI_CONSENT_GRANTED is False
        assert AppSettings(filepath=str(settings_file)).AI_CONSENT_GRANTED is False
        assert not weight_file.exists()
        assert db.get_document_vectors_count() == 0
    finally:
        worker.stop()


def test_wizard_modal_finish_revocation_prompts_cancel_and_first_run_prompt_free(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Requirement 4 & AC 4: WizardModal prompts ConsentRevocationModal when artifacts/consent exist; first-run with no artifacts stays prompt-free."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()

    # Case 1: Local weights + vectors + prior consent -> opens ConsentRevocationModal; cancelling preserves everything
    _model_dir, weight_file, db, worker = _seed_local_ai_artifacts(
        tmp_path, monkeypatch
    )
    try:
        settings = AppSettings(filepath=str(tmp_path / "wizard_cancel.json"))
        settings.AI_CONSENT_GRANTED = True
        settings.AI_ASSISTED_NAMING = True

        async def _run_cancel() -> None:
            app = AutoSorterTUI(
                settings=settings, base_dir=str(workspace), skip_wizard=True, db=db
            )
            async with app.run_test(size=(120, 40)) as pilot:
                modal = WizardModal(settings=settings)
                app.push_screen(modal)
                await settle_tui(app, pilot)

                modal.query_one("#input-dir", Input).value = str(workspace)
                modal.query_one("#switch-consent", Switch).value = False
                await settle_tui(app, pilot)

                with patch.object(DownloadManager, "delete_model_async") as mock_delete:
                    modal.action_finish()
                    await settle_tui(app, pilot)

                    assert isinstance(app.screen, ConsentRevocationModal)
                    mock_delete.assert_not_called()

                    app.screen.query_one("#btn-cancel-revoke", Button).press()
                    await settle_tui(app, pilot)

                    assert isinstance(app.screen, WizardModal)
                    assert modal.query_one("#switch-consent", Switch).value is True
                    mock_delete.assert_not_called()

        asyncio.run(_run_cancel())
        assert settings.AI_CONSENT_GRANTED is True
        assert weight_file.exists()
        assert db.get_document_vectors_count() == 1
    finally:
        worker.stop()

    # Case 2: First-run onboarding with no local artifacts and no prior consent -> prompt-free
    empty_model_dir = tmp_path / "empty_models"
    empty_model_dir.mkdir()
    monkeypatch.setattr(
        "app.core.downloader.resolve_default_model_dir", lambda: str(empty_model_dir)
    )
    monkeypatch.setattr("app.core.consent.get_vector_count", lambda _db=None: 0)
    monkeypatch.setattr("app.core.consent.get_model_cache_footprint_mb", lambda: 0.0)

    first_run_settings = AppSettings(filepath=str(tmp_path / "first_run.json"))
    first_run_settings._settings_model.AI_CONSENT_GRANTED = None

    async def _run_first_run() -> None:
        app = AutoSorterTUI(
            settings=first_run_settings, base_dir=str(workspace), skip_wizard=True
        )
        async with app.run_test(size=(120, 40)) as pilot:
            modal = WizardModal(settings=first_run_settings)
            app.push_screen(modal)
            await settle_tui(app, pilot)

            modal.query_one("#input-dir", Input).value = str(workspace)
            modal.query_one("#switch-consent", Switch).value = False
            await settle_tui(app, pilot)

            modal.action_finish()
            await settle_tui(app, pilot)

            assert not isinstance(app.screen, ConsentRevocationModal)
            assert not isinstance(app.screen, WizardModal)

    asyncio.run(_run_first_run())
    assert first_run_settings.AI_CONSENT_GRANTED is False


def test_execute_scrub_and_purge_emits_error_toast_and_assertive_announcement_on_failure() -> (
    None
):
    """Requirement 5 & AC 5: execute_scrub_and_purge surfaces result.error / cache_purged=False as error notification and assertive announcement."""
    screen = MagicMock()
    screen.app = SimpleNamespace(db=None)
    failed_result = RevocationResult(
        cancelled_download=True,
        unloaded_models=True,
        scrubbed_vectors=True,
        cache_purged=False,
        readonly_bundle=False,
        model_dir="/tmp/models",
        error="Permission denied",
    )

    with (
        patch(
            "app.ui.modals.consent_coordinator.scrub_and_purge_ai_artifacts",
            return_value=failed_result,
        ),
        patch("app.ui.notifications.notify") as mock_notify,
    ):
        scheduled = execute_scrub_and_purge(screen)

    assert scheduled is False
    mock_notify.assert_called_once()
    notify_msg = mock_notify.call_args.args[0]
    assert "Permission denied" in notify_msg
    assert mock_notify.call_args.kwargs.get("type") == "error"

    screen.announce.assert_called_once()
    announce_msg = screen.announce.call_args.args[0]
    assert "Permission denied" in announce_msg
    assert screen.announce.call_args.kwargs.get("priority") == "assertive"


@pytest.mark.parametrize("consent_value", [False, None])
@pytest.mark.parametrize("prefetch", [False, True])
def test_cli_model_download_rejects_without_ai_consent(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    consent_value: bool | None,
    prefetch: bool,
) -> None:
    """Requirement 6 & AC 6: CLI model download (including --prefetch-without-runtime) fails closed without AI consent."""
    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    settings._settings_model.AI_CONSENT_GRANTED = consent_value

    argv = ["model", "download", "--json"]
    if prefetch:
        argv.append("--prefetch-without-runtime")
    args = build_parser().parse_args(argv)

    with (
        patch("app.cli.model_cli.is_onnxruntime_available", return_value=True),
        patch("app.cli.model_cli.provision_model_cli") as mock_prov,
        pytest.raises(SystemExit) as exc_info,
    ):
        handle_model_command(args, settings)

    assert exc_info.value.code == 1
    mock_prov.assert_not_called()
    payload = json.loads(capsys.readouterr().out)
    assert payload["error_code"] == "AI_CONSENT_REQUIRED"
    assert "--accept-ai-consent" in payload.get("hint", "")


@pytest.mark.parametrize(
    "settings_obj",
    [
        None,
        SimpleNamespace(AI_CONSENT_GRANTED=False),
        SimpleNamespace(AI_CONSENT_GRANTED=None),
    ],
)
def test_provision_model_cli_rejects_without_ai_consent(
    tmp_path: Path, settings_obj: object
) -> None:
    """Requirement 6: provision_model_cli refuses to run when AI consent is false or unset."""
    with (
        patch("app.core.downloader.run_background_download") as mock_bg,
        pytest.raises(DownloadError, match="--accept-ai-consent"),
    ):
        provision_model_cli(model_dir=str(tmp_path / "models"), settings=settings_obj)

    mock_bg.assert_not_called()


def test_model_manager_offline_zip_hydration_enforces_consent_without_requiring_onnxruntime(
    tmp_path: Path,
) -> None:
    """Requirement 7 & AC 7: Offline zip hydration blocks with warning when consent is off, and commits staged consent when on even without onnxruntime."""
    settings_path = str(tmp_path / "settings.json")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    zip_path = str(tmp_path / "offline_bundle.zip")

    async def _run() -> None:
        settings = AppSettings(filepath=settings_path)
        settings._settings_model.AI_CONSENT_GRANTED = False
        app = AutoSorterTUI(
            settings=settings, base_dir=str(workspace), skip_wizard=True
        )

        async with app.run_test(size=(110, 36)) as pilot:
            modal = ModelManagerModal(settings=settings)
            app.push_screen(modal)
            await settle_tui(app, pilot)

            modal.query_one("#input-offline-zip", Input).value = zip_path

            # 1. With consent off -> blocked with warning toast and assertive announcement
            with (
                patch(
                    "app.core.offline_loader.OfflineModelLoader.hydrate_sidecar_models",
                    return_value=True,
                ) as mock_hydrate,
                patch("app.ui.notifications.notify") as mock_notify,
            ):
                modal.action_hydrate_offline_zip()
                await settle_tui(app, pilot)

                mock_hydrate.assert_not_called()
                mock_notify.assert_called_once()
                assert mock_notify.call_args.kwargs.get("type") == "warning"
                assert "consent" in mock_notify.call_args.args[0].lower()
                assert "consent" in (modal.get_last_announcement() or "").lower()
                lbl_text = str(modal.query_one("#lbl-progress-status", Label).render())
                assert "consent" in lbl_text.lower()

            # 2. Enable consent switch (staged, not yet saved) with onnxruntime absent -> commits consent and hydrates
            modal.query_one("#switch-ai-consent", Switch).value = True
            await settle_tui(app, pilot)
            assert settings.AI_CONSENT_GRANTED is False  # still staged before action

            with (
                patch(
                    "app.core.downloader.is_onnxruntime_available", return_value=False
                ),
                patch(
                    "app.core.offline_loader.OfflineModelLoader.hydrate_sidecar_models",
                    return_value=True,
                ) as mock_hydrate_ok,
            ):
                modal.action_hydrate_offline_zip()
                await settle_tui(app, pilot)

                assert settings.AI_CONSENT_GRANTED is True
                mock_hydrate_ok.assert_called_once()
                assert mock_hydrate_ok.call_args.kwargs["sidecar_zip_path"] == zip_path

    asyncio.run(_run())


def test_offline_loader_has_no_ui_or_textual_imports() -> None:
    """Guardrail: app/core/offline_loader.py must not import textual or app.ui."""
    import ast

    loader_path = (
        Path(__file__).resolve().parent.parent / "app" / "core" / "offline_loader.py"
    )
    tree = ast.parse(loader_path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert not alias.name.startswith("textual")
                assert not alias.name.startswith("app.ui")
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            assert not mod.startswith("textual")
            assert not mod.startswith("app.ui")


def test_scan_dry_run_with_env_false_or_skip_wizard_disables_transiently_without_scrubbing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC 1: scan --dry-run with SORTIFY_AI_CONSENT=false or --skip-wizard disables AI in memory with zero scrub_all_vectors calls."""
    import os

    from app.core.model_registry import SharedModelRegistry

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    _model_dir, weight_file, db, worker = _seed_local_ai_artifacts(
        tmp_path, monkeypatch
    )
    try:
        parser = build_parser()

        # Case 1: SORTIFY_AI_CONSENT=false
        settings_file = tmp_path / "settings_env.json"
        settings_env = AppSettings(filepath=str(settings_file))
        settings_env.AI_CONSENT_GRANTED = True
        settings_env.AI_ASSISTED_NAMING = True
        settings_env.flush()
        original_env_text = settings_file.read_text(encoding="utf-8")

        registry = SharedModelRegistry.get_instance()
        registry._models["onnx_dummy"] = MagicMock()

        args_env = parser.parse_args(["scan", str(workspace)])
        with (
            patch.dict(os.environ, {"SORTIFY_AI_CONSENT": "false"}),
            patch.object(
                Database, "scrub_all_vectors", wraps=Database.scrub_all_vectors
            ) as mock_scrub,
        ):
            apply_global_cli_flags(settings_env, args_env)

        mock_scrub.assert_not_called()
        assert settings_env.AI_CONSENT_GRANTED is False
        assert settings_env.AI_ASSISTED_NAMING is False
        assert registry._models == {}
        assert settings_file.read_text(encoding="utf-8") == original_env_text
        assert db.get_document_vectors_count() == 1
        assert weight_file.exists()

        # Case 2: --skip-wizard when AI_CONSENT_GRANTED is None
        settings_skip_file = tmp_path / "settings_skip.json"
        settings_skip = AppSettings(filepath=str(settings_skip_file))
        settings_skip._settings_model.AI_CONSENT_GRANTED = None
        settings_skip._settings_model.AI_ASSISTED_NAMING = True

        registry._models["onnx_skip"] = MagicMock()
        args_skip = parser.parse_args(["scan", str(workspace), "--skip-wizard"])
        with patch.object(
            Database, "scrub_all_vectors", wraps=Database.scrub_all_vectors
        ) as mock_scrub_skip:
            apply_global_cli_flags(settings_skip, args_skip)

        mock_scrub_skip.assert_not_called()
        assert settings_skip.AI_CONSENT_GRANTED is False
        assert settings_skip.AI_ASSISTED_NAMING is False
        assert registry._models == {}
        assert db.get_document_vectors_count() == 1
        assert weight_file.exists()
    finally:
        worker.stop()


def test_config_set_ai_consent_false_requires_confirmation_respects_dry_run_and_revokes_with_yes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """AC 2 & AC 3: config --set AI_CONSENT_GRANTED false enforces confirmation, respects --dry-run, and runs full revocation with --yes."""
    from app.main import handle_config_command

    _model_dir, weight_file, db, worker = _seed_local_ai_artifacts(
        tmp_path, monkeypatch
    )
    try:
        settings_file = tmp_path / "settings_cfg.json"
        settings = AppSettings(filepath=str(settings_file))
        settings.AI_CONSENT_GRANTED = True
        settings.AI_ASSISTED_NAMING = True
        settings.flush()
        original_text = settings_file.read_text(encoding="utf-8")

        parser = build_parser()

        # 1. Non-interactive without --yes fails with CONFIRMATION_REQUIRED and preserves artifacts
        args_no_yes = parser.parse_args(
            [
                "config",
                "--set",
                "AI_CONSENT_GRANTED",
                "false",
                "--non-interactive",
                "--json",
            ]
        )
        with pytest.raises(SystemExit) as exc_info:
            handle_config_command(args_no_yes, settings)
        assert exc_info.value.code == 2
        payload = json.loads(capsys.readouterr().out)
        assert payload["error_code"] == "CONFIRMATION_REQUIRED"
        assert settings_file.read_text(encoding="utf-8") == original_text
        assert AppSettings(filepath=str(settings_file)).AI_CONSENT_GRANTED is True
        assert AppSettings(filepath=str(settings_file)).AI_ASSISTED_NAMING is True
        assert db.get_document_vectors_count() == 1
        assert weight_file.exists()

        # 2. --dry-run preserves settings, vectors, and weights
        settings_dry = AppSettings(filepath=str(settings_file))
        args_dry = parser.parse_args(
            [
                "config",
                "--set",
                "AI_CONSENT_GRANTED",
                "false",
                "--dry-run",
                "--json",
            ]
        )
        with pytest.raises(SystemExit) as exc_dry:
            handle_config_command(args_dry, settings_dry)
        assert exc_dry.value.code == 0
        capsys.readouterr()
        assert settings_file.read_text(encoding="utf-8") == original_text
        assert AppSettings(filepath=str(settings_file)).AI_CONSENT_GRANTED is True
        assert db.get_document_vectors_count() == 1
        assert weight_file.exists()

        # 3. --yes disables AI_CONSENT_GRANTED and AI_ASSISTED_NAMING, scrubs vectors, and purges weights
        settings_yes = AppSettings(filepath=str(settings_file))
        args_yes = parser.parse_args(
            [
                "config",
                "--set",
                "AI_CONSENT_GRANTED",
                "false",
                "--yes",
                "--json",
            ]
        )
        with pytest.raises(SystemExit) as exc_yes:
            handle_config_command(args_yes, settings_yes)
        assert exc_yes.value.code == 0
        out_yes = json.loads(capsys.readouterr().out)
        assert out_yes["AI_CONSENT_GRANTED"] is False
        assert out_yes["AI_ASSISTED_NAMING"] is False

        reloaded = AppSettings(filepath=str(settings_file))
        assert reloaded.AI_CONSENT_GRANTED is False
        assert reloaded.AI_ASSISTED_NAMING is False
        assert db.get_document_vectors_count() == 0
        assert not weight_file.exists()
    finally:
        worker.stop()


def test_wizard_modal_finish_inspects_artifacts_once_off_ui_thread(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC 5: WizardModal.action_finish performs zero synchronous UI-thread inspections and inspects once in consent_coordinator worker."""
    import threading

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    ui_thread_id = threading.get_ident()
    vector_call_threads: list[int] = []
    cache_call_count = 0

    def _spy_vector_count(_db=None) -> int:
        vector_call_threads.append(threading.get_ident())
        return 0

    async def _spy_cache_mb() -> float:
        nonlocal cache_call_count
        cache_call_count += 1
        return 0.0

    monkeypatch.setattr(
        "app.ui.modals.consent_coordinator.get_vector_count", _spy_vector_count
    )
    monkeypatch.setattr(
        "app.ui.modals.consent_coordinator._inspect_model_cache_footprint_mb",
        _spy_cache_mb,
    )

    settings = AppSettings(filepath=str(tmp_path / "wizard_offthread.json"))
    settings._settings_model.AI_CONSENT_GRANTED = None

    async def _run() -> None:
        nonlocal ui_thread_id
        ui_thread_id = threading.get_ident()
        app = AutoSorterTUI(
            settings=settings, base_dir=str(workspace), skip_wizard=True
        )
        async with app.run_test(size=(120, 40)) as pilot:
            modal = WizardModal(settings=settings)
            app.push_screen(modal)
            await settle_tui(app, pilot)

            modal.query_one("#input-dir", Input).value = str(workspace)
            modal.query_one("#switch-consent", Switch).value = False
            await settle_tui(app, pilot)

            with patch.object(app, "action_scan_directory"):
                modal.action_finish()
                # Immediately after action_finish returns on the UI thread, zero sync calls occurred
                assert vector_call_threads == []
                assert cache_call_count == 0

                await settle_tui(app, pilot)

            assert not isinstance(app.screen, WizardModal)
            assert not isinstance(app.screen, ConsentRevocationModal)

    asyncio.run(_run())
    assert len(vector_call_threads) == 1
    assert vector_call_threads[0] != ui_thread_id
    assert cache_call_count == 1
    assert settings.AI_CONSENT_GRANTED is False
