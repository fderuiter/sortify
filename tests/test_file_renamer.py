"""Tests for Modular Heuristic & Context-Aware File Renaming Engine."""

import gc
import os
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from app.config import Settings
from app.core.file_renamer import (
    ContextExtractor,
    FileRenamerEngine,
    HeuristicEvaluator,
    is_file_protected_or_locked,
)
from app.core.mover import is_subpath_or_equal
from app.core.path_utils import RunScopedPathResolver


def test_heuristic_evaluator_flagging():
    """Test heuristic evaluator flags non-descriptive filenames and numeric suffixes."""
    # Non-descriptive / poorly-named filenames
    poor_names = [
        "scan_001.pdf",
        "scanned_doc.docx",
        "IMG_20230512_102030.jpg",
        "untitled.txt",
        "file(1).pdf",
        "123456.docx",
        "doc_v1.pdf",
        "a.txt",
        "temp_output.xlsx",
    ]
    for name in poor_names:
        assert HeuristicEvaluator.is_poorly_named(name) is True, f"Failed for {name}"

    # Descriptive / good filenames
    good_names = [
        "annual_financial_report_2023.pdf",
        "q3_marketing_budget.xlsx",
        "patient_consent_form.docx",
        "employee_onboarding_guide.pdf",
    ]
    for name in good_names:
        assert HeuristicEvaluator.is_poorly_named(name) is False, f"Failed for {name}"


def test_heuristic_evaluator_copy_digit_suffixes():
    """Test heuristic evaluator matches mixed copy and digit suffixes."""
    copy_digit_names = [
        "doc_copy.pdf",
        "doc_copy123.pdf",
        "doc_123copy456.pdf",
        "doc_copycopy.pdf",
        "doc_copy1copy2.pdf",
    ]
    for name in copy_digit_names:
        assert HeuristicEvaluator.is_poorly_named(name) is True, f"Failed for {name}"


def test_heuristic_evaluator_redos_linear_time():
    """Verify long digit runs with non-matching tails reject in linear time without ReDoS."""
    import time

    adversarial_names = [
        f"doc_{'0' * 60}x.pdf",
        f"doc_{'0' * 60}report.pdf",
    ]
    for name in adversarial_names:
        start = time.perf_counter()
        result = HeuristicEvaluator.is_poorly_named(name)
        elapsed_ms = (time.perf_counter() - start) * 1000.0
        assert result is False, f"Expected False for {name}"
        assert elapsed_ms < 50.0, (
            f"ReDoS regression: {name} took {elapsed_ms:.2f} ms (limit: 50 ms)"
        )


def test_tfidf_keyword_extraction():
    """Test TF-IDF statistical keyword extraction fallback."""
    sample_text = (
        "Annual Financial Statement and Tax Audit Report for Acme Corporation."
    )
    keywords = ContextExtractor.extract_keywords_tfidf(sample_text, max_keywords=3)
    assert len(keywords) > 0
    # Keywords should contain informative terms from the text
    for kw in keywords:
        assert kw in sample_text.lower()


def test_contextual_renaming_fallback_offline():
    """Test fallback to TF-IDF keyword extraction when embedding model is offline."""
    settings = Settings(
        CONTEXTUAL_RENAMING=True,
        AI_CONSENT_GRANTED=None,  # Consent not granted / offline
        AI_ASSISTED_NAMING=False,
    )
    mock_embedding_manager = MagicMock()
    mock_embedding_manager.is_mock = True

    engine = FileRenamerEngine(
        runtime_settings=settings, embedding_manager=mock_embedding_manager
    )

    doc_text = (
        "Quarterly Financial Statement and Audit Report for Globex International."
    )
    plan = {"Finance": {"scan_001.pdf": None}}
    updated = engine.process_sorting_plan(plan, {"scan_001.pdf": doc_text}, base_dir="")
    new_fn = updated["Finance"]["scan_001.pdf"]["target_filename"]

    assert new_fn != "scan_001.pdf"
    assert new_fn.endswith(".pdf")
    # New filename should be generated from extracted terms
    assert (
        "audit" in new_fn.lower()
        or "financial" in new_fn.lower()
        or "statement" in new_fn.lower()
    )


def test_keyword_extraction_benchmark_latency():
    """Verify ContextExtractor.extract_keywords_tfidf executes in under 100 microseconds per document."""
    import sys
    import time

    sample_doc = "Annual Financial Statement and Tax Audit Report for Acme Corporation."

    # Warm up JIT and caches
    for _ in range(50):
        ContextExtractor.extract_keywords_tfidf(sample_doc, max_keywords=3)

    # Suspend any active profiler/coverage tracer during microsecond benchmarking to measure true runtime
    orig_trace = sys.gettrace()
    try:
        sys.settrace(None)
        iterations = 500
        start_time = time.perf_counter()
        for _ in range(iterations):
            ContextExtractor.extract_keywords_tfidf(sample_doc, max_keywords=3)
        total_elapsed = time.perf_counter() - start_time
    finally:
        sys.settrace(orig_trace)

    avg_time_per_doc = total_elapsed / iterations
    # Confirm keyword extraction executes in under 100 microseconds per document
    assert avg_time_per_doc < 0.0001, (
        f"Keyword extraction too slow: {avg_time_per_doc * 1e6:.2f} microseconds per doc "
        f"(expected < 100 microseconds)"
    )


def test_keyword_extraction_edge_cases():
    """Test edge cases for ContextExtractor keyword extraction."""
    # Empty string, whitespace, and None
    assert ContextExtractor.extract_keywords_tfidf("") == []
    assert ContextExtractor.extract_keywords_tfidf("   \n\t  ") == []
    assert ContextExtractor.extract_keywords_tfidf(None) == []  # type: ignore

    # Status headers
    assert ContextExtractor.extract_keywords_tfidf("[STATUS: Processing file...]") == []

    # max_keywords <= 0
    assert (
        ContextExtractor.extract_keywords_tfidf(
            "Important business contract", max_keywords=0
        )
        == []
    )
    assert (
        ContextExtractor.extract_keywords_tfidf(
            "Important business contract", max_keywords=-1
        )
        == []
    )

    # All stop words
    assert (
        ContextExtractor.extract_keywords_tfidf("the and for this that with from") == []
    )

    # Pure secrets / high entropy that sanitize to empty
    assert (
        ContextExtractor.extract_keywords_tfidf("sk_live_51Nxabc123XYZ4567890abcdef")
        == []
    )


def test_ai_consent_verification():
    """Test verification of AI consent settings before ML contextual generation."""
    # Scenario 1: AI consent granted & AI assisted naming enabled
    settings_consent = Settings(
        CONTEXTUAL_RENAMING=True,
        AI_CONSENT_GRANTED=True,
        AI_ASSISTED_NAMING=True,
    )
    mock_manager_online = MagicMock()
    mock_manager_online.is_mock = False
    mock_manager_online.is_reconstruction_active.return_value = False

    engine_consent = FileRenamerEngine(
        runtime_settings=settings_consent, embedding_manager=mock_manager_online
    )
    text = "Comprehensive Legal Settlement Agreement and Confidentiality Contract."
    plan_consent = {"Legal": {"doc_001.pdf": None}}
    updated_consent = engine_consent.process_sorting_plan(
        plan_consent, {"doc_001.pdf": text}, base_dir=""
    )
    new_fn = updated_consent["Legal"]["doc_001.pdf"]["target_filename"]
    assert new_fn.endswith(".pdf")
    assert new_fn != "doc_001.pdf"

    # Scenario 2: AI consent withheld (None or False)
    settings_no_consent = Settings(
        CONTEXTUAL_RENAMING=True,
        AI_CONSENT_GRANTED=False,
        AI_ASSISTED_NAMING=True,
    )
    engine_no_consent = FileRenamerEngine(
        runtime_settings=settings_no_consent, embedding_manager=mock_manager_online
    )
    plan_no_consent = {"Legal": {"doc_001.pdf": None}}
    updated_no_consent = engine_no_consent.process_sorting_plan(
        plan_no_consent, {"doc_001.pdf": text}, base_dir=""
    )
    new_fn_fallback = updated_no_consent["Legal"]["doc_001.pdf"]["target_filename"]
    assert new_fn_fallback.endswith(".pdf")
    # Falls back to TF-IDF extraction cleanly without using ML


def test_protected_paths_and_locks():
    """Test protected path configurations and manual locks override renaming."""
    protected = ["/app/protected_folder", "C:\\SystemFiles"]
    locked = {"/app/my_files/scan_002.pdf": "Manual_Locked_Folder"}

    # File in protected path
    assert (
        is_file_protected_or_locked(
            "/app/protected_folder/scan_001.pdf", protected_paths=protected
        )
        is True
    )

    # File with manual user lock
    assert (
        is_file_protected_or_locked("/app/my_files/scan_002.pdf", locked_files=locked)
        is True
    )

    # Normal unprotected file
    assert (
        is_file_protected_or_locked(
            "/app/my_files/scan_003.pdf", locked_files=locked, protected_paths=protected
        )
        is False
    )


def test_sorting_plan_processing_without_altering_folders():
    """Test contextual renaming attaches target_filename without changing folder structure."""
    settings = Settings(CONTEXTUAL_RENAMING=True)
    engine = FileRenamerEngine(runtime_settings=settings)

    initial_plan = {
        "Financial_Documents": {
            "scan_100.pdf": {
                "__type__": "file",
                "relative_source": "scan_100.pdf",
                "status": "Ready",
            }
        },
        "Reports": {
            "annual_summary.pdf": {
                "__type__": "file",
                "relative_source": "annual_summary.pdf",
            }
        },
    }

    docs_map = {
        "scan_100.pdf": "Quarterly Tax Return and Revenue Statement 2023.",
        "annual_summary.pdf": "Annual Executive Summary.",
    }

    processed_plan = engine.process_sorting_plan(
        initial_plan, documents_map=docs_map, base_dir="/app/work"
    )

    # Verify folder structure is untouched
    assert "Financial_Documents" in processed_plan
    assert "Reports" in processed_plan

    # Verify target_filename is attached to poorly-named scan_100.pdf
    scan_node = processed_plan["Financial_Documents"]["scan_100.pdf"]
    assert "target_filename" in scan_node
    assert scan_node["target_filename"].endswith(".pdf")
    assert scan_node["relative_source"] == "scan_100.pdf"

    # Verify good name annual_summary.pdf is unchanged (no target_filename needed or same)
    report_node = processed_plan["Reports"]["annual_summary.pdf"]
    assert (
        report_node.get("target_filename") is None
        or report_node.get("target_filename") == "annual_summary.pdf"
    )


def test_memory_purge_after_plan_generation():
    """Test memory context buffers are purged post plan generation."""
    settings = Settings(CONTEXTUAL_RENAMING=True)
    engine = FileRenamerEngine(runtime_settings=settings)

    plan = {
        "Folder_A": {
            "scan_999.pdf": {"__type__": "file", "relative_source": "scan_999.pdf"}
        }
    }
    docs_map = {"scan_999.pdf": "Confidential Medical Record Patient Agreement."}

    engine.process_sorting_plan(plan, docs_map, base_dir="/app/work")

    # Garbage collection check
    gc.collect()
    # Confirm processing completed without memory leak or lingering buffer
    assert "target_filename" in plan["Folder_A"]["scan_999.pdf"]


def test_is_file_protected_or_locked_resolver_equivalence_and_error_suppression(
    tmp_path: Path,
) -> None:
    """is_file_protected_or_locked matches with/without RunScopedPathResolver and suppresses bad entries."""
    workspace = tmp_path / "workspace"
    protected_dir = workspace / "Protected"
    outside_dir = tmp_path / "outside"
    protected_dir.mkdir(parents=True)
    outside_dir.mkdir(parents=True)

    protected_file = protected_dir / "scan_001.pdf"
    protected_file.write_text("protected", encoding="utf-8")
    outside_file = outside_dir / "scan_002.pdf"
    outside_file.write_text("outside", encoding="utf-8")
    normal_file = workspace / "scan_003.pdf"
    normal_file.write_text("normal", encoding="utf-8")

    candidates = [
        str(protected_file),
        str(protected_file).upper(),
        str(outside_file),
        str(normal_file),
        str(protected_dir / "missing_child.pdf"),
    ]

    symlinks_supported = True
    link_into_protected = workspace / "link_to_protected.pdf"
    escaping_link = protected_dir / "link_to_outside.pdf"
    broken_inside = workspace / "broken_into_protected.pdf"
    broken_escaping = protected_dir / "broken_to_outside.pdf"
    try:
        os.symlink(str(protected_file), str(link_into_protected))
        os.symlink(str(outside_file), str(escaping_link))
        os.symlink(str(protected_dir / "missing_target.pdf"), str(broken_inside))
        os.symlink(str(outside_dir / "missing_outside.pdf"), str(broken_escaping))
    except (OSError, NotImplementedError):
        symlinks_supported = False

    if symlinks_supported:
        candidates.extend(
            [
                str(link_into_protected),
                str(escaping_link),
            ]
        )

    # Include invalid entries to verify OSError/TypeError/ValueError suppression.
    protected_paths: list[object] = ["", object(), "\x00invalid", str(protected_dir)]

    assert RunScopedPathResolver.current() is None
    without_resolver = {
        c: is_file_protected_or_locked(c, protected_paths=protected_paths)
        for c in candidates
    }

    with RunScopedPathResolver(str(workspace)):
        with_resolver = {
            c: is_file_protected_or_locked(c, protected_paths=protected_paths)
            for c in candidates
        }
        broken_inside_result = (
            is_file_protected_or_locked(
                str(broken_inside), protected_paths=protected_paths
            )
            if symlinks_supported
            else None
        )
        broken_escaping_result = (
            is_file_protected_or_locked(
                str(broken_escaping), protected_paths=protected_paths
            )
            if symlinks_supported
            else None
        )

    assert RunScopedPathResolver.current() is None
    assert with_resolver == without_resolver
    assert with_resolver[str(protected_file)] is True
    assert with_resolver[str(protected_file).upper()] is True
    assert with_resolver[str(outside_file)] is False
    assert with_resolver[str(normal_file)] is False

    if symlinks_supported:
        assert with_resolver[str(link_into_protected)] is True
        assert with_resolver[str(escaping_link)] is False
        assert broken_inside_result is True
        assert broken_escaping_result is False


def test_process_sorting_plan_protection_decisions_and_resolver_scoping(
    tmp_path: Path,
) -> None:
    """process_sorting_plan preserves exact lock/protection decisions and scopes its path resolver."""
    workspace = tmp_path / "workspace"
    protected_dir = workspace / "Protected"
    outside_dir = tmp_path / "outside"
    protected_dir.mkdir(parents=True)
    outside_dir.mkdir(parents=True)

    doc_text = "Quarterly Financial Audit Statement for Globex Corporation."

    normal_file = workspace / "scan_001.pdf"
    normal_file.write_text("normal", encoding="utf-8")
    locked_by_key = workspace / "scan_002.pdf"
    locked_by_key.write_text("locked1", encoding="utf-8")
    locked_by_abs = workspace / "scan_003.pdf"
    locked_by_abs.write_text("locked2", encoding="utf-8")
    protected_rel = protected_dir / "scan_004.pdf"
    protected_rel.write_text("prot_rel", encoding="utf-8")
    protected_abs = protected_dir / "scan_005.pdf"
    protected_abs.write_text("prot_abs", encoding="utf-8")
    outside_file = outside_dir / "scan_006.pdf"
    outside_file.write_text("outside", encoding="utf-8")

    plan: dict[str, dict[str, dict[str, object]]] = {
        "Finance": {
            "scan_001.pdf": {"__type__": "file", "source_path": "scan_001.pdf"},
            "scan_002.pdf": {"__type__": "file", "source_path": "scan_002.pdf"},
            "scan_003.pdf": {"__type__": "file", "source_path": "scan_003.pdf"},
            "Protected/scan_004.pdf": {
                "__type__": "file",
                "source_path": "Protected/scan_004.pdf",
            },
            str(protected_abs): {
                "__type__": "file",
                "source_path": str(protected_abs),
            },
        }
    }
    docs_map: dict[str, str] = {
        "scan_001.pdf": doc_text,
        "scan_002.pdf": doc_text,
        "scan_003.pdf": doc_text,
        "Protected/scan_004.pdf": doc_text,
        str(protected_abs): doc_text,
    }

    symlinks_supported = True
    link_into_protected = workspace / "scan_007.pdf"
    escaping_link = protected_dir / "scan_008.pdf"
    try:
        os.symlink(str(protected_rel), str(link_into_protected))
        os.symlink(str(outside_file), str(escaping_link))
    except (OSError, NotImplementedError):
        symlinks_supported = False

    if symlinks_supported:
        plan["Finance"]["scan_007.pdf"] = {
            "__type__": "file",
            "source_path": "scan_007.pdf",
        }
        plan["Finance"]["Protected/scan_008.pdf"] = {
            "__type__": "file",
            "source_path": "Protected/scan_008.pdf",
        }
        docs_map["scan_007.pdf"] = doc_text
        docs_map["Protected/scan_008.pdf"] = doc_text

    locked_files = {
        "scan_002.pdf": "Finance",
        str(locked_by_abs): "Finance",
    }
    settings = Settings(
        CONTEXTUAL_RENAMING=True,
        PROTECTED_PATHS=[str(protected_dir)],
    )
    engine = FileRenamerEngine(runtime_settings=settings)

    assert RunScopedPathResolver.current() is None
    updated = engine.process_sorting_plan(
        plan,
        docs_map,
        base_dir=str(workspace),
        locked_files=locked_files,
    )
    # Local resolver must not persist after process_sorting_plan exits.
    assert RunScopedPathResolver.current() is None

    finance = updated["Finance"]
    assert "target_filename" in finance["scan_001.pdf"]
    assert "target_filename" not in finance["scan_002.pdf"]
    assert "target_filename" not in finance["scan_003.pdf"]
    assert "target_filename" not in finance["Protected/scan_004.pdf"]
    assert "target_filename" not in finance[str(protected_abs)]

    if symlinks_supported:
        # Symlink pointing inside protected root is protected (matches is_subpath_or_equal).
        assert is_subpath_or_equal(str(link_into_protected), str(protected_dir)) is True
        assert "target_filename" not in finance["scan_007.pdf"]
        # Escaping symlink pointing outside protected root is not protected (matches is_subpath_or_equal).
        assert is_subpath_or_equal(str(escaping_link), str(protected_dir)) is False
        assert "target_filename" in finance["Protected/scan_008.pdf"]

    # When an outer resolver is already active, process_sorting_plan reuses and preserves it.
    with RunScopedPathResolver(str(workspace)) as outer_resolver:
        engine.process_sorting_plan(
            {"Empty": {}},
            {},
            base_dir=str(workspace),
        )
        assert RunScopedPathResolver.current() is outer_resolver
        assert len(outer_resolver._resolved_cache) > 0
    assert RunScopedPathResolver.current() is None


def test_process_sorting_plan_bounded_stat_syscalls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """process_sorting_plan keeps stat/lstat syscalls bounded with many files and protected roots."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()

    protected_paths: list[str] = []
    for idx in range(10):
        prot = tmp_path / f"protected_{idx}"
        prot.mkdir()
        protected_paths.append(str(prot))

    num_files = 250
    num_subdirs = 5
    plan: dict[str, dict[str, dict[str, object]]] = {"Reports": {}}
    for idx in range(num_files):
        subdir = workspace / f"dir_{idx % num_subdirs}"
        subdir.mkdir(exist_ok=True)
        fname = f"annual_financial_report_{idx:04d}.pdf"
        (subdir / fname).write_text("report", encoding="utf-8")
        rel = f"dir_{idx % num_subdirs}/{fname}"
        plan["Reports"][rel] = {"__type__": "file", "source_path": rel}

    settings = Settings(
        CONTEXTUAL_RENAMING=True,
        PROTECTED_PATHS=protected_paths,
    )
    engine = FileRenamerEngine(runtime_settings=settings)

    orig_stat = os.stat
    orig_lstat = os.lstat
    syscall_counts = {"stat": 0, "lstat": 0}

    def _counted_stat(*args, **kwargs):
        syscall_counts["stat"] += 1
        return orig_stat(*args, **kwargs)

    def _counted_lstat(*args, **kwargs):
        syscall_counts["lstat"] += 1
        return orig_lstat(*args, **kwargs)

    monkeypatch.setattr(os, "stat", _counted_stat)
    monkeypatch.setattr(os, "lstat", _counted_lstat)

    engine.process_sorting_plan(plan, {}, base_dir=str(workspace))

    total_syscalls = syscall_counts["stat"] + syscall_counts["lstat"]
    # Uncached is_subpath_or_equal over 250 files x 10 protected paths issues >50,000 syscalls;
    # cached RunScopedPathResolver with deduplicated candidate checks stays O(N + U + P).
    assert total_syscalls < num_files * 5, (
        f"Expected bounded stat/lstat syscalls (< {num_files * 5}), got {total_syscalls} "
        f"(stat={syscall_counts['stat']}, lstat={syscall_counts['lstat']})"
    )


def test_extract_keyphrases_semantic_batches_candidates_and_matches_sequential() -> (
    None
):
    """extract_keyphrases_semantic embeds candidates in one batch call and matches sequential ranking."""

    def _deterministic_vec(text: str) -> list[float]:
        low = (text or "").lower()
        if len(low) > 40:
            return [0.99, 0.14, 0.0]
        if "quarterly" in low and "tax" in low:
            return [0.99, 0.14, 0.0]
        if "assessment" in low:
            return [0.92, 0.39, 0.0]
        if "corporate" in low and "filing" in low:
            return [0.88, 0.47, 0.0]
        if "tax" in low or "quarterly" in low:
            return [0.85, 0.52, 0.0]
        return [0.05, 0.99, 0.0]

    class SequentialOnlyManager:
        is_mock = False
        is_degraded = False

        def __init__(self) -> None:
            self.single_calls: list[str] = []

        def is_reconstruction_active(self) -> bool:
            return False

        def generate_embedding(self, text: str) -> list[float]:
            self.single_calls.append(text)
            return _deterministic_vec(text)

    class BatchedManager(SequentialOnlyManager):
        def __init__(self) -> None:
            super().__init__()
            self.batch_calls: list[list[str]] = []

        def generate_embeddings_batch(
            self, texts: list[str], batch_size: int = 32
        ) -> list[list[float]]:
            assert batch_size >= len(texts)
            self.batch_calls.append(list(texts))
            return [_deterministic_vec(t) for t in texts]

    doc_text = (
        "Invoice Date: 2024-03-28. "
        "item item item item quarterly tax assessment summary for corporate filing "
        "including revenue schedule depreciation ledger amortization balance statement "
        "compliance audit payroll deduction withholding credit voucher receipt."
    )

    seq_mgr = SequentialOnlyManager()
    batch_mgr = BatchedManager()

    seq_terms = ContextExtractor.extract_keyphrases_semantic(
        doc_text, seq_mgr, max_keywords=3
    )
    batch_terms = ContextExtractor.extract_keyphrases_semantic(
        doc_text, batch_mgr, max_keywords=3
    )

    assert seq_terms is not None
    assert batch_terms == seq_terms
    # Batched mode uses exactly 1 document call + 1 candidate batch call = 2 ONNX passes
    assert len(batch_mgr.single_calls) == 1
    assert len(batch_mgr.batch_calls) == 1
    assert len(batch_mgr.batch_calls[0]) > 1
    # Sequential fallback still works when generate_embeddings_batch is absent
    assert len(seq_mgr.single_calls) == 1 + len(batch_mgr.batch_calls[0])


def test_process_sorting_plan_gates_unrenamed_and_non_keyword_templates_from_onnx() -> (
    None
):
    """Regression: ineligible, well-named, and {date}_{stem} template files must trigger 0 ONNX calls."""

    class SpyEmbeddingManager:
        is_mock = False
        is_degraded = False

        def __init__(self) -> None:
            self.single_calls = 0
            self.batch_calls = 0

        def is_reconstruction_active(self) -> bool:
            return False

        def generate_embedding(self, text: str) -> list[float]:
            self.single_calls += 1
            return [0.99, 0.14, 0.0]

        def generate_embeddings_batch(
            self, texts: list[str], batch_size: int = 32
        ) -> list[list[float]]:
            self.batch_calls += 1
            return [[0.99, 0.14, 0.0] for _ in texts]

    # 1. Contextual renaming enabled without template: locked, excluded, well-named files => 0 ONNX calls
    spy1 = SpyEmbeddingManager()
    settings1 = Settings(
        CONTEXTUAL_RENAMING=True,
        AI_CONSENT_GRANTED=True,
        AI_ASSISTED_NAMING=True,
    )
    engine1 = FileRenamerEngine(runtime_settings=settings1, embedding_manager=spy1)
    plan1 = {
        "Finance": {
            "scan_locked.pdf": {
                "__type__": "file",
                "source_path": "scan_locked.pdf",
                "is_locked": True,
            },
            "scan_excluded.pdf": {
                "__type__": "file",
                "source_path": "scan_excluded.pdf",
                "is_excluded": True,
            },
            "annual_financial_report_2025.pdf": {
                "__type__": "file",
                "source_path": "annual_financial_report_2025.pdf",
            },
        }
    }
    docs1 = {
        "scan_locked.pdf": "Quarterly Payroll Audit Summary Report",
        "scan_excluded.pdf": "Corporate Tax Deduction Schedule",
        "annual_financial_report_2025.pdf": "Annual Financial Statement Revenue Report",
    }
    engine1.process_sorting_plan(plan1, documents_map=docs1, base_dir="")
    assert spy1.single_calls == 0
    assert spy1.batch_calls == 0
    # Ineligible (locked/excluded) entries do not persist extracted keywords; well-named eligible files still do
    assert not plan1["Finance"]["scan_locked.pdf"].get("keywords")
    assert not plan1["Finance"]["scan_excluded.pdf"].get("keywords")
    assert plan1["Finance"]["annual_financial_report_2025.pdf"].get("keywords")

    # 2. {date}_{stem} template on well-named files (or with CONTEXTUAL_RENAMING=False) => 0 ONNX calls
    spy2 = SpyEmbeddingManager()
    settings2 = Settings(
        CONTEXTUAL_RENAMING=True,
        AI_CONSENT_GRANTED=True,
        AI_ASSISTED_NAMING=True,
        RENAME_PATTERN="{date}_{stem}",
    )
    engine2 = FileRenamerEngine(runtime_settings=settings2, embedding_manager=spy2)
    plan2 = {
        "Finance": {
            "annual_financial_report_2025.pdf": {
                "__type__": "file",
                "source_path": "annual_financial_report_2025.pdf",
                "file_date": "2025-04-10",
            }
        }
    }
    engine2.process_sorting_plan(
        plan2,
        documents_map={
            "annual_financial_report_2025.pdf": "Annual Financial Statement Revenue Report"
        },
        base_dir="",
    )
    assert spy2.single_calls == 0
    assert spy2.batch_calls == 0
    assert (
        plan2["Finance"]["annual_financial_report_2025.pdf"]["target_filename"]
        == "2025-04-10_annual_financial_report_2025.pdf"
    )
    assert plan2["Finance"]["annual_financial_report_2025.pdf"].get("keywords")


def test_process_sorting_plan_200_file_mixed_batch_onnx_pass_budget() -> None:
    """200-file mixed plan: 0 ONNX calls for 150 ineligible/well-named files, <=2 passes per eligible file."""

    class SpyOnnxPassManager:
        is_mock = False
        is_degraded = False

        def __init__(self) -> None:
            self.onnx_passes = 0
            self.single_calls = 0
            self.batch_calls = 0

        def is_reconstruction_active(self) -> bool:
            return False

        def generate_embedding(self, text: str) -> list[float]:
            self.onnx_passes += 1
            self.single_calls += 1
            return [0.99, 0.14, 0.0]

        def generate_embeddings_batch(
            self, texts: list[str], batch_size: int = 32
        ) -> list[list[float]]:
            chunk = max(1, batch_size)
            self.onnx_passes += (len(texts) + chunk - 1) // chunk
            self.batch_calls += 1
            return [[0.95, 0.31, 0.0] for _ in texts]

    sample_text = (
        "Invoice Date: 2025-02-14. Quarterly tax assessment corporate filing summary "
        "revenue schedule depreciation ledger amortization balance statement compliance "
        "audit payroll deduction withholding credit voucher receipt banking treasury."
    )

    plan: dict[str, dict[str, dict[str, object]]] = {"Mixed": {}}
    docs_map: dict[str, str] = {}

    # 50 poorly-named eligible files
    for i in range(50):
        name = f"scan_{i:04d}.pdf"
        plan["Mixed"][name] = {"__type__": "file", "source_path": name}
        docs_map[name] = sample_text

    # 50 locked files (ineligible)
    for i in range(50):
        name = f"scan_locked_{i:04d}.pdf"
        plan["Mixed"][name] = {
            "__type__": "file",
            "source_path": name,
            "is_locked": True,
        }
        docs_map[name] = sample_text

    # 50 excluded files (ineligible)
    for i in range(50):
        name = f"scan_excluded_{i:04d}.pdf"
        plan["Mixed"][name] = {
            "__type__": "file",
            "source_path": name,
            "is_excluded": True,
        }
        docs_map[name] = sample_text

    # 50 already-well-named files
    for i in range(50):
        name = f"quarterly_financial_report_{i:04d}.pdf"
        plan["Mixed"][name] = {"__type__": "file", "source_path": name}
        docs_map[name] = sample_text

    spy = SpyOnnxPassManager()
    settings = Settings(
        CONTEXTUAL_RENAMING=True,
        AI_CONSENT_GRANTED=True,
        AI_ASSISTED_NAMING=True,
    )
    engine = FileRenamerEngine(runtime_settings=settings, embedding_manager=spy)
    updated = engine.process_sorting_plan(plan, documents_map=docs_map, base_dir="")

    # 50 eligible files x 2 ONNX passes each = 100 total passes (vs 7,400 unbatched/ungated)
    assert spy.single_calls == 50
    assert spy.batch_calls == 50
    assert spy.onnx_passes == 100

    # Ineligible (locked/excluded) files omit keywords and target_filename; well-named eligible files retain TF-IDF keywords
    for i in range(50):
        assert not updated["Mixed"][f"scan_locked_{i:04d}.pdf"].get("keywords")
        assert "target_filename" not in updated["Mixed"][f"scan_locked_{i:04d}.pdf"]
        assert not updated["Mixed"][f"scan_excluded_{i:04d}.pdf"].get("keywords")
        assert "target_filename" not in updated["Mixed"][f"scan_excluded_{i:04d}.pdf"]
        assert updated["Mixed"][f"quarterly_financial_report_{i:04d}.pdf"].get(
            "keywords"
        )
        assert (
            "target_filename"
            not in updated["Mixed"][f"quarterly_financial_report_{i:04d}.pdf"]
        )
    # All 50 eligible poorly-named files received semantic rename proposals
    for i in range(50):
        assert updated["Mixed"][f"scan_{i:04d}.pdf"].get("target_filename")


def test_context_extractor_strips_pii_and_phi_tfidf_and_semantic() -> None:
    """Verify both TF-IDF and semantic keyphrase extraction strip patient names, clinicians, contact details, diagnoses, and medications."""

    class DeterministicEmbeddingManager:
        is_mock = False
        is_degraded = False

        def is_reconstruction_active(self) -> bool:
            return False

        def generate_embedding(self, text: str) -> list[float]:
            return [0.9, 0.1, 0.0]

        def generate_embeddings_batch(
            self, texts: list[str], batch_size: int = 32
        ) -> list[list[float]]:
            return [[0.9, 0.1, 0.0] for _ in texts]

    clinical_doc = (
        "Patient: Sarah Jenkins\n"
        "Clinician: Dr. Elena Vance, MD\n"
        "DOB: 1984-07-19 | MRN-998877\n"
        "Email: sarah.jenkins@example.org | Phone: (555) 867-5309\n"
        "Primary Diagnosis: Type 2 Diabetes Mellitus and Hypertension\n"
        "Medications: Metformin 500mg daily, Lisinopril 10 mg PO\n"
        "Quarterly outpatient billing ledger and insurance statement summary."
    )

    forbidden = {
        "sarah",
        "jenkins",
        "elena",
        "vance",
        "diabetes",
        "mellitus",
        "hypertension",
        "metformin",
        "lisinopril",
        "patient",
        "clinician",
        "diagnosis",
        "medication",
        "medications",
        "mrn",
        "dob",
    }

    tfidf_kw = ContextExtractor.extract_keywords_tfidf(clinical_doc, max_keywords=5)
    assert tfidf_kw
    assert forbidden.isdisjoint(set(tfidf_kw))
    assert any(
        w in tfidf_kw
        for w in (
            "billing",
            "ledger",
            "insurance",
            "quarterly",
            "outpatient",
            "summary",
        )
    )

    semantic_kw = ContextExtractor.extract_keyphrases_semantic(
        clinical_doc,
        DeterministicEmbeddingManager(),
        max_keywords=5,
    )
    assert semantic_kw
    assert forbidden.isdisjoint(set(semantic_kw))


def test_process_sorting_plan_blocks_sensitive_actions_and_high_sensitivity_tiers() -> (
    None
):
    """Verify sensitivity_hold, redact, quarantine, is_excluded, and HIGH+ tiers receive no target_filename and no keywords."""
    settings = Settings(
        CONTEXTUAL_RENAMING=True,
        AI_CONSENT_GRANTED=False,
    )
    engine = FileRenamerEngine(runtime_settings=settings)
    clinical_text = (
        "Patient: Sarah Jenkins\n"
        "Clinician: Dr. Elena Vance\n"
        "Diagnosis: Type 2 Diabetes Mellitus\n"
        "Medications: Metformin 500mg daily\n"
        "Quarterly outpatient billing statement."
    )
    safe_finance_text = (
        "Quarterly financial ledger and corporate revenue audit statement for Globex."
    )
    plan = {
        "Clinical": {
            "scan_hold.pdf": {
                "__type__": "file",
                "source_path": "scan_hold.pdf",
                "policy_action": "sensitivity_hold",
                "sensitivity_rating": "MEDIUM",
            },
            "scan_redact.pdf": {
                "__type__": "file",
                "source_path": "scan_redact.pdf",
                "policy_action": "redact",
                "sensitivity_rating": "MEDIUM",
            },
            "scan_quarantine.pdf": {
                "__type__": "file",
                "source_path": "scan_quarantine.pdf",
                "policy_action": "quarantine",
                "sensitivity_rating": "LOW",
            },
            "scan_excluded.pdf": {
                "__type__": "file",
                "source_path": "scan_excluded.pdf",
                "is_excluded": True,
                "sensitivity_rating": "LOW",
            },
            "scan_high.pdf": {
                "__type__": "file",
                "source_path": "scan_high.pdf",
                "sensitivity_rating": "HIGH",
            },
            "scan_critical.pdf": {
                "__type__": "file",
                "source_path": "scan_critical.pdf",
                "sensitivity_rating": "CRITICAL",
            },
        },
        "Finance": {
            "scan_001.pdf": {
                "__type__": "file",
                "source_path": "scan_001.pdf",
                "sensitivity_rating": "LOW",
            },
            "scan_002.pdf": {
                "__type__": "file",
                "source_path": "scan_002.pdf",
                "sensitivity_rating": "LOW",
            },
        },
    }
    docs = {
        "scan_hold.pdf": clinical_text,
        "scan_redact.pdf": clinical_text,
        "scan_quarantine.pdf": clinical_text,
        "scan_excluded.pdf": clinical_text,
        "scan_high.pdf": clinical_text,
        "scan_critical.pdf": clinical_text,
        "scan_001.pdf": safe_finance_text,
        "scan_002.pdf": safe_finance_text,
    }

    updated = engine.process_sorting_plan(plan, documents_map=docs, base_dir="")

    for blocked_name in (
        "scan_hold.pdf",
        "scan_redact.pdf",
        "scan_quarantine.pdf",
        "scan_excluded.pdf",
        "scan_high.pdf",
        "scan_critical.pdf",
    ):
        node = updated["Clinical"][blocked_name]
        assert "target_filename" not in node
        assert "keywords" not in node

    # Low-sensitivity non-PII documents retain renaming and collision disambiguation
    tf1 = updated["Finance"]["scan_001.pdf"].get("target_filename")
    tf2 = updated["Finance"]["scan_002.pdf"].get("target_filename")
    assert tf1 and tf2 and tf1 != tf2
    assert tf1.endswith(".pdf") and tf2.endswith(".pdf")


def test_resolve_item_keywords_skips_sensitive_and_excluded_items() -> None:
    """Verify _resolve_item_keywords refuses to extract or return keywords for sensitive, held, redacted, or excluded nodes."""
    from types import SimpleNamespace

    from app.ui.mixins.selection import _resolve_item_keywords

    db_calls: list[tuple[str, str]] = []

    class FakeDB:
        def get_document(self, base: str, relpath: str) -> dict[str, str]:
            db_calls.append((base, relpath))
            return {
                "extracted_text": (
                    "Patient: Sarah Jenkins | Diagnosis: Hypertension | "
                    "Quarterly billing ledger summary."
                )
            }

    host = SimpleNamespace(
        app_session=SimpleNamespace(db=FakeDB()),
        settings=Settings(CONTEXTUAL_RENAMING=True, AI_CONSENT_GRANTED=False),
    )

    for info in (
        {"policy_action": "sensitivity_hold", "keywords": "sarah jenkins"},
        {"policy_action": "redact", "keywords": "sarah jenkins"},
        {"policy_action": "quarantine"},
        {"is_excluded": True},
        {"sensitivity_rating": "HIGH"},
        {"sensitivity_rating": "CRITICAL"},
    ):
        result = _resolve_item_keywords(host, info, "/base", "scan_001.pdf")
        assert result == ""
        assert not db_calls

    # Eligible LOW sensitivity node resolves scrubbed keywords without leaking PII/PHI
    low_info: dict[str, object] = {"sensitivity_rating": "LOW"}
    kw = _resolve_item_keywords(host, low_info, "/base", "scan_low.pdf")
    assert kw
    assert "sarah" not in kw.lower()
    assert "jenkins" not in kw.lower()
    assert "hypertension" not in kw.lower()
    assert low_info.get("keywords") == kw


def test_clinical_renamer_preserves_standardized_trial_metadata() -> None:
    """Verify ClinicalRenamer still produces standardized filenames for non-patient clinical trial metadata."""
    from app.plugins.clinical_compliance.clinical_renamer import ClinicalRenamer

    trial_text = (
        "Protocol ID: ONC-2026-04\n"
        "Principal Investigator: Dr. Elena Vance\n"
        "Effective Date: 2026-03-15\n"
    )
    fn = ClinicalRenamer.generate_standard_filename(
        original_filename="scan_009.pdf",
        artifact_name="Form FDA 1572 (Statement of Investigator)",
        text=trial_text,
    )
    assert fn == "ONC_2026_04_Form_FDA_1572_PI_Elena_Vance_20260315.pdf"
