"""Unit tests for onboarding starter rule template gallery and policy integration."""

from smart_autosorter.config import AppSettings
from smart_autosorter.core.policy_engine import PolicyEngine
from smart_autosorter.core.rule_templates import (
    analyze_starter_template_conflicts,
    apply_starter_templates,
    build_starter_template_import_result,
    build_starter_template_preview_rows,
    get_recommended_starter_pack_ids,
    get_starter_template_by_id,
    get_starter_template_status,
    get_starter_template_statuses,
    get_starter_templates,
)


def test_get_starter_templates():
    """Verify built-in starter rule template packs include all 10 consumer, dev, and document packs."""
    templates = get_starter_templates()
    assert len(templates) == 10

    by_id = {t.id: t for t in templates}
    expected_titles = {
        "media_downloads": "Media & Downloads",
        "developer_workspace": "Developer Workspace",
        "screenshots_captures": "Screenshots & Captures",
        "installers_packages": "Installers & Packages",
        "financial_tax": "Financial & Tax Documents",
        "medical_health": "Medical & Health Records",
        "legal_contracts": "Legal & Contracts",
        "personal_admin": "Personal Admin & Utilities",
        "work_projects": "Work & Projects",
        "office_hr": "Office & HR Records",
    }
    for pack_id, title in expected_titles.items():
        assert pack_id in by_id
        assert by_id[pack_id].title == title

    for pack in templates:
        assert pack.id
        assert pack.title
        assert pack.description
        assert isinstance(pack.keyword_rules, dict)
        assert isinstance(pack.policies, list)
        assert isinstance(pack.extension_categories, dict)
        assert isinstance(pack.notes, dict)
        assert isinstance(pack.recommended_presets, list)

    downloads_recommended = get_recommended_starter_pack_ids("downloads")
    assert downloads_recommended == [
        "media_downloads",
        "screenshots_captures",
        "installers_packages",
    ]


def test_get_starter_template_by_id():
    """Verify looking up a starter template by ID."""
    fin = get_starter_template_by_id("financial_tax")
    assert fin is not None
    assert fin.title == "Financial & Tax Documents"
    assert "invoice" in fin.keyword_rules

    none_pack = get_starter_template_by_id("non_existent_pack")
    assert none_pack is None


def test_apply_starter_templates_fresh(tmp_path):
    """Verify applying starter template packs populates settings."""
    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    assert getattr(settings, "KEYWORD_RULES", {}) == {}
    assert getattr(settings, "POLICIES", []) == []

    kw, pol = apply_starter_templates(settings, ["financial_tax", "legal_contracts"])

    assert "invoice" in kw
    assert "tax" in kw
    assert "contract" in kw
    assert "nda" in kw

    assert len(pol) > 0
    policy_exprs = [p["expression"] for p in pol]
    assert "confidential tax" in policy_exprs
    assert "confidential agreement" in policy_exprs


def test_apply_starter_templates_preserves_custom_rules(tmp_path):
    """Verify custom rules are never overwritten by template application."""
    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    # Set custom rule
    settings.KEYWORD_RULES = {"invoice": "MyCustom/Invoices"}
    settings.POLICIES = [
        {
            "type": "keyword",
            "expression": "confidential tax",
            "target_path": "MyCustom/ConfidentialTax",
            "priority": 100,
            "halting": False,
        }
    ]

    kw, pol = apply_starter_templates(settings, ["financial_tax"])

    # Custom invoice rule must remain unchanged
    assert kw["invoice"] == "MyCustom/Invoices"
    # New keywords from financial_tax should be added
    assert kw["receipt"] == "Financial/Receipts"
    assert kw["tax"] == "Taxes/Returns"

    # Policy with same (type, expression) should NOT be duplicated
    matching_policies = [p for p in pol if p["expression"] == "confidential tax"]
    assert len(matching_policies) == 1
    assert matching_policies[0]["target_path"] == "MyCustom/ConfidentialTax"


def test_policy_engine_routing_with_starter_templates(tmp_path):
    """Verify applied starter template policies filter and route sample files correctly."""
    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    apply_starter_templates(settings, ["financial_tax", "legal_contracts"])

    policies = getattr(settings, "POLICIES", [])

    # Match confidential tax document against policy engine
    file_path = "/workspace/confidential_tax_return_2025.pdf"
    doc_text = "Internal IRS return record confidential tax details"
    matched = PolicyEngine.evaluate_policies(file_path, doc_text, None, policies)
    assert matched is not None
    assert matched.target_path == "Taxes/Confidential"

    # Match NDA agreement document against policy engine
    file_path2 = "/workspace/vendor_confidential_agreement.pdf"
    doc_text2 = "Non disclosure confidential agreement between parties"
    matched2 = PolicyEngine.evaluate_policies(file_path2, doc_text2, None, policies)
    assert matched2 is not None
    assert matched2.target_path == "Legal/Confidential"


def test_starter_templates_import_result_conflicts_statuses_and_disabled_staging(
    tmp_path,
):
    """Verify ImportResult conversion, conflict detection, scoped status badges, and disabled staging in FOLDER_RULE_SCOPES."""
    downloads_dir = str(tmp_path / "Downloads")
    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    scoped = settings.for_folder(downloads_dir)

    # Seed custom existing keyword rule in scoped folder
    scoped.KEYWORD_RULES = {"ebook": "Custom/MyBooks"}

    import_res = build_starter_template_import_result(
        ["media_downloads", "screenshots_captures"]
    )
    assert "ebook" in import_res.keyword_rules
    assert "screen_recording" in import_res.keyword_rules
    assert len(import_res.policies) > 0

    conflicts = analyze_starter_template_conflicts(
        settings,
        ["media_downloads"],
        folder=downloads_dir,
    )
    assert any(c.identifier == "ebook" for c in conflicts)

    # Initially partial/none before applying
    statuses_before = get_starter_template_statuses(settings, folder=downloads_dir)
    assert statuses_before["screenshots_captures"] == "none"
    assert statuses_before["media_downloads"] == "partial"

    # Stage `screenshots_captures` disabled into FOLDER_RULE_SCOPES[downloads_dir]
    apply_starter_templates(scoped, ["screenshots_captures"], stage_disabled=True)
    assert "screen_recording" in scoped.DISABLED_KEYWORD_RULES
    assert "screen_recording" not in scoped.KEYWORD_RULES
    assert len(scoped.POLICIES) > 0
    assert all(p.get("enabled") is False for p in scoped.POLICIES)
    assert (
        get_starter_template_status(
            "screenshots_captures", settings, folder=downloads_dir
        )
        == "staged"
    )

    # Apply `installers_packages` active
    apply_starter_templates(scoped, ["installers_packages"], stage_disabled=False)
    assert (
        get_starter_template_status(
            "installers_packages", settings, folder=downloads_dir
        )
        == "active"
    )

    # Preview rows expose pattern, kind, target_folder, note, and status
    rows = build_starter_template_preview_rows(
        ["media_downloads", "screenshots_captures"],
        settings=settings,
        folder=downloads_dir,
        stage_disabled=True,
    )
    assert len(rows) > 0
    assert any(r["pattern"] == "ebook" and "Conflict" in r["status"] for r in rows)
    assert any(
        r["pattern"] == "screen_recording" and r["status"] == "Staged" and r["note"]
        for r in rows
    )
