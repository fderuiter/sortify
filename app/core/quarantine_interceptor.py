"""Event-driven compliance interceptor service with quarantine staging and async pipeline."""

import contextlib
import logging
import os
import re
import shutil
import stat
import sys
import time
import unicodedata
import uuid
from collections.abc import Callable, Sequence
from typing import Any

from app.core.analyzer_strategies import redact_sensitive_text
from app.core.crypto import zero_vector_buffer
from app.core.db import Database
from app.core.db_conn import DB_ERRORS
from app.core.domain_contracts import QuarantineRecordModel, validate_quarantine_record
from app.core.exceptions import ArchiveSafetyError
from app.core.extractor import ExtractionResult, ExtractionStatus, extract_file_text
from app.core.forensic_scanner import ForensicScanner
from app.core.mover import get_safe_path, is_subpath_or_equal, overwrite_backup_dir
from app.core.path_utils import safe_relpath, validate_target_path
from app.core.policy_engine import PolicyEngine, validate_safe_regex
from app.core.resilient_file_ops import (
    _set_posix_mode,
    atomic_quarantine_relocation,
    resilient_file_hash,
    resilient_move,
    resilient_remove,
    send_to_os_trash,
)
from app.core.text_utils import (
    CLINICAL_PII_PATTERN as CLINICAL_PII_PATTERN,
)
from app.core.text_utils import (
    CREDIT_CARD_PATTERN as CREDIT_CARD_PATTERN,
)
from app.core.text_utils import (
    EMAIL_PATTERN as EMAIL_PATTERN,
)
from app.core.text_utils import (
    INLINE_SECRET_ASSIGNMENT_PATTERN as INLINE_SECRET_ASSIGNMENT_PATTERN,
)
from app.core.text_utils import (
    MEDICAL_ID_PATTERN as MEDICAL_ID_PATTERN,
)
from app.core.text_utils import (
    PATIENT_SUBJECT_ID_PATTERN as PATIENT_SUBJECT_ID_PATTERN,
)
from app.core.text_utils import (
    PHONE_PATTERN as PHONE_PATTERN,
)
from app.core.text_utils import (
    SSN_PATTERN as SSN_PATTERN,
)
from app.core.text_utils import (
    scrub_pii_and_phi,
)

logger = logging.getLogger(__name__)


def _is_content_approved_for_release(
    db: Any,
    base_dir: str = "",
    file_hash: str | None = None,
    file_path: str | None = None,
) -> bool:
    """Return True if an unchanged file's SHA-256 hash has an approved user release exemption."""
    if db is None:
        return False

    target_hash = file_hash
    if not target_hash and file_path and os.path.exists(file_path):
        try:
            target_hash = resilient_file_hash(file_path)
        except (OSError, ValueError) as exc:
            logger.debug(
                "Could not compute release-approval hash for '%s': %s", file_path, exc
            )
            return False

    if not target_hash:
        return False

    if isinstance(db, Database):
        try:
            return db._has_approved_release_hash(target_hash)
        except (*DB_ERRORS, OSError, ValueError, RuntimeError, AttributeError) as exc:
            logger.debug("Could not query release-approval records: %s", exc)
            return False

    records: list[dict[str, Any]] = []
    try:
        if hasattr(db, "get_all_quarantine_records"):
            records = db.get_all_quarantine_records() or []
        elif hasattr(db, "get_quarantine_records_by_base_dir"):
            records = (
                db.get_quarantine_records_by_base_dir(base_dir, status="RELEASED") or []
            )
    except (*DB_ERRORS, OSError, ValueError, RuntimeError, AttributeError) as exc:
        logger.debug("Could not query release-approval records: %s", exc)
        return False

    for rec in records:
        if not isinstance(rec, dict):
            continue
        if (rec.get("status") or "").upper() != "RELEASED":
            continue
        if (rec.get("policy_action") or "").lower() != "release":
            continue

        if rec.get("file_hash") == target_hash:
            return True

        audit_log = rec.get("audit_log") or []
        if isinstance(audit_log, list):
            for entry in audit_log:
                if (
                    isinstance(entry, dict)
                    and entry.get("approved_file_hash") == target_hash
                ):
                    return True

    return False


def _extract_original_mode(record: dict[str, Any] | None) -> int | None:
    """Return the pre-staging POSIX mode captured in a quarantine record's audit log, if any."""
    if not isinstance(record, dict):
        return None
    audit_log = record.get("audit_log")
    if not isinstance(audit_log, list):
        return None
    for entry in audit_log:
        if isinstance(entry, dict) and entry.get("original_mode") is not None:
            try:
                return int(entry["original_mode"]) & 0o7777
            except (TypeError, ValueError):
                continue
    return None


def _restore_released_posix_mode(
    path: str | None, record: dict[str, Any] | None = None
) -> None:
    """Restore pre-staging POSIX permissions (or default 0o644) when releasing/restoring a file."""
    if sys.platform == "win32" or not path or not os.path.isfile(path):
        return
    orig_mode = _extract_original_mode(record)
    if orig_mode is not None:
        _set_posix_mode(path, orig_mode)
        return
    try:
        current_mode = stat.S_IMODE(os.stat(path).st_mode)
    except OSError:
        return
    if current_mode == 0o600:
        _set_posix_mode(path, 0o644)


def _resolve_staged_path(
    raw_staged_path: str | None, effective_base: str
) -> str | None:
    """Resolve a quarantine record's staged filepath against ``effective_base``."""
    if not raw_staged_path:
        return raw_staged_path
    if not os.path.isabs(raw_staged_path):
        candidate_staged = os.path.normpath(
            os.path.join(effective_base, raw_staged_path)
        )
        if os.path.exists(candidate_staged) or not os.path.exists(raw_staged_path):
            return candidate_staged
        return raw_staged_path
    return os.path.abspath(raw_staged_path)


_REDACTABLE_TEXT_EXTENSIONS = frozenset(
    {
        ".txt",
        ".md",
        ".csv",
        ".tsv",
        ".json",
        ".log",
        ".xml",
        ".yaml",
        ".yml",
        ".ini",
        ".cfg",
        ".conf",
        ".html",
        ".htm",
        ".rst",
    }
)
_REDACTABLE_OFFICE_EXTENSIONS = frozenset({".docx", ".xlsx"})


def _is_redactable_extension(file_path: str) -> bool:
    """Return True when file_path has a plain-text or supported OOXML extension."""
    ext = os.path.splitext(str(file_path or ""))[1].lower()
    return ext in _REDACTABLE_TEXT_EXTENSIONS or ext in _REDACTABLE_OFFICE_EXTENSIONS


def scrub_pii_from_text(text: Any) -> str:
    """Scrub PII, sensitive keywords, and cryptographic tokens from document text."""
    if not text:
        return ""

    text_str = str(text)

    # Standard prompt extract redaction
    redacted = redact_sensitive_text(text_str)

    # Shared PII, clinical PHI, inline secret, and centralized secret pattern redaction
    return scrub_pii_and_phi(redacted, clinical_placeholder="[REDACTED_PII]")


def _redaction_hold_details(
    extra_regex: str | None, *, case_sensitive: bool = False
) -> str:
    """Return an audit detail message explaining why a redact action fell back to quarantine."""
    if extra_regex:
        try:
            validate_safe_regex(extra_regex, case_sensitive=bool(case_sensitive))
        except ValueError:
            return (
                "Custom redaction regex failed safety or syntax validation; "
                "held intact in quarantine for manual review"
            )
    return (
        "Binary or PDF container cannot be safely text-redacted in place; "
        "held intact in quarantine for manual review"
    )


def _redact_document_to_path(
    src_path: str,
    out_path: str,
    extra_regex: str | None = None,
    case_sensitive: bool = False,
) -> tuple[bool, str]:
    """Scrub sensitive content from supported text, .docx, and .xlsx files into out_path.

    Returns ``(True, scrubbed_text)`` when the container format is supported and
    valid, or ``(False, "")`` when ``src_path`` is a ``.pdf`` or other binary
    format (or when ``extra_regex`` fails ``validate_safe_regex`` validation) so
    the file is held intact in quarantine rather than released unredacted.
    Filesystem ``OSError`` failures during reading or writing propagate to the caller.
    """
    ext = os.path.splitext(str(src_path or ""))[1].lower()
    compiled_extra: re.Pattern[str] | None = None
    if extra_regex:
        try:
            compiled_extra = validate_safe_regex(
                extra_regex, case_sensitive=bool(case_sensitive)
            )
        except ValueError:
            logger.warning(
                "Custom redaction policy regex failed safety/syntax validation; "
                "holding file intact in quarantine."
            )
            return False, ""

    def _scrub_val(raw: str) -> str:
        res = scrub_pii_from_text(raw)
        if compiled_extra is not None:
            res = compiled_extra.sub("[REDACTED_POLICY]", res)
        return res

    if ext in _REDACTABLE_TEXT_EXTENSIONS:
        try:
            with open(src_path, encoding="utf-8") as fh:
                raw_text = fh.read()
        except UnicodeDecodeError:
            return False, ""
        scrubbed_text = _scrub_val(raw_text)
        out_dir = os.path.dirname(os.path.abspath(out_path))
        if out_dir:
            os.makedirs(out_dir, exist_ok=True)
        with open(out_path, "w", encoding="utf-8") as fh:
            fh.write(scrubbed_text)
        _set_posix_mode(out_path, 0o600)
        return True, scrubbed_text

    if ext == ".docx":
        import zipfile

        import docx
        from docx.opc.exceptions import PackageNotFoundError

        try:
            doc = docx.Document(src_path)
        except (PackageNotFoundError, zipfile.BadZipFile, KeyError, ValueError):
            return False, ""

        collected_chunks: list[str] = []

        def _scrub_paragraph(para: Any) -> None:
            runs = list(getattr(para, "runs", []) or [])
            for run in runs:
                if run.text:
                    run.text = _scrub_val(run.text)
            full_after = para.text or ""
            scrubbed_full = _scrub_val(full_after)
            if scrubbed_full != full_after:
                if runs:
                    runs[0].text = scrubbed_full
                    for extra_run in runs[1:]:
                        extra_run.text = ""
                else:
                    para.text = scrubbed_full
            if para.text:
                collected_chunks.append(para.text)

        def _scrub_table(table: Any) -> None:
            for row in table.rows:
                for cell in row.cells:
                    for para in cell.paragraphs:
                        _scrub_paragraph(para)
                    for nested in cell.tables:
                        _scrub_table(nested)

        for para in doc.paragraphs:
            _scrub_paragraph(para)
        for tbl in doc.tables:
            _scrub_table(tbl)
        for section in doc.sections:
            for container in (
                section.header,
                section.footer,
                section.first_page_header,
                section.first_page_footer,
                section.even_page_header,
                section.even_page_footer,
            ):
                if container is not None:
                    for para in container.paragraphs:
                        _scrub_paragraph(para)
                    for tbl in container.tables:
                        _scrub_table(tbl)

        core_props = getattr(doc, "core_properties", None)
        if core_props is not None:
            for prop_name in ("author", "comments", "subject", "title", "keywords"):
                val = getattr(core_props, prop_name, None)
                if isinstance(val, str) and val:
                    setattr(core_props, prop_name, _scrub_val(val))

        out_dir = os.path.dirname(os.path.abspath(out_path))
        if out_dir:
            os.makedirs(out_dir, exist_ok=True)
        doc.save(out_path)
        _set_posix_mode(out_path, 0o600)
        return True, "\n".join(collected_chunks)

    if ext == ".xlsx":
        import zipfile

        import openpyxl

        try:
            wb = openpyxl.load_workbook(src_path)
        except (zipfile.BadZipFile, KeyError, ValueError):
            return False, ""

        xlsx_chunks: list[str] = []
        for sheet in wb.worksheets:
            for row in sheet.iter_rows():
                for cell in row:
                    if isinstance(cell.value, str) and cell.value:
                        scrubbed_cell = _scrub_val(cell.value)
                        if scrubbed_cell != cell.value:
                            cell.value = scrubbed_cell
                        xlsx_chunks.append(str(cell.value))
                    if (
                        cell.comment
                        and isinstance(cell.comment.text, str)
                        and cell.comment.text
                    ):
                        cell.comment.text = _scrub_val(cell.comment.text)
                        xlsx_chunks.append(cell.comment.text)

        props = getattr(wb, "properties", None)
        if props is not None:
            for prop_name in ("creator", "description", "subject", "title", "keywords"):
                val = getattr(props, prop_name, None)
                if isinstance(val, str) and val:
                    setattr(props, prop_name, _scrub_val(val))

        out_dir = os.path.dirname(os.path.abspath(out_path))
        if out_dir:
            os.makedirs(out_dir, exist_ok=True)
        wb.save(out_path)
        wb.close()
        _set_posix_mode(out_path, 0o600)
        return True, "\n".join(xlsx_chunks)

    return False, ""


class QuarantineInterceptorService:
    """Asynchronous compliance interceptor service that isolates incoming files in quarantine staging.

    Executes deep forensic checks, PII redaction, and policy lifecycle actions off the main thread.
    """

    def __init__(
        self,
        db: Database,
        policies: list[dict[str, Any]] | None = None,
        worker_timeout: float = 300.0,
        jev_classifier: Any | None = None,
        auto_quarantine_ratings: list[str] | None = None,
        runtime_settings: Any | None = None,
        sensitivity_evaluator: Any | None = None,
    ):
        self.db = db
        self._policies_explicit = policies is not None
        self.policies = PolicyEngine.sort_policies(policies)
        self.worker_timeout = worker_timeout
        self._runtime_settings = runtime_settings
        self.forensic_scanner = ForensicScanner()
        self.dlq_records: list[dict[str, Any]] = []
        if jev_classifier is not None:
            self.jev_classifier = jev_classifier
        else:
            try:
                from app.core.jev_classifier import JevClassifierEngine

                self.jev_classifier = JevClassifierEngine()
            except Exception:
                logger.warning(
                    "Jev classifier unavailable; sensitivity pre-classification disabled",
                    exc_info=True,
                )
                self.jev_classifier = None

        if sensitivity_evaluator is not None:
            self.sensitivity_evaluator = sensitivity_evaluator
        else:
            try:
                from app.core.model_registry import SharedModelRegistry

                self.sensitivity_evaluator = (
                    SharedModelRegistry.get_instance().get_sensitivity_evaluator()
                )
            except (ImportError, RuntimeError, OSError, ValueError):
                try:
                    from app.core.sensitivity_evaluator import SensitivityEvaluator

                    self.sensitivity_evaluator = SensitivityEvaluator()
                except (ImportError, RuntimeError, OSError, ValueError):
                    logger.warning(
                        "SensitivityEvaluator unavailable; Phase 0 sensitivity hold disabled",
                        exc_info=True,
                    )
                    self.sensitivity_evaluator = None

        if auto_quarantine_ratings is not None:
            self.auto_quarantine_ratings = [r.upper() for r in auto_quarantine_ratings]
        elif runtime_settings and hasattr(runtime_settings, "AUTO_QUARANTINE_RATINGS"):
            self.auto_quarantine_ratings = [
                r.upper()
                for r in getattr(runtime_settings, "AUTO_QUARANTINE_RATINGS", [])
            ]
        else:
            self.auto_quarantine_ratings = []

    def resolve_safe_target_dir(
        self,
        base_dir: str,
        target_subfolder: str | None,
        default_subfolder: str = "",
    ) -> str:
        """Validate target subfolder and ensure containment within base_dir boundaries.

        Args:
            base_dir: The base parent directory path acting as the boundary.
            target_subfolder: Optional relative subfolder path requested for output.
            default_subfolder: Default relative subfolder path to fall back on if target_subfolder
                is invalid or escapes the base_dir boundary.

        Returns
        -------
            Normalized absolute or relative safe destination directory path strictly contained
            within base_dir.

        Notes
        -----
            If target_subfolder fails validation (e.g. contains illegal OS characters, absolute path
            roots, or directory traversal segments like '..') or escapes base_dir, this function logs
            a security warning and safely returns the fallback directory.
        """
        fallback_dir = os.path.normpath(
            os.path.join(base_dir, default_subfolder) if default_subfolder else base_dir
        )

        if not target_subfolder or not target_subfolder.strip():
            return fallback_dir

        try:
            validate_target_path(target_subfolder)
        except Exception as e:
            logger.warning(
                f"Security warning: Target subfolder '{target_subfolder}' failed validation ({e}). "
                f"Falling back to default directory '{fallback_dir}'.",
                exc_info=True,
            )
            return fallback_dir

        candidate_dir = os.path.normpath(os.path.join(base_dir, target_subfolder))

        try:
            if not is_subpath_or_equal(candidate_dir, base_dir):
                logger.warning(
                    f"Security warning: Target directory '{candidate_dir}' escapes base directory '{base_dir}'. "
                    f"Falling back to default directory '{fallback_dir}'."
                )
                return fallback_dir
        except Exception as e:
            logger.warning(
                f"Security warning: Error checking boundary containment for '{candidate_dir}' ({e}). "
                f"Falling back to default directory '{fallback_dir}'.",
                exc_info=True,
            )
            return fallback_dir

        return candidate_dir

    def _resolve_runtime_settings_for_base_dir(self, base_dir: str) -> Any:
        """Resolve folder-scoped runtime settings for ``base_dir`` when available."""
        if self._runtime_settings is None or not base_dir:
            return self._runtime_settings
        try:
            from app.config import resolve_scoped_settings

            return resolve_scoped_settings(self._runtime_settings, base_dir)
        except (AttributeError, TypeError, ValueError, OSError):
            return self._runtime_settings

    def _resolve_policies_for_base_dir(self, base_dir: str) -> list[dict[str, Any]]:
        """Resolve active policies for ``base_dir``, honoring folder-scoped rules."""
        if self._policies_explicit:
            return self.policies
        scoped = self._resolve_runtime_settings_for_base_dir(base_dir)
        if scoped is not None:
            scoped_policies = getattr(scoped, "POLICIES", None)
            if scoped_policies is not None:
                return PolicyEngine.sort_policies(scoped_policies)
        return self.policies

    def _resolve_conflict_policy(
        self, conflict_policy: str | None, base_dir: str
    ) -> str:
        """Resolve effective conflict policy from explicit argument or scoped runtime settings."""
        raw = conflict_policy
        if not raw:
            scoped = self._resolve_runtime_settings_for_base_dir(base_dir)
            raw = (
                getattr(scoped, "CONFLICT_POLICY", None) if scoped is not None else None
            )
        normalized = str(raw or "rename").strip().lower()
        if normalized not in ("rename", "skip", "overwrite"):
            raise ValueError(
                f"Invalid conflict policy: '{conflict_policy}'. Expected 'rename', 'skip', or 'overwrite'."
            )
        return normalized

    @staticmethod
    def _resolve_release_candidate_path(
        effective_base: str, orig_rel: str, dest_dir: str | None
    ) -> tuple[str, str]:
        """Compute ``(target_parent, candidate_dest)``, preserving relative subfolders on default release."""
        preserve_subpath = (not dest_dir) or (
            os.path.normcase(os.path.abspath(dest_dir))
            == os.path.normcase(effective_base)
        )
        if preserve_subpath:
            if os.path.isabs(orig_rel):
                if is_subpath_or_equal(orig_rel, effective_base):
                    rel_candidate = safe_relpath(orig_rel, effective_base)
                else:
                    rel_candidate = os.path.basename(orig_rel)
            else:
                rel_candidate = orig_rel
            norm_rel = str(rel_candidate).replace("\\", "/").lstrip("/")
            if norm_rel and norm_rel != ".":
                cand = os.path.normpath(os.path.join(effective_base, norm_rel))
                if is_subpath_or_equal(cand, effective_base) and os.path.normcase(
                    cand
                ) != os.path.normcase(effective_base):
                    return os.path.dirname(cand), cand
            return effective_base, os.path.join(
                effective_base, os.path.basename(orig_rel)
            )

        target_parent = os.path.abspath(dest_dir)
        return target_parent, os.path.join(target_parent, os.path.basename(orig_rel))

    @staticmethod
    def _relocate_with_conflict_policy(
        *,
        job_id: str,
        staged_path: str,
        candidate_dest: str,
        target_parent: str,
        effective_base: str,
        conflict_policy: str,
        on_relocated: Callable[[str], None],
    ) -> str:
        """Relocate ``staged_path`` applying ``conflict_policy`` with atomic backup rollback."""
        displaced_backup: str | None = None
        dest_file_path = candidate_dest

        if os.path.lexists(candidate_dest):
            if conflict_policy == "skip":
                err_msg = (
                    f"Destination file already exists: '{candidate_dest}' "
                    f"(conflict policy: 'skip')"
                )
                raise FileExistsError(err_msg)
            elif conflict_policy == "rename":
                safe_dest = get_safe_path(
                    target_parent, os.path.basename(candidate_dest), staged_path
                )
                dest_file_path = unicodedata.normalize("NFC", safe_dest)
            elif conflict_policy == "overwrite":
                backup_dir = overwrite_backup_dir(effective_base, job_id)
                try:
                    rel_p = safe_relpath(candidate_dest, effective_base)
                    if rel_p.startswith("..") or os.path.isabs(rel_p):
                        rel_p = os.path.basename(candidate_dest)
                except (ValueError, OSError):
                    rel_p = os.path.basename(candidate_dest)
                backup_file_path = os.path.join(backup_dir, rel_p)
                os.makedirs(os.path.dirname(backup_file_path), exist_ok=True)
                if os.path.lexists(backup_file_path):
                    backup_file_path = get_safe_path(
                        os.path.dirname(backup_file_path),
                        os.path.basename(backup_file_path),
                    )
                displaced_backup = resilient_move(candidate_dest, backup_file_path)
                dest_file_path = candidate_dest

        try:
            with atomic_quarantine_relocation(
                staged_path, dest_file_path
            ) as actual_dest:
                on_relocated(actual_dest)
        except Exception:
            if (
                displaced_backup
                and os.path.lexists(displaced_backup)
                and dest_file_path
                and not os.path.lexists(dest_file_path)
            ):
                with contextlib.suppress(OSError, RuntimeError, ValueError):
                    resilient_move(displaced_backup, dest_file_path)
            raise

        return actual_dest

    def _route_job_to_dlq(
        self,
        job_id: str,
        error_message: str,
        audit_details: str,
        *,
        ensure_inspection: Callable[[], None] | None = None,
        suppress_ensure_errors: bool = False,
    ) -> QuarantineRecordModel:
        """Transition a failed quarantine job to ``MANUAL_REVIEW_REQUIRED`` and track it in DLQ."""
        if ensure_inspection is not None:
            if suppress_ensure_errors:
                with contextlib.suppress(
                    OSError, RuntimeError, ValueError, TypeError, KeyError, *DB_ERRORS
                ):
                    ensure_inspection()
            else:
                ensure_inspection()
        self.db.update_quarantine_status(
            job_id=job_id,
            status="MANUAL_REVIEW_REQUIRED",
            error_message=error_message,
            audit_entry={
                "timestamp": time.time(),
                "status": "MANUAL_REVIEW_REQUIRED",
                "details": audit_details,
            },
        )
        dlq_item = self.db.get_quarantine_record(job_id)
        if dlq_item:
            self.dlq_records.append(dlq_item)
            return validate_quarantine_record(dlq_item)
        fallback = {
            "job_id": job_id,
            "status": "MANUAL_REVIEW_REQUIRED",
            "error_message": error_message,
            "error": error_message,
        }
        return validate_quarantine_record(fallback)

    _BATCH_COMMIT_CHUNK_SIZE = 50

    def _prefetch_quarantine_records(
        self, job_ids: Sequence[str]
    ) -> dict[str, dict[str, Any]] | None:
        """Prefetch quarantine records in chunks when backed by an unmodified ``Database``."""
        if (
            isinstance(self.db, Database)
            and getattr(self.db.get_quarantine_record, "__func__", None)
            is Database.get_quarantine_record
        ):
            return self.db._get_quarantine_records_by_ids(job_ids)
        return None

    def _can_batch_commit_quarantine_updates(self) -> bool:
        """Return True when status transitions can be coalesced into a chunked DB transaction."""
        db_path = getattr(self.db, "db_path", None)
        worker = getattr(self.db, "worker", None)
        return (
            isinstance(self.db, Database)
            and bool(db_path)
            and isinstance(db_path, (str, os.PathLike))
            and worker is not None
            and hasattr(worker, "execute_write")
            and getattr(self.db.update_quarantine_status, "__func__", None)
            is Database.update_quarantine_status
        )

    def _get_cached_scoped_settings(
        self, effective_base: str, settings_cache: dict[str, Any]
    ) -> Any:
        """Resolve and cache folder-scoped runtime settings per unique ``effective_base``."""
        if effective_base not in settings_cache:
            settings_cache[effective_base] = (
                self._resolve_runtime_settings_for_base_dir(effective_base)
            )
        return settings_cache[effective_base]

    def _get_cached_conflict_policy(
        self,
        conflict_policy: str | None,
        effective_base: str,
        policy_cache: dict[str, str],
        settings_cache: dict[str, Any],
    ) -> str:
        """Resolve and cache effective conflict policy per unique ``effective_base``."""
        if effective_base not in policy_cache:
            raw = conflict_policy
            if not raw:
                scoped = self._get_cached_scoped_settings(
                    effective_base, settings_cache
                )
                raw = (
                    getattr(scoped, "CONFLICT_POLICY", None)
                    if scoped is not None
                    else None
                )
            normalized = str(raw or "rename").strip().lower()
            if normalized not in ("rename", "skip", "overwrite"):
                raise ValueError(
                    f"Invalid conflict policy: '{conflict_policy}'. Expected 'rename', 'skip', or 'overwrite'."
                )
            policy_cache[effective_base] = normalized
        return policy_cache[effective_base]

    def _is_protected_destination_cached(
        self,
        dest_path: str,
        effective_base: str,
        scan_filter_cache: dict[str, Any],
        settings_cache: dict[str, Any],
    ) -> bool:
        """Evaluate ``PROTECTED_PATHS`` using a ``ScanFilter`` cached per ``effective_base``."""
        if effective_base not in scan_filter_cache:
            try:
                from app.core.scanner import ScanFilter

                scoped = self._get_cached_scoped_settings(
                    effective_base, settings_cache
                )
                scan_filter_cache[effective_base] = ScanFilter.from_settings(
                    scoped, base_dir=effective_base
                )
            except Exception:
                logger.debug(
                    "Could not evaluate PROTECTED_PATHS for '%s'",
                    dest_path,
                    exc_info=True,
                )
                scan_filter_cache[effective_base] = None
        scan_filter = scan_filter_cache[effective_base]
        if scan_filter is None:
            return False
        try:
            return bool(scan_filter.is_protected(dest_path, base_dir=effective_base))
        except Exception:
            logger.debug(
                "Could not evaluate PROTECTED_PATHS for '%s'", dest_path, exc_info=True
            )
            return False

    @staticmethod
    def _relocate_for_batch_chunk(
        *,
        job_id: str,
        staged_path: str,
        candidate_dest: str,
        target_parent: str,
        effective_base: str,
        conflict_policy: str,
    ) -> tuple[str, dict[str, Any]]:
        """Relocate ``staged_path`` for a chunked batch and return rollback metadata."""
        displaced_backup: str | None = None
        dest_file_path = candidate_dest

        if os.path.lexists(candidate_dest):
            if conflict_policy == "skip":
                err_msg = (
                    f"Destination file already exists: '{candidate_dest}' "
                    f"(conflict policy: 'skip')"
                )
                raise FileExistsError(err_msg)
            elif conflict_policy == "rename":
                safe_dest = get_safe_path(
                    target_parent, os.path.basename(candidate_dest), staged_path
                )
                dest_file_path = unicodedata.normalize("NFC", safe_dest)
            elif conflict_policy == "overwrite":
                backup_dir = overwrite_backup_dir(effective_base, job_id)
                try:
                    rel_p = safe_relpath(candidate_dest, effective_base)
                    if rel_p.startswith("..") or os.path.isabs(rel_p):
                        rel_p = os.path.basename(candidate_dest)
                except (ValueError, OSError):
                    rel_p = os.path.basename(candidate_dest)
                backup_file_path = os.path.join(backup_dir, rel_p)
                os.makedirs(os.path.dirname(backup_file_path), exist_ok=True)
                if os.path.lexists(backup_file_path):
                    backup_file_path = get_safe_path(
                        os.path.dirname(backup_file_path),
                        os.path.basename(backup_file_path),
                    )
                displaced_backup = resilient_move(candidate_dest, backup_file_path)
                dest_file_path = candidate_dest

        moved = False
        actual_dest = str(dest_file_path)
        try:
            if (
                staged_path
                and os.path.exists(staged_path)
                and os.path.abspath(staged_path) != os.path.abspath(actual_dest)
            ):
                actual_dest = resilient_move(staged_path, actual_dest)
                moved = True
        except Exception:
            if (
                displaced_backup
                and os.path.lexists(displaced_backup)
                and dest_file_path
                and not os.path.lexists(dest_file_path)
            ):
                with contextlib.suppress(OSError, RuntimeError, ValueError):
                    resilient_move(displaced_backup, dest_file_path)
            raise

        return actual_dest, {
            "staged_path": staged_path,
            "actual_dest": actual_dest,
            "moved": moved,
            "displaced_backup": displaced_backup,
            "dest_file_path": dest_file_path,
        }

    @staticmethod
    def _rollback_chunk_relocations(rollbacks: Sequence[dict[str, Any]]) -> None:
        """Roll back relocated files and displaced overwrite backups for a failed chunk."""
        for rb in reversed(rollbacks):
            staged_path = rb.get("staged_path")
            actual_dest = rb.get("actual_dest")
            moved = bool(rb.get("moved"))
            displaced_backup = rb.get("displaced_backup")
            dest_file_path = rb.get("dest_file_path")

            if (
                moved
                and staged_path
                and actual_dest
                and os.path.exists(actual_dest)
                and (
                    not os.path.exists(staged_path)
                    or os.path.abspath(staged_path) != os.path.abspath(actual_dest)
                )
            ):
                try:
                    resilient_move(actual_dest, staged_path)
                except (OSError, RuntimeError) as rollback_err:
                    logger.error(
                        "Failed to rollback file relocation from %s to %s: %s",
                        actual_dest,
                        staged_path,
                        rollback_err,
                    )

            if (
                displaced_backup
                and os.path.lexists(displaced_backup)
                and dest_file_path
                and not os.path.lexists(dest_file_path)
            ):
                with contextlib.suppress(OSError, RuntimeError, ValueError):
                    resilient_move(displaced_backup, dest_file_path)

    def _is_protected_destination(self, dest_path: str, effective_base: str) -> bool:
        """Check whether ``dest_path`` falls within any configured ``PROTECTED_PATHS``."""
        try:
            from app.core.scanner import ScanFilter

            scoped = self._resolve_runtime_settings_for_base_dir(effective_base)
            scan_filter = ScanFilter.from_settings(scoped, base_dir=effective_base)
            return bool(scan_filter.is_protected(dest_path, base_dir=effective_base))
        except Exception:
            logger.debug(
                "Could not evaluate PROTECTED_PATHS for '%s'", dest_path, exc_info=True
            )
            return False

    @staticmethod
    def _dst_lookup_candidates(staged_path: str) -> list[str]:
        """Return deduplicated lowercase path candidates for indexed ``LOWER(dst)`` lookup."""
        raw = str(staged_path)
        candidates: set[str] = set()
        for path_variant in (
            raw,
            os.path.abspath(raw),
            os.path.normpath(os.path.abspath(raw)),
        ):
            if not path_variant:
                continue
            stripped = path_variant.rstrip("\\/") or path_variant
            for form in (
                path_variant,
                stripped,
                path_variant.replace("\\", "/"),
                stripped.replace("\\", "/"),
                path_variant.replace("/", "\\"),
                stripped.replace("/", "\\"),
            ):
                if form:
                    candidates.add(form.lower())
        return sorted(candidates)

    def _sync_move_ledger_for_quarantine_actions(
        self,
        actions: Sequence[tuple[str | None, str, str | None]],
        *,
        status_updates: Sequence[dict[str, Any]] | None = None,
    ) -> None:
        """Synchronize ``moves`` ledger rows (and optional status updates) in one transaction."""
        normalized_actions: dict[str, tuple[str, str | None, str | None]] = {}
        lookup_candidates_set: set[str] = set()
        for staged_path, mode, dest_file_path in actions:
            if not staged_path:
                continue
            norm_staged = os.path.normcase(os.path.abspath(staged_path))
            norm_dest = (
                os.path.normcase(os.path.abspath(dest_file_path))
                if dest_file_path
                else None
            )
            normalized_actions[norm_staged] = (mode, dest_file_path, norm_dest)
            lookup_candidates_set.update(self._dst_lookup_candidates(staged_path))

        has_status_updates = bool(status_updates)
        has_ledger_sync = bool(normalized_actions and lookup_candidates_set)
        if not has_status_updates and not has_ledger_sync:
            return

        db_path = getattr(self.db, "db_path", None)
        worker = getattr(self.db, "worker", None)
        if not db_path or not isinstance(db_path, (str, os.PathLike)):
            return

        lookup_candidates = sorted(lookup_candidates_set)

        def _sync_moves_on_conn(conn: Any, now: float) -> int:
            updated = 0
            seen_keys: set[tuple[Any, Any]] = set()
            chunk_size = 450
            for idx in range(0, len(lookup_candidates), chunk_size):
                chunk = lookup_candidates[idx : idx + chunk_size]
                placeholders = ",".join("?" for _ in chunk)
                rows = conn.execute(
                    f"""
                    SELECT session_id, seq, src, dst, state
                    FROM moves
                    WHERE LOWER(dst) IN ({placeholders})
                      AND state IN ('done', 'verified')
                    """,
                    chunk,
                ).fetchall()
                for session_id, seq, src, dst, _state in rows:
                    key = (session_id, seq)
                    if key in seen_keys or not dst:
                        continue
                    seen_keys.add(key)
                    action = normalized_actions.get(
                        os.path.normcase(os.path.abspath(str(dst)))
                    )
                    if action is None:
                        continue
                    mode, dest_file_path, norm_dest = action
                    if mode == "trash":
                        conn.execute(
                            "UPDATE moves SET state = 'exported_to_trash', updated_at = ? "
                            "WHERE session_id = ? AND seq = ?",
                            (now, session_id, seq),
                        )
                        updated += 1
                    elif mode == "relocated" and dest_file_path:
                        norm_src = (
                            os.path.normcase(os.path.abspath(str(src))) if src else None
                        )
                        if norm_src and norm_dest == norm_src:
                            conn.execute(
                                "DELETE FROM moves WHERE session_id = ? AND seq = ?",
                                (session_id, seq),
                            )
                        else:
                            conn.execute(
                                "UPDATE moves SET dst = ?, updated_at = ? "
                                "WHERE session_id = ? AND seq = ?",
                                (dest_file_path, now, session_id, seq),
                            )
                        updated += 1
            return updated

        def _write() -> int:
            from app.core.db_conn import get_db_connection

            conn = get_db_connection(str(db_path))
            now = time.time()
            if has_status_updates and status_updates is not None:
                updated = 0
                with conn:
                    Database._apply_quarantine_status_updates_on_conn(
                        conn, status_updates
                    )
                    if has_ledger_sync:
                        try:
                            updated = _sync_moves_on_conn(conn, now)
                        except DB_ERRORS:
                            updated = 0
                return updated

            try:
                with conn:
                    return _sync_moves_on_conn(conn, now)
            except DB_ERRORS:
                return 0

        if has_status_updates:
            changed = worker.execute_write(_write) if worker is not None else _write()
            if changed:
                with contextlib.suppress(ImportError, AttributeError, RuntimeError):
                    from app.core.moves import _session_summary_cache

                    _session_summary_cache.clear()
                if hasattr(self.db, "invalidate_cache"):
                    with contextlib.suppress(AttributeError, RuntimeError, OSError):
                        self.db.invalidate_cache()
            return

        try:
            changed = worker.execute_write(_write) if worker is not None else _write()
            if changed:
                with contextlib.suppress(ImportError, AttributeError, RuntimeError):
                    from app.core.moves import _session_summary_cache

                    _session_summary_cache.clear()
                if hasattr(self.db, "invalidate_cache"):
                    with contextlib.suppress(AttributeError, RuntimeError, OSError):
                        self.db.invalidate_cache()
        except Exception:
            logger.debug(
                "Could not synchronize MoveLedger for %d quarantine action(s)",
                len(normalized_actions),
                exc_info=True,
            )

    def _sync_move_ledger_for_quarantine_action(
        self,
        staged_path: str | None,
        *,
        mode: str,
        dest_file_path: str | None = None,
    ) -> None:
        """Synchronize ``moves`` ledger rows when a quarantined file is released, restored, or trashed."""
        if not staged_path:
            return
        self._sync_move_ledger_for_quarantine_actions(
            [(staged_path, mode, dest_file_path)]
        )

    @staticmethod
    def _is_same_content(staged_path: str, dest_path: str) -> bool:
        """Whether `dest_path` already holds exactly the bytes staged at `staged_path`."""
        if not (os.path.isfile(staged_path) and os.path.isfile(dest_path)):
            return False
        if os.path.samefile(staged_path, dest_path):
            return False
        try:
            return resilient_file_hash(staged_path) == resilient_file_hash(dest_path)
        except Exception:
            logger.debug("Could not compare staged and release files", exc_info=True)
            return False

    def _prepare_staged_file(
        self,
        source_path: str,
        base_dir: str,
        original_relative_path: str | None = None,
        policy_action: str | None = None,
    ) -> dict[str, Any]:
        """Copy an incoming file into _Quarantine_Staging and compute its initial SHA-256 digest."""
        abs_source = os.path.abspath(source_path)
        if not os.path.exists(abs_source):
            raise FileNotFoundError(f"Source file not found for staging: {source_path}")

        abs_base_dir = (
            os.path.abspath(base_dir)
            if base_dir
            else os.path.abspath(os.path.dirname(abs_source))
        )

        job_id = f"qjob_{uuid.uuid4().hex[:12]}"
        file_name = os.path.basename(abs_source)
        rel_path = original_relative_path or file_name

        quarantine_dir = os.path.join(abs_base_dir, "_Quarantine_Staging")
        os.makedirs(quarantine_dir, exist_ok=True)
        _set_posix_mode(quarantine_dir, 0o700)

        staged_file_name = f"{job_id}_{file_name}"
        staged_path = os.path.abspath(os.path.join(quarantine_dir, staged_file_name))

        original_mode: int | None = None
        if sys.platform != "win32":
            with contextlib.suppress(OSError):
                original_mode = stat.S_IMODE(os.stat(abs_source).st_mode)

        # Copy file to quarantine staging area
        shutil.copy2(abs_source, staged_path)
        _set_posix_mode(staged_path, 0o600)

        file_hash = None
        try:
            file_hash = resilient_file_hash(staged_path)
        except Exception:
            logger.warning(
                f"Could not hash staged quarantine file '{staged_path}'", exc_info=True
            )

        return {
            "job_id": job_id,
            "base_dir": abs_base_dir,
            "original_filepath": rel_path,
            "staged_filepath": staged_path,
            "file_hash": file_hash,
            "policy_action": policy_action,
            "original_mode": original_mode,
            "status": "STAGED",
        }

    def stage_incoming_file(
        self,
        source_path: str,
        base_dir: str,
        original_relative_path: str | None = None,
        policy_action: str | None = None,
    ) -> dict[str, Any]:
        """Immediately place incoming unverified file into temporary _Quarantine_Staging prior to compliance evaluation."""
        staged = self._prepare_staged_file(
            source_path=source_path,
            base_dir=base_dir,
            original_relative_path=original_relative_path,
            policy_action=policy_action,
        )

        # Record atomic STAGED state transition in database
        stage_kwargs: dict[str, Any] = {
            "job_id": staged["job_id"],
            "base_dir": staged["base_dir"],
            "original_filepath": staged["original_filepath"],
            "staged_filepath": staged["staged_filepath"],
            "file_hash": staged["file_hash"],
            "policy_action": policy_action,
        }
        if staged.get("original_mode") is not None:
            stage_kwargs["original_mode"] = staged["original_mode"]
        self.db.stage_quarantine_record(**stage_kwargs)

        return {
            "job_id": staged["job_id"],
            "base_dir": staged["base_dir"],
            "original_filepath": staged["original_filepath"],
            "staged_filepath": staged["staged_filepath"],
            "file_hash": staged["file_hash"],
            "status": "STAGED",
        }

    def process_quarantine_job(
        self, job_id: str, timeout_override: float | None = None
    ) -> QuarantineRecordModel:
        """Execute deep forensic scanning, PII redaction, policy evaluation, and archival lifecycle actions."""
        return self._run_quarantine_job(
            job_id=job_id,
            timeout_override=timeout_override,
            phase0_only=False,
        )

    def _process_phase0_job(
        self, job_id: str, timeout_override: float | None = None
    ) -> QuarantineRecordModel:
        """Execute daemon Phase 0 safety checks and quarantine holds without routing non-quarantine policies."""
        return self._run_quarantine_job(
            job_id=job_id,
            timeout_override=timeout_override,
            phase0_only=True,
        )

    def _stage_and_process_phase0(
        self,
        source_path: str,
        base_dir: str,
        original_relative_path: str | None = None,
        timeout_override: float | None = None,
        cache_released_document: bool = False,
    ) -> tuple[dict[str, Any], QuarantineRecordModel]:
        """Stage and execute Phase 0 safety checks without persisting transient rows when released."""
        staged = self._prepare_staged_file(
            source_path=source_path,
            base_dir=base_dir,
            original_relative_path=original_relative_path,
        )
        result = self._run_quarantine_job(
            job_id=staged["job_id"],
            timeout_override=timeout_override,
            phase0_only=True,
            pre_staged_record=staged,
            cache_released_document=cache_released_document,
        )
        return staged, result

    def _finalize_phase0_release(
        self,
        job_id: str,
        *,
        delete_db_record: bool,
        cached_document: tuple[str, str, str, str] | None = None,
    ) -> bool:
        """Prune transient Phase 0 DB state and optionally cache extracted text in one write."""
        if not delete_db_record and cached_document is None:
            return False
        try:
            from app.core.db import get_db_connection
            from app.core.text_utils import sanitize_text

            db_path = getattr(self.db, "db_path", None)
            worker = getattr(self.db, "worker", None)
            crypto = getattr(self.db, "crypto", None)
            if not (db_path and worker and hasattr(worker, "execute_write")):
                return False

            enc_payload: tuple[str, str, str, Any] | None = None
            if cached_document is not None and crypto is not None:
                c_base, c_rel, c_hash, c_text = cached_document
                norm_rel = c_rel.replace("\\", "/")
                sanitized = sanitize_text(c_text)
                enc_text = crypto.encrypt_text(sanitized)
                enc_payload = (c_base, norm_rel, c_hash, enc_text)

            def _apply_release_db() -> bool:
                conn = get_db_connection(db_path)
                wrote_doc = False
                with conn:
                    if delete_db_record:
                        conn.execute(
                            "DELETE FROM quarantine_records WHERE job_id = ?",
                            (job_id,),
                        )
                    if enc_payload is not None:
                        p_base, p_rel, p_hash, p_enc = enc_payload
                        cur = conn.execute(
                            "SELECT 1 FROM documents WHERE base_dir = ? AND filepath = ? "
                            "AND user_verified_target_path IS NOT NULL AND user_verified_target_path != ''",
                            (p_base, p_rel),
                        )
                        if cur.fetchone() is None:
                            conn.execute(
                                """
                                INSERT INTO documents (base_dir, filepath, file_hash, extracted_text)
                                VALUES (?, ?, ?, ?)
                                ON CONFLICT(base_dir, filepath) DO UPDATE SET
                                    file_hash = excluded.file_hash,
                                    extracted_text = excluded.extracted_text
                                """,
                                (p_base, p_rel, p_hash, p_enc),
                            )
                            wrote_doc = True
                return wrote_doc

            wrote = bool(worker.execute_write(_apply_release_db))
            if wrote and hasattr(self.db, "invalidate_cache"):
                self.db.invalidate_cache()
            return wrote
        except (OSError, ValueError, RuntimeError, AttributeError):
            logger.debug("Could not finalize Phase 0 release state %s", job_id)
            return False

    def _run_quarantine_job(
        self,
        job_id: str,
        timeout_override: float | None = None,
        phase0_only: bool = False,
        pre_staged_record: dict[str, Any] | None = None,
        cache_released_document: bool = False,
    ) -> QuarantineRecordModel:
        """Run quarantine job with optional Phase 0 safety-and-hold restriction."""
        record_persisted = pre_staged_record is None
        record = (
            dict(pre_staged_record)
            if pre_staged_record is not None
            else self.db.get_quarantine_record(job_id)
        )
        if not isinstance(record, dict):
            record = None
        if not record:
            raise ValueError(f"Quarantine record not found for job_id: {job_id}")

        effective_timeout = (
            timeout_override if timeout_override is not None else self.worker_timeout
        )
        start_time = time.perf_counter()
        inspection_recorded = False

        def _ensure_in_inspection() -> None:
            nonlocal record_persisted, inspection_recorded
            if not record_persisted:
                self.db.stage_quarantine_record(
                    job_id=job_id,
                    base_dir=record.get("base_dir") or "",
                    original_filepath=record.get("original_filepath") or "",
                    staged_filepath=record.get("staged_filepath") or "",
                    file_hash=record.get("file_hash"),
                    policy_action=record.get("policy_action"),
                )
                record_persisted = True
            if not inspection_recorded:
                inspection_recorded = True
                self.db.update_quarantine_status(
                    job_id=job_id,
                    status="IN_INSPECTION",
                    audit_entry={
                        "timestamp": time.time(),
                        "status": "IN_INSPECTION",
                        "details": "Background worker started forensic inspection and policy evaluation",
                    },
                )

        # 1. State transition: STAGED -> IN_INSPECTION (deferred in phase0_only unless held/errored)
        if not phase0_only:
            _ensure_in_inspection()

        staged_path = record["staged_filepath"]
        base_dir = record["base_dir"]
        orig_rel_path = record["original_filepath"]
        forensic_extracted_files: list[str] = []

        if base_dir:
            base_dir = os.path.abspath(base_dir)
        if staged_path and not os.path.isabs(staged_path) and base_dir:
            candidate_staged = os.path.normpath(os.path.join(base_dir, staged_path))
            if os.path.exists(candidate_staged) or not os.path.exists(staged_path):
                staged_path = candidate_staged

        try:
            # Check timeout guardrail
            if (
                effective_timeout <= 0
                or (time.perf_counter() - start_time) >= effective_timeout
            ):
                raise TimeoutError(
                    f"Forensic scanning job exceeded timeout of {effective_timeout}s"
                )

            # Resolve active policies, auto-quarantine ratings, and plugin scan hooks
            # before Step 2 so Phase 0 only extracts text when a consumer needs it.
            active_policies = self._resolve_policies_for_base_dir(base_dir)
            auto_ratings = [
                str(r).upper()
                for r in (getattr(self, "auto_quarantine_ratings", None) or [])
                if str(r).strip()
            ]
            has_scan_hooks = False
            plugin_registry = None
            try:
                from app.core.plugin_registry import PluginRegistry

                plugin_registry = PluginRegistry.get_instance()
                has_scan_hooks = bool(plugin_registry.has_quarantine_scan_hooks())
            except Exception as e:
                logger.warning(
                    f"Plugin quarantine scan lookup warning: {e}", exc_info=True
                )

            needs_text_extraction = (not phase0_only) or bool(
                cache_released_document
                or auto_ratings
                or has_scan_hooks
                or any(PolicyEngine.rule_inspects_content(p) for p in active_policies)
            )

            # 2. Deep Forensic Scanning & Extraction
            extracted_text = ""
            sensitivity_text_input: str | ExtractionResult | None = None
            did_extract_direct_file = False
            if os.path.exists(staged_path):
                ext = os.path.splitext(staged_path)[1].lower()
                if ext in (".zip", ".tar", ".gz", ".tgz", ".tar.gz"):
                    try:
                        extracted_files = self.forensic_scanner.unpack_archive(
                            staged_path, os.path.dirname(staged_path)
                        )
                        forensic_extracted_files = list(extracted_files)
                        extracted_texts = []
                        sensitivity_archive_texts = []
                        archive_member_truncated = False
                        archive_truncation_reasons: list[str] = []
                        for ef in extracted_files:
                            if os.path.isfile(ef):
                                _set_posix_mode(ef, 0o600)
                                if needs_text_extraction:
                                    raw_ef_text = (
                                        extract_file_text(
                                            ef, settings=self._runtime_settings
                                        )
                                        if self._runtime_settings is not None
                                        else extract_file_text(ef)
                                    )
                                    if isinstance(raw_ef_text, ExtractionResult):
                                        if raw_ef_text.truncated:
                                            archive_member_truncated = True
                                            if raw_ef_text.truncation_reason:
                                                archive_truncation_reasons.append(
                                                    str(raw_ef_text.truncation_reason)
                                                )
                                        if (
                                            raw_ef_text.status
                                            == ExtractionStatus.SUCCESS
                                            and raw_ef_text.text
                                        ):
                                            sensitivity_archive_texts.append(
                                                raw_ef_text.text
                                            )
                                    elif raw_ef_text is not None:
                                        raw_ef_str = str(raw_ef_text)
                                        if raw_ef_str and not raw_ef_str.startswith(
                                            "[STATUS:"
                                        ):
                                            sensitivity_archive_texts.append(raw_ef_str)
                                    t = str(raw_ef_text or "")
                                    if t:
                                        extracted_texts.append(t)
                        extracted_text = "\n".join(extracted_texts)
                        if needs_text_extraction:
                            joined_archive_text = "\n".join(sensitivity_archive_texts)
                            if joined_archive_text or archive_member_truncated:
                                sensitivity_text_input = ExtractionResult(
                                    text=joined_archive_text,
                                    status=ExtractionStatus.SUCCESS,
                                    truncated=archive_member_truncated,
                                    truncation_reason=(
                                        archive_truncation_reasons[0]
                                        if archive_truncation_reasons
                                        else (
                                            "ARCHIVE_MEMBER_TRUNCATED"
                                            if archive_member_truncated
                                            else None
                                        )
                                    ),
                                )
                    except ArchiveSafetyError as ase:
                        logger.warning(
                            f"Archive safety limit error in job {job_id}: {ase}"
                        )
                        return self._route_job_to_dlq(
                            job_id=job_id,
                            error_message=f"Archive safety violation: {ase}",
                            audit_details=f"Archive safety limit exceeded: {ase}",
                            ensure_inspection=_ensure_in_inspection,
                        )
                elif needs_text_extraction:
                    raw_staged_text = (
                        extract_file_text(staged_path, settings=self._runtime_settings)
                        if self._runtime_settings is not None
                        else extract_file_text(staged_path)
                    )
                    extracted_text = str(raw_staged_text or "")
                    if isinstance(raw_staged_text, ExtractionResult):
                        if (
                            raw_staged_text.status == ExtractionStatus.SUCCESS
                            or raw_staged_text.truncated
                        ):
                            sensitivity_text_input = raw_staged_text
                    elif extracted_text and not extracted_text.startswith("[STATUS:"):
                        sensitivity_text_input = extracted_text
                    did_extract_direct_file = True

            # Re-check timeout guardrail
            if (
                effective_timeout <= 0
                or (time.perf_counter() - start_time) >= effective_timeout
            ):
                raise TimeoutError(
                    f"Forensic scanning job exceeded timeout of {effective_timeout}s"
                )

            # 3. Dynamic Plugin Lifecycle Scan Hooks
            if has_scan_hooks and plugin_registry is not None:
                try:
                    plugin_registry.trigger_quarantine_scan(
                        orig_rel_path=orig_rel_path,
                        extracted_text=extracted_text,
                        base_dir=base_dir,
                    )
                except Exception as e:
                    logger.warning(
                        f"Plugin quarantine scan execution warning: {e}", exc_info=True
                    )

            # 4. Extended Policy Engine Evaluation
            orig_full_for_eval = (
                os.path.join(base_dir, orig_rel_path)
                if base_dir and orig_rel_path
                else ""
            )
            eval_abs_path = (
                orig_full_for_eval
                if (orig_full_for_eval and os.path.isfile(orig_full_for_eval))
                else staged_path
            )
            matched_rule = PolicyEngine.evaluate_policies(
                file_path=orig_rel_path,
                doc_text=extracted_text,
                status_match="",
                policies=active_policies,
                is_sorted=True,
                abs_file_path=eval_abs_path,
            )

            action = (
                (
                    getattr(matched_rule, "action", "")
                    or (
                        matched_rule.get("action", "")
                        if isinstance(matched_rule, dict)
                        else ""
                    )
                ).lower()
                if matched_rule
                else ""
            )

            raw_target_subfolder = (
                getattr(matched_rule, "target_path", None)
                or (
                    matched_rule.get("target_path")
                    if isinstance(matched_rule, dict)
                    else None
                )
                if matched_rule
                else None
            )
            pol_rename_pattern = (
                getattr(matched_rule, "rename_pattern", "")
                or (
                    matched_rule.get("rename_pattern", "")
                    if isinstance(matched_rule, dict)
                    else ""
                )
                if matched_rule
                else ""
            )
            pol_resolved_date = (
                getattr(matched_rule, "resolved_date", None)
                or (
                    matched_rule.get("resolved_date")
                    if isinstance(matched_rule, dict)
                    else None
                )
                if matched_rule
                else None
            )

            target_subfolder = raw_target_subfolder
            if target_subfolder and "{" in str(target_subfolder):
                from app.core.pattern_formatter import PatternTokenFormatter

                with contextlib.suppress(ValueError):
                    target_subfolder = PatternTokenFormatter.format_target_path(
                        str(target_subfolder),
                        metadata={
                            "date": pol_resolved_date,
                            "category": str(target_subfolder).split("/")[0]
                            or "uncategorized",
                        },
                        seq=1,
                        fallback_original=os.path.basename(orig_rel_path),
                        file_path=eval_abs_path,
                    )

            target_basename = os.path.basename(orig_rel_path)
            if (
                pol_rename_pattern
                and str(pol_rename_pattern).strip()
                and action in ("redact", "archive", "retain", "allow", "release")
            ):
                from app.core.pattern_formatter import PatternTokenFormatter

                leaf_cat = (
                    str(target_subfolder or action or "uncategorized")
                    .replace("\\", "/")
                    .strip("/")
                    .split("/")[-1]
                    or "uncategorized"
                )
                target_basename = PatternTokenFormatter.format_pattern(
                    str(pol_rename_pattern),
                    metadata={
                        "date": pol_resolved_date,
                        "category": leaf_cat,
                    },
                    seq=1,
                    fallback_original=os.path.basename(orig_rel_path),
                    file_path=eval_abs_path,
                )

            # Re-check timeout guardrail before action execution
            if (
                effective_timeout <= 0
                or (time.perf_counter() - start_time) >= effective_timeout
            ):
                raise TimeoutError(
                    f"Forensic scanning job exceeded timeout of {effective_timeout}s"
                )

            current_file_hash = record.get("file_hash") if phase0_only else None
            if not current_file_hash and staged_path and os.path.exists(staged_path):
                with contextlib.suppress(OSError, RuntimeError, ValueError):
                    current_file_hash = resilient_file_hash(staged_path)
            if not current_file_hash:
                current_file_hash = record.get("file_hash")

            is_approved_release = _is_content_approved_for_release(
                self.db,
                base_dir=base_dir or "",
                file_hash=current_file_hash,
            )
            if is_approved_release and action in ("quarantine", "sensitivity_hold"):
                logger.info(
                    f"Skipping repeat quarantine hold for approved unchanged content '{orig_rel_path}'."
                )
                action = "allow"

            # 4b. Upstream Barrier: Dedicated Content-Based Sensitivity Evaluation for unguided / default documents
            if (
                auto_ratings
                and not is_approved_release
                and action
                not in ("redact", "archive", "quarantine", "retain", "unarchive")
                and self.sensitivity_evaluator is not None
            ):
                try:
                    sens_res = self.sensitivity_evaluator.evaluate(
                        file_path=staged_path,
                        text_content=sensitivity_text_input,
                        filename=os.path.basename(orig_rel_path)
                        if orig_rel_path
                        else None,
                        cache_key_path=eval_abs_path,
                        text_is_complete=False,
                    )
                    sens_rating = (
                        getattr(sens_res, "sensitivity_rating", "LOW")
                        if not isinstance(sens_res, dict)
                        else sens_res.get("sensitivity_rating", "LOW")
                    ) or "LOW"
                    sens_rating = str(sens_rating).upper()

                    sens_score = float(
                        (
                            getattr(sens_res, "sensitivity_score", 0.0)
                            if not isinstance(sens_res, dict)
                            else sens_res.get("sensitivity_score", 0.0)
                        )
                        or 0.0
                    )
                    matched_rules = list(
                        (
                            getattr(sens_res, "matched_rules", [])
                            if not isinstance(sens_res, dict)
                            else sens_res.get("matched_rules", [])
                        )
                        or []
                    )
                    rule_version = str(
                        (
                            getattr(sens_res, "rule_version", "")
                            if not isinstance(sens_res, dict)
                            else sens_res.get("rule_version", "")
                        )
                        or ""
                    )
                    eval_status = str(
                        (
                            getattr(sens_res, "evaluation_status", "OK")
                            if not isinstance(sens_res, dict)
                            else sens_res.get("evaluation_status", "OK")
                        )
                        or "OK"
                    ).upper()
                    chars_scanned = int(
                        (
                            getattr(sens_res, "chars_scanned", 0)
                            if not isinstance(sens_res, dict)
                            else sens_res.get("chars_scanned", 0)
                        )
                        or 0
                    )
                    sens_meta = (
                        getattr(sens_res, "metadata", None)
                        if not isinstance(sens_res, dict)
                        else sens_res.get("metadata")
                    )
                    sens_error = (
                        str(sens_meta.get("error", ""))
                        if isinstance(sens_meta, dict) and sens_meta.get("error")
                        else ""
                    )

                    if sens_rating in auto_ratings:
                        rules_preview = ", ".join(matched_rules[:5]) or "none"
                        logger.info(
                            f"SensitivityEvaluator assigned sensitivity rating '{sens_rating}' to {orig_rel_path} "
                            f"(rules: {rules_preview}). Holding file in quarantine staging on compliance hold."
                        )
                        _ensure_in_inspection()
                        self.db.update_quarantine_status(
                            job_id=job_id,
                            status="QUARANTINED",
                            policy_action="sensitivity_hold",
                            audit_entry={
                                "timestamp": time.time(),
                                "status": "QUARANTINED",
                                "policy_action": "sensitivity_hold",
                                "details": (
                                    f"SensitivityEvaluator assigned {sens_rating} rating "
                                    f"(score: {sens_score:.2f}, rules: {rules_preview}); "
                                    f"retained in quarantine staging on compliance hold"
                                ),
                                "sensitivity_rating": sens_rating,
                                "sensitivity_score": sens_score,
                                "matched_rules": matched_rules,
                                "rule_version": rule_version,
                                "evaluation_status": eval_status,
                                "chars_scanned": chars_scanned,
                            },
                        )
                        rec = self.db.get_quarantine_record(job_id)
                        if rec:
                            return validate_quarantine_record(rec)
                        record["status"] = "QUARANTINED"
                        record["policy_action"] = "sensitivity_hold"
                        return validate_quarantine_record(record)

                    if eval_status in ("ERROR", "TRUNCATED") or (
                        sens_rating == "UNVERIFIED"
                    ):
                        reason_detail = (
                            f"Sensitivity evaluation error: {sens_error}"
                            if eval_status == "ERROR" or sens_rating == "UNVERIFIED"
                            else (
                                f"Sensitivity scan truncated after {chars_scanned} chars; "
                                f"manual review required (fail-closed)"
                            )
                        )
                        logger.warning(
                            f"Fail-closed hold for {orig_rel_path} "
                            f"(evaluation_status={eval_status}, rating={sens_rating}): {reason_detail}"
                        )
                        return self._route_job_to_dlq(
                            job_id=job_id,
                            error_message=reason_detail,
                            audit_details=(
                                f"Fail-closed sensitivity hold ({eval_status}, "
                                f"chars_scanned={chars_scanned}): {reason_detail}"
                            ),
                            ensure_inspection=_ensure_in_inspection,
                            suppress_ensure_errors=True,
                        )
                except Exception as sens_err:
                    logger.warning(
                        f"Sensitivity evaluation failed for {orig_rel_path}: {sens_err}. "
                        f"Routing to MANUAL_REVIEW_REQUIRED (fail-closed).",
                        exc_info=True,
                    )
                    return self._route_job_to_dlq(
                        job_id=job_id,
                        error_message=f"Sensitivity evaluation exception: {sens_err}",
                        audit_details=(
                            f"Fail-closed sensitivity hold after exception: {sens_err}"
                        ),
                        ensure_inspection=_ensure_in_inspection,
                        suppress_ensure_errors=True,
                    )

            # 5. Policy Lifecycle Action Execution
            if phase0_only:
                if action == "quarantine":
                    _ensure_in_inspection()
                    self.db.update_quarantine_status(
                        job_id=job_id,
                        status="QUARANTINED",
                        policy_action="quarantine",
                        audit_entry={
                            "timestamp": time.time(),
                            "status": "QUARANTINED",
                            "details": "Document retained in quarantine staging for compliance review",
                        },
                    )
                    res_q = self.db.get_quarantine_record(job_id)
                    if isinstance(res_q, dict):
                        return validate_quarantine_record(res_q)
                    record["status"] = "QUARANTINED"
                    record["policy_action"] = "quarantine"
                    return validate_quarantine_record(record)

                cached_doc_tuple: tuple[str, str, str, str] | None = None
                if (
                    cache_released_document
                    and did_extract_direct_file
                    and base_dir
                    and orig_rel_path
                    and current_file_hash
                    and extracted_text
                    and extracted_text.strip()
                    and not extracted_text.startswith("[STATUS:")
                ):
                    from app.core.extractor_strategies import registry

                    rel_ext = os.path.splitext(orig_rel_path)[1].lower()
                    if registry.is_supported(rel_ext):
                        doc_file_hash = str(current_file_hash)
                        if (
                            rel_ext in (".mp3", ".m4a", ".docx", ".xlsx")
                            and staged_path
                            and os.path.exists(staged_path)
                        ):
                            with contextlib.suppress(OSError, RuntimeError, ValueError):
                                doc_file_hash = resilient_file_hash(
                                    staged_path, skip_media_tags=True
                                )
                        cached_doc_tuple = (
                            base_dir,
                            orig_rel_path,
                            doc_file_hash,
                            extracted_text,
                        )

                # Prime shared JevClassifierEngine under canonical eval_abs_path so Phase 1.5
                # hits the cache on abs_path with zero duplicate disk extractions.
                if self.jev_classifier is not None and eval_abs_path:
                    from app.core.jev_classifier import JevClassifierEngine

                    if isinstance(self.jev_classifier, JevClassifierEngine):
                        effective_jev_text: str | None = (
                            extracted_text
                            if (
                                extracted_text
                                and not str(extracted_text).startswith("[STATUS:")
                            )
                            else ("" if did_extract_direct_file else None)
                        )
                        with contextlib.suppress(
                            OSError, ValueError, RuntimeError, TypeError
                        ):
                            self.jev_classifier.classify(
                                staged_path,
                                text_content=effective_jev_text,
                                cache_key_path=eval_abs_path,
                            )

                for ef in forensic_extracted_files:
                    if os.path.exists(ef):
                        with contextlib.suppress(OSError):
                            resilient_remove(ef)
                if staged_path and os.path.exists(staged_path):
                    with contextlib.suppress(OSError):
                        resilient_remove(staged_path)

                wrote_doc = self._finalize_phase0_release(
                    job_id,
                    delete_db_record=record_persisted,
                    cached_document=cached_doc_tuple,
                )
                if pre_staged_record is not None:
                    pre_staged_record["document_cached"] = wrote_doc
                return validate_quarantine_record(
                    {
                        "job_id": job_id,
                        "base_dir": base_dir or "",
                        "original_filepath": orig_rel_path,
                        "staged_filepath": staged_path,
                        "file_hash": current_file_hash or "",
                        "status": "RELEASED",
                        "policy_action": "release",
                        "audit_log": [],
                    }
                )

            if action == "redact":
                rule_type = (
                    getattr(matched_rule, "type", "")
                    or (
                        matched_rule.get("type", "")
                        if isinstance(matched_rule, dict)
                        else ""
                    )
                    if matched_rule
                    else ""
                )
                rule_expr = (
                    getattr(matched_rule, "expression", "")
                    or (
                        matched_rule.get("expression", "")
                        if isinstance(matched_rule, dict)
                        else ""
                    )
                    if matched_rule
                    else ""
                )
                rule_is_regex = (
                    bool(
                        matched_rule.get("regex", False)
                        if isinstance(matched_rule, dict)
                        else getattr(matched_rule, "regex", False)
                    )
                    if matched_rule
                    else False
                )
                rule_case_sensitive = (
                    bool(
                        matched_rule.get("case_sensitive", False)
                        if isinstance(matched_rule, dict)
                        else getattr(matched_rule, "case_sensitive", False)
                    )
                    if matched_rule
                    else False
                )
                extra_regex = (
                    str(rule_expr)
                    if (rule_is_regex or str(rule_type).lower() == "regex")
                    and rule_expr
                    else None
                )

                # Overwrite staged file with format-aware sanitized content.
                # Filesystem OSError propagates to the handler below -> MANUAL_REVIEW_REQUIRED.
                # Binary/PDF files or invalid/unsafe regexes return was_redacted=False and are held intact in quarantine.
                was_redacted = False
                scrubbed_text = ""
                if os.path.exists(staged_path):
                    was_redacted, scrubbed_text = _redact_document_to_path(
                        staged_path,
                        staged_path,
                        extra_regex=extra_regex,
                        case_sensitive=rule_case_sensitive,
                    )

                if not was_redacted:
                    self.db.update_quarantine_status(
                        job_id=job_id,
                        status="QUARANTINED",
                        policy_action="redact",
                        audit_entry={
                            "timestamp": time.time(),
                            "status": "QUARANTINED",
                            "policy_action": "redact",
                            "details": _redaction_hold_details(
                                extra_regex, case_sensitive=rule_case_sensitive
                            ),
                        },
                    )
                    res_hold = self.db.get_quarantine_record(job_id)
                    if isinstance(res_hold, dict):
                        return validate_quarantine_record(res_hold)
                    record["status"] = "QUARANTINED"
                    record["policy_action"] = "redact"
                    return validate_quarantine_record(record)

                # If vector exists in DB, scrub and purge vector
                if record.get("file_hash"):
                    try:
                        if hasattr(self.db, "_purge_document_vector"):
                            self.db._purge_document_vector(base_dir, orig_rel_path)
                        else:
                            vec = self.db.get_document_vector(
                                base_dir, orig_rel_path, exclude_sensitive=False
                            )
                            if vec:
                                zero_vector_buffer(vec)
                    except Exception:
                        logger.warning(
                            f"Failed to scrub document vector for '{orig_rel_path}'",
                            exc_info=True,
                        )

                # Log REDACTED transition
                self.db.update_quarantine_status(
                    job_id=job_id,
                    status="REDACTED",
                    policy_action="redact",
                    audit_entry={
                        "timestamp": time.time(),
                        "status": "REDACTED",
                        "details": "PII scrubbing completed; sensitive tokens sanitized",
                    },
                )

                # Release document to target folder
                dest_dir = self.resolve_safe_target_dir(
                    base_dir, target_subfolder, default_subfolder="Redacted_Documents"
                )
                dest_subfolder = safe_relpath(dest_dir, base_dir).replace("\\", "/")
                if dest_subfolder == ".":
                    dest_subfolder = ""
                os.makedirs(dest_dir, exist_ok=True)
                dest_file_path = os.path.join(dest_dir, target_basename)

                with atomic_quarantine_relocation(
                    staged_path, dest_file_path
                ) as actual_dest:
                    # Transition to RELEASED
                    self.db.update_quarantine_status(
                        job_id=job_id,
                        status="RELEASED",
                        policy_action="redact",
                        audit_entry={
                            "timestamp": time.time(),
                            "status": "RELEASED",
                            "details": f"Sanitized document released to {dest_subfolder}",
                        },
                    )

                    # Upsert sanitized document record in DB
                    final_hash = (
                        resilient_file_hash(actual_dest)
                        if os.path.exists(actual_dest)
                        else record["file_hash"]
                    )
                    self.db.upsert_document(
                        base_dir,
                        safe_relpath(actual_dest, base_dir).replace("\\", "/"),
                        final_hash,
                        scrubbed_text,
                    )

            elif action == "archive":
                archive_dir = self.resolve_safe_target_dir(
                    base_dir, target_subfolder, default_subfolder="Archive"
                )
                archive_subfolder = safe_relpath(archive_dir, base_dir).replace(
                    "\\", "/"
                )
                if archive_subfolder == ".":
                    archive_subfolder = ""
                os.makedirs(archive_dir, exist_ok=True)
                archive_file_path = os.path.join(archive_dir, target_basename)

                with atomic_quarantine_relocation(staged_path, archive_file_path):
                    self.db.update_quarantine_status(
                        job_id=job_id,
                        status="ARCHIVED",
                        policy_action="archive",
                        audit_entry={
                            "timestamp": time.time(),
                            "status": "ARCHIVED",
                            "details": f"Document archived to {archive_subfolder}",
                        },
                    )

            elif action == "quarantine":
                self.db.update_quarantine_status(
                    job_id=job_id,
                    status="QUARANTINED",
                    policy_action="quarantine",
                    audit_entry={
                        "timestamp": time.time(),
                        "status": "QUARANTINED",
                        "details": "Document retained in quarantine staging for compliance review",
                    },
                )

            elif action == "retain":
                dest_dir = self.resolve_safe_target_dir(
                    base_dir, target_subfolder, default_subfolder="Retained_Documents"
                )
                dest_subfolder = safe_relpath(dest_dir, base_dir).replace("\\", "/")
                if dest_subfolder == ".":
                    dest_subfolder = ""
                os.makedirs(dest_dir, exist_ok=True)
                dest_file_path = os.path.join(dest_dir, target_basename)

                with atomic_quarantine_relocation(staged_path, dest_file_path):
                    self.db.update_quarantine_status(
                        job_id=job_id,
                        status="RELEASED",
                        policy_action="retain",
                        audit_entry={
                            "timestamp": time.time(),
                            "status": "RELEASED",
                            "details": f"Document retained and released to {dest_subfolder}",
                        },
                    )

            elif action == "unarchive":
                dest_dir = self.resolve_safe_target_dir(
                    base_dir, target_subfolder, default_subfolder=""
                )
                os.makedirs(dest_dir, exist_ok=True)

                unpacked_child_files = []
                try:
                    unpacked_child_files = self.forensic_scanner.unpack_archive(
                        staged_path, dest_dir
                    )
                except ArchiveSafetyError as ase:
                    logger.warning(
                        f"Archive safety limit error during unarchive action in job {job_id}: {ase}"
                    )
                    return self._route_job_to_dlq(
                        job_id=job_id,
                        error_message=f"Archive safety violation during unarchive: {ase}",
                        audit_details=f"Unarchive policy action aborted: {ase}",
                    )

                post_action = (
                    (
                        getattr(matched_rule, "post_unarchive_action", None)
                        or (
                            matched_rule.get("post_unarchive_action")
                            if isinstance(matched_rule, dict)
                            else None
                        )
                        or getattr(matched_rule, "post_action", None)
                        or (
                            matched_rule.get("post_action")
                            if isinstance(matched_rule, dict)
                            else None
                        )
                        or getattr(matched_rule, "archive_action", None)
                        or (
                            matched_rule.get("archive_action")
                            if isinstance(matched_rule, dict)
                            else None
                        )
                    )
                    or "delete"
                ).lower()

                orig_full_path = os.path.join(base_dir, orig_rel_path)

                if post_action in ("move", "archive", "relocate"):
                    archive_target = (
                        getattr(matched_rule, "post_unarchive_target", None)
                        or (
                            matched_rule.get("post_unarchive_target")
                            if isinstance(matched_rule, dict)
                            else None
                        )
                        or getattr(matched_rule, "archive_target", None)
                        or (
                            matched_rule.get("archive_target")
                            if isinstance(matched_rule, dict)
                            else None
                        )
                    )
                    archive_dir = self.resolve_safe_target_dir(
                        base_dir, archive_target, default_subfolder="Archive"
                    )
                    os.makedirs(archive_dir, exist_ok=True)
                    archive_file_path = os.path.join(
                        archive_dir, os.path.basename(orig_rel_path)
                    )
                    if os.path.exists(staged_path):
                        with atomic_quarantine_relocation(
                            staged_path, archive_file_path
                        ):
                            pass
                    if os.path.exists(orig_full_path) and os.path.abspath(
                        orig_full_path
                    ) != os.path.abspath(archive_file_path):
                        resilient_remove(orig_full_path)
                elif post_action in ("retain", "keep"):
                    if os.path.exists(staged_path):
                        if not os.path.exists(orig_full_path):
                            shutil.copy2(staged_path, orig_full_path)
                        resilient_remove(staged_path)
                else:
                    backup_archive_path = os.path.join(
                        overwrite_backup_dir(base_dir, job_id),
                        "unarchive_src",
                        orig_rel_path,
                    )
                    if os.path.exists(orig_full_path):
                        resilient_move(orig_full_path, backup_archive_path)
                        if os.path.exists(staged_path):
                            resilient_remove(staged_path)
                    elif os.path.exists(staged_path):
                        resilient_move(staged_path, backup_archive_path)

                dest_subfolder = safe_relpath(dest_dir, base_dir).replace("\\", "/")
                if dest_subfolder == ".":
                    dest_subfolder = ""

                self.db.update_quarantine_status(
                    job_id=job_id,
                    status="UNARCHIVED",
                    policy_action="unarchive",
                    audit_entry={
                        "timestamp": time.time(),
                        "status": "UNARCHIVED",
                        "policy_action": "unarchive",
                        "details": f"Archive extracted ({len(unpacked_child_files)} files) to '{dest_subfolder or '.'}'; source archive action: {post_action}",
                        "unpacked_files": unpacked_child_files,
                        "post_action": post_action,
                    },
                )

            else:
                # Default release to original relative location when no explicit
                # lifecycle action matched so actionless routing policies never
                # create duplicate copies before SortPipeline runs.
                effective_subfolder = target_subfolder if action else None
                dest_dir = self.resolve_safe_target_dir(
                    base_dir, effective_subfolder, default_subfolder=""
                )
                dest_subfolder = safe_relpath(dest_dir, base_dir).replace("\\", "/")
                if dest_subfolder == ".":
                    dest_subfolder = ""
                os.makedirs(dest_dir, exist_ok=True)
                dest_file_path = (
                    os.path.join(base_dir, orig_rel_path)
                    if not action
                    else os.path.join(dest_dir, target_basename)
                )

                # Releasing back over the unchanged original (the daemon stages a
                # copy and leaves the original in place): keep the original rather
                # than relocating the staged copy to a free `<name>_1` (#907).
                release_source = staged_path
                if self._is_same_content(staged_path, dest_file_path):
                    release_source = None

                os.makedirs(os.path.dirname(dest_file_path) or dest_dir, exist_ok=True)
                with atomic_quarantine_relocation(
                    release_source, dest_file_path
                ) as actual_dest:
                    self.db.update_quarantine_status(
                        job_id=job_id,
                        status="RELEASED",
                        policy_action="release",
                        audit_entry={
                            "timestamp": time.time(),
                            "status": "RELEASED",
                            "details": f"Document released from quarantine to {dest_file_path}",
                        },
                    )
                    final_hash = (
                        resilient_file_hash(actual_dest)
                        if os.path.exists(actual_dest)
                        else record["file_hash"]
                    )
                    self.db.upsert_document(
                        base_dir,
                        safe_relpath(actual_dest, base_dir).replace("\\", "/"),
                        final_hash,
                        str(extracted_text),
                    )
                _restore_released_posix_mode(actual_dest, record)
                self._sync_move_ledger_for_quarantine_action(
                    staged_path,
                    mode="relocated",
                    dest_file_path=actual_dest,
                )
                if release_source is None and os.path.exists(staged_path):
                    resilient_remove(staged_path)

            res = self.db.get_quarantine_record(job_id)
            if isinstance(res, dict):
                if action == "unarchive" and "unpacked_child_files" in locals():
                    res["unpacked_files"] = unpacked_child_files
                return validate_quarantine_record(res)
            record["status"] = "UNARCHIVED" if action == "unarchive" else "RELEASED"
            record["policy_action"] = action or "release"
            if action == "unarchive" and "unpacked_child_files" in locals():
                record["unpacked_files"] = unpacked_child_files
            return validate_quarantine_record(record)

        except TimeoutError as te:
            logger.error(f"Quarantine worker timeout for job {job_id}: {te}")
            err_msg = str(te)
            return self._route_job_to_dlq(
                job_id=job_id,
                error_message=err_msg,
                audit_details=f"Worker timeout exceeded: {err_msg}. Routed to Dead-Letter Queue.",
                ensure_inspection=_ensure_in_inspection,
                suppress_ensure_errors=True,
            )

        except Exception as e:
            logger.error(
                f"Error processing quarantine job {job_id}: {e}", exc_info=True
            )
            err_msg = str(e)
            return self._route_job_to_dlq(
                job_id=job_id,
                error_message=err_msg,
                audit_details=f"Inspection failed with error: {err_msg}",
                ensure_inspection=_ensure_in_inspection,
                suppress_ensure_errors=True,
            )

    def _run_quarantine_batch(
        self,
        job_ids: Sequence[str],
        *,
        action_label: str,
        handler: Callable[[str], Any],
        on_error: Callable[[str, Exception], None] | None = None,
        deduplicate: bool = True,
    ) -> list[Any]:
        """Run a per-job quarantine batch handler with deduplication and failure isolation."""
        unique_ids = list(dict.fromkeys(job_ids)) if deduplicate else list(job_ids)
        results: list[Any] = []
        for job_id in unique_ids:
            try:
                results.append(handler(job_id))
            except Exception as e:
                logger.error(
                    f"Batch {action_label} failure for job ID '{job_id}': {e}",
                    exc_info=True,
                )
                if on_error is not None:
                    on_error(job_id, e)
                results.append(
                    {
                        "job_id": job_id,
                        "status": "FAILED",
                        "error": str(e),
                    }
                )
        return results

    def _commit_batch_chunk(
        self,
        *,
        action_label: str,
        chunk_results: list[dict[str, Any]],
        chunk_status_updates: list[dict[str, Any]],
        chunk_ledger_actions: list[tuple[str | None, str, str | None]],
        chunk_rollbacks: list[dict[str, Any]],
        chunk_affected_job_ids: set[str],
        chunk_post_commit_chmod: list[tuple[str, dict[str, Any]]],
        chunk_post_commit_removals: Sequence[str] = (),
    ) -> None:
        """Commit a chunk of batch status/ledger updates, rolling back files on failure."""
        if not (chunk_status_updates or chunk_ledger_actions):
            return
        try:
            self._sync_move_ledger_for_quarantine_actions(
                chunk_ledger_actions,
                status_updates=chunk_status_updates,
            )
        except Exception as commit_err:
            logger.error(
                "Batch %s chunk commit failed for %d item(s): %s",
                action_label,
                len(chunk_status_updates),
                commit_err,
                exc_info=True,
            )
            self._rollback_chunk_relocations(chunk_rollbacks)
            for res_idx, item in enumerate(chunk_results):
                failed_job_id = item.get("job_id")
                if isinstance(failed_job_id, str) and (
                    failed_job_id in chunk_affected_job_ids
                ):
                    chunk_results[res_idx] = {
                        "job_id": failed_job_id,
                        "status": "FAILED",
                        "error": str(commit_err),
                    }
        else:
            for dest_path, rec in chunk_post_commit_chmod:
                _restore_released_posix_mode(dest_path, rec)
            for remove_path in chunk_post_commit_removals:
                with contextlib.suppress(OSError, RuntimeError, ValueError):
                    resilient_remove(remove_path)

    def _prepare_batch_record(
        self,
        job_id: str,
        *,
        prefetched_records: dict[str, dict[str, Any]] | None,
        target_status: str,
        already_details: str,
        conflicting_status: str,
        conflict_error: str,
        fallback_filename: str,
    ) -> tuple[
        tuple[dict[str, Any], str, str, str | None] | None,
        dict[str, Any] | None,
    ]:
        """Fetch a quarantine record, enforce terminal-state guards, and resolve paths."""
        record = (
            prefetched_records.get(job_id)
            if prefetched_records is not None
            else self.db.get_quarantine_record(job_id)
        )
        if not record:
            return None, {
                "job_id": job_id,
                "status": "FAILED",
                "error": f"Quarantine record not found for job ID '{job_id}'",
            }

        if record.get("status") == target_status:
            return None, {
                "job_id": job_id,
                "status": target_status,
                "details": already_details,
            }

        if record.get("status") == conflicting_status:
            return None, {
                "job_id": job_id,
                "status": "FAILED",
                "error": conflict_error,
            }

        base_dir = record.get("base_dir") or ""
        orig_rel = record.get("original_filepath") or fallback_filename
        effective_base = os.path.abspath(base_dir) if base_dir else os.getcwd()
        staged_path = _resolve_staged_path(
            record.get("staged_filepath"), effective_base
        )
        return (record, effective_base, orig_rel, staged_path), None

    def _check_protected_destination(
        self,
        *,
        job_id: str,
        candidate_dest: str,
        effective_base: str,
        action_name: str,
        scan_filter_cache: dict[str, Any] | None = None,
        settings_cache: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        """Return a FAILED result dict when ``candidate_dest`` is inside ``PROTECTED_PATHS``."""
        is_protected = (
            self._is_protected_destination_cached(
                candidate_dest,
                effective_base,
                scan_filter_cache,
                settings_cache,
            )
            if scan_filter_cache is not None and settings_cache is not None
            else self._is_protected_destination(candidate_dest, effective_base)
        )
        if not is_protected:
            return None
        return {
            "job_id": job_id,
            "status": "FAILED",
            "error": (
                f"{action_name} destination '{candidate_dest}' is inside a "
                "protected path (PROTECTED_PATHS)"
            ),
        }

    def _relocate_staged_file(
        self,
        *,
        job_id: str,
        record: dict[str, Any],
        staged_path: str,
        candidate_dest: str,
        target_parent: str,
        effective_base: str,
        conflict_policy: str,
        status: str,
        build_audit_entry: Callable[[str], dict[str, Any]],
        policy_action: str | None = None,
        use_batch_commit: bool = False,
        chunk_rollbacks: list[dict[str, Any]] | None = None,
        chunk_status_updates: list[dict[str, Any]] | None = None,
        chunk_post_commit_chmod: list[tuple[str, dict[str, Any]]] | None = None,
    ) -> str:
        """Relocate a staged file with conflict handling, audit update, and POSIX mode restore."""
        os.makedirs(target_parent, exist_ok=True)
        if use_batch_commit:
            actual_dest, rollback_info = self._relocate_for_batch_chunk(
                job_id=job_id,
                staged_path=staged_path,
                candidate_dest=candidate_dest,
                target_parent=target_parent,
                effective_base=effective_base,
                conflict_policy=conflict_policy,
            )
            status_update: dict[str, Any] = {
                "job_id": job_id,
                "status": status,
                "audit_entry": build_audit_entry(actual_dest),
            }
            if policy_action is not None:
                status_update["policy_action"] = policy_action
            if chunk_rollbacks is not None:
                chunk_rollbacks.append(rollback_info)
            if chunk_status_updates is not None:
                chunk_status_updates.append(status_update)
            if chunk_post_commit_chmod is not None:
                chunk_post_commit_chmod.append((actual_dest, record))
            return actual_dest

        def _record_status(relocated_dest: str) -> None:
            if policy_action is not None:
                self.db.update_quarantine_status(
                    job_id=job_id,
                    status=status,
                    policy_action=policy_action,
                    audit_entry=build_audit_entry(relocated_dest),
                )
            else:
                self.db.update_quarantine_status(
                    job_id=job_id,
                    status=status,
                    audit_entry=build_audit_entry(relocated_dest),
                )

        actual_dest = self._relocate_with_conflict_policy(
            job_id=job_id,
            staged_path=staged_path,
            candidate_dest=candidate_dest,
            target_parent=target_parent,
            effective_base=effective_base,
            conflict_policy=conflict_policy,
            on_relocated=_record_status,
        )
        _restore_released_posix_mode(actual_dest, record)
        return actual_dest

    def process_quarantine_batch(
        self, job_ids: list[str], timeout_override: float | None = None
    ) -> list[Any]:
        """Execute forensic scanning and policy evaluation for a batch of quarantine job IDs.

        Guarantees isolated record execution so individual job failures do not halt
        remaining batch operations.
        """
        return self._run_quarantine_batch(
            job_ids,
            action_label="process",
            handler=lambda job_id: self.process_quarantine_job(
                job_id, timeout_override=timeout_override
            ),
        )

    def release_quarantine_batch(
        self,
        job_ids: list[str],
        dest_dir: str | None = None,
        conflict_policy: str | None = None,
        allow_external: bool = False,
        **kwargs: Any,
    ) -> list[dict[str, Any]]:
        """Release a batch of quarantined items to target destination directories.

        Guarantees isolated atomic file relocations and individual audit logging.
        """
        if isinstance(conflict_policy, bool):
            allow_external = conflict_policy
            conflict_policy = None
        allow_external = allow_external or kwargs.get("allow_external_dest", False)

        if conflict_policy is not None:
            normalized_explicit = str(conflict_policy).strip().lower()
            if normalized_explicit not in ("rename", "skip", "overwrite"):
                raise ValueError(
                    f"Invalid conflict policy: '{conflict_policy}'. Expected 'rename', 'skip', or 'overwrite'."
                )

        results: list[dict[str, Any]] = []
        pending_ledger_actions: list[tuple[str | None, str, str | None]] = []
        unique_ids = list(dict.fromkeys(job_ids))
        prefetched_records = self._prefetch_quarantine_records(unique_ids)
        use_batch_commit = self._can_batch_commit_quarantine_updates()
        settings_cache: dict[str, Any] = {}
        policy_cache: dict[str, str] = {}
        scan_filter_cache: dict[str, Any] = {}
        chunk_size = self._BATCH_COMMIT_CHUNK_SIZE

        for chunk_start in range(0, len(unique_ids), chunk_size):
            chunk_ids = unique_ids[chunk_start : chunk_start + chunk_size]
            chunk_status_updates: list[dict[str, Any]] = []
            chunk_ledger_actions: list[tuple[str | None, str, str | None]] = []
            chunk_rollbacks: list[dict[str, Any]] = []
            chunk_affected_job_ids: set[str] = set()
            chunk_post_commit_chmod: list[tuple[str, dict[str, Any]]] = []
            current_record: dict[str, Any] | None = None

            def _record_manual_review(
                job_id: str,
                err_msg: str,
                *,
                suppress_errors: bool = False,
                _chunk_status_updates: list[dict[str, Any]] = chunk_status_updates,
            ) -> None:
                audit_entry = {
                    "timestamp": time.time(),
                    "status": "MANUAL_REVIEW_REQUIRED",
                    "details": f"Batch release failed: {err_msg}",
                }
                if use_batch_commit:
                    _chunk_status_updates.append(
                        {
                            "job_id": job_id,
                            "status": "MANUAL_REVIEW_REQUIRED",
                            "error_message": err_msg,
                            "audit_entry": audit_entry,
                        }
                    )
                elif suppress_errors:
                    with contextlib.suppress(
                        OSError, RuntimeError, ValueError, TypeError, *DB_ERRORS
                    ):
                        self.db.update_quarantine_status(
                            job_id=job_id,
                            status="MANUAL_REVIEW_REQUIRED",
                            error_message=err_msg,
                            audit_entry=audit_entry,
                        )
                else:
                    self.db.update_quarantine_status(
                        job_id=job_id,
                        status="MANUAL_REVIEW_REQUIRED",
                        error_message=err_msg,
                        audit_entry=audit_entry,
                    )

            def _handle_release(
                job_id: str,
                *,
                _chunk_status_updates: list[dict[str, Any]] = chunk_status_updates,
                _chunk_ledger_actions: list[
                    tuple[str | None, str, str | None]
                ] = chunk_ledger_actions,
                _chunk_rollbacks: list[dict[str, Any]] = chunk_rollbacks,
                _chunk_affected_job_ids: set[str] = chunk_affected_job_ids,
                _chunk_post_commit_chmod: list[
                    tuple[str, dict[str, Any]]
                ] = chunk_post_commit_chmod,
            ) -> dict[str, Any]:
                nonlocal current_record
                current_record = None
                prepared, early_result = self._prepare_batch_record(
                    job_id,
                    prefetched_records=prefetched_records,
                    target_status="RELEASED",
                    already_details=f"Quarantine job '{job_id}' is already released",
                    conflicting_status="DISMISSED",
                    conflict_error=f"Cannot release dismissed quarantine job '{job_id}'",
                    fallback_filename="released_file",
                )
                if early_result is not None or prepared is None:
                    return early_result or {
                        "job_id": job_id,
                        "status": "FAILED",
                        "error": f"Quarantine record not found for job ID '{job_id}'",
                    }

                record, effective_base, orig_rel, staged_path = prepared
                current_record = record
                normalized_conflict_policy = self._get_cached_conflict_policy(
                    conflict_policy, effective_base, policy_cache, settings_cache
                )

                raw_staged_path = record.get("staged_filepath")
                if not staged_path or not os.path.exists(staged_path):
                    err_msg = f"Staged file missing at '{raw_staged_path}'"
                    _record_manual_review(job_id, err_msg)
                    return {
                        "job_id": job_id,
                        "status": "FAILED",
                        "error": err_msg,
                    }

                target_parent, candidate_dest = self._resolve_release_candidate_path(
                    effective_base, orig_rel, dest_dir
                )

                if not allow_external and not is_subpath_or_equal(
                    target_parent, effective_base
                ):
                    err_msg = (
                        f"Release destination directory '{target_parent}' escapes "
                        f"base directory boundary '{effective_base}'"
                    )
                    _record_manual_review(job_id, err_msg)
                    return {
                        "job_id": job_id,
                        "status": "FAILED",
                        "error": err_msg,
                    }

                protected_err = self._check_protected_destination(
                    job_id=job_id,
                    candidate_dest=candidate_dest,
                    effective_base=effective_base,
                    action_name="Release",
                    scan_filter_cache=scan_filter_cache,
                    settings_cache=settings_cache,
                )
                if protected_err is not None:
                    return protected_err

                approved_hash = None
                with contextlib.suppress(OSError, RuntimeError, ValueError):
                    approved_hash = resilient_file_hash(staged_path)
                if not approved_hash:
                    approved_hash = record.get("file_hash")

                def _build_release_audit(
                    relocated_dest: str,
                    *,
                    _approved_hash: str | None = approved_hash,
                ) -> dict[str, Any]:
                    entry: dict[str, Any] = {
                        "timestamp": time.time(),
                        "status": "RELEASED",
                        "details": f"Released from quarantine modal review to {relocated_dest}",
                        "user_approved_release": True,
                    }
                    if _approved_hash:
                        entry["approved_file_hash"] = _approved_hash
                    return entry

                actual_dest = self._relocate_staged_file(
                    job_id=job_id,
                    record=record,
                    staged_path=staged_path,
                    candidate_dest=candidate_dest,
                    target_parent=target_parent,
                    effective_base=effective_base,
                    conflict_policy=normalized_conflict_policy,
                    status="RELEASED",
                    policy_action="release",
                    build_audit_entry=_build_release_audit,
                    use_batch_commit=use_batch_commit,
                    chunk_rollbacks=_chunk_rollbacks,
                    chunk_status_updates=_chunk_status_updates,
                    chunk_post_commit_chmod=_chunk_post_commit_chmod,
                )

                if use_batch_commit:
                    _chunk_ledger_actions.append(
                        (staged_path, "relocated", actual_dest)
                    )
                    _chunk_affected_job_ids.add(job_id)
                else:
                    pending_ledger_actions.append(
                        (staged_path, "relocated", actual_dest)
                    )

                return {
                    "job_id": job_id,
                    "status": "RELEASED",
                    "destination": actual_dest,
                }

            def _on_release_error(job_id: str, exc: Exception) -> None:
                if use_batch_commit:
                    if current_record is not None and current_record.get(
                        "status"
                    ) not in ("RELEASED", "DISMISSED"):
                        _record_manual_review(job_id, str(exc))
                else:
                    _record_manual_review(job_id, str(exc), suppress_errors=True)

            chunk_results: list[dict[str, Any]] = self._run_quarantine_batch(
                chunk_ids,
                action_label="release",
                handler=_handle_release,
                on_error=_on_release_error,
                deduplicate=False,
            )

            if use_batch_commit:
                self._commit_batch_chunk(
                    action_label="release",
                    chunk_results=chunk_results,
                    chunk_status_updates=chunk_status_updates,
                    chunk_ledger_actions=chunk_ledger_actions,
                    chunk_rollbacks=chunk_rollbacks,
                    chunk_affected_job_ids=chunk_affected_job_ids,
                    chunk_post_commit_chmod=chunk_post_commit_chmod,
                )
            results.extend(chunk_results)

        if not use_batch_commit and pending_ledger_actions:
            self._sync_move_ledger_for_quarantine_actions(pending_ledger_actions)
        return results

    def preview_release_quarantine_batch(
        self,
        job_ids: list[str],
        dest_dir: str | None = None,
        conflict_policy: str | None = None,
        allow_external: bool = False,
        **kwargs: Any,
    ) -> list[dict[str, Any]]:
        """Preview releasing a batch of quarantine records without mutating files or DB.

        Reuses live record-existence, terminal-state (``RELEASED`` / ``DISMISSED``),
        staged-file existence, external-destination boundary, and protected-destination
        validation so dry-run results match live checks.
        """
        if isinstance(conflict_policy, bool):
            allow_external = conflict_policy
            conflict_policy = None
        allow_external = allow_external or kwargs.get("allow_external_dest", False)

        if conflict_policy is not None:
            normalized_explicit = str(conflict_policy).strip().lower()
            if normalized_explicit not in ("rename", "skip", "overwrite"):
                raise ValueError(
                    f"Invalid conflict policy: '{conflict_policy}'. Expected 'rename', 'skip', or 'overwrite'."
                )

        unique_ids = list(dict.fromkeys(job_ids))
        prefetched_records = self._prefetch_quarantine_records(unique_ids)
        settings_cache: dict[str, Any] = {}
        policy_cache: dict[str, str] = {}
        scan_filter_cache: dict[str, Any] = {}
        results: list[dict[str, Any]] = []

        for job_id in unique_ids:
            prepared, early_result = self._prepare_batch_record(
                job_id,
                prefetched_records=prefetched_records,
                target_status="RELEASED",
                already_details=f"Quarantine job '{job_id}' is already released",
                conflicting_status="DISMISSED",
                conflict_error=f"Cannot release dismissed quarantine job '{job_id}'",
                fallback_filename="released_file",
            )
            if early_result is not None or prepared is None:
                results.append(
                    dict(
                        early_result
                        or {
                            "job_id": job_id,
                            "status": "FAILED",
                            "error": f"Quarantine record not found for job ID '{job_id}'",
                        }
                    )
                )
                continue

            record, effective_base, orig_rel, staged_path = prepared
            normalized_conflict_policy = self._get_cached_conflict_policy(
                conflict_policy, effective_base, policy_cache, settings_cache
            )

            raw_staged_path = record.get("staged_filepath")
            if not staged_path or not os.path.exists(staged_path):
                results.append(
                    {
                        "job_id": job_id,
                        "status": "FAILED",
                        "error": f"Staged file missing at '{raw_staged_path}'",
                    }
                )
                continue

            target_parent, candidate_dest = self._resolve_release_candidate_path(
                effective_base, orig_rel, dest_dir
            )

            if not allow_external and not is_subpath_or_equal(
                target_parent, effective_base
            ):
                results.append(
                    {
                        "job_id": job_id,
                        "status": "FAILED",
                        "error": (
                            f"Release destination directory '{target_parent}' escapes "
                            f"base directory boundary '{effective_base}'"
                        ),
                    }
                )
                continue

            protected_err = self._check_protected_destination(
                job_id=job_id,
                candidate_dest=candidate_dest,
                effective_base=effective_base,
                action_name="Release",
                scan_filter_cache=scan_filter_cache,
                settings_cache=settings_cache,
            )
            if protected_err is not None:
                results.append(dict(protected_err))
                continue

            results.append(
                {
                    "job_id": job_id,
                    "status": str(record.get("status") or "QUARANTINED"),
                    "original_filepath": record.get("original_filepath"),
                    "staged_filepath": staged_path,
                    "destination": candidate_dest,
                    "conflict_policy": normalized_conflict_policy,
                }
            )

        return results

    def preview_dismiss_quarantine_batch(
        self,
        job_ids: list[str],
        *,
        disposition: str = "restore",
    ) -> list[dict[str, Any]]:
        """Preview dismissing a batch of quarantine records without mutating files or DB.

        Reuses live record-existence, terminal-state (``DISMISSED`` / ``RELEASED``),
        and protected-destination validation so dry-run results match live checks.
        """
        normalized_disposition = str(disposition or "restore").strip().lower()
        if normalized_disposition not in ("restore", "trash"):
            raise ValueError(
                f"Invalid dismiss disposition: '{disposition}'. Expected 'restore' or 'trash'."
            )

        unique_ids = list(dict.fromkeys(job_ids))
        prefetched_records = self._prefetch_quarantine_records(unique_ids)
        settings_cache: dict[str, Any] = {}
        scan_filter_cache: dict[str, Any] = {}
        results: list[dict[str, Any]] = []

        for job_id in unique_ids:
            prepared, early_result = self._prepare_batch_record(
                job_id,
                prefetched_records=prefetched_records,
                target_status="DISMISSED",
                already_details=f"Quarantine job '{job_id}' is already dismissed",
                conflicting_status="RELEASED",
                conflict_error=f"Cannot dismiss already released quarantine job '{job_id}'",
                fallback_filename="restored_file",
            )
            if early_result is not None or prepared is None:
                entry = dict(
                    early_result
                    or {
                        "job_id": job_id,
                        "status": "FAILED",
                        "error": f"Quarantine record not found for job ID '{job_id}'",
                    }
                )
                entry["disposition"] = normalized_disposition
                results.append(entry)
                continue

            record, effective_base, orig_rel, _staged_path = prepared
            if normalized_disposition == "restore":
                _target_parent, candidate_dest = self._resolve_release_candidate_path(
                    effective_base, orig_rel, None
                )
                protected_err = self._check_protected_destination(
                    job_id=job_id,
                    candidate_dest=candidate_dest,
                    effective_base=effective_base,
                    action_name="Restore",
                    scan_filter_cache=scan_filter_cache,
                    settings_cache=settings_cache,
                )
                if protected_err is not None:
                    entry = dict(protected_err)
                    entry["disposition"] = normalized_disposition
                    results.append(entry)
                    continue

            results.append(
                {
                    "job_id": job_id,
                    "status": str(record.get("status") or "QUARANTINED"),
                    "disposition": normalized_disposition,
                    "original_filepath": record.get("original_filepath"),
                    "staged_filepath": record.get("staged_filepath"),
                }
            )

        return results

    def dismiss_quarantine_batch(
        self,
        job_ids: list[str],
        *,
        disposition: str = "restore",
        conflict_policy: str | None = None,
        trash_fn: Callable[[str], Any] | None = None,
    ) -> list[dict[str, Any]]:
        """Dismiss a batch of quarantine records with explicit file disposition (restore or OS Trash)."""
        normalized_disposition = str(disposition or "restore").strip().lower()
        if normalized_disposition not in ("restore", "trash"):
            raise ValueError(
                f"Invalid dismiss disposition: '{disposition}'. Expected 'restore' or 'trash'."
            )

        results: list[dict[str, Any]] = []
        pending_ledger_actions: list[tuple[str | None, str, str | None]] = []
        unique_ids = list(dict.fromkeys(job_ids))
        prefetched_records = self._prefetch_quarantine_records(unique_ids)
        use_batch_commit = self._can_batch_commit_quarantine_updates()
        settings_cache: dict[str, Any] = {}
        policy_cache: dict[str, str] = {}
        scan_filter_cache: dict[str, Any] = {}
        chunk_size = self._BATCH_COMMIT_CHUNK_SIZE

        for chunk_start in range(0, len(unique_ids), chunk_size):
            chunk_ids = unique_ids[chunk_start : chunk_start + chunk_size]
            chunk_status_updates: list[dict[str, Any]] = []
            chunk_ledger_actions: list[tuple[str | None, str, str | None]] = []
            chunk_rollbacks: list[dict[str, Any]] = []
            chunk_affected_job_ids: set[str] = set()
            chunk_post_commit_chmod: list[tuple[str, dict[str, Any]]] = []
            chunk_post_commit_removals: list[str] = []

            def _handle_dismiss(
                job_id: str,
                *,
                _chunk_status_updates: list[dict[str, Any]] = chunk_status_updates,
                _chunk_ledger_actions: list[
                    tuple[str | None, str, str | None]
                ] = chunk_ledger_actions,
                _chunk_rollbacks: list[dict[str, Any]] = chunk_rollbacks,
                _chunk_affected_job_ids: set[str] = chunk_affected_job_ids,
                _chunk_post_commit_chmod: list[
                    tuple[str, dict[str, Any]]
                ] = chunk_post_commit_chmod,
                _chunk_post_commit_removals: list[str] = chunk_post_commit_removals,
            ) -> dict[str, Any]:
                prepared, early_result = self._prepare_batch_record(
                    job_id,
                    prefetched_records=prefetched_records,
                    target_status="DISMISSED",
                    already_details=f"Quarantine job '{job_id}' is already dismissed",
                    conflicting_status="RELEASED",
                    conflict_error=f"Cannot dismiss already released quarantine job '{job_id}'",
                    fallback_filename="restored_file",
                )
                if early_result is not None or prepared is None:
                    return early_result or {
                        "job_id": job_id,
                        "status": "FAILED",
                        "error": f"Quarantine record not found for job ID '{job_id}'",
                    }

                record, effective_base, orig_rel, staged_path = prepared
                has_staged_file = bool(staged_path and os.path.exists(staged_path))

                if normalized_disposition == "trash":
                    if has_staged_file and staged_path:
                        ok, trash_err = send_to_os_trash(staged_path, trash_fn=trash_fn)
                        if not ok:
                            err_msg = f"Could not move staged copy to OS Trash: {trash_err or 'unknown error'}"
                            return {
                                "job_id": job_id,
                                "status": "FAILED",
                                "error": err_msg,
                            }

                    trash_audit = {
                        "timestamp": time.time(),
                        "status": "DISMISSED",
                        "disposition": "trash",
                        "details": (
                            f"Dismissed manually via quarantine vault modal review; moved staged copy to OS Trash ({staged_path})"
                            if has_staged_file
                            else "Dismissed manually via quarantine vault modal review (staged copy already absent)"
                        ),
                    }
                    if use_batch_commit:
                        _chunk_status_updates.append(
                            {
                                "job_id": job_id,
                                "status": "DISMISSED",
                                "audit_entry": trash_audit,
                            }
                        )
                        _chunk_ledger_actions.append((staged_path, "trash", None))
                        _chunk_affected_job_ids.add(job_id)
                    else:
                        self.db.update_quarantine_status(
                            job_id=job_id,
                            status="DISMISSED",
                            audit_entry=trash_audit,
                        )
                        pending_ledger_actions.append((staged_path, "trash", None))
                    item_res: dict[str, Any] = {
                        "job_id": job_id,
                        "status": "DISMISSED",
                        "disposition": "trash",
                    }
                    if has_staged_file and staged_path:
                        item_res["trashed_path"] = staged_path
                    return item_res

                # disposition == "restore"
                target_parent, candidate_dest = self._resolve_release_candidate_path(
                    effective_base, orig_rel, None
                )
                protected_err = self._check_protected_destination(
                    job_id=job_id,
                    candidate_dest=candidate_dest,
                    effective_base=effective_base,
                    action_name="Restore",
                    scan_filter_cache=scan_filter_cache,
                    settings_cache=settings_cache,
                )
                if protected_err is not None:
                    return protected_err

                actual_dest: str | None = None
                if has_staged_file and staged_path:
                    normalized_conflict_policy = self._get_cached_conflict_policy(
                        conflict_policy,
                        effective_base,
                        policy_cache,
                        settings_cache,
                    )
                    os.makedirs(target_parent, exist_ok=True)
                    if self._is_same_content(staged_path, candidate_dest):
                        # Original file already exists identically in place; remove staged duplicate.
                        same_audit = {
                            "timestamp": time.time(),
                            "status": "DISMISSED",
                            "disposition": "restore",
                            "destination": candidate_dest,
                            "details": f"Dismissed manually via quarantine vault modal review; original already at {candidate_dest}, removed staged copy",
                        }
                        if use_batch_commit:
                            _chunk_status_updates.append(
                                {
                                    "job_id": job_id,
                                    "status": "DISMISSED",
                                    "audit_entry": same_audit,
                                }
                            )
                            _chunk_post_commit_removals.append(staged_path)
                        else:
                            self.db.update_quarantine_status(
                                job_id=job_id,
                                status="DISMISSED",
                                audit_entry=same_audit,
                            )
                            resilient_remove(staged_path)
                        actual_dest = candidate_dest
                    else:

                        def _build_dismiss_restore_audit(
                            relocated_dest: str,
                        ) -> dict[str, Any]:
                            return {
                                "timestamp": time.time(),
                                "status": "DISMISSED",
                                "disposition": "restore",
                                "destination": relocated_dest,
                                "details": f"Dismissed manually via quarantine vault modal review; restored file to {relocated_dest}",
                            }

                        actual_dest = self._relocate_staged_file(
                            job_id=job_id,
                            record=record,
                            staged_path=staged_path,
                            candidate_dest=candidate_dest,
                            target_parent=target_parent,
                            effective_base=effective_base,
                            conflict_policy=normalized_conflict_policy,
                            status="DISMISSED",
                            build_audit_entry=_build_dismiss_restore_audit,
                            use_batch_commit=use_batch_commit,
                            chunk_rollbacks=_chunk_rollbacks,
                            chunk_status_updates=_chunk_status_updates,
                            chunk_post_commit_chmod=_chunk_post_commit_chmod,
                        )
                else:
                    absent_audit = {
                        "timestamp": time.time(),
                        "status": "DISMISSED",
                        "disposition": "restore",
                        "details": "Dismissed manually via quarantine vault modal review (staged copy already absent)",
                    }
                    if use_batch_commit:
                        _chunk_status_updates.append(
                            {
                                "job_id": job_id,
                                "status": "DISMISSED",
                                "audit_entry": absent_audit,
                            }
                        )
                    else:
                        self.db.update_quarantine_status(
                            job_id=job_id,
                            status="DISMISSED",
                            audit_entry=absent_audit,
                        )
                    actual_dest = candidate_dest

                if use_batch_commit:
                    _chunk_ledger_actions.append(
                        (staged_path, "relocated", actual_dest)
                    )
                    _chunk_affected_job_ids.add(job_id)
                else:
                    pending_ledger_actions.append(
                        (staged_path, "relocated", actual_dest)
                    )
                restore_res: dict[str, Any] = {
                    "job_id": job_id,
                    "status": "DISMISSED",
                    "disposition": "restore",
                }
                if actual_dest:
                    restore_res["destination"] = actual_dest
                return restore_res

            chunk_results: list[dict[str, Any]] = self._run_quarantine_batch(
                chunk_ids,
                action_label="dismiss",
                handler=_handle_dismiss,
                deduplicate=False,
            )

            if use_batch_commit:
                self._commit_batch_chunk(
                    action_label="dismiss",
                    chunk_results=chunk_results,
                    chunk_status_updates=chunk_status_updates,
                    chunk_ledger_actions=chunk_ledger_actions,
                    chunk_rollbacks=chunk_rollbacks,
                    chunk_affected_job_ids=chunk_affected_job_ids,
                    chunk_post_commit_chmod=chunk_post_commit_chmod,
                    chunk_post_commit_removals=chunk_post_commit_removals,
                )
            results.extend(chunk_results)

        if not use_batch_commit and pending_ledger_actions:
            self._sync_move_ledger_for_quarantine_actions(pending_ledger_actions)
        return results
