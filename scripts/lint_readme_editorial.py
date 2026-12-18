"""Editorial anti-slop, typography, and structural linter for README and assets.

Enforces zero em/en dashes, zero banned AI buzzwords or structural cliches,
valid local asset paths and internal Markdown heading anchors, and bounded
GitHub Alert counts across repository entry-point docs and top-level SVGs.
"""

from __future__ import annotations

import argparse
import html
import re
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent

DEFAULT_MARKDOWN_TARGETS = [
    "README.md",
    "CONTRIBUTING.md",
    "SECURITY.md",
    "ACCESSIBILITY.md",
    "CODE_OF_CONDUCT.md",
    "docs/index.md",
]

# Retired product brand names that must not reappear in user-facing docs or SVGs.
# Ordered longest-first so longer names match once rather than triggering duplicates.
RETIRED_BRAND_NAMES: tuple[str, ...] = (
    "Smart AutoSorter AI Pro API",
    "Smart AutoSorter AI Pro",
    "Sortify AI Pro",
)

RETIRED_BRAND_RE = re.compile(
    "|".join(re.escape(name) for name in RETIRED_BRAND_NAMES),
    re.IGNORECASE,
)

# Banned AI buzzwords (whole-word, case-insensitive).
BANNED_WORDS = (
    "delve",
    "delves",
    "delving",
    "tapestry",
    "seamless",
    "seamlessly",
    "leverage",
    "leveraging",
    "utilize",
    "utilizes",
    "utilizing",
    "robust",
    "empower",
    "empowers",
    "empowering",
    "game-changer",
    "elevate",
    "elevating",
    "revolutionize",
    "revolutionizing",
    "supercharge",
    "supercharging",
    "streamline",
    "streamlining",
    "effortless",
    "effortlessly",
    "cutting-edge",
    "next-gen",
    "holistic",
    "synergy",
    "unlock",
    "unleash",
    "foster",
    "paramount",
    "pivotal",
    "realm",
    "landscape",
    "vibrant",
    "meticulous",
    "meticulously",
    "comprehensive",
)

BANNED_PHRASES = (
    r"\bnot\s+just\b[^.\n]{1,60}\bit'?s\b",
    r"\bmore\s+than\s+just\b",
    r"\bin\s+today'?s\s+(?:fast-paced|modern|digital)\b",
    r"\bwhether\s+you'?re\s+a\b",
)

DASH_PATTERNS: tuple[tuple[str, str], ...] = (
    ("\u2014", "U+2014 em dash"),
    ("\u2013", "U+2013 en dash"),
    ("&mdash;", "HTML &mdash; entity"),
    ("&#8212;", "HTML &#8212; entity"),
    ("&#x2014;", "HTML &#x2014; entity"),
)

GITHUB_ALERT_RE = re.compile(
    r"^\s*>\s*\[!(?:NOTE|TIP|IMPORTANT|WARNING|CAUTION)\]\s*$",
    re.MULTILINE,
)


def strip_fenced_code(text: str) -> str:
    """Replace fenced code blocks with blank lines to avoid false positives on code."""
    lines: list[str] = []
    in_fence = False
    for line in text.splitlines():
        if re.match(r"^\s*```", line):
            in_fence = not in_fence
            lines.append("")
            continue
        lines.append("" if in_fence else line)
    return "\n".join(lines)


def github_heading_slug(heading: str) -> str:
    """Compute a GitHub-flavored Markdown heading anchor slug."""
    cleaned = re.sub(r"`([^`]*)`", r"\1", heading)
    cleaned = re.sub(r"<[^>]+>", "", cleaned)
    cleaned = cleaned.strip().lower()
    cleaned = re.sub(r"[^\w\s-]", "", cleaned)
    cleaned = re.sub(r"\s+", "-", cleaned)
    return cleaned


def collect_heading_slugs(markdown: str) -> set[str]:
    """Collect all valid GitHub heading anchor slugs in a Markdown document."""
    slugs: set[str] = set()
    counts: dict[str, int] = {}
    for line in strip_fenced_code(markdown).splitlines():
        m = re.match(r"^#{1,6}\s+(.+?)\s*$", line)
        if not m:
            continue
        base = github_heading_slug(m.group(1))
        if not base:
            continue
        seen = counts.get(base, 0)
        counts[base] = seen + 1
        slugs.add(base if seen == 0 else f"{base}-{seen}")
    return slugs


def lint_retired_brands(path: Path) -> list[str]:
    """Check a Markdown or SVG file for retired product brand names."""
    errors: list[str] = []
    try:
        rel = path.relative_to(REPO_ROOT).as_posix()
    except ValueError:
        rel = path.as_posix()
    text = path.read_text(encoding="utf-8")
    is_svg = path.suffix.lower() == ".svg"

    for line_no, line in enumerate(text.splitlines(), start=1):
        brand_line = html.unescape(line).replace("\u00a0", " ") if is_svg else line
        for match in RETIRED_BRAND_RE.finditer(brand_line):
            errors.append(
                f"{rel}:{line_no}: retired product name '{match.group(0)}' (use 'Sortify')"
            )

    return errors


def lint_text_file(path: Path, is_readme: bool = False) -> list[str]:
    """Check a Markdown or SVG file for typography, buzzword, brand drift, and structure issues."""
    errors: list[str] = []
    try:
        rel = path.relative_to(REPO_ROOT).as_posix()
    except ValueError:
        rel = path.as_posix()
    text = path.read_text(encoding="utf-8")

    for line_no, line in enumerate(text.splitlines(), start=1):
        for token, label in DASH_PATTERNS:
            if token in line:
                errors.append(f"{rel}:{line_no}: forbidden {label}")
    errors.extend(lint_retired_brands(path))

    prose = strip_fenced_code(text) if path.suffix == ".md" else text
    word_re = re.compile(
        r"\b(" + "|".join(re.escape(w) for w in BANNED_WORDS) + r")\b",
        re.IGNORECASE,
    )
    for line_no, line in enumerate(prose.splitlines(), start=1):
        for match in word_re.finditer(line):
            errors.append(f"{rel}:{line_no}: banned AI vocabulary '{match.group(1)}'")
        for phrase in BANNED_PHRASES:
            if re.search(phrase, line, re.IGNORECASE):
                errors.append(
                    f"{rel}:{line_no}: banned structural cliche matching /{phrase}/"
                )

    if is_readme:
        alerts = GITHUB_ALERT_RE.findall(prose)
        if len(alerts) > 2:
            errors.append(
                f"{rel}: found {len(alerts)} GitHub Alerts (maximum allowed is 2)"
            )

        slugs = collect_heading_slugs(text)
        # Validate internal anchor links and local file/asset references.
        for match in re.finditer(r"\]\(([^)\s]+)\)", prose):
            target = match.group(1)
            if target.startswith("#"):
                anchor = target[1:]
                if anchor not in slugs:
                    errors.append(f"{rel}: broken internal anchor '#{anchor}'")
            elif not re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*:", target):
                file_part = target.split("#", 1)[0]
                if file_part and not (REPO_ROOT / file_part).exists():
                    errors.append(f"{rel}: missing local link target '{file_part}'")

        for match in re.finditer(r'(?:src|srcset)="([^"]+)"', text):
            raw_ref = match.group(1).strip().split()[0]
            if re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*:", raw_ref):
                continue
            if not (REPO_ROOT / raw_ref).exists():
                errors.append(f"{rel}: missing local asset '{raw_ref}'")

    return errors


def _collect_brand_only_targets(strict_targets: list[Path]) -> list[Path]:
    """Collect remaining docs/**/*.md and docs/assets/**/*.svg files for brand-drift scanning."""
    seen = {p.resolve() for p in strict_targets}
    extra: list[Path] = []
    docs_dir = REPO_ROOT / "docs"
    if docs_dir.is_dir():
        for candidate in sorted(docs_dir.rglob("*.md")):
            resolved = candidate.resolve()
            if resolved not in seen:
                seen.add(resolved)
                extra.append(resolved)
    assets_dir = docs_dir / "assets"
    if assets_dir.is_dir():
        for candidate in sorted(assets_dir.rglob("*.svg")):
            resolved = candidate.resolve()
            if resolved not in seen:
                seen.add(resolved)
                extra.append(resolved)
    return extra


def main() -> int:
    """Run editorial checks on entry-point docs/SVGs and brand checks across all docs/ and assets/."""
    parser = argparse.ArgumentParser(
        description=(
            "Lint entry-point docs and top-level SVGs for anti-slop rules, and scan "
            "all docs/**/*.md and docs/assets/**/*.svg for retired brand names."
        )
    )
    parser.add_argument(
        "paths",
        nargs="*",
        help=(
            "Optional explicit files to lint (defaults to strict checks on "
            "README/CONTRIBUTING/SECURITY/ACCESSIBILITY/CODE_OF_CONDUCT/docs/index.md "
            "+ docs/assets/*.svg, plus retired-brand checks on all docs/**/*.md and "
            "docs/assets/**/*.svg)."
        ),
    )
    args = parser.parse_args()

    strict_targets: list[Path] = []
    brand_only_targets: list[Path] = []
    if args.paths:
        strict_targets = [(REPO_ROOT / p).resolve() for p in args.paths]
    else:
        for rel in DEFAULT_MARKDOWN_TARGETS:
            candidate = REPO_ROOT / rel
            if candidate.is_file():
                strict_targets.append(candidate.resolve())
        assets_dir = REPO_ROOT / "docs" / "assets"
        if assets_dir.is_dir():
            strict_targets.extend(p.resolve() for p in sorted(assets_dir.glob("*.svg")))
        brand_only_targets = _collect_brand_only_targets(strict_targets)

    all_errors: list[str] = []
    for target in strict_targets:
        all_errors.extend(
            lint_text_file(target, is_readme=(target.name == "README.md"))
        )
    for target in brand_only_targets:
        all_errors.extend(lint_retired_brands(target))

    total_checked = len(strict_targets) + len(brand_only_targets)
    if all_errors:
        for err in all_errors:
            print(err, file=sys.stderr)
        print(
            f"Editorial lint failed with {len(all_errors)} issue(s).", file=sys.stderr
        )
        return 1

    print(f"Editorial lint passed ({total_checked} file(s) checked, 0 issues).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
