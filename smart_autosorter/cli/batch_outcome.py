"""Shared CLI exit codes and batch outcome resolution contract."""

from __future__ import annotations

from dataclasses import dataclass

EXIT_SUCCESS: int = 0
EXIT_FAILURE: int = 1
EXIT_USAGE_ERROR: int = 2
EXIT_PARTIAL_SUCCESS: int = 3

STATUS_SUCCESS: str = "success"
STATUS_PARTIAL_SUCCESS: str = "partial_success"
STATUS_FAILED: str = "failed"


@dataclass(frozen=True)
class BatchOutcome:
    """Resolved status and exit code for a batch CLI operation."""

    status: str
    exit_code: int
    succeeded_count: int
    failed_count: int


def resolve_batch_outcome(
    succeeded_count: int,
    failed_count: int,
) -> BatchOutcome:
    """Resolve the canonical status string and process exit code for a batch run.

    Parameters
    ----------
    succeeded_count : int
        Number of items or jobs that completed successfully.
    failed_count : int
        Number of items or jobs that failed.

    Returns
    -------
    BatchOutcome
        Resolved batch outcome enforcing the shared CLI exit contract:
        ``0`` (``'success'``) when ``failed_count <= 0``,
        ``3`` (``'partial_success'``) when both successes and failures occurred,
        and ``1`` (``'failed'``) when failures occurred with zero successes.
    """
    norm_succeeded = max(0, int(succeeded_count))
    norm_failed = max(0, int(failed_count))
    if norm_failed == 0:
        return BatchOutcome(
            status=STATUS_SUCCESS,
            exit_code=EXIT_SUCCESS,
            succeeded_count=norm_succeeded,
            failed_count=0,
        )
    if norm_succeeded > 0:
        return BatchOutcome(
            status=STATUS_PARTIAL_SUCCESS,
            exit_code=EXIT_PARTIAL_SUCCESS,
            succeeded_count=norm_succeeded,
            failed_count=norm_failed,
        )
    return BatchOutcome(
        status=STATUS_FAILED,
        exit_code=EXIT_FAILURE,
        succeeded_count=0,
        failed_count=norm_failed,
    )


def build_ledger_retry_hint(session_id: str | None = None) -> str:
    """Build a consistent ``ledger retry`` recovery hint for failed move batches.

    Parameters
    ----------
    session_id : str | None, optional
        Move ledger session identifier when available.

    Returns
    -------
    str
        Actionable recovery hint string suitable for JSON payloads and stderr output.
    """
    retry_cmd = (
        f"smart-autosorter ledger retry --session-id {session_id}"
        if session_id
        else "smart-autosorter ledger retry --latest"
    )
    return f"Run '{retry_cmd}' to retry failed moves."


__all__ = [
    "EXIT_SUCCESS",
    "EXIT_FAILURE",
    "EXIT_USAGE_ERROR",
    "EXIT_PARTIAL_SUCCESS",
    "STATUS_SUCCESS",
    "STATUS_PARTIAL_SUCCESS",
    "STATUS_FAILED",
    "BatchOutcome",
    "resolve_batch_outcome",
    "build_ledger_retry_hint",
]
