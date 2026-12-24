"""Tests for guided failure taxonomy, dead-letter ledger, CLI/audit reporting, and rollback error handoff."""

from __future__ import annotations

import argparse
import asyncio
import errno
import json
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from textual.widgets import Button, DataTable, Label, Static

from app.cli.ledger_cli import handle_ledger_command
from app.config import AppSettings
from app.core.audit_reporter import build_persisted_failed_audit_report
from app.core.db_conn import clear_connection_cache, get_db_connection
from app.core.migrations import migrate, schema_version
from app.core.move_retry import execute_journaled_retry
from app.core.moves import (
    STATUS_ABORTED,
    STATUS_FAILED_CONFLICT,
    STATUS_FAILED_MISSING,
    MoveLedger,
    decode_move_failure,
    filter_unresolved_failed_entries,
    format_move_failure,
    get_unresolved_failed_entries,
)
from app.core.pipeline import RollbackOutcome, SortResult
from app.core.recovery_errors import (
    ABORTED,
    BOUNDARY_VIOLATION,
    DESTINATION_CONFLICT,
    HASH_MISMATCH,
    LOCKED_FILE,
    MISSING_SOURCE,
    PERMISSION_DENIED,
    UNKNOWN,
    classify_move_error,
    classify_recovery_error,
    classify_rollback_error,
)
from app.core.store import STORE_MIGRATIONS
from app.ui.modals.reports import AuditReportModal
from app.ui.modals.session import HistoryModal, RollbackConfirmModal, RollbackErrorModal
from app.ui.tui import AutoSorterTUI
from tests.conftest import settle_tui

# ---------------------------------------------------------------------------
# 1. Shared failure classifier (app/core/recovery_errors.py)
# ---------------------------------------------------------------------------


def test_failure_classifier_covers_all_categories_and_legacy_fallback():
    """Classifier maps locked, permission, missing, conflict, hash, boundary, aborted, and legacy text."""
    # Locked file (errno & text)
    locked_exc = OSError(errno.EBUSY, "Device or resource busy")
    c_locked = classify_move_error(locked_exc)
    assert c_locked.code == LOCKED_FILE
    assert c_locked.retryable is True
    assert c_locked.remediation_steps

    # Windows sharing violation on PermissionError
    win_locked = PermissionError(
        "The process cannot access the file because it is being used by another process"
    )
    assert classify_move_error(win_locked).code == LOCKED_FILE

    # Permission denied
    perm_exc = PermissionError(errno.EACCES, "Permission denied")
    c_perm = classify_move_error(perm_exc)
    assert c_perm.code == PERMISSION_DENIED
    assert c_perm.retryable is True
    assert c_perm.remediation

    # Missing source (exception + legacy structured prefix)
    c_missing = classify_move_error(FileNotFoundError("No such file or directory"))
    assert c_missing.code == MISSING_SOURCE
    assert c_missing.retryable is False
    assert (
        classify_move_error(format_move_failure(STATUS_FAILED_MISSING)).code
        == MISSING_SOURCE
    )

    # Destination conflict (exception + legacy structured prefix)
    c_conflict = classify_move_error(FileExistsError("Destination already exists"))
    assert c_conflict.code == DESTINATION_CONFLICT
    assert c_conflict.retryable is False
    assert (
        classify_move_error(format_move_failure(STATUS_FAILED_CONFLICT)).code
        == DESTINATION_CONFLICT
    )

    # Hash mismatch
    c_hash = classify_move_error("Pre-sort and post-sort SHA-256 hash mismatch")
    assert c_hash.code == HASH_MISMATCH
    assert c_hash.retryable is False

    # Boundary violation
    c_bound = classify_move_error(
        ValueError(
            "Runtime boundary violation: Destination path attempts to escape target base directory"
        )
    )
    assert c_bound.code == BOUNDARY_VIOLATION
    assert c_bound.retryable is False

    # Aborted
    c_aborted = classify_move_error(format_move_failure(STATUS_ABORTED))
    assert c_aborted.code == ABORTED
    assert c_aborted.retryable is True

    # Legacy plain-text fallback -> UNKNOWN, retryable
    c_unknown = classify_recovery_error("Some arbitrary legacy plain-text error")
    assert c_unknown.code == UNKNOWN
    assert c_unknown.retryable is True
    assert c_unknown.remediation
    assert c_unknown.remediation_steps

    # Rollback-specific context guidance
    c_rb_missing = classify_rollback_error("Rollback incomplete", missing_count=2)
    assert c_rb_missing.code == MISSING_SOURCE
    assert "Retry Skipping Missing" in c_rb_missing.remediation


def test_format_and_decode_move_failure_round_trip():
    """Structured recovery codes round-trip through format_move_failure and decode_move_failure."""
    encoded = format_move_failure(LOCKED_FILE, "File is in use")
    assert encoded == "LOCKED_FILE: File is in use"
    code, reason = decode_move_failure(encoded)
    assert code == LOCKED_FILE
    assert reason == "File is in use"

    # Legacy plain-text remains decoded as FAILED
    legacy_code, legacy_reason = decode_move_failure("plain text error")
    assert legacy_code == "FAILED"
    assert legacy_reason == "plain text error"


# ---------------------------------------------------------------------------
# 2. Migration 12 & dead-letter ledger behavior
# ---------------------------------------------------------------------------


def test_migration_12_adds_retry_count_and_dead_lettered_at_in_place(tmp_path: Path):
    """Migration 12 upgrades an existing v11 store in place without rebuilding the moves table."""
    db_path = tmp_path / "sortify.db"
    clear_connection_cache()
    conn = get_db_connection(str(db_path))
    try:
        assert migrate(conn, STORE_MIGRATIONS[:11], label="v11") == 11
        cols_v11 = {row[1] for row in conn.execute("PRAGMA table_info(moves)")}
        assert "retry_count" not in cols_v11
        assert "dead_lettered_at" not in cols_v11

        # Insert a legacy plain-text failed row prior to Migration 12
        conn.execute(
            """
            INSERT INTO moves (session_id, seq, src, dst, state, error, created_at, updated_at)
            VALUES ('s1', 1, '/tmp/a.txt', '/tmp/dst/a.txt', 'failed', 'legacy plain error', 1.0, 1.0)
            """
        )
        conn.commit()

        # Upgrade to head (Migration 12)
        head_ver = migrate(conn, STORE_MIGRATIONS, label="head")
        assert head_ver == STORE_MIGRATIONS[-1].version
        assert head_ver >= 12
        assert schema_version(conn) == head_ver

        cols_v12 = {row[1] for row in conn.execute("PRAGMA table_info(moves)")}
        assert "retry_count" in cols_v12
        assert "dead_lettered_at" in cols_v12

        row = conn.execute(
            "SELECT error, retry_count, dead_lettered_at FROM moves WHERE session_id = 's1' AND seq = 1"
        ).fetchone()
        assert row == ("legacy plain error", 0, None)

        ledger = MoveLedger(db_path=str(db_path), auto_init=False)
        pending = ledger.get_pending_entries(session_id="s1", failed_only=True)
        assert len(pending) == 1
        assert pending[0]["failure_code"] == UNKNOWN
        assert pending[0]["retryable"] is True
        assert pending[0]["retry_count"] == 0
        assert pending[0]["is_dead_letter"] is False
    finally:
        clear_connection_cache()


def test_execute_journaled_retry_classifies_increments_and_dead_letters(tmp_path: Path):
    """Retrying locked/permission errors increments retry_count until cap; terminal errors dead-letter immediately."""
    db_path = tmp_path / "ledger.db"
    clear_connection_cache()
    ledger = MoveLedger(db_path=str(db_path), auto_init=True)

    workspace = tmp_path / "ws"
    workspace.mkdir()
    locked_src = workspace / "locked.txt"
    locked_src.write_text("locked content", encoding="utf-8")
    locked_dst = workspace / "Docs" / "locked.txt"

    missing_src = workspace / "gone.txt"
    missing_dst = workspace / "Docs" / "gone.txt"

    sid = "sess-retry-dl"
    seq_locked = ledger.record_intent(sid, str(locked_src), str(locked_dst))
    ledger.mark_failed(sid, seq_locked, format_move_failure(LOCKED_FILE, "File locked"))

    seq_missing = ledger.record_intent(sid, str(missing_src), str(missing_dst))
    ledger.mark_failed(sid, seq_missing, format_move_failure(MISSING_SOURCE, "Missing"))

    history_stub = MagicMock()
    history_stub.moves = ledger

    try:
        # 1. Terminal MISSING_SOURCE dead-letters on first retry
        res_missing = execute_journaled_retry(
            str(workspace),
            [
                {
                    "entry_id": f"{sid}:{seq_missing}",
                    "session_id": sid,
                    "source_path": str(missing_src),
                    "destination_path": str(missing_dst),
                }
            ],
            history_manager=history_stub,
            session_id=sid,
            max_retries=2,
        )
        failed_m = res_missing["audit_report"]["failed_items"][0]
        assert failed_m["failure_code"] == MISSING_SOURCE
        assert failed_m["remediation"]
        assert failed_m["retry_count"] == 1
        assert failed_m["is_dead_letter"] is True

        # Default unresolved query now excludes missing.txt, includes locked.txt
        active = get_unresolved_failed_entries(ledger=ledger, session_id=sid)
        assert [Path(e["source_path"]).name for e in active] == ["locked.txt"]
        dl_only = get_unresolved_failed_entries(
            ledger=ledger, session_id=sid, dead_letter_only=True
        )
        assert [Path(e["source_path"]).name for e in dl_only] == ["gone.txt"]

        # 2. Retryable LOCKED_FILE increments retry_count and dead-letters at max_retries=2
        with patch(
            "app.core.resilient_file_ops.resilient_move",
            side_effect=OSError(errno.EBUSY, "Device or resource busy"),
        ):
            res1 = execute_journaled_retry(
                str(workspace),
                [
                    {
                        "entry_id": f"{sid}:{seq_locked}",
                        "session_id": sid,
                        "source_path": str(locked_src),
                        "destination_path": str(locked_dst),
                    }
                ],
                history_manager=history_stub,
                session_id=sid,
                max_retries=2,
            )
            f1 = res1["audit_report"]["failed_items"][0]
            assert f1["failure_code"] == LOCKED_FILE
            assert f1["retry_count"] == 1
            assert f1["is_dead_letter"] is False

            # Still eligible on retry #2
            active_after_1 = get_unresolved_failed_entries(
                ledger=ledger, session_id=sid
            )
            assert len(active_after_1) == 1
            assert active_after_1[0]["retry_count"] == 1

            res2 = execute_journaled_retry(
                str(workspace),
                [
                    {
                        "entry_id": active_after_1[0]["entry_id"],
                        "session_id": sid,
                        "source_path": str(locked_src),
                        "destination_path": str(locked_dst),
                        "retry_count": active_after_1[0]["retry_count"],
                    }
                ],
                history_manager=history_stub,
                session_id=sid,
                max_retries=2,
            )
            f2 = res2["audit_report"]["failed_items"][0]
            assert f2["failure_code"] == LOCKED_FILE
            assert f2["retry_count"] == 2
            assert f2["is_dead_letter"] is True

        # Now both entries are excluded by default and visible via dead_letter_only / include_dead_letter
        assert get_unresolved_failed_entries(ledger=ledger, session_id=sid) == []
        raw_failed = ledger.get_pending_entries(session_id=sid, failed_only=True)
        dl_filtered = filter_unresolved_failed_entries(
            ledger, raw_failed, dead_letter_only=True
        )
        assert len(dl_filtered) == 2

        # Resetting one entry re-enables it for default retry
        reset_cnt = ledger.reset_dead_letter_entries(
            entry_ids=[dl_filtered[0]["entry_id"]]
        )
        assert reset_cnt == 1
        active_after_reset = get_unresolved_failed_entries(
            ledger=ledger, session_id=sid
        )
        assert len(active_after_reset) == 1
        assert active_after_reset[0]["retry_count"] == 0
        assert active_after_reset[0]["is_dead_letter"] is False
    finally:
        clear_connection_cache()


# ---------------------------------------------------------------------------
# 3. CLI dead-letter listing/reset & AuditReportModal persisted report
# ---------------------------------------------------------------------------


def test_ledger_cli_dead_letter_listing_skipped_count_and_reset(
    tmp_path: Path, monkeypatch, capsys
):
    """CLI retry reports skipped dead-letter count, lists dead-letters, and resets them."""
    from app.core import services

    app_dir = tmp_path / "app_store"
    keys_dir = tmp_path / "keys_store"
    app_dir.mkdir()
    keys_dir.mkdir()
    monkeypatch.setenv("AUTOSORTER_APP_DIR", str(app_dir))
    monkeypatch.setenv("SORTIFY_KEYS_DIR", str(keys_dir))
    clear_connection_cache()

    workspace = tmp_path / "ws"
    workspace.mkdir()
    missing_src = workspace / "missing.txt"
    missing_dst = workspace / "Docs" / "missing.txt"

    try:
        with services.acquire_services() as lease:
            sid = lease.history.start_session(str(workspace))
            seq = lease.history.moves.record_intent(
                sid, str(missing_src), str(missing_dst)
            )
            lease.history.moves.mark_failed(sid, seq, "No such file")
            lease.history.moves.record_retry_failure(
                sid,
                seq,
                error="No such file",
                failure_code=MISSING_SOURCE,
                max_retries=3,
            )

        settings = AppSettings()

        # Dry-run skips dead-letter entry and reports skipped_dead_letter_count=1
        args_dry = argparse.Namespace(
            subcommand="ledger",
            ledger_command="retry",
            ledger_db=None,
            session_id=sid,
            latest=False,
            entry_id=None,
            dry_run=True,
            dead_letter=False,
            reset_dead_letter=False,
            json=True,
            quiet=False,
        )
        with pytest.raises(SystemExit) as exc_dry:
            handle_ledger_command(args_dry, settings)
        assert exc_dry.value.code == 0
        dry_payload = json.loads(capsys.readouterr().out)
        assert dry_payload["eligible_count"] == 0
        assert dry_payload["skipped_dead_letter_count"] == 1

        # --dead-letter lists the dead-lettered entry with classification and remediation
        args_list = argparse.Namespace(
            subcommand="ledger",
            ledger_command="retry",
            ledger_db=None,
            session_id=sid,
            latest=False,
            entry_id=None,
            dry_run=False,
            dead_letter=True,
            reset_dead_letter=False,
            json=True,
            quiet=False,
        )
        with pytest.raises(SystemExit) as exc_list:
            handle_ledger_command(args_list, settings)
        assert exc_list.value.code == 0
        list_payload = json.loads(capsys.readouterr().out)
        assert list_payload["dead_letter_count"] == 1
        assert list_payload["entries"][0]["failure_code"] == MISSING_SOURCE
        assert list_payload["entries"][0]["remediation"]

        # --reset-dead-letter resets the entry for fresh retry
        args_reset = argparse.Namespace(
            subcommand="ledger",
            ledger_command="retry",
            ledger_db=None,
            session_id=sid,
            latest=False,
            entry_id=[f"{sid}:{seq}"],
            dry_run=False,
            dead_letter=False,
            reset_dead_letter=True,
            yes=True,
            json=True,
            quiet=False,
        )
        with pytest.raises(SystemExit) as exc_reset:
            handle_ledger_command(args_reset, settings)
        assert exc_reset.value.code == 0
        reset_payload = json.loads(capsys.readouterr().out)
        assert reset_payload["reset_count"] == 1

        # Dry-run now sees 1 eligible entry and 0 skipped dead-letters
        with pytest.raises(SystemExit) as exc_dry2:
            handle_ledger_command(args_dry, settings)
        assert exc_dry2.value.code == 0
        dry_payload2 = json.loads(capsys.readouterr().out)
        assert dry_payload2["eligible_count"] == 1
        assert dry_payload2["skipped_dead_letter_count"] == 0
    finally:
        clear_connection_cache()


def test_persisted_failed_audit_report_and_modal_surface_dead_letter_and_remediation(
    tmp_path: Path,
):
    """build_persisted_failed_audit_report surfaces failure categories, retries, remediation, and dead-letter summary."""
    db_path = tmp_path / "audit_ledger.db"
    clear_connection_cache()
    ledger = MoveLedger(db_path=str(db_path), auto_init=True)
    ws = tmp_path / "ws"
    ws.mkdir()

    sid = "sess-audit"
    s1 = ledger.record_intent(sid, str(ws / "a.txt"), str(ws / "Docs" / "a.txt"))
    ledger.mark_failed(sid, s1, format_move_failure(LOCKED_FILE, "File is locked"))
    ledger.record_retry_failure(
        sid, s1, error="File is locked", failure_code=LOCKED_FILE, max_retries=3
    )

    s2 = ledger.record_intent(sid, str(ws / "b.txt"), str(ws / "Docs" / "b.txt"))
    ledger.mark_failed(sid, s2, format_move_failure(MISSING_SOURCE, "File missing"))
    ledger.record_retry_failure(
        sid, s2, error="File missing", failure_code=MISSING_SOURCE, max_retries=3
    )

    async def _run() -> None:
        report = build_persisted_failed_audit_report(
            base_dir=str(ws), ledger=ledger, session_id=sid
        )
        assert report is not None
        assert report["dead_letter_count"] == 1
        assert len(report["dead_letter_items"]) == 1
        assert report["dead_letter_items"][0]["failure_code"] == MISSING_SOURCE
        assert report["failure_category_counts"] == {"Locked File": 1}

        assert len(report["failed_items"]) == 1
        item = report["failed_items"][0]
        assert item["failure_code"] == LOCKED_FILE
        assert item["failure_category"] == "Locked File"
        assert item["retry_count"] == 1
        assert item["remediation"]

        app = AutoSorterTUI(base_dir=str(ws), settings=AppSettings())
        async with app.run_test(size=(110, 32)) as pilot:
            await settle_tui(app, pilot)
            modal = AuditReportModal(report_data=report)
            app.push_screen(modal)
            await settle_tui(app, pilot)

            banner = modal.query_one("#audit-dead-letter-banner", Static)
            assert "Dead-Lettered: 1" in str(banner.render())
            failed_table = modal.query_one("#failed-items-table", DataTable)
            assert failed_table.row_count == 1
            row = failed_table.get_row_at(0)
            assert row[1] == "Locked File"
            assert row[2] == "1"
            assert "Next:" in str(row[3])

    try:
        asyncio.run(_run())
    finally:
        clear_connection_cache()


# ---------------------------------------------------------------------------
# 4. RollbackOutcome classification & RollbackErrorModal guided handoff
# ---------------------------------------------------------------------------


def test_rollback_outcome_populates_failure_classification():
    """RollbackOutcome classifies failed SortResult and exceptions with remediation guidance."""
    result = SortResult(
        moved=["a.txt"],
        failed=[("b.txt", "Target file missing at sorted path")],
        summary={
            "restored": 1,
            "missing_count": 1,
            "error": "Missing target file during undo",
        },
        rollback_completed=False,
    )
    outcome = RollbackOutcome.from_sort_result(result)
    assert outcome.succeeded is False
    assert outcome.restored_count == 1
    assert outcome.missing_count == 1
    assert outcome.failure_code == MISSING_SOURCE
    assert outcome.failure_category == "Missing Target"
    assert outcome.remediation
    assert outcome.remediation_steps

    exc_outcome = RollbackOutcome.from_exception(
        PermissionError(errno.EACCES, "Permission denied")
    )
    assert exc_outcome.failure_code == PERMISSION_DENIED
    assert exc_outcome.remediation


def test_rollback_error_modal_displays_classification_and_scrubs_home_paths(
    tmp_path: Path,
):
    """RollbackErrorModal renders classified cause, counts, remediation, and scrubs home paths in diagnostics."""
    home_str = str(Path.home())
    outcome = RollbackOutcome(
        succeeded=False,
        rollback_completed=False,
        restored_count=2,
        failed_count=1,
        session_status="partially_rolled_back",
        disk_mutated=True,
        missing_count=1,
        trashed_remaining=0,
        error_message=f"Missing target: {home_str}/secret_folder/file.pdf",
        failure_code=MISSING_SOURCE,
        failure_category="Missing Target",
        remediation="Use Retry Skipping Missing to restore remaining files.",
        remediation_steps=("Choose Retry Skipping Missing.",),
        retryable=False,
    )
    settings = AppSettings()

    async def _run() -> None:
        app = AutoSorterTUI(base_dir=str(tmp_path), settings=settings)
        async with app.run_test(size=(100, 30)) as pilot:
            await settle_tui(app, pilot)
            modal = RollbackErrorModal(
                title="Undo Failed",
                error_message=outcome.format_failure_message(),
                settings=settings,
                session_id="sess-12345678",
                outcome=outcome,
            )
            app.push_screen(modal)
            await settle_tui(app, pilot)

            cause_lbl = modal.query_one("#lbl-error-category", Label)
            assert "Missing Target" in str(cause_lbl.render())
            assert MISSING_SOURCE in str(cause_lbl.render())

            counts_lbl = modal.query_one("#lbl-error-counts", Label)
            assert "Restored: 2" in str(counts_lbl.render())
            assert "Failed: 1" in str(counts_lbl.render())
            assert "Missing: 1" in str(counts_lbl.render())

            rem_box = modal.query_one("#lbl-error-remediation", Static)
            assert "Retry Skipping Missing" in str(rem_box.render())

            # Both recovery handoff buttons are enabled when session_id is present
            assert modal.query_one("#btn-retry-skip-missing", Button).disabled is False
            assert (
                modal.query_one("#btn-review-selective-undo", Button).disabled is False
            )

            # Scrubbed diagnostics payload must not leak raw home path
            payload = modal._build_scrubbed_diagnostics_payload(settings)
            assert home_str not in payload
            assert MISSING_SOURCE in payload

    asyncio.run(_run())


def test_tui_on_undo_failure_handoff_skip_missing_and_selective_undo(
    tmp_path: Path,
):
    """AutoSorterTUI._on_undo_failure hands off to skip-missing retry or RollbackConfirmModal(auto_select_clean_only=True)."""
    outcome = RollbackOutcome(
        succeeded=False,
        rollback_completed=False,
        restored_count=1,
        failed_count=1,
        session_status="partially_rolled_back",
        disk_mutated=False,
        missing_count=1,
        trashed_remaining=0,
        error_message="Missing target file",
        failure_code=MISSING_SOURCE,
        failure_category="Missing Target",
        remediation="Use Retry Skipping Missing.",
    )

    async def _run() -> None:
        app = AutoSorterTUI(base_dir=str(tmp_path), settings=AppSettings())
        async with app.run_test(size=(100, 30)) as pilot:
            await settle_tui(app, pilot)

            # 1. Choosing Retry Skipping Missing invokes run_undo_worker(ignore_missing=True)
            with patch.object(app, "run_undo_worker") as mock_undo:
                app._on_undo_failure("sess-tui-1", outcome)
                await settle_tui(app, pilot)
                assert isinstance(app.screen, RollbackErrorModal)
                await pilot.click("#btn-retry-skip-missing")
                await settle_tui(app, pilot)
                mock_undo.assert_called_once_with(
                    "sess-tui-1", ignore_missing=True, allow_missing=True
                )

            # 2. Choosing Review Selective Undo opens RollbackConfirmModal(auto_select_clean_only=True)
            with patch("app.core.session_catalog.list_sessions", return_value=[]):
                app._on_undo_failure("sess-tui-2", outcome)
                await settle_tui(app, pilot)
                assert isinstance(app.screen, RollbackErrorModal)
                await pilot.click("#btn-review-selective-undo")
                await settle_tui(app, pilot)
                assert isinstance(app.screen, RollbackConfirmModal)
                assert app.screen.auto_select_clean_only is True

    asyncio.run(_run())


def test_history_modal_on_rollback_failure_handoff_skip_missing_and_selective_undo(
    tmp_path: Path,
):
    """HistoryModal._on_rollback_failure hands off to skip-missing retry or RollbackConfirmModal(auto_select_clean_only=True)."""
    sessions = [
        {
            "session_id": "sess-hist-1",
            "base_dir": str(tmp_path),
            "status": "partially_rolled_back",
            "step_count": 2,
            "trashed_count": 0,
            "timestamp": 1700000000.0,
        }
    ]
    outcome = RollbackOutcome(
        succeeded=False,
        rollback_completed=False,
        restored_count=1,
        failed_count=1,
        session_status="partially_rolled_back",
        disk_mutated=True,
        missing_count=1,
        trashed_remaining=0,
        error_message="Missing target file",
        failure_code=MISSING_SOURCE,
        failure_category="Missing Target",
        remediation="Use Retry Skipping Missing.",
    )

    async def _run() -> None:
        app = AutoSorterTUI(base_dir=str(tmp_path), settings=AppSettings())
        async with app.run_test(size=(110, 34)) as pilot:
            await settle_tui(app, pilot)
            hist_modal = HistoryModal(sessions=sessions)
            app.push_screen(hist_modal)
            await settle_tui(app, pilot)

            # 1. Choosing Retry Skipping Missing invokes hist_modal.run_rollback_worker(ignore_missing=True)
            with patch.object(hist_modal, "run_rollback_worker") as mock_rb:
                hist_modal._on_rollback_failure("sess-hist-1", outcome)
                await settle_tui(app, pilot)
                assert isinstance(app.screen, RollbackErrorModal)
                await pilot.click("#btn-retry-skip-missing")
                await settle_tui(app, pilot)
                mock_rb.assert_called_once_with(
                    "sess-hist-1", ignore_missing=True, allow_missing=True
                )

            # 2. Choosing Review Selective Undo opens RollbackConfirmModal(auto_select_clean_only=True)
            hist_modal._on_rollback_failure("sess-hist-1", outcome)
            await settle_tui(app, pilot)
            assert isinstance(app.screen, RollbackErrorModal)
            await pilot.click("#btn-review-selective-undo")
            await settle_tui(app, pilot)
            assert isinstance(app.screen, RollbackConfirmModal)
            assert app.screen.auto_select_clean_only is True

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 5. Scoped CLI dead-letter reset (--latest, --dry-run) & TUI Dead-Letter tab
# ---------------------------------------------------------------------------


def test_cli_reset_dead_letter_dry_run_is_read_only_and_scoped_to_session(
    tmp_path: Path, monkeypatch, capsys
):
    """--reset-dead-letter --dry-run performs zero DB writes and emits would_reset_count and entries in JSON and text modes."""
    from app.core import services

    app_dir = tmp_path / "app_dir_dl_dry"
    app_dir.mkdir()
    monkeypatch.setenv("AUTOSORTER_APP_DIR", str(app_dir))
    clear_connection_cache()

    ws = tmp_path / "ws_dry"
    ws.mkdir()
    src = ws / "missing_dry.txt"
    dst = ws / "Docs" / "missing_dry.txt"

    try:
        with services.acquire_services() as lease:
            sid = lease.history.start_session(str(ws))
            seq = lease.history.moves.record_intent(sid, str(src), str(dst))
            lease.history.moves.record_retry_failure(
                sid,
                seq,
                error="Source file missing",
                failure_code=MISSING_SOURCE,
                max_retries=3,
            )

        settings = AppSettings()

        def _forbid_acquire(*_args, **_kwargs):
            raise AssertionError("acquire_services must not be called during --dry-run")

        monkeypatch.setattr(services, "acquire_services", _forbid_acquire)

        # JSON mode
        args_json = argparse.Namespace(
            subcommand="ledger",
            ledger_command="retry",
            ledger_db=None,
            session_id=sid,
            latest=False,
            entry_id=None,
            dry_run=True,
            dead_letter=False,
            reset_dead_letter=True,
            yes=False,
            json=True,
            quiet=False,
        )
        with pytest.raises(SystemExit) as exc_json:
            handle_ledger_command(args_json, settings)
        assert exc_json.value.code == 0
        payload = json.loads(capsys.readouterr().out)
        assert payload["status"] == "success"
        assert payload["dry_run"] is True
        assert payload["would_reset_count"] == 1
        assert payload["reset_count"] == 1
        assert payload["matching_count"] == 1
        assert payload["session_id"] == sid
        assert len(payload["entries"]) == 1
        assert payload["entries"][0]["entry_id"] == f"{sid}:{seq}"

        # Text mode
        args_text = argparse.Namespace(**{**vars(args_json), "json": False})
        with pytest.raises(SystemExit) as exc_text:
            handle_ledger_command(args_text, settings)
        assert exc_text.value.code == 0
        err_out = capsys.readouterr().err
        assert "Dry run: 1 dead-lettered ledger entry(ies) would be reset" in err_out
        assert f"{sid}:{seq}" in err_out

        # Verify SQLite row was NOT mutated
        from app.core.store import STORE_FILENAME

        ro_ledger = MoveLedger(db_path=str(app_dir / STORE_FILENAME), auto_init=False)
        moves = ro_ledger.list_moves(sid)
        assert len(moves) == 1
        assert moves[0].retry_count == 1
        assert moves[0].dead_lettered_at is not None
    finally:
        clear_connection_cache()


def test_cli_reset_dead_letter_latest_scopes_strictly_to_newest_session(
    tmp_path: Path, monkeypatch, capsys
):
    """ledger retry --latest --reset-dead-letter resets only the newest dead-lettered session."""
    from app.core import services

    app_dir = tmp_path / "app_dir_dl_latest"
    app_dir.mkdir()
    monkeypatch.setenv("AUTOSORTER_APP_DIR", str(app_dir))
    clear_connection_cache()

    ws = tmp_path / "ws_latest"
    ws.mkdir()

    try:
        with services.acquire_services() as lease:
            old_sid = lease.history.start_session(str(ws))
            old_seq = lease.history.moves.record_intent(
                old_sid, str(ws / "old.txt"), str(ws / "Docs" / "old.txt")
            )
            lease.history.moves.record_retry_failure(
                old_sid,
                old_seq,
                error="Old missing",
                failure_code=MISSING_SOURCE,
                max_retries=3,
            )

            new_sid = lease.history.start_session(str(ws))
            new_seq = lease.history.moves.record_intent(
                new_sid, str(ws / "new.txt"), str(ws / "Docs" / "new.txt")
            )
            lease.history.moves.record_retry_failure(
                new_sid,
                new_seq,
                error="New missing",
                failure_code=MISSING_SOURCE,
                max_retries=3,
            )

            # Empty explicit entry_ids must never fall through to an unfiltered table reset
            assert lease.history.moves.reset_dead_letter_entries(entry_ids=[]) == 0
            assert (
                lease.history.moves.list_moves(old_sid)[0].dead_lettered_at is not None
            )
            assert (
                lease.history.moves.list_moves(new_sid)[0].dead_lettered_at is not None
            )

        settings = AppSettings()

        # 1. --latest --reset-dead-letter --dry-run previews only new_sid
        args_dry = argparse.Namespace(
            subcommand="ledger",
            ledger_command="retry",
            ledger_db=None,
            session_id=None,
            latest=True,
            entry_id=None,
            dry_run=True,
            dead_letter=False,
            reset_dead_letter=True,
            yes=False,
            json=True,
            quiet=False,
        )
        with pytest.raises(SystemExit) as exc_dry:
            handle_ledger_command(args_dry, settings)
        assert exc_dry.value.code == 0
        dry_payload = json.loads(capsys.readouterr().out)
        assert dry_payload["dry_run"] is True
        assert dry_payload["would_reset_count"] == 1
        assert dry_payload["session_id"] == new_sid
        assert [e["entry_id"] for e in dry_payload["entries"]] == [
            f"{new_sid}:{new_seq}"
        ]

        # 2. --latest --reset-dead-letter --yes resets ONLY new_sid
        args_reset = argparse.Namespace(
            **{**vars(args_dry), "dry_run": False, "yes": True}
        )
        with pytest.raises(SystemExit) as exc_reset:
            handle_ledger_command(args_reset, settings)
        assert exc_reset.value.code == 0
        reset_payload = json.loads(capsys.readouterr().out)
        assert reset_payload["reset_count"] == 1
        assert reset_payload["session_id"] == new_sid

        with services.acquire_services() as lease:
            old_move = lease.history.moves.list_moves(old_sid)[0]
            new_move = lease.history.moves.list_moves(new_sid)[0]
            assert old_move.dead_lettered_at is not None
            assert old_move.retry_count == 1
            assert new_move.dead_lettered_at is None
            assert new_move.retry_count == 0
    finally:
        clear_connection_cache()


def test_app_session_reset_dead_letter_entries_delegates_to_ledger(
    tmp_path: Path, monkeypatch
):
    """AppSession.reset_dead_letter_entries delegates to MoveLedger.reset_dead_letter_entries."""
    from app.core.session import AppSession

    app_dir = tmp_path / "app_dir_sess_dl"
    app_dir.mkdir()
    monkeypatch.setenv("AUTOSORTER_APP_DIR", str(app_dir))
    clear_connection_cache()

    ws = tmp_path / "ws_sess"
    ws.mkdir()
    session = AppSession(AppSettings(), base_dir=str(ws))
    try:
        sid = session.history_manager.start_session(str(ws))
        seq = session.history_manager.moves.record_intent(
            sid, str(ws / "a.txt"), str(ws / "Docs" / "a.txt")
        )
        session.history_manager.moves.record_retry_failure(
            sid, seq, error="Missing", failure_code=MISSING_SOURCE, max_retries=3
        )
        assert (
            session.history_manager.moves.list_moves(sid)[0].dead_lettered_at
            is not None
        )

        reset_cnt = session.reset_dead_letter_entries(
            session_id=sid, entry_ids=[f"{sid}:{seq}"]
        )
        assert reset_cnt == 1
        move = session.history_manager.moves.list_moves(sid)[0]
        assert move.dead_lettered_at is None
        assert move.retry_count == 0
    finally:
        session.close()
        clear_connection_cache()


def test_audit_report_modal_dead_letter_tab_auto_select_and_reset_actions(
    tmp_path: Path, monkeypatch
):
    """AuditReportModal auto-selects Dead-Letter Queue tab when only dead-letters exist and resets them into Failed Items."""
    from textual.widgets import TabbedContent

    from app.core.session import AppSession

    app_dir = tmp_path / "app_dir_tui_dl"
    app_dir.mkdir()
    monkeypatch.setenv("AUTOSORTER_APP_DIR", str(app_dir))
    clear_connection_cache()

    ws = tmp_path / "ws_tui_dl"
    ws.mkdir()
    session = AppSession(AppSettings(), base_dir=str(ws))

    sid = session.history_manager.start_session(str(ws))
    s1 = session.history_manager.moves.record_intent(
        sid, str(ws / "dead_a.txt"), str(ws / "Docs" / "dead_a.txt")
    )
    session.history_manager.moves.record_retry_failure(
        sid, s1, error="Missing A", failure_code=MISSING_SOURCE, max_retries=3
    )
    s2 = session.history_manager.moves.record_intent(
        sid, str(ws / "dead_b.txt"), str(ws / "Docs" / "dead_b.txt")
    )
    session.history_manager.moves.record_retry_failure(
        sid, s2, error="Missing B", failure_code=MISSING_SOURCE, max_retries=3
    )

    async def _run() -> None:
        report = build_persisted_failed_audit_report(
            base_dir=str(ws),
            ledger=session.history_manager.moves,
            session_id=sid,
        )
        assert report is not None
        assert report["records"] == []
        assert report["failed_items"] == []
        assert report["total_files"] == 0
        assert report["dead_letter_count"] == 2
        assert len(report["dead_letter_items"]) == 2

        app = AutoSorterTUI(base_dir=str(ws), settings=AppSettings())
        async with app.run_test(size=(110, 32)) as pilot:
            await settle_tui(app, pilot)
            modal = AuditReportModal(report_data=report, session=session)
            app.push_screen(modal)
            await settle_tui(app, pilot)

            # Auto-selects Dead-Letter Queue tab when only dead-lettered entries exist
            tabs = modal.query_one("#audit-tabs", TabbedContent)
            assert tabs.active == "tab-dead-letter-queue"

            banner = modal.query_one("#audit-dead-letter-banner", Static)
            banner_text = str(banner.render())
            assert "Dead-Lettered: 2" in banner_text
            assert "Dead-Letter Queue" in banner_text

            dl_table = modal.query_one("#dead-letter-table", DataTable)
            failed_table = modal.query_one("#failed-items-table", DataTable)
            assert dl_table.row_count == 2
            assert failed_table.row_count == 0

            # Retry All remains strictly scoped to retry-eligible failed_items
            with patch.object(session, "retry_failed_moves") as mock_retry:
                modal.action_retry_all()
                await settle_tui(app, pilot)
                mock_retry.assert_not_called()

            # Reset Selected moves only the highlighted dead-letter entry into Failed Items
            dl_table.move_cursor(row=0)
            await settle_tui(app, pilot)
            modal.action_reset_dead_letter_selected()
            await settle_tui(app, pilot)

            assert dl_table.row_count == 1
            assert failed_table.row_count == 1
            moves_after_sel = {
                m.seq: m for m in session.history_manager.moves.list_moves(sid)
            }
            assert moves_after_sel[s1].dead_lettered_at is None
            assert moves_after_sel[s1].retry_count == 0
            assert moves_after_sel[s2].dead_lettered_at is not None

            # Reset All Dead-Letter moves remaining entry into Failed Items and switches tab
            modal.action_reset_dead_letter_all()
            await settle_tui(app, pilot)

            assert dl_table.row_count == 0
            assert failed_table.row_count == 2
            assert banner.has_class("hidden")
            assert tabs.active == "tab-failed-queue"
            moves_after_all = {
                m.seq: m for m in session.history_manager.moves.list_moves(sid)
            }
            assert moves_after_all[s2].dead_lettered_at is None
            assert moves_after_all[s2].retry_count == 0

    try:
        asyncio.run(_run())
    finally:
        session.close()
        clear_connection_cache()
