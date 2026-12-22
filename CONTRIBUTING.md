# Contributing

Thanks for helping improve Sortify. This guide starts with a 5-minute setup and beginner PR track, followed by full command, hook, and baseline-sync references.

## 5-Minute Quickstart

You need [uv](https://docs.astral.sh/uv/). It reads `.python-version` and installs Python 3.12 if you don't have it.

```bash
git clone https://github.com/fderuiter/sortify.git
cd sortify
uv sync --all-groups                         # app + dev, docs, and build groups
uv run python scripts/install_git_hooks.py   # install hooks (skips cleanly if Git sets core.hooksPath)
uv run pytest -m "not slow"                  # run the fast test suite
uv run mkdocs serve                          # preview the docs site at http://127.0.0.1:8000
```

Add `--extra ml` to `uv sync --all-groups` if you work on OCR, audio transcription, embeddings or LLM naming. Those libraries are imported lazily, so everything else runs without them.

Dependency groups (PEP 735, in `pyproject.toml`):

| Group | Used for |
|---|---|
| `dev` | pytest, ruff, ty, pre-commit, pre-commit-hooks, actionlint-py and the repo validators |
| `docs` | MkDocs site build |
| `build` | PyInstaller executables (`scripts/build.py`) |

## First PR and Good First Issues

New to the repository? Browse open beginner-friendly issues on GitHub:

- [Good first issues](https://github.com/fderuiter/sortify/issues?q=is%3Aissue+is%3Aopen+label%3A%22good+first+issue%22)
- [Help wanted issues](https://github.com/fderuiter/sortify/issues?q=is%3Aissue+is%3Aopen+label%3A%22help+wanted%22)

Low-risk starter areas if you want to pick up a small first contribution:

- **Documentation fixes:** typos, broken examples, or clearer explanations in `README.md`, `CONTRIBUTING.md`, and `docs/`.
- **Unit tests:** edge-case test coverage in `tests/` for core utilities, rules, or CLI options.
- **Small CLI helpers:** isolated formatting, help text, or validation improvements in `app/cli/`.

Starter PR workflow:

1. Create a feature branch from `main` (the `no-commit-to-branch` hook blocks commits on `main`).
2. Make a focused change and run `uv run pytest -m "not slow"` plus `uv run python scripts/generate_docs.py --check --no-build --local-only`.
3. Open a pull request using the lightweight **Docs and Starter PR Track** at the top of `.github/pull_request_template.md`.

## Everyday commands

<details>
<summary>Full everyday command reference (tests, linters, validators, and docs preview)</summary>

```bash
uv run smart-autosorter --demo          # end-to-end sort in ~/.autosorter/demo_workspace (undo with `undo --latest`)
uv run python sandbox_cli.py analyze -q --json  # isolated sandbox analysis (auto-seeds dataset)
uv run pytest -m "not slow"             # fast suite (includes TUI snapshots), parallel by default (pytest-xdist)
uv run pytest -m slow -n 0              # ML, full-repo gate and integration tests
uv run ruff check . && uv run ruff format .
uv run python scripts/check_ruff_exception_ceilings.py  # enforce per-(file, rule) [tool.sortify.ruff-exception-ceilings] ratchets
uv run ty check                         # type check app/, scripts/, .agents/ and sandbox_cli.py (config in pyproject.toml)
uv run python scripts/check_ty_warnings.py  # 3-OS type check including tests/ against tests/ty_baseline.json ceilings
uv run python scripts/check_dependencies.py  # dual-pass deptry audit (strict runtime pass + scripts/ tooling pass)
SKIP=no-commit-to-branch uv run --no-sync pre-commit run --all-files  # every hook offline without re-syncing .venv, including on main
uv run python scripts/validate_ruleset.py --check                # verify .github/rulesets/main.json branch-protection invariants
uv run python scripts/validate_repo_metadata.py --check          # verify .github/repository-metadata.json and 1280x640 social preview PNG
uv run python scripts/validate_config.py --check                 # verify config schema and pyproject.toml bounds read-only
uv run python scripts/validate_lockfile_contracts.py --check     # verify CPU PyTorch lockfile routing and Dependabot 0.x isolation read-only
uv run python scripts/validate_release_notes.py                  # verify release notes and docs install commands against pyproject.toml
uv run python scripts/prompt_manifest.py verify --strict         # verify Ed25519-signed .github/AGENTS/ prompt manifest
uv run python -m app.ui.catalog --audit-only                     # headless accessibility scan of registered TUI screens/modals
uv run --no-project python scripts/prepare_offline.py --cpu --verify-lockfile  # verify uv.lock exports a valid hash-pinned offline manifest
uv run python scripts/generate_docs.py --check --no-build --local-only  # verify generated docs/diagrams offline and read-only
uv run python scripts/lint_readme_editorial.py                          # verify editorial rules, retired brand names, and top-level SVGs offline
npx --yes markdownlint-cli2@0.17.2 README.md CONTRIBUTING.md SECURITY.md ACCESSIBILITY.md CODE_OF_CONDUCT.md docs/index.md  # optional local Markdown structure parity (requires Node)
uv run mkdocs serve                     # preview the docs site at http://127.0.0.1:8000
```

Headless runs probe an unavailable OS keyring at most once (within a 2-second timeout) before falling back to local `.key` files, `python -m app.ui.catalog --audit-only` defaults `PYTHON_KEYRING_BACKEND=keyring.backends.fail.Keyring` automatically when unset, and `sandbox_cli.py` runs inside `sandbox/` without writing to `$HOME`. You can still set `PYTHON_KEYRING_BACKEND=keyring.backends.fail.Keyring` in CI to skip backend discovery upfront.

</details>

## What the hooks and CI check

`.pre-commit-config.yaml` runs offline `uv run --no-sync` local hooks (with `verify-offline-lockfile` on `uv run --no-project`; run individual hygiene hooks via `uv run pre-commit run <hook-id> --all-files`): file hygiene (`pre-commit-hooks`), ruff (lint, format, and exception ceilings), staged and non-ignored working-tree secret detection (`gitleaks-dir` via `scripts/run_secret_scan.py` with `.gitleaks.toml`, delegating to `gitleaks` when installed on `PATH` and running parallel offline Python credential/entropy rules with `.cache/sortify-hooks/` content-hash caching otherwise; pass `--no-cache` for clean runs), workflow linting (`actionlint` provisioned via `actionlint-py` and executed by `scripts/run_actionlint.py` with `.github/actionlint.yaml`, falling back to offline YAML checks when `actionlint` is absent or `--offline` is passed), ty (3-OS type check via `ty-check` on staged Python/config files plus `ty-check-deletions` for staged `git rm` deletions), main-branch ruleset validation (`validate-ruleset`), parallel headless TUI catalog accessibility (`audit-tui-catalog`), offline lockfile verification (`verify-offline-lockfile`), plus the repo's own read-only validators in `scripts/` across the repository.

<details>
<summary>Pre-commit hook reference table</summary>

| Hook | Script | Fails when |
|---|---|---|
| `gitleaks-dir` | `uv run --no-sync python scripts/run_secret_scan.py --mode working-tree --config .gitleaks.toml` (CI offline parity: `uv run python scripts/run_secret_scan.py --mode working-tree --offline --config .gitleaks.toml`) | staged diffs (including force-staged and partially staged files) or any non-ignored working-tree file match credential rules outside the scoped allowlists in `.gitleaks.toml` (`--mode staged` and `--no-cache` remain available for standalone runs, and `--offline` forces the offline Python fallback scanner) |
| `actionlint` | `uv run --no-sync python scripts/run_actionlint.py` | a workflow under `.github/workflows/` or `.github/actionlint.yaml` fails the `uv`-provisioned `actionlint` binary (or offline safe YAML and workflow-schema validation when `--offline` is passed) |
| `ruff-exception-ceilings` | `uv run --no-sync python scripts/check_ruff_exception_ceilings.py` | suppressed `BLE001`, `S110`, or `SIM105` counts in `app/`, `scripts/`, `.agents/`, or `sandbox_cli.py` drift above or below their per-`(file, rule)` ceilings in `[tool.sortify.ruff-exception-ceilings]` in `pyproject.toml` |
| `ty-check` / `ty-check-deletions` | `uv run --no-sync python scripts/check_ty_warnings.py --from-pre-commit` (and `--deleted-only` for staged deletions) | type errors appear outside `tests/`, per-file ceilings in `[tool.sortify.ty-warning-ceilings]` drift, or test `(file, rule)` counts exceed `tests/ty_baseline.json` across `linux`, `darwin`, and `win32` |
| `validate-docs` | `uv run --no-sync python scripts/generate_docs.py --check --no-build --local-only` | generated docs (`docs/api_reference.md`, `docs/ui.md`, `docs/admin_guide.md`, `docs/keyboard_shortcuts.md`, `SECURITY.md`, `app/config_schema.json`) are stale, or a handwritten doc links to a missing path |
| `lint-readme-editorial` | `uv run --no-sync python scripts/lint_readme_editorial.py` | `README.md`, `CONTRIBUTING.md`, `SECURITY.md`, `ACCESSIBILITY.md`, `CODE_OF_CONDUCT.md`, `docs/index.md`, or `docs/assets/*.svg` contain forbidden em/en dashes, banned buzzwords, retired brand names, broken local anchors/assets, or excess GitHub Alerts |
| `validate-diagram-artifacts` | `uv run --no-sync python scripts/diagram_toolchain.py --verify` | a Mermaid diagram spec or `.mmd`/`.svg` artifact in `docs/assets/diagrams/` is stale or invalid |
| `validate-links` | `uv run --no-sync python scripts/validate_links.py --local-only` | a URL in a changed `.py` or `.md` file is malformed (`.github/workflows/maintenance.yml` runs `scripts/validate_links.py` to check that live external links resolve) |
| `validate-config-schema` | `uv run --no-sync python scripts/validate_config.py --check` | `app/config.py` and `app/config_schema.json` disagree, or `pyproject.toml` `hatchling` bounds drift |
| `validate-agent-prompts` | `uv run --no-sync python scripts/prompt_manifest.py verify --strict` | `.github/AGENTS/` prompt files or `.github/AGENTS/manifest.json` fail Ed25519 signature or SHA-256 hash verification |
| `validate-ruleset` | `uv run --no-sync python scripts/validate_ruleset.py --check` | `.github/rulesets/main.json` drops active enforcement, adds `bypass_actors`, disables `do_not_enforce_on_create: false`, or omits required PR/status rules |
| `validate-repo-metadata` | `uv run --no-sync python scripts/validate_repo_metadata.py --check` | `.github/repository-metadata.json` fails schema/topic/length limits or `docs/assets/social-preview.png` is missing or not `1280x640` |
| `validate-signatures` | `uv run --no-sync python scripts/validate_signatures.py` | a public API or CLI signature changed without updating its baseline in `tests/snapshots/api/`, or an orphaned snapshot exists under `tests/snapshots/` |
| `validate-architecture` | `uv run --no-sync python scripts/validate_architecture.py` | a centralized helper, `Settings` usage, architecture diagram inventory, or `tests/` fixture guardrail (duplicated `find_abandoned_sessions` or `AUTOSORTER_APP_DIR` fixtures outside `tests/conftest.py`) drifts across `app/`, `scripts/`, `tests/`, or `docs/assets/diagrams/` (accepts scoped file arguments and uses `.cache/sortify-hooks/` AST hash cache; pass `--no-cache` for clean runs) |
| `deptry` | `uv run --no-sync python scripts/check_dependencies.py` | a declared dependency is unused, an import comes only in transitively, or runtime code imports a dev-only package (exceptions are in `[tool.deptry]` in `pyproject.toml`) |
| `verify-offline-lockfile` | `uv run --no-project python scripts/prepare_offline.py --cpu --verify-lockfile` | `uv.lock` fails to export a complete hash-pinned runtime + `ml` manifest with CPU PyTorch wheels, or drifts from `pyproject.toml` |
| `validate-lockfile-contracts` | `uv run --no-sync python scripts/validate_lockfile_contracts.py --check` | `pyproject.toml` or `uv.lock` drifts from CPU-only PyTorch routing / GPU exclusions (`triton`, `nvidia-*`, `cuda-*`), or `.github/dependabot.yml` omits locked 0.x packages |
| `validate-release-notes` | `uv run --no-sync python scripts/validate_release_notes.py` | `README.md`, `docs/*.md`, or `docs/releases/*.md` recommends installing the unrelated `sortify` PyPI package instead of `[project].name` (`smart-autosorter`), or a release-note `pip` `[ml]` command omits `--extra-index-url https://download.pytorch.org/whl/cpu` |
| `audit-tui-catalog` | `uv run --no-sync python -m app.ui.catalog --audit-only` | a registered Textual screen or modal in `app/ui/catalog.py` fails parallel headless accessibility checks (`inspect_tui_component`) |

</details>

CI (`.github/workflows/ci.yml`) runs the same checks, a dependency audit and secret scan, then the test suite on Linux (`ubuntu-latest`); cross-OS full test coverage on Windows and macOS runs nightly in `.github/workflows/maintenance.yml`, and cross-OS packaging runs in `.github/workflows/release.yml`. The fast suite must keep coverage of `app/` at 70% or above (`--cov-fail-under` in `ci.yml`, including branch coverage). The modules that move, undo and encrypt files must also stay above their own floors in `[tool.sortify.coverage-floors]` in `pyproject.toml`, checked by `scripts/check_coverage_floors.py`. Raise a floor when your tests raise its module. Tests run with a synchronous stand-in for the database write queue; mark a test `@pytest.mark.real_db_worker` to run it against the real asynchronous queue. The aggregate `Required CI` job is the merge gate.

## Updating baselines

Read-only `--check` and `--verify` commands never overwrite tracked files on disk. When you change a baseline on purpose, run the explicit sync command and commit the result so reviewers can see the diff:

<details>
<summary>Baseline sync commands (config, Dependabot, docs, signatures, snapshots, ty, diagrams)</summary>

- **Configuration schema:** `uv run python scripts/validate_config.py --sync` rewrites `app/config_schema.json` from `app/config.py`.
- **Dependabot 0.x isolation groups:** `uv run python scripts/validate_lockfile_contracts.py --sync-dependabot` updates sorted 0.x package lists in `.github/dependabot.yml` from `uv.lock`.
- **Generated docs:** `uv run python scripts/generate_docs.py` rewrites the generated pages, `SECURITY.md`, and synchronizes `app/config_schema.json` offline without building `site/` (pass `--build` to also build the MkDocs HTML site and `--live-links` to probe external URLs).
- **API and CLI signatures:** `uv run python scripts/validate_signatures.py --update`.
- **TUI snapshots:** `UPDATE_SNAPSHOTS=1 uv run pytest tests/test_visual_snapshots.py -n 0` (rewrites baselines and removes any stale `.svg.actual` files; TUI snapshots run in `uv run pytest -m "not slow"`), then commit `tests/snapshots/tui_svg/`.
- **Test type-check ceilings:** `uv run python scripts/check_ty_warnings.py --sync-baseline` rewrites `tests/ty_baseline.json` with deterministic `(file, rule)` ceilings across `linux`, `darwin`, and `win32`.
- **Diagrams:** edit the spec in `scripts/diagram_schema.py`, then run `uv run python scripts/diagram_toolchain.py build` and commit the `.mmd` and `.svg` files in `docs/assets/diagrams/`. Rendering needs Node and mermaid-cli (`npm install -g @mermaid-js/mermaid-cli`, which also fetches the headless Chrome it uses). Without it the build keeps the existing SVGs and warns that a changed diagram is stale.

</details>

## Code conventions

- `.editorconfig` sets UTF-8, LF line endings and 4-space indents (2 for YAML and JSON).
- Ruff enforces formatting, import order and numpy-style docstrings on `app/`.
- Business logic goes in `app/core/`; the terminal UI in `app/ui/` should call into core rather than reimplement it.
- Use the shared helpers in `app/core/path_utils.py`, `app/core/crypto.py` and `app/core/text_utils.py` for paths, packaging checks, keys and secret scrubbing. The [Contributor Guide](docs/contributor.md) lists them.
- New settings go in `app/config.py` and `app/config_schema.json` together.

## Pull requests

1. Branch from `main`; the `no-commit-to-branch` hook blocks commits on `main` itself.
2. Keep each PR to one topic, with tests for behavior changes.
3. Fill in the pull request template.
4. Sensitive paths (workflows, `SECURITY.md`, `PRIVACY.md`, config, crypto, mover, history, session, build tooling, and snapshot or type-check baselines including `tests/ty_baseline.json`) need code-owner review and are never auto-merged. The full list is in [Auto-Merge Policy](docs/auto_merge_policy.md) and `.github/CODEOWNERS`.

## Releasing

Publish a GitHub release (Releases → Draft a new release, with a new `v*` tag). Publishing it runs **Release Binaries** (`.github/workflows/release.yml`), which builds the Windows, Linux and macOS archives, attests their provenance and SBOMs, and attaches them to the release. Pushing a tag on its own does not release anything.

## Reporting bugs and vulnerabilities

Open a GitHub issue for bugs. For security problems follow the reporting steps in [SECURITY.md](SECURITY.md).
