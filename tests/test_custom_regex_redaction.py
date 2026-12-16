"""Tests for custom regex redaction flag propagation and safe compilation."""

from __future__ import annotations

import json
import os
from pathlib import Path
from unittest.mock import patch

import docx
import openpyxl
import pytest

from smart_autosorter.config import AppSettings
from smart_autosorter.core.analyzer import IncrementalAnalyzer, SortingPlan
from smart_autosorter.core.db import Database
from smart_autosorter.core.db_conn import clear_connection_cache
from smart_autosorter.core.domain_contracts import SortingPlanNodeModel
from smart_autosorter.core.metadata import MetadataPass
from smart_autosorter.core.mover import execute_moves
from smart_autosorter.core.pipeline import SortPipeline
from smart_autosorter.core.plan_format import format_rule_tag
from smart_autosorter.core.policy_engine import PolicyEvaluationResult
from smart_autosorter.core.quarantine_interceptor import (
    QuarantineInterceptorService,
    _redact_document_to_path,
)
from smart_autosorter.core.session import AppSession
from smart_autosorter.core.store import open_store


def _write_docx(path: Path, text: str) -> None:
    doc = docx.Document()
    doc.add_paragraph(text)
    doc.save(str(path))


def _read_docx(path: Path) -> str:
    doc = docx.Document(str(path))
    return "\n".join(p.text for p in doc.paragraphs)


def _write_xlsx(path: Path, cell_value: str) -> None:
    wb = openpyxl.Workbook()
    ws = wb.active
    assert ws is not None
    ws["A1"] = cell_value
    wb.save(str(path))
    wb.close()


def _read_xlsx(path: Path) -> str:
    wb = openpyxl.load_workbook(str(path))
    try:
        ws = wb.active
        assert ws is not None
        return str(ws["A1"].value or "")
    finally:
        wb.close()


def test_sorting_plan_node_model_declares_regex_flags() -> None:
    """SortingPlanNodeModel exposes optional policy_regex and policy_case_sensitive fields."""
    default_node = SortingPlanNodeModel()
    assert default_node.policy_regex is None
    assert default_node.policy_case_sensitive is None

    regex_node = SortingPlanNodeModel(
        routed_by="compliance",
        match=r"ACCT-\d{6}",
        policy_action="redact",
        policy_regex=True,
        policy_case_sensitive=True,
    )
    assert regex_node.routed_by == "compliance"
    assert regex_node.policy_regex is True
    assert regex_node.policy_case_sensitive is True
    assert format_rule_tag(regex_node) == r'[RULE: compliance "ACCT-\d{6}"]'


def test_generate_sorting_plan_propagates_regex_flags_nested_flat_and_historical(
    session_db: Database, tmp_path: Path
) -> None:
    """generate_sorting_plan propagates policy_regex and policy_case_sensitive across all node modes."""
    ws = tmp_path / "plan_modes_ws"
    ws.mkdir()
    sample = ws / "account_note.txt"
    sample.write_text("Customer account ACCT-482910 active", encoding="utf-8")

    policy_rules = [
        {
            "type": "compliance",
            "expression": r"ACCT-\d{6}",
            "regex": True,
            "case_sensitive": True,
            "action": "redact",
            "target_path": "Redacted/Accounts",
            "priority": 100,
        }
    ]

    analyzer = IncrementalAnalyzer(
        max_folders=2,
        stop_words={"the", "and"},
        db=session_db,
    )
    analyzer.partial_fit(
        str(ws), {"account_note.txt": "Customer account ACCT-482910 active"}
    )

    # 1. Flat plan mode (fast_path_only=True -> pol_flat_info)
    flat_settings = AppSettings(filepath=str(tmp_path / "flat_settings.json"))
    flat_settings.POLICIES = policy_rules
    flat_res = analyzer.generate_sorting_plan(
        str(ws), runtime_settings=flat_settings, fast_path_only=True
    )
    flat_plan = flat_res.plan if isinstance(flat_res, SortingPlan) else flat_res
    flat_node = flat_plan["Redacted"]["Accounts"]["account_note.txt"]
    assert flat_node["routed_by"] == "compliance"
    assert flat_node["policy_action"] == "redact"
    assert flat_node["policy_regex"] is True
    assert flat_node["policy_case_sensitive"] is True
    assert format_rule_tag(flat_node) == r'[RULE: compliance "ACCT-\d{6}"]'

    # 2. Nested plan mode (fast_path_only=False with strategy_name='default' -> pol_node_info)
    nested_analyzer = IncrementalAnalyzer(
        max_folders=2,
        stop_words={"the", "and"},
        db=session_db,
        strategy_name="default",
    )
    nested_res = nested_analyzer.generate_sorting_plan(
        str(ws), runtime_settings=flat_settings, fast_path_only=False
    )
    nested_plan = nested_res.plan if isinstance(nested_res, SortingPlan) else nested_res
    nested_node = nested_plan["Redacted"]["Accounts"]["account_note.txt"]
    assert nested_node["routed_by"] == "compliance"
    assert nested_node["policy_action"] == "redact"
    assert nested_node["policy_regex"] is True
    assert nested_node["policy_case_sensitive"] is True
    assert format_rule_tag(nested_node) == r'[RULE: compliance "ACCT-\d{6}"]'

    # 3. Historical override node (file locked historically while matched by compliance regex policy)
    override_res = analyzer.generate_sorting_plan(
        str(ws),
        runtime_settings=flat_settings,
        locked_files={"account_note.txt": "Locked_Archive"},
        fast_path_only=True,
    )
    override_plan = (
        override_res.plan if isinstance(override_res, SortingPlan) else override_res
    )
    override_node = override_plan["Redacted"]["Accounts"]["account_note.txt"]
    assert override_node["routed_by"] == "compliance"
    assert override_node["policy_action"] == "redact"
    assert override_node["policy_regex"] is True
    assert override_node["policy_case_sensitive"] is True


def test_redact_document_to_path_formats_case_sensitivity_and_fail_closed(
    tmp_path: Path,
) -> None:
    """_redact_document_to_path honors case_sensitive and fails closed on unsafe or invalid regexes."""
    # Case-sensitive across .txt, .docx, .xlsx
    txt_in = tmp_path / "codes.txt"
    txt_out = tmp_path / "codes_out.txt"
    txt_in.write_text("Alpha PROJ-7742 and lowercase proj-7742 stay.", encoding="utf-8")

    ok, _ = _redact_document_to_path(
        str(txt_in), str(txt_out), extra_regex=r"PROJ-\d{4}", case_sensitive=True
    )
    assert ok is True
    out_txt = txt_out.read_text(encoding="utf-8")
    assert "PROJ-7742" not in out_txt
    assert "[REDACTED_POLICY]" in out_txt
    assert "proj-7742" in out_txt

    # Case-insensitive scrubs both
    txt_out_ci = tmp_path / "codes_out_ci.txt"
    ok_ci, _ = _redact_document_to_path(
        str(txt_in), str(txt_out_ci), extra_regex=r"PROJ-\d{4}", case_sensitive=False
    )
    assert ok_ci is True
    out_txt_ci = txt_out_ci.read_text(encoding="utf-8")
    assert "PROJ-7742" not in out_txt_ci
    assert "proj-7742" not in out_txt_ci
    assert out_txt_ci.count("[REDACTED_POLICY]") == 2

    # .docx and .xlsx
    docx_in = tmp_path / "codes.docx"
    docx_out = tmp_path / "codes_out.docx"
    _write_docx(docx_in, "Code PROJ-7742 vs proj-7742")
    ok_docx, _ = _redact_document_to_path(
        str(docx_in), str(docx_out), extra_regex=r"PROJ-\d{4}", case_sensitive=True
    )
    assert ok_docx is True
    docx_content = _read_docx(docx_out)
    assert "PROJ-7742" not in docx_content
    assert "[REDACTED_POLICY]" in docx_content
    assert "proj-7742" in docx_content

    xlsx_in = tmp_path / "codes.xlsx"
    xlsx_out = tmp_path / "codes_out.xlsx"
    _write_xlsx(xlsx_in, "Code PROJ-7742 vs proj-7742")
    ok_xlsx, _ = _redact_document_to_path(
        str(xlsx_in), str(xlsx_out), extra_regex=r"PROJ-\d{4}", case_sensitive=True
    )
    assert ok_xlsx is True
    xlsx_content = _read_xlsx(xlsx_out)
    assert "PROJ-7742" not in xlsx_content
    assert "[REDACTED_POLICY]" in xlsx_content
    assert "proj-7742" in xlsx_content

    # Invalid syntax, ReDoS nested quantifier, and >256-char regex must fail closed
    for bad_pattern in (r"[unclosed", r"(a+)+$", "a" * 257):
        bad_out = tmp_path / f"bad_{abs(hash(bad_pattern))}.txt"
        ok_bad, scrubbed_bad = _redact_document_to_path(
            str(txt_in), str(bad_out), extra_regex=bad_pattern, case_sensitive=True
        )
        assert ok_bad is False
        assert scrubbed_bad == ""
        assert not bad_out.exists()


@pytest.mark.parametrize("ext", [".txt", ".docx", ".xlsx"])
def test_quarantine_interceptor_custom_regex_redaction_and_case_sensitivity(
    session_db: Database, tmp_path: Path, ext: str
) -> None:
    """Real-time quarantine scrubs case-sensitive custom regex matches across .txt, .docx, and .xlsx."""
    policies = [
        {
            "type": "compliance",
            "expression": r"PROJ-\d{4}",
            "regex": True,
            "case_sensitive": True,
            "action": "redact",
            "target_path": "Clean_Projects",
            "priority": 100,
        }
    ]
    service = QuarantineInterceptorService(db=session_db, policies=policies)

    sample_dir = tmp_path / f"q_redact_{ext.lstrip('.')}"
    sample_dir.mkdir(parents=True, exist_ok=True)
    sample_file = sample_dir / f"report{ext}"
    payload = "Release PROJ-9001 now; lowercase proj-9001 prose stays intact."

    if ext == ".txt":
        sample_file.write_text(payload, encoding="utf-8")
    elif ext == ".docx":
        _write_docx(sample_file, payload)
    else:
        _write_xlsx(sample_file, payload)

    staged = service.stage_incoming_file(
        source_path=str(sample_file), base_dir=str(sample_dir)
    )
    result = service.process_quarantine_job(staged["job_id"])

    assert result["status"] == "RELEASED"
    assert result["policy_action"] == "redact"

    released = sample_dir / "Clean_Projects" / f"report{ext}"
    assert released.is_file()

    if ext == ".txt":
        content = released.read_text(encoding="utf-8")
    elif ext == ".docx":
        content = _read_docx(released)
    else:
        content = _read_xlsx(released)

    assert "PROJ-9001" not in content
    assert "[REDACTED_POLICY]" in content
    assert "proj-9001" in content


def test_quarantine_interceptor_legacy_type_regex_and_unsafe_regex_fail_closed(
    session_db: Database, tmp_path: Path
) -> None:
    """Quarantine supports legacy type='regex' and fails closed into quarantine on unsafe regexes."""
    sample_dir = tmp_path / "q_legacy_and_unsafe"
    sample_dir.mkdir()

    # 1. Legacy type == 'regex' without explicit boolean regex flag
    legacy_file = sample_dir / "legacy.txt"
    legacy_file.write_text("Account ACCT-112233 must be scrubbed.", encoding="utf-8")
    legacy_rule = PolicyEvaluationResult.model_validate(
        {
            "type": "regex",
            "expression": r"ACCT-\d{6}",
            "action": "redact",
            "target_path": "Clean_Legacy",
            "priority": 100,
        }
    )
    service = QuarantineInterceptorService(db=session_db, policies=[])
    staged_legacy = service.stage_incoming_file(
        source_path=str(legacy_file), base_dir=str(sample_dir)
    )
    with patch(
        "smart_autosorter.core.quarantine_interceptor.PolicyEngine.evaluate_policies",
        return_value=legacy_rule,
    ):
        res_legacy = service.process_quarantine_job(staged_legacy["job_id"])

    assert res_legacy["status"] == "RELEASED"
    released_legacy = sample_dir / "Clean_Legacy" / "legacy.txt"
    assert released_legacy.is_file()
    legacy_out = released_legacy.read_text(encoding="utf-8")
    assert "ACCT-112233" not in legacy_out
    assert "[REDACTED_POLICY]" in legacy_out

    # 2. Unsafe ReDoS nested-quantifier regex must fail closed into QUARANTINED
    unsafe_file = sample_dir / "unsafe.txt"
    secret_payload = "Sensitive token ACCT-998877 must not leak."
    unsafe_file.write_text(secret_payload, encoding="utf-8")
    unsafe_rule = PolicyEvaluationResult.model_validate(
        {
            "type": "compliance",
            "expression": r"(a+)+$",
            "regex": True,
            "case_sensitive": True,
            "action": "redact",
            "target_path": "Should_Not_Release",
            "priority": 100,
        }
    )
    staged_unsafe = service.stage_incoming_file(
        source_path=str(unsafe_file), base_dir=str(sample_dir)
    )
    with patch(
        "smart_autosorter.core.quarantine_interceptor.PolicyEngine.evaluate_policies",
        return_value=unsafe_rule,
    ):
        res_unsafe = service.process_quarantine_job(staged_unsafe["job_id"])

    assert res_unsafe["status"] == "QUARANTINED"
    assert res_unsafe["policy_action"] == "redact"
    assert not (sample_dir / "Should_Not_Release" / "unsafe.txt").exists()
    staged_path = Path(res_unsafe["staged_filepath"])
    assert staged_path.is_file()
    assert staged_path.read_text(encoding="utf-8") == secret_payload

    quarantine_audits = [
        entry
        for entry in res_unsafe["audit_log"]
        if entry.get("status") == "QUARANTINED"
    ]
    assert quarantine_audits
    audit_details = str(quarantine_audits[-1].get("details", ""))
    assert "regex" in audit_details.lower()
    assert "ACCT-998877" not in audit_details


@pytest.mark.parametrize("ext", [".txt", ".docx", ".xlsx"])
def test_batch_sort_pipeline_custom_regex_redaction(tmp_path: Path, ext: str) -> None:
    """Batch SortPipeline propagates regex flags and redacts custom regex matches across .txt, .docx, and .xlsx."""
    ws = tmp_path / f"batch_redact_{ext.lstrip('.')}"
    ws.mkdir()
    store = open_store(tmp_path / f"batch_store_{ext.lstrip('.')}.db")

    filename = f"statement{ext}"
    file_path = ws / filename
    payload = "Internal ACCT-554433 and lowercase acct-554433 note."
    if ext == ".txt":
        file_path.write_text(payload, encoding="utf-8")
    elif ext == ".docx":
        _write_docx(file_path, payload)
    else:
        _write_xlsx(file_path, payload)

    settings = AppSettings(
        filepath=str(tmp_path / f"batch_settings_{ext.lstrip('.')}.json")
    )
    settings.POLICIES = [
        {
            "type": "compliance",
            "expression": r"ACCT-\d{6}",
            "regex": True,
            "case_sensitive": True,
            "action": "redact",
            "target_path": "Sanitized_Accounts",
            "priority": 100,
        }
    ]

    try:
        session = AppSession(settings, base_dir=str(ws), store=store)
        try:
            bypassed = MetadataPass.run(str(ws), [filename], settings, session.db)
            assert bypassed == []

            plan, res = SortPipeline(session).run()
            assert res is not None and res.ok

            node = plan["Sanitized_Accounts"][filename]
            assert node["routed_by"] == "compliance"
            assert node["policy_action"] == "redact"
            assert node["policy_regex"] is True
            assert node["policy_case_sensitive"] is True

            out_file = ws / "Sanitized_Accounts" / filename
            assert out_file.is_file()
            if ext == ".txt":
                out_content = out_file.read_text(encoding="utf-8")
            elif ext == ".docx":
                out_content = _read_docx(out_file)
            else:
                out_content = _read_xlsx(out_file)

            assert "ACCT-554433" not in out_content
            assert "[REDACTED_POLICY]" in out_content
            assert "acct-554433" in out_content
        finally:
            session.close()
    finally:
        clear_connection_cache()


def test_batch_mover_legacy_routed_by_regex_and_unsafe_regex_fail_closed(
    session_db: Database, tmp_path: Path
) -> None:
    """Batch mover honors legacy routed_by='regex' and fails closed to quarantine on invalid/unsafe regex."""
    ws = tmp_path / "mover_edge_ws"
    ws.mkdir()

    # 1. Legacy synthetic plan node with routed_by == "regex" and no policy_regex flag
    legacy_file = ws / "legacy_batch.txt"
    legacy_file.write_text("Token ACCT-778899 in batch.", encoding="utf-8")

    # 2. Synthetic plan node with unsafe ReDoS regex
    unsafe_file = ws / "unsafe_batch.txt"
    unsafe_payload = "Unredacted ACCT-332211 stays quarantined."
    unsafe_file.write_text(unsafe_payload, encoding="utf-8")

    plan = {
        "Redacted_Legacy": {
            "legacy_batch.txt": {
                "__type__": "file",
                "relative_source": "legacy_batch.txt",
                "routed_by": "regex",
                "match": r"ACCT-\d{6}",
                "policy_action": "redact",
            }
        },
        "Should_Not_Write": {
            "unsafe_batch.txt": {
                "__type__": "file",
                "relative_source": "unsafe_batch.txt",
                "routed_by": "compliance",
                "match": r"(a+)+$",
                "policy_action": "redact",
                "policy_regex": True,
                "policy_case_sensitive": True,
            }
        },
    }

    settings = AppSettings(filepath=str(tmp_path / "mover_settings.json"))
    settings.QUARANTINE_DIR_NAME = "_Compliance_Quarantine"
    res = execute_moves(
        str(ws),
        plan,
        session_db,
        None,
        runtime_settings=settings,
    )
    assert res.ok

    # Legacy file was redacted and moved to target
    legacy_out = ws / "Redacted_Legacy" / "legacy_batch.txt"
    assert legacy_out.is_file()
    legacy_text = legacy_out.read_text(encoding="utf-8")
    assert "ACCT-778899" not in legacy_text
    assert "[REDACTED_POLICY]" in legacy_text

    # Unsafe regex file was NOT moved to target; held intact in quarantine
    assert not (ws / "Should_Not_Write" / "unsafe_batch.txt").exists()
    quarantined_file = ws / "_Compliance_Quarantine" / "unsafe_batch.txt"
    assert quarantined_file.is_file()
    assert quarantined_file.read_text(encoding="utf-8") == unsafe_payload

    records = session_db.get_all_quarantine_records()
    unsafe_recs = [
        r for r in records if r.get("original_filepath") == "unsafe_batch.txt"
    ]
    assert unsafe_recs
    assert unsafe_recs[-1]["status"] == "QUARANTINED"
    audit_log = unsafe_recs[-1].get("audit_log") or []
    if isinstance(audit_log, str):
        audit_log = json.loads(audit_log)
    q_entries = [e for e in audit_log if e.get("status") == "QUARANTINED"]
    assert q_entries
    details = str(q_entries[-1].get("details", ""))
    assert "regex" in details.lower()
    assert "ACCT-332211" not in details
    assert os.path.exists(quarantined_file)
