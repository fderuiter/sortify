"""Shared lightweight JSON payload builder for CLI ``--dry-run`` commands."""

from __future__ import annotations

from typing import Any

from app.cli.batch_outcome import STATUS_SUCCESS, resolve_batch_outcome


def build_dry_run_payload(
    *,
    succeeded_count: int | None = None,
    failed_count: int = 0,
    **fields: Any,
) -> dict[str, Any]:
    """Build a standardized non-past-tense JSON envelope for ``--dry-run`` commands.

    Parameters
    ----------
    succeeded_count : int | None, optional
        Number of previewed items that would succeed. When provided (or when
        ``failed_count > 0``), ``status`` is resolved via
        :func:`app.cli.batch_outcome.resolve_batch_outcome`.
    failed_count : int, optional
        Number of previewed items that would fail (default ``0``).
    **fields : Any
        Additional command-specific payload fields.

    Returns
    -------
    dict[str, Any]
        JSON-serializable dictionary containing canonical ``"status"``
        (``"success"``, ``"partial_success"``, or ``"failed"``),
        ``"dry_run": True``, and all supplied command-specific fields.
    """
    if succeeded_count is not None or failed_count > 0:
        outcome = resolve_batch_outcome(
            succeeded_count=succeeded_count or 0,
            failed_count=failed_count,
        )
        status = outcome.status
    else:
        status = STATUS_SUCCESS

    payload: dict[str, Any] = {
        "status": status,
        "dry_run": True,
    }
    for key, value in fields.items():
        if key not in ("status", "dry_run"):
            payload[key] = value
    return payload


__all__ = ["build_dry_run_payload"]
