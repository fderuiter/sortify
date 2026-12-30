"""Audit Reporter for post-sort file verification and export operations."""

import contextlib
import csv
import json
import logging
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from app.core.exceptions import AuditExportError
from app.core.path_utils import RunScopedPathResolver
from app.core.recovery_errors import classify_move_error, get_classification_for_code
from app.log_filter import scrub_diagnostic_text

logger = logging.getLogger(__name__)

VERIFIED_PASS = "VERIFIED_PASS"
QUARANTINED = "QUARANTINED"
MISMATCH_FAIL = "MISMATCH_FAIL"
MOVE_FAIL = "MOVE_FAIL"
SKIPPED = "SKIPPED"
UNVERIFIED = "UNVERIFIED"

STATUS_BADGES = {
    VERIFIED_PASS: "[PASS]",
    QUARANTINED: "[QUARANTINED]",
    MISMATCH_FAIL: "[FAIL]",
    MOVE_FAIL: "[MOVE FAIL]",
    SKIPPED: "[SKIPPED]",
    UNVERIFIED: "[UNVERIFIED]",
}


def generate_audit_report(
    base_dir: str,
    move_records: list[dict[str, Any]],
    session_id: str | None = None,
) -> dict[str, Any]:
    """Generate a structured audit report from a collection of move records.

    Args:
        base_dir: Target base directory for the sorting operation.
        move_records: List of dictionaries containing file move information.
            Expected keys per record:
            - source_path (str)
            - destination_path (str)
            - pre_hash (Optional[str])
            - post_hash (Optional[str])
            - status (Optional[str]) - if omitted, computed from pre/post hashes.
            - error / error_message (Optional[str]) - error description for failed items.

    Returns
    -------
        Dict[str, Any]: Complete audit report containing metrics, detailed records, and failed items.
    """
    base_dir = os.path.normpath(base_dir) if base_dir else ""
    path_resolver = (
        RunScopedPathResolver.current() or RunScopedPathResolver(base_dir)
        if base_dir
        else None
    )
    processed_records: list[dict[str, Any]] = []
    failed_items: list[dict[str, Any]] = []

    pass_count = 0
    quarantined_count = 0
    fail_count = 0
    skipped_count = 0
    unverified_count = 0

    for item in move_records:
        src = item.get("source_path") or ""
        dst = item.get("destination_path") or item.get("target_path") or ""
        pre_hash = item.get("pre_hash") or item.get("original_hash")
        post_hash = item.get("post_hash") or item.get("new_hash")
        override_status = item.get("status")
        is_quarantined_item = bool(item.get("quarantined"))
        err_msg = (
            item.get("error")
            or item.get("error_message")
            or item.get("error_description")
            or ""
        )

        if override_status in (
            VERIFIED_PASS,
            QUARANTINED,
            MISMATCH_FAIL,
            MOVE_FAIL,
            SKIPPED,
            UNVERIFIED,
        ):
            status = override_status
        elif err_msg or item.get("move_failed"):
            status = MOVE_FAIL
        elif not dst or src == dst or item.get("skipped"):
            status = SKIPPED
        elif pre_hash and post_hash and pre_hash != post_hash:
            status = MISMATCH_FAIL
        elif is_quarantined_item:
            status = QUARANTINED
        elif pre_hash and post_hash:
            status = VERIFIED_PASS
        else:
            status = UNVERIFIED

        if not err_msg:
            if status == MISMATCH_FAIL:
                err_msg = "Pre-sort and post-sort SHA-256 hash mismatch"
            elif status == MOVE_FAIL:
                err_msg = "File relocation operation failed"

        if status in (MISMATCH_FAIL, MOVE_FAIL):
            fail_count += 1
        elif status == QUARANTINED:
            quarantined_count += 1
        elif status == VERIFIED_PASS:
            pass_count += 1
        elif status == SKIPPED:
            skipped_count += 1
        elif status == UNVERIFIED:
            unverified_count += 1

        rel_src = (
            path_resolver.safe_relpath(src, base_dir).replace("\\", "/")
            if src and path_resolver is not None
            else src
        )
        rel_dst = (
            path_resolver.safe_relpath(dst, base_dir).replace("\\", "/")
            if dst and path_resolver is not None
            else dst
        )
        filename = os.path.basename(dst or src)

        rec: dict[str, Any] = {
            "filename": filename,
            "relative_source": rel_src,
            "relative_destination": rel_dst,
            "source_path": src,
            "destination_path": dst,
            "pre_hash": pre_hash or "",
            "post_hash": post_hash or "",
            "status": status,
            "status_badge": STATUS_BADGES.get(status, f"[{status}]"),
            "error": err_msg,
            "error_description": err_msg,
        }
        if status in (MISMATCH_FAIL, MOVE_FAIL) or err_msg:
            existing_code = item.get("failure_code")
            if isinstance(existing_code, str) and existing_code.strip():
                classification = get_classification_for_code(existing_code)
            else:
                classification = classify_move_error(err_msg)
            rec["failure_code"] = classification.code
            rec["failure_category"] = str(
                item.get("failure_category") or classification.category
            )
            rec["retryable"] = bool(
                item["retryable"]
                if "retryable" in item and item["retryable"] is not None
                else classification.retryable
            )
            rec["remediation"] = str(
                item.get("remediation") or classification.remediation
            )
            raw_steps = item.get("remediation_steps")
            rec["remediation_steps"] = (
                list(raw_steps)
                if isinstance(raw_steps, (list, tuple)) and raw_steps
                else list(classification.remediation_steps)
            )
            rec["retry_count"] = int(item.get("retry_count") or 0)
            rec["dead_lettered_at"] = item.get("dead_lettered_at")
            rec["is_dead_letter"] = bool(
                item.get("is_dead_letter") or rec["dead_lettered_at"] is not None
            )
        for meta_key in ("session_id", "entry_id", "base_dir"):
            meta_val = item.get(meta_key)
            if isinstance(meta_val, str) and meta_val:
                rec[meta_key] = meta_val
        processed_records.append(rec)
        if status in (MISMATCH_FAIL, MOVE_FAIL) or err_msg:
            failed_items.append(rec)

    total_files = len(processed_records)

    report: dict[str, Any] = {
        "base_dir": base_dir,
        "timestamp": datetime.now(UTC).isoformat(),
        "total_files": total_files,
        "verified_pass_count": pass_count,
        "quarantined_count": quarantined_count,
        "mismatch_fail_count": fail_count,
        "skipped_count": skipped_count,
        "unverified_count": unverified_count,
        "records": processed_records,
        "failed_items": failed_items,
    }
    if session_id is not None:
        report["session_id"] = session_id
    return report


def build_persisted_failed_audit_report(
    base_dir: str | None = None,
    *,
    ledger: Any = None,
    db_path: str | None = None,
    session_id: str | None = None,
) -> dict[str, Any] | None:
    """Synthesize an audit report from unresolved failed ``MoveLedger`` entries.

    Parameters
    ----------
    base_dir : str | None, optional
        Preferred base directory for relative path display. Falls back to the
        persisted ledger entry's ``base_dir`` or source parent directory.
    ledger : MoveLedger | None, optional
        Optional active ``MoveLedger`` instance to query.
    db_path : str | None, optional
        Optional explicit SQLite store path when ``ledger`` is omitted.
    session_id : str | None, optional
        Optional session ID filter.

    Returns
    -------
    dict[str, Any] | None
        Audit report dictionary populated with unresolved ``MOVE_FAIL`` records,
        or ``None`` when no unresolved failed entries exist.
    """
    from app.core.moves import get_unresolved_failed_entries

    unresolved = get_unresolved_failed_entries(
        ledger=ledger,
        db_path=db_path,
        session_id=session_id,
        include_dead_letter=False,
    )
    dead_letter_entries = get_unresolved_failed_entries(
        ledger=ledger,
        db_path=db_path,
        session_id=session_id,
        dead_letter_only=True,
    )
    if not unresolved and not dead_letter_entries:
        return None

    records: list[dict[str, Any]] = []
    session_ids: list[str] = []
    fallback_base = ""
    failure_category_counts: dict[str, int] = {}

    for entry in unresolved:
        src = str(entry.get("source_path") or "")
        dst = str(entry.get("dest_path") or "")
        entry_base = str(entry.get("base_dir") or "").strip()
        if not entry_base and src:
            entry_base = os.path.dirname(os.path.abspath(src))
        if entry_base:
            fallback_base = entry_base
        entry_sid = str(entry.get("session_id") or "").strip()
        if entry_sid and entry_sid not in session_ids:
            session_ids.append(entry_sid)
        raw_reason = str(entry.get("failure_reason") or "").strip()
        scrubbed_reason = (
            scrub_diagnostic_text(raw_reason)
            if raw_reason
            else "File relocation operation failed"
        )
        classification = (
            get_classification_for_code(entry.get("failure_code"))
            if entry.get("failure_code")
            else classify_move_error(raw_reason)
        )
        failure_category_counts[classification.category] = (
            failure_category_counts.get(classification.category, 0) + 1
        )
        rec_item: dict[str, Any] = {
            "source_path": src,
            "destination_path": dst,
            "pre_hash": str(entry.get("file_hash") or ""),
            "post_hash": None,
            "status": MOVE_FAIL,
            "error": scrubbed_reason,
            "failure_code": classification.code,
            "failure_category": classification.category,
            "retryable": classification.retryable,
            "remediation": str(entry.get("remediation") or classification.remediation),
            "remediation_steps": list(
                entry.get("remediation_steps") or classification.remediation_steps
            ),
            "retry_count": int(entry.get("retry_count") or 0),
            "dead_lettered_at": entry.get("dead_lettered_at"),
            "is_dead_letter": bool(entry.get("is_dead_letter")),
        }
        if entry_sid:
            rec_item["session_id"] = entry_sid
        entry_id = str(entry.get("entry_id") or "").strip()
        if entry_id:
            rec_item["entry_id"] = entry_id
        if entry_base:
            rec_item["base_dir"] = entry_base
        records.append(rec_item)

    dead_letter_items: list[dict[str, Any]] = []
    for entry in dead_letter_entries:
        src = str(entry.get("source_path") or "")
        dst = str(entry.get("dest_path") or "")
        entry_base = str(entry.get("base_dir") or "").strip()
        if not entry_base and src:
            entry_base = os.path.dirname(os.path.abspath(src))
        if entry_base and not fallback_base:
            fallback_base = entry_base
        entry_sid = str(entry.get("session_id") or "").strip()
        if entry_sid and entry_sid not in session_ids:
            session_ids.append(entry_sid)
        raw_reason = str(entry.get("failure_reason") or "").strip()
        scrubbed_reason = (
            scrub_diagnostic_text(raw_reason)
            if raw_reason
            else "File relocation operation failed"
        )
        classification = (
            get_classification_for_code(entry.get("failure_code"))
            if entry.get("failure_code")
            else classify_move_error(raw_reason)
        )
        raw_remediation = str(entry.get("remediation") or classification.remediation)
        raw_steps = list(
            entry.get("remediation_steps") or classification.remediation_steps
        )
        dead_letter_items.append(
            {
                "entry_id": str(entry.get("entry_id") or ""),
                "session_id": entry_sid,
                "filename": (
                    scrub_diagnostic_text(os.path.basename(dst or src))
                    if (dst or src)
                    else ""
                ),
                "source_path": scrub_diagnostic_text(src) if src else "",
                "destination_path": scrub_diagnostic_text(dst) if dst else "",
                "error": scrubbed_reason,
                "failure_code": classification.code,
                "failure_category": classification.category,
                "retryable": classification.retryable,
                "remediation": scrub_diagnostic_text(raw_remediation),
                "remediation_steps": [
                    scrub_diagnostic_text(str(step)) for step in raw_steps
                ],
                "retry_count": int(entry.get("retry_count") or 0),
                "dead_lettered_at": entry.get("dead_lettered_at"),
                "is_dead_letter": True,
            }
        )

    effective_base = (base_dir or "").strip() or fallback_base
    effective_sid = session_id or (session_ids[0] if len(session_ids) == 1 else None)
    report = generate_audit_report(
        effective_base,
        records,
        session_id=effective_sid,
    )
    report["persisted_ledger"] = True
    report["dead_letter_count"] = len(dead_letter_items)
    report["dead_letter_items"] = dead_letter_items
    report["failure_category_counts"] = failure_category_counts
    return report


def resolve_audit_report(
    audit_report: dict[str, Any] | None,
    base_dir: str | None,
    plan: Any,
    session_id: str | None = None,
) -> dict[str, Any] | None:
    """Return ``audit_report`` or synthesize an audit report from ``plan`` moves.

    Parameters
    ----------
    audit_report : dict[str, Any] | None
        Existing post-sort audit report dictionary, if already generated.
    base_dir : str | None
        Target base directory for resolving planned move paths.
    plan : Any
        Sorting plan dictionary or contract model used when ``audit_report`` is empty.
    session_id : str | None, optional
        Sort session identifier to preserve on the resolved report.

    Returns
    -------
    dict[str, Any] | None
        Existing or synthesized audit report dictionary, or ``None`` when unavailable.
    """
    if audit_report:
        if session_id and not audit_report.get("session_id"):
            audit_report = dict(audit_report)
            audit_report["session_id"] = session_id
        return audit_report
    if not plan:
        return None
    from app.core.verifier import VerificationEngine

    effective_base = base_dir or "."
    moves = VerificationEngine.get_moves(effective_base, plan)
    records = [{"source_path": src, "destination_path": dst} for _, src, dst in moves]
    return generate_audit_report(effective_base, records, session_id=session_id)


def _validate_and_resolve_export_path(
    output_path: str,
    base_dir: str | None = None,
    report_data: dict[str, Any] | None = None,
) -> str:
    """Validate export output path, blocking traversal sequences and writes inside the sorted folder.

    Args:
        output_path: Proposed export file path (relative or absolute).
        base_dir: Active sorted folder boundary (exports inside this folder are blocked).
        report_data: Audit report dictionary containing fallback 'base_dir'.

    Returns
    -------
        str: Absolute resolved target file path.

    Raises
    ------
        AuditExportError: If target path is empty, contains directory traversal, or writes inside the sorted folder.
    """
    if not output_path or not str(output_path).strip():
        raise AuditExportError("Export output path cannot be empty.")

    raw_path_str = str(output_path).strip()
    normalized_sep = raw_path_str.replace("\\", "/")
    if ".." in Path(raw_path_str).parts or ".." in Path(normalized_sep).parts:
        msg = (
            f"Export target path '{output_path}' contains invalid directory traversal "
            "sequences"
        )
        logger.error(msg)
        raise AuditExportError(msg)

    expanded = os.path.expanduser(raw_path_str)
    if os.path.isabs(expanded):
        resolved_target = Path(expanded).resolve()
    else:
        resolved_cwd = Path.cwd().resolve()
        resolved_target = (resolved_cwd / expanded).resolve()

    target_base: str | None = None
    if base_dir and str(base_dir).strip():
        target_base = str(base_dir).strip()
    elif report_data and isinstance(report_data, dict):
        rep_base = report_data.get("base_dir")
        if rep_base and str(rep_base).strip():
            target_base = str(rep_base).strip()

    if target_base:
        resolved_base = Path(os.path.expanduser(target_base)).resolve()
        if resolved_target == resolved_base or resolved_target.is_relative_to(
            resolved_base
        ):
            msg = (
                f"Export target path '{output_path}' resolves inside sorted folder "
                f"'{resolved_base}'. Choose an external path outside the sorted folder."
            )
            logger.error(msg)
            raise AuditExportError(msg)

    return str(resolved_target)


def _open_secure_export_file(
    abs_path: str, mode: str = "w", newline: str | None = None
):
    """Open an export report file with mode 0o600 permissions.

    Args:
        abs_path: Resolved absolute file path.
        mode: Text open mode ("w").
        newline: Line ending configuration.

    Returns
    -------
        TextIO stream handle.

    Raises
    ------
        AuditExportError: If directory creation or file opening fails.
    """
    out_dir = os.path.dirname(abs_path)

    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
    if hasattr(os, "O_BINARY"):
        flags |= os.O_BINARY

    try:
        if out_dir:
            os.makedirs(out_dir, exist_ok=True)
        fd = os.open(abs_path, flags, 0o600)
        if os.name != "nt":
            with contextlib.suppress(OSError):
                os.chmod(fd, 0o600)
        return open(
            fd,
            mode=mode,
            encoding="utf-8",
            newline=newline,
            closefd=True,
        )
    except (OSError, PermissionError) as err:
        msg = f"Failed to create secure export file at {abs_path}: {err}"
        logger.error(msg)
        raise AuditExportError(msg) from err


def _sanitize_export_value(value: Any) -> Any:
    """Recursively scrub all string fields on a deep copy for external audit export."""
    if isinstance(value, str):
        return scrub_diagnostic_text(value)
    if isinstance(value, Path):
        return scrub_diagnostic_text(str(value))
    if isinstance(value, dict):
        return {k: _sanitize_export_value(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_sanitize_export_value(item) for item in value]
    if isinstance(value, tuple):
        return tuple(_sanitize_export_value(item) for item in value)
    return value


def export_audit_report_json(
    report_data: dict[str, Any],
    output_path: str,
    base_dir: str | None = None,
) -> str:
    """Export audit report to a structured JSON file on disk.

    Args:
        report_data: Audit report dictionary generated by generate_audit_report.
        output_path: Target output file path.
        base_dir: Optional base directory boundary for containment validation.

    Returns
    -------
        str: Absolute path of created JSON file.

    Raises
    ------
        AuditExportError: If file writing or permission checks fail.
    """
    abs_path = _validate_and_resolve_export_path(
        output_path, base_dir=base_dir, report_data=report_data
    )
    sanitized_report = _sanitize_export_value(report_data)
    try:
        with _open_secure_export_file(abs_path, "w") as f:
            json.dump(sanitized_report, f, indent=2, ensure_ascii=False)
        logger.info(f"Audit report successfully exported to JSON: {abs_path}")
        return abs_path
    except AuditExportError:
        raise
    except (OSError, PermissionError) as err:
        msg = f"Failed to export audit report to JSON at {abs_path}: {err}"
        logger.error(msg)
        raise AuditExportError(msg) from err


def export_audit_report_csv(
    report_data: dict[str, Any],
    output_path: str,
    base_dir: str | None = None,
) -> str:
    """Export audit report to a structured CSV file on disk.

    Args:
        report_data: Audit report dictionary generated by generate_audit_report.
        output_path: Target output file path.
        base_dir: Optional base directory boundary for containment validation.

    Returns
    -------
        str: Absolute path of created CSV file.

    Raises
    ------
        AuditExportError: If file writing or permission checks fail.
    """
    abs_path = _validate_and_resolve_export_path(
        output_path, base_dir=base_dir, report_data=report_data
    )
    sanitized_report = _sanitize_export_value(report_data)
    try:
        records = sanitized_report.get("records", [])
        fieldnames = [
            "Filename",
            "Status",
            "Status Badge",
            "Pre-Sort SHA-256",
            "Post-Sort SHA-256",
            "Relative Source",
            "Relative Destination",
            "Source Path",
            "Destination Path",
        ]
        with _open_secure_export_file(abs_path, "w", newline="") as f:
            writer = csv.writer(f)
            writer.writerow(fieldnames)
            for rec in records:
                writer.writerow(
                    [
                        rec.get("filename", ""),
                        rec.get("status", ""),
                        rec.get("status_badge", ""),
                        rec.get("pre_hash", ""),
                        rec.get("post_hash", ""),
                        rec.get("relative_source", ""),
                        rec.get("relative_destination", ""),
                        rec.get("source_path", ""),
                        rec.get("destination_path", ""),
                    ]
                )
        logger.info(f"Audit report successfully exported to CSV: {abs_path}")
        return abs_path
    except AuditExportError:
        raise
    except (OSError, PermissionError) as err:
        msg = f"Failed to export audit report to CSV at {abs_path}: {err}"
        logger.error(msg)
        raise AuditExportError(msg) from err


def export_audit_report(
    report_data: dict[str, Any],
    output_path: str,
    format_type: str = "json",
    base_dir: str | None = None,
) -> str:
    """Export audit report to disk in specified format ('json' or 'csv').

    Args:
        report_data: Audit report dictionary.
        output_path: Destination file path.
        format_type: Format identifier ('json' or 'csv').
        base_dir: Optional base directory boundary for containment validation.

    Returns
    -------
        str: Absolute path of exported report file.
    """
    fmt = format_type.strip().lower()
    if fmt == "csv":
        return export_audit_report_csv(report_data, output_path, base_dir=base_dir)
    return export_audit_report_json(report_data, output_path, base_dir=base_dir)
