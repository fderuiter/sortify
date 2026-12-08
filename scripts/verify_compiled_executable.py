"""Smoke-test the compiled ``smart-autosorter`` executable in CI and release builds.

Uses only the Python standard library. Verifies the compiled binary exists,
exits 0 on ``--smoke-test`` (printing ``smoke_test_error.txt`` from all
supported fallback paths with safe UTF-8 replacement decoding on failure), and
exits 0 with non-empty output on ``--help``.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path


def _smoke_error_log_paths(base_dir: Path, home_dir: Path) -> list[Path]:
    """Return candidate ``smoke_test_error.txt`` paths in lookup priority order."""
    return [
        base_dir / "smoke_test_error.txt",
        base_dir / "dist" / "smart-autosorter" / "smoke_test_error.txt",
        home_dir / ".autosorter" / "smoke_test_error.txt",
    ]


def verify_compiled_executable(
    base_dir: Path | None = None,
    home_dir: Path | None = None,
    platform: str | None = None,
) -> int:
    """Run ``--smoke-test`` and ``--help`` against the compiled CLI executable."""
    root = Path(".") if base_dir is None else base_dir
    resolved_home = Path.home() if home_dir is None else home_dir
    target_platform = sys.platform if platform is None else platform

    exe_ext = ".exe" if target_platform == "win32" else ""
    cli_exe = root / "dist" / "smart-autosorter" / f"smart-autosorter{exe_ext}"
    if not cli_exe.exists():
        print(f"Missing CLI executable target: {cli_exe}")
        return 1

    res = subprocess.run([str(cli_exe), "--smoke-test"], cwd=base_dir, check=False)
    if res.returncode != 0:
        print(f"Smoke test failed with exit code {res.returncode}")
        found_log = False
        for path in _smoke_error_log_paths(root, resolved_home):
            if path.exists():
                content = path.read_text(encoding="utf-8", errors="replace")
                print("=== smoke_test_error.txt ===")
                print(content)
                found_log = True
                break
        if not found_log:
            print("No smoke_test_error.txt found.")
        return res.returncode

    help_res = subprocess.run(
        [str(cli_exe), "--help"],
        cwd=base_dir,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if help_res.returncode != 0 or not help_res.stdout.strip():
        print(f"CLI --help check failed with exit code {help_res.returncode}")
        if help_res.stderr:
            print(help_res.stderr)
        return help_res.returncode or 1

    return 0


def main() -> int:
    """Run the compiled executable smoke test and return the exit code."""
    return verify_compiled_executable()


if __name__ == "__main__":
    sys.exit(main())
