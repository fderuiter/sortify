"""Unit tests verifying Phase 0 text extraction and sensitivity scan gating."""

import zipfile
from pathlib import Path
from unittest.mock import patch

from app.config import Settings
from app.core.db import Database
from app.core.jev_classifier import JevClassifierEngine
from app.core.plugin_registry import PluginRegistry
from app.core.policy_engine import PolicyEngine
from app.core.quarantine_interceptor import QuarantineInterceptorService
from app.core.sensitivity_evaluator import (
    SensitivityEvaluator,
    clear_shared_snippet_cache,
)


def _make_service(
    session_db: Database,
    *,
    policies: list[dict] | None = None,
    auto_quarantine_ratings: list[str] | None = None,
) -> tuple[QuarantineInterceptorService, SensitivityEvaluator, JevClassifierEngine]:
    jev_engine = JevClassifierEngine()
    jev_engine.clear_cache()
    clear_shared_snippet_cache()
    sens_eval = SensitivityEvaluator()
    sens_eval.clear_cache()

    settings = Settings()
    settings.AUTO_QUARANTINE_RATINGS = list(auto_quarantine_ratings or [])

    service = QuarantineInterceptorService(
        db=session_db,
        policies=policies if policies is not None else [],
        auto_quarantine_ratings=list(auto_quarantine_ratings or []),
        jev_classifier=jev_engine,
        sensitivity_evaluator=sens_eval,
        runtime_settings=settings,
    )
    return service, sens_eval, jev_engine


def test_phase0_skips_extraction_and_sensitivity_when_all_consumers_inactive(
    session_db: Database, tmp_path: Path
):
    """Phase 0 calls neither extract_file_text nor SensitivityEvaluator.evaluate when inactive."""
    base_dir = tmp_path / "watched"
    base_dir.mkdir()
    doc_path = base_dir / "notes.txt"
    doc_path.write_text(
        "Routine meeting notes with no compliance triggers.", encoding="utf-8"
    )

    service, sens_eval, _ = _make_service(
        session_db, policies=[], auto_quarantine_ratings=[]
    )
    registry = PluginRegistry.get_instance()
    assert registry.has_quarantine_scan_hooks() is False

    with (
        patch(
            "app.core.quarantine_interceptor.extract_file_text",
            side_effect=AssertionError("extract_file_text must not be called"),
        ) as mock_extract,
        patch.object(
            sens_eval,
            "evaluate",
            side_effect=AssertionError(
                "SensitivityEvaluator.evaluate must not be called"
            ),
        ) as mock_sens,
        patch.object(
            registry,
            "trigger_quarantine_scan",
            side_effect=AssertionError("trigger_quarantine_scan must not be called"),
        ) as mock_hook,
    ):
        staged, record = service._stage_and_process_phase0(
            source_path=str(doc_path),
            base_dir=str(base_dir),
            original_relative_path="notes.txt",
            cache_released_document=False,
        )

    assert record.status == "RELEASED"
    assert staged.get("document_cached") is False
    mock_extract.assert_not_called()
    mock_sens.assert_not_called()
    mock_hook.assert_not_called()


def test_phase0_skips_extraction_for_metadata_and_filename_only_policies(
    session_db: Database, tmp_path: Path
):
    """Phase 0 skips extract_file_text when only metadata/filename policies are active."""
    base_dir = tmp_path / "watched_meta"
    base_dir.mkdir()
    doc_path = base_dir / "quarterly_summary.txt"
    doc_path.write_text("General summary text.", encoding="utf-8")

    metadata_policies = [
        {
            "name": "quarantine-large-files",
            "type": "size",
            "expression": "> 50MB",
            "action": "quarantine",
            "enabled": True,
        },
        {
            "name": "route-filename-prefix",
            "type": "filename",
            "expression": "report_*",
            "action": "allow",
            "enabled": True,
        },
    ]
    assert all(not PolicyEngine.rule_inspects_content(p) for p in metadata_policies)

    service, sens_eval, _ = _make_service(
        session_db, policies=metadata_policies, auto_quarantine_ratings=[]
    )

    with (
        patch(
            "app.core.quarantine_interceptor.extract_file_text",
            side_effect=AssertionError("extract_file_text must not be called"),
        ) as mock_extract,
        patch.object(
            sens_eval,
            "evaluate",
            side_effect=AssertionError(
                "SensitivityEvaluator.evaluate must not be called"
            ),
        ) as mock_sens,
    ):
        _staged, record = service._stage_and_process_phase0(
            source_path=str(doc_path),
            base_dir=str(base_dir),
            original_relative_path="quarterly_summary.txt",
            cache_released_document=False,
        )

    assert record.status == "RELEASED"
    mock_extract.assert_not_called()
    mock_sens.assert_not_called()


def test_phase0_extracts_when_content_policy_active(
    session_db: Database, tmp_path: Path
):
    """Phase 0 runs extract_file_text when a content-inspecting policy is active."""
    base_dir = tmp_path / "watched_content"
    base_dir.mkdir()
    doc_path = base_dir / "secret_memo.txt"
    doc_path.write_text("Contains TOP_SECRET_TOKEN inside body.", encoding="utf-8")

    content_policies = [
        {
            "name": "hold-secret-keyword",
            "type": "keyword",
            "expression": "TOP_SECRET_TOKEN",
            "action": "quarantine",
            "enabled": True,
        }
    ]
    assert PolicyEngine.rule_inspects_content(content_policies[0]) is True

    service, sens_eval, _ = _make_service(
        session_db, policies=content_policies, auto_quarantine_ratings=[]
    )

    with (
        patch(
            "app.core.quarantine_interceptor.extract_file_text",
            return_value="Contains TOP_SECRET_TOKEN inside body.",
        ) as mock_extract,
        patch.object(
            sens_eval,
            "evaluate",
            side_effect=AssertionError(
                "SensitivityEvaluator.evaluate must not be called"
            ),
        ),
    ):
        _staged, record = service._stage_and_process_phase0(
            source_path=str(doc_path),
            base_dir=str(base_dir),
            original_relative_path="secret_memo.txt",
            cache_released_document=False,
        )

    assert record.status == "QUARANTINED"
    assert mock_extract.call_count == 1


def test_phase0_extracts_when_quarantine_scan_hook_registered(
    session_db: Database, tmp_path: Path
):
    """Phase 0 runs extract_file_text and dispatches hook when a scan hook is registered."""
    base_dir = tmp_path / "watched_hook"
    base_dir.mkdir()
    doc_path = base_dir / "clinical_note.txt"
    doc_path.write_text("Clinical observation data.", encoding="utf-8")

    seen: list[tuple[str, str, str]] = []

    def _hook(orig_rel_path: str, extracted_text: str, root: str) -> None:
        seen.append((orig_rel_path, extracted_text, root))

    registry = PluginRegistry.get_instance()
    registry.register_quarantine_scan_hook(_hook)
    assert registry.has_quarantine_scan_hooks() is True

    service, _, _ = _make_service(session_db, policies=[], auto_quarantine_ratings=[])

    with patch(
        "app.core.quarantine_interceptor.extract_file_text",
        return_value="Clinical observation data.",
    ) as mock_extract:
        _staged, record = service._stage_and_process_phase0(
            source_path=str(doc_path),
            base_dir=str(base_dir),
            original_relative_path="clinical_note.txt",
            cache_released_document=False,
        )

    assert record.status == "RELEASED"
    assert mock_extract.call_count == 1
    assert len(seen) == 1
    assert seen[0][0] == "clinical_note.txt"
    assert seen[0][1] == "Clinical observation data."


def test_phase0_extracts_and_evaluates_when_auto_quarantine_ratings_active(
    session_db: Database, tmp_path: Path
):
    """Phase 0 runs extract_file_text and SensitivityEvaluator.evaluate when auto_quarantine_ratings is set."""
    base_dir = tmp_path / "watched_sens"
    base_dir.mkdir()
    doc_path = base_dir / "patient_chart.txt"
    doc_path.write_text(
        "Patient Medical Record: John Doe\nDiagnosis: Confidential Clinical Trial Subject Data\nSSN 123-45-6789",
        encoding="utf-8",
    )

    service, sens_eval, _ = _make_service(
        session_db, policies=[], auto_quarantine_ratings=["CRITICAL", "HIGH"]
    )

    with (
        patch(
            "app.core.quarantine_interceptor.extract_file_text",
            return_value=doc_path.read_text(encoding="utf-8"),
        ) as mock_extract,
        patch.object(sens_eval, "evaluate", wraps=sens_eval.evaluate) as spy_sens,
    ):
        _staged, record = service._stage_and_process_phase0(
            source_path=str(doc_path),
            base_dir=str(base_dir),
            original_relative_path="patient_chart.txt",
            cache_released_document=False,
        )

    assert record.status == "QUARANTINED"
    assert record.policy_action == "sensitivity_hold"
    assert mock_extract.call_count == 1
    assert spy_sens.call_count == 1


def test_phase0_extracts_when_cache_released_document_true(
    session_db: Database, tmp_path: Path
):
    """Phase 0 runs extract_file_text and caches document when cache_released_document=True."""
    base_dir = tmp_path / "watched_cache"
    base_dir.mkdir()
    doc_path = base_dir / "cached_note.txt"
    doc_path.write_text("Document text to cache on release.", encoding="utf-8")

    service, sens_eval, _ = _make_service(
        session_db, policies=[], auto_quarantine_ratings=[]
    )

    with (
        patch(
            "app.core.quarantine_interceptor.extract_file_text",
            return_value="Document text to cache on release.",
        ) as mock_extract,
        patch.object(
            sens_eval,
            "evaluate",
            side_effect=AssertionError(
                "SensitivityEvaluator.evaluate must not be called"
            ),
        ),
    ):
        staged, record = service._stage_and_process_phase0(
            source_path=str(doc_path),
            base_dir=str(base_dir),
            original_relative_path="cached_note.txt",
            cache_released_document=True,
        )

    assert record.status == "RELEASED"
    assert staged.get("document_cached") is True
    assert mock_extract.call_count == 1


def test_phase0_archive_keeps_safety_checks_while_skipping_member_extraction(
    session_db: Database, tmp_path: Path
):
    """Phase 0 unpacks archives for safety validation even when skipping member text extraction."""
    base_dir = tmp_path / "watched_zip"
    base_dir.mkdir()

    safe_zip = base_dir / "safe.zip"
    with zipfile.ZipFile(safe_zip, "w") as zf:
        zf.writestr("a.txt", "hello")
        zf.writestr("b.txt", "world")

    service, _, _ = _make_service(session_db, policies=[], auto_quarantine_ratings=[])

    with patch(
        "app.core.quarantine_interceptor.extract_file_text",
        side_effect=AssertionError(
            "extract_file_text must not be called for archive members"
        ),
    ) as mock_extract:
        _staged, safe_record = service._stage_and_process_phase0(
            source_path=str(safe_zip),
            base_dir=str(base_dir),
            original_relative_path="safe.zip",
            cache_released_document=False,
        )

    assert safe_record.status == "RELEASED"
    mock_extract.assert_not_called()

    # Unsafe archive exceeding max_files must still trigger ArchiveSafetyError -> DLQ
    unsafe_zip = base_dir / "bomb.zip"
    with zipfile.ZipFile(unsafe_zip, "w") as zf:
        for i in range(6):
            zf.writestr(f"item_{i}.txt", f"payload {i}")

    service.forensic_scanner.max_files = 2
    _staged_unsafe, unsafe_record = service._stage_and_process_phase0(
        source_path=str(unsafe_zip),
        base_dir=str(base_dir),
        original_relative_path="bomb.zip",
        cache_released_document=False,
    )
    assert unsafe_record.status in ("DEAD_LETTER_QUEUE", "MANUAL_REVIEW_REQUIRED")
    assert "Archive safety violation" in str(unsafe_record.error_message)


def test_process_quarantine_job_preserves_extraction_and_guards_sensitivity(
    session_db: Database, tmp_path: Path
):
    """Non-Phase-0 process_quarantine_job still extracts text while skipping sensitivity when ratings are empty."""
    base_dir = tmp_path / "forensic_job"
    base_dir.mkdir()
    doc_path = base_dir / "forensic_doc.txt"
    doc_path.write_text("Forensic inspection body.", encoding="utf-8")

    service, sens_eval, _ = _make_service(
        session_db, policies=[], auto_quarantine_ratings=[]
    )
    staged_info = service.stage_incoming_file(
        source_path=str(doc_path), base_dir=str(base_dir)
    )

    with (
        patch(
            "app.core.quarantine_interceptor.extract_file_text",
            return_value="Forensic inspection body.",
        ) as mock_extract,
        patch.object(
            sens_eval,
            "evaluate",
            side_effect=AssertionError(
                "SensitivityEvaluator.evaluate must not be called"
            ),
        ) as mock_sens,
    ):
        record = service.process_quarantine_job(staged_info["job_id"])

    assert record.status == "RELEASED"
    assert mock_extract.call_count == 1
    mock_sens.assert_not_called()
