"""Comprehensive tests for shared CLI confirmation guard, --yes, and --dry-run."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from unittest import mock

import pytest

from app.cli.confirmation import (
    CONFIRMATION_REQUIRED_CODE,
    add_confirmation_args,
    is_non_interactive,
    require_confirmation,
)
from app.cli.ledger_cli import handle_ledger_command
from app.cli.model_cli import handle_model_command
from app.cli.quarantine_cli import handle_quarantine_command
from app.cli.rules_cli import handle_rules_command
from app.cli.undo_cli import execute_undo_command
from app.config import AppSettings
from app.core.moves import MoveLedger
from app.main import apply_global_cli_flags, build_parser


def _forbid_input(*_args, **_kwargs):
    raise AssertionError("input() must never be called in non-interactive mode")


# ---------------------------------------------------------------------------
# 1. Unit tests for app.cli.confirmation
# ---------------------------------------------------------------------------


def test_is_non_interactive_signals(monkeypatch):
    """Detect non-interactive mode from settings, args, env, --json, and non-TTY stdin."""
    monkeypatch.delenv("NON_INTERACTIVE", raising=False)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)

    settings = AppSettings()
    args = argparse.Namespace(json=False)
    assert is_non_interactive(args=args, settings=settings) is False

    # settings._non_interactive
    object.__setattr__(settings, "_non_interactive", True)
    assert is_non_interactive(args=args, settings=settings) is True
    object.__setattr__(settings, "_non_interactive", False)

    # args.non_interactive
    assert (
        is_non_interactive(
            args=argparse.Namespace(non_interactive=True, json=False),
            settings=settings,
        )
        is True
    )

    # NON_INTERACTIVE env var
    for val in ("1", "true", "YES", "on"):
        monkeypatch.setenv("NON_INTERACTIVE", val)
        assert is_non_interactive(args=args, settings=settings) is True
    monkeypatch.setenv("NON_INTERACTIVE", "0")
    assert is_non_interactive(args=args, settings=settings) is False
    monkeypatch.delenv("NON_INTERACTIVE", raising=False)

    # --json flag / is_json parameter
    assert is_non_interactive(args=args, settings=settings, is_json=True) is True
    assert (
        is_non_interactive(args=argparse.Namespace(json=True), settings=settings)
        is True
    )

    # non-TTY stdin
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    assert is_non_interactive(args=args, settings=settings) is True


def test_add_confirmation_args_registers_yes_and_dry_run():
    """add_confirmation_args registers -y/--yes and --dry-run consistently."""
    parser = argparse.ArgumentParser()
    add_confirmation_args(parser)

    default_ns = parser.parse_args([])
    assert default_ns.yes is False
    assert default_ns.dry_run is False

    short_ns = parser.parse_args(["-y", "--dry-run"])
    assert short_ns.yes is True
    assert short_ns.dry_run is True

    long_ns = parser.parse_args(["--yes"])
    assert long_ns.yes is True
    assert long_ns.dry_run is False


def test_require_confirmation_behaviors(monkeypatch, capsys):
    """require_confirmation handles confirmed, non-interactive, TTY yes/no/Enter/EOF."""
    monkeypatch.delenv("NON_INTERACTIVE", raising=False)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    settings = AppSettings()

    # Confirmed bypasses prompt even in non-interactive mode
    monkeypatch.setattr("builtins.input", _forbid_input)
    require_confirmation(
        "Proceed? [y/N]: ",
        args=argparse.Namespace(yes=True, non_interactive=True, json=True),
        settings=settings,
    )

    # Non-interactive JSON mode emits CONFIRMATION_REQUIRED with exit 2
    with pytest.raises(SystemExit) as exc:
        require_confirmation(
            "Proceed? [y/N]: ",
            args=argparse.Namespace(yes=False, non_interactive=False, json=True),
            settings=settings,
            hint="Use --yes.",
        )
    assert exc.value.code == 2
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "error"
    assert payload["error_code"] == CONFIRMATION_REQUIRED_CODE
    assert payload["hint"] == "Use --yes."

    # Interactive TTY: empty Enter cancels with exit 1
    monkeypatch.setattr("builtins.input", lambda _: "")
    with pytest.raises(SystemExit) as exc:
        require_confirmation(
            "Proceed? [y/N]: ",
            args=argparse.Namespace(yes=False, json=False),
            settings=settings,
            preview_lines=["Item A"],
            cancel_message="Cancelled by user.",
        )
    assert exc.value.code == 1
    err = capsys.readouterr().err
    assert "Item A" in err
    assert "Cancelled by user." in err

    # Interactive TTY: 'y' succeeds
    monkeypatch.setattr("builtins.input", lambda _: "y")
    require_confirmation(
        "Proceed? [y/N]: ",
        args=argparse.Namespace(yes=False, json=False),
        settings=settings,
    )


# ---------------------------------------------------------------------------
# 2. ledger purge
# ---------------------------------------------------------------------------


def _seed_ledger(tmp_path: Path) -> tuple[str, MoveLedger]:
    db_path = str(tmp_path / "ledger.db")
    ledger = MoveLedger(db_path=db_path, auto_init=True)
    seq1 = ledger.record_intent("sess_1", "/src/a.txt", "/dst/a.txt", "hash1", 10)
    ledger.mark_done("sess_1", seq1, "/dst/a.txt")
    ledger.mark_verified("sess_1", seq1)
    seq2 = ledger.record_intent("sess_1", "/src/b.txt", "/dst/b.txt", "hash2", 20)
    ledger.mark_failed("sess_1", seq2, "ERR_IO: disk full")
    seq3 = ledger.record_intent("sess_2", "/src/c.txt", "/dst/c.txt", "hash3", 30)
    ledger.mark_failed("sess_2", seq3, "ABORTED: user cancelled")
    return db_path, ledger


@pytest.mark.parametrize(
    "extra_flags,env_val",
    [
        (["--non-interactive"], None),
        (["--json"], None),
        ([], "1"),
    ],
)
def test_ledger_purge_non_interactive_blocks_without_input(
    tmp_path, monkeypatch, capsys, extra_flags, env_val
):
    """ledger purge (even with --completed) exits 2 without calling input() when non-interactive."""
    db_path, ledger = _seed_ledger(tmp_path)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr("builtins.input", _forbid_input)
    if env_val is not None:
        monkeypatch.setenv("NON_INTERACTIVE", env_val)
    else:
        monkeypatch.delenv("NON_INTERACTIVE", raising=False)

    parser = build_parser()
    args = parser.parse_args(
        ["ledger", "purge", "--ledger-db", db_path, "--completed", *extra_flags]
    )
    settings = AppSettings()
    apply_global_cli_flags(settings, args)

    with pytest.raises(SystemExit) as exc:
        handle_ledger_command(args, settings)
    assert exc.value.code == 2
    captured = capsys.readouterr()
    if "--json" in extra_flags:
        data = json.loads(captured.out)
        assert data["error_code"] == CONFIRMATION_REQUIRED_CODE
        assert "--yes" in data["hint"]
    else:
        assert CONFIRMATION_REQUIRED_CODE in captured.err
    # Zero records deleted
    assert ledger.count_purge_completed() == 1


def test_ledger_purge_dry_run_interactive_and_force_compat(
    tmp_path, monkeypatch, capsys
):
    """ledger purge supports --dry-run, TTY cancel/confirm, --yes, and --force compatibility."""
    db_path, ledger = _seed_ledger(tmp_path)
    monkeypatch.delenv("NON_INTERACTIVE", raising=False)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    parser = build_parser()
    settings = AppSettings()

    # --dry-run JSON
    args_dry = parser.parse_args(
        ["ledger", "purge", "--ledger-db", db_path, "--dry-run", "--json"]
    )
    with pytest.raises(SystemExit) as exc:
        handle_ledger_command(args_dry, settings)
    assert exc.value.code == 0
    dry_data = json.loads(capsys.readouterr().out)
    assert dry_data["dry_run"] is True
    assert dry_data["matching_count"] == 3
    assert ledger.count_purge_all() == 3

    # Interactive cancel (empty Enter)
    monkeypatch.setattr("builtins.input", lambda _: "")
    args_cancel = parser.parse_args(
        ["ledger", "purge", "--ledger-db", db_path, "--completed"]
    )
    with pytest.raises(SystemExit) as exc:
        handle_ledger_command(args_cancel, settings)
    assert exc.value.code == 1
    assert ledger.count_purge_completed() == 1

    # --force backward compatibility bypasses confirmation
    monkeypatch.setattr("builtins.input", _forbid_input)
    args_force = parser.parse_args(
        [
            "ledger",
            "purge",
            "--ledger-db",
            db_path,
            "--completed",
            "--force",
            "--non-interactive",
            "--json",
        ]
    )
    apply_global_cli_flags(settings, args_force)
    with pytest.raises(SystemExit) as exc:
        handle_ledger_command(args_force, settings)
    assert exc.value.code == 0
    assert ledger.count_purge_completed() == 0
    assert ledger.count_purge_failed() == 2


# ---------------------------------------------------------------------------
# 3. quarantine dismiss --trash
# ---------------------------------------------------------------------------


def _make_quarantine_mocks():
    mock_db = mock.MagicMock()
    mock_db.get_quarantine_record.return_value = {
        "job_id": "job_123",
        "status": "QUARANTINED",
        "original_filepath": "/ws/secret.pdf",
        "staged_filepath": "/vault/job_123_secret.pdf",
    }
    mock_lease = mock.MagicMock()
    mock_lease.db = mock_db
    mock_svc = mock.MagicMock()
    mock_svc.preview_dismiss_quarantine_batch.return_value = [
        {
            "job_id": "job_123",
            "status": "QUARANTINED",
            "disposition": "trash",
            "original_filepath": "/ws/secret.pdf",
            "staged_filepath": "/vault/job_123_secret.pdf",
        }
    ]
    mock_svc.dismiss_quarantine_batch.return_value = [
        {"job_id": "job_123", "status": "DISMISSED", "trashed_path": "/trash/secret"}
    ]
    return mock_db, mock_lease, mock_svc


@pytest.mark.parametrize(
    "extra_flags,env_val",
    [
        (["--non-interactive"], None),
        (["--json"], None),
        ([], "1"),
    ],
)
def test_quarantine_dismiss_trash_non_interactive_blocks(
    monkeypatch, capsys, extra_flags, env_val
):
    """quarantine dismiss --trash respects --non-interactive, NON_INTERACTIVE, and --json on a TTY."""
    _, mock_lease, mock_svc = _make_quarantine_mocks()
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr("builtins.input", _forbid_input)
    if env_val is not None:
        monkeypatch.setenv("NON_INTERACTIVE", env_val)
    else:
        monkeypatch.delenv("NON_INTERACTIVE", raising=False)

    parser = build_parser()
    args = parser.parse_args(
        ["quarantine", "dismiss", "job_123", "--trash", *extra_flags]
    )
    settings = AppSettings()
    apply_global_cli_flags(settings, args)

    with (
        mock.patch(
            "app.cli.quarantine_cli._resolve_acquire_services",
            return_value=lambda **_: mock_lease,
        ),
        mock.patch(
            "app.cli.quarantine_cli._resolve_quarantine_service_cls",
            return_value=lambda **_: mock_svc,
        ),
    ):
        with pytest.raises(SystemExit) as exc:
            handle_quarantine_command(args, settings)
    assert exc.value.code == 2
    mock_svc.dismiss_quarantine_batch.assert_not_called()
    captured = capsys.readouterr()
    if "--json" in extra_flags:
        data = json.loads(captured.out)
        assert data["error_code"] == CONFIRMATION_REQUIRED_CODE
    else:
        assert CONFIRMATION_REQUIRED_CODE in captured.err


def test_quarantine_dismiss_dry_run_cancel_and_restore_no_prompt(monkeypatch, capsys):
    """quarantine dismiss supports --dry-run, cancels cleanly via emit_cli_error, and does not prompt for --restore-source."""
    _, mock_lease, mock_svc = _make_quarantine_mocks()
    monkeypatch.delenv("NON_INTERACTIVE", raising=False)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    parser = build_parser()
    settings = AppSettings()

    with (
        mock.patch(
            "app.cli.quarantine_cli._resolve_acquire_services",
            return_value=lambda **_: mock_lease,
        ),
        mock.patch(
            "app.cli.quarantine_cli._resolve_quarantine_service_cls",
            return_value=lambda **_: mock_svc,
        ),
    ):
        # --dry-run JSON
        args_dry = parser.parse_args(
            ["quarantine", "dismiss", "job_123", "--trash", "--dry-run", "--json"]
        )
        with pytest.raises(SystemExit) as exc:
            handle_quarantine_command(args_dry, settings)
        assert exc.value.code == 0
        dry_data = json.loads(capsys.readouterr().out)
        assert dry_data["dry_run"] is True
        assert dry_data["disposition"] == "trash"
        assert dry_data["count"] == 1
        mock_svc.dismiss_quarantine_batch.assert_not_called()

        # Interactive cancel on --trash
        monkeypatch.setattr("builtins.input", lambda _: "n")
        args_cancel = parser.parse_args(["quarantine", "dismiss", "job_123", "--trash"])
        with pytest.raises(SystemExit) as exc:
            handle_quarantine_command(args_cancel, settings)
        assert exc.value.code == 1
        assert "Quarantine dismiss cancelled" in capsys.readouterr().err
        mock_svc.dismiss_quarantine_batch.assert_not_called()

        # --restore-source never prompts even in non-interactive mode
        monkeypatch.setattr("builtins.input", _forbid_input)
        args_restore = parser.parse_args(
            [
                "quarantine",
                "dismiss",
                "job_123",
                "--restore-source",
                "--non-interactive",
            ]
        )
        apply_global_cli_flags(settings, args_restore)
        with pytest.raises(SystemExit) as exc:
            handle_quarantine_command(args_restore, settings)
        assert exc.value.code == 0
        mock_svc.dismiss_quarantine_batch.assert_called_once_with(
            ["job_123"], disposition="restore"
        )


# ---------------------------------------------------------------------------
# 4. undo (bare guard, confirmation, --force isolation)
# ---------------------------------------------------------------------------


def test_bare_undo_exits_with_code_2_and_hint(monkeypatch, capsys):
    """Bare `undo` without action flags exits with code 2 and prints usage hint."""
    parser = build_parser()
    settings = AppSettings()

    for extra in ([], ["--json"]):
        args = parser.parse_args(["undo", *extra])
        with pytest.raises(SystemExit) as exc:
            execute_undo_command(args, settings, list_sessions_fn=lambda: [])
        assert exc.value.code == 2
        captured = capsys.readouterr()
        text = captured.out if "--json" in extra else captured.err
        assert "--latest" in text
        assert "--session-id" in text
        assert "--list" in text
        assert "--dry-run" in text


def test_undo_confirmation_and_force_isolation(monkeypatch, capsys):
    """undo --latest requires confirmation; --force does not bypass confirmation; --yes succeeds."""
    sample_sessions = [
        {
            "session_id": "sess-001",
            "status": "completed",
            "base_dir": "/tmp/ws",
            "step_count": 3,
            "file_count": 3,
            "timestamp": 1700000000.0,
        }
    ]
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.delenv("NON_INTERACTIVE", raising=False)
    parser = build_parser()

    with (
        mock.patch("app.core.session_catalog.can_undo_session", return_value=True),
        mock.patch(
            "app.core.session_catalog.has_remaining_undo_moves", return_value=True
        ),
        mock.patch("app.core.pipeline.SortPipeline") as mock_pipeline_cls,
    ):
        # --non-interactive without --yes (even with --force!) exits 2 without calling input()
        monkeypatch.setattr("builtins.input", _forbid_input)
        args_force = parser.parse_args(
            ["undo", "--latest", "--force", "--non-interactive"]
        )
        settings = AppSettings()
        apply_global_cli_flags(settings, args_force)
        with pytest.raises(SystemExit) as exc:
            execute_undo_command(
                args_force, settings, list_sessions_fn=lambda: sample_sessions
            )
        assert exc.value.code == 2
        assert CONFIRMATION_REQUIRED_CODE in capsys.readouterr().err
        mock_pipeline_cls.assert_not_called()

        # --json on TTY without --yes exits 2 with JSON payload
        args_json = parser.parse_args(["undo", "--latest", "--json"])
        with pytest.raises(SystemExit) as exc:
            execute_undo_command(
                args_json, AppSettings(), list_sessions_fn=lambda: sample_sessions
            )
        assert exc.value.code == 2
        payload = json.loads(capsys.readouterr().out)
        assert payload["error_code"] == CONFIRMATION_REQUIRED_CODE
        mock_pipeline_cls.assert_not_called()

        # Interactive TTY cancel
        monkeypatch.setattr("builtins.input", lambda _: "")
        args_cancel = parser.parse_args(["undo", "--latest"])
        with pytest.raises(SystemExit) as exc:
            execute_undo_command(
                args_cancel, AppSettings(), list_sessions_fn=lambda: sample_sessions
            )
        assert exc.value.code == 1
        mock_pipeline_cls.assert_not_called()

        # --yes with --force passes ignore_missing=True, allow_missing=True to SortPipeline.undo
        fake_res = mock.MagicMock()
        fake_res.moved = ["a"]
        fake_res.trashed = []
        fake_res.summary = {
            "restored": 1,
            "missing_count": 0,
            "session_status": "rolled_back",
        }
        mock_pipeline_cls.return_value.undo.return_value = fake_res

        args_yes = parser.parse_args(["undo", "--latest", "--force", "--yes", "--json"])
        with pytest.raises(SystemExit) as exc:
            execute_undo_command(
                args_yes, AppSettings(), list_sessions_fn=lambda: sample_sessions
            )
        assert exc.value.code == 0
        mock_pipeline_cls.return_value.undo.assert_called_once_with(
            "sess-001",
            ignore_missing=True,
            allow_missing=True,
            selected_step_ids=None,
        )


# ---------------------------------------------------------------------------
# 5. model remove / delete
# ---------------------------------------------------------------------------


def test_model_remove_guards_and_dry_run(tmp_path, monkeypatch, capsys):
    """model remove inspects bundle, supports --dry-run, blocks non-interactive, and prompts on TTY."""
    fake_bundle = {
        "model_dir": str(tmp_path / "model"),
        "size_bytes": 5 * 1024 * 1024,
        "disk_bundle_status": "valid",
        "files": {"model.onnx": {"exists": True, "size_bytes": 5 * 1024 * 1024}},
    }
    mock_remove = mock.MagicMock(
        return_value={
            "removed": True,
            "model_dir": fake_bundle["model_dir"],
            "freed_bytes": fake_bundle["size_bytes"],
        }
    )
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.delenv("NON_INTERACTIVE", raising=False)
    parser = build_parser()

    def _fake_resolver(name: str):
        if name == "inspect_local_model_bundle":
            return lambda model_dir=None: fake_bundle
        if name == "remove_local_model_bundle":
            return mock_remove
        raise AssertionError(f"Unexpected downloader attr: {name}")

    with mock.patch(
        "app.cli.model_cli._resolve_downloader_attr", side_effect=_fake_resolver
    ):
        # --dry-run JSON
        args_dry = parser.parse_args(["model", "remove", "--dry-run", "--json"])
        with pytest.raises(SystemExit) as exc:
            handle_model_command(args_dry, AppSettings())
        assert exc.value.code == 0
        dry_payload = json.loads(capsys.readouterr().out)
        assert dry_payload["status"] == "success"
        assert dry_payload["dry_run"] is True
        assert dry_payload["removed"] is False
        assert dry_payload["size_bytes"] == 5 * 1024 * 1024
        assert dry_payload["freed_bytes"] == 0
        assert dry_payload["estimated_freed_bytes"] == 5 * 1024 * 1024
        mock_remove.assert_not_called()

        # --non-interactive without --yes exits 2 without input()
        monkeypatch.setattr("builtins.input", _forbid_input)
        args_ni = parser.parse_args(["model", "remove", "--non-interactive"])
        settings = AppSettings()
        apply_global_cli_flags(settings, args_ni)
        with pytest.raises(SystemExit) as exc:
            handle_model_command(args_ni, settings)
        assert exc.value.code == 2
        assert CONFIRMATION_REQUIRED_CODE in capsys.readouterr().err
        mock_remove.assert_not_called()

        # Interactive TTY cancel shows bundle dir & size and cancels with exit 1
        monkeypatch.setattr("builtins.input", lambda _: "n")
        args_cancel = parser.parse_args(["model", "delete"])
        with pytest.raises(SystemExit) as exc:
            handle_model_command(args_cancel, AppSettings())
        assert exc.value.code == 1
        err = capsys.readouterr().err
        assert fake_bundle["model_dir"] in err
        assert "5.00 MB" in err
        mock_remove.assert_not_called()

        # --yes removes bundle
        args_yes = parser.parse_args(["model", "remove", "-y", "--json"])
        with pytest.raises(SystemExit) as exc:
            handle_model_command(args_yes, AppSettings())
        assert exc.value.code == 0
        mock_remove.assert_called_once()


# ---------------------------------------------------------------------------
# 6. rules remove & rules disable --all
# ---------------------------------------------------------------------------


def test_rules_remove_and_disable_all_guards_and_dry_run(tmp_path, monkeypatch, capsys):
    """rules remove and rules disable --all support --dry-run without flush and require confirmation."""
    settings_path = tmp_path / "settings.json"
    settings = AppSettings(filepath=str(settings_path))
    settings.KEYWORD_RULES = {"invoice": "Finance", "receipt": "Finance"}
    settings.flush()

    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.delenv("NON_INTERACTIVE", raising=False)
    parser = build_parser()

    # 1. rules remove --dry-run (JSON) does not mutate settings or flush
    args_rm_dry = parser.parse_args(
        [
            "rules",
            "remove",
            "invoice",
            "--settings-file",
            str(settings_path),
            "--dry-run",
            "--json",
        ]
    )
    with mock.patch.object(AppSettings, "flush") as mock_flush:
        with pytest.raises(SystemExit) as exc:
            handle_rules_command(args_rm_dry, settings)
    assert exc.value.code == 0
    mock_flush.assert_not_called()
    rm_dry_data = json.loads(capsys.readouterr().out)
    assert rm_dry_data["status"] == "success"
    assert rm_dry_data["dry_run"] is True
    assert rm_dry_data["matched_count"] == 1
    assert len(rm_dry_data["matched"]) == 1
    assert rm_dry_data["removed_count"] == 1
    assert "invoice" in AppSettings(filepath=str(settings_path)).KEYWORD_RULES

    # 2. rules remove --non-interactive without --yes exits 2 without calling input()
    monkeypatch.setattr("builtins.input", _forbid_input)
    args_rm_ni = parser.parse_args(
        [
            "rules",
            "remove",
            "invoice",
            "--settings-file",
            str(settings_path),
            "--non-interactive",
        ]
    )
    ni_settings = AppSettings(filepath=str(settings_path))
    apply_global_cli_flags(ni_settings, args_rm_ni)
    with pytest.raises(SystemExit) as exc:
        handle_rules_command(args_rm_ni, ni_settings)
    assert exc.value.code == 2
    assert CONFIRMATION_REQUIRED_CODE in capsys.readouterr().err
    assert "invoice" in AppSettings(filepath=str(settings_path)).KEYWORD_RULES

    # 3. rules remove interactive cancel (empty Enter) exits 1 and keeps rule
    monkeypatch.setattr("builtins.input", lambda _: "")
    args_rm_cancel = parser.parse_args(
        ["rules", "remove", "invoice", "--settings-file", str(settings_path)]
    )
    with pytest.raises(SystemExit) as exc:
        handle_rules_command(args_rm_cancel, AppSettings(filepath=str(settings_path)))
    assert exc.value.code == 1
    assert "invoice" in AppSettings(filepath=str(settings_path)).KEYWORD_RULES

    # 4. rules disable --all --dry-run does not mutate settings or flush
    args_dis_dry = parser.parse_args(
        [
            "rules",
            "disable",
            "--all",
            "--settings-file",
            str(settings_path),
            "--dry-run",
            "--json",
        ]
    )
    with mock.patch.object(AppSettings, "flush") as mock_flush:
        with pytest.raises(SystemExit) as exc:
            handle_rules_command(args_dis_dry, AppSettings(filepath=str(settings_path)))
    assert exc.value.code == 0
    mock_flush.assert_not_called()
    dis_dry_data = json.loads(capsys.readouterr().out)
    assert dis_dry_data["status"] == "success"
    assert dis_dry_data["dry_run"] is True
    assert dis_dry_data["matched_count"] >= 2
    assert len(dis_dry_data["matched"]) >= 2
    assert dis_dry_data["updated_count"] >= 2
    assert "invoice" in AppSettings(filepath=str(settings_path)).KEYWORD_RULES

    # 5. rules disable --all --json on TTY without --yes exits 2 without calling input()
    monkeypatch.setattr("builtins.input", _forbid_input)
    args_dis_json = parser.parse_args(
        ["rules", "disable", "--all", "--settings-file", str(settings_path), "--json"]
    )
    with pytest.raises(SystemExit) as exc:
        handle_rules_command(args_dis_json, AppSettings(filepath=str(settings_path)))
    assert exc.value.code == 2
    dis_err = json.loads(capsys.readouterr().out)
    assert dis_err["error_code"] == CONFIRMATION_REQUIRED_CODE
    assert "invoice" in AppSettings(filepath=str(settings_path)).KEYWORD_RULES

    # 6. rules disable --all --yes succeeds
    args_dis_yes = parser.parse_args(
        [
            "rules",
            "disable",
            "--all",
            "--settings-file",
            str(settings_path),
            "--yes",
            "--json",
        ]
    )
    with pytest.raises(SystemExit) as exc:
        handle_rules_command(args_dis_yes, AppSettings(filepath=str(settings_path)))
    assert exc.value.code == 0
    reloaded = AppSettings(filepath=str(settings_path))
    assert reloaded.KEYWORD_RULES == {}
    assert "invoice" in reloaded.DISABLED_KEYWORD_RULES


# ---------------------------------------------------------------------------
# 7. Shared dry-run helper, sort confirmation, wildcard rules, union ledger, quarantine preview
# ---------------------------------------------------------------------------


def test_build_dry_run_payload_standardizes_status_and_flag():
    """build_dry_run_payload emits canonical status and dry_run=True across outcomes."""
    from app.cli.dry_run import build_dry_run_payload

    ok = build_dry_run_payload(matching_count=3)
    assert ok == {"status": "success", "dry_run": True, "matching_count": 3}

    partial = build_dry_run_payload(succeeded_count=2, failed_count=1, count=3)
    assert partial == {"status": "partial_success", "dry_run": True, "count": 3}

    failed = build_dry_run_payload(succeeded_count=0, failed_count=2, count=2)
    assert failed == {"status": "failed", "dry_run": True, "count": 2}


def test_sort_confirmation_guard_yes_non_interactive_tty_and_empty_plan(
    tmp_path, monkeypatch, capsys
):
    """sort requires confirmation when planned actions > 0, skips on empty plan, and accepts --yes."""
    from app.main import handle_sort_command

    app_dir = tmp_path / "app_state"
    monkeypatch.setenv("AUTOSORTER_APP_DIR", str(app_dir))
    monkeypatch.delenv("NON_INTERACTIVE", raising=False)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)

    ws = tmp_path / "workspace"
    ws.mkdir()
    (ws / "invoice_2026.txt").write_text("Quarterly invoice total", encoding="utf-8")

    settings_path = tmp_path / "settings.json"
    seed = AppSettings(filepath=str(settings_path))
    seed.KEYWORD_RULES = {"invoice": "Invoices"}
    seed.flush()

    parser = build_parser()

    # 1. --non-interactive without --yes exits 2 with CONFIRMATION_REQUIRED and moves nothing
    monkeypatch.setattr("builtins.input", _forbid_input)
    dest_dir = tmp_path / "dest_uncreated"
    args_ni = parser.parse_args(
        [
            "sort",
            str(ws),
            "--dest-dir",
            str(dest_dir),
            "--settings-file",
            str(settings_path),
            "--non-interactive",
            "--decline-ai-consent",
        ]
    )
    settings_ni = AppSettings(filepath=str(settings_path))
    apply_global_cli_flags(settings_ni, args_ni)
    with pytest.raises(SystemExit) as exc:
        handle_sort_command(args_ni, settings_ni)
    assert exc.value.code == 2
    assert CONFIRMATION_REQUIRED_CODE in capsys.readouterr().err
    assert (ws / "invoice_2026.txt").exists()
    assert not dest_dir.exists()

    # 2. Interactive TTY decline cancels with exit 1 and leaves file untouched
    monkeypatch.setattr("builtins.input", lambda _: "n")
    args_cancel = parser.parse_args(
        [
            "sort",
            str(ws),
            "--settings-file",
            str(settings_path),
            "--decline-ai-consent",
        ]
    )
    with pytest.raises(SystemExit) as exc:
        handle_sort_command(args_cancel, AppSettings(filepath=str(settings_path)))
    assert exc.value.code == 1
    assert "Sort operation cancelled" in capsys.readouterr().err
    assert (ws / "invoice_2026.txt").exists()

    # 3. --yes succeeds and moves the file
    monkeypatch.setattr("builtins.input", _forbid_input)
    args_yes = parser.parse_args(
        [
            "sort",
            str(ws),
            "--settings-file",
            str(settings_path),
            "--yes",
            "--json",
            "--decline-ai-consent",
        ]
    )
    with pytest.raises(SystemExit) as exc:
        handle_sort_command(args_yes, AppSettings(filepath=str(settings_path)))
    assert exc.value.code == 0
    yes_payload = json.loads(capsys.readouterr().out)
    assert yes_payload["status"] == "success"
    assert yes_payload["moved_count"] == 1
    assert (ws / "Invoices" / "invoice_2026.txt").exists()

    # 4. Empty / zero-action workspace skips prompting even under --non-interactive
    empty_ws = tmp_path / "empty_ws"
    empty_ws.mkdir()
    args_empty = parser.parse_args(
        [
            "sort",
            str(empty_ws),
            "--settings-file",
            str(settings_path),
            "--non-interactive",
            "--json",
            "--decline-ai-consent",
        ]
    )
    settings_empty = AppSettings(filepath=str(settings_path))
    apply_global_cli_flags(settings_empty, args_empty)
    with pytest.raises(SystemExit) as exc:
        handle_sort_command(args_empty, settings_empty)
    assert exc.value.code == 0
    empty_payload = json.loads(capsys.readouterr().out)
    assert empty_payload["status"] == "success"
    assert empty_payload["moved_count"] == 0


def test_rules_disable_wildcard_requires_confirmation(tmp_path, monkeypatch, capsys):
    """rules disable '*' exits 2 with CONFIRMATION_REQUIRED in non-interactive JSON mode."""
    settings_path = tmp_path / "settings.json"
    settings = AppSettings(filepath=str(settings_path))
    settings.KEYWORD_RULES = {"invoice": "Finance", "receipt": "Finance"}
    settings.flush()

    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.delenv("NON_INTERACTIVE", raising=False)
    monkeypatch.setattr("builtins.input", _forbid_input)
    parser = build_parser()

    args_wild = parser.parse_args(
        [
            "rules",
            "disable",
            "*",
            "--settings-file",
            str(settings_path),
            "--non-interactive",
            "--json",
        ]
    )
    ni_settings = AppSettings(filepath=str(settings_path))
    apply_global_cli_flags(ni_settings, args_wild)
    with pytest.raises(SystemExit) as exc:
        handle_rules_command(args_wild, ni_settings)
    assert exc.value.code == 2
    payload = json.loads(capsys.readouterr().out)
    assert payload["error_code"] == CONFIRMATION_REQUIRED_CODE

    # All rules remain active on disk
    reloaded = AppSettings(filepath=str(settings_path))
    assert set(reloaded.KEYWORD_RULES.keys()) == {"invoice", "receipt"}
    assert reloaded.DISABLED_KEYWORD_RULES == {}


def test_ledger_purge_union_filters_dry_run_and_live(tmp_path, monkeypatch, capsys):
    """ledger purge --failed --completed evaluates both filters as a union and reports selected_filters."""
    db_path, ledger = _seed_ledger(tmp_path)
    # _seed_ledger seeds 1 completed (verified), 1 failed (ERR_IO), and 1 aborted (ABORTED)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.delenv("NON_INTERACTIVE", raising=False)
    monkeypatch.setattr("builtins.input", _forbid_input)
    parser = build_parser()
    settings = AppSettings()

    # 1. --completed --aborted union = 1 completed + 1 aborted = 2 (leaves ERR_IO failed intact)
    args_comp_aborted = parser.parse_args(
        [
            "ledger",
            "purge",
            "--ledger-db",
            db_path,
            "--completed",
            "--aborted",
            "--dry-run",
            "--json",
        ]
    )
    with pytest.raises(SystemExit) as exc:
        handle_ledger_command(args_comp_aborted, settings)
    assert exc.value.code == 0
    comp_aborted_data = json.loads(capsys.readouterr().out)
    assert comp_aborted_data["status"] == "success"
    assert comp_aborted_data["dry_run"] is True
    assert comp_aborted_data["matching_count"] == 2
    assert comp_aborted_data["selected_filters"] == ["completed", "aborted"]

    # 2. --failed --completed union = 1 completed + 2 failed (incl. aborted) = 3
    args_dry = parser.parse_args(
        [
            "ledger",
            "purge",
            "--ledger-db",
            db_path,
            "--failed",
            "--completed",
            "--dry-run",
            "--json",
        ]
    )
    with pytest.raises(SystemExit) as exc:
        handle_ledger_command(args_dry, settings)
    assert exc.value.code == 0
    dry_data = json.loads(capsys.readouterr().out)
    assert dry_data["status"] == "success"
    assert dry_data["dry_run"] is True
    assert dry_data["matching_count"] == 3
    assert dry_data["selected_filters"] == ["completed", "failed"]

    # 3. Live purge --failed --completed --yes deletes both sets
    args_live = parser.parse_args(
        [
            "ledger",
            "purge",
            "--ledger-db",
            db_path,
            "--failed",
            "--completed",
            "--yes",
            "--json",
        ]
    )
    with pytest.raises(SystemExit) as exc:
        handle_ledger_command(args_live, settings)
    assert exc.value.code == 0
    live_data = json.loads(capsys.readouterr().out)
    assert live_data["status"] == "success"
    assert live_data["purged_count"] == 3
    assert live_data["selected_filters"] == ["completed", "failed"]
    assert ledger.count_purge_all() == 0


def test_quarantine_dismiss_dry_run_validates_missing_mixed_and_released(
    tmp_path, monkeypatch, capsys
):
    """quarantine dismiss --dry-run exits 1 for missing/RELEASED IDs and 3 for mixed valid+missing."""
    from app.core.db import Database
    from app.core.db_conn import clear_connection_cache
    from app.core.db_worker import DBWorker
    from app.core.quarantine_interceptor import QuarantineInterceptorService

    db_path = tmp_path / "quarantine_preview.db"
    worker = DBWorker()
    db = Database(db_path, worker)
    try:
        staged_id = "q_staged_1"
        db.stage_quarantine_record(
            job_id=staged_id,
            base_dir=str(tmp_path),
            original_filepath="staged.txt",
            staged_filepath=str(tmp_path / "vault" / "staged.txt"),
            file_hash="hash_staged",
        )
        released_id = "q_released_1"
        db.stage_quarantine_record(
            job_id=released_id,
            base_dir=str(tmp_path),
            original_filepath="released.txt",
            staged_filepath=str(tmp_path / "vault" / "released.txt"),
            file_hash="hash_released",
        )
        db.update_quarantine_status(job_id=released_id, status="RELEASED")

        mock_lease = mock.MagicMock()
        mock_lease.db = db
        real_svc = QuarantineInterceptorService(db=db, runtime_settings=AppSettings())
        parser = build_parser()

        with (
            mock.patch(
                "app.cli.quarantine_cli._resolve_acquire_services",
                return_value=lambda **_: mock_lease,
            ),
            mock.patch(
                "app.cli.quarantine_cli._resolve_quarantine_service_cls",
                return_value=lambda **_: real_svc,
            ),
        ):
            # 1. Missing ID alone -> status "failed", exit 1
            args_missing = parser.parse_args(
                ["quarantine", "dismiss", "nonexistent-id", "--dry-run", "--json"]
            )
            with pytest.raises(SystemExit) as exc:
                handle_quarantine_command(args_missing, AppSettings())
            assert exc.value.code == 1
            missing_data = json.loads(capsys.readouterr().out)
            assert missing_data["status"] == "failed"
            assert missing_data["dry_run"] is True
            assert missing_data["results"][0]["status"] == "FAILED"

            # 2. Mixed valid + missing IDs -> status "partial_success", exit 3
            args_mixed = parser.parse_args(
                [
                    "quarantine",
                    "dismiss",
                    staged_id,
                    "nonexistent-id",
                    "--dry-run",
                    "--json",
                ]
            )
            with pytest.raises(SystemExit) as exc:
                handle_quarantine_command(args_mixed, AppSettings())
            assert exc.value.code == 3
            mixed_data = json.loads(capsys.readouterr().out)
            assert mixed_data["status"] == "partial_success"
            assert mixed_data["dry_run"] is True
            assert [r["status"] for r in mixed_data["results"]] == ["STAGED", "FAILED"]

            # 3. RELEASED ID -> status "failed", exit 1
            args_released = parser.parse_args(
                ["quarantine", "dismiss", released_id, "--dry-run", "--json"]
            )
            with pytest.raises(SystemExit) as exc:
                handle_quarantine_command(args_released, AppSettings())
            assert exc.value.code == 1
            released_data = json.loads(capsys.readouterr().out)
            assert released_data["status"] == "failed"
            assert released_data["dry_run"] is True
            assert "released" in released_data["results"][0]["error"].lower()
    finally:
        worker.stop(stop_embeddings=False)
        clear_connection_cache(only_current_and_inactive=False)


def test_model_remove_dry_run_and_unconfirmed_do_not_scrub_vectors(
    tmp_path, monkeypatch, capsys
):
    """model remove --dry-run and unconfirmed runs must not call Database.scrub_all_vectors."""
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    settings = AppSettings()
    parser = build_parser()
    model_dir = str(tmp_path / "model_bundle")

    fake_bundle = {
        "model_dir": model_dir,
        "size_bytes": 4096,
        "disk_bundle_status": "ready",
        "files": {"model.onnx": 4096},
    }
    scrub_mock = mock.MagicMock()

    with (
        mock.patch(
            "app.cli.model_cli._resolve_downloader_attr",
            side_effect=lambda name: (
                (lambda **_kw: fake_bundle)
                if name == "inspect_local_model_bundle"
                else mock.MagicMock(
                    return_value={
                        "removed": True,
                        "model_dir": model_dir,
                        "freed_bytes": 4096,
                    }
                )
            ),
        ),
        mock.patch("app.core.db.Database.scrub_all_vectors", scrub_mock),
    ):
        # 1. Dry-run exits 0 and must not scrub vectors
        args_dry = parser.parse_args(
            ["model", "remove", "--model-dir", model_dir, "--dry-run", "--json"]
        )
        with pytest.raises(SystemExit) as exc_dry:
            handle_model_command(args_dry, settings)
        assert exc_dry.value.code == 0
        dry_data = json.loads(capsys.readouterr().out)
        assert dry_data["status"] == "success"
        assert dry_data["dry_run"] is True
        assert dry_data["freed_bytes"] == 0
        assert dry_data["estimated_freed_bytes"] == 4096
        scrub_mock.assert_not_called()

        # 2. Unconfirmed non-interactive exits 2 and must not scrub vectors
        args_unconfirmed = parser.parse_args(
            ["model", "remove", "--model-dir", model_dir, "--json"]
        )
        with pytest.raises(SystemExit) as exc_unconfirmed:
            handle_model_command(args_unconfirmed, settings)
        assert exc_unconfirmed.value.code == 2
        unconfirmed_data = json.loads(capsys.readouterr().out)
        assert unconfirmed_data["error_code"] == CONFIRMATION_REQUIRED_CODE
        scrub_mock.assert_not_called()


def test_sort_tui_bypasses_headless_confirmation_guard(tmp_path, monkeypatch):
    """sort --tui launches the TUI before headless sort confirmation is evaluated."""
    from app.main import handle_sort_command

    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    (tmp_path / "doc.txt").write_text("hello", encoding="utf-8")

    parser = build_parser()
    args = parser.parse_args(["sort", str(tmp_path), "--tui"])
    settings = AppSettings()

    launched: list[str | None] = []

    def fake_launch_tui(_args, _settings, initial_dir=None):
        launched.append(initial_dir)
        raise SystemExit(0)

    monkeypatch.setattr("app.main._maybe_launch_tui", fake_launch_tui)
    monkeypatch.setattr(
        "app.cli.confirmation.require_confirmation",
        lambda *_a, **_kw: (_ for _ in ()).throw(
            AssertionError("require_confirmation must not run for sort --tui")
        ),
    )

    with pytest.raises(SystemExit) as exc:
        handle_sort_command(args, settings)
    assert exc.value.code == 0
    assert launched == [str(tmp_path.resolve())]


# ---------------------------------------------------------------------------
# 8. Six file-moving CLI commands: drop, quarantine release, review approve/move,
#    ledger reconcile, ledger retry (+ --reset-dead-letter)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "argv",
    [
        ["drop", "/tmp/sample.txt", "-y", "--dry-run"],
        ["quarantine", "release", "job_1", "--yes", "--dry-run"],
        ["review", "approve", "1", "-y", "--dry-run"],
        ["review", "move", "1", "--folder", "Archive", "--yes", "--dry-run"],
        ["ledger", "reconcile", "-y", "--dry-run"],
        ["ledger", "retry", "--yes", "--dry-run"],
    ],
)
def test_six_file_moving_commands_accept_yes_and_dry_run_flags(argv):
    """All six file-moving CLI commands register -y/--yes and --dry-run via add_confirmation_args."""
    parser = build_parser()
    ns = parser.parse_args(argv)
    assert ns.yes is True
    assert ns.dry_run is True


def test_drop_confirmation_guard_dry_run_block_cancel_yes_and_empty(
    tmp_path, monkeypatch, capsys
):
    """drop enforces --dry-run, non-interactive exit 2, interactive decline exit 1, --yes, and skips empty plans."""
    from app.main import handle_drop_command

    app_dir = tmp_path / "app_state"
    monkeypatch.setenv("AUTOSORTER_APP_DIR", str(app_dir))
    monkeypatch.delenv("NON_INTERACTIVE", raising=False)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)

    ws = tmp_path / "drop_ws"
    ws.mkdir()
    doc = ws / "invoice_q4.txt"
    doc.write_text("Quarterly invoice statement", encoding="utf-8")

    dest = tmp_path / "drop_dest"
    dest.mkdir()

    settings_path = tmp_path / "settings.json"
    seed = AppSettings(filepath=str(settings_path))
    seed.KEYWORD_RULES = {"invoice": "Invoices"}
    seed.flush()

    parser = build_parser()

    # 1. --dry-run JSON leaves file untouched and exits 0
    monkeypatch.setattr("builtins.input", _forbid_input)
    args_dry = parser.parse_args(
        [
            "drop",
            str(doc),
            "--dest-dir",
            str(dest),
            "--settings-file",
            str(settings_path),
            "--dry-run",
            "--json",
            "--decline-ai-consent",
        ]
    )
    with pytest.raises(SystemExit) as exc:
        handle_drop_command(args_dry, AppSettings(filepath=str(settings_path)))
    assert exc.value.code == 0
    dry_payload = json.loads(capsys.readouterr().out)
    assert dry_payload["dry_run"] is True
    assert dry_payload["would_move_count"] == 1
    assert doc.exists()

    # 2. --non-interactive without --yes exits 2 with CONFIRMATION_REQUIRED and moves nothing
    args_ni = parser.parse_args(
        [
            "drop",
            str(doc),
            "--dest-dir",
            str(dest),
            "--settings-file",
            str(settings_path),
            "--non-interactive",
            "--decline-ai-consent",
        ]
    )
    settings_ni = AppSettings(filepath=str(settings_path))
    apply_global_cli_flags(settings_ni, args_ni)
    with pytest.raises(SystemExit) as exc:
        handle_drop_command(args_ni, settings_ni)
    assert exc.value.code == 2
    assert CONFIRMATION_REQUIRED_CODE in capsys.readouterr().err
    assert doc.exists()

    # 3. Interactive TTY decline exits 1 and leaves file untouched
    monkeypatch.setattr("builtins.input", lambda _: "n")
    args_cancel = parser.parse_args(
        [
            "drop",
            str(doc),
            "--dest-dir",
            str(dest),
            "--settings-file",
            str(settings_path),
            "--decline-ai-consent",
        ]
    )
    with pytest.raises(SystemExit) as exc:
        handle_drop_command(args_cancel, AppSettings(filepath=str(settings_path)))
    assert exc.value.code == 1
    assert "Drop operation cancelled" in capsys.readouterr().err
    assert doc.exists()

    # 4. --yes executes drop move and exits 0
    monkeypatch.setattr("builtins.input", _forbid_input)
    args_yes = parser.parse_args(
        [
            "drop",
            str(doc),
            "--dest-dir",
            str(dest),
            "--settings-file",
            str(settings_path),
            "--yes",
            "--json",
            "--decline-ai-consent",
        ]
    )
    with pytest.raises(SystemExit) as exc:
        handle_drop_command(args_yes, AppSettings(filepath=str(settings_path)))
    assert exc.value.code == 0
    live_payload = json.loads(capsys.readouterr().out)
    assert live_payload["status"] == "success"
    assert live_payload["moved_count"] == 1
    assert not doc.exists()
    assert (dest / "Invoices" / "invoice_q4.txt").is_file()

    # 5. Empty directory (0 planned actions) skips confirmation even in non-interactive mode
    empty_dir = tmp_path / "empty_drop"
    empty_dir.mkdir()
    args_empty = parser.parse_args(
        [
            "drop",
            str(empty_dir),
            "--settings-file",
            str(settings_path),
            "--non-interactive",
            "--json",
            "--decline-ai-consent",
        ]
    )
    settings_empty = AppSettings(filepath=str(settings_path))
    apply_global_cli_flags(settings_empty, args_empty)
    with pytest.raises(SystemExit) as exc:
        handle_drop_command(args_empty, settings_empty)
    assert exc.value.code == 0
    empty_payload = json.loads(capsys.readouterr().out)
    assert empty_payload["moved_count"] == 0


def test_quarantine_release_confirmation_guard_and_dry_run(
    tmp_path, monkeypatch, capsys
):
    """quarantine release supports --dry-run, blocks non-interactive without --yes, handles TTY cancel, and executes with --yes."""
    from app.core.quarantine_interceptor import QuarantineInterceptorService
    from app.core.services import acquire_services

    monkeypatch.delenv("NON_INTERACTIVE", raising=False)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)

    ws = tmp_path / "q_ws"
    ws.mkdir()
    src = ws / "report_draft.txt"
    src.write_text("Quarterly report draft", encoding="utf-8")

    db_path = tmp_path / "quarantine.db"
    lease = acquire_services(db_path=str(db_path))
    try:
        db = lease.db
        service = QuarantineInterceptorService(db=db)
        staged_info = service.stage_incoming_file(
            source_path=str(src), base_dir=str(ws)
        )
        job_id = staged_info["job_id"]
        rec_initial = db.get_quarantine_record(job_id)
        assert rec_initial is not None
        initial_status = rec_initial["status"]
        staged_path = Path(rec_initial["staged_filepath"])
        assert staged_path.is_file()

        release_dest = ws / "Released"
        release_dest.mkdir()

        parser = build_parser()
        settings = AppSettings()

        # 1. --dry-run JSON previews destination without moving file or updating DB
        monkeypatch.setattr("builtins.input", _forbid_input)
        args_dry = parser.parse_args(
            [
                "quarantine",
                "release",
                job_id,
                "--dest-dir",
                str(release_dest),
                "--db-path",
                str(db_path),
                "--dry-run",
                "--json",
            ]
        )
        with pytest.raises(SystemExit) as exc:
            handle_quarantine_command(args_dry, settings)
        assert exc.value.code == 0
        dry_data = json.loads(capsys.readouterr().out)
        assert dry_data["status"] == "success"
        assert dry_data["dry_run"] is True
        assert dry_data["count"] == 1
        assert dry_data["results"][0]["job_id"] == job_id
        assert staged_path.is_file()
        assert not (release_dest / "report_draft.txt").exists()
        rec_after_dry = db.get_quarantine_record(job_id)
        assert rec_after_dry is not None
        assert rec_after_dry["status"] == initial_status

        # 2. --non-interactive without --yes exits 2 with CONFIRMATION_REQUIRED
        args_ni = parser.parse_args(
            [
                "quarantine",
                "release",
                job_id,
                "--dest-dir",
                str(release_dest),
                "--db-path",
                str(db_path),
                "--non-interactive",
            ]
        )
        ni_settings = AppSettings()
        apply_global_cli_flags(ni_settings, args_ni)
        with pytest.raises(SystemExit) as exc:
            handle_quarantine_command(args_ni, ni_settings)
        assert exc.value.code == 2
        assert CONFIRMATION_REQUIRED_CODE in capsys.readouterr().err
        assert staged_path.is_file()
        rec_after_ni = db.get_quarantine_record(job_id)
        assert rec_after_ni is not None
        assert rec_after_ni["status"] == initial_status

        # 3. Interactive TTY decline exits 1 and leaves staged file untouched
        monkeypatch.setattr("builtins.input", lambda _: "n")
        args_cancel = parser.parse_args(
            [
                "quarantine",
                "release",
                job_id,
                "--dest-dir",
                str(release_dest),
                "--db-path",
                str(db_path),
            ]
        )
        with pytest.raises(SystemExit) as exc:
            handle_quarantine_command(args_cancel, settings)
        assert exc.value.code == 1
        assert "Quarantine release cancelled" in capsys.readouterr().err
        assert staged_path.is_file()

        # 4. --yes releases the file and marks record RELEASED
        monkeypatch.setattr("builtins.input", _forbid_input)
        args_yes = parser.parse_args(
            [
                "quarantine",
                "release",
                job_id,
                "--dest-dir",
                str(release_dest),
                "--db-path",
                str(db_path),
                "--yes",
                "--json",
            ]
        )
        with pytest.raises(SystemExit) as exc:
            handle_quarantine_command(args_yes, settings)
        assert exc.value.code == 0
        live_data = json.loads(capsys.readouterr().out)
        assert live_data["status"] == "success"
        assert (release_dest / "report_draft.txt").is_file()
        rec_after_yes = db.get_quarantine_record(job_id)
        assert rec_after_yes is not None
        assert rec_after_yes["status"] == "RELEASED"

        # 5. Re-running on already-RELEASED item (0 eligible mutations) skips confirmation
        args_noop = parser.parse_args(
            [
                "quarantine",
                "release",
                job_id,
                "--dest-dir",
                str(release_dest),
                "--db-path",
                str(db_path),
                "--non-interactive",
                "--json",
            ]
        )
        noop_settings = AppSettings()
        apply_global_cli_flags(noop_settings, args_noop)
        with pytest.raises(SystemExit) as exc:
            handle_quarantine_command(args_noop, noop_settings)
        assert exc.value.code == 0
    finally:
        lease.close()


def test_review_approve_and_move_confirmation_guards_and_dry_run(
    tmp_path, monkeypatch, capsys
):
    """review approve and review move enforce --dry-run, non-interactive exit 2, TTY decline exit 1, and --yes."""
    from app.cli.review_cli import handle_review_command
    from app.core.pipeline import compute_review_file_hash
    from app.core.services import acquire_services

    monkeypatch.setenv("AUTOSORTER_APP_DIR", str(tmp_path / "app_state"))
    monkeypatch.delenv("NON_INTERACTIVE", raising=False)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)

    ws = tmp_path / "review_ws"
    ws.mkdir()
    f_approve = ws / "approve_doc.txt"
    f_approve.write_text("Approve target content", encoding="utf-8")
    f_move = ws / "move_doc.txt"
    f_move.write_text("Move target content", encoding="utf-8")

    db_path = tmp_path / "review_guard.db"
    lease = acquire_services(db_path=str(db_path))
    try:
        it_approve, _ = lease.db.upsert_review_queue_item(
            str(ws),
            "approve_doc.txt",
            compute_review_file_hash(str(f_approve)),
            suggested_folder="Finance",
            ambiguity_reason="low_similarity_outlier",
            confidence=0.4,
        )
        it_move, _ = lease.db.upsert_review_queue_item(
            str(ws),
            "move_doc.txt",
            compute_review_file_hash(str(f_move)),
            suggested_folder=None,
            ambiguity_reason="low_cohesion_cluster",
            confidence=0.2,
        )
    finally:
        lease.close()

    parser = build_parser()
    settings = AppSettings(filepath=str(tmp_path / "settings.json"))

    for subcmd, item_id, extra_args, expected_folder, src_file in [
        ("approve", it_approve["id"], [], "Finance", f_approve),
        ("move", it_move["id"], ["--folder", "Legal"], "Legal", f_move),
    ]:
        # 1. --dry-run JSON leaves file in place and exits 0
        monkeypatch.setattr("builtins.input", _forbid_input)
        args_dry = parser.parse_args(
            [
                "review",
                subcmd,
                str(item_id),
                *extra_args,
                "--db-path",
                str(db_path),
                "--dry-run",
                "--json",
            ]
        )
        with pytest.raises(SystemExit) as exc:
            handle_review_command(args_dry, settings)
        assert exc.value.code == 0
        dry_payload = json.loads(capsys.readouterr().out)
        assert dry_payload["status"] == "success"
        assert dry_payload["dry_run"] is True
        assert dry_payload["destination_folder"] == expected_folder
        assert src_file.is_file()
        assert not (ws / expected_folder / src_file.name).exists()

        # 2. --non-interactive without --yes exits 2 with CONFIRMATION_REQUIRED
        args_ni = parser.parse_args(
            [
                "review",
                subcmd,
                str(item_id),
                *extra_args,
                "--db-path",
                str(db_path),
                "--non-interactive",
            ]
        )
        ni_settings = AppSettings(filepath=str(tmp_path / "settings.json"))
        apply_global_cli_flags(ni_settings, args_ni)
        with pytest.raises(SystemExit) as exc:
            handle_review_command(args_ni, ni_settings)
        assert exc.value.code == 2
        assert CONFIRMATION_REQUIRED_CODE in capsys.readouterr().err
        assert src_file.is_file()

        # 3. Interactive TTY decline exits 1 and leaves file untouched
        monkeypatch.setattr("builtins.input", lambda _: "n")
        args_cancel = parser.parse_args(
            [
                "review",
                subcmd,
                str(item_id),
                *extra_args,
                "--db-path",
                str(db_path),
            ]
        )
        with pytest.raises(SystemExit) as exc:
            handle_review_command(args_cancel, settings)
        assert exc.value.code == 1
        assert "Review move cancelled" in capsys.readouterr().err
        assert src_file.is_file()

        # 4. --yes executes move and exits 0
        monkeypatch.setattr("builtins.input", _forbid_input)
        args_yes = parser.parse_args(
            [
                "review",
                subcmd,
                str(item_id),
                *extra_args,
                "--db-path",
                str(db_path),
                "--yes",
                "--json",
            ]
        )
        with pytest.raises(SystemExit) as exc:
            handle_review_command(args_yes, settings)
        assert exc.value.code == 0
        live_payload = json.loads(capsys.readouterr().out)
        assert live_payload["status"] == "approved"
        assert live_payload["destination_folder"] == expected_folder
        assert not src_file.exists()
        assert (ws / expected_folder / src_file.name).is_file()


def test_ledger_reconcile_confirmation_guard_and_dry_run(tmp_path, monkeypatch, capsys):
    """ledger reconcile classifies actions in --dry-run, enforces confirmation, and skips when 0 incomplete entries exist."""
    monkeypatch.setenv("AUTOSORTER_APP_DIR", str(tmp_path / "app_state"))
    monkeypatch.delenv("NON_INTERACTIVE", raising=False)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)

    ws = tmp_path / "rec_ws"
    ws.mkdir()

    # 1. Pending move already at destination
    dst_only = ws / "dest_only.txt"
    dst_only.write_text("already moved", encoding="utf-8")

    # 2. Displaced restoration (src exists, dst missing, displaced exists)
    src_disp = ws / "src_disp.txt"
    src_disp.write_text("source file", encoding="utf-8")
    dst_disp = ws / "dst_disp.txt"
    displaced_bak = ws / "dst_disp.txt.bak"
    displaced_bak.write_text("original displaced content", encoding="utf-8")

    # 3. Duplicate removal (src and dst both exist with identical content)
    src_dup = ws / "src_dup.txt"
    dst_dup = ws / "dst_dup.txt"
    src_dup.write_text("identical duplicate payload", encoding="utf-8")
    dst_dup.write_text("identical duplicate payload", encoding="utf-8")

    db_path = str(tmp_path / "reconcile_guard.db")
    ledger = MoveLedger(db_path=db_path, auto_init=True)
    ledger.record_intent("sess_rec", str(ws / "src_only.txt"), str(dst_only))
    seq_disp = ledger.record_intent("sess_rec", str(src_disp), str(dst_disp))
    ledger.record_displacement("sess_rec", seq_disp, str(displaced_bak))
    ledger.record_intent("sess_rec", str(src_dup), str(dst_dup))

    parser = build_parser()
    settings = AppSettings()

    # 1. --dry-run JSON classifies all 3 actions without mutating disk or SQLite
    monkeypatch.setattr("builtins.input", _forbid_input)
    args_dry = parser.parse_args(
        ["ledger", "reconcile", "--ledger-db", db_path, "--dry-run", "--json"]
    )
    with pytest.raises(SystemExit) as exc:
        handle_ledger_command(args_dry, settings)
    assert exc.value.code == 0
    dry_data = json.loads(capsys.readouterr().out)
    assert dry_data["status"] == "success"
    assert dry_data["dry_run"] is True
    assert dry_data["reconcilable_count"] == 3
    assert dry_data["pending_moves_count"] == 1
    assert dry_data["displaced_restorations_count"] == 1
    assert dry_data["duplicate_removals_count"] == 1
    assert displaced_bak.exists() and not dst_disp.exists()
    assert dst_dup.exists()
    assert len(ledger.get_pending_entries(include_failed=False)) == 3

    # 2. --non-interactive without --yes exits 2 with CONFIRMATION_REQUIRED
    args_ni = parser.parse_args(
        ["ledger", "reconcile", "--ledger-db", db_path, "--non-interactive"]
    )
    ni_settings = AppSettings()
    apply_global_cli_flags(ni_settings, args_ni)
    with pytest.raises(SystemExit) as exc:
        handle_ledger_command(args_ni, ni_settings)
    assert exc.value.code == 2
    assert CONFIRMATION_REQUIRED_CODE in capsys.readouterr().err
    assert displaced_bak.exists() and not dst_disp.exists()
    assert dst_dup.exists()
    assert len(ledger.get_pending_entries(include_failed=False)) == 3

    # 3. Interactive TTY decline exits 1 and mutates nothing
    monkeypatch.setattr("builtins.input", lambda _: "n")
    args_cancel = parser.parse_args(["ledger", "reconcile", "--ledger-db", db_path])
    with pytest.raises(SystemExit) as exc:
        handle_ledger_command(args_cancel, settings)
    assert exc.value.code == 1
    assert "Ledger reconciliation cancelled" in capsys.readouterr().err
    assert displaced_bak.exists() and dst_dup.exists()

    # 4. --yes executes reconciliation and mutates disk & SQLite
    monkeypatch.setattr("builtins.input", _forbid_input)
    args_yes = parser.parse_args(
        ["ledger", "reconcile", "--ledger-db", db_path, "--yes", "--json"]
    )
    with pytest.raises(SystemExit) as exc:
        handle_ledger_command(args_yes, settings)
    assert exc.value.code == 0
    live_data = json.loads(capsys.readouterr().out)
    assert live_data["status"] == "success"
    assert live_data["reconciled_count"] == 3
    assert dst_disp.is_file() and not displaced_bak.exists()
    assert not dst_dup.exists() and src_dup.is_file()
    assert len(ledger.get_pending_entries(include_failed=False)) == 0

    # 5. Re-running with 0 incomplete entries skips confirmation even in non-interactive mode
    args_noop = parser.parse_args(
        ["ledger", "reconcile", "--ledger-db", db_path, "--non-interactive", "--json"]
    )
    noop_settings = AppSettings()
    apply_global_cli_flags(noop_settings, args_noop)
    with pytest.raises(SystemExit) as exc:
        handle_ledger_command(args_noop, noop_settings)
    assert exc.value.code == 0
    noop_data = json.loads(capsys.readouterr().out)
    assert noop_data["reconciled_count"] == 0


def test_ledger_retry_and_reset_dead_letter_confirmation_guards(
    tmp_path, monkeypatch, capsys
):
    """ledger retry and --reset-dead-letter enforce --dry-run and confirmation, while --dead-letter stays read-only."""
    from app.core import services
    from app.core.db_conn import clear_connection_cache

    app_dir = tmp_path / "app_retry_guard"
    keys_dir = tmp_path / "keys_retry_guard"
    app_dir.mkdir()
    keys_dir.mkdir()
    monkeypatch.setenv("AUTOSORTER_APP_DIR", str(app_dir))
    monkeypatch.setenv("SORTIFY_KEYS_DIR", str(keys_dir))
    monkeypatch.delenv("NON_INTERACTIVE", raising=False)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    clear_connection_cache()

    ws = tmp_path / "retry_ws"
    ws.mkdir()
    src = ws / "retry_doc.txt"
    dst = ws / "Sorted" / "retry_doc.txt"
    src.write_text("retry payload", encoding="utf-8")

    try:
        with services.acquire_services() as lease:
            sid = lease.history.start_session(str(ws))
            seq = lease.history.moves.record_intent(sid, str(src), str(dst))
            lease.history.moves.record_retry_failure(
                sid, seq, error="PermissionError: locked", max_retries=1
            )

        parser = build_parser()
        settings = AppSettings()

        # 1. --dead-letter is read-only and requires NO confirmation even in --non-interactive
        monkeypatch.setattr("builtins.input", _forbid_input)
        args_dl = parser.parse_args(
            ["ledger", "retry", "--dead-letter", "--non-interactive", "--json"]
        )
        dl_settings = AppSettings()
        apply_global_cli_flags(dl_settings, args_dl)
        with pytest.raises(SystemExit) as exc:
            handle_ledger_command(args_dl, dl_settings)
        assert exc.value.code == 0
        dl_data = json.loads(capsys.readouterr().out)
        assert dl_data["dead_letter_count"] == 1

        # 2. --reset-dead-letter --dry-run previews without mutating SQLite
        args_reset_dry = parser.parse_args(
            [
                "ledger",
                "retry",
                "--reset-dead-letter",
                "--session-id",
                sid,
                "--dry-run",
                "--json",
            ]
        )
        with pytest.raises(SystemExit) as exc:
            handle_ledger_command(args_reset_dry, settings)
        assert exc.value.code == 0
        reset_dry_data = json.loads(capsys.readouterr().out)
        assert reset_dry_data["status"] == "success"
        assert reset_dry_data["dry_run"] is True
        assert reset_dry_data["matching_count"] == 1
        assert reset_dry_data["reset_count"] == 1
        # Still dead-lettered in SQLite
        with services.acquire_services() as lease:
            still_dl = [
                e
                for e in lease.history.moves.get_pending_entries(
                    session_id=sid, failed_only=True
                )
                if e.get("is_dead_letter")
            ]
            assert len(still_dl) == 1

        # 3. --reset-dead-letter --non-interactive without --yes exits 2 with CONFIRMATION_REQUIRED
        args_reset_ni = parser.parse_args(
            [
                "ledger",
                "retry",
                "--reset-dead-letter",
                "--session-id",
                sid,
                "--non-interactive",
            ]
        )
        ni_settings = AppSettings()
        apply_global_cli_flags(ni_settings, args_reset_ni)
        with pytest.raises(SystemExit) as exc:
            handle_ledger_command(args_reset_ni, ni_settings)
        assert exc.value.code == 2
        assert CONFIRMATION_REQUIRED_CODE in capsys.readouterr().err

        # 4. --reset-dead-letter interactive TTY decline exits 1
        monkeypatch.setattr("builtins.input", lambda _: "n")
        args_reset_cancel = parser.parse_args(
            ["ledger", "retry", "--reset-dead-letter", "--session-id", sid]
        )
        with pytest.raises(SystemExit) as exc:
            handle_ledger_command(args_reset_cancel, settings)
        assert exc.value.code == 1
        assert "Dead-letter reset cancelled" in capsys.readouterr().err

        # 5. --reset-dead-letter --yes resets the dead-lettered entry
        monkeypatch.setattr("builtins.input", _forbid_input)
        args_reset_yes = parser.parse_args(
            [
                "ledger",
                "retry",
                "--reset-dead-letter",
                "--session-id",
                sid,
                "--yes",
                "--json",
            ]
        )
        with pytest.raises(SystemExit) as exc:
            handle_ledger_command(args_reset_yes, settings)
        assert exc.value.code == 0
        assert json.loads(capsys.readouterr().out)["reset_count"] == 1

        # 6. ledger retry --non-interactive without --yes exits 2 with CONFIRMATION_REQUIRED
        args_retry_ni = parser.parse_args(
            ["ledger", "retry", "--session-id", sid, "--non-interactive"]
        )
        ni_retry_settings = AppSettings()
        apply_global_cli_flags(ni_retry_settings, args_retry_ni)
        with pytest.raises(SystemExit) as exc:
            handle_ledger_command(args_retry_ni, ni_retry_settings)
        assert exc.value.code == 2
        assert CONFIRMATION_REQUIRED_CODE in capsys.readouterr().err
        assert src.is_file() and not dst.exists()

        # 7. ledger retry interactive TTY decline exits 1
        monkeypatch.setattr("builtins.input", lambda _: "n")
        args_retry_cancel = parser.parse_args(["ledger", "retry", "--session-id", sid])
        with pytest.raises(SystemExit) as exc:
            handle_ledger_command(args_retry_cancel, settings)
        assert exc.value.code == 1
        assert "Ledger retry cancelled" in capsys.readouterr().err
        assert src.is_file() and not dst.exists()

        # 8. ledger retry --yes executes the retry move
        monkeypatch.setattr("builtins.input", _forbid_input)
        args_retry_yes = parser.parse_args(
            ["ledger", "retry", "--session-id", sid, "--yes", "--json"]
        )
        with pytest.raises(SystemExit) as exc:
            handle_ledger_command(args_retry_yes, settings)
        assert exc.value.code == 0
        retry_live = json.loads(capsys.readouterr().out)
        assert retry_live["status"] == "success"
        assert retry_live["verified_count"] == 1
        assert not src.exists() and dst.is_file()

        # 9. ledger retry with 0 eligible entries skips confirmation even in --non-interactive
        args_retry_noop = parser.parse_args(
            ["ledger", "retry", "--session-id", sid, "--non-interactive", "--json"]
        )
        noop_retry_settings = AppSettings()
        apply_global_cli_flags(noop_retry_settings, args_retry_noop)
        with pytest.raises(SystemExit) as exc:
            handle_ledger_command(args_retry_noop, noop_retry_settings)
        assert exc.value.code == 0
        assert json.loads(capsys.readouterr().out)["retried_count"] == 0
    finally:
        for graph in list(services._services.values()):
            graph.worker.stop(stop_embeddings=False)
        services._services.clear()
        clear_connection_cache()
