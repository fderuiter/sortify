# Sortify Auto-Merge Policy and Architecture

## Overview

Sortify uses a safe, risk-aware auto-merge system designed to reduce routine PR coordination and branch-conflict churn on `main` without compromising security or code quality.

Because `fderuiter/sortify` is owned by a personal GitHub account (where native GitHub Merge Queue is unavailable), the system uses a **serialized auto-merge controller** backed by GitHub Actions `concurrency`, mandatory `main` branch freshness re-validation, and durable required status gates.

---

## 1. Risk Classification & Eligibility

Every Pull Request undergoes automated risk classification via `.github/workflows/pr-classify.yml` and `scripts/classify_pr.py`.

### A. Automatically Eligible by Default
- **Maintainer documentation-only changes** (`docs/**`, `README.md`) opened from an in-repository branch by a non-bot human collaborator with `write`, `maintain`, or `admin` repository access within low-risk size limits ($\le 10$ changed files and $\le 500$ changed lines) that do not touch sensitive/security files. Documentation changes from bots, external forks, non-collaborators, or oversized diffs require a human maintainer-applied `automerge` label (failing closed if collaborator permission lookup fails).
- **Dependabot minor or patch updates** (single-package PRs and grouped `python-minor-patch` or `python-zero-major-patch` updates from `.github/dependabot.yml`) to `pyproject.toml`/`uv.lock` after full CI verification, when verified merge-base `uv.lock` diffs and/or signed Dependabot commit/PR metadata confirm every package bump is a non-`0.x` minor or patch update (including `0.x` patch updates). Major bumps, `0.x` minor bumps, and updates with missing version metadata fail closed to human review. Only PRs authored by `dependabot[bot]` qualify; a `dependencies` label alone does not. GitHub Actions bumps touch `.github/**` and always need a human merge.

### B. Explicit Opt-In (`automerge` label) vs Classifier Approval (`automerge:eligible`)
Production-code maintenance, refactor, and non-maintainer/bot/fork/oversized documentation PRs require an explicit **`automerge`** label to authorize automated evaluation.
Autonomous agent PRs (including `BOT_AUTHORS`: `stitch`, `jules`, `github-actions[bot]`, `dependabot[bot]`, `dependabot`, plus any `*[bot]` account), external fork PRs, and automated security patches do not bypass review: they require an explicit maintainer-applied **`automerge`** label (applied by a human maintainer with write access or above) before automated evaluation or merging can proceed.
`.github/workflows/pr-classify.yml` runs on `pull_request` events targeting `main` (including `closed` under workflow-level `concurrency` to cancel queued or in-progress `pr-classify-<number>` runs at zero runner cost while skipping execution on closed PRs, and filtering `labeled` and `unlabeled` events to the four control labels `automerge`, `disable-automerge`, `security`, and `dependencies`) and actionable `pull_request_review` (`submitted`, `dismissed`) events on open in-repository PRs targeting `main`. It checks out `refs/heads/main` under job-scoped write permissions, verifies the live PR state via `github.rest.pulls.get` before any downstream API calls or label/status mutations, strips any `automerge` label not applied by a human maintainer, and runs `scripts/classify_pr.py`. Completed runs on open PRs always post a `success` `automerge/classification` commit status describing `'Eligible for auto-merge'` (applying `automerge:eligible`), `'Approved for serialized merge (<risk>)'` (applying `automerge:approved` when `@fderuiter` has an active approval on the head commit and `automerge` is present), or `'Human review required (<risk>)'` (applying `automerge:blocked`), failing closed on unhandled GitHub REST API errors.
The auto-merge controller requires either unreviewed low-risk eligibility (`automerge:eligible`) or owner-approved serialized queue eligibility (`automerge:approved` / maintainer-applied `automerge` backed by an active `@fderuiter` review approval on the head commit) to proceed, re-verifies via issue event history that any `automerge` label was added by a human maintainer rather than an automated bot or untrusted author, and removes stale `automerge:eligible` or `automerge:approved` labels while applying `automerge:blocked` whenever merge-time reclassification rejects a candidate PR.

### Trust model
The PR under evaluation must not be able to approve itself:
- `pr-classify.yml` filters `pull_request` to `main` in-repository PRs, defaults to empty workflow permissions (`permissions: {}`), and checks out `refs/heads/main`, so both the workflow and `scripts/classify_pr.py` always evaluate current default-branch rules without checking out or executing the PR's code.
- The `automerge:eligible` label and the `automerge/classification` status are only a pre-filter. Before acting, the controller re-runs `classify_pr()` from its own default-branch checkout on file, commit and label data fetched from the GitHub API.
- `Required CI` is accepted only as a check run created by GitHub Actions. Plain commit statuses with that name are ignored.

Thresholds for low-risk opt-in PRs:
- $\le 10$ changed files
- $\le 500$ non-generated changed lines
- No sensitive paths touched
- No snapshot, type-check, or API baseline modifications
- Not draft

*(Note: Resolved review conversations are mandatory and enforced directly by GitHub main branch rulesets.)*

### C. Never Unreviewed Auto-Merge (Owner `@fderuiter` Approval Mandatory)
`scripts/classify_pr.py` separates **unreviewed auto-merge eligibility** (`eligible=True`, label `automerge:eligible`) from **owner-approved serialized queue eligibility** (`queue_eligible=True`, label `automerge:approved`). PRs touching any of the following Tier 3 sensitive or baseline categories **never** receive `automerge:eligible`; they stay blocked (`automerge:blocked`) unless the repository owner (`@fderuiter`) has an active `APPROVED` GitHub pull-request review on the current head commit (preserving approval across verified GitHub `web-flow` base-branch merge updates onto `main`, while rejecting any unapproved post-review commit) **and** a human maintainer has applied the `automerge` label, in which case the serialized controller updates, retests (`Required CI`), and squash-merges them sequentially:
- Workflow or action configuration (`.github/**`)
- Documentation build configuration (`mkdocs.yml`, with `scripts/generate_docs.py` rejecting non-allowlisted YAML tags before `mkdocs build`)
- Local pre-commit hooks, repository git attributes, and custom merge drivers (`.pre-commit-config.yaml`, `.gitattributes`)
- Agent instructions, skills, and local hook configurations (`AGENTS.md`, `CLAUDE.md`, `.agents/**`, `.claude/**`)
- Security & privacy policies (`SECURITY.md`, `PRIVACY.md`, `.gitleaks.toml`)
- Application configuration & schema (`app/config.py`, `network_rules.json`)
- Envelope encryption & key management (`app/core/crypto.py`)
- Safe file movement, ledger, database, & rollback logic (`app/core/mover.py`, `app/core/resilient_file_ops.py`, `app/core/ledger.py`, `app/core/history.py`, `app/core/db.py`, `app/core/db_conn.py`, `app/core/db_worker.py`)
- Quarantine & interceptor logic (`app/core/quarantine_interceptor.py`, `app/core/session.py`)
- Release & compilation toolchains and CI/merge tooling (`scripts/**`, `smart-autosorter.spec`)
- Dependency manifests and lockfiles (`pyproject.toml`, `uv.lock`), unless the PR is an approved native Dependabot update (`dependabot[bot]`) or an automated security patch with a maintainer-applied `automerge` label (`offline_bundle/requirements.txt` is derived at bundle build time, untracked in Git, and kept in `PROTECTED_PATHS` and `.github/CODEOWNERS` so any accidental re-addition fails closed as `risk:sensitive`)
- Major dependency updates (e.g. major version bumps)
- Snapshot and type-check baselines (`tests/snapshots/api/**`, `tests/snapshots/tui_svg/**`, `tests/ty_baseline.json`)

---

## 2. Conflict Handling & Serialization

1. **Read-Only Queue Pre-Gate & Serialized Execution:** `.github/workflows/pr-automation.yml` triggers on successful `CI Pipeline` `workflow_run` completions from `merge_group` events or `pull_request` events with an open PR context (skipping `workflow_dispatch`, `push`, and closed-PR runs), approving `pull_request_review` events on open PRs, `workflow_dispatch`, and a 6-hour fallback schedule (`0 */6 * * *`), first running `jobs.check-queue` under its own `concurrency: group: auto-merge-check-queue` (`cancel-in-progress: true`) and read-only `permissions: contents: read` and `pull-requests: read`. `jobs.check-queue` checks out `refs/heads/main` (`persist-credentials: false`) and executes `python -m scripts.auto_merge_controller --check-only` on Python 3.12 (stdlib only, zero PyPI packages) to check whether any open non-draft PR carries unreviewed `automerge:eligible` or an owner-approved (`@fderuiter`) `automerge` / `automerge:approved` state on the current head commit (preserving approval across verified GitHub `web-flow` base-branch merges) without hard-blocking labels. Only when `needs.check-queue.outputs.has_eligible == 'true'` does `jobs.auto-merge` run, acquiring its separate `concurrency: group: auto-merge-controller` (`cancel-in-progress: false`), minting job-scoped write permissions, and executing `python -m scripts.auto_merge_controller` on Python 3.12 using only standard-library HTTP (`urllib`) with zero PyPI packages. Keeping workflow-level `concurrency` unset and placing `needs` and `if` before `concurrency` on `jobs.auto-merge` ensures overlapping or empty-queue polls collapse in `auto-merge-check-queue` without cancelling or contending for an active merge lock or minting write tokens.
2. **Current-Main Validation & `workflow_dispatch` Orchestration:** Because branch updates and squash merges performed with `GITHUB_TOKEN` suppress downstream `pull_request` and `push` events, `scripts/auto_merge_controller.py` explicitly orchestrates `.github/workflows/ci.yml` and `.github/workflows/docs.yml` via `workflow_dispatch`:
   - **In-repository stale branches:** When `mergeable_state == "behind"` and the PR's head branch belongs to `fderuiter/sortify`, the controller updates the branch via the GitHub `update-branch` API, polls pull request metadata briefly until the new head SHA is visible, and dispatches `.github/workflows/ci.yml` on that branch so `Required CI` runs on the updated commit.
   - **Post-merge `main` verification & documentation deployment:** After `merge_pull_request` completes a squash merge, the controller always dispatches `.github/workflows/ci.yml` on `main` and dispatches `.github/workflows/docs.yml` on `main` when the merged PR's `changed_files` include documentation inputs (`docs/**`, `mkdocs.yml`, root `*.md`, `app/**`, `scripts/**`, `sandbox_cli.py`, `network_rules.json`, `pyproject.toml`, `uv.lock`, or `.github/workflows/docs.yml`), skipping `docs.yml` for non-documentation merges such as `tests/**`-only changes—with `ci.yml` isolating `refs/heads/main` runs into unique per-run `ci-main-<run_id>` concurrency groups (`cancel-in-progress: false` on `refs/heads/main`) so `main` runs execute concurrently without queued cancellations while PR/feature branches still cancel superseded runs, `docs.yml` (`build-docs`) cancelling superseded runs (`cancel-in-progress: true`), and `deploy-docs` serializing active Pages deployments (`cancel-in-progress: false`) (logging any transient dispatch error without failing the completed merge).
   - **Fork-branch limits:** `GITHUB_TOKEN` cannot update or dispatch `.github/workflows/ci.yml` against branches in external forks. Stale fork PRs (`mergeable_state == "behind"`) are skipped without blocking other eligible PRs in the queue until a contributor updates or rebases the fork branch onto `main` (which triggers normal `pull_request` CI). Up-to-date fork PRs with a maintainer-applied `automerge` label and a passing `Required CI` check run still merge automatically.
3. **No Automatic Conflict Resolution:** If updating a branch results in Git merge conflicts, the controller:
   - Withholds auto-merge eligibility.
   - Applies the `automerge:conflict` and `automerge:blocked` labels.
   - Leaves source code intact for developer resolution.

---

## 3. Emergency Overrides & Disabling Automation

- **Disable Auto-Merge for a Specific PR:** Apply the `disable-automerge` label to the PR.
- **Global Emergency Override:** Disable `.github/workflows/pr-automation.yml` in GitHub Actions settings or remove the workflow file. `main` branch protection rules remain active regardless of controller status.
- **Clearing Orphaned Legacy Workflow Runs:** If runs from the deleted `.github/workflows/auto-merge-controller.yml` (`workflow_id` `376748719`) remain stuck in `queued` with `0` jobs (specifically runs `47899616774` and `47899743840`), a maintainer with `actions: write` scope can clear them with the one-time GitHub Actions REST API `force-cancel` command:

  ```bash
  for run_id in 47899616774 47899743840; do
    gh api --method POST "repos/fderuiter/sortify/actions/runs/${run_id}/force-cancel"
  done
  ```

  Verify both runs are no longer `queued` with:

  ```bash
  gh api "repos/fderuiter/sortify/actions/workflows/376748719/runs?status=queued" --jq '.workflow_runs[].id'
  ```

---

## 4. Organization Migration Path (Future Work)

If `fderuiter/sortify` is transferred to a GitHub Organization in the future:
1. Enable native **GitHub Merge Queue** on the `main` branch ruleset (`.github/workflows/ci.yml` already declares `merge_group:` triggers with `merge_group` secret-scan, docs-build, and freshness scoping).
2. Deprecate the auto-merge jobs in `.github/workflows/pr-automation.yml`.
