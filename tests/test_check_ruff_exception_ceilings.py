"""Unit tests for scripts/check_ruff_exception_ceilings.py and CI/pre-commit wiring."""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

from scripts.check_ruff_exception_ceilings import (
    REPO_ROOT,
    SOURCE_ROOTS,
    check,
    check_per_file_ignores,
    load_ceilings,
    main,
)

CLEAN_PROTECTED_MODULES: tuple[str, ...] = (
    "smart_autosorter/cli/ledger_cli.py",
    "smart_autosorter/core/metadata.py",
    "smart_autosorter/core/session.py",
    "smart_autosorter/core/verifier.py",
    "smart_autosorter/ui/mixins/__init__.py",
    "smart_autosorter/ui/modals/__init__.py",
    "smart_autosorter/ui/modals/command_palette.py",
    "smart_autosorter/ui/modals/help.py",
    "sandbox_cli.py",
    "scripts/check_coverage_floors.py",
    "scripts/check_release_changes.py",
    "scripts/check_ruff_exception_ceilings.py",
    "scripts/check_ty_warnings.py",
    "scripts/classify_pr.py",
    "scripts/diagram_schema.py",
    "scripts/prepare_offline.py",
    "scripts/snapshot_utils.py",
)


def _diag(
    filename: str,
    *,
    code: str | None = "BLE001",
    row: int = 10,
    col: int = 5,
) -> dict[str, Any]:
    return {
        "code": code,
        "message": f"{code or 'syntax-error'}: sample diagnostic",
        "filename": filename,
        "location": {"row": row, "column": col},
        "end_location": {"row": row, "column": col + 6},
    }


def test_matching_ceilings_and_ignored_tests_pass() -> None:
    report = [
        _diag("smart_autosorter/core/mover.py", code="BLE001", row=12),
        _diag("smart_autosorter/core/mover.py", code="S110", row=13),
        _diag("scripts/build.py", code="SIM105", row=40),
        _diag("tests/test_sample.py", code="BLE001", row=8),
    ]
    ceilings = {
        "smart_autosorter/core/mover.py": {"BLE001": 1, "S110": 1},
        "scripts/build.py": {"SIM105": 1},
    }

    assert check(report, ceilings) == []


def test_empty_ceilings_and_empty_report_pass() -> None:
    assert check([], {}) == []


def test_violation_in_unlisted_clean_file_fails() -> None:
    failures = check(
        [_diag("smart_autosorter/ui/modals/help.py", code="S110", row=42)],
        {"scripts/build.py": {"BLE001": 1}},
    )

    assert any(
        "smart_autosorter/ui/modals/help.py (S110): 1 violation(s) exceeds its ceiling of 0"
        in f
        for f in failures
    )


def test_violation_in_unlisted_rule_for_baselined_file_fails() -> None:
    report = [
        _diag("smart_autosorter/ui/modals/models.py", code="BLE001", row=10),
        _diag("smart_autosorter/ui/modals/models.py", code="S110", row=11),
    ]
    failures = check(report, {"smart_autosorter/ui/modals/models.py": {"BLE001": 1}})

    assert len(failures) == 1
    assert (
        "smart_autosorter/ui/modals/models.py (S110): 1 violation(s) exceeds its ceiling of 0"
        in failures[0]
    )


def test_violation_above_ceiling_fails() -> None:
    report = [
        _diag("smart_autosorter/ui/tui.py", code="BLE001", row=10),
        _diag("smart_autosorter/ui/tui.py", code="BLE001", row=15),
        _diag("smart_autosorter/ui/tui.py", code="S110", row=11),
    ]
    failures = check(report, {"smart_autosorter/ui/tui.py": {"BLE001": 1, "S110": 1}})

    assert len(failures) == 1
    assert (
        "smart_autosorter/ui/tui.py (BLE001): 2 violation(s) exceeds its ceiling of 1"
        in failures[0]
    )


@pytest.mark.parametrize("replacement_rule", ["BLE001", "S110"])
def test_rule_swap_with_same_total_fails(replacement_rule: str) -> None:
    """Replacing a SIM105 violation with BLE001 or S110 must fail even when total is unchanged."""
    ceilings = {
        "smart_autosorter/ui/modals/rules.py": {"BLE001": 1, "S110": 1, "SIM105": 1}
    }
    report = [
        _diag("smart_autosorter/ui/modals/rules.py", code="BLE001", row=10),
        _diag("smart_autosorter/ui/modals/rules.py", code="S110", row=11),
        _diag("smart_autosorter/ui/modals/rules.py", code=replacement_rule, row=20),
    ]
    failures = check(report, ceilings)

    assert any(
        f"smart_autosorter/ui/modals/rules.py ({replacement_rule}): 2 violation(s) exceeds its ceiling of 1"
        in f
        for f in failures
    )
    assert any(
        "smart_autosorter/ui/modals/rules.py (SIM105): 0 violations is below its ceiling of 1"
        in f
        for f in failures
    )


def test_violation_below_ceiling_prompts_lowering() -> None:
    report = [_diag("smart_autosorter/ui/tui.py", code="BLE001", row=10)]
    failures = check(report, {"smart_autosorter/ui/tui.py": {"BLE001": 2}})

    assert failures == [
        "smart_autosorter/ui/tui.py (BLE001): 1 violation(s) is below its ceiling of 2; "
        "lower BLE001 to 1 in [tool.sortify.ruff-exception-ceilings]"
    ]


def test_zero_violations_prompts_removing_rule_ceiling() -> None:
    report = [_diag("smart_autosorter/ui/tui.py", code="BLE001", row=10)]
    failures = check(report, {"smart_autosorter/ui/tui.py": {"BLE001": 1, "SIM105": 2}})

    assert failures == [
        "smart_autosorter/ui/tui.py (SIM105): 0 violations is below its ceiling of 2; "
        "remove SIM105 from [tool.sortify.ruff-exception-ceilings] and "
        "[tool.ruff.lint.per-file-ignores]"
    ]


def test_missing_file_non_positive_ceiling_and_forbidden_ceilings_fail(
    tmp_path: Path,
) -> None:
    present = tmp_path / "smart_autosorter" / "present.py"
    present.parent.mkdir(parents=True)
    present.write_text("x = 1\n", encoding="utf-8")

    failures = check(
        [],
        {
            "smart_autosorter/missing.py": {"BLE001": 2},
            "smart_autosorter/present.py": {"BLE001": 0, "E501": 1},
            "tests/test_alpha.py": {"BLE001": 1},
            "scripts/*.py": {"BLE001": 1},
        },
        repo_root=tmp_path,
    )

    assert any(
        "smart_autosorter/missing.py: file does not exist" in f for f in failures
    )
    assert any(
        "smart_autosorter/present.py (BLE001): invalid ceiling 0" in f for f in failures
    )
    assert any(
        "smart_autosorter/present.py (E501): unknown exception rule" in f
        for f in failures
    )
    assert any("tests/test_alpha.py: ceilings are forbidden" in f for f in failures)
    assert any("scripts/*.py: wildcard paths are forbidden" in f for f in failures)


@pytest.mark.parametrize(
    ("toml_entry", "expected_error"),
    [
        ('"smart_autosorter/mod.py" = 3\n', "expected a per-rule ceiling table"),
        ('"smart_autosorter/mod.py" = {}\n', "empty per-rule ceiling table"),
        ('"smart_autosorter/mod.py" = { E501 = 1 }\n', "unknown exception rule"),
        ('"smart_autosorter/mod.py" = { BLE001 = 0 }\n', "positive integer"),
        ('"smart_autosorter/mod.py" = { BLE001 = -2 }\n', "positive integer"),
        ('"smart_autosorter/mod.py" = { BLE001 = true }\n', "positive integer"),
    ],
)
def test_load_ceilings_rejects_invalid_entries(
    tmp_path: Path, toml_entry: str, expected_error: str
) -> None:
    pyproject = tmp_path / "pyproject.toml"
    pyproject.write_text(
        f"[tool.sortify.ruff-exception-ceilings]\n{toml_entry}",
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match=expected_error):
        load_ceilings(pyproject)


def test_per_file_ignores_rejects_wildcards_missing_and_stale_rule_entries(
    tmp_path: Path,
) -> None:
    violating = tmp_path / "smart_autosorter" / "legacy.py"
    partial = tmp_path / "smart_autosorter" / "partial.py"
    clean = tmp_path / "smart_autosorter" / "clean.py"
    violating.parent.mkdir(parents=True)
    violating.write_text("x = 1\n", encoding="utf-8")
    partial.write_text("x = 2\n", encoding="utf-8")
    clean.write_text("x = 3\n", encoding="utf-8")

    pyproject = tmp_path / "pyproject.toml"
    pyproject.write_text(
        "[tool.ruff.lint.per-file-ignores]\n"
        '"tests/*" = ["D", "BLE001", "S110", "SIM105"]\n'
        '"scripts/*" = ["D"]\n'
        '"smart_autosorter/legacy.py" = ["BLE001"]\n'
        '"smart_autosorter/partial.py" = ["BLE001", "SIM105"]\n'
        '"smart_autosorter/ui/modals/*.py" = ["BLE001", "S110"]\n'
        '".agents/*" = ["SIM105"]\n'
        '"smart_autosorter/clean.py" = ["BLE001"]\n'
        '"smart_autosorter/missing.py" = ["S110"]\n',
        encoding="utf-8",
    )

    failures = check_per_file_ignores(
        pyproject,
        repo_root=tmp_path,
        ceilings={
            "smart_autosorter/legacy.py": {"BLE001": 1},
            "smart_autosorter/partial.py": {"BLE001": 2},
        },
    )
    assert len(failures) == 5
    assert any(
        "smart_autosorter/ui/modals/*.py: wildcard per-file-ignores" in f
        for f in failures
    )
    assert any(".agents/*: wildcard per-file-ignores" in f for f in failures)
    assert any(
        "smart_autosorter/clean.py: per-file-ignores for BLE001" in f for f in failures
    )
    assert any(
        "smart_autosorter/partial.py: per-file-ignores for SIM105" in f
        for f in failures
    )
    assert any(
        "smart_autosorter/missing.py: file does not exist" in f for f in failures
    )


def test_windows_and_repo_prefixed_paths_normalize(tmp_path: Path) -> None:
    mod = tmp_path / "smart_autosorter" / "ui" / "tui.py"
    mod.parent.mkdir(parents=True)
    mod.write_text("x = 1\n", encoding="utf-8")

    report = [
        _diag("smart_autosorter\\ui\\tui.py", code="BLE001", row=10),
        _diag(str(mod.resolve()), code="S110", row=20),
    ]
    assert (
        check(
            report,
            {"smart_autosorter/ui/tui.py": {"BLE001": 1, "S110": 1}},
            repo_root=tmp_path,
        )
        == []
    )


def test_main_report_modes_live_probe_and_github_annotations(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    pyproject = tmp_path / "pyproject.toml"
    pyproject.write_text(
        "[tool.ruff.lint.per-file-ignores]\n"
        '"scripts/*" = ["D"]\n'
        '"smart_autosorter/mod.py" = ["BLE001", "S110", "SIM105"]\n\n'
        "[tool.sortify.ruff-exception-ceilings]\n"
        '"smart_autosorter/mod.py" = { BLE001 = 1, S110 = 1, SIM105 = 1 }\n',
        encoding="utf-8",
    )
    mod = tmp_path / "smart_autosorter" / "mod.py"
    mod.parent.mkdir(parents=True)
    mod.write_text(
        "def run() -> None:\n"
        "    try:\n"
        "        int('bad')\n"
        "    except Exception:\n"
        "        pass\n",
        encoding="utf-8",
    )
    clean_script = tmp_path / "scripts" / "clean_tool.py"
    clean_script.parent.mkdir(parents=True)
    clean_script.write_text("def ok() -> int:\n    return 1\n", encoding="utf-8")
    sandbox_cli = tmp_path / "sandbox_cli.py"
    sandbox_cli.write_text("def cli() -> int:\n    return 0\n", encoding="utf-8")

    # Live isolated Ruff execution matches exact per-rule ceilings (BLE001=1, S110=1, SIM105=1)
    assert main(["prog"], repo_root=tmp_path) == 0
    out = capsys.readouterr().out
    assert "All 1 ruff exception ceilings matched (3 violations" in out

    # Injecting a silent handler into sandbox_cli.py fails immediately
    sandbox_cli.write_text(
        "def bad() -> None:\n"
        "    try:\n"
        "        int('x')\n"
        "    except Exception:\n"
        "        pass\n",
        encoding="utf-8",
    )
    assert main(["prog", "--github-annotations"], repo_root=tmp_path) == 1
    out = capsys.readouterr().out
    assert "::error file=sandbox_cli.py,title=ruff exception ceiling::" in out

    # Pre-generated stale report emits annotation against pyproject.toml
    stale = tmp_path / "stale.json"
    stale.write_text("[]", encoding="utf-8")
    assert main(["prog", str(stale), "--github-annotations"], repo_root=tmp_path) == 1
    out = capsys.readouterr().out
    assert "::error file=pyproject.toml,title=ruff exception ceiling::" in out


def test_cli_help_and_invalid_report_paths(tmp_path: Path) -> None:
    script_path = str(REPO_ROOT / "scripts" / "check_ruff_exception_ceilings.py")

    res_help = subprocess.run(
        [sys.executable, script_path, "--help"],
        capture_output=True,
        text=True,
    )
    assert res_help.returncode == 0
    assert "usage:" in res_help.stdout.lower()

    missing = tmp_path / "missing.json"
    res_missing = subprocess.run(
        [sys.executable, script_path, str(missing)],
        capture_output=True,
        text=True,
    )
    assert res_missing.returncode == 1
    assert "does not exist" in res_missing.stderr

    res_dir = subprocess.run(
        [sys.executable, script_path, str(tmp_path)],
        capture_output=True,
        text=True,
    )
    assert res_dir.returncode == 1
    assert "not a regular file" in res_dir.stderr


def test_clean_modules_protected_and_head_passes_live_ratchet() -> None:
    assert "sandbox_cli.py" in SOURCE_ROOTS
    assert "sandbox_cli.py" in CLEAN_PROTECTED_MODULES

    pyproject = REPO_ROOT / "pyproject.toml"
    ceilings = load_ceilings(pyproject)
    assert (
        check_per_file_ignores(pyproject, repo_root=REPO_ROOT, ceilings=ceilings) == []
    )
    for clean_mod in CLEAN_PROTECTED_MODULES:
        assert (REPO_ROOT / clean_mod).is_file(), (
            f"Expected module to exist: {clean_mod}"
        )
        assert clean_mod not in ceilings, (
            f"Clean module {clean_mod} must have ceiling 0 (unlisted)"
        )
    assert main(["prog"]) == 0


def test_ci_and_precommit_register_ruff_exception_ceilings() -> None:
    precommit_cfg = yaml.safe_load(
        (REPO_ROOT / ".pre-commit-config.yaml").read_text(encoding="utf-8")
    )
    local_repo = next(r for r in precommit_cfg["repos"] if r["repo"] == "local")
    hook = next(h for h in local_repo["hooks"] if h["id"] == "ruff-exception-ceilings")
    assert "scripts/check_ruff_exception_ceilings.py" in hook["entry"]
    assert hook.get("pass_filenames") is False
    pattern = re.compile(hook["files"])
    for path in (
        "sandbox_cli.py",
        "smart_autosorter/ui/tui.py",
        "scripts/build.py",
        ".agents/skills/run-sortify/driver.py",
        "pyproject.toml",
        "uv.lock",
    ):
        assert pattern.search(path), f"Expected hook regex to match {path}"

    ci_cfg = yaml.safe_load(
        (REPO_ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    )
    static_steps = ci_cfg["jobs"]["static-checks"]["steps"]
    ceiling_step = next(
        (
            s
            for s in static_steps
            if "scripts/check_ruff_exception_ceilings.py" in s.get("run", "")
        ),
        None,
    )
    assert ceiling_step is not None
    assert "--github-annotations" in ceiling_step["run"]
