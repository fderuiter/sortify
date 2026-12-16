"""Tests for execution-ordered rule tables, glob masking, detail pane, rename previews, and key deduplication."""

from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
from pathlib import Path

import pytest
from textual.widgets import DataTable, Input, Static

from smart_autosorter.config import AppSettings, Settings
from smart_autosorter.core.policy_engine import (
    compute_active_rule_masking,
    is_masked_by,
)
from smart_autosorter.ui.modals.rules import (
    ActiveRuleManagerModal,
    RuleEditModal,
    RuleImportModal,
)
from smart_autosorter.ui.tui import AutoSorterTUI


def _run_cli(args: list[str]) -> tuple[int, str, str]:
    """Run smart-autosorter CLI in a subprocess with keyring disabled."""
    env = dict(os.environ)
    env["PYTHON_KEYRING_BACKEND"] = "keyring.backends.fail.Keyring"
    proc = subprocess.run(
        [sys.executable, "-m", "smart_autosorter.main", *args],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    return proc.returncode, proc.stdout, proc.stderr


# ---------------------------------------------------------------------------
# AC 2 & AC 3: Wildcard glob containment in is_masked_by & Settings.validate_policies
# ---------------------------------------------------------------------------


def test_is_masked_by_wildcard_glob_containment_and_disjoint_extensions(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Wildcard globs (*, ?, [...]) are evaluated accurately with zero false warnings on disjoint extensions."""
    # AC 2: Screenshot* (priority 82) masks Screenshot_2026* (priority 75)
    assert (
        is_masked_by(
            {"type": "pattern", "expression": "Screenshot*", "priority": 82},
            {"type": "pattern", "expression": "Screenshot_2026*", "priority": 75},
        )
        is True
    )
    assert (
        is_masked_by(
            {"type": "pattern", "expression": "Screenshot_2026*", "priority": 82},
            {"type": "pattern", "expression": "Screenshot*", "priority": 75},
        )
        is False
    )

    # AC 2: *.mp3 masks podcast_episode.mp3
    assert (
        is_masked_by(
            {"type": "pattern", "expression": "*.mp3", "priority": 80},
            {"type": "pattern", "expression": "podcast_episode.mp3", "priority": 70},
        )
        is True
    )
    assert (
        is_masked_by(
            {"type": "pattern", "expression": "*.mp3", "priority": 80},
            {"type": "override", "expression": "podcast_episode.mp3", "priority": 70},
        )
        is True
    )

    # AC 3: *.pdf at priority 85 does NOT mask *.pdf.bak at priority 75
    assert (
        is_masked_by(
            {"type": "pattern", "expression": "*.pdf", "priority": 85},
            {"type": "pattern", "expression": "*.pdf.bak", "priority": 75},
        )
        is False
    )
    assert (
        is_masked_by(
            {"type": "pattern", "expression": ".pdf", "priority": 85},
            {"type": "pattern", "expression": "*.pdf.bak", "priority": 75},
        )
        is False
    )

    # ? and [...] wildcard containment
    assert (
        is_masked_by(
            {"type": "pattern", "expression": "report_?.pdf", "priority": 80},
            {"type": "pattern", "expression": "report_1.pdf", "priority": 70},
        )
        is True
    )
    assert (
        is_masked_by(
            {"type": "pattern", "expression": "report_[0-9].pdf", "priority": 80},
            {"type": "pattern", "expression": "report_[1-5].pdf", "priority": 70},
        )
        is True
    )
    assert (
        is_masked_by(
            {"type": "pattern", "expression": "report_[0-9].pdf", "priority": 80},
            {"type": "pattern", "expression": "report_[a-z].pdf", "priority": 70},
        )
        is False
    )

    # AC 3: Settings.validate_policies emits zero overlap warnings for *.pdf vs *.pdf.bak
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        Settings(
            POLICIES=[
                {
                    "type": "pattern",
                    "expression": "*.pdf",
                    "target_path": "Docs/PDF",
                    "priority": 85,
                },
                {
                    "type": "pattern",
                    "expression": "*.pdf.bak",
                    "target_path": "Backups/PDF",
                    "priority": 75,
                },
            ]
        )
    assert "Rule overlap detected" not in caplog.text


# ---------------------------------------------------------------------------
# AC 1 & AC 4: Execution order, precedence labels, and docked detail pane
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_active_rule_manager_execution_order_and_detail_pane(
    tmp_path: Path,
) -> None:
    """Priority 0 policy renders above keyword rule, disabled rows render last, and detail pane shows rename & masking."""
    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    settings.AI_CONSENT_GRANTED = False
    settings.POLICIES = [
        {
            "type": "pattern",
            "expression": "*.pdf",
            "target_path": "Docs/PDF",
            "priority": 85,
            "enabled": True,
        },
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
        {
            "type": "pattern",
            "expression": "*.pdf.bak",
            "target_path": "Backups/PDF",
            "priority": 75,
            "enabled": True,
        },
        {
            "type": "keyword",
            "expression": "invoice",
            "target_path": "PolicyZero/Invoices",
            "rename_pattern": "2026_{stem}{extension}",
            "priority": 0,
            "enabled": True,
        },
    ]
    settings.KEYWORD_RULES = {"invoice": "Keywords/Invoices"}
    settings.DISABLED_KEYWORD_RULES = {"draft_book": "Drafts/Books"}

    mask_map = compute_active_rule_masking(settings)
    assert mask_map.get(("policy", 2)) == "Screenshot*"
    assert mask_map.get(("policy", 3)) is None
    assert mask_map.get(("keyword", "invoice")) == "invoice"

    app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path))
    modal = ActiveRuleManagerModal(settings)

    # Verify desktop and compact 80x24 sizes both mount cleanly
    async with app.run_test(size=(110, 34)) as pilot:
        await pilot.pause()
        app.push_screen(modal)
        await pilot.pause()

        table = modal.query_one("#rules-table", DataTable)
        assert table.row_count == 7

        # Verify exact execution order: Policies (85, 82, 75, 75, 0) -> Keyword -> Disabled
        rows = modal._rules_data
        assert [r["pattern"] for r in rows] == [
            "*.pdf",
            "Screenshot*",
            "Screenshot_2026*",
            "*.pdf.bak",
            "invoice",
            "invoice",
            "draft_book",
        ]
        assert rows[4]["kind"] == "policy"
        assert rows[4]["priority"] == 0
        assert rows[4]["precedence_label"] == "Policy (0)"
        assert rows[4]["execution_order"] == 5

        assert rows[5]["kind"] == "keyword"
        assert rows[5]["precedence_label"] == "Keyword"
        assert rows[5]["execution_order"] == 6
        assert rows[5]["masked_by"] == "invoice"

        assert rows[6]["enabled"] is False
        assert rows[6]["precedence_label"] == "Disabled"
        assert rows[6]["execution_order"] is None

        # Verify Screenshot_2026* is masked by Screenshot*, while *.pdf.bak is Active
        assert rows[2]["masked_by"] == "Screenshot*"
        assert rows[3]["masked_by"] is None
        assert rows[3]["status"] == "Active"

        # Verify accurate masking announcement (does not falsely say "policy rule(s)")
        joined_ann = " ".join(a["message"] for a in modal.announcements)
        assert "2 rule(s) masked" in joined_ann

        # Move cursor to row 4 (Priority 0 policy with rename_pattern)
        table.move_cursor(row=4)
        await pilot.pause()

        step_txt = str(modal.query_one("#rule-detail-step", Static).render())
        rename_txt = str(modal.query_one("#rule-detail-rename", Static).render())
        mask_txt = str(modal.query_one("#rule-detail-masking", Static).render())

        assert "#5 of 6 active rules" in step_txt
        assert "Priority 0" in step_txt
        assert "2026_{stem}{extension}" in rename_txt
        assert "2026_vendor_invoice_2026.txt" in rename_txt
        assert "Shadows active Keyword rule 'invoice'" in mask_txt

        # Verify table cell shows [rename] indicator for policy with rename_pattern
        row4_cells = [str(c) for c in table.get_row_at(4)]
        assert "[rename]" in row4_cells[5]

        # Move cursor to row 6 (Disabled) and verify detail pane updates
        table.move_cursor(row=6)
        await pilot.pause()
        step_disabled = str(modal.query_one("#rule-detail-step", Static).render())
        assert "Disabled" in step_disabled
        assert modal.query_one("#rule-detail-rename", Static).display is False


@pytest.mark.anyio
async def test_active_rule_manager_compact_80x24_renders_detail_pane(
    tmp_path: Path,
) -> None:
    """ActiveRuleManagerModal stays legible with detail pane visible on an 80x24 terminal."""
    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    settings.AI_CONSENT_GRANTED = False
    settings.POLICIES = [
        {
            "type": "keyword",
            "expression": "invoice",
            "target_path": "PolicyZero/Invoices",
            "rename_pattern": "2026_{stem}{extension}",
            "priority": 0,
            "enabled": True,
        }
    ]
    settings.KEYWORD_RULES = {"invoice": "Keywords/Invoices"}

    app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path))
    modal = ActiveRuleManagerModal(settings)

    async with app.run_test(size=(80, 24)) as pilot:
        await pilot.pause()
        app.push_screen(modal)
        await pilot.pause()

        pane = modal.query_one("#rule-detail-pane")
        assert pane.region.height >= 3
        rename_txt = str(modal.query_one("#rule-detail-rename", Static).render())
        assert "2026_{stem}{extension}" in rename_txt


# ---------------------------------------------------------------------------
# AC 1 & AC 4: CLI `rules list` execution order & `rename_pattern`
# ---------------------------------------------------------------------------


def test_cli_rules_list_execution_order_precedence_and_rename_pattern(
    tmp_path: Path,
) -> None:
    """CLI `rules list` orders active rules by runtime precedence, places disabled last, and exposes rename_pattern."""
    settings_path = tmp_path / "settings.json"
    settings = AppSettings(filepath=str(settings_path))
    settings.AI_CONSENT_GRANTED = False
    settings.POLICIES = [
        {
            "type": "keyword",
            "expression": "invoice",
            "target_path": "PolicyZero/Invoices",
            "rename_pattern": "2026_{stem}{extension}",
            "priority": 0,
            "enabled": True,
        },
        {
            "type": "compliance",
            "expression": "secret_doc",
            "target_path": "Compliance/Vault",
            "priority": 10,
            "enabled": True,
        },
        {
            "type": "pattern",
            "expression": "*.bak",
            "target_path": "Backups",
            "priority": 50,
            "enabled": False,
        },
    ]
    settings.LEARNED_RULES = {"quarterly": "Finance/Quarterly"}
    settings.KEYWORD_RULES = {"invoice": "Keywords/Invoices"}
    settings.DISABLED_KEYWORD_RULES = {"old_kw": "Archive/Old"}
    settings.EXTENSION_CATEGORIES = {"Documents": [".txt"]}
    settings._save()
    settings.flush()

    rc_json, out_json, err_json = _run_cli(
        ["rules", "list", "--settings-file", str(settings_path), "--json"]
    )
    assert rc_json == 0, err_json
    payload = json.loads(out_json)
    rules = payload["rules"]

    # Expected order: Pre-Policy -> Learned -> Post-Policy (prio 0) -> Keyword -> Extension -> Disabled
    ordered_stages = [(r["precedence"], r["pattern"]) for r in rules]
    assert ordered_stages == [
        ("Pre-Policy", "secret_doc"),
        ("Learned", "quarterly"),
        ("Policy", "invoice"),
        ("Keyword", "invoice"),
        ("Extension", ".txt"),
        ("Disabled", "*.bak"),
        ("Disabled", "old_kw"),
    ]
    assert rules[2]["rename_pattern"] == "2026_{stem}{extension}"
    assert rules[2]["execution_order"] == 3
    assert rules[3]["execution_order"] == 4
    assert rules[3]["masked_by"] == "invoice"
    assert rules[5]["execution_order"] is None
    assert rules[6]["execution_order"] is None

    rc_txt, out_txt, err_txt = _run_cli(
        ["rules", "list", "--settings-file", str(settings_path)]
    )
    assert rc_txt == 0, err_txt
    assert "[Pre-Policy]" in out_txt
    assert "[Learned]" in out_txt
    assert "[Policy]" in out_txt
    assert "[Keyword]" in out_txt
    assert "[Extension]" in out_txt
    assert "[rename=2026_{stem}{extension}]" in out_txt
    assert out_txt.index("PolicyZero/Invoices") < out_txt.index("Keywords/Invoices")


# ---------------------------------------------------------------------------
# AC 4: `rename_pattern` in RuleImportModal and CLI `rules import --dry-run`
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_rule_import_modal_and_cli_dry_run_show_rename_pattern(
    tmp_path: Path,
) -> None:
    """RuleImportModal and CLI `rules import --dry-run` both display rename_pattern for imported policies."""
    import_file = tmp_path / "rules_export.json"
    import_file.write_text(
        json.dumps(
            {
                "format": "sortify_rules",
                "version": 1,
                "keyword_rules": {},
                "policies": [
                    {
                        "type": "keyword",
                        "expression": "invoice",
                        "target_path": "Finance/Invoices",
                        "rename_pattern": "2026_{stem}{extension}",
                        "priority": 75,
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    # 1. CLI `rules import --dry-run`
    settings_path = tmp_path / "settings.json"
    rc, out, err = _run_cli(
        [
            "rules",
            "import",
            str(import_file),
            "--dry-run",
            "--settings-file",
            str(settings_path),
        ]
    )
    assert rc == 0, err
    assert "2026_{stem}{extension}" in out

    # 2. TUI RuleImportModal
    settings = AppSettings(filepath=str(settings_path))
    settings.AI_CONSENT_GRANTED = False
    app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path))
    modal = RuleImportModal(settings)

    async with app.run_test(size=(120, 35)) as pilot:
        await pilot.pause()
        app.push_screen(modal)
        await pilot.pause()

        modal.query_one("#input-rule-file-path", Input).value = str(import_file)
        modal.action_parse_file()
        await pilot.pause()

        dt_pol = modal.query_one("#dt-imported-policies", DataTable)
        col_labels = [str(c.label) for c in dt_pol.columns.values()]
        assert "Rename Pattern" in col_labels
        row0 = [str(cell) for cell in dt_pol.get_row_at(0)]
        assert "2026_{stem}{extension}" in row0


# ---------------------------------------------------------------------------
# AC 5: Deduplication across active and disabled maps on add, edit, and toggle
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_active_rule_manager_deduplicates_keyword_on_add_edit_and_toggle(
    tmp_path: Path,
) -> None:
    """Adding or renaming ebook/guide clears stale disabled entries so toggling retains the active folder."""
    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    settings.AI_CONSENT_GRANTED = False
    settings.KEYWORD_RULES = {"manual": "Docs/Guides"}
    settings.DISABLED_KEYWORD_RULES = {
        "ebook": "Old/Books",
        "guide": "Old/Guides",
    }

    app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path))
    modal = ActiveRuleManagerModal(settings)

    async with app.run_test(size=(100, 30)) as pilot:
        await pilot.pause()
        app.push_screen(modal)
        await pilot.pause()

        # 1. Add active keyword 'ebook' -> 'Library/Ebooks': must clear stale disabled 'ebook'
        modal.action_add_rule()
        await pilot.pause()
        assert isinstance(app.screen, RuleEditModal)
        editor = app.screen
        editor.query_one("#input-rule-pattern", Input).value = "ebook"
        editor.query_one("#input-rule-target", Input).value = "Library/Ebooks"
        editor.action_save()
        await pilot.pause()

        assert settings.KEYWORD_RULES["ebook"] == "Library/Ebooks"
        assert "ebook" not in settings.DISABLED_KEYWORD_RULES

        # Toggle 'ebook' off and back on -> retains 'Library/Ebooks'
        table = modal.query_one("#rules-table", DataTable)
        ebook_idx = next(
            i for i, r in enumerate(modal._rules_data) if r["pattern"] == "ebook"
        )
        table.move_cursor(row=ebook_idx)
        await pilot.pause()
        modal.action_toggle_rule()
        await pilot.pause()
        assert "ebook" not in settings.KEYWORD_RULES
        assert settings.DISABLED_KEYWORD_RULES["ebook"] == "Library/Ebooks"

        ebook_idx_dis = next(
            i for i, r in enumerate(modal._rules_data) if r["pattern"] == "ebook"
        )
        table.move_cursor(row=ebook_idx_dis)
        await pilot.pause()
        modal.action_toggle_rule()
        await pilot.pause()
        assert settings.KEYWORD_RULES["ebook"] == "Library/Ebooks"
        assert "ebook" not in settings.DISABLED_KEYWORD_RULES

        # 2. Rename active 'manual' -> 'guide' ('Docs/Guides'): must clear stale disabled 'guide'
        manual_idx = next(
            i for i, r in enumerate(modal._rules_data) if r["pattern"] == "manual"
        )
        table.move_cursor(row=manual_idx)
        await pilot.pause()
        modal.action_edit_rule()
        await pilot.pause()
        assert isinstance(app.screen, RuleEditModal)
        editor2 = app.screen
        editor2.query_one("#input-rule-pattern", Input).value = "guide"
        editor2.query_one("#input-rule-target", Input).value = "Docs/Guides"
        editor2.action_save()
        await pilot.pause()

        assert settings.KEYWORD_RULES["guide"] == "Docs/Guides"
        assert "guide" not in settings.DISABLED_KEYWORD_RULES
        assert "manual" not in settings.KEYWORD_RULES

        # Toggle 'guide' off and back on -> retains 'Docs/Guides'
        guide_idx = next(
            i for i, r in enumerate(modal._rules_data) if r["pattern"] == "guide"
        )
        table.move_cursor(row=guide_idx)
        await pilot.pause()
        modal.action_toggle_rule()
        await pilot.pause()
        assert settings.DISABLED_KEYWORD_RULES["guide"] == "Docs/Guides"
        assert "guide" not in settings.KEYWORD_RULES

        guide_idx_dis = next(
            i for i, r in enumerate(modal._rules_data) if r["pattern"] == "guide"
        )
        table.move_cursor(row=guide_idx_dis)
        await pilot.pause()
        modal.action_toggle_rule()
        await pilot.pause()
        assert settings.KEYWORD_RULES["guide"] == "Docs/Guides"
        assert "guide" not in settings.DISABLED_KEYWORD_RULES


def test_compute_active_rule_masking_details_single_pass_and_shadows_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Single-pass masking matches compute_active_rule_masking, preserves shadows order, and avoids a second sweep."""
    import smart_autosorter.core.policy_engine as pe

    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    settings.AI_CONSENT_GRANTED = False
    settings.POLICIES = [
        {
            "type": "pattern",
            "expression": "Screenshot*",
            "target_path": "Media/Screenshots",
            "priority": 95,
            "enabled": True,
        },
        {
            "type": "pattern",
            "expression": "Screenshot_2026*",
            "target_path": "Screenshots/2026",
            "priority": 92,
            "enabled": True,
        },
        {
            "type": "pattern",
            "expression": "Screenshot_2026_Q1*",
            "target_path": "Screenshots/Q1",
            "priority": 75,
            "enabled": True,
        },
        {
            "type": "keyword",
            "expression": "invoice",
            "target_path": "Policies/Invoices",
            "priority": 10,
            "enabled": True,
        },
        {
            "type": "pattern",
            "expression": "*.pdf",
            "target_path": "Docs/PDF",
            "priority": 50,
            "enabled": True,
        },
    ]
    settings.LEARNED_RULES = {"screenshot_2026_learned": "Learned/Screens"}
    settings.KEYWORD_RULES = {"invoice": "Keywords/Invoices", "receipt": "Receipts"}

    real_is_masked_by = pe.is_masked_by
    calls = 0

    def _counting_is_masked_by(high: dict, low: dict) -> bool:
        nonlocal calls
        calls += 1
        return real_is_masked_by(high, low)

    monkeypatch.setattr(pe, "is_masked_by", _counting_is_masked_by)

    masked_details, shadows_map = pe.compute_active_rule_masking_details(settings)
    single_pass_calls = calls
    assert single_pass_calls > 0

    masked_compat = pe.compute_active_rule_masking(settings)
    assert masked_details == masked_compat

    # Broad pre-policy Screenshot* shadows Screenshot_2026* (pre-policy),
    # then Screenshot_2026_Q1* (post-policy) in exact runtime evaluation order.
    assert shadows_map[("policy", 0)] == [("policy", 1), ("policy", 2)]
    assert shadows_map[("policy", 3)] == [("keyword", "invoice")]

    # _load_rules_data must execute exactly one pairwise sweep (same count as compute_active_rule_masking_details)
    calls = 0
    modal = ActiveRuleManagerModal(settings)
    rows = modal._load_rules_data()
    assert calls == single_pass_calls

    screenshot_row = next(r for r in rows if r["pattern"] == "Screenshot*")
    assert [s["pattern"] for s in screenshot_row["shadows"]] == [
        "Screenshot_2026*",
        "Screenshot_2026_Q1*",
    ]
    assert "_mask_rule" not in screenshot_row
