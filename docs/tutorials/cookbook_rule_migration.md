---
description: Offline CLI cookbook for previewing, importing, and exporting Sortify JSON, Hazel, DropIt, and organize YAML rule packs into named profiles.
---

# Cookbook: Rule Migration and Export

This cookbook shows how to preview, import, resolve conflicts, and export rule packs from the CLI using the four sample files bundled in `examples/rules/`:

- `examples/rules/downloads_starter.json` (native Sortify JSON v2)
- `examples/rules/hazel_invoices.hazelrules` (macOS Hazel Apple plist)
- `examples/rules/dropit_media.ini` (DropIt INI profile with exclusion masks and archive extraction)
- `examples/rules/organize_cleanup.yaml` (`organize` YAML rules)

All commands run offline (`--decline-ai-consent` and `PYTHON_KEYRING_BACKEND=keyring.backends.fail.Keyring`) against an isolated temporary Sortify state directory and named profile (`--profile migration-demo`), so your real settings are never touched.

## 1. Create an Isolated State Directory

```bash
export PYTHON_KEYRING_BACKEND=keyring.backends.fail.Keyring
export SORTIFY_MIGRATION_DIR="$(mktemp -d)"
export AUTOSORTER_APP_DIR="$SORTIFY_MIGRATION_DIR/app"
export SORTIFY_KEYS_DIR="$SORTIFY_MIGRATION_DIR/keys"
```

## 2. Dry-Run Preview All Four Sample Rule Packs

Use `rules import <file> --dry-run --json` to inspect extracted keyword rules, compound policies, normalized destination paths, conflicts, and warnings before changing any settings:

```bash
for pack in \
  examples/rules/downloads_starter.json \
  examples/rules/hazel_invoices.hazelrules \
  examples/rules/dropit_media.ini \
  examples/rules/organize_cleanup.yaml; do
  echo "=== $pack ==="
  uv run sortify rules import "$pack" \
    --dry-run --json --decline-ai-consent
done
```

Expected preview JSON for `examples/rules/hazel_invoices.hazelrules`:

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
uv run sortify rules import examples/rules/hazel_invoices.hazelrules \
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
uv run sortify rules import examples/rules/downloads_starter.json \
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
uv run sortify rules list --profile migration-demo --json --decline-ai-consent
```

## 5. Preview and Export Rules for Backup or Sharing

Preview a lossless Sortify JSON v2 export with `--dry-run --json` before writing to disk:

```bash
uv run sortify rules export "$SORTIFY_MIGRATION_DIR/exported_rules.json" \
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
uv run sortify rules export "$SORTIFY_MIGRATION_DIR/exported_rules.json" \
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
