"""Tests for scan exclusion diagnostics, CLI depth/hierarchy flags, Settings coupling, and picker safety/edit guards."""

from __future__ import annotations

import ast
import asyncio
import builtins
import contextlib
import io
import json
import os
from collections import Counter
from pathlib import Path
from typing import Any

import pytest
from textual.geometry import Spacing
from textual.widgets import Button, Input, Static, Switch, Tree

from app.config import AppSettings, Settings
from app.core.db_conn import clear_connection_cache
from app.core.pipeline import SortPipeline
from app.core.scanner import (
    ScanFilter,
    discover_existing_folders,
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

pytestmark = pytest.mark.xdist_group(name="tui_scan_daemon")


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
    assert diag["protected"] == 1  # VaultProtected only
    assert diag["app_bundle"] == 1  # Calculator.app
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
    assert "1 protected path" in summary_text
    assert "1 application bundle" in summary_text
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


def test_from_settings_reads_settings_json_once_and_merges_quarantine_prefixes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ScanFilter.from_settings(None) opens settings.json once when AppSettings._instance is None and preserves active-instance early return."""
    app_dir = tmp_path / "app_dir"
    app_dir.mkdir()
    settings_path = app_dir / "settings.json"
    settings_path.write_text(
        json.dumps(
            {
                "IGNORED_DIRS": ["vendor/", "cache*/"],
                "PROTECT_PROJECT_DIRS": False,
                "RESPECT_SORTIFYIGNORE": False,
                "QUARANTINE_DIR_NAME": "_Disk_Quarantine",
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("AUTOSORTER_APP_DIR", str(app_dir))

    prev_inst = getattr(AppSettings, "_instance", None)
    real_open: Any = builtins.open
    settings_open_count = 0

    def _counting_open(file: Any, *args: Any, **kwargs: Any) -> Any:
        nonlocal settings_open_count
        if isinstance(file, (str, os.PathLike)) and (
            os.path.abspath(os.fspath(file)) == os.path.abspath(str(settings_path))
        ):
            settings_open_count += 1
        return real_open(file, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", _counting_open)
    try:
        setattr(AppSettings, "_instance", None)
        filt = ScanFilter.from_settings(None, base_dir=str(tmp_path))
        assert settings_open_count == 1
        assert filt.ignored_dirs == ("vendor/", "cache*/")
        assert filt.protect_project_dirs is False
        assert filt.respect_sortifyignore is False
        assert "_Disk_Quarantine" in filt.quarantine_prefixes

        class _ActiveStub:
            IGNORED_DIRS = ["mem_only/"]
            PROTECT_PROJECT_DIRS = True
            RESPECT_SORTIFYIGNORE = True
            QUARANTINE_DIR_NAME = "_Active_Quarantine"

        setattr(AppSettings, "_instance", _ActiveStub())
        settings_open_count = 0
        filt_active = ScanFilter.from_settings(None, base_dir=str(tmp_path))
        assert settings_open_count == 1
        assert filt_active.ignored_dirs == ("mem_only/",)
        assert filt_active.protect_project_dirs is True
        assert filt_active.respect_sortifyignore is True
        assert "_Active_Quarantine" in filt_active.quarantine_prefixes
        assert "_Disk_Quarantine" in filt_active.quarantine_prefixes
    finally:
        setattr(AppSettings, "_instance", prev_inst)


def test_single_pass_directory_checks_rel_path_samples_and_api_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Directory predicates run once per directory across recursive scans and folder discovery while preserving diagnostics and public signatures."""
    ws = tmp_path / "single_pass_ws"
    ws.mkdir()

    # Descended tree (max_depth=1 descends into Allowed, skips Allowed/TooDeep)
    (ws / "Allowed" / "TooDeep").mkdir(parents=True)
    (ws / "Allowed" / "kept.txt").write_text("kept", encoding="utf-8")
    (ws / "Allowed" / "TooDeep" / "deep.txt").write_text("deep", encoding="utf-8")

    # Excluded directories covering every predicate branch
    prot_dir = ws / "VaultProtected"
    prot_dir.mkdir()
    (ws / "CustomBundle" / "Contents").mkdir(parents=True)
    (ws / "CustomBundle" / "Contents" / "Info.plist").write_text(
        "<plist/>", encoding="utf-8"
    )
    (ws / "ServiceRepo").mkdir()
    (ws / "ServiceRepo" / "pyproject.toml").write_text(
        "[project]\nname='svc'\n", encoding="utf-8"
    )
    (ws / "vendor" / "nested").mkdir(parents=True)
    (ws / "PartialDir.tmp").mkdir()
    (ws / "~$LockDir").mkdir()
    (ws / "DirOnlyIgnored").mkdir()
    (ws / "LinkRule.lnk").write_text("shortcut", encoding="utf-8")
    symlink_target = ws / "Allowed" / "kept.txt"
    symlink_created = False
    try:
        (ws / "SymlinkDirRule").symlink_to(symlink_target)
        symlink_created = True
    except OSError:
        symlink_created = False

    # Non-existent path probed with check_path (is_dir=None) vs should_preserve_dir (is_dir=True)
    ghost_dir_rule = ws / "DirOnlyIgnored_Ghost"
    (ws / ".sortifyignore").write_text(
        "DirOnlyIgnored/\nDirOnlyIgnored_Ghost/\nLinkRule.lnk/\nSymlinkDirRule/\n",
        encoding="utf-8",
    )

    tracked_methods = (
        "is_protected",
        "is_package_bundle",
        "is_project_dir",
        "is_ignored_dir",
        "is_sortifyignored",
        "matched_ignored_extension",
        "is_transient_lock",
    )
    call_counts: dict[str, Counter[str]] = {m: Counter() for m in tracked_methods}
    for method_name in tracked_methods:
        orig_method = getattr(ScanFilter, method_name)

        def _make_wrapper(name: str, fn):  # type: ignore[no-untyped-def]
            def _wrapped(
                self_obj: ScanFilter, path_str: str, *args: object, **kwargs: object
            ):  # type: ignore[no-untyped-def]
                norm = os.path.normcase(os.path.abspath(str(path_str)))
                call_counts[name][norm] += 1
                return fn(self_obj, path_str, *args, **kwargs)

            return _wrapped

        monkeypatch.setattr(
            ScanFilter, method_name, _make_wrapper(method_name, orig_method)
        )

    scan_filter = ScanFilter(
        protected_paths=[str(prot_dir)],
        ignored_dirs=["vendor/"],
        base_dir=str(ws),
        max_depth=1,
    )
    scanned = get_files_recursively(str(ws), scan_filter=scan_filter)
    expected_scanned = [str(Path("Allowed") / "kept.txt"), "LinkRule.lnk"]
    if symlink_created:
        expected_scanned.append("SymlinkDirRule")
    assert scanned == sorted(expected_scanned)

    dir_paths = [
        ws,
        ws / "Allowed",
        ws / "Allowed" / "TooDeep",
        prot_dir,
        ws / "CustomBundle",
        ws / "ServiceRepo",
        ws / "vendor",
        ws / "PartialDir.tmp",
        ws / "~$LockDir",
        ws / "DirOnlyIgnored",
    ]
    for d_path in dir_paths:
        norm_d = os.path.normcase(os.path.abspath(str(d_path)))
        for method_name in tracked_methods:
            assert call_counts[method_name][norm_d] <= 1, (
                f"{method_name} called {call_counts[method_name][norm_d]} times for {d_path}"
            )

    diag = scan_filter.diagnostics.to_dict()
    assert diag["max_depth"] == 1
    assert diag["samples"]["max_depth"] == ["Allowed/TooDeep"]
    assert diag["ignored_extension"] == 1  # .tmp
    assert diag["transient_lock"] == 1  # ~$LockDir
    assert diag["protected"] == 1  # VaultProtected
    assert diag["package_bundle"] == 1  # CustomBundle
    assert diag["project_dir"] == 1  # ServiceRepo
    assert diag["ignored_dir"] == 1  # vendor
    assert diag["sortifyignore"] == 1  # DirOnlyIgnored

    # Verify folder discovery also evaluates directory predicates once per candidate
    for counter in call_counts.values():
        counter.clear()
    cfg = Settings(
        PROTECTED_PATHS=[str(prot_dir)],
        IGNORED_DIRS=["vendor/"],
    )
    discovered_folders = discover_existing_folders(str(ws), settings=cfg)
    assert discovered_folders == ["Allowed"]
    for d_path in dir_paths:
        if d_path in (ws, ws / "Allowed" / "TooDeep"):
            continue
        norm_d = os.path.normcase(os.path.abspath(str(d_path)))
        for method_name in tracked_methods:
            assert call_counts[method_name][norm_d] <= 1, (
                f"discover_existing_folders called {method_name} {call_counts[method_name][norm_d]} times for {d_path}"
            )

    # Verify is_dir=None in check_path vs is_dir=True in should_preserve_dir
    flag_filter = ScanFilter(base_dir=str(ws), max_depth=1)
    assert flag_filter.check_path(str(ghost_dir_rule), base_dir=str(ws)) is None
    assert (
        flag_filter.should_preserve_dir(str(ghost_dir_rule), base_dir=str(ws)) is True
    )
    assert flag_filter.check_path("") == "empty"
    assert flag_filter.should_preserve_dir("") is False

    # Verify rel_path target guards run once and preserve first_seg and target_label diagnostic samples
    for counter in call_counts.values():
        counter.clear()
    rel_filter = ScanFilter(ignored_dirs=["vendor/"], base_dir=str(ws), max_depth=3)
    assert (
        get_files_recursively(str(ws), rel_path="vendor/nested", scan_filter=rel_filter)
        == []
    )
    assert rel_filter.diagnostics.to_dict()["samples"]["ignored_dir"] == ["vendor"]
    norm_vendor_nested = os.path.normcase(
        os.path.abspath(str(ws / "vendor" / "nested"))
    )
    for method_name in tracked_methods:
        assert call_counts[method_name][norm_vendor_nested] <= 1

    (ws / "Allowed" / "_Compliance_Quarantine").mkdir()
    quar_rel_filter = ScanFilter(base_dir=str(ws), max_depth=3)
    assert (
        get_files_recursively(
            str(ws),
            rel_path="Allowed/_Compliance_Quarantine",
            scan_filter=quar_rel_filter,
        )
        == []
    )
    assert quar_rel_filter.diagnostics.to_dict()["samples"]["quarantine"] == [
        "_Compliance_Quarantine"
    ]

    # Verify lazy app.config import and intact scanner API snapshot
    repo_root = Path(__file__).resolve().parents[1]
    scanner_src = (repo_root / "app" / "core" / "scanner.py").read_text(
        encoding="utf-8"
    )
    scanner_ast = ast.parse(scanner_src)
    top_level_imports = [
        node
        for node in scanner_ast.body
        if isinstance(node, (ast.Import, ast.ImportFrom))
    ]
    for imp in top_level_imports:
        if isinstance(imp, ast.ImportFrom):
            assert imp.module != "app.config"
        elif isinstance(imp, ast.Import):
            assert all(alias.name != "app.config" for alias in imp.names)

    from scripts.validate_signatures import _extract_module_signatures_from_tree

    snapshot_path = repo_root / "tests" / "snapshots" / "api" / "core" / "scanner.json"
    saved_snapshot = json.loads(snapshot_path.read_text(encoding="utf-8"))
    live_api = _extract_module_signatures_from_tree(scanner_ast)
    assert live_api["classes"] == saved_snapshot["classes"]
    assert live_api["functions"] == saved_snapshot["functions"]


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
            await app_narrow.push_screen(narrow_modal)
            await _settle_modal(pilot)
            n_box = narrow_modal.query_one(ModalBox)
            assert n_box.styles.padding == Spacing(0, 1, 0, 1)
            assert n_box.max_scroll_y == 0
            assert inspect_tui_component(narrow_modal) == []

    asyncio.run(_run())


def test_bounded_nested_file_counting_cap_and_symlink_safety(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Bounded nested-file counting stops at 500 regular files, ignores symlinks/junctions, and formats diagnostics."""
    from app.core import scanner as scanner_mod
    from app.core.scanner import (
        ScanDiagnostics,
        _count_skipped_nested_files,
        format_scan_diagnostics_items,
    )

    # 1. Exact count with symlink and junction exclusions
    ws = tmp_path / "symlink_ws"
    sub = ws / "Nested_Docs"
    (sub / "deep").mkdir(parents=True)
    (sub / "a.txt").write_text("alpha", encoding="utf-8")
    (sub / "b.txt").write_text("beta", encoding="utf-8")
    (sub / "deep" / "c.txt").write_text("gamma", encoding="utf-8")

    # External target for symlinks
    ext = tmp_path / "external_target"
    ext.mkdir()
    (ext / "ext1.txt").write_text("external 1", encoding="utf-8")
    (ext / "ext2.txt").write_text("external 2", encoding="utf-8")
    try:
        (sub / "link_dir").symlink_to(ext, target_is_directory=True)
        (sub / "link_file.txt").symlink_to(ext / "ext1.txt")
    except OSError:
        pass

    # Simulated Windows junction directory
    junction_dir = sub / "FakeJunction"
    junction_dir.mkdir()
    (junction_dir / "j1.txt").write_text("junction child", encoding="utf-8")
    orig_is_junction = scanner_mod.is_junction_entry

    def _fake_is_junction(entry: Any) -> bool:
        if getattr(entry, "name", "") == "FakeJunction":
            return True
        return orig_is_junction(entry)

    monkeypatch.setattr(scanner_mod, "is_junction_entry", _fake_is_junction)

    count, capped, visited = _count_skipped_nested_files(str(sub), max_files=500)
    assert count == 3
    assert capped is False
    assert visited >= 3

    # Direct file cap test
    cap_count, cap_flag, cap_visited = _count_skipped_nested_files(
        str(sub), max_files=2
    )
    assert cap_count == 2
    assert cap_flag is True
    assert cap_visited >= 2

    # Direct entry cap test
    entry_count, entry_capped, entry_visited = _count_skipped_nested_files(
        str(sub), max_files=500, max_entries=2
    )
    assert entry_capped is True
    assert entry_visited <= 2
    assert entry_count <= 2

    # Symlink root returns (0, False, 0)
    sym_root = tmp_path / "sym_root"
    try:
        sym_root.symlink_to(sub, target_is_directory=True)
        assert _count_skipped_nested_files(str(sym_root)) == (0, False, 0)
    except OSError:
        pass

    # 2. Full scan enforces 500-file cap across multiple skipped subfolders
    big_ws = tmp_path / "big_ws"
    dir_a = big_ws / "Dir_A"
    dir_b = big_ws / "Dir_B"
    dir_a.mkdir(parents=True)
    dir_b.mkdir(parents=True)
    for idx in range(500):
        (dir_a / f"f_{idx:03d}.txt").write_text("x", encoding="utf-8")
    (dir_b / "overflow_1.txt").write_text("y", encoding="utf-8")
    (dir_b / "overflow_2.txt").write_text("z", encoding="utf-8")

    scan_filter = ScanFilter(base_dir=str(big_ws), max_depth=0)
    assert get_files_recursively(str(big_ws), scan_filter=scan_filter) == []
    diag = scan_filter.diagnostics.to_dict()
    assert diag["max_depth"] == 2
    assert diag["max_depth_files"] == 500
    assert diag["max_depth_files_capped"] is True

    items = format_scan_diagnostics_items(diag)
    assert any("500+ nested files" in item for item in items)

    # Merge preserves count and capped flag from both ScanDiagnostics and dict
    merged = ScanDiagnostics(effective_max_depth=0)
    merged.merge(diag)
    merged_dict = merged.to_dict()
    assert merged_dict["max_depth_files"] == 500
    assert merged_dict["max_depth_files_capped"] is True

    # 3. Shared per-scan entry budget stops probing skipped subtrees full of empty directories
    empty_tree_ws = tmp_path / "empty_dirs_ws"
    skipped_empty_a = empty_tree_ws / "Many_Empty_A"
    skipped_empty_b = empty_tree_ws / "Many_Empty_B"
    skipped_empty_a.mkdir(parents=True)
    skipped_empty_b.mkdir(parents=True)
    (empty_tree_ws / "top_level.txt").write_text("top level doc", encoding="utf-8")
    entry_cap = scanner_mod._MAX_DEPTH_PROBE_ENTRY_CAP
    for idx in range(entry_cap + 100):
        (skipped_empty_a / f"empty_{idx:04d}").mkdir()
    (skipped_empty_b / "unreached.txt").write_text(
        "should not be probed", encoding="utf-8"
    )

    empty_filter = ScanFilter(base_dir=str(empty_tree_ws), max_depth=0)
    discovered = get_files_recursively(str(empty_tree_ws), scan_filter=empty_filter)
    assert len(discovered) == 1
    assert empty_filter.diagnostics._max_depth_probe_entries <= entry_cap
    empty_diag = empty_filter.diagnostics.to_dict()
    assert empty_diag["max_depth"] == 2
    assert empty_diag["max_depth_files"] == 0
    assert empty_diag["max_depth_files_capped"] is True
    empty_items = format_scan_diagnostics_items(empty_diag)
    assert any("0+ nested files" in item for item in empty_items)

    # 4. Shared entry budget also charges each skipped root so >1000 empty sibling dirs stay bounded
    siblings_ws = tmp_path / "empty_siblings_ws"
    siblings_ws.mkdir()
    (siblings_ws / "top_level.txt").write_text("top level doc", encoding="utf-8")
    sibling_count = entry_cap + 50
    for idx in range(sibling_count):
        (siblings_ws / f"sib_{idx:04d}").mkdir()

    probed_roots: list[str] = []
    real_scandir = os.scandir

    def _tracking_scandir(path: Any = ".") -> Any:
        path_str = os.fspath(path)
        if os.path.dirname(os.path.abspath(path_str)) == os.path.abspath(
            str(siblings_ws)
        ):
            probed_roots.append(path_str)
        return real_scandir(path)

    monkeypatch.setattr(scanner_mod.os, "scandir", _tracking_scandir)
    siblings_filter = ScanFilter(base_dir=str(siblings_ws), max_depth=0)
    siblings_discovered = get_files_recursively(
        str(siblings_ws), scan_filter=siblings_filter
    )
    assert siblings_discovered == ["top_level.txt"]
    assert len(probed_roots) <= entry_cap
    assert siblings_filter.diagnostics._max_depth_probe_entries <= entry_cap
    siblings_diag = siblings_filter.diagnostics.to_dict()
    assert siblings_diag["max_depth"] == sibling_count
    assert siblings_diag["max_depth_files"] == 0
    assert siblings_diag["max_depth_files_capped"] is True
    assert any(
        "0+ nested files" in item
        for item in format_scan_diagnostics_items(siblings_diag)
    )


def test_cli_non_empty_mixed_folder_skipped_subfolder_notices(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """CLI scan, sort --dry-run, and live sort surface skipped subfolders on stderr for non-empty workspaces while respecting --quiet and --json."""
    app_dir = tmp_path / "app_dir"
    keys_dir = tmp_path / "keys_dir"
    app_dir.mkdir()
    keys_dir.mkdir()

    def _make_mixed_ws(name: str) -> Path:
        ws = tmp_path / name
        (ws / "Archive_Subfolder").mkdir(parents=True)
        (ws / "loose_invoice.txt").write_text(
            "Quarterly invoice billing statement payment due", encoding="utf-8"
        )
        for i in range(1, 4):
            (ws / "Archive_Subfolder" / f"nested_doc_{i}.txt").write_text(
                f"Nested document {i} financial report", encoding="utf-8"
            )
        return ws

    ws_scan = _make_mixed_ws("mixed_scan")

    # 1. Human `scan` on non-empty mixed folder
    code, out, err = _invoke_cli_inproc(
        [
            "scan",
            str(ws_scan),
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
    assert "loose_invoice.txt" in out
    assert "Skipped 1 subfolder" in err
    assert "Archive_Subfolder" in err
    assert "3 nested files" in err
    assert "--max-depth 5" in err

    # 2. Human `sort --dry-run` on non-empty mixed folder
    code, out_dry, err_dry = _invoke_cli_inproc(
        [
            "sort",
            str(ws_scan),
            "--dry-run",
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
    assert "loose_invoice.txt" in out_dry
    assert "Skipped 1 subfolder" in err_dry
    assert "Archive_Subfolder" in err_dry
    assert "3 nested files" in err_dry
    assert "--max-depth 5" in err_dry

    # 3. `--quiet` suppresses stderr notice while preserving stdout plan
    code, out_q, err_q = _invoke_cli_inproc(
        [
            "scan",
            str(ws_scan),
            "--quiet",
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
    assert "loose_invoice.txt" in out_q
    assert "--max-depth 5" not in err_q
    assert "Skipped 1 subfolder" not in err_q

    # 4. `--json` emits strictly valid JSON with nested-file counts and no extra stdout text
    code, out_json, _err_json = _invoke_cli_inproc(
        [
            "scan",
            str(ws_scan),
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
    payload = json.loads(out_json)
    assert payload["files_scanned"] == 1
    assert payload["scan_diagnostics"]["max_depth"] == 1
    assert payload["scan_diagnostics"]["max_depth_files"] == 3
    assert payload["scan_diagnostics"]["max_depth_files_capped"] is False

    # 5. Live `sort` on non-empty mixed folder emits skipped-subfolder notice on stderr
    ws_live = _make_mixed_ws("mixed_live")
    code, out_live, err_live = _invoke_cli_inproc(
        [
            "sort",
            str(ws_live),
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
    assert "loose_invoice.txt" in out_live
    assert "Skipped 1 subfolder" in err_live
    assert "Archive_Subfolder" in err_live
    assert "3 nested files" in err_live
    assert "--max-depth 5" in err_live

    # 6. Live `sort --quiet` suppresses stderr notice
    ws_live_q = _make_mixed_ws("mixed_live_quiet")
    code, out_live_q, err_live_q = _invoke_cli_inproc(
        [
            "sort",
            str(ws_live_q),
            "--quiet",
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
    assert "loose_invoice.txt" in out_live_q
    assert "--max-depth 5" not in err_live_q
    assert "Skipped 1 subfolder" not in err_live_q

    # 7. At --max-depth 5 with a subfolder beyond depth 5, notice recommends a higher supported depth
    ws_deep5 = tmp_path / "mixed_depth5"
    deep5_sub = ws_deep5 / "d1" / "d2" / "d3" / "d4" / "d5" / "d6"
    deep5_sub.mkdir(parents=True)
    (ws_deep5 / "root_invoice.txt").write_text(
        "Quarterly invoice billing statement payment due", encoding="utf-8"
    )
    (deep5_sub / "deep_report.txt").write_text(
        "Deep financial report beyond depth five", encoding="utf-8"
    )
    code, out_d5, err_d5 = _invoke_cli_inproc(
        [
            "scan",
            str(ws_deep5),
            "--max-depth",
            "5",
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
    assert "root_invoice.txt" in out_d5
    assert "deep_report.txt" not in out_d5
    assert "Skipped 1 subfolder" in err_d5
    assert "at Max Scan Depth 5" in err_d5
    assert "--max-depth 5" not in err_d5
    assert "--max-depth 10" in err_d5

    # Following the recommended --max-depth 10 reaches the previously skipped subfolder
    code, out_d10, err_d10 = _invoke_cli_inproc(
        [
            "scan",
            str(ws_deep5),
            "--max-depth",
            "10",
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
    assert "root_invoice.txt" in out_d10
    assert "deep_report.txt" in out_d10
    assert "Skipped 1 subfolder" not in err_d10

    # 8. At the maximum supported depth (20), notice omits the --max-depth rescan tip
    ws_deep20 = tmp_path / "mixed_depth20"
    deep20_sub = ws_deep20
    for level in range(1, 22):
        deep20_sub = deep20_sub / f"l{level:02d}"
    deep20_sub.mkdir(parents=True)
    (ws_deep20 / "root_doc.txt").write_text(
        "Quarterly invoice billing statement payment due", encoding="utf-8"
    )
    (deep20_sub / "abyss_doc.txt").write_text(
        "Financial report beyond maximum supported depth", encoding="utf-8"
    )
    code, out_d20, err_d20 = _invoke_cli_inproc(
        [
            "scan",
            str(ws_deep20),
            "--max-depth",
            "20",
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
    assert "root_doc.txt" in out_d20
    assert "abyss_doc.txt" not in out_d20
    assert "Skipped 1 subfolder" in err_d20
    assert "at Max Scan Depth 20" in err_d20
    assert "--max-depth" not in err_d20
    assert "Tip:" not in err_d20


def test_tui_mixed_folder_depth_badge_summary_footer_and_rescan(
    tmp_path: Path,
) -> None:
    """TUI non-empty mixed scan displays depth badge, announcement, tree summary note, and footer D binding, and [D] rescans cleanly."""
    from textual.widgets import Footer

    ws = tmp_path / "tui_mixed_ws"
    (ws / "Unsorted_Batch").mkdir(parents=True)
    (ws / "loose_note.txt").write_text(
        "Quarterly budget summary for loose top level file", encoding="utf-8"
    )
    (ws / "Unsorted_Batch" / "acme_invoice.txt").write_text(
        "Invoice payment billing statement for Acme Corp", encoding="utf-8"
    )
    (ws / "Unsorted_Batch" / "annual_tax_2024.txt").write_text(
        "Annual federal income tax return refund summary", encoding="utf-8"
    )
    (ws / "Unsorted_Batch" / "flight_itinerary.txt").write_text(
        "Airline boarding pass flight itinerary reservation confirmation",
        encoding="utf-8",
    )

    settings_file = tmp_path / "settings.json"
    settings = AppSettings(filepath=str(settings_file))
    settings._settings_model.AI_CONSENT_GRANTED = False

    async def _wait_for_scan(app: AutoSorterTUI, pilot: Any) -> None:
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
        announcements: list[str] = []
        orig_announce = app.announce

        def _capture_announce(message: str, *args: Any, **kwargs: Any) -> Any:
            announcements.append(str(message))
            return orig_announce(message, *args, **kwargs)

        app.announce = _capture_announce  # type: ignore[method-assign]

        async with app.run_test(size=(80, 24)) as pilot:
            # Verify footer keeps ? Help in shown bindings without crowding it out with D
            footer = app.query_one(Footer)
            shown_bindings = [
                (b.key, b.description)
                for (_, b, _enabled, _tip) in app.screen.active_bindings.values()
                if b.show
            ]
            assert ("question_mark", "Help") in shown_bindings
            assert ("D", "Scan Subfolders") not in shown_bindings
            assert footer.region.width == 80

            # Initial scan at default depth 0 on mixed folder
            app.action_scan_directory()
            await _wait_for_scan(app, pilot)

            status_text = str(app.query_one("#status-bar", Static).render())
            assert "[Depth 0: 1 skipped]" in status_text
            assert any(
                "1 subfolder skipped" in m and "3 nested files" in m and "[D]" in m
                for m in announcements
            )

            summary_lbl = app.query_one("#tree-summary-label", Static)
            summary_text = str(summary_lbl.render())
            assert (
                "1 skipped [D]" in summary_text
                or "1 subfolder skipped [D]" in summary_text
            )
            assert len(summary_text) <= summary_lbl.region.width

            # Calling update_status with prior depth badge text does not duplicate badge
            app.update_status(status_text)
            dedup_status = str(app.query_one("#status-bar", Static).render())
            assert dedup_status.count("[Depth 0: 1 skipped]") == 1

            # Press [D] to rescan subfolders at depth 5
            tree = app.query_one("#plan-tree", Tree)
            tree.focus()
            await pilot.pause()
            await pilot.press("D")
            await _wait_for_scan(app, pilot)

            assert app.settings.SCAN_MAX_DEPTH == 5
            all_plan_files = app._collect_file_nodes_from_dict(app.plan)
            assert len(all_plan_files) == 4

            status_after = str(app.query_one("#status-bar", Static).render())
            assert "[Depth: 5]" in status_after
            assert "skipped]" not in status_after

            summary_after = str(app.query_one("#tree-summary-label", Static).render())
            assert "skipped [D]" not in summary_after

            # Persisted settings.json remains untouched at default depth 0
            reloaded = AppSettings(filepath=str(settings_file))
            assert reloaded.SCAN_MAX_DEPTH == 0

        # Also verify 100-column layout: footer keeps ? Help visible/unclipped and tree summary shows readable [D] hint
        from app.ui.modals.edit import NewFolderModal

        settings_100 = AppSettings(filepath=str(settings_file))
        settings_100._settings_model.AI_CONSENT_GRANTED = False
        app_100 = AutoSorterTUI(
            settings=settings_100,
            base_dir=str(ws),
            skip_wizard=True,
        )
        async with app_100.run_test(size=(100, 30)) as pilot:
            app_100.action_scan_directory()
            await _wait_for_scan(app_100, pilot)

            summary_100 = app_100.query_one("#tree-summary-label", Static)
            summary_100_text = str(summary_100.render())
            assert "1 subfolder skipped [D]" in summary_100_text
            assert len(summary_100_text) <= summary_100.region.width

            # Open NewFolderModal (matching the 100-column modal snapshot) and confirm ? Help fits unclipped
            app_100.push_screen(NewFolderModal("NewFolder"))
            await pilot.pause(0.1)
            footer_100 = app_100.query_one(Footer)
            help_keys = [
                child
                for child in footer_100.children
                if getattr(child, "key", "") == "question_mark"
                and getattr(child, "description", "") == "Help"
            ]
            assert len(help_keys) == 1
            assert help_keys[0].region.right <= 100

    asyncio.run(_run())
