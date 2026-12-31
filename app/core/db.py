"""Local database management for autosorter."""

import contextlib
import json
import logging
import os
import posixpath
import re
import weakref
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Sequence
from pathlib import Path
from typing import Any

from app.core.db_conn import (
    DB_ERRORS,
    get_db_connection,
)
from app.core.db_conn import (
    filepath_where_clause as _filepath_where_clause,
)
from app.core.db_worker import DBWorker
from app.core.exceptions import CacheError, CryptoError, SortifyBaseError
from app.core.migrations import (
    Migration,
    _is_migrated_in_scope,
    _mark_migrated_in_scope,
    add_missing_columns,
    migrate,
    table_columns,
)

AUDIO_EXTENSIONS = (
    ".mp3",
    ".wav",
    ".m4a",
    ".aac",
    ".flac",
    ".ogg",
    ".wma",
    ".aiff",
    ".alac",
    ".opus",
    ".mp2",
    ".amr",
    ".3gp",
)

ELIGIBLE_DOCUMENT_EXTENSIONS = (
    ".txt",
    ".docx",
    ".csv",
    ".xlsx",
    ".xls",
    ".pdf",
)


_SQLITE_IN_CHUNK_SIZE = 450
_TFIDF_DOC_TERMS_INSERT_CHUNK_SIZE = 120
_TFIDF_VOCAB_UPSERT_CHUNK_SIZE = 150
_TFIDF_VOCAB_DECREMENT_CHUNK_SIZE = 150

_TFIDF_TOKEN_PATTERN = re.compile(r"(?u)\b\w\w+\b")
_ENGLISH_STOP_WORDS: frozenset[str] = frozenset(
    {
        "a",
        "about",
        "above",
        "across",
        "after",
        "afterwards",
        "again",
        "against",
        "all",
        "almost",
        "alone",
        "along",
        "already",
        "also",
        "although",
        "always",
        "am",
        "among",
        "amongst",
        "amoungst",
        "amount",
        "an",
        "and",
        "another",
        "any",
        "anyhow",
        "anyone",
        "anything",
        "anyway",
        "anywhere",
        "are",
        "around",
        "as",
        "at",
        "back",
        "be",
        "became",
        "because",
        "become",
        "becomes",
        "becoming",
        "been",
        "before",
        "beforehand",
        "behind",
        "being",
        "below",
        "beside",
        "besides",
        "between",
        "beyond",
        "bill",
        "both",
        "bottom",
        "but",
        "by",
        "call",
        "can",
        "cannot",
        "cant",
        "co",
        "con",
        "could",
        "couldnt",
        "cry",
        "de",
        "describe",
        "detail",
        "do",
        "done",
        "down",
        "due",
        "during",
        "each",
        "eg",
        "eight",
        "either",
        "eleven",
        "else",
        "elsewhere",
        "empty",
        "enough",
        "etc",
        "even",
        "ever",
        "every",
        "everyone",
        "everything",
        "everywhere",
        "except",
        "few",
        "fifteen",
        "fifty",
        "fill",
        "find",
        "fire",
        "first",
        "five",
        "for",
        "former",
        "formerly",
        "forty",
        "found",
        "four",
        "from",
        "front",
        "full",
        "further",
        "get",
        "give",
        "go",
        "had",
        "has",
        "hasnt",
        "have",
        "he",
        "hence",
        "her",
        "here",
        "hereafter",
        "hereby",
        "herein",
        "hereupon",
        "hers",
        "herself",
        "him",
        "himself",
        "his",
        "how",
        "however",
        "hundred",
        "i",
        "ie",
        "if",
        "in",
        "inc",
        "indeed",
        "interest",
        "into",
        "is",
        "it",
        "its",
        "itself",
        "keep",
        "last",
        "latter",
        "latterly",
        "least",
        "less",
        "ltd",
        "made",
        "many",
        "may",
        "me",
        "meanwhile",
        "might",
        "mill",
        "mine",
        "more",
        "moreover",
        "most",
        "mostly",
        "move",
        "much",
        "must",
        "my",
        "myself",
        "name",
        "namely",
        "neither",
        "never",
        "nevertheless",
        "next",
        "nine",
        "no",
        "nobody",
        "none",
        "noone",
        "nor",
        "not",
        "nothing",
        "now",
        "nowhere",
        "of",
        "off",
        "often",
        "on",
        "once",
        "one",
        "only",
        "onto",
        "or",
        "other",
        "others",
        "otherwise",
        "our",
        "ours",
        "ourselves",
        "out",
        "over",
        "own",
        "part",
        "per",
        "perhaps",
        "please",
        "put",
        "rather",
        "re",
        "same",
        "see",
        "seem",
        "seemed",
        "seeming",
        "seems",
        "serious",
        "several",
        "she",
        "should",
        "show",
        "side",
        "since",
        "sincere",
        "six",
        "sixty",
        "so",
        "some",
        "somehow",
        "someone",
        "something",
        "sometime",
        "sometimes",
        "somewhere",
        "still",
        "such",
        "system",
        "take",
        "ten",
        "than",
        "that",
        "the",
        "their",
        "them",
        "themselves",
        "then",
        "thence",
        "there",
        "thereafter",
        "thereby",
        "therefore",
        "therein",
        "thereupon",
        "these",
        "they",
        "thick",
        "thin",
        "third",
        "this",
        "those",
        "though",
        "three",
        "through",
        "throughout",
        "thru",
        "thus",
        "to",
        "together",
        "too",
        "top",
        "toward",
        "towards",
        "twelve",
        "twenty",
        "two",
        "un",
        "under",
        "until",
        "up",
        "upon",
        "us",
        "very",
        "via",
        "was",
        "we",
        "well",
        "were",
        "what",
        "whatever",
        "when",
        "whence",
        "whenever",
        "where",
        "whereafter",
        "whereas",
        "whereby",
        "wherein",
        "whereupon",
        "wherever",
        "whether",
        "which",
        "while",
        "whither",
        "who",
        "whoever",
        "whole",
        "whom",
        "whose",
        "why",
        "will",
        "with",
        "within",
        "without",
        "would",
        "yet",
        "you",
        "your",
        "yours",
        "yourself",
        "yourselves",
    }
)


def _iter_chunks(items: Sequence[Any], chunk_size: int):
    for idx in range(0, len(items), chunk_size):
        yield items[idx : idx + chunk_size]


def _normalize_verified_target_folder(folder: str | None) -> str | None:
    """Normalize empty, dot, or root-only folder targets to None."""
    if folder is None:
        return None
    norm = str(folder).strip().replace("\\", "/")
    if not norm or norm in (".", "./"):
        return None
    stripped = norm.strip("/")
    if not stripped or stripped == ".":
        return None
    return norm


def _main_db_baseline(conn) -> None:
    """Bring a new or pre-migration main database to the schema of version 7.

    Versions 1 to 6 were set by the old ad hoc upgrade code, so this works on
    any of them: it creates missing tables and indexes and adds missing columns.
    """
    conn.execute("""
        CREATE TABLE IF NOT EXISTS documents (
            base_dir TEXT,
            filepath TEXT,
            file_hash TEXT,
            extracted_text TEXT,
            user_verified_target_path TEXT,
            rating TEXT,
            PRIMARY KEY (base_dir, filepath)
        )
    """)
    add_missing_columns(
        conn, "documents", {"user_verified_target_path": "TEXT", "rating": "TEXT"}
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_documents_file_hash ON documents (base_dir, file_hash)"
    )

    conn.execute("""
        CREATE TABLE IF NOT EXISTS tfidf_vocab (
            base_dir TEXT,
            term TEXT,
            df INTEGER,
            PRIMARY KEY (base_dir, term)
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS tfidf_doc_terms (
            base_dir TEXT,
            filepath TEXT,
            term TEXT,
            tf INTEGER,
            PRIMARY KEY (base_dir, filepath, term)
        )
    """)
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_tfidf_doc_terms_path ON tfidf_doc_terms (base_dir, filepath)"
    )
    conn.execute("""
        CREATE TABLE IF NOT EXISTS tfidf_matrix_cache (
            base_dir TEXT,
            filepath TEXT,
            term TEXT,
            weight REAL,
            PRIMARY KEY (base_dir, filepath, term)
        )
    """)
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_tfidf_matrix_cache_base ON tfidf_matrix_cache (base_dir)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_tfidf_matrix_cache_file ON tfidf_matrix_cache (base_dir, filepath)"
    )

    conn.execute("""
        CREATE TABLE IF NOT EXISTS model_metadata (
            key TEXT PRIMARY KEY,
            value TEXT
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS document_vectors (
            base_dir TEXT,
            filepath TEXT,
            vector TEXT,
            model_signature TEXT,
            PRIMARY KEY (base_dir, filepath),
            FOREIGN KEY (base_dir, filepath) REFERENCES documents(base_dir, filepath) ON DELETE CASCADE
        )
    """)
    add_missing_columns(conn, "document_vectors", {"model_signature": "TEXT"})

    conn.execute("""
        CREATE TABLE IF NOT EXISTS transaction_ledger (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            session_id TEXT NOT NULL,
            step_number INTEGER NOT NULL,
            base_dir TEXT NOT NULL,
            source_path TEXT NOT NULL,
            destination_path TEXT NOT NULL,
            file_hash TEXT,
            item_type TEXT DEFAULT 'file',
            metadata TEXT,
            timestamp REAL
        )
    """)
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_transaction_ledger_session ON transaction_ledger (session_id, step_number)"
    )

    conn.execute("""
        CREATE TABLE IF NOT EXISTS quarantine_records (
            job_id TEXT PRIMARY KEY,
            base_dir TEXT NOT NULL,
            original_filepath TEXT NOT NULL,
            staged_filepath TEXT NOT NULL,
            file_hash TEXT,
            status TEXT NOT NULL,
            policy_action TEXT,
            audit_log TEXT,
            created_at REAL,
            updated_at REAL,
            error_message TEXT
        )
    """)
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_quarantine_records_base_dir ON quarantine_records (base_dir, status)"
    )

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


_ACTIVE_QUARANTINE_STATUSES = (
    "STAGED",
    "QUARANTINED",
    "MANUAL_REVIEW_REQUIRED",
)
_SENSITIVE_EXEMPLAR_RATINGS = ("HIGH", "CRITICAL", "RESTRICTED")


def _is_exemplar_path_excluded(
    filepath: str, norm_base: str, excluded: set[str]
) -> bool:
    """Return True if ``filepath`` matches any path in the materialized excluded set.

    Normalizes backslashes to forward slashes and checks both the normalized
    filepath and its joined ``norm_base`` absolute form so relative and absolute
    POSIX/Windows paths match identically to the legacy SQL predicate.
    """
    norm_fp = filepath.replace("\\", "/")
    if norm_fp in excluded:
        return True
    norm_abs = f"{norm_base}/{norm_fp.lstrip('/')}"
    return norm_abs in excluded


def migrate_add_user_verified_target_name(conn) -> None:
    """Add ``user_verified_target_name`` column to ``documents`` for durable F2 file renames."""
    if table_columns(conn, "documents"):
        add_missing_columns(conn, "documents", {"user_verified_target_name": "TEXT"})


def _migrate_purge_legacy_index_and_plaintext_vectors(conn) -> None:
    """One-time purge of non-eligible TF-IDF terms, stale vocab rows, and plaintext vectors."""
    if table_columns(conn, "tfidf_doc_terms"):
        has_tfidf_vocab = bool(table_columns(conn, "tfidf_vocab"))
        invalidated_base_dirs: set[str] = set()
        indexed_docs = conn.execute(
            "SELECT DISTINCT base_dir, filepath FROM tfidf_doc_terms"
        ).fetchall()
        for b_dir, f_path in indexed_docs:
            if Database._is_tfidf_eligible_extension(f_path):
                continue
            if f_path is None:
                existing_terms = [
                    row[0]
                    for row in conn.execute(
                        "SELECT DISTINCT term FROM tfidf_doc_terms "
                        "WHERE base_dir = ? AND filepath IS NULL",
                        (b_dir,),
                    ).fetchall()
                ]
                if existing_terms:
                    conn.execute(
                        "DELETE FROM tfidf_doc_terms "
                        "WHERE base_dir = ? AND filepath IS NULL",
                        (b_dir,),
                    )
            else:
                orig_filepath = f_path
                norm_filepath = f_path.replace("\\", "/")
                existing_terms = [
                    row[0]
                    for row in conn.execute(
                        "SELECT DISTINCT term FROM tfidf_doc_terms "
                        "WHERE base_dir = ? AND (filepath = ? OR filepath = ?)",
                        (b_dir, norm_filepath, orig_filepath),
                    ).fetchall()
                ]
                if existing_terms:
                    conn.execute(
                        "DELETE FROM tfidf_doc_terms "
                        "WHERE base_dir = ? AND (filepath = ? OR filepath = ?)",
                        (b_dir, norm_filepath, orig_filepath),
                    )
            if existing_terms:
                if has_tfidf_vocab:
                    conn.executemany(
                        "UPDATE tfidf_vocab SET df = df - 1 "
                        "WHERE base_dir = ? AND term = ?",
                        [(b_dir, term) for term in existing_terms],
                    )
                if b_dir:
                    invalidated_base_dirs.add(b_dir)

        if has_tfidf_vocab:
            conn.execute("DELETE FROM tfidf_vocab WHERE df <= 0")
        if invalidated_base_dirs and table_columns(conn, "tfidf_matrix_cache"):
            conn.executemany(
                "DELETE FROM tfidf_matrix_cache WHERE base_dir = ?",
                [(b_dir,) for b_dir in invalidated_base_dirs],
            )
    elif table_columns(conn, "tfidf_vocab"):
        conn.execute("DELETE FROM tfidf_vocab WHERE df <= 0")

    if table_columns(conn, "document_vectors"):
        candidate_rows = conn.execute(
            """
            SELECT base_dir, filepath, vector
            FROM document_vectors
            WHERE vector IS NOT NULL
              AND typeof(vector) IN ('text', 'blob')
              AND substr(
                  trim(CAST(vector AS TEXT), ' ' || char(9) || char(10) || char(13)),
                  1,
                  1
              ) = '['
              AND substr(
                  trim(CAST(vector AS TEXT), ' ' || char(9) || char(10) || char(13)),
                  -1,
                  1
              ) = ']'
            """
        ).fetchall()
        unencrypted_keys: list[tuple[Any, Any]] = []
        for b_dir, f_path, vector in candidate_rows:
            text: str | None = None
            if isinstance(vector, str):
                text = vector.strip()
            elif isinstance(vector, bytes):
                try:
                    text = vector.decode("utf-8").strip()
                except UnicodeDecodeError:
                    text = None
            if text and text.startswith("[") and text.endswith("]"):
                try:
                    json.loads(text)
                except ValueError:
                    continue
                unencrypted_keys.append((b_dir, f_path))
        if unencrypted_keys:
            conn.executemany(
                "DELETE FROM document_vectors WHERE base_dir = ? AND filepath = ?",
                unencrypted_keys,
            )


def _migrate_purge_sensitive_document_vectors(conn) -> None:
    """Idempotently delete pre-existing ``document_vectors`` rows for quarantined or sensitive files."""
    if not table_columns(conn, "document_vectors"):
        return
    has_qr = bool(table_columns(conn, "quarantine_records"))
    has_jev = bool(table_columns(conn, "jev_classification_cache"))
    if not has_qr and not has_jev:
        return

    base_dirs = [
        row[0]
        for row in conn.execute(
            "SELECT DISTINCT base_dir FROM document_vectors"
        ).fetchall()
        if row[0]
    ]
    if not base_dirs:
        return

    statuses_sql = ", ".join(f"'{s}'" for s in _ACTIVE_QUARANTINE_STATUSES)
    ratings_sql = ", ".join(f"'{r}'" for r in _SENSITIVE_EXEMPLAR_RATINGS)
    jev_paths: list[str] = (
        [
            row[0]
            for row in conn.execute(
                f"""
                SELECT file_path
                FROM jev_classification_cache
                WHERE UPPER(sensitivity_rating) IN ({ratings_sql})
                """
            ).fetchall()
            if row[0]
        ]
        if has_jev
        else []
    )

    for b_dir in base_dirs:
        norm_base = str(b_dir).replace("\\", "/").rstrip("/")
        if has_qr and has_jev:
            excluded = Database._get_excluded_exemplar_filepaths_conn(conn, str(b_dir))
        else:
            excluded = set()
            prefix = f"{norm_base}/" if norm_base else ""
            raw_paths: list[str] = list(jev_paths)
            if has_qr:
                qr_rows = conn.execute(
                    f"""
                    SELECT original_filepath
                    FROM quarantine_records
                    WHERE status IN ({statuses_sql})
                      AND (
                          base_dir = ?
                          OR RTRIM(REPLACE(base_dir, '\\', '/'), '/') = ?
                          OR REPLACE(original_filepath, '\\', '/') LIKE ?
                      )
                    """,
                    (b_dir, norm_base, f"{norm_base}/%"),
                ).fetchall()
                raw_paths.extend(row[0] for row in qr_rows if row[0])
            for raw_path in raw_paths:
                norm_path = str(raw_path).replace("\\", "/")
                excluded.add(norm_path)
                if prefix and norm_path.startswith(prefix):
                    excluded.add(norm_path[len(prefix) :])
                elif prefix and not norm_path.startswith("/"):
                    excluded.add(f"{prefix}{norm_path}")

        if not excluded:
            continue

        vec_rows = conn.execute(
            "SELECT filepath FROM document_vectors WHERE base_dir = ?",
            (b_dir,),
        ).fetchall()
        tainted_keys = [
            (b_dir, fp)
            for (fp,) in vec_rows
            if fp is not None
            and _is_exemplar_path_excluded(str(fp), norm_base, excluded)
        ]
        if tainted_keys:
            conn.executemany(
                "DELETE FROM document_vectors WHERE base_dir = ? AND filepath = ?",
                tainted_keys,
            )


def _normalize_verified_target_name(target_name: Any) -> str | None:
    """Normalize a user-verified target filename; return None when empty or path-like."""
    if not isinstance(target_name, str):
        return None
    cleaned = target_name.strip()
    if not cleaned or "\x00" in cleaned or "/" in cleaned or "\\" in cleaned:
        return None
    if cleaned in (".", ".."):
        return None
    return cleaned


def _normalize_quarantine_base_dir(base_dir: str | None) -> str:
    """Normalize a quarantine ``base_dir`` for cross-platform indexed lookups."""
    if not base_dir:
        return ""
    raw = str(base_dir).strip()
    if not raw:
        return ""
    is_win_drive = len(raw) >= 2 and raw[1] == ":" and raw[0].isalpha()
    is_win_unc = raw.startswith(("\\\\", "//"))
    if is_win_drive or is_win_unc:
        norm = raw.replace("\\", "/")
        prefix = "//" if is_win_unc else ""
        rest = norm[2:] if is_win_unc else norm
        parts: list[str] = []
        for part in rest.split("/"):
            if not part or part == ".":
                continue
            if part == ".." and parts and not (is_win_drive and len(parts) == 1):
                parts.pop()
            else:
                parts.append(part)
        norm = (prefix + "/".join(parts)).rstrip("/")
        if is_win_drive and len(norm) == 2 and norm[1] == ":":
            norm += "/"
        return norm.lower()

    slash_raw = raw.replace("\\", "/")
    if slash_raw.startswith("/"):
        norm = posixpath.normpath(slash_raw)
        if norm != "/":
            norm = norm.rstrip("/")
        return norm.lower()

    try:
        resolved = os.path.abspath(slash_raw)
    except (OSError, ValueError):
        resolved = os.path.normpath(slash_raw)
    norm = os.path.normpath(resolved).replace("\\", "/")
    if norm != "/":
        norm = norm.rstrip("/")
    return norm.lower()


def _extract_approved_file_hash(audit_log: Any) -> str | None:
    """Extract the most recent ``approved_file_hash`` from a quarantine audit log."""
    entries: Any = audit_log
    if isinstance(audit_log, str):
        if not audit_log:
            return None
        try:
            entries = json.loads(audit_log)
        except (ValueError, TypeError):
            return None
    if not isinstance(entries, list):
        return None
    for entry in reversed(entries):
        if isinstance(entry, dict):
            raw_hash = entry.get("approved_file_hash")
            if isinstance(raw_hash, str) and raw_hash.strip():
                return raw_hash.strip()
    return None


def _resolve_approved_file_hash(
    status: str | None,
    policy_action: str | None,
    file_hash: str | None,
    audit_log: Any,
    existing_approved_hash: str | None = None,
) -> str | None:
    """Resolve the indexed ``approved_file_hash`` value for a quarantine record."""
    extracted = _extract_approved_file_hash(audit_log)
    if extracted:
        return extracted
    if existing_approved_hash:
        return existing_approved_hash
    if (
        (status or "").upper() == "RELEASED"
        and (policy_action or "").lower() == "release"
        and file_hash
    ):
        return file_hash
    return None


def _backfill_quarantine_query_columns(conn) -> None:
    """Backfill ``base_dir_norm`` and ``approved_file_hash`` for unbackfilled rows."""
    cols = table_columns(conn, "quarantine_records")
    if not cols or "base_dir_norm" not in cols or "approved_file_hash" not in cols:
        return
    rows = conn.execute(
        """
        SELECT job_id, base_dir, file_hash, status, policy_action, audit_log,
               base_dir_norm, approved_file_hash
        FROM quarantine_records
        WHERE base_dir_norm IS NULL OR approved_file_hash IS NULL
        """
    ).fetchall()
    if not rows:
        return
    updates: list[tuple[str, str | None, str]] = []
    for (
        job_id,
        base_dir,
        file_hash,
        status,
        policy_action,
        audit_log,
        existing_base_norm,
        existing_approved_hash,
    ) in rows:
        norm_base = (
            existing_base_norm
            if existing_base_norm is not None
            else _normalize_quarantine_base_dir(base_dir)
        )
        approved_hash = (
            existing_approved_hash
            if existing_approved_hash is not None
            else _resolve_approved_file_hash(
                status, policy_action, file_hash, audit_log
            )
        )
        if existing_base_norm is None or approved_hash != existing_approved_hash:
            updates.append((norm_base, approved_hash, job_id))
    if updates:
        conn.executemany(
            """
            UPDATE quarantine_records
            SET base_dir_norm = ?, approved_file_hash = ?
            WHERE job_id = ?
            """,
            updates,
        )


def _migrate_quarantine_query_indexes(conn) -> None:
    """Add normalized quarantine lookup columns, backfill rows, and create targeted indexes."""
    if not table_columns(conn, "quarantine_records"):
        return
    add_missing_columns(
        conn,
        "quarantine_records",
        {
            "base_dir_norm": "TEXT",
            "approved_file_hash": "TEXT",
        },
    )
    _backfill_quarantine_query_columns(conn)
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_quarantine_records_base_dir_status "
        "ON quarantine_records (base_dir_norm, status COLLATE NOCASE, created_at)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_quarantine_records_base_dir_created "
        "ON quarantine_records (base_dir_norm, created_at)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_quarantine_records_released_file_hash "
        "ON quarantine_records (file_hash) "
        "WHERE UPPER(status) = 'RELEASED' AND LOWER(policy_action) = 'release'"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_quarantine_records_released_approved_hash "
        "ON quarantine_records (approved_file_hash) "
        "WHERE UPPER(status) = 'RELEASED' AND LOWER(policy_action) = 'release'"
    )


def _migrate_create_review_queue_table(conn) -> None:
    """Create the local review_queue table for holding ambiguous routing items."""
    conn.execute("""
        CREATE TABLE IF NOT EXISTS review_queue (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            base_dir TEXT NOT NULL,
            base_dir_norm TEXT NOT NULL,
            source_path TEXT NOT NULL,
            file_hash TEXT NOT NULL,
            suggested_folder TEXT,
            ambiguity_reason TEXT NOT NULL,
            confidence REAL,
            status TEXT NOT NULL DEFAULT 'pending',
            resolved_folder TEXT,
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL
        )
    """)
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_review_queue_base_status "
        "ON review_queue (base_dir_norm, status, created_at)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_review_queue_dedup "
        "ON review_queue (base_dir_norm, source_path, file_hash, status)"
    )


def _migrate_documents_verified_target_index(conn) -> None:
    """Create composite index on documents (base_dir, user_verified_target_path) for verified-only queries."""
    if table_columns(conn, "documents"):
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_documents_verified_target "
            "ON documents (base_dir, user_verified_target_path)"
        )


def _migrate_review_queue_provenance_columns(conn) -> None:
    """Add nullable AI routing provenance columns to review_queue."""
    if not table_columns(conn, "review_queue"):
        return
    add_missing_columns(
        conn,
        "review_queue",
        {
            "clustering_backend": "TEXT",
            "fallback_reason": "TEXT",
            "routed_by": "TEXT",
            "routing_match": "TEXT",
        },
    )


# Ordered schema migrations for the main database. Never edit one after release;
# add a new entry instead. Numbering starts at 7 because the old upgrade code
# already used user_version 1 to 6.
MAIN_DB_MIGRATIONS = (
    Migration(7, "baseline", _main_db_baseline),
    Migration(8, "user_verified_target_name", migrate_add_user_verified_target_name),
    Migration(
        9,
        "purge_legacy_index_and_plaintext_vectors",
        _migrate_purge_legacy_index_and_plaintext_vectors,
    ),
    Migration(
        10,
        "quarantine_query_indexes",
        _migrate_quarantine_query_indexes,
    ),
    Migration(
        11,
        "review_queue_table",
        _migrate_create_review_queue_table,
    ),
    Migration(
        12,
        "documents_verified_target_index",
        _migrate_documents_verified_target_index,
    ),
    Migration(
        13,
        "review_queue_provenance_columns",
        _migrate_review_queue_provenance_columns,
    ),
    Migration(
        14,
        "purge_sensitive_document_vectors",
        _migrate_purge_sensitive_document_vectors,
    ),
)


class Database:
    """SQLite database abstraction for persistent storage of document state."""

    CURRENT_VERSION = MAIN_DB_MIGRATIONS[-1].version
    _active_instances = weakref.WeakSet()

    def __init__(
        self,
        db_path: Path,
        worker: DBWorker,
        migrations: tuple[Migration, ...] = MAIN_DB_MIGRATIONS,
    ):
        self.db_path = str(db_path)
        self.worker = worker
        self.migrations = migrations
        Database._active_instances.add(self)
        from app.core.path_utils import resolve_db_crypto

        self.crypto = resolve_db_crypto(db_path)
        import threading

        self._cache_lock = threading.Lock()
        self._cached_base_dir = None
        self._cached_documents: Any = None
        self.corrupted_vectors = set()
        self._corrupted_vectors_lock = threading.Lock()
        self._ephemeral_bypassed: dict[str, dict[str, str]] = {}
        self._ephemeral_lock = threading.Lock()
        from app.core.cache import SparseMatrixLRUCache

        self.matrix_lru_cache = SparseMatrixLRUCache(max_documents=500)
        self.init_db()

    def init_db(self):
        """Initialize the core database and create tables if they do not exist."""
        if _is_migrated_in_scope(self.db_path, self.migrations):
            return
        conn = get_db_connection(self.db_path)
        with conn:
            migrate(conn, self.migrations, label=f"Database {self.db_path}")
        _mark_migrated_in_scope(self.db_path, self.migrations)

    def invalidate_cache(self, base_dir: str | None = None):
        """Invalidate the in-memory decrypted documents cache and matrix LRU cache."""
        with self._cache_lock:
            self._cached_base_dir = None
            if self._cached_documents is not None and hasattr(
                self._cached_documents, "clear"
            ):
                self._cached_documents.clear()
            self._cached_documents = None
        if hasattr(self, "matrix_lru_cache") and self.matrix_lru_cache:
            try:
                self.matrix_lru_cache.invalidate(base_dir)
            except (CacheError, RuntimeError, KeyError, AttributeError) as exc:
                logging.debug(
                    "Failed to invalidate matrix LRU cache for %s: %s", base_dir, exc
                )

    @staticmethod
    def _norm_ephemeral_root(root_dir: str | None) -> str:
        """Normalize a workspace root path for ephemeral bypass lookup."""
        return (
            os.path.normcase(os.path.normpath(str(root_dir))).replace("\\", "/")
            if root_dir
            else ""
        )

    def _record_ephemeral_bypass(
        self,
        by_root: dict[str, dict[str, str]],
        *,
        touched_roots: set[str] | None = None,
    ) -> None:
        """Record ephemerally bypassed relative paths and hashes in memory without SQLite writes."""
        with self._ephemeral_lock:
            if touched_roots is not None:
                for root_dir in touched_roots:
                    nk = self._norm_ephemeral_root(root_dir)
                    if nk:
                        self._ephemeral_bypassed[nk] = {}
            for root_dir, mapping in (by_root or {}).items():
                nk = self._norm_ephemeral_root(root_dir)
                if not nk:
                    continue
                bucket = self._ephemeral_bypassed.setdefault(nk, {})
                for rel_p, f_hash in (mapping or {}).items():
                    norm_rel = str(rel_p).replace("\\", "/")
                    if norm_rel:
                        bucket[norm_rel] = str(f_hash or "")

    def _pop_ephemeral_bypass_hash(
        self, base_dir: str | None, filepath: str | None
    ) -> str:
        """Remove and return any ephemerally recorded file hash for ``(base_dir, filepath)``."""
        if not base_dir or not filepath:
            return ""
        norm_rel = str(filepath).replace("\\", "/")
        with self._ephemeral_lock:
            bucket = self._ephemeral_bypassed.get(self._norm_ephemeral_root(base_dir))
            if bucket is None:
                return ""
            return str(bucket.pop(norm_rel, "") or "")

    def _peek_ephemeral_bypass_hash(
        self, base_dir: str | None, filepath: str | None
    ) -> str:
        """Return any ephemerally recorded file hash for ``(base_dir, filepath)`` without removing it."""
        if not base_dir or not filepath:
            return ""
        norm_rel = str(filepath).replace("\\", "/")
        with self._ephemeral_lock:
            bucket = self._ephemeral_bypassed.get(self._norm_ephemeral_root(base_dir))
            if bucket is None:
                return ""
            return str(bucket.get(norm_rel, "") or "")

    def _get_ephemeral_bypass(
        self,
        base_dir: str | None,
        *,
        source_dirs: list[str] | None = None,
    ) -> dict[str, str]:
        """Return ephemerally bypassed identifiers mapped to file hashes for active roots."""
        roots = list(source_dirs) if source_dirs else ([base_dir] if base_dir else [])
        multi = len(roots) > 1
        result: dict[str, str] = {}
        with self._ephemeral_lock:
            for root_dir in roots:
                if not root_dir:
                    continue
                bucket = self._ephemeral_bypassed.get(
                    self._norm_ephemeral_root(root_dir)
                )
                if not bucket:
                    continue
                norm_root = os.path.normpath(str(root_dir))
                for rel_p, f_hash in bucket.items():
                    key = f"{norm_root}::{rel_p}" if multi else rel_p
                    result[key] = f_hash
        return result

    def _populate_cache_if_needed(self, base_dir):
        """Ensure the decrypted documents cache is populated for the base directory."""
        if self._cached_base_dir == base_dir and self._cached_documents is not None:
            return

        with self._cache_lock:
            if self._cached_base_dir == base_dir and self._cached_documents is not None:
                return

            self._cached_base_dir = None
            self._cached_documents = None

            conn = get_db_connection(self.db_path)
            with conn:
                cursor = conn.execute(
                    "SELECT filepath, extracted_text, file_hash, user_verified_target_path FROM documents WHERE base_dir = ?",
                    (base_dir,),
                )
                rows = cursor.fetchall()

            from app.core.shared_registry import SharedWorkerPool

            def _decrypt_row(row):
                decrypted_text = (
                    self.crypto.decrypt_text(row[1]) if row[1] is not None else None
                )
                return (row[0].replace("\\", "/"), decrypted_text, row[2], row[3])

            results = []
            if rows:
                pool = SharedWorkerPool.get_instance()
                results = list(pool.map(_decrypt_row, rows))

            from app.core.cache import BoundedMemoryCache

            doc_cache = BoundedMemoryCache(max_size=10000)
            for row in results:
                doc_cache[row[0]] = row

            self._cached_base_dir = base_dir
            self._cached_documents = doc_cache

    def get_document(self, base_dir, filepath, exclude_sensitive: bool = False):
        """Retrieve a document by its base directory and filepath."""
        if "::" in filepath:
            s_root, rel_p = filepath.split("::", 1)
            base_dir = s_root
            filepath = rel_p

        filepath = filepath.replace("\\", "/")
        if exclude_sensitive:
            excluded = self.get_excluded_exemplar_filepaths(base_dir)
            if excluded:
                norm_base = base_dir.replace("\\", "/").rstrip("/")
                if _is_exemplar_path_excluded(filepath, norm_base, excluded):
                    return None

        with self._cache_lock:
            if self._cached_base_dir == base_dir and self._cached_documents is not None:
                if hasattr(self._cached_documents, "get") and not isinstance(
                    self._cached_documents, list
                ):
                    row = self._cached_documents.get(filepath)
                    if row is not None:
                        return {
                            "file_hash": row[2],
                            "extracted_text": row[1],
                        }
                else:
                    for row in self._cached_documents:
                        if row[0] == filepath:
                            return {
                                "file_hash": row[2],
                                "extracted_text": row[1],
                            }

        # Fallback to DB
        conn = get_db_connection(self.db_path)
        with conn:
            cursor = conn.execute(
                "SELECT file_hash, extracted_text, user_verified_target_path FROM documents WHERE base_dir = ? AND filepath = ?",
                (base_dir, filepath),
            )
            row = cursor.fetchone()
            if row:
                file_hash, raw_text, user_verified_target = row[0], row[1], row[2]
                decrypted_text = (
                    self.crypto.decrypt_text(raw_text) if raw_text is not None else None
                )
                with self._cache_lock:
                    if (
                        self._cached_base_dir == base_dir
                        and self._cached_documents is not None
                    ):
                        doc_tuple = (
                            filepath,
                            decrypted_text,
                            file_hash,
                            user_verified_target,
                        )
                        if hasattr(
                            self._cached_documents, "__setitem__"
                        ) and not isinstance(self._cached_documents, list):
                            self._cached_documents[filepath] = doc_tuple
                        elif isinstance(self._cached_documents, list):
                            for i, r in enumerate(self._cached_documents):
                                if r[0] == filepath:
                                    self._cached_documents[i] = doc_tuple
                                    break
                            else:
                                self._cached_documents.append(doc_tuple)
                return {
                    "file_hash": file_hash,
                    "extracted_text": decrypted_text,
                }
            return None

    def get_document_hashes(
        self, base_dir: str, filepaths: list[str]
    ) -> dict[str, str]:
        """Retrieve a mapping of filepath to file_hash for given filepaths in a base directory.

        Queries only filepath and file_hash columns with an SQL IN filter chunked
        to 500 items to bypass AES text decryption. Missing document records map
        to an empty string.
        """
        if not base_dir or not filepaths:
            return {}

        reverse_norm: dict[str, list[str]] = {}
        for fp in filepaths:
            norm_fp = fp.replace("\\", "/")
            reverse_norm.setdefault(norm_fp, []).append(fp)

        result = dict.fromkeys(filepaths, "")

        with self._cache_lock:
            if self._cached_base_dir == base_dir and self._cached_documents is not None:
                if hasattr(self._cached_documents, "get") and not isinstance(
                    self._cached_documents, list
                ):
                    for norm_fp, orig_fps in reverse_norm.items():
                        row = self._cached_documents.get(norm_fp)
                        if row is not None and row[2]:
                            for orig_fp in orig_fps:
                                result[orig_fp] = row[2]
                else:
                    for row in self._cached_documents:
                        if row[2] and row[0] in reverse_norm:
                            for orig_fp in reverse_norm[row[0]]:
                                result[orig_fp] = row[2]

        unique_missing = [
            norm_fp
            for norm_fp, orig_fps in reverse_norm.items()
            if any(not result[orig_fp] for orig_fp in orig_fps)
        ]
        if unique_missing:
            conn = get_db_connection(self.db_path)
            with conn:
                batch_size = 500
                for i in range(0, len(unique_missing), batch_size):
                    batch = unique_missing[i : i + batch_size]
                    placeholders = ",".join("?" for _ in batch)
                    cursor = conn.execute(
                        f"SELECT filepath, file_hash FROM documents WHERE base_dir = ? AND filepath IN ({placeholders})",
                        [base_dir, *batch],
                    )
                    for db_fp, db_hash in cursor.fetchall():
                        for orig_fp in reverse_norm.get(db_fp, ()):
                            result[orig_fp] = db_hash or ""

        for norm_fp, orig_fps in reverse_norm.items():
            if norm_fp not in result:
                result[norm_fp] = result[orig_fps[0]]

        return result

    def get_documents_map(
        self, base_dir: str, filepaths: list[str]
    ) -> dict[str, dict[str, Any]]:
        """Retrieve cached ``file_hash`` and decrypted ``extracted_text`` for ``filepaths`` in batches."""
        if not base_dir or not filepaths:
            return {}

        reverse_norm: dict[str, list[str]] = {}
        for fp in filepaths:
            norm_fp = fp.replace("\\", "/")
            reverse_norm.setdefault(norm_fp, []).append(fp)

        result: dict[str, dict[str, Any]] = {}

        with self._cache_lock:
            if self._cached_base_dir == base_dir and self._cached_documents is not None:
                if hasattr(self._cached_documents, "get") and not isinstance(
                    self._cached_documents, list
                ):
                    for norm_fp, orig_fps in reverse_norm.items():
                        row = self._cached_documents.get(norm_fp)
                        if row is not None:
                            entry = {
                                "file_hash": row[2] or "",
                                "extracted_text": row[1] or "",
                            }
                            result[norm_fp] = entry
                            for orig_fp in orig_fps:
                                result[orig_fp] = entry
                else:
                    for row in self._cached_documents:
                        if row[0] in reverse_norm:
                            entry = {
                                "file_hash": row[2] or "",
                                "extracted_text": row[1] or "",
                            }
                            result[row[0]] = entry
                            for orig_fp in reverse_norm[row[0]]:
                                result[orig_fp] = entry

        unique_missing = [norm_fp for norm_fp in reverse_norm if norm_fp not in result]
        if unique_missing:
            conn = get_db_connection(self.db_path)
            with conn:
                batch_size = 500
                for i in range(0, len(unique_missing), batch_size):
                    batch = unique_missing[i : i + batch_size]
                    placeholders = ",".join("?" for _ in batch)
                    cursor = conn.execute(
                        f"SELECT filepath, file_hash, extracted_text FROM documents WHERE base_dir = ? AND filepath IN ({placeholders})",
                        [base_dir, *batch],
                    )
                    for db_fp, db_hash, enc_text in cursor.fetchall():
                        decrypted_text = ""
                        if enc_text:
                            try:
                                decrypted_text = self.crypto.decrypt_text(enc_text)
                            except (
                                CryptoError,
                                ValueError,
                                TypeError,
                                UnicodeError,
                            ) as exc:
                                logging.debug(
                                    "Failed to decrypt cached text for %s: %s",
                                    db_fp,
                                    exc,
                                )
                                decrypted_text = ""
                        entry = {
                            "file_hash": db_hash or "",
                            "extracted_text": decrypted_text,
                        }
                        result[db_fp] = entry
                        for orig_fp in reverse_norm.get(db_fp, ()):
                            result[orig_fp] = entry

        return result

    def upsert_document(self, base_dir, filepath, file_hash, extracted_text):
        """Insert or update a document in the database."""
        if "::" in filepath:
            s_root, rel_p = filepath.split("::", 1)
            base_dir = s_root
            filepath = rel_p
        self.upsert_documents([(base_dir, filepath, file_hash, extracted_text)])

    _default_tfidf_analyzer: Callable[[str], list[str]] | None = None

    @classmethod
    def _build_tfidf_analyzer(
        cls, stop_words: frozenset[str]
    ) -> Callable[[str], list[str]]:
        if not stop_words:
            return lambda text: _TFIDF_TOKEN_PATTERN.findall(text.lower())

        def _analyze(text: str) -> list[str]:
            return [
                token
                for token in _TFIDF_TOKEN_PATTERN.findall(text.lower())
                if token not in stop_words
            ]

        return _analyze

    @classmethod
    def _get_tfidf_analyzer(cls, stop_words_list=None) -> Callable[[str], list[str]]:
        if stop_words_list is None or stop_words_list == "english":
            analyzer = cls._default_tfidf_analyzer
            if analyzer is None:
                analyzer = cls._build_tfidf_analyzer(_ENGLISH_STOP_WORDS)
                cls._default_tfidf_analyzer = analyzer
            return analyzer
        return cls._build_tfidf_analyzer(frozenset(stop_words_list))

    def _compute_term_frequencies(
        self, text: str | None, stop_words_list=None
    ) -> dict[str, int]:
        """Tokenize text and calculate term frequencies off-lock on concurrent threads."""
        if not text:
            return {}

        from app.core.text_utils import sanitize_text

        clean_text = sanitize_text(text)
        if not clean_text:
            return {}

        analyzer = self._get_tfidf_analyzer(stop_words_list)
        return dict(Counter(analyzer(clean_text)))

    compute_term_frequencies = _compute_term_frequencies

    def upsert_documents(self, documents):
        """Insert or update multiple documents in the database."""
        if not documents:
            return

        from app.core.text_utils import sanitize_text

        parsed_docs = []
        paths_by_base: dict[str, list[str]] = {}
        for doc in documents:
            base_dir, filepath, file_hash, extracted_text = doc[:4]
            if "::" in filepath:
                s_root, rel_p = filepath.split("::", 1)
                base_dir = s_root
                filepath = rel_p
            filepath = filepath.replace("\\", "/")
            parsed_docs.append((base_dir, filepath, file_hash, extracted_text))
            paths_by_base.setdefault(base_dir, []).append(filepath)

        with self._ephemeral_lock:
            for b_dir, f_path, _, _ in parsed_docs:
                bucket = self._ephemeral_bypassed.get(self._norm_ephemeral_root(b_dir))
                if bucket is not None:
                    bucket.pop(f_path, None)

        verified_keys: set[tuple[str, str]] = set()
        try:
            conn_read = get_db_connection(self.db_path)
            batch_size = 500
            for base_dir, fps in paths_by_base.items():
                unique_fps = list(dict.fromkeys(fps))
                for i in range(0, len(unique_fps), batch_size):
                    batch = unique_fps[i : i + batch_size]
                    placeholders = ",".join("?" for _ in batch)
                    cursor = conn_read.execute(
                        f"SELECT filepath FROM documents WHERE base_dir = ? AND user_verified_target_path IS NOT NULL AND user_verified_target_path != '' AND filepath IN ({placeholders})",
                        [base_dir, *batch],
                    )
                    for (db_fp,) in cursor.fetchall():
                        verified_keys.add((base_dir, db_fp))
        except DB_ERRORS:
            verified_keys = {(b_dir, f_path) for b_dir, f_path, _, _ in parsed_docs}

        precomputed_term_counts: dict[tuple[str, str], dict[str, int] | None] = {}
        docs_to_tokenize = [
            doc for doc in parsed_docs if (doc[0], doc[1]) in verified_keys
        ]

        def _process_doc(doc):
            b_dir, f_path, _, ext_text = doc
            if self._is_tfidf_eligible(f_path, ext_text):
                try:
                    counts = self.compute_term_frequencies(ext_text)
                    return (b_dir, f_path), counts
                except (ValueError, TypeError, RuntimeError) as exc:
                    logging.debug(
                        "Failed to precompute term frequencies for %s: %s", f_path, exc
                    )
                    return (b_dir, f_path), {}
            return (b_dir, f_path), None

        if len(docs_to_tokenize) > 1:
            import concurrent.futures

            with concurrent.futures.ThreadPoolExecutor() as executor:
                results = list(executor.map(_process_doc, docs_to_tokenize))
                for key, counts in results:
                    precomputed_term_counts[key] = counts
        elif len(docs_to_tokenize) == 1:
            key, counts = _process_doc(docs_to_tokenize[0])
            precomputed_term_counts[key] = counts

        rows_to_insert = []
        normalized_docs = []
        sanitized_by_key: dict[tuple[str, str], str | None] = {}
        for base_dir, filepath, file_hash, extracted_text in parsed_docs:
            sanitized_text = (
                sanitize_text(extracted_text) if extracted_text is not None else None
            )
            enc_text = (
                self.crypto.encrypt_text(sanitized_text)
                if sanitized_text is not None
                else None
            )
            rows_to_insert.append((base_dir, filepath, file_hash, enc_text))
            normalized_docs.append((base_dir, filepath))
            sanitized_by_key[(base_dir, filepath)] = sanitized_text

        final_hash_by_key: dict[tuple[str, str], Any] = {
            (base_dir, filepath): file_hash
            for base_dir, filepath, file_hash, _ in parsed_docs
        }

        def _write():
            conn = get_db_connection(self.db_path)
            changed_fps_by_base: dict[str, list[str]] = {}
            with conn:
                existing_hashes_by_key: dict[tuple[str, str], set[Any]] = {}
                batch_size = 500
                for base_dir, fps in paths_by_base.items():
                    candidate_fps: list[str] = []
                    seen_candidates: set[str] = set()
                    for fp in fps:
                        if fp not in seen_candidates:
                            seen_candidates.add(fp)
                            candidate_fps.append(fp)
                        if "/" in fp:
                            win_fp = fp.replace("/", "\\")
                            if win_fp not in seen_candidates:
                                seen_candidates.add(win_fp)
                                candidate_fps.append(win_fp)
                    for i in range(0, len(candidate_fps), batch_size):
                        batch = candidate_fps[i : i + batch_size]
                        placeholders = ",".join("?" for _ in batch)
                        cursor = conn.execute(
                            f"SELECT filepath, file_hash FROM documents WHERE base_dir = ? AND filepath IN ({placeholders})",
                            [base_dir, *batch],
                        )
                        for db_fp, db_hash in cursor.fetchall():
                            norm_db_fp = db_fp.replace("\\", "/")
                            existing_hashes_by_key.setdefault(
                                (base_dir, norm_db_fp), set()
                            ).add(db_hash)

                for (base_dir, norm_fp), new_hash in final_hash_by_key.items():
                    prev_hashes = existing_hashes_by_key.get((base_dir, norm_fp))
                    if prev_hashes is not None and any(
                        prev_hash != new_hash for prev_hash in prev_hashes
                    ):
                        changed_fps_by_base.setdefault(base_dir, []).append(norm_fp)

                conn.executemany(
                    """
                    INSERT INTO documents (base_dir, filepath, file_hash, extracted_text)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(base_dir, filepath) DO UPDATE SET
                        file_hash = excluded.file_hash,
                        extracted_text = excluded.extracted_text
                """,
                    rows_to_insert,
                )

                for base_dir, changed_fps in changed_fps_by_base.items():
                    for i in range(0, len(changed_fps), batch_size):
                        batch = changed_fps[i : i + batch_size]
                        placeholders = ",".join("?" for _ in batch)
                        conn.execute(
                            f"DELETE FROM document_vectors WHERE base_dir = ? AND REPLACE(filepath, '\\', '/') IN ({placeholders})",
                            [base_dir, *batch],
                        )

                verified_in_tx: set[tuple[str, str]] = set()
                for base_dir, fps in paths_by_base.items():
                    unique_fps = list(dict.fromkeys(fps))
                    for i in range(0, len(unique_fps), batch_size):
                        batch = unique_fps[i : i + batch_size]
                        placeholders = ",".join("?" for _ in batch)
                        cursor = conn.execute(
                            f"SELECT filepath FROM documents WHERE base_dir = ? AND user_verified_target_path IS NOT NULL AND user_verified_target_path != '' AND filepath IN ({placeholders})",
                            [base_dir, *batch],
                        )
                        for (db_fp,) in cursor.fetchall():
                            verified_in_tx.add((base_dir, db_fp))

                if verified_in_tx:
                    for base_dir, filepath in dict.fromkeys(normalized_docs):
                        key = (base_dir, filepath)
                        if key not in verified_in_tx:
                            continue
                        if key in precomputed_term_counts:
                            counts = precomputed_term_counts[key]
                        else:
                            raw_text = sanitized_by_key.get(key)
                            counts = (
                                self.compute_term_frequencies(raw_text)
                                if self._is_tfidf_eligible(filepath, raw_text)
                                else None
                            )
                        if counts is not None:
                            self._update_tfidf_for_document_conn(
                                conn,
                                base_dir,
                                filepath,
                                None,
                                True,
                                term_counts=counts,
                            )
                        else:
                            cursor = conn.execute(
                                "SELECT 1 FROM tfidf_doc_terms WHERE base_dir = ? AND filepath = ? LIMIT 1",
                                (base_dir, filepath),
                            )
                            if cursor.fetchone() is not None:
                                self._update_tfidf_for_document_conn(
                                    conn, base_dir, filepath, None, False
                                )
            for base_dir, changed_fps in changed_fps_by_base.items():
                self.clear_corrupted_vectors(base_dir, changed_fps)
            self.invalidate_cache()

        self.worker.execute_write(_write)

    @staticmethod
    def _normalize_document_sources(base_dir, source_dirs=None):
        """Normalize single-root or multi-root source directories into a deduplicated list."""
        multi_root = bool(source_dirs and len(source_dirs) > 1)

        sources = []
        if source_dirs:
            for s in source_dirs:
                if s:
                    if s not in sources:
                        sources.append(s)
                    norm_s = os.path.normpath(os.path.abspath(s))
                    if norm_s not in sources:
                        sources.append(norm_s)
        elif base_dir:
            sources.append(base_dir)
            norm_b = os.path.normpath(os.path.abspath(base_dir))
            if norm_b not in sources:
                sources.append(norm_b)

        return multi_root, sources

    @staticmethod
    def _normalize_target_paths(target_paths, sources, multi_root):
        """Normalize requested target_paths into match sets and SQLite filepath candidates."""
        if target_paths is None:
            return None, []

        norm_targets = set()
        cand_set = set()
        candidate_filepaths = []

        for p in target_paths:
            if not p:
                continue
            if "::" in p:
                s_root, rel = p.split("::", 1)
                norm_s = os.path.normpath(os.path.abspath(s_root))
                norm_rel = rel.replace("\\", "/")
                norm_targets.add(p)
                norm_targets.add(f"{s_root}::{norm_rel}")
                norm_targets.add(f"{norm_s}::{norm_rel}")
                norm_targets.add(
                    f"{s_root}::{os.path.normpath(norm_rel).replace('\\', '/')}"
                )
                norm_targets.add(
                    f"{norm_s}::{os.path.normpath(norm_rel).replace('\\', '/')}"
                )

                for fp_variant in (
                    rel,
                    norm_rel,
                    os.path.normpath(norm_rel).replace("\\", "/"),
                    rel.replace("/", "\\"),
                    os.path.normpath(rel).replace("/", "\\"),
                ):
                    if fp_variant and fp_variant not in cand_set:
                        cand_set.add(fp_variant)
                        candidate_filepaths.append(fp_variant)
            else:
                norm_p = p.replace("\\", "/")
                norm_targets.add(p)
                norm_targets.add(norm_p)
                norm_targets.add(os.path.normpath(norm_p).replace("\\", "/"))

                if os.path.isabs(p):
                    for s in sources:
                        if s and p.startswith(s):
                            try:
                                from app.core.path_utils import safe_relpath

                                rel_abs = safe_relpath(p, s).replace("\\", "/")
                                norm_targets.add(rel_abs)
                                norm_targets.add(
                                    os.path.normpath(rel_abs).replace("\\", "/")
                                )
                                if multi_root:
                                    norm_targets.add(f"{s}::{rel_abs}")
                                    norm_s = os.path.normpath(os.path.abspath(s))
                                    norm_targets.add(f"{norm_s}::{rel_abs}")
                                for v in (
                                    rel_abs,
                                    os.path.normpath(rel_abs).replace("\\", "/"),
                                ):
                                    if v and v not in cand_set:
                                        cand_set.add(v)
                                        candidate_filepaths.append(v)
                            except (OSError, ValueError, TypeError) as exc:
                                logging.debug(
                                    "Could not relativize target path %s against %s: %s",
                                    p,
                                    s,
                                    exc,
                                )

                if multi_root:
                    for s in sources:
                        norm_targets.add(f"{s}::{norm_p}")
                        norm_targets.add(
                            f"{s}::{os.path.normpath(norm_p).replace('\\', '/')}"
                        )
                        norm_s = os.path.normpath(os.path.abspath(s))
                        norm_targets.add(f"{norm_s}::{norm_p}")
                        norm_targets.add(
                            f"{norm_s}::{os.path.normpath(norm_p).replace('\\', '/')}"
                        )

                for fp_variant in (
                    p,
                    norm_p,
                    os.path.normpath(norm_p).replace("\\", "/"),
                    p.replace("/", "\\"),
                    os.path.normpath(p).replace("/", "\\"),
                ):
                    if fp_variant and fp_variant not in cand_set:
                        cand_set.add(fp_variant)
                        candidate_filepaths.append(fp_variant)

        return norm_targets, candidate_filepaths

    @staticmethod
    def _format_document_item_key(doc_base, fp, multi_root):
        """Format a document item key for single-root or multi-root queries."""
        rel_p = fp.replace("\\", "/")
        return f"{doc_base}::{rel_p}" if multi_root else rel_p

    @classmethod
    def _row_matches_target_guard(cls, doc_base, fp, norm_targets, multi_root):
        """Verify whether a SQLite row matches the normalized target_paths guard."""
        if norm_targets is None:
            return True
        rel_p = fp.replace("\\", "/")
        item_key = cls._format_document_item_key(doc_base, fp, multi_root)
        if item_key in norm_targets:
            return True
        if os.path.normpath(item_key).replace("\\", "/") in norm_targets:
            return True
        if multi_root:
            norm_doc_base = os.path.normpath(doc_base)
            if f"{norm_doc_base}::{rel_p}" in norm_targets:
                return True
            if (
                f"{norm_doc_base}::{os.path.normpath(rel_p).replace('\\', '/')}"
                in norm_targets
            ):
                return True
            norm_abs_base = os.path.normpath(os.path.abspath(doc_base))
            if f"{norm_abs_base}::{rel_p}" in norm_targets:
                return True
            if (
                f"{norm_abs_base}::{os.path.normpath(rel_p).replace('\\', '/')}"
                in norm_targets
            ):
                return True
        else:
            if (
                rel_p in norm_targets
                or os.path.normpath(rel_p).replace("\\", "/") in norm_targets
            ):
                return True
        return False

    def get_all_document_metadata(
        self,
        base_dir,
        target_paths=None,
        source_dirs=None,
        verified_only=False,
        exclude_sensitive: bool = False,
    ):
        """Retrieve document metadata without reading or decrypting extracted_text.

        Returns tuples of ``(item_key, file_hash, user_verified_target_path, doc_base)``.
        Serves single-root requests from ``_cached_documents`` when already populated,
        and otherwise queries SQLite directly without populating the decrypted cache.
        """
        multi_root, sources = self._normalize_document_sources(base_dir, source_dirs)
        if not sources:
            return []

        norm_targets, candidate_filepaths = self._normalize_target_paths(
            target_paths, sources, multi_root
        )
        if norm_targets is not None and not norm_targets:
            return []

        if (
            not multi_root
            and base_dir
            and (not source_dirs or source_dirs[0] == base_dir)
        ):
            with self._cache_lock:
                cache_warm = (
                    self._cached_base_dir == base_dir
                    and self._cached_documents is not None
                )
            if cache_warm:
                excluded = (
                    self.get_excluded_exemplar_filepaths(base_dir)
                    if exclude_sensitive
                    else set()
                )
                norm_base = base_dir.replace("\\", "/").rstrip("/") if excluded else ""
                with self._cache_lock:
                    if (
                        self._cached_base_dir == base_dir
                        and self._cached_documents is not None
                    ):
                        cached = (
                            self._cached_documents.values()
                            if hasattr(self._cached_documents, "values")
                            else self._cached_documents
                        )
                        results = []
                        for d in cached:
                            if norm_targets is not None and not (
                                d[0] in norm_targets
                                or os.path.normpath(d[0]).replace("\\", "/")
                                in norm_targets
                            ):
                                continue
                            if verified_only and not d[3]:
                                continue
                            if excluded and _is_exemplar_path_excluded(
                                d[0], norm_base, excluded
                            ):
                                continue
                            results.append((d[0], d[2], d[3], base_dir))
                        return results

        verified_clause = (
            " AND user_verified_target_path IS NOT NULL"
            " AND user_verified_target_path != ''"
            if verified_only
            else ""
        )

        rows = []
        conn = get_db_connection(self.db_path)
        with conn:
            if norm_targets is not None:
                chunk_size = 500
                seen_row_keys = set()
                placeholders_sources = ",".join(["?"] * len(sources))
                for i in range(0, len(candidate_filepaths), chunk_size):
                    chunk = candidate_filepaths[i : i + chunk_size]
                    placeholders_fps = ",".join(["?"] * len(chunk))
                    query = (
                        "SELECT base_dir, filepath, file_hash, user_verified_target_path "
                        "FROM documents "
                        f"WHERE base_dir IN ({placeholders_sources}) "
                        f"AND filepath IN ({placeholders_fps}){verified_clause}"
                    )
                    cursor = conn.execute(query, tuple(sources) + tuple(chunk))
                    for r in cursor.fetchall():
                        rk = (r[0], r[1])
                        if rk not in seen_row_keys:
                            seen_row_keys.add(rk)
                            rows.append(r)
            else:
                placeholders = ",".join(["?"] * len(sources))
                query = (
                    "SELECT base_dir, filepath, file_hash, user_verified_target_path "
                    "FROM documents "
                    f"WHERE base_dir IN ({placeholders}){verified_clause}"
                )
                cursor = conn.execute(query, tuple(sources))
                rows = cursor.fetchall()

        excluded_by_root: dict[str, tuple[str, set[str]]] = {}
        if exclude_sensitive and rows:
            for doc_base in {r[0] for r in rows if r[0]}:
                excl = self.get_excluded_exemplar_filepaths(doc_base)
                if excl:
                    excluded_by_root[doc_base] = (
                        doc_base.replace("\\", "/").rstrip("/"),
                        excl,
                    )

        results = []
        for doc_base, fp, f_hash, verified_target in rows:
            if excluded_by_root:
                root_excl = excluded_by_root.get(doc_base)
                if root_excl is not None and _is_exemplar_path_excluded(
                    fp, root_excl[0], root_excl[1]
                ):
                    continue
            if not self._row_matches_target_guard(
                doc_base, fp, norm_targets, multi_root
            ):
                continue
            item_key = self._format_document_item_key(doc_base, fp, multi_root)
            if norm_targets is not None and not (
                item_key in norm_targets
                or os.path.normpath(item_key).replace("\\", "/") in norm_targets
            ):
                continue
            results.append((item_key, f_hash, verified_target, doc_base))

        return results

    def get_all_documents(
        self,
        base_dir,
        target_paths=None,
        source_dirs=None,
        verified_only=False,
        exclude_sensitive: bool = False,
    ):
        """Retrieve valid documents for a given base directory or list of source_dirs, optionally restricted by target_paths or verified_only."""
        multi_root, sources = self._normalize_document_sources(base_dir, source_dirs)
        if not sources:
            return []

        norm_targets, candidate_filepaths = self._normalize_target_paths(
            target_paths, sources, multi_root
        )
        if norm_targets is not None and not norm_targets:
            return []

        if (
            not multi_root
            and base_dir
            and (not source_dirs or source_dirs[0] == base_dir)
        ):
            with self._cache_lock:
                cache_warm = (
                    self._cached_base_dir == base_dir
                    and self._cached_documents is not None
                )
            if cache_warm:
                excluded = (
                    self.get_excluded_exemplar_filepaths(base_dir)
                    if exclude_sensitive
                    else set()
                )
                norm_base = base_dir.replace("\\", "/").rstrip("/") if excluded else ""
                with self._cache_lock:
                    if (
                        self._cached_base_dir == base_dir
                        and self._cached_documents is not None
                    ):
                        cached = (
                            self._cached_documents.values()
                            if hasattr(self._cached_documents, "values")
                            else self._cached_documents
                        )
                        if norm_targets is not None or verified_only or excluded:
                            results = []
                            for d in cached:
                                if norm_targets is not None and not (
                                    d[0] in norm_targets
                                    or os.path.normpath(d[0]).replace("\\", "/")
                                    in norm_targets
                                ):
                                    continue
                                if verified_only and not d[3]:
                                    continue
                                if excluded and _is_exemplar_path_excluded(
                                    d[0], norm_base, excluded
                                ):
                                    continue
                                results.append(d)
                            return results
                        return list(cached)

            if norm_targets is None and not verified_only:
                self._populate_cache_if_needed(base_dir)
                excluded = (
                    self.get_excluded_exemplar_filepaths(base_dir)
                    if exclude_sensitive
                    else set()
                )
                norm_base = base_dir.replace("\\", "/").rstrip("/") if excluded else ""
                with self._cache_lock:
                    if (
                        self._cached_base_dir == base_dir
                        and self._cached_documents is not None
                    ):
                        cached = (
                            self._cached_documents.values()
                            if hasattr(self._cached_documents, "values")
                            else self._cached_documents
                        )
                        if excluded:
                            return [
                                d
                                for d in cached
                                if not _is_exemplar_path_excluded(
                                    d[0], norm_base, excluded
                                )
                            ]
                        return list(cached)

        verified_clause = (
            " AND user_verified_target_path IS NOT NULL"
            " AND user_verified_target_path != ''"
            if verified_only
            else ""
        )

        rows = []
        conn = get_db_connection(self.db_path)
        with conn:
            if norm_targets is not None:
                CHUNK_SIZE = 500
                seen_row_keys = set()
                placeholders_sources = ",".join(["?"] * len(sources))
                for i in range(0, len(candidate_filepaths), CHUNK_SIZE):
                    chunk = candidate_filepaths[i : i + CHUNK_SIZE]
                    placeholders_fps = ",".join(["?"] * len(chunk))
                    query = (
                        f"SELECT base_dir, filepath, extracted_text, file_hash, user_verified_target_path "
                        f"FROM documents "
                        f"WHERE base_dir IN ({placeholders_sources}) "
                        f"AND filepath IN ({placeholders_fps}){verified_clause}"
                    )
                    cursor = conn.execute(query, tuple(sources) + tuple(chunk))
                    for r in cursor.fetchall():
                        rk = (r[0], r[1])
                        if rk not in seen_row_keys:
                            seen_row_keys.add(rk)
                            rows.append(r)
            else:
                placeholders = ",".join(["?"] * len(sources))
                query = (
                    f"SELECT base_dir, filepath, extracted_text, file_hash, user_verified_target_path "
                    f"FROM documents WHERE base_dir IN ({placeholders}){verified_clause}"
                )
                cursor = conn.execute(query, tuple(sources))
                rows = cursor.fetchall()

        excluded_by_root = {}
        if exclude_sensitive and rows:
            for doc_base in {r[0] for r in rows if r[0]}:
                excl = self.get_excluded_exemplar_filepaths(doc_base)
                if excl:
                    excluded_by_root[doc_base] = (
                        doc_base.replace("\\", "/").rstrip("/"),
                        excl,
                    )

        # In-memory pre-decryption guard: decrypt only rows confirmed to match target criteria
        confirmed_rows = [
            row
            for row in rows
            if self._row_matches_target_guard(row[0], row[1], norm_targets, multi_root)
            and not (
                excluded_by_root
                and (root_excl := excluded_by_root.get(row[0])) is not None
                and _is_exemplar_path_excluded(row[1], root_excl[0], root_excl[1])
            )
        ]

        from app.core.shared_registry import SharedWorkerPool

        def _decrypt_row(row):
            doc_base, fp, text_enc, f_hash, verified_target = row
            decrypted_text = (
                self.crypto.decrypt_text(text_enc) if text_enc is not None else None
            )
            item_key = self._format_document_item_key(doc_base, fp, multi_root)
            return (item_key, decrypted_text, f_hash, verified_target, doc_base)

        results = []
        if confirmed_rows:
            pool = SharedWorkerPool.get_instance()
            results = list(pool.map(_decrypt_row, confirmed_rows))

        if norm_targets is not None:
            results = [
                r
                for r in results
                if r[0] in norm_targets
                or os.path.normpath(r[0]).replace("\\", "/") in norm_targets
            ]

        return results

    def set_user_verified_target(self, base_dir, file_hash, target_path):
        """Record the historical folder assignment for a specific document hash."""
        target_path = _normalize_verified_target_folder(target_path)
        precomputed_counts_map = {}
        cached_texts_to_tokenize: list[tuple[str, str]] = []
        cached_hit = False
        with self._cache_lock:
            if self._cached_base_dir == base_dir and self._cached_documents is not None:
                cached_hit = True
                if hasattr(self._cached_documents, "items"):
                    for fp, row in list(self._cached_documents.items()):
                        if row[2] == file_hash:
                            self._cached_documents[fp] = (
                                row[0],
                                row[1],
                                row[2],
                                target_path,
                            )
                            if target_path and row[1]:
                                cached_texts_to_tokenize.append((fp, row[1]))
                elif isinstance(self._cached_documents, list):
                    new_docs = []
                    for row in self._cached_documents:
                        if row[2] == file_hash:
                            new_docs.append((row[0], row[1], row[2], target_path))
                            if target_path and row[1]:
                                cached_texts_to_tokenize.append((row[0], row[1]))
                        else:
                            new_docs.append(row)
                    self._cached_documents = new_docs

        for fp, dec_text in cached_texts_to_tokenize:
            if self._is_tfidf_eligible(fp, dec_text):
                precomputed_counts_map[fp] = self.compute_term_frequencies(dec_text)

        if target_path and not cached_hit:
            try:
                conn_read = get_db_connection(self.db_path)
                cursor = conn_read.execute(
                    "SELECT filepath, extracted_text FROM documents WHERE base_dir = ? AND file_hash = ?",
                    (base_dir, file_hash),
                )
                rows = cursor.fetchall()
                for fp, enc_text in rows:
                    if enc_text:
                        try:
                            dec_text = self.crypto.decrypt_text(enc_text)
                        except (
                            CryptoError,
                            ValueError,
                            TypeError,
                            UnicodeError,
                        ) as exc:
                            logging.debug(
                                "Failed to decrypt text during verified target update for %s: %s",
                                fp,
                                exc,
                            )
                            dec_text = None
                        if dec_text and self._is_tfidf_eligible(fp, dec_text):
                            precomputed_counts_map[fp] = self.compute_term_frequencies(
                                dec_text
                            )
            except (
                *DB_ERRORS,
                SortifyBaseError,
                OSError,
                ValueError,
                TypeError,
            ) as exc:
                logging.debug(
                    "Failed to precompute TF-IDF counts for hash %s: %s",
                    file_hash,
                    exc,
                )

        def _write():
            conn = get_db_connection(self.db_path)
            with conn:
                cursor = conn.execute(
                    "SELECT filepath FROM documents WHERE base_dir = ? AND file_hash = ?",
                    (base_dir, file_hash),
                )
                filepaths = [row[0] for row in cursor.fetchall()]

                if target_path is None or (
                    isinstance(target_path, str) and target_path.startswith("!")
                ):
                    conn.execute(
                        "UPDATE documents SET user_verified_target_path = ?, user_verified_target_name = NULL WHERE base_dir = ? AND file_hash = ?",
                        (target_path, base_dir, file_hash),
                    )
                else:
                    conn.execute(
                        "UPDATE documents SET user_verified_target_path = ? WHERE base_dir = ? AND file_hash = ?",
                        (target_path, base_dir, file_hash),
                    )
                for fp in filepaths:
                    self._update_tfidf_on_verified_target_change(
                        conn,
                        base_dir,
                        fp,
                        target_path,
                        term_counts=precomputed_counts_map.get(fp),
                    )

        self.worker.execute_write_async(_write)

    def _drop_stale_destination_row_conn(
        self, conn, base_dir, old_filepath, new_filepath
    ):
        """Delete a leftover row at a move's destination before renaming onto it.

        The file has already been moved there, so any existing row for the
        destination is stale (deleted or moved outside the app). Leaving it
        makes the rename hit the UNIQUE (base_dir, filepath) constraint.
        Nothing is dropped when there is no source row to rename, so a
        replayed or rolled-back update can't delete a row it doesn't replace.
        """
        if new_filepath == old_filepath:
            return
        cursor = conn.execute(
            "SELECT 1 FROM documents WHERE base_dir = ? AND filepath = ? LIMIT 1",
            (base_dir, new_filepath),
        )
        if cursor.fetchone() is None:
            return
        where_clause, fp_params = _filepath_where_clause(old_filepath)
        cursor = conn.execute(
            f"SELECT 1 FROM documents WHERE {where_clause} LIMIT 1",
            (base_dir, *fp_params),
        )
        if cursor.fetchone() is None:
            return
        cursor = conn.execute(
            "SELECT 1 FROM tfidf_doc_terms WHERE base_dir = ? AND filepath = ? LIMIT 1",
            (base_dir, new_filepath),
        )
        if cursor.fetchone() is not None:
            self._update_tfidf_for_document_conn(
                conn, base_dir, new_filepath, None, False
            )
        conn.execute(
            "DELETE FROM documents WHERE base_dir = ? AND filepath = ?",
            (base_dir, new_filepath),
        )

    def update_document_path(
        self,
        base_dir,
        old_filepath,
        new_filepath,
        clear_verified_target: bool = False,
    ):
        """Update a document's path and historical assignment when moved.

        When ``clear_verified_target`` is True (or the destination directory is
        empty), ``user_verified_target_path`` is cleared to ``NULL``.
        """
        import os

        old_filepath = old_filepath.replace("\\", "/")
        new_filepath = new_filepath.replace("\\", "/")
        self._pop_ephemeral_bypass_hash(base_dir, old_filepath)
        new_dir = (
            None
            if clear_verified_target
            else _normalize_verified_target_folder(os.path.dirname(new_filepath))
        )

        ext_text = None
        cached_row_found = False
        cached_prev_target = None
        with self._cache_lock:
            if self._cached_base_dir == base_dir and self._cached_documents is not None:
                if (
                    hasattr(self._cached_documents, "pop")
                    and hasattr(self._cached_documents, "__setitem__")
                    and not isinstance(self._cached_documents, list)
                ):
                    row = self._cached_documents.pop(old_filepath, None)
                    if row is not None:
                        cached_row_found = True
                        ext_text = row[1]
                        cached_prev_target = row[3] if len(row) > 3 else None
                        eff_cached_dir = (
                            cached_prev_target
                            if isinstance(cached_prev_target, str)
                            and cached_prev_target.startswith("!")
                            else new_dir
                        )
                        self._cached_documents[new_filepath] = (
                            new_filepath,
                            row[1],
                            row[2],
                            eff_cached_dir,
                        )
                elif isinstance(self._cached_documents, list):
                    new_docs = []
                    for row in self._cached_documents:
                        if row[0] == old_filepath:
                            cached_row_found = True
                            ext_text = row[1]
                            cached_prev_target = row[3] if len(row) > 3 else None
                            eff_cached_dir = (
                                cached_prev_target
                                if isinstance(cached_prev_target, str)
                                and cached_prev_target.startswith("!")
                                else new_dir
                            )
                            new_docs.append(
                                (new_filepath, row[1], row[2], eff_cached_dir)
                            )
                        else:
                            new_docs.append(row)
                    self._cached_documents = new_docs

        precomputed_counts = None
        if (
            new_dir
            and not (
                isinstance(cached_prev_target, str)
                and cached_prev_target.startswith("!")
            )
            and not (
                cached_row_found
                and cached_prev_target
                and self._is_tfidf_eligible(old_filepath, ext_text)
            )
        ):
            try:
                if not cached_row_found and not ext_text:
                    doc = self.get_document(base_dir, old_filepath)
                    if doc and doc.get("extracted_text"):
                        ext_text = doc["extracted_text"]
                if ext_text and self._is_tfidf_eligible(new_filepath, ext_text):
                    precomputed_counts = self.compute_term_frequencies(ext_text)
            except (
                *DB_ERRORS,
                SortifyBaseError,
                OSError,
                ValueError,
                TypeError,
            ) as exc:
                logging.debug(
                    "Failed to precompute TF-IDF counts for moved path %s: %s",
                    new_filepath,
                    exc,
                )

        def _write():
            counts = precomputed_counts
            conn = get_db_connection(self.db_path)
            with conn:
                self._drop_stale_destination_row_conn(
                    conn, base_dir, old_filepath, new_filepath
                )
                upd_cur = conn.execute(
                    """
                    UPDATE documents
                    SET filepath = ?,
                        user_verified_target_path = CASE
                            WHEN user_verified_target_path LIKE '!%' THEN user_verified_target_path
                            ELSE ?
                        END,
                        user_verified_target_name = NULL
                    WHERE base_dir = ? AND filepath = ?
                    """,
                    (new_filepath, new_dir, base_dir, old_filepath),
                )
                if upd_cur.rowcount == 0 and "/" in old_filepath:
                    conn.execute(
                        """
                        UPDATE documents
                        SET filepath = ?,
                            user_verified_target_path = CASE
                                WHEN user_verified_target_path LIKE '!%' THEN user_verified_target_path
                                ELSE ?
                            END,
                            user_verified_target_name = NULL
                        WHERE base_dir = ? AND filepath = ?
                        """,
                        (
                            new_filepath,
                            new_dir,
                            base_dir,
                            old_filepath.replace("/", "\\"),
                        ),
                    )
                vt_row = conn.execute(
                    "SELECT user_verified_target_path FROM documents WHERE base_dir = ? AND filepath = ?",
                    (base_dir, new_filepath),
                ).fetchone()
                eff_vt = vt_row[0] if vt_row else new_dir
                eff_positive_dir = (
                    None
                    if isinstance(eff_vt, str) and eff_vt.startswith("!")
                    else new_dir
                )
                cursor = conn.execute(
                    "SELECT 1 FROM tfidf_doc_terms WHERE base_dir = ? AND filepath = ? LIMIT 1",
                    (base_dir, old_filepath),
                )
                was_in = cursor.fetchone() is not None
                if was_in:
                    if cached_row_found:
                        decrypted_text = ext_text
                    else:
                        cursor = conn.execute(
                            "SELECT extracted_text FROM documents WHERE base_dir = ? AND filepath = ?",
                            (base_dir, new_filepath),
                        )
                        row = cursor.fetchone()
                        decrypted_text = None
                        if row and row[0]:
                            try:
                                decrypted_text = self.crypto.decrypt_text(row[0])
                            except (CryptoError, ValueError, TypeError, UnicodeError):
                                decrypted_text = None
                    if eff_positive_dir and self._is_tfidf_eligible(
                        new_filepath, decrypted_text
                    ):
                        conn.execute(
                            "UPDATE tfidf_doc_terms SET filepath = ? WHERE base_dir = ? AND filepath = ?",
                            (new_filepath, base_dir, old_filepath),
                        )
                        self._invalidate_tfidf_matrix_cache_conn(conn, base_dir)
                    else:
                        self._update_tfidf_for_document_conn(
                            conn, base_dir, old_filepath, None, False
                        )
                else:
                    if eff_positive_dir:
                        if counts is None:
                            if cached_row_found:
                                decrypted_text = ext_text
                            else:
                                cursor = conn.execute(
                                    "SELECT extracted_text FROM documents WHERE base_dir = ? AND filepath = ?",
                                    (base_dir, new_filepath),
                                )
                                row = cursor.fetchone()
                                decrypted_text = None
                                if row and row[0]:
                                    try:
                                        decrypted_text = self.crypto.decrypt_text(
                                            row[0]
                                        )
                                    except (
                                        CryptoError,
                                        ValueError,
                                        TypeError,
                                        UnicodeError,
                                    ):
                                        decrypted_text = None
                            if decrypted_text and self._is_tfidf_eligible(
                                new_filepath, decrypted_text
                            ):
                                counts = self.compute_term_frequencies(decrypted_text)
                        if counts is not None:
                            self._update_tfidf_for_document_conn(
                                conn,
                                base_dir,
                                new_filepath,
                                None,
                                True,
                                term_counts=counts,
                            )

        self.worker.execute_write_async(_write)

    def get_user_verified_target_name(self, base_dir: str, filepath: str) -> str | None:
        """Retrieve the persisted user-verified target filename for a specific document."""
        filepath = filepath.replace("\\", "/")
        where_clause, fp_params = _filepath_where_clause(filepath)
        conn = get_db_connection(self.db_path)
        with conn:
            cur = conn.execute(
                f"SELECT user_verified_target_name FROM documents WHERE {where_clause}",
                (base_dir, *fp_params),
            )
            row = cur.fetchone()
            return _normalize_verified_target_name(row[0]) if row and row[0] else None

    def get_user_verified_target_names(
        self,
        base_dir: str,
        source_dirs: list[str] | None = None,
    ) -> dict[str, str]:
        """Retrieve all persisted user-verified target filenames keyed by scanned document key."""
        multi_root = bool(source_dirs and len(source_dirs) > 1)
        dirs = (
            list(source_dirs)
            if multi_root and source_dirs
            else ([base_dir] if base_dir else [])
        )
        if not dirs:
            return {}
        conn = get_db_connection(self.db_path)
        placeholders = ",".join("?" for _ in dirs)
        result: dict[str, str] = {}
        with conn:
            cur = conn.execute(
                f"SELECT base_dir, filepath, user_verified_target_name FROM documents WHERE base_dir IN ({placeholders}) AND user_verified_target_name IS NOT NULL",
                dirs,
            )
            for doc_base, fp, raw_name in cur.fetchall():
                norm_name = _normalize_verified_target_name(raw_name)
                if not norm_name or not fp:
                    continue
                norm_fp = str(fp).replace("\\", "/")
                key = f"{doc_base}::{norm_fp}" if multi_root else norm_fp
                result[key] = norm_name
                if not multi_root and fp != norm_fp:
                    result[str(fp)] = norm_name
        return result

    def set_user_verified_target_name(
        self,
        base_dir: str,
        filepath: str,
        target_name: str | None,
    ) -> None:
        """Persist or clear the user-verified target filename for a specific document path."""
        filepath = filepath.replace("\\", "/")
        clean_name = _normalize_verified_target_name(target_name)
        where_clause, fp_params = _filepath_where_clause(filepath)

        def _write() -> None:
            conn = get_db_connection(self.db_path)
            with conn:
                upd_cur = conn.execute(
                    f"UPDATE documents SET user_verified_target_name = ? WHERE {where_clause}",
                    (clean_name, base_dir, *fp_params),
                )
                if (
                    upd_cur.rowcount == 0
                    and clean_name is not None
                    and base_dir
                    and filepath
                ):
                    f_hash = self._pop_ephemeral_bypass_hash(base_dir, filepath)
                    if not f_hash:
                        disk_fp = os.path.join(base_dir, filepath)
                        if os.path.isfile(disk_fp):
                            from app.core.resilient_file_ops import resilient_file_hash

                            with contextlib.suppress(OSError, ValueError):
                                f_hash = resilient_file_hash(
                                    disk_fp, skip_media_tags=True
                                )
                    conn.execute(
                        """
                        INSERT INTO documents (
                            base_dir, filepath, file_hash, extracted_text,
                            user_verified_target_path, user_verified_target_name
                        )
                        VALUES (?, ?, ?, NULL, NULL, ?)
                        ON CONFLICT(base_dir, filepath) DO UPDATE SET
                            user_verified_target_name = excluded.user_verified_target_name
                        """,
                        (base_dir, filepath, f_hash, clean_name),
                    )

        self.worker.execute_write(_write)

    def set_user_verified_target_path(
        self,
        base_dir,
        filepath,
        target_path,
        target_name: str | None = None,
    ):
        """Record the historical folder assignment (and optional target filename) for a specific document path."""
        filepath = filepath.replace("\\", "/")
        raw_target_is_clear = target_path is None or (
            isinstance(target_path, str) and target_path.strip().startswith("!")
        )
        target_path = _normalize_verified_target_folder(target_path)
        clean_target_name = (
            _normalize_verified_target_name(target_name)
            if target_name is not None
            else None
        )
        with self._cache_lock:
            if self._cached_base_dir == base_dir and self._cached_documents is not None:
                if hasattr(self._cached_documents, "get") and not isinstance(
                    self._cached_documents, list
                ):
                    row = self._cached_documents.get(
                        filepath
                    ) or self._cached_documents.get(filepath.replace("/", "\\"))
                    if row is not None:
                        self._cached_documents[filepath] = (
                            row[0],
                            row[1],
                            row[2],
                            target_path,
                        )
                elif isinstance(self._cached_documents, list):
                    new_docs = []
                    for row in self._cached_documents:
                        if row[0] == filepath or row[0].replace("\\", "/") == filepath:
                            new_docs.append((row[0], row[1], row[2], target_path))
                        else:
                            new_docs.append(row)
                    self._cached_documents = new_docs

        precomputed_counts = None
        if target_path and self._is_tfidf_eligible_extension(filepath):
            try:
                doc = self.get_document(base_dir, filepath)
                if doc and doc.get("extracted_text"):
                    ext_text = doc["extracted_text"]
                    if self._is_tfidf_eligible(filepath, ext_text):
                        precomputed_counts = self.compute_term_frequencies(ext_text)
            except (
                *DB_ERRORS,
                SortifyBaseError,
                OSError,
                ValueError,
                TypeError,
            ) as exc:
                logging.debug(
                    "Failed to precompute TF-IDF counts for verified path %s: %s",
                    filepath,
                    exc,
                )

        where_clause, fp_params = _filepath_where_clause(filepath)
        inserted_missing = False
        inserted_f_hash: str | None = None

        def _write():
            nonlocal inserted_missing, inserted_f_hash
            conn = get_db_connection(self.db_path)
            with conn:
                if target_name is not None:
                    upd_cur = conn.execute(
                        f"UPDATE documents SET user_verified_target_path = ?, user_verified_target_name = ? WHERE {where_clause}",
                        (target_path, clean_target_name, base_dir, *fp_params),
                    )
                elif raw_target_is_clear:
                    upd_cur = conn.execute(
                        f"UPDATE documents SET user_verified_target_path = ?, user_verified_target_name = NULL WHERE {where_clause}",
                        (target_path, base_dir, *fp_params),
                    )
                else:
                    upd_cur = conn.execute(
                        f"UPDATE documents SET user_verified_target_path = ? WHERE {where_clause}",
                        (target_path, base_dir, *fp_params),
                    )
                if (
                    upd_cur.rowcount == 0
                    and not raw_target_is_clear
                    and base_dir
                    and filepath
                ):
                    f_hash = self._pop_ephemeral_bypass_hash(base_dir, filepath)
                    if not f_hash:
                        disk_fp = os.path.join(base_dir, filepath)
                        if os.path.isfile(disk_fp):
                            from app.core.resilient_file_ops import resilient_file_hash

                            with contextlib.suppress(OSError, ValueError):
                                f_hash = resilient_file_hash(
                                    disk_fp, skip_media_tags=True
                                )
                    conn.execute(
                        """
                        INSERT INTO documents (
                            base_dir, filepath, file_hash, extracted_text,
                            user_verified_target_path, user_verified_target_name
                        )
                        VALUES (?, ?, ?, NULL, ?, ?)
                        ON CONFLICT(base_dir, filepath) DO UPDATE SET
                            user_verified_target_path = excluded.user_verified_target_path,
                            user_verified_target_name = COALESCE(
                                excluded.user_verified_target_name,
                                documents.user_verified_target_name
                            )
                        """,
                        (base_dir, filepath, f_hash, target_path, clean_target_name),
                    )
                    inserted_f_hash = f_hash
                    inserted_missing = True
                self._update_tfidf_on_verified_target_change(
                    conn,
                    base_dir,
                    filepath,
                    target_path,
                    term_counts=precomputed_counts,
                )

        self.worker.execute_write(_write)
        if inserted_missing:
            with self._cache_lock:
                if (
                    self._cached_base_dir == base_dir
                    and self._cached_documents is not None
                ):
                    doc_tuple = (filepath, None, inserted_f_hash, target_path)
                    if hasattr(
                        self._cached_documents, "__setitem__"
                    ) and not isinstance(self._cached_documents, list):
                        self._cached_documents[filepath] = doc_tuple
                    elif isinstance(self._cached_documents, list):
                        for i, r in enumerate(self._cached_documents):
                            if r[0] == filepath or r[0].replace("\\", "/") == filepath:
                                self._cached_documents[i] = doc_tuple
                                break
                        else:
                            self._cached_documents.append(doc_tuple)

    @staticmethod
    def _is_tfidf_eligible_extension(filepath: str) -> bool:
        if not filepath:
            return False
        fp_lower = filepath.replace("\\", "/").lower()
        if any(fp_lower.endswith(ext) for ext in AUDIO_EXTENSIONS):
            return False
        if not fp_lower.endswith(ELIGIBLE_DOCUMENT_EXTENSIONS):
            return False
        return True

    def _is_tfidf_eligible(self, filepath: str, extracted_text: str | None) -> bool:
        if not self._is_tfidf_eligible_extension(filepath):
            return False
        if not extracted_text:
            return False
        if extracted_text.startswith("[STATUS:"):
            return False
        return True

    def _update_tfidf_on_verified_target_change(
        self,
        conn,
        base_dir,
        filepath,
        target_path,
        term_counts: dict[str, int] | None = None,
    ):
        filepath = filepath.replace("\\", "/")
        if target_path:
            cursor = conn.execute(
                "SELECT 1 FROM tfidf_doc_terms WHERE base_dir = ? AND filepath = ? LIMIT 1",
                (base_dir, filepath),
            )
            already_in = cursor.fetchone() is not None
            if not already_in:
                if term_counts is None:
                    cursor = conn.execute(
                        "SELECT extracted_text FROM documents WHERE base_dir = ? AND filepath = ?",
                        (base_dir, filepath),
                    )
                    row = cursor.fetchone()
                    if row and row[0]:
                        try:
                            decrypted_text = self.crypto.decrypt_text(row[0])
                        except (CryptoError, ValueError, TypeError, UnicodeError):
                            decrypted_text = None
                        if decrypted_text and self._is_tfidf_eligible(
                            filepath, decrypted_text
                        ):
                            term_counts = self.compute_term_frequencies(decrypted_text)
                if term_counts is not None:
                    self._update_tfidf_for_document_conn(
                        conn, base_dir, filepath, None, True, term_counts=term_counts
                    )
        else:
            cursor = conn.execute(
                "SELECT 1 FROM tfidf_doc_terms WHERE base_dir = ? AND filepath = ? LIMIT 1",
                (base_dir, filepath),
            )
            was_in = cursor.fetchone() is not None
            if was_in:
                self._update_tfidf_for_document_conn(
                    conn, base_dir, filepath, None, False
                )

    def _update_tfidf_for_document_conn(
        self,
        conn,
        base_dir,
        filepath,
        text,
        is_added_or_updated: bool,
        stop_words_list=None,
        term_counts: dict[str, int] | None = None,
    ):
        orig_filepath = filepath
        filepath = filepath.replace("\\", "/")
        cursor = conn.execute(
            "SELECT term, tf FROM tfidf_doc_terms WHERE base_dir = ? AND (filepath = ? OR filepath = ?)",
            (base_dir, filepath, orig_filepath),
        )
        existing_terms = {row[0]: row[1] for row in cursor.fetchall()}

        if is_added_or_updated:
            if term_counts is None:
                if text and self._is_tfidf_eligible(filepath, text):
                    term_counts = self.compute_term_frequencies(text, stop_words_list)
                else:
                    term_counts = {}

            new_terms = term_counts or {}

            terms_to_delete = []
            terms_to_insert = []
            terms_to_update = []

            for term, existing_tf in existing_terms.items():
                if term not in new_terms:
                    terms_to_delete.append(term)

            for term, new_tf in new_terms.items():
                if term in existing_terms:
                    if existing_tf != new_tf:
                        terms_to_update.append((new_tf, base_dir, filepath, term))
                else:
                    terms_to_insert.append((base_dir, filepath, term, new_tf))

            if terms_to_delete:
                conn.executemany(
                    "DELETE FROM tfidf_doc_terms WHERE base_dir = ? AND filepath = ? AND term = ?",
                    [(base_dir, filepath, t) for t in terms_to_delete],
                )
                conn.executemany(
                    "UPDATE tfidf_vocab SET df = df - 1 WHERE base_dir = ? AND term = ?",
                    [(base_dir, t) for t in terms_to_delete],
                )

            if terms_to_insert:
                conn.executemany(
                    "INSERT INTO tfidf_doc_terms (base_dir, filepath, term, tf) VALUES (?, ?, ?, ?)",
                    terms_to_insert,
                )
                conn.executemany(
                    """
                    INSERT INTO tfidf_vocab (base_dir, term, df)
                    VALUES (?, ?, 1)
                    ON CONFLICT(base_dir, term) DO UPDATE SET df = df + 1
                    """,
                    [(base_dir, doc_row[2]) for doc_row in terms_to_insert],
                )

            if terms_to_update:
                conn.executemany(
                    "UPDATE tfidf_doc_terms SET tf = ? WHERE base_dir = ? AND filepath = ? AND term = ?",
                    terms_to_update,
                )

            all_modified_terms = terms_to_delete
            if all_modified_terms:
                conn.executemany(
                    "DELETE FROM tfidf_vocab WHERE base_dir = ? AND term = ? AND df <= 0",
                    [(base_dir, t) for t in all_modified_terms],
                )

        else:
            if existing_terms:
                conn.execute(
                    "DELETE FROM tfidf_doc_terms WHERE base_dir = ? AND (filepath = ? OR filepath = ?)",
                    (base_dir, filepath, orig_filepath),
                )
                conn.executemany(
                    "UPDATE tfidf_vocab SET df = df - 1 WHERE base_dir = ? AND term = ?",
                    [(base_dir, t) for t in existing_terms],
                )
                conn.executemany(
                    "DELETE FROM tfidf_vocab WHERE base_dir = ? AND term = ? AND df <= 0",
                    [(base_dir, t) for t in existing_terms],
                )

        self._invalidate_tfidf_matrix_cache_conn(conn, base_dir)

    def set_document_rating(self, base_dir: str, filepath: str, rating: str | None):
        """Record the quality feedback rating associated with a document path."""
        filepath = filepath.replace("\\", "/")

        def _write():
            conn = get_db_connection(self.db_path)
            with conn:
                conn.execute(
                    "UPDATE documents SET rating = ? WHERE base_dir = ? AND filepath = ?",
                    (rating, base_dir, filepath),
                )

        self.worker.execute_write_async(_write)

    def get_all_document_ratings(self, base_dir: str) -> dict[str, str]:
        """Retrieve all document ratings for a given base directory."""
        conn = get_db_connection(self.db_path)
        with conn:
            cursor = conn.execute(
                "SELECT filepath, rating FROM documents WHERE base_dir = ? AND rating IS NOT NULL",
                (base_dir,),
            )
            return {row[0].replace("\\", "/"): row[1] for row in cursor.fetchall()}

    def _decrypt_text_safe(self, enc_text: Any) -> str | None:
        if not enc_text:
            return None
        try:
            return self.crypto.decrypt_text(enc_text)
        except (CryptoError, ValueError, TypeError, UnicodeError):
            return None

    def _compute_tfidf_from_db_row(
        self, conn, base_dir: str, filepath: str
    ) -> dict[str, int] | None:
        if not self._is_tfidf_eligible_extension(filepath):
            return None
        row = conn.execute(
            "SELECT extracted_text FROM documents WHERE base_dir = ? AND filepath = ?",
            (base_dir, filepath),
        ).fetchone()
        if not row or not row[0]:
            return None
        decrypted_text = self._decrypt_text_safe(row[0])
        if decrypted_text and self._is_tfidf_eligible(filepath, decrypted_text):
            return self.compute_term_frequencies(decrypted_text)
        return None

    def _flush_batch_tfidf_updates_on_conn(
        self,
        conn,
        base_dir: str,
        tfidf_state: dict[str, tuple[str, Any]],
        db_tfidf_to_remove: set[str],
    ) -> None:
        vocab_deltas: dict[str, int] = defaultdict(int)

        if db_tfidf_to_remove:
            remove_list = sorted(db_tfidf_to_remove)
            for chunk in _iter_chunks(remove_list, _SQLITE_IN_CHUNK_SIZE):
                placeholders = ",".join(["?"] * len(chunk))
                cursor = conn.execute(
                    f"SELECT term FROM tfidf_doc_terms WHERE base_dir = ? AND filepath IN ({placeholders})",
                    (base_dir, *chunk),
                )
                for (term,) in cursor.fetchall():
                    vocab_deltas[term] -= 1
                conn.execute(
                    f"DELETE FROM tfidf_doc_terms WHERE base_dir = ? AND filepath IN ({placeholders})",
                    (base_dir, *chunk),
                )

        renames: list[tuple[str, str]] = [
            (state[1], final_fp)
            for final_fp, state in tfidf_state.items()
            if state[0] == "existing" and state[1] != final_fp
        ]
        if renames:
            src_set = {orig for orig, _ in renames}
            dst_set = {final for _, final in renames}
            if src_set & dst_set:
                staged: list[tuple[str, str]] = []
                for idx, (orig_fp, final_fp) in enumerate(renames):
                    tmp_fp = f"__sortify_batch_rename_{idx}__{orig_fp}"
                    conn.execute(
                        "UPDATE tfidf_doc_terms SET filepath = ? WHERE base_dir = ? AND filepath = ?",
                        (tmp_fp, base_dir, orig_fp),
                    )
                    staged.append((tmp_fp, final_fp))
                for tmp_fp, final_fp in staged:
                    conn.execute(
                        "UPDATE tfidf_doc_terms SET filepath = ? WHERE base_dir = ? AND filepath = ?",
                        (final_fp, base_dir, tmp_fp),
                    )
            else:
                for orig_fp, final_fp in renames:
                    conn.execute(
                        "UPDATE tfidf_doc_terms SET filepath = ? WHERE base_dir = ? AND filepath = ?",
                        (final_fp, base_dir, orig_fp),
                    )

        rows_to_insert: list[tuple[str, str, str, int]] = []
        for final_fp, state in tfidf_state.items():
            if state[0] == "new":
                counts: dict[str, int] = state[1]
                for term, tf in counts.items():
                    rows_to_insert.append((base_dir, final_fp, term, tf))
                    vocab_deltas[term] += 1

        if rows_to_insert:
            for chunk in _iter_chunks(
                rows_to_insert, _TFIDF_DOC_TERMS_INSERT_CHUNK_SIZE
            ):
                placeholders = ",".join(["(?, ?, ?, ?)"] * len(chunk))
                params: list[Any] = []
                for row in chunk:
                    params.extend(row)
                conn.execute(
                    f"INSERT INTO tfidf_doc_terms (base_dir, filepath, term, tf) VALUES {placeholders}",
                    params,
                )

        inc_rows = [
            (base_dir, term, delta) for term, delta in vocab_deltas.items() if delta > 0
        ]
        dec_rows = [(term, -delta) for term, delta in vocab_deltas.items() if delta < 0]

        if inc_rows:
            for chunk in _iter_chunks(inc_rows, _TFIDF_VOCAB_UPSERT_CHUNK_SIZE):
                placeholders = ",".join(["(?, ?, ?)"] * len(chunk))
                params = []
                for row in chunk:
                    params.extend(row)
                conn.execute(
                    f"""
                    INSERT INTO tfidf_vocab (base_dir, term, df)
                    VALUES {placeholders}
                    ON CONFLICT(base_dir, term) DO UPDATE SET df = df + excluded.df
                    """,
                    params,
                )

        if dec_rows:
            for chunk in _iter_chunks(dec_rows, _TFIDF_VOCAB_DECREMENT_CHUNK_SIZE):
                when_clauses = " ".join(["WHEN ? THEN ?"] * len(chunk))
                in_placeholders = ",".join(["?"] * len(chunk))
                params = []
                for term, dec in chunk:
                    params.extend((term, dec))
                params.append(base_dir)
                params.extend(term for term, _ in chunk)
                conn.execute(
                    f"""
                    UPDATE tfidf_vocab
                    SET df = df - CASE term {when_clauses} ELSE 0 END
                    WHERE base_dir = ? AND term IN ({in_placeholders})
                    """,
                    params,
                )
            conn.execute(
                "DELETE FROM tfidf_vocab WHERE base_dir = ? AND df <= 0",
                (base_dir,),
            )

    def _apply_batch_updates_on_conn(
        self,
        conn,
        updates,
        precomputed_updates_map=None,
        precomputed_hashes_map=None,
    ):
        if precomputed_updates_map is None:
            precomputed_updates_map = {}
        if precomputed_hashes_map is None:
            precomputed_hashes_map = {}
        if not updates:
            return

        vt_hashes_by_base: dict[str, set[str]] = defaultdict(set)
        all_paths_by_base: dict[str, set[str]] = defaultdict(set)
        all_base_dirs: set[str] = set()

        for item in updates:
            item_type = item["type"]
            if item_type == "verified_target":
                base_dir, file_hash, _ = item["args"]
                all_base_dirs.add(base_dir)
                if file_hash is not None:
                    vt_hashes_by_base[base_dir].add(file_hash)
            elif item_type == "document_path":
                base_dir, old_fp, new_fp = item["args"]
                all_base_dirs.add(base_dir)
                all_paths_by_base[base_dir].add(old_fp.replace("\\", "/"))
                all_paths_by_base[base_dir].add(new_fp.replace("\\", "/"))
            elif item_type == "document_delete":
                base_dir, del_fp = item["args"]
                all_base_dirs.add(base_dir)
                all_paths_by_base[base_dir].add(del_fp.replace("\\", "/"))

        doc_vt: dict[str, dict[str, str | None]] = {b: {} for b in all_base_dirs}
        doc_hash: dict[str, dict[str, str | None]] = {b: {} for b in all_base_dirs}
        raw_fp_in_db: dict[str, dict[str, str]] = {b: {} for b in all_base_dirs}
        fps_by_hash: dict[str, dict[str, set[str]]] = {
            b: defaultdict(set) for b in all_base_dirs
        }
        tfidf_state: dict[str, dict[str, tuple[str, Any]]] = {
            b: {} for b in all_base_dirs
        }
        db_tfidf_to_remove: dict[str, set[str]] = {b: set() for b in all_base_dirs}
        dirty_matrix_base_dirs: set[str] = set()

        for base_dir in all_base_dirs:
            hashes = vt_hashes_by_base.get(base_dir)
            if hashes:
                for chunk in _iter_chunks(list(hashes), _SQLITE_IN_CHUNK_SIZE):
                    placeholders = ",".join(["?"] * len(chunk))
                    cursor = conn.execute(
                        f"SELECT filepath, file_hash, user_verified_target_path FROM documents WHERE base_dir = ? AND file_hash IN ({placeholders})",
                        (base_dir, *chunk),
                    )
                    for raw_fp, f_hash, vt in cursor.fetchall():
                        norm_fp = raw_fp.replace("\\", "/")
                        doc_vt[base_dir][norm_fp] = vt
                        doc_hash[base_dir][norm_fp] = f_hash
                        raw_fp_in_db[base_dir][norm_fp] = raw_fp
                        if f_hash is not None:
                            fps_by_hash[base_dir][f_hash].add(norm_fp)

            remaining_paths: list[str] = []
            for fp in all_paths_by_base.get(base_dir, ()):
                if fp not in doc_vt[base_dir]:
                    remaining_paths.append(fp)
                    if "/" in fp:
                        remaining_paths.append(fp.replace("/", "\\"))
            if remaining_paths:
                for chunk in _iter_chunks(remaining_paths, _SQLITE_IN_CHUNK_SIZE):
                    placeholders = ",".join(["?"] * len(chunk))
                    cursor = conn.execute(
                        f"SELECT filepath, file_hash, user_verified_target_path FROM documents WHERE base_dir = ? AND filepath IN ({placeholders})",
                        (base_dir, *chunk),
                    )
                    for raw_fp, f_hash, vt in cursor.fetchall():
                        norm_fp = raw_fp.replace("\\", "/")
                        if (
                            norm_fp in raw_fp_in_db[base_dir]
                            and raw_fp_in_db[base_dir][norm_fp] == norm_fp
                            and raw_fp != norm_fp
                        ):
                            continue
                        doc_vt[base_dir][norm_fp] = vt
                        doc_hash[base_dir][norm_fp] = f_hash
                        raw_fp_in_db[base_dir][norm_fp] = raw_fp
                        if f_hash is not None:
                            fps_by_hash[base_dir][f_hash].add(norm_fp)

            tfidf_check_fps: set[str] = set(
                doc_vt[base_dir].keys()
            ) | all_paths_by_base.get(base_dir, set())
            for raw_fp in raw_fp_in_db[base_dir].values():
                tfidf_check_fps.add(raw_fp)

            if tfidf_check_fps:
                for chunk in _iter_chunks(list(tfidf_check_fps), _SQLITE_IN_CHUNK_SIZE):
                    placeholders = ",".join(["?"] * len(chunk))
                    cursor = conn.execute(
                        f"SELECT DISTINCT filepath FROM tfidf_doc_terms WHERE base_dir = ? AND filepath IN ({placeholders})",
                        (base_dir, *chunk),
                    )
                    for (t_fp,) in cursor.fetchall():
                        norm_t_fp = t_fp.replace("\\", "/")
                        tfidf_state[base_dir][norm_t_fp] = ("existing", t_fp)

        for item in updates:
            item_type = item["type"]
            if item_type == "verified_target":
                base_dir, file_hash, raw_target_path = item["args"]
                raw_is_clear = raw_target_path is None or (
                    isinstance(raw_target_path, str)
                    and raw_target_path.strip().startswith("!")
                )
                target_path = _normalize_verified_target_folder(raw_target_path)
                filepaths = (
                    list(fps_by_hash[base_dir].get(file_hash, ()))
                    if file_hash is not None
                    else []
                )

                if raw_is_clear:
                    conn.execute(
                        "UPDATE documents SET user_verified_target_path = ?, user_verified_target_name = NULL WHERE base_dir = ? AND file_hash = ?",
                        (target_path, base_dir, file_hash),
                    )
                else:
                    conn.execute(
                        "UPDATE documents SET user_verified_target_path = ? WHERE base_dir = ? AND file_hash = ?",
                        (target_path, base_dir, file_hash),
                    )

                base_vt = doc_vt[base_dir]
                base_tfidf = tfidf_state[base_dir]
                base_remove = db_tfidf_to_remove[base_dir]
                for fp in filepaths:
                    base_vt[fp] = target_path
                    if target_path:
                        if fp not in base_tfidf:
                            counts = precomputed_updates_map.get((base_dir, fp))
                            if counts is None:
                                counts = self._compute_tfidf_from_db_row(
                                    conn, base_dir, fp
                                )
                            if counts is not None:
                                base_tfidf[fp] = ("new", counts)
                                dirty_matrix_base_dirs.add(base_dir)
                    else:
                        if fp in base_tfidf:
                            prev_state = base_tfidf.pop(fp)
                            if prev_state[0] == "existing":
                                base_remove.add(prev_state[1])
                            dirty_matrix_base_dirs.add(base_dir)

            elif item_type == "document_path":
                base_dir, old_filepath, new_filepath = item["args"]
                clear_vt = bool(item.get("clear_verified_target", False))
                old_filepath = old_filepath.replace("\\", "/")
                new_filepath = new_filepath.replace("\\", "/")
                ephem_hash = self._pop_ephemeral_bypass_hash(base_dir, old_filepath)
                new_dir = (
                    None
                    if clear_vt
                    else _normalize_verified_target_folder(
                        os.path.dirname(new_filepath)
                    )
                )

                base_vt = doc_vt[base_dir]
                base_hash = doc_hash[base_dir]
                base_raw = raw_fp_in_db[base_dir]
                base_by_hash = fps_by_hash[base_dir]
                base_tfidf = tfidf_state[base_dir]
                base_remove = db_tfidf_to_remove[base_dir]

                if old_filepath not in base_vt:
                    where_clause, fp_params = _filepath_where_clause(old_filepath)
                    bs_row = conn.execute(
                        f"SELECT filepath, file_hash, user_verified_target_path FROM documents WHERE {where_clause} LIMIT 1",
                        (base_dir, *fp_params),
                    ).fetchone()
                    if bs_row is not None:
                        bs_raw_fp, bs_hash, bs_vt = bs_row
                        base_vt[old_filepath] = bs_vt
                        base_hash[old_filepath] = bs_hash
                        base_raw[old_filepath] = bs_raw_fp
                        if bs_hash is not None:
                            base_by_hash[bs_hash].add(old_filepath)
                        if old_filepath not in base_tfidf:
                            t_row = conn.execute(
                                "SELECT filepath FROM tfidf_doc_terms WHERE base_dir = ? AND (filepath = ? OR filepath = ?) LIMIT 1",
                                (base_dir, old_filepath, bs_raw_fp),
                            ).fetchone()
                            if t_row is not None:
                                base_tfidf[old_filepath] = ("existing", t_row[0])

                has_source = old_filepath in base_vt

                # Set-based stale destination drop: only drop destination if source exists
                if (
                    new_filepath != old_filepath
                    and has_source
                    and new_filepath in base_vt
                ):
                    if new_filepath in base_tfidf:
                        stale_state = base_tfidf.pop(new_filepath)
                        if stale_state[0] == "existing":
                            base_remove.add(stale_state[1])
                        dirty_matrix_base_dirs.add(base_dir)
                    conn.execute(
                        "DELETE FROM documents WHERE base_dir = ? AND filepath = ?",
                        (base_dir, new_filepath),
                    )
                    base_vt.pop(new_filepath, None)
                    stale_hash = base_hash.pop(new_filepath, None)
                    base_raw.pop(new_filepath, None)
                    if stale_hash is not None:
                        base_by_hash[stale_hash].discard(new_filepath)

                updated_rows = 0
                if has_source:
                    src_raw_fp = base_raw.get(old_filepath, old_filepath)
                    if src_raw_fp == old_filepath:
                        upd_cur = conn.execute(
                            """
                            UPDATE documents
                            SET filepath = ?,
                                user_verified_target_path = CASE
                                    WHEN user_verified_target_path LIKE '!%' THEN user_verified_target_path
                                    ELSE ?
                                END,
                                user_verified_target_name = NULL
                            WHERE base_dir = ? AND filepath = ?
                            """,
                            (new_filepath, new_dir, base_dir, old_filepath),
                        )
                        updated_rows = upd_cur.rowcount
                    if updated_rows == 0 and "/" in old_filepath:
                        upd_cur2 = conn.execute(
                            """
                            UPDATE documents
                            SET filepath = ?,
                                user_verified_target_path = CASE
                                    WHEN user_verified_target_path LIKE '!%' THEN user_verified_target_path
                                    ELSE ?
                                END,
                                user_verified_target_name = NULL
                            WHERE base_dir = ? AND filepath = ?
                            """,
                            (
                                new_filepath,
                                new_dir,
                                base_dir,
                                old_filepath.replace("/", "\\"),
                            ),
                        )
                        updated_rows = upd_cur2.rowcount

                if updated_rows > 0:
                    prev_vt = base_vt.pop(old_filepath, None)
                    prev_hash = base_hash.pop(old_filepath, None)
                    base_raw.pop(old_filepath, None)
                    if prev_hash is not None:
                        base_by_hash[prev_hash].discard(old_filepath)
                        base_by_hash[prev_hash].add(new_filepath)
                    eff_vt = (
                        prev_vt
                        if isinstance(prev_vt, str) and prev_vt.startswith("!")
                        else new_dir
                    )
                    base_vt[new_filepath] = eff_vt
                    base_hash[new_filepath] = prev_hash
                    base_raw[new_filepath] = new_filepath
                else:
                    if new_dir and base_dir and new_filepath:
                        f_hash: str | None = (
                            item.get("file_hash")
                            or ephem_hash
                            or precomputed_hashes_map.get((base_dir, new_filepath))
                            or None
                        )
                        if not f_hash:
                            disk_dst = os.path.join(base_dir, new_filepath)
                            if os.path.isfile(disk_dst):
                                from app.core.resilient_file_ops import (
                                    resilient_file_hash,
                                )

                                with contextlib.suppress(OSError, ValueError):
                                    f_hash = resilient_file_hash(
                                        disk_dst, skip_media_tags=True
                                    )
                        ins_cur = conn.execute(
                            """
                            INSERT OR IGNORE INTO documents (
                                base_dir, filepath, file_hash, extracted_text, user_verified_target_path
                            )
                            VALUES (?, ?, ?, NULL, ?)
                            """,
                            (base_dir, new_filepath, f_hash, new_dir),
                        )
                        if ins_cur.rowcount > 0:
                            base_vt[new_filepath] = new_dir
                            base_hash[new_filepath] = f_hash
                            base_raw[new_filepath] = new_filepath
                            if f_hash is not None:
                                base_by_hash[f_hash].add(new_filepath)
                    eff_vt = base_vt.get(new_filepath, new_dir)

                eff_positive_dir = (
                    None
                    if isinstance(eff_vt, str) and eff_vt.startswith("!")
                    else new_dir
                )
                was_in = old_filepath in base_tfidf
                if was_in:
                    if not eff_positive_dir or not self._is_tfidf_eligible_extension(
                        new_filepath
                    ):
                        still_eligible = False
                    elif self._is_tfidf_eligible_extension(old_filepath):
                        still_eligible = True
                    else:
                        row = conn.execute(
                            "SELECT extracted_text FROM documents WHERE base_dir = ? AND filepath = ?",
                            (base_dir, new_filepath),
                        ).fetchone()
                        decrypted_text = (
                            self._decrypt_text_safe(row[0]) if row and row[0] else None
                        )
                        still_eligible = self._is_tfidf_eligible(
                            new_filepath, decrypted_text
                        )
                    prev_state = base_tfidf.pop(old_filepath)
                    if still_eligible:
                        prev_dst = base_tfidf.get(new_filepath)
                        if prev_dst is not None and prev_dst[0] == "existing":
                            base_remove.add(prev_dst[1])
                        base_tfidf[new_filepath] = prev_state
                        dirty_matrix_base_dirs.add(base_dir)
                    else:
                        if prev_state[0] == "existing":
                            base_remove.add(prev_state[1])
                        dirty_matrix_base_dirs.add(base_dir)
                else:
                    if eff_positive_dir:
                        counts = precomputed_updates_map.get((base_dir, new_filepath))
                        if counts is None:
                            counts = self._compute_tfidf_from_db_row(
                                conn, base_dir, new_filepath
                            )
                        if counts is not None:
                            prev_dst = base_tfidf.get(new_filepath)
                            if prev_dst is not None and prev_dst[0] == "existing":
                                base_remove.add(prev_dst[1])
                            base_tfidf[new_filepath] = ("new", counts)
                            dirty_matrix_base_dirs.add(base_dir)

            elif item_type == "document_delete":
                base_dir, del_filepath = item["args"]
                del_filepath = del_filepath.replace("\\", "/")
                self._pop_ephemeral_bypass_hash(base_dir, del_filepath)

                base_vt = doc_vt[base_dir]
                base_hash = doc_hash[base_dir]
                base_raw = raw_fp_in_db[base_dir]
                base_by_hash = fps_by_hash[base_dir]
                base_tfidf = tfidf_state[base_dir]
                base_remove = db_tfidf_to_remove[base_dir]

                if del_filepath in base_tfidf:
                    prev_state = base_tfidf.pop(del_filepath)
                    if prev_state[0] == "existing":
                        base_remove.add(prev_state[1])
                dirty_matrix_base_dirs.add(base_dir)

                where_clause, fp_params = _filepath_where_clause(del_filepath)
                conn.execute(
                    f"DELETE FROM documents WHERE {where_clause}",
                    (base_dir, *fp_params),
                )
                base_vt.pop(del_filepath, None)
                del_hash = base_hash.pop(del_filepath, None)
                base_raw.pop(del_filepath, None)
                if del_hash is not None:
                    base_by_hash[del_hash].discard(del_filepath)

        for base_dir in all_base_dirs:
            self._flush_batch_tfidf_updates_on_conn(
                conn,
                base_dir,
                tfidf_state[base_dir],
                db_tfidf_to_remove[base_dir],
            )

        for base_dir in dirty_matrix_base_dirs:
            self._invalidate_tfidf_matrix_cache_conn(conn, base_dir)

    def execute_batch_updates(
        self,
        updates,
        *,
        extra_conn_ops: Callable[[Any], None] | None = None,
    ):
        """Execute all collected database updates in a single unified database transaction."""
        if not updates and extra_conn_ops is None:
            return

        precomputed_updates_map: dict[tuple[str, str], dict[str, int]] = {}
        precomputed_hashes_map: dict[tuple[str, str], str] = {}
        if updates:
            vt_hashes_by_base: dict[str, set[str]] = defaultdict(set)
            dp_moves_by_base: dict[str, list[tuple[str, str]]] = defaultdict(list)
            dp_hash_candidates_by_base: dict[str, list[tuple[str, str]]] = defaultdict(
                list
            )
            origin_fp_by_base: dict[str, dict[str, str]] = defaultdict(dict)
            prior_targets_by_base: dict[str, set[str]] = defaultdict(set)

            for item in updates:
                item_type = item["type"]
                if item_type == "verified_target":
                    base_dir, file_hash, target_path = item["args"]
                    if file_hash is not None and _normalize_verified_target_folder(
                        target_path
                    ):
                        vt_hashes_by_base[base_dir].add(file_hash)
                elif item_type == "document_path":
                    base_dir, old_filepath, new_filepath = item["args"]
                    clear_vt = bool(item.get("clear_verified_target", False))
                    old_fp = old_filepath.replace("\\", "/")
                    new_fp = new_filepath.replace("\\", "/")
                    origin_map = origin_fp_by_base[base_dir]
                    src_origin = origin_map.get(old_fp, old_fp)
                    origin_map[new_fp] = src_origin
                    new_dir = (
                        None
                        if clear_vt
                        else _normalize_verified_target_folder(os.path.dirname(new_fp))
                    )
                    if new_dir and self._is_tfidf_eligible_extension(new_fp):
                        dp_moves_by_base[base_dir].append((src_origin, new_fp))
                    prior_targets = prior_targets_by_base[base_dir]
                    if (
                        new_dir
                        and not clear_vt
                        and base_dir
                        and new_fp
                        and not item.get("file_hash")
                        and old_fp not in prior_targets
                        and not self._peek_ephemeral_bypass_hash(base_dir, old_fp)
                    ):
                        dp_hash_candidates_by_base[base_dir].append(
                            (src_origin, new_fp)
                        )
                    if new_dir and base_dir and new_fp:
                        prior_targets.add(new_fp)
                elif item_type == "document_delete":
                    base_dir, del_filepath = item["args"]
                    del_fp = del_filepath.replace("\\", "/")
                    prior_targets_by_base[base_dir].discard(del_fp)
                    origin_fp_by_base[base_dir].pop(del_fp, None)

            precompute_bases = (
                set(vt_hashes_by_base.keys())
                | set(dp_moves_by_base.keys())
                | set(dp_hash_candidates_by_base.keys())
            )
            conn_read = None
            _unset = object()

            for base_dir in precompute_bases:
                cached_text_by_fp: dict[str, str | None] = {}
                with self._cache_lock:
                    if (
                        self._cached_base_dir == base_dir
                        and self._cached_documents is not None
                    ):
                        if hasattr(self._cached_documents, "get") and not isinstance(
                            self._cached_documents, list
                        ):
                            for k, cached_row in self._cached_documents.items():
                                cached_text_by_fp[k.replace("\\", "/")] = cached_row[1]
                        elif isinstance(self._cached_documents, list):
                            for cached_row in self._cached_documents:
                                cached_text_by_fp[cached_row[0].replace("\\", "/")] = (
                                    cached_row[1]
                                )

                enc_text_by_fp: dict[str, Any] = {}
                fps_by_hash: dict[str, list[str]] = defaultdict(list)

                hashes = vt_hashes_by_base.get(base_dir)
                if hashes:
                    try:
                        if conn_read is None:
                            conn_read = get_db_connection(self.db_path)
                        for chunk in _iter_chunks(list(hashes), _SQLITE_IN_CHUNK_SIZE):
                            placeholders = ",".join(["?"] * len(chunk))
                            cursor = conn_read.execute(
                                f"SELECT filepath, file_hash, extracted_text FROM documents WHERE base_dir = ? AND file_hash IN ({placeholders})",
                                (base_dir, *chunk),
                            )
                            for fp, f_hash, enc_text in cursor.fetchall():
                                norm_fp = fp.replace("\\", "/")
                                enc_text_by_fp[norm_fp] = enc_text
                                fps_by_hash[f_hash].append(norm_fp)
                    except (*DB_ERRORS, OSError, ValueError) as exc:
                        logging.debug(
                            "Failed to batch-load document text by hash for %s: %s",
                            base_dir,
                            exc,
                        )

                dp_moves = dp_moves_by_base.get(base_dir, ())
                if dp_moves:
                    missing_src_fps = list(
                        {
                            src_fp
                            for src_fp, _ in dp_moves
                            if src_fp not in enc_text_by_fp
                            and src_fp not in cached_text_by_fp
                        }
                    )
                    if missing_src_fps:
                        try:
                            if conn_read is None:
                                conn_read = get_db_connection(self.db_path)
                            for chunk in _iter_chunks(
                                missing_src_fps, _SQLITE_IN_CHUNK_SIZE
                            ):
                                placeholders = ",".join(["?"] * len(chunk))
                                cursor = conn_read.execute(
                                    f"SELECT filepath, extracted_text FROM documents WHERE base_dir = ? AND filepath IN ({placeholders})",
                                    (base_dir, *chunk),
                                )
                                for fp, enc_text in cursor.fetchall():
                                    enc_text_by_fp[fp.replace("\\", "/")] = enc_text
                        except (*DB_ERRORS, OSError, ValueError) as exc:
                            logging.debug(
                                "Failed to batch-load document text for moved paths in %s: %s",
                                base_dir,
                                exc,
                            )

                tf_by_src: dict[str, Any] = {}

                def _get_tf(src_fp: str, target_fp: str) -> dict[str, int] | None:
                    if not self._is_tfidf_eligible_extension(target_fp):
                        return None
                    cached_tf = tf_by_src.get(src_fp, _unset)
                    if cached_tf is not _unset:
                        return cached_tf
                    dec_text: str | None = None
                    if src_fp in cached_text_by_fp:
                        dec_text = cached_text_by_fp[src_fp]
                    else:
                        dec_text = self._decrypt_text_safe(enc_text_by_fp.get(src_fp))
                    if dec_text and not dec_text.startswith("[STATUS:"):
                        counts = self.compute_term_frequencies(dec_text)
                    else:
                        counts = None
                    tf_by_src[src_fp] = counts
                    return counts

                for f_hash in hashes or ():
                    for fp in fps_by_hash.get(f_hash, ()):
                        counts = _get_tf(fp, fp)
                        if counts is not None:
                            precomputed_updates_map[(base_dir, fp)] = counts

                for src_fp, new_fp in dp_moves:
                    counts = _get_tf(src_fp, new_fp)
                    if counts is not None:
                        precomputed_updates_map[(base_dir, new_fp)] = counts

                hash_candidates = dp_hash_candidates_by_base.get(base_dir, ())
                if hash_candidates:
                    unresolved_src_fps = {
                        src_fp
                        for src_fp, _ in hash_candidates
                        if src_fp not in cached_text_by_fp
                        and src_fp not in enc_text_by_fp
                    }
                    existing_src_fps: set[str] = set()
                    if unresolved_src_fps:
                        query_paths: list[str] = []
                        for fp in unresolved_src_fps:
                            query_paths.append(fp)
                            if "/" in fp:
                                query_paths.append(fp.replace("/", "\\"))
                        with contextlib.suppress(*DB_ERRORS, OSError, ValueError):
                            if conn_read is None:
                                conn_read = get_db_connection(self.db_path)
                            for chunk in _iter_chunks(
                                query_paths, _SQLITE_IN_CHUNK_SIZE
                            ):
                                placeholders = ",".join(["?"] * len(chunk))
                                cursor = conn_read.execute(
                                    f"SELECT filepath FROM documents WHERE base_dir = ? AND filepath IN ({placeholders})",
                                    (base_dir, *chunk),
                                )
                                for (fp,) in cursor.fetchall():
                                    existing_src_fps.add(fp.replace("\\", "/"))

                    for src_fp, new_fp in hash_candidates:
                        if (
                            src_fp in cached_text_by_fp
                            or src_fp in enc_text_by_fp
                            or src_fp in existing_src_fps
                        ):
                            continue
                        key = (base_dir, new_fp)
                        if key in precomputed_hashes_map:
                            continue
                        disk_dst = os.path.join(base_dir, new_fp)
                        if os.path.isfile(disk_dst):
                            from app.core.resilient_file_ops import (
                                resilient_file_hash,
                            )

                            with contextlib.suppress(OSError, ValueError):
                                precomputed_hashes_map[key] = resilient_file_hash(
                                    disk_dst, skip_media_tags=True
                                )

        def _write():
            conn = get_db_connection(self.db_path)
            with conn:
                if extra_conn_ops is not None:
                    extra_conn_ops(conn)
                if updates:
                    self._apply_batch_updates_on_conn(
                        conn,
                        updates,
                        precomputed_updates_map,
                        precomputed_hashes_map,
                    )
            if updates:
                self.invalidate_cache()

        self.worker.execute_write(_write)

    def clear(self, base_dir=None):
        """Clear documents from the database. If base_dir is provided, only clear those."""
        with self._ephemeral_lock:
            if base_dir:
                self._ephemeral_bypassed.pop(self._norm_ephemeral_root(base_dir), None)
            else:
                self._ephemeral_bypassed.clear()
        self.invalidate_cache()

        def _write():
            conn = get_db_connection(self.db_path)
            with conn:
                if base_dir:
                    conn.execute(
                        "DELETE FROM documents WHERE base_dir = ?", (base_dir,)
                    )
                    conn.execute(
                        "DELETE FROM tfidf_vocab WHERE base_dir = ?", (base_dir,)
                    )
                    conn.execute(
                        "DELETE FROM tfidf_doc_terms WHERE base_dir = ?", (base_dir,)
                    )
                    conn.execute(
                        "DELETE FROM tfidf_matrix_cache WHERE base_dir = ?", (base_dir,)
                    )
                    self.matrix_lru_cache.invalidate(base_dir)
                else:
                    conn.execute("DELETE FROM documents")
                    conn.execute("DELETE FROM tfidf_vocab")
                    conn.execute("DELETE FROM tfidf_doc_terms")
                    conn.execute("DELETE FROM tfidf_matrix_cache")
                    self.matrix_lru_cache.invalidate(None)
            self.invalidate_cache()

        self.worker.execute_write(_write)

    def get_tfidf_stats(self, base_dir: str, exclude_sensitive: bool = False):
        """Retrieve total document count, vocabulary and document-term frequencies for TF-IDF calculations."""
        return self._get_tfidf_stats_selective(
            base_dir,
            include_doc_terms=True,
            include_metadata=True,
            exclude_sensitive=exclude_sensitive,
        )

    def _get_tfidf_stats_selective(
        self,
        base_dir: str,
        *,
        include_doc_terms: bool = True,
        include_metadata: bool = True,
        exclude_sensitive: bool = False,
    ):
        """Retrieve TF-IDF statistics while optionally skipping doc-term or metadata full scans."""
        excluded = (
            self.get_excluded_exemplar_filepaths(base_dir)
            if exclude_sensitive
            else set()
        )
        has_excluded = bool(excluded)
        norm_base = base_dir.replace("\\", "/").rstrip("/") if has_excluded else ""
        exclusion_sql = (
            " AND REPLACE(filepath, '\\', '/') NOT IN "
            "(SELECT filepath FROM temp._excluded_exemplar_paths)"
            " AND (? || '/' || LTRIM(REPLACE(filepath, '\\', '/'), '/')) NOT IN "
            "(SELECT filepath FROM temp._excluded_exemplar_paths)"
            if has_excluded
            else ""
        )
        base_params: tuple[str, ...] = (
            (base_dir, norm_base) if has_excluded else (base_dir,)
        )
        conn = get_db_connection(self.db_path)
        with conn:
            if has_excluded:
                conn.execute(
                    "CREATE TEMP TABLE IF NOT EXISTS _excluded_exemplar_paths "
                    "(filepath TEXT PRIMARY KEY)"
                )
                conn.execute("DELETE FROM temp._excluded_exemplar_paths")
                conn.executemany(
                    "INSERT OR IGNORE INTO temp._excluded_exemplar_paths (filepath) VALUES (?)",
                    [(p,) for p in excluded],
                )
            try:
                cursor = conn.execute(
                    f"SELECT COUNT(DISTINCT filepath) FROM tfidf_doc_terms WHERE base_dir = ?{exclusion_sql}",
                    base_params,
                )
                N = cursor.fetchone()[0] or 0

                if N == 0:
                    return 0, [], [], {}

                if exclude_sensitive:
                    cursor = conn.execute(
                        f"""
                        SELECT term, COUNT(DISTINCT filepath) as df
                        FROM tfidf_doc_terms
                        WHERE base_dir = ?{exclusion_sql}
                        GROUP BY term
                        ORDER BY SUM(tf) DESC
                        LIMIT 1000
                        """,
                        base_params,
                    )
                else:
                    cursor = conn.execute(
                        """
                        SELECT t.term, v.df FROM (
                            SELECT term, SUM(tf) as total_tf FROM tfidf_doc_terms WHERE base_dir = ? GROUP BY term
                        ) t INNER JOIN tfidf_vocab v ON t.term = v.term WHERE v.base_dir = ? ORDER BY t.total_tf DESC LIMIT 1000
                        """,
                        (base_dir, base_dir),
                    )
                top_terms = cursor.fetchall()

                if include_doc_terms:
                    cursor = conn.execute(
                        f"SELECT filepath, term, tf FROM tfidf_doc_terms WHERE base_dir = ?{exclusion_sql}",
                        base_params,
                    )
                    doc_terms = cursor.fetchall()
                else:
                    doc_terms = []

                if include_metadata:
                    cursor = conn.execute(
                        f"SELECT filepath, user_verified_target_path FROM documents WHERE base_dir = ? AND user_verified_target_path IS NOT NULL AND user_verified_target_path != ''{exclusion_sql}",
                        base_params,
                    )
                    doc_metadata = {
                        row[0].replace("\\", "/"): row[1] for row in cursor.fetchall()
                    }
                else:
                    doc_metadata = {}

                return N, top_terms, doc_terms, doc_metadata
            finally:
                if has_excluded:
                    conn.execute("DELETE FROM temp._excluded_exemplar_paths")

    def get_tfidf_matrix_cache(self, base_dir: str, exclude_sensitive: bool = True):
        """Retrieve pre-computed sensitive-free TF-IDF term weights from the LRU cache or cache table in under 5ms."""
        if not base_dir or not exclude_sensitive:
            return []
        cached = self.matrix_lru_cache.get(base_dir)
        if cached is not None:
            return cached

        conn = get_db_connection(self.db_path)
        with conn:
            cursor = conn.execute(
                "SELECT filepath, term, weight FROM tfidf_matrix_cache WHERE base_dir = ?",
                (base_dir,),
            )
            rows = cursor.fetchall()
            if rows:
                excluded = self._get_excluded_exemplar_filepaths_conn(conn, base_dir)
                if excluded:
                    norm_base = base_dir.replace("\\", "/").rstrip("/")
                    if any(
                        _is_exemplar_path_excluded(row[0], norm_base, excluded)
                        for row in rows
                    ):
                        return []
                self.matrix_lru_cache.put(base_dir, rows)
            return rows

    def update_tfidf_matrix_cache(self, base_dir: str):
        """Recompute and refresh pre-computed TF-IDF matrix weights for a workspace base directory."""

        def _write():
            conn = get_db_connection(self.db_path)
            with conn:
                self._update_tfidf_matrix_cache_conn(conn, base_dir)

        self.worker.execute_write(_write)

    @staticmethod
    def _resolve_conn_db_path(conn: Any) -> str | None:
        """Return the main SQLite file path for ``conn``, or None for in-memory connections."""
        try:
            for row in conn.execute("PRAGMA database_list").fetchall():
                if len(row) >= 3 and row[1] == "main" and row[2]:
                    return str(row[2])
        except DB_ERRORS:
            return None
        return None

    @classmethod
    def _invalidate_matrix_lru_for_db_path(
        cls,
        db_path: str | None,
        base_dirs: Iterable[str] | None = None,
        *,
        abs_filepath: str | None = None,
    ) -> None:
        """Invalidate ``matrix_lru_cache`` on active Database instances matching ``db_path``."""
        norm_db_path = (
            os.path.normcase(os.path.abspath(str(db_path)))
            if db_path and str(db_path) != ":memory:"
            else None
        )
        norm_abs = abs_filepath.replace("\\", "/") if abs_filepath else None
        norm_targets = (
            {str(bd).replace("\\", "/").rstrip("/") for bd in base_dirs if bd}
            if base_dirs is not None
            else None
        )
        for instance in list(cls._active_instances):
            inst_path = getattr(instance, "db_path", None)
            if norm_db_path is not None:
                if not inst_path or str(inst_path) == ":memory:":
                    continue
                if os.path.normcase(os.path.abspath(str(inst_path))) != norm_db_path:
                    continue
            lru = getattr(instance, "matrix_lru_cache", None)
            if lru is None:
                continue
            if base_dirs is None and norm_abs is None:
                lru.invalidate(None)
                continue
            if base_dirs is not None:
                for bd in base_dirs:
                    if bd:
                        lru.invalidate(bd)
            with lru._lock:
                cached_keys = list(lru._cache.keys())
            for key in cached_keys:
                norm_key = str(key).replace("\\", "/").rstrip("/")
                if norm_targets is not None and norm_key in norm_targets:
                    lru.invalidate(key)
                    continue
                if (
                    norm_abs is not None
                    and norm_key
                    and (norm_abs == norm_key or norm_abs.startswith(f"{norm_key}/"))
                ):
                    lru.invalidate(key)

    @classmethod
    def _invalidate_tfidf_matrix_cache_for_base_dirs_conn(
        cls,
        conn: Any,
        base_dirs: Iterable[str],
        *,
        db_path: str | None = None,
    ) -> None:
        """Delete ``tfidf_matrix_cache`` rows and clear ``matrix_lru_cache`` for ``base_dirs``."""
        cleaned = [str(bd) for bd in base_dirs if bd]
        if not cleaned:
            return
        resolved_db_path = db_path or cls._resolve_conn_db_path(conn)
        try:
            for bd in dict.fromkeys(cleaned):
                norm_bd = bd.replace("\\", "/").rstrip("/")
                conn.execute(
                    """
                    DELETE FROM tfidf_matrix_cache
                    WHERE base_dir = ?
                       OR RTRIM(REPLACE(base_dir, '\\', '/'), '/') = ?
                    """,
                    (bd, norm_bd),
                )
        except DB_ERRORS as exc:
            if "no such table" not in str(exc).lower():
                raise
        cls._invalidate_matrix_lru_for_db_path(resolved_db_path, cleaned)

    @classmethod
    def _invalidate_tfidf_matrix_cache_for_filepath_conn(
        cls,
        conn: Any,
        db_path: str | None,
        abs_path: str,
    ) -> None:
        """Invalidate ``tfidf_matrix_cache`` and ``matrix_lru_cache`` for workspaces containing ``abs_path``."""
        if not abs_path:
            return
        norm_abs = abs_path.replace("\\", "/")
        affected_base_dirs: list[str] = []
        if table_columns(conn, "tfidf_matrix_cache"):
            rows = conn.execute(
                "SELECT DISTINCT base_dir FROM tfidf_matrix_cache"
            ).fetchall()
            for (bd,) in rows:
                if not bd:
                    continue
                norm_bd = str(bd).replace("\\", "/").rstrip("/")
                if norm_bd and (
                    norm_abs == norm_bd or norm_abs.startswith(f"{norm_bd}/")
                ):
                    affected_base_dirs.append(str(bd))
            for bd in affected_base_dirs:
                conn.execute(
                    "DELETE FROM tfidf_matrix_cache WHERE base_dir = ?",
                    (bd,),
                )
        resolved_db_path = db_path or cls._resolve_conn_db_path(conn)
        cls._invalidate_matrix_lru_for_db_path(
            resolved_db_path,
            affected_base_dirs or None,
            abs_filepath=norm_abs,
        )

    def _invalidate_tfidf_matrix_cache_conn(self, conn, base_dir: str):
        if not base_dir:
            return
        self.matrix_lru_cache.invalidate(base_dir)
        self._invalidate_tfidf_matrix_cache_for_base_dirs_conn(
            conn, (base_dir,), db_path=self.db_path
        )

    @classmethod
    def _clear_corrupted_vectors_for_db_path(
        cls,
        db_path: str | None,
        base_dir: str | None = None,
        filepaths: Iterable[str] | None = None,
        *,
        abs_filepath: str | None = None,
    ) -> None:
        """Clear in-memory corrupted-vector tracking on active Database instances matching ``db_path``."""
        norm_db_path = (
            os.path.normcase(os.path.abspath(str(db_path)))
            if db_path and str(db_path) != ":memory:"
            else None
        )
        norm_base = str(base_dir).replace("\\", "/").rstrip("/") if base_dir else ""
        norm_abs = abs_filepath.replace("\\", "/") if abs_filepath else None
        excluded_targets: set[str] = set()
        if filepaths is not None:
            prefix = f"{norm_base}/" if norm_base else ""
            for fp in filepaths:
                if not fp:
                    continue
                norm_fp = str(fp).replace("\\", "/")
                excluded_targets.add(norm_fp)
                if prefix and norm_fp.startswith(prefix):
                    excluded_targets.add(norm_fp[len(prefix) :])
                elif prefix and not norm_fp.startswith("/"):
                    excluded_targets.add(f"{prefix}{norm_fp}")
        if norm_abs:
            excluded_targets.add(norm_abs)
            if norm_base and norm_abs.startswith(f"{norm_base}/"):
                excluded_targets.add(norm_abs[len(norm_base) + 1 :])

        if not excluded_targets:
            return

        for instance in list(cls._active_instances):
            inst_path = getattr(instance, "db_path", None)
            if norm_db_path is not None:
                if not inst_path or str(inst_path) == ":memory:":
                    continue
                if os.path.normcase(os.path.abspath(str(inst_path))) != norm_db_path:
                    continue
            lock = getattr(instance, "_corrupted_vectors_lock", None)
            corrupted = getattr(instance, "corrupted_vectors", None)
            if lock is None or corrupted is None:
                continue
            with lock:
                remaining = set()
                for b_dir, fp in instance.corrupted_vectors:
                    inst_norm_base = str(b_dir).replace("\\", "/").rstrip("/")
                    if norm_base and inst_norm_base.lower() == norm_base.lower():
                        if _is_exemplar_path_excluded(
                            str(fp), inst_norm_base, excluded_targets
                        ):
                            continue
                    elif norm_abs is not None:
                        if _is_exemplar_path_excluded(
                            str(fp), inst_norm_base, {norm_abs}
                        ):
                            continue
                    remaining.add((b_dir, fp))
                instance.corrupted_vectors = remaining

    @classmethod
    def _evict_document_vectors_for_base_dir_paths_conn(
        cls,
        conn: Any,
        base_dir: str,
        filepaths: Iterable[str],
        *,
        db_path: str | None = None,
    ) -> int:
        """Delete ``document_vectors`` rows for ``filepaths`` under ``base_dir`` inside an active transaction."""
        cleaned_fps = [str(fp) for fp in filepaths if fp]
        if not base_dir or not cleaned_fps:
            return 0
        norm_base = str(base_dir).replace("\\", "/").rstrip("/")
        prefix = f"{norm_base}/" if norm_base else ""
        excluded_paths: set[str] = set()
        for fp in cleaned_fps:
            norm_fp = fp.replace("\\", "/")
            excluded_paths.add(norm_fp)
            if prefix and norm_fp.startswith(prefix):
                excluded_paths.add(norm_fp[len(prefix) :])
            elif prefix and not norm_fp.startswith("/"):
                excluded_paths.add(f"{prefix}{norm_fp}")

        deleted = 0
        resolved_db_path = db_path or cls._resolve_conn_db_path(conn)
        try:
            if table_columns(conn, "document_vectors"):
                matching_base_dirs = [
                    row[0]
                    for row in conn.execute(
                        """
                        SELECT DISTINCT base_dir
                        FROM document_vectors
                        WHERE base_dir = ?
                           OR RTRIM(REPLACE(base_dir, '\\', '/'), '/') = ?
                        """,
                        (base_dir, norm_base),
                    ).fetchall()
                    if row[0] is not None
                ]
                excluded_list = sorted(excluded_paths)
                chunk_size = max(1, _SQLITE_IN_CHUNK_SIZE // 2)
                for stored_bd in matching_base_dirs:
                    stored_norm_base = str(stored_bd).replace("\\", "/").rstrip("/")
                    for idx in range(0, len(excluded_list), chunk_size):
                        chunk = excluded_list[idx : idx + chunk_size]
                        placeholders = ",".join("?" for _ in chunk)
                        cursor = conn.execute(
                            f"""
                            DELETE FROM document_vectors
                            WHERE base_dir = ?
                              AND (
                                  REPLACE(filepath, '\\', '/') IN ({placeholders})
                                  OR (
                                      ? != ''
                                      AND (? || '/' || LTRIM(REPLACE(filepath, '\\', '/'), '/')) IN ({placeholders})
                                  )
                              )
                            """,
                            (
                                stored_bd,
                                *chunk,
                                stored_norm_base,
                                stored_norm_base,
                                *chunk,
                            ),
                        )
                        if cursor.rowcount and cursor.rowcount > 0:
                            deleted += cursor.rowcount
        except DB_ERRORS as exc:
            if "no such table" not in str(exc).lower():
                raise
        cls._clear_corrupted_vectors_for_db_path(
            resolved_db_path, base_dir=base_dir, filepaths=excluded_paths
        )
        return deleted

    @classmethod
    def _evict_document_vectors_for_filepath_conn(
        cls,
        conn: Any,
        db_path: str | None,
        abs_path: str,
    ) -> int:
        """Delete ``document_vectors`` rows matching ``abs_path`` across workspaces inside an active transaction."""
        if not abs_path:
            return 0
        norm_abs = str(abs_path).replace("\\", "/")
        deleted = 0
        resolved_db_path = db_path or cls._resolve_conn_db_path(conn)
        try:
            if table_columns(conn, "document_vectors"):
                rows = conn.execute(
                    "SELECT DISTINCT base_dir FROM document_vectors"
                ).fetchall()
                for (bd,) in rows:
                    if bd is None:
                        continue
                    norm_bd = str(bd).replace("\\", "/").rstrip("/")
                    cursor = conn.execute(
                        """
                        DELETE FROM document_vectors
                        WHERE base_dir = ?
                          AND (
                              REPLACE(filepath, '\\', '/') = ?
                              OR (
                                  ? != ''
                                  AND (? || '/' || LTRIM(REPLACE(filepath, '\\', '/'), '/')) = ?
                              )
                          )
                        """,
                        (bd, norm_abs, norm_bd, norm_bd, norm_abs),
                    )
                    if cursor.rowcount and cursor.rowcount > 0:
                        deleted += cursor.rowcount
        except DB_ERRORS as exc:
            if "no such table" not in str(exc).lower():
                raise
        cls._clear_corrupted_vectors_for_db_path(
            resolved_db_path, abs_filepath=norm_abs
        )
        return deleted

    def _update_tfidf_matrix_cache_conn(self, conn, base_dir: str):
        if not base_dir:
            return
        import math

        excluded = self._get_excluded_exemplar_filepaths_conn(conn, base_dir)
        has_excluded = bool(excluded)
        norm_base = base_dir.replace("\\", "/").rstrip("/") if has_excluded else ""
        exclusion_sql = (
            " AND REPLACE(filepath, '\\', '/') NOT IN "
            "(SELECT filepath FROM temp._excluded_exemplar_paths)"
            " AND (? || '/' || LTRIM(REPLACE(filepath, '\\', '/'), '/')) NOT IN "
            "(SELECT filepath FROM temp._excluded_exemplar_paths)"
            if has_excluded
            else ""
        )
        base_params: tuple[str, ...] = (
            (base_dir, norm_base) if has_excluded else (base_dir,)
        )

        conn.execute("DELETE FROM tfidf_matrix_cache WHERE base_dir = ?", (base_dir,))
        self.matrix_lru_cache.invalidate(base_dir)

        if has_excluded:
            conn.execute(
                "CREATE TEMP TABLE IF NOT EXISTS _excluded_exemplar_paths "
                "(filepath TEXT PRIMARY KEY)"
            )
            conn.execute("DELETE FROM temp._excluded_exemplar_paths")
            conn.executemany(
                "INSERT OR IGNORE INTO temp._excluded_exemplar_paths (filepath) VALUES (?)",
                [(p,) for p in excluded],
            )
        try:
            cursor = conn.execute(
                f"SELECT COUNT(DISTINCT filepath) FROM tfidf_doc_terms WHERE base_dir = ?{exclusion_sql}",
                base_params,
            )
            N = cursor.fetchone()[0] or 0
            if N == 0:
                return

            cursor = conn.execute(
                f"""
                SELECT term, COUNT(DISTINCT filepath) as df
                FROM tfidf_doc_terms
                WHERE base_dir = ?{exclusion_sql}
                GROUP BY term
                ORDER BY SUM(tf) DESC
                LIMIT 1000
                """,
                base_params,
            )
            top_terms = cursor.fetchall()
            if not top_terms:
                return

            vocab_terms = {term for term, df in top_terms}
            idf_weights = {
                term: math.log((1 + N) / (1 + df)) + 1 for term, df in top_terms
            }

            cursor = conn.execute(
                f"SELECT filepath, term, tf FROM tfidf_doc_terms WHERE base_dir = ?{exclusion_sql}",
                base_params,
            )
            doc_terms = cursor.fetchall()
        finally:
            if has_excluded:
                conn.execute("DELETE FROM temp._excluded_exemplar_paths")

        cache_rows = []
        for filepath, term, tf in doc_terms:
            if term in vocab_terms:
                tf_weight = 1.0 + math.log(max(1, tf))
                weight = tf_weight * idf_weights[term]
                cache_rows.append((base_dir, filepath, term, weight))

        if cache_rows:
            conn.executemany(
                "INSERT OR REPLACE INTO tfidf_matrix_cache (base_dir, filepath, term, weight) VALUES (?, ?, ?, ?)",
                cache_rows,
            )
            formatted_rows = [(row[1], row[2], row[3]) for row in cache_rows]
            self.matrix_lru_cache.put(base_dir, formatted_rows)

    def get_model_metadata(self, key: str) -> str | None:
        """Get model metadata value for a given key."""
        conn = get_db_connection(self.db_path)
        with conn:
            cursor = conn.execute(
                "SELECT value FROM model_metadata WHERE key = ?", (key,)
            )
            row = cursor.fetchone()
            return row[0] if row else None

    def set_model_metadata(self, key: str, value: str):
        """Set model metadata value for a given key."""

        def _write():
            conn = get_db_connection(self.db_path)
            with conn:
                conn.execute(
                    """
                    INSERT INTO model_metadata (key, value)
                    VALUES (?, ?)
                    ON CONFLICT(key) DO UPDATE SET value = excluded.value
                    """,
                    (key, value),
                )

        self.worker.execute_write(_write)

    def track_corrupted_vector(self, base_dir: str, filepath: str):
        """Track document file paths whose vectors failed to decrypt or deserialize in-memory."""
        if not base_dir or not filepath:
            return
        base_dir = base_dir.replace("\\", "/")
        filepath = filepath.replace("\\", "/")
        with self._corrupted_vectors_lock:
            if len(self.corrupted_vectors) < 1000:
                self.corrupted_vectors.add((base_dir, filepath))

    def get_corrupted_vectors_by_base_dir(self, base_dir: str) -> list[str]:
        """Retrieve in-memory tracked corrupted document file paths for a given base directory."""
        if not base_dir:
            return []
        base_dir_norm = base_dir.replace("\\", "/")
        with self._corrupted_vectors_lock:
            return [
                filepath
                for b_dir, filepath in self.corrupted_vectors
                if b_dir.replace("\\", "/").lower() == base_dir_norm.lower()
            ]

    def clear_corrupted_vectors(self, base_dir: str, filepaths: list[str]):
        """Clear successfully reconstructed document file paths from the in-memory failure tracker."""
        if not base_dir or not filepaths:
            return
        base_dir_norm = base_dir.replace("\\", "/")
        filepaths_norm = {f.replace("\\", "/") for f in filepaths}
        with self._corrupted_vectors_lock:
            self.corrupted_vectors = {
                (b_dir, filepath)
                for b_dir, filepath in self.corrupted_vectors
                if not (
                    b_dir.replace("\\", "/").lower() == base_dir_norm.lower()
                    and filepath.replace("\\", "/") in filepaths_norm
                )
            }

    @staticmethod
    def _get_excluded_exemplar_filepaths_conn(conn: Any, base_dir: str) -> set[str]:
        """Return normalized filepaths excluded from historical exemplars using an active connection."""
        if not base_dir:
            return set()
        norm_base = base_dir.replace("\\", "/").rstrip("/")
        statuses_sql = ", ".join(f"'{s}'" for s in _ACTIVE_QUARANTINE_STATUSES)
        ratings_sql = ", ".join(f"'{r}'" for r in _SENSITIVE_EXEMPLAR_RATINGS)
        excluded: set[str] = set()
        qr_rows = conn.execute(
            f"""
            SELECT original_filepath
            FROM quarantine_records
            WHERE status IN ({statuses_sql})
              AND (
                  base_dir = ?
                  OR RTRIM(REPLACE(base_dir, '\\', '/'), '/') = ?
                  OR REPLACE(original_filepath, '\\', '/') LIKE ?
              )
            """,
            (base_dir, norm_base, f"{norm_base}/%"),
        ).fetchall()
        jev_rows = conn.execute(
            f"""
            SELECT file_path
            FROM jev_classification_cache
            WHERE UPPER(sensitivity_rating) IN ({ratings_sql})
            """,
        ).fetchall()

        prefix = f"{norm_base}/" if norm_base else ""
        for (raw_path,) in (*qr_rows, *jev_rows):
            if not raw_path:
                continue
            norm_path = raw_path.replace("\\", "/")
            excluded.add(norm_path)
            if prefix and norm_path.startswith(prefix):
                excluded.add(norm_path[len(prefix) :])
            elif prefix and not norm_path.startswith("/"):
                excluded.add(f"{prefix}{norm_path}")
        return excluded

    def get_excluded_exemplar_filepaths(self, base_dir: str) -> set[str]:
        """Return normalized filepaths excluded from historical exemplars for ``base_dir``."""
        if not base_dir:
            return set()
        conn = get_db_connection(self.db_path)
        with conn:
            return self._get_excluded_exemplar_filepaths_conn(conn, base_dir)

    def get_documents_by_filepaths(
        self, base_dir: str, filepaths: list[str], exclude_sensitive: bool = False
    ) -> list[tuple[str, str]]:
        """Retrieve filepath and decrypted text for specific files."""
        if not base_dir or not filepaths:
            return []

        excluded = (
            self.get_excluded_exemplar_filepaths(base_dir)
            if exclude_sensitive
            else set()
        )
        norm_base = base_dir.replace("\\", "/").rstrip("/") if excluded else ""

        query_fps: list[str] = []
        seen_fps: set[str] = set()
        for fp in filepaths:
            if not fp:
                continue
            if excluded and _is_exemplar_path_excluded(fp, norm_base, excluded):
                continue
            if fp not in seen_fps:
                seen_fps.add(fp)
                query_fps.append(fp)
            norm_fp = fp.replace("\\", "/")
            if norm_fp not in seen_fps:
                seen_fps.add(norm_fp)
                query_fps.append(norm_fp)

        if not query_fps:
            return []

        conn = get_db_connection(self.db_path)
        results: list[tuple[str, str]] = []
        with conn:
            # Process in small chunks to avoid sqlite query argument limits
            chunk_size = 50
            for i in range(0, len(query_fps), chunk_size):
                chunk = query_fps[i : i + chunk_size]
                placeholders = ",".join(["?"] * len(chunk))
                cursor = conn.execute(
                    f"""
                    SELECT filepath, extracted_text
                    FROM documents
                    WHERE base_dir = ? AND filepath IN ({placeholders})
                    """,
                    (base_dir, *chunk),
                )
                rows = cursor.fetchall()
                for filepath, enc_text in rows:
                    if enc_text:
                        try:
                            decrypted = self.crypto.decrypt_text(enc_text)
                            dec_text = decrypted if decrypted is not None else ""
                        except Exception:
                            logging.debug(
                                f"Failed to decrypt document text for {filepath}",
                                exc_info=True,
                            )
                            dec_text = ""
                    else:
                        dec_text = ""
                    results.append((filepath, dec_text))
        return results

    @staticmethod
    def _resolve_active_model_signature_conn(
        conn: Any, active_model_signature: str | None
    ) -> str | None:
        """Resolve explicit or stored active model signature on an open connection."""
        if active_model_signature is not None:
            return active_model_signature
        cursor = conn.execute(
            "SELECT value FROM model_metadata WHERE key = ?",
            ("active_model_signature",),
        )
        row = cursor.fetchone()
        return row[0] if row and row[0] else None

    def get_document_vector(
        self,
        base_dir: str,
        filepath: str,
        active_model_signature: str | None = None,
        exclude_sensitive: bool = True,
    ) -> list[float] | None:
        """Retrieve decoupled vector for a document matching the active model signature."""
        filepath = filepath.replace("\\", "/")
        conn = get_db_connection(self.db_path)
        with conn:
            if exclude_sensitive and base_dir:
                excluded = self._get_excluded_exemplar_filepaths_conn(conn, base_dir)
                if excluded:
                    norm_base = base_dir.replace("\\", "/").rstrip("/")
                    if _is_exemplar_path_excluded(filepath, norm_base, excluded):
                        return None
            sig = self._resolve_active_model_signature_conn(
                conn, active_model_signature
            )
            if sig is not None:
                cursor = conn.execute(
                    """
                    SELECT vector
                    FROM document_vectors
                    WHERE base_dir = ? AND filepath = ?
                      AND model_signature IS NOT NULL
                      AND model_signature = ?
                    """,
                    (base_dir, filepath, sig),
                )
            else:
                cursor = conn.execute(
                    "SELECT vector FROM document_vectors WHERE base_dir = ? AND filepath = ?",
                    (base_dir, filepath),
                )
            row = cursor.fetchone()
            if row and row[0]:
                import json

                try:
                    decrypted = self.crypto.decrypt_vector(row[0])
                    return json.loads(decrypted)
                except (
                    CryptoError,
                    json.JSONDecodeError,
                    ValueError,
                    TypeError,
                    UnicodeError,
                ) as exc:
                    logging.debug("Corrupted vector detected for %s: %s", filepath, exc)
                    self.track_corrupted_vector(base_dir, filepath)
                    return None
            return None

    def get_document_vectors_batch(
        self,
        base_dir: str,
        filepaths: list[str],
        active_model_signature: str | None = None,
        exclude_sensitive: bool = True,
    ) -> dict[str, list[float]]:
        """Retrieve decoupled vectors for a list of document filepaths matching the active model signature."""
        if not base_dir or not filepaths:
            return {}

        filepaths_norm = [fp.replace("\\", "/") for fp in filepaths]
        conn = get_db_connection(self.db_path)
        results = {}
        with conn:
            import json

            if exclude_sensitive:
                excluded = self._get_excluded_exemplar_filepaths_conn(conn, base_dir)
                if excluded:
                    norm_base = base_dir.replace("\\", "/").rstrip("/")
                    filepaths_norm = [
                        fp
                        for fp in filepaths_norm
                        if not _is_exemplar_path_excluded(fp, norm_base, excluded)
                    ]
                    if not filepaths_norm:
                        return {}

            sig = self._resolve_active_model_signature_conn(
                conn, active_model_signature
            )
            chunk_size = 50
            for i in range(0, len(filepaths_norm), chunk_size):
                chunk = filepaths_norm[i : i + chunk_size]
                placeholders = ",".join(["?"] * len(chunk))
                if sig is not None:
                    cursor = conn.execute(
                        f"""
                        SELECT filepath, vector
                        FROM document_vectors
                        WHERE base_dir = ? AND filepath IN ({placeholders})
                          AND model_signature IS NOT NULL
                          AND model_signature = ?
                        """,
                        (base_dir, *chunk, sig),
                    )
                else:
                    cursor = conn.execute(
                        f"""
                        SELECT filepath, vector
                        FROM document_vectors
                        WHERE base_dir = ? AND filepath IN ({placeholders})
                        """,
                        (base_dir, *chunk),
                    )
                rows = cursor.fetchall()
                for filepath, enc_vector in rows:
                    if enc_vector:
                        try:
                            decrypted = self.crypto.decrypt_vector(enc_vector)
                            results[filepath] = json.loads(decrypted)
                        except (
                            CryptoError,
                            json.JSONDecodeError,
                            ValueError,
                            TypeError,
                            UnicodeError,
                        ) as exc:
                            logging.debug(
                                "Corrupted vector detected in batch for %s: %s",
                                filepath,
                                exc,
                            )
                            self.track_corrupted_vector(base_dir, filepath)
        return results

    def get_verified_historical_vectors(
        self,
        base_dir: str,
        include_unvectorized: bool = False,
        allowed_extensions: set[str] | None = None,
        track_corrupted: bool = True,
        exclude_sensitive: bool = False,
        active_model_signature: str | None = None,
    ) -> list[tuple[str, str, list[float] | None]]:
        """Retrieve verified historical document targets and decrypted vectors for a base directory."""
        if not base_dir:
            return []

        excluded = (
            self.get_excluded_exemplar_filepaths(base_dir)
            if exclude_sensitive
            else set()
        )
        norm_base = base_dir.replace("\\", "/").rstrip("/") if excluded else ""

        vector_presence_filter = (
            ""
            if include_unvectorized
            else "\n                    AND COALESCE(v1.filepath, v2.filepath) IS NOT NULL"
        )
        conn = get_db_connection(self.db_path)
        with conn:
            sig = self._resolve_active_model_signature_conn(
                conn, active_model_signature
            )
            if sig is not None:
                cursor = conn.execute(
                    f"""
                    SELECT d.filepath, d.user_verified_target_path, COALESCE(v1.vector, v2.vector)
                    FROM documents d
                    LEFT JOIN document_vectors v1
                        ON d.base_dir = v1.base_dir
                        AND v1.filepath = REPLACE(d.filepath, '\\', '/')
                        AND v1.model_signature IS NOT NULL
                        AND v1.model_signature = ?
                    LEFT JOIN document_vectors v2
                        ON v1.filepath IS NULL
                        AND d.base_dir = v2.base_dir
                        AND v2.filepath = REPLACE(d.filepath, '/', '\\')
                        AND v2.model_signature IS NOT NULL
                        AND v2.model_signature = ?
                    WHERE d.base_dir = ?
                        AND d.user_verified_target_path IS NOT NULL
                        AND d.user_verified_target_path != ''{vector_presence_filter}
                    """,
                    (sig, sig, base_dir),
                )
            else:
                cursor = conn.execute(
                    f"""
                    SELECT d.filepath, d.user_verified_target_path, COALESCE(v1.vector, v2.vector)
                    FROM documents d
                    LEFT JOIN document_vectors v1
                        ON d.base_dir = v1.base_dir
                        AND v1.filepath = REPLACE(d.filepath, '\\', '/')
                    LEFT JOIN document_vectors v2
                        ON v1.filepath IS NULL
                        AND d.base_dir = v2.base_dir
                        AND v2.filepath = REPLACE(d.filepath, '/', '\\')
                    WHERE d.base_dir = ?
                        AND d.user_verified_target_path IS NOT NULL
                        AND d.user_verified_target_path != ''{vector_presence_filter}
                    """,
                    (base_dir,),
                )
            rows = cursor.fetchall()

        if not rows:
            return []

        filtered_rows: list[tuple[str, str, Any]] = []
        if allowed_extensions is not None:
            norm_exts = {ext.lower() for ext in allowed_extensions}
            for filepath, folder, vector_str in rows:
                if not filepath or not folder:
                    continue
                if excluded and _is_exemplar_path_excluded(
                    filepath, norm_base, excluded
                ):
                    continue
                dot_idx = filepath.rfind(".")
                ext = filepath[dot_idx:].lower() if dot_idx != -1 else ""
                if ext in norm_exts:
                    filtered_rows.append((filepath, folder, vector_str))
        else:
            for filepath, folder, vector_str in rows:
                if not filepath or not folder:
                    continue
                if excluded and _is_exemplar_path_excluded(
                    filepath, norm_base, excluded
                ):
                    continue
                filtered_rows.append((filepath, folder, vector_str))

        if not filtered_rows:
            return []

        crypto_obj = self.crypto

        def _decrypt_vector_chunk(
            chunk: list[tuple[str, str, Any]],
        ) -> list[tuple[str, str, list[float] | None, bool]]:
            chunk_results: list[tuple[str, str, list[float] | None, bool]] = []
            for filepath, folder, vector_str in chunk:
                if vector_str:
                    try:
                        if hasattr(crypto_obj, "decrypt_and_parse_vector"):
                            parsed = crypto_obj.decrypt_and_parse_vector(vector_str)
                        else:
                            import json

                            decrypted_str = crypto_obj.decrypt_vector(vector_str)
                            parsed = (
                                json.loads(decrypted_str) if decrypted_str else None
                            )
                    except Exception:
                        logging.debug(
                            "Failed to decrypt or parse historical vector",
                            exc_info=True,
                        )
                        parsed = None
                    chunk_results.append((filepath, folder, parsed, parsed is None))
                elif include_unvectorized:
                    chunk_results.append((filepath, folder, None, False))
            return chunk_results

        if len(filtered_rows) <= 32:
            decrypted_items = _decrypt_vector_chunk(filtered_rows)
        else:
            from app.core.analyzer_strategies import get_decryption_executor

            executor = get_decryption_executor()
            num_chunks = min(32, max(1, len(filtered_rows) // 32))
            step = (len(filtered_rows) + num_chunks - 1) // num_chunks
            chunks = [
                filtered_rows[i : i + step] for i in range(0, len(filtered_rows), step)
            ]
            chunk_res = list(executor.map(_decrypt_vector_chunk, chunks))
            decrypted_items = [item for sub in chunk_res for item in sub]

        results: list[tuple[str, str, list[float] | None]] = []
        for filepath, folder, parsed_vec, failed_decrypt in decrypted_items:
            if failed_decrypt and track_corrupted:
                self.track_corrupted_vector(base_dir, filepath)
            results.append((filepath, folder, parsed_vec))
        return results

    def upsert_document_vectors(
        self,
        base_dir: str,
        vectors_data: list[tuple[str, list[float]]],
        model_signature: str | None = None,
    ):
        """Upsert document vector embeddings into the decoupled table."""
        if not vectors_data:
            return

        def _write():
            import json

            conn = get_db_connection(self.db_path)
            with conn:
                excluded = self._get_excluded_exemplar_filepaths_conn(conn, base_dir)
                norm_base = base_dir.replace("\\", "/").rstrip("/") if excluded else ""
                sig = model_signature
                if sig is None:
                    cursor = conn.execute(
                        "SELECT value FROM model_metadata WHERE key = ?",
                        ("active_model_signature",),
                    )
                    row = cursor.fetchone()
                    if row:
                        sig = row[0]

                rows_to_insert = []
                for filepath, vector in vectors_data:
                    filepath = filepath.replace("\\", "/")
                    if excluded and _is_exemplar_path_excluded(
                        filepath, norm_base, excluded
                    ):
                        continue
                    vector_str = json.dumps(vector)
                    enc_vector = self.crypto.encrypt_vector(vector_str).decode("utf-8")
                    rows_to_insert.append((base_dir, filepath, enc_vector, sig))
                if rows_to_insert:
                    conn.executemany(
                        """
                        INSERT INTO document_vectors (base_dir, filepath, vector, model_signature)
                        VALUES (?, ?, ?, ?)
                        ON CONFLICT(base_dir, filepath) DO UPDATE SET
                            vector = excluded.vector,
                            model_signature = excluded.model_signature
                        """,
                        rows_to_insert,
                    )
            filepaths_to_clear = [filepath for filepath, _ in vectors_data]
            self.clear_corrupted_vectors(base_dir, filepaths_to_clear)

        self.worker.execute_write(_write)

    def _purge_document_vector(self, base_dir: str, filepath: str) -> None:
        """Zero and delete persisted vector embeddings for a redacted document."""
        if not base_dir or not filepath:
            return
        norm_fp = filepath.replace("\\", "/")
        try:
            existing_vec = self.get_document_vector(
                base_dir, norm_fp, exclude_sensitive=False
            )
            if existing_vec is not None:
                from app.core.crypto import zero_vector_buffer

                zero_vector_buffer(existing_vec)
        except (*DB_ERRORS, SortifyBaseError, OSError, ValueError, TypeError) as exc:
            logging.debug(
                "Could not zero existing vector buffer for %s before purge: %s",
                norm_fp,
                exc,
            )

        def _write():
            conn = get_db_connection(self.db_path)
            with conn:
                conn.execute(
                    "DELETE FROM document_vectors WHERE base_dir = ? AND filepath = ?",
                    (base_dir, norm_fp),
                )

        self.clear_corrupted_vectors(base_dir, [norm_fp])
        if hasattr(self, "matrix_lru_cache") and self.matrix_lru_cache:
            try:
                self.matrix_lru_cache.invalidate(base_dir)
            except (CacheError, RuntimeError, KeyError, AttributeError) as exc:
                logging.debug(
                    "Failed to invalidate matrix LRU cache during vector purge for %s: %s",
                    base_dir,
                    exc,
                )
        self.worker.execute_write(_write)

    def get_document_vectors_count(self) -> int:
        """Return total count of stored document vectors in document_vectors table."""
        try:
            conn = get_db_connection(self.db_path)
            with conn:
                cursor = conn.execute(
                    "SELECT count(*) FROM sqlite_master WHERE type='table' AND name='document_vectors'"
                )
                if not cursor.fetchone()[0]:
                    return 0
                cursor = conn.execute("SELECT COUNT(*) FROM document_vectors")
                row = cursor.fetchone()
                return row[0] if row else 0
        except (*DB_ERRORS, OSError, RuntimeError) as e:
            logging.debug(f"Error fetching document vectors count: {e}")
            return 0

    def clear_all_document_vectors(self):
        """Delete all document vectors from the decoupled table."""

        def _write():
            conn = get_db_connection(self.db_path)
            with conn:
                cursor = conn.execute(
                    "SELECT count(*) FROM sqlite_master WHERE type='table' AND name='document_vectors'"
                )
                if cursor.fetchone()[0]:
                    conn.execute("DELETE FROM document_vectors")

        with self._corrupted_vectors_lock:
            self.corrupted_vectors.clear()
        if hasattr(self, "matrix_lru_cache") and self.matrix_lru_cache:
            try:
                self.matrix_lru_cache.invalidate(None)
            except (CacheError, RuntimeError, KeyError, AttributeError) as exc:
                logging.debug(
                    "Failed to invalidate matrix LRU cache when clearing all vectors: %s",
                    exc,
                )

        self.worker.execute_write(_write)

    @classmethod
    def scrub_all_vectors(cls):
        """Scrub document vectors across all active database instances and default database."""
        active_instances = list(cls._active_instances)
        scrubbed_paths = set()
        for instance in active_instances:
            try:
                instance.clear_all_document_vectors()
                scrubbed_paths.add(os.path.abspath(instance.db_path))
            except (
                *DB_ERRORS,
                SortifyBaseError,
                OSError,
                RuntimeError,
                ValueError,
            ) as e:
                logging.debug(
                    f"Failed to clear document vectors on instance {instance}: {e}"
                )

        try:
            from app.config import get_app_dir
            from app.core.services import acquire_services
            from app.core.store import STORE_FILENAME

            if (
                os.path.abspath(str(get_app_dir() / STORE_FILENAME))
                not in scrubbed_paths
            ):
                with acquire_services() as services:
                    services.db.clear_all_document_vectors()
        except (
            *DB_ERRORS,
            SortifyBaseError,
            OSError,
            RuntimeError,
            ValueError,
            ImportError,
        ) as e:
            logging.debug(f"Failed to scrub default database vectors: {e}")

    def get_documents_missing_vectors(
        self,
        base_dir: str,
        limit: int = 50,
        offset: int = 0,
        active_model_signature: str | None = None,
        after_filepath: str | None = None,
    ) -> list[tuple[str, str]]:
        """Retrieve decrypted documents missing vector embeddings in batched format.

        When ``after_filepath`` is not ``None``, applies keyset pagination
        (``d.filepath > ?``) ordered by ``d.filepath ASC`` so SQLite seeks
        directly on the ``(base_dir, filepath)`` primary key index. Quarantined
        and sensitive documents are excluded without decrypting their text, and
        keyset pagination advances past skipped rows so callers never stall on
        a page of excluded files.
        """
        if limit <= 0:
            return []
        conn = get_db_connection(self.db_path)
        with conn:
            sig = active_model_signature
            if sig is None:
                cursor = conn.execute(
                    "SELECT value FROM model_metadata WHERE key = ?",
                    ("active_model_signature",),
                )
                row = cursor.fetchone()
                if row:
                    sig = row[0]

            excluded = self._get_excluded_exemplar_filepaths_conn(conn, base_dir)
            if not excluded:
                if after_filepath is not None:
                    cursor = conn.execute(
                        """
                        SELECT d.filepath, d.extracted_text
                        FROM documents d
                        LEFT JOIN document_vectors v ON d.base_dir = v.base_dir AND d.filepath = v.filepath
                        WHERE d.base_dir = ? AND d.filepath > ?
                          AND (v.vector IS NULL OR v.model_signature IS NULL OR v.model_signature != ?)
                        ORDER BY d.filepath ASC
                        LIMIT ? OFFSET ?
                        """,
                        (base_dir, after_filepath, sig, limit, offset),
                    )
                else:
                    cursor = conn.execute(
                        """
                        SELECT d.filepath, d.extracted_text
                        FROM documents d
                        LEFT JOIN document_vectors v ON d.base_dir = v.base_dir AND d.filepath = v.filepath
                        WHERE d.base_dir = ?
                          AND (v.vector IS NULL OR v.model_signature IS NULL OR v.model_signature != ?)
                        ORDER BY d.filepath ASC
                        LIMIT ? OFFSET ?
                        """,
                        (base_dir, sig, limit, offset),
                    )
                rows = cursor.fetchall()
                results: list[tuple[str, str]] = []
                for filepath, enc_text in rows:
                    dec_text = (
                        self.crypto.decrypt_text(enc_text)
                        if enc_text is not None
                        else ""
                    )
                    results.append((filepath, dec_text))
                return results

            norm_base = base_dir.replace("\\", "/").rstrip("/")
            cursor_fp = after_filepath
            remaining_offset = max(0, offset)
            fetch_limit = max(limit, 50)
            results = []
            while len(results) < limit:
                if cursor_fp is not None:
                    cursor = conn.execute(
                        """
                        SELECT d.filepath, d.extracted_text
                        FROM documents d
                        LEFT JOIN document_vectors v ON d.base_dir = v.base_dir AND d.filepath = v.filepath
                        WHERE d.base_dir = ? AND d.filepath > ?
                          AND (v.vector IS NULL OR v.model_signature IS NULL OR v.model_signature != ?)
                        ORDER BY d.filepath ASC
                        LIMIT ?
                        """,
                        (base_dir, cursor_fp, sig, fetch_limit),
                    )
                else:
                    cursor = conn.execute(
                        """
                        SELECT d.filepath, d.extracted_text
                        FROM documents d
                        LEFT JOIN document_vectors v ON d.base_dir = v.base_dir AND d.filepath = v.filepath
                        WHERE d.base_dir = ?
                          AND (v.vector IS NULL OR v.model_signature IS NULL OR v.model_signature != ?)
                        ORDER BY d.filepath ASC
                        LIMIT ?
                        """,
                        (base_dir, sig, fetch_limit),
                    )
                rows = cursor.fetchall()
                if not rows:
                    break
                for filepath, enc_text in rows:
                    if _is_exemplar_path_excluded(filepath, norm_base, excluded):
                        continue
                    if remaining_offset > 0:
                        remaining_offset -= 1
                        continue
                    dec_text = (
                        self.crypto.decrypt_text(enc_text)
                        if enc_text is not None
                        else ""
                    )
                    results.append((filepath, dec_text))
                    if len(results) >= limit:
                        break
                cursor_fp = rows[-1][0]
                if len(rows) < fetch_limit:
                    break
            return results

    def stage_quarantine_record(
        self,
        job_id: str,
        base_dir: str,
        original_filepath: str,
        staged_filepath: str,
        file_hash: str | None = None,
        policy_action: str | None = None,
        original_mode: int | None = None,
    ):
        """Record an incoming document in quarantine staging with status STAGED."""
        import json
        import time

        from app.core.domain_contracts import validate_quarantine_transition

        validate_quarantine_transition(None, "STAGED", job_id=job_id)

        now = time.time()
        initial_entry: dict[str, Any] = {
            "timestamp": now,
            "status": "STAGED",
            "details": "Initial document placement in quarantine staging",
        }
        if original_mode is not None:
            initial_entry["original_mode"] = int(original_mode)
        audit_log = json.dumps([initial_entry])

        base_dir_norm = _normalize_quarantine_base_dir(base_dir)

        def _write():
            conn = get_db_connection(self.db_path)
            with conn:
                conn.execute(
                    """
                    INSERT INTO quarantine_records (
                        job_id, base_dir, base_dir_norm, original_filepath, staged_filepath,
                        file_hash, approved_file_hash, status, policy_action, audit_log,
                        created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, NULL, 'STAGED', ?, ?, ?, ?)
                    """,
                    (
                        job_id,
                        base_dir,
                        base_dir_norm,
                        original_filepath.replace("\\", "/"),
                        staged_filepath.replace("\\", "/"),
                        file_hash,
                        policy_action,
                        audit_log,
                        now,
                        now,
                    ),
                )
                self._invalidate_tfidf_matrix_cache_conn(conn, base_dir)
                self._evict_document_vectors_for_base_dir_paths_conn(
                    conn,
                    base_dir,
                    (original_filepath,),
                    db_path=self.db_path,
                )

        return self.worker.execute_write(_write)

    @staticmethod
    def _apply_quarantine_status_updates_on_conn(
        conn: Any,
        updates: Sequence[dict[str, Any]],
    ) -> None:
        """Apply one or more quarantine status transitions inside an active DB transaction."""
        if not updates:
            return

        import time

        from app.core.domain_contracts import validate_quarantine_transition
        from app.core.exceptions import EntryNotFoundError

        unique_job_ids = list(
            dict.fromkeys(str(u["job_id"]) for u in updates if u.get("job_id"))
        )
        rows_by_id: dict[str, tuple[Any, ...]] = {}
        for idx in range(0, len(unique_job_ids), _SQLITE_IN_CHUNK_SIZE):
            chunk = unique_job_ids[idx : idx + _SQLITE_IN_CHUNK_SIZE]
            placeholders = ",".join("?" for _ in chunk)
            fetched = conn.execute(
                f"""
                SELECT job_id, status, audit_log, policy_action, file_hash,
                       base_dir, base_dir_norm, approved_file_hash, original_filepath
                FROM quarantine_records
                WHERE job_id IN ({placeholders})
                """,
                chunk,
            ).fetchall()
            for row in fetched:
                rows_by_id[str(row[0])] = row[1:]

        default_now = time.time()
        affected_base_dirs: set[str] = set()
        evict_by_base_dir: dict[str, set[str]] = {}
        evict_orphan_filepaths: set[str] = set()
        for update in updates:
            job_id = str(update["job_id"])
            status = str(update["status"])
            policy_action = update.get("policy_action")
            error_message = update.get("error_message")
            audit_entry = update.get("audit_entry")
            now = update.get("now")
            if now is None:
                now = default_now

            row = rows_by_id.get(job_id)
            if not row:
                raise EntryNotFoundError(
                    f"Quarantine record not found for job ID '{job_id}'"
                )

            current_status = row[0]
            validate_quarantine_transition(current_status, status, job_id=job_id)

            current_log: list[Any] = []
            if row[1]:
                try:
                    parsed_log = json.loads(row[1])
                    if isinstance(parsed_log, list):
                        current_log = parsed_log
                except (ValueError, TypeError):
                    current_log = []

            existing_action = row[2]
            existing_file_hash = row[3]
            existing_base_dir = row[4]
            existing_base_dir_norm = row[5]
            existing_approved_hash = row[6]
            existing_original_filepath = row[7]
            act_to_save = (
                policy_action if policy_action is not None else existing_action
            )

            if audit_entry:
                if isinstance(audit_entry, dict):
                    entry = dict(audit_entry)
                    if "timestamp" not in entry:
                        entry["timestamp"] = now
                    if "previous_status" not in entry and current_status:
                        entry["previous_status"] = current_status
                    if "status" not in entry:
                        entry["status"] = status
                    current_log.append(entry)
                else:
                    current_log.append(
                        {
                            "timestamp": now,
                            "status": status,
                            "previous_status": current_status,
                            "details": str(audit_entry),
                        }
                    )
            else:
                current_log.append(
                    {
                        "timestamp": now,
                        "status": status,
                        "previous_status": current_status,
                        "details": f"Transitioned quarantine state from {current_status} to {status}",
                    }
                )

            next_base_dir_norm = (
                existing_base_dir_norm
                if existing_base_dir_norm is not None
                else _normalize_quarantine_base_dir(existing_base_dir)
            )
            next_approved_hash = _resolve_approved_file_hash(
                status,
                act_to_save,
                existing_file_hash,
                current_log,
                existing_approved_hash,
            )
            serialized_log = json.dumps(current_log)

            conn.execute(
                """
                UPDATE quarantine_records
                SET status = ?, policy_action = ?, audit_log = ?, updated_at = ?,
                    error_message = ?, base_dir_norm = ?, approved_file_hash = ?
                WHERE job_id = ?
                """,
                (
                    status,
                    act_to_save,
                    serialized_log,
                    now,
                    error_message,
                    next_base_dir_norm,
                    next_approved_hash,
                    job_id,
                ),
            )
            rows_by_id[job_id] = (
                status,
                serialized_log,
                act_to_save,
                existing_file_hash,
                existing_base_dir,
                next_base_dir_norm,
                next_approved_hash,
                existing_original_filepath,
            )
            if existing_base_dir:
                affected_base_dirs.add(str(existing_base_dir))
            if next_base_dir_norm:
                affected_base_dirs.add(str(next_base_dir_norm))
            if (
                status.upper() in _ACTIVE_QUARANTINE_STATUSES
                and existing_original_filepath
            ):
                if existing_base_dir:
                    evict_by_base_dir.setdefault(str(existing_base_dir), set()).add(
                        str(existing_original_filepath)
                    )
                else:
                    evict_orphan_filepaths.add(str(existing_original_filepath))

        if affected_base_dirs:
            Database._invalidate_tfidf_matrix_cache_for_base_dirs_conn(
                conn, affected_base_dirs
            )
        for evict_bd, evict_fps in evict_by_base_dir.items():
            Database._evict_document_vectors_for_base_dir_paths_conn(
                conn, evict_bd, evict_fps
            )
        for orphan_fp in evict_orphan_filepaths:
            Database._evict_document_vectors_for_filepath_conn(conn, None, orphan_fp)

    def update_quarantine_status(
        self,
        job_id: str,
        status: str,
        policy_action: str | None = None,
        error_message: str | None = None,
        audit_entry: dict | str | None = None,
    ):
        """Atomically transition quarantine job state and append structured audit record."""
        import time

        now = time.time()

        def _write():
            conn = get_db_connection(self.db_path)
            with conn:
                self._apply_quarantine_status_updates_on_conn(
                    conn,
                    [
                        {
                            "job_id": job_id,
                            "status": status,
                            "policy_action": policy_action,
                            "error_message": error_message,
                            "audit_entry": audit_entry,
                            "now": now,
                        }
                    ],
                )

        return self.worker.execute_write(_write)

    def _has_approved_release_hash(self, file_hash: str) -> bool:
        """Return True if any released quarantine record approves ``file_hash``."""
        if not file_hash:
            return False

        conn = get_db_connection(self.db_path)
        with conn:
            row = conn.execute(
                """
                SELECT 1
                FROM quarantine_records
                WHERE file_hash = ?
                  AND UPPER(status) = 'RELEASED'
                  AND LOWER(policy_action) = 'release'
                LIMIT 1
                """,
                (file_hash,),
            ).fetchone()
            if row is not None:
                return True

            row = conn.execute(
                """
                SELECT 1
                FROM quarantine_records
                WHERE approved_file_hash = ?
                  AND UPPER(status) = 'RELEASED'
                  AND LOWER(policy_action) = 'release'
                LIMIT 1
                """,
                (file_hash,),
            ).fetchone()
            if row is not None:
                return True

            # Narrow fallback for legacy or direct SQL rows where approved_file_hash is NULL.
            legacy_rows = conn.execute(
                """
                SELECT audit_log
                FROM quarantine_records
                WHERE approved_file_hash IS NULL
                  AND UPPER(status) = 'RELEASED'
                  AND LOWER(policy_action) = 'release'
                """
            ).fetchall()
            for (audit_raw,) in legacy_rows:
                if not audit_raw:
                    continue
                try:
                    audit_log = json.loads(audit_raw)
                except (ValueError, TypeError):
                    continue
                if isinstance(audit_log, list):
                    for entry in audit_log:
                        if (
                            isinstance(entry, dict)
                            and entry.get("approved_file_hash") == file_hash
                        ):
                            return True
        return False

    def get_quarantine_record(self, job_id: str) -> dict | None:
        """Retrieve a quarantine staging record by job_id."""
        import json

        conn = get_db_connection(self.db_path)
        with conn:
            cursor = conn.execute(
                """
                SELECT job_id, base_dir, original_filepath, staged_filepath, file_hash,
                       status, policy_action, audit_log, created_at, updated_at, error_message
                FROM quarantine_records
                WHERE job_id = ?
                """,
                (job_id,),
            )
            row = cursor.fetchone()
            if not row:
                return None
            audit = []
            if row[7]:
                try:
                    audit = json.loads(row[7])
                except (json.JSONDecodeError, TypeError):
                    audit = []
            return {
                "job_id": row[0],
                "base_dir": row[1],
                "original_filepath": row[2],
                "staged_filepath": row[3],
                "file_hash": row[4],
                "status": row[5],
                "policy_action": row[6],
                "audit_log": audit,
                "created_at": row[8],
                "updated_at": row[9],
                "error_message": row[10],
            }

    def _get_quarantine_records_by_ids(
        self, job_ids: Sequence[str]
    ) -> dict[str, dict[str, Any]]:
        """Retrieve multiple quarantine staging records in chunked ``IN (...)`` queries."""
        unique_ids = [jid for jid in dict.fromkeys(job_ids) if jid]
        if not unique_ids:
            return {}

        records: dict[str, dict[str, Any]] = {}
        conn = get_db_connection(self.db_path)
        with conn:
            for idx in range(0, len(unique_ids), _SQLITE_IN_CHUNK_SIZE):
                chunk = unique_ids[idx : idx + _SQLITE_IN_CHUNK_SIZE]
                placeholders = ",".join("?" for _ in chunk)
                rows = conn.execute(
                    f"""
                    SELECT job_id, base_dir, original_filepath, staged_filepath, file_hash,
                           status, policy_action, audit_log, created_at, updated_at, error_message
                    FROM quarantine_records
                    WHERE job_id IN ({placeholders})
                    """,
                    chunk,
                ).fetchall()
                for row in rows:
                    rec = self._row_to_quarantine_record(row)
                    records[str(rec["job_id"])] = rec
        return records

    @staticmethod
    def _row_to_quarantine_record(row: tuple[Any, ...]) -> dict[str, Any]:
        audit: list[Any] = []
        if row[7]:
            try:
                parsed = json.loads(row[7])
                if isinstance(parsed, list):
                    audit = parsed
            except (ValueError, TypeError):
                audit = []
        return {
            "job_id": row[0],
            "base_dir": row[1],
            "original_filepath": row[2],
            "staged_filepath": row[3],
            "file_hash": row[4],
            "status": row[5],
            "policy_action": row[6],
            "audit_log": audit,
            "created_at": row[8],
            "updated_at": row[9],
            "error_message": row[10],
        }

    def get_quarantine_records_by_base_dir(
        self, base_dir: str, status: str | None = None
    ) -> list[dict]:
        """Retrieve quarantine staging records for a base directory."""
        if not base_dir:
            all_recs = self.get_all_quarantine_records()
            return (
                [
                    r
                    for r in all_recs
                    if (r.get("status") or "").upper() == status.upper()
                ]
                if status
                else all_recs
            )

        norm_base = _normalize_quarantine_base_dir(base_dir)
        conn = get_db_connection(self.db_path)
        with conn:
            if status:
                cursor = conn.execute(
                    """
                    SELECT job_id, base_dir, original_filepath, staged_filepath, file_hash,
                           status, policy_action, audit_log, created_at, updated_at, error_message
                    FROM quarantine_records
                    WHERE base_dir_norm = ?
                      AND status COLLATE NOCASE = ?
                    ORDER BY created_at ASC
                    """,
                    (norm_base, status),
                )
            else:
                cursor = conn.execute(
                    """
                    SELECT job_id, base_dir, original_filepath, staged_filepath, file_hash,
                           status, policy_action, audit_log, created_at, updated_at, error_message
                    FROM quarantine_records
                    WHERE base_dir_norm = ?
                    ORDER BY created_at ASC
                    """,
                    (norm_base,),
                )
            rows = cursor.fetchall()
            results = [self._row_to_quarantine_record(row) for row in rows]

            # Narrow indexed fallback for legacy/direct SQL rows where base_dir_norm IS NULL.
            null_rows = conn.execute(
                """
                SELECT job_id, base_dir, original_filepath, staged_filepath, file_hash,
                       status, policy_action, audit_log, created_at, updated_at, error_message
                FROM quarantine_records
                WHERE base_dir_norm IS NULL
                ORDER BY created_at ASC
                """
            ).fetchall()
            if null_rows:
                status_upper = status.upper() if status else None
                fallback_matches: list[dict[str, Any]] = []
                for row in null_rows:
                    row_base = row[1]
                    if not row_base:
                        continue
                    if _normalize_quarantine_base_dir(row_base) != norm_base:
                        continue
                    if status_upper is not None and (
                        (row[5] or "").upper() != status_upper
                    ):
                        continue
                    fallback_matches.append(self._row_to_quarantine_record(row))
                if fallback_matches:
                    if results:
                        results.extend(fallback_matches)
                        results.sort(
                            key=lambda rec: (
                                rec["created_at"] is None,
                                rec["created_at"]
                                if rec["created_at"] is not None
                                else 0.0,
                            )
                        )
                    else:
                        results = fallback_matches

            return results

    def get_all_quarantine_records(self) -> list[dict]:
        """Retrieve all quarantine staging records across all sessions."""
        import json

        conn = get_db_connection(self.db_path)
        with conn:
            cursor = conn.execute(
                """
                SELECT job_id, base_dir, original_filepath, staged_filepath, file_hash,
                       status, policy_action, audit_log, created_at, updated_at, error_message
                FROM quarantine_records
                ORDER BY created_at ASC
                """
            )
            rows = cursor.fetchall()
            results = []
            for row in rows:
                audit = []
                if row[7]:
                    try:
                        audit = json.loads(row[7])
                    except (json.JSONDecodeError, TypeError):
                        audit = []
                results.append(
                    {
                        "job_id": row[0],
                        "base_dir": row[1],
                        "original_filepath": row[2],
                        "staged_filepath": row[3],
                        "file_hash": row[4],
                        "status": row[5],
                        "policy_action": row[6],
                        "audit_log": audit,
                        "created_at": row[8],
                        "updated_at": row[9],
                        "error_message": row[10],
                    }
                )
            return results

    _REVIEW_QUEUE_SELECT_COLS = (
        "id, base_dir, source_path, file_hash, suggested_folder, "
        "ambiguity_reason, confidence, status, resolved_folder, "
        "created_at, updated_at, clustering_backend, fallback_reason, "
        "routed_by, routing_match"
    )

    @staticmethod
    def _row_to_review_queue_item(row: tuple[Any, ...]) -> dict[str, Any]:
        """Convert a ``review_queue`` SQL row into a structured dictionary."""
        return {
            "id": int(row[0]),
            "base_dir": row[1],
            "source_path": row[2],
            "file_hash": row[3],
            "suggested_folder": row[4],
            "ambiguity_reason": row[5],
            "confidence": float(row[6]) if row[6] is not None else None,
            "status": row[7],
            "resolved_folder": row[8],
            "created_at": float(row[9]) if row[9] is not None else None,
            "updated_at": float(row[10]) if row[10] is not None else None,
            "clustering_backend": row[11] if len(row) > 11 else None,
            "fallback_reason": row[12] if len(row) > 12 else None,
            "routed_by": row[13] if len(row) > 13 else None,
            "routing_match": row[14] if len(row) > 14 else None,
        }

    def upsert_review_queue_item(
        self,
        base_dir: str,
        source_path: str,
        file_hash: str,
        *,
        suggested_folder: str | None = None,
        ambiguity_reason: str = "ambiguous",
        confidence: float | None = None,
        clustering_backend: str | None = None,
        fallback_reason: str | None = None,
        routed_by: str | None = None,
        routing_match: str | None = None,
    ) -> tuple[dict[str, Any], bool]:
        """Insert a pending review item unless an unchanged pending/dismissed entry already exists.

        Returns ``(item_dict, created)`` where ``created`` is ``False`` when an existing
        ``pending`` or ``dismissed`` record matches ``(base_dir, source_path, file_hash)``.
        """
        import time

        norm_base = _normalize_quarantine_base_dir(base_dir)
        norm_src = source_path.replace("\\", "/").lstrip("/")
        norm_suggested = (
            suggested_folder.replace("\\", "/").strip("/")
            if isinstance(suggested_folder, str) and suggested_folder.strip()
            else None
        )
        reason_str = str(ambiguity_reason or "ambiguous").strip() or "ambiguous"
        conf_val = float(confidence) if confidence is not None else None
        norm_backend = (
            str(clustering_backend).strip()
            if clustering_backend is not None and str(clustering_backend).strip()
            else None
        )
        norm_fallback = (
            str(fallback_reason).strip()
            if fallback_reason is not None and str(fallback_reason).strip()
            else None
        )
        norm_routed_by = (
            str(routed_by).strip()
            if routed_by is not None and str(routed_by).strip()
            else None
        )
        norm_routing_match = (
            str(routing_match).strip()
            if routing_match is not None and str(routing_match).strip()
            else None
        )
        now = time.time()

        def _write() -> tuple[dict[str, Any], bool]:
            conn = get_db_connection(self.db_path)
            with conn:
                existing = conn.execute(
                    f"""
                    SELECT {self._REVIEW_QUEUE_SELECT_COLS}
                    FROM review_queue
                    WHERE base_dir_norm = ?
                      AND source_path = ?
                      AND file_hash = ?
                      AND status IN ('pending', 'dismissed')
                    ORDER BY id DESC
                    LIMIT 1
                    """,
                    (norm_base, norm_src, file_hash),
                ).fetchone()
                if existing is not None:
                    return self._row_to_review_queue_item(existing), False

                # If the file changed (new hash), update any older pending entry for this path
                stale_pending = conn.execute(
                    """
                    SELECT id FROM review_queue
                    WHERE base_dir_norm = ?
                      AND source_path = ?
                      AND status = 'pending'
                    ORDER BY id DESC
                    LIMIT 1
                    """,
                    (norm_base, norm_src),
                ).fetchone()
                if stale_pending is not None:
                    row_id = int(stale_pending[0])
                    conn.execute(
                        """
                        UPDATE review_queue
                        SET file_hash = ?,
                            suggested_folder = ?,
                            ambiguity_reason = ?,
                            confidence = ?,
                            clustering_backend = ?,
                            fallback_reason = ?,
                            routed_by = ?,
                            routing_match = ?,
                            updated_at = ?
                        WHERE id = ?
                        """,
                        (
                            file_hash,
                            norm_suggested,
                            reason_str,
                            conf_val,
                            norm_backend,
                            norm_fallback,
                            norm_routed_by,
                            norm_routing_match,
                            now,
                            row_id,
                        ),
                    )
                else:
                    cursor = conn.execute(
                        """
                        INSERT INTO review_queue (
                            base_dir, base_dir_norm, source_path, file_hash,
                            suggested_folder, ambiguity_reason, confidence,
                            status, resolved_folder, created_at, updated_at,
                            clustering_backend, fallback_reason, routed_by,
                            routing_match
                        )
                        VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', NULL, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            base_dir,
                            norm_base,
                            norm_src,
                            file_hash,
                            norm_suggested,
                            reason_str,
                            conf_val,
                            now,
                            now,
                            norm_backend,
                            norm_fallback,
                            norm_routed_by,
                            norm_routing_match,
                        ),
                    )
                    row_id = int(cursor.lastrowid or 0)

                saved = conn.execute(
                    f"""
                    SELECT {self._REVIEW_QUEUE_SELECT_COLS}
                    FROM review_queue
                    WHERE id = ?
                    """,
                    (row_id,),
                ).fetchone()
                return self._row_to_review_queue_item(saved), True

        return self.worker.execute_write(_write)

    def get_review_queue_item(self, item_id: int) -> dict[str, Any] | None:
        """Fetch a single review queue item by its integer ID."""
        conn = get_db_connection(self.db_path)
        with conn:
            row = conn.execute(
                f"""
                SELECT {self._REVIEW_QUEUE_SELECT_COLS}
                FROM review_queue
                WHERE id = ?
                """,
                (int(item_id),),
            ).fetchone()
            return self._row_to_review_queue_item(row) if row is not None else None

    def list_review_queue_items(
        self,
        base_dir: str | None = None,
        status: str | None = "pending",
    ) -> list[dict[str, Any]]:
        """List review queue items filtered optionally by workspace and status."""
        conn = get_db_connection(self.db_path)
        norm_status = (
            status.strip().lower()
            if isinstance(status, str) and status.strip()
            else None
        )
        clauses: list[str] = []
        params: list[Any] = []
        if base_dir:
            clauses.append("base_dir_norm = ?")
            params.append(_normalize_quarantine_base_dir(base_dir))
        if norm_status and norm_status != "all":
            clauses.append("status = ?")
            params.append(norm_status)
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with conn:
            rows = conn.execute(
                f"""
                SELECT {self._REVIEW_QUEUE_SELECT_COLS}
                FROM review_queue
                {where_sql}
                ORDER BY created_at ASC, id ASC
                """,
                params,
            ).fetchall()
            return [self._row_to_review_queue_item(r) for r in rows]

    def count_pending_review_items(self, base_dir: str | None = None) -> int:
        """Return the count of pending review queue items (optionally scoped to ``base_dir``)."""
        conn = get_db_connection(self.db_path)
        with conn:
            if base_dir:
                row = conn.execute(
                    "SELECT COUNT(*) FROM review_queue WHERE base_dir_norm = ? AND status = 'pending'",
                    (_normalize_quarantine_base_dir(base_dir),),
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT COUNT(*) FROM review_queue WHERE status = 'pending'"
                ).fetchone()
            return int(row[0]) if row else 0

    def update_review_queue_status(
        self,
        item_id: int,
        status: str,
        *,
        resolved_folder: str | None = None,
    ) -> dict[str, Any] | None:
        """Update the status (and optional resolved folder) of a review queue item."""
        import time

        from app.core.domain_contracts import VALID_REVIEW_QUEUE_STATUSES

        norm_status = str(status or "").strip().lower()
        if norm_status not in VALID_REVIEW_QUEUE_STATUSES:
            raise ValueError(
                f"Invalid review queue status: '{status}'. "
                f"Must be one of {sorted(VALID_REVIEW_QUEUE_STATUSES)}."
            )
        norm_folder = (
            resolved_folder.replace("\\", "/").strip("/")
            if isinstance(resolved_folder, str) and resolved_folder.strip()
            else None
        )
        now = time.time()

        def _write() -> dict[str, Any] | None:
            conn = get_db_connection(self.db_path)
            with conn:
                conn.execute(
                    """
                    UPDATE review_queue
                    SET status = ?,
                        resolved_folder = COALESCE(?, resolved_folder),
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (norm_status, norm_folder, now, int(item_id)),
                )
                row = conn.execute(
                    f"""
                    SELECT {self._REVIEW_QUEUE_SELECT_COLS}
                    FROM review_queue
                    WHERE id = ?
                    """,
                    (int(item_id),),
                ).fetchone()
                return self._row_to_review_queue_item(row) if row is not None else None

        return self.worker.execute_write(_write)

    def get_review_queue_items_by_ids(
        self, item_ids: Sequence[int]
    ) -> dict[int, dict[str, Any]]:
        """Fetch multiple review queue items by integer ID in chunked read queries."""
        unique_ids: list[int] = []
        seen: set[int] = set()
        for raw_id in item_ids:
            iid = int(raw_id)
            if iid not in seen:
                seen.add(iid)
                unique_ids.append(iid)
        if not unique_ids:
            return {}

        results: dict[int, dict[str, Any]] = {}
        conn = get_db_connection(self.db_path)
        chunk_size = 900
        with conn:
            for offset in range(0, len(unique_ids), chunk_size):
                chunk = unique_ids[offset : offset + chunk_size]
                placeholders = ",".join("?" for _ in chunk)
                rows = conn.execute(
                    f"""
                    SELECT {self._REVIEW_QUEUE_SELECT_COLS}
                    FROM review_queue
                    WHERE id IN ({placeholders})
                    """,
                    chunk,
                ).fetchall()
                for row in rows:
                    item = self._row_to_review_queue_item(row)
                    results[int(item["id"])] = item
        return results

    def dismiss_review_queue_items_batch(
        self, item_ids: Sequence[int]
    ) -> dict[str, Any]:
        """Dismiss multiple pending review queue items in a single SQLite write transaction.

        Enforces the ``status == 'pending'`` guard for every item and returns a
        structured mapping with ``updated``, ``non_pending``, and ``missing`` keys.
        """
        import time

        unique_ids: list[int] = []
        seen: set[int] = set()
        for raw_id in item_ids:
            iid = int(raw_id)
            if iid not in seen:
                seen.add(iid)
                unique_ids.append(iid)
        if not unique_ids:
            return {"updated": {}, "non_pending": {}, "missing": []}

        now = time.time()
        chunk_size = 900

        def _write() -> dict[str, Any]:
            conn = get_db_connection(self.db_path)
            existing: dict[int, dict[str, Any]] = {}
            with conn:
                for offset in range(0, len(unique_ids), chunk_size):
                    chunk = unique_ids[offset : offset + chunk_size]
                    placeholders = ",".join("?" for _ in chunk)
                    rows = conn.execute(
                        f"""
                        SELECT {self._REVIEW_QUEUE_SELECT_COLS}
                        FROM review_queue
                        WHERE id IN ({placeholders})
                        """,
                        chunk,
                    ).fetchall()
                    for row in rows:
                        item = self._row_to_review_queue_item(row)
                        existing[int(item["id"])] = item

                pending_ids: list[int] = []
                non_pending: dict[int, dict[str, Any]] = {}
                missing: list[int] = []
                for iid in unique_ids:
                    item = existing.get(iid)
                    if item is None:
                        missing.append(iid)
                    elif item.get("status") != "pending":
                        non_pending[iid] = item
                    else:
                        pending_ids.append(iid)

                updated: dict[int, dict[str, Any]] = {}
                for offset in range(0, len(pending_ids), chunk_size):
                    chunk = pending_ids[offset : offset + chunk_size]
                    placeholders = ",".join("?" for _ in chunk)
                    conn.execute(
                        f"""
                        UPDATE review_queue
                        SET status = 'dismissed',
                            updated_at = ?
                        WHERE id IN ({placeholders})
                          AND status = 'pending'
                        """,
                        [now, *chunk],
                    )
                    rows = conn.execute(
                        f"""
                        SELECT {self._REVIEW_QUEUE_SELECT_COLS}
                        FROM review_queue
                        WHERE id IN ({placeholders})
                        """,
                        chunk,
                    ).fetchall()
                    for row in rows:
                        item = self._row_to_review_queue_item(row)
                        updated[int(item["id"])] = item

                return {
                    "updated": updated,
                    "non_pending": non_pending,
                    "missing": missing,
                }

        return self.worker.execute_write(_write)

    def commit_review_queue_approvals_batch(
        self, approvals: Sequence[dict[str, Any]]
    ) -> dict[int, dict[str, Any]]:
        """Commit bulk review approvals and verified-target feedback in a single SQLite write transaction.

        Each entry in ``approvals`` must contain ``item_id`` and ``resolved_folder``,
        and may include ``base_dir``, ``file_hash``, ``filepath``, and
        ``record_verified_feedback`` (defaults to ``True``). Only rows currently in
        ``status = 'pending'`` are transitioned to ``'approved'``.
        """
        import time

        if not approvals:
            return {}

        normalized_entries: list[dict[str, Any]] = []
        for entry in approvals:
            item_id = int(entry["item_id"])
            raw_resolved = entry.get("resolved_folder")
            resolved_folder = (
                raw_resolved.replace("\\", "/").strip("/")
                if isinstance(raw_resolved, str) and raw_resolved.strip()
                else None
            )
            record_feedback = bool(entry.get("record_verified_feedback", True))
            base_dir = str(entry.get("base_dir") or "")
            file_hash = str(entry.get("file_hash") or "") or None
            raw_fp = str(entry.get("filepath") or "").replace("\\", "/")
            target_path = (
                _normalize_verified_target_folder(resolved_folder)
                if record_feedback and resolved_folder
                else None
            )
            normalized_entries.append(
                {
                    "item_id": item_id,
                    "resolved_folder": resolved_folder,
                    "record_verified_feedback": record_feedback,
                    "base_dir": base_dir,
                    "file_hash": file_hash,
                    "filepath": raw_fp,
                    "target_path": target_path,
                }
            )

        precomputed_counts: dict[tuple[str, str], dict[str, int]] = {}
        cached_texts_to_tokenize: list[tuple[str, str, str]] = []
        uncached_hashes_by_base: dict[str, set[str]] = defaultdict(set)
        uncached_paths_by_base: dict[str, set[str]] = defaultdict(set)

        with self._cache_lock:
            cached_base = self._cached_base_dir
            cached_docs = self._cached_documents
            for entry in normalized_entries:
                if not entry["record_verified_feedback"] or not entry["target_path"]:
                    continue
                b_dir = entry["base_dir"]
                f_hash = entry["file_hash"]
                fp = entry["filepath"]
                t_path = entry["target_path"]
                if cached_base == b_dir and cached_docs is not None:
                    if isinstance(cached_docs, dict):
                        for doc_fp, row in list(cached_docs.items()):
                            if (f_hash and row[2] == f_hash) or (
                                fp and (doc_fp == fp or doc_fp.replace("\\", "/") == fp)
                            ):
                                cached_docs[doc_fp] = (row[0], row[1], row[2], t_path)
                                if row[1]:
                                    cached_texts_to_tokenize.append(
                                        (b_dir, doc_fp, row[1])
                                    )
                    elif isinstance(cached_docs, list):
                        new_docs = []
                        for row in cached_docs:
                            if (f_hash and row[2] == f_hash) or (
                                fp and (row[0] == fp or row[0].replace("\\", "/") == fp)
                            ):
                                new_docs.append((row[0], row[1], row[2], t_path))
                                if row[1]:
                                    cached_texts_to_tokenize.append(
                                        (b_dir, row[0], row[1])
                                    )
                            else:
                                new_docs.append(row)
                        self._cached_documents = new_docs
                        cached_docs = new_docs
                else:
                    if f_hash:
                        uncached_hashes_by_base[b_dir].add(f_hash)
                    if fp and self._is_tfidf_eligible_extension(fp):
                        uncached_paths_by_base[b_dir].add(fp)

        for b_dir, fp, dec_text in cached_texts_to_tokenize:
            if (b_dir, fp) not in precomputed_counts and self._is_tfidf_eligible(
                fp, dec_text
            ):
                precomputed_counts[(b_dir, fp)] = self.compute_term_frequencies(
                    dec_text
                )

        if uncached_hashes_by_base or uncached_paths_by_base:
            try:
                conn_read = get_db_connection(self.db_path)
                chunk_size = 900
                for b_dir, hashes in uncached_hashes_by_base.items():
                    hash_list = list(hashes)
                    for offset in range(0, len(hash_list), chunk_size):
                        chunk = hash_list[offset : offset + chunk_size]
                        placeholders = ",".join("?" for _ in chunk)
                        rows = conn_read.execute(
                            f"SELECT filepath, extracted_text FROM documents WHERE base_dir = ? AND file_hash IN ({placeholders})",
                            [b_dir, *chunk],
                        ).fetchall()
                        for fp, enc_text in rows:
                            if not enc_text or (b_dir, fp) in precomputed_counts:
                                continue
                            try:
                                dec_text = self.crypto.decrypt_text(enc_text)
                            except (
                                CryptoError,
                                ValueError,
                                TypeError,
                                UnicodeError,
                            ):
                                dec_text = None
                            if dec_text and self._is_tfidf_eligible(fp, dec_text):
                                precomputed_counts[(b_dir, fp)] = (
                                    self.compute_term_frequencies(dec_text)
                                )
                for b_dir, paths in uncached_paths_by_base.items():
                    path_list = list(paths)
                    for offset in range(0, len(path_list), chunk_size):
                        chunk = path_list[offset : offset + chunk_size]
                        placeholders = ",".join("?" for _ in chunk)
                        rows = conn_read.execute(
                            f"SELECT filepath, extracted_text FROM documents WHERE base_dir = ? AND filepath IN ({placeholders})",
                            [b_dir, *chunk],
                        ).fetchall()
                        for fp, enc_text in rows:
                            if not enc_text or (b_dir, fp) in precomputed_counts:
                                continue
                            try:
                                dec_text = self.crypto.decrypt_text(enc_text)
                            except (
                                CryptoError,
                                ValueError,
                                TypeError,
                                UnicodeError,
                            ):
                                dec_text = None
                            if dec_text and self._is_tfidf_eligible(fp, dec_text):
                                precomputed_counts[(b_dir, fp)] = (
                                    self.compute_term_frequencies(dec_text)
                                )
            except (
                *DB_ERRORS,
                SortifyBaseError,
                OSError,
                ValueError,
                TypeError,
            ) as exc:
                logging.debug(
                    "Failed to precompute TF-IDF counts for batch review approval: %s",
                    exc,
                )

        now = time.time()
        inserted_missing_rows: list[tuple[str, str, str | None, str]] = []
        chunk_size = 900

        def _write() -> dict[int, dict[str, Any]]:
            conn = get_db_connection(self.db_path)
            with conn:
                for entry in normalized_entries:
                    if (
                        not entry["record_verified_feedback"]
                        or not entry["target_path"]
                    ):
                        continue
                    b_dir = entry["base_dir"]
                    f_hash = entry["file_hash"]
                    fp = entry["filepath"]
                    t_path = entry["target_path"]

                    if f_hash and b_dir:
                        filepaths = [
                            row[0]
                            for row in conn.execute(
                                "SELECT filepath FROM documents WHERE base_dir = ? AND file_hash = ?",
                                (b_dir, f_hash),
                            ).fetchall()
                        ]
                        conn.execute(
                            "UPDATE documents SET user_verified_target_path = ? WHERE base_dir = ? AND file_hash = ?",
                            (t_path, b_dir, f_hash),
                        )
                        for matched_fp in filepaths:
                            self._update_tfidf_on_verified_target_change(
                                conn,
                                b_dir,
                                matched_fp,
                                t_path,
                                term_counts=precomputed_counts.get((b_dir, matched_fp)),
                            )

                    if fp and b_dir:
                        where_clause, fp_params = _filepath_where_clause(fp)
                        upd_cur = conn.execute(
                            f"UPDATE documents SET user_verified_target_path = ? WHERE {where_clause}",
                            (t_path, b_dir, *fp_params),
                        )
                        if upd_cur.rowcount == 0:
                            ins_hash = f_hash or self._pop_ephemeral_bypass_hash(
                                b_dir, fp
                            )
                            if not ins_hash:
                                disk_fp = os.path.join(b_dir, fp)
                                if os.path.isfile(disk_fp):
                                    from app.core.resilient_file_ops import (
                                        resilient_file_hash,
                                    )

                                    with contextlib.suppress(OSError, ValueError):
                                        ins_hash = resilient_file_hash(
                                            disk_fp, skip_media_tags=True
                                        )
                            conn.execute(
                                """
                                INSERT INTO documents (
                                    base_dir, filepath, file_hash, extracted_text,
                                    user_verified_target_path, user_verified_target_name
                                )
                                VALUES (?, ?, ?, NULL, ?, NULL)
                                ON CONFLICT(base_dir, filepath) DO UPDATE SET
                                    user_verified_target_path = excluded.user_verified_target_path
                                """,
                                (b_dir, fp, ins_hash, t_path),
                            )
                            inserted_missing_rows.append((b_dir, fp, ins_hash, t_path))
                        self._update_tfidf_on_verified_target_change(
                            conn,
                            b_dir,
                            fp,
                            t_path,
                            term_counts=precomputed_counts.get((b_dir, fp)),
                        )

                status_params = [
                    (entry["resolved_folder"], now, entry["item_id"])
                    for entry in normalized_entries
                ]
                conn.executemany(
                    """
                    UPDATE review_queue
                    SET status = 'approved',
                        resolved_folder = COALESCE(?, resolved_folder),
                        updated_at = ?
                    WHERE id = ?
                      AND status = 'pending'
                    """,
                    status_params,
                )

                updated: dict[int, dict[str, Any]] = {}
                all_ids = [entry["item_id"] for entry in normalized_entries]
                for offset in range(0, len(all_ids), chunk_size):
                    chunk = all_ids[offset : offset + chunk_size]
                    placeholders = ",".join("?" for _ in chunk)
                    rows = conn.execute(
                        f"""
                        SELECT {self._REVIEW_QUEUE_SELECT_COLS}
                        FROM review_queue
                        WHERE id IN ({placeholders})
                        """,
                        chunk,
                    ).fetchall()
                    for row in rows:
                        item = self._row_to_review_queue_item(row)
                        updated[int(item["id"])] = item
                return updated

        updated_items = self.worker.execute_write(_write)

        if inserted_missing_rows:
            with self._cache_lock:
                for b_dir, fp, ins_hash, t_path in inserted_missing_rows:
                    if (
                        self._cached_base_dir == b_dir
                        and self._cached_documents is not None
                    ):
                        doc_tuple = (fp, None, ins_hash, t_path)
                        if hasattr(
                            self._cached_documents, "__setitem__"
                        ) and not isinstance(self._cached_documents, list):
                            self._cached_documents[fp] = doc_tuple
                        elif isinstance(self._cached_documents, list):
                            for i, r in enumerate(self._cached_documents):
                                if r[0] == fp or r[0].replace("\\", "/") == fp:
                                    self._cached_documents[i] = doc_tuple
                                    break
                            else:
                                self._cached_documents.append(doc_tuple)

        return updated_items
