"""CLI subcommand registration and handler for persistent directory-watching daemons."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any

from app.cli.batch_outcome import (
    EXIT_SUCCESS,
    EXIT_USAGE_ERROR,
    resolve_batch_outcome,
)
from app.cli.error_emitter import emit_cli_error
from app.cli.settings_args import (
    apply_config_overrides,
    build_global_subparser_parent,
    build_sort_override_parent,
    collect_non_daemon_override_flags,
    serialize_daemon_override_args,
    validate_headless_duplicate_mode,
)
from app.cli.settings_args import (
    serialize_json_payload as _serialize_json_payload,
)

if TYPE_CHECKING:
    from app.config import AppSettings

_KNOWN_DAEMON_ACTIONS: tuple[str, ...] = (
    "start",
    "stop",
    "status",
    "pause",
    "resume",
    "health",
    "metrics",
    "events",
    "list",
    "watch",
    "run-all",
    "autostart",
    "schedule",
)


def _add_target_dir_args(
    target_parser: argparse.ArgumentParser,
    *,
    dir_help: str,
    target_help: str,
) -> None:
    """Register optional positional ``directory`` and ``--target`` options on a daemon subparser."""
    target_parser.add_argument(
        "directory",
        nargs="?",
        default=None,
        type=str,
        help=dir_help,
    )
    target_parser.add_argument(
        "--target",
        type=str,
        default=None,
        help=target_help,
    )


def register_subparser(
    subparsers: argparse._SubParsersAction,
) -> argparse.ArgumentParser:
    """Register the ``daemon`` subcommand group with nested action subparsers.

    Parameters
    ----------
    subparsers : argparse._SubParsersAction
        Root argument parser subparsers collection.

    Returns
    -------
    argparse.ArgumentParser
        Configured ``daemon`` root subparser instance.
    """
    parser_daemon = subparsers.add_parser(
        "daemon",
        parents=[build_global_subparser_parent()],
        help="Launch or control persistent directory-watching daemon",
    )
    daemon_subparsers = parser_daemon.add_subparsers(
        dest="action",
        metavar="ACTION",
        help="Daemon control and management actions",
    )

    # daemon start
    p_start = daemon_subparsers.add_parser(
        "start",
        parents=[build_global_subparser_parent(), build_sort_override_parent()],
        help="Start a watchdog daemon for a directory or all WATCH_DIRECTORIES",
    )
    _add_target_dir_args(
        p_start,
        dir_help="Target directory to watch",
        target_help="Target directory to watch",
    )
    p_start.add_argument(
        "--all",
        action="store_true",
        help="Start daemons across all configured WATCH_DIRECTORIES",
    )
    p_start.add_argument(
        "--foreground",
        action="store_true",
        help="Run daemon in the foreground instead of detaching into the background",
    )
    p_start.add_argument(
        "--no-save",
        action="store_true",
        default=False,
        help="Do not save the started directory to WATCH_DIRECTORIES during 'daemon start'",
    )

    # daemon stop / pause / resume
    for control_name, control_help, all_help in (
        (
            "stop",
            "Stop a running watchdog daemon",
            "Stop all active or configured watchdog daemons",
        ),
        (
            "pause",
            "Pause file sorting on a running watchdog daemon",
            "Pause all active watchdog daemons",
        ),
        (
            "resume",
            "Resume file sorting on a paused watchdog daemon",
            "Resume all active watchdog daemons",
        ),
    ):
        p_ctrl = daemon_subparsers.add_parser(
            control_name,
            parents=[build_global_subparser_parent()],
            help=control_help,
        )
        _add_target_dir_args(
            p_ctrl,
            dir_help=f"Target watched directory to {control_name}",
            target_help=f"Target watched directory to {control_name}",
        )
        p_ctrl.add_argument(
            "--all",
            action="store_true",
            help=all_help,
        )

    # daemon status
    p_status = daemon_subparsers.add_parser(
        "status",
        parents=[build_global_subparser_parent()],
        help="Inspect runtime status of one or all active watchdog daemons",
    )
    _add_target_dir_args(
        p_status,
        dir_help="Target watched directory to inspect",
        target_help="Target watched directory to inspect",
    )
    p_status.add_argument(
        "--watch",
        action="store_true",
        help="Continuously monitor status telemetry in real time",
    )

    # daemon health / metrics
    p_health = daemon_subparsers.add_parser(
        "health",
        parents=[build_global_subparser_parent()],
        help="Run a health check against one or all active watchdog daemons",
    )
    _add_target_dir_args(
        p_health,
        dir_help="Target watched directory to check",
        target_help="Target watched directory to check",
    )

    p_metrics = daemon_subparsers.add_parser(
        "metrics",
        parents=[build_global_subparser_parent()],
        help="Display event and queue metrics for one or all active watchdog daemons",
    )
    _add_target_dir_args(
        p_metrics,
        dir_help="Target watched directory to query",
        target_help="Target watched directory to query",
    )

    # daemon events
    p_events = daemon_subparsers.add_parser(
        "events",
        parents=[build_global_subparser_parent()],
        help="Display recent daemon triage activity events",
    )
    _add_target_dir_args(
        p_events,
        dir_help="Target watched directory to query",
        target_help="Target watched directory to query",
    )
    p_events.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Maximum number of recent daemon activity events to return for 'daemon events'",
    )

    # daemon list
    daemon_subparsers.add_parser(
        "list",
        parents=[build_global_subparser_parent()],
        help="List all currently active watchdog daemons",
    )

    # daemon watch {list, add, remove}
    p_watch = daemon_subparsers.add_parser(
        "watch",
        parents=[build_global_subparser_parent()],
        help="Manage configured WATCH_DIRECTORIES entries",
    )
    watch_subparsers = p_watch.add_subparsers(
        dest="watch_action",
        metavar="SUBACTION",
        help="Watched directory list operations (list, add, remove)",
    )
    watch_subparsers.add_parser(
        "list",
        parents=[build_global_subparser_parent()],
        help="List configured watched directories",
    )
    p_watch_add = watch_subparsers.add_parser(
        "add",
        parents=[build_global_subparser_parent()],
        help="Validate and add a directory to WATCH_DIRECTORIES",
    )
    _add_target_dir_args(
        p_watch_add,
        dir_help="Target directory to add to WATCH_DIRECTORIES",
        target_help="Target directory to add to WATCH_DIRECTORIES",
    )
    p_watch_remove = watch_subparsers.add_parser(
        "remove",
        parents=[build_global_subparser_parent()],
        help="Remove a directory from WATCH_DIRECTORIES",
    )
    _add_target_dir_args(
        p_watch_remove,
        dir_help="Target directory to remove from WATCH_DIRECTORIES",
        target_help="Target directory to remove from WATCH_DIRECTORIES",
    )

    # daemon run-all
    p_run_all = daemon_subparsers.add_parser(
        "run-all",
        parents=[build_global_subparser_parent(), build_sort_override_parent()],
        help="Run a one-shot sorting sweep across all configured WATCH_DIRECTORIES",
    )
    p_run_all.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview daemon run-all sweep without executing file moves",
    )
    p_run_all.add_argument(
        "--flush-trash",
        action="store_true",
        default=False,
        help="Export staged duplicate copies to OS Trash during daemon run-all",
    )

    # daemon autostart {enable, disable, status}
    p_autostart = daemon_subparsers.add_parser(
        "autostart",
        parents=[build_global_subparser_parent()],
        help="Manage OS login autostart registration for the daemon",
    )
    autostart_subparsers = p_autostart.add_subparsers(
        dest="autostart_action",
        metavar="SUBACTION",
        help="OS login autostart operations (enable, disable, status)",
    )
    p_auto_enable = autostart_subparsers.add_parser(
        "enable",
        parents=[build_global_subparser_parent()],
        help="Enable user-level OS login autostart for 'daemon start --all'",
    )
    p_auto_enable.add_argument(
        "--backend",
        type=str,
        choices=["auto", "systemd", "xdg"],
        default="auto",
        help="Linux autostart backend override (auto, systemd, xdg)",
    )
    autostart_subparsers.add_parser(
        "disable",
        parents=[build_global_subparser_parent()],
        help="Disable user-level OS login autostart",
    )
    autostart_subparsers.add_parser(
        "status",
        parents=[build_global_subparser_parent()],
        help="Show current user-level OS login autostart status",
    )

    # daemon schedule {set, clear, status}
    p_schedule = daemon_subparsers.add_parser(
        "schedule",
        parents=[build_global_subparser_parent()],
        help="Manage OS-scheduled periodic daemon run-all sweeps",
    )
    schedule_subparsers = p_schedule.add_subparsers(
        dest="schedule_action",
        metavar="SUBACTION",
        help="Scheduled sweep operations (set, clear, status)",
    )
    p_sched_set = schedule_subparsers.add_parser(
        "set",
        parents=[build_global_subparser_parent()],
        help="Configure a periodic user-level scheduled sweep",
    )
    p_sched_set.add_argument(
        "interval",
        nargs="?",
        default=None,
        type=str,
        help="Schedule cadence (every-30m, hourly, daily, weekly)",
    )
    p_sched_set.add_argument(
        "--time",
        type=str,
        default="02:00",
        help="24-hour HH:MM time for daily or weekly daemon schedule set (default: 02:00)",
    )
    p_sched_set.add_argument(
        "--day",
        type=str,
        default="sun",
        help="Weekday (sun..sat) for weekly daemon schedule set (default: sun)",
    )
    schedule_subparsers.add_parser(
        "clear",
        parents=[build_global_subparser_parent()],
        help="Remove user-level scheduled daemon sweep",
    )
    schedule_subparsers.add_parser(
        "status",
        parents=[build_global_subparser_parent()],
        help="Show current user-level scheduled daemon sweep status",
    )

    return parser_daemon


def _collect_daemon_forward_args(args: argparse.Namespace) -> list[str]:
    """Build CLI override flags to forward to a detached daemon child process."""
    return serialize_daemon_override_args(args)


def _print_daemon_control_result(action: str, res: dict[str, Any]) -> None:
    """Print human-readable output for a single daemon control RPC response."""
    if action == "status":
        print(f"Daemon Status (PID: {res.get('pid')}):")
        print(f"  Status: {str(res.get('status', '')).upper()}")
        print(f"  Base Directory: {res.get('base_dir')}")
        print(f"  Uptime: {res.get('uptime_seconds')}s")
        print(
            f"  Queue Depth: {res.get('queue_depth')} / {res.get('max_queue_capacity')}"
        )
        print(f"  Active Workers: {res.get('active_workers')}")
        print(f"  Relocating Files: {res.get('is_moving')}")
        print(f"  Active Triage Paths: {res.get('active_triage_paths') or 'None'}")
    elif action == "health":
        print("Daemon Health Check:")
        print(f"  Health Status: {str(res.get('status', '')).upper()}")
        print(f"  PID: {res.get('pid')}")
        print(f"  Queue Depth: {res.get('queue_depth')}")
        print(f"  Queue Full: {res.get('queue_full')}")
        print(f"  Uptime: {res.get('uptime_seconds')}s")
        last_error = res.get("last_error")
        if last_error:
            print(f"  Last Error: {last_error}")
    elif action == "metrics":
        print("Daemon Metrics:")
        print(f"  Events Enqueued: {res.get('events_enqueued')}")
        print(f"  Events Processed: {res.get('events_processed')}")
        print(f"  Queue Depth: {res.get('queue_depth')}")
        print(f"  Active Workers: {res.get('active_workers')}")
        print(f"  Uptime: {res.get('uptime_seconds')}s")
    elif action == "events":
        events = res.get("events") or []
        if not events:
            print("No recent daemon events.")
            return
        total_buffered = res.get("total_buffered", len(events))
        print(f"Recent Daemon Events ({len(events)} of {total_buffered} buffered):")
        for entry in events:
            if not isinstance(entry, dict):
                continue
            ts = str(entry.get("timestamp", "") or "")
            outcome = str(entry.get("outcome", "unknown") or "unknown").upper()
            fp = str(entry.get("file_path", "") or "")
            reason = str(entry.get("reason", "") or "")
            parts = [f"[{ts}] {outcome}" if ts else outcome]
            if fp:
                parts.append(fp)
            if reason:
                parts.append(reason)
            print(f"  {' | '.join(parts)}")
    elif action == "pause":
        print(f"Daemon paused successfully ({res.get('message')}).")
    elif action == "resume":
        print(f"Daemon resumed successfully ({res.get('message')}).")
    elif action == "stop":
        print(f"Daemon shutdown initiated ({res.get('message')}).")
    else:
        print(json.dumps(_serialize_json_payload(res), indent=2))


def _print_daemon_batch_result(result: dict[str, Any]) -> None:
    """Print human-readable per-folder output for batch daemon commands."""
    action = str(result.get("action", "daemon"))
    total = int(result.get("total", 0))
    succeeded = int(result.get("succeeded", 0))
    skipped = int(result.get("skipped", 0))
    failed = int(result.get("failed", 0))
    items = result.get("results") or []

    if total == 0:
        if action in {"start", "run-all"}:
            print("No watched directories configured in WATCH_DIRECTORIES.")
        else:
            print("No active or configured watchdog daemons found.")
        return

    print(
        f"Daemon {action} --all summary: {succeeded} succeeded, {skipped} skipped, {failed} failed (total {total}):"
    )
    for item in items:
        if not isinstance(item, dict):
            continue
        folder = item.get("base_dir", "")
        status = str(item.get("status", "unknown")).upper()
        pid = item.get("pid")
        reason = item.get("reason")
        error = item.get("error")
        details: list[str] = []
        if pid is not None:
            details.append(f"PID {pid}")
        if action == "run-all" and "moved_count" in item:
            details.append(f"moved={item.get('moved_count', 0)}")
        if reason:
            details.append(str(reason))
        if error:
            details.append(f"error: {error}")
        suffix = f" ({', '.join(details)})" if details else ""
        print(f"  [{status}] {folder}{suffix}")
    recovery_hint = result.get("recovery_hint")
    if isinstance(recovery_hint, str) and recovery_hint:
        print(f"Hint: {recovery_hint}", file=sys.stderr)


def _emit_daemon_batch_result(
    batch_res: dict[str, Any],
    *,
    json_output: bool,
) -> None:
    """Emit a daemon batch result payload and exit according to the shared batch outcome contract."""
    succeeded = max(0, int(batch_res.get("succeeded", 0) or 0))
    skipped = max(0, int(batch_res.get("skipped", 0) or 0))
    failed = max(0, int(batch_res.get("failed", 0) or 0))
    items = batch_res.get("results") or []
    partial_folders = sum(
        1
        for item in items
        if isinstance(item, dict)
        and (
            item.get("status") == "partial"
            or (
                int(item.get("failed_count", 0) or 0) > 0
                and (
                    int(item.get("moved_count", 0) or 0)
                    + int(item.get("quarantined_count", 0) or 0)
                    + int(item.get("staged_count", 0) or 0)
                    + int(item.get("trashed_count", 0) or 0)
                )
                > 0
            )
        )
    )
    batch_outcome = resolve_batch_outcome(
        succeeded_count=succeeded + skipped + partial_folders,
        failed_count=failed,
    )
    payload = dict(batch_res)
    payload["status"] = batch_outcome.status
    if json_output:
        sys.stdout.write(json.dumps(_serialize_json_payload(payload), indent=2) + "\n")
        sys.stdout.flush()
    else:
        _print_daemon_batch_result(payload)
    if batch_outcome.exit_code != EXIT_SUCCESS:
        sys.exit(batch_outcome.exit_code)


def _print_autostart_result(subaction: str, res: dict[str, Any]) -> None:
    """Print human-readable output for daemon autostart commands."""
    enabled = bool(res.get("enabled", False))
    backend = res.get("backend", "unknown")
    path = res.get("path")
    failed = subaction == "enable" and (
        res.get("status") == "failed" or res.get("registered") is False
    )
    if subaction == "status":
        state = "ENABLED" if enabled else "DISABLED"
        print(f"Daemon Login Autostart: {state} (backend: {backend})")
        if enabled and path:
            print(f"  Definition: {path}")
        if enabled and res.get("command"):
            print(f"  Command: {' '.join(str(x) for x in res['command'])}")
    elif subaction == "enable":
        if failed:
            print(
                f"Failed to enable user-level daemon login autostart ({backend}).",
                file=sys.stderr,
            )
        else:
            print(f"Enabled user-level daemon login autostart ({backend}).")
            if path:
                print(f"  Definition: {path}")
    else:
        print(f"Disabled user-level daemon login autostart ({backend}).")
    for warn in res.get("warnings") or []:
        print(f"  Warning: {warn}", file=sys.stderr)


def _print_schedule_result(subaction: str, res: dict[str, Any]) -> None:
    """Print human-readable output for daemon schedule commands."""
    enabled = bool(res.get("enabled", False))
    backend = res.get("backend", "unknown")
    path = res.get("path")
    failed = subaction == "set" and (
        res.get("status") == "failed" or res.get("registered") is False
    )
    if subaction == "status":
        state = "ENABLED" if enabled else "DISABLED"
        print(f"Daemon Scheduled Sweep: {state} (backend: {backend})")
        if enabled:
            print(
                f"  Cadence: {res.get('interval')} (time: {res.get('time')}, day: {res.get('day')})"
            )
            if path:
                print(f"  Definition: {path}")
    elif subaction == "set":
        if failed:
            print(
                f"Failed to schedule user-level daemon sweep ({backend}).",
                file=sys.stderr,
            )
        else:
            print(
                f"Scheduled user-level daemon sweep: {res.get('interval')} "
                f"(time: {res.get('time')}, day: {res.get('day')}, backend: {backend})."
            )
            if path:
                print(f"  Definition: {path}")
    else:
        print(f"Cleared user-level daemon scheduled sweep ({backend}).")
    for warn in res.get("warnings") or []:
        print(f"  Warning: {warn}", file=sys.stderr)


def _persist_watch_directory_entry(
    validated_dir: str,
    settings: AppSettings,
) -> tuple[bool, list[str]]:
    """Add validated_dir to settings.WATCH_DIRECTORIES deduplicated and flush if changed."""
    from app.core.daemon import resolve_watch_directories
    from app.core.ipc import normalize_watch_path

    norm_dir = normalize_watch_path(validated_dir)
    norm_key = os.path.normcase(norm_dir)
    current = resolve_watch_directories(settings)
    if any(os.path.normcase(p) == norm_key for p in current):
        return False, current
    updated = [*current, norm_dir]
    settings.WATCH_DIRECTORIES = updated
    if hasattr(settings, "flush") and callable(settings.flush):
        settings.flush()
    return True, updated


def _resolve_explicit_directory(
    positional_dir: Any,
    target_flag: Any,
    *,
    json_output: bool,
) -> str | None:
    """Resolve positional ``directory`` and ``--target`` flag, rejecting mismatches with exit 2."""
    if target_flag and positional_dir:
        resolved_flag = Path(os.path.expanduser(str(target_flag))).resolve()
        resolved_pos = Path(os.path.expanduser(str(positional_dir))).resolve()
        if resolved_flag != resolved_pos:
            emit_cli_error(
                f"Error: Conflicting target directories '{positional_dir}' and '--target {target_flag}'.",
                json_mode=json_output,
                exit_code=EXIT_USAGE_ERROR,
            )
        return str(resolved_flag)
    if target_flag:
        return str(target_flag)
    if positional_dir:
        return str(positional_dir)
    return None


def _handle_watch_action(
    args: argparse.Namespace,
    settings: AppSettings,
    *,
    json_output: bool,
) -> None:
    """Execute ``daemon watch {list,add,remove}`` with nested and legacy Namespace support."""
    watch_action = getattr(args, "watch_action", None)
    if watch_action is not None:
        subaction = str(watch_action).strip().lower()
        positional_target = getattr(args, "directory", None) or getattr(
            args, "value", None
        )
    else:
        # Backward compatibility for direct callers constructing legacy flat Namespaces.
        subaction = str(getattr(args, "directory", None) or "").strip().lower()
        positional_target = getattr(args, "value", None)

    if subaction not in {"list", "add", "remove"}:
        emit_cli_error(
            "Error: 'daemon watch' requires one of: list, add, remove.",
            json_mode=json_output,
            exit_code=EXIT_USAGE_ERROR,
        )

    from app.core.daemon import (
        resolve_watch_directories,
        validate_watch_directory,
    )
    from app.core.ipc import normalize_watch_path

    if subaction == "list":
        watch_dirs = resolve_watch_directories(settings)
        if json_output:
            sys.stdout.write(
                json.dumps(
                    _serialize_json_payload(
                        {
                            "action": "watch",
                            "subaction": "list",
                            "watch_directories": watch_dirs,
                            "count": len(watch_dirs),
                        }
                    ),
                    indent=2,
                )
                + "\n"
            )
            sys.stdout.flush()
            return
        if not watch_dirs:
            print("No watched directories configured in WATCH_DIRECTORIES.")
            return
        print(f"Configured Watched Directories ({len(watch_dirs)}):")
        for entry in watch_dirs:
            print(f"  {entry}")
        return

    target_flag = getattr(args, "target", None)
    resolved_target = _resolve_explicit_directory(
        positional_target, target_flag, json_output=json_output
    )
    raw_dir = str(resolved_target or "").strip()
    if not raw_dir:
        emit_cli_error(
            f"Error: 'daemon watch {subaction}' requires a target directory.",
            json_mode=json_output,
            exit_code=EXIT_USAGE_ERROR,
        )

    if subaction == "add":
        try:
            validated_dir = validate_watch_directory(raw_dir, settings)
            added, updated = _persist_watch_directory_entry(validated_dir, settings)
        except (ValueError, OSError, RuntimeError) as err:
            emit_cli_error(f"Error: {err}", json_mode=json_output, exit_code=1)
        norm_dir = normalize_watch_path(validated_dir)
        if json_output:
            sys.stdout.write(
                json.dumps(
                    _serialize_json_payload(
                        {
                            "action": "watch",
                            "subaction": "add",
                            "directory": norm_dir,
                            "added": added,
                            "watch_directories": updated,
                            "count": len(updated),
                        }
                    ),
                    indent=2,
                )
                + "\n"
            )
            sys.stdout.flush()
            return
        if added:
            print(f"Added watched directory: {norm_dir}")
        else:
            print(f"Watched directory already configured: {norm_dir}")
        return

    # subaction == "remove"
    norm_dir = normalize_watch_path(raw_dir)
    norm_key = os.path.normcase(norm_dir)
    current = resolve_watch_directories(settings)
    updated = [p for p in current if os.path.normcase(p) != norm_key]
    removed = len(updated) != len(current)
    if removed:
        try:
            settings.WATCH_DIRECTORIES = updated
            if hasattr(settings, "flush") and callable(settings.flush):
                settings.flush()
        except (ValueError, OSError, RuntimeError) as err:
            emit_cli_error(f"Error: {err}", json_mode=json_output, exit_code=1)
    if json_output:
        sys.stdout.write(
            json.dumps(
                _serialize_json_payload(
                    {
                        "action": "watch",
                        "subaction": "remove",
                        "directory": norm_dir,
                        "removed": removed,
                        "watch_directories": updated,
                        "count": len(updated),
                    }
                ),
                indent=2,
            )
            + "\n"
        )
        sys.stdout.flush()
        return
    if removed:
        print(f"Removed watched directory: {norm_dir}")
    else:
        print(f"Watched directory not configured: {norm_dir}")


def _handle_autostart_action(
    args: argparse.Namespace,
    settings: AppSettings,
    *,
    json_output: bool,
) -> None:
    """Execute ``daemon autostart {enable,disable,status}``."""
    raw_sub = getattr(args, "autostart_action", None)
    if raw_sub is None:
        raw_sub = getattr(args, "directory", None)
    subaction = str(raw_sub or "").strip().lower()
    if subaction not in {"enable", "disable", "status"}:
        emit_cli_error(
            "Error: 'daemon autostart' requires one of: enable, disable, status.",
            json_mode=json_output,
            exit_code=EXIT_USAGE_ERROR,
        )

    from app.core.os_scheduler import (
        disable_autostart,
        enable_autostart,
        get_autostart_status,
    )

    backend = str(getattr(args, "backend", "auto") or "auto")
    settings_file = getattr(args, "settings_file", None)
    try:
        if subaction == "enable":
            res = enable_autostart(
                settings,
                settings_file=settings_file,
                backend=backend,
            )
        elif subaction == "disable":
            res = disable_autostart()
        else:
            res = get_autostart_status()
    except (OSError, ValueError, RuntimeError) as err:
        emit_cli_error(f"Error: {err}", json_mode=json_output, exit_code=1)

    failed = subaction == "enable" and (
        res.get("status") == "failed" or res.get("registered") is False
    )
    if json_output:
        sys.stdout.write(json.dumps(_serialize_json_payload(res), indent=2) + "\n")
        sys.stdout.flush()
        if failed:
            sys.exit(1)
        return
    _print_autostart_result(subaction, res)
    if failed:
        sys.exit(1)


def _handle_schedule_action(
    args: argparse.Namespace,
    settings: AppSettings,
    *,
    json_output: bool,
) -> None:
    """Execute ``daemon schedule {set,clear,status}``."""
    raw_sub = getattr(args, "schedule_action", None)
    if raw_sub is None:
        raw_sub = getattr(args, "directory", None)
    subaction = str(raw_sub or "").strip().lower()
    if subaction not in {"set", "clear", "status"}:
        emit_cli_error(
            "Error: 'daemon schedule' requires one of: set, clear, status.",
            json_mode=json_output,
            exit_code=EXIT_USAGE_ERROR,
        )

    from app.core.os_scheduler import (
        clear_schedule,
        get_schedule_status,
        set_schedule,
    )

    settings_file = getattr(args, "settings_file", None)
    try:
        if subaction == "set":
            raw_interval = getattr(args, "interval", None)
            if raw_interval is None:
                raw_interval = getattr(args, "value", None)
            interval = str(raw_interval or "").strip()
            if not interval:
                emit_cli_error(
                    "Error: 'daemon schedule set' requires an interval (every-30m, hourly, daily, weekly).",
                    json_mode=json_output,
                    exit_code=EXIT_USAGE_ERROR,
                )
            res = set_schedule(
                interval,
                settings,
                time_str=str(getattr(args, "time", "02:00") or "02:00"),
                day=str(getattr(args, "day", "sun") or "sun"),
                settings_file=settings_file,
            )
        elif subaction == "clear":
            res = clear_schedule()
        else:
            res = get_schedule_status()
    except (OSError, ValueError, RuntimeError) as err:
        emit_cli_error(f"Error: {err}", json_mode=json_output, exit_code=1)

    failed = subaction == "set" and (
        res.get("status") == "failed" or res.get("registered") is False
    )
    if json_output:
        sys.stdout.write(json.dumps(_serialize_json_payload(res), indent=2) + "\n")
        sys.stdout.flush()
        if failed:
            sys.exit(1)
        return
    _print_schedule_result(subaction, res)
    if failed:
        sys.exit(1)


def handle_daemon_command(
    args: argparse.Namespace,
    settings: AppSettings,
) -> bool:
    """Launch or send control commands to persistent directory-watching daemon.

    Parameters
    ----------
    args : argparse.Namespace
        Parsed CLI arguments for the ``daemon`` subcommand.
    settings : AppSettings
        Active application settings instance.

    Returns
    -------
    bool
        ``True`` after handling the ``daemon`` command.
    """
    import asyncio
    import time

    apply_config_overrides(settings, args)
    json_output = bool(getattr(args, "json", False))

    known_action_set = set(_KNOWN_DAEMON_ACTIONS)

    first_arg = getattr(args, "action", None)
    positional_dir = getattr(args, "directory", None)
    target_flag = getattr(args, "target", None)
    use_all = bool(getattr(args, "all", False))

    if not first_arg:
        emit_cli_error(
            f"Error: Missing daemon action. Expected one of: {', '.join(_KNOWN_DAEMON_ACTIONS)}.",
            json_mode=json_output,
            exit_code=EXIT_USAGE_ERROR,
        )

    if first_arg not in known_action_set:
        emit_cli_error(
            f"Error: Unknown daemon action '{first_arg}'. Expected one of: {', '.join(_KNOWN_DAEMON_ACTIONS)}.",
            json_mode=json_output,
            exit_code=EXIT_USAGE_ERROR,
        )

    action = str(first_arg)

    if action == "watch":
        _handle_watch_action(args, settings, json_output=json_output)
        return True

    if action == "autostart":
        _handle_autostart_action(args, settings, json_output=json_output)
        return True

    if action == "schedule":
        _handle_schedule_action(args, settings, json_output=json_output)
        return True

    if action == "run-all":
        validate_headless_duplicate_mode(args, settings)
        from app.core.daemon import run_all_watch_directories

        dry_run = bool(getattr(args, "dry_run", False))
        flush_trash = bool(getattr(args, "flush_trash", False))
        batch_res = run_all_watch_directories(
            settings,
            dry_run=dry_run,
            flush_trash=flush_trash,
        )
        _emit_daemon_batch_result(batch_res, json_output=json_output)
        return True

    explicit_dir = _resolve_explicit_directory(
        positional_dir, target_flag, json_output=json_output
    )

    if use_all:
        if explicit_dir:
            emit_cli_error(
                "Error: Cannot combine '--all' with an explicit target directory.",
                json_mode=json_output,
                exit_code=EXIT_USAGE_ERROR,
            )
        if action == "start":
            validate_headless_duplicate_mode(args, settings)
            if bool(getattr(args, "foreground", False)):
                emit_cli_error(
                    "Error: '--foreground' cannot be used with 'daemon start --all'.",
                    json_mode=json_output,
                    exit_code=EXIT_USAGE_ERROR,
                )
            ignored_flags = collect_non_daemon_override_flags(args)
            if ignored_flags:
                joined = ", ".join(ignored_flags)
                verb = "has" if len(ignored_flags) == 1 else "have"
                print(
                    f"Warning: {joined} {verb} no effect with 'daemon start' and will be ignored.",
                    file=sys.stderr,
                )
            forwarded = _collect_daemon_forward_args(args)
            from app.core.daemon import start_all_daemons

            batch_res = start_all_daemons(settings, extra_args=forwarded)
            _emit_daemon_batch_result(batch_res, json_output=json_output)
            return True
        if action in {"stop", "pause", "resume"}:
            from app.core.daemon import control_all_daemons

            batch_res = control_all_daemons(action, settings)
            _emit_daemon_batch_result(batch_res, json_output=json_output)
            return True
        emit_cli_error(
            f"Error: '--all' is only supported with start, stop, pause, or resume (not '{action}').",
            json_mode=json_output,
            exit_code=EXIT_USAGE_ERROR,
        )

    if action == "list":
        from app.core.ipc import list_active_daemons

        active = list_active_daemons(prune_stale=True)
        if json_output:
            sys.stdout.write(
                json.dumps(
                    _serialize_json_payload({"daemons": active, "count": len(active)}),
                    indent=2,
                )
                + "\n"
            )
            sys.stdout.flush()
            return True
        if not active:
            print("No active watchdog daemons running.")
            return True
        print(f"Active Watchdog Daemons ({len(active)}):")
        for entry in active:
            print(f"  PID {entry.get('pid')} | {entry.get('base_dir')}")
        return True

    if action == "start":
        validate_headless_duplicate_mode(args, settings)
        if not explicit_dir:
            emit_cli_error(
                "Error: 'daemon start' requires an explicit target directory (e.g. 'smart-autosorter daemon start ~/Downloads' or '--target ~/Downloads').",
                json_mode=json_output,
                exit_code=EXIT_USAGE_ERROR,
            )
        from app.core.daemon import (
            spawn_detached_daemon,
            start_daemon,
            validate_watch_directory,
        )

        try:
            validated_dir = validate_watch_directory(explicit_dir, settings)
        except ValueError as err:
            emit_cli_error(
                f"Error: {err}",
                json_mode=json_output,
                exit_code=1,
            )

        if not bool(getattr(args, "no_save", False)):
            try:
                _persist_watch_directory_entry(validated_dir, settings)
            except (ValueError, OSError, RuntimeError) as err:
                emit_cli_error(
                    f"Error: Failed to persist watched directory: {err}",
                    json_mode=json_output,
                    exit_code=1,
                )

        ignored_flags = collect_non_daemon_override_flags(args)
        if ignored_flags:
            joined = ", ".join(ignored_flags)
            verb = "has" if len(ignored_flags) == 1 else "have"
            print(
                f"Warning: {joined} {verb} no effect with 'daemon start' and will be ignored.",
                file=sys.stderr,
            )

        if bool(getattr(args, "foreground", False)):
            if json_output:
                sys.stdout.write(
                    json.dumps(
                        _serialize_json_payload(
                            {
                                "status": "starting",
                                "mode": "foreground",
                                "pid": os.getpid(),
                                "base_dir": validated_dir,
                            }
                        ),
                        indent=2,
                    )
                    + "\n"
                )
                sys.stdout.flush()
            else:
                print(
                    f"Daemon starting in foreground (PID: {os.getpid()}) watching '{validated_dir}'.",
                    flush=True,
                )
            try:
                start_daemon(settings, validated_dir)
            except (ValueError, RuntimeError, OSError) as err:
                emit_cli_error(
                    f"Error: {err}",
                    json_mode=json_output,
                    exit_code=1,
                )
            return True

        try:
            forwarded = _collect_daemon_forward_args(args)
            if "--no-save" not in forwarded:
                forwarded = [*forwarded, "--no-save"]
            started_info = spawn_detached_daemon(
                validated_dir, settings, extra_args=forwarded
            )
        except (ValueError, RuntimeError, OSError) as err:
            emit_cli_error(
                f"Error: {err}",
                json_mode=json_output,
                exit_code=1,
            )

        if json_output:
            sys.stdout.write(
                json.dumps(_serialize_json_payload(started_info), indent=2) + "\n"
            )
            sys.stdout.flush()
        else:
            print(
                f"Daemon started (PID: {started_info.get('pid')}) watching '{started_info.get('base_dir')}'."
            )
        return True

    is_watch = bool(getattr(args, "watch", False))

    events_limit: int | None = None
    if action == "events":
        raw_limit = getattr(args, "limit", None)
        if raw_limit is not None:
            if (
                isinstance(raw_limit, bool)
                or not isinstance(raw_limit, int)
                or raw_limit < 0
            ):
                emit_cli_error(
                    "Error: '--limit' must be a non-negative integer.",
                    json_mode=json_output,
                    exit_code=EXIT_USAGE_ERROR,
                )
            events_limit = raw_limit

    from app.core.ipc import (
        DaemonIPCClient,
        _apply_prefetched_pid_info,
        _send_batch_ipc_commands,
        list_active_daemons,
    )

    active_records: list[dict[str, Any] | None]
    if explicit_dir:
        target_paths = [Path(os.path.expanduser(explicit_dir)).resolve()]
        active_records = [None]
    else:
        active = list_active_daemons(prune_stale=True)
        if not active:
            emit_cli_error(
                "No active watchdog daemons found.",
                json_mode=json_output,
                exit_code=1,
            )
        if len(active) == 1:
            target_paths = [Path(str(active[0]["base_dir"]))]
            active_records = [active[0]]
        elif action in {"status", "health", "metrics", "events"} and not is_watch:
            target_paths = [Path(str(entry["base_dir"])) for entry in active]
            active_records = list(active)
        else:
            active_dirs = ", ".join(str(entry["base_dir"]) for entry in active)
            emit_cli_error(
                f"Multiple active watchdog daemons found ({active_dirs}). Specify one with --target <directory>.",
                json_mode=json_output,
                exit_code=1,
            )

    if action == "status" and is_watch:
        target_path = target_paths[0]
        client = DaemonIPCClient(str(target_path))
        if not json_output:
            print(
                f"Monitoring daemon status telemetry for '{target_path}' (Press Ctrl+C to exit)..."
            )
        try:
            while True:
                try:
                    res = asyncio.run(client.send_command("status"))
                    if json_output:
                        sys.stdout.write(
                            json.dumps(_serialize_json_payload(res)) + "\n"
                        )
                        sys.stdout.flush()
                    else:
                        status_str = str(res.get("status", "unknown")).upper()
                        pid = res.get("pid", "unknown")
                        qd = res.get("queue_depth", 0)
                        max_cap = res.get("max_queue_capacity", 1000)
                        workers = res.get("active_workers", 0)
                        uptime = res.get("uptime_seconds", 0)
                        triages = res.get("active_triage_paths", [])
                        print(
                            f"[{time.strftime('%H:%M:%S')}] Status: {status_str} (PID {pid}) | Queue: {qd}/{max_cap} | Workers: {workers} | Uptime: {uptime}s | Active Triage: {len(triages)}"
                        )
                except (OSError, RuntimeError, ValueError, TypeError) as err:
                    print(f"Error querying daemon status: {err}", file=sys.stderr)
                time.sleep(1.0)
        except KeyboardInterrupt:
            if not json_output:
                print("\nStopped watch monitoring.")
            sys.exit(0)

    rpc_method = "recent_events" if action == "events" else action
    rpc_params: dict[str, Any] | None = (
        {"limit": events_limit}
        if action == "events" and events_limit is not None
        else None
    )

    try:
        if len(target_paths) == 1:
            client = DaemonIPCClient(str(target_paths[0]))
            _apply_prefetched_pid_info(client, active_records[0])
            res = asyncio.run(
                client.send_command(rpc_method, params=rpc_params)
                if rpc_params is not None
                else client.send_command(rpc_method)
            )
            if json_output:
                sys.stdout.write(
                    json.dumps(_serialize_json_payload(res), indent=2) + "\n"
                )
                sys.stdout.flush()
                return True
            _print_daemon_control_result(action, res)
        else:
            batch_targets = [
                (str(tp), record)
                for tp, record in zip(target_paths, active_records, strict=True)
            ]
            results: list[dict[str, Any]] = asyncio.run(
                _send_batch_ipc_commands(
                    batch_targets,
                    rpc_method,
                    params=rpc_params,
                )
            )
            if json_output:
                sys.stdout.write(
                    json.dumps(
                        _serialize_json_payload(
                            {"daemons": results, "count": len(results)}
                        ),
                        indent=2,
                    )
                    + "\n"
                )
                sys.stdout.flush()
                return True
            for idx, item in enumerate(results):
                if idx > 0:
                    print()
                _print_daemon_control_result(action, item)
    except (OSError, RuntimeError, ValueError, TypeError) as err:
        emit_cli_error(
            str(err),
            json_mode=json_output,
            exit_code=1,
        )
    return True
