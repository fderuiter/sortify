"""Run dual-pass deptry dependency audits for runtime code and contributor scripts.

Pass 1 audits runtime modules (`smart_autosorter/` and `sandbox_cli.py`) strictly with zero
`DEP001` or `DEP004` suppressions (relying on `extend_exclude = ["^scripts/"]`
in `pyproject.toml`).

Pass 2 audits contributor tooling under `scripts/`, allowing declared
`dev`, `docs`, and `build` dependency groups while still enforcing `DEP001`
(missing/undeclared dependencies) and `DEP003` (transitive dependencies).

Usage: uv run python scripts/check_dependencies.py
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent

RUNTIME_PASS_ARGS: tuple[str, ...] = (".",)
SCRIPTS_PASS_ARGS: tuple[str, ...] = (
    "scripts",
    "--extend-exclude",
    "^$",
    "--ignore",
    "DEP002",
    "--non-dev-dependency-groups",
    "dev,docs,build",
)


def _run_pass(label: str, deptry_args: tuple[str, ...]) -> int:
    """Execute one deptry pass in the active Python environment."""
    cmd = [sys.executable, "-m", "deptry", *deptry_args]
    print(f"==> {label}: {' '.join(cmd)}", flush=True)
    result = subprocess.run(cmd, cwd=REPO_ROOT, check=False)
    return result.returncode


def main() -> int:
    """Run the strict runtime pass followed by the scripts tooling pass."""
    passes = (
        (
            "Runtime dependency check (smart_autosorter/ and sandbox_cli.py)",
            RUNTIME_PASS_ARGS,
        ),
        ("Scripts dependency check (scripts/)", SCRIPTS_PASS_ARGS),
    )
    exit_code = 0
    for label, deptry_args in passes:
        rc = _run_pass(label, deptry_args)
        if rc != 0 and exit_code == 0:
            exit_code = rc
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
