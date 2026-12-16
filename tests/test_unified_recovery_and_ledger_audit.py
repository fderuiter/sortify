"""End-to-end tests for unified recovery routing and ledger-backed AuditReportModal."""

from __future__ import annotations

import os
import threading
import time
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from textual.widgets import Button, DataTable, Label, TabbedContent

from smart_autosorter.config import AppSettings
from smart_autosorter.core.mover import execute_moves
from smart_autosorter.core.moves import get_unresolved_failed_entries
from smart_autosorter.core.services import acquire_services
from smart_autosorter.core.session_catalog import (
    RecoveryRollbackResult,
    find_abandoned_sessions,
)
from smart_autosorter.core.store import open_store
from smart_autosorter.ui.modals.reports import AuditReportModal
from smart_autosorter.ui.modals.session import (
    MultiSessionRecoveryModal,
    RollbackConfirmModal,
    SessionRecoveryModal,
)
from smart_autosorter.ui.tui import AutoSorterTUI

pytestmark = [
    pytest.mark.xdist_group(name="tui_recovery_quarantine"),
    pytest.mark.usefixtures("isolated_tui_env"),
]


@pytest.fixture
def isolated_recovery_env(
    isolated_app_dir: Path,
) -> dict[str, Any]:
    """Create an isolated app_dir, Store, workspace, and AppSettings."""
    ws = isolated_app_dir / "workspace"
    ws.mkdir(parents=True, exist_ok=True)
    store = open_store(isolated_app_dir)
    settings = AppSettings(filepath=str(isolated_app_dir / "settings.json"))
    settings._settings_model.AI_CONSENT_GRANTED = True
    return {
        "app_dir": isolated_app_dir,
        "workspace": ws,
        "store": store,
        "settings": settings,
    }


@pytest.mark.anyio
async def test_conflict_paths_scrubbed_and_capped_in_recovery_modals(
    isolated_recovery_env: dict[str, Any],
) -> None:
    """Acceptance 1: Scrubbed conflict_paths with overflow count render in both recovery modals."""
    settings = isolated_recovery_env["settings"]
    ws = isolated_recovery_env["workspace"]
    home = os.path.expanduser("~")
    raw_paths = [
        os.path.join(home, "Documents", f"edited_{idx}.txt") for idx in range(7)
    ]
    inc_info = {
        "session_id": "sess_conflict_001",
        "base_dir": str(ws),
        "status": "partially_rolled_back",
        "recovery_kind": "incomplete_undo",
        "can_resume": False,
        "step_count": 7,
        "conflict_count": 7,
        "conflict_summary": f"Rollback incomplete: hash mismatch on {raw_paths[0]}",
        "conflict_paths": raw_paths,
    }

    app = AutoSorterTUI(settings=settings, base_dir=str(ws))
    async with app.run_test(size=(100, 30)) as pilot:
        single_modal = SessionRecoveryModal(inc_info)
        app.push_screen(single_modal)
        await pilot.pause(0.05)

        paths_lbl = single_modal.query_one("#lbl-recovery-conflict-paths", Label)
        rendered = str(paths_lbl.render())
        assert "edited_0.txt" in rendered
        assert "edited_4.txt" in rendered
        assert "(+2 more)" in rendered
        assert home not in rendered

        cause_lbl = single_modal.query_one("#lbl-recovery-conflict", Label)
        assert home not in str(cause_lbl.render())

        app.pop_screen()
        await pilot.pause(0.05)

        multi_modal = MultiSessionRecoveryModal([inc_info], settings=settings)
        app.push_screen(multi_modal)
        await pilot.pause(0.05)

        multi_paths_lbl = multi_modal.query_one("#lbl-selected-conflict-paths", Label)
        assert multi_paths_lbl.display is True
        multi_rendered = str(multi_paths_lbl.render())
        assert "edited_0.txt" in multi_rendered
        assert "(+4 more)" in multi_rendered
        assert home not in multi_rendered


@pytest.mark.anyio
async def test_incomplete_undo_rollback_routes_to_confirm_clean_only_and_restores_clean_files(
    isolated_recovery_env: dict[str, Any],
) -> None:
    """Acceptance 2 & 3: incomplete_undo Rollback opens RollbackConfirmModal with Select Clean Only and restores clean files."""
    ws = isolated_recovery_env["workspace"]
    store = isolated_recovery_env["store"]
    settings = isolated_recovery_env["settings"]

    (ws / "clean.txt").write_bytes(b"unmodified content")
    (ws / "edited.txt").write_bytes(b"original content")
    plan = {
        "Docs": {
            "clean.txt": {
                "__type__": "file",
                "relative_source": "clean.txt",
                "target_filename": "clean.txt",
            },
            "edited.txt": {
                "__type__": "file",
                "relative_source": "edited.txt",
                "target_filename": "edited.txt",
            },
        }
    }
    with acquire_services(store) as services:
        res = execute_moves(str(ws), plan, services.db, services.history, settings)
        sid = res["session_id"]

    # Edit edited.txt so rollback hits a SHA-256 hash mismatch on edited.txt
    (ws / "Docs" / "edited.txt").write_bytes(b"user edited content after sort")

    # Simulate an incomplete_undo session where clean.txt is still at Docs/clean.txt
    with acquire_services(store) as services:
        services.history._transition_session_status(
            sid,
            "partially_rolled_back",
            error_details=f"Rollback incomplete: file hash mismatch for 1 file(s) ({ws / 'Docs' / 'edited.txt'}).",
            metadata={
                "conflicts_count": 1,
                "conflict_paths": [str(ws / "Docs" / "edited.txt")],
                "incomplete_undo": True,
            },
        )

    abandoned = find_abandoned_sessions(store=store)
    assert len(abandoned) == 1
    inc_info = abandoned[0]
    assert inc_info["recovery_kind"] == "incomplete_undo"
    assert inc_info["conflict_count"] == 1
    assert str(ws / "Docs" / "edited.txt") in inc_info["conflict_paths"]

    app = AutoSorterTUI(settings=settings, base_dir=str(ws))
    with patch(
        "smart_autosorter.core.session_catalog.find_abandoned_sessions",
        return_value=abandoned,
    ):
        async with app.run_test(size=(100, 32)) as pilot:
            w = app.check_abandoned_sessions()
            await w.wait()
            await pilot.pause(0.1)
            assert isinstance(app.screen, SessionRecoveryModal)

            # Clicking Rollback opens RollbackConfirmModal with Select Clean Only pre-applied
            app.screen.query_one("#btn-rollback", Button).press()
            await pilot.pause(0.1)
            assert isinstance(app.screen, RollbackConfirmModal)
            confirm_modal = app.screen
            assert confirm_modal.auto_select_clean_only is True

            await app.workers.wait_for_complete()
            for _ in range(40):
                if not confirm_modal._preflight_loading:
                    break
                await pilot.pause(0.05)

            # Only clean.txt is selected; edited.txt (HASH_MISMATCH) is deselected
            assert confirm_modal.history_error is None
            assert len(confirm_modal.all_items) == 2
            assert len(confirm_modal.selected_step_ids) == 1

            # Confirm clean-only rollback -> runs run_undo_worker asynchronously
            confirm_modal.query_one("#btn-confirm-rollback", Button).press()
            await pilot.pause(0.1)
            await app.workers.wait_for_complete()
            await pilot.pause(0.1)

            # clean.txt restored; edited.txt safely untouched; no false write/permission error
            assert (ws / "clean.txt").read_bytes() == b"unmodified content"
            assert not (ws / "Docs" / "clean.txt").exists()
            assert (ws / "Docs" / "edited.txt").read_bytes() == (
                b"user edited content after sort"
            )
            all_announcements = " ".join(
                a["message"] for a in getattr(app, "announcements", [])
            )
            assert "write/permission error" not in all_announcements.lower()


@pytest.mark.anyio
async def test_real_permission_error_announces_specific_os_error_off_ui_thread(
    isolated_recovery_env: dict[str, Any],
) -> None:
    """Acceptance 4: Real PermissionError announces specific OS error and runs off UI thread."""
    ws = isolated_recovery_env["workspace"]
    settings = isolated_recovery_env["settings"]
    main_tid = threading.get_ident()
    worker_tids: list[int] = []

    def _fake_rollback(*_args: Any, **_kwargs: Any) -> RecoveryRollbackResult:
        worker_tids.append(threading.get_ident())
        return RecoveryRollbackResult(
            ok=False,
            session_id="sess_perm_01",
            error_kind="permission_error",
            message="[Errno 13] Permission denied: '/protected/report.pdf'",
            rollback_completed=False,
        )

    session_info = {
        "session_id": "sess_perm_01",
        "base_dir": str(ws),
        "status": "failed",
        "recovery_kind": "interrupted_sort",
        "can_resume": True,
        "step_count": 2,
    }

    app = AutoSorterTUI(settings=settings, base_dir=str(ws))
    with patch(
        "smart_autosorter.core.session_catalog.roll_back_abandoned_session",
        side_effect=_fake_rollback,
    ):
        async with app.run_test(size=(100, 30)) as pilot:
            app._do_recovery_rollback(session_info)
            await pilot.pause(0.05)
            await app.workers.wait_for_complete()
            await pilot.pause(0.05)

            assert worker_tids and worker_tids[0] != main_tid
            announcements = " ".join(
                a["message"] for a in getattr(app, "announcements", [])
            )
            assert "permission denied" in announcements.lower()
            assert "write/permission error" not in announcements.lower()


@pytest.mark.anyio
async def test_multi_session_rollback_all_skips_conflicted_and_runs_clean_on_worker(
    isolated_recovery_env: dict[str, Any],
) -> None:
    """Scenario 3: Batch Rollback All skips conflicted sessions and rolls back clean ones on worker."""
    ws = isolated_recovery_env["workspace"]
    settings = isolated_recovery_env["settings"]
    main_tid = threading.get_ident()
    seen: list[tuple[str, int]] = []

    def _fake_rollback(
        _settings: Any, info: dict[str, Any], **_kw: Any
    ) -> RecoveryRollbackResult:
        seen.append((str(info["session_id"]), threading.get_ident()))
        return RecoveryRollbackResult(
            ok=True,
            session_id=str(info["session_id"]),
            error_kind="none",
            message=f"Rolled back session '{info['session_id']}'.",
            rollback_completed=True,
        )

    sessions = [
        {
            "session_id": "sess_clean_1",
            "base_dir": str(ws),
            "status": "uncommitted",
            "recovery_kind": "interrupted_sort",
            "can_resume": True,
            "step_count": 3,
        },
        {
            "session_id": "sess_conflicted_2",
            "base_dir": str(ws),
            "status": "partially_rolled_back",
            "recovery_kind": "incomplete_undo",
            "can_resume": False,
            "step_count": 2,
            "conflict_count": 1,
            "conflict_paths": [str(ws / "Docs" / "edited.txt")],
        },
    ]

    app = AutoSorterTUI(settings=settings, base_dir=str(ws))
    with (
        patch(
            "smart_autosorter.core.session_catalog.find_abandoned_sessions",
            return_value=sessions,
        ),
        patch(
            "smart_autosorter.core.session_catalog.roll_back_abandoned_session",
            side_effect=_fake_rollback,
        ),
    ):
        async with app.run_test(size=(100, 30)) as pilot:
            w = app.check_abandoned_sessions()
            await w.wait()
            await pilot.pause(0.1)
            assert isinstance(app.screen, MultiSessionRecoveryModal)

            app.screen.query_one("#btn-rollback-all", Button).press()
            await pilot.pause(0.1)
            await app.workers.wait_for_complete()
            await pilot.pause(0.1)

            assert len(seen) == 1
            assert seen[0][0] == "sess_clean_1"
            assert seen[0][1] != main_tid
            announcements = " ".join(
                a["message"] for a in getattr(app, "announcements", [])
            )
            assert "sess_conflicted_2" in announcements


@pytest.mark.anyio
async def test_persisted_move_ledger_audit_report_opens_failed_tab_and_async_retry_resolves(
    isolated_recovery_env: dict[str, Any],
) -> None:
    """Acceptance 5, 6 & 7: Restarted TUI opens persisted failed moves on tab-failed-queue and resolves via async retry."""
    ws = isolated_recovery_env["workspace"]
    store = isolated_recovery_env["store"]
    settings = isolated_recovery_env["settings"]

    src_file = ws / "daemon_failed.txt"
    src_file.write_text("persisted ledger retry payload", encoding="utf-8")
    dst_file = ws / "Docs" / "daemon_failed.txt"

    # Seed a failed move in MoveLedger as if from a previous session / daemon run
    with acquire_services(store) as services:
        sid = services.history.start_session(str(ws))
        seq = services.history.moves.record_intent(
            sid, str(src_file), str(dst_file), src_sha256="abc123"
        )
        services.history.moves.mark_failed(
            sid, seq, error="Temporary file lock during daemon run"
        )

    assert len(get_unresolved_failed_entries(db_path=str(store.path))) == 1

    # Fresh TUI after restart: no in-memory plan and no app_session!
    app = AutoSorterTUI(settings=settings, base_dir=str(ws))
    assert app.plan == {}
    assert app.app_session is None

    main_tid = threading.get_ident()
    retry_tids: list[int] = []
    controls_disabled_during_retry: list[bool] = []

    from smart_autosorter.core.session import AppSession

    real_retry = AppSession.retry_failed_moves

    def _instrumented_retry(
        self_sess: AppSession, *args: Any, **kwargs: Any
    ) -> dict[str, Any]:
        retry_tids.append(threading.get_ident())
        time.sleep(0.05)
        return real_retry(self_sess, *args, **kwargs)

    with patch.object(
        AppSession, "retry_failed_moves", autospec=True, side_effect=_instrumented_retry
    ):
        async with app.run_test(size=(110, 34)) as pilot:
            app.action_open_audit_report()
            await pilot.pause(0.1)

            assert isinstance(app.screen, AuditReportModal)
            modal = app.screen
            tabs = modal.query_one("#audit-tabs", TabbedContent)
            assert tabs.active == "tab-failed-queue"
            failed_table = modal.query_one("#failed-items-table", DataTable)
            assert failed_table.row_count == 1
            assert modal.focused is failed_table

            # Trigger Retry Selected -> disables retry buttons and runs off UI thread
            btn_retry_sel = modal.query_one("#btn-retry-selected", Button)
            btn_retry_all = modal.query_one("#btn-retry-all", Button)
            btn_retry_sel.press()
            await pilot.pause(0.01)
            controls_disabled_during_retry.append(
                bool(btn_retry_sel.disabled and btn_retry_all.disabled)
            )

            await app.workers.wait_for_complete()
            await pilot.pause(0.1)

            assert retry_tids and retry_tids[0] != main_tid
            assert any(controls_disabled_during_retry)
            assert btn_retry_sel.disabled is False
            assert btn_retry_all.disabled is False

            # File moved, report counts updated, and persisted ledger query is now empty
            assert dst_file.exists()
            assert (
                dst_file.read_text(encoding="utf-8") == "persisted ledger retry payload"
            )
            assert modal.report_data.get("verified_pass_count") == 1
            assert modal.report_data.get("mismatch_fail_count") == 0
            assert failed_table.row_count == 0
            assert get_unresolved_failed_entries(db_path=str(store.path)) == []
