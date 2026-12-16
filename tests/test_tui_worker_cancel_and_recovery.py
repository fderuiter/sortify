"""Automated Textual pilot tests for inline worker cancellation and error recovery banner."""

from __future__ import annotations

import asyncio
import os
import threading
import time
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from textual.containers import Horizontal
from textual.widgets import Button, Input, ProgressBar, Static, Tree

from smart_autosorter.config import AppSettings
from smart_autosorter.core.pipeline import PipelineLifecycleState, SortPipeline
from smart_autosorter.ui.modals.command_palette import CommandPaletteModal
from smart_autosorter.ui.notifications import NotificationManager
from smart_autosorter.ui.tui import AutoSorterTUI
from tests.synthetic_secrets import make_github_pat

pytestmark = [
    pytest.mark.xdist_group(name="tui_snapshots_layout"),
    pytest.mark.cross_platform,
]


def _make_app(tmp_path: Path) -> AutoSorterTUI:
    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    settings._settings_model.AI_CONSENT_GRANTED = True
    return AutoSorterTUI(settings=settings, base_dir=str(tmp_path))


async def _click_button_when_settled(
    pilot: Any, app: AutoSorterTUI, selector: str
) -> None:
    """Wait for cascading layout/scrollbar reflows to settle, then click button center."""
    btn = app.query_one(selector, Button)
    prev_region = None
    for _ in range(10):
        await pilot.pause()
        curr_region = btn.region
        if (
            curr_region.width > 0
            and curr_region.height > 0
            and curr_region == prev_region
        ):
            break
        prev_region = curr_region
    offset = (max(0, btn.region.width // 2), max(0, btn.region.height // 2))
    assert await pilot.click(selector, offset=offset) is True


def test_cancel_scan_via_inline_button_preserves_plan_and_selection(
    tmp_path: Path,
) -> None:
    """Clicking inline Cancel stops SortPipeline.plan(), sets CANCELLED, and keeps prior plan/selection."""

    async def _run() -> None:
        (tmp_path / "sample.txt").write_text("hello world", encoding="utf-8")
        app = _make_app(tmp_path)

        started = threading.Event()
        observed_cancel = threading.Event()
        stop_worker = threading.Event()

        def fake_plan(
            self_pipe: SortPipeline,
            *args: Any,
            progress_callback: Any = None,
            cancel_check: Any = None,
            **kwargs: Any,
        ) -> dict[str, Any] | None:
            self_pipe.transition_to(PipelineLifecycleState.PLANNING)
            if callable(progress_callback):
                progress_callback(0.25, stage="Scanning workspace...")
            started.set()
            assert callable(cancel_check)
            deadline = time.monotonic() + 10.0
            while time.monotonic() < deadline and not stop_worker.is_set():
                if cancel_check():
                    observed_cancel.set()
                    self_pipe.transition_to(PipelineLifecycleState.CANCELLED)
                    return None
                stop_worker.wait(0.01)
            return {}

        async with app.run_test(size=(100, 30)) as pilot:
            previous_plan = {
                "Finance": {
                    "invoice.txt": {
                        "__type__": "file",
                        "filepath": str(tmp_path / "invoice.txt"),
                        "target_filename": "invoice.txt",
                    }
                }
            }
            app.plan = previous_plan
            app.selected_paths = {str(tmp_path / "invoice.txt")}
            app.rebuild_tree(run_validation=False)
            await pilot.pause()

            with patch.object(SortPipeline, "plan", new=fake_plan):
                worker = app.run_scan_worker()
                try:
                    assert await asyncio.to_thread(started.wait, 5.0)
                    await pilot.pause()

                    progress_row = app.query_one("#progress-row", Horizontal)
                    btn_cancel = app.query_one("#btn-cancel-operation", Button)
                    assert progress_row.display is True
                    assert btn_cancel.display is True
                    assert "Cancel" in str(btn_cancel.label)

                    await _click_button_when_settled(
                        pilot, app, "#btn-cancel-operation"
                    )
                    await pilot.pause()

                    assert await asyncio.to_thread(observed_cancel.wait, 5.0)
                    await worker.wait()
                    await pilot.pause()
                finally:
                    stop_worker.set()

            assert app.pipeline is not None
            assert app.pipeline.state == PipelineLifecycleState.CANCELLED
            assert app.plan is previous_plan
            assert app.selected_paths == {str(tmp_path / "invoice.txt")}
            assert app.query_one("#progress-row", Horizontal).display is False
            assert app.query_one("#btn-cancel-operation", Button).display is False
            assert any(
                a["priority"] == "assertive" and "cancelled" in a["message"].lower()
                for a in app.announcements
            )

    asyncio.run(_run())


def test_cancel_scan_via_escape_key(tmp_path: Path) -> None:
    """Pressing Escape on the main screen cancels an active scan worker."""

    async def _run() -> None:
        (tmp_path / "doc.txt").write_text("content", encoding="utf-8")
        app = _make_app(tmp_path)
        started = threading.Event()
        observed_cancel = threading.Event()
        stop_worker = threading.Event()

        def fake_plan(
            self_pipe: SortPipeline,
            *args: Any,
            progress_callback: Any = None,
            cancel_check: Any = None,
            **kwargs: Any,
        ) -> dict[str, Any] | None:
            self_pipe.transition_to(PipelineLifecycleState.PLANNING)
            if callable(progress_callback):
                progress_callback(0.3, stage="Extracting text...")
            started.set()
            deadline = time.monotonic() + 10.0
            while time.monotonic() < deadline and not stop_worker.is_set():
                if cancel_check and cancel_check():
                    observed_cancel.set()
                    self_pipe.transition_to(PipelineLifecycleState.CANCELLED)
                    return None
                stop_worker.wait(0.01)
            return {}

        async with app.run_test(size=(100, 30)) as pilot:
            app.query_one("#plan-tree", Tree).focus()
            await pilot.pause()

            with patch.object(SortPipeline, "plan", new=fake_plan):
                worker = app.run_scan_worker()
                try:
                    assert await asyncio.to_thread(started.wait, 5.0)
                    await pilot.pause()

                    await pilot.press("escape")
                    await pilot.pause()
                    assert await asyncio.to_thread(observed_cancel.wait, 5.0)
                    await worker.wait()
                    await pilot.pause()
                finally:
                    stop_worker.set()

            assert app.pipeline is not None
            assert app.pipeline.state == PipelineLifecycleState.CANCELLED
            assert app.query_one("#progress-row", Horizontal).display is False

    asyncio.run(_run())


def test_cancel_execute_via_button_and_command_palette_reports_partial_moves(
    tmp_path: Path,
) -> None:
    """Cancelling move execution stops execute_moves, reports partial counts + undo hint, and avoids false success."""

    async def _run() -> None:
        app = _make_app(tmp_path)
        sample_path = str(tmp_path / "sample.txt")
        app.plan = {
            "Docs": {
                "sample.txt": {
                    "__type__": "file",
                    "filepath": sample_path,
                    "target_filename": "sample.txt",
                }
            }
        }
        started = threading.Event()
        got_cancel = threading.Event()
        stop_worker = threading.Event()

        def fake_execute_moves(
            plan: dict[str, Any],
            progress_callback: Any = None,
            cancel_check: Any = None,
            **kwargs: Any,
        ) -> dict[str, Any]:
            if callable(progress_callback):
                progress_callback(0.4, stage="Moving chunk 1...")
            started.set()
            assert callable(cancel_check)
            deadline = time.monotonic() + 10.0
            while time.monotonic() < deadline and not stop_worker.is_set():
                if cancel_check():
                    got_cancel.set()
                    return {
                        "moves": 2,
                        "moved": ["a.txt", "b.txt"],
                        "failed": [],
                        "cancelled": True,
                    }
                stop_worker.wait(0.01)
            return {"moves": 2, "moved": ["a.txt", "b.txt"], "failed": []}

        async with app.run_test(size=(100, 30)) as pilot:
            mock_session = MagicMock()
            mock_session.base_dir = str(tmp_path)
            mock_session.execute_moves.side_effect = fake_execute_moves
            app.app_session = mock_session
            app._start_scan = MagicMock()  # type: ignore[method-assign]

            worker = app.run_execute_worker()
            try:
                assert await asyncio.to_thread(started.wait, 5.0)
                await pilot.pause()

                # Trigger cancellation via Command Palette action
                app.action_open_command_palette()
                await pilot.pause()
                assert isinstance(app.screen, CommandPaletteModal)
                app.screen.query_one(
                    "#palette-input", Input
                ).value = "Cancel Active Operation"
                await pilot.pause()
                await pilot.press("enter")
                await pilot.pause()

                assert await asyncio.to_thread(got_cancel.wait, 5.0)
                await worker.wait()
                await pilot.pause()
            finally:
                stop_worker.set()

            assert app.pipeline is not None
            assert app.pipeline.state == PipelineLifecycleState.CANCELLED
            assert not app._start_scan.called
            messages = [a["message"] for a in app.announcements]
            assert any(
                "Execution cancelled." in m and "2 files moved" in m and "[Ctrl+Z]" in m
                for m in messages
            )
            assert not any("Execution completed successfully!" in m for m in messages)

    asyncio.run(_run())


def test_busy_guard_hints_and_rollback_is_non_cancellable(tmp_path: Path) -> None:
    """_announce_if_busy hints Escape/Cancel for PLANNING & EXECUTING, and ROLLING_BACK cannot be cancelled."""

    async def _run() -> None:
        app = _make_app(tmp_path)
        async with app.run_test(size=(100, 30)) as pilot:
            mock_pipeline = MagicMock()
            app.pipeline = mock_pipeline

            mock_pipeline.state = PipelineLifecycleState.PLANNING
            assert app._announce_if_busy("execute") is True
            assert app.last_announcement is not None
            assert "Escape" in app.last_announcement
            assert "Cancel" in app.last_announcement

            mock_pipeline.state = PipelineLifecycleState.EXECUTING
            assert app._announce_if_busy("scan") is True
            assert app.last_announcement is not None
            assert "Escape" in app.last_announcement
            assert "Cancel" in app.last_announcement

            mock_pipeline.state = PipelineLifecycleState.ROLLING_BACK
            assert app._announce_if_busy("scan") is True
            assert app.last_announcement is not None
            assert "Escape" not in app.last_announcement
            assert app.check_action("cancel_active_operation", ()) is False

            app._reset_cancel_event()
            app.action_cancel_active_operation()
            await pilot.pause()
            assert not app._get_cancel_event().is_set()
            assert any(
                a["priority"] == "assertive" and "rolled back" in a["message"].lower()
                for a in app.announcements
            )

    asyncio.run(_run())


def test_scan_worker_failure_shows_sanitized_toast_and_recovery_banner_with_retry(
    tmp_path: Path,
) -> None:
    """Uncaught scan worker exceptions transition to FAILED, show sanitized toast + banner, and Retry re-runs scan."""

    async def _run() -> None:
        app = _make_app(tmp_path)
        captured_events: list[dict[str, Any]] = []
        nm = NotificationManager.get_instance()
        nm.register_handler(captured_events.append)

        home_dir = os.path.expanduser("~")
        leaked_secret = make_github_pat("1234567890abcdef1234567890abcdef1234")
        try_msg = f"Access denied reading {home_dir}/private.txt token={leaked_secret}"
        raw_err = PermissionError(try_msg)

        async with app.run_test(size=(100, 30)) as pilot:
            with patch.object(SortPipeline, "plan", side_effect=raw_err):
                worker = app.run_scan_worker()
                await worker.wait()
                await pilot.pause()

            assert app.pipeline is not None
            assert app.pipeline.state == PipelineLifecycleState.FAILED

            # Sanitized error toast emitted via smart_autosorter/ui/notifications.py
            error_toasts = [e for e in captured_events if e.get("type") == "error"]
            assert error_toasts
            assert leaked_secret not in error_toasts[-1]["message"]

            # Critical recovery banner rendered with Retry and Dismiss
            banner = app.query_one("#alert-banner", Static)
            assert banner.display is True
            assert "alert-critical" in banner.classes
            banner_text = str(banner.render())
            assert "Scan failed:" in banner_text
            assert leaked_secret not in banner_text
            assert app.query_one("#btn-alert-retry", Button).display is True
            assert app.query_one("#btn-alert-dismiss", Button).display is True

            # Clicking Retry clears banner and re-runs action_scan_directory
            with patch.object(app, "action_scan_directory") as mock_retry_scan:
                await _click_button_when_settled(pilot, app, "#btn-alert-retry")
                await pilot.pause()
                assert mock_retry_scan.called
                assert banner.display is False

            # Subfolder scan failure retries action_scan_subfolders
            app._pending_scan_operation_kind = "scan_subfolders"
            with patch.object(SortPipeline, "plan", side_effect=RuntimeError("boom")):
                worker2 = app.run_scan_worker()
                await worker2.wait()
                await pilot.pause()

            assert banner.display is True
            with patch.object(app, "action_scan_subfolders") as mock_retry_sub:
                await _click_button_when_settled(pilot, app, "#btn-alert-retry")
                await pilot.pause()
                mock_retry_sub.assert_called_once_with(from_character=False)

    asyncio.run(_run())


def test_execute_worker_failure_sets_failed_and_retries_exact_operation(
    tmp_path: Path,
) -> None:
    """Uncaught execute worker exceptions transition to FAILED, show recovery banner, and Retry re-runs execute."""

    async def _run() -> None:
        app = _make_app(tmp_path)
        sample_plan = {
            "Archive": {
                "doc.txt": {
                    "__type__": "file",
                    "filepath": str(tmp_path / "doc.txt"),
                    "target_filename": "doc.txt",
                }
            }
        }
        app.plan = sample_plan

        async with app.run_test(size=(100, 30)) as pilot:
            mock_session = MagicMock()
            mock_session.base_dir = str(tmp_path)
            mock_session.execute_moves.side_effect = OSError("Disk full")
            app.app_session = mock_session

            worker = app.run_execute_worker(
                exec_plan_override=sample_plan,
                clear_manual_edits=False,
            )
            await worker.wait()
            await pilot.pause()

            assert app.pipeline is not None
            assert app.pipeline.state == PipelineLifecycleState.FAILED

            banner = app.query_one("#alert-banner", Static)
            assert banner.display is True
            assert "alert-critical" in banner.classes
            assert "Execution failed:" in str(banner.render())
            assert "Disk full" in str(banner.render())

            with patch.object(app, "run_execute_worker") as mock_retry_exec:
                await _click_button_when_settled(pilot, app, "#btn-alert-retry")
                await pilot.pause()
                mock_retry_exec.assert_called_once_with(
                    exec_plan_override=sample_plan,
                    clear_manual_edits=False,
                )

    asyncio.run(_run())


def test_dismiss_error_banner_restores_active_validation_warnings(
    tmp_path: Path,
) -> None:
    """Clicking Dismiss clears runtime error banner and restores active validation alerts."""

    async def _run() -> None:
        app = _make_app(tmp_path)
        async with app.run_test(size=(100, 30)) as pilot:
            warn_result = {
                "success": False,
                "has_critical_errors": False,
                "collisions": [],
                "circular_renames": [],
                "broken_links": [
                    {
                        "path": str(tmp_path / "broken.lnk"),
                        "type": "broken_shortcut",
                        "target": "/missing.exe",
                        "message": "Broken shortcut target: 'broken.lnk'",
                    }
                ],
                "long_paths": [],
                "invalid_renames": [],
                "unconfirmed_renames": [],
                "warnings": ["Broken shortcut target"],
            }
            app._update_validation_state(warn_result)
            await pilot.pause()

            banner = app.query_one("#alert-banner", Static)
            assert banner.display is True
            assert "alert-warning" in banner.classes

            # Trigger runtime scan error on top of active validation warning
            with patch.object(
                SortPipeline, "plan", side_effect=RuntimeError("IO failure")
            ):
                worker = app.run_scan_worker()
                await worker.wait()
                await pilot.pause()

            assert banner.display is True
            assert "alert-critical" in banner.classes
            assert "Scan failed: IO failure" in str(banner.render())
            assert app.query_one("#alert-banner-actions", Horizontal).display is True

            # Click Dismiss -> restores validation warning and hides Retry/Dismiss actions
            await _click_button_when_settled(pilot, app, "#btn-alert-dismiss")
            await pilot.pause()

            assert banner.display is True
            assert "alert-warning" in banner.classes
            assert "alert-critical" not in banner.classes
            assert "Broken shortcut target" in str(banner.render())
            assert app.query_one("#alert-banner-actions", Horizontal).display is False

    asyncio.run(_run())


def test_escape_focus_precedence_modal_and_tree_search(tmp_path: Path) -> None:
    """Escape dismisses modals and hands off #tree-search-input before cancelling active operations."""

    async def _run() -> None:
        app = _make_app(tmp_path)
        async with app.run_test(size=(100, 30)) as pilot:
            mock_pipeline = MagicMock()
            mock_pipeline.state = PipelineLifecycleState.PLANNING
            app.pipeline = mock_pipeline
            app._active_operation_kind = "scan"
            app._reset_cancel_event()

            # 1. Modal open: Escape dismisses modal, does NOT cancel active operation
            app.action_open_command_palette()
            await pilot.pause()
            assert isinstance(app.screen, CommandPaletteModal)
            await pilot.press("escape")
            await pilot.pause()
            assert not isinstance(app.screen, CommandPaletteModal)
            assert not app._get_cancel_event().is_set()

            # 2. Tree search input focused: Escape hands off to #plan-tree, does NOT cancel
            search_inp = app.query_one("#tree-search-input", Input)
            search_inp.focus()
            await pilot.pause()
            assert search_inp.has_focus

            await pilot.press("escape")
            await pilot.pause()
            assert app.query_one("#plan-tree", Tree).has_focus
            assert not app._get_cancel_event().is_set()

            # 3. Main screen tree focused: Escape now cancels active operation
            await pilot.press("escape")
            await pilot.pause()
            assert app._get_cancel_event().is_set()

    asyncio.run(_run())


def test_narrow_80x24_progress_row_and_recovery_banner_compact_layout(
    tmp_path: Path,
) -> None:
    """Verify inline progress row and recovery banner remain compact and visible at 80x24."""

    async def _run() -> None:
        app = _make_app(tmp_path)
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            app._active_operation_kind = "scan"
            app._show_progress_row(cancellable=True)
            app._handle_progress_update(0.6, stage="Scanning workspace...")
            app._apply_worker_failure_ui("scan", "Scan failed: Permission denied")
            await pilot.pause()

            progress_row = app.query_one("#progress-row", Horizontal)
            pb = app.query_one("#main-progress-bar", ProgressBar)
            btn_cancel = app.query_one("#btn-cancel-operation", Button)
            banner = app.query_one("#alert-banner", Static)
            btn_retry = app.query_one("#btn-alert-retry", Button)
            btn_dismiss = app.query_one("#btn-alert-dismiss", Button)

            assert progress_row.display is True
            assert progress_row.region.height == 1
            assert pb.region.width > 0
            assert btn_cancel.display is True
            assert btn_cancel.region.width > 0
            assert btn_cancel.region.right <= 80

            assert banner.display is True
            assert banner.region.height <= 3
            assert btn_retry.region.width > 0
            assert btn_dismiss.region.width > 0
            assert btn_dismiss.region.right <= 80

    asyncio.run(_run())


def test_cancel_execute_partial_prunes_moved_files_and_preserves_unmoved_edits(
    tmp_path: Path,
) -> None:
    """Partial cancellation flushes/prunes only moved paths, keeps unmoved files + edits, and skips _start_scan."""

    async def _run() -> None:
        app = _make_app(tmp_path)
        file_a = tmp_path / "a.txt"
        file_b = tmp_path / "b.txt"
        file_a.write_text("alpha", encoding="utf-8")
        file_b.write_text("beta", encoding="utf-8")

        app.plan = {
            "Docs": {
                "a.txt": {
                    "__type__": "file",
                    "filepath": str(file_a),
                    "target_filename": "a.txt",
                    "folder": "Docs",
                },
                "b.txt": {
                    "__type__": "file",
                    "filepath": str(file_b),
                    "target_filename": "b.txt",
                    "folder": "Docs",
                },
            }
        }
        edit_key_a = f"{str(tmp_path)}::a.txt"
        edit_key_b = f"{str(tmp_path)}::b.txt"
        app._manual_plan_edits = {
            edit_key_a: {
                "doc_relpath": "a.txt",
                "abs_filepath": str(file_a),
                "target_folder": "Docs",
                "target_filename": "a.txt",
            },
            edit_key_b: {
                "doc_relpath": "b.txt",
                "abs_filepath": str(file_b),
                "target_folder": "Docs",
                "target_filename": "b.txt",
            },
        }
        app.locked_files = {"a.txt": "Docs", "b.txt": "Docs"}
        app.selected_paths = {str(file_a), str(file_b)}

        def fake_execute_moves(
            plan: dict[str, Any],
            progress_callback: Any = None,
            cancel_check: Any = None,
            **kwargs: Any,
        ) -> dict[str, Any]:
            return {
                "moves": 1,
                "cancelled": True,
                "audit_report": {
                    "records": [
                        {
                            "relative_source": "a.txt",
                            "source_path": str(file_a),
                            "relative_destination": "Docs/a.txt",
                            "status": "VERIFIED",
                        }
                    ]
                },
            }

        async with app.run_test(size=(100, 30)) as pilot:
            app.rebuild_tree(run_validation=False)
            await pilot.pause()

            mock_session = MagicMock()
            mock_session.base_dir = str(tmp_path)
            mock_session.execute_moves.side_effect = fake_execute_moves
            app.app_session = mock_session

            start_scan_mock = MagicMock()
            app._start_scan = start_scan_mock  # type: ignore[method-assign]

            flush_calls: list[dict[str, Any]] = []
            pending_mock = MagicMock()
            pending_mock.has_pending.return_value = True
            pending_mock.flush_to_storage.side_effect = lambda host, **kw: (
                flush_calls.append(kw)
            )
            app._pending_persistence = pending_mock

            worker = app.run_execute_worker()
            await worker.wait()
            await pilot.pause()

            assert not start_scan_mock.called
            assert len(flush_calls) == 1
            assert flush_calls[0]["flush_all"] is False
            assert "a.txt" in flush_calls[0]["executed_relpaths"]
            assert "b.txt" not in flush_calls[0]["executed_relpaths"]

            assert "a.txt" not in app.plan.get("Docs", {})
            assert "b.txt" in app.plan.get("Docs", {})
            assert edit_key_a not in app._manual_plan_edits
            assert edit_key_b in app._manual_plan_edits
            assert "a.txt" not in app.locked_files
            assert "b.txt" in app.locked_files
            assert str(file_a) not in app.selected_paths
            assert str(file_b) in app.selected_paths

            messages = [a["message"] for a in app.announcements]
            assert any(
                "Execution cancelled." in m
                and "1 file moved" in m
                and "[Ctrl+Z] Undo available." in m
                for m in messages
            )

    asyncio.run(_run())


def test_cancel_execute_zero_moves_omits_undo_hint_and_keeps_full_plan(
    tmp_path: Path,
) -> None:
    """Cancelling execution with 0 moves omits [Ctrl+Z] Undo available and preserves full plan + edits."""

    async def _run() -> None:
        app = _make_app(tmp_path)
        file_a = tmp_path / "a.txt"
        file_a.write_text("alpha", encoding="utf-8")
        app.plan = {
            "Docs": {
                "a.txt": {
                    "__type__": "file",
                    "filepath": str(file_a),
                    "target_filename": "a.txt",
                    "folder": "Docs",
                }
            }
        }
        edit_key_a = f"{str(tmp_path)}::a.txt"
        app._manual_plan_edits = {
            edit_key_a: {
                "doc_relpath": "a.txt",
                "abs_filepath": str(file_a),
                "target_folder": "Docs",
                "target_filename": "a.txt",
            }
        }

        async with app.run_test(size=(100, 30)) as pilot:
            app.rebuild_tree(run_validation=False)
            await pilot.pause()

            mock_session = MagicMock()
            mock_session.base_dir = str(tmp_path)
            mock_session.execute_moves.return_value = {
                "moves": 0,
                "cancelled": True,
                "audit_report": {"records": []},
            }
            app.app_session = mock_session

            start_scan_mock = MagicMock()
            app._start_scan = start_scan_mock  # type: ignore[method-assign]

            worker = app.run_execute_worker()
            await worker.wait()
            await pilot.pause()

            assert not start_scan_mock.called
            assert "a.txt" in app.plan.get("Docs", {})
            assert edit_key_a in app._manual_plan_edits
            messages = [a["message"] for a in app.announcements]
            assert any(
                "Execution cancelled. 0 files moved before stopping." in m
                and "[Ctrl+Z]" not in m
                for m in messages
            )

    asyncio.run(_run())
