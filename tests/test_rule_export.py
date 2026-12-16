"""Unit tests for rule export functionality and bidirectional format compatibility."""

import json
import plistlib
from unittest.mock import patch

import pytest

from smart_autosorter.config import AppSettings
from smart_autosorter.core.rule_importers import (
    DropItRuleImporter,
    HazelRuleImporter,
    SortifyRuleImporter,
    get_rule_importer,
)
from smart_autosorter.core.rule_templates import export_active_rules


@pytest.fixture
def populated_settings(tmp_path):
    """Provide an AppSettings instance populated with keyword rules and policies."""
    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    settings.KEYWORD_RULES = {
        "invoice": "Financial/Invoices",
        "receipt": "Financial/Receipts",
        "tax": "Taxes/Returns",
    }
    settings.POLICIES = [
        {
            "type": "keyword",
            "expression": "confidential tax",
            "target_path": "Taxes/Confidential",
            "priority": 90,
            "halting": False,
        },
        {
            "type": "pattern",
            "expression": "*.pdf",
            "target_path": "Documents/PDFs",
            "priority": 75,
            "halting": False,
        },
    ]
    return settings


def test_export_sortify_json(populated_settings, tmp_path):
    """Verify exporting active rules to Sortify JSON produces valid, complete JSON."""
    out_file = tmp_path / "rules.json"
    result_path = export_active_rules(populated_settings, "sortify_json", out_file)

    assert result_path == out_file
    assert out_file.exists()

    with open(out_file, encoding="utf-8") as f:
        data = json.load(f)

    assert data["format"] == "sortify"
    assert "KEYWORD_RULES" in data
    assert "POLICIES" in data
    assert data["KEYWORD_RULES"] == populated_settings.KEYWORD_RULES
    assert len(data["POLICIES"]) == len(populated_settings.POLICIES)


def test_export_sortify_json_bidirectional_roundtrip(populated_settings, tmp_path):
    """Verify exported Sortify JSON can be re-imported back without data loss."""
    out_file = tmp_path / "backup_rules.json"
    export_active_rules(populated_settings, "sortify_json", out_file)

    importer = get_rule_importer(out_file)
    assert isinstance(importer, SortifyRuleImporter)

    res = importer.parse_file(out_file)
    assert res.source_format == "Sortify JSON"
    assert res.keyword_rules == {
        k.lower(): v for k, v in populated_settings.KEYWORD_RULES.items()
    }
    assert len(res.policies) == len(populated_settings.POLICIES)

    target_settings = AppSettings(filepath=str(tmp_path / "target_settings.json"))
    kw, pol = res.merge_into_settings(target_settings)
    assert kw == populated_settings.KEYWORD_RULES
    assert len(pol) == len(populated_settings.POLICIES)


def test_export_hazel_format(populated_settings, tmp_path):
    """Verify exporting active rules to Hazel format produces valid Apple property list (.hazelrules)."""
    out_file = tmp_path / "exported.hazelrules"
    result_path = export_active_rules(populated_settings, "hazel", out_file)

    assert result_path == out_file
    assert out_file.exists()

    with open(out_file, "rb") as f:
        plist_data = plistlib.load(f)

    assert "Rules" in plist_data
    assert isinstance(plist_data["Rules"], list)
    assert len(plist_data["Rules"]) == len(populated_settings.KEYWORD_RULES) + len(
        populated_settings.POLICIES
    )

    for rule in plist_data["Rules"]:
        assert "NSRuleName" in rule
        assert "NSRuleConditions" in rule
        assert "NSRuleActions" in rule
        assert len(rule["NSRuleActions"]) > 0
        assert "DestinationPath" in rule["NSRuleActions"][0]


def test_export_hazel_bidirectional_roundtrip(populated_settings, tmp_path):
    """Verify exported Hazel .hazelrules can be re-imported back without data loss."""
    out_file = tmp_path / "exported.hazelrules"
    export_active_rules(populated_settings, "hazel", out_file)

    importer = get_rule_importer(out_file)
    assert isinstance(importer, HazelRuleImporter)

    res = importer.parse_file(out_file)
    for kw, target in populated_settings.KEYWORD_RULES.items():
        assert kw.lower() in res.keyword_rules
        assert res.keyword_rules[kw.lower()] == target

    confidential_policy = next(
        (p for p in res.policies if p["expression"] == "confidential tax"), None
    )
    assert confidential_policy is not None
    assert confidential_policy["target_path"] == "Taxes/Confidential"

    pdf_policy = next(
        (p for p in res.policies if p["expression"] in ("*.pdf", "pdf")), None
    )
    assert pdf_policy is not None
    assert pdf_policy["target_path"] == "Documents/PDFs"


def test_export_dropit_format(populated_settings, tmp_path):
    """Verify exporting active rules to DropIt format produces valid .ini configuration."""
    out_file = tmp_path / "exported.ini"
    result_path = export_active_rules(populated_settings, "dropit_ini", out_file)

    assert result_path == out_file
    assert out_file.exists()

    content = out_file.read_text(encoding="utf-8")
    assert "[DropIt]" in content
    assert "Profile = Sortify Exported Rules" in content
    assert "[Association_1]" in content
    assert "Rules = invoice" in content
    assert "Destination = Financial/Invoices" in content


def test_export_dropit_bidirectional_roundtrip(populated_settings, tmp_path):
    """Verify exported DropIt .ini can be re-imported back without data loss."""
    out_file = tmp_path / "exported.ini"
    export_active_rules(populated_settings, "dropit_ini", out_file)

    importer = get_rule_importer(out_file)
    assert isinstance(importer, DropItRuleImporter)

    res = importer.parse_file(out_file)
    assert res.source_format == "DropIt INI Profile"
    for kw, target in populated_settings.KEYWORD_RULES.items():
        assert kw.lower() in res.keyword_rules
        assert res.keyword_rules[kw.lower()] == target

    confidential_policy = next(
        (p for p in res.policies if p["expression"] == "confidential tax"), None
    )
    assert confidential_policy is not None
    assert confidential_policy["target_path"] == "Taxes/Confidential"

    pdf_policy = next((p for p in res.policies if p["expression"] == "*.pdf"), None)
    assert pdf_policy is not None
    assert pdf_policy["target_path"] == "Documents/PDFs"


def test_export_preserves_active_settings(populated_settings, tmp_path):
    """Verify export operations never mutate or delete active user settings."""
    original_kw = dict(populated_settings.KEYWORD_RULES)
    original_pol = [dict(p) for p in populated_settings.POLICIES]

    export_active_rules(populated_settings, "sortify_json", tmp_path / "r.json")
    export_active_rules(populated_settings, "hazel", tmp_path / "r.hazelrules")
    export_active_rules(populated_settings, "dropit_ini", tmp_path / "r.ini")

    assert populated_settings.KEYWORD_RULES == original_kw
    assert populated_settings.POLICIES == original_pol


def test_export_empty_rules(tmp_path):
    """Verify exporting settings with no rules succeeds cleanly."""
    settings = AppSettings(filepath=str(tmp_path / "empty_settings.json"))
    settings.KEYWORD_RULES = {}
    settings.POLICIES = []

    p_json = export_active_rules(settings, "sortify_json", tmp_path / "empty.json")
    assert p_json.exists()

    p_hazel = export_active_rules(settings, "hazel", tmp_path / "empty.hazelrules")
    assert p_hazel.exists()

    p_ini = export_active_rules(settings, "dropit_ini", tmp_path / "empty.ini")
    assert p_ini.exists()


def test_export_invalid_destination_paths(populated_settings, tmp_path):
    """Verify validation and directory traversal prevention on destination file paths."""
    with pytest.raises(ValueError, match="Destination file path cannot be empty"):
        export_active_rules(populated_settings, "sortify_json", "")

    with pytest.raises(ValueError, match="Destination file path cannot be empty"):
        export_active_rules(populated_settings, "sortify_json", "   ")

    with pytest.raises(ValueError, match="contains null characters"):
        export_active_rules(populated_settings, "sortify_json", "/tmp/rules\0.json")

    with pytest.raises(ValueError, match="Directory traversal"):
        export_active_rules(populated_settings, "sortify_json", "../secret_rules.json")

    with pytest.raises(ValueError, match="Directory traversal"):
        export_active_rules(
            populated_settings, "sortify_json", "sub/../../etc/rules.json"
        )

    # Destination is an existing directory
    existing_dir = tmp_path / "export_dir"
    existing_dir.mkdir()
    with pytest.raises(ValueError, match="is an existing directory"):
        export_active_rules(populated_settings, "sortify_json", existing_dir)


def test_export_unsupported_format(populated_settings, tmp_path):
    """Verify ValueError raised when requesting an unknown target format."""
    with pytest.raises(ValueError, match="Unsupported export format"):
        export_active_rules(populated_settings, "unsupported_xyz", tmp_path / "r.xyz")


def test_export_unwritable_destination(populated_settings, tmp_path):
    """Verify OSError raised when export destination directory is unwritable."""
    read_only_dir = tmp_path / "readonly_dir"
    read_only_dir.mkdir()

    with patch("os.access", return_value=False):
        with pytest.raises(OSError, match="not writable"):
            export_active_rules(
                populated_settings, "sortify_json", read_only_dir / "test.json"
            )


def test_export_unarchive_policy_roundtrip_all_formats(tmp_path):
    """Verify unarchive policies roundtrip through Sortify JSON, Hazel, and DropIt INI."""
    settings = AppSettings(filepath=str(tmp_path / "unarchive_settings.json"))
    settings.KEYWORD_RULES = {}
    settings.POLICIES = [
        {
            "type": "unarchive",
            "expression": "*.zip",
            "target_path": "Archives/Unpacked",
            "action": "unarchive",
            "priority": 85,
            "halting": False,
        }
    ]

    # 1. Sortify JSON roundtrip
    json_out = tmp_path / "unarchive.json"
    export_active_rules(settings, "sortify_json", json_out)
    res_json = get_rule_importer(json_out).parse_file(json_out)
    assert len(res_json.policies) == 1
    assert res_json.policies[0]["action"] == "unarchive"
    assert res_json.policies[0]["target_path"] == "Archives/Unpacked"

    # 2. Hazel .hazelrules roundtrip
    hazel_out = tmp_path / "unarchive.hazelrules"
    export_active_rules(settings, "hazel", hazel_out)
    res_hazel = get_rule_importer(hazel_out).parse_file(hazel_out)
    assert len(res_hazel.policies) == 1
    assert res_hazel.policies[0]["action"] == "unarchive"
    assert res_hazel.policies[0]["type"] == "unarchive"
    assert res_hazel.policies[0]["target_path"] == "Archives/Unpacked"

    # 3. DropIt .ini roundtrip
    ini_out = tmp_path / "unarchive.ini"
    export_active_rules(settings, "dropit_ini", ini_out)
    ini_text = ini_out.read_text(encoding="utf-8")
    assert "Action = Extract" in ini_text
    res_ini = get_rule_importer(ini_out).parse_file(ini_out)
    assert len(res_ini.policies) == 1
    assert res_ini.policies[0]["action"] == "unarchive"
    assert res_ini.policies[0]["type"] == "unarchive"
    assert res_ini.policies[0]["target_path"] == "Archives/Unpacked"


def test_dropit_fail_closed_export_skips_incompatible_and_wildcard_deletes(tmp_path):
    """Verify DropIt INI skips duplicate, metadata, content-only, and disabled rules fail-closed."""
    from smart_autosorter.core.rule_templates import plan_rule_export

    settings = AppSettings(filepath=str(tmp_path / "fail_closed.json"))
    settings.KEYWORD_RULES = {"invoice": "Finance/Invoices"}
    settings.LEARNED_RULES = {"quarterly_ledger": "Finance/Ledgers"}
    settings.EXTENSION_CATEGORIES = {"Design/Assets": [".psd", ".ai"]}
    settings.POLICIES = [
        {
            "type": "duplicate",
            "action": "trash",
            "expression": "*",
            "target_path": "",
            "priority": 80,
            "halting": False,
        },
        {
            "type": "size",
            "expression": "> 10MB",
            "target_path": "LargeFiles",
            "priority": 75,
        },
        {
            "type": "age",
            "expression": "older than 30d",
            "target_path": "Archive/Old",
            "priority": 75,
        },
        {
            "type": "keyword",
            "expression": "content-only",
            "match_mode": "all",
            "conditions": [
                {"field": "content", "operator": "contains", "value": "secret-token"}
            ],
            "target_path": "Compliance/Secrets",
            "priority": 95,
        },
        {
            "type": "pattern",
            "expression": "*.tmp",
            "target_path": "Temp",
            "enabled": False,
            "priority": 75,
        },
        {
            "type": "pattern",
            "expression": r"^inv_\d+\.pdf$",
            "regex": True,
            "target_path": "Finance/Regex",
            "rename_pattern": "{date}_{original}",
            "priority": 92,
            "halting": True,
        },
    ]

    plan = plan_rule_export(settings, "dropit_ini")
    assert plan.keyword_count == 1
    assert plan.learned_count == 1
    assert plan.extension_count == 1
    assert plan.policy_count == 1
    assert plan.written_count == 4
    assert plan.skipped_count == 5
    reasons = [s.reason for s in plan.skipped_rules]
    assert any("byte-duplicate" in r for r in reasons)
    assert any("only match filenames" in r for r in reasons)
    assert any("content or path" in r for r in reasons)
    assert any("Disabled rule omitted" in r for r in reasons)

    ini_out = tmp_path / "fail_closed.ini"
    export_active_rules(settings, "dropit_ini", ini_out)
    ini_text = ini_out.read_text(encoding="utf-8")

    # Never emit wildcard deletes or raw metadata masks
    assert "Action = Delete" not in ini_text
    assert "Rules = *\n" not in ini_text
    assert "> 10MB" not in ini_text
    assert "older than 30d" not in ini_text
    assert "*.tmp" not in ini_text
    assert "RenamePattern = {date}_{original}" in ini_text
    assert "Regex = true" in ini_text
    assert "SortifyPriority = 92" in ini_text
    assert "SortifyHalting = true" in ini_text

    # Re-import round-trips learned, extension, and regex/rename/priority/halting metadata
    res = get_rule_importer(ini_out).parse_file(ini_out)
    assert res.keyword_rules == {"invoice": "Finance/Invoices"}
    assert res.learned_rules == {"quarterly_ledger": "Finance/Ledgers"}
    assert res.extension_categories == {"Design/Assets": [".psd", ".ai"]}
    assert len(res.policies) == 1
    rx_pol = res.policies[0]
    assert rx_pol["expression"] == r"^inv_\d+\.pdf$"
    assert rx_pol["regex"] is True
    assert rx_pol["rename_pattern"] == "{date}_{original}"
    assert rx_pol["priority"] == 92
    assert rx_pol["halting"] is True


def test_dropit_only_incompatible_rules_writes_header_with_zero_associations(tmp_path):
    """When only disabled/incompatible rules exist, DropIt writes [DropIt] header and reports 0 written."""
    from smart_autosorter.core.rule_templates import plan_rule_export

    settings = AppSettings(filepath=str(tmp_path / "only_incompat.json"))
    settings.KEYWORD_RULES = {}
    settings.POLICIES = [
        {
            "type": "duplicate",
            "action": "trash",
            "expression": "*",
            "target_path": "",
            "priority": 80,
        },
        {
            "type": "pattern",
            "expression": "*.bak",
            "target_path": "Backups",
            "priority": 75,
            "enabled": False,
        },
    ]

    plan = plan_rule_export(settings, "dropit_ini")
    assert plan.written_count == 0
    assert plan.skipped_count == 2

    ini_out = tmp_path / "empty_incompat.ini"
    export_active_rules(settings, "dropit_ini", ini_out)
    ini_text = ini_out.read_text(encoding="utf-8")
    assert "[DropIt]" in ini_text
    assert "[Association_" not in ini_text


def test_hazel_any_target_bare_extension_and_metadata_roundtrip(tmp_path):
    """Verify Hazel exports Any targets, bare Extension targets, learned/extension stores, and Sortify metadata."""
    settings = AppSettings(filepath=str(tmp_path / "hazel_fidelity.json"))
    settings.KEYWORD_RULES = {"invoice": "Finance/Invoices"}
    settings.LEARNED_RULES = {"q4_audit": "Finance/Audit"}
    settings.EXTENSION_CATEGORIES = {"Media/Raw": [".cr2", ".nef"]}
    settings.POLICIES = [
        {
            "type": "compliance",
            "action": "quarantine",
            "expression": "ssn_redacted",
            "target_path": "Compliance/Quarantine",
            "priority": 98,
            "halting": True,
        },
        {
            "type": "pattern",
            "expression": r"^report\.v2\.pdf$",
            "regex": True,
            "target_path": "Reports/V2",
            "rename_pattern": "{date}_{original}",
            "priority": 88,
            "halting": True,
        },
        {
            "type": "pattern",
            "expression": "report.v2.pdf",
            "target_path": "Reports/ExactName",
            "priority": 75,
            "halting": False,
        },
        {
            "type": "pattern",
            "expression": "*.csv",
            "target_path": "Data/CSV",
            "priority": 75,
            "halting": False,
        },
    ]

    hazel_out = tmp_path / "fidelity.hazelrules"
    export_active_rules(settings, "hazel", hazel_out)

    with open(hazel_out, "rb") as f:
        plist_data = plistlib.load(f)

    rules_by_name = {r["NSRuleName"]: r for r in plist_data["Rules"]}
    # Keyword rule uses Any target
    kw_rule = rules_by_name["Rule: invoice"]
    assert kw_rule["NSRuleConditions"][0]["target"] == "Any"

    # Compliance rule uses Any target and emits priority/halting/action metadata
    comp_rule = next(
        r for r in plist_data["Rules"] if "ssn_redacted" in r["NSRuleName"]
    )
    assert comp_rule["NSRuleConditions"][0]["target"] == "Any"
    assert comp_rule["SortifyPriority"] == 98
    assert comp_rule["SortifyHalting"] is True
    assert comp_rule["SortifyAction"] == "quarantine"

    # Dotted filename without wildcards uses Name, NOT Extension
    dotted_rule = next(
        r for r in plist_data["Rules"] if r["NSRuleName"].endswith(": report.v2.pdf")
    )
    assert dotted_rule["NSRuleConditions"][0]["target"] == "Name"

    # Dotted regex uses Name + matches regex, NOT Extension
    regex_rule = next(
        r for r in plist_data["Rules"] if r"^report\.v2\.pdf$" in r["NSRuleName"]
    )
    assert regex_rule["NSRuleConditions"][0]["target"] == "Name"
    assert regex_rule["NSRuleConditions"][0]["operator"] == "matches regex"

    # Bare extension *.csv uses Extension
    csv_rule = next(r for r in plist_data["Rules"] if "*.csv" in r["NSRuleName"])
    assert csv_rule["NSRuleConditions"][0]["target"] == "Extension"
    assert csv_rule["NSRuleConditions"][0]["value"] == "csv"

    # Round-trip through HazelRuleImporter preserves all stores & policy semantics
    res = get_rule_importer(hazel_out).parse_file(hazel_out)
    assert res.keyword_rules == {"invoice": "Finance/Invoices"}
    assert res.learned_rules == {"q4_audit": "Finance/Audit"}
    assert res.extension_categories == {"Media/Raw": [".cr2", ".nef"]}

    comp_rt = next(p for p in res.policies if p["expression"] == "ssn_redacted")
    assert comp_rt["type"] == "compliance"
    assert comp_rt["action"] == "quarantine"
    assert comp_rt["priority"] == 98
    assert comp_rt["halting"] is True

    rx_rt = next(p for p in res.policies if p["expression"] == r"^report\.v2\.pdf$")
    assert rx_rt["regex"] is True
    assert rx_rt["rename_pattern"] == "{date}_{original}"
    assert rx_rt["priority"] == 88
    assert rx_rt["halting"] is True

    csv_rt = next(p for p in res.policies if p["expression"] == "*.csv")
    assert csv_rt["target_path"] == "Data/CSV"
