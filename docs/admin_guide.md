---
description: Generated Sortify administrator guide covering typed configuration parameters, environment variables, defaults, and CLI options.
---

# Administrator Guide

This document is automatically generated. Do not edit manually.

## Configuration Parameters

The following parameters are extracted directly from the application's configuration schema (`app.config.Settings`). Set them with `sortify config --set NAME VALUE`, in `~/.autosorter/settings.json`, or as an environment variable with the `SORTIFY_` prefix (for example `SORTIFY_MAX_FOLDERS`). For recovering interrupted sorting sessions, reconciling headless transaction ledgers, or resolving stale lock files, see the [Ledger Reconciliation Runbook](runbooks/ledger_reconciliation.md).

### `CONTEXTUAL_RENAMING`
- **Type**: `bool`
- **Default**: `False`

Whether to rename sorted files using extracted document context and dates during plan generation.

### `AI_ASSISTED_NAMING`
- **Type**: `bool`
- **Default**: `False`

Whether to rank semantic file keyphrases using local ONNX embeddings independently of SORTING_STRATEGY (requires AI consent and the optional 'ml' extra).

### `RENAME_PATTERN`
- **Type**: `str`
- **Default**: `''`

Optional default rename pattern template applied to sorted files even when contextual renaming is disabled (for example '{date}_{stem}{extension}' or '{date}_{keywords}_{stem}'; supports {date}, {year}, {month}, {day}, {category}, {seq}, {sequence}, {extension}, literal source {stem} / {original}, and extracted {keywords} placeholders).

### `PRESERVE_HIERARCHY`
- **Type**: `bool`
- **Default**: `False`

Whether to retain relative source subfolder structure beneath generated destination category directories.

### `SCAN_MAX_DEPTH`
- **Type**: `int`
- **Default**: `0`
- **Allowed**: >= 0, <= 20

Maximum subfolder recursion depth when scanning directories (integer from 0 to 20 levels; 0 scans top-level files only).

### `MAX_FOLDERS`
- **Type**: `int`
- **Default**: `12`
- **Allowed**: > 0, <= 50

Maximum number of category folders generated per clustering level (integer from 1 to 50 folders).

### `MAX_WORKERS`
- **Type**: `int`
- **Default**: `4`
- **Allowed**: > 0, <= 64

Maximum number of concurrent worker threads or processes used for file extraction and move operations (integer from 1 to 64 workers). Requires restarting a running daemon for changes to resize its worker pool.

### `MAX_DEPTH`
- **Type**: `int`
- **Default**: `5`
- **Allowed**: > 0, <= 10

Maximum directory recursion depth for hierarchical clustering and folder generation (integer from 1 to 10 levels).

### `MAX_FEATURES`
- **Type**: `int`
- **Default**: `3`
- **Allowed**: > 0, <= 10

Maximum number of top TF-IDF keyword terms combined when naming generated cluster folders (integer from 1 to 10 terms).

### `CLEANUP_EMPTY_FOLDERS`
- **Type**: `bool`
- **Default**: `True`

Whether to automatically remove empty source subdirectories after file moves complete.

### `IGNORED_DIRS`
- **Type**: `list[str]`
- **Default**: `[]`

List of relative directory names or wildcard glob patterns (such as 'vendor/', 'build*/', or 'Archive/**') excluded from recursive scanning, folder category discovery, daemon watching, and empty-folder cleanup. Absolute paths and '..' traversal segments are rejected.

### `PROTECT_PROJECT_DIRS`
- **Type**: `bool`
- **Default**: `True`

Whether to automatically skip and protect code project directories containing sentinel markers ('.git', 'pyproject.toml', 'package.json', 'Cargo.toml', 'go.mod', 'node_modules', or 'venv') during recursive scans and empty-folder cleanup.

### `RESPECT_SORTIFYIGNORE`
- **Type**: `bool`
- **Default**: `True`

Whether to load and honor '.sortifyignore' exclusion patterns within scanned workspaces during directory traversal, daemon watching, and cleanup.

### `SPEAK_ANNOUNCEMENTS`
- **Type**: `bool`
- **Default**: `False`

Whether to emit spoken accessibility announcements in the terminal UI when screen-reader feedback is enabled.

### `ENABLE_CHARACTER_KEY_SHORTCUTS`
- **Type**: `bool`
- **Default**: `True`

Whether single-character keyboard shortcuts (such as 'R' to reassign) are active in the terminal UI when text inputs are not focused.

### `KEYWORD_RULES`
- **Type**: `dict`
- **Default**: `{}`

Mapping of lowercase keyword strings to relative target folder paths. Target paths are validated to forbid absolute paths, '..' traversal segments, OS-reserved device names, illegal characters (<, >, :, ", |, ?, *), and trailing spaces or periods.

### `DISABLED_KEYWORD_RULES`
- **Type**: `dict`
- **Default**: `{}`

Mapping of temporarily disabled keyword strings to relative target folder paths, preserving path mappings while inactive and enforcing the same relative target path validation as KEYWORD_RULES.

### `LEARNED_RULES`
- **Type**: `dict`
- **Default**: `{}`

Mapping of user-corrected keyword patterns to relative target folder paths learned from interactive reassignments, validated with the same relative path rules as KEYWORD_RULES.

### `DISABLED_LEARNED_RULES`
- **Type**: `dict`
- **Default**: `{}`

Mapping of temporarily disabled learned keyword patterns to relative target folder paths, preserving separator-normalized learned rule semantics while inactive and enforcing the same relative target path validation as LEARNED_RULES.

### `EXTENSION_CATEGORIES`
- **Type**: `dict`
- **Default**: `{}`

Custom mapping of file extensions to relative category folder paths (or category folder paths to lists of file extensions) used for fallback file-type routing.

### `DISABLED_EXTENSION_CATEGORIES`
- **Type**: `dict`
- **Default**: `{}`

Mapping of temporarily disabled or staged extension category rules, preserving extension-to-folder mappings while inactive and enforcing the same validation as EXTENSION_CATEGORIES.

### `FOLDER_RULE_SCOPES`
- **Type**: `dict`
- **Default**: `{}`

Mapping of canonicalized workspace folder paths to per-folder rule scope dictionaries containing optional KEYWORD_RULES, DISABLED_KEYWORD_RULES, LEARNED_RULES, DISABLED_LEARNED_RULES, EXTENSION_CATEGORIES, DISABLED_EXTENSION_CATEGORIES, POLICIES, DELETED_KEYWORD_RULES, DELETED_LEARNED_RULES, DELETED_EXTENSION_CATEGORIES, and DELETED_POLICIES entries, all validated against relative target path, policy, and suppression tombstone constraints.

### `POLICIES`
- **Type**: `list[PolicyRule]`
- **Default**: `[]`

Ordered list of typed PolicyRule dictionaries evaluated from highest integer priority to lowest across 12 rule types ('keyword', 'pattern', 'override', 'action', 'compliance', 'unarchive', 'duplicate', 'age', 'modified_date', 'created_date', 'exif_date', 'size'), optional rename_pattern templates, 6 lifecycle actions ('archive', 'retain', 'quarantine', 'redact', 'unarchive', 'trash'), and 8 post-unarchive actions; warns when higher-priority rules shadow lower-priority rules.

### `VISUAL_TIMEOUT`
- **Type**: `int`
- **Default**: `30`
- **Allowed**: > 0

Per-file timeout in seconds (> 0) for visual OCR and vision model extraction before aborting visual analysis on a document.

### `AUDIO_TIMEOUT`
- **Type**: `int`
- **Default**: `120`
- **Allowed**: > 0

Per-file timeout in seconds (> 0) for audio transcoding (FFmpeg) and Whisper transcription before terminating child subprocesses.

### `IMAGE_MAX_DIMENSION`
- **Type**: `int`
- **Default**: `1000`
- **Allowed**: > 0

Maximum width or height in pixels (> 0) to which images are downscaled while preserving aspect ratio prior to OCR or vision inference.

### `PDF_TEXT_DENSITY_THRESHOLD`
- **Type**: `int`
- **Default**: `50`
- **Allowed**: >= 0

Minimum average extracted character count per PDF page (>= 0 characters) below which a PDF is treated as scanned and routed to OCR fallback.

### `MODEL_THREADS`
- **Type**: `int`
- **Default**: `2`
- **Allowed**: >= 1, <= 32

Number of CPU threads allocated per local ML/ONNX/GGUF model inference worker (integer from 1 to 32 threads).

### `GRAMMAR_CACHE_SIZE`
- **Type**: `int`
- **Default**: `16`
- **Allowed**: > 0, <= 256

Maximum number of compiled GBNF grammar definitions cached in memory for constrained generative naming (integer from 1 to 256 entries).

### `SNAPSHOT_RETENTION_DAYS`
- **Type**: `int`
- **Default**: `30`
- **Allowed**: > 0

Number of days (> 0) to retain historical sorting session records and rollback snapshots before automatic pruning.

### `PROTECTED_PATHS`
- **Type**: `list[str]`
- **Default**: `[]`

List of absolute literal directory paths protected from scanning, moving, or modification. Relative paths and wildcard or glob characters ('*', '?', '[', ']') are rejected.

### `AUTO_QUARANTINE_RATINGS`
- **Type**: `list[str]`
- **Default**: `[]`

Opt-in sensitivity severity ratings (such as 'CRITICAL' and 'HIGH') that automatically route detected files into compliance quarantine staging. Defaults to an empty list so automatic sensitivity quarantine is disabled until enabled.

### `QUARANTINE_DIR_NAME`
- **Type**: `str`
- **Default**: `'_Compliance_Quarantine'`

Directory name created inside the workspace for staging quarantined compliance files.

### `PROXY`
- **Type**: `str`
- **Default**: `''`

Outbound network proxy URI used for model downloads and security advisory checks. Kept cleartext in memory during runtime, encrypted at rest in settings.json with an 'enc:' prefix (auto-migrating legacy plaintext values), and replaced with '<DECRYPTION_FAILED>' in memory if decryption fails without overwriting persisted ciphertext.

### `MODEL_URL`
- **Type**: `str`
- **Default**: `'https://huggingface.co/Xenova/all-MiniLM-L6-v2/resolve/main/onnx/model.onnx'`

HTTPS source URL used to download verified ONNX embedding model weights (defaults to the official Hugging Face Hub ONNX artifact; supports allowlisted corporate mirrors).

### `SECURITY_ADVISORY_ENDPOINT`
- **Type**: `str`
- **Default**: `'https://huggingface.co/api/models'`

HTTPS endpoint queried for model repository security metadata and published advisories before downloading or loading weights (defaults to Hugging Face Hub models API; supports custom HTTPS mirrors).

### `TRUSTED_MODEL_HOSTS`
- **Type**: `list[str]`
- **Default**: `[]`

Additional trusted HTTPS hostnames permitted for model downloads and security advisory mirror queries alongside 'huggingface.co' and 'hf.co'. IP literals, private or loopback addresses, and non-HTTPS schemes remain blocked.

### `SECURITY_ADVISORY_CACHE_TTL`
- **Type**: `int`
- **Default**: `3600`
- **Allowed**: >= 1

Time-to-live in seconds (>= 1 second) for cached security advisory responses before re-querying the advisory endpoint.

### `SECURITY_ADVISORY_FALLBACK_POLICY`
- **Type**: `str`
- **Default**: `'strict'`
- **Allowed**: `strict`, `permissive`

Fallback behavior when the security advisory endpoint is unreachable: 'strict' refuses to load unverified models, whereas 'permissive' allows loading.

### `OCR_GPU_ENABLED`
- **Type**: `bool`
- **Default**: `False`

Whether to enable GPU hardware acceleration for EasyOCR and vision extraction workloads when a compatible accelerator is available.

### `AUDIO_GPU_ENABLED`
- **Type**: `bool`
- **Default**: `False`

Whether to enable GPU hardware acceleration for Whisper audio transcription workloads.

### `AUDIO_MAX_WORKERS`
- **Type**: `int`
- **Default**: `2`
- **Allowed**: > 0, <= 64

Maximum number of concurrent worker processes dedicated to audio transcription tasks (integer from 1 to 64 workers; aliased as MAX_AUDIO_WORKERS).

### `PLUGINS`
- **Type**: `list[str]`
- **Default**: `[]`

List of enabled plugin Python module identifiers. Entries must be valid dotted Python identifiers without path or shell characters; explicit dotted module paths must start with 'app.plugins.' or 'sortify_plugin_', and Python standard library or system modules are forbidden.

### `OCR_LANGUAGES`
- **Type**: `str`
- **Default**: `'en'`

Comma-separated list of non-empty OCR language codes (alphanumeric characters and underscores only, such as 'en' or 'ch_sim,en').

### `VISION_ENGINE`
- **Type**: `str`
- **Default**: `'easyocr'`
- **Allowed**: `easyocr`

Visual text extraction backend: 'easyocr' for standard OCR. Legacy 'florence-2' values are automatically normalized to 'easyocr' with a warning.

### `CONFLICT_POLICY`
- **Type**: `str`
- **Default**: `'rename'`
- **Allowed**: `skip`, `rename`, `overwrite`

Resolution strategy when a destination file already exists: 'skip' leaves the source untouched, 'rename' appends a numeric suffix, and 'overwrite' replaces the target.

### `MOVE_ERROR_POLICY`
- **Type**: `str`
- **Default**: `'rollback'`
- **Allowed**: `rollback`, `partial_commit`

Failure handling policy during physical file moves: 'rollback' unwinds the entire batch atomically on error (headless/CLI default), while 'partial_commit' preserves verified moves and records failed items for targeted retry.

### `AMBIGUOUS_ROUTING_POLICY`
- **Type**: `str`
- **Default**: `'hold_in_place'`
- **Allowed**: `hold_in_place`, `prompt`, `move_to_folder`

Policy for ambiguous or low-confidence files during sorting: 'hold_in_place' keeps uncertain files at their original paths and queues them in the local review queue (default), 'prompt' asks interactively when possible (falling back to 'hold_in_place' during unattended runs), and 'move_to_folder' restores legacy moves into literal Review Required or Miscellaneous folders.

### `DUPLICATE_ACTION`
- **Type**: `str`
- **Default**: `'off'`
- **Allowed**: `off`, `review`, `skip`, `stage`, `trash`

Handling mode for exact byte-identical duplicate clusters during scan and sort: 'off' treats copies normally, 'review' prompts in interactive TUI, 'skip' excludes redundant copies, 'stage' displaces copies into .sortify_duplicates/<session_id>/ for undo, and 'trash' stages verified copies for OS Trash disposal.

### `DETECT_ORIGINAL_BY`
- **Type**: `str`
- **Default**: `'first_seen'`
- **Allowed**: `first_seen`, `name`, `created`, `lastmodified`, `-first_seen`, `-name`, `-created`, `-lastmodified`

Selector used to choose the surviving original file in each byte-identical duplicate cluster ('first_seen', 'name', 'created', 'lastmodified', or '-' reverse order variants).

### `SORTING_STRATEGY`
- **Type**: `str`
- **Default**: `'default'`

Document clustering and taxonomy strategy identifier (for example 'default' TF-IDF/ONNX semantic clustering, 'generative' local GGUF folder naming via GENERATIVE_NAMING_PATH, 'clinical_tmf', or 'clinical_isf').

### `CLINICAL_SMART_RENAMING`
- **Type**: `bool`
- **Default**: `False`

Whether clinical sorting strategies standardize filenames using Trial Master File (TMF/ISF) study, artifact, and date metadata.

### `CLINICAL_GENERATE_AUDIT_REPORT`
- **Type**: `bool`
- **Default**: `True`

Whether clinical compliance runs automatically generate a regulatory audit trail report upon completion.

### `CLINICAL_SUPPRESS_DUPLICATES`
- **Type**: `bool`
- **Default**: `False`

Whether clinical multi-study ingestion skips copying byte-verified duplicate artifacts instead of creating numbered _1 copies while preserving manifest lineage.

### `COHERENCE_THRESHOLD`
- **Type**: `float`
- **Default**: `0.5`
- **Allowed**: >= 0.0, <= 1.0

Minimum semantic similarity coherence score (float from 0.0 to 1.0) required to group documents into a topic cluster before falling back to Miscellaneous.

### `WATCH_DIRECTORIES`
- **Type**: `list[str]`
- **Default**: `[]`

List of absolute literal directory paths configured for background watchdog daemon monitoring. Relative paths and wildcard or glob characters ('*', '?', '[', ']') are rejected.

### `DEBOUNCE_DELAY`
- **Type**: `float`
- **Default**: `0.6`
- **Allowed**: > 0.0

Initial filesystem event debounce delay in seconds (> 0.0 and must be <= MAX_DEBOUNCE_DELAY) before the background daemon processes newly modified files.

### `MAX_DEBOUNCE_DELAY`
- **Type**: `float`
- **Default**: `5.0`
- **Allowed**: > 0.0

Maximum ceiling in seconds (> 0.0 and must be >= DEBOUNCE_DELAY) that bursty filesystem events can defer daemon batch processing.

### `MAX_QUEUE_CAPACITY`
- **Type**: `int`
- **Default**: `1000`
- **Allowed**: > 0

Maximum number of pending filesystem events (> 0 items) buffered in the background daemon priority queue before backpressure applies. Requires restarting a running daemon for changes to resize its event queue.

### `DEDUP_WINDOW`
- **Type**: `float`
- **Default**: `0.5`
- **Allowed**: >= 0.0

Time window in seconds (>= 0.0 seconds) used by the daemon watcher to coalesce duplicate filesystem events for the same path.

### `RECONCILIATION_INTERVAL`
- **Type**: `float`
- **Default**: `30.0`
- **Allowed**: > 0.0

Periodic interval in seconds (> 0.0 seconds) between background daemon sweeps for missed files and incomplete ledger transactions.

### `WORKER_TIMEOUT`
- **Type**: `float`
- **Default**: `300.0`
- **Allowed**: >= 0.0

Maximum execution time in seconds (>= 0.0 seconds) allowed for background extraction, clustering, or forensic quarantine scan workers before timing out.

### `DAEMON_DESKTOP_NOTIFICATIONS_ENABLED`
- **Type**: `bool`
- **Default**: `True`

Whether background daemons and scheduled sweeps dispatch native OS desktop alerts on quarantine holds, worker errors, and failed sweeps. Changes take effect without restarting running daemons.

### `DAEMON_DESKTOP_NOTIFICATION_LEVEL`
- **Type**: `str`
- **Default**: `'warning'`
- **Allowed**: `info`, `warning`, `error`

Minimum severity threshold for background OS desktop alerts ('info', 'warning', or 'error'). 'warning' alerts on quarantine holds and errors, 'error' alerts only on errors and failures, and 'info' includes all alerts. Changes take effect without restarting running daemons.

### `TABULAR_MAX_SHEETS`
- **Type**: `int`
- **Default**: `10`
- **Allowed**: > 0

Maximum number of workbook sheets (> 0 sheets) sampled per spreadsheet during tabular text extraction (aliased as MAX_SPREADSHEET_SHEETS).

### `TABULAR_MAX_ROWS`
- **Type**: `int`
- **Default**: `10000`
- **Allowed**: > 0

Maximum number of rows (> 0 rows) read per sheet or CSV file during tabular text extraction (aliased as MAX_SPREADSHEET_ROWS).

### `TABULAR_MAX_CHARACTERS`
- **Type**: `int`
- **Default**: `50000`
- **Allowed**: > 0

Maximum total extracted character budget (> 0 characters) retained per tabular document (aliased as MAX_SPREADSHEET_CHARACTERS).

### `IGNORED_EXTENSIONS`
- **Type**: `list[str]`
- **Default**: 8 built-in entries (see `app/config.py`)

List of temporary or incomplete file extensions skipped during scanning and daemon watching (non-empty strings normalized with a leading '.', such as '.tmp').

### `AI_CONSENT_GRANTED`
- **Type**: `bool | None`
- **Default**: `None`

User consent state for local AI model downloads and semantic vector indexing: true (granted), false (declined; unloads models and scrubs vectors), or null (not yet prompted).

### `GENERATIVE_MODEL_PATH`
- **Type**: `str`
- **Default**: `''`

Optional local filesystem path to a GGUF model file or directory for generative folder naming (checked before the GENERATIVE_NAMING_PATH environment variable; leave empty to use env or managed bundle defaults).

### `EASYOCR_MODEL_DIR`
- **Type**: `str`
- **Default**: `''`

Optional local directory containing pre-downloaded EasyOCR .pth weight files (checked before EASYOCR_MODULE_PATH and ~/.EasyOCR/model; EasyOCR always runs strictly offline with download_enabled=False).

### `WHISPER_CMD`
- **Type**: `str`
- **Default**: `''`

Optional Whisper CLI executable name or local binary path for audio transcription (defaults to 'whisper' resolved on system PATH when empty).

### `FFMPEG_PATH`
- **Type**: `str`
- **Default**: `''`

Optional FFmpeg executable name or local binary path for audio transcoding (defaults to 'ffmpeg' resolved on system PATH when empty).

### `LOG_FILE`
- **Type**: `str`
- **Default**: `'~/.autosorter/autosorter.log'`

Filesystem path to the primary rotating application log file (non-empty string; defaults to 'autosorter.log' inside the app directory).

### `STOP_WORDS`
- **Type**: `set[str]`
- **Default**: 165 built-in entries (see `app/config.py`)

Set of common noise and file-extension tokens excluded during TF-IDF keyword extraction and cluster folder naming.

## Precedence Rules

The application evaluates configuration parameters using a strict precedence hierarchy to determine how settings interact. The priority is applied as follows, from highest to lowest:

1. **Command-Line Flags:** Flags such as `--max-folders`, `--strategy` and `--conflict-policy` override every other source for that run only.
2. **Local Settings File (`~/.autosorter/settings.json`):** Parameters defined here override environment variables and default properties.
3. **Environment Variables (or the app directory's `.env` file):** Configuration schema fields in `Settings` use the `SORTIFY_` prefix (for example `SORTIFY_MAX_FOLDERS=9`), while dedicated runtime control variables (such as `SORTIFY_AI_CONSENT`, `AUTOSORTER_APP_DIR`, and `NON_INTERACTIVE`; see [Runtime Environment Variables](#runtime-environment-variables)) control process startup, UI guards, and offline model paths. A `.env` file is read only from the app directory (`~/.autosorter/.env`, or `$AUTOSORTER_APP_DIR/.env`), never from the current working directory. Values from the environment apply to each run but are not written to `settings.json`, so they keep working until the setting is changed explicitly.
4. **Default Parameters:** Base defaults are used as fallbacks if a setting is not explicitly defined in the local file or environment.

### Runtime Environment Variables

In addition to `SORTIFY_<SETTING>` overrides for every field in `Settings`, the runtime inspects the following environment variables:

| Variable | Source | Behavior |
|---|---|---|
| `SORTIFY_<SETTING>` | `app/config.py` | Per-run override for any `Settings` schema field (for example `SORTIFY_MAX_FOLDERS=9` or `SORTIFY_MAX_WORKERS=8`), read from the environment or `$AUTOSORTER_APP_DIR/.env`. |
| `SORTIFY_AI_CONSENT` | `app/main.py`, `app/ui/tui.py` | Per-run AI consent override (`1`/`true`/`yes`/`on` grants consent; `0`/`false`/`no`/`off` declines consent). CLI `--accept-ai-consent` and `--decline-ai-consent` flags take higher precedence. |
| `AUTOSORTER_APP_DIR` | `app/config.py`, `app/core/path_utils.py` | Overrides the application configuration and state directory (default `~/.autosorter`), relocating `settings.json`, `.env`, SQLite databases, and logs. |
| `NON_INTERACTIVE` | `app/main.py`, `app/ui/tui.py` | When set to `1`, `true`, `yes`, or `on`, enables headless non-interactive mode, bypasses the onboarding wizard, and defaults unset `AI_CONSENT_GRANTED` to `False`. |
| `NO_COLOR` | `app/main.py` | When non-empty, disables ANSI color codes and rich terminal styling across CLI output (equivalent to `--no-color`). |
| `FORCE_TUI` | `app/ui/tui.py` | When non-empty, bypasses the interactive TTY check (`isatty()`) when launching the Textual TUI in non-TTY streams. |
| `IGNORE_TERMINAL_SIZE` | `app/ui/tui.py` | When non-empty, bypasses the minimum `80x24` terminal dimension check during TUI startup. |
| `LITE_BUILD` | `app/core/verifier.py` | When set to `1`, marks packaged or sandboxed execution as a lite distribution so missing optional ML dependencies (`torch`, `easyocr`) fall back cleanly instead of failing startup verification. |
| `EASYOCR_MODULE_PATH` | `app/core/verifier.py`, `app/core/model_registry.py` | Custom base directory containing the `model/` folder for offline EasyOCR weights (`craft_mlt_25k.pth`, `english_g2.pth`) when `offline_bundle/easyocr` is absent. |
| `SMART_AUTOSORTER_MODELS_ZIP` | `app/core/offline_loader.py` | Explicit file path override pointing to a sidecar `smart-autosorter-models.zip` offline model archive. |
| `MODELS_ZIP_PATH` | `app/core/offline_loader.py` | Alternate environment variable pointing to a sidecar `smart-autosorter-models.zip` offline model archive. |
| `<MODEL_ID>_PATH` / `MODEL_PATH` | `app/core/offline_loader.py` | Highest-precedence directory override for resolving a specific offline model bundle (for example `GENERATIVE_NAMING_PATH` or `MODEL_PATH`). |
| `DEBUG` / `PROMPT_DUMP_FILE` | `app/core/analyzer_strategies.py` | Diagnostic controls enabling debug mode (`1`/`true`/`yes`/`on`) and optional generative prompt dumping when `DEBUG` is active. |

## Dynamic Configuration Saves

System settings modified during runtime are dynamically saved to the local JSON configuration file (`~/.autosorter/settings.json`) located in the user's home directory. To ensure stability and prevent excessive disk writes, these dynamic changes are saved with a short debounced delay of 0.5 seconds.

## Compliance Policies & Routing Rules

### Policy Evaluation Flowchart

![Policy Evaluation Flowchart](assets/diagrams/policy_evaluation_flow.svg)

### Rule Syntax & Types

Each entry in `POLICIES` follows the typed `PolicyRule` schema in `app/config_schema.json`:

- **Required keys**: `type` (`str`), `expression` (non-empty `str`), `target_path` (relative `str`, supporting `{year}`, `{month}`, `{day}`, `{date}`, and `{category}` placeholders), and `priority` (`int`).
- **Optional keys**: `halting` (`bool`, default `false`), `enabled` (`bool`, default `true`), `action` (`str`), `detect_original_by` (`str`, default `'first_seen'`), `rename_pattern` (`str`, optional filename template supporting `{date}`, `{year}`, `{month}`, `{day}`, `{category}`, `{original}`, `{stem}`, `{extension}`, and `{seq}`), and `post_unarchive_action` (`str`, with legacy aliases `post_action` and `archive_action` accepted when loading existing `settings.json` files).

Compliance and routing policies support all **12** rule `type` values:

- **`keyword`**: Case-insensitive substring match against the filename and extracted document text (or the filename alone when a preliminary status match is present; expressions `'secret'` and `'credential'` invoke credential/secret scanning across the path and text).
- **`pattern`**: Case-insensitive substring or glob match against the **lowercase filename (`os.path.basename(file_path).lower()`) only**—does not inspect extracted document text.
- **`override`**: Case-insensitive match against the **lowercase filename or full file path (`file_path.lower()`)**—does not inspect extracted document text, allowing deterministic path-level routing overrides.
- **`action`**: Lifecycle directive rule evaluated via case-insensitive substring matching against the filename and extracted document text.
- **`compliance`**: Regulatory and sensitivity rule evaluated via case-insensitive substring matching against the filename and extracted document text (plus secret detection when `expression` is `'secret'` or `'credential'`).
- **`unarchive`**: Archive ingestion rule evaluated via case-insensitive substring matching against the filename and extracted document text to trigger archive extraction workflows.
- **`duplicate`**: Exact byte-verified duplicate rule matching redundant copies in verified clusters (`'*'` matches all duplicates, glob masks match filenames, and `detect_original_by` selects the surviving original across `'first_seen'`, `'name'`, `'created'`, `'lastmodified'`, and `'-'` reverse variants).
- **`age`**: File age comparison rule evaluated against file modification time (`> 30d`, `>= 6mo`, `< 1y`, `14d..90d`, `older than 30d`, `in the last 7d`).
- **`modified_date`**: File modification date comparison rule (`< 2025-01-01`, `>= 2024-06-01`, `2024-01-01..2024-12-31`, `older than 90d`, `in the last 14d`).
- **`created_date`**: Filesystem creation/birth timestamp comparison rule supporting the same ISO date, range, and relative duration expressions as `modified_date`.
- **`exif_date`**: Embedded photo EXIF (`DateTimeOriginal` / `DateTimeDigitized` / `DateTime`) or PDF metadata (`/CreationDate` / `/ModDate`) date comparison rule; gracefully does not match when no embedded date is present.
- **`size`**: File byte-size comparison rule supporting `B`, `KB`/`KiB`, `MB`/`MiB`, `GB`/`GiB`, and `TB`/`TiB` units (`> 50MB`, `<= 500KB`, `1MB..100MB`).

### Lifecycle Actions & Post-Unarchive Directives

When a policy rule specifies an optional `action` key (`PolicyEngine.SUPPORTED_ACTIONS`), it must be one of the **6** supported lifecycle actions:

- **`archive`**: Route or package matching files into designated archive storage.
- **`retain`**: Keep matching files under retention governance at the target destination.
- **`quarantine`**: Intercept and stage matching files in compliance quarantine for forensic review before release.
- **`redact`**: Flag or process matching files through PII/secret redaction handling.
- **`unarchive`**: Safely extract supported `.zip` archives into `target_path` with zip-bomb/size safety checks and enqueue extracted child files for sorting.
- **`trash`**: Stage redundant or matching copies into `.sortify_duplicates/<session_id>/_trash/` after primary move verification for reversible session undo and optional native OS Trash export.

When `action` is set to `'unarchive'`, `post_unarchive_action` controls how the original archive file is handled after extraction and supports **8** values across three behaviors:

- **Delete source archive** (default): `'delete'`, `'remove'`, `'cleanup'`.
- **Relocate source archive** (for example to `post_unarchive_target`): `'move'`, `'archive'`, `'relocate'`.
- **Retain source archive in place**: `'retain'`, `'keep'`.

### Sequential Execution & Priority

Rules are evaluated sequentially, starting from the highest priority value down to the lowest. Because rules are checked in priority order, if a higher-priority rule matches, it will be executed first. This can sometimes result in 'shadowing', where a lower-priority rule never runs because a higher-priority rule has already matched the same conditions. To resolve overlaps, adjust rule priority numbers or make matching conditions more specific.

### Halting Parameters

Each policy includes a 'Halt on mismatch' setting. When active, if a document fails to meet this rule's criteria, the system will immediately stop evaluating any remaining lower-priority rules. This halting behavior is crucial for enforcing strict sequential checks and ensuring that files do not proceed to general classification or AI-based sorting if they fail compliance conditions.

### Path Validation Rules

To ensure system security, stability, and compatibility across operating systems, all target paths must comply with the following strict validation rules:

- **No Absolute Paths**: All target paths must be relative paths and cannot start with leading slashes (such as `/` or `\`).
- **No Directory Traversal**: Paths are blocked from using directory traversal segments (such as `..`) to prevent files from being moved outside of the designated folders.
- **No Illegal Characters**: Target paths must not contain any prohibited characters, including `<`, `>`, `:`, `"`, `|`, `?`, or `*`.

### Configuration Recovery & Troubleshooting

If the system detects invalid fields or syntax errors in the configuration file (`settings.json`), automatic saves are locked. This safeguard prevents overwriting and potentially corrupting your existing settings. While saves are suspended, the application will use temporary default values to prevent crashes.

To resolve a blocked-save state, follow these recovery options:

1. **Check Warning Banners**: Review the detailed list of validation errors displayed under the warning banner in the application settings dialog.
2. **Manually Edit Settings**: Open the local configuration file (`~/.autosorter/settings.json`) and correct the invalid values or formats.
3. **Reset Configuration**: Delete the invalid `settings.json` file or click the reset button to restore default, valid configuration values, which will immediately re-enable automatic saving.
4. **Ledger & Session Recovery**: For recovering interrupted batch sorting sessions or resolving stale transaction records, refer to the dedicated [Ledger Reconciliation Runbook](runbooks/ledger_reconciliation.md).

## Maintenance Scripts and CLI Commands

### `app/main.py`
Main command-line interface for Sortify.

#### Top-Level Usage
```text
usage: sortify [-h] [-q] [--no-color] [--demo] [--smoke-test] [--json]
               [--daemon] [--tui] [--interactive]
               [--accept-ai-consent | --decline-ai-consent] [-y]
               [--defer-model-download] [--prefetch-without-runtime]
               [--skip-wizard] [--non-interactive]
               [--settings-file SETTINGS_FILE | --profile PROFILE]
               [--create-profile] [--duplicates {off,review,skip,stage,trash}]
               [--detect-original-by {first_seen,-first_seen,name,-name,created,-created,lastmodified,-lastmodified}]
               {sort,scan,config,undo,drop,daemon,diagnostics,ledger,model,quarantine,review,rules}
               ...

Sortify: sort a folder of documents into topic
folders, offline. Every move can be undone.

positional arguments:
  {sort,scan,config,undo,drop,daemon,diagnostics,ledger,model,quarantine,review,rules}
                        Available subcommands
    sort                Run document sorting in headless batch processing mode
    scan                Run directory scanning and analysis without moving
                        files
    config              View or update application configuration settings
    undo                Undo sorting operations and manage session history
    drop                Quick file drop triage receiver for target files or
                        directories
    daemon              Launch or control persistent directory-watching daemon
    diagnostics         Export scrubbed diagnostic logs or inspect local
                        environment health
    ledger              Manage transaction ledger entries and automated
                        reconciliation
    model               Inspect, download, verify, or remove local AI model
                        weights
    quarantine          Manage compliance quarantine staging, inspection, and
                        release
    review              Inspect and resolve held ambiguous files in the local
                        review queue
    rules               Manage, import, or export routing rules (global or
                        folder-scoped)

options:
  -h, --help            show this help message and exit
  -q, --quiet           Suppress informational prints and non-essential
                        progress output
  --no-color            Disable ANSI color and style formatting
  --demo                Run interactive CLI demo mode
  --smoke-test          Run automated database smoke test and exit
  --json                Output in structured JSON format
  --daemon              Launch the persistent directory-watching daemon
  --tui                 Launch full-screen Textual TUI interface
  --interactive         Same as --tui
  --accept-ai-consent   Pre-configure AI consent as granted and bypass
                        onboarding wizard
  --decline-ai-consent  Decline AI consent and bypass onboarding wizard
                        (disables AI, scrubs stored document vectors, and
                        purges writable local model caches)
  -y, --yes             Confirm destructive operations (such as revoking AI
                        consent with local artifacts) without prompting
  --defer-model-download
                        Skip automatic AI model download and use local
                        keyword/TF-IDF fallback
  --prefetch-without-runtime
                        Allow downloading ONNX model weights even when
                        optional 'onnxruntime' is not installed
  --skip-wizard         Bypass onboarding wizard modal during startup
  --non-interactive     Run in non-interactive mode and bypass interactive
                        modal dialogs
  --settings-file SETTINGS_FILE
                        Path to an explicit Sortify settings.json file
  --profile PROFILE     Named configuration profile under
                        ~/.autosorter/profiles/<name>.json
  --create-profile      Allow creating a new named profile file if --profile
                        does not exist yet
  --duplicates {off,review,skip,stage,trash}
                        Byte-identical duplicate handling mode (off, review,
                        skip, stage, trash; review requires --tui or
                        --interactive)
  --detect-original-by {first_seen,-first_seen,name,-name,created,-created,lastmodified,-lastmodified}
                        Criterion used to select the surviving original in
                        duplicate clusters

examples:
  sortify                                  open the full-screen TUI
  sortify sort ~/Downloads --dry-run
                                           preview the plan without moving files
  sortify sort ~/Downloads                 sort the folder
  sortify undo --latest                    move the last sort's files back
  sortify undo --list                      list past sorts you can undo

Run 'sortify <command> --help' for a command's options.
```

#### Non-Interactive / Headless Execution Guard

When executing `app/main.py` in non-interactive or detached standard input streams (such as CI automation pipelines or script redirections using `< /dev/null` where `sys.stdin.isatty()` returns `False`):

- **Target Path Auto-Routing**: If a positional target directory path is supplied without an explicit subcommand (e.g. `python3 app/main.py /tmp/docs < /dev/null`), execution is routed to headless batch document sorting (`handle_sort_command`) as a **dry run**: the plan is printed and no files are moved, because nobody is present to confirm it. Use the explicit `sort` subcommand (e.g. `python3 app/main.py sort /tmp/docs`) to move files from scripts or cron.
- **CLI Guidance & Exit Code 2**: If no target directory path or subcommand is supplied (e.g. `python3 app/main.py < /dev/null`), the application outputs CLI usage guidance to `sys.stderr` and exits cleanly with exit code `2`. This prevents non-interactive streams from hanging on terminal UI initialization.
- **Explicit Interface Flag Overrides**: If explicit UI or daemon flags (`--tui`, `--interactive`, `--demo`, `--daemon`) are invoked, the requested interface or background service launcher is executed as explicitly requested.

#### Structured JSON Output, Error Payloads, and Exit Codes

Automation pipelines invoking CLI commands with `--json` can rely on deterministic stream separation, error envelopes, and exit codes:

- **Stream Routing (`stdout` vs `stderr`)**: When `--json` is passed, **both** structured command results and structured error payloads (`emit_cli_error(..., json_mode=True)` and `SortifyArgumentParser.error()`) are emitted to **`sys.stdout`** as UTF-8 JSON objects so callers can parse `stdout` unconditionally. Without `--json`, human-readable errors prefixed with `Error: ` and progress messages are written to **`sys.stderr`**.
- **Error Payload Schema**: JSON errors emit `{"status": "error", "message": "<clean message>"}` (stripping any duplicate leading `'Error: '` prefix) plus command-specific context fields when available (such as `"job_id"` when `quarantine inspect` cannot find a record).
- **Exit Codes**:
  - `0`: Command succeeded (full batch success with `status: 'success'`, or dry-run planning succeeded).
  - `1`: Operational, validation, or runtime failure (missing directories, invalid configuration values, missing records, or batch runs across `sort`, `drop`, `quarantine`, `ledger retry`, `daemon run-all`, `daemon start --all`, `daemon stop|pause|resume --all`, and `--demo` where all items/jobs failed with `status: 'failed'`).
  - `2`: CLI usage or argument validation failure (unrecognized flags, invalid option choices, missing nested `ledger` or `quarantine` subcommand, missing required `<job_id>` / `--job-ids`, or invoking `sortify` with no target path or subcommand on a non-interactive `stdin` stream). Passing `--json` anywhere on the command line formats exit-code `2` parser errors as JSON on `sys.stdout`.
  - `3`: Partial success across batch commands (`sort`, `drop`, `quarantine process`, `quarantine release`, `quarantine dismiss`, `ledger retry`, `daemon run-all`, `daemon start --all`, `daemon stop|pause|resume --all`, and `--demo`) where at least one item/job succeeded and at least one failed (`status: 'partial_success'`). Note: `quarantine` batch partial failures deliberately exit `3` (previously `0`) to enforce one uniform batch outcome contract.
- **Quarantine Batch Status Envelope (`quarantine process`, `release`, `dismiss`)**: Batch commands return `{"status": "<batch_status>", "count": N, "results": [...]}` (plus top-level convenience keys `"job_id"` and `"status_code"` when `count == 1`), where `status` is one of:
  - `'success'`: Every requested job ID completed its target transition (`exit code 0`).
  - `'partial_success'`: At least one job succeeded and at least one job failed (`exit code 3`).
  - `'failed'`: Zero requested jobs succeeded (`exit code 1`).

#### Subcommands

##### `sort`
```text
usage: sortify sort [-h] [--settings-file SETTINGS_FILE | --profile PROFILE]
                    [--create-profile] [-q] [--no-color] [--json]
                    [--accept-ai-consent | --decline-ai-consent]
                    [--defer-model-download] [--prefetch-without-runtime]
                    [--skip-wizard] [--non-interactive]
                    [--max-depth MAX_DEPTH | --recursive | --no-recursive]
                    [--preserve-hierarchy | --no-preserve-hierarchy]
                    [--max-folders MAX_FOLDERS]
                    [--strategy {default,generative,clinical_tmf,clinical_isf}]
                    [--conflict-policy {skip,rename,overwrite}]
                    [--duplicates {off,review,skip,stage,trash}]
                    [--detect-original-by {first_seen,-first_seen,name,-name,created,-created,lastmodified,-lastmodified}]
                    [--contextual-renaming] [--no-contextual-renaming]
                    [--export-report EXPORT_REPORT]
                    [--report-format {html,json}] [--tui] [--interactive]
                    [--preset {demo,downloads,documents}]
                    [--dest-dir DEST_DIR] [-y] [--dry-run] [--flush-trash]
                    [directory]

positional arguments:
  directory             Target directory to sort

options:
  -h, --help            show this help message and exit
  --settings-file SETTINGS_FILE
                        Path to an explicit Sortify settings.json file
  --profile PROFILE     Named configuration profile under
                        ~/.autosorter/profiles/<name>.json
  --create-profile      Allow creating a new named profile file if --profile
                        does not exist yet
  -q, --quiet           Suppress informational prints and non-essential
                        progress output
  --no-color            Disable ANSI color and style formatting
  --json                Output response in structured JSON format
  --accept-ai-consent   Pre-configure AI consent as granted and bypass
                        onboarding wizard
  --decline-ai-consent  Decline AI consent and bypass onboarding wizard
                        (disables AI, scrubs stored document vectors, and
                        purges writable local model caches)
  --defer-model-download
                        Skip automatic AI model download and use local
                        keyword/TF-IDF fallback
  --prefetch-without-runtime
                        Allow downloading ONNX model weights even when
                        optional 'onnxruntime' is not installed
  --skip-wizard         Bypass onboarding wizard modal during startup
  --non-interactive     Run in non-interactive mode and bypass interactive
                        modal dialogs
  --max-depth MAX_DEPTH, --scan-max-depth MAX_DEPTH
                        Maximum subfolder recursion depth for this run (0 to
                        20)
  --recursive           Scan subfolders recursively for this run (up to depth
                        20)
  --no-recursive        Scan top-level files only for this run (depth 0)
  --preserve-hierarchy  Preserve relative subfolder paths beneath target
                        categories (promotes depth 0 to 5)
  --no-preserve-hierarchy
                        Flatten discovered subfolder files into top-level
                        target categories
  --max-folders MAX_FOLDERS
                        Maximum number of generated subfolders
  --strategy {default,generative,clinical_tmf,clinical_isf}
                        Sorting strategy
  --conflict-policy {skip,rename,overwrite}
                        Conflict resolution policy
  --duplicates {off,review,skip,stage,trash}
                        Byte-identical duplicate handling mode (off, review,
                        skip, stage, trash; review requires --tui or
                        --interactive)
  --detect-original-by {first_seen,-first_seen,name,-name,created,-created,lastmodified,-lastmodified}
                        Criterion used to select the surviving original in
                        duplicate clusters
  --contextual-renaming
                        Enable AI contextual renaming
  --no-contextual-renaming
                        Disable AI contextual renaming
  --export-report EXPORT_REPORT
                        Export dry-run simulation report to output file path
  --report-format {html,json}
                        Format for exported simulation report (html or json)
  --tui                 Launch full-screen Textual TUI interface
  --interactive         Launch full-screen interactive TUI mode
  --preset {demo,downloads,documents}
                        Use standard workspace preset directory (demo,
                        downloads, documents)
  --dest-dir DEST_DIR   Destination directory for sorted files
  -y, --yes             Confirm sorting and moving files without prompting
  --dry-run             Perform dry run analysis without executing physical
                        moves
  --flush-trash         Export staged duplicate copies to the OS Trash after
                        move verification
```

##### `scan`
```text
usage: sortify scan [-h] [--settings-file SETTINGS_FILE | --profile PROFILE]
                    [--create-profile] [-q] [--no-color] [--json]
                    [--accept-ai-consent | --decline-ai-consent]
                    [--defer-model-download] [--prefetch-without-runtime]
                    [--skip-wizard] [--non-interactive]
                    [--max-depth MAX_DEPTH | --recursive | --no-recursive]
                    [--preserve-hierarchy | --no-preserve-hierarchy]
                    [--max-folders MAX_FOLDERS]
                    [--strategy {default,generative,clinical_tmf,clinical_isf}]
                    [--conflict-policy {skip,rename,overwrite}]
                    [--duplicates {off,review,skip,stage,trash}]
                    [--detect-original-by {first_seen,-first_seen,name,-name,created,-created,lastmodified,-lastmodified}]
                    [--contextual-renaming] [--no-contextual-renaming]
                    [--export-report EXPORT_REPORT]
                    [--report-format {html,json}] [--tui] [--interactive]
                    [--preset {demo,downloads,documents}]
                    [directory]

positional arguments:
  directory             Target directory to scan

options:
  -h, --help            show this help message and exit
  --settings-file SETTINGS_FILE
                        Path to an explicit Sortify settings.json file
  --profile PROFILE     Named configuration profile under
                        ~/.autosorter/profiles/<name>.json
  --create-profile      Allow creating a new named profile file if --profile
                        does not exist yet
  -q, --quiet           Suppress informational prints and non-essential
                        progress output
  --no-color            Disable ANSI color and style formatting
  --json                Output response in structured JSON format
  --accept-ai-consent   Pre-configure AI consent as granted and bypass
                        onboarding wizard
  --decline-ai-consent  Decline AI consent and bypass onboarding wizard
                        (disables AI, scrubs stored document vectors, and
                        purges writable local model caches)
  --defer-model-download
                        Skip automatic AI model download and use local
                        keyword/TF-IDF fallback
  --prefetch-without-runtime
                        Allow downloading ONNX model weights even when
                        optional 'onnxruntime' is not installed
  --skip-wizard         Bypass onboarding wizard modal during startup
  --non-interactive     Run in non-interactive mode and bypass interactive
                        modal dialogs
  --max-depth MAX_DEPTH, --scan-max-depth MAX_DEPTH
                        Maximum subfolder recursion depth for this run (0 to
                        20)
  --recursive           Scan subfolders recursively for this run (up to depth
                        20)
  --no-recursive        Scan top-level files only for this run (depth 0)
  --preserve-hierarchy  Preserve relative subfolder paths beneath target
                        categories (promotes depth 0 to 5)
  --no-preserve-hierarchy
                        Flatten discovered subfolder files into top-level
                        target categories
  --max-folders MAX_FOLDERS
                        Maximum number of generated subfolders
  --strategy {default,generative,clinical_tmf,clinical_isf}
                        Sorting strategy
  --conflict-policy {skip,rename,overwrite}
                        Conflict resolution policy
  --duplicates {off,review,skip,stage,trash}
                        Byte-identical duplicate handling mode (off, review,
                        skip, stage, trash; review requires --tui or
                        --interactive)
  --detect-original-by {first_seen,-first_seen,name,-name,created,-created,lastmodified,-lastmodified}
                        Criterion used to select the surviving original in
                        duplicate clusters
  --contextual-renaming
                        Enable AI contextual renaming
  --no-contextual-renaming
                        Disable AI contextual renaming
  --export-report EXPORT_REPORT
                        Export dry-run simulation report to output file path
  --report-format {html,json}
                        Format for exported simulation report (html or json)
  --tui                 Launch full-screen Textual TUI interface
  --interactive         Launch full-screen interactive TUI mode
  --preset {demo,downloads,documents}
                        Use standard workspace preset directory (demo,
                        downloads, documents)
```

##### `config`
```text
usage: sortify config [-h] [--settings-file SETTINGS_FILE | --profile PROFILE]
                      [--create-profile] [-q] [--no-color] [--json]
                      [--accept-ai-consent | --decline-ai-consent]
                      [--defer-model-download] [--prefetch-without-runtime]
                      [--skip-wizard] [--non-interactive] [--show]
                      [--set KEY VALUE] [--list-profiles] [-y] [--dry-run]

options:
  -h, --help            show this help message and exit
  --settings-file SETTINGS_FILE
                        Path to an explicit Sortify settings.json file
  --profile PROFILE     Named configuration profile under
                        ~/.autosorter/profiles/<name>.json
  --create-profile      Allow creating a new named profile file if --profile
                        does not exist yet
  -q, --quiet           Suppress informational prints and non-essential
                        progress output
  --no-color            Disable ANSI color and style formatting
  --json                Output response in structured JSON format
  --accept-ai-consent   Pre-configure AI consent as granted and bypass
                        onboarding wizard
  --decline-ai-consent  Decline AI consent and bypass onboarding wizard
                        (disables AI, scrubs stored document vectors, and
                        purges writable local model caches)
  --defer-model-download
                        Skip automatic AI model download and use local
                        keyword/TF-IDF fallback
  --prefetch-without-runtime
                        Allow downloading ONNX model weights even when
                        optional 'onnxruntime' is not installed
  --skip-wizard         Bypass onboarding wizard modal during startup
  --non-interactive     Run in non-interactive mode and bypass interactive
                        modal dialogs
  --show                Display current configuration settings (the default)
  --set KEY VALUE       Set configuration KEY to VALUE
  --list-profiles       List available named configuration profiles under
                        ~/.autosorter/profiles/
  -y, --yes             Confirm destructive configuration changes (such as
                        revoking AI consent) without prompting
  --dry-run             Preview configuration changes without persisting
                        settings or removing local AI artifacts
```

##### `undo`
```text
usage: sortify undo [-h] [--settings-file SETTINGS_FILE | --profile PROFILE]
                    [--create-profile] [-q] [--no-color] [--json]
                    [--accept-ai-consent | --decline-ai-consent]
                    [--defer-model-download] [--prefetch-without-runtime]
                    [--skip-wizard] [--non-interactive]
                    [--session-id SESSION_ID] [--list] [--latest]
                    [--export PATH] [--force] [-y] [--list-moves] [--dry-run]
                    [--step-id STEP_IDS] [--file FILES] [-f {csv,json}]
                    [--ledger-db LEDGER_DB]

options:
  -h, --help            show this help message and exit
  --settings-file SETTINGS_FILE
                        Path to an explicit Sortify settings.json file
  --profile PROFILE     Named configuration profile under
                        ~/.autosorter/profiles/<name>.json
  --create-profile      Allow creating a new named profile file if --profile
                        does not exist yet
  -q, --quiet           Suppress informational prints and non-essential
                        progress output
  --no-color            Disable ANSI color and style formatting
  --json                Output response in structured JSON format
  --accept-ai-consent   Pre-configure AI consent as granted and bypass
                        onboarding wizard
  --decline-ai-consent  Decline AI consent and bypass onboarding wizard
                        (disables AI, scrubs stored document vectors, and
                        purges writable local model caches)
  --defer-model-download
                        Skip automatic AI model download and use local
                        keyword/TF-IDF fallback
  --prefetch-without-runtime
                        Allow downloading ONNX model weights even when
                        optional 'onnxruntime' is not installed
  --skip-wizard         Bypass onboarding wizard modal during startup
  --non-interactive     Run in non-interactive mode and bypass interactive
                        modal dialogs
  --session-id SESSION_ID
                        Specific historical session ID UUID to undo
  --list                List active and completed historical sorting sessions
  --latest              Undo the latest historical sorting session
  --export PATH         Export audit records for the selected session (or all
                        sessions) to CSV or JSON
  --force               Force undo even if sorted files are missing
  -y, --yes             Confirm reverting files on disk without prompting
  --list-moves          List remaining undoable file moves for the target
                        session
  --dry-run             Preview undo outcome and potential collisions without
                        moving files
  --step-id STEP_IDS    Specific move step ID to revert (repeatable for
                        selective undo)
  --file FILES          Source or destination file path/name to revert
                        (repeatable for selective undo)
  -f {csv,json}, --format {csv,json}
                        Audit export format when using --export (csv or json)
  --ledger-db LEDGER_DB
                        Optional store database file path when using --export
```

##### `drop`
```text
usage: sortify drop [-h] [--settings-file SETTINGS_FILE | --profile PROFILE]
                    [--create-profile] [-q] [--no-color] [--json]
                    [--accept-ai-consent | --decline-ai-consent]
                    [--defer-model-download] [--prefetch-without-runtime]
                    [--skip-wizard] [--non-interactive]
                    [--max-depth MAX_DEPTH | --recursive | --no-recursive]
                    [--preserve-hierarchy | --no-preserve-hierarchy]
                    [--max-folders MAX_FOLDERS]
                    [--strategy {default,generative,clinical_tmf,clinical_isf}]
                    [--conflict-policy {skip,rename,overwrite}]
                    [--duplicates {off,review,skip,stage,trash}]
                    [--detect-original-by {first_seen,-first_seen,name,-name,created,-created,lastmodified,-lastmodified}]
                    [--contextual-renaming] [--no-contextual-renaming]
                    [--export-report EXPORT_REPORT]
                    [--report-format {html,json}] [--tui] [--interactive]
                    [--dest-dir DEST_DIR] [-y] [--dry-run] [--flush-trash]
                    [paths ...]

positional arguments:
  paths                 Target file or directory paths to process

options:
  -h, --help            show this help message and exit
  --settings-file SETTINGS_FILE
                        Path to an explicit Sortify settings.json file
  --profile PROFILE     Named configuration profile under
                        ~/.autosorter/profiles/<name>.json
  --create-profile      Allow creating a new named profile file if --profile
                        does not exist yet
  -q, --quiet           Suppress informational prints and non-essential
                        progress output
  --no-color            Disable ANSI color and style formatting
  --json                Output response in structured JSON format
  --accept-ai-consent   Pre-configure AI consent as granted and bypass
                        onboarding wizard
  --decline-ai-consent  Decline AI consent and bypass onboarding wizard
                        (disables AI, scrubs stored document vectors, and
                        purges writable local model caches)
  --defer-model-download
                        Skip automatic AI model download and use local
                        keyword/TF-IDF fallback
  --prefetch-without-runtime
                        Allow downloading ONNX model weights even when
                        optional 'onnxruntime' is not installed
  --skip-wizard         Bypass onboarding wizard modal during startup
  --non-interactive     Run in non-interactive mode and bypass interactive
                        modal dialogs
  --max-depth MAX_DEPTH, --scan-max-depth MAX_DEPTH
                        Maximum subfolder recursion depth for this run (0 to
                        20)
  --recursive           Scan subfolders recursively for this run (up to depth
                        20)
  --no-recursive        Scan top-level files only for this run (depth 0)
  --preserve-hierarchy  Preserve relative subfolder paths beneath target
                        categories (promotes depth 0 to 5)
  --no-preserve-hierarchy
                        Flatten discovered subfolder files into top-level
                        target categories
  --max-folders MAX_FOLDERS
                        Maximum number of generated subfolders
  --strategy {default,generative,clinical_tmf,clinical_isf}
                        Sorting strategy
  --conflict-policy {skip,rename,overwrite}
                        Conflict resolution policy
  --duplicates {off,review,skip,stage,trash}
                        Byte-identical duplicate handling mode (off, review,
                        skip, stage, trash; review requires --tui or
                        --interactive)
  --detect-original-by {first_seen,-first_seen,name,-name,created,-created,lastmodified,-lastmodified}
                        Criterion used to select the surviving original in
                        duplicate clusters
  --contextual-renaming
                        Enable AI contextual renaming
  --no-contextual-renaming
                        Disable AI contextual renaming
  --export-report EXPORT_REPORT
                        Export dry-run simulation report to output file path
  --report-format {html,json}
                        Format for exported simulation report (html or json)
  --tui                 Launch full-screen Textual TUI interface
  --interactive         Launch full-screen interactive TUI mode
  --dest-dir DEST_DIR   Destination directory for sorted files
  -y, --yes             Confirm drop file moves without prompting
  --dry-run             Perform dry run analysis without executing physical
                        moves
  --flush-trash         Export staged duplicate copies to the OS Trash after
                        move verification
```

##### `daemon`
```text
usage: sortify daemon [-h] [--settings-file SETTINGS_FILE | --profile PROFILE]
                      [--create-profile] [-q] [--no-color] [--json]
                      [--accept-ai-consent | --decline-ai-consent]
                      [--defer-model-download] [--prefetch-without-runtime]
                      [--skip-wizard] [--non-interactive]
                      ACTION ...

positional arguments:
  ACTION                Daemon control and management actions
    start               Start a watchdog daemon for a directory or all
                        WATCH_DIRECTORIES
    stop                Stop a running watchdog daemon
    pause               Pause file sorting on a running watchdog daemon
    resume              Resume file sorting on a paused watchdog daemon
    status              Inspect runtime status of one or all active watchdog
                        daemons
    health              Run a health check against one or all active watchdog
                        daemons
    metrics             Display event and queue metrics for one or all active
                        watchdog daemons
    events              Display recent daemon triage activity events
    list                List all currently active watchdog daemons
    watch               Manage configured WATCH_DIRECTORIES entries
    run-all             Run a one-shot sorting sweep across all configured
                        WATCH_DIRECTORIES
    autostart           Manage OS login autostart registration for the daemon
    schedule            Manage OS-scheduled periodic daemon run-all sweeps

options:
  -h, --help            show this help message and exit
  --settings-file SETTINGS_FILE
                        Path to an explicit Sortify settings.json file
  --profile PROFILE     Named configuration profile under
                        ~/.autosorter/profiles/<name>.json
  --create-profile      Allow creating a new named profile file if --profile
                        does not exist yet
  -q, --quiet           Suppress informational prints and non-essential
                        progress output
  --no-color            Disable ANSI color and style formatting
  --json                Output response in structured JSON format
  --accept-ai-consent   Pre-configure AI consent as granted and bypass
                        onboarding wizard
  --decline-ai-consent  Decline AI consent and bypass onboarding wizard
                        (disables AI, scrubs stored document vectors, and
                        purges writable local model caches)
  --defer-model-download
                        Skip automatic AI model download and use local
                        keyword/TF-IDF fallback
  --prefetch-without-runtime
                        Allow downloading ONNX model weights even when
                        optional 'onnxruntime' is not installed
  --skip-wizard         Bypass onboarding wizard modal during startup
  --non-interactive     Run in non-interactive mode and bypass interactive
                        modal dialogs
```

###### `daemon start`
```text
usage: sortify daemon start [-h]
                            [--settings-file SETTINGS_FILE | --profile PROFILE]
                            [--create-profile] [-q] [--no-color] [--json]
                            [--accept-ai-consent | --decline-ai-consent]
                            [--defer-model-download]
                            [--prefetch-without-runtime] [--skip-wizard]
                            [--non-interactive]
                            [--max-depth MAX_DEPTH | --recursive | --no-recursive]
                            [--preserve-hierarchy | --no-preserve-hierarchy]
                            [--max-folders MAX_FOLDERS]
                            [--strategy {default,generative,clinical_tmf,clinical_isf}]
                            [--conflict-policy {skip,rename,overwrite}]
                            [--duplicates {off,review,skip,stage,trash}]
                            [--detect-original-by {first_seen,-first_seen,name,-name,created,-created,lastmodified,-lastmodified}]
                            [--contextual-renaming] [--no-contextual-renaming]
                            [--export-report EXPORT_REPORT]
                            [--report-format {html,json}] [--target TARGET]
                            [--all] [--foreground] [--no-save]
                            [directory]

positional arguments:
  directory             Target directory to watch

options:
  -h, --help            show this help message and exit
  --settings-file SETTINGS_FILE
                        Path to an explicit Sortify settings.json file
  --profile PROFILE     Named configuration profile under
                        ~/.autosorter/profiles/<name>.json
  --create-profile      Allow creating a new named profile file if --profile
                        does not exist yet
  -q, --quiet           Suppress informational prints and non-essential
                        progress output
  --no-color            Disable ANSI color and style formatting
  --json                Output response in structured JSON format
  --accept-ai-consent   Pre-configure AI consent as granted and bypass
                        onboarding wizard
  --decline-ai-consent  Decline AI consent and bypass onboarding wizard
                        (disables AI, scrubs stored document vectors, and
                        purges writable local model caches)
  --defer-model-download
                        Skip automatic AI model download and use local
                        keyword/TF-IDF fallback
  --prefetch-without-runtime
                        Allow downloading ONNX model weights even when
                        optional 'onnxruntime' is not installed
  --skip-wizard         Bypass onboarding wizard modal during startup
  --non-interactive     Run in non-interactive mode and bypass interactive
                        modal dialogs
  --max-depth MAX_DEPTH, --scan-max-depth MAX_DEPTH
                        Maximum subfolder recursion depth for this run (0 to
                        20)
  --recursive           Scan subfolders recursively for this run (up to depth
                        20)
  --no-recursive        Scan top-level files only for this run (depth 0)
  --preserve-hierarchy  Preserve relative subfolder paths beneath target
                        categories (promotes depth 0 to 5)
  --no-preserve-hierarchy
                        Flatten discovered subfolder files into top-level
                        target categories
  --max-folders MAX_FOLDERS
                        Maximum number of generated subfolders
  --strategy {default,generative,clinical_tmf,clinical_isf}
                        Sorting strategy
  --conflict-policy {skip,rename,overwrite}
                        Conflict resolution policy
  --duplicates {off,review,skip,stage,trash}
                        Byte-identical duplicate handling mode (off, review,
                        skip, stage, trash; review requires --tui or
                        --interactive)
  --detect-original-by {first_seen,-first_seen,name,-name,created,-created,lastmodified,-lastmodified}
                        Criterion used to select the surviving original in
                        duplicate clusters
  --contextual-renaming
                        Enable AI contextual renaming
  --no-contextual-renaming
                        Disable AI contextual renaming
  --export-report EXPORT_REPORT
                        Export dry-run simulation report to output file path
  --report-format {html,json}
                        Format for exported simulation report (html or json)
  --target TARGET       Target directory to watch
  --all                 Start daemons across all configured WATCH_DIRECTORIES
  --foreground          Run daemon in the foreground instead of detaching into
                        the background
  --no-save             Do not save the started directory to WATCH_DIRECTORIES
                        during 'daemon start'
```

###### `daemon stop`
```text
usage: sortify daemon stop [-h]
                           [--settings-file SETTINGS_FILE | --profile PROFILE]
                           [--create-profile] [-q] [--no-color] [--json]
                           [--accept-ai-consent | --decline-ai-consent]
                           [--defer-model-download]
                           [--prefetch-without-runtime] [--skip-wizard]
                           [--non-interactive] [--target TARGET] [--all]
                           [directory]

positional arguments:
  directory             Target watched directory to stop

options:
  -h, --help            show this help message and exit
  --settings-file SETTINGS_FILE
                        Path to an explicit Sortify settings.json file
  --profile PROFILE     Named configuration profile under
                        ~/.autosorter/profiles/<name>.json
  --create-profile      Allow creating a new named profile file if --profile
                        does not exist yet
  -q, --quiet           Suppress informational prints and non-essential
                        progress output
  --no-color            Disable ANSI color and style formatting
  --json                Output response in structured JSON format
  --accept-ai-consent   Pre-configure AI consent as granted and bypass
                        onboarding wizard
  --decline-ai-consent  Decline AI consent and bypass onboarding wizard
                        (disables AI, scrubs stored document vectors, and
                        purges writable local model caches)
  --defer-model-download
                        Skip automatic AI model download and use local
                        keyword/TF-IDF fallback
  --prefetch-without-runtime
                        Allow downloading ONNX model weights even when
                        optional 'onnxruntime' is not installed
  --skip-wizard         Bypass onboarding wizard modal during startup
  --non-interactive     Run in non-interactive mode and bypass interactive
                        modal dialogs
  --target TARGET       Target watched directory to stop
  --all                 Stop all active or configured watchdog daemons
```

###### `daemon pause`
```text
usage: sortify daemon pause [-h]
                            [--settings-file SETTINGS_FILE | --profile PROFILE]
                            [--create-profile] [-q] [--no-color] [--json]
                            [--accept-ai-consent | --decline-ai-consent]
                            [--defer-model-download]
                            [--prefetch-without-runtime] [--skip-wizard]
                            [--non-interactive] [--target TARGET] [--all]
                            [directory]

positional arguments:
  directory             Target watched directory to pause

options:
  -h, --help            show this help message and exit
  --settings-file SETTINGS_FILE
                        Path to an explicit Sortify settings.json file
  --profile PROFILE     Named configuration profile under
                        ~/.autosorter/profiles/<name>.json
  --create-profile      Allow creating a new named profile file if --profile
                        does not exist yet
  -q, --quiet           Suppress informational prints and non-essential
                        progress output
  --no-color            Disable ANSI color and style formatting
  --json                Output response in structured JSON format
  --accept-ai-consent   Pre-configure AI consent as granted and bypass
                        onboarding wizard
  --decline-ai-consent  Decline AI consent and bypass onboarding wizard
                        (disables AI, scrubs stored document vectors, and
                        purges writable local model caches)
  --defer-model-download
                        Skip automatic AI model download and use local
                        keyword/TF-IDF fallback
  --prefetch-without-runtime
                        Allow downloading ONNX model weights even when
                        optional 'onnxruntime' is not installed
  --skip-wizard         Bypass onboarding wizard modal during startup
  --non-interactive     Run in non-interactive mode and bypass interactive
                        modal dialogs
  --target TARGET       Target watched directory to pause
  --all                 Pause all active watchdog daemons
```

###### `daemon resume`
```text
usage: sortify daemon resume [-h]
                             [--settings-file SETTINGS_FILE | --profile PROFILE]
                             [--create-profile] [-q] [--no-color] [--json]
                             [--accept-ai-consent | --decline-ai-consent]
                             [--defer-model-download]
                             [--prefetch-without-runtime] [--skip-wizard]
                             [--non-interactive] [--target TARGET] [--all]
                             [directory]

positional arguments:
  directory             Target watched directory to resume

options:
  -h, --help            show this help message and exit
  --settings-file SETTINGS_FILE
                        Path to an explicit Sortify settings.json file
  --profile PROFILE     Named configuration profile under
                        ~/.autosorter/profiles/<name>.json
  --create-profile      Allow creating a new named profile file if --profile
                        does not exist yet
  -q, --quiet           Suppress informational prints and non-essential
                        progress output
  --no-color            Disable ANSI color and style formatting
  --json                Output response in structured JSON format
  --accept-ai-consent   Pre-configure AI consent as granted and bypass
                        onboarding wizard
  --decline-ai-consent  Decline AI consent and bypass onboarding wizard
                        (disables AI, scrubs stored document vectors, and
                        purges writable local model caches)
  --defer-model-download
                        Skip automatic AI model download and use local
                        keyword/TF-IDF fallback
  --prefetch-without-runtime
                        Allow downloading ONNX model weights even when
                        optional 'onnxruntime' is not installed
  --skip-wizard         Bypass onboarding wizard modal during startup
  --non-interactive     Run in non-interactive mode and bypass interactive
                        modal dialogs
  --target TARGET       Target watched directory to resume
  --all                 Resume all active watchdog daemons
```

###### `daemon status`
```text
usage: sortify daemon status [-h]
                             [--settings-file SETTINGS_FILE | --profile PROFILE]
                             [--create-profile] [-q] [--no-color] [--json]
                             [--accept-ai-consent | --decline-ai-consent]
                             [--defer-model-download]
                             [--prefetch-without-runtime] [--skip-wizard]
                             [--non-interactive] [--target TARGET] [--watch]
                             [directory]

positional arguments:
  directory             Target watched directory to inspect

options:
  -h, --help            show this help message and exit
  --settings-file SETTINGS_FILE
                        Path to an explicit Sortify settings.json file
  --profile PROFILE     Named configuration profile under
                        ~/.autosorter/profiles/<name>.json
  --create-profile      Allow creating a new named profile file if --profile
                        does not exist yet
  -q, --quiet           Suppress informational prints and non-essential
                        progress output
  --no-color            Disable ANSI color and style formatting
  --json                Output response in structured JSON format
  --accept-ai-consent   Pre-configure AI consent as granted and bypass
                        onboarding wizard
  --decline-ai-consent  Decline AI consent and bypass onboarding wizard
                        (disables AI, scrubs stored document vectors, and
                        purges writable local model caches)
  --defer-model-download
                        Skip automatic AI model download and use local
                        keyword/TF-IDF fallback
  --prefetch-without-runtime
                        Allow downloading ONNX model weights even when
                        optional 'onnxruntime' is not installed
  --skip-wizard         Bypass onboarding wizard modal during startup
  --non-interactive     Run in non-interactive mode and bypass interactive
                        modal dialogs
  --target TARGET       Target watched directory to inspect
  --watch               Continuously monitor status telemetry in real time
```

###### `daemon health`
```text
usage: sortify daemon health [-h]
                             [--settings-file SETTINGS_FILE | --profile PROFILE]
                             [--create-profile] [-q] [--no-color] [--json]
                             [--accept-ai-consent | --decline-ai-consent]
                             [--defer-model-download]
                             [--prefetch-without-runtime] [--skip-wizard]
                             [--non-interactive] [--target TARGET]
                             [directory]

positional arguments:
  directory             Target watched directory to check

options:
  -h, --help            show this help message and exit
  --settings-file SETTINGS_FILE
                        Path to an explicit Sortify settings.json file
  --profile PROFILE     Named configuration profile under
                        ~/.autosorter/profiles/<name>.json
  --create-profile      Allow creating a new named profile file if --profile
                        does not exist yet
  -q, --quiet           Suppress informational prints and non-essential
                        progress output
  --no-color            Disable ANSI color and style formatting
  --json                Output response in structured JSON format
  --accept-ai-consent   Pre-configure AI consent as granted and bypass
                        onboarding wizard
  --decline-ai-consent  Decline AI consent and bypass onboarding wizard
                        (disables AI, scrubs stored document vectors, and
                        purges writable local model caches)
  --defer-model-download
                        Skip automatic AI model download and use local
                        keyword/TF-IDF fallback
  --prefetch-without-runtime
                        Allow downloading ONNX model weights even when
                        optional 'onnxruntime' is not installed
  --skip-wizard         Bypass onboarding wizard modal during startup
  --non-interactive     Run in non-interactive mode and bypass interactive
                        modal dialogs
  --target TARGET       Target watched directory to check
```

###### `daemon metrics`
```text
usage: sortify daemon metrics [-h]
                              [--settings-file SETTINGS_FILE | --profile PROFILE]
                              [--create-profile] [-q] [--no-color] [--json]
                              [--accept-ai-consent | --decline-ai-consent]
                              [--defer-model-download]
                              [--prefetch-without-runtime] [--skip-wizard]
                              [--non-interactive] [--target TARGET]
                              [directory]

positional arguments:
  directory             Target watched directory to query

options:
  -h, --help            show this help message and exit
  --settings-file SETTINGS_FILE
                        Path to an explicit Sortify settings.json file
  --profile PROFILE     Named configuration profile under
                        ~/.autosorter/profiles/<name>.json
  --create-profile      Allow creating a new named profile file if --profile
                        does not exist yet
  -q, --quiet           Suppress informational prints and non-essential
                        progress output
  --no-color            Disable ANSI color and style formatting
  --json                Output response in structured JSON format
  --accept-ai-consent   Pre-configure AI consent as granted and bypass
                        onboarding wizard
  --decline-ai-consent  Decline AI consent and bypass onboarding wizard
                        (disables AI, scrubs stored document vectors, and
                        purges writable local model caches)
  --defer-model-download
                        Skip automatic AI model download and use local
                        keyword/TF-IDF fallback
  --prefetch-without-runtime
                        Allow downloading ONNX model weights even when
                        optional 'onnxruntime' is not installed
  --skip-wizard         Bypass onboarding wizard modal during startup
  --non-interactive     Run in non-interactive mode and bypass interactive
                        modal dialogs
  --target TARGET       Target watched directory to query
```

###### `daemon events`
```text
usage: sortify daemon events [-h]
                             [--settings-file SETTINGS_FILE | --profile PROFILE]
                             [--create-profile] [-q] [--no-color] [--json]
                             [--accept-ai-consent | --decline-ai-consent]
                             [--defer-model-download]
                             [--prefetch-without-runtime] [--skip-wizard]
                             [--non-interactive] [--target TARGET]
                             [--limit LIMIT]
                             [directory]

positional arguments:
  directory             Target watched directory to query

options:
  -h, --help            show this help message and exit
  --settings-file SETTINGS_FILE
                        Path to an explicit Sortify settings.json file
  --profile PROFILE     Named configuration profile under
                        ~/.autosorter/profiles/<name>.json
  --create-profile      Allow creating a new named profile file if --profile
                        does not exist yet
  -q, --quiet           Suppress informational prints and non-essential
                        progress output
  --no-color            Disable ANSI color and style formatting
  --json                Output response in structured JSON format
  --accept-ai-consent   Pre-configure AI consent as granted and bypass
                        onboarding wizard
  --decline-ai-consent  Decline AI consent and bypass onboarding wizard
                        (disables AI, scrubs stored document vectors, and
                        purges writable local model caches)
  --defer-model-download
                        Skip automatic AI model download and use local
                        keyword/TF-IDF fallback
  --prefetch-without-runtime
                        Allow downloading ONNX model weights even when
                        optional 'onnxruntime' is not installed
  --skip-wizard         Bypass onboarding wizard modal during startup
  --non-interactive     Run in non-interactive mode and bypass interactive
                        modal dialogs
  --target TARGET       Target watched directory to query
  --limit LIMIT         Maximum number of recent daemon activity events to
                        return for 'daemon events'
```

###### `daemon list`
```text
usage: sortify daemon list [-h]
                           [--settings-file SETTINGS_FILE | --profile PROFILE]
                           [--create-profile] [-q] [--no-color] [--json]
                           [--accept-ai-consent | --decline-ai-consent]
                           [--defer-model-download]
                           [--prefetch-without-runtime] [--skip-wizard]
                           [--non-interactive]

options:
  -h, --help            show this help message and exit
  --settings-file SETTINGS_FILE
                        Path to an explicit Sortify settings.json file
  --profile PROFILE     Named configuration profile under
                        ~/.autosorter/profiles/<name>.json
  --create-profile      Allow creating a new named profile file if --profile
                        does not exist yet
  -q, --quiet           Suppress informational prints and non-essential
                        progress output
  --no-color            Disable ANSI color and style formatting
  --json                Output response in structured JSON format
  --accept-ai-consent   Pre-configure AI consent as granted and bypass
                        onboarding wizard
  --decline-ai-consent  Decline AI consent and bypass onboarding wizard
                        (disables AI, scrubs stored document vectors, and
                        purges writable local model caches)
  --defer-model-download
                        Skip automatic AI model download and use local
                        keyword/TF-IDF fallback
  --prefetch-without-runtime
                        Allow downloading ONNX model weights even when
                        optional 'onnxruntime' is not installed
  --skip-wizard         Bypass onboarding wizard modal during startup
  --non-interactive     Run in non-interactive mode and bypass interactive
                        modal dialogs
```

###### `daemon watch`
```text
usage: sortify daemon watch [-h]
                            [--settings-file SETTINGS_FILE | --profile PROFILE]
                            [--create-profile] [-q] [--no-color] [--json]
                            [--accept-ai-consent | --decline-ai-consent]
                            [--defer-model-download]
                            [--prefetch-without-runtime] [--skip-wizard]
                            [--non-interactive]
                            SUBACTION ...

positional arguments:
  SUBACTION             Watched directory list operations (list, add, remove)
    list                List configured watched directories
    add                 Validate and add a directory to WATCH_DIRECTORIES
    remove              Remove a directory from WATCH_DIRECTORIES

options:
  -h, --help            show this help message and exit
  --settings-file SETTINGS_FILE
                        Path to an explicit Sortify settings.json file
  --profile PROFILE     Named configuration profile under
                        ~/.autosorter/profiles/<name>.json
  --create-profile      Allow creating a new named profile file if --profile
                        does not exist yet
  -q, --quiet           Suppress informational prints and non-essential
                        progress output
  --no-color            Disable ANSI color and style formatting
  --json                Output response in structured JSON format
  --accept-ai-consent   Pre-configure AI consent as granted and bypass
                        onboarding wizard
  --decline-ai-consent  Decline AI consent and bypass onboarding wizard
                        (disables AI, scrubs stored document vectors, and
                        purges writable local model caches)
  --defer-model-download
                        Skip automatic AI model download and use local
                        keyword/TF-IDF fallback
  --prefetch-without-runtime
                        Allow downloading ONNX model weights even when
                        optional 'onnxruntime' is not installed
  --skip-wizard         Bypass onboarding wizard modal during startup
  --non-interactive     Run in non-interactive mode and bypass interactive
                        modal dialogs
```

###### `daemon watch list`
```text
usage: sortify daemon watch list [-h]
                                 [--settings-file SETTINGS_FILE | --profile PROFILE]
                                 [--create-profile] [-q] [--no-color] [--json]
                                 [--accept-ai-consent | --decline-ai-consent]
                                 [--defer-model-download]
                                 [--prefetch-without-runtime] [--skip-wizard]
                                 [--non-interactive]

options:
  -h, --help            show this help message and exit
  --settings-file SETTINGS_FILE
                        Path to an explicit Sortify settings.json file
  --profile PROFILE     Named configuration profile under
                        ~/.autosorter/profiles/<name>.json
  --create-profile      Allow creating a new named profile file if --profile
                        does not exist yet
  -q, --quiet           Suppress informational prints and non-essential
                        progress output
  --no-color            Disable ANSI color and style formatting
  --json                Output response in structured JSON format
  --accept-ai-consent   Pre-configure AI consent as granted and bypass
                        onboarding wizard
  --decline-ai-consent  Decline AI consent and bypass onboarding wizard
                        (disables AI, scrubs stored document vectors, and
                        purges writable local model caches)
  --defer-model-download
                        Skip automatic AI model download and use local
                        keyword/TF-IDF fallback
  --prefetch-without-runtime
                        Allow downloading ONNX model weights even when
                        optional 'onnxruntime' is not installed
  --skip-wizard         Bypass onboarding wizard modal during startup
  --non-interactive     Run in non-interactive mode and bypass interactive
                        modal dialogs
```

###### `daemon watch add`
```text
usage: sortify daemon watch add [-h]
                                [--settings-file SETTINGS_FILE | --profile PROFILE]
                                [--create-profile] [-q] [--no-color] [--json]
                                [--accept-ai-consent | --decline-ai-consent]
                                [--defer-model-download]
                                [--prefetch-without-runtime] [--skip-wizard]
                                [--non-interactive] [--target TARGET]
                                [directory]

positional arguments:
  directory             Target directory to add to WATCH_DIRECTORIES

options:
  -h, --help            show this help message and exit
  --settings-file SETTINGS_FILE
                        Path to an explicit Sortify settings.json file
  --profile PROFILE     Named configuration profile under
                        ~/.autosorter/profiles/<name>.json
  --create-profile      Allow creating a new named profile file if --profile
                        does not exist yet
  -q, --quiet           Suppress informational prints and non-essential
                        progress output
  --no-color            Disable ANSI color and style formatting
  --json                Output response in structured JSON format
  --accept-ai-consent   Pre-configure AI consent as granted and bypass
                        onboarding wizard
  --decline-ai-consent  Decline AI consent and bypass onboarding wizard
                        (disables AI, scrubs stored document vectors, and
                        purges writable local model caches)
  --defer-model-download
                        Skip automatic AI model download and use local
                        keyword/TF-IDF fallback
  --prefetch-without-runtime
                        Allow downloading ONNX model weights even when
                        optional 'onnxruntime' is not installed
  --skip-wizard         Bypass onboarding wizard modal during startup
  --non-interactive     Run in non-interactive mode and bypass interactive
                        modal dialogs
  --target TARGET       Target directory to add to WATCH_DIRECTORIES
```

###### `daemon watch remove`
```text
usage: sortify daemon watch remove [-h]
                                   [--settings-file SETTINGS_FILE | --profile PROFILE]
                                   [--create-profile] [-q] [--no-color]
                                   [--json]
                                   [--accept-ai-consent | --decline-ai-consent]
                                   [--defer-model-download]
                                   [--prefetch-without-runtime]
                                   [--skip-wizard] [--non-interactive]
                                   [--target TARGET]
                                   [directory]

positional arguments:
  directory             Target directory to remove from WATCH_DIRECTORIES

options:
  -h, --help            show this help message and exit
  --settings-file SETTINGS_FILE
                        Path to an explicit Sortify settings.json file
  --profile PROFILE     Named configuration profile under
                        ~/.autosorter/profiles/<name>.json
  --create-profile      Allow creating a new named profile file if --profile
                        does not exist yet
  -q, --quiet           Suppress informational prints and non-essential
                        progress output
  --no-color            Disable ANSI color and style formatting
  --json                Output response in structured JSON format
  --accept-ai-consent   Pre-configure AI consent as granted and bypass
                        onboarding wizard
  --decline-ai-consent  Decline AI consent and bypass onboarding wizard
                        (disables AI, scrubs stored document vectors, and
                        purges writable local model caches)
  --defer-model-download
                        Skip automatic AI model download and use local
                        keyword/TF-IDF fallback
  --prefetch-without-runtime
                        Allow downloading ONNX model weights even when
                        optional 'onnxruntime' is not installed
  --skip-wizard         Bypass onboarding wizard modal during startup
  --non-interactive     Run in non-interactive mode and bypass interactive
                        modal dialogs
  --target TARGET       Target directory to remove from WATCH_DIRECTORIES
```

###### `daemon run-all`
```text
usage: sortify daemon run-all [-h]
                              [--settings-file SETTINGS_FILE | --profile PROFILE]
                              [--create-profile] [-q] [--no-color] [--json]
                              [--accept-ai-consent | --decline-ai-consent]
                              [--defer-model-download]
                              [--prefetch-without-runtime] [--skip-wizard]
                              [--non-interactive]
                              [--max-depth MAX_DEPTH | --recursive | --no-recursive]
                              [--preserve-hierarchy | --no-preserve-hierarchy]
                              [--max-folders MAX_FOLDERS]
                              [--strategy {default,generative,clinical_tmf,clinical_isf}]
                              [--conflict-policy {skip,rename,overwrite}]
                              [--duplicates {off,review,skip,stage,trash}]
                              [--detect-original-by {first_seen,-first_seen,name,-name,created,-created,lastmodified,-lastmodified}]
                              [--contextual-renaming]
                              [--no-contextual-renaming]
                              [--export-report EXPORT_REPORT]
                              [--report-format {html,json}] [--dry-run]
                              [--flush-trash]

options:
  -h, --help            show this help message and exit
  --settings-file SETTINGS_FILE
                        Path to an explicit Sortify settings.json file
  --profile PROFILE     Named configuration profile under
                        ~/.autosorter/profiles/<name>.json
  --create-profile      Allow creating a new named profile file if --profile
                        does not exist yet
  -q, --quiet           Suppress informational prints and non-essential
                        progress output
  --no-color            Disable ANSI color and style formatting
  --json                Output response in structured JSON format
  --accept-ai-consent   Pre-configure AI consent as granted and bypass
                        onboarding wizard
  --decline-ai-consent  Decline AI consent and bypass onboarding wizard
                        (disables AI, scrubs stored document vectors, and
                        purges writable local model caches)
  --defer-model-download
                        Skip automatic AI model download and use local
                        keyword/TF-IDF fallback
  --prefetch-without-runtime
                        Allow downloading ONNX model weights even when
                        optional 'onnxruntime' is not installed
  --skip-wizard         Bypass onboarding wizard modal during startup
  --non-interactive     Run in non-interactive mode and bypass interactive
                        modal dialogs
  --max-depth MAX_DEPTH, --scan-max-depth MAX_DEPTH
                        Maximum subfolder recursion depth for this run (0 to
                        20)
  --recursive           Scan subfolders recursively for this run (up to depth
                        20)
  --no-recursive        Scan top-level files only for this run (depth 0)
  --preserve-hierarchy  Preserve relative subfolder paths beneath target
                        categories (promotes depth 0 to 5)
  --no-preserve-hierarchy
                        Flatten discovered subfolder files into top-level
                        target categories
  --max-folders MAX_FOLDERS
                        Maximum number of generated subfolders
  --strategy {default,generative,clinical_tmf,clinical_isf}
                        Sorting strategy
  --conflict-policy {skip,rename,overwrite}
                        Conflict resolution policy
  --duplicates {off,review,skip,stage,trash}
                        Byte-identical duplicate handling mode (off, review,
                        skip, stage, trash; review requires --tui or
                        --interactive)
  --detect-original-by {first_seen,-first_seen,name,-name,created,-created,lastmodified,-lastmodified}
                        Criterion used to select the surviving original in
                        duplicate clusters
  --contextual-renaming
                        Enable AI contextual renaming
  --no-contextual-renaming
                        Disable AI contextual renaming
  --export-report EXPORT_REPORT
                        Export dry-run simulation report to output file path
  --report-format {html,json}
                        Format for exported simulation report (html or json)
  --dry-run             Preview daemon run-all sweep without executing file
                        moves
  --flush-trash         Export staged duplicate copies to OS Trash during
                        daemon run-all
```

###### `daemon autostart`
```text
usage: sortify daemon autostart [-h]
                                [--settings-file SETTINGS_FILE | --profile PROFILE]
                                [--create-profile] [-q] [--no-color] [--json]
                                [--accept-ai-consent | --decline-ai-consent]
                                [--defer-model-download]
                                [--prefetch-without-runtime] [--skip-wizard]
                                [--non-interactive]
                                SUBACTION ...

positional arguments:
  SUBACTION             OS login autostart operations (enable, disable,
                        status)
    enable              Enable user-level OS login autostart for 'daemon start
                        --all'
    disable             Disable user-level OS login autostart
    status              Show current user-level OS login autostart status

options:
  -h, --help            show this help message and exit
  --settings-file SETTINGS_FILE
                        Path to an explicit Sortify settings.json file
  --profile PROFILE     Named configuration profile under
                        ~/.autosorter/profiles/<name>.json
  --create-profile      Allow creating a new named profile file if --profile
                        does not exist yet
  -q, --quiet           Suppress informational prints and non-essential
                        progress output
  --no-color            Disable ANSI color and style formatting
  --json                Output response in structured JSON format
  --accept-ai-consent   Pre-configure AI consent as granted and bypass
                        onboarding wizard
  --decline-ai-consent  Decline AI consent and bypass onboarding wizard
                        (disables AI, scrubs stored document vectors, and
                        purges writable local model caches)
  --defer-model-download
                        Skip automatic AI model download and use local
                        keyword/TF-IDF fallback
  --prefetch-without-runtime
                        Allow downloading ONNX model weights even when
                        optional 'onnxruntime' is not installed
  --skip-wizard         Bypass onboarding wizard modal during startup
  --non-interactive     Run in non-interactive mode and bypass interactive
                        modal dialogs
```

###### `daemon autostart enable`
```text
usage: sortify daemon autostart enable [-h]
                                       [--settings-file SETTINGS_FILE | --profile PROFILE]
                                       [--create-profile] [-q] [--no-color]
                                       [--json]
                                       [--accept-ai-consent | --decline-ai-consent]
                                       [--defer-model-download]
                                       [--prefetch-without-runtime]
                                       [--skip-wizard] [--non-interactive]
                                       [--backend {auto,systemd,xdg}]

options:
  -h, --help            show this help message and exit
  --settings-file SETTINGS_FILE
                        Path to an explicit Sortify settings.json file
  --profile PROFILE     Named configuration profile under
                        ~/.autosorter/profiles/<name>.json
  --create-profile      Allow creating a new named profile file if --profile
                        does not exist yet
  -q, --quiet           Suppress informational prints and non-essential
                        progress output
  --no-color            Disable ANSI color and style formatting
  --json                Output response in structured JSON format
  --accept-ai-consent   Pre-configure AI consent as granted and bypass
                        onboarding wizard
  --decline-ai-consent  Decline AI consent and bypass onboarding wizard
                        (disables AI, scrubs stored document vectors, and
                        purges writable local model caches)
  --defer-model-download
                        Skip automatic AI model download and use local
                        keyword/TF-IDF fallback
  --prefetch-without-runtime
                        Allow downloading ONNX model weights even when
                        optional 'onnxruntime' is not installed
  --skip-wizard         Bypass onboarding wizard modal during startup
  --non-interactive     Run in non-interactive mode and bypass interactive
                        modal dialogs
  --backend {auto,systemd,xdg}
                        Linux autostart backend override (auto, systemd, xdg)
```

###### `daemon autostart disable`
```text
usage: sortify daemon autostart disable [-h]
                                        [--settings-file SETTINGS_FILE | --profile PROFILE]
                                        [--create-profile] [-q] [--no-color]
                                        [--json]
                                        [--accept-ai-consent | --decline-ai-consent]
                                        [--defer-model-download]
                                        [--prefetch-without-runtime]
                                        [--skip-wizard] [--non-interactive]

options:
  -h, --help            show this help message and exit
  --settings-file SETTINGS_FILE
                        Path to an explicit Sortify settings.json file
  --profile PROFILE     Named configuration profile under
                        ~/.autosorter/profiles/<name>.json
  --create-profile      Allow creating a new named profile file if --profile
                        does not exist yet
  -q, --quiet           Suppress informational prints and non-essential
                        progress output
  --no-color            Disable ANSI color and style formatting
  --json                Output response in structured JSON format
  --accept-ai-consent   Pre-configure AI consent as granted and bypass
                        onboarding wizard
  --decline-ai-consent  Decline AI consent and bypass onboarding wizard
                        (disables AI, scrubs stored document vectors, and
                        purges writable local model caches)
  --defer-model-download
                        Skip automatic AI model download and use local
                        keyword/TF-IDF fallback
  --prefetch-without-runtime
                        Allow downloading ONNX model weights even when
                        optional 'onnxruntime' is not installed
  --skip-wizard         Bypass onboarding wizard modal during startup
  --non-interactive     Run in non-interactive mode and bypass interactive
                        modal dialogs
```

###### `daemon autostart status`
```text
usage: sortify daemon autostart status [-h]
                                       [--settings-file SETTINGS_FILE | --profile PROFILE]
                                       [--create-profile] [-q] [--no-color]
                                       [--json]
                                       [--accept-ai-consent | --decline-ai-consent]
                                       [--defer-model-download]
                                       [--prefetch-without-runtime]
                                       [--skip-wizard] [--non-interactive]

options:
  -h, --help            show this help message and exit
  --settings-file SETTINGS_FILE
                        Path to an explicit Sortify settings.json file
  --profile PROFILE     Named configuration profile under
                        ~/.autosorter/profiles/<name>.json
  --create-profile      Allow creating a new named profile file if --profile
                        does not exist yet
  -q, --quiet           Suppress informational prints and non-essential
                        progress output
  --no-color            Disable ANSI color and style formatting
  --json                Output response in structured JSON format
  --accept-ai-consent   Pre-configure AI consent as granted and bypass
                        onboarding wizard
  --decline-ai-consent  Decline AI consent and bypass onboarding wizard
                        (disables AI, scrubs stored document vectors, and
                        purges writable local model caches)
  --defer-model-download
                        Skip automatic AI model download and use local
                        keyword/TF-IDF fallback
  --prefetch-without-runtime
                        Allow downloading ONNX model weights even when
                        optional 'onnxruntime' is not installed
  --skip-wizard         Bypass onboarding wizard modal during startup
  --non-interactive     Run in non-interactive mode and bypass interactive
                        modal dialogs
```

###### `daemon schedule`
```text
usage: sortify daemon schedule [-h]
                               [--settings-file SETTINGS_FILE | --profile PROFILE]
                               [--create-profile] [-q] [--no-color] [--json]
                               [--accept-ai-consent | --decline-ai-consent]
                               [--defer-model-download]
                               [--prefetch-without-runtime] [--skip-wizard]
                               [--non-interactive]
                               SUBACTION ...

positional arguments:
  SUBACTION             Scheduled sweep operations (set, clear, status)
    set                 Configure a periodic user-level scheduled sweep
    clear               Remove user-level scheduled daemon sweep
    status              Show current user-level scheduled daemon sweep status

options:
  -h, --help            show this help message and exit
  --settings-file SETTINGS_FILE
                        Path to an explicit Sortify settings.json file
  --profile PROFILE     Named configuration profile under
                        ~/.autosorter/profiles/<name>.json
  --create-profile      Allow creating a new named profile file if --profile
                        does not exist yet
  -q, --quiet           Suppress informational prints and non-essential
                        progress output
  --no-color            Disable ANSI color and style formatting
  --json                Output response in structured JSON format
  --accept-ai-consent   Pre-configure AI consent as granted and bypass
                        onboarding wizard
  --decline-ai-consent  Decline AI consent and bypass onboarding wizard
                        (disables AI, scrubs stored document vectors, and
                        purges writable local model caches)
  --defer-model-download
                        Skip automatic AI model download and use local
                        keyword/TF-IDF fallback
  --prefetch-without-runtime
                        Allow downloading ONNX model weights even when
                        optional 'onnxruntime' is not installed
  --skip-wizard         Bypass onboarding wizard modal during startup
  --non-interactive     Run in non-interactive mode and bypass interactive
                        modal dialogs
```

###### `daemon schedule set`
```text
usage: sortify daemon schedule set [-h]
                                   [--settings-file SETTINGS_FILE | --profile PROFILE]
                                   [--create-profile] [-q] [--no-color]
                                   [--json]
                                   [--accept-ai-consent | --decline-ai-consent]
                                   [--defer-model-download]
                                   [--prefetch-without-runtime]
                                   [--skip-wizard] [--non-interactive]
                                   [--time TIME] [--day DAY]
                                   [interval]

positional arguments:
  interval              Schedule cadence (every-30m, hourly, daily, weekly)

options:
  -h, --help            show this help message and exit
  --settings-file SETTINGS_FILE
                        Path to an explicit Sortify settings.json file
  --profile PROFILE     Named configuration profile under
                        ~/.autosorter/profiles/<name>.json
  --create-profile      Allow creating a new named profile file if --profile
                        does not exist yet
  -q, --quiet           Suppress informational prints and non-essential
                        progress output
  --no-color            Disable ANSI color and style formatting
  --json                Output response in structured JSON format
  --accept-ai-consent   Pre-configure AI consent as granted and bypass
                        onboarding wizard
  --decline-ai-consent  Decline AI consent and bypass onboarding wizard
                        (disables AI, scrubs stored document vectors, and
                        purges writable local model caches)
  --defer-model-download
                        Skip automatic AI model download and use local
                        keyword/TF-IDF fallback
  --prefetch-without-runtime
                        Allow downloading ONNX model weights even when
                        optional 'onnxruntime' is not installed
  --skip-wizard         Bypass onboarding wizard modal during startup
  --non-interactive     Run in non-interactive mode and bypass interactive
                        modal dialogs
  --time TIME           24-hour HH:MM time for daily or weekly daemon schedule
                        set (default: 02:00)
  --day DAY             Weekday (sun..sat) for weekly daemon schedule set
                        (default: sun)
```

###### `daemon schedule clear`
```text
usage: sortify daemon schedule clear [-h]
                                     [--settings-file SETTINGS_FILE | --profile PROFILE]
                                     [--create-profile] [-q] [--no-color]
                                     [--json]
                                     [--accept-ai-consent | --decline-ai-consent]
                                     [--defer-model-download]
                                     [--prefetch-without-runtime]
                                     [--skip-wizard] [--non-interactive]

options:
  -h, --help            show this help message and exit
  --settings-file SETTINGS_FILE
                        Path to an explicit Sortify settings.json file
  --profile PROFILE     Named configuration profile under
                        ~/.autosorter/profiles/<name>.json
  --create-profile      Allow creating a new named profile file if --profile
                        does not exist yet
  -q, --quiet           Suppress informational prints and non-essential
                        progress output
  --no-color            Disable ANSI color and style formatting
  --json                Output response in structured JSON format
  --accept-ai-consent   Pre-configure AI consent as granted and bypass
                        onboarding wizard
  --decline-ai-consent  Decline AI consent and bypass onboarding wizard
                        (disables AI, scrubs stored document vectors, and
                        purges writable local model caches)
  --defer-model-download
                        Skip automatic AI model download and use local
                        keyword/TF-IDF fallback
  --prefetch-without-runtime
                        Allow downloading ONNX model weights even when
                        optional 'onnxruntime' is not installed
  --skip-wizard         Bypass onboarding wizard modal during startup
  --non-interactive     Run in non-interactive mode and bypass interactive
                        modal dialogs
```

###### `daemon schedule status`
```text
usage: sortify daemon schedule status [-h]
                                      [--settings-file SETTINGS_FILE | --profile PROFILE]
                                      [--create-profile] [-q] [--no-color]
                                      [--json]
                                      [--accept-ai-consent | --decline-ai-consent]
                                      [--defer-model-download]
                                      [--prefetch-without-runtime]
                                      [--skip-wizard] [--non-interactive]

options:
  -h, --help            show this help message and exit
  --settings-file SETTINGS_FILE
                        Path to an explicit Sortify settings.json file
  --profile PROFILE     Named configuration profile under
                        ~/.autosorter/profiles/<name>.json
  --create-profile      Allow creating a new named profile file if --profile
                        does not exist yet
  -q, --quiet           Suppress informational prints and non-essential
                        progress output
  --no-color            Disable ANSI color and style formatting
  --json                Output response in structured JSON format
  --accept-ai-consent   Pre-configure AI consent as granted and bypass
                        onboarding wizard
  --decline-ai-consent  Decline AI consent and bypass onboarding wizard
                        (disables AI, scrubs stored document vectors, and
                        purges writable local model caches)
  --defer-model-download
                        Skip automatic AI model download and use local
                        keyword/TF-IDF fallback
  --prefetch-without-runtime
                        Allow downloading ONNX model weights even when
                        optional 'onnxruntime' is not installed
  --skip-wizard         Bypass onboarding wizard modal during startup
  --non-interactive     Run in non-interactive mode and bypass interactive
                        modal dialogs
```

##### `diagnostics`
```text
usage: sortify diagnostics [-h]
                           [--settings-file SETTINGS_FILE | --profile PROFILE]
                           [--create-profile] [-q] [--no-color] [--json]
                           [--accept-ai-consent | --decline-ai-consent]
                           [--defer-model-download]
                           [--prefetch-without-runtime] [--skip-wizard]
                           [--non-interactive]
                           {export,doctor} ...

positional arguments:
  {export,doctor}       Diagnostics actions
    export              Export a redacted 0o600 diagnostic log report
    doctor              Check local log, config, database, and AI runtime
                        status without leaking secrets

options:
  -h, --help            show this help message and exit
  --settings-file SETTINGS_FILE
                        Path to an explicit Sortify settings.json file
  --profile PROFILE     Named configuration profile under
                        ~/.autosorter/profiles/<name>.json
  --create-profile      Allow creating a new named profile file if --profile
                        does not exist yet
  -q, --quiet           Suppress informational prints and non-essential
                        progress output
  --no-color            Disable ANSI color and style formatting
  --json                Output response in structured JSON format
  --accept-ai-consent   Pre-configure AI consent as granted and bypass
                        onboarding wizard
  --decline-ai-consent  Decline AI consent and bypass onboarding wizard
                        (disables AI, scrubs stored document vectors, and
                        purges writable local model caches)
  --defer-model-download
                        Skip automatic AI model download and use local
                        keyword/TF-IDF fallback
  --prefetch-without-runtime
                        Allow downloading ONNX model weights even when
                        optional 'onnxruntime' is not installed
  --skip-wizard         Bypass onboarding wizard modal during startup
  --non-interactive     Run in non-interactive mode and bypass interactive
                        modal dialogs
```

###### `diagnostics export`
```text
usage: sortify diagnostics export [-h]
                                  [--settings-file SETTINGS_FILE | --profile PROFILE]
                                  [--create-profile] [-q] [--no-color]
                                  [--json]
                                  [--accept-ai-consent | --decline-ai-consent]
                                  [--defer-model-download]
                                  [--prefetch-without-runtime] [--skip-wizard]
                                  [--non-interactive] [--output OUTPUT]

options:
  -h, --help            show this help message and exit
  --settings-file SETTINGS_FILE
                        Path to an explicit Sortify settings.json file
  --profile PROFILE     Named configuration profile under
                        ~/.autosorter/profiles/<name>.json
  --create-profile      Allow creating a new named profile file if --profile
                        does not exist yet
  -q, --quiet           Suppress informational prints and non-essential
                        progress output
  --no-color            Disable ANSI color and style formatting
  --json                Output response in structured JSON format
  --accept-ai-consent   Pre-configure AI consent as granted and bypass
                        onboarding wizard
  --decline-ai-consent  Decline AI consent and bypass onboarding wizard
                        (disables AI, scrubs stored document vectors, and
                        purges writable local model caches)
  --defer-model-download
                        Skip automatic AI model download and use local
                        keyword/TF-IDF fallback
  --prefetch-without-runtime
                        Allow downloading ONNX model weights even when
                        optional 'onnxruntime' is not installed
  --skip-wizard         Bypass onboarding wizard modal during startup
  --non-interactive     Run in non-interactive mode and bypass interactive
                        modal dialogs
  --output OUTPUT, -o OUTPUT
                        Optional explicit destination file path for the
                        scrubbed diagnostics report
```

###### `diagnostics doctor`
```text
usage: sortify diagnostics doctor [-h]
                                  [--settings-file SETTINGS_FILE | --profile PROFILE]
                                  [--create-profile] [-q] [--no-color]
                                  [--json]
                                  [--accept-ai-consent | --decline-ai-consent]
                                  [--defer-model-download]
                                  [--prefetch-without-runtime] [--skip-wizard]
                                  [--non-interactive] [--strict]

options:
  -h, --help            show this help message and exit
  --settings-file SETTINGS_FILE
                        Path to an explicit Sortify settings.json file
  --profile PROFILE     Named configuration profile under
                        ~/.autosorter/profiles/<name>.json
  --create-profile      Allow creating a new named profile file if --profile
                        does not exist yet
  -q, --quiet           Suppress informational prints and non-essential
                        progress output
  --no-color            Disable ANSI color and style formatting
  --json                Output response in structured JSON format
  --accept-ai-consent   Pre-configure AI consent as granted and bypass
                        onboarding wizard
  --decline-ai-consent  Decline AI consent and bypass onboarding wizard
                        (disables AI, scrubs stored document vectors, and
                        purges writable local model caches)
  --defer-model-download
                        Skip automatic AI model download and use local
                        keyword/TF-IDF fallback
  --prefetch-without-runtime
                        Allow downloading ONNX model weights even when
                        optional 'onnxruntime' is not installed
  --skip-wizard         Bypass onboarding wizard modal during startup
  --non-interactive     Run in non-interactive mode and bypass interactive
                        modal dialogs
  --strict              Treat missing or fallback optional AI runtimes as
                        degraded (exit code 1)
```

##### `ledger`
```text
usage: sortify ledger [-h] [--settings-file SETTINGS_FILE | --profile PROFILE]
                      [--create-profile] [-q] [--no-color] [--json]
                      [--accept-ai-consent | --decline-ai-consent]
                      [--defer-model-download] [--prefetch-without-runtime]
                      [--skip-wizard] [--non-interactive]
                      {status,reconcile,retry,purge,export} ...

positional arguments:
  {status,reconcile,retry,purge,export}
                        Ledger subcommands
    status              Display incomplete or pending transaction ledger
                        entries
    reconcile           Execute automated headless reconciliation for
                        interrupted file moves
    retry               Retry unresolved failed file moves with MoveLedger
                        journaling and SHA-256 verification
    purge               Purge completed or session transaction ledger records
    export              Export session history transaction records as CSV or
                        JSON audit log

options:
  -h, --help            show this help message and exit
  --settings-file SETTINGS_FILE
                        Path to an explicit Sortify settings.json file
  --profile PROFILE     Named configuration profile under
                        ~/.autosorter/profiles/<name>.json
  --create-profile      Allow creating a new named profile file if --profile
                        does not exist yet
  -q, --quiet           Suppress informational prints and non-essential
                        progress output
  --no-color            Disable ANSI color and style formatting
  --json                Output response in structured JSON format
  --accept-ai-consent   Pre-configure AI consent as granted and bypass
                        onboarding wizard
  --decline-ai-consent  Decline AI consent and bypass onboarding wizard
                        (disables AI, scrubs stored document vectors, and
                        purges writable local model caches)
  --defer-model-download
                        Skip automatic AI model download and use local
                        keyword/TF-IDF fallback
  --prefetch-without-runtime
                        Allow downloading ONNX model weights even when
                        optional 'onnxruntime' is not installed
  --skip-wizard         Bypass onboarding wizard modal during startup
  --non-interactive     Run in non-interactive mode and bypass interactive
                        modal dialogs
```

For comprehensive operational procedures, headless transaction reconciliation workflows, state transition handling, and stale daemon lock cleanup, refer to the dedicated [Ledger Reconciliation Runbook](runbooks/ledger_reconciliation.md).

###### `ledger status`
```text
usage: sortify ledger status [-h]
                             [--settings-file SETTINGS_FILE | --profile PROFILE]
                             [--create-profile] [-q] [--no-color] [--json]
                             [--accept-ai-consent | --decline-ai-consent]
                             [--defer-model-download]
                             [--prefetch-without-runtime] [--skip-wizard]
                             [--non-interactive] [--ledger-db LEDGER_DB]
                             [--session-id SESSION_ID] [--failed] [--aborted]
                             [--dead-letter]

options:
  -h, --help            show this help message and exit
  --settings-file SETTINGS_FILE
                        Path to an explicit Sortify settings.json file
  --profile PROFILE     Named configuration profile under
                        ~/.autosorter/profiles/<name>.json
  --create-profile      Allow creating a new named profile file if --profile
                        does not exist yet
  -q, --quiet           Suppress informational prints and non-essential
                        progress output
  --no-color            Disable ANSI color and style formatting
  --json                Output response in structured JSON format
  --accept-ai-consent   Pre-configure AI consent as granted and bypass
                        onboarding wizard
  --decline-ai-consent  Decline AI consent and bypass onboarding wizard
                        (disables AI, scrubs stored document vectors, and
                        purges writable local model caches)
  --defer-model-download
                        Skip automatic AI model download and use local
                        keyword/TF-IDF fallback
  --prefetch-without-runtime
                        Allow downloading ONNX model weights even when
                        optional 'onnxruntime' is not installed
  --skip-wizard         Bypass onboarding wizard modal during startup
  --non-interactive     Run in non-interactive mode and bypass interactive
                        modal dialogs
  --ledger-db LEDGER_DB
                        Path to sidecar transaction ledger database file
  --session-id SESSION_ID
                        Filter pending entries by session ID
  --failed              Filter for failed and aborted transaction records
  --aborted             Filter specifically for aborted transaction records
  --dead-letter         Filter specifically for dead-lettered failed
                        transaction records
```

###### `ledger reconcile`
```text
usage: sortify ledger reconcile [-h]
                                [--settings-file SETTINGS_FILE | --profile PROFILE]
                                [--create-profile] [-q] [--no-color] [--json]
                                [--accept-ai-consent | --decline-ai-consent]
                                [--defer-model-download]
                                [--prefetch-without-runtime] [--skip-wizard]
                                [--non-interactive] [--ledger-db LEDGER_DB]
                                [-y] [--dry-run]

options:
  -h, --help            show this help message and exit
  --settings-file SETTINGS_FILE
                        Path to an explicit Sortify settings.json file
  --profile PROFILE     Named configuration profile under
                        ~/.autosorter/profiles/<name>.json
  --create-profile      Allow creating a new named profile file if --profile
                        does not exist yet
  -q, --quiet           Suppress informational prints and non-essential
                        progress output
  --no-color            Disable ANSI color and style formatting
  --json                Output response in structured JSON format
  --accept-ai-consent   Pre-configure AI consent as granted and bypass
                        onboarding wizard
  --decline-ai-consent  Decline AI consent and bypass onboarding wizard
                        (disables AI, scrubs stored document vectors, and
                        purges writable local model caches)
  --defer-model-download
                        Skip automatic AI model download and use local
                        keyword/TF-IDF fallback
  --prefetch-without-runtime
                        Allow downloading ONNX model weights even when
                        optional 'onnxruntime' is not installed
  --skip-wizard         Bypass onboarding wizard modal during startup
  --non-interactive     Run in non-interactive mode and bypass interactive
                        modal dialogs
  --ledger-db LEDGER_DB
                        Path to sidecar transaction ledger database file
  -y, --yes             Confirm transaction ledger reconciliation without
                        prompting
  --dry-run             Preview incomplete ledger transactions that would be
                        reconciled without modifying files or database
```

###### `ledger retry`
```text
usage: sortify ledger retry [-h]
                            [--settings-file SETTINGS_FILE | --profile PROFILE]
                            [--create-profile] [-q] [--no-color] [--json]
                            [--accept-ai-consent | --decline-ai-consent]
                            [--defer-model-download]
                            [--prefetch-without-runtime] [--skip-wizard]
                            [--non-interactive] [--ledger-db LEDGER_DB]
                            [--session-id SESSION_ID] [--latest]
                            [--entry-id ENTRY_ID] [-y] [--dry-run]
                            [--dead-letter] [--reset-dead-letter]

options:
  -h, --help            show this help message and exit
  --settings-file SETTINGS_FILE
                        Path to an explicit Sortify settings.json file
  --profile PROFILE     Named configuration profile under
                        ~/.autosorter/profiles/<name>.json
  --create-profile      Allow creating a new named profile file if --profile
                        does not exist yet
  -q, --quiet           Suppress informational prints and non-essential
                        progress output
  --no-color            Disable ANSI color and style formatting
  --json                Output response in structured JSON format
  --accept-ai-consent   Pre-configure AI consent as granted and bypass
                        onboarding wizard
  --decline-ai-consent  Decline AI consent and bypass onboarding wizard
                        (disables AI, scrubs stored document vectors, and
                        purges writable local model caches)
  --defer-model-download
                        Skip automatic AI model download and use local
                        keyword/TF-IDF fallback
  --prefetch-without-runtime
                        Allow downloading ONNX model weights even when
                        optional 'onnxruntime' is not installed
  --skip-wizard         Bypass onboarding wizard modal during startup
  --non-interactive     Run in non-interactive mode and bypass interactive
                        modal dialogs
  --ledger-db LEDGER_DB
                        Path to sidecar transaction ledger database file
  --session-id SESSION_ID
                        Retry failed entries for a specific session ID
  --latest              Retry failed entries from the most recent session with
                        unresolved failures
  --entry-id ENTRY_ID   Retry a specific failed ledger entry ID (repeatable,
                        e.g. <session_id>:<seq>)
  -y, --yes             Confirm retrying failed moves or resetting dead-letter
                        entries without prompting
  --dry-run             Preview eligible failed or dead-letter entries without
                        moving files or writing to the ledger
  --dead-letter         List dead-lettered failed entries with classified
                        causes and remediation steps without retrying
  --reset-dead-letter   Reset matching dead-lettered entries (clearing retry
                        count and dead-letter mark) for a fresh retry
```

###### `ledger purge`
```text
usage: sortify ledger purge [-h]
                            [--settings-file SETTINGS_FILE | --profile PROFILE]
                            [--create-profile] [-q] [--no-color] [--json]
                            [--accept-ai-consent | --decline-ai-consent]
                            [--defer-model-download]
                            [--prefetch-without-runtime] [--skip-wizard]
                            [--non-interactive] [--ledger-db LEDGER_DB]
                            [--session-id SESSION_ID] [--completed] [--failed]
                            [--aborted] [-y] [--dry-run] [--force]

options:
  -h, --help            show this help message and exit
  --settings-file SETTINGS_FILE
                        Path to an explicit Sortify settings.json file
  --profile PROFILE     Named configuration profile under
                        ~/.autosorter/profiles/<name>.json
  --create-profile      Allow creating a new named profile file if --profile
                        does not exist yet
  -q, --quiet           Suppress informational prints and non-essential
                        progress output
  --no-color            Disable ANSI color and style formatting
  --json                Output response in structured JSON format
  --accept-ai-consent   Pre-configure AI consent as granted and bypass
                        onboarding wizard
  --decline-ai-consent  Decline AI consent and bypass onboarding wizard
                        (disables AI, scrubs stored document vectors, and
                        purges writable local model caches)
  --defer-model-download
                        Skip automatic AI model download and use local
                        keyword/TF-IDF fallback
  --prefetch-without-runtime
                        Allow downloading ONNX model weights even when
                        optional 'onnxruntime' is not installed
  --skip-wizard         Bypass onboarding wizard modal during startup
  --non-interactive     Run in non-interactive mode and bypass interactive
                        modal dialogs
  --ledger-db LEDGER_DB
                        Path to sidecar transaction ledger database file
  --session-id SESSION_ID
                        Purge entries for a specific session ID
  --completed           Purge all completed transaction records
  --failed              Purge all failed and aborted transaction records
  --aborted             Purge all aborted transaction records
  -y, --yes             Confirm purging matching ledger records without
                        prompting
  --dry-run             Preview matching ledger record count without deleting
                        records
  --force               Alias for --yes; bypass confirmation prompt when
                        purging records
```

###### `ledger export`
```text
usage: sortify ledger export [-h]
                             [--settings-file SETTINGS_FILE | --profile PROFILE]
                             [--create-profile] [-q] [--no-color] [--json]
                             [--accept-ai-consent | --decline-ai-consent]
                             [--defer-model-download]
                             [--prefetch-without-runtime] [--skip-wizard]
                             [--non-interactive] [--ledger-db LEDGER_DB]
                             [--session-id SESSION_ID] [-o OUTPUT]
                             [-f {csv,json}] [--csv]

options:
  -h, --help            show this help message and exit
  --settings-file SETTINGS_FILE
                        Path to an explicit Sortify settings.json file
  --profile PROFILE     Named configuration profile under
                        ~/.autosorter/profiles/<name>.json
  --create-profile      Allow creating a new named profile file if --profile
                        does not exist yet
  -q, --quiet           Suppress informational prints and non-essential
                        progress output
  --no-color            Disable ANSI color and style formatting
  --json                Output response in structured JSON format
  --accept-ai-consent   Pre-configure AI consent as granted and bypass
                        onboarding wizard
  --decline-ai-consent  Decline AI consent and bypass onboarding wizard
                        (disables AI, scrubs stored document vectors, and
                        purges writable local model caches)
  --defer-model-download
                        Skip automatic AI model download and use local
                        keyword/TF-IDF fallback
  --prefetch-without-runtime
                        Allow downloading ONNX model weights even when
                        optional 'onnxruntime' is not installed
  --skip-wizard         Bypass onboarding wizard modal during startup
  --non-interactive     Run in non-interactive mode and bypass interactive
                        modal dialogs
  --ledger-db LEDGER_DB
                        Path to sidecar transaction ledger database file
  --session-id SESSION_ID
                        Export entries for a specific session ID
  -o OUTPUT, --output OUTPUT
                        Output file path for exported audit log
  -f {csv,json}, --format {csv,json}
                        Audit log export format (csv or json)
  --csv                 Export audit log in CSV format
```

##### `model`
```text
usage: sortify model [-h] [--settings-file SETTINGS_FILE | --profile PROFILE]
                     [--create-profile] [-q] [--no-color] [--json]
                     [--accept-ai-consent | --decline-ai-consent]
                     [--defer-model-download] [--prefetch-without-runtime]
                     [--skip-wizard] [--non-interactive]
                     {status,download,verify,remove,delete} ...

positional arguments:
  {status,download,verify,remove,delete}
                        Model management subcommands
    status              Display AI consent state, local model bundle
                        readiness, and verification status
    download            Download and cryptographically verify local ONNX model
                        weights
    verify              Verify SHA-256 hashes and integrity of local model
                        bundle files
    remove (delete)     Unload in-memory AI models and delete local cached
                        model files

options:
  -h, --help            show this help message and exit
  --settings-file SETTINGS_FILE
                        Path to an explicit Sortify settings.json file
  --profile PROFILE     Named configuration profile under
                        ~/.autosorter/profiles/<name>.json
  --create-profile      Allow creating a new named profile file if --profile
                        does not exist yet
  -q, --quiet           Suppress informational prints and non-essential
                        progress output
  --no-color            Disable ANSI color and style formatting
  --json                Output response in structured JSON format
  --accept-ai-consent   Pre-configure AI consent as granted and bypass
                        onboarding wizard
  --decline-ai-consent  Decline AI consent and bypass onboarding wizard
                        (disables AI, scrubs stored document vectors, and
                        purges writable local model caches)
  --defer-model-download
                        Skip automatic AI model download and use local
                        keyword/TF-IDF fallback
  --prefetch-without-runtime
                        Allow downloading ONNX model weights even when
                        optional 'onnxruntime' is not installed
  --skip-wizard         Bypass onboarding wizard modal during startup
  --non-interactive     Run in non-interactive mode and bypass interactive
                        modal dialogs
```

###### `model status`
```text
usage: sortify model status [-h]
                            [--settings-file SETTINGS_FILE | --profile PROFILE]
                            [--create-profile] [-q] [--no-color] [--json]
                            [--accept-ai-consent | --decline-ai-consent]
                            [--defer-model-download]
                            [--prefetch-without-runtime] [--skip-wizard]
                            [--non-interactive] [--model-dir MODEL_DIR]

options:
  -h, --help            show this help message and exit
  --settings-file SETTINGS_FILE
                        Path to an explicit Sortify settings.json file
  --profile PROFILE     Named configuration profile under
                        ~/.autosorter/profiles/<name>.json
  --create-profile      Allow creating a new named profile file if --profile
                        does not exist yet
  -q, --quiet           Suppress informational prints and non-essential
                        progress output
  --no-color            Disable ANSI color and style formatting
  --json                Output response in structured JSON format
  --accept-ai-consent   Pre-configure AI consent as granted and bypass
                        onboarding wizard
  --decline-ai-consent  Decline AI consent and bypass onboarding wizard
                        (disables AI, scrubs stored document vectors, and
                        purges writable local model caches)
  --defer-model-download
                        Skip automatic AI model download and use local
                        keyword/TF-IDF fallback
  --prefetch-without-runtime
                        Allow downloading ONNX model weights even when
                        optional 'onnxruntime' is not installed
  --skip-wizard         Bypass onboarding wizard modal during startup
  --non-interactive     Run in non-interactive mode and bypass interactive
                        modal dialogs
  --model-dir MODEL_DIR
                        Explicit local model directory path override
```

###### `model download`
```text
usage: sortify model download [-h]
                              [--settings-file SETTINGS_FILE | --profile PROFILE]
                              [--create-profile] [-q] [--no-color] [--json]
                              [--accept-ai-consent | --decline-ai-consent]
                              [--defer-model-download]
                              [--prefetch-without-runtime] [--skip-wizard]
                              [--non-interactive] [--model-dir MODEL_DIR]
                              [--url URL] [--proxy PROXY] [--force]

options:
  -h, --help            show this help message and exit
  --settings-file SETTINGS_FILE
                        Path to an explicit Sortify settings.json file
  --profile PROFILE     Named configuration profile under
                        ~/.autosorter/profiles/<name>.json
  --create-profile      Allow creating a new named profile file if --profile
                        does not exist yet
  -q, --quiet           Suppress informational prints and non-essential
                        progress output
  --no-color            Disable ANSI color and style formatting
  --json                Output response in structured JSON format
  --accept-ai-consent   Pre-configure AI consent as granted and bypass
                        onboarding wizard
  --decline-ai-consent  Decline AI consent and bypass onboarding wizard
                        (disables AI, scrubs stored document vectors, and
                        purges writable local model caches)
  --defer-model-download
                        Skip automatic AI model download and use local
                        keyword/TF-IDF fallback
  --prefetch-without-runtime
                        Allow downloading ONNX model weights even when
                        optional 'onnxruntime' is not installed
  --skip-wizard         Bypass onboarding wizard modal during startup
  --non-interactive     Run in non-interactive mode and bypass interactive
                        modal dialogs
  --model-dir MODEL_DIR
                        Explicit local model directory path override
  --url URL             HTTPS allowlisted model weights URL
  --proxy PROXY         HTTP/HTTPS proxy URL for model download transfers
  --force               Re-download model weights even if verified files
                        already exist
```

###### `model verify`
```text
usage: sortify model verify [-h]
                            [--settings-file SETTINGS_FILE | --profile PROFILE]
                            [--create-profile] [-q] [--no-color] [--json]
                            [--accept-ai-consent | --decline-ai-consent]
                            [--defer-model-download]
                            [--prefetch-without-runtime] [--skip-wizard]
                            [--non-interactive] [--model-dir MODEL_DIR]

options:
  -h, --help            show this help message and exit
  --settings-file SETTINGS_FILE
                        Path to an explicit Sortify settings.json file
  --profile PROFILE     Named configuration profile under
                        ~/.autosorter/profiles/<name>.json
  --create-profile      Allow creating a new named profile file if --profile
                        does not exist yet
  -q, --quiet           Suppress informational prints and non-essential
                        progress output
  --no-color            Disable ANSI color and style formatting
  --json                Output response in structured JSON format
  --accept-ai-consent   Pre-configure AI consent as granted and bypass
                        onboarding wizard
  --decline-ai-consent  Decline AI consent and bypass onboarding wizard
                        (disables AI, scrubs stored document vectors, and
                        purges writable local model caches)
  --defer-model-download
                        Skip automatic AI model download and use local
                        keyword/TF-IDF fallback
  --prefetch-without-runtime
                        Allow downloading ONNX model weights even when
                        optional 'onnxruntime' is not installed
  --skip-wizard         Bypass onboarding wizard modal during startup
  --non-interactive     Run in non-interactive mode and bypass interactive
                        modal dialogs
  --model-dir MODEL_DIR
                        Explicit local model directory path override
```

###### `model remove`
```text
usage: sortify model remove [-h]
                            [--settings-file SETTINGS_FILE | --profile PROFILE]
                            [--create-profile] [-q] [--no-color] [--json]
                            [--accept-ai-consent | --decline-ai-consent]
                            [--defer-model-download]
                            [--prefetch-without-runtime] [--skip-wizard]
                            [--non-interactive] [--model-dir MODEL_DIR] [-y]
                            [--dry-run]

options:
  -h, --help            show this help message and exit
  --settings-file SETTINGS_FILE
                        Path to an explicit Sortify settings.json file
  --profile PROFILE     Named configuration profile under
                        ~/.autosorter/profiles/<name>.json
  --create-profile      Allow creating a new named profile file if --profile
                        does not exist yet
  -q, --quiet           Suppress informational prints and non-essential
                        progress output
  --no-color            Disable ANSI color and style formatting
  --json                Output response in structured JSON format
  --accept-ai-consent   Pre-configure AI consent as granted and bypass
                        onboarding wizard
  --decline-ai-consent  Decline AI consent and bypass onboarding wizard
                        (disables AI, scrubs stored document vectors, and
                        purges writable local model caches)
  --defer-model-download
                        Skip automatic AI model download and use local
                        keyword/TF-IDF fallback
  --prefetch-without-runtime
                        Allow downloading ONNX model weights even when
                        optional 'onnxruntime' is not installed
  --skip-wizard         Bypass onboarding wizard modal during startup
  --non-interactive     Run in non-interactive mode and bypass interactive
                        modal dialogs
  --model-dir MODEL_DIR
                        Explicit local model directory path override
  -y, --yes             Confirm deleting cached model files without prompting
  --dry-run             Preview local model bundle path and size without
                        deleting files
```

###### `model delete`
```text
usage: sortify model remove [-h]
                            [--settings-file SETTINGS_FILE | --profile PROFILE]
                            [--create-profile] [-q] [--no-color] [--json]
                            [--accept-ai-consent | --decline-ai-consent]
                            [--defer-model-download]
                            [--prefetch-without-runtime] [--skip-wizard]
                            [--non-interactive] [--model-dir MODEL_DIR] [-y]
                            [--dry-run]

options:
  -h, --help            show this help message and exit
  --settings-file SETTINGS_FILE
                        Path to an explicit Sortify settings.json file
  --profile PROFILE     Named configuration profile under
                        ~/.autosorter/profiles/<name>.json
  --create-profile      Allow creating a new named profile file if --profile
                        does not exist yet
  -q, --quiet           Suppress informational prints and non-essential
                        progress output
  --no-color            Disable ANSI color and style formatting
  --json                Output response in structured JSON format
  --accept-ai-consent   Pre-configure AI consent as granted and bypass
                        onboarding wizard
  --decline-ai-consent  Decline AI consent and bypass onboarding wizard
                        (disables AI, scrubs stored document vectors, and
                        purges writable local model caches)
  --defer-model-download
                        Skip automatic AI model download and use local
                        keyword/TF-IDF fallback
  --prefetch-without-runtime
                        Allow downloading ONNX model weights even when
                        optional 'onnxruntime' is not installed
  --skip-wizard         Bypass onboarding wizard modal during startup
  --non-interactive     Run in non-interactive mode and bypass interactive
                        modal dialogs
  --model-dir MODEL_DIR
                        Explicit local model directory path override
  -y, --yes             Confirm deleting cached model files without prompting
  --dry-run             Preview local model bundle path and size without
                        deleting files
```

##### `quarantine`
```text
usage: sortify quarantine [-h]
                          [--settings-file SETTINGS_FILE | --profile PROFILE]
                          [--create-profile] [-q] [--no-color] [--json]
                          [--accept-ai-consent | --decline-ai-consent]
                          [--defer-model-download]
                          [--prefetch-without-runtime] [--skip-wizard]
                          [--non-interactive]
                          {list,inspect,process,release,dismiss} ...

positional arguments:
  {list,inspect,process,release,dismiss}
                        Quarantine subcommands
    list                List staged and quarantined compliance items
    inspect             Inspect a specific quarantine job record and audit
                        trail
    process             Trigger forensic scanning and policy evaluation for
                        quarantine jobs
    release             Release quarantined items to destination directory
    dismiss             Dismiss quarantine items with explicit file
                        disposition (restore source or move to OS Trash)

options:
  -h, --help            show this help message and exit
  --settings-file SETTINGS_FILE
                        Path to an explicit Sortify settings.json file
  --profile PROFILE     Named configuration profile under
                        ~/.autosorter/profiles/<name>.json
  --create-profile      Allow creating a new named profile file if --profile
                        does not exist yet
  -q, --quiet           Suppress informational prints and non-essential
                        progress output
  --no-color            Disable ANSI color and style formatting
  --json                Output response in structured JSON format
  --accept-ai-consent   Pre-configure AI consent as granted and bypass
                        onboarding wizard
  --decline-ai-consent  Decline AI consent and bypass onboarding wizard
                        (disables AI, scrubs stored document vectors, and
                        purges writable local model caches)
  --defer-model-download
                        Skip automatic AI model download and use local
                        keyword/TF-IDF fallback
  --prefetch-without-runtime
                        Allow downloading ONNX model weights even when
                        optional 'onnxruntime' is not installed
  --skip-wizard         Bypass onboarding wizard modal during startup
  --non-interactive     Run in non-interactive mode and bypass interactive
                        modal dialogs
```

###### `quarantine list`
```text
usage: sortify quarantine list [-h]
                               [--settings-file SETTINGS_FILE | --profile PROFILE]
                               [--create-profile] [-q] [--no-color] [--json]
                               [--accept-ai-consent | --decline-ai-consent]
                               [--defer-model-download]
                               [--prefetch-without-runtime] [--skip-wizard]
                               [--non-interactive] [--db-path DB_PATH]
                               [--status STATUS] [--base-dir BASE_DIR]

options:
  -h, --help            show this help message and exit
  --settings-file SETTINGS_FILE
                        Path to an explicit Sortify settings.json file
  --profile PROFILE     Named configuration profile under
                        ~/.autosorter/profiles/<name>.json
  --create-profile      Allow creating a new named profile file if --profile
                        does not exist yet
  -q, --quiet           Suppress informational prints and non-essential
                        progress output
  --no-color            Disable ANSI color and style formatting
  --json                Output response in structured JSON format
  --accept-ai-consent   Pre-configure AI consent as granted and bypass
                        onboarding wizard
  --decline-ai-consent  Decline AI consent and bypass onboarding wizard
                        (disables AI, scrubs stored document vectors, and
                        purges writable local model caches)
  --defer-model-download
                        Skip automatic AI model download and use local
                        keyword/TF-IDF fallback
  --prefetch-without-runtime
                        Allow downloading ONNX model weights even when
                        optional 'onnxruntime' is not installed
  --skip-wizard         Bypass onboarding wizard modal during startup
  --non-interactive     Run in non-interactive mode and bypass interactive
                        modal dialogs
  --db-path DB_PATH     Path to database file
  --status STATUS       Filter items by quarantine status (ACTIVE, ALL,
                        STAGED, QUARANTINED, MANUAL_REVIEW_REQUIRED,
                        IN_INSPECTION, REDACTED, ARCHIVED, UNARCHIVED,
                        RELEASED, DISMISSED)
  --base-dir BASE_DIR   Filter items by base directory
```

###### `quarantine inspect`
```text
usage: sortify quarantine inspect [-h]
                                  [--settings-file SETTINGS_FILE | --profile PROFILE]
                                  [--create-profile] [-q] [--no-color]
                                  [--json]
                                  [--accept-ai-consent | --decline-ai-consent]
                                  [--defer-model-download]
                                  [--prefetch-without-runtime] [--skip-wizard]
                                  [--non-interactive] [--db-path DB_PATH]
                                  [--job-id JOB_ID]
                                  [JOB_ID]

positional arguments:
  JOB_ID                Quarantine job ID

options:
  -h, --help            show this help message and exit
  --settings-file SETTINGS_FILE
                        Path to an explicit Sortify settings.json file
  --profile PROFILE     Named configuration profile under
                        ~/.autosorter/profiles/<name>.json
  --create-profile      Allow creating a new named profile file if --profile
                        does not exist yet
  -q, --quiet           Suppress informational prints and non-essential
                        progress output
  --no-color            Disable ANSI color and style formatting
  --json                Output response in structured JSON format
  --accept-ai-consent   Pre-configure AI consent as granted and bypass
                        onboarding wizard
  --decline-ai-consent  Decline AI consent and bypass onboarding wizard
                        (disables AI, scrubs stored document vectors, and
                        purges writable local model caches)
  --defer-model-download
                        Skip automatic AI model download and use local
                        keyword/TF-IDF fallback
  --prefetch-without-runtime
                        Allow downloading ONNX model weights even when
                        optional 'onnxruntime' is not installed
  --skip-wizard         Bypass onboarding wizard modal during startup
  --non-interactive     Run in non-interactive mode and bypass interactive
                        modal dialogs
  --db-path DB_PATH     Path to database file
  --job-id JOB_ID       Quarantine job ID
```

###### `quarantine process`
```text
usage: sortify quarantine process [-h]
                                  [--settings-file SETTINGS_FILE | --profile PROFILE]
                                  [--create-profile] [-q] [--no-color]
                                  [--json]
                                  [--accept-ai-consent | --decline-ai-consent]
                                  [--defer-model-download]
                                  [--prefetch-without-runtime] [--skip-wizard]
                                  [--non-interactive] [--db-path DB_PATH]
                                  [--job-id JOB_ID] [--job-ids JOB_IDS]
                                  [--timeout TIMEOUT]
                                  [JOB_ID ...]

positional arguments:
  JOB_ID                Quarantine job ID(s)

options:
  -h, --help            show this help message and exit
  --settings-file SETTINGS_FILE
                        Path to an explicit Sortify settings.json file
  --profile PROFILE     Named configuration profile under
                        ~/.autosorter/profiles/<name>.json
  --create-profile      Allow creating a new named profile file if --profile
                        does not exist yet
  -q, --quiet           Suppress informational prints and non-essential
                        progress output
  --no-color            Disable ANSI color and style formatting
  --json                Output response in structured JSON format
  --accept-ai-consent   Pre-configure AI consent as granted and bypass
                        onboarding wizard
  --decline-ai-consent  Decline AI consent and bypass onboarding wizard
                        (disables AI, scrubs stored document vectors, and
                        purges writable local model caches)
  --defer-model-download
                        Skip automatic AI model download and use local
                        keyword/TF-IDF fallback
  --prefetch-without-runtime
                        Allow downloading ONNX model weights even when
                        optional 'onnxruntime' is not installed
  --skip-wizard         Bypass onboarding wizard modal during startup
  --non-interactive     Run in non-interactive mode and bypass interactive
                        modal dialogs
  --db-path DB_PATH     Path to database file
  --job-id JOB_ID       Quarantine job ID
  --job-ids JOB_IDS     Comma-separated list of quarantine job IDs
  --timeout TIMEOUT     Forensic scan timeout in seconds (default 300.0)
```

###### `quarantine release`
```text
usage: sortify quarantine release [-h]
                                  [--settings-file SETTINGS_FILE | --profile PROFILE]
                                  [--create-profile] [-q] [--no-color]
                                  [--json]
                                  [--accept-ai-consent | --decline-ai-consent]
                                  [--defer-model-download]
                                  [--prefetch-without-runtime] [--skip-wizard]
                                  [--non-interactive] [--db-path DB_PATH]
                                  [--job-id JOB_ID] [--job-ids JOB_IDS]
                                  [--dest-dir DEST_DIR]
                                  [--conflict-policy {rename,skip,overwrite}]
                                  [--allow-external-dest] [-y] [--dry-run]
                                  [JOB_ID ...]

positional arguments:
  JOB_ID                Quarantine job ID(s)

options:
  -h, --help            show this help message and exit
  --settings-file SETTINGS_FILE
                        Path to an explicit Sortify settings.json file
  --profile PROFILE     Named configuration profile under
                        ~/.autosorter/profiles/<name>.json
  --create-profile      Allow creating a new named profile file if --profile
                        does not exist yet
  -q, --quiet           Suppress informational prints and non-essential
                        progress output
  --no-color            Disable ANSI color and style formatting
  --json                Output response in structured JSON format
  --accept-ai-consent   Pre-configure AI consent as granted and bypass
                        onboarding wizard
  --decline-ai-consent  Decline AI consent and bypass onboarding wizard
                        (disables AI, scrubs stored document vectors, and
                        purges writable local model caches)
  --defer-model-download
                        Skip automatic AI model download and use local
                        keyword/TF-IDF fallback
  --prefetch-without-runtime
                        Allow downloading ONNX model weights even when
                        optional 'onnxruntime' is not installed
  --skip-wizard         Bypass onboarding wizard modal during startup
  --non-interactive     Run in non-interactive mode and bypass interactive
                        modal dialogs
  --db-path DB_PATH     Path to database file
  --job-id JOB_ID       Quarantine job ID
  --job-ids JOB_IDS     Comma-separated list of quarantine job IDs
  --dest-dir DEST_DIR   Target destination directory for released file
  --conflict-policy {rename,skip,overwrite}
                        Conflict resolution policy when destination file
                        exists (rename, skip, overwrite; default: configured
                        CONFLICT_POLICY or rename)
  --allow-external-dest
                        Allow release destination outside base directory
                        boundary
  -y, --yes             Confirm releasing quarantined files without prompting
  --dry-run             Preview quarantined items that would be released
                        without moving files or modifying the database
```

###### `quarantine dismiss`
```text
usage: sortify quarantine dismiss [-h]
                                  [--settings-file SETTINGS_FILE | --profile PROFILE]
                                  [--create-profile] [-q] [--no-color]
                                  [--json]
                                  [--accept-ai-consent | --decline-ai-consent]
                                  [--defer-model-download]
                                  [--prefetch-without-runtime] [--skip-wizard]
                                  [--non-interactive] [--db-path DB_PATH]
                                  [--job-id JOB_ID] [--job-ids JOB_IDS]
                                  [--restore-source] [--trash] [-y]
                                  [--dry-run]
                                  [JOB_ID ...]

positional arguments:
  JOB_ID                Quarantine job ID(s)

options:
  -h, --help            show this help message and exit
  --settings-file SETTINGS_FILE
                        Path to an explicit Sortify settings.json file
  --profile PROFILE     Named configuration profile under
                        ~/.autosorter/profiles/<name>.json
  --create-profile      Allow creating a new named profile file if --profile
                        does not exist yet
  -q, --quiet           Suppress informational prints and non-essential
                        progress output
  --no-color            Disable ANSI color and style formatting
  --json                Output response in structured JSON format
  --accept-ai-consent   Pre-configure AI consent as granted and bypass
                        onboarding wizard
  --decline-ai-consent  Decline AI consent and bypass onboarding wizard
                        (disables AI, scrubs stored document vectors, and
                        purges writable local model caches)
  --defer-model-download
                        Skip automatic AI model download and use local
                        keyword/TF-IDF fallback
  --prefetch-without-runtime
                        Allow downloading ONNX model weights even when
                        optional 'onnxruntime' is not installed
  --skip-wizard         Bypass onboarding wizard modal during startup
  --non-interactive     Run in non-interactive mode and bypass interactive
                        modal dialogs
  --db-path DB_PATH     Path to database file
  --job-id JOB_ID       Quarantine job ID
  --job-ids JOB_IDS     Comma-separated list of quarantine job IDs
  --restore-source      Restore staged file to its original source path before
                        dismissing (default)
  --trash               Move staged copy to OS Trash before dismissing
  -y, --yes             Confirm destructive --trash dismissal without
                        prompting
  --dry-run             Preview quarantine items that would be dismissed
                        without modifying files or database
```

##### `review`
```text
usage: sortify review [-h] [--settings-file SETTINGS_FILE | --profile PROFILE]
                      [--create-profile] [-q] [--no-color] [--json]
                      [--accept-ai-consent | --decline-ai-consent]
                      [--defer-model-download] [--prefetch-without-runtime]
                      [--skip-wizard] [--non-interactive]
                      {list,approve,move,dismiss} ...

positional arguments:
  {list,approve,move,dismiss}
                        Review queue subcommands
    list                List held ambiguous files in the review queue
    approve             Approve a suggested folder (or override with --folder)
                        and move the held file
    move                Move a held review item to an explicitly chosen
                        destination folder
    dismiss             Dismiss a held review item, leaving the file in place

options:
  -h, --help            show this help message and exit
  --settings-file SETTINGS_FILE
                        Path to an explicit Sortify settings.json file
  --profile PROFILE     Named configuration profile under
                        ~/.autosorter/profiles/<name>.json
  --create-profile      Allow creating a new named profile file if --profile
                        does not exist yet
  -q, --quiet           Suppress informational prints and non-essential
                        progress output
  --no-color            Disable ANSI color and style formatting
  --json                Output response in structured JSON format
  --accept-ai-consent   Pre-configure AI consent as granted and bypass
                        onboarding wizard
  --decline-ai-consent  Decline AI consent and bypass onboarding wizard
                        (disables AI, scrubs stored document vectors, and
                        purges writable local model caches)
  --defer-model-download
                        Skip automatic AI model download and use local
                        keyword/TF-IDF fallback
  --prefetch-without-runtime
                        Allow downloading ONNX model weights even when
                        optional 'onnxruntime' is not installed
  --skip-wizard         Bypass onboarding wizard modal during startup
  --non-interactive     Run in non-interactive mode and bypass interactive
                        modal dialogs
```

###### `review list`
```text
usage: sortify review list [-h]
                           [--settings-file SETTINGS_FILE | --profile PROFILE]
                           [--create-profile] [-q] [--no-color] [--json]
                           [--accept-ai-consent | --decline-ai-consent]
                           [--defer-model-download]
                           [--prefetch-without-runtime] [--skip-wizard]
                           [--non-interactive] [--db-path DB_PATH]
                           [--status {pending,approved,dismissed,all}]
                           [--base-dir BASE_DIR]

options:
  -h, --help            show this help message and exit
  --settings-file SETTINGS_FILE
                        Path to an explicit Sortify settings.json file
  --profile PROFILE     Named configuration profile under
                        ~/.autosorter/profiles/<name>.json
  --create-profile      Allow creating a new named profile file if --profile
                        does not exist yet
  -q, --quiet           Suppress informational prints and non-essential
                        progress output
  --no-color            Disable ANSI color and style formatting
  --json                Output response in structured JSON format
  --accept-ai-consent   Pre-configure AI consent as granted and bypass
                        onboarding wizard
  --decline-ai-consent  Decline AI consent and bypass onboarding wizard
                        (disables AI, scrubs stored document vectors, and
                        purges writable local model caches)
  --defer-model-download
                        Skip automatic AI model download and use local
                        keyword/TF-IDF fallback
  --prefetch-without-runtime
                        Allow downloading ONNX model weights even when
                        optional 'onnxruntime' is not installed
  --skip-wizard         Bypass onboarding wizard modal during startup
  --non-interactive     Run in non-interactive mode and bypass interactive
                        modal dialogs
  --db-path DB_PATH     Path to local SQLite database file
  --status {pending,approved,dismissed,all}
                        Filter items by review status (default: pending)
  --base-dir BASE_DIR   Filter items by workspace base directory
```

###### `review approve`
```text
usage: sortify review approve [-h]
                              [--settings-file SETTINGS_FILE | --profile PROFILE]
                              [--create-profile] [-q] [--no-color] [--json]
                              [--accept-ai-consent | --decline-ai-consent]
                              [--defer-model-download]
                              [--prefetch-without-runtime] [--skip-wizard]
                              [--non-interactive] [--db-path DB_PATH]
                              [--folder FOLDER] [-y] [--dry-run]
                              ID

positional arguments:
  ID                    Review queue item ID

options:
  -h, --help            show this help message and exit
  --settings-file SETTINGS_FILE
                        Path to an explicit Sortify settings.json file
  --profile PROFILE     Named configuration profile under
                        ~/.autosorter/profiles/<name>.json
  --create-profile      Allow creating a new named profile file if --profile
                        does not exist yet
  -q, --quiet           Suppress informational prints and non-essential
                        progress output
  --no-color            Disable ANSI color and style formatting
  --json                Output response in structured JSON format
  --accept-ai-consent   Pre-configure AI consent as granted and bypass
                        onboarding wizard
  --decline-ai-consent  Decline AI consent and bypass onboarding wizard
                        (disables AI, scrubs stored document vectors, and
                        purges writable local model caches)
  --defer-model-download
                        Skip automatic AI model download and use local
                        keyword/TF-IDF fallback
  --prefetch-without-runtime
                        Allow downloading ONNX model weights even when
                        optional 'onnxruntime' is not installed
  --skip-wizard         Bypass onboarding wizard modal during startup
  --non-interactive     Run in non-interactive mode and bypass interactive
                        modal dialogs
  --db-path DB_PATH     Path to local SQLite database file
  --folder FOLDER       Optional destination folder override (uses suggested
                        folder if omitted)
  -y, --yes             Confirm moving the approved review item without
                        prompting
  --dry-run             Preview the approved review move without moving files
                        or modifying the database
```

###### `review move`
```text
usage: sortify review move [-h]
                           [--settings-file SETTINGS_FILE | --profile PROFILE]
                           [--create-profile] [-q] [--no-color] [--json]
                           [--accept-ai-consent | --decline-ai-consent]
                           [--defer-model-download]
                           [--prefetch-without-runtime] [--skip-wizard]
                           [--non-interactive] [--db-path DB_PATH] --folder
                           FOLDER [-y] [--dry-run]
                           ID

positional arguments:
  ID                    Review queue item ID

options:
  -h, --help            show this help message and exit
  --settings-file SETTINGS_FILE
                        Path to an explicit Sortify settings.json file
  --profile PROFILE     Named configuration profile under
                        ~/.autosorter/profiles/<name>.json
  --create-profile      Allow creating a new named profile file if --profile
                        does not exist yet
  -q, --quiet           Suppress informational prints and non-essential
                        progress output
  --no-color            Disable ANSI color and style formatting
  --json                Output response in structured JSON format
  --accept-ai-consent   Pre-configure AI consent as granted and bypass
                        onboarding wizard
  --decline-ai-consent  Decline AI consent and bypass onboarding wizard
                        (disables AI, scrubs stored document vectors, and
                        purges writable local model caches)
  --defer-model-download
                        Skip automatic AI model download and use local
                        keyword/TF-IDF fallback
  --prefetch-without-runtime
                        Allow downloading ONNX model weights even when
                        optional 'onnxruntime' is not installed
  --skip-wizard         Bypass onboarding wizard modal during startup
  --non-interactive     Run in non-interactive mode and bypass interactive
                        modal dialogs
  --db-path DB_PATH     Path to local SQLite database file
  --folder FOLDER       Destination folder relative to the item's workspace
  -y, --yes             Confirm moving the review item without prompting
  --dry-run             Preview the review move without moving files or
                        modifying the database
```

###### `review dismiss`
```text
usage: sortify review dismiss [-h]
                              [--settings-file SETTINGS_FILE | --profile PROFILE]
                              [--create-profile] [-q] [--no-color] [--json]
                              [--accept-ai-consent | --decline-ai-consent]
                              [--defer-model-download]
                              [--prefetch-without-runtime] [--skip-wizard]
                              [--non-interactive] [--db-path DB_PATH]
                              ID

positional arguments:
  ID                    Review queue item ID

options:
  -h, --help            show this help message and exit
  --settings-file SETTINGS_FILE
                        Path to an explicit Sortify settings.json file
  --profile PROFILE     Named configuration profile under
                        ~/.autosorter/profiles/<name>.json
  --create-profile      Allow creating a new named profile file if --profile
                        does not exist yet
  -q, --quiet           Suppress informational prints and non-essential
                        progress output
  --no-color            Disable ANSI color and style formatting
  --json                Output response in structured JSON format
  --accept-ai-consent   Pre-configure AI consent as granted and bypass
                        onboarding wizard
  --decline-ai-consent  Decline AI consent and bypass onboarding wizard
                        (disables AI, scrubs stored document vectors, and
                        purges writable local model caches)
  --defer-model-download
                        Skip automatic AI model download and use local
                        keyword/TF-IDF fallback
  --prefetch-without-runtime
                        Allow downloading ONNX model weights even when
                        optional 'onnxruntime' is not installed
  --skip-wizard         Bypass onboarding wizard modal during startup
  --non-interactive     Run in non-interactive mode and bypass interactive
                        modal dialogs
  --db-path DB_PATH     Path to local SQLite database file
```

##### `rules`
```text
usage: sortify rules [-h] [--settings-file SETTINGS_FILE | --profile PROFILE]
                     [--create-profile] [-q] [--no-color] [--json]
                     [--accept-ai-consent | --decline-ai-consent]
                     [--defer-model-download] [--prefetch-without-runtime]
                     [--skip-wizard] [--non-interactive] [--folder FOLDER]
                     {import,export,templates,test,list,add,remove,enable,disable}
                     ...

positional arguments:
  {import,export,templates,test,list,add,remove,enable,disable}
                        Rule management subcommands
    import              Parse, preview, and merge external rule packages into
                        Sortify settings
    export              Export active keyword rules and policies to Sortify
                        JSON, Hazel, or DropIt INI
    templates           List, preview, and stage built-in starter rule
                        template packs
    test                Test a file or directory against active routing rules
                        without modifying files
    list                List active and disabled rules in global or folder-
                        scoped settings
    add                 Add or update a keyword, learned, extension, or policy
                        rule
    remove              Remove a rule by pattern or expression
    enable              Enable disabled keyword, learned, extension, or policy
                        rules
    disable             Disable active keyword, learned, extension, or policy
                        rules

options:
  -h, --help            show this help message and exit
  --settings-file SETTINGS_FILE
                        Optional path to a specific Sortify settings.json file
  --profile PROFILE     Named configuration profile under
                        ~/.autosorter/profiles/<name>.json
  --create-profile      Allow creating a new named profile file if --profile
                        does not exist yet
  -q, --quiet           Suppress informational prints and non-essential
                        progress output
  --no-color            Disable ANSI color and style formatting
  --json                Output response in structured JSON format
  --accept-ai-consent   Pre-configure AI consent as granted and bypass
                        onboarding wizard
  --decline-ai-consent  Decline AI consent and bypass onboarding wizard
                        (disables AI, scrubs stored document vectors, and
                        purges writable local model caches)
  --defer-model-download
                        Skip automatic AI model download and use local
                        keyword/TF-IDF fallback
  --prefetch-without-runtime
                        Allow downloading ONNX model weights even when
                        optional 'onnxruntime' is not installed
  --skip-wizard         Bypass onboarding wizard modal during startup
  --non-interactive     Run in non-interactive mode and bypass interactive
                        modal dialogs
  --folder FOLDER       Scope rule inspection or updates to a specific target
                        directory
```

###### `rules import`
```text
usage: sortify rules import [-h]
                            [--settings-file SETTINGS_FILE | --profile PROFILE]
                            [--create-profile] [-q] [--no-color] [--json]
                            [--accept-ai-consent | --decline-ai-consent]
                            [--defer-model-download]
                            [--prefetch-without-runtime] [--skip-wizard]
                            [--non-interactive] [--folder FOLDER]
                            [-f FILE_OPT] [--dry-run]
                            [--conflict-strategy {keep_existing,overwrite,skip_conflicting}]
                            [--resolve IDENT=STRATEGY] [--disabled | --enable]
                            [FILE]

positional arguments:
  FILE                  Path to rule file (.hazelrules, .plist, .ini, .xml,
                        .json, .dropit, .yaml, .yml)

options:
  -h, --help            show this help message and exit
  --settings-file SETTINGS_FILE
                        Optional path to a specific Sortify settings.json file
  --profile PROFILE     Named configuration profile under
                        ~/.autosorter/profiles/<name>.json
  --create-profile      Allow creating a new named profile file if --profile
                        does not exist yet
  -q, --quiet           Suppress informational prints and non-essential
                        progress output
  --no-color            Disable ANSI color and style formatting
  --json                Output response in structured JSON format
  --accept-ai-consent   Pre-configure AI consent as granted and bypass
                        onboarding wizard
  --decline-ai-consent  Decline AI consent and bypass onboarding wizard
                        (disables AI, scrubs stored document vectors, and
                        purges writable local model caches)
  --defer-model-download
                        Skip automatic AI model download and use local
                        keyword/TF-IDF fallback
  --prefetch-without-runtime
                        Allow downloading ONNX model weights even when
                        optional 'onnxruntime' is not installed
  --skip-wizard         Bypass onboarding wizard modal during startup
  --non-interactive     Run in non-interactive mode and bypass interactive
                        modal dialogs
  --folder FOLDER       Scope rule operation to a specific target directory
  -f FILE_OPT, --file FILE_OPT
                        Path to rule file (.hazelrules, .plist, .ini, .xml,
                        .json, .dropit, .yaml, .yml)
  --dry-run             Preview extracted rules, path conversions, warnings,
                        and conflicts without saving
  --conflict-strategy {keep_existing,overwrite,skip_conflicting}
                        Default resolution strategy for rule collisions
                        (default: keep_existing)
  --resolve IDENT=STRATEGY
                        Per-rule conflict override, e.g. --resolve
                        invoice=overwrite (repeatable)
  --disabled            Import new rules disabled for review (default)
  --enable, --enabled   Activate newly imported rules immediately instead of
                        staging disabled
```

###### `rules export`
```text
usage: sortify rules export [-h]
                            [--settings-file SETTINGS_FILE | --profile PROFILE]
                            [--create-profile] [-q] [--no-color] [--json]
                            [--accept-ai-consent | --decline-ai-consent]
                            [--defer-model-download]
                            [--prefetch-without-runtime] [--skip-wizard]
                            [--non-interactive] [--folder FOLDER]
                            [-o OUTPUT_OPT]
                            [-f {sortify_json,hazel,dropit_ini,json,hazelrules,ini}]
                            [--dry-run]
                            [OUTPUT]

positional arguments:
  OUTPUT                Destination file path for exported rules

options:
  -h, --help            show this help message and exit
  --settings-file SETTINGS_FILE
                        Optional path to a specific Sortify settings.json file
  --profile PROFILE     Named configuration profile under
                        ~/.autosorter/profiles/<name>.json
  --create-profile      Allow creating a new named profile file if --profile
                        does not exist yet
  -q, --quiet           Suppress informational prints and non-essential
                        progress output
  --no-color            Disable ANSI color and style formatting
  --json                Output response in structured JSON format
  --accept-ai-consent   Pre-configure AI consent as granted and bypass
                        onboarding wizard
  --decline-ai-consent  Decline AI consent and bypass onboarding wizard
                        (disables AI, scrubs stored document vectors, and
                        purges writable local model caches)
  --defer-model-download
                        Skip automatic AI model download and use local
                        keyword/TF-IDF fallback
  --prefetch-without-runtime
                        Allow downloading ONNX model weights even when
                        optional 'onnxruntime' is not installed
  --skip-wizard         Bypass onboarding wizard modal during startup
  --non-interactive     Run in non-interactive mode and bypass interactive
                        modal dialogs
  --folder FOLDER       Scope rule operation to a specific target directory
  -o OUTPUT_OPT, --output OUTPUT_OPT
                        Destination file path for exported rules
  -f {sortify_json,hazel,dropit_ini,json,hazelrules,ini}, --format {sortify_json,hazel,dropit_ini,json,hazelrules,ini}
                        Target export format (inferred from file extension
                        when omitted)
  --dry-run             Preview rule counts and target format without writing
                        export file
```

###### `rules templates`
```text
usage: sortify rules templates [-h]
                               [--settings-file SETTINGS_FILE | --profile PROFILE]
                               [--create-profile] [-q] [--no-color] [--json]
                               [--accept-ai-consent | --decline-ai-consent]
                               [--defer-model-download]
                               [--prefetch-without-runtime] [--skip-wizard]
                               [--non-interactive] [--folder FOLDER]
                               {list,apply} ...

positional arguments:
  {list,apply}          Starter rule template operations
    list                List built-in starter rule template packs and their
                        installation status
    apply               Preview or stage built-in starter rule template packs

options:
  -h, --help            show this help message and exit
  --settings-file SETTINGS_FILE
                        Optional path to a specific Sortify settings.json file
  --profile PROFILE     Named configuration profile under
                        ~/.autosorter/profiles/<name>.json
  --create-profile      Allow creating a new named profile file if --profile
                        does not exist yet
  -q, --quiet           Suppress informational prints and non-essential
                        progress output
  --no-color            Disable ANSI color and style formatting
  --json                Output response in structured JSON format
  --accept-ai-consent   Pre-configure AI consent as granted and bypass
                        onboarding wizard
  --decline-ai-consent  Decline AI consent and bypass onboarding wizard
                        (disables AI, scrubs stored document vectors, and
                        purges writable local model caches)
  --defer-model-download
                        Skip automatic AI model download and use local
                        keyword/TF-IDF fallback
  --prefetch-without-runtime
                        Allow downloading ONNX model weights even when
                        optional 'onnxruntime' is not installed
  --skip-wizard         Bypass onboarding wizard modal during startup
  --non-interactive     Run in non-interactive mode and bypass interactive
                        modal dialogs
  --folder FOLDER       Scope rule operation to a specific target directory
```

###### `rules templates list`
```text
usage: sortify rules templates list [-h]
                                    [--settings-file SETTINGS_FILE | --profile PROFILE]
                                    [--create-profile] [-q] [--no-color]
                                    [--json]
                                    [--accept-ai-consent | --decline-ai-consent]
                                    [--defer-model-download]
                                    [--prefetch-without-runtime]
                                    [--skip-wizard] [--non-interactive]
                                    [--folder FOLDER]

options:
  -h, --help            show this help message and exit
  --settings-file SETTINGS_FILE
                        Optional path to a specific Sortify settings.json file
  --profile PROFILE     Named configuration profile under
                        ~/.autosorter/profiles/<name>.json
  --create-profile      Allow creating a new named profile file if --profile
                        does not exist yet
  -q, --quiet           Suppress informational prints and non-essential
                        progress output
  --no-color            Disable ANSI color and style formatting
  --json                Output response in structured JSON format
  --accept-ai-consent   Pre-configure AI consent as granted and bypass
                        onboarding wizard
  --decline-ai-consent  Decline AI consent and bypass onboarding wizard
                        (disables AI, scrubs stored document vectors, and
                        purges writable local model caches)
  --defer-model-download
                        Skip automatic AI model download and use local
                        keyword/TF-IDF fallback
  --prefetch-without-runtime
                        Allow downloading ONNX model weights even when
                        optional 'onnxruntime' is not installed
  --skip-wizard         Bypass onboarding wizard modal during startup
  --non-interactive     Run in non-interactive mode and bypass interactive
                        modal dialogs
  --folder FOLDER       Scope rule operation to a specific target directory
```

###### `rules templates apply`
```text
usage: sortify rules templates apply [-h]
                                     [--settings-file SETTINGS_FILE | --profile PROFILE]
                                     [--create-profile] [-q] [--no-color]
                                     [--json]
                                     [--accept-ai-consent | --decline-ai-consent]
                                     [--defer-model-download]
                                     [--prefetch-without-runtime]
                                     [--skip-wizard] [--non-interactive]
                                     [--folder FOLDER] [--dry-run]
                                     [--conflict-strategy {keep_existing,overwrite,skip_conflicting}]
                                     [--resolve IDENT=STRATEGY]
                                     [--disabled | --enable]
                                     [PACK_ID ...]

positional arguments:
  PACK_ID               Starter template pack ID(s) to preview or apply (or
                        'all')

options:
  -h, --help            show this help message and exit
  --settings-file SETTINGS_FILE
                        Optional path to a specific Sortify settings.json file
  --profile PROFILE     Named configuration profile under
                        ~/.autosorter/profiles/<name>.json
  --create-profile      Allow creating a new named profile file if --profile
                        does not exist yet
  -q, --quiet           Suppress informational prints and non-essential
                        progress output
  --no-color            Disable ANSI color and style formatting
  --json                Output response in structured JSON format
  --accept-ai-consent   Pre-configure AI consent as granted and bypass
                        onboarding wizard
  --decline-ai-consent  Decline AI consent and bypass onboarding wizard
                        (disables AI, scrubs stored document vectors, and
                        purges writable local model caches)
  --defer-model-download
                        Skip automatic AI model download and use local
                        keyword/TF-IDF fallback
  --prefetch-without-runtime
                        Allow downloading ONNX model weights even when
                        optional 'onnxruntime' is not installed
  --skip-wizard         Bypass onboarding wizard modal during startup
  --non-interactive     Run in non-interactive mode and bypass interactive
                        modal dialogs
  --folder FOLDER       Scope rule operation to a specific target directory
  --dry-run             Preview extracted rules, notes, and conflicts without
                        modifying settings
  --conflict-strategy {keep_existing,overwrite,skip_conflicting}
                        Default resolution strategy for rule collisions
                        (default: keep_existing)
  --resolve IDENT=STRATEGY
                        Per-rule conflict override, e.g. --resolve
                        invoice=overwrite (repeatable)
  --disabled            Stage new template rules disabled for review (default)
  --enable, --enabled   Activate newly applied template rules immediately
                        instead of staging disabled
```

###### `rules test`
```text
usage: sortify rules test [-h]
                          [--settings-file SETTINGS_FILE | --profile PROFILE]
                          [--create-profile] [-q] [--no-color] [--json]
                          [--accept-ai-consent | --decline-ai-consent]
                          [--defer-model-download]
                          [--prefetch-without-runtime] [--skip-wizard]
                          [--non-interactive] [--folder FOLDER]
                          [--all-matches]
                          PATH

positional arguments:
  PATH                  File or directory path to test against active routing
                        rules

options:
  -h, --help            show this help message and exit
  --settings-file SETTINGS_FILE
                        Optional path to a specific Sortify settings.json file
  --profile PROFILE     Named configuration profile under
                        ~/.autosorter/profiles/<name>.json
  --create-profile      Allow creating a new named profile file if --profile
                        does not exist yet
  -q, --quiet           Suppress informational prints and non-essential
                        progress output
  --no-color            Disable ANSI color and style formatting
  --json                Output response in structured JSON format
  --accept-ai-consent   Pre-configure AI consent as granted and bypass
                        onboarding wizard
  --decline-ai-consent  Decline AI consent and bypass onboarding wizard
                        (disables AI, scrubs stored document vectors, and
                        purges writable local model caches)
  --defer-model-download
                        Skip automatic AI model download and use local
                        keyword/TF-IDF fallback
  --prefetch-without-runtime
                        Allow downloading ONNX model weights even when
                        optional 'onnxruntime' is not installed
  --skip-wizard         Bypass onboarding wizard modal during startup
  --non-interactive     Run in non-interactive mode and bypass interactive
                        modal dialogs
  --folder FOLDER       Scope rule operation to a specific target directory
  --all-matches         Display full details for all shadowed/runner-up
                        matching rules and nested clauses
```

###### `rules list`
```text
usage: sortify rules list [-h]
                          [--settings-file SETTINGS_FILE | --profile PROFILE]
                          [--create-profile] [-q] [--no-color] [--json]
                          [--accept-ai-consent | --decline-ai-consent]
                          [--defer-model-download]
                          [--prefetch-without-runtime] [--skip-wizard]
                          [--non-interactive] [--folder FOLDER]
                          [--kind {all,keyword,learned,extension,policy}]
                          [--status {all,active,disabled}] [--local-only]

options:
  -h, --help            show this help message and exit
  --settings-file SETTINGS_FILE
                        Optional path to a specific Sortify settings.json file
  --profile PROFILE     Named configuration profile under
                        ~/.autosorter/profiles/<name>.json
  --create-profile      Allow creating a new named profile file if --profile
                        does not exist yet
  -q, --quiet           Suppress informational prints and non-essential
                        progress output
  --no-color            Disable ANSI color and style formatting
  --json                Output response in structured JSON format
  --accept-ai-consent   Pre-configure AI consent as granted and bypass
                        onboarding wizard
  --decline-ai-consent  Decline AI consent and bypass onboarding wizard
                        (disables AI, scrubs stored document vectors, and
                        purges writable local model caches)
  --defer-model-download
                        Skip automatic AI model download and use local
                        keyword/TF-IDF fallback
  --prefetch-without-runtime
                        Allow downloading ONNX model weights even when
                        optional 'onnxruntime' is not installed
  --skip-wizard         Bypass onboarding wizard modal during startup
  --non-interactive     Run in non-interactive mode and bypass interactive
                        modal dialogs
  --folder FOLDER       Scope rule operation to a specific target directory
  --kind {all,keyword,learned,extension,policy}
                        Filter rules by kind (all, keyword, learned,
                        extension, policy)
  --status {all,active,disabled}
                        Filter rules by state (all, active, disabled)
  --local-only          Inspect only raw folder-local overrides when --folder
                        is specified (exclude inherited global rules)
```

###### `rules add`
```text
usage: sortify rules add [-h]
                         [--settings-file SETTINGS_FILE | --profile PROFILE]
                         [--create-profile] [-q] [--no-color] [--json]
                         [--accept-ai-consent | --decline-ai-consent]
                         [--defer-model-download] [--prefetch-without-runtime]
                         [--skip-wizard] [--non-interactive] [--folder FOLDER]
                         [--pattern PATTERN_OPT] [--target TARGET_OPT]
                         [--kind {keyword,learned,extension,policy}]
                         [--type {keyword,pattern,override,action,compliance,unarchive,duplicate,age,modified_date,created_date,exif_date,size,glob,regex,extension}]
                         [--action ACTION] [--priority PRIORITY]
                         [--halting | --no-halting]
                         [--rename-pattern RENAME_PATTERN]
                         [--match-mode {all,any,none}]
                         [--condition FIELD:OPERATOR:VALUE] [--disabled]
                         [PATTERN] [TARGET]

positional arguments:
  PATTERN               Keyword, learned stem, comma-separated extensions, or
                        policy expression
  TARGET                Relative destination folder path (e.g.
                        Finances/Invoices)

options:
  -h, --help            show this help message and exit
  --settings-file SETTINGS_FILE
                        Optional path to a specific Sortify settings.json file
  --profile PROFILE     Named configuration profile under
                        ~/.autosorter/profiles/<name>.json
  --create-profile      Allow creating a new named profile file if --profile
                        does not exist yet
  -q, --quiet           Suppress informational prints and non-essential
                        progress output
  --no-color            Disable ANSI color and style formatting
  --json                Output response in structured JSON format
  --accept-ai-consent   Pre-configure AI consent as granted and bypass
                        onboarding wizard
  --decline-ai-consent  Decline AI consent and bypass onboarding wizard
                        (disables AI, scrubs stored document vectors, and
                        purges writable local model caches)
  --defer-model-download
                        Skip automatic AI model download and use local
                        keyword/TF-IDF fallback
  --prefetch-without-runtime
                        Allow downloading ONNX model weights even when
                        optional 'onnxruntime' is not installed
  --skip-wizard         Bypass onboarding wizard modal during startup
  --non-interactive     Run in non-interactive mode and bypass interactive
                        modal dialogs
  --folder FOLDER       Scope rule operation to a specific target directory
  --pattern PATTERN_OPT
                        Rule pattern or expression
  --target TARGET_OPT   Relative destination folder path
  --kind {keyword,learned,extension,policy}
                        Rule table kind (default: keyword)
  --type {keyword,pattern,override,action,compliance,unarchive,duplicate,age,modified_date,created_date,exif_date,size,glob,regex,extension}
                        Condition type when --kind=policy (default: keyword)
  --action ACTION       Lifecycle action when --kind=policy (archive,
                        quarantine, redact, retain, trash, unarchive; omit to
                        route files to the destination folder)
  --priority PRIORITY   Evaluation priority (0-100) when --kind=policy
                        (default: 75)
  --halting             Stop evaluating lower-priority rules if this policy
                        does not match (when --kind=policy)
  --no-halting          Continue evaluating lower-priority rules if this
                        policy does not match (default)
  --rename-pattern RENAME_PATTERN
                        Optional rename template when --kind=policy
  --match-mode {all,any,none}
                        Compound boolean combinator when --kind=policy with
                        --condition (all, any, none)
  --condition FIELD:OPERATOR:VALUE
                        Repeatable compound condition clause when
                        --kind=policy, formatted as 'field:operator:value'
                        (prefix with '!' to negate; e.g.
                        'extension:equals:pdf', 'size:metadata:> 5MB')
  --disabled            Create the rule in disabled state
```

###### `rules remove`
```text
usage: sortify rules remove [-h]
                            [--settings-file SETTINGS_FILE | --profile PROFILE]
                            [--create-profile] [-q] [--no-color] [--json]
                            [--accept-ai-consent | --decline-ai-consent]
                            [--defer-model-download]
                            [--prefetch-without-runtime] [--skip-wizard]
                            [--non-interactive] [--folder FOLDER]
                            [--pattern PATTERN_OPT]
                            [--kind {all,keyword,learned,extension,policy}]
                            [--local-only] [-y] [--dry-run]
                            [PATTERN]

positional arguments:
  PATTERN               Rule pattern, extension, category, or policy
                        expression to remove

options:
  -h, --help            show this help message and exit
  --settings-file SETTINGS_FILE
                        Optional path to a specific Sortify settings.json file
  --profile PROFILE     Named configuration profile under
                        ~/.autosorter/profiles/<name>.json
  --create-profile      Allow creating a new named profile file if --profile
                        does not exist yet
  -q, --quiet           Suppress informational prints and non-essential
                        progress output
  --no-color            Disable ANSI color and style formatting
  --json                Output response in structured JSON format
  --accept-ai-consent   Pre-configure AI consent as granted and bypass
                        onboarding wizard
  --decline-ai-consent  Decline AI consent and bypass onboarding wizard
                        (disables AI, scrubs stored document vectors, and
                        purges writable local model caches)
  --defer-model-download
                        Skip automatic AI model download and use local
                        keyword/TF-IDF fallback
  --prefetch-without-runtime
                        Allow downloading ONNX model weights even when
                        optional 'onnxruntime' is not installed
  --skip-wizard         Bypass onboarding wizard modal during startup
  --non-interactive     Run in non-interactive mode and bypass interactive
                        modal dialogs
  --folder FOLDER       Scope rule operation to a specific target directory
  --pattern PATTERN_OPT
                        Rule pattern, extension, category, or policy
                        expression to remove
  --kind {all,keyword,learned,extension,policy}
                        Restrict removal to a specific rule kind (default:
                        all)
  --local-only          Restrict --folder removal to folder-local overrides
                        only
  -y, --yes             Confirm removing matching rules without prompting
  --dry-run             Preview matching rules that would be removed without
                        saving settings
```

###### `rules enable`
```text
usage: sortify rules enable [-h]
                            [--settings-file SETTINGS_FILE | --profile PROFILE]
                            [--create-profile] [-q] [--no-color] [--json]
                            [--accept-ai-consent | --decline-ai-consent]
                            [--defer-model-download]
                            [--prefetch-without-runtime] [--skip-wizard]
                            [--non-interactive] [--folder FOLDER]
                            [--pattern PATTERN_OPT] [--all]
                            [--kind {all,keyword,learned,extension,policy}]
                            [--local-only]
                            [PATTERN]

positional arguments:
  PATTERN               Rule pattern, wildcard (e.g. '*.log', 'invoice*'), or
                        policy expression to enable

options:
  -h, --help            show this help message and exit
  --settings-file SETTINGS_FILE
                        Optional path to a specific Sortify settings.json file
  --profile PROFILE     Named configuration profile under
                        ~/.autosorter/profiles/<name>.json
  --create-profile      Allow creating a new named profile file if --profile
                        does not exist yet
  -q, --quiet           Suppress informational prints and non-essential
                        progress output
  --no-color            Disable ANSI color and style formatting
  --json                Output response in structured JSON format
  --accept-ai-consent   Pre-configure AI consent as granted and bypass
                        onboarding wizard
  --decline-ai-consent  Decline AI consent and bypass onboarding wizard
                        (disables AI, scrubs stored document vectors, and
                        purges writable local model caches)
  --defer-model-download
                        Skip automatic AI model download and use local
                        keyword/TF-IDF fallback
  --prefetch-without-runtime
                        Allow downloading ONNX model weights even when
                        optional 'onnxruntime' is not installed
  --skip-wizard         Bypass onboarding wizard modal during startup
  --non-interactive     Run in non-interactive mode and bypass interactive
                        modal dialogs
  --folder FOLDER       Scope rule operation to a specific target directory
  --pattern PATTERN_OPT
                        Rule pattern, wildcard, or policy expression to enable
  --all                 Enable all disabled rules matching the selected --kind
  --kind {all,keyword,learned,extension,policy}
                        Restrict enable operation to a specific rule kind
                        (default: all)
  --local-only          Restrict --folder enable operation to folder-local
                        overrides only
```

###### `rules disable`
```text
usage: sortify rules disable [-h]
                             [--settings-file SETTINGS_FILE | --profile PROFILE]
                             [--create-profile] [-q] [--no-color] [--json]
                             [--accept-ai-consent | --decline-ai-consent]
                             [--defer-model-download]
                             [--prefetch-without-runtime] [--skip-wizard]
                             [--non-interactive] [--folder FOLDER]
                             [--pattern PATTERN_OPT] [--all]
                             [--kind {all,keyword,learned,extension,policy}]
                             [--local-only] [-y] [--dry-run]
                             [PATTERN]

positional arguments:
  PATTERN               Rule pattern, wildcard (e.g. '*.log', 'invoice*'), or
                        policy expression to disable

options:
  -h, --help            show this help message and exit
  --settings-file SETTINGS_FILE
                        Optional path to a specific Sortify settings.json file
  --profile PROFILE     Named configuration profile under
                        ~/.autosorter/profiles/<name>.json
  --create-profile      Allow creating a new named profile file if --profile
                        does not exist yet
  -q, --quiet           Suppress informational prints and non-essential
                        progress output
  --no-color            Disable ANSI color and style formatting
  --json                Output response in structured JSON format
  --accept-ai-consent   Pre-configure AI consent as granted and bypass
                        onboarding wizard
  --decline-ai-consent  Decline AI consent and bypass onboarding wizard
                        (disables AI, scrubs stored document vectors, and
                        purges writable local model caches)
  --defer-model-download
                        Skip automatic AI model download and use local
                        keyword/TF-IDF fallback
  --prefetch-without-runtime
                        Allow downloading ONNX model weights even when
                        optional 'onnxruntime' is not installed
  --skip-wizard         Bypass onboarding wizard modal during startup
  --non-interactive     Run in non-interactive mode and bypass interactive
                        modal dialogs
  --folder FOLDER       Scope rule operation to a specific target directory
  --pattern PATTERN_OPT
                        Rule pattern, wildcard, or policy expression to
                        disable
  --all                 Disable all active rules matching the selected --kind
  --kind {all,keyword,learned,extension,policy}
                        Restrict disable operation to a specific rule kind
                        (default: all)
  --local-only          Restrict --folder disable operation to folder-local
                        overrides only
  -y, --yes             Confirm bulk disabling rules without prompting
  --dry-run             Preview matching rules that would be disabled without
                        saving settings
```

### `sandbox_cli.py`
CLI tool for testing ML extraction and analysis in an isolated sandbox environment.

#### Usage
```text
usage: sandbox_cli.py [-h] [-q] [--no-color] [--tui] [--interactive]
                      {reset,extract,analyze} ...

Sandbox CLI Tool for ML Accuracy Verification

positional arguments:
  {reset,extract,analyze}
                        Available commands
    reset               Reset the sandbox dataset to its golden state
    extract             Extract text from a specific sandbox file
    analyze             Run the analysis pipeline on all sandbox files

options:
  -h, --help            show this help message and exit
  -q, --quiet           Suppress informational prints
  --no-color            Disable ANSI color output
  --tui                 Launch full-screen Textual TUI mode on sandbox dataset
  --interactive         Launch full-screen interactive TUI mode on sandbox
                        dataset
```

### `scripts/prepare_offline.py`
Utility script to prepare an offline deployment bundle.

Vulnerability database and package index endpoints used for dependency auditing:
- https://pypi.org
- https://api.osv.dev
- https://api.github.com/advisories


### `scripts/install_offline.py`
Offline installation and verification script.

