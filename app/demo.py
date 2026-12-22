"""Executable CLI demo and sample workspace seeding helpers for Smart AutoSorter."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, NoReturn

from app.cli.batch_outcome import (
    EXIT_SUCCESS,
    build_ledger_retry_hint,
    resolve_batch_outcome,
)
from app.cli.error_emitter import emit_cli_error
from app.config import AppSettings
from app.core import sample_corpus
from app.core.domain_contracts import _make_json_serializable
from app.core.path_utils import _resolve_app_dir
from app.core.pipeline import SortPipeline
from app.core.plan_format import format_plan_tree
from app.core.session import AppSession

DEMO_WORKSPACE_REL = "sandbox/demo_workspace"
_DEMO_PLACEHOLDER_NAMES = frozenset(
    {
        ".gitkeep",
        ".branches",
        ".sortify_duplicates",
        ".sortify_overwritten",
    }
)


def get_demo_workspace_dir() -> Path:
    """Return the canonical demo workspace directory inside the app data directory.

    Respects ``AUTOSORTER_APP_DIR`` without creating any directories on disk.
    """
    return _resolve_app_dir() / "demo_workspace"


def warn_if_legacy_demo_workspace(
    target_path: Path | str,
    *,
    quiet: bool = False,
    json_output: bool = False,
) -> None:
    """Emit a non-destructive notice if a legacy ``./sandbox/demo_workspace`` exists in CWD."""
    if quiet or json_output:
        return
    try:
        legacy_path = Path(DEMO_WORKSPACE_REL)
        if not legacy_path.is_dir():
            return
        resolved_legacy = legacy_path.resolve()
        resolved_target = Path(target_path).resolve()
    except OSError:
        return
    if resolved_legacy == resolved_target:
        return
    print(
        f"Note: Demo workspace now lives in '{resolved_target}'. "
        f"Legacy '{resolved_legacy}' was left untouched.",
        file=sys.stderr,
    )


def ensure_demo_workspace(
    base_dir: Path | str | None = None,
) -> tuple[Path, list[str]]:
    """Create the demo workspace if needed and seed sample files when empty.

    Existing user files and subfolders are never overwritten; sample documents
    are generated only when the folder is newly created or contains solely
    repository/session placeholder entries (such as ``.gitkeep``).

    Parameters
    ----------
    base_dir : Path | str | None, optional
        Target demo workspace path (defaults to :func:`get_demo_workspace_dir`).

    Returns
    -------
    tuple[Path, list[str]]
        Resolved demo workspace directory path and list of newly seeded relative
        filenames (empty when existing non-placeholder entries are already present).
    """
    target = (
        get_demo_workspace_dir() if base_dir is None else Path(base_dir)
    ).resolve()
    target.mkdir(parents=True, exist_ok=True)
    meaningful_entries = [
        entry for entry in target.iterdir() if entry.name not in _DEMO_PLACEHOLDER_NAMES
    ]
    if not meaningful_entries:
        seeded = sample_corpus.generate_sample_corpus(str(target), overwrite=False)
        return target, seeded
    return target, []


def activate_demo_starter_packs(
    settings: Any,
    target_dir: Path | str,
    *,
    persist: bool = True,
) -> bool:
    """Activate all built-in starter template packs scoped strictly to ``target_dir``.

    Uses ``resolve_scoped_settings`` and a ``keep_existing`` conflict strategy so
    global ``KEYWORD_RULES``, ``POLICIES``, and ``EXTENSION_CATEGORIES`` remain
    untouched and custom user rules for the demo workspace are never overwritten.

    Parameters
    ----------
    settings : Any
        Active application configuration object supporting folder rule scoping.
    target_dir : Path | str
        Demo workspace directory path to scope the starter packs to.
    persist : bool, optional
        When True (default), save scoped rules to ``settings.json``. When False,
        apply scoped demo starter packs in memory only without modifying disk.

    Returns
    -------
    bool
        ``True`` when folder-scoped starter packs were applied, ``False`` if
        ``settings`` is ``None`` or does not support folder rule scoping.
    """
    if settings is None:
        return False

    from app.core.rule_scopes import ScopedSettingsView, resolve_scoped_settings
    from app.core.rule_templates import (
        BUILTIN_STARTER_TEMPLATES,
        apply_starter_templates,
    )

    scoped_settings = resolve_scoped_settings(
        settings,
        target_dir,
        fallback_to_global=True,
    )
    if not isinstance(scoped_settings, ScopedSettingsView):
        return False

    pack_ids = [pack.id for pack in BUILTIN_STARTER_TEMPLATES]
    if not pack_ids:
        return False

    apply_starter_templates(
        settings,
        pack_ids,
        folder=target_dir,
        stage_disabled=False,
        default_strategy="keep_existing",
        persist=persist,
    )
    return True


def bootstrap_demo_workspace(
    settings: Any,
    base_dir: Path | str | None = None,
    *,
    activate_packs: bool = True,
    save_settings: bool = False,
    persist: bool | None = None,
) -> tuple[Path, list[str]]:
    """Create or reuse the demo workspace and optionally activate scoped starter packs.

    Parameters
    ----------
    settings : Any
        Active application configuration object (may be ``None``).
    base_dir : Path | str | None, optional
        Explicit demo workspace override; defaults to :func:`get_demo_workspace_dir`.
    activate_packs : bool, optional
        When True (default), activate all built-in starter packs scoped to the
        demo workspace with ``keep_existing``.
    save_settings : bool, optional
        When True and persisting, explicitly invoke ``settings._save()`` after
        bootstrapping.
    persist : bool | None, optional
        Controls whether scoped demo rules are persisted to ``settings.json``.
        Defaults to ``True`` when omitted.

    Returns
    -------
    tuple[Path, list[str]]
        Resolved demo workspace directory path and list of newly seeded filenames.
    """
    effective_persist = True if persist is None else bool(persist)
    target_path, seeded_files = ensure_demo_workspace(base_dir)
    if activate_packs and settings is not None:
        activate_demo_starter_packs(
            settings,
            target_path,
            persist=effective_persist,
        )
    if save_settings and effective_persist and settings is not None:
        save_fn = getattr(settings, "_save", None)
        if callable(save_fn):
            save_fn()
    return target_path, seeded_files


def run_demo(
    settings: AppSettings,
    args: argparse.Namespace | None = None,
) -> NoReturn:
    """Seed the app-dir demo workspace, execute an undoable sort, and print results.

    Parameters
    ----------
    settings : AppSettings
        Active application configuration wrapper.
    args : argparse.Namespace | None, optional
        Parsed CLI namespace carrying output flags (``--json``, ``-q``/``--quiet``).
    """
    json_output = bool(getattr(args, "json", False))
    quiet = bool(getattr(args, "quiet", False))
    dry_run = bool(getattr(args, "dry_run", False))

    try:
        target_path, seeded_files = bootstrap_demo_workspace(
            settings,
            persist=not dry_run,
        )
    except (OSError, ValueError) as exc:
        emit_cli_error(
            f"Error preparing demo workspace: {exc}",
            json_mode=json_output,
            exit_code=1,
        )

    warn_if_legacy_demo_workspace(
        target_path,
        quiet=quiet,
        json_output=json_output,
    )

    if not json_output and not quiet and seeded_files:
        print(
            f"Seeded {len(seeded_files)} sample file(s) in '{target_path}'.",
            file=sys.stderr,
        )

    session: AppSession | None = None
    try:
        session = AppSession(settings, base_dir=str(target_path))
        pipeline = SortPipeline(session)
        plan = pipeline.plan()
        serializable_plan = _make_json_serializable(plan)

        if dry_run:
            result: dict[str, Any] = {
                "status": "success",
                "dry_run": True,
                "target_directory": str(target_path),
                "destination_directory": str(target_path),
                "seeded_files": seeded_files,
                "plan": serializable_plan,
            }
            if json_output:
                sys.stdout.write(json.dumps(result, indent=2) + "\n")
                sys.stdout.flush()
            else:
                lines, _n_files, _n_folders = format_plan_tree(serializable_plan)
                if lines:
                    print("\n".join(lines))
                elif not quiet:
                    print(f"Nothing to sort in '{target_path}'.", file=sys.stderr)
            sys.exit(EXIT_SUCCESS)

        outcome = pipeline.execute(plan, ambiguous_routing_policy="move_to_folder")
        moved_count = len(outcome.moved) + len(outcome.quarantined)
        staged_count = len(outcome.staged)
        trashed_count = len(outcome.trashed)
        reversible_count = moved_count + staged_count
        succeeded_count = moved_count + staged_count + trashed_count
        failed_entries = [
            {"source": source, "reason": reason} for source, reason in outcome.failed
        ]
        session_id = getattr(outcome, "session_id", None) or (
            (outcome.summary or {}).get("session_id")
            if isinstance(outcome.summary, dict)
            else None
        )
        batch_outcome = resolve_batch_outcome(
            succeeded_count=succeeded_count,
            failed_count=len(failed_entries),
        )
        recovery_hint = build_ledger_retry_hint(session_id) if failed_entries else None

        result = {
            "status": batch_outcome.status,
            "dry_run": False,
            "target_directory": str(target_path),
            "destination_directory": str(target_path),
            "seeded_files": seeded_files,
            "session_id": outcome.session_id,
            "moved_count": moved_count,
            "staged_count": staged_count,
            "trashed_count": trashed_count,
            "plan": serializable_plan,
            "summary": outcome.summary,
        }
        if failed_entries:
            result["failed_count"] = len(failed_entries)
            result["failed"] = failed_entries
            result["recovery_hint"] = recovery_hint

        if json_output:
            sys.stdout.write(json.dumps(result, indent=2) + "\n")
            sys.stdout.flush()
        else:
            lines, _n_files, n_folders = format_plan_tree(serializable_plan)
            if lines:
                if not quiet:
                    print(
                        f"Moved {moved_count} file(s) into {n_folders} folder(s) in '{target_path}':",
                        file=sys.stderr,
                    )
                print("\n".join(lines))
            elif (
                moved_count == 0
                and staged_count == 0
                and trashed_count == 0
                and not failed_entries
            ):
                print(f"Nothing to sort in '{target_path}'.", file=sys.stderr)
            if not quiet:
                print(outcome.describe(), file=sys.stderr)
            for source, reason in outcome.failed:
                print(f"  Failed: {source}: {reason}", file=sys.stderr)
            if not quiet:
                if failed_entries and recovery_hint:
                    print(f"Hint: {recovery_hint}", file=sys.stderr)
                if reversible_count > 0 and outcome.session_id:
                    print(
                        "To undo this sort, run: sortify undo --latest",
                        file=sys.stderr,
                    )
        sys.exit(batch_outcome.exit_code)
    except (OSError, RuntimeError, ValueError) as exc:
        emit_cli_error(
            f"Error during demo execution: {exc}",
            json_mode=json_output,
            exit_code=1,
        )
    finally:
        if session is not None:
            session.close()
