"""Comprehensive tests for the shared batch outcome contract across CLI commands."""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from smart_autosorter.cli.batch_outcome import (
    EXIT_FAILURE,
    EXIT_PARTIAL_SUCCESS,
    EXIT_SUCCESS,
    EXIT_USAGE_ERROR,
    STATUS_FAILED,
    STATUS_PARTIAL_SUCCESS,
    STATUS_SUCCESS,
    BatchOutcome,
    build_ledger_retry_hint,
    resolve_batch_outcome,
)
from smart_autosorter.cli.quarantine_cli import handle_quarantine_command
from smart_autosorter.cli.undo_cli import execute_undo_command
from smart_autosorter.config import AppSettings
from smart_autosorter.core.pipeline import (
    DropBatchCoordinator,
    DropBatchResult,
    SortResult,
)
from smart_autosorter.core.services import acquire_services
from smart_autosorter.core.store import open_store
from tests.cli_harness import invoke_cli as _invoke_cli


def test_batch_outcome_constants_and_resolver() -> None:
    """Shared exit codes and resolve_batch_outcome enforce 0 / 3 / 1 contract."""
    assert EXIT_SUCCESS == 0
    assert EXIT_FAILURE == 1
    assert EXIT_USAGE_ERROR == 2
    assert EXIT_PARTIAL_SUCCESS == 3

    assert resolve_batch_outcome(3, 0) == BatchOutcome(
        status=STATUS_SUCCESS, exit_code=0, succeeded_count=3, failed_count=0
    )
    assert resolve_batch_outcome(0, 0) == BatchOutcome(
        status=STATUS_SUCCESS, exit_code=0, succeeded_count=0, failed_count=0
    )
    assert resolve_batch_outcome(2, 1) == BatchOutcome(
        status=STATUS_PARTIAL_SUCCESS, exit_code=3, succeeded_count=2, failed_count=1
    )
    assert resolve_batch_outcome(0, 2) == BatchOutcome(
        status=STATUS_FAILED, exit_code=1, succeeded_count=0, failed_count=2
    )

    assert (
        build_ledger_retry_hint("sess-42")
        == "Run 'smart-autosorter ledger retry --session-id sess-42' to retry failed moves."
    )
    assert (
        build_ledger_retry_hint(None)
        == "Run 'smart-autosorter ledger retry --latest' to retry failed moves."
    )


def test_drop_batch_coordinator_populates_plan_lines_and_structured_failures(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """DropBatchCoordinator.execute_batch populates plan_lines and structured failed entries without double-counting."""
    monkeypatch.setenv("AUTOSORTER_APP_DIR", str(tmp_path / "app_state"))
    monkeypatch.setenv("SORTIFY_KEYS_DIR", str(tmp_path / "keys"))
    monkeypatch.setenv("PYTHON_KEYRING_BACKEND", "keyring.backends.fail.Keyring")

    src_dir = tmp_path / "drop_in"
    src_dir.mkdir()
    doc_a = src_dir / "invoice_q1.txt"
    doc_a.write_text("Quarterly invoice payment", encoding="utf-8")
    doc_b = src_dir / "locked_report.txt"
    doc_b.write_text("Locked file body", encoding="utf-8")
    dest_dir = tmp_path / "drop_out"
    dest_dir.mkdir()

    settings = AppSettings()
    coord = DropBatchCoordinator(settings)
    batch_plan = coord.plan_batch([str(doc_a), str(doc_b)], dest_dir=str(dest_dir))
    assert batch_plan.plan_lines

    fake_audit_report = {
        "mismatch_fail_count": 1,
        "records": [
            {
                "source_path": str(doc_b),
                "status": "MOVE_FAIL",
                "error": "PermissionError: file locked",
            }
        ],
        "failed_items": [
            {
                "source_path": str(doc_b),
                "status": "MOVE_FAIL",
                "error": "PermissionError: file locked",
            }
        ],
    }

    with patch(
        "smart_autosorter.core.mover.execute_moves",
        return_value={"audit_report": fake_audit_report, "cancelled": False},
    ):
        result = coord.execute_batch(batch_plan, dry_run=False)

    assert result.plan_lines == list(batch_plan.plan_lines)
    assert result.failed_count == 1
    assert result.failed == [
        {"source": str(doc_b), "reason": "PermissionError: file locked"}
    ]


def test_drop_command_human_mode_success_no_json_leak(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Human-mode drop prints plan_lines to stdout (never raw JSON) and summary + undo hint to stderr."""
    app_dir = tmp_path / "app_state"
    keys_dir = tmp_path / "keys"
    src = tmp_path / "invoice.txt"
    src.write_text("Invoice payment statement", encoding="utf-8")

    fake_result = DropBatchResult(
        session_id="sess_drop_ok",
        resolved_dest=None,
        moved_count=1,
        staged_count=0,
        trashed_count=0,
        failed_count=0,
        failed=[],
        target_results=[{"target": str(src), "base_dir": str(tmp_path), "plan": {}}],
        plan_lines=["Finance/", "  invoice.txt"],
    )

    with patch.object(DropBatchCoordinator, "execute_batch", return_value=fake_result):
        code, stdout, stderr = _invoke_cli(
            ["drop", str(src), "--decline-ai-consent"],
            cwd=tmp_path,
            app_dir=app_dir,
            keys_dir=keys_dir,
            monkeypatch=monkeypatch,
        )

    assert code == 0
    assert stdout.strip() == "Finance/\n  invoice.txt"
    assert not stdout.lstrip().startswith("{")
    assert "Drop triage finished (success)" in stderr
    assert "1 moved" in stderr
    assert "smart-autosorter undo --latest" in stderr


def test_drop_command_partial_and_total_failure_json_human_and_quiet(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """drop enforces exit 3 on partial_success and exit 1 on failed across JSON, human, and --quiet modes."""
    app_dir = tmp_path / "app_state"
    keys_dir = tmp_path / "keys"
    src_ok = tmp_path / "ok.txt"
    src_fail = tmp_path / "locked.txt"
    src_ok.write_text("ok", encoding="utf-8")
    src_fail.write_text("locked", encoding="utf-8")

    partial_result = DropBatchResult(
        session_id="sess_drop_partial",
        resolved_dest=None,
        moved_count=1,
        staged_count=0,
        trashed_count=0,
        failed_count=1,
        failed=[{"source": str(src_fail), "reason": "PermissionError: locked"}],
        target_results=[
            {"target": str(src_ok), "base_dir": str(tmp_path), "plan": {}},
            {"target": str(src_fail), "base_dir": str(tmp_path), "plan": {}},
        ],
        plan_lines=["Documents/", "  ok.txt"],
    )

    with patch.object(
        DropBatchCoordinator, "execute_batch", return_value=partial_result
    ):
        # JSON mode partial_success -> exit 3
        code_j, out_j, _err_j = _invoke_cli(
            ["drop", str(src_ok), str(src_fail), "--json", "--decline-ai-consent"],
            cwd=tmp_path,
            app_dir=app_dir,
            keys_dir=keys_dir,
            monkeypatch=monkeypatch,
        )
        assert code_j == 3
        payload = json.loads(out_j)
        assert payload["status"] == "partial_success"
        assert payload["failed_count"] == 1
        assert payload["failed"] == [
            {"source": str(src_fail), "reason": "PermissionError: locked"}
        ]
        assert (
            "smart-autosorter ledger retry --session-id sess_drop_partial"
            in payload["recovery_hint"]
        )

        # Human mode partial_success -> exit 3, plan_lines on stdout, failures & hints on stderr
        code_h, out_h, err_h = _invoke_cli(
            ["drop", str(src_ok), str(src_fail), "--decline-ai-consent"],
            cwd=tmp_path,
            app_dir=app_dir,
            keys_dir=keys_dir,
            monkeypatch=monkeypatch,
        )
        assert code_h == 3
        assert out_h.strip() == "Documents/\n  ok.txt"
        assert not out_h.lstrip().startswith("{")
        assert "1 moved, 1 failed" in err_h
        assert f"Failed: {src_fail}: PermissionError: locked" in err_h
        assert (
            "Hint: Run 'smart-autosorter ledger retry --session-id sess_drop_partial'"
            in err_h
        )
        assert "smart-autosorter undo --latest" in err_h

        # Quiet human mode partial_success -> exit 3, summaries/hints suppressed, failure line visible
        code_q, out_q, err_q = _invoke_cli(
            ["drop", str(src_ok), str(src_fail), "--quiet", "--decline-ai-consent"],
            cwd=tmp_path,
            app_dir=app_dir,
            keys_dir=keys_dir,
            monkeypatch=monkeypatch,
        )
        assert code_q == 3
        assert out_q.strip() == "Documents/\n  ok.txt"
        assert f"Failed: {src_fail}: PermissionError: locked" in err_q
        assert "Drop triage finished" not in err_q
        assert "Hint:" not in err_q
        assert "undo --latest" not in err_q

    total_fail_result = DropBatchResult(
        session_id=None,
        resolved_dest=None,
        moved_count=0,
        staged_count=0,
        trashed_count=0,
        failed_count=1,
        failed=[{"source": str(src_fail), "reason": "OSError: disk full"}],
        target_results=[
            {"target": str(src_fail), "base_dir": str(tmp_path), "plan": {}}
        ],
        plan_lines=[],
    )

    with patch.object(
        DropBatchCoordinator, "execute_batch", return_value=total_fail_result
    ):
        code_fj, out_fj, _ = _invoke_cli(
            ["drop", str(src_fail), "--json", "--decline-ai-consent"],
            cwd=tmp_path,
            app_dir=app_dir,
            keys_dir=keys_dir,
            monkeypatch=monkeypatch,
        )
        assert code_fj == 1
        fail_payload = json.loads(out_fj)
        assert fail_payload["status"] == "failed"
        assert fail_payload["failed_count"] == 1
        assert "smart-autosorter ledger retry --latest" in fail_payload["recovery_hint"]

        code_fh, out_fh, err_fh = _invoke_cli(
            ["drop", str(src_fail), "--decline-ai-consent"],
            cwd=tmp_path,
            app_dir=app_dir,
            keys_dir=keys_dir,
            monkeypatch=monkeypatch,
        )
        assert code_fh == 1
        assert out_fh == ""
        assert f"Failed: {src_fail}: OSError: disk full" in err_fh
        assert "Hint: Run 'smart-autosorter ledger retry --latest'" in err_fh
        assert "undo --latest" not in err_fh


@pytest.mark.parametrize(
    ("quarantine_cmd", "service_method", "ok_status", "extra_ns"),
    [
        ("process", "process_quarantine_batch", "RELEASED", {"timeout": 300.0}),
        (
            "release",
            "release_quarantine_batch",
            "RELEASED",
            {
                "dest_dir": None,
                "conflict_policy": "rename",
                "allow_external_dest": False,
            },
        ),
        (
            "dismiss",
            "dismiss_quarantine_batch",
            "DISMISSED",
            {"restore_source": False, "trash": False, "yes": True},
        ),
    ],
)
def test_quarantine_batch_commands_exit_3_on_partial_and_1_on_total_failure(
    quarantine_cmd: str,
    service_method: str,
    ok_status: str,
    extra_ns: dict[str, object],
    capsys: pytest.CaptureFixture[str],
) -> None:
    """quarantine process, release, and dismiss return exit 3 on partial_success and exit 1 on failed."""
    mock_db = MagicMock()
    mock_svc = MagicMock()
    mock_lease = MagicMock()
    mock_lease.db = mock_db
    settings = AppSettings()

    with (
        patch(
            "smart_autosorter.cli.quarantine_cli.acquire_services",
            return_value=mock_lease,
        ),
        patch(
            "smart_autosorter.cli.quarantine_cli.QuarantineInterceptorService",
            return_value=mock_svc,
        ),
    ):
        # Partial success -> exit 3, status partial_success
        getattr(mock_svc, service_method).return_value = [
            {"job_id": "job_001", "status": ok_status},
            {"job_id": "job_002", "status": "FAILED", "error": "Hash mismatch"},
        ]
        args_partial = argparse.Namespace(
            subcommand="quarantine",
            quarantine_command=quarantine_cmd,
            job_ids_pos=["job_001", "job_002"],
            job_id_pos=None,
            job_id=None,
            job_ids=None,
            db_path=None,
            json=True,
            quiet=False,
            **extra_ns,
        )
        with pytest.raises(SystemExit) as exc_partial:
            handle_quarantine_command(args_partial, settings)
        assert exc_partial.value.code == 3
        payload_partial = json.loads(capsys.readouterr().out)
        assert payload_partial["status"] == "partial_success"
        assert payload_partial["count"] == 2

        # Total failure -> exit 1, status failed
        getattr(mock_svc, service_method).return_value = [
            {"job_id": "job_001", "status": "FAILED", "error": "Missing file"},
            {"job_id": "job_002", "status": "FAILED", "error": "Missing file"},
        ]
        with pytest.raises(SystemExit) as exc_fail:
            handle_quarantine_command(args_partial, settings)
        assert exc_fail.value.code == 1
        payload_fail = json.loads(capsys.readouterr().out)
        assert payload_fail["status"] == "failed"


def test_demo_partial_and_total_failure_exit_codes_and_json_envelope(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """--demo exits 3 on partial_success and 1 on total failure with failed_count, failed, and recovery_hint."""
    app_dir = tmp_path / "app_state"
    keys_dir = tmp_path / "keys"
    demo_cwd = tmp_path / "demo_run"
    demo_cwd.mkdir()

    partial_outcome = SortResult(
        moved=["demo_finance.txt"],
        failed=[("demo_tech.txt", "PermissionError: file locked")],
        session_id="sess_demo_partial",
        summary={"session_id": "sess_demo_partial"},
    )

    with (
        patch("smart_autosorter.core.pipeline.SortPipeline.plan", return_value={}),
        patch(
            "smart_autosorter.core.pipeline.SortPipeline.execute",
            return_value=partial_outcome,
        ),
    ):
        code_j, out_j, _ = _invoke_cli(
            ["--demo", "--json", "--decline-ai-consent"],
            cwd=demo_cwd,
            app_dir=app_dir,
            keys_dir=keys_dir,
            monkeypatch=monkeypatch,
        )
        assert code_j == 3
        payload = json.loads(out_j)
        assert payload["status"] == "partial_success"
        assert payload["failed_count"] == 1
        assert payload["failed"] == [
            {"source": "demo_tech.txt", "reason": "PermissionError: file locked"}
        ]
        assert (
            "smart-autosorter ledger retry --session-id sess_demo_partial"
            in payload["recovery_hint"]
        )

        code_h, _out_h, err_h = _invoke_cli(
            ["--demo", "--decline-ai-consent"],
            cwd=demo_cwd,
            app_dir=app_dir,
            keys_dir=keys_dir,
            monkeypatch=monkeypatch,
        )
        assert code_h == 3
        assert "Failed: demo_tech.txt: PermissionError: file locked" in err_h
        assert (
            "Hint: Run 'smart-autosorter ledger retry --session-id sess_demo_partial'"
            in err_h
        )
        assert "smart-autosorter undo --latest" in err_h

        code_q, _out_q, err_q = _invoke_cli(
            ["--demo", "--quiet", "--decline-ai-consent"],
            cwd=demo_cwd,
            app_dir=app_dir,
            keys_dir=keys_dir,
            monkeypatch=monkeypatch,
        )
        assert code_q == 3
        assert "Failed: demo_tech.txt: PermissionError: file locked" in err_q
        assert "Hint:" not in err_q
        assert "undo --latest" not in err_q

    total_fail_outcome = SortResult(
        moved=[],
        failed=[("demo_tech.txt", "OSError: I/O error")],
        session_id=None,
        summary={},
    )

    with (
        patch("smart_autosorter.core.pipeline.SortPipeline.plan", return_value={}),
        patch(
            "smart_autosorter.core.pipeline.SortPipeline.execute",
            return_value=total_fail_outcome,
        ),
    ):
        code_fj, out_fj, _ = _invoke_cli(
            ["--demo", "--json", "--decline-ai-consent"],
            cwd=demo_cwd,
            app_dir=app_dir,
            keys_dir=keys_dir,
            monkeypatch=monkeypatch,
        )
        assert code_fj == 1
        fail_payload = json.loads(out_fj)
        assert fail_payload["status"] == "failed"
        assert fail_payload["failed_count"] == 1
        assert fail_payload["failed"] == [
            {"source": "demo_tech.txt", "reason": "OSError: I/O error"}
        ]
        assert "smart-autosorter ledger retry --latest" in fail_payload["recovery_hint"]


def test_sort_quiet_mode_keeps_failure_lines_visible(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """sort --quiet suppresses summaries and hints while keeping failure lines visible on stderr."""
    app_dir = tmp_path / "app_state"
    keys_dir = tmp_path / "keys"
    target = tmp_path / "sort_quiet"
    target.mkdir()
    (target / "a.txt").write_text("a", encoding="utf-8")

    partial_outcome = SortResult(
        moved=["a.txt"],
        failed=[("b.txt", "PermissionError: locked")],
        session_id="sess_sort_quiet",
        summary={"session_id": "sess_sort_quiet"},
    )

    with (
        patch("smart_autosorter.core.pipeline.SortPipeline.plan", return_value={}),
        patch(
            "smart_autosorter.core.pipeline.SortPipeline.execute",
            return_value=partial_outcome,
        ),
    ):
        code, _out, err = _invoke_cli(
            ["sort", str(target), "--quiet", "--decline-ai-consent"],
            cwd=tmp_path,
            app_dir=app_dir,
            keys_dir=keys_dir,
            monkeypatch=monkeypatch,
        )

    assert code == 3
    assert "Failed: b.txt: PermissionError: locked" in err
    assert "Hint:" not in err
    assert "undo --latest" not in err


def test_admin_guide_documents_uniform_exit_code_3_contract() -> None:
    """docs/admin_guide.md documents exit codes 0, 1, 2, and 3 consistently across all batch commands."""
    admin_guide = Path("docs/admin_guide.md").read_text(encoding="utf-8")
    assert "`3`: Partial success across batch commands" in admin_guide
    assert (
        "`sort`, `drop`, `quarantine process`, `quarantine release`, `quarantine dismiss`, `ledger retry`, `daemon run-all`, `daemon start --all`, `daemon stop|pause|resume --all`, and `--demo`"
        in admin_guide
    )
    assert (
        "`'partial_success'`: At least one job succeeded and at least one job failed (`exit code 3`)."
        in admin_guide
    )


def _seed_verified_undo_session(
    workspace: Path,
    app_dir: Path,
    file_names: list[str],
) -> tuple[str, list[int]]:
    """Seed a completed session with verified moves for undo contract integration tests."""
    store = open_store(app_dir)
    seqs: list[int] = []
    with acquire_services(store) as services:
        history = services.history
        session_id = history.start_session(str(workspace))
        for name in file_names:
            payload = f"content-{name}".encode()
            src_path = workspace / name
            dst_path = workspace / "Sorted" / name
            dst_path.parent.mkdir(parents=True, exist_ok=True)
            dst_path.write_bytes(payload)
            seq = history.moves.record_intent(
                session_id,
                str(src_path),
                str(dst_path),
                src_sha256=hashlib.sha256(payload).hexdigest(),
                size=len(payload),
            )
            history.moves.mark_done(session_id, seq, str(dst_path))
            history.moves.mark_verified(session_id, seq)
            seqs.append(seq)
        history.complete_session(session_id)
    return session_id, seqs


def test_undo_command_complete_partial_total_and_trash_only_unit_contract(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """execute_undo_command routes complete, partial, total-failure, and trash-only outcomes through resolve_batch_outcome."""
    settings = AppSettings()

    def _run_undo_unit(
        outcome: SortResult,
        *,
        session_id: str = "sess_undo_unit",
        force: bool = False,
        json_mode: bool = True,
        quiet: bool = False,
    ) -> tuple[int, str, str]:
        args = argparse.Namespace(
            list=False,
            list_moves=False,
            dry_run=False,
            latest=False,
            export=None,
            format=None,
            ledger_db=None,
            session_id=session_id,
            json=json_mode,
            quiet=quiet,
            step_ids=None,
            files=None,
            force=force,
            yes=True,
            non_interactive=True,
        )
        sessions: list[dict[str, Any]] = [
            {
                "session_id": session_id,
                "status": "completed",
                "base_dir": "/tmp/ws",
                "step_count": 11,
            }
        ]
        with patch(
            "smart_autosorter.core.pipeline.SortPipeline.undo", return_value=outcome
        ):
            with pytest.raises(SystemExit) as exc:
                execute_undo_command(args, settings, list_sessions_fn=lambda: sessions)
        captured = capsys.readouterr()
        assert isinstance(exc.value.code, int)
        return exc.value.code, captured.out, captured.err

    # 1. Complete rollback -> exit 0, status success
    complete_outcome = SortResult(
        moved=["a.txt", "b.txt", "c.txt"],
        session_id="sess_complete",
        summary={"restored": 3, "missing_count": 0, "session_status": "rolled_back"},
    )
    code_ok, out_ok, _ = _run_undo_unit(complete_outcome, session_id="sess_complete")
    assert code_ok == 0
    payload_ok = json.loads(out_ok)
    assert payload_ok["status"] == "success"
    assert payload_ok["session_id"] == "sess_complete"
    assert payload_ok["session_status"] == "rolled_back"
    assert payload_ok["restored_count"] == 3
    assert payload_ok["missing_count"] == 0
    assert payload_ok["failed_count"] == 0
    assert payload_ok["trashed_remaining"] == 0
    assert payload_ok["restored"] == 3
    assert "message" in payload_ok
    assert "missing_targets" not in payload_ok
    assert "recovery_hint" not in payload_ok

    # 2. Partial rollback (10 restored, 1 missing, no --force) -> exit 3, partial_success
    partial_outcome = SortResult(
        moved=[f"doc_{i}.txt" for i in range(1, 11)],
        skipped=["doc_11.txt"],
        session_id="sess_partial",
        summary={
            "restored": 10,
            "missing_count": 1,
            "missing_targets": ["doc_11.txt"],
            "session_status": "partially_rolled_back",
        },
    )
    code_part, out_part, _ = _run_undo_unit(partial_outcome, session_id="sess_partial")
    assert code_part == 3
    payload_part = json.loads(out_part)
    assert payload_part["status"] == "partial_success"
    assert payload_part["session_status"] == "partially_rolled_back"
    assert payload_part["restored_count"] == 10
    assert payload_part["missing_count"] == 1
    assert payload_part["failed_count"] == 1
    assert payload_part["missing_targets"] == ["doc_11.txt"]
    assert "sess_partial" in payload_part["recovery_hint"]
    assert "--force" in payload_part["recovery_hint"]
    assert payload_part["warnings"]

    # 3. Total failure (0 restored, 11 missing, no --force) -> exit 1, failed
    all_missing = [f"doc_{i}.txt" for i in range(1, 12)]
    total_fail_outcome = SortResult(
        moved=[],
        skipped=all_missing,
        session_id="sess_all_missing",
        summary={
            "restored": 0,
            "missing_count": 11,
            "missing_targets": all_missing,
            "session_status": "partially_rolled_back",
        },
    )
    code_fail, out_fail, _ = _run_undo_unit(
        total_fail_outcome, session_id="sess_all_missing"
    )
    assert code_fail == 1
    payload_fail = json.loads(out_fail)
    assert payload_fail["status"] == "failed"
    assert payload_fail["session_status"] == "partially_rolled_back"
    assert payload_fail["restored_count"] == 0
    assert payload_fail["missing_count"] == 11
    assert payload_fail["failed_count"] == 11
    assert payload_fail["missing_targets"] == all_missing
    assert "sess_all_missing" in payload_fail["recovery_hint"]
    assert payload_fail["warnings"]

    # 4. Trash-only rollback (0 restored, 0 missing, trashed_remaining > 0) -> exit 0, success
    trash_only_outcome = SortResult(
        moved=[],
        trashed=["dup_a.txt", "dup_b.txt"],
        session_id="sess_trash_only",
        summary={
            "restored": 0,
            "missing_count": 0,
            "trashed_unrestorable": 2,
            "session_status": "rolled_back",
        },
    )
    code_trash, out_trash, _ = _run_undo_unit(
        trash_only_outcome, session_id="sess_trash_only"
    )
    assert code_trash == 0
    payload_trash = json.loads(out_trash)
    assert payload_trash["status"] == "success"
    assert payload_trash["restored_count"] == 0
    assert payload_trash["missing_count"] == 0
    assert payload_trash["failed_count"] == 0
    assert payload_trash["trashed_remaining"] == 2
    assert payload_trash["warnings"]

    # 5. Quiet mode on partial & total failure -> emits failure summary to stderr, suppresses Warning:
    code_pq, _out_pq, err_pq = _run_undo_unit(
        partial_outcome, session_id="sess_partial", json_mode=False, quiet=True
    )
    assert code_pq == 3
    assert "Partially undid sorting session 'sess_partial'" in err_pq
    assert "1 missing target(s)" in err_pq
    assert "Warning:" not in err_pq

    code_fq, _out_fq, err_fq = _run_undo_unit(
        total_fail_outcome, session_id="sess_all_missing", json_mode=False, quiet=True
    )
    assert code_fq == 1
    assert "Failed to undo sorting session 'sess_all_missing'" in err_fq
    assert "11 missing target(s)" in err_fq
    assert "Warning:" not in err_fq


def test_undo_command_end_to_end_partial_total_force_selective_and_quiet(
    isolated_app_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """End-to-end undo CLI enforces 3 (partial), 1 (all missing), 0 (--force / selective / complete), and --quiet stderr."""
    app_dir = isolated_app_dir
    keys_dir = tmp_path / "keys"

    # Case A: 1 of 11 targets missing -> exit 3, status partial_success
    ws_partial = tmp_path / "ws_partial"
    ws_partial.mkdir()
    names_11 = [f"file_{i:02d}.txt" for i in range(1, 12)]
    sid_partial, _ = _seed_verified_undo_session(ws_partial, app_dir, names_11)
    (ws_partial / "Sorted" / "file_11.txt").unlink()

    code_p, out_p, _ = _invoke_cli(
        ["undo", "--latest", "--yes", "--non-interactive", "--json"],
        cwd=ws_partial,
        app_dir=app_dir,
        keys_dir=keys_dir,
        monkeypatch=monkeypatch,
    )
    assert code_p == 3
    payload_p = json.loads(out_p)
    assert payload_p["status"] == "partial_success"
    assert payload_p["session_id"] == sid_partial
    assert payload_p["session_status"] == "partially_rolled_back"
    assert payload_p["restored_count"] == 10
    assert payload_p["missing_count"] == 1
    assert payload_p["failed_count"] == 1
    assert payload_p["missing_targets"] == ["file_11.txt"]
    assert sid_partial in payload_p["recovery_hint"]

    # Case B: Re-run --quiet on remaining missing target -> exit 1, stderr has summary even with --quiet
    code_q, _out_q, err_q = _invoke_cli(
        ["undo", "--session-id", sid_partial, "--yes", "--non-interactive", "--quiet"],
        cwd=ws_partial,
        app_dir=app_dir,
        keys_dir=keys_dir,
        monkeypatch=monkeypatch,
    )
    assert code_q == 1
    assert "Failed to undo sorting session" in err_q
    assert "1 missing target(s)" in err_q
    assert "Warning:" not in err_q

    # Case C: --force skips missing target and finalizes rolled_back with exit 0
    code_force, out_force, _ = _invoke_cli(
        [
            "undo",
            "--session-id",
            sid_partial,
            "--force",
            "--yes",
            "--non-interactive",
            "--json",
        ],
        cwd=ws_partial,
        app_dir=app_dir,
        keys_dir=keys_dir,
        monkeypatch=monkeypatch,
    )
    assert code_force == 0
    payload_force = json.loads(out_force)
    assert payload_force["status"] == "success"
    assert payload_force["session_status"] == "rolled_back"
    assert payload_force["failed_count"] == 0
    assert "recovery_hint" not in payload_force

    # Case D: 11 of 11 targets missing -> exit 1, status failed
    ws_all_missing = tmp_path / "ws_all_missing"
    ws_all_missing.mkdir()
    sid_missing, _ = _seed_verified_undo_session(ws_all_missing, app_dir, names_11)
    for name in names_11:
        (ws_all_missing / "Sorted" / name).unlink()

    code_m, out_m, _ = _invoke_cli(
        ["undo", "--session-id", sid_missing, "--yes", "--non-interactive", "--json"],
        cwd=ws_all_missing,
        app_dir=app_dir,
        keys_dir=keys_dir,
        monkeypatch=monkeypatch,
    )
    assert code_m == 1
    payload_m = json.loads(out_m)
    assert payload_m["status"] == "failed"
    assert payload_m["session_status"] == "partially_rolled_back"
    assert payload_m["restored_count"] == 0
    assert payload_m["missing_count"] == 11
    assert payload_m["failed_count"] == 11
    assert len(payload_m["missing_targets"]) == 11
    assert sid_missing in payload_m["recovery_hint"]

    # Case E: Clean selective rollback (--step-id) -> exit 0, status success, session partially_rolled_back
    ws_selective = tmp_path / "ws_selective"
    ws_selective.mkdir()
    sid_sel, seqs_sel = _seed_verified_undo_session(
        ws_selective, app_dir, ["alpha.txt", "beta.txt"]
    )
    code_sel, out_sel, _ = _invoke_cli(
        [
            "undo",
            "--session-id",
            sid_sel,
            "--step-id",
            str(seqs_sel[0]),
            "--yes",
            "--non-interactive",
            "--json",
        ],
        cwd=ws_selective,
        app_dir=app_dir,
        keys_dir=keys_dir,
        monkeypatch=monkeypatch,
    )
    assert code_sel == 0
    payload_sel = json.loads(out_sel)
    assert payload_sel["status"] == "success"
    assert payload_sel["session_status"] == "partially_rolled_back"
    assert payload_sel["restored_count"] == 1
    assert payload_sel["missing_count"] == 0
    assert payload_sel["failed_count"] == 0
    assert payload_sel["selected_step_ids"] == [seqs_sel[0]]


def test_daemon_run_all_partial_full_failure_empty_and_recovery_hints(
    tmp_path: Path,
    isolated_app_dir: Path,
) -> None:
    """run_all_watch_directories enforces canonical statuses and attaches per-folder and top-level recovery_hint."""
    from smart_autosorter.core.daemon import run_all_watch_directories
    from smart_autosorter.core.pipeline import SortPipeline

    _ = isolated_app_dir
    d1 = tmp_path / "watch_one"
    d2 = tmp_path / "watch_two"
    d1.mkdir()
    d2.mkdir()

    # Empty WATCH_DIRECTORIES -> status "success", no recovery_hint
    empty_settings = AppSettings()
    empty_settings._settings_model.WATCH_DIRECTORIES = []
    empty_res = run_all_watch_directories(empty_settings)
    assert empty_res["status"] == STATUS_SUCCESS
    assert empty_res["total"] == 0
    assert "recovery_hint" not in empty_res

    # Single-folder partial move -> status "partial_success" + session-scoped recovery_hint
    single_settings = AppSettings()
    single_settings._settings_model.WATCH_DIRECTORIES = [str(d1)]
    partial_outcome = SortResult(
        moved=["a.txt"],
        failed=[(str(d1 / "b.txt"), "PermissionError: locked")],
        session_id="sess-daemon-partial",
    )
    with (
        patch.object(SortPipeline, "plan", return_value={"Docs": ["a.txt", "b.txt"]}),
        patch.object(SortPipeline, "execute", return_value=partial_outcome),
    ):
        partial_res = run_all_watch_directories(single_settings)

    assert partial_res["status"] == STATUS_PARTIAL_SUCCESS
    assert partial_res["total"] == 1
    assert partial_res["succeeded"] == 0
    assert partial_res["failed"] == 1
    expected_partial_hint = build_ledger_retry_hint("sess-daemon-partial")
    assert partial_res["recovery_hint"] == expected_partial_hint
    assert partial_res["results"][0]["status"] == "partial"
    assert partial_res["results"][0]["recovery_hint"] == expected_partial_hint

    # Single-folder full failure -> status "failed" + session-scoped recovery_hint
    full_fail_outcome = SortResult(
        moved=[],
        failed=[(str(d1 / "b.txt"), "PermissionError: locked")],
        session_id="sess-daemon-failed",
    )
    with (
        patch.object(SortPipeline, "plan", return_value={"Docs": ["b.txt"]}),
        patch.object(SortPipeline, "execute", return_value=full_fail_outcome),
    ):
        failed_res = run_all_watch_directories(single_settings)

    assert failed_res["status"] == STATUS_FAILED
    assert failed_res["succeeded"] == 0
    assert failed_res["failed"] == 1
    expected_failed_hint = build_ledger_retry_hint("sess-daemon-failed")
    assert failed_res["recovery_hint"] == expected_failed_hint
    assert failed_res["results"][0]["status"] == "failed"
    assert failed_res["results"][0]["recovery_hint"] == expected_failed_hint

    # Multi-folder failed moves with distinct session_id values -> per-folder hints + top-level --latest fallback
    multi_settings = AppSettings()
    multi_settings._settings_model.WATCH_DIRECTORIES = [str(d1), str(d2)]
    outcomes = iter(
        [
            SortResult(
                moved=["a.txt"],
                failed=[(str(d1 / "x.txt"), "OSError")],
                session_id="sess-folder-1",
            ),
            SortResult(
                moved=[],
                failed=[(str(d2 / "y.txt"), "OSError")],
                session_id="sess-folder-2",
            ),
        ]
    )
    with (
        patch.object(SortPipeline, "plan", return_value={"Docs": ["a.txt"]}),
        patch.object(
            SortPipeline, "execute", side_effect=lambda *_a, **_kw: next(outcomes)
        ),
    ):
        multi_res = run_all_watch_directories(multi_settings)

    assert multi_res["status"] == STATUS_PARTIAL_SUCCESS
    assert multi_res["total"] == 2
    assert multi_res["failed"] == 2
    assert multi_res["recovery_hint"] == build_ledger_retry_hint(None)
    assert multi_res["results"][0]["recovery_hint"] == build_ledger_retry_hint(
        "sess-folder-1"
    )
    assert multi_res["results"][1]["recovery_hint"] == build_ledger_retry_hint(
        "sess-folder-2"
    )


def test_daemon_batch_cli_exit_codes_and_stderr_recovery_hint(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """daemon run-all, daemon start --all, and daemon stop|pause|resume --all honor 0 / 3 / 1 exit codes and stderr hints."""
    app_dir = tmp_path / "app_state"
    keys_dir = tmp_path / "keys"
    d1 = tmp_path / "d1"
    d2 = tmp_path / "d2"
    d1.mkdir()
    d2.mkdir()

    # Empty watch list for daemon run-all -> exit 0, status success
    empty_payload = {
        "action": "run-all",
        "dry_run": False,
        "status": STATUS_SUCCESS,
        "total": 0,
        "succeeded": 0,
        "skipped": 0,
        "failed": 0,
        "results": [],
    }
    with patch(
        "smart_autosorter.core.daemon.run_all_watch_directories",
        return_value=empty_payload,
    ):
        code, out, _err = _invoke_cli(
            ["daemon", "run-all", "--json"],
            cwd=tmp_path,
            app_dir=app_dir,
            keys_dir=keys_dir,
            monkeypatch=monkeypatch,
        )
    assert code == EXIT_SUCCESS
    assert json.loads(out)["status"] == STATUS_SUCCESS

    # Single-folder partial move in daemon run-all -> exit 3 in JSON & human modes, hint on stderr in human mode
    hint = build_ledger_retry_hint("sess-cli-partial")
    single_partial_payload = {
        "action": "run-all",
        "dry_run": False,
        "status": STATUS_PARTIAL_SUCCESS,
        "total": 1,
        "succeeded": 0,
        "skipped": 0,
        "failed": 1,
        "recovery_hint": hint,
        "results": [
            {
                "base_dir": str(d1),
                "status": "partial",
                "session_id": "sess-cli-partial",
                "moved_count": 2,
                "quarantined_count": 0,
                "staged_count": 0,
                "trashed_count": 0,
                "failed_count": 1,
                "recovery_hint": hint,
            }
        ],
    }
    with patch(
        "smart_autosorter.core.daemon.run_all_watch_directories",
        return_value=single_partial_payload,
    ):
        code_j, out_j, _err_j = _invoke_cli(
            ["daemon", "run-all", "--json"],
            cwd=tmp_path,
            app_dir=app_dir,
            keys_dir=keys_dir,
            monkeypatch=monkeypatch,
        )
        code_h, out_h, err_h = _invoke_cli(
            ["daemon", "run-all"],
            cwd=tmp_path,
            app_dir=app_dir,
            keys_dir=keys_dir,
            monkeypatch=monkeypatch,
        )
    assert code_j == EXIT_PARTIAL_SUCCESS
    parsed_j = json.loads(out_j)
    assert parsed_j["status"] == STATUS_PARTIAL_SUCCESS
    assert parsed_j["recovery_hint"] == hint
    assert code_h == EXIT_PARTIAL_SUCCESS
    assert "[PARTIAL]" in out_h
    assert hint in err_h

    # Full failure in daemon run-all -> exit 1
    full_fail_payload = {
        "action": "run-all",
        "dry_run": False,
        "status": STATUS_FAILED,
        "total": 1,
        "succeeded": 0,
        "skipped": 0,
        "failed": 1,
        "recovery_hint": build_ledger_retry_hint("sess-cli-fail"),
        "results": [
            {
                "base_dir": str(d1),
                "status": "failed",
                "session_id": "sess-cli-fail",
                "moved_count": 0,
                "quarantined_count": 0,
                "staged_count": 0,
                "trashed_count": 0,
                "failed_count": 2,
                "recovery_hint": build_ledger_retry_hint("sess-cli-fail"),
            }
        ],
    }
    with patch(
        "smart_autosorter.core.daemon.run_all_watch_directories",
        return_value=full_fail_payload,
    ):
        code_f, out_f, _err_f = _invoke_cli(
            ["daemon", "run-all", "--json"],
            cwd=tmp_path,
            app_dir=app_dir,
            keys_dir=keys_dir,
            monkeypatch=monkeypatch,
        )
    assert code_f == EXIT_FAILURE
    assert json.loads(out_f)["status"] == STATUS_FAILED

    # daemon start --all: skipped + failed -> exit 3 (partial_success), all failed -> exit 1 (failed), empty -> exit 0
    start_partial = {
        "action": "start",
        "status": STATUS_PARTIAL_SUCCESS,
        "total": 2,
        "succeeded": 0,
        "skipped": 1,
        "failed": 1,
        "results": [
            {"base_dir": str(d1), "status": "skipped", "reason": "already_running"},
            {"base_dir": str(d2), "status": "failed", "error": "Invalid directory"},
        ],
    }
    with patch(
        "smart_autosorter.core.daemon.start_all_daemons", return_value=start_partial
    ):
        code_sp, out_sp, _ = _invoke_cli(
            ["daemon", "start", "--all", "--json"],
            cwd=tmp_path,
            app_dir=app_dir,
            keys_dir=keys_dir,
            monkeypatch=monkeypatch,
        )
    assert code_sp == EXIT_PARTIAL_SUCCESS
    assert json.loads(out_sp)["status"] == STATUS_PARTIAL_SUCCESS

    start_failed = {
        "action": "start",
        "status": STATUS_FAILED,
        "total": 1,
        "succeeded": 0,
        "skipped": 0,
        "failed": 1,
        "results": [
            {"base_dir": str(d2), "status": "failed", "error": "Invalid directory"},
        ],
    }
    with patch(
        "smart_autosorter.core.daemon.start_all_daemons", return_value=start_failed
    ):
        code_sf, out_sf, _ = _invoke_cli(
            ["daemon", "start", "--all", "--json"],
            cwd=tmp_path,
            app_dir=app_dir,
            keys_dir=keys_dir,
            monkeypatch=monkeypatch,
        )
    assert code_sf == EXIT_FAILURE
    assert json.loads(out_sf)["status"] == STATUS_FAILED

    # daemon stop/pause/resume --all: partial_success -> exit 3, failed -> exit 1
    for action in ("stop", "pause", "resume"):
        ctrl_partial = {
            "action": action,
            "status": STATUS_PARTIAL_SUCCESS,
            "total": 2,
            "succeeded": 1,
            "skipped": 0,
            "failed": 1,
            "results": [
                {"base_dir": str(d1), "status": "ok", "pid": 1001},
                {"base_dir": str(d2), "status": "failed", "error": "timeout"},
            ],
        }
        with patch(
            "smart_autosorter.core.daemon.control_all_daemons",
            return_value=ctrl_partial,
        ):
            code_cp, out_cp, _ = _invoke_cli(
                ["daemon", action, "--all", "--json"],
                cwd=tmp_path,
                app_dir=app_dir,
                keys_dir=keys_dir,
                monkeypatch=monkeypatch,
            )
        assert code_cp == EXIT_PARTIAL_SUCCESS
        assert json.loads(out_cp)["status"] == STATUS_PARTIAL_SUCCESS

        ctrl_failed = {
            "action": action,
            "status": STATUS_FAILED,
            "total": 1,
            "succeeded": 0,
            "skipped": 0,
            "failed": 1,
            "results": [
                {"base_dir": str(d2), "status": "failed", "error": "timeout"},
            ],
        }
        with patch(
            "smart_autosorter.core.daemon.control_all_daemons", return_value=ctrl_failed
        ):
            code_cf, out_cf, _ = _invoke_cli(
                ["daemon", action, "--all", "--json"],
                cwd=tmp_path,
                app_dir=app_dir,
                keys_dir=keys_dir,
                monkeypatch=monkeypatch,
            )
        assert code_cf == EXIT_FAILURE
        assert json.loads(out_cf)["status"] == STATUS_FAILED
