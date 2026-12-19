"""Shared failure taxonomy, retryability, and remediation classifier for move and rollback errors."""

from __future__ import annotations

import errno
from dataclasses import dataclass

# Structured failure codes shared by MoveLedger, move_retry, CLI, audit reports, and rollback UI.
LOCKED_FILE = "LOCKED_FILE"
PERMISSION_DENIED = "PERMISSION_DENIED"
MISSING_SOURCE = "MISSING_SOURCE"
DESTINATION_CONFLICT = "DESTINATION_CONFLICT"
HASH_MISMATCH = "HASH_MISMATCH"
BOUNDARY_VIOLATION = "BOUNDARY_VIOLATION"
ABORTED = "ABORTED"
UNKNOWN = "UNKNOWN"

STRUCTURED_RECOVERY_CODES: tuple[str, ...] = (
    LOCKED_FILE,
    PERMISSION_DENIED,
    MISSING_SOURCE,
    DESTINATION_CONFLICT,
    HASH_MISMATCH,
    BOUNDARY_VIOLATION,
    ABORTED,
    UNKNOWN,
)

# Legacy MoveLedger status codes mapped into canonical recovery codes.
_LEGACY_CODE_ALIASES: dict[str, str] = {
    "FAILED_MISSING": MISSING_SOURCE,
    "FAILED_CONFLICT": DESTINATION_CONFLICT,
    "ABORTED": ABORTED,
}

_WINERROR_LOCKED: frozenset[int] = frozenset(
    {32, 33}
)  # ERROR_SHARING_VIOLATION, ERROR_LOCK_VIOLATION
_WINERROR_PERMISSION: frozenset[int] = frozenset({5})  # ERROR_ACCESS_DENIED
_WINERROR_MISSING: frozenset[int] = frozenset(
    {2, 3}
)  # ERROR_FILE_NOT_FOUND, ERROR_PATH_NOT_FOUND
_WINERROR_CONFLICT: frozenset[int] = frozenset(
    {80, 183}
)  # ERROR_FILE_EXISTS, ERROR_ALREADY_EXISTS


@dataclass(frozen=True, slots=True)
class FailureClassification:
    """Structured failure classification with retryability and plain-language remediation."""

    code: str
    category: str
    retryable: bool
    remediation: str
    remediation_steps: tuple[str, ...]


_MOVE_SPEC: dict[str, FailureClassification] = {
    LOCKED_FILE: FailureClassification(
        code=LOCKED_FILE,
        category="Locked File",
        retryable=True,
        remediation="Close any application using this file and retry the move.",
        remediation_steps=(
            "Close editors, viewers, or sync clients that have the file open.",
            "Wait for any active sort or daemon run to finish, then retry.",
        ),
    ),
    PERMISSION_DENIED: FailureClassification(
        code=PERMISSION_DENIED,
        category="Permission Denied",
        retryable=True,
        remediation="Grant read/write permissions on the source and destination folders, then retry.",
        remediation_steps=(
            "Verify your user account has read/write access to both source and destination folders.",
            "Remove read-only attributes or adjust ACLs/ownership, then retry.",
        ),
    ),
    MISSING_SOURCE: FailureClassification(
        code=MISSING_SOURCE,
        category="Missing Source",
        retryable=False,
        remediation="Confirm whether the file was moved or deleted externally; restore it or reset the entry before retrying.",
        remediation_steps=(
            "Check if the source file was manually moved, renamed, or deleted.",
            "If restored, reset this dead-letter entry to re-enable retry; otherwise purge it.",
        ),
    ),
    DESTINATION_CONFLICT: FailureClassification(
        code=DESTINATION_CONFLICT,
        category="Destination Conflict",
        retryable=False,
        remediation="Inspect the conflicting file at the destination and rename or remove it before retrying.",
        remediation_steps=(
            "Compare the source file with the existing file at the destination path.",
            "Rename, merge, or remove the conflicting destination file, then reset and retry if needed.",
        ),
    ),
    HASH_MISMATCH: FailureClassification(
        code=HASH_MISMATCH,
        category="Hash Mismatch",
        retryable=False,
        remediation="Verify file integrity manually; the file changed during or after the move.",
        remediation_steps=(
            "Inspect both source and destination copies to confirm the file was not modified or corrupted.",
            "Re-run a fresh scan after verifying file integrity rather than blindly retrying.",
        ),
    ),
    BOUNDARY_VIOLATION: FailureClassification(
        code=BOUNDARY_VIOLATION,
        category="Boundary Violation",
        retryable=False,
        remediation="Review the destination path; Sortify blocked a move outside the target base directory.",
        remediation_steps=(
            "Check folder rules or manual path edits for relative traversal or out-of-scope targets.",
            "Correct the destination rule inside the workspace root and run a new sort.",
        ),
    ),
    ABORTED: FailureClassification(
        code=ABORTED,
        category="Move Aborted",
        retryable=True,
        remediation="The move was aborted before changing files on disk; retry when ready.",
        remediation_steps=(
            "Confirm the source file is still in place.",
            "Retry the move from the Audit Report or via 'sortify ledger retry'.",
        ),
    ),
    UNKNOWN: FailureClassification(
        code=UNKNOWN,
        category="Unknown Error",
        retryable=True,
        remediation="Inspect the error message and diagnostic logs, resolve the underlying issue, and retry.",
        remediation_steps=(
            "Review the error details and check disk space and filesystem health.",
            "Export scrubbed diagnostics if the error persists after retrying.",
        ),
    ),
}

_ROLLBACK_SPEC: dict[str, FailureClassification] = {
    LOCKED_FILE: FailureClassification(
        code=LOCKED_FILE,
        category="Locked File",
        retryable=True,
        remediation="Close applications holding the sorted files open, then retry undo or use Review Selective Undo.",
        remediation_steps=(
            "Close any applications using files in the sorted directory.",
            "Re-run undo or choose Review Selective Undo to restore unlocked files first.",
        ),
    ),
    PERMISSION_DENIED: FailureClassification(
        code=PERMISSION_DENIED,
        category="Permission Denied",
        retryable=True,
        remediation="Check folder permissions on the original and sorted paths, or use Review Selective Undo.",
        remediation_steps=(
            "Ensure you have write permissions to both the sorted and original directories.",
            "Use Review Selective Undo to restore accessible files while resolving permissions.",
        ),
    ),
    MISSING_SOURCE: FailureClassification(
        code=MISSING_SOURCE,
        category="Missing Target",
        retryable=False,
        remediation="Use Retry Skipping Missing to restore remaining files, or open Review Selective Undo to inspect missing targets.",
        remediation_steps=(
            "Choose Retry Skipping Missing to skip missing targets and restore the remaining files.",
            "Or choose Review Selective Undo to inspect each step before restoring.",
        ),
    ),
    DESTINATION_CONFLICT: FailureClassification(
        code=DESTINATION_CONFLICT,
        category="Destination Conflict",
        retryable=False,
        remediation="A file already exists at the original path; use Review Selective Undo to restore clean files first.",
        remediation_steps=(
            "Choose Review Selective Undo to restore unmodified, conflict-free files.",
            "Move or rename the conflicting file at the original path before restoring the remaining item.",
        ),
    ),
    HASH_MISMATCH: FailureClassification(
        code=HASH_MISMATCH,
        category="Hash Mismatch",
        retryable=False,
        remediation="One or more sorted files were modified after sorting; use Review Selective Undo to restore clean files only.",
        remediation_steps=(
            "Choose Review Selective Undo to pre-select only clean, unmodified files.",
            "Inspect modified files manually before deciding whether to move them back.",
        ),
    ),
    BOUNDARY_VIOLATION: FailureClassification(
        code=BOUNDARY_VIOLATION,
        category="Boundary Violation",
        retryable=False,
        remediation="Rollback blocked a path outside the session directory; use Review Selective Undo to inspect safe steps.",
        remediation_steps=(
            "Choose Review Selective Undo to restore valid in-scope files.",
            "Export scrubbed diagnostics if unexpected path boundaries appear.",
        ),
    ),
    ABORTED: FailureClassification(
        code=ABORTED,
        category="Rollback Aborted",
        retryable=True,
        remediation="Rollback stopped before finishing; use Review Selective Undo to inspect remaining steps.",
        remediation_steps=(
            "Choose Review Selective Undo to inspect which files still need restoration.",
            "Retry undo once the workspace is idle.",
        ),
    ),
    UNKNOWN: FailureClassification(
        code=UNKNOWN,
        category="Rollback Error",
        retryable=True,
        remediation="Review remaining files with Review Selective Undo or export scrubbed diagnostics for troubleshooting.",
        remediation_steps=(
            "Choose Review Selective Undo to inspect per-file pre-flight status.",
            "Export scrubbed diagnostics if the rollback error persists.",
        ),
    ),
}


def _extract_structured_prefix(text: str) -> str | None:
    """Return canonical failure code if ``text`` starts with a structured prefix."""
    stripped = text.strip()
    if not stripped:
        return None
    for prefix in (*STRUCTURED_RECOVERY_CODES, *_LEGACY_CODE_ALIASES.keys()):
        if stripped == prefix or stripped.startswith(f"{prefix}:"):
            return _LEGACY_CODE_ALIASES.get(prefix, prefix)
    return None


def _classify_exception_type(exc: BaseException, message_lower: str) -> str | None:
    """Classify a concrete Python exception instance using type, errno, and winerror."""
    exc_name = type(exc).__name__
    if exc_name == "FolderBusyError":
        return LOCKED_FILE

    winerror = getattr(exc, "winerror", None)
    if isinstance(winerror, int):
        if winerror in _WINERROR_LOCKED:
            return LOCKED_FILE
        if winerror in _WINERROR_PERMISSION:
            return PERMISSION_DENIED
        if winerror in _WINERROR_MISSING:
            return MISSING_SOURCE
        if winerror in _WINERROR_CONFLICT:
            return DESTINATION_CONFLICT

    err_no = getattr(exc, "errno", None)
    if isinstance(err_no, int):
        if err_no in (errno.EBUSY, errno.EAGAIN, getattr(errno, "ETXTBSY", -1)):
            return LOCKED_FILE
        if err_no in (errno.EACCES, errno.EPERM, errno.EROFS):
            if _looks_like_lock_message(message_lower):
                return LOCKED_FILE
            return PERMISSION_DENIED
        if err_no == errno.ENOENT:
            return MISSING_SOURCE
        if err_no == errno.EEXIST:
            return DESTINATION_CONFLICT

    if isinstance(exc, FileNotFoundError):
        return MISSING_SOURCE
    if isinstance(exc, FileExistsError):
        return DESTINATION_CONFLICT
    if isinstance(exc, PermissionError):
        if _looks_like_lock_message(message_lower):
            return LOCKED_FILE
        return PERMISSION_DENIED
    return None


def _looks_like_lock_message(message_lower: str) -> bool:
    """Return True when an error string indicates a file or folder lock contention."""
    lock_markers = (
        "being used by another process",
        "sharing violation",
        "lock violation",
        "file is locked",
        "file locked",
        "resource temporarily unavailable",
        "device or resource busy",
        "text file busy",
        "folder is currently busy",
        "folder busy",
        "winerror 32",
        "winerror 33",
    )
    return any(marker in message_lower for marker in lock_markers)


def _classify_message_text(message_lower: str) -> str:
    """Classify a plain-text error message into a canonical failure code."""
    if not message_lower:
        return UNKNOWN

    if any(
        marker in message_lower
        for marker in (
            "boundary violation",
            "attempts to escape",
            "outside target base",
            "outside base directory",
            "path traversal",
            "directory traversal",
            "escapes workspace",
        )
    ):
        return BOUNDARY_VIOLATION

    if any(
        marker in message_lower
        for marker in (
            "hash mismatch",
            "sha-256",
            "sha256",
            "checksum mismatch",
            "checksum",
            "modified since",
            "digest mismatch",
        )
    ):
        return HASH_MISMATCH

    if _looks_like_lock_message(message_lower):
        return LOCKED_FILE

    if any(
        marker in message_lower
        for marker in (
            "permission denied",
            "access is denied",
            "access denied",
            "operation not permitted",
            "read-only file system",
            "read-only",
            "winerror 5",
        )
    ):
        return PERMISSION_DENIED

    if any(
        marker in message_lower
        for marker in (
            "destination file exists",
            "already exists",
            "file exists",
            "collision",
            "conflict",
            "winerror 80",
            "winerror 183",
        )
    ):
        return DESTINATION_CONFLICT

    if any(
        marker in message_lower
        for marker in (
            "no such file",
            "does not exist",
            "not found",
            "missing target",
            "missing source",
            "missing file",
            "neither source nor destination",
            "cannot find the file",
            "cannot find the path",
            "winerror 2",
            "winerror 3",
        )
    ):
        return MISSING_SOURCE

    if "aborted" in message_lower:
        return ABORTED

    return UNKNOWN


def classify_recovery_error(
    error: BaseException | str | None,
    *,
    context: str = "move",
    missing_count: int = 0,
) -> FailureClassification:
    """Classify a move or rollback error into a structured code, retryability flag, and remediation.

    Parameters
    ----------
    error : BaseException | str | None
        Exception instance or plain/structured error message to classify.
    context : str, optional
        Either ``"move"`` (default) or ``"rollback"`` to tailor remediation guidance.
    missing_count : int, optional
        Number of missing targets observed during rollback, used as a hint when
        the error text itself is generic.

    Returns
    -------
    FailureClassification
        Structured classification with code, category, retryable flag, and remediation.
    """
    specs = _ROLLBACK_SPEC if context == "rollback" else _MOVE_SPEC
    raw_text = str(error or "").strip()
    message_lower = raw_text.lower()

    code = _extract_structured_prefix(raw_text)
    if code is None and isinstance(error, BaseException):
        code = _classify_exception_type(error, message_lower)
    if code is None:
        code = _classify_message_text(message_lower)
    if code == UNKNOWN and context == "rollback" and missing_count > 0:
        code = MISSING_SOURCE

    return specs.get(code, specs[UNKNOWN])


def classify_move_error(error: BaseException | str | None) -> FailureClassification:
    """Classify a file move or retry error."""
    return classify_recovery_error(error, context="move")


def classify_rollback_error(
    error: BaseException | str | None, *, missing_count: int = 0
) -> FailureClassification:
    """Classify a session rollback/undo error with rollback-specific recovery guidance."""
    return classify_recovery_error(
        error, context="rollback", missing_count=missing_count
    )


def get_classification_for_code(
    code: str | None, *, context: str = "move"
) -> FailureClassification:
    """Return the :class:`FailureClassification` for a canonical or legacy failure code."""
    specs = _ROLLBACK_SPEC if context == "rollback" else _MOVE_SPEC
    normalized = str(code or "").strip().upper()
    canonical = _LEGACY_CODE_ALIASES.get(normalized, normalized)
    return specs.get(canonical, specs[UNKNOWN])
