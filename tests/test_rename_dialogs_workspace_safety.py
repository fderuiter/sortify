"""Tests aligning RenameModal and ReassignModal with workspace safety rules."""

import os
from pathlib import Path

import pytest
from textual.widgets import Button, Input, Label, Static, Tree

from smart_autosorter.config import AppSettings
from smart_autosorter.core.file_renamer import FileRenamerEngine
from smart_autosorter.core.pattern_formatter import PatternTokenFormatter
from smart_autosorter.core.session import AppSession
from smart_autosorter.ui.modals.edit import (
    ReassignModal,
    RenameModal,
    resolve_workspace_subfolder,
)
from smart_autosorter.ui.tui import AutoSorterTUI


def _set_mtime(path: Path, year: int, month: int, day: int) -> None:
    """Pin file modification date for deterministic {date} tests."""
    import datetime

    ts = datetime.datetime(year, month, day, 12, 0, 0).timestamp()
    os.utime(path, (ts, ts))


def test_pattern_formatter_unknown_tokens_and_nested_category_parity() -> None:
    """Req 2 & Req 3: Detect unknown brace tokens and format nested {category} identically."""
    assert (
        PatternTokenFormatter.find_unknown_tokens(
            "{date}_{year}_{month}_{day}_{keywords}"
        )
        == []
    )
    assert PatternTokenFormatter.find_unknown_tokens("{date}_{bogus}_{foo-bar}_{}") == [
        "{bogus}",
        "{foo-bar}",
        "{}",
    ]

    nested_res = PatternTokenFormatter.format_pattern(
        "{category}_{original}",
        metadata={
            "category": "Financial/Payroll",
            "original": "scan_01",
            "extension": ".txt",
        },
    )
    leaf_res = PatternTokenFormatter.format_pattern(
        "{category}_{original}",
        metadata={
            "category": "Payroll",
            "original": "scan_01",
            "extension": ".txt",
        },
    )
    assert nested_res == "Payroll_scan_01.txt"
    assert nested_res == leaf_res

    # Case-insensitive extension preservation prevents .TXT.txt double-append
    upper_ext_res = PatternTokenFormatter.format_pattern(
        "report.TXT",
        fallback_original="scan_01.txt",
    )
    assert upper_ext_res == "report.TXT"


def test_file_renamer_attaches_keywords_and_matches_modal_nested_category(
    tmp_path: Path,
) -> None:
    """Req 1 & Req 2: FileRenamerEngine attaches keywords and matches RenameModal {category}."""
    ws = tmp_path / "ws"
    ws.mkdir()
    f1 = ws / "scan_01.txt"
    f2 = ws / "scan_02.txt"
    f1.write_text("Quarterly Payroll Audit Summary Report", encoding="utf-8")
    f2.write_text("Annual Dental Insurance Policy Coverage", encoding="utf-8")
    _set_mtime(f1, 2026, 3, 15)
    _set_mtime(f2, 2026, 3, 15)

    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    settings.RENAME_PATTERN = "{category}_{original}"
    settings.CONTEXTUAL_RENAMING = False

    plan = {
        "Financial": {
            "Payroll": {
                "scan_01.txt": {
                    "__type__": "file",
                    "source_path": "scan_01.txt",
                    "filepath": str(f1),
                    "folder": "Financial/Payroll",
                },
                "scan_02.txt": {
                    "__type__": "file",
                    "source_path": "scan_02.txt",
                    "filepath": str(f2),
                    "folder": "Financial/Payroll",
                },
            }
        }
    }
    docs_map = {
        "scan_01.txt": "Quarterly Payroll Audit Summary Report",
        "scan_02.txt": "Annual Dental Insurance Policy Coverage",
    }

    renamer = FileRenamerEngine(runtime_settings=settings)
    renamer.process_sorting_plan(plan, documents_map=docs_map, base_dir=str(ws))

    node1 = plan["Financial"]["Payroll"]["scan_01.txt"]
    node2 = plan["Financial"]["Payroll"]["scan_02.txt"]
    assert node1.get("keywords")
    assert node2.get("keywords")
    assert node1["keywords"] != node2["keywords"]
    assert node1["target_filename"] == "Payroll_scan_01.txt"

    modal_single = RenameModal(
        title="Rename File: scan_01.txt",
        current_name="scan_01",
        extension=".txt",
        category="Financial/Payroll",
        file_date="2026-03-15",
        original_name="scan_01",
        keywords=str(node1["keywords"]),
    )
    assert (
        modal_single._evaluate_preview("{category}_{original}")
        == node1["target_filename"]
    )


@pytest.mark.anyio
async def test_batch_keywords_rename_and_execute_stays_enabled(tmp_path: Path) -> None:
    """AC 1 & AC 4: Batch {date}_{keywords} previews/applies distinct keywords and keeps Ctrl+E active."""
    ws = tmp_path / "batch_kw_ws"
    ws.mkdir()
    f1 = ws / "scan_01.txt"
    f2 = ws / "scan_02.txt"
    f1.write_text("Quarterly Payroll Audit Summary", encoding="utf-8")
    f2.write_text("Annual Dental Insurance Policy", encoding="utf-8")
    _set_mtime(f1, 2026, 3, 15)
    _set_mtime(f2, 2026, 3, 15)

    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    settings._settings_model.AI_CONSENT_GRANTED = True
    settings.RENAME_PATTERN = ""

    app = AutoSorterTUI(settings=settings, base_dir=str(ws))
    app.plan = {
        "Financial": {
            "Payroll": {
                "scan_01.txt": {
                    "__type__": "file",
                    "source_path": "scan_01.txt",
                    "filepath": str(f1),
                    "folder": "Financial/Payroll",
                    "file_date": "2026-03-15",
                    "keywords": "quarterly_payroll_audit",
                    "is_checked": True,
                    "is_selected": True,
                },
                "scan_02.txt": {
                    "__type__": "file",
                    "source_path": "scan_02.txt",
                    "filepath": str(f2),
                    "folder": "Financial/Payroll",
                    "file_date": "2026-03-15",
                    "keywords": "annual_dental_insurance",
                    "is_checked": True,
                    "is_selected": True,
                },
            }
        }
    }

    async with app.run_test(size=(110, 32)) as pilot:
        app.rebuild_tree(run_validation=True)
        await pilot.pause()
        app.action_toggle_select_all()
        await pilot.pause()

        app.action_rename_node()
        await pilot.pause()
        await pilot.pause()

        modal = app.screen
        assert isinstance(modal, RenameModal)

        # Verify token help includes {year}, {month}, {day} and batch Reset button exists
        token_help = str(modal.query_one(".token-help", Label).render())
        assert "{year}" in token_help
        assert "{month}" in token_help
        assert "{day}" in token_help
        assert modal.query_one("#btn-reset-original", Button) is not None

        name_inp = modal.query_one("#input-name", Input)
        name_inp.value = "{date}_{keywords}"
        await pilot.pause()
        await pilot.pause()

        previews = modal.get_batch_previews("{date}_{keywords}")
        assert previews == [
            "2026-03-15_quarterly_payroll_audit.txt",
            "2026-03-15_annual_dental_insurance.txt",
        ]

        modal.action_confirm()
        await pilot.pause()
        await pilot.pause()

        payroll = app.plan["Financial"]["Payroll"]
        assert "2026-03-15_quarterly_payroll_audit.txt" in payroll
        assert "2026-03-15_annual_dental_insurance.txt" in payroll

        btn_exec = app.query_one("#btn-execute", Button)
        alert_banner = app.query_one("#alert-banner", Static)
        assert btn_exec.disabled is False
        assert not alert_banner.has_class("alert-critical")


@pytest.mark.anyio
async def test_inline_validation_blocks_unknown_token_extension_edit_and_external_paths(
    tmp_path: Path,
) -> None:
    """AC 3 & AC 4: Unknown tokens, extension edits, and external paths block inline before confirmation."""
    ws = tmp_path / "val_ws"
    ws.mkdir()
    ext_dir = tmp_path / "external_backup"
    ext_dir.mkdir()
    f1 = ws / "scan_01.txt"
    f1.write_text("Quarterly Payroll Audit", encoding="utf-8")

    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    settings._settings_model.AI_CONSENT_GRANTED = True
    app = AutoSorterTUI(settings=settings, base_dir=str(ws))
    app.plan = {
        "Inbox": {
            "scan_01.txt": {
                "__type__": "file",
                "source_path": "scan_01.txt",
                "filepath": str(f1),
                "folder": "Inbox",
                "is_checked": True,
            }
        }
    }

    # Unit checks for resolve_workspace_subfolder
    rel_ok, err_ok = resolve_workspace_subfolder(str(ws / "Archive" / "2026"), str(ws))
    assert rel_ok == "Archive/2026"
    assert err_ok is None
    rel_bad, err_bad = resolve_workspace_subfolder(str(ext_dir), str(ws))
    assert rel_bad is None
    assert err_bad and "Ctrl+B" in err_bad
    rel_win, err_win = resolve_workspace_subfolder(r"D:\External\Archive", str(ws))
    assert rel_win is None
    assert err_win and "Ctrl+B" in err_win

    async with app.run_test(size=(100, 30)) as pilot:
        app.rebuild_tree(run_validation=True)
        await pilot.pause()

        tree = app.query_one("#plan-tree", Tree)
        inbox_node = tree.root.children[0]
        app.active_tree_node = inbox_node.children[0]

        app.action_rename_node()
        await pilot.pause()
        await pilot.pause()
        modal = app.screen
        assert isinstance(modal, RenameModal)

        name_inp = modal.query_one("#input-name", Input)
        dest_inp = modal.query_one("#input-destination", Input)
        warn_lbl = modal.query_one("#warning-collision", Label)

        # 1. Unknown token blocked inline
        name_inp.value = "{date}_{unknown_tok}"
        await pilot.pause()
        await pilot.pause()
        assert warn_lbl.has_class("modal-error")
        assert "{unknown_tok}" in str(warn_lbl.render())
        modal.action_confirm()
        await pilot.pause()
        assert app.screen is modal

        # 2. Extension change blocked inline (explicit .bak and {extension}.bak)
        for bad_pattern in ("report.bak", "{stem}.pdf", "{stem}{extension}.bak"):
            name_inp.value = bad_pattern
            await pilot.pause()
            await pilot.pause()
            assert warn_lbl.has_class("modal-error")
            assert "locked" in str(warn_lbl.render()).lower()
            modal.action_confirm()
            await pilot.pause()
            assert app.screen is modal

        # 3. External path blocked inline
        name_inp.value = "clean_report"
        dest_inp.value = str(ext_dir)
        await pilot.pause()
        await pilot.pause()
        assert warn_lbl.has_class("modal-error")
        assert "Ctrl+B" in str(warn_lbl.render())
        modal.action_confirm()
        await pilot.pause()
        assert app.screen is modal

        # 4. In-workspace absolute path normalizes to relative subfolder and confirms cleanly
        dest_inp.value = str(ws / "Financial" / "Payroll")
        await pilot.pause()
        await pilot.pause()
        assert not warn_lbl.has_class("modal-error")
        modal.action_confirm()
        await pilot.pause()
        await pilot.pause()

        assert "clean_report.txt" in app.plan["Financial"]["Payroll"]
        assert app.query_one("#btn-execute", Button).disabled is False
        assert not app.query_one("#alert-banner", Static).has_class("alert-critical")

        # 5. ReassignModal blocks external path inline and normalizes in-workspace absolute path
        app.action_reassign_selected()
        await pilot.pause()
        await pilot.pause()
        rmodal = app.screen
        assert isinstance(rmodal, ReassignModal)

        target_inp = rmodal.query_one("#input-target-folder", Input)
        rwarn = rmodal.query_one("#warning-collision", Label)
        target_inp.value = str(ext_dir)
        await pilot.pause()
        await pilot.pause()
        assert rwarn.has_class("modal-error")
        assert "Ctrl+B" in str(rwarn.render())
        rmodal.action_confirm()
        await pilot.pause()
        assert app.screen is rmodal

        target_inp.value = str(ws / "Legal" / "Archive")
        await pilot.pause()
        await pilot.pause()
        assert not rwarn.has_class("modal-error")
        rmodal.action_confirm()
        await pilot.pause()
        await pilot.pause()

        assert "clean_report.txt" in app.plan["Legal"]["Archive"]
        assert app.query_one("#btn-execute", Button).disabled is False
        assert not app.query_one("#alert-banner", Static).has_class("alert-critical")


@pytest.mark.anyio
async def test_alt_r_single_and_batch_reset_persists_across_rescan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC 5: Single and batch Alt+R resets restore original names and survive CONTEXTUAL_RENAMING rescans."""
    app_dir = tmp_path / "app_data"
    app_dir.mkdir()
    monkeypatch.setenv("AUTOSORTER_APP_DIR", str(app_dir))
    monkeypatch.setenv("PYTHON_KEYRING_BACKEND", "keyring.backends.fail.Keyring")

    ws = tmp_path / "reset_ws"
    ws.mkdir()
    f1 = ws / "scan_01.txt"
    f2 = ws / "scan_02.txt"
    f1.write_text("Quarterly Payroll Audit Summary Report", encoding="utf-8")
    f2.write_text("Annual Dental Insurance Policy Coverage", encoding="utf-8")

    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    settings._settings_model.AI_CONSENT_GRANTED = True
    settings.CONTEXTUAL_RENAMING = True
    settings.KEYWORD_RULES = {"payroll": "Financial", "dental": "Financial"}

    session = AppSession(settings, base_dir=str(ws))
    try:
        session.db.upsert_document(
            str(ws),
            "scan_01.txt",
            "hash1",
            "Quarterly Payroll Audit Summary Report",
        )
        session.db.upsert_document(
            str(ws),
            "scan_02.txt",
            "hash2",
            "Annual Dental Insurance Policy Coverage",
        )
        session.db_worker.execute_write(lambda: None)

        analyzer = session.analyzer
        initial_plan = analyzer.generate_sorting_plan(
            str(ws), runtime_settings=settings
        )
        assert "Financial" in initial_plan
        # Both poorly named files received contextual rename proposals
        fin_nodes = initial_plan["Financial"]
        assert any(
            isinstance(v, dict)
            and v.get("source_path") == "scan_01.txt"
            and v.get("target_filename") != "scan_01.txt"
            for v in fin_nodes.values()
        )
        assert any(
            isinstance(v, dict)
            and v.get("source_path") == "scan_02.txt"
            and v.get("target_filename") != "scan_02.txt"
            for v in fin_nodes.values()
        )

        app = AutoSorterTUI(settings=settings, base_dir=str(ws))
        app.app_session = session
        app.plan = (
            initial_plan.model_dump()
            if hasattr(initial_plan, "model_dump")
            else dict(initial_plan)
        )

        async with app.run_test(size=(100, 30)) as pilot:
            app.rebuild_tree(run_validation=True)
            await pilot.pause()
            app.action_toggle_select_all()
            await pilot.pause()

            # Trigger batch rename dialog and press Alt+R
            app.action_rename_node()
            await pilot.pause()
            await pilot.pause()
            modal = app.screen
            assert isinstance(modal, RenameModal)

            modal.action_reset_original()
            await pilot.pause()
            await pilot.pause()

            assert "scan_01.txt" in app.plan["Financial"]
            assert "scan_02.txt" in app.plan["Financial"]
            assert app.plan["Financial"]["scan_01.txt"].get("target_filename") is None
            assert app.plan["Financial"]["scan_02.txt"].get("target_filename") is None

        session.db_worker.execute_write(lambda: None)
        # Deferred persistence: SQLite is untouched until execution flush
        assert session.db.get_user_verified_target_name(str(ws), "scan_01.txt") is None
        assert session.db.get_user_verified_target_name(str(ws), "scan_02.txt") is None
        assert app._pending_persistence.verified_paths

        app._pending_persistence.flush_to_storage(app, flush_all=True)
        session.db_worker.execute_write(lambda: None)
        assert (
            session.db.get_user_verified_target_name(str(ws), "scan_01.txt")
            == "scan_01.txt"
        )
        assert (
            session.db.get_user_verified_target_name(str(ws), "scan_02.txt")
            == "scan_02.txt"
        )

        # Rescan under CONTEXTUAL_RENAMING=True: original names MUST be preserved!
        rescanned_plan = analyzer.generate_sorting_plan(
            str(ws), runtime_settings=settings
        )
        rescanned_fin = rescanned_plan["Financial"]
        assert "scan_01.txt" in rescanned_fin
        assert "scan_02.txt" in rescanned_fin
        assert rescanned_fin["scan_01.txt"].get("target_filename") in (
            None,
            "scan_01.txt",
        )
        assert rescanned_fin["scan_02.txt"].get("target_filename") in (
            None,
            "scan_02.txt",
        )
    finally:
        session.close()


@pytest.mark.anyio
async def test_rename_modal_responsive_80x24_and_narrow_layout() -> None:
    """Constraint: Batch and single RenameModal fit 80x24 compact and 58x24 narrow terminals."""
    settings = AppSettings()
    settings._settings_model.AI_CONSENT_GRANTED = True
    app = AutoSorterTUI(settings=settings)

    files = [
        {
            "key": "scan_01.txt",
            "folder": "Financial/Payroll",
            "date": "2026-03-15",
            "keywords": "quarterly_payroll_audit",
        },
        {
            "key": "scan_02.txt",
            "folder": "Financial/Payroll",
            "date": "2026-03-15",
            "keywords": "annual_dental_insurance",
        },
    ]

    async with app.run_test(size=(80, 24)) as pilot:
        modal = RenameModal(
            title="Batch Rename (2 files)",
            current_name="{date}_{keywords}",
            category="Financial/Payroll",
            files=files,
        )
        await app.push_screen(modal)
        await pilot.pause()
        await pilot.pause()

        assert modal.has_class("compact")
        for btn_id in ("#btn-reset-original", "#btn-cancel", "#btn-confirm"):
            btn = modal.query_one(btn_id, Button)
            assert btn.region.right <= 80
            assert btn.region.bottom <= 24

        await pilot.resize_terminal(58, 24)
        await pilot.pause()
        await pilot.pause()
        assert modal.has_class("narrow")
        for btn_id in ("#btn-reset-original", "#btn-cancel", "#btn-confirm"):
            btn = modal.query_one(btn_id, Button)
            assert btn.region.right <= 58
            assert btn.region.bottom <= 24
