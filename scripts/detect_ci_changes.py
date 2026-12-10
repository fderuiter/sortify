"""Classify changed repository paths for CI Pipeline job gating.

Uses only the Python standard library so the lightweight ``changes`` job in
``.github/workflows/ci.yml`` can run without ``uv sync``. Fails closed (enabling
all downstream CI jobs) on ``merge_group``, ``workflow_dispatch``, missing SHAs,
or any git error.
"""

from __future__ import annotations

import argparse
import os
import sys
from collections.abc import Iterable, Mapping
from pathlib import Path

_REPO_ROOT = str(Path(__file__).resolve().parents[1])
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from scripts.check_release_changes import (  # noqa: E402
    _matches_glob,
    _normalize_rel_path,
)
from scripts.detect_docs_build_flag import _git_output  # noqa: E402

CODE_EXACT_PATHS = frozenset(
    {
        ".gitleaks.toml",
        ".github/CODEOWNERS",
        ".github/actionlint.yaml",
        ".github/dependabot.yml",
        ".pre-commit-config.yaml",
        "network_rules.json",
        "pyproject.toml",
        "sandbox_cli.py",
        "smart-autosorter.spec",
        "uv.lock",
    }
)

CODE_GLOBS: tuple[str, ...] = (
    "app/**",
    "scripts/**",
    ".github/workflows/**",
    ".github/actions/**",
    ".github/rulesets/**",
    ".github/AGENTS/**",
)

TESTS_GLOBS: tuple[str, ...] = ("tests/**",)

ML_OR_PACKAGING_EXACT_PATHS = frozenset(
    {
        ".github/workflows/ci.yml",
        "LICENSE",
        "app/core/analyzer.py",
        "app/core/classifier.py",
        "app/core/hashes_registry.py",
        "app/core/ocr.py",
        "app/core/path_utils.py",
        "app/core/resilient_file_ops.py",
        "app/core/verifier.py",
        "app/frozen_runtime.py",
        "pyproject.toml",
        "scripts/build.py",
        "scripts/install_offline.py",
        "scripts/offline_bundle_utils.py",
        "scripts/prepare_offline.py",
        "scripts/pyinstaller_rthook_sqlite3.py",
        "scripts/verify_compiled_executable.py",
        "scripts/verify_pe_dependencies.py",
        "scripts/windows_pe_utils.py",
        "smart-autosorter.spec",
        "uv.lock",
    }
)

ML_OR_PACKAGING_GLOBS: tuple[str, ...] = (
    ".github/actions/setup-python-uv/**",
    "app/core/ml_*.py",
    "app/core/model_*.py",
    "app/core/onnx*.py",
    "app/core/llm*.py",
    "app/core/embeddings*.py",
    "app/core/clustering*.py",
    "tests/test_ml*.py",
    "tests/test_offline*.py",
    "tests/test_build*.py",
    "tests/test_ocr*.py",
    "tests/test_heavy*.py",
    "tests/test_verifier*.py",
    "tests/test_model*.py",
)

CLI_EXACT_PATHS = frozenset(
    {
        "app/frozen_runtime.py",
        "app/main.py",
        "sandbox_cli.py",
        "scripts/test_cli.py",
    }
)

CLI_GLOBS: tuple[str, ...] = ("app/cli/**",)

README_EXACT_PATHS = frozenset(
    {
        ".markdownlint-cli2.jsonc",
        "CONTRIBUTING.md",
        "README.md",
        "SECURITY.md",
        "scripts/capture_readme_assets.py",
        "scripts/lint_readme_editorial.py",
    }
)

README_GLOBS: tuple[str, ...] = ("docs/assets/**",)

ALL_TRUE_FLAGS: dict[str, bool] = {
    "code": True,
    "tests": True,
    "ml_or_packaging": True,
    "cli": True,
    "readme": True,
    "run_tests": True,
    "run_heavy": True,
    "run_offline": True,
    "run_lite": True,
    "run_readme_lint": True,
}


def _matches_any(
    paths: set[str],
    exact: frozenset[str],
    globs: tuple[str, ...],
) -> bool:
    if paths & exact:
        return True
    return any(_matches_glob(path, pattern) for path in paths for pattern in globs)


def classify_changed_paths(changed_files: Iterable[str]) -> dict[str, bool]:
    """Classify changed repository paths into CI category and job-gating booleans."""
    normalized = {norm for path in changed_files if (norm := _normalize_rel_path(path))}
    if not normalized:
        return dict(ALL_TRUE_FLAGS)

    code = _matches_any(normalized, CODE_EXACT_PATHS, CODE_GLOBS)
    tests = _matches_any(normalized, frozenset(), TESTS_GLOBS)
    ml_or_packaging = _matches_any(
        normalized, ML_OR_PACKAGING_EXACT_PATHS, ML_OR_PACKAGING_GLOBS
    )
    cli = _matches_any(normalized, CLI_EXACT_PATHS, CLI_GLOBS)
    readme = _matches_any(normalized, README_EXACT_PATHS, README_GLOBS)

    return {
        "code": code,
        "tests": tests,
        "ml_or_packaging": ml_or_packaging,
        "cli": cli,
        "readme": readme,
        "run_tests": code or tests,
        "run_heavy": ml_or_packaging,
        "run_offline": ml_or_packaging,
        "run_lite": ml_or_packaging or cli,
        "run_readme_lint": readme,
    }


def detect_ci_changes(
    env: Mapping[str, str] | None = None,
    cwd: Path | None = None,
) -> dict[str, bool]:
    """Compute CI gating booleans for the active GitHub Actions event.

    Always returns all-True on non-``pull_request`` events (``merge_group``,
    ``workflow_dispatch``) or whenever git history cannot be resolved.
    """
    environ = os.environ if env is None else env
    event_name = environ.get("EVENT_NAME", "")
    if event_name != "pull_request":
        return dict(ALL_TRUE_FLAGS)

    base_sha = environ.get("BASE_SHA", "").strip()
    head_sha = environ.get("HEAD_SHA", "").strip()
    if not base_sha or not head_sha:
        return dict(ALL_TRUE_FLAGS)

    merge_base_raw = _git_output(["merge-base", base_sha, head_sha], cwd=cwd)
    if merge_base_raw is None:
        return dict(ALL_TRUE_FLAGS)
    merge_base = merge_base_raw.strip()
    if not merge_base:
        return dict(ALL_TRUE_FLAGS)

    changed_raw = _git_output(
        ["diff", "--name-only", "--no-renames", merge_base, head_sha],
        cwd=cwd,
    )
    if changed_raw is None:
        return dict(ALL_TRUE_FLAGS)

    return classify_changed_paths(changed_raw.splitlines())


def main(argv: list[str] | None = None) -> int:
    """CLI entry point that emits CI change-gating outputs."""
    parser = argparse.ArgumentParser(
        description="Classify changed paths for CI Pipeline job gating."
    )
    parser.add_argument(
        "--github-output",
        default=os.environ.get("GITHUB_OUTPUT", ""),
        help="Optional path to $GITHUB_OUTPUT file.",
    )
    args = parser.parse_args(argv)

    flags = detect_ci_changes()
    lines = [f"{key}={'true' if value else 'false'}" for key, value in flags.items()]
    if args.github_output:
        with open(args.github_output, "a", encoding="utf-8") as out_f:
            for line in lines:
                out_f.write(f"{line}\n")
    for line in lines:
        print(line)
    return 0


if __name__ == "__main__":
    sys.exit(main())
