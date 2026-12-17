"""Regression tests for off-thread TUI model inspection and WizardModal timer gating."""

from __future__ import annotations

import asyncio
import threading
import time
from pathlib import Path
from unittest.mock import patch

import pytest
from textual.widgets import Checkbox, Label, Select, Switch
from textual.widgets._select import SelectOverlay
from textual.worker import WorkerCancelled

from app.config import AppSettings
from app.core.downloader import DownloadManager, DownloadState
from app.ui.ai_runtime import (
    ModelInspectionCoordinator,
    reset_model_inspection_coordinator,
)
from app.ui.modals.models import ModelManagerModal
from app.ui.modals.settings import SettingsModal
from app.ui.modals.wizard import WizardModal
from app.ui.tui import AutoSorterTUI

pytestmark = pytest.mark.xdist_group(name="tui_model_inspection")


@pytest.fixture(autouse=True)
def _reset_singletons():
    DownloadManager.reset_instance()
    reset_model_inspection_coordinator()
    yield
    DownloadManager.reset_instance()
    reset_model_inspection_coordinator()


def test_coordinator_deduplicates_concurrent_requests_and_tracks_generations():
    """Concurrent requests for the same inspection key share one worker thread; generations are monotonic."""

    async def _run() -> None:
        coordinator = ModelInspectionCoordinator()
        g1 = coordinator.next_generation()
        g2 = coordinator.next_generation()
        assert g2 > g1

        call_count = 0
        worker_threads: list[int] = []
        loop_thread = threading.get_ident()
        release = threading.Event()
        started = threading.Event()

        def _slow_ai_state(settings=None, model_dir=None):
            nonlocal call_count
            call_count += 1
            worker_threads.append(threading.get_ident())
            started.set()
            release.wait(timeout=2.0)
            return {
                "state": "active",
                "badge": "[AI: Active]",
                "verified": True,
                "onnxruntime_available": True,
                "consent_granted": True,
            }

        settings = AppSettings()
        settings._settings_model.AI_CONSENT_GRANTED = True

        with patch(
            "app.core.downloader.get_ai_runtime_state", side_effect=_slow_ai_state
        ):
            t1 = asyncio.create_task(coordinator.get_ai_runtime_state(settings))
            t2 = asyncio.create_task(coordinator.get_ai_runtime_state(settings))
            await asyncio.to_thread(started.wait, 2.0)
            # Yield once so t2 attaches to the in-flight task before releasing
            await asyncio.sleep(0.01)
            release.set()
            r1, r2 = await asyncio.gather(t1, t2)

        assert call_count == 1
        assert worker_threads == [worker_threads[0]]
        assert worker_threads[0] != loop_thread
        assert r1["badge"] == "[AI: Active]"
        assert r2["badge"] == "[AI: Active]"
        # Returned dicts are independent copies
        r1["badge"] = "mutated"
        assert r2["badge"] == "[AI: Active]"

    asyncio.run(_run())


def test_all_four_tui_surfaces_run_model_checks_off_event_loop(tmp_path: Path):
    """SettingsModal, ModelManagerModal, WizardModal, and SortifyApp poller must run inspections off-thread."""

    async def _run() -> None:
        loop_thread = threading.get_ident()
        observed_threads: dict[str, list[int]] = {
            "ai_runtime": [],
            "local_bundle": [],
            "generative": [],
            "easyocr": [],
            "whisper": [],
        }

        def _fake_ai_runtime(settings=None, model_dir=None):
            observed_threads["ai_runtime"].append(threading.get_ident())
            time.sleep(0.08)
            return {
                "state": "fallback",
                "badge": "[AI: Fallback]",
                "consent_granted": True,
                "onnxruntime_available": True,
                "verified": False,
                "disk_bundle_status": "missing",
                "detail": "Missing model weights",
                "size_bytes": 0,
            }

        def _fake_local_bundle(model_dir=None):
            observed_threads["local_bundle"].append(threading.get_ident())
            time.sleep(0.08)
            return {
                "model_dir": str(tmp_path),
                "verified": False,
                "onnxruntime_available": True,
                "bundle_status": "missing",
                "disk_bundle_status": "missing",
                "detail": "Missing",
                "is_downloading": False,
                "progress_percent": 0.0,
                "status_text": "",
                "error": None,
                "size_bytes": 0,
                "files": {},
            }

        def _fake_generative(settings=None):
            observed_threads["generative"].append(threading.get_ident())
            time.sleep(0.08)
            return {
                "ready": False,
                "status": "NOT_CONFIGURED",
                "gguf_valid": False,
                "llama_cpp_available": False,
                "model_path": "",
                "gguf_file": "",
                "size_bytes": 0,
                "detail": "Not configured",
            }

        def _fake_easyocr(settings=None):
            observed_threads["easyocr"].append(threading.get_ident())
            time.sleep(0.08)
            return {
                "ready": False,
                "status": "WEIGHTS_MISSING",
                "display_dir": str(tmp_path),
                "detail": "Missing weights",
            }

        def _fake_whisper(settings=None):
            observed_threads["whisper"].append(threading.get_ident())
            time.sleep(0.08)
            return {
                "ready": False,
                "status": "UNAVAILABLE",
                "whisper_available": False,
                "ffmpeg_available": False,
                "detail": "Unavailable",
            }

        settings = AppSettings(filepath=str(tmp_path / "settings.json"))
        settings._settings_model.AI_CONSENT_GRANTED = True
        app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path), skip_wizard=True)

        # Measure event-loop heartbeat while opening all three modals and polling
        heartbeat_lags_ms: list[float] = []
        stop_heartbeat = False

        async def _heartbeat() -> None:
            interval = 0.005
            while not stop_heartbeat:
                t0 = time.perf_counter()
                await asyncio.sleep(interval)
                lag_ms = max(0.0, (time.perf_counter() - t0 - interval) * 1000.0)
                heartbeat_lags_ms.append(lag_ms)

        with (
            patch(
                "app.core.downloader.get_ai_runtime_state",
                side_effect=_fake_ai_runtime,
            ),
            patch(
                "app.core.downloader.inspect_local_model_bundle",
                side_effect=_fake_local_bundle,
            ),
            patch(
                "app.core.downloader.inspect_generative_runtime_state",
                side_effect=_fake_generative,
            ),
            patch(
                "app.core.model_registry.inspect_easyocr_runtime_state",
                side_effect=_fake_easyocr,
            ),
            patch(
                "app.core.model_registry.inspect_whisper_runtime_state",
                side_effect=_fake_whisper,
            ),
        ):
            async with app.run_test(size=(100, 34)) as pilot:
                hb_task = asyncio.create_task(_heartbeat())
                try:
                    # 1. SortifyApp poller
                    app._last_ai_poll_token = None
                    app._poll_ai_provisioning_status()
                    await app.workers.wait_for_complete()

                    # 2. SettingsModal
                    app.action_open_settings()
                    await pilot.pause(0.02)
                    await app.workers.wait_for_complete()
                    settings_modal = app.screen
                    assert isinstance(settings_modal, SettingsModal)
                    sel = settings_modal.query_one("#select-strategy", Select)
                    overlay = sel.query_one(SelectOverlay)
                    gen_idx = next(
                        i
                        for i, (_lbl, val) in enumerate(sel._options)
                        if val == "generative"
                    )
                    assert overlay.get_option_at_index(gen_idx).disabled is True
                    settings_modal.dismiss()
                    await pilot.pause(0.02)

                    # 3. ModelManagerModal
                    app.action_open_model_manager()
                    await pilot.pause(0.02)
                    await app.workers.wait_for_complete()
                    mm = app.screen
                    assert isinstance(mm, ModelManagerModal)
                    assert "Not Configured" in str(
                        mm.query_one("#lbl-gguf-status", Label).content
                    )
                    mm.dismiss()
                    await pilot.pause(0.02)

                    # 4. WizardModal
                    wiz = WizardModal(settings)
                    app.push_screen(wiz)
                    await pilot.pause(0.02)
                    await app.workers.wait_for_complete()
                    assert "Missing local model weights" in str(
                        wiz.query_one("#lbl-wizard-model-status", Label).render()
                    )
                    wiz.dismiss()
                    await pilot.pause(0.02)
                finally:
                    stop_heartbeat = True
                    await hb_task

        # Every single inspection MUST have executed off the event-loop thread
        for name, tids in observed_threads.items():
            assert len(tids) >= 1, f"Expected {name} to be invoked at least once"
            assert all(tid != loop_thread for tid in tids), (
                f"{name} ran synchronously on the Textual event loop thread!"
            )

        # Event loop was never stalled by the 80 ms simulated hashing calls
        # (60 ms ceiling leaves headroom for branch-coverage tracing of Textual layout frames)
        assert heartbeat_lags_ms, "Expected heartbeat samples"
        sorted_lags = sorted(heartbeat_lags_ms)
        median_lag = sorted_lags[len(sorted_lags) // 2]
        assert median_lag < 60.0, (
            f"Event loop stalled (median heartbeat lag {median_lag:.2f} ms)"
        )

    asyncio.run(_run())


def test_wizard_modal_20_unchanged_ticks_zero_stat_and_zero_label_updates(
    tmp_path: Path,
):
    """20 consecutive unchanged timer ticks in WizardModal execute zero os.stat and zero Label.update calls."""

    async def _run() -> None:
        settings = AppSettings(filepath=str(tmp_path / "settings.json"))
        settings._settings_model.AI_CONSENT_GRANTED = True
        app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path), skip_wizard=True)

        async with app.run_test(size=(100, 34)) as pilot:
            modal = WizardModal(settings)
            await app.push_screen(modal)
            await pilot.pause()
            await app.workers.wait_for_complete()
            await pilot.pause()
            await app.workers.wait_for_complete()
            assert modal._last_model_status_token is not None

            status_lbl = modal.query_one("#lbl-wizard-model-status", Label)
            with (
                patch("os.stat") as mock_stat,
                patch("os.lstat") as mock_lstat,
                patch.object(
                    status_lbl, "update", wraps=status_lbl.update
                ) as mock_update,
            ):
                for _ in range(20):
                    modal._refresh_model_status_label()
                await app.workers.wait_for_complete()
                stat_calls = mock_stat.call_count
                lstat_calls = mock_lstat.call_count
                update_calls = mock_update.call_count
            assert stat_calls == 0
            assert lstat_calls == 0
            assert update_calls == 0

            # Toggling defer-download checkbox changes the token and refreshes off-thread
            chk_defer = modal.query_one("#chk-defer-download", Checkbox)
            chk_defer.value = True
            await pilot.pause(0.05)
            await app.workers.wait_for_complete()
            await pilot.pause(0.05)
            assert "deferred" in str(status_lbl.render()).lower()

            # Toggling consent switch off changes the token and refreshes off-thread
            sw_consent = modal.query_one("#switch-consent", Switch)
            sw_consent.value = False
            await pilot.pause(0.05)
            await app.workers.wait_for_complete()
            await pilot.pause(0.05)
            assert "AI disabled" in str(status_lbl.render())

    asyncio.run(_run())


def test_closing_modals_while_inspection_workers_in_flight_is_safe(tmp_path: Path):
    """Closing SettingsModal, ModelManagerModal, and WizardModal while workers are blocked raises no errors."""

    async def _run() -> None:
        gate = threading.Event()
        started = threading.Event()

        def _blocking_ai_state(settings=None, model_dir=None):
            started.set()
            gate.wait(timeout=2.0)
            return {
                "state": "fallback",
                "badge": "[AI: Fallback]",
                "consent_granted": True,
                "onnxruntime_available": True,
                "verified": False,
                "disk_bundle_status": "missing",
                "detail": "Missing",
                "size_bytes": 0,
            }

        def _blocking_bundle(model_dir=None):
            started.set()
            gate.wait(timeout=2.0)
            return {
                "model_dir": str(tmp_path),
                "verified": False,
                "onnxruntime_available": True,
                "bundle_status": "missing",
                "disk_bundle_status": "missing",
                "detail": "Missing",
                "is_downloading": False,
                "progress_percent": 0.0,
                "status_text": "",
                "error": None,
                "size_bytes": 0,
                "files": {},
            }

        def _blocking_gen(settings=None):
            gate.wait(timeout=2.0)
            return {
                "ready": False,
                "status": "NOT_CONFIGURED",
                "gguf_valid": False,
                "llama_cpp_available": False,
                "model_path": "",
                "gguf_file": "",
                "size_bytes": 0,
                "detail": "Not configured",
            }

        settings = AppSettings(filepath=str(tmp_path / "settings.json"))
        settings._settings_model.AI_CONSENT_GRANTED = True
        app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path), skip_wizard=True)

        with (
            patch(
                "app.core.downloader.get_ai_runtime_state",
                side_effect=_blocking_ai_state,
            ),
            patch(
                "app.core.downloader.inspect_local_model_bundle",
                side_effect=_blocking_bundle,
            ),
            patch(
                "app.core.downloader.inspect_generative_runtime_state",
                side_effect=_blocking_gen,
            ),
        ):
            async with app.run_test(size=(100, 34)) as pilot:

                async def _drain_workers_ignoring_cancelled() -> None:
                    for _ in range(20):
                        if not list(app.workers):
                            return
                        try:
                            await app.workers.wait_for_complete()
                            return
                        except WorkerCancelled:
                            # Dismissing a modal cancels workers owned by that
                            # modal; yield so done callbacks remove them and
                            # continue draining any remaining workers while
                            # letting WorkerFailed propagate.
                            await asyncio.sleep(0)

                # 1. SettingsModal dismissed while worker is blocked
                started.clear()
                gate.clear()
                app.action_open_settings()
                await pilot.pause(0.02)
                await asyncio.to_thread(started.wait, 1.0)
                settings_modal = app.screen
                assert isinstance(settings_modal, SettingsModal)
                settings_modal.dismiss()
                await pilot.pause(0.02)
                gate.set()
                await _drain_workers_ignoring_cancelled()
                await pilot.pause(0.02)

                # 2. ModelManagerModal dismissed while worker is blocked
                started.clear()
                gate.clear()
                app.action_open_model_manager()
                await pilot.pause(0.02)
                await asyncio.to_thread(started.wait, 1.0)
                mm = app.screen
                assert isinstance(mm, ModelManagerModal)
                mm.dismiss()
                await pilot.pause(0.02)
                gate.set()
                await _drain_workers_ignoring_cancelled()
                await pilot.pause(0.02)

                # 3. WizardModal dismissed while worker is blocked
                started.clear()
                gate.clear()
                wiz = WizardModal(settings)
                app.push_screen(wiz)
                await pilot.pause(0.02)
                await asyncio.to_thread(started.wait, 1.0)
                wiz.dismiss()
                await pilot.pause(0.02)
                gate.set()
                await _drain_workers_ignoring_cancelled()
                await pilot.pause(0.02)

    asyncio.run(_run())


def test_stale_generation_result_does_not_overwrite_newer_ui_state(tmp_path: Path):
    """An older slow worker finishing after a newer worker must not overwrite newer SettingsModal state."""

    async def _run() -> None:
        release_first = threading.Event()
        first_started = threading.Event()
        gen_call = 0

        def _ordered_gen(settings=None):
            nonlocal gen_call
            gen_call += 1
            if gen_call == 1:
                first_started.set()
                release_first.wait(timeout=2.0)
                return {
                    "ready": False,
                    "status": "NOT_CONFIGURED",
                    "gguf_valid": False,
                    "llama_cpp_available": False,
                    "model_path": "",
                    "gguf_file": "",
                    "size_bytes": 0,
                    "detail": "Stale not configured",
                }
            return {
                "ready": True,
                "status": "READY",
                "gguf_valid": True,
                "llama_cpp_available": True,
                "model_path": str(tmp_path / "model.gguf"),
                "gguf_file": str(tmp_path / "model.gguf"),
                "size_bytes": 1024 * 1024,
                "detail": "Ready",
            }

        settings = AppSettings(filepath=str(tmp_path / "settings.json"))
        settings._settings_model.AI_CONSENT_GRANTED = True
        app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path), skip_wizard=True)

        with patch(
            "app.core.downloader.inspect_generative_runtime_state",
            side_effect=_ordered_gen,
        ):
            async with app.run_test(size=(100, 34)) as pilot:
                app.action_open_settings()
                await pilot.pause(0.02)
                await asyncio.to_thread(first_started.wait, 1.0)
                modal = app.screen
                assert isinstance(modal, SettingsModal)

                # Trigger a newer forced refresh while first worker is still blocked
                modal._refresh_ai_readiness_ui(force=True)
                await pilot.pause(0.05)
                release_first.set()
                await app.workers.wait_for_complete()
                await pilot.pause(0.05)

                assert modal._generative_ready is True
                gguf_lbl = str(modal.query_one("#lbl-gguf-readiness", Label).content)
                assert "Ready" in gguf_lbl

    asyncio.run(_run())


def test_poll_ai_provisioning_status_transitions_badge_off_thread(tmp_path: Path):
    """Download completion token change runs get_ai_runtime_state off-thread and updates status bar badge."""

    async def _run() -> None:
        loop_thread = threading.get_ident()
        tids: list[int] = []

        def _active_state(settings=None, model_dir=None):
            tids.append(threading.get_ident())
            return {
                "state": "active",
                "badge": "[AI: Active]",
                "consent_granted": True,
                "onnxruntime_available": True,
                "verified": True,
            }

        settings = AppSettings(filepath=str(tmp_path / "settings.json"))
        settings._settings_model.AI_CONSENT_GRANTED = True
        app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path), skip_wizard=True)
        dm = DownloadManager.get_instance()

        async with app.run_test(size=(100, 34)) as pilot:
            await app.workers.wait_for_complete()
            dm.transition_to(DownloadState.DOWNLOADING)
            dm.state["is_downloading"] = True
            dm.state["progress"] = 0.5
            app._poll_ai_provisioning_status()
            assert app._last_ai_badge == "[AI: Downloading 50%]"

            dm.state["is_downloading"] = False
            dm.transition_to(DownloadState.COMPLETED)
            with patch(
                "app.core.downloader.get_ai_runtime_state", side_effect=_active_state
            ):
                app._poll_ai_provisioning_status()
                await app.workers.wait_for_complete()
                await pilot.pause(0.05)

            assert tids and all(tid != loop_thread for tid in tids)
            assert app._last_ai_badge == "[AI: Active]"

    asyncio.run(_run())


def test_poll_ai_provisioning_token_change_mid_flight_does_not_cancel_worker(
    tmp_path: Path,
):
    """Overlapping AI poll token changes must not cancel in-flight workers during wait_for_complete."""

    async def _run() -> None:
        from app.core.shared_registry import SharedModelRegistry

        first_started = threading.Event()
        release_first = threading.Event()
        call_count = 0

        def _slow_state(settings=None, model_dir=None):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                SharedModelRegistry.get_instance()
                DownloadManager.get_instance()
                first_started.set()
                release_first.wait(timeout=2.0)
                return {
                    "state": "fallback",
                    "badge": "[AI: Fallback]",
                    "consent_granted": True,
                    "onnxruntime_available": False,
                    "verified": False,
                }
            return {
                "state": "active",
                "badge": "[AI: Active]",
                "consent_granted": True,
                "onnxruntime_available": True,
                "verified": True,
            }

        prev_dm = DownloadManager._instance
        prev_reg = SharedModelRegistry._instance
        DownloadManager._instance = None
        SharedModelRegistry._instance = None
        try:
            settings = AppSettings(filepath=str(tmp_path / "settings.json"))
            settings._settings_model.AI_CONSENT_GRANTED = True
            app = AutoSorterTUI(
                settings=settings, base_dir=str(tmp_path), skip_wizard=True
            )
            with patch(
                "app.core.downloader.get_ai_runtime_state", side_effect=_slow_state
            ):
                async with app.run_test(size=(100, 34)) as pilot:
                    assert await asyncio.to_thread(first_started.wait, 2.0)
                    # Trigger a real mid-flight state transition while the first worker
                    # is still running so a second poll is scheduled concurrently.
                    dm = DownloadManager.get_instance()
                    dm.transition_to(DownloadState.DOWNLOADING)
                    dm.transition_to(DownloadState.COMPLETED)
                    app._poll_ai_provisioning_status()
                    release_first.set()
                    # Must not raise textual.worker.WorkerCancelled
                    await app.workers.wait_for_complete()
                    await pilot.pause(0.05)
                    assert app._last_ai_badge == "[AI: Active]"
        finally:
            DownloadManager._instance = prev_dm
            SharedModelRegistry._instance = prev_reg

    asyncio.run(_run())


def test_concurrent_startup_poll_and_model_manager_deduplicate_ai_runtime_check(
    tmp_path: Path,
):
    """Overlapping AutoSorterTUI startup poll and ModelManagerModal mount share one get_ai_runtime_state call."""

    async def _run() -> None:
        started = threading.Event()
        release = threading.Event()
        call_count = 0

        def _slow_ai_state(settings=None, model_dir=None):
            nonlocal call_count
            call_count += 1
            started.set()
            release.wait(timeout=2.0)
            return {
                "state": "fallback",
                "badge": "[AI: Fallback]",
                "consent_granted": True,
                "onnxruntime_available": True,
                "verified": False,
                "disk_bundle_status": "missing",
                "detail": "Missing",
                "size_bytes": 0,
            }

        settings = AppSettings(filepath=str(tmp_path / "settings.json"))
        settings._settings_model.AI_CONSENT_GRANTED = True
        app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path), skip_wizard=True)

        with patch(
            "app.core.downloader.get_ai_runtime_state", side_effect=_slow_ai_state
        ):
            async with app.run_test(size=(100, 34)) as pilot:
                assert await asyncio.to_thread(started.wait, 2.0)
                modal = ModelManagerModal(settings=settings)
                await app.push_screen(modal)
                await pilot.pause(0.05)
                release.set()
                await app.workers.wait_for_complete()
                await pilot.pause(0.05)

        assert call_count == 1

    asyncio.run(_run())
