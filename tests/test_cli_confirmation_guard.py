"""Comprehensive tests for shared CLI confirmation guard, --yes, and --dry-run."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from unittest import mock

import pytest

from smart_autosorter.cli.confirmation import (
    CONFIRMATION_REQUIRED_CODE,
    add_confirmation_args,
    is_non_interactive,
    require_confirmation,
)
from smart_autosorter.cli.ledger_cli import handle_ledger_command
from smart_autosorter.cli.model_cli import handle_model_command
from smart_autosorter.cli.quarantine_cli import handle_quarantine_command
from smart_autosorter.cli.rules_cli import handle_rules_command
from smart_autosorter.cli.undo_cli import execute_undo_command
from smart_autosorter.config import AppSettings
from smart_autosorter.core.moves import MoveLedger
from smart_autosorter.main import apply_global_cli_flags, build_parser


def _forbid_input(*_args, **_kwargs):
    raise AssertionError("input() must never be called in non-interactive mode")


# ---------------------------------------------------------------------------
# 1. Unit tests for smart_autosorter.cli.confirmation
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
            "smart_autosorter.cli.quarantine_cli._resolve_acquire_services",
            return_value=lambda **_: mock_lease,
        ),
        mock.patch(
            "smart_autosorter.cli.quarantine_cli._resolve_quarantine_service_cls",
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
            "smart_autosorter.cli.quarantine_cli._resolve_acquire_services",
            return_value=lambda **_: mock_lease,
        ),
        mock.patch(
            "smart_autosorter.cli.quarantine_cli._resolve_quarantine_service_cls",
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
        mock.patch(
            "smart_autosorter.core.session_catalog.can_undo_session", return_value=True
        ),
        mock.patch(
            "smart_autosorter.core.session_catalog.has_remaining_undo_moves",
            return_value=True,
        ),
        mock.patch("smart_autosorter.core.pipeline.SortPipeline") as mock_pipeline_cls,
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
        "smart_autosorter.cli.model_cli._resolve_downloader_attr",
        side_effect=_fake_resolver,
    ):
        # --dry-run JSON
        args_dry = parser.parse_args(["model", "remove", "--dry-run", "--json"])
        with pytest.raises(SystemExit) as exc:
            handle_model_command(args_dry, AppSettings())
        assert exc.value.code == 0
        dry_payload = json.loads(capsys.readouterr().out)
        assert dry_payload["dry_run"] is True
        assert dry_payload["removed"] is False
        assert dry_payload["size_bytes"] == 5 * 1024 * 1024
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
    assert rm_dry_data["dry_run"] is True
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
    assert dis_dry_data["dry_run"] is True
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
