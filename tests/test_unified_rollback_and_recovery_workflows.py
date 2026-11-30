"""End-to-end tests for unified rollback planning, missing-target safety, and recovery workflows."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from textual.widgets import Button, Checkbox, DataTable, Label, Select, TabbedContent

from app.cli.undo_cli import execute_undo_command
from app.config import AppSettings
from app.core.db_conn import get_db_connection
from app.core.move_retry import execute_journaled_retry
from app.core.mover import execute_moves
from app.core.pipeline import SortPipeline
from app.core.services import acquire_services
from app.core.session import AppSession
from app.core.session_catalog import (
    find_abandoned_sessions,
    list_sessions,
)
from app.core.store import open_store
from app.ui.modals.reports import AuditReportModal
from app.ui.modals.session import (
    HistoryModal,
    MultiSessionRecoveryModal,
    RollbackConfirmModal,
    SessionRecoveryModal,
)
from app.ui.tui import AutoSorterTUI


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


@pytest.fixture
def isolated_store_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> dict[str, Any]:
    """Create an isolated workspace + app store redirected via AUTOSORTER_APP_DIR."""
    app_dir = tmp_path / "app_dir"
    sess_root = tmp_path / "legacy_sessions"
    workspace = tmp_path / "workspace"
    app_dir.mkdir(parents=True)
    sess_root.mkdir(parents=True)
    workspace.mkdir(parents=True)

    monkeypatch.setenv("AUTOSORTER_APP_DIR", str(app_dir))
    monkeypatch.setattr("app.config.get_app_dir", lambda: app_dir)

    store = open_store(app_dir, legacy_session_root=sess_root)
    settings = AppSettings()
    settings._settings_model.AI_CONSENT_GRANTED = True
    return {
        "tmp_path": tmp_path,
        "app_dir": app_dir,
        "sess_root": sess_root,
        "workspace": workspace,
        "store": store,
        "settings": settings,
    }


def _create_sorted_session(
    workspace: Path,
    store: Any,
    files: dict[str, tuple[str, bytes]],
) -> str:
    """Create a completed session with verified moves from root -> subfolder."""
    with acquire_services(store) as services:
        history = services.history
        sid = history.start_session(str(workspace))
        for rel_src, (rel_dst, payload) in files.items():
            src_path = workspace / rel_src
            dst_path = workspace / rel_dst
            dst_path.parent.mkdir(parents=True, exist_ok=True)
            dst_path.write_bytes(payload)
            seq = history.moves.record_intent(
                sid,
                str(src_path),
                str(dst_path),
                src_sha256=_sha256(payload),
                size=len(payload),
            )
            history.moves.mark_done(sid, seq, str(dst_path))
            history.moves.mark_verified(sid, seq)
        history.complete_session(sid)
    return sid


@pytest.mark.anyio
async def test_preflight_hash_mismatch_parity_between_cli_dry_run_and_tui_modal(
    isolated_store_env: dict[str, Any],
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Criterion 1: Modifying a sorted target file flags HASH_MISMATCH in both CLI --dry-run (0 dropped rows) and RollbackConfirmModal."""
    ws = isolated_store_env["workspace"]
    store = isolated_store_env["store"]
    settings = isolated_store_env["settings"]

    sid = _create_sorted_session(
        ws,
        store,
        {
            "clean.txt": ("Docs/clean.txt", b"original clean bytes"),
            "edited.txt": ("Docs/edited.txt", b"original edited bytes"),
            "collided.txt": ("Docs/collided.txt", b"original collided bytes"),
        },
    )
    # Modify Docs/edited.txt after sorting -> HASH_MISMATCH
    (ws / "Docs" / "edited.txt").write_bytes(b"post-sort user edits MUST NOT BE LOST")
    # Create a distinct file at original collided.txt -> COLLISION
    (ws / "collided.txt").write_bytes(b"new occupant at original location")

    # 1. CLI `undo --dry-run` prints all 3 planned step rows (0 dropped) and exact counts
    ns = argparse.Namespace(
        list=False,
        list_moves=False,
        dry_run=True,
        latest=True,
        export=None,
        format=None,
        ledger_db=None,
        session_id=None,
        json=False,
        quiet=False,
        step_ids=None,
        files=None,
        force=False,
    )
    with pytest.raises(SystemExit) as exc_info:
        execute_undo_command(ns, settings)
    assert exc_info.value.code == 0

    captured = capsys.readouterr()
    out = captured.out
    assert (
        "Total: 3 | Clean: 1 | Collisions: 1 | Missing: 0 | Hash Mismatches: 1" in out
    )
    assert "(CLEAN)" in out and "clean.txt" in out
    assert "(HASH_MISMATCH)" in out and "edited.txt" in out
    assert "(COLLISION)" in out and "collided.txt" in out

    # 2. TUI RollbackConfirmModal shows identical counts + badges and Select Clean Only restores unmodified files safely
    sessions = list_sessions(store)
    target_sess = next(s for s in sessions if s["session_id"] == sid)

    app = AutoSorterTUI(settings=settings, base_dir=str(ws))
    async with app.run_test(size=(100, 30)) as pilot:
        dismiss_payload: dict[str, Any] | None = None

        def _capture(res: dict[str, Any] | None) -> None:
            nonlocal dismiss_payload
            dismiss_payload = res

        modal = RollbackConfirmModal(session_info=target_sess)
        app.push_screen(modal, _capture)
        await pilot.pause()

        assert "Total: 3" in str(modal.query_one("#lbl-summary-total", Label).render())
        assert "Clean: 1" in str(modal.query_one("#lbl-summary-clean", Label).render())
        assert "Hash Mismatches: 1" in str(
            modal.query_one("#lbl-summary-hash-mismatches", Label).render()
        )
        assert "Collisions: 1" in str(
            modal.query_one("#lbl-summary-collisions", Label).render()
        )
        assert "Missing: 0" in str(
            modal.query_one("#lbl-summary-missing", Label).render()
        )

        # Click "Select Clean Only" -> selects clean + collision (restorable), excludes HASH_MISMATCH
        modal.query_one("#btn-select-clean", Button).press()
        await pilot.pause()
        assert len(modal.selected_step_ids) == 2
        assert "Hash Mismatches: 0" in str(
            modal.query_one("#lbl-summary-hash-mismatches", Label).render()
        )

        modal.query_one("#btn-confirm-rollback", Button).press()
        await pilot.pause()

    assert dismiss_payload is not None
    assert dismiss_payload["confirmed"] is True
    assert len(dismiss_payload["selected_step_ids"]) == 2

    undo_res = SortPipeline(None, settings=settings).undo(
        sid,
        selected_step_ids=dismiss_payload["selected_step_ids"],
    )
    assert undo_res.ok is True
    assert (ws / "clean.txt").read_bytes() == b"original clean bytes"
    # Edited file was untouched at sorted destination!
    assert (ws / "Docs" / "edited.txt").read_bytes() == (
        b"post-sort user edits MUST NOT BE LOST"
    )
    # Unwound rows deleted; only 1 remaining move in DB under partially_rolled_back
    sessions_after = {s["session_id"]: s for s in list_sessions(store)}
    assert sessions_after[sid]["status"] == "partially_rolled_back"
    assert sessions_after[sid]["step_count"] == 1


def test_plain_undo_with_unmounted_missing_folder_keeps_partially_rolled_back_until_remount(
    isolated_store_env: dict[str, Any],
) -> None:
    """Criterion 2: Plain `undo` restores clean files and keeps missing steps undoable in `partially_rolled_back` until remount."""
    ws = isolated_store_env["workspace"]
    store = isolated_store_env["store"]
    settings = isolated_store_env["settings"]

    sid = _create_sorted_session(
        ws,
        store,
        {
            "local.txt": ("LocalDocs/local.txt", b"local content"),
            "mounted.txt": ("ExternalDrive/mounted.txt", b"mounted drive content"),
        },
    )

    # Simulate ExternalDrive unmounted by moving it outside workspace temporarily
    unmounted_stash = isolated_store_env["tmp_path"] / "unmounted_drive_backup"
    os.rename(ws / "ExternalDrive", unmounted_stash)

    # Run plain CLI `undo` (without --force)
    ns_plain = argparse.Namespace(
        list=False,
        list_moves=False,
        dry_run=False,
        latest=True,
        export=None,
        format=None,
        ledger_db=None,
        session_id=sid,
        json=False,
        quiet=True,
        step_ids=None,
        files=None,
        force=False,
    )
    with pytest.raises(SystemExit) as exc_plain1:
        execute_undo_command(ns_plain, settings)
    assert exc_plain1.value.code == 0

    # Local file is restored; session stays partially_rolled_back with 1 remaining step!
    assert (ws / "local.txt").read_bytes() == b"local content"
    assert not (ws / "LocalDocs" / "local.txt").exists()

    mid_sessions = {s["session_id"]: s for s in list_sessions(store)}
    assert mid_sessions[sid]["status"] == "partially_rolled_back"
    assert mid_sessions[sid]["step_count"] == 1

    # Remount ExternalDrive and run plain `undo` again -> restores mounted.txt and finalizes rolled_back!
    os.rename(unmounted_stash, ws / "ExternalDrive")
    with pytest.raises(SystemExit) as exc_plain2:
        execute_undo_command(ns_plain, settings)
    assert exc_plain2.value.code == 0

    assert (ws / "mounted.txt").read_bytes() == b"mounted drive content"
    final_sessions = {s["session_id"]: s for s in list_sessions(store)}
    assert final_sessions[sid]["status"] == "rolled_back"
    assert final_sessions[sid]["step_count"] == 0


@pytest.mark.anyio
async def test_force_cli_and_allow_missing_tui_finalize_rolled_back(
    isolated_store_env: dict[str, Any],
) -> None:
    """Criterion 3: `undo --force` and TUI `Allow missing targets` skip missing targets and finalize `rolled_back`."""
    ws = isolated_store_env["workspace"]
    store = isolated_store_env["store"]
    settings = isolated_store_env["settings"]

    # Part A: CLI `undo --force`
    sid_cli = _create_sorted_session(
        ws,
        store,
        {
            "present_cli.txt": ("Docs/present_cli.txt", b"present cli"),
            "deleted_cli.txt": ("Docs/deleted_cli.txt", b"deleted cli"),
        },
    )
    os.remove(ws / "Docs" / "deleted_cli.txt")

    ns_force = argparse.Namespace(
        list=False,
        list_moves=False,
        dry_run=False,
        latest=False,
        export=None,
        format=None,
        ledger_db=None,
        session_id=sid_cli,
        json=False,
        quiet=True,
        step_ids=None,
        files=None,
        force=True,
    )
    with pytest.raises(SystemExit) as exc_force:
        execute_undo_command(ns_force, settings)
    assert exc_force.value.code == 0

    assert (ws / "present_cli.txt").read_bytes() == b"present cli"
    by_sid = {s["session_id"]: s for s in list_sessions(store)}
    assert by_sid[sid_cli]["status"] == "rolled_back"

    # Part B: TUI `Allow missing targets` (#chk-ignore-missing) via HistoryModal -> RollbackConfirmModal
    sid_tui = _create_sorted_session(
        ws,
        store,
        {
            "present_tui.txt": ("Docs/present_tui.txt", b"present tui"),
            "deleted_tui.txt": ("Docs/deleted_tui.txt", b"deleted tui"),
        },
    )
    os.remove(ws / "Docs" / "deleted_tui.txt")

    app = AutoSorterTUI(settings=settings, base_dir=str(ws))
    async with app.run_test(size=(100, 30)) as pilot:
        hist_modal = HistoryModal(sessions=list_sessions(store), base_dir=str(ws))
        app.push_screen(hist_modal)
        await pilot.pause()

        hist_modal.query_one("#select-history-session", Select).value = sid_tui
        await pilot.pause()
        hist_modal.query_one("#btn-rollback-session", Button).press()
        await pilot.pause()

        assert isinstance(app.screen, RollbackConfirmModal)
        confirm_modal = app.screen
        chk = confirm_modal.query_one("#chk-ignore-missing", Checkbox)
        assert chk.value is False
        chk.value = True
        await pilot.pause()

        confirm_modal.query_one("#btn-confirm-rollback", Button).press()
        await pilot.pause()
        await app.workers.wait_for_complete()
        await pilot.pause()

    assert (ws / "present_tui.txt").read_bytes() == b"present tui"
    by_sid_after = {s["session_id"]: s for s in list_sessions(store)}
    assert by_sid_after[sid_tui]["status"] == "rolled_back"


@pytest.mark.anyio
async def test_startup_recovery_distinguishes_interrupted_sort_resume_from_incomplete_undo(
    isolated_store_env: dict[str, Any],
) -> None:
    """Criterion 4: Startup recovery resumes interrupted sorts under original session_id and blocks Resume on incomplete undos."""
    ws = isolated_store_env["workspace"]
    store = isolated_store_env["store"]
    settings = isolated_store_env["settings"]

    # 1. Create an interrupted sort: 2 files in plan, hard crash after chunk 1 moves file 1
    (ws / "alpha.txt").write_bytes(b"alpha content")
    (ws / "beta.txt").write_bytes(b"beta content")
    plan = {
        "Docs": {
            "alpha.txt": {
                "__type__": "file",
                "relative_source": "alpha.txt",
                "target_filename": "alpha.txt",
            },
            "beta.txt": {
                "__type__": "file",
                "relative_source": "beta.txt",
                "target_filename": "beta.txt",
            },
        }
    }

    class _SimulatedHardCrash(BaseException):
        """Simulate abrupt process crash after chunk 1 completes."""

    from app.core import resilient_file_ops

    real_move = resilient_file_ops.resilient_move
    call_counter = {"n": 0}

    def _crash_on_second(src: str, dst: str, **kw: Any) -> Any:
        call_counter["n"] += 1
        if call_counter["n"] == 2:
            raise _SimulatedHardCrash("Simulated mid-sort crash")
        return real_move(src, dst, **kw)

    with acquire_services(store) as services:
        with (
            patch(
                "app.core.resilient_file_ops.resilient_move",
                side_effect=_crash_on_second,
            ),
            pytest.raises(_SimulatedHardCrash),
        ):
            execute_moves(
                str(ws),
                plan,
                services.db,
                services.history,
                settings,
                chunk_size=1,
            )

    abandoned = find_abandoned_sessions(store=store)
    assert len(abandoned) == 1
    interrupted = abandoned[0]
    orig_sid = interrupted["session_id"]
    assert interrupted["recovery_kind"] == "interrupted_sort"
    assert interrupted["can_resume"] is True
    assert interrupted["session_dir"] is not None
    assert interrupted["plan_path"] is not None
    assert os.path.exists(interrupted["plan_path"])

    # Resume via AutoSorterTUI._do_recovery_resume -> must complete under orig_sid without creating a 2nd session!
    app = AutoSorterTUI(settings=settings, base_dir=str(ws))
    async with app.run_test(size=(100, 30)) as pilot:
        app._do_recovery_resume(interrupted)
        await pilot.pause()
        await app.workers.wait_for_complete()
        await pilot.pause()

    assert (ws / "Docs" / "alpha.txt").read_bytes() == b"alpha content"
    assert (ws / "Docs" / "beta.txt").read_bytes() == b"beta content"

    all_sessions = list_sessions(store)
    ws_sessions = [s for s in all_sessions if s["base_dir"] == str(ws)]
    assert len(ws_sessions) == 1
    assert ws_sessions[0]["session_id"] == orig_sid
    assert ws_sessions[0]["status"] == "completed"

    # 2. Now modify Docs/beta.txt and run rollback -> triggers HASH_MISMATCH incomplete_undo!
    (ws / "Docs" / "beta.txt").write_bytes(b"modified after sort!")
    with acquire_services(store) as services:
        with pytest.raises(ValueError, match="hash mismatch"):
            services.history.rollback(orig_sid)

    # alpha.txt was restored & its move record deleted; beta.txt remains in partially_rolled_back as incomplete_undo
    assert (ws / "alpha.txt").read_bytes() == b"alpha content"
    assert (ws / "Docs" / "beta.txt").read_bytes() == b"modified after sort!"

    abandoned_undo = find_abandoned_sessions(store=store)
    assert len(abandoned_undo) == 1
    inc_info = abandoned_undo[0]
    assert inc_info["session_id"] == orig_sid
    assert inc_info["status"] == "partially_rolled_back"
    assert inc_info["recovery_kind"] == "incomplete_undo"
    assert inc_info["can_resume"] is False
    assert inc_info["conflict_summary"] is not None
    assert "hash mismatch" in inc_info["conflict_summary"].lower()

    # Verify SessionRecoveryModal & MultiSessionRecoveryModal hide/disable Resume and announce conflict cause
    app2 = AutoSorterTUI(settings=settings, base_dir=str(ws))
    async with app2.run_test(size=(100, 30)) as pilot:
        rec_modal = SessionRecoveryModal(inc_info)
        app2.push_screen(rec_modal)
        await pilot.pause()

        btn_resume = rec_modal.query_one("#btn-resume", Button)
        assert btn_resume.disabled is True
        assert btn_resume.display is False
        assert rec_modal.focused is rec_modal.query_one("#btn-rollback", Button)
        announcements = " ".join(a["message"] for a in rec_modal.announcements)
        assert "incomplete undo" in announcements.lower()
        assert "hash mismatch" in announcements.lower()
        app2.pop_screen()
        await pilot.pause()

        multi_modal = MultiSessionRecoveryModal([inc_info], settings=settings)
        app2.push_screen(multi_modal)
        await pilot.pause()
        m_resume = multi_modal.query_one("#btn-resume", Button)
        assert m_resume.disabled is True
        assert m_resume.display is False


@pytest.mark.anyio
async def test_audit_report_modal_move_fail_filter_and_active_tab_row_key_retry(
    isolated_store_env: dict[str, Any],
) -> None:
    """Criterion 5: AuditReportModal filters MOVE_FAIL and retries the exact highlighted record on the active tab."""
    ws = isolated_store_env["workspace"]
    settings = isolated_store_env["settings"]

    report_data = {
        "base_dir": str(ws),
        "total_files": 3,
        "verified_pass_count": 1,
        "mismatch_fail_count": 2,
        "skipped_count": 0,
        "unverified_count": 0,
        "records": [
            {
                "filename": "pass_doc.pdf",
                "status": "VERIFIED_PASS",
                "status_badge": "[PASS]",
                "relative_source": "pass_doc.pdf",
                "relative_destination": "Docs/pass_doc.pdf",
                "source_path": str(ws / "pass_doc.pdf"),
                "destination_path": str(ws / "Docs" / "pass_doc.pdf"),
            },
            {
                "filename": "mismatch_first.pdf",
                "status": "MISMATCH_FAIL",
                "status_badge": "[FAIL]",
                "error": "Hash mismatch",
                "relative_source": "mismatch_first.pdf",
                "relative_destination": "Docs/mismatch_first.pdf",
                "source_path": str(ws / "mismatch_first.pdf"),
                "destination_path": str(ws / "Docs" / "mismatch_first.pdf"),
            },
            {
                "filename": "locked_move_second.pdf",
                "status": "MOVE_FAIL",
                "status_badge": "[MOVE FAIL]",
                "error": "Permission denied",
                "relative_source": "locked_move_second.pdf",
                "relative_destination": "Docs/locked_move_second.pdf",
                "source_path": str(ws / "locked_move_second.pdf"),
                "destination_path": str(ws / "Docs" / "locked_move_second.pdf"),
            },
        ],
    }

    retried_batches: list[list[dict[str, Any]]] = []

    def _record_retry(items_to_retry: list[dict[str, Any]]) -> None:
        retried_batches.append(list(items_to_retry))

    app = AutoSorterTUI(settings=settings, base_dir=str(ws))
    async with app.run_test(size=(100, 30)) as pilot:
        modal = AuditReportModal(report_data=report_data)
        with patch.object(modal, "_execute_retry", side_effect=_record_retry):
            app.push_screen(modal)
            await pilot.pause()

            # Hidden #failed-items-table has cursor_row == 0 pointing to mismatch_first.pdf!
            failed_table = modal.query_one("#failed-items-table", DataTable)
            assert failed_table.row_count == 2
            assert failed_table.cursor_row == 0

            # Filter #audit-table on active #tab-all-records to MOVE_FAIL -> only locked_move_second.pdf is shown at row 0!
            status_sel = modal.query_one("#audit-status-filter", Select)
            status_sel.value = "MOVE_FAIL"
            await pilot.pause()

            audit_table = modal.query_one("#audit-table", DataTable)
            assert audit_table.row_count == 1
            audit_table.move_cursor(row=0)
            await pilot.pause()

            # Retry Selected on active #tab-all-records MUST retry locked_move_second.pdf, NOT mismatch_first.pdf!
            modal.action_retry_selected()
            assert len(retried_batches) == 1
            assert retried_batches[0][0]["filename"] == "locked_move_second.pdf"

            # Switching to #tab-failed-queue and selecting row 0 retries mismatch_first.pdf
            tabs = modal.query_one("#audit-tabs", TabbedContent)
            tabs.query_one("Tabs").focus()
            await pilot.press("right")
            await pilot.pause(0.2)
            assert tabs.active == "tab-failed-queue"
            failed_table.move_cursor(row=0)
            await pilot.pause()
            modal.action_retry_selected()
            assert len(retried_batches) == 2
            assert retried_batches[1][0]["filename"] == "mismatch_first.pdf"


@pytest.mark.anyio
async def test_journaled_retry_does_not_inflate_reversible_step_count(
    isolated_store_env: dict[str, Any],
) -> None:
    """Criterion 6: Retrying a failed move leaves failed + verified rows in `moves` while `step_count` and HistoryModal show 1 reversible step."""
    ws = isolated_store_env["workspace"]
    store = isolated_store_env["store"]
    settings = isolated_store_env["settings"]

    src_file = ws / "retry_me.txt"
    dst_file = ws / "Docs" / "retry_me.txt"
    src_file.write_bytes(b"retry payload")

    with acquire_services(store) as services:
        history = services.history
        sid = history.start_session(str(ws))
        seq1 = history.moves.record_intent(
            sid,
            str(src_file),
            str(dst_file),
            src_sha256=_sha256(b"retry payload"),
            size=len(b"retry payload"),
        )
        history.moves.mark_failed(sid, seq1, "Transient lock")
        history._transition_session_status(sid, "failed")

    # Retry using AppSession + execute_journaled_retry
    app_sess = AppSession(settings, str(ws), session_id=sid)
    try:
        retry_res = execute_journaled_retry(
            str(ws),
            [
                {
                    "filename": "retry_me.txt",
                    "source_path": str(src_file),
                    "destination_path": str(dst_file),
                    "relative_source": "retry_me.txt",
                    "relative_destination": "Docs/retry_me.txt",
                }
            ],
            db=app_sess.db,
            history_manager=app_sess.history_manager,
            runtime_settings=settings,
            session_id=sid,
        )
        app_sess.history_manager.complete_session(sid)
    finally:
        app_sess.close()

    assert retry_res["retried_count"] == 1
    assert dst_file.read_bytes() == b"retry payload"

    # Verify DB still preserves both terminal rows (1 failed + 1 verified = 2 rows in `moves`)
    conn = get_db_connection(str(store.path))
    rows = conn.execute(
        "SELECT state FROM moves WHERE session_id = ? ORDER BY seq", (sid,)
    ).fetchall()
    assert [r[0] for r in rows] == ["failed", "verified"]

    # Session summary & HistoryModal must count ONLY reversible moves (1, NOT 2!)
    sessions = list_sessions(store)
    sess_entry = next(s for s in sessions if s["session_id"] == sid)
    assert sess_entry["step_count"] == 1
    assert sess_entry["file_count"] == 1

    app = AutoSorterTUI(settings=settings, base_dir=str(ws))
    async with app.run_test(size=(100, 30)) as pilot:
        hist = HistoryModal(sessions=sessions, base_dir=str(ws))
        app.push_screen(hist)
        await pilot.pause()

        hist.query_one("#select-history-session", Select).value = sid
        await pilot.pause()
        lbl_details = hist.query_one("#lbl-session-details", Label)
        assert "Reversible Steps: 1" in str(lbl_details.render())


def test_crash_interrupted_intent_session_is_undoable_via_cli_and_safe_on_reconcile(
    isolated_store_env: dict[str, Any],
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Crash-interrupted sessions with only 'intent' rows remain undoable via 'undo --latest' and safe across subsequent startup reconciliation."""
    from app.core.session_catalog import can_undo_session

    ws = isolated_store_env["workspace"]
    store = isolated_store_env["store"]
    settings = isolated_store_env["settings"]

    moved_src = ws / "moved_before_crash.txt"
    moved_dst = ws / "Docs" / "moved_before_crash.txt"
    unmoved_src = ws / "unmoved_before_crash.txt"
    preexisting_dst = ws / "Docs" / "unmoved_before_crash.txt"

    moved_dst.parent.mkdir(parents=True, exist_ok=True)
    moved_dst.write_bytes(b"moved payload")
    unmoved_src.write_bytes(b"identical payload")
    preexisting_dst.write_bytes(b"identical payload")

    with acquire_services(store) as services:
        history = services.history
        sid = history.start_session(str(ws))
        history.moves.record_intent(
            sid,
            str(moved_src),
            str(moved_dst),
            src_sha256=_sha256(b"moved payload"),
            size=len(b"moved payload"),
        )
        history.moves.record_intent(
            sid,
            str(unmoved_src),
            str(preexisting_dst),
            src_sha256=_sha256(b"identical payload"),
            size=len(b"identical payload"),
        )

    sessions = list_sessions(store)
    sess_entry = next(s for s in sessions if s["session_id"] == sid)
    assert sess_entry["status"] == "active"
    assert sess_entry["step_count"] == 2
    assert sess_entry["file_count"] == 2
    assert can_undo_session(sess_entry, store=store) is True

    args = argparse.Namespace(
        session_id=None,
        latest=True,
        list_sessions=False,
        list_moves=False,
        step_ids=None,
        files=None,
        dry_run=False,
        force=False,
        json=True,
        quiet=False,
    )
    with pytest.raises(SystemExit) as exc:
        execute_undo_command(args, settings=settings)
    assert exc.value.code == 0

    payload = json.loads(capsys.readouterr().out)
    assert payload["session_id"] == sid
    assert payload["session_status"] == "rolled_back"
    assert payload["restored_count"] == 1
    assert moved_src.read_bytes() == b"moved payload"
    assert not moved_dst.exists()
    assert unmoved_src.read_bytes() == b"identical payload"
    assert preexisting_dst.read_bytes() == b"identical payload"

    # Subsequent startup reconciliation must not disturb pre-existing files from an already rolled-back session
    with acquire_services(store) as services:
        reconciled = services.history.moves.reconcile_incomplete_transactions(
            db=services.db
        )
    assert reconciled == 0
    assert preexisting_dst.read_bytes() == b"identical payload"
