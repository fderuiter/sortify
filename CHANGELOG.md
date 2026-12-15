# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## [Unreleased]

## [0.1.0] - 2026-12-15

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
