"""Unit tests for RuleImportModal interactive preview and rule merging dialog."""

import json
import plistlib
import tempfile
from pathlib import Path

import pytest
from textual.widgets import Button

from app.config import AppSettings
from app.core.rule_importers import get_rule_importer
from app.ui.tui import RuleImportModal


def test_rule_import_modal_instantiation(tmp_path):
    """Verify RuleImportModal instantiates and mounts correctly."""
    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    modal = RuleImportModal(settings)
    assert modal.settings is settings
    assert modal.current_result is None


def test_rule_import_modal_parsing_and_merging(tmp_path):
    """Verify RuleImportModal parses a file and merges rules into settings."""
    hazel_data = {
        "Rules": [
            {
                "NSRuleName": "Financial Invoices",
                "NSRuleConditions": [
                    {
                        "target": "Name",
                        "operator": "contains",
                        "value": "invoice",
                    }
                ],
                "NSRuleActions": [
                    {
                        "DestinationPath": "Financial/Invoices",
                    }
                ],
            }
        ]
    }

    with tempfile.NamedTemporaryFile(
        suffix=".hazelrules", mode="wb", delete=False
    ) as f:
        plistlib.dump(hazel_data, f)
        temp_path = f.name

    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    modal = RuleImportModal(settings)

    try:
        # Simulate user setting input path and triggering parse
        from app.core.rule_importers import HazelRuleImporter

        importer = HazelRuleImporter()
        res = importer.parse_file(temp_path)
        modal.current_result = res

        assert "invoice" in modal.current_result.keyword_rules

        # Perform merge action (new rules are staged disabled by default)
        modal.action_merge_rules()

        assert settings.DISABLED_KEYWORD_RULES.get("invoice") == "Financial/Invoices"
        assert "invoice" not in settings.KEYWORD_RULES
        pdf_policies = [p for p in settings.POLICIES if p.get("expression") == "*.pdf"]
        for pol in pdf_policies:
            assert pol.get("enabled") is False
    finally:
        Path(temp_path).unlink(missing_ok=True)


def test_rule_import_modal_conflict_preview_and_resolution(tmp_path):
    """Verify RuleImportModal displays conflicts and supports interactive resolution selection."""

    from app.core.rule_importers import (
        ImportResult,
        RuleConflictAnalyzer,
        conflict_resolution_key,
    )

    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    settings.KEYWORD_RULES = {"invoice": "Existing/Invoices"}
    settings.POLICIES = [
        {
            "type": "pattern",
            "expression": "*.pdf",
            "target_path": "Existing/PDFs",
            "priority": 90,
        }
    ]

    modal = RuleImportModal(settings)

    res = ImportResult(
        keyword_rules={"invoice": "Imported/Invoices"},
        policies=[
            {
                "type": "pattern",
                "expression": "*.pdf",
                "target_path": "Imported/PDFs",
                "priority": 75,
            }
        ],
        source_format="Hazel",
    )

    modal.current_result = res
    modal.conflicts = RuleConflictAnalyzer.analyze(res, settings)
    modal.conflict_resolutions = {
        conflict_resolution_key(c.rule_type, c.identifier): c.resolution
        for c in modal.conflicts
    }

    assert len(modal.conflicts) == 2

    kw_key = conflict_resolution_key("keyword", "invoice")
    pol_key = conflict_resolution_key("policy", "*.pdf (pattern)")

    # 1. Test bulk resolution strategy change
    class DummySelectEvent:
        value = "overwrite"

    modal._on_bulk_strategy_changed(DummySelectEvent())
    assert modal.conflict_resolutions[kw_key] == "overwrite"
    assert modal.conflict_resolutions[pol_key] == "overwrite"

    # 2. Test individual conflict selection row toggle
    class DummyRowEvent:
        row_key = type("RowKey", (), {"value": kw_key})()

    # Toggling 'invoice' row should cycle overwrite -> skip_conflicting
    modal._on_conflict_selected(DummyRowEvent())
    assert modal.conflict_resolutions[kw_key] == "skip_conflicting"
    assert modal.conflict_resolutions[pol_key] == "overwrite"

    # 3. Perform merge with chosen resolutions
    modal.action_merge_rules()

    # invoice was set to skip_conflicting -> keeps Existing/Invoices
    assert settings.KEYWORD_RULES["invoice"] == "Existing/Invoices"
    # *.pdf policy was set to overwrite -> updated to Imported/PDFs
    pdf_policy = next(p for p in settings.POLICIES if p["expression"] == "*.pdf")
    assert pdf_policy["target_path"] == "Imported/PDFs"


def test_rule_import_modal_tagspaces_parsing_and_merging(tmp_path):
    """Verify RuleImportModal handles TagSpaces taggroup.json files and merges rules into settings."""
    ts_data = {
        "tagGroups": [
            {
                "title": "Medical",
                "tags": [
                    "prescription",
                    {"title": "lab report"},
                ],
            }
        ]
    }

    with tempfile.NamedTemporaryFile(
        suffix="taggroup.json", mode="w", encoding="utf-8", delete=False
    ) as f:
        json.dump(ts_data, f)
        temp_path = f.name

    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    modal = RuleImportModal(settings)

    try:
        importer = get_rule_importer(temp_path)
        res = importer.parse_file(temp_path)
        modal.current_result = res

        assert "prescription" in modal.current_result.keyword_rules
        assert modal.current_result.keyword_rules["prescription"] == "Medical"

        modal.action_merge_rules()

        assert settings.DISABLED_KEYWORD_RULES.get("prescription") == "Medical"
        assert "prescription" not in settings.KEYWORD_RULES
        lab_policies = [
            p for p in settings.POLICIES if p.get("expression") == "lab report"
        ]
        assert len(lab_policies) == 1
        assert lab_policies[0].get("target_path") == "Medical"
        assert lab_policies[0].get("enabled") is False
    finally:
        Path(temp_path).unlink(missing_ok=True)


def test_rule_import_modal_save_failure_handling(mocker):
    """Verify RuleImportModal catches save exceptions, notifies error, announces error, and keeps modal open."""
    from app.core.rule_importers import ImportResult

    class MockFailingSettings:
        KEYWORD_RULES = {}
        POLICIES = []

        def _save(self):
            raise OSError("ReadOnlyFileSystem: cannot write settings.json")

    settings = MockFailingSettings()
    modal = RuleImportModal(settings)
    modal.current_result = ImportResult(keyword_rules={"invoice": "Invoices"})

    dismiss_mock = mocker.patch.object(modal, "dismiss")
    announce_mock = mocker.patch.object(modal, "announce")
    notify_mock = mocker.patch("app.ui.notifications.notify")

    modal.action_merge_rules()

    # Modal should NOT have been dismissed on save error
    dismiss_mock.assert_not_called()

    # Error should have been announced
    announce_mock.assert_called_once()
    announced_text = announce_mock.call_args[0][0]
    assert "Failed to save imported rules" in announced_text
    assert "ReadOnlyFileSystem" in announced_text

    # Error notification should have been issued
    notify_mock.assert_called_once()
    _, kwargs = notify_mock.call_args
    assert kwargs.get("type") == "error"


def test_rule_import_modal_dismissal(tmp_path, mocker):
    """Verify RuleImportModal dismisses on action_close and action_cancel delegates to action_close."""
    import asyncio

    from app.ui.tui import AutoSorterTUI

    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    modal = RuleImportModal(settings)

    close_spy = mocker.spy(modal, "action_close")
    dismiss_mock = mocker.patch.object(modal, "dismiss")
    announce_mock = mocker.patch.object(modal, "announce")

    modal.action_cancel()

    close_spy.assert_called_once()
    dismiss_mock.assert_called_once_with(None)
    announce_mock.assert_called_once_with("Closed external rule importer modal.")

    # TUI test with close button and escape key
    async def _test():
        app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path))
        async with app.run_test() as pilot:
            await pilot.pause(0.1)

            # Test close button
            modal1 = RuleImportModal(settings)
            app.push_screen(modal1)
            await pilot.pause(0.1)
            assert isinstance(app.screen, RuleImportModal)

            modal1.query_one("#btn-close-importer", Button).press()
            await pilot.pause(0.1)
            assert not isinstance(app.screen, RuleImportModal)

            # Test escape key
            modal2 = RuleImportModal(settings)
            app.push_screen(modal2)
            await pilot.pause(0.1)
            assert isinstance(app.screen, RuleImportModal)

            await pilot.press("escape")
            await pilot.pause(0.1)
            assert not isinstance(app.screen, RuleImportModal)

    asyncio.run(_test())


def test_rule_import_modal_browse_ini_preview_and_enable_toggle(tmp_path, mocker):
    """Verify Browse..., .ini format support, unarchive badge, warnings, and enable toggle."""
    import asyncio

    from textual.widgets import Checkbox, DataTable, Input, Label

    from app.core.native_dialog import NativeDialogError
    from app.ui.tui import AutoSorterTUI

    ini_file = tmp_path / "dropit_profile.ini"
    ini_file.write_text(
        "[DropIt]\n"
        "Profile = Imported INI\n\n"
        "[Association_1]\n"
        "Name = Unpack Bundles\n"
        "Rules = *.zip\n"
        "Action = Extract\n"
        "Destination = C:\\Users\\Alice\\Archives\\Unpacked\n\n"
        "[Association_2]\n"
        "Name = Copy Backups\n"
        "Rules = *.bak\n"
        "Action = Copy\n"
        "Destination = C:\\Users\\Alice\\Backups\n\n"
        "[Association_3]\n"
        "Name = Tax Receipts\n"
        "Rules = receipt\n"
        "Action = Move\n"
        "Destination = /Users/alice/Documents/Receipts\n",
        encoding="utf-8",
    )

    settings = AppSettings(filepath=str(tmp_path / "settings.json"))

    async def _test():
        app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path))
        async with app.run_test(size=(80, 30)) as pilot:
            await pilot.pause(0.1)
            modal = RuleImportModal(settings)
            app.push_screen(modal)
            await pilot.pause(0.1)

            # Verify .ini and Browse... are exposed and disabled-by-default checkbox is checked
            inp = modal.query_one("#input-rule-file-path", Input)
            assert "ini" in inp.placeholder.lower()
            btn_browse = modal.query_one("#btn-browse-rule-file", Button)
            assert "Browse" in str(btn_browse.label)
            chk_disabled = modal.query_one("#chk-import-disabled", Checkbox)
            assert chk_disabled.value is True
            assert modal.import_disabled is True

            # 1. Test graceful fallback when native file dialog fails
            mocker.patch(
                "app.core.native_dialog.select_native_file",
                side_effect=NativeDialogError("headless display"),
            )
            btn_browse.press()
            await pilot.pause()
            await app.workers.wait_for_complete()
            await pilot.pause()
            status_lbl = modal.query_one("#lbl-import-status", Label)
            assert "Native file picker unavailable" in str(status_lbl.render())

            # 2. Test native file selection populating input and auto-parsing .ini preview
            mocker.patch(
                "app.core.native_dialog.select_native_file",
                return_value=str(ini_file),
            )
            btn_browse.press()
            await pilot.pause()
            await app.workers.wait_for_complete()
            await pilot.pause()

            assert inp.value == str(ini_file)
            assert modal.current_result is not None
            assert (
                modal.current_result.keyword_rules.get("receipt")
                == "Documents/Receipts"
            )

            dt_pol = modal.query_one("#dt-imported-policies", DataTable)
            assert dt_pol.row_count == 1
            first_row = dt_pol.get_row_at(0)
            assert "unarchive" in str(first_row[0]).lower()
            assert first_row[1] == "*.zip"
            assert first_row[2] == "Archives/Unpacked"

            # Warnings should report both converted absolute paths and skipped Copy action
            warn_labels = [
                str(lbl.render())
                for lbl in modal.query("#container-import-warnings Label")
            ]
            joined_warnings = "\n".join(warn_labels)
            assert "converted destination path" in joined_warnings.lower()
            assert "Copy" in joined_warnings

            # 3. Uncheck disabled-by-default checkbox to import active immediately
            chk_disabled.toggle()
            await pilot.pause(0.1)
            assert modal.import_disabled is False

            modal.action_merge_rules()
            await pilot.pause(0.1)

            assert settings.KEYWORD_RULES.get("receipt") == "Documents/Receipts"
            assert "receipt" not in settings.DISABLED_KEYWORD_RULES
            unarch = next(
                p for p in settings.POLICIES if p.get("expression") == "*.zip"
            )
            assert unarch["action"] == "unarchive"
            assert unarch["target_path"] == "Archives/Unpacked"
            assert unarch.get("enabled", True) is True

    asyncio.run(_test())


def test_modal_push_immediate_teardown_does_not_raise_no_matches(tmp_path):
    """Verify pushing DirectorySelectModal or RuleImportModal right before app exit does not raise NoMatches."""
    import asyncio

    from app.ui.modals.edit import DirectorySelectModal
    from app.ui.tui import AutoSorterTUI

    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    settings._settings_model.AI_CONSENT_GRANTED = True
    workspace = tmp_path / "empty_workspace"
    workspace.mkdir(exist_ok=True)

    async def _test_dir_modal():
        app = AutoSorterTUI(
            settings=settings, base_dir=str(workspace), skip_wizard=True
        )
        async with app.run_test() as pilot:
            await app.push_screen(DirectorySelectModal(str(workspace)))
            await pilot.pause()
            assert isinstance(app.screen, DirectorySelectModal)

    async def _test_rule_import_modal():
        app = AutoSorterTUI(
            settings=settings, base_dir=str(workspace), skip_wizard=True
        )
        async with app.run_test() as pilot:
            await app.push_screen(RuleImportModal(settings))
            await pilot.pause()
            assert isinstance(app.screen, RuleImportModal)

    asyncio.run(_test_dir_modal())
    asyncio.run(_test_rule_import_modal())


def test_rule_import_modal_honors_learned_and_extension_conflict_resolutions(tmp_path):
    """Verify RuleImportModal applies per-row learned and extension conflict choices on merge."""
    from app.core.rule_importers import (
        ImportResult,
        RuleConflictAnalyzer,
        conflict_resolution_key,
    )

    settings = AppSettings(filepath=str(tmp_path / "modal_learned_ext.json"))
    settings.LEARNED_RULES = {
        "Invoice": "Existing/Invoices",
        "Receipt": "Existing/Receipts",
    }
    settings.EXTENSION_CATEGORIES = {
        "Documents": [".pdf"],
        "Spreadsheets": [".csv"],
    }

    modal = RuleImportModal(settings)
    res = ImportResult(
        learned_rules={
            "invoice": "Imported/Invoices",
            "receipt": "Imported/Receipts",
        },
        extension_categories={
            "Archive": [".pdf", ".epub"],
            "Data": [".csv"],
        },
        source_format="Sortify JSON",
        preserve_states=True,
    )

    modal.current_result = res
    modal.import_disabled = False
    modal.conflicts = RuleConflictAnalyzer.analyze(res, settings)
    modal.conflict_resolutions = {
        conflict_resolution_key(c.rule_type, c.identifier): c.resolution
        for c in modal.conflicts
    }

    inv_key = conflict_resolution_key("learned", "Invoice")
    rec_key = conflict_resolution_key("learned", "Receipt")
    pdf_key = conflict_resolution_key("extension", ".pdf")
    csv_key = conflict_resolution_key("extension", ".csv")

    # Toggle 'Invoice' (keep_existing -> overwrite) and '.pdf' (keep_existing -> overwrite)
    # Leave 'Receipt' and '.csv' as keep_existing
    class _RowEvent:
        def __init__(self, key: str) -> None:
            self.row_key = type("RowKey", (), {"value": key})()

    modal._on_conflict_selected(_RowEvent(inv_key))
    modal._on_conflict_selected(_RowEvent(pdf_key))
    assert modal.conflict_resolutions[inv_key] == "overwrite"
    assert modal.conflict_resolutions[rec_key] == "keep_existing"
    assert modal.conflict_resolutions[pdf_key] == "overwrite"
    assert modal.conflict_resolutions[csv_key] == "keep_existing"

    modal.action_merge_rules()

    assert settings.LEARNED_RULES == {
        "Invoice": "Imported/Invoices",
        "Receipt": "Existing/Receipts",
    }
    assert settings.EXTENSION_CATEGORIES == {
        "Spreadsheets": [".csv"],
        "Archive": [".pdf", ".epub"],
    }


def test_rule_import_modal_composite_keys_no_dropped_rows_and_isolated_toggle(tmp_path):
    """Same-identifier keyword and learned conflicts both render, toggle independently, and merge safely."""
    import asyncio

    from textual.widgets import DataTable, Input, Label, TabbedContent

    from app.core.rule_importers import conflict_resolution_key
    from app.ui.tui import AutoSorterTUI

    settings = AppSettings(filepath=str(tmp_path / "cross_type_modal.json"))
    settings._settings_model.AI_CONSENT_GRANTED = True
    settings.LEARNED_RULES = {"tax_statement": "Finance/Taxes"}
    settings.EXTENSION_CATEGORIES = {"Documents/PDFs": [".xps"]}

    rules_json = tmp_path / "sortify_cross_type.json"
    rules_json.write_text(
        json.dumps(
            {
                "source": "Sortify",
                "keyword_rules": {"tax_statement": "Other/Taxes"},
                "learned_rules": {"tax_statement": "Imported/Taxes"},
                "policies": [
                    {
                        "type": "pattern",
                        "expression": "*.xps",
                        "target_path": "Imported/XPS",
                        "priority": 75,
                    }
                ],
                "extension_categories": {"Design": [".fig", ".sketch"]},
                "folder_rule_scopes": {
                    "Downloads/Finance": {
                        "KEYWORD_RULES": {"bank": "Finance/Bank"},
                        "POLICIES": [],
                    }
                },
            }
        ),
        encoding="utf-8",
    )

    async def _run() -> None:
        app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path), skip_wizard=True)
        async with app.run_test(size=(120, 36)) as pilot:
            modal = RuleImportModal(settings)
            await app.push_screen(modal)
            await pilot.pause()

            modal.query_one("#input-rule-file-path", Input).value = str(rules_json)
            modal.action_parse_file()
            await pilot.pause()

            # Conflicts tab is auto-focused because 3 conflicts exist
            tabs = modal.query_one("#tabs-rule-preview", TabbedContent)
            assert tabs.active == "tab-import-conflicts"
            assert str(tabs.get_tab("tab-import-conflicts").label) == "Conflicts (3)"

            # All 3 conflicts (including both 'tax_statement' rows) render without dropping any
            dt_conf = modal.query_one("#dt-rule-conflicts", DataTable)
            assert dt_conf.row_count == 3
            rows = [dt_conf.get_row_at(i) for i in range(dt_conf.row_count)]
            type_ident_pairs = [(r[0], r[1]) for r in rows]
            assert ("Keyword", "tax_statement") in type_ident_pairs
            assert ("Learned", "tax_statement") in type_ident_pairs
            assert ("Policy", "*.xps (pattern)") in type_ident_pairs

            # Toggle only the Learned 'tax_statement' row; Keyword row stays Keep Existing
            kw_key = conflict_resolution_key("keyword", "tax_statement")
            learned_key = conflict_resolution_key("learned", "tax_statement")
            pol_key = conflict_resolution_key("policy", "*.xps (pattern)")

            class _RowEvent:
                row_key = type("RowKey", (), {"value": learned_key})()

            modal._on_conflict_selected(_RowEvent())
            await pilot.pause()

            assert modal.conflict_resolutions[learned_key] == "overwrite"
            assert modal.conflict_resolutions[kw_key] == "keep_existing"
            assert modal.conflict_resolutions[pol_key] == "keep_existing"

            # Status bar reports all rule types, conflicts, and warnings
            status_text = str(modal.query_one("#lbl-import-status", Label).render())
            assert "2 keyword rules" in status_text
            assert "1 policy" in status_text
            assert "2 extension categories" in status_text
            assert "1 folder scope" in status_text
            assert "3 conflicts" in status_text

            # Merge rules and confirm only Learned 'tax_statement' was overwritten
            modal.action_merge_rules()
            await pilot.pause()

            assert settings.LEARNED_RULES["tax_statement"] == "Imported/Taxes"
            assert "tax_statement" not in settings.KEYWORD_RULES
            assert "tax_statement" not in settings.DISABLED_KEYWORD_RULES
            assert not any(p.get("expression") == "*.xps" for p in settings.POLICIES)

    asyncio.run(_run())


@pytest.mark.cross_platform
def test_rule_import_modal_tabbed_preview_extensions_scopes_and_no_conflict_tab(
    tmp_path,
):
    """Parsing a conflict-free file populates Extensions and Folder Scopes tabs and keeps Keywords active."""
    import asyncio

    from textual.widgets import DataTable, Input, Label, TabbedContent

    from app.ui.tui import AutoSorterTUI

    settings = AppSettings(filepath=str(tmp_path / "tabbed_preview.json"))
    settings._settings_model.AI_CONSENT_GRANTED = True

    scope_dir = str((tmp_path / "Work").resolve())
    rules_json = tmp_path / "full_preview.json"
    rules_json.write_text(
        json.dumps(
            {
                "source": "Sortify",
                "keyword_rules": {"invoice": "Finance/Invoices"},
                "disabled_keyword_rules": {"draft": "Archive/Drafts"},
                "policies": [
                    {
                        "type": "pattern",
                        "expression": "*.zip",
                        "target_path": "Archives",
                        "priority": 80,
                    }
                ],
                "extension_categories": {
                    "Documents": [".pdf", ".docx"],
                },
                "disabled_extension_categories": {
                    ".bak": "Backups",
                },
                "folder_rule_scopes": {
                    scope_dir: {
                        "KEYWORD_RULES": {"spec": "Work/Specs"},
                        "POLICIES": [
                            {
                                "type": "pattern",
                                "expression": "*.pptx",
                                "target_path": "Work/Decks",
                            }
                        ],
                        "EXTENSION_CATEGORIES": {"Code": [".py"]},
                        "LEARNED_RULES": {"memo": "Work/Memos"},
                    }
                },
            }
        ),
        encoding="utf-8",
    )

    async def _run() -> None:
        app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path), skip_wizard=True)
        async with app.run_test(size=(120, 36)) as pilot:
            modal = RuleImportModal(settings)
            await app.push_screen(modal)
            await pilot.pause()

            modal.query_one("#input-rule-file-path", Input).value = str(rules_json)
            modal.action_parse_file()
            await pilot.pause()

            tabs = modal.query_one("#tabs-rule-preview", TabbedContent)
            assert tabs.active == "tab-import-keywords"
            assert str(tabs.get_tab("tab-import-keywords").label) == "Keywords (2)"
            assert str(tabs.get_tab("tab-import-policies").label) == "Policies (1)"
            assert str(tabs.get_tab("tab-import-extensions").label) == "Extensions (3)"
            assert str(tabs.get_tab("tab-import-scopes").label) == "Folder Scopes (1)"
            assert str(tabs.get_tab("tab-import-conflicts").label) == "Conflicts (0)"

            dt_ext = modal.query_one("#dt-imported-extensions", DataTable)
            assert dt_ext.row_count == 3
            ext_rows = [tuple(dt_ext.get_row_at(i)) for i in range(dt_ext.row_count)]
            assert (".pdf", "Documents", "Enabled") in ext_rows
            assert (".docx", "Documents", "Enabled") in ext_rows
            assert (".bak", "Backups", "Disabled") in ext_rows

            from app.core.rule_scopes import normalize_folder_scope_key

            dt_scopes = modal.query_one("#dt-imported-scopes", DataTable)
            assert dt_scopes.row_count == 1
            scope_row = tuple(dt_scopes.get_row_at(0))
            assert scope_row == (
                normalize_folder_scope_key(scope_dir),
                "1",
                "1",
                "1",
                "1",
            )

            status_text = str(modal.query_one("#lbl-import-status", Label).render())
            assert "2 keyword rules" in status_text
            assert "1 policy" in status_text
            assert "3 extension categories" in status_text
            assert "1 folder scope" in status_text
            assert "0 conflicts" in status_text

    asyncio.run(_run())


def test_rule_import_modal_organize_yaml_labels_and_end_to_end_import(tmp_path):
    """Verify RuleImportModal exposes .yaml/.yml labels and imports organize configs end to end."""
    import asyncio

    from textual.widgets import Button, Input, Label

    from app.ui.tui import AutoSorterTUI

    settings = AppSettings(filepath=str(tmp_path / "organize_modal_settings.json"))
    settings.AI_CONSENT_GRANTED = True

    yaml_path = tmp_path / "organize.yaml"
    yaml_path.write_text(
        """
rules:
  - name: "Receipts"
    filters:
      - name: receipt
    actions:
      - move: Finance/Receipts
  - name: "PDFs"
    filters:
      - extension: pdf
    actions:
      - move: Docs/PDFs
""",
        encoding="utf-8",
    )

    async def _run() -> None:
        app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path), skip_wizard=True)
        async with app.run_test(size=(120, 36)) as pilot:
            modal = RuleImportModal(settings)
            await app.push_screen(modal)
            await pilot.pause()

            labels_text = " ".join(str(lbl.render()) for lbl in modal.query(Label))
            assert ".yaml" in labels_text and ".yml" in labels_text

            inp = modal.query_one("#input-rule-file-path", Input)
            assert "yaml" in inp.placeholder.lower()

            btn_browse = modal.query_one("#btn-browse-rule-file", Button)
            assert ".yaml" in str(btn_browse.tooltip)
            assert ".yml" in str(btn_browse.tooltip)

            inp.value = str(yaml_path)
            modal.action_parse_file()
            await pilot.pause()

            assert modal.current_result is not None
            assert modal.current_result.source_format == "Organize YAML"
            assert modal.current_result.keyword_rules == {"receipt": "Finance/Receipts"}
            assert len(modal.current_result.policies) == 1

            modal.action_merge_rules()
            await pilot.pause()

            assert settings.DISABLED_KEYWORD_RULES.get("receipt") == "Finance/Receipts"
            assert any(p.get("target_path") == "Docs/PDFs" for p in settings.POLICIES)

    asyncio.run(_run())


def test_rule_import_modal_row_cursor_space_cycling_and_cursor_preservation(
    tmp_path: Path,
) -> None:
    """Verify row cursor mode, Space cycling on conflicts, non-leakage on other controls, and cursor preservation."""
    import asyncio

    from textual.widgets import (
        Button,
        Checkbox,
        DataTable,
        Input,
        Select,
        TabbedContent,
    )

    from app.core.rule_importers import conflict_resolution_key
    from app.ui.tui import AutoSorterTUI

    settings = AppSettings(filepath=str(tmp_path / "space_cycle_settings.json"))
    settings._settings_model.AI_CONSENT_GRANTED = True
    settings.KEYWORD_RULES = {
        "alpha": "Old/Alpha",
        "beta": "Old/Beta",
        "gamma": "Old/Gamma",
    }

    three_conflicts_json = tmp_path / "three_conflicts.json"
    three_conflicts_json.write_text(
        json.dumps(
            {
                "source": "Sortify",
                "keyword_rules": {
                    "alpha": "New/Alpha",
                    "beta": "New/Beta",
                    "gamma": "New/Gamma",
                },
            }
        ),
        encoding="utf-8",
    )

    one_conflict_json = tmp_path / "one_conflict.json"
    one_conflict_json.write_text(
        json.dumps(
            {
                "source": "Sortify",
                "keyword_rules": {
                    "alpha": "New/Alpha",
                },
            }
        ),
        encoding="utf-8",
    )

    no_conflict_json = tmp_path / "no_conflict.json"
    no_conflict_json.write_text(
        json.dumps(
            {
                "source": "Sortify",
                "keyword_rules": {
                    "delta": "New/Delta",
                },
            }
        ),
        encoding="utf-8",
    )

    alpha_key = conflict_resolution_key("keyword", "alpha")
    beta_key = conflict_resolution_key("keyword", "beta")
    gamma_key = conflict_resolution_key("keyword", "gamma")

    async def _run() -> None:
        app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path), skip_wizard=True)
        async with app.run_test(size=(120, 36)) as pilot:
            modal = RuleImportModal(settings)
            await app.push_screen(modal)
            await pilot.pause()

            # All five preview DataTables use row cursor mode
            for dt_id in (
                "#dt-imported-keywords",
                "#dt-imported-policies",
                "#dt-imported-extensions",
                "#dt-imported-scopes",
                "#dt-rule-conflicts",
            ):
                assert modal.query_one(dt_id, DataTable).cursor_type == "row"

            inp = modal.query_one("#input-rule-file-path", Input)
            inp.value = str(three_conflicts_json)
            modal.action_parse_file()
            await pilot.pause()

            dt_conf = modal.query_one("#dt-rule-conflicts", DataTable)
            assert dt_conf.row_count == 3

            # Focus conflicts table, move to row 1 (beta), and cycle via Space
            dt_conf.focus()
            dt_conf.move_cursor(row=1, animate=False)
            await pilot.pause()
            assert dt_conf.cursor_row == 1

            await pilot.press("space")
            await pilot.pause()
            assert modal.conflict_resolutions[beta_key] == "overwrite"
            assert modal.conflict_resolutions[alpha_key] == "keep_existing"
            assert modal.conflict_resolutions[gamma_key] == "keep_existing"
            assert dt_conf.cursor_row == 1

            await pilot.press("space")
            await pilot.pause()
            assert modal.conflict_resolutions[beta_key] == "skip_conflicting"
            assert dt_conf.cursor_row == 1

            await pilot.press("space")
            await pilot.pause()
            assert modal.conflict_resolutions[beta_key] == "keep_existing"
            assert dt_conf.cursor_row == 1

            # Move to row 2 (gamma) and cycle via Enter; cursor stays on row 2
            dt_conf.move_cursor(row=2, animate=False)
            await pilot.pause()
            await pilot.press("enter")
            await pilot.pause()
            assert modal.conflict_resolutions[gamma_key] == "overwrite"
            assert dt_conf.cursor_row == 2

            # Non-leakage: Space on Input types a space and does not cycle conflicts
            snapshot_resolutions = dict(modal.conflict_resolutions)
            inp.focus()
            await pilot.pause()
            inp.value = "test"
            inp.cursor_position = len(inp.value)
            await pilot.press("space")
            await pilot.pause()
            assert inp.value == "test "
            assert modal.conflict_resolutions == snapshot_resolutions

            # Non-leakage: Space on Checkbox toggles checkbox and does not cycle conflicts
            chk = modal.query_one("#chk-import-disabled", Checkbox)
            before_chk = chk.value
            chk.focus()
            await pilot.pause()
            await pilot.press("space")
            await pilot.pause()
            assert chk.value is (not before_chk)
            assert modal.conflict_resolutions == snapshot_resolutions

            # Non-leakage: Space on Select keeps native behavior and does not cycle conflicts
            sel = modal.query_one("#select-bulk-conflict-strategy", Select)
            sel.focus()
            await pilot.pause()
            await pilot.press("space")
            await pilot.pause()
            assert modal.conflict_resolutions == snapshot_resolutions
            if sel.expanded:
                sel.expanded = False
                await pilot.pause()

            # Non-leakage: Space on another preview DataTable does not cycle conflicts
            tabs = modal.query_one("#tabs-rule-preview", TabbedContent)
            tabs.active = "tab-import-keywords"
            await pilot.pause()
            dt_kw = modal.query_one("#dt-imported-keywords", DataTable)
            dt_kw.focus()
            await pilot.pause()
            await pilot.press("space")
            await pilot.pause()
            assert modal.conflict_resolutions == snapshot_resolutions

            # Shrinking conflict table clamps cursor safely without error
            tabs.active = "tab-import-conflicts"
            await pilot.pause()
            dt_conf.focus()
            dt_conf.move_cursor(row=2, animate=False)
            await pilot.pause()
            inp.value = str(one_conflict_json)
            modal.action_parse_file()
            await pilot.pause()
            assert dt_conf.row_count == 1
            assert dt_conf.cursor_row == 0

            # Emptying conflict table handles 0 rows cleanly without error
            inp.value = str(no_conflict_json)
            modal.action_parse_file()
            await pilot.pause()
            assert dt_conf.row_count == 0

            # Non-leakage: Space on Button does not cycle conflicts
            inp.value = str(three_conflicts_json)
            modal.action_parse_file()
            await pilot.pause()
            before_close_resolutions = dict(modal.conflict_resolutions)
            btn_close = modal.query_one("#btn-close-importer", Button)
            btn_close.focus()
            await pilot.pause()
            modal.action_cycle_conflict_resolution()
            assert modal.conflict_resolutions == before_close_resolutions
            await pilot.press("space")
            await pilot.pause()
            assert modal.conflict_resolutions == before_close_resolutions
            assert app.screen is modal

    asyncio.run(_run())


def test_rule_import_modal_tilde_path_expansion(tmp_path: Path, monkeypatch) -> None:
    """Verify action_parse_file expands tilde (~) paths via expanduser()."""
    import asyncio

    from textual.widgets import DataTable, Input

    from app.ui.tui import AutoSorterTUI

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))

    rules_json = tmp_path / "tilde_rules.json"
    rules_json.write_text(
        json.dumps(
            {
                "source": "Sortify",
                "keyword_rules": {"receipt": "Finance/Receipts"},
            }
        ),
        encoding="utf-8",
    )

    settings = AppSettings(filepath=str(tmp_path / "tilde_settings.json"))
    settings._settings_model.AI_CONSENT_GRANTED = True

    async def _run() -> None:
        app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path), skip_wizard=True)
        async with app.run_test(size=(120, 36)) as pilot:
            modal = RuleImportModal(settings)
            await app.push_screen(modal)
            await pilot.pause()

            modal.query_one("#input-rule-file-path", Input).value = "~/tilde_rules.json"
            modal.action_parse_file()
            await pilot.pause()

            assert modal.current_result is not None
            assert modal.current_result.keyword_rules == {"receipt": "Finance/Receipts"}
            assert modal.query_one("#dt-imported-keywords", DataTable).row_count == 1

    asyncio.run(_run())


def test_rule_import_modal_initial_tab_selection_priority(tmp_path: Path) -> None:
    """Verify action_parse_file activates the first populated preview tab or falls back to Keywords."""
    import asyncio

    from textual.widgets import Input, TabbedContent

    from app.ui.tui import AutoSorterTUI

    settings = AppSettings(filepath=str(tmp_path / "tab_priority_settings.json"))
    settings._settings_model.AI_CONSENT_GRANTED = True

    cases: list[tuple[str, dict[str, object], str]] = [
        (
            "policies_only.json",
            {
                "format": "sortify",
                "source": "Sortify",
                "policies": [
                    {
                        "type": "pattern",
                        "expression": "*.zip",
                        "target_path": "Archives",
                        "priority": 80,
                    }
                ],
            },
            "tab-import-policies",
        ),
        (
            "extensions_only.json",
            {
                "format": "sortify",
                "source": "Sortify",
                "extension_categories": {"Documents": [".pdf"]},
            },
            "tab-import-extensions",
        ),
        (
            "scopes_only.json",
            {
                "format": "sortify",
                "source": "Sortify",
                "folder_rule_scopes": {
                    str((tmp_path / "Projects").resolve()): {
                        "KEYWORD_RULES": {"spec": "Projects/Specs"},
                        "POLICIES": [],
                    }
                },
            },
            "tab-import-scopes",
        ),
        (
            "empty_rules.json",
            {"format": "sortify", "source": "Sortify"},
            "tab-import-keywords",
        ),
    ]

    files: list[tuple[Path, str]] = []
    for filename, payload, expected_tab in cases:
        file_path = tmp_path / filename
        file_path.write_text(json.dumps(payload), encoding="utf-8")
        files.append((file_path, expected_tab))

    async def _run() -> None:
        app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path), skip_wizard=True)
        async with app.run_test(size=(120, 36)) as pilot:
            modal = RuleImportModal(settings)
            await app.push_screen(modal)
            await pilot.pause()

            inp = modal.query_one("#input-rule-file-path", Input)
            tabs = modal.query_one("#tabs-rule-preview", TabbedContent)
            for file_path, expected_tab in files:
                inp.value = str(file_path)
                modal.action_parse_file()
                await pilot.pause()
                assert tabs.active == expected_tab

    asyncio.run(_run())
