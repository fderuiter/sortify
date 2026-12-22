---
description: Complete Sortify user guide covering first-run AI consent, TUI and CLI workflows, rule routing, dry-run verification, and transactional undo.
---

# User Guide

Sortify organizes a folder of documents into a generated folder tree. You can drive it from the full-screen terminal interface (TUI) or from the command line, and every run can be undone.

The examples below use `sortify`. When running from a source checkout, prefix each command with `uv run`.

## First Run and AI Consent
<a id="first-run-steps--setup-wizard"></a>

On first launch the **Privacy & Data Setup Wizard** asks whether you allow the optional AI model download: a one-time, roughly 80 MB embedding model from Hugging Face.

![First-Run Setup Wizard Flowchart](assets/diagrams/user_guide_setup_wizard.svg)

Declining is fine. Sorting still works offline using TF-IDF keyword clustering (see [Offline Mode](#offline-mode)).

### From the command line
- Grant consent, persist your preference across restarts, verify or download the local ONNX model with terminal progress, and select a workspace in interactive terminals (or combine directly with `scan`, `sort`, `drop`, or `daemon`):
  ```bash
  sortify --accept-ai-consent
  sortify scan ~/Downloads --accept-ai-consent
  sortify sort ~/Downloads --accept-ai-consent
  ```
- Save AI consent without downloading model weights right away (for metered or offline networks), falling back cleanly to local keyword/TF-IDF clustering:
  ```bash
  sortify scan ~/Downloads --accept-ai-consent --defer-model-download
  ```
- Decline AI consent, persist that preference across restarts, and stay 100% offline:
  ```bash
  sortify --decline-ai-consent
  ```
- In scripts or headless CI environments, add `--non-interactive` so no workspace prompt or TUI dialog waits for input:
  ```bash
  sortify --accept-ai-consent --non-interactive
  ```
- Manage local model weights directly at any time with the `model` subcommand:
  ```bash
  sortify model status
  sortify model download --proxy http://proxy.example.com:8080
  sortify model verify
  sortify model remove
  ```

### In the terminal interface
The wizard opens automatically on first launch of `sortify`:

![First-Run Setup Wizard in the Textual TUI](assets/tui/wizard_modal.svg)
1. **AI Consent & Live Model Status**: Use `[Tab]` / `[Shift+Tab]` to focus the AI Consent switch (`#switch-consent`), then press `[Space]` or `[Enter]` to toggle consent. The wizard inspects your local model directory and ONNX Runtime availability on launch and shows whether semantic AI is **Verified** (`[AI: Active]`), **Downloading**, **Missing**, or in `[AI: Fallback]` when `smart-autosorter[ml]` (`onnxruntime`) is not installed (`#lbl-wizard-model-status`).
2. **Proxy & Deferred Download Options**: Optionally enter a corporate HTTP/HTTPS proxy URL (`#input-wizard-proxy`) or check **Defer model download (metered or offline network)** (`#chk-defer-download`) to skip background transfers and sort immediately using offline keyword/TF-IDF rules.
3. **Workspace Directory & Quick Presets**: Enter the target directory path (`#input-dir`), or choose a quick preset button:
   - **Demo Workspace**: creates `~/.autosorter/demo_workspace` (or `$AUTOSORTER_APP_DIR/demo_workspace`), automatically enables **Generate Sample Documents** (`#chk-sample-corpus`), and selects all 10 built-in starter packs as active scoped rules so finishing setup renders a populated sorting plan immediately.
   - **Downloads**: selects your user `~/Downloads` directory, expands the starter rule packs section, and suggests 3 Downloads starter packs (14 rules: `Media & Downloads`, `Screenshots & Captures`, and `Installers & Packages`) staged disabled for review (`#chk-wizard-stage-disabled`).
   - **Documents**: selects your user `~/Documents` directory, expands the starter rule packs section, and suggests 6 Documents starter packs (26 rules: `Financial & Tax Documents`, `Medical & Health Records`, `Legal & Contracts`, `Personal Admin & Utilities`, `Work & Projects`, and `Office & HR Records`) staged disabled for review (`#chk-wizard-stage-disabled`).
4. **Opt-In Starter Rule Templates, Disabled Staging & Live Rule Counter**: All ten built-in starter rule template packs (`Media & Downloads`, `Developer Workspace`, `Screenshots & Captures`, `Installers & Packages`, `Financial & Tax Documents`, `Medical & Health Records`, `Legal & Contracts`, `Personal Admin & Utilities`, `Work & Projects`, and `Office & HR Records`) start unchecked on clean profiles so no rules are added unless you select them. **Stage new starter rules disabled for review** (`#chk-wizard-stage-disabled`) is unchecked by default for manual pack selections—and automatically checked when choosing the **Downloads** or **Documents** quick presets unless you uncheck it—so you can review preset suggestions in Active Rule Manager before enabling them. Checking packs updates the pinned rule counter and target preview (`#lbl-wizard-rule-summary`) above **Finish & Save** in real time. Select **Try Interactive Sample Playground** (`#btn-open-playground`) to preview sample documents and test how starter packs change live classification predictions before saving.
5. **Validation and Error Handling**: If an invalid or non-existent path is entered, selecting **Finish & Save** (or pressing `[Enter]` inside `#input-dir`) displays an inline error banner (`#lbl-error`), announces the error message via screen reader, and restores focus directly to the input field so you can correct it.
6. **Finish & Save**: Highlight **Finish & Save** (or press `[Enter]` inside `#input-dir`). If you selected starter packs, a confirmation toast reports the saved keyword rule and policy counts. When AI consent is enabled and verified weights are absent (unless deferred), Sortify automatically starts a non-blocking background model download and scans the chosen workspace immediately using local keyword/TF-IDF clustering. Once SHA-256 verification completes (with `onnxruntime` installed), the status bar switches to `[AI: Active]` and automatically re-scans the workspace if the mock plan has no manual edits, locks, or running moves.

Reopen the wizard any time with `[Ctrl+W]`, or open the **Model Manager** directly with `[Ctrl+G]` (also available in the Command Palette via `[Ctrl+K]`).

### AI Status Bar Badges
The TUI status bar and `sortify model status` distinguish four runtime AI states:
- `[AI: Active]`: AI consent is enabled, cryptographically verified ONNX model weights exist on disk, and `onnxruntime` (`smart-autosorter[ml]`) is installed and healthy.
- `[AI: Downloading XX%]`: AI consent is enabled and local model weights are downloading in the background while keyword/TF-IDF clustering remains available.
- `[AI: Fallback]`: AI consent is enabled, but verified model weights are missing/deferred/degraded or `onnxruntime` (`smart-autosorter[ml]`) is not installed (sorting continues locally with keyword rules and TF-IDF vectors).
- `[AI: Disabled]`: AI consent is off and in-memory AI models are unloaded.

## Sorting a Folder

By default, workspace scans (`scan`, `sort`, and the TUI) inspect **top-level files only** (`SCAN_MAX_DEPTH = 0`) so already-organized category subfolders are not re-clustered on repeat runs. When `ScanFilter` skips subfolders, hidden files, ignored extensions, protected paths, or quarantine directories, the TUI plan tree and CLI output display exact exclusion counts and offer a direct `[D]` action (or `--max-depth`) to include nested subfolders. By contrast, `sortify drop` (and the TUI Drop Zone) recursively expands any dropped folder (`max_depth = None`) because dropped folders are explicit triage inputs.

### In the terminal interface
1. Start the app with `sortify` (or `sortify --tui`).
2. Press `[Ctrl+B]` to choose one or more source folders, then `[Ctrl+S]` to scan. The proposed folder tree appears; nothing has moved yet. If top-level scanning finds `0` matching files because subfolders were skipped at `Max Scan Depth = 0`, press `[D]` (or select the subfolder-scan tree action) to rescan nested subfolders at depth `5`.
3. Review the plan. `[Ctrl+F]` searches the tree (press `[Enter]`, `[Down]`, or `[Esc]` inside the search box to return focus to the tree while keeping the filter active, and press `[Esc]` again on the tree to clear the filter), `[Space]` selects items for batch edits, `[X]` / `[I]` excludes or includes items in the plan, `[Ctrl+L]` locks a file in place, `[F2]` renames a file or folder category node, `[Ctrl+N]` creates a folder, `[E]` runs an offline routing explanation inline for the focused file, and `[Ctrl+R]` opens the active rule manager modal (pre-selecting the focused file when one is highlighted). Press `[R]` to reassign selected files or the active item to a target folder (if a text input field such as the search box is focused, defocus it first before pressing `[F2]`, `[Ctrl+R]`, `[E]`, or `[R]`; see [Keyboard Shortcuts](keyboard_shortcuts.md)). You can also press `[Ctrl+K]` to open the [Command Palette](#command-palette) for command discovery and to trigger all system actions without memorizing keybindings.
4. Press `[Ctrl+E]` to execute. You can review duplicates first, and an audit report is shown when the moves finish.

![Populated sorting plan in the Textual TUI](assets/tui/tui_populated_plan.svg)

Press `[Ctrl+K]` for the command palette, `[Ctrl+U]` for the Quarantine Vault, `[Ctrl+G]` for the Model Manager, `[?]` or `[F1]` for the full list of shortcuts, and `[Ctrl+Q]` to quit. Every shortcut is also listed in [Keyboard Shortcuts](keyboard_shortcuts.md).

### Reviewing Quarantined Files (Quarantine Vault)

When compliance policies or the sensitivity classifier place sensitive files on hold, Sortify moves them into a quarantine directory (excluded from repeat clustering scans so held files are never auto-moved) and records each hold in the Quarantine Vault:

- **Discovering Holds**: Whenever a workspace contains held files, the TUI status bar displays a `[Quarantine: N held]` badge, the footer shows `[Ctrl+U] Quarantine Vault`, empty-workspace scan trees offer an interactive `[Ctrl+U]` action, and CLI `scan`/`sort` output prints the exact held-file count and review hint to `stderr`. Post-sort audit reports and `sort --json` track quarantined files separately from normal moved files (`quarantined_count` and `quarantined`).
- **TUI Vault Workflow (`[Ctrl+U]`)**: Press `[Ctrl+U]` from the main screen or select **Quarantine Vault** from the post-sort audit report to open the Quarantine Vault modal. The status filter defaults to **Active Holds** and lets you filter by **All Statuses**, **Staged**, **Quarantined**, **Manual Review**, **In Inspection**, **Redacted**, **Archived**, **Unarchived**, **Released**, or **Dismissed**. Select one or more rows to **Release (`[r]`)** to a destination folder, **Dismiss (`[d]`)** (restoring to the original source or moving to OS Trash), or **Re-inspect (`[i]`)**.
- **CLI Quarantine Commands**:
```bash
sortify quarantine list [--status ACTIVE|ALL|STAGED|QUARANTINED|MANUAL_REVIEW_REQUIRED|IN_INSPECTION|REDACTED|ARCHIVED|UNARCHIVED|RELEASED|DISMISSED] [--base-dir DIR] [--json]
sortify quarantine inspect <JOB_ID> [--json]
sortify quarantine process <JOB_ID ...> [--timeout 300] [--json]
sortify quarantine release <JOB_ID ...> [--dest-dir DIR] [--conflict-policy rename|skip|overwrite] [--allow-external-dest] [--json]
sortify quarantine dismiss <JOB_ID ...> [--restore-source | --trash] [--yes] [--json]
```

### From the command line
```bash
sortify --demo                              # seed ~/.autosorter/demo_workspace and run an undoable demo sort
sortify scan ~/Downloads                    # print the proposed folder tree (top-level files by default)
sortify scan ~/Downloads --max-depth 2      # include nested subfolders up to 2 levels deep
sortify scan ~/Downloads --json             # the same plan + scan_diagnostics as JSON, for scripts
sortify sort ~/Downloads --dry-run          # verify the plan without moving
sortify sort ~/Downloads                    # sort in place
sortify sort ~/Downloads --preserve-hierarchy  # keep relative subfolder paths (auto-promotes depth 0 -> 5)
sortify sort ~/Downloads --dest-dir ~/Sorted
```

Global flags (`--json`, `-q` / `--quiet`, `--no-color`, `--accept-ai-consent`, `--decline-ai-consent`, `--defer-model-download`, `--skip-wizard`, `--non-interactive`, and `--settings-file` / `--profile`) work identically whether placed before or after any top-level or nested subcommand (`sort`, `scan`, `config`, `daemon`, `diagnostics`, `undo`, `drop`, `ledger`, `quarantine`, `review`, `model`, and `rules`).

TUI launch flags (`--tui` / `--interactive`) apply only at the root command (for example `sortify --tui`) or with the `sort`, `scan`, and `drop` subcommands; combining them with other subcommands exits with an error.

When executing file moves without `--dry-run`, `sort` prompts interactively for confirmation or requires `--yes` (`-y`) in non-interactive shells.

Transient sort-override options for `sort`, `scan`, `drop`, `daemon start`, and `daemon run-all` (omitted and rejected by `config`, `undo`, and other `daemon` actions so `config` only displays persisted settings):
- `--max-depth N` (alias `--scan-max-depth N`), `--recursive` (depth `20`), or `--no-recursive` (depth `0`): transient subfolder recursion depth from `0` (top-level files only, default) up to `20` (`drop` expands explicitly dropped directories recursively unless overridden).
- `--preserve-hierarchy` / `--no-preserve-hierarchy`: preserve relative subfolder paths beneath generated category folders (enabling `--preserve-hierarchy` automatically promotes `SCAN_MAX_DEPTH` from `0` to `5` and warns if depth is explicitly `0`).
- `--max-folders N`: maximum folders per level (default 12, up to 50).
- `--strategy`: `default` (keyword clustering), `generative` (local LLM folder names, needs the `ml` extra), or the clinical `clinical_tmf` / `clinical_isf` strategies.
- `--conflict-policy skip|rename|overwrite`: what to do when a destination file already exists (`overwrite` moves the existing file to `.sortify_overwritten/<session_id>/` so `undo` restores it).
- `--duplicates off|review|skip|stage|trash` and `--detect-original-by`: byte-identical duplicate handling and survivor selection.
- `--contextual-renaming` / `--no-contextual-renaming`: toggle AI contextual file renaming for the run.
- `--export-report FILE --report-format html|json`: save an audit report of the run.
- `--preset demo|downloads|documents` (on `sort` and `scan`): use a standard folder instead of naming one (`demo` seeds `~/.autosorter/demo_workspace`—or `$AUTOSORTER_APP_DIR/demo_workspace`—with sample files whenever that folder is missing or empty, without overwriting existing user files).

## Command Palette
<a id="command-palette"></a>

The Command Palette is a global searchable overlay providing quick access to every action and workflow in the terminal interface. Press `[Ctrl+K]` from anywhere in the application to summon the palette.

### Navigation and Search Filtering

When the palette opens, focus is placed in the command search input field (`#palette-input`):
- **Real-Time Search Filtering**: As you type, the palette filters commands in real time across command titles, categories, descriptions, and keyboard shortcuts.
- **Arrow Navigation**: Press the `[Up]` and `[Down]` arrow keys to navigate through the filtered list of commands (`#palette-list`) while retaining focus in the input field.
- **Selection**: Press `[Enter]` while in the input field or click a highlighted command in the list to execute the action immediately.
- **Cancellation**: Press `[Esc]` to dismiss the command palette overlay without executing an action.

### Workflows Without Dedicated Shortcuts

While primary actions (such as scanning, executing plans, managing staged plan edits via `[Ctrl+Z]` / `[Ctrl+Shift+Z]` / `[Ctrl+Alt+R]`, or opening the **Model Manager** via `Open Model Manager` / `[Ctrl+G]`) have direct keybindings, eleven workflows do not have dedicated shortcuts and are executed directly through the command palette:

- **CRO Forensic Ingestion** (`Open CRO Forensic Ingestion`): Multi-study clinical compliance ingestion workflow to scan clinical study folders and organize documents into Trial Master File (TMF/ISF) folder structures.
- **Export Active Rules** (`Export Active Rules`): Open the rule export dialog to serialize active keyword rules and compliance policies to disk in Sortify JSON (`*.json`), Hazel (`*.hazelrules`), or DropIt (`*.ini`) formats.
- **Import External Rules** (`Import External Rules`): Open the rule migration dialog to import external rule sets and taxonomy definitions from Hazel, DropIt, Organize (`.yaml`/`.yml`), or TagSpaces configurations (also accessible directly during first-run setup in the onboarding wizard).
- **Export Simulation Report** (`Export Simulation Report`): Export dry-run simulation audit reports to HTML or JSON formats for verification before executing file moves.
- **Starter Rule Templates** (`Browse Starter Rule Templates`): Open the starter rule template gallery to browse and apply curated rule packs (such as Developer Workspace or Media & Downloads).
- **Invert Selection** (`Invert Selection`): Invert the transient edit selection across visible files in the plan tree without altering plan inclusion.
- **Collapse All** (`Collapse All`): Collapse all destination folders in the plan tree to inspect top-level categories.
- **Expand All** (`Expand All`): Expand all destination folders in the plan tree to inspect every planned file.
- **Troubleshooting Guide** (`Open Troubleshooting Guide`): Open the offline searchable troubleshooting modal to browse and filter recovery guides across all documented topics.
- **Diagnostics Doctor** (`Run Diagnostics Doctor`): Open the troubleshooting modal with the asynchronous Live System Health panel focused to inspect offline core and AI runtime checks and launch remediation actions.
- **Export Diagnostics** (`Export Diagnostics`): Export a scrubbed `0o600` diagnostic report containing recent redacted application logs and environment metadata.

## How Files Are Placed

Each file goes through these steps in order, and the first one that matches decides where it goes:
1. Locked paths you pinned in the TUI.
2. Compliance policies and the sensitivity classifier. Highly sensitive files go to a quarantine folder for review.
3. Keyword rules, imported rules, and policies (see [Rule Migration and Export](#rule-migration-and-export)), alongside rules learned from your past corrections.
4. Extension categories for files whose text isn't extracted (for example `Images`, `Screenshots`, `Installers`, `Ebooks`, `Fonts`, `Torrents`, `Archives`, `Executables`).
5. The folder a file with the same content went to before.
6. Content clustering for everything else.

<a id="ai-clustering-constraints"></a>
Clustering groups documents with similar wording and names each folder after its two strongest keywords (for example `Finance-Budget`). It recurses into large groups to make sub-folders, up to five levels deep. When fewer than three documents are left to cluster at the top level they go to `Miscellaneous`.

## Supported File Formats

Text is extracted from `.txt`, `.docx`, `.pptx`, `.odt`, `.rtf`, `.eml`, `.csv`, `.tsv`, `.xlsx`, `.xls`, `.pdf`, and structured text formats (`.md`, `.rst`, `.log`, `.json`, `.yaml`, `.yml`, `.html`, `.xml`). With the optional `ml` extra installed (`uv sync --extra ml`), images (`.png`, `.jpg`, `.jpeg`, `.bmp`, `.tiff`, `.webp`) are read with EasyOCR in strictly offline mode (`download_enabled=False`, requiring pre-provisioned `.pth` weights in `~/.EasyOCR/model` or `EASYOCR_MODULE_PATH`) and audio (`.mp3`, `.wav`, `.m4a`) is transcribed with `openai-whisper` (which requires `ffmpeg` and `whisper` on your `PATH`). Inspect local engine readiness anytime with `sortify model status` or `[Ctrl+G]` in the TUI. Every other file type is still sorted into an extension category folder.

## Undoing a Run

Every run is recorded as a session that can be rolled back:
```bash
sortify undo --list           # show recent sessions
sortify undo --latest         # roll back the most recent run
sortify undo --session-id ID  # roll back a specific run
```
In the TUI, `[Ctrl+Y]` opens the history view.

## Settings

View settings with `sortify config --show`, and change one with `config --set KEY VALUE`. Settings are stored in `~/.autosorter/settings.json`; command-line flags override them for a single run. In the TUI, `[Ctrl+O]` opens the settings dialog.

![Application Settings dialog in the Textual TUI](assets/tui/settings_modal.svg)

### Exclusion list (stop words)
Stop words are common terms (e.g. 'the', 'and', 'for') ignored when analyzing document text. They don't filter file types. List and set settings accept either a comma-separated string or a JSON array:
```bash
sortify config --set STOP_WORDS "word1,word2,word3"
sortify config --set STOP_WORDS '["word1", "word2", "word3"]'
```

### Cleaning up empty folders
When enabled, folders left empty after sorting are removed.
```bash
sortify config --set CLEANUP_EMPTY_FOLDERS true
```

### AI consent
```bash
sortify config --set AI_CONSENT_GRANTED true
sortify config --set AI_CONSENT_GRANTED null
```

## Rule Migration and Export
<a id="rule-migration-and-export"></a>

Sortify allows you to import existing rules from competitor automation tools—such as macOS Hazel, DropIt for Windows, Organize (`.yaml`/`.yml`), and TagSpaces—as well as export active rules for backup or cross-tool compatibility.

For runnable, offline CLI walkthroughs using bundled fixtures and sample rule packs (`examples/rules/downloads_starter.json`, `examples/rules/hazel_invoices.hazelrules`, `examples/rules/dropit_media.ini`, and `examples/rules/organize_cleanup.yaml`), see [Cookbook: Downloads Cleanup and Safe Rollback](tutorials/cookbook_downloads_cleanup.md) and [Cookbook: Rule Migration and Export](tutorials/cookbook_rule_migration.md).

### Accessing the Template Gallery and Rule Migration Tools

During first-run setup, you can launch rule migration directly from the **Model Onboarding Wizard** (`[Ctrl+W]`) by selecting **Import External Rules** (`#btn-import-rules`).

In the terminal interface (TUI):
1. Press `[Ctrl+O]` to open the **Application Settings** dialog.
2. Select the **AI & Privacy Settings** tab.
3. Choose **Starter Rule Template Gallery** (`#btn-open-templates`) to open the split-pane gallery scoped to your active workspace folder (`self.app.base_dir`). The left pane lists all ten built-in packs (`Media & Downloads`, `Developer Workspace`, `Screenshots & Captures`, `Installers & Packages`, `Financial & Tax Documents`, `Medical & Health Records`, `Legal & Contracts`, `Personal Admin & Utilities`, `Work & Projects`, and `Office & HR Records`) with `[Active]`, `[Staged]`, `[Partial]`, or `[Ready]` status badges, while the right-pane inspector (`#dt-template-preview`) previews patterns, rule kinds, target folders, notes, and conflicts. **Stage new rules disabled for review** (`#chk-gallery-stage-disabled`) is checked by default so new keywords and policies land disabled in `FOLDER_RULE_SCOPES` until you enable them in the Active Rule Manager.
4. Use the bottom action buttons to manage external rules:
   - **Import External Rules** (`#btn-import-rules`): opens the rule import dialog to migrate rules from Hazel, DropIt, Organize (`.yaml`/`.yml`), or TagSpaces.
   - **Export Rules** (`#btn-export-rules`): opens the rule export dialog (with a workspace-rooted default path and native Save-As `Browse...` picker) to save active keyword rules and policies to disk.
   - **Apply Selected Templates** (`#btn-apply-templates`): stages (or immediately activates when unchecked) checked starter template packs into the active folder scope without overwriting custom rules (`keep_existing`).
   - **Close** (`#btn-close-gallery`) or `[Esc]`: returns to the settings dialog.

From the headless CLI, inspect and stage starter packs directly:
```bash
sortify rules templates list --folder ~/Downloads --json
sortify rules templates apply media_downloads screenshots_captures --folder ~/Downloads --dry-run
sortify rules templates apply media_downloads --folder ~/Downloads --disabled
sortify rules templates apply developer_workspace --folder ~/Code --enable
```

### Active Rule Manager
<a id="active-rule-manager"></a>

Sortify provides a dedicated **Active Rule Manager** modal to inspect, add, edit, toggle, and delete active keyword rules and compliance policies.

#### Launching the Rule Manager
You can open the active rule manager using either of the following methods:
- **Direct Shortcut**: Press `[Ctrl+R]` from the main plan tree review screen.
- **Settings Dialog**: Press `[Ctrl+O]` to open Settings, switch to the **AI & Privacy Settings** tab, and select **Active Rule Manager** (`#btn-open-rules`).
- **Command Palette**: Press `[Ctrl+K]` and select **Open Active Rule Manager**.

*Note on focus*: When focus is inside a text input field (such as the tree search box or modal input fields), `[Ctrl+R]` and `[F2]` do not trigger modal actions. Defocus the text input or press `[Esc]` before using these shortcuts.

#### Managing Rules and Controls
The active rule manager displays all configured rules in the interactive **Rules Table** (`#rules-table`) with columns for `Status` (Active, Disabled, or `⚠ Masked by '<pattern>'` when a higher-priority policy shadows a lower-priority policy), `Type` (e.g. `keyword`, `compliance`, `pattern`, `size`, `age`, including compound badges such as `[all]`, `[any]`, `[none]`, `[not]`, `[regex]`, and `[case]`), `Pattern`, `Target Folder`, and `Priority`.

Use the following shortcuts and button controls:
- **Toggle Rule Status** (`[Space]` or `#btn-toggle-rule`): Toggles the selected rule between *Active* and *Disabled*. Toggling a keyword rule moves it between `KEYWORD_RULES` and `DISABLED_KEYWORD_RULES`, and toggling a learned rule moves it between `LEARNED_RULES` and `DISABLED_LEARNED_RULES` while preserving separator-normalized stem matching (`_` and `-`) and row cursor focus on the table.
- **Add Rule** (`#btn-add-rule`): Opens the rule editor modal (`RuleEditModal`) to define either a keyword rule or a prioritized policy (`type`, `expression`, `target_path`, `rename_pattern`, `priority`, `halting`, and optional `action`), including compound boolean conditions. Choose **Match Mode** (`Simple Keyword / Pattern`, `All conditions (AND)`, `Any condition (OR)`, or `None of conditions (NOR)`), configure optional **Negate**, **Regex** (bounded to 256 characters and validated against ReDoS nested quantifiers), and **Case-sensitive** flags, and add or remove multi-clause conditions (`name`, `extension`, `content`, `path`, or `any_text` with `contains`, `equals`, `starts_with`, `ends_with`, `glob`, or `regex` operators). Pick a workspace file in `#select-sample-file` to live-test your draft rule locally without outbound network calls or moving files, and view total matching file counts across the workspace. Target paths, rename templates, and policy actions are validated before saving.
- **Edit Rule** (`[Enter]` or `#btn-edit-rule`): Opens the rule editor modal for the highlighted keyword rule or compound policy, allowing you to update its rule category, policy attributes, match mode, boolean condition clauses, flags, summary pattern expression, rename template, or target folder while live-previewing sample matches.
- **Delete Rule** (`[Delete]` or `#btn-delete-rule`): Prompts a confirmation dialog (`DeleteRuleConfirmModal`) before permanently deleting the selected rule or policy from settings.
- **Import Rules** (`[Ctrl+I]` / `[I]` or `#btn-import-rules`): Opens the external rule import dialog (`RuleImportModal`) to import rules from Hazel, DropIt, Organize (`.yaml`/`.yml`), TagSpaces, or Sortify JSON. Completing the import workflow updates the rules table immediately without closing the active rule manager.
- **Export Rules** (`[Ctrl+E]` / `[E]` or `#btn-export-rules`): Opens the export dialog (`ExportRulesModal`) showing format-aware preflight counts and any fail-closed skipped rules before exporting to Sortify JSON, Hazel, or DropIt formats.
- **Browse Templates** (`[Ctrl+B]` / `[B]` or `#btn-browse-templates`): Opens the template gallery modal (`TemplateGalleryModal`) to browse and apply pre-configured starter packs. When templates are applied, the rules table refreshes immediately.
- **Close Dialog** (`[Esc]` or `#btn-close-rules`): Closes the active rule manager and returns to the previous view. When any rule was added, edited, toggled, imported, or deleted during the session, Sortify automatically rescans the active workspace directory.

#### Inspecting Plan Routing and Document Previews
- **Plan Tree Routing Badges & Inspector**: Every file leaf in `#plan-tree` displays a compact routing badge (`[POLICY]`, `[KEYWORD]`, `[LEARNED]`, `[JEV]`, `[HIST]`, `[SIM]`, `[FOLDER]`, `[EXT]`, `[CLUSTER]`, or `[FALLBACK]`). Selecting a file updates the inspector panel with the winning rule expression, policy priority, or top TF-IDF cluster keywords.
- **Document Text & Density Preview** (`[Ctrl+X]`): Opens `ExtractionPreviewModal` for any supported document format (both PDF and non-PDF files) to inspect sanitized extracted text (with secret tokens and home paths scrubbed) alongside per-page PDF character density metrics.

### Importing External Rules

The **Import External Rules** modal lets you import rules from third-party tools into Sortify:

#### Supported Importers
- **Hazel (`.hazelrules`, `.plist`)**: Parses Apple property list rule packages (`HazelRuleImporter`), preserving `all` (`AND`), `any` (`OR`), and `none` (`NOR`) condition modes, nested condition groups (up to 2 nesting levels and 32 clauses), negated operators (`does not contain`, `is not`, `does not match`), bounded regular expressions, case-sensitivity flags, single-condition metadata policies (`Size`, `Age`, `DateModified`, `DateCreated`, `EXIFDate`), `RenamePattern` templates, move actions, and archive extraction actions (`NSRuleActionUnarchive` / `Unarchive`) on `PolicyRule` entries.
- **DropIt (`.ini`, `.xml`, `.json`, `.dropit`)**: Parses DropIt INI, XML, and JSON association packages (`DropItRuleImporter`), translating move and archive extraction (`Extract` / `Unarchive`) rules, `/` exclusion masks (such as `*.jpg/sea*`), `#` / `!` / `-` exclusion tokens, XML/JSON `<Exclude>` filters, regular expression associations, and case-sensitivity flags into keyword rules and compound `PolicyRule` entries.
- **Organize (`.yaml`, `.yml`)**: Safely parses `organize` YAML rule configurations (`OrganizeRuleImporter`) using `yaml.safe_load`, mapping `extension`, `name`, `regex`, `filecontent`, `size`, and `duplicate` filters (including `filter_mode` and `not` negation) and `move` / `trash` actions into keyword rules and `PolicyRule` entries while recording warnings for unsupported features such as `shell`/`python` script actions or Jinja templates.
- **TagSpaces (`taggroup.json`, `taggroups.json`)**: Parses TagSpaces tag taxonomy and smart rule exports (`TagSpacesRuleImporter`), converting tag groupings into keyword rules and multi-clause `AND` smart rules (including negated operators) into single compound `PolicyRule` entries.
- **Sortify JSON (`*.json`)**: Imports native Sortify JSON rule backups (`SortifyRuleImporter`, v1 and v2) with lossless fidelity across `KEYWORD_RULES`, `DISABLED_KEYWORD_RULES`, `LEARNED_RULES`, `DISABLED_LEARNED_RULES`, `EXTENSION_CATEGORIES`, `POLICIES` (active and disabled, including `match_mode`, `conditions`, `negate`, `regex`, `case_sensitive`, metadata policy types, and `rename_pattern`), and per-folder `FOLDER_RULE_SCOPES`.

#### Import Workflow
1. Select **Browse...** (`#btn-browse-rule-file`) to choose a rule file via your OS file dialog, or type the path in `#input-rule-file-path` (supports `.hazelrules`, `.plist`, `.ini`, `.xml`, `.json`, `.dropit`, `.yaml`, and `.yml`).
2. Select **Parse File** (`#btn-parse-rule-file`) or press `[Enter]` (selecting a file via **Browse...** parses it automatically).
3. Keep **Import new rules disabled for review** (`#chk-import-disabled`) checked (the default for external Hazel, DropIt, Organize, and TagSpaces packages) to stage newly imported rules as disabled until you inspect and enable them. Native **Sortify JSON** backups automatically preserve each rule's original active and disabled states unless you explicitly check `#chk-import-disabled` or pass `--disabled` / `--enable`.
4. Inspect the parsed preview:
   - **Imported Keywords**: Displays extracted keyword mappings and normalized relative destination folders.
   - **Imported Policies**: Displays rule types (including `[unarchive]`, `[all]`, `[any]`, `[none]`, `[not]`, `[regex]`, and `[case]` badges), readable condition summaries or wildcard/regex/metadata expressions, target paths, and rule priorities.
   - **Warnings Banner**: Displays converted destination paths (`'original' -> 'relative'`), skipped unsafe paths, and fail-closed rules containing unsupported filters.
5. Resolve any detected conflicts (see [Conflict Resolution](#conflict-resolution) below).
6. Select **Merge Rules into Settings** (`#btn-merge-imported-rules`) to commit the imported rules.

#### Path Normalization, Unarchive Mapping, and Fail-Closed Filter Guards
- **Destination Path Normalization**: Exported absolute destination paths (POSIX `/Users/...`, Windows `C:\...`, UNC shares `\\server\share\...`, `~/...`, `%ENV%\...`, and `file://` URIs) are converted into safe relative folder paths and listed with a preview warning. Rules whose destination cannot become a safe relative folder (such as `/`, `C:\`, traversal segments `..`, illegal characters, or OS-reserved names) are skipped before merge with a warning.
- **Archive Extraction Mapping**: External extraction rules (`Unarchive`, `NSRuleActionUnarchive`, `Extract`, `Unpack`, `Decompress`) map to Sortify's built-in `unarchive` policy action when destination folders are valid.
- **Compound Exclusions and Negations**: DropIt `/` exclusion separators (`*.jpg/sea*`), `<Exclude>` tags, `#` / `!` / `-` exclusion masks, Hazel `none` groups and negated operators (`does not contain`, `is not`), and TagSpaces negated smart-rule clauses convert directly into compound negated `PolicyCondition` clauses instead of splitting rules into `OR` catch-alls.
- **Fail-Closed Handling of Unsupported Filters**: Rules that rely on unsupported DropIt/TagSpaces numeric file-size or date filters, multi-condition/nested Hazel metadata combinations, OS extended attributes, or unrecognized condition operators fail closed: the importer skips the entire rule and appends a descriptive warning to `ImportResult` rather than stripping the narrowing filter and emitting a broad catch-all rule. Script executions and `Copy`-only actions are likewise skipped with warnings.
- **Syntax Errors and Malformed Files**: If a file cannot be parsed or contains syntax errors (including unsafe or >256-character regular expressions), the importer surfaces non-blocking warnings without corrupting existing settings.
- **TagSpaces Asymmetry**: TagSpaces taxonomy and smart rule imports generate keyword rules and compound policies, while exporting back to native TagSpaces taxonomy files is not supported (see [Exporting Active Rules](#exporting-active-rules)).

#### Headless CLI Rule Management, Folder Scopes, and Profiles
You can inspect, add, remove, enable, disable, import, and export rules from scripts or CI—globally, scoped to a folder (`--folder`), or inside a named profile (`--profile` / `--settings-file` across all CLI commands, sharing `store.db` undo history and ONNX models in `~/.autosorter/`):
```bash
# List, add, disable, re-enable, or remove rules (supports --folder, --profile, --settings-file, and --json)
sortify rules list --folder ~/Downloads --json
sortify rules add invoice Finances/Invoices --folder ~/Downloads
sortify rules disable "q1 tax report" --kind learned --folder ~/Downloads
sortify rules enable "q1 tax report" --kind learned --folder ~/Downloads
sortify rules remove invoice --folder ~/Downloads

# Run sorting or scanning with a named profile (~/.autosorter/profiles/work.json)
sortify sort ~/Downloads --profile work --dry-run

# Preview converted paths, skipped clauses, and conflicts without modifying settings
sortify rules import ~/Exports/profile.ini --dry-run
sortify rules import ~/Exports/organize.yaml --dry-run

# Import external rules disabled for review (default) with conflict resolution overrides
sortify rules import ~/Exports/rules.hazelrules --conflict-strategy keep_existing --resolve invoice=overwrite

# Import new rules enabled immediately and emit structured JSON output
sortify rules import ~/Exports/rules.hazelrules --enable --json

# Restore a lossless Sortify JSON v2 backup (preserves active, disabled, learned, extension, compound, and folder-scoped rules)
sortify rules import ./backup_rules.json

# Export rules to Sortify JSON v2, Hazel (.hazelrules), or DropIt (.ini)
sortify rules export ./backup_rules.json
sortify rules export ./dropit_rules.ini --format dropit_ini --folder ~/Downloads
```

### Conflict Resolution
<a id="conflict-resolution"></a>

When an imported rule targets a keyword or pattern that already exists in your settings with a different target path, Sortify flags it under **Detected Rule Conflicts**:

- **Bulk Resolution Strategy**: Use the dropdown selector to apply a uniform policy across all conflicts:
  - **Keep Existing (Skip Conflicts)** (`keep_existing`): Retains your existing settings rule and ignores the incoming conflicting rule.
  - **Overwrite Existing Rules** (`overwrite`): Replaces your existing destination path with the imported rule's destination path.
  - **Skip Conflicting Rules** (`skip_conflicting`): Omits conflicting rules while merging non-conflicting rules.
- **Interactive Per-Rule Override**: In the **Rule Conflicts** table (`#dt-rule-conflicts`), click or press `[Space]` or `[Enter]` on any row to cycle that rule's resolution individually between *Keep Existing*, *Overwrite*, and *Skip Conflicting*.

### Exporting Active Rules
<a id="exporting-active-rules"></a>

The **Export Active Rules** modal (`ExportRulesModal`) and `rules export` CLI compute a format-aware preflight plan before writing to disk, surfacing exact written counts and any fail-closed skipped rules.

#### Supported Export Formats
- **Sortify JSON (`*.json`)**: Lossless native Sortify JSON format (`format: "sortify"`, version 2) preserving full rule structure across `KEYWORD_RULES`, `DISABLED_KEYWORD_RULES`, `LEARNED_RULES`, `DISABLED_LEARNED_RULES`, `EXTENSION_CATEGORIES`, `DISABLED_EXTENSION_CATEGORIES`, `POLICIES` (active and disabled, including compound boolean conditions, metadata expressions, priorities, halting flags, and rename templates), and per-folder `FOLDER_RULE_SCOPES`.
- **Hazel Rules (`*.hazelrules`)**: Apple property list format exporting active `KEYWORD_RULES`, `LEARNED_RULES`, `EXTENSION_CATEGORIES`, and `POLICIES` to Hazel-compatible move (`NSRuleActionMove`), unarchive (`NSRuleActionUnarchive`), trash (`NSRuleActionTrash`), and rename (`NSRuleActionRename`) rules while preserving `Any` keyword/compliance targets, bare `Extension` targets, and `SortifyPriority` / `SortifyHalting` / `SortifyAction` metadata for round-trip re-import.
- **DropIt Configuration (`*.ini`)**: Standard DropIt configuration file with `[DropIt]` header and `[Association_N]` sections exporting compatible `KEYWORD_RULES`, `LEARNED_RULES`, `EXTENSION_CATEGORIES`, and filename/pattern `POLICIES` (including `RenamePattern`, `Regex`, and `Sortify*` metadata). Incompatible policies — including `duplicate` disposal rules, metadata filters (`size`, `age`, `modified_date`, `created_date`, `exif_date`), content/path-only filters, wildcard deletes, and disabled policies — are skipped fail-closed and listed in the preflight callout and CLI `skipped_rules` output rather than emitting unsafe wildcard deletes or raw metadata masks.

*Note: While TagSpaces tag groups can be imported into keyword rules, exporting back to native TagSpaces taxonomy files is not supported.*

#### Export Workflow
1. Select your target format from the **Export Format** dropdown (`sortify_json`, `hazel`, or `dropit_ini`). The destination filename extension (`.json`, `.hazelrules`, or `.ini`), preflight rule summary, and any fail-closed skipped-rules callout update immediately.
2. Enter the target file path in the **Destination File Path** field (`#input-export-path`).
3. Select **Export N Rules** (`#btn-do-export`) or press `[Enter]`. For scripted exports, `sortify rules export <path> --dry-run --json` previews exact `written_count`, per-store counts, `skipped_count`, and `skipped_rules` before writing.

#### Path Validation and Safety Guards
Destination paths are validated before writing:
- Directory traversal segments (`..`) and null characters (`\0`) are rejected.
- Destination paths pointing to existing directory paths rather than file paths are blocked.
- Parent directories are automatically created if they do not yet exist, provided write permissions are available.

## Background Folder Monitoring

For an end-to-end offline walkthrough of `daemon run-all --dry-run`, `daemon start`, `daemon status`, and `daemon stop` in an isolated sandbox, see [Cookbook: Background Daemon Monitoring](tutorials/cookbook_daemon_monitoring.md).

The daemon watches a folder and sorts new files as they arrive:
```bash
sortify daemon start ~/Downloads
sortify daemon status
sortify daemon stop
```
`pause`, `resume`, `health`, `metrics`, and `list` are also available.

### Multi-Folder Batch Controls & One-Shot Sweeps

When multiple folders are configured in `WATCH_DIRECTORIES` (via config or the TUI **Background Watchers & Daemon Manager** `[Ctrl+T]`), you can manage every isolated watcher together or run a single bounded sweep:
```bash
sortify daemon start --all
sortify daemon pause --all
sortify daemon resume --all
sortify daemon stop --all
sortify daemon run-all
```
- Batch lifecycle commands (`--all`) are idempotent: `daemon start --all` skips folders that already have a live watcher PID instead of failing the batch, and every command supports `--json` for structured per-folder reporting.
- `daemon run-all` executes a single bounded sorting pass across every folder in `WATCH_DIRECTORIES`, honoring per-folder `FolderLock` concurrency guards and scoped rules (`--dry-run` and `--flush-trash` are supported).

### OS Login Autostart & Scheduled Sweeps

All OS startup and timer registrations run strictly at **user scope** (no administrator or root privileges required) and work for both packaged binaries and source checkouts:
```bash
# Automatically launch all WATCH_DIRECTORIES watchers at user login
sortify daemon autostart enable
sortify daemon autostart status
sortify daemon autostart disable

# Schedule periodic multi-folder sweeps (every-30m, hourly, daily, weekly)
sortify daemon schedule set daily --time 02:00
sortify daemon schedule set weekly --day sun --time 03:30
sortify daemon schedule status
sortify daemon schedule clear
```
- **macOS**: writes user-level `launchd` LaunchAgents under `~/Library/LaunchAgents/`.
- **Linux**: writes `systemd --user` units/timers under `~/.config/systemd/user/` (with XDG `~/.config/autostart/` fallback for login autostart, or `--backend xdg`).
- **Windows**: registers user-level Task Scheduler tasks (`SortifyAutostart` and `SortifyScheduledSweep`) at least-privilege interactive user scope.
- You can also toggle login autostart, pick a sweep cadence, run **Start All / Pause All / Resume All / Stop All**, and optionally start a watcher immediately when adding a folder inside the TUI **Background Watchers & Daemon Manager** (`[Ctrl+T]`).

![Watchdog Event Aggregation & Debounce State Machine](assets/diagrams/user_guide_watchdog_state.svg)

- **Incomplete downloads and lock files are ignored.** Files ending in `.crdownload`, `.tmp`, `.download`, `.part`, `.partial`, `.opdownload`, `.aria2`, or `.!qb`, Office and LibreOffice lock files (`~$*`, `.~lock.*#`), and Safari `*.download/` bundles are skipped, and files with open write handles or active companion files are held until they finish and close.
- **Bursts are batched.** After a file event the daemon waits 0.6 seconds (`DEBOUNCE_DELAY`) for more changes, and never more than 5 seconds (`MAX_DEBOUNCE_DELAY`) during a continuous stream of writes.

## Offline Mode
<a id="offline-non-semantic-mode"></a>

If you decline the model download, are offline during setup, or the model is missing, the app runs without the embedding model:
- Documents are still clustered by content, using TF-IDF keyword vectors instead of sentence embeddings. Groupings can be a little less precise for documents that use different words for the same topic.
- No network connections are made for the model.

## Privacy
<a id="privacy-configurations"></a>

All document processing happens on your machine, and local databases are encrypted. The app's only network traffic is the optional model download and a security-advisory check for that model. See the Privacy Policy (`PRIVACY.md` in the repository) for details.
