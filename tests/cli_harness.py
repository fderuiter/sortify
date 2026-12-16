"""Reusable in-process CLI runner harness for Sortify CLI tests."""

from __future__ import annotations

import contextlib
import io
import os
import sys
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from smart_autosorter.core.db_conn import clear_connection_cache

_REPO_ROOT = str(Path(__file__).resolve().parent.parent)


def _make_mock_stdin(*, is_tty: bool = False) -> MagicMock:
    """Create a mock stdin stream with explicit TTY and encoding attributes."""
    mock_stdin = MagicMock()
    mock_stdin.isatty.return_value = is_tty
    # pandas reads the console encoding from stdin on first import.
    mock_stdin.encoding = "utf-8"
    return mock_stdin


def _execute_cli(
    argv: Sequence[str],
    *,
    prog: str = "smart-autosorter",
    env: Mapping[str, str] | None = None,
    prepend_repo_pythonpath: bool = False,
    cwd: Path | str | None = None,
    stdin_stream: Any = None,
    patch_stdin: bool = False,
    catch_exceptions: bool = False,
    input_responses: Iterable[str] | None = None,
) -> tuple[int, str, str]:
    """Execute ``smart_autosorter.main.main()`` in-process with isolated env, stdio, and state resets."""
    import smart_autosorter.main as app_main

    old_env = os.environ.copy()
    old_cwd = os.getcwd() if cwd is not None else None

    stdout_cap = io.StringIO()
    stderr_cap = io.StringIO()
    exit_code = 0

    try:
        if prepend_repo_pythonpath:
            os.environ["PYTHONPATH"] = (
                _REPO_ROOT + os.pathsep + os.environ.get("PYTHONPATH", "")
            )
        if env:
            os.environ.update(env)
        if cwd is not None:
            os.chdir(cwd)

        clear_connection_cache(only_current_and_inactive=False)
        app_main.SortifyArgumentParser._active_cli_args = None

        with contextlib.ExitStack() as stack:
            stack.enter_context(patch.object(sys, "argv", [prog, *argv]))
            stack.enter_context(patch.object(sys, "stdout", stdout_cap))
            stack.enter_context(patch.object(sys, "stderr", stderr_cap))
            if patch_stdin:
                stream = (
                    stdin_stream
                    if stdin_stream is not None
                    else _make_mock_stdin(is_tty=False)
                )
                stack.enter_context(patch.object(sys, "stdin", stream))
            if input_responses is not None:
                input_iter = iter(input_responses)

                def _mock_input(prompt: str = "") -> str:
                    # Echo prompt to stdout just like an interactive terminal does.
                    stdout_cap.write(prompt)
                    try:
                        return next(input_iter)
                    except StopIteration:
                        raise EOFError("Simulated EOF") from None

                stack.enter_context(patch("builtins.input", side_effect=_mock_input))

            try:
                app_main.main()
            except SystemExit as exc:
                if exc.code is None:
                    exit_code = 0
                elif isinstance(exc.code, int):
                    exit_code = exc.code
                else:
                    exit_code = 1
            except Exception as exc:
                if not catch_exceptions:
                    raise
                stderr_cap.write(str(exc))
                exit_code = 1
    finally:
        try:
            clear_connection_cache(only_current_and_inactive=False)
        finally:
            app_main.SortifyArgumentParser._active_cli_args = None
            if old_cwd is not None:
                os.chdir(old_cwd)
            os.environ.clear()
            os.environ.update(old_env)

    return exit_code, stdout_cap.getvalue(), stderr_cap.getvalue()


def invoke_cli(
    argv: Sequence[str],
    *,
    cwd: Path,
    app_dir: Path,
    keys_dir: Path,
    monkeypatch: pytest.MonkeyPatch | None = None,
) -> tuple[int, str, str]:
    """Run ``smart_autosorter.main.main()`` in-process with isolated environment, cwd, and stdio."""
    _ = monkeypatch  # Accepted for keyword-contract compatibility; state is restored in finally.
    return _execute_cli(
        argv,
        prog="smart-autosorter",
        env={
            "AUTOSORTER_APP_DIR": str(app_dir),
            "SORTIFY_KEYS_DIR": str(keys_dir),
            "PYTHON_KEYRING_BACKEND": "keyring.backends.fail.Keyring",
            "SMOKE_TEST": "0",
        },
        cwd=cwd,
        stdin_stream=io.StringIO(""),
        patch_stdin=True,
        catch_exceptions=False,
    )


def run_cli(
    args: Sequence[str],
    env: Mapping[str, str] | None = None,
    *,
    prog: str = "smart-autosorter",
    catch_exceptions: bool = False,
    patch_stdin: bool = True,
) -> tuple[int, str, str]:
    """Run ``smart_autosorter.main.main()`` in-process and return ``(exit_code, stdout, stderr)``."""
    return _execute_cli(
        args,
        prog=prog,
        env=env,
        prepend_repo_pythonpath=True,
        patch_stdin=patch_stdin,
        catch_exceptions=catch_exceptions,
    )


def run_interactive_cli(
    args: Sequence[str],
    inputs: Iterable[str] | None = None,
    env: Mapping[str, str] | None = None,
    is_tty: bool = True,
    *,
    prog: str = "main.py",
) -> tuple[int, str, str]:
    """Run ``smart_autosorter.main.main()`` in-process with simulated interactive terminal and inputs."""
    return _execute_cli(
        args,
        prog=prog,
        env=env,
        prepend_repo_pythonpath=True,
        stdin_stream=_make_mock_stdin(is_tty=is_tty),
        patch_stdin=True,
        catch_exceptions=True,
        input_responses=inputs or (),
    )
