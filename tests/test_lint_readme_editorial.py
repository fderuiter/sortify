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


def test_lint_cli_count_claims_accepts_matching_and_rejects_stale_counts(
    tmp_path: Path,
) -> None:
    """CLI count linter accepts matching counts and flags stale counts in Markdown and SVG."""
    from scripts.lint_readme_editorial import lint_cli_count_claims

    good_md = tmp_path / "README.md"
    good_md.write_text(
        "<h3>TUI, 12-Command CLI, and Daemon</h3>\n"
        "<p>Script across 12 CLI subcommands.</p>\n"
        "<summary>All 12 CLI subcommands</summary>\n",
        encoding="utf-8",
    )
    assert lint_cli_count_claims(good_md, expected_count=12) == []

    stale_md = tmp_path / "STALE_README.md"
    stale_md.write_text(
        "<h3>TUI, 10-Command CLI, and Daemon</h3>\n"
        "<p>Script across 10 CLI subcommands.</p>\n",
        encoding="utf-8",
    )
    md_errors = lint_cli_count_claims(stale_md, expected_count=12)
    assert len(md_errors) == 2
    assert all("stale CLI subcommand count" in err for err in md_errors)

    good_svg = tmp_path / "hero-banner.svg"
    good_svg.write_text(
        "<svg><text>12 CLI Commands</text><text>12 subcommands</text></svg>\n",
        encoding="utf-8",
    )
    assert lint_cli_count_claims(good_svg, expected_count=12) == []

    stale_svg = tmp_path / "stale-banner.svg"
    stale_svg.write_text(
        "<svg><text>10 CLI Commands</text><text>10 subcommands</text></svg>\n",
        encoding="utf-8",
    )
    svg_errors = lint_cli_count_claims(stale_svg, expected_count=12)
    assert len(svg_errors) == 2
    assert "10 CLI Commands" in svg_errors[0]
    assert "10 subcommands" in svg_errors[1]


def test_lint_readme_subcommand_table_detects_missing_and_extra_commands(
    tmp_path: Path,
) -> None:
    """README subcommand table check enforces exact parity with live subcommands."""
    from scripts.lint_readme_editorial import lint_readme_subcommand_table

    expected = {"sort", "scan", "diagnostics", "review"}
    good_readme = tmp_path / "README.md"
    good_readme.write_text(
        "| Subcommand | What it does |\n"
        "|---|---|\n"
        "| `sort` | Sort files |\n"
        "| `scan` | Scan files |\n"
        "| `diagnostics` | Diagnostics |\n"
        "| `review` | Review queue |\n",
        encoding="utf-8",
    )
    assert lint_readme_subcommand_table(good_readme, expected) == []

    drifted_readme = tmp_path / "DRIFT_README.md"
    drifted_readme.write_text(
        "| Subcommand | What it does |\n"
        "|---|---|\n"
        "| `sort` | Sort files |\n"
        "| `scan` | Scan files |\n"
        "| `legacy` | Removed command |\n",
        encoding="utf-8",
    )
    errors = lint_readme_subcommand_table(drifted_readme, expected)
    assert len(errors) == 2
    assert "diagnostics, review" in errors[0]
    assert "legacy" in errors[1]


def test_lint_user_guide_subcommand_list_detects_missing_and_extra_commands(
    tmp_path: Path,
) -> None:
    """User guide global-flags subcommand list check enforces exact parity."""
    from scripts.lint_readme_editorial import lint_user_guide_subcommand_list

    expected = {"sort", "scan", "diagnostics", "review"}
    good_guide = tmp_path / "user_guide.md"
    good_guide.write_text(
        "Global flags (`--json`) work identically whether placed before or after "
        "any top-level or nested subcommand (`sort`, `scan`, `diagnostics`, and `review`).\n",
        encoding="utf-8",
    )
    assert lint_user_guide_subcommand_list(good_guide, expected) == []

    drifted_guide = tmp_path / "drifted_user_guide.md"
    drifted_guide.write_text(
        "Global flags (`--json`) work identically whether placed before or after "
        "any top-level or nested subcommand (`sort`, `scan`, and `obsolete`).\n",
        encoding="utf-8",
    )
    errors = lint_user_guide_subcommand_list(drifted_guide, expected)
    assert len(errors) == 2
    assert "diagnostics, review" in errors[0]
    assert "obsolete" in errors[1]


def test_main_skips_cross_file_cli_parity_for_unrelated_explicit_path(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Passing an unrelated explicit file skips README/user_guide/banner CLI parity checks."""
    import scripts.lint_readme_editorial as linter

    # Create a broken README.md that would fail CLI parity if checked
    (tmp_path / "README.md").write_text(
        "# Sortify\n\n10 CLI subcommands\n", encoding="utf-8"
    )
    unrelated = tmp_path / "CONTRIBUTING.md"
    unrelated.write_text("# Contributing\n\nLocal workflow notes.\n", encoding="utf-8")

    monkeypatch.setattr(linter, "REPO_ROOT", tmp_path)
    monkeypatch.setattr("sys.argv", ["lint_readme_editorial.py", "CONTRIBUTING.md"])

    assert main() == 0
    captured = capsys.readouterr()
    assert "Editorial lint passed (1 file(s) checked, 0 issues)." in captured.out
