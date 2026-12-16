"""CLI subcommand handler for redacted diagnostics export and environment doctor checks."""

from __future__ import annotations

import argparse
import json
import sys
from typing import TYPE_CHECKING

from smart_autosorter.cli.error_emitter import emit_cli_error
from smart_autosorter.cli.settings_args import build_global_subparser_parent

if TYPE_CHECKING:
    from smart_autosorter.config import AppSettings


def register_subparser(subparsers: argparse._SubParsersAction) -> None:
    """Register the ``diagnostics`` CLI subcommand group."""
    parser_diag = subparsers.add_parser(
        "diagnostics",
        parents=[build_global_subparser_parent()],
        help="Export scrubbed diagnostic logs or inspect local environment health",
    )
    diag_subparsers = parser_diag.add_subparsers(
        dest="diagnostics_command",
        help="Diagnostics actions",
    )

    p_export = diag_subparsers.add_parser(
        "export",
        parents=[build_global_subparser_parent()],
        help="Export a redacted 0o600 diagnostic log report",
    )
    p_export.add_argument(
        "--output",
        "-o",
        type=str,
        default=None,
        help="Optional explicit destination file path for the scrubbed diagnostics report",
    )

    diag_subparsers.add_parser(
        "doctor",
        parents=[build_global_subparser_parent()],
        help="Check local log, config, database, and AI model status without leaking secrets",
    )


def handle_diagnostics_command(args: argparse.Namespace, settings: AppSettings) -> bool:
    """Execute ``diagnostics export`` or ``diagnostics doctor`` CLI subcommands."""
    if getattr(args, "subcommand", None) != "diagnostics":
        return False

    action = getattr(args, "diagnostics_command", None)
    is_json = bool(getattr(args, "json", False))
    quiet = bool(getattr(args, "quiet", False))

    if action == "export":
        from smart_autosorter.core.diagnostics import export_scrubbed_diagnostics

        output_override = getattr(args, "output", None)
        try:
            result = export_scrubbed_diagnostics(
                settings=settings,
                output_path=output_override,
                event_title="CLI Diagnostics Export",
            )
        except OSError as exc:
            emit_cli_error(
                f"Failed to export diagnostics: {exc}",
                json_mode=is_json,
                exit_code=1,
            )
            return True

        if is_json:
            payload = {
                "status": "ok",
                "output_path": result.output_path,
                "permissions": "0600",
                "log_loaded": result.log_loaded,
                "bytes_written": result.bytes_written,
            }
            print(json.dumps(payload, indent=2))
        elif not quiet:
            print(f"Exported scrubbed diagnostics: {result.output_path}")
        sys.exit(0)

    if action == "doctor":
        from smart_autosorter.core.diagnostics import collect_doctor_report

        report = collect_doctor_report(settings=settings)
        if is_json:
            print(json.dumps(report, indent=2))
        elif not quiet:
            checks = report.get("checks", {})
            log_c = checks.get("log", {})
            cfg_c = checks.get("config", {})
            db_c = checks.get("database", {})
            mdl_c = checks.get("model", {})
            print(f"Diagnostics Doctor Status: {report.get('status', 'unknown')}")
            print(
                f"  Log:      {log_c.get('status', 'unknown')} ({log_c.get('path', '')})"
            )
            print(
                f"  Config:   {cfg_c.get('status', 'unknown')} "
                f"(path={cfg_c.get('path', '')})"
            )
            print(
                f"  Database: {db_c.get('status', 'unknown')} ({db_c.get('path', '')})"
            )
            print(
                f"  Model:    {mdl_c.get('status', 'unknown')} "
                f"({mdl_c.get('ai_state', 'unknown')}, verified={mdl_c.get('verified', False)})"
            )
        sys.exit(0)

    emit_cli_error(
        "Missing diagnostics action. Use 'diagnostics export' or 'diagnostics doctor'.",
        json_mode=is_json,
        exit_code=2,
    )
    return True
