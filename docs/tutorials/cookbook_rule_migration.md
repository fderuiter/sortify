---
description: Offline CLI cookbook for previewing, importing, and exporting Sortify JSON, Hazel, DropIt, and organize YAML rule packs into named profiles.
---

# Cookbook: Rule Migration and Export

This cookbook shows how to preview, import, resolve conflicts, and export rule packs from the CLI across all four supported rule formats:

- `downloads_starter.json` (native Sortify JSON v2)
- `hazel_invoices.hazelrules` (macOS Hazel Apple plist)
- `dropit_media.ini` (DropIt INI profile with exclusion masks and archive extraction)
- `organize_cleanup.yaml` (`organize` YAML rules)

All commands run offline (`--decline-ai-consent` and `PYTHON_KEYRING_BACKEND=keyring.backends.fail.Keyring`) against an isolated temporary directory and named profile (`--profile migration-demo`), so your real settings are never touched and no repository checkout is required.

## Prerequisites

- Install Sortify from PyPI (`uv tool install smart-autosorter` or `pipx install smart-autosorter`).

## 1. Create an Isolated State Directory and Sample Rule Packs

Set up isolated Sortify state directories and write four sample rule packs into `$SORTIFY_MIGRATION_DIR/rules/` (contributors in a source checkout can also find the same packs under `examples/rules/`):

```bash
export PYTHON_KEYRING_BACKEND=keyring.backends.fail.Keyring
export SORTIFY_MIGRATION_DIR="$(mktemp -d)"
export AUTOSORTER_APP_DIR="$SORTIFY_MIGRATION_DIR/app"
export SORTIFY_KEYS_DIR="$SORTIFY_MIGRATION_DIR/keys"

mkdir -p "$SORTIFY_MIGRATION_DIR/rules"

cat <<'EOF' > "$SORTIFY_MIGRATION_DIR/rules/downloads_starter.json"
{
  "format": "sortify",
  "version": 2,
  "KEYWORD_RULES": {
    "ebook": "Ebooks",
    "audiobook": "Media/Audiobooks",
    "podcast": "Media/Audio",
    "invoice": "Financial/Invoices",
    "receipt": "Financial/Receipts"
  },
  "DISABLED_KEYWORD_RULES": {
    "setup": "Installers"
  },
  "EXTENSION_CATEGORIES": {
    "Ebooks": [".epub", ".mobi", ".azw3"],
    "Fonts": [".ttf", ".otf", ".woff", ".woff2"],
    "Torrents": [".torrent"]
  },
  "POLICIES": [
    {
      "type": "pattern",
      "expression": "*.mp3",
      "target_path": "Media/Audio",
      "priority": 72,
      "halting": false,
      "enabled": true
    },
    {
      "type": "pattern",
      "expression": "*.mp4",
      "target_path": "Media/Video",
      "priority": 72,
      "halting": false,
      "enabled": true
    },
    {
      "type": "pattern",
      "expression": "Screenshot*",
      "target_path": "Media/Screenshots",
      "priority": 82,
      "halting": false,
      "enabled": true
    }
  ]
}
EOF

cat <<'EOF' > "$SORTIFY_MIGRATION_DIR/rules/hazel_invoices.hazelrules"
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Rules</key>
  <array>
    <dict>
      <key>NSRuleName</key><string>PDF Invoices</string>
      <key>NSRuleConditions</key>
      <array>
        <dict><key>target</key><string>Name</string><key>operator</key><string>contains</string><key>value</key><string>invoice</string></dict>
        <dict><key>target</key><string>Extension</string><key>operator</key><string>is</string><key>value</key><string>pdf</string></dict>
      </array>
      <key>NSRuleActions</key>
      <array><dict><key>DestinationPath</key><string>Financial/Invoices</string></dict></array>
    </dict>
    <dict>
      <key>NSRuleName</key><string>Expense Receipts</string>
      <key>NSRuleConditions</key>
      <array>
        <dict><key>target</key><string>Name</string><key>operator</key><string>contains</string><key>value</key><string>receipt</string></dict>
      </array>
      <key>NSRuleActions</key>
      <array><dict><key>DestinationPath</key><string>Financial/Receipts</string></dict></array>
    </dict>
    <dict>
      <key>NSRuleName</key><string>Tax 1099 Forms</string>
      <key>NSRuleConditions</key>
      <array>
        <dict><key>target</key><string>Name</string><key>operator</key><string>contains</string><key>value</key><string>1099</string></dict>
      </array>
      <key>NSRuleActions</key>
      <array><dict><key>DestinationPath</key><string>Taxes/1099</string></dict></array>
    </dict>
  </array>
</dict>
</plist>
EOF

cat <<'EOF' > "$SORTIFY_MIGRATION_DIR/rules/dropit_media.ini"
[DropIt]
Version=8.5

[Association_1]
Name=Audio Clips
Rules=*.mp3;*.wav;*.flac
Action=Move
Destination=Media/Audio

[Association_2]
Name=Video Clips
Rules=*.mp4;*.mkv;*.mov
Action=Move
Destination=Media/Video

[Association_3]
Name=Photos (Exclude Thumbnails)
Rules=*.jpg;*.png/thumb_*
Action=Move
Destination=Media/Photos

[Association_4]
Name=Unpack ZIP Archives
Rules=*.zip
Action=Extract
Destination=Archives/Extracted
EOF

cat <<'EOF' > "$SORTIFY_MIGRATION_DIR/rules/organize_cleanup.yaml"
rules:
  - name: Route PDF Documents
    filters:
      - extension: pdf
      - name:
          contains: report
    actions:
      - move: Work/Reports

  - name: Route Spreadsheets
    filters:
      - extension:
          - csv
          - xlsx
    actions:
      - move: Data/Spreadsheets

  - name: Route Screenshots
    filters:
      - name:
          startswith: Screenshot
    actions:
      - move: Media/Screenshots
EOF
```

## 2. Dry-Run Preview All Four Sample Rule Packs

Use `rules import <file> --dry-run --json` to inspect extracted keyword rules, compound policies, normalized destination paths, conflicts, and warnings before changing any settings:

```bash
for pack in \
  "$SORTIFY_MIGRATION_DIR/rules/downloads_starter.json" \
  "$SORTIFY_MIGRATION_DIR/rules/hazel_invoices.hazelrules" \
  "$SORTIFY_MIGRATION_DIR/rules/dropit_media.ini" \
  "$SORTIFY_MIGRATION_DIR/rules/organize_cleanup.yaml"; do
  echo "=== $pack ==="
  sortify rules import "$pack" \
    --dry-run --json --decline-ai-consent
done
```

Expected preview JSON for `hazel_invoices.hazelrules`:

```json
{
  "status": "preview",
  "dry_run": true,
  "scope": "global",
  "import_disabled": true,
  "preserve_states": false,
  "source_format": "Hazel (.hazelrules)",
  "keyword_rules": {
    "receipt": "Financial/Receipts",
    "1099": "Taxes/1099"
  },
  "policies": [
    {
      "type": "pattern",
      "expression": "ALL(name contains 'invoice', extension == 'pdf')",
      "match_mode": "all",
      "conditions": [
        { "field": "name", "operator": "contains", "value": "invoice" },
        { "field": "extension", "operator": "equals", "value": "pdf" }
      ],
      "target_path": "Financial/Invoices",
      "priority": 75,
      "halting": false
    }
  ],
  "conflicts": [],
  "warnings": [],
  "unsupported": [],
  "summary": {
    "extracted_keywords": 2,
    "extracted_policies": 1,
    "conflicts": 0,
    "warnings": 0,
    "unsupported": 0
  }
}
```

Notice that external formats (`hazel_invoices.hazelrules`, `dropit_media.ini`, `organize_cleanup.yaml`) default to `"import_disabled": true` so imported rules land disabled for review until you enable them, while native Sortify JSON v2 (`downloads_starter.json`) preserves each rule's original active or disabled state (`"preserve_states": true`).

## 3. Import Into a Named Profile (`--profile`)

Create an isolated named profile (`migration-demo`) and import the Hazel invoice pack with `--enable`:

```bash
sortify rules import "$SORTIFY_MIGRATION_DIR/rules/hazel_invoices.hazelrules" \
  --profile migration-demo --create-profile \
  --enable --decline-ai-consent --no-color
```

Expected output:

```text
Rule Import Summary (Hazel (.hazelrules))
  New rule staging: enabled immediately
  Extracted: 2 keyword rule(s), 1 policy rule(s)
  Keyword Rules:
    - receipt -> Financial/Receipts
    - 1099 -> Taxes/1099
  Policy Rules:
    - (pattern [mode=all] [2 clauses]) ALL(name contains 'invoice', extension == 'pdf') -> Financial/Invoices [priority=75]
  Settings updated: 2 active keyword(s), 0 disabled keyword(s), 1 policy rule(s).
```

Merge the native Sortify starter pack into the same profile, using `--conflict-strategy keep_existing` and an explicit per-rule override (`--resolve invoice=overwrite`):

```bash
sortify rules import "$SORTIFY_MIGRATION_DIR/rules/downloads_starter.json" \
  --profile migration-demo \
  --conflict-strategy keep_existing \
  --resolve invoice=overwrite \
  --decline-ai-consent --no-color
```

Expected output:

```text
Rule Import Summary (Sortify JSON)
  New rule staging: preserved from backup
  Extracted: 5 keyword rule(s), 3 policy rule(s)
  ...
  Settings updated: 6 active keyword(s), 1 disabled keyword(s), 4 policy rule(s).
```

## 4. Inspect Active Rules in the Profile

List the merged rules in `migration-demo` as structured JSON:

```bash
sortify rules list --profile migration-demo --json --decline-ai-consent
```

## 5. Preview and Export Rules for Backup or Sharing

Preview a lossless Sortify JSON v2 export with `--dry-run --json` before writing to disk:

```bash
sortify rules export "$SORTIFY_MIGRATION_DIR/exported_rules.json" \
  --profile migration-demo \
  --dry-run --json --decline-ai-consent
```

Expected output:

```json
{
  "status": "preview",
  "dry_run": true,
  "scope": "global",
  "format": "sortify_json",
  "output_path": "/tmp/.../exported_rules.json",
  "keyword_count": 6,
  "learned_count": 0,
  "extension_count": 3,
  "policy_count": 4,
  "written_count": 14,
  "skipped_count": 0,
  "skipped_rules": []
}
```

Write the export file (you can also pass `--format hazel` or `--format dropit_ini` for cross-tool exports):

```bash
sortify rules export "$SORTIFY_MIGRATION_DIR/exported_rules.json" \
  --profile migration-demo \
  --decline-ai-consent --no-color
```

Expected output:

```text
Exported 14 rule(s) (6 keyword rule(s), 4 policy rule(s), 3 extension group(s)) as 'sortify_json' to '/tmp/.../exported_rules.json'.
```

## 6. Clean Up the Temporary Directory

```bash
rm -rf "$SORTIFY_MIGRATION_DIR"
```

## Next Steps

- Apply starter templates and test rollback in [Downloads Cleanup and Safe Rollback](cookbook_downloads_cleanup.md).
- Read full importer/exporter capabilities and fail-closed filter guards in [User Guide: Rule Migration and Export](../user_guide.md#rule-migration-and-export).
