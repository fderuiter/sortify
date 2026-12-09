"""Regression tests for TUI log deduplication and plain message formatters."""

import asyncio
from unittest.mock import MagicMock

from textual.widgets import Log

from app.config import AppSettings
from app.core.audit_reporter import generate_audit_report
from app.ui.modals.edit import DirectorySelectModal
from app.ui.notifications import NotificationManager, NotificationMode
from app.ui.tui import AutoSorterTUI


def test_run_execute_worker_logs_plain_summary_and_deduplicates_trash_warning(tmp_path):
    """Executing a move plan logs result.describe() + undo hint with no raw dict and deduplicates trash warning."""

    async def _test():
        NotificationManager.reset_instance()
        mgr = NotificationManager.get_instance()
        mgr.set_mode(NotificationMode.TUI)

        settings = AppSettings(filepath=str(tmp_path / "settings.json"))
        settings._settings_model.AI_CONSENT_GRANTED = True
        app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path), skip_wizard=True)
        mgr.register_tui(app)

        records = [
            {
                "source_path": str(tmp_path / "a.txt"),
                "destination_path": str(tmp_path / "out" / "a.txt"),
                "pre_hash": "123",
                "post_hash": "123",
            }
        ]
        mock_summary = {
            "moves": 1,
            "deleted_folders": 0,
            "protected_folders": 0,
            "cancelled": False,
            "audit_report": generate_audit_report(str(tmp_path), records),
            "trash_handoff": {
                "exported": [],
                "errors": {
                    str(tmp_path / "_Duplicate_Staging" / "dup.txt"): (
                        "Trash unavailable"
                    )
                },
            },
        }

        app.app_session = MagicMock()
        app.app_session.base_dir = str(tmp_path)
        app.app_session.execute_moves.return_value = mock_summary
        app.plan = {"out": {"a.txt": {"__type__": "file"}}}
        app._start_scan = MagicMock()
        app.action_open_audit_report = MagicMock()

        toasts: list[tuple[str, dict]] = []
        orig_notify = app.notify

        def _capture_notify(message, *args, **kwargs):
            toasts.append((str(message), kwargs))
            return orig_notify(message, *args, **kwargs)

        app.notify = _capture_notify

        try:
            async with app.run_test() as pilot:
                log_w = app.query_one("#tui-log", Log)
                worker = app.run_execute_worker()
                await worker.wait()
                await pilot.pause(0.1)

                lines = list(log_w.lines)
                exec_lines = [
                    line
                    for line in lines
                    if "Execution completed successfully!" in line
                ]
                assert len(exec_lines) == 1
                assert "1 moved." in exec_lines[0]
                assert "[Ctrl+Z] Undo available." in exec_lines[0]
                assert "{" not in exec_lines[0]
                assert "}" not in exec_lines[0]
                assert "Summary:" not in exec_lines[0]

                # Trash handoff warning should appear once in #tui-log and also emit a toast
                trash_log_lines = [
                    line
                    for line in lines
                    if "OS Trash" in line or "trash" in line.lower()
                ]
                assert len(trash_log_lines) == 1
                assert any(
                    "OS Trash" in msg or "trash" in msg.lower() for msg, _ in toasts
                )
        finally:
            NotificationManager.reset_instance()

    asyncio.run(_test())


def test_directory_select_modal_confirm_formats_single_and_multiple_folders(tmp_path):
    """Confirming 1 or multiple folders announces and logs plain paths with no Python list syntax."""
    dir_a = tmp_path / "alpha"
    dir_b = tmp_path / "beta"
    dir_a.mkdir()
    dir_b.mkdir()

    async def _test():
        settings = AppSettings(filepath=str(tmp_path / "settings.json"))
        app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path), skip_wizard=True)

        async with app.run_test() as pilot:
            log_w = app.query_one("#tui-log", Log)

            # 1. Single folder selection
            results_single: list = []
            modal_single = DirectorySelectModal(
                current_dir=str(dir_a), settings=settings
            )
            before_single = len(log_w.lines)
            app.push_screen(modal_single, callback=results_single.append)
            await pilot.pause(0.1)
            modal_single.action_confirm()
            await pilot.pause(0.1)

            single_anns = [
                a["message"]
                for a in modal_single.announcements
                if "Confirmed directory selection:" in a["message"]
            ]
            assert len(single_anns) == 1
            assert "[" not in single_anns[0]
            assert "]" not in single_anns[0]
            assert "alpha" in single_anns[0]

            single_logs = [
                line
                for line in log_w.lines[before_single:]
                if "Confirmed directory selection:" in line
            ]
            assert len(single_logs) == 1
            assert "[" not in single_logs[0]
            assert "]" not in single_logs[0]
            assert "alpha" in single_logs[0]

            # 2. Multiple folder selection
            results_multi: list = []
            modal_multi = DirectorySelectModal(
                source_dirs=[str(dir_a), str(dir_b)], settings=settings
            )
            before_multi = len(log_w.lines)
            app.push_screen(modal_multi, callback=results_multi.append)
            await pilot.pause(0.1)
            modal_multi.action_confirm()
            await pilot.pause(0.1)

            multi_anns = [
                a["message"]
                for a in modal_multi.announcements
                if "Confirmed directory selection:" in a["message"]
            ]
            assert len(multi_anns) == 1
            assert "[" not in multi_anns[0]
            assert "]" not in multi_anns[0]
            assert "alpha" in multi_anns[0]
            assert "beta" in multi_anns[0]
            assert ", " in multi_anns[0]

            multi_logs = [
                line
                for line in log_w.lines[before_multi:]
                if "Confirmed directory selection:" in line
            ]
            assert len(multi_logs) == 1
            assert "[" not in multi_logs[0]
            assert "]" not in multi_logs[0]
            assert "alpha" in multi_logs[0]
            assert "beta" in multi_logs[0]
            assert ", " in multi_logs[0]

    asyncio.run(_test())
