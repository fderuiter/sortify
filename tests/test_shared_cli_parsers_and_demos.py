"""Tests for shared CLI parent parsers, scoped sort overrides, daemon JSON, and executable demos."""

from __future__ import annotations

import argparse
import contextlib
import io
import json
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from app.cli.undo_cli import register_subparser as register_undo_subparser
from app.config import AppSettings
from app.core.sample_corpus import SAMPLE_CORPUS_ITEMS
from app.demo import ensure_demo_workspace
from app.main import (
    _prompt_workspace_selection,
    build_parser,
    handle_config_command,
)
from tests.cli_harness import invoke_cli as _invoke_cli


def test_root_parser_retains_deterministic_defaults() -> None:
    """Top-level invocations without subcommands retain deterministic defaults."""
    parser = build_parser()
    args = parser.parse_args([])

    assert args.subcommand is None
    assert args.json is False
    assert args.quiet is False
    assert args.no_color is False
    assert args.demo is False
    assert args.smoke_test is False
    assert args.daemon is False
    assert args.tui is False
    assert args.interactive is False
    assert args.accept_ai_consent is False
    assert args.decline_ai_consent is False
    assert args.skip_wizard is False
    assert args.non_interactive is False
    assert args.settings_file is None
    assert args.profile is None
    assert args.duplicates is None
    assert args.detect_original_by is None


def test_undo_register_subparser_is_self_contained() -> None:
    """undo_cli.register_subparser registers undo with export/format/ledger-db and global parent flags."""
    root = argparse.ArgumentParser()
    subparsers = root.add_subparsers(dest="subcommand")
    undo_parser = register_undo_subparser(subparsers)

    parsed = root.parse_args(
        [
            "undo",
            "--latest",
            "--export",
            "audit.csv",
            "-f",
            "csv",
            "--ledger-db",
            "/tmp/store.db",
            "--json",
        ]
    )
    assert undo_parser.prog.endswith("undo")
    assert parsed.subcommand == "undo"
    assert parsed.latest is True
    assert parsed.export == "audit.csv"
    assert parsed.format == "csv"
    assert parsed.ledger_db == "/tmp/store.db"
    assert parsed.json is True


@pytest.mark.parametrize(
    ("flag_tokens", "attr", "expected"),
    [
        (["--json"], "json", True),
        (["-q"], "quiet", True),
        (["--no-color"], "no_color", True),
        (["--accept-ai-consent"], "accept_ai_consent", True),
        (["--decline-ai-consent"], "decline_ai_consent", True),
        (["--skip-wizard"], "skip_wizard", True),
        (["--non-interactive"], "non_interactive", True),
        (["--profile", "ops"], "profile", "ops"),
    ],
)
@pytest.mark.parametrize(
    "cmd_tokens",
    [
        ["sort", "/tmp/work"],
        ["scan", "/tmp/work"],
        ["config", "--show"],
        ["daemon", "status", "/tmp/work"],
        ["undo", "--list"],
        ["undo", "--export", "/tmp/audit.json"],
        ["drop", "/tmp/work"],
        ["ledger", "status"],
        ["ledger", "reconcile"],
        ["ledger", "purge", "--completed", "--force"],
        ["ledger", "export"],
        ["quarantine", "list"],
        ["quarantine", "inspect", "job-1"],
        ["quarantine", "process", "job-1"],
        ["quarantine", "release", "job-1"],
        ["quarantine", "dismiss", "job-1"],
        ["model", "status"],
        ["model", "verify"],
        ["model", "remove"],
        ["rules", "list"],
        ["rules", "add", "invoice", "Finance/Invoices"],
        ["rules", "remove", "invoice"],
        ["rules", "enable", "invoice"],
        ["rules", "disable", "invoice"],
        ["rules", "import", "pack.json"],
        ["rules", "export", "out.json"],
    ],
)
def test_global_flags_preserved_before_between_and_after_all_subcommands(
    flag_tokens: list[str],
    attr: str,
    expected: Any,
    cmd_tokens: list[str],
) -> None:
    """Global flags work identically before, between, or after subcommands."""
    parser = build_parser()

    before_ns = parser.parse_args([*flag_tokens, *cmd_tokens])
    assert getattr(before_ns, attr) == expected

    after_ns = parser.parse_args([*cmd_tokens, *flag_tokens])
    assert getattr(after_ns, attr) == expected

    if cmd_tokens[0] in ("daemon", "ledger", "quarantine", "model", "rules"):
        mid_ns = parser.parse_args([cmd_tokens[0], *flag_tokens, *cmd_tokens[1:]])
        assert getattr(mid_ns, attr) == expected


@pytest.mark.parametrize(
    ("flag", "attr"),
    [
        ("--tui", "tui"),
        ("--interactive", "interactive"),
    ],
)
@pytest.mark.parametrize(
    "cmd_tokens",
    [
        ["sort"],
        ["sort", "/tmp/work"],
        ["scan"],
        ["scan", "/tmp/work"],
        ["drop"],
        ["drop", "/tmp/work"],
    ],
)
def test_tui_flags_preserved_before_and_after_interactive_subcommands(
    flag: str,
    attr: str,
    cmd_tokens: list[str],
) -> None:
    """--tui and --interactive work before and after sort, scan, and drop."""
    parser = build_parser()

    before_ns = parser.parse_args([flag, *cmd_tokens])
    assert getattr(before_ns, attr) is True

    after_ns = parser.parse_args([*cmd_tokens, flag])
    assert getattr(after_ns, attr) is True


@pytest.mark.parametrize(
    "subcommand",
    [
        "config",
        "daemon",
        "undo",
        "diagnostics",
        "ledger",
        "model",
        "quarantine",
        "rules",
    ],
)
def test_headless_subcommands_omit_tui_flags_from_help(subcommand: str) -> None:
    """All eight headless subcommands omit --tui and --interactive options from --help."""
    parser = build_parser()
    subparsers_action = next(
        action
        for action in parser._actions
        if isinstance(action, argparse._SubParsersAction)
    )
    subparser = subparsers_action.choices[subcommand]
    assert "--tui" not in subparser._option_string_actions
    assert "--interactive" not in subparser._option_string_actions

    buf = io.StringIO()
    with contextlib.redirect_stdout(buf), pytest.raises(SystemExit) as exc_info:
        parser.parse_args([subcommand, "--help"])
    assert exc_info.value.code == 0
    help_text = buf.getvalue()
    assert "[--tui]" not in help_text
    assert "[--interactive]" not in help_text
    assert not any(
        line.startswith(("  --tui", "  --interactive"))
        for line in help_text.splitlines()
    )


@pytest.mark.parametrize("flag", ["--tui", "--interactive"])
@pytest.mark.parametrize(
    "cmd_tokens",
    [
        ["config", "--show"],
        ["daemon", "status", "/tmp/work"],
        ["undo", "--list"],
        ["diagnostics", "doctor"],
        ["ledger", "status"],
        ["model", "status"],
        ["quarantine", "list"],
        ["rules", "list"],
    ],
)
def test_headless_subcommands_reject_trailing_tui_flags_at_parse_time(
    flag: str,
    cmd_tokens: list[str],
) -> None:
    """Headless subcommands reject trailing --tui and --interactive with exit code 2."""
    parser = build_parser()
    with pytest.raises(SystemExit) as exc_info:
        parser.parse_args([*cmd_tokens, flag])
    assert exc_info.value.code == 2


@pytest.mark.parametrize("flag", ["--tui", "--interactive"])
@pytest.mark.parametrize(
    "cmd_tokens",
    [
        ["config", "--set", "MAX_FOLDERS", "99"],
        ["daemon", "status", "/tmp/work"],
        ["undo", "--latest", "--yes"],
        ["diagnostics", "doctor"],
        ["ledger", "status"],
        ["model", "status"],
        ["quarantine", "dismiss", "job-1"],
        ["rules", "list"],
    ],
)
def test_root_tui_flags_with_headless_subcommands_exit_2_before_dispatch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    flag: str,
    cmd_tokens: list[str],
) -> None:
    """Root-level --tui/--interactive with headless subcommands exits 2 via emit_cli_error before dispatch."""
    app_dir = tmp_path / "app_state"
    keys_dir = tmp_path / "app_keys"
    app_dir.mkdir(parents=True, exist_ok=True)
    settings_path = app_dir / "settings.json"
    settings_path.write_text(
        json.dumps({"MAX_FOLDERS": 12}, indent=2),
        encoding="utf-8",
    )
    before_settings = settings_path.read_text(encoding="utf-8")

    # Plain text mode
    code, _stdout, stderr = _invoke_cli(
        [flag, *cmd_tokens],
        cwd=tmp_path,
        app_dir=app_dir,
        keys_dir=keys_dir,
        monkeypatch=monkeypatch,
    )
    assert code == 2
    assert "TUI_UNSUPPORTED_SUBCOMMAND" in stderr
    assert "Hint:" in stderr
    assert settings_path.read_text(encoding="utf-8") == before_settings

    # Structured JSON mode
    code_json, stdout_json, _stderr_json = _invoke_cli(
        [flag, "--json", *cmd_tokens],
        cwd=tmp_path,
        app_dir=app_dir,
        keys_dir=keys_dir,
        monkeypatch=monkeypatch,
    )
    assert code_json == 2
    payload = json.loads(stdout_json)
    assert payload["status"] == "error"
    assert payload["error_code"] == "TUI_UNSUPPORTED_SUBCOMMAND"
    assert payload.get("hint")
    assert settings_path.read_text(encoding="utf-8") == before_settings


def test_cross_level_consent_mutual_exclusion_exits_2() -> None:
    """Cross-level --accept-ai-consent and --decline-ai-consent remain mutually exclusive."""
    parser = build_parser()
    with pytest.raises(SystemExit) as exc_info:
        parser.parse_args(["--accept-ai-consent", "sort", "--decline-ai-consent"])
    assert exc_info.value.code == 2


def test_json_before_and_after_subcommands_emits_valid_stdout_json(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """--json and consent flags work before or after subcommands (including undo --export)."""
    app_dir = tmp_path / "app_state"
    keys_dir = tmp_path / "app_keys"
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    sample_dir = work_dir / "docs"
    sample_dir.mkdir()
    (sample_dir / "finance_report.txt").write_text(
        "Quarterly finance invoice banking statement and tax summary.",
        encoding="utf-8",
    )
    export_a = tmp_path / "audit_prefix.json"
    export_b = tmp_path / "audit_suffix.json"

    commands: list[tuple[list[str], type[Any]]] = [
        (["--json", "--decline-ai-consent", "scan", str(sample_dir)], dict),
        (["scan", str(sample_dir), "--decline-ai-consent", "--json"], dict),
        (
            ["--json", "--decline-ai-consent", "sort", str(sample_dir), "--dry-run"],
            dict,
        ),
        (
            ["sort", str(sample_dir), "--dry-run", "--decline-ai-consent", "--json"],
            dict,
        ),
        (["--json", "--accept-ai-consent", "config", "--show"], dict),
        (["config", "--show", "--json"], dict),
        (["--json", "undo", "--list"], list),
        (["undo", "--list", "--json"], list),
        (["--json", "undo", "--export", str(export_a)], dict),
        (["undo", "--export", str(export_b), "--json"], dict),
        (["--json", "ledger", "status"], dict),
        (["ledger", "--json", "status"], dict),
        (["ledger", "status", "--json"], dict),
        (["--json", "quarantine", "list"], dict),
        (["quarantine", "--json", "list"], dict),
        (["quarantine", "list", "--json"], dict),
        (["--json", "--non-interactive", "model", "status"], dict),
        (["--json", "rules", "list"], dict),
    ]

    for argv, expected_type in commands:
        code, stdout, stderr = _invoke_cli(
            argv,
            cwd=work_dir,
            app_dir=app_dir,
            keys_dir=keys_dir,
            monkeypatch=monkeypatch,
        )
        assert code == 0, f"argv={argv} exited {code}. stderr={stderr}"
        parsed = json.loads(stdout)
        assert isinstance(parsed, expected_type), f"argv={argv} returned {type(parsed)}"

    assert export_a.is_file()
    assert export_b.is_file()
    saved_settings = json.loads((app_dir / "settings.json").read_text(encoding="utf-8"))
    assert saved_settings["AI_CONSENT_GRANTED"] is True


@pytest.mark.parametrize(
    ("action", "mock_payload"),
    [
        (
            "status",
            {
                "status": "running",
                "pid": 4242,
                "base_dir": "/tmp/watch",
                "uptime_seconds": 12,
                "queue_depth": 0,
                "max_queue_capacity": 1000,
                "active_workers": 1,
                "is_moving": False,
                "active_triage_paths": [],
            },
        ),
        (
            "health",
            {
                "status": "healthy",
                "pid": 4242,
                "queue_depth": 0,
                "queue_full": False,
                "uptime_seconds": 12,
            },
        ),
        (
            "metrics",
            {
                "events_enqueued": 5,
                "events_processed": 5,
                "queue_depth": 0,
                "active_workers": 0,
                "uptime_seconds": 12,
            },
        ),
        ("pause", {"status": "paused", "message": "Daemon triage pipeline paused"}),
        ("resume", {"status": "resumed", "message": "Daemon triage pipeline resumed"}),
        ("stop", {"status": "stopping", "message": "Daemon shutting down"}),
    ],
)
def test_daemon_actions_emit_structured_json_before_and_after_subcommand(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    action: str,
    mock_payload: dict[str, Any],
) -> None:
    """All daemon actions emit structured JSON on stdout when --json is passed."""
    app_dir = tmp_path / "app_state"
    keys_dir = tmp_path / "app_keys"
    watch_dir = tmp_path / "watched"
    watch_dir.mkdir()

    for argv in (
        ["--json", "daemon", action, str(watch_dir)],
        ["daemon", action, str(watch_dir), "--json"],
    ):
        with patch(
            "app.core.ipc.DaemonIPCClient.send_command",
            new=AsyncMock(return_value=dict(mock_payload)),
        ) as mocked_send:
            code, stdout, stderr = _invoke_cli(
                argv,
                cwd=tmp_path,
                app_dir=app_dir,
                keys_dir=keys_dir,
                monkeypatch=monkeypatch,
            )
        assert code == 0, f"argv={argv} failed: {stderr}"
        mocked_send.assert_awaited_once_with(action)
        parsed = json.loads(stdout)
        for key, value in mock_payload.items():
            assert parsed[key] == value


@pytest.mark.parametrize(
    "bad_argv",
    [
        ["config", "--max-folders", "25"],
        ["config", "--conflict-policy", "overwrite"],
        ["config", "--strategy", "default"],
        ["config", "--duplicates", "skip"],
        ["config", "--contextual-renaming"],
        ["config", "--export-report", "out.json"],
        ["--duplicates", "skip", "config", "--show"],
        ["--detect-original-by", "created", "config", "--show"],
        ["undo", "--list", "--max-folders", "25"],
        ["undo", "--latest", "--conflict-policy", "overwrite"],
        ["undo", "--export", "audit.json", "--max-folders", "25"],
        ["--duplicates", "skip", "undo", "--list"],
    ],
)
def test_config_and_undo_reject_transient_sort_flags_and_leave_settings_untouched(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    bad_argv: list[str],
) -> None:
    """config and undo reject transient sort flags and preserve persisted settings."""
    app_dir = tmp_path / "app_state"
    keys_dir = tmp_path / "app_keys"
    app_dir.mkdir(parents=True, exist_ok=True)
    settings_path = app_dir / "settings.json"
    settings_path.write_text(
        json.dumps({"MAX_FOLDERS": 12, "CONFLICT_POLICY": "rename"}, indent=2),
        encoding="utf-8",
    )
    before_bytes = settings_path.read_text(encoding="utf-8")

    code, _stdout, _stderr = _invoke_cli(
        bad_argv,
        cwd=tmp_path,
        app_dir=app_dir,
        keys_dir=keys_dir,
        monkeypatch=monkeypatch,
    )
    assert code == 2
    assert settings_path.read_text(encoding="utf-8") == before_bytes


def test_handle_config_command_never_prints_transient_overrides(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Direct handle_config_command calls ignore unpersisted transient sort attributes."""
    settings_file = tmp_path / "settings.json"
    settings = AppSettings(filepath=str(settings_file))
    assert settings.MAX_FOLDERS == 12

    synthetic_args = argparse.Namespace(
        subcommand="config",
        show=True,
        set=None,
        json=True,
        quiet=False,
        max_folders=25,
        conflict_policy="overwrite",
        accept_ai_consent=False,
        decline_ai_consent=False,
        skip_wizard=False,
        non_interactive=False,
    )
    stdout_buf = io.StringIO()
    monkeypatch.setenv("NON_INTERACTIVE", "0")
    with pytest.raises(SystemExit) as exc_info, contextlib.redirect_stdout(stdout_buf):
        handle_config_command(synthetic_args, settings)
    assert exc_info.value.code == 0
    dumped = json.loads(stdout_buf.getvalue())
    assert dumped["MAX_FOLDERS"] == 12


def test_sort_scan_and_drop_accept_conflict_policy_overwrite(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """sort, scan, and drop accept --conflict-policy overwrite and undo restores overwritten files."""
    app_dir = tmp_path / "app_state"
    keys_dir = tmp_path / "app_keys"

    scan_dir = tmp_path / "scan_inbox"
    scan_dir.mkdir()
    (scan_dir / "finance.txt").write_text(
        "Quarterly finance invoice payment banking summary.",
        encoding="utf-8",
    )
    code_scan, out_scan, err_scan = _invoke_cli(
        [
            "scan",
            str(scan_dir),
            "--conflict-policy",
            "overwrite",
            "--decline-ai-consent",
            "--json",
        ],
        cwd=tmp_path,
        app_dir=app_dir,
        keys_dir=keys_dir,
        monkeypatch=monkeypatch,
    )
    assert code_scan == 0, err_scan
    assert json.loads(out_scan)["files_scanned"] == 1

    code_rule, _, err_rule = _invoke_cli(
        ["rules", "add", "invoice", "Finance", "--json"],
        cwd=tmp_path,
        app_dir=app_dir,
        keys_dir=keys_dir,
        monkeypatch=monkeypatch,
    )
    assert code_rule == 0, err_rule

    sort_src = tmp_path / "sort_src"
    sort_dest = tmp_path / "sort_dest"
    sort_src.mkdir()
    (sort_dest / "Finance").mkdir(parents=True)
    (sort_dest / "Finance" / "bill.txt").write_text("OLD CONTENT", encoding="utf-8")
    (sort_src / "bill.txt").write_text(
        "NEW invoice content for finance review",
        encoding="utf-8",
    )

    code_sort, out_sort, err_sort = _invoke_cli(
        [
            "sort",
            str(sort_src),
            "--yes",
            "--dest-dir",
            str(sort_dest),
            "--conflict-policy",
            "overwrite",
            "--decline-ai-consent",
            "--json",
        ],
        cwd=tmp_path,
        app_dir=app_dir,
        keys_dir=keys_dir,
        monkeypatch=monkeypatch,
    )
    assert code_sort == 0, err_sort
    sort_payload = json.loads(out_sort)
    assert sort_payload["moved_count"] == 1
    assert (
        (sort_dest / "Finance" / "bill.txt")
        .read_text(encoding="utf-8")
        .startswith("NEW invoice")
    )

    code_undo, _, err_undo = _invoke_cli(
        ["undo", "--latest", "--yes", "--json"],
        cwd=tmp_path,
        app_dir=app_dir,
        keys_dir=keys_dir,
        monkeypatch=monkeypatch,
    )
    assert code_undo == 0, err_undo
    assert (sort_dest / "Finance" / "bill.txt").read_text(
        encoding="utf-8"
    ) == "OLD CONTENT"
    assert (sort_src / "bill.txt").exists()

    drop_src = tmp_path / "drop_src"
    drop_dest = tmp_path / "drop_dest"
    drop_src.mkdir()
    (drop_dest / "Finance").mkdir(parents=True)
    (drop_dest / "Finance" / "receipt.txt").write_text("OLD DROP", encoding="utf-8")
    drop_file = drop_src / "receipt.txt"
    drop_file.write_text("UPDATED invoice receipt for finance", encoding="utf-8")

    code_drop, out_drop, err_drop = _invoke_cli(
        [
            "drop",
            str(drop_file),
            "--yes",
            "--dest-dir",
            str(drop_dest),
            "--conflict-policy",
            "overwrite",
            "--decline-ai-consent",
            "--json",
        ],
        cwd=tmp_path,
        app_dir=app_dir,
        keys_dir=keys_dir,
        monkeypatch=monkeypatch,
    )
    assert code_drop == 0, err_drop
    assert json.loads(out_drop)["moved_count"] == 1
    assert (drop_dest / "Finance" / "receipt.txt").read_text(
        encoding="utf-8"
    ) == "UPDATED invoice receipt for finance"


def test_demo_and_preset_demo_seed_execute_undo_and_preserve_user_files(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Seeded demos (--demo, --preset demo, and interactive choice) sort and undo cleanly."""
    app_dir = tmp_path / "app_state"
    keys_dir = tmp_path / "app_keys"
    expected_count = len(SAMPLE_CORPUS_ITEMS)

    scan_cwd = tmp_path / "empty_scan_cwd"
    scan_cwd.mkdir()
    code_scan, out_scan, err_scan = _invoke_cli(
        ["scan", "--preset", "demo", "--decline-ai-consent", "--json"],
        cwd=scan_cwd,
        app_dir=app_dir,
        keys_dir=keys_dir,
        monkeypatch=monkeypatch,
    )
    assert code_scan == 0, err_scan
    scan_data = json.loads(out_scan)
    assert scan_data["files_scanned"] == expected_count
    assert scan_data["files_scanned"] > 0

    demo_cwd = tmp_path / "demo_cwd"
    gitkeep = demo_cwd / "sandbox" / "demo_workspace" / ".gitkeep"
    gitkeep.parent.mkdir(parents=True)
    gitkeep.write_text("", encoding="utf-8")

    code_demo, out_demo, err_demo = _invoke_cli(
        ["--demo", "--decline-ai-consent"],
        cwd=demo_cwd,
        app_dir=app_dir,
        keys_dir=keys_dir,
        monkeypatch=monkeypatch,
    )
    assert code_demo == 0, err_demo
    assert out_demo.strip() != ""
    assert "undo --latest" in err_demo

    demo_ws = demo_cwd / "sandbox" / "demo_workspace"
    assert not (demo_ws / "demo_finance.txt").exists()
    moved_finance = list(demo_ws.rglob("demo_finance.txt"))
    assert len(moved_finance) == 1
    assert moved_finance[0].parent != demo_ws

    code_undo, out_undo, err_undo = _invoke_cli(
        ["undo", "--latest", "--yes", "--json"],
        cwd=demo_cwd,
        app_dir=app_dir,
        keys_dir=keys_dir,
        monkeypatch=monkeypatch,
    )
    assert code_undo == 0, err_undo
    undo_payload = json.loads(out_undo)
    assert undo_payload["status"] == "success"
    assert (demo_ws / "demo_finance.txt").is_file()
    assert (demo_ws / "demo_tech.txt").is_file()
    assert (demo_ws / "demo_health.txt").is_file()

    json_demo_cwd = tmp_path / "json_demo_cwd"
    json_demo_cwd.mkdir()
    code_demo_json, out_demo_json, err_demo_json = _invoke_cli(
        ["--json", "--demo", "--decline-ai-consent"],
        cwd=json_demo_cwd,
        app_dir=app_dir,
        keys_dir=keys_dir,
        monkeypatch=monkeypatch,
    )
    assert code_demo_json == 0, err_demo_json
    demo_json_data = json.loads(out_demo_json)
    assert demo_json_data["status"] == "success"
    assert demo_json_data["dry_run"] is False
    assert len(demo_json_data["seeded_files"]) == expected_count
    assert demo_json_data["moved_count"] > 0
    assert demo_json_data["session_id"]

    custom_cwd = tmp_path / "custom_cwd"
    custom_ws = custom_cwd / "sandbox" / "demo_workspace"
    custom_ws.mkdir(parents=True)
    user_file = custom_ws / "my_notes.txt"
    user_file.write_text("User-authored notes must stay untouched.", encoding="utf-8")

    resolved_ws, seeded = ensure_demo_workspace(custom_ws)
    assert resolved_ws == custom_ws.resolve()
    assert seeded == []
    assert not (custom_ws / "demo_finance.txt").exists()
    assert user_file.read_text(encoding="utf-8") == (
        "User-authored notes must stay untouched."
    )

    prompt_cwd = tmp_path / "prompt_cwd"
    prompt_cwd.mkdir()
    monkeypatch.chdir(prompt_cwd)
    monkeypatch.setattr("builtins.input", lambda _prompt="": "1")
    selected_target = _prompt_workspace_selection(
        argparse.Namespace(quiet=True, no_color=True)
    )
    assert selected_target == (prompt_cwd / "sandbox" / "demo_workspace").resolve()
    assert (selected_target / "demo_finance.txt").is_file()


def _flatten_plan_paths(
    plan: dict[str, Any], prefix: tuple[str, ...] = ()
) -> dict[str, str]:
    """Flatten nested SortingPlan dict into ``{filename: relative_folder_path}``."""
    out: dict[str, str] = {}
    for key, value in plan.items():
        if isinstance(value, dict) and value.get("__type__") == "file":
            out[key] = "/".join(prefix)
        elif isinstance(value, dict):
            out.update(_flatten_plan_paths(value, (*prefix, key)))
    return out


def test_demo_starter_packs_scope_routing_consistency_and_keep_existing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Demo entry points activate scoped starter packs, leave globals clean, and preserve custom rules."""
    from app.core.rule_scopes import normalize_folder_scope_key, resolve_scoped_settings

    app_dir = tmp_path / "app_state"
    keys_dir = tmp_path / "app_keys"

    # 1. --demo --decline-ai-consent --no-color routes 10 non-empty files to depth <= 2 domain folders
    demo_cwd = tmp_path / "demo_run"
    demo_cwd.mkdir()
    code_demo, out_demo, err_demo = _invoke_cli(
        ["--demo", "--decline-ai-consent", "--no-color"],
        cwd=demo_cwd,
        app_dir=app_dir,
        keys_dir=keys_dir,
        monkeypatch=monkeypatch,
    )
    assert code_demo == 0, err_demo
    assert "Taxes/" in out_demo
    assert "Work/" in out_demo
    assert "Medical/" in out_demo
    assert "Legal/" in out_demo
    assert "Dev/" in out_demo
    assert "Media/" in out_demo

    demo_ws = (demo_cwd / "sandbox" / "demo_workspace").resolve()
    moved_files = {
        p.name: p.relative_to(demo_ws).parent.as_posix()
        for p in demo_ws.rglob("*")
        if p.is_file() and not p.name.startswith(".")
    }
    assert set(moved_files.keys()) == set(SAMPLE_CORPUS_ITEMS.keys())
    assert moved_files["empty.txt"] == "Miscellaneous"
    for filename, rel_folder in moved_files.items():
        if filename == "empty.txt":
            continue
        assert rel_folder != "Miscellaneous"
        assert len(rel_folder.split("/")) <= 2

    # 2. Global settings.json KEYWORD_RULES and POLICIES remain untouched; rules exist only under demo scope
    settings_path = app_dir / "settings.json"
    assert settings_path.is_file()
    raw_settings = json.loads(settings_path.read_text(encoding="utf-8"))
    assert raw_settings.get("KEYWORD_RULES", {}) == {}
    assert raw_settings.get("POLICIES", []) == []
    assert raw_settings.get("EXTENSION_CATEGORIES", {}) == {}
    scopes = raw_settings.get("FOLDER_RULE_SCOPES", {})
    demo_scope_key = normalize_folder_scope_key(demo_ws)
    assert demo_scope_key in scopes
    assert scopes[demo_scope_key].get("KEYWORD_RULES")
    assert scopes[demo_scope_key].get("POLICIES")

    # 3. undo --latest --yes restores all 11 sample files to the workspace root
    code_undo, out_undo, err_undo = _invoke_cli(
        ["undo", "--latest", "--yes", "--json"],
        cwd=demo_cwd,
        app_dir=app_dir,
        keys_dir=keys_dir,
        monkeypatch=monkeypatch,
    )
    assert code_undo == 0, err_undo
    assert json.loads(out_undo)["status"] == "success"
    root_files = {
        p.name for p in demo_ws.iterdir() if p.is_file() and not p.name.startswith(".")
    }
    assert root_files == set(SAMPLE_CORPUS_ITEMS.keys())

    # 4. scan --preset demo produces identical deterministic routing as --demo --dry-run
    preset_cwd = tmp_path / "preset_run"
    preset_cwd.mkdir()
    preset_app_dir = tmp_path / "preset_app_state"
    code_scan, out_scan, err_scan = _invoke_cli(
        ["scan", "--preset", "demo", "--decline-ai-consent", "--json"],
        cwd=preset_cwd,
        app_dir=preset_app_dir,
        keys_dir=keys_dir,
        monkeypatch=monkeypatch,
    )
    assert code_scan == 0, err_scan
    scan_plan = _flatten_plan_paths(json.loads(out_scan)["plan"])

    demo_json_cwd = tmp_path / "demo_json_run"
    demo_json_cwd.mkdir()
    demo_json_app_dir = tmp_path / "demo_json_app_state"
    code_demo_json, out_demo_json, err_demo_json = _invoke_cli(
        ["--demo", "--decline-ai-consent", "--json"],
        cwd=demo_json_cwd,
        app_dir=demo_json_app_dir,
        keys_dir=keys_dir,
        monkeypatch=monkeypatch,
    )
    assert code_demo_json == 0, err_demo_json
    demo_json_plan = _flatten_plan_paths(json.loads(out_demo_json)["plan"])
    assert scan_plan == demo_json_plan

    preset_raw = json.loads(
        (preset_app_dir / "settings.json").read_text(encoding="utf-8")
    )
    assert preset_raw.get("KEYWORD_RULES", {}) == {}
    assert preset_raw.get("POLICIES", []) == []

    # 5. Interactive demo selection activates the same workspace-scoped starter packs
    interactive_cwd = tmp_path / "interactive_run"
    interactive_cwd.mkdir()
    interactive_app_dir = tmp_path / "interactive_app_state"
    interactive_app_dir.mkdir()
    monkeypatch.chdir(interactive_cwd)
    monkeypatch.setattr("builtins.input", lambda _prompt="": "1")
    interactive_settings = AppSettings(
        filepath=str(interactive_app_dir / "settings.json")
    )
    selected_ws = _prompt_workspace_selection(
        argparse.Namespace(quiet=True, no_color=True),
        settings=interactive_settings,
    )
    assert interactive_settings.KEYWORD_RULES == {}
    assert interactive_settings.POLICIES == []
    scoped_interactive = resolve_scoped_settings(
        interactive_settings, selected_ws, fallback_to_global=False
    )
    assert scoped_interactive.KEYWORD_RULES
    assert scoped_interactive.POLICIES

    # 6. Custom user rules in sandbox/demo_workspace are preserved (keep_existing)
    custom_cwd = tmp_path / "custom_rule_run"
    custom_cwd.mkdir()
    custom_app_dir = tmp_path / "custom_app_state"
    custom_app_dir.mkdir()
    custom_ws = (custom_cwd / "sandbox" / "demo_workspace").resolve()
    custom_ws.mkdir(parents=True)
    custom_settings_path = custom_app_dir / "settings.json"
    custom_settings = AppSettings(filepath=str(custom_settings_path))
    custom_scoped = resolve_scoped_settings(
        custom_settings, custom_ws, fallback_to_global=False
    )
    custom_scoped.KEYWORD_RULES = {"audiobook": "Custom/MyAudiobooks"}
    custom_settings._save()

    code_custom, out_custom, err_custom = _invoke_cli(
        ["scan", "--preset", "demo", "--decline-ai-consent", "--json"],
        cwd=custom_cwd,
        app_dir=custom_app_dir,
        keys_dir=keys_dir,
        monkeypatch=monkeypatch,
    )
    assert code_custom == 0, err_custom
    custom_plan = _flatten_plan_paths(json.loads(out_custom)["plan"])
    assert custom_plan["demo_downloads_audio.txt"] == "Custom/MyAudiobooks"
    reloaded_custom = json.loads(custom_settings_path.read_text(encoding="utf-8"))
    custom_scope_key = normalize_folder_scope_key(custom_ws)
    assert (
        reloaded_custom["FOLDER_RULE_SCOPES"][custom_scope_key]["KEYWORD_RULES"][
            "audiobook"
        ]
        == "Custom/MyAudiobooks"
    )
    assert reloaded_custom.get("KEYWORD_RULES", {}) == {}
    assert reloaded_custom.get("POLICIES", []) == []
