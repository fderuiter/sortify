"""Comprehensive tests for the shared batch outcome contract across CLI commands."""

from __future__ import annotations

import argparse
import contextlib
import io
import json
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from app.cli.batch_outcome import (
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
from app.cli.quarantine_cli import handle_quarantine_command
from app.config import AppSettings
from app.core.db_conn import clear_connection_cache
from app.core.pipeline import DropBatchCoordinator, DropBatchResult, SortResult
from app.main import SortifyArgumentParser, main


def _invoke_cli(
    argv: list[str],
    *,
    cwd: Path,
    app_dir: Path,
    keys_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[int, str, str]:
    """Run ``app.main.main()`` in-process with isolated environment, cwd, and stdio."""
    monkeypatch.chdir(cwd)
    monkeypatch.setenv("AUTOSORTER_APP_DIR", str(app_dir))
    monkeypatch.setenv("SORTIFY_KEYS_DIR", str(keys_dir))
    monkeypatch.setenv("PYTHON_KEYRING_BACKEND", "keyring.backends.fail.Keyring")
    monkeypatch.setenv("SMOKE_TEST", "0")
    monkeypatch.setattr("sys.argv", ["smart-autosorter", *argv])
    monkeypatch.setattr("sys.stdin", io.StringIO(""))
    SortifyArgumentParser._active_cli_args = None
    setattr(AppSettings, "_instance", None)

    stdout_buf = io.StringIO()
    stderr_buf = io.StringIO()
    exit_code = 0
    try:
        with (
            contextlib.redirect_stdout(stdout_buf),
            contextlib.redirect_stderr(stderr_buf),
        ):
            main()
    except SystemExit as exc:
        if exc.code is None:
            exit_code = 0
        elif isinstance(exc.code, int):
            exit_code = exc.code
        else:
            exit_code = 1
    finally:
        clear_connection_cache(only_current_and_inactive=False)
        setattr(AppSettings, "_instance", None)
        SortifyArgumentParser._active_cli_args = None

    return exit_code, stdout_buf.getvalue(), stderr_buf.getvalue()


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
        "app.core.mover.execute_moves",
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
        patch("app.cli.quarantine_cli.acquire_services", return_value=mock_lease),
        patch(
            "app.cli.quarantine_cli.QuarantineInterceptorService",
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
        patch("app.core.pipeline.SortPipeline.plan", return_value={}),
        patch(
            "app.core.pipeline.SortPipeline.execute",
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
        patch("app.core.pipeline.SortPipeline.plan", return_value={}),
        patch(
            "app.core.pipeline.SortPipeline.execute",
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
        patch("app.core.pipeline.SortPipeline.plan", return_value={}),
        patch(
            "app.core.pipeline.SortPipeline.execute",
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
        "`sort`, `drop`, `quarantine process`, `quarantine release`, `quarantine dismiss`, `ledger retry`, and `--demo`"
        in admin_guide
    )
    assert (
        "`'partial_success'`: At least one job succeeded and at least one job failed (`exit code 3`)."
        in admin_guide
    )
