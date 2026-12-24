"""CLI subcommand handler for transaction ledger status, reconciliation, retry, and purging."""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from typing import TYPE_CHECKING, Any

from app.cli.batch_outcome import resolve_batch_outcome
from app.cli.confirmation import add_confirmation_args, require_confirmation
from app.cli.dry_run import build_dry_run_payload
from app.cli.error_emitter import emit_cli_error
from app.cli.settings_args import build_global_subparser_parent

if TYPE_CHECKING:
    from app.config import AppSettings
    from app.core.moves import MoveLedger

logger = logging.getLogger(__name__)


def _resolve_entry_base_dir(entry: dict[str, Any]) -> str:
    """Resolve an effective base directory for a ledger entry."""
    base_dir = str(entry.get("base_dir") or "").strip()
    if base_dir:
        return base_dir
    src = str(entry.get("source_path") or "").strip()
    dst = str(entry.get("dest_path") or "").strip()
    if src and dst and os.path.isabs(src) and os.path.isabs(dst):
        try:
            common = os.path.commonpath([src, dst])
            if common:
                return common
        except ValueError:
            pass
    if src:
        return os.path.dirname(os.path.abspath(src))
    if dst:
        return os.path.dirname(os.path.abspath(dst))
    return ""


def _filter_unresolved_failed_entries(
    ledger: MoveLedger,
    pending_failed: list[dict[str, Any]],
    *,
    entry_ids: list[str] | None = None,
    latest: bool = False,
    include_dead_letter: bool = False,
    dead_letter_only: bool = False,
) -> list[dict[str, Any]]:
    """Filter failed ledger entries to unresolved items that lack a newer verified move."""
    from app.core.moves import filter_unresolved_failed_entries

    return filter_unresolved_failed_entries(
        ledger,
        pending_failed,
        entry_ids=entry_ids,
        latest=latest,
        include_dead_letter=include_dead_letter,
        dead_letter_only=dead_letter_only,
    )


def register_subparser(subparsers: argparse._SubParsersAction) -> None:
    """Register ledger subcommand group."""
    parser_ledger = subparsers.add_parser(
        "ledger",
        parents=[build_global_subparser_parent()],
        help="Manage transaction ledger entries and automated reconciliation",
    )
    ledger_subparsers = parser_ledger.add_subparsers(
        dest="ledger_command", help="Ledger subcommands"
    )

    def add_ledger_common(p: argparse.ArgumentParser) -> None:
        p.add_argument(
            "--ledger-db",
            type=str,
            default=None,
            help="Path to sidecar transaction ledger database file",
        )

    p_status = ledger_subparsers.add_parser(
        "status",
        parents=[build_global_subparser_parent()],
        help="Display incomplete or pending transaction ledger entries",
    )
    add_ledger_common(p_status)
    p_status.add_argument(
        "--session-id",
        type=str,
        default=None,
        help="Filter pending entries by session ID",
    )
    p_status.add_argument(
        "--failed",
        action="store_true",
        help="Filter for failed and aborted transaction records",
    )
    p_status.add_argument(
        "--aborted",
        action="store_true",
        help="Filter specifically for aborted transaction records",
    )
    p_status.add_argument(
        "--dead-letter",
        action="store_true",
        help="Filter specifically for dead-lettered failed transaction records",
    )

    p_reconcile = ledger_subparsers.add_parser(
        "reconcile",
        parents=[build_global_subparser_parent()],
        help="Execute automated headless reconciliation for interrupted file moves",
    )
    add_ledger_common(p_reconcile)
    add_confirmation_args(
        p_reconcile,
        yes_help="Confirm transaction ledger reconciliation without prompting",
        dry_run_help="Preview incomplete ledger transactions that would be reconciled without modifying files or database",
    )

    p_retry = ledger_subparsers.add_parser(
        "retry",
        parents=[build_global_subparser_parent()],
        help="Retry unresolved failed file moves with MoveLedger journaling and SHA-256 verification",
    )
    add_ledger_common(p_retry)
    p_retry.add_argument(
        "--session-id",
        type=str,
        default=None,
        help="Retry failed entries for a specific session ID",
    )
    p_retry.add_argument(
        "--latest",
        action="store_true",
        help="Retry failed entries from the most recent session with unresolved failures",
    )
    p_retry.add_argument(
        "--entry-id",
        action="append",
        default=None,
        help="Retry a specific failed ledger entry ID (repeatable, e.g. <session_id>:<seq>)",
    )
    add_confirmation_args(
        p_retry,
        yes_help="Confirm retrying failed moves or resetting dead-letter entries without prompting",
        dry_run_help="Preview eligible failed or dead-letter entries without moving files or writing to the ledger",
    )
    p_retry.add_argument(
        "--dead-letter",
        action="store_true",
        help="List dead-lettered failed entries with classified causes and remediation steps without retrying",
    )
    p_retry.add_argument(
        "--reset-dead-letter",
        action="store_true",
        help="Reset matching dead-lettered entries (clearing retry count and dead-letter mark) for a fresh retry",
    )

    p_purge = ledger_subparsers.add_parser(
        "purge",
        parents=[build_global_subparser_parent()],
        help="Purge completed or session transaction ledger records",
    )
    add_ledger_common(p_purge)
    p_purge.add_argument(
        "--session-id",
        type=str,
        default=None,
        help="Purge entries for a specific session ID",
    )
    p_purge.add_argument(
        "--completed",
        action="store_true",
        help="Purge all completed transaction records",
    )
    p_purge.add_argument(
        "--failed",
        action="store_true",
        help="Purge all failed and aborted transaction records",
    )
    p_purge.add_argument(
        "--aborted",
        action="store_true",
        help="Purge all aborted transaction records",
    )
    add_confirmation_args(
        p_purge,
        yes_help="Confirm purging matching ledger records without prompting",
        dry_run_help="Preview matching ledger record count without deleting records",
    )
    p_purge.add_argument(
        "--force",
        action="store_true",
        help="Alias for --yes; bypass confirmation prompt when purging records",
    )

    p_export = ledger_subparsers.add_parser(
        "export",
        parents=[build_global_subparser_parent()],
        help="Export session history transaction records as CSV or JSON audit log",
    )
    add_ledger_common(p_export)
    p_export.add_argument(
        "--session-id",
        type=str,
        default=None,
        help="Export entries for a specific session ID",
    )
    p_export.add_argument(
        "-o",
        "--output",
        type=str,
        default=None,
        help="Output file path for exported audit log",
    )
    p_export.add_argument(
        "-f",
        "--format",
        type=str,
        choices=["csv", "json"],
        default=None,
        help="Audit log export format (csv or json)",
    )
    p_export.add_argument(
        "--csv",
        action="store_true",
        help="Export audit log in CSV format",
    )


def handle_ledger_command(args: argparse.Namespace, settings: AppSettings) -> bool:
    """Handle ledger subcommand execution. Returns True if handled."""
    if getattr(args, "subcommand", None) != "ledger":
        return False

    is_json = getattr(args, "json", False)
    ledger_cmd = getattr(args, "ledger_command", None)
    if not ledger_cmd:
        emit_cli_error(
            "Error: Missing ledger subcommand. Use 'status', 'reconcile', 'retry', 'purge', or 'export'.",
            json_mode=is_json,
            exit_code=2,
        )

    from app.core.exceptions import AuditExportError

    quiet = getattr(args, "quiet", False)

    db = None
    lease = None
    ledger: MoveLedger | None = None
    if ledger_cmd not in ("export", "retry", "reconcile"):
        ledger_db_path = getattr(args, "ledger_db", None)
        if ledger_db_path is None:
            from app.core.services import acquire_services

            lease = acquire_services()
            db = lease.db
            ledger = lease.history.moves
        else:
            from app.core.moves import MoveLedger

            ledger = MoveLedger(
                db_path=ledger_db_path, auto_init=(ledger_cmd != "status")
            )

    try:
        if ledger_cmd == "status":
            assert ledger is not None
            session_id = getattr(args, "session_id", None)
            failed_only = getattr(args, "failed", False)
            aborted_only = getattr(args, "aborted", False)
            dead_letter_only = bool(getattr(args, "dead_letter", False))

            include_failed = (
                not failed_only and not aborted_only and not dead_letter_only
            )
            pending = ledger.get_pending_entries(
                session_id=session_id,
                failed_only=failed_only or dead_letter_only,
                aborted_only=aborted_only,
                include_failed=include_failed,
            )
            if dead_letter_only:
                pending = [
                    e
                    for e in pending
                    if e.get("dead_lettered_at") is not None
                    or bool(e.get("is_dead_letter"))
                ]

            res = {
                "status": "success",
                "count": len(pending),
                "pending_entries": pending,
            }

            if is_json:
                sys.stdout.write(json.dumps(res, indent=2) + "\n")
                sys.stdout.flush()
            else:
                if not quiet:
                    if dead_letter_only:
                        label = "dead-lettered"
                    elif aborted_only:
                        label = "aborted"
                    elif failed_only:
                        label = "failed or aborted"
                    else:
                        label = "pending, incomplete, or failed"
                    print(
                        f"Transaction Ledger Status: {len(pending)} {label} entry(ies)."
                    )
                for entry in pending:
                    reason = entry.get("failure_reason")
                    f_code = entry.get("failure_code")
                    f_cat = entry.get("failure_category")
                    remediation = entry.get("remediation")
                    retry_cnt = int(entry.get("retry_count") or 0)
                    dl_tag = " [DEAD-LETTER]" if entry.get("is_dead_letter") else ""
                    cat_str = f" | Cause: {f_cat} ({f_code})" if f_code else ""
                    retry_str = f" | Retries: {retry_cnt}" if retry_cnt > 0 else ""
                    reason_str = f" | Reason: {reason}" if reason else ""
                    hint_str = f" | Next: {remediation}" if remediation else ""
                    print(
                        f"  [{entry.get('status')}]{dl_tag} {entry.get('entry_id')} | "
                        f"Source: {entry.get('source_path')} -> Dest: {entry.get('dest_path')}"
                        f"{cat_str}{retry_str}{reason_str}{hint_str}"
                    )

            sys.exit(0)

        elif ledger_cmd == "reconcile":
            dry_run = bool(getattr(args, "dry_run", False))
            assume_yes = bool(getattr(args, "yes", False))
            ledger_db_path = getattr(args, "ledger_db", None)

            if ledger_db_path is None:
                from app.config import get_app_dir
                from app.core.store import STORE_FILENAME

                ro_db_path = str(get_app_dir() / STORE_FILENAME)
            else:
                ro_db_path = ledger_db_path

            preview: dict[str, Any]
            if os.path.exists(ro_db_path):
                from app.core.moves import MoveLedger

                ro_ledger = MoveLedger(db_path=ro_db_path, auto_init=False)
                preview = ro_ledger.reconcile_incomplete_transactions(dry_run=True)
            else:
                preview = {
                    "total_incomplete": 0,
                    "reconcilable_count": 0,
                    "locked_skipped_count": 0,
                    "pending_moves_count": 0,
                    "displaced_restorations_count": 0,
                    "duplicate_removals_count": 0,
                    "conflicts_count": 0,
                    "missing_count": 0,
                    "entries": [],
                }

            reconcilable_count = int(preview["reconcilable_count"])
            summary_parts: list[str] = []
            if preview["pending_moves_count"] > 0:
                summary_parts.append(
                    f"{preview['pending_moves_count']} pending move(s)"
                )
            if preview["displaced_restorations_count"] > 0:
                summary_parts.append(
                    f"{preview['displaced_restorations_count']} displaced restoration(s)"
                )
            if preview["duplicate_removals_count"] > 0:
                summary_parts.append(
                    f"{preview['duplicate_removals_count']} duplicate removal(s)"
                )
            if preview["conflicts_count"] > 0:
                summary_parts.append(f"{preview['conflicts_count']} conflict(s)")
            if preview["missing_count"] > 0:
                summary_parts.append(f"{preview['missing_count']} missing")
            summary_detail = f" ({', '.join(summary_parts)})" if summary_parts else ""

            if dry_run:
                res = build_dry_run_payload(
                    reconciled_count=0,
                    reconcilable_count=reconcilable_count,
                    total_incomplete=preview["total_incomplete"],
                    locked_skipped_count=preview["locked_skipped_count"],
                    pending_moves_count=preview["pending_moves_count"],
                    displaced_restorations_count=preview[
                        "displaced_restorations_count"
                    ],
                    duplicate_removals_count=preview["duplicate_removals_count"],
                    conflicts_count=preview["conflicts_count"],
                    missing_count=preview["missing_count"],
                    entries=preview["entries"],
                )
                if is_json:
                    sys.stdout.write(json.dumps(res, indent=2) + "\n")
                    sys.stdout.flush()
                else:
                    if not quiet:
                        print(
                            f"Dry run: {reconcilable_count} incomplete ledger entry(ies) "
                            f"would be reconciled{summary_detail}.",
                            file=sys.stderr,
                        )
                    for entry in preview["entries"]:
                        print(
                            f"  [{entry.get('action')}] {entry.get('entry_id')} | "
                            f"Source: {entry.get('source_path')} -> Dest: {entry.get('dest_path')}",
                            file=sys.stderr,
                        )
                sys.exit(0)

            if reconcilable_count > 0:
                preview_lines = [
                    f"Incomplete ledger entries to reconcile ({reconcilable_count}){summary_detail}:",
                    *[
                        f"  [{entry.get('action')}] {entry.get('entry_id')}: "
                        f"{entry.get('source_path')} -> {entry.get('dest_path')}"
                        for entry in preview["entries"][:10]
                    ],
                ]
                if len(preview["entries"]) > 10:
                    preview_lines.append(
                        f"  ... and {len(preview['entries']) - 10} more"
                    )
                require_confirmation(
                    f"Reconcile {reconcilable_count} incomplete ledger entry(ies){summary_detail}? [y/N]: ",
                    args=args,
                    settings=settings,
                    confirmed=assume_yes,
                    is_json=is_json,
                    non_interactive_message=(
                        f"Reconciling {reconcilable_count} incomplete ledger entry(ies) "
                        "requires confirmation in non-interactive mode."
                    ),
                    hint="Re-run with --yes (-y) to confirm, or --dry-run to preview reconciliation actions.",
                    cancel_message="Ledger reconciliation cancelled.",
                    preview_lines=preview_lines,
                    quiet=quiet,
                    extra={
                        "reconcilable_count": reconcilable_count,
                        "pending_moves_count": preview["pending_moves_count"],
                        "displaced_restorations_count": preview[
                            "displaced_restorations_count"
                        ],
                        "duplicate_removals_count": preview["duplicate_removals_count"],
                    },
                )

            sync_warning: str | None = None
            if ledger_db_path is None:
                from app.core.services import acquire_services

                lease = acquire_services()
                db = lease.db
                ledger = lease.history.moves
            else:
                from app.core.moves import MoveLedger

                ledger = MoveLedger(db_path=ledger_db_path, auto_init=True)
                try:
                    from app.core.services import acquire_services

                    lease = acquire_services()
                    db = lease.db
                except Exception as exc:
                    sync_warning = (
                        f"Could not open app store ({exc}); "
                        "skipping document path sync during reconciliation."
                    )
                    logger.warning(
                        "Failed to acquire app store services for ledger reconcile; skipping document path sync: %s",
                        exc,
                        exc_info=True,
                    )

            reconciled_count = ledger.reconcile_incomplete_transactions(db=db)

            res: dict[str, Any] = {
                "status": "success",
                "reconciled_count": reconciled_count,
            }
            if sync_warning is not None:
                res["warnings"] = [sync_warning]
                if not quiet:
                    print(f"Warning: {sync_warning}", file=sys.stderr)

            if is_json:
                sys.stdout.write(json.dumps(res, indent=2) + "\n")
                sys.stdout.flush()
            else:
                if not quiet:
                    print(
                        f"Transaction ledger reconciliation completed. Reconciled {reconciled_count} entry(ies).",
                        file=sys.stderr,
                    )

            sys.exit(0)

        elif ledger_cmd == "retry":
            session_id = getattr(args, "session_id", None)
            latest = bool(getattr(args, "latest", False))
            entry_ids = getattr(args, "entry_id", None)
            dry_run = bool(getattr(args, "dry_run", False))
            list_dead_letter = bool(getattr(args, "dead_letter", False))
            reset_dead_letter = bool(getattr(args, "reset_dead_letter", False))
            ledger_db_path = getattr(args, "ledger_db", None)

            if latest and session_id:
                emit_cli_error(
                    "Error: Cannot combine --latest and --session-id.",
                    error_code="INVALID_ARGUMENT",
                    hint="Specify either --session-id <id> or --latest, not both.",
                    json_mode=is_json,
                    exit_code=2,
                )

            if list_dead_letter and reset_dead_letter:
                emit_cli_error(
                    "Error: Cannot combine --dead-letter and --reset-dead-letter.",
                    error_code="INVALID_ARGUMENT",
                    hint="Use --dead-letter to inspect dead-letter entries or --reset-dead-letter to reset them.",
                    json_mode=is_json,
                    exit_code=2,
                )

            if list_dead_letter:
                if ledger_db_path is None:
                    from app.config import get_app_dir
                    from app.core.store import STORE_FILENAME

                    ro_db_path = str(get_app_dir() / STORE_FILENAME)
                else:
                    ro_db_path = ledger_db_path

                if os.path.exists(ro_db_path):
                    from app.core.moves import MoveLedger

                    ro_ledger = MoveLedger(db_path=ro_db_path, auto_init=False)
                    raw_failed = ro_ledger.get_pending_entries(
                        session_id=session_id,
                        failed_only=True,
                    )
                    dead_letters = _filter_unresolved_failed_entries(
                        ro_ledger,
                        raw_failed,
                        entry_ids=entry_ids,
                        latest=latest,
                        dead_letter_only=True,
                    )
                else:
                    dead_letters = []

                res = {
                    "status": "success",
                    "dead_letter_count": len(dead_letters),
                    "entries": dead_letters,
                }
                if is_json:
                    sys.stdout.write(json.dumps(res, indent=2) + "\n")
                    sys.stdout.flush()
                else:
                    if not quiet:
                        print(
                            f"Dead-lettered ledger entries: {len(dead_letters)} entry(ies).",
                            file=sys.stderr,
                        )
                    for entry in dead_letters:
                        f_code = entry.get("failure_code") or "UNKNOWN"
                        f_cat = entry.get("failure_category") or "Unknown Error"
                        retry_cnt = int(entry.get("retry_count") or 0)
                        reason = entry.get("failure_reason") or ""
                        remediation = entry.get("remediation") or ""
                        print(
                            f"  [DEAD-LETTER:{f_code}] {entry.get('entry_id')} | "
                            f"Cause: {f_cat} | Retries: {retry_cnt} | "
                            f"Source: {entry.get('source_path')} -> Dest: {entry.get('dest_path')}"
                            + (f" | Reason: {reason}" if reason else "")
                            + (f" | Next: {remediation}" if remediation else "")
                        )
                sys.exit(0)

            if reset_dead_letter:
                assume_yes = bool(getattr(args, "yes", False))
                if ledger_db_path is None:
                    from app.config import get_app_dir
                    from app.core.store import STORE_FILENAME

                    ro_db_path = str(get_app_dir() / STORE_FILENAME)
                else:
                    ro_db_path = ledger_db_path

                if os.path.exists(ro_db_path):
                    from app.core.moves import MoveLedger

                    ro_ledger = MoveLedger(db_path=ro_db_path, auto_init=False)
                    raw_failed = ro_ledger.get_pending_entries(
                        session_id=session_id,
                        failed_only=True,
                    )
                    matching_dead_letters = _filter_unresolved_failed_entries(
                        ro_ledger,
                        raw_failed,
                        entry_ids=entry_ids,
                        latest=latest,
                        dead_letter_only=True,
                    )
                else:
                    matching_dead_letters = []

                effective_session_id = session_id
                if latest and effective_session_id is None and matching_dead_letters:
                    effective_session_id = (
                        str(matching_dead_letters[-1].get("session_id") or "").strip()
                        or None
                    )

                if dry_run:
                    res = build_dry_run_payload(
                        would_reset_count=len(matching_dead_letters),
                        reset_count=len(matching_dead_letters),
                        matching_count=len(matching_dead_letters),
                        session_id=effective_session_id,
                        entry_ids=list(entry_ids) if entry_ids else [],
                        entries=matching_dead_letters,
                    )
                    if is_json:
                        sys.stdout.write(json.dumps(res, indent=2) + "\n")
                        sys.stdout.flush()
                    else:
                        if not quiet:
                            print(
                                f"Dry run: {len(matching_dead_letters)} dead-lettered ledger entry(ies) "
                                "would be reset for a fresh retry.",
                                file=sys.stderr,
                            )
                        for entry in matching_dead_letters:
                            print(
                                f"  [DEAD-LETTER] {entry.get('entry_id')} | "
                                f"Source: {entry.get('source_path')} -> Dest: {entry.get('dest_path')}",
                                file=sys.stderr,
                            )
                    sys.exit(0)

                if matching_dead_letters:
                    preview_lines = [
                        f"Dead-lettered entries to reset ({len(matching_dead_letters)}):",
                        *[
                            f"  [DEAD-LETTER] {entry.get('entry_id')}: "
                            f"{entry.get('source_path')} -> {entry.get('dest_path')}"
                            for entry in matching_dead_letters[:10]
                        ],
                    ]
                    if len(matching_dead_letters) > 10:
                        preview_lines.append(
                            f"  ... and {len(matching_dead_letters) - 10} more"
                        )
                    require_confirmation(
                        f"Reset {len(matching_dead_letters)} dead-lettered ledger entry(ies) "
                        "for a fresh retry? [y/N]: ",
                        args=args,
                        settings=settings,
                        confirmed=assume_yes,
                        is_json=is_json,
                        non_interactive_message=(
                            f"Resetting {len(matching_dead_letters)} dead-lettered ledger entry(ies) "
                            "requires confirmation in non-interactive mode."
                        ),
                        hint="Re-run with --yes (-y) to confirm, or --dry-run to preview matching dead-letter entries.",
                        cancel_message="Dead-letter reset cancelled.",
                        preview_lines=preview_lines,
                        quiet=quiet,
                        extra={
                            "matching_count": len(matching_dead_letters),
                            "session_id": effective_session_id,
                            "entry_ids": list(entry_ids) if entry_ids else [],
                        },
                    )

                    resolved_entry_ids = [
                        str(entry.get("entry_id") or "").strip()
                        for entry in matching_dead_letters
                        if str(entry.get("entry_id") or "").strip()
                    ]
                    from app.core.services import acquire_services

                    lease = (
                        acquire_services(db_path=ledger_db_path)
                        if ledger_db_path is not None
                        else acquire_services()
                    )
                    ledger = lease.history.moves
                    if resolved_entry_ids:
                        reset_count = ledger.reset_dead_letter_entries(
                            session_id=effective_session_id,
                            entry_ids=resolved_entry_ids,
                        )
                    elif effective_session_id is not None:
                        reset_count = ledger.reset_dead_letter_entries(
                            session_id=effective_session_id,
                            entry_ids=entry_ids,
                        )
                    else:
                        reset_count = 0
                else:
                    reset_count = 0

                res = {
                    "status": "success",
                    "reset_count": reset_count,
                    "session_id": effective_session_id,
                    "entry_ids": list(entry_ids) if entry_ids else [],
                }
                if is_json:
                    sys.stdout.write(json.dumps(res, indent=2) + "\n")
                    sys.stdout.flush()
                elif not quiet:
                    print(
                        f"Reset {reset_count} dead-lettered ledger entry(ies) for a fresh retry.",
                        file=sys.stderr,
                    )
                sys.exit(0)

            if dry_run:
                if ledger_db_path is None:
                    from app.config import get_app_dir
                    from app.core.store import STORE_FILENAME

                    ro_db_path = str(get_app_dir() / STORE_FILENAME)
                else:
                    ro_db_path = ledger_db_path

                if os.path.exists(ro_db_path):
                    from app.core.moves import MoveLedger

                    ro_ledger = MoveLedger(db_path=ro_db_path, auto_init=False)
                    raw_failed = ro_ledger.get_pending_entries(
                        session_id=session_id,
                        failed_only=True,
                    )
                    eligible = _filter_unresolved_failed_entries(
                        ro_ledger,
                        raw_failed,
                        entry_ids=entry_ids,
                        latest=latest,
                        include_dead_letter=False,
                    )
                    dead_letters = _filter_unresolved_failed_entries(
                        ro_ledger,
                        raw_failed,
                        entry_ids=entry_ids,
                        latest=latest,
                        dead_letter_only=True,
                    )
                else:
                    eligible = []
                    dead_letters = []

                res = {
                    "status": "success",
                    "dry_run": True,
                    "eligible_count": len(eligible),
                    "skipped_dead_letter_count": len(dead_letters),
                    "entries": eligible,
                }
                if is_json:
                    sys.stdout.write(json.dumps(res, indent=2) + "\n")
                    sys.stdout.flush()
                else:
                    if not quiet:
                        print(
                            f"Dry run: {len(eligible)} failed ledger entry(ies) eligible for retry.",
                            file=sys.stderr,
                        )
                        if dead_letters:
                            print(
                                f"Skipped {len(dead_letters)} dead-lettered entry(ies). "
                                "Run 'sortify ledger retry --dead-letter' to inspect or '--reset-dead-letter' to reset.",
                                file=sys.stderr,
                            )
                    for entry in eligible:
                        reason = entry.get("failure_reason")
                        f_code = entry.get("failure_code")
                        f_cat = entry.get("failure_category")
                        remediation = entry.get("remediation")
                        retry_cnt = int(entry.get("retry_count") or 0)
                        cat_str = f" | Cause: {f_cat} ({f_code})" if f_code else ""
                        retry_str = f" | Retries: {retry_cnt}" if retry_cnt > 0 else ""
                        reason_str = f" | Reason: {reason}" if reason else ""
                        hint_str = f" | Next: {remediation}" if remediation else ""
                        print(
                            f"  [{entry.get('status')}] {entry.get('entry_id')} | "
                            f"Source: {entry.get('source_path')} -> Dest: {entry.get('dest_path')}"
                            f"{cat_str}{retry_str}{reason_str}{hint_str}"
                        )
                sys.exit(0)

            from app.core.folder_lock import FolderBusyError
            from app.core.services import acquire_services
            from app.core.session import AppSession

            lease = (
                acquire_services(db_path=ledger_db_path)
                if ledger_db_path is not None
                else acquire_services()
            )
            ledger = lease.history.moves
            raw_failed = ledger.get_pending_entries(
                session_id=session_id,
                failed_only=True,
            )
            eligible = _filter_unresolved_failed_entries(
                ledger,
                raw_failed,
                entry_ids=entry_ids,
                latest=latest,
                include_dead_letter=False,
            )
            dead_letters = _filter_unresolved_failed_entries(
                ledger,
                raw_failed,
                entry_ids=entry_ids,
                latest=latest,
                dead_letter_only=True,
            )
            skipped_dead_letter_count = len(dead_letters)

            if not eligible:
                res = {
                    "status": "success",
                    "dry_run": False,
                    "retried_count": 0,
                    "verified_count": 0,
                    "failed_count": 0,
                    "skipped_dead_letter_count": skipped_dead_letter_count,
                    "failed": [],
                    "sessions": [],
                }
                if is_json:
                    sys.stdout.write(json.dumps(res, indent=2) + "\n")
                    sys.stdout.flush()
                elif not quiet:
                    print(
                        "No pending failed ledger entries to retry.",
                        file=sys.stderr,
                    )
                    if skipped_dead_letter_count > 0:
                        print(
                            f"Skipped {skipped_dead_letter_count} dead-lettered entry(ies). "
                            "Run 'sortify ledger retry --dead-letter' to inspect or '--reset-dead-letter' to reset.",
                            file=sys.stderr,
                        )
                sys.exit(0)

            assume_yes = bool(getattr(args, "yes", False))
            retry_preview_lines = [
                f"Failed moves to retry ({len(eligible)}):",
                *[
                    f"  [{entry.get('status')}] {entry.get('entry_id')}: "
                    f"{entry.get('source_path')} -> {entry.get('dest_path')}"
                    for entry in eligible[:10]
                ],
            ]
            if len(eligible) > 10:
                retry_preview_lines.append(f"  ... and {len(eligible) - 10} more")
            require_confirmation(
                f"Retry {len(eligible)} failed file move(s)? [y/N]: ",
                args=args,
                settings=settings,
                confirmed=assume_yes,
                is_json=is_json,
                non_interactive_message=(
                    f"Retrying {len(eligible)} failed ledger entry(ies) "
                    "requires confirmation in non-interactive mode."
                ),
                hint="Re-run with --yes (-y) to confirm, or --dry-run to preview eligible entries.",
                cancel_message="Ledger retry cancelled.",
                preview_lines=retry_preview_lines,
                quiet=quiet,
                extra={
                    "eligible_count": len(eligible),
                    "skipped_dead_letter_count": skipped_dead_letter_count,
                },
            )

            grouped: dict[tuple[str, str], list[dict[str, Any]]] = {}
            for entry in eligible:
                group_sid = str(entry.get("session_id") or "")
                group_base = _resolve_entry_base_dir(entry)
                grouped.setdefault((group_sid, group_base), []).append(entry)

            total_retried = 0
            total_verified = 0
            failed_results: list[dict[str, Any]] = []
            retried_sessions: list[str] = []

            for (group_sid, group_base), group_entries in grouped.items():
                retry_items = [
                    {
                        "entry_id": entry.get("entry_id"),
                        "session_id": group_sid or None,
                        "source_path": entry.get("source_path") or "",
                        "destination_path": entry.get("dest_path") or "",
                        "pre_hash": entry.get("file_hash") or "",
                        "retry_count": int(entry.get("retry_count") or 0),
                    }
                    for entry in group_entries
                ]
                retry_session = AppSession(
                    settings,
                    base_dir=group_base or None,
                    store=lease.store,
                )
                try:
                    retry_res = retry_session.retry_failed_moves(
                        retry_items,
                        session_id=group_sid or None,
                    )
                except FolderBusyError as busy_err:
                    emit_cli_error(
                        str(busy_err),
                        error_code="FOLDER_BUSY",
                        hint="Wait for the active sort or daemon run to finish, then re-run 'sortify ledger retry'.",
                        json_mode=is_json,
                        exit_code=1,
                    )
                finally:
                    retry_session.close()

                if group_sid and group_sid not in retried_sessions:
                    retried_sessions.append(group_sid)

                audit_report = (retry_res or {}).get("audit_report") or {}
                total_retried += len(retry_items)
                total_verified += int(audit_report.get("verified_pass_count", 0))
                for item in audit_report.get("failed_items") or []:
                    failed_results.append(
                        {
                            "session_id": group_sid or audit_report.get("session_id"),
                            "source": item.get("source_path") or "",
                            "destination": item.get("destination_path") or "",
                            "reason": (
                                item.get("error")
                                or item.get("error_description")
                                or "Retry failed"
                            ),
                            "failure_code": item.get("failure_code") or "UNKNOWN",
                            "failure_category": item.get("failure_category")
                            or "Unknown Error",
                            "remediation": item.get("remediation") or "",
                            "retry_count": int(item.get("retry_count") or 0),
                            "is_dead_letter": bool(item.get("is_dead_letter")),
                        }
                    )

            failed_count = len(failed_results)
            batch_outcome = resolve_batch_outcome(
                succeeded_count=total_verified,
                failed_count=failed_count,
            )
            retry_status = batch_outcome.status
            exit_code = batch_outcome.exit_code

            res = {
                "status": retry_status,
                "dry_run": False,
                "retried_count": total_retried,
                "verified_count": total_verified,
                "failed_count": failed_count,
                "skipped_dead_letter_count": skipped_dead_letter_count,
                "failed": failed_results,
                "sessions": retried_sessions,
            }

            if is_json:
                sys.stdout.write(json.dumps(res, indent=2) + "\n")
                sys.stdout.flush()
            else:
                if not quiet:
                    print(
                        f"Ledger retry finished ({retry_status}): "
                        f"{total_verified}/{total_retried} verified, {failed_count} failed.",
                        file=sys.stderr,
                    )
                    if skipped_dead_letter_count > 0:
                        print(
                            f"Skipped {skipped_dead_letter_count} dead-lettered entry(ies). "
                            "Run 'sortify ledger retry --dead-letter' to inspect or '--reset-dead-letter' to reset.",
                            file=sys.stderr,
                        )
                for item in failed_results:
                    dl_note = " [DEAD-LETTERED]" if item.get("is_dead_letter") else ""
                    f_code = item.get("failure_code") or "UNKNOWN"
                    remediation = item.get("remediation") or ""
                    hint_part = f" | Next: {remediation}" if remediation else ""
                    print(
                        f"  Failed [{f_code}]{dl_note}: {item['source']}: {item['reason']}{hint_part}",
                        file=sys.stderr,
                    )

            sys.exit(exit_code)

        elif ledger_cmd == "purge":
            assert ledger is not None
            session_id = getattr(args, "session_id", None)
            completed_only = bool(getattr(args, "completed", False))
            failed_only = bool(getattr(args, "failed", False))
            aborted_only = bool(getattr(args, "aborted", False))
            force = bool(getattr(args, "force", False))
            assume_yes = bool(getattr(args, "yes", False))
            dry_run = bool(getattr(args, "dry_run", False))

            selected_filters: list[str] = []
            if completed_only:
                selected_filters.append("completed")
            if failed_only:
                selected_filters.append("failed")
            if aborted_only:
                selected_filters.append("aborted")

            if selected_filters:
                filter_label = " and ".join(selected_filters)
                scope_desc = (
                    f"{filter_label} ledger records for session '{session_id}'"
                    if session_id
                    else f"all {filter_label} ledger records"
                )
            elif session_id:
                scope_desc = f"all ledger records for session '{session_id}'"
            else:
                scope_desc = "all completed and failed ledger records"

            matching_count = ledger.count_purge_by_filters(
                session_id=session_id,
                include_completed=completed_only,
                include_failed=failed_only,
                include_aborted=aborted_only,
            )

            if dry_run:
                res = build_dry_run_payload(
                    message=(
                        f"Dry-run: would purge {matching_count} record(s) ({scope_desc})."
                    ),
                    matching_count=matching_count,
                    session_id=session_id,
                    selected_filters=selected_filters,
                    completed_only=completed_only,
                    failed_only=failed_only,
                    aborted_only=aborted_only,
                )
                if is_json:
                    sys.stdout.write(json.dumps(res, indent=2) + "\n")
                    sys.stdout.flush()
                elif not quiet:
                    print(
                        f"Dry-run: would purge {matching_count} transaction ledger record(s) ({scope_desc}).",
                        file=sys.stderr,
                    )
                sys.exit(0)

            require_confirmation(
                f"Purge {matching_count} transaction ledger record(s) ({scope_desc})? [y/N]: ",
                args=args,
                settings=settings,
                confirmed=assume_yes or force,
                is_json=is_json,
                non_interactive_message=(
                    f"Purging {matching_count} transaction ledger record(s) ({scope_desc}) "
                    "requires confirmation in non-interactive mode."
                ),
                hint="Re-run with --yes (-y) or --force to confirm, or --dry-run to preview.",
                cancel_message="Purge operation cancelled.",
                preview_lines=[
                    f"Purge scope: {scope_desc} ({matching_count} matching record(s))."
                ],
                quiet=quiet,
                extra={
                    "matching_count": matching_count,
                    "session_id": session_id,
                    "selected_filters": selected_filters,
                    "completed_only": completed_only,
                    "failed_only": failed_only,
                    "aborted_only": aborted_only,
                },
            )

            purged_count = ledger.purge_by_filters(
                session_id=session_id,
                include_completed=completed_only,
                include_failed=failed_only,
                include_aborted=aborted_only,
            )

            res = {
                "status": "success",
                "message": "Transaction ledger records purged successfully.",
                "purged_count": purged_count,
                "session_id": session_id,
                "selected_filters": selected_filters,
                "completed_only": completed_only,
                "failed_only": failed_only,
                "aborted_only": aborted_only,
            }

            if is_json:
                sys.stdout.write(json.dumps(res, indent=2) + "\n")
                sys.stdout.flush()
            else:
                if not quiet:
                    print(
                        "Transaction ledger records purged successfully.",
                        file=sys.stderr,
                    )

            sys.exit(0)

        elif ledger_cmd == "export":
            session_id = getattr(args, "session_id", None)
            output_path = getattr(args, "output", None)
            fmt = getattr(args, "format", None)
            is_csv = getattr(args, "csv", False)
            ledger_db_path = getattr(args, "ledger_db", None)

            if is_csv and not fmt:
                fmt = "csv"

            if not output_path:
                ext = ".csv" if fmt == "csv" else ".json"
                output_path = f"audit_log_{session_id or 'all'}{ext}"

            from app.core.services import acquire_services

            lease = (
                acquire_services(db_path=ledger_db_path)
                if ledger_db_path
                else acquire_services()
            )
            try:
                history_mgr = lease.history
                export_res = history_mgr.export_audit_log(
                    output_path=output_path,
                    session_id=session_id,
                    format=fmt,
                )

                if is_json:
                    sys.stdout.write(json.dumps(export_res, indent=2) + "\n")
                    sys.stdout.flush()
                else:
                    if not quiet:
                        print(
                            f"Audit log exported ({export_res.get('format', '').upper()}) to '{output_path}'. {export_res.get('count', 0)} record(s) written.",
                            file=sys.stderr,
                        )
                sys.exit(0)
            except (ValueError, AuditExportError) as ve:
                emit_cli_error(
                    str(ve),
                    json_mode=is_json,
                    exit_code=1,
                )

    finally:
        if lease is not None:
            lease.close()

    return True
