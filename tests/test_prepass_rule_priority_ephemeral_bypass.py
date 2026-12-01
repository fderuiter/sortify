"""Regression and acceptance tests for pre-pass rule priority barriers and ephemeral bypass."""

from __future__ import annotations

import io
from pathlib import Path
from unittest.mock import patch

import pytest
from reportlab.pdfgen import canvas
from textual.widgets import Checkbox, Input, Select

from app.config import AppSettings
from app.core.daemon import ContinuousWatchdogDaemon
from app.core.db_conn import get_db_connection
from app.core.extractor import extract_file_text, get_file_hash
from app.core.jev_classifier import JevClassificationResult
from app.core.metadata import MetadataPass, evaluate_static_file_routing
from app.core.pipeline import SortPipeline
from app.core.policy_engine import PolicyEngine
from app.core.session import AppSession
from app.ui.modals.drop_zone import DropZoneModal
from app.ui.modals.rules import RuleEditModal
from app.ui.tui import AutoSorterTUI


@pytest.fixture(autouse=True)
def _isolated_app_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Isolate app store directory per test and suppress session recovery prompts."""
    import app.core.session_catalog

    app_dir = tmp_path / ".autosorter_test_store"
    app_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("AUTOSORTER_APP_DIR", str(app_dir))
    monkeypatch.setattr(
        app.core.session_catalog, "find_abandoned_sessions", lambda *_a, **_k: []
    )


def _write_pdf(path: Path, text: str) -> Path:
    """Write a valid single-page PDF with embedded text extractable via pypdf."""
    buf = io.BytesIO()
    pdf = canvas.Canvas(buf)
    pdf.drawString(48, 720, text)
    pdf.showPage()
    pdf.save()
    path.write_bytes(buf.getvalue())
    return path


def _flatten_plan_destinations(plan_obj: object) -> dict[str, str]:
    """Return ``{filename: relative_target_folder}`` from a SortingPlan or nested dict."""
    raw = plan_obj.plan if hasattr(plan_obj, "plan") else plan_obj
    destinations: dict[str, str] = {}

    def _walk(node: object, prefix: str) -> None:
        if hasattr(node, "plan") and isinstance(node.plan, dict):
            node = node.plan
        if not isinstance(node, dict):
            return
        for key, value in node.items():
            if isinstance(value, dict) and value.get("__type__") == "file":
                destinations[str(key)] = prefix
            elif isinstance(value, dict) or hasattr(value, "plan"):
                next_prefix = f"{prefix}/{key}" if prefix else str(key)
                _walk(value, next_prefix)

    _walk(raw, "")
    return destinations


def test_rule_inspects_content_and_static_policy_barrier(tmp_path: Path) -> None:
    """AC 1 & Req 1-2: rule_inspects_content identifies active content policies and halts static evaluation."""
    assert PolicyEngine.rule_inspects_content(
        {"type": "keyword", "expression": "AcmeCorp", "enabled": True}
    )
    assert PolicyEngine.rule_inspects_content(
        {
            "type": "keyword",
            "expression": r"Acme\s+Corp",
            "regex": True,
            "enabled": True,
        }
    )
    assert PolicyEngine.rule_inspects_content(
        {"type": "action", "expression": "confidential", "action": "archive"}
    )
    assert PolicyEngine.rule_inspects_content(
        {"type": "unarchive", "expression": "manifest_token", "action": "unarchive"}
    )
    assert PolicyEngine.rule_inspects_content(
        {"type": "duplicate", "expression": "ledger_entry", "action": "trash"}
    )

    # Disabled, metadata-only, and pure filename pattern/glob policies remain static
    assert not PolicyEngine.rule_inspects_content(
        {"type": "keyword", "expression": "AcmeCorp", "enabled": False}
    )
    assert not PolicyEngine.rule_inspects_content(
        {"type": "size", "expression": "> 10KB", "enabled": True}
    )
    assert not PolicyEngine.rule_inspects_content(
        {"type": "pattern", "expression": "*.pdf", "enabled": True}
    )
    assert not PolicyEngine.rule_inspects_content(
        {"type": "pattern", "expression": r"^scan_\d+\.pdf$", "regex": True}
    )
    assert not PolicyEngine.rule_inspects_content(
        {"type": "unarchive", "expression": "*.zip", "action": "unarchive"}
    )
    assert not PolicyEngine.rule_inspects_content(
        {"type": "duplicate", "expression": "*", "action": "trash"}
    )

    sample_pdf = _write_pdf(tmp_path / "scan_001.pdf", "Statement for AcmeCorp")
    policies = [
        {
            "type": "keyword",
            "expression": "AcmeCorp",
            "target_path": "Clients/Acme",
            "priority": 95,
            "enabled": True,
        },
        {
            "type": "pattern",
            "expression": "*.pdf",
            "target_path": "Documents/PDFs",
            "priority": 10,
            "enabled": True,
        },
    ]
    eval_res = PolicyEngine.evaluate_policies(
        str(sample_pdf),
        "",
        "[STATUS:STATIC]",
        policies,
        return_halting=True,
    )
    assert isinstance(eval_res, tuple)
    matched_static, halted_static = eval_res
    assert matched_static is None
    assert halted_static is True


def test_high_priority_content_policy_precedes_lower_priority_extension_fallback(
    tmp_path: Path,
) -> None:
    """AC 2 & Req 3: SortPipeline.plan(run_metadata_pass=True) routes scan_001.pdf to Clients/Acme at priority 95 over *.pdf at priority 10."""
    ws = tmp_path / "workspace"
    ws.mkdir()
    _write_pdf(ws / "scan_001.pdf", "Quarterly retainer invoice for AcmeCorp Global")
    _write_pdf(ws / "scan_002.pdf", "General office supply receipt")

    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    settings.KEYWORD_RULES = {}
    settings.LEARNED_RULES = {}
    settings.POLICIES = [
        {
            "type": "keyword",
            "expression": "AcmeCorp",
            "target_path": "Clients/Acme",
            "priority": 95,
            "enabled": True,
        },
        {
            "type": "pattern",
            "expression": "*.pdf",
            "target_path": "Documents/PDFs",
            "priority": 10,
            "enabled": True,
        },
    ]

    session = AppSession(settings, base_dir=str(ws))
    try:
        pipeline = SortPipeline(session, base_dir=str(ws), settings=settings)
        plan = pipeline.plan(run_metadata_pass=True)
        session.db_worker.execute_write(lambda: None)

        dests = _flatten_plan_destinations(plan)
        assert dests["scan_001.pdf"] == "Clients/Acme"
        assert dests["scan_002.pdf"] == "Documents/PDFs"

        doc_row = session.db.get_document(str(ws), "scan_001.pdf")
        assert doc_row is not None
        assert "AcmeCorp" in str(doc_row["extracted_text"])
        assert doc_row["extracted_text"] != "[STATUS:BYPASSED]"
    finally:
        session.close()


@pytest.mark.anyio
async def test_keyword_and_learned_rules_across_batch_daemon_and_rule_edit_modal(
    tmp_path: Path,
) -> None:
    """AC 3 & Req 4-5: Batch sorts, ContinuousWatchdogDaemon, and RuleEditModal align on document-text keyword and promoted learned rules."""
    # 1. KEYWORD_RULES order barrier: earlier body keyword ("acmecorp") beats later filename keyword ("scan")
    batch_ws = tmp_path / "batch_ws"
    batch_ws.mkdir()
    _write_pdf(batch_ws / "scan_001.pdf", "Master Services Agreement with AcmeCorp")

    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    settings.KEYWORD_RULES = {
        "acmecorp": "Clients/Acme",
        "scan": "Generic/Scans",
    }
    settings.LEARNED_RULES = {}
    settings.POLICIES = []

    static_target, _, static_halted = evaluate_static_file_routing(
        str(batch_ws / "scan_001.pdf"), settings
    )
    assert static_target is None
    assert static_halted is True

    # Live preview in RuleEditModal (both plain keyword rule and promoted regex learned rule)
    tui_app = AutoSorterTUI(settings=settings, base_dir=str(batch_ws))
    kw_modal = RuleEditModal(
        rule_kind="keyword",
        pattern="acmecorp",
        target_folder="Clients/Acme",
        settings=settings,
        base_dir=str(batch_ws),
    )
    learned_regex_modal = RuleEditModal(
        rule_kind="learned",
        pattern=r"AcmeCorp",
        target_folder="Clients/Acme",
        policy={"type": "keyword", "expression": r"AcmeCorp", "regex": True},
        settings=settings,
        base_dir=str(batch_ws),
    )
    saved_promoted_rule: dict | None = None
    async with tui_app.run_test(size=(100, 32)) as pilot:
        await pilot.pause()
        await tui_app.push_screen(kw_modal)
        await pilot.pause()
        kw_draft = kw_modal._read_draft_state()
        assert kw_modal._matches_draft(kw_draft, str(batch_ws), "scan_001.pdf") is True
        kw_modal.dismiss(None)
        await pilot.pause()

        holder: list[dict | None] = []
        await tui_app.push_screen(learned_regex_modal, callback=holder.append)
        await pilot.pause()
        learned_regex_modal.query_one("#select-rule-kind", Select).value = "learned"
        learned_regex_modal.query_one("#chk-rule-regex", Checkbox).value = True
        learned_regex_modal.query_one("#input-rule-pattern", Input).value = r"AcmeCorp"
        learned_regex_modal.query_one(
            "#input-rule-target", Input
        ).value = "Clients/Acme"
        await pilot.pause()
        lr_draft = learned_regex_modal._read_draft_state()
        assert (
            learned_regex_modal._matches_draft(lr_draft, str(batch_ws), "scan_001.pdf")
            is True
        )
        learned_regex_modal.action_save()
        await pilot.pause()
        if holder:
            saved_promoted_rule = holder[0]

    assert saved_promoted_rule is not None
    assert saved_promoted_rule["is_policy"] is True
    assert saved_promoted_rule["policy"]["type"] == "keyword"
    assert saved_promoted_rule["policy"]["regex"] is True

    # Batch SortPipeline.run() routes scan_001.pdf to Clients/Acme (not Generic/Scans)
    batch_session = AppSession(settings, base_dir=str(batch_ws))
    try:
        batch_pipeline = SortPipeline(
            batch_session, base_dir=str(batch_ws), settings=settings
        )
        batch_outcome = batch_pipeline.run()
        assert batch_outcome is not None
        assert (batch_ws / "Clients" / "Acme" / "scan_001.pdf").is_file()
    finally:
        batch_session.close()

    # ContinuousWatchdogDaemon._triage_file_path() routes identically even if JEV classifies the filename
    daemon_ws = tmp_path / "daemon_ws"
    daemon_ws.mkdir()
    daemon_pdf = _write_pdf(
        daemon_ws / "scan_001.pdf", "Master Services Agreement with AcmeCorp"
    )
    daemon_settings = AppSettings(filepath=str(tmp_path / "daemon_settings.json"))
    daemon_settings.KEYWORD_RULES = {
        "acmecorp": "Clients/Acme",
        "scan": "Generic/Scans",
    }
    daemon_settings.LEARNED_RULES = {}
    daemon_settings.POLICIES = []
    daemon_settings._save()

    daemon = ContinuousWatchdogDaemon(
        settings=daemon_settings,
        base_dir=str(daemon_ws),
    )
    daemon._is_running = True
    fake_jev = JevClassificationResult(
        category="Unrelated JEV Category",
        sensitivity_rating="LOW",
        sensitivity_score=0.1,
        archival_priority=2,
        archival_priority_score=0.5,
        confidence=0.92,
        is_classified=True,
    )
    try:
        with patch(
            "app.core.jev_classifier.JevClassifierEngine.classify",
            return_value=fake_jev,
        ):
            await daemon._triage_file_path(str(daemon_pdf))
        assert (daemon_ws / "Clients" / "Acme" / "scan_001.pdf").is_file()
    finally:
        daemon.stop()

    # Higher-priority content policy also blocks static LEARNED_RULES in pre-pass
    learned_ws = tmp_path / "learned_ws"
    learned_ws.mkdir()
    _write_pdf(learned_ws / "invoice_2026.pdf", "Confidential engagement for AcmeCorp")
    learned_settings = AppSettings(filepath=str(tmp_path / "learned_settings.json"))
    learned_settings.LEARNED_RULES = {"invoice": "Generic/Invoices"}
    learned_settings.KEYWORD_RULES = {}
    learned_settings.POLICIES = [
        {
            "type": "keyword",
            "expression": "AcmeCorp",
            "target_path": "Clients/Acme",
            "priority": 95,
            "enabled": True,
        }
    ]
    learned_session = AppSession(learned_settings, base_dir=str(learned_ws))
    try:
        learned_pipeline = SortPipeline(
            learned_session, base_dir=str(learned_ws), settings=learned_settings
        )
        learned_plan = learned_pipeline.plan(run_metadata_pass=True)
        learned_dests = _flatten_plan_destinations(learned_plan)
        assert learned_dests["invoice_2026.pdf"] == "Clients/Acme"
    finally:
        learned_session.close()


def test_top_priority_static_policies_bypass_extraction_without_sqlite_poisoning(
    tmp_path: Path,
) -> None:
    """AC 4 & Req 6: Top-priority metadata/filename policies bypass extraction ephemerally without writing [STATUS:BYPASSED] to SQLite."""
    ws = tmp_path / "top_static_ws"
    ws.mkdir()
    _write_pdf(
        ws / "top_contract.pdf", "Body mentions AcmeCorp but top filename rule wins"
    )
    _write_pdf(ws / "large_statement.pdf", "Body mentions AcmeCorp but size rule wins")

    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    settings.KEYWORD_RULES = {}
    settings.LEARNED_RULES = {}
    settings.POLICIES = [
        {
            "type": "pattern",
            "expression": "top_*.pdf",
            "target_path": "FastPath/TopPattern",
            "priority": 98,
            "enabled": True,
        },
        {
            "type": "size",
            "expression": ">= 1B",
            "target_path": "FastPath/SizedDocs",
            "priority": 95,
            "enabled": True,
        },
        {
            "type": "keyword",
            "expression": "AcmeCorp",
            "target_path": "Clients/Acme",
            "priority": 50,
            "enabled": True,
        },
    ]

    session = AppSession(settings, base_dir=str(ws))
    try:
        pipeline = SortPipeline(session, base_dir=str(ws), settings=settings)
        with patch(
            "app.core.extractor.extract_file_text", wraps=extract_file_text
        ) as spy_extract:
            plan = pipeline.plan(run_metadata_pass=True)
            assert spy_extract.call_count == 0

        session.db_worker.execute_write(lambda: None)
        dests = _flatten_plan_destinations(plan)
        assert dests["top_contract.pdf"] == "FastPath/TopPattern"
        assert dests["large_statement.pdf"] == "FastPath/SizedDocs"

        conn = get_db_connection(session.db.db_path)
        bypassed_rows = conn.execute(
            "SELECT filepath, extracted_text FROM documents WHERE extracted_text LIKE '[STATUS:BYPASSED]%'"
        ).fetchall()
        assert bypassed_rows == []
    finally:
        session.close()

    # DropZoneModal._is_supported_file still accepts supported PDFs when content policies defer
    drop_settings = AppSettings(filepath=str(tmp_path / "drop_settings.json"))
    drop_settings.POLICIES = [
        {
            "type": "keyword",
            "expression": "AcmeCorp",
            "target_path": "Clients/Acme",
            "priority": 95,
            "enabled": True,
        }
    ]
    dz_modal = DropZoneModal(settings=drop_settings, base_dir=str(ws))
    unmatched_pdf = _write_pdf(ws / "drop_candidate.pdf", "Candidate drop file")
    assert dz_modal._is_supported_file(str(unmatched_pdf)) is True


def test_rescan_heals_legacy_status_bypassed_cache_and_populates_tfidf(
    tmp_path: Path,
) -> None:
    """AC 5 & Req 7: Rescanning a file with a legacy [STATUS:BYPASSED] row extracts text and populates tfidf_doc_terms."""
    ws = tmp_path / "heal_ws"
    ws.mkdir()
    pdf_path = _write_pdf(
        ws / "scan_legacy.pdf",
        "QuantumLedger Architecture Specification and Cryptographic Audit",
    )
    real_hash = get_file_hash(str(pdf_path))

    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    settings.KEYWORD_RULES = {}
    settings.LEARNED_RULES = {}
    settings.POLICIES = [
        {
            "type": "keyword",
            "match_mode": "all",
            "conditions": [
                {
                    "field": "content",
                    "operator": "contains",
                    "value": "QuantumLedger",
                }
            ],
            "target_path": "Engineering/QuantumLedger",
            "priority": 80,
            "enabled": True,
        }
    ]

    session = AppSession(settings, base_dir=str(ws))
    try:
        # Simulate a poisoned legacy [STATUS:BYPASSED] cache row from an earlier static sort
        session.db.upsert_document(
            str(ws), "scan_legacy.pdf", real_hash, "[STATUS:BYPASSED]"
        )
        session.db.set_user_verified_target_path(
            str(ws), "scan_legacy.pdf", "OldStatic/PDFs"
        )
        session.db_worker.execute_write(lambda: None)

        conn = get_db_connection(session.db.db_path)
        pre_terms = conn.execute(
            "SELECT term FROM tfidf_doc_terms WHERE base_dir = ? AND filepath = ?",
            (str(ws), "scan_legacy.pdf"),
        ).fetchall()
        assert pre_terms == []

        # Rescan via MetadataPass + SortPipeline.plan
        bypassed_now = MetadataPass.run(
            str(ws), ["scan_legacy.pdf"], settings, session.db, None, None
        )
        assert bypassed_now == []

        pipeline = SortPipeline(session, base_dir=str(ws), settings=settings)
        plan = pipeline.plan(run_metadata_pass=True)
        session.db_worker.execute_write(lambda: None)

        dests = _flatten_plan_destinations(plan)
        assert dests["scan_legacy.pdf"] == "Engineering/QuantumLedger"

        healed_doc = session.db.get_document(str(ws), "scan_legacy.pdf")
        assert healed_doc is not None
        assert "QuantumLedger" in str(healed_doc["extracted_text"])
        assert healed_doc["extracted_text"] != "[STATUS:BYPASSED]"

        post_terms = {
            row[0]
            for row in conn.execute(
                "SELECT term FROM tfidf_doc_terms WHERE base_dir = ? AND filepath = ?",
                (str(ws), "scan_legacy.pdf"),
            ).fetchall()
        }
        assert "quantumledger" in post_terms
    finally:
        session.close()
