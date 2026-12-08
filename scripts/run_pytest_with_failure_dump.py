"""Run ``uv run pytest`` and dump ``pytest_failures.txt`` on non-zero exit.

Uses only the Python standard library. Forwards all CLI arguments verbatim to
``uv run pytest``, prints ``=== PYTEST FAILURES ===`` followed by the contents
of ``pytest_failures.txt`` (or ``No pytest_failures.txt found.``) on failure,
and exits with status 1.
"""

from __future__ import annotations

import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path


def run_pytest_with_failure_dump(
    pytest_args: Sequence[str],
    cwd: Path | None = None,
    failure_log_path: Path | None = None,
) -> int:
    """Execute ``uv run pytest`` with ``pytest_args`` and dump failure logs on error."""
    res = subprocess.run(
        ["uv", "run", "pytest", *pytest_args],
        cwd=cwd,
        check=False,
    )
    if res.returncode == 0:
        return 0

    log_path = (
        failure_log_path
        if failure_log_path is not None
        else (
            cwd / "pytest_failures.txt"
            if cwd is not None
            else Path("pytest_failures.txt")
        )
    )
    if log_path.is_file():
        print("=== PYTEST FAILURES ===")
        content = log_path.read_text(encoding="utf-8", errors="replace")
        print(content, end="" if content.endswith("\n") else "\n")
    else:
        print("No pytest_failures.txt found.")
    return 1


def main(argv: Sequence[str] | None = None) -> int:
    """Forward CLI arguments to ``uv run pytest`` and return exit status."""
    args = list(sys.argv[1:] if argv is None else argv)
    return run_pytest_with_failure_dump(args)


if __name__ == "__main__":
    sys.exit(main())
