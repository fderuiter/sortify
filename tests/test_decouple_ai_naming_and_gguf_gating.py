"""Tests for decoupling AI_ASSISTED_NAMING from generative sorting and gating GGUF readiness."""

from __future__ import annotations

import asyncio
import json
import struct
import sys
import types
from pathlib import Path
from unittest import mock

import pytest
from textual.widgets import Button, Label, Select, Switch
from textual.widgets._select import SelectOverlay

from smart_autosorter.cli.model_cli import handle_model_command
from smart_autosorter.config import AppSettings
from smart_autosorter.core.analyzer_strategies import (
    GenerativeNamingStrategy,
    clustering_registry,
)
from smart_autosorter.core.downloader import (
    DownloadManager,
    inspect_generative_runtime_state,
    validate_gguf_file,
)
from smart_autosorter.core.hashes_registry import HASHES
from smart_autosorter.core.pipeline import SortPipeline
from smart_autosorter.core.session import AppSession
from smart_autosorter.core.shared_registry import SharedModelRegistry
from smart_autosorter.main import build_parser, handle_scan_command, handle_sort_command
from smart_autosorter.ui.ai_runtime import (
    is_mock_or_degraded_session,
    should_auto_rescan_mock_session,
    trigger_ai_active_rescan_if_eligible,
)
from smart_autosorter.ui.layout import ModalBox
from smart_autosorter.ui.modals.models import ModelManagerModal
from smart_autosorter.ui.modals.settings import SettingsModal
from smart_autosorter.ui.tui import AutoSorterTUI


def _write_valid_gguf(path: Path, version: int = 3) -> Path:
    """Write a minimal structurally valid GGUF binary whose digest differs from pinned registry hashes."""
    payload = b"GGUF" + struct.pack("<IQQ", version, 1, 2) + b"custom-user-gguf-weights"
    path.write_bytes(payload)
    return path


def test_ac1_ai_assisted_naming_under_standard_semantic_uses_onnx_without_generative_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC 1 & Req 1: AI_ASSISTED_NAMING=True with SORTING_STRATEGY='default' extracts ONNX keyphrases and emits zero fallback warnings."""
    monkeypatch.delenv("GENERATIVE_NAMING_PATH", raising=False)
    ws = tmp_path / "semantic_ws"
    ws.mkdir()
    doc_file = ws / "scan_001.txt"
    doc_file.write_text(
        "Quarterly photovoltaic inverter efficiency telemetry and solar grid report 2026-03-15.",
        encoding="utf-8",
    )

    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    settings.AI_CONSENT_GRANTED = True
    settings.SORTING_STRATEGY = "default"
    settings.AI_ASSISTED_NAMING = True
    settings.CONTEXTUAL_RENAMING = True

    registry = SharedModelRegistry.get_instance()
    with registry._lock:
        registry._model_health.clear()

    def _fake_vectors_batch(
        texts: list[str] | dict[str, str], **_kwargs: object
    ) -> list[list[float]] | dict[str, list[float]]:
        if isinstance(texts, dict):
            return {k: [1.0, 0.0, 0.0] for k in texts}
        out: list[list[float]] = []
        for idx, txt in enumerate(texts):
            if "photovoltaic" in txt.lower() or idx == 0:
                out.append([1.0, 0.0, 0.0])
            else:
                out.append([0.6, 0.4, 0.0])
        return out

    session = AppSession(settings, base_dir=str(ws))
    try:
        # Must NOT route to generative strategy when SORTING_STRATEGY == 'default'
        assert session.analyzer.strategy_name == "default"

        fake_emb = mock.MagicMock()
        fake_emb.is_mock = False
        fake_emb.is_degraded = False
        fake_emb.is_reconstruction_active.return_value = False
        fake_emb.get_vectors_batch.side_effect = _fake_vectors_batch
        session.analyzer.embedding_manager = fake_emb

        plan = SortPipeline(session).plan()
        assert plan.model_status == "HEALTHY"
        assert plan.degradation_reason is None
        assert plan.recovery_action is None
        assert fake_emb.get_vectors_batch.called

        # Verify TUI scan worker emits zero degraded fallback toasts
        async def _verify_zero_toasts() -> None:
            tui = AutoSorterTUI(settings=settings, base_dir=str(ws), skip_wizard=True)
            async with tui.run_test(size=(100, 34)) as pilot:
                await pilot.pause()
                with (
                    mock.patch.object(tui, "notify") as spy_notify,
                    mock.patch(
                        "smart_autosorter.core.pipeline.SortPipeline.plan",
                        return_value=plan,
                    ),
                ):
                    worker = tui.run_scan_worker()
                    await worker.wait()
                    await pilot.pause()
                    degraded_calls = [
                        call
                        for call in spy_notify.call_args_list
                        if "degraded fallback" in str(call).lower()
                    ]
                    assert degraded_calls == []

        asyncio.run(_verify_zero_toasts())
    finally:
        session.close()
        with registry._lock:
            registry._model_health.clear()


def test_ac2_settings_modal_gates_generative_ai_and_toggles_ai_assisted_naming_independently(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC 2 & Reqs 2-3: Without local GGUF weights, SettingsModal disables Generative AI, shows setup instructions, and saves AI_ASSISTED_NAMING independently."""
    monkeypatch.delenv("GENERATIVE_NAMING_PATH", raising=False)
    monkeypatch.delitem(sys.modules, "llama_cpp", raising=False)
    DownloadManager.reset_instance()

    async def _run() -> None:
        settings = AppSettings(filepath=str(tmp_path / "settings.json"))
        settings.AI_CONSENT_GRANTED = True
        settings.SORTING_STRATEGY = "default"
        settings.AI_ASSISTED_NAMING = False

        app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path), skip_wizard=True)
        async with app.run_test(size=(100, 38)) as pilot:
            app.action_open_settings()
            await pilot.pause()
            modal = app.screen
            assert isinstance(modal, SettingsModal)

            # Generative AI option is disabled in SelectOverlay
            sel = modal.query_one("#select-strategy", Select)
            overlay = sel.query_one(SelectOverlay)
            gen_idx = next(
                i for i, (_lbl, val) in enumerate(sel._options) if val == "generative"
            )
            assert overlay.get_option_at_index(gen_idx).disabled is True

            # Guidance explicitly mentions Model Manager, GENERATIVE_MODEL_PATH, and smart-autosorter[ml]
            guidance_lbl = modal.query_one("#lbl-gguf-setup-guidance", Label)
            guidance_text = str(guidance_lbl.render())
            assert guidance_lbl.display is True
            assert "Model Manager" in guidance_text
            assert "GENERATIVE_MODEL_PATH" in guidance_text
            assert "GENERATIVE_NAMING_PATH" not in guidance_text
            assert "smart-autosorter[ml]" in guidance_text

            # Programmatic selection of 'generative' is rejected back to 'default'
            sel.value = "generative"
            await pilot.pause()
            assert sel.value == "default"

            # AI Assisted Naming toggles and persists independently under 'default' strategy
            sw_assisted = modal.query_one("#switch-ai-assisted-naming", Switch)
            assert sw_assisted.disabled is False
            assert sw_assisted.value is False
            sw_assisted.value = True
            await pilot.pause()

            modal.query_one("#btn-save", Button).press()
            await pilot.pause()

            assert settings.SORTING_STRATEGY == "default"
            assert settings.AI_ASSISTED_NAMING is True

    asyncio.run(_run())


def test_ac3_onnx_download_completion_does_not_loop_rescan_when_gguf_weights_absent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC 3 & Req 7: Completing ONNX download does not trigger auto-rescan when fallback came from generative_naming, only when onnx_embeddings degraded."""
    monkeypatch.delenv("GENERATIVE_NAMING_PATH", raising=False)
    ws = tmp_path / "rescan_ws"
    ws.mkdir()
    (ws / "note.txt").write_text(" Budget forecast memo ", encoding="utf-8")

    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    settings.AI_CONSENT_GRANTED = True
    settings.SORTING_STRATEGY = "generative"

    registry = SharedModelRegistry.get_instance()
    with registry._lock:
        registry._model_health.clear()

    # Case 1: Live session has healthy ONNX embeddings, but generative_naming degraded due to missing GGUF
    registry.record_model_health(
        "generative_naming",
        status="DEGRADED_FALLBACK",
        failure_reason="GGUF missing",
        suggested_recovery_action="CONFIGURE_GENERATIVE_MODEL",
    )

    host = mock.MagicMock()
    host.settings = settings
    host.base_dir = str(ws)
    host.source_dirs = [str(ws)]
    host._daemon_is_moving = False
    host._running_pipeline_worker.return_value = None
    host._manual_plan_edits = {}
    host.locked_files = {}
    host._has_file_nodes.return_value = True

    healthy_emb = mock.MagicMock()
    healthy_emb.is_mock = False
    healthy_emb.is_degraded = False
    session_obj = mock.MagicMock()
    session_obj.is_mock = False
    session_obj.analyzer.embedding_manager = healthy_emb
    host.app_session = session_obj

    degraded_gen_plan = mock.MagicMock()
    degraded_gen_plan.model_status = "DEGRADED_FALLBACK"
    degraded_gen_plan.recovery_action = "CONFIGURE_GENERATIVE_MODEL"
    degraded_gen_plan.items.return_value = []
    host.plan = degraded_gen_plan

    with mock.patch(
        "smart_autosorter.core.downloader.get_ai_runtime_state",
        return_value={"state": "active", "badge": "[AI: Active]"},
    ):
        assert is_mock_or_degraded_session(host) is False
        assert should_auto_rescan_mock_session(host) is False
        trigger_ai_active_rescan_if_eligible(host)
        host._start_scan.assert_not_called()

    # Case 2: ONNX embeddings itself degraded -> completing ONNX download DOES trigger a single upgrade rescan
    healthy_emb.is_degraded = True
    with mock.patch(
        "smart_autosorter.core.downloader.get_ai_runtime_state",
        return_value={"state": "active", "badge": "[AI: Active]"},
    ):
        with mock.patch(
            "smart_autosorter.ui.ai_runtime.plan_has_manual_modifications",
            return_value=False,
        ):
            assert is_mock_or_degraded_session(host) is True
            assert should_auto_rescan_mock_session(host) is True
            trigger_ai_active_rescan_if_eligible(host)
            host._start_scan.assert_called_once()

    with registry._lock:
        registry._model_health.clear()


def test_ac4_custom_generative_naming_path_passes_structural_validation_and_enables_generative_ai(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC 4 & Reqs 3, 5, 6: Custom GENERATIVE_NAMING_PATH (dir or file) validates structurally without failing against HASHES['generative_naming'] and enables Generative AI."""
    import hashlib

    gguf_dir = tmp_path / "user_gguf_bundle"
    gguf_dir.mkdir()
    gguf_file = _write_valid_gguf(gguf_dir / "custom_qwen.gguf")

    # Confirm custom GGUF digest does NOT match pinned HASHES["generative_naming"]
    digest = hashlib.sha256(gguf_file.read_bytes()).hexdigest()
    assert digest not in HASHES["generative_naming"].values()

    valid, detail = validate_gguf_file(str(gguf_file))
    assert valid is True
    assert "GGUF v3" in detail

    # 1. With valid GGUF via directory path but llama_cpp absent -> MISSING_ML_EXTRA / INSTALL_ML_EXTRA
    monkeypatch.setenv("GENERATIVE_NAMING_PATH", str(gguf_dir))
    monkeypatch.delitem(sys.modules, "llama_cpp", raising=False)
    DownloadManager.reset_instance()
    with mock.patch("importlib.util.find_spec", return_value=None):
        state_no_ml = inspect_generative_runtime_state()
        assert state_no_ml["gguf_valid"] is True
        assert state_no_ml["llama_cpp_available"] is False
        assert state_no_ml["ready"] is False
        assert state_no_ml["status"] == "MISSING_ML_EXTRA"
        assert state_no_ml["recovery_action"] == "INSTALL_ML_EXTRA"

        strat = GenerativeNamingStrategy(model_path=str(gguf_dir))
        plan, _err = strat.generate_plan(
            ["a.txt", "b.txt"],
            ["invoice payment alpha", "invoice payment beta"],
            max_folders=2,
            stop_words=set(),
        )
        assert plan.model_status == "DEGRADED_FALLBACK"
        assert plan.recovery_action == "INSTALL_ML_EXTRA"

    # 2. With valid GGUF (both directory and direct .gguf file) + llama_cpp installed -> READY & enabled in SettingsModal
    monkeypatch.setenv("GENERATIVE_NAMING_PATH", str(gguf_file))
    monkeypatch.setitem(sys.modules, "llama_cpp", types.ModuleType("llama_cpp"))
    DownloadManager.reset_instance()

    state_ready = inspect_generative_runtime_state()
    assert state_ready["ready"] is True
    assert state_ready["status"] == "READY"
    assert state_ready["recovery_action"] is None

    # Pre-plan validation on GenerativeNamingStrategy passes without HashVerificationError
    strat_ready = clustering_registry.get_strategy("generative")
    assert isinstance(strat_ready, GenerativeNamingStrategy)
    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    settings.AI_CONSENT_GRANTED = True
    settings.SORTING_STRATEGY = "generative"
    session = AppSession(settings, base_dir=str(tmp_path))
    try:
        assert session.analyzer.strategy_name == "generative"
        strat_ready._validate_generative_runtime_before_plan()
        assert strat_ready.is_degraded is False
        assert strat_ready.degradation_state == "HEALTHY"
    finally:
        session.close()

    async def _verify_settings_enabled() -> None:
        settings_ui = AppSettings(filepath=str(tmp_path / "ui_settings.json"))
        settings_ui.AI_CONSENT_GRANTED = True
        settings_ui.SORTING_STRATEGY = "default"
        settings_ui.AI_ASSISTED_NAMING = False
        app = AutoSorterTUI(
            settings=settings_ui, base_dir=str(tmp_path), skip_wizard=True
        )
        async with app.run_test(size=(100, 38)) as pilot:
            app.action_open_settings()
            await pilot.pause()
            modal = app.screen
            assert isinstance(modal, SettingsModal)
            sel = modal.query_one("#select-strategy", Select)
            overlay = sel.query_one(SelectOverlay)
            gen_idx = next(
                i for i, (_lbl, val) in enumerate(sel._options) if val == "generative"
            )
            assert overlay.get_option_at_index(gen_idx).disabled is False
            sel.value = "generative"
            await pilot.pause()
            modal.query_one("#btn-save", Button).press()
            await pilot.pause()
            assert settings_ui.SORTING_STRATEGY == "generative"
            assert settings_ui.AI_ASSISTED_NAMING is False

    asyncio.run(_verify_settings_enabled())


def test_req4_model_manager_modal_and_cli_model_status_expose_separate_onnx_and_gguf_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Req 4: ModelManagerModal (including 58x24 viewport) and `model status` CLI show separate ONNX and GGUF readiness."""
    monkeypatch.delenv("GENERATIVE_NAMING_PATH", raising=False)
    monkeypatch.delitem(sys.modules, "llama_cpp", raising=False)
    DownloadManager.reset_instance()

    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    settings.AI_CONSENT_GRANTED = True

    # 1. CLI `model status --json`
    parser = build_parser()
    args_json = parser.parse_args(
        ["model", "status", "--model-dir", str(tmp_path / "onnx_dir"), "--json"]
    )
    with pytest.raises(SystemExit) as exc_json:
        handle_model_command(args_json, settings)
    assert exc_json.value.code == 0
    payload = json.loads(capsys.readouterr().out)
    assert "onnx_embeddings" in payload
    assert "generative_naming" in payload
    assert payload["onnx_embeddings"]["ready"] is False
    assert payload["generative_naming"]["ready"] is False
    assert payload["generative_naming"]["status"] == "NOT_CONFIGURED"
    assert (
        payload["generative_naming"]["recovery_action"] == "CONFIGURE_GENERATIVE_MODEL"
    )

    # 2. CLI `model status` human output
    args_human = parser.parse_args(
        ["model", "status", "--model-dir", str(tmp_path / "onnx_dir")]
    )
    with pytest.raises(SystemExit) as exc_human:
        handle_model_command(args_human, settings)
    assert exc_human.value.code == 0
    human_out = capsys.readouterr().out
    assert "ONNX Embeddings:" in human_out
    assert "Generative GGUF:" in human_out
    assert "GENERATIVE_NAMING_PATH" in human_out

    # 3. ModelManagerModal across standard and 58x24 narrow/compact viewports
    async def _check_modal() -> None:
        for size in ((100, 34), (58, 24)):
            app = AutoSorterTUI(
                settings=settings, base_dir=str(tmp_path), skip_wizard=True
            )
            async with app.run_test(size=size) as pilot:
                modal = ModelManagerModal(settings)
                app.push_screen(modal)
                await pilot.pause()
                onnx_lbl = str(modal.query_one("#lbl-model-status", Label).render())
                gguf_lbl = str(modal.query_one("#lbl-gguf-status", Label).render())
                gguf_guide = str(modal.query_one("#lbl-gguf-guidance", Label).render())
                assert "Status:" in onnx_lbl
                assert "GGUF Status:" in gguf_lbl
                assert "GENERATIVE_NAMING_PATH" in gguf_guide
                box = modal.query_one(".modal-box", ModalBox)
                assert box.max_scroll_y == 0
                assert box.region.height <= size[1]

    asyncio.run(_check_modal())


def test_ac5_cli_scan_and_sort_expose_degraded_fallback_json_and_stderr_warning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """AC 5 & Reqs 5, 8: CLI scan/sort --strategy generative without GGUF returns DEGRADED_FALLBACK + CONFIGURE_GENERATIVE_MODEL and prints stderr warning in human mode."""
    monkeypatch.delenv("GENERATIVE_NAMING_PATH", raising=False)
    ws = tmp_path / "cli_gen_ws"
    ws.mkdir()
    for i in range(3):
        (ws / f"invoice_{i}.txt").write_text(
            f"Vendor billing statement #{i} amount due 2026-04-0{i + 1}.",
            encoding="utf-8",
        )

    registry = SharedModelRegistry.get_instance()
    with registry._lock:
        registry._model_health.clear()

    parser = build_parser()

    # 1. `scan --strategy generative --json`
    settings_scan_json = AppSettings(filepath=str(tmp_path / "s1.json"))
    settings_scan_json.AI_CONSENT_GRANTED = True
    args_scan_json = parser.parse_args(
        ["scan", str(ws), "--strategy", "generative", "--json"]
    )
    with pytest.raises(SystemExit) as exc1:
        handle_scan_command(args_scan_json, settings_scan_json)
    assert exc1.value.code == 0
    scan_json = json.loads(capsys.readouterr().out)
    assert scan_json["model_status"] == "DEGRADED_FALLBACK"
    assert scan_json["degradation_reason"]
    assert scan_json["recovery_action"] == "CONFIGURE_GENERATIVE_MODEL"

    # 2. `scan --strategy generative` human mode -> stderr fallback warning
    settings_scan_human = AppSettings(filepath=str(tmp_path / "s2.json"))
    settings_scan_human.AI_CONSENT_GRANTED = True
    args_scan_human = parser.parse_args(["scan", str(ws), "--strategy", "generative"])
    with pytest.raises(SystemExit) as exc2:
        handle_scan_command(args_scan_human, settings_scan_human)
    assert exc2.value.code == 0
    captured_scan_human = capsys.readouterr()
    assert "degraded to fallback mode" in captured_scan_human.err.lower()
    assert "CONFIGURE_GENERATIVE_MODEL" in captured_scan_human.err

    # 3. `sort --strategy generative --dry-run --json`
    settings_sort_json = AppSettings(filepath=str(tmp_path / "s3.json"))
    settings_sort_json.AI_CONSENT_GRANTED = True
    args_sort_json = parser.parse_args(
        ["sort", str(ws), "--strategy", "generative", "--dry-run", "--json"]
    )
    with pytest.raises(SystemExit) as exc3:
        handle_sort_command(args_sort_json, settings_sort_json)
    assert exc3.value.code == 0
    sort_json = json.loads(capsys.readouterr().out)
    assert sort_json["model_status"] == "DEGRADED_FALLBACK"
    assert sort_json["degradation_reason"]
    assert sort_json["recovery_action"] == "CONFIGURE_GENERATIVE_MODEL"

    # 4. `sort --strategy generative --dry-run` human mode -> stderr fallback warning
    settings_sort_human = AppSettings(filepath=str(tmp_path / "s4.json"))
    settings_sort_human.AI_CONSENT_GRANTED = True
    args_sort_human = parser.parse_args(
        ["sort", str(ws), "--strategy", "generative", "--dry-run"]
    )
    with pytest.raises(SystemExit) as exc4:
        handle_sort_command(args_sort_human, settings_sort_human)
    assert exc4.value.code == 0
    captured_sort_human = capsys.readouterr()
    assert "degraded to fallback mode" in captured_sort_human.err.lower()
    assert "CONFIGURE_GENERATIVE_MODEL" in captured_sort_human.err

    with registry._lock:
        registry._model_health.clear()


def test_clustering_registry_generative_singleton_recovers_from_degraded_to_healthy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cached GenerativeNamingStrategy singleton refreshes implicit model_path and resets degradation state."""
    monkeypatch.delenv("GENERATIVE_NAMING_PATH", raising=False)
    monkeypatch.delitem(sys.modules, "llama_cpp", raising=False)

    strat = clustering_registry.get_strategy("generative")
    assert isinstance(strat, GenerativeNamingStrategy)
    strat._validate_generative_runtime_before_plan()
    assert strat.is_degraded is True
    assert strat.degradation_state == "DEGRADED_FALLBACK"

    gguf_file = _write_valid_gguf(tmp_path / "recovered_qwen.gguf")
    monkeypatch.setenv("GENERATIVE_NAMING_PATH", str(gguf_file))
    monkeypatch.setitem(sys.modules, "llama_cpp", types.ModuleType("llama_cpp"))

    strat_same = clustering_registry.get_strategy("generative")
    assert strat_same is strat
    strat_same._validate_generative_runtime_before_plan()
    assert strat_same.model_path == str(gguf_file)
    assert strat_same.is_degraded is False
    assert strat_same.degradation_state == "HEALTHY"
    assert strat_same.degradation_reason is None
    assert strat_same.suggested_recovery_action is None


def test_singleton_generative_strategy_recovers_after_degraded_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Singleton GenerativeNamingStrategy clears DEGRADED_FALLBACK when reconfigured with valid GGUF weights."""
    monkeypatch.delenv("GENERATIVE_NAMING_PATH", raising=False)
    ws = tmp_path / "recover_ws"
    ws.mkdir()
    (ws / "invoice_a.txt").write_text("Quarterly invoice alpha 2026.", encoding="utf-8")
    (ws / "invoice_b.txt").write_text("Quarterly invoice beta 2026.", encoding="utf-8")

    # 1. Degrade the process-wide singleton strategy via a session with missing GGUF weights.
    strat = clustering_registry.get_strategy("generative")
    assert isinstance(strat, GenerativeNamingStrategy)

    degraded_settings = AppSettings(filepath=str(tmp_path / "degraded_settings.json"))
    degraded_settings.AI_CONSENT_GRANTED = True
    degraded_settings.SORTING_STRATEGY = "generative"
    degraded_session = AppSession(degraded_settings, base_dir=str(ws))
    try:
        strat._validate_generative_runtime_before_plan()
        assert strat.is_degraded is True
        assert strat.degradation_state == "DEGRADED_FALLBACK"
        assert (
            SharedModelRegistry.get_instance()
            .get_model_health("generative_naming")
            .get("status")
            == "DEGRADED_FALLBACK"
        )
    finally:
        degraded_session.close()

    # 2. Reconfigure GENERATIVE_NAMING_PATH to a valid custom GGUF + llama_cpp in the same process.
    gguf_file = _write_valid_gguf(tmp_path / "recovered-qwen.gguf")
    monkeypatch.setenv("GENERATIVE_NAMING_PATH", str(gguf_file))
    monkeypatch.setitem(sys.modules, "llama_cpp", types.ModuleType("llama_cpp"))

    recovered_settings = AppSettings(filepath=str(tmp_path / "recovered_settings.json"))
    recovered_settings.AI_CONSENT_GRANTED = True
    recovered_settings.SORTING_STRATEGY = "generative"
    recovered_session = AppSession(recovered_settings, base_dir=str(ws))
    try:
        assert clustering_registry.get_strategy("generative") is strat
        strat._validate_generative_runtime_before_plan()
        assert strat.is_degraded is False
        assert strat.degradation_state == "HEALTHY"
        assert strat.degradation_reason is None
        assert strat.suggested_recovery_action is None
        assert strat._gguf_failed is False
        assert (
            SharedModelRegistry.get_instance()
            .get_model_health("generative_naming")
            .get("status")
            == "HEALTHY"
        )
    finally:
        recovered_session.close()
    assert strat.is_degraded is False
    assert strat.degradation_state == "HEALTHY"
