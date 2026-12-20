# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## [Unreleased]

## [0.1.0] - 2026-12-15

### Added

- **Safety-first moves & verifiable undo:** non-destructive exclusive moves with
  pre-move SHA-256 verification and overwrite parking, an append-only
  transactional SQLite Move Ledger (`Ctrl+Z` / `sortify undo --latest`,
  two-stage and selective rollback, startup crash recovery), VFS pre-flight
  validation with HTML/JSON audit reports, byte-verified deduplication with OS
  Trash handoff, and workspace safeguards (per-folder locks, symlink/junction
  protection, root repository guards, and active-download skipping).
- **Interactive Terminal UI (Textual):** dual-pane folder tree with Vim
  keybindings, real-time filtering, side-by-side path diffs, inline rule
  explanations, `Ctrl+K` command palette, modals (DropZone, History timeline,
  Audit Report, Quarantine Vault, Active Rule Manager, Model Manager, Shortcut
  Cheat Sheet), guided onboarding wizard with sample corpus playground,
  multi-root workspaces and profiles, and WCAG 2.1 accessibility.
- **Unified CLI & background daemon:** scriptable `sortify` / `smart-autosorter`
  CLI (`scan`, `sort`, `undo`, `drop`, `rules`, `daemon`, `config`) with tree
  previews, structured JSON output, `--dry-run` / `--yes` guards, and consistent
  exit codes, plus a continuous Watchdog daemon with authenticated local IPC,
  hot-reloaded settings, live activity ring buffer, scheduled sweeps, and OS
  autostart integration.
- **Rule engine, renaming & migration:** deterministic boolean condition groups
  across extensions, keywords, regex, dates, file sizes, and extracted metadata,
  rule-driven unarchiving and pattern-token renaming, rule importers/exporters
  for Hazel, DropIt, TagSpaces, and `organize` (YAML), and an extensible
  `PluginRegistry` (including `clinical_compliance`).
- **Local-first, opt-in AI & content extraction:** lightweight offline core
  using heuristic, lexical, and pure-NumPy TF-IDF/KMeans clustering, optional
  `[ml]` extras (local ONNX semantic embeddings, quantized GGUF generative
  naming with GBNF grammar constraints, Florence-2 / EasyOCR for images and
  scanned PDFs, Whisper + FFmpeg audio transcription), and explicit opt-in AI
  consent with immediate in-memory model unloading on revocation.
- **Privacy, encryption & supply-chain security:** SQLCipher-encrypted local
  SQLite databases with OS keyring key storage and key audit ledger,
  network-sandboxed background workers with host allowlists and fail-closed
  security advisory checks, opt-in Sensitivity Quarantine Vault with PII/secret
  scrubbing, `SORTIFY_*`-scoped `pydantic-settings` configuration, and
  verifiable releases via PyPI Trusted Publishing (OIDC), CycloneDX SBOMs,
  SHA-256 checksums, and build provenance attestations.

### Changed

- **Breaking:** `quarantine process`, `quarantine release`, and `quarantine dismiss`
  now exit with code `3` (instead of `0`) on `partial_success` batches, aligning
  all batch CLI commands (`sort`, `drop`, `quarantine`, `ledger retry`, and
  `--demo`) on one shared exit code contract (`0` = `success`, `3` =
  `partial_success`, `1` = `failed`, `2` = usage error).
- **Breaking:** settings are read only from `SORTIFY_`-prefixed environment
  variables (for example `SORTIFY_MAX_FOLDERS=9` instead of `MAX_FOLDERS=9`),
  and a `.env` file is read only from the app directory (`~/.autosorter/.env`
  or `$AUTOSORTER_APP_DIR/.env`), never from the current working directory.
  Values from the environment are no longer written to `settings.json`.
  Rename any unprefixed variables you set. (#736)
