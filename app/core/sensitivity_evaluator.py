"""Dedicated Content-Based Compliance Sensitivity Evaluator Service.

Provides thread-safe, deterministic, 100% local/offline sensitivity evaluation
decoupled from folder-routing taxonomy (``JevClassifierEngine``). Evaluates all
sensitivity tiers independently using token-boundary keywords and structured
PHI/PII pattern indicators without using file extensions as negative or
overriding signals.
"""

import contextlib
import functools
import importlib
import logging
import os
import re
import threading
import time
import xml.etree.ElementTree as ET
import zipfile
from collections.abc import Callable
from typing import TYPE_CHECKING, Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from app.core.cache import BoundedMemoryCache

if TYPE_CHECKING:
    from app.core.extractor import ExtractionResult

logger = logging.getLogger(__name__)

SENSITIVITY_RULE_VERSION = "1.0.0"
DEFAULT_SENSITIVITY_MAX_CHARS = 256 * 1024
DEFAULT_SENSITIVITY_MAX_PDF_PAGES = 100
DEFAULT_SENSITIVITY_MAX_XLSX_SHEETS = 50
DEFAULT_SENSITIVITY_MAX_XLSX_ROWS_PER_SHEET = 5000

SensitivityEvaluationStatus = Literal["OK", "TRUNCATED", "ERROR"]

SENSITIVITY_TIER_RANK: dict[str, int] = {
    "LOW": 0,
    "MEDIUM": 1,
    "HIGH": 2,
    "CRITICAL": 3,
    "RESTRICTED": 4,
    "QUARANTINE": 4,
}


def sensitivity_tier_rank(rating: str | None) -> int:
    """Return numeric severity rank for a sensitivity rating string."""
    if not rating:
        return 0
    return SENSITIVITY_TIER_RANK.get(str(rating).strip().upper(), 0)


def compare_sensitivity_ratings(rating_a: str | None, rating_b: str | None) -> int:
    """Compare two sensitivity ratings; return >0 if A > B, <0 if A < B, 0 if equal."""
    return sensitivity_tier_rank(rating_a) - sensitivity_tier_rank(rating_b)


class SensitivityEvaluationResult(BaseModel):
    """Typed Pydantic schema for deterministic content-based sensitivity evaluation."""

    sensitivity_rating: str = Field(default="LOW")
    sensitivity_score: float = Field(default=0.0)
    matched_rules: list[str] = Field(default_factory=list)
    rule_version: str = Field(default=SENSITIVITY_RULE_VERSION)
    tier_matches: dict[str, list[str]] = Field(default_factory=dict)
    evaluation_status: SensitivityEvaluationStatus = Field(default="OK")
    chars_scanned: int = Field(default=0)
    metadata: dict[str, Any] = Field(default_factory=dict)

    model_config = ConfigDict(extra="allow", populate_by_name=True)

    def model_dump(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        """Dump the result as a standard dictionary."""
        return super().model_dump(*args, **kwargs)

    def dict(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        """Backward compatibility method for dict serialization."""
        return self.model_dump(*args, **kwargs)

    def __getitem__(self, item: str) -> Any:
        """Support bracket access for dictionary compatibility."""
        if hasattr(self, item):
            return getattr(self, item)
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

    def __contains__(self, item: str) -> bool:
        """Support membership check for dictionary compatibility."""
        extra = getattr(self, "__pydantic_extra__", None)
        return hasattr(self, item) or (extra is not None and item in extra)


# ---------------------------------------------------------------------------
# Shared 4 KB Fast Snippet Extraction & Stat-Keyed Cache
# ---------------------------------------------------------------------------

_SHARED_SNIPPET_CACHE: BoundedMemoryCache[tuple[str, float, int], str] = (
    BoundedMemoryCache[tuple[str, float, int], str](max_size=2000)
)

_FAST_SNIPPET_XLSX_MAX_SCANNED_ROWS = 200
_PARSER_WARMUP_LOCK = threading.Lock()
_PARSER_WARMUP_STARTED = False
_PARSER_WARMUP_DONE = threading.Event()
_PARSER_WARMUP_MODULES: tuple[str, ...] = (
    "pypdf",
    "app.core.extractor_strategies",
    "openpyxl",
    "docx",
)


def warmup_fast_snippet_parsers(*, background: bool = True) -> threading.Thread | None:
    """Preload heavy office/PDF snippet parser imports once without blocking callers.

    Safe to call multiple times from registry or daemon startup; lazy fallback
    imports remain intact in each extractor so standalone unit tests work without
    explicit warmup.
    """
    global _PARSER_WARMUP_STARTED

    def _preload_modules() -> None:
        try:
            for mod_name in _PARSER_WARMUP_MODULES:
                with contextlib.suppress(ImportError, OSError, RuntimeError):
                    importlib.import_module(mod_name)
        finally:
            _PARSER_WARMUP_DONE.set()

    with _PARSER_WARMUP_LOCK:
        if _PARSER_WARMUP_STARTED:
            if not background:
                _PARSER_WARMUP_DONE.wait(timeout=10.0)
            return None
        _PARSER_WARMUP_STARTED = True

    if not background:
        _preload_modules()
        return None

    thread = threading.Thread(
        target=_preload_modules,
        name="jev-parser-warmup",
        daemon=True,
    )
    thread.start()
    return thread


def get_file_stat_key(file_path: str) -> tuple[str, float, int] | None:
    """Calculate a fast file stat key ``(abs_path, mtime, size)`` before reading contents."""
    try:
        if (
            not file_path
            or not os.path.exists(file_path)
            or not os.path.isfile(file_path)
        ):
            return None
        abs_path = os.path.abspath(file_path).replace("\\", "/")
        stat = os.stat(file_path)
        return (abs_path, round(float(stat.st_mtime), 3), int(stat.st_size))
    except (OSError, ValueError, TypeError) as e:
        logger.debug(f"Could not calculate stat key for {file_path}: {e}")
        return None


def get_canonical_stat_key(
    file_path: str, cache_key_path: str | None = None
) -> tuple[str, float, int] | None:
    """Resolve a canonical stat key, preferring ``cache_key_path`` when supplied.

    When Phase 0 inspects a transient ``staged_path`` while the canonical
    ``eval_abs_path`` exists on disk, keying by ``eval_abs_path``'s stat ensures
    Phase 1.5 hits the same cache entry on ``abs_path`` with zero duplicate reads.
    """
    if cache_key_path:
        canonical_stat = get_file_stat_key(cache_key_path)
        if canonical_stat is not None:
            return canonical_stat
        source_stat = get_file_stat_key(file_path) if file_path else None
        if source_stat is not None:
            norm_key = os.path.abspath(cache_key_path).replace("\\", "/")
            return (norm_key, source_stat[1], source_stat[2])
        return None
    return get_file_stat_key(file_path) if file_path else None


def invalidate_shared_snippet(file_path: str) -> None:
    """Remove any cached 4 KB snippet entries for ``file_path``."""
    try:
        abs_path = os.path.abspath(file_path).replace("\\", "/")
        keys_to_purge = [
            k
            for k in _SHARED_SNIPPET_CACHE.keys()
            if (isinstance(k, tuple) and k[0] == abs_path) or k == abs_path
        ]
        for k in keys_to_purge:
            _SHARED_SNIPPET_CACHE.invalidate(k)
    except (OSError, ValueError, TypeError) as e:
        logger.debug(f"Could not invalidate shared snippet cache for {file_path}: {e}")


def clear_shared_snippet_cache() -> None:
    """Clear all entries from the shared 4 KB snippet cache."""
    _SHARED_SNIPPET_CACHE.clear()


def _extract_pdf_snippet(file_path: str, *, deadline: float | None = None) -> str:
    """Extract page 0 text snippet from a PDF file up to 4096 characters."""
    if deadline is not None and time.perf_counter() >= deadline:
        return ""
    try:
        with open(file_path, "rb") as f:
            header = f.read(1024)
            if b"%PDF" not in header:
                return ""
            if deadline is not None and time.perf_counter() >= deadline:
                return ""
            try:
                import pypdf
            except ImportError:  # pragma: no cover
                return ""
            if deadline is not None and time.perf_counter() >= deadline:
                return ""
            f.seek(0)
            with pypdf.PdfReader(f) as reader:
                if deadline is not None and time.perf_counter() >= deadline:
                    return ""
                if reader.pages:
                    text = reader.pages[0].extract_text() or ""
                    return text[:4096].lower()
    except (OSError, ValueError, RuntimeError, KeyError, IndexError) as e:
        logger.debug(
            f"Fast PDF snippet extraction failed for {file_path}: {e}",
            exc_info=True,
        )
    return ""


_STRATEGY_SNIPPET_SPECS: dict[str, tuple[str, str, str, str | None]] = {
    "docx": ("DOCX", "_extract_docx_text", "binary_stream", None),
    "pptx": ("PPTX", "_extract_pptx_text", "binary_stream", None),
    "eml": ("EML", "_extract_eml_parts", "path_bounded", None),
    "odt": ("ODT", "_extract_odt_text", "path_bounded", None),
    "rtf": ("RTF", "_extract_rtf_text", "prefix", "latin-1"),
    "html": ("HTML", "_strip_html_to_text", "prefix", "utf-8"),
}


def _run_strategy_snippet(
    kind: str, file_path: str, *, deadline: float | None = None
) -> str:
    """Extract a normalized 4096-character lowercase snippet via a shared strategy spec."""
    if deadline is not None and time.perf_counter() >= deadline:
        return ""
    label, fn_name, mode, encoding = _STRATEGY_SNIPPET_SPECS[kind]
    try:
        from app.core import extractor_strategies as strategies

        if deadline is not None and time.perf_counter() >= deadline:
            return ""
        extractor_fn = getattr(strategies, fn_name)
        if mode == "binary_stream":
            with open(file_path, "rb") as f:
                if kind == "docx":
                    raw_text = extractor_fn(f, max_chars=4096, deadline=deadline)
                else:
                    raw_text = extractor_fn(f, max_chars=4096)
        elif mode == "prefix":
            raw_prefix, _ = strategies._read_bounded_text_prefix(
                file_path, 65536, encoding=encoding or "utf-8"
            )
            raw_text, _ = extractor_fn(raw_prefix, max_rows=200, max_chars=4096)
        else:
            raw_text = extractor_fn(file_path, max_rows=200, max_chars=4096)[0]
        return " ".join(raw_text.split())[:4096].lower()
    except (OSError, ValueError, RuntimeError, KeyError, AttributeError) as e:
        logger.debug(
            f"Fast {label} snippet extraction failed for {file_path}: {e}",
            exc_info=True,
        )
    return ""


_extract_docx_snippet = functools.partial(_run_strategy_snippet, "docx")
_extract_pptx_snippet = functools.partial(_run_strategy_snippet, "pptx")


def _extract_xlsx_snippet(file_path: str, *, deadline: float | None = None) -> str:
    """Extract first sheet text snippet from an XLSX file up to 4096 characters."""
    if deadline is not None and time.perf_counter() >= deadline:
        return ""
    try:
        from app.core.extractor_strategies import _stream_openpyxl_workbook

        if deadline is not None and time.perf_counter() >= deadline:
            return ""
        text, _ = _stream_openpyxl_workbook(
            file_path,
            max_sheets=1,
            max_rows=_FAST_SNIPPET_XLSX_MAX_SCANNED_ROWS,
            max_chars=4096,
            skip_empty_rows=True,
            separator=" ",
            max_scanned_rows=_FAST_SNIPPET_XLSX_MAX_SCANNED_ROWS,
            deadline=deadline,
        )
        return text.lower()
    except (OSError, ValueError, RuntimeError, KeyError) as e:
        logger.debug(
            f"Fast XLSX snippet extraction failed for {file_path}: {e}",
            exc_info=True,
        )
    return ""


def _extract_xls_snippet(file_path: str, *, deadline: float | None = None) -> str:
    """Extract first sheet text snippet from an XLS file up to 4096 characters."""
    if deadline is not None and time.perf_counter() >= deadline:
        return ""
    try:
        import xlrd  # type: ignore[import-untyped]

        with open(file_path, "rb") as f:
            wb = xlrd.open_workbook(file_contents=f.read())
            if wb.nsheets > 0:
                sheet = wb.sheet_by_index(0)
                text_parts = []
                curr_len = 0
                for row_idx in range(min(sheet.nrows, 100)):
                    if (
                        deadline is not None
                        and (row_idx & 15) == 0
                        and time.perf_counter() >= deadline
                    ):
                        break
                    row_vals = [
                        str(cell.value)
                        for cell in sheet.row(row_idx)
                        if cell.value is not None
                    ]
                    row_str = " ".join(row_vals).strip()
                    if not row_str:
                        continue
                    text_parts.append(row_str)
                    curr_len += len(row_str) + 1
                    if curr_len >= 4096:
                        break
                return " ".join(text_parts)[:4096].lower()
    except (OSError, ValueError, RuntimeError, ImportError) as e:
        logger.debug(
            f"Fast XLS snippet extraction failed for {file_path}: {e}",
            exc_info=True,
        )
    return ""


_PLAIN_SNIPPET_EXTENSIONS = frozenset(
    {
        ".txt",
        ".csv",
        ".tsv",
        ".json",
        ".xml",
        ".yaml",
        ".yml",
        ".log",
        ".md",
        ".rst",
        ".py",
        ".js",
    }
)

_SNIPPET_EXTRACTORS: dict[str, Callable[..., str]] = {
    ".html": functools.partial(_run_strategy_snippet, "html"),
    ".htm": functools.partial(_run_strategy_snippet, "html"),
    ".pdf": _extract_pdf_snippet,
    ".docx": _extract_docx_snippet,
    ".xlsx": _extract_xlsx_snippet,
    ".xls": _extract_xls_snippet,
    ".pptx": _extract_pptx_snippet,
    ".eml": functools.partial(_run_strategy_snippet, "eml"),
    ".rtf": functools.partial(_run_strategy_snippet, "rtf"),
    ".odt": functools.partial(_run_strategy_snippet, "odt"),
}

_DEADLINE_AWARE_EXTRACTORS: frozenset[Any] = frozenset(_SNIPPET_EXTRACTORS.values())


def extract_fast_snippet(
    file_path: str,
    text_content: str | None = None,
    *,
    stat_key: tuple[str, float, int] | None = None,
    deadline: float | None = None,
) -> str:
    """Return a normalized lowercase 4 KB text snippet, sharing cached reads across triage services.

    When ``text_content`` is provided, slices and lowercases it directly without touching disk.
    Otherwise checks the thread-safe stat-keyed snippet cache before reading from disk at most once.
    """
    if text_content is not None:
        normalized = str(text_content)[:4096].lower()
        if stat_key is not None:
            _SHARED_SNIPPET_CACHE.set(stat_key, normalized)
        return normalized

    if not file_path:
        return ""

    effective_key = stat_key if stat_key is not None else get_file_stat_key(file_path)
    if effective_key is not None:
        cached = _SHARED_SNIPPET_CACHE.get(effective_key)
        if cached is not None:
            return cached

    if deadline is not None and time.perf_counter() >= deadline:
        return ""

    snippet = ""
    if os.path.exists(file_path) and os.path.isfile(file_path):
        ext = os.path.splitext(file_path)[1].lower()
        with contextlib.suppress(OSError):
            if os.path.getsize(file_path) <= 10 * 1024 * 1024:
                if ext in _PLAIN_SNIPPET_EXTENSIONS:
                    with open(file_path, encoding="utf-8", errors="ignore") as f:
                        snippet = f.read(4096).lower()
                elif snippet_extractor := _SNIPPET_EXTRACTORS.get(ext):
                    if (
                        deadline is not None
                        and snippet_extractor in _DEADLINE_AWARE_EXTRACTORS
                    ):
                        snippet = snippet_extractor(file_path, deadline=deadline)
                    else:
                        snippet = snippet_extractor(file_path)

    budget_exceeded = deadline is not None and time.perf_counter() >= deadline
    if effective_key is not None and not budget_exceeded:
        _SHARED_SNIPPET_CACHE.set(effective_key, snippet)
    return snippet


# ---------------------------------------------------------------------------
# Bounded Full-Text Sensitivity Extraction (Decoupled from 4 KB Fast Snippet)
# ---------------------------------------------------------------------------


def _extract_pdf_sensitivity_text(
    file_path: str,
    *,
    max_chars: int = DEFAULT_SENSITIVITY_MAX_CHARS,
    max_pages: int = DEFAULT_SENSITIVITY_MAX_PDF_PAGES,
) -> tuple[str, SensitivityEvaluationStatus, dict[str, Any]]:
    """Extract multi-page PDF text up to ``max_chars`` and ``max_pages`` for compliance scanning."""
    try:
        import pypdf
        import pypdf.errors
    except ImportError as exc:  # pragma: no cover
        return "", "ERROR", {"error": f"pypdf unavailable: {exc}"}

    try:
        with open(file_path, "rb") as f:
            header = f.read(1024)
            if b"%PDF" not in header:
                return "", "ERROR", {"error": "Invalid or corrupt PDF header"}
            f.seek(0)
            with pypdf.PdfReader(f) as reader:
                total_pages = len(reader.pages)
                parts: list[str] = []
                collected = 0
                truncated = False
                truncation_reason: str | None = None
                pages_limit = min(total_pages, max_pages)
                for page_idx in range(pages_limit):
                    page_text = reader.pages[page_idx].extract_text() or ""
                    if not page_text:
                        continue
                    remaining = (max_chars + 1) - collected
                    if len(page_text) > remaining:
                        parts.append(page_text[:remaining])
                        collected += remaining
                        truncated = True
                        truncation_reason = "MAX_CHARACTERS_EXCEEDED"
                        break
                    parts.append(page_text)
                    collected += len(page_text) + 1
                    if collected > max_chars:
                        truncated = True
                        truncation_reason = "MAX_CHARACTERS_EXCEEDED"
                        break
                if not truncated and total_pages > max_pages:
                    truncated = True
                    truncation_reason = "MAX_PAGES_EXCEEDED"
                combined = "\n".join(parts)
                if len(combined) > max_chars:
                    combined = combined[:max_chars]
                    truncated = True
                    truncation_reason = truncation_reason or "MAX_CHARACTERS_EXCEEDED"
                meta: dict[str, Any] = {"pages_scanned": min(pages_limit, total_pages)}
                if truncated:
                    meta["truncated"] = True
                    meta["truncation_reason"] = truncation_reason
                    return combined.lower(), "TRUNCATED", meta
                return combined.lower(), "OK", meta
    except (
        OSError,
        ValueError,
        RuntimeError,
        KeyError,
        IndexError,
        pypdf.errors.PyPdfError,
    ) as e:
        logger.debug(
            f"Bounded PDF sensitivity extraction failed for {file_path}: {e}",
            exc_info=True,
        )
        return "", "ERROR", {"error": str(e)}


def _extract_xlsx_sensitivity_text(
    file_path: str,
    *,
    max_chars: int = DEFAULT_SENSITIVITY_MAX_CHARS,
    max_sheets: int = DEFAULT_SENSITIVITY_MAX_XLSX_SHEETS,
    max_rows: int = DEFAULT_SENSITIVITY_MAX_XLSX_ROWS_PER_SHEET,
) -> tuple[str, SensitivityEvaluationStatus, dict[str, Any]]:
    """Extract multi-sheet XLSX text up to ``max_chars`` for compliance scanning."""
    try:
        from openpyxl.utils.exceptions import InvalidFileException

        from app.core.extractor_strategies import _stream_openpyxl_workbook
    except ImportError as exc:  # pragma: no cover
        return "", "ERROR", {"error": f"openpyxl unavailable: {exc}"}

    try:
        text, acc = _stream_openpyxl_workbook(
            file_path,
            max_sheets=max_sheets,
            max_rows=max_rows,
            max_chars=max_chars,
            skip_empty_rows=True,
            separator=" ",
            max_scanned_rows=max_rows,
        )
        meta: dict[str, Any] = {}
        if acc.truncated:
            meta["truncated"] = True
            meta["truncation_reason"] = acc.truncation_reason
            return text.lower(), "TRUNCATED", meta
        return text.lower(), "OK", meta
    except (
        OSError,
        ValueError,
        RuntimeError,
        KeyError,
        zipfile.BadZipFile,
        ET.ParseError,
        InvalidFileException,
    ) as e:
        logger.debug(
            f"Bounded XLSX sensitivity extraction failed for {file_path}: {e}",
            exc_info=True,
        )
        return "", "ERROR", {"error": str(e)}


def _extract_xls_sensitivity_text(
    file_path: str,
    *,
    max_chars: int = DEFAULT_SENSITIVITY_MAX_CHARS,
    max_sheets: int = DEFAULT_SENSITIVITY_MAX_XLSX_SHEETS,
    max_rows: int = DEFAULT_SENSITIVITY_MAX_XLSX_ROWS_PER_SHEET,
) -> tuple[str, SensitivityEvaluationStatus, dict[str, Any]]:
    """Extract multi-sheet XLS text up to ``max_chars`` for compliance scanning."""
    try:
        import xlrd  # type: ignore[import-untyped]
    except ImportError as exc:  # pragma: no cover
        return "", "ERROR", {"error": f"xlrd unavailable: {exc}"}

    try:
        with open(file_path, "rb") as f:
            wb = xlrd.open_workbook(file_contents=f.read())
        total_sheets = wb.nsheets
        sheets_limit = min(total_sheets, max_sheets)
        text_parts: list[str] = []
        curr_len = 0
        truncated = False
        truncation_reason: str | None = None
        for sheet_idx in range(sheets_limit):
            sheet = wb.sheet_by_index(sheet_idx)
            rows_limit = min(sheet.nrows, max_rows)
            for row_idx in range(rows_limit):
                row_vals = [
                    str(cell.value)
                    for cell in sheet.row(row_idx)
                    if cell.value is not None
                ]
                row_str = " ".join(row_vals).strip()
                if not row_str:
                    continue
                text_parts.append(row_str)
                curr_len += len(row_str) + 1
                if curr_len > max_chars:
                    truncated = True
                    truncation_reason = "MAX_CHARACTERS_EXCEEDED"
                    break
            if truncated:
                break
            if sheet.nrows > max_rows:
                truncated = True
                truncation_reason = "MAX_ROWS_EXCEEDED"
        if not truncated and total_sheets > max_sheets:
            truncated = True
            truncation_reason = "MAX_SHEETS_EXCEEDED"
        combined = " ".join(text_parts)
        if len(combined) > max_chars:
            combined = combined[:max_chars]
            truncated = True
            truncation_reason = truncation_reason or "MAX_CHARACTERS_EXCEEDED"
        meta: dict[str, Any] = {}
        if truncated:
            meta["truncated"] = True
            meta["truncation_reason"] = truncation_reason
            return combined.lower(), "TRUNCATED", meta
        return combined.lower(), "OK", meta
    except (
        OSError,
        ValueError,
        RuntimeError,
        KeyError,
        IndexError,
        xlrd.XLRDError,
    ) as e:
        logger.debug(
            f"Bounded XLS sensitivity extraction failed for {file_path}: {e}",
            exc_info=True,
        )
        return "", "ERROR", {"error": str(e)}


def _run_strategy_sensitivity_text(
    kind: str,
    file_path: str,
    *,
    max_chars: int = DEFAULT_SENSITIVITY_MAX_CHARS,
) -> tuple[str, SensitivityEvaluationStatus, dict[str, Any]]:
    """Extract bounded text up to ``max_chars`` via a shared extractor strategy."""
    label, fn_name, mode, encoding = _STRATEGY_SNIPPET_SPECS[kind]
    try:
        from app.core import extractor_strategies as strategies

        extractor_fn = getattr(strategies, fn_name)
        truncated = False
        truncation_reason: str | None = None
        if mode == "binary_stream":
            with open(file_path, "rb") as f:
                raw_text = extractor_fn(f, max_chars=max_chars + 1)
            if len(raw_text) > max_chars:
                raw_text = raw_text[:max_chars]
                truncated = True
                truncation_reason = "MAX_CHARACTERS_EXCEEDED"
        elif mode == "prefix":
            prefix_cap = max(max_chars * 2, 262_144)
            raw_prefix, over_cap = strategies._read_bounded_text_prefix(
                file_path, prefix_cap, encoding=encoding or "utf-8"
            )
            raw_text, acc = extractor_fn(
                raw_prefix,
                max_rows=DEFAULT_SENSITIVITY_MAX_XLSX_ROWS_PER_SHEET,
                max_chars=max_chars,
            )
            if over_cap or getattr(acc, "truncated", False):
                truncated = True
                truncation_reason = (
                    getattr(acc, "truncation_reason", None) or "MAX_CHARACTERS_EXCEEDED"
                )
        else:
            raw_text, acc = extractor_fn(
                file_path,
                max_rows=DEFAULT_SENSITIVITY_MAX_XLSX_ROWS_PER_SHEET,
                max_chars=max_chars,
            )
            if getattr(acc, "truncated", False):
                truncated = True
                truncation_reason = (
                    getattr(acc, "truncation_reason", None) or "MAX_CHARACTERS_EXCEEDED"
                )

        normalized = " ".join(raw_text.split())
        if len(normalized) > max_chars:
            normalized = normalized[:max_chars]
            truncated = True
            truncation_reason = truncation_reason or "MAX_CHARACTERS_EXCEEDED"
        meta: dict[str, Any] = {}
        if truncated:
            meta["truncated"] = True
            meta["truncation_reason"] = truncation_reason
            return normalized.lower(), "TRUNCATED", meta
        return normalized.lower(), "OK", meta
    except (
        OSError,
        ValueError,
        RuntimeError,
        KeyError,
        AttributeError,
        zipfile.BadZipFile,
        ET.ParseError,
    ) as e:
        logger.debug(
            f"Bounded {label} sensitivity extraction failed for {file_path}: {e}",
            exc_info=True,
        )
        return "", "ERROR", {"error": str(e)}


_SENSITIVITY_EXTRACTORS: dict[
    str, Callable[..., tuple[str, SensitivityEvaluationStatus, dict[str, Any]]]
] = {
    ".html": functools.partial(_run_strategy_sensitivity_text, "html"),
    ".htm": functools.partial(_run_strategy_sensitivity_text, "html"),
    ".pdf": _extract_pdf_sensitivity_text,
    ".docx": functools.partial(_run_strategy_sensitivity_text, "docx"),
    ".xlsx": _extract_xlsx_sensitivity_text,
    ".xls": _extract_xls_sensitivity_text,
    ".pptx": functools.partial(_run_strategy_sensitivity_text, "pptx"),
    ".eml": functools.partial(_run_strategy_sensitivity_text, "eml"),
    ".rtf": functools.partial(_run_strategy_sensitivity_text, "rtf"),
    ".odt": functools.partial(_run_strategy_sensitivity_text, "odt"),
}


def can_scan_file_on_disk(file_path: str) -> bool:
    """Return True if ``SensitivityEvaluator`` can directly scan ``file_path`` from disk.

    Checks whether the file extension is supported by either
    ``_PLAIN_SNIPPET_EXTENSIONS`` or ``_SENSITIVITY_EXTRACTORS``. Formats that
    require upstream OCR, audio transcription, or archive unpacking return False.
    """
    if not file_path:
        return False
    ext = os.path.splitext(file_path)[1].lower()
    return ext in _PLAIN_SNIPPET_EXTENSIONS or ext in _SENSITIVITY_EXTRACTORS


def _unwrap_caller_text(
    text_content: "str | ExtractionResult | None",
) -> tuple[str | None, bool, str | None, dict[str, Any] | None]:
    """Unwrap caller-supplied ``str`` or ``ExtractionResult`` into text and truncation metadata."""
    if text_content is None:
        return None, False, None, None
    if isinstance(text_content, str):
        return text_content, False, None, None

    from app.core.extractor import ExtractionResult, ExtractionStatus

    if isinstance(text_content, ExtractionResult):
        raw_text = (
            text_content.text
            if text_content.status == ExtractionStatus.SUCCESS
            else (text_content.text or "")
        )
        return (
            raw_text,
            bool(text_content.truncated),
            text_content.truncation_reason,
            text_content.truncated_bounds,
        )

    return str(text_content), False, None, None


def _should_use_caller_text(
    file_path: str,
    raw_text: str | None,
    *,
    caller_truncated: bool,
    text_is_complete: bool,
) -> tuple[bool, bool]:
    """Decide whether to scan caller-supplied text vs. reading ``file_path`` from disk.

    Returns ``(use_caller_text, can_read_disk)``.
    """
    can_read_disk = (
        bool(file_path)
        and os.path.isfile(file_path)
        and can_scan_file_on_disk(file_path)
    )
    if raw_text is None:
        return False, can_read_disk
    if can_read_disk:
        return bool(text_is_complete and raw_text and not caller_truncated), True
    return True, False


def _extract_bounded_sensitivity_text(
    file_path: str,
    text_content: "str | ExtractionResult | None" = None,
    *,
    max_chars: int = DEFAULT_SENSITIVITY_MAX_CHARS,
    stat_key: tuple[str, float, int] | None = None,
    text_is_complete: bool = False,
) -> tuple[str, SensitivityEvaluationStatus, dict[str, Any]]:
    """Extract normalized lowercase text up to ``max_chars`` for compliance sensitivity scanning.

    Decoupled from ``extract_fast_snippet`` (4 KB) so multi-page PDFs, multi-sheet
    spreadsheets, >4 KB caller text, and >10 MB plain-text files are scanned up to
    the configured budget with explicit ``OK``, ``TRUNCATED``, or ``ERROR`` status.

    When ``file_path`` exists on disk and ``can_scan_file_on_disk(file_path)`` is
    True, disk scanning up to ``max_chars`` is preferred unless ``text_is_complete``
    is True and the caller-supplied text is non-empty and not truncated.
    """
    raw_text, caller_truncated, caller_reason, caller_bounds = _unwrap_caller_text(
        text_content
    )
    use_caller_text, _ = _should_use_caller_text(
        file_path,
        raw_text,
        caller_truncated=caller_truncated,
        text_is_complete=text_is_complete,
    )
    if use_caller_text and raw_text is not None:
        if len(raw_text) > max_chars:
            sliced = raw_text[:max_chars].lower()
            if stat_key is not None:
                _SHARED_SNIPPET_CACHE.set(stat_key, sliced[:4096])
            meta: dict[str, Any] = {
                "truncated": True,
                "truncation_reason": caller_reason or "MAX_CHARACTERS_EXCEEDED",
                "original_chars": len(raw_text),
            }
            if caller_bounds:
                meta["truncated_bounds"] = caller_bounds
            return sliced, "TRUNCATED", meta
        normalized = raw_text.lower()
        if stat_key is not None:
            _SHARED_SNIPPET_CACHE.set(stat_key, normalized[:4096])
        if caller_truncated:
            meta = {
                "truncated": True,
                "truncation_reason": caller_reason or "CALLER_EXTRACTION_TRUNCATED",
            }
            if caller_bounds:
                meta["truncated_bounds"] = caller_bounds
            return normalized, "TRUNCATED", meta
        return normalized, "OK", {}

    if not file_path:
        return "", "OK", {}

    if not os.path.exists(file_path) or not os.path.isfile(file_path):
        return "", "OK", {}

    ext = os.path.splitext(file_path)[1].lower()
    effective_key = stat_key if stat_key is not None else get_file_stat_key(file_path)

    # Reuse shared 4 KB snippet cache only for small plain-text files whose full content fits in 4 KB
    if (
        ext in _PLAIN_SNIPPET_EXTENSIONS
        and effective_key is not None
        and effective_key[2] <= 4096
        and max_chars >= 4096
    ):
        cached = _SHARED_SNIPPET_CACHE.get(effective_key)
        if cached is not None:
            return cached, "OK", {"snippet_cache_hit": True}

    if ext in _PLAIN_SNIPPET_EXTENSIONS:
        try:
            with open(file_path, encoding="utf-8", errors="ignore") as f:
                raw = f.read(max_chars + 1)
        except OSError as e:
            logger.debug(
                f"Bounded plain-text sensitivity read failed for {file_path}: {e}",
                exc_info=True,
            )
            return "", "ERROR", {"error": str(e)}
        if len(raw) > max_chars:
            text = raw[:max_chars].lower()
            if effective_key is not None:
                _SHARED_SNIPPET_CACHE.set(effective_key, text[:4096])
            return (
                text,
                "TRUNCATED",
                {
                    "truncated": True,
                    "truncation_reason": "MAX_CHARACTERS_EXCEEDED",
                },
            )
        text = raw.lower()
        if effective_key is not None:
            _SHARED_SNIPPET_CACHE.set(effective_key, text[:4096])
        return text, "OK", {}

    if sensitivity_extractor := _SENSITIVITY_EXTRACTORS.get(ext):
        text, status, meta = sensitivity_extractor(file_path, max_chars=max_chars)
        if status != "ERROR" and effective_key is not None:
            _SHARED_SNIPPET_CACHE.set(effective_key, text[:4096])
        return text, status, meta

    return "", "OK", {}


# ---------------------------------------------------------------------------
# Token-Boundary Keyword Matching
# ---------------------------------------------------------------------------


@functools.lru_cache(maxsize=512)
def _compile_keyword_pattern(keyword: str) -> re.Pattern[str]:
    """Compile an ASCII alphanumeric token-boundary regex for a classification keyword.

    Treats underscores, hyphens, dots, slashes, and whitespace as token separators so
    ``john_cv_2026.pdf`` and ``invoice_001.pdf`` match while substring collisions inside
    technical identifiers such as ``opencv_tutorial_notes.txt`` or ``syntax_guide.md`` do not.
    """
    kw = keyword.strip().lower()
    if not kw:
        return re.compile(r"(?!x)x")

    if kw.endswith("_"):
        stem = re.escape(kw[:-1])
        return re.compile(rf"(?<![a-z0-9]){stem}_")

    if "_" in kw:
        parts = [re.escape(part) for part in kw.split("_") if part]
        joined = r"[\s_\-]+".join(parts)
        return re.compile(rf"(?<![a-z0-9]){joined}(?:s)?(?![a-z0-9])")

    if kw == "w2":
        return re.compile(r"(?<![a-z0-9])w-?2(?![a-z0-9])")

    if kw == "tax":
        return re.compile(r"(?<![a-z0-9])tax(?:es)?(?![a-z0-9])")

    if kw == "diagnosis":
        return re.compile(r"(?<![a-z0-9])diagnos(?:is|es)(?![a-z0-9])")

    if (
        len(kw) <= 3
        or kw.endswith("s")
        or kw == "hipaa"
        or any(ch.isdigit() for ch in kw)
    ):
        return re.compile(rf"(?<![a-z0-9]){re.escape(kw)}(?![a-z0-9])")

    return re.compile(rf"(?<![a-z0-9]){re.escape(kw)}(?:s)?(?![a-z0-9])")


def _keyword_matches_tokens(keyword: str, text_to_check: str) -> bool:
    """Return True when keyword appears on word/token boundaries in text_to_check."""
    if not keyword or not text_to_check:
        return False
    return _compile_keyword_pattern(keyword).search(text_to_check) is not None


# ---------------------------------------------------------------------------
# Sensitivity Tier Rules (Extension-Agnostic)
# ---------------------------------------------------------------------------

_CRITICAL_KEYWORDS: tuple[tuple[str, str], ...] = (
    ("critical.medical_keyword:patient", "patient"),
    ("critical.medical_keyword:clinical", "clinical"),
    ("critical.medical_keyword:medical", "medical"),
    ("critical.medical_keyword:lab_report", "lab_report"),
    ("critical.medical_keyword:prescription", "prescription"),
    ("critical.medical_keyword:health", "health"),
    ("critical.medical_keyword:doctor", "doctor"),
    ("critical.medical_keyword:hipaa", "hipaa"),
    ("critical.medical_keyword:diagnosis", "diagnosis"),
    ("critical.medical_keyword:hospital", "hospital"),
    ("critical.medical_keyword:pharma", "pharma"),
    ("critical.medical_keyword:pathology", "pathology"),
    ("critical.medical_keyword:radiology", "radiology"),
    ("critical.medical_keyword:blood_work", "blood_work"),
    ("critical.medical_keyword:ehr", "ehr"),
    ("critical.medical_keyword:mrn", "mrn"),
    ("critical.medical_keyword:medical_record", "medical_record"),
    ("critical.medical_keyword:protected_health", "protected_health"),
    ("critical.medical_keyword:biopsy", "biopsy"),
    ("critical.medical_keyword:oncology", "oncology"),
    ("critical.medical_keyword:immunization", "immunization"),
    ("critical.medical_keyword:discharge_summary", "discharge_summary"),
    ("critical.medical_keyword:icd10", "icd10"),
    ("critical.medical_keyword:icd_10", "icd_10"),
)

_CRITICAL_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "critical.phi_pattern:mrn_identifier",
        re.compile(
            r"(?<![a-z0-9])(?:mrn|medical[\s_-]*record[\s_-]*(?:number|no|id|#))\s*[:=#-]?\s*[a-z0-9-]{4,20}(?![a-z0-9])",
            re.IGNORECASE,
        ),
    ),
    (
        "critical.phi_pattern:icd10_code",
        re.compile(
            r"(?<![a-z0-9])icd[\s_-]*10(?:\s*cm)?\s*[:=#-]?\s*[a-tv-z][0-9]{2}(?:\.[0-9a-z]{1,4})?(?![a-z0-9])",
            re.IGNORECASE,
        ),
    ),
    (
        "critical.phi_pattern:hipaa_identifier",
        re.compile(
            r"(?<![a-z0-9])(?:hipaa[\s_-]*(?:protected|covered|authorization|notice|compliance)|protected[\s_-]+health[\s_-]+information|phi[\s_-]*(?:record|export|data))(?![a-z0-9])",
            re.IGNORECASE,
        ),
    ),
    (
        "critical.phi_pattern:npi_identifier",
        re.compile(
            r"(?<![a-z0-9])(?:npi|national[\s_-]+provider[\s_-]+identifier)\s*[:=#-]?\s*\d{10}(?![a-z0-9])",
            re.IGNORECASE,
        ),
    ),
)

_HIGH_KEYWORDS: tuple[tuple[str, str], ...] = (
    # Financial
    ("high.financial_keyword:invoice", "invoice"),
    ("high.financial_keyword:receipt", "receipt"),
    ("high.financial_keyword:tax", "tax"),
    ("high.financial_keyword:statement", "statement"),
    ("high.financial_keyword:w2", "w2"),
    ("high.financial_keyword:financial", "financial"),
    ("high.financial_keyword:payroll", "payroll"),
    ("high.financial_keyword:accounting", "accounting"),
    ("high.financial_keyword:balance", "balance"),
    ("high.financial_keyword:ledger", "ledger"),
    ("high.financial_keyword:audit", "audit"),
    ("high.financial_keyword:billing", "billing"),
    ("high.financial_keyword:expense", "expense"),
    ("high.financial_keyword:revenue", "revenue"),
    ("high.financial_keyword:invoice_", "invoice_"),
    ("high.financial_keyword:receipt_", "receipt_"),
    # Legal
    ("high.legal_keyword:contract", "contract"),
    ("high.legal_keyword:nda", "nda"),
    ("high.legal_keyword:agreement", "agreement"),
    ("high.legal_keyword:patent", "patent"),
    ("high.legal_keyword:compliance", "compliance"),
    ("high.legal_keyword:legal", "legal"),
    ("high.legal_keyword:terms", "terms"),
    ("high.legal_keyword:license", "license"),
    ("high.legal_keyword:privacy", "privacy"),
    ("high.legal_keyword:lawsuit", "lawsuit"),
    ("high.legal_keyword:court", "court"),
    ("high.legal_keyword:bylaws", "bylaws"),
    ("high.legal_keyword:affidavit", "affidavit"),
    ("high.legal_keyword:subpoena", "subpoena"),
    # Personal PII
    ("high.pii_keyword:passport", "passport"),
    ("high.pii_keyword:id_card", "id_card"),
    ("high.pii_keyword:driver_license", "driver_license"),
    ("high.pii_keyword:resume", "resume"),
    ("high.pii_keyword:cv", "cv"),
    ("high.pii_keyword:ssn", "ssn"),
    ("high.pii_keyword:tax_return", "tax_return"),
    ("high.pii_keyword:personal", "personal"),
    ("high.pii_keyword:birth_certificate", "birth_certificate"),
)

_HIGH_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "high.pii_pattern:ssn_pattern",
        re.compile(r"(?<!\d)\d{3}-\d{2}-\d{4}(?!\d)"),
    ),
    (
        "high.pii_pattern:ein_pattern",
        re.compile(
            r"(?<![a-z0-9])(?:ein|tin|tax[\s_-]*id)\s*[:=#-]?\s*\d{2}-\d{7}(?!\d)",
            re.IGNORECASE,
        ),
    ),
    (
        "high.pii_pattern:credit_card_pattern",
        re.compile(r"(?<!\d)(?:\d{4}-){3}\d{4}(?!\d)"),
    ),
    (
        "high.pii_pattern:passport_number",
        re.compile(
            r"(?<![a-z0-9])passport[\s_-]*(?:number|no|id|#)\s*[:=#-]?\s*[a-z0-9]{6,12}(?![a-z0-9])",
            re.IGNORECASE,
        ),
    ),
)

_MEDIUM_KEYWORDS: tuple[tuple[str, str], ...] = (
    ("medium.admin_keyword:memo", "memo"),
    ("medium.admin_keyword:agenda", "agenda"),
    ("medium.admin_keyword:minutes", "minutes"),
    ("medium.admin_keyword:report", "report"),
    ("medium.admin_keyword:presentation", "presentation"),
    ("medium.admin_keyword:deck", "deck"),
    ("medium.admin_keyword:slides", "slides"),
    ("medium.admin_keyword:meeting", "meeting"),
    ("medium.admin_keyword:notice", "notice"),
    ("medium.admin_keyword:schedule", "schedule"),
    ("medium.admin_keyword:plan", "plan"),
    ("medium.admin_keyword:confidential", "confidential"),
    ("medium.admin_keyword:internal_only", "internal_only"),
)

_LOW_KEYWORDS: tuple[tuple[str, str], ...] = (
    ("low.technical_keyword:log", "log"),
    ("low.technical_keyword:config", "config"),
    ("low.technical_keyword:spec", "spec"),
    ("low.technical_keyword:build", "build"),
    ("low.technical_keyword:code", "code"),
    ("low.technical_keyword:readme", "readme"),
    ("low.technical_keyword:script", "script"),
    ("low.technical_keyword:source", "source"),
    ("low.technical_keyword:repo", "repo"),
    ("low.technical_keyword:database", "database"),
    ("low.technical_keyword:schema", "schema"),
    ("low.technical_keyword:api_spec", "api_spec"),
)

_TOKEN_RE: re.Pattern[str] = re.compile(r"[a-z0-9]+")

# Necessary lowercase substring guards for structured PHI/PII patterns so scanning
# large documents avoids unnecessary regex passes with zero false negatives.
_PATTERN_SUBSTRING_GUARDS: dict[str, tuple[str, ...]] = {
    "critical.phi_pattern:mrn_identifier": ("mrn", "medical"),
    "critical.phi_pattern:icd10_code": ("icd",),
    "critical.phi_pattern:hipaa_identifier": ("hipaa", "protected", "phi"),
    "critical.phi_pattern:npi_identifier": ("npi", "national"),
    "high.pii_pattern:ssn_pattern": ("-",),
    "high.pii_pattern:ein_pattern": ("ein", "tin", "tax"),
    "high.pii_pattern:credit_card_pattern": ("-",),
    "high.pii_pattern:passport_number": ("passport",),
}


def _keyword_exact_tokens(keyword: str) -> tuple[str, ...] | None:
    """Return exact matching lowercase tokens for a single-token keyword, or None for compound rules."""
    kw = keyword.strip().lower()
    if not kw or kw.endswith("_") or "_" in kw or kw == "w2":
        return None
    if kw == "tax":
        return ("tax", "taxes")
    if kw == "diagnosis":
        return ("diagnosis", "diagnoses")
    if (
        len(kw) <= 3
        or kw.endswith("s")
        or kw == "hipaa"
        or any(ch.isdigit() for ch in kw)
    ):
        return (kw,)
    return (kw, f"{kw}s")


def _compile_tier_matcher(tier_cfg: dict[str, Any]) -> dict[str, Any]:
    """Build a precompiled single-pass token + guarded-pattern matcher for a tier."""
    token_rules: dict[str, list[str]] = {}
    compound_rules: list[tuple[str, str, tuple[str, ...], re.Pattern[str]]] = []
    rule_order: list[str] = []

    for rule_id, kw in tier_cfg["keywords"]:
        rule_order.append(rule_id)
        exact = _keyword_exact_tokens(kw)
        if exact is not None:
            for tok in exact:
                token_rules.setdefault(tok, []).append(rule_id)
            continue

        kw_s = kw.strip().lower()
        if kw_s == "w2":
            token_rules.setdefault("w2", []).append(rule_id)
            compound_rules.append(
                (rule_id, "w2_hyphen", ("w", "2"), _compile_keyword_pattern(kw_s))
            )
        elif kw_s.endswith("_"):
            stem = kw_s[:-1]
            compound_rules.append(
                (rule_id, "underscore_suffix", (stem,), _compile_keyword_pattern(kw_s))
            )
        else:
            parts = tuple(p for p in kw_s.split("_") if p)
            compound_rules.append(
                (rule_id, "compound", parts, _compile_keyword_pattern(kw_s))
            )

    pattern_rules: list[tuple[str, tuple[str, ...] | None, re.Pattern[str]]] = []
    for rule_id, pattern in tier_cfg["patterns"]:
        rule_order.append(rule_id)
        pattern_rules.append((rule_id, _PATTERN_SUBSTRING_GUARDS.get(rule_id), pattern))

    return {
        "rule_order": tuple(rule_order),
        "token_rules": token_rules,
        "compound_rules": tuple(compound_rules),
        "pattern_rules": tuple(pattern_rules),
    }


class SensitivityEvaluator:
    """Thread-safe, deterministic content-based compliance sensitivity evaluator.

    Evaluates all sensitivity tiers (``CRITICAL``, ``HIGH``, ``MEDIUM``, ``LOW``)
    independently using token-boundary keywords and structured pattern indicators.
    File extensions are never used as negative or overriding signals.
    """

    RULE_VERSION: str = SENSITIVITY_RULE_VERSION

    TIER_RULES: dict[str, dict[str, Any]] = {
        "CRITICAL": {
            "keywords": _CRITICAL_KEYWORDS,
            "patterns": _CRITICAL_PATTERNS,
            "base_score": 0.95,
            "step_score": 0.01,
            "max_score": 1.0,
        },
        "HIGH": {
            "keywords": _HIGH_KEYWORDS,
            "patterns": _HIGH_PATTERNS,
            "base_score": 0.85,
            "step_score": 0.02,
            "max_score": 0.94,
        },
        "MEDIUM": {
            "keywords": _MEDIUM_KEYWORDS,
            "patterns": (),
            "base_score": 0.50,
            "step_score": 0.05,
            "max_score": 0.75,
        },
        "LOW": {
            "keywords": _LOW_KEYWORDS,
            "patterns": (),
            "base_score": 0.20,
            "step_score": 0.0,
            "max_score": 0.20,
        },
    }

    def __init__(
        self,
        max_cache_size: int = 2000,
        rule_version: str | None = None,
        max_chars: int = DEFAULT_SENSITIVITY_MAX_CHARS,
    ) -> None:
        """Initialize SensitivityEvaluator with bounded stat-keyed + rule-versioned caching."""
        self.rule_version = rule_version or self.RULE_VERSION
        self.max_chars = max(1, int(max_chars))
        self.memory_cache = BoundedMemoryCache[
            tuple[str, float, int, str], SensitivityEvaluationResult
        ](max_size=max_cache_size)
        self._compiled_tiers: dict[str, dict[str, Any]] = {
            tier_name: _compile_tier_matcher(tier_cfg)
            for tier_name, tier_cfg in self.TIER_RULES.items()
        }

    def clear_cache(self) -> None:
        """Clear in-memory sensitivity evaluation cache."""
        self.memory_cache.clear()

    def invalidate(self, file_path: str) -> None:
        """Invalidate cached evaluation results and shared snippet for ``file_path``."""
        try:
            abs_path = os.path.abspath(file_path).replace("\\", "/")
            keys_to_purge = [
                k
                for k in self.memory_cache.keys()
                if isinstance(k, tuple) and k[0] == abs_path
            ]
            for k in keys_to_purge:
                self.memory_cache.invalidate(k)
        except (OSError, ValueError, TypeError) as e:
            logger.debug(f"Could not invalidate sensitivity cache for {file_path}: {e}")
        invalidate_shared_snippet(file_path)

    def _evaluate_tier(
        self,
        tier_name: str,
        text_to_check: str,
        *,
        tokens: set[str] | None = None,
    ) -> list[str]:
        """Return ordered matched rule IDs for a single sensitivity tier using compiled matchers."""
        if not text_to_check:
            return []
        compiled = self._compiled_tiers.get(tier_name)
        if compiled is None:
            compiled = _compile_tier_matcher(self.TIER_RULES[tier_name])
            self._compiled_tiers[tier_name] = compiled

        token_set = (
            tokens if tokens is not None else set(_TOKEN_RE.findall(text_to_check))
        )
        matched_set: set[str] = set()

        token_rules: dict[str, list[str]] = compiled["token_rules"]
        for tok in token_set:
            if rules_for_tok := token_rules.get(tok):
                matched_set.update(rules_for_tok)

        for rule_id, kind, req_parts, pattern in compiled["compound_rules"]:
            if rule_id in matched_set:
                continue
            if kind == "underscore_suffix":
                if (
                    req_parts[0] in token_set
                    and "_" in text_to_check
                    and pattern.search(text_to_check) is not None
                ):
                    matched_set.add(rule_id)
            elif kind == "w2_hyphen":
                if (
                    "w" in token_set
                    and "2" in token_set
                    and "-" in text_to_check
                    and pattern.search(text_to_check) is not None
                ):
                    matched_set.add(rule_id)
            else:
                if (
                    req_parts
                    and req_parts[0] in token_set
                    and (req_parts[-1] in token_set or f"{req_parts[-1]}s" in token_set)
                    and pattern.search(text_to_check) is not None
                ):
                    matched_set.add(rule_id)

        for rule_id, guards, pattern in compiled["pattern_rules"]:
            if guards is not None and not any(g in text_to_check for g in guards):
                continue
            if pattern.search(text_to_check) is not None:
                matched_set.add(rule_id)

        return [r for r in compiled["rule_order"] if r in matched_set]

    def evaluate(
        self,
        file_path: str,
        text_content: "str | ExtractionResult | None" = None,
        *,
        filename: str | None = None,
        cache_key_path: str | None = None,
        text_is_complete: bool = False,
    ) -> SensitivityEvaluationResult:
        """Evaluate file sensitivity across all tiers independently.

        Inspects filename stem (without extension bias) and bounded full-text content
        up to ``self.max_chars`` (default 256 KB). Prefers disk scanning up to
        ``self.max_chars`` for disk-scannable formats unless ``text_is_complete=True``
        with non-empty, non-truncated caller text. Caches non-error disk-authoritative
        results by ``(abs_path, mtime, size, rule_version)``.
        """
        start_time = time.perf_counter()
        try:
            if not file_path and not filename and text_content is None:
                return SensitivityEvaluationResult(
                    rule_version=self.rule_version,
                    evaluation_status="OK",
                    chars_scanned=0,
                )

            raw_text, caller_truncated, _, _ = _unwrap_caller_text(text_content)
            use_caller_text, can_read_disk = _should_use_caller_text(
                file_path,
                raw_text,
                caller_truncated=caller_truncated,
                text_is_complete=text_is_complete,
            )
            disk_authoritative = not use_caller_text and can_read_disk

            stat_key = (
                get_canonical_stat_key(file_path, cache_key_path)
                if (file_path or cache_key_path)
                else None
            )
            filename_matches_key = filename is None or (
                stat_key is not None and os.path.basename(stat_key[0]) == filename
            )
            use_cache = (
                stat_key is not None
                and (disk_authoritative or text_content is None)
                and filename_matches_key
            )
            cache_key = (
                (stat_key[0], stat_key[1], stat_key[2], self.rule_version)
                if use_cache and stat_key is not None
                else None
            )

            if cache_key is not None:
                cached_res = self.memory_cache.get(cache_key)
                if cached_res is not None:
                    elapsed_ms = (time.perf_counter() - start_time) * 1000.0
                    if isinstance(cached_res.metadata, dict):
                        cached_res.metadata["latency_ms"] = elapsed_ms
                        cached_res.metadata["cache_hit"] = True
                    return cached_res

            # Strip file extension from filename so extensions never act as signals
            raw_name = (
                filename if filename is not None else os.path.basename(file_path or "")
            )
            fn_stem = os.path.splitext(raw_name)[0].lower()

            body_text, eval_status, extract_meta = _extract_bounded_sensitivity_text(
                file_path,
                text_content=text_content,
                max_chars=self.max_chars,
                stat_key=stat_key,
                text_is_complete=text_is_complete,
            )

            if eval_status == "ERROR":
                elapsed_ms = (time.perf_counter() - start_time) * 1000.0
                return SensitivityEvaluationResult(
                    sensitivity_rating="UNVERIFIED",
                    sensitivity_score=0.0,
                    matched_rules=[],
                    rule_version=self.rule_version,
                    evaluation_status="ERROR",
                    chars_scanned=0,
                    metadata={
                        "latency_ms": elapsed_ms,
                        "file_path": file_path,
                        "cache_hit": False,
                        **extract_meta,
                    },
                )

            text_to_check = f"{fn_stem} {body_text}".strip()
            tokens = set(_TOKEN_RE.findall(text_to_check))

            # Evaluate all tiers independently
            tier_matches: dict[str, list[str]] = {}
            all_matched_rules: list[str] = []
            for tier_name in ("CRITICAL", "HIGH", "MEDIUM", "LOW"):
                matches = self._evaluate_tier(tier_name, text_to_check, tokens=tokens)
                if matches:
                    tier_matches[tier_name] = matches
                    all_matched_rules.extend(matches)

            winning_tier = "LOW"
            winning_score = 0.0
            for tier_name in ("CRITICAL", "HIGH", "MEDIUM", "LOW"):
                matches = tier_matches.get(tier_name)
                if matches:
                    cfg = self.TIER_RULES[tier_name]
                    winning_tier = tier_name
                    winning_score = round(
                        min(
                            cfg["base_score"]
                            + max(0, len(matches) - 1) * cfg["step_score"],
                            cfg["max_score"],
                        ),
                        4,
                    )
                    break

            elapsed_ms = (time.perf_counter() - start_time) * 1000.0
            result = SensitivityEvaluationResult(
                sensitivity_rating=winning_tier,
                sensitivity_score=winning_score,
                matched_rules=all_matched_rules,
                rule_version=self.rule_version,
                tier_matches=tier_matches,
                evaluation_status=eval_status,
                chars_scanned=len(body_text),
                metadata={
                    "latency_ms": elapsed_ms,
                    "file_path": file_path,
                    "cache_hit": False,
                    **extract_meta,
                },
            )

            if cache_key is not None:
                self.memory_cache.set(cache_key, result)

            return result
        except (OSError, ValueError, TypeError, RuntimeError) as e:
            logger.warning(
                f"SensitivityEvaluator error for {file_path!r}: {e}. Returning UNVERIFIED error result.",
                exc_info=True,
            )
            return SensitivityEvaluationResult(
                sensitivity_rating="UNVERIFIED",
                sensitivity_score=0.0,
                matched_rules=[],
                rule_version=self.rule_version,
                evaluation_status="ERROR",
                chars_scanned=0,
                metadata={"error": str(e), "file_path": file_path},
            )
