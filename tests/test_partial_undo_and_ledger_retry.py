"""Integration and unit tests for unified partial undo state, CLI selective undo, and journaled ledger retry."""

from __future__ import annotations

import asyncio
import json
import os
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from pydantic import ValidationError
from textual.widgets import Button, DataTable
from textual.worker import WorkerCancelled

from smart_autosorter.config import AppSettings, Settings
from smart_autosorter.core.db_conn import clear_connection_cache, get_db_connection
from smart_autosorter.core.moves import FAILED, VERIFIED
from smart_autosorter.core.pipeline import PipelineLifecycleState, SortPipeline
from smart_autosorter.core.session import AppSession
from smart_autosorter.core.session_catalog import (
    UNFINISHED_STATUSES,
    find_abandoned_sessions,
    get_session_moves,
    has_remaining_undo_moves,
    list_sessions,
)
from smart_autosorter.main import build_parser, handle_undo_command
from smart_autosorter.ui.modals.reports import AuditReportModal
from smart_autosorter.ui.modals.session import (
    RollbackConfirmModal,
    SessionRecoveryModal,
)
from smart_autosorter.ui.tui import AutoSorterTUI


@pytest.fixture
def isolated_app_store(
    isolated_app_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[Path]:
    """Isolate AUTOSORTER_APP_DIR and SORTIFY_KEYS_DIR per test."""
    keys_dir = tmp_path / "keys_store"
    keys_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("SORTIFY_KEYS_DIR", str(keys_dir))
    clear_connection_cache()
    yield tmp_path
    from smart_autosorter.core import services

    for graph in list(services._services.values()):
        graph.worker.stop(stop_embeddings=False)
    services._services.clear()
    clear_connection_cache()


async def _drain_workers(app: AutoSorterTUI, pilot: Any) -> None:
    """Wait for all active Textual workers to settle, ignoring exclusive-group cancellations."""
    for _ in range(6):
        await pilot.pause()
        try:
            await app.workers.wait_for_complete()
        except WorkerCancelled:
            continue
        await pilot.pause()
        if not any(w.is_running for w in app.workers):
            break


def _make_two_file_plan(base_dir: Path) -> tuple[Path, Path, dict]:
    """Create two files under base_dir and return (file_a, file_b, executable_plan)."""
    file_a = base_dir / "invoice_a.txt"
    file_b = base_dir / "notes_b.txt"
    file_a.write_text("Alpha invoice payload 2026", encoding="utf-8")
    file_b.write_text("Beta meeting notes payload 2026", encoding="utf-8")

    plan = {
        "Finance": {
            "invoice_a.txt": {
                "__type__": "file",
                "source_path": str(file_a),
                "relative_source": "invoice_a.txt",
            }
        },
        "Notes": {
            "notes_b.txt": {
                "__type__": "file",
                "source_path": str(file_b),
                "relative_source": "notes_b.txt",
            }
        },
    }
    return file_a, file_b, plan


def test_move_error_policy_setting_normalization_and_bounds():
    """Verify MOVE_ERROR_POLICY normalizes case-insensitive strings and rejects invalid values."""
    default_cfg = Settings(_env_file=None)
    assert default_cfg.MOVE_ERROR_POLICY == "rollback"

    upper_cfg = Settings.model_validate({"MOVE_ERROR_POLICY": "  PARTIAL_COMMIT  "})
    assert upper_cfg.MOVE_ERROR_POLICY == "partial_commit"

    with pytest.raises(ValidationError):
        Settings.model_validate({"MOVE_ERROR_POLICY": "ignore_errors"})


def test_selective_undo_settled_on_restart_and_final_move_rolls_back(
    isolated_app_store: Path,
):
    """Criteria 1 & 3: Selective undo leaves zero abandoned sessions on restart and transitions to rolled_back when zero active moves remain."""
    assert "partially_rolled_back" not in UNFINISHED_STATUSES

    workspace = isolated_app_store / "workspace"
    workspace.mkdir()
    file_a, file_b, plan = _make_two_file_plan(workspace)

    settings = AppSettings()
    session = AppSession(settings, str(workspace))
    try:
        pipeline = SortPipeline(session)
        pipeline.transition_to(PipelineLifecycleState.PLANNED)
        exec_res = pipeline.execute(plan)
        assert exec_res.ok
        session_id = exec_res.session_id
        assert session_id

        dst_a = workspace / "Finance" / "invoice_a.txt"
        dst_b = workspace / "Notes" / "notes_b.txt"
        assert dst_a.exists() and dst_b.exists()

        moves = get_session_moves(session_id)
        assert len(moves) == 2
        step_a = next(
            m["step_id"]
            for m in moves
            if os.path.basename(m["source_path"]) == "invoice_a.txt"
        )
        step_b = next(
            m["step_id"]
            for m in moves
            if os.path.basename(m["source_path"]) == "notes_b.txt"
        )

        # Selectively undo only invoice_a.txt
        undo_one = pipeline.undo(session_id, selected_step_ids=[step_a])
        assert undo_one.ok
        assert file_a.exists()
        assert not dst_a.exists()
        assert dst_b.exists()
    finally:
        session.close()

    # Simulate restart: zero abandoned sessions when no .branches files are trapped
    assert find_abandoned_sessions() == []

    sessions_after_first = list_sessions()
    sess_entry = next(s for s in sessions_after_first if s["session_id"] == session_id)
    assert sess_entry["status"] == "partially_rolled_back"
    assert has_remaining_undo_moves(sess_entry) is True

    # Remaining moves only include step_b
    remaining = get_session_moves(session_id)
    assert [m["step_id"] for m in remaining] == [step_b]

    # Revert the final remaining move via full undo (selected_step_ids=None, matching Ctrl+Z)
    undo_rest = SortPipeline(None, settings=settings).undo(session_id)
    assert undo_rest.ok
    assert file_b.exists()
    assert not (workspace / "Notes" / "notes_b.txt").exists()

    sessions_after_second = list_sessions()
    sess_final = next(s for s in sessions_after_second if s["session_id"] == session_id)
    assert sess_final["status"] == "rolled_back"
    assert has_remaining_undo_moves(sess_final) is False

    conn = get_db_connection(sess_final["history_db_path"])
    with conn:
        rem_cnt = conn.execute(
            "SELECT COUNT(*) FROM moves WHERE session_id = ? AND state IN ('done', 'verified')",
            (session_id,),
        ).fetchone()[0]
    assert rem_cnt == 0


@pytest.mark.real_abandoned_sessions
def test_tui_ctrl_z_after_selective_undo_opens_rollback_modal_without_crash_prompt(
    isolated_app_store: Path,
):
    """Criteria 1, 2 & 3: Restarting TUI after selective undo shows no SessionRecoveryModal, and Ctrl+Z opens RollbackConfirmModal for remaining moves."""
    workspace = isolated_app_store / "tui_workspace"
    workspace.mkdir()
    file_a, file_b, plan = _make_two_file_plan(workspace)

    settings = AppSettings()
    settings._settings_model.AI_CONSENT_GRANTED = True

    session = AppSession(settings, str(workspace))
    try:
        pipeline = SortPipeline(session)
        pipeline.transition_to(PipelineLifecycleState.PLANNED)
        res = pipeline.execute(plan)
        session_id = res.session_id
        assert session_id
        moves = get_session_moves(session_id)
        step_a = next(
            m["step_id"]
            for m in moves
            if os.path.basename(m["source_path"]) == "invoice_a.txt"
        )
        pipeline.undo(session_id, selected_step_ids=[step_a])
    finally:
        session.close()

    async def _run_tui_check():
        app = AutoSorterTUI(base_dir=str(workspace), settings=settings)
        async with app.run_test() as pilot:
            await pilot.pause()
            # Must NOT open SessionRecoveryModal on startup after selective undo
            assert not any(
                isinstance(scr, SessionRecoveryModal) for scr in app.screen_stack
            )

            # Wait for initial startup scan worker if active
            await app.workers.wait_for_complete()
            await pilot.pause()

            # Trigger Ctrl+Z (action_undo_last_sort)
            app.action_undo_last_sort()
            await _drain_workers(app, pilot)

            assert isinstance(app.screen, RollbackConfirmModal)
            modal: RollbackConfirmModal = app.screen
            for _ in range(40):
                if not modal._preflight_loading:
                    break
                await pilot.pause(0.05)
            assert modal.session_info["session_id"] == session_id
            assert len(modal.all_items) == 1
            assert os.path.basename(modal.all_items[0]["source_path"]) == "notes_b.txt"

            # Confirm rollback of remaining move (note _on_undo_success triggers _start_scan)
            modal.action_confirm()
            await _drain_workers(app, pilot)

            assert file_a.exists()
            assert file_b.exists()
            sess_final = next(
                s for s in list_sessions() if s["session_id"] == session_id
            )
            assert sess_final["status"] == "rolled_back"

    asyncio.run(_run_tui_check())


def test_cli_undo_list_moves_dry_run_step_id_and_file_text_and_json(
    isolated_app_store: Path, capsys: pytest.CaptureFixture[str]
):
    """Criterion 4: CLI undo supports --list-moves, --dry-run, --step-id, and --file in both text and --json modes."""
    workspace = isolated_app_store / "cli_workspace"
    workspace.mkdir()
    file_a, file_b, plan = _make_two_file_plan(workspace)

    settings = AppSettings()
    session = AppSession(settings, str(workspace))
    try:
        pipeline = SortPipeline(session)
        pipeline.transition_to(PipelineLifecycleState.PLANNED)
        res = pipeline.execute(plan)
        session_id = res.session_id
        assert session_id
    finally:
        session.close()

    parser = build_parser()

    def _invoke(cli_args: list[str]) -> tuple[int, str, str]:
        parsed = parser.parse_args(cli_args)
        with pytest.raises(SystemExit) as exc_info:
            handle_undo_command(parsed, AppSettings())
        captured = capsys.readouterr()
        code = int(exc_info.value.code or 0)
        return code, captured.out, captured.err

    # 1. --list-moves in JSON and text modes
    code, out, _ = _invoke(["undo", "--list-moves", "--json"])
    assert code == 0
    listed_json = json.loads(out)
    assert listed_json["status"] == "success"
    assert listed_json["session_id"] == session_id
    assert listed_json["count"] == 2
    step_map = {
        os.path.basename(m["source_path"]): m["step_id"] for m in listed_json["moves"]
    }
    assert set(step_map.keys()) == {"invoice_a.txt", "notes_b.txt"}

    code, out_txt, err_txt = _invoke(["undo", "--list-moves"])
    assert code == 0
    assert "invoice_a.txt" in out_txt
    assert "notes_b.txt" in out_txt
    assert session_id in err_txt

    # 2. --dry-run detects collision without modifying files on disk
    file_a.write_text("New conflicting file at original source!", encoding="utf-8")
    code, out, _ = _invoke(["undo", "--dry-run", "--file", "invoice_a.txt", "--json"])
    assert code == 0
    preview_json = json.loads(out)
    assert preview_json["status"] == "success"
    assert preview_json["dry_run"] is True
    assert preview_json["total_operations"] == 1
    assert preview_json["has_collisions"] is True
    assert preview_json["summary"]["collision"] == 1
    # Verify disk untouched by --dry-run
    assert (workspace / "Finance" / "invoice_a.txt").exists()
    file_a.unlink()

    code, out_txt, _ = _invoke(
        ["undo", "--dry-run", "--step-id", str(step_map["notes_b.txt"])]
    )
    assert code == 0
    assert "Clean: 1" in out_txt
    assert (workspace / "Notes" / "notes_b.txt").exists()

    # 3. Revert single file using --file in JSON mode
    code, out, _ = _invoke(
        ["undo", "--file", "Finance/invoice_a.txt", "--yes", "--json"]
    )
    assert code == 0
    undo_a_json = json.loads(out)
    assert undo_a_json["status"] == "success"
    assert undo_a_json["restored"] == 1
    assert file_a.exists()
    assert not (workspace / "Finance" / "invoice_a.txt").exists()
    assert (workspace / "Notes" / "notes_b.txt").exists()

    # Session is now partially_rolled_back; --latest must still target it!
    sess_mid = next(s for s in list_sessions() if s["session_id"] == session_id)
    assert sess_mid["status"] == "partially_rolled_back"

    # Unknown --file on an undoable session reports missing matching file
    miss_code, miss_out, _ = _invoke(
        ["undo", "--session-id", session_id, "--file", "nonexistent.pdf", "--json"]
    )
    assert miss_code == 1
    miss_payload = json.loads(miss_out)
    assert miss_payload["status"] == "error"
    assert "nonexistent.pdf" in miss_payload["message"]

    # 4. Revert remaining move using --step-id in text mode (defaults to --latest partially_rolled_back session)
    code, _, err_txt = _invoke(
        ["undo", "--step-id", str(step_map["notes_b.txt"]), "--yes"]
    )
    assert code == 0
    assert "Undo completed successfully" in err_txt
    assert file_b.exists()
    assert not (workspace / "Notes" / "notes_b.txt").exists()

    sess_done = next(s for s in list_sessions() if s["session_id"] == session_id)
    assert sess_done["status"] == "rolled_back"

    # 5. Selective --file or --step-id on a rolled_back session reports status before step/file matching
    for extra_args in (["--file", "nonexistent.pdf"], ["--step-id", "1"]):
        err_code, err_out, _ = _invoke(
            ["undo", "--session-id", session_id, *extra_args, "--json"]
        )
        assert err_code == 1
        err_payload = json.loads(err_out)
        assert err_payload["status"] == "error"
        assert err_payload["session_id"] == session_id
        assert "already been undone" in err_payload["message"]


def test_resolve_session_id_exact_prefix_ambiguous_and_not_found():
    """Shared session resolver returns distinct outcomes for exact, prefix, ambiguous, and not_found queries."""
    from smart_autosorter.core.session_catalog import resolve_session_id

    sessions = [
        {"session_id": "a1b2c3d4-1111-4000-8000-000000000001", "status": "completed"},
        {"session_id": "a1b2c3d4-2222-4000-8000-000000000002", "status": "completed"},
        {"session_id": "deadbeef-3333-4000-8000-000000000003", "status": "completed"},
    ]

    exact = resolve_session_id("deadbeef-3333-4000-8000-000000000003", sessions)
    assert exact.status == "exact"
    assert exact.session is sessions[2]

    ci_exact = resolve_session_id("DEADBEEF-3333-4000-8000-000000000003", sessions)
    assert ci_exact.status == "exact"
    assert ci_exact.session is sessions[2]

    prefix = resolve_session_id("DEADBEEF", sessions)
    assert prefix.status == "prefix"
    assert prefix.session is sessions[2]

    too_short = resolve_session_id("deadb", sessions)
    assert too_short.status == "not_found"
    assert too_short.session is None
    assert too_short.matches == ()

    ambiguous = resolve_session_id("a1b2c3d4", sessions)
    assert ambiguous.status == "ambiguous"
    assert ambiguous.session is None
    assert [m["session_id"] for m in ambiguous.matches] == [
        "a1b2c3d4-1111-4000-8000-000000000001",
        "a1b2c3d4-2222-4000-8000-000000000002",
    ]

    missing = resolve_session_id("ffffffff", sessions)
    assert missing.status == "not_found"
    assert missing.session is None

    empty = resolve_session_id("   ", sessions)
    assert empty.status == "not_found"


def test_cli_undo_session_resolver_unknown_prefix_ambiguous_export_and_abandoned(
    isolated_app_store: Path, capsys: pytest.CaptureFixture[str]
):
    """CLI undo rejects unknown/ambiguous IDs across --list-moves/--dry-run/--export, resolves unique 8-char prefixes, and checks abandoned status before selective matching."""
    from smart_autosorter.core.db_conn import get_db_connection
    from smart_autosorter.core.session_catalog import mark_session_abandoned
    from smart_autosorter.core.store import open_store

    workspace = isolated_app_store / "resolver_ws"
    workspace.mkdir()
    file_a, file_b, plan = _make_two_file_plan(workspace)

    settings = AppSettings()
    session = AppSession(settings, str(workspace))
    try:
        pipeline = SortPipeline(session)
        pipeline.transition_to(PipelineLifecycleState.PLANNED)
        res = pipeline.execute(plan)
        session_id = res.session_id
        assert session_id
    finally:
        session.close()

    parser = build_parser()

    def _invoke(cli_args: list[str]) -> tuple[int, str, str]:
        parsed = parser.parse_args(cli_args)
        with pytest.raises(SystemExit) as exc_info:
            handle_undo_command(parsed, AppSettings())
        captured = capsys.readouterr()
        code = int(exc_info.value.code or 0)
        return code, captured.out, captured.err

    # 1. Unknown --session-id fails with exit 1 under --list-moves, --dry-run, and --export (text + JSON)
    export_out = isolated_app_store / "exports" / "audit.json"
    for mode_args in (
        ["--list-moves"],
        ["--dry-run"],
        ["--export", str(export_out)],
    ):
        code_txt, _out_txt, err_txt = _invoke(
            ["undo", "--session-id", "unknown-id", *mode_args]
        )
        assert code_txt == 1
        assert "not found" in err_txt.lower()

        code_js, out_js, _err_js = _invoke(
            ["undo", "--session-id", "unknown-id", *mode_args, "--json"]
        )
        assert code_js == 1
        payload = json.loads(out_js)
        assert payload["status"] == "error"
        assert payload["session_id"] == "unknown-id"
        assert "not found" in payload["message"].lower()

    # 2. Unique 8-character prefix (case-insensitive) resolves cleanly across --list-moves, --dry-run, --export, and undo
    prefix_8 = session_id[:8].upper()
    code_lm, out_lm, _ = _invoke(
        ["undo", "--session-id", prefix_8, "--list-moves", "--json"]
    )
    assert code_lm == 0
    assert json.loads(out_lm)["session_id"] == session_id

    code_dr, out_dr, _ = _invoke(
        ["undo", "--session-id", prefix_8, "--dry-run", "--json"]
    )
    assert code_dr == 0
    assert json.loads(out_dr)["session_id"] == session_id

    code_ex, out_ex, _ = _invoke(
        ["undo", "--session-id", prefix_8, "--export", str(export_out), "--json"]
    )
    assert code_ex == 0
    assert export_out.is_file()
    assert json.loads(out_ex)["session_id"] == session_id

    code_undo, out_undo, _ = _invoke(
        ["undo", "--session-id", prefix_8, "--yes", "--json"]
    )
    assert code_undo == 0
    assert json.loads(out_undo)["session_id"] == session_id
    assert file_a.exists() and file_b.exists()

    # 3. Ambiguous 8-character prefix exits 1 and lists candidate session IDs
    amb_1 = "cafebabe-1111-4000-8000-000000000001"
    amb_2 = "cafebabe-2222-4000-8000-000000000002"
    abandoned_sid = "feedface-3333-4000-8000-000000000003"
    store = open_store()
    conn = get_db_connection(str(store.path))
    with conn:
        for sid, status in (
            (amb_1, "completed"),
            (amb_2, "completed"),
            (abandoned_sid, "active"),
        ):
            conn.execute(
                "INSERT INTO sessions (session_id, timestamp, base_dir, status) VALUES (?, ?, ?, ?)",
                (sid, 1999999900.0, str(workspace), status),
            )
    mark_session_abandoned(abandoned_sid, store=store)

    code_amb_txt, _, err_amb_txt = _invoke(
        ["undo", "--session-id", "cafebabe", "--list-moves"]
    )
    assert code_amb_txt == 1
    assert amb_1 in err_amb_txt and amb_2 in err_amb_txt

    code_amb_js, out_amb_js, _ = _invoke(
        ["undo", "--session-id", "cafebabe", "--dry-run", "--json"]
    )
    assert code_amb_js == 1
    amb_payload = json.loads(out_amb_js)
    assert amb_payload["status"] == "error"
    assert amb_payload["session_id"] == "cafebabe"
    assert amb_1 in amb_payload["message"] and amb_2 in amb_payload["message"]
    assert set(amb_payload["candidates"]) == {amb_1, amb_2}

    # 4. Selective undo on an abandoned session reports abandoned status before checking --file or --step-id
    for extra_args in (["--file", "foo.txt"], ["--step-id", "1"]):
        code_ab, out_ab, _ = _invoke(
            ["undo", "--session-id", abandoned_sid[:8], *extra_args, "--json"]
        )
        assert code_ab == 1
        ab_payload = json.loads(out_ab)
        assert ab_payload["status"] == "error"
        assert ab_payload["session_id"] == abandoned_sid
        assert "abandoned" in ab_payload["message"].lower()


def test_single_file_partial_commit_failure_transitions_failed_to_completed_on_retry(
    isolated_app_store: Path,
):
    """Verify a 1-file partial-commit sort where 0 moves initially succeed marks session failed and transitions to completed on retry."""
    workspace = isolated_app_store / "single_fail_ws"
    workspace.mkdir()
    src = workspace / "locked_report.txt"
    src.write_text("Quarterly compliance report", encoding="utf-8")
    plan = {
        "Reports": {
            "locked_report.txt": {
                "__type__": "file",
                "source_path": str(src),
                "relative_source": "locked_report.txt",
            }
        }
    }

    settings = AppSettings()
    settings._settings_model.MOVE_ERROR_POLICY = "partial_commit"
    assert settings.MOVE_ERROR_POLICY == "partial_commit"

    session = AppSession(settings, str(workspace))
    try:
        pipeline = SortPipeline(session)
        pipeline.transition_to(PipelineLifecycleState.PLANNED)

        with patch(
            "smart_autosorter.core.resilient_file_ops.resilient_move",
            side_effect=PermissionError("Locked"),
        ):
            res = pipeline.execute(plan)

        assert res.state == PipelineLifecycleState.FAILED
        session_id = res.session_id
        assert session_id
        audit = res.summary["audit_report"]
        assert audit["session_id"] == session_id
        assert len(audit["failed_items"]) == 1

        sess_failed = next(s for s in list_sessions() if s["session_id"] == session_id)
        assert sess_failed["status"] == "failed"

        # Now retry via AppSession after lock clears
        retry_res = session.retry_failed_moves(
            audit["failed_items"], session_id=session_id
        )
        assert retry_res["session_id"] == session_id
        assert retry_res["audit_report"]["verified_pass_count"] == 1

        sess_completed = next(
            s for s in list_sessions() if s["session_id"] == session_id
        )
        assert sess_completed["status"] == "completed"

        # Undo restores the retried file back to original source
        undo_res = pipeline.undo(session_id)
        assert undo_res.ok
        assert src.exists()
        assert not (workspace / "Reports" / "locked_report.txt").exists()
    finally:
        session.close()


def test_interactive_partial_commit_opens_audit_modal_and_journals_retry_for_undo(
    isolated_app_store: Path,
):
    """Criteria 5 & 6: Interactive single-file failure preserves verified moves, opens AuditReportModal, journals retry in moves as verified, and supports full undo."""
    workspace = isolated_app_store / "retry_workspace"
    workspace.mkdir()
    file_a, file_b, plan = _make_two_file_plan(workspace)

    settings = AppSettings()
    settings._settings_model.AI_CONSENT_GRANTED = True

    from smart_autosorter.core.resilient_file_ops import (
        resilient_move as real_resilient_move,
    )

    fail_b_once = {"locked": True}

    def flaky_resilient_move(src: str, dst: str) -> str:
        if fail_b_once["locked"] and os.path.basename(src) == "notes_b.txt":
            raise PermissionError("Simulated transient file lock on notes_b.txt")
        return real_resilient_move(src, dst)

    async def _run_interactive_partial_commit_and_retry():
        app = AutoSorterTUI(base_dir=str(workspace), settings=settings)
        async with app.run_test() as pilot:
            await pilot.pause()
            await app.workers.wait_for_complete()
            await pilot.pause()

            # Ensure AppSession and executable plan are ready
            if app.app_session is None:
                app.app_session = AppSession(settings, str(workspace))
            app.plan = plan
            app.pipeline = SortPipeline(app.app_session)
            app.pipeline.transition_to(PipelineLifecycleState.PLANNED)

            with patch(
                "smart_autosorter.core.resilient_file_ops.resilient_move",
                side_effect=flaky_resilient_move,
            ):
                worker = app.run_execute_worker()
                try:
                    await worker.wait()
                except Exception:
                    pass
                await _drain_workers(app, pilot)

            # Verified move for file_a MUST be preserved, while file_b stayed in source
            dst_a = workspace / "Finance" / "invoice_a.txt"
            dst_b = workspace / "Notes" / "notes_b.txt"
            assert dst_a.exists()
            assert not file_a.exists()
            assert file_b.exists()
            assert not dst_b.exists()

            # Criterion 5: AuditReportModal opened automatically with failed item ready for retry
            assert isinstance(app.screen, AuditReportModal)
            modal: AuditReportModal = app.screen
            session_id = modal.report_data.get("session_id")
            assert session_id
            assert modal.report_data["verified_pass_count"] == 1
            assert modal.report_data["mismatch_fail_count"] == 1
            failed_table = modal.query_one("#failed-items-table", DataTable)
            assert failed_table.row_count == 1

            # Also verify ADR 0005 no-replace guarantee on retry: place an unrelated bystander file at dst_b
            dst_b.parent.mkdir(parents=True, exist_ok=True)
            bystander_text = "Unrelated bystander file that must never be overwritten"
            dst_b.write_text(bystander_text, encoding="utf-8")

            # Unlock file_b and press Retry All in AuditReportModal
            fail_b_once["locked"] = False
            btn_retry_all = modal.query_one("#btn-retry-all", Button)
            btn_retry_all.press()
            await _drain_workers(app, pilot)

            # Bystander preserved (ADR 0005), retried file moved to suffixed path, modal shows 2 passed / 0 failed
            assert dst_b.read_text(encoding="utf-8") == bystander_text
            suffixed_b = workspace / "Notes" / "notes_b_1.txt"
            assert suffixed_b.exists()
            assert (
                suffixed_b.read_text(encoding="utf-8")
                == "Beta meeting notes payload 2026"
            )
            assert not file_b.exists()
            assert modal.report_data["verified_pass_count"] == 2
            assert modal.report_data["mismatch_fail_count"] == 0

            # Criterion 6: Verify MoveLedger recorded a 'verified' row for the retried file!
            from smart_autosorter.core.history import open_session_history

            with open_session_history() as history_mgr:
                raw_moves = history_mgr.moves.list_moves(session_id)
            verified_rows = [m for m in raw_moves if m.state == VERIFIED]
            assert len(verified_rows) == 2
            assert all(m.size is not None and m.size > 0 for m in verified_rows)
            verified_dsts = {os.path.basename(m.dst) for m in verified_rows}
            assert verified_dsts == {"invoice_a.txt", "notes_b_1.txt"}

            # Dismiss AuditReportModal and undo the entire session via SortPipeline.undo
            modal.action_cancel()
            await pilot.pause()

            undo_res = SortPipeline(None, settings=settings).undo(session_id)
            assert undo_res.ok
            assert file_a.exists()
            assert file_b.exists()
            assert not dst_a.exists()
            assert not suffixed_b.exists()
            # Bystander remains intact
            assert dst_b.read_text(encoding="utf-8") == bystander_text

    asyncio.run(_run_interactive_partial_commit_and_retry())


def test_partial_commit_preserves_duplicate_when_primary_fails_in_chunked_ledger(
    isolated_app_store: Path,
):
    """ADR 0005 + chunked MoveLedger: duplicate must NOT be staged if its primary fails under partial_commit."""
    workspace = isolated_app_store / "dup_partial_ws"
    workspace.mkdir()
    primary = workspace / "contract_primary.txt"
    dup = workspace / "contract_copy.txt"
    healthy = workspace / "receipt_ok.txt"
    shared_payload = "Identical signed contract payload 2026"
    primary.write_text(shared_payload, encoding="utf-8")
    dup.write_text(shared_payload, encoding="utf-8")
    healthy.write_text("Healthy receipt payload", encoding="utf-8")

    plan = {
        "Legal": {
            "contract_primary.txt": {
                "__type__": "file",
                "source_path": str(primary),
                "relative_source": "contract_primary.txt",
            },
            "contract_copy.txt": {
                "__type__": "duplicate",
                "source_path": str(dup),
                "relative_source": "contract_copy.txt",
                "primary_path": str(primary),
                "duplicate_action": "stage",
            },
        },
        "Receipts": {
            "receipt_ok.txt": {
                "__type__": "file",
                "source_path": str(healthy),
                "relative_source": "receipt_ok.txt",
            }
        },
    }

    settings = AppSettings()
    settings._settings_model.MOVE_ERROR_POLICY = "partial_commit"

    from smart_autosorter.core.resilient_file_ops import (
        resilient_move as real_resilient_move,
    )

    def fail_primary_only(src: str, dst: str) -> str:
        if os.path.basename(src) == "contract_primary.txt":
            raise PermissionError("Locked primary contract")
        return real_resilient_move(src, dst)

    session = AppSession(settings, str(workspace))
    try:
        pipeline = SortPipeline(session)
        pipeline.transition_to(PipelineLifecycleState.PLANNED)
        with patch(
            "smart_autosorter.core.resilient_file_ops.resilient_move",
            side_effect=fail_primary_only,
        ):
            res = pipeline.execute(plan)

        session_id = res.session_id
        assert session_id
        # Healthy sibling committed cleanly
        assert (workspace / "Receipts" / "receipt_ok.txt").exists()
        assert not healthy.exists()
        # Failed primary AND its duplicate both remain untouched at source (ADR 0005)
        assert primary.exists()
        assert dup.exists()
        assert not (workspace / ".trash").exists()

        from smart_autosorter.core.history import open_session_history

        with open_session_history() as history_mgr:
            ledger_rows = history_mgr.moves.list_moves(session_id)
        states_by_name = {
            os.path.basename(m.src): m.state for m in ledger_rows if m.src
        }
        assert states_by_name["receipt_ok.txt"] == VERIFIED
        assert states_by_name["contract_primary.txt"] == FAILED
        assert "contract_copy.txt" not in states_by_name
    finally:
        session.close()


def test_retry_failed_moves_on_partially_rolled_back_session_journals_verified_and_unwinds(
    isolated_app_store: Path,
):
    """Retrying a failed move after selective undo keeps partially_rolled_back status without InvalidStateTransitionError and unwinds cleanly."""
    workspace = isolated_app_store / "partial_then_retry_ws"
    workspace.mkdir()
    file_a, file_b, plan = _make_two_file_plan(workspace)
    file_c = workspace / "summary_c.txt"
    file_c.write_text("Gamma summary payload 2026", encoding="utf-8")
    plan["Summaries"] = {
        "summary_c.txt": {
            "__type__": "file",
            "source_path": str(file_c),
            "relative_source": "summary_c.txt",
        }
    }

    settings = AppSettings()
    settings._settings_model.MOVE_ERROR_POLICY = "partial_commit"

    from smart_autosorter.core.resilient_file_ops import (
        resilient_move as real_resilient_move,
    )

    def fail_c_once(src: str, dst: str) -> str:
        if os.path.basename(src) == "summary_c.txt":
            raise PermissionError("Locked summary_c.txt")
        return real_resilient_move(src, dst)

    session = AppSession(settings, str(workspace))
    try:
        pipeline = SortPipeline(session)
        pipeline.transition_to(PipelineLifecycleState.PLANNED)
        with patch(
            "smart_autosorter.core.resilient_file_ops.resilient_move",
            side_effect=fail_c_once,
        ):
            res = pipeline.execute(plan)

        session_id = res.session_id
        assert session_id
        failed_items = res.summary["audit_report"]["failed_items"]
        assert len(failed_items) == 1

        # Selectively undo invoice_a.txt so session becomes partially_rolled_back
        moves = get_session_moves(session_id)
        step_a = next(
            m["step_id"]
            for m in moves
            if os.path.basename(m["source_path"]) == "invoice_a.txt"
        )
        undo_a = pipeline.undo(session_id, selected_step_ids=[step_a])
        assert undo_a.ok
        sess_mid = next(s for s in list_sessions() if s["session_id"] == session_id)
        assert sess_mid["status"] == "partially_rolled_back"

        # Retry summary_c.txt while session is partially_rolled_back
        retry_res = session.retry_failed_moves(failed_items, session_id=session_id)
        assert retry_res["audit_report"]["verified_pass_count"] == 1
        assert (workspace / "Summaries" / "summary_c.txt").exists()

        sess_after_retry = next(
            s for s in list_sessions() if s["session_id"] == session_id
        )
        assert sess_after_retry["status"] == "partially_rolled_back"
        rem_names = {
            os.path.basename(m["source_path"]) for m in get_session_moves(session_id)
        }
        assert rem_names == {"notes_b.txt", "summary_c.txt"}

        # Full undo of remaining moves transitions to rolled_back
        undo_rest = pipeline.undo(session_id)
        assert undo_rest.ok
        assert file_a.exists() and file_b.exists() and file_c.exists()
        sess_final = next(s for s in list_sessions() if s["session_id"] == session_id)
        assert sess_final["status"] == "rolled_back"
    finally:
        session.close()


def test_pipeline_execute_filters_extra_kwargs_for_fixed_signature_execute_moves():
    """Ensure SortPipeline.execute drops extra kwargs like error_policy when session.execute_moves has no **kwargs."""
    from unittest.mock import MagicMock

    called_with: dict[str, object] = {}

    def fixed_execute_moves(plan, progress_callback=None):
        called_with["plan"] = plan
        called_with["progress_callback"] = progress_callback
        return {"session_id": "sess-fixed", "moved": 1}

    mock_session = MagicMock()
    mock_session.base_dir = "."
    mock_session.settings = AppSettings()
    mock_session.execute_moves.side_effect = fixed_execute_moves

    pipeline = SortPipeline(mock_session)
    pipeline.transition_to(PipelineLifecycleState.PLANNED)
    res = pipeline.execute(
        {"Docs": {}},
        progress_callback=lambda *a, **kw: None,
        error_policy="partial_commit",
    )
    assert res.ok
    assert res.session_id == "sess-fixed"
    assert called_with["plan"] == {"Docs": {}}
    assert callable(called_with["progress_callback"])


def test_record_partial_commit_failure_and_mover_retry_delegate(
    isolated_app_store: Path,
):
    """Cover record_partial_commit_failure bookkeeping and mover.retry_failed_moves fallback/boundary paths."""
    import threading

    from smart_autosorter.core.move_retry import record_partial_commit_failure
    from smart_autosorter.core.mover import retry_failed_moves
    from smart_autosorter.core.moves import FAILED

    workspace = isolated_app_store / "workspace_unit"
    workspace.mkdir()
    src_file = workspace / "broken.txt"
    src_file.write_text("broken payload\n", encoding="utf-8")

    session = AppSession(AppSettings(), base_dir=str(workspace))
    try:
        sess_id = session.history_manager.start_session(str(workspace))
        lock = threading.Lock()
        audit_records: list[dict[str, object]] = []
        path_map: dict[str, str] = {}
        pending_links = [
            {"source_path": str(src_file), "link_path": str(workspace / "l1")},
            {
                "source_path": str(workspace / "other.txt"),
                "link_path": str(workspace / "l2"),
            },
        ]
        record_partial_commit_failure(
            base_dir=str(workspace),
            item={
                "source_path": str(src_file),
                "current_dest": "Docs",
                "filename": "broken.txt",
            },
            err=PermissionError("locked"),
            session_id=sess_id,
            history_manager=session.history_manager,
            db_lock=lock,
            audit_records=audit_records,
            path_map=path_map,
            pending_links=pending_links,
        )
        assert len(audit_records) == 1
        assert audit_records[0]["status"] == "MOVE_FAIL"
        assert len(pending_links) == 1
        ledger_rows = session.history_manager.moves.list_moves(sess_id)
        assert len(ledger_rows) == 1
        assert ledger_rows[0].state == FAILED
    finally:
        session.close()

    # mover.retry_failed_moves delegate: boundary escape + missing source + valid retry with progress callback
    escape_dir = isolated_app_store / "outside"
    escape_dir.mkdir()
    retry_src = workspace / "retry_ok.txt"
    retry_src.write_text("retry ok\n", encoding="utf-8")
    progress_steps: list[float] = []

    fail_only = retry_failed_moves(
        str(workspace),
        [
            {
                "source_path": str(src_file),
                "destination_path": str(escape_dir / "escaped.txt"),
            }
        ],
        progress_callback=lambda p: progress_steps.append(p),
    )
    assert fail_only["retried_count"] == 1
    assert len(fail_only["audit_report"]["failed_items"]) == 1
    assert progress_steps == [1.0]

    ok_retry = retry_failed_moves(
        str(workspace),
        [
            {
                "source_path": str(retry_src),
                "destination_path": str(workspace / "Recovered" / "retry_ok.txt"),
            }
        ],
    )
    assert ok_retry["audit_report"]["verified_pass_count"] == 1
    assert (workspace / "Recovered" / "retry_ok.txt").exists()


def test_partial_commit_failure_logging_uses_indexed_lookup_and_single_chunk_commit(
    isolated_app_store: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """Partial-commit failure logging avoids list_moves scans and commits once per chunk or standalone call."""
    import threading

    from smart_autosorter.core.move_retry import (
        _flush_partial_commit_failures,
        _record_partial_commit_failure_impl,
        record_partial_commit_failure,
    )
    from smart_autosorter.core.moves import FAILED, VERIFIED

    workspace = isolated_app_store / "workspace_batched_failures"
    workspace.mkdir()

    session = AppSession(AppSettings(), base_dir=str(workspace))
    try:
        sess_id = session.history_manager.start_session(str(workspace))
        moves = session.history_manager.moves

        # Seed 500 existing verified moves to ensure non-failed rows are never scanned.
        seed_intents = [
            (
                str(workspace / f"ok_{i}.txt"),
                str(workspace / "Sorted" / f"ok_{i}.txt"),
                f"sha_ok_{i}",
                10,
            )
            for i in range(500)
        ]
        seed_seqs = moves.record_intents(sess_id, seed_intents)
        moves.complete_moves(
            sess_id,
            [
                {
                    "seq": seq,
                    "state": VERIFIED,
                    "dst": str(workspace / "Sorted" / f"ok_{i}.txt"),
                }
                for i, seq in enumerate(seed_seqs)
            ],
        )

        # list_moves must NEVER be called during failure recording on a real MoveLedger.
        orig_list_moves = moves.list_moves

        def _forbid_list_moves(*_args, **_kwargs):
            raise AssertionError("list_moves must not be called during failure logging")

        monkeypatch.setattr(moves, "list_moves", _forbid_list_moves)

        write_calls = 0
        orig_execute_write = moves._writer.execute_write

        def _counting_execute_write(*args, **kwargs):
            nonlocal write_calls
            write_calls += 1
            return orig_execute_write(*args, **kwargs)

        monkeypatch.setattr(moves._writer, "execute_write", _counting_execute_write)

        lock = threading.Lock()
        audit_records: list[dict[str, object]] = []

        # 1. Standalone call executes at most 1 write commit and 0 list_moves scans.
        standalone_src = workspace / "standalone_fail.txt"
        standalone_src.write_text("standalone", encoding="utf-8")
        record_partial_commit_failure(
            base_dir=str(workspace),
            item={
                "source_path": str(standalone_src),
                "current_dest": "Docs",
                "filename": "standalone_fail.txt",
            },
            err=PermissionError("locked"),
            session_id=sess_id,
            history_manager=session.history_manager,
            db_lock=lock,
            audit_records=audit_records,
        )
        assert write_calls == 1

        # Re-recording the same failed source must not insert a duplicate row.
        record_partial_commit_failure(
            base_dir=str(workspace),
            item={
                "source_path": str(standalone_src),
                "current_dest": "Docs",
                "filename": "standalone_fail.txt",
            },
            err=PermissionError("locked again"),
            session_id=sess_id,
            history_manager=session.history_manager,
            db_lock=lock,
            audit_records=audit_records,
        )
        assert write_calls == 2

        # 2. Chunk-buffered failures (200 items) flush in a single SQLite write commit.
        write_calls = 0
        pending_failures: list[tuple[str, str, str | None, int | None, str | None]] = []
        for i in range(200):
            _record_partial_commit_failure_impl(
                base_dir=str(workspace),
                item={
                    "source_path": str(workspace / f"fail_{i}.txt"),
                    "current_dest": "Docs",
                    "filename": f"fail_{i}.txt",
                    "pre_hash": f"hash_{i}",
                },
                err=PermissionError(f"locked {i}"),
                session_id=sess_id,
                history_manager=session.history_manager,
                db_lock=lock,
                audit_records=audit_records,
                pending_failures=pending_failures,
            )
        assert write_calls == 0
        _flush_partial_commit_failures(moves, sess_id, pending_failures)
        assert write_calls == 1

        # Restore list_moves to inspect persisted rows.
        monkeypatch.setattr(moves, "list_moves", orig_list_moves)
        all_rows = moves.list_moves(sess_id)
        failed_rows = [m for m in all_rows if m.state == FAILED]
        assert len(failed_rows) == 201
        assert len(audit_records) == 202

        # 3. Respect record_intent monkeypatch hook on MoveLedger.
        spy_intents: list[str] = []
        orig_record_intent = moves.record_intent

        def _spy_record_intent(sid, src, dst, **kwargs):
            spy_intents.append(src)
            return orig_record_intent(sid, src, dst, **kwargs)

        monkeypatch.setattr(moves, "record_intent", _spy_record_intent)
        record_partial_commit_failure(
            base_dir=str(workspace),
            item={
                "source_path": str(workspace / "hook_fail.txt"),
                "current_dest": "Docs",
                "filename": "hook_fail.txt",
                "pre_hash": "hook_hash",
            },
            err=PermissionError("hooked"),
            session_id=sess_id,
            history_manager=session.history_manager,
            db_lock=lock,
            audit_records=audit_records,
        )
        assert spy_intents == [str(workspace / "hook_fail.txt")]
    finally:
        session.close()


def test_execute_journaled_retry_batches_intents_before_moving_files(
    isolated_app_store: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """execute_journaled_retry commits all intents in 1 batch before any resilient_move (ADR 0006)."""
    import smart_autosorter.core.resilient_file_ops as rfo
    from smart_autosorter.core.move_retry import execute_journaled_retry
    from smart_autosorter.core.moves import INTENT, VERIFIED

    workspace = isolated_app_store / "workspace_batched_retry"
    workspace.mkdir()

    item_count = 50
    failed_items: list[dict[str, object]] = []
    for i in range(item_count):
        src = workspace / f"retry_{i:03d}.txt"
        src.write_text(f"payload-{i}", encoding="utf-8")
        failed_items.append(
            {
                "source_path": str(src),
                "destination_path": str(workspace / "Recovered" / f"retry_{i:03d}.txt"),
            }
        )

    session = AppSession(AppSettings(), base_dir=str(workspace))
    try:
        sess_id = session.history_manager.start_session(str(workspace))
        moves = session.history_manager.moves

        intent_batch_calls = 0
        move_write_calls = 0
        orig_record_intents = moves.record_intents
        orig_execute_write = moves._writer.execute_write

        def _spy_record_intents(sid, intents):
            nonlocal intent_batch_calls
            intent_batch_calls += 1
            return orig_record_intents(sid, intents)

        def _spy_execute_write(*args, **kwargs):
            nonlocal move_write_calls
            move_write_calls += 1
            return orig_execute_write(*args, **kwargs)

        monkeypatch.setattr(moves, "record_intents", _spy_record_intents)
        monkeypatch.setattr(moves._writer, "execute_write", _spy_execute_write)

        intents_committed_before_first_move: list[int] = []
        orig_resilient_move = rfo.resilient_move

        def _spy_resilient_move(src, dst):
            if not intents_committed_before_first_move:
                rows = moves.list_moves(sess_id)
                intents_committed_before_first_move.append(
                    sum(1 for r in rows if r.state == INTENT)
                )
            return orig_resilient_move(src, dst)

        monkeypatch.setattr(rfo, "resilient_move", _spy_resilient_move)

        progress_steps: list[float] = []
        res = execute_journaled_retry(
            str(workspace),
            failed_items,
            progress_callback=progress_steps.append,
            db=session.db,
            history_manager=session.history_manager,
            session_id=sess_id,
        )

        assert res["retried_count"] == item_count
        assert res["audit_report"]["verified_pass_count"] == item_count
        assert intent_batch_calls == 1
        assert move_write_calls <= 3
        assert intents_committed_before_first_move == [item_count]
        assert progress_steps == [(i + 1) / item_count for i in range(item_count)]

        final_rows = moves.list_moves(sess_id)
        assert len(final_rows) == item_count
        assert all(r.state == VERIFIED for r in final_rows)
    finally:
        session.close()
