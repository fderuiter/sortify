"""Tests for Jev Fast-Path Triage Engine, SharedModelRegistry integration, and Watchdog Daemon triage pipeline."""

import os
import sys
import threading
import time

import pytest

from app.config import AppSettings
from app.core.analyzer import IncrementalAnalyzer, SortingPlan
from app.core.daemon import ContinuousWatchdogDaemon, DaemonState
from app.core.jev_classifier import JevClassificationResult, JevClassifierEngine
from app.core.shared_registry import SharedModelRegistry

pytestmark = pytest.mark.xdist_group(name="jev_triage")


@pytest.fixture(autouse=True)
def _bind_consented_settings():
    from types import SimpleNamespace

    registry = SharedModelRegistry.get_instance()
    registry.bind_settings(SimpleNamespace(AI_CONSENT_GRANTED=True, MODEL_THREADS=2))
    yield
    registry.clear_cached_settings()


def _is_ci_or_parallel() -> bool:
    return (
        "PYTEST_XDIST_WORKER" in os.environ
        or "CI" in os.environ
        or os.environ.get("GITHUB_ACTIONS") == "true"
    )


def _is_coverage_or_tracing_active() -> bool:
    if sys.gettrace() is not None:
        return True
    monitoring = getattr(sys, "monitoring", None)
    if monitoring is not None:
        coverage_id = getattr(monitoring, "COVERAGE_ID", None)
        if coverage_id is not None and monitoring.get_tool(coverage_id) is not None:
            return True
    return bool(os.environ.get("COVERAGE_RUN") or os.environ.get("COV_CORE_SOURCE"))


def test_shared_model_registry_jev_classifier():
    """Verify SharedModelRegistry initializes and caches a thread-safe JevClassifierEngine instance."""
    registry = SharedModelRegistry.get_instance()
    engine1 = registry.get_jev_classifier()
    engine2 = registry.get_jev_classifier()

    assert isinstance(engine1, JevClassifierEngine)
    assert engine1 is engine2

    # Verify thread safety with concurrent requests
    instances = []

    def fetch_instance():
        instances.append(registry.get_jev_classifier())

    threads = [threading.Thread(target=fetch_instance) for _ in range(10)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert len(instances) == 10
    assert all(inst is engine1 for inst in instances)


def test_jev_classifier_engine_classification_schema_and_sla(tmp_path):
    """Verify JevClassifierEngine outputs typed schemas within sub-150 ms SLA."""
    engine = JevClassifierEngine()

    # Create dummy files for testing
    financial_file = tmp_path / "invoice_2026_q1.csv"
    financial_file.write_text("Invoice ID, Amount, Tax, Total\n1001, $500, $50, $550\n")

    legal_file = tmp_path / "nda_agreement_signed.pdf"
    legal_file.write_text("Non-disclosure agreement and terms of confidentiality.")

    medical_file = tmp_path / "patient_lab_report.txt"
    medical_file.write_text("Patient clinical report and lab diagnosis.")

    unclassified_file = tmp_path / "unknown_binary_data.dat"
    unclassified_file.write_bytes(b"\x00\x01\x02\x03\x04")

    sla_threshold = 500.0 if _is_ci_or_parallel() else 150.0

    # SLA and Schema Check: Financial File
    t0 = time.perf_counter()
    res_fin = engine.classify(str(financial_file))
    elapsed_ms = (time.perf_counter() - t0) * 1000.0

    assert elapsed_ms < sla_threshold  # SLA < 150 ms (scaled in CI/parallel)
    assert isinstance(res_fin, JevClassificationResult)
    assert res_fin.is_classified is True
    assert res_fin.confidence >= 0.5
    assert "Financial" in res_fin.category
    assert res_fin.sensitivity_rating in ("HIGH", "CRITICAL")
    assert res_fin.archival_priority == 1
    assert res_fin["category"] == res_fin.category  # dict-like bracket access check
    assert res_fin.get("sensitivity_rating") == res_fin.sensitivity_rating

    # SLA and Schema Check: Legal File
    t0 = time.perf_counter()
    res_leg = engine.classify(str(legal_file))
    elapsed_ms = (time.perf_counter() - t0) * 1000.0

    assert elapsed_ms < sla_threshold
    assert res_leg.is_classified is True
    assert "Legal" in res_leg.category
    assert res_leg.sensitivity_rating in ("HIGH", "CRITICAL")

    # SLA and Schema Check: Medical File
    t0 = time.perf_counter()
    res_med = engine.classify(str(medical_file))
    elapsed_ms = (time.perf_counter() - t0) * 1000.0

    assert elapsed_ms < sla_threshold
    assert res_med.is_classified is True
    assert "Medical" in res_med.category
    assert res_med.sensitivity_rating in ("CRITICAL", "HIGH")

    # Fallback / Unclassified Check
    res_unclassified = engine.classify(str(unclassified_file))
    assert res_unclassified.is_classified is False
    assert res_unclassified.category == "Unclassified"
    assert res_unclassified.confidence < 0.5


def test_jev_classifier_engine_exception_safety():
    """Verify JevClassifierEngine handles unexpected exceptions safely without failing."""
    engine = JevClassifierEngine()

    class FaultyPath:
        def __str__(self):
            raise RuntimeError("Forced path string conversion failure")

    res = engine.classify(FaultyPath())  # type: ignore
    assert isinstance(res, JevClassificationResult)
    assert res.is_classified is False
    assert res.confidence == 0.0


def test_file_analyzer_generate_sorting_plan_with_jev_results(tmp_path):
    """Verify IncrementalAnalyzer.generate_sorting_plan incorporates Jev typed results."""
    from unittest.mock import Mock

    mock_db = Mock()
    mock_db.get_model_metadata.return_value = None
    mock_db.get_all_documents.return_value = [
        ("invoice_2026.csv", "Invoice ID, Amount", "hash123", None)
    ]

    analyzer = IncrementalAnalyzer(max_folders=5, stop_words=set(), db=mock_db)

    jev_res = JevClassificationResult(
        category="Financial Reports",
        sensitivity_rating="HIGH",
        sensitivity_score=0.85,
        archival_priority=1,
        archival_priority_score=0.90,
        confidence=0.95,
        is_classified=True,
    )

    jev_results = {"invoice_2026.csv": jev_res}

    plan = analyzer.generate_sorting_plan(
        str(tmp_path), fast_path_only=True, jev_results=jev_results
    )

    assert isinstance(plan, SortingPlan)
    assert "Financial Reports" in plan
    node = plan["Financial Reports"]["invoice_2026.csv"]
    assert node["routed_by"] == "jev_classifier"
    assert node["category"] == "Financial Reports"
    assert node["sensitivity_rating"] == "HIGH"
    assert node["archival_priority"] == 1


@pytest.mark.anyio
async def test_daemon_triage_file_path_jev_fast_path(tmp_path, monkeypatch):
    """Verify ContinuousWatchdogDaemon._triage_file_path routes via Jev fast-path triage."""
    from app.core.db_conn import clear_connection_cache

    SharedModelRegistry._instance = None
    base_dir = tmp_path / "monitored"
    base_dir.mkdir()

    invoice_file = base_dir / "invoice_2026.csv"
    invoice_file.write_text("Invoice ID, Total\n1, 100")

    settings = AppSettings()
    settings.AI_CONSENT_GRANTED = True
    settings.AUTO_QUARANTINE_RATINGS = []
    monkeypatch.setattr(AppSettings, "load", lambda self: None)
    daemon = ContinuousWatchdogDaemon(settings, str(base_dir))
    daemon.state = DaemonState.RUNNING

    try:
        await daemon._triage_file_path(str(invoice_file))

        # Verify file was categorized and moved into Financial Reports target directory
        expected_moved_file = base_dir / "Financial Reports" / "invoice_2026.csv"
        assert expected_moved_file.exists()
        assert not invoice_file.exists()
    finally:
        daemon.stop()
        clear_connection_cache(only_current_and_inactive=False)


@pytest.mark.anyio
async def test_daemon_triage_unclassified_fallback(tmp_path):
    """Verify ContinuousWatchdogDaemon._triage_file_path falls back cleanly when unclassified."""
    from app.core.db_conn import clear_connection_cache

    base_dir = tmp_path / "monitored"
    base_dir.mkdir()

    unclassified_file = base_dir / "random_file.dat"
    unclassified_file.write_bytes(b"1234567890")

    settings = AppSettings()
    daemon = ContinuousWatchdogDaemon(settings, str(base_dir))
    daemon.state = DaemonState.RUNNING

    try:
        await daemon._triage_file_path(str(unclassified_file))
    finally:
        daemon.stop()
        clear_connection_cache(only_current_and_inactive=False)

    # Under default hold_in_place policy, the unclassified unsupported file falls
    # through to the slow path, stays safely in place (no Miscellaneous folder),
    # and is queued in the persistent review queue.
    assert unclassified_file.exists()
    assert unclassified_file.read_bytes() == b"1234567890"
    assert not (base_dir / "Miscellaneous").exists()
    assert not (base_dir / "Review Required").exists()
    from app.core.services import acquire_services

    lease = acquire_services()
    try:
        pending = lease.db.list_review_queue_items(
            base_dir=str(base_dir), status="pending"
        )
        assert any(item["source_path"] == "random_file.dat" for item in pending)
    finally:
        lease.close()


@pytest.mark.anyio
async def test_daemon_triage_leaves_no_duplicate(tmp_path):
    from app.core.db_conn import clear_connection_cache

    base_dir = tmp_path / "monitored"
    base_dir.mkdir()
    (base_dir / "random_file.dat").write_bytes(b"1234567890")

    daemon = ContinuousWatchdogDaemon(AppSettings(), str(base_dir))
    daemon.state = DaemonState.RUNNING
    try:
        await daemon._triage_file_path(str(base_dir / "random_file.dat"))
    finally:
        daemon.stop()
        clear_connection_cache(only_current_and_inactive=False)

    files = [
        p
        for p in base_dir.rglob("*")
        if p.is_file() and "_Quarantine_Staging" not in p.parts
    ]
    assert len(files) == 1


def test_file_analyzer_internal_jev_fallback_when_jev_results_none(tmp_path):
    """Verify IncrementalAnalyzer.generate_sorting_plan executes internal Jev fallback when jev_results is None."""
    from unittest.mock import Mock

    invoice_file = tmp_path / "invoice_2026_q1.csv"
    invoice_file.write_text("Invoice ID, Amount, Tax, Total\n1001, $500, $50, $550\n")

    mock_db = Mock()
    mock_db.get_model_metadata.return_value = None
    mock_db.get_all_documents.return_value = [
        ("invoice_2026_q1.csv", "Invoice ID, Amount, Tax, Total", "hash123", None)
    ]

    analyzer = IncrementalAnalyzer(max_folders=5, stop_words=set(), db=mock_db)

    # Call generate_sorting_plan with jev_results=None
    plan = analyzer.generate_sorting_plan(
        str(tmp_path), fast_path_only=True, jev_results=None
    )

    assert isinstance(plan, SortingPlan)
    assert "Financial Reports" in plan
    node = plan["Financial Reports"]["invoice_2026_q1.csv"]
    assert node["routed_by"] == "jev_classifier"
    assert node["category"] == "Financial Reports"
    assert node["sensitivity_rating"] in ("HIGH", "CRITICAL")


def test_file_analyzer_internal_jev_fallback_when_file_absent_from_jev_results(
    tmp_path,
):
    """Verify IncrementalAnalyzer.generate_sorting_plan executes internal Jev fallback for files absent from caller-provided jev_results."""
    from unittest.mock import Mock

    mock_db = Mock()
    mock_db.get_model_metadata.return_value = None
    mock_db.get_all_documents.return_value = [
        ("explicit.txt", "Explicit file text", "hash1", None),
        (
            "nda_agreement.pdf",
            "Non-disclosure agreement and legal terms",
            "hash2",
            None,
        ),
    ]

    analyzer = IncrementalAnalyzer(max_folders=5, stop_words=set(), db=mock_db)

    explicit_res = JevClassificationResult(
        category="Administrative Records",
        is_classified=True,
        confidence=0.9,
    )
    jev_results = {"explicit.txt": explicit_res}

    plan = analyzer.generate_sorting_plan(
        str(tmp_path), fast_path_only=True, jev_results=jev_results
    )

    assert isinstance(plan, SortingPlan)
    # Explicitly provided item
    assert "Administrative Records" in plan
    assert (
        plan["Administrative Records"]["explicit.txt"]["routed_by"] == "jev_classifier"
    )

    # Absent item should trigger internal Jev fallback and get classified as Legal Documents
    assert "Legal Documents" in plan
    node_legal = plan["Legal Documents"]["nda_agreement.pdf"]
    assert node_legal["routed_by"] == "jev_classifier"
    assert node_legal["category"] == "Legal Documents"


def test_file_analyzer_internal_jev_fallback_precedence(tmp_path):
    """Verify caller-provided jev_results take precedence over internal Jev fallback."""
    from unittest.mock import Mock

    mock_db = Mock()
    mock_db.get_model_metadata.return_value = None
    mock_db.get_all_documents.return_value = [
        ("invoice_2026_q1.csv", "Invoice ID, Amount, Tax, Total", "hash123", None)
    ]

    analyzer = IncrementalAnalyzer(max_folders=5, stop_words=set(), db=mock_db)

    # Caller explicitly provides unclassified result for invoice_2026_q1.csv
    caller_unclassified = JevClassificationResult(
        category="Unclassified",
        is_classified=False,
        confidence=0.0,
    )
    jev_results = {"invoice_2026_q1.csv": caller_unclassified}

    plan = analyzer.generate_sorting_plan(
        str(tmp_path), fast_path_only=True, jev_results=jev_results
    )

    # Because caller provided explicit result (unclassified), internal fallback does NOT override caller's result
    assert "Financial Reports" not in plan


def test_file_analyzer_internal_jev_fallback_exception_handling(tmp_path, monkeypatch):
    """Verify IncrementalAnalyzer handles exceptions during internal Jev fallback gracefully."""
    from unittest.mock import Mock

    mock_db = Mock()
    mock_db.get_model_metadata.return_value = None
    mock_db.get_all_documents.return_value = [
        ("invoice_2026.csv", "Invoice ID, Amount", "hash123", None)
    ]

    analyzer = IncrementalAnalyzer(max_folders=5, stop_words=set(), db=mock_db)

    # Mock JevClassifierEngine.classify to raise an exception
    def faulty_classify(*args, **kwargs):
        raise RuntimeError("Simulated Jev engine crash")

    monkeypatch.setattr(JevClassifierEngine, "classify", faulty_classify)

    # Should log warning and not crash, falling through gracefully
    plan = analyzer.generate_sorting_plan(
        str(tmp_path), fast_path_only=True, jev_results=None
    )
    assert isinstance(plan, SortingPlan)


def test_file_analyzer_internal_jev_fallback_windows_paths(tmp_path):
    """Verify internal Jev fallback handles Windows-style backslash paths properly."""
    from unittest.mock import Mock

    mock_db = Mock()
    mock_db.get_model_metadata.return_value = None
    mock_db.get_all_documents.return_value = [
        (
            "sub\\invoice_2026_win.csv",
            "Invoice ID, Amount, Tax, Total\n1001, $500, $50, $550\n",
            "hash_win",
            None,
        )
    ]

    analyzer = IncrementalAnalyzer(max_folders=5, stop_words=set(), db=mock_db)

    plan = analyzer.generate_sorting_plan(
        str(tmp_path), fast_path_only=True, jev_results=None
    )

    assert isinstance(plan, SortingPlan)
    assert "Financial Reports" in plan
    category_plan = plan["Financial Reports"]
    possible_keys = {"sub\\invoice_2026_win.csv", "sub/invoice_2026_win.csv"}
    node = None
    for k in possible_keys:
        if k in category_plan:
            node = category_plan[k]
            break
        elif (
            "sub" in category_plan
            and isinstance(category_plan["sub"], dict)
            and k in category_plan["sub"]
        ):
            node = category_plan["sub"][k]
            break
    if node is None:
        for sub_k, sub_v in category_plan.items():
            if isinstance(sub_v, dict):
                for k in possible_keys:
                    if k in sub_v:
                        node = sub_v[k]
                        break
                if node:
                    break
    assert node is not None, (
        f"Could not find node in plan['Financial Reports']: {category_plan}"
    )
    assert node["routed_by"] == "jev_classifier"
    assert node["category"] == "Financial Reports"


def test_jev_fast_snippet_extraction_pdf_docx_xlsx(tmp_path):
    """Verify fast snippet extraction for generic PDF, DOCX, and XLSX files."""
    import docx
    import openpyxl
    import pypdf  # noqa: F401
    from reportlab.lib.pagesizes import letter
    from reportlab.pdfgen import canvas

    engine = JevClassifierEngine()

    # 1. Generic PDF file scan_001.pdf containing "Invoice"
    pdf_path = tmp_path / "scan_001.pdf"
    c = canvas.Canvas(str(pdf_path), pagesize=letter)
    c.drawString(100, 750, "Invoice #10023 - Financial Statement and Billing")
    c.save()

    sla_threshold = 1500.0 if _is_ci_or_parallel() else 150.0

    t0 = time.perf_counter()
    res_pdf = engine.classify(str(pdf_path))
    pdf_elapsed_ms = (time.perf_counter() - t0) * 1000.0

    assert pdf_elapsed_ms < sla_threshold
    assert res_pdf.is_classified is True
    assert res_pdf.confidence >= 0.50
    assert "Financial" in res_pdf.category

    # 2. Generic DOCX file doc_001.docx containing "Contract" and "NDA"
    docx_path = tmp_path / "doc_001.docx"
    doc = docx.Document()
    doc.add_paragraph("Legal NDA Contract and Confidentiality Agreement.")
    doc.save(str(docx_path))

    t0 = time.perf_counter()
    res_docx = engine.classify(str(docx_path))
    docx_elapsed_ms = (time.perf_counter() - t0) * 1000.0

    assert docx_elapsed_ms < sla_threshold
    assert res_docx.is_classified is True
    assert res_docx.confidence >= 0.50
    assert "Legal" in res_docx.category

    # 3. Generic XLSX file sheet_001.xlsx containing "Payroll" and "Ledger"
    xlsx_path = tmp_path / "sheet_001.xlsx"
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append(["Payroll", "Ledger", "Balance"])
    ws.append([1000, 500, 1500])
    wb.save(str(xlsx_path))
    wb.close()

    res_xlsx = engine.classify(str(xlsx_path))
    assert res_xlsx.is_classified is True
    assert res_xlsx.confidence >= 0.50
    assert "Financial" in res_xlsx.category


def test_jev_fast_snippet_extraction_encrypted_and_corrupt(tmp_path):
    """Verify encrypted and corrupt binary documents fail gracefully with confidence < 0.50."""
    import pypdf

    engine = JevClassifierEngine()

    # 1. Encrypted PDF
    encrypted_pdf = tmp_path / "encrypted_scan.pdf"
    writer = pypdf.PdfWriter()
    writer.add_blank_page(width=612, height=792)
    writer.encrypt("secret_password")
    with open(encrypted_pdf, "wb") as f:
        writer.write(f)
    writer.close()

    res_enc = engine.classify(str(encrypted_pdf))
    assert isinstance(res_enc, JevClassificationResult)
    assert res_enc.confidence < 0.50
    assert res_enc.is_classified is False

    # 2. Corrupt PDF file
    corrupt_pdf = tmp_path / "corrupt_file.pdf"
    corrupt_pdf.write_bytes(b"%PDF-1.4\x00\xff\xfe\xfdCORRUPT_HEADER_AND_STREAM")

    res_corrupt = engine.classify(str(corrupt_pdf))
    assert isinstance(res_corrupt, JevClassificationResult)
    assert res_corrupt.confidence < 0.50
    assert res_corrupt.is_classified is False

    # 3. Corrupt DOCX file
    corrupt_docx = tmp_path / "corrupt_doc.docx"
    corrupt_docx.write_bytes(b"PK\x03\x04CORRUPT_ZIP_DATA")

    res_corrupt_docx = engine.classify(str(corrupt_docx))
    assert isinstance(res_corrupt_docx, JevClassificationResult)
    assert res_corrupt_docx.confidence < 0.50
    assert res_corrupt_docx.is_classified is False


def test_build_jev_results_lookup_matching_and_precedence():
    """Verify _build_jev_results_lookup handles normalization, boundaries, precedence, and explicit None."""
    from app.core.analyzer import _build_jev_results_lookup

    # Empty / None / empty-string-only maps
    assert _build_jev_results_lookup(None)("any/file.txt") == (False, None)
    assert _build_jev_results_lookup({})("any/file.txt") == (False, None)
    assert _build_jev_results_lookup({"": "ignored"})("any/file.txt") == (False, None)

    # Exact, Windows backslash, basename, and absolute-to-relative suffix matches
    lookup = _build_jev_results_lookup(
        {
            "": "empty_key_ignored",
            "docs/exact.txt": "exact_val",
            r"win\sub\report.csv": "win_val",
            "base_only.pdf": "base_val",
            "/abs/root/nested/invoice.pdf": "abs_val",
            "bar.txt": "bar_val",
            "foo/target.txt": "foo_target_val",
            "explicit_none.csv": None,
        }
    )

    # Exact match
    assert lookup("docs/exact.txt") == (True, "exact_val")
    # Windows backslash normalization (query with POSIX or Windows separators)
    assert lookup("win/sub/report.csv") == (True, "win_val")
    assert lookup(r"win\sub\report.csv") == (True, "win_val")
    assert lookup("/mnt/data/win/sub/report.csv") == (True, "win_val")
    # Basename match (including Windows-style query path on POSIX)
    assert lookup(r"folder\sub\base_only.pdf") == (True, "base_val")
    assert lookup("folder/sub/base_only.pdf") == (True, "base_val")
    # Absolute-to-relative suffix matches
    assert lookup("nested/invoice.pdf") == (True, "abs_val")
    assert lookup("invoice.pdf") == (True, "abs_val")
    # Relative-to-absolute suffix match
    assert lookup("/other/prefix/docs/exact.txt") == (True, "exact_val")

    # Slash-boundary non-matches: partial filename or directory name fragments must NOT match
    assert lookup("foobar.txt") == (False, None)
    assert lookup("dir/foobar.txt") == (False, None)
    assert lookup("myfoo/target.txt") == (False, None)
    assert lookup("other/nested/different.pdf") == (False, None)
    assert lookup("") == (False, None)

    # Explicit None entry returns (True, None)
    assert lookup("explicit_none.csv") == (True, None)
    assert lookup(r"sub\explicit_none.csv") == (True, None)

    # First-match precedence: lowest insertion index wins across exact, basename, and suffix matches
    precedence_base_first = _build_jev_results_lookup(
        {
            "shared.csv": "first_basename",
            "sub/shared.csv": "second_exact",
        }
    )
    assert precedence_base_first("sub/shared.csv") == (True, "first_basename")

    precedence_exact_first = _build_jev_results_lookup(
        {
            "sub/shared.csv": "first_exact",
            "shared.csv": "second_basename",
        }
    )
    assert precedence_exact_first("sub/shared.csv") == (True, "first_exact")

    precedence_suffix_first = _build_jev_results_lookup(
        {
            "/abs/dir/sub/shared.csv": "first_suffix",
            "sub/shared.csv": "second_exact",
        }
    )
    assert precedence_suffix_first("sub/shared.csv") == (True, "first_suffix")


def test_generate_sorting_plan_jev_lookup_edge_cases_and_explicit_none(
    tmp_path, monkeypatch
):
    """Verify generate_sorting_plan preserves JEV matching semantics, boundaries, precedence, and explicit None suppression."""
    from unittest.mock import Mock

    classify_calls: list[str] = []

    def _spy_classify(self, file_path, text_content=None):
        classify_calls.append(str(file_path))
        return JevClassificationResult(
            category="Financial Reports",
            sensitivity_rating="LOW",
            confidence=0.95,
            is_classified=True,
        )

    monkeypatch.setattr(JevClassifierEngine, "classify", _spy_classify)

    mock_db = Mock()
    mock_db.get_model_metadata.return_value = None
    mock_db.get_all_documents.return_value = [
        (r"win\sub\tax_doc.txt", "generic text", "h1", None),
        ("nested/abs_match.txt", "generic text", "h2", None),
        ("deep/base_match.txt", "generic text", "h3", None),
        ("foobar.txt", "generic text", "h4", None),
        ("sub/precedence.txt", "generic text", "h5", None),
        ("invoice_suppressed.csv", "Invoice ID, Amount, Total", "h6", None),
        (r"raw\archive_blob.xyzblob", None, "h7", None),
    ]

    analyzer = IncrementalAnalyzer(max_folders=5, stop_words=set(), db=mock_db)

    jev_results = {
        "": JevClassificationResult(
            category="Should Not Match", is_classified=True, confidence=0.9
        ),
        "win/sub/tax_doc.txt": JevClassificationResult(
            category="Tax Records", is_classified=True, confidence=0.9
        ),
        f"{tmp_path}/nested/abs_match.txt": JevClassificationResult(
            category="Legal Documents", is_classified=True, confidence=0.9
        ),
        "base_match.txt": JevClassificationResult(
            category="HR Records", is_classified=True, confidence=0.9
        ),
        "bar.txt": JevClassificationResult(
            category="Wrong Boundary", is_classified=True, confidence=0.9
        ),
        "precedence.txt": JevClassificationResult(
            category="First Inserted", is_classified=True, confidence=0.9
        ),
        "sub/precedence.txt": JevClassificationResult(
            category="Second Inserted", is_classified=True, confidence=0.9
        ),
        "invoice_suppressed.csv": None,
        "/external/root/raw/archive_blob.xyzblob": JevClassificationResult(
            category="Binary Archives", is_classified=True, confidence=0.9
        ),
    }

    plan = analyzer.generate_sorting_plan(
        str(tmp_path), fast_path_only=True, jev_results=jev_results
    )

    assert isinstance(plan, SortingPlan)
    assert r"win\sub\tax_doc.txt" in plan.get("Tax Records", {})
    assert "nested/abs_match.txt" in plan.get("Legal Documents", {})
    assert "deep/base_match.txt" in plan.get("HR Records", {})
    # Boundary non-match: bar.txt must NOT match foobar.txt
    assert "foobar.txt" not in plan.get("Wrong Boundary", {})
    # First-match precedence: basename inserted before exact path wins
    assert "sub/precedence.txt" in plan.get("First Inserted", {})
    assert "sub/precedence.txt" not in plan.get("Second Inserted", {})
    # Unsupported file loop matches via indexed lookup
    assert r"raw\archive_blob.xyzblob" in plan.get("Binary Archives", {})
    # Explicit None suppresses internal JEV fallback for invoice_suppressed.csv
    assert not any("invoice_suppressed.csv" in call for call in classify_calls)
    assert "invoice_suppressed.csv" not in plan.get("Financial Reports", {})


def test_generate_sorting_plan_jev_lookup_scaling_regression(tmp_path):
    """Verify generate_sorting_plan scales linearly with large jev_results without quadratic slowdown."""
    from unittest.mock import Mock

    class _CountingJevResults(dict[str, JevClassificationResult]):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.scan_count = 0

        def items(self):
            self.scan_count += 1
            return super().items()

        def __iter__(self):
            self.scan_count += 1
            return super().__iter__()

        def keys(self):
            self.scan_count += 1
            return super().keys()

        def values(self):
            self.scan_count += 1
            return super().values()

    tracing_active = _is_coverage_or_tracing_active()
    num_files = 500 if tracing_active else 2500
    docs = [
        (f"dir_{i % 25}/doc_{i:05d}.txt", f"plain document {i}", f"hash_{i}", None)
        for i in range(num_files)
    ]
    jev_results = _CountingJevResults(
        {
            f"{tmp_path}/dir_{i % 25}/doc_{i:05d}.txt": JevClassificationResult(
                category="Financial Reports",
                sensitivity_rating="LOW",
                confidence=0.9,
                is_classified=True,
            )
            for i in range(num_files)
        }
    )

    mock_db = Mock()
    mock_db.get_model_metadata.return_value = None
    mock_db.get_all_documents.return_value = docs

    analyzer = IncrementalAnalyzer(max_folders=5, stop_words=set(), db=mock_db)

    t0 = time.perf_counter()
    plan = analyzer.generate_sorting_plan(
        str(tmp_path), fast_path_only=True, jev_results=jev_results
    )
    elapsed_s = time.perf_counter() - t0

    routed = plan.get("Financial Reports", {})
    assert len(routed) == num_files
    # Deterministic O(N + M) invariant: jev_results must be scanned a constant number
    # of times (index build + unmatched pass), never once per file.
    assert jev_results.scan_count <= 2, (
        f"Expected O(1) scans of jev_results, observed {jev_results.scan_count} "
        f"for {num_files} files"
    )
    # Indexed O(N + M) lookup runs in well under 1s locally (vs multi-second O(N * M) scans).
    # Branch coverage instrumentation adds ~20-50x Python loop overhead in CI shards.
    if tracing_active:
        max_allowed_s = 20.0
    else:
        max_allowed_s = 10.0 if _is_ci_or_parallel() else 4.0
    assert elapsed_s < max_allowed_s, (
        f"generate_sorting_plan took {elapsed_s:.2f}s for {num_files} files "
        f"(limit {max_allowed_s:.1f}s)"
    )
