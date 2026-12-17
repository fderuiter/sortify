"""Unit tests for scripts/validate_lockfile_contracts.py."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from scripts import validate_lockfile_contracts as vlc

VALID_PYPROJECT = """\
[project]
name = "smart-autosorter"
version = "0.1.0"

[tool.uv]
override-dependencies = ["torchvision"]
exclude-dependencies = ["triton"]

[[tool.uv.index]]
name = "pytorch-cpu"
url = "https://download.pytorch.org/whl/cpu"
explicit = true

[tool.uv.sources]
torch = [
    { index = "pytorch-cpu", marker = "sys_platform == 'linux' or sys_platform == 'win32'" },
]
torchvision = [
    { index = "pytorch-cpu", marker = "sys_platform == 'linux' or sys_platform == 'win32'" },
]
"""

VALID_UV_LOCK = """\
version = 1

[[package]]
name = "smart-autosorter"
version = "0.1.0"
source = { virtual = "." }

[[package]]
name = "alpha-pkg"
version = "0.4.2"
source = { registry = "https://pypi.org/simple" }

[[package]]
name = "zeta_pkg"
version = "0.9.1"
source = { registry = "https://pypi.org/simple" }

[[package]]
name = "torch"
version = "2.10.0+cpu"
source = { registry = "https://download.pytorch.org/whl/cpu" }

[[package]]
name = "torch"
version = "2.10.0"
source = { registry = "https://pypi.org/simple" }

[[package]]
name = "torchvision"
version = "0.25.0+cpu"
source = { registry = "https://download.pytorch.org/whl/cpu" }

[[package]]
name = "torchvision"
version = "0.25.0"
source = { registry = "https://pypi.org/simple" }
"""

VALID_DEPENDABOT = """\
# Top-level comment to preserve
version: 2
updates:
  - package-ecosystem: "uv"
    directory: "/"
    exclude-paths:
      - "offline_bundle/**"
    schedule:
      interval: "weekly"
      day: "monday"
    cooldown:
      default-days: 7
    open-pull-requests-limit: 5
    groups:
      python-minor-patch:
        patterns:
          - "*"
        exclude-patterns:
          - "alpha-pkg"
          - "torchvision"
          - "zeta-pkg"
        update-types:
          - "patch"
          - "minor"
      python-zero-major-patch:
        patterns:
          - "alpha-pkg"
          - "torchvision"
          - "zeta-pkg"
        update-types:
          - "patch"

  # Keep github-actions section intact
  - package-ecosystem: "github-actions"
    directory: "/"
    schedule:
      interval: "weekly"
      day: "monday"
    cooldown:
      default-days: 7
    open-pull-requests-limit: 2
    groups:
      actions-minor-patch:
        patterns:
          - "*"
        update-types:
          - "patch"
          - "minor"
"""


def _write_fixture(
    tmp_path: Path,
    *,
    pyproject_text: str = VALID_PYPROJECT,
    uv_lock_text: str = VALID_UV_LOCK,
    dependabot_text: str = VALID_DEPENDABOT,
) -> tuple[Path, Path, Path]:
    pyproject = tmp_path / "pyproject.toml"
    uv_lock = tmp_path / "uv.lock"
    dependabot = tmp_path / "dependabot.yml"
    pyproject.write_text(pyproject_text, encoding="utf-8")
    uv_lock.write_text(uv_lock_text, encoding="utf-8")
    dependabot.write_text(dependabot_text, encoding="utf-8")
    return pyproject, uv_lock, dependabot


def test_check_passes_on_repository_files(capsys):
    """Verify --check exits 0 against the live repository files."""
    exit_code = vlc.main(["--check"])
    captured = capsys.readouterr()
    assert exit_code == 0, captured.err
    assert "valid and up-to-date" in captured.out


def test_check_passes_on_valid_fixture_without_modifying_files(tmp_path, capsys):
    """Verify default read-only check passes and leaves fixture untouched."""
    pyproject, uv_lock, dependabot = _write_fixture(tmp_path)
    before = dependabot.read_text(encoding="utf-8")

    exit_code = vlc.main(
        [
            "--pyproject",
            str(pyproject),
            "--uv-lock",
            str(uv_lock),
            "--dependabot",
            str(dependabot),
        ]
    )
    captured = capsys.readouterr()
    assert exit_code == 0, captured.err
    assert dependabot.read_text(encoding="utf-8") == before


@pytest.mark.parametrize("gpu_pkg", ["triton", "nvidia-cublas-cu12", "cuda-python"])
def test_check_fails_when_gpu_package_in_uv_lock(tmp_path, capsys, gpu_pkg: str):
    """Verify --check exits non-zero if triton, nvidia-*, or cuda-* appears in uv.lock."""
    extra_pkg = (
        f'\n[[package]]\nname = "{gpu_pkg}"\nversion = "3.9.0"\n'
        'source = { registry = "https://pypi.org/simple" }\n'
    )
    pyproject, uv_lock, dependabot = _write_fixture(
        tmp_path, uv_lock_text=VALID_UV_LOCK + extra_pkg
    )

    exit_code = vlc.main(
        [
            "--check",
            "--pyproject",
            str(pyproject),
            "--uv-lock",
            str(uv_lock),
            "--dependabot",
            str(dependabot),
        ]
    )
    captured = capsys.readouterr()
    assert exit_code == 1
    assert gpu_pkg in captured.err


def test_check_fails_when_pyproject_omits_triton_exclusion(tmp_path, capsys):
    """Verify --check exits non-zero when pyproject.toml omits exclude-dependencies = ['triton']."""
    mutated_pyproject = VALID_PYPROJECT.replace('exclude-dependencies = ["triton"]', "")
    pyproject, uv_lock, dependabot = _write_fixture(
        tmp_path, pyproject_text=mutated_pyproject
    )

    exit_code = vlc.main(
        [
            "--check",
            "--pyproject",
            str(pyproject),
            "--uv-lock",
            str(uv_lock),
            "--dependabot",
            str(dependabot),
        ]
    )
    captured = capsys.readouterr()
    assert exit_code == 1
    assert "exclude-dependencies" in captured.err
    assert "triton" in captured.err


def test_check_fails_read_only_when_zero_major_package_missing(tmp_path, capsys):
    """Verify --check reports missing 0.x packages, prints sync command, and does not edit disk."""
    mutated_dependabot = VALID_DEPENDABOT.replace('          - "zeta-pkg"\n', "")
    pyproject, uv_lock, dependabot = _write_fixture(
        tmp_path, dependabot_text=mutated_dependabot
    )

    exit_code = vlc.main(
        [
            "--check",
            "--pyproject",
            str(pyproject),
            "--uv-lock",
            str(uv_lock),
            "--dependabot",
            str(dependabot),
        ]
    )
    captured = capsys.readouterr()
    assert exit_code == 1
    assert "zeta-pkg" in captured.err
    assert "--sync-dependabot" in captured.err
    assert dependabot.read_text(encoding="utf-8") == mutated_dependabot


def test_sync_dependabot_restores_missing_entries_and_is_idempotent(tmp_path, capsys):
    """Verify --sync-dependabot restores missing 0.x entries, preserves comments, and is idempotent."""
    mutated_dependabot = VALID_DEPENDABOT.replace('          - "zeta-pkg"\n', "")
    pyproject, uv_lock, dependabot = _write_fixture(
        tmp_path, dependabot_text=mutated_dependabot
    )

    exit_code = vlc.main(
        [
            "--sync-dependabot",
            "--pyproject",
            str(pyproject),
            "--uv-lock",
            str(uv_lock),
            "--dependabot",
            str(dependabot),
        ]
    )
    captured = capsys.readouterr()
    assert exit_code == 0, captured.err
    assert "Synchronized" in captured.out

    synced_text = dependabot.read_text(encoding="utf-8")
    assert "# Top-level comment to preserve" in synced_text
    assert "# Keep github-actions section intact" in synced_text
    assert synced_text == VALID_DEPENDABOT

    parsed = yaml.safe_load(synced_text)
    uv_groups = parsed["updates"][0]["groups"]
    assert uv_groups["python-minor-patch"]["exclude-patterns"] == [
        "alpha-pkg",
        "torchvision",
        "zeta-pkg",
    ]
    assert uv_groups["python-zero-major-patch"]["patterns"] == [
        "alpha-pkg",
        "torchvision",
        "zeta-pkg",
    ]

    # Second run produces zero diff and reports already up-to-date.
    exit_code_again = vlc.main(
        [
            "--sync-dependabot",
            "--pyproject",
            str(pyproject),
            "--uv-lock",
            str(uv_lock),
            "--dependabot",
            str(dependabot),
        ]
    )
    captured_again = capsys.readouterr()
    assert exit_code_again == 0, captured_again.err
    assert "already valid and up-to-date" in captured_again.out
    assert dependabot.read_text(encoding="utf-8") == synced_text


def test_sync_dependabot_fails_clearly_on_schema_error(tmp_path, capsys):
    """Verify --sync-dependabot fails clearly without modifying disk on schema errors."""
    invalid_dependabot = """\
version: 1
updates: []
"""
    pyproject, uv_lock, dependabot = _write_fixture(
        tmp_path, dependabot_text=invalid_dependabot
    )

    exit_code = vlc.main(
        [
            "--sync-dependabot",
            "--pyproject",
            str(pyproject),
            "--uv-lock",
            str(uv_lock),
            "--dependabot",
            str(dependabot),
        ]
    )
    captured = capsys.readouterr()
    assert exit_code == 1
    assert "expected version == 2" in captured.err
    assert dependabot.read_text(encoding="utf-8") == invalid_dependabot


def test_sync_dependabot_handles_inline_empty_lists(tmp_path, capsys):
    """Verify --sync-dependabot expands inline [] lists into sorted block lists."""
    inline_dependabot = """\
version: 2
updates:
  - package-ecosystem: "uv"
    directory: "/"
    exclude-paths:
      - "offline_bundle/**"
    schedule:
      interval: "weekly"
      day: "monday"
    cooldown:
      default-days: 7
    open-pull-requests-limit: 5
    groups:
      python-minor-patch:
        patterns:
          - "*"
        exclude-patterns: []
        update-types:
          - "patch"
          - "minor"
      python-zero-major-patch:
        patterns: []
        update-types:
          - "patch"
"""
    pyproject, uv_lock, dependabot = _write_fixture(
        tmp_path, dependabot_text=inline_dependabot
    )

    exit_code = vlc.main(
        [
            "--sync-dependabot",
            "--pyproject",
            str(pyproject),
            "--uv-lock",
            str(uv_lock),
            "--dependabot",
            str(dependabot),
        ]
    )
    captured = capsys.readouterr()
    assert exit_code == 0, captured.err

    check_code = vlc.main(
        [
            "--check",
            "--pyproject",
            str(pyproject),
            "--uv-lock",
            str(uv_lock),
            "--dependabot",
            str(dependabot),
        ]
    )
    assert check_code == 0


def test_check_fails_when_cooldown_missing(tmp_path, capsys):
    """Verify --check rejects Dependabot update entries missing a cooldown block."""
    mutated = VALID_DEPENDABOT.replace("    cooldown:\n      default-days: 7\n", "", 1)
    pyproject, uv_lock, dependabot = _write_fixture(tmp_path, dependabot_text=mutated)

    exit_code = vlc.main(
        [
            "--check",
            "--pyproject",
            str(pyproject),
            "--uv-lock",
            str(uv_lock),
            "--dependabot",
            str(dependabot),
        ]
    )
    captured = capsys.readouterr()
    assert exit_code == 1
    assert "missing required 'cooldown'" in captured.err


def test_check_fails_when_cooldown_has_unknown_key(tmp_path, capsys):
    """Verify --check rejects unknown keys inside cooldown."""
    mutated = VALID_DEPENDABOT.replace(
        "    cooldown:\n      default-days: 7\n",
        "    cooldown:\n      default-days: 7\n      unknown-days: 3\n",
        1,
    )
    pyproject, uv_lock, dependabot = _write_fixture(tmp_path, dependabot_text=mutated)

    exit_code = vlc.main(
        [
            "--check",
            "--pyproject",
            str(pyproject),
            "--uv-lock",
            str(uv_lock),
            "--dependabot",
            str(dependabot),
        ]
    )
    captured = capsys.readouterr()
    assert exit_code == 1
    assert "cooldown has unexpected keys: unknown-days" in captured.err


@pytest.mark.parametrize(
    "bad_cooldown",
    [
        "    cooldown: 7\n",
        "    cooldown:\n      default-days: 0\n",
        "    cooldown:\n      default-days: -3\n",
        '    cooldown:\n      default-days: "7"\n',
        "    cooldown:\n      default-days: true\n",
        "    cooldown:\n      semver-minor-days: 5\n",
        "    cooldown:\n      default-days: 7\n      semver-major-days: -1\n",
        "    cooldown:\n      default-days: 7\n      semver-patch-days: false\n",
        '    cooldown:\n      default-days: 7\n      include: "requests"\n',
        "    cooldown:\n      default-days: 7\n      exclude:\n        - 123\n",
    ],
)
def test_check_fails_on_invalid_cooldown_values(tmp_path, capsys, bad_cooldown: str):
    """Verify --check rejects malformed cooldown mappings and invalid field values."""
    mutated = VALID_DEPENDABOT.replace(
        "    cooldown:\n      default-days: 7\n", bad_cooldown, 1
    )
    pyproject, uv_lock, dependabot = _write_fixture(tmp_path, dependabot_text=mutated)

    exit_code = vlc.main(
        [
            "--check",
            "--pyproject",
            str(pyproject),
            "--uv-lock",
            str(uv_lock),
            "--dependabot",
            str(dependabot),
        ]
    )
    captured = capsys.readouterr()
    assert exit_code == 1
    assert "cooldown" in captured.err


def test_check_accepts_optional_cooldown_keys(tmp_path, capsys):
    """Verify --check accepts all documented Dependabot cooldown keys with valid values."""
    extended_cooldown = (
        "    cooldown:\n"
        "      default-days: 7\n"
        "      semver-major-days: 14\n"
        "      semver-minor-days: 7\n"
        "      semver-patch-days: 0\n"
        "      include:\n"
        '        - "*"\n'
        "      exclude:\n"
        '        - "certifi"\n'
    )
    mutated = VALID_DEPENDABOT.replace(
        "    cooldown:\n      default-days: 7\n", extended_cooldown, 1
    )
    pyproject, uv_lock, dependabot = _write_fixture(tmp_path, dependabot_text=mutated)

    exit_code = vlc.main(
        [
            "--check",
            "--pyproject",
            str(pyproject),
            "--uv-lock",
            str(uv_lock),
            "--dependabot",
            str(dependabot),
        ]
    )
    captured = capsys.readouterr()
    assert exit_code == 0, captured.err


@pytest.mark.parametrize("occurrence", [1, 2])
def test_check_fails_when_schedule_is_daily(tmp_path, capsys, occurrence: int):
    """Verify --check rejects daily schedules on both uv and github-actions entries."""
    parts = VALID_DEPENDABOT.split('interval: "weekly"')
    assert len(parts) == 3
    if occurrence == 1:
        mutated = (
            parts[0] + 'interval: "daily"' + parts[1] + 'interval: "weekly"' + parts[2]
        )
    else:
        mutated = (
            parts[0] + 'interval: "weekly"' + parts[1] + 'interval: "daily"' + parts[2]
        )
    pyproject, uv_lock, dependabot = _write_fixture(tmp_path, dependabot_text=mutated)

    exit_code = vlc.main(
        [
            "--check",
            "--pyproject",
            str(pyproject),
            "--uv-lock",
            str(uv_lock),
            "--dependabot",
            str(dependabot),
        ]
    )
    captured = capsys.readouterr()
    assert exit_code == 1
    assert "must not be 'daily'" in captured.err


@pytest.mark.parametrize("limit", [3, 5])
def test_check_fails_when_github_actions_pr_limit_exceeds_cap(
    tmp_path, capsys, limit: int
):
    """Verify --check rejects github-actions open-pull-requests-limit > 2."""
    mutated = VALID_DEPENDABOT.replace(
        "open-pull-requests-limit: 2", f"open-pull-requests-limit: {limit}", 1
    )
    pyproject, uv_lock, dependabot = _write_fixture(tmp_path, dependabot_text=mutated)

    exit_code = vlc.main(
        [
            "--check",
            "--pyproject",
            str(pyproject),
            "--uv-lock",
            str(uv_lock),
            "--dependabot",
            str(dependabot),
        ]
    )
    captured = capsys.readouterr()
    assert exit_code == 1
    assert "github-actions" in captured.err
    assert "open-pull-requests-limit" in captured.err
    assert "<= 2" in captured.err


def test_check_fails_when_uv_pr_limit_exceeds_cap(tmp_path, capsys):
    """Verify --check rejects uv open-pull-requests-limit > 5."""
    mutated = VALID_DEPENDABOT.replace(
        "open-pull-requests-limit: 5", "open-pull-requests-limit: 6", 1
    )
    pyproject, uv_lock, dependabot = _write_fixture(tmp_path, dependabot_text=mutated)

    exit_code = vlc.main(
        [
            "--check",
            "--pyproject",
            str(pyproject),
            "--uv-lock",
            str(uv_lock),
            "--dependabot",
            str(dependabot),
        ]
    )
    captured = capsys.readouterr()
    assert exit_code == 1
    assert "uv" in captured.err
    assert "open-pull-requests-limit" in captured.err
    assert "<= 5" in captured.err


def test_check_fails_when_open_pr_limit_missing(tmp_path, capsys):
    """Verify --check rejects Dependabot update entries missing open-pull-requests-limit."""
    mutated = VALID_DEPENDABOT.replace("    open-pull-requests-limit: 2\n", "", 1)
    pyproject, uv_lock, dependabot = _write_fixture(tmp_path, dependabot_text=mutated)

    exit_code = vlc.main(
        [
            "--check",
            "--pyproject",
            str(pyproject),
            "--uv-lock",
            str(uv_lock),
            "--dependabot",
            str(dependabot),
        ]
    )
    captured = capsys.readouterr()
    assert exit_code == 1
    assert "missing required 'open-pull-requests-limit'" in captured.err


@pytest.mark.parametrize(
    "bad_limit",
    ["0", "-1", "true", "false", '"2"', "2.5"],
)
def test_check_fails_on_invalid_open_pr_limit_values(tmp_path, capsys, bad_limit: str):
    """Verify --check rejects zero, negative, boolean, and non-integer open-pull-requests-limit values."""
    mutated = VALID_DEPENDABOT.replace(
        "open-pull-requests-limit: 2", f"open-pull-requests-limit: {bad_limit}", 1
    )
    pyproject, uv_lock, dependabot = _write_fixture(tmp_path, dependabot_text=mutated)

    exit_code = vlc.main(
        [
            "--check",
            "--pyproject",
            str(pyproject),
            "--uv-lock",
            str(uv_lock),
            "--dependabot",
            str(dependabot),
        ]
    )
    captured = capsys.readouterr()
    assert exit_code == 1
    assert "open-pull-requests-limit must be a positive integer" in captured.err
