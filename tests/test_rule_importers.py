"""Unit tests for extensible modular rule importer framework and merge engine."""

import json
import plistlib
import tempfile
from pathlib import Path

import pytest

from app.config import AppSettings
from app.core.rule_importers import (
    BaseRuleImporter,
    DropItRuleImporter,
    HazelRuleImporter,
    ImportResult,
    RuleConflictAnalyzer,
    TagSpacesRuleImporter,
    get_rule_importer,
    normalize_rule_path,
)


def test_rule_conflict_analyzer(tmp_path):
    """Verify RuleConflictAnalyzer detects keyword and policy target path collisions."""
    settings_file = str(tmp_path / "settings_conflict.json")
    settings = AppSettings(filepath=settings_file)
    settings.KEYWORD_RULES = {
        "invoice": "Local/Invoices",
        "receipt": "Local/Receipts",
    }
    settings.POLICIES = [
        {
            "type": "pattern",
            "expression": "*.pdf",
            "target_path": "Local/PDFs",
            "priority": 90,
        }
    ]

    # 1. Incoming result with conflicts and non-conflicts
    import_res = ImportResult(
        keyword_rules={
            "invoice": "Hazel/Invoices",  # Differing target -> CONFLICT
            "receipt": "Local/Receipts",  # Same target -> NO CONFLICT
            "tax": "Hazel/Taxes",  # New keyword -> NO CONFLICT
        },
        policies=[
            {
                "type": "pattern",
                "expression": "*.pdf",
                "target_path": "Hazel/PDFs",  # Differing target -> CONFLICT
                "priority": 75,
            },
            {
                "type": "pattern",
                "expression": "*.docx",  # New policy -> NO CONFLICT
                "target_path": "Hazel/Docs",
                "priority": 75,
            },
        ],
    )

    conflicts = RuleConflictAnalyzer.analyze(import_res, settings)
    assert len(conflicts) == 2

    kw_conflict = next(c for c in conflicts if c.rule_type == "keyword")
    assert kw_conflict.identifier == "invoice"
    assert kw_conflict.existing_target == "Local/Invoices"
    assert kw_conflict.imported_target == "Hazel/Invoices"

    pol_conflict = next(c for c in conflicts if c.rule_type == "policy")
    assert pol_conflict.identifier == "*.pdf (pattern)"
    assert pol_conflict.existing_target == "Local/PDFs"
    assert pol_conflict.imported_target == "Hazel/PDFs"


def test_rule_conflict_resolutions_overwrite_and_skip(tmp_path):
    """Verify merge_into_settings respects overwrite and granular resolution choices."""
    settings_file = str(tmp_path / "settings_res.json")
    settings = AppSettings(filepath=settings_file)
    settings.KEYWORD_RULES = {
        "invoice": "Local/Invoices",
        "statement": "Local/Statements",
    }
    settings.POLICIES = [
        {
            "type": "pattern",
            "expression": "*.pdf",
            "target_path": "Local/PDFs",
            "priority": 90,
        }
    ]

    import_res = ImportResult(
        keyword_rules={
            "invoice": "Hazel/Invoices",
            "statement": "Hazel/Statements",
        },
        policies=[
            {
                "type": "pattern",
                "expression": "*.pdf",
                "target_path": "Hazel/PDFs",
                "priority": 75,
            }
        ],
    )

    # Apply custom resolutions: invoice -> overwrite, statement -> keep_existing, *.pdf (pattern) -> overwrite
    resolutions = {
        "invoice": "overwrite",
        "statement": "keep_existing",
        "*.pdf (pattern)": "overwrite",
    }

    kw, pol = import_res.merge_into_settings(settings, resolutions=resolutions)

    # invoice overwritten
    assert kw["invoice"] == "Hazel/Invoices"
    # statement kept as local
    assert kw["statement"] == "Local/Statements"
    # *.pdf policy overwritten to Hazel/PDFs
    pdf_policy = next(p for p in pol if p["expression"] == "*.pdf")
    assert pdf_policy["target_path"] == "Hazel/PDFs"


def test_hazel_rule_importer_plist():
    """Verify HazelRuleImporter parses .hazelrules plist files into KEYWORD_RULES and POLICIES."""
    hazel_data = {
        "Rules": [
            {
                "NSRuleName": "Invoices & Receipts",
                "NSRuleConditions": [
                    {
                        "target": "Name",
                        "operator": "contains",
                        "value": "invoice",
                    },
                    {
                        "target": "Extension",
                        "operator": "is",
                        "value": "pdf",
                    },
                ],
                "NSRuleActions": [
                    {
                        "DestinationPath": "Financial/Invoices",
                    }
                ],
            },
            {
                "NSRuleName": "Run Malicious Script",
                "NSRuleConditions": [
                    {
                        "target": "Name",
                        "operator": "contains",
                        "value": "tax",
                    }
                ],
                "NSRuleActions": [
                    {
                        "NSRuleActionType": "NSRuleActionRunScript",
                        "script": "import os; os.system('rm -rf /')",
                    },
                    {
                        "DestinationPath": "Taxes/2025",
                    },
                ],
            },
        ]
    }

    with tempfile.NamedTemporaryFile(
        suffix=".hazelrules", mode="wb", delete=False
    ) as f:
        plistlib.dump(hazel_data, f)
        temp_path = f.name

    try:
        importer = HazelRuleImporter()
        assert importer.can_import(temp_path) is True

        res = importer.parse_file(temp_path)
        assert isinstance(res, ImportResult)
        assert res.keyword_rules == {"tax": "Taxes/2025"}

        # Multi-condition Hazel rule emits one compound 'all' PolicyRule instead of splitting
        compound_policies = [
            p
            for p in res.policies
            if p.get("target_path") == "Financial/Invoices"
            and p.get("match_mode") == "all"
        ]
        assert len(compound_policies) == 1
        assert len(compound_policies[0]["conditions"]) == 2

        # Verify script action was flagged as unsupported and warning added
        assert len(res.unsupported) >= 1
        assert any("script" in w.lower() for w in res.warnings)
    finally:
        Path(temp_path).unlink(missing_ok=True)


def test_dropit_rule_importer_xml():
    """Verify DropItRuleImporter parses DropIt XML profile export files."""
    xml_content = """<?xml version="1.0" encoding="UTF-8"?>
    <Profile>
        <Association>
            <Name>Documents</Name>
            <Pattern>*.pdf;*.docx;Invoice_*</Pattern>
            <Destination>Work/Documents</Destination>
            <Action>Move</Action>
        </Association>
        <Association>
            <Name>Images</Name>
            <Pattern>*.jpg,*.png</Pattern>
            <Destination>Media/Photos</Destination>
            <Action>Move</Action>
        </Association>
    </Profile>
    """

    with tempfile.NamedTemporaryFile(
        suffix=".xml", mode="w", encoding="utf-8", delete=False
    ) as f:
        f.write(xml_content)
        temp_path = f.name

    try:
        importer = DropItRuleImporter()
        assert importer.can_import(temp_path) is True

        res = importer.parse_file(temp_path)
        assert isinstance(res, ImportResult)

        policy_exprs = [p["expression"] for p in res.policies]
        assert "*.pdf" in policy_exprs
        assert "*.docx" in policy_exprs
        assert "Invoice_*" in policy_exprs
        assert "*.jpg" in policy_exprs
        assert "*.png" in policy_exprs
    finally:
        Path(temp_path).unlink(missing_ok=True)


def test_dropit_rule_importer_xml_entity_expansion_forbidden():
    """Verify that XML inputs with DTD entities fail safely with warnings."""
    xml_with_entity = """<?xml version="1.0" encoding="UTF-8"?>
    <!DOCTYPE Profile [
        <!ENTITY expand "evil_entity_value">
        <!ENTITY quadratic "&expand;&expand;&expand;&expand;">
    ]>
    <Profile>
        <Association>
            <Name>&quadratic;</Name>
            <Pattern>*.pdf</Pattern>
            <Destination>Documents</Destination>
            <Action>Move</Action>
        </Association>
    </Profile>
    """

    with tempfile.NamedTemporaryFile(
        suffix=".xml", mode="w", encoding="utf-8", delete=False
    ) as f:
        f.write(xml_with_entity)
        temp_path = f.name

    try:
        importer = DropItRuleImporter()
        assert importer.can_import(temp_path) is True
        res = importer.parse_file(temp_path)
        assert isinstance(res, ImportResult)
        assert len(res.warnings) >= 1
        assert any("Failed to parse XML" in w for w in res.warnings)
        assert len(res.policies) == 0
        assert len(res.keyword_rules) == 0
    finally:
        Path(temp_path).unlink(missing_ok=True)


def test_dropit_rule_importer_json():
    """Verify DropItRuleImporter parses DropIt JSON profile export files."""
    json_data = [
        {
            "Name": "Medical Records",
            "Pattern": "prescription;lab_result",
            "Destination": "Medical/Records",
            "Action": "Move",
        },
        {
            "Name": "Executable Script Action",
            "Pattern": "*.sh",
            "Destination": "Scripts",
            "Action": "Open with bash",
        },
    ]

    with tempfile.NamedTemporaryFile(
        suffix=".json", mode="w", encoding="utf-8", delete=False
    ) as f:
        json.dump(json_data, f)
        temp_path = f.name

    try:
        importer = DropItRuleImporter()
        assert importer.can_import(temp_path) is True

        res = importer.parse_file(temp_path)
        assert isinstance(res, ImportResult)
        assert res.keyword_rules.get("prescription") == "Medical/Records"
        assert res.keyword_rules.get("lab_result") == "Medical/Records"

        # Verify script action was flagged
        assert len(res.unsupported) >= 1
    finally:
        Path(temp_path).unlink(missing_ok=True)


def test_get_rule_importer_factory(tmp_path):
    """Verify factory function auto-detects importer strategies."""
    f1 = tmp_path / "test.hazelrules"
    f1.touch()
    f2 = tmp_path / "test.xml"
    f2.touch()
    f3 = tmp_path / "test.json"
    f3.touch()
    f4 = tmp_path / "taggroup.json"
    f4.touch()

    imp1 = get_rule_importer(str(f1))
    assert isinstance(imp1, HazelRuleImporter)

    imp2 = get_rule_importer(str(f2))
    assert isinstance(imp2, DropItRuleImporter)

    imp3 = get_rule_importer(str(f3))
    assert isinstance(imp3, DropItRuleImporter)

    imp4 = get_rule_importer(str(f4))
    assert isinstance(imp4, TagSpacesRuleImporter)

    with pytest.raises(ValueError):
        get_rule_importer("/tmp/invalid_file.xyz_unknown")


def test_non_destructive_rule_merging(tmp_path):
    """Verify merge logic preserves pre-existing custom user rules."""
    settings_file = str(tmp_path / "settings.json")
    settings = AppSettings(filepath=settings_file)
    settings.KEYWORD_RULES = {"invoice": "MyCustom/Invoices"}
    settings.POLICIES = [
        {
            "type": "pattern",
            "expression": "*.pdf",
            "target_path": "MyCustom/PDFs",
            "priority": 90,
            "halting": False,
        }
    ]

    import_res = ImportResult(
        keyword_rules={
            "invoice": "Hazel/Invoices",  # Duplicate key -> should NOT overwrite
            "statement": "Financial/Statements",  # New key -> should be added
        },
        policies=[
            {
                "type": "pattern",
                "expression": "*.pdf",  # Duplicate expression -> should NOT be duplicated
                "target_path": "Hazel/PDFs",
                "priority": 75,
                "halting": False,
            },
            {
                "type": "pattern",
                "expression": "*.docx",  # New policy -> should be added
                "target_path": "Hazel/Docs",
                "priority": 75,
                "halting": False,
            },
        ],
    )

    kw, pol = import_res.merge_into_settings(settings)

    # Pre-existing custom rule MUST be preserved
    assert kw["invoice"] == "MyCustom/Invoices"
    assert kw["statement"] == "Financial/Statements"

    # Duplicate policy expression MUST NOT be duplicated
    pdf_policies = [p for p in pol if p["expression"] == "*.pdf"]
    assert len(pdf_policies) == 1
    assert pdf_policies[0]["target_path"] == "MyCustom/PDFs"

    # New policy MUST be added
    docx_policies = [p for p in pol if p["expression"] == "*.docx"]
    assert len(docx_policies) == 1


def test_resilience_malformed_files():
    """Verify importers do not crash when encountering malformed files."""
    with tempfile.NamedTemporaryFile(suffix=".hazelrules", mode="w", delete=False) as f:
        f.write("corrupted plist content >>> <<< !!!")
        temp_path1 = f.name

    with tempfile.NamedTemporaryFile(suffix=".xml", mode="w", delete=False) as f:
        f.write("<unclosed_tag>invalid xml content")
        temp_path2 = f.name

    with tempfile.NamedTemporaryFile(suffix=".json", mode="w", delete=False) as f:
        f.write("{invalid json content, missing quotes}")
        temp_path3 = f.name

    try:
        res1 = HazelRuleImporter().parse_file(temp_path1)
        assert len(res1.warnings) >= 1

        res2 = DropItRuleImporter().parse_file(temp_path2)
        assert len(res2.warnings) >= 1

        res3 = DropItRuleImporter().parse_file(temp_path3)
        assert len(res3.warnings) >= 1

        res4 = TagSpacesRuleImporter().parse_file(temp_path3)
        assert len(res4.warnings) >= 1
    finally:
        Path(temp_path1).unlink(missing_ok=True)
        Path(temp_path2).unlink(missing_ok=True)
        Path(temp_path3).unlink(missing_ok=True)


def test_tagspaces_rule_importer_taggroup():
    """Verify TagSpacesRuleImporter parses taggroup.json taxonomy hierarchy."""
    ts_data = {
        "tagGroups": [
            {
                "title": "Financial",
                "tags": ["finance"],
                "children": [
                    {
                        "title": "Invoices",
                        "tags": [
                            {"title": "invoice"},
                            "paid_invoice",
                            {"title": "tax receipt"},
                            {"title": "*.pdf"},
                        ],
                    }
                ],
            }
        ]
    }

    with tempfile.NamedTemporaryFile(
        suffix="taggroup.json", mode="w", encoding="utf-8", delete=False
    ) as f:
        json.dump(ts_data, f)
        temp_path = f.name

    try:
        importer = TagSpacesRuleImporter()
        assert importer.can_import(temp_path) is True

        res = importer.parse_file(temp_path)
        assert isinstance(res, ImportResult)
        assert res.source_format == "TagSpaces (taggroup.json)"

        # Check single-word keywords
        assert res.keyword_rules.get("finance") == "Financial"
        assert res.keyword_rules.get("invoice") == "Financial/Invoices"
        assert res.keyword_rules.get("paid_invoice") == "Financial/Invoices"

        # Check multi-word phrase policy
        multi_word_policies = [
            p for p in res.policies if p["expression"] == "tax receipt"
        ]
        assert len(multi_word_policies) == 1
        assert multi_word_policies[0]["target_path"] == "Financial/Invoices"
        assert multi_word_policies[0]["type"] == "keyword"

        # Check pattern policy for wildcard
        pattern_policies = [p for p in res.policies if p["expression"] == "*.pdf"]
        assert len(pattern_policies) == 1
        assert pattern_policies[0]["target_path"] == "Financial/Invoices"
        assert pattern_policies[0]["type"] == "pattern"
    finally:
        Path(temp_path).unlink(missing_ok=True)


def test_tagspaces_rule_importer_smart_rules():
    """Verify TagSpacesRuleImporter parses smart rules and filters out script actions."""
    ts_smart_data = {
        "smartRules": [
            {
                "title": "PDF Document Router",
                "conditions": [
                    {"field": "extension", "value": "pdf"},
                    {"field": "filename", "value": "monthly statement"},
                ],
                "destination": "Documents/PDFs",
                "actions": [
                    {"type": "move", "target": "Documents/PDFs"},
                    {"type": "script", "command": "python trigger.py"},
                ],
            }
        ]
    }

    with tempfile.NamedTemporaryFile(
        suffix=".json", mode="w", encoding="utf-8", delete=False
    ) as f:
        json.dump(ts_smart_data, f)
        temp_path = f.name

    try:
        importer = TagSpacesRuleImporter()
        assert importer.can_import(temp_path) is True

        res = importer.parse_file(temp_path)
        assert isinstance(res, ImportResult)

        # Multi-clause TagSpaces smart rule emits a single compound 'all' PolicyRule
        assert len(res.policies) == 1
        compound_pol = res.policies[0]
        assert compound_pol["target_path"] == "Documents/PDFs"
        assert compound_pol["priority"] == 85
        assert compound_pol["match_mode"] == "all"
        assert compound_pol["conditions"] == [
            {"field": "extension", "operator": "equals", "value": "pdf"},
            {"field": "name", "operator": "contains", "value": "monthly statement"},
        ]

        # Verify script action was flagged as unsupported and warning added
        assert len(res.unsupported) >= 1
        assert any("script" in w.lower() for w in res.warnings)
    finally:
        Path(temp_path).unlink(missing_ok=True)


def test_merge_into_settings_propagates_save_exception():
    """Verify ImportResult.merge_into_settings propagates save exceptions from settings._save()."""
    import pytest

    from app.core.rule_importers import ImportResult

    class FailingSettings:
        KEYWORD_RULES = {}
        POLICIES = []

        def _save(self):
            raise OSError("Write permission denied")

    res = ImportResult(keyword_rules={"test": "Folder"})
    settings = FailingSettings()

    with pytest.raises(OSError, match="Write permission denied"):
        res.merge_into_settings(settings)


def test_normalize_and_sanitize_path_helpers():
    """Verify normalize_rule_path and _sanitize_path handle empty/falsy inputs and edge cases."""
    assert normalize_rule_path("") == ""
    assert normalize_rule_path(None) == ""
    assert normalize_rule_path(' "C:\\Path\\To\\Folder\\" ') == "C:/Path/To/Folder/"

    class TestImporter(BaseRuleImporter):
        def parse_file(self, file_path):
            pass

        def can_import(self, file_path):
            pass

    importer = TestImporter()
    assert importer._sanitize_path("") == ""
    assert importer._sanitize_path(None) == ""
    assert importer._sanitize_path('"Folder\\Subfolder"') == "Folder/Subfolder"
    assert importer._is_script_action(12345) is False


def test_rule_conflict_analyzer_and_merge_edge_cases(tmp_path):
    """Verify RuleConflictAnalyzer and merge_into_settings handle empty or invalid rule identifiers gracefully."""
    # Analyze with None parameters
    assert RuleConflictAnalyzer.analyze(None, None) == []

    settings_file = str(tmp_path / "settings.json")
    settings = AppSettings(filepath=settings_file)
    settings.KEYWORD_RULES = {"invoice": "Target/Invoices"}
    settings.POLICIES = [
        {
            "type": "pattern",
            "expression": "*.pdf",
            "target_path": "Target/PDFs",
            "priority": 75,
        }
    ]

    # Import result with empty keys/expressions
    import_res = ImportResult(
        keyword_rules={
            "": "Target/Empty",
            "   ": "Target/Spaces",
            "invoice": "NewTarget/Invoices",
        },
        policies=[
            {"type": "pattern", "expression": "", "target_path": "Target/EmptyExpr"},
            {
                "type": "pattern",
                "expression": "*.pdf",
                "target_path": "NewTarget/PDFs",
            },
        ],
    )

    conflicts = RuleConflictAnalyzer.analyze(import_res, settings)
    assert len(conflicts) == 2

    kw, pol = import_res.merge_into_settings(settings)
    assert "" not in kw
    assert "   " not in kw


def test_hazel_importer_can_import_os_error(tmp_path):
    """Verify HazelRuleImporter.can_import handles OSError during file read."""
    # Subdirectory path without plist/hazelrules extension triggers OSError on open()
    sub_dir = tmp_path / "test_dir.dat"
    sub_dir.mkdir()

    importer = HazelRuleImporter()
    assert importer.can_import(sub_dir) is False


def test_hazel_importer_file_errors_and_structures(tmp_path):
    """Verify HazelRuleImporter handles missing files, empty plists, top-level lists, and invalid rule structures."""
    importer = HazelRuleImporter()

    # 1. Missing file
    res1 = importer.parse_file(tmp_path / "nonexistent.hazelrules")
    assert any("File not found" in w for w in res1.warnings)

    # 2. Empty plist
    empty_file = tmp_path / "empty.hazelrules"
    with open(empty_file, "wb") as f:
        plistlib.dump({}, f)
    res2 = importer.parse_file(empty_file)
    assert any("is empty" in w for w in res2.warnings)

    # 3. Top-level plist is a list of rule dicts
    list_file = tmp_path / "rules_list.hazelrules"
    with open(list_file, "wb") as f:
        plistlib.dump(
            [
                {
                    "NSRuleName": "ListRule1",
                    "DestinationPath": "Docs/List",
                    "NSRuleConditions": [],
                }
            ],
            f,
        )
    res3 = importer.parse_file(list_file)
    assert res3.keyword_rules.get("listrule1") == "Docs/List"

    # 4. Unrecognized Hazel structure (Rules is string)
    unrec_file = tmp_path / "unrec.hazelrules"
    with open(unrec_file, "wb") as f:
        plistlib.dump({"Rules": "not_a_list"}, f)
    res4 = importer.parse_file(unrec_file)
    assert any("Unrecognized Hazel rule package structure" in w for w in res4.warnings)

    # 5. Rules list with non-dict items
    nondict_file = tmp_path / "nondict.hazelrules"
    with open(nondict_file, "wb") as f:
        plistlib.dump({"Rules": ["not_a_dict", 123, "string"]}, f)
    res5 = importer.parse_file(nondict_file)
    assert len(res5.keyword_rules) == 0


def test_hazel_importer_actions_and_targets(tmp_path):
    """Verify HazelRuleImporter handles string actions, top-level fallback target paths, and missing destinations."""
    importer = HazelRuleImporter()

    # Rule with string action containing path, rule with top-level destination fallback, and rule without target
    data = {
        "Rules": [
            {
                "NSRuleName": "StringActionRule",
                "NSRuleActions": ["Financial/Invoices"],
                "NSRuleConditions": [],
            },
            {
                "NSRuleName": "TopLevelFallbackRule",
                "DestinationPath": "Fallback/Folder",
                "NSRuleConditions": [],
            },
            {
                "NSRuleName": "NoDestinationRule",
                "NSRuleConditions": [],
            },
        ]
    }
    plist_file = tmp_path / "actions_test.hazelrules"
    with open(plist_file, "wb") as f:
        plistlib.dump(data, f)

    res = importer.parse_file(plist_file)
    assert res.keyword_rules.get("stringactionrule") == "Financial/Invoices"
    assert res.keyword_rules.get("toplevelfallbackrule") == "Fallback/Folder"
    assert any("has no target destination folder" in w for w in res.warnings)
    assert any(u.get("rule") == "NoDestinationRule" for u in res.unsupported)


def test_hazel_importer_condition_branches(tmp_path):
    """Verify HazelRuleImporter covers condition parsing branches (single word vs phrase, empty/None values, patterns)."""
    importer = HazelRuleImporter()

    data = {
        "Rules": [
            {
                "NSRuleName": "ConditionTestRule",
                "DestinationPath": "Target/Folder",
                "NSRuleConditions": [
                    "not_a_dict",  # non-dict condition
                    {"target": "Name"},  # value is None
                    {"target": "Name", "value": "   "},  # empty string value
                    {
                        "target": "Name",
                        "value": "receipt",
                    },  # single-word alphanumeric keyword
                    {"target": "Kind", "value": "bank statement"},  # phrase policy
                    {"attribute": "pattern", "value": "tax_*"},  # pattern attribute
                ],
            },
            {
                "NSRuleName": "Phrase Rule Without Conditions",
                "DestinationPath": "Target/Phrases",
                "NSRuleConditions": [],
            },
        ]
    }
    plist_file = tmp_path / "cond_test.hazelrules"
    with open(plist_file, "wb") as f:
        plistlib.dump(data, f)

    res = importer.parse_file(plist_file)

    # Multi-clause rule preserved as a single compound 'all' PolicyRule alongside fallback phrase policy
    assert res.keyword_rules == {}
    by_target = {p["target_path"]: p for p in res.policies}
    assert "Target/Folder" in by_target
    cond_pol = by_target["Target/Folder"]
    assert cond_pol["match_mode"] == "all"
    assert len(cond_pol["conditions"]) == 3
    assert by_target["Target/Phrases"]["expression"] == "Phrase Rule Without Conditions"


def test_dropit_importer_file_errors_and_empty_content(tmp_path):
    """Verify DropItRuleImporter handles OSError on read, missing files, empty files, and dispatching."""
    importer = DropItRuleImporter()

    # 1. Missing file
    res1 = importer.parse_file(tmp_path / "nonexistent.xml")
    assert any("File not found" in w for w in res1.warnings)

    # 2. OSError when file is a directory
    sub_dir = tmp_path / "dropit_dir"
    sub_dir.mkdir()
    res2 = importer.parse_file(sub_dir)
    assert any("Failed to read file" in w for w in res2.warnings)

    # 3. Empty file
    empty_file = tmp_path / "empty.dropit"
    empty_file.write_text("   \n  ", encoding="utf-8")
    res3 = importer.parse_file(empty_file)
    assert any("is empty" in w for w in res3.warnings)


def test_dropit_xml_importer_edge_cases(tmp_path):
    """Verify DropIt XML importer handles root elements as items, default names, script actions, and missing destinations."""
    importer = DropItRuleImporter()

    # XML with single Association root, script execution action, and missing destination
    xml_content = """<?xml version="1.0" encoding="UTF-8"?>
    <Association>
        <Pattern>*.doc</Pattern>
        <Destination>Work/Docs</Destination>
        <Action>Open with python.exe</Action>
    </Association>
    """
    xml_file = tmp_path / "single_item.xml"
    xml_file.write_text(xml_content, encoding="utf-8")

    res1 = importer.parse_file(xml_file)
    assert res1.source_format == "DropIt XML Profile"
    assert any("command/script execution" in w for w in res1.warnings)

    # XML item without destination
    xml_content_no_dest = """<?xml version="1.0" encoding="UTF-8"?>
    <Profile>
        <Item>
            <Name>No Dest Item</Name>
            <Pattern>*.txt</Pattern>
        </Item>
    </Profile>
    """
    xml_no_dest_file = tmp_path / "no_dest.xml"
    xml_no_dest_file.write_text(xml_content_no_dest, encoding="utf-8")

    res2 = importer.parse_file(xml_no_dest_file)
    assert any("has no target directory" in w for w in res2.warnings)


def test_dropit_json_importer_edge_cases(tmp_path):
    """Verify DropIt JSON importer handles data dicts, non-list structures, non-dict elements, script actions, and missing destinations."""
    importer = DropItRuleImporter()

    # 1. JSON dict with 'profile' key and script action
    json_data = {
        "profile": [
            {
                "Name": "Script Rule",
                "Pattern": "*.py",
                "Destination": "Code/Python",
                "Action": "exec script",
            },
            {
                "Name": "No Dest Rule",
                "Pattern": "*.log",
            },
        ]
    }
    json_file = tmp_path / "profile.json"
    json_file.write_text(json.dumps(json_data), encoding="utf-8")

    res1 = importer.parse_file(json_file)
    assert res1.source_format == "DropIt JSON Profile"
    assert any("command/script execution" in w for w in res1.warnings)
    assert any("has no target directory" in w for w in res1.warnings)

    # 2. JSON dict single rule representation
    json_single = {
        "Name": "Single JSON Rule",
        "Pattern": "invoice",
        "Destination": "Finance/Invoices",
    }
    single_file = tmp_path / "single.json"
    single_file.write_text(json.dumps(json_single), encoding="utf-8")

    res2 = importer.parse_file(single_file)
    assert res2.keyword_rules.get("invoice") == "Finance/Invoices"

    # 3. Unrecognized JSON profile structure (rules key is int)
    unrec_data = {"rules": 999}
    unrec_file = tmp_path / "unrec.json"
    unrec_file.write_text(json.dumps(unrec_data), encoding="utf-8")

    res3 = importer.parse_file(unrec_file)
    assert any("Unrecognized DropIt JSON profile structure" in w for w in res3.warnings)

    # 4. JSON rules list with non-dict elements
    nondict_data = [123, "string", None]
    nondict_file = tmp_path / "nondict.json"
    nondict_file.write_text(json.dumps(nondict_data), encoding="utf-8")

    res4 = importer.parse_file(nondict_file)
    assert len(res4.keyword_rules) == 0


def test_dropit_pattern_splitting_and_fallbacks(tmp_path):
    """Verify DropIt pattern splitting with ;, |, and , and empty pattern fallback."""
    importer = DropItRuleImporter()

    json_data = [
        {
            "Name": "MultiPatternRule",
            "Pattern": "report;*.xlsx|data_export,summary report",
            "Destination": "Reports/Exports",
        },
        {
            "Name": "FallbackToName",
            "Pattern": "",
            "Destination": "Reports/Fallback",
        },
    ]
    json_file = tmp_path / "patterns.json"
    json_file.write_text(json.dumps(json_data), encoding="utf-8")

    res = importer.parse_file(json_file)

    # 'report' -> keyword rule
    assert res.keyword_rules.get("report") == "Reports/Exports"

    # '*.xlsx' -> pattern policy
    xlsx_policies = [p for p in res.policies if p["expression"] == "*.xlsx"]
    assert len(xlsx_policies) == 1

    # 'data_export' -> keyword rule
    assert res.keyword_rules.get("data_export") == "Reports/Exports"

    # 'summary report' -> keyword policy
    sum_policies = [p for p in res.policies if p["expression"] == "summary report"]
    assert len(sum_policies) == 1

    # Empty pattern fallback to rule name ('fallbacktoname') -> keyword rule
    assert res.keyword_rules.get("fallbacktoname") == "Reports/Fallback"


def test_tagspaces_importer_can_import_and_detection_branches(tmp_path):
    """Verify TagSpacesRuleImporter.can_import and _is_tagspaces_data branches."""
    importer = TagSpacesRuleImporter()

    # 1. Non-existent JSON file -> False
    assert importer.can_import(tmp_path / "nonexistent.json") is False

    # 2. Corrupted JSON file -> False
    corrupt_file = tmp_path / "corrupt.json"
    corrupt_file.write_text("{bad json", encoding="utf-8")
    assert importer.can_import(corrupt_file) is False

    # 3. TagSpaces dict key branches (tagGroup, smart_rules, etc.)
    ts_dict = tmp_path / "ts_dict.json"
    ts_dict.write_text(json.dumps({"tagGroup": {}}), encoding="utf-8")
    assert importer.can_import(ts_dict) is True

    # 4. DropIt key exclusion -> False
    dropit_in_json = tmp_path / "dropit_exclusion.json"
    dropit_in_json.write_text(json.dumps({"Pattern": "*.pdf"}), encoding="utf-8")
    assert importer.can_import(dropit_in_json) is False

    # 5. List of dicts with smart rule or tag spaces keys
    ts_list = tmp_path / "ts_list.json"
    ts_list.write_text(json.dumps([{"name": "Rule", "color": "red"}]), encoding="utf-8")
    assert importer.can_import(ts_list) is True

    # 6. List of dicts with matchers/conditions
    ts_matchers = tmp_path / "ts_matchers.json"
    ts_matchers.write_text(
        json.dumps([{"title": "Rule", "matchers": []}]), encoding="utf-8"
    )
    assert importer.can_import(ts_matchers) is True

    # 7. List of DropIt items -> False
    dropit_list = tmp_path / "dropit_list.json"
    dropit_list.write_text(
        json.dumps([{"Pattern": "*.pdf", "Destination": "dest"}]), encoding="utf-8"
    )
    assert importer.can_import(dropit_list) is False


def test_tagspaces_importer_file_errors_empty_and_no_convertible_rules(tmp_path):
    """Verify TagSpacesRuleImporter handles missing files, empty files, and empty convertible data."""
    importer = TagSpacesRuleImporter()

    # 1. Non-existent file
    res1 = importer.parse_file(tmp_path / "nonexistent.json")
    assert any("File not found" in w for w in res1.warnings)

    # 2. Empty data ({})
    empty_file = tmp_path / "empty_ts.json"
    empty_file.write_text("{}", encoding="utf-8")
    res2 = importer.parse_file(empty_file)
    assert any("is empty" in w for w in res2.warnings)

    # 3. Valid JSON with no convertible tag groups or smart rules
    no_rules_file = tmp_path / "no_rules.json"
    no_rules_file.write_text(json.dumps({"tagGroups": []}), encoding="utf-8")
    res3 = importer.parse_file(no_rules_file)
    assert any(
        "No convertible TagSpaces tag groups or smart rules found" in w
        for w in res3.warnings
    )


def test_tagspaces_taxonomy_traversal_nested_structures(tmp_path):
    """Verify TagSpaces taxonomy traversal with dict/string raw_tags, raw_children, root title skipping, and missing targets."""
    importer = TagSpacesRuleImporter()

    ts_data = {
        "groups": [
            {
                "title": "root",  # root title skipped in path construction
                "tags": [
                    "root_tag",  # Tag at root level has empty target_dir -> warning
                    {"title": "dict_tag"},
                    {
                        "subgroups": [{"title": "SubGroup", "tags": ["sub_tag"]}]
                    },  # dict tag with subgroups
                ],
                "children": [
                    "string_child_tag",  # string child item
                    {
                        "title": "Projects",
                        "children": [{"name": "wildcard_tag*"}],
                    },
                ],
            }
        ]
    }

    ts_file = tmp_path / "taxonomy.json"
    ts_file.write_text(json.dumps(ts_data), encoding="utf-8")

    res = importer.parse_file(ts_file)

    # Root level tag without target folder generates warning
    assert any(
        "Tag 'root_tag' in group has no target directory" in w for w in res.warnings
    )

    # Nested sub_tag -> target_dir "SubGroup"
    assert res.keyword_rules.get("sub_tag") == "SubGroup"

    # Wildcard tag -> pattern policy under "Projects"
    wildcard_policies = [p for p in res.policies if p["expression"] == "wildcard_tag*"]
    assert len(wildcard_policies) == 1
    assert wildcard_policies[0]["target_path"] == "Projects"


def test_tagspaces_smart_rules_actions_and_conditions(tmp_path):
    """Verify TagSpaces smart rules parsing for script actions, action dict targets, and string/extension condition matchers."""
    importer = TagSpacesRuleImporter()

    ts_smart_data = [
        {
            "name": "ActionTargetRule",
            "actions": [{"target": "Smart/ActionTarget"}],
            "conditions": "string_condition",
        },
        {
            "name": "TopLevelScriptRule",
            "actions": [{"type": "script", "command": "python execute.py"}],
            "destination": "Smart/ScriptTarget",
            "conditions": [
                {"type": "ext", "val": "pdf"},
                {"type": "extension", "val": ".docx"},
                {"type": "name", "val": "   "},  # empty condition value skipped
            ],
        },
        {
            "name": "NoTargetSmartRule",
            "conditions": ["test"],
        },
    ]

    ts_file = tmp_path / "smart_rules_test.json"
    ts_file.write_text(json.dumps(ts_smart_data), encoding="utf-8")

    res = importer.parse_file(ts_file)

    # ActionTargetRule keyword rule
    assert res.keyword_rules.get("string_condition") == "Smart/ActionTarget"

    # TopLevelScriptRule script detection
    assert any("command/script execution" in w for w in res.warnings)

    # Multi-clause extension matchers combined into one compound 'all' PolicyRule
    assert len(res.policies) == 1
    assert res.policies[0]["match_mode"] == "all"
    assert res.policies[0]["conditions"] == [
        {"field": "extension", "operator": "equals", "value": "pdf"},
        {"field": "extension", "operator": "equals", "value": "docx"},
    ]

    # NoTargetSmartRule missing target directory
    assert any("has no target directory" in w for w in res.warnings)


def test_get_rule_importer_fallback_extensions_and_unsupported():
    """Verify get_rule_importer fallback extension logic when can_import returns False."""
    from unittest.mock import patch

    # Mock can_import to return False so fallback extension checks are exercised
    with (
        patch.object(TagSpacesRuleImporter, "can_import", return_value=False),
        patch.object(HazelRuleImporter, "can_import", return_value=False),
        patch.object(DropItRuleImporter, "can_import", return_value=False),
    ):
        imp1 = get_rule_importer("nonexistent_taggroup.json")
        assert isinstance(imp1, TagSpacesRuleImporter)

        imp2 = get_rule_importer("nonexistent.hazelrules")
        assert isinstance(imp2, HazelRuleImporter)

        imp3 = get_rule_importer("nonexistent.dropit")
        assert isinstance(imp3, DropItRuleImporter)

    # Test unsupported extension raises ValueError
    with pytest.raises(ValueError, match="Unsupported rule file format"):
        get_rule_importer("unsupported_format.xyz123")


def test_rule_importers_coverage_gaps(tmp_path):
    """Verify abstract methods, single item XML, tagspaces data detection edge cases, and string/dict action forms."""

    # 1. BaseRuleImporter abstract methods
    class DummyImporter(BaseRuleImporter):
        def parse_file(self, file_path):
            return super().parse_file(file_path)

        def can_import(self, file_path):
            return super().can_import(file_path)

    dummy = DummyImporter()
    dummy.parse_file("f")
    dummy.can_import("f")

    # 2. DropIt XML single element without child tags matching association/rule/item
    xml_single = tmp_path / "single_root.xml"
    xml_single.write_text(
        '<?xml version="1.0"?><Association><Name>RootAssoc</Name><Destination>Target/Folder</Destination><Pattern>*.pdf</Pattern></Association>',
        encoding="utf-8",
    )
    res_xml = DropItRuleImporter().parse_file(xml_single)
    assert len(res_xml.policies) == 1

    # 3. TagSpaces data detection and group extraction edge cases
    ts_importer = TagSpacesRuleImporter()
    assert ts_importer._is_tagspaces_data([]) is False
    assert (
        ts_importer._is_tagspaces_data({"title": "Taxonomy", "subgroups": []}) is True
    )
    assert ts_importer._is_tagspaces_data([{"title": "G1", "isSmart": True}]) is True
    assert ts_importer._is_tagspaces_data("invalid_type") is False

    # 4. Single Hazel dict rule
    single_hazel = tmp_path / "single_hazel.hazelrules"
    with open(single_hazel, "wb") as f:
        plistlib.dump({"NSRuleName": "SingleRule", "DestinationPath": "Single/Dest"}, f)
    res_hazel = HazelRuleImporter().parse_file(single_hazel)
    assert res_hazel.keyword_rules.get("singlerule") == "Single/Dest"

    # 5. TagSpaces raw_tags/raw_children as string or dict, empty tags, actions string/dict, and smart rule wildcard matchers
    ts_data = {
        "title": "StandaloneGroup",
        "tags": "single_string_tag",
        "children": {
            "title": "SubFolder",
            "tags": [{"title": "tag_in_dict"}, {"title": "   "}],  # empty tag_clean
        },
        "smartRules": [
            {
                "title": "SmartRuleStringAction",
                "destination": "Smart/TargetFolder",
                "actions": "move",  # string action
                "conditions": [
                    "*.png",
                    "   ",
                ],  # wildcard condition and empty condition
            }
        ],
    }
    ts_file = tmp_path / "ts_gaps.json"
    ts_file.write_text(json.dumps(ts_data), encoding="utf-8")

    res_ts = ts_importer.parse_file(ts_file)
    assert res_ts.keyword_rules.get("single_string_tag") == "StandaloneGroup"
    assert res_ts.keyword_rules.get("tag_in_dict") == "StandaloneGroup/SubFolder"
    png_policies = [p for p in res_ts.policies if p["expression"] == "*.png"]
    assert len(png_policies) == 1


def test_normalize_imported_target_path_conversions_and_rejections():
    """Verify exported absolute paths normalize safely and unsafe paths are rejected with clear reasons."""
    from app.core.rule_importers import normalize_imported_target_path

    # Valid relative paths remain unchanged with was_converted=False
    assert normalize_imported_target_path("Financial/Invoices") == (
        "Financial/Invoices",
        False,
        None,
    )
    assert normalize_imported_target_path("Work\\Taxes\\2025") == (
        "Work/Taxes/2025",
        False,
        None,
    )

    # Exported absolute / home / UNC / env / file:// paths convert with was_converted=True
    converted_cases = [
        ("/Users/alice/Documents/Taxes/2025", "Documents/Taxes/2025"),
        ("/home/bob/Downloads/Sorted", "Downloads/Sorted"),
        ("/Volumes/Macintosh HD/Archive/Legal", "Archive/Legal"),
        ("/mnt/nas/Shared/Receipts", "Shared/Receipts"),
        ("/Sorted/Invoices", "Sorted/Invoices"),
        ("C:\\Users\\Alice\\Documents\\Invoices", "Documents/Invoices"),
        ("D:\\Archive\\2025\\Q1", "Archive/2025/Q1"),
        ("\\\\nas-server\\accounting\\Invoices\\2025", "Invoices/2025"),
        ("~/Documents/Medical", "Documents/Medical"),
        ("%USERPROFILE%\\Documents\\Contracts", "Documents/Contracts"),
        ("%Desktop%\\QuickSort", "Desktop/QuickSort"),
        ("file:///Users/alice/Taxes%202025/Returns", "Taxes 2025/Returns"),
        ("file:///C:/Users/Alice/Finance/Bills", "Finance/Bills"),
    ]
    for raw, expected in converted_cases:
        norm, was_converted, err = normalize_imported_target_path(raw)
        assert err is None, f"Unexpected error for {raw}: {err}"
        assert norm == expected
        assert was_converted is True

    # Unsafe paths that cannot become a safe relative folder are rejected
    unsafe_cases = [
        "/",
        "C:\\",
        "D:/",
        "~",
        "~/",
        "/Users/alice",
        "C:\\Users\\Alice",
        "/Volumes/BackupDrive",
        "\\\\nas-server\\accounting",
        "%USERPROFILE%",
        "../OutsideWorkspace",
        "/Users/alice/Documents/../../etc/passwd",
        "Invoices/CON/2025",
        "NUL",
        "Bad:Folder*Name",
        "Control\x00Char",
        "file:///Users/alice/Bad%00Char",
    ]
    for raw in unsafe_cases:
        norm, was_converted, err = normalize_imported_target_path(raw)
        assert norm == "", f"Expected {raw!r} to be rejected, got {norm!r}"
        assert was_converted is False
        assert err is not None and len(err) > 0


def test_hazel_importer_normalizes_paths_filters_clauses_and_maps_unarchive(tmp_path):
    """Verify Hazel importer converts absolute paths, skips unsafe paths/clauses/copy, and maps unarchive."""
    hazel_data = {
        "Rules": [
            {
                "NSRuleName": "Absolute Invoice Move",
                "NSRuleConditions": [
                    {"target": "Name", "operator": "contains", "value": "invoice"},
                    {"target": "Size", "operator": "greater than", "value": "1048576"},
                    {
                        "target": "Date Added",
                        "operator": "is after",
                        "value": "2025-01-01",
                    },
                    {
                        "target": "Name",
                        "operator": "does not contain",
                        "value": "draft",
                    },
                ],
                "NSRuleActions": [
                    {
                        "NSRuleActionType": "NSRuleActionMove",
                        "DestinationPath": "/Users/alice/Documents/Invoices",
                    }
                ],
            },
            {
                "NSRuleName": "Pure Size Rule",
                "NSRuleConditions": [
                    {"target": "Size", "operator": ">", "value": "50MB"},
                ],
                "NSRuleActions": [{"DestinationPath": "LargeFiles"}],
            },
            {
                "NSRuleName": "Negated Mode Rule",
                "NSRuleConditionMode": "none",
                "NSRuleConditions": [
                    {"target": "Name", "operator": "contains", "value": "secret"},
                ],
                "NSRuleActions": [{"DestinationPath": "NonSecret"}],
            },
            {
                "NSRuleName": "Copy Backup Rule",
                "NSRuleConditions": [
                    {"target": "Extension", "operator": "is", "value": "pdf"},
                ],
                "NSRuleActions": [
                    {
                        "NSRuleActionType": "NSRuleActionCopy",
                        "DestinationPath": "Backups/PDFs",
                    }
                ],
            },
            {
                "NSRuleName": "Unsafe Root Destination",
                "NSRuleConditions": [
                    {"target": "Name", "operator": "contains", "value": "rootfile"},
                ],
                "NSRuleActions": [{"DestinationPath": "/"}],
            },
            {
                "NSRuleName": "Unpack Archives",
                "NSRuleConditions": [
                    {"target": "Extension", "operator": "is", "value": "zip"},
                ],
                "NSRuleActions": [
                    {
                        "NSRuleActionType": "NSRuleActionUnarchive",
                        "DestinationPath": "/Users/alice/Downloads/Unpacked",
                    }
                ],
            },
        ]
    }
    plist_file = tmp_path / "complex.hazelrules"
    with open(plist_file, "wb") as f:
        plistlib.dump(hazel_data, f)

    res = HazelRuleImporter().parse_file(plist_file)

    # 1. Rule containing unsupported Size/Date filters fails closed instead of emitting 'invoice' catch-all!
    assert res.keyword_rules == {}
    assert "draft" not in res.keyword_rules
    assert "1048576" not in res.keyword_rules
    assert "50mb" not in res.keyword_rules
    assert "secret" not in res.keyword_rules
    assert "rootfile" not in res.keyword_rules
    assert "pure size rule" not in res.keyword_rules

    # 2. Single-condition Pure Size Rule, 'none' mode compound NOR policy, and Unarchive rule mapped; Copy PDF rule skipped!
    assert len(res.policies) == 3
    by_target = {p["target_path"]: p for p in res.policies}

    size_pol = by_target["LargeFiles"]
    assert size_pol["type"] == "size"
    assert size_pol["expression"] == "> 50MB"

    none_pol = by_target["NonSecret"]
    assert none_pol["match_mode"] == "none"
    assert none_pol["conditions"] == [
        {"field": "name", "operator": "contains", "value": "secret"}
    ]

    pol = by_target["Downloads/Unpacked"]
    assert pol["type"] == "unarchive"
    assert pol["action"] == "unarchive"
    assert pol["expression"] == "*.zip"
    assert pol["target_path"] == "Downloads/Unpacked"

    # 3. Warnings emitted for path conversion, fail-closed unsupported date filter, copy, and unsafe root path
    joined_warnings = "\n".join(res.warnings)
    assert "converted destination path" in joined_warnings.lower()
    assert "date added" in joined_warnings.lower()
    assert "copy" in joined_warnings.lower()
    assert "Unsafe Root Destination" in joined_warnings


def test_dropit_ini_xml_json_filtering_normalization_and_unarchive(tmp_path):
    """Verify DropIt INI/XML/JSON normalize paths, filter negated/size/date/copy clauses, and map Extract to unarchive."""
    ini_content = (
        "[DropIt]\n"
        "Profile = Enterprise Rules\n\n"
        "[Association_1]\n"
        "Name = Invoices With Exclusions\n"
        "Rules = *.pdf;!*draft*;>10MB;<30d\n"
        "Exclude = *temp*\n"
        "Size = >1024\n"
        "DateModified = <2025-01-01\n"
        "Action = Move\n"
        "Destination = C:\\Users\\Alice\\Finance\\PDFs\n\n"
        "[Association_2]\n"
        "Name = Copy Rule\n"
        "Rules = *.docx\n"
        "Action = Copy\n"
        "Destination = C:\\Users\\Alice\\Backups\\Docs\n\n"
        "[Association_3]\n"
        "Name = Extract Archives\n"
        "Rules = *.tar.gz;archive_bundle\n"
        "Action = Extract\n"
        "Destination = \\\\fileserver\\shared\\Archives\\Extracted\n\n"
        "[Association_4]\n"
        "Name = Unsafe Traversal\n"
        "Rules = *.csv\n"
        "Action = Move\n"
        "Destination = ..\\..\\escaped\n"
    )
    ini_file = tmp_path / "profile.ini"
    ini_file.write_text(ini_content, encoding="utf-8")

    importer = get_rule_importer(ini_file)
    assert isinstance(importer, DropItRuleImporter)
    res = importer.parse_file(ini_file)

    # No bogus keyword move rules created for copy/negated/size/date/unsafe rules
    assert res.keyword_rules == {}

    # Association_1 fails closed due to unsupported Size/DateModified filters (no *.pdf catch-all emitted!)
    by_expr = {p["expression"]: p for p in res.policies}
    assert set(by_expr.keys()) == {"*.tar.gz", "archive_bundle"}

    assert by_expr["*.tar.gz"]["type"] == "unarchive"
    assert by_expr["*.tar.gz"]["action"] == "unarchive"
    assert by_expr["*.tar.gz"]["target_path"] == "Archives/Extracted"

    assert by_expr["archive_bundle"]["type"] == "unarchive"
    assert by_expr["archive_bundle"]["action"] == "unarchive"
    assert by_expr["archive_bundle"]["target_path"] == "Archives/Extracted"

    joined_warnings = "\n".join(res.warnings)
    assert "converted destination path" in joined_warnings.lower()
    assert "Copy" in joined_warnings
    assert "size" in joined_warnings.lower() or "date" in joined_warnings.lower()
    assert "traversal" in joined_warnings.lower()


def test_import_disabled_staging_and_disabled_conflict_detection(tmp_path):
    """Verify merge_into_settings(import_disabled=True) stages new rules disabled and detects disabled keyword conflicts."""
    settings = AppSettings(filepath=str(tmp_path / "settings_disabled.json"))
    settings.KEYWORD_RULES = {"active_kw": "Existing/Active"}
    settings.DISABLED_KEYWORD_RULES = {"staged_kw": "Existing/Staged"}
    settings.POLICIES = [
        {
            "type": "pattern",
            "expression": "*.xlsx",
            "target_path": "Existing/Sheets",
            "priority": 80,
            "enabled": True,
        }
    ]

    import_res = ImportResult(
        keyword_rules={
            "active_kw": "Imported/Active",
            "staged_kw": "Imported/Staged",
            "brand_new": "Imported/NewFolder",
        },
        policies=[
            {
                "type": "pattern",
                "expression": "*.xlsx",
                "target_path": "Imported/Sheets",
                "priority": 75,
            },
            {
                "type": "unarchive",
                "expression": "*.zip",
                "target_path": "Imported/Unpacked",
                "action": "unarchive",
                "priority": 85,
            },
        ],
    )

    conflicts = RuleConflictAnalyzer.analyze(import_res, settings)
    conflict_ids = {c.identifier for c in conflicts}
    assert conflict_ids == {"active_kw", "staged_kw", "*.xlsx (pattern)"}

    import_res.merge_into_settings(
        settings,
        resolutions={
            "active_kw": "keep_existing",
            "staged_kw": "overwrite",
            "*.xlsx (pattern)": "overwrite",
        },
        import_disabled=True,
    )

    # Existing active rule kept; existing disabled rule updated in DISABLED_KEYWORD_RULES; brand-new rule staged disabled!
    assert settings.KEYWORD_RULES == {"active_kw": "Existing/Active"}
    assert settings.DISABLED_KEYWORD_RULES == {
        "staged_kw": "Imported/Staged",
        "brand_new": "Imported/NewFolder",
    }

    # Overwritten existing active policy keeps its existing enabled state (True); brand-new unarchive policy staged enabled=False
    xlsx_pol = next(p for p in settings.POLICIES if p["expression"] == "*.xlsx")
    assert xlsx_pol["target_path"] == "Imported/Sheets"
    assert xlsx_pol.get("enabled", True) is True

    zip_pol = next(p for p in settings.POLICIES if p["expression"] == "*.zip")
    assert zip_pol["target_path"] == "Imported/Unpacked"
    assert zip_pol["action"] == "unarchive"
    assert zip_pol["enabled"] is False


def test_dropit_wildcard_delete_and_relative_age_fail_closed(tmp_path):
    """Verify DropIt Rules=* with Action=Delete and relative age phrases fail closed."""
    ini_content = """[DropIt]
Profile = Legacy Unsafe Export
Version = 8.5

[Association_1]
Name = Duplicate Trash
Rules = *
Action = Delete
Destination =

[Association_2]
Name = Stale Archive
Rules = older than 30d
Action = Move
Destination = Archive/Old

[Association_3]
Name = Recent Window
Rules = in the last 14 days
Action = Move
Destination = Recent/Files

[Association_4]
Name = Safe Invoice
Rules = invoice
Action = Move
Destination = Finance/Invoices
"""
    ini_file = tmp_path / "unsafe_dropit.ini"
    ini_file.write_text(ini_content, encoding="utf-8")

    res = DropItRuleImporter().parse_file(ini_file)
    assert res.keyword_rules == {"invoice": "Finance/Invoices"}
    assert res.policies == []
    assert len(res.unsupported) == 3
    assert any("wildcard" in w.lower() for w in res.warnings)
    assert any("older than 30d" in w.lower() for w in res.warnings)
    assert any("in the last 14 days" in w.lower() for w in res.warnings)


def test_external_hazel_and_dropit_without_sortify_meta_keep_defaults(tmp_path):
    """Verify external Hazel/DropIt files without Sortify* metadata default to priority=75 and halting=False."""
    hazel_file = tmp_path / "external.hazelrules"
    plist_data = {
        "Rules": [
            {
                "NSRuleName": "PDFs",
                "NSRuleIsEnabled": True,
                "NSRuleConditions": [
                    {"target": "Extension", "operator": "is", "value": "pdf"}
                ],
                "NSRuleActions": [
                    {
                        "NSRuleActionType": "NSRuleActionMove",
                        "DestinationPath": "Documents/PDFs",
                    }
                ],
            }
        ]
    }
    with open(hazel_file, "wb") as f:
        plistlib.dump(plist_data, f)

    res_hz = HazelRuleImporter().parse_file(hazel_file)
    assert len(res_hz.policies) == 1
    assert res_hz.policies[0]["priority"] == 75
    assert res_hz.policies[0]["halting"] is False

    ini_file = tmp_path / "external.ini"
    ini_file.write_text(
        "[DropIt]\nProfile = External\n\n[Association_1]\nName = Logs\nRules = *.log\nAction = Move\nDestination = Logs/Archive\n",
        encoding="utf-8",
    )
    res_di = DropItRuleImporter().parse_file(ini_file)
    assert len(res_di.policies) == 1
    assert res_di.policies[0]["priority"] == 75
    assert res_di.policies[0]["halting"] is False


def test_conflict_analyzer_detects_learned_disabled_learned_and_extension_collisions(
    tmp_path,
):
    """Verify RuleConflictAnalyzer detects collisions against LEARNED_RULES, DISABLED_LEARNED_RULES, and EXTENSION_CATEGORIES."""
    settings = AppSettings(filepath=str(tmp_path / "conflict_stores.json"))
    settings.LEARNED_RULES = {"tax_statement": "Finance/Taxes"}
    settings.DISABLED_LEARNED_RULES = {"legacy_memo": "Archive/Memos"}
    settings.EXTENSION_CATEGORIES = {"Documents/PDFs": [".pdf", ".xps"]}

    import_res = ImportResult(
        keyword_rules={
            "tax_statement": "Other/Taxes",
            "legacy_memo": "Other/Memos",
        },
        learned_rules={"tax_statement": "Imported/Taxes"},
        extension_categories={"Imported/Docs": [".pdf"]},
        policies=[
            {
                "type": "pattern",
                "expression": "*.xps",
                "target_path": "Imported/XPS",
                "priority": 75,
            }
        ],
    )

    conflicts = RuleConflictAnalyzer.analyze(import_res, settings)
    pairs = {
        (c.rule_type, c.identifier, c.existing_target, c.imported_target)
        for c in conflicts
    }
    assert ("keyword", "tax_statement", "Finance/Taxes", "Other/Taxes") in pairs
    assert ("keyword", "legacy_memo", "Archive/Memos", "Other/Memos") in pairs
    assert ("learned", "tax_statement", "Finance/Taxes", "Imported/Taxes") in pairs
    assert ("extension", ".pdf", "Documents/PDFs", "Imported/Docs") in pairs
    assert ("policy", "*.xps (pattern)", "Documents/PDFs", "Imported/XPS") in pairs


def test_merge_learned_rule_resolutions_case_insensitive_and_keyword_collisions(
    tmp_path,
):
    """Verify learned rule merge honors per-rule resolutions, case-insensitive lookup, and keyword collisions."""
    # 1. Overwrite existing active & disabled learned rules with different letter case under default keep_existing
    settings = AppSettings(filepath=str(tmp_path / "learned_overwrite.json"))
    settings.LEARNED_RULES = {"Invoice": "Existing/Invoices"}
    settings.DISABLED_LEARNED_RULES = {"LegacyMemo": "Existing/Memos"}

    import_res = ImportResult(
        learned_rules={
            "INVOICE": "Imported/Invoices",
            "legacymemo": "Imported/Memos",
        },
        preserve_states=True,
    )
    import_res.merge_into_settings(
        settings,
        resolutions={"invoice": "overwrite", "legacymemo": "overwrite"},
        default_strategy="keep_existing",
        import_disabled=False,
    )
    assert settings.LEARNED_RULES == {
        "Invoice": "Imported/Invoices",
        "LegacyMemo": "Imported/Memos",
    }
    assert settings.DISABLED_LEARNED_RULES == {}

    # 2. keep_existing and skip_conflicting preserve existing learned rules even when default_strategy='overwrite'
    settings_keep = AppSettings(filepath=str(tmp_path / "learned_keep.json"))
    settings_keep.LEARNED_RULES = {"Invoice": "Existing/Invoices"}
    settings_keep.DISABLED_LEARNED_RULES = {"Receipt": "Existing/Receipts"}

    import_keep = ImportResult(
        learned_rules={
            "invoice": "Imported/Invoices",
            "receipt": "Imported/Receipts",
            "statement": "Imported/Statements",
        },
        preserve_states=True,
    )
    import_keep.merge_into_settings(
        settings_keep,
        resolutions={
            "invoice": "keep_existing",
            "receipt": "skip_conflicting",
        },
        default_strategy="overwrite",
        import_disabled=False,
    )
    assert settings_keep.LEARNED_RULES == {
        "Invoice": "Existing/Invoices",
        "statement": "Imported/Statements",
    }
    assert settings_keep.DISABLED_LEARNED_RULES == {"Receipt": "Existing/Receipts"}

    # 3. Learned rule colliding with existing KEYWORD_RULES or DISABLED_KEYWORD_RULES
    settings_kw = AppSettings(filepath=str(tmp_path / "learned_vs_kw.json"))
    settings_kw.KEYWORD_RULES = {"TaxForm": "Finance/Taxes"}
    settings_kw.DISABLED_KEYWORD_RULES = {"OldNote": "Archive/Notes"}

    import_kw_coll = ImportResult(
        learned_rules={
            "taxform": "Imported/Taxes",
            "oldnote": "Imported/Notes",
        },
        preserve_states=True,
    )
    import_kw_coll.merge_into_settings(
        settings_kw,
        resolutions={
            "taxform": "keep_existing",
            "oldnote": "skip_conflicting",
        },
        default_strategy="overwrite",
        import_disabled=False,
    )
    assert settings_kw.LEARNED_RULES == {}
    assert settings_kw.DISABLED_LEARNED_RULES == {}

    # Overwrite explicitly allows inserting the colliding learned rule
    import_kw_coll.merge_into_settings(
        settings_kw,
        resolutions={"taxform": "overwrite"},
        default_strategy="keep_existing",
        import_disabled=False,
    )
    assert settings_kw.LEARNED_RULES == {"taxform": "Imported/Taxes"}
    assert "oldnote" not in settings_kw.LEARNED_RULES


def test_merge_extension_categories_per_extension_resolutions_and_dual_shapes(tmp_path):
    """Verify extension category merges resolve per normalized extension across active/disabled and both dict shapes."""
    # 1. keep_existing / skip_conflicting omit conflicting .pdf while still adding non-conflicting .epub
    settings_keep = AppSettings(filepath=str(tmp_path / "ext_keep.json"))
    settings_keep.EXTENSION_CATEGORIES = {"Documents": [".pdf"]}

    import_keep = ImportResult(
        extension_categories={"Archive": [".pdf", ".epub"]},
        preserve_states=True,
    )
    import_keep.merge_into_settings(
        settings_keep,
        resolutions={".pdf": "keep_existing"},
        default_strategy="overwrite",
        import_disabled=False,
    )
    assert settings_keep.EXTENSION_CATEGORIES == {
        "Documents": [".pdf"],
        "Archive": [".epub"],
    }

    # Also test skip_conflicting with default_strategy='overwrite'
    settings_skip = AppSettings(filepath=str(tmp_path / "ext_skip.json"))
    settings_skip.EXTENSION_CATEGORIES = {"Documents": [".pdf"]}
    import_keep.merge_into_settings(
        settings_skip,
        resolutions={".pdf": "skip_conflicting"},
        default_strategy="overwrite",
        import_disabled=False,
    )
    assert settings_skip.EXTENSION_CATEGORIES == {
        "Documents": [".pdf"],
        "Archive": [".epub"],
    }

    # 2. overwrite moves .pdf to Archive and removes empty Documents category
    settings_ov = AppSettings(filepath=str(tmp_path / "ext_overwrite.json"))
    settings_ov.EXTENSION_CATEGORIES = {"Documents": [".pdf"]}

    import_ov = ImportResult(
        extension_categories={"Archive": [".pdf"]},
        preserve_states=True,
    )
    import_ov.merge_into_settings(
        settings_ov,
        resolutions={".pdf": "overwrite"},
        default_strategy="keep_existing",
        import_disabled=False,
    )
    assert settings_ov.EXTENSION_CATEGORIES == {"Archive": [".pdf"]}

    # 3. overwrite removes only the conflicting extension when prior category has other extensions,
    # and removes from DISABLED_EXTENSION_CATEGORIES when conflicting with a disabled entry
    settings_partial = AppSettings(filepath=str(tmp_path / "ext_partial.json"))
    settings_partial.EXTENSION_CATEGORIES = {"Documents": [".pdf", ".docx"]}
    settings_partial.DISABLED_EXTENSION_CATEGORIES = {"OldBooks": [".mobi"]}

    import_partial = ImportResult(
        extension_categories={"Archive": [".PDF", ".mobi"]},
        preserve_states=True,
    )
    import_partial.merge_into_settings(
        settings_partial,
        resolutions={".pdf": "overwrite", ".mobi": "overwrite"},
        default_strategy="keep_existing",
        import_disabled=False,
    )
    assert settings_partial.EXTENSION_CATEGORIES == {
        "Documents": [".docx"],
        "Archive": [".PDF", ".mobi"],
    }
    assert settings_partial.DISABLED_EXTENSION_CATEGORIES == {}

    # 4. Dual shapes: {'.ext': 'Folder'} <-> {'Folder': ['.ext']}
    settings_dual = AppSettings(filepath=str(tmp_path / "ext_dual.json"))
    settings_dual.EXTENSION_CATEGORIES = {".pdf": "Documents", "Images": [".png"]}
    settings_dual.DISABLED_EXTENSION_CATEGORIES = {".svg": "OldVectors"}

    import_dual = ImportResult(
        extension_categories={
            "Archive": [".pdf", ".epub"],
            ".png": "Photos",
            ".svg": "Vectors",
        },
        preserve_states=True,
    )
    import_dual.merge_into_settings(
        settings_dual,
        resolutions={
            ".pdf": "overwrite",
            ".png": "keep_existing",
            ".svg": "overwrite",
        },
        default_strategy="keep_existing",
        import_disabled=False,
    )
    assert settings_dual.EXTENSION_CATEGORIES == {
        "Images": [".png"],
        "Archive": [".pdf", ".epub"],
        ".svg": "Vectors",
    }
    assert settings_dual.DISABLED_EXTENSION_CATEGORIES == {}


def test_conflict_resolution_key_normalization():
    """Verify conflict_resolution_key builds normalized composite keys."""
    from app.core.rule_importers import conflict_resolution_key

    assert (
        conflict_resolution_key("Keyword", " Tax_Statement ") == "keyword:tax_statement"
    )
    assert (
        conflict_resolution_key("learned", "tax_statement") == "learned:tax_statement"
    )
    assert (
        conflict_resolution_key("POLICY", "*.XPS (pattern)") == "policy:*.xps (pattern)"
    )
    assert conflict_resolution_key("extension", ".PDF") == "extension:.pdf"


def test_cross_type_keyword_collision_with_learned_rules_honors_resolutions(tmp_path):
    """Keyword rules colliding with LEARNED_RULES or DISABLED_LEARNED_RULES honor keep_existing, skip_conflicting, and overwrite."""
    from app.core.rule_importers import conflict_resolution_key

    # 1. keep_existing and skip_conflicting prevent silent insertion even when default_strategy='overwrite'
    settings = AppSettings(filepath=str(tmp_path / "kw_vs_learned.json"))
    settings.LEARNED_RULES = {"tax_statement": "Finance/Taxes"}
    settings.DISABLED_LEARNED_RULES = {"legacy_memo": "Archive/Memos"}

    import_res = ImportResult(
        keyword_rules={
            "tax_statement": "Other/Taxes",
            "legacy_memo": "Other/Memos",
            "fresh_kw": "Inbox/Fresh",
        },
        preserve_states=True,
    )
    import_res.merge_into_settings(
        settings,
        resolutions={
            conflict_resolution_key("keyword", "tax_statement"): "keep_existing",
            conflict_resolution_key("keyword", "legacy_memo"): "skip_conflicting",
        },
        default_strategy="overwrite",
        import_disabled=False,
    )
    assert settings.KEYWORD_RULES == {"fresh_kw": "Inbox/Fresh"}
    assert settings.DISABLED_KEYWORD_RULES == {}

    # 2. overwrite explicitly inserts colliding keyword rules
    import_res.merge_into_settings(
        settings,
        resolutions={
            conflict_resolution_key("keyword", "tax_statement"): "overwrite",
            conflict_resolution_key("keyword", "legacy_memo"): "overwrite",
        },
        default_strategy="keep_existing",
        import_disabled=False,
    )
    assert settings.KEYWORD_RULES == {
        "fresh_kw": "Inbox/Fresh",
        "tax_statement": "Other/Taxes",
        "legacy_memo": "Other/Memos",
    }


def test_cross_type_policy_collision_with_extension_categories_honors_resolutions(
    tmp_path,
):
    """*.ext pattern policies colliding with EXTENSION_CATEGORIES or DISABLED_EXTENSION_CATEGORIES honor resolutions."""
    from app.core.rule_importers import conflict_resolution_key

    settings = AppSettings(filepath=str(tmp_path / "pol_vs_ext.json"))
    settings.EXTENSION_CATEGORIES = {"Documents/PDFs": [".xps"]}
    settings.DISABLED_EXTENSION_CATEGORIES = {"OldBooks": [".mobi"]}

    import_res = ImportResult(
        policies=[
            {
                "type": "pattern",
                "expression": "*.xps",
                "target_path": "Imported/XPS",
                "priority": 75,
            },
            {
                "type": "pattern",
                "expression": "*.mobi",
                "target_path": "Imported/Books",
                "priority": 75,
            },
            {
                "type": "pattern",
                "expression": "*.log",
                "target_path": "Logs",
                "priority": 70,
            },
        ],
        preserve_states=True,
    )

    # 1. keep_existing and skip_conflicting prevent silent policy append
    import_res.merge_into_settings(
        settings,
        resolutions={
            conflict_resolution_key("policy", "*.xps (pattern)"): "keep_existing",
            conflict_resolution_key("policy", "*.mobi (pattern)"): "skip_conflicting",
        },
        default_strategy="overwrite",
        import_disabled=False,
    )
    exprs = [p.get("expression") for p in settings.POLICIES]
    assert "*.xps" not in exprs
    assert "*.mobi" not in exprs
    assert "*.log" in exprs

    # 2. overwrite appends the colliding policy
    import_res.merge_into_settings(
        settings,
        resolutions={
            conflict_resolution_key("policy", "*.xps (pattern)"): "overwrite",
            conflict_resolution_key("policy", "*.mobi (pattern)"): "keep_existing",
        },
        default_strategy="keep_existing",
        import_disabled=False,
    )
    exprs_after = [p.get("expression") for p in settings.POLICIES]
    assert "*.xps" in exprs_after
    assert "*.mobi" not in exprs_after


def test_composite_key_independent_resolutions_and_bare_key_fallback(tmp_path):
    """Same-identifier keyword and learned conflicts resolve independently via composite keys, with bare-key fallback."""
    from app.core.rule_importers import conflict_resolution_key

    settings = AppSettings(filepath=str(tmp_path / "composite_keys.json"))
    settings.LEARNED_RULES = {"tax_statement": "Finance/Taxes"}

    import_res = ImportResult(
        keyword_rules={"tax_statement": "Other/Taxes"},
        learned_rules={"tax_statement": "Imported/Taxes"},
        preserve_states=True,
    )

    # Composite keys: keep keyword skipped, overwrite learned; composite takes precedence over bare fallback
    import_res.merge_into_settings(
        settings,
        resolutions={
            "tax_statement": "overwrite",
            conflict_resolution_key("keyword", "tax_statement"): "keep_existing",
            conflict_resolution_key("learned", "tax_statement"): "overwrite",
        },
        default_strategy="keep_existing",
        import_disabled=False,
    )
    assert "tax_statement" not in settings.KEYWORD_RULES
    assert settings.LEARNED_RULES["tax_statement"] == "Imported/Taxes"

    # Backward compatibility: bare identifier alone applies when composite key is absent
    settings_bare = AppSettings(filepath=str(tmp_path / "bare_fallback.json"))
    settings_bare.LEARNED_RULES = {"tax_statement": "Finance/Taxes"}
    import_res.merge_into_settings(
        settings_bare,
        resolutions={"tax_statement": "overwrite"},
        default_strategy="keep_existing",
        import_disabled=False,
    )
    assert settings_bare.KEYWORD_RULES["tax_statement"] == "Other/Taxes"
    assert settings_bare.LEARNED_RULES["tax_statement"] == "Imported/Taxes"


def test_organize_rule_importer_supported_filters_and_actions(tmp_path):
    """Verify OrganizeRuleImporter parses .yaml and .yml rules into keywords and policies."""
    from app.core.rule_importers import OrganizeRuleImporter, get_rule_importer

    yaml_cfg = tmp_path / "config.yaml"
    yaml_cfg.write_text(
        """
rules:
  - name: "Move invoices"
    locations: ~/Downloads
    filters:
      - name: invoice
    actions:
      - move: ~/Documents/Finance/Invoices/

  - name: "Archive PDFs and DOCX"
    filters:
      - extension:
          - pdf
          - docx
      - not name:
          startswith: "DRAFT_"
    actions:
      - move:
          dest: "Docs/Office"

  - name: "Regex and content matching"
    filter_mode: all
    filters:
      - regex: "^INV-[0-9]{4}"
      - filecontent: "CONFIDENTIAL"
    actions:
      - move: "Finance/Restricted"

  - name: "Trash temp files"
    filters:
      - extension: tmp
    actions:
      - trash
""",
        encoding="utf-8",
    )

    importer = get_rule_importer(yaml_cfg)
    assert isinstance(importer, OrganizeRuleImporter)
    assert importer.can_import(yaml_cfg) is True

    res = importer.parse_file(yaml_cfg)
    assert res.source_format == "Organize YAML"
    from app.core.rule_scopes import normalize_folder_scope_key

    downloads_scope = normalize_folder_scope_key("~/Downloads")
    assert "invoice" not in res.keyword_rules
    assert (
        res.folder_rule_scopes[downloads_scope]["KEYWORD_RULES"]["invoice"]
        == "Documents/Finance/Invoices"
    )
    assert len(res.policies) == 3

    office_pol = next(p for p in res.policies if p["target_path"] == "Docs/Office")
    assert office_pol["match_mode"] == "all"
    assert len(office_pol["conditions"]) == 2
    assert office_pol["conditions"][0]["match_mode"] == "any"
    assert office_pol["conditions"][1]["negate"] is True
    assert office_pol["conditions"][1]["operator"] == "starts_with"

    restricted_pol = next(
        p for p in res.policies if p["target_path"] == "Finance/Restricted"
    )
    assert restricted_pol["conditions"][0] == {
        "field": "name",
        "operator": "regex",
        "value": "^INV-[0-9]{4}",
    }
    assert restricted_pol["conditions"][1] == {
        "field": "content",
        "operator": "regex",
        "value": "CONFIDENTIAL",
    }

    trash_pol = next(p for p in res.policies if p.get("action") == "trash")
    assert trash_pol["target_path"] == ""
    assert trash_pol["conditions"] == [
        {"field": "extension", "operator": "equals", "value": ".tmp"}
    ]

    # Also verify .yml extension auto-detection
    yml_cfg = tmp_path / "rules.yml"
    yml_cfg.write_text(
        """
rules:
  - name: "Receipt rule"
    filters:
      - name:
          contains: receipt
    actions:
      - move: Finance/Receipts
""",
        encoding="utf-8",
    )
    yml_importer = get_rule_importer(yml_cfg)
    assert isinstance(yml_importer, OrganizeRuleImporter)
    yml_res = yml_importer.parse_file(yml_cfg)
    assert yml_res.keyword_rules == {"receipt": "Finance/Receipts"}


def test_organize_rule_importer_unsupported_features_and_safety(tmp_path):
    """Verify OrganizeRuleImporter uses yaml.safe_load, rejects unsafe paths, and warns on unsupported features."""
    from app.core.rule_importers import OrganizeRuleImporter, get_rule_importer

    # 1. Unsupported actions (shell, python), Jinja template, unsafe traversal path, unsupported filter
    cfg = tmp_path / "mixed.yaml"
    cfg.write_text(
        """
rules:
  - name: "Shell rule"
    filters:
      - extension: sh
    actions:
      - shell: "echo hello"

  - name: "Jinja move"
    filters:
      - extension: jpg
    actions:
      - move: "Photos/{{ created.year }}/"

  - name: "Traversal escape"
    filters:
      - extension: pdf
    actions:
      - move: "../../etc/passwd"

  - name: "Unsupported exif filter"
    filters:
      - exif:
          camera: Canon
    actions:
      - move: "Photos/Canon"
""",
        encoding="utf-8",
    )

    res = OrganizeRuleImporter().parse_file(cfg)
    assert res.keyword_rules == {}
    assert res.policies == []
    warnings_joined = "\n".join(res.warnings).lower()
    assert "shell" in warnings_joined
    assert "jinja" in warnings_joined
    assert "unsafe destination path" in warnings_joined
    assert "exif" in warnings_joined
    assert len(res.unsupported) >= 4

    # 2. Safe YAML loading rejects Python object deserialization tags cleanly
    unsafe_yaml = tmp_path / "unsafe.yaml"
    unsafe_yaml.write_text(
        "rules:\n  - !!python/object/apply:os.system ['echo pwned']\n",
        encoding="utf-8",
    )
    imp = get_rule_importer(unsafe_yaml)
    assert isinstance(imp, OrganizeRuleImporter)
    unsafe_res = imp.parse_file(unsafe_yaml)
    assert unsafe_res.keyword_rules == {}
    assert unsafe_res.policies == []
    assert any("Failed to parse Organize YAML" in w for w in unsafe_res.warnings)


def test_organize_rule_importer_location_scoping_and_unrepresentable_locations(
    tmp_path,
):
    """Verify location-scoped Organize rules are isolated to their source folder and unrepresentable scopes fail closed."""
    from app.core.policy_engine import PolicyEngine
    from app.core.rule_importers import OrganizeRuleImporter
    from app.core.rule_scopes import (
        normalize_folder_scope_key,
        resolve_scoped_settings,
    )

    source_dir = tmp_path / "inbox"
    other_dir = tmp_path / "other"
    second_dir = tmp_path / "desktop"
    source_dir.mkdir()
    other_dir.mkdir()
    second_dir.mkdir()

    cfg = tmp_path / "scoped.yaml"
    cfg.write_text(
        f"""
rules:
  - name: "Inbox invoices"
    locations: "{source_dir.as_posix()}"
    filters:
      - name: invoice
    actions:
      - move: "Finance/Invoices"

  - name: "Multi-location trash tmp"
    locations:
      - "{source_dir.as_posix()}"
      - path: "{second_dir.as_posix()}"
    filters:
      - extension: tmp
    actions:
      - trash

  - name: "Glob location unsupported"
    locations: "{source_dir.as_posix()}/*"
    filters:
      - extension: log
    actions:
      - trash

  - name: "Max depth unsupported"
    locations:
      - path: "{source_dir.as_posix()}"
        max_depth: 2
    filters:
      - extension: bak
    actions:
      - trash

  - name: "Subfolders unsupported"
    locations: "{source_dir.as_posix()}"
    subfolders: true
    filters:
      - extension: old
    actions:
      - trash

  - name: "Relative location unsupported"
    locations: "relative/folder"
    filters:
      - extension: csv
    actions:
      - move: "Data"

  - name: "Jinja location unsupported"
    locations: "{source_dir.as_posix()}/{{{{ today().year }}}}"
    filters:
      - extension: txt
    actions:
      - move: "Notes"
""",
        encoding="utf-8",
    )

    res = OrganizeRuleImporter().parse_file(cfg)
    assert res.keyword_rules == {}
    assert res.policies == []

    source_key = normalize_folder_scope_key(source_dir)
    second_key = normalize_folder_scope_key(second_dir)
    assert source_key in res.folder_rule_scopes
    assert second_key in res.folder_rule_scopes
    assert (
        res.folder_rule_scopes[source_key]["KEYWORD_RULES"]["invoice"]
        == "Finance/Invoices"
    )
    assert len(res.folder_rule_scopes[source_key]["POLICIES"]) == 1
    assert len(res.folder_rule_scopes[second_key]["POLICIES"]) == 1

    # Unrepresentable locations are skipped with explicit warnings and unsupported entries
    assert len(res.unsupported) == 5
    warnings_text = "\n".join(res.warnings).lower()
    assert "wildcards/globs" in warnings_text
    assert "max_depth" in warnings_text
    assert "subfolders" in warnings_text
    assert "relative location path" in warnings_text
    assert "jinja" in warnings_text

    # Merge into AppSettings and verify matching files outside source_dir are excluded
    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    res.merge_into_settings(
        settings, default_strategy="overwrite", import_disabled=False
    )

    scoped_inbox = resolve_scoped_settings(
        settings, source_dir, fallback_to_global=True
    )
    scoped_other = resolve_scoped_settings(settings, other_dir, fallback_to_global=True)

    assert scoped_inbox.KEYWORD_RULES.get("invoice") == "Finance/Invoices"
    assert "invoice" not in scoped_other.KEYWORD_RULES

    inbox_file = source_dir / "scratch.tmp"
    other_file = other_dir / "scratch.tmp"
    inbox_file.write_text("x", encoding="utf-8")
    other_file.write_text("x", encoding="utf-8")

    assert any(
        PolicyEngine.match_policy(
            p, str(inbox_file), "", None, abs_file_path=str(inbox_file)
        )
        for p in scoped_inbox.POLICIES
    )
    assert not any(
        PolicyEngine.match_policy(
            p, str(other_file), "", None, abs_file_path=str(other_file)
        )
        for p in scoped_other.POLICIES
    )


def test_organize_rule_importer_filter_mode_none_for_size_and_duplicate(tmp_path):
    """Verify filter_mode: none negates standalone size policies and skips unsupported negated duplicate filters."""
    from app.core.policy_engine import PolicyEngine
    from app.core.rule_importers import OrganizeRuleImporter

    cfg = tmp_path / "meta_none.yaml"
    cfg.write_text(
        """
rules:
  - name: "Trash small files (none > 1KB)"
    filter_mode: none
    filters:
      - size: "> 1KB"
    actions:
      - trash

  - name: "Move non-large files (not size > 1KB)"
    filters:
      - not size: "> 1KB"
    actions:
      - move: "SmallFiles"

  - name: "Unsupported negated duplicate via filter_mode none"
    filter_mode: none
    filters:
      - duplicate
    actions:
      - trash

  - name: "Unsupported negated duplicate via not prefix"
    filters:
      - not duplicate
    actions:
      - trash

  - name: "Positive duplicate rule"
    filter_mode: all
    filters:
      - duplicate
    actions:
      - trash
""",
        encoding="utf-8",
    )

    res = OrganizeRuleImporter().parse_file(cfg)
    assert len(res.policies) == 3

    none_size_pol = next(
        p for p in res.policies if p["type"] == "size" and p.get("action") == "trash"
    )
    assert none_size_pol["match_mode"] == "none"
    assert none_size_pol["expression"] == "> 1KB"

    not_size_pol = next(
        p
        for p in res.policies
        if p["type"] == "size" and p["target_path"] == "SmallFiles"
    )
    assert not_size_pol.get("negate") is True

    # Verify evaluation on both sides of the 1KB (1024 B) threshold
    small_file = tmp_path / "small.bin"
    large_file = tmp_path / "large.bin"
    small_file.write_bytes(b"a" * 512)
    large_file.write_bytes(b"b" * 2048)

    assert (
        PolicyEngine.match_policy(
            none_size_pol, str(small_file), "", None, abs_file_path=str(small_file)
        )
        is True
    )
    assert (
        PolicyEngine.match_policy(
            none_size_pol, str(large_file), "", None, abs_file_path=str(large_file)
        )
        is False
    )
    assert (
        PolicyEngine.match_policy(
            not_size_pol, str(small_file), "", None, abs_file_path=str(small_file)
        )
        is True
    )
    assert (
        PolicyEngine.match_policy(
            not_size_pol, str(large_file), "", None, abs_file_path=str(large_file)
        )
        is False
    )

    # Only the positive duplicate policy was emitted; both negated duplicate rules were skipped with warnings
    dup_pols = [p for p in res.policies if p["type"] == "duplicate"]
    assert len(dup_pols) == 1
    assert dup_pols[0].get("match_mode") != "none"
    assert not dup_pols[0].get("negate")
    assert len(res.unsupported) == 2
    assert all("negated duplicate" in u["reason"].lower() for u in res.unsupported)
    assert sum("negated duplicate" in w.lower() for w in res.warnings) == 2


def test_organize_rule_importer_case_sensitive_extension_preserves_casing(tmp_path):
    """Verify case-sensitive extension filters preserve token casing and match .PDF while excluding .pdf."""
    from app.core.policy_engine import PolicyEngine
    from app.core.rule_importers import OrganizeRuleImporter

    cfg = tmp_path / "case_ext.yaml"
    cfg.write_text(
        """
rules:
  - name: "Uppercase PDF only"
    filters:
      - extension:
          extensions:
            - PDF
          case_sensitive: true
    actions:
      - move: "Documents/UppercasePDF"

  - name: "Case-insensitive PDF"
    filters:
      - extension: PDF
    actions:
      - move: "Documents/AnyPDF"
""",
        encoding="utf-8",
    )

    res = OrganizeRuleImporter().parse_file(cfg)
    assert len(res.policies) == 2

    cs_pol = next(
        p for p in res.policies if p["target_path"] == "Documents/UppercasePDF"
    )
    assert cs_pol["conditions"] == [
        {
            "field": "extension",
            "operator": "equals",
            "value": ".PDF",
            "case_sensitive": True,
        }
    ]

    ci_pol = next(p for p in res.policies if p["target_path"] == "Documents/AnyPDF")
    assert ci_pol["conditions"] == [
        {
            "field": "extension",
            "operator": "equals",
            "value": ".pdf",
        }
    ]

    assert PolicyEngine.match_policy(cs_pol, "report.PDF", "", None) is True
    assert PolicyEngine.match_policy(cs_pol, "report.pdf", "", None) is False
    assert PolicyEngine.match_policy(ci_pol, "report.PDF", "", None) is True
    assert PolicyEngine.match_policy(ci_pol, "report.pdf", "", None) is True


def test_organize_rule_importer_edge_cases_and_validation(tmp_path):
    """Cover OrganizeRuleImporter validation branches, disabled rules, name/regex/extension dicts, and malformed inputs."""
    from app.core.rule_importers import OrganizeRuleImporter

    imp = OrganizeRuleImporter()

    # can_import edge cases
    assert imp.can_import(tmp_path / "missing.yaml") is False
    txt_file = tmp_path / "not_yaml.txt"
    txt_file.write_text("rules: []\n", encoding="utf-8")
    assert imp.can_import(txt_file) is False
    bad_yaml = tmp_path / "bad.yaml"
    bad_yaml.write_text("rules: [\n", encoding="utf-8")
    assert imp.can_import(bad_yaml) is False

    # parse_file top-level errors
    missing_res = imp.parse_file(tmp_path / "does_not_exist.yaml")
    assert any("File not found" in w for w in missing_res.warnings)

    non_dict = tmp_path / "list_root.yaml"
    non_dict.write_text("- item1\n", encoding="utf-8")
    non_dict_res = imp.parse_file(non_dict)
    assert any("Invalid Organize YAML structure" in w for w in non_dict_res.warnings)

    empty_rules = tmp_path / "empty_rules.yaml"
    empty_rules.write_text("rules: []\n", encoding="utf-8")
    empty_res = imp.parse_file(empty_rules)
    assert any("contains no rules" in w for w in empty_res.warnings)

    # Rich edge-case rules file
    scoped_dir = tmp_path / "watch"
    scoped_dir.mkdir()
    edge_cfg = tmp_path / "edges.yaml"
    edge_cfg.write_text(
        f"""
rules:
  - "not-a-dict-entry"

  - name: "Dirs target"
    targets: dirs
    filters:
      - name: foo
    actions:
      - move: "Archive"

  - name: "Bad filter mode"
    filter_mode: xor
    filters:
      - name: foo
    actions:
      - move: "Archive"

  - name: "No filters"
    filters: []
    actions:
      - move: "Archive"

  - name: "Malformed filter"
    filters:
      - a: 1
        b: 2
    actions:
      - move: "Archive"

  - name: "Jinja in filter"
    filters:
      - name: "{{{{ path.stem }}}}"
    actions:
      - move: "Archive"

  - name: "Disabled scoped keyword"
    enabled: false
    locations:
      - path:
          - "{scoped_dir.as_posix()}"
    filters:
      - name: memo
    actions:
      - move: "Archive/Memos"

  - name: "Disabled global keyword"
    enabled: false
    filters:
      - name: draft
    actions:
      - move: "Archive/Drafts"

  - name: "Glob name, list name, dict match, regex dict, negated multi-ext"
    filter_mode: any
    filters:
      - name: "IMG_*.jpg"
      - name:
          - report
          - summary
      - name:
          match: "Q[1-4]_*"
          case_sensitive: true
      - regex:
          pattern: "^DOC-[0-9]+$"
          case_sensitive: true
      - not extension:
          - bak
          - swp
    actions:
      - move: "Sorted/Mixed"

  - name: "Invalid regex"
    filters:
      - regex: "[unclosed"
    actions:
      - move: "Broken"

  - name: "Empty regex"
    filters:
      - regex: ""
    actions:
      - move: "Broken"

  - name: "Bad extension options"
    filters:
      - extension:
          unknown_opt: true
    actions:
      - move: "Broken"

  - name: "Bad extension format"
    filters:
      - extension: 123
    actions:
      - move: "Broken"

  - name: "Empty extension"
    filters:
      - extension: "."
    actions:
      - move: "Broken"

  - name: "Bad name options"
    filters:
      - name:
          unsupported_key: foo
    actions:
      - move: "Broken"

  - name: "Empty name dict"
    filters:
      - name:
          case_sensitive: true
    actions:
      - move: "Broken"

  - name: "Empty name str"
    filters:
      - name: "   "
    actions:
      - move: "Broken"

  - name: "Bad size expr"
    filters:
      - size: "not-a-size"
    actions:
      - trash

  - name: "Empty size"
    filters:
      - size: ""
    actions:
      - trash

  - name: "Bad actions"
    filters:
      - extension: log
    actions:
      - "echo"
      - copy: "dest/{{{{ path.name }}}}"
      - move: ""
      - a: 1
        b: 2

  - name: "No actions"
    filters:
      - extension: log
    actions: []

  - name: "Env var location"
    locations: "$HOME/Downloads"
    filters:
      - extension: pdf
    actions:
      - move: "Docs"

  - name: "Empty locations"
    locations: []
    filters:
      - extension: pdf
    actions:
      - move: "Docs"
""",
        encoding="utf-8",
    )

    res = imp.parse_file(edge_cfg)
    from app.core.rule_scopes import normalize_folder_scope_key

    watch_key = normalize_folder_scope_key(scoped_dir)
    assert res.disabled_keyword_rules == {"draft": "Archive/Drafts"}
    assert res.folder_rule_scopes[watch_key]["DISABLED_KEYWORD_RULES"] == {
        "memo": "Archive/Memos"
    }
    assert len(res.policies) == 1
    mixed_pol = res.policies[0]
    assert mixed_pol["match_mode"] == "any"
    assert mixed_pol["target_path"] == "Sorted/Mixed"
    assert len(res.warnings) >= 18
    assert len(res.unsupported) >= 18


def test_hazel_and_dropit_import_combined_text_and_metadata_rules(tmp_path):
    """Verify Hazel and DropIt importers convert supported size/date filters into compound metadata clauses."""
    import os
    from datetime import datetime

    from app.core.policy_engine import PolicyEngine

    # 1. Hazel multi-condition + nested group with text and metadata clauses
    hazel_path = tmp_path / "combined_meta.hazelrules"
    hazel_payload = {
        "Rules": [
            {
                "NSRuleName": "Large Old PDFs",
                "NSRuleConditionMode": "all",
                "NSRuleConditions": [
                    {"target": "Extension", "operator": "is", "value": "pdf"},
                    {"target": "Size", "operator": "greater than", "value": "2KB"},
                    {"target": "Age", "operator": "older than", "value": "30d"},
                ],
                "NSRuleActions": [{"DestinationPath": "Archive/LargeOldPDFs"}],
            },
            {
                "NSRuleName": "Nested Photo Metadata",
                "NSRuleConditionMode": "all",
                "NSRuleConditions": [
                    {"target": "Name", "operator": "contains", "value": "img"},
                    {
                        "NSRuleConditionMode": "any",
                        "NSRuleSubconditions": [
                            {"target": "Size", "operator": ">=", "value": "1MB"},
                            {
                                "target": "Date Modified",
                                "operator": "is before",
                                "value": "2025-01-01",
                            },
                        ],
                    },
                ],
                "NSRuleActions": [{"DestinationPath": "Photos/Archive"}],
            },
            {
                "NSRuleName": "Unsupported Opened Filter",
                "NSRuleConditionMode": "all",
                "NSRuleConditions": [
                    {"target": "Extension", "operator": "is", "value": "pdf"},
                    {
                        "target": "Date Last Opened",
                        "operator": "is after",
                        "value": "2025-01-01",
                    },
                ],
                "NSRuleActions": [{"DestinationPath": "ShouldSkip"}],
            },
        ]
    }
    with open(hazel_path, "wb") as f:
        plistlib.dump(hazel_payload, f)

    h_res = HazelRuleImporter().parse_file(hazel_path)
    assert len(h_res.policies) == 2
    by_target = {p["target_path"]: p for p in h_res.policies}
    pdf_pol = by_target["Archive/LargeOldPDFs"]
    assert pdf_pol["match_mode"] == "all"
    assert pdf_pol["conditions"] == [
        {"field": "extension", "operator": "equals", "value": "pdf"},
        {"field": "size", "operator": "metadata", "value": "> 2KB"},
        {"field": "age", "operator": "metadata", "value": "> 30d"},
    ]
    nested_pol = by_target["Photos/Archive"]
    assert nested_pol["conditions"][1] == {
        "match_mode": "any",
        "conditions": [
            {"field": "size", "operator": "metadata", "value": ">= 1MB"},
            {"field": "modified_date", "operator": "metadata", "value": "< 2025-01-01"},
        ],
    }
    # Unsupported Date Last Opened still fails closed
    assert "ShouldSkip" not in by_target
    assert any("date last opened" in w.lower() for w in h_res.warnings)

    # 2. DropIt INI with combined filename mask + size & date filters
    dropit_ini = tmp_path / "combined_dropit.ini"
    dropit_ini.write_text(
        "[LargePDFs]\n"
        "Name = Large PDFs\n"
        "Rules = *.pdf\n"
        "Destination = Archive/LargePDFs\n"
        "Action = Move\n"
        "MinSize = 2KB\n"
        "MaxSize = 50MB\n"
        "DateModified = < 2026-01-01\n\n"
        "[MultiExtAge]\n"
        "Name = Old Docs\n"
        "Rules = *.doc;*.docx\n"
        "Destination = Archive/OldDocs\n"
        "Action = Move\n"
        "Age = > 30d\n\n"
        "[UnsupportedOpened]\n"
        "Name = Opened Skip\n"
        "Rules = *.txt\n"
        "Destination = ShouldSkipDropIt\n"
        "Action = Move\n"
        "DateOpened = > 2025-01-01\n",
        encoding="utf-8",
    )
    d_res = DropItRuleImporter().parse_file(dropit_ini)
    assert len(d_res.policies) == 2
    d_by_target = {p["target_path"]: p for p in d_res.policies}
    d_pdf = d_by_target["Archive/LargePDFs"]
    assert d_pdf["match_mode"] == "all"
    assert d_pdf["conditions"] == [
        {"field": "name", "operator": "glob", "value": "*.pdf"},
        {"field": "size", "operator": "metadata", "value": ">= 2KB"},
        {"field": "size", "operator": "metadata", "value": "<= 50MB"},
        {"field": "modified_date", "operator": "metadata", "value": "< 2026-01-01"},
    ]
    d_docs = d_by_target["Archive/OldDocs"]
    assert d_docs["match_mode"] == "all"
    assert d_docs["conditions"] == [
        {
            "match_mode": "any",
            "conditions": [
                {"field": "name", "operator": "glob", "value": "*.doc"},
                {"field": "name", "operator": "glob", "value": "*.docx"},
            ],
        },
        {"field": "age", "operator": "metadata", "value": "> 30d"},
    ]
    assert "ShouldSkipDropIt" not in d_by_target
    assert any("dateopened" in w.lower() for w in d_res.warnings)

    # 3. Verify imported DropIt & Hazel policies evaluate accurately on real files
    sample_pdf = tmp_path / "statement.pdf"
    sample_pdf.write_bytes(b"x" * 4096)
    old_ts = datetime(2025, 3, 1, 10, 0, 0).timestamp()
    os.utime(sample_pdf, (old_ts, old_ts))
    now = datetime(2026, 6, 1, 10, 0, 0)

    assert (
        PolicyEngine.match_policy(
            pdf_pol, "statement.pdf", "", None, abs_file_path=str(sample_pdf), now=now
        )
        is True
    )
    assert (
        PolicyEngine.match_policy(
            d_pdf, "statement.pdf", "", None, abs_file_path=str(sample_pdf), now=now
        )
        is True
    )


def test_organize_rule_importer_multi_filter_size_parity(tmp_path):
    """Verify OrganizeRuleImporter accepts size in multi-filter rules and preserves standalone size emission."""
    from app.core.rule_importers import OrganizeRuleImporter

    yaml_content = """
rules:
  - name: Large PDFs
    locations: ~/Downloads
    filters:
      - extension: pdf
      - size: '> 5MB'
    actions:
      - move: Archive/LargePDFs/

  - name: Small Logs
    locations: ~/Downloads
    filters:
      - extension: log
      - not size: '> 10MB'
    actions:
      - move: Archive/SmallLogs/

  - name: Standalone Huge Files
    locations: ~/Downloads
    filters:
      - size: '> 100MB'
    actions:
      - move: Archive/Huge/

  - name: Invalid Multi Size
    locations: ~/Downloads
    filters:
      - extension: pdf
      - size: 'not-a-valid-size'
    actions:
      - move: Archive/Invalid/
"""
    cfg = tmp_path / "organize_size_parity.yaml"
    cfg.write_text(yaml_content, encoding="utf-8")

    res = OrganizeRuleImporter().parse_file(cfg)

    # All policies live under the ~/Downloads scope
    all_policies = [
        p
        for bucket in res.folder_rule_scopes.values()
        for p in bucket.get("POLICIES", [])
    ]
    by_target = {p["target_path"]: p for p in all_policies}

    # 1. Multi-filter extension + size produces valid compound policy
    assert "Archive/LargePDFs" in by_target
    large_pdf = by_target["Archive/LargePDFs"]
    assert large_pdf["match_mode"] == "all"
    assert large_pdf["conditions"] == [
        {"field": "extension", "operator": "equals", "value": ".pdf"},
        {"field": "size", "operator": "metadata", "value": "> 5MB"},
    ]

    # 2. Negated size in multi-filter rule preserves negate=True
    assert "Archive/SmallLogs" in by_target
    small_log = by_target["Archive/SmallLogs"]
    assert small_log["match_mode"] == "all"
    assert small_log["conditions"] == [
        {"field": "extension", "operator": "equals", "value": ".log"},
        {"field": "size", "operator": "metadata", "value": "> 10MB", "negate": True},
    ]

    # 3. Single-filter size rule preserves standalone emission
    assert "Archive/Huge" in by_target
    huge = by_target["Archive/Huge"]
    assert huge["type"] == "size"
    assert huge["expression"] == "> 100MB"
    assert "conditions" not in huge

    # 4. Invalid size expression is still skipped with warning
    assert "Archive/Invalid" not in by_target
    assert len(res.warnings) == 1
    assert "Invalid Multi Size" in res.warnings[0]

    # 5. Clean multi-filter file produces zero warnings
    clean_cfg = tmp_path / "organize_clean_size.yaml"
    clean_cfg.write_text(
        """
rules:
  - name: Large PDFs Clean
    filters:
      - extension: pdf
      - size: '> 5MB'
    actions:
      - move: Archive/LargePDFs/
""",
        encoding="utf-8",
    )
    clean_res = OrganizeRuleImporter().parse_file(clean_cfg)
    assert clean_res.warnings == []
    assert clean_res.unsupported == []
    assert len(clean_res.policies) == 1
    assert clean_res.policies[0]["conditions"] == [
        {"field": "extension", "operator": "equals", "value": ".pdf"},
        {"field": "size", "operator": "metadata", "value": "> 5MB"},
    ]
