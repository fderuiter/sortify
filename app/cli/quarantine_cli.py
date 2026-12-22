"""CLI subcommand handler for compliance quarantine staging, inspection, and release."""

from __future__ import annotations

import argparse
import json
import logging
import sys
from typing import TYPE_CHECKING, Any

from app.cli.batch_outcome import resolve_batch_outcome
from app.cli.confirmation import add_confirmation_args, require_confirmation
from app.cli.dry_run import build_dry_run_payload
from app.cli.error_emitter import emit_cli_error
from app.cli.settings_args import build_global_subparser_parent

if TYPE_CHECKING:
    from app.config import AppSettings

logger = logging.getLogger(__name__)


def __getattr__(name: str) -> Any:
    """Lazily expose quarantine services for backward-compatible patching."""
    if name == "QuarantineInterceptorService":
        from app.core.quarantine_interceptor import QuarantineInterceptorService

        return QuarantineInterceptorService
    if name == "acquire_services":
        from app.core.services import acquire_services

        return acquire_services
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
    add_confirmation_args(
        p_release,
        yes_help="Confirm releasing quarantined files without prompting",
        dry_run_help="Preview quarantined items that would be released without moving files or modifying the database",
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
            if settings is not None:
                active_settings = settings
            else:
                from app.config import AppSettings

                active_settings = AppSettings()

            service = _resolve_quarantine_service_cls()(
                db=db,
                worker_timeout=timeout,
                runtime_settings=active_settings,
            )
            try:
                results = service.process_quarantine_batch(
                    job_ids, timeout_override=timeout
                )
                success_count = sum(
                    1
                    for r in results
                    if (r.get("status") or "").upper() not in ("FAILED", "ERROR")
                )
                batch_outcome = resolve_batch_outcome(
                    succeeded_count=success_count,
                    failed_count=max(0, len(job_ids) - success_count),
                )
                res = {
                    "status": batch_outcome.status,
                    "count": len(results),
                    "results": results,
                }
                if len(results) == 1:
                    res["result"] = results[0]
                    res["job_id"] = results[0].get("job_id")
                    if "status" in results[0]:
                        res["status_code"] = results[0].get("status")

                if is_json:
                    sys.stdout.write(
                        json.dumps(res, indent=2, default=json_default) + "\n"
                    )
                    sys.stdout.flush()
                else:
                    if not quiet:
                        print(
                            f"Quarantine batch process complete: {success_count}/{len(job_ids)} processed successfully.",
                            file=sys.stderr,
                        )
                    for r in results:
                        st = r.get("status", "UNKNOWN")
                        jid = r.get("job_id", "")
                        if st in ("FAILED", "ERROR"):
                            print(f"  [{st}] {jid}: {r.get('error')}", file=sys.stderr)
                        else:
                            print(f"  [{st}] {jid}", file=sys.stderr)

                sys.exit(batch_outcome.exit_code)
            except Exception as e:
                logger.debug("Quarantine batch process failed", exc_info=True)
                emit_cli_error(
                    f"Error processing quarantine batch: {e}",
                    json_mode=is_json,
                    exit_code=1,
                )

        elif quarantine_cmd == "release":
            job_ids = resolve_job_ids(args)
            dest_dir_override = getattr(args, "dest_dir", None)
            conflict_policy = getattr(args, "conflict_policy", None)
            allow_external = getattr(args, "allow_external_dest", False)
            assume_yes = bool(getattr(args, "yes", False))
            dry_run = bool(getattr(args, "dry_run", False))
            if settings is not None:
                active_settings = settings
            else:
                from app.config import AppSettings

                active_settings = AppSettings()

            service = _resolve_quarantine_service_cls()(
                db=db,
                runtime_settings=active_settings,
            )
            if dry_run:
                try:
                    preview_items = service.preview_release_quarantine_batch(
                        job_ids,
                        dest_dir=dest_dir_override,
                        conflict_policy=conflict_policy,
                        allow_external=allow_external,
                    )
                except Exception as e:
                    logger.debug(
                        "Quarantine batch release preview failed", exc_info=True
                    )
                    emit_cli_error(
                        f"Error previewing quarantine release batch: {e}",
                        json_mode=is_json,
                        exit_code=1,
                    )

                failed_count = sum(
                    1 for item in preview_items if item.get("status") == "FAILED"
                )
                succeeded_count = max(0, len(preview_items) - failed_count)
                batch_outcome = resolve_batch_outcome(
                    succeeded_count=succeeded_count,
                    failed_count=failed_count,
                )

                res = build_dry_run_payload(
                    succeeded_count=succeeded_count,
                    failed_count=failed_count,
                    count=len(preview_items),
                    results=preview_items,
                )
                if len(preview_items) == 1:
                    res["job_id"] = preview_items[0].get("job_id")
                    res["status_code"] = preview_items[0].get("status")
                    if "destination" in preview_items[0]:
                        res["destination"] = preview_items[0].get("destination")
                    if "error" in preview_items[0]:
                        res["error"] = preview_items[0].get("error")

                if is_json:
                    sys.stdout.write(
                        json.dumps(res, indent=2, default=json_default) + "\n"
                    )
                    sys.stdout.flush()
                else:
                    if not quiet:
                        print(
                            f"Dry-run: would release {succeeded_count}/{len(preview_items)} quarantine item(s):",
                            file=sys.stderr,
                        )
                    for item in preview_items:
                        st = item.get("status", "UNKNOWN")
                        jid = item.get("job_id", "")
                        if st == "FAILED":
                            print(
                                f"  [{st}] {jid}: {item.get('error') or item.get('details')}",
                                file=sys.stderr,
                            )
                        elif st == "RELEASED":
                            print(
                                f"  [{st}] {jid}: {item.get('details') or 'already released'}",
                                file=sys.stderr,
                            )
                        else:
                            dest = item.get("destination", "")
                            print(f"  [{st}] {jid} -> {dest}", file=sys.stderr)
                sys.exit(batch_outcome.exit_code)

            try:
                raw_preview = service.preview_release_quarantine_batch(
                    job_ids,
                    dest_dir=dest_dir_override,
                    conflict_policy=conflict_policy,
                    allow_external=allow_external,
                )
            except Exception as e:
                logger.debug("Quarantine batch release preview failed", exc_info=True)
                emit_cli_error(
                    f"Error releasing quarantine batch: {e}",
                    json_mode=is_json,
                    exit_code=1,
                )

            if isinstance(raw_preview, list):
                eligible_preview = [
                    item
                    for item in raw_preview
                    if isinstance(item, dict)
                    and item.get("status") not in ("FAILED", "RELEASED")
                ]
                eligible_count = len(eligible_preview)
                release_preview_lines = [
                    f"  [{item.get('status', 'QUARANTINED')}] {item.get('job_id', '')} -> {item.get('destination', '')}"
                    for item in eligible_preview
                ]
            else:
                eligible_count = len(job_ids)
                release_preview_lines = [f"  {jid}" for jid in job_ids]

            if eligible_count > 0:
                require_confirmation(
                    f"Release {eligible_count} quarantined item(s) to destination? [y/N]: ",
                    args=args,
                    settings=settings,
                    confirmed=assume_yes,
                    is_json=is_json,
                    non_interactive_message=(
                        f"Releasing {eligible_count} quarantined item(s) "
                        "requires confirmation in non-interactive mode."
                    ),
                    hint="Re-run with --yes (-y) to confirm release, or --dry-run to preview.",
                    cancel_message="Quarantine release cancelled.",
                    preview_lines=[
                        f"Quarantine items to release ({eligible_count}):",
                        *release_preview_lines,
                    ],
                    quiet=quiet,
                    extra={"count": eligible_count},
                )

            try:
                results = service.release_quarantine_batch(
                    job_ids,
                    dest_dir=dest_dir_override,
                    conflict_policy=conflict_policy,
                    allow_external=allow_external,
                )
                success_count = sum(1 for r in results if r.get("status") == "RELEASED")
                batch_outcome = resolve_batch_outcome(
                    succeeded_count=success_count,
                    failed_count=max(0, len(job_ids) - success_count),
                )
                res = {
                    "status": batch_outcome.status,
                    "count": len(results),
                    "results": results,
                }
                if len(results) == 1:
                    res["job_id"] = results[0].get("job_id")
                    res["status_code"] = results[0].get("status")
                    if "destination" in results[0]:
                        res["destination"] = results[0].get("destination")

                if is_json:
                    sys.stdout.write(
                        json.dumps(res, indent=2, default=json_default) + "\n"
                    )
                    sys.stdout.flush()
                else:
                    if not quiet:
                        print(
                            f"Quarantine batch release complete: {success_count}/{len(job_ids)} released successfully.",
                            file=sys.stderr,
                        )
                    for r in results:
                        st = r.get("status", "UNKNOWN")
                        jid = r.get("job_id", "")
                        dest = r.get("destination", "")
                        if st == "RELEASED":
                            print(f"  [{st}] {jid} -> {dest}", file=sys.stderr)
                        else:
                            print(
                                f"  [{st}] {jid}: {r.get('error') or r.get('details')}",
                                file=sys.stderr,
                            )

                sys.exit(batch_outcome.exit_code)
            except Exception as e:
                logger.debug("Quarantine batch release failed", exc_info=True)
                emit_cli_error(
                    f"Error releasing quarantine batch: {e}",
                    json_mode=is_json,
                    exit_code=1,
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

            if dry_run:
                if settings is not None:
                    active_settings = settings
                else:
                    from app.config import AppSettings

                    active_settings = AppSettings()
                service = _resolve_quarantine_service_cls()(
                    db=db,
                    runtime_settings=active_settings,
                )
                try:
                    preview_items = service.preview_dismiss_quarantine_batch(
                        job_ids, disposition=disposition
                    )
                except Exception as e:
                    logger.debug(
                        "Quarantine batch dismiss preview failed", exc_info=True
                    )
                    emit_cli_error(
                        f"Error previewing quarantine dismiss batch: {e}",
                        json_mode=is_json,
                        exit_code=1,
                    )

                failed_count = sum(
                    1 for item in preview_items if item.get("status") == "FAILED"
                )
                succeeded_count = max(0, len(preview_items) - failed_count)
                batch_outcome = resolve_batch_outcome(
                    succeeded_count=succeeded_count,
                    failed_count=failed_count,
                )

                res: dict[str, Any] = build_dry_run_payload(
                    succeeded_count=succeeded_count,
                    failed_count=failed_count,
                    count=len(preview_items),
                    disposition=disposition,
                    results=preview_items,
                )
                if len(preview_items) == 1:
                    res["job_id"] = preview_items[0].get("job_id")
                    res["status_code"] = preview_items[0].get("status")
                    if "error" in preview_items[0]:
                        res["error"] = preview_items[0].get("error")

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
                            f"Dry-run: would {action_label} for {succeeded_count}/{len(preview_items)} quarantine item(s):",
                            file=sys.stderr,
                        )
                    for item in preview_items:
                        st = item.get("status", "UNKNOWN")
                        jid = item.get("job_id", "")
                        if st == "FAILED":
                            print(
                                f"  [{st}] {jid}: {item.get('error') or item.get('details')}",
                                file=sys.stderr,
                            )
                        else:
                            path_hint = (
                                item.get("staged_filepath")
                                or item.get("original_filepath")
                                or ""
                            )
                            suffix = f" ({path_hint})" if path_hint else ""
                            print(f"  [{st}] {jid}{suffix}", file=sys.stderr)
                sys.exit(batch_outcome.exit_code)

            preview_lines: list[str] = []
            if disposition == "trash":
                from app.core.db import Database

                prefetched_records: dict[str, dict[str, Any]] | None = None
                if (
                    isinstance(db, Database)
                    and getattr(db.get_quarantine_record, "__func__", None)
                    is Database.get_quarantine_record
                ):
                    prefetched_records = db._get_quarantine_records_by_ids(job_ids)

                for jid in job_ids:
                    if prefetched_records is not None:
                        rec = prefetched_records.get(jid)
                    else:
                        rec = (
                            db.get_quarantine_record(jid)
                            if hasattr(db, "get_quarantine_record")
                            else None
                        )
                    if isinstance(rec, dict):
                        st_label = rec.get("status", "UNKNOWN")
                        path_hint = (
                            rec.get("staged_filepath")
                            or rec.get("original_filepath")
                            or ""
                        )
                        suffix = f" ({path_hint})" if path_hint else ""
                        preview_lines.append(f"  [{st_label}] {jid}{suffix}")
                    else:
                        preview_lines.append(f"  {jid}")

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

            if settings is not None:
                active_settings = settings
            else:
                from app.config import AppSettings

                active_settings = AppSettings()
            service = _resolve_quarantine_service_cls()(
                db=db,
                runtime_settings=active_settings,
            )
            try:
                results = service.dismiss_quarantine_batch(
                    job_ids, disposition=disposition
                )
                success_count = sum(
                    1 for r in results if r.get("status") == "DISMISSED"
                )
                batch_outcome = resolve_batch_outcome(
                    succeeded_count=success_count,
                    failed_count=max(0, len(job_ids) - success_count),
                )
                res = {
                    "status": batch_outcome.status,
                    "count": len(results),
                    "disposition": disposition,
                    "results": results,
                }
                if len(results) == 1:
                    res["job_id"] = results[0].get("job_id")
                    res["status_code"] = results[0].get("status")
                    if "destination" in results[0]:
                        res["destination"] = results[0].get("destination")
                    if "trashed_path" in results[0]:
                        res["trashed_path"] = results[0].get("trashed_path")

                if is_json:
                    sys.stdout.write(
                        json.dumps(res, indent=2, default=json_default) + "\n"
                    )
                    sys.stdout.flush()
                else:
                    if not quiet:
                        print(
                            f"Quarantine batch dismiss complete: {success_count}/{len(job_ids)} dismissed successfully.",
                            file=sys.stderr,
                        )
                    for r in results:
                        st = r.get("status", "UNKNOWN")
                        jid = r.get("job_id", "")
                        if st == "DISMISSED":
                            dest = r.get("destination")
                            trashed = r.get("trashed_path")
                            if dest:
                                print(f"  [{st}] {jid} -> {dest}", file=sys.stderr)
                            elif trashed:
                                print(
                                    f"  [{st}] {jid} -> OS Trash ({trashed})",
                                    file=sys.stderr,
                                )
                            else:
                                print(f"  [{st}] {jid}", file=sys.stderr)
                        else:
                            print(
                                f"  [{st}] {jid}: {r.get('error') or r.get('details')}",
                                file=sys.stderr,
                            )

                sys.exit(batch_outcome.exit_code)
            except Exception as e:
                logger.debug("Quarantine batch dismiss failed", exc_info=True)
                emit_cli_error(
                    f"Error dismissing quarantine batch: {e}",
                    json_mode=is_json,
                    exit_code=1,
                )

    finally:
        lease.close()

    return True
