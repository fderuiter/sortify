"""Unit tests for scripts/validate_release_notes.py."""

from __future__ import annotations

from pathlib import Path

import pytest

from scripts.validate_release_notes import (
    PYTORCH_CPU_INDEX_URL,
    ProjectMetadata,
    load_project_metadata,
    main,
    validate_markdown_text,
    validate_release_tag,
    validate_repository,
)


def _metadata() -> ProjectMetadata:
    return ProjectMetadata(name="smart-autosorter", version="0.1.0")


def test_repository_passes_release_notes_validation():
    """The checked-in repository README, docs, and release notes must pass validation."""
    errors = validate_repository()
    assert errors == [], [e.format() for e in errors]
    assert main([]) == 0


def test_load_project_metadata_reads_pyproject_toml():
    """load_project_metadata must read [project].name and [project].version."""
    meta = load_project_metadata(Path("pyproject.toml"))
    assert meta.name == "smart-autosorter"
    assert meta.version


@pytest.mark.parametrize(
    "snippet",
    [
        "```bash\npip install sortify\n```",
        '```bash\npip install "sortify[ml]"\n```',
        "```bash\npip install sortify==0.1.0\n```",
        "```bash\npip3 install --upgrade sortify\n```",
        "```bash\npython -m pip install sortify\n```",
        "```bash\nuv pip install sortify\n```",
        "```bash\nuv tool install sortify\n```",
        "```bash\nuv tool install --from sortify sortify\n```",
        "```bash\nuvx sortify\n```",
        "```bash\nuvx sortify --help\n```",
        "```bash\nuvx --from sortify sortify --help\n```",
        "```bash\npipx install sortify\n```",
        "Run `pip install sortify` to get started.",
        "Run `uv tool install sortify` or `uvx sortify`.",
        "Install with pip install sortify on Linux.",
    ],
)
def test_rejects_install_commands_targeting_sortify(snippet: str):
    """Install commands targeting the unrelated sortify package must be rejected."""
    errors = validate_markdown_text(
        snippet,
        Path("docs/releases/v0.1.0.md"),
        _metadata(),
        is_release_note=True,
    )
    assert errors, f"Expected validation error for: {snippet!r}"
    assert any("smart-autosorter" in err.message for err in errors)
    assert any("[project].name" in err.message for err in errors)


@pytest.mark.parametrize(
    "snippet",
    [
        "The PyPI distribution is `smart-autosorter`. The installed command is `sortify`. "
        "The package named `sortify` on PyPI is a different project.",
        "Do not install the unrelated `sortify` package on PyPI. "
        "Prefer isolated tool installs (`uv tool install`, `pipx`, or `uvx`).",
        "```bash\nsortify scan /path/to/folder\nuv run sortify --help\n```",
        "```bash\npip install smart-autosorter==0.1.0\n"
        f'pip install --extra-index-url {PYTORCH_CPU_INDEX_URL} "smart-autosorter[ml]==0.1.0"\n'
        "uv tool install smart-autosorter==0.1.0\n"
        "uvx smart-autosorter --help\n"
        "pipx install smart-autosorter\n```",
        "```bash\npip install \\\n"
        f"  --extra-index-url {PYTORCH_CPU_INDEX_URL} \\\n"
        '  "smart-autosorter[ml]==0.1.0"\n```',
        "```bash\npip install "
        f"--extra-index-url={PYTORCH_CPU_INDEX_URL} 'smart-autosorter[ml]'\n```",
    ],
)
def test_allows_explanatory_prose_and_valid_install_commands(snippet: str):
    """Explanatory prose warning about sortify and valid smart-autosorter commands must pass."""
    errors = validate_markdown_text(
        snippet,
        Path("docs/releases/v0.1.0.md"),
        _metadata(),
        is_release_note=True,
    )
    assert errors == [], [e.format() for e in errors]


@pytest.mark.parametrize(
    "snippet",
    [
        '```bash\npip install "smart-autosorter[ml]==0.1.0"\n```',
        "```bash\npip install 'smart-autosorter[ml]'\n```",
        "```bash\npython3 -m pip install smart-autosorter[ml]==0.1.0\n```",
        '```bash\npip install --extra-index-url https://example.com/simple "smart-autosorter[ml]==0.1.0"\n```',
    ],
)
def test_rejects_pip_ml_install_without_cpu_extra_index_url_in_release_notes(
    snippet: str,
):
    """pip install of smart-autosorter[ml] in release notes must include the CPU PyTorch index URL."""
    errors = validate_markdown_text(
        snippet,
        Path("docs/releases/v0.1.0.md"),
        _metadata(),
        is_release_note=True,
    )
    assert errors, f"Expected validation error for: {snippet!r}"
    assert any(PYTORCH_CPU_INDEX_URL in err.message for err in errors)


def test_cli_validates_fixture_repo_and_tag(tmp_path: Path, capsys):
    """CLI exits 0 on valid repo/tag fixtures and exits 1 with diagnostics on invalid fixtures."""
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "smart-autosorter"\nversion = "0.2.0"\n',
        encoding="utf-8",
    )
    releases_dir = tmp_path / "docs" / "releases"
    releases_dir.mkdir(parents=True)
    (tmp_path / "README.md").write_text(
        "# Sortify\n\n```bash\nuv tool install smart-autosorter\n```\n",
        encoding="utf-8",
    )
    note_file = releases_dir / "v0.2.0.md"
    note_file.write_text(
        "# Sortify v0.2.0\n\n```bash\n"
        f'pip install --extra-index-url {PYTORCH_CPU_INDEX_URL} "smart-autosorter[ml]==0.2.0"\n'
        "```\n",
        encoding="utf-8",
    )

    assert main(["--repo-root", str(tmp_path)]) == 0
    assert main(["--repo-root", str(tmp_path), "--tag", "v0.2.0"]) == 0
    assert validate_release_tag("v0.2.0", repo_root=tmp_path) == []

    # Missing tag fails
    assert main(["--repo-root", str(tmp_path), "--tag", "v9.9.9"]) == 1
    assert "not found" in capsys.readouterr().err

    # Unsafe tag fails
    assert main(["--repo-root", str(tmp_path), "--tag", "../v0.2.0"]) == 1
    assert "Invalid release tag" in capsys.readouterr().err

    # Bad package name in release note fails
    note_file.write_text(
        "# Sortify v0.2.0\n\n```bash\nuv tool install sortify\n```\n",
        encoding="utf-8",
    )
    assert main(["--repo-root", str(tmp_path), "--tag", "v0.2.0"]) == 1
    stderr = capsys.readouterr().err
    assert "smart-autosorter" in stderr


def test_v0_1_0_release_notes_include_standalone_binary_instructions():
    """v0.1.0 release notes must document standalone binary download, extraction, and SHA-256 verification."""
    errors = validate_release_tag("v0.1.0")
    assert errors == [], [e.format() for e in errors]

    content = Path("docs/releases/v0.1.0.md").read_text(encoding="utf-8")
    for expected_token in (
        "smart-autosorter-Windows.zip",
        "smart-autosorter-Windows.zip.sha256",
        "Get-FileHash",
        "Expand-Archive",
        "smart-autosorter-macOS.tar.gz",
        "smart-autosorter-macOS.tar.gz.sha256",
        "shasum -a 256 -c",
        "smart-autosorter-Linux.tar.gz",
        "smart-autosorter-Linux.tar.gz.sha256",
        "sha256sum -c",
        "tar -xzf",
    ):
        assert expected_token in content, (
            f"Missing expected standalone binary instruction token {expected_token!r} in docs/releases/v0.1.0.md"
        )
