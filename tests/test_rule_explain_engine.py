"""Tests for the shared offline rule-explain engine across PolicyEngine, metadata, TUI, and CLI."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from textual.coordinate import Coordinate
from textual.widgets import DataTable, Input, Label, Select, Static

from app.config import AppSettings
from app.core.metadata import evaluate_static_file_routing, explain_file_routing
from app.core.policy_engine import MAX_CONDITION_CLAUSES, PolicyEngine
from app.core.sample_corpus import simulate_corpus_classification
from app.ui.modals.rules import (
    ActiveRuleManagerModal,
    DeleteRuleConfirmModal,
    RuleEditModal,
    RuleImportModal,
    TemplateGalleryModal,
    _PolicyClauseRow,
)
from app.ui.tui import AutoSorterTUI
from tests.synthetic_secrets import make_github_pat, make_openai_key

pytestmark = pytest.mark.xdist_group(name="tui_rules_explain")


def _run_cli(args: list[str]) -> tuple[int, str, str]:
    """Run smart-autosorter CLI in a subprocess with keyring disabled."""
    env = dict(os.environ)
    env["PYTHON_KEYRING_BACKEND"] = "keyring.backends.fail.Keyring"
    proc = subprocess.run(
        [sys.executable, "-m", "app.main", *args],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    return proc.returncode, proc.stdout, proc.stderr


# ---------------------------------------------------------------------------
# 1. PolicyEngine.explain_policy: non-short-circuiting, 32 clauses, scrubbing
# ---------------------------------------------------------------------------


def test_explain_policy_non_short_circuiting_nested_32_clauses_and_parity() -> None:
    """explain_policy evaluates all 32 leaf clauses across nested groups without short-circuiting and matches match_policy."""
    # Build 32 leaf clauses across 4 nested groups (8 clauses each)
    nested_groups: list[dict] = []
    for g_idx in range(4):
        group_clauses = []
        for c_idx in range(8):
            idx = g_idx * 8 + c_idx
            # Make odd clauses fail and even clauses pass on "invoice_00.pdf"
            group_clauses.append(
                {
                    "field": "name",
                    "operator": "contains",
                    "value": "invoice" if idx % 2 == 0 else f"missing_{idx}",
                }
            )
        nested_groups.append(
            {
                "match_mode": "all" if g_idx % 2 == 0 else "any",
                "conditions": group_clauses,
            }
        )

    rule = {
        "type": "keyword",
        "expression": "compound_32",
        "target_path": "Finance/Compound",
        "priority": 50,
        "match_mode": "all",
        "conditions": nested_groups,
    }

    expected_bool = PolicyEngine.match_policy(
        rule, "invoice_00.pdf", "Quarterly invoice summary", None
    )
    exp = PolicyEngine.explain_policy(
        rule, "invoice_00.pdf", "Quarterly invoice summary", None
    )

    assert exp.matched is expected_bool
    assert exp.matched is False
    assert len(exp.clauses) == 4
    total_leaves = sum(len(grp.children) for grp in exp.clauses)
    assert total_leaves == MAX_CONDITION_CLAUSES == 32
    # Group 0 (all): fails because odd clauses fail, yet all 8 children are evaluated
    assert exp.clauses[0].node_type == "group"
    assert exp.clauses[0].matched is False
    assert [c.matched for c in exp.clauses[0].children] == [
        True,
        False,
        True,
        False,
        True,
        False,
        True,
        False,
    ]
    # Group 1 (any): passes even though clause 0 passed, all 8 children still evaluated
    assert exp.clauses[1].matched is True
    assert len(exp.clauses[1].children) == 8


def test_explain_policy_scrubs_secrets_and_home_paths() -> None:
    """Observed values in PolicyEngine.explain_policy scrub secret tokens and user home paths."""
    home_dir = str(Path.home())
    secret_tok = make_openai_key()
    gh_tok = make_github_pat()
    doc_text = (
        f"Credentials from {home_dir}/secrets/config.env: {secret_tok} and {gh_tok}"
    )
    file_path = f"{home_dir}/Documents/invoice_secret.txt"

    rule = {
        "type": "keyword",
        "expression": "invoice_and_creds",
        "target_path": "Security/Review",
        "priority": 90,
        "match_mode": "all",
        "conditions": [
            {"field": "path", "operator": "contains", "value": "Documents"},
            {"field": "content", "operator": "contains", "value": "Credentials"},
        ],
    }

    exp = PolicyEngine.explain_policy(rule, file_path, doc_text, None)
    assert exp.matched is True
    assert len(exp.clauses) == 2

    path_obs = exp.clauses[0].observed
    content_obs = exp.clauses[1].observed
    assert home_dir not in path_obs
    assert home_dir not in content_obs
    assert secret_tok not in content_obs
    assert gh_tok not in content_obs
    assert "[REDACTED]" in content_obs


def test_explain_policy_metadata_parity(tmp_path: Path) -> None:
    """explain_policy matches match_policy across metadata rule types, negation, and invalid expressions."""
    from datetime import datetime

    sample = tmp_path / "report_2026.txt"
    sample.write_bytes(b"x" * 2048)
    fixed_ts = datetime(2026, 3, 15, 12, 0, 0).timestamp()
    os.utime(sample, (fixed_ts, fixed_ts))
    ref_now = datetime(2026, 4, 15, 12, 0, 0)

    cases = [
        {"type": "size", "expression": ">= 1KB"},
        {"type": "size", "expression": "> 10MB"},
        {"type": "size", "expression": ">= 1KB", "negate": True},
        {"type": "size", "expression": ">= 1KB", "match_mode": "none"},
        {"type": "age", "expression": "> 10d"},
        {"type": "age", "expression": "< 5d"},
        {"type": "modified_date", "expression": "since 2026-01-01"},
        {"type": "modified_date", "expression": "before 2025-01-01"},
        {"type": "created_date", "expression": "since 2020-01-01"},
        {"type": "exif_date", "expression": "since 2020-01-01"},
    ]
    for rule in cases:
        expected = PolicyEngine.match_policy(
            rule, str(sample), "", None, abs_file_path=str(sample), now=ref_now
        )
        exp = PolicyEngine.explain_policy(
            rule, str(sample), "", None, abs_file_path=str(sample), now=ref_now
        )
        assert exp.matched is expected, f"Parity mismatch for metadata rule {rule!r}"
        assert exp.error is None
        assert len(exp.clauses) == 1

    # Invalid metadata expression: match_policy returns False (or True if negated),
    # while explain_policy preserves boolean parity and records the error.
    bad_rule = {"type": "size", "expression": "> not_a_size"}
    assert (
        PolicyEngine.match_policy(
            bad_rule, str(sample), "", None, abs_file_path=str(sample), now=ref_now
        )
        is False
    )
    bad_exp = PolicyEngine.explain_policy(
        bad_rule, str(sample), "", None, abs_file_path=str(sample), now=ref_now
    )
    assert bad_exp.matched is False
    assert bad_exp.error is not None
    assert bad_exp.clauses[0].error == bad_exp.error


def test_explain_policy_secret_and_duplicate_parity() -> None:
    """explain_policy matches match_policy for secret, credential, and duplicate rules."""
    secret_tok = make_openai_key()
    secret_doc = f"token={secret_tok}"

    secret_cases = [
        ({"type": "secret", "expression": "secret"}, "notes.txt", secret_doc, None),
        ({"type": "credential", "expression": ""}, "notes.txt", secret_doc, None),
        ({"type": "keyword", "expression": "secret"}, "notes.txt", secret_doc, None),
        ({"type": "secret", "expression": "secret"}, "notes.txt", "clean text", None),
        (
            {"type": "secret", "expression": "secret", "negate": True},
            "notes.txt",
            "clean text",
            None,
        ),
        (
            {"type": "secret", "expression": "secret", "negate": True},
            "notes.txt",
            "",
            "[STATUS:STATIC]",
        ),
        (
            {"type": "secret", "expression": "secret", "match_mode": "none"},
            "notes.txt",
            "",
            "[STATUS:STATIC]",
        ),
    ]
    for rule, fp, text, status in secret_cases:
        expected = PolicyEngine.match_policy(rule, fp, text, status)
        exp = PolicyEngine.explain_policy(rule, fp, text, status)
        assert exp.matched is expected, f"Parity mismatch for secret rule {rule!r}"
        assert secret_tok not in exp.clauses[0].observed
        if status == "[STATUS:STATIC]" and (
            rule.get("negate") or rule.get("match_mode") == "none"
        ):
            assert exp.deferred is True
            assert exp.matched is False

    dup_cases = [
        ({"type": "duplicate", "expression": "*"}, "invoice.pdf", "", False),
        ({"type": "duplicate", "expression": "*"}, "invoice.pdf", "", True),
        ({"type": "duplicate", "expression": ""}, "invoice.pdf", "", True),
        ({"type": "duplicate", "expression": "*.pdf"}, "invoice.pdf", "", True),
        ({"type": "duplicate", "expression": "*.docx"}, "invoice.pdf", "", True),
        (
            {"type": "duplicate", "expression": r"^invoice_\d+\.pdf$", "regex": True},
            "invoice_42.pdf",
            "",
            True,
        ),
        (
            {"type": "duplicate", "expression": "*.docx", "negate": True},
            "invoice.pdf",
            "",
            True,
        ),
    ]
    for rule, fp, text, is_dup in dup_cases:
        expected = PolicyEngine.match_policy(rule, fp, text, None, is_duplicate=is_dup)
        exp = PolicyEngine.explain_policy(rule, fp, text, None, is_duplicate=is_dup)
        assert exp.matched is expected, (
            f"Parity mismatch for duplicate rule {rule!r} (is_duplicate={is_dup})"
        )


def test_explain_policy_override_and_simple_rule_parity() -> None:
    """explain_policy matches match_policy for override and simple rule types."""
    cases = [
        (
            {"type": "override", "expression": "Clients/Acme", "case_sensitive": True},
            r"Clients\Acme\contract.pdf",
            "",
        ),
        (
            {"type": "override", "expression": "Clients/Acme", "case_sensitive": True},
            r"clients\acme\contract.pdf",
            "",
        ),
        (
            {"type": "override", "expression": "Clients/Acme", "case_sensitive": False},
            r"clients\acme\contract.pdf",
            "",
        ),
        (
            {
                "type": "override",
                "expression": r"Clients/Acme/.*\.pdf$",
                "regex": True,
            },
            r"Clients\Acme\contract.pdf",
            "",
        ),
        (
            {"type": "override", "expression": "", "action": "retain"},
            "Clients/Acme/contract.pdf",
            "",
        ),
        (
            {"type": "override", "expression": ""},
            "Clients/Acme/contract.pdf",
            "",
        ),
        (
            {"type": "unarchive", "expression": "*.zip"},
            "archive_2026.zip",
            "",
        ),
        (
            {"type": "keyword", "expression": "quarterly", "action": "archive"},
            "notes.txt",
            "Quarterly earnings summary",
        ),
        (
            {"type": "action", "expression": "", "action": "retain"},
            "notes.txt",
            "",
        ),
        (
            {"type": "compliance", "expression": "confidential"},
            "memo.txt",
            "Strictly confidential document",
        ),
        (
            {"type": "pattern", "expression": "invoice_*.pdf"},
            "invoice_2026.pdf",
            "",
        ),
    ]
    for rule, fp, text in cases:
        expected = PolicyEngine.match_policy(rule, fp, text, None)
        exp = PolicyEngine.explain_policy(rule, fp, text, None)
        assert exp.matched is expected, f"Parity mismatch for rule {rule!r} on {fp!r}"
        assert exp.error is None


def test_explain_policy_any_text_and_static_deferral_parity() -> None:
    """explain_policy matches match_policy for any_text clauses and static deferral guards."""
    any_text_cases = [
        # Name hit
        ("invoice_q1.pdf", "plain body", "invoice", None),
        # Path hit only
        ("Clients/Acme/doc.txt", "plain body", "Acme", None),
        # Content hit only
        ("notes.txt", "Contains special_token inside body", "special_token", None),
        # Miss everywhere
        ("notes.txt", "plain body", "absent_term", None),
        # Static pass: content is not extracted so content-only term does not match
        ("notes.txt", "special_token", "special_token", "[STATUS:STATIC]"),
    ]
    for fp, text, val, status in any_text_cases:
        rule = {
            "type": "keyword",
            "expression": "any_text_test",
            "match_mode": "all",
            "conditions": [{"field": "any_text", "operator": "contains", "value": val}],
        }
        expected = PolicyEngine.match_policy(rule, fp, text, status)
        exp = PolicyEngine.explain_policy(rule, fp, text, status)
        assert exp.matched is expected, (
            f"Parity mismatch for any_text {val!r} on {fp!r} (status={status!r})"
        )

    # Negated compound content/any_text rules defer on static pass
    static_compound_rules = [
        {
            "type": "keyword",
            "expression": "neg_content",
            "match_mode": "all",
            "conditions": [
                {
                    "field": "content",
                    "operator": "contains",
                    "value": "secret",
                    "negate": True,
                }
            ],
        },
        {
            "type": "keyword",
            "expression": "none_any_text",
            "match_mode": "none",
            "conditions": [
                {"field": "any_text", "operator": "contains", "value": "draft"}
            ],
        },
    ]
    for rule in static_compound_rules:
        assert (
            PolicyEngine.match_policy(rule, "doc.txt", "", "[STATUS:STATIC]") is False
        )
        exp = PolicyEngine.explain_policy(rule, "doc.txt", "", "[STATUS:STATIC]")
        assert exp.matched is False
        assert exp.deferred is True

    # Negated simple content-inspecting rules defer on static pass
    for rtype in ("keyword", "action", "compliance", "unarchive", ""):
        rule = {
            "type": rtype,
            "expression": "draft",
            "negate": True,
        }
        assert (
            PolicyEngine.match_policy(rule, "doc.txt", "", "[STATUS:STATIC]") is False
        )
        exp = PolicyEngine.explain_policy(rule, "doc.txt", "", "[STATUS:STATIC]")
        assert exp.matched is False
        assert exp.deferred is True


def test_explain_policy_invalid_regex_error_capture() -> None:
    """match_policy raises ValueError on invalid/unsafe regex while explain_policy captures it into error."""
    bad_simple_rules = [
        {"type": "keyword", "expression": "[unclosed", "regex": True},
        {"type": "keyword", "expression": "(a+)+$", "regex": True},
    ]
    for rule in bad_simple_rules:
        with pytest.raises(ValueError):
            PolicyEngine.match_policy(rule, "invoice.pdf", "body", None)
        exp = PolicyEngine.explain_policy(rule, "invoice.pdf", "body", None)
        assert exp.matched is False
        assert exp.error is not None
        assert len(exp.clauses) == 1
        assert exp.clauses[0].error == exp.error

    bad_compound = {
        "type": "keyword",
        "expression": "bad_compound_regex",
        "match_mode": "all",
        "conditions": [
            {"field": "name", "operator": "regex", "value": "[unclosed"},
        ],
    }
    with pytest.raises(ValueError):
        PolicyEngine.match_policy(bad_compound, "invoice.pdf", "body", None)
    exp_compound = PolicyEngine.explain_policy(
        bad_compound, "invoice.pdf", "body", None
    )
    assert exp_compound.matched is False
    assert exp_compound.error is not None

    # Direct _explain_condition_node captures ValueError into PolicyClauseTrace.error
    trace = PolicyEngine._explain_condition_node(
        {"field": "name", "operator": "regex", "value": "[unclosed"},
        basename_raw="invoice.pdf",
        ext_bare="pdf",
        path_norm="invoice.pdf",
        full_path_norm="invoice.pdf",
        doc_text_str="",
        has_extracted_text=True,
        default_case_sensitive=False,
    )
    assert trace.matched is False
    assert trace.raw_matched is False
    assert trace.error is not None
    assert trace.observed == "invoice.pdf"


# ---------------------------------------------------------------------------
# 2. explain_file_routing: five-tier parity, enabled, halting, FOLDER_RULE_SCOPES
# ---------------------------------------------------------------------------


def test_explain_file_routing_five_tier_precedence_and_runtime_parity(
    tmp_path: Path,
) -> None:
    """explain_file_routing mirrors all five runtime tiers, enabled, halting, and FOLDER_RULE_SCOPES."""
    ws = tmp_path / "workspace"
    ws.mkdir()
    sample = ws / "invoice_q1.pdf"
    sample.write_text("Q1 invoice statement", encoding="utf-8")

    # Tier 1 (pre_learned) > Tier 2 (LEARNED_RULES) > Tier 3 (post_learned) > Tier 4 (KEYWORD_RULES) > Tier 5 (EXTENSION_CATEGORIES)
    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    settings.POLICIES = [
        {
            "type": "pattern",
            "expression": "*.pdf",
            "target_path": "Tier1/PreLearned",
            "priority": 100,
            "enabled": True,
        },
        {
            "type": "pattern",
            "expression": "invoice_*",
            "target_path": "Tier1/DisabledPre",
            "priority": 120,
            "enabled": False,
        },
        {
            "type": "pattern",
            "expression": "invoice_*.pdf",
            "target_path": "Tier3/PostLearned",
            "priority": 10,
            "enabled": True,
        },
    ]
    settings.LEARNED_RULES = {"invoice_q1": "Tier2/Learned"}
    settings.KEYWORD_RULES = {"invoice": "Tier4/Keyword"}
    settings.EXTENSION_CATEGORIES = {"Tier5/ExtPDF": [".pdf"]}

    # Verify Tier 1 wins and Tiers 2..5 are recorded as shadowed
    exp1 = explain_file_routing(str(sample), settings, defer_content_inspection=True)
    rt_target1, _rt_act1, _rt_halt1 = evaluate_static_file_routing(
        str(sample), settings
    )
    assert exp1.matched is True
    assert exp1.winning_tier == "pre_learned"
    assert exp1.target_path == "Tier1/PreLearned"
    assert exp1.target_path == rt_target1
    shadowed_tiers = [s.tier for s in exp1.shadowed_matches]
    assert shadowed_tiers == [
        "learned",
        "post_learned",
        "keyword",
        "extension_category",
    ]

    # Disable Tier 1 -> Tier 2 (LEARNED_RULES) wins
    settings.POLICIES[0]["enabled"] = False
    exp2 = explain_file_routing(str(sample), settings, defer_content_inspection=True)
    rt_target2, _, _ = evaluate_static_file_routing(str(sample), settings)
    assert exp2.winning_tier == "learned"
    assert exp2.target_path == "Tier2/Learned" == rt_target2

    # Remove Tier 2 -> Tier 3 (post_learned) wins
    settings.LEARNED_RULES = {}
    exp3 = explain_file_routing(str(sample), settings, defer_content_inspection=True)
    rt_target3, _, _ = evaluate_static_file_routing(str(sample), settings)
    assert exp3.winning_tier == "post_learned"
    assert exp3.target_path == "Tier3/PostLearned" == rt_target3

    # Disable Tier 3 -> Tier 4 (KEYWORD_RULES) wins
    settings.POLICIES[2]["enabled"] = False
    exp4 = explain_file_routing(str(sample), settings, defer_content_inspection=True)
    rt_target4, _, _ = evaluate_static_file_routing(str(sample), settings)
    assert exp4.winning_tier == "keyword"
    assert exp4.target_path == "Tier4/Keyword" == rt_target4

    # Clear Tier 4 -> Tier 5 (EXTENSION_CATEGORIES) wins
    settings.KEYWORD_RULES = {}
    exp5 = explain_file_routing(str(sample), settings, defer_content_inspection=True)
    rt_target5, _, _ = evaluate_static_file_routing(str(sample), settings)
    assert exp5.winning_tier == "extension_category"
    assert exp5.target_path == "Tier5/ExtPDF" == rt_target5


def test_explain_file_routing_halting_and_folder_scopes(tmp_path: Path) -> None:
    """explain_file_routing respects halting=True and FOLDER_RULE_SCOPES."""
    scoped_dir = tmp_path / "scoped_folder"
    scoped_dir.mkdir()
    f_path = scoped_dir / "contract_2026.txt"
    f_path.write_text("signed contract agreement", encoding="utf-8")

    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    settings.POLICIES = [
        {
            "type": "pattern",
            "expression": "*.pdf",
            "target_path": "PDFOnly",
            "priority": 100,
            "halting": True,
            "enabled": True,
        }
    ]
    settings.KEYWORD_RULES = {"contract": "Global/Contracts"}

    # Global scope: halting non-matching pre-learned policy halts evaluation
    exp_halted = explain_file_routing(str(f_path), settings)
    assert exp_halted.matched is False
    assert exp_halted.halted is True
    assert exp_halted.halted_by == "*.pdf"
    assert any(
        s.tier == "keyword" and s.blocked_by_halt for s in exp_halted.shadowed_matches
    )

    # Folder scope overrides global rules by disabling the global halting policy and overriding keyword target
    scoped_view = settings.for_folder(str(scoped_dir), fallback_to_global=False)
    scoped_view.POLICIES = [
        {
            "type": "pattern",
            "expression": "*.pdf",
            "target_path": "PDFOnly",
            "priority": 100,
            "halting": True,
            "enabled": False,
        }
    ]
    scoped_view.KEYWORD_RULES = {"contract": "Scoped/Legal"}

    exp_scoped = explain_file_routing(str(f_path), settings, folder=str(scoped_dir))
    assert exp_scoped.matched is True
    assert exp_scoped.winning_tier == "keyword"
    assert exp_scoped.target_path == "Scoped/Legal"


# ---------------------------------------------------------------------------
# 3. SamplePlaygroundModal simulation parity
# ---------------------------------------------------------------------------


def test_simulate_corpus_classification_respects_disabled_policies_and_learned_rules(
    tmp_path: Path,
) -> None:
    """simulate_corpus_classification skips enabled=False policies and evaluates LEARNED_RULES before post-learned policies and keywords."""
    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    settings.POLICIES = [
        {
            "type": "keyword",
            "expression": "invoice",
            "target_path": "DisabledFolder",
            "priority": 100,
            "enabled": False,
        },
        {
            "type": "keyword",
            "expression": "invoice",
            "target_path": "PostLearnedFinance",
            "priority": 10,
            "enabled": True,
        },
    ]
    settings.LEARNED_RULES = {"demo_finance": "LearnedFinance"}
    settings.KEYWORD_RULES = {"invoice": "KeywordFinance"}

    preds = simulate_corpus_classification(selected_packs=[], settings=settings)
    fin = preds["demo_finance.txt"]
    assert fin["category"] == "LearnedFinance"
    assert fin["matched_rule"].startswith("Learned (")
    assert "DisabledFolder" not in fin["target_path"]


# ---------------------------------------------------------------------------
# 4. RuleEditModal: clause badges, shadowing warning, and >200 truncation notice
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_rule_edit_modal_clause_badges_shadowing_and_truncation(
    tmp_path: Path,
) -> None:
    """RuleEditModal shows per-clause pass/fail badges, shadowing warning, and >200 truncation notice."""
    ws = tmp_path / "ws_many"
    ws.mkdir()
    # Create 205 files to trigger MAX_WORKSPACE_PREVIEW_FILES = 200 truncation
    (ws / "000_invoice_march.txt").write_text(
        "Quarterly vendor invoice #99", encoding="utf-8"
    )
    for i in range(1, 205):
        (ws / f"file_{i:03d}.txt").write_text("notes", encoding="utf-8")

    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    settings.POLICIES = [
        {
            "type": "pattern",
            "expression": "*invoice*",
            "target_path": "HighPriority/Invoices",
            "priority": 100,
            "enabled": True,
        }
    ]

    draft_policy = {
        "type": "keyword",
        "expression": "compound_draft",
        "target_path": "LowPriority/Invoices",
        "priority": 10,
        "match_mode": "all",
        "conditions": [
            {"field": "name", "operator": "contains", "value": "invoice"},
            {"field": "extension", "operator": "equals", "value": "pdf"},
        ],
    }

    app = AutoSorterTUI(settings=settings, base_dir=str(ws))
    async with app.run_test(size=(100, 36)) as pilot:
        await pilot.pause()
        editor = RuleEditModal(
            title="Edit Rule",
            policy=draft_policy,
            rule_kind="policy",
            settings=settings,
            base_dir=str(ws),
        )
        app.push_screen(editor)
        await pilot.pause()
        await app.workers.wait_for_complete()
        await pilot.pause()

        # Select 000_invoice_march.txt -> clause 0 (name contains invoice) PASSES, clause 1 (ext == pdf) FAILS
        sel_sample = editor.query_one("#select-sample-file", Select)
        sel_sample.value = "000_invoice_march.txt"
        await pilot.pause(0.2)
        await app.workers.wait_for_complete()
        await pilot.pause()

        rows = list(editor.query(_PolicyClauseRow))
        assert len(rows) == 2
        badge0 = str(
            rows[0].query_one(f"#lbl-clause-badge-{rows[0].row_index}", Label).render()
        )
        badge1 = str(
            rows[1].query_one(f"#lbl-clause-badge-{rows[1].row_index}", Label).render()
        )
        assert "PASS" in badge0
        assert "000_invoice_march.txt" in badge0
        assert "FAIL" in badge1
        assert "txt" in badge1

        # Verify >200 truncation notice with true discovered count (205)
        details_text = str(
            editor.query_one("#lbl-rule-preview-details", Static).render()
        )
        assert "200 of 205" in details_text

        # Now change clause 1 to "txt" so the draft matches AND gets shadowed by HighPriority/Invoices
        rows[1].query_one(f"#input-clause-val-{rows[1].row_index}", Input).value = "txt"
        await pilot.pause(0.25)
        await app.workers.wait_for_complete()
        await pilot.pause()

        badge1_after = str(
            rows[1].query_one(f"#lbl-clause-badge-{rows[1].row_index}", Label).render()
        )
        assert "PASS" in badge1_after

        details_after = str(
            editor.query_one("#lbl-rule-preview-details", Static).render()
        )
        assert "Shadowed" in details_after
        assert "HighPriority/Invoices" in details_after
        assert "000_invoice_march.txt" in details_after


# ---------------------------------------------------------------------------
# 5. ActiveRuleManagerModal: file-routing tester, row highlight, detail trace
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_active_rule_manager_file_tester_highlights_winner_and_shows_trace(
    tmp_path: Path,
) -> None:
    """Selecting a workspace file in ActiveRuleManagerModal highlights the winning row and renders trace details."""
    ws = tmp_path / "arm_ws"
    ws.mkdir()
    (ws / "receipt_april.pdf").write_text("April vendor receipt", encoding="utf-8")

    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    settings.POLICIES = [
        {
            "type": "pattern",
            "expression": "*.pdf",
            "target_path": "Docs/PDFs",
            "priority": 100,
            "enabled": True,
        }
    ]
    settings.KEYWORD_RULES = {"receipt": "Finance/Receipts"}

    app = AutoSorterTUI(settings=settings, base_dir=str(ws))
    modal = ActiveRuleManagerModal(settings)

    async with app.run_test(size=(100, 34)) as pilot:
        await pilot.pause()
        app.push_screen(modal)
        await pilot.pause()
        await app.workers.wait_for_complete()
        await pilot.pause()

        audit = modal.audit_a11y_compliance()
        assert audit["violations"] == []

        sel_test = modal.query_one("#select-test-file", Select)
        assert sel_test.disabled is False
        sel_test.value = "receipt_april.pdf"
        await pilot.pause(0.2)
        await app.workers.wait_for_complete()
        await pilot.pause()

        # Winning row is row 0 (pre_learned *.pdf policy) with ★ indicator
        table = modal.query_one("#rules-table", DataTable)
        assert table.cursor_row == 0
        first_cell = str(table.get_cell_at(Coordinate(0, 0)))
        assert "★" in first_cell

        trace_widget = modal.query_one("#rule-detail-trace", Static)
        assert trace_widget.display is True
        trace_text = str(trace_widget.render())
        assert "pre_learned" in trace_text
        assert "Docs/PDFs" in trace_text
        assert "Shadowed" in trace_text
        assert "Finance/Receipts" in trace_text


# ---------------------------------------------------------------------------
# 6. CLI `smart-autosorter rules test` (single file, directory, --json, --folder)
# ---------------------------------------------------------------------------


def test_cli_rules_test_single_file_and_directory_json_and_human(
    tmp_path: Path,
) -> None:
    """`smart-autosorter rules test` returns exit 0 with structured JSON and human-readable trace."""
    settings_fp = tmp_path / "settings.json"
    settings = AppSettings(filepath=str(settings_fp))
    settings.POLICIES = [
        {
            "type": "keyword",
            "expression": "inv_compound",
            "target_path": "Finance/PriorityInvoices",
            "priority": 100,
            "enabled": True,
            "match_mode": "all",
            "conditions": [
                {"field": "name", "operator": "contains", "value": "invoice"},
                {"field": "extension", "operator": "equals", "value": "txt"},
            ],
        }
    ]
    settings.KEYWORD_RULES = {"invoice": "Finance/KeywordInvoices"}
    settings.flush()

    test_dir = tmp_path / "inbox"
    test_dir.mkdir()
    sample_file = test_dir / "invoice_2026.txt"
    sample_file.write_text("Vendor invoice #404", encoding="utf-8")
    other_file = test_dir / "readme_notes.md"
    other_file.write_text("General project notes", encoding="utf-8")

    # Single file --json
    rc, out, err = _run_cli(
        [
            "rules",
            "test",
            str(sample_file),
            "--settings",
            str(settings_fp),
            "--json",
        ]
    )
    assert rc == 0, f"stderr={err}"
    payload = json.loads(out)
    assert payload["status"] == "ok"
    assert payload["matched"] is True
    assert payload["winning_tier"] == "pre_learned"
    assert payload["target_path"] == "Finance/PriorityInvoices"
    assert len(payload["clauses"]) == 2
    assert all(c["matched"] is True for c in payload["clauses"])
    assert len(payload["shadowed_matches"]) >= 1
    assert payload["shadowed_matches"][0]["tier"] == "keyword"

    # Single file human-readable with --all-matches
    rc_h, out_h, err_h = _run_cli(
        [
            "rules",
            "test",
            str(sample_file),
            "--settings",
            str(settings_fp),
            "--all-matches",
        ]
    )
    assert rc_h == 0, f"stderr={err_h}"
    assert "Finance/PriorityInvoices" in out_h
    assert "Shadowed" in out_h
    assert "[PASS]" in out_h

    # Directory test with --folder scope and --json (higher-priority scoped policy overrides global)
    scoped_view = settings.for_folder(str(test_dir), fallback_to_global=False)
    scoped_view.POLICIES = [
        {
            "type": "pattern",
            "expression": "invoice_*.txt",
            "target_path": "Scoped/Invoices",
            "priority": 120,
            "enabled": True,
        }
    ]
    settings.flush()

    rc_d, out_d, err_d = _run_cli(
        [
            "rules",
            "test",
            str(test_dir),
            "--folder",
            str(test_dir),
            "--settings",
            str(settings_fp),
            "--json",
        ]
    )
    assert rc_d == 0, f"stderr={err_d}"
    dir_payload = json.loads(out_d)
    assert dir_payload["is_directory"] is True
    assert dir_payload["total_files"] == 2
    inv_res = next(
        r for r in dir_payload["results"] if "invoice_2026.txt" in r["file_path"]
    )
    assert inv_res["winning_tier"] == "pre_learned"
    assert inv_res["target_path"] == "Scoped/Invoices"
    # Files remain untouched on disk
    assert sample_file.exists()
    assert other_file.exists()


# ---------------------------------------------------------------------------
# 7. ActiveRuleManagerModal: reactive auto-retest, strict winner, scope switch
# ---------------------------------------------------------------------------


def _table_star_rows(table: DataTable) -> list[int]:
    """Return row indices in ``table`` whose first column displays the ★ winner badge."""
    return [
        idx
        for idx in range(table.row_count)
        if "★" in str(table.get_cell_at(Coordinate(idx, 0)))
    ]


@pytest.mark.anyio
async def test_active_rule_manager_disable_and_delete_clear_winner_and_retest_off_thread(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Disabling or deleting a winning policy clears ★ immediately, retests off UI thread, and never marks disabled or shifted rows."""
    import threading

    import app.core.metadata as metadata_mod

    ws = tmp_path / "arm_disable_delete_ws"
    ws.mkdir()
    (ws / "receipt_april.pdf").write_text("April vendor receipt", encoding="utf-8")

    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    settings.POLICIES = [
        {
            "type": "pattern",
            "expression": "*.pdf",
            "target_path": "Docs/PDFs",
            "priority": 100,
            "enabled": True,
        },
        {
            "type": "pattern",
            "expression": "*.docx",
            "target_path": "Docs/Word",
            "priority": 90,
            "enabled": True,
        },
    ]
    settings.KEYWORD_RULES = {"receipt": "Finance/Receipts"}

    main_thread_id = threading.get_ident()
    worker_threads: list[int] = []
    gate_next = {"enabled": False}
    started_event = threading.Event()
    release_event = threading.Event()
    orig_explain = metadata_mod.explain_file_routing

    def _spied_explain(*args, **kwargs):
        worker_threads.append(threading.get_ident())
        if gate_next["enabled"]:
            started_event.set()
            release_event.wait(timeout=5.0)
        return orig_explain(*args, **kwargs)

    monkeypatch.setattr(metadata_mod, "explain_file_routing", _spied_explain)

    app = AutoSorterTUI(settings=settings, base_dir=str(ws))
    modal = ActiveRuleManagerModal(settings)

    async with app.run_test(size=(100, 34)) as pilot:
        await pilot.pause()
        app.push_screen(modal)
        await pilot.pause()
        await app.workers.wait_for_complete()
        await pilot.pause()

        # Verify no extra widgets were added to #rule-test-bar
        test_bar = modal.query_one("#rule-test-bar")
        assert [c.id for c in test_bar.children] == [
            "lbl-rule-test-file",
            "select-test-file",
        ]

        # Strict winner check rejects disabled rows even if policy_idx matches
        modal._winning_rule_identity = ("policy", 0)
        assert (
            modal._row_matches_winner(
                {"kind": "policy", "policy_idx": 0, "enabled": False}
            )
            is False
        )
        assert (
            modal._row_matches_winner(
                {"kind": "policy", "policy_idx": 0, "enabled": True}
            )
            is True
        )
        modal._winning_rule_identity = None

        sel_test = modal.query_one("#select-test-file", Select)
        sel_test.value = "receipt_april.pdf"
        await pilot.pause(0.1)
        await app.workers.wait_for_complete()
        await pilot.pause()

        table = modal.query_one("#rules-table", DataTable)
        assert table.cursor_row == 0
        assert _table_star_rows(table) == [0]
        trace_widget = modal.query_one("#rule-detail-trace", Static)
        assert "Docs/PDFs" in str(trace_widget.render())

        # Gate the post-disable retest so we can inspect immediate state before worker finishes
        gate_next["enabled"] = True
        started_event.clear()
        release_event.clear()

        modal.action_toggle_rule()
        await pilot.pause()
        assert modal._winning_rule_identity is None
        assert _table_star_rows(table) == []
        assert started_event.wait(timeout=3.0)

        # Release worker -> fallback keyword rule wins without stealing cursor row
        gate_next["enabled"] = False
        release_event.set()
        await app.workers.wait_for_complete()
        await pilot.pause()

        assert "Finance/Receipts" in str(trace_widget.render())
        assert "Docs/PDFs" not in str(trace_widget.render())
        star_rows = _table_star_rows(table)
        assert len(star_rows) == 1
        winner_row = modal._filtered_rules_data[star_rows[0]]
        assert winner_row["kind"] == "keyword"
        assert winner_row["enabled"] is True

        # Re-enable the disabled *.pdf policy (last row) and verify it wins again, then delete it
        pdf_row_idx = next(
            i
            for i, r in enumerate(modal._filtered_rules_data)
            if r.get("pattern") == "*.pdf"
        )
        table.move_cursor(row=pdf_row_idx)
        await pilot.pause()
        modal.action_toggle_rule()
        await pilot.pause()
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert "Docs/PDFs" in str(trace_widget.render())
        # Cursor stayed at pdf_row_idx instead of jumping to row 0 during post-mutation retest
        assert table.cursor_row == pdf_row_idx

        # Remove fallback keyword rule so deleting policy 0 leaves only policy 1 (*.docx) shifted to index 0
        settings.KEYWORD_RULES = {}
        modal._on_rules_mutated(preserve_focus=True)
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert "Docs/PDFs" in str(trace_widget.render())
        assert _table_star_rows(table) == [0]

        # Delete policy 0 (*.pdf) with gated worker to verify shifted *.docx at index 0 NEVER gets ★
        table.move_cursor(row=0)
        await pilot.pause()
        gate_next["enabled"] = True
        started_event.clear()
        release_event.clear()

        modal.action_delete_rule()
        await pilot.pause()
        assert isinstance(app.screen, DeleteRuleConfirmModal)
        app.screen.dismiss(True)
        await pilot.pause()

        assert modal._winning_rule_identity is None
        assert _table_star_rows(table) == []
        assert started_event.wait(timeout=3.0)

        gate_next["enabled"] = False
        release_event.set()
        await app.workers.wait_for_complete()
        await pilot.pause()

        assert _table_star_rows(table) == []
        assert "No active rule matched." in str(trace_widget.render())
        assert worker_threads and all(tid != main_thread_id for tid in worker_threads)
        assert modal.audit_a11y_compliance()["violations"] == []


@pytest.mark.anyio
async def test_active_rule_manager_add_edit_enable_all_import_and_templates_auto_retest(
    tmp_path: Path,
) -> None:
    """Enable-all, edit, add, import, and template apply all auto-retest the active file without stealing cursor."""
    ws = tmp_path / "arm_all_mutations_ws"
    ws.mkdir()
    (ws / "receipt_april.pdf").write_text("April vendor receipt", encoding="utf-8")

    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    settings.POLICIES = [
        {
            "type": "pattern",
            "expression": "*.pdf",
            "target_path": "Docs/PDFs",
            "priority": 100,
            "enabled": False,
        }
    ]
    settings.KEYWORD_RULES = {"receipt": "Finance/Receipts"}

    app = AutoSorterTUI(settings=settings, base_dir=str(ws))
    modal = ActiveRuleManagerModal(settings)

    async with app.run_test(size=(100, 34)) as pilot:
        await pilot.pause()
        app.push_screen(modal)
        await pilot.pause()
        await app.workers.wait_for_complete()
        await pilot.pause()

        sel_test = modal.query_one("#select-test-file", Select)
        sel_test.value = "receipt_april.pdf"
        await pilot.pause(0.1)
        await app.workers.wait_for_complete()
        await pilot.pause()

        table = modal.query_one("#rules-table", DataTable)
        trace_widget = modal.query_one("#rule-detail-trace", Static)
        assert "Finance/Receipts" in str(trace_widget.render())

        # 1. action_enable_all_disabled -> disabled *.pdf policy activates and wins
        modal.action_enable_all_disabled()
        await pilot.pause()
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert "Docs/PDFs" in str(trace_widget.render())
        assert _table_star_rows(table) == [0]

        # 2. action_edit_rule -> edit target_path of winning policy, preserving cursor
        table.move_cursor(row=0)
        await pilot.pause()
        modal.action_edit_rule()
        await pilot.pause()
        assert isinstance(app.screen, RuleEditModal)
        editor = app.screen
        editor.query_one("#input-rule-target", Input).value = "Docs/UpdatedPDFs"
        editor.action_save()
        await pilot.pause()
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert "Docs/UpdatedPDFs" in str(trace_widget.render())

        # 3. action_add_rule -> add higher-priority policy; verify trace updates and cursor stays on row 1
        table.move_cursor(row=1)
        await pilot.pause()
        modal.action_add_rule()
        await pilot.pause()
        assert isinstance(app.screen, RuleEditModal)
        add_editor = app.screen
        add_editor.query_one("#select-rule-kind", Select).value = "policy"
        await pilot.pause()
        add_editor.query_one("#select-policy-type", Select).value = "pattern"
        add_editor.query_one("#input-rule-pattern", Input).value = "*.pdf"
        add_editor.query_one("#input-rule-target", Input).value = "Docs/TopPriority"
        add_editor.query_one("#input-policy-priority", Input).value = "200"
        add_editor.action_save()
        await pilot.pause()
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert "Docs/TopPriority" in str(trace_widget.render())
        assert table.cursor_row == 1

        # 4. action_import_rules -> imported higher-priority policy triggers auto-retest
        modal.action_import_rules()
        await pilot.pause()
        assert isinstance(app.screen, RuleImportModal)
        settings.POLICIES = [
            *settings.POLICIES,
            {
                "type": "pattern",
                "expression": "receipt_*.pdf",
                "target_path": "Imported/Receipts",
                "priority": 300,
                "enabled": True,
            },
        ]
        app.screen.dismiss({"imported": 1})
        await pilot.pause()
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert "Imported/Receipts" in str(trace_widget.render())

        # 5. action_browse_templates -> template mutation triggers auto-retest
        modal.action_browse_templates()
        await pilot.pause()
        assert isinstance(app.screen, TemplateGalleryModal)
        settings.POLICIES = [
            *settings.POLICIES,
            {
                "type": "pattern",
                "expression": "receipt_april.pdf",
                "target_path": "Templates/AprilReceipt",
                "priority": 400,
                "enabled": True,
            },
        ]
        app.screen.dismiss(True)
        await pilot.pause()
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert "Templates/AprilReceipt" in str(trace_widget.render())
        assert modal.audit_a11y_compliance()["violations"] == []


@pytest.mark.cross_platform
@pytest.mark.anyio
async def test_active_rule_manager_scope_switch_resets_tester_and_rediscovers_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Switching Target Scope clears prior test state, reloads scoped files, and resolves scoped eff_base."""
    import app.core.metadata as metadata_mod

    ws_a = tmp_path / "scope_a"
    ws_b = tmp_path / "scope_b"
    ws_a.mkdir()
    ws_b.mkdir()
    (ws_a / "alpha_invoice.txt").write_text("Alpha invoice text", encoding="utf-8")
    (ws_b / "beta_contract.txt").write_text("Beta legal contract", encoding="utf-8")

    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    settings.KEYWORD_RULES = {"invoice": "Global/Invoices"}
    scoped_b = settings.for_folder(str(ws_b), fallback_to_global=False)
    scoped_b.KEYWORD_RULES = {"contract": "ScopeB/Contracts"}
    settings.flush()

    observed_base_dirs: list[str | None] = []
    orig_explain = metadata_mod.explain_file_routing

    def _spy_explain(*args, **kwargs):
        observed_base_dirs.append(kwargs.get("base_dir"))
        return orig_explain(*args, **kwargs)

    monkeypatch.setattr(metadata_mod, "explain_file_routing", _spy_explain)

    app = AutoSorterTUI(settings=settings, base_dir=str(ws_a))
    modal = ActiveRuleManagerModal(settings)

    async with app.run_test(size=(100, 34)) as pilot:
        await pilot.pause()
        app.push_screen(modal)
        await pilot.pause()
        await app.workers.wait_for_complete()
        await pilot.pause()

        sel_test = modal.query_one("#select-test-file", Select)
        assert [rel for _iid, _sr, rel in modal._test_workspace_items] == [
            "alpha_invoice.txt"
        ]
        sel_test.value = "alpha_invoice.txt"
        await pilot.pause(0.1)
        await app.workers.wait_for_complete()
        await pilot.pause()

        trace_widget = modal.query_one("#rule-detail-trace", Static)
        assert trace_widget.display is True
        assert "Global/Invoices" in str(trace_widget.render())

        # Switch scope to ws_b via #select-rule-scope
        from app.core.rule_scopes import normalize_folder_scope_key

        expected_ws_b_scope = normalize_folder_scope_key(str(ws_b))
        sel_scope = modal.query_one("#select-rule-scope", Select)
        sel_scope.value = expected_ws_b_scope
        await pilot.pause()

        # Prior test state and trace are immediately cleared
        assert modal._selected_test_item is None
        assert modal._last_test_explanation is None
        assert modal._winning_rule_identity is None
        assert trace_widget.display is False
        table = modal.query_one("#rules-table", DataTable)
        assert _table_star_rows(table) == []

        # Wait for discovery of ws_b files
        await app.workers.wait_for_complete()
        await pilot.pause()

        assert sel_test.disabled is False
        assert [rel for _iid, _sr, rel in modal._test_workspace_items] == [
            "beta_contract.txt"
        ]

        # Select beta_contract.txt and verify scoped rule wins with ws_b base_dir
        observed_base_dirs.clear()
        sel_test.value = modal._test_workspace_items[0][0]
        await pilot.pause(0.1)
        await app.workers.wait_for_complete()
        await pilot.pause()

        assert trace_widget.display is True
        assert "ScopeB/Contracts" in str(trace_widget.render())
        assert observed_base_dirs and observed_base_dirs[-1] == expected_ws_b_scope


@pytest.mark.anyio
async def test_active_rule_manager_discards_stale_worker_results_via_generation_guards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Outdated file-test and discovery worker callbacks are dropped when generation counters advance."""
    import threading

    import app.core.metadata as metadata_mod

    ws = tmp_path / "arm_stale_ws"
    ws.mkdir()
    (ws / "receipt_april.pdf").write_text("April vendor receipt", encoding="utf-8")

    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    settings.POLICIES = [
        {
            "type": "pattern",
            "expression": "*.pdf",
            "target_path": "Docs/PDFs",
            "priority": 100,
            "enabled": True,
        }
    ]
    settings.KEYWORD_RULES = {"receipt": "Finance/Receipts"}

    first_started = threading.Event()
    release_first = threading.Event()
    call_count = {"n": 0}
    orig_explain = metadata_mod.explain_file_routing

    def _racy_explain(*args, **kwargs):
        call_count["n"] += 1
        idx = call_count["n"]
        res = orig_explain(*args, **kwargs)
        if idx == 1:
            first_started.set()
            release_first.wait(timeout=5.0)
        return res

    monkeypatch.setattr(metadata_mod, "explain_file_routing", _racy_explain)

    app = AutoSorterTUI(settings=settings, base_dir=str(ws))
    modal = ActiveRuleManagerModal(settings)

    async with app.run_test(size=(100, 34)) as pilot:
        await pilot.pause()
        app.push_screen(modal)
        await pilot.pause()
        await app.workers.wait_for_complete()
        await pilot.pause()

        # Start file test generation 1 (blocks inside _racy_explain)
        sel_test = modal.query_one("#select-test-file", Select)
        sel_test.value = "receipt_april.pdf"
        await pilot.pause()
        assert first_started.wait(timeout=3.0)
        stale_test_gen = modal._test_generation

        # Disable winning policy before generation 1 finishes -> advances generation and starts gen 2
        modal.action_toggle_rule()
        await pilot.pause()
        assert modal._test_generation > stale_test_gen

        # Release stale gen 1 worker and wait for all workers to settle
        release_first.set()
        await app.workers.wait_for_complete()
        await pilot.pause()

        # Final UI state must reflect gen 2 (Finance/Receipts), never stale gen 1 (Docs/PDFs)
        trace_widget = modal.query_one("#rule-detail-trace", Static)
        assert "Finance/Receipts" in str(trace_widget.render())
        assert "Docs/PDFs" not in str(trace_widget.render())

        # Direct stale generation calls to _apply_file_test_result and _apply_discovered_test_files are ignored
        stale_exp = orig_explain(
            "receipt_april.pdf",
            settings,
            abs_file_path=str(ws / "receipt_april.pdf"),
            base_dir=str(ws),
        )
        prev_exp = modal._last_test_explanation
        modal._apply_file_test_result(
            "receipt_april.pdf", stale_exp, stale_test_gen, jump_to_winner=True
        )
        assert modal._last_test_explanation is prev_exp

        prev_items = list(modal._test_workspace_items)
        stale_disc_gen = modal._discovery_generation - 1
        modal._apply_discovered_test_files(
            [("bogus.txt", str(ws), "bogus.txt")], stale_disc_gen
        )
        assert modal._test_workspace_items == prev_items
