<div align="center">

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/hero-banner.svg" />
  <source media="(prefers-color-scheme: light)" srcset="docs/assets/hero-banner.svg" />
  <img alt="Sortify banner" src="docs/assets/hero-banner.svg" width="960" />
</picture>

<h1>Sortify</h1>

<p>Local, offline-first file organizer that sorts folders by rules and content clustering, with full undo.</p>

<p>
  <a href="https://pypi.org/project/smart-autosorter/"><img src="https://img.shields.io/pypi/v/smart-autosorter?style=flat" alt="PyPI version" /></a>
  <a href="https://github.com/fderuiter/sortify/releases"><img src="https://img.shields.io/github/v/release/fderuiter/sortify?style=flat" alt="GitHub Release" /></a>
  <a href="https://github.com/fderuiter/sortify/actions/workflows/ci.yml"><img src="https://github.com/fderuiter/sortify/actions/workflows/ci.yml/badge.svg?event=pull_request" alt="CI Pipeline" /></a>
  <a href="https://www.python.org/downloads/"><img src="https://img.shields.io/badge/python-3.12%2B-0178d4?style=flat" alt="Python 3.12+" /></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-GPL--3.0--only-1a7f37?style=flat" alt="License GPL-3.0-only" /></a>
  <a href="PRIVACY.md"><img src="https://img.shields.io/badge/processing-100%25%20local-c26a00?style=flat" alt="100% Local Processing" /></a>
</p>

<p>
  <a href="#features">Features</a> &middot;
  <a href="#how-sortify-compares">Compare</a> &middot;
  <a href="#quick-start">Quick Start</a> &middot;
  <a href="#architecture">Architecture</a> &middot;
  <a href="#roadmap-and-status">Roadmap</a> &middot;
  <a href="https://fderuiter.github.io/sortify/">Docs</a> &middot;
  <a href="#contributing">Contributing</a>
</p>

</div>

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/tui-plan-dark.svg" />
  <source media="(prefers-color-scheme: light)" srcset="docs/assets/tui-plan-light.svg" />
  <img alt="Sortify Textual terminal UI showing a proposed sorting plan and side-by-side path comparison" src="docs/assets/tui-plan-light.svg" width="100%" />
</picture>

**Sortify** scans a folder, extracts text from each file, routes documents through your rules or content clustering, and moves them into a clean directory tree. Every move is verified before it touches disk and journaled so you can roll back an entire run.

## Features

<table>
  <tr>
    <td width="50%" valign="top">
      <picture>
        <source media="(prefers-color-scheme: dark)" srcset="docs/assets/feature-pipeline.svg" />
        <source media="(prefers-color-scheme: light)" srcset="docs/assets/feature-pipeline.svg" />
        <img alt="Rules-first routing and content clustering diagram" src="docs/assets/feature-pipeline.svg" width="100%" />
      </picture>
      <h3>Rules First, Clustering Second</h3>
      <p>Locked paths, compliance policies, a sensitivity classifier, keyword and learned rules, extension categories, and prior placements all run before clustering touches a file. Leftover documents are vectorized with TF-IDF (or optional ONNX embeddings) and grouped with recursive <code>MiniBatchKMeans</code>, with folder names derived from top TF-IDF terms or an optional local LLM.</p>
    </td>
    <td width="50%" valign="top">
      <picture>
        <source media="(prefers-color-scheme: dark)" srcset="docs/assets/feature-safety.svg" />
        <source media="(prefers-color-scheme: light)" srcset="docs/assets/feature-safety.svg" />
        <img alt="Dry-run verifier and journaled undo diagram" src="docs/assets/feature-safety.svg" width="100%" />
      </picture>
      <h3>Dry-Run Verification and Undo</h3>
      <p>Before a single file moves, <code>verifier.py</code> checks the plan for name collisions, OS path-length limits, and workspace boundary escapes. Executed moves verify byte integrity with SHA-256 and write to a single move ledger so <code>undo --latest</code> or <code>ledger reconcile</code> can recover cleanly.</p>
    </td>
  </tr>
  <tr>
    <td width="50%" valign="top">
      <picture>
        <source media="(prefers-color-scheme: dark)" srcset="docs/assets/feature-cli-daemon.svg" />
        <source media="(prefers-color-scheme: light)" srcset="docs/assets/feature-cli-daemon.svg" />
        <img alt="Textual TUI, scriptable CLI, and watchdog daemon diagram" src="docs/assets/feature-cli-daemon.svg" width="100%" />
      </picture>
      <h3>TUI, 12-Command CLI, and Daemon</h3>
      <p>Inspect and edit plans interactively in the Textual terminal UI, script headless pipelines with <code>--json</code> across 12 CLI subcommands, or leave <code>sortify daemon</code> watching an inbox folder in the background. Extracts text from PDF, Office, CSV, JSON, YAML, HTML, email, and plain text out of the box.</p>
    </td>
    <td width="50%" valign="top">
      <picture>
        <source media="(prefers-color-scheme: dark)" srcset="docs/assets/feature-privacy.svg" />
        <source media="(prefers-color-scheme: light)" srcset="docs/assets/feature-privacy.svg" />
        <img alt="SQLCipher local state and zero telemetry diagram" src="docs/assets/feature-privacy.svg" width="100%" />
      </picture>
      <h3>Encrypted Local State, Zero Telemetry</h3>
      <p>Extracted text, vectors, and move history stay on your machine inside a SQLCipher database with column-level encryption. Keys live in your OS keyring with a permission-restricted local key file fallback. No document content, filename, or usage metric ever leaves your host.</p>
    </td>
  </tr>
</table>

## How Sortify Compares

| Tool | Platform | Content Clustering | Dry-Run & Undo | Local Encrypted State | Interface |
|---|---|---|---|---|---|
| **Sortify** | Windows, macOS, Linux | Offline TF-IDF + optional local ONNX embeddings | Pre-flight verifier, SHA-256 checks, journaled session `undo` | SQLCipher DB + OS keyring | Textual TUI, CLI (`--json`), daemon |
| **Hazel** | macOS | Rule-based only | Rule preview; no transactional session undo | Plaintext plist rule files | Native macOS GUI + folder watcher |
| **DropIt** | Windows | Rule-based only | Confirmation prompts; no transactional session undo | Plaintext INI / XML / JSON profiles | Drop target GUI, folder monitor, CLI |
| **`organize`** | Windows, macOS, Linux | Rule-based YAML filters | `--sim` dry-run simulation; no built-in session undo | Plaintext YAML config | CLI (YAML config) |
| **Sparkle** | macOS | AI-assisted sorting (cloud-backed) | Automatic background sorting with undo | Managed app state (not SQLCipher local-only) | macOS menu bar GUI |

Migrating from another tool? Sortify imports existing rule files from Hazel (`.hazelrules`), DropIt (`.ini`, `.xml`, `.json`), and `organize` (`.yaml`/`.yml`) via `sortify rules import`. Try the bundled sample rule packs in `examples/rules/`: [downloads_starter.json](examples/rules/downloads_starter.json), [hazel_invoices.hazelrules](examples/rules/hazel_invoices.hazelrules), [dropit_media.ini](examples/rules/dropit_media.ini), and [organize_cleanup.yaml](examples/rules/organize_cleanup.yaml).

## Quick Start

Install from PyPI in an isolated environment with [uv](https://docs.astral.sh/uv/) or [pipx](https://pipx.pypa.io/) (Python 3.12+):

```bash
uv tool install smart-autosorter
# or: pipx install smart-autosorter
# or run once without installing:
uvx smart-autosorter --help
```

Standalone binaries for Windows, macOS, and Linux (with `.sha256` checksums, CycloneDX SBOMs, and provenance attestations) are published on [GitHub Releases](https://github.com/fderuiter/sortify/releases).

**Package name note:** The Python distribution package name is `smart-autosorter`, which installs both the `sortify` and `smart-autosorter` CLI commands. Do not install the unrelated `sortify` package on PyPI. Prefer isolated tool installs (`uv tool install`, `pipx`, or `uvx`) over installing into a shared Python environment, as the `v0.1.0` wheel exposes the top-level `app` package.

Preview the built-in 11-file demo workspace (seeded under `~/.autosorter/demo_workspace`, or `$AUTOSORTER_APP_DIR/demo_workspace`) in any directory without cloning the repository, modifying the current directory, moving files, or downloading optional models:

```bash
uvx smart-autosorter scan --preset demo --decline-ai-consent --no-color
```

Expected output:

```text
Scanned 11 file(s) in '.../.autosorter/demo_workspace'. No files were moved.
Would move 11 file(s) into 19 folder(s) in '.../.autosorter/demo_workspace':
Dev/
  Patches/
    demo_dev_release.patch  [RULE: pattern "*.patch"]
HR/
  Handbooks/
    demo_hr.txt  [RULE: keyword "employee handbook"]
Installers/
  demo_setup_bundle.txt  [RULE: keyword "setup"]
Legal/
  Confidential/
    demo_legal.txt  [RULE: keyword "confidential agreement"]
Media/
  Audiobooks/
    demo_downloads_audio.txt  [RULE: keyword "audiobook"]
  Screenshots/
    Screenshot_2026-02-14.txt  [RULE: pattern "Screenshot*"]
Medical/
  Insurance_Claims/
    demo_health.txt  [RULE: keyword "insurance claim"]
Miscellaneous/
  empty.txt  [EXTRACTION: EMPTY]  [RULE: fallback]
Personal/
  Vehicles/
    demo_personal.txt  [RULE: keyword "registration"]
Taxes/
  1099/
    demo_finance.txt  [RULE: keyword "1099"]
Work/
  Reports/
    demo_tech.txt  [RULE: keyword "quarterly report"]
```

Run the demo sort end-to-end, then roll every move back with `undo --latest`:

```bash
sortify --demo --decline-ai-consent --no-color
sortify undo --latest
```

Ready for interactive mode or a real folder?

```bash
sortify                            # launch the Textual TUI
sortify sort ~/Downloads --dry-run # preview a real folder without moving files
sortify sort ~/Downloads           # sort a real folder in place
sortify undo --latest              # roll back the most recent sort session
```

> [!TIP]
> Always test new rules or folder layouts with `sortify scan <dir>` or `sort <dir> --dry-run` first. If you change your mind after a real run, `sortify undo --latest` replays the move ledger in reverse.

For step-by-step offline CLI workflows in isolated temporary workspaces, see the workflow cookbooks:

- [Downloads Cleanup and Safe Rollback](docs/tutorials/cookbook_downloads_cleanup.md)
- [Rule Migration and Export](docs/tutorials/cookbook_rule_migration.md)
- [Background Daemon Monitoring](docs/tutorials/cookbook_daemon_monitoring.md)

<details>
<summary>Install from source (contributors)</summary>

Clone the repository and install with [uv](https://docs.astral.sh/uv/) (uv reads `.python-version` and installs Python 3.12 automatically):

```bash
git clone https://github.com/fderuiter/sortify.git
cd sortify
uv sync --all-groups
uv run sortify --help
```

</details>

<details>
<summary>All 12 CLI subcommands</summary>

| Subcommand | What it does |
|---|---|
| `sort` | Scan, plan, verify, and move files (`--dry-run` previews without moving) |
| `scan` | Print the proposed folder tree without moving any files |
| `undo` | Roll back a full session (`--latest`, `--session-id`) or specific files |
| `rules` | Manage routing rules (`list`, `add`, `remove`, `enable`, `disable`, `import`, `export`, `templates`) |
| `quarantine` | Inspect, process, release, or dismiss compliance-quarantined files |
| `review` | Inspect and resolve held ambiguous files in the local review queue (`list`, `approve`, `move`, `dismiss`) |
| `ledger` | Inspect, reconcile, retry, purge, or export move transaction records |
| `daemon` | Start, stop, or run the background folder-watching daemon |
| `diagnostics` | Export scrubbed diagnostic logs or inspect local environment health (`export`, `doctor`) |
| `drop` | Stage files into the drop-zone workflow |
| `model` | Check status, download, SHA-256 verify, or remove local ONNX model weights |
| `config` | Inspect or update layered configuration values |

Run `sortify <subcommand> --help` for flags, profiles (`--profile`), and `--json` output options.

</details>

<details>
<summary>Optional ML extras (OCR, audio transcription, embeddings, local LLM naming)</summary>

Core installs handle `.txt`, `.md`, `.rst`, `.log`, `.docx`, `.pptx`, `.odt`, `.rtf`, `.eml`, `.csv`, `.tsv`, `.json`, `.yaml`, `.yml`, `.html`, `.htm`, `.xml`, `.xlsx`, `.xls`, and `.pdf` with TF-IDF clustering.

To add image OCR (`.png`, `.jpg`, `.jpeg`, `.bmp`, `.tiff`, `.webp` via offline EasyOCR), audio transcription (`.mp3`, `.wav`, `.m4a` via Whisper + `ffmpeg` on `PATH`), ONNX sentence embeddings, and local LLM folder naming:

```bash
uv tool install 'smart-autosorter[ml]'
# or with pipx:
pipx install 'smart-autosorter[ml]' --pip-args="--extra-index-url https://download.pytorch.org/whl/cpu"
# or from a source checkout:
uv sync --all-groups --extra ml
```

If you install the `ml` extra directly with `pip` on Linux or Windows, pass `--extra-index-url https://download.pytorch.org/whl/cpu` because `pip` ignores `tool.uv.sources` in `pyproject.toml`:

```bash
pip install --extra-index-url https://download.pytorch.org/whl/cpu 'smart-autosorter[ml]'
```

EasyOCR looks for local `.pth` weights in `~/.EasyOCR/model` or `EASYOCR_MODULE_PATH`.

</details>

<details>
<summary>Layered configuration and environment variables</summary>

Settings resolve in order from lowest to highest precedence:

1. Built-in defaults in `app/config.py` (`app/config_schema.json`)
2. `SORTIFY_`-prefixed environment variables or `~/.autosorter/.env`
3. `~/.autosorter/settings.json` (or `--profile <name>` / `--settings-file <path>`)
4. CLI flags (such as `--max-folders`, which caps folders per level and defaults to `12`)

In headless or CI environments without a desktop keyring daemon, set `PYTHON_KEYRING_BACKEND=keyring.backends.fail.Keyring` to skip keyring discovery upfront and use the permission-restricted local key file.

</details>

## Architecture

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/architecture-flow.svg" />
  <source media="(prefers-color-scheme: light)" srcset="docs/assets/architecture-flow.svg" />
  <img alt="Sortify local-first sorting pipeline architecture" src="docs/assets/architecture-flow.svg" width="100%" />
</picture>

> [!NOTE]
> First run prompts for consent before downloading the optional ~80 MB ONNX embedding model from Hugging Face. Pass `--decline-ai-consent` to stay completely offline with TF-IDF clustering.

### Repository Map

| Path | Responsibility |
|---|---|
| `app/main.py` | CLI entry point, global flags, and subcommand dispatch |
| `app/cli/` | Subcommand handlers (`rules`, `quarantine`, `ledger`, `undo`, `model`, `daemon`, `diagnostics`, `review`) |
| `app/core/` | Pipeline composition root, scanning, extraction, clustering, verifier, mover, ledger, SQLCipher DB, crypto, daemon |
| `app/ui/` | Textual terminal UI, modals, accessibility catalog, and notifications |
| `app/plugins/` | Bundled compliance plugins (clinical TMF/ISF) |
| `app/config.py` | Pydantic settings model paired with `app/config_schema.json` |
| `scripts/` | Build, docs generation, diagram toolchain, asset capture, and repository validators |
| `tests/` | Pytest suite including deterministic Textual SVG snapshots under `tests/snapshots/` |
| `examples/rules/` | Sample rule packs for Sortify JSON v2, Hazel, DropIt, and Organize |
| `docs/` | MkDocs documentation source, ADRs, workflow cookbooks, tutorials, and runbooks |

Browse the full searchable documentation at [fderuiter.github.io/sortify](https://fderuiter.github.io/sortify/), or read the source guides under `docs/`: [Architecture & Internals](docs/architecture.md), [Architecture Decision Records](docs/adr/0001-local-first-no-cloud-processing.md), [User Guide](docs/user_guide.md), [Keyboard Shortcuts](docs/keyboard_shortcuts.md), [Administrator Guide](docs/admin_guide.md), and [Troubleshooting](docs/troubleshooting.md).

## Roadmap and Status

Sortify is at `0.1.0` (Alpha). Tagged releases publish the `smart-autosorter` package to PyPI via OIDC Trusted Publishing (`.github/workflows/pypi.yml`) and self-contained Windows, Linux, and macOS archives (`smart-autosorter-<OS>`) with SHA-256 checksums, provenance attestations, and SBOMs on [GitHub Releases](https://github.com/fderuiter/sortify/releases) (`.github/workflows/release.yml`).

Current focus areas:

- Hardening cross-platform file moves, ledger reconciliation, and quarantine workflows across Windows, macOS, and Linux
- Expanding rule import/export packs (Sortify JSON, Hazel, DropIt INI, organize YAML) and starter templates
- Keeping local-only TF-IDF and optional ONNX/OCR paths fast with strict branch coverage floors on data-safety modules

## Contributing

Contributions are welcome. New contributors can start with the [5-Minute Quickstart](CONTRIBUTING.md#5-minute-quickstart) and [First PR and Good First Issues](CONTRIBUTING.md#first-pr-and-good-first-issues) track in [CONTRIBUTING.md](CONTRIBUTING.md). The short version:

```bash
uv sync --all-groups
uv run python scripts/install_git_hooks.py
uv run pytest -m "not slow"
```

### Security and Privacy

Documents are processed locally on your machine. Network access is restricted to the optional consented model download and its Hugging Face security-advisory lookup; see [PRIVACY.md](PRIVACY.md) for details and [SECURITY.md](SECURITY.md) to report a vulnerability.

---

<div align="center">
  <p>Licensed under the <a href="LICENSE">GNU General Public License v3.0</a> (<code>SPDX-License-Identifier: GPL-3.0-only</code>).</p>
</div>
