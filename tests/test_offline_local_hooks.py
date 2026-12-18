"""Tests for offline local Git hooks, Git-scoped secret scanning, and redaction helpers."""

from __future__ import annotations

import importlib.metadata as metadata
import os
import re
import shutil
import subprocess
import tomllib
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

import scripts.diagram_schema as diagram_schema
import scripts.run_actionlint as run_actionlint_mod
from app.core.text_utils import contains_secrets, sanitize_secret_patterns
from scripts.classify_pr import PRMetadata, classify_pr
from scripts.install_git_hooks import install_git_hooks
from scripts.run_actionlint import (
    _discover_composite_actions,
    _resolve_actionlint_binary,
    run_workflow_lint,
    validate_composite_actions,
    validate_workflows_offline,
)
from scripts.run_secret_scan import (
    enumerate_staged_paths,
    enumerate_working_tree_paths,
    run_secret_scan,
)
from tests.conftest import pytest_runtest_logreport
from tests.synthetic_secrets import (
    make_anthropic_key,
    make_aws_access_key,
    make_bcrypt_hash,
    make_bearer_token,
    make_github_pat,
    make_gitlab_pat,
    make_high_entropy_secret,
    make_huggingface_token,
    make_jwt,
    make_key_value_secret,
    make_mailgun_key,
    make_openai_key,
    make_private_key_pem,
    make_pypi_token,
    make_stopword_substring_secret,
    make_stripe_key,
    make_symbol_password,
    make_uri_credential,
)

REPO_ROOT = Path(__file__).resolve().parent.parent


def _git(cwd: Path, *args: str, env: dict[str, str] | None = None) -> str:
    res = subprocess.run(
        ["git", *args],
        cwd=cwd,
        env=env,
        check=True,
        capture_output=True,
        text=True,
    )
    return res.stdout.strip()


def _init_temp_repo(repo_dir: Path) -> None:
    repo_dir.mkdir(parents=True, exist_ok=True)
    _git(repo_dir, "init", "--quiet", "-b", "main")
    _git(repo_dir, "config", "user.name", "Test User")
    _git(repo_dir, "config", "user.email", "test@example.com")
    shutil.copy2(REPO_ROOT / ".gitignore", repo_dir / ".gitignore")
    shutil.copy2(REPO_ROOT / ".gitleaks.toml", repo_dir / ".gitleaks.toml")
    (repo_dir / "app").mkdir(parents=True, exist_ok=True)
    (repo_dir / "tests").mkdir(parents=True, exist_ok=True)
    (repo_dir / "app" / "sample.py").write_text("VALUE = 1\n", encoding="utf-8")
    _git(repo_dir, "add", ".gitignore", ".gitleaks.toml", "app/sample.py")
    _git(repo_dir, "commit", "--quiet", "-m", "init")


def test_precommit_config_uses_only_offline_local_hooks():
    """Verify .pre-commit-config.yaml declares zero remote URLs and resolves local hook entry points."""
    precommit_cfg = yaml.safe_load(
        (REPO_ROOT / ".pre-commit-config.yaml").read_text(encoding="utf-8")
    )
    repos = precommit_cfg.get("repos", [])
    assert repos and all(r.get("repo") == "local" for r in repos), (
        f"Expected only offline local repos in .pre-commit-config.yaml, got {[r.get('repo') for r in repos]!r}"
    )
    for repo_entry in repos:
        repo_url = str(repo_entry.get("repo", ""))
        assert not repo_url.startswith(("http://", "https://", "git@", "ssh://")), (
            f"Remote pre-commit hook URL forbidden for offline setup: {repo_url!r}"
        )

    pyproject_cfg = tomllib.loads(
        (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    )
    dev_deps = pyproject_cfg.get("dependency-groups", {}).get("dev", [])
    assert any(str(dep).startswith("pre-commit-hooks>=5.0.0") for dep in dev_deps), (
        "pyproject.toml [dependency-groups].dev must lock pre-commit-hooks>=5.0.0"
    )
    assert any(str(dep).startswith("actionlint-py>=1.7.12.25") for dep in dev_deps), (
        "pyproject.toml [dependency-groups].dev must lock actionlint-py>=1.7.12.25"
    )
    assert metadata.distribution("actionlint-py").version >= "1.7.12.25"

    local_repo = next(r for r in repos if r["repo"] == "local")
    hooks = {h["id"]: h for h in local_repo["hooks"]}

    installed_pc_scripts = {
        ep.name
        for ep in metadata.distribution("pre_commit_hooks").entry_points
        if ep.group == "console_scripts"
    }
    for pc_hook_id in (
        "check-added-large-files",
        "check-case-conflict",
        "check-json",
        "check-toml",
        "check-yaml",
        "check-merge-conflict",
        "debug-statements",
        "no-commit-to-branch",
    ):
        assert pc_hook_id in hooks
        assert hooks[pc_hook_id].get("language") == "system"
        entry_parts = hooks[pc_hook_id]["entry"].split()
        assert entry_parts[:3] == ["uv", "run", "--no-sync"] and len(entry_parts) >= 4
        assert entry_parts[3] in installed_pc_scripts, (
            f"Hook {pc_hook_id!r} entry {entry_parts[3]!r} not in pre-commit-hooks console_scripts"
        )

    assert hooks["no-commit-to-branch"].get("args") == ["--branch", "main"]
    assert hooks["no-commit-to-branch"].get("pass_filenames") is False
    assert hooks["no-commit-to-branch"].get("always_run") is True

    assert "gitleaks" not in hooks, (
        "Duplicate staged 'gitleaks' hook must be omitted in favor of unified 'gitleaks-dir'"
    )
    hook = hooks["gitleaks-dir"]
    assert hook.get("language") == "system"
    assert "scripts/run_secret_scan.py" in hook.get("entry", "")
    assert "--mode working-tree" in hook.get("entry", "")
    assert hook.get("args") == ["--config", ".gitleaks.toml"]
    assert hook.get("pass_filenames") is False

    actionlint_hook = hooks["actionlint"]
    assert actionlint_hook.get("language") == "system"
    assert "scripts/run_actionlint.py" in actionlint_hook.get("entry", "")
    assert re.search(actionlint_hook["files"], ".github/workflows/ci.yml")
    assert re.search(actionlint_hook["files"], ".github/actionlint.yaml")
    assert re.search(
        actionlint_hook["files"], ".github/actions/setup-python-uv/action.yml"
    )
    assert re.search(
        actionlint_hook["files"], ".github/actions/nested/tool/action.yaml"
    )
    assert not re.search(
        actionlint_hook["files"], ".github/actions/setup-python-uv/README.md"
    )

    assert "ruff-exception-ceilings" in hooks
    assert "validate-ruleset" in hooks
    assert "verify-offline-lockfile" in hooks
    assert "audit-tui-catalog" in hooks

    ruleset_hook = hooks["validate-ruleset"]
    assert ruleset_hook.get("language") == "system"
    assert ruleset_hook.get("pass_filenames") is False
    assert (
        "uv run --no-sync python scripts/validate_ruleset.py --check"
        == ruleset_hook.get("entry")
    )

    lockfile_hook = hooks["verify-offline-lockfile"]
    assert lockfile_hook.get("language") == "system"
    assert lockfile_hook.get("pass_filenames") is False
    assert (
        "uv run --no-project python scripts/prepare_offline.py --cpu --verify-lockfile"
        == lockfile_hook.get("entry")
    )

    catalog_hook = hooks["audit-tui-catalog"]
    assert catalog_hook.get("language") == "system"
    assert catalog_hook.get("pass_filenames") is False
    assert "uv run --no-sync python -m app.ui.catalog --audit-only" == catalog_hook.get(
        "entry"
    )

    ty_hook = hooks["ty-check"]
    assert ty_hook.get("language") == "system"
    assert "scripts/check_ty_warnings.py" in ty_hook.get("entry", "")
    assert "--from-pre-commit" in ty_hook.get("entry", "")
    assert ty_hook.get("pass_filenames") is True
    assert not ty_hook.get("always_run"), (
        "ty-check must not set always_run: true so files: filters non-Python commits"
    )
    assert ty_hook.get("require_serial") is True

    ty_del_hook = hooks["ty-check-deletions"]
    assert ty_del_hook.get("language") == "system"
    assert (
        "uv run --no-sync python scripts/check_ty_warnings.py --from-pre-commit --deleted-only"
        == ty_del_hook.get("entry")
    )
    assert ty_del_hook.get("pass_filenames") is False
    assert ty_del_hook.get("always_run") is True
    assert ty_del_hook.get("require_serial") is True

    # All uv run hooks except verify-offline-lockfile must pass --no-sync
    for hook_id, hook in hooks.items():
        entry = str(hook.get("entry", ""))
        if entry.startswith("uv run ") and hook_id != "verify-offline-lockfile":
            assert entry.startswith("uv run --no-sync "), (
                f"Hook {hook_id!r} must use 'uv run --no-sync', got {entry!r}"
            )

    # Every local hook must use offline system/fail language and reference existing local scripts/modules
    for hook_id, hook in hooks.items():
        assert hook.get("language") in {"system", "fail"}, (
            f"Hook {hook_id!r} must use offline 'system' or 'fail' language, got {hook.get('language')!r}"
        )
        entry = str(hook.get("entry", ""))
        for script_match in re.finditer(r"\bscripts/[A-Za-z0-9_./-]+\.py\b", entry):
            script_rel = script_match.group(0)
            assert (REPO_ROOT / script_rel).is_file(), (
                f"Hook {hook_id!r} references missing script {script_rel!r}"
            )
        mod_match = re.search(r"\bpython\s+-m\s+([A-Za-z0-9_.]+)\b", entry)
        if mod_match:
            mod_rel = Path(*mod_match.group(1).split(".")).with_suffix(".py")
            assert (REPO_ROOT / mod_rel).is_file(), (
                f"Hook {hook_id!r} references missing module {mod_match.group(1)!r}"
            )

    # Owner review rules remain enforced for .pre-commit-config.yaml and AGENTS.md
    for protected_path in (".pre-commit-config.yaml", "AGENTS.md"):
        res = classify_pr(
            PRMetadata(
                pr_number=2100,
                title=f"chore: update {protected_path}",
                author="contributor",
                labels=["automerge"],
                changed_files=[protected_path],
                additions=10,
                deletions=2,
            )
        )
        assert res.eligible is False, (
            f"Expected owner review gate to block auto-merge on {protected_path!r}"
        )


def test_verify_offline_lockfile_detects_manifest_drift_offline(tmp_path: Path):
    """Verify scripts/prepare_offline.py --cpu --verify-lockfile passes cleanly and catches uv.lock drift offline."""
    import sys

    work_dir = tmp_path / "offline_verify"
    work_dir.mkdir(parents=True)
    shutil.copy2(REPO_ROOT / "pyproject.toml", work_dir / "pyproject.toml")
    shutil.copy2(REPO_ROOT / "uv.lock", work_dir / "uv.lock")

    env = os.environ.copy()
    env["UV_OFFLINE"] = "1"
    script_path = str(REPO_ROOT / "scripts" / "prepare_offline.py")

    clean_res = subprocess.run(
        [sys.executable, script_path, "--cpu", "--verify-lockfile"],
        cwd=work_dir,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert clean_res.returncode == 0, clean_res.stderr
    assert not (work_dir / "offline_bundle").exists()

    # 1. Desynchronizing pyproject.toml from uv.lock fails uv export --frozen offline
    pyproject_path = work_dir / "pyproject.toml"
    original_pyproject = pyproject_path.read_text(encoding="utf-8")
    drifted_pyproject = original_pyproject.replace(
        "dependencies = [",
        'dependencies = [\n    "nonexistent-unpinned-sortify-dep>=1.0.0",',
        1,
    )
    assert drifted_pyproject != original_pyproject
    pyproject_path.write_text(drifted_pyproject, encoding="utf-8")

    drift_res = subprocess.run(
        [sys.executable, script_path, "--cpu", "--verify-lockfile"],
        cwd=work_dir,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert drift_res.returncode != 0

    # 2. Restoring pyproject.toml and stripping hashes in uv.lock fails _validate_manifest offline
    pyproject_path.write_text(original_pyproject, encoding="utf-8")
    lock_path = work_dir / "uv.lock"
    original_lock = lock_path.read_text(encoding="utf-8")
    hashless_lock = re.sub(
        r',\s*hash\s*=\s*"sha256:[0-9a-f]{64}"', "", original_lock, count=5
    )
    assert hashless_lock != original_lock
    lock_path.write_text(hashless_lock, encoding="utf-8")

    hash_drift_res = subprocess.run(
        [sys.executable, script_path, "--cpu", "--verify-lockfile"],
        cwd=work_dir,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert hash_drift_res.returncode != 0


def test_contributor_onboarding_diagram_spec_is_deduplicated_and_lazy():
    """Verify CONTRIBUTOR_ONBOARDING_SPEC resolves lazily from the single factory with install_git_hooks.py."""
    assert "CONTRIBUTOR_ONBOARDING_SPEC" not in diagram_schema.__dict__, (
        "CONTRIBUTOR_ONBOARDING_SPEC must not be duplicated eagerly in module globals"
    )
    diagram_schema.reset_diagram_specs_cache()
    spec_via_attr = diagram_schema.CONTRIBUTOR_ONBOARDING_SPEC
    spec_via_dict = diagram_schema.SYSTEM_DIAGRAM_SPECS["contributor_onboarding"]
    assert spec_via_attr is spec_via_dict
    node_labels = {node.id: node.label for node in spec_via_attr.nodes}
    assert (
        node_labels["C"] == "Install Hooks: uv run python scripts/install_git_hooks.py"
    )


def test_gitignore_blocks_dotenv_files_and_allows_dotenv_example(tmp_path: Path):
    """Verify .gitignore ignores .env and .env.* while keeping .env.example trackable."""
    repo_dir = tmp_path / "repo"
    _init_temp_repo(repo_dir)

    (repo_dir / ".env").write_text("SORTIFY_MAX_FOLDERS=5\n", encoding="utf-8")
    (repo_dir / ".env.local").write_text("SORTIFY_MAX_FOLDERS=6\n", encoding="utf-8")
    (repo_dir / ".env.production").write_text(
        "SORTIFY_MAX_FOLDERS=7\n", encoding="utf-8"
    )
    (repo_dir / ".env.example").write_text("SORTIFY_MAX_FOLDERS=12\n", encoding="utf-8")

    _git(repo_dir, "add", ".")
    staged = set(enumerate_staged_paths(repo_dir))
    assert ".env.example" in staged
    assert ".env" not in staged
    assert ".env.local" not in staged
    assert ".env.production" not in staged


def test_conftest_pytest_runtest_logreport_scrubs_secrets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Verify failed pytest tracebacks scrub synthetic secrets before writing pytest_failures.txt."""
    monkeypatch.chdir(tmp_path)
    stripe_secret = make_stripe_key("9876543210abcdef98765432")
    gh_secret = make_github_pat("abcdef1234567890abcdef1234567890abcd")
    pem_secret = make_private_key_pem()

    fake_report = SimpleNamespace(
        failed=True,
        when="call",
        nodeid=f"tests/test_demo.py::test_leak[{stripe_secret}]",
        longrepr=(
            f"AssertionError: leaked stripe={stripe_secret} and github={gh_secret}\n"
            f"{pem_secret}\n"
            "line 2 preserved"
        ),
    )

    pytest_runtest_logreport(fake_report)
    failures_file = tmp_path / "pytest_failures.txt"
    assert failures_file.is_file()
    written = failures_file.read_text(encoding="utf-8")

    assert stripe_secret not in written
    assert gh_secret not in written
    assert "BEGIN PRIVATE KEY" not in written
    assert "line 2 preserved" in written
    assert not contains_secrets(written)


def test_synthetic_secrets_helpers_detected_and_self_clean(tmp_path: Path):
    """Verify tests/synthetic_secrets.py builds valid secret probes while scanning clean itself."""
    standalone_probes = [
        make_stripe_key(),
        make_github_pat(),
        make_aws_access_key(),
        make_mailgun_key(),
        make_jwt(),
        make_bearer_token(),
        make_private_key_pem(),
        make_high_entropy_secret(),
    ]
    for probe in standalone_probes:
        assert contains_secrets(probe), f"Expected contains_secrets True for {probe!r}"
        scrubbed = sanitize_secret_patterns(probe, replacement="[REDACTED]")
        assert not contains_secrets(scrubbed), (
            f"Expected scrubbed output clean for {probe!r}, got {scrubbed!r}"
        )

    kv_probe = make_key_value_secret()
    assert contains_secrets(kv_probe)
    kv_scrubbed = sanitize_secret_patterns(kv_probe, replacement="[REDACTED]")
    assert kv_scrubbed == "api_key=[REDACTED]"
    scrubbed_file = tmp_path / "scrubbed.txt"
    scrubbed_file.write_text(kv_scrubbed + "\n", encoding="utf-8")
    assert (
        run_secret_scan(
            repo_root=tmp_path,
            config_path=REPO_ROOT / ".gitleaks.toml",
            filenames=[str(scrubbed_file)],
            force_offline=True,
        )
        == 0
    )

    rc = run_secret_scan(
        repo_root=REPO_ROOT,
        config_path=REPO_ROOT / ".gitleaks.toml",
        filenames=["tests/synthetic_secrets.py"],
        force_offline=True,
    )
    assert rc == 0


@pytest.mark.parametrize("force_offline", [True, False])
def test_unstaged_gitignored_artifacts_do_not_fail_secret_scans(
    tmp_path: Path, force_offline: bool
):
    """Verify unstaged secrets in gitignored logs, keys, .actual diffs, and .env pass both modes."""
    repo_dir = tmp_path / "repo"
    _init_temp_repo(repo_dir)

    secret = make_stripe_key("ABCDEF1234567890abcdef1234")
    ignored_targets = [
        repo_dir / "pytest_failures.txt",
        repo_dir / "smoke_test_error.txt",
        repo_dir / "autosorter.log",
        repo_dir / "sandbox" / "secret.key",
        repo_dir / "tests" / "snapshots" / "tui_svg" / "modal.actual",
        repo_dir / ".env",
    ]
    for target in ignored_targets:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(f"LEAK={secret}\n", encoding="utf-8")

    wt_paths = set(enumerate_working_tree_paths(repo_dir))
    for rel in (
        "pytest_failures.txt",
        "smoke_test_error.txt",
        "autosorter.log",
        "sandbox/secret.key",
        "tests/snapshots/tui_svg/modal.actual",
        ".env",
    ):
        assert rel not in wt_paths

    assert (
        run_secret_scan(
            mode="staged",
            repo_root=repo_dir,
            config_path=repo_dir / ".gitleaks.toml",
            force_offline=force_offline,
        )
        == 0
    )
    assert (
        run_secret_scan(
            mode="working-tree",
            repo_root=repo_dir,
            config_path=repo_dir / ".gitleaks.toml",
            force_offline=force_offline,
        )
        == 0
    )


@pytest.mark.parametrize("force_offline", [True, False])
def test_staged_secret_force_staged_dotenv_and_partial_staging_fail_both_modes(
    tmp_path: Path, force_offline: bool
):
    """Verify staged secrets, force-staged .env, and partially unstaged secrets exit 1 in both modes."""
    # Case 1: Staged secret in tracked file
    repo_tracked = tmp_path / "repo_tracked"
    _init_temp_repo(repo_tracked)
    secret = make_stripe_key("ABCDEF1234567890abcdef1234")
    (repo_tracked / "app" / "sample.py").write_text(
        f'API_TOKEN = "{secret}"\n', encoding="utf-8"
    )
    _git(repo_tracked, "add", "app/sample.py")

    assert (
        run_secret_scan(
            mode="staged",
            repo_root=repo_tracked,
            config_path=repo_tracked / ".gitleaks.toml",
            force_offline=force_offline,
        )
        == 1
    )
    assert (
        run_secret_scan(
            mode="working-tree",
            repo_root=repo_tracked,
            config_path=repo_tracked / ".gitleaks.toml",
            force_offline=force_offline,
        )
        == 1
    )

    # Case 2: Partial staging edge case — secret remains staged in index while working-tree file is cleaned
    (repo_tracked / "app" / "sample.py").write_text("VALUE = 2\n", encoding="utf-8")
    assert (
        run_secret_scan(
            mode="staged",
            repo_root=repo_tracked,
            config_path=repo_tracked / ".gitleaks.toml",
            force_offline=force_offline,
        )
        == 1
    )
    assert (
        run_secret_scan(
            mode="working-tree",
            repo_root=repo_tracked,
            config_path=repo_tracked / ".gitleaks.toml",
            force_offline=force_offline,
        )
        == 1
    )

    # Case 3: Force-staged .env file (`git add -f .env`)
    repo_env = tmp_path / "repo_env"
    _init_temp_repo(repo_env)
    (repo_env / ".env").write_text(
        f"OPENAI_API_KEY={make_github_pat('ABCDEF1234567890abcdef1234567890ABCD')}\n",
        encoding="utf-8",
    )
    _git(repo_env, "add", "-f", ".env")

    assert (
        run_secret_scan(
            mode="staged",
            repo_root=repo_env,
            config_path=repo_env / ".gitleaks.toml",
            force_offline=force_offline,
        )
        == 1
    )
    assert (
        run_secret_scan(
            mode="working-tree",
            repo_root=repo_env,
            config_path=repo_env / ".gitleaks.toml",
            force_offline=force_offline,
        )
        == 1
    )


@pytest.mark.parametrize("force_offline", [True, False])
def test_sortify_key_document_filenames_allowed_while_credentials_rejected(
    tmp_path: Path, force_offline: bool
):
    """Verify key/*_key benign document filenames pass whereas tokens and credential files fail with exit 1."""
    repo_dir = tmp_path / "repo"
    _init_temp_repo(repo_dir)

    benign_code = "\n".join(
        [
            'key = "statement_q4.pdf"',
            'node_key = "invoice_q4.pdf"',
            'file_key = "quarterly_report_2026.docx"',
            'dest_key = "Finance/invoice_q4.pdf"',
            'item_key = "budget_2026_v2.xlsx"',
            'scoped_key = "workspace::invoice_q4.pdf"',
            'row_key = "study_0042_summary.csv"',
            'fixture = {"key": "statement_q4.pdf", "node_key": "invoice_q4.pdf", "file_key": "scan_01.png"}',
            "key = item.key",
            "node_key = binding.key",
            'mapping = {"key": item.key}',
            "",
        ]
    )
    (repo_dir / "app" / "benign_keys.py").write_text(benign_code, encoding="utf-8")
    (repo_dir / "tests" / "test_benign_keys.py").write_text(
        benign_code, encoding="utf-8"
    )
    _git(repo_dir, "add", "app/benign_keys.py", "tests/test_benign_keys.py")

    assert (
        run_secret_scan(
            mode="staged",
            repo_root=repo_dir,
            config_path=repo_dir / ".gitleaks.toml",
            force_offline=force_offline,
        )
        == 0
    )
    assert (
        run_secret_scan(
            mode="working-tree",
            repo_root=repo_dir,
            config_path=repo_dir / ".gitleaks.toml",
            force_offline=force_offline,
        )
        == 0
    )

    # Disallowed credential extensions on bare key and Sortify *_key identifiers must fail with exit code 1
    for ident in ("node_key", "key"):
        for ext in ("key", "pem", "env", "pfx", "p12"):
            bad_file = repo_dir / "tests" / "test_bad_ext.py"
            bad_file.write_text(f'{ident} = "secret.{ext}"\n', encoding="utf-8")
            _git(repo_dir, "add", "tests/test_bad_ext.py")
            assert (
                run_secret_scan(
                    mode="staged",
                    repo_root=repo_dir,
                    config_path=repo_dir / ".gitleaks.toml",
                    force_offline=force_offline,
                )
                == 1
            )
            assert (
                run_secret_scan(
                    mode="working-tree",
                    repo_root=repo_dir,
                    config_path=repo_dir / ".gitleaks.toml",
                    force_offline=force_offline,
                )
                == 1
            )

    # Unquoted credential filenames in non-Python config files must still fail with exit code 1
    bad_ext_file = repo_dir / "tests" / "test_bad_ext.py"
    bad_ext_file.unlink()
    _git(repo_dir, "rm", "--cached", "tests/test_bad_ext.py")
    bad_yaml = repo_dir / "config.yml"
    bad_yaml.write_text("key: secret.key\n", encoding="utf-8")
    _git(repo_dir, "add", "config.yml")
    assert (
        run_secret_scan(
            mode="staged",
            repo_root=repo_dir,
            config_path=repo_dir / ".gitleaks.toml",
            force_offline=force_offline,
        )
        == 1
    )
    assert (
        run_secret_scan(
            mode="working-tree",
            repo_root=repo_dir,
            config_path=repo_dir / ".gitleaks.toml",
            force_offline=force_offline,
        )
        == 1
    )
    bad_yaml.unlink()
    _git(repo_dir, "rm", "--cached", "config.yml")

    # Real tokens and high-entropy non-document values assigned to api_key or bare key must fail with exit code 1
    high_entropy_probe = "".join(("Zx9qW3mN8pR2vK7j", "L4bT6yH1cF5dG0sA"))
    for bad_assignment in (
        f'api_key = "{make_stripe_key("ABCDEF1234567890abcdef1234")}"\n',
        f'key = "{make_stripe_key("ABCDEF1234567890abcdef1234")}"\n',
        f'key = "{high_entropy_probe}"\n',
    ):
        (repo_dir / "tests" / "test_bad_ext.py").write_text(
            bad_assignment,
            encoding="utf-8",
        )
        _git(repo_dir, "add", "tests/test_bad_ext.py")
        assert (
            run_secret_scan(
                mode="staged",
                repo_root=repo_dir,
                config_path=repo_dir / ".gitleaks.toml",
                force_offline=force_offline,
            )
            == 1
        )
        assert (
            run_secret_scan(
                mode="working-tree",
                repo_root=repo_dir,
                config_path=repo_dir / ".gitleaks.toml",
                force_offline=force_offline,
            )
            == 1
        )


def test_run_actionlint_offline_validates_repo_workflows_and_rejects_invalid_yaml(
    tmp_path: Path,
):
    """Verify offline workflow linting passes current workflows and rejects invalid workflows."""
    assert run_workflow_lint(repo_root=REPO_ROOT, force_offline=True) == 0

    wf_dir = tmp_path / ".github" / "workflows"
    wf_dir.mkdir(parents=True)
    bad_wf = wf_dir / "broken.yml"
    bad_wf.write_text(
        "name: Broken\non: push\njobs:\n  build:\n    runs-on: ubuntu-latest\n    needs: [missing-job]\n    steps: []\n",
        encoding="utf-8",
    )
    errs = validate_workflows_offline(tmp_path, [bad_wf])
    assert any("unknown job 'missing-job'" in e for e in errs)
    assert any("non-empty 'steps' list" in e for e in errs)
    assert run_workflow_lint(repo_root=tmp_path, force_offline=True) == 1

    dup_wf = wf_dir / "dup.yml"
    dup_wf.write_text(
        "name: Dup\nname: DupAgain\non: push\njobs:\n  a:\n    runs-on: ubuntu-latest\n    steps:\n      - run: echo ok\n",
        encoding="utf-8",
    )
    assert (
        run_workflow_lint(
            repo_root=tmp_path, filenames=[str(dup_wf)], force_offline=True
        )
        == 1
    )

    cycle_wf = wf_dir / "cycle.yml"
    cycle_wf.write_text(
        "name: Cycle\non: push\njobs:\n  a:\n    runs-on: ubuntu-latest\n    needs: b\n    steps:\n      - run: echo a\n  b:\n    runs-on: ubuntu-latest\n    needs: a\n    steps:\n      - run: echo b\n",
        encoding="utf-8",
    )
    cycle_errs = validate_workflows_offline(tmp_path, [cycle_wf])
    assert any("cycle detected" in e for e in cycle_errs)


def test_run_actionlint_resolves_venv_binary_before_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Verify run_workflow_lint checks Path(sys.executable).parent for actionlint(.exe) before PATH."""
    resolved_default = _resolve_actionlint_binary()
    assert resolved_default is not None
    assert (
        Path(resolved_default).parent == Path(run_actionlint_mod.sys.executable).parent
    )

    wf_dir = tmp_path / ".github" / "workflows"
    wf_dir.mkdir(parents=True)
    (wf_dir / "ok.yml").write_text(
        "name: OK\non: push\njobs:\n  build:\n    runs-on: ubuntu-latest\n    steps:\n      - run: echo ok\n",
        encoding="utf-8",
    )

    # 1. POSIX venv binary takes precedence over shutil.which("actionlint")
    posix_bin_dir = tmp_path / "venv_bin"
    posix_bin_dir.mkdir()
    fake_python = posix_bin_dir / "python"
    fake_python.write_text("", encoding="utf-8")
    venv_actionlint = posix_bin_dir / "actionlint"
    venv_actionlint.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    venv_actionlint.chmod(0o755)

    invoked_cmds: list[list[str]] = []

    def _fake_run(
        cmd: list[str], cwd: Path | None = None, check: bool = False
    ) -> SimpleNamespace:
        invoked_cmds.append(list(cmd))
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(run_actionlint_mod.sys, "executable", str(fake_python))
    monkeypatch.setattr(
        run_actionlint_mod.shutil,
        "which",
        lambda _name: "/usr/local/bin/actionlint",
    )
    monkeypatch.setattr(run_actionlint_mod.subprocess, "run", _fake_run)

    assert run_workflow_lint(repo_root=tmp_path) == 0
    assert invoked_cmds == [[str(venv_actionlint), ".github/workflows/ok.yml"]]

    # 2. Windows Scripts/actionlint.exe resolution takes precedence over PATH
    invoked_cmds.clear()
    win_scripts_dir = tmp_path / "Scripts"
    win_scripts_dir.mkdir()
    fake_win_python = win_scripts_dir / "python.exe"
    fake_win_python.write_bytes(b"")
    venv_actionlint_exe = win_scripts_dir / "actionlint.exe"
    venv_actionlint_exe.write_bytes(b"MZ")
    monkeypatch.setattr(run_actionlint_mod.sys, "executable", str(fake_win_python))

    assert run_workflow_lint(repo_root=tmp_path) == 0
    assert invoked_cmds == [[str(venv_actionlint_exe), ".github/workflows/ok.yml"]]

    # 3. force_offline=True bypasses venv binary and runs validate_workflows_offline
    invoked_cmds.clear()
    assert run_workflow_lint(repo_root=tmp_path, force_offline=True) == 0
    assert invoked_cmds == []


@pytest.mark.parametrize(
    ("defect_name", "workflow_body"),
    [
        (
            "expression",
            (
                "name: BadExpression\n"
                "on: push\n"
                "jobs:\n"
                "  build:\n"
                "    runs-on: ubuntu-latest\n"
                "    steps:\n"
                '      - run: echo "${{ github.nonexistent_property }}"\n'
            ),
        ),
        (
            "permission",
            (
                "name: BadPermission\n"
                "on: push\n"
                "permissions:\n"
                "  contents: invalid-scope-level\n"
                "jobs:\n"
                "  build:\n"
                "    runs-on: ubuntu-latest\n"
                "    steps:\n"
                "      - run: echo ok\n"
            ),
        ),
        (
            "runner",
            (
                "name: BadRunner\n"
                "on: push\n"
                "jobs:\n"
                "  build:\n"
                "    runs-on: invalid-runner-label-9999\n"
                "    steps:\n"
                "      - run: echo ok\n"
            ),
        ),
        (
            "input",
            (
                "name: BadInput\n"
                "on: push\n"
                "jobs:\n"
                "  build:\n"
                "    runs-on: ubuntu-latest\n"
                "    steps:\n"
                "      - uses: actions/checkout@v4\n"
                "        with:\n"
                "          nonexistent-input-flag: true\n"
            ),
        ),
        (
            "injection",
            (
                "name: BadInjection\n"
                "on: pull_request\n"
                "jobs:\n"
                "  build:\n"
                "    runs-on: ubuntu-latest\n"
                "    steps:\n"
                '      - run: echo "${{ github.event.pull_request.title }}"\n'
            ),
        ),
    ],
)
def test_run_workflow_lint_rejects_all_five_semantic_defect_types(
    tmp_path: Path, defect_name: str, workflow_body: str
):
    """Verify provisioned actionlint rejects expression, permission, runner, input, and injection defects."""
    wf_dir = tmp_path / ".github" / "workflows"
    wf_dir.mkdir(parents=True)
    wf_file = wf_dir / f"{defect_name}.yml"
    wf_file.write_text(workflow_body, encoding="utf-8")

    # Minimal offline YAML validator only checks structure, while provisioned actionlint catches semantic defects
    assert validate_workflows_offline(tmp_path, [wf_file]) == []
    assert (
        run_workflow_lint(
            repo_root=tmp_path, filenames=[str(wf_file)], force_offline=False
        )
        == 1
    )


def test_run_workflow_lint_passes_all_repository_workflows():
    """Verify provisioned actionlint passes every workflow in .github/workflows/ with .github/actionlint.yaml."""
    assert run_workflow_lint(repo_root=REPO_ROOT, force_offline=False) == 0


def test_discover_composite_actions_selection_rules(tmp_path: Path):
    """Verify _discover_composite_actions selects actions on empty args, actionlint config, or action paths."""
    action_a = tmp_path / ".github" / "actions" / "alpha" / "action.yml"
    action_b = tmp_path / ".github" / "actions" / "nested" / "beta" / "action.yaml"
    wf_file = tmp_path / ".github" / "workflows" / "ci.yml"
    cfg_file = tmp_path / ".github" / "actionlint.yaml"
    for path in (action_a, action_b, wf_file, cfg_file):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("name: placeholder\n", encoding="utf-8")

    expected_all = sorted([action_a.resolve(), action_b.resolve()])
    assert _discover_composite_actions(tmp_path, []) == expected_all
    assert (
        _discover_composite_actions(tmp_path, [".github/actionlint.yaml"])
        == expected_all
    )
    assert _discover_composite_actions(
        tmp_path, [".github/actions/alpha/action.yml"]
    ) == [action_a.resolve()]
    assert _discover_composite_actions(tmp_path, [".github/workflows/ci.yml"]) == []


def test_validate_composite_actions_rules_and_non_composite_runtimes(tmp_path: Path):
    """Verify validate_composite_actions validates repo actions, rejects defects, and skips docker/node step rules."""
    repo_actions = _discover_composite_actions(REPO_ROOT, [])
    assert repo_actions, "Expected at least one composite action in repository"
    assert validate_composite_actions(REPO_ROOT, repo_actions) == []

    def _write_action(name: str, content: str) -> Path:
        path = tmp_path / ".github" / "actions" / name / "action.yml"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        return path

    # Invalid YAML
    bad_yaml = _write_action("bad-yaml", "name: Broken\nruns: [unclosed\n")
    assert any(
        "invalid YAML" in e for e in validate_composite_actions(tmp_path, [bad_yaml])
    )

    # Duplicate keys
    dup_keys = _write_action(
        "dup-keys",
        "name: Dup\nname: DupAgain\nruns:\n  using: composite\n  steps:\n    - shell: bash\n      run: echo ok\n",
    )
    assert any(
        "duplicate mapping key" in e
        for e in validate_composite_actions(tmp_path, [dup_keys])
    )

    # Empty runs.steps
    empty_steps = _write_action(
        "empty-steps",
        "name: Empty\nruns:\n  using: composite\n  steps: []\n",
    )
    assert any(
        "'runs.steps' must be a non-empty list" in e
        for e in validate_composite_actions(tmp_path, [empty_steps])
    )

    # Missing shell on run step
    missing_shell = _write_action(
        "missing-shell",
        "name: NoShell\nruns:\n  using: composite\n  steps:\n    - run: echo hi\n",
    )
    assert any(
        "must specify a non-empty 'shell'" in e
        for e in validate_composite_actions(tmp_path, [missing_shell])
    )

    # Unknown inputs.<name> in expression and if condition
    unknown_input = _write_action(
        "unknown-input",
        (
            "name: UnknownInput\n"
            "inputs:\n"
            "  known-arg:\n"
            "    description: known\n"
            "runs:\n"
            "  using: composite\n"
            "  steps:\n"
            "    - if: inputs.missing-if != ''\n"
            "      shell: bash\n"
            "      env:\n"
            "        VAL: ${{ inputs.missing-env }}\n"
            "        OK: ${{ inputs.known-arg }}\n"
            "        EVT: ${{ github.event.inputs.not-action-input }}\n"
            '      run: echo "$VAL"\n'
        ),
    )
    unknown_errs = validate_composite_actions(tmp_path, [unknown_input])
    assert any("unknown input 'missing-if'" in e for e in unknown_errs)
    assert any("unknown input 'missing-env'" in e for e in unknown_errs)
    assert not any("known-arg" in e for e in unknown_errs)
    assert not any("not-action-input" in e for e in unknown_errs)

    # Direct ${{ ... }} interpolation inside run block
    direct_interp = _write_action(
        "direct-interp",
        (
            "name: DirectInterp\n"
            "inputs:\n"
            "  msg:\n"
            "    description: message\n"
            "runs:\n"
            "  using: composite\n"
            "  steps:\n"
            "    - shell: bash\n"
            '      run: echo "${{ inputs.msg }}"\n'
        ),
    )
    assert any(
        "must not directly interpolate" in e
        for e in validate_composite_actions(tmp_path, [direct_interp])
    )

    # Docker and Node actions skip composite-only runs.steps rules
    docker_action = _write_action(
        "docker-act",
        "name: DockerAction\nruns:\n  using: docker\n  image: Dockerfile\n",
    )
    node_action = _write_action(
        "node-act",
        "name: NodeAction\nruns:\n  using: node20\n  main: dist/index.js\n",
    )
    assert validate_composite_actions(tmp_path, [docker_action, node_action]) == []


def test_run_workflow_lint_validates_composite_actions_in_binary_and_offline_modes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Verify binary and offline modes reject broken composite actions and never pass action.yml to actionlint."""
    (tmp_path / ".git").mkdir()
    wf_dir = tmp_path / ".github" / "workflows"
    wf_dir.mkdir(parents=True)
    wf_file = wf_dir / "caller.yml"
    wf_file.write_text(
        (
            "name: Caller\n"
            "on: push\n"
            "jobs:\n"
            "  build:\n"
            "    runs-on: ubuntu-latest\n"
            "    steps:\n"
            "      - uses: ./.github/actions/my-action\n"
            "        with:\n"
            "          greeting: hello\n"
        ),
        encoding="utf-8",
    )

    action_dir = tmp_path / ".github" / "actions" / "my-action"
    action_dir.mkdir(parents=True)
    action_file = action_dir / "action.yml"
    action_file.write_text(
        (
            "name: BrokenComposite\n"
            "inputs:\n"
            "  greeting:\n"
            "    description: greeting\n"
            "runs:\n"
            "  using: composite\n"
            "  steps:\n"
            "    - run: echo hi\n"
        ),
        encoding="utf-8",
    )

    # 1. Both binary and --offline modes reject the broken composite action
    assert (
        run_workflow_lint(
            repo_root=tmp_path,
            filenames=[".github/actions/my-action/action.yml"],
            force_offline=True,
        )
        == 1
    )
    assert (
        run_workflow_lint(
            repo_root=tmp_path,
            filenames=[".github/actions/my-action/action.yml"],
            force_offline=False,
        )
        == 1
    )

    # 2. Fix composite action, introduce caller `with:` mismatch, and pass only action.yml:
    # actionlint must still run on .github/workflows/*.y*ml (never action.yml) so mismatch fails.
    action_file.write_text(
        (
            "name: ValidComposite\n"
            "inputs:\n"
            "  renamed-greeting:\n"
            "    description: renamed\n"
            "runs:\n"
            "  using: composite\n"
            "  steps:\n"
            "    - shell: bash\n"
            "      env:\n"
            "        GREETING: ${{ inputs.renamed-greeting }}\n"
            '      run: echo "$GREETING"\n'
        ),
        encoding="utf-8",
    )
    assert (
        run_workflow_lint(
            repo_root=tmp_path,
            filenames=[".github/actions/my-action/action.yml"],
            force_offline=False,
        )
        == 1
    )

    # 3. Verify actionlint subprocess arguments never include action.yml when passing only action.yml
    invoked_cmds: list[list[str]] = []

    def _fake_run(
        cmd: list[str], cwd: Path | None = None, check: bool = False
    ) -> SimpleNamespace:
        invoked_cmds.append(list(cmd))
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(run_actionlint_mod.subprocess, "run", _fake_run)
    assert (
        run_workflow_lint(
            repo_root=tmp_path,
            filenames=[".github/actions/my-action/action.yml"],
            force_offline=False,
        )
        == 0
    )
    assert len(invoked_cmds) == 1
    assert invoked_cmds[0][1:] == [".github/workflows/caller.yml"]
    assert all("action.yml" not in arg for arg in invoked_cmds[0])


def test_install_git_hooks_handles_standard_repo_and_core_hookspath(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Verify scripts/install_git_hooks.py exits 0 in standard checkouts and core.hooksPath sandboxes."""
    isolated_global = tmp_path / "gitconfig_empty"
    isolated_global.write_text("", encoding="utf-8")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(isolated_global))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")

    # 1. Standard Git repository without core.hooksPath installs .git/hooks/pre-commit
    std_repo = tmp_path / "std_repo"
    _init_temp_repo(std_repo)
    shutil.copy2(
        REPO_ROOT / ".pre-commit-config.yaml", std_repo / ".pre-commit-config.yaml"
    )
    assert install_git_hooks(repo_root=std_repo) == 0
    hook_file = std_repo / ".git" / "hooks" / "pre-commit"
    assert hook_file.is_file()
    assert os.access(hook_file, os.X_OK) or os.name == "nt"
    assert (
        _git(std_repo, "config", "--local", "--get", "merge.snapshot-json.driver")
        == "uv run python scripts/snapshot_merge_driver.py --mode=json %O %A %B %P"
    )
    assert (
        _git(std_repo, "config", "--local", "--get", "merge.snapshot-svg.driver")
        == "uv run python scripts/snapshot_merge_driver.py --mode=svg %O %A %B %P"
    )

    # 2. Sandbox repository where Git sets core.hooksPath exits 0 cleanly without error
    # and still configures snapshot merge drivers
    sandbox_repo = tmp_path / "sandbox_repo"
    _init_temp_repo(sandbox_repo)
    _git(sandbox_repo, "config", "core.hooksPath", "/dev/null")
    assert install_git_hooks(repo_root=sandbox_repo) == 0
    assert not (sandbox_repo / ".git" / "hooks" / "pre-commit").exists()
    assert (
        _git(sandbox_repo, "config", "--local", "--get", "merge.snapshot-json.driver")
        == "uv run python scripts/snapshot_merge_driver.py --mode=json %O %A %B %P"
    )
    assert (
        _git(sandbox_repo, "config", "--local", "--get", "merge.snapshot-svg.driver")
        == "uv run python scripts/snapshot_merge_driver.py --mode=svg %O %A %B %P"
    )


def test_pr_adding_key_fixture_and_redaction_test_stays_low_risk_eligible():
    """Verify PRs adding TUI fixture filenames and redaction tests skip .gitleaks.toml and stay low-risk."""
    meta = PRMetadata(
        pr_number=2048,
        title="feat: add duplicate fixture and notification redaction test",
        author="contributor",
        labels=["automerge"],
        changed_files=[
            "app/ui/catalog.py",
            "tests/test_notifications.py",
        ],
        additions=28,
        deletions=4,
    )
    res = classify_pr(meta)
    assert res.eligible is True
    assert res.risk_level == "low"
    assert "automerge:eligible" in res.labels_to_add


def test_ty_check_hook_catches_broken_callers_fixed_diagnostics_and_deleted_files(
    tmp_path: Path,
):
    """Verify ty-check --from-pre-commit catches broken unstaged callers, stale baselines, and git rm deletions."""
    import json

    from scripts.check_ty_warnings import main as ty_main

    precommit_cfg = yaml.safe_load(
        (REPO_ROOT / ".pre-commit-config.yaml").read_text(encoding="utf-8")
    )
    local_repo = next(r for r in precommit_cfg["repos"] if r["repo"] == "local")
    ty_hook = next(h for h in local_repo["hooks"] if h["id"] == "ty-check")
    files_re = re.compile(ty_hook["files"])

    def _run_precommit_ty(repo_dir: Path) -> int:
        # Mirror pre-commit's invocation of ty-check (files-filtered) + ty-check-deletions (always_run)
        staged_non_deleted = [
            p
            for p in _git(
                repo_dir, "diff", "--staged", "--name-only", "--diff-filter=ACMR"
            ).splitlines()
            if p.strip() and files_re.search(p.strip())
        ]
        if staged_non_deleted:
            rc = ty_main(
                ["prog", "--from-pre-commit", *staged_non_deleted], repo_root=repo_dir
            )
            if rc != 0:
                return rc
        return ty_main(
            ["prog", "--from-pre-commit", "--deleted-only"], repo_root=repo_dir
        )

    repo_dir = tmp_path / "ty_hook_repo"
    _init_temp_repo(repo_dir)
    (repo_dir / "pyproject.toml").write_text(
        "[tool.ty.environment]\npython-version = '3.12'\n", encoding="utf-8"
    )
    (repo_dir / "README.md").write_text("# Sortify\n", encoding="utf-8")
    (repo_dir / "app" / "__init__.py").write_text("", encoding="utf-8")
    (repo_dir / "app" / "log_filter.py").write_text(
        "def scrub_diagnostic_text(text: str, home_dir: str | None = None) -> str:\n"
        "    return text\n",
        encoding="utf-8",
    )
    (repo_dir / "app" / "main.py").write_text(
        "def write_smoke_test_error(message: str) -> str:\n"
        "    from app.log_filter import scrub_diagnostic_text\n"
        "    return scrub_diagnostic_text(message)\n",
        encoding="utf-8",
    )
    (repo_dir / "tests" / "test_docs_pipeline.py").write_text(
        "def test_admin_fields(description: str | None = 'field', admin_content: str = 'field') -> None:\n"
        "    assert description in admin_content\n",
        encoding="utf-8",
    )
    (repo_dir / "tests" / "ty_baseline.json").write_text(
        json.dumps(
            {
                "version": 1,
                "files": {
                    "tests/test_docs_pipeline.py": {"unsupported-operator": 1},
                },
            }
        ),
        encoding="utf-8",
    )
    _git(repo_dir, "add", ".")
    _git(repo_dir, "commit", "--quiet", "-m", "seed ty repo")

    # 1. Non-Python README commit skips ty and passes
    (repo_dir / "README.md").write_text("# Sortify Updated\n", encoding="utf-8")
    _git(repo_dir, "add", "README.md")
    assert _run_precommit_ty(repo_dir) == 0
    _git(repo_dir, "commit", "--quiet", "-m", "readme")

    # 2. Breaking signature in app/log_filter.py fails via unstaged caller app/main.py
    (repo_dir / "app" / "log_filter.py").write_text(
        "def scrub_diagnostic_text(text: str, home_dir: str) -> str:\n"
        "    return text\n",
        encoding="utf-8",
    )
    _git(repo_dir, "add", "app/log_filter.py")
    assert _run_precommit_ty(repo_dir) == 1
    _git(repo_dir, "checkout", "HEAD", "--", "app/log_filter.py")
    _git(repo_dir, "reset", "--quiet")

    # 3. Fixing baselined diagnostic in tests/test_docs_pipeline.py fails stale ceiling ratchet
    (repo_dir / "tests" / "test_docs_pipeline.py").write_text(
        "def test_admin_fields(description: str | None = 'field', admin_content: str = 'field') -> None:\n"
        "    assert description is not None and description in admin_content\n",
        encoding="utf-8",
    )
    _git(repo_dir, "add", "tests/test_docs_pipeline.py")
    assert _run_precommit_ty(repo_dir) == 1
    _git(repo_dir, "checkout", "HEAD", "--", "tests/test_docs_pipeline.py")
    _git(repo_dir, "reset", "--quiet")

    # 4. Pure `git rm` of baselined test file runs ty-check-deletions and fails stale baseline
    _git(repo_dir, "rm", "--quiet", "tests/test_docs_pipeline.py")
    assert _run_precommit_ty(repo_dir) == 1
    _git(repo_dir, "reset", "--quiet", "HEAD", "tests/test_docs_pipeline.py")
    _git(repo_dir, "checkout", "HEAD", "--", "tests/test_docs_pipeline.py")

    # 5. Pure `git rm` of referenced Python module fails broken callers via ty-check-deletions
    _git(repo_dir, "rm", "--quiet", "app/log_filter.py")
    assert _run_precommit_ty(repo_dir) == 1
    _git(repo_dir, "reset", "--quiet", "HEAD", "app/log_filter.py")
    _git(repo_dir, "checkout", "HEAD", "--", "app/log_filter.py")


@pytest.mark.parametrize(
    ("variant_name", "line_factory"),
    [
        (
            "unquoted-dotenv-assignment",
            lambda: f"API_KEY={make_high_entropy_secret('DotenvUnquoted2026')}",
        ),
        (
            "unquoted-yaml-colon-assignment",
            lambda: f"api_key: {make_high_entropy_secret('YamlColon2026')}",
        ),
        (
            "quoted-symbol-password",
            lambda: f'password = "{make_symbol_password()}"',
        ),
        (
            "unquoted-symbol-password",
            lambda: f"DB_PASSWORD={make_symbol_password()}",
        ),
        (
            "uri-user-password",
            lambda: f'DATABASE_URL = "{make_uri_credential()}"',
        ),
        (
            "uri-empty-user-password",
            lambda: (
                f"REDIS_URL={make_uri_credential(scheme='redis', user='', host='redis.prod.internal:6379', path='0')}"
            ),
        ),
        (
            "authorization-bearer-header",
            lambda: (
                f"Authorization: {make_bearer_token(make_high_entropy_secret('OpaqueBearerHeader'))}"
            ),
        ),
        (
            "standalone-bearer-opaque-token",
            lambda: (
                f'header = "{make_bearer_token(make_high_entropy_secret("OpaqueBearerStandalone"))}"'
            ),
        ),
        (
            "openai-proj-key",
            lambda: f"OPENAI_KEY={make_openai_key()}",
        ),
        (
            "openai-legacy-key",
            lambda: f"OPENAI_LEGACY={make_openai_key(kind='legacy')}",
        ),
        (
            "anthropic-api-key",
            lambda: f"ANTHROPIC_KEY={make_anthropic_key()}",
        ),
        (
            "huggingface-access-token",
            lambda: f"HF_TOKEN={make_huggingface_token()}",
        ),
        (
            "gitlab-pat",
            lambda: f"GITLAB_TOKEN={make_gitlab_pat()}",
        ),
        (
            "pypi-upload-token",
            lambda: f"TWINE_PASSWORD={make_pypi_token()}",
        ),
        (
            "bcrypt-password-hash",
            lambda: f'password_hash = "{make_bcrypt_hash()}"',
        ),
        (
            "stopword-substring-secret",
            lambda: f'api_key = "{make_stopword_substring_secret("Secret")}"',
        ),
        (
            "stopword-substring-token",
            lambda: f'auth_token = "{make_stopword_substring_secret("Token")}"',
        ),
        (
            "unquoted-credential-file-assignment",
            lambda: "api_key=production_signing.pem",
        ),
    ],
)
def test_offline_scanner_detects_all_hardened_credential_variants(
    tmp_path: Path,
    variant_name: str,
    line_factory,
):
    """Verify offline secret scanner detects all 14+ modern, unquoted, symbol, URI, Bearer, bcrypt, and stopword-substring variants."""
    repo_dir = tmp_path / variant_name
    _init_temp_repo(repo_dir)

    probe_file = repo_dir / "app" / "leaked_probe.py"
    probe_file.write_text(f"{line_factory()}\n", encoding="utf-8")
    _git(repo_dir, "add", "app/leaked_probe.py")

    for scan_mode in ("staged", "working-tree"):
        assert (
            run_secret_scan(
                mode=scan_mode,
                repo_root=repo_dir,
                config_path=repo_dir / ".gitleaks.toml",
                force_offline=True,
            )
            == 1
        ), f"Expected offline {scan_mode} scan to fail closed on {variant_name}"


def test_offline_scanner_allows_benign_expressions_placeholders_and_env_vars(
    tmp_path: Path,
):
    """Verify os.getenv calls, indexing, $VAR/${VAR} syntax, and whole-word placeholders do not false-positive."""
    repo_dir = tmp_path / "repo_benign"
    _init_temp_repo(repo_dir)

    benign_lines = "\n".join(
        [
            'api_key = os.getenv("SORTIFY_API_KEY_V2")',
            'secret_key = settings_map["secret_key_2026"]',
            'auth_token = build_token_v2(user_id="12345")',
            'key = "Archive_[2026]"',
            "API_KEY=$SORTIFY_API_KEY_2",
            'SECRET_KEY="$OPENAI_API_KEY_2"',
            'AUTH_TOKEN="${SORTIFY_AUTH_TOKEN_2}"',
            'GH_SECRET="${{ secrets.GITHUB_TOKEN }}"',
            'PASSWORD="<YOUR_PASSWORD_2026>"',
            'SAMPLE_KEY="very_secret_value_987654"',
            'DUMMY_TOKEN="example-token-9876543210"',
            "PINNED_PUBLIC_KEY_HEX = MANIFEST_ED25519_PUB_HEX",
            "",
        ]
    )
    (repo_dir / "app" / "benign_exprs.py").write_text(benign_lines, encoding="utf-8")
    _git(repo_dir, "add", "app/benign_exprs.py")

    for scan_mode in ("staged", "working-tree"):
        assert (
            run_secret_scan(
                mode=scan_mode,
                repo_root=repo_dir,
                config_path=repo_dir / ".gitleaks.toml",
                force_offline=True,
            )
            == 0
        )


def test_working_tree_mode_skips_globally_ignored_and_reads_each_file_once(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """Verify working-tree mode checks _is_globally_ignored upfront and reads each non-ignored file once."""
    repo_dir = tmp_path / "repo_single_read"
    _init_temp_repo(repo_dir)

    # Globally ignored tracked file matching .gitleaks.toml [allowlist].paths
    ignored_file = repo_dir / "app" / "core" / "hashes_registry.py"
    ignored_file.parent.mkdir(parents=True, exist_ok=True)
    ignored_file.write_text(
        f'FAKE_HASH = "{make_stripe_key("ABCDEF1234567890abcdef1234")}"\n',
        encoding="utf-8",
    )
    _git(repo_dir, "add", "app/core/hashes_registry.py")
    _git(repo_dir, "commit", "--quiet", "-m", "add hashes registry")

    # Clean staged file (identical on disk and in index)
    staged_clean = repo_dir / "app" / "staged_clean.py"
    staged_clean.write_text("STAGED_CLEAN = 42\n", encoding="utf-8")
    _git(repo_dir, "add", "app/staged_clean.py")

    # Partially staged file (index differs from working tree, both clean)
    partial_clean = repo_dir / "app" / "partial_clean.py"
    partial_clean.write_text("PARTIAL = 1\n", encoding="utf-8")
    _git(repo_dir, "add", "app/partial_clean.py")
    partial_clean.write_text("PARTIAL = 2\n", encoding="utf-8")

    read_counts: dict[str, int] = {}
    orig_read_bytes = Path.read_bytes
    resolved_root = repo_dir.resolve()

    def _counting_read_bytes(self: Path) -> bytes:
        resolved = self.resolve()
        try:
            rel = resolved.relative_to(resolved_root).as_posix()
        except ValueError:
            rel = ""
        if rel and rel != ".gitleaks.toml":
            read_counts[rel] = read_counts.get(rel, 0) + 1
        return orig_read_bytes(self)

    monkeypatch.setattr(Path, "read_bytes", _counting_read_bytes)

    rc = run_secret_scan(
        mode="working-tree",
        repo_root=repo_dir,
        config_path=repo_dir / ".gitleaks.toml",
        force_offline=True,
    )
    assert rc == 0
    assert "app/core/hashes_registry.py" not in read_counts, (
        "Globally ignored files must be skipped before reading bytes from disk"
    )
    for expected_rel in (
        ".gitignore",
        "app/sample.py",
        "app/staged_clean.py",
        "app/partial_clean.py",
    ):
        assert read_counts.get(expected_rel) == 1, (
            f"Expected {expected_rel!r} to be read exactly once, got {read_counts.get(expected_rel)!r}"
        )


def test_secret_scan_cache_reuses_clean_files_catches_new_secrets_and_invalidates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Verify working-tree secret scan cache reuses clean files, detects modified/staged secrets, invalidates on config change, and fails closed on corruption."""
    import scripts.run_secret_scan as secret_scan_mod

    repo_dir = tmp_path / "cached_secret_repo"
    _init_temp_repo(repo_dir)
    cfg = repo_dir / ".gitleaks.toml"
    cache_file = repo_dir / secret_scan_mod.SECRET_SCAN_CACHE_REL_PATH

    scanned_paths: list[str] = []
    orig_scan_blob = secret_scan_mod._scan_blob_offline

    def _recording_scan_blob(rel_path: str, payload: bytes, policy):
        scanned_paths.append(rel_path)
        return orig_scan_blob(rel_path, payload, policy)

    monkeypatch.setattr(secret_scan_mod, "_scan_blob_offline", _recording_scan_blob)

    # 1. Cold scan scans all non-ignored files and creates cache
    assert (
        run_secret_scan(
            mode="working-tree",
            repo_root=repo_dir,
            config_path=cfg,
            force_offline=True,
        )
        == 0
    )
    assert cache_file.is_file()
    assert "app/sample.py" in scanned_paths

    # 2. Warm scan skips unchanged clean files
    scanned_paths.clear()
    assert (
        run_secret_scan(
            mode="working-tree",
            repo_root=repo_dir,
            config_path=cfg,
            force_offline=True,
        )
        == 0
    )
    assert scanned_paths == []

    # 3. Synthetic secret in modified file is detected even with warm cache
    (repo_dir / "app" / "sample.py").write_text(
        f'TOKEN = "{make_github_pat()}"\n', encoding="utf-8"
    )
    assert (
        run_secret_scan(
            mode="working-tree",
            repo_root=repo_dir,
            config_path=cfg,
            force_offline=True,
        )
        == 1
    )

    # Restore clean working tree, stage secret only in index (clean on disk)
    _git(repo_dir, "add", "app/sample.py")
    (repo_dir / "app" / "sample.py").write_text("VALUE = 1\n", encoding="utf-8")
    assert (
        run_secret_scan(
            mode="working-tree",
            repo_root=repo_dir,
            config_path=cfg,
            force_offline=True,
        )
        == 1
    )

    # Unstage and re-warm clean cache
    _git(repo_dir, "reset", "--quiet", "HEAD", "app/sample.py")
    assert (
        run_secret_scan(
            mode="working-tree",
            repo_root=repo_dir,
            config_path=cfg,
            force_offline=True,
        )
        == 0
    )

    # 4. Changing .gitleaks.toml invalidates the cache
    cfg.write_text(
        cfg.read_text(encoding="utf-8") + "\n# cache-bust\n", encoding="utf-8"
    )
    scanned_paths.clear()
    assert (
        run_secret_scan(
            mode="working-tree",
            repo_root=repo_dir,
            config_path=cfg,
            force_offline=True,
        )
        == 0
    )
    assert "app/sample.py" in scanned_paths

    # 5. Corrupt cache fails closed and falls back to full scan
    cache_file.write_text("{corrupt-json", encoding="utf-8")
    scanned_paths.clear()
    assert (
        run_secret_scan(
            mode="working-tree",
            repo_root=repo_dir,
            config_path=cfg,
            force_offline=True,
        )
        == 0
    )
    assert "app/sample.py" in scanned_paths

    # 6. use_cache=False (--no-cache) always scans without reusing cache
    scanned_paths.clear()
    assert (
        run_secret_scan(
            mode="working-tree",
            repo_root=repo_dir,
            config_path=cfg,
            force_offline=True,
            use_cache=False,
        )
        == 0
    )
    assert "app/sample.py" in scanned_paths
