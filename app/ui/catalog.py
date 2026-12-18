"""Standalone Component Catalog and Accessibility Gate Module for Textual TUI.

Provides a registry of active Textual screens and modals, and CLI entry points
for inspecting components and running automated accessibility audits via
`inspect_tui_component`.
"""

import argparse
import asyncio
import contextlib
import multiprocessing
import os
import sys
import tempfile
from collections.abc import Generator
from concurrent.futures import ProcessPoolExecutor
from typing import Any

import keyring
import keyring.core
from keyring.backend import KeyringBackend
from keyring.backends.fail import Keyring as FailKeyring

from app.config import AppSettings
from app.plugins.clinical_compliance.tui_views import CROForensicModal
from app.ui.a11y import A11yViolation, inspect_tui_component
from app.ui.modals.command_palette import CommandPaletteModal
from app.ui.modals.daemon import DaemonWatchManagerModal
from app.ui.modals.drop_zone import DropPlanConfirmModal, DropZoneModal
from app.ui.modals.edit import (
    DirectorySelectModal,
    DuplicateReviewModal,
    FilteredExecutionConfirmModal,
    InteractiveCollisionResolverModal,
    ManualPathFallbackModal,
    NewFolderModal,
    ReassignModal,
    RenameModal,
)
from app.ui.modals.help import ShortcutCheatSheetModal, TroubleshootingHelpModal
from app.ui.modals.models import ModelManagerModal
from app.ui.modals.profile import ProfileSwitcherModal
from app.ui.modals.quarantine import (
    QuarantineReleaseConfirmModal,
    QuarantineVaultModal,
)
from app.ui.modals.reports import (
    AuditReportModal,
    ExportReportModal,
    ExtractionPreviewModal,
)
from app.ui.modals.review_queue import ReviewQueueModal
from app.ui.modals.rules import (
    ActiveRuleManagerModal,
    ExportRulesModal,
    RuleImportModal,
    TemplateGalleryModal,
)
from app.ui.modals.sample_playground import SamplePlaygroundModal
from app.ui.modals.session import (
    HistoryModal,
    MultiSessionRecoveryModal,
    RollbackConfirmModal,
    RollbackErrorModal,
    SessionRecoveryModal,
)
from app.ui.modals.settings import (
    ConsentRevocationModal,
    ScrubArtifactsModal,
    SettingsModal,
    UnsavedSettingsModal,
)
from app.ui.modals.unsaved import UnsavedChangesModal
from app.ui.modals.wizard import WizardModal
from app.ui.tui import AutoSorterTUI

_DEFAULT_INSPECT_TUI_COMPONENT = inspect_tui_component
_MAX_AUDIT_WORKERS = 6


def _build_default_settings() -> AppSettings:
    """Instantiate AppSettings for catalog preview/audits."""
    settings = AppSettings()
    with contextlib.suppress(Exception):
        settings.AI_CONSENT_GRANTED = True
    return settings


# Registry mapping component IDs to metadata and factory functions.
CATALOG_REGISTRY: list[dict[str, Any]] = [
    {
        "id": "autosorter_tui",
        "name": "AutoSorter TUI Main App Screen",
        "category": "screen",
        "description": "Main dual-pane interactive tree and metadata panel application screen.",
        "factory": lambda settings=None: AutoSorterTUI(
            settings=settings or _build_default_settings()
        ),
    },
    {
        "id": "rename_modal",
        "name": "Rename Modal",
        "category": "modal",
        "description": "Modal dialog for renaming files and directories with pattern tokens.",
        "factory": lambda settings=None: RenameModal(
            title="Rename Test", current_name="sample_file", extension=".txt"
        ),
    },
    {
        "id": "new_folder_modal",
        "name": "New Folder Modal",
        "category": "modal",
        "description": "Modal dialog for creating new subfolders.",
        "factory": lambda settings=None: NewFolderModal(),
    },
    {
        "id": "reassign_modal",
        "name": "Reassign Category Modal",
        "category": "modal",
        "description": "Modal dialog for reassigning items to target categories.",
        "factory": lambda settings=None: ReassignModal(
            existing_folders=["/documents/work", "/documents/personal"]
        ),
    },
    {
        "id": "directory_select_modal",
        "name": "Directory Selection Modal",
        "category": "modal",
        "description": "Modal dialog for browsing and selecting workspace directories.",
        "factory": lambda settings=None: DirectorySelectModal(),
    },
    {
        "id": "profile_switcher_modal",
        "name": "Profile Switcher Modal",
        "category": "modal",
        "description": "Modal dialog for switching between or creating named configuration profiles.",
        "factory": lambda settings=None: ProfileSwitcherModal(
            current_settings=settings or _build_default_settings()
        ),
    },
    {
        "id": "manual_path_fallback_modal",
        "name": "Manual Path Fallback Modal",
        "category": "modal",
        "description": "Fallback modal dialog for entering folder paths manually when path picker is unavailable.",
        "factory": lambda settings=None: ManualPathFallbackModal(
            current_dir="/app", reason="Native dialog unavailable"
        ),
    },
    {
        "id": "duplicate_review_modal",
        "name": "Duplicate Review Modal",
        "category": "modal",
        "description": "Modal dialog for reviewing exact byte-verified duplicate file clusters and staging or trashing redundant copies.",
        "factory": lambda settings=None: DuplicateReviewModal(
            duplicate_groups=[
                {
                    "group_id": "dup_1",
                    "group_kind": "duplicate",
                    "target_filename": "memo_0001.pdf",
                    "target_dir": "/workspace/Finance",
                    "byte_size": 248320,
                    "sha256": "e3b0c44298fc1c149afbf4c8996fb924",
                    "detect_original_by": "first_seen",
                    "default_action": "stage",
                    "items": [
                        {
                            "node_key": "memo_0001.pdf",
                            "source_path": "/workspace/Downloads/memo_0001.pdf",
                            "relative_source": "Downloads/memo_0001.pdf",
                            "is_primary": True,
                            "byte_size": 248320,
                        },
                        {
                            "node_key": "memo_0001 (1).pdf",
                            "source_path": "/workspace/Downloads/memo_0001 (1).pdf",
                            "relative_source": "Downloads/memo_0001 (1).pdf",
                            "is_primary": False,
                            "byte_size": 248320,
                        },
                    ],
                }
            ]
        ),
    },
    {
        "id": "collision_resolver_modal",
        "name": "Interactive Collision Resolver Modal",
        "category": "modal",
        "description": "Modal dialog for resolving destination filename collisions between distinct files.",
        "factory": lambda settings=None: InteractiveCollisionResolverModal(
            collision_groups=[
                {
                    "group_id": "group_1",
                    "group_kind": "collision",
                    "target_filename": "quarterly_summary.pdf",
                    "target_dir": "/workspace/Reports",
                    "default_action": "rename",
                    "items": [
                        {
                            "node_key": "scan_001.pdf",
                            "source_path": "/workspace/Inbox/scan_001.pdf",
                            "relative_source": "Inbox/scan_001.pdf",
                        },
                        {
                            "node_key": "scan_002.pdf",
                            "source_path": "/workspace/Inbox/scan_002.pdf",
                            "relative_source": "Inbox/scan_002.pdf",
                        },
                    ],
                }
            ]
        ),
    },
    {
        "id": "filtered_execution_confirm_modal",
        "name": "Filtered Execution Confirmation Modal",
        "category": "modal",
        "description": "Confirmation modal when executing sorting plan while search filter hides included files.",
        "factory": lambda settings=None: FilteredExecutionConfirmModal(
            filter_query="route:fallback | status:collision",
            visible_included_count=3,
            hidden_included_count=4,
            total_included_count=7,
            hidden_folders=["Receipts", "Expenses-8000", "Images"],
        ),
    },
    {
        "id": "shortcut_cheatsheet_modal",
        "name": "Shortcut Cheat Sheet Modal",
        "category": "modal",
        "description": "Modal cheat sheet displaying keyboard shortcut bindings.",
        "factory": lambda settings=None: ShortcutCheatSheetModal(),
    },
    {
        "id": "troubleshooting_help_modal",
        "name": "Troubleshooting Help Modal",
        "category": "modal",
        "description": "Offline troubleshooting guide viewer modal dialog.",
        "factory": lambda settings=None: TroubleshootingHelpModal(
            anchor="session-recovery"
        ),
    },
    {
        "id": "model_manager_modal",
        "name": "Model Manager Modal",
        "category": "modal",
        "description": "Modal dialog for downloading and managing machine learning model assets.",
        "factory": lambda settings=None: ModelManagerModal(
            settings=settings or _build_default_settings()
        ),
    },
    {
        "id": "quarantine_vault_modal",
        "name": "Quarantine Vault Modal",
        "category": "modal",
        "description": "Modal vault manager for viewing and restoring quarantined files.",
        "factory": lambda settings=None: QuarantineVaultModal(),
    },
    {
        "id": "review_queue_modal",
        "name": "Review Queue Modal",
        "category": "modal",
        "description": "Modal dialog for inspecting, approving, or dismissing held ambiguous files.",
        "factory": lambda settings=None: ReviewQueueModal(),
    },
    {
        "id": "quarantine_release_confirm_modal",
        "name": "Quarantine Release Confirmation Modal",
        "category": "modal",
        "description": "Confirmation dialog for releasing quarantined files to their original workspaces or a custom folder.",
        "factory": lambda settings=None: QuarantineReleaseConfirmModal(
            target_records=[
                {
                    "job_id": "qjob_sample_1",
                    "original_filepath": "nested/sub/client_contract.txt",
                    "base_dir": "/workspace/workspace_a",
                },
                {
                    "job_id": "qjob_sample_2",
                    "original_filepath": "reports/q4_summary.pdf",
                    "base_dir": "/workspace/workspace_b",
                },
            ],
            fallback_base_dir="/workspace/workspace_a",
        ),
    },
    {
        "id": "extraction_preview_modal",
        "name": "Extraction Preview Modal",
        "category": "modal",
        "description": "Modal dialog for previewing extracted text and adjusting OCR density thresholds.",
        "factory": lambda settings=None: ExtractionPreviewModal(
            file_path="/tmp/sample.pdf", settings=settings or _build_default_settings()
        ),
    },
    {
        "id": "export_report_modal",
        "name": "Export Report Modal",
        "category": "modal",
        "description": "Modal dialog for selecting export format and destination for simulation reports.",
        "factory": lambda settings=None: ExportReportModal(),
    },
    {
        "id": "audit_report_modal",
        "name": "Audit Report Modal",
        "category": "modal",
        "description": "Modal dialog displaying full verification and compliance audit summaries.",
        "factory": lambda settings=None: AuditReportModal(report_data={}),
    },
    {
        "id": "template_gallery_modal",
        "name": "Template Gallery Modal",
        "category": "modal",
        "description": "Modal gallery for selecting pre-packaged organization rule templates.",
        "factory": lambda settings=None: TemplateGalleryModal(
            settings=settings or _build_default_settings()
        ),
    },
    {
        "id": "active_rule_manager_modal",
        "name": "Active Rule Manager Modal",
        "category": "modal",
        "description": "Modal dialog for inspecting, editing, toggling, and managing active rules and policies.",
        "factory": lambda settings=None: ActiveRuleManagerModal(
            settings=settings or _build_default_settings()
        ),
    },
    {
        "id": "export_rules_modal",
        "name": "Export Rules Modal",
        "category": "modal",
        "description": "Modal dialog for exporting active rules to Sortify JSON, Hazel, or DropIt formats.",
        "factory": lambda settings=None: ExportRulesModal(
            settings=settings or _build_default_settings()
        ),
    },
    {
        "id": "rule_import_modal",
        "name": "Rule Import Modal",
        "category": "modal",
        "description": "Modal dialog for importing external YAML rule definitions.",
        "factory": lambda settings=None: RuleImportModal(
            settings=settings or _build_default_settings()
        ),
    },
    {
        "id": "drop_plan_confirm_modal",
        "name": "Drop Plan Confirmation Modal",
        "category": "modal",
        "description": "Modal dialog confirming drop zone action execution.",
        "factory": lambda settings=None: DropPlanConfirmModal(
            summary="Proposed drop action for 3 items",
            plan_lines=["/tmp/a.pdf -> /sorted/a.pdf"],
        ),
    },
    {
        "id": "daemon_watch_manager_modal",
        "name": "Daemon Watch Manager Modal",
        "category": "modal",
        "description": "Modal dialog for adding, starting, pausing, resuming, stopping, and configuring background folder watchers.",
        "factory": lambda settings=None: DaemonWatchManagerModal(
            settings=settings or _build_default_settings()
        ),
    },
    {
        "id": "drop_zone_modal",
        "name": "Drop Zone Modal",
        "category": "modal",
        "description": "Modal dialog for staging drag-and-dropped or pasted file paths.",
        "factory": lambda settings=None: DropZoneModal(
            settings=settings or _build_default_settings()
        ),
    },
    {
        "id": "session_recovery_modal",
        "name": "Session Recovery Modal",
        "category": "modal",
        "description": "Modal dialog prompting for recovery or rollback of interrupted sorting sessions.",
        "factory": lambda settings=None: SessionRecoveryModal(
            {"session_id": "session_001", "base_dir": "/app", "status": "failed"}
        ),
    },
    {
        "id": "multi_session_recovery_modal",
        "name": "Multi-Session Recovery Modal",
        "category": "modal",
        "description": "Modal dialog prompting for recovery, rollback, or cleanup across multiple interrupted sorting sessions.",
        "factory": lambda settings=None: MultiSessionRecoveryModal(
            [
                {
                    "session_id": "session_001",
                    "base_dir": "/app",
                    "status": "failed",
                    "step_count": 5,
                },
                {
                    "session_id": "session_002",
                    "base_dir": "/app/docs",
                    "status": "uncommitted",
                    "step_count": 12,
                },
            ],
            settings=settings,
        ),
    },
    {
        "id": "rollback_confirm_modal",
        "name": "Rollback Confirmation Modal",
        "category": "modal",
        "description": "Modal dialog asking confirmation before rolling back file moves.",
        "factory": lambda settings=None: RollbackConfirmModal(
            {"session_id": "session_001", "items": []}
        ),
    },
    {
        "id": "rollback_error_modal",
        "name": "Rollback Error Modal",
        "category": "modal",
        "description": "Modal error dialog displaying rollback execution failures.",
        "factory": lambda settings=None: RollbackErrorModal(),
    },
    {
        "id": "history_modal",
        "name": "History Modal",
        "category": "modal",
        "description": "Modal dialog displaying past sorting operations and rollback entry points.",
        "factory": lambda settings=None: HistoryModal(),
    },
    {
        "id": "scrub_artifacts_modal",
        "name": "Scrub Artifacts Modal",
        "category": "modal",
        "description": "Modal dialog asking confirmation for scrubbing cached embeddings and vector indexes.",
        "factory": lambda settings=None: ScrubArtifactsModal(
            vector_count=100, cache_size_mb=12.5
        ),
    },
    {
        "id": "consent_revocation_modal",
        "name": "Consent Revocation Modal",
        "category": "modal",
        "description": "Modal dialog asking confirmation for revoking AI processing consent.",
        "factory": lambda settings=None: ConsentRevocationModal(
            vector_count=100, cache_size_mb=12.5
        ),
    },
    {
        "id": "unsaved_changes_modal",
        "name": "Unsaved Changes Modal",
        "category": "modal",
        "description": "Shared modal dialog asking confirmation before discarding unsaved editor changes.",
        "factory": lambda settings=None: UnsavedChangesModal(),
    },
    {
        "id": "unsaved_settings_modal",
        "name": "Unsaved Settings Modal",
        "category": "modal",
        "description": "Modal dialog asking confirmation before discarding unsaved settings edits.",
        "factory": lambda settings=None: UnsavedSettingsModal(),
    },
    {
        "id": "settings_modal",
        "name": "Settings Modal",
        "category": "modal",
        "description": "Modal dialog for editing application configurations and AI consent options.",
        "factory": lambda settings=None: SettingsModal(
            settings=settings or _build_default_settings()
        ),
    },
    {
        "id": "wizard_modal",
        "name": "Setup Wizard Modal",
        "category": "modal",
        "description": "Modal onboarding wizard for configuring initial preferences.",
        "factory": lambda settings=None: WizardModal(
            settings=settings or _build_default_settings()
        ),
    },
    {
        "id": "command_palette_modal",
        "name": "Command Palette Modal",
        "category": "modal",
        "description": "Modal dialog presenting searchable command palette overlay and keybindings.",
        "factory": lambda settings=None: CommandPaletteModal(),
    },
    {
        "id": "sample_playground_modal",
        "name": "Sample Playground Modal",
        "category": "modal",
        "description": "Modal dialog for interactive onboarding sample playground with live rule simulation.",
        "factory": lambda settings=None: SamplePlaygroundModal(
            settings=settings or _build_default_settings()
        ),
    },
    {
        "id": "cro_forensic_modal",
        "name": "CRO Forensic Modal",
        "category": "modal",
        "description": "Modal dialog for running CRO multi-study forensic ingestion worker.",
        "factory": lambda settings=None: CROForensicModal(
            settings=settings or _build_default_settings()
        ),
    },
]


def get_catalog_registry() -> list[dict[str, Any]]:
    """Return list of registered catalog component definitions."""
    return CATALOG_REGISTRY


async def _audit_components_sequential_with_indices_async(
    indexed_components: list[tuple[int, dict[str, Any]]], settings: AppSettings
) -> list[tuple[int, list[A11yViolation]]]:
    """Run accessibility scans sequentially inside a headless Textual test pilot."""
    results: list[tuple[int, list[A11yViolation]]] = []

    app = AutoSorterTUI(settings=settings)
    async with app.run_test() as pilot:
        for idx, comp_def in indexed_components:
            comp_id = comp_def["id"]
            factory = comp_def["factory"]

            if comp_id == "autosorter_tui":
                violations = inspect_tui_component(app)
                results.append((idx, violations))
            else:
                comp_instance = factory(settings=settings)
                app.push_screen(comp_instance)
                await pilot.pause(0.02)
                violations = inspect_tui_component(comp_instance)
                results.append((idx, violations))
                with contextlib.suppress(Exception):
                    app.pop_screen()

    return results


def _audit_component_shard(
    indexed_component_ids: list[tuple[int, str]],
    settings_filepath: str | None,
    ai_consent_granted: bool,
) -> list[tuple[int, list[A11yViolation]]]:
    """Top-level picklable worker that audits a shard of catalog components."""
    with (
        _headless_keyring_guard(),
        tempfile.TemporaryDirectory(prefix="sortify_catalog_audit_") as worker_app_dir,
    ):
        prev_app_dir = os.environ.get("AUTOSORTER_APP_DIR")
        os.environ["AUTOSORTER_APP_DIR"] = worker_app_dir
        try:
            settings_obj = (
                AppSettings(filepath=settings_filepath)
                if settings_filepath
                else AppSettings()
            )
            with contextlib.suppress(Exception):
                settings_obj.AI_CONSENT_GRANTED = ai_consent_granted
            registry_by_id = {c["id"]: c for c in CATALOG_REGISTRY}
            indexed_components = [
                (idx, registry_by_id[comp_id]) for idx, comp_id in indexed_component_ids
            ]
            return asyncio.run(
                _audit_components_sequential_with_indices_async(
                    indexed_components, settings_obj
                )
            )
        finally:
            if prev_app_dir is None:
                os.environ.pop("AUTOSORTER_APP_DIR", None)
            else:
                os.environ["AUTOSORTER_APP_DIR"] = prev_app_dir


def _can_parallelize_audit(target_components: list[dict[str, Any]]) -> bool:
    """Return True when target_components can safely run in ProcessPoolExecutor workers."""
    if len(target_components) <= 1:
        return False
    if inspect_tui_component is not _DEFAULT_INSPECT_TUI_COMPONENT:
        return False
    registry_by_id = {c["id"]: c for c in CATALOG_REGISTRY}
    return all(
        registry_by_id.get(comp_def.get("id")) is comp_def
        for comp_def in target_components
    )


async def _audit_components_async(
    target_components: list[dict[str, Any]], settings: AppSettings
) -> tuple[int, list[A11yViolation]]:
    """Run accessibility scans against target components, sharded across worker processes."""
    if not target_components:
        return 0, []

    worker_count = min(os.cpu_count() or 1, _MAX_AUDIT_WORKERS, len(target_components))
    if worker_count > 1 and _can_parallelize_audit(target_components):
        indexed_ids = [
            (idx, comp_def["id"]) for idx, comp_def in enumerate(target_components)
        ]
        shards = [
            shard
            for shard in (indexed_ids[i::worker_count] for i in range(worker_count))
            if shard
        ]
        raw_filepath = getattr(settings, "filepath", None)
        settings_filepath = str(raw_filepath) if raw_filepath else None
        ai_consent_granted = bool(getattr(settings, "AI_CONSENT_GRANTED", True))
        try:
            loop = asyncio.get_running_loop()
            mp_ctx = multiprocessing.get_context("spawn")
            with ProcessPoolExecutor(
                max_workers=len(shards), mp_context=mp_ctx
            ) as executor:
                shard_results = await asyncio.gather(
                    *(
                        loop.run_in_executor(
                            executor,
                            _audit_component_shard,
                            shard,
                            settings_filepath,
                            ai_consent_granted,
                        )
                        for shard in shards
                    )
                )
        except (OSError, PermissionError):
            shard_results = None

        if shard_results is not None:
            ordered_results: list[tuple[int, list[A11yViolation]]] = []
            for shard_out in shard_results:
                ordered_results.extend(shard_out)
            ordered_results.sort(key=lambda item: item[0])
            all_violations: list[A11yViolation] = []
            for _, violations in ordered_results:
                all_violations.extend(violations)
            return len(ordered_results), all_violations

    indexed_components = list(enumerate(target_components))
    seq_results = await _audit_components_sequential_with_indices_async(
        indexed_components, settings
    )
    all_violations = []
    for _, violations in seq_results:
        all_violations.extend(violations)
    return len(seq_results), all_violations


DEFAULT_HEADLESS_KEYRING_BACKEND = "keyring.backends.fail.Keyring"


@contextlib.contextmanager
def _headless_keyring_guard() -> Generator[None, None, None]:
    """Default ``PYTHON_KEYRING_BACKEND`` to ``fail.Keyring`` for headless audits."""
    prev_env = os.environ.get("PYTHON_KEYRING_BACKEND")
    has_explicit_env = bool(prev_env and prev_env.strip())
    prev_backend = getattr(keyring.core, "_keyring_backend", None)
    overrode_env = False
    overrode_backend = False

    if not has_explicit_env:
        os.environ["PYTHON_KEYRING_BACKEND"] = DEFAULT_HEADLESS_KEYRING_BACKEND
        overrode_env = True
        if isinstance(prev_backend, KeyringBackend) and not isinstance(
            prev_backend, FailKeyring
        ):
            keyring.set_keyring(FailKeyring())
            overrode_backend = True

    try:
        yield
    finally:
        if overrode_env:
            if prev_env is None:
                os.environ.pop("PYTHON_KEYRING_BACKEND", None)
            else:
                os.environ["PYTHON_KEYRING_BACKEND"] = prev_env
        if overrode_backend and isinstance(prev_backend, KeyringBackend):
            keyring.set_keyring(prev_backend)
        elif overrode_env and prev_backend is None:
            setattr(keyring.core, "_keyring_backend", None)


def run_catalog_audit(
    component_id: str | None = None, settings: AppSettings | None = None
) -> tuple[int, list[A11yViolation]]:
    """Execute headless accessibility audit against all or specified component(s)."""
    with _headless_keyring_guard():
        settings_obj = settings or _build_default_settings()
        registry = get_catalog_registry()

        if component_id:
            norm_id = component_id.strip().lower()
            filtered = [
                c
                for c in registry
                if c["id"].lower() == norm_id or c["name"].lower() == norm_id
            ]
            if not filtered:
                raise ValueError(f"Unknown component identifier: '{component_id}'")
            target_components = filtered
        else:
            target_components = registry

        return asyncio.run(_audit_components_async(target_components, settings_obj))


def main(argv: list[str] | None = None) -> int:
    """CLI launcher and accessibility gate handler for Component Catalog."""
    parser = argparse.ArgumentParser(
        description="Standalone Textual TUI Component Catalog & Accessibility Gate"
    )
    parser.add_argument(
        "--audit-only",
        action="store_true",
        help="Execute headless accessibility scans against registered TUI components and exit",
    )
    parser.add_argument(
        "--component",
        type=str,
        default=None,
        help="Target component ID or name to inspect or audit",
    )
    parser.add_argument(
        "--list",
        action="store_true",
        help="List all registered catalog components and exit",
    )

    args = parser.parse_args(argv)

    if args.list:
        print("=== Registered Textual TUI Component Catalog ===")
        print(f"{'ID':<30} | {'Type':<8} | {'Name':<35}")
        print("-" * 80)
        for comp in CATALOG_REGISTRY:
            print(f"{comp['id']:<30} | {comp['category']:<8} | {comp['name']:<35}")
        print(f"\nTotal components registered: {len(CATALOG_REGISTRY)}")
        return 0

    if args.audit_only:
        print("Starting headless Textual TUI accessibility audit...")
        with _headless_keyring_guard():
            try:
                total_scans, violations = run_catalog_audit(component_id=args.component)
            except ValueError as err:
                print(f"Error: {err}", file=sys.stderr)
                return 1
            except Exception as err:  # noqa: BLE001
                print(f"Audit execution error: {err}", file=sys.stderr)
                return 1

        if violations:
            print(
                f"\nFAILED: Found {len(violations)} accessibility violation(s) across {total_scans} scanned component(s).",
                file=sys.stderr,
            )
            for v in violations:
                print(
                    f"  [{v.rule_id}] Component '{v.component_id}': {v.message} (locator: {v.locator})",
                    file=sys.stderr,
                )
            return 1
        else:
            print(
                f"\nSUCCESS: All {total_scans} TUI component accessibility scan(s) passed with 0 violations."
            )
            return 0

    # Interactive launch mode
    settings = _build_default_settings()
    if args.component:
        norm_id = args.component.strip().lower()
        matched = [
            c
            for c in CATALOG_REGISTRY
            if c["id"].lower() == norm_id or c["name"].lower() == norm_id
        ]
        if not matched:
            print(
                f"Error: Unknown component identifier: '{args.component}'",
                file=sys.stderr,
            )
            return 1
        comp_def = matched[0]
        comp_instance = comp_def["factory"](settings=settings)
        if comp_def["id"] == "autosorter_tui":
            comp_instance.run()
        else:
            app = AutoSorterTUI(settings=settings)

            def _on_mount() -> None:
                app.push_screen(comp_instance)

            app.on_mount = _on_mount
            app.run()
        return 0

    app = AutoSorterTUI(settings=settings)
    app.run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
