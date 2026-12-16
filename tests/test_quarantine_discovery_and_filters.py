"""Tests for quarantine hold discovery, separated sort counts, vault filters, and plain-language labels."""

from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from textual.widgets import Button, DataTable, Select, Static, Tree

from smart_autosorter.cli.quarantine_cli import handle_quarantine_command
from smart_autosorter.config import AppSettings
from smart_autosorter.core.audit_reporter import (
    QUARANTINED,
    VERIFIED_PASS,
    generate_audit_report,
)
from smart_autosorter.core.db import Database
from smart_autosorter.core.db_conn import clear_connection_cache
from smart_autosorter.core.db_worker import DBWorker
from smart_autosorter.core.domain_contracts import VALID_QUARANTINE_STATES
from smart_autosorter.core.pipeline import SortResult
from smart_autosorter.core.scanner import (
    ScanFilter,
    format_scan_diagnostics_summary,
    get_files_recursively,
)
from smart_autosorter.main import main
from smart_autosorter.ui.markup_utils import (
    format_file_inspector_lines,
    format_policy_action_label,
    format_routing_source_label,
)
from smart_autosorter.ui.mixins.tree_view import compute_routing_badge
from smart_autosorter.ui.modals.quarantine import (
    QuarantineVaultModal,
    format_quarantine_job_label,
    format_quarantine_status_label,
)
from smart_autosorter.ui.modals.reports import AuditReportModal
from smart_autosorter.ui.tui import AutoSorterTUI


def test_scanner_counts_held_files_in_skipped_quarantine_folders(
    tmp_path: Path,
) -> None:
    """Criterion 1: Scanner excludes quarantine folders from clustering while counting exact held files."""
    ws = tmp_path / "workspace"
    ws.mkdir()
    (ws / "normal.txt").write_text("Regular note", encoding="utf-8")

    q_dir = ws / "_Compliance_Quarantine"
    q_dir.mkdir()
    (q_dir / "ssn_report.txt").write_text("held 1", encoding="utf-8")
    nested = q_dir / "batch"
    nested.mkdir()
    (nested / "payroll.pdf").write_text("held 2", encoding="utf-8")

    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    scan_filter = ScanFilter.from_settings(settings=settings, base_dir=str(ws))
    files = get_files_recursively(str(ws), settings=settings, scan_filter=scan_filter)

    # Quarantine files must remain excluded from clustering
    assert files == ["normal.txt"]
    diag = scan_filter.diagnostics.to_dict()
    assert diag["quarantine"] == 1
    assert diag["quarantine_files"] == 2
    summary = format_scan_diagnostics_summary(diag)
    assert "2 held files" in summary


def test_cli_scan_emits_quarantine_hold_count_for_empty_and_non_empty_scans(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Criterion 1 & Req 3: CLI scan stderr reports exact held-file counts and review hint for empty and non-empty scans."""
    monkeypatch.setenv("AUTOSORTER_APP_DIR", str(tmp_path / "app_dir"))
    ws = tmp_path / "cli_ws"
    ws.mkdir()
    q_dir = ws / "_Compliance_Quarantine"
    q_dir.mkdir()
    (q_dir / "held_a.txt").write_text("secret A", encoding="utf-8")
    (q_dir / "held_b.txt").write_text("secret B", encoding="utf-8")

    # 1. Empty scan (only quarantined files exist)
    with (
        patch("sys.argv", ["smart-autosorter", "scan", str(ws)]),
        pytest.raises(SystemExit) as exc_empty,
    ):
        main()
    assert exc_empty.value.code == 0
    err_empty = capsys.readouterr().err
    assert "2 held files" in err_empty
    assert "smart-autosorter quarantine list" in err_empty

    # 2. Non-empty scan (regular file + quarantined files)
    (ws / "regular_doc.txt").write_text("Quarterly project notes", encoding="utf-8")
    with (
        patch("sys.argv", ["smart-autosorter", "scan", str(ws)]),
        pytest.raises(SystemExit) as exc_non_empty,
    ):
        main()
    assert exc_non_empty.value.code == 0
    err_non_empty = capsys.readouterr().err
    assert "2 held files" in err_non_empty
    assert "smart-autosorter quarantine list" in err_non_empty


def test_tui_status_bar_badge_and_empty_tree_ctrl_u_action(tmp_path: Path) -> None:
    """Criteria 1 & 2: TUI status bar shows held-file badge and empty-workspace tree opens QuarantineVaultModal."""
    ws = tmp_path / "tui_ws"
    ws.mkdir()
    q_dir = ws / "_Compliance_Quarantine"
    q_dir.mkdir()
    (q_dir / "hold1.txt").write_text("sensitive", encoding="utf-8")
    (q_dir / "hold2.txt").write_text("sensitive", encoding="utf-8")

    async def _test() -> None:
        settings = AppSettings(filepath=str(tmp_path / "settings.json"))
        settings._settings_model.AI_CONSENT_GRANTED = True
        app = AutoSorterTUI(settings=settings, base_dir=str(ws))

        async with app.run_test(size=(120, 32)) as pilot:
            app.plan = {}
            app.pipeline = SimpleNamespace(
                scan_diagnostics={
                    "max_depth": 0,
                    "ignored_extension": 0,
                    "hidden": 0,
                    "protected": 0,
                    "quarantine": 1,
                    "quarantine_files": 2,
                    "total_excluded": 1,
                    "effective_max_depth": 0,
                    "samples": {"quarantine": ["_Compliance_Quarantine"]},
                }
            )
            app.rebuild_tree()
            app.update_status("Scan complete.")
            await pilot.pause()

            sb = app.query_one("#status-bar", Static)
            assert "[Quarantine: 2 held]" in str(getattr(sb, "content", sb))

            tree = app.query_one("#plan-tree", Tree)
            vault_node = next(
                (
                    child
                    for child in tree.root.children
                    if isinstance(child.data, dict)
                    and child.data.get("action") == "open_quarantine_vault"
                ),
                None,
            )
            assert vault_node is not None
            assert "Ctrl+U" in str(vault_node.label)
            assert "2 held files" in str(vault_node.label)

            # Selecting the empty-tree vault action opens QuarantineVaultModal
            app.on_node_selected(Tree.NodeSelected(vault_node))
            await pilot.pause()
            assert isinstance(app.screen, QuarantineVaultModal)

    asyncio.run(_test())


def test_cli_sort_json_separates_quarantined_from_moved_count(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Criterion 3: sort --json emits top-level quarantined and quarantined_count and excludes holds from moved_count."""
    monkeypatch.setenv("AUTOSORTER_APP_DIR", str(tmp_path / "app_dir"))
    ws = tmp_path / "sort_ws"
    ws.mkdir()
    (ws / "normal.txt").write_text("regular", encoding="utf-8")
    (ws / "secret.txt").write_text("sensitive", encoding="utf-8")

    fake_outcome = SortResult(
        session_id="sess-q-1",
        moved=["normal.txt"],
        quarantined=["secret.txt"],
        staged=[],
        trashed=[],
        summary={"session_id": "sess-q-1"},
    )
    fake_plan = {
        "Notes": {
            "normal.txt": {"__type__": "file", "filepath": str(ws / "normal.txt")}
        },
        "_Compliance_Quarantine": {
            "secret.txt": {"__type__": "file", "filepath": str(ws / "secret.txt")}
        },
    }

    with (
        patch(
            "smart_autosorter.core.pipeline.SortPipeline.plan", return_value=fake_plan
        ),
        patch(
            "smart_autosorter.core.pipeline.SortPipeline.execute",
            return_value=fake_outcome,
        ),
        patch("sys.argv", ["smart-autosorter", "sort", str(ws), "--json"]),
        pytest.raises(SystemExit) as exc,
    ):
        main()

    assert exc.value.code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["moved_count"] == 1
    assert payload["quarantined_count"] == 1
    assert payload["quarantined"] == ["secret.txt"]


def test_audit_report_tracks_quarantined_status_and_vault_button(
    tmp_path: Path,
) -> None:
    """Criterion 3 & Req 4: Audit report marks quarantined files separately and AuditReportModal exposes filter & vault button."""
    report = generate_audit_report(
        str(tmp_path),
        [
            {
                "source_path": str(tmp_path / "ok.txt"),
                "destination_path": str(tmp_path / "Docs" / "ok.txt"),
                "pre_hash": "aaa",
                "post_hash": "aaa",
                "quarantined": False,
            },
            {
                "source_path": str(tmp_path / "secret.txt"),
                "destination_path": str(
                    tmp_path / "_Compliance_Quarantine" / "secret.txt"
                ),
                "pre_hash": "bbb",
                "post_hash": "bbb",
                "quarantined": True,
            },
        ],
    )
    assert report["verified_pass_count"] == 1
    assert report["quarantined_count"] == 1
    assert report["records"][0]["status"] == VERIFIED_PASS
    assert report["records"][1]["status"] == QUARANTINED
    assert report["records"][1]["status_badge"] == "[QUARANTINED]"

    async def _test() -> None:
        settings = AppSettings(filepath=str(tmp_path / "settings.json"))
        settings._settings_model.AI_CONSENT_GRANTED = True
        app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path))

        async with app.run_test(size=(120, 32)) as pilot:
            modal = AuditReportModal(report_data=report)
            await app.push_screen(modal)
            await pilot.pause()

            status_sel = modal.query_one("#audit-status-filter", Select)
            status_sel.value = "QUARANTINED"
            await pilot.pause()
            table = modal.query_one("#audit-table", DataTable)
            assert table.row_count == 1

            vault_btn = modal.query_one("#btn-open-quarantine-vault", Button)
            vault_btn.press()
            await pilot.pause()
            assert isinstance(app.screen, QuarantineVaultModal)

    asyncio.run(_test())


def test_quarantine_vault_filters_default_active_and_omit_dead_letter(
    tmp_path: Path,
) -> None:
    """Criterion 4: QuarantineVaultModal defaults to ACTIVE, lists manual review/redacted/archived/unarchived, omits DEAD_LETTER_QUEUE."""
    assert "DEAD_LETTER_QUEUE" in VALID_QUARANTINE_STATES

    worker = DBWorker()
    db = Database(db_path=tmp_path / "vault.db", worker=worker)
    try:
        db.stage_quarantine_record(
            job_id="qjob_mover_active01",
            base_dir=str(tmp_path),
            original_filepath="review_me.zip",
            staged_filepath=str(tmp_path / "_Quarantine_Staging" / "review_me.zip"),
            file_hash="h1",
            policy_action="sensitivity_hold",
        )
        db.update_quarantine_status(
            job_id="qjob_mover_active01",
            status="MANUAL_REVIEW_REQUIRED",
        )
        db.stage_quarantine_record(
            job_id="qjob_mover_done02",
            base_dir=str(tmp_path),
            original_filepath="released.txt",
            staged_filepath=str(tmp_path / "_Quarantine_Staging" / "released.txt"),
            file_hash="h2",
            policy_action="release",
        )
        db.update_quarantine_status(
            job_id="qjob_mover_done02",
            status="RELEASED",
        )

        async def _test() -> None:
            settings = AppSettings(filepath=str(tmp_path / "settings.json"))
            settings._settings_model.AI_CONSENT_GRANTED = True
            app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path))
            modal = QuarantineVaultModal(db=db, base_dir=str(tmp_path))

            async with app.run_test(size=(120, 32)) as pilot:
                await app.push_screen(modal)
                await pilot.pause()
                await app.workers.wait_for_complete()
                await pilot.pause()

                status_sel = modal.query_one("#quarantine-status-filter", Select)
                assert status_sel.value == "ACTIVE"
                option_values = [val for _, val in status_sel._options]
                assert "MANUAL_REVIEW_REQUIRED" in option_values
                assert "REDACTED" in option_values
                assert "ARCHIVED" in option_values
                assert "UNARCHIVED" in option_values
                assert "DEAD_LETTER_QUEUE" not in option_values

                # Default ACTIVE hides RELEASED items
                table = modal.query_one("#quarantine-table", DataTable)
                assert table.row_count == 1

                # Table displays plain-language labels instead of raw prefixes
                row_vals = table.get_row("qjob_mover_active01")
                assert row_vals[1] == "Hold active01"
                assert row_vals[3] == "Manual Review"
                assert row_vals[4] == "Sensitivity Hold"

                # Detail panel retains exact job_id for automation/lossless inspection
                detail_content = modal.query_one("#quarantine-detail-content", Static)
                detail_txt = str(getattr(detail_content, "content", detail_content))
                assert "qjob_mover_active01" in detail_txt

                # Switching to ALL shows both active and released records
                status_sel.value = "ALL"
                await pilot.pause()
                assert table.row_count == 2

        asyncio.run(_test())
    finally:
        worker.stop()
        clear_connection_cache(only_current_and_inactive=False)


def test_quarantine_cli_active_filter_and_plain_labels(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Criteria 4 & 5: CLI quarantine list supports --status ACTIVE and plain-language formatters hide raw tokens."""
    assert compute_routing_badge({"routed_by": "jev_classifier"}) == (
        "[CLASSIFIER]",
        "classifier",
    )
    assert format_routing_source_label("jev_classifier") == "Compliance Classifier"
    assert format_policy_action_label("sensitivity_hold") == "Sensitivity Hold"
    assert format_quarantine_status_label("MANUAL_REVIEW_REQUIRED") == "Manual Review"
    assert format_quarantine_job_label("qjob_mover_abc123") == "Hold abc123"

    inspector_lines = format_file_inspector_lines(
        key="doc.pdf",
        path_display=str(tmp_path / "doc.pdf"),
        folder="Finance",
        locked="No",
        rating="None",
        lock_error=None,
        info={"routed_by": "jev_classifier", "policy_action": "sensitivity_hold"},
    )
    joined_inspector = "\n".join(inspector_lines)
    assert "Compliance Classifier" in joined_inspector
    assert "Sensitivity Hold" in joined_inspector
    assert "jev_classifier" not in joined_inspector
    assert "sensitivity_hold" not in joined_inspector

    worker = DBWorker()
    db = Database(db_path=tmp_path / "cli_vault.db", worker=worker)
    try:
        db.stage_quarantine_record(
            job_id="qjob_mover_cli01",
            base_dir=str(tmp_path),
            original_filepath="hold.pdf",
            staged_filepath=str(tmp_path / "_Quarantine_Staging" / "hold.pdf"),
            file_hash="hc1",
            policy_action="sensitivity_hold",
        )
        db.update_quarantine_status(
            job_id="qjob_mover_cli01", status="MANUAL_REVIEW_REQUIRED"
        )
        db.stage_quarantine_record(
            job_id="qjob_mover_cli02",
            base_dir=str(tmp_path),
            original_filepath="done.pdf",
            staged_filepath=str(tmp_path / "_Quarantine_Staging" / "done.pdf"),
            file_hash="hc2",
            policy_action="release",
        )
        db.update_quarantine_status(job_id="qjob_mover_cli02", status="RELEASED")

        args = argparse.Namespace(
            subcommand="quarantine",
            quarantine_command="list",
            status="ACTIVE",
            base_dir=None,
            db_path=str(tmp_path / "cli_vault.db"),
            json=True,
            quiet=False,
        )
        with pytest.raises(SystemExit) as exc:
            handle_quarantine_command(args, AppSettings())
        assert exc.value.code == 0
        payload = json.loads(capsys.readouterr().out)
        assert payload["count"] == 1
        assert payload["items"][0]["job_id"] == "qjob_mover_cli01"
    finally:
        worker.stop()
        clear_connection_cache(only_current_and_inactive=False)


def test_user_guide_documents_ctrl_u_vault_and_all_quarantine_cli_subcommands() -> None:
    """Criterion 6: docs/user_guide.md documents Ctrl+U, Quarantine Vault workflow, and all quarantine CLI subcommands."""
    guide_path = Path(__file__).resolve().parents[1] / "docs" / "user_guide.md"
    content = guide_path.read_text(encoding="utf-8")
    assert "Ctrl+U" in content
    assert "Quarantine Vault" in content
    for subcmd in ("list", "inspect", "process", "release", "dismiss"):
        assert f"smart-autosorter quarantine {subcmd}" in content
