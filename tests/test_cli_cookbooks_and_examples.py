"""Offline CLI smoke tests for bundled example rule packs and workflow cookbooks."""

from __future__ import annotations

import json
import re
import shlex
import shutil
from pathlib import Path
from unittest.mock import patch

import pytest

from scripts.generate_docs import audit_handwritten_docs
from tests.cli_harness import invoke_cli

REPO_ROOT = Path(__file__).resolve().parent.parent
EXAMPLES_RULES_DIR = REPO_ROOT / "examples" / "rules"
GOLDEN_DATASET_DIR = REPO_ROOT / "sandbox" / "dataset_golden"
COOKBOOK_DOWNLOADS_PATH = (
    REPO_ROOT / "docs" / "tutorials" / "cookbook_downloads_cleanup.md"
)

EXPECTED_RULE_PACKS = (
    "downloads_starter.json",
    "dropit_media.ini",
    "hazel_invoices.hazelrules",
    "organize_cleanup.yaml",
)


def test_examples_rules_directory_contains_expected_packs() -> None:
    """Verify examples/rules/ contains all four supported sample rule packs."""
    assert EXAMPLES_RULES_DIR.is_dir()
    actual = sorted(p.name for p in EXAMPLES_RULES_DIR.iterdir() if p.is_file())
    assert actual == sorted(EXPECTED_RULE_PACKS)


@pytest.mark.parametrize("filename", EXPECTED_RULE_PACKS)
def test_example_rule_pack_dry_run_import_json(tmp_path: Path, filename: str) -> None:
    """Verify every file in examples/rules/ parses cleanly via rules import --dry-run --json."""
    rule_file = EXAMPLES_RULES_DIR / filename
    app_dir = tmp_path / "app"
    keys_dir = tmp_path / "keys"

    exit_code, stdout, stderr = invoke_cli(
        [
            "rules",
            "import",
            str(rule_file),
            "--dry-run",
            "--json",
            "--decline-ai-consent",
        ],
        cwd=tmp_path,
        app_dir=app_dir,
        keys_dir=keys_dir,
    )

    assert exit_code == 0, f"{filename} failed: stderr={stderr}\nstdout={stdout}"
    payload = json.loads(stdout)
    assert payload["status"] == "preview"
    assert payload["dry_run"] is True
    assert payload["warnings"] == []
    assert payload["unsupported"] == []

    summary = payload["summary"]
    extracted_total = (
        summary["extracted_keywords"]
        + summary["extracted_disabled_keywords"]
        + summary["extracted_extension_categories"]
        + summary["extracted_policies"]
    )
    assert extracted_total > 0, f"{filename} produced no rules: {payload}"


def _extract_cookbook_cli_commands(
    markdown_text: str, env_vars: dict[str, str]
) -> list[list[str]]:
    """Extract sortify CLI argument lists from fenced bash blocks in markdown."""
    commands: list[list[str]] = []
    for block in re.findall(r"```bash\s*\n([\s\S]*?)```", markdown_text):
        joined = re.sub(r"\\\r?\n", " ", block)
        for raw_line in joined.splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            if not re.match(
                r"^(?:uv\s+run\s+)?(?:sortify|smart-autosorter)(?:\s|$)", line
            ):
                continue
            tokens = shlex.split(line)
            if tokens[:1] in (["sortify"], ["smart-autosorter"]):
                cli_args = tokens[1:]
            elif tokens[:3] in (
                ["uv", "run", "sortify"],
                ["uv", "run", "smart-autosorter"],
            ):
                cli_args = tokens[3:]
            else:
                continue
            expanded_args: list[str] = []
            for tok in cli_args:
                expanded = tok
                for key, value in env_vars.items():
                    expanded = expanded.replace(f"${{{key}}}", value).replace(
                        f"${key}", value
                    )
                expanded_args.append(expanded)
            commands.append(expanded_args)
    return commands


def test_cookbook_downloads_cleanup_and_undo_offline(tmp_path: Path) -> None:
    """Run every sortify command from cookbook_downloads_cleanup.md offline."""
    app_dir = tmp_path / "app"
    keys_dir = tmp_path / "keys"
    downloads_dir = tmp_path / "downloads"
    shutil.copytree(GOLDEN_DATASET_DIR, downloads_dir)
    original_files = sorted(p.name for p in downloads_dir.iterdir() if p.is_file())
    assert len(original_files) >= 5

    cookbook_md = COOKBOOK_DOWNLOADS_PATH.read_text(encoding="utf-8")
    extracted_commands = _extract_cookbook_cli_commands(
        cookbook_md,
        env_vars={"SORTIFY_COOKBOOK_DIR": str(tmp_path)},
    )
    assert len(extracted_commands) == 8, (
        f"Expected 8 sortify commands in {COOKBOOK_DOWNLOADS_PATH.name}, "
        f"found {len(extracted_commands)}: {extracted_commands}"
    )

    # 1. List starter templates
    code, stdout, stderr = invoke_cli(
        extracted_commands[0],
        cwd=tmp_path,
        app_dir=app_dir,
        keys_dir=keys_dir,
    )
    assert code == 0, stderr
    assert "media_downloads" in stdout
    assert "financial_tax" in stdout

    # 2. Dry-run apply starter templates
    code, stdout, stderr = invoke_cli(
        extracted_commands[1],
        cwd=tmp_path,
        app_dir=app_dir,
        keys_dir=keys_dir,
    )
    assert code == 0, stderr
    assert "Dry-run complete: no settings were modified." in stdout

    # 3. Apply and enable starter templates
    code, stdout, stderr = invoke_cli(
        extracted_commands[2],
        cwd=tmp_path,
        app_dir=app_dir,
        keys_dir=keys_dir,
    )
    assert code == 0, stderr

    # 4. Scan without moving files
    code, stdout, stderr = invoke_cli(
        extracted_commands[3],
        cwd=tmp_path,
        app_dir=app_dir,
        keys_dir=keys_dir,
    )
    assert code == 0, stderr
    assert (
        sorted(p.name for p in downloads_dir.iterdir() if p.is_file()) == original_files
    )

    # 5. Dry-run sort without moving files
    code, stdout, stderr = invoke_cli(
        extracted_commands[4],
        cwd=tmp_path,
        app_dir=app_dir,
        keys_dir=keys_dir,
    )
    assert code == 0, stderr
    assert (
        sorted(p.name for p in downloads_dir.iterdir() if p.is_file()) == original_files
    )

    # 6. Execute verified sort
    code, stdout, stderr = invoke_cli(
        extracted_commands[5],
        cwd=tmp_path,
        app_dir=app_dir,
        keys_dir=keys_dir,
    )
    assert code == 0, stderr
    remaining_root_files = [p for p in downloads_dir.iterdir() if p.is_file()]
    assert len(remaining_root_files) < len(original_files)

    # 7. Preview undo
    code, stdout, stderr = invoke_cli(
        extracted_commands[6],
        cwd=tmp_path,
        app_dir=app_dir,
        keys_dir=keys_dir,
    )
    assert code == 0, stderr
    assert "(CLEAN)" in stdout

    # 8. Execute undo and confirm full restoration
    code, stdout, stderr = invoke_cli(
        extracted_commands[7],
        cwd=tmp_path,
        app_dir=app_dir,
        keys_dir=keys_dir,
    )
    assert code == 0, stderr
    restored_files = sorted(p.name for p in downloads_dir.iterdir() if p.is_file())
    assert restored_files == original_files


def test_cookbook_rule_migration_and_export_offline(tmp_path: Path) -> None:
    """Run the rule migration and export cookbook commands against an isolated profile."""
    app_dir = tmp_path / "app"
    keys_dir = tmp_path / "keys"
    export_path = tmp_path / "exported_rules.json"

    code, stdout, stderr = invoke_cli(
        [
            "rules",
            "import",
            str(EXAMPLES_RULES_DIR / "hazel_invoices.hazelrules"),
            "--profile",
            "migration-demo",
            "--create-profile",
            "--enable",
            "--decline-ai-consent",
            "--no-color",
        ],
        cwd=tmp_path,
        app_dir=app_dir,
        keys_dir=keys_dir,
    )
    assert code == 0, stderr

    code, stdout, stderr = invoke_cli(
        [
            "rules",
            "import",
            str(EXAMPLES_RULES_DIR / "downloads_starter.json"),
            "--profile",
            "migration-demo",
            "--conflict-strategy",
            "keep_existing",
            "--resolve",
            "invoice=overwrite",
            "--decline-ai-consent",
            "--no-color",
        ],
        cwd=tmp_path,
        app_dir=app_dir,
        keys_dir=keys_dir,
    )
    assert code == 0, stderr

    code, stdout, stderr = invoke_cli(
        [
            "rules",
            "export",
            str(export_path),
            "--profile",
            "migration-demo",
            "--dry-run",
            "--json",
            "--decline-ai-consent",
        ],
        cwd=tmp_path,
        app_dir=app_dir,
        keys_dir=keys_dir,
    )
    assert code == 0, stderr
    preview = json.loads(stdout)
    assert preview["status"] == "preview"
    assert preview["dry_run"] is True
    assert preview["written_count"] > 0
    assert not export_path.exists()

    code, stdout, stderr = invoke_cli(
        [
            "rules",
            "export",
            str(export_path),
            "--profile",
            "migration-demo",
            "--decline-ai-consent",
            "--no-color",
        ],
        cwd=tmp_path,
        app_dir=app_dir,
        keys_dir=keys_dir,
    )
    assert code == 0, stderr
    assert export_path.is_file()
    exported_data = json.loads(export_path.read_text(encoding="utf-8"))
    assert exported_data["format"] == "sortify"
    assert exported_data["version"] == 2


def test_cookbook_daemon_dry_run_sweep_offline(tmp_path: Path) -> None:
    """Run daemon watch add and daemon run-all --dry-run offline in an isolated workspace."""
    app_dir = tmp_path / "app"
    keys_dir = tmp_path / "keys"
    inbox_dir = tmp_path / "inbox"
    shutil.copytree(GOLDEN_DATASET_DIR, inbox_dir)

    code, stdout, stderr = invoke_cli(
        [
            "daemon",
            "watch",
            "add",
            str(inbox_dir),
            "--decline-ai-consent",
            "--no-color",
        ],
        cwd=tmp_path,
        app_dir=app_dir,
        keys_dir=keys_dir,
    )
    assert code == 0, stderr

    code, stdout, stderr = invoke_cli(
        [
            "daemon",
            "run-all",
            "--dry-run",
            "--json",
            "--decline-ai-consent",
        ],
        cwd=tmp_path,
        app_dir=app_dir,
        keys_dir=keys_dir,
    )
    assert code == 0, stderr
    payload = json.loads(stdout)
    assert payload["action"] == "run-all"
    assert payload["dry_run"] is True
    assert payload["succeeded"] == 1
    assert payload["failed"] == 0


def test_audit_handwritten_docs_validates_examples_paths(tmp_path: Path) -> None:
    """Verify audit_handwritten_docs flags nonexistent examples/ path references."""
    bad_doc = tmp_path / "bad_cookbook.md"
    bad_doc.write_text(
        "See `examples/rules/does_not_exist.yaml` for details.\n",
        encoding="utf-8",
    )
    with patch(
        "scripts.generate_docs.get_handwritten_docs",
        return_value=[str(bad_doc)],
    ):
        errors = audit_handwritten_docs(local_only=True)
    assert any("examples/rules/does_not_exist.yaml" in err for err in errors)


def test_audit_handwritten_docs_allows_valid_user_guide_cli_scopes(
    tmp_path: Path,
) -> None:
    """Verify audit_handwritten_docs accepts valid CLI scopes and root --tui examples."""
    good_guide = tmp_path / "user_guide.md"
    good_guide.write_text(
        "# User Guide\n\n"
        "Start the app with `sortify --tui` or `smart-autosorter --tui`.\n\n"
        "```bash\n"
        "sortify --tui\n"
        "smart-autosorter --tui\n"
        "uv run sortify sort ~/Downloads --tui\n"
        "```\n\n"
        "Global flags (`--json`, `--no-color`, `--non-interactive`) work with all subcommands.\n\n"
        "TUI launch flags (`--tui` / `--interactive`) apply only at root or with "
        "`sort`, `scan`, and `drop` subcommands.\n\n"
        "Transient sort-override options for `sort`, `scan`, `drop`, `daemon start`, "
        "and `daemon run-all` (omitted and rejected by `config`, `undo`, and other `daemon` actions):\n",
        encoding="utf-8",
    )
    with patch(
        "scripts.generate_docs.get_handwritten_docs",
        return_value=[str(good_guide)],
    ):
        errors = audit_handwritten_docs(local_only=True)
    assert errors == []


def test_audit_handwritten_docs_flags_user_guide_cli_scope_drift(
    tmp_path: Path,
) -> None:
    """Verify audit_handwritten_docs detects TUI and daemon sort-override scope drift."""
    bad_guide = tmp_path / "user_guide.md"
    bad_guide.write_text(
        "# User Guide\n\n"
        "```bash\n"
        "sortify config --show --tui\n"
        "```\n\n"
        "Global flags (`--json`, `--tui` / `--interactive`) work across all subcommands.\n\n"
        "TUI launch flags (`--tui` / `--interactive`) work with `sort`, `scan`, and `config` subcommands.\n\n"
        "Transient sort-override options for `sort`, `scan`, `drop`, and `daemon` "
        "(omitted and rejected by `config` and `undo`):\n",
        encoding="utf-8",
    )
    with patch(
        "scripts.generate_docs.get_handwritten_docs",
        return_value=[str(bad_guide)],
    ):
        errors = audit_handwritten_docs(local_only=True)
    assert any("--tui" in err and "Global flags" in err for err in errors)
    assert any("--interactive" in err and "Global flags" in err for err in errors)
    assert any("`drop`" in err and "TUI_SUPPORTED_SUBCOMMANDS" in err for err in errors)
    assert any("`config`" in err and "unsupported subcommand" in err for err in errors)
    assert any("config --show --tui" in err for err in errors)
    assert any("broad `daemon`" in err for err in errors)
    assert any("`daemon start`" in err for err in errors)
    assert any("`daemon run-all`" in err for err in errors)


def test_extract_cookbook_cli_commands_handles_uv_run_and_continuations() -> None:
    """Verify markdown command extractor supports both sortify and uv run sortify."""
    sample = (
        "```bash\n"
        "export SORTIFY_COOKBOOK_DIR=/tmp/demo\n"
        'mkdir -p "$SORTIFY_COOKBOOK_DIR/downloads"\n'
        "cp foo bar\n"
        'sortify scan "$SORTIFY_COOKBOOK_DIR/downloads" \\\n'
        "  --decline-ai-consent --no-color\n"
        'uv run sortify sort "${SORTIFY_COOKBOOK_DIR}/downloads" \\\n'
        "  --yes --no-color\n"
        'rm -rf "$SORTIFY_COOKBOOK_DIR"\n'
        "```\n"
    )
    cmds = _extract_cookbook_cli_commands(
        sample, env_vars={"SORTIFY_COOKBOOK_DIR": "/work/sandbox"}
    )
    assert cmds == [
        ["scan", "/work/sandbox/downloads", "--decline-ai-consent", "--no-color"],
        ["sort", "/work/sandbox/downloads", "--yes", "--no-color"],
    ]
