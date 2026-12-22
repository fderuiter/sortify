"""CLI subcommand handler for inspecting and resolving the local ambiguous-file review queue."""

from __future__ import annotations

import argparse
import json
import sys
from typing import TYPE_CHECKING, Any

from app.cli.confirmation import add_confirmation_args, require_confirmation
from app.cli.dry_run import build_dry_run_payload
from app.cli.error_emitter import emit_cli_error
from app.cli.settings_args import build_global_subparser_parent

if TYPE_CHECKING:
    from app.config import AppSettings


def register_subparser(subparsers: argparse._SubParsersAction) -> None:
    """Register the ``review`` subcommand group."""
    parser_review = subparsers.add_parser(
        "review",
        parents=[build_global_subparser_parent()],
        help="Inspect and resolve held ambiguous files in the local review queue",
    )
    review_subparsers = parser_review.add_subparsers(
        dest="review_command", help="Review queue subcommands"
    )

    def add_review_common(p: argparse.ArgumentParser) -> None:
        p.add_argument(
            "--db-path",
            type=str,
            default=None,
            help="Path to local SQLite database file",
        )

    # list
    p_list = review_subparsers.add_parser(
        "list",
        parents=[build_global_subparser_parent()],
        help="List held ambiguous files in the review queue",
    )
    add_review_common(p_list)
    p_list.add_argument(
        "--status",
        type=str,
        default="pending",
        choices=("pending", "approved", "dismissed", "all"),
        help="Filter items by review status (default: pending)",
    )
    p_list.add_argument(
        "--base-dir",
        type=str,
        default=None,
        help="Filter items by workspace base directory",
    )

    # approve
    p_approve = review_subparsers.add_parser(
        "approve",
        parents=[build_global_subparser_parent()],
        help="Approve a suggested folder (or override with --folder) and move the held file",
    )
    add_review_common(p_approve)
    p_approve.add_argument(
        "item_id",
        type=int,
        metavar="ID",
        help="Review queue item ID",
    )
    p_approve.add_argument(
        "--folder",
        type=str,
        default=None,
        help="Optional destination folder override (uses suggested folder if omitted)",
    )
    add_confirmation_args(
        p_approve,
        yes_help="Confirm moving the approved review item without prompting",
        dry_run_help="Preview the approved review move without moving files or modifying the database",
    )

    # move
    p_move = review_subparsers.add_parser(
        "move",
        parents=[build_global_subparser_parent()],
        help="Move a held review item to an explicitly chosen destination folder",
    )
    add_review_common(p_move)
    p_move.add_argument(
        "item_id",
        type=int,
        metavar="ID",
        help="Review queue item ID",
    )
    p_move.add_argument(
        "--folder",
        type=str,
        required=True,
        help="Destination folder relative to the item's workspace",
    )
    add_confirmation_args(
        p_move,
        yes_help="Confirm moving the review item without prompting",
        dry_run_help="Preview the review move without moving files or modifying the database",
    )

    # dismiss
    p_dismiss = review_subparsers.add_parser(
        "dismiss",
        parents=[build_global_subparser_parent()],
        help="Dismiss a held review item, leaving the file in place",
    )
    add_review_common(p_dismiss)
    p_dismiss.add_argument(
        "item_id",
        type=int,
        metavar="ID",
        help="Review queue item ID",
    )


def _open_review_lease(db_path_arg: str | None) -> Any:
    """Acquire a leased local DB service for review queue operations."""
    from app.core.services import acquire_services

    return acquire_services(db_path=db_path_arg)


def handle_review_command(args: argparse.Namespace, settings: AppSettings) -> bool:
    """Handle ``sortify review <list|approve|move|dismiss>`` commands."""
    action = getattr(args, "review_command", None)
    json_mode = bool(getattr(args, "json", False))
    if not action:
        emit_cli_error(
            "Missing review subcommand. Use one of: list, approve, move, dismiss.",
            json_mode=json_mode,
            exit_code=2,
        )
        return True

    lease = _open_review_lease(getattr(args, "db_path", None))
    db = lease.db
    try:
        if action == "list":
            base_dir = getattr(args, "base_dir", None)
            status = getattr(args, "status", "pending")
            items = db.list_review_queue_items(base_dir=base_dir, status=status)
            if json_mode:
                payload = {
                    "status": "ok",
                    "filter_status": status,
                    "count": len(items),
                    "items": items,
                }
                sys.stdout.write(json.dumps(payload, indent=2) + "\n")
                sys.stdout.flush()
            else:
                if not items:
                    print(f"No {status} review queue items found.")
                else:
                    print(f"Review queue ({len(items)} {status} item(s)):")
                    for it in items:
                        suggested = it.get("suggested_folder") or "-"
                        conf = (
                            f"{it['confidence']:.2f}"
                            if it.get("confidence") is not None
                            else "-"
                        )
                        meta_parts = [
                            f"reason={it['ambiguity_reason']}",
                            f"suggested={suggested}",
                            f"confidence={conf}",
                        ]
                        if it.get("routed_by"):
                            meta_parts.append(f"routed_by={it['routed_by']}")
                        if it.get("clustering_backend"):
                            meta_parts.append(f"backend={it['clustering_backend']}")
                        if it.get("fallback_reason"):
                            meta_parts.append(f"fallback={it['fallback_reason']}")
                        if it.get("routing_match"):
                            meta_parts.append(f"match={it['routing_match']}")
                        print(
                            f"  #{it['id']} [{it['status']}] {it['source_path']} "
                            f"({', '.join(meta_parts)})"
                        )
            sys.exit(0)

        if action in ("approve", "move"):
            from app.core.pipeline import approve_review_queue_item

            item_id = int(getattr(args, "item_id"))
            folder = getattr(args, "folder", None)
            dry_run = bool(getattr(args, "dry_run", False))
            assume_yes = bool(getattr(args, "yes", False))
            quiet = bool(getattr(args, "quiet", False))

            preview = approve_review_queue_item(
                db,
                item_id,
                target_folder=folder,
                settings=settings,
                dry_run=True,
            )
            if not preview.get("ok"):
                if json_mode:
                    sys.stdout.write(json.dumps(preview, indent=2) + "\n")
                    sys.stdout.flush()
                    sys.exit(1)
                emit_cli_error(
                    str(preview.get("error") or "Failed to approve review item."),
                    json_mode=False,
                    exit_code=1,
                )

            preview_item = preview.get("item") or {}
            dest_folder = str(preview.get("destination_folder") or "")
            dest_path = str(preview.get("destination_path") or "")
            src_label = str(preview_item.get("source_path") or f"#{item_id}")

            if dry_run:
                if json_mode:
                    payload = build_dry_run_payload(
                        item=preview.get("item"),
                        destination_folder=dest_folder,
                        destination_path=dest_path,
                        session_id=None,
                    )
                    sys.stdout.write(json.dumps(payload, indent=2) + "\n")
                    sys.stdout.flush()
                elif not quiet:
                    print(
                        f"Dry run: would move review item #{item_id} '{src_label}' "
                        f"to '{dest_folder}' ({dest_path})."
                    )
                sys.exit(0)

            require_confirmation(
                f"Move review item #{item_id} ('{src_label}') to '{dest_folder}'? [y/N]: ",
                args=args,
                settings=settings,
                confirmed=assume_yes,
                is_json=json_mode,
                non_interactive_message=(
                    f"Moving review item #{item_id} requires confirmation in non-interactive mode."
                ),
                hint="Re-run with --yes (-y) to confirm, or --dry-run to preview the planned move.",
                cancel_message="Review move cancelled.",
                preview_lines=[
                    f"Review item: #{item_id}",
                    f"Source: {src_label}",
                    f"Destination: {dest_path or dest_folder}",
                ],
                quiet=quiet,
                extra={
                    "item_id": item_id,
                    "destination_folder": dest_folder,
                    "destination_path": dest_path,
                },
            )

            res = approve_review_queue_item(
                db,
                item_id,
                target_folder=folder,
                settings=settings,
            )
            if not res.get("ok"):
                if json_mode:
                    sys.stdout.write(json.dumps(res, indent=2) + "\n")
                    sys.stdout.flush()
                    sys.exit(1)
                emit_cli_error(
                    str(res.get("error") or "Failed to approve review item."),
                    json_mode=False,
                    exit_code=1,
                )
            is_quarantined = bool(res.get("quarantined"))
            if json_mode:
                payload: dict[str, Any] = {
                    "status": "quarantined" if is_quarantined else "approved",
                    "quarantined": is_quarantined,
                    "item": res.get("item"),
                    "destination_folder": res.get("destination_folder"),
                    "destination_path": res.get("destination_path"),
                    "session_id": res.get("session_id"),
                }
                if is_quarantined:
                    payload["requested_folder"] = res.get("requested_folder")
                    payload["sensitivity_rating"] = res.get("sensitivity_rating")
                    payload["message"] = res.get("message")
                sys.stdout.write(json.dumps(payload, indent=2) + "\n")
                sys.stdout.flush()
            else:
                item = res.get("item") or {}
                if is_quarantined:
                    print(
                        f"Compliance quarantine hold for review item #{item_id}: "
                        f"redirected '{item.get('source_path')}' to "
                        f"'{res.get('destination_folder')}' instead of "
                        f"'{res.get('requested_folder')}' "
                        f"(sensitivity={res.get('sensitivity_rating')})."
                    )
                else:
                    print(
                        f"Approved review item #{item_id}: moved '{item.get('source_path')}' "
                        f"to '{res.get('destination_folder')}'."
                    )
            sys.exit(0)

        if action == "dismiss":
            from app.core.pipeline import dismiss_review_queue_item

            item_id = int(getattr(args, "item_id"))
            res = dismiss_review_queue_item(db, item_id)
            if not res.get("ok"):
                emit_cli_error(
                    str(res.get("error") or f"Review item #{item_id} not found."),
                    json_mode=json_mode,
                    exit_code=1,
                )
            if json_mode:
                payload = {
                    "status": "dismissed",
                    "item": res.get("item"),
                }
                sys.stdout.write(json.dumps(payload, indent=2) + "\n")
                sys.stdout.flush()
            else:
                item = res.get("item") or {}
                print(
                    f"Dismissed review item #{item_id}: '{item.get('source_path')}' kept in place."
                )
            sys.exit(0)

        emit_cli_error(
            f"Unknown review subcommand: '{action}'.",
            json_mode=json_mode,
            exit_code=2,
        )
        return True
    finally:
        lease.close()
