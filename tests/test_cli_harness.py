"""Unit tests for the shared in-process CLI test harness."""

from __future__ import annotations

import os
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from smart_autosorter.main import SortifyArgumentParser
from tests.cli_harness import invoke_cli, run_cli, run_interactive_cli


def test_run_cli_restores_state_after_uncaught_exception() -> None:
    """run_cli propagates exceptions by default while restoring env, stdio, argv, and parser args."""
    orig_argv = list(sys.argv)
    orig_stdin = sys.stdin
    orig_stdout = sys.stdout
    orig_stderr = sys.stderr

    def _boom() -> None:
        os.environ["SORTIFY_HARNESS_TEMP_VAR"] = "leaked"
        SortifyArgumentParser._active_cli_args = ["--json"]
        raise RuntimeError("boom")

    with (
        patch("smart_autosorter.main.main", side_effect=_boom),
        pytest.raises(RuntimeError, match="boom"),
    ):
        run_cli(["--version"], env={"SORTIFY_HARNESS_TEST_ENV": "1"})

    assert "SORTIFY_HARNESS_TEMP_VAR" not in os.environ
    assert "SORTIFY_HARNESS_TEST_ENV" not in os.environ
    assert sys.argv == orig_argv
    assert sys.stdin is orig_stdin
    assert sys.stdout is orig_stdout
    assert sys.stderr is orig_stderr
    assert SortifyArgumentParser._active_cli_args is None


def test_run_cli_catch_exceptions_converts_to_exit_code_1() -> None:
    """run_cli(catch_exceptions=True) turns uncaught exceptions into exit code 1 and stderr text."""
    with patch(
        "smart_autosorter.main.main", side_effect=RuntimeError("captured failure")
    ):
        code, stdout, stderr = run_cli(["sort"], catch_exceptions=True)

    assert code == 1
    assert stdout == ""
    assert "captured failure" in stderr
    assert SortifyArgumentParser._active_cli_args is None


def test_run_cli_patch_stdin_false_preserves_outer_mock() -> None:
    """run_cli(patch_stdin=False) leaves an outer sys.stdin mock active during main()."""
    outer_stdin = MagicMock()
    outer_stdin.isatty.return_value = False
    observed_stdin: list[object] = []

    def _inspect() -> None:
        observed_stdin.append(sys.stdin)

    with (
        patch("sys.stdin", outer_stdin),
        patch("smart_autosorter.main.main", side_effect=_inspect),
    ):
        code, _stdout, _stderr = run_cli([], patch_stdin=False)

    assert code == 0
    assert observed_stdin == [outer_stdin]


def test_invoke_cli_restores_cwd_and_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """invoke_cli isolates cwd/env during main() and restores both immediately afterward."""
    orig_cwd = os.getcwd()
    work_dir = tmp_path / "work"
    app_dir = tmp_path / "app"
    keys_dir = tmp_path / "keys"
    work_dir.mkdir()
    app_dir.mkdir()
    keys_dir.mkdir()

    seen: dict[str, str] = {}

    def _record() -> None:
        seen["cwd"] = os.getcwd()
        seen["app_dir"] = os.environ["AUTOSORTER_APP_DIR"]
        seen["keys_dir"] = os.environ["SORTIFY_KEYS_DIR"]

    with patch("smart_autosorter.main.main", side_effect=_record):
        code, _stdout, _stderr = invoke_cli(
            ["--help"],
            cwd=work_dir,
            app_dir=app_dir,
            keys_dir=keys_dir,
            monkeypatch=monkeypatch,
        )

    assert code == 0
    assert Path(seen["cwd"]).resolve() == work_dir.resolve()
    assert seen["app_dir"] == str(app_dir)
    assert seen["keys_dir"] == str(keys_dir)
    assert Path(os.getcwd()).resolve() == Path(orig_cwd).resolve()
    assert SortifyArgumentParser._active_cli_args is None


def test_run_interactive_cli_echoes_prompts_and_handles_eof() -> None:
    """run_interactive_cli echoes prompts to stdout, feeds inputs, and raises EOFError on exhaustion."""
    answers: list[str] = []

    def _prompt_flow() -> None:
        answers.append(input("First? "))
        answers.append(input("Second? "))

    with patch("smart_autosorter.main.main", side_effect=_prompt_flow):
        code, stdout, stderr = run_interactive_cli([], inputs=["yes"])

    assert code == 1
    assert answers == ["yes"]
    assert "First? " in stdout
    assert "Second? " in stdout
    assert "Simulated EOF" in stderr
