#!/usr/bin/env python3
"""Dedicated CLI smoke test script to verify argument compatibility."""

import argparse
import os
import subprocess
import sys


def run_command(command, expected_args):
    """Run a CLI command with --help and ensure it contains expected arguments."""
    try:
        env = os.environ.copy()
        env["COLUMNS"] = "80"
        env.setdefault("PYTHON_KEYRING_BACKEND", "keyring.backends.fail.Keyring")

        # Add repository root to PYTHONPATH
        repo_root = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
        if "PYTHONPATH" in env:
            env["PYTHONPATH"] = repo_root + os.pathsep + env["PYTHONPATH"]
        else:
            env["PYTHONPATH"] = repo_root

        result = subprocess.run(
            command,
            capture_output=True,
            text=True,
            check=True,
            env=env,
        )
        output = result.stdout.replace("\r\n", "\n")

        missing = []
        for arg in expected_args:
            if arg not in output:
                missing.append(arg)

        if missing:
            print(f"Error: {command} is missing arguments in help output: {missing}")
            print(f"Output was:\n{output}")
            return False

        print(f"Success: {command} contains all expected arguments.")
        return True

    except subprocess.CalledProcessError as e:
        print(f"Error running {command}: exit code {e.returncode}")
        print(f"Stdout: {e.stdout}")
        print(f"Stderr: {e.stderr}")
        return False


def main():
    """Run all CLI smoke tests."""
    parser = argparse.ArgumentParser(
        description="Dedicated CLI smoke test script to verify argument compatibility."
    )
    parser.parse_args()

    os.environ.setdefault("PYTHON_KEYRING_BACKEND", "keyring.backends.fail.Keyring")
    success = True

    # Debugging info
    print(f"DEBUG: sys.executable = {sys.executable}")
    print(f"DEBUG: VIRTUAL_ENV = {os.environ.get('VIRTUAL_ENV')}")

    # Determine Python executable to run smoke tests with.
    # Prefer virtual environment python to prevent ModuleNotFoundError on GHA runners.
    python_bin = sys.executable
    venv_dir = os.environ.get("VIRTUAL_ENV")
    if venv_dir:
        candidate = os.path.join(venv_dir, "bin", "python")
        if sys.platform == "win32":
            candidate = os.path.join(venv_dir, "Scripts", "python.exe")
        if os.path.exists(candidate):
            python_bin = candidate
            print(f"DEBUG: Selected virtualenv python_bin = {python_bin}")
        else:
            print(f"DEBUG: Virtualenv candidate {candidate} does NOT exist.")
    else:
        print("DEBUG: VIRTUAL_ENV env var not set.")

    # Check if 'uv' is available on the system
    use_uv = False
    try:
        subprocess.run(["uv", "--version"], capture_output=True, check=True)
        use_uv = True
        print("DEBUG: 'uv' is available, will run subprocesses via 'uv run python'")
    except Exception as e:
        print(f"DEBUG: 'uv' is not available or failed: {e}")

    # Build the execution commands
    if use_uv:
        sandbox_cmd = ["uv", "run", "python", "sandbox_cli.py", "--help"]
        main_cmd = ["uv", "run", "python", "smart_autosorter/main.py", "--help"]
    else:
        sandbox_cmd = [python_bin, "sandbox_cli.py", "--help"]
        main_cmd = [python_bin, "smart_autosorter/main.py", "--help"]

    # sandbox_cli.py arguments documented in admin_guide.md
    sandbox_expected = [
        "reset",
        "extract",
        "analyze",
        "Reset the sandbox dataset",
        "Extract text from a specific sandbox file",
        "Run the analysis pipeline",
    ]
    if not run_command(sandbox_cmd, sandbox_expected):
        success = False

    # smart_autosorter/main.py demo flag mentioned in contributor.md
    main_expected = [
        "--demo",
        "Run interactive CLI demo mode",
        "--tui",
        "Launch full-screen Textual TUI interface",
    ]
    if not run_command(main_cmd, main_expected):
        success = False

    if not success:
        sys.exit(1)

    print("All CLI smoke tests passed successfully.")
    sys.exit(0)


if __name__ == "__main__":
    main()
