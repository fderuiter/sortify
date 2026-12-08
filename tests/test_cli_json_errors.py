"""Tests for centralized CLI error emitter, argument parser JSON errors, and exception boundary."""

import io
import json
import os
import tempfile
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from app.cli.error_emitter import emit_cli_error


def run_cli(args, env=None, prog="main.py"):
    """Run app/main.py in-process and return (returncode, stdout, stderr)."""
    old_env = os.environ.copy()
    repo_root = str(Path(__file__).parent.parent.resolve())
    os.environ["PYTHONPATH"] = repo_root + os.pathsep + os.environ.get("PYTHONPATH", "")

    if env:
        os.environ.update(env)

    stdout_cap = io.StringIO()
    stderr_cap = io.StringIO()
    test_args = [prog] + args

    code = 0
    with (
        patch("sys.argv", test_args),
        patch("sys.stdout", stdout_cap),
        patch("sys.stderr", stderr_cap),
    ):
        try:
            from app.main import main

            main()
        except SystemExit as e:
            code = e.code if isinstance(e.code, int) else (0 if e.code is None else 1)
        except Exception as e:
            stderr_cap.write(str(e))
            code = 1
        finally:
            try:
                from app.core.db_conn import clear_connection_cache

                clear_connection_cache(only_current_and_inactive=False)
            except Exception:
                pass
            os.environ.clear()
            os.environ.update(old_env)

    return code, stdout_cap.getvalue(), stderr_cap.getvalue()


class TestCliJsonErrors:
    """Test suite covering CLI JSON error formatting across all commands and boundaries."""

    def test_sort_invalid_path_json(self):
        """Verify 'sort /nonexistent/path --json' outputs structured JSON and exits with code 1."""
        code, stdout, stderr = run_cli(
            ["sort", "/nonexistent/invalid_sort_path_xyz", "--json"]
        )
        assert code == 1
        data = json.loads(stdout)
        assert data["status"] == "error"
        assert "does not exist or is not a directory" in data["message"]

    def test_sort_invalid_path_plain_text(self):
        """Verify non-JSON sort error outputs human-readable text to stderr and preserves exit code 1."""
        code, stdout, stderr = run_cli(["sort", "/nonexistent/invalid_sort_path_xyz"])
        assert code == 1
        assert stdout.strip() == ""
        assert "Error: Target directory" in stderr
        assert "does not exist or is not a directory" in stderr

    def test_scan_invalid_path_json(self):
        """Verify 'scan /nonexistent/path --json' outputs structured JSON and exits with code 1."""
        code, stdout, stderr = run_cli(
            ["scan", "/nonexistent/invalid_scan_path_xyz", "--json"]
        )
        assert code == 1
        data = json.loads(stdout)
        assert data["status"] == "error"
        assert "does not exist or is not a directory" in data["message"]

    def test_quarantine_inspect_missing_job_json(self):
        """Verify 'quarantine inspect invalid_job --json' outputs structured JSON with job_id."""
        with tempfile.TemporaryDirectory() as tmpdir:
            try:
                db_path = str(Path(tmpdir) / "test.db")
                code, stdout, stderr = run_cli(
                    [
                        "quarantine",
                        "inspect",
                        "invalid_job_999",
                        "--db-path",
                        db_path,
                        "--json",
                    ]
                )
                assert code == 1
                data = json.loads(stdout)
                assert data["status"] == "error"
                assert (
                    "Quarantine record not found for job ID 'invalid_job_999'"
                    in data["message"]
                )
                assert data.get("job_id") == "invalid_job_999"
            finally:
                from app.core.db_conn import clear_connection_cache

                clear_connection_cache(only_current_and_inactive=False)

    def test_quarantine_inspect_missing_job_plain_text(self):
        """Verify non-JSON quarantine inspect error outputs plain text to stderr."""
        with tempfile.TemporaryDirectory() as tmpdir:
            try:
                db_path = str(Path(tmpdir) / "test.db")
                code, stdout, stderr = run_cli(
                    ["quarantine", "inspect", "invalid_job_999", "--db-path", db_path]
                )
                assert code == 1
                assert stdout.strip() == ""
                assert (
                    "Error: Quarantine record not found for job ID 'invalid_job_999'."
                    in stderr
                )
            finally:
                from app.core.db_conn import clear_connection_cache

                clear_connection_cache(only_current_and_inactive=False)

    def test_quarantine_missing_subcommand_json(self):
        """Verify 'quarantine --json' outputs structured JSON error with exit code 2."""
        code, stdout, stderr = run_cli(["quarantine", "--json"])
        assert code == 2
        data = json.loads(stdout)
        assert data["status"] == "error"
        assert "Missing quarantine subcommand" in data["message"]

    def test_quarantine_inspect_missing_job_id_argument_json(self):
        """Verify 'quarantine inspect --json' without job ID outputs structured JSON with exit code 2."""
        code, stdout, stderr = run_cli(["quarantine", "inspect", "--json"])
        assert code == 2
        data = json.loads(stdout)
        assert data["status"] == "error"
        assert "Job ID is required" in data["message"]

    def test_ledger_missing_subcommand_json(self):
        """Verify 'ledger --json' outputs structured JSON error with exit code 2."""
        code, stdout, stderr = run_cli(["ledger", "--json"])
        assert code == 2
        data = json.loads(stdout)
        assert data["status"] == "error"
        assert "Missing ledger subcommand" in data["message"]

    def test_ledger_missing_subcommand_plain_text(self):
        """Verify non-JSON ledger without subcommand outputs plain text to stderr with exit code 2."""
        code, stdout, stderr = run_cli(["ledger"])
        assert code == 2
        assert stdout.strip() == ""
        assert "Error: Missing ledger subcommand." in stderr

    def test_argparse_unknown_argument_json(self):
        """Verify unknown CLI option in --json mode returns structured JSON with exit code 2."""
        code, stdout, stderr = run_cli(["--unrecognized-option-xyz", "--json"])
        assert code == 2
        data = json.loads(stdout)
        assert data["status"] == "error"
        assert "unrecognized arguments" in data["message"]

    def test_argparse_unknown_argument_plain_text(self):
        """Verify unknown CLI option in standard mode outputs standard usage error to stderr."""
        code, stdout, stderr = run_cli(["--unrecognized-option-xyz"])
        assert code == 2
        assert stdout.strip() == ""
        assert "unrecognized arguments" in stderr or "usage:" in stderr

    def test_argparse_subcommand_unknown_argument_json(self):
        """Verify subparser argument error in --json mode outputs structured JSON with exit code 2."""
        code, stdout, stderr = run_cli(["sort", "--bad-sub-option", "--json"])
        assert code == 2
        data = json.loads(stdout)
        assert data["status"] == "error"
        assert "unrecognized arguments" in data["message"]

    def test_headless_no_directory_json(self):
        """Verify headless invocation without directory in --json mode returns structured JSON error."""
        mock_stdin = MagicMock()
        mock_stdin.isatty.return_value = False
        with patch("sys.stdin", mock_stdin):
            code, stdout, stderr = run_cli(["--json"])
            assert code == 2
            data = json.loads(stdout)
            assert data["status"] == "error"
            assert "No target directory or subcommand specified" in data["message"]

    def test_exception_boundary_json_interception(self):
        """Verify uncaught exceptions during command execution are intercepted in --json mode."""
        with patch(
            "app.main.handle_sort_command",
            side_effect=RuntimeError("Simulated unexpected crash"),
        ):
            code, stdout, stderr = run_cli(["sort", "/dummy/path", "--json"])
            assert code == 1
            data = json.loads(stdout)
            assert data["status"] == "error"
            assert "Simulated unexpected crash" in data["message"]

    def test_exception_boundary_non_json_propagates(self):
        """Verify uncaught exceptions in non-JSON mode are not formatted as JSON."""
        with patch(
            "app.main.handle_sort_command",
            side_effect=RuntimeError("Simulated unexpected crash"),
        ):
            code, stdout, stderr = run_cli(["sort", "/dummy/path"])
            assert code == 1
            assert "Simulated unexpected crash" in stderr
            assert stdout.strip() == ""

    def test_emit_cli_error_custom_status_and_extra(self):
        """Verify emit_cli_error helper behavior with custom status, extra dictionary, and stream."""
        stream = io.StringIO()
        with pytest.raises(SystemExit) as exc_info:
            emit_cli_error(
                "Custom operational failure",
                status="failed",
                exit_code=42,
                json_mode=True,
                extra={"retryable": False, "code": "ERR_CUSTOM"},
                stream=stream,
            )
        assert exc_info.value.code == 42
        payload = json.loads(stream.getvalue())
        assert payload["status"] == "failed"
        assert payload["message"] == "Custom operational failure"
        assert payload["retryable"] is False
        assert payload["code"] == "ERR_CUSTOM"

    def test_emit_cli_error_with_error_code_and_hint_json(self):
        """Verify emit_cli_error emits error_code and hint fields in JSON mode."""
        stream = io.StringIO()
        with pytest.raises(SystemExit) as exc_info:
            emit_cli_error(
                "Permission denied",
                error_code="PERMISSION_DENIED",
                hint="Close any process holding the file and retry.",
                json_mode=True,
                exit_code=1,
                stream=stream,
            )
        assert exc_info.value.code == 1
        payload = json.loads(stream.getvalue())
        assert payload["status"] == "error"
        assert payload["message"] == "Permission denied"
        assert payload["error_code"] == "PERMISSION_DENIED"
        assert payload["hint"] == "Close any process holding the file and retry."

    def test_emit_cli_error_with_error_code_and_hint_text(self):
        """Verify emit_cli_error prints error code and Hint: line to stderr in text mode."""
        stream = io.StringIO()
        with pytest.raises(SystemExit) as exc_info:
            emit_cli_error(
                "Permission denied",
                error_code="PERMISSION_DENIED",
                hint="Run 'smart-autosorter ledger retry --latest'.",
                json_mode=False,
                exit_code=1,
                stream=stream,
            )
        assert exc_info.value.code == 1
        output = stream.getvalue()
        assert "Error [PERMISSION_DENIED]: Permission denied" in output
        assert "Hint: Run 'smart-autosorter ledger retry --latest'." in output

    def test_exception_boundary_non_json_formats_error_and_hint_without_traceback(
        self, caplog
    ):
        """Verify unhandled non-JSON exceptions log traceback and emit error code + Hint without raw traceback."""
        with (
            caplog.at_level("ERROR"),
            patch(
                "app.main.handle_sort_command",
                side_effect=RuntimeError("Simulated unexpected crash"),
            ),
        ):
            code, stdout, stderr = run_cli(["sort", "/dummy/path"])
            assert code == 1
            assert stdout.strip() == ""
            assert "Error [UNEXPECTED_ERROR]: Simulated unexpected crash" in stderr
            assert "Hint:" in stderr
            assert "ledger status --failed" in stderr
            assert "Traceback (most recent call last):" not in stderr
            assert any(
                "Simulated unexpected crash" in rec.getMessage()
                and rec.exc_info is not None
                for rec in caplog.records
            )

    def test_exception_boundary_non_json_reraises_when_sortify_debug_enabled(
        self, monkeypatch
    ):
        """Verify SORTIFY_DEBUG=1 causes main() to re-raise raw exceptions in non-JSON mode."""
        monkeypatch.setenv("SORTIFY_DEBUG", "1")
        with (
            patch("sys.argv", ["main.py", "sort", "/dummy/path"]),
            patch(
                "app.main.handle_sort_command",
                side_effect=RuntimeError("Debuggable crash"),
            ),
            pytest.raises(RuntimeError, match="Debuggable crash"),
        ):
            from app.main import main

            main()

    def test_sort_partial_failure_exit_code_3_json_and_text(self, tmp_path):
        """Verify sort exits with code 3, status partial_success, failure payload, and retry hint on partial failure."""
        from app.core.pipeline import SortResult

        target = tmp_path / "inbox"
        target.mkdir()
        (target / "ok.txt").write_text("ok", encoding="utf-8")
        (target / "locked.txt").write_text("locked", encoding="utf-8")

        fake_outcome = SortResult(
            moved=["ok.txt"],
            failed=[(str(target / "locked.txt"), "PermissionError: file locked")],
            session_id="sess_partial_123",
            summary={"session_id": "sess_partial_123"},
        )

        with (
            patch("app.core.pipeline.SortPipeline.plan", return_value={}),
            patch("app.core.pipeline.SortPipeline.execute", return_value=fake_outcome),
        ):
            code, stdout, stderr = run_cli(["sort", str(target), "--json"])
            assert code == 3
            payload = json.loads(stdout)
            assert payload["status"] == "partial_success"
            assert payload["failed_count"] == 1
            assert payload["failed"] == [
                {
                    "source": str(target / "locked.txt"),
                    "reason": "PermissionError: file locked",
                }
            ]
            assert payload["session_id"] == "sess_partial_123"
            assert (
                "smart-autosorter ledger retry --session-id sess_partial_123"
                in payload["recovery_hint"]
            )

            code_txt, _stdout_txt, stderr_txt = run_cli(["sort", str(target)])
            assert code_txt == 3
            assert (
                "Hint: Run 'smart-autosorter ledger retry --session-id sess_partial_123'"
                in stderr_txt
            )

    def test_sort_total_failure_exit_code_1_json_and_text(self, tmp_path):
        """Verify sort exits with code 1 and status failed when all planned moves fail."""
        from app.core.pipeline import SortResult

        target = tmp_path / "inbox_fail"
        target.mkdir()
        (target / "locked.txt").write_text("locked", encoding="utf-8")

        fake_outcome = SortResult(
            moved=[],
            failed=[(str(target / "locked.txt"), "PermissionError: file locked")],
            session_id=None,
            summary={},
        )

        with (
            patch("app.core.pipeline.SortPipeline.plan", return_value={}),
            patch("app.core.pipeline.SortPipeline.execute", return_value=fake_outcome),
        ):
            code, stdout, _stderr = run_cli(["sort", str(target), "--json"])
            assert code == 1
            payload = json.loads(stdout)
            assert payload["status"] == "failed"
            assert payload["failed_count"] == 1
            assert "smart-autosorter ledger retry --latest" in payload["recovery_hint"]

            code_txt, _stdout_txt, stderr_txt = run_cli(["sort", str(target)])
            assert code_txt == 1
            assert "Hint: Run 'smart-autosorter ledger retry --latest'" in stderr_txt
