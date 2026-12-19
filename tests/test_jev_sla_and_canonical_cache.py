"""Tests for Jev 150 ms fast-path SLA, bounded office extraction, cooperative budgets, and Phase 0->1.5 canonical caching."""

from __future__ import annotations

import io
import os
import sys
import time
from pathlib import Path
from unittest.mock import patch

import docx
import openpyxl
import pytest

from app.config import Settings
from app.core.db import Database
from app.core.extractor_strategies import _extract_docx_text, _stream_openpyxl_workbook
from app.core.jev_classifier import (
    JevClassificationResult,
    JevClassifierEngine,
    warmup_fast_snippet_parsers,
)
from app.core.quarantine_interceptor import QuarantineInterceptorService
from app.core.sensitivity_evaluator import (
    _SNIPPET_EXTRACTORS,
    SensitivityEvaluator,
    _extract_xlsx_snippet,
    clear_shared_snippet_cache,
)

pytestmark = pytest.mark.xdist_group(name="jev_triage")


def _is_ci_or_tracing() -> bool:
    if (
        "PYTEST_XDIST_WORKER" in os.environ
        or "CI" in os.environ
        or os.environ.get("GITHUB_ACTIONS") == "true"
        or sys.gettrace() is not None
        or os.environ.get("COVERAGE_RUN")
        or os.environ.get("COV_CORE_SOURCE")
    ):
        return True
    monitoring = getattr(sys, "monitoring", None)
    if monitoring is not None:
        coverage_id = getattr(monitoring, "COVERAGE_ID", None)
        if coverage_id is not None and monitoring.get_tool(coverage_id) is not None:
            return True
    return False


def test_filename_short_circuit_skips_disk_extraction_for_office_files(tmp_path: Path):
    """Filename-matched office files skip disk snippet extraction when text_content is None."""
    docx_path = tmp_path / "invoice_2026_large.docx"
    doc = docx.Document()
    for i in range(400):
        doc.add_paragraph(f"Row {i}: " + "x" * 100)
    doc.save(str(docx_path))

    engine = JevClassifierEngine()
    engine.clear_cache()
    clear_shared_snippet_cache()

    with patch(
        "app.core.jev_classifier.extract_fast_snippet",
        side_effect=AssertionError("Disk snippet extraction should be short-circuited"),
    ):
        t0 = time.perf_counter()
        res = engine.classify(str(docx_path))
        elapsed_ms = (time.perf_counter() - t0) * 1000.0

    assert res.is_classified is True
    assert res.category == "Financial Reports"
    assert res.metadata.get("short_circuited") == "filename"
    assert elapsed_ms < (500.0 if _is_ci_or_tracing() else 150.0)

    # When require_content=True, snippet extraction is NOT short-circuited
    engine.clear_cache()
    clear_shared_snippet_cache()
    calls: list[str] = []

    def _spy_extract(file_path: str, **_kwargs):
        calls.append(file_path)
        return "contract nda legal agreement compliance privacy court bylaws"

    with patch(
        "app.core.jev_classifier.extract_fast_snippet", side_effect=_spy_extract
    ):
        res_forced = engine.classify(str(docx_path), require_content=True)

    assert len(calls) == 1
    assert res_forced.category == "Legal Documents"
    assert "short_circuited" not in res_forced.metadata


def test_xlsx_sparse_empty_prefix_rows_stops_early_within_sla(tmp_path: Path):
    """Sparse XLSX sheets with 30,000 empty prefix rows count empty rows toward scanned row budget."""
    xlsx_path = tmp_path / "sparse_sheet.xlsx"
    wb = openpyxl.Workbook(write_only=True)
    ws = wb.create_sheet()
    for _ in range(30000):
        ws.append([None])
    ws.append(["Invoice", "Payroll", "Ledger"])
    wb.save(str(xlsx_path))
    wb.close()

    text, acc = _stream_openpyxl_workbook(
        str(xlsx_path),
        max_sheets=1,
        max_rows=200,
        max_chars=4096,
        skip_empty_rows=True,
        separator=" ",
        max_scanned_rows=200,
    )
    assert text == ""
    assert acc.truncated is True
    assert acc.truncation_reason == "MAX_ROWS_EXCEEDED"

    # Snippet helper and Jev classification both stop early within SLA
    warmup_fast_snippet_parsers(background=False)
    assert _extract_xlsx_snippet(str(xlsx_path)) == ""

    engine = JevClassifierEngine()
    engine.clear_cache()
    clear_shared_snippet_cache()

    t0 = time.perf_counter()
    res = engine.classify(str(xlsx_path))
    elapsed_ms = (time.perf_counter() - t0) * 1000.0

    assert isinstance(res, JevClassificationResult)
    assert elapsed_ms < (1500.0 if _is_ci_or_tracing() else 250.0)


def test_docx_early_stop_across_headers_paragraphs_tables_footers():
    """_extract_docx_text stops early once accumulated text reaches max_chars."""
    doc = docx.Document()
    doc.sections[0].header.paragraphs[0].text = "HEADER_MARKER_ALPHA"
    for i in range(100):
        doc.add_paragraph(f"Paragraph {i:03d}: " + ("A" * 40))
    tbl = doc.add_table(rows=5, cols=2)
    tbl.cell(0, 0).text = "TABLE_MARKER_BETA"
    doc.sections[0].footer.paragraphs[0].text = "FOOTER_MARKER_GAMMA"

    buf = io.BytesIO()
    doc.save(buf)
    raw_bytes = buf.getvalue()

    bounded = _extract_docx_text(io.BytesIO(raw_bytes), max_chars=300)
    assert len(bounded) <= 300
    assert "HEADER_MARKER_ALPHA" in bounded
    assert "Paragraph 000" in bounded
    assert "TABLE_MARKER_BETA" not in bounded
    assert "FOOTER_MARKER_GAMMA" not in bounded

    full = _extract_docx_text(io.BytesIO(raw_bytes), max_chars=None)
    assert "HEADER_MARKER_ALPHA" in full
    assert "TABLE_MARKER_BETA" in full
    assert "FOOTER_MARKER_GAMMA" in full


def test_parser_warmup_and_golden_dataset_under_150ms():
    """After parser warmup, cold uncached golden office documents classify within 150 ms SLA."""
    thread = warmup_fast_snippet_parsers(background=True)
    if thread is not None:
        thread.join(timeout=10.0)
    # Second call is a fast idempotent no-op
    assert warmup_fast_snippet_parsers(background=True) is None

    golden_dir = Path("sandbox/dataset_golden")
    engine = JevClassifierEngine()
    threshold_ms = 1500.0 if _is_ci_or_tracing() else 150.0

    for name in ("sample.docx", "sample.xlsx", "sample.pdf"):
        sample_path = golden_dir / name
        if not sample_path.is_file():
            continue
        engine.clear_cache()
        clear_shared_snippet_cache()
        t0 = time.perf_counter()
        res = engine.classify(str(sample_path))
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        assert isinstance(res, JevClassificationResult)
        assert elapsed_ms < threshold_ms, (
            f"Cold uncached {name} took {elapsed_ms:.2f}ms (limit {threshold_ms}ms)"
        )


def test_cooperative_sla_budget_exceeded_falls_back_to_filename(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """When sla_budget_ms expires before or during extraction, classify() falls back and marks budget_exceeded."""
    generic_pdf = tmp_path / "scan_budget_test.pdf"
    generic_pdf.write_bytes(b"%PDF-1.4\n%%EOF\n")

    engine = JevClassifierEngine()
    engine.clear_cache()
    clear_shared_snippet_cache()

    # 1. Zero budget aborts before touching snippet extractor
    with patch(
        "app.core.jev_classifier.extract_fast_snippet",
        side_effect=AssertionError("Should abort before snippet extraction"),
    ):
        res_zero = engine.classify(str(generic_pdf), sla_budget_ms=0.0)

    assert isinstance(res_zero, JevClassificationResult)
    assert res_zero.metadata.get("budget_exceeded") is True
    assert res_zero.is_classified is False
    # Budget-exceeded fallback must not poison the cache
    assert len(engine.memory_cache) == 0

    # 2. Synthetic slow extractor exceeding budget records budget_exceeded=True
    def _slow_pdf_extractor(_path: str) -> str:
        time.sleep(0.03)
        return ""

    monkeypatch.setitem(_SNIPPET_EXTRACTORS, ".pdf", _slow_pdf_extractor)
    res_slow = engine.classify(str(generic_pdf), sla_budget_ms=5.0)
    assert isinstance(res_slow, JevClassificationResult)
    assert res_slow.metadata.get("budget_exceeded") is True
    assert len(engine.memory_cache) == 0


def test_phase0_to_phase15_canonical_cache_hit_zero_duplicate_reads(
    session_db: Database, tmp_path: Path
):
    """Phase 0 release primes canonical eval_abs_path cache so Phase 1.5 hits with zero disk reads."""
    base_dir = tmp_path / "watched"
    base_dir.mkdir()
    doc_path = base_dir / "neutral_statement_doc.docx"
    doc = docx.Document()
    doc.add_paragraph("Quarterly Invoice Billing Ledger and Payroll Summary.")
    doc.save(str(doc_path))

    jev_engine = JevClassifierEngine()
    jev_engine.clear_cache()
    clear_shared_snippet_cache()
    sens_eval = SensitivityEvaluator()
    sens_eval.clear_cache()

    settings = Settings()
    settings.AUTO_QUARANTINE_RATINGS = []

    service = QuarantineInterceptorService(
        db=session_db,
        policies=[],
        jev_classifier=jev_engine,
        sensitivity_evaluator=sens_eval,
        runtime_settings=settings,
    )

    _staged_info, p0_record = service._stage_and_process_phase0(
        source_path=str(doc_path),
        base_dir=str(base_dir),
        original_relative_path="neutral_statement_doc.docx",
    )
    assert p0_record.status == "RELEASED"

    # Phase 1.5 calls jev_engine.classify(abs_path) with text_content=None:
    # must hit the canonical cache with zero disk snippet extractions.
    with (
        patch(
            "app.core.jev_classifier.extract_fast_snippet",
            side_effect=AssertionError(
                "Phase 1.5 must not re-extract snippet from disk"
            ),
        ),
        patch(
            "builtins.open",
            side_effect=AssertionError("Phase 1.5 must not open file on cache hit"),
        ),
    ):
        t0 = time.perf_counter()
        p15_res = jev_engine.classify(str(doc_path))
        p15_ms = (time.perf_counter() - t0) * 1000.0

    assert p15_res.is_classified is True
    assert p15_res.category == "Financial Reports"
    assert p15_ms < (100.0 if _is_ci_or_tracing() else 10.0)
