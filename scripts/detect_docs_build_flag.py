"""Determine whether CI should run a full MkDocs build (``--build`` or ``--no-build``).

Uses only the Python standard library so ``Install dependencies`` can invoke it
with system ``python`` before ``uv sync`` runs. Fails closed to ``--build`` on
missing SHAs, missing ``origin/main``, or any git error.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from collections.abc import Iterable, Mapping
from pathlib import Path

DOCS_INPUT_PATTERN = re.compile(
    r"^((docs|smart_autosorter|scripts)/|mkdocs\.yml$|[^/]+\.[mM][dD]$"
    r"|sandbox_cli\.py$|network_rules\.json$|pyproject\.toml$|uv\.lock$"
    r"|\.github/workflows/(ci|docs)\.yml$"
    r"|\.github/actions/setup-python-uv/)"
)


def _git_succeeds(args: list[str], cwd: Path | None = None) -> bool:
    """Return True when ``git <args>`` exits with status 0."""
    try:
        res = subprocess.run(
            ["git", *args],
            cwd=cwd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
    except OSError:
        return False
    return res.returncode == 0


def _git_output(args: list[str], cwd: Path | None = None) -> str | None:
    """Return stdout from ``git <args>`` when it exits 0, or None on error."""
    try:
        res = subprocess.run(
            ["git", *args],
            cwd=cwd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
    except OSError:
        return None
    if res.returncode != 0:
        return None
    return res.stdout


def _ensure_origin_main(cwd: Path | None = None) -> bool:
    """Ensure ``refs/remotes/origin/main`` exists locally, fetching if needed."""
    if _git_succeeds(["rev-parse", "--verify", "refs/remotes/origin/main"], cwd=cwd):
        return True
    return _git_succeeds(
        [
            "fetch",
            "--no-tags",
            "origin",
            "+refs/heads/main:refs/remotes/origin/main",
        ],
        cwd=cwd,
    )


def changed_files_require_docs_build(changed_files: Iterable[str]) -> bool:
    """Return True if any changed repository path affects documentation output."""
    return any(bool(DOCS_INPUT_PATTERN.search(path)) for path in changed_files if path)


def detect_docs_build_flag(
    env: Mapping[str, str] | None = None,
    cwd: Path | None = None,
) -> str:
    """Compute ``--build`` or ``--no-build`` for CI documentation validation."""
    environ = os.environ if env is None else env
    event_name = environ.get("EVENT_NAME", "")
    github_ref_full = environ.get("GITHUB_REF_FULL", "")
    base_sha = environ.get("BASE_SHA", "")
    head_sha = environ.get("HEAD_SHA", "")
    merge_group_base_sha = environ.get("MERGE_GROUP_BASE_SHA", "")

    if event_name != "pull_request" and github_ref_full == "refs/heads/main":
        return "--no-build"

    diff_base = ""
    diff_head = ""
    if event_name == "pull_request":
        diff_base = base_sha
        diff_head = head_sha
    elif event_name == "merge_group":
        if merge_group_base_sha and _git_succeeds(
            ["rev-parse", "--verify", f"{merge_group_base_sha}^{{commit}}"],
            cwd=cwd,
        ):
            diff_base = merge_group_base_sha
            diff_head = "HEAD"
        elif _ensure_origin_main(cwd=cwd):
            diff_base = "refs/remotes/origin/main"
            diff_head = "HEAD"
    elif event_name == "workflow_dispatch":
        if _ensure_origin_main(cwd=cwd):
            diff_base = "refs/remotes/origin/main"
            diff_head = "HEAD"

    if not diff_base or not diff_head:
        return "--build"

    merge_base_raw = _git_output(["merge-base", diff_base, diff_head], cwd=cwd)
    if merge_base_raw is None:
        return "--build"
    merge_base = merge_base_raw.strip()
    if not merge_base:
        return "--build"

    changed_raw = _git_output(
        ["diff", "--name-only", "--no-renames", merge_base, diff_head],
        cwd=cwd,
    )
    if changed_raw is None:
        return "--build"

    if not changed_files_require_docs_build(changed_raw.splitlines()):
        return "--no-build"
    return "--build"


def main() -> int:
    """Print the computed docs build flag to stdout."""
    print(detect_docs_build_flag())
    return 0


if __name__ == "__main__":
    sys.exit(main())
