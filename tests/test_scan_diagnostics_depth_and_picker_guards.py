"""Tests for scan exclusion diagnostics, CLI depth/hierarchy flags, Settings coupling, and picker safety/edit guards."""

from __future__ import annotations

import asyncio
import contextlib
import io
import json
from pathlib import Path

import pytest
from textual.geometry import Spacing
from textual.widgets import Button, Input, Static, Switch, Tree

from app.config import AppSettings, Settings
from app.core.db_conn import clear_connection_cache
from app.core.pipeline import SortPipeline
from app.core.scanner import (
    ScanFilter,
    format_scan_diagnostics_summary,
    get_files_from_sources,
    get_files_recursively,
    get_last_scan_diagnostics,
)
from app.core.session import AppSession
from app.main import SortifyArgumentParser, main
from app.ui.a11y import inspect_tui_component
from app.ui.layout import ModalBox
from app.ui.modals.edit import DirectorySelectModal, UnsavedWorkspaceSwitchModal
from app.ui.modals.settings import SettingsModal
from app.ui.modals.wizard import WizardModal
from app.ui.tui import AutoSorterTUI

pytestmark = pytest.mark.xdist_group(name="tui")


def _invoke_cli_inproc(
    argv: list[str],
    *,
    cwd: Path,
    app_dir: Path,
    keys_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[int, str, str]:
    """Invoke ``app.main.main()`` in-process with isolated app/keyring paths."""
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


def test_default_scan_max_depth_remains_zero() -> None:
    """Ensure Settings.SCAN_MAX_DEPTH stays 0 so top-level scans remain opt-in."""
    cfg = Settings()
    assert cfg.SCAN_MAX_DEPTH == 0


def test_scanner_and_pipeline_record_structured_exclusion_counts(
    tmp_path: Path,
) -> None:
    """Requirement 1: Record max_depth, ignored_extension, hidden, protected, and quarantine exclusions while keeping list[str] contract."""
    ws = tmp_path / "workspace"
    ws.mkdir()

    # Subfolders skipped at depth 0
    (ws / "2024_Taxes").mkdir()
    (ws / "2024_Taxes" / "w2_statement.txt").write_text("Annual tax wage statement")
    (ws / "Receipts").mkdir()
    (ws / "Receipts" / "coffee.txt").write_text("Expense receipt")

    # Ignored extensions
    (ws / "download_in_progress.tmp").write_text("partial")
    (ws / "browser.crdownload").write_text("partial")

    # Hidden file
    (ws / ".hidden_notes.txt").write_text("secret note")

    # Protected directory and .app bundle
    prot_dir = ws / "VaultProtected"
    prot_dir.mkdir()
    (prot_dir / "keep.txt").write_text("do not touch")
    app_bundle = ws / "Calculator.app"
    app_bundle.mkdir()
    (app_bundle / "Info.plist").write_text("<plist/>")

    # Quarantine directory
    quar_dir = ws / "_Compliance_Quarantine"
    quar_dir.mkdir()
    (quar_dir / "flagged.txt").write_text("quarantined")

    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    settings.PROTECTED_PATHS = [str(prot_dir)]
    assert settings.SCAN_MAX_DEPTH == 0

    scan_filter = ScanFilter.from_settings(settings=settings, base_dir=str(ws))
    discovered = get_files_recursively(
        str(ws), settings=settings, scan_filter=scan_filter
    )
    assert isinstance(discovered, list)
    assert discovered == []

    diag = scan_filter.diagnostics.to_dict()
    assert diag["max_depth"] == 2
    assert diag["ignored_extension"] == 2
    assert diag["hidden"] == 1
    assert diag["protected"] == 2  # VaultProtected + Calculator.app
    assert diag["quarantine"] == 1
    assert diag["total_excluded"] == 8
    assert diag["effective_max_depth"] == 0
    assert "2024_Taxes" in diag["samples"]["max_depth"]

    last_diag = get_last_scan_diagnostics()
    assert last_diag["max_depth"] == 2
    summary_text = format_scan_diagnostics_summary(diag)
    assert "2 subfolders" in summary_text
    assert "2 ignored extensions" in summary_text
    assert "1 hidden entry" in summary_text
    assert "2 protected paths" in summary_text
    assert "1 quarantine folder" in summary_text

    # Multi-source contract & diagnostics aggregation
    ws2 = tmp_path / "workspace_two"
    ws2.mkdir()
    (ws2 / "Nested_Archive").mkdir()
    (ws2 / "Nested_Archive" / "invoice.txt").write_text("Invoice total due")
    multi_files = get_files_from_sources([str(ws), str(ws2)], settings=settings)
    assert isinstance(multi_files, list)
    assert multi_files == []
    assert get_last_scan_diagnostics()["max_depth"] == 3

    # Pipeline attaches scan_diagnostics to pipeline, session, and plan
    session = AppSession(settings, source_dirs=[str(ws), str(ws2)])
    try:
        pipeline = SortPipeline(session)
        plan = pipeline.plan()
        assert pipeline.scan_diagnostics["max_depth"] == 3
        assert pipeline.scan_diagnostics["ignored_extension"] == 2
        assert session.last_scan_diagnostics["total_excluded"] == 9
        if not isinstance(plan, dict):
            assert plan.scan_diagnostics["max_depth"] == 3
    finally:
        session.close()


def test_cli_scan_and_sort_diagnostics_max_depth_and_preserve_hierarchy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Requirements 2 & 3: CLI scan/sort report filter counts, expose --json scan_diagnostics, and support --max-depth and --preserve-hierarchy."""
    app_dir = tmp_path / "app_dir"
    keys_dir = tmp_path / "keys_dir"
    app_dir.mkdir()
    keys_dir.mkdir()

    ws = tmp_path / "subfolders_only"
    (ws / "batch_alpha" / "q1").mkdir(parents=True)
    (ws / "batch_alpha" / "q1" / "tax_return_2024.txt").write_text(
        "Federal income tax return statement 2024 refund"
    )
    (ws / "batch_beta" / "q2").mkdir(parents=True)
    (ws / "batch_beta" / "q2" / "invoice_march.txt").write_text(
        "Invoice billing statement March payment due"
    )
    (ws / "temp_download.tmp").write_text("incomplete")

    # 1. Default depth 0 human scan reports skipped subfolders & ignored extension
    code, out, err = _invoke_cli_inproc(
        ["scan", str(ws), "--decline-ai-consent", "--skip-wizard", "--non-interactive"],
        cwd=tmp_path,
        app_dir=app_dir,
        keys_dir=keys_dir,
        monkeypatch=monkeypatch,
    )
    assert code == 0
    assert out.strip() == ""
    assert "Nothing to sort in" in err
    assert "Skipped by scan filters:" in err
    assert "2 subfolders" in err
    assert "1 ignored extension" in err
    assert "--max-depth 5" in err

    # 2. Default depth 0 --json scan includes structured scan_diagnostics
    code, out, _err = _invoke_cli_inproc(
        [
            "scan",
            str(ws),
            "--json",
            "--decline-ai-consent",
            "--skip-wizard",
            "--non-interactive",
        ],
        cwd=tmp_path,
        app_dir=app_dir,
        keys_dir=keys_dir,
        monkeypatch=monkeypatch,
    )
    assert code == 0
    payload = json.loads(out)
    assert payload["files_scanned"] == 0
    assert payload["scan_diagnostics"]["max_depth"] == 2
    assert payload["scan_diagnostics"]["ignored_extension"] == 1
    assert payload["model_status"] == "HEALTHY"
    assert "degradation_reason" in payload
    assert "recovery_action" in payload

    # 3. Passing --max-depth 2 discovers nested files cleanly
    code, out, _err = _invoke_cli_inproc(
        [
            "scan",
            str(ws),
            "--max-depth",
            "2",
            "--json",
            "--decline-ai-consent",
            "--skip-wizard",
            "--non-interactive",
        ],
        cwd=tmp_path,
        app_dir=app_dir,
        keys_dir=keys_dir,
        monkeypatch=monkeypatch,
    )
    assert code == 0
    payload_depth2 = json.loads(out)
    assert payload_depth2["files_scanned"] == 2
    assert payload_depth2["scan_diagnostics"]["effective_max_depth"] == 2

    # 4. --preserve-hierarchy on sort --dry-run promotes depth 0 -> 5 and preserves subfolder structure
    code, out, _err = _invoke_cli_inproc(
        [
            "sort",
            str(ws),
            "--dry-run",
            "--preserve-hierarchy",
            "--json",
            "--decline-ai-consent",
            "--skip-wizard",
            "--non-interactive",
        ],
        cwd=tmp_path,
        app_dir=app_dir,
        keys_dir=keys_dir,
        monkeypatch=monkeypatch,
    )
    assert code == 0
    sort_payload = json.loads(out)
    assert sort_payload["scan_diagnostics"]["effective_max_depth"] == 5
    assert sort_payload["model_status"] == "HEALTHY"
    assert "degradation_reason" in sort_payload
    assert "recovery_action" in sort_payload
    plan_str = json.dumps(sort_payload["plan"])
    assert "batch_alpha" in plan_str
    assert "batch_beta" in plan_str

    # 5. --preserve-hierarchy with explicit --scan-max-depth 0 warns on stderr
    code, _out, err_warn = _invoke_cli_inproc(
        [
            "scan",
            str(ws),
            "--preserve-hierarchy",
            "--scan-max-depth",
            "0",
            "--decline-ai-consent",
            "--skip-wizard",
            "--non-interactive",
        ],
        cwd=tmp_path,
        app_dir=app_dir,
        keys_dir=keys_dir,
        monkeypatch=monkeypatch,
    )
    assert code == 0
    assert (
        "Warning: Preserve Folder Hierarchy is enabled while Max Scan Depth is 0"
        in err_warn
    )

    # 6. Non-sorting subcommand rejects --max-depth and --preserve-hierarchy
    code_bad, _out_bad, err_bad = _invoke_cli_inproc(
        ["config", "--show", "--max-depth", "3"],
        cwd=tmp_path,
        app_dir=app_dir,
        keys_dir=keys_dir,
        monkeypatch=monkeypatch,
    )
    assert code_bad != 0
    assert "--max-depth" in err_bad


def test_tui_filtered_scan_diagnostics_and_subfolder_rescan_action(
    tmp_path: Path,
) -> None:
    """Requirement 2 & AC 1-2: TUI displays skipped subfolder counts and [D] rescans subfolders without mutating saved default depth."""
    ws = tmp_path / "tui_nested_ws"
    (ws / "Unsorted_Batch").mkdir(parents=True)
    (ws / "Unsorted_Batch" / "acme_invoice.txt").write_text(
        "Invoice payment billing statement for Acme Corp"
    )
    (ws / "Unsorted_Batch" / "annual_tax_2024.txt").write_text(
        "Annual federal income tax return refund summary"
    )
    (ws / "scratch.tmp").write_text("temp")

    settings_file = tmp_path / "settings.json"
    settings = AppSettings(filepath=str(settings_file))
    settings._settings_model.AI_CONSENT_GRANTED = False

    async def _wait_for_scan(app: AutoSorterTUI, pilot) -> None:
        await pilot.pause(0.05)
        for _ in range(200):
            active = [
                w
                for w in list(app.workers)
                if w.name
                in {"run_scan_worker", "run_execute_worker", "run_validation_worker"}
                and not w.is_finished
            ]
            if not active and app._running_pipeline_worker() is None:
                break
            for w in active:
                await w.wait()
            await pilot.pause(0.05)
        await pilot.pause(0.05)

    async def _run() -> None:
        app = AutoSorterTUI(
            settings=settings,
            base_dir=str(ws),
            skip_wizard=True,
        )
        async with app.run_test(size=(100, 30)) as pilot:
            app.action_scan_directory()
            await _wait_for_scan(app, pilot)

            tree = app.query_one("#plan-tree", Tree)
            leaf_labels = [str(child.label) for child in tree.root.children]
            joined = "\n".join(leaf_labels)
            assert "0 top-level files matched" in joined
            assert "Skipped by scan filters:" in joined
            assert "1 subfolder" in joined
            assert "1 ignored extension" in joined
            assert "Press [D] to Scan Subfolders (Depth 5)" in joined
            assert "Empty Workspace: No documents found" not in joined

            # Trigger [D] action to rescan subfolders
            tree.focus()
            await pilot.pause()
            await pilot.press("d")
            await _wait_for_scan(app, pilot)

            assert app.settings.SCAN_MAX_DEPTH == 5
            assert app._has_file_nodes(app.plan)

            # Persisted settings file still keeps default SCAN_MAX_DEPTH == 0
            reloaded = AppSettings(filepath=str(settings_file))
            assert reloaded.SCAN_MAX_DEPTH == 0

    asyncio.run(_run())


def test_settings_modal_preserve_hierarchy_promotes_depth_and_blocks_zero_save(
    tmp_path: Path,
) -> None:
    """Requirement 4 & AC 3: Toggling Preserve Folder Hierarchy promotes depth 0 -> 5 and rejects saving depth 0."""
    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    settings._settings_model.AI_CONSENT_GRANTED = True
    assert settings.PRESERVE_HIERARCHY is False
    assert settings.SCAN_MAX_DEPTH == 0

    saved_results: list[dict | None] = []

    async def _run() -> None:
        app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path), skip_wizard=True)
        modal = SettingsModal(settings)
        async with app.run_test(size=(100, 40)) as pilot:
            app.push_screen(modal, saved_results.append)
            await pilot.pause(0.1)

            sw_preserve = modal.query_one("#switch-preserve-hierarchy", Switch)
            inp_depth = modal.query_one("#input-scan-max-depth", Input)
            assert inp_depth.value == "0"

            # Toggling Preserve Folder Hierarchy on promotes depth 0 -> 5
            sw_preserve.value = True
            await pilot.pause(0.05)
            assert inp_depth.value == "5"

            # Setting depth back to 0 while Preserve Folder Hierarchy is enabled blocks save
            inp_depth.value = "0"
            await pilot.pause(0.05)
            modal.action_save()
            await pilot.pause(0.05)

            assert app.screen is modal
            assert saved_results == []
            err_banner = str(modal.query_one("#lbl-settings-error", Static).render())
            assert "Max Scan Depth must be at least 1" in err_banner

            # Updating depth to 3 allows saving cleanly
            inp_depth.value = "3"
            await pilot.pause(0.05)
            modal.action_save()
            await pilot.pause(0.1)

            assert len(saved_results) == 1
            assert saved_results[0] is not None
            assert saved_results[0]["PRESERVE_HIERARCHY"] is True
            assert saved_results[0]["SCAN_MAX_DEPTH"] == 3

    asyncio.run(_run())


def test_directory_picker_and_wizard_reject_protected_app_and_quarantine_roots(
    tmp_path: Path,
) -> None:
    """Requirement 5 & AC 4: DirectorySelectModal and WizardModal reject PROTECTED_PATHS, .app bundles, and _Compliance_Quarantine."""
    valid_ws = tmp_path / "valid_ws"
    valid_ws.mkdir()
    protected_dir = tmp_path / "Confidential_Records"
    protected_dir.mkdir()
    quarantine_dir = tmp_path / "_Compliance_Quarantine"
    quarantine_dir.mkdir()
    app_bundle_dir = tmp_path / "Photos.app"
    app_bundle_dir.mkdir()

    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    settings._settings_model.AI_CONSENT_GRANTED = True
    settings.PROTECTED_PATHS = [str(protected_dir)]

    # Direct helper checks
    assert "quarantine" in (
        DirectorySelectModal._validate_directory_path(
            str(quarantine_dir), settings=settings
        )
        or ""
    )
    assert ".app bundle" in (
        DirectorySelectModal._validate_directory_path(
            str(app_bundle_dir), settings=settings
        )
        or ""
    )
    assert "PROTECTED_PATHS" in (
        DirectorySelectModal._validate_directory_path(
            str(protected_dir), settings=settings
        )
        or ""
    )

    async def _run() -> None:
        app = AutoSorterTUI(settings=settings, base_dir=str(valid_ws), skip_wizard=True)
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.press("ctrl+b")
            await pilot.pause(0.05)
            modal = app.screen
            assert isinstance(modal, DirectorySelectModal)
            assert not hasattr(modal, "added_via_btn")

            inp = modal.query_one("#input-dir", Input)
            for forbidden in (quarantine_dir, protected_dir, app_bundle_dir):
                inp.value = str(forbidden)
                modal.query_one("#btn-confirm", Button).press()
                await pilot.pause(0.05)
                assert app.screen is modal
                err_txt = str(modal.query_one("#lbl-error", Static).render())
                assert "Protected path cannot be scanned" in err_txt

            await pilot.press("escape")
            await pilot.pause(0.05)

            # WizardModal also enforces the same safety guard inline
            wiz = WizardModal(settings=settings, current_dir="")
            app.push_screen(wiz)
            await pilot.pause()
            wiz_inp = wiz.query_one("#input-dir", Input)
            wiz_inp.value = str(quarantine_dir)
            wiz.query_one("#btn-finish", Button).press()
            await pilot.pause()
            assert app.screen is wiz
            wiz_err = str(wiz.query_one("#lbl-error", Static).render())
            assert "Protected path cannot be scanned" in wiz_err

    asyncio.run(_run())


def test_unsaved_workspace_switch_confirmation_and_compact_a11y_geometry(
    tmp_path: Path,
) -> None:
    """Requirement 7 & Constraints: Prompt before clearing manual edits/locks on workspace switch, and pass 80x24/58x24 + WCAG checks."""
    dir_one = tmp_path / "workspace_one"
    dir_two = tmp_path / "workspace_two"
    dir_one.mkdir()
    dir_two.mkdir()

    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    settings._settings_model.AI_CONSENT_GRANTED = True

    async def _settle_modal(pilot) -> None:
        await pilot.pause(0.05)
        await pilot._wait_for_screen()
        await pilot.pause(0.05)

    async def _run() -> None:
        app = AutoSorterTUI(
            settings=settings,
            base_dir=str(dir_one),
            source_dirs=[str(dir_one), str(dir_two)],
            skip_wizard=True,
        )
        scan_calls: list[list[str]] = []
        app.action_scan_directory = lambda: scan_calls.append(list(app.source_dirs))

        async with app.run_test(size=(80, 24)) as pilot:
            # Verify DirectorySelectModal at 80x24 with 2 staged roots passes compact geometry & WCAG a11y
            await pilot.press("ctrl+b")
            await _settle_modal(pilot)
            dir_modal = app.screen
            assert isinstance(dir_modal, DirectorySelectModal)
            d_box = dir_modal.query_one(ModalBox)
            assert d_box.styles.padding == Spacing(0, 1, 0, 1)
            assert d_box.max_scroll_y == 0
            assert inspect_tui_component(dir_modal) == []

            # Remove dir_one so confirming switches workspace from [dir_one, dir_two] -> [dir_two]
            app.locked_files["important.pdf"] = "Legal"
            app._manual_plan_edits["important.pdf"] = {"folder": "Legal"}
            app._manual_empty_folders.add("Legal/Contracts")

            rm_btns = list(dir_modal.query(".btn-remove-source"))
            assert len(rm_btns) == 2
            rm_btns[0].press()
            await _settle_modal(pilot)
            dir_modal.query_one("#btn-confirm", Button).press()
            await _settle_modal(pilot)

            # UnsavedWorkspaceSwitchModal opens instead of wiping edits immediately
            confirm_modal = app.screen
            assert isinstance(confirm_modal, UnsavedWorkspaceSwitchModal)
            c_box = confirm_modal.query_one(ModalBox)
            assert c_box.styles.padding == Spacing(0, 1, 0, 1)
            assert c_box.max_scroll_y == 0
            assert inspect_tui_component(confirm_modal) == []
            warn_text = str(
                confirm_modal.query_one("#lbl-switch-warning", Static).render()
            )
            assert "1 locked file" in warn_text
            assert "1 manual plan edit" in warn_text
            assert "1 manual folder" in warn_text

            # 1. Choosing Keep Current preserves workspace, locks, manual edits, and manual folders
            confirm_modal.query_one("#btn-cancel-switch", Button).press()
            await _settle_modal(pilot)
            assert app.source_dirs == [str(dir_one), str(dir_two)]
            assert app.locked_files == {"important.pdf": "Legal"}
            assert "important.pdf" in app._manual_plan_edits
            assert "Legal/Contracts" in app._manual_empty_folders
            assert scan_calls == []

            # 2. Choosing Discard & Switch clears manual state and switches workspace
            await pilot.press("ctrl+b")
            await _settle_modal(pilot)
            dir_modal_2 = app.screen
            assert isinstance(dir_modal_2, DirectorySelectModal)
            list(dir_modal_2.query(".btn-remove-source"))[0].press()
            await _settle_modal(pilot)
            dir_modal_2.query_one("#btn-confirm", Button).press()
            await _settle_modal(pilot)
            confirm_modal_2 = app.screen
            assert isinstance(confirm_modal_2, UnsavedWorkspaceSwitchModal)
            confirm_modal_2.query_one("#btn-confirm-switch", Button).press()
            await _settle_modal(pilot)

            assert app.source_dirs == [str(dir_two)]
            assert app.base_dir == str(dir_two)
            assert app.locked_files == {}
            assert app._manual_plan_edits == {}
            assert app._manual_empty_folders == set()
            assert scan_calls == [[str(dir_two)]]

        # Also verify narrow 58x24 viewport geometry on UnsavedWorkspaceSwitchModal
        app_narrow = AutoSorterTUI(
            settings=settings, base_dir=str(dir_one), skip_wizard=True
        )
        async with app_narrow.run_test(size=(58, 24)) as pilot:
            narrow_modal = UnsavedWorkspaceSwitchModal(
                new_sources=[str(dir_two)],
                modification_summary="2 locked files",
            )
            app_narrow.push_screen(narrow_modal)
            await _settle_modal(pilot)
            n_box = narrow_modal.query_one(ModalBox)
            assert n_box.styles.padding == Spacing(0, 1, 0, 1)
            assert n_box.max_scroll_y == 0
            assert inspect_tui_component(narrow_modal) == []

    asyncio.run(_run())
