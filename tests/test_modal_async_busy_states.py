"""Regression tests for shared modal async busy states and cached model verification."""

import asyncio
import hashlib
import os
import threading
import time
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from textual.app import ComposeResult
from textual.containers import Vertical
from textual.widgets import Button, DataTable, Label, Static

from smart_autosorter.config import AppSettings
from smart_autosorter.core.db import Database
from smart_autosorter.core.db_conn import clear_connection_cache
from smart_autosorter.core.db_worker import DBWorker
from smart_autosorter.core.downloader import (
    _VERIFICATION_CACHE,
    _VERIFICATION_CACHE_LOCK,
    DownloadManager,
    _get_tracked_onnx_filenames,
)
from smart_autosorter.ui.layout import ModalActionBar, ModalBox, ResponsiveModalScreen
from smart_autosorter.ui.modals.daemon import DaemonWatchManagerModal
from smart_autosorter.ui.modals.models import ModelManagerModal
from smart_autosorter.ui.modals.quarantine import QuarantineVaultModal
from smart_autosorter.ui.modals.reports import ExtractionPreviewModal
from smart_autosorter.ui.tui import AutoSorterTUI
from tests.test_extraction_preview import create_multi_page_pdf

pytestmark = pytest.mark.xdist_group(name="tui_onboarding_models")


class _BusyTestModal(ResponsiveModalScreen[None]):
    """Minimal modal screen for testing ResponsiveModalScreen busy-state helpers."""

    def compose(self) -> ComposeResult:
        with ModalBox(classes="modal-box"):
            with Vertical(classes="modal-body"):
                yield Static("Ready", id="target-pane")
                yield Static(
                    "",
                    id="busy-banner",
                    classes="modal-busy-banner hidden",
                    markup=False,
                )
            yield ModalActionBar(
                left=[Button("Close", id="btn-close")],
                right=[Button("Run", id="btn-run")],
            )


def _seed_tracked_bundle(model_dir: Path) -> dict[str, str]:
    """Create all tracked ONNX bundle files and return their SHA-256 digest map."""
    model_dir.mkdir(parents=True, exist_ok=True)
    hashes: dict[str, str] = {}
    for fname in _get_tracked_onnx_filenames():
        payload = (
            b'{"model_type": "onnx", "dimensions": 384}'
            if fname == "config.json"
            else f"sortify-test-weight-{fname}".encode()
        )
        fpath = model_dir / fname
        fpath.write_bytes(payload)
        hashes[fname] = hashlib.sha256(payload).hexdigest()
    return hashes


def test_responsive_modal_busy_state_nesting_exception_and_thread_dispatch() -> None:
    """Verify busy_state disables controls, toggles loading, restores on error, and dispatches safely."""

    async def _test() -> None:
        settings = AppSettings()
        settings._settings_model.AI_CONSENT_GRANTED = True
        app = AutoSorterTUI(settings=settings, skip_wizard=True)

        async with app.run_test(size=(100, 30)) as pilot:
            modal = _BusyTestModal()
            await app.push_screen(modal)
            await pilot.pause()

            btn_run = modal.query_one("#btn-run", Button)
            btn_close = modal.query_one("#btn-close", Button)
            pane = modal.query_one("#target-pane", Static)
            banner = modal.query_one("#busy-banner", Static)

            assert not modal.is_busy
            assert not btn_run.disabled
            assert not pane.loading
            assert banner.has_class("hidden")

            with pytest.raises(RuntimeError, match="boom"):
                async with modal.busy_state(
                    "Outer operation...",
                    disable_selectors=("#btn-run",),
                    loading_selectors=("#target-pane",),
                    banner_selector="#busy-banner",
                ):
                    assert modal.is_busy
                    assert btn_run.disabled
                    assert not btn_close.disabled
                    assert pane.loading
                    assert not banner.has_class("hidden")
                    assert "Outer operation..." in str(banner.render())

                    async with modal.busy_state(
                        "Inner operation...",
                        disable_selectors=("#btn-run",),
                        loading_selectors=("#target-pane",),
                        banner_selector="#busy-banner",
                    ):
                        assert "Inner operation..." in str(banner.render())
                        assert btn_run.disabled
                        assert pane.loading

                    # Outer busy state must remain active after inner exits
                    assert modal.is_busy
                    assert btn_run.disabled
                    assert pane.loading
                    assert "Outer operation..." in str(banner.render())
                    raise RuntimeError("boom")

            # Controls and loading indicators must be restored even after an exception
            assert not modal.is_busy
            assert not btn_run.disabled
            assert not pane.loading
            assert banner.has_class("hidden")

            # dispatch_to_ui from a worker thread runs on the Textual main thread
            main_thread_id = threading.get_ident()
            observed_threads: list[int] = []
            done = threading.Event()

            def _worker() -> None:
                ok = modal.dispatch_to_ui(
                    lambda: (
                        observed_threads.append(threading.get_ident()),
                        done.set(),
                    )
                )
                assert ok is True

            t = threading.Thread(target=_worker, daemon=True)
            t.start()
            for _ in range(40):
                if done.is_set():
                    break
                await pilot.pause(0.02)
            t.join(timeout=2.0)
            assert observed_threads == [main_thread_id]

            # Dismiss modal and verify dispatch_to_ui safely ignores unmounted screen
            modal.dismiss(None)
            await pilot.pause()
            called_after_unmount: list[bool] = []
            assert (
                modal.dispatch_to_ui(lambda: called_after_unmount.append(True)) is False
            )
            assert called_after_unmount == []

    asyncio.run(_test())


def test_model_manager_uses_cached_verification_and_gates_idle_polls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Opening ModelManagerModal hashes at most once per fingerprint and idle 200ms polls do not re-hash."""
    model_dir = tmp_path / "model"
    expected_hashes = _seed_tracked_bundle(model_dir)

    DownloadManager.reset_instance()
    with _VERIFICATION_CACHE_LOCK:
        _VERIFICATION_CACHE.clear()

    import smart_autosorter.core.downloader as dl_mod
    import smart_autosorter.core.resilient_file_ops as rfo_mod
    from smart_autosorter.core.shared_registry import SharedModelRegistry

    orig_hash = rfo_mod.resilient_file_hash
    hash_calls: list[str] = []

    def _counting_hash(path: str, *args: Any, **kwargs: Any) -> str:
        hash_calls.append(os.path.basename(path))
        return orig_hash(path, *args, **kwargs)

    monkeypatch.setattr(rfo_mod, "resilient_file_hash", _counting_hash)
    monkeypatch.setattr(
        SharedModelRegistry,
        "get_expected_hashes",
        lambda self, model_id="model_download": expected_hashes,
    )
    monkeypatch.setattr(dl_mod, "resolve_default_model_dir", lambda: str(model_dir))

    async def _test() -> None:
        settings = AppSettings()
        settings._settings_model.AI_CONSENT_GRANTED = True
        app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path), skip_wizard=True)

        async with app.run_test(size=(110, 35)) as pilot:
            modal = ModelManagerModal(settings=settings)
            await app.push_screen(modal)
            await pilot.pause(0.1)
            await app.workers.wait_for_complete()

            initial_hash_count = len(hash_calls)
            assert initial_hash_count == len(expected_hashes)

            # Simulate multiple idle 200ms poll ticks; no additional hashing should occur
            for _ in range(5):
                modal._poll_download_status()
            await pilot.pause(0.5)

            assert len(hash_calls) == initial_hash_count

            lbl_hash = modal.query_one("#lbl-model-hash", Label)
            assert "Valid" in str(lbl_hash.render())

            # Mutating a tracked file invalidates fingerprint cache on next explicit refresh
            onnx_file = model_dir / "model.onnx"
            onnx_file.write_bytes(b"corrupted-payload-bytes")
            modal._refresh_ui_state()
            await app.workers.wait_for_complete()
            await pilot.pause(0.05)
            assert len(hash_calls) > initial_hash_count
            assert "Corrupted or Unverified" in str(lbl_hash.render())

    asyncio.run(_test())
    DownloadManager.reset_instance()


def test_model_manager_background_hydration_and_thread_safe_delete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Hydration runs off UI thread with progress forwarding; delete marshals callbacks to main thread."""
    model_dir = tmp_path / "model"
    expected_hashes = _seed_tracked_bundle(model_dir)

    DownloadManager.reset_instance()
    with _VERIFICATION_CACHE_LOCK:
        _VERIFICATION_CACHE.clear()

    import smart_autosorter.core.downloader as dl_mod
    from smart_autosorter.core.offline_loader import OfflineModelLoader
    from smart_autosorter.core.shared_registry import SharedModelRegistry

    monkeypatch.setattr(
        SharedModelRegistry,
        "get_expected_hashes",
        lambda self, model_id="model_download": expected_hashes,
    )
    monkeypatch.setattr(dl_mod, "resolve_default_model_dir", lambda: str(model_dir))

    hydrate_started = threading.Event()
    hydrate_release = threading.Event()
    hydrate_thread_ids: list[int] = []

    def _fake_hydrate(
        cls: object,
        sidecar_zip_path: str | None = None,
        target_dir: str | None = None,
        progress_callback: object = None,
    ) -> bool:
        del cls, sidecar_zip_path, target_dir
        hydrate_thread_ids.append(threading.get_ident())
        hydrate_started.set()
        if callable(progress_callback):
            progress_callback(0.5, "Extracting sidecar ONNX weights...")
        hydrate_release.wait(timeout=5.0)
        return True

    monkeypatch.setattr(
        OfflineModelLoader, "hydrate_sidecar_models", classmethod(_fake_hydrate)
    )

    async def _test() -> None:
        settings = AppSettings()
        settings._settings_model.AI_CONSENT_GRANTED = True
        app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path), skip_wizard=True)
        main_thread_id = threading.get_ident()

        async with app.run_test(size=(110, 35)) as pilot:
            modal = ModelManagerModal(settings=settings)
            await app.push_screen(modal)
            await pilot.pause(0.1)

            modal.action_hydrate_offline_zip()
            for _ in range(50):
                if hydrate_started.is_set():
                    break
                await pilot.pause(0.02)

            assert hydrate_started.is_set()
            assert hydrate_thread_ids and hydrate_thread_ids[0] != main_thread_id
            assert modal.is_busy
            assert modal.query_one("#btn-hydrate", Button).disabled
            assert modal.query_one("#btn-start", Button).disabled
            assert modal.query_one("#btn-delete", Button).disabled

            await pilot.pause(0.05)
            lbl_prog = modal.query_one("#lbl-progress-status", Label)
            assert "Extracting sidecar ONNX weights..." in str(lbl_prog.render())

            hydrate_release.set()
            await app.workers.wait_for_complete()
            await pilot.pause(0.1)

            assert not modal.is_busy
            assert not modal.query_one("#btn-hydrate", Button).disabled
            assert "hydrated and verified" in str(lbl_prog.render()).lower()

            # Now test thread-safe delete callback dispatch
            delete_finish_threads: list[int] = []
            orig_finish_delete = modal._finish_delete_model

            def _tracked_finish(
                success: bool,
                err: Exception | None,
                token: dict[str, object] | None = None,
            ) -> None:
                delete_finish_threads.append(threading.get_ident())
                orig_finish_delete(success, err, token)

            monkeypatch.setattr(modal, "_finish_delete_model", _tracked_finish)

            dm = DownloadManager.get_instance()
            delete_release = threading.Event()
            delete_started = threading.Event()

            def _fake_delete_async(target_dir: str, on_done: object = None) -> None:
                del target_dir

                def _bg() -> None:
                    delete_started.set()
                    delete_release.wait(timeout=5.0)
                    if callable(on_done):
                        on_done(True, None)

                threading.Thread(target=_bg, daemon=True).start()

            monkeypatch.setattr(dm, "delete_model_async", _fake_delete_async)

            modal.action_delete_model()
            for _ in range(50):
                if delete_started.is_set():
                    break
                await pilot.pause(0.02)
            assert modal.is_busy
            assert modal.query_one("#btn-delete", Button).disabled
            assert modal.query_one("#btn-hydrate", Button).disabled

            delete_release.set()
            for _ in range(50):
                if delete_finish_threads:
                    break
                await pilot.pause(0.02)

            assert delete_finish_threads == [main_thread_id]
            assert not modal.is_busy
            assert modal.get_last_announcement() == "Model deleted successfully."

    asyncio.run(_test())
    DownloadManager.reset_instance()


def test_extraction_preview_async_loading_and_early_escape_dismissal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ExtractionPreviewModal opens immediately with loading state and handles early Escape safely."""
    pdf_path = create_multi_page_pdf(tmp_path)

    from smart_autosorter.core.extractor_strategies import PdfExtractor

    orig_preview = PdfExtractor.preview_pdf_density
    started = threading.Event()
    release = threading.Event()

    def _slow_preview(
        self: PdfExtractor, path: str, density_threshold: int = 50
    ) -> list[dict[str, object]]:
        started.set()
        release.wait(timeout=5.0)
        return orig_preview(self, path, density_threshold=density_threshold)

    monkeypatch.setattr(PdfExtractor, "preview_pdf_density", _slow_preview)

    async def _test() -> None:
        settings = AppSettings(filepath=str(tmp_path / "settings.json"))
        settings._settings_model.AI_CONSENT_GRANTED = True
        app = AutoSorterTUI(settings=settings, skip_wizard=True)

        async with app.run_test(size=(100, 35)) as pilot:
            # 1. Verify loading indicators and disabled Save button while parsing
            modal = ExtractionPreviewModal(pdf_path, app.settings)
            t0 = time.monotonic()
            await app.push_screen(modal)
            await pilot.pause()
            elapsed = time.monotonic() - t0
            assert elapsed < 1.5

            for _ in range(50):
                if started.is_set():
                    break
                await pilot.pause(0.02)
            assert started.is_set()

            assert modal.query_one("#preview-table", DataTable).loading is True
            assert modal.query_one("#preview-extracted-text", Static).loading is True
            assert modal.query_one("#btn-preview-save", Button).disabled is True

            release.set()
            await app.workers.wait_for_complete()
            await pilot.pause(0.05)

            assert modal.query_one("#preview-table", DataTable).loading is False
            assert modal.query_one("#preview-extracted-text", Static).loading is False
            assert modal.query_one("#btn-preview-save", Button).disabled is False
            assert len(modal.page_data) == 3

            await pilot.press("escape")
            await pilot.pause()

            # 2. Early Escape dismissal while worker is still blocked must not raise
            started.clear()
            release.clear()
            modal2 = ExtractionPreviewModal(pdf_path, app.settings)
            await app.push_screen(modal2)
            await pilot.pause()
            for _ in range(50):
                if started.is_set():
                    break
                await pilot.pause(0.02)
            assert started.is_set()

            await pilot.press("escape")
            await pilot.pause()
            assert not isinstance(app.screen, ExtractionPreviewModal)

            release.set()
            await app.workers.wait_for_complete()
            await pilot.pause(0.05)

    asyncio.run(_test())


def test_daemon_watch_manager_mount_loading_and_lifecycle_busy_states(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """DaemonWatchManagerModal shows loading on mount, disables buttons during IPC, and blocks duplicate clicks."""
    monkeypatch.setenv("AUTOSORTER_APP_DIR", str(tmp_path / "app_state"))
    watch_dir = tmp_path / "watched"
    watch_dir.mkdir()

    mount_probe_started = asyncio.Event()
    mount_probe_release = asyncio.Event()
    stop_started = asyncio.Event()
    stop_release = asyncio.Event()
    stop_calls = 0

    async def _fake_send(
        cmd: str, params: dict[str, object] | None = None, timeout: float = 2.0
    ) -> dict[str, object]:
        nonlocal stop_calls
        del params, timeout
        if cmd == "health":
            mount_probe_started.set()
            await mount_probe_release.wait()
            return {"status": "ok", "uptime_seconds": 12.0, "queue_depth": 0}
        if cmd == "metrics":
            return {"events_enqueued": 1, "events_processed": 1, "queue_depth": 0}
        if cmd == "recent_events":
            return {"events": []}
        if cmd == "stop":
            stop_calls += 1
            stop_started.set()
            await stop_release.wait()
            return {"status": "stopping"}
        return {}

    async def _test() -> None:
        settings = AppSettings()
        settings._settings_model.AI_CONSENT_GRANTED = True
        settings._settings_model.WATCH_DIRECTORIES = [str(watch_dir.resolve())]
        app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path), skip_wizard=True)

        with (
            patch(
                "smart_autosorter.core.ipc.read_pid_file",
                return_value={"pid": os.getpid(), "socket_path": "/fake/sock"},
            ),
            patch("smart_autosorter.core.ipc.is_process_alive", return_value=True),
            patch(
                "smart_autosorter.core.ipc.DaemonIPCClient.send_command",
                new_callable=AsyncMock,
                side_effect=_fake_send,
            ),
        ):
            async with app.run_test(size=(100, 35)) as pilot:
                modal = DaemonWatchManagerModal(settings=settings)
                await app.push_screen(modal)
                await asyncio.wait_for(mount_probe_started.wait(), timeout=3.0)

                assert modal.is_busy
                assert modal.query_one("#watch-dirs-table", DataTable).loading is True
                assert modal.query_one("#watcher-detail-pane").loading is True
                banner = modal.query_one("#lbl-daemon-busy", Static)
                assert not banner.has_class("hidden")
                assert "Loading watched folders..." in str(banner.render())
                assert modal.query_one("#btn-daemon-stop", Button).disabled is True
                assert modal.query_one("#btn-close", Button).disabled is False

                mount_probe_release.set()
                await app.workers.wait_for_complete()
                await pilot.pause(0.05)

                assert not modal.is_busy
                assert modal.query_one("#watch-dirs-table", DataTable).loading is False
                assert banner.has_class("hidden")
                assert modal.query_one("#btn-daemon-stop", Button).disabled is False

                # Trigger Stop and verify controls disable & duplicate click is blocked
                stop_task = asyncio.create_task(modal.action_stop_selected())
                await asyncio.wait_for(stop_started.wait(), timeout=3.0)

                assert modal.is_busy
                assert modal.query_one("#btn-daemon-stop", Button).disabled is True
                assert modal.query_one("#btn-daemon-start", Button).disabled is True
                assert modal.query_one("#btn-daemon-refresh", Button).disabled is True
                assert modal.query_one("#btn-close", Button).disabled is False
                assert "Stopping daemon for" in str(banner.render())

                # Duplicate invocation while busy must be ignored
                await modal.action_stop_selected()
                assert stop_calls == 1

                stop_release.set()
                await stop_task
                await pilot.pause(0.05)

                assert not modal.is_busy
                assert modal.query_one("#btn-daemon-stop", Button).disabled is False
                assert banner.has_class("hidden")

    asyncio.run(_test())


def test_quarantine_vault_modal_shows_loading_until_fetch_completes(
    tmp_path: Path,
) -> None:
    """QuarantineVaultModal marks table and detail pane loading while fetch_records_async runs."""
    db_path = tmp_path / "quarantine_busy.db"
    worker = DBWorker()
    db = Database(db_path=db_path, worker=worker)

    fetch_started = threading.Event()
    fetch_release = threading.Event()
    orig_get_all = db.get_all_quarantine_records

    def _slow_get_all() -> list[dict[str, object]]:
        fetch_started.set()
        fetch_release.wait(timeout=5.0)
        return orig_get_all()

    async def _test() -> None:
        settings = AppSettings()
        settings._settings_model.AI_CONSENT_GRANTED = True
        app = AutoSorterTUI(settings=settings, skip_wizard=True)
        modal = QuarantineVaultModal(db=db, base_dir="")

        with patch.object(db, "get_all_quarantine_records", side_effect=_slow_get_all):
            async with app.run_test(size=(100, 35)) as pilot:
                await app.push_screen(modal)
                for _ in range(50):
                    if fetch_started.is_set():
                        break
                    await pilot.pause(0.02)

                assert fetch_started.is_set()
                assert modal.query_one("#quarantine-table", DataTable).loading is True
                assert (
                    modal.query_one("#quarantine-detail-content", Static).loading
                    is True
                )
                assert modal.query_one("#btn-quarantine-refresh", Button).disabled

                fetch_release.set()
                await app.workers.wait_for_complete()
                await pilot.pause(0.05)

                assert modal.query_one("#quarantine-table", DataTable).loading is False
                assert (
                    modal.query_one("#quarantine-detail-content", Static).loading
                    is False
                )
                assert not modal.query_one("#btn-quarantine-refresh", Button).disabled
                assert not modal.is_busy

    try:
        asyncio.run(_test())
    finally:
        worker.stop()
        clear_connection_cache(only_current_and_inactive=False)


def test_quarantine_vault_modal_batch_busy_lock_and_refresh_handoff(
    tmp_path: Path,
) -> None:
    """Batch triage locks modal controls, ignores duplicate invocations, and hands off busy lock to refresh."""
    from textual.widgets import Select

    from smart_autosorter.core.quarantine_interceptor import (
        QuarantineInterceptorService,
    )

    db_path = tmp_path / "quarantine_batch_busy.db"
    worker = DBWorker()
    db = Database(db_path=db_path, worker=worker)
    base_dir = tmp_path / "workspace"
    src_dir = tmp_path / "src"
    src_dir.mkdir(parents=True, exist_ok=True)
    sample = src_dir / "held_doc.pdf"
    sample.write_text("held content", encoding="utf-8")

    service = QuarantineInterceptorService(db=db)
    staged = service.stage_incoming_file(
        source_path=str(sample),
        base_dir=str(base_dir),
        original_relative_path="docs/held_doc.pdf",
        policy_action="QUARANTINE_STAGING",
    )
    job_id = str(staged["job_id"])

    batch_started = threading.Event()
    batch_release = threading.Event()
    refresh_started = threading.Event()
    refresh_release = threading.Event()
    batch_calls = 0
    refresh_calls = 0
    orig_get_by_base = db.get_quarantine_records_by_base_dir

    def _slow_batch(_self: object, ids: list[str]) -> list[dict[str, object]]:
        nonlocal batch_calls
        batch_calls += 1
        batch_started.set()
        batch_release.wait(timeout=5.0)
        return [
            {"job_id": jid, "status": "QUARANTINED", "details": "ok"} for jid in ids
        ]

    def _gated_get_by_base(target_base_dir: str) -> list[dict[str, object]]:
        nonlocal refresh_calls
        refresh_calls += 1
        if refresh_calls >= 2:
            refresh_started.set()
            refresh_release.wait(timeout=5.0)
        return orig_get_by_base(target_base_dir)

    async def _test() -> None:
        settings = AppSettings()
        settings._settings_model.AI_CONSENT_GRANTED = True
        app = AutoSorterTUI(settings=settings, skip_wizard=True)
        modal = QuarantineVaultModal(db=db, base_dir=str(base_dir))

        with (
            patch.object(
                QuarantineInterceptorService,
                "process_quarantine_batch",
                new=_slow_batch,
            ),
            patch.object(
                db,
                "get_quarantine_records_by_base_dir",
                side_effect=_gated_get_by_base,
            ),
        ):
            async with app.run_test(size=(120, 35)) as pilot:
                await app.push_screen(modal)
                await pilot.pause()
                await app.workers.wait_for_complete()
                await pilot.pause()

                assert not modal.is_busy
                modal.selected_job_id = job_id

                # Trigger batch re-inspect
                modal.action_reinspect_selected()
                for _ in range(50):
                    if batch_started.is_set():
                        break
                    await pilot.pause(0.02)

                assert batch_started.is_set()
                assert modal.is_busy is True
                assert modal.query_one("#quarantine-table", DataTable).loading is True
                assert (
                    modal.query_one("#quarantine-detail-content", Static).loading
                    is True
                )
                assert (
                    modal.query_one("#btn-quarantine-release", Button).disabled is True
                )
                assert (
                    modal.query_one("#btn-quarantine-dismiss", Button).disabled is True
                )
                assert (
                    modal.query_one("#btn-quarantine-reinspect", Button).disabled
                    is True
                )
                assert (
                    modal.query_one("#btn-quarantine-refresh", Button).disabled is True
                )
                assert (
                    modal.query_one("#quarantine-scope-filter", Select).disabled is True
                )

                # Duplicate batch and refresh invocations while busy must be ignored
                modal.action_reinspect_selected()
                modal.action_dismiss_selected()
                modal.action_release_selected()
                modal.action_refresh_records()
                await pilot.pause(0.05)
                assert batch_calls == 1
                assert app.screen is modal

                # Release batch worker -> clean handoff to action_refresh_records()
                batch_release.set()
                for _ in range(50):
                    if refresh_started.is_set():
                        break
                    await pilot.pause(0.02)

                assert refresh_started.is_set()
                assert modal.is_busy is True
                assert modal.query_one("#quarantine-table", DataTable).loading is True
                assert (
                    modal.query_one("#btn-quarantine-refresh", Button).disabled is True
                )
                assert (
                    modal.query_one("#quarantine-scope-filter", Select).disabled is True
                )

                # Release post-mutation refresh -> modal unlocks cleanly
                refresh_release.set()
                await app.workers.wait_for_complete()
                await pilot.pause(0.05)

                assert not modal.is_busy
                assert modal.query_one("#quarantine-table", DataTable).loading is False
                assert (
                    modal.query_one("#quarantine-detail-content", Static).loading
                    is False
                )
                assert (
                    modal.query_one("#btn-quarantine-release", Button).disabled is False
                )
                assert (
                    modal.query_one("#btn-quarantine-dismiss", Button).disabled is False
                )
                assert (
                    modal.query_one("#btn-quarantine-reinspect", Button).disabled
                    is False
                )
                assert (
                    modal.query_one("#btn-quarantine-refresh", Button).disabled is False
                )
                assert (
                    modal.query_one("#quarantine-scope-filter", Select).disabled
                    is False
                )

    try:
        asyncio.run(_test())
    finally:
        worker.stop()
        clear_connection_cache(only_current_and_inactive=False)
