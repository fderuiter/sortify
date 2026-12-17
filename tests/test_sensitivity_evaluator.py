"""Unit and integration tests for the dedicated content-based SensitivityEvaluator service."""

import json
import os
import threading
import time
from pathlib import Path
from unittest.mock import patch

import pytest

from app.config import Settings
from app.core.analyzer import IncrementalAnalyzer
from app.core.db import Database
from app.core.jev_classifier import JevClassifierEngine
from app.core.model_registry import SharedModelRegistry
from app.core.mover import AsyncMoveEngine
from app.core.quarantine_interceptor import QuarantineInterceptorService
from app.core.resilient_file_ops import resilient_file_hash
from app.core.sensitivity_evaluator import (
    SENSITIVITY_RULE_VERSION,
    SensitivityEvaluationResult,
    SensitivityEvaluator,
    clear_shared_snippet_cache,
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
