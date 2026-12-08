# Sortify agent guide

Local, offline-first Python 3.12 file sorter (`smart-autosorter`). Read `CONTEXT.md` for the domain vocabulary and `docs/adr/` before changing an area an ADR covers.

## Commands

- Install: `uv sync --group dev` (add `--group docs` for MkDocs builds, `--group build` for PyInstaller bundles, and `--extra ml` when the work needs the ML stack: `torch`, `easyocr`, `onnxruntime`, `transformers`, `llama-cpp-python`).
- Offline bundle: `uv run --no-project python scripts/prepare_offline.py --cpu --verify-lockfile` to validate that `uv.lock` exports a hash-pinned runtime + `ml` manifest with CPU PyTorch without dirtying the working tree; `uv run --no-project python scripts/prepare_offline.py --cpu` to export `offline_bundle/requirements.txt` from `uv.lock` and build `offline_bundle.zip`, and `uv run --no-project python scripts/install_offline.py offline-install` to validate the offline install.
- Fast tests: `uv run pytest -m "not slow"` (includes unit tests and TUI snapshots; skips full-repo gates and heavy ML; in CI this runs with branch coverage and per-module coverage floors on `ubuntu-latest` only). Cross-platform OS-sensitive subset (optional local check; PR and `main`-push CI run on `ubuntu-latest` only, while the full non-slow Windows/macOS suite runs nightly in `.github/workflows/scheduled-cross-os-tests.yml`): `uv run pytest -m "cross_platform and not slow"`. One file while iterating: `uv run pytest tests/test_<area>.py -n0`.
- Slow / ML tests: `uv sync --group dev --extra ml` and `uv run pytest -m "slow"` (heavy ML, full-repo gate, and integration tests).
- Bundle build and smoke test: `uv sync --frozen --extra ml --group build && uv run python scripts/build.py --cpu` (or `uv run python scripts/build.py --lite` without ML weights), then on Windows run `uv run python scripts/verify_pe_dependencies.py`, and verify the compiled binary with `PYTHON_KEYRING_BACKEND=keyring.backends.fail.Keyring CPU_BUILD=1 ./dist/smart-autosorter/smart-autosorter --smoke-test && ./dist/smart-autosorter/smart-autosorter --help` (`dist\smart-autosorter\smart-autosorter.exe --smoke-test` and `dist\smart-autosorter\smart-autosorter.exe --help` on Windows; omit `CPU_BUILD=1` for `--lite` builds).
- Lint and format: `uv run ruff check`, `uv run ruff format` (read-only check: `uv run ruff format --check .`), and `uv run python scripts/check_ruff_exception_ceilings.py` (enforces two-way exception ratchets in `[tool.sortify.ruff-exception-ceilings]`).
- Type check: `uv run ty check` and `uv run python scripts/check_ty_warnings.py` (enforces shrink-only per-file warning ceilings in `[tool.sortify.ty-warning-ceilings]` and `(file, rule)` test ceilings in `tests/ty_baseline.json`; passing staged paths or `--from-pre-commit` expands AST reverse-dependent callers, inspects staged deletions, and enforces per-file ratchets across `linux`, `darwin`, and `win32`, while single-OS `--platform` runs skip stale-ceiling ratchets).
- Dependency audit: `uv run deptry .` and `uv audit --ignore-until-fixed GHSA-w8v5-vhqr-4h9v`.
- Read-only repository checks: `uv run python scripts/validate_ruleset.py --check` (canonical `.github/rulesets/main.json` invariants; pass `--live` with `GITHUB_TOKEN`/`GH_TOKEN` to audit live GitHub ruleset enforcement, `--apply --dry-run` to preview planned create/update payloads locally without mutating GitHub, or `--check-freshness` to verify the current branch contains `origin/main`; automated reconciliation and daily `--live` drift audits run in `.github/workflows/ruleset-sync.yml`), `uv run python scripts/validate_config.py --check`, `uv run python scripts/generate_docs.py --check --no-build --local-only` (fast drift check used on `main` and non-doc PRs; run `uv sync --group dev --group docs && uv run python scripts/generate_docs.py --check --local-only --build` for strict MkDocs HTML parity matching PR `Static Checks` when changing docs, `app/**`, `scripts/**`, `sandbox_cli.py`, `network_rules.json`, `pyproject.toml`, or `uv.lock`), `uv run python scripts/diagram_toolchain.py verify`, `uv run python scripts/validate_signatures.py`, `uv run python scripts/validate_links.py --local-only`, and `uv run python -m app.ui.catalog --audit-only` (headless Textual TUI component accessibility scan; defaults `PYTHON_KEYRING_BACKEND=keyring.backends.fail.Keyring` when unset).
- Explicit baseline syncs: `uv run python scripts/validate_config.py --sync` (config schema), `uv run python scripts/generate_docs.py` (generated docs, `SECURITY.md`, and config schema; offline and skips `site/` by default—pass `--build` with `--group docs` installed for strict MkDocs HTML build and site validation, or `--live-links` for live URL checks), `uv run python scripts/validate_signatures.py --update` (API/CLI signature snapshots), `uv run python scripts/check_ty_warnings.py --sync-baseline` (`tests/ty_baseline.json` `(file, rule)` ceilings across `linux`, `darwin`, and `win32`; protected baseline requiring owner review), and `uv run python scripts/diagram_toolchain.py build` (`.mmd` and `.svg` diagrams).
- Vulnerability remediation: `uv run python scripts/remediate_vulnerabilities.py --stage-dir <dir>` (stage validated lockfiles and `remediation_manifest.json` read-only) and `uv run python scripts/remediate_vulnerabilities.py --publish-from <dir>` (publish signed PRs and issue alerts).
- Architecture validation: `uv run python scripts/validate_architecture.py`.
- Prompt manifest verification: `uv run python scripts/prompt_manifest.py verify --strict` (generate keypair with `keygen`; re-sign via `PROMPT_MANIFEST_PRIVATE_KEY` with `generate`).
- Hooks: `uv run python scripts/install_git_hooks.py` (or `SKIP=no-commit-to-branch uv run --no-sync pre-commit run --all-files`); installs `.git/hooks/pre-commit` (unless `core.hooksPath` is configured) and registers the `snapshot-json` and `snapshot-svg` Git merge drivers (via `scripts/snapshot_merge_driver.py` using `uv run python`), and runs offline `uv run --no-sync` hooks (`pre-commit-hooks`, ruff, ruff exception ceilings, working-tree and staged secret detection (`gitleaks-dir` via `scripts/run_secret_scan.py` + `.gitleaks.toml`, with local content-hash caching under `.cache/sortify-hooks/` and `--no-cache` for clean runs; offline CI parity: `uv run python scripts/run_secret_scan.py --mode working-tree --offline --config .gitleaks.toml`), workflow linting (`actionlint` via `actionlint-py` and `scripts/run_actionlint.py` + `.github/actionlint.yaml`, with `--offline` YAML fallback), main-branch ruleset validation (`validate-ruleset`), ty (`ty-check` + `ty-check-deletions`), parallelized TUI catalog accessibility (`audit-tui-catalog`), offline lockfile verification (`verify-offline-lockfile` via `uv run --no-project`), plus read-only validators in `scripts/` including cached `validate-architecture`). Run the eight CI hygiene hooks locally via `uv run pre-commit run <hook-id> --all-files` for `check-added-large-files`, `check-case-conflict`, `check-json`, `check-toml`, `check-yaml`, `check-merge-conflict`, `debug-statements`, and `forbid-cache-files`.

## Conventions

- Shared path, packaging, key-lookup and secret-scrubbing helpers live in `app.core.path_utils`, `app.core.crypto` and `app.core.text_utils`; `docs/contributor.md` lists the rules, and `scripts/validate_architecture.py` enforces some of them.
- Inject dependencies so tests run the production path. Production code already holds test-only branches (`PYTEST_CURRENT_TEST`, `unittest.mock` checks); add no new ones.
- Commit on a feature branch; the `no-commit-to-branch` hook blocks `main`.

## Agent skills

Skills live in `.agents/skills/` (Claude Code reads the same folder through the `.claude/skills` symlink). `/ask-matt` routes to the right one.

### Issue tracker

GitHub Issues on `fderuiter/sortify`, via `gh` or the GitHub MCP tools. See `docs/agents/issue-tracker.md`.

### Triage labels

The five default triage roles (`needs-triage`, `needs-info`, `ready-for-agent`, `ready-for-human`, `wontfix`) plus `bug`/`enhancement` categories. See `docs/agents/triage-labels.md`.

### Domain docs

Single-context: `CONTEXT.md` and `docs/adr/` at the repo root. See `docs/agents/domain.md`.
