"""Hatchling metadata hook for rewriting README.md URLs for PyPI distributions.

Keeps ``README.md`` branch-relative in the repository for GitHub previews and
offline link checks while emitting absolute GitHub raw/blob URLs and plain
Markdown callouts in built wheel ``METADATA`` and sdist ``PKG-INFO`` files.
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any

try:
    from hatchling.metadata.plugin.interface import MetadataHookInterface
except ImportError:  # pragma: no cover - fallback for unit tests outside build venv

    class MetadataHookInterface:  # type: ignore[no-redef]
        """Minimal stand-in when importing outside a PEP 517 build environment."""

        def __init__(self, root: str, config: dict[str, Any]) -> None:
            """Store repository root and plugin configuration."""
            self.root = root
            self.config = config


DEFAULT_REPO = "fderuiter/sortify"
DEFAULT_REF = "main"

_SCHEME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:")
_FENCE_OPEN_RE = re.compile(r"^\s{0,3}(?P<fence>`{3,}|~{3,})(?P<info>.*)$")
_GITHUB_ALERT_RE = re.compile(
    r"^(?P<prefix>\s*>\s*)\[!(?P<kind>NOTE|TIP|IMPORTANT|WARNING|CAUTION)\]\s*$",
    re.IGNORECASE,
)
_ALERT_LABELS: dict[str, str] = {
    "NOTE": "Note",
    "TIP": "Tip",
    "IMPORTANT": "Important",
    "WARNING": "Warning",
    "CAUTION": "Caution",
}
_INLINE_CODE_SPLIT_RE = re.compile(r"(`+[^`\n]*?`+)")
_HTML_ATTR_RE = re.compile(
    r"""(?P<prefix>\b(?P<attr>src|srcset|href)\s*=\s*)(?P<quote>["'])(?P<value>[^"']+)(?P=quote)""",
    re.IGNORECASE,
)
_MARKDOWN_LINK_RE = re.compile(
    r"(?P<bang>!?)\[(?P<label>(?:[^\[\]\n]|\[[^\]\n]*\])*)\]\((?P<dest>[^)\n]+)\)"
)
_DEST_SPLIT_RE = re.compile(r"""^(?P<lead>\s*)(?P<url><[^>\s]+>|[^\s]+)(?P<tail>.*)$""")


def resolve_readme_ref(
    version: str,
    environ: Mapping[str, str] | None = None,
) -> str:
    """Resolve the git ref used for rewritten PyPI README URLs.

    Parameters
    ----------
    version : str
        Package version from ``[project].version``.
    environ : Mapping[str, str] | None, optional
        Environment mapping to inspect (defaults to ``os.environ``).

    Returns
    -------
    str
        Explicit ``SORTIFY_PYPI_README_REF`` if set, ``v<version>`` when
        ``GITHUB_REF_TYPE == "tag"``, or ``"main"`` otherwise.
    """
    env = os.environ if environ is None else environ
    explicit_ref = env.get("SORTIFY_PYPI_README_REF", "").strip()
    if explicit_ref:
        return explicit_ref

    if env.get("GITHUB_REF_TYPE", "").strip().lower() == "tag":
        clean_version = version.strip()
        if clean_version:
            return (
                clean_version if clean_version.startswith("v") else f"v{clean_version}"
            )

    return DEFAULT_REF


def _is_relative_url(target: str) -> bool:
    """Return True when ``target`` is a repository-relative path."""
    stripped = target.strip()
    if not stripped:
        return False
    if stripped.startswith(("#", "//")):
        return False
    if _SCHEME_RE.match(stripped):
        return False
    return True


def _normalize_relative_path(target: str) -> str:
    """Normalize a relative repository path while preserving query/fragment."""
    stripped = target.strip()
    while stripped.startswith("./"):
        stripped = stripped[2:]
    return stripped.lstrip("/")


def _to_absolute_url(target: str, *, ref: str, repo: str, raw: bool) -> str:
    """Convert a relative repository path to an absolute GitHub raw or blob URL."""
    if not _is_relative_url(target):
        return target
    normalized = _normalize_relative_path(target)
    if raw:
        return f"https://raw.githubusercontent.com/{repo}/{ref}/{normalized}"
    return f"https://github.com/{repo}/blob/{ref}/{normalized}"


def _rewrite_srcset(value: str, *, ref: str, repo: str) -> str:
    """Rewrite each relative candidate URL inside an HTML ``srcset`` attribute."""
    rewritten_parts: list[str] = []
    for candidate in value.split(","):
        stripped = candidate.strip()
        if not stripped:
            continue
        tokens = stripped.split(None, 1)
        url = _to_absolute_url(tokens[0], ref=ref, repo=repo, raw=True)
        if len(tokens) == 2:
            rewritten_parts.append(f"{url} {tokens[1]}")
        else:
            rewritten_parts.append(url)
    return ", ".join(rewritten_parts) if rewritten_parts else value


def _rewrite_markdown_links(segment: str, *, ref: str, repo: str) -> str:
    """Rewrite relative Markdown links and images in a non-code text segment."""

    def _replace(match: re.Match[str]) -> str:
        bang = match.group("bang")
        label = match.group("label")
        dest = match.group("dest")

        if not bang and "![" in label:
            label = _rewrite_markdown_links(label, ref=ref, repo=repo)

        dest_match = _DEST_SPLIT_RE.match(dest)
        if not dest_match:
            return match.group(0)

        lead = dest_match.group("lead")
        raw_url = dest_match.group("url")
        tail = dest_match.group("tail")
        wrapped = raw_url.startswith("<") and raw_url.endswith(">")
        url_inner = raw_url[1:-1] if wrapped else raw_url

        rewritten_url = _to_absolute_url(
            url_inner,
            ref=ref,
            repo=repo,
            raw=bool(bang),
        )
        formatted_url = f"<{rewritten_url}>" if wrapped else rewritten_url
        return f"{bang}[{label}]({lead}{formatted_url}{tail})"

    return _MARKDOWN_LINK_RE.sub(_replace, segment)


def _rewrite_html_attributes(segment: str, *, ref: str, repo: str) -> str:
    """Rewrite relative HTML ``src``, ``srcset``, and ``href`` attributes."""

    def _replace(match: re.Match[str]) -> str:
        prefix = match.group("prefix")
        attr = match.group("attr").lower()
        quote = match.group("quote")
        value = match.group("value")

        if attr == "srcset":
            rewritten = _rewrite_srcset(value, ref=ref, repo=repo)
        elif attr == "src":
            rewritten = _to_absolute_url(value, ref=ref, repo=repo, raw=True)
        else:
            rewritten = _to_absolute_url(value, ref=ref, repo=repo, raw=False)
        return f"{prefix}{quote}{rewritten}{quote}"

    return _HTML_ATTR_RE.sub(_replace, segment)


def _rewrite_non_code_line(line: str, *, ref: str, repo: str) -> str:
    """Rewrite alerts, HTML attributes, and Markdown links on one non-fenced line."""
    alert_match = _GITHUB_ALERT_RE.match(line)
    if alert_match:
        label = _ALERT_LABELS[alert_match.group("kind").upper()]
        return f"{alert_match.group('prefix')}**{label}:**"

    parts = _INLINE_CODE_SPLIT_RE.split(line)
    for idx in range(0, len(parts), 2):
        segment = parts[idx]
        if not segment:
            continue
        segment = _rewrite_html_attributes(segment, ref=ref, repo=repo)
        segment = _rewrite_markdown_links(segment, ref=ref, repo=repo)
        parts[idx] = segment
    return "".join(parts)


def rewrite_readme_for_pypi(
    content: str,
    *,
    ref: str,
    repo: str = DEFAULT_REPO,
) -> str:
    """Rewrite relative links, assets, and GitHub alerts in README Markdown.

    Parameters
    ----------
    content : str
        Raw ``README.md`` Markdown text.
    ref : str
        Git branch, tag, or commit ref to embed in rewritten GitHub URLs.
    repo : str, optional
        GitHub ``owner/name`` repository slug.

    Returns
    -------
    str
        PyPI-safe Markdown with absolute GitHub URLs and plain callout markers.
    """
    output_lines: list[str] = []
    fence_char: str | None = None
    fence_len = 0

    for line in content.splitlines(keepends=True):
        body = line.rstrip("\r\n")
        ending = line[len(body) :]

        if fence_char is not None:
            close_pattern = rf"^\s{{0,3}}{re.escape(fence_char)}{{{fence_len},}}\s*$"
            if re.match(close_pattern, body):
                fence_char = None
                fence_len = 0
            output_lines.append(line)
            continue

        open_match = _FENCE_OPEN_RE.match(body)
        if open_match:
            fence = open_match.group("fence")
            info = open_match.group("info")
            if not (fence[0] == "`" and "`" in info):
                fence_char = fence[0]
                fence_len = len(fence)
                output_lines.append(line)
                continue

        rewritten = _rewrite_non_code_line(body, ref=ref, repo=repo)
        output_lines.append(f"{rewritten}{ending}")

    return "".join(output_lines)


class CustomMetadataHook(MetadataHookInterface):
    """Hatchling metadata hook that populates PyPI-safe README metadata."""

    def update(self, metadata: dict[str, Any]) -> None:
        """Populate dynamic ``readme`` metadata from ``README.md``."""
        readme_path = Path(self.root) / "README.md"
        raw_readme = readme_path.read_text(encoding="utf-8")
        version = str(metadata.get("version", "")).strip()
        ref = resolve_readme_ref(version)
        rewritten = rewrite_readme_for_pypi(raw_readme, ref=ref)
        metadata["readme"] = {
            "content-type": "text/markdown",
            "text": rewritten,
        }
