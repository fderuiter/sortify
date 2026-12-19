"""CLI subcommand handler for redacted diagnostics export and environment doctor checks."""

from __future__ import annotations

import argparse
import json
import sys
from typing import TYPE_CHECKING

from app.cli.error_emitter import emit_cli_error
from app.cli.settings_args import build_global_subparser_parent

if TYPE_CHECKING:
    from app.config import AppSettings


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

    p_doctor = diag_subparsers.add_parser(
        "doctor",
        parents=[build_global_subparser_parent()],
        help="Check local log, config, database, and AI runtime status without leaking secrets",
    )
    p_doctor.add_argument(
        "--strict",
        action="store_true",
        default=False,
        help="Treat missing or fallback optional AI runtimes as degraded (exit code 1)",
    )


def _format_remediation_hint(check: dict[str, object]) -> str | None:
    """Format a concise one-line remediation hint for non-ok checks."""
    if check.get("status") == "ok":
        return None
    remediation = check.get("remediation")
    if not isinstance(remediation, dict):
        return None
    summary = str(remediation.get("summary") or "").strip()
    cli_command = str(remediation.get("cli_command") or "").strip()
    if summary and cli_command:
        return f"    Hint: {summary} (run: {cli_command})"
    if summary:
        return f"    Hint: {summary}"
    if cli_command:
        return f"    Hint: run `{cli_command}`"
    return None


def handle_diagnostics_command(args: argparse.Namespace, settings: AppSettings) -> bool:
    """Execute ``diagnostics export`` or ``diagnostics doctor`` CLI subcommands."""
    if getattr(args, "subcommand", None) != "diagnostics":
        return False

    action = getattr(args, "diagnostics_command", None)
    is_json = bool(getattr(args, "json", False))
    quiet = bool(getattr(args, "quiet", False))

    if action == "export":
        from app.core.diagnostics import export_scrubbed_diagnostics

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
        from app.core.diagnostics import collect_doctor_report

        strict = bool(getattr(args, "strict", False))
        report = collect_doctor_report(settings=settings, strict=strict)
        if is_json:
            print(json.dumps(report, indent=2))
        elif not quiet:
            checks = report.get("checks", {})
            log_c = checks.get("log", {})
            cfg_c = checks.get("config", {})
            db_c = checks.get("database", {})
            mdl_c = checks.get("model", {})
            gen_c = checks.get("generative_naming", {})
            ocr_c = checks.get("easyocr", {})
            wh_c = checks.get("whisper", {})
            print(f"Diagnostics Doctor Status: {report.get('status', 'unknown')}")
            rows: list[tuple[str, dict[str, object], str]] = [
                ("Log:       ", log_c, f"({log_c.get('path', '')})"),
                ("Config:    ", cfg_c, f"(path={cfg_c.get('path', '')})"),
                ("Database:  ", db_c, f"({db_c.get('path', '')})"),
                (
                    "Model:     ",
                    mdl_c,
                    f"({mdl_c.get('ai_state', 'unknown')}, verified={mdl_c.get('verified', False)})",
                ),
                (
                    "Generative:",
                    gen_c,
                    f"({gen_c.get('runtime_status', 'unknown')}, llama_cpp={gen_c.get('llama_cpp_available', False)})",
                ),
                (
                    "EasyOCR:   ",
                    ocr_c,
                    f"({ocr_c.get('runtime_status', 'unknown')}, weights={ocr_c.get('weights_present', False)})",
                ),
                (
                    "Whisper:   ",
                    wh_c,
                    f"({wh_c.get('runtime_status', 'unknown')}, ffmpeg={wh_c.get('ffmpeg_available', False)})",
                ),
            ]
            for label, check_data, suffix in rows:
                print(f"  {label} {check_data.get('status', 'unknown')} {suffix}")
                hint = _format_remediation_hint(check_data)
                if hint:
                    print(hint)
        sys.exit(1 if report.get("status") == "degraded" else 0)

    emit_cli_error(
        "Missing diagnostics action. Use 'diagnostics export' or 'diagnostics doctor'.",
        json_mode=is_json,
        exit_code=2,
    )
    return True
