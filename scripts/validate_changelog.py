#!/usr/bin/env python3
"""Validate CHANGELOG.md release entries against pyproject.toml [project].version.

Uses only the Python standard library so CI and release workflows can run it
directly with Python 3.12 or ``uv run python``:

1. Reads ``[project].version`` from ``pyproject.toml``.
2. Locates the matching ``## [<version>] - YYYY-MM-DD`` heading in ``CHANGELOG.md``.
3. Requires at least one Keep a Changelog 1.1.0 subsection (``Added``,
   ``Changed``, ``Deprecated``, ``Removed``, ``Fixed``, or ``Security``) with
   bullet entries and rejects empty subsections.
4. Requires a non-empty ``### Added`` subsection for final ``X.Y.0`` releases
   (patch version ``0``), while allowing patch releases (``X.Y.Z`` with
   ``Z > 0``) and pre-releases (e.g. ``0.2.0a1``) without ``### Added``.
"""

from __future__ import annotations

import argparse
import datetime
import re
import sys
import tomllib
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_PYPROJECT_PATH = REPO_ROOT / "pyproject.toml"
DEFAULT_CHANGELOG_PATH = REPO_ROOT / "CHANGELOG.md"

KEEP_A_CHANGELOG_SUBSECTIONS: frozenset[str] = frozenset(
    {"Added", "Changed", "Deprecated", "Removed", "Fixed", "Security"}
)

_FENCE_RE = re.compile(r"^\s{0,3}(`{3,}|~{3,})")
_H2_RE = re.compile(r"^##\s+")
_RELEASE_HEADING_RE = re.compile(
    r"^##\s+\[(?P<version>[^\]]+)\]\s+-\s+(?P<date>\d{4}-\d{2}-\d{2})\s*$"
)
_H3_RE = re.compile(r"^###\s+(?P<title>.+?)\s*$")
_BULLET_RE = re.compile(r"^\s*[-*]\s+\S")
_FINAL_MINOR_ZERO_PATCH_RE = re.compile(r"^\d+\.\d+\.0$")


@dataclass(frozen=True)
class ValidationError:
    """Single validation violation in a changelog file."""

    path: Path
    line: int
    message: str

    def format(self, repo_root: Path | None = None) -> str:
        """Format the validation error with a relative path when possible."""
        display = self.path
        if repo_root is not None:
            resolved = self.path.resolve()
            root_resolved = repo_root.resolve()
            if resolved.is_relative_to(root_resolved):
                display = resolved.relative_to(root_resolved)
        return f"{display.as_posix()}:{self.line}: {self.message}"


@dataclass
class _SubsectionRecord:
    """Tracked Keep a Changelog subsection within a release entry."""

    name: str
    line: int
    bullet_count: int = 0


def load_project_version(pyproject_path: Path) -> str:
    """Load ``[project].version`` from ``pyproject.toml``."""
    with pyproject_path.open("rb") as fh:
        data = tomllib.load(fh)
    project = data.get("project")
    if not isinstance(project, dict):
        raise ValueError(f"Missing [project] table in {pyproject_path}")
    raw_version = project.get("version")
    if not isinstance(raw_version, str) or not raw_version.strip():
        raise ValueError(f"Missing [project].version in {pyproject_path}")
    return raw_version.strip()


def requires_added_section(version: str) -> bool:
    """Return True if *version* is a final ``X.Y.0`` release requiring ``### Added``."""
    return _FINAL_MINOR_ZERO_PATCH_RE.fullmatch(version.strip()) is not None


def _is_valid_iso_date(date_str: str) -> bool:
    """Return True if *date_str* is a valid ``YYYY-MM-DD`` calendar date."""
    try:
        datetime.date.fromisoformat(date_str)
    except ValueError:
        return False
    return True


def validate_changelog_text(
    text: str,
    version: str,
    path: Path,
) -> list[ValidationError]:
    """Validate that *text* contains a complete changelog entry for *version*."""
    target_version = version.strip()
    if not target_version:
        return [
            ValidationError(
                path=path,
                line=1,
                message="Target release version must be non-empty.",
            )
        ]

    errors: list[ValidationError] = []
    lines = text.splitlines()

    in_fence = False
    fence_char = ""
    fence_len = 0

    matched_headings: list[tuple[int, str]] = []
    in_target_section = False
    subsections: list[_SubsectionRecord] = []
    current_subsection: _SubsectionRecord | None = None

    for line_no, raw_line in enumerate(lines, start=1):
        fence_match = _FENCE_RE.match(raw_line)
        if fence_match:
            marker = fence_match.group(1)
            if not in_fence:
                in_fence = True
                fence_char = marker[0]
                fence_len = len(marker)
                continue
            if marker[0] == fence_char and len(marker) >= fence_len:
                in_fence = False
                fence_char = ""
                fence_len = 0
                continue

        if in_fence:
            continue

        if _H2_RE.match(raw_line):
            heading_match = _RELEASE_HEADING_RE.match(raw_line)
            if (
                heading_match
                and heading_match.group("version").strip() == target_version
            ):
                date_str = heading_match.group("date")
                matched_headings.append((line_no, date_str))
                if len(matched_headings) == 1:
                    in_target_section = True
                    current_subsection = None
                    if not _is_valid_iso_date(date_str):
                        errors.append(
                            ValidationError(
                                path=path,
                                line=line_no,
                                message=(
                                    f"Release heading for [{target_version}] has "
                                    f"invalid ISO date {date_str!r}."
                                ),
                            )
                        )
                else:
                    in_target_section = False
                    current_subsection = None
                    errors.append(
                        ValidationError(
                            path=path,
                            line=line_no,
                            message=(
                                f"Duplicate changelog heading for version "
                                f"[{target_version}]."
                            ),
                        )
                    )
            else:
                in_target_section = False
                current_subsection = None
            continue

        if not in_target_section:
            continue

        h3_match = _H3_RE.match(raw_line)
        if h3_match:
            title = h3_match.group("title").strip()
            if title in KEEP_A_CHANGELOG_SUBSECTIONS:
                record = _SubsectionRecord(name=title, line=line_no)
                subsections.append(record)
                current_subsection = record
            else:
                current_subsection = None
            continue

        if current_subsection is not None and _BULLET_RE.match(raw_line):
            current_subsection.bullet_count += 1

    if not matched_headings:
        return [
            ValidationError(
                path=path,
                line=1,
                message=(
                    f"Missing changelog heading '## [{target_version}] - YYYY-MM-DD' "
                    f"in {path.name}."
                ),
            )
        ]

    section_line = matched_headings[0][0]
    populated_subsections = [sub for sub in subsections if sub.bullet_count > 0]

    for sub in subsections:
        if sub.bullet_count == 0:
            errors.append(
                ValidationError(
                    path=path,
                    line=sub.line,
                    message=(
                        f"Subsection '### {sub.name}' under [{target_version}] "
                        f"must contain at least one bullet entry."
                    ),
                )
            )

    if not populated_subsections:
        errors.append(
            ValidationError(
                path=path,
                line=section_line,
                message=(
                    f"Release [{target_version}] must contain at least one Keep a "
                    f"Changelog subsection ({', '.join(sorted(KEEP_A_CHANGELOG_SUBSECTIONS))}) "
                    f"with bullet entries."
                ),
            )
        )

    if requires_added_section(target_version):
        has_populated_added = any(
            sub.name == "Added" and sub.bullet_count > 0 for sub in subsections
        )
        if not has_populated_added:
            errors.append(
                ValidationError(
                    path=path,
                    line=section_line,
                    message=(
                        f"Release [{target_version}] (patch version 0) requires a "
                        f"non-empty '### Added' subsection."
                    ),
                )
            )

    return errors


def validate_changelog(
    repo_root: Path = REPO_ROOT,
    *,
    pyproject_path: Path | None = None,
    changelog_path: Path | None = None,
    version: str | None = None,
) -> list[ValidationError]:
    """Validate ``CHANGELOG.md`` in *repo_root* against ``pyproject.toml``."""
    resolved_pyproject = pyproject_path or (repo_root / "pyproject.toml")
    resolved_changelog = changelog_path or (repo_root / "CHANGELOG.md")
    target_version = (
        version.strip()
        if version is not None
        else load_project_version(resolved_pyproject)
    )

    if not resolved_changelog.is_file():
        return [
            ValidationError(
                path=resolved_changelog,
                line=1,
                message=f"Changelog file not found: {resolved_changelog}",
            )
        ]

    text = resolved_changelog.read_text(encoding="utf-8")
    return validate_changelog_text(text, target_version, resolved_changelog)


def build_parser() -> argparse.ArgumentParser:
    """Build the CLI argument parser."""
    parser = argparse.ArgumentParser(
        description=(
            "Validate CHANGELOG.md against pyproject.toml [project].version "
            "using Keep a Changelog 1.1.0 rules."
        )
    )
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=REPO_ROOT,
        help="Repository root directory (default: detected from script path).",
    )
    parser.add_argument(
        "--pyproject",
        type=Path,
        default=None,
        help="Path to pyproject.toml (default: <repo-root>/pyproject.toml).",
    )
    parser.add_argument(
        "--changelog",
        type=Path,
        default=None,
        help="Path to CHANGELOG.md (default: <repo-root>/CHANGELOG.md).",
    )
    parser.add_argument(
        "--version",
        type=str,
        default=None,
        help="Override target version instead of reading pyproject.toml.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point."""
    parser = build_parser()
    args = parser.parse_args(argv)
    repo_root: Path = args.repo_root.resolve()
    pyproject_path: Path = (
        args.pyproject.resolve()
        if args.pyproject is not None
        else (repo_root / "pyproject.toml")
    )
    changelog_path: Path = (
        args.changelog.resolve()
        if args.changelog is not None
        else (repo_root / "CHANGELOG.md")
    )

    try:
        target_version = (
            args.version.strip()
            if args.version is not None
            else load_project_version(pyproject_path)
        )
        errors = validate_changelog(
            repo_root=repo_root,
            pyproject_path=pyproject_path,
            changelog_path=changelog_path,
            version=target_version,
        )
    except (OSError, ValueError, tomllib.TOMLDecodeError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    if errors:
        for err in errors:
            print(f"ERROR: {err.format(repo_root)}", file=sys.stderr)
        return 1

    print(
        f"Changelog validation passed for version {target_version!r} "
        f"({changelog_path.name})."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
