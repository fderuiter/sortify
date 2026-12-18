"""Tests for folder deletion tombstones and unified CLI/TUI folder scoping."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from pydantic import ValidationError
from textual.widgets import DataTable

from app.config import AppSettings, Settings
from app.core.metadata import explain_file_routing
from app.core.rule_importers import SortifyRuleImporter
from app.core.rule_scopes import (
    _policy_tombstone_key,
    normalize_folder_scope_key,
    resolve_closest_folder_scope,
)
from app.core.rule_templates import export_active_rules
from app.ui.modals.rules import (
    ActiveRuleManagerModal,
    DeleteRuleConfirmModal,
    RuleEditModal,
)
from app.ui.tui import AutoSorterTUI

REPO_ROOT = Path(__file__).resolve().parent.parent


def _run_cli(
    args: list[str],
    *,
    env: dict[str, str] | None = None,
) -> tuple[int, str, str]:
    merged_env = dict(os.environ)
    merged_env["PYTHON_KEYRING_BACKEND"] = "keyring.backends.fail.Keyring"
    if env:
        merged_env.update(env)
    proc = subprocess.run(
        [sys.executable, "-m", "app.main", *args],
        cwd=str(REPO_ROOT),
        env=merged_env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    return proc.returncode, proc.stdout, proc.stderr


def test_folder_tombstones_persist_across_reload_for_all_rule_kinds(tmp_path: Path):
    """Deleting global keyword, learned, extension, and single/compound policies in a folder scope persists tombstones and leaves globals intact."""
    settings_path = tmp_path / "settings.json"
    folder = tmp_path / "ProjectA"
    other_folder = tmp_path / "ProjectB"
    folder.mkdir()
    other_folder.mkdir()

    single_policy = {
        "type": "pattern",
        "expression": "*.tmp",
        "target_path": "Temp/Junk",
        "priority": 85,
        "enabled": True,
    }
    compound_policy = {
        "type": "pattern",
        "expression": "pdf + invoice",
        "target_path": "Finances/Compound",
        "priority": 92,
        "enabled": True,
        "match_mode": "all",
        "conditions": [
            {"field": "extension", "operator": "equals", "value": "pdf"},
            {"field": "name", "operator": "contains", "value": "invoice"},
        ],
    }

    settings = AppSettings(filepath=str(settings_path))
    settings.KEYWORD_RULES = {
        "invoice": "Finances/Invoices",
        "receipt": "Finances/Receipts",
    }
    settings.LEARNED_RULES = {"acme corp": "Vendors/Acme"}
    settings.EXTENSION_CATEGORIES = {"Documents": [".pdf", ".docx"], ".csv": "Data/CSV"}
    settings.POLICIES = [single_policy, compound_policy]
    settings.flush()

    scope = settings.for_folder(str(folder), fallback_to_global=True)

    # Delete inherited global keyword rule
    kw_map = dict(scope.KEYWORD_RULES)
    kw_map.pop("invoice")
    scope.KEYWORD_RULES = kw_map

    # Delete inherited global learned rule
    learned_map = dict(scope.LEARNED_RULES)
    learned_map.pop("acme corp")
    scope.LEARNED_RULES = learned_map

    # Delete inherited global extension category
    ext_map = dict(scope.EXTENSION_CATEGORIES)
    ext_map.pop("Documents")
    scope.EXTENSION_CATEGORIES = ext_map

    # Delete both inherited global policies (single + compound)
    pols = list(scope.POLICIES)
    assert len(pols) == 2
    scope.POLICIES = []

    settings.flush()

    # Global root settings must remain completely unchanged
    assert settings.KEYWORD_RULES == {
        "invoice": "Finances/Invoices",
        "receipt": "Finances/Receipts",
    }
    assert settings.LEARNED_RULES == {"acme corp": "Vendors/Acme"}
    assert settings.EXTENSION_CATEGORIES == {
        "Documents": [".pdf", ".docx"],
        ".csv": "Data/CSV",
    }
    assert len(settings.POLICIES) == 2

    # Reload from disk and verify tombstones keep all deleted rules suppressed in ProjectA
    reloaded = AppSettings(filepath=str(settings_path))
    scope_reloaded = reloaded.for_folder(str(folder), fallback_to_global=True)
    assert "invoice" not in scope_reloaded.KEYWORD_RULES
    assert scope_reloaded.KEYWORD_RULES == {"receipt": "Finances/Receipts"}
    assert scope_reloaded.LEARNED_RULES == {}
    assert "Documents" not in scope_reloaded.EXTENSION_CATEGORIES
    assert ".csv" in scope_reloaded.EXTENSION_CATEGORIES
    assert scope_reloaded.POLICIES == []

    # Verify sibling folder still inherits all global rules
    other_scope = reloaded.for_folder(str(other_folder), fallback_to_global=True)
    assert "invoice" in other_scope.KEYWORD_RULES
    assert "acme corp" in other_scope.LEARNED_RULES
    assert "Documents" in other_scope.EXTENSION_CATEGORIES
    assert len(other_scope.POLICIES) == 2

    # Verify runtime routing in explain_file_routing respects tombstones
    test_file = folder / "invoice_acme.pdf"
    test_file.write_text("invoice acme", encoding="utf-8")
    exp = explain_file_routing(
        str(test_file),
        reloaded,
        folder=str(folder),
        abs_file_path=str(test_file),
        include_default_extension_categories=False,
    )
    assert not exp.matched


def test_folder_rename_and_readd_clears_tombstone(tmp_path: Path):
    """Renaming a global rule suppresses the old key without duplicates; re-adding clears the tombstone."""
    settings_path = tmp_path / "settings.json"
    folder = tmp_path / "Work"
    folder.mkdir()

    settings = AppSettings(filepath=str(settings_path))
    settings.KEYWORD_RULES = {"invoice": "Finances/Invoices"}
    settings.flush()

    scope = settings.for_folder(str(folder), fallback_to_global=True)
    kw = dict(scope.KEYWORD_RULES)
    kw.pop("invoice")
    kw["bill"] = "Work/Bills"
    scope.KEYWORD_RULES = kw
    settings.flush()

    reloaded = AppSettings(filepath=str(settings_path))
    reloaded_scope = reloaded.for_folder(str(folder), fallback_to_global=True)
    assert reloaded_scope.KEYWORD_RULES == {"bill": "Work/Bills"}
    assert "invoice" not in reloaded_scope.KEYWORD_RULES
    assert reloaded.KEYWORD_RULES == {"invoice": "Finances/Invoices"}

    # Re-add previously suppressed 'invoice' rule -> clears tombstone
    kw2 = dict(reloaded_scope.KEYWORD_RULES)
    kw2["invoice"] = "Finances/Invoices"
    reloaded_scope.KEYWORD_RULES = kw2
    reloaded.flush()

    reloaded2 = AppSettings(filepath=str(settings_path))
    scope_key = normalize_folder_scope_key(str(folder))
    raw_entry = reloaded2.FOLDER_RULE_SCOPES.get(scope_key, {})
    assert "DELETED_KEYWORD_RULES" not in raw_entry
    assert reloaded2.for_folder(str(folder), fallback_to_global=True).KEYWORD_RULES == {
        "invoice": "Finances/Invoices",
        "bill": "Work/Bills",
    }


def test_legacy_settings_without_tombstones_load_and_validator_rejects_bad_tombstones(
    tmp_path: Path,
):
    """Existing settings.json without tombstone keys loads cleanly; malformed tombstones fail validation."""
    folder = tmp_path / "Legacy"
    folder.mkdir()
    settings_path = tmp_path / "legacy_settings.json"
    settings_path.write_text(
        json.dumps(
            {
                "KEYWORD_RULES": {"invoice": "Finances/Invoices"},
                "FOLDER_RULE_SCOPES": {
                    str(folder): {"KEYWORD_RULES": {"draft": "Work/Drafts"}}
                },
            }
        ),
        encoding="utf-8",
    )

    loaded = AppSettings(filepath=str(settings_path))
    scoped = loaded.for_folder(str(folder), fallback_to_global=True)
    assert scoped.KEYWORD_RULES == {
        "invoice": "Finances/Invoices",
        "draft": "Work/Drafts",
    }

    with pytest.raises(ValidationError):
        Settings(
            FOLDER_RULE_SCOPES={str(folder): {"DELETED_KEYWORD_RULES": "not-a-list"}}
        )

    with pytest.raises(ValidationError):
        Settings(FOLDER_RULE_SCOPES={str(folder): {"DELETED_POLICIES": ["   "]}})


def test_export_and_reimport_preserves_folder_tombstones(tmp_path: Path):
    """Exporting to Sortify JSON and re-importing preserves all folder suppression tombstones."""
    folder = tmp_path / "ScopedExport"
    folder.mkdir()
    src_settings = AppSettings(filepath=str(tmp_path / "src_settings.json"))
    pol = {
        "type": "pattern",
        "expression": "*.bak",
        "target_path": "Backups",
        "priority": 80,
        "enabled": True,
    }
    src_settings.KEYWORD_RULES = {"invoice": "Finances/Invoices"}
    src_settings.LEARNED_RULES = {"q1 deck": "Exec/Decks"}
    src_settings.EXTENSION_CATEGORIES = {"Docs": [".pdf"]}
    src_settings.POLICIES = [pol]

    scope = src_settings.for_folder(str(folder), fallback_to_global=True)
    kw = dict(scope.KEYWORD_RULES)
    kw.pop("invoice")
    scope.KEYWORD_RULES = kw
    lr = dict(scope.LEARNED_RULES)
    lr.pop("q1 deck")
    scope.LEARNED_RULES = lr
    ex = dict(scope.EXTENSION_CATEGORIES)
    ex.pop("Docs")
    scope.EXTENSION_CATEGORIES = ex
    _ = list(scope.POLICIES)
    scope.POLICIES = []
    src_settings.flush()

    export_file = tmp_path / "rules_backup.json"
    export_active_rules(src_settings, "sortify_json", str(export_file))

    dest_settings = AppSettings(filepath=str(tmp_path / "dest_settings.json"))
    importer = SortifyRuleImporter()
    res = importer.parse_file(export_file)
    res.merge_into_settings(
        dest_settings, import_disabled=False, default_strategy="overwrite"
    )
    dest_settings.flush()

    reloaded_dest = AppSettings(filepath=str(tmp_path / "dest_settings.json"))
    dest_scope = reloaded_dest.for_folder(str(folder), fallback_to_global=True)
    assert dest_scope.KEYWORD_RULES == {}
    assert dest_scope.LEARNED_RULES == {}
    assert dest_scope.EXTENSION_CATEGORIES == {}
    assert dest_scope.POLICIES == []
    # Global rules were imported intact
    assert reloaded_dest.KEYWORD_RULES == {"invoice": "Finances/Invoices"}
    assert len(reloaded_dest.POLICIES) == 1
    norm_key = normalize_folder_scope_key(str(folder))
    assert (
        _policy_tombstone_key(pol)
        in reloaded_dest.FOLDER_RULE_SCOPES[norm_key]["DELETED_POLICIES"]
    )


@pytest.mark.cross_platform
def test_cli_folder_scoping_list_origin_disable_remove_and_single_file_test(
    tmp_path: Path,
):
    """CLI rules list/disable/remove honor global inheritance + --local-only, and single-file rules test auto-resolves folder scope."""
    app_dir = tmp_path / "app_dir"
    settings_path = tmp_path / "settings.json"
    folder = tmp_path / "ClientA"
    nested = folder / "Subdir"
    nested.mkdir(parents=True)

    settings = AppSettings(filepath=str(settings_path))
    settings.KEYWORD_RULES = {
        "invoice": "Global/Invoices",
        "contract": "Global/Contracts",
    }
    scope = settings.for_folder(str(folder), fallback_to_global=True)
    scope.KEYWORD_RULES = {
        "contract": "ClientA/Contracts",
        "brief": "ClientA/Briefs",
    }
    settings.flush()

    env = {"AUTOSORTER_APP_DIR": str(app_dir)}

    # 1. `rules list --folder` includes global, override, and folder origins in JSON and human modes
    rc, out_json, err = _run_cli(
        [
            "rules",
            "list",
            "--folder",
            str(folder),
            "--settings-file",
            str(settings_path),
            "--json",
        ],
        env=env,
    )
    assert rc == 0, err
    payload = json.loads(out_json)
    by_pat = {r["pattern"]: r for r in payload["rules"]}
    assert set(by_pat.keys()) == {"invoice", "contract", "brief"}
    assert by_pat["invoice"]["origin"] == "global"
    assert by_pat["contract"]["origin"] == "override"
    assert by_pat["brief"]["origin"] == "folder"

    rc_h, out_h, err_h = _run_cli(
        [
            "rules",
            "list",
            "--folder",
            str(folder),
            "--settings-file",
            str(settings_path),
        ],
        env=env,
    )
    assert rc_h == 0, err_h
    assert "[global]" in out_h
    assert "[override]" in out_h
    assert "[folder]" in out_h

    # 2. `--local-only` restricts output to folder-local entries only
    rc_loc, out_loc, err_loc = _run_cli(
        [
            "rules",
            "list",
            "--folder",
            str(folder),
            "--local-only",
            "--settings-file",
            str(settings_path),
            "--json",
        ],
        env=env,
    )
    assert rc_loc == 0, err_loc
    loc_pats = {r["pattern"] for r in json.loads(out_loc)["rules"]}
    assert loc_pats == {"contract", "brief"}

    # 3. `rules disable` on an inherited global rule succeeds with exit code 0 and leaves global untouched
    rc_dis, out_dis, err_dis = _run_cli(
        [
            "rules",
            "disable",
            "invoice",
            "--folder",
            str(folder),
            "--settings-file",
            str(settings_path),
            "--json",
        ],
        env=env,
    )
    assert rc_dis == 0, err_dis
    assert json.loads(out_dis)["status"] == "disabled"
    reloaded = AppSettings(filepath=str(settings_path))
    assert "invoice" in reloaded.KEYWORD_RULES
    assert "invoice" not in reloaded.for_folder(str(folder)).KEYWORD_RULES
    assert "invoice" in reloaded.for_folder(str(folder)).DISABLED_KEYWORD_RULES

    # 4. `rules remove` on an inherited global rule succeeds with exit code 0 and persists tombstone
    rc_rem, out_rem, err_rem = _run_cli(
        [
            "rules",
            "remove",
            "invoice",
            "--folder",
            str(folder),
            "--settings-file",
            str(settings_path),
            "--yes",
            "--json",
        ],
        env=env,
    )
    assert rc_rem == 0, err_rem
    assert json.loads(out_rem)["removed_count"] == 1
    reloaded2 = AppSettings(filepath=str(settings_path))
    assert "invoice" in reloaded2.KEYWORD_RULES
    assert "invoice" not in reloaded2.for_folder(str(folder)).KEYWORD_RULES
    assert "invoice" not in reloaded2.for_folder(str(folder)).DISABLED_KEYWORD_RULES

    # 5. Single-file `rules test` without `--folder` resolves closest matching scope in FOLDER_RULE_SCOPES
    nested_contract = nested / "client_contract.txt"
    nested_contract.write_text("contract details", encoding="utf-8")
    assert resolve_closest_folder_scope(
        reloaded2, nested_contract
    ) == normalize_folder_scope_key(str(folder))

    rc_test, out_test, err_test = _run_cli(
        [
            "rules",
            "test",
            str(nested_contract),
            "--settings-file",
            str(settings_path),
            "--json",
        ],
        env=env,
    )
    assert rc_test == 0, err_test
    test_payload = json.loads(out_test)
    assert test_payload["matched"] is True
    assert test_payload["target_path"] == "ClientA/Contracts"
    assert os.path.normcase(str(test_payload["scope"])).endswith(
        os.path.normcase("ClientA")
    )

    # Tombstoned global rule ('invoice') does NOT match in single-file `rules test`
    nested_invoice = nested / "invoice_99.txt"
    nested_invoice.write_text("invoice", encoding="utf-8")
    rc_test2, out_test2, err_test2 = _run_cli(
        [
            "rules",
            "test",
            str(nested_invoice),
            "--settings-file",
            str(settings_path),
            "--json",
        ],
        env=env,
    )
    assert rc_test2 == 0, err_test2
    test_payload2 = json.loads(out_test2)
    assert (
        test_payload2["winning_rule"] is None
        or test_payload2["winning_rule"]["rule_label"] != "invoice"
    )


@pytest.mark.anyio
async def test_tui_active_rule_manager_origin_column_and_suppression_toasts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """ActiveRuleManagerModal shows Origin column (Global/Folder/Override) and suppresses global rules on delete/rename."""
    folder = tmp_path / "Workspace"
    folder.mkdir()
    settings_path = tmp_path / "settings.json"

    root_settings = AppSettings(filepath=str(settings_path))
    root_settings.AI_CONSENT_GRANTED = False
    root_settings.KEYWORD_RULES = {
        "invoice": "Global/Invoices",
        "contract": "Global/Contracts",
    }
    scoped_init = root_settings.for_folder(str(folder), fallback_to_global=True)
    scoped_init.KEYWORD_RULES = {
        "contract": "Workspace/Contracts",
        "notes": "Workspace/Notes",
    }
    root_settings.flush()

    scoped_view = root_settings.for_folder(str(folder), fallback_to_global=True)
    app = AutoSorterTUI(settings=root_settings, base_dir=str(folder))
    modal = ActiveRuleManagerModal(scoped_view)

    notifications: list[str] = []

    async with app.run_test(size=(120, 36)) as pilot:
        monkeypatch.setattr(
            app, "notify", lambda msg, **_kw: notifications.append(str(msg))
        )
        await pilot.pause()
        app.push_screen(modal)
        await pilot.pause()

        table = modal.query_one("#rules-table", DataTable)
        col_labels = [str(c.label) for c in table.columns.values()]
        assert "Origin" in col_labels
        origin_col_idx = col_labels.index("Origin")

        origins_by_pat = {
            r["pattern"]: str(table.get_row_at(i)[origin_col_idx])
            for i, r in enumerate(modal._filtered_rules_data)
        }
        assert origins_by_pat == {
            "invoice": "Global",
            "contract": "Override",
            "notes": "Folder",
        }

        # Delete global 'invoice' rule inside folder scope -> suppressed toast + tombstone persisted
        inv_idx = next(
            i
            for i, r in enumerate(modal._filtered_rules_data)
            if r["pattern"] == "invoice"
        )
        table.move_cursor(row=inv_idx)
        await pilot.pause()
        modal.action_delete_rule()
        await pilot.pause()
        assert isinstance(app.screen, DeleteRuleConfirmModal)
        app.screen.dismiss(True)
        await pilot.pause()

        assert any("Suppressed global rule 'invoice'" in n for n in notifications)
        assert "invoice" not in {r["pattern"] for r in modal._rules_data}
        assert "invoice" in root_settings.KEYWORD_RULES

        # Rename 'contract' (Override of global) -> 'agreement' -> suppresses old key without duplicates
        con_idx = next(
            i
            for i, r in enumerate(modal._filtered_rules_data)
            if r["pattern"] == "contract"
        )
        table.move_cursor(row=con_idx)
        await pilot.pause()
        modal.action_edit_rule()
        await pilot.pause()
        assert isinstance(app.screen, RuleEditModal)
        app.screen.dismiss(
            {
                "kind": "keyword",
                "pattern": "agreement",
                "target": "Workspace/Agreements",
            }
        )
        await pilot.pause()

        assert any("Suppressed global rule 'contract'" in n for n in notifications)
        remaining_pats = {r["pattern"] for r in modal._rules_data}
        assert remaining_pats == {"agreement", "notes"}

        # Reload from disk and verify zero resurrection or duplication
        reloaded = AppSettings(filepath=str(settings_path))
        assert reloaded.KEYWORD_RULES == {
            "invoice": "Global/Invoices",
            "contract": "Global/Contracts",
        }
        assert reloaded.for_folder(
            str(folder), fallback_to_global=True
        ).KEYWORD_RULES == {
            "agreement": "Workspace/Agreements",
            "notes": "Workspace/Notes",
        }
