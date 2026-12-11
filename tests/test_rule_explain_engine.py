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
    RuleEditModal,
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
