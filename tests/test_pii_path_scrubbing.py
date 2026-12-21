"""Unit tests for in-place PII pattern scrubbing in path utilities and GenerativeNamingStrategy."""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from app.core.analyzer_strategies import GenerativeNamingStrategy
from app.core.model_registry import SharedModelRegistry
from app.core.path_utils import (
    _sanitize_folder_key_with_base,
    sanitize_name,
    scrub_pii_from_filename,
)

pytestmark = pytest.mark.cross_platform


@pytest.fixture(autouse=True)
def _bind_consented_settings():
    registry = SharedModelRegistry.get_instance()
    registry.bind_settings(SimpleNamespace(AI_CONSENT_GRANTED=True, MODEL_THREADS=2))
    yield
    registry.clear_cached_settings()


def test_scrub_pii_from_filename_ssn():
    """Verify SSN pattern scrubbing from filenames."""
    raw = "Tax Statement 123-45-6789 2023.pdf"
    clean = scrub_pii_from_filename(raw)
    assert "123-45-6789" not in clean
    assert "Tax Statement" in clean
    assert "2023.pdf" in clean


def test_scrub_pii_from_filename_credit_card():
    """Verify credit card number scrubbing from filenames."""
    raw = "Invoice 4532-0150-1234-5678 Paid.docx"
    clean = scrub_pii_from_filename(raw)
    assert "4532-0150-1234-5678" not in clean
    assert "Invoice" in clean
    assert "Paid.docx" in clean


def test_scrub_pii_from_filename_email():
    """Verify email pattern scrubbing from filenames."""
    raw = "Contact Info john.doe@example.com Notes.txt"
    clean = scrub_pii_from_filename(raw)
    assert "john.doe@example.com" not in clean
    assert "Contact Info" in clean
    assert "Notes.txt" in clean


def test_scrub_pii_from_filename_phone():
    """Verify phone number scrubbing from filenames."""
    raw = "Call Logs 555-123-4567 Details"
    clean = scrub_pii_from_filename(raw)
    assert "555-123-4567" not in clean
    assert "Call Logs" in clean
    assert "Details" in clean


def test_scrub_pii_from_filename_medical_record():
    """Verify medical record / patient ID pattern scrubbing."""
    raw1 = "Patient MRN-98765 Lab Results"
    clean1 = scrub_pii_from_filename(raw1)
    assert "MRN-98765" not in clean1
    assert "Lab Results" in clean1

    raw2 = "Patient ID 12345 Healthcare File"
    clean2 = scrub_pii_from_filename(raw2)
    assert "Patient ID 12345" not in clean2
    assert "Healthcare File" in clean2


def test_scrub_pii_from_filename_preserves_generic_clinical_nouns():
    """Verify benign filenames with generic clinical nouns are not falsely stripped as PHI."""
    benign_names = [
        "patient_health_data.txt",
        "medical_patient_chart.txt",
        "patient_lab_results_2026.pdf",
        "patient_records_archive.zip",
        "diagnosis_report.pdf",
        "medication_list.docx",
        "doctor_notes.txt",
    ]
    for name in benign_names:
        assert scrub_pii_from_filename(name) == name


def test_scrub_pii_from_filename_strips_actual_clinical_phi():
    """Verify real clinical PII/PHI (person names, diagnoses, medications, SSNs) are still scrubbed."""
    clean_patient = scrub_pii_from_filename("patient_jane_doe_health_data.txt")
    assert "jane" not in clean_patient.lower()
    assert "doe" not in clean_patient.lower()
    assert "health_data.txt" in clean_patient

    clean_dr = scrub_pii_from_filename("Dr. Jane Smith Notes.pdf")
    assert "jane" not in clean_dr.lower()
    assert "smith" not in clean_dr.lower()
    assert "Notes.pdf" in clean_dr

    clean_dx = scrub_pii_from_filename("diagnosis_type_2_diabetes_report.pdf")
    assert "diabetes" not in clean_dx.lower()
    assert "report.pdf" in clean_dx

    clean_med = scrub_pii_from_filename("medication_metformin_500mg_summary.pdf")
    assert "metformin" not in clean_med.lower()
    assert "500mg" not in clean_med.lower()
    assert "summary.pdf" in clean_med


def test_sanitize_name_invokes_pii_scrubbing():
    """Verify sanitize_name scrubs PII before standard OS sanitization."""
    raw = "User john.doe@example.com Record"
    sanitized = sanitize_name(raw)
    assert "john.doe@example.com" not in sanitized
    assert "User" in sanitized
    assert "Record" in sanitized


def test_sanitize_folder_key_invokes_pii_scrubbing():
    """Verify _sanitize_folder_key_with_base scrubs PII from folder keys."""
    raw = "Folder/123-45-6789/Documents"
    sanitized_key, transformed = _sanitize_folder_key_with_base(raw)
    assert transformed is True
    assert "123-45-6789" not in sanitized_key
    assert "Folder" in sanitized_key
    assert "Documents" in sanitized_key


def test_generative_naming_strategy_scrubs_pii_and_retains_descriptive_name():
    """Verify GenerativeNamingStrategy scrubs PII from generated folder candidates."""
    strategy = GenerativeNamingStrategy()
    strategy.stop_words = {"the", "and"}
    strategy.max_features = 3
    strategy.generator = MagicMock()

    documents = ["Medical tax statements for 2023", "Hospital visit records"]

    with patch.object(
        strategy, "_run_prompt", return_value="Medical Tax Statements 123-45-6789"
    ):
        folder_name = strategy._get_cluster_keywords(documents)
        assert "123-45-6789" not in folder_name
        assert "Medical Tax Statements" in folder_name


def test_generative_naming_strategy_over_scrubbed_fallback():
    """Verify over-scrubbed candidate (only PII) falls back to non-generative TF-IDF keyphrase extraction."""
    strategy = GenerativeNamingStrategy()
    strategy.stop_words = {"the", "and"}
    strategy.max_features = 3
    strategy.generator = MagicMock()

    documents = [
        "Healthcare report for annual checkup",
        "Medical laboratory assessment",
    ]

    # Prompt returns candidate that consists entirely of PII
    with patch.object(
        strategy, "_run_prompt", return_value="john.doe@example.com 123-45-6789"
    ):
        folder_name = strategy._get_cluster_keywords(documents)
        # Should fall back to super()._get_cluster_keywords(documents) (TF-IDF extraction)
        assert "john.doe@example.com" not in folder_name
        assert "123-45-6789" not in folder_name
        assert len(folder_name) >= 2
        assert folder_name != "Unnamed_safe"
