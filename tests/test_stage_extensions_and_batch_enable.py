"""Tests for extension staging, multi-part archive routing, batch activation, and CLI/TUI workflows."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from textual.widgets import Button, Checkbox, DataTable, Input, Label

from smart_autosorter.config import AppSettings
from smart_autosorter.core.metadata import get_extension_category_target
from smart_autosorter.core.rule_importers import ImportResult, SortifyRuleImporter
from smart_autosorter.core.rule_scopes import (
    FOLDER_SCOPE_RULE_KEYS,
    resolve_scoped_settings,
)
from smart_autosorter.core.rule_templates import (
    BUILTIN_STARTER_TEMPLATES,
    apply_starter_templates,
    build_starter_template_preview_rows,
    export_active_rules,
    get_starter_template_status,
)
from smart_autosorter.ui.modals.rules import (
    ActiveRuleManagerModal,
    RuleImportModal,
    TemplateGalleryModal,
)
from smart_autosorter.ui.tui import AutoSorterTUI


def _run_cli(args: list[str], *, cwd: Path | None = None) -> tuple[int, str, str]:
    proc = subprocess.run(
        [sys.executable, "-m", "smart_autosorter.main", *args],
        cwd=str(cwd) if cwd else None,
        capture_output=True,
        text=True,
        check=False,
    )
    return proc.returncode, proc.stdout, proc.stderr


def test_multipart_archive_suffix_routing_before_single_dot(tmp_path):
    """Activating developer_workspace routes release-1.0.tar.gz and release-1.0.tgz to Dev/Archives."""
    settings = AppSettings(filepath=str(tmp_path / "settings.json"))

    # Before activating developer_workspace, .tar.gz falls back to Archives
    assert get_extension_category_target("release-1.0.tar.gz", settings) == "Archives"

    # Activate developer_workspace
    apply_starter_templates(settings, ["developer_workspace"], stage_disabled=False)

    assert (
        get_extension_category_target("release-1.0.tar.gz", settings) == "Dev/Archives"
    )
    assert get_extension_category_target("release-1.0.tgz", settings) == "Dev/Archives"
    assert get_extension_category_target("dump.sql", settings) == "Dev/Data"
    # Dotfiles remain extensionless
    assert get_extension_category_target(".gitignore", settings) is None

    # Multi-part suffix wins even if single-dot .gz is mapped elsewhere
    settings.EXTENSION_CATEGORIES = {
        "Archives": [".gz"],
        "Dev/Archives": [".tar.gz", ".tgz"],
    }
    assert (
        get_extension_category_target("release-1.0.tar.gz", settings) == "Dev/Archives"
    )


def test_staging_starter_packs_leaves_live_extensions_untouched_and_preserves_routes(
    tmp_path,
):
    """Staging any starter pack writes zero live EXTENSION_CATEGORIES and keeps setup.exe/dump.sql unchanged."""
    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    prior_exe = get_extension_category_target("setup.exe", settings)
    prior_sql = get_extension_category_target("dump.sql", settings)

    all_pack_ids = [pack.id for pack in BUILTIN_STARTER_TEMPLATES]
    assert len(all_pack_ids) == 10

    apply_starter_templates(settings, all_pack_ids, stage_disabled=True)

    # Live EXTENSION_CATEGORIES must remain untouched
    assert settings.EXTENSION_CATEGORIES == {}
    assert settings.DISABLED_EXTENSION_CATEGORIES
    assert "Dev/Archives" in settings.DISABLED_EXTENSION_CATEGORIES
    assert "Installers" in settings.DISABLED_EXTENSION_CATEGORIES

    # Prior routes for setup.exe and dump.sql must not change while staged
    assert get_extension_category_target("setup.exe", settings) == prior_exe
    assert get_extension_category_target("dump.sql", settings) == prior_sql

    # All 10 starter packs report 'staged'
    for pack in BUILTIN_STARTER_TEMPLATES:
        assert get_starter_template_status(pack, settings) == "staged"

    # Preview rows show Staged for extension rules
    dev_rows = build_starter_template_preview_rows(
        ["developer_workspace"], settings, stage_disabled=True
    )
    ext_rows = [r for r in dev_rows if r["kind"] == "Extension"]
    assert ext_rows
    assert all(r["status"] == "Staged" for r in ext_rows)


def test_reactivating_staged_starter_packs_promotes_all_10_packs_to_active(tmp_path):
    """Re-applying staged starter packs in immediate mode enables all policies and marks all 10 packs active."""
    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    all_pack_ids = [pack.id for pack in BUILTIN_STARTER_TEMPLATES]

    apply_starter_templates(settings, all_pack_ids, stage_disabled=True)
    assert all(p.get("enabled") is False for p in settings.POLICIES)
    assert settings.EXTENSION_CATEGORIES == {}

    # Re-apply in immediate mode under default keep_existing strategy
    apply_starter_templates(settings, all_pack_ids, stage_disabled=False)

    assert settings.DISABLED_KEYWORD_RULES == {}
    assert settings.DISABLED_EXTENSION_CATEGORIES == {}
    assert settings.EXTENSION_CATEGORIES
    assert len(settings.POLICIES) > 0
    assert all(p.get("enabled") is True for p in settings.POLICIES)

    for pack in BUILTIN_STARTER_TEMPLATES:
        assert get_starter_template_status(pack, settings) == "active"

    assert (
        get_extension_category_target("release-1.0.tar.gz", settings) == "Dev/Archives"
    )
    assert get_extension_category_target("release-1.0.tgz", settings) == "Dev/Archives"


def test_keep_existing_preserves_custom_targets_and_priorities_during_activation(
    tmp_path,
):
    """Conflicting custom target folders and priorities remain preserved under keep_existing."""
    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    settings.DISABLED_KEYWORD_RULES = {"changelog": "Custom/Changelogs"}
    settings.POLICIES = [
        {
            "type": "pattern",
            "expression": "*.patch",
            "target_path": "Custom/Patches",
            "priority": 95,
            "halting": False,
            "enabled": False,
        },
        {
            "type": "pattern",
            "expression": "*.log",
            "target_path": "Dev/Logs",
            "priority": 74,
            "halting": False,
            "enabled": False,
        },
    ]

    apply_starter_templates(
        settings,
        ["developer_workspace"],
        stage_disabled=False,
        default_strategy="keep_existing",
    )

    # Conflicting keyword keeps custom target
    assert settings.DISABLED_KEYWORD_RULES.get("changelog") == "Custom/Changelogs"
    assert "changelog" not in settings.KEYWORD_RULES

    # Conflicting policy keeps custom target and priority
    pol_by_expr = {p["expression"]: p for p in settings.POLICIES}
    assert pol_by_expr["*.patch"]["target_path"] == "Custom/Patches"
    assert pol_by_expr["*.patch"]["priority"] == 95
    # Non-conflicting staged policy is promoted to enabled=True
    assert pol_by_expr["*.log"]["enabled"] is True


def test_folder_scoped_disabled_extension_categories_and_v2_json_compat(tmp_path):
    """Folder scopes store DISABLED_EXTENSION_CATEGORIES and legacy v2 JSON without it still loads."""
    assert "DISABLED_EXTENSION_CATEGORIES" in FOLDER_SCOPE_RULE_KEYS

    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    folder_dir = tmp_path / "workspace"
    folder_dir.mkdir()
    scoped = resolve_scoped_settings(settings, folder_dir)

    apply_starter_templates(scoped, ["developer_workspace"], stage_disabled=True)

    # Global remains untouched; scoped has disabled extensions and staged status
    assert settings.EXTENSION_CATEGORIES == {}
    assert settings.DISABLED_EXTENSION_CATEGORIES == {}
    assert scoped.EXTENSION_CATEGORIES == {}
    assert "Dev/Archives" in scoped.DISABLED_EXTENSION_CATEGORIES
    assert get_starter_template_status("developer_workspace", scoped) == "staged"

    # Export v2 JSON includes DISABLED_EXTENSION_CATEGORIES
    export_path = tmp_path / "export_v2.json"
    export_active_rules(settings, "sortify_json", export_path)
    exported_data = json.loads(export_path.read_text(encoding="utf-8"))
    assert "DISABLED_EXTENSION_CATEGORIES" in exported_data

    # Legacy v2 JSON omitting DISABLED_EXTENSION_CATEGORIES imports cleanly
    legacy_path = tmp_path / "legacy_v2.json"
    legacy_path.write_text(
        json.dumps(
            {
                "format": "sortify",
                "version": 2,
                "KEYWORD_RULES": {"invoice": "Finances/Invoices"},
                "EXTENSION_CATEGORIES": {"Archives": [".zip"]},
                "POLICIES": [],
            }
        ),
        encoding="utf-8",
    )
    importer = SortifyRuleImporter()
    res = importer.parse_file(legacy_path)
    assert res.keyword_rules == {"invoice": "Finances/Invoices"}
    assert res.extension_categories == {"Archives": [".zip"]}
    assert res.disabled_extension_categories == {}


@pytest.mark.anyio
async def test_active_rule_manager_filters_extension_rows_and_enable_all_disabled(
    tmp_path,
):
    """ActiveRuleManagerModal filters by Disabled, displays extension rows, and enables all in one click."""
    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    settings.KEYWORD_RULES = {"existing_active": "ActiveFolder"}
    apply_starter_templates(
        settings,
        ["developer_workspace", "installers_packages"],
        stage_disabled=True,
    )

    modal = ActiveRuleManagerModal(settings)
    app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path))

    async with app.run_test(size=(120, 36)) as pilot:
        await pilot.pause()
        app.push_screen(modal)
        await pilot.pause()
        await pilot.pause()

        # Verify Disabled tab count and Enable All Disabled button
        dis_count = sum(1 for r in modal._rules_data if not r.get("enabled", True))
        assert dis_count == 12
        btn_enable_all = modal.query_one("#btn-enable-all-disabled", Button)
        assert str(btn_enable_all.label) == f"Enable All Disabled ({dis_count})"
        assert not btn_enable_all.disabled

        # Switch to Disabled tab
        modal.action_filter_disabled()
        await pilot.pause()

        table = modal.query_one("#rules-table", DataTable)
        assert table.row_count == dis_count
        assert all(r["status"] == "Disabled" for r in modal._filtered_rules_data)
        ext_rows = [r for r in modal._filtered_rules_data if r["kind"] == "extension"]
        assert any(
            ".tar.gz" in r["pattern"] and r["target_folder"] == "Dev/Archives"
            for r in ext_rows
        )

        # Filter via search input
        search_inp = modal.query_one("#inp-rule-filter", Input)
        search_inp.value = ".tar.gz"
        await pilot.pause()
        await pilot.pause()
        assert table.row_count == 1
        assert modal._filtered_rules_data[0]["target_folder"] == "Dev/Archives"

        # Clear search and click Enable All Disabled
        search_inp.value = ""
        await pilot.pause()
        await pilot.pause()
        modal.action_enable_all_disabled()
        await pilot.pause()

        assert settings.DISABLED_KEYWORD_RULES == {}
        assert settings.DISABLED_EXTENSION_CATEGORIES == {}
        assert "Dev/Archives" in settings.EXTENSION_CATEGORIES
        assert all(p.get("enabled") is True for p in settings.POLICIES)
        assert btn_enable_all.disabled
        assert str(btn_enable_all.label) == "Enable All Disabled (0)"
        assert modal._mutated is True


@pytest.mark.anyio
async def test_template_gallery_import_callback_refreshes_conflicts_and_rescans(
    tmp_path,
):
    """Closing RuleImportModal inside TemplateGalleryModal updates #lbl-gallery-conflicts and triggers rescan."""
    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    gallery = TemplateGalleryModal(settings, defer_rescan=False)
    app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path))
    scan_spy = MagicMock()
    app.action_scan_directory = scan_spy  # type: ignore[method-assign]

    async with app.run_test(size=(120, 36)) as pilot:
        await pilot.pause()
        app.push_screen(gallery)
        await pilot.pause()
        await pilot.pause()

        # Select developer_workspace so preview checks its conflicts
        gallery.query_one("#chk-gallery-developer_workspace", Checkbox).value = True
        await pilot.pause()

        conf_lbl = gallery.query_one("#lbl-gallery-conflicts", Label)
        assert "0 conflicts" in str(conf_lbl.content)

        # Open RuleImportModal from TemplateGalleryModal
        gallery.action_import_rules()
        await pilot.pause()
        assert isinstance(app.screen, RuleImportModal)
        import_modal = app.screen

        # Merge a conflicting keyword rule ('changelog' -> 'Custom/Notes')
        import_modal.current_result = ImportResult(
            keyword_rules={"changelog": "Custom/Notes"},
            policies=[
                {
                    "type": "pattern",
                    "expression": "*.patch",
                    "target_path": "Dev/Patches",
                    "priority": 78,
                    "enabled": True,
                }
            ],
            source_format="hazel",
        )
        import_modal.import_disabled = False
        import_modal.query_one("#chk-import-disabled", Checkbox).value = False
        await pilot.pause()

        import_modal.action_merge_rules()
        await pilot.pause()
        await pilot.pause()

        # Back on TemplateGalleryModal; conflict badge updated immediately and rescan triggered
        assert isinstance(app.screen, TemplateGalleryModal)
        assert "1 conflict" in str(conf_lbl.content)
        assert scan_spy.call_count == 1


@pytest.mark.anyio
async def test_rule_import_modal_immediate_merge_promotes_disabled_policies(tmp_path):
    """RuleImportModal immediate merge passes force_enable and promotes staged Hazel policies."""
    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    settings.POLICIES = [
        {
            "type": "pattern",
            "expression": "*.log",
            "target_path": "Dev/Logs",
            "priority": 74,
            "halting": False,
            "enabled": False,
        }
    ]
    import_modal = RuleImportModal(settings)
    app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path))

    async with app.run_test(size=(100, 32)) as pilot:
        await pilot.pause()
        app.push_screen(import_modal)
        await pilot.pause()

        import_modal.current_result = ImportResult(
            policies=[
                {
                    "type": "pattern",
                    "expression": "*.log",
                    "target_path": "Dev/Logs",
                    "priority": 74,
                    "halting": False,
                }
            ],
            source_format="hazel",
        )
        import_modal.query_one("#chk-import-disabled", Checkbox).value = False
        await pilot.pause()
        import_modal.action_merge_rules()
        await pilot.pause()

        assert settings.POLICIES[0]["enabled"] is True


def test_cli_rules_enable_disable_all_and_wildcards(tmp_path):
    """CLI rules enable/disable supports --all, wildcards, and extension rules."""
    settings_path = tmp_path / "settings.json"

    # Stage developer_workspace via CLI
    rc, out, err = _run_cli(
        [
            "rules",
            "templates",
            "apply",
            "developer_workspace",
            "--settings-file",
            str(settings_path),
            "--json",
        ]
    )
    assert rc == 0, err
    apply_data = json.loads(out)
    assert apply_data["summary"]["extension_category_count"] == 0

    # List disabled extension rules via CLI
    rc, out, err = _run_cli(
        [
            "rules",
            "list",
            "--kind",
            "extension",
            "--status",
            "disabled",
            "--settings-file",
            str(settings_path),
            "--json",
        ]
    )
    assert rc == 0, err
    list_data = json.loads(out)
    assert len(list_data["rules"]) == 2

    # Enable wildcard pattern '*.log' (matches policy) and 'change*' (matches keyword)
    rc, out, err = _run_cli(
        [
            "rules",
            "enable",
            "change*",
            "--settings-file",
            str(settings_path),
            "--json",
        ]
    )
    assert rc == 0, err
    en_kw = json.loads(out)
    assert en_kw["updated_count"] == 1
    assert en_kw["updated"][0]["pattern"] == "changelog"

    rc, out, err = _run_cli(
        [
            "rules",
            "enable",
            "*.log",
            "--settings-file",
            str(settings_path),
            "--json",
        ]
    )
    assert rc == 0, err
    en_pol = json.loads(out)
    assert en_pol["updated_count"] == 1
    assert en_pol["updated"][0]["pattern"] == "*.log"

    # Enable all remaining disabled rules (keywords, policies, extensions) in one command
    rc, out, err = _run_cli(
        [
            "rules",
            "enable",
            "--all",
            "--settings-file",
            str(settings_path),
            "--json",
        ]
    )
    assert rc == 0, err
    en_all = json.loads(out)
    assert en_all["all"] is True
    assert en_all["updated_count"] == 5  # 2 keywords + 1 policy + 2 extensions

    # Verify settings state after --all enable
    reloaded = AppSettings(filepath=str(settings_path))
    assert reloaded.DISABLED_KEYWORD_RULES == {}
    assert reloaded.DISABLED_EXTENSION_CATEGORIES == {}
    assert "Dev/Archives" in reloaded.EXTENSION_CATEGORIES
    assert all(p.get("enabled") is True for p in reloaded.POLICIES)

    # Disable all rules in one command
    rc, out, err = _run_cli(
        [
            "rules",
            "disable",
            "--all",
            "--yes",
            "--settings-file",
            str(settings_path),
            "--json",
        ]
    )
    assert rc == 0, err
    dis_all = json.loads(out)
    assert dis_all["updated_count"] == 7

    reloaded2 = AppSettings(filepath=str(settings_path))
    assert reloaded2.KEYWORD_RULES == {}
    assert reloaded2.EXTENSION_CATEGORIES == {}
    assert "Dev/Archives" in reloaded2.DISABLED_EXTENSION_CATEGORIES
    assert all(p.get("enabled") is False for p in reloaded2.POLICIES)
