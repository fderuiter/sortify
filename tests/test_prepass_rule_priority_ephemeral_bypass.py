"""Regression and acceptance tests for pre-pass rule priority barriers and ephemeral bypass."""

from __future__ import annotations

import io
import os
from pathlib import Path
from unittest.mock import patch

import pytest
from reportlab.pdfgen import canvas
from textual.widgets import Checkbox, Input, Select

from app.config import AppSettings
from app.core.daemon import ContinuousWatchdogDaemon, DaemonState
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


def _write_pdf(path: Path, text: str, *, pad_dense: bool = True) -> Path:
    """Write a valid single-page PDF with embedded text extractable via pypdf."""
    buf = io.BytesIO()
    pdf = canvas.Canvas(buf)
    payload = (
        f"{text} — reference document record body text for offline indexing."
        if (pad_dense and len(text.strip()) < 60)
        else text
    )
    pdf.drawString(48, 720, payload)
    pdf.showPage()
    pdf.save()
    path.parent.mkdir(parents=True, exist_ok=True)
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
    ws_str = os.path.abspath(str(ws))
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

    session = AppSession(settings, base_dir=ws_str)
    try:
        pipeline = SortPipeline(session, base_dir=ws_str, settings=settings)
        plan = pipeline.plan(run_metadata_pass=True)
        session.db_worker.execute_write(lambda: None)

        dests = _flatten_plan_destinations(plan)
        assert dests["scan_001.pdf"] == "Clients/Acme"
        assert dests["scan_002.pdf"] == "Documents/PDFs"

        doc_row = session.db.get_document(ws_str, "scan_001.pdf")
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
    tui_app = AutoSorterTUI(settings=settings, base_dir=str(batch_ws), skip_wizard=True)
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
    try:
        async with tui_app.run_test(size=(100, 32)) as pilot:
            await pilot.pause()
            await tui_app.push_screen(kw_modal)
            await pilot.pause()
            kw_draft = kw_modal._read_draft_state()
            assert (
                kw_modal._matches_draft(kw_draft, str(batch_ws), "scan_001.pdf") is True
            )
            kw_modal.dismiss(None)
            await pilot.pause()

            holder: list[dict | None] = []
            await tui_app.push_screen(learned_regex_modal, callback=holder.append)
            await pilot.pause()
            learned_regex_modal.query_one("#select-rule-kind", Select).value = "learned"
            learned_regex_modal.query_one("#chk-rule-regex", Checkbox).value = True
            learned_regex_modal.query_one(
                "#input-rule-pattern", Input
            ).value = r"AcmeCorp"
            learned_regex_modal.query_one(
                "#input-rule-target", Input
            ).value = "Clients/Acme"
            await pilot.pause()
            lr_draft = learned_regex_modal._read_draft_state()
            assert (
                learned_regex_modal._matches_draft(
                    lr_draft, str(batch_ws), "scan_001.pdf"
                )
                is True
            )
            learned_regex_modal.action_save()
            await pilot.pause()
            if holder:
                saved_promoted_rule = holder[0]
    finally:
        tui_session = getattr(tui_app, "session", None)
        if tui_session is not None:
            tui_session.close()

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
    daemon.state = DaemonState.RUNNING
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
    ws_str = os.path.abspath(str(ws))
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

    session = AppSession(settings, base_dir=ws_str)
    try:
        # Simulate a poisoned legacy [STATUS:BYPASSED] cache row from an earlier static sort
        session.db.upsert_document(
            ws_str, "scan_legacy.pdf", real_hash, "[STATUS:BYPASSED]"
        )
        session.db.set_user_verified_target_path(
            ws_str, "scan_legacy.pdf", "OldStatic/PDFs"
        )
        session.db_worker.execute_write(lambda: None)

        conn = get_db_connection(session.db.db_path)
        pre_terms = conn.execute(
            "SELECT term FROM tfidf_doc_terms WHERE base_dir = ? AND filepath = ?",
            (ws_str, "scan_legacy.pdf"),
        ).fetchall()
        assert pre_terms == []

        # Rescan via MetadataPass + SortPipeline.plan
        bypassed_now = MetadataPass.run(
            ws_str, ["scan_legacy.pdf"], settings, session.db, None, None
        )
        assert bypassed_now == []

        pipeline = SortPipeline(session, base_dir=ws_str, settings=settings)
        plan = pipeline.plan(run_metadata_pass=True)
        session.db_worker.execute_write(lambda: None)

        dests = _flatten_plan_destinations(plan)
        assert dests["scan_legacy.pdf"] == "Engineering/QuantumLedger"

        healed_doc = session.db.get_document(ws_str, "scan_legacy.pdf")
        assert healed_doc is not None
        assert "QuantumLedger" in str(healed_doc["extracted_text"])
        assert healed_doc["extracted_text"] != "[STATUS:BYPASSED]"

        post_terms = {
            row[0]
            for row in conn.execute(
                "SELECT term FROM tfidf_doc_terms WHERE base_dir = ? AND filepath = ?",
                (ws_str, "scan_legacy.pdf"),
            ).fetchall()
        }
        assert "quantumledger" in post_terms
    finally:
        session.close()


def test_sparse_pdf_preserves_embedded_text_when_ocr_unavailable(
    tmp_path: Path,
) -> None:
    """Sparse (<50 chars) PDFs retain embedded pypdf text when EasyOCR model weights are missing."""
    sparse_pdf = _write_pdf(
        tmp_path / "sparse_scan.pdf",
        "Short AcmeCorp note",
        pad_dense=False,
    )
    with patch(
        "app.core.extractor_strategies.extract_text_from_image",
        side_effect=FileNotFoundError("EasyOCR weights missing"),
    ):
        extracted = extract_file_text(str(sparse_pdf))
    assert "AcmeCorp" in extracted


def test_multi_root_and_windows_backslash_ephemeral_bypass(tmp_path: Path) -> None:
    """Multi-root workspaces and backslash identifiers match ephemeral bypass entries cleanly."""
    root_a = tmp_path / "root_a"
    root_b = tmp_path / "root_b"
    root_a.mkdir()
    root_b.mkdir()
    root_a_str = os.path.abspath(str(root_a))
    root_b_str = os.path.abspath(str(root_b))
    _write_pdf(root_a / "sub" / "top_fast.pdf", "Top static pattern document")
    _write_pdf(root_b / "body_acme.pdf", "Agreement for AcmeCorp International")

    settings = AppSettings(filepath=str(tmp_path / "multi_settings.json"))
    settings.SCAN_MAX_DEPTH = 2
    settings.KEYWORD_RULES = {}
    settings.LEARNED_RULES = {}
    settings.POLICIES = [
        {
            "type": "pattern",
            "expression": "top_*.pdf",
            "target_path": "FastPath/MultiTop",
            "priority": 98,
            "enabled": True,
        },
        {
            "type": "keyword",
            "expression": "AcmeCorp",
            "target_path": "Clients/Acme",
            "priority": 80,
            "enabled": True,
        },
    ]

    session = AppSession(
        settings,
        base_dir=root_a_str,
        source_dirs=[root_a_str, root_b_str],
    )
    try:
        rel_top = os.path.join("sub", "top_fast.pdf")
        top_item = f"{root_a_str}::{rel_top}"
        content_item = f"{root_b_str}::body_acme.pdf"
        bypassed = MetadataPass.run(
            root_a_str,
            [top_item, content_item],
            settings,
            session.db,
            source_dirs=[root_a_str, root_b_str],
        )
        assert top_item in bypassed
        assert content_item not in bypassed

        # Also verify Windows-style backslash relative paths in bypassed_items and ephemeral cache
        backslash_item = f"{root_a_str}::sub\\top_fast.pdf"
        session.db._record_ephemeral_bypass(
            {root_a_str: {"sub\\top_fast.pdf": "hash_win_top"}},
            touched_roots={root_a_str, root_b_str},
        )
        fast_plan = session.generate_sorting_plan(
            fast_path_only=True,
            bypassed_items=[backslash_item],
        )
        expected_top_key = f"{root_a_str}::sub/top_fast.pdf"
        expected_body_key = f"{root_b_str}::body_acme.pdf"
        fast_dests = _flatten_plan_destinations(fast_plan)
        assert fast_dests[expected_top_key] == "FastPath/MultiTop"
        assert expected_body_key not in fast_dests

        pipeline = SortPipeline(
            session,
            base_dir=root_a_str,
            settings=settings,
        )
        full_plan = pipeline.plan(run_metadata_pass=True)
        full_dests = _flatten_plan_destinations(full_plan)
        assert full_dests[expected_top_key] == "FastPath/MultiTop"
        assert full_dests[expected_body_key] == "Clients/Acme"
    finally:
        session.close()


def test_post_sensitivity_tier_parity_across_static_prepass_and_analyzer_loops(
    tmp_path: Path,
) -> None:
    """Confirm identical routing across evaluate_static_file_routing, MetadataPass.run, and both IncrementalAnalyzer loops."""
    ws = tmp_path / "parity_ws"
    ws.mkdir()
    ws_str = os.path.abspath(str(ws))

    _write_pdf(ws / "top_acme.pdf", "General memo")
    _write_pdf(ws / "acme_retainer.pdf", "General memo")
    _write_pdf(ws / "post_policy_note.pdf", "General memo")
    _write_pdf(ws / "kw_filename_inv.pdf", "General memo")
    _write_pdf(ws / "scan_body_only.pdf", "Body contains BodySecretToken invoice")
    (ws / "Screenshot_2026-12-07_08-00.png").write_bytes(b"\x89PNG\r\n\x1a\n")
    (ws / "release_pkg.zip").write_bytes(b"PK\x03\x04")

    # Residual JEV-only files (not in SQLite documents table)
    (ws / "jev_acme_retainer.bin").write_bytes(b"\x00\x01")
    (ws / "jev_kw_inv.bin").write_bytes(b"\x00\x02")
    (ws / "CleanShot_jev_2026.png").write_bytes(b"\x89PNG\r\n\x1a\n")
    (ws / "jev_photo.png").write_bytes(b"\x89PNG\r\n\x1a\n")
    (ws / "jev_sensitive.bin").write_bytes(b"\x00\x03")

    settings = AppSettings(filepath=str(tmp_path / "parity_settings.json"))
    settings.AI_CONSENT_GRANTED = False
    settings.AUTO_QUARANTINE_RATINGS = ["CRITICAL"]
    settings.LEARNED_RULES = {
        "rejected target": "Blocked/Folder",
        "acme retainer": "Clients/Acme",
    }
    settings.KEYWORD_RULES = {
        "bodysecrettoken": "Legal/BodyMatches",
        "inv": "Finance/Batch_{seq}",
    }
    settings.POLICIES = [
        {
            "type": "pattern",
            "expression": "top_*.pdf",
            "target_path": "Policies/Pre95",
            "priority": 95,
            "enabled": True,
        },
        {
            "type": "pattern",
            "expression": "post_policy_*.pdf",
            "target_path": "Policies/Post85",
            "priority": 85,
            "enabled": True,
        },
        {
            "type": "pattern",
            "expression": "acme_retainer.pdf",
            "target_path": "Policies/ShadowedByLearned",
            "priority": 85,
            "enabled": True,
        },
    ]

    # 1. evaluate_static_file_routing parity on static vs content-deferred inputs
    assert evaluate_static_file_routing(str(ws / "top_acme.pdf"), settings) == (
        "Policies/Pre95",
        False,
        False,
    )
    assert evaluate_static_file_routing(str(ws / "acme_retainer.pdf"), settings) == (
        "Clients/Acme",
        False,
        False,
    )
    assert evaluate_static_file_routing(str(ws / "post_policy_note.pdf"), settings) == (
        "Policies/Post85",
        False,
        False,
    )
    # Earlier KEYWORD_RULES entry ("bodysecrettoken") defers static fallback on supported PDFs
    assert evaluate_static_file_routing(str(ws / "kw_filename_inv.pdf"), settings) == (
        None,
        False,
        True,
    )
    assert evaluate_static_file_routing(
        str(ws / "Screenshot_2026-12-07_08-00.png"), settings
    ) == (None, False, True)
    assert evaluate_static_file_routing(str(ws / "release_pkg.zip"), settings) == (
        "Archives",
        False,
        False,
    )

    corpus_items = [
        "top_acme.pdf",
        "acme_retainer.pdf",
        "post_policy_note.pdf",
        "kw_filename_inv.pdf",
        "scan_body_only.pdf",
        "Screenshot_2026-12-07_08-00.png",
        "release_pkg.zip",
    ]

    session = AppSession(settings, base_dir=ws_str)
    try:
        # With AUTO_QUARANTINE_RATINGS=["CRITICAL"], MetadataPass only bypasses pre-learned policies
        # and unsupported formats so supported post-sensitivity files still undergo JEV screening.
        bypassed = MetadataPass.run(ws_str, corpus_items, settings, session.db)
        assert set(bypassed) == {"top_acme.pdf", "release_pkg.zip"}

        for pdf_name in (
            "acme_retainer.pdf",
            "post_policy_note.pdf",
            "kw_filename_inv.pdf",
            "scan_body_only.pdf",
        ):
            txt = extract_file_text(str(ws / pdf_name))
            session.db.upsert_document(
                ws_str,
                pdf_name,
                get_file_hash(str(ws / pdf_name)),
                str(txt),
            )
        session.db.upsert_document(
            ws_str,
            "Screenshot_2026-12-07_08-00.png",
            get_file_hash(str(ws / "Screenshot_2026-12-07_08-00.png")),
            "[STATUS:UNSUPPORTED]",
        )
        # Mark Blocked/Folder as rejected so any match against it is skipped
        session.db.set_user_verified_target_path(
            ws_str, "acme_retainer.pdf", "!Blocked/Folder"
        )
        session.db_worker.execute_write(lambda: None)

        low_jev = JevClassificationResult(
            category="JevFallback",
            sensitivity_rating="LOW",
            sensitivity_score=0.05,
            archival_priority=1,
            archival_priority_score=0.2,
            confidence=0.9,
            is_classified=True,
        )
        crit_jev = JevClassificationResult(
            category="SensitiveRecords",
            sensitivity_rating="CRITICAL",
            sensitivity_score=0.99,
            archival_priority=5,
            archival_priority_score=0.95,
            confidence=0.98,
            is_classified=True,
        )
        residual_jev = {
            "jev_acme_retainer.bin": low_jev,
            "jev_kw_inv.bin": low_jev,
            "CleanShot_jev_2026.png": low_jev,
            "jev_photo.png": low_jev,
            "jev_sensitive.bin": crit_jev,
        }

        plan = session.analyzer.generate_sorting_plan(
            ws_str,
            runtime_settings=settings,
            bypassed_items=bypassed,
            jev_results=residual_jev,
        )
        dests = _flatten_plan_destinations(plan)

        assert dests["top_acme.pdf"] == "Policies/Pre95"
        assert dests["acme_retainer.pdf"] == "Clients/Acme"
        assert dests["post_policy_note.pdf"] == "Policies/Post85"
        assert dests["kw_filename_inv.pdf"] == "Finance/Batch_01"
        assert dests["scan_body_only.pdf"] == "Legal/BodyMatches"
        assert dests["Screenshot_2026-12-07_08-00.png"] == "Screenshots"
        assert dests["release_pkg.zip"] == "Archives"

        # Residual jev_results loop delegates learned, keyword (incrementing folder_seq_counters), and screenshot/category tiers
        assert dests["jev_acme_retainer.bin"] == "Clients/Acme"
        assert dests["jev_kw_inv.bin"] == "Finance/Batch_02"
        assert dests["CleanShot_jev_2026.png"] == "Screenshots"
        assert dests["jev_photo.png"] == "JevFallback"
        assert dests["jev_sensitive.bin"] == "_Compliance_Quarantine"
    finally:
        session.close()
