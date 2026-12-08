"""CLI subcommand handler for transaction ledger status, reconciliation, and purging."""

from __future__ import annotations

import argparse
import json
import logging
import sys
from typing import TYPE_CHECKING, Any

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
    p_purge.add_argument(
        "--force",
        action="store_true",
        help="Bypass confirmation prompt when purging records",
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
            "Error: Missing ledger subcommand. Use 'status', 'reconcile', 'purge', or 'export'.",
            json_mode=is_json,
            exit_code=2,
        )

    from app.core.exceptions import AuditExportError

    quiet = getattr(args, "quiet", False)

    db = None
    lease = None
    ledger: MoveLedger | None = None
    if ledger_cmd != "export":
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

        elif ledger_cmd == "purge":
            assert ledger is not None
            session_id = getattr(args, "session_id", None)
            completed_only = getattr(args, "completed", False)
            failed_only = getattr(args, "failed", False)
            aborted_only = getattr(args, "aborted", False)
            force = getattr(args, "force", False)

            has_explicit_filter = (
                completed_only or failed_only or aborted_only or session_id is not None
            )

            if not has_explicit_filter and not force:
                if not sys.stdin.isatty():
                    emit_cli_error(
                        "Error: Purging transaction ledger records requires explicit flags or confirmation. Use --completed, --failed, --aborted, or --force.",
                        json_mode=is_json,
                        exit_code=1,
                    )
                response = input(
                    "Are you sure you want to purge transaction ledger records? [y/N]: "
                )
                if response.strip().lower() not in ("y", "yes"):
                    emit_cli_error(
                        "Purge operation cancelled.",
                        json_mode=is_json,
                        exit_code=1,
                    )

            if failed_only:
                ledger.purge_failed(session_id=session_id)
            elif aborted_only:
                ledger.purge_failed(session_id=session_id, status_filter="ABORTED")
            elif completed_only:
                ledger.purge_completed(session_id=session_id)
            elif session_id:
                ledger.purge_session(session_id)
            else:
                ledger.purge_completed()
                ledger.purge_failed()

            res = {
                "status": "success",
                "message": "Transaction ledger records purged successfully.",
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
