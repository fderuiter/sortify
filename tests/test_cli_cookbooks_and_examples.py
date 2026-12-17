"""Offline CLI smoke tests for bundled example rule packs and workflow cookbooks."""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from unittest.mock import patch

import pytest

from scripts.generate_docs import audit_handwritten_docs
from tests.cli_harness import invoke_cli

REPO_ROOT = Path(__file__).resolve().parent.parent
EXAMPLES_RULES_DIR = REPO_ROOT / "examples" / "rules"
GOLDEN_DATASET_DIR = REPO_ROOT / "sandbox" / "dataset_golden"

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


def test_cookbook_downloads_cleanup_and_undo_offline(tmp_path: Path) -> None:
    """Run the Downloads cleanup cookbook (templates, scan, sort, undo) offline."""
    app_dir = tmp_path / "app"
    keys_dir = tmp_path / "keys"
    downloads_dir = tmp_path / "downloads"
    shutil.copytree(GOLDEN_DATASET_DIR, downloads_dir)
    original_files = sorted(p.name for p in downloads_dir.iterdir() if p.is_file())
    assert len(original_files) >= 5

    # 1. List starter templates
    code, stdout, stderr = invoke_cli(
        [
            "rules",
            "templates",
            "list",
            "--folder",
            str(downloads_dir),
            "--json",
            "--decline-ai-consent",
        ],
        cwd=tmp_path,
        app_dir=app_dir,
        keys_dir=keys_dir,
    )
    assert code == 0, stderr
    templates_payload = json.loads(stdout)
    template_ids = {t["id"] for t in templates_payload["templates"]}
    assert "media_downloads" in template_ids
    assert "financial_tax" in template_ids

    # 2. Dry-run apply starter templates
    code, stdout, stderr = invoke_cli(
        [
            "rules",
            "templates",
            "apply",
            "media_downloads",
            "financial_tax",
            "--folder",
            str(downloads_dir),
            "--dry-run",
            "--decline-ai-consent",
            "--no-color",
        ],
        cwd=tmp_path,
        app_dir=app_dir,
        keys_dir=keys_dir,
    )
    assert code == 0, stderr
    assert "Dry-run complete: no settings were modified." in stdout

    # 3. Scan without moving files
    code, stdout, stderr = invoke_cli(
        ["scan", str(downloads_dir), "--decline-ai-consent", "--no-color"],
        cwd=tmp_path,
        app_dir=app_dir,
        keys_dir=keys_dir,
    )
    assert code == 0, stderr
    assert (
        sorted(p.name for p in downloads_dir.iterdir() if p.is_file()) == original_files
    )

    # 4. Dry-run sort without moving files
    code, stdout, stderr = invoke_cli(
        [
            "sort",
            str(downloads_dir),
            "--dry-run",
            "--decline-ai-consent",
            "--no-color",
        ],
        cwd=tmp_path,
        app_dir=app_dir,
        keys_dir=keys_dir,
    )
    assert code == 0, stderr
    assert (
        sorted(p.name for p in downloads_dir.iterdir() if p.is_file()) == original_files
    )

    # 5. Execute verified sort
    code, stdout, stderr = invoke_cli(
        ["sort", str(downloads_dir), "--yes", "--decline-ai-consent", "--no-color"],
        cwd=tmp_path,
        app_dir=app_dir,
        keys_dir=keys_dir,
    )
    assert code == 0, stderr
    remaining_root_files = [p for p in downloads_dir.iterdir() if p.is_file()]
    assert len(remaining_root_files) < len(original_files)

    # 6. Preview undo
    code, stdout, stderr = invoke_cli(
        ["undo", "--latest", "--dry-run", "--decline-ai-consent", "--no-color"],
        cwd=tmp_path,
        app_dir=app_dir,
        keys_dir=keys_dir,
    )
    assert code == 0, stderr
    assert "(CLEAN)" in stdout

    # 7. Execute undo and confirm full restoration
    code, stdout, stderr = invoke_cli(
        ["undo", "--latest", "--yes", "--decline-ai-consent", "--no-color"],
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
