"""Audit and reconcile main branch ruleset enforcement and pull-request branch freshness.

Supports four complementary modes:
1. Offline canonical schema check (`--check`, default): verifies `.github/rulesets/main.json`
   enforces active main-branch protection with zero bypass actors, code-owner review,
   stale-review dismissal, linear history, strict Required CI checks, and
   `do_not_enforce_on_create: false`.
2. Live GitHub API enforcement check (`--live`): queries the GitHub Repository Rulesets API
   to confirm an active branch ruleset on `refs/heads/main` enforces every required rule
   with zero `bypass_actors`.
3. Idempotent ruleset reconciliation (`--apply`, with optional `--dry-run`): validates
   `.github/rulesets/main.json` with `validate_ruleset_payload`, creates or updates the
   `Protect Main Branch` ruleset via the GitHub Repository Rulesets REST API (using a
   short-lived GitHub App token scoped to `administration: write` or an explicit token),
   and re-verifies live enforcement with `audit_live_rulesets`.
4. Branch freshness check (`--check-freshness`): verifies that non-`main` branches and
   pull-request head commits contain current `origin/main` as an ancestor.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import requests

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts._github_app_auth import (  # noqa: E402
    create_github_app_jwt as create_github_app_jwt,
)
from scripts._github_app_auth import (  # noqa: E402
    mint_github_app_installation_token as _mint_github_app_installation_token,
)
from scripts._github_app_auth import (  # noqa: E402
    resolve_github_app_token,
)

DEFAULT_RULESET_PATH = REPO_ROOT / ".github" / "rulesets" / "main.json"
DEFAULT_REPOSITORY = "fderuiter/sortify"
MAIN_REF = "refs/heads/main"
ORIGIN_MAIN_REF = "refs/remotes/origin/main"
REQUIRED_CI_CONTEXT = "Required CI"
REQUIRED_CODEQL_CONTEXTS = ("Analyze (python)", "Analyze (actions)")
REQUIRED_STATUS_CHECK_CONTEXTS = (REQUIRED_CI_CONTEXT, *REQUIRED_CODEQL_CONTEXTS)
GITHUB_ACTIONS_INTEGRATION_ID = 15368
GITHUB_API_VERSION = "2022-11-28"
RULESET_SYNC_APP_ID_ENV = "RULESET_SYNC_APP_ID"
RULESET_SYNC_APP_PRIVATE_KEY_ENV = "RULESET_SYNC_APP_PRIVATE_KEY"
REQUIRED_SIMPLE_RULE_TYPES = ("deletion", "non_fast_forward", "linear_history")


def validate_ruleset_payload(
    payload: Any,
    *,
    source_label: str = ".github/rulesets/main.json",
) -> list[str]:
    """Validate a ruleset dictionary against Sortify's main-branch protection invariants."""
    errors: list[str] = []
    if not isinstance(payload, dict):
        return [
            f"{source_label}: expected top-level JSON object, got {type(payload).__name__}"
        ]

    if payload.get("target") != "branch":
        errors.append(
            f"{source_label}: expected target == 'branch', got {payload.get('target')!r}"
        )

    if payload.get("enforcement") != "active":
        errors.append(
            f"{source_label}: expected enforcement == 'active', got {payload.get('enforcement')!r}"
        )

    if "bypass_actors" not in payload:
        errors.append(f"{source_label}: missing explicit 'bypass_actors' field")
    elif payload.get("bypass_actors") != []:
        errors.append(
            f"{source_label}: expected zero bypass_actors ([]), got {payload.get('bypass_actors')!r}"
        )

    conditions = payload.get("conditions")
    ref_name = conditions.get("ref_name") if isinstance(conditions, dict) else None
    include_refs = ref_name.get("include") if isinstance(ref_name, dict) else None
    exclude_refs = ref_name.get("exclude") if isinstance(ref_name, dict) else None
    if not isinstance(include_refs, list) or not any(
        ref in (MAIN_REF, "~DEFAULT_BRANCH") for ref in include_refs
    ):
        errors.append(
            f"{source_label}: conditions.ref_name.include must target {MAIN_REF!r}, got {include_refs!r}"
        )
    if not isinstance(exclude_refs, list) or MAIN_REF in exclude_refs:
        errors.append(
            f"{source_label}: conditions.ref_name.exclude must be a list excluding {MAIN_REF!r}, got {exclude_refs!r}"
        )

    raw_rules = payload.get("rules")
    if not isinstance(raw_rules, list) or not raw_rules:
        errors.append(f"{source_label}: 'rules' must be a non-empty list")
        return errors

    rules_by_type: dict[str, dict[str, Any]] = {}
    for idx, rule in enumerate(raw_rules):
        if not isinstance(rule, dict):
            errors.append(f"{source_label}: rule #{idx} must be an object")
            continue
        rule_type = rule.get("type")
        if isinstance(rule_type, str) and rule_type:
            rules_by_type[rule_type] = rule

    for required_type in REQUIRED_SIMPLE_RULE_TYPES:
        if required_type not in rules_by_type:
            errors.append(f"{source_label}: missing required rule {required_type!r}")

    pr_rule = rules_by_type.get("pull_request")
    if pr_rule is None:
        errors.append(f"{source_label}: missing required rule 'pull_request'")
    else:
        pr_params = pr_rule.get("parameters")
        if not isinstance(pr_params, dict):
            errors.append(f"{source_label}: pull_request.parameters must be an object")
        else:
            if pr_params.get("require_code_owner_review") is not True:
                errors.append(
                    f"{source_label}: pull_request.parameters.require_code_owner_review must be true"
                )
            if pr_params.get("dismiss_stale_reviews_on_push") is not True:
                errors.append(
                    f"{source_label}: pull_request.parameters.dismiss_stale_reviews_on_push must be true"
                )
            if pr_params.get("required_review_thread_resolution") is not True:
                errors.append(
                    f"{source_label}: pull_request.parameters.required_review_thread_resolution must be true"
                )

    status_rule = rules_by_type.get("required_status_checks")
    if status_rule is None:
        errors.append(f"{source_label}: missing required rule 'required_status_checks'")
    else:
        status_params = status_rule.get("parameters")
        if not isinstance(status_params, dict):
            errors.append(
                f"{source_label}: required_status_checks.parameters must be an object"
            )
        else:
            if status_params.get("strict_required_status_checks_policy") is not True:
                errors.append(
                    f"{source_label}: required_status_checks.parameters.strict_required_status_checks_policy must be true"
                )
            if "do_not_enforce_on_create" not in status_params:
                errors.append(
                    f"{source_label}: required_status_checks.parameters missing explicit 'do_not_enforce_on_create'"
                )
            elif status_params.get("do_not_enforce_on_create") is not False:
                errors.append(
                    f"{source_label}: required_status_checks.parameters.do_not_enforce_on_create must be false"
                )

            checks = status_params.get("required_status_checks")
            if not isinstance(checks, list) or not checks:
                errors.append(
                    f"{source_label}: required_status_checks.parameters.required_status_checks must be a non-empty list"
                )
            else:
                for required_context in REQUIRED_STATUS_CHECK_CONTEXTS:
                    has_required_context = any(
                        isinstance(entry, dict)
                        and entry.get("context") == required_context
                        and entry.get("integration_id") == GITHUB_ACTIONS_INTEGRATION_ID
                        for entry in checks
                    )
                    if not has_required_context:
                        errors.append(
                            f"{source_label}: required_status_checks must require context "
                            f"{required_context!r} with integration_id {GITHUB_ACTIONS_INTEGRATION_ID}"
                        )

    return errors


def load_ruleset_file(
    ruleset_path: Path = DEFAULT_RULESET_PATH,
) -> tuple[dict[str, Any] | None, list[str]]:
    """Load and validate a tracked ruleset JSON file on disk."""
    try:
        raw_text = ruleset_path.read_text(encoding="utf-8")
    except OSError as exc:
        return None, [f"{ruleset_path}: failed to read ruleset file ({exc})"]

    try:
        payload = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        return None, [f"{ruleset_path}: invalid JSON ({exc})"]

    errors = validate_ruleset_payload(payload, source_label=str(ruleset_path))
    if errors or not isinstance(payload, dict):
        return None, errors
    return payload, []


def check_ruleset_file(ruleset_path: Path = DEFAULT_RULESET_PATH) -> list[str]:
    """Load and validate a tracked ruleset JSON file on disk."""
    _, errors = load_ruleset_file(ruleset_path)
    return errors


def _parse_repo(repo: str) -> tuple[str, str]:
    parts = [part.strip() for part in repo.split("/") if part.strip()]
    if len(parts) != 2:
        raise ValueError(f"Invalid repository format {repo!r}; expected 'owner/repo'.")
    return parts[0], parts[1]


def _github_headers(token: str | None) -> dict[str, str]:
    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": GITHUB_API_VERSION,
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def _mint_ruleset_app_token(
    app_id: str,
    private_key_pem: str,
    repo: str,
    *,
    session: Any | None = None,
) -> str:
    """Mint a short-lived GitHub App token scoped to administration:write for repo."""
    owner, repo_name = _parse_repo(repo)
    return _mint_github_app_installation_token(
        app_id,
        private_key_pem,
        owner,
        repo_name,
        permissions={"administration": "write"},
        session=session if session is not None else requests,
        api_version=GITHUB_API_VERSION,
    )


mint_github_app_installation_token = _mint_ruleset_app_token


def resolve_apply_token(
    repo: str,
    *,
    token: str | None = None,
    app_id: str | None = None,
    app_private_key: str | None = None,
    require_app_token: bool = False,
    session: Any | None = None,
) -> str:
    """Resolve an authentication token for --apply, preferring a scoped GitHub App token."""
    owner, repo_name = _parse_repo(repo)
    return resolve_github_app_token(
        owner,
        repo_name,
        app_id=app_id,
        app_private_key=app_private_key,
        fallback_token=token,
        require_app_token=require_app_token,
        permissions={"administration": "write"},
        session=session if session is not None else requests,
        app_id_env=RULESET_SYNC_APP_ID_ENV,
        app_private_key_env=RULESET_SYNC_APP_PRIVATE_KEY_ENV,
        missing_required_message=(
            f"{RULESET_SYNC_APP_ID_ENV} and {RULESET_SYNC_APP_PRIVATE_KEY_ENV} "
            "are required when --require-app-token is set."
        ),
        missing_any_message=(
            "No GitHub App credentials or GITHUB_TOKEN/GH_TOKEN available for --apply."
        ),
        error_cls=ValueError,
    )


def fetch_github_rulesets(
    repo: str,
    token: str | None,
    *,
    session: Any | None = None,
) -> list[dict[str, Any]]:
    """Fetch full ruleset definitions for a GitHub repository via the REST API."""
    owner, repo_name = _parse_repo(repo)
    base_url = f"https://api.github.com/repos/{owner}/{repo_name}/rulesets"
    headers = _github_headers(token)

    http = session if session is not None else requests
    resp = http.get(
        base_url,
        headers=headers,
        params={"includes_parents": "false", "per_page": 100},
        timeout=30,
    )
    resp.raise_for_status()
    summaries = resp.json()
    if not isinstance(summaries, list):
        raise ValueError("Unexpected response from GitHub rulesets list endpoint.")

    detailed_rulesets: list[dict[str, Any]] = []
    for summary in summaries:
        if not isinstance(summary, dict):
            continue
        if summary.get("target") not in (None, "branch"):
            continue
        ruleset_id = summary.get("id")
        if ruleset_id is None:
            continue
        detail_resp = http.get(
            f"{base_url}/{ruleset_id}",
            headers=headers,
            timeout=30,
        )
        detail_resp.raise_for_status()
        detail = detail_resp.json()
        if isinstance(detail, dict):
            detailed_rulesets.append(detail)
    return detailed_rulesets


def _http_status_code(exc: BaseException) -> int | None:
    response = getattr(exc, "response", None)
    status_code = getattr(response, "status_code", None)
    return status_code if isinstance(status_code, int) else None


def audit_live_rulesets(
    repo: str,
    token: str | None,
    *,
    session: Any | None = None,
) -> list[str]:
    """Verify at least one active live GitHub ruleset enforces main-branch protection."""
    try:
        rulesets = fetch_github_rulesets(repo, token, session=session)
    except (OSError, ValueError, requests.RequestException) as exc:
        status_code = _http_status_code(exc)
        if status_code == 401:
            return [
                f"live ruleset audit ({repo}) [permission_error]: HTTP 401 authentication/permission error "
                f"querying GitHub Rulesets API — verify token is present and valid ({exc})"
            ]
        if status_code == 403:
            return [
                f"live ruleset audit ({repo}) [permission_error]: HTTP 403 permission or GitHub plan error "
                f"querying GitHub Rulesets API — verify token has ruleset read permissions and repository plan "
                f"supports rulesets ({exc})"
            ]
        return [
            f"live ruleset audit ({repo}) [api_error]: failed to query GitHub Rulesets API ({exc})"
        ]

    if not rulesets:
        return [
            f"live ruleset audit ({repo}) [missing_ruleset]: no branch rulesets returned by GitHub API — "
            "provision .github/rulesets/main.json via sync-main-ruleset or GitHub Settings"
        ]

    candidate_errors: list[str] = []
    for ruleset in rulesets:
        name = str(ruleset.get("name") or f"id={ruleset.get('id')}")
        label = f"live ruleset drift {name!r} ({repo}) [ruleset_drift]"
        errs = validate_ruleset_payload(ruleset, source_label=label)
        if not errs:
            return []
        candidate_errors.extend(errs)

    return candidate_errors


def fetch_repository_settings(
    repo: str,
    token: str | None,
    *,
    session: Any | None = None,
) -> dict[str, Any]:
    """Fetch top-level repository settings (including `has_issues`) from GitHub REST API."""
    owner, repo_name = _parse_repo(repo)
    repo_url = f"https://api.github.com/repos/{owner}/{repo_name}"
    headers = _github_headers(token)
    http = session if session is not None else requests
    resp = http.get(repo_url, headers=headers, timeout=30)
    resp.raise_for_status()
    payload = resp.json()
    if not isinstance(payload, dict):
        raise ValueError("Unexpected response from GitHub repository endpoint.")
    return payload


def build_sync_recovery_steps(repo: str = DEFAULT_REPOSITORY) -> list[str]:
    """Return exact repository-admin recovery steps to activate `sync-main-ruleset`."""
    return [
        (
            f"Create or install a GitHub App on `{repo}` with Repository permission "
            "`Administration: Read and write`, then configure repository secrets "
            f"`{RULESET_SYNC_APP_ID_ENV}` and `{RULESET_SYNC_APP_PRIVATE_KEY_ENV}`."
        ),
        (
            "Trigger **Nightly Maintenance** (`.github/workflows/maintenance.yml`) via "
            "`workflow_dispatch` on `refs/heads/main` with `task=ruleset-sync` "
            "(or `apply_ruleset=true`) to execute `sync-main-ruleset`."
        ),
        (
            "Alternatively, import `.github/rulesets/main.json` manually in GitHub UI "
            "(**Settings > Rules > Rulesets > New ruleset > Import a ruleset**), set "
            "Enforcement Status to **Active**, and save."
        ),
        (
            f"Verify live enforcement with `gh api repos/{repo}/rulesets` and "
            "`uv run python scripts/validate_ruleset.py --live` (or `--preflight`). "
            "Do not close the drift triage issue until both pass; `audit-live-ruleset` "
            "reopens a closed drift triage issue if live enforcement is still failing."
        ),
    ]


def preflight_repository_settings(
    repo: str,
    token: str | None,
    *,
    session: Any | None = None,
) -> dict[str, Any]:
    """Inspect live ruleset enforcement and repository `has_issues` status with admin recovery steps."""
    has_issues: bool | None = None
    settings_error: str | None = None
    try:
        settings = fetch_repository_settings(repo, token, session=session)
        if "has_issues" in settings:
            has_issues = bool(settings["has_issues"])
    except (OSError, ValueError, requests.RequestException) as exc:
        settings_error = f"repository preflight ({repo}): failed to query GitHub repository settings ({exc})"

    live_errors = audit_live_rulesets(repo, token, session=session)
    live_ruleset_ok = len(live_errors) == 0
    return {
        "repo": repo,
        "has_issues": has_issues,
        "settings_error": settings_error,
        "live_ruleset_ok": live_ruleset_ok,
        "live_ruleset_errors": live_errors,
        "recovery_steps": [] if live_ruleset_ok else build_sync_recovery_steps(repo),
    }


def format_preflight_report(report: dict[str, Any]) -> str:
    """Format a repository-settings preflight report as readable markdown."""
    repo = str(report.get("repo", DEFAULT_REPOSITORY))
    live_ok = bool(report.get("live_ruleset_ok"))
    has_issues = report.get("has_issues")
    settings_error = report.get("settings_error")
    live_errors = report.get("live_ruleset_errors") or []
    recovery_steps = report.get("recovery_steps") or []

    if has_issues is True:
        issues_status = "enabled (`has_issues: true`)"
    elif has_issues is False:
        issues_status = (
            "disabled (`has_issues: false` — workflows will use `GITHUB_STEP_SUMMARY`, "
            "annotations, and retained triage artifacts)"
        )
    else:
        issues_status = f"unknown ({settings_error or 'not reported'})"

    ruleset_status = (
        "compliant (`Protect Main Branch` active on `refs/heads/main`)"
        if live_ok
        else "missing or drifted"
    )
    lines = [
        f"## Repository Governance Preflight (`{repo}`)",
        "",
        f"- **Live main ruleset status**: {ruleset_status}",
        f"- **GitHub Issues status**: {issues_status}",
    ]
    if live_errors:
        lines.extend(["", "### Live Ruleset Drift Details"])
        for err in live_errors:
            lines.append(f"- {err}")
    if recovery_steps:
        lines.extend(["", "### Admin Recovery Steps (`sync-main-ruleset`)"])
        for idx, step in enumerate(recovery_steps, start=1):
            lines.append(f"{idx}. {step}")
    return "\n".join(lines)


def _find_matching_branch_ruleset_id(
    base_url: str,
    headers: dict[str, str],
    target_name: str,
    *,
    http: Any,
) -> int | None:
    resp = http.get(
        base_url,
        headers=headers,
        params={"includes_parents": "false", "per_page": 100},
        timeout=30,
    )
    resp.raise_for_status()
    summaries = resp.json()
    if not isinstance(summaries, list):
        raise ValueError("Unexpected response from GitHub rulesets list endpoint.")

    for summary in summaries:
        if not isinstance(summary, dict):
            continue
        if summary.get("target") not in (None, "branch"):
            continue
        if summary.get("name") == target_name and isinstance(summary.get("id"), int):
            return summary["id"]
    return None


def apply_ruleset(
    repo: str,
    token: str | None = None,
    *,
    ruleset_path: Path = DEFAULT_RULESET_PATH,
    dry_run: bool = False,
    app_id: str | None = None,
    app_private_key: str | None = None,
    require_app_token: bool = False,
    session: Any | None = None,
) -> tuple[str, dict[str, Any] | None, list[str]]:
    """Validate and idempotently apply a branch ruleset via the GitHub REST API.

    Returns ``(action, payload, errors)`` where ``action`` describes the planned or
    completed operation (e.g. ``'created'``, ``'updated'``, ``'dry-run:create'``,
    ``'dry-run:update'``, ``'dry-run:plan'``, or ``'error'``).
    """
    payload, validation_errors = load_ruleset_file(ruleset_path)
    if validation_errors or payload is None:
        return "error", None, validation_errors

    target_name = payload.get("name")
    if not isinstance(target_name, str) or not target_name.strip():
        return (
            "error",
            None,
            [f"{ruleset_path}: ruleset payload must include a non-empty 'name'"],
        )

    try:
        owner, repo_name = _parse_repo(repo)
    except ValueError as exc:
        return "error", None, [f"apply ruleset ({repo}): {exc}"]

    base_url = f"https://api.github.com/repos/{owner}/{repo_name}/rulesets"
    http = session if session is not None else requests

    if dry_run:
        has_token = bool(token and token.strip())
        if not has_token and session is None:
            return "dry-run:plan", payload, []

        headers = _github_headers(token.strip() if has_token and token else None)
        try:
            existing_id = _find_matching_branch_ruleset_id(
                base_url, headers, target_name, http=http
            )
        except (OSError, ValueError, requests.RequestException) as exc:
            return (
                "error",
                payload,
                [
                    f"apply ruleset dry-run ({repo}): failed to inspect existing rulesets ({exc})"
                ],
            )
        if existing_id is not None:
            return f"dry-run:update:{existing_id}", payload, []
        return "dry-run:create", payload, []

    try:
        effective_token = resolve_apply_token(
            repo,
            token=token,
            app_id=app_id,
            app_private_key=app_private_key,
            require_app_token=require_app_token,
            session=session,
        )
    except (OSError, ValueError, RuntimeError, requests.RequestException) as exc:
        return "error", None, [f"apply ruleset ({repo}): {exc}"]

    headers = _github_headers(effective_token)
    try:
        existing_id = _find_matching_branch_ruleset_id(
            base_url, headers, target_name, http=http
        )
        if existing_id is not None:
            write_resp = http.put(
                f"{base_url}/{existing_id}",
                headers=headers,
                json=payload,
                timeout=30,
            )
            action = f"updated:{existing_id}"
        else:
            write_resp = http.post(
                base_url,
                headers=headers,
                json=payload,
                timeout=30,
            )
            action = "created"
        write_resp.raise_for_status()
    except (OSError, ValueError, requests.RequestException) as exc:
        return (
            "error",
            None,
            [f"apply ruleset ({repo}): GitHub Rulesets API write failed ({exc})"],
        )

    audit_errors = audit_live_rulesets(repo, effective_token, session=session)
    if audit_errors:
        return "error", payload, audit_errors
    return action, payload, []


def _git_output(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
    )


def check_branch_freshness(
    repo_dir: Path = REPO_ROOT,
    *,
    fetch: bool = False,
    event_name: str = "",
    github_ref: str = "",
    pr_head_sha: str = "",
    merge_group_base_sha: str = "",
) -> list[str]:
    """Verify evaluated pull-request, merge-group, or feature-branch commits contain their required base."""
    clean_ref = github_ref.strip()
    clean_event = event_name.strip()
    if clean_ref == MAIN_REF:
        return []

    if not clean_ref:
        sym_ref = _git_output(repo_dir, "symbolic-ref", "-q", "HEAD")
        if sym_ref.returncode == 0 and sym_ref.stdout.strip() == MAIN_REF:
            return []

    is_merge_group = clean_event == "merge_group" or clean_ref.startswith(
        "refs/heads/gh-readonly-queue/"
    )
    clean_mg_base = merge_group_base_sha.strip()
    if is_merge_group and clean_mg_base:
        verify_mg = _git_output(
            repo_dir, "rev-parse", "--verify", f"{clean_mg_base}^{{commit}}"
        )
        if verify_mg.returncode != 0:
            return [
                f"branch freshness: unable to resolve merge_group.base_sha commit {clean_mg_base!r}"
            ]
        base_ref = "merge_group.base_sha"
        base_sha = verify_mg.stdout.strip()
    else:
        if fetch:
            remote_check = _git_output(repo_dir, "remote", "get-url", "origin")
            if remote_check.returncode == 0:
                fetch_res = _git_output(
                    repo_dir,
                    "fetch",
                    "--no-tags",
                    "origin",
                    f"+{MAIN_REF}:{ORIGIN_MAIN_REF}",
                )
                if fetch_res.returncode != 0:
                    detail = (fetch_res.stderr or fetch_res.stdout).strip()
                    return [f"branch freshness: failed to fetch origin/main ({detail})"]

        base_ref = None
        for candidate_ref in (ORIGIN_MAIN_REF, MAIN_REF):
            verify_res = _git_output(
                repo_dir, "rev-parse", "--verify", f"{candidate_ref}^{{commit}}"
            )
            if verify_res.returncode == 0:
                base_ref = candidate_ref
                base_sha = verify_res.stdout.strip()
                break
        else:
            return [
                f"branch freshness: neither {ORIGIN_MAIN_REF!r} nor {MAIN_REF!r} exists in {repo_dir}"
            ]

    targets: list[tuple[str, str]] = [("HEAD", "HEAD")]
    clean_pr_head = pr_head_sha.strip()
    if clean_event == "pull_request" and clean_pr_head:
        targets.insert(0, ("pull_request.head.sha", clean_pr_head))

    errors: list[str] = []
    for label, commit_spec in targets:
        rev_res = _git_output(
            repo_dir, "rev-parse", "--verify", f"{commit_spec}^{{commit}}"
        )
        if rev_res.returncode != 0:
            errors.append(
                f"branch freshness: unable to resolve {label} commit {commit_spec!r}"
            )
            continue
        resolved_target = rev_res.stdout.strip()
        anc_res = _git_output(
            repo_dir, "merge-base", "--is-ancestor", base_sha, resolved_target
        )
        if anc_res.returncode != 0:
            errors.append(
                f"branch freshness: {label} ({resolved_target[:12]}) is behind {base_ref} "
                f"({base_sha[:12]}); update branch onto current main before merging"
            )
    return errors


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Audit Sortify main-branch ruleset invariants and origin/main branch freshness."
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="Validate tracked .github/rulesets/main.json schema and invariants (default when no mode flag is set).",
    )
    parser.add_argument(
        "--ruleset-file",
        type=Path,
        default=DEFAULT_RULESET_PATH,
        help="Path to canonical ruleset JSON file (default: .github/rulesets/main.json).",
    )
    parser.add_argument(
        "--live",
        action="store_true",
        help="Audit live GitHub repository ruleset enforcement via REST API.",
    )
    parser.add_argument(
        "--preflight",
        action="store_true",
        help="Report live ruleset status, repository has_issues status, and admin recovery steps for sync-main-ruleset.",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Validate and idempotently create or update the main branch ruleset via GitHub REST API, then verify with --live.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview the validated ruleset payload and planned API operation for --apply without mutating GitHub.",
    )
    parser.add_argument(
        "--require-app-token",
        action="store_true",
        help="Require RULESET_SYNC_APP_ID and RULESET_SYNC_APP_PRIVATE_KEY when running --apply.",
    )
    parser.add_argument(
        "--repo",
        default=os.environ.get("GITHUB_REPOSITORY", DEFAULT_REPOSITORY),
        help="GitHub repository in 'owner/repo' format for --live/--apply (default: $GITHUB_REPOSITORY or 'fderuiter/sortify').",
    )
    parser.add_argument(
        "--token",
        default=os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN"),
        help="GitHub API token for --live/--apply (default: $GITHUB_TOKEN or $GH_TOKEN).",
    )
    parser.add_argument(
        "--check-freshness",
        action="store_true",
        help="Verify the current branch / PR head commit contains origin/main as an ancestor.",
    )
    parser.add_argument(
        "--fetch",
        action="store_true",
        help="Fetch latest +refs/heads/main:refs/remotes/origin/main before --check-freshness when origin is configured.",
    )
    parser.add_argument(
        "--repo-dir",
        type=Path,
        default=REPO_ROOT,
        help="Git repository directory for --check-freshness (default: repository root).",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args.dry_run and not args.apply:
        print("ERROR: --dry-run requires --apply.", file=sys.stderr)
        return 1

    run_file_check = args.check or (
        not args.live
        and not args.check_freshness
        and not args.apply
        and not args.preflight
    )

    errors: list[str] = []
    apply_action: str | None = None
    apply_payload: dict[str, Any] | None = None
    preflight_report: dict[str, Any] | None = None

    if run_file_check:
        errors.extend(check_ruleset_file(args.ruleset_file))
    if args.apply:
        apply_action, apply_payload, apply_errors = apply_ruleset(
            args.repo,
            args.token,
            ruleset_path=args.ruleset_file,
            dry_run=args.dry_run,
            app_id=os.environ.get(RULESET_SYNC_APP_ID_ENV),
            app_private_key=os.environ.get(RULESET_SYNC_APP_PRIVATE_KEY_ENV),
            require_app_token=args.require_app_token,
        )
        errors.extend(apply_errors)
    if args.preflight:
        preflight_report = preflight_repository_settings(args.repo, args.token)
        print(format_preflight_report(preflight_report))
        if preflight_report.get("settings_error"):
            errors.append(str(preflight_report["settings_error"]))
        errors.extend(preflight_report.get("live_ruleset_errors") or [])
    elif args.live:
        errors.extend(audit_live_rulesets(args.repo, args.token))
    if args.check_freshness:
        errors.extend(
            check_branch_freshness(
                args.repo_dir,
                fetch=args.fetch,
                event_name=os.environ.get(
                    "EVENT_NAME", os.environ.get("GITHUB_EVENT_NAME", "")
                ),
                github_ref=os.environ.get(
                    "GITHUB_REF_FULL", os.environ.get("GITHUB_REF", "")
                ),
                pr_head_sha=os.environ.get("PR_HEAD_SHA", ""),
                merge_group_base_sha=os.environ.get("MERGE_GROUP_BASE_SHA", ""),
            )
        )

    if errors:
        for err in errors:
            print(f"ERROR: {err}", file=sys.stderr)
        return 1

    if args.apply and args.dry_run and apply_payload is not None:
        print(f"DRY-RUN ({apply_action}): validated ruleset payload for {args.repo}:")
        print(json.dumps(apply_payload, indent=2))

    modes: list[str] = []
    if run_file_check:
        modes.append("ruleset schema")
    if args.apply:
        if args.dry_run:
            modes.append(f"ruleset apply dry-run ({args.repo}, {apply_action})")
        else:
            modes.append(f"ruleset apply ({args.repo}, {apply_action}) and live audit")
    if args.preflight:
        modes.append(f"repository preflight ({args.repo})")
    elif args.live:
        modes.append(f"live rulesets ({args.repo})")
    if args.check_freshness:
        modes.append("origin/main branch freshness")
    print(f"OK: verified {', '.join(modes)}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
