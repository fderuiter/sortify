"""Shared in-process CLI execution harness for Sortify tests."""

from __future__ import annotations

import contextlib
import io
import os
from collections.abc import Callable, Iterable, Mapping, Sequence
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

import app.main as app_main
from app.core.db_conn import clear_connection_cache

_REPO_ROOT = str(Path(__file__).resolve().parent.parent)


def _build_mock_stdin(*, is_tty: bool = False) -> MagicMock:
    """Create a mock stdin stream with explicit TTY behavior and UTF-8 encoding."""
    mock_stdin = MagicMock()
    mock_stdin.isatty.return_value = is_tty
    mock_stdin.encoding = "utf-8"
    return mock_stdin


def _execute_cli(
    args: Sequence[str],
    *,
    env: Mapping[str, str] | None = None,
    prog: str = "smart-autosorter",
    catch_exceptions: bool = False,
    patch_stdin: bool = True,
    stdin_stream: io.StringIO | MagicMock | None = None,
    input_factory: Callable[[io.StringIO], Callable[..., str]] | None = None,
) -> tuple[int, str, str]:
    """Run ``app.main.main()`` in-process with isolated environment, streams, and teardown."""
    old_env = os.environ.copy()
    stdout_cap = io.StringIO()
    stderr_cap = io.StringIO()
    exit_code = 0

    try:
        existing_pythonpath = os.environ.get("PYTHONPATH", "")
        os.environ["PYTHONPATH"] = (
            f"{_REPO_ROOT}{os.pathsep}{existing_pythonpath}"
            if existing_pythonpath
            else _REPO_ROOT
        )
        if env:
            os.environ.update(env)

        app_main.SortifyArgumentParser._active_cli_args = None

        with contextlib.ExitStack() as stack:
            stack.enter_context(patch("sys.argv", [prog, *args]))
            stack.enter_context(patch("sys.stdout", stdout_cap))
            stack.enter_context(patch("sys.stderr", stderr_cap))
            if patch_stdin:
                effective_stdin = (
                    stdin_stream
                    if stdin_stream is not None
                    else _build_mock_stdin(is_tty=False)
                )
                stack.enter_context(patch("sys.stdin", effective_stdin))
            if input_factory is not None:
                stack.enter_context(
                    patch("builtins.input", side_effect=input_factory(stdout_cap))
                )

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
            os.environ.clear()
            os.environ.update(old_env)

    return exit_code, stdout_cap.getvalue(), stderr_cap.getvalue()


def invoke_cli(
    argv: Sequence[str],
    *,
    cwd: Path,
    app_dir: Path,
    keys_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[int, str, str]:
    """Run ``app.main.main()`` in-process with isolated working, app, and keyring directories."""
    with monkeypatch.context() as mp:
        mp.chdir(cwd)
        return _execute_cli(
            argv,
            env={
                "AUTOSORTER_APP_DIR": str(app_dir),
                "SORTIFY_KEYS_DIR": str(keys_dir),
                "PYTHON_KEYRING_BACKEND": "keyring.backends.fail.Keyring",
                "SMOKE_TEST": "0",
            },
            prog="smart-autosorter",
            catch_exceptions=False,
            patch_stdin=True,
            stdin_stream=io.StringIO(""),
        )


def run_cli(
    args: Sequence[str],
    env: Mapping[str, str] | None = None,
    prog: str = "smart-autosorter",
    *,
    catch_exceptions: bool = False,
    patch_stdin: bool = True,
) -> tuple[int, str, str]:
    """Run ``app.main.main()`` in-process and return ``(exit_code, stdout, stderr)``."""
    return _execute_cli(
        args,
        env=env,
        prog=prog,
        catch_exceptions=catch_exceptions,
        patch_stdin=patch_stdin,
    )


def run_interactive_cli(
    args: Sequence[str],
    inputs: Iterable[str] | None = None,
    env: Mapping[str, str] | None = None,
    is_tty: bool = True,
    *,
    prog: str = "main.py",
    catch_exceptions: bool = True,
) -> tuple[int, str, str]:
    """Run ``app.main.main()`` with simulated TTY stdin and interactive prompt responses."""
    input_iter = iter(inputs or ())

    def _make_input_handler(stdout_cap: io.StringIO) -> Callable[..., str]:
        def _mock_input(prompt: str = "") -> str:
            stdout_cap.write(prompt)
            try:
                return next(input_iter)
            except StopIteration:
                raise EOFError("Simulated EOF") from None

        return _mock_input

    return _execute_cli(
        args,
        env=env,
        prog=prog,
        catch_exceptions=catch_exceptions,
        patch_stdin=True,
        stdin_stream=_build_mock_stdin(is_tty=is_tty),
        input_factory=_make_input_handler,
    )
