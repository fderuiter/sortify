---
description: Offline CLI cookbook for inspecting starter rule templates, previewing and running a verified Downloads sort, and rolling back with undo --latest.
---

# Cookbook: Downloads Cleanup and Safe Rollback

This cookbook walks through an end-to-end offline Downloads cleanup workflow using the `sortify` CLI: inspecting built-in starter rule templates, staging or enabling a starter pack, previewing a sorting plan, executing verified file moves, and rolling the entire session back with `undo --latest`.

All commands run completely offline (`--decline-ai-consent` and `PYTHON_KEYRING_BACKEND=keyring.backends.fail.Keyring`) against an isolated temporary workspace with self-contained sample files, so neither your home directory nor any repository checkout is needed or modified.

## Prerequisites

- Install Sortify from PyPI (`uv tool install smart-autosorter` or `pipx install smart-autosorter`).

## 1. Create an Isolated Sandbox Workspace

Set up a temporary folder and isolated Sortify state directories (`AUTOSORTER_APP_DIR` and `SORTIFY_KEYS_DIR`), then seed five sample files directly inside `$SORTIFY_COOKBOOK_DIR/downloads`:

```bash
export PYTHON_KEYRING_BACKEND=keyring.backends.fail.Keyring
export SORTIFY_COOKBOOK_DIR="$(mktemp -d)"
export AUTOSORTER_APP_DIR="$SORTIFY_COOKBOOK_DIR/app"
export SORTIFY_KEYS_DIR="$SORTIFY_COOKBOOK_DIR/keys"

mkdir -p "$SORTIFY_COOKBOOK_DIR/downloads"
printf 'Quarterly invoice #1042 for consulting services.\n' > "$SORTIFY_COOKBOOK_DIR/downloads/invoice_q1.txt"
printf 'Coffee shop receipt for team lunch.\n' > "$SORTIFY_COOKBOOK_DIR/downloads/lunch_receipt.txt"
printf 'Form 1099-NEC tax summary for 2025.\n' > "$SORTIFY_COOKBOOK_DIR/downloads/tax_1099.txt"
printf 'Chapter 1 audiobook notes on distributed systems.\n' > "$SORTIFY_COOKBOOK_DIR/downloads/systems_audiobook.txt"
printf 'item,amount\npaper,12\npens,5\n' > "$SORTIFY_COOKBOOK_DIR/downloads/supplies.csv"
```

## 2. Inspect and Preview Starter Rule Templates

List the built-in starter template packs scoped to your sandbox folder:

```bash
sortify rules templates list \
  --folder "$SORTIFY_COOKBOOK_DIR/downloads" \
  --decline-ai-consent --no-color
```

Expected output (abbreviated):

```text
Starter Rule Template Packs (scope: /tmp/.../downloads)
  - media_downloads [NONE]: Media & Downloads (3 keyword(s), 2 policy rule(s), 3 extension group(s))
      Route downloaded ebooks, fonts, torrents, podcasts, audiobooks, and media clips.
  - developer_workspace [NONE]: Developer Workspace (3 keyword(s), 2 policy rule(s), 2 extension group(s))
      Organize patches, build logs, SQL/data exports, source tarballs, changelogs, and postmortems.
  - screenshots_captures [NONE]: Screenshots & Captures (2 keyword(s), 3 policy rule(s), 0 extension group(s))
      Separate desktop screenshots, CleanShot captures, and screen recordings from general photos.
  - installers_packages [NONE]: Installers & Packages (2 keyword(s), 2 policy rule(s), 1 extension group(s))
      Route macOS disk images, system packages, and setup binaries into dedicated installer folders.
  - financial_tax [NONE]: Financial & Tax Documents (5 keyword(s), 2 policy rule(s), 0 extension group(s))
      Automatically route invoices, receipts, tax returns, W-2s, and bank statements.
```

Preview applying `media_downloads` and `financial_tax` without modifying settings (`--dry-run`):

```bash
sortify rules templates apply media_downloads financial_tax \
  --folder "$SORTIFY_COOKBOOK_DIR/downloads" \
  --dry-run --decline-ai-consent --no-color
```

Expected output:

```text
[DRY-RUN] Rule Import Preview (Starter Templates)
  New rule staging: disabled for review
  Extracted: 8 keyword rule(s), 4 policy rule(s)
  Keyword Rules:
    - ebook -> Ebooks
    - audiobook -> Media/Audiobooks
    - podcast -> Media/Audio
    - invoice -> Financial/Invoices
    - receipt -> Financial/Receipts
    - tax -> Taxes/Returns
    - w2 -> Taxes/W2
    - statement -> Financial/Statements
  Policy Rules:
    - (pattern) *.mp3 -> Media/Audio [priority=72]
    - (pattern) *.mp4 -> Media/Video [priority=72]
    - (keyword) confidential tax -> Taxes/Confidential [priority=90]
    - (keyword) 1099 -> Taxes/1099 [priority=85]
  Dry-run complete: no settings were modified.
  Extension Categories:
    - .epub, .mobi, .azw3 -> Ebooks
    - .ttf, .otf, .woff, .woff2 -> Fonts
    - .torrent -> Torrents
```

Apply and enable the templates for the sandbox folder (or omit `--enable` to stage them disabled for review first):

```bash
sortify rules templates apply media_downloads financial_tax \
  --folder "$SORTIFY_COOKBOOK_DIR/downloads" \
  --enable --decline-ai-consent --no-color
```

You can also import custom or third-party rule packs with `sortify rules import` (see [Rule Migration and Export](cookbook_rule_migration.md)).

## 3. Scan and Dry-Run Verify the Plan

Run `scan` to inspect the proposed folder tree without moving any files:

```bash
sortify scan "$SORTIFY_COOKBOOK_DIR/downloads" \
  --decline-ai-consent --no-color
```

Expected output:

```text
Scanned 5 file(s) in '/tmp/.../downloads'. No files were moved.
Would move 5 file(s) into 8 folder(s) in '/tmp/.../downloads':
Financial/
  Invoices/
    invoice_q1.txt  [RULE: keyword "invoice"]
  Receipts/
    lunch_receipt.txt  [RULE: keyword "receipt"]
Media/
  Audiobooks/
    systems_audiobook.txt  [RULE: keyword "audiobook"]
Miscellaneous/
  supplies.csv  [RULE: clustering "paper, amount, 12"]
Taxes/
  1099/
    tax_1099.txt  [RULE: keyword "1099"]
```

Run `sort --dry-run` to execute the full pre-flight verifier (checking collisions, path-length limits, and workspace boundaries) without moving files:

```bash
sortify sort "$SORTIFY_COOKBOOK_DIR/downloads" \
  --dry-run --decline-ai-consent --no-color
```

Expected output includes:

```text
Would move 5 file(s) into 8 folder(s) in '/tmp/.../downloads':
Dry run: no files were moved. Run again without --dry-run to move them, or add --json for machine-readable output.
```

## 4. Execute the Verified Sort

Remove `--dry-run` to execute the verified moves in the isolated sandbox folder (pass `--yes` when running in a non-interactive script or CI runner; interactive terminals prompt for confirmation):

```bash
sortify sort "$SORTIFY_COOKBOOK_DIR/downloads" \
  --yes --decline-ai-consent --no-color
```

Expected output:

```text
Moved 5 file(s) into 8 folder(s) in '/tmp/.../downloads':
5 moved.
To undo this sort, run: sortify undo --latest
```

## 5. Preview and Roll Back with `undo --latest`

Every physical move is recorded in the local transactional ledger. Preview the rollback plan first:

```bash
sortify undo --latest --dry-run \
  --decline-ai-consent --no-color
```

Expected output:

```text
Dry-Run Undo Preview for Session '<session-id>':
  Total: 5 | Clean: 5 | Collisions: 0 | Missing: 0 | Hash Mismatches: 0
  [1] (CLEAN) /tmp/.../downloads/Miscellaneous/supplies.csv -> /tmp/.../downloads/supplies.csv (Ready for clean restoration)
  [2] (CLEAN) /tmp/.../downloads/Taxes/1099/tax_1099.txt -> /tmp/.../downloads/tax_1099.txt (Ready for clean restoration)
  [3] (CLEAN) /tmp/.../downloads/Media/Audiobooks/systems_audiobook.txt -> /tmp/.../downloads/systems_audiobook.txt (Ready for clean restoration)
  [4] (CLEAN) /tmp/.../downloads/Financial/Invoices/invoice_q1.txt -> /tmp/.../downloads/invoice_q1.txt (Ready for clean restoration)
  [5] (CLEAN) /tmp/.../downloads/Financial/Receipts/lunch_receipt.txt -> /tmp/.../downloads/lunch_receipt.txt (Ready for clean restoration)
```

Execute the rollback (pass `--yes` when running in a non-interactive script or CI runner; interactive terminals prompt for confirmation):

```bash
sortify undo --latest --yes \
  --decline-ai-consent --no-color
```

Expected output:

```text
Undo completed successfully for session '<session-id>'.
```

## 6. Clean Up the Temporary Sandbox

```bash
rm -rf "$SORTIFY_COOKBOOK_DIR"
```

## Next Steps

- Migrate rules from Hazel, DropIt, or Organize in [Rule Migration and Export](cookbook_rule_migration.md).
- Automate folder watching in [Background Daemon Monitoring](cookbook_daemon_monitoring.md).
- See the [User Guide](../user_guide.md) for TUI shortcuts and full CLI options.
