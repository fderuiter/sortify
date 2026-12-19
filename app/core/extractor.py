"""Document extraction and processing module.

This module provides utilities to read text from various file formats.
"""

import concurrent.futures
import hashlib
import json
import logging
import os
import sys
import threading
import time
from collections.abc import Callable
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, ConfigDict

from app.core.extractor_strategies import (
    _inspect_callable_params,
    _load_app_settings,
    registry,
)
from app.core.path_utils import safe_relpath
from app.core.progress import emit_progress
from app.core.text_utils import sanitize_text

logger = logging.getLogger(__name__)


def _is_pypdf_not_decrypted_error(exc: BaseException) -> bool:
    """Return True when exc is pypdf.errors.FileNotDecryptedError without importing pypdf."""
    pypdf_errors = sys.modules.get("pypdf.errors")
    if pypdf_errors is None:
        return False
    err_cls = getattr(pypdf_errors, "FileNotDecryptedError", None)
    return isinstance(err_cls, type) and isinstance(exc, err_cls)


class ExtractionStatus(StrEnum):
    """Enumeration of document extraction statuses."""

    SUCCESS = "SUCCESS"
    EMPTY = "EMPTY"
    UNSUPPORTED = "UNSUPPORTED"
    ENCRYPTED = "ENCRYPTED"
    FAILED = "FAILED"
    TIMEOUT = "TIMEOUT"
    SKIPPED = "SKIPPED"
    CANCELLED = "CANCELLED"
    ERROR = "ERROR"
    PROVISIONAL = "PROVISIONAL"


class ExtractionResult(BaseModel):
    """Structured result model for document text extraction."""

    text: str = ""
    status: ExtractionStatus = ExtractionStatus.SUCCESS
    error_message: str | None = None
    truncated: bool = False
    truncation_reason: str | None = None
    truncated_bounds: dict[str, Any] | None = None

    model_config = ConfigDict(extra="allow")

    def dict(self, *args, **kwargs) -> dict[str, Any]:
        """Backward compatibility method for legacy Pydantic v1 callers."""
        return self.model_dump(*args, **kwargs)

    def __str__(self) -> str:
        """Return raw text if successful, or string status marker if non-successful."""
        if self.status == ExtractionStatus.SUCCESS:
            return self.text
        if self.error_message and self.status == ExtractionStatus.ERROR:
            return f"[STATUS:{self.error_message}]"
        return f"[STATUS:{self.status.value}]"

    def __len__(self) -> int:
        """Return length of string representation."""
        return len(str(self))

    def __contains__(self, item: Any) -> bool:
        """Check substring or attribute membership."""
        if isinstance(item, str):
            extra = getattr(self, "__pydantic_extra__", None)
            if hasattr(self, item) or (extra is not None and item in extra):
                return True
            return item in str(self)
        return False

    def __eq__(self, other: Any) -> bool:
        """Evaluate equality against ExtractionResult or string representation."""
        if isinstance(other, ExtractionResult):
            return self.text == other.text and self.status == other.status
        if isinstance(other, str):
            return str(self) == other or (
                self.status != ExtractionStatus.SUCCESS
                and other == f"[STATUS:{self.status.value}]"
            )
        return False

    def __getitem__(self, item: str) -> Any:
        """Support item lookup via bracket syntax for dictionary compatibility."""
        if item == "text":
            return self.text
        if item == "status":
            return self.status
        if item == "error_message":
            return self.error_message
        if item == "truncated":
            return self.truncated
        if item == "truncation_reason":
            return self.truncation_reason
        if item == "truncated_bounds":
            return self.truncated_bounds
        extra = getattr(self, "__pydantic_extra__", None)
        if extra and item in extra:
            return extra[item]
        raise KeyError(item)

    def get(self, item: str, default: Any = None) -> Any:
        """Support dictionary get method."""
        try:
            return self[item]
        except KeyError:
            return default

    def startswith(self, prefix: str, *args, **kwargs) -> bool:
        """Check if string representation starts with prefix."""
        return str(self).startswith(prefix, *args, **kwargs)

    def __bool__(self) -> bool:
        """Evaluate truthiness based on text presence or success status."""
        return bool(self.text) or self.status == ExtractionStatus.SUCCESS


def _get_notification_manager() -> Any:
    """Retrieve the central NotificationManager instance dynamically without architectural layer violations."""
    try:
        import importlib

        mod = importlib.import_module("app.ui.notifications")
        return getattr(mod, "NotificationManager").get_instance()
    except (ImportError, AttributeError):
        return None


def __getattr__(name: str) -> Any:
    """Lazy module attribute resolver for NotificationManager to avoid layer violations."""
    if name == "NotificationManager":
        import importlib

        mod = importlib.import_module("app.ui.notifications")
        return getattr(mod, "NotificationManager")
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


_IMAGE_OCR_EXTENSIONS: frozenset[str] = frozenset(
    {".png", ".jpg", ".jpeg", ".bmp", ".tiff", ".webp"}
)
_TABULAR_EXTENSIONS: frozenset[str] = frozenset({".csv", ".tsv", ".xlsx", ".xls"})


def compute_extraction_cache_key(
    file_hash: str,
    ext: str,
    settings: Any = None,
    *,
    ocr_ready: bool | None = None,
) -> str:
    """Compute a parameter-aware extraction cache key without changing the DB schema.

    For PDFs and OCR-backed image files, combines ``file_hash`` with a SHA-256
    digest of relevant extraction parameters (such as ``PDF_TEXT_DENSITY_THRESHOLD``,
    ``VISION_ENGINE``, ``OCR_LANGUAGES``, and offline EasyOCR readiness) so
    changing thresholds or provisioning OCR weights invalidates stale cache rows.
    Non-PDF/non-image files return ``file_hash`` unchanged.
    """
    norm_ext = str(ext or "").lower()
    if not file_hash or (norm_ext != ".pdf" and norm_ext not in _IMAGE_OCR_EXTENSIONS):
        return file_hash

    if ocr_ready is None:
        from app.core.model_registry import inspect_easyocr_runtime_state

        ocr_ready = bool(inspect_easyocr_runtime_state(settings).get("ready", False))

    vision_engine = (
        str(getattr(settings, "VISION_ENGINE", "easyocr") or "easyocr")
        if settings
        else "easyocr"
    )
    ocr_languages = (
        str(getattr(settings, "OCR_LANGUAGES", "en") or "en") if settings else "en"
    )

    params: dict[str, Any] = {
        "ext": norm_ext,
        "ocr_ready": bool(ocr_ready),
        "vision_engine": vision_engine,
        "ocr_languages": ocr_languages,
    }
    if norm_ext == ".pdf":
        params["pdf_text_density_threshold"] = int(
            getattr(settings, "PDF_TEXT_DENSITY_THRESHOLD", 50) if settings else 50
        )
    else:
        params["image_max_dimension"] = int(
            getattr(settings, "IMAGE_MAX_DIMENSION", 1000) if settings else 1000
        )

    digest = hashlib.sha256(
        json.dumps(params, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()[:16]
    return f"{file_hash}:ext:{digest}"


def get_file_hash(file_path: str) -> str:
    """Calculate the SHA-256 hash of a file.

    For MP3 and M4A files, skips metadata headers and structural atoms to isolate
    the raw audio payload. For Word (.docx) and Excel (.xlsx) files, skips metadata
    stream headers (core document properties) to ensure stable payload digests.
    """
    from app.core.resilient_file_ops import resilient_file_hash

    return resilient_file_hash(file_path, skip_media_tags=True)


def evaluate_text_confidence(text: str, ext: str) -> float:
    """Evaluate extraction confidence for fast-path triage decisions.

    Returns a float score in [0.0, 1.0]. Scores >= 0.8 represent high confidence,
    allowing fast-path triage to bypass heavy models (Florence-2, EasyOCR, GGUF).
    Scores < 0.8 escalate documents to asynchronous background worker queues.
    """
    ext = ext.lower()
    if ext in (".png", ".jpg", ".jpeg", ".bmp", ".tiff", ".webp"):
        return 0.0

    if not text or not text.strip():
        return 0.0

    if text.startswith("[STATUS:"):
        return 0.0

    # Native text and tabular formats
    if ext in (
        ".txt",
        ".csv",
        ".md",
        ".json",
        ".log",
        ".tsv",
        ".xml",
        ".html",
        ".htm",
        ".rst",
        ".yaml",
        ".yml",
    ):
        stripped = text.strip()
        if len(stripped) > 0:
            return 1.0
        return 0.0

    # Complex document formats (PDF, DOCX, etc.)
    stripped = text.strip()
    words = [w for w in stripped.split() if any(c.isalnum() for c in w)]
    if len(words) < 3:
        return 0.3

    alphanumeric_chars = sum(1 for c in stripped if c.isalnum() or c.isspace())
    total_chars = len(stripped)
    ratio = alphanumeric_chars / max(1, total_chars)

    if ratio >= 0.75 and len(words) >= 3:
        return 0.9
    return 0.4


def _submit_bg_job(
    db: Any, file_path: str, base_dir: str | None, load_text: Callable[[], Any]
) -> None:
    """Submit asynchronous text extraction and document persistence on ``db.worker``."""
    if not (db and hasattr(db, "worker") and db.worker):
        return

    def _bg_job() -> None:
        full_text = str(load_text())
        if base_dir:
            rel_path = safe_relpath(file_path, base_dir).replace("\\", "/")
            db.upsert_document(base_dir, rel_path, get_file_hash(file_path), full_text)
            db.update_tfidf_matrix_cache(base_dir)

    db.worker.submit_background_job(_bg_job)


def extract_file_text(
    file_path: str,
    settings=None,
    progress_callback=None,
    cancel_check=None,
    fast_triage: bool = False,
    db=None,
    base_dir: str | None = None,
    deadline: float | None = None,
) -> ExtractionResult:
    """Extract text content from a given file."""
    if cancel_check and cancel_check():
        return ExtractionResult(text="", status=ExtractionStatus.CANCELLED)
    if deadline is not None and time.monotonic() >= deadline:
        return ExtractionResult(text="", status=ExtractionStatus.TIMEOUT)

    ext = os.path.splitext(file_path)[1].lower()

    if fast_triage and ext in (".png", ".jpg", ".jpeg", ".bmp", ".tiff", ".webp"):
        _submit_bg_job(
            db,
            file_path,
            base_dir,
            lambda: extract_file_text(file_path, settings=settings, fast_triage=False),
        )
        return ExtractionResult(text="", status=ExtractionStatus.PROVISIONAL)

    try:
        extractor = registry.get_extractor(ext)
        if extractor:
            # Check the signature of extractor.extract to safely pass new args
            extract_params, has_var_kw = _inspect_callable_params(extractor.extract)
            kwargs: dict[str, Any] = {}
            if has_var_kw or "settings" in extract_params:
                kwargs["settings"] = settings
            if has_var_kw or "progress_callback" in extract_params:
                kwargs["progress_callback"] = progress_callback
            if has_var_kw or "cancel_check" in extract_params:
                kwargs["cancel_check"] = cancel_check
            if has_var_kw or "deadline" in extract_params:
                kwargs["deadline"] = deadline

            raw_text = extractor.extract(file_path, **kwargs)
            text = sanitize_text(raw_text)

            truncated = bool(getattr(extractor, "truncated", False))
            truncation_reason = getattr(extractor, "truncation_reason", None)
            truncated_bounds = getattr(extractor, "truncated_bounds", None)

            if isinstance(raw_text, ExtractionResult):
                truncated = bool(raw_text.truncated or truncated)
                truncation_reason = raw_text.truncation_reason or truncation_reason
                truncated_bounds = raw_text.truncated_bounds or truncated_bounds

            if truncated:
                is_tabular = ext in _TABULAR_EXTENSIONS
                log_prefix = (
                    "Tabular extraction truncated"
                    if is_tabular
                    else "Text extraction truncated"
                )
                notif_caption = (
                    "Spreadsheet Truncation" if is_tabular else "Document Truncation"
                )
                notif_kind = "Tabular" if is_tabular else "Text"
                logger.warning(
                    f"{log_prefix} for {file_path}: reason={truncation_reason}, bounds={truncated_bounds}",
                    extra={
                        "file_path": file_path,
                        "truncation_reason": truncation_reason,
                        "truncated_bounds": truncated_bounds,
                    },
                )
                try:
                    notif_mgr = _get_notification_manager()
                    if notif_mgr is not None:
                        notif_mgr.notify(
                            message=f"{notif_kind} extraction reached boundary and truncated {os.path.basename(file_path)} ({truncation_reason})",
                            type="warning",
                            caption=notif_caption,
                            file_path=file_path,
                            truncation_reason=truncation_reason,
                            truncated_bounds=truncated_bounds,
                        )
                except Exception as notif_err:
                    logger.debug(
                        f"Failed to dispatch truncation notification: {notif_err}",
                        exc_info=True,
                    )

            if fast_triage:
                confidence = evaluate_text_confidence(text, ext)
                if confidence < 0.8:
                    _submit_bg_job(
                        db,
                        file_path,
                        base_dir,
                        lambda: extractor.extract(file_path, **kwargs),
                    )
                    return ExtractionResult(
                        text="",
                        status=ExtractionStatus.PROVISIONAL,
                        truncated=truncated,
                        truncation_reason=truncation_reason,
                        truncated_bounds=truncated_bounds,
                    )

            if not text.strip():
                return ExtractionResult(
                    text="",
                    status=ExtractionStatus.EMPTY,
                    truncated=truncated,
                    truncation_reason=truncation_reason,
                    truncated_bounds=truncated_bounds,
                )

            if text.startswith("[STATUS:"):
                tag = text[8:-1] if text.endswith("]") else text[8:]
                status_enum = ExtractionStatus.FAILED
                if tag == "EMPTY":
                    status_enum = ExtractionStatus.EMPTY
                elif tag == "UNSUPPORTED":
                    status_enum = ExtractionStatus.UNSUPPORTED
                elif tag == "ENCRYPTED":
                    status_enum = ExtractionStatus.ENCRYPTED
                elif tag == "TIMEOUT":
                    status_enum = ExtractionStatus.TIMEOUT
                elif tag == "SKIPPED":
                    status_enum = ExtractionStatus.SKIPPED
                elif tag == "CANCELLED":
                    status_enum = ExtractionStatus.CANCELLED
                elif tag == "PROVISIONAL":
                    status_enum = ExtractionStatus.PROVISIONAL
                elif tag.startswith("ERROR"):
                    status_enum = ExtractionStatus.ERROR
                return ExtractionResult(
                    text="",
                    status=status_enum,
                    error_message=tag
                    if status_enum == ExtractionStatus.ERROR
                    else None,
                    truncated=truncated,
                    truncation_reason=truncation_reason,
                    truncated_bounds=truncated_bounds,
                )

            return ExtractionResult(
                text=text,
                status=ExtractionStatus.SUCCESS,
                truncated=truncated,
                truncation_reason=truncation_reason,
                truncated_bounds=truncated_bounds,
            )
        else:
            return ExtractionResult(text="", status=ExtractionStatus.UNSUPPORTED)
    except Exception as e:
        if _is_pypdf_not_decrypted_error(e):
            return ExtractionResult(text="", status=ExtractionStatus.ENCRYPTED)
        logging.error(
            f"Failed to extract text from {file_path}. Error: {str(e)}", exc_info=True
        )
        return ExtractionResult(
            text="", status=ExtractionStatus.FAILED, error_message=str(e)
        )


_FAST_PREVIEW_MAX_PDF_PAGES = 5


def _read_preview_text_offline(
    file_path: str,
    settings: Any = None,
    db: Any = None,
    base_dir: str | None = None,
    fast_preview: bool = False,
) -> tuple[str, str]:
    """Read document text for UI previews using DB cache first and offline local fallback.

    Enforces zero outbound network calls and never mutates database tables.
    When ``fast_preview`` is ``True``, caps PDF parsing to the first 5 pages and
    passes ``fast_triage=True`` to ``extract_file_text`` for responsive rule previews.
    Returns a ``(raw_text, source_kind)`` tuple where ``source_kind`` is one of
    ``'cache'``, ``'local'``, ``'provisional'``, or ``'missing'``.
    """
    from app.core.network_guard import block_external_network

    if not file_path:
        return "", "missing"

    with block_external_network("inline document preview"):
        abs_path = os.path.abspath(file_path)
        cached_status_marker: str | None = None

        # 1. Prefer cached decrypted document text from Database.get_document
        if db is not None and hasattr(db, "get_document"):
            lookup_pairs: list[tuple[str, str]] = []
            if base_dir:
                abs_base = os.path.abspath(base_dir)
                rel_p = safe_relpath(abs_path, abs_base)
                for b_cand in (base_dir, abs_base):
                    lookup_pairs.append((b_cand, rel_p))
                    lookup_pairs.append((b_cand, rel_p.replace("\\", "/")))
                    lookup_pairs.append((b_cand, os.path.basename(abs_path)))
            parent_dir = os.path.dirname(abs_path)
            if parent_dir:
                lookup_pairs.append((parent_dir, os.path.basename(abs_path)))

            seen_pairs: set[tuple[str, str]] = set()
            for b_cand, r_cand in lookup_pairs:
                if not b_cand or not r_cand or (b_cand, r_cand) in seen_pairs:
                    continue
                seen_pairs.add((b_cand, r_cand))
                try:
                    cached = db.get_document(b_cand, r_cand)
                except (OSError, ValueError, RuntimeError, AttributeError, TypeError):
                    cached = None
                if (
                    isinstance(cached, dict)
                    and cached.get("extracted_text") is not None
                ):
                    cached_text = str(cached["extracted_text"])
                    if cached_text and not cached_text.startswith("[STATUS:"):
                        return cached_text, "cache"
                    if (
                        cached_text.startswith("[STATUS:")
                        and cached_status_marker is None
                    ):
                        cached_status_marker = cached_text

        # 2. Local offline extraction fallback without heavy ML model downloads
        if not os.path.isfile(abs_path):
            if cached_status_marker:
                return cached_status_marker, "status"
            return "", "missing"

        ext = os.path.splitext(abs_path)[1].lower()
        if ext == ".pdf":
            import pypdf
            import pypdf.errors

            try:
                pages_text: list[str] = []
                with open(abs_path, "rb") as f_pdf:
                    reader = pypdf.PdfReader(f_pdf)
                    pages = (
                        reader.pages[:_FAST_PREVIEW_MAX_PDF_PAGES]
                        if fast_preview
                        else reader.pages
                    )
                    for page in pages:
                        try:
                            page_txt = page.extract_text() or ""
                        except pypdf.errors.FileNotDecryptedError:
                            raise
                        except (
                            pypdf.errors.PyPdfError,
                            OSError,
                            ValueError,
                            KeyError,
                            IndexError,
                            TypeError,
                            AttributeError,
                        ):
                            page_txt = ""
                        if page_txt.strip():
                            pages_text.append(page_txt.strip())
                return sanitize_text("\n\n".join(pages_text)), "local"
            except pypdf.errors.FileNotDecryptedError:
                return "[STATUS:ENCRYPTED]", "status"
            except (
                pypdf.errors.PyPdfError,
                OSError,
                ValueError,
                KeyError,
                IndexError,
                TypeError,
            ) as exc:
                logger.debug(
                    "Offline PDF text preview failed for %s: %s", abs_path, exc
                )
                if cached_status_marker:
                    return cached_status_marker, "status"
                return "", "missing"

        if ext in (
            ".png",
            ".jpg",
            ".jpeg",
            ".bmp",
            ".tiff",
            ".webp",
            ".mp3",
            ".wav",
            ".m4a",
        ):
            if cached_status_marker:
                return cached_status_marker, "status"
            return "", "provisional"

        if not registry.is_supported(ext):
            if cached_status_marker:
                return cached_status_marker, "status"
            return "", "missing"

        res = extract_file_text(
            abs_path, settings=settings, fast_triage=bool(fast_preview)
        )
        if isinstance(res, ExtractionResult):
            if res.status != ExtractionStatus.SUCCESS:
                return str(res), "status"
            body = res.text or ""
            if res.truncated and res.truncation_reason:
                body = f"{body}\n\n[Truncated: {res.truncation_reason}]"
            return body, "local"
        return str(res or ""), "local"


_AUDIO_EXTENSIONS = frozenset({".mp3", ".wav", ".m4a"})


def _coerce_positive_timeout(value: Any) -> int | float | None:
    """Return a positive numeric timeout value, or None if unset/invalid."""
    if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0:
        return value
    return None


def _resolve_item_timeout(item: Any, settings: Any) -> int | float | None:
    """Resolve the configured per-item extraction timeout (AUDIO_TIMEOUT or VISUAL_TIMEOUT)."""
    if settings is None:
        return None
    ext = os.path.splitext(str(item))[1].lower()
    if ext in _AUDIO_EXTENSIONS:
        audio_timeout = _coerce_positive_timeout(
            getattr(settings, "AUDIO_TIMEOUT", None)
        )
        if audio_timeout is not None:
            return audio_timeout
    return _coerce_positive_timeout(getattr(settings, "VISUAL_TIMEOUT", None))


def _wait_for_future_with_cancel(
    future: concurrent.futures.Future,
    timeout: int | float | None,
    item_cancel_event: threading.Event,
    global_cancel_check: Callable[[], bool] | None,
) -> tuple[bool, Any]:
    """Wait for a worker future with optional timeout and cooperative cancellation.

    Returns ``(cancelled_globally, result)`` and raises
    ``concurrent.futures.TimeoutError`` when the timeout expires.
    """
    if global_cancel_check is None:
        try:
            return False, future.result(timeout=timeout)
        except concurrent.futures.TimeoutError:
            item_cancel_event.set()
            future.cancel()
            raise

    wait_deadline = (time.monotonic() + float(timeout)) if timeout is not None else None
    while True:
        if global_cancel_check():
            item_cancel_event.set()
            future.cancel()
            return True, None
        if wait_deadline is not None:
            remaining = wait_deadline - time.monotonic()
            if remaining <= 0:
                item_cancel_event.set()
                future.cancel()
                raise concurrent.futures.TimeoutError()
            step = min(0.05, remaining)
        else:
            step = 0.05
        try:
            return False, future.result(timeout=step)
        except concurrent.futures.TimeoutError:
            continue


def process_item_worker(
    base_dir: str,
    item: str,
    progress_callback: Callable,
    db,
    settings=None,
    precomputed_hash: str | None = None,
    ocr_ready: bool | None = None,
    cancel_check: Callable[[], bool] | None = None,
    deadline: float | None = None,
) -> tuple[str, str, str]:
    """Process a single item, checking hash first, and extract its text content."""
    try:
        if cancel_check and cancel_check():
            return item, "[STATUS:CANCELLED]", ""
        if deadline is not None and time.monotonic() >= deadline:
            return item, "[STATUS:TIMEOUT]", ""

        from app.core.scanner import parse_item_identifier

        src_root, rel_p = parse_item_identifier(item, default_base_dir=base_dir)
        item_path = os.path.join(src_root, rel_p) if src_root else item
        if os.path.isfile(item_path):
            _, ext = os.path.splitext(item_path)
            raw_hash = precomputed_hash or get_file_hash(item_path)
            if not registry.is_supported(ext):
                return item, "[STATUS:UNSUPPORTED]", raw_hash
            cache_key = compute_extraction_cache_key(
                raw_hash, ext, settings=settings, ocr_ready=ocr_ready
            )
            doc = db.get_document(src_root, rel_p) if db else None
            if doc and doc["file_hash"] == cache_key:
                cached_text = doc.get("extracted_text")
                if cached_text is not None:
                    cached_str = str(cached_text)
                    if cached_str.strip() and not cached_str.strip().startswith(
                        "[STATUS:BYPASSED]"
                    ):
                        # Skip extraction if unchanged and cache row is not a legacy bypass sentinel
                        return item, cached_str, cache_key

            extract_kwargs: dict[str, Any] = {
                "settings": settings,
                "progress_callback": progress_callback,
            }
            extract_params, extract_has_var_kw = _inspect_callable_params(
                extract_file_text
            )
            if extract_has_var_kw or "cancel_check" in extract_params:
                extract_kwargs["cancel_check"] = cancel_check
            if extract_has_var_kw or "deadline" in extract_params:
                extract_kwargs["deadline"] = deadline

            res = extract_file_text(item_path, **extract_kwargs)
            text = str(res)
            if db:
                db.upsert_document(src_root, rel_p, cache_key, text)
            return item, text, cache_key
        elif os.path.isdir(item_path):
            return item, item, ""
    except Exception as e:
        logging.error(
            f"General worker failure processing item: {item}. Error: {str(e)}",
            exc_info=True,
        )

    finally:
        emit_progress(
            progress_callback,
            progress_or_update=1.0,
            stage=f"Completed extraction for {item}",
            unit_count=1,
            unit_type="files",
        )

    return item, "", ""


class _ChunkExtractionBatch:
    """Per-chunk database adapter that prefetches cached hashes/texts and flushes upserts once."""

    def __init__(self, db: Any, base_dir: str, items: list[Any]) -> None:
        self._db = db
        self._lock = threading.Lock()
        self._pending: list[tuple[str, str, str, str]] = []
        self._docs_by_root: dict[str, dict[str, dict[str, Any]]] = {}
        self._prefetched_roots: set[str] = set()
        self._prefetch(base_dir, items)

    def _prefetch(self, base_dir: str, items: list[Any]) -> None:
        if not self._db or not items:
            return
        from app.core.scanner import parse_item_identifier

        paths_by_root: dict[str, list[str]] = {}
        for item in items:
            try:
                src_root, rel_p = parse_item_identifier(item, default_base_dir=base_dir)
            except (OSError, ValueError, TypeError):
                continue
            if src_root and rel_p:
                paths_by_root.setdefault(src_root, []).append(rel_p)

        for src_root, rel_paths in paths_by_root.items():
            cached_hashes: dict[str, str] | None = None
            if hasattr(self._db, "get_document_hashes"):
                try:
                    raw_hashes = self._db.get_document_hashes(src_root, rel_paths)
                    if isinstance(raw_hashes, dict):
                        cached_hashes = raw_hashes
                except Exception:  # noqa: BLE001 - custom db doubles or driver errors fall back to per-item lookup
                    cached_hashes = None

            if cached_hashes is None:
                continue

            matched_paths = [p for p, h in cached_hashes.items() if h]
            if not matched_paths:
                self._docs_by_root[src_root] = {}
                self._prefetched_roots.add(src_root)
                continue

            if hasattr(self._db, "get_documents_map"):
                try:
                    docs_map = self._db.get_documents_map(src_root, matched_paths)
                    if isinstance(docs_map, dict):
                        self._docs_by_root[src_root] = docs_map
                        self._prefetched_roots.add(src_root)
                except Exception as exc:  # noqa: BLE001 - fall back to get_document on error
                    logger.debug("Batch document prefetch skipped: %s", exc)

    def get_document(self, base_dir: str, filepath: str) -> dict[str, Any] | None:
        """Return prefetched cached document metadata if available, else fall back to ``db``."""
        if base_dir in self._prefetched_roots:
            root_map = self._docs_by_root.get(base_dir, {})
            norm_fp = filepath.replace("\\", "/")
            return root_map.get(filepath) or root_map.get(norm_fp)
        if self._db and hasattr(self._db, "get_document"):
            return self._db.get_document(base_dir, filepath)
        return None

    def upsert_document(
        self, base_dir: str, filepath: str, file_hash: str, extracted_text: str
    ) -> None:
        """Buffer an extracted document row to be persisted once at chunk completion."""
        with self._lock:
            self._pending.append((base_dir, filepath, file_hash, extracted_text))

    def flush(self) -> None:
        """Persist all buffered extraction rows in a single batch transaction."""
        with self._lock:
            if not self._pending:
                return
            rows = list(self._pending)
            self._pending.clear()
        if not self._db:
            return
        if hasattr(self._db, "upsert_documents"):
            self._db.upsert_documents(rows)
        elif hasattr(self._db, "upsert_document"):
            for row in rows:
                self._db.upsert_document(*row)


def _add_chunk_item(chunk: dict, name: str, text: Any, f_hash: str) -> None:
    """Format and store an extracted item's corpus text and hash in ``chunk``."""
    text_str = str(text)
    prefix = "" if text_str.startswith(("[STATUS:", f"{name} ")) else f"{name} "
    chunk[name] = {"text": f"{prefix}{text_str}", "hash": f_hash}


def build_corpus_generator(
    base_dir: str,
    items_to_sort: list,
    progress_callback: Callable,
    max_workers: int,
    db,
    chunk_size: int = 50,
    sequential: bool = False,
    cancel_check: Callable | None = None,
    settings=None,
    precomputed_hashes: dict[str, str] | None = None,
):
    """Map every item to its text payload asynchronously in fixed batches and yield chunks.

    Parameters
    ----------
    base_dir : str
        The base directory containing the items.
    items_to_sort : list
        A list of item names to process.
    progress_callback : Callable
        A callback function to execute after each item is processed.
    max_workers : int
        The maximum number of parallel workers.
    db : Any
        Database connection or instance used for document lookups.
    chunk_size : int
        The number of items to yield in each chunk (defaults to fixed 50).
    sequential : bool
        If True, items are processed iteratively in exact order to eliminate ingestion noise.
    cancel_check : Callable | None
        A callback to check if the process should be cancelled.
    settings : Any | None
        Optional settings object.
    precomputed_hashes : dict[str, str] | None
        Optional shared mapping of normalized absolute paths to precomputed file
        digests. Reused to avoid duplicate hashing and updated on the coordinator
        thread with newly computed raw digests.

    Yields
    ------
    dict
        A mapping of item names to their text payloads for a chunk of items.
    """
    settings = _load_app_settings(
        settings,
        logger=logger,
        level=logging.WARNING,
        message="Could not load AppSettings; extracting without settings",
    )

    items_to_sort = sorted(items_to_sort)

    ocr_ready: bool | None = None
    needs_ocr_probe = any(
        (ext := os.path.splitext(str(item))[1].lower()) == ".pdf"
        or ext in _IMAGE_OCR_EXTENSIONS
        for item in items_to_sort
    )
    if needs_ocr_probe:
        from app.core.model_registry import inspect_easyocr_runtime_state

        ocr_ready = bool(inspect_easyocr_runtime_state(settings).get("ready", False))

    from app.core.scanner import parse_item_identifier

    def _resolve_item_abs(item_id: Any) -> str:
        src_root, rel_p = parse_item_identifier(item_id, default_base_dir=base_dir)
        item_path = os.path.join(src_root, rel_p) if src_root else str(item_id)
        return os.path.normpath(os.path.abspath(item_path))

    worker_params, worker_has_var_kw = _inspect_callable_params(process_item_worker)
    worker_accepts_precomputed_hash = (
        worker_has_var_kw or "precomputed_hash" in worker_params
    )
    worker_accepts_ocr_ready = worker_has_var_kw or "ocr_ready" in worker_params
    worker_accepts_cancel_check = worker_has_var_kw or "cancel_check" in worker_params
    worker_accepts_deadline = worker_has_var_kw or "deadline" in worker_params

    def _make_item_cancel_check(evt: threading.Event) -> Callable[[], bool]:
        def _item_cancel_check() -> bool:
            if evt.is_set():
                return True
            if cancel_check and cancel_check():
                evt.set()
                return True
            return False

        return _item_cancel_check

    def _worker_extra_kwargs(
        item_abs: str | None,
        item_cancel_check: Callable[[], bool] | None = None,
        item_deadline: float | None = None,
    ) -> dict[str, Any]:
        extra: dict[str, Any] = {}
        if (
            worker_accepts_precomputed_hash
            and precomputed_hashes is not None
            and item_abs
        ):
            pre_hash = precomputed_hashes.get(item_abs)
            if pre_hash:
                extra["precomputed_hash"] = pre_hash
        if worker_accepts_ocr_ready and ocr_ready is not None:
            extra["ocr_ready"] = ocr_ready
        if worker_accepts_cancel_check and item_cancel_check is not None:
            extra["cancel_check"] = item_cancel_check
        if worker_accepts_deadline and item_deadline is not None:
            extra["deadline"] = item_deadline
        return extra

    def _record_raw_hash(item_abs: str | None, returned_hash: str) -> None:
        if precomputed_hashes is not None and item_abs and returned_hash:
            raw_digest = returned_hash.split(":ext:", 1)[0]
            if raw_digest:
                precomputed_hashes[item_abs] = raw_digest

    try:
        for i in range(0, len(items_to_sort), chunk_size):
            if cancel_check and cancel_check():
                break

            batch = items_to_sort[i : i + chunk_size]
            chunk = {}
            chunk_db = (
                _ChunkExtractionBatch(db, base_dir, batch) if db is not None else None
            )
            effective_db = chunk_db if chunk_db is not None else db

            try:
                if sequential:
                    pool = None
                    for item in batch:
                        if cancel_check and cancel_check():
                            break
                        item_abs = (
                            _resolve_item_abs(item)
                            if precomputed_hashes is not None
                            else None
                        )
                        item_cancel_event = threading.Event()
                        item_cancel_check = _make_item_cancel_check(item_cancel_event)
                        item_timeout = _resolve_item_timeout(item, settings)
                        item_deadline = (
                            time.monotonic() + float(item_timeout)
                            if item_timeout is not None
                            else None
                        )
                        extra_kwargs = _worker_extra_kwargs(
                            item_abs,
                            item_cancel_check=item_cancel_check,
                            item_deadline=item_deadline,
                        )
                        if item_timeout is not None:
                            if pool is None:
                                from app.core.shared_registry import SharedWorkerPool

                                pool = SharedWorkerPool.get_instance(
                                    max_workers=max(1, max_workers)
                                )
                            future = pool.submit(
                                process_item_worker,
                                base_dir,
                                item,
                                progress_callback,
                                effective_db,
                                settings,
                                **extra_kwargs,
                            )
                            try:
                                cancelled_globally, result = (
                                    _wait_for_future_with_cancel(
                                        future,
                                        item_timeout,
                                        item_cancel_event,
                                        cancel_check,
                                    )
                                )
                            except concurrent.futures.TimeoutError:
                                logging.warning(
                                    f"Extraction of '{item}' timed out after {item_timeout} seconds."
                                )
                                item_name = item
                                item_text = "[STATUS:TIMEOUT]"
                                file_hash = ""
                            else:
                                if cancelled_globally:
                                    break
                                item_name, item_text, file_hash = result
                        else:
                            item_name, item_text, file_hash = process_item_worker(
                                base_dir,
                                item,
                                progress_callback,
                                effective_db,
                                settings=settings,
                                **extra_kwargs,
                            )
                        _record_raw_hash(item_abs, file_hash)
                        _add_chunk_item(chunk, item_name, item_text, file_hash)
                else:
                    from app.core.shared_registry import SharedWorkerPool

                    pool = SharedWorkerPool.get_instance(max_workers=max_workers)
                    item_abs_map = (
                        {item: _resolve_item_abs(item) for item in batch}
                        if precomputed_hashes is not None
                        else {}
                    )
                    item_entries: dict[
                        Any,
                        tuple[
                            concurrent.futures.Future,
                            threading.Event,
                            int | float | None,
                        ],
                    ] = {}
                    for item in batch:
                        item_cancel_event = threading.Event()
                        item_cancel_check = _make_item_cancel_check(item_cancel_event)
                        item_timeout = _resolve_item_timeout(item, settings)
                        item_deadline = (
                            time.monotonic() + float(item_timeout)
                            if item_timeout is not None
                            else None
                        )
                        fut = pool.submit(
                            process_item_worker,
                            base_dir,
                            item,
                            progress_callback,
                            effective_db,
                            settings,
                            **_worker_extra_kwargs(
                                item_abs_map.get(item),
                                item_cancel_check=item_cancel_check,
                                item_deadline=item_deadline,
                            ),
                        )
                        item_entries[item] = (fut, item_cancel_event, item_timeout)

                    for item in batch:
                        if cancel_check and cancel_check():
                            for fut, evt, _ in item_entries.values():
                                evt.set()
                                fut.cancel()
                            break
                        future, item_cancel_event, item_timeout = item_entries[item]
                        try:
                            cancelled_globally, result = _wait_for_future_with_cancel(
                                future,
                                item_timeout,
                                item_cancel_event,
                                cancel_check,
                            )
                        except concurrent.futures.TimeoutError:
                            logging.warning(
                                f"Extraction of '{item}' timed out after {item_timeout} seconds."
                            )
                            item_name = item
                            item_text = "[STATUS:TIMEOUT]"
                            file_hash = ""
                        else:
                            if cancelled_globally:
                                for fut, evt, _ in item_entries.values():
                                    evt.set()
                                    fut.cancel()
                                break
                            item_name, item_text, file_hash = result

                        _record_raw_hash(item_abs_map.get(item), file_hash)
                        _add_chunk_item(chunk, item_name, item_text, file_hash)

                    item_entries.clear()
                    del item_entries
            finally:
                if chunk_db is not None:
                    chunk_db.flush()

            if chunk:
                yield chunk
                chunk = {}
    finally:
        from app.core.shared_registry import SharedModelRegistry

        registry = SharedModelRegistry.get_instance()
        registry.unload_model("easyocr")
        registry.unload_model("florence-2")
