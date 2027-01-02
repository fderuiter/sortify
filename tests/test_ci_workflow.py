"""Tests for CI workflow configuration, stage gates, and dedicated Pages docs workflow."""

import os
import re
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest
import yaml


def _is_pinned_action(uses: object, action: str) -> bool:
    """Return True when ``uses`` pins ``action`` to a 40-char lowercase hex commit SHA."""
    return (
        isinstance(uses, str)
        and re.fullmatch(rf"{re.escape(action)}@[0-9a-f]{{40}}", uses) is not None
    )


def _load_workflow(workflow_path: str | Path) -> dict:
    path = Path(workflow_path)
    assert path.exists(), f"Workflow file missing: {path}"
    with open(path, encoding="utf-8") as f:
        return yaml.safe_load(f)


def _load_ci_workflow():
    return _load_workflow(".github/workflows/ci.yml")


def _resolve_reusable_job(job: dict) -> dict:
    """Resolve a caller job to its backing reusable workflow job when `uses` is a local workflow."""
    uses = job.get("uses")
    if isinstance(uses, str) and uses.startswith("./.github/workflows/"):
        reusable_wf = _load_workflow(uses.removeprefix("./"))
        reusable_jobs = reusable_wf.get("jobs") or {}
        assert len(reusable_jobs) == 1, (
            f"Expected single job in reusable workflow {uses!r}, got {list(reusable_jobs)}"
        )
        return next(iter(reusable_jobs.values()))
    return job


def _effective_runs_on(job: dict) -> object:
    """Return a job's effective `runs-on`, resolving local reusable workflow `inputs.runs-on`."""
    uses = job.get("uses")
    if isinstance(uses, str) and uses.startswith("./.github/workflows/"):
        reusable_wf = _load_workflow(uses.removeprefix("./"))
        reusable_job = next(iter((reusable_wf.get("jobs") or {}).values()))
        runs_on = reusable_job.get("runs-on")
        if runs_on == "${{ inputs.runs-on }}":
            caller_with = job.get("with") or {}
            if "runs-on" in caller_with:
                return caller_with["runs-on"]
            triggers = reusable_wf.get("on") or reusable_wf.get(True) or {}
            wf_call_inputs = (triggers.get("workflow_call") or {}).get("inputs") or {}
            return (wf_call_inputs.get("runs-on") or {}).get("default")
        return runs_on
    return job.get("runs-on")


def _resolve_job_steps(job: dict) -> list[dict]:
    """Return a job's steps, following local reusable workflow delegation."""
    return list(_resolve_reusable_job(job).get("steps") or [])


def _load_docs_workflow():
    workflow_path = Path(".github/workflows/docs.yml")
    assert workflow_path.exists(), f"Workflow file missing: {workflow_path}"
    with open(workflow_path, encoding="utf-8") as f:
        return yaml.safe_load(f)


def _load_dependabot_config():
    config_path = Path(".github/dependabot.yml")
    assert config_path.exists(), f"Dependabot config missing: {config_path}"
    with open(config_path, encoding="utf-8") as f:
        return yaml.safe_load(f)


def test_dependabot_config_excludes_offline_bundle_and_isolates_zero_major_groups():
    """Verify .github/dependabot.yml schema, offline_bundle/** exclusion, and 0.x group isolation."""
    import re

    from scripts.validate_lockfile_contracts import (
        ALLOWED_DEPENDABOT_COOLDOWN_KEYS,
        ALLOWED_DEPENDABOT_GROUP_KEYS,
        ALLOWED_DEPENDABOT_TOP_KEYS,
        ALLOWED_DEPENDABOT_UPDATE_KEYS,
        MAX_DEPENDABOT_OPEN_PRS_BY_ECOSYSTEM,
    )

    cfg = _load_dependabot_config()
    assert isinstance(cfg, dict)
    assert cfg.get("version") == 2
    assert set(cfg.keys()) <= ALLOWED_DEPENDABOT_TOP_KEYS

    updates = cfg.get("updates")
    assert isinstance(updates, list) and len(updates) >= 2

    for entry in updates:
        assert isinstance(entry, dict)
        assert set(entry.keys()) <= ALLOWED_DEPENDABOT_UPDATE_KEYS
        schedule = entry.get("schedule")
        assert isinstance(schedule, dict)
        assert schedule.get("interval") == "weekly"
        assert isinstance(schedule.get("day"), str) and schedule["day"].strip()
        cooldown = entry.get("cooldown")
        assert isinstance(cooldown, dict)
        assert set(cooldown.keys()) <= ALLOWED_DEPENDABOT_COOLDOWN_KEYS
        assert cooldown.get("default-days") == 7
        ecosystem = entry.get("package-ecosystem")
        assert (
            isinstance(ecosystem, str)
            and ecosystem in MAX_DEPENDABOT_OPEN_PRS_BY_ECOSYSTEM
        ), f"Unexpected Dependabot package-ecosystem: {ecosystem!r}"
        open_pr_limit = entry.get("open-pull-requests-limit")
        assert (
            isinstance(open_pr_limit, int)
            and not isinstance(open_pr_limit, bool)
            and 0 < open_pr_limit <= MAX_DEPENDABOT_OPEN_PRS_BY_ECOSYSTEM[ecosystem]
        ), (
            f"Dependabot {ecosystem!r} open-pull-requests-limit must be between 1 and "
            f"{MAX_DEPENDABOT_OPEN_PRS_BY_ECOSYSTEM[ecosystem]}, got {open_pr_limit!r}"
        )
        for grp in (entry.get("groups") or {}).values():
            assert isinstance(grp, dict)
            assert set(grp.keys()) <= ALLOWED_DEPENDABOT_GROUP_KEYS

    uv_entry = next(
        (u for u in updates if u.get("package-ecosystem") == "uv"),
        None,
    )
    assert uv_entry is not None, (
        "Missing package-ecosystem: 'uv' rule in dependabot.yml"
    )
    assert uv_entry.get("directory") == "/"
    assert "offline_bundle/**" in (uv_entry.get("exclude-paths") or [])

    groups = uv_entry.get("groups") or {}
    assert "python-minor-patch" in groups
    assert "python-zero-major-patch" in groups

    minor_patch_grp = groups["python-minor-patch"]
    assert minor_patch_grp.get("patterns") == ["*"]
    assert set(minor_patch_grp.get("update-types") or []) == {"patch", "minor"}
    excluded = [
        re.sub(r"[-_.]+", "-", str(p)).strip().lower()
        for p in (minor_patch_grp.get("exclude-patterns") or [])
    ]
    assert excluded == sorted(set(excluded)), (
        "python-minor-patch exclude-patterns must be unique and sorted"
    )

    zero_major_grp = groups["python-zero-major-patch"]
    assert zero_major_grp.get("update-types") == ["patch"]
    zero_patterns = [
        re.sub(r"[-_.]+", "-", str(p)).strip().lower()
        for p in (zero_major_grp.get("patterns") or [])
    ]
    assert zero_patterns == excluded

    uv_lock = tomllib.loads(Path("uv.lock").read_text(encoding="utf-8"))
    locked_zero_x: set[str] = set()
    for pkg in uv_lock.get("package", []):
        if not isinstance(pkg, dict):
            continue
        source = pkg.get("source")
        if isinstance(source, dict) and (
            source.get("virtual") == "." or source.get("editable") == "."
        ):
            continue
        name = re.sub(r"[-_.]+", "-", str(pkg.get("name", ""))).strip().lower()
        version = str(pkg.get("version", "")).strip()
        if name and name != "smart-autosorter" and version.startswith("0."):
            locked_zero_x.add(name)

    missing_exclusions = sorted(locked_zero_x - set(excluded))
    assert not missing_exclusions, (
        f"0.x packages in uv.lock missing from dependabot.yml exclude-patterns: {missing_exclusions}"
    )

    gitignore_lines = {
        line.strip()
        for line in Path(".gitignore").read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.strip().startswith("#")
    }
    assert "offline_bundle/*" in gitignore_lines
    assert "!offline_bundle/requirements.txt" not in gitignore_lines
    assert not Path("offline_bundle/requirements.txt").exists()


def test_ci_workflow_triggers_and_changes_path_filter_job():
    """Verify ci.yml triggers on push to main and defines a fast stdlib-only changes path-filter job."""
    workflow = _load_ci_workflow()
    triggers = workflow.get("on") or workflow.get(True) or {}
    push_trigger = triggers.get("push") or {}
    assert push_trigger.get("branches") == ["main"], (
        "ci.yml must trigger on push to main (push + PR + merge_group + workflow_dispatch)"
    )
    pr_trigger = triggers.get("pull_request") or {}
    assert pr_trigger.get("types") == ["opened", "synchronize", "reopened", "closed"]
    assert pr_trigger.get("branches") == ["main"]
    assert (triggers.get("merge_group") or {}).get("branches") == ["main"]
    assert "workflow_dispatch" in triggers

    jobs = workflow.get("jobs", {})
    assert "changes" in jobs, "Missing 'changes' path-filter job in ci.yml"
    changes_job = jobs["changes"]
    assert changes_job.get("if") == "github.event.action != 'closed'"
    assert changes_job.get("runs-on") == "ubuntu-latest"
    assert changes_job.get("permissions") == {"contents": "read"}
    assert changes_job.get("timeout-minutes") == 5
    steps = changes_job.get("steps") or []
    assert not any(
        s.get("uses") == "./.github/actions/setup-python-uv" for s in steps
    ), "changes job must stay stdlib-only without uv sync"
    checkout_step = next(
        (s for s in steps if s.get("uses", "").startswith("actions/checkout@")),
        None,
    )
    assert checkout_step is not None, "changes job must checkout repository"
    checkout_with = checkout_step.get("with") or {}
    assert checkout_with.get("fetch-depth") == 0
    assert checkout_with.get("persist-credentials") is False
    detect_step = next(
        (s for s in steps if "scripts/detect_ci_changes.py" in s.get("run", "")),
        None,
    )
    assert detect_step is not None, (
        "changes job must invoke scripts/detect_ci_changes.py"
    )
    detect_env = detect_step.get("env") or {}
    assert detect_env.get("EVENT_NAME") == "${{ github.event_name }}"
    assert detect_env.get("BASE_SHA") == "${{ github.event.pull_request.base.sha }}"
    assert detect_env.get("BEFORE_SHA") == "${{ github.event.before }}"
    assert (
        detect_env.get("HEAD_SHA")
        == "${{ github.event.pull_request.head.sha || github.sha }}"
    )
    outputs = changes_job.get("outputs") or {}
    for key in (
        "code",
        "tests",
        "ml_or_packaging",
        "cli",
        "readme",
        "run_tests",
        "run_heavy",
        "run_offline",
        "run_lite",
        "run_readme_lint",
    ):
        assert key in outputs, f"changes job missing output {key!r}"


def test_readme_ci_badge_scoped_to_pull_request_when_push_trigger_omitted():
    """Verify README CI badge filters by event=pull_request when ci.yml omits a push trigger."""
    from html.parser import HTMLParser
    from urllib.parse import parse_qs, urlsplit

    workflow = _load_ci_workflow()
    triggers = workflow.get("on") or workflow.get(True) or {}

    readme_text = Path("README.md").read_text(encoding="utf-8")

    class _BadgeParser(HTMLParser):
        def __init__(self) -> None:
            super().__init__()
            self._current_href: str | None = None
            self.ci_badges: list[tuple[str | None, str]] = []

        def handle_starttag(
            self, tag: str, attrs: list[tuple[str, str | None]]
        ) -> None:
            attr_map = dict(attrs)
            if tag == "a":
                self._current_href = attr_map.get("href")
            elif tag == "img":
                src = attr_map.get("src") or ""
                if "actions/workflows/ci.yml/badge.svg" in src:
                    self.ci_badges.append((self._current_href, src))

        def handle_endtag(self, tag: str) -> None:
            if tag == "a":
                self._current_href = None

    parser = _BadgeParser()
    parser.feed(readme_text)

    assert len(parser.ci_badges) == 1, (
        f"Expected exactly one CI workflow badge in README.md, found: {parser.ci_badges}"
    )
    href, src = parser.ci_badges[0]
    assert href == "https://github.com/fderuiter/sortify/actions/workflows/ci.yml", (
        f"README CI badge link target must point to ci.yml workflow, got {href!r}"
    )

    parsed_src = urlsplit(src)
    base_url = f"{parsed_src.scheme}://{parsed_src.netloc}{parsed_src.path}"
    assert (
        base_url
        == "https://github.com/fderuiter/sortify/actions/workflows/ci.yml/badge.svg"
    )

    if "push" not in triggers:
        query_params = parse_qs(parsed_src.query)
        assert query_params.get("event") == ["pull_request"], (
            "README CI badge src must include event=pull_request when ci.yml omits a push trigger "
            f"(got {src!r})"
        )


def test_static_checks_validates_docs_without_artifact_upload_or_doc_deploy():
    """Verify static-checks validates docs under read-only permissions and ci.yml removes doc-deploy."""
    raw_ci = Path(".github/workflows/ci.yml").read_text(encoding="utf-8")
    workflow = _load_ci_workflow()
    jobs = workflow.get("jobs", {})
    assert "static-checks" in jobs, "Missing 'static-checks' job in ci.yml"
    assert "doc-deploy" not in jobs, (
        "Legacy 'doc-deploy' job must be removed from ci.yml in favor of docs.yml"
    )
    assert "refs/heads/gh-pages" not in raw_ci, (
        "ci.yml must not push commits to refs/heads/gh-pages"
    )

    for job_name, job_cfg in jobs.items():
        perms = job_cfg.get("permissions") or {}
        assert perms.get("contents") != "write", (
            f"ci.yml job {job_name!r} must not request contents: write"
        )

    job = jobs["static-checks"]
    assert job.get("permissions") == {
        "contents": "read",
        "pull-requests": "read",
    }

    steps = job.get("steps", [])
    checkout_step = next(
        (s for s in steps if "actions/checkout@" in s.get("uses", "")), None
    )
    assert checkout_step is not None, "Missing actions/checkout step in static-checks"
    assert (checkout_step.get("with") or {}).get("persist-credentials") is False
    assert (checkout_step.get("with") or {}).get("fetch-depth") == 0

    profile_step = next((s for s in steps if s.get("id") == "docs-profile"), None)
    assert profile_step is not None, "Missing docs-profile step in static-checks"
    profile_run = profile_step.get("run", "")
    assert 'SYNC_ARGS="--group dev"' in profile_run
    assert 'SYNC_ARGS="--group dev --group docs"' in profile_run
    assert 'CACHE_SUFFIX="dev"' in profile_run
    assert 'CACHE_SUFFIX="dev-docs"' in profile_run

    setup_step = next(
        (s for s in steps if s.get("uses") == "./.github/actions/setup-python-uv"),
        None,
    )
    assert setup_step is not None, "Missing setup-python-uv step in static-checks"
    assert steps.index(profile_step) < steps.index(setup_step)
    setup_with = setup_step.get("with") or {}
    assert (
        setup_with.get("cache-suffix")
        == "${{ steps.docs-profile.outputs.cache_suffix }}"
    )
    assert setup_with.get("sync-args") == "${{ steps.docs-profile.outputs.sync_args }}"
    assert not any("uv sync" in s.get("run", "") for s in steps)

    assert not any("actions/setup-node@" in s.get("uses", "") for s in steps), (
        "Dead actions/setup-node step must be removed from static-checks"
    )
    assert not any("@mermaid-js/mermaid-cli" in s.get("run", "") for s in steps), (
        "Dead @mermaid-js/mermaid-cli installation must be removed from static-checks"
    )
    assert not any("diagram_toolchain.py" in s.get("run", "") for s in steps), (
        "Duplicate standalone diagram_toolchain.py verify step must be removed from static-checks"
    )

    compile_step = next(
        (s for s in steps if "scripts/generate_docs.py --check" in s.get("run", "")),
        None,
    )
    assert compile_step is not None, (
        "Missing 'scripts/generate_docs.py --check' step in static-checks"
    )
    assert compile_step.get("name") == "Validate Documentation and Integrity"
    assert "if" not in compile_step, (
        "Documentation compilation and validation must run on PRs as well as main"
    )

    assert not any(
        (s.get("with") or {}).get("name") == "docs-site"
        or s.get("name") == "Upload Documentation Site Artifact"
        for s in steps
    ), "Upload Documentation Site Artifact must be removed from ci.yml static-checks"

    assert steps.index(setup_step) < steps.index(compile_step), (
        "uv sync must run before doc validation"
    )


def test_docs_workflow_triggers_build_and_oidc_pages_deployment():
    """Verify docs.yml triggers on main pushes and workflow_dispatch, builds in read-only build-docs, and deploys via OIDC in deploy-docs."""
    docs_path = Path(".github/workflows/docs.yml")
    raw_docs = docs_path.read_text(encoding="utf-8")
    workflow = _load_docs_workflow()

    triggers = workflow.get("on") or workflow.get(True) or {}
    assert "workflow_dispatch" in triggers, (
        "docs.yml must support workflow_dispatch for post-merge auto-merge orchestration"
    )
    push_cfg = triggers.get("push") or {}
    assert push_cfg.get("branches") == ["main"], (
        "docs.yml push trigger must target branches: ['main']"
    )
    push_paths = set(push_cfg.get("paths") or [])
    for required_filter in (
        ".github/actions/setup-python-uv/**",
        ".github/workflows/docs.yml",
        "docs/**",
        "mkdocs.yml",
        "*.md",
        "app/**",
        "scripts/**",
        "sandbox_cli.py",
        "network_rules.json",
        "pyproject.toml",
        "uv.lock",
    ):
        assert required_filter in push_paths, (
            f"docs.yml push.paths missing documentation/source input filter {required_filter!r}"
        )

    assert workflow.get("permissions") == {}
    assert "concurrency" not in workflow, (
        "docs.yml must remove workflow-level concurrency so build-docs cancels superseded builds without aborting deploy-docs"
    )

    jobs = workflow.get("jobs") or {}
    assert set(jobs) == {"build-docs", "deploy-docs"}

    # 1. Verify read-only build-docs job
    build_job = jobs["build-docs"]
    assert build_job.get("timeout-minutes") == 15
    assert build_job.get("permissions") == {"contents": "read"}
    assert build_job.get("concurrency") == {
        "group": "docs-${{ github.ref }}",
        "cancel-in-progress": True,
    }
    assert not _needs_set(build_job)

    build_steps = build_job.get("steps") or []
    checkout_step = next(
        (s for s in build_steps if "actions/checkout@" in s.get("uses", "")), None
    )
    assert checkout_step is not None, "Missing actions/checkout step in build-docs"
    assert (checkout_step.get("with") or {}).get("persist-credentials") is False

    setup_steps = [
        s for s in build_steps if s.get("uses") == "./.github/actions/setup-python-uv"
    ]
    assert len(setup_steps) == 1, (
        "build-docs must invoke ./.github/actions/setup-python-uv exactly once"
    )
    sync_step = setup_steps[0]
    assert (sync_step.get("with") or {}).get("sync-args") == "--no-dev --group docs"
    assert not any("uv sync" in s.get("run", "") for s in build_steps), (
        "build-docs must delegate uv sync to ./.github/actions/setup-python-uv"
    )

    build_step = next(
        (
            s
            for s in build_steps
            if "scripts/generate_docs.py --check --local-only --build"
            in s.get("run", "")
        ),
        None,
    )
    assert build_step is not None, (
        "build-docs must run 'scripts/generate_docs.py --check --local-only --build'"
    )
    assert (
        "uv run --no-sync python scripts/generate_docs.py --check --local-only --build"
        in build_step.get("run", "")
    ), "build-docs must pass --no-sync to uv run so dev packages are not reinstalled"

    upload_step = next(
        (
            s
            for s in build_steps
            if _is_pinned_action(s.get("uses"), "actions/upload-pages-artifact")
        ),
        None,
    )
    assert upload_step is not None, (
        "build-docs must upload Pages artifact via actions/upload-pages-artifact@<40-hex-sha>"
    )
    assert upload_step.get("if") == "github.ref == 'refs/heads/main'", (
        "Upload Pages Artifact must only run on refs/heads/main"
    )
    upload_path = str((upload_step.get("with") or {}).get("path", "")).rstrip("/")
    assert upload_path == "site", (
        f"Expected upload-pages-artifact path 'site/', got {upload_path!r}"
    )
    assert (
        build_steps.index(checkout_step)
        < build_steps.index(sync_step)
        < build_steps.index(build_step)
        < build_steps.index(upload_step)
    )

    # 2. Verify isolated OIDC deploy-docs job
    deploy_job = jobs["deploy-docs"]
    assert _needs_set(deploy_job) == {"build-docs"}
    assert deploy_job.get("if") == "github.ref == 'refs/heads/main'"
    assert deploy_job.get("timeout-minutes") == 15
    assert deploy_job.get("concurrency") == {
        "group": "pages-deploy",
        "cancel-in-progress": False,
    }
    assert deploy_job.get("permissions") == {
        "contents": "read",
        "pages": "write",
        "id-token": "write",
    }

    env_cfg = deploy_job.get("environment")
    if isinstance(env_cfg, dict):
        assert env_cfg.get("name") == "github-pages"
        assert env_cfg.get("url") == "${{ steps.deployment.outputs.page_url }}"
    else:
        assert env_cfg == "github-pages"

    deploy_steps = deploy_job.get("steps") or []
    forbidden_uses = (
        "actions/checkout",
        "astral-sh/setup-uv",
        "actions/setup-python",
        "actions/setup-node",
        "./.github/actions/setup-python-uv",
    )
    for step in deploy_steps:
        uses = step.get("uses", "")
        run_cmd = step.get("run", "")
        assert not any(action in uses for action in forbidden_uses), (
            f"deploy-docs must not check out code or install build toolchains, found {uses!r}"
        )
        assert not run_cmd.strip(), (
            f"deploy-docs must not execute shell build commands, found {run_cmd!r}"
        )

    deploy_step = next(
        (
            s
            for s in deploy_steps
            if _is_pinned_action(s.get("uses"), "actions/deploy-pages")
        ),
        None,
    )
    assert deploy_step is not None, (
        "deploy-docs must publish via actions/deploy-pages@<40-hex-sha>"
    )
    if isinstance(env_cfg, dict) and "steps.deployment.outputs.page_url" in str(
        env_cfg.get("url", "")
    ):
        assert deploy_step.get("id") == "deployment"

    assert "contents: write" not in raw_docs
    assert "gh-pages" not in raw_docs


def _find_git_bash() -> str:
    if sys.platform == "win32":
        git_exe = shutil.which("git")
        if git_exe:
            git_root = Path(git_exe).resolve().parent.parent
            for candidate in (
                git_root / "bin" / "bash.exe",
                git_root / "usr" / "bin" / "bash.exe",
            ):
                if candidate.is_file():
                    return str(candidate)
    bash_exe = shutil.which("bash")
    assert bash_exe is not None, "bash executable is required to test workflow scripts"
    return bash_exe


def _run_git(cwd: Path, *args: str) -> str:
    res = subprocess.run(
        ["git", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    )
    return res.stdout.strip()


PARALLEL_CI_JOBS = (
    "static-checks",
    "dependency-review",
    "build-and-test",
    "build-lite-executable",
    "heavy-tests",
    "verify-offline-bundle",
)


def _needs_set(job: dict) -> set[str]:
    needs = job.get("needs", [])
    if isinstance(needs, str):
        return {needs}
    return set(needs)


def _ubuntu_latest_allocations(jobs: dict[str, dict]) -> int:
    total = 0
    for job in jobs.values():
        runs_on = _effective_runs_on(job)
        matrix = (job.get("strategy") or {}).get("matrix") or {}
        if runs_on == "ubuntu-latest":
            multiplier = 1
            for key, values in matrix.items():
                if key not in ("include", "exclude") and isinstance(values, list):
                    multiplier *= len(values)
            total += multiplier
        elif runs_on == "${{ matrix.os }}":
            os_matrix = matrix.get("os", [])
            total += sum(1 for item in os_matrix if item == "ubuntu-latest")
    return total


def test_fast_stage_jobs_run_in_parallel_with_least_privilege():
    """Verify upstream CI jobs run in parallel after changes on ubuntu-latest with least privilege."""
    workflow = _load_ci_workflow()
    assert workflow.get("permissions") == {}

    jobs = workflow.get("jobs", {})
    assert jobs["changes"].get("permissions") == {"contents": "read"}
    assert jobs["dependency-review"].get("permissions") == {"contents": "read"}
    assert jobs["build-and-test"].get("permissions") == {"contents": "read"}
    assert jobs["coverage-gate"].get("permissions") == {"contents": "read"}
    assert jobs["build-lite-executable"].get("permissions") == {"contents": "read"}
    assert jobs["heavy-tests"].get("permissions") == {"contents": "read"}
    assert jobs["verify-offline-bundle"].get("permissions") == {"contents": "read"}
    assert jobs["required-ci"].get("permissions") == {}
    assert "security-and-audit" not in jobs, (
        "Legacy 'security-and-audit' job must be merged into 'static-checks'"
    )
    assert "type-check" not in jobs, (
        "Legacy 'type-check' job must be merged into 'static-checks'"
    )
    for job_name in PARALLEL_CI_JOBS:
        assert job_name in jobs, f"Missing parallel CI job {job_name!r} in ci.yml"
        assert _effective_runs_on(jobs[job_name]) == "ubuntu-latest"
        assert _needs_set(jobs[job_name]) == {"changes"}, (
            f"Parallel CI job {job_name!r} must depend only on 'changes'"
        )
    assert jobs["coverage-gate"].get("runs-on") == "ubuntu-latest"
    assert _needs_set(jobs["coverage-gate"]) == {"changes", "build-and-test"}

    steps = jobs["static-checks"].get("steps", [])
    assert sum(1 for s in steps if "actions/checkout@" in s.get("uses", "")) == 1
    setup_steps = [
        s for s in steps if s.get("uses") == "./.github/actions/setup-python-uv"
    ]
    assert len(setup_steps) == 1
    setup_with = setup_steps[0].get("with") or {}
    assert (
        setup_with.get("cache-suffix")
        == "${{ steps.docs-profile.outputs.cache_suffix }}"
    )
    assert setup_with.get("sync-args") == "${{ steps.docs-profile.outputs.sync_args }}"
    assert sum(s.get("run", "").count("uv sync") for s in steps) == 0

    pr_read_jobs = [
        name
        for name, job in jobs.items()
        if (job.get("permissions") or {}).get("pull-requests") == "read"
    ]
    assert pr_read_jobs == ["static-checks"], (
        f"Only 'static-checks' should request pull-requests: read, got {pr_read_jobs}"
    )


@pytest.mark.parametrize(
    ("job_name", "expected_if"),
    [
        ("static-checks", None),
        ("dependency-review", "github.event_name == 'pull_request'"),
        ("build-and-test", "needs.changes.outputs.run_tests == 'true'"),
        ("build-lite-executable", "needs.changes.outputs.run_lite == 'true'"),
        ("heavy-tests", "needs.changes.outputs.run_heavy == 'true'"),
        ("verify-offline-bundle", "needs.changes.outputs.run_offline == 'true'"),
    ],
)
def test_upstream_ci_jobs_run_in_parallel_with_expected_change_gating(
    job_name: str, expected_if: str | None
):
    """Verify upstream CI jobs fan out in parallel from changes with explicit path-based gating."""
    workflow = _load_ci_workflow()
    jobs = workflow.get("jobs", {})
    assert job_name in jobs, f"Missing {job_name!r} job in ci.yml"

    job = jobs[job_name]
    assert _needs_set(job) == {"changes"}, (
        f"{job_name!r} must depend only on 'changes' so upstream jobs fan out in parallel"
    )
    if expected_if is None:
        assert "if" not in job, (
            f"{job_name!r} must always run without an 'if' condition"
        )
    else:
        assert job.get("if") == expected_if, (
            f"{job_name!r} expected if={expected_if!r}, got {job.get('if')!r}"
        )


def test_required_ci_gate_depends_on_all_upstream_jobs_and_fails_closed():
    """Verify required-ci runs on ubuntu-latest, aggregates all upstream jobs, and fails closed."""
    workflow = _load_ci_workflow()
    jobs = workflow.get("jobs", {})
    assert "required-ci" in jobs, "Missing 'required-ci' job in ci.yml"

    job = jobs["required-ci"]
    assert job.get("name") == "Required CI"
    assert job.get("runs-on") == "ubuntu-latest"
    assert job.get("if") == "${{ always() && github.event.action != 'closed' }}"

    expected_upstream = set(PARALLEL_CI_JOBS) | {
        "changes",
        "coverage-gate",
        "cross-os-smoke",
    }
    assert _needs_set(job) == expected_upstream
    assert _ubuntu_latest_allocations(jobs) == 12
    assert [
        name for name, cfg in jobs.items() if _effective_runs_on(cfg) == "ubuntu-latest"
    ] == [
        "changes",
        "static-checks",
        "dependency-review",
        "build-and-test",
        "coverage-gate",
        "build-lite-executable",
        "heavy-tests",
        "verify-offline-bundle",
        "required-ci",
    ]

    steps = job.get("steps", [])
    gate_step = next(
        (s for s in steps if "actions/github-script@" in s.get("uses", "")), None
    )
    assert gate_step is not None, (
        "Missing actions/github-script gate step in required-ci"
    )

    step_env = gate_step.get("env") or {}
    assert step_env.get("EVENT_NAME") == "${{ github.event_name }}"
    assert step_env.get("NEEDS_RESULTS_JSON") == "${{ toJson(needs) }}"
    assert (
        step_env.get("CHANGES_OUTPUTS_JSON") == "${{ toJson(needs.changes.outputs) }}"
    )
    script = (gate_step.get("with") or {}).get("script", "")
    assert "${{" not in script
    assert "process.env.EVENT_NAME" in script
    assert "process.env.NEEDS_RESULTS_JSON" in script
    assert "process.env.CHANGES_OUTPUTS_JSON" in script
    assert "result === 'skipped'" in script
    assert "changesOutputs[gateFlag] === 'false'" in script
    assert "core.setFailed(" in script


def test_heavy_tests_runs_single_uv_sync_with_ml_extra():
    """Verify heavy-tests runs uv sync once with --extra ml during dependency installation."""
    pyproject = tomllib.loads(Path("pyproject.toml").read_text(encoding="utf-8"))
    optional_deps = pyproject.get("project", {}).get("optional-dependencies", {})
    assert "ml" in optional_deps and optional_deps["ml"], (
        "pyproject.toml must define non-empty [project.optional-dependencies].ml"
    )

    workflow = _load_ci_workflow()
    jobs = workflow.get("jobs", {})
    assert "heavy-tests" in jobs, "Missing 'heavy-tests' job in ci.yml"
    assert (
        jobs["heavy-tests"].get("uses")
        == "./.github/workflows/reusable-heavy-tests.yml"
    )
    assert "steps" not in jobs["heavy-tests"]

    steps = _resolve_job_steps(jobs["heavy-tests"])
    setup_steps = [
        s for s in steps if s.get("uses") == "./.github/actions/setup-python-uv"
    ]
    assert len(setup_steps) == 1, (
        f"heavy-tests must invoke ./.github/actions/setup-python-uv exactly once, found {len(setup_steps)}"
    )
    assert not any("uv sync" in s.get("run", "") for s in steps), (
        "heavy-tests must delegate uv sync to ./.github/actions/setup-python-uv"
    )

    install_step = setup_steps[0]
    assert (install_step.get("with") or {}).get("sync-args") == "--group dev --extra ml"

    test_step = next(
        (s for s in steps if s.get("name") == "Heavy ML and Integration Tests"), None
    )
    assert test_step is not None, "Missing 'Heavy ML and Integration Tests' step"
    assert "uv sync" not in test_step.get("run", "")
    assert 'python scripts/run_pytest_with_failure_dump.py -m "slow"' in test_step.get(
        "run", ""
    )
    assert "--ignore=tests/test_visual_snapshots.py" in test_step.get("run", "")
    assert steps.index(install_step) < steps.index(test_step)


def test_no_ci_job_executes_duplicate_uv_sync():
    """Verify no job in ci.yml executes uv sync more than once."""
    workflow = _load_ci_workflow()
    for job_name, job in workflow.get("jobs", {}).items():
        sync_count = sum(
            step.get("run", "").count("uv sync")
            + int(
                step.get("uses") == "./.github/actions/setup-python-uv"
                and bool(str((step.get("with") or {}).get("sync-args", "")).strip())
            )
            for step in _resolve_job_steps(job)
        )
        assert sync_count <= 1, (
            f"Job {job_name!r} runs 'uv sync' {sync_count} times; expected at most once"
        )


def test_verify_offline_bundle_frozen_and_ml_verification():
    """Verify verify-offline-bundle validates uv.lock export, builds bundle from uv.lock, checks git diff, and tests ML imports."""
    workflow = _load_ci_workflow()
    jobs = workflow.get("jobs", {})
    assert "verify-offline-bundle" in jobs
    assert "verify-offline-bundle" in _needs_set(jobs["required-ci"])
    assert (
        jobs["verify-offline-bundle"].get("uses")
        == "./.github/workflows/reusable-verify-offline-bundle.yml"
    )
    assert "steps" not in jobs["verify-offline-bundle"]

    steps = _resolve_job_steps(jobs["verify-offline-bundle"])
    run_scripts = "\n".join(s.get("run", "") for s in steps)

    verify_step = next(
        s for s in steps if s.get("name") == "Verify Offline Manifest Matches Lockfile"
    )
    assert (
        verify_step.get("run", "").strip()
        == "uv run --no-project python scripts/prepare_offline.py --cpu --verify-lockfile"
    )
    prepare_step = next(s for s in steps if s.get("name") == "Prepare Offline Bundle")
    assert (
        prepare_step.get("run", "").strip()
        == "uv run --frozen --no-dev python scripts/prepare_offline.py --cpu --accept-ai-consent"
    )
    install_step = next(s for s in steps if s.get("name") == "Install Offline Bundle")
    assert (
        'uv run --no-project python "$GITHUB_WORKSPACE"/scripts/install_offline.py offline-install'
        in install_step.get("run", "")
    )
    assert "scripts/prepare_offline.py --cpu --frozen" not in run_scripts
    assert "git diff --exit-code" in run_scripts
    assert "RUNNER_TEMP" in run_scripts
    assert "scripts/install_offline.py offline-install" in run_scripts
    assert ".venv/bin/smart-autosorter" in run_scripts
    assert "is_relative_to(" in run_scripts
    for mod in ("torch", "easyocr", "onnxruntime", "transformers", "llama_cpp"):
        assert mod in run_scripts, f"Missing '{mod}' import in verify-offline-bundle"
    assert "is_ml_available()" in run_scripts
    assert "torch.cuda.is_available()" in run_scripts


def test_type_check_job_installs_all_groups_emits_annotations_and_enforces_ratchet():
    """Verify consolidated static-checks installs dev and conditional docs groups, emits GitHub annotations, and enforces multi-platform check_ty_warnings.py."""
    from scripts.check_ty_warnings import PLATFORMS

    workflow = _load_ci_workflow()
    jobs = workflow.get("jobs", {})
    assert "type-check" not in jobs, (
        "type-check must be consolidated into static-checks"
    )
    assert "static-checks" in jobs, "Missing 'static-checks' job in ci.yml"

    job = jobs["static-checks"]
    assert job.get("name") == "Static Checks"
    steps = job.get("steps", [])

    profile_step = next((s for s in steps if s.get("id") == "docs-profile"), None)
    assert profile_step is not None, "Missing docs-profile step in static-checks"
    profile_run = profile_step.get("run", "")
    assert 'SYNC_ARGS="--group dev"' in profile_run
    assert 'SYNC_ARGS="--group dev --group docs"' in profile_run

    setup_step = next(
        (s for s in steps if s.get("uses") == "./.github/actions/setup-python-uv"),
        None,
    )
    assert setup_step is not None, "Missing setup-python-uv step in static-checks"
    setup_with = setup_step.get("with") or {}
    assert (
        setup_with.get("cache-suffix")
        == "${{ steps.docs-profile.outputs.cache_suffix }}"
    )
    assert setup_with.get("sync-args") == "${{ steps.docs-profile.outputs.sync_args }}"
    assert not any("uv sync" in s.get("run", "") for s in steps)

    ratchet_step = next(
        (s for s in steps if "scripts/check_ty_warnings.py" in s.get("run", "")),
        None,
    )
    assert ratchet_step is not None, (
        "Missing 'scripts/check_ty_warnings.py' step in static-checks"
    )
    assert "--github-annotations" in ratchet_step.get("run", "")
    assert set(PLATFORMS) == {"linux", "darwin", "win32"}
    assert (
        steps.index(profile_step) < steps.index(setup_step) < steps.index(ratchet_step)
    )


def test_pre_commit_ty_check_triggers_on_app_scripts_pyproject_and_lockfile():
    """Verify ty-check in .pre-commit-config.yaml runs the warning ratchet and triggers on app, scripts, pyproject.toml, and uv.lock."""
    import re

    config = yaml.safe_load(Path(".pre-commit-config.yaml").read_text(encoding="utf-8"))
    local_repo = next(r for r in config.get("repos", []) if r.get("repo") == "local")
    ty_hook = next(h for h in local_repo.get("hooks", []) if h.get("id") == "ty-check")

    assert "scripts/check_ty_warnings.py" in ty_hook.get("entry", "")
    assert "uv run --no-sync " in ty_hook.get("entry", "")
    assert ty_hook.get("pass_filenames") is True
    assert not ty_hook.get("always_run")
    assert ty_hook.get("require_serial") is True

    ty_del_hook = next(
        h for h in local_repo.get("hooks", []) if h.get("id") == "ty-check-deletions"
    )
    assert "--from-pre-commit --deleted-only" in ty_del_hook.get("entry", "")
    assert ty_del_hook.get("always_run") is True
    assert ty_del_hook.get("pass_filenames") is False
    pattern = re.compile(ty_hook["files"])
    for expected_match in (
        "sandbox_cli.py",
        "app/main.py",
        "app/core/history.py",
        "scripts/build.py",
        "scripts/check_ty_warnings.py",
        "tests/conftest.py",
        "tests/ty_baseline.json",
        ".agents/skills/run-sortify/driver.py",
        "pyproject.toml",
        "uv.lock",
    ):
        assert pattern.search(expected_match), (
            f"Expected ty-check files regex {ty_hook['files']!r} to match {expected_match!r}"
        )


def _validate_gitleaks_config(gitleaks_cfg: dict) -> None:
    """Fail closed if .gitleaks.toml drops default rule inheritance or adds blanket exclusions."""
    import re

    extend = gitleaks_cfg.get("extend")
    assert isinstance(extend, dict), "Missing [extend] table in .gitleaks.toml"
    assert extend.get("useDefault") is True, (
        ".gitleaks.toml must set [extend] useDefault = true to load built-in rules"
    )
    assert not extend.get("disabledRules"), (
        f".gitleaks.toml must not disable built-in rules globally: {extend.get('disabledRules')!r}"
    )

    global_allowlist = gitleaks_cfg.get("allowlist")
    assert isinstance(global_allowlist, dict), (
        "Missing top-level [allowlist] table in .gitleaks.toml"
    )
    for forbidden_global_key in ("commits", "regexes", "stopwords"):
        assert not global_allowlist.get(forbidden_global_key), (
            f"Top-level [allowlist] must not set global {forbidden_global_key!r}"
        )

    global_path_patterns = [re.compile(p) for p in global_allowlist.get("paths", [])]
    assert global_path_patterns, (
        "Top-level [allowlist] must define cache/artifact paths"
    )

    for ignored_path in (
        ".venv/pyvenv.cfg",
        "venv/bin/activate",
        "tests/__pycache__/test_ci_workflow.cpython-312.pyc",
        ".pytest_cache/v/cache/nodeids",
        ".ruff_cache/0.17.5/cache",
        ".cache/sortify-hooks/secret_scan_cache.json",
        ".coverage",
        "coverage.json",
        "coverage.xml",
        "htmlcov/index.html",
        "build/lib/app/main.py",
        "dist/smart-autosorter/smart-autosorter",
        "site/index.html",
        "smart_autosorter.egg-info/PKG-INFO",
    ):
        assert any(p.search(ignored_path) for p in global_path_patterns), (
            f"Expected .gitleaks.toml [allowlist].paths to ignore {ignored_path!r}"
        )

    for enforced_path in (
        "app/main.py",
        "app/config.py",
        "app/core/crypto.py",
        "app/binaries/manifest.json",
        "scripts/build.py",
        "scripts/prompt_manifest.py",
        ".github/workflows/ci.yml",
        ".github/workflows/maintenance.yml",
        "tests/test_notifications.py",
        "tests/test_key_audit_ledger.py",
        "tests/test_unified_lifecycle_telemetry.py",
        "tests/test_file_renamer.py",
        "tests/test_tui.py",
        "tests/test_validate_links.py",
    ):
        assert not any(p.search(enforced_path) for p in global_path_patterns), (
            f"Top-level [allowlist].paths must never exclude {enforced_path!r}"
        )

    rules = gitleaks_cfg.get("rules", [])
    assert isinstance(rules, list) and rules, (
        "Expected scoped [[rules]] allowlists in .gitleaks.toml"
    )
    synthetic_probes = (
        "sk_" + "live_ABCDEF1234567890abcdef1234",
        "gh" + "p_ABCDEF1234567890abcdef1234567890ABCD",
        "AK" + "IAIOSFODNN7ABCDEFG",
        "PROMPT_MANIFEST_" + 'PRIVATE_KEY = "' + ("a1b2c3d4e5f60718" * 4) + '"',
        "REMEDIATION_APP_" + 'PRIVATE_KEY = "-----BEGIN ' + 'PRIVATE KEY-----"',
    )
    for rule in rules:
        rule_id = rule.get("id")
        assert isinstance(rule_id, str) and rule_id, "Rule entry missing id"
        assert set(rule.keys()) <= {"id", "allowlists"}, (
            f"Rule {rule_id!r} must inherit default detection attributes without overriding {set(rule.keys()) - {'id', 'allowlists'}!r}"
        )
        allowlists = rule.get("allowlists", [])
        assert isinstance(allowlists, list) and allowlists, (
            f"Rule {rule_id!r} must define non-empty [[rules.allowlists]]"
        )
        for entry in allowlists:
            assert entry.get("condition") == "AND", (
                f"Rule {rule_id!r} allowlist {entry.get('description')!r} must set condition = 'AND'"
            )
            assert not entry.get("stopwords"), (
                f"Rule {rule_id!r} allowlist must not use broad stopwords"
            )
            paths = entry.get("paths", [])
            regexes = entry.get("regexes", [])
            assert paths and regexes, (
                f"Rule {rule_id!r} allowlist {entry.get('description')!r} must scope both paths and regexes"
            )
            compiled_paths = [re.compile(p) for p in paths]
            if any(p.search("app/binaries/manifest.json") for p in compiled_paths):
                commits = entry.get("commits", [])
                assert set(commits) == {
                    "c501b29b8b503622bcf81b4cfe39ff308397ad10",
                    "2174c81a7e883a0ca46bc0220d6bc18c1b5e5166",
                    "78525ca1bd270557938ec5c7e1e67de177fa3b38",
                }, (
                    "app/binaries/manifest.json allowlist must pin exact historical commit SHAs"
                )

            compiled_regexes = [re.compile(r) for r in regexes]
            for probe in synthetic_probes:
                assert not any(r.search(probe) for r in compiled_regexes), (
                    f"Rule {rule_id!r} regexes must not match fresh secret probe {probe!r}"
                )


def test_precommit_hooks_full_repo_readonly_parity():
    """Verify pre-commit hooks match CI full-repo read-only execution and trigger patterns."""
    import re
    import tomllib

    repo_root = Path(__file__).resolve().parent.parent
    precommit_cfg = yaml.safe_load(
        (repo_root / ".pre-commit-config.yaml").read_text(encoding="utf-8")
    )
    assert [r["repo"] for r in precommit_cfg["repos"]] == ["local"]
    local_repo = precommit_cfg["repos"][0]
    hooks = {h["id"]: h for h in local_repo["hooks"]}

    assert "gitleaks" not in hooks, (
        "Duplicate staged 'gitleaks' hook must be omitted in favor of unified 'gitleaks-dir'"
    )
    assert "gitleaks-dir" in hooks
    gitleaks_dir_hook = hooks["gitleaks-dir"]
    assert gitleaks_dir_hook.get("pass_filenames") is False, (
        "gitleaks-dir must set pass_filenames: false"
    )
    assert "scripts/run_secret_scan.py --mode working-tree" in gitleaks_dir_hook.get(
        "entry", ""
    )
    assert gitleaks_dir_hook.get("args") == ["--config", ".gitleaks.toml"]

    gitleaks_cfg = tomllib.loads(
        (repo_root / ".gitleaks.toml").read_text(encoding="utf-8")
    )
    _validate_gitleaks_config(gitleaks_cfg)

    for hook_id in (
        "validate-docs",
        "validate-diagram-artifacts",
        "validate-config-schema",
        "validate-ruleset",
        "verify-offline-lockfile",
        "audit-tui-catalog",
    ):
        assert hooks[hook_id].get("pass_filenames") is False, (
            f"{hook_id} must set pass_filenames: false"
        )

    assert (
        "uv run --no-sync python scripts/validate_ruleset.py --check"
        in hooks["validate-ruleset"]["entry"]
    )
    assert (
        "uv run --no-project python scripts/prepare_offline.py --cpu --verify-lockfile"
        in hooks["verify-offline-lockfile"]["entry"]
    )
    assert (
        "uv run --no-sync python -m app.ui.catalog --audit-only"
        in hooks["audit-tui-catalog"]["entry"]
    )

    for hook_id in (
        "validate-signatures",
        "validate-architecture",
    ):
        assert hooks[hook_id].get("pass_filenames", True) is True, (
            f"{hook_id} must enable pass_filenames"
        )
        assert hooks[hook_id].get("pass_filenames") is True, (
            f"{hook_id} must explicitly set pass_filenames: true"
        )

    assert hooks["deptry"].get("pass_filenames") is False, (
        "deptry must set pass_filenames: false"
    )

    assert "--check" in hooks["validate-config-schema"]["entry"]

    # Trigger regex coverage checks: validate-docs
    for doc_input in (
        "docs/guide.md",
        "docs/adr/0001-offline-first.md",
        "scripts/generate_docs.py",
        "app/main.py",
        "sandbox_cli.py",
        "network_rules.json",
        "app/config_schema.json",
        "pyproject.toml",
        "uv.lock",
        "mkdocs.yml",
        "README.md",
        "PRIVACY.md",
        "SECURITY.md",
        "AGENTS.md",
        "CONTRIBUTING.md",
        "CLAUDE.md",
        "CONTEXT.md",
        "CHANGELOG.md",
    ):
        assert re.search(hooks["validate-docs"]["files"], doc_input), (
            f"validate-docs files filter must match {doc_input!r}"
        )
    assert not re.search(hooks["validate-docs"]["files"], "tests/test_analyzer.py")

    # Trigger regex coverage checks: validate-diagram-artifacts
    import scripts.diagram_schema as diagram_schema

    core_arch_spec = diagram_schema.SYSTEM_DIAGRAM_SPECS["core_architecture"]
    modeled_core_paths = {
        f"{m.group(0).replace('.', '/')}.py"
        for node in core_arch_spec.nodes
        for m in re.finditer(r"\bapp\.core\.[A-Za-z0-9_]+\b", node.label)
    }
    disk_core_paths = {
        p.relative_to(repo_root).as_posix()
        for p in (repo_root / "app" / "core").glob("*.py")
    }
    assert "app/core/pipeline.py" in modeled_core_paths
    for diag_input in (
        *sorted(modeled_core_paths | disk_core_paths),
        "app/main.py",
        "app/ui/tui.py",
        "app/plugins/clinical_compliance/plugin.py",
        "scripts/diagram_schema.py",
        "scripts/diagram_toolchain.py",
        "docs/assets/diagrams/core_architecture.svg",
        "docs/architecture.md",
    ):
        assert re.search(hooks["validate-diagram-artifacts"]["files"], diag_input), (
            f"validate-diagram-artifacts files filter must match {diag_input!r}"
        )
    assert not re.search(
        hooks["validate-diagram-artifacts"]["files"], "tests/test_analyzer.py"
    )

    for path in (
        "app/config.py",
        "app/config_schema.json",
        "pyproject.toml",
        "uv.lock",
    ):
        assert re.search(hooks["validate-config-schema"]["files"], path)

    # Dynamically discover every test module invoking assert_svg_snapshot in tests/
    import ast

    from scripts.validate_signatures import discover_monitored_modules

    svg_snapshot_callers: set[str] = set()
    for test_py in sorted((repo_root / "tests").rglob("test_*.py")):
        src = test_py.read_text(encoding="utf-8")
        if "assert_svg_snapshot" not in src:
            continue
        tree = ast.parse(src, filename=str(test_py))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                fn_name = (
                    node.func.id
                    if isinstance(node.func, ast.Name)
                    else (
                        node.func.attr if isinstance(node.func, ast.Attribute) else ""
                    )
                )
                if fn_name == "assert_svg_snapshot":
                    svg_snapshot_callers.add(test_py.relative_to(repo_root).as_posix())
                    break

    assert "tests/test_visual_snapshots.py" in svg_snapshot_callers
    assert "tests/test_svg_snapshot_harness.py" in svg_snapshot_callers

    monitored_sig_paths = {
        str(m["source_rel"]) for m in discover_monitored_modules()
    } | {
        os.path.relpath(str(m["snapshot_path"]), repo_root).replace("\\", "/")
        for m in discover_monitored_modules()
    }

    for path in (
        *sorted(monitored_sig_paths),
        *sorted(svg_snapshot_callers),
        "app/main.py",
        "app/config.py",
        "app/cli/ledger_cli.py",
        "app/core/analyzer.py",
        "app/plugins/clinical_compliance/plugin.py",
        "app/ui/protocols.py",
        "sandbox_cli.py",
        "scripts/validate_signatures.py",
        "scripts/snapshot_utils.py",
        "tests/snapshots/api/core/orphan.json",
        "tests/test_visual_snapshots.py",
        "tests/test_svg_snapshot_harness.py",
        "pyproject.toml",
        "uv.lock",
    ):
        assert re.search(hooks["validate-signatures"]["files"], path), (
            f"validate-signatures files filter must match {path!r}"
        )

    for ignored_sig_path in (
        "tests/test_analyzer.py",
        "tests/test_component_catalog.py",
        "app/ui/tui.py",
    ):
        assert not re.search(hooks["validate-signatures"]["files"], ignored_sig_path)

    # Trigger regex coverage checks: validate-ruleset, verify-offline-lockfile & audit-tui-catalog
    for ruleset_path in (
        ".github/rulesets/main.json",
        "scripts/validate_ruleset.py",
    ):
        assert re.search(hooks["validate-ruleset"]["files"], ruleset_path), (
            f"validate-ruleset files filter must match {ruleset_path!r}"
        )
    for non_ruleset_path in ("README.md", "app/ui/tui.py", "tests/test_ci_workflow.py"):
        assert not re.search(hooks["validate-ruleset"]["files"], non_ruleset_path)

    for lock_path in (
        "pyproject.toml",
        "uv.lock",
        "scripts/prepare_offline.py",
        "scripts/offline_bundle_utils.py",
    ):
        assert re.search(hooks["verify-offline-lockfile"]["files"], lock_path), (
            f"verify-offline-lockfile files filter must match {lock_path!r}"
        )
    for non_lock_path in (
        "README.md",
        "app/ui/tui.py",
        "tests/test_analyzer.py",
        "offline_bundle/requirements.txt",
    ):
        assert not re.search(hooks["verify-offline-lockfile"]["files"], non_lock_path)

    for ui_path in (
        "app/ui/tui.py",
        "app/ui/catalog.py",
        "app/ui/modals/edit.py",
        "app/plugins/clinical_compliance/tui_views.py",
    ):
        assert re.search(hooks["audit-tui-catalog"]["files"], ui_path), (
            f"audit-tui-catalog files filter must match {ui_path!r}"
        )
    for non_ui_path in (
        "app/core/pipeline.py",
        "app/plugins/clinical_compliance/plugin.py",
        "pyproject.toml",
        "README.md",
        "tests/test_tui.py",
    ):
        assert not re.search(hooks["audit-tui-catalog"]["files"], non_ui_path), (
            f"audit-tui-catalog files filter must exclude non-UI path {non_ui_path!r}"
        )

    for path in (
        "app/main.py",
        "scripts/check_dependencies.py",
        "scripts/validate_architecture.py",
        "sandbox_cli.py",
        "pyproject.toml",
        "uv.lock",
    ):
        assert re.search(hooks["deptry"]["files"], path)

    assert not re.search(hooks["deptry"]["files"], "tests/test_analyzer.py")

    pyproject = tomllib.loads(Path("pyproject.toml").read_text(encoding="utf-8"))
    deptry_cfg = pyproject["tool"]["deptry"]
    assert "sandbox_cli" in deptry_cfg.get("known_first_party", [])
    assert "^scripts/" in deptry_cfg.get("extend_exclude", [])
    per_rule_ignores = deptry_cfg.get("per_rule_ignores", {})
    assert "DEP001" not in per_rule_ignores, (
        "[tool.deptry.per_rule_ignores] must not globally suppress DEP001"
    )
    assert "DEP004" not in per_rule_ignores, (
        "[tool.deptry.per_rule_ignores] must not globally suppress DEP004"
    )
    assert per_rule_ignores == {"DEP002": ["openai-whisper"]}

    from scripts.validate_architecture import (
        DIAGRAM_ASSETS_PREFIX,
        DIAGRAM_SCHEMA_PATH,
        FULL_SCAN_TRIGGER_PATHS,
        classify_cli_paths,
    )

    arch_hook = hooks["validate-architecture"]
    arch_files = arch_hook["files"]
    arch_exclude = arch_hook.get("exclude")
    assert arch_hook.get("pass_filenames") is True
    assert isinstance(arch_files, str)
    assert isinstance(arch_exclude, str)

    for path in (
        "app/config.py",
        "app/core/analyzer.py",
        "scripts/validate_architecture.py",
        "scripts/diagram_schema.py",
        "tests/test_ci_workflow.py",
        "tests/subdir/test_sample.py",
        "docs/assets/diagrams/core_architecture.svg",
        "pyproject.toml",
        "uv.lock",
    ):
        assert re.search(arch_files, path), (
            f"validate-architecture files filter must match {path!r}"
        )
        assert not re.search(arch_exclude, path), (
            f"validate-architecture exclude filter must not exclude {path!r}"
        )

    assert re.search(arch_exclude, "tests/conftest.py"), (
        "validate-architecture exclude filter must skip tests/conftest.py"
    )
    for non_matching_test_path in (
        "tests/ty_baseline.json",
        "tests/README.md",
        "tests/snapshots/api/core/orphan.json",
    ):
        assert not re.search(arch_files, non_matching_test_path), (
            f"validate-architecture files filter must ignore non-Python test file {non_matching_test_path!r}"
        )

    representative_validator_paths = (
        *sorted(FULL_SCAN_TRIGGER_PATHS),
        DIAGRAM_SCHEMA_PATH,
        f"{DIAGRAM_ASSETS_PREFIX}core_architecture.svg",
        "app/core/analyzer.py",
        "scripts/check_dependencies.py",
        "tests/test_ci_workflow.py",
        "tests/test_validate_architecture.py",
    )
    for path in representative_validator_paths:
        run_ast, _targets, run_diagrams, _specs, _check_core = classify_cli_paths(
            [path]
        )
        assert run_ast or run_diagrams, (
            f"classify_cli_paths() must accept representative path {path!r}"
        )
        assert re.search(arch_files, path), (
            f"validate-architecture files filter must cover classify_cli_paths() input {path!r}"
        )
        assert not re.search(arch_exclude, path), (
            f"validate-architecture exclude filter must not exclude classify_cli_paths() input {path!r}"
        )

    conftest_ast, _conftest_targets, conftest_diagrams, _conftest_specs, _ = (
        classify_cli_paths(["tests/conftest.py"])
    )
    assert not conftest_ast and not conftest_diagrams, (
        "classify_cli_paths() must skip tests/conftest.py to match pre-commit exclude"
    )

    workflow = _load_ci_workflow()
    static_steps = workflow["jobs"]["static-checks"]["steps"]
    cfg_step = next(
        s for s in static_steps if s.get("name") == "Validate Configuration Schema"
    )
    assert "scripts/validate_config.py --check" in cfg_step.get("run", "")
    build_steps = workflow["jobs"]["build-and-test"]["steps"]
    assert not any(
        "scripts/validate_config.py" in s.get("run", "") for s in build_steps
    ), "validate_config.py --check must run once in static-checks, not build-and-test"


_OFFLINE_CI_GATE_SPECS = (
    {
        "job": "static-checks",
        "step_name": "Secret Scanning Guardrails",
        "ci_needle": "gitleaks/gitleaks-action@",
        "hook_ids": ("gitleaks-dir",),
        "hook_needle": "scripts/run_secret_scan.py",
        "agents_needle": "scripts/run_secret_scan.py",
        "contributing_needle": "scripts/run_secret_scan.py",
    },
    {
        "job": "static-checks",
        "step_name": "Offline Secret Scanning Parity",
        "ci_needle": "scripts/run_secret_scan.py --mode working-tree --offline --config .gitleaks.toml",
        "hook_ids": ("gitleaks-dir",),
        "hook_needle": "scripts/run_secret_scan.py",
        "agents_needle": "scripts/run_secret_scan.py --mode working-tree --offline --config .gitleaks.toml",
        "contributing_needle": "scripts/run_secret_scan.py --mode working-tree --offline --config .gitleaks.toml",
    },
    {
        "job": "static-checks",
        "step_name": "Workflow Linting",
        "ci_needle": "raven-actions/actionlint@",
        "hook_ids": ("actionlint",),
        "hook_needle": "scripts/run_actionlint.py",
        "agents_needle": "scripts/run_actionlint.py",
        "contributing_needle": "scripts/run_actionlint.py",
    },
    {
        "job": "static-checks",
        "step_name": "Composite Action Linting Parity",
        "ci_needle": "scripts/run_actionlint.py --offline",
        "hook_ids": ("actionlint",),
        "hook_needle": "scripts/run_actionlint.py",
        "agents_needle": "scripts/run_actionlint.py",
        "contributing_needle": "scripts/run_actionlint.py",
    },
    {
        "job": "static-checks",
        "step_name": "Run Multi-Platform ty Guardrail",
        "ci_needle": "scripts/check_ty_warnings.py",
        "hook_ids": ("ty-check",),
        "hook_needle": "scripts/check_ty_warnings.py",
        "agents_needle": "scripts/check_ty_warnings.py",
        "contributing_needle": "scripts/check_ty_warnings.py",
    },
    {
        "job": "static-checks",
        "step_name": "Validate Main Branch Ruleset",
        "ci_needle": "scripts/validate_ruleset.py --check",
        "hook_ids": ("validate-ruleset",),
        "hook_needle": "scripts/validate_ruleset.py --check",
        "agents_needle": "scripts/validate_ruleset.py --check",
        "contributing_needle": "scripts/validate_ruleset.py --check",
    },
    {
        "job": "static-checks",
        "step_name": "Lint with Ruff",
        "ci_needle": "uv run ruff check",
        "hook_ids": ("ruff-check",),
        "hook_needle": "uv run --no-sync ruff check",
        "agents_needle": "uv run ruff check",
        "contributing_needle": "uv run ruff check",
    },
    {
        "job": "static-checks",
        "step_name": "Check Ruff Exception Ceilings",
        "ci_needle": "scripts/check_ruff_exception_ceilings.py",
        "hook_ids": ("ruff-exception-ceilings",),
        "hook_needle": "scripts/check_ruff_exception_ceilings.py",
        "agents_needle": "scripts/check_ruff_exception_ceilings.py",
        "contributing_needle": "scripts/check_ruff_exception_ceilings.py",
    },
    {
        "job": "static-checks",
        "step_name": "Format with Ruff",
        "ci_needle": "uv run ruff format --check",
        "hook_ids": ("ruff-format",),
        "hook_needle": "uv run --no-sync ruff format",
        "agents_needle": "uv run ruff format",
        "contributing_needle": "uv run ruff format",
    },
    {
        "job": "static-checks",
        "step_name": "Run Pre-Commit Hygiene Hooks",
        "ci_needle": "uv run pre-commit run",
        "hook_ids": (
            "check-added-large-files",
            "check-case-conflict",
            "check-json",
            "check-toml",
            "check-yaml",
            "check-merge-conflict",
            "debug-statements",
            "forbid-cache-files",
        ),
        "hook_needle": "check-added-large-files",
        "agents_needle": "uv run pre-commit run",
        "contributing_needle": "uv run pre-commit run",
    },
    {
        "job": "static-checks",
        "step_name": "Validate External Links",
        "ci_needle": "scripts/validate_links.py --local-only",
        "hook_ids": ("validate-links",),
        "hook_needle": "scripts/validate_links.py --local-only",
        "agents_needle": "scripts/validate_links.py --local-only",
        "contributing_needle": "scripts/validate_links.py --local-only",
    },
    {
        "job": "static-checks",
        "step_name": "Validate API and CLI Signatures",
        "ci_needle": "scripts/validate_signatures.py",
        "hook_ids": ("validate-signatures",),
        "hook_needle": "scripts/validate_signatures.py",
        "agents_needle": "scripts/validate_signatures.py",
        "contributing_needle": "scripts/validate_signatures.py",
    },
    {
        "job": "static-checks",
        "step_name": "Validate Architectural Guardrails",
        "ci_needle": "scripts/validate_architecture.py",
        "hook_ids": ("validate-architecture",),
        "hook_needle": "scripts/validate_architecture.py",
        "agents_needle": "scripts/validate_architecture.py",
        "contributing_needle": "scripts/validate_architecture.py",
    },
    {
        "job": "static-checks",
        "step_name": "Check dependency declarations",
        "ci_needle": "uv run python scripts/check_dependencies.py",
        "hook_ids": ("deptry",),
        "hook_needle": "uv run --no-sync python scripts/check_dependencies.py",
        "agents_needle": "uv run python scripts/check_dependencies.py",
        "contributing_needle": "uv run --no-sync python scripts/check_dependencies.py",
    },
    {
        "job": "static-checks",
        "step_name": "Validate Agent Prompts Manifest",
        "ci_needle": "scripts/prompt_manifest.py verify --strict",
        "hook_ids": ("validate-agent-prompts",),
        "hook_needle": "scripts/prompt_manifest.py verify --strict",
        "agents_needle": "scripts/prompt_manifest.py verify --strict",
        "contributing_needle": "scripts/prompt_manifest.py verify --strict",
    },
    {
        "job": "static-checks",
        "step_name": "Validate Configuration Schema",
        "ci_needle": "scripts/validate_config.py --check",
        "hook_ids": ("validate-config-schema",),
        "hook_needle": "scripts/validate_config.py --check",
        "agents_needle": "scripts/validate_config.py --check",
        "contributing_needle": "scripts/validate_config.py --check",
    },
    {
        "job": "static-checks",
        "step_name": "Validate Repository Metadata Manifest",
        "ci_needle": "scripts/validate_repo_metadata.py --check",
        "hook_ids": ("validate-repo-metadata",),
        "hook_needle": "scripts/validate_repo_metadata.py --check",
        "agents_needle": "scripts/validate_repo_metadata.py --check",
        "contributing_needle": "scripts/validate_repo_metadata.py --check",
    },
    {
        "job": "static-checks",
        "step_name": "Validate Lockfile and Dependabot Contracts",
        "ci_needle": "scripts/validate_lockfile_contracts.py --check",
        "hook_ids": ("validate-lockfile-contracts",),
        "hook_needle": "scripts/validate_lockfile_contracts.py --check",
        "agents_needle": "scripts/validate_lockfile_contracts.py --check",
        "contributing_needle": "scripts/validate_lockfile_contracts.py --check",
    },
    {
        "job": "static-checks",
        "step_name": "Validate Release Notes",
        "ci_needle": "scripts/validate_release_notes.py",
        "hook_ids": ("validate-release-notes",),
        "hook_needle": "scripts/validate_release_notes.py",
        "agents_needle": "scripts/validate_release_notes.py",
        "contributing_needle": "scripts/validate_release_notes.py",
    },
    {
        "job": "static-checks",
        "step_name": "Audit TUI Component Catalog Accessibility",
        "ci_needle": "python -m app.ui.catalog --audit-only",
        "hook_ids": ("audit-tui-catalog",),
        "hook_needle": "python -m app.ui.catalog --audit-only",
        "agents_needle": "python -m app.ui.catalog --audit-only",
        "contributing_needle": "python -m app.ui.catalog --audit-only",
    },
    {
        "job": "static-checks",
        "step_name": "Validate Documentation and Integrity",
        "ci_needle": "scripts/generate_docs.py --check --local-only",
        "hook_ids": ("validate-docs", "validate-diagram-artifacts"),
        "hook_needle": "scripts/generate_docs.py --check",
        "agents_needle": "scripts/generate_docs.py --check --no-build --local-only",
        "contributing_needle": "scripts/generate_docs.py --check --no-build --local-only",
    },
    {
        "job": "static-checks",
        "step_name": "Run Editorial Anti-Slop and Asset Lint",
        "ci_needle": "scripts/lint_readme_editorial.py",
        "hook_ids": ("lint-readme-editorial",),
        "hook_needle": "scripts/lint_readme_editorial.py",
        "agents_needle": "scripts/lint_readme_editorial.py",
        "contributing_needle": "scripts/lint_readme_editorial.py",
    },
    {
        "job": "verify-offline-bundle",
        "step_name": "Verify Offline Manifest Matches Lockfile",
        "ci_needle": "scripts/prepare_offline.py --cpu --verify-lockfile",
        "hook_ids": ("verify-offline-lockfile",),
        "hook_needle": "scripts/prepare_offline.py --cpu --verify-lockfile",
        "agents_needle": "scripts/prepare_offline.py --cpu --verify-lockfile",
        "contributing_needle": "scripts/prepare_offline.py --cpu --verify-lockfile",
    },
)

_NON_OFFLINE_OR_SETUP_STEPS = frozenset(
    {
        ("static-checks", "Resolve dependency profile"),
        ("static-checks", "Set up Python and uv"),
        ("static-checks", "Run Dependency Audit"),
        ("static-checks", "Scope Secret Scan Commits"),
        ("static-checks", "Cache Gitleaks CLI"),
        ("static-checks", "Secret Scanning Guardrails (Scoped CLI)"),
        ("static-checks", "Verify Branch Freshness Against origin/main"),
        ("static-checks", "Lint Markdown Structure"),
        ("static-checks", "Validate README Links and Anchors (Lychee)"),
        ("static-checks", "Validate Executable Quick Start"),
    }
)


def _validate_offline_ci_gate_parity(
    workflow: dict,
    precommit_cfg: dict,
    agents_md: str,
    contributing_md: str,
) -> None:
    """Assert every offline CI static gate has a local pre-commit hook and AGENTS.md + CONTRIBUTING.md entries."""
    assert len(_OFFLINE_CI_GATE_SPECS) == 23
    local_repo = next(
        (r for r in precommit_cfg.get("repos", []) if r.get("repo") == "local"),
        None,
    )
    assert local_repo is not None, "Missing local repo in .pre-commit-config.yaml"
    hooks = {h["id"]: h for h in local_repo.get("hooks", [])}
    jobs = workflow.get("jobs", {})

    known_gate_keys = {(g["job"], g["step_name"]) for g in _OFFLINE_CI_GATE_SPECS}

    # Any new gate step added to static-checks must be registered
    for gated_job in ("static-checks",):
        for step in jobs.get(gated_job, {}).get("steps", []):
            uses = str(step.get("uses", ""))
            if uses.startswith("actions/checkout@"):
                continue
            step_name = str(step.get("name", ""))
            key = (gated_job, step_name)
            assert key in known_gate_keys or key in _NON_OFFLINE_OR_SETUP_STEPS, (
                f"Unmapped offline CI gate step {key!r}: add a local pre-commit hook "
                f"and document it in AGENTS.md and CONTRIBUTING.md"
            )

    for gate in _OFFLINE_CI_GATE_SPECS:
        job_name = str(gate["job"])
        step_name = str(gate["step_name"])
        steps = _resolve_job_steps(jobs.get(job_name, {}))
        step = next((s for s in steps if s.get("name") == step_name), None)
        assert step is not None, (
            f"Missing expected CI gate step {step_name!r} in job {job_name!r}"
        )
        step_payload = f"{step.get('uses', '')}\n{step.get('run', '')}"
        assert str(gate["ci_needle"]) in step_payload, (
            f"CI step {step_name!r} missing {gate['ci_needle']!r}"
        )

        hook_ids = gate["hook_ids"]
        assert isinstance(hook_ids, tuple)
        for hid in hook_ids:
            assert hid in hooks, (
                f"Offline CI gate {step_name!r} lacks hook {hid!r} in .pre-commit-config.yaml"
            )
        combined_entries = "\n".join(hooks[hid].get("entry", "") for hid in hook_ids)
        assert str(gate["hook_needle"]) in combined_entries, (
            f"Pre-commit hook(s) {hook_ids!r} for {step_name!r} missing {gate['hook_needle']!r}"
        )

        agents_needle = str(gate["agents_needle"])
        assert agents_needle in agents_md, (
            f"AGENTS.md omits offline CI gate command {agents_needle!r} for {step_name!r}"
        )
        contributing_needle = str(gate["contributing_needle"])
        assert contributing_needle in contributing_md, (
            f"CONTRIBUTING.md omits offline CI gate command {contributing_needle!r} for {step_name!r}"
        )


def test_offline_ci_gates_precommit_and_docs_parity():
    """Verify all 23 offline CI gates stay synchronized across ci.yml, .pre-commit-config.yaml, AGENTS.md, and CONTRIBUTING.md."""
    import copy

    repo_root = Path(__file__).resolve().parent.parent
    workflow = _load_ci_workflow()
    precommit_cfg = yaml.safe_load(
        (repo_root / ".pre-commit-config.yaml").read_text(encoding="utf-8")
    )
    agents_md = (repo_root / "AGENTS.md").read_text(encoding="utf-8")
    contributing_md = (repo_root / "CONTRIBUTING.md").read_text(encoding="utf-8")

    _validate_offline_ci_gate_parity(
        workflow, precommit_cfg, agents_md, contributing_md
    )

    # Fail closed if an offline hook is removed from .pre-commit-config.yaml
    for missing_hook_id in (
        "validate-ruleset",
        "verify-offline-lockfile",
        "audit-tui-catalog",
        "lint-readme-editorial",
    ):
        mutated_pc = copy.deepcopy(precommit_cfg)
        mutated_pc["repos"][0]["hooks"] = [
            h for h in mutated_pc["repos"][0]["hooks"] if h["id"] != missing_hook_id
        ]
        with pytest.raises(AssertionError, match="lacks hook"):
            _validate_offline_ci_gate_parity(
                workflow, mutated_pc, agents_md, contributing_md
            )

    # Fail closed if a new offline static-checks step is added to ci.yml without hook/doc parity
    mutated_wf = copy.deepcopy(workflow)
    mutated_wf["jobs"]["static-checks"]["steps"].append(
        {"name": "Validate New Guardrail", "run": "uv run python scripts/new_gate.py"}
    )
    with pytest.raises(AssertionError, match="Unmapped offline CI gate step"):
        _validate_offline_ci_gate_parity(
            mutated_wf, precommit_cfg, agents_md, contributing_md
        )

    # Fail closed if AGENTS.md or CONTRIBUTING.md drops a documented gate command
    for token in (
        "scripts/validate_ruleset.py --check",
        "scripts/prepare_offline.py --cpu --verify-lockfile",
        "python -m app.ui.catalog --audit-only",
        "scripts/check_ruff_exception_ceilings.py",
        "scripts/prompt_manifest.py verify --strict",
        "scripts/lint_readme_editorial.py",
    ):
        with pytest.raises(AssertionError, match="AGENTS.md omits"):
            _validate_offline_ci_gate_parity(
                workflow,
                precommit_cfg,
                agents_md.replace(token, ""),
                contributing_md,
            )
        with pytest.raises(AssertionError, match="CONTRIBUTING.md omits"):
            _validate_offline_ci_gate_parity(
                workflow,
                precommit_cfg,
                agents_md,
                contributing_md.replace(token, ""),
            )


def test_static_checks_runs_all_eight_precommit_hygiene_hooks_and_agents_md_parity():
    """Verify CI static-checks runs all eight hygiene hooks and AGENTS.md documents uv audit, hygiene hooks, and merge drivers."""
    expected_hygiene_hooks = (
        "check-added-large-files",
        "check-case-conflict",
        "check-json",
        "check-toml",
        "check-yaml",
        "check-merge-conflict",
        "debug-statements",
        "forbid-cache-files",
    )

    repo_root = Path(__file__).resolve().parent.parent
    workflow = _load_ci_workflow()
    precommit_cfg = yaml.safe_load(
        (repo_root / ".pre-commit-config.yaml").read_text(encoding="utf-8")
    )
    agents_md = (repo_root / "AGENTS.md").read_text(encoding="utf-8")

    local_repo = next(r for r in precommit_cfg["repos"] if r.get("repo") == "local")
    hook_ids = {h["id"] for h in local_repo["hooks"]}
    for hook_id in expected_hygiene_hooks:
        assert hook_id in hook_ids, (
            f"Missing hygiene hook {hook_id!r} in .pre-commit-config.yaml"
        )

    static_steps = workflow["jobs"]["static-checks"]["steps"]
    hygiene_step = next(
        (s for s in static_steps if s.get("name") == "Run Pre-Commit Hygiene Hooks"),
        None,
    )
    assert hygiene_step is not None, (
        "Missing 'Run Pre-Commit Hygiene Hooks' step in static-checks"
    )
    assert hygiene_step.get("continue-on-error") is not True
    hygiene_run = str(hygiene_step.get("run", ""))
    assert "uv run pre-commit run" in hygiene_run
    assert "--all-files" in hygiene_run
    assert "|| true" not in hygiene_run
    for hook_id in expected_hygiene_hooks:
        assert hook_id in hygiene_run, f"CI hygiene step omits hook {hook_id!r}"

    audit_step = next(
        (s for s in static_steps if s.get("name") == "Run Dependency Audit"),
        None,
    )
    assert audit_step is not None, (
        "Missing 'Run Dependency Audit' step in static-checks"
    )
    audit_cmd = str(audit_step.get("run", "")).strip()
    assert audit_cmd in agents_md, (
        f"AGENTS.md must document CI dependency audit command {audit_cmd!r}"
    )
    for hook_id in expected_hygiene_hooks:
        assert hook_id in agents_md, f"AGENTS.md must document hygiene hook {hook_id!r}"
    assert "snapshot-json" in agents_md and "snapshot-svg" in agents_md, (
        "AGENTS.md must document snapshot merge driver registration via scripts/install_git_hooks.py"
    )


def test_gitleaks_config_fails_closed_on_missing_extend_or_blanket_exclusions():
    """Verify _validate_gitleaks_config rejects dropped rule inheritance, disabled rules, and blanket exclusions, and docs/governance stay synced."""
    import copy
    import tomllib

    repo_root = Path(__file__).resolve().parent.parent
    base_cfg = tomllib.loads((repo_root / ".gitleaks.toml").read_text(encoding="utf-8"))
    _validate_gitleaks_config(base_cfg)

    # Dropping [extend] or setting useDefault = false must fail closed
    no_extend = copy.deepcopy(base_cfg)
    no_extend.pop("extend", None)
    with pytest.raises(AssertionError, match="extend"):
        _validate_gitleaks_config(no_extend)

    disabled_default = copy.deepcopy(base_cfg)
    disabled_default["extend"]["useDefault"] = False
    with pytest.raises(AssertionError, match="useDefault"):
        _validate_gitleaks_config(disabled_default)

    disabled_rule = copy.deepcopy(base_cfg)
    disabled_rule["extend"]["disabledRules"] = ["generic-api-key"]
    with pytest.raises(AssertionError, match="disable built-in rules"):
        _validate_gitleaks_config(disabled_rule)

    # Blanket directory or test-module exclusions in [allowlist].paths must fail closed
    for blanket_path in (
        "^app/",
        "^scripts/",
        "^tests/",
        "tests/test_notifications.py",
    ):
        blanket_cfg = copy.deepcopy(base_cfg)
        blanket_cfg["allowlist"]["paths"].append(blanket_path)
        with pytest.raises(AssertionError, match="must never exclude"):
            _validate_gitleaks_config(blanket_cfg)

    # Weakening [[rules.allowlists]] condition or adding unanchored prefix regexes must fail closed
    or_condition_cfg = copy.deepcopy(base_cfg)
    or_condition_cfg["rules"][0]["allowlists"][0]["condition"] = "OR"
    with pytest.raises(AssertionError, match="condition = 'AND'"):
        _validate_gitleaks_config(or_condition_cfg)

    broad_regex_cfg = copy.deepcopy(base_cfg)
    broad_regex_cfg["rules"][1]["allowlists"][0]["regexes"].append("sk_live_")
    with pytest.raises(AssertionError, match="must not match fresh secret probe"):
        _validate_gitleaks_config(broad_regex_cfg)

    # Contributor guide, agent guide, and protected-path governance stay synchronized
    agents_md = (repo_root / "AGENTS.md").read_text(encoding="utf-8")
    assert "gitleaks-dir" in agents_md
    assert ".gitleaks.toml" in agents_md

    contributing_md = (repo_root / "CONTRIBUTING.md").read_text(encoding="utf-8")
    assert "gitleaks-dir" in contributing_md
    assert ".gitleaks.toml" in contributing_md

    codeowners = (repo_root / ".github/CODEOWNERS").read_text(encoding="utf-8")
    assert ".gitleaks.toml @fderuiter" in codeowners

    auto_merge_doc = (repo_root / "docs/auto_merge_policy.md").read_text(
        encoding="utf-8"
    )
    assert "`.gitleaks.toml`" in auto_merge_doc


def test_ci_and_precommit_isolate_live_link_checks_and_retire_validate_imports():
    """Verify CI static-checks and pre-commit run local-only link checks and omit retired validate_imports."""
    workflow = _load_ci_workflow()
    static_steps = workflow["jobs"]["static-checks"]["steps"]
    static_runs = "\n".join(s.get("run", "") for s in static_steps)

    assert "scripts/validate_links.py --local-only" in static_runs
    assert "scripts/generate_docs.py --check --local-only" in static_runs
    assert "validate_imports.py" not in static_runs
    assert "scripts/check_dependencies.py" in static_runs
    assert not Path("scripts/validate_imports.py").exists()

    precommit_cfg = yaml.safe_load(
        Path(".pre-commit-config.yaml").read_text(encoding="utf-8")
    )
    local_repo = next(r for r in precommit_cfg["repos"] if r["repo"] == "local")
    hooks = {h["id"]: h for h in local_repo["hooks"]}

    assert "validate-imports" not in hooks
    assert "deptry" in hooks
    validate_docs_entry = hooks["validate-docs"]["entry"]
    assert "--check" in validate_docs_entry
    assert "--no-build" in validate_docs_entry
    assert "--local-only" in validate_docs_entry

    contributing = Path("CONTRIBUTING.md").read_text(encoding="utf-8")
    assert (
        "SKIP=no-commit-to-branch uv run --no-sync pre-commit run --all-files"
        in contributing
    )
    assert "scripts/generate_docs.py --check --no-build --local-only" in contributing

    pr_template = Path(".github/pull_request_template.md").read_text(encoding="utf-8")
    assert "scripts/generate_docs.py --check --no-build --local-only" in pr_template


def _eval_github_actions_expr(expr: str, context: dict[str, object]) -> object:
    """Evaluate a subset of GitHub Actions expressions (||, &&, ==, !=, (), literals, dotted lookups)."""
    import re

    token_re = re.compile(
        r"\s*(?:(\|\||&&|==|!=|\(|\))|'([^']*)'|([A-Za-z_][A-Za-z0-9_.]*))"
    )
    tokens: list[tuple[str, str]] = []
    pos = 0
    while pos < len(expr):
        if expr[pos].isspace():
            pos += 1
            continue
        match = token_re.match(expr, pos)
        if match is None:
            raise ValueError(f"Unsupported token in expression: {expr[pos:]!r}")
        op, string_lit, ident = match.groups()
        if op is not None:
            tokens.append(("OP", op))
        elif string_lit is not None:
            tokens.append(("STR", string_lit))
        elif ident is not None:
            tokens.append(("IDENT", ident))
        pos = match.end()

    index = 0

    def _peek() -> tuple[str, str] | None:
        return tokens[index] if index < len(tokens) else None

    def _consume() -> tuple[str, str]:
        nonlocal index
        tok = tokens[index]
        index += 1
        return tok

    def _resolve(dotted: str) -> object:
        current: object = context
        for part in dotted.split("."):
            if isinstance(current, dict) and part in current:
                current = current[part]
            else:
                return ""
        return current

    def _parse_or() -> object:
        left = _parse_and()
        while (tok := _peek()) is not None and tok == ("OP", "||"):
            _consume()
            right = _parse_and()
            left = left if bool(left) else right
        return left

    def _parse_and() -> object:
        left = _parse_eq()
        while (tok := _peek()) is not None and tok == ("OP", "&&"):
            _consume()
            right = _parse_eq()
            left = right if bool(left) else left
        return left

    def _parse_eq() -> object:
        left = _parse_primary()
        while (
            (tok := _peek()) is not None and tok[0] == "OP" and tok[1] in ("==", "!=")
        ):
            _, op = _consume()
            right = _parse_primary()
            left = (left == right) if op == "==" else (left != right)
        return left

    def _parse_primary() -> object:
        tok = _consume()
        kind, val = tok
        if kind == "STR":
            return val
        if kind == "IDENT":
            if val == "true":
                return True
            if val == "false":
                return False
            if val == "null":
                return None
            return _resolve(val)
        if kind == "OP" and val == "(":
            inner = _parse_or()
            closing = _consume()
            assert closing == ("OP", ")"), f"Expected ')', got {closing!r}"
            return inner
        raise ValueError(f"Unexpected token: {tok!r}")

    result = _parse_or()
    assert index == len(tokens), f"Unconsumed tokens: {tokens[index:]!r}"
    return result


def _eval_github_actions_value(template: str, context: dict[str, object]) -> object:
    """Evaluate a pure ${{ ... }} expression or interpolate expressions inside a string template."""
    import re

    stripped = template.strip()
    exact = re.fullmatch(r"\$\{\{\s*(.*?)\s*\}\}", stripped)
    if exact is not None:
        return _eval_github_actions_expr(exact.group(1), context)

    def _replace(match: re.Match[str]) -> str:
        val = _eval_github_actions_expr(match.group(1), context)
        return "" if val is None else str(val)

    return re.sub(r"\$\{\{\s*(.*?)\s*\}\}", _replace, template)


def test_ci_workflow_branch_concurrency_and_main_protection():
    """Verify ci.yml cancels superseded pull_request and push runs while keeping merge_group and workflow_dispatch non-cancellable."""
    workflow = _load_ci_workflow()
    concurrency = workflow.get("concurrency")
    assert isinstance(concurrency, dict), "Missing top-level concurrency in ci.yml"

    expected_group = (
        "ci-${{ github.event.pull_request.number "
        "|| (github.ref == 'refs/heads/main' && 'main') "
        "|| github.head_ref || github.ref_name }}"
    )
    group = str(concurrency.get("group", ""))
    assert group == expected_group, f"Unexpected concurrency group: {group!r}"
    assert "github.run_id" not in group
    assert (
        concurrency.get("cancel-in-progress")
        == "${{ github.event_name == 'pull_request' || github.event_name == 'push' }}"
    )


def test_ci_workflow_concurrency_expression_contract():
    """Verify ci.yml concurrency group and cancel-in-progress evaluate consistently across PR, push, merge_group, and workflow_dispatch."""
    workflow = _load_ci_workflow()
    concurrency = workflow.get("concurrency")
    assert isinstance(concurrency, dict), "Missing top-level concurrency in ci.yml"

    group_expr = str(concurrency["group"])
    cancel_expr = str(concurrency["cancel-in-progress"])

    pr_groups: list[object] = []
    for action in ("opened", "synchronize", "reopened", "closed"):
        pr_context: dict[str, object] = {
            "github": {
                "event_name": "pull_request",
                "ref": "refs/pull/1585/merge",
                "head_ref": "fix/ci-concurrency",
                "ref_name": "1585/merge",
                "event": {
                    "action": action,
                    "pull_request": {"number": 1585},
                },
            }
        }
        group = _eval_github_actions_value(group_expr, pr_context)
        cancel = _eval_github_actions_value(cancel_expr, pr_context)
        assert group == "ci-1585", f"Unexpected PR ({action}) group: {group!r}"
        assert cancel is True, f"PR ({action}) must set cancel-in-progress=True"
        pr_groups.append(group)

    assert len(set(pr_groups)) == 1

    # Even if a PR event somehow carries refs/heads/main, pull_request.number takes precedence.
    pr_main_ref_context: dict[str, object] = {
        "github": {
            "event_name": "pull_request",
            "ref": "refs/heads/main",
            "head_ref": "fix/ci-concurrency",
            "ref_name": "main",
            "event": {
                "action": "closed",
                "pull_request": {"number": 1585},
            },
        }
    }
    assert _eval_github_actions_value(group_expr, pr_main_ref_context) == "ci-1585"
    assert _eval_github_actions_value(cancel_expr, pr_main_ref_context) is True

    # push on refs/heads/main groups in ci-main and cancels superseded in-progress runs.
    push_main_context: dict[str, object] = {
        "github": {
            "event_name": "push",
            "ref": "refs/heads/main",
            "head_ref": "",
            "ref_name": "main",
            "event": {},
        }
    }
    assert _eval_github_actions_value(group_expr, push_main_context) == "ci-main"
    assert _eval_github_actions_value(cancel_expr, push_main_context) is True

    # merge_group resolves to a unique queue ref group without cancelling in-progress runs.
    merge_group_ref_name = "gh-readonly-queue/main/pr-1585-56f8d8bb"
    merge_group_context: dict[str, object] = {
        "github": {
            "event_name": "merge_group",
            "ref": f"refs/heads/{merge_group_ref_name}",
            "head_ref": "",
            "ref_name": merge_group_ref_name,
            "event": {
                "action": "checks_requested",
                "merge_group": {"head_sha": "56f8d8bb"},
            },
        }
    }
    assert (
        _eval_github_actions_value(group_expr, merge_group_context)
        == f"ci-{merge_group_ref_name}"
    )
    assert _eval_github_actions_value(cancel_expr, merge_group_context) is False

    # workflow_dispatch on refs/heads/main queues in ci-main without cancelling in-progress runs.
    dispatch_main_context: dict[str, object] = {
        "github": {
            "event_name": "workflow_dispatch",
            "ref": "refs/heads/main",
            "head_ref": "",
            "ref_name": "main",
            "event": {},
        }
    }
    assert _eval_github_actions_value(group_expr, dispatch_main_context) == "ci-main"
    assert _eval_github_actions_value(cancel_expr, dispatch_main_context) is False

    # workflow_dispatch on a feature branch resolves to ci-<ref_name> without cancelling in-progress runs.
    dispatch_branch_context: dict[str, object] = {
        "github": {
            "event_name": "workflow_dispatch",
            "ref": "refs/heads/feat/manual-run",
            "head_ref": "",
            "ref_name": "feat/manual-run",
            "event": {},
        }
    }
    assert (
        _eval_github_actions_value(group_expr, dispatch_branch_context)
        == "ci-feat/manual-run"
    )
    assert _eval_github_actions_value(cancel_expr, dispatch_branch_context) is False


def test_security_and_audit_scopes_gitleaks_on_workflow_dispatch(tmp_path: Path):
    """Verify consolidated static-checks preserves audit/actionlint steps and scopes gitleaks on push, workflow_dispatch, and merge_group."""
    import json

    workflow = _load_ci_workflow()
    triggers = workflow.get("on") or workflow.get(True) or {}
    assert "merge_group" in triggers, "ci.yml must include merge_group trigger"
    assert (triggers.get("merge_group") or {}).get("branches") == ["main"]

    assert "security-and-audit" not in workflow["jobs"]
    steps = workflow["jobs"]["static-checks"]["steps"]

    audit_step = next(
        (s for s in steps if "uv audit" in s.get("run", "")),
        None,
    )
    assert audit_step is not None, "Missing 'uv audit' step in static-checks"
    assert "--ignore-until-fixed GHSA-w8v5-vhqr-4h9v" in audit_step.get("run", "")

    actionlint_step = next(
        (s for s in steps if "raven-actions/actionlint@" in s.get("uses", "")),
        None,
    )
    assert actionlint_step is not None, "Missing actionlint step in static-checks"

    composite_actionlint_step = next(
        (s for s in steps if s.get("name") == "Composite Action Linting Parity"),
        None,
    )
    assert composite_actionlint_step is not None, (
        "Missing 'Composite Action Linting Parity' step in static-checks"
    )
    assert (
        "uv run python scripts/run_actionlint.py --offline"
        in composite_actionlint_step.get("run", "")
    )
    assert steps.index(composite_actionlint_step) == steps.index(actionlint_step) + 1

    scope_step = next(
        (s for s in steps if s.get("id") == "scope-gitleaks"),
        None,
    )
    assert scope_step is not None, "Missing 'scope-gitleaks' step in static-checks"
    assert (
        scope_step.get("if")
        == "github.event_name == 'push' || github.event_name == 'workflow_dispatch' || github.event_name == 'merge_group'"
    )
    assert scope_step.get("shell") == "python"

    gitleaks_step = next(
        (s for s in steps if "gitleaks/gitleaks-action@" in s.get("uses", "")),
        None,
    )
    assert gitleaks_step is not None, "Missing gitleaks-action step in static-checks"
    assert steps.index(scope_step) < steps.index(gitleaks_step)
    assert gitleaks_step.get("if") == "github.event_name == 'pull_request'"

    gitleaks_env = gitleaks_step.get("env") or {}
    assert "GITHUB_EVENT_NAME" not in gitleaks_env, (
        "gitleaks-action must not rely on ineffective GITHUB_EVENT_NAME override"
    )
    assert "GITHUB_EVENT_PATH" not in gitleaks_env, (
        "gitleaks-action must not rely on synthetic GITHUB_EVENT_PATH override"
    )
    assert gitleaks_env.get("GITHUB_TOKEN") == "${{ secrets.GITHUB_TOKEN }}"

    expected_scoped_if = (
        "(github.event_name == 'push' || github.event_name == 'workflow_dispatch'"
        " || github.event_name == 'merge_group')"
        " && steps.scope-gitleaks.outputs.skip != 'true'"
    )

    cache_cli_step = next(
        (s for s in steps if s.get("name") == "Cache Gitleaks CLI"),
        None,
    )
    assert cache_cli_step is not None, (
        "Missing 'Cache Gitleaks CLI' step in static-checks"
    )
    assert cache_cli_step.get("if") == expected_scoped_if
    cache_uses = str(cache_cli_step.get("uses", ""))
    assert cache_uses.startswith("actions/cache@")
    cache_ref = cache_uses.split("@", 1)[1].split()[0]
    assert len(cache_ref) == 40 and all(c in "0123456789abcdef" for c in cache_ref), (
        f"actions/cache must be pinned to a 40-char commit SHA, got {cache_ref!r}"
    )

    scoped_cli_step = next(
        (
            s
            for s in steps
            if s.get("name") == "Secret Scanning Guardrails (Scoped CLI)"
        ),
        None,
    )
    assert scoped_cli_step is not None, (
        "Missing 'Secret Scanning Guardrails (Scoped CLI)' step in static-checks"
    )
    assert steps.index(scope_step) < steps.index(cache_cli_step)
    assert steps.index(cache_cli_step) < steps.index(scoped_cli_step)
    assert scoped_cli_step.get("if") == expected_scoped_if

    scoped_env = scoped_cli_step.get("env") or {}
    assert scoped_env.get("LOG_OPTS") == "${{ steps.scope-gitleaks.outputs.log_opts }}"
    assert scoped_env.get("GITLEAKS_VERSION") == "8.24.3"
    gitleaks_sha = str(scoped_env.get("GITLEAKS_SHA256", ""))
    assert len(gitleaks_sha) == 64 and all(
        c in "0123456789abcdef" for c in gitleaks_sha
    ), f"GITLEAKS_SHA256 must be a 64-char hex digest, got {gitleaks_sha!r}"

    scoped_run = str(scoped_cli_step.get("run", ""))
    assert "${{" not in scoped_run, (
        "Scoped CLI run script must not interpolate GitHub Actions expressions directly"
    )
    assert "sha256sum -c" in scoped_run
    assert (
        'detect --redact -v --exit-code=2 --config .gitleaks.toml --log-opts="$LOG_OPTS"'
        in scoped_run
    )

    # Execute the scope-gitleaks Python script against a real git repository
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    _run_git(repo_dir, "init", "--quiet", "-b", "main")
    _run_git(repo_dir, "config", "user.name", "Test User")
    _run_git(repo_dir, "config", "user.email", "test@example.com")

    main_shas: list[str] = []
    for i in (1, 2):
        (repo_dir / "main.txt").write_text(f"main {i}\n", encoding="utf-8")
        _run_git(repo_dir, "add", "main.txt")
        _run_git(repo_dir, "commit", "--quiet", "-m", f"main {i}")
        main_shas.append(_run_git(repo_dir, "rev-parse", "HEAD"))

    # Branch off main at main_shas[0], add 2 feature commits, then merge main_shas[1] (simulating update_branch)
    _run_git(repo_dir, "checkout", "--quiet", "-b", "feat/branch", main_shas[0])
    feat_shas: list[str] = []
    for i in (1, 2):
        (repo_dir / "feat.txt").write_text(f"feat {i}\n", encoding="utf-8")
        _run_git(repo_dir, "add", "feat.txt")
        _run_git(repo_dir, "commit", "--quiet", "-m", f"feat {i}")
        feat_shas.append(_run_git(repo_dir, "rev-parse", "HEAD"))

    _run_git(repo_dir, "update-ref", "refs/remotes/origin/main", main_shas[1])
    _run_git(repo_dir, "merge", "--no-edit", "--quiet", "refs/remotes/origin/main")

    def run_scope_script(
        git_ref: str,
        *,
        event_name: str = "workflow_dispatch",
        event_payload: dict | None = None,
        label: str = "",
    ) -> dict[str, str]:
        suffix = f"_{label}" if label else ""
        runner_temp = (
            tmp_path / f"temp_{event_name}_{git_ref.replace('/', '_')}{suffix}"
        )
        runner_temp.mkdir(parents=True, exist_ok=True)
        in_event = runner_temp / "in_event.json"
        in_event.write_text(
            json.dumps(
                event_payload if event_payload is not None else {"inputs": None}
            ),
            encoding="utf-8",
        )
        gh_out = runner_temp / "gh_output.txt"
        gh_out.write_text("", encoding="utf-8")

        env = os.environ.copy()
        env.update(
            {
                "GITHUB_EVENT_NAME": event_name,
                "GITHUB_EVENT_PATH": str(in_event),
                "GITHUB_REF": git_ref,
                "RUNNER_TEMP": str(runner_temp),
                "GITHUB_OUTPUT": str(gh_out),
            }
        )
        subprocess.run(
            [sys.executable, "-c", scope_step["run"]],
            cwd=repo_dir,
            env=env,
            check=True,
        )
        return dict(
            line.split("=", 1)
            for line in gh_out.read_text(encoding="utf-8").splitlines()
            if "=" in line
        )

    feat_out = run_scope_script("refs/heads/feat/branch")
    assert feat_out == {
        "log_opts": "--no-merges --first-parent refs/remotes/origin/main..HEAD",
        "skip": "false",
    }

    _run_git(repo_dir, "checkout", "--quiet", "main")
    main_out = run_scope_script("refs/heads/main")
    assert main_out == {"log_opts": "-1", "skip": "false"}

    # Feature branch at origin/main with no new commits emits skip=true
    _run_git(repo_dir, "checkout", "--quiet", "-b", "feat/empty", main_shas[1])
    empty_feat_out = run_scope_script("refs/heads/feat/empty")
    assert empty_feat_out == {"log_opts": "", "skip": "true"}

    # Simulate GitHub Merge Queue commit where first parent is main_shas[1] and second parent is feat_shas[1]
    _run_git(
        repo_dir,
        "checkout",
        "--quiet",
        "-b",
        "gh-readonly-queue/main/pr-42-sha",
        main_shas[1],
    )
    _run_git(repo_dir, "merge", "--no-ff", "--no-edit", "--quiet", feat_shas[1])
    mg_head_sha = _run_git(repo_dir, "rev-parse", "HEAD")
    mg_out = run_scope_script(
        "refs/heads/gh-readonly-queue/main/pr-42-sha",
        event_name="merge_group",
        event_payload={
            "merge_group": {
                "base_sha": main_shas[1],
                "head_sha": mg_head_sha,
            }
        },
    )
    assert mg_out == {
        "log_opts": f"--no-merges {main_shas[1]}..HEAD",
        "skip": "false",
    }

    # Merge group where HEAD == base_sha (no commits) emits skip=true
    _run_git(repo_dir, "checkout", "--quiet", main_shas[1])
    mg_empty_out = run_scope_script(
        "refs/heads/gh-readonly-queue/main/pr-42-empty",
        event_name="merge_group",
        event_payload={
            "merge_group": {
                "base_sha": main_shas[1],
                "head_sha": main_shas[1],
            }
        },
        label="empty",
    )
    assert mg_empty_out == {"log_opts": "", "skip": "true"}

    # Push event on main: multi-commit push scans before..HEAD without collapsing to -1
    _run_git(repo_dir, "checkout", "--quiet", "main")
    (repo_dir / "main.txt").write_text("main 3\n", encoding="utf-8")
    _run_git(repo_dir, "add", "main.txt")
    _run_git(repo_dir, "commit", "--quiet", "-m", "main 3")
    main_shas.append(_run_git(repo_dir, "rev-parse", "HEAD"))

    push_multi_out = run_scope_script(
        "refs/heads/main",
        event_name="push",
        event_payload={"before": main_shas[0]},
        label="multi",
    )
    assert push_multi_out == {
        "log_opts": f"--no-merges {main_shas[0]}..HEAD",
        "skip": "false",
    }

    # Push event where before == HEAD (no-op push) emits skip=true
    push_empty_out = run_scope_script(
        "refs/heads/main",
        event_name="push",
        event_payload={"before": main_shas[2]},
        label="empty",
    )
    assert push_empty_out == {"log_opts": "", "skip": "true"}

    # Push event with all-zero before SHA (initial push) falls back safely to -1
    push_zero_out = run_scope_script(
        "refs/heads/main",
        event_name="push",
        event_payload={"before": "0" * 40},
        label="all_zero",
    )
    assert push_zero_out == {"log_opts": "-1", "skip": "false"}

    # Push event with non-ancestor before SHA (force-push) falls back safely to -1
    push_force_out = run_scope_script(
        "refs/heads/main",
        event_name="push",
        event_payload={"before": feat_shas[1]},
        label="non_ancestor",
    )
    assert push_force_out == {"log_opts": "-1", "skip": "false"}

    # Push event with option-like before SHA falls back safely to -1
    push_option_out = run_scope_script(
        "refs/heads/main",
        event_name="push",
        event_payload={"before": "--all"},
        label="option_like",
    )
    assert push_option_out == {"log_opts": "-1", "skip": "false"}


def test_ci_heavy_tests_model_weights_cache_excludes_pyproject_toml():
    """Verify heavy-tests isolates setup-uv and model-weights caches with runtime model paths and no restore-keys."""
    workflow = _load_ci_workflow()
    steps = _resolve_job_steps(workflow["jobs"]["heavy-tests"])
    cache_step = next(
        (
            s
            for s in steps
            if "actions/cache@" in s.get("uses", "")
            and str((s.get("with") or {}).get("key", "")).startswith("model-weights-")
        ),
        None,
    )
    assert cache_step is not None, "Missing model-weights cache step in heavy-tests"
    cache_with = cache_step["with"]
    key = str(cache_with["key"])
    assert key.startswith("model-weights-heavy-tests-${{ runner.os }}-")
    assert "'app/core/hashes_registry.py'" in key
    assert "'scripts/build.py'" in key
    assert "uv.lock" not in key
    assert "offline_bundle/**" not in key
    assert "scripts/prompt_manifest.py" not in key
    assert ".github/AGENTS/manifest.json" not in key
    assert "pyproject.toml" not in key
    assert "restore-keys" not in cache_with

    model_cache_paths = {
        line.strip() for line in str(cache_with["path"]).splitlines() if line.strip()
    }
    assert model_cache_paths == {
        "~/.autosorter/model",
        "~/.smart-autosorter/model",
        "~/.EasyOCR/model/",
        "~/.cache/huggingface",
    }
    assert "~/.smart-autosorter/offline_bundle" not in model_cache_paths
    assert "offline_bundle/" not in model_cache_paths

    release_wf = yaml.safe_load(
        Path(".github/workflows/release.yml").read_text(encoding="utf-8")
    )
    release_cache_keys = {
        str((s.get("with") or {}).get("key", ""))
        for s in release_wf["jobs"]["build-binaries"]["steps"]
        if "actions/cache@" in s.get("uses", "")
    }
    assert key not in release_cache_keys

    uv_step = next(
        (s for s in steps if s.get("uses") == "./.github/actions/setup-python-uv"),
        None,
    )
    assert uv_step is not None, "Missing setup-python-uv step in heavy-tests"
    uv_with = uv_step.get("with") or {}
    assert uv_with.get("cache-suffix") == "ml"

    for other_job in (
        "static-checks",
        "build-and-test",
        "coverage-gate",
        "build-lite-executable",
        "verify-offline-bundle",
    ):
        for other_step in _resolve_job_steps(workflow["jobs"][other_job]):
            if other_step.get("uses") == "./.github/actions/setup-python-uv":
                other_with = other_step.get("with") or {}
                assert other_with.get("cache-suffix") != "ml"


def test_precommit_check_yaml_does_not_enable_global_unsafe_mode():
    """Verify check-yaml in .pre-commit-config.yaml enforces safe YAML without --unsafe."""
    import re

    precommit_cfg = yaml.safe_load(
        Path(".pre-commit-config.yaml").read_text(encoding="utf-8")
    )
    local_repo = next(r for r in precommit_cfg["repos"] if r["repo"] == "local")
    check_yaml = next(h for h in local_repo["hooks"] if h.get("id") == "check-yaml")
    assert "check-yaml" in check_yaml.get("entry", "")
    assert "--unsafe" not in (check_yaml.get("args") or []), (
        "check-yaml must not pass --unsafe globally"
    )
    exclude_re = check_yaml.get("exclude", "")
    assert exclude_re and re.search(exclude_re, "mkdocs.yml")
    assert not re.search(exclude_re, ".github/workflows/ci.yml")

    validate_docs = next(
        h for h in local_repo["hooks"] if h.get("id") == "validate-docs"
    )
    assert re.search(validate_docs["files"], "mkdocs.yml")


def test_ci_jobs_scope_uv_groups_drop_notebooks_and_deduplicate_checks():
    """Verify notebooks group is removed, CI jobs scope uv sync groups, and duplicate PE/config/snapshot steps are pruned."""
    pyproject = tomllib.loads(Path("pyproject.toml").read_text(encoding="utf-8"))
    dep_groups = pyproject.get("dependency-groups", {})
    assert "notebooks" not in dep_groups
    assert set(dep_groups) == {"dev", "docs", "build"}

    uv_lock = tomllib.loads(Path("uv.lock").read_text(encoding="utf-8"))
    for pkg in uv_lock.get("package", []):
        dev_deps = pkg.get("dev-dependencies") or {}
        assert "notebooks" not in dev_deps
        assert pkg.get("name") not in {"jupyter", "ipykernel", "notebook", "jupyterlab"}

    workflow = _load_ci_workflow()
    jobs = workflow["jobs"]

    for job_name, job in jobs.items():
        for step in _resolve_job_steps(job):
            run_cmd = step.get("run", "")
            sync_args = str((step.get("with") or {}).get("sync-args", ""))
            assert "--all-groups" not in run_cmd and "--all-groups" not in sync_args, (
                f"Job {job_name!r} must use scoped --group flags instead of --all-groups"
            )

    build_steps = jobs["build-and-test"]["steps"]
    build_setup = next(
        s for s in build_steps if s.get("uses") == "./.github/actions/setup-python-uv"
    )
    assert (build_setup.get("with") or {}).get("cache-suffix") == "dev"
    assert (build_setup.get("with") or {}).get("sync-args") == "--group dev"
    assert not any(
        "verify_pe_dependencies.py" in s.get("run", "") for s in build_steps
    ), "Duplicate verify_pe_dependencies.py step must be removed from build-and-test"

    cov_setup = next(
        s
        for s in jobs["coverage-gate"]["steps"]
        if s.get("uses") == "./.github/actions/setup-python-uv"
    )
    assert (cov_setup.get("with") or {}).get("cache-suffix") == "dev"
    assert (cov_setup.get("with") or {}).get("sync-args") == "--group dev"

    lite_setup = next(
        s
        for s in _resolve_job_steps(jobs["build-lite-executable"])
        if s.get("uses") == "./.github/actions/setup-python-uv"
    )
    assert (lite_setup.get("with") or {}).get("cache-suffix") == "build"
    assert (lite_setup.get("with") or {}).get("sync-args") == "--no-dev --group build"

    cfg_occurrences = [
        (job_name, s.get("name"))
        for job_name, job in jobs.items()
        for s in _resolve_job_steps(job)
        if "scripts/validate_config.py" in s.get("run", "")
    ]
    assert cfg_occurrences == [("static-checks", "Validate Configuration Schema")]

    offline_steps = _resolve_job_steps(jobs["verify-offline-bundle"])
    offline_cache = next(
        s
        for s in offline_steps
        if "actions/cache@" in s.get("uses", "")
        and str((s.get("with") or {}).get("key", "")).startswith("offline-wheels-")
    )
    cache_paths = {
        line.strip()
        for line in str(offline_cache["with"]["path"]).splitlines()
        if line.strip()
    }
    assert cache_paths == {"~/.cache/pip"}
    assert "~/.cache/uv" not in cache_paths
    cache_key = str(offline_cache["with"]["key"])
    assert cache_key.startswith("offline-wheels-${{ runner.os }}-")
    for expected_input in (
        "'pyproject.toml'",
        "'uv.lock'",
        "'scripts/prepare_offline.py'",
    ):
        assert expected_input in cache_key
    assert "offline_bundle/requirements.txt" not in cache_key
    restore_keys = {
        line.strip()
        for line in str(offline_cache["with"].get("restore-keys", "")).splitlines()
        if line.strip()
    }
    assert restore_keys == {"offline-wheels-${{ runner.os }}-"}

    offline_model_cache = next(
        (
            s
            for s in offline_steps
            if "actions/cache@" in s.get("uses", "")
            and str((s.get("with") or {}).get("key", "")).startswith(
                "model-weights-offline-bundle-"
            )
        ),
        None,
    )
    assert offline_model_cache is not None, (
        "Missing strict ONNX model cache step in verify-offline-bundle"
    )
    model_cache_with = offline_model_cache.get("with") or {}
    model_cache_paths = {
        line.strip()
        for line in str(model_cache_with.get("path", "")).splitlines()
        if line.strip()
    }
    assert model_cache_paths == {
        "~/.autosorter/model",
        "~/.smart-autosorter/model",
    }
    model_cache_key = str(model_cache_with.get("key", ""))
    assert model_cache_key.startswith("model-weights-offline-bundle-${{ runner.os }}-")
    for expected_input in (
        "'app/core/hashes_registry.py'",
        "'scripts/prepare_offline.py'",
    ):
        assert expected_input in model_cache_key
    assert "restore-keys" not in model_cache_with, (
        "ONNX model cache in verify-offline-bundle must not define restore-keys"
    )

    offline_uv = next(
        (
            s
            for s in offline_steps
            if s.get("uses") == "./.github/actions/setup-python-uv"
        ),
        None,
    )
    assert offline_uv is not None, (
        "Missing setup-python-uv step in verify-offline-bundle"
    )
    offline_uv_with = offline_uv.get("with") or {}
    assert offline_uv_with.get("cache-suffix") == "offline-bundle"
    assert offline_uv_with.get("sync-args") == "--no-dev"
    raw_dep_glob = str(offline_uv_with.get("cache-dependency-glob", ""))
    dep_glob_lines = [line.strip() for line in raw_dep_glob.strip().splitlines()]
    assert dep_glob_lines and all(dep_glob_lines), (
        "cache-dependency-glob must list non-empty dependency paths"
    )
    assert set(dep_glob_lines) == {
        "pyproject.toml",
        "uv.lock",
        "scripts/prepare_offline.py",
    }


def test_setup_python_uv_cache_suffixes_match_distinct_sync_profiles():
    """Verify every setup-python-uv caller uses a profile-specific cache-suffix and distinct sync-args never collide."""
    expected_job_suffixes = {
        ("ci.yml", "static-checks"): {"dev", "dev-docs"},
        ("ci.yml", "build-and-test"): {"dev"},
        ("ci.yml", "cross-os-smoke"): {"dev"},
        ("ci.yml", "coverage-gate"): {"dev"},
        ("docs.yml", "build-docs"): {"docs"},
        ("maintenance.yml", "cross-os-tests"): {"dev"},
        ("maintenance.yml", "audit-and-stage"): {"dev"},
        ("maintenance.yml", "publish-remediation"): {"dev"},
        ("maintenance.yml", "link-audit"): {"dev"},
        ("maintenance.yml", "audit-live-ruleset"): {"dev"},
        ("maintenance.yml", "sync-main-ruleset"): {"dev"},
        ("maintenance.yml", "metadata-audit"): {"dev"},
        ("maintenance.yml", "metadata-sync"): {"dev"},
        ("maintenance.yml", "refresh-readme-assets"): {"dev"},
        ("pypi.yml", "build-pypi"): {"pypi-build"},
        ("release.yml", "build-binaries"): {"ml-build"},
        ("reusable-build-lite-executable.yml", "build-lite-executable"): {"build"},
        ("reusable-heavy-tests.yml", "heavy-tests"): {"ml"},
        ("reusable-verify-offline-bundle.yml", "verify-offline-bundle"): {
            "offline-bundle"
        },
    }

    suffix_to_profiles: dict[str, set[str]] = {}
    observed_job_suffixes: dict[tuple[str, str], set[str]] = {}

    for wf_path in sorted(Path(".github/workflows").glob("*.yml")):
        workflow = yaml.safe_load(wf_path.read_text(encoding="utf-8"))
        for job_name, job in (workflow.get("jobs") or {}).items():
            steps = job.get("steps") or []
            for step in steps:
                if step.get("uses") != "./.github/actions/setup-python-uv":
                    continue
                step_with = step.get("with") or {}
                raw_suffix = str(step_with.get("cache-suffix", "")).strip()
                raw_sync_args = " ".join(str(step_with.get("sync-args", "")).split())
                assert raw_suffix, (
                    f"{wf_path.name}:{job_name} omits cache-suffix on setup-python-uv"
                )

                if raw_suffix == "${{ steps.docs-profile.outputs.cache_suffix }}":
                    assert (
                        raw_sync_args == "${{ steps.docs-profile.outputs.sync_args }}"
                    )
                    profile_step = next(
                        (s for s in steps if s.get("id") == "docs-profile"), None
                    )
                    assert profile_step is not None
                    profile_run = profile_step.get("run", "")
                    assert 'CACHE_SUFFIX="dev-docs"' in profile_run
                    assert 'SYNC_ARGS="--group dev --group docs"' in profile_run
                    assert 'CACHE_SUFFIX="dev"' in profile_run
                    assert 'SYNC_ARGS="--group dev"' in profile_run
                    resolved_pairs = [
                        ("dev", "--group dev"),
                        ("dev-docs", "--group dev --group docs"),
                    ]
                else:
                    resolved_pairs = [(raw_suffix, raw_sync_args)]

                job_key = (wf_path.name, job_name)
                for suffix, sync_profile in resolved_pairs:
                    observed_job_suffixes.setdefault(job_key, set()).add(suffix)
                    suffix_to_profiles.setdefault(suffix, set()).add(sync_profile)

    assert observed_job_suffixes == expected_job_suffixes
    for suffix, profiles in suffix_to_profiles.items():
        assert len(profiles) == 1, (
            f"cache-suffix {suffix!r} is shared by incompatible sync-args profiles: {sorted(profiles)}"
        )


def test_static_checks_doc_build_flag_gating(tmp_path: Path):
    """Execute static-checks Resolve dependency profile and Validate Documentation and Integrity scripts across PR, dispatch, and main scenarios."""
    workflow = _load_ci_workflow()
    static_steps = workflow["jobs"]["static-checks"]["steps"]
    profile_step = next(
        s for s in static_steps if s.get("name") == "Resolve dependency profile"
    )
    setup_step = next(
        s for s in static_steps if s.get("uses") == "./.github/actions/setup-python-uv"
    )
    compile_step = next(
        s
        for s in static_steps
        if s.get("name") == "Validate Documentation and Integrity"
    )
    assert profile_step.get("id") == "docs-profile"
    assert static_steps.index(profile_step) < static_steps.index(setup_step), (
        "Resolve dependency profile must run before setup-python-uv"
    )
    setup_with = setup_step.get("with") or {}
    assert (
        setup_with.get("cache-suffix")
        == "${{ steps.docs-profile.outputs.cache_suffix }}"
    )
    assert setup_with.get("sync-args") == "${{ steps.docs-profile.outputs.sync_args }}"
    assert not any("uv sync" in s.get("run", "") for s in static_steps)

    profile_script = profile_step["run"]
    compile_script = compile_step["run"]
    assert "python3 scripts/detect_docs_build_flag.py" in profile_script
    assert "python scripts/detect_docs_build_flag.py" in compile_script
    for script_body in (profile_script, compile_script):
        assert "git diff" not in script_body
        assert "git merge-base" not in script_body
    bash_exe = _find_git_bash()

    origin_dir = tmp_path / "origin.git"
    _run_git(tmp_path, "init", "--quiet", "--bare", str(origin_dir))

    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    _run_git(repo_dir, "init", "--quiet", "-b", "main")
    _run_git(repo_dir, "config", "user.name", "Test User")
    _run_git(repo_dir, "config", "user.email", "test@example.com")
    _run_git(repo_dir, "remote", "add", "origin", str(origin_dir))
    (repo_dir / "README.md").write_text("# Sortify\n", encoding="utf-8")
    (repo_dir / "app").mkdir()
    (repo_dir / "app" / "main.py").write_text("x = 1\n", encoding="utf-8")
    (repo_dir / "scripts").mkdir()
    (repo_dir / "scripts" / "detect_docs_build_flag.py").write_text(
        Path("scripts/detect_docs_build_flag.py").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    _run_git(repo_dir, "add", ".")
    _run_git(repo_dir, "commit", "--quiet", "-m", "initial")
    base_sha = _run_git(repo_dir, "rev-parse", "HEAD")
    _run_git(repo_dir, "push", "--quiet", "origin", "main")

    stub_bin = tmp_path / "bin"
    stub_bin.mkdir()
    args_log = tmp_path / "uv_args.txt"
    uv_stub = stub_bin / "uv"
    uv_stub.write_text(
        f'#!/usr/bin/env bash\nprintf "%s\\n" "$*" >> "{args_log.as_posix()}"\n',
        encoding="utf-8",
    )
    uv_stub.chmod(0o755)

    py3_stub = stub_bin / "python3"
    py3_stub.write_text(
        f'#!/usr/bin/env bash\nexec "{Path(sys.executable).as_posix()}" "$@"\n',
        encoding="utf-8",
    )
    py3_stub.chmod(0o755)

    def _make_base_env(
        event_name: str,
        git_ref: str,
        b_sha: str,
        h_sha: str,
        mg_b_sha: str = "",
    ) -> dict[str, str]:
        base_env = os.environ.copy()
        base_env.pop("DOCS_BUILD_FLAG", None)
        base_env.update(
            {
                "PATH": f"{stub_bin}{os.pathsep}{base_env.get('PATH', '')}",
                "EVENT_NAME": event_name,
                "GITHUB_REF_FULL": git_ref,
                "BASE_SHA": b_sha,
                "HEAD_SHA": h_sha,
                "MERGE_GROUP_BASE_SHA": mg_b_sha,
            }
        )
        return base_env

    def run_standalone_compile(
        event_name: str,
        git_ref: str,
        b_sha: str,
        h_sha: str,
        mg_b_sha: str = "",
    ) -> str:
        args_log.write_text("", encoding="utf-8")
        subprocess.run(
            [bash_exe, "-e", "-c", compile_script],
            cwd=repo_dir,
            env=_make_base_env(event_name, git_ref, b_sha, h_sha, mg_b_sha),
            check=True,
        )
        return args_log.read_text(encoding="utf-8").strip()

    def run_static_doc_pipeline(
        event_name: str,
        git_ref: str,
        b_sha: str,
        h_sha: str,
        mg_b_sha: str = "",
    ) -> tuple[str, str, str]:
        args_log.write_text("", encoding="utf-8")
        gh_env = tmp_path / "github_env.txt"
        gh_env.write_text("", encoding="utf-8")
        gh_output = tmp_path / "github_output.txt"
        gh_output.write_text("", encoding="utf-8")

        base_env = _make_base_env(event_name, git_ref, b_sha, h_sha, mg_b_sha)
        profile_env = {
            **base_env,
            "GITHUB_ENV": str(gh_env),
            "GITHUB_OUTPUT": str(gh_output),
        }
        subprocess.run(
            [bash_exe, "-e", "-c", profile_script],
            cwd=repo_dir,
            env=profile_env,
            check=True,
        )
        outputs: dict[str, str] = {}
        for line in gh_output.read_text(encoding="utf-8").splitlines():
            if "=" in line:
                k, v = line.split("=", 1)
                outputs[k] = v
        assert set(outputs) == {"cache_suffix", "sync_args"}, (
            f"Unexpected docs-profile outputs: {outputs!r}"
        )

        compile_env = dict(base_env)
        for line in gh_env.read_text(encoding="utf-8").splitlines():
            if "=" in line:
                k, v = line.split("=", 1)
                compile_env[k] = v
        subprocess.run(
            [bash_exe, "-e", "-c", compile_script],
            cwd=repo_dir,
            env=compile_env,
            check=True,
        )
        calls = [
            line.strip()
            for line in args_log.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        assert len(calls) == 1, f"Expected generate_docs uv call, got {calls!r}"
        return outputs["cache_suffix"], outputs["sync_args"], calls[0]

    # 1. PRs and non-main workflow_dispatch runs touching doc/code/CLI/dependency/workflow inputs run --group docs and --build
    doc_input_paths = (
        "app/main.py",
        "sandbox_cli.py",
        "scripts/prepare_offline.py",
        "pyproject.toml",
        "uv.lock",
        "network_rules.json",
        "docs/guide.md",
        "mkdocs.yml",
        "CONTRIBUTING.md",
        "scripts/generate_docs.py",
        ".github/workflows/ci.yml",
        ".github/workflows/docs.yml",
    )
    for idx, rel_path in enumerate(doc_input_paths):
        branch = f"feat/doc-input-{idx}"
        _run_git(repo_dir, "checkout", "--quiet", "-b", branch, base_sha)
        target = repo_dir / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(f"updated {rel_path}\n", encoding="utf-8")
        _run_git(repo_dir, "add", rel_path)
        _run_git(repo_dir, "commit", "--quiet", "-m", f"touch {rel_path}")
        head_sha = _run_git(repo_dir, "rev-parse", "HEAD")

        cache_suffix, sync_args, doc_cmd = run_static_doc_pipeline(
            "pull_request", f"refs/pull/{idx + 1}/merge", base_sha, head_sha
        )
        assert cache_suffix == "dev-docs", (
            f"Expected dev-docs cache-suffix on PR for {rel_path}, got {cache_suffix!r}"
        )
        assert sync_args == "--group dev --group docs", (
            f"Expected --group docs on PR for {rel_path}, got {sync_args!r}"
        )
        assert doc_cmd.endswith("--check --local-only --build"), (
            f"Expected --build on PR for {rel_path}, got {doc_cmd!r}"
        )
        assert run_standalone_compile(
            "pull_request",
            f"refs/pull/{idx + 1}/merge",
            base_sha,
            head_sha,
        ).endswith("--check --local-only --build")

        # Simulate single-branch checkout on workflow_dispatch by removing refs/remotes/origin/main
        subprocess.run(
            ["git", "update-ref", "-d", "refs/remotes/origin/main"],
            cwd=repo_dir,
            check=False,
        )
        disp_suffix, disp_sync, disp_doc = run_static_doc_pipeline(
            "workflow_dispatch", f"refs/heads/{branch}", "", ""
        )
        assert disp_suffix == "dev-docs", (
            f"Expected dev-docs cache-suffix on workflow_dispatch for {rel_path}"
        )
        assert disp_sync == "--group dev --group docs", (
            f"Expected --group docs on workflow_dispatch for {rel_path}"
        )
        assert disp_doc.endswith("--check --local-only --build"), (
            f"Expected --build on workflow_dispatch for {rel_path}"
        )

    # 2. Non-main runs touching only tests/** or offline_bundle/** skip --group docs and pass --no-build
    for idx, rel_path in enumerate(
        ("tests/test_sample.py", "offline_bundle/requirements.txt")
    ):
        branch = f"feat/non-doc-{idx}"
        _run_git(repo_dir, "checkout", "--quiet", "-b", branch, base_sha)
        target = repo_dir / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("non-doc update\n", encoding="utf-8")
        _run_git(repo_dir, "add", rel_path)
        _run_git(repo_dir, "commit", "--quiet", "-m", f"touch {rel_path}")
        head_sha = _run_git(repo_dir, "rev-parse", "HEAD")

        cache_suffix, sync_args, doc_cmd = run_static_doc_pipeline(
            "pull_request", f"refs/pull/{idx + 50}/merge", base_sha, head_sha
        )
        assert cache_suffix == "dev"
        assert sync_args == "--group dev"
        assert doc_cmd.endswith("--check --local-only --no-build")

        subprocess.run(
            ["git", "update-ref", "-d", "refs/remotes/origin/main"],
            cwd=repo_dir,
            check=False,
        )
        disp_suffix, disp_sync, disp_doc = run_static_doc_pipeline(
            "workflow_dispatch", f"refs/heads/{branch}", "", ""
        )
        assert disp_suffix == "dev"
        assert disp_sync == "--group dev"
        assert disp_doc.endswith("--check --local-only --no-build")

        mg_suffix, mg_sync, mg_doc = run_static_doc_pipeline(
            "merge_group",
            f"refs/heads/gh-readonly-queue/main/pr-{idx + 50}-{base_sha[:8]}",
            "",
            "",
            base_sha,
        )
        assert mg_suffix == "dev"
        assert mg_sync == "--group dev"
        assert mg_doc.endswith("--check --local-only --no-build")

    # 3. ci.yml runs on refs/heads/main skip --group docs and pass --no-build (docs.yml owns main HTML builds)
    _run_git(repo_dir, "checkout", "--quiet", "main")
    for event_name in ("push", "workflow_dispatch"):
        main_suffix, main_sync, main_doc = run_static_doc_pipeline(
            event_name, "refs/heads/main", "", ""
        )
        assert main_suffix == "dev"
        assert main_sync == "--group dev"
        assert main_doc.endswith("--check --local-only --no-build")
        assert run_standalone_compile(event_name, "refs/heads/main", "", "").endswith(
            "--check --local-only --no-build"
        )

    # 4. Fail closed to --build on non-main runs when base SHA or origin fetch cannot be resolved
    _run_git(repo_dir, "checkout", "--quiet", "feat/non-doc-0")
    missing_sha_suffix, missing_sha_sync, missing_sha_doc = run_static_doc_pipeline(
        "pull_request", "refs/pull/99/merge", "deadbeef" * 5, base_sha
    )
    assert missing_sha_suffix == "dev-docs"
    assert missing_sha_sync == "--group dev --group docs"
    assert missing_sha_doc.endswith("--check --local-only --build")

    subprocess.run(
        ["git", "update-ref", "-d", "refs/remotes/origin/main"],
        cwd=repo_dir,
        check=False,
    )
    _run_git(repo_dir, "remote", "set-url", "origin", str(tmp_path / "missing.git"))
    failed_fetch_suffix, failed_fetch_sync, failed_fetch_doc = run_static_doc_pipeline(
        "workflow_dispatch", "refs/heads/feat/non-doc-0", "", ""
    )
    assert failed_fetch_suffix == "dev-docs"
    assert failed_fetch_sync == "--group dev --group docs"
    assert failed_fetch_doc.endswith("--check --local-only --build")


def test_static_checks_enforces_origin_main_ancestor_freshness(tmp_path: Path):
    """Verify Static Checks runs branch freshness check and fails when PR branch lacks origin/main."""
    from scripts.validate_ruleset import check_branch_freshness

    workflow = _load_ci_workflow()
    static_steps = workflow["jobs"]["static-checks"]["steps"]
    freshness_step = next(
        (
            s
            for s in static_steps
            if s.get("name") == "Verify Branch Freshness Against origin/main"
        ),
        None,
    )
    assert freshness_step is not None
    assert (
        "scripts/validate_ruleset.py --check-freshness --fetch"
        in freshness_step.get("run", "")
    )
    env_cfg = freshness_step.get("env") or {}
    assert env_cfg.get("PR_HEAD_SHA") == "${{ github.event.pull_request.head.sha }}"
    assert (
        env_cfg.get("MERGE_GROUP_BASE_SHA")
        == "${{ github.event.merge_group.base_sha }}"
    )

    ruleset_step = next(
        (s for s in static_steps if s.get("name") == "Validate Main Branch Ruleset"),
        None,
    )
    assert ruleset_step is not None
    assert "scripts/validate_ruleset.py --check" in ruleset_step.get("run", "")

    # Test check_branch_freshness against a real git repository
    repo_dir = tmp_path / "fresh_repo"
    repo_dir.mkdir()
    _run_git(repo_dir, "init", "--quiet", "-b", "main")
    _run_git(repo_dir, "config", "user.name", "Test User")
    _run_git(repo_dir, "config", "user.email", "test@example.com")

    (repo_dir / "a.txt").write_text("base\n", encoding="utf-8")
    _run_git(repo_dir, "add", "a.txt")
    _run_git(repo_dir, "commit", "--quiet", "-m", "main base")
    main_v1 = _run_git(repo_dir, "rev-parse", "HEAD")
    _run_git(repo_dir, "update-ref", "refs/remotes/origin/main", main_v1)

    _run_git(repo_dir, "checkout", "--quiet", "-b", "feat/pr", main_v1)
    (repo_dir / "b.txt").write_text("pr\n", encoding="utf-8")
    _run_git(repo_dir, "add", "b.txt")
    _run_git(repo_dir, "commit", "--quiet", "-m", "pr commit")
    pr_sha_v1 = _run_git(repo_dir, "rev-parse", "HEAD")

    # Up-to-date PR branch passes
    assert (
        check_branch_freshness(
            repo_dir,
            event_name="pull_request",
            github_ref="refs/pull/1/merge",
            pr_head_sha=pr_sha_v1,
        )
        == []
    )

    # Advance origin/main so PR branch becomes behind
    _run_git(repo_dir, "checkout", "--quiet", "main")
    (repo_dir / "a.txt").write_text("main v2\n", encoding="utf-8")
    _run_git(repo_dir, "add", "a.txt")
    _run_git(repo_dir, "commit", "--quiet", "-m", "main v2")
    main_v2 = _run_git(repo_dir, "rev-parse", "HEAD")
    _run_git(repo_dir, "update-ref", "refs/remotes/origin/main", main_v2)

    # Synthetic refs/pull/1/merge commit contains main_v2, but pr_head_sha does NOT -> must fail!
    _run_git(repo_dir, "checkout", "--quiet", "-b", "pr-merge-ref", main_v2)
    _run_git(repo_dir, "merge", "--no-ff", "--no-edit", "--quiet", pr_sha_v1)
    stale_errs = check_branch_freshness(
        repo_dir,
        event_name="pull_request",
        github_ref="refs/pull/1/merge",
        pr_head_sha=pr_sha_v1,
    )
    assert stale_errs and "behind" in stale_errs[0]

    # Updating feat/pr onto origin/main restores green freshness
    _run_git(repo_dir, "checkout", "--quiet", "feat/pr")
    _run_git(repo_dir, "merge", "--no-ff", "--no-edit", "--quiet", main_v2)
    pr_sha_v2 = _run_git(repo_dir, "rev-parse", "HEAD")
    assert (
        check_branch_freshness(
            repo_dir,
            event_name="pull_request",
            github_ref="refs/pull/1/merge",
            pr_head_sha=pr_sha_v2,
        )
        == []
    )

    # Pushes on refs/heads/main skip PR-branch freshness enforcement
    assert (
        check_branch_freshness(
            repo_dir,
            event_name="push",
            github_ref="refs/heads/main",
        )
        == []
    )

    # Speculative merge_group entries verify merge_group.base_sha ancestor freshness even if origin/main squash-advances
    _run_git(repo_dir, "checkout", "--quiet", "-b", "queue-entry-b", pr_sha_v1)
    _run_git(repo_dir, "update-ref", "refs/remotes/origin/main", main_v2)
    assert (
        check_branch_freshness(
            repo_dir,
            event_name="merge_group",
            github_ref="refs/heads/gh-readonly-queue/main/pr-2-a1",
            merge_group_base_sha=main_v1,
        )
        == []
    )
    mg_stale_errs = check_branch_freshness(
        repo_dir,
        event_name="merge_group",
        github_ref="refs/heads/gh-readonly-queue/main/pr-2-a1",
        merge_group_base_sha=main_v2,
    )
    assert mg_stale_errs and "merge_group.base_sha" in mg_stale_errs[0]


def test_main_ruleset_schema_and_live_enforcement_audit():
    """Verify .github/rulesets/main.json schema invariants and live GitHub API audit."""
    import copy
    import json
    from unittest.mock import MagicMock

    from scripts.validate_ruleset import (
        audit_live_rulesets,
        check_ruleset_file,
        validate_ruleset_payload,
    )
    from scripts.validate_ruleset import (
        main as ruleset_main,
    )

    ruleset_path = Path(".github/rulesets/main.json")
    assert check_ruleset_file(ruleset_path) == []
    assert ruleset_main(["--check"]) == 0

    canonical = json.loads(ruleset_path.read_text(encoding="utf-8"))
    assert canonical["bypass_actors"] == []
    status_rule = next(
        r for r in canonical["rules"] if r["type"] == "required_status_checks"
    )
    assert status_rule["parameters"]["do_not_enforce_on_create"] is False
    required_contexts = {
        (c["context"], c["integration_id"])
        for c in status_rule["parameters"]["required_status_checks"]
    }
    assert required_contexts >= {
        ("Required CI", 15368),
        ("Analyze (python)", 15368),
        ("Analyze (actions)", 15368),
    }

    for missing_context in ("Required CI", "Analyze (python)", "Analyze (actions)"):
        without_ctx = copy.deepcopy(canonical)
        for r in without_ctx["rules"]:
            if r["type"] == "required_status_checks":
                r["parameters"]["required_status_checks"] = [
                    c
                    for c in r["parameters"]["required_status_checks"]
                    if c.get("context") != missing_context
                ]
        assert any(
            missing_context in e for e in validate_ruleset_payload(without_ctx)
        ), f"Omitting {missing_context!r} must fail validate_ruleset_payload"

    # Mutating bypass_actors, do_not_enforce_on_create, enforcement, or required rules fails closed
    with_bypass = copy.deepcopy(canonical)
    with_bypass["bypass_actors"] = [{"actor_id": 1, "actor_type": "RepositoryRole"}]
    assert any("bypass_actors" in e for e in validate_ruleset_payload(with_bypass))

    without_bypass_key = copy.deepcopy(canonical)
    without_bypass_key.pop("bypass_actors")
    assert any(
        "bypass_actors" in e for e in validate_ruleset_payload(without_bypass_key)
    )

    unenforced_create = copy.deepcopy(canonical)
    for r in unenforced_create["rules"]:
        if r["type"] == "required_status_checks":
            r["parameters"]["do_not_enforce_on_create"] = True
    assert any(
        "do_not_enforce_on_create" in e
        for e in validate_ruleset_payload(unenforced_create)
    )

    disabled_ruleset = copy.deepcopy(canonical)
    disabled_ruleset["enforcement"] = "disabled"
    assert any("enforcement" in e for e in validate_ruleset_payload(disabled_ruleset))

    # Mocked live GitHub Rulesets API check
    fake_session = MagicMock()
    list_resp = MagicMock()
    list_resp.json.return_value = [
        {"id": 77, "name": "Protect Main Branch", "target": "branch"}
    ]
    detail_resp = MagicMock()
    detail_resp.json.return_value = {**canonical, "id": 77}
    fake_session.get.side_effect = [list_resp, detail_resp]
    assert audit_live_rulesets("fderuiter/sortify", "tok", session=fake_session) == []

    # Live ruleset with bypass_actors fails closed
    bad_detail = MagicMock()
    bad_detail.json.return_value = {**with_bypass, "id": 77}
    fake_session.get.side_effect = [list_resp, bad_detail]
    live_errs = audit_live_rulesets("fderuiter/sortify", "tok", session=fake_session)
    assert live_errs and any("bypass_actors" in e for e in live_errs)

    # Documentation commands stay documented in AGENTS.md and docs/branch_protection.md
    agents_text = Path("AGENTS.md").read_text(encoding="utf-8")
    branch_doc_text = Path("docs/branch_protection.md").read_text(encoding="utf-8")
    assert "scripts/validate_ruleset.py" in agents_text
    assert "--apply --dry-run" in agents_text
    assert "--live" in agents_text
    assert ".github/workflows/maintenance.yml" in agents_text
    assert "scripts/validate_ruleset.py" in branch_doc_text
    assert "--apply --dry-run" in branch_doc_text
    assert "--live" in branch_doc_text
    assert ".github/workflows/maintenance.yml" in branch_doc_text


def test_validate_ruleset_apply_dry_run_routing_and_fail_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
):
    """Verify --apply, --dry-run, create-vs-update routing, fail-closed validation, and App token minting."""
    import copy
    import json
    from unittest.mock import MagicMock

    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    from scripts.validate_ruleset import (
        apply_ruleset,
        mint_github_app_installation_token,
        resolve_apply_token,
    )
    from scripts.validate_ruleset import (
        main as ruleset_main,
    )

    ruleset_path = Path(".github/rulesets/main.json")
    canonical = json.loads(ruleset_path.read_text(encoding="utf-8"))

    # 1. Local offline --apply --dry-run exits 0 and prints the validated payload without credentials
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("GH_TOKEN", raising=False)
    monkeypatch.delenv("RULESET_SYNC_APP_ID", raising=False)
    monkeypatch.delenv("RULESET_SYNC_APP_PRIVATE_KEY", raising=False)
    assert ruleset_main(["--apply", "--dry-run"]) == 0
    captured = capsys.readouterr()
    assert "DRY-RUN (dry-run:plan)" in captured.out
    assert '"name": "Protect Main Branch"' in captured.out
    assert '"bypass_actors": []' in captured.out

    # --dry-run without --apply fails closed
    assert ruleset_main(["--dry-run"]) == 1

    # 2. Authenticated --dry-run previews create vs update via GET without calling POST/PUT
    dry_create_session = MagicMock()
    empty_list_resp = MagicMock()
    empty_list_resp.json.return_value = []
    dry_create_session.get.return_value = empty_list_resp
    action, payload, errs = apply_ruleset(
        "fderuiter/sortify",
        "tok",
        ruleset_path=ruleset_path,
        dry_run=True,
        session=dry_create_session,
    )
    assert action == "dry-run:create"
    assert payload == canonical
    assert errs == []
    dry_create_session.post.assert_not_called()
    dry_create_session.put.assert_not_called()

    dry_update_session = MagicMock()
    existing_list_resp = MagicMock()
    existing_list_resp.json.return_value = [
        {"id": 77, "name": "Protect Main Branch", "target": "branch"}
    ]
    dry_update_session.get.return_value = existing_list_resp
    action, payload, errs = apply_ruleset(
        "fderuiter/sortify",
        "tok",
        ruleset_path=ruleset_path,
        dry_run=True,
        session=dry_update_session,
    )
    assert action == "dry-run:update:77"
    assert payload == canonical
    assert errs == []
    dry_update_session.post.assert_not_called()
    dry_update_session.put.assert_not_called()

    # 3. Create routing: POST /rulesets when no existing ruleset matches, then re-verify with audit_live_rulesets
    create_session = MagicMock()
    post_resp = MagicMock()
    live_list_resp = MagicMock()
    live_list_resp.json.return_value = [
        {"id": 88, "name": "Protect Main Branch", "target": "branch"}
    ]
    live_detail_resp = MagicMock()
    live_detail_resp.json.return_value = {**canonical, "id": 88}
    create_session.get.side_effect = [empty_list_resp, live_list_resp, live_detail_resp]
    create_session.post.return_value = post_resp

    action, payload, errs = apply_ruleset(
        "fderuiter/sortify",
        "tok",
        ruleset_path=ruleset_path,
        session=create_session,
    )
    assert action == "created"
    assert payload == canonical
    assert errs == []
    create_session.post.assert_called_once()
    assert (
        create_session.post.call_args.args[0]
        == "https://api.github.com/repos/fderuiter/sortify/rulesets"
    )
    assert create_session.post.call_args.kwargs["json"] == canonical
    create_session.put.assert_not_called()

    # 4. Update routing: PUT /rulesets/{id} when Protect Main Branch already exists, then re-verify
    update_session = MagicMock()
    put_resp = MagicMock()
    detail_77_resp = MagicMock()
    detail_77_resp.json.return_value = {**canonical, "id": 77}
    update_session.get.side_effect = [
        existing_list_resp,
        existing_list_resp,
        detail_77_resp,
    ]
    update_session.put.return_value = put_resp

    action, payload, errs = apply_ruleset(
        "fderuiter/sortify",
        "tok",
        ruleset_path=ruleset_path,
        session=update_session,
    )
    assert action == "updated:77"
    assert payload == canonical
    assert errs == []
    update_session.put.assert_called_once()
    assert (
        update_session.put.call_args.args[0]
        == "https://api.github.com/repos/fderuiter/sortify/rulesets/77"
    )
    assert update_session.put.call_args.kwargs["json"] == canonical
    update_session.post.assert_not_called()

    # 5. Fail-closed validation before any API writes (bypass_actors, enforcement, do_not_enforce_on_create)
    for mutation_name, mutate_fn in (
        (
            "bypass_actors",
            lambda p: p.update(
                {"bypass_actors": [{"actor_id": 1, "actor_type": "RepositoryRole"}]}
            ),
        ),
        ("enforcement", lambda p: p.update({"enforcement": "disabled"})),
        (
            "do_not_enforce_on_create",
            lambda p: next(
                r for r in p["rules"] if r["type"] == "required_status_checks"
            )["parameters"].update({"do_not_enforce_on_create": True}),
        ),
    ):
        bad_payload = copy.deepcopy(canonical)
        mutate_fn(bad_payload)
        bad_file = tmp_path / f"bad_{mutation_name}.json"
        bad_file.write_text(json.dumps(bad_payload), encoding="utf-8")

        blocked_session = MagicMock()
        action, payload, errs = apply_ruleset(
            "fderuiter/sortify",
            "tok",
            ruleset_path=bad_file,
            session=blocked_session,
        )
        assert action == "error"
        assert payload is None
        assert errs and any(mutation_name in e for e in errs)
        blocked_session.get.assert_not_called()
        blocked_session.post.assert_not_called()
        blocked_session.put.assert_not_called()

    # 6. Simulated live drift after write fails closed
    drift_session = MagicMock()
    drifted_detail = copy.deepcopy(canonical)
    drifted_detail["rules"] = [
        r for r in drifted_detail["rules"] if r["type"] != "linear_history"
    ]
    drift_detail_resp = MagicMock()
    drift_detail_resp.json.return_value = {**drifted_detail, "id": 77}
    drift_session.get.side_effect = [
        existing_list_resp,
        existing_list_resp,
        drift_detail_resp,
    ]
    drift_session.put.return_value = put_resp

    action, _, errs = apply_ruleset(
        "fderuiter/sortify",
        "tok",
        ruleset_path=ruleset_path,
        session=drift_session,
    )
    assert action == "error"
    assert errs and any("linear_history" in e for e in errs)

    # 7. GitHub App token minting scopes to administration: write and --require-app-token fails closed
    test_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem_str = test_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("utf-8")
    app_session = MagicMock()
    install_resp = MagicMock(status_code=200)
    install_resp.json.return_value = {"id": 4242}
    token_resp = MagicMock(status_code=201)
    token_resp.json.return_value = {"token": "ghs_scoped_admin_token"}
    app_session.get.return_value = install_resp
    app_session.post.return_value = token_resp

    minted = mint_github_app_installation_token(
        "123456", pem_str, "fderuiter/sortify", session=app_session
    )
    assert minted == "ghs_scoped_admin_token"
    assert app_session.post.call_args.kwargs["json"] == {
        "repositories": ["sortify"],
        "permissions": {"administration": "write"},
    }

    with pytest.raises(ValueError, match="RULESET_SYNC_APP_ID"):
        resolve_apply_token(
            "fderuiter/sortify",
            token="fallback_tok",
            require_app_token=True,
        )
    with pytest.raises(ValueError, match="provided together"):
        resolve_apply_token(
            "fderuiter/sortify",
            app_id="123456",
            app_private_key="",
        )


def test_ruleset_sync_workflow_permissions_triggers_and_action_pinning():
    """Verify .github/workflows/maintenance.yml enforces least privilege, secret isolation, and SHA pinning for ruleset jobs."""
    workflow_path = Path(".github/workflows/maintenance.yml")
    assert workflow_path.exists(), f"Workflow file missing: {workflow_path}"
    workflow = yaml.safe_load(workflow_path.read_text(encoding="utf-8"))
    ci_workflow = _load_ci_workflow()

    # Triggers: push to main on .github/rulesets/main.json, daily schedule, workflow_dispatch with task + apply_ruleset; never PR events
    triggers = workflow.get("on") or workflow.get(True) or {}
    assert "pull_request" not in triggers
    assert "pull_request_target" not in triggers
    assert "schedule" in triggers and triggers["schedule"]
    push_cfg = triggers.get("push") or {}
    assert push_cfg.get("branches") == ["main"]
    assert ".github/rulesets/main.json" in (push_cfg.get("paths") or [])
    dispatch_inputs = (triggers.get("workflow_dispatch") or {}).get("inputs") or {}
    assert "task" in dispatch_inputs
    assert "apply_ruleset" in dispatch_inputs
    assert dispatch_inputs["apply_ruleset"].get("type") == "boolean"
    assert dispatch_inputs["apply_ruleset"].get("default") is False

    # Top-level permissions default to empty (least privilege)
    assert workflow.get("permissions") == {}

    jobs = workflow.get("jobs") or {}
    assert {"audit-live-ruleset", "sync-main-ruleset"} <= set(jobs)

    # 1. audit-live-ruleset: read-only + issues: write for triage alerting, zero App secrets
    audit_job = jobs["audit-live-ruleset"]
    assert audit_job.get("permissions") == {"contents": "read", "issues": "write"}
    audit_dump = yaml.safe_dump(audit_job)
    assert "RULESET_SYNC_APP_ID" not in audit_dump
    assert "RULESET_SYNC_APP_PRIVATE_KEY" not in audit_dump
    assert "scripts/validate_ruleset.py --live" in audit_dump
    assert "core.setFailed" in audit_dump
    assert "has_issues" in audit_dump
    assert "GITHUB_STEP_SUMMARY" in audit_dump
    assert "ruleset-drift-triage-report" in audit_dump

    # 2. sync-main-ruleset: main-only guard, scoped push trigger, contents: read, App secrets + --apply --require-app-token
    assert "detect-sync-targets" in jobs
    detect_job = jobs["detect-sync-targets"]
    assert detect_job.get("permissions") == {"contents": "read"}
    assert detect_job.get("outputs") == {
        "ruleset_changed": "${{ steps.detect.outputs.ruleset_changed }}",
        "metadata_changed": "${{ steps.detect.outputs.metadata_changed }}",
    }

    sync_job = jobs["sync-main-ruleset"]
    assert sync_job.get("needs") == ["detect-sync-targets"]
    assert sync_job.get("permissions") == {"contents": "read"}
    sync_if = str(sync_job.get("if") or "")
    assert "!cancelled()" in sync_if
    assert "refs/heads/main" in sync_if
    assert "needs.detect-sync-targets.outputs.ruleset_changed == 'true'" in sync_if
    assert "inputs.apply_ruleset == true" in sync_if
    sync_dump = yaml.safe_dump(sync_job)
    assert "RULESET_SYNC_APP_ID" in sync_dump
    assert "RULESET_SYNC_APP_PRIVATE_KEY" in sync_dump
    assert "scripts/validate_ruleset.py --apply --require-app-token" in sync_dump

    # 3. Every GitHub Action SHA in ruleset jobs matches ci.yml
    ci_action_pins: dict[str, str] = {}
    for job in (ci_workflow.get("jobs") or {}).values():
        for step in job.get("steps") or []:
            uses = step.get("uses", "")
            if "@" in uses:
                action_name, ref = uses.split("@", 1)
                ci_action_pins[action_name] = ref

    for job_name in (
        "detect-sync-targets",
        "audit-live-ruleset",
        "sync-main-ruleset",
        "report-nightly-failures",
        "publish-remediation",
    ):
        job = jobs[job_name]
        for step in job.get("steps") or []:
            uses = step.get("uses", "")
            if "@" in uses:
                action_name, ref = uses.split("@", 1)
                if action_name == "actions/download-artifact":
                    continue
                assert action_name in ci_action_pins, (
                    f"{job_name}: action {action_name!r} is not pinned in ci.yml"
                )
                assert ref == ci_action_pins[action_name], (
                    f"{job_name}: {action_name} pinned to {ref!r}, expected {ci_action_pins[action_name]!r} from ci.yml"
                )


def test_audit_live_ruleset_triage_fallbacks_and_preflight_helper(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Verify audit-live-ruleset handles has_issues true/false/410 fail-closed and validate_ruleset --preflight reports recovery steps."""
    import json
    from unittest.mock import MagicMock

    from scripts.validate_ruleset import (
        format_preflight_report,
        preflight_repository_settings,
    )
    from scripts.validate_ruleset import main as ruleset_main

    # 1. validate_ruleset preflight helper: drifted + has_issues=false
    drifted_session = MagicMock()
    repo_resp_disabled = MagicMock()
    repo_resp_disabled.json.return_value = {"has_issues": False}
    empty_rulesets_resp = MagicMock()
    empty_rulesets_resp.json.return_value = []
    drifted_session.get.side_effect = [repo_resp_disabled, empty_rulesets_resp]

    report = preflight_repository_settings(
        "fderuiter/sortify", "tok", session=drifted_session
    )
    assert report["has_issues"] is False
    assert report["live_ruleset_ok"] is False
    assert report["live_ruleset_errors"]
    assert any("RULESET_SYNC_APP_ID" in s for s in report["recovery_steps"])
    assert any("task=ruleset-sync" in s for s in report["recovery_steps"])
    assert any(
        "gh api repos/fderuiter/sortify/rulesets" in s for s in report["recovery_steps"]
    )
    assert any("reopens" in s.lower() for s in report["recovery_steps"])
    formatted = format_preflight_report(report)
    assert "has_issues: false" in formatted
    assert "missing or drifted" in formatted
    assert "sync-main-ruleset" in formatted
    assert "gh api repos/fderuiter/sortify/rulesets" in formatted

    # 2. validate_ruleset preflight helper: compliant + has_issues=true
    canonical = json.loads(
        Path(".github/rulesets/main.json").read_text(encoding="utf-8")
    )
    ok_session = MagicMock()
    repo_resp_enabled = MagicMock()
    repo_resp_enabled.json.return_value = {"has_issues": True}
    list_resp = MagicMock()
    list_resp.json.return_value = [
        {"id": 77, "name": "Protect Main Branch", "target": "branch"}
    ]
    detail_resp = MagicMock()
    detail_resp.json.return_value = {**canonical, "id": 77}
    ok_session.get.side_effect = [repo_resp_enabled, list_resp, detail_resp]

    ok_report = preflight_repository_settings(
        "fderuiter/sortify", "tok", session=ok_session
    )
    assert ok_report["has_issues"] is True
    assert ok_report["live_ruleset_ok"] is True
    assert ok_report["recovery_steps"] == []
    assert "compliant" in format_preflight_report(ok_report)

    # 3. CLI --preflight exits 1 on drift and prints recovery guidance
    monkeypatch.setattr(
        "scripts.validate_ruleset.preflight_repository_settings",
        lambda repo, token: report,
    )
    assert ruleset_main(["--preflight", "--repo", "fderuiter/sortify"]) == 1
    cli_out = capsys.readouterr()
    assert "Repository Governance Preflight" in cli_out.out
    assert "RULESET_SYNC_APP_ID" in cli_out.out

    # 4. Runbook documents push CI trigger, CLI RULESET_ADMIN_TOKEN flow, one-time admin prerequisites, and fallback behavior
    branch_doc = Path("docs/branch_protection.md").read_text(encoding="utf-8")
    for required_token in (
        "triggered on `push` to `main`",
        "RULESET_ADMIN_TOKEN",
        'scripts/validate_ruleset.py --apply --token "$RULESET_ADMIN_TOKEN"',
        "RULESET_SYNC_APP_ID",
        "RULESET_SYNC_APP_PRIVATE_KEY",
        "task=ruleset-sync",
        "has_issues: false",
        "GITHUB_STEP_SUMMARY",
        "--preflight",
        "gh api repos/fderuiter/sortify/rulesets",
        "automatically reopens",
    ):
        assert required_token in branch_doc

    # 5. Execute audit-live-ruleset github-script in Node for has_issues true/false/410
    node = shutil.which("node")
    if node is None:
        return

    workflow = yaml.safe_load(
        Path(".github/workflows/maintenance.yml").read_text(encoding="utf-8")
    )
    audit_steps = workflow["jobs"]["audit-live-ruleset"]["steps"]
    script_step = next(
        s for s in audit_steps if "actions/github-script@" in s.get("uses", "")
    )
    script = script_step["with"]["script"]
    assert "${{" not in script

    def _run_audit_script(
        work_dir: Path,
        *,
        has_issues: bool,
        issues_410: bool = False,
        initial_issues: list[dict] | None = None,
    ) -> tuple[list[dict], str, Path]:
        work_dir.mkdir(parents=True, exist_ok=True)
        runner_temp = work_dir / "runner_temp"
        runner_temp.mkdir(parents=True, exist_ok=True)
        (runner_temp / "ruleset_audit.log").write_text(
            "ERROR: live ruleset audit (fderuiter/sortify): no branch rulesets returned by GitHub API\n",
            encoding="utf-8",
        )
        summary_file = work_dir / "step_summary.md"
        harness = (
            f"const state = {{ issues: {json.dumps(initial_issues or [])}, actions: [] }};\n"
            "const core = {\n"
            "  info: () => {},\n"
            "  warning: (m) => { state.actions.push({op: 'warning', m}); },\n"
            "  error: (m) => { state.actions.push({op: 'error', m}); },\n"
            "  setFailed: (m) => { state.actions.push({op: 'fail', m}); },\n"
            "};\n"
            "const context = { serverUrl: 'https://github.com', repo: { owner: 'fderuiter', repo: 'sortify' }, runId: 555 };\n"
            f"const hasIssues = {json.dumps(has_issues)};\n"
            f"const issues410 = {json.dumps(issues_410)};\n"
            "const err410 = () => { const e = new Error('Issues are disabled for this repo'); e.status = 410; return e; };\n"
            "const github = {\n"
            "  paginate: async (_fn, params = {}) => {\n"
            "    if (issues410) throw err410();\n"
            "    const wantedState = params.state || 'open';\n"
            "    return state.issues.filter((i) => (i.state || 'open') === wantedState);\n"
            "  },\n"
            "  rest: {\n"
            "    repos: { get: async () => ({ data: { has_issues: hasIssues } }) },\n"
            "    issues: {\n"
            "      listForRepo: async (params = {}) => {\n"
            "        if (issues410) throw err410();\n"
            "        const wantedState = params.state || 'open';\n"
            "        return { data: state.issues.filter((i) => (i.state || 'open') === wantedState) };\n"
            "      },\n"
            "      create: async (p) => { if (issues410) throw err410(); state.actions.push({op: 'create', ...p}); return { data: { number: 101 } }; },\n"
            "      createComment: async (p) => { if (issues410) throw err410(); state.actions.push({op: 'comment', ...p}); return { data: p }; },\n"
            "      update: async (p) => { if (issues410) throw err410(); state.actions.push({op: 'update', ...p}); return { data: p }; },\n"
            "    },\n"
            "  },\n"
            "};\n"
            "(async () => {\n"
            f"{script}\n"
            "  console.log(JSON.stringify(state.actions));\n"
            "})().catch((e) => { console.error(e); process.exit(1); });\n"
        )
        proc = subprocess.run(
            [node, "-e", harness],
            cwd=work_dir,
            env={
                **os.environ,
                "RUNNER_TEMP": str(runner_temp),
                "GITHUB_STEP_SUMMARY": str(summary_file),
            },
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr
        summary_text = (
            summary_file.read_text(encoding="utf-8") if summary_file.exists() else ""
        )
        return (
            json.loads(proc.stdout),
            summary_text,
            work_dir / "ruleset-triage-reports" / "ruleset-drift-triage.md",
        )

    # 5a. has_issues: true creates drift issue with live verification checklist and still fails closed
    actions_true, _, _ = _run_audit_script(tmp_path / "audit_true", has_issues=True)
    assert [a["op"] for a in actions_true] == ["create", "fail"]
    created_body = actions_true[0]["body"]
    assert "<!-- ruleset-drift-triage -->" in created_body
    assert "gh api repos/fderuiter/sortify/rulesets" in created_body
    assert "uv run python scripts/validate_ruleset.py --live" in created_body
    assert "Do not close this issue manually" in created_body

    # 5b. has_issues: false skips issues.create, writes summary + report + error annotation, and still fails closed
    actions_false, summary_false, report_false = _run_audit_script(
        tmp_path / "audit_false", has_issues=False
    )
    assert [a["op"] for a in actions_false] == ["error", "fail"]
    assert "Main Branch Ruleset Drift Detected" in summary_false
    assert "docs/branch_protection.md" in summary_false
    assert "task=ruleset-sync" in summary_false
    assert "no branch rulesets returned" in summary_false
    assert report_false.is_file()
    assert "Main Branch Ruleset Drift Detected" in report_false.read_text(
        encoding="utf-8"
    )

    # 5c. HTTP 410 falls back to summary + report + error annotation and still fails closed
    actions_410, summary_410, report_410 = _run_audit_script(
        tmp_path / "audit_410", has_issues=True, issues_410=True
    )
    assert [a["op"] for a in actions_410] == ["error", "fail"]
    assert "Main Branch Ruleset Drift Detected" in summary_410
    assert report_410.is_file()

    # 5d. has_issues: true reopens the most recent prematurely closed drift issue and posts a warning comment instead of creating a duplicate
    closed_issues = [
        {
            "number": 1499,
            "state": "closed",
            "title": "[Governance] Main branch ruleset drift detected",
            "body": "<!-- ruleset-drift-triage -->\nolder drift issue",
            "closed_at": "2026-12-10T01:00:00Z",
        },
        {
            "number": 1545,
            "state": "closed",
            "title": "[Governance] Main branch ruleset drift detected",
            "body": "<!-- ruleset-drift-triage -->\nrecent drift issue",
            "closed_at": "2026-12-17T20:36:18Z",
        },
        {
            "number": 1599,
            "state": "closed",
            "pull_request": {
                "url": "https://api.github.com/repos/fderuiter/sortify/pulls/1599"
            },
            "title": "PR mentioning marker",
            "body": "<!-- ruleset-drift-triage -->",
            "closed_at": "2026-12-17T23:59:00Z",
        },
    ]
    actions_reopen, _, _ = _run_audit_script(
        tmp_path / "audit_reopen",
        has_issues=True,
        initial_issues=closed_issues,
    )
    assert [a["op"] for a in actions_reopen] == ["update", "comment", "warning", "fail"]
    assert actions_reopen[0]["issue_number"] == 1545
    assert actions_reopen[0]["state"] == "open"
    assert "gh api repos/fderuiter/sortify/rulesets" in actions_reopen[0]["body"]
    assert actions_reopen[1]["issue_number"] == 1545
    assert "no branch rulesets returned by GitHub API" in actions_reopen[1]["body"]
    assert "gh api repos/fderuiter/sortify/rulesets" in actions_reopen[1]["body"]
    assert (
        "Reopened prematurely closed ruleset drift triage issue #1545."
        in actions_reopen[2]["m"]
    )

    # 5e. has_issues: true updates existing open drift issue in place even when closed drift issues exist
    mixed_issues = [
        *closed_issues,
        {
            "number": 1601,
            "state": "open",
            "title": "[Governance] Main branch ruleset drift detected",
            "body": "<!-- ruleset-drift-triage -->\nopen drift issue",
        },
    ]
    actions_update_open, _, _ = _run_audit_script(
        tmp_path / "audit_update_open",
        has_issues=True,
        initial_issues=mixed_issues,
    )
    assert [a["op"] for a in actions_update_open] == ["update", "fail"]
    assert actions_update_open[0]["issue_number"] == 1601
    assert "state" not in actions_update_open[0]


def test_audit_live_rulesets_error_classification_and_recovery_workflows(
    tmp_path: Path,
) -> None:
    """Verify HTTP 401/403 classification, missing/drift diagnostics, drift-issue auto-closure, and sync recovery summary."""
    import copy
    import json
    from typing import Any
    from unittest.mock import MagicMock

    import requests

    from scripts.validate_ruleset import audit_live_rulesets

    # 1. HTTP 401 -> permission_error diagnostic
    session_401 = MagicMock()
    resp_401 = MagicMock(status_code=401)
    err_401 = requests.HTTPError("401 Client Error: Unauthorized", response=resp_401)
    resp_401.raise_for_status.side_effect = err_401
    session_401.get.return_value = resp_401

    errs_401 = audit_live_rulesets("fderuiter/sortify", "bad-tok", session=session_401)
    assert len(errs_401) == 1
    assert "[permission_error]" in errs_401[0]
    assert "HTTP 401" in errs_401[0]

    # 2. HTTP 403 -> permission_error (permission or plan) diagnostic
    session_403 = MagicMock()
    resp_403 = MagicMock(status_code=403)
    err_403 = requests.HTTPError("403 Client Error: Forbidden", response=resp_403)
    resp_403.raise_for_status.side_effect = err_403
    session_403.get.return_value = resp_403

    errs_403 = audit_live_rulesets("fderuiter/sortify", "tok", session=session_403)
    assert len(errs_403) == 1
    assert "[permission_error]" in errs_403[0]
    assert "HTTP 403" in errs_403[0]
    assert "plan" in errs_403[0].lower()

    # 3. Other HTTP error (e.g. 500) -> api_error diagnostic (distinct from permission_error)
    session_500 = MagicMock()
    resp_500 = MagicMock(status_code=500)
    err_500 = requests.HTTPError("500 Server Error", response=resp_500)
    resp_500.raise_for_status.side_effect = err_500
    session_500.get.return_value = resp_500

    errs_500 = audit_live_rulesets("fderuiter/sortify", "tok", session=session_500)
    assert len(errs_500) == 1
    assert "[api_error]" in errs_500[0]
    assert "[permission_error]" not in errs_500[0]

    # 4. Empty ruleset list -> missing_ruleset diagnostic
    session_empty = MagicMock()
    resp_empty = MagicMock()
    resp_empty.json.return_value = []
    session_empty.get.return_value = resp_empty

    errs_empty = audit_live_rulesets("fderuiter/sortify", "tok", session=session_empty)
    assert len(errs_empty) == 1
    assert "[missing_ruleset]" in errs_empty[0]
    assert "no branch rulesets returned by GitHub API" in errs_empty[0]

    # 5. Mismatched live ruleset payload -> ruleset_drift diagnostic
    canonical = json.loads(
        Path(".github/rulesets/main.json").read_text(encoding="utf-8")
    )
    drifted = copy.deepcopy(canonical)
    drifted["enforcement"] = "disabled"
    session_drift = MagicMock()
    list_resp = MagicMock()
    list_resp.json.return_value = [
        {"id": 77, "name": "Protect Main Branch", "target": "branch"}
    ]
    detail_resp = MagicMock()
    detail_resp.json.return_value = {**drifted, "id": 77}
    session_drift.get.side_effect = [list_resp, detail_resp]

    errs_drift = audit_live_rulesets("fderuiter/sortify", "tok", session=session_drift)
    assert errs_drift
    assert all("[ruleset_drift]" in e for e in errs_drift)
    assert any("enforcement" in e for e in errs_drift)

    # 6. Workflow contract: sync-main-ruleset runs pre-flight credential/live-state check before apply and emits recovery guidance on failure
    workflow = yaml.safe_load(
        Path(".github/workflows/maintenance.yml").read_text(encoding="utf-8")
    )
    sync_steps = workflow["jobs"]["sync-main-ruleset"]["steps"]
    step_names = [s.get("name") for s in sync_steps]
    preflight_idx = step_names.index("Pre-Flight Credential and Live-State Check")
    apply_idx = step_names.index("Apply and Verify Main Branch Ruleset")
    recovery_idx = step_names.index("Publish Sync Recovery Guidance")
    assert preflight_idx < apply_idx < recovery_idx

    preflight_step = sync_steps[preflight_idx]
    preflight_env = preflight_step.get("env") or {}
    assert (
        preflight_env.get("RULESET_SYNC_APP_ID") == "${{ secrets.RULESET_SYNC_APP_ID }}"
    )
    assert (
        preflight_env.get("RULESET_SYNC_APP_PRIVATE_KEY")
        == "${{ secrets.RULESET_SYNC_APP_PRIVATE_KEY }}"
    )
    assert preflight_env.get("GITHUB_TOKEN") == "${{ secrets.GITHUB_TOKEN }}"
    assert preflight_env.get("GITHUB_REPOSITORY") == "${{ github.repository }}"
    preflight_run = preflight_step.get("run", "")
    assert (
        "uv run --no-sync python scripts/validate_ruleset.py --preflight || true"
        in preflight_run
    )
    assert "::error" in preflight_run
    assert "GITHUB_STEP_SUMMARY" in preflight_run
    assert "RULESET_SYNC_APP_ID" in preflight_run
    assert "RULESET_SYNC_APP_PRIVATE_KEY" in preflight_run

    apply_step = sync_steps[apply_idx]
    assert (
        "uv run --no-sync python scripts/validate_ruleset.py --apply --require-app-token"
        in apply_step.get("run", "")
    )

    recovery_summary_step = sync_steps[recovery_idx]
    assert recovery_summary_step.get("if") == "failure()"
    recovery_run = recovery_summary_step.get("run", "")
    assert "GITHUB_STEP_SUMMARY" in recovery_run
    assert "scripts/validate_ruleset.py --preflight" in recovery_run
    assert "RULESET_SYNC_APP_ID" in recovery_run
    assert "RULESET_SYNC_APP_PRIVATE_KEY" in recovery_run
    assert "missing_app_secrets" in recovery_run

    # 6b. Execute sync-main-ruleset pre-flight bash script with missing vs populated secrets
    bash = shutil.which("bash")
    if bash is not None:
        stub_bin = tmp_path / "stub_bin"
        stub_bin.mkdir(parents=True, exist_ok=True)
        uv_stub = stub_bin / "uv"
        uv_stub.write_text(
            "#!/usr/bin/env bash\n"
            "echo '## Repository Governance Preflight (`fderuiter/sortify`)'\n"
            "echo '- **Live main ruleset status**: missing or drifted'\n"
            "exit 1\n",
            encoding="utf-8",
        )
        uv_stub.chmod(0o755)

        missing_summary = tmp_path / "preflight_missing_summary.md"
        missing_output = tmp_path / "preflight_missing_output.txt"
        missing_proc = subprocess.run(
            [bash, "-e", "-c", preflight_run],
            cwd=tmp_path,
            env={
                **os.environ,
                "PATH": f"{stub_bin}{os.pathsep}{os.environ.get('PATH', '')}",
                "RULESET_SYNC_APP_ID": "",
                "RULESET_SYNC_APP_PRIVATE_KEY": "",
                "GITHUB_TOKEN": "tok",
                "GITHUB_REPOSITORY": "fderuiter/sortify",
                "GITHUB_STEP_SUMMARY": str(missing_summary),
                "GITHUB_OUTPUT": str(missing_output),
                "RUNNER_TEMP": str(tmp_path),
            },
            capture_output=True,
            text=True,
            check=False,
        )
        assert missing_proc.returncode == 1
        assert "::error" in missing_proc.stdout
        assert "RULESET_SYNC_APP_ID" in missing_proc.stdout
        assert "RULESET_SYNC_APP_PRIVATE_KEY" in missing_proc.stdout
        assert "failure_reason=missing_app_secrets" in missing_output.read_text(
            encoding="utf-8"
        )
        missing_summary_text = missing_summary.read_text(encoding="utf-8")
        assert "RULESET_SYNC_APP_ID" in missing_summary_text
        assert "RULESET_SYNC_APP_PRIVATE_KEY" in missing_summary_text
        assert (
            'validate_ruleset.py --apply --token "$RULESET_ADMIN_TOKEN"'
            in missing_summary_text
        )
        assert "gh api repos/fderuiter/sortify/rulesets" in missing_summary_text
        assert "Repository Governance Preflight" in missing_summary_text

        ok_summary = tmp_path / "preflight_ok_summary.md"
        ok_output = tmp_path / "preflight_ok_output.txt"
        ok_proc = subprocess.run(
            [bash, "-e", "-c", preflight_run],
            cwd=tmp_path,
            env={
                **os.environ,
                "PATH": f"{stub_bin}{os.pathsep}{os.environ.get('PATH', '')}",
                "RULESET_SYNC_APP_ID": "123456",
                "RULESET_SYNC_APP_PRIVATE_KEY": "stub-key",
                "GITHUB_TOKEN": "tok",
                "GITHUB_REPOSITORY": "fderuiter/sortify",
                "GITHUB_STEP_SUMMARY": str(ok_summary),
                "GITHUB_OUTPUT": str(ok_output),
                "RUNNER_TEMP": str(tmp_path),
            },
            capture_output=True,
            text=True,
            check=False,
        )
        assert ok_proc.returncode == 0, ok_proc.stderr
        assert "Repository Governance Preflight" in ok_proc.stdout
        assert "failure_reason=ok" in ok_output.read_text(encoding="utf-8")

    # 7. Workflow contract + Node execution: audit-live-ruleset auto-closes drift issue #1545 on success
    audit_steps = workflow["jobs"]["audit-live-ruleset"]["steps"]
    close_step = next(
        s for s in audit_steps if s.get("name") == "Close Resolved Drift Triage Issue"
    )
    assert close_step.get("if") == "steps.live-audit.outcome == 'success'"
    assert "actions/github-script@" in close_step.get("uses", "")
    close_script = close_step["with"]["script"]
    assert "${{" not in close_script

    node = shutil.which("node")
    if node is None:
        return

    def _run_close_script(
        work_dir: Path,
        *,
        has_issues: bool = True,
        issues_410: bool = False,
        initial_issues: list[dict[str, Any]] | None = None,
        workflow_ref: str = "refs/heads/main",
    ) -> list[dict[str, Any]]:
        work_dir.mkdir(parents=True, exist_ok=True)
        harness = (
            f"const state = {{ issues: {json.dumps(initial_issues or [])}, actions: [] }};\n"
            "const core = {\n"
            "  info: () => {},\n"
            "  warning: (m) => { state.actions.push({op: 'warning', m}); },\n"
            "  error: (m) => { state.actions.push({op: 'error', m}); },\n"
            "  setFailed: (m) => { state.actions.push({op: 'fail', m}); },\n"
            "};\n"
            "const context = { serverUrl: 'https://github.com', repo: { owner: 'fderuiter', repo: 'sortify' }, runId: 888 };\n"
            f"const hasIssues = {json.dumps(has_issues)};\n"
            f"const issues410 = {json.dumps(issues_410)};\n"
            "const err410 = () => { const e = new Error('Issues are disabled for this repo'); e.status = 410; return e; };\n"
            "const github = {\n"
            "  paginate: async () => { if (issues410) throw err410(); return state.issues; },\n"
            "  rest: {\n"
            "    repos: { get: async () => ({ data: { has_issues: hasIssues } }) },\n"
            "    issues: {\n"
            "      listForRepo: async () => { if (issues410) throw err410(); return { data: state.issues }; },\n"
            "      createComment: async (p) => { if (issues410) throw err410(); state.actions.push({op: 'comment', ...p}); return { data: p }; },\n"
            "      update: async (p) => { if (issues410) throw err410(); state.actions.push({op: 'update', ...p}); return { data: p }; },\n"
            "    },\n"
            "  },\n"
            "};\n"
            "(async () => {\n"
            "  await (async () => {\n"
            f"{close_script}\n"
            "  })();\n"
            "  console.log(JSON.stringify(state.actions));\n"
            "})().catch((e) => { console.error(e); process.exit(1); });\n"
        )
        proc = subprocess.run(
            [node, "-e", harness],
            cwd=work_dir,
            env={
                **os.environ,
                "WORKFLOW_REF": workflow_ref,
                "WORKFLOW_SHA": "abcdef123456",
                "WORKFLOW_EVENT": "schedule",
            },
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr
        return json.loads(proc.stdout)

    open_drift_issue = [
        {
            "number": 1545,
            "title": "[Governance] Main branch ruleset drift detected",
            "body": "<!-- ruleset-drift-triage -->\n## Main Branch Ruleset Drift Detected",
        }
    ]

    # 7a. Passing audit on main posts confirmation comment and closes issue #1545
    actions_close = _run_close_script(
        tmp_path / "close_ok", initial_issues=open_drift_issue
    )
    assert [a["op"] for a in actions_close] == ["comment", "update"]
    assert actions_close[0]["issue_number"] == 1545
    assert "scripts/validate_ruleset.py --live" in actions_close[0]["body"]
    assert "actions/runs/888" in actions_close[0]["body"]
    assert actions_close[1]["issue_number"] == 1545
    assert actions_close[1]["state"] == "closed"
    assert actions_close[1]["state_reason"] == "completed"

    # 7b. Passing audit outside main skips auto-close
    actions_non_main = _run_close_script(
        tmp_path / "close_non_main",
        initial_issues=open_drift_issue,
        workflow_ref="refs/heads/feature/test",
    )
    assert actions_non_main == []

    # 7c. Disabled issues (has_issues: false or HTTP 410) skips cleanly without crashing
    actions_disabled = _run_close_script(
        tmp_path / "close_disabled",
        has_issues=False,
        initial_issues=open_drift_issue,
    )
    assert actions_disabled == []

    actions_410_close = _run_close_script(
        tmp_path / "close_410",
        has_issues=True,
        issues_410=True,
        initial_issues=open_drift_issue,
    )
    assert [a["op"] for a in actions_410_close] == ["warning"]

    # 7d. No open drift issue is a clean no-op
    actions_noop = _run_close_script(tmp_path / "close_noop", initial_issues=[])
    assert actions_noop == []


def test_pytest_logreport_emits_github_error_under_cp1252_stdout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify pytest_runtest_logreport never drops ::error:: annotations when sys.__stdout__ is cp1252."""
    import io
    import sys
    from types import SimpleNamespace

    from tests.conftest import pytest_runtest_logreport

    monkeypatch.chdir(tmp_path)
    raw_buf = io.BytesIO()
    cp1252_stdout = io.TextIOWrapper(raw_buf, encoding="cp1252", errors="strict")
    monkeypatch.setattr(sys, "__stdout__", cp1252_stdout)

    fake_report = SimpleNamespace(
        failed=True,
        when="call",
        nodeid="tests/test_sample_playground.py::test_demo",
        longrepr="╭─ Rich Traceback ─╮\n│ AssertionError   │\n╰──────────────────╯",
    )
    pytest_runtest_logreport(fake_report)
    cp1252_stdout.flush()

    emitted = raw_buf.getvalue().decode("cp1252")
    assert (
        "::error:: Test Failed (call): tests/test_sample_playground.py::test_demo"
        in emitted
    )
    assert "AssertionError" in emitted
    assert (tmp_path / "pytest_failures.txt").is_file()


def test_pytest_logreport_preserves_tail_for_long_tracebacks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify long tracebacks keep the failing assertion tail within GitHub's annotation size limit."""
    import io
    import sys
    from types import SimpleNamespace

    from tests.conftest import pytest_runtest_logreport

    monkeypatch.chdir(tmp_path)
    raw_buf = io.BytesIO()
    utf8_stdout = io.TextIOWrapper(raw_buf, encoding="utf-8", errors="strict")
    monkeypatch.setattr(sys, "__stdout__", utf8_stdout)

    long_prefix = "\n".join(f"    line_{i} = {i}" for i in range(400))
    tail_error = "E   AssertionError: ModalBox overflowed with max_scroll_y=3"
    fake_report = SimpleNamespace(
        failed=True,
        when="call",
        nodeid="tests/test_tui_responsive_geometry.py::test_demo",
        longrepr=f"{long_prefix}\n{tail_error}",
    )
    pytest_runtest_logreport(fake_report)
    utf8_stdout.flush()

    emitted = raw_buf.getvalue().decode("utf-8")
    assert "...[truncated]..." in emitted
    assert "ModalBox overflowed with max_scroll_y=3" in emitted
    assert len(emitted) < 4096

    full_log = (tmp_path / "pytest_failures.txt").read_text(encoding="utf-8")
    assert "line_0 = 0" in full_log
    assert "ModalBox overflowed with max_scroll_y=3" in full_log


def test_build_and_test_linux_only_coverage_and_failure_artifacts() -> None:
    """Verify sharded build-and-test, coverage-gate, and parallel build-lite-executable contracts."""
    workflow = _load_ci_workflow()
    jobs = workflow["jobs"]
    build_job = jobs["build-and-test"]
    assert build_job.get("runs-on") == "ubuntu-latest"
    strategy = build_job.get("strategy") or {}
    assert strategy.get("fail-fast") == "${{ github.event_name == 'pull_request' }}"
    assert (strategy.get("matrix") or {}).get("shard") == [1, 2, 3, 4]
    assert _ubuntu_latest_allocations(jobs) == 12

    steps = build_job["steps"]
    by_name = {s.get("name"): s for s in steps if s.get("name")}

    linux_test = by_name["Fast Smoke Tests"]
    assert "if" not in linux_test
    assert (linux_test.get("env") or {}).get(
        "COVERAGE_FILE"
    ) == ".coverage.shard-${{ matrix.shard }}"
    linux_run = linux_test.get("run", "")
    for required_flag in (
        'python scripts/run_pytest_with_failure_dump.py -m "not slow"',
        "-n auto",
        "--shard-index=${{ matrix.shard }}",
        "--shard-count=4",
        "--cov=app",
        "--cov-branch",
        "--cov-report=",
    ):
        assert required_flag in linux_run, (
            f"Missing {required_flag!r} in Linux Fast Smoke Tests step"
        )
    assert "pytest_failures.txt" not in linux_run
    assert "Fast Smoke Tests (Cross-Platform)" not in by_name

    shard_cov_upload = by_name["Upload Coverage Shard Artifact"]
    assert "if" not in shard_cov_upload
    assert _is_pinned_action(shard_cov_upload.get("uses"), "actions/upload-artifact"), (
        "Upload Coverage Shard Artifact must use actions/upload-artifact@<40-hex-sha>, "
        f"got {shard_cov_upload.get('uses')!r}"
    )
    shard_cov_with = shard_cov_upload.get("with") or {}
    assert shard_cov_with.get("name") == "coverage-shard-${{ matrix.shard }}"
    assert shard_cov_with.get("path") == ".coverage.shard-${{ matrix.shard }}"
    assert shard_cov_with.get("include-hidden-files") is True

    fail_upload = by_name["Upload Pytest Failure Artifacts"]
    assert fail_upload.get("if") == "failure()"
    assert "actions/upload-artifact@" in fail_upload.get("uses", "")
    fail_with = fail_upload.get("with") or {}
    assert fail_with.get("name") == "pytest-failures-shard-${{ matrix.shard }}"
    assert fail_with.get("path") == "pytest_failures.txt"
    assert fail_with.get("if-no-files-found") == "ignore"

    # Coverage merging, thresholds, floors, and report upload live in coverage-gate
    cov_job = jobs["coverage-gate"]
    assert cov_job.get("runs-on") == "ubuntu-latest"
    assert cov_job.get("permissions") == {"contents": "read"}
    assert _needs_set(cov_job) == {"changes", "build-and-test"}
    cov_by_name = {s.get("name"): s for s in cov_job["steps"] if s.get("name")}

    dl_step = cov_by_name["Download Coverage Shard Artifacts"]
    assert _is_pinned_action(dl_step.get("uses"), "actions/download-artifact"), (
        "Download Coverage Shard Artifacts must use actions/download-artifact@<40-hex-sha>, "
        f"got {dl_step.get('uses')!r}"
    )
    dl_with = dl_step.get("with") or {}
    assert dl_with.get("pattern") == "coverage-shard-*"
    assert dl_with.get("merge-multiple") is True

    combine_step = cov_by_name["Combine Coverage and Enforce Threshold"]
    combine_run = combine_step.get("run", "")
    for required_cmd in (
        "uv run coverage combine",
        "uv run coverage report --fail-under=70",
        "coverage.json",
        "coverage.xml",
        "htmlcov",
    ):
        assert required_cmd in combine_run

    floor_step = cov_by_name["Check Data-Safety Coverage Floors"]
    assert "if" not in floor_step
    assert "scripts/check_coverage_floors.py coverage.json" in floor_step.get("run", "")

    cov_upload = cov_by_name["Upload Test Coverage Artifacts"]
    assert "if" not in cov_upload
    assert (cov_upload.get("with") or {}).get("name") == "test-coverage-report"

    # CLI smoke test, Lite build, and compiled smoke test live in parallel build-lite-executable
    lite_job = jobs["build-lite-executable"]
    assert (
        lite_job.get("uses") == "./.github/workflows/reusable-build-lite-executable.yml"
    )
    assert (lite_job.get("with") or {}).get("runs-on") == "ubuntu-latest"
    assert "steps" not in lite_job
    assert _effective_runs_on(lite_job) == "ubuntu-latest"
    assert lite_job.get("permissions") == {"contents": "read"}
    assert _needs_set(lite_job) == {"changes"}
    lite_by_name = {
        s.get("name"): s for s in _resolve_job_steps(lite_job) if s.get("name")
    }
    for required_step in (
        "CLI Smoke Tests",
        "Build executable (Lite)",
        "Verify compiled executable (Smoke Test)",
    ):
        assert required_step in lite_by_name
        assert "if" not in lite_by_name[required_step]
        assert required_step not in by_name

    smoke_step = lite_by_name["Verify compiled executable (Smoke Test)"]
    assert (
        smoke_step.get("run", "").strip()
        == "python scripts/verify_compiled_executable.py"
    )
    assert "shell" not in smoke_step


def test_scheduled_cross_os_tests_workflow_runs_full_non_slow_suite_without_coverage() -> (
    None
):
    """Verify maintenance.yml shards cross-os-tests without coverage and decouples cross-os-lite-smoke."""
    path = Path(".github/workflows/maintenance.yml")
    assert path.exists(), "Missing .github/workflows/maintenance.yml"
    workflow = yaml.safe_load(path.read_text(encoding="utf-8"))

    triggers = workflow.get("on") or workflow.get(True) or {}
    assert "schedule" in triggers and triggers["schedule"]
    assert "workflow_dispatch" in triggers
    assert workflow.get("permissions") == {}
    assert "concurrency" in workflow

    jobs = workflow.get("jobs") or {}
    assert "cross-os-tests" in jobs
    job = jobs["cross-os-tests"]
    assert job.get("permissions") == {"contents": "read"}
    assert job.get("runs-on") == "${{ matrix.os }}"
    assert job.get("timeout-minutes") == 45
    strategy = job.get("strategy") or {}
    assert strategy.get("fail-fast") is False
    matrix = strategy.get("matrix") or {}
    assert matrix.get("os") == ["windows-latest", "macos-latest"]
    assert matrix.get("shard") == [1, 2, 3, 4]

    steps = job.get("steps") or []
    checkout_step = next(
        (s for s in steps if "actions/checkout@" in s.get("uses", "")), None
    )
    assert checkout_step is not None
    assert (checkout_step.get("with") or {}).get("persist-credentials") is False

    sync_step = next(
        (s for s in steps if s.get("uses") == "./.github/actions/setup-python-uv"),
        None,
    )
    assert sync_step is not None
    sync_with = sync_step.get("with") or {}
    assert sync_with.get("cache-suffix") == "dev"
    assert sync_with.get("sync-args") == "--group dev"

    test_step = next(
        (s for s in steps if s.get("name") == "Run Full Non-Slow Test Suite"), None
    )
    assert test_step is not None
    test_run = test_step.get("run", "")
    assert (
        'python scripts/run_pytest_with_failure_dump.py -m "not slow" -n auto '
        "--shard-index=${{ matrix.shard }} --shard-count=4 tests/" in test_run
    )
    assert "pytest_failures.txt" not in test_run
    assert "--cov" not in test_run

    step_names = {s.get("name") for s in steps}
    for decoupled_smoke in (
        "CLI Smoke Tests",
        "Build executable (Lite)",
        "Verify compiled executable (Smoke Test)",
    ):
        assert decoupled_smoke not in step_names, (
            f"maintenance.yml cross-os-tests should not couple {decoupled_smoke!r}"
        )

    fail_upload = next(
        (s for s in steps if "actions/upload-artifact@" in s.get("uses", "")),
        None,
    )
    assert fail_upload is not None
    fail_upload_if = str(fail_upload.get("if") or "")
    assert "failure()" in fail_upload_if
    assert "cancelled()" in fail_upload_if
    fail_with = fail_upload.get("with") or {}
    assert (
        fail_with.get("name")
        == "scheduled-pytest-failures-${{ matrix.os }}-shard-${{ matrix.shard }}"
    )
    assert fail_with.get("path") == "pytest_failures.txt"
    assert fail_with.get("if-no-files-found") == "ignore"

    assert "cross-os-lite-smoke" in jobs
    smoke_job = jobs["cross-os-lite-smoke"]
    assert smoke_job.get("if") == job.get("if")
    assert smoke_job.get("permissions") == {"contents": "read"}
    assert (
        smoke_job.get("uses")
        == "./.github/workflows/reusable-build-lite-executable.yml"
    )
    assert (smoke_job.get("with") or {}).get("runs-on") == "${{ matrix.os }}"
    assert "steps" not in smoke_job
    assert _effective_runs_on(smoke_job) == "${{ matrix.os }}"
    assert _resolve_reusable_job(smoke_job).get("timeout-minutes") == 30
    smoke_strategy = smoke_job.get("strategy") or {}
    assert smoke_strategy.get("fail-fast") is False
    assert (smoke_strategy.get("matrix") or {}).get("os") == [
        "windows-latest",
        "macos-latest",
    ]
    assert "shard" not in (smoke_strategy.get("matrix") or {})

    smoke_steps = _resolve_job_steps(smoke_job)
    smoke_checkout = next(
        (s for s in smoke_steps if "actions/checkout@" in s.get("uses", "")), None
    )
    assert smoke_checkout is not None
    assert (smoke_checkout.get("with") or {}).get("persist-credentials") is False

    smoke_sync = next(
        (
            s
            for s in smoke_steps
            if s.get("uses") == "./.github/actions/setup-python-uv"
        ),
        None,
    )
    assert smoke_sync is not None
    smoke_sync_with = smoke_sync.get("with") or {}
    assert smoke_sync_with.get("cache-suffix") == "build"
    assert smoke_sync_with.get("sync-args") == "--no-dev --group build"

    smoke_runs = "\n".join(s.get("run", "") for s in smoke_steps)
    for required_cmd in (
        "scripts/test_cli.py",
        "scripts/build.py --lite",
        "scripts/verify_compiled_executable.py",
    ):
        assert required_cmd in smoke_runs, (
            f"maintenance.yml cross-os-lite-smoke missing {required_cmd!r}"
        )


def test_cross_platform_marker_registered_and_tui_xdist_groups_balanced() -> None:
    """Verify cross_platform marker is registered, documented in AGENTS.md, and TUI xdist groups are split."""
    import re

    pyproject = tomllib.loads(Path("pyproject.toml").read_text(encoding="utf-8"))
    markers = pyproject["tool"]["pytest"]["ini_options"]["markers"]
    assert any(m.startswith("cross_platform:") for m in markers), (
        "pyproject.toml must register the 'cross_platform' pytest marker"
    )

    agents_md = Path("AGENTS.md").read_text(encoding="utf-8")
    assert 'pytest -m "cross_platform and not slow"' in agents_md

    monolithic_tui = []
    tui_groups: set[str] = set()
    cross_platform_files: list[str] = []
    monolithic_re = re.compile(r'pytest\.mark\.xdist_group\(name=["\']tui["\']\)')
    for path in sorted(Path("tests").glob("test_*.py")):
        if path.name == "test_ci_workflow.py":
            continue
        text = path.read_text(encoding="utf-8")
        if monolithic_re.search(text):
            monolithic_tui.append(path.name)
        for match in re.finditer(r'xdist_group\(name="(tui_[^"]+)"\)', text):
            tui_groups.add(match.group(1))
        if "pytest.mark.cross_platform" in text:
            cross_platform_files.append(path.name)

    assert not monolithic_tui, (
        f"Monolithic xdist_group(name='tui') must be split into per-area groups: {monolithic_tui}"
    )
    assert len(tui_groups) >= 5, (
        f"Expected at least 5 balanced per-area TUI xdist groups, found {sorted(tui_groups)}"
    )
    assert len(cross_platform_files) >= 25, (
        f"Expected curated OS-sensitive cross_platform modules, found {len(cross_platform_files)}"
    )


def test_detect_ci_changes_path_classification_and_fail_closed() -> None:
    """Verify scripts/detect_ci_changes.py uses an explicit safe-docs allowlist and fails closed on unknown paths."""
    from scripts.detect_ci_changes import classify_changed_paths, detect_ci_changes

    # Verified safe-docs-only PR skips tests, heavy, offline, lite, and readme_lint
    safe_docs_only = classify_changed_paths(["CHANGELOG.md", "AGENTS.md", "mkdocs.yml"])
    assert safe_docs_only["run_tests"] is False
    assert safe_docs_only["run_heavy"] is False
    assert safe_docs_only["run_offline"] is False
    assert safe_docs_only["run_lite"] is False
    assert safe_docs_only["run_readme_lint"] is False

    # README-only and root governance Markdown PRs run readme_lint only
    for readme_paths in (
        ["README.md", "docs/assets/hero-banner.svg"],
        ["CONTRIBUTING.md"],
        ["SECURITY.md"],
        ["ACCESSIBILITY.md"],
        ["CODE_OF_CONDUCT.md"],
    ):
        readme_only = classify_changed_paths(readme_paths)
        assert readme_only["readme"] is True, readme_paths
        assert readme_only["run_readme_lint"] is True, readme_paths
        assert readme_only["run_tests"] is False, readme_paths
        assert readme_only["run_heavy"] is False, readme_paths
        assert readme_only["run_offline"] is False, readme_paths
        assert readme_only["run_lite"] is False, readme_paths

    # docs/index.md is both a unified Markdown lint target and a bundled docs asset
    docs_index_pr = classify_changed_paths(["docs/index.md"])
    assert docs_index_pr["readme"] is True
    assert docs_index_pr["run_readme_lint"] is True
    assert docs_index_pr["run_lite"] is True
    assert docs_index_pr["run_tests"] is False
    assert docs_index_pr["run_heavy"] is False
    assert docs_index_pr["run_offline"] is False

    # Checked-in assets bundled into the executable must trigger executable build verification
    bundled_doc_pr = classify_changed_paths(["docs/user_guide.md"])
    assert bundled_doc_pr["run_lite"] is True
    assert bundled_doc_pr["run_tests"] is False
    assert bundled_doc_pr["run_heavy"] is False
    assert bundled_doc_pr["run_offline"] is False

    bundled_diagram_pr = classify_changed_paths(
        ["docs/assets/diagrams/architecture.svg"]
    )
    assert bundled_diagram_pr["run_lite"] is True
    assert bundled_diagram_pr["run_tests"] is False
    assert bundled_diagram_pr["run_heavy"] is False
    assert bundled_diagram_pr["run_offline"] is False

    license_pr = classify_changed_paths(["LICENSE"])
    assert license_pr["ml_or_packaging"] is True
    assert license_pr["run_tests"] is True
    assert license_pr["run_heavy"] is True
    assert license_pr["run_offline"] is True
    assert license_pr["run_lite"] is True

    # Release tooling and packaging workflow changes must trigger full packaging coverage
    for release_path in (
        ".github/workflows/release.yml",
        ".github/workflows/ci.yml",
        ".github/workflows/maintenance.yml",
        ".github/actions/setup-python-uv/action.yml",
        "scripts/check_release_changes.py",
        "scripts/windows_pe_utils.py",
        "scripts/verify_pe_dependencies.py",
    ):
        rel_flags = classify_changed_paths([release_path])
        assert rel_flags["ml_or_packaging"] is True, release_path
        assert rel_flags["run_tests"] is True, release_path
        assert rel_flags["run_heavy"] is True, release_path
        assert rel_flags["run_offline"] is True, release_path
        assert rel_flags["run_lite"] is True, release_path

    # Core app code PR runs tests, skips heavy/offline/lite
    code_pr = classify_changed_paths(["app/core/sorter.py", "tests/test_sorter.py"])
    assert code_pr["code"] is True
    assert code_pr["tests"] is True
    assert code_pr["run_tests"] is True
    assert code_pr["run_lite"] is False
    assert code_pr["run_heavy"] is False
    assert code_pr["run_offline"] is False

    # CLI PR runs tests + lite, skips heavy/offline
    cli_pr = classify_changed_paths(["app/main.py"])
    assert cli_pr["code"] is True
    assert cli_pr["cli"] is True
    assert cli_pr["run_tests"] is True
    assert cli_pr["run_lite"] is True
    assert cli_pr["run_heavy"] is False
    assert cli_pr["run_offline"] is False

    # ML/packaging PR runs everything including heavy + offline + lite
    ml_pr = classify_changed_paths(["pyproject.toml", "uv.lock"])
    assert ml_pr["ml_or_packaging"] is True
    assert ml_pr["run_tests"] is True
    assert ml_pr["run_heavy"] is True
    assert ml_pr["run_offline"] is True
    assert ml_pr["run_lite"] is True

    # Unknown / unrecognized paths must fail closed (both alone and mixed with safe docs)
    for unknown_paths in (
        ["unrecognized_manifest.yaml"],
        ["README.md", "new_assets/runtime_blob.bin"],
    ):
        unknown_flags = classify_changed_paths(unknown_paths)
        assert unknown_flags["run_tests"] is True, unknown_paths
        assert unknown_flags["run_heavy"] is True, unknown_paths
        assert unknown_flags["run_offline"] is True, unknown_paths
        assert unknown_flags["run_lite"] is True, unknown_paths
        assert unknown_flags["run_readme_lint"] is True, unknown_paths

    # Non-PR events (merge_group, workflow_dispatch) fail closed and run all gates
    for event_name in ("merge_group", "workflow_dispatch", "push"):
        flags = detect_ci_changes(
            {"EVENT_NAME": event_name, "BASE_SHA": "", "HEAD_SHA": ""}
        )
        assert flags["run_tests"] is True
        assert flags["run_heavy"] is True
        assert flags["run_offline"] is True
        assert flags["run_lite"] is True
        assert flags["run_readme_lint"] is True

    # PR event with missing SHAs fails closed
    missing_sha_flags = detect_ci_changes(
        {"EVENT_NAME": "pull_request", "BASE_SHA": "", "HEAD_SHA": ""}
    )
    assert missing_sha_flags["run_tests"] is True
    assert missing_sha_flags["run_heavy"] is True
    assert missing_sha_flags["run_offline"] is True
    assert missing_sha_flags["run_lite"] is True


def test_required_ci_gate_script_allows_intentional_skips_and_fails_closed() -> None:
    """Execute the Required CI github-script gate under node to verify intentional skips pass and failures/unexpected skips/missing jobs fail."""
    import json

    node = shutil.which("node")
    if node is None:
        pytest.skip("node not available in sandbox")

    workflow = _load_ci_workflow()
    gate_step = next(
        s
        for s in workflow["jobs"]["required-ci"]["steps"]
        if "actions/github-script@" in s.get("uses", "")
    )
    script = gate_step["with"]["script"]

    def _run_gate(
        needs_results: dict,
        changes_outputs: dict,
        *,
        event_name: str = "pull_request",
    ) -> tuple[int, str]:
        harness = (
            "let failedMsg = null;\n"
            "const core = { setFailed: (m) => { failedMsg = m; } };\n"
            f"{script}\n"
            "if (failedMsg !== null) { console.error(failedMsg); process.exit(1); }\n"
        )
        env = {
            **os.environ,
            "EVENT_NAME": event_name,
            "NEEDS_RESULTS_JSON": json.dumps(needs_results),
            "CHANGES_OUTPUTS_JSON": json.dumps(changes_outputs),
        }
        proc = subprocess.run(
            [node, "-e", harness],
            capture_output=True,
            text=True,
            env=env,
            check=False,
        )
        return proc.returncode, proc.stdout + proc.stderr

    # 1. Docs-only PR: intentionally skipped jobs pass when dependency-review succeeds
    rc, out = _run_gate(
        {
            "changes": {"result": "success"},
            "static-checks": {"result": "success"},
            "dependency-review": {"result": "success"},
            "build-and-test": {"result": "skipped"},
            "cross-os-smoke": {"result": "skipped"},
            "coverage-gate": {"result": "skipped"},
            "build-lite-executable": {"result": "skipped"},
            "heavy-tests": {"result": "skipped"},
            "verify-offline-bundle": {"result": "skipped"},
        },
        {
            "run_tests": "false",
            "run_lite": "false",
            "run_heavy": "false",
            "run_offline": "false",
        },
    )
    assert rc == 0, f"Expected intentional skips to pass, got: {out}"

    # 2. Unexpected skip when flag is 'true' fails closed
    rc, out = _run_gate(
        {
            "changes": {"result": "success"},
            "static-checks": {"result": "success"},
            "dependency-review": {"result": "success"},
            "build-and-test": {"result": "skipped"},
            "cross-os-smoke": {"result": "skipped"},
            "coverage-gate": {"result": "skipped"},
            "build-lite-executable": {"result": "success"},
            "heavy-tests": {"result": "skipped"},
            "verify-offline-bundle": {"result": "skipped"},
        },
        {
            "run_tests": "true",
            "run_lite": "true",
            "run_heavy": "false",
            "run_offline": "false",
        },
    )
    assert rc != 0
    assert "build-and-test: skipped" in out
    assert "cross-os-smoke: skipped" in out

    # 3. Any failure or skipped static-checks fails closed
    rc, out = _run_gate(
        {
            "changes": {"result": "success"},
            "static-checks": {"result": "skipped"},
            "dependency-review": {"result": "success"},
            "build-and-test": {"result": "success"},
            "cross-os-smoke": {"result": "success"},
            "coverage-gate": {"result": "success"},
            "build-lite-executable": {"result": "success"},
            "heavy-tests": {"result": "success"},
            "verify-offline-bundle": {"result": "success"},
        },
        {
            "run_tests": "true",
            "run_lite": "true",
            "run_heavy": "true",
            "run_offline": "true",
        },
    )
    assert rc != 0
    assert "static-checks: skipped" in out

    # 4. Missing planned job in needsResults fails closed
    rc, out = _run_gate(
        {
            "changes": {"result": "success"},
            "static-checks": {"result": "success"},
            "dependency-review": {"result": "success"},
            "cross-os-smoke": {"result": "success"},
            "coverage-gate": {"result": "success"},
            "build-lite-executable": {"result": "success"},
            "heavy-tests": {"result": "success"},
            "verify-offline-bundle": {"result": "success"},
        },
        {
            "run_tests": "true",
            "run_lite": "true",
            "run_heavy": "true",
            "run_offline": "true",
        },
    )
    assert rc != 0
    assert "build-and-test: missing" in out

    # 5. Empty needsResults fails closed
    rc, out = _run_gate({}, {})
    assert rc != 0
    assert "static-checks: missing" in out

    # 6. Failed changes job disallows gated skips
    rc, out = _run_gate(
        {
            "changes": {"result": "failure"},
            "static-checks": {"result": "success"},
            "dependency-review": {"result": "skipped"},
            "build-and-test": {"result": "skipped"},
            "cross-os-smoke": {"result": "skipped"},
            "coverage-gate": {"result": "skipped"},
            "build-lite-executable": {"result": "skipped"},
            "heavy-tests": {"result": "skipped"},
            "verify-offline-bundle": {"result": "skipped"},
        },
        {
            "run_tests": "false",
            "run_lite": "false",
            "run_heavy": "false",
            "run_offline": "false",
        },
    )
    assert rc != 0
    assert "changes: failure" in out
    assert "build-and-test: skipped" in out

    # 7. dependency-review skipped on pull_request fails closed
    rc, out = _run_gate(
        {
            "changes": {"result": "success"},
            "static-checks": {"result": "success"},
            "dependency-review": {"result": "skipped"},
            "build-and-test": {"result": "success"},
            "cross-os-smoke": {"result": "success"},
            "coverage-gate": {"result": "success"},
            "build-lite-executable": {"result": "success"},
            "heavy-tests": {"result": "success"},
            "verify-offline-bundle": {"result": "success"},
        },
        {
            "run_tests": "true",
            "run_lite": "true",
            "run_heavy": "true",
            "run_offline": "true",
        },
        event_name="pull_request",
    )
    assert rc != 0
    assert "dependency-review: skipped" in out

    # 8. dependency-review skipped on non-PR events passes (merge_group, workflow_dispatch, push)
    for non_pr_event in ("merge_group", "workflow_dispatch", "push"):
        rc, out = _run_gate(
            {
                "changes": {"result": "success"},
                "static-checks": {"result": "success"},
                "dependency-review": {"result": "skipped"},
                "build-and-test": {"result": "success"},
                "cross-os-smoke": {"result": "success"},
                "coverage-gate": {"result": "success"},
                "build-lite-executable": {"result": "success"},
                "heavy-tests": {"result": "success"},
                "verify-offline-bundle": {"result": "success"},
            },
            {
                "run_tests": "true",
                "run_lite": "true",
                "run_heavy": "true",
                "run_offline": "true",
            },
            event_name=non_pr_event,
        )
        assert rc == 0, (
            f"Expected dependency-review skip on {non_pr_event} to pass, got: {out}"
        )

    # 9. dependency-review skipped with empty/missing EVENT_NAME fails closed
    rc, out = _run_gate(
        {
            "changes": {"result": "success"},
            "static-checks": {"result": "success"},
            "dependency-review": {"result": "skipped"},
            "build-and-test": {"result": "success"},
            "cross-os-smoke": {"result": "success"},
            "coverage-gate": {"result": "success"},
            "build-lite-executable": {"result": "success"},
            "heavy-tests": {"result": "success"},
            "verify-offline-bundle": {"result": "success"},
        },
        {
            "run_tests": "true",
            "run_lite": "true",
            "run_heavy": "true",
            "run_offline": "true",
        },
        event_name="",
    )
    assert rc != 0
    assert "dependency-review: skipped" in out

    # 10. Routine push to main intentionally skipping optional jobs passes
    rc, out = _run_gate(
        {
            "changes": {"result": "success"},
            "static-checks": {"result": "success"},
            "dependency-review": {"result": "skipped"},
            "build-and-test": {"result": "success"},
            "cross-os-smoke": {"result": "success"},
            "coverage-gate": {"result": "success"},
            "build-lite-executable": {"result": "skipped"},
            "heavy-tests": {"result": "skipped"},
            "verify-offline-bundle": {"result": "skipped"},
        },
        {
            "run_tests": "true",
            "run_lite": "false",
            "run_heavy": "false",
            "run_offline": "false",
        },
        event_name="push",
    )
    assert rc == 0, f"Expected scoped main push skips to pass, got: {out}"

    # 11. Push to main with unexpected skip of an enabled optional job fails closed
    rc, out = _run_gate(
        {
            "changes": {"result": "success"},
            "static-checks": {"result": "success"},
            "dependency-review": {"result": "skipped"},
            "build-and-test": {"result": "success"},
            "cross-os-smoke": {"result": "success"},
            "coverage-gate": {"result": "success"},
            "build-lite-executable": {"result": "skipped"},
            "heavy-tests": {"result": "skipped"},
            "verify-offline-bundle": {"result": "skipped"},
        },
        {
            "run_tests": "true",
            "run_lite": "true",
            "run_heavy": "false",
            "run_offline": "false",
        },
        event_name="push",
    )
    assert rc != 0
    assert "build-lite-executable: skipped" in out


def test_ci_cross_os_smoke_job_gates_prs_on_windows_and_macos() -> None:
    """Verify ci.yml defines cross-os-smoke on windows-latest and macos-latest and wires it into required-ci."""
    workflow = _load_ci_workflow()
    jobs = workflow.get("jobs") or {}
    assert "cross-os-smoke" in jobs, "Missing 'cross-os-smoke' job in ci.yml"

    job = jobs["cross-os-smoke"]
    assert _needs_set(job) == {"changes"}
    assert job.get("if") == "needs.changes.outputs.run_tests == 'true'"
    assert job.get("runs-on") == "${{ matrix.os }}"
    assert job.get("permissions") == {"contents": "read"}
    assert job.get("timeout-minutes") is not None

    strategy = job.get("strategy") or {}
    assert strategy.get("fail-fast") == "${{ github.event_name == 'pull_request' }}"
    assert (strategy.get("matrix") or {}).get("os") == [
        "windows-latest",
        "macos-latest",
    ]

    steps = job.get("steps") or []
    test_step = next(
        (s for s in steps if s.get("name") == "Cross-Platform Smoke Tests"), None
    )
    assert test_step is not None
    run_cmd = test_step.get("run", "")
    assert 'pytest_with_failure_dump.py -m "cross_platform and not slow"' in run_cmd
    assert "-n auto tests/" in run_cmd

    fail_upload = next(
        (s for s in steps if "actions/upload-artifact@" in s.get("uses", "")), None
    )
    assert fail_upload is not None
    assert fail_upload.get("if") == "failure()"
    fail_with = fail_upload.get("with") or {}
    assert fail_with.get("path") == "pytest_failures.txt"
    assert fail_with.get("retention-days") == 7

    req_job = jobs["required-ci"]
    assert "cross-os-smoke" in _needs_set(req_job)


def test_maintenance_nightly_failure_reporter_and_link_audit_artifact(tmp_path) -> None:
    """Verify maintenance.yml captures link-audit logs and manages deduplicated nightly triage issues."""
    import json

    path = Path(".github/workflows/maintenance.yml")
    workflow = yaml.safe_load(path.read_text(encoding="utf-8"))
    jobs = workflow.get("jobs") or {}

    link_job = jobs["link-audit"]
    assert link_job.get("permissions") == {"contents": "read"}
    link_steps = link_job.get("steps") or []
    link_run_step = next(
        (s for s in link_steps if "scripts/validate_links.py" in s.get("run", "")),
        None,
    )
    assert link_run_step is not None
    assert "set -o pipefail" in link_run_step.get("run", "")
    assert "tee link_audit.log" in link_run_step.get("run", "")

    link_upload = next(
        (s for s in link_steps if "actions/upload-artifact@" in s.get("uses", "")),
        None,
    )
    assert link_upload is not None
    assert link_upload.get("if") == "failure()"
    assert (link_upload.get("with") or {}).get("name") == "link-audit-failure-log"
    assert (link_upload.get("with") or {}).get("path") == "link_audit.log"
    assert (link_upload.get("with") or {}).get("retention-days") == 7

    assert "report-nightly-failures" in jobs
    rep_job = jobs["report-nightly-failures"]
    assert rep_job.get("runs-on") == "ubuntu-latest"
    assert rep_job.get("timeout-minutes") is not None
    assert rep_job.get("permissions") == {"issues": "write"}
    assert _needs_set(rep_job) == {
        "cross-os-tests",
        "cross-os-lite-smoke",
        "link-audit",
    }
    rep_if = str(rep_job.get("if") or "")
    assert "always()" in rep_if
    assert "needs.cross-os-tests.result != 'skipped'" in rep_if
    assert "needs.cross-os-lite-smoke.result != 'skipped'" in rep_if
    assert "needs.link-audit.result != 'skipped'" in rep_if

    rep_steps = rep_job.get("steps") or []
    assert not any("actions/checkout@" in s.get("uses", "") for s in rep_steps)
    assert not any("setup-python-uv" in s.get("uses", "") for s in rep_steps)
    script_step = next(
        (s for s in rep_steps if "actions/github-script@" in s.get("uses", "")), None
    )
    assert script_step is not None
    script_env = script_step.get("env") or {}
    assert (
        script_env.get("CROSS_OS_LITE_SMOKE_RESULT")
        == "${{ needs.cross-os-lite-smoke.result }}"
    )
    script = (script_step.get("with") or {}).get("script", "")
    assert "${{" not in script
    assert "<!-- nightly-cross-os-triage -->" in script
    assert "<!-- nightly-cross-os-lite-smoke-triage -->" in script
    assert "<!-- nightly-link-audit-triage -->" in script
    assert "has_issues" in script
    assert "GITHUB_STEP_SUMMARY" in script

    rep_upload = next(
        (s for s in rep_steps if "actions/upload-artifact@" in s.get("uses", "")),
        None,
    )
    assert rep_upload is not None
    assert (rep_upload.get("with") or {}).get("name") == "nightly-triage-reports"
    assert (rep_upload.get("with") or {}).get("path") == "nightly-triage-reports/"
    assert (rep_upload.get("with") or {}).get("retention-days") == 7

    node = shutil.which("node")
    if node is None:
        return

    log_dir = tmp_path / "nightly-artifacts" / "link-audit"
    log_dir.mkdir(parents=True)
    (log_dir / "link_audit.log").write_text(
        "[FAIL] https://broken.test\n", encoding="utf-8"
    )
    cross_os_win_shard = (
        tmp_path
        / "nightly-artifacts"
        / "cross-os"
        / "scheduled-pytest-failures-windows-latest-shard-2"
    )
    cross_os_win_shard.mkdir(parents=True)
    (cross_os_win_shard / "pytest_failures.txt").write_text(
        "FAILED tests/test_core.py::test_windows_path\n", encoding="utf-8"
    )
    cross_os_mac_shard = (
        tmp_path
        / "nightly-artifacts"
        / "cross-os"
        / "scheduled-pytest-failures-macos-latest-shard-4"
    )
    cross_os_mac_shard.mkdir(parents=True)
    (cross_os_mac_shard / "pytest_failures.txt").write_text(
        "FAILED tests/test_core.py::test_macos_case\n", encoding="utf-8"
    )

    def _run_reporter(
        env_overrides: dict[str, str],
        initial_issues: list[dict],
        *,
        has_issues: bool = True,
        issues_410: bool = False,
        summary_file: Path | None = None,
    ) -> list[dict]:
        harness = (
            "const state = { issues: "
            + json.dumps(initial_issues)
            + ", actions: [] };\n"
            "const core = {\n"
            "  info: () => {},\n"
            "  warning: (m) => { state.actions.push({op:'warning', m}); },\n"
            "  setFailed: (m) => { state.actions.push({op:'fail', m}); },\n"
            "};\n"
            "const context = { serverUrl: 'https://github.com', repo: { owner: 'fderuiter', repo: 'sortify' }, runId: 999 };\n"
            f"const hasIssues = {json.dumps(has_issues)};\n"
            f"const issues410 = {json.dumps(issues_410)};\n"
            "const err410 = () => { const e = new Error('Issues are disabled'); e.status = 410; return e; };\n"
            "const github = {\n"
            "  paginate: async () => { if (issues410) throw err410(); return state.issues; },\n"
            "  rest: {\n"
            "    repos: { get: async () => ({ data: { has_issues: hasIssues } }) },\n"
            "    issues: {\n"
            "      listForRepo: async () => { if (issues410) throw err410(); return { data: state.issues }; },\n"
            "      create: async (p) => { if (issues410) throw err410(); const n = 100 + state.issues.length; state.actions.push({op:'create', ...p}); return { data: { number: n } }; },\n"
            "      update: async (p) => { if (issues410) throw err410(); state.actions.push({op:'update', ...p}); return { data: p }; },\n"
            "      createComment: async (p) => { if (issues410) throw err410(); state.actions.push({op:'comment', ...p}); return { data: p }; },\n"
            "    },\n"
            "  },\n"
            "};\n"
            "(async () => {\n"
            f"{script}\n"
            "  console.log(JSON.stringify(state.actions));\n"
            "})().catch((e) => { console.error(e); process.exit(1); });\n"
        )
        run_env = {**os.environ, **env_overrides}
        if summary_file is not None:
            run_env["GITHUB_STEP_SUMMARY"] = str(summary_file)
        proc = subprocess.run(
            [node, "-e", harness],
            cwd=tmp_path,
            env=run_env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr
        return json.loads(proc.stdout)

    # 1. Failure opens deduplicated triage issue with marker and log excerpt when has_issues is true
    actions = _run_reporter(
        {
            "CROSS_OS_RESULT": "skipped",
            "LINK_AUDIT_RESULT": "failure",
            "WORKFLOW_REF": "refs/heads/main",
            "WORKFLOW_EVENT": "schedule",
            "WORKFLOW_SHA": "abcdef1234567890",
        },
        [],
        has_issues=True,
    )
    assert len(actions) == 1
    assert actions[0]["op"] == "create"
    assert "<!-- nightly-link-audit-triage -->" in actions[0]["body"]
    assert "[FAIL] https://broken.test" in actions[0]["body"]

    # 2. Subsequent passing run on main posts recovery comment and closes issue when has_issues is true
    actions_recover = _run_reporter(
        {
            "CROSS_OS_RESULT": "skipped",
            "LINK_AUDIT_RESULT": "success",
            "WORKFLOW_REF": "refs/heads/main",
            "WORKFLOW_EVENT": "schedule",
            "WORKFLOW_SHA": "1234567890abcdef",
        },
        [
            {
                "number": 42,
                "title": "[Nightly] Live external link audit failed",
                "body": "<!-- nightly-link-audit-triage -->\nfailed",
            }
        ],
        has_issues=True,
    )
    assert [a["op"] for a in actions_recover] == ["comment", "update"]
    assert actions_recover[1]["issue_number"] == 42
    assert actions_recover[1]["state"] == "closed"

    # 3. When has_issues is false, writes failure excerpts for sharded cross-os-tests, cross-os-lite-smoke, and link-audit to GITHUB_STEP_SUMMARY without calling issues.create
    summary_false = tmp_path / "nightly_summary_false.md"
    actions_disabled = _run_reporter(
        {
            "CROSS_OS_RESULT": "failure",
            "CROSS_OS_LITE_SMOKE_RESULT": "failure",
            "LINK_AUDIT_RESULT": "failure",
            "WORKFLOW_REF": "refs/heads/main",
            "WORKFLOW_EVENT": "schedule",
            "WORKFLOW_SHA": "abcdef1234567890",
        },
        [],
        has_issues=False,
        summary_file=summary_false,
    )
    assert all(a["op"] == "warning" for a in actions_disabled)
    assert len(actions_disabled) == 3
    summary_text = summary_false.read_text(encoding="utf-8")
    assert "Nightly Cross-OS Test Suite Failure" in summary_text
    assert "scheduled-pytest-failures-windows-latest-shard-2" in summary_text
    assert "FAILED tests/test_core.py::test_windows_path" in summary_text
    assert "scheduled-pytest-failures-macos-latest-shard-4" in summary_text
    assert "FAILED tests/test_core.py::test_macos_case" in summary_text
    assert "Nightly Cross-OS Lite Smoke Failure" in summary_text
    assert "Nightly Live External Link Audit Failure" in summary_text
    assert "[FAIL] https://broken.test" in summary_text
    assert (tmp_path / "nightly-triage-reports" / "cross-os-tests-triage.md").is_file()
    assert (
        tmp_path / "nightly-triage-reports" / "cross-os-lite-smoke-triage.md"
    ).is_file()
    assert (tmp_path / "nightly-triage-reports" / "link-audit-triage.md").is_file()

    # 4. HTTP 410 from GitHub Issues API falls back cleanly to GITHUB_STEP_SUMMARY
    summary_410 = tmp_path / "nightly_summary_410.md"
    actions_410 = _run_reporter(
        {
            "CROSS_OS_RESULT": "skipped",
            "LINK_AUDIT_RESULT": "failure",
            "WORKFLOW_REF": "refs/heads/main",
            "WORKFLOW_EVENT": "schedule",
            "WORKFLOW_SHA": "abcdef1234567890",
        },
        [],
        has_issues=True,
        issues_410=True,
        summary_file=summary_410,
    )
    assert all(a["op"] == "warning" for a in actions_410)
    assert not any(a["op"] == "create" for a in actions_410)
    assert "[FAIL] https://broken.test" in summary_410.read_text(encoding="utf-8")


def test_repo_metadata_workflow_contracts_pinning_and_triage_fallbacks(
    tmp_path: Path,
) -> None:
    """Verify ci.yml static-checks and maintenance.yml metadata-audit/metadata-sync/refresh-readme-assets contracts."""
    import json
    from typing import Any

    ci_workflow = _load_ci_workflow()
    static_steps = ci_workflow["jobs"]["static-checks"]["steps"]
    assert any(
        "scripts/validate_repo_metadata.py --check" in (step.get("run") or "")
        for step in static_steps
    ), "ci.yml static-checks must run scripts/validate_repo_metadata.py --check"

    workflow_path = Path(".github/workflows/maintenance.yml")
    workflow = yaml.safe_load(workflow_path.read_text(encoding="utf-8"))

    triggers = workflow.get("on") or workflow.get(True) or {}
    push_cfg = triggers.get("push") or {}
    assert ".github/repository-metadata.json" in (push_cfg.get("paths") or [])
    task_options = ((triggers.get("workflow_dispatch") or {}).get("inputs") or {}).get(
        "task", {}
    ).get("options") or []
    assert "metadata-audit" in task_options
    assert "metadata-sync" in task_options
    assert workflow.get("permissions") == {}

    jobs = workflow.get("jobs") or {}
    assert {"metadata-audit", "metadata-sync", "refresh-readme-assets"} <= set(jobs)

    # 1. metadata-audit: nightly 0 1 * * *, least privilege, zero App secrets, fallback pattern
    audit_job = jobs["metadata-audit"]
    assert audit_job.get("permissions") == {"contents": "read", "issues": "write"}
    audit_if = str(audit_job.get("if") or "")
    assert "0 1 * * *" in audit_if
    assert "inputs.task == 'metadata-audit'" in audit_if
    audit_dump = yaml.safe_dump(audit_job)
    assert "METADATA_SYNC_APP_ID" not in audit_dump
    assert "METADATA_SYNC_APP_PRIVATE_KEY" not in audit_dump
    assert "RULESET_SYNC_APP_ID" not in audit_dump
    assert "RULESET_SYNC_APP_PRIVATE_KEY" not in audit_dump
    assert "scripts/validate_repo_metadata.py --live" in audit_dump
    assert "core.setFailed" in audit_dump
    assert "has_issues" in audit_dump
    assert "GITHUB_STEP_SUMMARY" in audit_dump
    assert "metadata-drift-triage-report" in audit_dump

    # 2. metadata-sync: main-only guard, scoped push trigger, contents: read + issues: write, App secrets, log capture, OpenGraph reminder, and triage fallback
    sync_job = jobs["metadata-sync"]
    assert sync_job.get("needs") == ["detect-sync-targets"]
    assert sync_job.get("permissions") == {"contents": "read", "issues": "write"}
    sync_if = str(sync_job.get("if") or "")
    assert "!cancelled()" in sync_if
    assert "refs/heads/main" in sync_if
    assert "needs.detect-sync-targets.outputs.metadata_changed == 'true'" in sync_if
    assert "inputs.task == 'metadata-sync'" in sync_if
    sync_dump = yaml.safe_dump(sync_job)
    assert "METADATA_SYNC_APP_ID" in sync_dump
    assert "METADATA_SYNC_APP_PRIVATE_KEY" in sync_dump
    assert "scripts/validate_repo_metadata.py --apply --require-app-token" in sync_dump
    assert "metadata_sync.log" in sync_dump
    assert "core.setFailed" in sync_dump
    assert "has_issues" in sync_dump
    assert "GITHUB_STEP_SUMMARY" in sync_dump
    assert "metadata-sync-triage-report" in sync_dump

    sync_steps = sync_job.get("steps") or []
    apply_step = next(
        s for s in sync_steps if s.get("name") == "Apply and Verify Repository Metadata"
    )
    assert apply_step.get("id") == "apply-metadata"
    assert apply_step.get("continue-on-error") is True
    apply_run = str(apply_step.get("run") or "")
    assert "set -o pipefail" in apply_run
    assert 'tee "$RUNNER_TEMP/metadata_sync.log"' in apply_run

    og_step = next(
        s
        for s in sync_steps
        if s.get("name") == "Check Post-Apply OpenGraph Social Preview"
    )
    assert og_step.get("if") == "steps.apply-metadata.outcome == 'success'"
    og_env = og_step.get("env") or {}
    assert "METADATA_SYNC_APP_ID" not in og_env
    assert "RULESET_SYNC_APP_ID" not in og_env
    og_run = str(og_step.get("run") or "")
    assert "inspect_custom_opengraph_status" in og_run
    assert "DEFAULT_OG_IMAGE_HOST" in og_run
    assert "GITHUB_STEP_SUMMARY" in og_run
    assert "Settings > General > Social preview" in og_run

    # 3. refresh-readme-assets: step summary reminds maintainers to upload social-preview.png
    refresh_runs = "\n".join(
        str(step.get("run") or "")
        for step in jobs["refresh-readme-assets"].get("steps") or []
    )
    assert "GITHUB_STEP_SUMMARY" in refresh_runs
    assert "docs/assets/social-preview.png" in refresh_runs
    assert "Settings > General > Social preview" in refresh_runs

    # 4. Every GitHub Action SHA in metadata jobs matches ci.yml
    ci_action_pins: dict[str, str] = {}
    for job in (ci_workflow.get("jobs") or {}).values():
        for step in job.get("steps") or []:
            uses = step.get("uses", "")
            if "@" in uses:
                action_name, ref = uses.split("@", 1)
                ci_action_pins[action_name] = ref

    for job_name in ("metadata-audit", "metadata-sync", "refresh-readme-assets"):
        for step in jobs[job_name].get("steps") or []:
            uses = step.get("uses", "")
            if "@" in uses:
                action_name, ref = uses.split("@", 1)
                assert action_name in ci_action_pins, (
                    f"{job_name}: action {action_name!r} is not pinned in ci.yml"
                )
                assert ref == ci_action_pins[action_name], (
                    f"{job_name}: {action_name} pinned to {ref!r}, expected {ci_action_pins[action_name]!r} from ci.yml"
                )

    # 5. Execute metadata-audit github-script in Node for failure (has_issues true/false/410) and recovery auto-close
    node = shutil.which("node")
    if node is None:
        return

    script_step = next(
        s for s in audit_job["steps"] if "actions/github-script@" in s.get("uses", "")
    )
    script = script_step["with"]["script"]
    assert "${{" not in script

    def _run_metadata_audit_script(
        work_dir: Path,
        *,
        outcome: str,
        has_issues: bool,
        issues_410: bool = False,
        initial_issues: list[dict[str, Any]] | None = None,
        workflow_ref: str = "refs/heads/main",
    ) -> tuple[list[dict[str, Any]], str, Path]:
        work_dir.mkdir(parents=True, exist_ok=True)
        runner_temp = work_dir / "runner_temp"
        runner_temp.mkdir(parents=True, exist_ok=True)
        (runner_temp / "metadata_audit.log").write_text(
            "ERROR: live metadata audit (fderuiter/sortify): repository is serving GitHub's default OpenGraph image\n",
            encoding="utf-8",
        )
        summary_file = work_dir / "step_summary.md"
        harness = (
            f"const state = {{ issues: {json.dumps(initial_issues or [])}, actions: [] }};\n"
            "const core = {\n"
            "  info: () => {},\n"
            "  warning: (m) => { state.actions.push({op: 'warning', m}); },\n"
            "  error: (m) => { state.actions.push({op: 'error', m}); },\n"
            "  setFailed: (m) => { state.actions.push({op: 'fail', m}); },\n"
            "};\n"
            "const context = { serverUrl: 'https://github.com', repo: { owner: 'fderuiter', repo: 'sortify' }, runId: 777 };\n"
            f"const hasIssues = {json.dumps(has_issues)};\n"
            f"const issues410 = {json.dumps(issues_410)};\n"
            "const err410 = () => { const e = new Error('Issues are disabled for this repo'); e.status = 410; return e; };\n"
            "const github = {\n"
            "  paginate: async () => { if (issues410) throw err410(); return state.issues; },\n"
            "  rest: {\n"
            "    repos: { get: async () => ({ data: { has_issues: hasIssues } }) },\n"
            "    issues: {\n"
            "      listForRepo: async () => { if (issues410) throw err410(); return { data: state.issues }; },\n"
            "      create: async (p) => { if (issues410) throw err410(); state.actions.push({op: 'create', ...p}); return { data: { number: 202 } }; },\n"
            "      update: async (p) => { if (issues410) throw err410(); state.actions.push({op: 'update', ...p}); return { data: p }; },\n"
            "      createComment: async (p) => { if (issues410) throw err410(); state.actions.push({op: 'comment', ...p}); return { data: p }; },\n"
            "    },\n"
            "  },\n"
            "};\n"
            "(async () => {\n"
            "  await (async () => {\n"
            f"{script}\n"
            "  })();\n"
            "  console.log(JSON.stringify(state.actions));\n"
            "})().catch((e) => { console.error(e); process.exit(1); });\n"
        )
        proc = subprocess.run(
            [node, "-e", harness],
            cwd=work_dir,
            env={
                **os.environ,
                "RUNNER_TEMP": str(runner_temp),
                "GITHUB_STEP_SUMMARY": str(summary_file),
                "AUDIT_OUTCOME": outcome,
                "WORKFLOW_REF": workflow_ref,
                "WORKFLOW_SHA": "abcdef123456",
                "WORKFLOW_EVENT": "schedule",
            },
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr
        summary_text = (
            summary_file.read_text(encoding="utf-8") if summary_file.exists() else ""
        )
        return (
            json.loads(proc.stdout),
            summary_text,
            work_dir / "metadata-triage-reports" / "metadata-drift-triage.md",
        )

    # 5a. failure + has_issues: true creates deduplicated issue and fails closed
    actions_create, _, _ = _run_metadata_audit_script(
        tmp_path / "meta_create", outcome="failure", has_issues=True
    )
    assert [a["op"] for a in actions_create] == ["create", "fail"]
    assert "<!-- repo-metadata-drift-triage -->" in actions_create[0]["body"]
    assert "docs/assets/social-preview.png" in actions_create[0]["body"]

    # 5b. failure + existing open issue updates in place instead of duplicating
    existing_issue = [
        {
            "number": 202,
            "title": "[Metadata] Repository metadata or social preview drift detected",
            "body": "<!-- repo-metadata-drift-triage -->",
        }
    ]
    actions_update, _, _ = _run_metadata_audit_script(
        tmp_path / "meta_update",
        outcome="failure",
        has_issues=True,
        initial_issues=existing_issue,
    )
    assert [a["op"] for a in actions_update] == ["update", "fail"]
    assert actions_update[0]["issue_number"] == 202

    # 5c. failure + has_issues: false writes summary + report + error annotation and fails closed
    actions_false, summary_false, report_false = _run_metadata_audit_script(
        tmp_path / "meta_false", outcome="failure", has_issues=False
    )
    assert [a["op"] for a in actions_false] == ["error", "fail"]
    assert "Repository Metadata or Social Preview Drift Detected" in summary_false
    assert "task=metadata-sync" in summary_false
    assert report_false.is_file()

    # 5d. failure + HTTP 410 falls back to summary + report + error annotation and fails closed
    actions_410, summary_410, report_410 = _run_metadata_audit_script(
        tmp_path / "meta_410", outcome="failure", has_issues=True, issues_410=True
    )
    assert [a["op"] for a in actions_410] == ["error", "fail"]
    assert "Repository Metadata or Social Preview Drift Detected" in summary_410
    assert report_410.is_file()

    # 5e. success on main auto-closes existing open drift triage issue
    actions_close, _, _ = _run_metadata_audit_script(
        tmp_path / "meta_close",
        outcome="success",
        has_issues=True,
        initial_issues=existing_issue,
    )
    assert [a["op"] for a in actions_close] == ["comment", "update"]
    assert actions_close[1]["state"] == "closed"

    # 6. Execute metadata-sync github-script in Node for failure (has_issues true/false/410) and recovery auto-close
    sync_script_step = next(
        s for s in sync_job["steps"] if "actions/github-script@" in s.get("uses", "")
    )
    sync_script = sync_script_step["with"]["script"]
    assert "${{" not in sync_script

    def _run_metadata_sync_script(
        work_dir: Path,
        *,
        outcome: str,
        has_issues: bool,
        issues_410: bool = False,
        initial_issues: list[dict[str, Any]] | None = None,
        workflow_ref: str = "refs/heads/main",
    ) -> tuple[list[dict[str, Any]], str, Path]:
        work_dir.mkdir(parents=True, exist_ok=True)
        runner_temp = work_dir / "runner_temp"
        runner_temp.mkdir(parents=True, exist_ok=True)
        (runner_temp / "metadata_sync.log").write_text(
            "ERROR: apply metadata (fderuiter/sortify): METADATA_SYNC_APP_ID/METADATA_SYNC_APP_PRIVATE_KEY are required when --require-app-token is set.\n",
            encoding="utf-8",
        )
        summary_file = work_dir / "step_summary.md"
        harness = (
            f"const state = {{ issues: {json.dumps(initial_issues or [])}, actions: [] }};\n"
            "const core = {\n"
            "  info: () => {},\n"
            "  warning: (m) => { state.actions.push({op: 'warning', m}); },\n"
            "  error: (m) => { state.actions.push({op: 'error', m}); },\n"
            "  setFailed: (m) => { state.actions.push({op: 'fail', m}); },\n"
            "};\n"
            "const context = { serverUrl: 'https://github.com', repo: { owner: 'fderuiter', repo: 'sortify' }, runId: 888 };\n"
            f"const hasIssues = {json.dumps(has_issues)};\n"
            f"const issues410 = {json.dumps(issues_410)};\n"
            "const err410 = () => { const e = new Error('Issues are disabled for this repo'); e.status = 410; return e; };\n"
            "const github = {\n"
            "  paginate: async () => { if (issues410) throw err410(); return state.issues; },\n"
            "  rest: {\n"
            "    repos: { get: async () => ({ data: { has_issues: hasIssues } }) },\n"
            "    issues: {\n"
            "      listForRepo: async () => { if (issues410) throw err410(); return { data: state.issues }; },\n"
            "      create: async (p) => { if (issues410) throw err410(); state.actions.push({op: 'create', ...p}); return { data: { number: 303 } }; },\n"
            "      update: async (p) => { if (issues410) throw err410(); state.actions.push({op: 'update', ...p}); return { data: p }; },\n"
            "      createComment: async (p) => { if (issues410) throw err410(); state.actions.push({op: 'comment', ...p}); return { data: p }; },\n"
            "    },\n"
            "  },\n"
            "};\n"
            "(async () => {\n"
            "  await (async () => {\n"
            f"{sync_script}\n"
            "  })();\n"
            "  console.log(JSON.stringify(state.actions));\n"
            "})().catch((e) => { console.error(e); process.exit(1); });\n"
        )
        proc = subprocess.run(
            [node, "-e", harness],
            cwd=work_dir,
            env={
                **os.environ,
                "RUNNER_TEMP": str(runner_temp),
                "GITHUB_STEP_SUMMARY": str(summary_file),
                "SYNC_OUTCOME": outcome,
                "WORKFLOW_REF": workflow_ref,
                "WORKFLOW_SHA": "abcdef123456",
                "WORKFLOW_EVENT": "workflow_dispatch",
            },
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr
        summary_text = (
            summary_file.read_text(encoding="utf-8") if summary_file.exists() else ""
        )
        return (
            json.loads(proc.stdout),
            summary_text,
            work_dir
            / "metadata-sync-triage-reports"
            / "metadata-sync-failure-triage.md",
        )

    # 6a. failure + has_issues: true writes step summary, creates deduplicated issue, and fails closed
    sync_create, summary_sync_create, _ = _run_metadata_sync_script(
        tmp_path / "sync_create", outcome="failure", has_issues=True
    )
    assert [a["op"] for a in sync_create] == ["create", "fail"]
    assert "<!-- repo-metadata-sync-failure-triage -->" in sync_create[0]["body"]
    assert "METADATA_SYNC_APP_ID" in sync_create[0]["body"]
    assert "Repository Metadata Sync Failed" in summary_sync_create
    assert "--preflight" in summary_sync_create

    # 6b. failure + existing open issue updates in place instead of duplicating
    existing_sync_issue = [
        {
            "number": 303,
            "title": "[Metadata] Repository metadata sync failed",
            "body": "<!-- repo-metadata-sync-failure-triage -->",
        }
    ]
    sync_update, summary_sync_update, _ = _run_metadata_sync_script(
        tmp_path / "sync_update",
        outcome="failure",
        has_issues=True,
        initial_issues=existing_sync_issue,
    )
    assert [a["op"] for a in sync_update] == ["update", "fail"]
    assert sync_update[0]["issue_number"] == 303
    assert "Repository Metadata Sync Failed" in summary_sync_update

    # 6c. failure + has_issues: false writes summary + report + error annotation and fails closed
    sync_false, summary_sync_false, report_sync_false = _run_metadata_sync_script(
        tmp_path / "sync_false", outcome="failure", has_issues=False
    )
    assert [a["op"] for a in sync_false] == ["error", "fail"]
    assert "Repository Metadata Sync Failed" in summary_sync_false
    assert "has_issues: false" in summary_sync_false
    assert report_sync_false.is_file()

    # 6d. failure + HTTP 410 falls back to summary + report + error annotation and fails closed
    sync_410, summary_sync_410, report_sync_410 = _run_metadata_sync_script(
        tmp_path / "sync_410", outcome="failure", has_issues=True, issues_410=True
    )
    assert [a["op"] for a in sync_410] == ["error", "fail"]
    assert "Repository Metadata Sync Failed" in summary_sync_410
    assert report_sync_410.is_file()

    # 6e. success on main auto-closes existing open sync failure triage issue
    sync_close, _, _ = _run_metadata_sync_script(
        tmp_path / "sync_close",
        outcome="success",
        has_issues=True,
        initial_issues=existing_sync_issue,
    )
    assert [a["op"] for a in sync_close] == ["comment", "update"]
    assert sync_close[1]["state"] == "closed"


def test_ci_lychee_runs_offline_for_deterministic_pr_link_and_anchor_checks():
    """PR static-checks Lychee step must run offline without exposing GITHUB_TOKEN; live URL probing runs in maintenance.yml."""
    workflow = _load_ci_workflow()
    steps = (workflow.get("jobs") or {}).get("static-checks", {}).get("steps") or []
    lychee_step = next(
        (
            s
            for s in steps
            if s.get("name") == "Validate README Links and Anchors (Lychee)"
        ),
        None,
    )
    assert lychee_step is not None, "Missing Lychee step in static-checks"
    assert lychee_step.get("if") == "needs.changes.outputs.run_readme_lint == 'true'"
    with_cfg = lychee_step.get("with") or {}
    args = str(with_cfg.get("args") or "")
    assert "--offline" in args, (
        "PR Lychee step must pass --offline so transient external HTTP/429 blips do not flake PRs"
    )
    assert "--include-fragments" in args
    expected_targets = (
        "README.md",
        "CONTRIBUTING.md",
        "SECURITY.md",
        "ACCESSIBILITY.md",
        "CODE_OF_CONDUCT.md",
        "docs/index.md",
    )
    for target in expected_targets:
        assert target in args, f"Lychee args missing unified Markdown target {target!r}"
    assert with_cfg.get("fail") is True
    assert with_cfg.get("token") == "", (
        "Offline PR Lychee step should pass token: '' to avoid exposing GITHUB_TOKEN unnecessarily"
    )

    markdownlint_step = next(
        (s for s in steps if s.get("name") == "Lint Markdown Structure"),
        None,
    )
    assert markdownlint_step is not None, "Missing Lint Markdown Structure step"
    assert (
        markdownlint_step.get("if") == "needs.changes.outputs.run_readme_lint == 'true'"
    )
    markdownlint_run = str(markdownlint_step.get("run") or "")
    for target in expected_targets:
        assert target in markdownlint_run, (
            f"Lint Markdown Structure step missing unified Markdown target {target!r}"
        )


@pytest.mark.parametrize(
    ("removed_workflow_name", "target_workflow_name", "guarded_jobs"),
    [
        (
            "cancel-closed-pr-ci.yml",
            "ci.yml",
            {
                "changes": "github.event.action != 'closed'",
                "coverage-gate": (
                    "success() && needs.changes.outputs.run_tests == 'true' "
                    "&& needs.build-and-test.result == 'success'"
                ),
                "required-ci": "${{ always() && github.event.action != 'closed' }}",
            },
        ),
        (
            "cancel-closed-pr-release.yml",
            "release.yml",
            {
                "check-packaging-changes": (
                    "github.event_name == 'pull_request' "
                    "&& github.event.action != 'closed'"
                ),
            },
        ),
        (
            "cancel-closed-pr-pypi.yml",
            "pypi.yml",
            {
                "build-pypi": "github.event.action != 'closed'",
            },
        ),
    ],
)
def test_closed_pr_cancellation_is_handled_inline_in_target_workflows(
    removed_workflow_name: str,
    target_workflow_name: str,
    guarded_jobs: dict[str, str],
):
    """Target workflows must cancel closed PRs inline rather than via isolated standalone cancel workflows."""
    workflows_dir = Path(".github/workflows")
    removed_path = workflows_dir / removed_workflow_name
    assert not removed_path.exists(), (
        f"Standalone {removed_path.as_posix()} must be removed because concurrency groups are workflow-scoped"
    )

    actionlint_cfg = yaml.safe_load(
        Path(".github/actionlint.yaml").read_text(encoding="utf-8")
    )
    paths_cfg = actionlint_cfg.get("paths") or {}
    assert ".github/workflows/cancel-closed-pr-*.yml" not in paths_cfg

    target_path = workflows_dir / target_workflow_name
    target_wf = yaml.safe_load(target_path.read_text(encoding="utf-8"))

    # Trigger must explicitly include closed alongside the default PR event types.
    triggers = target_wf.get("on") or target_wf.get(True) or {}
    pr_trigger = triggers.get("pull_request") or {}
    assert pr_trigger.get("types") == ["opened", "synchronize", "reopened", "closed"]
    assert pr_trigger.get("branches") == ["main"]

    # Top-level permissions and concurrency must remain intact.
    assert target_wf.get("permissions") == {}
    target_concurrency = target_wf.get("concurrency")
    assert isinstance(target_concurrency, dict), (
        f"{target_workflow_name} must declare top-level concurrency"
    )
    assert target_concurrency.get("group")
    assert target_concurrency.get("cancel-in-progress")

    # Guarded entry/gate jobs must skip on closed PR events without allocating runners.
    jobs = target_wf.get("jobs") or {}
    for job_name, expected_if in guarded_jobs.items():
        assert job_name in jobs, f"{target_workflow_name} missing job {job_name!r}"
        assert jobs[job_name].get("if") == expected_if, (
            f"{target_workflow_name}:{job_name} expected if={expected_if!r}, "
            f"got {jobs[job_name].get('if')!r}"
        )


def test_workflows_with_closed_pr_trigger_declare_top_level_concurrency():
    """Every workflow triggering on pull_request closed must declare top-level concurrency."""
    workflows_dir = Path(".github/workflows")
    closed_pr_workflows: list[str] = []
    for path in sorted(workflows_dir.glob("*.yml")):
        wf = yaml.safe_load(path.read_text(encoding="utf-8"))
        triggers = wf.get("on") or wf.get(True) or {}
        pr_trigger = triggers.get("pull_request")
        if not isinstance(pr_trigger, dict):
            continue
        pr_types = pr_trigger.get("types") or []
        if "closed" not in pr_types:
            continue
        closed_pr_workflows.append(path.name)
        concurrency = wf.get("concurrency")
        assert isinstance(concurrency, dict), (
            f"{path.name} triggers on pull_request closed and must declare top-level concurrency "
            "(job-level concurrency is skipped when job-level `if` evaluates false on closed PRs)"
        )
        assert concurrency.get("group"), (
            f"{path.name} top-level concurrency must define a non-empty group"
        )
        assert concurrency.get("cancel-in-progress"), (
            f"{path.name} top-level concurrency must enable cancel-in-progress"
        )

    assert "pr-classify.yml" in closed_pr_workflows
    assert "ci.yml" in closed_pr_workflows


def test_maintenance_detect_sync_targets_scopes_push_by_manifest(
    tmp_path: Path,
) -> None:
    """Verify maintenance.yml detect-sync-targets scopes push syncs per changed governance manifest."""
    import os

    workflow = yaml.safe_load(
        Path(".github/workflows/maintenance.yml").read_text(encoding="utf-8")
    )
    detect_job = workflow["jobs"]["detect-sync-targets"]
    detect_step = next(s for s in detect_job["steps"] if s.get("id") == "detect")
    assert detect_step.get("shell") == "python"
    script_code = detect_step["run"]

    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()

    def _git(*args: str) -> str:
        res = subprocess.run(
            ["git", *args],
            cwd=repo_dir,
            capture_output=True,
            text=True,
            check=True,
        )
        return res.stdout.strip()

    _git("init", "-b", "main")
    _git("config", "user.email", "test@example.com")
    _git("config", "user.name", "Test")

    (repo_dir / ".github" / "rulesets").mkdir(parents=True)
    (repo_dir / ".github" / "rulesets" / "main.json").write_text("{}", encoding="utf-8")
    (repo_dir / ".github" / "repository-metadata.json").write_text(
        "{}", encoding="utf-8"
    )
    (repo_dir / "README.md").write_text("init\n", encoding="utf-8")
    _git("add", ".")
    _git("commit", "-m", "initial")
    sha0 = _git("rev-parse", "HEAD")

    # 1. Commit touching only .github/rulesets/main.json
    (repo_dir / ".github" / "rulesets" / "main.json").write_text(
        '{"name": "Protect Main Branch"}\n', encoding="utf-8"
    )
    _git("add", ".github/rulesets/main.json")
    _git("commit", "-m", "update ruleset")
    sha_ruleset = _git("rev-parse", "HEAD")

    # 2. Commit touching only .github/repository-metadata.json
    (repo_dir / ".github" / "repository-metadata.json").write_text(
        '{"description": "Sortify"}\n', encoding="utf-8"
    )
    _git("add", ".github/repository-metadata.json")
    _git("commit", "-m", "update metadata")
    sha_metadata = _git("rev-parse", "HEAD")

    # 3. Commit touching neither manifest
    (repo_dir / "README.md").write_text("updated\n", encoding="utf-8")
    _git("add", "README.md")
    _git("commit", "-m", "update readme")
    sha_readme = _git("rev-parse", "HEAD")

    def _run_detect(before: str, after: str) -> dict[str, str]:
        out_file = tmp_path / f"out_{before[:6]}_{after[:6]}.txt"
        env = {
            **os.environ,
            "BEFORE_SHA": before,
            "AFTER_SHA": after,
            "GITHUB_OUTPUT": str(out_file),
        }
        subprocess.run(
            [sys.executable, "-c", script_code],
            cwd=repo_dir,
            env=env,
            check=True,
        )
        return dict(
            line.split("=", 1)
            for line in out_file.read_text(encoding="utf-8").splitlines()
            if "=" in line
        )

    assert _run_detect(sha0, sha_ruleset) == {
        "ruleset_changed": "true",
        "metadata_changed": "false",
    }
    assert _run_detect(sha_ruleset, sha_metadata) == {
        "ruleset_changed": "false",
        "metadata_changed": "true",
    }
    assert _run_detect(sha0, sha_metadata) == {
        "ruleset_changed": "true",
        "metadata_changed": "true",
    }
    assert _run_detect(sha_metadata, sha_readme) == {
        "ruleset_changed": "false",
        "metadata_changed": "false",
    }
    # Zero-SHA fallback inspects AFTER_SHA via git diff-tree
    assert _run_detect("0" * 40, sha_ruleset) == {
        "ruleset_changed": "true",
        "metadata_changed": "false",
    }


def test_reusable_verification_workflows_and_caller_delegation() -> None:
    """Verify ci.yml and maintenance.yml delegate all three shared verification workloads to reusable workflows."""
    ci_wf = _load_ci_workflow()
    maint_wf = _load_workflow(".github/workflows/maintenance.yml")

    ci_jobs = ci_wf["jobs"]
    maint_jobs = maint_wf["jobs"]

    expected_delegations = [
        (
            ci_jobs["build-lite-executable"],
            "./.github/workflows/reusable-build-lite-executable.yml",
            {"runs-on": "ubuntu-latest"},
        ),
        (
            maint_jobs["cross-os-lite-smoke"],
            "./.github/workflows/reusable-build-lite-executable.yml",
            {"runs-on": "${{ matrix.os }}"},
        ),
        (
            ci_jobs["heavy-tests"],
            "./.github/workflows/reusable-heavy-tests.yml",
            {"artifact-name": "heavy-tests-pytest-failures"},
        ),
        (
            maint_jobs["nightly-heavy-tests"],
            "./.github/workflows/reusable-heavy-tests.yml",
            {"artifact-name": "nightly-heavy-tests-pytest-failures"},
        ),
        (
            ci_jobs["verify-offline-bundle"],
            "./.github/workflows/reusable-verify-offline-bundle.yml",
            None,
        ),
        (
            maint_jobs["nightly-verify-offline-bundle"],
            "./.github/workflows/reusable-verify-offline-bundle.yml",
            None,
        ),
    ]

    for caller_job, expected_uses, expected_with in expected_delegations:
        assert caller_job.get("uses") == expected_uses
        assert caller_job.get("permissions") == {"contents": "read"}
        assert "steps" not in caller_job
        assert "runs-on" not in caller_job
        assert "timeout-minutes" not in caller_job
        if expected_with is None:
            assert "with" not in caller_job
        else:
            assert caller_job.get("with") == expected_with

    # Verify maintenance.yml schedule/dispatch gating and downstream report-nightly-failures dependency remain intact
    for maint_job_id, dispatch_task in (
        ("nightly-heavy-tests", "heavy-tests"),
        ("nightly-verify-offline-bundle", "verify-offline-bundle"),
    ):
        job_if = str(maint_jobs[maint_job_id].get("if") or "")
        assert "github.event.schedule == '0 6 * * *'" in job_if
        assert f"inputs.task == '{dispatch_task}'" in job_if
    assert "cross-os-lite-smoke" in _needs_set(maint_jobs["report-nightly-failures"])

    # Verify reusable-heavy-tests.yml enforces PYTHON_KEYRING_BACKEND and failure artifact upload for both PR and nightly callers
    heavy_wf = _load_workflow(".github/workflows/reusable-heavy-tests.yml")
    heavy_triggers = heavy_wf.get("on") or heavy_wf.get(True) or {}
    assert "workflow_call" in heavy_triggers
    heavy_inputs = (heavy_triggers["workflow_call"] or {}).get("inputs") or {}
    assert heavy_inputs["artifact-name"]["type"] == "string"
    assert heavy_wf.get("permissions") == {}

    heavy_job = heavy_wf["jobs"]["heavy-tests"]
    assert heavy_job.get("permissions") == {"contents": "read"}
    assert heavy_job.get("timeout-minutes") == 60
    assert (heavy_job.get("env") or {}).get(
        "PYTHON_KEYRING_BACKEND"
    ) == "keyring.backends.fail.Keyring"

    heavy_upload = next(
        (
            s
            for s in heavy_job["steps"]
            if s.get("name") == "Upload Pytest Failure Artifacts"
        ),
        None,
    )
    assert heavy_upload is not None
    assert heavy_upload.get("if") == "failure()"
    assert "actions/upload-artifact@" in heavy_upload.get("uses", "")
    assert (heavy_upload.get("with") or {}).get("name") == "${{ inputs.artifact-name }}"
    assert (heavy_upload.get("with") or {}).get("path") == "pytest_failures.txt"

    # Verify reusable-build-lite-executable.yml typed runs-on input and environment
    lite_wf = _load_workflow(".github/workflows/reusable-build-lite-executable.yml")
    lite_triggers = lite_wf.get("on") or lite_wf.get(True) or {}
    assert "workflow_call" in lite_triggers
    lite_inputs = (lite_triggers["workflow_call"] or {}).get("inputs") or {}
    assert lite_inputs["runs-on"]["type"] == "string"
    assert lite_wf.get("permissions") == {}
    lite_reusable_job = lite_wf["jobs"]["build-lite-executable"]
    assert lite_reusable_job.get("runs-on") == "${{ inputs.runs-on }}"
    assert lite_reusable_job.get("permissions") == {"contents": "read"}
    assert lite_reusable_job.get("timeout-minutes") == 30
    assert (lite_reusable_job.get("defaults") or {}).get("run", {}).get(
        "shell"
    ) == "bash"
    assert (lite_reusable_job.get("env") or {}).get(
        "PYTHON_KEYRING_BACKEND"
    ) == "keyring.backends.fail.Keyring"
    assert (lite_reusable_job.get("env") or {}).get("UV_NO_SYNC") == "1"

    # Verify reusable-verify-offline-bundle.yml permissions and timeout
    offline_wf = _load_workflow(".github/workflows/reusable-verify-offline-bundle.yml")
    offline_triggers = offline_wf.get("on") or offline_wf.get(True) or {}
    assert "workflow_call" in offline_triggers
    assert offline_wf.get("permissions") == {}
    offline_reusable_job = offline_wf["jobs"]["verify-offline-bundle"]
    assert offline_reusable_job.get("runs-on") == "ubuntu-latest"
    assert offline_reusable_job.get("permissions") == {"contents": "read"}
    assert offline_reusable_job.get("timeout-minutes") == 45


def test_ci_dependency_review_job_contract() -> None:
    """Verify ci.yml defines a least-privilege dependency-review job gated on pull_request and wired into required-ci."""
    workflow = _load_ci_workflow()
    jobs = workflow.get("jobs") or {}
    assert "dependency-review" in jobs, "Missing 'dependency-review' job in ci.yml"

    job = jobs["dependency-review"]
    assert job.get("name") == "Dependency Review"
    assert _needs_set(job) == {"changes"}
    assert job.get("if") == "github.event_name == 'pull_request'"
    assert job.get("runs-on") == "ubuntu-latest"
    assert job.get("timeout-minutes") is not None
    assert job.get("permissions") == {"contents": "read"}

    steps = job.get("steps") or []
    checkout_step = next(
        (s for s in steps if "actions/checkout@" in s.get("uses", "")), None
    )
    assert checkout_step is not None
    assert (checkout_step.get("with") or {}).get("persist-credentials") is False

    review_step = next(
        (s for s in steps if "actions/dependency-review-action@" in s.get("uses", "")),
        None,
    )
    assert review_step is not None
    review_with = review_step.get("with") or {}
    assert review_with.get("fail-on-severity") == "moderate"
    assert review_with.get("config-file") == ".github/dependency-review-config.yml"
    assert steps.index(checkout_step) < steps.index(review_step)
    assert "dependency-review" in _needs_set(jobs["required-ci"])

    config_path = Path(".github/dependency-review-config.yml")
    assert config_path.exists(), f"Dependency review config missing: {config_path}"
    with open(config_path, encoding="utf-8") as f:
        review_config = yaml.safe_load(f)
    assert isinstance(review_config, dict)

    allow_licenses = review_config.get("allow-licenses")
    assert isinstance(allow_licenses, list) and allow_licenses
    allow_set = set(allow_licenses)
    required_runtime_spdx = {
        "MIT",
        "MIT-0",
        "MIT-CMU",
        "0BSD",
        "BSD-2-Clause",
        "BSD-3-Clause",
        "Apache-2.0",
        "PSF-2.0",
        "MPL-2.0",
        "Zlib",
        "CC0-1.0",
        "GPL-3.0-only",
    }
    assert required_runtime_spdx.issubset(allow_set), (
        f"Missing required runtime SPDX IDs: {sorted(required_runtime_spdx - allow_set)}"
    )
    assert "GPL-2.0-only" not in allow_set


def test_codeql_workflow_contract() -> None:
    """Verify codeql.yml analyzes python and actions with least privilege and pinned SHAs."""
    workflow = _load_workflow(".github/workflows/codeql.yml")
    triggers = workflow.get("on") or workflow.get(True) or {}
    assert (triggers.get("push") or {}).get("branches") == ["main"]
    pr_trigger = triggers.get("pull_request") or {}
    assert pr_trigger.get("types") == ["opened", "synchronize", "reopened", "closed"]
    assert pr_trigger.get("branches") == ["main"]
    assert (triggers.get("merge_group") or {}).get("branches") == ["main"]
    assert isinstance(triggers.get("schedule"), list) and triggers["schedule"]
    assert "workflow_dispatch" in triggers

    assert workflow.get("permissions") == {}
    concurrency = workflow.get("concurrency") or {}
    assert (
        concurrency.get("cancel-in-progress")
        == "${{ github.event_name == 'pull_request' }}"
    )

    jobs = workflow.get("jobs") or {}
    assert set(jobs) == {"analyze"}
    analyze_job = jobs["analyze"]
    assert analyze_job.get("name") == "Analyze (${{ matrix.language }})"
    assert analyze_job.get("if") == "github.event.action != 'closed'"
    assert analyze_job.get("runs-on") == "ubuntu-latest"
    assert analyze_job.get("timeout-minutes") is not None
    assert analyze_job.get("permissions") == {
        "actions": "read",
        "contents": "read",
        "security-events": "write",
    }
    strategy = analyze_job.get("strategy") or {}
    assert strategy.get("fail-fast") is False
    assert (strategy.get("matrix") or {}).get("language") == ["python", "actions"]

    steps = analyze_job.get("steps") or []
    checkout_step = next(
        (s for s in steps if "actions/checkout@" in s.get("uses", "")), None
    )
    init_step = next(
        (s for s in steps if "github/codeql-action/init@" in s.get("uses", "")), None
    )
    analyze_step = next(
        (s for s in steps if "github/codeql-action/analyze@" in s.get("uses", "")),
        None,
    )
    assert checkout_step is not None
    assert init_step is not None
    assert analyze_step is not None
    assert (checkout_step.get("with") or {}).get("persist-credentials") is False
    init_with = init_step.get("with") or {}
    assert init_with.get("languages") == "${{ matrix.language }}"
    assert init_with.get("build-mode") == "none"
    assert init_with.get("config-file") == "./.github/codeql/codeql-config.yml"
    assert (analyze_step.get("with") or {}).get(
        "category"
    ) == "/language:${{ matrix.language }}"
    assert (
        steps.index(checkout_step) < steps.index(init_step) < steps.index(analyze_step)
    )

    codeql_config_path = Path(".github/codeql/codeql-config.yml")
    assert codeql_config_path.is_file(), f"Missing {codeql_config_path}"
    codeql_config = yaml.safe_load(codeql_config_path.read_text(encoding="utf-8"))
    assert isinstance(codeql_config, dict)
    assert "paths" not in codeql_config, (
        "CodeQL config must not define a restrictive paths allowlist so app/, "
        "scripts/, root .py files, and .github/ remain scanned"
    )
    paths_ignore = codeql_config.get("paths-ignore")
    assert isinstance(paths_ignore, list) and "tests" in paths_ignore


def test_scorecard_workflow_contract() -> None:
    """Verify scorecard.yml runs OpenSSF Scorecard, publishes via OIDC, and uploads SARIF."""
    workflow = _load_workflow(".github/workflows/scorecard.yml")
    triggers = workflow.get("on") or workflow.get(True) or {}
    assert (triggers.get("push") or {}).get("branches") == ["main"]
    assert "branch_protection_rule" in triggers
    assert isinstance(triggers.get("schedule"), list) and triggers["schedule"]
    assert "workflow_dispatch" in triggers

    assert workflow.get("permissions") == {}
    concurrency = workflow.get("concurrency") or {}
    assert concurrency.get("cancel-in-progress") is False

    jobs = workflow.get("jobs") or {}
    assert set(jobs) == {"analysis"}
    analysis_job = jobs["analysis"]
    assert analysis_job.get("runs-on") == "ubuntu-latest"
    assert analysis_job.get("timeout-minutes") is not None
    perms = analysis_job.get("permissions") or {}
    assert perms.get("security-events") == "write"
    assert perms.get("id-token") == "write"
    assert perms.get("contents") == "read"
    assert perms.get("actions") == "read"

    steps = analysis_job.get("steps") or []
    checkout_step = next(
        (s for s in steps if "actions/checkout@" in s.get("uses", "")), None
    )
    scorecard_step = next(
        (s for s in steps if "ossf/scorecard-action@" in s.get("uses", "")), None
    )
    upload_sarif_step = next(
        (s for s in steps if "github/codeql-action/upload-sarif@" in s.get("uses", "")),
        None,
    )
    assert checkout_step is not None
    assert scorecard_step is not None
    assert upload_sarif_step is not None
    assert (checkout_step.get("with") or {}).get("persist-credentials") is False
    sc_with = scorecard_step.get("with") or {}
    assert sc_with.get("results_file") == "results.sarif"
    assert sc_with.get("results_format") == "sarif"
    assert sc_with.get("publish_results") is True
    assert (upload_sarif_step.get("with") or {}).get("sarif_file") == "results.sarif"
    assert (
        steps.index(checkout_step)
        < steps.index(scorecard_step)
        < steps.index(upload_sarif_step)
    )


def test_pr_automation_workflow_filters_main_pushes_and_dismissed_reviews() -> None:
    """Verify pr-automation.yml ignores main push completions and dismissed reviews."""
    workflow = _load_workflow(".github/workflows/pr-automation.yml")
    triggers = workflow.get("on") or workflow.get(True) or {}

    workflow_run_cfg = triggers.get("workflow_run") or {}
    assert workflow_run_cfg.get("workflows") == ["CI Pipeline"]
    assert workflow_run_cfg.get("types") == ["completed"]
    assert workflow_run_cfg.get("branches-ignore") == ["main"]

    review_cfg = triggers.get("pull_request_review") or {}
    assert review_cfg.get("types") == ["submitted"]

    assert triggers.get("schedule") == [{"cron": "0 */6 * * *"}]
    assert "workflow_dispatch" in triggers
    assert workflow.get("permissions") == {}


@pytest.mark.parametrize(
    ("uses", "action"),
    [
        (
            "actions/upload-artifact@0123456789abcdef0123456789abcdef01234567",
            "actions/upload-artifact",
        ),
        (
            "actions/upload-pages-artifact@" + "a" * 40,
            "actions/upload-pages-artifact",
        ),
    ],
)
def test_is_pinned_action_accepts_valid_40_hex_sha(uses: str, action: str) -> None:
    """Verify _is_pinned_action accepts exact <owner>/<action>@<40-lowercase-hex-sha> refs."""
    assert _is_pinned_action(uses, action)


@pytest.mark.parametrize(
    ("uses", "action"),
    [
        # Unpinned tags / branches
        ("actions/upload-artifact@v4", "actions/upload-artifact"),
        ("actions/upload-artifact@main", "actions/upload-artifact"),
        ("actions/upload-artifact", "actions/upload-artifact"),
        # Short or overly long SHAs
        ("actions/upload-artifact@" + "a" * 39, "actions/upload-artifact"),
        ("actions/upload-artifact@" + "a" * 41, "actions/upload-artifact"),
        # Uppercase hex and non-hex characters
        ("actions/upload-artifact@" + "A" * 40, "actions/upload-artifact"),
        ("actions/upload-artifact@" + "a" * 39 + "F", "actions/upload-artifact"),
        ("actions/upload-artifact@" + "g" * 40, "actions/upload-artifact"),
        # Wrong action, prefix, or regex metacharacter bypass
        ("actions/download-artifact@" + "a" * 40, "actions/upload-artifact"),
        ("evil/actions/upload-artifact@" + "a" * 40, "actions/upload-artifact"),
        ("actions/upload-artifact-extra@" + "a" * 40, "actions/upload-artifact"),
        ("owner/myXaction@" + "a" * 40, "owner/my.action"),
        # Trailing characters, whitespace, comments, or newlines
        ("actions/upload-artifact@" + "a" * 40 + " ", "actions/upload-artifact"),
        ("actions/upload-artifact@" + "a" * 40 + "\n", "actions/upload-artifact"),
        ("actions/upload-artifact@" + "a" * 40 + " # v4", "actions/upload-artifact"),
        ("actions/upload-artifact@" + "a" * 40 + "-suffix", "actions/upload-artifact"),
        # Non-string values
        (None, "actions/upload-artifact"),
        (123, "actions/upload-artifact"),
        (["actions/upload-artifact@" + "a" * 40], "actions/upload-artifact"),
        ({"uses": "actions/upload-artifact@" + "a" * 40}, "actions/upload-artifact"),
    ],
)
def test_is_pinned_action_rejects_invalid_refs(uses: object, action: str) -> None:
    """Verify _is_pinned_action rejects unpinned tags, bad SHAs, wrong actions, trailing chars, and non-strings."""
    assert not _is_pinned_action(uses, action)
