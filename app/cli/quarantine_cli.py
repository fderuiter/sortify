"""CLI subcommand handler for compliance quarantine staging, inspection, and release."""

from __future__ import annotations

import argparse
import json
import logging
import sys
from collections.abc import Callable
from typing import TYPE_CHECKING, Any, NoReturn

from app.cli.batch_outcome import resolve_batch_outcome
from app.cli.confirmation import add_confirmation_args, require_confirmation
from app.cli.error_emitter import emit_cli_error
from app.cli.settings_args import build_global_subparser_parent

if TYPE_CHECKING:
    from app.config import AppSettings

logger = logging.getLogger(__name__)


def __getattr__(name: str) -> Any:
    """Lazily expose quarantine services and config for backward-compatible patching."""
    if name == "QuarantineInterceptorService":
        from app.core.quarantine_interceptor import QuarantineInterceptorService

        return QuarantineInterceptorService
    if name == "acquire_services":
        from app.core.services import acquire_services

        return acquire_services
    if name in (
        "TERMINAL_QUARANTINE_STATES",
        "UI_VISIBLE_QUARANTINE_STATES",
        "VALID_QUARANTINE_STATES",
    ):
        from app.core import domain_contracts

        return getattr(domain_contracts, name)
    if name == "AppSettings":
        from app.config import AppSettings

        return AppSettings
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def _resolve_quarantine_service_cls() -> Any:
    """Resolve ``QuarantineInterceptorService``, honoring test monkeypatches."""
    override = globals().get("QuarantineInterceptorService")
    if override is not None:
        return override
    from app.core.quarantine_interceptor import QuarantineInterceptorService

    return QuarantineInterceptorService


def _resolve_acquire_services() -> Any:
    """Resolve ``acquire_services``, honoring test monkeypatches."""
    override = globals().get("acquire_services")
    if override is not None:
        return override
    from app.core.services import acquire_services

    return acquire_services


def _resolve_app_settings_cls() -> Any:
    """Resolve ``AppSettings``, honoring test monkeypatches."""
    override = globals().get("AppSettings")
    if override is not None:
        return override
    from app.config import AppSettings

    return AppSettings


def _process_single_item_fields(item: dict[str, Any]) -> dict[str, Any]:
    """Build single-item compatibility fields for ``quarantine process``."""
    fields: dict[str, Any] = {
        "result": item,
        "job_id": item.get("job_id"),
    }
    if "status" in item:
        fields["status_code"] = item.get("status")
    return fields


def _release_single_item_fields(item: dict[str, Any]) -> dict[str, Any]:
    """Build single-item compatibility fields for ``quarantine release``."""
    fields: dict[str, Any] = {
        "job_id": item.get("job_id"),
        "status_code": item.get("status"),
    }
    if "destination" in item:
        fields["destination"] = item.get("destination")
    return fields


def _dismiss_single_item_fields(item: dict[str, Any]) -> dict[str, Any]:
    """Build single-item compatibility fields for ``quarantine dismiss``."""
    fields: dict[str, Any] = {
        "job_id": item.get("job_id"),
        "status_code": item.get("status"),
    }
    if "destination" in item:
        fields["destination"] = item.get("destination")
    if "trashed_path" in item:
        fields["trashed_path"] = item.get("trashed_path")
    return fields


def _format_process_result_line(result: dict[str, Any]) -> str:
    """Format a single ``quarantine process`` result line for stderr output."""
    st = result.get("status", "UNKNOWN")
    jid = result.get("job_id", "")
    if st in ("FAILED", "ERROR"):
        return f"  [{st}] {jid}: {result.get('error')}"
    return f"  [{st}] {jid}"


def _format_release_result_line(result: dict[str, Any]) -> str:
    """Format a single ``quarantine release`` result line for stderr output."""
    st = result.get("status", "UNKNOWN")
    jid = result.get("job_id", "")
    dest = result.get("destination", "")
    if st == "RELEASED":
        return f"  [{st}] {jid} -> {dest}"
    return f"  [{st}] {jid}: {result.get('error') or result.get('details')}"


def _format_dismiss_result_line(result: dict[str, Any]) -> str:
    """Format a single ``quarantine dismiss`` result line for stderr output."""
    st = result.get("status", "UNKNOWN")
    jid = result.get("job_id", "")
    if st == "DISMISSED":
        dest = result.get("destination")
        trashed = result.get("trashed_path")
        if dest:
            return f"  [{st}] {jid} -> {dest}"
        if trashed:
            return f"  [{st}] {jid} -> OS Trash ({trashed})"
        return f"  [{st}] {jid}"
    return f"  [{st}] {jid}: {result.get('error') or result.get('details')}"


def _execute_quarantine_batch(
    *,
    db: Any,
    settings: AppSettings | None,
    job_ids: list[str],
    is_json: bool,
    quiet: bool,
    run_batch: Callable[[Any], list[dict[str, Any]]],
    is_success: Callable[[dict[str, Any]], bool],
    format_summary: Callable[[int, int], str],
    format_result_line: Callable[[dict[str, Any]], str],
    error_log_message: str,
    error_prefix: str,
    service_kwargs: dict[str, Any] | None = None,
    extra_envelope: dict[str, Any] | None = None,
    single_item_fields: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
) -> NoReturn:
    """Execute a quarantine batch action, emit output, and exit with the resolved code."""
    from app.cli import json_default

    active_settings = (
        settings if settings is not None else _resolve_app_settings_cls()()
    )
    service = _resolve_quarantine_service_cls()(
        db=db,
        runtime_settings=active_settings,
        **(service_kwargs or {}),
    )
    try:
        results = run_batch(service)
        success_count = sum(1 for r in results if is_success(r))
        batch_outcome = resolve_batch_outcome(
            succeeded_count=success_count,
            failed_count=max(0, len(job_ids) - success_count),
        )
        res: dict[str, Any] = {
            "status": batch_outcome.status,
            "count": len(results),
            **(extra_envelope or {}),
            "results": results,
        }
        if len(results) == 1 and single_item_fields is not None:
            res.update(single_item_fields(results[0]))

        if is_json:
            sys.stdout.write(json.dumps(res, indent=2, default=json_default) + "\n")
            sys.stdout.flush()
        else:
            if not quiet:
                print(format_summary(success_count, len(job_ids)), file=sys.stderr)
            for r in results:
                print(format_result_line(r), file=sys.stderr)

        sys.exit(batch_outcome.exit_code)
    except Exception as e:
        logger.debug(error_log_message, exc_info=True)
        emit_cli_error(
            f"{error_prefix}: {e}",
            json_mode=is_json,
            exit_code=1,
        )


def register_subparser(subparsers: argparse._SubParsersAction) -> None:
    """Register quarantine subcommand group."""
    parser_quarantine = subparsers.add_parser(
        "quarantine",
        parents=[build_global_subparser_parent()],
        help="Manage compliance quarantine staging, inspection, and release",
    )
    quarantine_subparsers = parser_quarantine.add_subparsers(
        dest="quarantine_command", help="Quarantine subcommands"
    )

    def add_quarantine_common(p: argparse.ArgumentParser) -> None:
        p.add_argument(
            "--db-path",
            type=str,
            default=None,
            help="Path to database file",
        )

    # list
    p_list = quarantine_subparsers.add_parser(
        "list",
        parents=[build_global_subparser_parent()],
        help="List staged and quarantined compliance items",
    )
    add_quarantine_common(p_list)
    p_list.add_argument(
        "--status",
        type=str,
        default=None,
        help=(
            "Filter items by quarantine status "
            "(ACTIVE, ALL, STAGED, QUARANTINED, MANUAL_REVIEW_REQUIRED, "
            "IN_INSPECTION, REDACTED, ARCHIVED, UNARCHIVED, RELEASED, DISMISSED)"
        ),
    )
    p_list.add_argument(
        "--base-dir",
        type=str,
        default=None,
        help="Filter items by base directory",
    )

    # inspect
    p_inspect = quarantine_subparsers.add_parser(
        "inspect",
        parents=[build_global_subparser_parent()],
        help="Inspect a specific quarantine job record and audit trail",
    )
    add_quarantine_common(p_inspect)
    p_inspect.add_argument(
        "job_id_pos",
        nargs="?",
        default=None,
        metavar="JOB_ID",
        help="Quarantine job ID",
    )
    p_inspect.add_argument(
        "--job-id",
        type=str,
        default=None,
        help="Quarantine job ID",
    )

    # process
    p_process = quarantine_subparsers.add_parser(
        "process",
        parents=[build_global_subparser_parent()],
        help="Trigger forensic scanning and policy evaluation for quarantine jobs",
    )
    add_quarantine_common(p_process)
    p_process.add_argument(
        "job_ids_pos",
        nargs="*",
        default=[],
        metavar="JOB_ID",
        help="Quarantine job ID(s)",
    )
    p_process.add_argument(
        "--job-id",
        type=str,
        default=None,
        help="Quarantine job ID",
    )
    p_process.add_argument(
        "--job-ids",
        type=str,
        default=None,
        help="Comma-separated list of quarantine job IDs",
    )
    p_process.add_argument(
        "--timeout",
        type=float,
        default=300.0,
        help="Forensic scan timeout in seconds (default 300.0)",
    )

    # release
    p_release = quarantine_subparsers.add_parser(
        "release",
        parents=[build_global_subparser_parent()],
        help="Release quarantined items to destination directory",
    )
    add_quarantine_common(p_release)
    p_release.add_argument(
        "job_ids_pos",
        nargs="*",
        default=[],
        metavar="JOB_ID",
        help="Quarantine job ID(s)",
    )
    p_release.add_argument(
        "--job-id",
        type=str,
        default=None,
        help="Quarantine job ID",
    )
    p_release.add_argument(
        "--job-ids",
        type=str,
        default=None,
        help="Comma-separated list of quarantine job IDs",
    )
    p_release.add_argument(
        "--dest-dir",
        type=str,
        default=None,
        help="Target destination directory for released file",
    )
    p_release.add_argument(
        "--conflict-policy",
        type=str,
        choices=["rename", "skip", "overwrite"],
        default=None,
        help="Conflict resolution policy when destination file exists (rename, skip, overwrite; default: configured CONFLICT_POLICY or rename)",
    )
    p_release.add_argument(
        "--allow-external-dest",
        action="store_true",
        default=False,
        help="Allow release destination outside base directory boundary",
    )

    # dismiss
    p_dismiss = quarantine_subparsers.add_parser(
        "dismiss",
        parents=[build_global_subparser_parent()],
        help="Dismiss quarantine items with explicit file disposition (restore source or move to OS Trash)",
    )
    add_quarantine_common(p_dismiss)
    p_dismiss.add_argument(
        "job_ids_pos",
        nargs="*",
        default=[],
        metavar="JOB_ID",
        help="Quarantine job ID(s)",
    )
    p_dismiss.add_argument(
        "--job-id",
        type=str,
        default=None,
        help="Quarantine job ID",
    )
    p_dismiss.add_argument(
        "--job-ids",
        type=str,
        default=None,
        help="Comma-separated list of quarantine job IDs",
    )
    p_dismiss.add_argument(
        "--restore-source",
        action="store_true",
        default=False,
        help="Restore staged file to its original source path before dismissing (default)",
    )
    p_dismiss.add_argument(
        "--trash",
        action="store_true",
        default=False,
        help="Move staged copy to OS Trash before dismissing",
    )
    add_confirmation_args(
        p_dismiss,
        yes_help="Confirm destructive --trash dismissal without prompting",
        dry_run_help="Preview quarantine items that would be dismissed without modifying files or database",
    )


def handle_quarantine_command(args: argparse.Namespace, settings: AppSettings) -> bool:
    """Handle quarantine subcommand execution. Returns True if handled."""
    if getattr(args, "subcommand", None) != "quarantine":
        return False

    is_json = getattr(args, "json", False)
    quarantine_cmd = getattr(args, "quarantine_command", None)
    if not quarantine_cmd:
        emit_cli_error(
            "Error: Missing quarantine subcommand. Use 'list', 'inspect', 'process', 'release', or 'dismiss'.",
            json_mode=is_json,
            exit_code=2,
        )

    acquire_services_fn = _resolve_acquire_services()
    lease = acquire_services_fn(db_path=getattr(args, "db_path", None))
    db = lease.db

    from app.cli import json_default
    from app.core.domain_contracts import (
        TERMINAL_QUARANTINE_STATES,
        UI_VISIBLE_QUARANTINE_STATES,
        VALID_QUARANTINE_STATES,
    )

    quiet = getattr(args, "quiet", False)
    is_json = getattr(args, "json", False)

    def resolve_job_ids(args_obj: argparse.Namespace) -> list[str]:
        job_ids: list[str] = []

        pos_val = getattr(args_obj, "job_ids_pos", None) or getattr(
            args_obj, "job_id_pos", None
        )
        if isinstance(pos_val, list):
            for item in pos_val:
                if item:
                    job_ids.extend(
                        [x.strip() for x in str(item).split(",") if x.strip()]
                    )
        elif isinstance(pos_val, str) and pos_val:
            job_ids.extend([x.strip() for x in pos_val.split(",") if x.strip()])

        kw_val = getattr(args_obj, "job_ids", None)
        if isinstance(kw_val, list):
            for item in kw_val:
                if item:
                    job_ids.extend(
                        [x.strip() for x in str(item).split(",") if x.strip()]
                    )
        elif isinstance(kw_val, str) and kw_val:
            job_ids.extend([x.strip() for x in kw_val.split(",") if x.strip()])

        single_kw = getattr(args_obj, "job_id", None)
        if isinstance(single_kw, str) and single_kw:
            job_ids.extend([x.strip() for x in single_kw.split(",") if x.strip()])

        unique_ids = list(dict.fromkeys(job_ids))
        if not unique_ids:
            emit_cli_error(
                "Error: Job ID is required. Specify <job_id ...> or --job-ids <job_ids>.",
                json_mode=is_json,
                exit_code=2,
            )
        return unique_ids

    try:
        if quarantine_cmd == "list":
            base_dir = getattr(args, "base_dir", None)
            status_filter = getattr(args, "status", None)
            status_upper = None

            if status_filter:
                status_upper = status_filter.upper()
                if (
                    status_upper not in ("ACTIVE", "ALL")
                    and status_upper not in VALID_QUARANTINE_STATES
                ):
                    allowed_str = ", ".join(
                        ["ACTIVE", "ALL", *UI_VISIBLE_QUARANTINE_STATES]
                    )
                    emit_cli_error(
                        f"Error: Invalid quarantine status '{status_filter}'. Allowed statuses: {allowed_str}.",
                        json_mode=is_json,
                        exit_code=1,
                    )

            db_status_arg = (
                status_upper if status_upper not in (None, "ACTIVE", "ALL") else None
            )
            if base_dir:
                records = db.get_quarantine_records_by_base_dir(
                    base_dir, status=db_status_arg
                )
            else:
                records = db.get_all_quarantine_records()
                if db_status_arg:
                    records = [
                        r
                        for r in records
                        if (r.get("status") or "").upper() == db_status_arg
                    ]

            if status_upper == "ACTIVE":
                records = [
                    r
                    for r in records
                    if (r.get("status") or "").upper() not in TERMINAL_QUARANTINE_STATES
                ]

            res = {
                "status": "success",
                "count": len(records),
                "items": records,
            }

            if is_json:
                sys.stdout.write(json.dumps(res, indent=2, default=json_default) + "\n")
                sys.stdout.flush()
            else:
                if not quiet:
                    print(f"Quarantine Staging: {len(records)} record(s) found.")
                for r in records:
                    print(
                        f"  [{r.get('status')}] {r.get('job_id')} | "
                        f"Original: {r.get('original_filepath')} | Staged: {r.get('staged_filepath')}"
                    )

            sys.exit(0)

        elif quarantine_cmd == "inspect":
            job_ids = resolve_job_ids(args)
            job_id = job_ids[0]
            record = db.get_quarantine_record(job_id)

            if not record:
                emit_cli_error(
                    f"Error: Quarantine record not found for job ID '{job_id}'.",
                    json_mode=is_json,
                    exit_code=1,
                    extra={"job_id": job_id},
                )

            res = {
                "status": "success",
                "record": record,
            }

            if is_json:
                sys.stdout.write(json.dumps(res, indent=2, default=json_default) + "\n")
                sys.stdout.flush()
            else:
                print(f"Quarantine Job Record: {job_id}")
                print(f"  Status: {record.get('status')}")
                print(f"  Base Dir: {record.get('base_dir')}")
                print(f"  Original Filepath: {record.get('original_filepath')}")
                print(f"  Staged Filepath: {record.get('staged_filepath')}")
                print(f"  Policy Action: {record.get('policy_action')}")
                if record.get("error_message"):
                    print(f"  Error Message: {record.get('error_message')}")

                audit_log = record.get("audit_log", [])
                if audit_log:
                    print("  Audit Log:")
                    for entry in audit_log:
                        print(f"    - [{entry.get('status')}] {entry.get('details')}")

            sys.exit(0)

        elif quarantine_cmd == "process":
            job_ids = resolve_job_ids(args)
            timeout = getattr(args, "timeout", 300.0)
            _execute_quarantine_batch(
                db=db,
                settings=settings,
                job_ids=job_ids,
                is_json=is_json,
                quiet=quiet,
                service_kwargs={"worker_timeout": timeout},
                run_batch=lambda svc: svc.process_quarantine_batch(
                    job_ids, timeout_override=timeout
                ),
                is_success=lambda r: (
                    (r.get("status") or "").upper() not in ("FAILED", "ERROR")
                ),
                single_item_fields=_process_single_item_fields,
                format_summary=lambda ok, total: (
                    f"Quarantine batch process complete: {ok}/{total} processed successfully."
                ),
                format_result_line=_format_process_result_line,
                error_log_message="Quarantine batch process failed",
                error_prefix="Error processing quarantine batch",
            )

        elif quarantine_cmd == "release":
            job_ids = resolve_job_ids(args)
            dest_dir_override = getattr(args, "dest_dir", None)
            conflict_policy = getattr(args, "conflict_policy", None)
            allow_external = getattr(args, "allow_external_dest", False)
            _execute_quarantine_batch(
                db=db,
                settings=settings,
                job_ids=job_ids,
                is_json=is_json,
                quiet=quiet,
                run_batch=lambda svc: svc.release_quarantine_batch(
                    job_ids,
                    dest_dir=dest_dir_override,
                    conflict_policy=conflict_policy,
                    allow_external=allow_external,
                ),
                is_success=lambda r: r.get("status") == "RELEASED",
                single_item_fields=_release_single_item_fields,
                format_summary=lambda ok, total: (
                    f"Quarantine batch release complete: {ok}/{total} released successfully."
                ),
                format_result_line=_format_release_result_line,
                error_log_message="Quarantine batch release failed",
                error_prefix="Error releasing quarantine batch",
            )

        elif quarantine_cmd == "dismiss":
            job_ids = resolve_job_ids(args)
            restore_source = bool(getattr(args, "restore_source", False))
            use_trash = bool(getattr(args, "trash", False))
            assume_yes = bool(getattr(args, "yes", False))
            dry_run = bool(getattr(args, "dry_run", False))

            if restore_source and use_trash:
                emit_cli_error(
                    "Error: Cannot specify both --restore-source and --trash.",
                    json_mode=is_json,
                    exit_code=2,
                )

            disposition = "trash" if use_trash else "restore"

            preview_items: list[dict[str, Any]] = []
            preview_lines: list[str] = []
            if dry_run or disposition == "trash":
                for jid in job_ids:
                    rec = (
                        db.get_quarantine_record(jid)
                        if hasattr(db, "get_quarantine_record")
                        else None
                    )
                    if isinstance(rec, dict):
                        item_preview = {
                            "job_id": jid,
                            "status": rec.get("status", "UNKNOWN"),
                            "disposition": disposition,
                            "original_filepath": rec.get("original_filepath"),
                            "staged_filepath": rec.get("staged_filepath"),
                        }
                        path_hint = (
                            rec.get("staged_filepath")
                            or rec.get("original_filepath")
                            or ""
                        )
                        suffix = f" ({path_hint})" if path_hint else ""
                        preview_lines.append(
                            f"  [{item_preview['status']}] {jid}{suffix}"
                        )
                    else:
                        item_preview = {
                            "job_id": jid,
                            "status": "UNKNOWN",
                            "disposition": disposition,
                        }
                        preview_lines.append(f"  {jid}")
                    preview_items.append(item_preview)

            if dry_run:
                res: dict[str, Any] = {
                    "status": "success",
                    "dry_run": True,
                    "count": len(preview_items),
                    "disposition": disposition,
                    "results": preview_items,
                }
                if len(preview_items) == 1:
                    res["job_id"] = preview_items[0]["job_id"]
                    res["status_code"] = preview_items[0]["status"]

                if is_json:
                    sys.stdout.write(
                        json.dumps(res, indent=2, default=json_default) + "\n"
                    )
                    sys.stdout.flush()
                else:
                    if not quiet:
                        action_label = (
                            "move to OS Trash and mark DISMISSED"
                            if disposition == "trash"
                            else "restore to original source and mark DISMISSED"
                        )
                        print(
                            f"Dry-run: would {action_label} for {len(preview_items)} quarantine item(s):",
                            file=sys.stderr,
                        )
                    for line in preview_lines:
                        print(line, file=sys.stderr)
                sys.exit(0)

            if disposition == "trash":
                require_confirmation(
                    f"Move {len(job_ids)} staged quarantine item(s) to OS Trash "
                    "and mark DISMISSED permanently? [y/N]: ",
                    args=args,
                    settings=settings,
                    confirmed=assume_yes,
                    is_json=is_json,
                    non_interactive_message=(
                        "Destructive --trash dismissal requires --yes in non-interactive mode."
                    ),
                    hint="Re-run with --yes (-y) to confirm trashing, or --dry-run to preview.",
                    cancel_message="Quarantine dismiss cancelled.",
                    preview_lines=[
                        f"Quarantine items to trash ({len(job_ids)}):",
                        *preview_lines,
                    ],
                    quiet=quiet,
                    extra={"count": len(job_ids), "disposition": disposition},
                )

            _execute_quarantine_batch(
                db=db,
                settings=settings,
                job_ids=job_ids,
                is_json=is_json,
                quiet=quiet,
                run_batch=lambda svc: svc.dismiss_quarantine_batch(
                    job_ids, disposition=disposition
                ),
                is_success=lambda r: r.get("status") == "DISMISSED",
                extra_envelope={"disposition": disposition},
                single_item_fields=_dismiss_single_item_fields,
                format_summary=lambda ok, total: (
                    f"Quarantine batch dismiss complete: {ok}/{total} dismissed successfully."
                ),
                format_result_line=_format_dismiss_result_line,
                error_log_message="Quarantine batch dismiss failed",
                error_prefix="Error dismissing quarantine batch",
            )

    finally:
        lease.close()

    return True
