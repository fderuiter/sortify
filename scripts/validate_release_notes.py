#!/usr/bin/env python3
"""Validate release notes and documentation installation commands.

Uses only the Python standard library so CI and release workflows can run it
directly with Python 3.12 or ``uv run python``:

1. Reads ``[project].name`` and ``[project].version`` from ``pyproject.toml``.
2. Rejects install commands targeting the unrelated ``sortify`` PyPI package
   (``pip install``, ``uv tool install``, ``uvx``, ``pipx install``) across
   ``docs/releases/*.md``, ``README.md``, and ``docs/*.md`` while allowing
   explanatory prose that warns against the unrelated package.
3. Requires ``pip`` commands installing ``<project.name>[ml]`` in
   ``docs/releases/*.md`` to pass the CPU PyTorch ``--extra-index-url``
   (https://download.pytorch.org/whl/cpu).
"""

from __future__ import annotations

import argparse
import re
import shlex
import sys
import tomllib
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_PYPROJECT_PATH = REPO_ROOT / "pyproject.toml"
PYTORCH_CPU_INDEX_URL = "https://download.pytorch.org/whl/cpu"
FORBIDDEN_PACKAGE_NAME = "sortify"
SAFE_TAG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")

_FENCE_RE = re.compile(r"^\s*(`{3,}|~{3,})")
_INLINE_CODE_RE = re.compile(r"`([^`\n]+)`")
_COMMAND_SPLIT_RE = re.compile(r"\s*(?:&&|\|\||;|\|)\s*")
_REQ_NAME_RE = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]*)(?:\[([^\]]*)\])?")

# Bare install command detector for prose outside fenced/inline code.
_BARE_INSTALL_RE = re.compile(
    r"(?<![A-Za-z0-9_./-])"
    r"((?:(?:python3?(?:\.\d+)?\s+-m\s+|uv\s+)?pip3?\s+install|"
    r"uv\s+tool\s+install|"
    r"pipx\s+install|"
    r"uvx)"
    r"(?:\s+[^,\)\.;\n`]+)?)"
)

# Options that consume a separate non-package argument token.
_VALUE_FLAGS = frozenset(
    {
        "-c",
        "--constraint",
        "-e",
        "--editable",
        "-f",
        "--find-links",
        "-i",
        "--index-url",
        "--extra-index-url",
        "-p",
        "--python",
        "-r",
        "--requirement",
        "-t",
        "--target",
        "--prefix",
        "--root",
        "--src",
        "--cache-dir",
        "--config-settings",
        "--pip-args",
        "--suffix",
        "--index",
        "--default-index",
        "--with-requirements",
        "--python-preference",
        "--exclude-newer",
    }
)

# Options whose value is itself a package/requirement specifier.
_PACKAGE_VALUE_FLAGS = frozenset({"--from", "--with"})


@dataclass(frozen=True)
class ProjectMetadata:
    """Distribution metadata loaded from ``pyproject.toml``."""

    name: str
    version: str


@dataclass(frozen=True)
class ValidationError:
    """Single validation violation in a markdown document."""

    path: Path
    line: int
    message: str

    def format(self, repo_root: Path | None = None) -> str:
        display_path = self.path
        if repo_root is not None:
            try:
                display_path = self.path.resolve().relative_to(repo_root.resolve())
            except ValueError:
                display_path = self.path
        return f"{display_path.as_posix()}:{self.line}: {self.message}"


def normalize_package_name(name: str) -> str:
    """Normalize a Python distribution name according to PEP 503."""
    return re.sub(r"[-_.]+", "-", name).strip().lower()


def load_project_metadata(pyproject_path: Path) -> ProjectMetadata:
    """Load ``[project].name`` and ``[project].version`` from ``pyproject.toml``."""
    with pyproject_path.open("rb") as fh:
        data = tomllib.load(fh)
    project = data.get("project")
    if not isinstance(project, dict):
        raise ValueError(f"Missing [project] table in {pyproject_path}")
    name = str(project.get("name", "")).strip()
    version = str(project.get("version", "")).strip()
    if not name:
        raise ValueError(f"Missing [project].name in {pyproject_path}")
    if not version:
        raise ValueError(f"Missing [project].version in {pyproject_path}")
    return ProjectMetadata(name=name, version=version)


def _strip_shell_comment(line: str) -> str:
    """Strip unquoted ``#`` comments from a shell command line."""
    in_single = False
    in_double = False
    escaped = False
    for idx, ch in enumerate(line):
        if escaped:
            escaped = False
            continue
        if ch == "\\" and not in_single:
            escaped = True
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif ch == "#" and not in_single and not in_double:
            if idx == 0 or line[idx - 1].isspace():
                return line[:idx]
    return line


def _tokenize_command(cmd: str) -> list[str]:
    """Tokenize a shell command string safely, falling back to whitespace split."""
    try:
        return shlex.split(cmd, comments=True, posix=True)
    except ValueError:
        return [tok.strip("'\"") for tok in cmd.split() if tok.strip("'\"")]


def _classify_install_command(tokens: list[str]) -> tuple[str, list[str]] | None:
    """Identify supported install commands and return ``(kind, remaining_args)``.

    Supported kinds: ``"pip"``, ``"uv-pip"``, ``"uv-tool"``, ``"pipx"``, ``"uvx"``.
    """
    if not tokens:
        return None
    idx = 0
    # Skip leading env assignments (e.g. FOO=bar pip install ...) or sudo/env.
    while idx < len(tokens):
        tok = tokens[idx]
        if tok in {"sudo", "env"} or (
            "=" in tok
            and not tok.startswith("-")
            and tok.split("=", 1)[0].isidentifier()
        ):
            idx += 1
            continue
        break
    rest = tokens[idx:]
    if not rest:
        return None

    head = rest[0]
    if head in {"pip", "pip3"} and len(rest) >= 2 and rest[1] == "install":
        return ("pip", rest[2:])
    if (
        re.fullmatch(r"python3?(?:\.\d+)?", head)
        and len(rest) >= 4
        and rest[1] == "-m"
        and rest[2] in {"pip", "pip3"}
        and rest[3] == "install"
    ):
        return ("pip", rest[4:])
    if head == "uv" and len(rest) >= 3 and rest[1] == "pip" and rest[2] == "install":
        return ("uv-pip", rest[3:])
    if head == "uv" and len(rest) >= 3 and rest[1] == "tool" and rest[2] == "install":
        return ("uv-tool", rest[3:])
    if head == "pipx" and len(rest) >= 2 and rest[1] == "install":
        return ("pipx", rest[2:])
    if head == "uvx":
        return ("uvx", rest[1:])
    return None


def _parse_requirement_token(token: str) -> tuple[str, set[str]] | None:
    """Extract ``(normalized_name, extras)`` from a requirement specifier token."""
    cleaned = token.strip().strip("'\"")
    if not cleaned or cleaned.startswith(
        ("-", ".", "/", "http://", "https://", "git+")
    ):
        return None
    if cleaned.endswith((".whl", ".tar.gz", ".zip", ".txt")):
        return None
    match = _REQ_NAME_RE.match(cleaned)
    if not match:
        return None
    pkg_name = normalize_package_name(match.group(1))
    raw_extras = match.group(2) or ""
    extras = {normalize_package_name(e) for e in raw_extras.split(",") if e.strip()}
    return pkg_name, extras


def _extract_command_targets(
    kind: str, args: list[str]
) -> tuple[list[tuple[str, set[str]]], list[str]]:
    """Return ``(requirements, extra_index_urls)`` for a classified install command."""
    requirements: list[tuple[str, set[str]]] = []
    extra_index_urls: list[str] = []
    has_from_flag = False
    i = 0
    while i < len(args):
        tok = args[i]
        if tok == "--":
            i += 1
            if kind == "uvx":
                if i < len(args) and not has_from_flag:
                    parsed = _parse_requirement_token(args[i])
                    if parsed is not None:
                        requirements.append(parsed)
                break
            while i < len(args):
                parsed = _parse_requirement_token(args[i])
                if parsed is not None:
                    requirements.append(parsed)
                i += 1
            break

        if tok.startswith("--extra-index-url="):
            extra_index_urls.append(tok.split("=", 1)[1].strip("'\""))
            i += 1
            continue
        if tok == "--extra-index-url":
            if i + 1 < len(args):
                extra_index_urls.append(args[i + 1].strip("'\""))
                i += 2
            else:
                i += 1
            continue

        matched_pkg_flag = False
        for flag in _PACKAGE_VALUE_FLAGS:
            if tok == flag:
                if flag == "--from":
                    has_from_flag = True
                if i + 1 < len(args):
                    parsed = _parse_requirement_token(args[i + 1])
                    if parsed is not None:
                        requirements.append(parsed)
                    i += 2
                else:
                    i += 1
                matched_pkg_flag = True
                break
            if tok.startswith(f"{flag}="):
                if flag == "--from":
                    has_from_flag = True
                parsed = _parse_requirement_token(tok.split("=", 1)[1])
                if parsed is not None:
                    requirements.append(parsed)
                i += 1
                matched_pkg_flag = True
                break
        if matched_pkg_flag:
            continue

        if tok in _VALUE_FLAGS:
            i += 2
            continue
        if tok.startswith("-"):
            i += 1
            continue

        parsed = _parse_requirement_token(tok)
        if parsed is not None:
            requirements.append(parsed)
        if kind == "uvx":
            # Remaining tokens after the first positional argument are args to the tool.
            break
        i += 1

    return requirements, extra_index_urls


def _iter_commands_in_markdown(content: str) -> list[tuple[int, str]]:
    """Extract ``(line_number, command_text)`` pairs from markdown content."""
    commands: list[tuple[int, str]] = []
    lines = content.splitlines()
    in_fence = False
    fence_char = ""
    fence_len = 0
    pending_line_no: int | None = None
    pending_parts: list[str] = []

    def _flush_pending() -> None:
        nonlocal pending_line_no, pending_parts
        if pending_line_no is not None and pending_parts:
            joined = " ".join(pending_parts).strip()
            if joined:
                for segment in _COMMAND_SPLIT_RE.split(joined):
                    seg = segment.strip()
                    if seg:
                        commands.append((pending_line_no, seg))
        pending_line_no = None
        pending_parts = []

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
                _flush_pending()
                in_fence = False
                fence_char = ""
                fence_len = 0
                continue

        if in_fence:
            cleaned = _strip_shell_comment(raw_line).strip()
            if not cleaned:
                _flush_pending()
                continue
            if pending_line_no is None:
                pending_line_no = line_no
            if cleaned.endswith("\\"):
                pending_parts.append(cleaned[:-1].rstrip())
            else:
                pending_parts.append(cleaned)
                _flush_pending()
            continue

        # Outside fenced code blocks: inspect inline backtick spans first.
        for code_match in _INLINE_CODE_RE.finditer(raw_line):
            span = code_match.group(1).strip()
            if not span:
                continue
            for segment in _COMMAND_SPLIT_RE.split(span):
                seg = segment.strip()
                if seg:
                    commands.append((line_no, seg))

        # Also inspect non-backtick text for unquoted install commands.
        stripped_prose = _INLINE_CODE_RE.sub(" ", raw_line)
        for bare_match in _BARE_INSTALL_RE.finditer(stripped_prose):
            seg = bare_match.group(1).strip()
            if seg:
                commands.append((line_no, seg))

    _flush_pending()
    return commands


def validate_markdown_text(
    text: str,
    path: Path,
    metadata: ProjectMetadata,
    *,
    is_release_note: bool = False,
) -> list[ValidationError]:
    """Validate installation commands in a single markdown document."""
    errors: list[ValidationError] = []
    expected_pkg = normalize_package_name(metadata.name)

    for line_no, command in _iter_commands_in_markdown(text):
        tokens = _tokenize_command(command)
        classified = _classify_install_command(tokens)
        if classified is None:
            continue
        kind, args = classified
        requirements, extra_index_urls = _extract_command_targets(kind, args)

        for req_name, req_extras in requirements:
            if (
                req_name == FORBIDDEN_PACKAGE_NAME
                and expected_pkg != FORBIDDEN_PACKAGE_NAME
            ):
                errors.append(
                    ValidationError(
                        path=path,
                        line=line_no,
                        message=(
                            f"Install command {command!r} targets unrelated PyPI package "
                            f"{FORBIDDEN_PACKAGE_NAME!r}; use [project].name "
                            f"{metadata.name!r} from pyproject.toml instead."
                        ),
                    )
                )

            if (
                is_release_note
                and kind == "pip"
                and req_name == expected_pkg
                and "ml" in req_extras
            ):
                normalized_urls = {url.rstrip("/") for url in extra_index_urls}
                if PYTORCH_CPU_INDEX_URL.rstrip("/") not in normalized_urls:
                    errors.append(
                        ValidationError(
                            path=path,
                            line=line_no,
                            message=(
                                f"pip install command {command!r} installs "
                                f"{metadata.name}[ml] without "
                                f"--extra-index-url {PYTORCH_CPU_INDEX_URL} "
                                f"(pip ignores [tool.uv.sources] in pyproject.toml)."
                            ),
                        )
                    )

    return errors


def validate_file(
    path: Path,
    metadata: ProjectMetadata,
    *,
    is_release_note: bool | None = None,
) -> list[ValidationError]:
    """Read and validate a markdown file on disk."""
    if is_release_note is None:
        is_release_note = (
            path.parent.name == "releases" and path.parent.parent.name == "docs"
        )
    text = path.read_text(encoding="utf-8")
    return validate_markdown_text(text, path, metadata, is_release_note=is_release_note)


def discover_default_files(repo_root: Path) -> list[tuple[Path, bool]]:
    """Discover ``README.md``, ``docs/*.md``, and ``docs/releases/*.md``."""
    targets: list[tuple[Path, bool]] = []
    readme = repo_root / "README.md"
    if readme.is_file():
        targets.append((readme, False))
    docs_dir = repo_root / "docs"
    if docs_dir.is_dir():
        for doc_file in sorted(docs_dir.glob("*.md")):
            if doc_file.is_file():
                targets.append((doc_file, False))
        releases_dir = docs_dir / "releases"
        if releases_dir.is_dir():
            for release_file in sorted(releases_dir.glob("*.md")):
                if release_file.is_file():
                    targets.append((release_file, True))
    return targets


def validate_repository(
    repo_root: Path = REPO_ROOT,
    pyproject_path: Path | None = None,
) -> list[ValidationError]:
    """Validate all default documentation and release note files in *repo_root*."""
    resolved_pyproject = pyproject_path or (repo_root / "pyproject.toml")
    metadata = load_project_metadata(resolved_pyproject)
    errors: list[ValidationError] = []
    for file_path, is_release_note in discover_default_files(repo_root):
        errors.extend(
            validate_file(file_path, metadata, is_release_note=is_release_note)
        )
    return errors


def validate_release_tag(
    tag: str,
    repo_root: Path = REPO_ROOT,
    pyproject_path: Path | None = None,
) -> list[ValidationError]:
    """Validate ``docs/releases/<tag>.md`` exists, is non-empty, and passes checks."""
    cleaned_tag = tag.strip()
    if not cleaned_tag or not SAFE_TAG_RE.fullmatch(cleaned_tag):
        return [
            ValidationError(
                path=repo_root / "docs" / "releases",
                line=1,
                message=f"Invalid release tag {tag!r}.",
            )
        ]
    note_path = repo_root / "docs" / "releases" / f"{cleaned_tag}.md"
    if not note_path.is_file():
        return [
            ValidationError(
                path=note_path,
                line=1,
                message=f"Release notes file not found for tag {cleaned_tag!r}: {note_path.as_posix()}",
            )
        ]
    content = note_path.read_text(encoding="utf-8")
    if not content.strip():
        return [
            ValidationError(
                path=note_path,
                line=1,
                message=f"Release notes file for tag {cleaned_tag!r} is empty.",
            )
        ]
    resolved_pyproject = pyproject_path or (repo_root / "pyproject.toml")
    metadata = load_project_metadata(resolved_pyproject)
    return validate_markdown_text(content, note_path, metadata, is_release_note=True)


def build_parser() -> argparse.ArgumentParser:
    """Build the CLI argument parser."""
    parser = argparse.ArgumentParser(
        description=(
            "Validate release notes and documentation install commands against "
            "pyproject.toml [project].name and CPU PyTorch index requirements."
        )
    )
    parser.add_argument(
        "files",
        nargs="*",
        type=Path,
        help="Optional markdown file(s) to validate instead of default repo docs.",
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
        "--tag",
        type=str,
        default=None,
        help="Validate a specific release note at docs/releases/<tag>.md.",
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

    try:
        metadata = load_project_metadata(pyproject_path)
    except (OSError, ValueError, tomllib.TOMLDecodeError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    errors: list[ValidationError] = []
    if args.tag is not None:
        errors.extend(
            validate_release_tag(
                args.tag, repo_root=repo_root, pyproject_path=pyproject_path
            )
        )
    elif args.files:
        for file_arg in args.files:
            file_path = file_arg if file_arg.is_absolute() else (Path.cwd() / file_arg)
            if not file_path.is_file():
                errors.append(
                    ValidationError(
                        path=file_path,
                        line=1,
                        message=f"File not found: {file_path}",
                    )
                )
                continue
            errors.extend(validate_file(file_path, metadata))
    else:
        errors.extend(
            validate_repository(repo_root=repo_root, pyproject_path=pyproject_path)
        )

    if errors:
        for err in errors:
            print(f"ERROR: {err.format(repo_root)}", file=sys.stderr)
        return 1

    print(
        f"Release notes validation passed "
        f"([project].name={metadata.name!r}, [project].version={metadata.version!r})."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
