"""Tests for headless `smart-autosorter rules import` and `rules export` CLI subcommands."""

import json
import plistlib
from pathlib import Path

import pytest

from smart_autosorter.config import AppSettings
from tests.cli_harness import run_cli


@pytest.mark.xdist_group(name="rules_cli")
def test_rules_import_dry_run_default_disabled_and_enable_flag(tmp_path):
    """Verify `rules import` previews without saving on --dry-run, stages disabled by default, and activates with --enable."""
    settings_path = tmp_path / "settings.json"
    seed = AppSettings(filepath=str(settings_path))
    seed.KEYWORD_RULES = {"invoice": "Existing/Invoices"}
    seed._save()
    seed.flush()

    hazel_file = tmp_path / "imported.hazelrules"
    hazel_payload = {
        "Rules": [
            {
                "NSRuleName": "Invoices Absolute",
                "NSRuleConditions": [
                    {"target": "Name", "operator": "contains", "value": "invoice"},
                ],
                "NSRuleActions": [{"DestinationPath": "/Users/alice/Finance/Invoices"}],
            },
            {
                "NSRuleName": "Unsupported Opened Skip",
                "NSRuleConditions": [
                    {"target": "Name", "operator": "contains", "value": "huge"},
                    {
                        "target": "Date Last Opened",
                        "operator": "is after",
                        "value": "2025-01-01",
                    },
                ],
                "NSRuleActions": [{"DestinationPath": "Finance/Oversized"}],
            },
            {
                "NSRuleName": "Receipts New",
                "NSRuleConditions": [
                    {"target": "Name", "operator": "contains", "value": "receipt"},
                ],
                "NSRuleActions": [{"DestinationPath": "Finance/Receipts"}],
            },
            {
                "NSRuleName": "Archive Extractor",
                "NSRuleConditions": [
                    {"target": "Extension", "operator": "is", "value": "zip"},
                ],
                "NSRuleActions": [
                    {
                        "NSRuleActionType": "NSRuleActionUnarchive",
                        "DestinationPath": "/Users/alice/Archives/Unpacked",
                    }
                ],
            },
        ]
    }
    with open(hazel_file, "wb") as f:
        plistlib.dump(hazel_payload, f)

    # 1. Dry-run JSON preview does NOT modify settings on disk
    code, stdout, stderr = run_cli(
        [
            "rules",
            "import",
            str(hazel_file),
            "--settings-file",
            str(settings_path),
            "--dry-run",
            "--json",
        ]
    )
    assert code == 0, stderr
    preview = json.loads(stdout)
    assert preview["status"] == "preview"
    assert preview["dry_run"] is True
    assert preview["import_disabled"] is True
    assert preview["keyword_rules"]["invoice"] == "Finance/Invoices"
    assert preview["keyword_rules"]["receipt"] == "Finance/Receipts"
    assert len(preview["conflicts"]) == 1
    assert preview["conflicts"][0]["identifier"] == "invoice"
    assert preview["conflicts"][0]["resolution"] == "keep_existing"
    assert any("converted destination path" in w.lower() for w in preview["warnings"])
    assert any("date last opened" in w.lower() for w in preview["warnings"])

    reloaded_after_dry = AppSettings(filepath=str(settings_path))
    assert reloaded_after_dry.KEYWORD_RULES == {"invoice": "Existing/Invoices"}
    assert reloaded_after_dry.DISABLED_KEYWORD_RULES == {}
    assert reloaded_after_dry.POLICIES == []

    # 2. Live merge with default disabled staging + per-rule --resolve override
    code_merge, stdout_merge, stderr_merge = run_cli(
        [
            "rules",
            "import",
            str(hazel_file),
            "--settings-file",
            str(settings_path),
            "--resolve",
            "invoice=overwrite",
            "--json",
        ]
    )
    assert code_merge == 0, stderr_merge
    merged = json.loads(stdout_merge)
    assert merged["status"] == "merged"
    assert merged["import_disabled"] is True

    reloaded_disabled = AppSettings(filepath=str(settings_path))
    # Overwritten existing active keyword stays in KEYWORD_RULES; brand-new 'receipt' staged in DISABLED_KEYWORD_RULES
    assert reloaded_disabled.KEYWORD_RULES == {"invoice": "Finance/Invoices"}
    assert reloaded_disabled.DISABLED_KEYWORD_RULES == {"receipt": "Finance/Receipts"}
    assert len(reloaded_disabled.POLICIES) == 1
    assert reloaded_disabled.POLICIES[0]["action"] == "unarchive"
    assert reloaded_disabled.POLICIES[0]["enabled"] is False

    # 3. Live merge with --enable into a clean settings file activates rules immediately
    active_settings_path = tmp_path / "active_settings.json"
    code_en, stdout_en, stderr_en = run_cli(
        [
            "rules",
            "import",
            str(hazel_file),
            "--settings-file",
            str(active_settings_path),
            "--enable",
        ]
    )
    assert code_en == 0, stderr_en
    assert "Rule Import Summary" in stdout_en
    reloaded_active = AppSettings(filepath=str(active_settings_path))
    assert reloaded_active.KEYWORD_RULES["receipt"] == "Finance/Receipts"
    assert reloaded_active.DISABLED_KEYWORD_RULES == {}
    assert reloaded_active.POLICIES[0].get("enabled", True) is True


@pytest.mark.xdist_group(name="rules_cli")
def test_rules_export_formats_dry_run_and_errors(tmp_path):
    """Verify `rules export` supports Sortify JSON, Hazel, and DropIt INI plus --dry-run and error handling."""
    settings_path = tmp_path / "export_settings.json"
    seed = AppSettings(filepath=str(settings_path))
    seed.KEYWORD_RULES = {"contract": "Legal/Contracts"}
    seed.POLICIES = [
        {
            "type": "unarchive",
            "expression": "*.zip",
            "target_path": "Archives/Unpacked",
            "action": "unarchive",
            "priority": 85,
        }
    ]
    seed._save()
    seed.flush()

    # 1. Dry-run export does not create output file
    dry_out = tmp_path / "dry_export.ini"
    code_dry, stdout_dry, stderr_dry = run_cli(
        [
            "rules",
            "export",
            str(dry_out),
            "--settings-file",
            str(settings_path),
            "--dry-run",
            "--json",
        ]
    )
    assert code_dry == 0, stderr_dry
    dry_data = json.loads(stdout_dry)
    assert dry_data["status"] == "preview"
    assert dry_data["format"] == "dropit_ini"
    assert not dry_out.exists()

    # 2. Export to DropIt INI, Hazel, and Sortify JSON
    for filename, expected_fmt in [
        ("exported.ini", "dropit_ini"),
        ("exported.hazelrules", "hazel"),
        ("exported.json", "sortify_json"),
    ]:
        out_path = tmp_path / filename
        code_exp, stdout_exp, stderr_exp = run_cli(
            [
                "rules",
                "export",
                str(out_path),
                "--settings-file",
                str(settings_path),
                "--json",
            ]
        )
        assert code_exp == 0, stderr_exp
        exp_data = json.loads(stdout_exp)
        assert exp_data["status"] == "exported"
        assert exp_data["format"] == expected_fmt
        assert out_path.exists()

    # 3. Error handling: missing subcommand, missing file, invalid --resolve, corrupt file
    code_missing_sub, _, _ = run_cli(["rules"])
    assert code_missing_sub == 2

    code_missing_file, stdout_nf, _ = run_cli(
        ["rules", "import", str(tmp_path / "missing.ini"), "--json"]
    )
    assert code_missing_file == 1
    assert json.loads(stdout_nf)["status"] == "error"

    bad_file = tmp_path / "corrupt.xml"
    bad_file.write_text("<broken_xml", encoding="utf-8")
    code_corrupt, stdout_corrupt, _ = run_cli(
        ["rules", "import", str(bad_file), "--json"]
    )
    assert code_corrupt == 1
    assert json.loads(stdout_corrupt)["status"] == "error"

    code_bad_res, _, _ = run_cli(
        ["rules", "import", str(tmp_path / "exported.ini"), "--resolve", "bad_syntax"]
    )
    assert code_bad_res == 2


@pytest.mark.xdist_group(name="rules_cli")
def test_rules_templates_list_and_apply_cli(tmp_path):
    """Verify `rules templates list --json` and `rules templates apply` preview, stage disabled, and support --enable."""
    settings_path = tmp_path / "templates_settings.json"
    downloads_dir = tmp_path / "Downloads"
    downloads_dir.mkdir()

    seed = AppSettings(filepath=str(settings_path))
    seed_scoped = seed.for_folder(str(downloads_dir))
    seed_scoped.KEYWORD_RULES = {"ebook": "Existing/Books"}
    seed._save()
    seed.flush()

    # 1. `rules templates list --json` returns all 10 packs with status and counts
    code_list, stdout_list, stderr_list = run_cli(
        [
            "rules",
            "templates",
            "list",
            "--folder",
            str(downloads_dir),
            "--settings-file",
            str(settings_path),
            "--json",
        ]
    )
    assert code_list == 0, stderr_list
    list_payload = json.loads(stdout_list)
    assert list_payload["status"] == "ok"
    assert len(list_payload["templates"]) == 10
    pack_ids = {p["id"] for p in list_payload["templates"]}
    assert {
        "media_downloads",
        "developer_workspace",
        "screenshots_captures",
        "installers_packages",
    }.issubset(pack_ids)

    # 2. `rules templates apply media_downloads --folder <Downloads> --dry-run --json`
    code_dry, stdout_dry, stderr_dry = run_cli(
        [
            "rules",
            "templates",
            "apply",
            "media_downloads",
            "--folder",
            str(downloads_dir),
            "--settings-file",
            str(settings_path),
            "--dry-run",
            "--json",
        ]
    )
    assert code_dry == 0, stderr_dry
    dry_payload = json.loads(stdout_dry)
    assert dry_payload["status"] == "preview"
    assert dry_payload["dry_run"] is True
    assert dry_payload["import_disabled"] is True
    assert dry_payload["selected_packs"] == ["media_downloads"]
    assert len(dry_payload["rules"]) > 0
    assert any(c["identifier"] == "ebook" for c in dry_payload["conflicts"])

    reloaded_dry = AppSettings(filepath=str(settings_path))
    reloaded_dry_scoped = reloaded_dry.for_folder(str(downloads_dir))
    assert reloaded_dry_scoped.KEYWORD_RULES == {"ebook": "Existing/Books"}
    assert reloaded_dry_scoped.DISABLED_KEYWORD_RULES == {}
    assert reloaded_dry_scoped.POLICIES == []

    # 3. Live apply defaults to --disabled into FOLDER_RULE_SCOPES[downloads_dir] while keeping existing custom rule
    code_apply, stdout_apply, stderr_apply = run_cli(
        [
            "rules",
            "templates",
            "apply",
            "media_downloads",
            "screenshots_captures",
            "--folder",
            str(downloads_dir),
            "--settings-file",
            str(settings_path),
            "--json",
        ]
    )
    assert code_apply == 0, stderr_apply
    apply_payload = json.loads(stdout_apply)
    assert apply_payload["status"] == "merged"
    assert apply_payload["import_disabled"] is True

    reloaded_staged = AppSettings(filepath=str(settings_path))
    staged_scope = reloaded_staged.for_folder(str(downloads_dir))
    assert staged_scope.KEYWORD_RULES == {"ebook": "Existing/Books"}
    assert "audiobook" in staged_scope.DISABLED_KEYWORD_RULES
    assert "screen_recording" in staged_scope.DISABLED_KEYWORD_RULES
    assert len(staged_scope.POLICIES) > 0
    assert all(p.get("enabled") is False for p in staged_scope.POLICIES)

    # 4. Live apply with --enable activates rules immediately
    dev_dir = tmp_path / "DevWorkspace"
    dev_dir.mkdir()
    code_en, stdout_en, stderr_en = run_cli(
        [
            "rules",
            "templates",
            "apply",
            "developer_workspace",
            "--folder",
            str(dev_dir),
            "--settings-file",
            str(settings_path),
            "--enable",
        ]
    )
    assert code_en == 0, stderr_en
    assert "Rule Import Summary (Starter Templates)" in stdout_en
    reloaded_en = AppSettings(filepath=str(settings_path))
    dev_scope = reloaded_en.for_folder(str(dev_dir))
    assert "changelog" in dev_scope.KEYWORD_RULES
    assert dev_scope.DISABLED_KEYWORD_RULES == {}
    assert any(p.get("enabled", True) is True for p in dev_scope.POLICIES)

    # 5. Unknown pack ID returns exit code 2
    code_unknown, stdout_unknown, _ = run_cli(
        [
            "rules",
            "templates",
            "apply",
            "unknown_pack_xyz",
            "--settings-file",
            str(settings_path),
            "--json",
        ]
    )
    assert code_unknown == 2
    assert json.loads(stdout_unknown)["status"] == "error"


@pytest.mark.xdist_group(name="rules_cli")
def test_rules_staging_subparser_flags_and_help_parity():
    """Verify `build_parser()` registers identical staging flags and subcommand-specific help text."""
    import argparse

    from smart_autosorter.main import build_parser

    def _subparser_choices(
        parent: argparse.ArgumentParser, dest: str
    ) -> dict[str, argparse.ArgumentParser]:
        action = next(
            a
            for a in parent._actions
            if isinstance(a, argparse._SubParsersAction) and a.dest == dest
        )
        return dict(action.choices)

    parser = build_parser()
    rules_parser = _subparser_choices(parser, "subcommand")["rules"]
    rules_choices = _subparser_choices(rules_parser, "rules_command")

    p_import = rules_choices["import"]
    p_templates = rules_choices["templates"]
    p_tpl_apply = _subparser_choices(p_templates, "templates_command")["apply"]

    staging_dests = {
        "dry_run",
        "conflict_strategy",
        "resolve",
        "force_disabled",
        "force_enabled",
    }
    imp_actions = {a.dest: a for a in p_import._actions if a.dest in staging_dests}
    tpl_actions = {a.dest: a for a in p_tpl_apply._actions if a.dest in staging_dests}
    assert set(imp_actions) == staging_dests
    assert set(tpl_actions) == staging_dests

    for dest in staging_dests:
        assert imp_actions[dest].option_strings == tpl_actions[dest].option_strings
        assert imp_actions[dest].default == tpl_actions[dest].default
        assert imp_actions[dest].choices == tpl_actions[dest].choices

    assert imp_actions["force_enabled"].option_strings == ["--enable", "--enabled"]
    assert imp_actions["conflict_strategy"].choices == [
        "keep_existing",
        "overwrite",
        "skip_conflicting",
    ]

    import_help = " ".join(p_import.format_help().split())
    tpl_help = " ".join(p_tpl_apply.format_help().split())
    assert (
        imp_actions["dry_run"].help
        == "Preview extracted rules, path conversions, warnings, and conflicts without saving"
    )
    assert imp_actions["dry_run"].help in import_help
    assert (
        imp_actions["force_disabled"].help
        == "Import new rules disabled for review (default)"
    )
    assert imp_actions["force_disabled"].help in import_help
    assert (
        imp_actions["force_enabled"].help
        == "Activate newly imported rules immediately instead of staging disabled"
    )
    assert imp_actions["force_enabled"].help in import_help
    assert (
        tpl_actions["dry_run"].help
        == "Preview extracted rules, notes, and conflicts without modifying settings"
    )
    assert tpl_actions["dry_run"].help in tpl_help
    assert (
        tpl_actions["force_disabled"].help
        == "Stage new template rules disabled for review (default)"
    )
    assert tpl_actions["force_disabled"].help in tpl_help
    assert (
        tpl_actions["force_enabled"].help
        == "Activate newly applied template rules immediately instead of staging disabled"
    )
    assert tpl_actions["force_enabled"].help in tpl_help

    code_imp_mutex, _, _ = run_cli(
        ["rules", "import", "rules.json", "--disabled", "--enable"]
    )
    code_tpl_mutex, _, _ = run_cli(
        ["rules", "templates", "apply", "media_downloads", "--disabled", "--enable"]
    )
    assert code_imp_mutex == 2
    assert code_tpl_mutex == 2


@pytest.mark.xdist_group(name="rules_cli")
def test_rules_staging_preserve_states_flags_and_case_insensitive_resolve(tmp_path):
    """Verify `--disabled`, `--enable`/`--enabled`, `preserve_states`, and case-insensitive `--resolve`."""
    backup_file = tmp_path / "backup.json"
    backup_file.write_text(
        json.dumps(
            {
                "format": "sortify",
                "version": 2,
                "KEYWORD_RULES": {"active_kw": "Docs/Active"},
                "DISABLED_KEYWORD_RULES": {"paused_kw": "Docs/Paused"},
                "POLICIES": [
                    {
                        "type": "keyword",
                        "expression": "paused_pol",
                        "target_path": "Docs/PausedPol",
                        "priority": 75,
                        "enabled": False,
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    # 1. Default import of Sortify JSON preserves native active/disabled states
    s_preserve = tmp_path / "preserve.json"
    code_p, out_p, err_p = run_cli(
        [
            "rules",
            "import",
            str(backup_file),
            "--settings-file",
            str(s_preserve),
            "--json",
        ]
    )
    assert code_p == 0, err_p
    data_p = json.loads(out_p)
    assert data_p["preserve_states"] is True
    assert data_p["import_disabled"] is False
    cfg_p = AppSettings(filepath=str(s_preserve))
    assert cfg_p.KEYWORD_RULES == {"active_kw": "Docs/Active"}
    assert cfg_p.DISABLED_KEYWORD_RULES == {"paused_kw": "Docs/Paused"}
    assert cfg_p.POLICIES[0]["enabled"] is False

    # 2. Explicit --disabled overrides preserve_states and stages everything disabled
    s_dis = tmp_path / "forced_dis.json"
    code_d, out_d, err_d = run_cli(
        [
            "rules",
            "import",
            str(backup_file),
            "--settings-file",
            str(s_dis),
            "--disabled",
            "--json",
        ]
    )
    assert code_d == 0, err_d
    assert json.loads(out_d)["import_disabled"] is True
    cfg_d = AppSettings(filepath=str(s_dis))
    assert cfg_d.KEYWORD_RULES == {}
    assert cfg_d.DISABLED_KEYWORD_RULES == {
        "active_kw": "Docs/Active",
        "paused_kw": "Docs/Paused",
    }

    # 3. Explicit --enabled alias activates even disabled backup entries
    s_en = tmp_path / "forced_en.json"
    code_e, out_e, err_e = run_cli(
        [
            "rules",
            "import",
            str(backup_file),
            "--settings-file",
            str(s_en),
            "--enabled",
            "--json",
        ]
    )
    assert code_e == 0, err_e
    assert json.loads(out_e)["import_disabled"] is False
    cfg_e = AppSettings(filepath=str(s_en))
    assert cfg_e.KEYWORD_RULES == {
        "active_kw": "Docs/Active",
        "paused_kw": "Docs/Paused",
    }
    assert cfg_e.DISABLED_KEYWORD_RULES == {}
    assert cfg_e.POLICIES[0]["enabled"] is True

    # 4. Case-insensitive --resolve works across both `rules import` and `rules templates apply`
    s_ci = tmp_path / "case_resolve.json"
    seed_ci = AppSettings(filepath=str(s_ci))
    seed_ci.KEYWORD_RULES = {
        "Active_KW": "Old/Active",
        "Ebook": "Old/Books",
    }
    seed_ci._save()
    seed_ci.flush()

    code_ci_imp, out_ci_imp, err_ci_imp = run_cli(
        [
            "rules",
            "import",
            str(backup_file),
            "--settings-file",
            str(s_ci),
            "--resolve",
            "active_kw=overwrite",
            "--json",
        ]
    )
    assert code_ci_imp == 0, err_ci_imp
    imp_conflicts = json.loads(out_ci_imp)["conflicts"]
    assert any(
        c["identifier"] == "Active_KW" and c["resolution"] == "overwrite"
        for c in imp_conflicts
    )

    code_ci_tpl, out_ci_tpl, err_ci_tpl = run_cli(
        [
            "rules",
            "templates",
            "apply",
            "media_downloads",
            "--settings-file",
            str(s_ci),
            "--disabled",
            "--resolve",
            "ebook=overwrite",
            "--json",
        ]
    )
    assert code_ci_tpl == 0, err_ci_tpl
    tpl_conflicts = json.loads(out_ci_tpl)["conflicts"]
    assert any(
        c["identifier"] == "Ebook" and c["resolution"] == "overwrite"
        for c in tpl_conflicts
    )
    reloaded_ci = AppSettings(filepath=str(s_ci))
    assert reloaded_ci.KEYWORD_RULES["Active_KW"] == "Docs/Active"
    assert reloaded_ci.KEYWORD_RULES["Ebook"] != "Old/Books"


@pytest.mark.xdist_group(name="rules_cli")
def test_rules_staging_schemas_extension_order_scope_fallback_and_errors(
    tmp_path, monkeypatch
):
    """Verify JSON schemas, Extension Categories ordering, folder fallback parity, and merge error prefixes."""
    pkg_file = tmp_path / "ext_pkg.json"
    pkg_file.write_text(
        json.dumps(
            {
                "format": "sortify",
                "version": 2,
                "KEYWORD_RULES": {"ebook": "Imported/Books"},
                "EXTENSION_CATEGORIES": {"CustomBins": [".bin"]},
            }
        ),
        encoding="utf-8",
    )

    # 1. JSON schema parity (dry-run vs live merge) for `rules import` and `rules templates apply`
    s_schema = tmp_path / "schema_settings.json"
    _, out_imp_dry, _ = run_cli(
        [
            "rules",
            "import",
            str(pkg_file),
            "--settings-file",
            str(s_schema),
            "--dry-run",
            "--json",
        ]
    )
    _, out_imp_live, _ = run_cli(
        ["rules", "import", str(pkg_file), "--settings-file", str(s_schema), "--json"]
    )
    imp_dry = json.loads(out_imp_dry)
    imp_live = json.loads(out_imp_live)
    expected_imp_keys = [
        "status",
        "dry_run",
        "scope",
        "import_disabled",
        "preserve_states",
        "source_format",
        "keyword_rules",
        "disabled_keyword_rules",
        "learned_rules",
        "disabled_learned_rules",
        "extension_categories",
        "policies",
        "folder_rule_scopes",
        "conflicts",
        "warnings",
        "unsupported",
        "summary",
    ]
    assert list(imp_dry.keys()) == expected_imp_keys
    assert list(imp_live.keys()) == expected_imp_keys
    assert list(imp_dry["summary"].keys()) == [
        "extracted_keywords",
        "extracted_disabled_keywords",
        "extracted_learned_rules",
        "extracted_disabled_learned_rules",
        "extracted_extension_categories",
        "extracted_policies",
        "extracted_folder_scopes",
        "conflicts",
        "warnings",
        "unsupported",
    ]
    assert list(imp_live["summary"].keys()) == [
        *imp_dry["summary"].keys(),
        "active_keyword_count",
        "disabled_keyword_count",
        "learned_rule_count",
        "disabled_learned_count",
        "extension_category_count",
        "policy_count",
        "folder_scope_count",
    ]

    s_tpl_schema = tmp_path / "tpl_schema_settings.json"
    _, out_tpl_dry, _ = run_cli(
        [
            "rules",
            "templates",
            "apply",
            "installers_packages",
            "--settings-file",
            str(s_tpl_schema),
            "--dry-run",
            "--json",
        ]
    )
    _, out_tpl_live, _ = run_cli(
        [
            "rules",
            "templates",
            "apply",
            "installers_packages",
            "--settings-file",
            str(s_tpl_schema),
            "--json",
        ]
    )
    tpl_dry = json.loads(out_tpl_dry)
    tpl_live = json.loads(out_tpl_live)
    expected_tpl_keys = [
        "status",
        "dry_run",
        "scope",
        "import_disabled",
        "conflict_strategy",
        "selected_packs",
        "source_format",
        "keyword_rules",
        "extension_categories",
        "policies",
        "rules",
        "conflicts",
        "warnings",
        "summary",
    ]
    assert list(tpl_dry.keys()) == expected_tpl_keys
    assert list(tpl_live.keys()) == expected_tpl_keys
    assert list(tpl_dry["summary"].keys()) == [
        "selected_packs",
        "extracted_keywords",
        "extracted_extension_categories",
        "extracted_policies",
        "conflicts",
        "warnings",
    ]
    assert list(tpl_live["summary"].keys()) == [
        *tpl_dry["summary"].keys(),
        "active_keyword_count",
        "disabled_keyword_count",
        "extension_category_count",
        "policy_count",
    ]

    # 2. Human output renders `Extension Categories:` after summary footer on templates apply only
    code_h_tpl, out_h_tpl, _ = run_cli(
        [
            "rules",
            "templates",
            "apply",
            "installers_packages",
            "--settings-file",
            str(s_tpl_schema),
            "--dry-run",
        ]
    )
    assert code_h_tpl == 0
    footer_idx = out_h_tpl.index("Dry-run complete: no settings were modified.")
    ext_idx = out_h_tpl.index("Extension Categories:")
    assert ext_idx > footer_idx

    code_h_imp, out_h_imp, _ = run_cli(
        [
            "rules",
            "import",
            str(pkg_file),
            "--settings-file",
            str(s_schema),
            "--dry-run",
        ]
    )
    assert code_h_imp == 0
    assert "Dry-run complete: no settings were modified." in out_h_imp
    assert "Extension Categories:" not in out_h_imp

    # 3. Folder-scope fallback difference: templates apply uses fallback_to_global=True, import uses False
    s_scope = tmp_path / "scope_fallback.json"
    scoped_folder = tmp_path / "ScopedTarget"
    scoped_folder.mkdir()
    seed_global = AppSettings(filepath=str(s_scope))
    seed_global.KEYWORD_RULES = {"ebook": "Global/Books"}
    seed_global._save()
    seed_global.flush()

    _, out_tpl_scoped, _ = run_cli(
        [
            "rules",
            "templates",
            "apply",
            "media_downloads",
            "--folder",
            str(scoped_folder),
            "--settings-file",
            str(s_scope),
            "--dry-run",
            "--json",
        ]
    )
    _, out_imp_scoped, _ = run_cli(
        [
            "rules",
            "import",
            str(pkg_file),
            "--folder",
            str(scoped_folder),
            "--settings-file",
            str(s_scope),
            "--dry-run",
            "--json",
        ]
    )
    assert any(
        c["identifier"] == "ebook" for c in json.loads(out_tpl_scoped)["conflicts"]
    )
    assert json.loads(out_imp_scoped)["conflicts"] == []

    # 4. Distinct merge error prefixes and exit code 1
    def _boom_flush(_self: AppSettings) -> None:
        raise OSError("simulated disk write error")

    monkeypatch.setattr(AppSettings, "flush", _boom_flush)
    code_err_tpl, out_err_tpl, _ = run_cli(
        [
            "rules",
            "templates",
            "apply",
            "media_downloads",
            "--settings-file",
            str(s_scope),
            "--json",
        ]
    )
    code_err_imp, out_err_imp, _ = run_cli(
        [
            "rules",
            "import",
            str(pkg_file),
            "--settings-file",
            str(s_scope),
            "--json",
        ]
    )
    assert code_err_tpl == 1
    assert (
        "Error applying starter templates: simulated disk write error"
        in json.loads(out_err_tpl)["message"]
    )
    assert code_err_imp == 1
    assert (
        "Error saving imported rules: simulated disk write error"
        in json.loads(out_err_imp)["message"]
    )


@pytest.mark.xdist_group(name="rules_cli")
def test_rules_export_cli_reports_exact_written_and_skipped_counts(tmp_path):
    """Verify `rules export` CLI dry-run and live output report exact written counts and skipped_rules."""
    settings_path = tmp_path / "cli_fail_closed.json"
    seed = AppSettings(filepath=str(settings_path))
    seed.KEYWORD_RULES = {}
    seed.LEARNED_RULES = {}
    seed.EXTENSION_CATEGORIES = {}
    seed.POLICIES = [
        {
            "type": "duplicate",
            "action": "trash",
            "expression": "*",
            "target_path": "",
            "priority": 80,
        },
        {
            "type": "age",
            "expression": "older than 30d",
            "target_path": "Archive/Old",
            "priority": 75,
        },
        {
            "type": "pattern",
            "expression": "*.tmp",
            "target_path": "Temp",
            "enabled": False,
            "priority": 75,
        },
    ]
    seed._save()
    seed.flush()

    dry_ini = tmp_path / "preview_dropit.ini"
    code_dry, out_dry, err_dry = run_cli(
        [
            "rules",
            "export",
            str(dry_ini),
            "--settings-file",
            str(settings_path),
            "--dry-run",
            "--json",
        ]
    )
    assert code_dry == 0, err_dry
    dry_payload = json.loads(out_dry)
    assert dry_payload["format"] == "dropit_ini"
    assert dry_payload["written_count"] == 0
    assert dry_payload["policy_count"] == 0
    assert dry_payload["skipped_count"] == 3
    assert len(dry_payload["skipped_rules"]) == 3
    assert not dry_ini.exists()

    live_ini = tmp_path / "live_dropit.ini"
    code_live, out_live, err_live = run_cli(
        [
            "rules",
            "export",
            str(live_ini),
            "--settings-file",
            str(settings_path),
            "--json",
        ]
    )
    assert code_live == 0, err_live
    live_payload = json.loads(out_live)
    assert live_payload["status"] == "exported"
    assert live_payload["written_count"] == 0
    assert live_payload["skipped_count"] == 3
    assert live_ini.exists()
    ini_text = live_ini.read_text(encoding="utf-8")
    assert "[DropIt]" in ini_text
    assert "[Association_" not in ini_text

    # Human-readable output also surfaces skipped rules
    code_txt, out_txt, err_txt = run_cli(
        [
            "rules",
            "export",
            str(tmp_path / "human_dropit.ini"),
            "--settings-file",
            str(settings_path),
            "--dry-run",
        ]
    )
    assert code_txt == 0, err_txt
    assert "Would export 0 rule(s)" in out_txt
    assert "Skipped 3 incompatible rule(s)" in out_txt
    assert "DropIt INI has no byte-duplicate check" in out_txt


@pytest.mark.xdist_group(name="rules_cli")
def test_rules_import_cli_honors_learned_and_extension_resolutions(tmp_path):
    """Verify `rules import --resolve` honors per-rule overrides for learned and extension conflicts."""
    settings_path = tmp_path / "cli_learned_ext_settings.json"
    seed = AppSettings(filepath=str(settings_path))
    seed.LEARNED_RULES = {
        "Invoice": "Existing/Invoices",
        "Receipt": "Existing/Receipts",
    }
    seed.EXTENSION_CATEGORIES = {
        "Documents": [".pdf"],
        "Spreadsheets": [".csv"],
    }
    seed._save()
    seed.flush()

    backup_file = tmp_path / "learned_ext_backup.json"
    backup_file.write_text(
        json.dumps(
            {
                "format": "sortify",
                "version": 2,
                "LEARNED_RULES": {
                    "invoice": "Imported/Invoices",
                    "receipt": "Imported/Receipts",
                },
                "EXTENSION_CATEGORIES": {
                    "Archive": [".pdf", ".epub"],
                    "Data": [".csv"],
                },
            }
        ),
        encoding="utf-8",
    )

    code, stdout, stderr = run_cli(
        [
            "rules",
            "import",
            str(backup_file),
            "--settings-file",
            str(settings_path),
            "--conflict-strategy",
            "keep_existing",
            "--resolve",
            "invoice=overwrite",
            "--resolve",
            ".pdf=overwrite",
            "--json",
        ]
    )
    assert code == 0, stderr
    payload = json.loads(stdout)
    assert payload["status"] == "merged"

    reloaded = AppSettings(filepath=str(settings_path))
    assert reloaded.LEARNED_RULES == {
        "Invoice": "Imported/Invoices",
        "Receipt": "Existing/Receipts",
    }
    assert reloaded.EXTENSION_CATEGORIES == {
        "Spreadsheets": [".csv"],
        "Archive": [".pdf", ".epub"],
    }


@pytest.mark.xdist_group(name="rules_cli")
def test_rules_add_policy_halting_default_and_flags(tmp_path):
    """Verify `rules add --kind policy` defaults halting=False, supports --halting/--no-halting, and documents non-match behavior."""
    settings_path = tmp_path / "policy_halting_settings.json"

    # 1. Default policy creation saves halting=False
    code_def, out_def, err_def = run_cli(
        [
            "rules",
            "add",
            "invoice",
            "Finance/Invoices",
            "--kind",
            "policy",
            "--settings-file",
            str(settings_path),
            "--json",
        ]
    )
    assert code_def == 0, err_def
    assert json.loads(out_def)["status"] == "added"

    reloaded = AppSettings(filepath=str(settings_path))
    assert len(reloaded.POLICIES) == 1
    assert reloaded.POLICIES[0]["expression"] == "invoice"
    assert reloaded.POLICIES[0]["halting"] is False

    # 2. Explicit --halting saves halting=True
    code_halt, out_halt, err_halt = run_cli(
        [
            "rules",
            "add",
            "confidential",
            "Legal/Confidential",
            "--kind",
            "policy",
            "--halting",
            "--settings-file",
            str(settings_path),
            "--json",
        ]
    )
    assert code_halt == 0, err_halt
    assert json.loads(out_halt)["status"] == "added"

    reloaded = AppSettings(filepath=str(settings_path))
    by_expr = {p["expression"]: p for p in reloaded.POLICIES}
    assert by_expr["confidential"]["halting"] is True

    # 3. Backward-compatible --no-halting succeeds and saves halting=False
    code_no_halt, out_no_halt, err_no_halt = run_cli(
        [
            "rules",
            "add",
            "receipt",
            "Finance/Receipts",
            "--kind",
            "policy",
            "--no-halting",
            "--settings-file",
            str(settings_path),
            "--json",
        ]
    )
    assert code_no_halt == 0, err_no_halt
    assert json.loads(out_no_halt)["status"] == "added"

    reloaded = AppSettings(filepath=str(settings_path))
    by_expr = {p["expression"]: p for p in reloaded.POLICIES}
    assert by_expr["receipt"]["halting"] is False

    # 4. Passing both --halting and --no-halting is rejected as mutually exclusive
    code_conflict, _, err_conflict = run_cli(
        [
            "rules",
            "add",
            "conflict",
            "Finance/Other",
            "--kind",
            "policy",
            "--halting",
            "--no-halting",
            "--settings-file",
            str(settings_path),
        ]
    )
    assert code_conflict == 2
    assert "not allowed with argument" in err_conflict

    # 5. Help text accurately describes stopping on non-match
    code_help, out_help, err_help = run_cli(["rules", "add", "--help"])
    assert code_help == 0, err_help
    normalized_help = " ".join(out_help.split())
    assert "--halting" in normalized_help
    assert "--no-halting" in normalized_help
    assert "does not match" in normalized_help
    assert "after match" not in normalized_help


@pytest.mark.xdist_group(name="rules_cli")
def test_rule_edit_modal_halting_copy_and_default():
    """Verify RuleEditModal #chk-policy-halting defaults to False and describes stopping on non-match."""
    import asyncio

    from textual.app import App
    from textual.widgets import Checkbox

    from smart_autosorter.ui.modals.rules import RuleEditModal

    class _Harness(App[None]):
        pass

    async def _check() -> None:
        app = _Harness()
        async with app.run_test(size=(100, 36)) as pilot:
            modal = RuleEditModal(rule_kind="policy")
            app.push_screen(modal)
            await pilot.pause()

            chk = modal.query_one("#chk-policy-halting", Checkbox)
            assert modal.initial_halting is False
            assert chk.value is False
            label_text = str(chk.label).lower()
            tooltip_text = str(chk.tooltip or "").lower()
            assert "non-match" in label_text
            assert "on match" not in label_text
            assert "does not match" in tooltip_text
            assert "when this rule matches" not in tooltip_text

    asyncio.run(_check())


@pytest.mark.xdist_group(name="rules_cli")
def test_rules_cli_import_organize_yaml_dry_run_and_apply(tmp_path):
    """Verify CLI rules import supports organize .yaml/.yml files with --dry-run, warnings, and disabled staging."""
    settings_path = tmp_path / "organize_cli_settings.json"
    organize_file = tmp_path / "config.yaml"
    organize_file.write_text(
        """
rules:
  - name: "Invoice mover"
    filters:
      - name: invoice
    actions:
      - move: Finance/Invoices
  - name: "Shell warning"
    filters:
      - extension: log
    actions:
      - shell: "rm -rf /tmp/test"
""",
        encoding="utf-8",
    )

    code_help, out_help, err_help = run_cli(["rules", "import", "--help"])
    assert code_help == 0, err_help
    assert ".yaml" in out_help and ".yml" in out_help

    code_dry, out_dry, err_dry = run_cli(
        [
            "rules",
            "import",
            str(organize_file),
            "--settings-file",
            str(settings_path),
            "--dry-run",
            "--json",
        ]
    )
    assert code_dry == 0, err_dry
    dry_payload = json.loads(out_dry)
    assert dry_payload["status"] == "preview"
    assert dry_payload["dry_run"] is True
    assert dry_payload["source_format"] == "Organize YAML"
    assert dry_payload["keyword_rules"].get("invoice") == "Finance/Invoices"
    assert any("shell" in w.lower() for w in dry_payload["warnings"])
    reloaded_after_dry = AppSettings(filepath=str(settings_path))
    assert "invoice" not in reloaded_after_dry.KEYWORD_RULES
    assert "invoice" not in reloaded_after_dry.DISABLED_KEYWORD_RULES

    code_live, out_live, err_live = run_cli(
        [
            "rules",
            "import",
            str(organize_file),
            "--settings-file",
            str(settings_path),
            "--json",
        ]
    )
    assert code_live == 0, err_live
    live_payload = json.loads(out_live)
    assert live_payload["import_disabled"] is True
    saved = AppSettings(filepath=str(settings_path))
    assert saved.DISABLED_KEYWORD_RULES.get("invoice") == "Finance/Invoices"
    assert "invoice" not in saved.KEYWORD_RULES


@pytest.mark.xdist_group(name="rules_cli")
def test_rules_add_policy_supported_and_rejected_actions(tmp_path: Path) -> None:
    """Verify all PolicyEngine.SUPPORTED_ACTIONS succeed, unsupported actions fail with exit 2, and help text matches."""
    from smart_autosorter.core.policy_engine import PolicyEngine

    settings_path = tmp_path / "policy_actions.json"

    for action in sorted(PolicyEngine.SUPPORTED_ACTIONS):
        args = [
            "rules",
            "add",
            f"expr_{action}",
            "Lifecycle/Target",
            "--kind",
            "policy",
            "--action",
            action,
            "--settings-file",
            str(settings_path),
            "--json",
        ]
        code, stdout, stderr = run_cli(args)
        assert code == 0, f"action={action!r} failed: {stderr or stdout}"
        payload = json.loads(stdout)
        assert payload["status"] == "added"
        assert payload["rule"]["action"] == action

    reloaded = AppSettings(filepath=str(settings_path))
    saved_actions = {p["action"] for p in reloaded.POLICIES}
    assert saved_actions == PolicyEngine.SUPPORTED_ACTIONS

    for rejected in ("move", "copy", "rename", "duplicate"):
        code_rej, _, err_rej = run_cli(
            [
                "rules",
                "add",
                "invoice",
                "Finance/Invoices",
                "--kind",
                "policy",
                "--action",
                rejected,
                "--settings-file",
                str(settings_path),
            ]
        )
        assert code_rej == 2, (
            f"Expected exit code 2 for unsupported action {rejected!r}"
        )
        assert "invalid choice" in err_rej.lower()

    # Help text lists only supported lifecycle actions and explains omitting --action
    code_help, out_help, err_help = run_cli(["rules", "add", "--help"])
    assert code_help == 0, err_help
    normalized_help = " ".join(out_help.split())
    for action in sorted(PolicyEngine.SUPPORTED_ACTIONS):
        assert action in normalized_help
    assert "omit to route files to the destination folder" in normalized_help.lower()
    assert "e.g. move, copy" not in normalized_help


@pytest.mark.xdist_group(name="rules_cli")
def test_rules_add_policy_empty_target_alignment(tmp_path: Path) -> None:
    """Verify only trash action and duplicate policy type allow an empty target path."""
    settings_path = tmp_path / "empty_target.json"

    # 1. trash action without target succeeds
    code_trash, out_trash, err_trash = run_cli(
        [
            "rules",
            "add",
            "*.tmp",
            "--kind",
            "policy",
            "--action",
            "trash",
            "--settings-file",
            str(settings_path),
            "--json",
        ]
    )
    assert code_trash == 0, err_trash
    assert json.loads(out_trash)["status"] == "added"

    # 2. duplicate policy type without target succeeds
    code_dup, out_dup, err_dup = run_cli(
        [
            "rules",
            "add",
            "*",
            "--kind",
            "policy",
            "--type",
            "duplicate",
            "--settings-file",
            str(settings_path),
            "--json",
        ]
    )
    assert code_dup == 0, err_dup
    assert json.loads(out_dup)["status"] == "added"

    # 3. unarchive and redact without target fail cleanly with exit code 2
    for action in ("unarchive", "redact"):
        code_fail, out_fail, _ = run_cli(
            [
                "rules",
                "add",
                f"no_target_{action}",
                "--kind",
                "policy",
                "--action",
                action,
                "--settings-file",
                str(settings_path),
                "--json",
            ]
        )
        assert code_fail == 2
        payload = json.loads(out_fail)
        assert payload["status"] == "error"
        assert "destination target folder" in payload["message"].lower()


@pytest.mark.xdist_group(name="rules_cli")
def test_rules_add_policy_regex_persists_matches_and_rejects_unsafe(
    tmp_path: Path,
) -> None:
    """Verify --type regex persists regex=True, matches via PolicyEngine, and rejects unsafe/malformed regexes cleanly."""
    from smart_autosorter.core.policy_engine import PolicyEngine

    settings_path = tmp_path / "regex_policy.json"

    # 1. Valid regex rule persists type='pattern' and regex=True
    code, stdout, stderr = run_cli(
        [
            "rules",
            "add",
            "--kind",
            "policy",
            "--type",
            "regex",
            r"^inv_\d+\.pdf$",
            "Finance/Invoices",
            "--settings-file",
            str(settings_path),
            "--json",
        ]
    )
    assert code == 0, stderr
    payload = json.loads(stdout)
    assert payload["status"] == "added"
    assert payload["rule"]["policy_type"] == "pattern"
    assert payload["rule"]["regex"] is True

    reloaded = AppSettings(filepath=str(settings_path))
    assert len(reloaded.POLICIES) == 1
    pol = reloaded.POLICIES[0]
    assert pol["type"] == "pattern"
    assert pol["regex"] is True
    assert pol["expression"] == r"^inv_\d+\.pdf$"

    assert PolicyEngine.match_policy(pol, "inv_123.pdf", "", None) is True
    assert PolicyEngine.match_policy(pol, "inv_abc.pdf", "", None) is False

    snapshot_before = settings_path.read_text(encoding="utf-8")

    # 2. Unsafe ReDoS regex fails cleanly via emit_cli_error without mutating settings.json
    code_redos, out_redos, _ = run_cli(
        [
            "rules",
            "add",
            "--kind",
            "policy",
            "--type",
            "regex",
            "(a+)+$",
            "Finance/Invoices",
            "--settings-file",
            str(settings_path),
            "--json",
        ]
    )
    assert code_redos != 0
    redos_payload = json.loads(out_redos)
    assert redos_payload["status"] == "error"
    assert "nested quantifiers" in redos_payload["message"].lower()
    assert settings_path.read_text(encoding="utf-8") == snapshot_before

    # 3. Malformed regex fails cleanly in plain text mode without mutating settings.json
    code_bad, out_bad, err_bad = run_cli(
        [
            "rules",
            "add",
            "--kind",
            "policy",
            "--type",
            "regex",
            "[unclosed",
            "Finance/Invoices",
            "--settings-file",
            str(settings_path),
        ]
    )
    assert code_bad != 0
    assert out_bad.strip() == ""
    assert "error:" in err_bad.lower()
    assert settings_path.read_text(encoding="utf-8") == snapshot_before


@pytest.mark.xdist_group(name="rules_cli")
def test_rules_add_policy_extension_normalizes_matches_and_rejects_invalid(
    tmp_path: Path,
) -> None:
    """Verify --type extension normalizes leading dot, matches via PolicyEngine, and rejects empty/separator tokens."""
    from smart_autosorter.core.policy_engine import PolicyEngine

    settings_path = tmp_path / "ext_policy.json"

    # 1. Bare extension 'pdf' normalizes to '.pdf'
    code, stdout, stderr = run_cli(
        [
            "rules",
            "add",
            "--kind",
            "policy",
            "--type",
            "extension",
            "pdf",
            "Finance/PDFs",
            "--settings-file",
            str(settings_path),
            "--json",
        ]
    )
    assert code == 0, stderr
    payload = json.loads(stdout)
    assert payload["status"] == "added"
    assert payload["rule"]["policy_type"] == "pattern"
    assert payload["rule"]["pattern"] == ".pdf"

    reloaded = AppSettings(filepath=str(settings_path))
    assert len(reloaded.POLICIES) == 1
    pol = reloaded.POLICIES[0]
    assert pol["type"] == "pattern"
    assert pol["expression"] == ".pdf"

    assert PolicyEngine.match_policy(pol, "report.pdf", "", None) is True
    assert PolicyEngine.match_policy(pol, "pdf_notes.txt", "", None) is False

    snapshot_before = settings_path.read_text(encoding="utf-8")

    # 2. Reject empty/dot-only tokens and path separators without mutating settings.json
    for bad_ext in (".", "..", "sub/pdf", r"sub\pdf"):
        code_bad, out_bad, _ = run_cli(
            [
                "rules",
                "add",
                "--kind",
                "policy",
                "--type",
                "extension",
                bad_ext,
                "Finance/PDFs",
                "--settings-file",
                str(settings_path),
                "--json",
            ]
        )
        assert code_bad == 2, f"Expected exit code 2 for invalid extension {bad_ext!r}"
        err_payload = json.loads(out_bad)
        assert err_payload["status"] == "error"
        assert settings_path.read_text(encoding="utf-8") == snapshot_before


@pytest.mark.xdist_group(name="rules_cli")
def test_rules_add_policy_validation_error_formatting(tmp_path: Path) -> None:
    """Verify Settings.validate_policies ValidationError renders concisely in plain text and --json modes."""
    settings_path = tmp_path / "validation_err.json"

    # 1. Plain text mode: concise stderr message without raw Pydantic traceback noise
    code_txt, out_txt, err_txt = run_cli(
        [
            "rules",
            "add",
            "--kind",
            "policy",
            "invoice",
            "../outside",
            "--settings-file",
            str(settings_path),
        ]
    )
    assert code_txt == 1
    assert out_txt.strip() == ""
    assert err_txt.startswith("Error: ")
    assert "validation error for settings" not in err_txt.lower()
    assert "errors.pydantic.dev" not in err_txt.lower()
    assert "input_value=" not in err_txt

    # 2. JSON mode: concise structured error payload without raw Pydantic traceback noise
    code_json, out_json, err_json = run_cli(
        [
            "rules",
            "add",
            "--kind",
            "policy",
            "--type",
            "size",
            "not-a-valid-size",
            "Large/Files",
            "--settings-file",
            str(settings_path),
            "--json",
        ]
    )
    assert code_json == 1
    assert err_json.strip() == ""
    data = json.loads(out_json)
    assert data["status"] == "error"
    assert data["message"]
    assert "validation error for settings" not in data["message"].lower()
    assert "errors.pydantic.dev" not in data["message"].lower()
    assert "input_value=" not in data["message"]
    assert AppSettings(filepath=str(settings_path)).POLICIES == []


@pytest.mark.xdist_group(name="rules_cli")
def test_rules_add_compound_text_and_metadata_conditions(tmp_path):
    """Verify `rules add --kind policy --match-mode ... --condition ...` creates and validates compound text+metadata policies."""
    import os
    from datetime import datetime

    from smart_autosorter.core.policy_engine import PolicyEngine

    settings_path = tmp_path / "compound_cli_settings.json"
    AppSettings(filepath=str(settings_path)).flush()

    # 1. Add compound policy with text, metadata (including ISO datetime with colons), and negated clause
    code, stdout, stderr = run_cli(
        [
            "rules",
            "add",
            "--kind",
            "policy",
            "--match-mode",
            "all",
            "--condition",
            "extension:equals:pdf",
            "--condition",
            "size:metadata:> 2KB",
            "--condition",
            "modified_date:metadata:>= 2025-01-01T00:00:00",
            "--condition",
            "!name:contains:draft",
            "--target",
            "Archive/LargeInvoices",
            "--priority",
            "85",
            "--settings-file",
            str(settings_path),
            "--json",
        ]
    )
    assert code == 0, stderr
    payload = json.loads(stdout)
    assert payload["status"] == "added"
    rule_out = payload["rule"]
    assert rule_out["kind"] == "policy"
    assert rule_out["match_mode"] == "all"
    assert len(rule_out["conditions"]) == 4
    assert rule_out["conditions"][1] == {
        "field": "size",
        "operator": "metadata",
        "value": "> 2KB",
    }
    assert rule_out["conditions"][2] == {
        "field": "modified_date",
        "operator": "metadata",
        "value": ">= 2025-01-01T00:00:00",
    }
    assert rule_out["conditions"][3] == {
        "field": "name",
        "operator": "contains",
        "value": "draft",
        "negate": True,
    }
    assert "size '> 2KB'" in rule_out["pattern"]

    reloaded = AppSettings(filepath=str(settings_path))
    assert len(reloaded.POLICIES) == 1
    saved_pol = reloaded.POLICIES[0]
    assert saved_pol["match_mode"] == "all"
    assert saved_pol["target_path"] == "Archive/LargeInvoices"

    # Evaluate persisted policy against real files
    big_pdf = tmp_path / "invoice_final.pdf"
    big_pdf.write_bytes(b"x" * 4096)
    ts_2025 = datetime(2025, 6, 1, 10, 0, 0).timestamp()
    os.utime(big_pdf, (ts_2025, ts_2025))
    draft_pdf = tmp_path / "invoice_draft.pdf"
    draft_pdf.write_bytes(b"x" * 4096)
    os.utime(draft_pdf, (ts_2025, ts_2025))

    assert (
        PolicyEngine.match_policy(
            saved_pol, "invoice_final.pdf", "", None, abs_file_path=str(big_pdf)
        )
        is True
    )
    assert (
        PolicyEngine.match_policy(
            saved_pol, "invoice_draft.pdf", "", None, abs_file_path=str(draft_pdf)
        )
        is False
    )

    # 2. Validation errors: --condition on non-policy kind, --match-mode without --condition, bad metadata expr
    code_bad_kind, out_bad_kind, _ = run_cli(
        [
            "rules",
            "add",
            "--kind",
            "keyword",
            "--condition",
            "size:metadata:> 5MB",
            "--target",
            "Archive",
            "--settings-file",
            str(settings_path),
            "--json",
        ]
    )
    assert code_bad_kind == 2
    assert "only supported with --kind=policy" in json.loads(out_bad_kind)["message"]

    code_no_cond, out_no_cond, _ = run_cli(
        [
            "rules",
            "add",
            "--kind",
            "policy",
            "--match-mode",
            "any",
            "invoice",
            "Archive",
            "--settings-file",
            str(settings_path),
            "--json",
        ]
    )
    assert code_no_cond == 2
    assert "requires at least one --condition" in json.loads(out_no_cond)["message"]

    code_bad_meta, out_bad_meta, _ = run_cli(
        [
            "rules",
            "add",
            "--kind",
            "policy",
            "--condition",
            "size:metadata:not-a-size",
            "--target",
            "Archive",
            "--settings-file",
            str(settings_path),
            "--json",
        ]
    )
    assert code_bad_meta == 2
    assert "Invalid size literal" in json.loads(out_bad_meta)["message"]
