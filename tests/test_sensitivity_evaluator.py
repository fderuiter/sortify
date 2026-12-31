"""Unit and integration tests for the dedicated content-based SensitivityEvaluator service."""

import json
import os
import threading
import time
import zipfile
from pathlib import Path
from unittest.mock import patch

import pytest

from app.config import Settings
from app.core.analyzer import IncrementalAnalyzer
from app.core.db import Database
from app.core.extractor import ExtractionResult, ExtractionStatus, extract_file_text
from app.core.jev_classifier import JevClassifierEngine
from app.core.model_registry import SharedModelRegistry
from app.core.mover import AsyncMoveEngine
from app.core.quarantine_interceptor import QuarantineInterceptorService
from app.core.resilient_file_ops import resilient_file_hash
from app.core.sensitivity_evaluator import (
    DEFAULT_SENSITIVITY_MAX_CHARS,
    SENSITIVITY_RULE_VERSION,
    SensitivityEvaluationResult,
    SensitivityEvaluator,
    _extract_docx_snippet,
    _extract_pdf_snippet,
    _extract_pptx_snippet,
    _extract_xls_snippet,
    _extract_xlsx_snippet,
    _run_strategy_snippet,
    can_scan_file_on_disk,
    clear_shared_snippet_cache,
    extract_fast_snippet,
)
from app.core.simulation_exporter import SimulationExporter


def _create_minimal_pdf(pdf_path: Path, text: str) -> None:
    """Create a valid single-page PDF containing ``text`` using reportlab."""
    from reportlab.pdfgen import canvas

    c = canvas.Canvas(str(pdf_path))
    y = 750
    for line in text.splitlines():
        c.drawString(50, y, line)
        y -= 18
    c.save()


def _create_multipage_pdf(pdf_path: Path, pages: list[str]) -> None:
    """Create a valid multi-page PDF where each entry in ``pages`` is one page."""
    from reportlab.pdfgen import canvas

    c = canvas.Canvas(str(pdf_path))
    for idx, page_text in enumerate(pages):
        if idx > 0:
            c.showPage()
        y = 750
        for line in page_text.splitlines():
            c.drawString(50, y, line)
            y -= 18
    c.save()


def test_shared_model_registry_sensitivity_evaluator_singleton():
    """SharedModelRegistry returns a thread-safe singleton SensitivityEvaluator without requiring AI consent."""
    registry = SharedModelRegistry.get_instance()
    ev1 = registry.get_sensitivity_evaluator()
    ev2 = registry.get_sensitivity_evaluator()

    assert isinstance(ev1, SensitivityEvaluator)
    assert ev1 is ev2

    instances: list[SensitivityEvaluator] = []

    def _fetch() -> None:
        instances.append(registry.get_sensitivity_evaluator())

    threads = [threading.Thread(target=_fetch) for _ in range(10)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert len(instances) == 10
    assert all(inst is ev1 for inst in instances)


def test_sensitivity_evaluator_tiers_and_structured_patterns(tmp_path: Path):
    """SensitivityEvaluator independently evaluates CRITICAL, HIGH, MEDIUM, and LOW tiers with structured patterns."""
    evaluator = SensitivityEvaluator()

    # CRITICAL via structured HIPAA/PHI identifiers even without generic keywords
    phi_file = tmp_path / "export_001.txt"
    phi_file.write_text(
        "MRN: 8842-9910 ICD-10: E11.9 Protected Health Information NPI: 1234567890",
        encoding="utf-8",
    )
    res_phi = evaluator.evaluate(str(phi_file))
    assert isinstance(res_phi, SensitivityEvaluationResult)
    assert res_phi.sensitivity_rating == "CRITICAL"
    assert res_phi.sensitivity_score >= 0.95
    assert res_phi.rule_version == SENSITIVITY_RULE_VERSION
    assert "critical.phi_pattern:mrn_identifier" in res_phi.matched_rules
    assert "critical.phi_pattern:icd10_code" in res_phi.matched_rules
    assert "critical.phi_pattern:hipaa_identifier" in res_phi.matched_rules
    assert "critical.phi_pattern:npi_identifier" in res_phi.matched_rules

    # HIGH via structured SSN / EIN patterns
    pii_file = tmp_path / "record_002.txt"
    pii_file.write_text(
        "Employee identifier 123-45-6789 EIN: 12-3456789",
        encoding="utf-8",
    )
    res_pii = evaluator.evaluate(str(pii_file))
    assert res_pii.sensitivity_rating == "HIGH"
    assert 0.85 <= res_pii.sensitivity_score < 0.95
    assert "high.pii_pattern:ssn_pattern" in res_pii.matched_rules
    assert "high.pii_pattern:ein_pattern" in res_pii.matched_rules

    # MEDIUM via administrative keywords
    memo_file = tmp_path / "weekly_agenda.txt"
    memo_file.write_text("Team meeting minutes and project schedule.", encoding="utf-8")
    res_med = evaluator.evaluate(str(memo_file))
    assert res_med.sensitivity_rating == "MEDIUM"
    assert 0.50 <= res_med.sensitivity_score <= 0.75
    assert any(r.startswith("medium.admin_keyword:") for r in res_med.matched_rules)

    # LOW via technical/public content and false-positive resistance
    tech_file = tmp_path / "opencv_syntax_guide.txt"
    tech_file.write_text(
        "OpenCV unicode standard build script readme and api_spec.",
        encoding="utf-8",
    )
    res_low = evaluator.evaluate(str(tech_file))
    assert res_low.sensitivity_rating == "LOW"
    assert res_low.sensitivity_score <= 0.20


def test_medical_pdf_with_legal_footer_and_clinical_json_always_critical(
    tmp_path: Path,
):
    """Medical PDFs with legal footers and clinical JSON exports evaluate CRITICAL regardless of Jev folder category."""
    jev = JevClassifierEngine()
    evaluator = SensitivityEvaluator()

    # 1. Medical PDF with legal footer words (extension .pdf + legal words causes Jev to pick Legal Documents)
    med_pdf = tmp_path / "discharge_notice.pdf"
    _create_minimal_pdf(
        med_pdf,
        "Patient Clinical Diagnosis: Acute Bronchitis\n"
        "Prescription: Amoxicillin 500mg\n"
        "Legal Notice: This contract agreement is governed by privacy compliance terms and court bylaws.",
    )

    jev_pdf_res = jev.classify(str(med_pdf))
    sens_pdf_res = evaluator.evaluate(str(med_pdf))

    assert jev_pdf_res.category == "Legal Documents"
    assert sens_pdf_res.sensitivity_rating == "CRITICAL"
    assert sens_pdf_res.sensitivity_score >= 0.95
    assert "CRITICAL" in sens_pdf_res.tier_matches
    assert "HIGH" in sens_pdf_res.tier_matches

    # 2. Clinical JSON export with technical keywords (extension .json + tech words causes Jev to pick Technical)
    clinical_json = tmp_path / "ehr_schema_export.json"
    clinical_json.write_text(
        json.dumps(
            {
                "schema": "clinical_api_spec",
                "database": "hospital_repo",
                "config": "source_build_log",
                "patient": "Jane Doe",
                "diagnosis": "Type 2 Diabetes",
                "hipaa": "protected_health_information",
            }
        ),
        encoding="utf-8",
    )

    jev_json_res = jev.classify(str(clinical_json))
    sens_json_res = evaluator.evaluate(str(clinical_json))

    assert jev_json_res.category == "Technical & Data Assets"
    assert jev_json_res.sensitivity_rating == "LOW"
    assert sens_json_res.sensitivity_rating == "CRITICAL"
    assert sens_json_res.sensitivity_score >= 0.95
    assert any(r.startswith("critical.") for r in sens_json_res.matched_rules)


def test_folder_rule_changes_do_not_affect_sensitivity_evaluator(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Mutating JevClassifierEngine.CATEGORY_RULES never weakens SensitivityEvaluator ratings."""
    evaluator = SensitivityEvaluator()
    med_file = tmp_path / "clinical_chart.txt"
    med_file.write_text(
        "Patient diagnosis and hospital prescription record.", encoding="utf-8"
    )

    custom_rules = dict(JevClassifierEngine.CATEGORY_RULES)
    custom_rules["Medical"] = {
        **custom_rules["Medical"],
        "sensitivity_rating": "LOW",
        "sensitivity_score": 0.1,
    }
    monkeypatch.setattr(JevClassifierEngine, "CATEGORY_RULES", custom_rules)

    res = evaluator.evaluate(str(med_file))
    assert res.sensitivity_rating == "CRITICAL"
    assert res.sensitivity_score >= 0.95


def test_quarantine_interceptor_holds_medical_pdf_and_clinical_json_with_audit_rules(
    session_db: Database, tmp_path: Path
):
    """QuarantineInterceptorService uses SensitivityEvaluator to quarantine medical PDFs and clinical JSONs with matched_rules."""
    service = QuarantineInterceptorService(
        db=session_db, auto_quarantine_ratings=["CRITICAL"]
    )

    sample_dir = tmp_path / "phase0_sample"
    sample_dir.mkdir()

    med_pdf = sample_dir / "clinic_legal_notice.pdf"
    _create_minimal_pdf(
        med_pdf,
        "Patient Medical Diagnosis: Hypertension\n"
        "Legal Agreement Terms and Privacy Compliance Court Notice",
    )

    clinical_json = sample_dir / "clinical_api_dump.json"
    clinical_json.write_text(
        json.dumps(
            {
                "config": "database_schema_script",
                "patient": "John Smith",
                "prescription": "Metformin",
                "mrn": "MRN-445566",
            }
        ),
        encoding="utf-8",
    )

    for target_file in (med_pdf, clinical_json):
        staged = service.stage_incoming_file(
            source_path=str(target_file), base_dir=str(sample_dir)
        )
        job_id = staged["job_id"]
        result = service.process_quarantine_job(job_id)

        assert result["status"] == "QUARANTINED"
        assert result["policy_action"] == "sensitivity_hold"

        record = session_db.get_quarantine_record(job_id)
        assert record is not None
        audit_entry = record["audit_log"][-1]
        assert audit_entry["sensitivity_rating"] == "CRITICAL"
        assert audit_entry["rule_version"] == SENSITIVITY_RULE_VERSION
        assert isinstance(audit_entry["matched_rules"], list)
        assert any(r.startswith("critical.") for r in audit_entry["matched_rules"])


def test_analyzer_mover_and_exporter_end_to_end_decoupled_sensitivity(
    session_db: Database, tmp_path: Path
):
    """IncrementalAnalyzer writes SensitivityEvaluator ratings onto plan nodes; AsyncMoveEngine redirects unapproved CRITICAL files and respects approved releases."""
    ws = tmp_path / "e2e_ws"
    ws.mkdir()

    clinical_json = ws / "clinical_schema_export.json"
    clinical_text = json.dumps(
        {
            "schema": "api_spec",
            "database": "config_repo_log",
            "patient": "Alice Doe",
            "diagnosis": "Asthma",
            "hipaa": "protected_health_information",
        }
    )
    clinical_json.write_text(clinical_text, encoding="utf-8")

    approved_json = ws / "approved_clinical_export.json"
    approved_text = json.dumps(
        {
            "schema": "api_spec",
            "database": "config_repo_log",
            "patient": "Bob Roe",
            "diagnosis": "Allergy",
        }
    )
    approved_json.write_text(approved_text, encoding="utf-8")

    # Approve the second file's content hash for release
    approved_hash = resilient_file_hash(str(approved_json))
    session_db.stage_quarantine_record(
        job_id="approved-job-1",
        base_dir=str(ws),
        original_filepath="approved_clinical_export.json",
        staged_filepath=str(approved_json),
        file_hash=approved_hash,
        policy_action="sensitivity_hold",
    )
    session_db.update_quarantine_status(
        job_id="approved-job-1",
        status="IN_INSPECTION",
        audit_entry={"timestamp": time.time(), "status": "IN_INSPECTION"},
    )
    session_db.update_quarantine_status(
        job_id="approved-job-1",
        status="QUARANTINED",
        policy_action="sensitivity_hold",
        audit_entry={"timestamp": time.time(), "status": "QUARANTINED"},
    )
    session_db.update_quarantine_status(
        job_id="approved-job-1",
        status="RELEASED",
        policy_action="release",
        audit_entry={"timestamp": time.time(), "status": "RELEASED"},
    )

    session_db.upsert_documents(
        [
            (str(ws), "clinical_schema_export.json", "h1", clinical_text),
            (str(ws), "approved_clinical_export.json", approved_hash, approved_text),
        ]
    )

    # Jev classifies both JSON files as Technical & Data Assets (LOW)
    jev = JevClassifierEngine()
    jev_results = {
        "clinical_schema_export.json": jev.classify(str(clinical_json)),
        "approved_clinical_export.json": jev.classify(str(approved_json)),
    }
    assert (
        jev_results["clinical_schema_export.json"].category == "Technical & Data Assets"
    )
    assert jev_results["clinical_schema_export.json"].sensitivity_rating == "LOW"

    # Generate plan with default (opt-in disabled) settings so nodes land in Jev's folder
    # while still carrying SensitivityEvaluator's CRITICAL rating
    analyzer = IncrementalAnalyzer(max_folders=10, stop_words=set(), db=session_db)
    plan = analyzer.generate_sorting_plan(base_dir=str(ws), jev_results=jev_results)

    assert "Technical & Data Assets" in plan
    unapproved_node = plan["Technical & Data Assets"]["clinical_schema_export.json"]
    assert unapproved_node["sensitivity_rating"] == "CRITICAL"
    assert unapproved_node["sensitivity_score"] >= 0.95
    assert unapproved_node["sensitivity_rule_version"] == SENSITIVITY_RULE_VERSION
    assert any(
        r.startswith("critical.") for r in unapproved_node["sensitivity_matched_rules"]
    )

    # Verify SimulationExporter reflects decoupled CRITICAL rating
    exporter = SimulationExporter(plan=plan, base_dir=str(ws))
    report = json.loads(exporter.export_json())
    exported_by_name = {
        m["target_filename"]: m for m in report.get("move_mappings", [])
    }
    assert (
        exported_by_name["clinical_schema_export.json"]["sensitivity_rating"]
        == "CRITICAL"
    )
    assert exported_by_name["clinical_schema_export.json"]["quarantine_hold"] is True

    # Execute physical moves with AUTO_QUARANTINE_RATINGS=["CRITICAL"]
    move_settings = Settings()
    move_settings.AUTO_QUARANTINE_RATINGS = ["CRITICAL"]
    mover = AsyncMoveEngine()
    mover.execute(
        base_dir=str(ws),
        plan=plan,
        db=session_db,
        history_manager=None,
        runtime_settings=move_settings,
    )

    # Unapproved CRITICAL file redirected to _Compliance_Quarantine
    assert (ws / "_Compliance_Quarantine" / "clinical_schema_export.json").exists()
    assert not (ws / "Technical & Data Assets" / "clinical_schema_export.json").exists()

    # Approved-release file preserved its hash exemption and moved to Technical & Data Assets
    assert (ws / "Technical & Data Assets" / "approved_clinical_export.json").exists()
    assert not (
        ws / "_Compliance_Quarantine" / "approved_clinical_export.json"
    ).exists()


def test_shared_snippet_extraction_single_read_and_cache_invalidation(tmp_path: Path):
    """Snippet extraction executes at most once across JevClassifierEngine and SensitivityEvaluator and invalidates on change."""
    clear_shared_snippet_cache()
    jev = JevClassifierEngine()
    evaluator = SensitivityEvaluator()

    sample_file = tmp_path / "shared_snippet_test.json"
    sample_file.write_text(
        json.dumps({"config": "build", "patient": "Jane", "diagnosis": "Flu"}),
        encoding="utf-8",
    )

    real_open = open
    open_count = 0

    def _counting_open(file, *args, **kwargs):
        nonlocal open_count
        if os.path.abspath(str(file)) == os.path.abspath(str(sample_file)):
            open_count += 1
        return real_open(file, *args, **kwargs)

    with patch("builtins.open", side_effect=_counting_open):
        jev_res = jev.classify(str(sample_file))
        sens_res_1 = evaluator.evaluate(str(sample_file))
        sens_res_2 = evaluator.evaluate(str(sample_file))

    # Disk read happened at most once across both services + repeat evaluation
    assert open_count == 1
    assert jev_res.category == "Technical & Data Assets"
    assert sens_res_1.sensitivity_rating == "CRITICAL"
    assert sens_res_2.sensitivity_rating == "CRITICAL"
    assert sens_res_2.metadata.get("cache_hit") is True

    # Rule version change misses cache
    evaluator_v2 = SensitivityEvaluator(rule_version="2.0.0")
    res_v2 = evaluator_v2.evaluate(str(sample_file))
    assert res_v2.rule_version == "2.0.0"
    assert res_v2.metadata.get("cache_hit") is False

    # File stat change invalidates cached sensitivity
    sample_file.write_text(
        json.dumps({"config": "build", "readme": "public docs only"}),
        encoding="utf-8",
    )
    new_mtime = time.time() + 10.0
    os.utime(str(sample_file), (new_mtime, new_mtime))
    res_updated = evaluator.evaluate(str(sample_file))
    assert res_updated.sensitivity_rating == "LOW"


def test_combined_triage_latency_under_150ms_sla(tmp_path: Path):
    """Combined snippet extraction, JevClassifierEngine, and SensitivityEvaluator stay under the 150 ms SLA."""
    clear_shared_snippet_cache()
    jev = JevClassifierEngine()
    evaluator = SensitivityEvaluator()

    sample_file = tmp_path / "sla_clinical_record.json"
    sample_file.write_text(
        json.dumps(
            {
                "schema": "api_spec",
                "patient": "John Doe",
                "diagnosis": "Clinical Trial",
                "ssn": "123-45-6789",
            }
        ),
        encoding="utf-8",
    )

    t0 = time.perf_counter()
    jev_res = jev.classify(str(sample_file))
    sens_res = evaluator.evaluate(str(sample_file))
    elapsed_ms = (time.perf_counter() - t0) * 1000.0

    threshold = (
        500.0
        if (
            "CI" in os.environ
            or "PYTEST_XDIST_WORKER" in os.environ
            or os.name == "nt"
            or os.environ.get("GITHUB_ACTIONS") == "true"
        )
        else 150.0
    )
    assert elapsed_ms < threshold, (
        f"Combined triage took {elapsed_ms:.2f}ms (SLA: <{threshold}ms)"
    )
    assert jev_res.is_classified is True
    assert sens_res.sensitivity_rating == "CRITICAL"


def test_sensitivity_evaluator_detects_phi_past_4kb_and_quarantines(
    session_db: Database, tmp_path: Path
):
    """PHI at offset 4,500 in a 4,579-char document is detected as CRITICAL while extract_fast_snippet keeps its 4 KB fast path."""
    clear_shared_snippet_cache()
    evaluator = SensitivityEvaluator()

    prefix = ("neutral filler paragraph text " * 150)[:4500]
    phi_tail = "MRN: 8842-9910 Patient Diagnosis: Acute Bronchitis HIPAA protected health info."
    full_text = prefix + phi_tail
    assert len(full_text) == 4579

    # 1. Caller-supplied text_content > 4 KB
    res_text = evaluator.evaluate("neutral_notes.txt", text_content=full_text)
    assert res_text.sensitivity_rating == "CRITICAL"
    assert res_text.evaluation_status == "OK"
    assert res_text.chars_scanned == len(full_text)
    assert "critical.phi_pattern:mrn_identifier" in res_text.matched_rules
    assert "critical.medical_keyword:patient" in res_text.matched_rules

    # 2. extract_fast_snippet remains 4 KB for JevClassifierEngine
    fast_snippet = extract_fast_snippet("neutral_notes.txt", text_content=full_text)
    assert len(fast_snippet) == 4096
    assert "8842-9910" not in fast_snippet

    # 3. Disk-based evaluation and QuarantineInterceptorService hold
    sample_dir = tmp_path / "gt4kb_ws"
    sample_dir.mkdir()
    phi_doc = sample_dir / "neutral_notes.txt"
    phi_doc.write_text(full_text, encoding="utf-8")

    res_disk = evaluator.evaluate(str(phi_doc))
    assert res_disk.sensitivity_rating == "CRITICAL"
    assert res_disk.evaluation_status == "OK"
    assert res_disk.chars_scanned == len(full_text)

    service = QuarantineInterceptorService(
        db=session_db, auto_quarantine_ratings=["CRITICAL"]
    )
    staged = service.stage_incoming_file(
        source_path=str(phi_doc), base_dir=str(sample_dir)
    )
    result = service.process_quarantine_job(staged["job_id"])
    assert result["status"] == "QUARANTINED"
    assert result["policy_action"] == "sensitivity_hold"
    record = session_db.get_quarantine_record(staged["job_id"])
    assert record is not None
    audit_entry = record["audit_log"][-1]
    assert audit_entry["sensitivity_rating"] == "CRITICAL"
    assert audit_entry["evaluation_status"] == "OK"
    assert any(r.startswith("critical.") for r in audit_entry["matched_rules"])


def test_multipage_pdf_multisheet_xlsx_and_oversized_text_sensitivity_scan(
    tmp_path: Path,
):
    """Multi-page PDFs (page 2+), multi-sheet XLSXs (sheet 2+), and >10 MB text files with PHI are detected as CRITICAL/HIGH."""
    import openpyxl

    clear_shared_snippet_cache()
    evaluator = SensitivityEvaluator()

    # 1. Multi-page PDF with PHI on page 2
    pdf_path = tmp_path / "neutral_binder.pdf"
    _create_multipage_pdf(
        pdf_path,
        [
            "Page 1: General quarterly overview and public summary.",
            "Page 2: Patient Medical Record MRN: 9988-7766 Diagnosis: Oncology Biopsy.",
        ],
    )
    res_pdf = evaluator.evaluate(str(pdf_path))
    assert res_pdf.sensitivity_rating == "CRITICAL"
    assert res_pdf.evaluation_status == "OK"
    assert res_pdf.metadata.get("pages_scanned") == 2
    assert "critical.phi_pattern:mrn_identifier" in res_pdf.matched_rules

    # 2. Multi-sheet XLSX with PHI on sheet 2
    xlsx_path = tmp_path / "neutral_workbook.xlsx"
    wb = openpyxl.Workbook()
    ws1 = wb.active
    assert ws1 is not None
    ws1.title = "Overview"
    ws1.append(["Quarter", "Region", "Units"])
    ws1.append(["Q1", "North", 42])
    ws2 = wb.create_sheet(title="Appendix")
    ws2.append(["Notes", "Detail"])
    ws2.append(["Clinical", "Patient ICD-10: E11.9 Prescription: Insulin"])
    wb.save(str(xlsx_path))

    res_xlsx = evaluator.evaluate(str(xlsx_path))
    assert res_xlsx.sensitivity_rating == "CRITICAL"
    assert res_xlsx.evaluation_status == "OK"
    assert "critical.phi_pattern:icd10_code" in res_xlsx.matched_rules

    # 3. Oversized (>10 MB) text file with PHI at byte 0
    big_txt = tmp_path / "oversized_export.txt"
    phi_header = (
        "Patient MRN: 1234-5678 Protected Health Information HIPAA record.\n"
    ).encode("utf-8")
    filler_chunk = (b"neutral public telemetry line 0123456789\n") * 256
    target_size = 10 * 1024 * 1024 + 65536
    with open(big_txt, "wb") as f:
        f.write(phi_header)
        written = len(phi_header)
        while written < target_size:
            f.write(filler_chunk)
            written += len(filler_chunk)
    assert big_txt.stat().st_size > 10 * 1024 * 1024

    res_big = evaluator.evaluate(str(big_txt))
    assert res_big.sensitivity_rating == "CRITICAL"
    assert res_big.evaluation_status == "TRUNCATED"
    assert res_big.chars_scanned == DEFAULT_SENSITIVITY_MAX_CHARS
    assert "critical.phi_pattern:mrn_identifier" in res_big.matched_rules


def test_corrupt_and_unreadable_files_return_error_not_low(tmp_path: Path):
    """Corrupt PDFs/XLSXs and runtime/OS exceptions return evaluation_status=ERROR and UNVERIFIED instead of LOW."""
    clear_shared_snippet_cache()
    evaluator = SensitivityEvaluator()

    corrupt_pdf = tmp_path / "broken.pdf"
    corrupt_pdf.write_bytes(b"NOT A REAL PDF FILE CONTENT")
    res_pdf = evaluator.evaluate(str(corrupt_pdf))
    assert res_pdf.evaluation_status == "ERROR"
    assert res_pdf.sensitivity_rating == "UNVERIFIED"
    assert res_pdf.sensitivity_rating != "LOW"
    assert "error" in res_pdf.metadata

    corrupt_xlsx = tmp_path / "broken.xlsx"
    corrupt_xlsx.write_bytes(b"NOT A REAL ZIP OR XLSX")
    res_xlsx = evaluator.evaluate(str(corrupt_xlsx))
    assert res_xlsx.evaluation_status == "ERROR"
    assert res_xlsx.sensitivity_rating == "UNVERIFIED"
    assert "error" in res_xlsx.metadata

    plain_file = tmp_path / "sample.txt"
    plain_file.write_text("neutral text", encoding="utf-8")
    with patch(
        "app.core.sensitivity_evaluator._extract_bounded_sensitivity_text",
        side_effect=RuntimeError("boom"),
    ):
        res_err = evaluator.evaluate(str(plain_file))
    assert res_err.evaluation_status == "ERROR"
    assert res_err.sensitivity_rating == "UNVERIFIED"
    assert res_err.chars_scanned == 0
    assert "boom" in str(res_err.metadata.get("error", ""))


def test_fail_closed_holds_in_quarantine_analyzer_and_mover_on_error_and_truncation(
    session_db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """QuarantineInterceptorService, IncrementalAnalyzer, and AsyncMoveEngine fail closed on ERROR and TRUNCATED results when auto-quarantine is active."""
    clear_shared_snippet_cache()
    ws = tmp_path / "fail_closed_ws"
    ws.mkdir()

    # 1. QuarantineInterceptorService: RuntimeError inside SensitivityEvaluator.evaluate() -> MANUAL_REVIEW_REQUIRED
    err_file = ws / "runtime_error_doc.txt"
    err_file.write_text("neutral public notes", encoding="utf-8")

    class _ExplodingEvaluator(SensitivityEvaluator):
        def evaluate(self, *args, **kwargs):
            raise RuntimeError("simulated evaluator failure")

    service_err = QuarantineInterceptorService(
        db=session_db,
        auto_quarantine_ratings=["CRITICAL"],
        sensitivity_evaluator=_ExplodingEvaluator(),
    )
    staged_err = service_err.stage_incoming_file(
        source_path=str(err_file), base_dir=str(ws)
    )
    res_err_job = service_err.process_quarantine_job(staged_err["job_id"])
    assert res_err_job["status"] == "MANUAL_REVIEW_REQUIRED"
    assert any(
        item.get("job_id") == staged_err["job_id"] for item in service_err.dlq_records
    )

    # 2. QuarantineInterceptorService: TRUNCATED benign file -> MANUAL_REVIEW_REQUIRED (fail-closed)
    trunc_file = ws / "truncated_benign.txt"
    trunc_file.write_text("neutral benign content " * 40, encoding="utf-8")
    small_budget_eval = SensitivityEvaluator(max_chars=128)
    service_trunc = QuarantineInterceptorService(
        db=session_db,
        auto_quarantine_ratings=["CRITICAL"],
        sensitivity_evaluator=small_budget_eval,
    )
    staged_trunc = service_trunc.stage_incoming_file(
        source_path=str(trunc_file), base_dir=str(ws)
    )
    res_trunc_job = service_trunc.process_quarantine_job(staged_trunc["job_id"])
    assert res_trunc_job["status"] == "MANUAL_REVIEW_REQUIRED"

    # 3. IncrementalAnalyzer: OSError inside SensitivityEvaluator -> routed to _Compliance_Quarantine
    analyzer_ws = tmp_path / "analyzer_fail_closed"
    analyzer_ws.mkdir()
    doc_err = analyzer_ws / "unreadable_note.txt"
    doc_err.write_text("ordinary text", encoding="utf-8")
    doc_trunc = analyzer_ws / "long_benign.txt"
    long_benign_text = "ordinary neutral filler text " * 20
    doc_trunc.write_text(long_benign_text, encoding="utf-8")

    session_db.upsert_documents(
        [
            (str(analyzer_ws), "unreadable_note.txt", "hash-err", "ordinary text"),
            (str(analyzer_ws), "long_benign.txt", "hash-trunc", long_benign_text),
        ]
    )

    class _MixedFailEvaluator(SensitivityEvaluator):
        def evaluate(self, file_path: str, text_content=None, **kwargs):
            if "unreadable_note" in file_path:
                raise OSError("simulated disk read failure")
            return super().evaluate(file_path, text_content=text_content, **kwargs)

    registry = SharedModelRegistry.get_instance()
    monkeypatch.setattr(
        registry,
        "get_sensitivity_evaluator",
        lambda: _MixedFailEvaluator(max_chars=128),
    )

    auto_settings = Settings()
    auto_settings.AUTO_QUARANTINE_RATINGS = ["CRITICAL"]
    analyzer = IncrementalAnalyzer(max_folders=10, stop_words=set(), db=session_db)
    plan = analyzer.generate_sorting_plan(
        base_dir=str(analyzer_ws),
        runtime_settings=auto_settings,
    )

    assert "_Compliance_Quarantine" in plan
    q_folder = plan["_Compliance_Quarantine"]
    assert "unreadable_note.txt" in q_folder
    assert q_folder["unreadable_note.txt"]["sensitivity_evaluation_status"] == "ERROR"
    assert (
        q_folder["unreadable_note.txt"]["quarantine_reason"]
        == "sensitivity_evaluation_error"
    )
    assert "long_benign.txt" in q_folder
    assert q_folder["long_benign.txt"]["sensitivity_evaluation_status"] == "TRUNCATED"
    assert (
        q_folder["long_benign.txt"]["quarantine_reason"] == "sensitivity_scan_truncated"
    )

    # 4. AsyncMoveEngine downstream barrier: UNVERIFIED / ERROR node redirected to _Compliance_Quarantine
    mover_ws = tmp_path / "mover_fail_closed"
    mover_ws.mkdir()
    unverified_file = mover_ws / "unverified_doc.txt"
    unverified_file.write_text("neutral text", encoding="utf-8")
    mover_plan = {
        "Documents": {
            "unverified_doc.txt": {
                "__type__": "file",
                "relative_source": "unverified_doc.txt",
                "routed_by": "jev_classifier",
                "sensitivity_rating": "UNVERIFIED",
                "sensitivity_evaluation_status": "ERROR",
                "sensitivity_score": 0.0,
            }
        }
    }
    mover = AsyncMoveEngine()
    mover.execute(
        base_dir=str(mover_ws),
        plan=mover_plan,
        db=session_db,
        history_manager=None,
        runtime_settings=auto_settings,
    )
    assert (mover_ws / "_Compliance_Quarantine" / "unverified_doc.txt").exists()
    assert not (mover_ws / "Documents" / "unverified_doc.txt").exists()


def test_compiled_single_pass_latency_64kb_and_256kb_under_sla():
    """Compiled single-pass tier matching on 64 KB and 256 KB documents stays under the 150 ms local SLA."""
    evaluator = SensitivityEvaluator()
    threshold = (
        500.0
        if (
            "CI" in os.environ
            or "PYTEST_XDIST_WORKER" in os.environ
            or os.name == "nt"
            or os.environ.get("GITHUB_ACTIONS") == "true"
        )
        else 150.0
    )

    phi_tail = " Patient MRN: 8842-9910 ICD-10: E11.9"
    for size_bytes in (64 * 1024, 256 * 1024):
        filler = ("lorem ipsum dolor sit amet consectetur adipiscing elit " * 6000)[
            : size_bytes - len(phi_tail)
        ]
        doc_text = filler + phi_tail
        t0 = time.perf_counter()
        res = evaluator.evaluate("large_doc.txt", text_content=doc_text)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0

        assert res.sensitivity_rating == "CRITICAL"
        assert res.evaluation_status == "OK"
        assert res.chars_scanned == size_bytes
        assert "critical.phi_pattern:mrn_identifier" in res.matched_rules
        assert elapsed_ms < threshold, (
            f"Scanning {size_bytes} bytes took {elapsed_ms:.2f}ms (SLA: <{threshold}ms)"
        )


def test_can_scan_file_on_disk_formats():
    """can_scan_file_on_disk returns True only for plain-text and sensitivity-extractor formats."""
    for disk_path in (
        "notes.txt",
        "data.csv",
        "export.JSON",
        "report.pdf",
        "contract.docx",
        "ledger.xlsx",
        "mail.eml",
        "page.html",
    ):
        assert can_scan_file_on_disk(disk_path) is True

    for non_disk_path in (
        "",
        "scan.png",
        "photo.jpg",
        "voice_note.mp3",
        "recording.wav",
        "bundle.zip",
        "archive.tar.gz",
    ):
        assert can_scan_file_on_disk(non_disk_path) is False


def test_empty_text_content_and_memory_cache_for_disk_scannable_file(tmp_path):
    """Empty text_content falls back to disk scan, and disk-authoritative scans use memory_cache."""
    clear_shared_snippet_cache()
    phi_file = tmp_path / "clinical_note.txt"
    phi_file.write_text(
        "Patient MRN: 8842-9910 ICD-10: E11.9 clinical discharge summary.",
        encoding="utf-8",
    )

    evaluator = SensitivityEvaluator()
    assert evaluator.max_chars == DEFAULT_SENSITIVITY_MAX_CHARS

    # Empty text_content="" must fall back to disk scanning instead of returning LOW/OK
    res_empty_default = evaluator.evaluate(str(phi_file), text_content="")
    assert res_empty_default.sensitivity_rating == "CRITICAL"
    assert res_empty_default.evaluation_status == "OK"
    assert res_empty_default.chars_scanned > 0

    evaluator.memory_cache.clear()
    res_empty_complete = evaluator.evaluate(
        str(phi_file), text_content="", text_is_complete=True
    )
    assert res_empty_complete.sensitivity_rating == "CRITICAL"
    assert res_empty_complete.evaluation_status == "OK"

    # Repeated disk-authoritative evaluations with truncated caller text hit memory_cache
    evaluator.memory_cache.clear()
    first = evaluator.evaluate(
        str(phi_file), text_content="partial snippet", text_is_complete=False
    )
    assert first.sensitivity_rating == "CRITICAL"
    assert first.metadata.get("cache_hit") is False

    second = evaluator.evaluate(
        str(phi_file), text_content="partial snippet", text_is_complete=False
    )
    assert second.sensitivity_rating == "CRITICAL"
    assert second.metadata.get("cache_hit") is True


def test_default_256kb_completeness_contract_over_50kb_phi_and_over_256kb_benign(
    tmp_path, monkeypatch, session_db
):
    """Default 256 KB SensitivityEvaluator catches >50 KB PHI and holds >256 KB benign files end-to-end."""
    clear_shared_snippet_cache()

    ws = tmp_path / "quarantine_ws"
    ws.mkdir()

    # 1. 60 KB .txt file with PHI placed at byte ~55,000 (past 50 KB Extractor budget)
    phi_marker = " Patient MRN: 8842-9910 ICD-10: E11.9 discharge diagnosis "
    prefix_55k = ("neutral public operational notes " * 2000)[:55000]
    suffix_5k = ("ordinary reference notes " * 300)[
        : 60 * 1024 - 55000 - len(phi_marker)
    ]
    phi_60kb_text = prefix_55k + phi_marker + suffix_5k
    phi_60kb_file = ws / "large_clinical_notes.txt"
    phi_60kb_file.write_text(phi_60kb_text, encoding="utf-8")

    # Confirm real Extractor truncates at 50 KB and omits the PHI at byte 55,000
    real_phi_extract = extract_file_text(str(phi_60kb_file))
    assert isinstance(real_phi_extract, ExtractionResult)
    assert real_phi_extract.truncated is True
    assert "8842-9910" not in str(real_phi_extract)

    # 2. 360 KB benign .txt file (exceeds default 256 KB SensitivityEvaluator budget)
    benign_360kb_text = ("ordinary neutral operational summary text " * 9000)[
        : 360 * 1024
    ]
    benign_360kb_file = ws / "large_benign_log.txt"
    benign_360kb_file.write_text(benign_360kb_text, encoding="utf-8")

    real_benign_extract = extract_file_text(str(benign_360kb_file))
    assert isinstance(real_benign_extract, ExtractionResult)
    assert real_benign_extract.truncated is True

    # QuarantineInterceptorService with default 256 KB SensitivityEvaluator
    default_eval = SensitivityEvaluator()
    assert default_eval.max_chars == DEFAULT_SENSITIVITY_MAX_CHARS
    service = QuarantineInterceptorService(
        db=session_db,
        auto_quarantine_ratings=["CRITICAL"],
        sensitivity_evaluator=default_eval,
    )

    staged_phi = service.stage_incoming_file(
        source_path=str(phi_60kb_file), base_dir=str(ws)
    )
    res_phi_job = service.process_quarantine_job(staged_phi["job_id"])
    assert res_phi_job["status"] == "QUARANTINED"

    staged_benign = service.stage_incoming_file(
        source_path=str(benign_360kb_file), base_dir=str(ws)
    )
    res_benign_job = service.process_quarantine_job(staged_benign["job_id"])
    assert res_benign_job["status"] == "MANUAL_REVIEW_REQUIRED"

    # IncrementalAnalyzer with DB-cached 50 KB truncated Extractor strings and default 256 KB evaluator
    analyzer_ws = tmp_path / "analyzer_ws"
    analyzer_ws.mkdir()
    a_phi = analyzer_ws / "large_clinical_notes.txt"
    a_phi.write_text(phi_60kb_text, encoding="utf-8")
    a_benign = analyzer_ws / "large_benign_log.txt"
    a_benign.write_text(benign_360kb_text, encoding="utf-8")

    session_db.upsert_documents(
        [
            (
                str(analyzer_ws),
                "large_clinical_notes.txt",
                resilient_file_hash(str(a_phi)),
                str(extract_file_text(str(a_phi))),
            ),
            (
                str(analyzer_ws),
                "large_benign_log.txt",
                resilient_file_hash(str(a_benign)),
                str(extract_file_text(str(a_benign))),
            ),
        ]
    )

    registry = SharedModelRegistry.get_instance()
    monkeypatch.setattr(registry, "get_sensitivity_evaluator", lambda: default_eval)

    auto_settings = Settings()
    auto_settings.AUTO_QUARANTINE_RATINGS = ["CRITICAL"]
    analyzer = IncrementalAnalyzer(max_folders=10, stop_words=set(), db=session_db)
    plan = analyzer.generate_sorting_plan(
        base_dir=str(analyzer_ws),
        runtime_settings=auto_settings,
    )

    assert "_Compliance_Quarantine" in plan
    q_folder = plan["_Compliance_Quarantine"]
    assert "large_clinical_notes.txt" in q_folder
    assert q_folder["large_clinical_notes.txt"]["sensitivity_rating"] == "CRITICAL"
    assert "large_benign_log.txt" in q_folder
    assert (
        q_folder["large_benign_log.txt"]["sensitivity_evaluation_status"] == "TRUNCATED"
    )
    assert (
        q_folder["large_benign_log.txt"]["quarantine_reason"]
        == "sensitivity_scan_truncated"
    )


def test_locked_phi_file_quarantined_unless_approved_release(
    tmp_path, monkeypatch, session_db
):
    """Locked PHI file routes to _Compliance_Quarantine unless an approved release matches its hash."""
    clear_shared_snippet_cache()

    ws = tmp_path / "locked_ws"
    ws.mkdir()
    locked_phi = ws / "locked_phi.txt"
    phi_body = "Patient MRN: 8842-9910 ICD-10: E11.9"
    locked_phi.write_text(phi_body, encoding="utf-8")
    phi_hash = resilient_file_hash(str(locked_phi))

    session_db.upsert_documents([(str(ws), "locked_phi.txt", phi_hash, phi_body)])

    default_eval = SensitivityEvaluator()
    registry = SharedModelRegistry.get_instance()
    monkeypatch.setattr(registry, "get_sensitivity_evaluator", lambda: default_eval)

    auto_settings = Settings()
    auto_settings.AUTO_QUARANTINE_RATINGS = ["CRITICAL"]
    analyzer = IncrementalAnalyzer(max_folders=10, stop_words=set(), db=session_db)

    # Without an approved release, locked PHI file must route to _Compliance_Quarantine
    plan_unapproved = analyzer.generate_sorting_plan(
        base_dir=str(ws),
        locked_files={"locked_phi.txt": "General_Notes"},
        runtime_settings=auto_settings,
    )
    assert "_Compliance_Quarantine" in plan_unapproved
    assert "locked_phi.txt" in plan_unapproved["_Compliance_Quarantine"]
    assert "locked_phi.txt" not in plan_unapproved.get("General_Notes", {})

    # Record an explicit approved release matching the file hash
    session_db.stage_quarantine_record(
        job_id="approved-locked-phi-1",
        base_dir=str(ws),
        original_filepath="locked_phi.txt",
        staged_filepath=str(locked_phi),
        file_hash=phi_hash,
        policy_action="sensitivity_hold",
    )
    session_db.update_quarantine_status(
        job_id="approved-locked-phi-1",
        status="IN_INSPECTION",
        audit_entry={"timestamp": time.time(), "status": "IN_INSPECTION"},
    )
    session_db.update_quarantine_status(
        job_id="approved-locked-phi-1",
        status="QUARANTINED",
        policy_action="sensitivity_hold",
        audit_entry={"timestamp": time.time(), "status": "QUARANTINED"},
    )
    session_db.update_quarantine_status(
        job_id="approved-locked-phi-1",
        status="RELEASED",
        policy_action="release",
        audit_entry={"timestamp": time.time(), "status": "RELEASED"},
    )

    plan_approved = analyzer.generate_sorting_plan(
        base_dir=str(ws),
        locked_files={"locked_phi.txt": "General_Notes"},
        runtime_settings=auto_settings,
    )
    assert "General_Notes" in plan_approved
    assert "locked_phi.txt" in plan_approved["General_Notes"]
    assert "locked_phi.txt" not in plan_approved.get("_Compliance_Quarantine", {})


def test_non_disk_scannable_ocr_audio_and_archive_member_truncation(
    tmp_path, session_db
):
    """Images/OCR, audio transcripts, and unpacked archives scan caller text and propagate truncation."""
    clear_shared_snippet_cache()
    evaluator = SensitivityEvaluator()
    assert evaluator.max_chars == DEFAULT_SENSITIVITY_MAX_CHARS

    # 1. Image / OCR caller-supplied text (plain str and truncated ExtractionResult)
    img_path = tmp_path / "lab_scan.png"
    img_path.write_bytes(b"\x89PNG\r\n\x1a\n")
    res_ocr = evaluator.evaluate(
        str(img_path),
        text_content="OCR extracted Patient MRN: 8842-9910 ICD-10: E11.9",
    )
    assert res_ocr.sensitivity_rating == "CRITICAL"
    assert res_ocr.evaluation_status == "OK"

    res_ocr_trunc = evaluator.evaluate(
        str(img_path),
        text_content=ExtractionResult(
            text="ordinary neutral image caption",
            status=ExtractionStatus.SUCCESS,
            truncated=True,
            truncation_reason="OCR_PAGE_LIMIT_EXCEEDED",
        ),
    )
    assert res_ocr_trunc.sensitivity_rating == "LOW"
    assert res_ocr_trunc.evaluation_status == "TRUNCATED"

    # 2. Audio transcript caller-supplied text
    audio_path = tmp_path / "consult_recording.mp3"
    audio_path.write_bytes(b"ID3\x03\x00\x00\x00\x00\x00\x00")
    res_audio = evaluator.evaluate(
        str(audio_path),
        text_content="Transcript: Patient MRN: 8842-9910 diagnosed with ICD-10: E11.9",
    )
    assert res_audio.sensitivity_rating == "CRITICAL"
    assert res_audio.evaluation_status == "OK"

    # 3. Unpacked archive with >50 KB benign member -> member ExtractionResult.truncated propagates -> MANUAL_REVIEW_REQUIRED
    ws = tmp_path / "archive_ws"
    ws.mkdir()

    trunc_zip = ws / "bundle_truncated_member.zip"
    with zipfile.ZipFile(trunc_zip, "w") as zf:
        zf.writestr(
            "big_member.txt", ("neutral operational archive text " * 2000)[:60000]
        )

    phi_zip = ws / "bundle_phi_member.zip"
    with zipfile.ZipFile(phi_zip, "w") as zf:
        zf.writestr(
            "clinical_member.txt",
            "Patient MRN: 8842-9910 ICD-10: E11.9 discharge notes",
        )

    service = QuarantineInterceptorService(
        db=session_db,
        auto_quarantine_ratings=["CRITICAL"],
        sensitivity_evaluator=evaluator,
    )

    staged_trunc_zip = service.stage_incoming_file(
        source_path=str(trunc_zip), base_dir=str(ws)
    )
    res_trunc_zip = service.process_quarantine_job(staged_trunc_zip["job_id"])
    assert res_trunc_zip["status"] == "MANUAL_REVIEW_REQUIRED"

    staged_phi_zip = service.stage_incoming_file(
        source_path=str(phi_zip), base_dir=str(ws)
    )
    res_phi_zip = service.process_quarantine_job(staged_phi_zip["job_id"])
    assert res_phi_zip["status"] == "QUARANTINED"


@pytest.mark.parametrize(
    ("filename", "payload", "helper"),
    [
        (
            "corrupt_stream.pdf",
            b"%PDF-1.4\ncorrupt stream payload without xref or eof",
            _extract_pdf_snippet,
        ),
        (
            "corrupt_header.pdf",
            b"NOT A REAL PDF FILE CONTENT",
            _extract_pdf_snippet,
        ),
        ("corrupt.docx", b"NOT A ZIP DOCX PAYLOAD", _extract_docx_snippet),
        ("corrupt.pptx", b"NOT A ZIP PPTX PAYLOAD", _extract_pptx_snippet),
        (
            "corrupt.odt",
            b"NOT A ZIP ODT PAYLOAD",
            lambda path: _run_strategy_snippet("odt", path),
        ),
        ("corrupt.xlsx", b"NOT A ZIP XLSX PAYLOAD", _extract_xlsx_snippet),
        ("corrupt.xls", b"NOT A VALID XLS BIFF STREAM", _extract_xls_snippet),
    ],
)
def test_corrupt_files_fast_snippet_returns_empty_and_evaluator_returns_error(
    tmp_path: Path, filename: str, payload: bytes, helper
):
    """Corrupt PDF/DOCX/PPTX/ODT/XLSX/XLS return '' in fast snippet helpers and ERROR in SensitivityEvaluator."""
    clear_shared_snippet_cache()
    corrupt_file = tmp_path / filename
    corrupt_file.write_bytes(payload)

    assert helper(str(corrupt_file)) == ""
    assert extract_fast_snippet(str(corrupt_file)) == ""

    evaluator = SensitivityEvaluator()
    res = evaluator.evaluate(str(corrupt_file))
    assert res.evaluation_status == "ERROR"
    assert res.sensitivity_rating == "UNVERIFIED"
    assert "error" in res.metadata
