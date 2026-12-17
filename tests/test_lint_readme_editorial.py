"""Tests for scripts/lint_readme_editorial.py editorial and brand-drift checks."""

from __future__ import annotations

from pathlib import Path

import pytest

from scripts.lint_readme_editorial import (
    DEFAULT_MARKDOWN_TARGETS,
    RETIRED_BRAND_NAMES,
    lint_text_file,
    main,
)


@pytest.mark.parametrize("retired_name", RETIRED_BRAND_NAMES)
def test_lint_rejects_retired_brand_names_in_markdown(
    tmp_path: Path, retired_name: str
) -> None:
    """Markdown fixtures containing retired product names must fail."""
    doc = tmp_path / "entry.md"
    doc.write_text(f"# {retired_name}\n\nLocal file organizer.\n", encoding="utf-8")

    errors = lint_text_file(doc)

    assert len(errors) == 1
    assert "retired product name" in errors[0]
    assert retired_name in errors[0]


@pytest.mark.parametrize(
    ("svg_text", "expected_name"),
    [
        (
            "<svg><title>Smart AutoSorter AI Pro Banner</title></svg>\n",
            "Smart AutoSorter AI Pro",
        ),
        (
            "<svg><text>Sortify AI Pro</text></svg>\n",
            "Sortify AI Pro",
        ),
        (
            "<svg><title>Smart AutoSorter AI Pro API</title></svg>\n",
            "Smart AutoSorter AI Pro API",
        ),
        (
            "<svg><text>Sortify&#160;AI&#160;Pro&#160;-&#160;Terminal&#160;UI</text></svg>\n",
            "Sortify AI Pro",
        ),
    ],
)
def test_lint_rejects_retired_brand_names_in_svg(
    tmp_path: Path, svg_text: str, expected_name: str
) -> None:
    """SVG fixtures containing plain or entity-encoded retired names must fail."""
    svg = tmp_path / "banner.svg"
    svg.write_text(svg_text, encoding="utf-8")

    errors = lint_text_file(svg)

    assert len(errors) == 1
    assert "retired product name" in errors[0]
    assert expected_name in errors[0]


def test_lint_accepts_unified_sortify_branding(tmp_path: Path) -> None:
    """Clean Markdown and SVG fixtures using Sortify pass with zero errors."""
    md = tmp_path / "README.md"
    md.write_text(
        "# Sortify\n\n"
        "The Python distribution package name is `smart-autosorter`, which installs\n"
        "both `sortify` and `smart-autosorter`.\n",
        encoding="utf-8",
    )
    svg = tmp_path / "hero.svg"
    svg.write_text(
        "<svg><title>Sortify Hero Banner</title>"
        "<text>Sortify&#160;-&#160;Terminal&#160;UI</text></svg>\n",
        encoding="utf-8",
    )

    assert lint_text_file(md, is_readme=True) == []
    assert lint_text_file(svg) == []


def test_editorial_linter_cli_passes_on_repository(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Running the editorial linter CLI with default targets checks all six Markdown docs and succeeds."""
    assert DEFAULT_MARKDOWN_TARGETS == [
        "README.md",
        "CONTRIBUTING.md",
        "SECURITY.md",
        "ACCESSIBILITY.md",
        "CODE_OF_CONDUCT.md",
        "docs/index.md",
    ]
    monkeypatch.setattr("sys.argv", ["lint_readme_editorial.py"])
    assert main() == 0
    captured = capsys.readouterr()
    assert "Editorial lint passed" in captured.out
