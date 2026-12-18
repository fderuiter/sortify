# Main Branch Protection & Repository Ruleset Configuration

This document specifies the required branch protection ruleset for `main` in **Sortify**.

## Ruleset Definition

The canonical ruleset export is stored at `.github/rulesets/main.json` and validated in CI (`Static Checks`) and locally via `scripts/validate_ruleset.py`.

### Settings Overview
- **Target Branch:** `refs/heads/main` (`enforcement: active`, `bypass_actors: []` so zero users, roles, or apps bypass branch protection).
- **Restrict Deletions:** Enabled (prevents deleting `main`).
- **Block Force Pushes:** Enabled (prevents non-fast-forward updates).
- **Require Pull Request Before Merging:**
  - Code Owner Reviews: Required (`require_code_owner_review: true` with `required_approving_review_count: 0`, `dismiss_stale_reviews_on_push: true`, and `bypass_actors: []`). `.github/CODEOWNERS` lists only Tier 3 protected paths (`PROTECTED_PATHS` in `scripts/classify_pr.py`) and snapshot/type-check baselines (`tests/snapshots/api/`, `tests/snapshots/tui_svg/`, `tests/ty_baseline.json`) with no `*` catch-all rule, so Tier 1 and maintainer-labelled Tier 2 PRs can auto-merge while Tier 3 changes require `@fderuiter` approval on the latest commit (and enter the serialized auto-merge queue under `automerge:approved` when `@fderuiter` approves and applies `automerge`).
  - Require Conversation Resolution: All review threads must be resolved before merge.
- **Required Status Checks:**
  - Require branches to be up to date before merging (`strict_required_status_checks_policy: true`, `do_not_enforce_on_create: false`).
  - Explicit `origin/main` Ancestor Gate: `Static Checks` runs `uv run python scripts/validate_ruleset.py --check-freshness --fetch` so `Static Checks` and `Required CI` fail closed if a pull request branch lacks current `origin/main`.
  - Required Check Name: `Required CI` (durable aggregate GitHub Actions check run from `.github/workflows/ci.yml`, `integration_id: 15368`, triggered on `push` to `main`, `pull_request`, `merge_group`, and `workflow_dispatch`).
  - `workflow_dispatch` Orchestration & Fork Limits: Direct pushes to `main` automatically trigger `.github/workflows/ci.yml` under the shared `ci-main` concurrency group with `cancel-in-progress: false` so active `main` runs are never cancelled. Because `GITHUB_TOKEN` updates and merges do not trigger `pull_request` or `push` workflows, `scripts/auto_merge_controller.py` dispatches `.github/workflows/ci.yml` (`workflow_dispatch`) on updated in-repository PR branches (both unreviewed `automerge:eligible` PRs and owner-approved `automerge:approved` protected PRs) to post `Required CI` on the new head SHA, and after merging always dispatches `.github/workflows/ci.yml` on `main` while dispatching `.github/workflows/docs.yml` on `main` only when the merged PR modifies documentation inputs (skipping `docs.yml` for non-documentation merges such as `tests/**`-only changes) so `main` verification and GitHub Pages documentation deployment run independently without redundant builds (with `ci.yml` queuing `refs/heads/main` runs in the stable `ci-main` concurrency group with `cancel-in-progress: false` while PR/feature branches cancel superseded runs, and `docs.yml` `build-docs` cancelling superseded runs via `cancel-in-progress: true` while `deploy-docs` serializes Pages deployments via `cancel-in-progress: false`). External fork branches that fall behind `main` cannot be dispatched via `workflow_dispatch` and are skipped until the contributor updates or rebases the fork branch.
- **Linear History:** Required (Squash merge strategy).

### Verification and Reconciliation Commands

```bash
uv run python scripts/validate_ruleset.py --check            # verify .github/rulesets/main.json schema and zero bypass_actors
uv run python scripts/validate_ruleset.py --check-freshness  # verify current branch contains origin/main (--fetch to refresh remote)
uv run python scripts/validate_ruleset.py --live             # verify active live GitHub ruleset enforcement via REST API (uses GITHUB_TOKEN / GH_TOKEN)
uv run python scripts/validate_ruleset.py --preflight        # report live ruleset status, repository has_issues status, and admin recovery steps
uv run python scripts/validate_ruleset.py --apply --dry-run  # preview validated create/update ruleset payload locally without mutating GitHub
```

## Automated Sync and Drift Audit

`.github/workflows/maintenance.yml` keeps live GitHub protection aligned with `.github/rulesets/main.json` using two privilege-separated jobs:

- **`audit-live-ruleset`**: Runs on a daily schedule (`0 1 * * *`) and on `workflow_dispatch` (when `task` is `all` or `ruleset-audit` and `apply_ruleset` is `false`). Executes `uv run --no-sync python scripts/validate_ruleset.py --live` with `GITHUB_TOKEN`, opens or updates a single triage issue (`[Governance] Main branch ruleset drift detected`) when GitHub Issues is enabled, and fails closed via `core.setFailed` whenever live enforcement is missing or drifted.
- **`sync-main-ruleset`**: Runs only on `push` to `main` when `.github/rulesets/main.json` changes, or on explicit `workflow_dispatch` from `main` with `task=ruleset-sync` or `apply_ruleset=true` (never on `pull_request` or `pull_request_target`). Mints a short-lived GitHub App installation token (`RULESET_SYNC_APP_ID` / `RULESET_SYNC_APP_PRIVATE_KEY`) scoped to `administration: write` and runs `uv run --no-sync python scripts/validate_ruleset.py --apply --require-app-token` to idempotently create or update `Protect Main Branch` and re-verify with `--live`.

### One-Time Repository Admin Prerequisites

Activating live protection on `main` requires a one-time repository-admin action (code changes alone cannot mutate GitHub repository settings):

1. Create or install a GitHub App on `fderuiter/sortify` with **Repository permissions > Administration: Read and write** (no broader write scopes required).
2. Add the App ID and PEM private key as repository secrets named `RULESET_SYNC_APP_ID` and `RULESET_SYNC_APP_PRIVATE_KEY`.
3. Run an initial **Nightly Maintenance** (`.github/workflows/maintenance.yml`) `workflow_dispatch` on `refs/heads/main` with `task=ruleset-sync` (or `apply_ruleset=true`) to create `Protect Main Branch` and verify live enforcement. Alternatively, import `.github/rulesets/main.json` manually in the GitHub UI (see below).
4. Confirm `gh api repos/fderuiter/sortify/rulesets` returns the active `Protect Main Branch` ruleset and `uv run python scripts/validate_ruleset.py --preflight` (or `--live`) exits with code `0`.

### Maintainer CLI Runbook: Preview and Apply Live Ruleset

To apply `.github/rulesets/main.json` directly from a local maintainer shell without waiting for GitHub App provisioning, use a short-lived repository-admin token (`RULESET_ADMIN_TOKEN` with **Administration: Read and write** on `fderuiter/sortify`; never commit tokens or keys to the repository):

```bash
# 1. Preview the validated create/update payload locally without mutating GitHub
uv run python scripts/validate_ruleset.py --apply --dry-run

# 2. Apply .github/rulesets/main.json live and immediately re-verify via the Rulesets API
uv run python scripts/validate_ruleset.py --apply --token "$RULESET_ADMIN_TOKEN"

# 3. Confirm active live enforcement (non-empty Protect Main Branch ruleset and exit code 0)
gh api repos/fderuiter/sortify/rulesets
uv run python scripts/validate_ruleset.py --live
```

Alternatively, configure the `RULESET_SYNC_APP_ID` and `RULESET_SYNC_APP_PRIVATE_KEY` repository secrets and dispatch **Nightly Maintenance** (`.github/workflows/maintenance.yml`) on `main` with `task=ruleset-sync` (or `apply_ruleset=true`) to run `sync-main-ruleset`. Do not close the drift triage issue (`#1545`) before live verification passes—if a drift triage issue is closed while live rulesets remain empty or drifted, `audit-live-ruleset` automatically reopens it with a warning comment on the next run. Once live enforcement is active, the next `audit-live-ruleset` run verifies compliance and automatically closes the drift triage issue.

### Issues-Disabled Triage Fallback Behavior

When GitHub Issues is disabled on the repository (`has_issues: false` or HTTP 410 from the Issues API), automated triage jobs in `.github/workflows/maintenance.yml` (`audit-live-ruleset`, `report-nightly-failures`, and `publish-remediation` via `scripts/remediate_vulnerabilities.py`) detect disabled issues up front and fall back cleanly without crashing:

- Full markdown triage reports (drift details, cross-OS/link-audit failure excerpts, or security audit alerts) are written to `GITHUB_STEP_SUMMARY`.
- Workflow annotations (`::warning::` / `::error::`) surface the alert directly in the Actions run UI.
- Retained markdown triage artifacts (`ruleset-drift-triage-report`, `nightly-triage-reports`, and `security-triage-report`, 7-day retention) are uploaded for offline inspection.
- `audit-live-ruleset` still fails closed via `core.setFailed` until live rulesets match `.github/rulesets/main.json`.
- If GitHub Issues is re-enabled later (`has_issues: true`), preflight detection automatically resumes deduplicated issue creation, updates, and auto-close with no code changes.

## Manual Configuration Instructions (GitHub UI)

If rulesets and GitHub Pages publishing are configured via the GitHub web UI:

1. Navigate to **Settings** > **Rules** > **Rulesets**.
2. Click **New ruleset** > **Import a ruleset**.
3. Select `.github/rulesets/main.json` from the repository.
4. Set Enforcement Status to **Active**.
5. Save changes.
6. Navigate to **Settings** > **Pages** and set **Build and deployment** > **Source** to **GitHub Actions** so `.github/workflows/docs.yml` publishes documentation via OIDC instead of a branch.
