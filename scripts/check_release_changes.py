"""Release packaging gate for pull request configuration and asset changes.

Determines whether pull request changes require running the cross-platform
PyInstaller and Syft release build matrix in ``.github/workflows/release.yml``.
Non-packaging tool/ratchet edits in ``pyproject.toml`` and in-place edits to
bundled documentation assets skip the 3-OS release build, whereas runtime,
build helper, manifest, lockfile, added/deleted/renamed bundled asset, or
unknown configuration edits trigger it (failing closed on parse or git errors).
"""

from __future__ import annotations

import argparse
import fnmatch
import subprocess
import sys
import tomllib
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

# Non-pyproject paths that always require running the release binary build.
RELEASE_PACKAGING_PATHS = frozenset(
    {
        ".github/workflows/release.yml",
        "LICENSE",
        "smart_autosorter/core/hashes_registry.py",
        "smart_autosorter/core/path_utils.py",
        "smart_autosorter/core/resilient_file_ops.py",
        "smart_autosorter/frozen_runtime.py",
        "scripts/build.py",
        "scripts/check_release_changes.py",
        "scripts/offline_bundle_utils.py",
        "scripts/pyinstaller_rthook_sqlite3.py",
        "scripts/verify_compiled_executable.py",
        "scripts/verify_pe_dependencies.py",
        "scripts/windows_pe_utils.py",
        "smart-autosorter.spec",
        "uv.lock",
    }
)

# Non-pyproject globs that always require running the release binary build.
RELEASE_PACKAGING_GLOBS: tuple[str, ...] = (".github/actions/setup-python-uv/**",)

# Bundled documentation and diagram asset globs verified by scripts/build.py
# and smart-autosorter.spec. Adding, deleting, or renaming matching files
# triggers the release build; in-place content edits ("M") skip it.
BUNDLED_ASSET_GLOBS: tuple[str, ...] = (
    "docs/**/*.md",
    "docs/assets/diagrams/*.svg",
)

# [tool.*] tables in pyproject.toml that affect dependency resolution or wheel packaging.
PACKAGING_TOOL_TABLES = frozenset(
    {
        "hatch",
        "uv",
    }
)

# Allowlisted [tool.*] tables in pyproject.toml that configure only lint, type,
# test, or coverage tooling and never alter built binaries or model weights.
NON_PACKAGING_TOOL_TABLES = frozenset(
    {
        "ruff",
        "ty",
        "pytest",
        "coverage",
        "deptry",
        "mypy",
    }
)

# Sub-tables under [tool.sortify] that affect release packaging (currently none).
PACKAGING_SORTIFY_SUBTABLES: frozenset[str] = frozenset()

# Allowlisted sub-tables under [tool.sortify] that hold only lint/test/type ratchets.
NON_PACKAGING_SORTIFY_SUBTABLES = frozenset(
    {
        "coverage-floors",
        "ruff-exception-ceilings",
        "ty-warning-ceilings",
    }
)


def _normalize_rel_path(raw_path: str) -> str:
    """Normalize a repository-relative path to POSIX forward slashes."""
    norm = raw_path.strip().replace("\\", "/")
    while norm.startswith("./"):
        norm = norm[2:]
    return norm.lstrip("/")


def _matches_glob(path: str, pattern: str) -> bool:
    """Match a POSIX relative path against a GitHub Actions-style glob pattern.

    Supports ``**`` matching zero or more path segments (so ``docs/**/*.md``
    matches both ``docs/user_guide.md`` and ``docs/adr/0001.md``) and single
    segment wildcards via ``fnmatchcase``.
    """
    norm_path = _normalize_rel_path(path)
    norm_pattern = _normalize_rel_path(pattern)
    if not norm_path or not norm_pattern:
        return False

    path_parts = [part for part in norm_path.split("/") if part]
    pat_parts = [part for part in norm_pattern.split("/") if part]

    def _match_at(pat_idx: int, path_idx: int) -> bool:
        if pat_idx == len(pat_parts):
            return path_idx == len(path_parts)
        pat_seg = pat_parts[pat_idx]
        if pat_seg == "**":
            if _match_at(pat_idx + 1, path_idx):
                return True
            return path_idx < len(path_parts) and _match_at(pat_idx, path_idx + 1)
        if path_idx >= len(path_parts):
            return False
        return fnmatch.fnmatchcase(path_parts[path_idx], pat_seg) and _match_at(
            pat_idx + 1, path_idx + 1
        )

    return _match_at(0, 0)


def is_bundled_asset_path(path: str) -> bool:
    """Return True when ``path`` matches any glob in ``BUNDLED_ASSET_GLOBS``."""
    return any(_matches_glob(path, pattern) for pattern in BUNDLED_ASSET_GLOBS)


def _strip_non_packaging_tool_tables(pyproject_data: dict[str, Any]) -> dict[str, Any]:
    """Return a shallow copy of parsed pyproject.toml with lint/type/test tool tables removed.

    Retains ``PACKAGING_TOOL_TABLES`` as well as any unknown ``[tool.*]`` or
    ``[tool.sortify.*]`` tables so unclassified additions fail closed.
    """
    filtered = dict(pyproject_data)
    raw_tool = filtered.get("tool")
    if not isinstance(raw_tool, dict):
        return filtered

    remaining_tools: dict[str, Any] = {}
    for tool_name, tool_cfg in raw_tool.items():
        if (
            tool_name in NON_PACKAGING_TOOL_TABLES
            and tool_name not in PACKAGING_TOOL_TABLES
        ):
            continue
        if tool_name == "sortify" and isinstance(tool_cfg, dict):
            remaining_sortify = {
                sub_key: sub_val
                for sub_key, sub_val in tool_cfg.items()
                if sub_key not in NON_PACKAGING_SORTIFY_SUBTABLES
                or sub_key in PACKAGING_SORTIFY_SUBTABLES
            }
            if remaining_sortify:
                remaining_tools[tool_name] = remaining_sortify
            continue
        remaining_tools[tool_name] = tool_cfg

    if remaining_tools:
        filtered["tool"] = remaining_tools
    else:
        filtered.pop("tool", None)
    return filtered


def pyproject_changes_affect_packaging(
    base_content: str | None,
    head_content: str | None,
) -> bool:
    """Return True if pyproject.toml changes affect build, packaging, or runtime dependencies.

    Fails closed (returns True) if either file is missing or cannot be parsed as valid TOML.
    """
    if base_content is None or head_content is None:
        return True
    try:
        base_data = tomllib.loads(base_content)
        head_data = tomllib.loads(head_content)
    except tomllib.TOMLDecodeError:
        return True

    return _strip_non_packaging_tool_tables(
        base_data
    ) != _strip_non_packaging_tool_tables(head_data)


def _record_status(
    statuses: dict[str, str],
    norm_path: str,
    status_code: str,
) -> None:
    """Store normalized git diff status while preserving non-M statuses on collisions."""
    existing = statuses.get(norm_path)
    if existing is None or (existing == "M" and status_code != "M"):
        statuses[norm_path] = status_code


def _parse_name_status(diff_output: str) -> tuple[list[str], dict[str, str]] | None:
    """Parse ``git diff --name-status`` output into ``(changed_files, file_statuses)``.

    Inspects both old and new paths for rename/copy lines (``R*`` / ``C*``).
    Returns ``None`` on malformed or status-less lines so callers fail closed.
    """
    changed_files: list[str] = []
    file_statuses: dict[str, str] = {}
    for raw_line in diff_output.splitlines():
        if not raw_line.strip():
            continue
        parts = raw_line.split("\t")
        if len(parts) < 2:
            return None
        status_code = parts[0].strip().upper()
        if not status_code:
            return None
        if status_code[0] in {"R", "C"}:
            if len(parts) != 3:
                return None
            old_path = _normalize_rel_path(parts[1])
            new_path = _normalize_rel_path(parts[2])
            if not old_path or not new_path:
                return None
            changed_files.extend((old_path, new_path))
            _record_status(file_statuses, old_path, status_code)
            _record_status(file_statuses, new_path, status_code)
        else:
            if len(parts) != 2:
                return None
            file_path = _normalize_rel_path(parts[1])
            if not file_path:
                return None
            changed_files.append(file_path)
            _record_status(file_statuses, file_path, status_code)
    return changed_files, file_statuses


def should_run_release_build(
    changed_files: Iterable[str],
    *,
    base_pyproject: str | None = None,
    head_pyproject: str | None = None,
    file_statuses: Mapping[str, str] | None = None,
) -> bool:
    """Return True when the changed files in a PR require running build-binaries."""
    normalized = {norm for path in changed_files if (norm := _normalize_rel_path(path))}
    if normalized & RELEASE_PACKAGING_PATHS:
        return True
    if any(
        _matches_glob(path, pattern)
        for path in normalized
        for pattern in RELEASE_PACKAGING_GLOBS
    ):
        return True

    normalized_statuses: dict[str, str] | None = None
    if file_statuses is not None:
        normalized_statuses = {}
        for raw_path, raw_status in file_statuses.items():
            norm_path = _normalize_rel_path(raw_path)
            status_code = raw_status.strip().upper()
            if norm_path:
                _record_status(normalized_statuses, norm_path, status_code)

    for path in normalized:
        if is_bundled_asset_path(path):
            if normalized_statuses is None:
                return True
            if normalized_statuses.get(path) != "M":
                return True

    if "pyproject.toml" in normalized:
        return pyproject_changes_affect_packaging(base_pyproject, head_pyproject)
    return False


def _git_output(repo_dir: Path, *args: str) -> str:
    res = subprocess.run(
        ["git", *args],
        cwd=repo_dir,
        check=True,
        capture_output=True,
        text=True,
    )
    return res.stdout


def _git_file_at_ref(repo_dir: Path, ref: str, path: str) -> str | None:
    res = subprocess.run(
        ["git", "show", f"{ref}:{path}"],
        cwd=repo_dir,
        check=False,
        capture_output=True,
        text=True,
    )
    if res.returncode != 0:
        return None
    return res.stdout


def evaluate_git_range(
    base_sha: str,
    head_sha: str,
    *,
    repo_dir: Path | None = None,
) -> bool:
    """Evaluate git diff between merge-base(base_sha, head_sha) and head_sha.

    Fails closed (returns True) if git history, refs, or diff statuses cannot be resolved.
    """
    cwd = repo_dir or Path.cwd()
    if not base_sha.strip() or not head_sha.strip():
        return True
    try:
        merge_base = _git_output(
            cwd, "merge-base", base_sha.strip(), head_sha.strip()
        ).strip()
        if not merge_base:
            return True
        diff_status_output = _git_output(
            cwd, "diff", "--name-status", merge_base, head_sha.strip()
        )
    except (OSError, subprocess.CalledProcessError):
        return True

    parsed = _parse_name_status(diff_status_output)
    if parsed is None:
        return True
    changed_files, file_statuses = parsed

    base_pyproject: str | None = None
    head_pyproject: str | None = None
    if "pyproject.toml" in set(changed_files):
        base_pyproject = _git_file_at_ref(cwd, merge_base, "pyproject.toml")
        head_pyproject = _git_file_at_ref(cwd, head_sha.strip(), "pyproject.toml")

    return should_run_release_build(
        changed_files,
        base_pyproject=base_pyproject,
        head_pyproject=head_pyproject,
        file_statuses=file_statuses,
    )


def main(argv: list[str] | None = None) -> int:
    """CLI entry point for release packaging gate."""
    parser = argparse.ArgumentParser(
        description="Determine whether PR changes require cross-platform release binary builds."
    )
    parser.add_argument("--base-sha", required=True, help="Base commit SHA of the PR.")
    parser.add_argument("--head-sha", required=True, help="Head commit SHA of the PR.")
    parser.add_argument(
        "--repo-dir",
        default=".",
        help="Path to the git repository (default: current directory).",
    )
    parser.add_argument(
        "--github-output",
        default="",
        help="Optional path to $GITHUB_OUTPUT file to write should_build=true|false.",
    )
    args = parser.parse_args(argv)

    should_build = evaluate_git_range(
        args.base_sha,
        args.head_sha,
        repo_dir=Path(args.repo_dir),
    )
    value = "true" if should_build else "false"
    if args.github_output:
        with open(args.github_output, "a", encoding="utf-8") as out_f:
            out_f.write(f"should_build={value}\n")
    print(f"should_build={value}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
