---
description: Offline CLI cookbook for registering watched folders, running dry-run sweeps, starting the Sortify background daemon, checking status, and stopping it.
---

# Cookbook: Background Daemon Monitoring

This cookbook demonstrates how to register a folder for continuous background monitoring, verify a dry-run sweep with `daemon run-all --dry-run`, start a live watcher (`daemon start`), check watcher health (`daemon status`), and shut it down cleanly (`daemon stop`).

All commands run offline (`--decline-ai-consent` and `PYTHON_KEYRING_BACKEND=keyring.backends.fail.Keyring`) against an isolated temporary directory and isolated Sortify state directories (`AUTOSORTER_APP_DIR` and `SORTIFY_KEYS_DIR`), so no real user folders are watched or modified and no repository checkout is required.

## Prerequisites

- Install Sortify from PyPI (`uv tool install smart-autosorter` or `pipx install smart-autosorter`).

## 1. Create an Isolated Inbox Sandbox

```bash
export PYTHON_KEYRING_BACKEND=keyring.backends.fail.Keyring
export SORTIFY_DAEMON_DIR="$(mktemp -d)"
export AUTOSORTER_APP_DIR="$SORTIFY_DAEMON_DIR/app"
export SORTIFY_KEYS_DIR="$SORTIFY_DAEMON_DIR/keys"

mkdir -p "$SORTIFY_DAEMON_DIR/inbox"
printf 'Quarterly invoice #1042 for consulting services.\n' > "$SORTIFY_DAEMON_DIR/inbox/invoice_q1.txt"
printf 'item,amount\npaper,12\npens,5\n' > "$SORTIFY_DAEMON_DIR/inbox/supplies.csv"
```

## 2. Register the Watched Folder and Preview a Sweep

Add the sandbox folder to `WATCH_DIRECTORIES` in the isolated settings store:

```bash
sortify daemon watch add "$SORTIFY_DAEMON_DIR/inbox" \
  --decline-ai-consent --no-color
```

Expected output:

```text
Added watched directory: /tmp/.../inbox
```

Run a bounded one-shot dry-run sweep across all configured watch directories before starting a live watcher:

```bash
sortify daemon run-all --dry-run \
  --decline-ai-consent --no-color
```

Expected output:

```text
Daemon run-all --all summary: 1 succeeded, 0 skipped, 0 failed (total 1):
  [DRY_RUN] /tmp/.../inbox
```

Pass `--json` to `daemon run-all --dry-run` for structured per-folder sweep output in scripts or scheduled jobs.

## 3. Start the Background Watcher

Start an isolated watcher process for the sandbox inbox:

```bash
sortify daemon start "$SORTIFY_DAEMON_DIR/inbox" \
  --decline-ai-consent --no-color
```

Expected output:

```text
Daemon started (PID: <pid>) watching '/tmp/.../inbox'.
```

## 4. Check Daemon Status and Health

Inspect the live watcher PID, uptime, queue depth, and active workers:

```bash
sortify daemon status "$SORTIFY_DAEMON_DIR/inbox" \
  --decline-ai-consent --no-color
```

Expected output:

```text
Daemon Status (PID: <pid>):
  Status: RUNNING
  Base Directory: /tmp/.../inbox
  Uptime: 1.34s
  Queue Depth: 0 / 1000
  Active Workers: 4
  Relocating Files: False
```

You can also inspect `daemon health`, `daemon metrics`, `daemon events`, or manage multiple watched folders together with `daemon start --all` and `daemon stop --all`.

## 5. Stop the Background Watcher

Shut down the sandbox watcher cleanly:

```bash
sortify daemon stop "$SORTIFY_DAEMON_DIR/inbox" \
  --decline-ai-consent --no-color
```

Expected output:

```text
Daemon shutdown initiated (Daemon shutting down).
```

## 6. Clean Up the Temporary Sandbox

```bash
rm -rf "$SORTIFY_DAEMON_DIR"
```

## Next Steps

- Configure user-scope login autostart (`daemon autostart enable`) and scheduled sweeps (`daemon schedule set`) in [User Guide: Background Folder Monitoring](../user_guide.md#background-folder-monitoring).
- Test rule imports in [Rule Migration and Export](cookbook_rule_migration.md).
- Practice dry-run sorting and rollback in [Downloads Cleanup and Safe Rollback](cookbook_downloads_cleanup.md).
