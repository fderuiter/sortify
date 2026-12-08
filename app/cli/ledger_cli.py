"""CLI subcommand handler for transaction ledger status, reconciliation, retry, and purging."""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from typing import TYPE_CHECKING, Any

from app.cli.confirmation import add_confirmation_args, require_confirmation
from app.cli.error_emitter import emit_cli_error
from app.cli.settings_args import build_global_subparser_parent

if TYPE_CHECKING:
    from app.config import AppSettings
    from app.core.moves import MoveLedger

logger = logging.getLogger(__name__)


def __getattr__(name: str) -> Any:
    """Lazily expose core ledger symbols for backward-compatible patching."""
    if name == "MoveLedger":
        from app.core.moves import MoveLedger

        return MoveLedger
    if name == "AuditExportError":
        from app.core.exceptions import AuditExportError

        return AuditExportError
    if name == "AppSettings":
        from app.config import AppSettings

        return AppSettings
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def _norm_path(path: str) -> str:
    """Normalize a filesystem path for cross-entry ledger matching."""
    return os.path.normcase(os.path.abspath(path)) if path else ""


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
) -> list[dict[str, Any]]:
    """Filter failed ledger entries to unresolved items that lack a newer verified move."""
    if not pending_failed:
        return []

    from app.core.moves import EXPORTED_TO_TRASH, VERIFIED

    max_verified_seq: dict[tuple[str, str], int] = {}
    seen_sessions: set[str] = set()
    for entry in pending_failed:
        sid = str(entry.get("session_id") or "")
        if not sid or sid in seen_sessions:
            continue
        seen_sessions.add(sid)
        for move in ledger.list_moves(sid):
            if move.state in (VERIFIED, EXPORTED_TO_TRASH):
                key = (sid, _norm_path(move.src))
                prev = max_verified_seq.get(key, -1)
                if move.seq > prev:
                    max_verified_seq[key] = move.seq

    unresolved: list[dict[str, Any]] = []
    for entry in pending_failed:
        sid = str(entry.get("session_id") or "")
        src = str(entry.get("source_path") or "")
        seq = int(entry.get("seq", -1))
        if max_verified_seq.get((sid, _norm_path(src)), -1) > seq:
            continue
        unresolved.append(entry)

    if entry_ids:
        wanted = {str(eid).strip() for eid in entry_ids if str(eid).strip()}
        unresolved = [e for e in unresolved if str(e.get("entry_id") or "") in wanted]
    else:
        # Keep only the latest failed row per (session_id, source_path) so repeated
        # prior failures for the same file are retried once per invocation.
        latest_by_src: dict[tuple[str, str], dict[str, Any]] = {}
        order: list[tuple[str, str]] = []
        for entry in unresolved:
            key = (
                str(entry.get("session_id") or ""),
                _norm_path(str(entry.get("source_path") or "")),
            )
            if key not in latest_by_src:
                order.append(key)
            latest_by_src[key] = entry
        unresolved = [latest_by_src[k] for k in order]

    if latest and unresolved:
        latest_sid = str(unresolved[-1].get("session_id") or "")
        unresolved = [
            e for e in unresolved if str(e.get("session_id") or "") == latest_sid
        ]

    return unresolved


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

    p_reconcile = ledger_subparsers.add_parser(
        "reconcile",
        parents=[build_global_subparser_parent()],
        help="Execute automated headless reconciliation for interrupted file moves",
    )
    add_ledger_common(p_reconcile)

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
    p_retry.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview eligible failed entries without moving files or writing to the ledger",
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
    if ledger_cmd not in ("export", "retry"):
        ledger_db_path = getattr(args, "ledger_db", None)
        if ledger_db_path is None:
            from app.core.services import acquire_services

            lease = acquire_services()
            db = lease.db
            ledger = lease.history.moves
        else:
            move_ledger_cls = globals().get("MoveLedger")
            if move_ledger_cls is None:
                from app.core.moves import MoveLedger as move_ledger_cls

            ledger = move_ledger_cls(
                db_path=ledger_db_path, auto_init=(ledger_cmd != "status")
            )

    try:
        if ledger_cmd == "status":
            assert ledger is not None
            session_id = getattr(args, "session_id", None)
            failed_only = getattr(args, "failed", False)
            aborted_only = getattr(args, "aborted", False)

            include_failed = not failed_only and not aborted_only
            pending = ledger.get_pending_entries(
                session_id=session_id,
                failed_only=failed_only,
                aborted_only=aborted_only,
                include_failed=include_failed,
            )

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
                    if aborted_only:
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
                    reason_str = f" | Reason: {reason}" if reason else ""
                    print(
                        f"  [{entry.get('status')}] {entry.get('entry_id')} | "
                        f"Source: {entry.get('source_path')} -> Dest: {entry.get('dest_path')}"
                        f"{reason_str}"
                    )

            sys.exit(0)

        elif ledger_cmd == "reconcile":
            assert ledger is not None
            sync_warning: str | None = None
            if lease is None:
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
            ledger_db_path = getattr(args, "ledger_db", None)

            if latest and session_id:
                emit_cli_error(
                    "Error: Cannot combine --latest and --session-id.",
                    error_code="INVALID_ARGUMENT",
                    hint="Specify either --session-id <id> or --latest, not both.",
                    json_mode=is_json,
                    exit_code=2,
                )

            if dry_run:
                if ledger_db_path is None:
                    from app.config import get_app_dir
                    from app.core.store import STORE_FILENAME

                    ro_db_path = str(get_app_dir() / STORE_FILENAME)
                else:
                    ro_db_path = ledger_db_path

                if os.path.exists(ro_db_path):
                    move_ledger_cls = globals().get("MoveLedger")
                    if move_ledger_cls is None:
                        from app.core.moves import MoveLedger as move_ledger_cls

                    ro_ledger = move_ledger_cls(db_path=ro_db_path, auto_init=False)
                    raw_failed = ro_ledger.get_pending_entries(
                        session_id=session_id,
                        failed_only=True,
                    )
                    eligible = _filter_unresolved_failed_entries(
                        ro_ledger,
                        raw_failed,
                        entry_ids=entry_ids,
                        latest=latest,
                    )
                else:
                    eligible = []

                res = {
                    "status": "success",
                    "dry_run": True,
                    "eligible_count": len(eligible),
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
                    for entry in eligible:
                        reason = entry.get("failure_reason")
                        reason_str = f" | Reason: {reason}" if reason else ""
                        print(
                            f"  [{entry.get('status')}] {entry.get('entry_id')} | "
                            f"Source: {entry.get('source_path')} -> Dest: {entry.get('dest_path')}"
                            f"{reason_str}"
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
            )

            if not eligible:
                res = {
                    "status": "success",
                    "dry_run": False,
                    "retried_count": 0,
                    "verified_count": 0,
                    "failed_count": 0,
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
                sys.exit(0)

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
                        hint="Wait for the active sort or daemon run to finish, then re-run 'smart-autosorter ledger retry'.",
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
                        }
                    )

            failed_count = len(failed_results)
            if failed_count == 0:
                retry_status = "success"
                exit_code = 0
            elif total_verified > 0:
                retry_status = "partial_success"
                exit_code = 3
            else:
                retry_status = "failed"
                exit_code = 1

            res = {
                "status": retry_status,
                "dry_run": False,
                "retried_count": total_retried,
                "verified_count": total_verified,
                "failed_count": failed_count,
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
                for item in failed_results:
                    print(
                        f"  Failed: {item['source']}: {item['reason']}",
                        file=sys.stderr,
                    )

            sys.exit(exit_code)

        elif ledger_cmd == "purge":
            assert ledger is not None
            session_id = getattr(args, "session_id", None)
            completed_only = getattr(args, "completed", False)
            failed_only = getattr(args, "failed", False)
            aborted_only = getattr(args, "aborted", False)
            force = bool(getattr(args, "force", False))
            assume_yes = bool(getattr(args, "yes", False))
            dry_run = bool(getattr(args, "dry_run", False))

            if failed_only:
                scope_desc = (
                    f"failed ledger records for session '{session_id}'"
                    if session_id
                    else "all failed ledger records"
                )
                matching_count = ledger.count_purge_failed(session_id=session_id)
            elif aborted_only:
                scope_desc = (
                    f"aborted ledger records for session '{session_id}'"
                    if session_id
                    else "all aborted ledger records"
                )
                matching_count = ledger.count_purge_failed(
                    session_id=session_id, status_filter="ABORTED"
                )
            elif completed_only:
                scope_desc = (
                    f"completed ledger records for session '{session_id}'"
                    if session_id
                    else "all completed ledger records"
                )
                matching_count = ledger.count_purge_completed(session_id=session_id)
            elif session_id:
                scope_desc = f"all ledger records for session '{session_id}'"
                matching_count = ledger.count_purge_session(session_id)
            else:
                scope_desc = "all completed and failed ledger records"
                matching_count = ledger.count_purge_all()

            if dry_run:
                res = {
                    "status": "success",
                    "dry_run": True,
                    "message": (
                        f"Dry-run: would purge {matching_count} record(s) ({scope_desc})."
                    ),
                    "matching_count": matching_count,
                    "session_id": session_id,
                    "completed_only": completed_only,
                    "failed_only": failed_only,
                    "aborted_only": aborted_only,
                }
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
                    "completed_only": completed_only,
                    "failed_only": failed_only,
                    "aborted_only": aborted_only,
                },
            )

            if failed_only:
                purged_count = ledger.purge_failed(session_id=session_id)
            elif aborted_only:
                purged_count = ledger.purge_failed(
                    session_id=session_id, status_filter="ABORTED"
                )
            elif completed_only:
                purged_count = ledger.purge_completed(session_id=session_id)
            elif session_id:
                purged_count = ledger.purge_session(session_id)
            else:
                purged_count = ledger.purge_completed() + ledger.purge_failed()

            res = {
                "status": "success",
                "message": "Transaction ledger records purged successfully.",
                "purged_count": purged_count,
                "session_id": session_id,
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
