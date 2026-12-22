"""Unit tests for transaction ledger CLI subcommand handlers."""

import argparse
import json
import sys
from unittest import mock

import pytest

from app.cli import handle_cli_command, register_cli_subcommands
from app.cli.ledger_cli import handle_ledger_command, register_subparser
from app.config import AppSettings
from app.core.exceptions import AuditExportError
from app.core.moves import STATUS_FAILED_CONFLICT, MoveLedger, format_move_failure


@pytest.fixture
def temp_ledger(tmp_path):
    """Create isolated SQLite move ledger for CLI testing."""
    db_path = str(tmp_path / "test_ledger.db")
    ledger = MoveLedger(db_path=db_path, auto_init=True)
    # Seed sample records
    ledger.record_intent(
        session_id="sess_alpha",
        src=str(tmp_path / "file1.txt"),
        dst=str(tmp_path / "dest1.txt"),
    )
    seq2 = ledger.record_intent(
        session_id="sess_beta",
        src=str(tmp_path / "file2.txt"),
        dst=str(tmp_path / "dest2.txt"),
    )
    # Mark second move as failed
    ledger.mark_failed("sess_beta", seq2, format_move_failure(STATUS_FAILED_CONFLICT))
    return db_path, ledger


def test_register_subparser():
    """Verify ledger subparser registration with all arguments."""
    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers(dest="subcommand")
    register_subparser(subparsers)

    # Test status parsing
    args = parser.parse_args(["ledger", "status", "--failed", "--json"])
    assert args.subcommand == "ledger"
    assert args.ledger_command == "status"
    assert args.failed is True
    assert args.json is True

    # Test reconcile parsing
    args_rec = parser.parse_args(["ledger", "reconcile", "--quiet"])
    assert args_rec.ledger_command == "reconcile"
    assert args_rec.quiet is True

    # Test purge parsing
    args_purge = parser.parse_args(["ledger", "purge", "--completed", "--force"])
    assert args_purge.ledger_command == "purge"
    assert args_purge.completed is True
    assert args_purge.force is True

    # Test export parsing
    args_exp = parser.parse_args(
        ["ledger", "export", "--format", "json", "-o", "out.json"]
    )
    assert args_exp.ledger_command == "export"
    assert args_exp.format == "json"
    assert args_exp.output == "out.json"


def test_handle_non_ledger_command():
    """Verify handler returns False for non-ledger commands."""
    args = argparse.Namespace(subcommand="scan")
    settings = AppSettings()
    assert handle_ledger_command(args, settings) is False


def test_missing_subcommand_exits(capsys):
    """Verify missing ledger subcommand triggers exit_code 2."""
    args = argparse.Namespace(subcommand="ledger", ledger_command=None, json=True)
    settings = AppSettings()

    with pytest.raises(SystemExit) as exc:
        handle_ledger_command(args, settings)
    assert exc.value.code == 2


def test_status_text_and_json(temp_ledger, capsys):
    """Test ledger status command output in both text and JSON formats."""
    db_path, _ = temp_ledger
    settings = AppSettings()

    # JSON output
    args_json = argparse.Namespace(
        subcommand="ledger",
        ledger_command="status",
        ledger_db=db_path,
        session_id=None,
        failed=False,
        aborted=False,
        json=True,
        quiet=False,
    )
    with pytest.raises(SystemExit) as exc:
        handle_ledger_command(args_json, settings)
    assert exc.value.code == 0
    captured = capsys.readouterr()
    data = json.loads(captured.out)
    assert data["status"] == "success"
    assert data["count"] == 2

    # Filtered by session_id in text mode
    args_text = argparse.Namespace(
        subcommand="ledger",
        ledger_command="status",
        ledger_db=db_path,
        session_id="sess_beta",
        failed=False,
        aborted=False,
        json=False,
        quiet=False,
    )
    with pytest.raises(SystemExit) as exc:
        handle_ledger_command(args_text, settings)
    assert exc.value.code == 0
    out = capsys.readouterr().out
    assert "sess_beta" in out or "dest2.txt" in out

    # Filtered for failed only
    args_failed = argparse.Namespace(
        subcommand="ledger",
        ledger_command="status",
        ledger_db=db_path,
        session_id=None,
        failed=True,
        aborted=False,
        json=False,
        quiet=False,
    )
    with pytest.raises(SystemExit) as exc:
        handle_ledger_command(args_failed, settings)
    assert exc.value.code == 0
    out = capsys.readouterr().out
    assert "failed or aborted" in out

    # Filtered for aborted only
    args_aborted = argparse.Namespace(
        subcommand="ledger",
        ledger_command="status",
        ledger_db=db_path,
        session_id=None,
        failed=False,
        aborted=True,
        json=False,
        quiet=False,
    )
    with pytest.raises(SystemExit) as exc:
        handle_ledger_command(args_aborted, settings)
    assert exc.value.code == 0
    out = capsys.readouterr().out
    assert "aborted" in out


def test_reconcile_text_and_json(temp_ledger, capsys):
    """Test ledger reconcile command in text and JSON modes."""
    db_path, _ = temp_ledger
    settings = AppSettings()

    # JSON mode
    args_json = argparse.Namespace(
        subcommand="ledger",
        ledger_command="reconcile",
        ledger_db=db_path,
        yes=True,
        json=True,
        quiet=False,
    )
    with pytest.raises(SystemExit) as exc:
        handle_ledger_command(args_json, settings)
    assert exc.value.code == 0
    data = json.loads(capsys.readouterr().out)
    assert data["status"] == "success"
    assert "reconciled_count" in data

    # Text mode
    args_text = argparse.Namespace(
        subcommand="ledger",
        ledger_command="reconcile",
        ledger_db=db_path,
        yes=True,
        json=False,
        quiet=False,
    )
    with pytest.raises(SystemExit) as exc:
        handle_ledger_command(args_text, settings)
    assert exc.value.code == 0
    captured = capsys.readouterr()
    assert "reconciliation completed" in captured.err.lower()


def test_purge_command(temp_ledger, capsys, monkeypatch):
    """Test ledger purge command with filters and confirmation."""
    db_path, ledger = temp_ledger
    settings = AppSettings()

    # Purge failed with force in JSON mode
    args_failed = argparse.Namespace(
        subcommand="ledger",
        ledger_command="purge",
        ledger_db=db_path,
        session_id=None,
        completed=False,
        failed=True,
        aborted=False,
        force=True,
        json=True,
        quiet=False,
    )
    with pytest.raises(SystemExit) as exc:
        handle_ledger_command(args_failed, settings)
    assert exc.value.code == 0
    data = json.loads(capsys.readouterr().out)
    assert data["status"] == "success"
    assert data["failed_only"] is True

    # Purge aborted with force in text mode
    args_aborted = argparse.Namespace(
        subcommand="ledger",
        ledger_command="purge",
        ledger_db=db_path,
        session_id=None,
        completed=False,
        failed=False,
        aborted=True,
        force=True,
        json=False,
        quiet=False,
    )
    with pytest.raises(SystemExit) as exc:
        handle_ledger_command(args_aborted, settings)
    assert exc.value.code == 0
    assert "purged successfully" in capsys.readouterr().err.lower()

    # Purge completed
    args_completed = argparse.Namespace(
        subcommand="ledger",
        ledger_command="purge",
        ledger_db=db_path,
        session_id=None,
        completed=True,
        failed=False,
        aborted=False,
        force=True,
        json=False,
        quiet=True,
    )
    with pytest.raises(SystemExit) as exc:
        handle_ledger_command(args_completed, settings)
    assert exc.value.code == 0

    # Purge by session_id
    args_session = argparse.Namespace(
        subcommand="ledger",
        ledger_command="purge",
        ledger_db=db_path,
        session_id="sess_alpha",
        completed=False,
        failed=False,
        aborted=False,
        force=True,
        json=False,
        quiet=True,
    )
    with pytest.raises(SystemExit) as exc:
        handle_ledger_command(args_session, settings)
    assert exc.value.code == 0

    # Purge all without explicit filter, non-tty raises error
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    args_prompt = argparse.Namespace(
        subcommand="ledger",
        ledger_command="purge",
        ledger_db=db_path,
        session_id=None,
        completed=False,
        failed=False,
        aborted=False,
        force=False,
        json=False,
        quiet=False,
    )
    with pytest.raises(SystemExit) as exc:
        handle_ledger_command(args_prompt, settings)
    assert exc.value.code == 2

    # Purge prompt cancelled
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda _: "n")
    with pytest.raises(SystemExit) as exc:
        handle_ledger_command(args_prompt, settings)
    assert exc.value.code == 1

    # Purge prompt confirmed
    monkeypatch.setattr("builtins.input", lambda _: "y")
    with pytest.raises(SystemExit) as exc:
        handle_ledger_command(args_prompt, settings)
    assert exc.value.code == 0


def test_export_command(temp_ledger, tmp_path, capsys):
    """Test ledger export command in CSV and JSON formats."""
    db_path, _ = temp_ledger
    settings = AppSettings()
    out_file = str(tmp_path / "audit.json")

    mock_history = mock.MagicMock()
    mock_history.export_audit_log.return_value = {
        "status": "success",
        "format": "json",
        "output_path": out_file,
        "count": 5,
    }

    mock_lease = mock.MagicMock()
    mock_lease.history = mock_history

    with mock.patch("app.core.services.acquire_services", return_value=mock_lease):
        args_export = argparse.Namespace(
            subcommand="ledger",
            ledger_command="export",
            ledger_db=db_path,
            session_id="sess_test",
            output=out_file,
            format="json",
            csv=False,
            json=True,
            quiet=False,
        )
        with pytest.raises(SystemExit) as exc:
            handle_ledger_command(args_export, settings)
        assert exc.value.code == 0
        data = json.loads(capsys.readouterr().out)
        assert data["format"] == "json"
        assert data["count"] == 5

        # CSV text mode
        args_csv = argparse.Namespace(
            subcommand="ledger",
            ledger_command="export",
            ledger_db=db_path,
            session_id=None,
            output=None,
            format=None,
            csv=True,
            json=False,
            quiet=False,
        )
        mock_history.export_audit_log.return_value = {
            "status": "success",
            "format": "csv",
            "output_path": "audit_log_all.csv",
            "count": 3,
        }
        with pytest.raises(SystemExit) as exc:
            handle_ledger_command(args_csv, settings)
        assert exc.value.code == 0
        err = capsys.readouterr().err
        assert "audit log exported" in err.lower()

        # Export error handling
        mock_history.export_audit_log.side_effect = AuditExportError(
            "disk write failure"
        )
        with pytest.raises(SystemExit) as exc:
            handle_ledger_command(args_csv, settings)
        assert exc.value.code == 1


def test_cli_subcommands_dispatch(temp_ledger, capsys):
    """Test dispatch through register_cli_subcommands and handle_cli_command."""
    db_path, _ = temp_ledger
    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers(dest="subcommand")
    register_cli_subcommands(subparsers)

    args = parser.parse_args(["ledger", "status", "--ledger-db", db_path, "--json"])
    settings = AppSettings()
    with pytest.raises(SystemExit) as exc:
        handle_cli_command(args, settings)
    assert exc.value.code == 0
    data = json.loads(capsys.readouterr().out)
    assert data["status"] == "success"


def test_reconcile_warns_when_acquire_services_fails_in_text_and_json(
    tmp_path, capsys, caplog
):
    """Verify standalone ledger reconcile logs acquire_services errors, warns about skipped path sync, and keeps stdout valid JSON."""
    import logging

    db_path = str(tmp_path / "standalone_ledger.db")
    ledger = MoveLedger(db_path=db_path, auto_init=True)
    src = tmp_path / "src_doc.txt"
    dst = tmp_path / "dst_doc.txt"
    dst.write_text("reconciled content", encoding="utf-8")
    ledger.record_intent(
        session_id="sess_standalone",
        src=str(src),
        dst=str(dst),
    )

    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    caplog.set_level(logging.WARNING, logger="app.cli.ledger_cli")

    with mock.patch(
        "app.core.services.acquire_services",
        side_effect=RuntimeError("store locked"),
    ):
        args_json = argparse.Namespace(
            subcommand="ledger",
            ledger_command="reconcile",
            ledger_db=db_path,
            yes=True,
            json=True,
            quiet=False,
        )
        with pytest.raises(SystemExit) as exc_json:
            handle_ledger_command(args_json, settings)
        assert exc_json.value.code == 0

        captured_json = capsys.readouterr()
        payload = json.loads(captured_json.out)
        assert payload["status"] == "success"
        assert payload["reconciled_count"] == 1
        assert any(
            "skipping document path sync" in w for w in payload.get("warnings", [])
        )
        assert "skipping document path sync" in captured_json.err
        assert any(
            "skipping document path sync" in r.getMessage() and r.exc_info is not None
            for r in caplog.records
        )

        # Re-seed another incomplete move to verify text mode warning as well
        dst2 = tmp_path / "dst_doc2.txt"
        dst2.write_text("reconciled text mode", encoding="utf-8")
        ledger.record_intent(
            session_id="sess_standalone_2",
            src=str(tmp_path / "src_doc2.txt"),
            dst=str(dst2),
        )
        args_text = argparse.Namespace(
            subcommand="ledger",
            ledger_command="reconcile",
            ledger_db=db_path,
            yes=True,
            json=False,
            quiet=False,
        )
        with pytest.raises(SystemExit) as exc_text:
            handle_ledger_command(args_text, settings)
        assert exc_text.value.code == 0

        captured_text = capsys.readouterr()
        assert "skipping document path sync" in captured_text.err
        assert "reconciled 1 entry" in captured_text.err.lower()


def test_register_retry_subparser():
    """Verify ledger retry subparser registration and argument parsing."""
    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers(dest="subcommand")
    register_subparser(subparsers)

    args = parser.parse_args(
        [
            "ledger",
            "retry",
            "--session-id",
            "sess_1",
            "--entry-id",
            "sess_1:1",
            "--entry-id",
            "sess_1:2",
            "--dry-run",
            "--ledger-db",
            "/tmp/custom.db",
            "--json",
        ]
    )
    assert args.subcommand == "ledger"
    assert args.ledger_command == "retry"
    assert args.session_id == "sess_1"
    assert args.entry_id == ["sess_1:1", "sess_1:2"]
    assert args.dry_run is True
    assert args.ledger_db == "/tmp/custom.db"
    assert args.json is True

    args_latest = parser.parse_args(["ledger", "retry", "--latest"])
    assert args_latest.latest is True
    assert args_latest.session_id is None


def test_ledger_retry_conflicting_latest_and_session_id(capsys):
    """Verify combining --latest and --session-id exits with code 2."""
    settings = AppSettings()
    args = argparse.Namespace(
        subcommand="ledger",
        ledger_command="retry",
        ledger_db=None,
        session_id="sess_1",
        latest=True,
        entry_id=None,
        dry_run=False,
        json=True,
        quiet=False,
    )
    with pytest.raises(SystemExit) as exc:
        handle_ledger_command(args, settings)
    assert exc.value.code == 2
    payload = json.loads(capsys.readouterr().out)
    assert payload["error_code"] == "INVALID_ARGUMENT"
    assert payload.get("hint")


def test_ledger_retry_dry_run_is_strictly_read_only(tmp_path, capsys):
    """Verify ledger retry --dry-run --json lists eligible failed entries without moving files or writing to DB."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    src = workspace / "invoice.txt"
    dst = workspace / "Finance" / "invoice.txt"
    src.write_text("invoice body", encoding="utf-8")

    db_path = tmp_path / "retry_dry.db"
    ledger = MoveLedger(db_path=str(db_path), auto_init=True)
    seq = ledger.record_intent("sess_dry", str(src), str(dst))
    ledger.mark_failed("sess_dry", seq, "PermissionError: locked")

    before_moves = ledger.list_moves("sess_dry")
    settings = AppSettings()
    args = argparse.Namespace(
        subcommand="ledger",
        ledger_command="retry",
        ledger_db=str(db_path),
        session_id="sess_dry",
        latest=False,
        entry_id=None,
        dry_run=True,
        json=True,
        quiet=False,
    )
    with pytest.raises(SystemExit) as exc:
        handle_ledger_command(args, settings)
    assert exc.value.code == 0

    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "success"
    assert payload["dry_run"] is True
    assert payload["eligible_count"] == 1
    assert payload["entries"][0]["entry_id"] == f"sess_dry:{seq}"
    assert src.exists()
    assert not dst.exists()
    assert ledger.list_moves("sess_dry") == before_moves

    # Non-existent DB path in --dry-run must not even create a file
    missing_db = tmp_path / "does_not_exist.db"
    args_missing = argparse.Namespace(
        subcommand="ledger",
        ledger_command="retry",
        ledger_db=str(missing_db),
        session_id=None,
        latest=False,
        entry_id=None,
        dry_run=True,
        json=True,
        quiet=False,
    )
    with pytest.raises(SystemExit) as exc2:
        handle_ledger_command(args_missing, settings)
    assert exc2.value.code == 0
    payload2 = json.loads(capsys.readouterr().out)
    assert payload2["eligible_count"] == 0
    assert not missing_db.exists()


def test_ledger_retry_session_id_and_idempotency(tmp_path, monkeypatch, capsys):
    """Verify ledger retry executes journaled retry, verifies SHA-256, and is idempotent on second run."""
    from app.core import services
    from app.core.db_conn import clear_connection_cache
    from app.core.moves import VERIFIED

    app_dir = tmp_path / "app_store"
    keys_dir = tmp_path / "keys_store"
    app_dir.mkdir()
    keys_dir.mkdir()
    monkeypatch.setenv("AUTOSORTER_APP_DIR", str(app_dir))
    monkeypatch.setenv("SORTIFY_KEYS_DIR", str(keys_dir))
    clear_connection_cache()

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    src = workspace / "report.txt"
    dst = workspace / "Reports" / "report.txt"
    src.write_text("quarterly report contents", encoding="utf-8")

    try:
        with services.acquire_services() as lease:
            sid = lease.history.start_session(str(workspace))
            seq = lease.history.moves.record_intent(sid, str(src), str(dst))
            lease.history.moves.mark_failed(sid, seq, "PermissionError: locked")

        settings = AppSettings()
        args = argparse.Namespace(
            subcommand="ledger",
            ledger_command="retry",
            ledger_db=None,
            session_id=sid,
            latest=False,
            entry_id=None,
            dry_run=False,
            yes=True,
            json=True,
            quiet=False,
        )

        # First retry succeeds and moves the file
        with pytest.raises(SystemExit) as exc1:
            handle_ledger_command(args, settings)
        assert exc1.value.code == 0
        payload1 = json.loads(capsys.readouterr().out)
        assert payload1["status"] == "success"
        assert payload1["retried_count"] == 1
        assert payload1["verified_count"] == 1
        assert payload1["failed_count"] == 0
        assert not src.exists()
        assert dst.exists()
        assert dst.read_text(encoding="utf-8") == "quarterly report contents"

        with services.acquire_services() as lease:
            moves = lease.history.moves.list_moves(sid)
            assert any(m.state == VERIFIED and m.dst == str(dst) for m in moves)

        # Second retry is idempotent: zero pending failed items and exit code 0
        with pytest.raises(SystemExit) as exc2:
            handle_ledger_command(args, settings)
        assert exc2.value.code == 0
        payload2 = json.loads(capsys.readouterr().out)
        assert payload2["status"] == "success"
        assert payload2["retried_count"] == 0
        assert payload2["verified_count"] == 0
        assert payload2["failed_count"] == 0
    finally:
        for graph in list(services._services.values()):
            graph.worker.stop(stop_embeddings=False)
        services._services.clear()
        clear_connection_cache()


def test_ledger_retry_latest_partial_success_and_total_failure(
    tmp_path, monkeypatch, capsys
):
    """Verify --latest targets only latest failed session and exits 3 on partial success and 1 on total failure."""
    from app.core import services
    from app.core.db_conn import clear_connection_cache

    app_dir = tmp_path / "app_store"
    keys_dir = tmp_path / "keys_store"
    app_dir.mkdir()
    keys_dir.mkdir()
    monkeypatch.setenv("AUTOSORTER_APP_DIR", str(app_dir))
    monkeypatch.setenv("SORTIFY_KEYS_DIR", str(keys_dir))
    clear_connection_cache()

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    old_src = workspace / "old.txt"
    old_dst = workspace / "Archive" / "old.txt"
    old_src.write_text("old file", encoding="utf-8")

    ok_src = workspace / "good.txt"
    ok_dst = workspace / "Docs" / "good.txt"
    ok_src.write_text("good file", encoding="utf-8")

    missing_src = workspace / "missing.txt"
    missing_dst = workspace / "Docs" / "missing.txt"

    try:
        with services.acquire_services() as lease:
            old_sid = lease.history.start_session(str(workspace))
            old_seq = lease.history.moves.record_intent(
                old_sid, str(old_src), str(old_dst)
            )
            lease.history.moves.mark_failed(old_sid, old_seq, "Locked")

            new_sid = lease.history.start_session(str(workspace))
            seq_ok = lease.history.moves.record_intent(
                new_sid, str(ok_src), str(ok_dst)
            )
            lease.history.moves.mark_failed(new_sid, seq_ok, "Locked")
            seq_missing = lease.history.moves.record_intent(
                new_sid, str(missing_src), str(missing_dst)
            )
            lease.history.moves.mark_failed(new_sid, seq_missing, "Missing")

        settings = AppSettings()
        args = argparse.Namespace(
            subcommand="ledger",
            ledger_command="retry",
            ledger_db=None,
            session_id=None,
            latest=True,
            entry_id=None,
            dry_run=False,
            yes=True,
            json=True,
            quiet=False,
        )

        # First run on --latest: 1 verified, 1 failed (missing.txt dead-lettered as MISSING_SOURCE) -> exit 3 (partial_success), old_sid untouched
        with pytest.raises(SystemExit) as exc1:
            handle_ledger_command(args, settings)
        assert exc1.value.code == 3
        payload1 = json.loads(capsys.readouterr().out)
        assert payload1["status"] == "partial_success"
        assert payload1["retried_count"] == 2
        assert payload1["verified_count"] == 1
        assert payload1["failed_count"] == 1
        assert payload1["failed"][0]["failure_code"] == "MISSING_SOURCE"
        assert payload1["failed"][0]["is_dead_letter"] is True
        assert payload1["sessions"] == [new_sid]
        assert ok_dst.exists()
        assert old_src.exists() and not old_dst.exists()

        # Reset dead-lettered missing.txt in new_sid so second run on --latest retries it -> exit 1 (failed)
        args_reset = argparse.Namespace(
            subcommand="ledger",
            ledger_command="retry",
            ledger_db=None,
            session_id=new_sid,
            latest=False,
            entry_id=None,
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

        # Second run on --latest: only missing.txt remains unresolved in new_sid -> exit 1 (failed)
        with pytest.raises(SystemExit) as exc2:
            handle_ledger_command(args, settings)
        assert exc2.value.code == 1
        payload2 = json.loads(capsys.readouterr().out)
        assert payload2["status"] == "failed"
        assert payload2["retried_count"] == 1
        assert payload2["verified_count"] == 0
        assert payload2["failed_count"] == 1

        # Selective --entry-id retry on old_sid's entry succeeds with exit 0
        args_entry = argparse.Namespace(
            subcommand="ledger",
            ledger_command="retry",
            ledger_db=None,
            session_id=None,
            latest=False,
            entry_id=[f"{old_sid}:{old_seq}"],
            dry_run=False,
            yes=True,
            json=True,
            quiet=False,
        )
        with pytest.raises(SystemExit) as exc3:
            handle_ledger_command(args_entry, settings)
        assert exc3.value.code == 0
        payload3 = json.loads(capsys.readouterr().out)
        assert payload3["status"] == "success"
        assert payload3["verified_count"] == 1
        assert old_dst.exists()
    finally:
        for graph in list(services._services.values()):
            graph.worker.stop(stop_embeddings=False)
        services._services.clear()
        clear_connection_cache()
