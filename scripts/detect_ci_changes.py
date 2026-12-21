"""Classify changed repository paths for CI Pipeline job gating.

Uses only the Python standard library so the lightweight ``changes`` job in
``.github/workflows/ci.yml`` can run without ``uv sync``. Supports scoped
change detection on ``pull_request`` and ``push`` events, and fails closed
(enabling all downstream CI jobs) on ``merge_group``, ``workflow_dispatch``,
missing/all-zero/non-ancestor SHAs, or any git error.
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
    BUNDLED_ASSET_GLOBS,
    RELEASE_PACKAGING_GLOBS,
    RELEASE_PACKAGING_PATHS,
    _matches_glob,
    _normalize_rel_path,
)
from scripts.detect_docs_build_flag import _git_output, _git_succeeds  # noqa: E402

# Explicit allowlist of non-code, non-packaging documentation and repo metadata
# files that are verified safe to skip unit/ML/offline/executable jobs.
# Any changed path outside this allowlist and the explicit code/test/packaging/
# asset categories fails closed (enables all CI jobs).
SAFE_DOCS_EXACT_PATHS = frozenset(
    {
        ".editorconfig",
        ".gitattributes",
        ".github/pull_request_template.md",
        ".gitignore",
        ".markdownlint-cli2.jsonc",
        "AGENTS.md",
        "CHANGELOG.md",
        "CLAUDE.md",
        "CONTEXT.md",
        "CONTRIBUTING.md",
        "PRIVACY.md",
        "README.md",
        "SECURITY.md",
        "mkdocs.yml",
    }
)

SAFE_DOCS_GLOBS: tuple[str, ...] = (
    ".github/ISSUE_TEMPLATE/**",
    "docs/assets/*.svg",
    "docs/assets/*.png",
)

CODE_EXACT_PATHS = frozenset(
    {
        ".gitleaks.toml",
        ".github/CODEOWNERS",
        ".github/actionlint.yaml",
        ".github/dependabot.yml",
        ".pre-commit-config.yaml",
        ".python-version",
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
    RELEASE_PACKAGING_PATHS
    | {
        ".github/workflows/ci.yml",
        ".github/workflows/maintenance.yml",
        ".python-version",
        "app/core/analyzer.py",
        "app/core/classifier.py",
        "app/core/ocr.py",
        "app/core/verifier.py",
        "pyproject.toml",
        "scripts/install_offline.py",
        "scripts/prepare_offline.py",
    }
)

ML_OR_PACKAGING_GLOBS: tuple[str, ...] = (
    *RELEASE_PACKAGING_GLOBS,
    ".github/actions/**",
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
    "tests/test_release*.py",
    "tests/test_pe_*.py",
    "tests/test_lite_build.py",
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
        "ACCESSIBILITY.md",
        "CODE_OF_CONDUCT.md",
        "CONTRIBUTING.md",
        "README.md",
        "SECURITY.md",
        "docs/index.md",
        "scripts/capture_readme_assets.py",
        "scripts/lint_readme_editorial.py",
    }
)

README_GLOBS: tuple[str, ...] = (
    "docs/assets/*.svg",
    "docs/assets/*.png",
)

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


def _matches_path(
    path: str,
    exact: frozenset[str],
    globs: tuple[str, ...],
) -> bool:
    if path in exact:
        return True
    return any(_matches_glob(path, pattern) for pattern in globs)


def _matches_any(
    paths: set[str],
    exact: frozenset[str],
    globs: tuple[str, ...],
) -> bool:
    if paths & exact:
        return True
    return any(_matches_glob(path, pattern) for path in paths for pattern in globs)


def _is_known_path(path: str) -> bool:
    """Return True when ``path`` belongs to an explicitly classified category or safe-docs allowlist."""
    return (
        _matches_path(path, SAFE_DOCS_EXACT_PATHS, SAFE_DOCS_GLOBS)
        or _matches_path(path, CODE_EXACT_PATHS, CODE_GLOBS)
        or _matches_path(path, frozenset(), TESTS_GLOBS)
        or _matches_path(path, ML_OR_PACKAGING_EXACT_PATHS, ML_OR_PACKAGING_GLOBS)
        or _matches_path(path, CLI_EXACT_PATHS, CLI_GLOBS)
        or _matches_path(path, README_EXACT_PATHS, README_GLOBS)
        or _matches_path(path, frozenset(), BUNDLED_ASSET_GLOBS)
    )


def classify_changed_paths(changed_files: Iterable[str]) -> dict[str, bool]:
    """Classify changed repository paths into CI category and job-gating booleans.

    Fails closed (returns all-True) when ``changed_files`` is empty or contains
    any unrecognized path outside the explicit safe-docs allowlist and known
    code, test, packaging, CLI, README, and bundled-asset categories.
    """
    normalized = {norm for path in changed_files if (norm := _normalize_rel_path(path))}
    if not normalized:
        return dict(ALL_TRUE_FLAGS)

    if any(not _is_known_path(path) for path in normalized):
        return dict(ALL_TRUE_FLAGS)

    code = _matches_any(normalized, CODE_EXACT_PATHS, CODE_GLOBS)
    tests = _matches_any(normalized, frozenset(), TESTS_GLOBS)
    ml_or_packaging = _matches_any(
        normalized, ML_OR_PACKAGING_EXACT_PATHS, ML_OR_PACKAGING_GLOBS
    )
    cli = _matches_any(normalized, CLI_EXACT_PATHS, CLI_GLOBS)
    readme = _matches_any(normalized, README_EXACT_PATHS, README_GLOBS)
    bundled_assets = _matches_any(normalized, frozenset(), BUNDLED_ASSET_GLOBS)

    return {
        "code": code,
        "tests": tests,
        "ml_or_packaging": ml_or_packaging,
        "cli": cli,
        "readme": readme,
        "run_tests": code or tests or ml_or_packaging,
        "run_heavy": ml_or_packaging,
        "run_offline": ml_or_packaging,
        "run_lite": ml_or_packaging or cli or bundled_assets,
        "run_readme_lint": readme,
    }


def _is_valid_sha(sha: str) -> bool:
    """Return True when ``sha`` is non-empty, not all zeros, and not option-like."""
    return bool(sha) and set(sha) != {"0"} and not sha.startswith("-")


def detect_ci_changes(
    env: Mapping[str, str] | None = None,
    cwd: Path | None = None,
) -> dict[str, bool]:
    """Compute CI gating booleans for the active GitHub Actions event.

    Scopes ``pull_request`` events using ``merge-base(BASE_SHA, HEAD_SHA)..HEAD_SHA``
    and ``push`` events using ``BEFORE_SHA..HEAD_SHA`` after verifying both commits
    exist and ``BEFORE_SHA`` is an ancestor of ``HEAD_SHA``. Always returns all-True
    on ``merge_group``, ``workflow_dispatch``, missing/invalid/non-ancestor SHAs,
    or whenever git history cannot be resolved.
    """
    environ = os.environ if env is None else env
    event_name = environ.get("EVENT_NAME", "").strip()
    head_sha = environ.get("HEAD_SHA", "").strip()

    if event_name == "pull_request":
        base_sha = environ.get("BASE_SHA", "").strip()
        if not base_sha or not head_sha:
            return dict(ALL_TRUE_FLAGS)

        merge_base_raw = _git_output(["merge-base", base_sha, head_sha], cwd=cwd)
        if merge_base_raw is None:
            return dict(ALL_TRUE_FLAGS)
        diff_base = merge_base_raw.strip()
        if not diff_base:
            return dict(ALL_TRUE_FLAGS)
    elif event_name == "push":
        before_sha = environ.get("BEFORE_SHA", "").strip()
        if not _is_valid_sha(before_sha) or not _is_valid_sha(head_sha):
            return dict(ALL_TRUE_FLAGS)

        if not _git_succeeds(["cat-file", "-e", f"{before_sha}^{{commit}}"], cwd=cwd):
            return dict(ALL_TRUE_FLAGS)
        if not _git_succeeds(["cat-file", "-e", f"{head_sha}^{{commit}}"], cwd=cwd):
            return dict(ALL_TRUE_FLAGS)
        if not _git_succeeds(
            ["merge-base", "--is-ancestor", before_sha, head_sha], cwd=cwd
        ):
            return dict(ALL_TRUE_FLAGS)
        diff_base = before_sha
    else:
        return dict(ALL_TRUE_FLAGS)

    changed_raw = _git_output(
        ["diff", "--name-only", "--no-renames", diff_base, head_sha],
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
