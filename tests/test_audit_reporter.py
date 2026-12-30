"""Unit tests for audit reporter and post-sort verification export functionality."""

import csv
import json
import os

import pytest

from app.core.audit_reporter import (
    MISMATCH_FAIL,
    SKIPPED,
    UNVERIFIED,
    VERIFIED_PASS,
    export_audit_report,
    export_audit_report_csv,
    export_audit_report_json,
    generate_audit_report,
)
from app.core.exceptions import AuditExportError


def test_generate_audit_report_metrics_and_statuses():
    """Test generating audit report with pass, fail, skipped, and unverified records."""
    records = [
        {
            "source_path": "/tmp/a.txt",
            "destination_path": "/tmp/sorted/a.txt",
            "pre_hash": "a1b2c3d4e5f6",
            "post_hash": "a1b2c3d4e5f6",
        },
        {
            "source_path": "/tmp/b.txt",
            "destination_path": "/tmp/sorted/b.txt",
            "pre_hash": "111111111111",
            "post_hash": "222222222222",
        },
        {
            "source_path": "/tmp/c.txt",
            "destination_path": "/tmp/c.txt",
            "pre_hash": "333333333333",
            "post_hash": "333333333333",
            "skipped": True,
        },
        {
            "source_path": "/tmp/d.txt",
            "destination_path": "/tmp/sorted/d.txt",
            "pre_hash": None,
            "post_hash": "444444444444",
        },
    ]

    report = generate_audit_report("/tmp", records)

    assert report["base_dir"] == os.path.normpath("/tmp")
    assert report["total_files"] == 4
    assert report["verified_pass_count"] == 1
    assert report["mismatch_fail_count"] == 1
    assert report["skipped_count"] == 1
    assert report["unverified_count"] == 1

    recs = report["records"]
    assert recs[0]["status"] == VERIFIED_PASS
    assert recs[0]["status_badge"] == "[PASS]"

    assert recs[1]["status"] == MISMATCH_FAIL
    assert recs[1]["status_badge"] == "[FAIL]"

    assert recs[2]["status"] == SKIPPED
    assert recs[2]["status_badge"] == "[SKIPPED]"

    assert recs[3]["status"] == UNVERIFIED
    assert recs[3]["status_badge"] == "[UNVERIFIED]"


def test_unverified_file_hash_pairs():
    """Test classification of records missing pre-hash, post-hash, or both hashes."""
    records = [
        {
            "source_path": "/tmp/no_pre.txt",
            "destination_path": "/tmp/out/no_pre.txt",
            "pre_hash": "",
            "post_hash": "hash_post_only",
        },
        {
            "source_path": "/tmp/no_post.txt",
            "destination_path": "/tmp/out/no_post.txt",
            "pre_hash": "hash_pre_only",
            "post_hash": None,
        },
        {
            "source_path": "/tmp/no_hash.txt",
            "destination_path": "/tmp/out/no_hash.txt",
            "pre_hash": None,
            "post_hash": None,
        },
    ]

    report = generate_audit_report("/tmp", records)
    assert report["total_files"] == 3
    assert report["unverified_count"] == 3
    assert report["verified_pass_count"] == 0
    assert report["mismatch_fail_count"] == 0

    for rec in report["records"]:
        assert rec["status"] == UNVERIFIED
        assert rec["status_badge"] == "[UNVERIFIED]"


def test_export_audit_report_json(tmp_path):
    """Test exporting audit report to an external JSON file."""
    sorted_dir = tmp_path / "sorted"
    sorted_dir.mkdir()
    exports_dir = tmp_path / "exports"
    records = [
        {
            "source_path": str(sorted_dir / "file1.txt"),
            "destination_path": str(sorted_dir / "out" / "file1.txt"),
            "pre_hash": "hash123",
            "post_hash": "hash123",
        }
    ]
    report = generate_audit_report(str(sorted_dir), records)
    out_file = str(exports_dir / "audit_report.json")

    res = export_audit_report_json(report, out_file)
    assert os.path.exists(res)
    assert list(sorted_dir.iterdir()) == []

    with open(res, encoding="utf-8") as f:
        data = json.load(f)

    assert data["total_files"] == 1
    assert data["verified_pass_count"] == 1
    assert data["records"][0]["filename"] == "file1.txt"


def test_export_audit_report_csv(tmp_path):
    """Test exporting audit report to an external CSV file."""
    sorted_dir = tmp_path / "sorted"
    sorted_dir.mkdir()
    exports_dir = tmp_path / "exports"
    records = [
        {
            "source_path": str(sorted_dir / "file2.txt"),
            "destination_path": str(sorted_dir / "out" / "file2.txt"),
            "pre_hash": "hash456",
            "post_hash": "hash456",
        }
    ]
    report = generate_audit_report(str(sorted_dir), records)
    out_file = str(exports_dir / "audit_report.csv")

    res = export_audit_report_csv(report, out_file)
    assert os.path.exists(res)
    assert list(sorted_dir.iterdir()) == []

    with open(res, encoding="utf-8") as f:
        reader = csv.reader(f)
        rows = list(reader)

    assert len(rows) == 2
    assert "Filename" in rows[0]
    assert rows[1][0] == "file2.txt"
    assert rows[1][1] == VERIFIED_PASS


def test_export_audit_report_dispatch(tmp_path):
    """Test export_audit_report generic dispatcher for json and csv."""
    sorted_dir = tmp_path / "sorted"
    sorted_dir.mkdir()
    exports_dir = tmp_path / "exports"
    records = [
        {
            "source_path": str(sorted_dir / "test.txt"),
            "destination_path": str(sorted_dir / "out" / "test.txt"),
            "pre_hash": "abc",
            "post_hash": "abc",
        }
    ]
    report = generate_audit_report(str(sorted_dir), records)

    json_path = export_audit_report(
        report, str(exports_dir / "r.json"), format_type="json"
    )
    assert json_path.endswith(".json") and os.path.exists(json_path)

    csv_path = export_audit_report(
        report, str(exports_dir / "r.csv"), format_type="csv"
    )
    assert csv_path.endswith(".csv") and os.path.exists(csv_path)


def test_export_audit_report_permission_error():
    """Test permission error during export raises AuditExportError."""
    report = generate_audit_report("/invalid", [])
    # Invalid directory path on unix / nonexistent root permission
    invalid_path = (
        "/proc/nonexistent_dir/report.json"
        if os.name != "nt"
        else "Z:\\nonexistent_drive\\report.json"
    )

    with pytest.raises(AuditExportError):
        export_audit_report_json(report, invalid_path)


def test_export_audit_report_path_traversal_and_sorted_folder_prevention(
    tmp_path, monkeypatch
):
    """Test that traversal sequences and writes inside the sorted folder raise AuditExportError while external paths succeed."""
    base_dir = tmp_path / "sorted_base"
    base_dir.mkdir()
    outside_dir = tmp_path / "outside"
    outside_dir.mkdir()

    records = [
        {
            "source_path": str(base_dir / "file.txt"),
            "destination_path": str(base_dir / "out" / "file.txt"),
            "pre_hash": "123",
            "post_hash": "123",
        }
    ]
    report = generate_audit_report(str(base_dir), records)

    # Relative path traversal sequence is rejected
    with pytest.raises(AuditExportError) as exc_info:
        export_audit_report_json(report, "../outside_report.json")
    assert "traversal" in str(exc_info.value).lower()

    # Embedded '..' in an absolute path is rejected
    with pytest.raises(AuditExportError) as exc_info:
        export_audit_report_json(report, f"{outside_dir}/../outside/report.json")
    assert "traversal" in str(exc_info.value).lower()

    # Writing inside the sorted folder (explicit or via CWD) is rejected
    with pytest.raises(AuditExportError) as exc_info:
        export_audit_report_json(report, str(base_dir / "report.json"))
    assert "sorted folder" in str(exc_info.value).lower()

    monkeypatch.chdir(base_dir)
    with pytest.raises(AuditExportError) as exc_info:
        export_audit_report_csv(report, "report.csv")
    assert "sorted folder" in str(exc_info.value).lower()

    # Clean external path outside base_dir succeeds
    outside_file = str(outside_dir / "report.csv")
    written = export_audit_report_csv(report, outside_file)
    assert os.path.exists(written)
    assert list(base_dir.iterdir()) == []


def test_export_audit_report_posix_permissions_0o600(tmp_path):
    """Test exported report files have mode 0o600 permissions on POSIX systems."""
    import stat

    base_dir = tmp_path / "secure_base"
    base_dir.mkdir()
    exports_dir = tmp_path / "secure_exports"
    report = generate_audit_report(str(base_dir), [])

    json_path = export_audit_report_json(report, str(exports_dir / "report.json"))
    csv_path = export_audit_report_csv(report, str(exports_dir / "report.csv"))

    assert os.path.exists(json_path)
    assert os.path.exists(csv_path)

    if os.name != "nt":
        json_mode = stat.S_IMODE(os.stat(json_path).st_mode)
        csv_mode = stat.S_IMODE(os.stat(csv_path).st_mode)
        assert json_mode == 0o600
        assert csv_mode == 0o600


def test_export_audit_report_explicit_base_dir_override(tmp_path):
    """Test that explicit base_dir argument overrides report_data base_dir as the protected sorted folder."""
    base_1 = tmp_path / "base1"
    base_1.mkdir()
    base_2 = tmp_path / "base2"
    base_2.mkdir()

    report = generate_audit_report(str(base_1), [])

    # With explicit base_dir=base_2, writing inside base_2 is blocked while external paths succeed
    with pytest.raises(AuditExportError):
        export_audit_report(
            report,
            str(base_2 / "report.json"),
            format_type="json",
            base_dir=str(base_2),
        )

    out_1 = str(base_1 / "report.json")
    res = export_audit_report(report, out_1, format_type="json", base_dir=str(base_2))
    assert os.path.exists(res)

    # Without overriding base_dir, writing inside report["base_dir"] (base_1) fails
    with pytest.raises(AuditExportError):
        export_audit_report(report, str(base_1 / "other.json"), format_type="json")


def test_build_persisted_failed_audit_report_scrubs_errors_and_dead_letter_preserves_raw_paths(
    tmp_path, monkeypatch
):
    """Persisted failed audit report scrubs errors and dead-letter fields while keeping raw record paths in memory."""
    from app.core import moves as moves_mod
    from app.core.audit_reporter import build_persisted_failed_audit_report
    from tests.synthetic_secrets import make_stripe_key

    fake_home = tmp_path / "jdoe_home"
    sorted_dir = fake_home / "sorted_docs"
    sorted_dir.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(fake_home))

    stripe_secret = make_stripe_key()
    raw_src = str(sorted_dir / "Patient-Jane-Doe-123-45-6789.pdf")
    raw_dst = str(sorted_dir / "Medical" / "Patient-Jane-Doe-123-45-6789.pdf")
    dl_src = str(sorted_dir / "MRN-98765432-jane.doe@clinic.org.pdf")
    dl_dst = str(sorted_dir / "Archive" / "MRN-98765432-jane.doe@clinic.org.pdf")

    pii_reason = (
        f"Permission denied moving {raw_src} for Patient Name: Jane Doe "
        f"email jane.doe@clinic.org phone (555) 234-5678 SSN 123-45-6789 "
        f"token={stripe_secret} MRN: 98765432 DOB: 04/12/1985 "
        f"Diagnosis: Type 2 diabetes mellitus"
    )

    def _fake_get_unresolved(
        *,
        ledger=None,
        db_path=None,
        session_id=None,
        include_dead_letter=False,
        dead_letter_only=False,
    ):
        if dead_letter_only:
            return [
                {
                    "entry_id": "dl-1",
                    "session_id": "sess-1",
                    "source_path": dl_src,
                    "dest_path": dl_dst,
                    "base_dir": str(sorted_dir),
                    "failure_reason": pii_reason,
                    "retry_count": 3,
                    "dead_lettered_at": "2026-05-01T00:00:00Z",
                    "is_dead_letter": True,
                }
            ]
        return [
            {
                "entry_id": "rec-1",
                "session_id": "sess-1",
                "source_path": raw_src,
                "dest_path": raw_dst,
                "base_dir": str(sorted_dir),
                "file_hash": "abc123",
                "failure_reason": pii_reason,
                "retry_count": 1,
                "is_dead_letter": False,
            }
        ]

    monkeypatch.setattr(
        moves_mod, "get_unresolved_failed_entries", _fake_get_unresolved
    )

    report = build_persisted_failed_audit_report(base_dir=str(sorted_dir))
    assert report is not None

    # In-memory record paths remain unredacted so TUI failed-move retry can match raw source_path
    assert report["records"][0]["source_path"] == raw_src
    assert report["records"][0]["destination_path"] == raw_dst
    assert report["base_dir"] == os.path.normpath(str(sorted_dir))

    sensitive_tokens = (
        str(fake_home),
        "jane.doe@clinic.org",
        "234-5678",
        "123-45-6789",
        "Jane Doe",
        "98765432",
        "04/12/1985",
        "diabetes",
        stripe_secret,
    )

    # Record error and dead_letter_items are scrubbed through scrub_diagnostic_text
    err_text = report["records"][0]["error"]
    dl_serialized = json.dumps(report["dead_letter_items"])
    for token in sensitive_tokens:
        assert token not in err_text
        assert token not in dl_serialized
    assert "[REDACTED_EMAIL]" in err_text
    assert "[REDACTED_PHONE]" in err_text
    assert "[REDACTED_SSN]" in err_text
    assert "[REDACTED_PHI]" in err_text
    assert "[REDACTED_SECRET]" in err_text


def test_export_audit_report_json_and_csv_scrub_pii_phi_without_mutating_input(
    tmp_path, monkeypatch
):
    """JSON and CSV audit exports scrub all PII/PHI, secrets, and home paths without mutating in-memory report_data."""
    import copy
    import stat

    from tests.synthetic_secrets import make_github_pat

    fake_home = tmp_path / "jdoe_home"
    sorted_dir = fake_home / "sorted_clinic"
    sorted_dir.mkdir(parents=True)
    exports_dir = tmp_path / "external_exports"
    monkeypatch.setenv("HOME", str(fake_home))

    gh_pat = make_github_pat()
    pii_filename = "MRN-98765432 SSN 123-45-6789 jane.doe@clinic.org.pdf"
    raw_src = str(sorted_dir / pii_filename)
    raw_dst = str(sorted_dir / "Records" / pii_filename)
    pii_error = (
        f"Move failed at {fake_home}/sorted_clinic for Patient Name: Jane Doe "
        f"email jane.doe@clinic.org phone (555) 234-5678 SSN 123-45-6789 "
        f"token={gh_pat} MRN: 98765432 DOB: 04/12/1985 "
        f"Diagnosis: Type 2 diabetes mellitus"
    )

    report = generate_audit_report(
        str(sorted_dir),
        [
            {
                "source_path": raw_src,
                "destination_path": raw_dst,
                "pre_hash": "a1b2c3d4e5f6",
                "post_hash": "",
                "error": pii_error,
            }
        ],
        session_id="sess-pii-1",
    )
    report["dead_letter_items"] = [
        {
            "entry_id": "dl-1",
            "filename": pii_filename,
            "source_path": raw_src,
            "destination_path": raw_dst,
            "error": pii_error,
        }
    ]
    original_snapshot = copy.deepcopy(report)

    # Containment check still uses unredacted base_dir and rejects exports inside sorted_dir
    with pytest.raises(AuditExportError):
        export_audit_report_json(report, str(sorted_dir / "blocked.json"))
    with pytest.raises(AuditExportError):
        export_audit_report_csv(report, str(sorted_dir / "blocked.csv"))

    json_out = export_audit_report_json(report, str(exports_dir / "audit.json"))
    csv_out = export_audit_report_csv(report, str(exports_dir / "audit.csv"))

    # Caller's in-memory report_data is completely unmutated
    assert report == original_snapshot
    assert report["records"][0]["source_path"] == raw_src
    assert report["records"][0]["destination_path"] == raw_dst

    # Exported files preserve 0o600 permissions on POSIX
    if os.name != "nt":
        assert stat.S_IMODE(os.stat(json_out).st_mode) == 0o600
        assert stat.S_IMODE(os.stat(csv_out).st_mode) == 0o600

    json_text = open(json_out, encoding="utf-8").read()
    csv_text = open(csv_out, encoding="utf-8").read()

    for token in (
        str(fake_home),
        "jane.doe@clinic.org",
        "234-5678",
        "123-45-6789",
        "Jane Doe",
        "98765432",
        "04/12/1985",
        "diabetes",
        gh_pat,
    ):
        assert token not in json_text

    for token in (
        str(fake_home),
        "jane.doe@clinic.org",
        "123-45-6789",
        "98765432",
    ):
        assert token not in csv_text

    assert "<USER_HOME>" in json_text
    assert "[REDACTED_EMAIL]" in json_text
    assert "[REDACTED_PHONE]" in json_text
    assert "[REDACTED_SSN]" in json_text
    assert "[REDACTED_PHI]" in json_text
    assert "[REDACTED_SECRET]" in json_text
    assert "<USER_HOME>" in csv_text
    assert "[REDACTED_SSN]" in csv_text
