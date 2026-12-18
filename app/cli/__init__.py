"""Modular CLI subcommand package and domain registry."""

from __future__ import annotations

import argparse
from typing import TYPE_CHECKING, Any

from app.cli.batch_outcome import (
    EXIT_FAILURE,
    EXIT_PARTIAL_SUCCESS,
    EXIT_SUCCESS,
    EXIT_USAGE_ERROR,
    BatchOutcome,
    build_ledger_retry_hint,
    resolve_batch_outcome,
)
from app.cli.error_emitter import emit_cli_error

if TYPE_CHECKING:
    from app.config import AppSettings


def json_default(obj: Any) -> Any:
    """Fallback JSON serializer for Pydantic models, dataclasses, Path objects, and sets."""
    import dataclasses
    from pathlib import Path

    if hasattr(obj, "model_dump"):
        return obj.model_dump()
    if dataclasses.is_dataclass(obj):
        return dataclasses.asdict(obj)
    if hasattr(obj, "dict"):
        return obj.dict()
    if isinstance(obj, Path):
        return str(obj)
    if isinstance(obj, (set, tuple)):
        return list(obj)
    return str(obj)


def register_cli_subcommands(subparsers: argparse._SubParsersAction) -> None:
    """Register core domain subcommand subparsers into the central parser."""
    from app.cli.daemon_cli import register_subparser as register_daemon
    from app.cli.diagnostics_cli import register_subparser as register_diagnostics
    from app.cli.ledger_cli import register_subparser as register_ledger
    from app.cli.model_cli import register_subparser as register_model
    from app.cli.quarantine_cli import register_subparser as register_quarantine
    from app.cli.review_cli import register_subparser as register_review
    from app.cli.rules_cli import register_subparser as register_rules

    register_daemon(subparsers)
    register_diagnostics(subparsers)
    register_ledger(subparsers)
    register_model(subparsers)
    register_quarantine(subparsers)
    register_review(subparsers)
    register_rules(subparsers)


def handle_cli_command(args: argparse.Namespace, settings: AppSettings) -> bool:
    """Dispatch command to domain CLI handlers. Returns True if handled."""
    subcmd = getattr(args, "subcommand", None)
    if subcmd == "daemon":
        from app.cli.daemon_cli import handle_daemon_command

        return handle_daemon_command(args, settings)
    elif subcmd == "diagnostics":
        from app.cli.diagnostics_cli import handle_diagnostics_command

        return handle_diagnostics_command(args, settings)
    elif subcmd == "ledger":
        from app.cli.ledger_cli import handle_ledger_command

        return handle_ledger_command(args, settings)
    elif subcmd == "model":
        from app.cli.model_cli import handle_model_command

        return handle_model_command(args, settings)
    elif subcmd == "quarantine":
        from app.cli.quarantine_cli import handle_quarantine_command

        return handle_quarantine_command(args, settings)
    elif subcmd == "review":
        from app.cli.review_cli import handle_review_command

        return handle_review_command(args, settings)
    elif subcmd == "rules":
        from app.cli.rules_cli import handle_rules_command

        return handle_rules_command(args, settings)
    return False


__all__ = [
    "register_cli_subcommands",
    "handle_cli_command",
    "json_default",
    "emit_cli_error",
    "EXIT_SUCCESS",
    "EXIT_FAILURE",
    "EXIT_USAGE_ERROR",
    "EXIT_PARTIAL_SUCCESS",
    "BatchOutcome",
    "resolve_batch_outcome",
    "build_ledger_retry_hint",
]
