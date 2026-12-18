"""Tests for scripts/lint_readme_editorial.py editorial and brand-drift checks."""

from __future__ import annotations

from pathlib import Path

import pytest

from scripts.lint_readme_editorial import (
    DEFAULT_MARKDOWN_TARGETS,
    RETIRED_BRAND_NAMES,
    _collect_brand_only_targets,
    lint_retired_brands,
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


def test_lint_retired_brands_ignores_typography_and_buzzwords(tmp_path: Path) -> None:
    """Brand-only linting on non-entry-point guides allows dashes/buzzwords but rejects retired brands."""
    clean_guide = tmp_path / "guide.md"
    clean_guide.write_text(
        "# Guide — Sortify\n\nThis comprehensive guide leverages Sortify.\n",
        encoding="utf-8",
    )
    assert lint_retired_brands(clean_guide) == []

    drifted_guide = tmp_path / "drifted.md"
    drifted_guide.write_text(
        "# Guide — Smart AutoSorter AI Pro\n\nLocal file organizer.\n",
        encoding="utf-8",
    )
    errors = lint_retired_brands(drifted_guide)
    assert len(errors) == 1
    assert "Smart AutoSorter AI Pro" in errors[0]


def test_default_brand_only_targets_cover_docs_markdown_and_nested_svgs() -> None:
    """Default brand-only target discovery covers docs/**/*.md and docs/assets/**/*.svg without duplicates."""
    from scripts.lint_readme_editorial import REPO_ROOT

    strict_targets = [
        (REPO_ROOT / rel).resolve()
        for rel in DEFAULT_MARKDOWN_TARGETS
        if (REPO_ROOT / rel).is_file()
    ]
    strict_targets.extend(
        p.resolve() for p in sorted((REPO_ROOT / "docs" / "assets").glob("*.svg"))
    )
    extra = _collect_brand_only_targets(strict_targets)
    extra_rel = {p.relative_to(REPO_ROOT).as_posix() for p in extra}

    assert "docs/user_guide.md" in extra_rel
    assert "docs/tutorials/01_ml_analyzer_clustering.md" in extra_rel
    assert "docs/assets/diagrams/contributor_onboarding.svg" in extra_rel
    assert "docs/index.md" not in extra_rel


def test_main_rejects_retired_brand_in_nested_doc_and_svg(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Running main() with default targets catches retired brand names in nested docs and diagram SVGs."""
    import scripts.lint_readme_editorial as linter

    (tmp_path / "README.md").write_text("# Sortify\n", encoding="utf-8")
    nested_md = tmp_path / "docs" / "tutorials" / "demo.md"
    nested_md.parent.mkdir(parents=True)
    nested_md.write_text(
        "# Tutorial — Smart AutoSorter AI Pro\n\nComprehensive example.\n",
        encoding="utf-8",
    )
    nested_svg = tmp_path / "docs" / "assets" / "diagrams" / "arch.svg"
    nested_svg.parent.mkdir(parents=True)
    nested_svg.write_text(
        "<svg><text>Sortify&#160;AI&#160;Pro</text></svg>\n",
        encoding="utf-8",
    )

    monkeypatch.setattr(linter, "REPO_ROOT", tmp_path)
    monkeypatch.setattr("sys.argv", ["lint_readme_editorial.py"])

    assert main() == 1
    captured = capsys.readouterr()
    assert (
        "docs/tutorials/demo.md:1: retired product name 'Smart AutoSorter AI Pro'"
        in captured.err
    )
    assert (
        "docs/assets/diagrams/arch.svg:1: retired product name 'Sortify AI Pro'"
        in captured.err
    )
    assert "banned AI vocabulary" not in captured.err
    assert "forbidden U+2014" not in captured.err
