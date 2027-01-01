import os
import shutil
import time
import unittest.mock
from pathlib import Path

import pytest

from app.core.db import Database
from app.core.policy_engine import PolicyEngine
from app.core.quarantine_interceptor import QuarantineInterceptorService
from app.core.resilient_file_ops import atomic_quarantine_relocation
from app.core.scanner import get_files_recursively


def test_quarantine_staging_ingestion(session_db: Database, tmp_path: Path):
    """Test that incoming documents are immediately placed in _Quarantine_Staging with STAGED status and job ID."""
    service = QuarantineInterceptorService(db=session_db)

    # Create dummy source file
    sample_dir = os.path.join(tmp_path, "ingest_sample")
    os.makedirs(sample_dir, exist_ok=True)
    sample_file = os.path.join(sample_dir, "patient_record.txt")
    with open(sample_file, "w", encoding="utf-8") as f:
        f.write(
            "Patient Name: John Doe\nDiagnosis: Confidential Medical Report for Subject 101"
        )

    res = service.stage_incoming_file(source_path=sample_file, base_dir=sample_dir)

    assert res["status"] == "STAGED"
    assert res["job_id"].startswith("qjob_")
    assert "_Quarantine_Staging" in res["staged_filepath"]
    assert os.path.exists(res["staged_filepath"])

    # Verify POSIX permissions (0o700 for staging directory, 0o600 for staged file)
    if os.name == "posix":
        import stat

        quarantine_dir = os.path.join(sample_dir, "_Quarantine_Staging")
        dir_mode = stat.S_IMODE(os.stat(quarantine_dir).st_mode)
        file_mode = stat.S_IMODE(os.stat(res["staged_filepath"]).st_mode)
        assert dir_mode == 0o700
        assert file_mode == 0o600

    # Verify DB record creation
    record = session_db.get_quarantine_record(res["job_id"])
    assert record is not None
    assert record["status"] == "STAGED"
    assert len(record["audit_log"]) >= 1
    assert record["audit_log"][0]["status"] == "STAGED"


def test_quarantine_existing_directory_permissions_enforcement(
    session_db: Database, tmp_path: Path
):
    """Test that stage_incoming_file enforces 0o700 mode on existing pre-created staging directories."""
    sample_dir = os.path.join(tmp_path, "existing_dir_sample")
    os.makedirs(sample_dir, exist_ok=True)
    quarantine_dir = os.path.join(sample_dir, "_Quarantine_Staging")
    os.makedirs(quarantine_dir, exist_ok=True)

    if os.name == "posix":
        # Intentionally relax permissions on pre-existing staging directory
        os.chmod(quarantine_dir, 0o777)

    sample_file = os.path.join(sample_dir, "test_doc.txt")
    with open(sample_file, "w", encoding="utf-8") as f:
        f.write("Sample document content")

    service = QuarantineInterceptorService(db=session_db)
    res = service.stage_incoming_file(source_path=sample_file, base_dir=sample_dir)

    if os.name == "posix":
        import stat

        dir_mode = stat.S_IMODE(os.stat(quarantine_dir).st_mode)
        file_mode = stat.S_IMODE(os.stat(res["staged_filepath"]).st_mode)
        assert dir_mode == 0o700
        assert file_mode == 0o600


def test_quarantine_archive_extraction_permissions(
    session_db: Database, tmp_path: Path
):
    """Test that archive contents unpacked during process_quarantine_job have 0o600 mode applied."""
    import zipfile

    sample_dir = os.path.join(tmp_path, "archive_perm_sample")
    os.makedirs(sample_dir, exist_ok=True)

    zip_path = os.path.join(sample_dir, "patient_archive.zip")
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("sub_doc.txt", "Extracted sensitive patient notes")

    policies = [
        {
            "type": "keyword",
            "expression": "sensitive",
            "action": "quarantine",
            "priority": 100,
        }
    ]
    service = QuarantineInterceptorService(db=session_db, policies=policies)
    staged_info = service.stage_incoming_file(source_path=zip_path, base_dir=sample_dir)

    result = service.process_quarantine_job(staged_info["job_id"])
    assert result["status"] in ("QUARANTINED", "RELEASED", "REDACTED", "ARCHIVED")

    if os.name == "posix":
        import stat

        quarantine_dir = os.path.join(sample_dir, "_Quarantine_Staging")
        extracted_file = os.path.join(quarantine_dir, "sub_doc.txt")
        assert os.path.exists(extracted_file)
        extracted_mode = stat.S_IMODE(os.stat(extracted_file).st_mode)
        assert extracted_mode == 0o600


def test_quarantine_isolation_in_scanner(session_db: Database, tmp_path: Path):
    """Test that unreleased files in _Quarantine_Staging remain isolated from standard scanner folder views."""
    sample_dir = os.path.join(tmp_path, "scanner_isolation")
    os.makedirs(sample_dir, exist_ok=True)

    # Standard document
    regular_file = os.path.join(sample_dir, "public_doc.txt")
    with open(regular_file, "w", encoding="utf-8") as f:
        f.write("Regular public document content")

    # Staged document in quarantine
    service = QuarantineInterceptorService(db=session_db)
    service.stage_incoming_file(source_path=regular_file, base_dir=sample_dir)

    # Scan directory recursively
    files = get_files_recursively(sample_dir)

    assert "public_doc.txt" in files
    for f in files:
        assert "_Quarantine_Staging" not in f


def test_extended_policy_engine_actions():
    """Test policy engine support for validate_policy_action and lifecycle action directives."""
    assert PolicyEngine.validate_policy_action("redact") is True
    assert PolicyEngine.validate_policy_action("archive") is True
    assert PolicyEngine.validate_policy_action("quarantine") is True
    assert PolicyEngine.validate_policy_action("retain") is True
    assert PolicyEngine.validate_policy_action("unarchive") is True
    assert PolicyEngine.validate_policy_action("invalid_action") is False

    policies = [
        {
            "type": "keyword",
            "expression": "confidential",
            "action": "redact",
            "target_path": "Sanitized_Folder",
            "priority": 100,
        },
        {
            "type": "keyword",
            "expression": "legacy",
            "action": "archive",
            "target_path": "Archive_Folder",
            "priority": 80,
        },
    ]

    rule1 = PolicyEngine.evaluate_policies(
        "doc.txt", "This is confidential info", "", policies
    )
    assert rule1 is not None
    assert rule1.action == "redact"
    assert rule1.target_path == "Sanitized_Folder"

    rule2 = PolicyEngine.evaluate_policies(
        "old_file.txt", "This is legacy data", "", policies
    )
    assert rule2 is not None
    assert rule2.action == "archive"


def test_pii_scrubbing_and_release_pipeline(session_db: Database, tmp_path: Path):
    """Test background worker execution of PII scrubbing and document release for action: redact."""
    policies = [
        {
            "type": "keyword",
            "expression": "subject",
            "action": "redact",
            "target_path": "Clean_Out",
            "priority": 100,
        }
    ]

    service = QuarantineInterceptorService(db=session_db, policies=policies)

    sample_dir = os.path.join(tmp_path, "redact_pipeline")
    os.makedirs(sample_dir, exist_ok=True)
    sensitive_file = os.path.join(sample_dir, "trial_data.txt")
    with open(sensitive_file, "w", encoding="utf-8") as f:
        f.write("Confidential Medical Report for Subject 101 with sensitive findings")

    staged_info = service.stage_incoming_file(
        source_path=sensitive_file, base_dir=sample_dir
    )
    job_id = staged_info["job_id"]

    # Process job synchronously in test
    result_record = service.process_quarantine_job(job_id)

    assert result_record["status"] == "RELEASED"
    assert result_record["policy_action"] == "redact"

    # Verify audit log recorded state transitions: STAGED -> IN_INSPECTION -> REDACTED -> RELEASED
    audit_statuses = [entry["status"] for entry in result_record["audit_log"]]
    assert "STAGED" in audit_statuses
    assert "IN_INSPECTION" in audit_statuses
    assert "REDACTED" in audit_statuses
    assert "RELEASED" in audit_statuses

    # Verify sanitized file exists at target destination
    released_path = os.path.join(sample_dir, "Clean_Out", "trial_data.txt")
    assert os.path.exists(released_path)

    with open(released_path, encoding="utf-8") as f:
        sanitized_content = f.read()

    assert (
        "[REDACTED_HISTORICAL_SNIPPET:" in sanitized_content
        or "[REDACTED_DOCUMENT_TEXT:" in sanitized_content
        or "Confidential" not in sanitized_content
        or "Medical Report" not in sanitized_content
    )


def test_redaction_write_failure_is_not_released(session_db: Database, tmp_path: Path):
    """If the redacted text cannot be written, the original must not be released."""
    policies = [
        {
            "type": "keyword",
            "expression": "subject",
            "action": "redact",
            "target_path": "Clean_Out",
            "priority": 100,
        }
    ]
    service = QuarantineInterceptorService(db=session_db, policies=policies)

    sample_dir = os.path.join(tmp_path, "redact_write_failure")
    os.makedirs(sample_dir, exist_ok=True)
    sensitive_file = os.path.join(sample_dir, "trial_data.txt")
    original = "Confidential Medical Report for Subject 101 with sensitive findings"
    with open(sensitive_file, "w", encoding="utf-8") as f:
        f.write(original)

    job_id = service.stage_incoming_file(
        source_path=sensitive_file, base_dir=sample_dir
    )["job_id"]

    with unittest.mock.patch(
        "app.core.quarantine_interceptor.open",
        side_effect=OSError("disk full"),
        create=True,
    ):
        result = service.process_quarantine_job(job_id)

    assert result["status"] == "MANUAL_REVIEW_REQUIRED"
    stored = session_db.get_quarantine_record(job_id)
    assert stored["status"] == "MANUAL_REVIEW_REQUIRED"
    audit_statuses = [entry["status"] for entry in stored["audit_log"]]
    assert "REDACTED" not in audit_statuses
    assert "RELEASED" not in audit_statuses
    assert not os.path.exists(os.path.join(sample_dir, "Clean_Out", "trial_data.txt"))


def test_policy_action_archive(session_db: Database, tmp_path: Path):
    """Test background worker execution for action: archive."""
    policies = [
        {
            "type": "keyword",
            "expression": "obsolete",
            "action": "archive",
            "target_path": "Deep_Storage",
            "priority": 50,
        }
    ]
    service = QuarantineInterceptorService(db=session_db, policies=policies)

    sample_dir = os.path.join(tmp_path, "archive_test")
    os.makedirs(sample_dir, exist_ok=True)
    obsolete_file = os.path.join(sample_dir, "obsolete_record.txt")
    with open(obsolete_file, "w", encoding="utf-8") as f:
        f.write("This file is obsolete and should be archived")

    staged_info = service.stage_incoming_file(
        source_path=obsolete_file, base_dir=sample_dir
    )
    result = service.process_quarantine_job(staged_info["job_id"])

    assert result["status"] == "ARCHIVED"
    assert result["policy_action"] == "archive"
    assert os.path.exists(
        os.path.join(sample_dir, "Deep_Storage", "obsolete_record.txt")
    )


def test_worker_timeout_and_dead_letter_queue(session_db: Database, tmp_path: Path):
    """Test that forensic scanning jobs exceeding timeout threshold trigger TimeoutError and move to DLQ."""
    service = QuarantineInterceptorService(
        db=session_db, worker_timeout=0.001
    )  # 1 ms timeout to force timeout exception

    sample_dir = os.path.join(tmp_path, "dlq_test")
    os.makedirs(sample_dir, exist_ok=True)
    heavy_file = os.path.join(sample_dir, "heavy_archive.txt")
    with open(heavy_file, "w", encoding="utf-8") as f:
        f.write("Heavy archive data simulation")

    staged_info = service.stage_incoming_file(
        source_path=heavy_file, base_dir=sample_dir
    )
    job_id = staged_info["job_id"]

    # Process job with forced 0 second timeout override
    time.sleep(0.01)  # Ensure time elapsed > 0.001s
    result = service.process_quarantine_job(job_id, timeout_override=0.0)

    assert (
        result["status"] == "DEAD_LETTER_QUEUE"
        or result["status"] == "MANUAL_REVIEW_REQUIRED"
    )
    assert len(service.dlq_records) >= 1
    assert service.dlq_records[0]["job_id"] == job_id

    # Check DB record status and audit log
    record = session_db.get_quarantine_record(job_id)
    assert record["status"] == "MANUAL_REVIEW_REQUIRED"
    assert "timeout" in record["error_message"].lower()


def test_resolve_safe_target_dir_validation_and_containment(
    caplog, session_db: Database, tmp_path: Path
):
    """Test resolve_safe_target_dir validates subfolder paths and enforces containment within base_dir."""
    service = QuarantineInterceptorService(db=session_db)
    base_workspace = os.path.join(tmp_path, "workspace")
    os.makedirs(base_workspace, exist_ok=True)

    # 1. Valid relative subfolders
    valid_res = service.resolve_safe_target_dir(
        base_workspace, "Approved_Archive", default_subfolder="Default_Folder"
    )
    assert valid_res == os.path.join(base_workspace, "Approved_Archive")

    valid_nested = service.resolve_safe_target_dir(
        base_workspace, "sub/folder", default_subfolder="Default_Folder"
    )
    assert valid_nested == os.path.join(base_workspace, "sub", "folder")

    # 2. None or empty target_subfolder
    none_res = service.resolve_safe_target_dir(
        base_workspace, None, default_subfolder="Default_Folder"
    )
    assert none_res == os.path.join(base_workspace, "Default_Folder")

    empty_res = service.resolve_safe_target_dir(
        base_workspace, "", default_subfolder="Default_Folder"
    )
    assert empty_res == os.path.join(base_workspace, "Default_Folder")

    # 3. Path traversal target_subfolder (e.g. "../../etc")
    traversal_res = service.resolve_safe_target_dir(
        base_workspace, "../../etc", default_subfolder="Default_Folder"
    )
    assert traversal_res == os.path.join(base_workspace, "Default_Folder")
    assert "Security warning" in caplog.text

    # 4. Absolute path target_subfolder
    abs_res = service.resolve_safe_target_dir(
        base_workspace, "/etc/passwd", default_subfolder="Default_Folder"
    )
    assert abs_res == os.path.join(base_workspace, "Default_Folder")

    abs_win_res = service.resolve_safe_target_dir(
        base_workspace, "C:\\Windows\\System32", default_subfolder="Default_Folder"
    )
    assert abs_win_res == os.path.join(base_workspace, "Default_Folder")


def test_quarantine_job_sanitizes_traversal_target_path(
    session_db: Database, tmp_path: Path
):
    """Test policy execution with path traversal target_path safely falls back to default folders within base_dir."""
    policies = [
        {
            "type": "keyword",
            "expression": "malicious",
            "action": "archive",
            "target_path": "../../system_files",
            "priority": 100,
        }
    ]
    service = QuarantineInterceptorService(db=session_db, policies=policies)

    sample_dir = os.path.join(tmp_path, "traversal_job_test")
    os.makedirs(sample_dir, exist_ok=True)
    file_path = os.path.join(sample_dir, "malicious_doc.txt")
    with open(file_path, "w", encoding="utf-8") as f:
        f.write("This document contains malicious keywords")

    staged_info = service.stage_incoming_file(
        source_path=file_path, base_dir=sample_dir
    )
    result = service.process_quarantine_job(staged_info["job_id"])

    assert result["status"] == "ARCHIVED"
    # File must be placed in fallback "Archive" directory inside sample_dir
    expected_archived_file = os.path.join(sample_dir, "Archive", "malicious_doc.txt")
    assert os.path.exists(expected_archived_file)

    # File must NOT exist outside sample_dir
    escaped_file = os.path.join(
        os.path.dirname(os.path.dirname(sample_dir)),
        "system_files",
        "malicious_doc.txt",
    )
    assert not os.path.exists(escaped_file)


def test_atomic_quarantine_relocation_context_manager_rollback(tmp_path: Path):
    """Test atomic_quarantine_relocation moves file on entry and rolls back on exception."""
    sample_dir = os.path.join(tmp_path, "context_manager_test")
    os.makedirs(sample_dir, exist_ok=True)

    staged_path = os.path.join(sample_dir, "staged_file.txt")
    dest_path = os.path.join(sample_dir, "dest_file.txt")

    with open(staged_path, "w", encoding="utf-8") as f:
        f.write("Important staged content")

    # 1. Verify successful relocation when no error occurs
    with atomic_quarantine_relocation(staged_path, dest_path):
        assert not os.path.exists(staged_path)
        assert os.path.exists(dest_path)

    # File stays at dest_path on success
    assert not os.path.exists(staged_path)
    assert os.path.exists(dest_path)

    # 2. Verify rollback when an exception is raised
    with pytest.raises(RuntimeError, match="Simulated DB error"):
        with atomic_quarantine_relocation(dest_path, staged_path):
            assert os.path.exists(staged_path)
            assert not os.path.exists(dest_path)
            raise RuntimeError("Simulated DB error")

    # File is restored back to dest_path
    assert os.path.exists(dest_path)
    assert not os.path.exists(staged_path)
    with open(dest_path, encoding="utf-8") as f:
        assert f.read() == "Important staged content"


def test_quarantine_worker_db_failure_rollback(session_db: Database, tmp_path: Path):
    """Test worker action restores file to staged_path when database update fails."""
    service = QuarantineInterceptorService(db=session_db)

    sample_dir = os.path.join(tmp_path, "worker_rollback_test")
    out_dir = os.path.join(sample_dir, "output")
    os.makedirs(sample_dir, exist_ok=True)
    sample_file = os.path.join(sample_dir, "doc_to_release.txt")
    with open(sample_file, "w", encoding="utf-8") as f:
        f.write("Normal document content")

    staged_info = service.stage_incoming_file(
        source_path=sample_file, base_dir=sample_dir
    )
    job_id = staged_info["job_id"]
    staged_path = staged_info["staged_filepath"]

    dest_file = os.path.join(out_dir, "doc_to_release.txt")

    orig_update = session_db.update_quarantine_status

    def side_effect_update(job_id, status, **kwargs):
        if status == "RELEASED":
            raise RuntimeError("Database connection lost during release")
        return orig_update(job_id, status, **kwargs)

    session_db.update_quarantine_status = unittest.mock.MagicMock(
        side_effect=side_effect_update
    )

    try:
        result = service.process_quarantine_job(job_id)
        # Service should handle error and route to DLQ / MANUAL_REVIEW_REQUIRED
        assert result["status"] in ("DEAD_LETTER_QUEUE", "MANUAL_REVIEW_REQUIRED")

        # Crucial check: physical file must be restored back to staged_path
        assert os.path.exists(staged_path)
        assert not os.path.exists(dest_file)
    finally:
        session_db.update_quarantine_status = orig_update


def test_release_over_unchanged_original_leaves_one_file(
    session_db: Database, tmp_path: Path
):
    """Releasing a staged copy back over its unchanged original keeps one file, no `_1` copy (#907)."""
    service = QuarantineInterceptorService(db=session_db)

    sample_dir = os.path.join(tmp_path, "release_in_place")
    os.makedirs(sample_dir, exist_ok=True)
    sample_file = os.path.join(sample_dir, "notes.txt")
    with open(sample_file, "w", encoding="utf-8") as f:
        f.write("Normal document content")

    staged = service.stage_incoming_file(source_path=sample_file, base_dir=sample_dir)
    result = service.process_quarantine_job(staged["job_id"])

    assert result["status"] == "RELEASED"
    assert not os.path.exists(staged["staged_filepath"])
    assert sorted(
        name for name in os.listdir(sample_dir) if name != "_Quarantine_Staging"
    ) == ["notes.txt"]
    with open(sample_file, encoding="utf-8") as f:
        assert f.read() == "Normal document content"


def test_release_never_overwrites_a_changed_original(
    session_db: Database, tmp_path: Path
):
    """If the original changed after staging, release keeps both versions."""
    service = QuarantineInterceptorService(db=session_db)

    sample_dir = os.path.join(tmp_path, "release_changed_original")
    os.makedirs(sample_dir, exist_ok=True)
    sample_file = os.path.join(sample_dir, "notes.txt")
    with open(sample_file, "w", encoding="utf-8") as f:
        f.write("Version one")

    staged = service.stage_incoming_file(source_path=sample_file, base_dir=sample_dir)
    with open(sample_file, "w", encoding="utf-8") as f:
        f.write("Version two")
    service.process_quarantine_job(staged["job_id"])

    contents = set()
    for name in os.listdir(sample_dir):
        path = os.path.join(sample_dir, name)
        if os.path.isfile(path):
            with open(path, encoding="utf-8") as f:
                contents.add(f.read())
    assert contents == {"Version one", "Version two"}


def test_quarantine_cli_release_db_failure_rollback(
    session_db: Database, tmp_path: Path
):
    """Test CLI release command restores file to staged_path when database update fails."""
    import argparse

    from app.cli.quarantine_cli import handle_quarantine_command

    sample_dir = os.path.join(tmp_path, "cli_rollback_test")
    out_dir = os.path.join(sample_dir, "output")
    os.makedirs(sample_dir, exist_ok=True)
    sample_file = os.path.join(sample_dir, "cli_doc.txt")
    with open(sample_file, "w", encoding="utf-8") as f:
        f.write("CLI release test content")

    service = QuarantineInterceptorService(db=session_db)
    staged_info = service.stage_incoming_file(
        source_path=sample_file, base_dir=sample_dir
    )
    job_id = staged_info["job_id"]
    staged_path = staged_info["staged_filepath"]

    released_dest = os.path.join(out_dir, "cli_doc.txt")

    args = argparse.Namespace(
        subcommand="quarantine",
        quarantine_command="release",
        job_id=job_id,
        job_id_pos=None,
        dest_dir=out_dir,
        db_path=session_db.db_path,
        quiet=True,
        json=False,
    )

    with unittest.mock.patch.object(
        Database,
        "update_quarantine_status",
        side_effect=RuntimeError("DB update failed during CLI release"),
    ):
        with pytest.raises((RuntimeError, SystemExit)):
            handle_quarantine_command(args, None)

    # Verify physical file was rolled back to staged_path
    assert os.path.exists(staged_path)
    assert not os.path.exists(released_dest)


def test_quarantine_interceptor_presorted_policies(
    session_db: Database, tmp_path: Path
):
    """Test that QuarantineInterceptorService pre-sorts policy rules and preserves rule precedence."""
    unsorted_policies = [
        {
            "type": "keyword",
            "expression": "confidential",
            "action": "retain",
            "target_path": "Low_Priority_Retention",
            "priority": 10,
        },
        {
            "type": "keyword",
            "expression": "confidential",
            "action": "redact",
            "target_path": "High_Priority_Redaction",
            "priority": 100,
        },
    ]

    service = QuarantineInterceptorService(db=session_db, policies=unsorted_policies)

    # Verify policies were pre-sorted on init
    assert len(service.policies) == 2
    assert service.policies[0]["priority"] == 100
    assert service.policies[0]["action"] == "redact"

    sample_dir = os.path.join(tmp_path, "presorted_interceptor_test")
    os.makedirs(sample_dir, exist_ok=True)
    sample_file = os.path.join(sample_dir, "confidential_memo.txt")
    with open(sample_file, "w", encoding="utf-8") as f:
        f.write("confidential internal memo content")

    staged_info = service.stage_incoming_file(
        source_path=sample_file, base_dir=sample_dir
    )
    result = service.process_quarantine_job(staged_info["job_id"])

    # High priority redact rule (priority 100) should be applied over low priority retain rule (priority 10)
    assert result["policy_action"] == "redact"
    released_path = os.path.join(
        sample_dir, "High_Priority_Redaction", "confidential_memo.txt"
    )
    assert os.path.exists(released_path)


def test_precompiled_pii_patterns():
    """Verify pre-compiled regex objects are module-level Pattern instances."""
    import re

    from app.core.quarantine_interceptor import (
        CLINICAL_PII_PATTERN,
        CREDIT_CARD_PATTERN,
        EMAIL_PATTERN,
        SSN_PATTERN,
    )

    assert isinstance(SSN_PATTERN, re.Pattern)
    assert isinstance(CREDIT_CARD_PATTERN, re.Pattern)
    assert isinstance(EMAIL_PATTERN, re.Pattern)
    assert isinstance(CLINICAL_PII_PATTERN, re.Pattern)


def test_scrub_pii_from_text_patterns():
    """Verify scrub_pii_from_text redacts SSN, credit card, email, and clinical PII patterns."""
    from app.core.quarantine_interceptor import scrub_pii_from_text

    text = (
        "User doctor@hospital.org registered SSN 123-45-6789 and Card 4532 1234 5678 9012. "
        "Confidential Medical Report for Subject 101. Diagnosis: Acute bronchitis."
    )
    result = scrub_pii_from_text(text)

    assert "doctor@hospital.org" not in result
    assert "[REDACTED_EMAIL]" in result

    assert "123-45-6789" not in result
    assert "[REDACTED_SSN]" in result

    assert "4532 1234 5678 9012" not in result
    assert "[REDACTED_CARD]" in result

    assert "Confidential Medical Report" not in result
    assert "Subject 101" not in result
    assert "Diagnosis: Acute bronchitis" not in result
    assert "[REDACTED_PII]" in result


def test_scrub_pii_from_text_edge_cases():
    """Verify empty inputs, non-string types, and large documents return expected scrubbed outputs."""
    from app.core.quarantine_interceptor import scrub_pii_from_text

    # Empty inputs
    assert scrub_pii_from_text("") == ""
    assert scrub_pii_from_text(None) == ""

    # Non-string representation
    assert scrub_pii_from_text(12345) == "12345"

    # Large document string
    large_doc = (
        "Standard document line.\n" * 2000
        + "Contact email: user@domain.com, SSN: 987-65-4321."
    )
    scrubbed = scrub_pii_from_text(large_doc)
    assert "[REDACTED_EMAIL]" in scrubbed
    assert "[REDACTED_SSN]" in scrubbed
    assert "user@domain.com" not in scrubbed
    assert "987-65-4321" not in scrubbed


def test_release_quarantine_boundary_containment(session_db: Database, tmp_path: Path):
    """Verify release_quarantine_batch rejects external destination unless allow_external is True."""
    service = QuarantineInterceptorService(db=session_db)
    base_dir = os.path.join(tmp_path, "containment_workspace")
    outside_dir = os.path.join(tmp_path, "external_destination")
    os.makedirs(base_dir, exist_ok=True)
    os.makedirs(outside_dir, exist_ok=True)

    test_file = os.path.join(base_dir, "doc.txt")
    with open(test_file, "w", encoding="utf-8") as f:
        f.write("Safe document for release containment test")

    staged_info = service.stage_incoming_file(source_path=test_file, base_dir=base_dir)
    job_id = staged_info["job_id"]

    # Attempt to release outside base_dir without allow_external -> Should fail
    fail_results = service.release_quarantine_batch(
        [job_id], dest_dir=outside_dir, allow_external=False
    )
    assert len(fail_results) == 1
    assert fail_results[0]["status"] == "FAILED"
    assert "escapes" in fail_results[0]["error"].lower()

    rec_fail = session_db.get_quarantine_record(job_id)
    assert rec_fail["status"] == "MANUAL_REVIEW_REQUIRED"

    # Re-attempt with allow_external=True -> Should succeed
    ok_results = service.release_quarantine_batch(
        [job_id], dest_dir=outside_dir, allow_external=True
    )
    assert len(ok_results) == 1
    assert ok_results[0]["status"] == "RELEASED"
    released_path = ok_results[0]["destination"]
    assert os.path.exists(released_path)
    assert os.path.dirname(released_path) == os.path.abspath(outside_dir)

    rec_ok = session_db.get_quarantine_record(job_id)
    assert rec_ok["status"] == "RELEASED"


def test_release_quarantine_boundary_fallback_cwd(
    monkeypatch, session_db: Database, tmp_path: Path
):
    """Verify missing base_dir falls back to os.getcwd() boundary validation."""
    service = QuarantineInterceptorService(db=session_db)
    workspace = os.path.join(tmp_path, "cwd_fallback_workspace")
    os.makedirs(workspace, exist_ok=True)

    test_file = os.path.join(workspace, "fallback_doc.txt")
    with open(test_file, "w", encoding="utf-8") as f:
        f.write("Doc with missing base_dir in record")

    staged_info = service.stage_incoming_file(source_path=test_file, base_dir=workspace)
    job_id = staged_info["job_id"]

    # Simulate missing base_dir on record
    from app.core.db_conn import get_db_connection

    conn = get_db_connection(session_db.db_path)
    with conn:
        conn.execute(
            "UPDATE quarantine_records SET base_dir = '' WHERE job_id = ?",
            (job_id,),
        )

    # Use a destination outside os.getcwd()
    outside_cwd = os.path.abspath(os.path.join(os.getcwd(), "..", "outside_cwd_test"))
    fail_results = service.release_quarantine_batch(
        [job_id], dest_dir=outside_cwd, allow_external=False
    )
    assert len(fail_results) == 1
    assert fail_results[0]["status"] == "FAILED"
    assert "escapes" in fail_results[0]["error"].lower()

    # Releasing to cwd subpath succeeds
    valid_cwd_dest = os.path.join(os.getcwd(), ".tmp_release_test_inside_cwd")
    try:
        ok_results = service.release_quarantine_batch(
            [job_id], dest_dir=valid_cwd_dest, allow_external=False
        )
        assert len(ok_results) == 1
        assert ok_results[0]["status"] == "RELEASED"
    finally:
        if os.path.exists(valid_cwd_dest):
            shutil.rmtree(valid_cwd_dest, ignore_errors=True)


def test_release_quarantine_conflict_policy_rename(
    session_db: Database, tmp_path: Path
):
    """Verify conflict_policy='rename' generates a unique suffix upon collision."""
    service = QuarantineInterceptorService(db=session_db)
    base_dir = os.path.join(tmp_path, "conflict_rename_workspace")
    release_dir = os.path.join(base_dir, "released")
    os.makedirs(release_dir, exist_ok=True)

    # Pre-create collision file at destination
    collision_path = os.path.join(release_dir, "data.txt")
    with open(collision_path, "w", encoding="utf-8") as f:
        f.write("Original collision data")

    # Stage incoming file with same name
    src_file = os.path.join(base_dir, "data.txt")
    with open(src_file, "w", encoding="utf-8") as f:
        f.write("New released data")

    staged_info = service.stage_incoming_file(source_path=src_file, base_dir=base_dir)
    job_id = staged_info["job_id"]

    results = service.release_quarantine_batch(
        [job_id], dest_dir=release_dir, conflict_policy="rename"
    )

    assert len(results) == 1
    assert results[0]["status"] == "RELEASED"
    dest_path = results[0]["destination"]
    assert dest_path != collision_path
    assert os.path.exists(dest_path)
    assert dest_path.endswith("data_1.txt")

    # Original collision file remained untouched
    with open(collision_path, encoding="utf-8") as f:
        assert f.read() == "Original collision data"

    # Newly released file has new content
    with open(dest_path, encoding="utf-8") as f:
        assert f.read() == "New released data"


def test_release_quarantine_conflict_policy_skip(session_db: Database, tmp_path: Path):
    """Verify conflict_policy='skip' fails with FileExistsError and preserves destination."""
    service = QuarantineInterceptorService(db=session_db)
    base_dir = os.path.join(tmp_path, "conflict_skip_workspace")
    release_dir = os.path.join(base_dir, "released")
    os.makedirs(release_dir, exist_ok=True)

    # Pre-create collision file at destination
    collision_path = os.path.join(release_dir, "report.pdf")
    with open(collision_path, "w", encoding="utf-8") as f:
        f.write("Existing destination report")

    # Stage incoming file
    src_file = os.path.join(base_dir, "report.pdf")
    with open(src_file, "w", encoding="utf-8") as f:
        f.write("Quarantined report")

    staged_info = service.stage_incoming_file(source_path=src_file, base_dir=base_dir)
    job_id = staged_info["job_id"]

    results = service.release_quarantine_batch(
        [job_id], dest_dir=release_dir, conflict_policy="skip"
    )

    assert len(results) == 1
    assert results[0]["status"] == "FAILED"
    assert "already exists" in results[0]["error"].lower()

    # Destination file still intact
    with open(collision_path, encoding="utf-8") as f:
        assert f.read() == "Existing destination report"

    # Staged file remains preserved in staging
    rec = session_db.get_quarantine_record(job_id)
    assert rec["status"] == "MANUAL_REVIEW_REQUIRED"
    assert os.path.exists(rec["staged_filepath"])


def test_release_quarantine_conflict_policy_overwrite(
    session_db: Database, tmp_path: Path
):
    """Verify conflict_policy='overwrite' backs up existing file before replacing it."""
    from app.core.mover import overwrite_backup_dir

    service = QuarantineInterceptorService(db=session_db)
    base_dir = os.path.join(tmp_path, "conflict_overwrite_workspace")
    release_dir = os.path.join(base_dir, "output")
    os.makedirs(release_dir, exist_ok=True)

    # Pre-create collision file
    target_path = os.path.join(release_dir, "critical_doc.txt")
    with open(target_path, "w", encoding="utf-8") as f:
        f.write("Previous critical document version")

    # Stage incoming replacement
    src_file = os.path.join(base_dir, "critical_doc.txt")
    with open(src_file, "w", encoding="utf-8") as f:
        f.write("Updated critical document version")

    staged_info = service.stage_incoming_file(source_path=src_file, base_dir=base_dir)
    job_id = staged_info["job_id"]

    results = service.release_quarantine_batch(
        [job_id], dest_dir=release_dir, conflict_policy="overwrite"
    )

    assert len(results) == 1
    assert results[0]["status"] == "RELEASED"
    assert results[0]["destination"] == target_path

    # Target path now contains the new version
    with open(target_path, encoding="utf-8") as f:
        assert f.read() == "Updated critical document version"

    # Backup file must exist in session's overwrite backup directory
    backup_folder = overwrite_backup_dir(base_dir, job_id)
    assert os.path.exists(backup_folder)
    backup_file = os.path.join(backup_folder, "output", "critical_doc.txt")
    if not os.path.exists(backup_file):
        backup_file = os.path.join(backup_folder, "critical_doc.txt")
    assert os.path.exists(backup_file)
    with open(backup_file, encoding="utf-8") as f:
        assert f.read() == "Previous critical document version"


def test_release_quarantine_invalid_conflict_policy(session_db: Database):
    """Verify invalid conflict policy raises ValueError."""
    service = QuarantineInterceptorService(db=session_db)
    with pytest.raises(ValueError, match="Invalid conflict policy"):
        service.release_quarantine_batch(
            ["dummy_job"], conflict_policy="invalid_policy"
        )


def test_prepare_conflict_destination_policies(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify _prepare_conflict_destination handles no-collision, skip, rename, and overwrite."""
    import unicodedata

    import app.core.quarantine_interceptor as qi_mod

    base_dir = tmp_path / "base"
    target_dir = base_dir / "out"
    staged_dir = base_dir / "_Quarantine_Staging"
    target_dir.mkdir(parents=True)
    staged_dir.mkdir(parents=True)

    staged = staged_dir / "doc.txt"
    staged.write_text("incoming", encoding="utf-8")

    # 1. No collision -> returns candidate untouched and no displaced backup
    missing_dest = str(target_dir / "fresh.txt")
    dest, backup = QuarantineInterceptorService._prepare_conflict_destination(
        job_id="qjob_fresh",
        staged_path=str(staged),
        candidate_dest=missing_dest,
        target_parent=str(target_dir),
        effective_base=str(base_dir),
        conflict_policy="skip",
    )
    assert dest == missing_dest
    assert backup is None

    # 2. skip -> raises FileExistsError with exact wording
    existing_dest = target_dir / "doc.txt"
    existing_dest.write_text("existing", encoding="utf-8")
    with pytest.raises(FileExistsError) as exc_info:
        QuarantineInterceptorService._prepare_conflict_destination(
            job_id="qjob_skip",
            staged_path=str(staged),
            candidate_dest=str(existing_dest),
            target_parent=str(target_dir),
            effective_base=str(base_dir),
            conflict_policy="skip",
        )
    assert str(exc_info.value) == (
        f"Destination file already exists: '{existing_dest}' (conflict policy: 'skip')"
    )

    # 3. rename -> unique NFC-normalized path and no displaced backup
    nfd_name = unicodedata.normalize("NFD", "café.txt")
    nfd_dest = target_dir / nfd_name
    nfd_dest.write_text("existing_nfd", encoding="utf-8")
    renamed_dest, renamed_backup = (
        QuarantineInterceptorService._prepare_conflict_destination(
            job_id="qjob_rename",
            staged_path=str(staged),
            candidate_dest=str(nfd_dest),
            target_parent=str(target_dir),
            effective_base=str(base_dir),
            conflict_policy="rename",
        )
    )
    assert renamed_backup is None
    assert renamed_dest != str(nfd_dest)
    assert renamed_dest == unicodedata.normalize("NFC", renamed_dest)
    assert os.path.basename(renamed_dest).startswith(
        unicodedata.normalize("NFC", "café_")
    )

    # 4. overwrite -> displaces existing file into backup dir
    ow_dest, ow_backup = QuarantineInterceptorService._prepare_conflict_destination(
        job_id="qjob_ow",
        staged_path=str(staged),
        candidate_dest=str(existing_dest),
        target_parent=str(target_dir),
        effective_base=str(base_dir),
        conflict_policy="overwrite",
    )
    assert ow_dest == str(existing_dest)
    assert ow_backup is not None
    assert not existing_dest.exists()
    assert Path(ow_backup).read_text(encoding="utf-8") == "existing"

    # 5. overwrite outside effective_base + safe_relpath ValueError + backup collision fallback
    outside_dir = tmp_path / "outside"
    outside_dir.mkdir()
    outside_dest = outside_dir / "shared.txt"
    outside_dest.write_text("outside_v1", encoding="utf-8")
    _, outside_backup_1 = QuarantineInterceptorService._prepare_conflict_destination(
        job_id="qjob_outside",
        staged_path=str(staged),
        candidate_dest=str(outside_dest),
        target_parent=str(outside_dir),
        effective_base=str(base_dir),
        conflict_policy="overwrite",
    )
    assert outside_backup_1 is not None
    assert os.path.basename(outside_backup_1) == "shared.txt"

    # Recreate outside_dest and force safe_relpath ValueError; backup collision gets unique name
    outside_dest.write_text("outside_v2", encoding="utf-8")
    monkeypatch.setattr(
        qi_mod,
        "safe_relpath",
        lambda _p, _b: (_ for _ in ()).throw(ValueError("cross-drive")),
    )
    _, outside_backup_2 = QuarantineInterceptorService._prepare_conflict_destination(
        job_id="qjob_outside",
        staged_path=str(staged),
        candidate_dest=str(outside_dest),
        target_parent=str(outside_dir),
        effective_base=str(base_dir),
        conflict_policy="overwrite",
    )
    assert outside_backup_2 is not None
    assert outside_backup_2 != outside_backup_1
    assert Path(outside_backup_2).read_text(encoding="utf-8") == "outside_v2"


def test_restore_displaced_backup_guards_and_error_suppression(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify _restore_displaced_backup restores missing destinations and suppresses move errors."""
    import app.core.quarantine_interceptor as qi_mod

    # 1. Restores backup when destination is absent
    backup_file = tmp_path / "backup.txt"
    dest_file = tmp_path / "dest.txt"
    backup_file.write_text("original", encoding="utf-8")
    QuarantineInterceptorService._restore_displaced_backup(
        str(backup_file), str(dest_file)
    )
    assert not backup_file.exists()
    assert dest_file.read_text(encoding="utf-8") == "original"

    # 2. No-op when destination already exists (does not clobber)
    backup_file.write_text("stale_backup", encoding="utf-8")
    dest_file.write_text("written_dest", encoding="utf-8")
    QuarantineInterceptorService._restore_displaced_backup(
        str(backup_file), str(dest_file)
    )
    assert backup_file.read_text(encoding="utf-8") == "stale_backup"
    assert dest_file.read_text(encoding="utf-8") == "written_dest"

    # 3. No-op when backup is None or missing
    QuarantineInterceptorService._restore_displaced_backup(None, str(dest_file))
    QuarantineInterceptorService._restore_displaced_backup(
        str(tmp_path / "nonexistent.txt"), str(tmp_path / "other.txt")
    )

    # 4. Suppresses OSError, RuntimeError, and ValueError from resilient_move
    dest_file.unlink()
    for err in (OSError("io fail"), RuntimeError("rt fail"), ValueError("val fail")):
        monkeypatch.setattr(
            qi_mod,
            "resilient_move",
            lambda _src, _dst, _err=err: (_ for _ in ()).throw(_err),
        )
        QuarantineInterceptorService._restore_displaced_backup(
            str(backup_file), str(dest_file)
        )
    assert backup_file.exists()
    assert not dest_file.exists()
