"""Unit tests for shared CI and release helper scripts under ``scripts/``."""

from __future__ import annotations

import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

from scripts import detect_docs_build_flag as docs_flag_mod
from scripts import run_pytest_with_failure_dump as pytest_dump_mod
from scripts import verify_compiled_executable as verify_exe_mod


def _run_git(cwd: Path, *args: str) -> str:
    res = subprocess.run(
        ["git", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=True,
    )
    return res.stdout.strip()


def _init_git_repo(tmp_path: Path) -> tuple[Path, Path, str]:
    origin_dir = tmp_path / "origin.git"
    _run_git(tmp_path, "init", "--quiet", "--bare", str(origin_dir))

    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    _run_git(repo_dir, "init", "--quiet", "-b", "main")
    _run_git(repo_dir, "config", "user.name", "Test User")
    _run_git(repo_dir, "config", "user.email", "test@example.com")
    _run_git(repo_dir, "remote", "add", "origin", str(origin_dir))
    (repo_dir / "README.md").write_text("# Sortify\n", encoding="utf-8")
    _run_git(repo_dir, "add", ".")
    _run_git(repo_dir, "commit", "--quiet", "-m", "initial")
    base_sha = _run_git(repo_dir, "rev-parse", "HEAD")
    _run_git(repo_dir, "push", "--quiet", "origin", "main")
    return repo_dir, origin_dir, base_sha


# ---------------------------------------------------------------------------
# scripts/detect_docs_build_flag.py
# ---------------------------------------------------------------------------


def test_detect_docs_build_flag_main_branch_returns_no_build() -> None:
    """Non-PR events on refs/heads/main always return --no-build."""
    for event_name in ("push", "workflow_dispatch", "schedule"):
        assert (
            docs_flag_mod.detect_docs_build_flag(
                env={
                    "EVENT_NAME": event_name,
                    "GITHUB_REF_FULL": "refs/heads/main",
                }
            )
            == "--no-build"
        )


def test_detect_docs_build_flag_pr_docs_vs_non_docs_and_missing_shas(
    tmp_path: Path,
) -> None:
    """PR events return --build for doc inputs, --no-build for test-only, and fail closed on missing SHAs."""
    repo_dir, _, base_sha = _init_git_repo(tmp_path)

    # Non-doc change
    _run_git(repo_dir, "checkout", "--quiet", "-b", "feat/tests-only", base_sha)
    (repo_dir / "tests").mkdir()
    (repo_dir / "tests" / "test_x.py").write_text("assert True\n", encoding="utf-8")
    _run_git(repo_dir, "add", ".")
    _run_git(repo_dir, "commit", "--quiet", "-m", "tests only")
    non_doc_head = _run_git(repo_dir, "rev-parse", "HEAD")

    assert (
        docs_flag_mod.detect_docs_build_flag(
            env={
                "EVENT_NAME": "pull_request",
                "GITHUB_REF_FULL": "refs/pull/1/merge",
                "BASE_SHA": base_sha,
                "HEAD_SHA": non_doc_head,
            },
            cwd=repo_dir,
        )
        == "--no-build"
    )

    # Doc-affecting change
    _run_git(repo_dir, "checkout", "--quiet", "-b", "feat/docs-touch", base_sha)
    (repo_dir / "docs").mkdir()
    (repo_dir / "docs" / "guide.md").write_text("hello\n", encoding="utf-8")
    _run_git(repo_dir, "add", ".")
    _run_git(repo_dir, "commit", "--quiet", "-m", "docs touch")
    doc_head = _run_git(repo_dir, "rev-parse", "HEAD")

    assert (
        docs_flag_mod.detect_docs_build_flag(
            env={
                "EVENT_NAME": "pull_request",
                "GITHUB_REF_FULL": "refs/pull/2/merge",
                "BASE_SHA": base_sha,
                "HEAD_SHA": doc_head,
            },
            cwd=repo_dir,
        )
        == "--build"
    )

    # Missing BASE_SHA or HEAD_SHA fails closed to --build
    assert (
        docs_flag_mod.detect_docs_build_flag(
            env={
                "EVENT_NAME": "pull_request",
                "GITHUB_REF_FULL": "refs/pull/1/merge",
                "BASE_SHA": "",
                "HEAD_SHA": non_doc_head,
            },
            cwd=repo_dir,
        )
        == "--build"
    )
    assert (
        docs_flag_mod.detect_docs_build_flag(
            env={
                "EVENT_NAME": "pull_request",
                "GITHUB_REF_FULL": "refs/pull/1/merge",
                "BASE_SHA": "deadbeef" * 5,
                "HEAD_SHA": non_doc_head,
            },
            cwd=repo_dir,
        )
        == "--build"
    )


def test_detect_docs_build_flag_setup_python_uv_action_triggers_build(
    tmp_path: Path,
) -> None:
    """PR changes under .github/actions/setup-python-uv/ return --build to match docs.yml."""
    repo_dir, _, base_sha = _init_git_repo(tmp_path)

    _run_git(repo_dir, "checkout", "--quiet", "-b", "feat/setup-action", base_sha)
    action_dir = repo_dir / ".github" / "actions" / "setup-python-uv"
    action_dir.mkdir(parents=True)
    (action_dir / "action.yml").write_text(
        "name: Setup Python and uv\n", encoding="utf-8"
    )
    _run_git(repo_dir, "add", ".")
    _run_git(repo_dir, "commit", "--quiet", "-m", "update setup-python-uv action")
    action_head = _run_git(repo_dir, "rev-parse", "HEAD")

    assert (
        docs_flag_mod.detect_docs_build_flag(
            env={
                "EVENT_NAME": "pull_request",
                "GITHUB_REF_FULL": "refs/pull/3/merge",
                "BASE_SHA": base_sha,
                "HEAD_SHA": action_head,
            },
            cwd=repo_dir,
        )
        == "--build"
    )


def test_detect_docs_build_flag_merge_group_and_workflow_dispatch_fallbacks(
    tmp_path: Path,
) -> None:
    """Verify merge_group SHA resolution, origin/main fetch fallback, and fail-closed on fetch failure."""
    repo_dir, _, base_sha = _init_git_repo(tmp_path)

    _run_git(repo_dir, "checkout", "--quiet", "-b", "feat/non-doc", base_sha)
    (repo_dir / "tests").mkdir()
    (repo_dir / "tests" / "test_a.py").write_text("pass\n", encoding="utf-8")
    _run_git(repo_dir, "add", ".")
    _run_git(repo_dir, "commit", "--quiet", "-m", "test only")

    # merge_group with valid MERGE_GROUP_BASE_SHA
    assert (
        docs_flag_mod.detect_docs_build_flag(
            env={
                "EVENT_NAME": "merge_group",
                "GITHUB_REF_FULL": "refs/heads/gh-readonly-queue/main/pr-1",
                "MERGE_GROUP_BASE_SHA": base_sha,
            },
            cwd=repo_dir,
        )
        == "--no-build"
    )

    # merge_group with invalid MERGE_GROUP_BASE_SHA falls back to origin/main fetch
    subprocess.run(
        ["git", "update-ref", "-d", "refs/remotes/origin/main"],
        cwd=repo_dir,
        check=False,
    )
    assert (
        docs_flag_mod.detect_docs_build_flag(
            env={
                "EVENT_NAME": "merge_group",
                "GITHUB_REF_FULL": "refs/heads/gh-readonly-queue/main/pr-1",
                "MERGE_GROUP_BASE_SHA": "0" * 40,
            },
            cwd=repo_dir,
        )
        == "--no-build"
    )

    # workflow_dispatch fetches missing origin/main
    subprocess.run(
        ["git", "update-ref", "-d", "refs/remotes/origin/main"],
        cwd=repo_dir,
        check=False,
    )
    assert (
        docs_flag_mod.detect_docs_build_flag(
            env={
                "EVENT_NAME": "workflow_dispatch",
                "GITHUB_REF_FULL": "refs/heads/feat/non-doc",
            },
            cwd=repo_dir,
        )
        == "--no-build"
    )

    # Missing origin/main + unreachable remote fails closed to --build
    subprocess.run(
        ["git", "update-ref", "-d", "refs/remotes/origin/main"],
        cwd=repo_dir,
        check=False,
    )
    _run_git(repo_dir, "remote", "set-url", "origin", str(tmp_path / "missing.git"))
    assert (
        docs_flag_mod.detect_docs_build_flag(
            env={
                "EVENT_NAME": "workflow_dispatch",
                "GITHUB_REF_FULL": "refs/heads/feat/non-doc",
            },
            cwd=repo_dir,
        )
        == "--build"
    )
    assert (
        docs_flag_mod.detect_docs_build_flag(
            env={
                "EVENT_NAME": "merge_group",
                "GITHUB_REF_FULL": "refs/heads/gh-readonly-queue/main/pr-1",
                "MERGE_GROUP_BASE_SHA": "",
            },
            cwd=repo_dir,
        )
        == "--build"
    )


def test_detect_docs_build_flag_git_errors_and_main(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Verify OSError/git failures fail closed to --build and main() prints the computed flag."""
    with patch.object(
        docs_flag_mod.subprocess, "run", side_effect=OSError("git missing")
    ):
        assert (
            docs_flag_mod.detect_docs_build_flag(
                env={
                    "EVENT_NAME": "pull_request",
                    "GITHUB_REF_FULL": "refs/pull/1/merge",
                    "BASE_SHA": "abc",
                    "HEAD_SHA": "def",
                }
            )
            == "--build"
        )
        assert (
            docs_flag_mod.detect_docs_build_flag(
                env={
                    "EVENT_NAME": "workflow_dispatch",
                    "GITHUB_REF_FULL": "refs/heads/feat/x",
                }
            )
            == "--build"
        )

    # Unknown event fails closed
    assert (
        docs_flag_mod.detect_docs_build_flag(
            env={"EVENT_NAME": "unknown_event", "GITHUB_REF_FULL": "refs/heads/other"}
        )
        == "--build"
    )

    monkeypatch.setenv("EVENT_NAME", "push")
    monkeypatch.setenv("GITHUB_REF_FULL", "refs/heads/main")
    assert docs_flag_mod.main() == 0
    assert capsys.readouterr().out.strip() == "--no-build"


# ---------------------------------------------------------------------------
# scripts/verify_compiled_executable.py
# ---------------------------------------------------------------------------


def _create_dummy_exe(base_dir: Path, platform: str = "linux") -> Path:
    exe_ext = ".exe" if platform == "win32" else ""
    exe_path = base_dir / "dist" / "smart-autosorter" / f"smart-autosorter{exe_ext}"
    exe_path.parent.mkdir(parents=True, exist_ok=True)
    exe_path.write_text("", encoding="utf-8")
    return exe_path


def test_verify_compiled_executable_missing_target(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Missing compiled binary prints diagnostic message and returns 1."""
    rc = verify_exe_mod.verify_compiled_executable(
        base_dir=tmp_path, home_dir=tmp_path / "home", platform="linux"
    )
    assert rc == 1
    assert "Missing CLI executable target:" in capsys.readouterr().out

    rc_win = verify_exe_mod.verify_compiled_executable(
        base_dir=tmp_path, home_dir=tmp_path / "home", platform="win32"
    )
    assert rc_win == 1
    assert "smart-autosorter.exe" in capsys.readouterr().out


@pytest.mark.parametrize(
    "log_rel_location",
    [
        "cwd",
        "dist",
        "home",
    ],
)
def test_verify_compiled_executable_smoke_failure_log_fallbacks_and_non_utf8(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    log_rel_location: str,
) -> None:
    """Smoke test failure checks all three error log paths and decodes non-UTF-8 bytes safely."""
    _create_dummy_exe(tmp_path)
    home_dir = tmp_path / "home"
    if log_rel_location == "cwd":
        log_path = tmp_path / "smoke_test_error.txt"
    elif log_rel_location == "dist":
        log_path = tmp_path / "dist" / "smart-autosorter" / "smoke_test_error.txt"
    else:
        log_path = home_dir / ".autosorter" / "smoke_test_error.txt"

    log_path.parent.mkdir(parents=True, exist_ok=True)
    log_path.write_bytes(b"boom: \xff\xfe invalid utf8\n")

    fail_res = subprocess.CompletedProcess(args=["exe", "--smoke-test"], returncode=42)
    with patch.object(verify_exe_mod.subprocess, "run", return_value=fail_res):
        rc = verify_exe_mod.verify_compiled_executable(
            base_dir=tmp_path, home_dir=home_dir, platform="linux"
        )

    assert rc == 42
    out = capsys.readouterr().out
    assert "Smoke test failed with exit code 42" in out
    assert "=== smoke_test_error.txt ===" in out
    assert "boom: \ufffd\ufffd invalid utf8" in out


def test_verify_compiled_executable_smoke_failure_without_log(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Smoke test failure with no error log prints fallback notice and returns exit code."""
    _create_dummy_exe(tmp_path)
    fail_res = subprocess.CompletedProcess(args=["exe", "--smoke-test"], returncode=2)
    with patch.object(verify_exe_mod.subprocess, "run", return_value=fail_res):
        rc = verify_exe_mod.verify_compiled_executable(
            base_dir=tmp_path, home_dir=tmp_path / "home", platform="linux"
        )

    assert rc == 2
    out = capsys.readouterr().out
    assert "Smoke test failed with exit code 2" in out
    assert "No smoke_test_error.txt found." in out


def test_verify_compiled_executable_help_failures_and_success(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Verify --help non-zero exit, empty stdout, and passing smoke + help path."""
    _create_dummy_exe(tmp_path)
    ok_smoke = subprocess.CompletedProcess(args=["exe", "--smoke-test"], returncode=0)

    # --help non-zero exit with stderr
    bad_help = subprocess.CompletedProcess(
        args=["exe", "--help"], returncode=3, stdout="", stderr="help stderr"
    )
    with patch.object(
        verify_exe_mod.subprocess, "run", side_effect=[ok_smoke, bad_help]
    ):
        rc = verify_exe_mod.verify_compiled_executable(
            base_dir=tmp_path, home_dir=tmp_path / "home", platform="linux"
        )
    assert rc == 3
    out = capsys.readouterr().out
    assert "CLI --help check failed with exit code 3" in out
    assert "help stderr" in out

    # --help exits 0 but produces empty output -> returns 1
    empty_help = subprocess.CompletedProcess(
        args=["exe", "--help"], returncode=0, stdout="   \n", stderr=""
    )
    with patch.object(
        verify_exe_mod.subprocess, "run", side_effect=[ok_smoke, empty_help]
    ):
        rc = verify_exe_mod.verify_compiled_executable(
            base_dir=tmp_path, home_dir=tmp_path / "home", platform="linux"
        )
    assert rc == 1
    assert "CLI --help check failed with exit code 0" in capsys.readouterr().out

    # Both --smoke-test and --help succeed
    good_help = subprocess.CompletedProcess(
        args=["exe", "--help"],
        returncode=0,
        stdout="usage: smart-autosorter",
        stderr="",
    )
    with patch.object(
        verify_exe_mod.subprocess, "run", side_effect=[ok_smoke, good_help]
    ):
        rc = verify_exe_mod.verify_compiled_executable(
            base_dir=tmp_path, home_dir=tmp_path / "home", platform="linux"
        )
    assert rc == 0


# ---------------------------------------------------------------------------
# scripts/run_pytest_with_failure_dump.py
# ---------------------------------------------------------------------------


def test_run_pytest_with_failure_dump_success(tmp_path: Path) -> None:
    """Successful pytest run forwards all arguments and returns 0."""
    ok_res = subprocess.CompletedProcess(args=["uv", "run", "pytest"], returncode=0)
    with patch.object(pytest_dump_mod.subprocess, "run", return_value=ok_res) as mock:
        rc = pytest_dump_mod.run_pytest_with_failure_dump(
            ["-m", "not slow", "-n", "auto", "tests/"], cwd=tmp_path
        )
    assert rc == 0
    mock.assert_called_once_with(
        ["uv", "run", "pytest", "-m", "not slow", "-n", "auto", "tests/"],
        cwd=tmp_path,
        check=False,
    )


def test_run_pytest_with_failure_dump_prints_failure_log(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Failed pytest run dumps pytest_failures.txt with safe UTF-8 decoding and exits 1."""
    log_file = tmp_path / "pytest_failures.txt"
    log_file.write_bytes(b"FAILED tests/test_demo.py::test_x - \xffbad\n")

    fail_res = subprocess.CompletedProcess(args=["uv", "run", "pytest"], returncode=5)
    with patch.object(pytest_dump_mod.subprocess, "run", return_value=fail_res):
        rc = pytest_dump_mod.run_pytest_with_failure_dump(["tests/"], cwd=tmp_path)

    assert rc == 1
    out = capsys.readouterr().out
    assert "=== PYTEST FAILURES ===" in out
    assert "FAILED tests/test_demo.py::test_x - \ufffdbad" in out


def test_run_pytest_with_failure_dump_missing_log(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Failed pytest run without pytest_failures.txt prints fallback message and exits 1."""
    monkeypatch.chdir(tmp_path)
    fail_res = subprocess.CompletedProcess(args=["uv", "run", "pytest"], returncode=2)
    with patch.object(pytest_dump_mod.subprocess, "run", return_value=fail_res):
        rc = pytest_dump_mod.main(["-m", "slow", "tests/"])

    assert rc == 1
    assert "No pytest_failures.txt found." in capsys.readouterr().out
