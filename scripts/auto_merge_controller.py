"""Serialized Auto-Merge Controller for Sortify.

Evaluates eligible PRs sequentially, updates branches behind main, verifies Required CI,
and executes squash merges without resolving conflicts automatically.

Trust model: nothing the PR under evaluation can set is trusted on its own. Labels
and the ``automerge/classification`` status only pre-filter candidates; before merging,
the controller re-runs the risk classifier from its own (default-branch) checkout on
metadata fetched from the API, and it accepts ``Required CI`` only as a check run
created by GitHub Actions, never as a plain commit status. Run it as a module
(``python -m scripts.auto_merge_controller``) so the classifier import resolves.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from scripts.classify_pr import (
    ACTIONABLE_REVIEW_STATES,
    BOT_AUTHORS,
    MAINTAINER_PERMISSIONS,
    OWNER_LOGIN,
    PRMetadata,
    classify_pr,
    has_active_owner_approval,
    is_approved_automation_bot,
    resolve_dependency_update_type,
)

logger = logging.getLogger(__name__)

_GITHUB_API_ERRORS = (
    urllib.error.URLError,
    OSError,
    json.JSONDecodeError,
    ValueError,
    KeyError,
    TypeError,
    RuntimeError,
)

REQUIRED_CI_CHECK = "Required CI"
CI_WORKFLOW_FILE = "ci.yml"
DOCS_WORKFLOW_FILE = "docs.yml"
POST_MERGE_WORKFLOW_FILES = (CI_WORKFLOW_FILE, DOCS_WORKFLOW_FILE)
DOCS_EXACT_INPUT_FILES = frozenset(
    {
        ".github/workflows/docs.yml",
        "mkdocs.yml",
        "sandbox_cli.py",
        "network_rules.json",
        "pyproject.toml",
        "uv.lock",
    }
)
DOCS_INPUT_PREFIXES = ("docs/", "app/", "scripts/")
DEFAULT_BASE_BRANCH = "main"
BRANCH_UPDATE_POLL_ATTEMPTS = 6
BRANCH_UPDATE_POLL_INTERVAL_SECONDS = 2.0
GITHUB_ACTIONS_APP_SLUG = "github-actions"
DEPENDABOT_LOGIN = "dependabot[bot]"
AUTOMERGE_OPT_IN_LABEL = "automerge"
PENDING_CI_STATES = {None, "queued", "in_progress", "waiting", "pending", "requested"}


class AutoMergeAction(StrEnum):
    """Actions performed by the auto-merge queue processor."""

    MERGED = "MERGED"
    UPDATED = "UPDATED"
    NONE = "NONE"


@dataclass
class AutoMergeResult:
    """Result object returned by process_auto_merge_queue."""

    action: AutoMergeAction
    pr_id: int | None = None


class GitHubClient:
    """Client for GitHub REST API calls with error handling."""

    USER_AGENT = "sortify-auto-merge-controller"

    def __init__(self, token: str, owner: str, repo: str):
        self.token = token
        self.base_url = f"https://api.github.com/repos/{owner}/{repo}"
        self.headers = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github.v3+json",
            "User-Agent": self.USER_AGENT,
        }

    def _build_url(self, endpoint: str, params: dict[str, Any] | None = None) -> str:
        url = f"{self.base_url}/{endpoint.lstrip('/')}"
        if params:
            query = urllib.parse.urlencode(params)
            if query:
                url = f"{url}?{query}"
        return url

    def _request_raw(
        self,
        method: str,
        endpoint: str,
        *,
        params: dict[str, Any] | None = None,
        json_data: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> bytes:
        url = self._build_url(endpoint, params=params)
        req_headers = {
            "User-Agent": self.USER_AGENT,
            **self.headers,
            **(headers or {}),
        }
        body: bytes | None = None
        if json_data is not None:
            body = json.dumps(json_data).encode("utf-8")
            req_headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=body, headers=req_headers, method=method)
        with urllib.request.urlopen(req, timeout=30) as resp:
            return resp.read()

    def _get(self, endpoint: str, params: dict[str, Any] | None = None) -> Any:
        raw = self._request_raw("GET", endpoint, params=params)
        if not raw or not raw.strip():
            return {}
        return json.loads(raw.decode("utf-8"))

    def _post(self, endpoint: str, json_data: dict[str, Any]) -> Any:
        raw = self._request_raw("POST", endpoint, json_data=json_data)
        if not raw or not raw.strip():
            return {}
        return json.loads(raw.decode("utf-8"))

    def _put(self, endpoint: str, json_data: dict[str, Any]) -> Any:
        raw = self._request_raw("PUT", endpoint, json_data=json_data)
        if not raw or not raw.strip():
            return {}
        return json.loads(raw.decode("utf-8"))

    def _delete(self, endpoint: str) -> None:
        try:
            self._request_raw("DELETE", endpoint)
        except urllib.error.HTTPError as e:
            if e.code == 404:
                e.close()
                return
            raise

    def get_file_content(self, path: str, ref: str) -> str | None:
        """Fetch raw UTF-8 text content of a repository file at a specific git ref."""
        try:
            raw = self._request_raw(
                "GET",
                f"contents/{path.lstrip('/')}",
                params={"ref": ref},
                headers={"Accept": "application/vnd.github.raw+json"},
            )
        except urllib.error.HTTPError as e:
            if e.code == 404:
                e.close()
                return None
            raise
        return raw.decode("utf-8")

    def get_merge_base_sha(self, base_ref: str, head_ref: str) -> str | None:
        """Resolve merge_base_commit.sha between base_ref and head_ref via the GitHub Compare API."""
        if not base_ref.strip() or not head_ref.strip():
            return None
        encoded_base = urllib.parse.quote(base_ref.strip(), safe="")
        encoded_head = urllib.parse.quote(head_ref.strip(), safe="")
        try:
            data = self._get(f"compare/{encoded_base}...{encoded_head}")
        except urllib.error.HTTPError as e:
            if e.code in (404, 422):
                e.close()
                return None
            raise
        if isinstance(data, dict):
            merge_base = data.get("merge_base_commit")
            if isinstance(merge_base, dict):
                sha = merge_base.get("sha")
                if isinstance(sha, str) and sha.strip():
                    return sha.strip()
        return None

    def list_open_pull_requests(self) -> list[dict[str, Any]]:
        """Fetch list of open pull requests."""
        return self._get_paginated("pulls", params={"state": "open"})

    def get_pull_request(self, pr_number: int) -> dict[str, Any]:
        """Get detailed information for a specific pull request."""
        return self._get(f"pulls/{pr_number}")

    def update_branch(self, pr_number: int, expected_head_sha: str) -> bool:
        """Update PR branch with latest main via GitHub update-branch API.

        Returns True if successful, False if merge conflict occurs.
        """
        try:
            self._put(
                f"pulls/{pr_number}/update-branch",
                {"expected_head_sha": expected_head_sha},
            )
            return True
        except urllib.error.HTTPError as e:
            if e.code == 422:
                e.close()
                logger.warning(
                    f"Merge conflict detected when updating PR #{pr_number}: {e}"
                )
                return False
            raise

    def _get_paginated(
        self, endpoint: str, params: dict[str, Any] | None = None
    ) -> list[Any]:
        items: list[Any] = []
        page = 1
        while True:
            batch = self._get(
                endpoint, params={**(params or {}), "per_page": 100, "page": page}
            )
            items.extend(batch)
            if len(batch) < 100:
                return items
            page += 1

    def list_pull_request_files(self, pr_number: int) -> list[dict[str, Any]]:
        """List the files changed by a pull request."""
        return self._get_paginated(f"pulls/{pr_number}/files")

    def list_pull_request_commits(self, pr_number: int) -> list[dict[str, Any]]:
        """List the commits of a pull request."""
        return self._get_paginated(f"pulls/{pr_number}/commits")

    def list_pull_request_reviews(self, pr_number: int) -> list[dict[str, Any]]:
        """List reviews submitted on a pull request."""
        return self._get_paginated(f"pulls/{pr_number}/reviews")

    def get_required_ci_conclusion(self, sha: str) -> str | None:
        """Return the conclusion of the latest GitHub Actions ``Required CI`` check run.

        Commit statuses and check runs from other apps are ignored, because anything
        holding a ``statuses: write`` token (including a workflow added by the PR
        itself) can post a status with that name.
        """
        data = self._get(
            f"commits/{sha}/check-runs",
            params={"check_name": REQUIRED_CI_CHECK, "per_page": 100},
        )
        runs = [
            run
            for run in data.get("check_runs", [])
            if run.get("name") == REQUIRED_CI_CHECK
            and (run.get("app") or {}).get("slug") == GITHUB_ACTIONS_APP_SLUG
        ]
        if not runs:
            return None
        latest = max(runs, key=lambda run: run.get("id", 0))
        return latest.get("conclusion") or latest.get("status")

    def list_issue_events(self, pr_number: int) -> list[dict[str, Any]]:
        """List the issue events (labelled, unlabelled, ...) of a PR."""
        return self._get_paginated(f"issues/{pr_number}/events")

    def get_collaborator_permission(self, login: str) -> str:
        """Return a user's permission on the repository, or "none"."""
        data = self._get(f"collaborators/{login}/permission")
        return str(data.get("permission") or "none")

    def get_commit_verification(self, sha: str) -> dict[str, Any]:
        """Fetch signature verification metadata for a given commit SHA."""
        data = self._get(f"commits/{sha}")
        if isinstance(data, dict):
            commit_obj = data.get("commit", {})
            if isinstance(commit_obj, dict):
                verification = commit_obj.get("verification", {})
                if isinstance(verification, dict):
                    return verification
        return {}

    def merge_pull_request(
        self, pr_number: int, head_sha: str, commit_title: str, commit_message: str
    ) -> bool:
        """Execute squash merge for a PR."""
        try:
            self._put(
                f"pulls/{pr_number}/merge",
                {
                    "sha": head_sha,
                    "merge_method": "squash",
                    "commit_title": commit_title,
                    "commit_message": commit_message,
                },
            )
            return True
        except urllib.error.HTTPError as e:
            e.close()
            logger.error(f"Failed to merge PR #{pr_number}: {e}")
            return False

    def add_labels(self, pr_number: int, labels: list[str]) -> None:
        """Add labels to a PR."""
        self._post(f"issues/{pr_number}/labels", {"labels": labels})

    def remove_label(self, pr_number: int, label: str) -> None:
        """Remove a label from a PR if present."""
        encoded = urllib.parse.quote(label, safe="")
        try:
            self._delete(f"issues/{pr_number}/labels/{encoded}")
        except (urllib.error.URLError, TimeoutError) as exc:
            if isinstance(exc, urllib.error.HTTPError):
                exc.close()
            logger.warning(
                f"Failed to remove label '{label}' from PR #{pr_number}: {exc}"
            )

    def dispatch_workflow(
        self,
        workflow_id: str,
        ref: str,
        inputs: dict[str, Any] | None = None,
    ) -> None:
        """Trigger a workflow_dispatch event for a workflow on the given branch ref."""
        payload: dict[str, Any] = {"ref": ref}
        if inputs:
            payload["inputs"] = inputs
        self._post(f"actions/workflows/{workflow_id}/dispatches", payload)


def is_pr_eligible_for_automerge(pr: dict[str, Any]) -> bool:
    """Check if PR has unreviewed automerge eligibility labels."""
    labels = [lbl["name"] for lbl in pr.get("labels", [])]
    if (
        "disable-automerge" in labels
        or "automerge:blocked" in labels
        or "automerge:conflict" in labels
    ):
        return False
    return "automerge:eligible" in labels


def is_pr_owner_approved_candidate(client: GitHubClient, pr: dict[str, Any]) -> bool:
    """Check if an open PR is an owner-approved candidate for the serialized queue."""
    labels = [lbl["name"] for lbl in pr.get("labels", [])]
    if "disable-automerge" in labels or "automerge:conflict" in labels:
        return False
    is_approved_label = (
        "automerge:approved" in labels and "automerge:blocked" not in labels
    )
    if not is_approved_label and AUTOMERGE_OPT_IN_LABEL not in labels:
        return False

    pr_number = pr.get("number")
    if not isinstance(pr_number, int):
        return False

    try:
        reviews = client.list_pull_request_reviews(pr_number)
    except (
        urllib.error.URLError,
        TimeoutError,
        OSError,
        RuntimeError,
        ValueError,
        KeyError,
        TypeError,
    ) as exc:
        if isinstance(exc, urllib.error.HTTPError):
            exc.close()
        logger.warning(
            f"Could not fetch reviews while pre-filtering PR #{pr_number}: {exc}"
        )
        return False

    indexed_owner_reviews: list[tuple[int, dict[str, Any]]] = []
    for idx, review in enumerate(reviews):
        if not isinstance(review, dict):
            continue
        user = review.get("user")
        if not isinstance(user, dict):
            continue
        login = str(user.get("login") or "").strip()
        if login.lower() != OWNER_LOGIN.lower():
            continue
        if user.get("type") == "Bot" or is_approved_automation_bot(login):
            continue
        state = str(review.get("state") or "").strip().upper()
        if state in ACTIONABLE_REVIEW_STATES:
            indexed_owner_reviews.append((idx, review))

    if not indexed_owner_reviews:
        return False
    if all(
        isinstance(r.get("submitted_at"), str) and r["submitted_at"].strip()
        for _, r in indexed_owner_reviews
    ):
        indexed_owner_reviews.sort(
            key=lambda item: (
                str(item[1]["submitted_at"]).strip(),
                int(item[1]["id"]) if isinstance(item[1].get("id"), int) else 0,
                item[0],
            )
        )
    elif all(isinstance(r.get("id"), int) for _, r in indexed_owner_reviews):
        indexed_owner_reviews.sort(key=lambda item: (int(item[1]["id"]), item[0]))

    latest = indexed_owner_reviews[-1][1]
    if str(latest.get("state") or "").strip().upper() != "APPROVED":
        return False
    approved_sha = str(latest.get("commit_id") or "").strip()
    if not approved_sha:
        return False

    pr_head_sha = str((pr.get("head") or {}).get("sha") or "").strip()
    base_ref = (
        str((pr.get("base") or {}).get("ref") or DEFAULT_BASE_BRANCH).strip()
        or DEFAULT_BASE_BRANCH
    )
    if not pr_head_sha:
        return has_active_owner_approval(
            reviews,
            approved_sha,
            base_ref=base_ref,
            commits=(),
            owner_login=OWNER_LOGIN,
        )
    if has_active_owner_approval(
        reviews,
        pr_head_sha,
        base_ref=base_ref,
        commits=(),
        owner_login=OWNER_LOGIN,
    ):
        return True
    if not has_active_owner_approval(
        reviews,
        approved_sha,
        base_ref=base_ref,
        commits=(),
        owner_login=OWNER_LOGIN,
    ):
        return False

    try:
        commits = client.list_pull_request_commits(pr_number)
    except (
        urllib.error.URLError,
        TimeoutError,
        OSError,
        RuntimeError,
        ValueError,
        KeyError,
        TypeError,
    ) as exc:
        if isinstance(exc, urllib.error.HTTPError):
            exc.close()
        logger.warning(
            f"Could not fetch commits while pre-filtering PR #{pr_number}: {exc}"
        )
        return False

    return has_active_owner_approval(
        reviews,
        pr_head_sha,
        base_ref=base_ref,
        commits=commits,
        owner_login=OWNER_LOGIN,
    )


def automerge_label_applied_by_maintainer(client: GitHubClient, pr_number: int) -> bool:
    """Whether the latest ``automerge`` label on a PR was added by a maintainer.

    The PR's author, or a bot with label rights, can add the label too, so the
    opt-in only counts when a person with write access or above applied it
    (ADR 0009). Any API failure counts as untrusted.
    """
    try:
        events = client.list_issue_events(pr_number)
        labelled = [
            e
            for e in events
            if e.get("event") == "labeled"
            and (e.get("label") or {}).get("name") == AUTOMERGE_OPT_IN_LABEL
        ]
        if not labelled:
            return False
        actor = labelled[-1].get("actor") or {}
        login = str(actor.get("login") or "")
        if not login or actor.get("type") == "Bot" or is_approved_automation_bot(login):
            return False
        return client.get_collaborator_permission(login) in MAINTAINER_PERMISSIONS
    except _GITHUB_API_ERRORS as exc:
        logger.warning(
            f"Could not verify who labelled PR #{pr_number} '{AUTOMERGE_OPT_IN_LABEL}': {exc}"
        )
        return False


def build_pr_metadata(client: GitHubClient, full_pr: dict[str, Any]) -> PRMetadata:
    """Collect classifier input for a PR from the GitHub API rather than from labels."""
    pr_number = full_pr["number"]
    files = client.list_pull_request_files(pr_number)
    commits = client.list_pull_request_commits(pr_number)
    unverified = [
        c["sha"]
        for c in commits
        if not ((c.get("commit") or {}).get("verification") or {}).get("verified")
    ]
    commit_messages = [
        msg
        for c in commits
        if len(c.get("parents") or []) <= 1
        and isinstance((msg := (c.get("commit") or {}).get("message")), str)
        and msg.strip()
    ]
    all_commits_verified = bool(commits) and not unverified
    raw_body = full_pr.get("body")
    pr_body = raw_body if isinstance(raw_body, str) else ""
    labels = [lbl["name"] for lbl in full_pr.get("labels", [])]
    title = full_pr.get("title", "")
    user_obj = full_pr.get("user") or {}
    author = str(user_obj.get("login") or "")
    author_type = str(user_obj.get("type") or "")
    author_is_bot = bool(author_type == "Bot" or is_approved_automation_bot(author))
    is_fork = not is_base_repo_branch(full_pr)
    author_permission = "none"
    if author and not author_is_bot and not is_fork:
        try:
            author_permission = client.get_collaborator_permission(author)
        except _GITHUB_API_ERRORS as exc:
            logger.warning(
                f"Could not verify collaborator permission for PR #{pr_number} author '{author}': {exc}"
            )
            author_permission = "none"

    is_dependabot = author == DEPENDABOT_LOGIN
    is_security_patch = (
        ("security" in labels and "dependencies" in labels)
        or full_pr.get("head", {}).get("ref", "").startswith("security/")
    ) and (author in BOT_AUTHORS or author.endswith("[bot]"))
    changed_files = [f["filename"] for f in files]
    base_sha = str((full_pr.get("base") or {}).get("sha") or "").strip()
    head_sha = str((full_pr.get("head") or {}).get("sha") or "").strip()
    base_uv_lock: str | None = None
    head_uv_lock: str | None = None
    manifest_diffs_evaluated = False

    if (
        (is_dependabot or is_security_patch)
        and base_sha
        and head_sha
        and "uv.lock" in changed_files
    ):
        manifest_diffs_evaluated = True
        try:
            raw_merge_base = client.get_merge_base_sha(base_sha, head_sha)
            merge_base_sha = (
                raw_merge_base.strip()
                if isinstance(raw_merge_base, str) and raw_merge_base.strip()
                else None
            )
            if merge_base_sha is not None:
                raw_base_uv = client.get_file_content("uv.lock", merge_base_sha)
                raw_head_uv = client.get_file_content("uv.lock", head_sha)
                base_uv_lock = raw_base_uv if isinstance(raw_base_uv, str) else None
                head_uv_lock = raw_head_uv if isinstance(raw_head_uv, str) else None
            else:
                logger.warning(
                    f"Could not resolve merge-base SHA for PR #{pr_number} ({base_sha[:8]}...{head_sha[:8]})."
                )
        except _GITHUB_API_ERRORS as exc:
            logger.warning(
                f"Could not fetch manifest contents for PR #{pr_number}: {exc}"
            )
            base_uv_lock = None
            head_uv_lock = None

    dependency_update_type = resolve_dependency_update_type(
        title=title,
        changed_files=changed_files,
        is_dependabot=is_dependabot,
        is_security_patch=is_security_patch,
        all_commits_verified=all_commits_verified,
        commit_messages=commit_messages,
        pr_body=pr_body,
        base_uv_lock=base_uv_lock,
        head_uv_lock=head_uv_lock,
        manifest_diffs_evaluated=manifest_diffs_evaluated,
        fallback_update_type=None,
    )

    if AUTOMERGE_OPT_IN_LABEL in labels and not automerge_label_applied_by_maintainer(
        client, pr_number
    ):
        labels = [name for name in labels if name != AUTOMERGE_OPT_IN_LABEL]

    owner_approved = False
    if AUTOMERGE_OPT_IN_LABEL in labels and head_sha:
        base_ref = (
            str((full_pr.get("base") or {}).get("ref") or DEFAULT_BASE_BRANCH).strip()
            or DEFAULT_BASE_BRANCH
        )
        try:
            reviews = client.list_pull_request_reviews(pr_number)
            owner_approved = has_active_owner_approval(
                reviews,
                head_sha,
                base_ref=base_ref,
                commits=commits,
                owner_login=OWNER_LOGIN,
            )
        except (
            urllib.error.URLError,
            TimeoutError,
            OSError,
            RuntimeError,
            ValueError,
            KeyError,
            TypeError,
        ) as exc:
            if isinstance(exc, urllib.error.HTTPError):
                exc.close()
            logger.warning(
                f"Could not verify owner review approval for PR #{pr_number}: {exc}"
            )
            owner_approved = False

    return PRMetadata(
        pr_number=pr_number,
        title=title,
        author=author,
        is_draft=bool(full_pr.get("draft")),
        labels=labels,
        changed_files=changed_files,
        additions=sum(f.get("additions", 0) for f in files),
        deletions=sum(f.get("deletions", 0) for f in files),
        is_dependabot=is_dependabot,
        is_security_patch=is_security_patch,
        dependency_update_type=dependency_update_type,
        all_commits_verified=all_commits_verified,
        unverified_commit_shas=unverified,
        commit_messages=commit_messages,
        pr_body=pr_body,
        base_uv_lock=base_uv_lock,
        head_uv_lock=head_uv_lock,
        manifest_diffs_evaluated=manifest_diffs_evaluated,
        author_permission=author_permission,
        author_is_bot=author_is_bot,
        is_fork=is_fork,
        owner_approved=owner_approved,
    )


def is_docs_input_path(path: str) -> bool:
    """Return True when a repository-relative path affects the MkDocs Pages build."""
    normalized = path.replace("\\", "/")
    while normalized.startswith("./"):
        normalized = normalized[2:]
    if normalized in DOCS_EXACT_INPUT_FILES:
        return True
    if normalized.startswith(DOCS_INPUT_PREFIXES):
        return True
    return "/" not in normalized and normalized.lower().endswith(".md")


def has_docs_input_changes(changed_files: Iterable[str]) -> bool:
    """Return True when any changed file in a PR affects documentation inputs."""
    return any(is_docs_input_path(path) for path in changed_files)


def is_base_repo_branch(full_pr: dict[str, Any]) -> bool:
    """Return True only when the PR head branch belongs to the base repository."""
    head = full_pr.get("head")
    base = full_pr.get("base")
    if not isinstance(head, dict) or not isinstance(base, dict):
        return False
    head_ref = head.get("ref")
    if not isinstance(head_ref, str) or not head_ref.strip():
        return False
    head_repo = head.get("repo")
    base_repo = base.get("repo")
    if not isinstance(head_repo, dict) or not isinstance(base_repo, dict):
        return False
    head_full_name = head_repo.get("full_name")
    base_full_name = base_repo.get("full_name")
    if (
        not isinstance(head_full_name, str)
        or not isinstance(base_full_name, str)
        or not head_full_name.strip()
        or not base_full_name.strip()
    ):
        return False
    if head_full_name.lower() != base_full_name.lower():
        return False
    head_id = head_repo.get("id")
    base_id = base_repo.get("id")
    if head_id is not None and base_id is not None and head_id != base_id:
        return False
    return True


def wait_for_updated_head_sha(
    client: GitHubClient,
    pr_number: int,
    previous_head_sha: str,
    *,
    max_attempts: int = BRANCH_UPDATE_POLL_ATTEMPTS,
    poll_interval_seconds: float = BRANCH_UPDATE_POLL_INTERVAL_SECONDS,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> str | None:
    """Poll pull request metadata briefly until head SHA advances past previous_head_sha."""
    for attempt in range(max_attempts):
        if attempt > 0:
            sleep_fn(poll_interval_seconds)
        try:
            refreshed_pr = client.get_pull_request(pr_number)
        except (urllib.error.URLError, TimeoutError) as exc:
            if isinstance(exc, urllib.error.HTTPError):
                exc.close()
            logger.warning(
                f"Transient error polling PR #{pr_number} after branch update: {exc}"
            )
            continue
        refreshed_sha = str((refreshed_pr.get("head") or {}).get("sha") or "").strip()
        if refreshed_sha and refreshed_sha != previous_head_sha:
            return refreshed_sha
    return None


def process_auto_merge_queue(
    client: GitHubClient,
    *,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> AutoMergeResult:
    """Process open PRs and attempt to auto-merge or update the first eligible PR.

    Returns an AutoMergeResult object indicating the action taken and PR ID.
    """
    prs = client.list_open_pull_requests()
    eligible_candidates = [
        pr
        for pr in prs
        if not pr.get("draft")
        and (
            is_pr_eligible_for_automerge(pr)
            or is_pr_owner_approved_candidate(client, pr)
        )
    ]

    if not eligible_candidates:
        logger.info("No eligible auto-merge PR candidates found.")
        return AutoMergeResult(action=AutoMergeAction.NONE, pr_id=None)

    # Sort candidates by PR number (FIFO)
    eligible_candidates.sort(key=lambda x: x["number"])

    for pr in eligible_candidates:
        pr_number = pr["number"]
        full_pr = client.get_pull_request(pr_number)

        if full_pr.get("draft") or full_pr.get("state") != "open":
            continue

        head_sha = full_pr["head"]["sha"]
        mergeable_state = full_pr.get("mergeable_state")
        current_label_names = {
            lbl["name"]
            for lbl in full_pr.get("labels", [])
            if isinstance(lbl, dict) and "name" in lbl
        }

        logger.info(
            f"Evaluating candidate PR #{pr_number} (head: {head_sha[:8]}, mergeable_state: {mergeable_state})"
        )

        # Handle merge conflicts
        if full_pr.get("mergeable") is False or mergeable_state == "dirty":
            logger.warning(
                f"PR #{pr_number} has merge conflicts. Applying 'automerge:conflict'."
            )
            client.remove_label(pr_number, "automerge:eligible")
            if "automerge:approved" in current_label_names:
                client.remove_label(pr_number, "automerge:approved")
            client.add_labels(pr_number, ["automerge:conflict", "automerge:blocked"])
            continue

        # Verify commit signature on head SHA
        verification = client.get_commit_verification(head_sha)
        if not verification.get("verified", False):
            reason = verification.get("reason", "unverified")
            logger.warning(
                f"Head commit {head_sha[:8]} signature verification failed ({reason}) for PR #{pr_number}. Blocking auto-merge."
            )
            client.remove_label(pr_number, "automerge:eligible")
            if "automerge:approved" in current_label_names:
                client.remove_label(pr_number, "automerge:approved")
            client.add_labels(pr_number, ["automerge:blocked", "risk:high"])
            continue

        # Labels and the classification status can be set by the PR's own
        # workflows, so recompute eligibility from trusted code before acting.
        pr_metadata = build_pr_metadata(client, full_pr)
        classification = classify_pr(pr_metadata)
        if not classification.queue_eligible:
            logger.warning(
                f"PR #{pr_number} is queued/labelled eligible but trusted re-classification "
                f"blocks it: {'; '.join(classification.blocking_reasons)}"
            )
            if "automerge:eligible" in current_label_names or not (
                current_label_names & {"automerge:approved", "automerge:blocked"}
            ):
                client.remove_label(pr_number, "automerge:eligible")
            if "automerge:approved" in current_label_names:
                client.remove_label(pr_number, "automerge:approved")
            blocked_labels = list(classification.labels_to_add)
            if "automerge:blocked" not in blocked_labels:
                blocked_labels.append("automerge:blocked")
            client.add_labels(pr_number, blocked_labels)
            continue

        if not classification.eligible:
            if "automerge:blocked" in current_label_names:
                client.remove_label(pr_number, "automerge:blocked")
            if "automerge:eligible" in current_label_names:
                client.remove_label(pr_number, "automerge:eligible")
            missing_approved_labels = [
                lbl
                for lbl in classification.labels_to_add
                if lbl not in current_label_names
            ]
            if missing_approved_labels:
                client.add_labels(pr_number, missing_approved_labels)

        if full_pr.get("mergeable") is None or mergeable_state == "unknown":
            logger.info(
                f"PR #{pr_number} mergeability is still being computed ({mergeable_state}); halting queue."
            )
            return AutoMergeResult(action=AutoMergeAction.NONE, pr_id=None)

        # Check if branch is behind main
        if mergeable_state == "behind":
            if not is_base_repo_branch(full_pr):
                logger.info(
                    f"Skipping branch update for PR #{pr_number}: head branch does not belong to the base repository."
                )
                continue
            head_ref = str(full_pr["head"]["ref"]).strip()
            logger.info(f"PR #{pr_number} is behind main. Requesting branch update...")
            success = client.update_branch(pr_number, head_sha)
            if not success:
                logger.warning(
                    f"Branch update failed for PR #{pr_number} due to conflict."
                )
                if (
                    "automerge:eligible" in current_label_names
                    or classification.eligible
                ):
                    client.remove_label(pr_number, "automerge:eligible")
                if (
                    "automerge:approved" in current_label_names
                    or not classification.eligible
                ):
                    client.remove_label(pr_number, "automerge:approved")
                client.add_labels(
                    pr_number, ["automerge:conflict", "automerge:blocked"]
                )
                continue
            updated_sha = wait_for_updated_head_sha(
                client, pr_number, head_sha, sleep_fn=sleep_fn
            )
            if updated_sha:
                logger.info(
                    f"Branch updated for PR #{pr_number} ({head_sha[:8]} -> {updated_sha[:8]}). "
                    f"Dispatching '{CI_WORKFLOW_FILE}' on '{head_ref}'..."
                )
                client.dispatch_workflow(CI_WORKFLOW_FILE, head_ref)
            else:
                logger.warning(
                    f"Branch update requested for PR #{pr_number}, but head SHA did not advance from {head_sha[:8]} within poll window; skipping CI dispatch."
                )
            return AutoMergeResult(action=AutoMergeAction.UPDATED, pr_id=pr_number)

        # Verify Required CI on head SHA (GitHub Actions check run only)
        required_ci = client.get_required_ci_conclusion(head_sha)
        if required_ci in PENDING_CI_STATES:
            logger.info(
                f"PR #{pr_number} Required CI is still active/pending on head SHA ({required_ci}); waiting for head PR before updating later branches."
            )
            return AutoMergeResult(action=AutoMergeAction.NONE, pr_id=None)
        if required_ci != "success":
            logger.info(
                f"PR #{pr_number} Required CI did not succeed on head SHA ({required_ci}); advancing to next candidate."
            )
            continue

        # Execute Squash Merge
        commit_title = f"{full_pr['title']} (#{pr_number})"
        if classification.eligible:
            commit_message = (
                f"Auto-merged low-risk PR #{pr_number}\n\n"
                f"Author: {full_pr['user']['login']}"
            )
        else:
            commit_message = (
                f"Auto-merged owner-approved PR #{pr_number}\n\n"
                f"Author: {full_pr['user']['login']}\n"
                f"Approved-by: {OWNER_LOGIN}"
            )

        merged = client.merge_pull_request(
            pr_number, head_sha, commit_title, commit_message
        )
        if merged:
            logger.info(f"Successfully auto-merged PR #{pr_number}!")
            base_ref = (
                str(
                    (full_pr.get("base") or {}).get("ref") or DEFAULT_BASE_BRANCH
                ).strip()
                or DEFAULT_BASE_BRANCH
            )
            post_merge_workflows: tuple[str, ...] = (
                POST_MERGE_WORKFLOW_FILES
                if has_docs_input_changes(pr_metadata.changed_files)
                else (CI_WORKFLOW_FILE,)
            )
            if DOCS_WORKFLOW_FILE not in post_merge_workflows:
                logger.info(
                    f"Skipping '{DOCS_WORKFLOW_FILE}' dispatch on '{base_ref}' after merging PR #{pr_number}: no documentation inputs changed."
                )
            for workflow_file in post_merge_workflows:
                try:
                    client.dispatch_workflow(workflow_file, base_ref)
                    logger.info(
                        f"Dispatched '{workflow_file}' on '{base_ref}' after merging PR #{pr_number}."
                    )
                except _GITHUB_API_ERRORS as exc:
                    logger.warning(
                        f"Merged PR #{pr_number}, but failed to dispatch '{workflow_file}' on '{base_ref}': {exc}"
                    )
            return AutoMergeResult(action=AutoMergeAction.MERGED, pr_id=pr_number)
        else:
            logger.error(f"Failed to execute squash merge for PR #{pr_number}.")

    return AutoMergeResult(action=AutoMergeAction.NONE, pr_id=None)


def check_eligible_pull_requests(client: GitHubClient) -> bool:
    """Return True if any open non-draft PR is eligible for the auto-merge queue."""
    prs = client.list_open_pull_requests()
    unreviewed_eligible = 0
    owner_approved_eligible = 0
    for pr in prs:
        if pr.get("draft"):
            continue
        if is_pr_eligible_for_automerge(pr):
            unreviewed_eligible += 1
        elif is_pr_owner_approved_candidate(client, pr):
            owner_approved_eligible += 1
    logger.info(
        "Found %d unreviewed eligible and %d owner-approved open pull request(s).",
        unreviewed_eligible,
        owner_approved_eligible,
    )
    return (unreviewed_eligible + owner_approved_eligible) > 0


def parse_args(args: list[str] | None = None) -> argparse.Namespace:
    """Parse command line arguments for the auto-merge controller."""
    parser = argparse.ArgumentParser(
        description="Serialized Auto-Merge Controller for Sortify."
    )
    parser.add_argument(
        "--repo",
        default=os.environ.get("GITHUB_REPOSITORY", "fderuiter/sortify"),
        help="GitHub repository in 'owner/repo' format (default: $GITHUB_REPOSITORY or 'fderuiter/sortify')",
    )
    parser.add_argument(
        "--token",
        default=os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN"),
        help="GitHub API token (default: $GITHUB_TOKEN or $GH_TOKEN)",
    )
    parser.add_argument(
        "--check-only",
        action="store_true",
        help="Only check whether any open pull request is eligible for auto-merge without modifying PRs.",
    )
    return parser.parse_args(args)


def main(args: list[str] | None = None) -> None:
    """CLI entry point for auto-merge controller."""
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s"
    )

    if args is None:
        args = []
    parsed_args = parse_args(args)
    token = parsed_args.token
    repo_full = parsed_args.repo

    if not token:
        logger.error("GITHUB_TOKEN or GH_TOKEN is required.")
        sys.exit(1)

    parts = repo_full.split("/")
    if len(parts) != 2:
        logger.error(f"Invalid GITHUB_REPOSITORY format: {repo_full}")
        sys.exit(1)

    owner, repo = parts[0], parts[1]
    client = GitHubClient(token, owner, repo)

    if parsed_args.check_only:
        has_eligible = check_eligible_pull_requests(client)
        output_value = "true" if has_eligible else "false"
        github_output = os.environ.get("GITHUB_OUTPUT")
        if github_output:
            with open(github_output, "a", encoding="utf-8") as fh:
                fh.write(f"has_eligible={output_value}\n")
        print(f"has_eligible={output_value}")
        return

    result = process_auto_merge_queue(client)
    if result.action == AutoMergeAction.MERGED:
        print(f"Auto-merged PR #{result.pr_id}")
    elif result.action == AutoMergeAction.UPDATED:
        print(f"Updated branch for PR #{result.pr_id}")
    else:
        print("No PR was auto-merged in this cycle.")


if __name__ == "__main__":
    main(sys.argv[1:])
