"""Jev Non-Generative Fast-Path Classifier Engine.

Provides ultra-fast, local, deterministic document classification, sensitivity rating,
and archival prioritization within a sub-150 ms SLA to bypass heavy generative AI processing.
"""

import json
import logging
import os
import time
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from app.core.cache import BoundedMemoryCache
from app.core.sensitivity_evaluator import (
    _PLAIN_SNIPPET_EXTENSIONS,
    _SNIPPET_EXTRACTORS,
    _STRATEGY_SNIPPET_SPECS,
    _compile_keyword_pattern,
    _extract_docx_snippet,
    _extract_pdf_snippet,
    _extract_pptx_snippet,
    _extract_xls_snippet,
    _extract_xlsx_snippet,
    _keyword_matches_tokens,
    _run_strategy_snippet,
    clear_shared_snippet_cache,
    extract_fast_snippet,
    get_canonical_stat_key,
    get_file_stat_key,
    invalidate_shared_snippet,
    warmup_fast_snippet_parsers,
)

__all__ = [
    "JevClassificationResult",
    "JevClassifierEngine",
    "_PLAIN_SNIPPET_EXTENSIONS",
    "_SNIPPET_EXTRACTORS",
    "_STRATEGY_SNIPPET_SPECS",
    "_compile_keyword_pattern",
    "_extract_docx_snippet",
    "_extract_pdf_snippet",
    "_extract_pptx_snippet",
    "_extract_xls_snippet",
    "_extract_xlsx_snippet",
    "_keyword_matches_tokens",
    "_run_strategy_snippet",
    "warmup_fast_snippet_parsers",
]

logger = logging.getLogger(__name__)


class JevClassificationResult(BaseModel):
    """Typed Pydantic schema for Jev non-generative classification results."""

    category: str = Field(default="Unclassified")
    sensitivity_rating: str = Field(default="LOW")
    sensitivity_score: float = Field(default=0.0)
    archival_priority: int = Field(default=3)
    archival_priority_score: float = Field(default=0.0)
    confidence: float = Field(default=0.0)
    is_classified: bool = Field(default=False)
    metadata: dict[str, Any] = Field(default_factory=dict)

    model_config = ConfigDict(extra="allow", populate_by_name=True)

    def model_dump(self, *args, **kwargs) -> dict[str, Any]:
        """Dump the result as a standard dictionary."""
        d = super().model_dump(*args, **kwargs)
        return d

    def dict(self, *args, **kwargs) -> dict[str, Any]:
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


class JevClassifierEngine:
    """Thread-safe, non-generative document classification engine."""

    CATEGORY_RULES: dict[str, dict[str, Any]] = {
        "Financial": {
            "keywords": [
                "invoice",
                "receipt",
                "tax",
                "statement",
                "w2",
                "financial",
                "payroll",
                "accounting",
                "balance",
                "ledger",
                "audit",
                "billing",
                "expense",
                "revenue",
                "invoice_",
                "receipt_",
            ],
            "extensions": [".csv", ".xlsx", ".xls"],
            "sensitivity_rating": "HIGH",
            "sensitivity_score": 0.85,
            "archival_priority": 1,
            "archival_priority_score": 0.90,
            "target_category": "Financial Reports",
        },
        "Legal": {
            "keywords": [
                "contract",
                "nda",
                "agreement",
                "patent",
                "compliance",
                "legal",
                "terms",
                "license",
                "privacy",
                "lawsuit",
                "court",
                "bylaws",
                "affidavit",
                "subpoena",
            ],
            "extensions": [".pdf", ".docx"],
            "sensitivity_rating": "HIGH",
            "sensitivity_score": 0.80,
            "archival_priority": 1,
            "archival_priority_score": 0.85,
            "target_category": "Legal Documents",
        },
        "Medical": {
            "keywords": [
                "patient",
                "clinical",
                "medical",
                "lab_report",
                "prescription",
                "health",
                "doctor",
                "hipaa",
                "diagnosis",
                "hospital",
                "pharma",
                "pathology",
                "radiology",
                "blood_work",
            ],
            "extensions": [],
            "sensitivity_rating": "CRITICAL",
            "sensitivity_score": 0.95,
            "archival_priority": 1,
            "archival_priority_score": 0.95,
            "target_category": "Medical & Clinical Records",
        },
        "Personal": {
            "keywords": [
                "passport",
                "id_card",
                "driver_license",
                "resume",
                "cv",
                "ssn",
                "tax_return",
                "personal",
                "birth_certificate",
            ],
            "extensions": [],
            "sensitivity_rating": "HIGH",
            "sensitivity_score": 0.90,
            "archival_priority": 2,
            "archival_priority_score": 0.70,
            "target_category": "Personal Records",
        },
        "Technical": {
            "keywords": [
                "log",
                "config",
                "spec",
                "build",
                "code",
                "readme",
                "script",
                "source",
                "repo",
                "database",
                "schema",
                "api_spec",
            ],
            "extensions": [
                ".py",
                ".js",
                ".json",
                ".yaml",
                ".yml",
                ".xml",
                ".log",
                ".sql",
                ".sh",
                ".bat",
            ],
            "sensitivity_rating": "LOW",
            "sensitivity_score": 0.20,
            "archival_priority": 4,
            "archival_priority_score": 0.30,
            "target_category": "Technical & Data Assets",
        },
        "Administrative": {
            "keywords": [
                "memo",
                "agenda",
                "minutes",
                "report",
                "presentation",
                "deck",
                "slides",
                "meeting",
                "notice",
                "schedule",
                "plan",
            ],
            "extensions": [".pptx", ".ppt", ".key"],
            "sensitivity_rating": "MEDIUM",
            "sensitivity_score": 0.50,
            "archival_priority": 3,
            "archival_priority_score": 0.50,
            "target_category": "Administrative Records",
        },
    }

    @classmethod
    def get_supported_extensions(cls) -> set:
        """Collect all extension strings defined in CATEGORY_RULES in lowercase."""
        exts = set()
        for rules in cls.CATEGORY_RULES.values():
            for ext in rules.get("extensions", []):
                if ext:
                    exts.add(ext.lower())
        return exts

    def __init__(
        self,
        confidence_threshold: float = 0.5,
        db_path: str | None = None,
        worker: Any = None,
        max_cache_size: int = 1000,
    ):
        """Initialize JevClassifierEngine with confidence threshold and two-tier caching."""
        self.confidence_threshold = confidence_threshold
        self.db_path = db_path
        self.worker = worker
        self.memory_cache = BoundedMemoryCache[
            tuple[str, float, int], JevClassificationResult
        ](max_size=max_cache_size)
        if self.db_path:
            self._init_db()

    def set_database(self, db_path: str, worker: Any = None) -> None:
        """Bind or update the persistent SQLite database and worker for caching."""
        self.db_path = db_path
        if worker is not None:
            self.worker = worker
        self._init_db()

    def _init_db(self) -> None:
        """Ensure the jev_classification_cache table exists in the database."""
        if not self.db_path:
            return
        try:
            from app.core.db_conn import get_db_connection

            conn = get_db_connection(self.db_path)
            with conn:
                conn.execute("""
                    CREATE TABLE IF NOT EXISTS jev_classification_cache (
                        file_path TEXT PRIMARY KEY,
                        mtime REAL NOT NULL,
                        size INTEGER NOT NULL,
                        category TEXT NOT NULL,
                        sensitivity_rating TEXT NOT NULL,
                        sensitivity_score REAL NOT NULL,
                        archival_priority INTEGER NOT NULL,
                        archival_priority_score REAL NOT NULL,
                        confidence REAL NOT NULL,
                        is_classified INTEGER NOT NULL,
                        metadata TEXT NOT NULL,
                        updated_at REAL NOT NULL
                    )
                """)
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_jev_cache_lookup ON jev_classification_cache (file_path, mtime, size)"
                )
        except Exception as e:
            logger.warning(
                f"Failed to initialize jev_classification_cache DB table: {e}",
                exc_info=True,
            )

    def _get_file_stat_key(self, file_path: str) -> tuple[str, float, int] | None:
        """Calculate a fast file stat key (abs_path, mtime, size) before inspecting file contents."""
        return get_file_stat_key(file_path)

    def clear_cache(self) -> None:
        """Clear both in-memory and persistent database classification caches."""
        try:
            self.memory_cache.clear()
            clear_shared_snippet_cache()
            if self.db_path:
                db_path = self.db_path

                def _write_delete_all():
                    from app.core.db import _SENSITIVE_EXEMPLAR_RATINGS, Database
                    from app.core.db_conn import get_db_connection

                    ratings_sql = ", ".join(
                        f"'{r}'" for r in _SENSITIVE_EXEMPLAR_RATINGS
                    )
                    conn = get_db_connection(db_path)
                    with conn:
                        has_sensitive = (
                            conn.execute(
                                f"SELECT 1 FROM jev_classification_cache WHERE UPPER(sensitivity_rating) IN ({ratings_sql}) LIMIT 1"
                            ).fetchone()
                            is not None
                        )
                        conn.execute("DELETE FROM jev_classification_cache")
                        if has_sensitive:
                            if conn.execute(
                                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='tfidf_matrix_cache'"
                            ).fetchone():
                                conn.execute("DELETE FROM tfidf_matrix_cache")
                            Database._invalidate_matrix_lru_for_db_path(db_path, None)

                if self.worker and hasattr(self.worker, "execute_write_async"):
                    self.worker.execute_write_async(_write_delete_all)
                else:
                    _write_delete_all()
        except Exception as e:
            logger.warning(f"Failed to clear classification cache: {e}", exc_info=True)

    def invalidate(self, file_path: str) -> None:
        """Invalidate both in-memory and persistent database cache entries for a file."""
        try:
            abs_path = os.path.abspath(file_path).replace("\\", "/")
            keys_to_purge = [
                k
                for k in self.memory_cache.keys()
                if (isinstance(k, tuple) and k[0] == abs_path) or k == abs_path
            ]
            for k in keys_to_purge:
                self.memory_cache.invalidate(k)
            invalidate_shared_snippet(file_path)

            if self.db_path:
                db_path = self.db_path

                def _write_delete():
                    from app.core.db import _SENSITIVE_EXEMPLAR_RATINGS, Database
                    from app.core.db_conn import get_db_connection

                    conn = get_db_connection(db_path)
                    with conn:
                        prev_row = conn.execute(
                            "SELECT sensitivity_rating FROM jev_classification_cache WHERE file_path = ?",
                            (abs_path,),
                        ).fetchone()
                        prev_rating = (
                            str(prev_row[0]).upper() if prev_row and prev_row[0] else ""
                        )
                        conn.execute(
                            "DELETE FROM jev_classification_cache WHERE file_path = ?",
                            (abs_path,),
                        )
                        if prev_rating in _SENSITIVE_EXEMPLAR_RATINGS:
                            Database._invalidate_tfidf_matrix_cache_for_filepath_conn(
                                conn, db_path, abs_path
                            )

                if self.worker and hasattr(self.worker, "execute_write_async"):
                    self.worker.execute_write_async(_write_delete)
                else:
                    _write_delete()
        except Exception as e:
            logger.warning(
                f"Failed to invalidate cache for {file_path}: {e}", exc_info=True
            )

    def _get_from_db(
        self, stat_key: tuple[str, float, int]
    ) -> JevClassificationResult | None:
        """Query persistent SQLite database table for a cached result matching file path, mtime, and size."""
        if not self.db_path:
            return None
        abs_path, mtime, size = stat_key
        try:
            from app.core.db_conn import get_db_connection

            conn = get_db_connection(self.db_path)
            with conn:
                cursor = conn.execute(
                    """SELECT mtime, size, category, sensitivity_rating, sensitivity_score,
                              archival_priority, archival_priority_score, confidence,
                              is_classified, metadata
                       FROM jev_classification_cache
                       WHERE file_path = ?""",
                    (abs_path,),
                )
                row = cursor.fetchone()

            if row:
                (
                    db_mtime,
                    db_size,
                    category,
                    sens_rat,
                    sens_score,
                    arch_prio,
                    arch_score,
                    conf,
                    is_class,
                    meta_json,
                ) = row
                if abs(float(db_mtime) - float(mtime)) <= 0.05 and int(db_size) == int(
                    size
                ):
                    try:
                        metadata = json.loads(meta_json) if meta_json else {}
                    except (ValueError, TypeError):
                        metadata = {}
                    return JevClassificationResult(
                        category=category,
                        sensitivity_rating=sens_rat,
                        sensitivity_score=sens_score,
                        archival_priority=arch_prio,
                        archival_priority_score=arch_score,
                        confidence=conf,
                        is_classified=bool(is_class),
                        metadata=metadata,
                    )
                else:
                    self.invalidate(abs_path)
        except Exception as e:
            logger.warning(
                f"Database cache query failed for {abs_path}: {e}", exc_info=True
            )
        return None

    def _save_to_db(
        self, stat_key: tuple[str, float, int], result: JevClassificationResult
    ) -> None:
        """Persist a classification result into SQLite database via DBWorker."""
        db_path = self.db_path
        if not db_path:
            return
        abs_path, mtime, size = stat_key
        try:
            meta_str = json.dumps(result.metadata or {})
            now = time.time()

            from app.core.db import _SENSITIVE_EXEMPLAR_RATINGS, Database

            new_rating = str(result.sensitivity_rating or "").upper()
            if new_rating in _SENSITIVE_EXEMPLAR_RATINGS:
                Database._invalidate_matrix_lru_for_db_path(
                    db_path, None, abs_filepath=abs_path
                )

            def _write_upsert():
                from app.core.db_conn import get_db_connection

                conn = get_db_connection(db_path)
                with conn:
                    prev_row = conn.execute(
                        "SELECT sensitivity_rating FROM jev_classification_cache WHERE file_path = ?",
                        (abs_path,),
                    ).fetchone()
                    prev_rating = (
                        str(prev_row[0]).upper() if prev_row and prev_row[0] else ""
                    )
                    conn.execute(
                        """INSERT INTO jev_classification_cache (
                            file_path, mtime, size, category, sensitivity_rating,
                            sensitivity_score, archival_priority, archival_priority_score,
                            confidence, is_classified, metadata, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(file_path) DO UPDATE SET
                            mtime = excluded.mtime,
                            size = excluded.size,
                            category = excluded.category,
                            sensitivity_rating = excluded.sensitivity_rating,
                            sensitivity_score = excluded.sensitivity_score,
                            archival_priority = excluded.archival_priority,
                            archival_priority_score = excluded.archival_priority_score,
                            confidence = excluded.confidence,
                            is_classified = excluded.is_classified,
                            metadata = excluded.metadata,
                            updated_at = excluded.updated_at
                        """,
                        (
                            abs_path,
                            mtime,
                            size,
                            result.category,
                            result.sensitivity_rating,
                            result.sensitivity_score,
                            result.archival_priority,
                            result.archival_priority_score,
                            result.confidence,
                            1 if result.is_classified else 0,
                            meta_str,
                            now,
                        ),
                    )
                    if (
                        prev_rating in _SENSITIVE_EXEMPLAR_RATINGS
                        or new_rating in _SENSITIVE_EXEMPLAR_RATINGS
                    ):
                        Database._invalidate_tfidf_matrix_cache_for_filepath_conn(
                            conn, db_path, abs_path
                        )
                    if new_rating in _SENSITIVE_EXEMPLAR_RATINGS:
                        Database._evict_document_vectors_for_filepath_conn(
                            conn, db_path, abs_path
                        )

            if self.worker and hasattr(self.worker, "execute_write_async"):
                self.worker.execute_write_async(_write_upsert)
            else:
                _write_upsert()
        except Exception as e:
            logger.warning(
                f"Failed to persist classification result for {abs_path}: {e}",
                exc_info=True,
            )

    def _score_text(
        self, text_to_check: str, ext: str
    ) -> tuple[tuple[str, dict[str, Any]] | None, float]:
        """Score text and file extension against CATEGORY_RULES."""
        best_match: tuple[str, dict[str, Any]] | None = None
        best_score = 0.0

        for cat_name, rules in self.CATEGORY_RULES.items():
            match_score = 0.0
            # Check keyword matches on word/token boundaries
            kw_matches = sum(
                1
                for kw in rules["keywords"]
                if _keyword_matches_tokens(kw, text_to_check)
            )
            if kw_matches > 0:
                match_score += min(0.6 + (kw_matches - 1) * 0.15, 0.95)

            # Check extension matches
            if ext in rules["extensions"]:
                match_score += 0.35

            if match_score > best_score:
                best_score = min(match_score, 1.0)
                best_match = (cat_name, rules)

        return best_match, best_score

    def classify(
        self,
        file_path: str,
        text_content: str | None = None,
        *,
        sla_budget_ms: float | None = 150.0,
        cache_key_path: str | None = None,
        require_content: bool = False,
    ) -> JevClassificationResult:
        """Classify a file using deterministic non-generative fast-path rules with two-tier caching.

        Executes locally within sub-150 ms SLA (<10 ms for cached hits).
        """
        start_time = time.perf_counter()
        deadline = (
            start_time + (float(sla_budget_ms) / 1000.0)
            if sla_budget_ms is not None
            else None
        )
        try:
            if not file_path:
                return JevClassificationResult()

            stat_key = (
                get_canonical_stat_key(file_path, cache_key_path)
                if cache_key_path
                else self._get_file_stat_key(file_path)
            )

            # Tier 1: In-memory LRU Cache Check
            if stat_key is not None:
                mem_res = self.memory_cache.get(stat_key)
                if mem_res is not None:
                    elapsed_ms = (time.perf_counter() - start_time) * 1000.0
                    if isinstance(mem_res.metadata, dict):
                        mem_res.metadata["latency_ms"] = elapsed_ms
                    return mem_res

                # Tier 2: Persistent SQLite DB Cache Check
                db_res = self._get_from_db(stat_key)
                if db_res is not None:
                    elapsed_ms = (time.perf_counter() - start_time) * 1000.0
                    if isinstance(db_res.metadata, dict):
                        db_res.metadata["latency_ms"] = elapsed_ms
                    self.memory_cache.set(stat_key, db_res)
                    return db_res

            effective_name_path = cache_key_path or file_path
            fn_lower = os.path.basename(effective_name_path).lower()
            ext = os.path.splitext(effective_name_path)[1].lower()

            short_circuited = False
            budget_exceeded = False

            if text_content is None:
                # Evaluate filename and extension rules first to short-circuit heavy parsers
                # for high-specificity domain categories (excluding generic Administrative
                # container words like "report", "deck", or "notice" whose real domain lives
                # inside the document body).
                fn_best_match, fn_best_score = self._score_text(fn_lower, ext)
                if (
                    not require_content
                    and fn_best_match is not None
                    and fn_best_match[0] != "Administrative"
                    and fn_best_score >= self.confidence_threshold
                    and ext not in _PLAIN_SNIPPET_EXTENSIONS
                ):
                    best_match, best_score = fn_best_match, fn_best_score
                    short_circuited = True
                elif deadline is not None and time.perf_counter() >= deadline:
                    best_match, best_score = fn_best_match, fn_best_score
                    budget_exceeded = True
                else:
                    snippet = extract_fast_snippet(
                        file_path,
                        text_content=None,
                        stat_key=stat_key,
                        deadline=deadline,
                    )
                    if deadline is not None and time.perf_counter() >= deadline:
                        budget_exceeded = True
                    if snippet:
                        best_match, best_score = self._score_text(
                            f"{fn_lower} {snippet}", ext
                        )
                    else:
                        best_match, best_score = fn_best_match, fn_best_score
            else:
                snippet = extract_fast_snippet(
                    file_path,
                    text_content=text_content,
                    stat_key=stat_key,
                )
                best_match, best_score = self._score_text(f"{fn_lower} {snippet}", ext)

            elapsed_ms = (time.perf_counter() - start_time) * 1000.0

            metadata: dict[str, Any] = {
                "latency_ms": elapsed_ms,
                "file_path": effective_name_path,
            }
            if short_circuited:
                metadata["short_circuited"] = "filename"
            if budget_exceeded:
                metadata["budget_exceeded"] = True

            if best_match and best_score >= self.confidence_threshold:
                cat_name, rules = best_match
                target_cat = rules.get("target_category", cat_name)
                metadata["raw_category"] = cat_name
                result = JevClassificationResult(
                    category=target_cat,
                    sensitivity_rating=rules["sensitivity_rating"],
                    sensitivity_score=rules["sensitivity_score"],
                    archival_priority=rules["archival_priority"],
                    archival_priority_score=rules["archival_priority_score"],
                    confidence=best_score,
                    is_classified=True,
                    metadata=metadata,
                )
            else:
                result = JevClassificationResult(
                    category="Unclassified",
                    sensitivity_rating="LOW",
                    sensitivity_score=0.0,
                    archival_priority=5,
                    archival_priority_score=0.0,
                    confidence=best_score,
                    is_classified=False,
                    metadata=metadata,
                )

            # Store in Tier 1 (Memory) and Tier 2 (SQLite DB) unless SLA budget aborted extraction
            if stat_key is not None and not budget_exceeded:
                self.memory_cache.set(stat_key, result)
                self._save_to_db(stat_key, result)

            return result

        except Exception as e:
            try:
                path_str = str(file_path)
            except Exception:
                logger.debug("file_path could not be converted to str", exc_info=True)
                path_str = "<unprintable file_path>"
            logger.warning(
                f"Jev classification exception for {path_str}: {e}. Returning unclassified fallback.",
                exc_info=True,
            )
            return JevClassificationResult(
                category="Unclassified",
                confidence=0.0,
                is_classified=False,
                metadata={"error": str(e)},
            )
