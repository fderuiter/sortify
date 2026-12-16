"""Shared core diagnostics service for redacted log export and environment doctor checks."""

from __future__ import annotations

import os
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from smart_autosorter.core.path_utils import get_app_dir
from smart_autosorter.core.resilient_file_ops import _set_posix_mode
from smart_autosorter.log_filter import scrub_diagnostic_text

_TAIL_READ_CHUNK_BYTES = 64 * 1024
_TAIL_READ_MAX_BYTES = 4 * 1024 * 1024


def _read_tail_lines(
    log_path: Path,
    max_lines: int,
    *,
    chunk_size: int = _TAIL_READ_CHUNK_BYTES,
    max_bytes: int = _TAIL_READ_MAX_BYTES,
) -> list[str]:
    """Read up to ``max_lines`` trailing lines from ``log_path`` in bounded reverse chunks.

    Seeks to EOF and reads binary chunks backward until ``max_lines + 1`` newline
    bytes are collected, byte offset 0 is reached, or ``max_bytes`` have been read.
    Raw byte chunks are joined in forward order before UTF-8 decoding with
    ``errors="replace"`` so multi-byte characters and CRLF pairs spanning chunk
    boundaries are not corrupted.
    """
    if max_lines <= 0:
        return log_path.read_text(encoding="utf-8", errors="replace").splitlines()

    with log_path.open("rb") as fh:
        fh.seek(0, os.SEEK_END)
        file_size = fh.tell()
        if file_size == 0:
            return []

        pos = file_size
        bytes_read = 0
        newline_count = 0
        target_newlines = max_lines + 1
        chunks: list[bytes] = []

        while pos > 0 and bytes_read < max_bytes and newline_count < target_newlines:
            read_size = min(chunk_size, pos, max_bytes - bytes_read)
            pos -= read_size
            fh.seek(pos)
            chunk = fh.read(read_size)
            if not chunk:
                break
            chunks.append(chunk)
            bytes_read += len(chunk)
            newline_count += chunk.count(b"\n")

    chunks.reverse()
    decoded = b"".join(chunks).decode("utf-8", errors="replace")
    lines = decoded.splitlines()
    if pos > 0 and len(lines) > 1:
        lines = lines[1:]
    return lines[-max_lines:]


@dataclass(frozen=True)
class DiagnosticExportResult:
    """Result metadata returned after writing a scrubbed diagnostic report."""

    output_path: str
    log_loaded: bool
    bytes_written: int


def _scrub_single_value(text: str, *, home_dir: str | None = None) -> str:
    """Scrub a single text value and redact encrypted credential markers."""
    if "enc:" in text:
        return "[REDACTED]"
    scrubbed = scrub_diagnostic_text(text, home_dir=home_dir)
    if "enc:" in scrubbed:
        return "[REDACTED]"
    return scrubbed


def _scrub_multiline_text(text: str, *, home_dir: str | None = None) -> list[str]:
    """Scrub multi-line text while mandatorily excluding lines containing ``enc:``."""
    safe_lines: list[str] = []
    for raw_line in text.splitlines():
        if "enc:" in raw_line:
            continue
        cleaned = scrub_diagnostic_text(raw_line, home_dir=home_dir)
        if "enc:" in cleaned:
            continue
        safe_lines.append(cleaned)
    return safe_lines


def _scrub_structure(value: Any, *, home_dir: str | None = None) -> Any:
    """Recursively scrub strings in nested structures without leaking home paths or ``enc:``."""
    if isinstance(value, str):
        return _scrub_single_value(value, home_dir=home_dir)
    if isinstance(value, Path):
        return _scrub_single_value(str(value), home_dir=home_dir)
    if isinstance(value, dict):
        return {
            str(k): _scrub_structure(v, home_dir=home_dir) for k, v in value.items()
        }
    if isinstance(value, list):
        return [_scrub_structure(item, home_dir=home_dir) for item in value]
    if isinstance(value, tuple):
        return [_scrub_structure(item, home_dir=home_dir) for item in value]
    return value


def build_scrubbed_diagnostics_payload(
    settings: Any = None,
    *,
    report_title: str = "Sortify Diagnostic Report",
    event_title: str | None = None,
    error_summary: str | None = None,
    audit_failure_counts: dict[str, int] | None = None,
    extra_context: dict[str, Any] | None = None,
    log_file: str | Path | None = None,
    max_log_lines: int = 500,
    home_dir: str | None = None,
) -> tuple[str, bool]:
    """Build a redacted diagnostic payload from caller context and ``settings.LOG_FILE``.

    Returns ``(payload_text, log_loaded)``. Every line passes through
    :func:`smart_autosorter.log_filter.scrub_diagnostic_text`, and any line containing
    ``enc:`` is excluded unconditionally.
    """
    ts_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    clean_report_title = _scrub_single_value(
        str(report_title or "Sortify Diagnostic Report"), home_dir=home_dir
    )

    lines: list[str] = [
        clean_report_title,
        f"Generated: {ts_iso}",
    ]

    if event_title is not None:
        clean_event_title = _scrub_single_value(str(event_title), home_dir=home_dir)
        lines.append(f"Title: {clean_event_title}")

    if error_summary is not None:
        summary_lines = _scrub_multiline_text(str(error_summary), home_dir=home_dir)
        if summary_lines:
            lines.append(f"Error: {summary_lines[0]}")
            for extra_line in summary_lines[1:]:
                lines.append(f"  {extra_line}")
        else:
            lines.append("Error: ")

    if audit_failure_counts:
        lines.append("")
        lines.append("--- Audit Failure Summary ---")
        for key, count in audit_failure_counts.items():
            clean_key = _scrub_single_value(str(key), home_dir=home_dir)
            lines.append(f"{clean_key}: {int(count)}")

    if extra_context:
        context_lines: list[str] = []
        for key, raw_val in extra_context.items():
            val_str = str(raw_val)
            if "enc:" in val_str:
                continue
            clean_key = _scrub_single_value(str(key), home_dir=home_dir)
            clean_val = _scrub_single_value(val_str, home_dir=home_dir)
            context_lines.append(f"{clean_key}: {clean_val}")
        if context_lines:
            lines.append("")
            lines.append("--- Context ---")
            lines.extend(context_lines)

    lines.append("")
    lines.append("--- Application Log Excerpt ---")

    log_file_val = (
        log_file
        if log_file is not None
        else (getattr(settings, "LOG_FILE", None) if settings is not None else None)
    )
    log_loaded = False
    if log_file_val:
        try:
            log_path = Path(str(log_file_val))
            if log_path.is_file():
                tail_lines = (
                    _read_tail_lines(log_path, max_log_lines)
                    if max_log_lines > 0
                    else log_path.read_text(
                        encoding="utf-8", errors="replace"
                    ).splitlines()
                )
                for raw_line in tail_lines:
                    if "enc:" in raw_line:
                        continue
                    cleaned_line = scrub_diagnostic_text(raw_line, home_dir=home_dir)
                    if "enc:" in cleaned_line:
                        continue
                    lines.append(cleaned_line)
                log_loaded = True
        except OSError:
            log_loaded = False

    if not log_loaded:
        lines.append("Application log file unavailable or absent on disk.")

    final_lines = [line for line in lines if "enc:" not in line]
    return "\n".join(final_lines) + "\n", log_loaded


def _write_file_0o600(target_path: Path, payload: str) -> str:
    """Write ``payload`` to ``target_path`` with strict ``0o600`` POSIX permissions."""
    fd = os.open(
        str(target_path),
        os.O_WRONLY | os.O_CREAT | os.O_TRUNC,
        0o600,
    )
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(payload)
    _set_posix_mode(str(target_path), 0o600)
    return str(target_path)


def write_secure_diagnostic_file(
    payload: str,
    *,
    output_path: str | Path | None = None,
    app_dir: str | Path | None = None,
) -> str:
    """Write a diagnostic payload with ``0o600`` permissions.

    When ``output_path`` is supplied, writes directly to that path (creating parent
    directories as needed). Otherwise falls back safely across
    ``<app_dir>/exports`` -> ``<app_dir>`` -> system temporary file.
    """
    if output_path is not None:
        explicit_path = Path(output_path).expanduser()
        explicit_path.parent.mkdir(parents=True, exist_ok=True)
        return _write_file_0o600(explicit_path, payload)

    stamp = time.strftime("%Y%m%d-%H%M%S", time.gmtime())
    filename = f"sortify-diagnostics-{stamp}.log"
    candidate_dirs: list[Path] = []

    resolved_app_dir: Path | None = None
    if app_dir is not None:
        resolved_app_dir = Path(app_dir)
    else:
        try:
            resolved_app_dir = Path(get_app_dir())
        except (OSError, ValueError, RuntimeError):
            resolved_app_dir = None

    if resolved_app_dir is not None:
        candidate_dirs.append(resolved_app_dir / "exports")
        candidate_dirs.append(resolved_app_dir)

    for target_dir in candidate_dirs:
        try:
            target_dir.mkdir(parents=True, exist_ok=True)
            return _write_file_0o600(target_dir / filename, payload)
        except OSError:
            continue

    fd, tmp_path = tempfile.mkstemp(prefix="sortify-diagnostics-", suffix=".log")
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(payload)
    _set_posix_mode(tmp_path, 0o600)
    return tmp_path


def export_scrubbed_diagnostics(
    settings: Any = None,
    *,
    output_path: str | Path | None = None,
    app_dir: str | Path | None = None,
    report_title: str = "Sortify Diagnostic Report",
    event_title: str | None = None,
    error_summary: str | None = None,
    audit_failure_counts: dict[str, int] | None = None,
    extra_context: dict[str, Any] | None = None,
    log_file: str | Path | None = None,
    max_log_lines: int = 500,
    home_dir: str | None = None,
) -> DiagnosticExportResult:
    """Build and write a scrubbed ``0o600`` diagnostic report file."""
    payload, log_loaded = build_scrubbed_diagnostics_payload(
        settings=settings,
        report_title=report_title,
        event_title=event_title,
        error_summary=error_summary,
        audit_failure_counts=audit_failure_counts,
        extra_context=extra_context,
        log_file=log_file,
        max_log_lines=max_log_lines,
        home_dir=home_dir,
    )
    written_path = write_secure_diagnostic_file(
        payload,
        output_path=output_path,
        app_dir=app_dir,
    )
    return DiagnosticExportResult(
        output_path=written_path,
        log_loaded=log_loaded,
        bytes_written=len(payload.encode("utf-8")),
    )


def _inspect_file_check(path_value: str | Path | None) -> dict[str, Any]:
    """Inspect existence, readability, and size for a local file path."""
    if not path_value:
        return {
            "path": "",
            "exists": False,
            "readable": False,
            "size_bytes": 0,
            "status": "missing",
        }
    p = Path(str(path_value))
    try:
        exists = p.is_file()
        readable = exists and os.access(p, os.R_OK)
        size_bytes = p.stat().st_size if exists else 0
        status = "ok" if readable else ("error" if exists else "missing")
        return {
            "path": str(p),
            "exists": exists,
            "readable": readable,
            "size_bytes": int(size_bytes),
            "status": status,
        }
    except OSError as exc:
        return {
            "path": str(p),
            "exists": False,
            "readable": False,
            "size_bytes": 0,
            "status": "error",
            "detail": str(exc),
        }


def collect_doctor_report(
    settings: Any = None,
    *,
    home_dir: str | None = None,
) -> dict[str, Any]:
    """Collect local environment health checks with home paths and secrets scrubbed."""
    try:
        resolved_app_dir = Path(get_app_dir())
    except (OSError, ValueError, RuntimeError):
        resolved_app_dir = Path(".")

    log_path = getattr(settings, "LOG_FILE", None) or str(
        resolved_app_dir / "autosorter.log"
    )
    log_check = _inspect_file_check(log_path)

    config_path = getattr(settings, "_filepath", None) or str(
        resolved_app_dir / "settings.json"
    )
    config_check = _inspect_file_check(config_path)
    config_check["ai_consent_granted"] = getattr(settings, "AI_CONSENT_GRANTED", None)
    config_check["proxy_configured"] = bool(
        str(getattr(settings, "PROXY", "") or "").strip()
    )

    primary_db = resolved_app_dir / "sortify.db"
    legacy_db = resolved_app_dir / "autosorter.db"
    db_path = str(
        primary_db if primary_db.is_file() or not legacy_db.is_file() else legacy_db
    )
    db_check = _inspect_file_check(db_path)

    try:
        from smart_autosorter.core.downloader import get_ai_runtime_state

        runtime = get_ai_runtime_state(settings=settings)
        onnx_ready = bool(runtime.get("onnxruntime_available", False))
        verified = bool(runtime.get("verified", False))
        model_check: dict[str, Any] = {
            "status": "ok" if (verified and onnx_ready) else "fallback",
            "ai_state": str(runtime.get("state", "unknown")),
            "badge": str(runtime.get("badge", "")),
            "verified": verified,
            "bundle_status": str(runtime.get("bundle_status", "unknown")),
            "onnxruntime_available": onnx_ready,
            "model_dir": str(runtime.get("model_dir", "")),
            "size_bytes": int(runtime.get("size_bytes", 0) or 0),
            "detail": str(runtime.get("detail", "")),
        }
    except (ImportError, OSError, RuntimeError, ValueError, TypeError) as exc:
        model_check = {
            "status": "error",
            "ai_state": "unavailable",
            "verified": False,
            "onnxruntime_available": False,
            "detail": str(exc),
        }

    checks = {
        "log": log_check,
        "config": config_check,
        "database": db_check,
        "model": model_check,
    }
    has_error = any(c.get("status") == "error" for c in checks.values())
    overall_status = "degraded" if has_error else "ok"

    report: dict[str, Any] = {
        "status": overall_status,
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "checks": checks,
    }
    return _scrub_structure(report, home_dir=home_dir)
