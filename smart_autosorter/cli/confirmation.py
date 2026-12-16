"""Shared CLI confirmation guard, non-interactive detection, and flag registration."""

from __future__ import annotations

import argparse
import os
import sys
from collections.abc import Sequence
from typing import Any

from smart_autosorter.cli.error_emitter import emit_cli_error

CONFIRMATION_REQUIRED_CODE = "CONFIRMATION_REQUIRED"
_TRUTHY_ENV_VALUES = frozenset({"1", "true", "yes", "on"})


def _stdin_is_tty() -> bool:
    """Return True when ``sys.stdin`` is attached to an interactive TTY."""
    stdin = sys.stdin
    if stdin is None or not hasattr(stdin, "isatty"):
        return False
    try:
        return bool(stdin.isatty())
    except (AttributeError, OSError, ValueError):
        return False


def is_non_interactive(
    args: argparse.Namespace | None = None,
    settings: Any = None,
    *,
    is_json: bool = False,
) -> bool:
    """Detect whether the current CLI invocation is running non-interactively.

    Checks ``settings._non_interactive``, ``args.non_interactive``, the
    ``NON_INTERACTIVE`` environment variable, ``--json``, and
    ``not sys.stdin.isatty()``.
    """
    if settings is not None and bool(getattr(settings, "_non_interactive", False)):
        return True
    if args is not None and bool(getattr(args, "non_interactive", False)):
        return True
    env_val = os.environ.get("NON_INTERACTIVE", "").strip().lower()
    if env_val in _TRUTHY_ENV_VALUES:
        return True
    if is_json or (args is not None and bool(getattr(args, "json", False))):
        return True
    return not _stdin_is_tty()


def add_confirmation_args(
    parser: argparse.ArgumentParser,
    *,
    add_yes: bool = True,
    add_dry_run: bool = True,
    yes_help: str | None = None,
    dry_run_help: str | None = None,
) -> None:
    """Register unified ``-y``/``--yes`` and ``--dry-run`` options on a destructive subparser."""
    if add_yes:
        parser.add_argument(
            "-y",
            "--yes",
            action="store_true",
            default=False,
            help=yes_help or "Confirm destructive operation without prompting",
        )
    if add_dry_run:
        parser.add_argument(
            "--dry-run",
            action="store_true",
            default=False,
            help=dry_run_help or "Preview affected items without making any changes",
        )


def require_confirmation(
    prompt: str,
    *,
    args: argparse.Namespace | None = None,
    settings: Any = None,
    confirmed: bool | None = None,
    is_json: bool | None = None,
    non_interactive_message: str | None = None,
    hint: str | None = None,
    cancel_message: str = "Operation cancelled.",
    preview_lines: Sequence[str] | None = None,
    quiet: bool = False,
    extra: dict[str, Any] | None = None,
) -> None:
    """Enforce interactive or explicit ``--yes`` confirmation before a destructive mutation.

    In non-interactive mode (``--non-interactive``, ``NON_INTERACTIVE``, ``--json``,
    or non-TTY stdin), emits a structured error via ``emit_cli_error`` with exit code 2
    and error code ``CONFIRMATION_REQUIRED`` without ever calling ``input()``.
    In interactive mode on a TTY, prints optional scope preview lines to ``sys.stderr``
    and prompts the user, exiting with code 1 via ``emit_cli_error`` if declined.
    """
    json_mode = bool(
        is_json
        if is_json is not None
        else (getattr(args, "json", False) if args is not None else False)
    )
    is_confirmed = bool(
        confirmed
        if confirmed is not None
        else (getattr(args, "yes", False) if args is not None else False)
    )
    if is_confirmed:
        return

    if is_non_interactive(args=args, settings=settings, is_json=json_mode):
        emit_cli_error(
            non_interactive_message
            or "Destructive operation requires confirmation in non-interactive mode.",
            exit_code=2,
            json_mode=json_mode,
            error_code=CONFIRMATION_REQUIRED_CODE,
            hint=hint
            or "Re-run with --yes (-y) to confirm, or --dry-run to preview affected items.",
            extra=extra,
        )

    if preview_lines and not quiet:
        for line in preview_lines:
            print(line, file=sys.stderr)

    try:
        response = input(prompt)
    except (EOFError, KeyboardInterrupt):
        response = ""

    if response.strip().lower() not in ("y", "yes"):
        emit_cli_error(
            cancel_message,
            exit_code=1,
            json_mode=json_mode,
            extra=extra,
        )
