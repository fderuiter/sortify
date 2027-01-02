import json
import re
from pathlib import Path

import pytest
import yaml

WORKFLOWS = sorted(Path(".github/workflows").glob("*.yml"))
ACTIONS = sorted(Path(".github/actions").glob("**/action.yml"))
WORKFLOWS_AND_ACTIONS = [*WORKFLOWS, *ACTIONS]
CLAUDE_HOOKS = sorted(Path(".claude/hooks").glob("*.sh"))
FULL_SHA = re.compile(r"^[^@\s]+@[0-9a-f]{40}$")
EXACT_SEMVER = re.compile(r"^\d+\.\d+\.\d+$")
SHA512_INTEGRITY = re.compile(r"^sha512-[A-Za-z0-9+/]+=*$")
UNPINNED_NPM_HOOK_COMMAND = re.compile(
    r"(?:^|[;&|\s])(?:npm\s+(?:install|i|add)\b|npx\b)"
)


def _steps(workflow):
    for job in (workflow.get("jobs") or {}).values():
        yield from job.get("steps") or []
    runs = workflow.get("runs")
    if isinstance(runs, dict):
        yield from runs.get("steps") or []


@pytest.mark.parametrize(
    "path", WORKFLOWS_AND_ACTIONS, ids=lambda p: p.relative_to(".github").as_posix()
)
def test_third_party_actions_are_pinned_to_commit_shas(path):
    """A tag can be moved to new code; a full commit SHA cannot."""
    workflow = yaml.safe_load(path.read_text(encoding="utf-8"))
    unpinned = [
        step["uses"]
        for step in _steps(workflow)
        if "uses" in step
        and not step["uses"].startswith("./")
        and not FULL_SHA.match(step["uses"])
    ]
    assert not unpinned, (
        f"{path.as_posix()} uses actions not pinned to a commit SHA: {unpinned}"
    )


@pytest.mark.parametrize(
    "path", WORKFLOWS_AND_ACTIONS, ids=lambda p: p.relative_to(".github").as_posix()
)
def test_setup_uv_pins_an_exact_uv_version(path):
    workflow = yaml.safe_load(path.read_text(encoding="utf-8"))
    for step in _steps(workflow):
        if "astral-sh/setup-uv@" in step.get("uses", ""):
            version = (step.get("with") or {}).get("version", "")
            assert re.fullmatch(r"\d+\.\d+\.\d+", version), (
                f"{path.as_posix()}: setup-uv must pin an exact uv version, got {version!r}"
            )


@pytest.mark.parametrize(
    "path", WORKFLOWS_AND_ACTIONS, ids=lambda p: p.relative_to(".github").as_posix()
)
def test_setup_python_pins_to_python_version_file(path):
    """Every actions/setup-python step must pin Python via .python-version rather than a floating version."""
    workflow = yaml.safe_load(path.read_text(encoding="utf-8"))
    for step in _steps(workflow):
        if "actions/setup-python@" in step.get("uses", ""):
            step_with = step.get("with") or {}
            assert step_with.get("python-version-file") == ".python-version", (
                f"{path.as_posix()}: {step.get('name')!r} must set python-version-file: .python-version, "
                f"got {step_with!r}"
            )
            assert "python-version" not in step_with, (
                f"{path.as_posix()}: {step.get('name')!r} must not hardcode python-version, "
                f"got {step_with!r}"
            )


def _steps_reading_python_version_file_before_checkout(
    workflow: dict[str, object],
) -> list[tuple[str, str]]:
    """Return (job_name, step_label) pairs that read .python-version before actions/checkout@ in the same job."""
    raw_jobs = workflow.get("jobs")
    if not isinstance(raw_jobs, dict):
        return []

    violations: list[tuple[str, str]] = []
    for job_name, job in raw_jobs.items():
        if not isinstance(job, dict):
            continue
        raw_steps = job.get("steps")
        if not isinstance(raw_steps, list):
            continue
        checked_out = False
        for step in raw_steps:
            if not isinstance(step, dict):
                continue
            uses = str(step.get("uses") or "")
            if "actions/checkout@" in uses:
                checked_out = True
                continue
            raw_with = step.get("with")
            step_with = raw_with if isinstance(raw_with, dict) else {}
            reads_version_file = (
                "actions/setup-python@" in uses
                and bool(step_with.get("python-version-file"))
            ) or uses == "./.github/actions/setup-python-uv"
            if reads_version_file and not checked_out:
                label = str(step.get("name") or uses)
                violations.append((str(job_name), label))
    return violations


@pytest.mark.parametrize("path", WORKFLOWS, ids=lambda p: p.name)
def test_python_version_file_setup_follows_checkout(path):
    """Every workflow step reading .python-version must run after actions/checkout@ in the same job."""
    workflow = yaml.safe_load(path.read_text(encoding="utf-8"))
    violations = _steps_reading_python_version_file_before_checkout(workflow)
    assert not violations, (
        f"{path.name}: steps reading .python-version must follow actions/checkout@ in the same job: {violations}"
    )


def test_checkout_before_python_version_file_guard_catches_missing_checkout():
    """Omitting or deferring actions/checkout@ before python-version-file setup must fail the guard."""
    pr_workflow = yaml.safe_load(
        Path(".github/workflows/pr-automation.yml").read_text(encoding="utf-8")
    )
    check_steps = pr_workflow["jobs"]["check-queue"]["steps"]
    pr_workflow["jobs"]["check-queue"]["steps"] = [
        step
        for step in check_steps
        if "actions/checkout@" not in str(step.get("uses") or "")
    ]
    assert _steps_reading_python_version_file_before_checkout(pr_workflow) == [
        ("check-queue", "Set up Python")
    ]

    ci_workflow = yaml.safe_load(
        Path(".github/workflows/ci.yml").read_text(encoding="utf-8")
    )
    static_steps = ci_workflow["jobs"]["static-checks"]["steps"]
    checkout_steps = [
        step
        for step in static_steps
        if "actions/checkout@" in str(step.get("uses") or "")
    ]
    non_checkout_steps = [
        step
        for step in static_steps
        if "actions/checkout@" not in str(step.get("uses") or "")
    ]
    # Moving checkout after setup-python-uv must also be caught.
    ci_workflow["jobs"]["static-checks"]["steps"] = [
        *non_checkout_steps,
        *checkout_steps,
    ]
    assert _steps_reading_python_version_file_before_checkout(ci_workflow) == [
        ("static-checks", "Set up Python and uv")
    ]


def test_setup_python_uv_composite_action_centralizes_setup_uv():
    """All uv workflows must delegate to ./.github/actions/setup-python-uv with pinned toolchain versions."""
    action_path = Path(".github/actions/setup-python-uv/action.yml")
    assert action_path.is_file(), "Missing .github/actions/setup-python-uv/action.yml"
    action = yaml.safe_load(action_path.read_text(encoding="utf-8"))
    steps = list(_steps(action))

    inputs = action.get("inputs") or {}
    cache_suffix_input = inputs.get("cache-suffix") or {}
    assert cache_suffix_input.get("required") is True, (
        "setup-python-uv must mark cache-suffix as required: true"
    )
    assert "default" not in cache_suffix_input, (
        "setup-python-uv must not define a default for cache-suffix"
    )
    assert (inputs.get("cache-dependency-glob") or {}).get("required") is False
    assert (inputs.get("cache-dependency-glob") or {}).get("default") == "**/uv.lock"
    assert (inputs.get("sync-args") or {}).get("required") is False
    assert (inputs.get("sync-args") or {}).get("default") == ""

    setup_uv = next(
        (s for s in steps if "astral-sh/setup-uv@" in s.get("uses", "")), None
    )
    assert setup_uv is not None, "Composite action missing astral-sh/setup-uv step"
    assert FULL_SHA.match(setup_uv["uses"])
    setup_uv_with = setup_uv.get("with") or {}
    assert setup_uv_with.get("version") == "0.13.1"
    assert setup_uv_with.get("enable-cache") is True
    assert setup_uv_with.get("cache-suffix") == "${{ inputs.cache-suffix }}"
    assert (
        setup_uv_with.get("cache-dependency-glob")
        == "${{ inputs.cache-dependency-glob }}"
    )

    setup_py = next(
        (s for s in steps if "actions/setup-python@" in s.get("uses", "")), None
    )
    assert setup_py is not None, "Composite action missing actions/setup-python step"
    assert FULL_SHA.match(setup_py["uses"])
    setup_py_with = setup_py.get("with") or {}
    assert setup_py_with.get("python-version-file") == ".python-version"
    assert "python-version" not in setup_py_with
    assert steps.index(setup_py) < steps.index(setup_uv), (
        "actions/setup-python must run before astral-sh/setup-uv so setup-uv detects the pinned Python version"
    )

    caller_count = 0
    for wf_path in WORKFLOWS:
        workflow = yaml.safe_load(wf_path.read_text(encoding="utf-8"))
        direct_uv = [
            s["uses"]
            for s in _steps(workflow)
            if "astral-sh/setup-uv@" in s.get("uses", "")
        ]
        assert not direct_uv, (
            f"{wf_path.name} must use ./.github/actions/setup-python-uv instead of direct {direct_uv}"
        )
        for job_name, job in (workflow.get("jobs") or {}).items():
            for step in job.get("steps") or []:
                if step.get("uses") == "./.github/actions/setup-python-uv":
                    caller_count += 1
                    cache_suffix = (step.get("with") or {}).get("cache-suffix")
                    assert isinstance(cache_suffix, str) and cache_suffix.strip(), (
                        f"{wf_path.name}:{job_name} must pass a non-empty cache-suffix "
                        f"to ./.github/actions/setup-python-uv, got {cache_suffix!r}"
                    )
    assert caller_count >= 12, (
        f"Expected at least 12 setup-python-uv callers across workflows, found {caller_count}"
    )


@pytest.mark.parametrize("path", WORKFLOWS, ids=lambda p: p.name)
def test_model_weight_caches_restore_only_on_an_exact_key(path):
    """A prefix restore would hand a run weights saved for another manifest."""
    workflow = yaml.safe_load(path.read_text(encoding="utf-8"))
    for step in _steps(workflow):
        if "actions/cache@" not in step.get("uses", ""):
            continue
        cache = step.get("with") or {}
        if str(cache.get("key", "")).startswith("model-weights-"):
            assert "restore-keys" not in cache, (
                f"{path.name}: {step.get('name')!r} restores model weights by prefix"
            )


@pytest.mark.parametrize("path", WORKFLOWS, ids=lambda p: p.name)
def test_every_job_declares_a_timeout(path):
    """Without one, a hung job holds a runner for GitHub's six-hour default."""
    workflow = yaml.safe_load(path.read_text(encoding="utf-8"))
    missing = [
        name
        for name, job in (workflow.get("jobs") or {}).items()
        if "uses" not in job and "timeout-minutes" not in job
    ]
    assert not missing, f"{path.name}: jobs without timeout-minutes: {missing}"


@pytest.mark.parametrize("path", WORKFLOWS, ids=lambda p: p.name)
def test_checkouts_do_not_persist_credentials(path):
    """A persisted token sits in .git/config for every later step to read."""
    workflow = yaml.safe_load(path.read_text(encoding="utf-8"))
    for job_name, job in (workflow.get("jobs") or {}).items():
        for step in job.get("steps") or []:
            if "actions/checkout@" not in step.get("uses", ""):
                continue
            persist = (step.get("with") or {}).get("persist-credentials")
            assert persist is False, (
                f"{path.name}: {job_name} checks out with persisted credentials"
            )


def test_scheduled_audit_splits_readonly_staging_from_app_publish():
    """maintenance.yml must isolate untrusted package test execution from write/App credentials."""
    path = Path(".github/workflows/maintenance.yml")
    raw_text = path.read_text(encoding="utf-8")
    workflow = yaml.safe_load(raw_text)

    assert workflow.get("permissions") == {}
    concurrency = workflow.get("concurrency") or {}
    assert concurrency.get("cancel-in-progress") is False
    assert "@fderuiter/security-team" not in raw_text
    assert "@fderuiter/maintainers" not in raw_text
    assert "reportLower.includes" not in raw_text

    jobs = workflow.get("jobs") or {}
    assert "audit-and-stage" in jobs
    assert "publish-remediation" in jobs

    stage_job = jobs["audit-and-stage"]
    assert stage_job.get("permissions") == {"contents": "read"}
    assert stage_job.get("timeout-minutes") == 45

    stage_job_dump = yaml.safe_dump(stage_job)
    assert "REMEDIATION_APP_PRIVATE_KEY" not in stage_job_dump
    assert "REMEDIATION_APP_ID" not in stage_job_dump
    assert "--group dev" in stage_job_dump
    assert "--stage-dir" in stage_job_dump

    publish_job = jobs["publish-remediation"]
    assert publish_job.get("needs") == ["audit-and-stage"]
    assert "always()" in str(publish_job.get("if") or "")
    assert "needs.audit-and-stage.result != 'skipped'" in str(
        publish_job.get("if") or ""
    )
    assert publish_job.get("timeout-minutes") == 15
    assert publish_job.get("permissions") == {
        "contents": "read",
        "issues": "write",
    }
    publish_job_dump = yaml.safe_dump(publish_job)
    assert "--publish-from" in publish_job_dump
    assert "REMEDIATION_APP_ID" in publish_job_dump
    assert "REMEDIATION_APP_PRIVATE_KEY" in publish_job_dump


def test_scheduled_link_audit_runs_live_validation_with_readonly_permissions():
    """maintenance.yml must run live validate_links.py on schedule and workflow_dispatch with read-only permissions."""
    path = Path(".github/workflows/maintenance.yml")
    assert path.exists(), "Missing .github/workflows/maintenance.yml"
    workflow = yaml.safe_load(path.read_text(encoding="utf-8"))

    triggers = workflow.get("on") or workflow.get(True) or {}
    assert "schedule" in triggers
    assert "workflow_dispatch" in triggers
    assert workflow.get("permissions") == {}

    jobs = workflow.get("jobs") or {}
    assert "link-audit" in jobs
    job = jobs["link-audit"]
    assert job.get("permissions") == {"contents": "read"}

    steps = job.get("steps") or []
    link_step = next(
        (s for s in steps if "scripts/validate_links.py" in s.get("run", "")), None
    )
    assert link_step is not None
    assert "--local-only" not in link_step.get("run", "")
    assert "tee link_audit.log" in link_step.get("run", "")
    assert (link_step.get("env") or {}).get(
        "GITHUB_TOKEN"
    ) == "${{ secrets.GITHUB_TOKEN }}"

    upload_step = next(
        (s for s in steps if "actions/upload-artifact@" in s.get("uses", "")), None
    )
    assert upload_step is not None
    assert upload_step.get("if") == "failure()"
    assert (upload_step.get("with") or {}).get("retention-days") == 7

    assert "report-nightly-failures" in jobs
    report_job = jobs["report-nightly-failures"]
    assert report_job.get("runs-on") == "ubuntu-latest"
    assert report_job.get("permissions") == {"issues": "write"}
    assert report_job.get("timeout-minutes") is not None
    assert set(report_job.get("needs") or []) == {
        "cross-os-tests",
        "cross-os-lite-smoke",
        "link-audit",
    }
    report_steps = report_job.get("steps") or []
    assert not any("actions/checkout@" in s.get("uses", "") for s in report_steps)
    assert not any("setup-python-uv" in s.get("uses", "") for s in report_steps)
    assert "uv sync" not in yaml.safe_dump(report_steps)
    script_step = next(
        (s for s in report_steps if "actions/github-script@" in s.get("uses", "")),
        None,
    )
    assert script_step is not None
    assert "${{" not in (script_step.get("with") or {}).get("script", "")


def test_ci_cross_os_smoke_job_is_readonly_and_pinned():
    """ci.yml cross-os-smoke must remain strictly read-only with pinned checkout and timeout."""
    path = Path(".github/workflows/ci.yml")
    workflow = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert workflow.get("permissions") == {}
    jobs = workflow.get("jobs") or {}
    assert "cross-os-smoke" in jobs
    smoke_job = jobs["cross-os-smoke"]
    assert smoke_job.get("permissions") == {"contents": "read"}
    assert smoke_job.get("timeout-minutes") is not None
    assert (smoke_job.get("strategy") or {}).get("matrix", {}).get("os") == [
        "windows-latest",
        "macos-latest",
    ]


def test_classify_pr_workflow_filters_main_scopes_permissions_and_checks_out_main():
    """pr-classify.yml must avoid pull_request_target, restrict to main in-repo PRs, use workflow-level concurrency, default to empty permissions, and check out main."""
    path = Path(".github/workflows/pr-classify.yml")
    raw_text = path.read_text(encoding="utf-8")
    workflow = yaml.safe_load(raw_text)

    triggers = workflow.get("on") or workflow.get(True) or {}
    assert "pull_request_target" not in triggers
    pr_trigger = triggers.get("pull_request") or {}
    assert pr_trigger.get("branches") == ["main"]
    assert "closed" in (pr_trigger.get("types") or [])
    pr_review = triggers.get("pull_request_review") or {}
    assert pr_review.get("types") == ["submitted", "dismissed"]
    assert workflow.get("permissions") == {}
    assert workflow.get("concurrency") == {
        "group": "pr-classify-${{ github.event.pull_request.number || github.ref }}",
        "cancel-in-progress": True,
    }

    jobs = workflow.get("jobs") or {}
    assert "classify" in jobs
    classify_job = jobs["classify"]
    assert "concurrency" not in classify_job
    job_if = str(classify_job.get("if") or "")
    assert "github.event.action != 'closed'" in job_if
    assert job_if.count("github.event.pull_request.state == 'open'") >= 2
    assert "github.event.pull_request.base.ref == 'main'" in job_if
    assert (
        "github.event.pull_request.head.repo.full_name == github.repository" in job_if
    )
    assert "github.event.action != 'labeled'" in job_if
    assert "github.event.action != 'unlabeled'" in job_if
    assert (
        'contains(fromJSON(\'["automerge","disable-automerge","security","dependencies"]\'), github.event.label.name)'
        in job_if
    )
    assert classify_job.get("permissions") == {
        "contents": "read",
        "issues": "write",
        "pull-requests": "write",
        "statuses": "write",
    }

    steps = classify_job.get("steps") or []
    checkout_steps = [s for s in steps if "actions/checkout@" in s.get("uses", "")]
    assert len(checkout_steps) == 1
    checkout_with = checkout_steps[0].get("with") or {}
    assert checkout_with.get("ref") == "refs/heads/main"
    assert checkout_with.get("persist-credentials") is False
    assert "pull_request.head" not in str(checkout_with)

    extract_step = next(
        (s for s in steps if s.get("name") == "Extract PR Metadata"), None
    )
    assert extract_step is not None
    assert extract_step.get("id") == "extract-pr-metadata"
    for gated_name in ("Run Classifier Script", "Sync PR Labels & Post Status Check"):
        gated_step = next((s for s in steps if s.get("name") == gated_name), None)
        assert gated_step is not None
        assert (
            gated_step.get("if")
            == "steps.extract-pr-metadata.outputs.pr_open == 'true'"
        )


@pytest.mark.parametrize(
    "path", WORKFLOWS_AND_ACTIONS, ids=lambda p: p.relative_to(".github").as_posix()
)
def test_uv_sync_enforces_frozen_lockfile(path):
    """Every uv sync in CI workflows and composite actions must pass --frozen so uv.lock hashes are enforced."""
    workflow = yaml.safe_load(path.read_text(encoding="utf-8"))
    for step in _steps(workflow):
        run_script = step.get("run") or ""
        for match in re.finditer(r"(?:^|[;&|\n])\s*uv\s+sync\b([^\n;|&]*)", run_script):
            args = match.group(1)
            assert "--frozen" in args.split(), (
                f"{path.as_posix()}: {step.get('name')!r} runs 'uv sync' without --frozen: {match.group(0).strip()!r}"
            )


@pytest.mark.parametrize(
    "path", WORKFLOWS_AND_ACTIONS, ids=lambda p: p.relative_to(".github").as_posix()
)
def test_workflows_never_use_uv_run_with_unpinned_packages(path):
    """uv run --with bypasses uv.lock SHA-256 hashes and must never appear in workflows or composite actions."""
    workflow = yaml.safe_load(path.read_text(encoding="utf-8"))
    for step in _steps(workflow):
        run_script = step.get("run") or ""
        assert not re.search(
            r"\buv\s+run\b[^\n]*\s--with(?:=|\s|-editable\b|-requirements\b)",
            run_script,
        ), f"{path.as_posix()}: {step.get('name')!r} invokes unpinned 'uv run --with'"
        assert not re.search(r"\buvx\b", run_script), (
            f"{path.as_posix()}: {step.get('name')!r} invokes unpinned 'uvx'"
        )


@pytest.mark.parametrize("path", WORKFLOWS, ids=lambda p: p.name)
def test_workflows_declare_readonly_default_permissions(path):
    """Every workflow must declare explicit top-level permissions, and code/Python workflows must default to read-only or empty."""
    workflow = yaml.safe_load(path.read_text(encoding="utf-8"))
    perms = workflow.get("permissions")
    assert isinstance(perms, dict), (
        f"{path.name}: missing explicit top-level permissions mapping"
    )
    if not perms:
        jobs = workflow.get("jobs") or {}
        assert jobs and all(
            isinstance(job.get("permissions"), dict)
            for job in jobs.values()
            if isinstance(job, dict)
        ), (
            f"{path.name}: top-level permissions: {{}} requires every job to declare explicit permissions"
        )
    runs_repo_code_or_python = any(
        any(
            action in step.get("uses", "")
            for action in (
                "actions/checkout@",
                "actions/setup-python@",
                "astral-sh/setup-uv@",
                "./.github/actions/setup-python-uv",
            )
        )
        for step in _steps(workflow)
    )
    if runs_repo_code_or_python:
        assert perms in ({}, {"contents": "read"}), (
            f"{path.name}: workflows checking out code or running Python must default to read-only or empty permissions, got {perms!r}"
        )


def test_auto_merge_controller_isolates_readonly_check_queue_from_write_merge_job():
    """pr-automation.yml must poll queues in a read-only job and run auto-merge on stdlib Python 3.12."""
    path = Path(".github/workflows/pr-automation.yml")
    workflow = yaml.safe_load(path.read_text(encoding="utf-8"))

    assert workflow.get("permissions") == {}
    assert "concurrency" not in workflow

    jobs = workflow.get("jobs") or {}
    assert "check-queue" in jobs
    assert "auto-merge" in jobs

    check_job = jobs["check-queue"]
    assert check_job.get("permissions") == {
        "contents": "read",
        "pull-requests": "read",
    }
    assert check_job.get("timeout-minutes") == 5
    assert check_job.get("concurrency") == {
        "group": "auto-merge-check-queue",
        "cancel-in-progress": True,
    }
    check_if = str(check_job.get("if") or "")
    assert "github.event.workflow_run.conclusion == 'success'" in check_if
    assert "github.event.workflow_run.event == 'pull_request'" in check_if
    assert "github.event.workflow_run.pull_requests[0] != null" in check_if
    assert "github.event.workflow_run.event == 'merge_group'" in check_if
    assert "github.event.pull_request.state == 'open'" in check_if
    assert "github.event.workflow_run.event == 'push'" not in check_if
    assert check_job.get("outputs") == {
        "has_eligible": "${{ steps.check-queue.outputs.has_eligible }}"
    }
    check_steps = check_job.get("steps") or []
    assert not any("actions/github-script@" in s.get("uses", "") for s in check_steps)
    assert not any("astral-sh/setup-uv@" in s.get("uses", "") for s in check_steps)
    check_checkout = next(
        (s for s in check_steps if "actions/checkout@" in s.get("uses", "")), None
    )
    assert check_checkout is not None
    assert (check_checkout.get("with") or {}).get("ref") == "refs/heads/main"
    assert (check_checkout.get("with") or {}).get("persist-credentials") is False
    check_setup_py = next(
        (s for s in check_steps if "actions/setup-python@" in s.get("uses", "")), None
    )
    assert check_setup_py is not None
    check_setup_py_with = check_setup_py.get("with") or {}
    assert check_setup_py_with.get("python-version-file") == ".python-version"
    assert "python-version" not in check_setup_py_with
    check_run_step = next(
        (s for s in check_steps if s.get("id") == "check-queue"), None
    )
    assert check_run_step is not None
    assert (
        check_run_step.get("run", "").strip()
        == "python -m scripts.auto_merge_controller --check-only"
    )
    assert "uv" not in yaml.safe_dump(check_steps)

    merge_job = jobs["auto-merge"]
    merge_keys = list(merge_job.keys())
    assert merge_job.get("needs") == ["check-queue"]
    assert merge_job.get("if") == "needs.check-queue.outputs.has_eligible == 'true'"
    assert merge_keys.index("needs") < merge_keys.index("concurrency")
    assert merge_keys.index("if") < merge_keys.index("concurrency")
    assert merge_job.get("concurrency") == {
        "group": "auto-merge-controller",
        "cancel-in-progress": False,
    }
    assert merge_job.get("permissions") == {
        "contents": "write",
        "pull-requests": "write",
        "issues": "write",
        "actions": "write",
        "checks": "read",
        "statuses": "read",
    }

    merge_steps = merge_job.get("steps") or []
    assert not any("astral-sh/setup-uv@" in s.get("uses", "") for s in merge_steps)
    setup_py = next(
        (s for s in merge_steps if "actions/setup-python@" in s.get("uses", "")), None
    )
    assert setup_py is not None
    setup_py_with = setup_py.get("with") or {}
    assert setup_py_with.get("python-version-file") == ".python-version"
    assert "python-version" not in setup_py_with

    run_step = next(
        (s for s in merge_steps if s.get("name") == "Run Auto-Merge Controller"), None
    )
    assert run_step is not None
    assert run_step.get("run", "").strip() == "python -m scripts.auto_merge_controller"
    assert "uv" not in yaml.safe_dump(merge_steps)


STATUS_CHECK_FUNCTION_RE = re.compile(
    r"\b(?:always|success|failure|cancelled)\s*\(\s*\)"
)


def _normalize_job_needs(needs: object) -> list[str]:
    if needs is None:
        return []
    if isinstance(needs, str):
        return [needs]
    if isinstance(needs, list):
        return [str(item) for item in needs]
    return []


def _jobs_missing_status_check_for_conditional_transitive_ancestors(
    workflow: dict[str, object],
) -> list[tuple[str, list[str]]]:
    """Return jobs that depend transitively on a conditional ancestor without an explicit status check function."""
    raw_jobs = workflow.get("jobs")
    if not isinstance(raw_jobs, dict):
        return []
    jobs: dict[str, dict[str, object]] = {
        str(name): job for name, job in raw_jobs.items() if isinstance(job, dict)
    }

    violations: list[tuple[str, list[str]]] = []
    for job_name, job in jobs.items():
        direct_needs = _normalize_job_needs(job.get("needs"))
        transitive_ancestors: set[str] = set()
        stack: list[str] = []
        for parent in direct_needs:
            if parent in jobs:
                stack.extend(_normalize_job_needs(jobs[parent].get("needs")))
        while stack:
            anc = stack.pop()
            if anc in transitive_ancestors:
                continue
            transitive_ancestors.add(anc)
            if anc in jobs:
                stack.extend(_normalize_job_needs(jobs[anc].get("needs")))

        conditional_transitive = sorted(
            anc
            for anc in transitive_ancestors
            if anc in jobs
            and jobs[anc].get("if") is not None
            and str(jobs[anc].get("if")).strip()
        )
        if not conditional_transitive:
            continue

        job_if = str(job.get("if") or "")
        if not STATUS_CHECK_FUNCTION_RE.search(job_if):
            violations.append((job_name, conditional_transitive))

    return violations


@pytest.mark.parametrize("path", WORKFLOWS, ids=lambda p: p.name)
def test_jobs_with_conditional_transitive_ancestors_declare_status_check_function(path):
    """Any job chaining behind a conditional transitive ancestor must declare always(), success(), failure(), or cancelled()."""
    workflow = yaml.safe_load(path.read_text(encoding="utf-8"))
    violations = _jobs_missing_status_check_for_conditional_transitive_ancestors(
        workflow
    )
    assert not violations, (
        f"{path.name}: jobs with conditional transitive ancestors must declare an explicit "
        f"status check function (always(), success(), failure(), or cancelled()) so skipped "
        f"ancestors do not trigger implicit success() skips: {violations}"
    )


def test_conditional_transitive_ancestor_guard_flags_unprotected_release_publish():
    """Reverting release.yml jobs.publish.if to omit a status check function must fail the static guard."""
    release_path = Path(".github/workflows/release.yml")
    workflow = yaml.safe_load(release_path.read_text(encoding="utf-8"))
    workflow["jobs"]["publish"]["if"] = "github.event_name == 'release'"
    violations = _jobs_missing_status_check_for_conditional_transitive_ancestors(
        workflow
    )
    assert violations == [("publish", ["check-packaging-changes", "validate-release"])]


def test_reusable_workflows_enforce_least_privilege_valid_callers_and_safe_inputs():
    """Reusable workflows must use workflow_call, least-privilege permissions, valid local caller targets, and no inline inputs interpolation in run blocks."""
    reusable_paths = sorted(Path(".github/workflows").glob("reusable-*.yml"))
    assert {p.name for p in reusable_paths} >= {
        "reusable-build-lite-executable.yml",
        "reusable-heavy-tests.yml",
        "reusable-verify-offline-bundle.yml",
    }

    inline_inputs_re = re.compile(r"\$\{\{\s*inputs\.")
    for path in reusable_paths:
        workflow = yaml.safe_load(path.read_text(encoding="utf-8"))
        triggers = workflow.get("on") or workflow.get(True) or {}
        assert "workflow_call" in triggers, (
            f"{path.name} must declare a workflow_call trigger"
        )
        assert workflow.get("permissions") == {}, (
            f"{path.name} must declare top-level permissions: {{}}"
        )
        jobs = workflow.get("jobs") or {}
        assert jobs, f"{path.name} must define at least one job"
        for job_name, job in jobs.items():
            assert job.get("permissions") == {"contents": "read"}, (
                f"{path.name}:{job_name} must declare job-level permissions: {{contents: read}}"
            )
            for step in job.get("steps") or []:
                run_script = str(step.get("run") or "")
                assert not inline_inputs_re.search(run_script), (
                    f"{path.name}:{job_name} step {step.get('name')!r} must pass workflow_call inputs via env: rather than inline ${{{{ inputs.* }}}} in run:"
                )

    caller_pairs = 0
    for wf_path in WORKFLOWS:
        workflow = yaml.safe_load(wf_path.read_text(encoding="utf-8"))
        for job_name, job in (workflow.get("jobs") or {}).items():
            uses = job.get("uses")
            if not isinstance(uses, str):
                continue
            assert uses.startswith("./.github/workflows/"), (
                f"{wf_path.name}:{job_name} must call local reusable workflows under ./.github/workflows/, got {uses!r}"
            )
            target_path = Path(uses.removeprefix("./"))
            assert target_path.is_file(), (
                f"{wf_path.name}:{job_name} references missing reusable workflow {uses!r}"
            )
            target_wf = yaml.safe_load(target_path.read_text(encoding="utf-8"))
            target_triggers = target_wf.get("on") or target_wf.get(True) or {}
            assert "workflow_call" in target_triggers, (
                f"{wf_path.name}:{job_name} calls {uses!r} which lacks workflow_call trigger"
            )
            assert "steps" not in job, (
                f"{wf_path.name}:{job_name} must not define inline steps when calling {uses!r}"
            )
            caller_pairs += 1

    assert caller_pairs >= 6, (
        f"Expected at least 6 reusable workflow caller jobs across ci.yml and maintenance.yml, found {caller_pairs}"
    )


def _strip_shell_comments(script: str) -> str:
    """Drop full-line shell comments and join backslash line continuations."""
    lines = [line for line in script.splitlines() if not line.lstrip().startswith("#")]
    return re.sub(r"\\\n\s*", " ", "\n".join(lines))


def _unpinned_hook_commands(script: str) -> list[str]:
    """Return unpinned npm or uv package install commands found in a shell script."""
    active = _strip_shell_comments(script)
    violations: list[str] = []
    for match in UNPINNED_NPM_HOOK_COMMAND.finditer(active):
        violations.append(match.group(0).strip())
    for match in re.finditer(
        r"(?:^|[;&|\n])\s*(?:[A-Za-z_][A-Za-z0-9_]*=\S+\s+)*uv\s+sync\b([^\n;|&]*)",
        active,
    ):
        args = match.group(1)
        if "--frozen" not in args.split():
            violations.append(match.group(0).strip())
    return violations


@pytest.mark.parametrize("path", CLAUDE_HOOKS, ids=lambda p: p.name)
def test_claude_hooks_block_unpinned_package_installs(path: Path) -> None:
    """Claude hook scripts must never run unpinned npm installs, npx, or unfrozen uv sync."""
    assert CLAUDE_HOOKS, "Expected at least one hook script under .claude/hooks/"
    violations = _unpinned_hook_commands(path.read_text(encoding="utf-8"))
    assert not violations, (
        f"{path.as_posix()} contains unpinned package install commands: {violations}"
    )


def test_claude_hook_pinning_guard_catches_unpinned_commands() -> None:
    """The Claude hook pinning guard must flag unpinned npm/npx/uv commands and allow pinned equivalents."""
    for bad in (
        'PUPPETEER_SKIP_DOWNLOAD=1 npm install --prefix "$MMDC_DIR" @mermaid-js/mermaid-cli@12.0.0',
        "npm i @mermaid-js/mermaid-cli@12.0.0",
        "npm add @mermaid-js/mermaid-cli@12.0.0",
        "npx @mermaid-js/mermaid-cli --version",
        "uv sync --all-groups",
    ):
        assert _unpinned_hook_commands(bad), f"Expected guard to flag: {bad!r}"

    safe_script = "\n".join(
        [
            "# npm install is forbidden in hooks",
            "uv sync --frozen --all-groups",
            'PUPPETEER_SKIP_DOWNLOAD=1 npm ci --prefix "$MMDC_DIR" --no-audit --no-fund',
        ]
    )
    assert _unpinned_hook_commands(safe_script) == []


def test_claude_hook_mmdc_manifests_pin_exact_versions_and_sha512_hashes() -> None:
    """The committed mermaid-cli manifests must pin exact versions and record SHA-512 integrity hashes."""
    pkg_path = Path(".claude/hooks/mmdc/package.json")
    lock_path = Path(".claude/hooks/mmdc/package-lock.json")
    assert pkg_path.is_file(), "Missing .claude/hooks/mmdc/package.json"
    assert lock_path.is_file(), "Missing .claude/hooks/mmdc/package-lock.json"

    pkg = json.loads(pkg_path.read_text(encoding="utf-8"))
    assert pkg.get("private") is True, f"{pkg_path.as_posix()} must set 'private': true"

    assert not pkg.get("dependencies"), (
        f"{pkg_path.as_posix()} must keep mermaid-cli in devDependencies (not runtime dependencies)"
    )
    dev_deps = pkg.get("devDependencies")
    assert isinstance(dev_deps, dict) and "@mermaid-js/mermaid-cli" in dev_deps, (
        f"{pkg_path.as_posix()} must declare '@mermaid-js/mermaid-cli' in devDependencies"
    )

    for section in (
        "dependencies",
        "devDependencies",
        "optionalDependencies",
        "peerDependencies",
    ):
        mapping = pkg.get(section)
        if mapping is None:
            continue
        assert isinstance(mapping, dict)
        for name, spec in mapping.items():
            assert isinstance(spec, str) and EXACT_SEMVER.fullmatch(spec), (
                f"{pkg_path.as_posix()}: {section}.{name} must pin an exact semver version "
                f"without range prefixes, got {spec!r}"
            )

    lock = json.loads(lock_path.read_text(encoding="utf-8"))
    lockfile_version = lock.get("lockfileVersion")
    assert isinstance(lockfile_version, int) and lockfile_version >= 3, (
        f"{lock_path.as_posix()} must use lockfileVersion >= 3, got {lockfile_version!r}"
    )

    packages = lock.get("packages")
    assert isinstance(packages, dict) and "" in packages, (
        f"{lock_path.as_posix()} must contain a root '' entry in packages"
    )
    root_entry = packages[""]
    assert isinstance(root_entry, dict)
    assert not root_entry.get("dependencies"), (
        f"{lock_path.as_posix()} root entry must not declare runtime dependencies"
    )
    assert root_entry.get("devDependencies") == dev_deps, (
        f"{lock_path.as_posix()} root devDependencies must match {pkg_path.as_posix()}"
    )

    mmdc_entry = packages.get("node_modules/@mermaid-js/mermaid-cli")
    assert isinstance(mmdc_entry, dict), (
        f"{lock_path.as_posix()} missing node_modules/@mermaid-js/mermaid-cli entry"
    )
    assert mmdc_entry.get("version") == dev_deps["@mermaid-js/mermaid-cli"], (
        f"{lock_path.as_posix()} mermaid-cli version {mmdc_entry.get('version')!r} "
        f"does not match package.json {dev_deps['@mermaid-js/mermaid-cli']!r}"
    )

    non_root_packages = [
        (pkg_key, entry)
        for pkg_key, entry in packages.items()
        if pkg_key != "" and isinstance(entry, dict) and entry.get("link") is not True
    ]
    assert non_root_packages, (
        f"{lock_path.as_posix()} must contain resolved packages with integrity hashes"
    )
    non_dev_packages = [
        pkg_key for pkg_key, entry in non_root_packages if entry.get("dev") is not True
    ]
    assert not non_dev_packages, (
        f"{lock_path.as_posix()} packages missing 'dev': true (must remain development-scoped): "
        f"{non_dev_packages}"
    )
    missing_or_invalid_hashes = [
        pkg_key
        for pkg_key, entry in non_root_packages
        if not isinstance(entry.get("integrity"), str)
        or not SHA512_INTEGRITY.fullmatch(entry["integrity"])
    ]
    assert not missing_or_invalid_hashes, (
        f"{lock_path.as_posix()} packages missing valid sha512 integrity hashes: "
        f"{missing_or_invalid_hashes}"
    )
