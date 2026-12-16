"""Unit tests for ActiveRuleManagerModal, RuleEditModal, DeleteRuleConfirmModal, and rule navigation."""

import pytest
from textual.widgets import Button, DataTable, Input, Label, Select

from smart_autosorter.config import AppSettings, Settings
from smart_autosorter.ui.modals.command_palette import DEFAULT_COMMAND_CATALOG
from smart_autosorter.ui.modals.rules import (
    ActiveRuleManagerModal,
    DeleteRuleConfirmModal,
    ExportRulesModal,
    RuleEditModal,
    RuleImportModal,
    TemplateGalleryModal,
)
from smart_autosorter.ui.modals.settings import SettingsModal
from smart_autosorter.ui.tui import AutoSorterTUI


def test_disabled_keyword_rules_schema_validation(tmp_path):
    """Verify Settings and AppSettings validate and persist DISABLED_KEYWORD_RULES."""
    settings_file = tmp_path / "settings.json"
    settings = AppSettings(filepath=str(settings_file))

    # Valid relative path should succeed
    settings.DISABLED_KEYWORD_RULES = {"invoice": "Financial/Invoices"}
    settings.flush()
    assert settings.DISABLED_KEYWORD_RULES == {"invoice": "Financial/Invoices"}

    # Invalid paths should raise ValueError
    with pytest.raises(ValueError):
        settings.DISABLED_KEYWORD_RULES = {"invoice": "/absolute/path"}

    with pytest.raises(ValueError):
        settings.DISABLED_KEYWORD_RULES = {"invoice": "../outside/path"}


@pytest.mark.anyio
async def test_active_rule_manager_displays_rules_and_policies(tmp_path):
    """Verify DataTable displays active keyword rules, disabled keyword rules, and policies."""
    settings_file = tmp_path / "settings.json"
    settings = AppSettings(filepath=str(settings_file))
    settings.KEYWORD_RULES = {"invoice": "Invoices", "receipt": "Receipts"}
    settings.DISABLED_KEYWORD_RULES = {"contract": "Legal/Contracts"}
    settings.POLICIES = [
        {
            "type": "compliance",
            "expression": "confidential",
            "target_path": "Compliance/Vault",
            "priority": 10,
            "enabled": True,
        },
        {
            "type": "pattern",
            "expression": "draft",
            "target_path": "Archive/Drafts",
            "priority": 5,
            "enabled": False,
        },
    ]

    modal = ActiveRuleManagerModal(settings)
    app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path))

    async with app.run_test() as pilot:
        await pilot.pause()
        app.push_screen(modal)
        await pilot.pause()

        table = modal.query_one("#rules-table", DataTable)
        assert table.row_count == 5

        # Inspect table rows data
        rules_data = modal._rules_data
        patterns = [r["pattern"] for r in rules_data]
        statuses = [r["status"] for r in rules_data]
        assert "invoice" in patterns
        assert "receipt" in patterns
        assert "contract" in patterns
        assert "confidential" in patterns
        assert "draft" in patterns

        contract_idx = patterns.index("contract")
        assert statuses[contract_idx] == "Disabled"

        draft_idx = patterns.index("draft")
        assert statuses[draft_idx] == "Disabled"

        confidential_idx = patterns.index("confidential")
        assert statuses[confidential_idx] == "Active"


@pytest.mark.anyio
async def test_toggle_keyword_rule_and_preserve_focus(tmp_path):
    """Verify toggling moves keyword rule between KEYWORD_RULES and DISABLED_KEYWORD_RULES and preserves focus."""
    settings_file = tmp_path / "settings.json"
    settings = AppSettings(filepath=str(settings_file))
    settings.KEYWORD_RULES = {"invoice": "Invoices"}
    settings.DISABLED_KEYWORD_RULES = {}

    modal = ActiveRuleManagerModal(settings)
    app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path))

    async with app.run_test() as pilot:
        await pilot.pause()
        app.push_screen(modal)
        await pilot.pause()

        table = modal.query_one("#rules-table", DataTable)
        table.focus()
        assert table.has_focus

        # Initially active
        assert "invoice" in settings.KEYWORD_RULES
        assert "invoice" not in settings.DISABLED_KEYWORD_RULES

        # Press Toggle button
        modal.action_toggle_rule()
        await pilot.pause()

        # Should now be disabled
        assert "invoice" not in settings.KEYWORD_RULES
        assert "invoice" in settings.DISABLED_KEYWORD_RULES
        assert settings.DISABLED_KEYWORD_RULES["invoice"] == "Invoices"

        # Focus should be preserved on table
        assert table.has_focus

        # Toggle back to active
        modal.action_toggle_rule()
        await pilot.pause()

        assert "invoice" in settings.KEYWORD_RULES
        assert "invoice" not in settings.DISABLED_KEYWORD_RULES
        assert table.has_focus


@pytest.mark.anyio
async def test_toggle_policy_status(tmp_path):
    """Verify toggling a policy flips enabled boolean."""
    settings_file = tmp_path / "settings.json"
    settings = AppSettings(filepath=str(settings_file))
    settings.KEYWORD_RULES = {}
    settings.DISABLED_KEYWORD_RULES = {}
    settings.POLICIES = [
        {
            "type": "compliance",
            "expression": "confidential",
            "target_path": "Compliance/Vault",
            "priority": 10,
            "enabled": True,
        }
    ]

    modal = ActiveRuleManagerModal(settings)
    app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path))

    async with app.run_test() as pilot:
        await pilot.pause()
        app.push_screen(modal)
        await pilot.pause()

        # Initially active
        assert settings.POLICIES[0]["enabled"] is True

        modal.action_toggle_rule()
        await pilot.pause()

        # Now disabled
        assert settings.POLICIES[0]["enabled"] is False

        modal.action_toggle_rule()
        await pilot.pause()

        assert settings.POLICIES[0]["enabled"] is True


@pytest.mark.anyio
async def test_rule_editor_modal_path_validation(tmp_path):
    """Verify RuleEditModal validates target folder using validate_target_path before saving."""
    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path))

    async with app.run_test() as pilot:
        await pilot.pause()
        editor = RuleEditModal(title="Add Keyword Rule")
        app.push_screen(editor)
        await pilot.pause()

        inp_pattern = editor.query_one("#input-rule-pattern", Input)
        inp_target = editor.query_one("#input-rule-target", Input)
        err_lbl = editor.query_one("#lbl-rule-error", Label)

        # Case 1: Empty pattern
        editor.action_save()
        await pilot.pause()
        assert "empty" in str(err_lbl.render()).lower()
        assert isinstance(app.screen, RuleEditModal)

        # Case 2: Invalid absolute path
        inp_pattern.value = "invoice"
        inp_target.value = "/absolute/not/allowed"
        editor.action_save()
        await pilot.pause()
        assert "absolute" in str(err_lbl.render()).lower()
        assert isinstance(app.screen, RuleEditModal)

        # Case 3: Invalid directory traversal path
        inp_target.value = "../traversal/path"
        editor.action_save()
        await pilot.pause()
        assert "traversal" in str(err_lbl.render()).lower()
        assert isinstance(app.screen, RuleEditModal)

        # Case 4: Valid relative path
        inp_target.value = "Finances/Invoices"
        editor.action_save()
        await pilot.pause()
        # Modal should be dismissed
        assert not isinstance(app.screen, RuleEditModal)


@pytest.mark.anyio
async def test_add_and_edit_rule_flow(tmp_path):
    """Verify adding and editing a keyword rule persists changes to settings."""
    settings_file = tmp_path / "settings.json"
    settings = AppSettings(filepath=str(settings_file))
    settings.KEYWORD_RULES = {"invoice": "Invoices"}

    modal = ActiveRuleManagerModal(settings)
    app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path))

    async with app.run_test() as pilot:
        await pilot.pause()
        app.push_screen(modal)
        await pilot.pause()

        # Test add rule
        modal.action_add_rule()
        await pilot.pause()
        assert isinstance(app.screen, RuleEditModal)
        editor = app.screen
        editor.query_one("#input-rule-pattern", Input).value = "taxes"
        editor.query_one("#input-rule-target", Input).value = "Finances/Taxes"
        editor.action_save()
        await pilot.pause()

        assert "taxes" in settings.KEYWORD_RULES
        assert settings.KEYWORD_RULES["taxes"] == "Finances/Taxes"

        # Test edit rule: select taxes row and edit
        table = modal.query_one("#rules-table", DataTable)
        patterns = [r["pattern"] for r in modal._rules_data]
        taxes_idx = patterns.index("taxes")
        table.move_cursor(row=taxes_idx)

        modal.action_edit_rule()
        await pilot.pause()
        assert isinstance(app.screen, RuleEditModal)
        edit_modal = app.screen
        assert edit_modal.query_one("#input-rule-pattern", Input).value == "taxes"
        edit_modal.query_one("#input-rule-target", Input).value = "Finances/2026_Taxes"
        edit_modal.action_save()
        await pilot.pause()

        assert settings.KEYWORD_RULES["taxes"] == "Finances/2026_Taxes"


@pytest.mark.anyio
async def test_delete_rule_requires_confirmation(tmp_path):
    """Verify deleting a rule requires confirmation modal and only deletes when confirmed."""
    settings_file = tmp_path / "settings.json"
    settings = AppSettings(filepath=str(settings_file))
    settings.KEYWORD_RULES = {"invoice": "Invoices", "contract": "Contracts"}

    modal = ActiveRuleManagerModal(settings)
    app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path))

    async with app.run_test() as pilot:
        await pilot.pause()
        app.push_screen(modal)
        await pilot.pause()

        table = modal.query_one("#rules-table", DataTable)
        table.move_cursor(row=0)
        target_rule = modal._get_selected_rule()
        target_pattern = target_rule["pattern"]

        # Press delete: triggers confirmation modal
        modal.action_delete_rule()
        await pilot.pause()
        assert isinstance(app.screen, DeleteRuleConfirmModal)
        confirm_modal = app.screen

        # Test Cancel: rule should NOT be deleted
        confirm_modal.action_cancel_button()
        await pilot.pause()
        assert target_pattern in settings.KEYWORD_RULES

        # Press delete again and Confirm
        modal.action_delete_rule()
        await pilot.pause()
        assert isinstance(app.screen, DeleteRuleConfirmModal)
        confirm_modal = app.screen
        confirm_modal.action_confirm_delete()
        await pilot.pause()

        assert target_pattern not in settings.KEYWORD_RULES


@pytest.mark.anyio
async def test_command_palette_navigation_to_rule_manager(tmp_path):
    """Verify command palette includes Open Active Rule Manager and launches it."""
    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path))

    cmd_ids = [c.id for c in DEFAULT_COMMAND_CATALOG]
    assert "open_active_rules" in cmd_ids
    cmd = next(c for c in DEFAULT_COMMAND_CATALOG if c.id == "open_active_rules")
    assert cmd.shortcut == "Ctrl+R"
    assert cmd.action_name == "action_open_active_rules"

    async with app.run_test() as pilot:
        await pilot.pause()
        app.action_open_active_rules()
        await pilot.pause()
        assert isinstance(app.screen, ActiveRuleManagerModal)


@pytest.mark.anyio
async def test_settings_dialog_button_navigation(tmp_path):
    """Verify settings modal contains button to launch Active Rule Manager."""
    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path))

    async with app.run_test() as pilot:
        await pilot.pause()
        settings_modal = SettingsModal(settings)
        app.push_screen(settings_modal)
        await pilot.pause()

        btn_rules = settings_modal.query_one("#btn-open-rules", Button)
        assert btn_rules is not None

        # Press button
        settings_modal.action_open_active_rules()
        await pilot.pause()
        assert isinstance(app.screen, ActiveRuleManagerModal)


@pytest.mark.anyio
async def test_ctrl_r_shortcut_opens_rule_manager(tmp_path):
    """Verify Ctrl+R keybinding opens ActiveRuleManagerModal."""
    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    settings._settings_model.AI_CONSENT_GRANTED = True
    app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path))

    # Verify class binding
    ctrl_r_bindings = [b for b in AutoSorterTUI.BINDINGS if b.key == "ctrl+r"]
    assert len(ctrl_r_bindings) == 1
    assert ctrl_r_bindings[0].action == "open_active_rules"

    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.press("ctrl+r")
        await pilot.pause()
        assert isinstance(app.screen, ActiveRuleManagerModal)


def test_disabled_rules_excluded_from_sorting_metadata_pass(tmp_path):
    """Verify disabled keyword rules and disabled policies are excluded during sorting evaluation."""
    from smart_autosorter.core.policy_engine import PolicyEngine

    settings = Settings(
        KEYWORD_RULES={"active_kw": "ActiveFolder"},
        DISABLED_KEYWORD_RULES={"disabled_kw": "DisabledFolder"},
        POLICIES=[
            {
                "type": "keyword",
                "expression": "active_pol",
                "target_path": "ActivePolicyFolder",
                "priority": 10,
                "enabled": True,
            },
            {
                "type": "keyword",
                "expression": "disabled_pol",
                "target_path": "DisabledPolicyFolder",
                "priority": 20,
                "enabled": False,
            },
        ],
    )

    # PolicyEngine evaluation directly
    res = PolicyEngine.evaluate_policies(
        file_path="test_disabled_pol.txt",
        doc_text="some text with disabled_pol",
        status_match=None,
        policies=settings.POLICIES,
    )
    # The higher-priority disabled_pol rule should be ignored
    assert res is None

    # Now with active_pol present
    res_active = PolicyEngine.evaluate_policies(
        file_path="test_active_pol.txt",
        doc_text="some text with active_pol and disabled_pol",
        status_match=None,
        policies=settings.POLICIES,
    )
    assert res_active is not None
    assert res_active.expression == "active_pol"
    assert res_active.target_path == "ActivePolicyFolder"


@pytest.mark.anyio
async def test_active_rule_manager_renders_all_action_buttons(tmp_path):
    """Criterion 1: ActiveRuleManagerModal renders buttons for Close, Toggle Status, Delete Rule, Edit Rule, Add Rule, Import Rules, Export Rules, and Browse Templates."""
    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    modal = ActiveRuleManagerModal(settings)
    app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path))

    async with app.run_test() as pilot:
        await pilot.pause()
        app.push_screen(modal)
        await pilot.pause()

        expected_buttons = {
            "btn-close-rules": "Close",
            "btn-toggle-rule": "Toggle Status",
            "btn-delete-rule": "Delete Rule",
            "btn-edit-rule": "Edit Rule",
            "btn-add-rule": "Add Rule",
            "btn-import-rules": "Import Rules",
            "btn-export-rules": "Export Rules",
            "btn-browse-templates": "Browse Templates",
        }

        for btn_id, label in expected_buttons.items():
            btn = modal.query_one(f"#{btn_id}", Button)
            assert btn is not None
            assert str(btn.label) == label


@pytest.mark.anyio
async def test_active_rule_manager_import_rules_workflow(tmp_path):
    """Criterion 2: Completing an import workflow in RuleImportModal updates the rules table without closing the rule manager."""
    from smart_autosorter.core.rule_importers import ImportResult

    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    settings.KEYWORD_RULES = {"invoice": "Invoices"}
    modal = ActiveRuleManagerModal(settings)
    app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path))

    async with app.run_test() as pilot:
        await pilot.pause()
        app.push_screen(modal)
        await pilot.pause()

        # Open import modal via button handler
        modal.action_import_rules()
        await pilot.pause()
        assert isinstance(app.screen, RuleImportModal)
        import_modal = app.screen

        # Simulate parsing rules into import modal
        import_modal.current_result = ImportResult(
            keyword_rules={"statement": "Statements", "receipt": "Receipts"},
            policies=[
                {
                    "type": "compliance",
                    "expression": "confidential",
                    "target_path": "Vault",
                    "priority": 10,
                    "enabled": True,
                }
            ],
            source_format="hazel",
        )

        # Merge imported rules
        import_modal.action_merge_rules()
        await pilot.pause()

        # Rule manager should remain active (not closed!)
        assert isinstance(app.screen, ActiveRuleManagerModal)
        table = modal.query_one("#rules-table", DataTable)
        patterns = [r["pattern"] for r in modal._rules_data]
        assert "invoice" in patterns
        assert "statement" in patterns
        assert "receipt" in patterns
        assert "confidential" in patterns
        assert table.row_count == 4


@pytest.mark.anyio
async def test_active_rule_manager_browse_templates_workflow(tmp_path):
    """Criterion 3: Applying template packs in TemplateGalleryModal updates the rules table immediately."""
    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    settings.KEYWORD_RULES = {"custom_kw": "CustomFolder"}
    modal = ActiveRuleManagerModal(settings)
    app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path))

    async with app.run_test() as pilot:
        await pilot.pause()
        app.push_screen(modal)
        await pilot.pause()

        # Open template gallery
        modal.action_browse_templates()
        await pilot.pause()
        assert isinstance(app.screen, TemplateGalleryModal)
        gallery_modal = app.screen

        # Select legal_contracts template and apply
        gallery_modal.query_one("#chk-gallery-legal_contracts").value = True
        gallery_modal.action_apply_templates()
        await pilot.pause()

        # Rule manager remains active and table reloads immediately
        assert isinstance(app.screen, ActiveRuleManagerModal)
        patterns = [r["pattern"] for r in modal._rules_data]
        assert "custom_kw" in patterns
        assert "contract" in patterns
        assert "lease" in patterns


@pytest.mark.anyio
async def test_active_rule_manager_export_rules_modal_launch(tmp_path):
    """Criterion 4: ExportRulesModal opens from the rule manager with accurate rule count and returns to manager."""
    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    settings.KEYWORD_RULES = {"invoice": "Invoices", "taxes": "Taxes"}
    settings.POLICIES = [
        {
            "type": "compliance",
            "expression": "confidential",
            "target_path": "Vault",
            "priority": 10,
            "enabled": True,
        }
    ]
    modal = ActiveRuleManagerModal(settings)
    app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path))

    async with app.run_test() as pilot:
        await pilot.pause()
        app.push_screen(modal)
        await pilot.pause()

        modal.action_export_rules()
        await pilot.pause()
        assert isinstance(app.screen, ExportRulesModal)
        export_modal = app.screen

        # Summary label should reflect 2 keyword rules and 1 policy
        summary_lbl = export_modal.query_one("#lbl-export-summary", Label)
        summary_text = str(summary_lbl.render())
        assert "Will write 3 rules" in summary_text
        assert "2 keyword" in summary_text
        assert "1 policy" in summary_text

        # Dismiss export modal
        await pilot.press("escape")
        await pilot.pause()
        assert isinstance(app.screen, ActiveRuleManagerModal)


@pytest.mark.anyio
async def test_active_rule_manager_keyboard_shortcuts(tmp_path):
    """Requirement 5: Keyboard shortcuts provide fast navigation to lifecycle actions."""
    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    settings.KEYWORD_RULES = {"invoice": "Invoices"}
    modal = ActiveRuleManagerModal(settings)
    app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path))

    async with app.run_test() as pilot:
        await pilot.pause()
        app.push_screen(modal)
        await pilot.pause()

        # Test ctrl+i opens RuleImportModal
        await pilot.press("ctrl+i")
        await pilot.pause()
        assert isinstance(app.screen, RuleImportModal)
        await pilot.press("escape")
        await pilot.pause()
        assert isinstance(app.screen, ActiveRuleManagerModal)

        # Test ctrl+e opens ExportRulesModal
        await pilot.press("ctrl+e")
        await pilot.pause()
        assert isinstance(app.screen, ExportRulesModal)
        await pilot.press("escape")
        await pilot.pause()
        assert isinstance(app.screen, ActiveRuleManagerModal)

        # Test ctrl+b opens TemplateGalleryModal
        await pilot.press("ctrl+b")
        await pilot.pause()
        assert isinstance(app.screen, TemplateGalleryModal)
        await pilot.press("escape")
        await pilot.pause()
        assert isinstance(app.screen, ActiveRuleManagerModal)


@pytest.mark.anyio
async def test_active_rule_manager_accessibility_announcements(tmp_path):
    """Criterion 5: Screen readers announce button focus and modal transitions accurately."""
    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    modal = ActiveRuleManagerModal(settings)
    app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path))

    async with app.run_test() as pilot:
        await pilot.pause()
        app.push_screen(modal)
        await pilot.pause()

        # Focus Import Rules button
        btn_import = modal.query_one("#btn-import-rules", Button)
        btn_import.focus()
        await pilot.pause()

        messages = [a["message"] for a in modal.announcements]
        assert any("Import Rules button focused" in m for m in messages)

        # Focus Export Rules button
        btn_export = modal.query_one("#btn-export-rules", Button)
        btn_export.focus()
        await pilot.pause()

        messages = [a["message"] for a in modal.announcements]
        assert any("Export Rules button focused" in m for m in messages)

        # Focus Browse Templates button
        btn_browse = modal.query_one("#btn-browse-templates", Button)
        btn_browse.focus()
        await pilot.pause()

        messages = [a["message"] for a in modal.announcements]
        assert any("Browse Templates button focused" in m for m in messages)


@pytest.mark.anyio
async def test_active_rule_manager_responsive_layout_no_clip(tmp_path):
    """Requirement 6 & Constraints: Button rows do not cause horizontal wrapping or clip on 80-col terminal displays."""
    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    modal = ActiveRuleManagerModal(settings)
    app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path))

    # Test standard 80-column display
    async with app.run_test(size=(80, 24)) as pilot:
        await pilot.pause()
        app.push_screen(modal)
        await pilot.pause()

        box = modal.query_one(".rule-manager-box")
        box_right = box.region.x + box.region.width

        for btn in modal.query(Button):
            btn_right = btn.region.x + btn.region.width
            # Each button must be positioned within the modal box
            assert btn_right <= box_right, (
                f"Button {btn.id} clips outside box right edge"
            )
            assert btn.region.x >= box.region.x, (
                f"Button {btn.id} clips outside box left edge"
            )


@pytest.mark.anyio
async def test_active_rule_manager_dismissal(tmp_path, mocker):
    """Verify ActiveRuleManagerModal dismisses on close button, action_close_rules, and escape."""
    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    modal = ActiveRuleManagerModal(settings)
    app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path))

    # Test legacy delegation
    close_spy = mocker.spy(modal, "action_close")
    dismiss_mock = mocker.patch.object(modal, "dismiss")
    announce_mock = mocker.patch.object(modal, "announce")

    modal.action_close_rules()
    assert close_spy.call_count == 1
    assert dismiss_mock.call_count == 1
    assert announce_mock.call_count == 1
    assert announce_mock.call_args[0][0] == "Closed active rule manager."

    modal.action_cancel()
    assert close_spy.call_count == 2
    assert dismiss_mock.call_count == 2

    # Test TUI interactions: close button and escape key
    async with app.run_test() as pilot:
        await pilot.pause()

        # Close button
        manager1 = ActiveRuleManagerModal(settings)
        app.push_screen(manager1)
        await pilot.pause()
        assert isinstance(app.screen, ActiveRuleManagerModal)

        manager1.query_one("#btn-close-rules", Button).press()
        await pilot.pause()
        assert not isinstance(app.screen, ActiveRuleManagerModal)

        # Escape key
        manager2 = ActiveRuleManagerModal(settings)
        app.push_screen(manager2)
        await pilot.pause()
        assert isinstance(app.screen, ActiveRuleManagerModal)

        await pilot.press("escape")
        await pilot.pause()
        assert not isinstance(app.screen, ActiveRuleManagerModal)


@pytest.mark.anyio
async def test_edit_active_and_disabled_extension_rules_flat_and_category(tmp_path):
    """Editing active/disabled flat and category extension rules persists changes and merges duplicate categories."""
    settings_file = tmp_path / "settings.json"
    settings = AppSettings(filepath=str(settings_file))
    settings.EXTENSION_CATEGORIES = {
        ".log": "Logs",
        "Documents": [".pdf", ".docx"],
        "Reports": [".pdf", ".csv"],
    }
    settings.DISABLED_EXTENSION_CATEGORIES = {
        ".bak": "Backups",
        "Archives": [".zip", ".7z"],
    }

    modal = ActiveRuleManagerModal(settings)
    app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path))

    async with app.run_test() as pilot:
        await pilot.pause()
        app.push_screen(modal)
        await pilot.pause()

        table = modal.query_one("#rules-table", DataTable)

        def _select_rule(pattern: str, *, enabled: bool) -> None:
            idx = next(
                i
                for i, r in enumerate(modal._filtered_rules_data)
                if r["pattern"] == pattern and bool(r.get("enabled")) is enabled
            )
            table.move_cursor(row=idx)

        # 1. Edit active flat extension rule (.log -> .txt / TextLogs)
        _select_rule(".log", enabled=True)
        modal.action_edit_rule()
        await pilot.pause()
        await pilot.pause()
        assert isinstance(app.screen, RuleEditModal)
        editor = app.screen
        assert editor.initial_kind == "extension"
        assert editor.query_one("#select-rule-kind", Select).value == "extension"
        editor.query_one("#input-rule-pattern", Input).value = ".txt"
        editor.query_one("#input-rule-target", Input).value = "TextLogs"
        editor.action_save()
        await pilot.pause()
        await pilot.pause()

        assert ".log" not in settings.EXTENSION_CATEGORIES
        assert settings.EXTENSION_CATEGORIES[".txt"] == "TextLogs"
        assert any(
            r["pattern"] == ".txt" and r["target_folder"] == "TextLogs"
            for r in modal._rules_data
        )
        assert any(
            "Updated extension rule" in a["message"] for a in modal.announcements
        )

        # 2. Edit disabled flat extension rule (.bak -> .old / OldBackups)
        _select_rule(".bak", enabled=False)
        modal.action_edit_rule()
        await pilot.pause()
        await pilot.pause()
        assert isinstance(app.screen, RuleEditModal)
        editor = app.screen
        assert editor.query_one("#select-rule-kind", Select).value == "extension"
        editor.query_one("#input-rule-pattern", Input).value = ".old"
        editor.query_one("#input-rule-target", Input).value = "OldBackups"
        editor.action_save()
        await pilot.pause()
        await pilot.pause()

        assert ".bak" not in settings.DISABLED_EXTENSION_CATEGORIES
        assert settings.DISABLED_EXTENSION_CATEGORIES[".old"] == "OldBackups"
        assert ".old" not in settings.EXTENSION_CATEGORIES

        # 3. Edit active category extension rule and rename into existing category (merges without duplicates)
        _select_rule(".pdf, .docx", enabled=True)
        modal.action_edit_rule()
        await pilot.pause()
        await pilot.pause()
        assert isinstance(app.screen, RuleEditModal)
        editor = app.screen
        assert editor.query_one("#select-rule-kind", Select).value == "extension"
        editor.query_one("#input-rule-pattern", Input).value = ".pdf, .rtf, .rtf"
        editor.query_one("#input-rule-target", Input).value = "Reports"
        editor.action_save()
        await pilot.pause()
        await pilot.pause()

        assert "Documents" not in settings.EXTENSION_CATEGORIES
        assert settings.EXTENSION_CATEGORIES["Reports"] == [".pdf", ".csv", ".rtf"]

        # 4. Edit disabled category extension rule preserving list shape and disabled status
        _select_rule(".zip, .7z", enabled=False)
        modal.action_edit_rule()
        await pilot.pause()
        await pilot.pause()
        assert isinstance(app.screen, RuleEditModal)
        editor = app.screen
        editor.query_one("#input-rule-pattern", Input).value = ".zip, .tar.gz"
        editor.query_one("#input-rule-target", Input).value = "Compressed"
        editor.action_save()
        await pilot.pause()
        await pilot.pause()

        assert "Archives" not in settings.DISABLED_EXTENSION_CATEGORIES
        assert settings.DISABLED_EXTENSION_CATEGORIES["Compressed"] == [
            ".zip",
            ".tar.gz",
        ]
        assert "Compressed" not in settings.EXTENSION_CATEGORIES


@pytest.mark.anyio
async def test_convert_extension_rule_to_keyword_and_policy(tmp_path):
    """Converting an extension rule to a keyword rule or policy removes original_key and persists the new rule."""
    settings_file = tmp_path / "settings.json"
    settings = AppSettings(filepath=str(settings_file))
    settings.EXTENSION_CATEGORIES = {
        ".csv": "Spreadsheets",
        "Media": [".mp4", ".mov"],
    }
    settings.DISABLED_EXTENSION_CATEGORIES = {
        ".raw": "Photos/RAW",
    }

    modal = ActiveRuleManagerModal(settings)
    app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path))

    async with app.run_test() as pilot:
        await pilot.pause()
        app.push_screen(modal)
        await pilot.pause()

        table = modal.query_one("#rules-table", DataTable)

        def _select_rule(pattern: str, *, enabled: bool) -> None:
            idx = next(
                i
                for i, r in enumerate(modal._filtered_rules_data)
                if r["pattern"] == pattern and bool(r.get("enabled")) is enabled
            )
            table.move_cursor(row=idx)

        # 1. Convert active extension rule (.csv) to keyword rule
        _select_rule(".csv", enabled=True)
        modal.action_edit_rule()
        await pilot.pause()
        await pilot.pause()
        assert isinstance(app.screen, RuleEditModal)
        editor = app.screen
        editor.query_one("#select-rule-kind", Select).value = "keyword"
        editor.query_one("#input-rule-pattern", Input).value = "spreadsheet"
        editor.query_one("#input-rule-target", Input).value = "Spreadsheets/Reports"
        editor.action_save()
        await pilot.pause()
        await pilot.pause()

        assert ".csv" not in settings.EXTENSION_CATEGORIES
        assert settings.KEYWORD_RULES["spreadsheet"] == "Spreadsheets/Reports"

        # 2. Convert active category extension rule (Media) to policy via rename_pattern promotion
        _select_rule(".mp4, .mov", enabled=True)
        modal.action_edit_rule()
        await pilot.pause()
        await pilot.pause()
        assert isinstance(app.screen, RuleEditModal)
        editor = app.screen
        editor.query_one("#input-rule-pattern", Input).value = ".mp4"
        editor.query_one("#input-rule-target", Input).value = "Videos"
        editor.query_one("#input-rule-rename-pattern", Input).value = "{date}_{stem}"
        editor.action_save()
        await pilot.pause()
        await pilot.pause()

        assert "Media" not in settings.EXTENSION_CATEGORIES
        assert len(settings.POLICIES) == 1
        assert settings.POLICIES[0]["expression"] == ".mp4"
        assert settings.POLICIES[0]["target_path"] == "Videos"
        assert settings.POLICIES[0]["rename_pattern"] == "{date}_{stem}"
        assert settings.POLICIES[0]["enabled"] is True

        # 3. Convert disabled flat extension rule (.raw) to policy via Rule Category selector
        _select_rule(".raw", enabled=False)
        modal.action_edit_rule()
        await pilot.pause()
        await pilot.pause()
        assert isinstance(app.screen, RuleEditModal)
        editor = app.screen
        editor.query_one("#select-rule-kind", Select).value = "policy"
        editor.query_one("#input-rule-target", Input).value = "Photos/Archive"
        editor.action_save()
        await pilot.pause()
        await pilot.pause()

        assert ".raw" not in settings.DISABLED_EXTENSION_CATEGORIES
        assert len(settings.POLICIES) == 2
        assert settings.POLICIES[1]["expression"] == ".raw"
        assert settings.POLICIES[1]["target_path"] == "Photos/Archive"
        assert settings.POLICIES[1]["enabled"] is False


@pytest.mark.anyio
async def test_rule_edit_modal_extension_validation_and_live_preview(tmp_path):
    """RuleEditModal rejects empty extension lists and template targets, and previews comma-separated extensions."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "report.pdf").write_text("quarterly report", encoding="utf-8")
    (workspace / "backup.tar.gz").write_bytes(b"gz")
    (workspace / "notes.txt").write_text("plain notes", encoding="utf-8")

    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    app = AutoSorterTUI(settings=settings, base_dir=str(workspace))

    async with app.run_test() as pilot:
        await pilot.pause()
        editor = RuleEditModal(
            title="Edit Extension Rule",
            pattern=".pdf, tar.gz",
            target_folder="Documents",
            rule_kind="extension",
            settings=settings,
            base_dir=str(workspace),
        )
        app.push_screen(editor)
        await pilot.pause()
        await app.workers.wait_for_complete()
        await pilot.pause()
        await app.workers.wait_for_complete()
        await pilot.pause()

        assert editor.initial_kind == "extension"
        assert editor.query_one("#select-rule-kind", Select).value == "extension"

        # Live preview matches report.pdf and backup.tar.gz (2 of 3 files)
        preview_lbl = editor.query_one("#lbl-rule-preview", Label)
        assert "Workspace matches: 2 of 3 file(s)" in str(preview_lbl.render())

        draft = editor._read_draft_state()
        assert editor._matches_draft(draft, str(workspace), "report.pdf") is True
        assert editor._matches_draft(draft, str(workspace), "backup.tar.gz") is True
        assert editor._matches_draft(draft, str(workspace), "notes.txt") is False

        inp_pattern = editor.query_one("#input-rule-pattern", Input)
        inp_target = editor.query_one("#input-rule-target", Input)
        err_lbl = editor.query_one("#lbl-rule-error", Label)

        # Reject empty comma-separated extension list
        inp_pattern.value = " , , "
        editor.action_save()
        await pilot.pause()
        assert "empty" in str(err_lbl.render()).lower()
        assert isinstance(app.screen, RuleEditModal)

        # Reject {token} template target path for simple extension rule
        inp_pattern.value = ".pdf, .docx"
        inp_target.value = "Documents/{year}"
        editor.action_save()
        await pilot.pause()
        assert "template" in str(err_lbl.render()).lower()
        assert isinstance(app.screen, RuleEditModal)

        # Valid save dismisses modal with kind="extension"
        inp_target.value = "Documents/PDFs"
        editor.action_save()
        await pilot.pause()
        assert not isinstance(app.screen, RuleEditModal)


@pytest.mark.anyio
async def test_rule_edit_modal_validation_error_toast_and_announce_parity(
    tmp_path, monkeypatch
):
    """RuleEditModal preserves error label, assertive announce, and toast parity across error types."""
    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path))

    announcements: list[tuple[str, str | None]] = []
    notifications: list[tuple[str, str | None]] = []

    async with app.run_test() as pilot:
        await pilot.pause()
        editor = RuleEditModal(title="Add Rule")
        app.push_screen(editor)
        await pilot.pause()

        monkeypatch.setattr(
            editor,
            "announce",
            lambda msg, priority=None, **_kw: announcements.append((msg, priority)),
        )
        monkeypatch.setattr(
            app,
            "notify",
            lambda msg, severity=None, **_kw: notifications.append((msg, severity)),
        )

        inp_pattern = editor.query_one("#input-rule-pattern", Input)
        inp_target = editor.query_one("#input-rule-target", Input)
        err_lbl = editor.query_one("#lbl-rule-error", Label)

        # 1. Empty pattern: label + assertive announce, no toast notification
        announcements.clear()
        editor.action_save()
        await pilot.pause()
        assert str(err_lbl.render()) == "Rule pattern/keyword cannot be empty."
        assert err_lbl.has_class("visible")
        assert announcements[-1] == (
            "Rule pattern/keyword cannot be empty.",
            "assertive",
        )
        assert notifications == []

        # 2. Invalid path wording split: label vs announce vs raw notify
        inp_pattern.value = "invoice"
        inp_target.value = "../escape"
        await pilot.pause()
        announcements.clear()
        editor.action_save()
        await pilot.pause()
        label_text = str(err_lbl.render())
        assert label_text.startswith("Invalid path: ")
        raw_reason = label_text.removeprefix("Invalid path: ")
        assert announcements[-1] == (f"Invalid target path: {raw_reason}", "assertive")
        assert notifications[-1] == (raw_reason, "error")

        # 3. Unsupported policy action: label, assertive announce, and error toast match
        editor.query_one("#select-rule-kind", Select).value = "policy"
        await pilot.pause()
        inp_target.value = "Finance/Invoices"
        editor.query_one("#input-policy-action", Input).value = "disintegrate"
        await pilot.pause()
        announcements.clear()
        editor.action_save()
        await pilot.pause()
        action_msg = str(err_lbl.render())
        assert "Unsupported policy action 'disintegrate'" in action_msg
        assert announcements[-1] == (action_msg, "assertive")
        assert notifications[-1] == (action_msg, "error")

        # 4. Non-integer priority: label + assertive announce, no new toast
        notify_count = len(notifications)
        editor.query_one("#input-policy-action", Input).value = ""
        editor.query_one("#input-policy-priority", Input).value = "abc"
        await pilot.pause()
        announcements.clear()
        editor.action_save()
        await pilot.pause()
        assert str(err_lbl.render()) == "Policy priority must be a valid integer."
        assert announcements[-1] == (
            "Policy priority must be a valid integer.",
            "assertive",
        )
        assert len(notifications) == notify_count


@pytest.mark.anyio
async def test_active_rule_manager_caches_rules_on_filter_and_reloads_on_mutation_and_scope(
    tmp_path, monkeypatch
):
    """Modal loads once on open, zero times on filter/tab/test-file updates, and reloads on mutation or scope switch."""
    from types import SimpleNamespace

    import smart_autosorter.core.policy_engine as pe

    scope_dir = tmp_path / "scoped_folder"
    scope_dir.mkdir()

    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    settings.AI_CONSENT_GRANTED = False
    settings.POLICIES = [
        {
            "type": "pattern",
            "expression": "Screenshot*",
            "target_path": "Media/Screenshots",
            "priority": 82,
            "enabled": True,
        },
        {
            "type": "pattern",
            "expression": "Screenshot_2026*",
            "target_path": "Screenshots/2026",
            "priority": 75,
            "enabled": True,
        },
    ]
    settings.KEYWORD_RULES = {"invoice": "Invoices", "receipt": "Receipts"}
    settings.DISABLED_KEYWORD_RULES = {"draft": "Drafts"}
    settings.FOLDER_RULE_SCOPES = {
        str(scope_dir): {"KEYWORD_RULES": {"scoped_kw": "Scoped/Target"}}
    }

    load_calls = 0
    orig_load = ActiveRuleManagerModal._load_rules_data

    def _spy_load(self: ActiveRuleManagerModal) -> list[dict]:
        nonlocal load_calls
        load_calls += 1
        return orig_load(self)

    mask_calls = 0
    orig_is_masked_by = pe.is_masked_by

    def _spy_is_masked_by(high: dict, low: dict) -> bool:
        nonlocal mask_calls
        mask_calls += 1
        return orig_is_masked_by(high, low)

    monkeypatch.setattr(ActiveRuleManagerModal, "_load_rules_data", _spy_load)
    monkeypatch.setattr(pe, "is_masked_by", _spy_is_masked_by)

    app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path))
    modal = ActiveRuleManagerModal(settings)

    async with app.run_test(size=(110, 34)) as pilot:
        await pilot.pause()
        app.push_screen(modal)
        await pilot.pause()

        # 1. Exactly one reload on modal open (not two)
        assert load_calls == 1
        open_mask_calls = mask_calls
        assert open_mask_calls > 0
        table = modal.query_one("#rules-table", DataTable)
        assert table.row_count == 5

        # 2. Search input keystrokes must not reload or re-run masking
        inp = modal.query_one("#inp-rule-filter", Input)
        inp.value = "invoice"
        await pilot.pause()
        assert table.row_count == 1
        assert load_calls == 1
        assert mask_calls == open_mask_calls

        inp.value = ""
        await pilot.pause()
        assert table.row_count == 5
        assert load_calls == 1
        assert mask_calls == open_mask_calls

        # 3. Status filter tab switches must not reload or re-run masking
        modal._set_status_filter("masked")
        await pilot.pause()
        assert table.row_count == 1
        assert load_calls == 1
        assert mask_calls == open_mask_calls

        modal._set_status_filter("disabled")
        await pilot.pause()
        assert table.row_count == 1
        assert load_calls == 1
        assert mask_calls == open_mask_calls

        modal._set_status_filter("all")
        await pilot.pause()
        assert table.row_count == 5
        assert load_calls == 1
        assert mask_calls == open_mask_calls

        # 4. File test highlighting and clear must not reload or re-run masking
        modal._selected_test_item = "invoice.pdf"
        fake_exp = SimpleNamespace(
            matched=True,
            halted=False,
            halted_by=None,
            clauses=[],
            shadowed_matches=[],
            winning_rule=SimpleNamespace(
                tier="Keyword",
                rule_kind="keyword",
                rule_key="invoice",
                rule_label="invoice",
                policy_index=None,
                target_path="Invoices",
                action="move",
            ),
        )
        modal._apply_file_test_result("invoice.pdf", fake_exp)
        await pilot.pause()
        assert load_calls == 1
        assert mask_calls == open_mask_calls

        test_sel = modal.query_one("#select-test-file", Select)
        modal.on_test_file_changed(Select.Changed(test_sel, Select.NULL))
        await pilot.pause()
        assert load_calls == 1
        assert mask_calls == open_mask_calls

        # 5. Mutations must trigger a full reload
        table.move_cursor(row=0)
        await pilot.pause()
        modal.action_toggle_rule()
        await pilot.pause()
        assert load_calls == 2

        # 6. Scope switch must trigger a full reload
        modal._apply_scope_selection(str(scope_dir))
        await pilot.pause()
        assert load_calls == 3
        assert any(r["pattern"] == "scoped_kw" for r in modal._rules_data)
