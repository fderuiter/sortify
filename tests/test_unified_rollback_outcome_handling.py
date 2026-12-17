"""Unit and integration tests for unified rollback outcome handling across pipeline, modals, and TUI."""

from __future__ import annotations

import hashlib
import threading
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from textual.widgets import Button, DataTable, Label

from app.config import AppSettings
from app.core.pipeline import (
    PipelineLifecycleState,
    RollbackOutcome,
    SortResult,
    parse_rollback_outcome,
)
from app.core.services import acquire_services
from app.core.session_catalog import (
    RecoveryRollbackResult,
    list_sessions,
)
from app.core.store import open_store
from app.ui.modals.session import (
    HistoryModal,
    MultiSessionRecoveryModal,
    RecoveryResult,
    RollbackConfirmModal,
    RollbackErrorModal,
)
from app.ui.tui import AutoSorterTUI

pytestmark = [
    pytest.mark.xdist_group(name="tui_recovery_quarantine"),
]


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _seed_two_file_session(
    isolated_app_dir: Path,
    tmp_path: Path,
) -> dict[str, Any]:
    """Create a completed two-file session backed by an isolated store."""
    workspace = tmp_path / "workspace"
    workspace.mkdir(parents=True, exist_ok=True)
    store = open_store(isolated_app_dir, legacy_session_root=tmp_path / "none")

    with acquire_services(store) as services:
        history = services.history
        sid = history.start_session(str(workspace))
        docs_dir = workspace / "Docs"
        docs_dir.mkdir(parents=True, exist_ok=True)

        # seq 1: second to replay backwards (clean, will restore)
        # seq 2: first to replay backwards (or vice versa; reverse replay iterates seq DESC)
        src1 = workspace / "alpha.txt"
        dst1 = docs_dir / "alpha.txt"
        payload1 = b"alpha original content"
        dst1.write_bytes(payload1)
        seq1 = history.moves.record_intent(
            sid, str(src1), str(dst1), src_sha256=_sha256(payload1), size=len(payload1)
        )
        history.moves.mark_done(sid, seq1, str(dst1))
        history.moves.mark_verified(sid, seq1)

        src2 = workspace / "beta.txt"
        dst2 = docs_dir / "beta.txt"
        payload2 = b"beta original content"
        dst2.write_bytes(payload2)
        seq2 = history.moves.record_intent(
            sid, str(src2), str(dst2), src_sha256=_sha256(payload2), size=len(payload2)
        )
        history.moves.mark_done(sid, seq2, str(dst2))
        history.moves.mark_verified(sid, seq2)

        history.complete_session(sid)

    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    settings._settings_model.AI_CONSENT_GRANTED = True
    return {
        "workspace": workspace,
        "store": store,
        "session_id": sid,
        "settings": settings,
        "src1": src1,
        "dst1": dst1,
        "src2": src2,
        "dst2": dst2,
    }


def test_parse_rollback_outcome_variants() -> None:
    """Verify parse_rollback_outcome extracts all structured fields across rollback result states."""
    # 1. Full success
    full_ok = SortResult(
        session_id="sess_ok",
        moved=["a.txt", "b.txt"],
        summary={"restored": 2, "session_status": "rolled_back"},
        state=PipelineLifecycleState.ROLLED_BACK,
        rollback_completed=True,
    )
    out_ok = parse_rollback_outcome(full_ok)
    assert out_ok == RollbackOutcome(
        succeeded=True,
        rollback_completed=True,
        restored_count=2,
        failed_count=0,
        session_status="rolled_back",
        disk_mutated=True,
        missing_count=0,
        trashed_remaining=0,
        error_message=None,
    )

    # 2. Partial failure (1 restored before ValueError hash mismatch)
    partial_fail = SortResult(
        session_id="sess_partial",
        moved=["alpha.txt"],
        failed=[("beta.txt", "Rollback incomplete: file hash mismatch")],
        summary={
            "error": "Rollback incomplete: file hash mismatch",
            "session_status": "partially_rolled_back",
            "trashed_unrestorable": 1,
        },
        state=PipelineLifecycleState.FAILED,
        rollback_completed=False,
    )
    out_partial = parse_rollback_outcome(partial_fail)
    assert out_partial.succeeded is False
    assert out_partial.rollback_completed is False
    assert out_partial.restored_count == 1
    assert out_partial.failed_count == 1
    assert out_partial.session_status == "partially_rolled_back"
    assert out_partial.disk_mutated is True
    assert out_partial.trashed_remaining == 1
    assert out_partial.error_message == "Rollback incomplete: file hash mismatch"
    msg = out_partial.format_failure_message()
    assert "1 file(s)" in msg
    assert "1 failed" in msg
    assert "hash mismatch" in msg

    # 3. Pre-mutation failure (0 files moved)
    pre_fail = SortResult(
        session_id="sess_pre",
        moved=[],
        failed=[("sess_pre", "Permission denied")],
        summary={"error": "Permission denied", "session_status": "completed"},
        state=PipelineLifecycleState.FAILED,
        rollback_completed=False,
    )
    out_pre = parse_rollback_outcome(pre_fail)
    assert out_pre.succeeded is False
    assert out_pre.disk_mutated is False
    assert out_pre.restored_count == 0
    assert out_pre.failed_count == 1
    assert out_pre.format_failure_message() == "Permission denied"

    # 4. Selective clean-only rollback (succeeded=True, rollback_completed=False)
    selective = SortResult(
        session_id="sess_sel",
        moved=["alpha.txt"],
        summary={
            "restored": 1,
            "session_status": "partially_rolled_back",
            "missing_count": 1,
        },
        state=PipelineLifecycleState.ROLLED_BACK,
        rollback_completed=False,
    )
    out_sel = parse_rollback_outcome(selective)
    assert out_sel.succeeded is True
    assert out_sel.rollback_completed is False
    assert out_sel.disk_mutated is True
    assert out_sel.missing_count == 1


@pytest.mark.anyio
async def test_history_modal_partial_failure_refreshes_table_evicts_cache_and_rescans_on_close(
    isolated_app_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Partial rollback failure in HistoryModal updates status, evicts cache, shows error modal, and rescans on close."""
    env = _seed_two_file_session(isolated_app_dir, tmp_path)
    sid = env["session_id"]
    ws = env["workspace"]

    # Corrupt beta.txt so reverse replay hits hash mismatch on beta.txt while restoring alpha.txt
    env["dst2"].write_bytes(b"user edited beta after sort")
    sessions = list_sessions(env["store"])

    ui_tid = threading.get_ident()
    list_threads: list[int] = []
    real_list_sessions = list_sessions

    def _tracked_list_sessions(store: Any = None) -> list[dict[str, Any]]:
        list_threads.append(threading.get_ident())
        return real_list_sessions(store=store)

    app = AutoSorterTUI(settings=env["settings"], base_dir=str(ws))
    clear_calls: list[bool] = []
    scan_calls: list[bool] = []

    async with app.run_test(size=(120, 36)) as pilot:
        monkeypatch.setattr(
            "app.core.session_catalog.list_sessions", _tracked_list_sessions
        )
        monkeypatch.setattr(
            app, "_clear_manual_plan_edits", lambda: clear_calls.append(True)
        )
        monkeypatch.setattr(app, "_start_scan", lambda: scan_calls.append(True))

        app.action_open_history()
        await pilot.pause(0.1)
        await app.workers.wait_for_complete()
        await pilot.pause(0.1)
        assert isinstance(app.screen, HistoryModal)
        modal = app.screen
        modal.sessions = list(sessions)
        modal._rebuild_sessions_table(preferred_sid=sid)
        modal._session_moves_cache[sid] = [{"seq": 1}, {"seq": 2}]

        modal._rollback_in_progress = True
        worker = modal.run_rollback_worker(sid)
        await worker.wait()
        await pilot.pause(0.1)

        # 1. alpha.txt restored on disk; beta.txt kept at sorted destination
        assert env["src1"].exists()
        assert not env["dst1"].exists()
        assert env["dst2"].exists()

        # 2. RollbackErrorModal is shown with both restored and failed counts
        assert isinstance(app.screen, RollbackErrorModal)
        err_text = str(app.screen.query_one("#lbl-error-message", Label).render())
        assert "1 file(s)" in err_text
        assert "1 failed" in err_text
        assert "hash mismatch" in err_text.lower()

        # 3. HistoryModal refreshed status off UI thread, evicted stale cache, and marked mutations
        assert list_threads and all(tid != ui_tid for tid in list_threads)
        cached_moves = modal._session_moves_cache.get(sid)
        assert cached_moves is None or (
            len(cached_moves) == 1
            and cached_moves[0].get("step_id") == 2
            and "beta.txt" in str(cached_moves[0].get("target_path", ""))
        )
        assert modal.has_mutations is True
        refreshed = modal._find_session(sid)
        assert refreshed is not None
        assert refreshed["status"] == "partially_rolled_back"

        # 4. Dismiss RollbackErrorModal, then close HistoryModal -> triggers _clear_manual_plan_edits + _start_scan
        app.screen.action_close()
        await pilot.pause(0.05)
        assert app.screen is modal
        modal.action_cancel()
        await pilot.pause(0.05)

        assert len(clear_calls) == 1
        assert len(scan_calls) == 1


@pytest.mark.anyio
async def test_history_modal_pre_mutation_failure_skips_rescan(
    isolated_app_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When HistoryModal rollback fails before mutating disk or status, has_mutations stays False and no rescan runs."""
    env = _seed_two_file_session(isolated_app_dir, tmp_path)
    sid = env["session_id"]
    ws = env["workspace"]
    sessions = list_sessions(env["store"])

    def _fail_before_mutation(self: Any, _sid: str, **_kwargs: Any) -> int:
        raise PermissionError("Locked before any move")

    app = AutoSorterTUI(settings=env["settings"], base_dir=str(ws))
    scan_calls: list[bool] = []

    async with app.run_test(size=(120, 36)) as pilot:
        monkeypatch.setattr(
            "app.core.history.HistoryManager.rollback", _fail_before_mutation
        )
        monkeypatch.setattr(app, "_start_scan", lambda: scan_calls.append(True))

        app.action_open_history()
        await pilot.pause(0.1)
        await app.workers.wait_for_complete()
        await pilot.pause(0.1)
        assert isinstance(app.screen, HistoryModal)
        modal = app.screen
        modal.sessions = list(sessions)
        modal._rebuild_sessions_table(preferred_sid=sid)

        modal._rollback_in_progress = True
        worker = modal.run_rollback_worker(sid)
        await worker.wait()
        await pilot.pause(0.1)

        assert isinstance(app.screen, RollbackErrorModal)
        assert modal.has_mutations is False

        app.screen.action_close()
        await pilot.pause(0.05)
        modal.action_cancel()
        await pilot.pause(0.05)

        assert scan_calls == []


@pytest.mark.anyio
async def test_tui_direct_undo_partial_failure_rescans_and_pre_mutation_skips_rescan(
    isolated_app_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AutoSorterTUI.run_undo_worker rescans on partial failure (disk_mutated=True) and skips rescan when no files moved."""
    env = _seed_two_file_session(isolated_app_dir, tmp_path)
    sid = env["session_id"]
    ws = env["workspace"]

    # Corrupt beta.txt so alpha.txt restores and beta.txt fails with hash mismatch
    env["dst2"].write_bytes(b"modified beta")

    app = AutoSorterTUI(settings=env["settings"], base_dir=str(ws))
    clear_calls: list[bool] = []
    scan_calls: list[bool] = []

    async with app.run_test(size=(120, 36)) as pilot:
        monkeypatch.setattr(
            app, "_clear_manual_plan_edits", lambda: clear_calls.append(True)
        )
        monkeypatch.setattr(app, "_start_scan", lambda: scan_calls.append(True))

        worker = app.run_undo_worker(sid)
        await worker.wait()
        await pilot.pause(0.1)

        assert env["src1"].exists()
        assert isinstance(app.screen, RollbackErrorModal)
        err_text = str(app.screen.query_one("#lbl-error-message", Label).render())
        assert "1 file(s)" in err_text
        assert "1 failed" in err_text
        assert len(clear_calls) == 1
        assert len(scan_calls) == 1

        # Dismiss modal, then trigger a pre-mutation failure -> no second scan
        app.screen.action_close()
        await pilot.pause(0.05)

        def _pre_mutation_fail(self: Any, _sid: str, **_kwargs: Any) -> int:
            raise PermissionError("Access denied immediately")

        monkeypatch.setattr(
            "app.core.history.HistoryManager.rollback", _pre_mutation_fail
        )
        worker2 = app.run_undo_worker(sid)
        await worker2.wait()
        await pilot.pause(0.1)

        assert isinstance(app.screen, RollbackErrorModal)
        assert len(clear_calls) == 1
        assert len(scan_calls) == 1


@pytest.mark.anyio
async def test_multi_recovery_conflict_rollback_waits_keeps_row_on_failure_and_rescans_if_mutated(
    isolated_app_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """MultiSessionRecoveryModal conflict rollback runs via _run_single_rollback_worker, keeps/refreshes row on failure, and rescans when files moved."""
    ws = tmp_path / "ws"
    ws.mkdir()
    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    settings._settings_model.AI_CONSENT_GRANTED = True

    conflicted_session = {
        "session_id": "sess_conflict_01",
        "base_dir": str(ws),
        "status": "partially_rolled_back",
        "recovery_kind": "incomplete_undo",
        "can_resume": False,
        "step_count": 2,
        "conflict_count": 1,
        "conflict_paths": [str(ws / "Docs" / "edited.txt")],
        "conflict_summary": "1 modified file had hash mismatch",
    }
    refreshed_after_fail = {
        **conflicted_session,
        "status": "failed",
        "step_count": 1,
    }

    run_undo_calls: list[str] = []
    scan_calls: list[bool] = []
    worker_tids: list[int] = []
    ui_tid = threading.get_ident()

    def _fake_roll_back(
        _settings: Any, _info: dict[str, Any], **_kwargs: Any
    ) -> RecoveryRollbackResult:
        worker_tids.append(threading.get_ident())
        return RecoveryRollbackResult(
            ok=False,
            session_id="sess_conflict_01",
            error_kind="permission_error",
            message="Permission denied on edited.txt",
            restored_count=1,
            rollback_completed=False,
            session_status="failed",
        )

    app = AutoSorterTUI(settings=settings, base_dir=str(ws))
    async with app.run_test(size=(100, 32)) as pilot:
        monkeypatch.setattr(
            app, "run_undo_worker", lambda sid, **kw: run_undo_calls.append(sid)
        )
        monkeypatch.setattr(
            app, "action_scan_directory", lambda: scan_calls.append(True)
        )
        monkeypatch.setattr(
            "app.core.session_catalog.roll_back_abandoned_session", _fake_roll_back
        )
        monkeypatch.setattr(
            "app.core.session_catalog.find_abandoned_sessions",
            lambda *a, **k: [refreshed_after_fail],
        )

        modal = MultiSessionRecoveryModal([conflicted_session], settings=settings)
        app.push_screen(modal)
        await pilot.pause(0.05)

        # Click Rollback -> opens RollbackConfirmModal
        modal.query_one("#btn-rollback", Button).press()
        await pilot.pause(0.05)
        assert isinstance(app.screen, RollbackConfirmModal)
        confirm_modal = app.screen
        await app.workers.wait_for_complete()
        await pilot.pause(0.05)

        # Confirm rollback -> must use _run_single_rollback_worker, NOT fire-and-forget app.run_undo_worker
        confirm_modal.dismiss(
            {
                "confirmed": True,
                "session_id": "sess_conflict_01",
                "allow_missing": False,
                "ignore_missing": False,
                "selected_step_ids": None,
            }
        )
        await pilot.pause(0.05)
        await app.workers.wait_for_complete()
        await pilot.pause(0.05)

        assert run_undo_calls == []
        assert worker_tids and all(tid != ui_tid for tid in worker_tids)
        # Modal stayed open, row was kept and refreshed with new status & step_count
        assert app.screen is modal
        assert len(modal.sessions) == 1
        assert modal.sessions[0]["status"] == "failed"
        assert modal.sessions[0]["step_count"] == 1
        table = modal.query_one("#sessions-table", DataTable)
        assert table.row_count == 1
        # Workspace rescan triggered because restored_count == 1
        assert len(scan_calls) == 1


@pytest.mark.anyio
async def test_multi_recovery_in_modal_completion_does_not_double_invoke_do_recovery_rollback(
    isolated_app_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Completing the last session inside MultiSessionRecoveryModal dismisses without re-triggering _do_recovery_rollback."""
    ws = tmp_path / "ws"
    ws.mkdir()
    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    settings._settings_model.AI_CONSENT_GRANTED = True

    sessions = [
        {
            "session_id": "sess_last_01",
            "base_dir": str(ws),
            "status": "failed",
            "step_count": 2,
        },
        {
            "session_id": "sess_last_02",
            "base_dir": str(ws),
            "status": "failed",
            "step_count": 1,
        },
    ]

    do_recovery_calls: list[str] = []
    rollback_calls: list[str] = []

    def _fake_roll_back(
        _settings: Any, info: dict[str, Any], **_kwargs: Any
    ) -> RecoveryRollbackResult:
        sid = str(info.get("session_id") or "")
        rollback_calls.append(sid)
        return RecoveryRollbackResult(
            ok=True,
            session_id=sid,
            error_kind="none",
            message=f"Rolled back session '{sid}'.",
            restored_count=1,
            rollback_completed=True,
            session_status="rolled_back",
        )

    app = AutoSorterTUI(settings=settings, base_dir=str(ws))
    with patch(
        "app.core.session_catalog.find_abandoned_sessions",
        return_value=sessions,
    ):
        async with app.run_test(size=(100, 32)) as pilot:
            monkeypatch.setattr(
                "app.core.session_catalog.roll_back_abandoned_session", _fake_roll_back
            )
            monkeypatch.setattr(
                app,
                "_do_recovery_rollback",
                lambda s: do_recovery_calls.append(str(s.get("session_id"))),
            )
            monkeypatch.setattr(app, "action_scan_directory", lambda: None)

            w = app.check_abandoned_sessions()
            await w.wait()
            await pilot.pause(0.1)
            assert isinstance(app.screen, MultiSessionRecoveryModal)
            modal = app.screen

            # Roll back first session in-modal
            modal.query_one("#btn-rollback", Button).press()
            await pilot.pause(0.05)
            await app.workers.wait_for_complete()
            await pilot.pause(0.05)
            assert app.screen is modal
            assert len(modal.sessions) == 1

            # Roll back second (last) session in-modal -> modal dismisses with handled=True
            modal.query_one("#btn-rollback", Button).press()
            await pilot.pause(0.05)
            await app.workers.wait_for_complete()
            await pilot.pause(0.1)

            assert app.screen is not modal
            assert rollback_calls == ["sess_last_01", "sess_last_02"]
            # Must NOT invoke _do_recovery_rollback a second time on dismissal!
            assert do_recovery_calls == []


def test_recovery_result_handled_flag_preserves_str_equality() -> None:
    """Verify RecoveryResult(handled=True) remains equal to its action string."""
    res = RecoveryResult(
        "rollback", session={"session_id": "s1"}, sessions=[], handled=True
    )
    assert res == "rollback"
    assert res.handled is True
    default_res = RecoveryResult("rollback", session={"session_id": "s1"})
    assert default_res.handled is False
