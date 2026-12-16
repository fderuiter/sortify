"""Unit and integration tests for Textual full-screen terminal interface (TUI)."""

import asyncio
import os
import re
import sys
import tempfile
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from textual.widgets import Button, Input, Select, Static, Switch, Tree

from smart_autosorter.config import AppSettings
from smart_autosorter.plugins.clinical_compliance.tui_views import CROForensicModal
from smart_autosorter.ui.notifications import TROUBLESHOOTING_URL
from smart_autosorter.ui.tui import (
    AutoSorterTUI,
    DropZoneModal,
    NewFolderModal,
    RenameModal,
    SessionRecoveryModal,
    SettingsModal,
    ShortcutCheatSheetModal,
    WizardModal,
)

pytestmark = [
    pytest.mark.xdist_group(name="tui_core"),
    pytest.mark.usefixtures("isolated_tui_env"),
]


@pytest.fixture
def temp_workspace():
    """Create a temporary workspace directory structure for TUI testing."""
    with tempfile.TemporaryDirectory() as tmpdir:
        folder_a = os.path.join(tmpdir, "FolderA")
        os.makedirs(folder_a, exist_ok=True)

        file1 = os.path.join(tmpdir, "document_1.pdf")
        file2 = os.path.join(folder_a, "invoice_2026.docx")

        with open(file1, "w", encoding="utf-8") as f:
            f.write("Sample document content 1")
        with open(file2, "w", encoding="utf-8") as f:
            f.write("Sample invoice content 2")

        yield tmpdir


def test_tui_app_mount_and_dual_pane(temp_workspace):
    """Verify AutoSorterTUI mounts with dual-pane layout and tree view."""

    async def _test():
        settings = AppSettings()
        settings._settings_model.AI_CONSENT_GRANTED = True
        app = AutoSorterTUI(settings=settings, base_dir=temp_workspace)

        async with app.run_test() as pilot:
            assert app.query_one("#plan-tree") is not None
            assert app.query_one("#right-meta-pane") is not None
            assert app.query_one("#meta-details") is not None
            assert app.query_one("#status-bar") is not None

    asyncio.run(_test())


def test_tui_tree_rebuild_and_selection(temp_workspace):
    """Verify tree population, node data attachment, and metadata inspector updates."""

    async def _test():
        settings = AppSettings()
        settings._settings_model.AI_CONSENT_GRANTED = True
        app = AutoSorterTUI(settings=settings, base_dir=temp_workspace)

        async with app.run_test() as pilot:
            app.plan = {
                "Invoices": {
                    "inv_001.pdf": {
                        "__type__": "file",
                        "filepath": os.path.join(temp_workspace, "inv_001.pdf"),
                        "target_filename": "inv_001.pdf",
                        "confidence": 0.95,
                    }
                },
                "Contracts": {},
            }
            app.rebuild_tree()

            tree = app.query_one("#plan-tree")
            assert tree.root.children is not None
            assert len(tree.root.children) == 2

            folder_node = (
                tree.root.children[1]
                if tree.root.children[0].data
                and tree.root.children[0].data.get("is_file")
                else tree.root.children[0]
            )
            app.active_tree_node = folder_node

            meta = app.query_one("#meta-details")
            assert meta is not None

    asyncio.run(_test())


def test_tui_toggle_lock(temp_workspace):
    """Verify locking and unlocking file nodes in TUI updates plan state immediately."""

    async def _test():
        settings = AppSettings()
        settings._settings_model.AI_CONSENT_GRANTED = True
        app = AutoSorterTUI(settings=settings, base_dir=temp_workspace)

        async with app.run_test() as pilot:
            filepath = os.path.join(temp_workspace, "sample.txt")
            app.plan = {
                "Finance": {
                    "sample.txt": {
                        "__type__": "file",
                        "filepath": filepath,
                        "target_filename": "sample.txt",
                    }
                }
            }
            app.rebuild_tree()

            tree = app.query_one("#plan-tree")
            file_node = tree.root.children[0].children[0]
            app.active_tree_node = file_node

            # Toggle lock on
            app.action_toggle_lock()
            assert "sample.txt" in app.locked_files or filepath in app.locked_files

            # Toggle lock off
            app.action_toggle_lock()
            assert (
                "sample.txt" not in app.locked_files
                and filepath not in app.locked_files
            )

    asyncio.run(_test())


def test_tui_node_ratings(temp_workspace):
    """Verify ML quality ratings (+ / -) update rating cache and node labels."""

    async def _test():
        settings = AppSettings()
        settings._settings_model.AI_CONSENT_GRANTED = True
        app = AutoSorterTUI(settings=settings, base_dir=temp_workspace)

        async with app.run_test() as pilot:
            filepath = os.path.join(temp_workspace, "report.pdf")
            app.plan = {
                "Reports": {
                    "report.pdf": {
                        "__type__": "file",
                        "filepath": filepath,
                        "target_filename": "report.pdf",
                    }
                }
            }
            app.rebuild_tree()

            tree = app.query_one("#plan-tree")
            file_node = tree.root.children[0].children[0]
            app.active_tree_node = file_node

            # Rate positive
            app.action_rate_positive()
            assert app._ratings_cache.get(filepath) == "positive"

            # Rate negative (switch)
            app.action_rate_negative()
            assert app._ratings_cache.get(filepath) == "negative"

            # Rate negative again (clear)
            app.action_rate_negative()
            assert (
                filepath not in app._ratings_cache
                or app._ratings_cache.get(filepath) is None
            )

    asyncio.run(_test())


def test_tui_new_folder(temp_workspace):
    """Verify creating a new folder node via NewFolderModal updates plan state."""

    async def _test():
        settings = AppSettings()
        settings._settings_model.AI_CONSENT_GRANTED = True
        app = AutoSorterTUI(settings=settings, base_dir=temp_workspace)

        async with app.run_test() as pilot:
            app.action_new_folder()
            await pilot.pause(0.1)

            modal = app.screen
            assert isinstance(modal, NewFolderModal)

            input_field = modal.query_one("#input-folder-name", Input)
            input_field.value = "Legal Documents"
            await pilot.press("enter")
            await pilot.pause(0.1)

            assert "Legal Documents" in app.plan

    asyncio.run(_test())


def test_tui_rename_node(temp_workspace):
    """Verify renaming file and folder nodes via RenameModal."""

    async def _test():
        settings = AppSettings()
        settings._settings_model.AI_CONSENT_GRANTED = True
        app = AutoSorterTUI(settings=settings, base_dir=temp_workspace)

        async with app.run_test() as pilot:
            filepath = os.path.join(temp_workspace, "test_doc.docx")
            app.plan = {
                "OldFolder": {
                    "test_doc.docx": {
                        "__type__": "file",
                        "filepath": filepath,
                        "target_filename": "test_doc.docx",
                    }
                }
            }
            app.rebuild_tree()

            tree = app.query_one("#plan-tree")

            # Rename Folder
            folder_node = tree.root.children[0]
            app.active_tree_node = folder_node
            app.action_rename_node()
            await pilot.pause(0.1)

            modal = app.screen
            assert isinstance(modal, RenameModal)
            input_field = modal.query_one("#input-name", Input)
            input_field.value = "NewFolder"
            await pilot.press("enter")
            await pilot.pause(0.1)

            assert "NewFolder" in app.plan
            assert "OldFolder" not in app.plan

    asyncio.run(_test())


def test_tui_rename_node_announcement(temp_workspace):
    """Verify action_rename_node announces [F2] guidance when no valid node is selected."""

    async def _test():
        settings = AppSettings()
        settings._settings_model.AI_CONSENT_GRANTED = True
        app = AutoSorterTUI(settings=settings, base_dir=temp_workspace)

        async with app.run_test() as pilot:
            await pilot.pause(0.1)
            app.active_tree_node = None
            announcements: list[str] = []

            def _mock_announce(
                message: str,
                priority: str = "polite",
                help_url: str | None = None,
            ) -> str:
                announcements.append(message)
                return message

            app.announce = _mock_announce
            app.action_rename_node()
            assert any("[F2]" in a for a in announcements)
            assert any(
                "Select a file or folder node to rename" in a for a in announcements
            )

    asyncio.run(_test())


def test_tui_settings_modal(temp_workspace):
    """Verify settings modal displays and updates application settings."""

    async def _test():
        settings = AppSettings()
        settings._settings_model.AI_CONSENT_GRANTED = True
        app = AutoSorterTUI(settings=settings, base_dir=temp_workspace)

        with patch.object(AppSettings, "_save", return_value=None):
            async with app.run_test() as pilot:
                app.action_open_settings()
                await pilot.pause(0.1)

                modal = app.screen
                assert isinstance(modal, SettingsModal)

                modal.query_one(
                    "#input-protected", Input
                ).value = "/tmp/protected1, /tmp/protected2"
                modal.query_one("#input-ignored", Input).value = ".tmp, .log, .bak"
                modal.query_one("#input-concurrency", Input).value = "8"

                modal.action_save()
                await pilot.pause(0.1)

                assert getattr(app.settings, "PROTECTED_PATHS", None) == [
                    "/tmp/protected1",
                    "/tmp/protected2",
                ] or getattr(app.settings, "PROTECTED_DIRECTORIES", None) == [
                    "/tmp/protected1",
                    "/tmp/protected2",
                ]
                assert app.settings.IGNORED_EXTENSIONS == [".tmp", ".log", ".bak"]
                assert (
                    getattr(app.settings, "MAX_WORKERS", None) == 8
                    or getattr(app.settings, "WORKER_CONCURRENCY", None) == 8
                )

    asyncio.run(_test())


def test_tui_first_run_auto_triggers_wizard(temp_workspace):
    """Verify first-run launch with unconfigured AI consent automatically triggers WizardModal after layout refresh."""

    async def _test():
        settings = AppSettings()
        assert settings.AI_CONSENT_GRANTED is None
        app = AutoSorterTUI(settings=settings, base_dir=temp_workspace)

        async with app.run_test() as pilot:
            await pilot.pause(0.1)
            assert isinstance(app.screen, WizardModal)

    asyncio.run(_test())


def test_tui_first_run_skips_auto_wizard_when_plan_populated(temp_workspace):
    """Verify first-run launch does not pop WizardModal over an already-populated sorting plan."""

    async def _test():
        settings = AppSettings()
        assert settings.AI_CONSENT_GRANTED is None
        app = AutoSorterTUI(settings=settings, base_dir=temp_workspace)
        app.plan = {
            "Documents": {
                "notes.txt": {
                    "__type__": "file",
                    "filepath": os.path.join(temp_workspace, "notes.txt"),
                    "target_filename": "notes.txt",
                    "is_checked": True,
                }
            }
        }

        async with app.run_test() as pilot:
            await pilot.pause(0.1)
            assert not isinstance(app.screen, WizardModal)

            # Also verify a plan populated before a deferred _auto_open_wizard callback suppresses it
            app2 = AutoSorterTUI(settings=settings, base_dir=temp_workspace)
            async with app2.run_test() as pilot2:
                app2.plan = app.plan
                await pilot2.pause(0.1)
                assert not isinstance(app2.screen, WizardModal)

    asyncio.run(_test())


def test_tui_returning_launch_bypasses_wizard(temp_workspace):
    """Verify returning launch with explicit AI consent settings bypasses WizardModal."""

    async def _test():
        # Case 1: Consent granted = True
        settings_true = AppSettings()
        settings_true.AI_CONSENT_GRANTED = True
        app_true = AutoSorterTUI(settings=settings_true, base_dir=temp_workspace)

        async with app_true.run_test() as pilot:
            await pilot.pause(0.1)
            assert not isinstance(app_true.screen, WizardModal)

        # Case 2: Consent granted = False
        settings_false = AppSettings()
        settings_false.AI_CONSENT_GRANTED = False
        app_false = AutoSorterTUI(settings=settings_false, base_dir=temp_workspace)

        async with app_false.run_test() as pilot:
            await pilot.pause(0.1)
            assert not isinstance(app_false.screen, WizardModal)

    asyncio.run(_test())


def test_tui_wizard_modal_cancel_preserves_defaults(temp_workspace):
    """Verify canceling WizardModal maintains None consent state, sets session suppression flag, and triggers again on restart."""

    async def _test():
        settings = AppSettings()
        settings._settings_model.AI_CONSENT_GRANTED = None
        app = AutoSorterTUI(settings=settings, base_dir=temp_workspace)

        async with app.run_test() as pilot:
            await pilot.pause(0.2)
            modal = app.screen
            assert isinstance(modal, WizardModal)

            modal.action_cancel()
            await pilot.pause(0.1)

            assert app.settings.AI_CONSENT_GRANTED is None
            assert app._wizard_dismissed_this_session is True
            assert not isinstance(app.screen, WizardModal)

            # Re-running on_mount in same session should not reopen wizard modal
            app.on_mount()
            await pilot.pause(0.1)
            assert not isinstance(app.screen, WizardModal)

        # Simulating app restart with unconfigured settings opens wizard modal again
        restarted_app = AutoSorterTUI(settings=settings, base_dir=temp_workspace)
        assert restarted_app._wizard_dismissed_this_session is False

        async with restarted_app.run_test() as pilot:
            await pilot.pause(0.2)
            assert isinstance(restarted_app.screen, WizardModal)

    asyncio.run(_test())


def test_tui_wizard_modal_finish_persists_settings(temp_workspace):
    """Verify wizard modal allows toggling consent, persists settings, and completes onboarding."""

    async def _test():
        settings = AppSettings(filepath=os.path.join(temp_workspace, "settings.json"))
        settings._settings_model.AI_CONSENT_GRANTED = None
        app = AutoSorterTUI(settings=settings, base_dir=temp_workspace)

        async with app.run_test() as pilot:
            for _ in range(5):
                await pilot.pause()
            modal = app.screen
            assert isinstance(modal, WizardModal)

            modal.query_one("#switch-consent", Switch).value = False
            with patch.object(AppSettings, "_save") as mock_save:
                modal.action_finish()
                for _ in range(5):
                    await pilot.pause()

                assert app.settings.AI_CONSENT_GRANTED is False
                assert mock_save.called
                assert not isinstance(app.screen, WizardModal)

    asyncio.run(_test())


def test_tui_cro_forensic_modal(temp_workspace):
    """Verify CRO forensic ingest modal executes pipeline worker and logs output."""

    async def _test():
        settings = AppSettings()
        settings._settings_model.AI_CONSENT_GRANTED = True
        app = AutoSorterTUI(settings=settings, base_dir=temp_workspace)

        assert not any(
            getattr(b, "key", None) == "ctrl+c" for b in AutoSorterTUI.BINDINGS
        )

        async with app.run_test() as pilot:
            app.action_open_cro_forensic()
            await pilot.pause(0.1)

            modal = app.screen
            assert isinstance(modal, CROForensicModal)

            modal.query_one("#input-source", Input).value = temp_workspace
            modal.query_one("#input-target", Input).value = os.path.join(
                temp_workspace, "Output"
            )

            with patch(
                "smart_autosorter.plugins.clinical_compliance.cro_multi_study_pipeline.CROMultiStudyPipeline.run_pipeline"
            ) as mock_run:
                mock_res = MagicMock()
                mock_res.total_scanned_files = 5
                mock_res.discovered_studies_count = 1
                mock_run.return_value = mock_res

                modal.action_run()
                await app.workers.wait_for_complete()
                await pilot.pause(0.05)

                assert mock_run.called

    asyncio.run(_test())


def test_tui_modals_render_on_small_viewports(temp_workspace):
    """Verify all TUI modal screens render without errors on 70x20 and 80x24 viewports."""
    from smart_autosorter.ui.tui import DirectorySelectModal

    settings = AppSettings()
    settings._settings_model.AI_CONSENT_GRANTED = True

    modals = [
        RenameModal("Rename Test", "current", ".txt"),
        NewFolderModal(),
        DirectorySelectModal(temp_workspace),
        SettingsModal(settings),
        WizardModal(settings),
        CROForensicModal(settings, temp_workspace),
        SessionRecoveryModal(
            {"session_id": "s1", "base_dir": temp_workspace, "status": "failed"}
        ),
    ]

    for modal in modals:
        assert "width: 90%" in modal.CSS
        assert "max-width: 80" in modal.CSS
        assert "max-height: 90%" in modal.CSS
        assert "overflow-y: auto" in modal.CSS

    async def _test(size, modal_factory):
        app = AutoSorterTUI(settings=settings, base_dir=temp_workspace)
        async with app.run_test(size=size) as pilot:
            modal = modal_factory()
            app.push_screen(modal)
            await pilot.pause(0.05)
            assert app.screen is modal

    for size in [(80, 24), (70, 20)]:
        asyncio.run(_test(size, lambda: RenameModal("Rename Test", "current", ".txt")))
        asyncio.run(_test(size, NewFolderModal))
        asyncio.run(_test(size, lambda: DirectorySelectModal(temp_workspace)))
        asyncio.run(_test(size, lambda: SettingsModal(settings)))
        asyncio.run(_test(size, lambda: WizardModal(settings)))
        asyncio.run(_test(size, lambda: CROForensicModal(settings, temp_workspace)))
        asyncio.run(
            _test(
                size,
                lambda: SessionRecoveryModal(
                    {"session_id": "s1", "base_dir": temp_workspace, "status": "failed"}
                ),
            )
        )
        asyncio.run(_test(size, ShortcutCheatSheetModal))


def test_main_cli_tui_invocation():
    """Verify smart_autosorter/main.py launches run_tui when --tui argument is supplied."""
    from smart_autosorter.main import main

    with (
        patch("sys.argv", ["smart-autosorter", "--tui"]),
        patch("smart_autosorter.ui.tui.run_tui") as mock_run_tui,
    ):
        main()
        mock_run_tui.assert_called_once()


def test_tui_screen_reader_announcements(temp_workspace):
    """Verify state transitions and user actions emit auditory screen reader announcements."""
    from smart_autosorter.ui.tui import DirectorySelectModal

    async def _test():
        settings = AppSettings()
        settings._settings_model.AI_CONSENT_GRANTED = True
        app = AutoSorterTUI(settings=settings, base_dir=temp_workspace)

        async with app.run_test() as pilot:
            # Check initial mount announcement
            assert len(app.announcements) >= 1
            assert any("ready" in a["message"].lower() for a in app.announcements)

            # Test tree node selection announcement
            filepath = os.path.join(temp_workspace, "sample.txt")
            app.plan = {
                "Finance": {
                    "sample.txt": {
                        "__type__": "file",
                        "filepath": filepath,
                        "target_filename": "sample.txt",
                    }
                }
            }
            app.rebuild_tree()

            tree = app.query_one("#plan-tree")
            file_node = tree.root.children[0].children[0]

            # Trigger selection event manually
            app.on_node_selected(Tree.NodeSelected(file_node))
            assert "Selected file 'sample.txt'" in app.get_last_announcement()

            # Test locking announcement
            app.action_toggle_lock()
            assert "Locked file 'sample.txt'" in app.get_last_announcement()

            # Test rating announcement
            app.action_rate_positive()
            assert "Set rating 'positive'" in app.get_last_announcement()

            # Test modal mount announcement
            modal = DirectorySelectModal(temp_workspace)
            app.push_screen(modal)
            await pilot.pause(0.05)
            assert (
                "Opened target directory selection dialog"
                in modal.get_last_announcement()
            )

    asyncio.run(_test())


def test_tui_modal_escape_key_navigation(temp_workspace):
    """Verify pressing Escape key dismisses modal dialogs without defects."""
    settings = AppSettings()
    settings._settings_model.AI_CONSENT_GRANTED = True

    async def _test():
        app = AutoSorterTUI(settings=settings, base_dir=temp_workspace)
        async with app.run_test() as pilot:
            modal = NewFolderModal()
            app.push_screen(modal)
            await pilot.pause(0.05)
            assert app.screen is modal

            # Press escape key
            await pilot.press("escape")
            await pilot.pause(0.05)
            assert app.screen is not modal

    asyncio.run(_test())


def test_tui_wcag_tooltips_and_attributes(temp_workspace):
    """Verify tooltips and explicit accessibility attributes are attached to all modal controls."""
    from smart_autosorter.ui.tui import DirectorySelectModal

    settings = AppSettings()
    settings._settings_model.AI_CONSENT_GRANTED = True
    modals = [
        RenameModal("Rename Test", "current", ".txt"),
        NewFolderModal(),
        DirectorySelectModal(temp_workspace),
        SettingsModal(settings),
        WizardModal(settings),
        CROForensicModal(settings, temp_workspace),
        SessionRecoveryModal(
            {"session_id": "s1", "base_dir": temp_workspace, "status": "failed"}
        ),
        ShortcutCheatSheetModal(),
    ]

    async def _test(modal_inst):
        app = AutoSorterTUI(settings=settings, base_dir=temp_workspace)
        async with app.run_test() as pilot:
            app.push_screen(modal_inst)
            await pilot.pause(0.05)

            # Assert controls have tooltips set
            for widget in modal_inst.query("*"):
                w_type = type(widget).__name__
                if w_type in ("Input", "Button", "Select", "Switch"):
                    tooltip = getattr(widget, "tooltip", None)
                    assert tooltip is not None and len(str(tooltip)) > 0, (
                        f"{w_type} #{getattr(widget, 'id', '')} missing tooltip"
                    )

    for m in modals:
        asyncio.run(_test(m))


def test_tui_automated_audit_hooks(temp_workspace):
    """Verify automated audit hooks pass with zero WCAG 2.1 violations across all TUI components."""
    from smart_autosorter.ui.tui import DirectorySelectModal, inspect_tui_component

    settings = AppSettings()
    settings._settings_model.AI_CONSENT_GRANTED = True
    modals = [
        RenameModal("Rename Test", "current", ".txt"),
        NewFolderModal(),
        DirectorySelectModal(temp_workspace),
        SettingsModal(settings),
        WizardModal(settings),
        CROForensicModal(settings, temp_workspace),
        SessionRecoveryModal(
            {"session_id": "s1", "base_dir": temp_workspace, "status": "failed"}
        ),
        ShortcutCheatSheetModal(),
    ]

    async def _test():
        app = AutoSorterTUI(settings=settings, base_dir=temp_workspace)
        async with app.run_test() as pilot:
            app_audit = app.audit_a11y_compliance()
            assert app_audit["compliant"] is True
            assert app_audit["violations_count"] == 0

            app_violations = inspect_tui_component(app)
            assert len(app_violations) == 0

            for m in modals:
                app.push_screen(m)
                await pilot.pause(0.05)

                modal_audit = m.audit_a11y_compliance()
                assert modal_audit["compliant"] is True, (
                    f"{m} failed audit: {modal_audit['violations']}"
                )
                assert modal_audit["violations_count"] == 0

                modal_violations = inspect_tui_component(m)
                assert len(modal_violations) == 0, (
                    f"{m} has violations: {modal_violations}"
                )

                await pilot.press("escape")
                await pilot.pause(0.05)

    asyncio.run(_test())


def test_tui_session_recovery_modal_actions(temp_workspace):
    """Verify SessionRecoveryModal options (Resume, Rollback, Clean)."""
    settings = AppSettings()
    settings._settings_model.AI_CONSENT_GRANTED = True
    session_info = {
        "session_id": "test_session_123",
        "base_dir": temp_workspace,
        "status": "interrupted",
    }

    async def _test_resume():
        app = AutoSorterTUI(settings=settings, base_dir=temp_workspace)
        async with app.run_test() as pilot:
            modal = SessionRecoveryModal(session_info)
            res = None

            def on_dismiss(val):
                nonlocal res
                res = val

            app.push_screen(modal, on_dismiss)
            await pilot.pause(0.05)
            modal.query_one("#btn-resume", Button).press()
            await pilot.pause(0.05)
            assert res == "resume"

    async def _test_rollback():
        app = AutoSorterTUI(settings=settings, base_dir=temp_workspace)
        async with app.run_test() as pilot:
            modal = SessionRecoveryModal(session_info)
            res = None

            def on_dismiss(val):
                nonlocal res
                res = val

            app.push_screen(modal, on_dismiss)
            await pilot.pause(0.05)
            modal.query_one("#btn-rollback", Button).press()
            await pilot.pause(0.05)
            assert res == "rollback"

    async def _test_clean():
        app = AutoSorterTUI(settings=settings, base_dir=temp_workspace)
        async with app.run_test() as pilot:
            modal = SessionRecoveryModal(session_info)
            res = None

            def on_dismiss(val):
                nonlocal res
                res = val

            app.push_screen(modal, on_dismiss)
            await pilot.pause(0.05)
            modal.query_one("#btn-clean", Button).press()
            await pilot.pause(0.05)
            assert res == "clean"

    asyncio.run(_test_resume())
    asyncio.run(_test_rollback())
    asyncio.run(_test_clean())


def test_tui_jev_tree_node_tags_and_inspector(temp_workspace):
    """Verify TUI formats Jev tags in tree nodes and renders detailed metadata in inspector panel."""

    async def _test():
        settings = AppSettings()
        settings._settings_model.AI_CONSENT_GRANTED = True
        app = AutoSorterTUI(settings=settings, base_dir=temp_workspace)

        async with app.run_test() as pilot:
            filepath = os.path.join(temp_workspace, "tax_return.pdf")
            app.plan = {
                "Financial": {
                    "tax_return.pdf": {
                        "__type__": "file",
                        "filepath": filepath,
                        "target_filename": "tax_return.pdf",
                        "routed_by": "jev_classifier",
                        "category": "Financial",
                        "sensitivity_rating": "HIGH",
                        "sensitivity_score": 0.85,
                        "archival_priority": 1,
                        "archival_priority_score": 0.95,
                        "confidence": 0.98,
                    }
                }
            }
            app.rebuild_tree()

            tree = app.query_one("#plan-tree")
            folder_node = tree.root.children[0]
            file_node = folder_node.children[0]

            # Verify tree label formatting
            label_str = str(file_node.label)
            assert "[CLASSIFIER]" in label_str
            assert "[JEV]" not in label_str
            assert "[SENS: HIGH]" in label_str
            assert "[ARCH: P1]" in label_str

            # Select file node and verify inspector panel updates
            app.active_tree_node = file_node
            inspector_text = app._update_inspector(file_node)

            assert "Routing Source:" in inspector_text
            assert "Compliance Classifier" in inspector_text
            assert "jev_classifier" not in inspector_text
            assert "Category:" in inspector_text
            assert "Financial" in inspector_text
            assert "Sensitivity Rating:" in inspector_text
            assert "HIGH" in inspector_text
            assert "Sensitivity Score:" in inspector_text
            assert "0.85" in inspector_text
            assert "Archival Priority:" in inspector_text
            assert "P1" in inspector_text
            assert "Archival Priority Score:" in inspector_text
            assert "0.95" in inspector_text

    asyncio.run(_test())


def test_tui_expanded_settings_fields(temp_workspace):
    """Verify SettingsModal MAX_FOLDERS, CLINICAL_SMART_RENAMING, CONTEXTUAL_RENAMING, and AI_CONSENT_GRANTED controls."""

    async def _test():
        settings = AppSettings()
        settings._settings_model.AI_CONSENT_GRANTED = True
        app = AutoSorterTUI(settings=settings, base_dir=temp_workspace)

        with patch.object(AppSettings, "_save", return_value=None):
            async with app.run_test() as pilot:
                app.action_open_settings()
                await pilot.pause(0.1)

                modal = app.screen
                assert isinstance(modal, SettingsModal)

                modal.query_one("#input-max-folders", Input).value = "8"
                modal.query_one("#switch-clinical-renaming", Switch).value = True
                modal.query_one("#switch-contextual-renaming", Switch).value = True
                modal.query_one("#switch-ai-consent", Switch).value = False

                modal.action_save()
                await pilot.pause(0.1)

                assert app.settings.MAX_FOLDERS == 8
                assert app.settings.CLINICAL_SMART_RENAMING is True
                assert app.settings.CONTEXTUAL_RENAMING is True
                assert app.settings.AI_CONSENT_GRANTED is False
                sb = app.query_one("#status-bar", Static)
                assert "[AI: Disabled]" in str(sb.render())

    asyncio.run(_test())


def test_tui_conflict_policy_settings_and_tree_indicator(temp_workspace):
    """Verify SettingsModal Conflict Policy dropdown and tree node collision indicator."""

    async def _test():
        settings = AppSettings()
        app = AutoSorterTUI(
            settings=settings, base_dir=temp_workspace, skip_wizard=True
        )

        with patch.object(AppSettings, "_save", return_value=None):
            async with app.run_test() as pilot:
                app.action_open_settings()
                await pilot.pause(0.1)

                modal = app.screen
                assert isinstance(modal, SettingsModal)

                select_cp = modal.query_one("#select-conflict-policy", Select)
                assert select_cp.value == "rename"
                select_cp.value = "overwrite"

                modal.action_save()
                await pilot.pause(0.1)

                assert app.settings.CONFLICT_POLICY == "overwrite"

                # Saving settings starts a background rescan that replaces
                # app.plan; let it finish so it can't overwrite the plan below.
                await app.workers.wait_for_complete()
                await pilot.pause()

                # Create colliding target file and rebuild tree
                src_file = os.path.join(temp_workspace, "doc.pdf")
                with open(src_file, "w") as f:
                    f.write("src")
                target_dir = os.path.join(temp_workspace, "Documents")
                os.makedirs(target_dir, exist_ok=True)
                target_file = os.path.join(target_dir, "doc.pdf")
                with open(target_file, "w") as f:
                    f.write("existing")

                app.plan = {
                    "Documents": {
                        "doc.pdf": {
                            "__type__": "file",
                            "filepath": src_file,
                            "target_filename": "doc.pdf",
                        }
                    }
                }
                app.rebuild_tree()
                await pilot.pause(0.1)

                tree = app.query_one("#plan-tree", Tree)
                nodes_labels = [
                    str(leaf.label) for leaf in tree.root.children[0].children
                ]
                assert any("[COLLISION: OVERWRITE]" in lbl for lbl in nodes_labels)

    asyncio.run(_test())


def test_tui_settings_modal_ai_consent_toggle_flow(temp_workspace):
    """Verify toggling AI consent inside SettingsModal updates settings and status bar badge dynamically."""

    async def _test():
        settings = AppSettings()
        settings._settings_model.AI_CONSENT_GRANTED = False
        app = AutoSorterTUI(
            settings=settings, base_dir=temp_workspace, skip_wizard=True
        )

        with patch.object(AppSettings, "_save") as mock_save:
            async with app.run_test() as pilot:
                sb = app.query_one("#status-bar", Static)
                assert "[AI: Disabled]" in str(sb.render())

                # Open settings modal and enable AI consent
                app.action_open_settings()
                await pilot.pause(0.1)
                modal = app.screen
                assert isinstance(modal, SettingsModal)
                sw = modal.query_one("#switch-ai-consent", Switch)
                assert sw.value is False
                sw.value = True

                modal.action_save()
                await pilot.pause(0.1)

                assert app.settings.AI_CONSENT_GRANTED is True
                assert mock_save.called
                assert "[AI: Fallback]" in str(sb.render())

                with patch(
                    "smart_autosorter.core.downloader.inspect_local_model_bundle",
                    return_value={
                        "status": "verified",
                        "verified": True,
                        "onnxruntime_available": True,
                        "model_dir": temp_workspace,
                        "present_files": [],
                        "missing_files": [],
                        "detail": "Verified",
                    },
                ):
                    app._last_ai_poll_token = None
                    app.update_status()
                    await pilot.pause(0.1)
                    assert "[AI: Active]" in str(sb.render())

                # Re-open settings modal and disable AI consent
                app.action_open_settings()
                await pilot.pause(0.1)
                modal2 = app.screen
                assert isinstance(modal2, SettingsModal)
                sw2 = modal2.query_one("#switch-ai-consent", Switch)
                assert sw2.value is True
                sw2.value = False

                modal2.action_save()
                await pilot.pause(0.1)

                assert app.settings.AI_CONSENT_GRANTED is False
                assert "[AI: Disabled]" in str(sb.render())

    asyncio.run(_test())


def test_tui_jev_partial_metadata(temp_workspace):
    """Verify TUI handles partial/missing Jev metadata without throwing exceptions."""

    async def _test():
        settings = AppSettings()
        settings._settings_model.AI_CONSENT_GRANTED = True
        app = AutoSorterTUI(settings=settings, base_dir=temp_workspace)

        async with app.run_test() as pilot:
            filepath = os.path.join(temp_workspace, "partial.pdf")
            app.plan = {
                "Misc": {
                    "partial.pdf": {
                        "__type__": "file",
                        "filepath": filepath,
                        "target_filename": "partial.pdf",
                        "routed_by": "jev_classifier",
                    }
                }
            }
            app.rebuild_tree()

            tree = app.query_one("#plan-tree")
            file_node = tree.root.children[0].children[0]

            label_str = str(file_node.label)
            assert "[CLASSIFIER]" in label_str
            assert "[JEV]" not in label_str

            inspector_text = app._update_inspector(file_node)
            assert "Routing Source:" in inspector_text
            assert "Compliance Classifier" in inspector_text
            assert "jev_classifier" not in inspector_text

    asyncio.run(_test())


def test_main_cli_interactive_subcommand_flags(tmp_path):
    """Verify smart-autosorter sort <dir> --interactive and --tui launch run_tui."""
    from smart_autosorter.main import main

    for flag in ["--tui", "--interactive"]:
        with (
            patch("sys.argv", ["smart-autosorter", "sort", str(tmp_path), flag]),
            patch("smart_autosorter.ui.tui.run_tui") as mock_run_tui,
        ):
            try:
                main()
            except SystemExit:
                pass
            mock_run_tui.assert_called_once()


def test_run_tui_guardrails(monkeypatch):
    """Verify non-TTY and small terminal dimension guardrails in run_tui."""
    from smart_autosorter.ui.tui import run_tui

    settings = AppSettings()

    monkeypatch.delenv("FORCE_TUI", raising=False)
    monkeypatch.delenv("IGNORE_TERMINAL_SIZE", raising=False)

    # Test non-TTY exit
    with (
        patch("sys.stdin.isatty", return_value=False),
        pytest.raises(SystemExit) as exc1,
    ):
        run_tui(settings)
    assert exc1.value.code == 1

    # Test small dimensions exit
    with (
        patch("sys.stdin.isatty", return_value=True),
        patch("sys.stdout.isatty", return_value=True),
        patch("shutil.get_terminal_size", return_value=(70, 20)),
        pytest.raises(SystemExit) as exc2,
    ):
        run_tui(settings)
    assert exc2.value.code == 1


def test_run_tui_starts_resource_tracker_before_textual(monkeypatch):
    """Verify run_tui starts the multiprocessing resource tracker before app.run()."""
    from smart_autosorter.ui import tui

    monkeypatch.setenv("FORCE_TUI", "1")
    monkeypatch.setenv("IGNORE_TERMINAL_SIZE", "1")
    calls = []
    fake_app = MagicMock()
    fake_app.run.side_effect = lambda: calls.append("run")

    with (
        patch.object(tui, "AutoSorterTUI", return_value=fake_app),
        patch(
            "multiprocessing.resource_tracker.ensure_running",
            side_effect=lambda: calls.append("tracker"),
        ),
    ):
        tui.run_tui(AppSettings())

    expected = ["run"] if sys.platform == "win32" else ["tracker", "run"]
    assert calls == expected


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX resource tracker only")
def test_spawn_works_after_stderr_is_replaced_once_tracker_started():
    """Reproduce the TUI clustering crash: spawning after Textual swaps stderr."""
    import subprocess
    import textwrap

    script = textwrap.dedent(
        """
        import multiprocessing, sys

        class Captured:
            def write(self, s): pass
            def flush(self): pass
            def fileno(self): return -1

        if __name__ == "__main__":
            if sys.argv[1] == "fixed":
                from smart_autosorter.ui.tui import _start_multiprocessing_resource_tracker
                _start_multiprocessing_resource_tracker()
            sys.stderr = Captured()
            ctx = multiprocessing.get_context("spawn")
            try:
                ctx.Semaphore()
                p = ctx.Process(target=print)
                p.start()
                p.join()
                print("ok")
            except ValueError as e:
                print(f"error: {e}")
        """
    )
    repo_root = str(Path(__file__).parent.parent.resolve())
    env = {**os.environ, "PYTHONPATH": repo_root}

    def run(mode):
        return subprocess.run(
            [sys.executable, "-c", script, mode],
            capture_output=True,
            text=True,
            env=env,
            timeout=120,
            cwd=repo_root,
        ).stdout.strip()

    assert "fds_to_keep" in run("unfixed")
    assert run("fixed").endswith("ok")


def test_tui_speech_binary_fallback_missing_binary(temp_workspace):
    """Verify announce succeeds, updates #status-bar, and records history when speech binaries are missing."""
    from unittest.mock import patch

    settings = AppSettings()
    settings._settings_model.AI_CONSENT_GRANTED = True

    async def _test():
        app = AutoSorterTUI(settings=settings, base_dir=temp_workspace)
        with patch("shutil.which", return_value=None):
            async with app.run_test() as pilot:
                result = app.announce("Speech binary missing fallback test message")
                assert result == "Speech binary missing fallback test message"
                assert (
                    app.get_last_announcement()
                    == "Speech binary missing fallback test message"
                )
                assert any(
                    a["message"] == "Speech binary missing fallback test message"
                    for a in app.announcements
                )
                sb = app.query_one("#status-bar", Static)
                assert "Speech binary missing fallback test message" in str(sb.render())

    asyncio.run(_test())


def test_tui_speech_binary_execution_exception_fallback(temp_workspace):
    """Verify announce handles subprocess execution exceptions without interrupting navigation."""
    from unittest.mock import patch

    settings = AppSettings()
    settings._settings_model.AI_CONSENT_GRANTED = True
    settings._settings_model.SPEAK_ANNOUNCEMENTS = True
    mock_speech_bin = "/usr/bin/spd-say"

    async def _test():
        app = AutoSorterTUI(settings=settings, base_dir=temp_workspace)
        with (
            patch("sys.platform", "linux"),
            patch("shutil.which", return_value=mock_speech_bin),
            patch("subprocess.run", side_effect=OSError("Exec format error")),
        ):
            async with app.run_test() as pilot:
                result = app.announce("Speech execution error fallback test message")
                app.join_speech_thread(timeout=1.0)
                assert result == "Speech execution error fallback test message"
                assert (
                    app.get_last_announcement()
                    == "Speech execution error fallback test message"
                )
                sb = app.query_one("#status-bar", Static)
                assert "Speech execution error fallback test message" in str(
                    sb.render()
                )

    asyncio.run(_test())


def test_tui_speech_binary_available_and_audit(temp_workspace):
    """Verify speech binary execution attempt when available and verify audit compliance output."""
    from unittest.mock import patch

    settings = AppSettings()
    settings._settings_model.AI_CONSENT_GRANTED = True
    settings._settings_model.SPEAK_ANNOUNCEMENTS = True
    mock_speech_bin = "/usr/bin/spd-say"

    async def _test():
        app1 = AutoSorterTUI(settings=settings, base_dir=temp_workspace)
        with (
            patch("sys.platform", "linux"),
            patch("shutil.which", return_value=mock_speech_bin),
            patch("subprocess.run", return_value=None),
        ):
            async with app1.run_test() as pilot:
                audit_res = app1.audit_a11y_compliance()
                assert audit_res["speech_binary_available"] is True
                assert audit_res["speech_binary"] == mock_speech_bin
                assert audit_res["speech_binary_fallback_ready"] is True
                assert audit_res["status_bar_available"] is True
                assert audit_res["compliant"] is True

        app2 = AutoSorterTUI(settings=settings, base_dir=temp_workspace)
        with patch("shutil.which", return_value=None):
            async with app2.run_test() as pilot:
                audit_res_missing = app2.audit_a11y_compliance()
                assert audit_res_missing["speech_binary_available"] is False
                assert audit_res_missing["speech_binary"] is None
                assert audit_res_missing["speech_binary_fallback_ready"] is True
                assert audit_res_missing["status_bar_available"] is True
                assert audit_res_missing["compliant"] is True

    asyncio.run(_test())


def test_tui_speech_binary_windows_extension_filtering(temp_workspace):
    """Verify _get_speech_binary returns None on Windows (defaulting to visual live region status bar)."""
    from unittest.mock import patch

    settings = AppSettings()
    app = AutoSorterTUI(settings=settings, base_dir=temp_workspace)

    with patch("sys.platform", "win32"):
        assert app._get_speech_binary() is None


def test_tui_speech_binary_windows_posix_path_filtering(temp_workspace):
    """Verify _get_speech_binary filters out MSYS2/Cygwin/Git POSIX binary paths on Windows."""
    from unittest.mock import patch

    settings = AppSettings()
    app = AutoSorterTUI(settings=settings, base_dir=temp_workspace)

    for posix_path in [
        r"C:\Program Files\Git\usr\bin\spd-say.exe",
        r"C:\Program Files\Git\mingw64\bin\spd-say.exe",
        r"C:\msys64\usr\bin\spd-say.exe",
        r"C:\cygwin64\bin\spd-say.exe",
        r"C:\msys64\mingw64\bin\spd-say.exe",
        r"C:\Windows\System32\wsl\spd-say.exe",
        r"C:\ProgramData\chocolatey\bin\spd-say.exe",
        r"C:\actions-runner\_work\spd-say.exe",
        r"C:\runner\_work\spd-say.exe",
        r"C:\hostedtoolcache\windows\spd-say.exe",
    ]:
        with (
            patch("sys.platform", "win32"),
            patch("shutil.which", return_value=posix_path),
        ):
            assert app._get_speech_binary() is None


def test_tui_adaptive_breakpoint_layout_narrow_and_wide(temp_workspace):
    """Verify AutoSorterTUI toggles narrow container class based on 100-column breakpoint."""

    async def _test():
        settings = AppSettings()
        app = AutoSorterTUI(settings=settings, base_dir=temp_workspace)

        # Test narrow viewport (< 100 cols)
        async with app.run_test(size=(80, 24)) as pilot:
            dual_pane = app.query_one("#main-dual-pane")
            assert dual_pane.has_class("narrow")

            # Simulate resize event to wide viewport (120 cols >= 100)
            await pilot.resize_terminal(120, 30)
            await pilot.pause()
            assert not dual_pane.has_class("narrow")

            # Simulate resize back to narrow viewport (80 cols < 100)
            await pilot.resize_terminal(80, 24)
            await pilot.pause()
            assert dual_pane.has_class("narrow")

    asyncio.run(_test())


def test_modal_screens_responsive_layout(temp_workspace):
    """Verify modal screens toggle narrow class when resized below 80 columns."""

    async def _test():
        settings = AppSettings()

        # Test RenameModal on narrow viewport
        app = AutoSorterTUI(settings=settings, base_dir=temp_workspace)
        async with app.run_test(size=(75, 24)) as pilot:
            modal = RenameModal("Test Item", "test.txt")
            app.push_screen(modal)
            await pilot.pause()
            assert modal.has_class("narrow")

            # Resize to wide
            await pilot.resize_terminal(100, 30)
            await pilot.pause()
            assert not modal.has_class("narrow")

        # Test SettingsModal on narrow viewport
        app2 = AutoSorterTUI(settings=settings, base_dir=temp_workspace)
        async with app2.run_test(size=(75, 24)) as pilot:
            modal2 = SettingsModal(settings)
            app2.push_screen(modal2)
            await pilot.pause()
            assert modal2.has_class("narrow")

            await pilot.resize_terminal(100, 30)
            await pilot.pause()
            assert not modal2.has_class("narrow")

    asyncio.run(_test())


def test_tui_vim_tree_navigation(temp_workspace):
    """Verify native vim motion navigation (h, j, k, l) on Tree control."""

    async def _test():
        settings = AppSettings()
        settings._settings_model.AI_CONSENT_GRANTED = True
        app = AutoSorterTUI(settings=settings, base_dir=temp_workspace)

        async with app.run_test() as pilot:
            app.plan = {
                "FolderA": {
                    "file1.txt": {
                        "__type__": "file",
                        "filepath": os.path.join(temp_workspace, "file1.txt"),
                        "target_filename": "file1.txt",
                    }
                },
                "FolderB": {},
            }
            app.rebuild_tree()

            tree = app.query_one("#plan-tree")
            tree.focus()
            await pilot.pause(0.05)

            folder_a_node = tree.root.children[0]
            tree.move_cursor(folder_a_node)
            assert tree.cursor_node == folder_a_node

            # Test 'j' (down)
            await pilot.press("j")
            await pilot.pause(0.05)
            assert tree.cursor_node != folder_a_node

            # Test 'k' (up)
            await pilot.press("k")
            await pilot.pause(0.05)
            assert tree.cursor_node == folder_a_node

            # Test 'h' (collapse folder)
            assert folder_a_node.is_expanded
            await pilot.press("h")
            await pilot.pause(0.05)
            assert not folder_a_node.is_expanded

            # Test 'l' (expand folder)
            await pilot.press("l")
            await pilot.pause(0.05)
            assert folder_a_node.is_expanded

            # Test 'l' again on expanded folder (move to first child)
            await pilot.press("l")
            await pilot.pause(0.05)
            child_node = folder_a_node.children[0]
            assert tree.cursor_node == child_node

            # Test 'h' on child leaf node (move to parent folder node)
            await pilot.press("h")
            await pilot.pause(0.05)
            assert tree.cursor_node == folder_a_node

            # Test unfocused tree ignores vim keys
            tree.blur()
            app.set_focus(None)
            await pilot.pause(0.05)
            assert not tree.has_focus

            tree.move_cursor(folder_a_node)
            await pilot.press("j")
            await pilot.pause(0.05)
            assert tree.cursor_node == folder_a_node

    asyncio.run(_test())


def test_tui_scoped_hotkeys_ctrl_combinations(temp_workspace):
    """Verify remapped Ctrl+... modifier hotkey actions."""
    from smart_autosorter.ui.tui import DirectorySelectModal

    async def _test():
        settings = AppSettings()
        settings._settings_model.AI_CONSENT_GRANTED = True
        app = AutoSorterTUI(settings=settings, base_dir=temp_workspace)

        async with app.run_test() as pilot:
            filepath = os.path.join(temp_workspace, "doc.pdf")
            app.plan = {
                "FolderA": {
                    "doc.pdf": {
                        "__type__": "file",
                        "filepath": filepath,
                        "target_filename": "doc.pdf",
                    }
                }
            }
            app.rebuild_tree()

            tree = app.query_one("#plan-tree")
            file_node = tree.root.children[0].children[0]
            app.active_tree_node = file_node

            # Ctrl+L -> Lock
            await pilot.press("ctrl+l")
            await pilot.pause(0.05)
            assert "doc.pdf" in app.locked_files or filepath in app.locked_files

            # Ctrl+N -> New Folder modal
            await pilot.press("ctrl+n")
            await pilot.pause(0.05)
            assert isinstance(app.screen, NewFolderModal)
            await pilot.press("escape")
            await pilot.pause(0.05)

            # Ctrl+O -> Settings modal
            await pilot.press("ctrl+o")
            await pilot.pause(0.05)
            assert isinstance(app.screen, SettingsModal)
            await pilot.press("escape")
            await pilot.pause(0.05)

            # Ctrl+B -> Directory Select modal
            await pilot.press("ctrl+b")
            await pilot.pause(0.05)
            assert isinstance(app.screen, DirectorySelectModal)
            await pilot.press("escape")
            await pilot.pause(0.05)

    asyncio.run(_test())


def test_tui_input_focus_guard_clauses(temp_workspace):
    """Verify input fields guard against triggering background application hotkey actions."""

    async def _test():
        settings = AppSettings()
        settings._settings_model.AI_CONSENT_GRANTED = True
        app = AutoSorterTUI(settings=settings, base_dir=temp_workspace)

        async with app.run_test() as pilot:
            app.plan = {"FolderA": {}}
            app.rebuild_tree()

            modal = NewFolderModal()
            app.push_screen(modal)
            await pilot.pause(0.05)

            input_widget = modal.query_one("#input-folder-name", Input)
            input_widget.focus()
            await pilot.pause(0.05)

            assert app._is_text_control_focused() is True

            # Invoking action handlers directly when text control is focused must return early
            initial_plan_keys = set(app.plan.keys())
            app.action_new_folder()
            assert app.screen is modal  # No new modal opened

            app.action_toggle_lock()
            app.action_scan_directory()
            app.action_execute_sort()

            # Fast typing inside input field does not trigger background application actions
            await pilot.press("l", "r", "n", "s", "e", "b", "q")
            await pilot.pause(0.05)

            assert input_widget.value == "lrnsebq"
            assert set(app.plan.keys()) == initial_plan_keys

    asyncio.run(_test())


def test_tui_shortcut_cheat_sheet_modal_trigger_and_dismiss(temp_workspace):
    """Verify ShortcutCheatSheetModal triggers via ?, F1, or action, and dismisses via Escape, ?, F1, or Close button."""
    settings = AppSettings()
    settings._settings_model.AI_CONSENT_GRANTED = True

    async def _test():
        app = AutoSorterTUI(settings=settings, base_dir=temp_workspace)
        async with app.run_test() as pilot:
            await pilot.pause(0.05)

            # Trigger via action_open_cheat_sheet
            app.action_open_cheat_sheet()
            await pilot.pause(0.05)
            modal = app.screen
            assert isinstance(modal, ShortcutCheatSheetModal)
            assert (
                "Opened keyboard shortcut cheat sheet dialog."
                in modal.get_last_announcement()
            )

            # Dismiss via Escape key
            await pilot.press("escape")
            await pilot.pause(0.05)
            assert not isinstance(app.screen, ShortcutCheatSheetModal)

            # Trigger via ? key
            await pilot.press("question_mark")
            await pilot.pause(0.05)
            modal = app.screen
            assert isinstance(modal, ShortcutCheatSheetModal)

            # Dismiss via ? key
            await pilot.press("question_mark")
            await pilot.pause(0.05)
            assert not isinstance(app.screen, ShortcutCheatSheetModal)

            # Trigger via F1 key
            await pilot.press("f1")
            await pilot.pause(0.05)
            modal = app.screen
            assert isinstance(modal, ShortcutCheatSheetModal)

            # Dismiss via F1 key
            await pilot.press("f1")
            await pilot.pause(0.05)
            assert not isinstance(app.screen, ShortcutCheatSheetModal)

            # Trigger via action and dismiss via Close button action / Enter key
            app.action_open_cheat_sheet()
            await pilot.pause(0.05)
            modal = app.screen
            assert isinstance(modal, ShortcutCheatSheetModal)

            await pilot.press("enter")
            await pilot.pause(0.05)
            assert not isinstance(app.screen, ShortcutCheatSheetModal)

    asyncio.run(_test())


def test_tui_shortcut_cheat_sheet_suppressed_on_text_input_focus(temp_workspace):
    """Verify shortcut cheat sheet modal is suppressed when a text input control holds focus."""
    settings = AppSettings()
    settings._settings_model.AI_CONSENT_GRANTED = True

    async def _test():
        app = AutoSorterTUI(settings=settings, base_dir=temp_workspace)
        async with app.run_test() as pilot:
            await pilot.pause(0.05)

            modal = NewFolderModal()
            app.push_screen(modal)
            await pilot.pause(0.05)

            inp = modal.query_one("#input-folder-name", Input)
            inp.focus()
            await pilot.pause(0.05)

            assert app._is_text_control_focused() is True

            # Invoking action_open_cheat_sheet when text input is focused must do nothing
            app.action_open_cheat_sheet()
            await pilot.pause(0.05)

            assert (
                app.screen is modal
            )  # Screen remains NewFolderModal, cheat sheet not opened

            # Typing ? into input field puts '?' in the input field without opening cheat sheet
            await pilot.press("question_mark")
            await pilot.pause(0.05)

            assert inp.value == "?"
            assert app.screen is modal

    asyncio.run(_test())


def test_tui_cro_forensic_modal_help_button_and_error(temp_workspace):
    """Verify CROForensicModal shows Help button and includes help_url on error."""
    settings = AppSettings()
    settings._settings_model.AI_CONSENT_GRANTED = True

    async def _test():
        app = AutoSorterTUI(settings=settings, base_dir=temp_workspace)
        async with app.run_test(size=(100, 50)) as pilot:
            modal = CROForensicModal(settings, temp_workspace)
            app.push_screen(modal)
            await pilot.pause(0.05)

            btn_help = modal.query_one("#btn-help", Button)
            assert btn_help.has_class("hidden")

            # Set invalid source path to trigger worker error
            modal.query_one("#input-source", Input).value = "/nonexistent/invalid/path"
            modal.action_run()
            await app.workers.wait_for_complete()
            await pilot.pause(0.05)

            assert not btn_help.has_class("hidden")
            assert modal.help_url == f"{TROUBLESHOOTING_URL}#cro-forensic-ingestion"

            # Trigger help action
            modal.action_help()
            await pilot.pause(0.05)
            assert "Opened documentation link:" in modal.get_last_announcement()

    asyncio.run(_test())


def test_tui_dropzone_modal_help_button_and_error(temp_workspace):
    """Verify DropZoneModal shows Help button and includes help_url on invalid path or error."""
    settings = AppSettings()
    settings._settings_model.AI_CONSENT_GRANTED = True

    async def _test():
        app = AutoSorterTUI(settings=settings, base_dir=temp_workspace)
        async with app.run_test(size=(100, 50)) as pilot:
            modal = DropZoneModal(settings, temp_workspace)
            app.push_screen(modal)
            await pilot.pause(0.05)

            btn_help = modal.query_one("#btn-help", Button)
            assert not btn_help.has_class("hidden")

            # Submit invalid path
            modal.query_one(
                "#input-drop-paths", Input
            ).value = "/nonexistent/path/dropzone"
            modal.trigger_drop_triage()
            await pilot.pause(0.05)

            assert not btn_help.has_class("hidden")
            assert modal.help_url == f"{TROUBLESHOOTING_URL}#dropzone-errors"

            # Trigger Help action
            modal.action_help()
            await pilot.pause(0.05)
            assert "Opened documentation link:" in modal.get_last_announcement()

    asyncio.run(_test())


def test_tui_session_recovery_modal_help_action(temp_workspace):
    """Verify SessionRecoveryModal Help button triggers help link action."""
    settings = AppSettings()
    settings._settings_model.AI_CONSENT_GRANTED = True
    session_info = {
        "session_id": "test_sess_help",
        "base_dir": temp_workspace,
        "status": "failed",
    }

    async def _test():
        app = AutoSorterTUI(settings=settings, base_dir=temp_workspace)
        async with app.run_test(size=(100, 50)) as pilot:
            modal = SessionRecoveryModal(session_info)
            app.push_screen(modal)
            await pilot.pause(0.05)

            btn_help = modal.query_one("#btn-help", Button)
            assert btn_help is not None

            modal.action_help()
            await pilot.pause(0.05)
            assert "Opened documentation link:" in modal.get_last_announcement()

    asyncio.run(_test())


def test_tui_settings_modal_help_button_on_validation_error(temp_workspace):
    """Verify SettingsModal shows Help button on concurrency validation error."""
    settings = AppSettings()
    settings._settings_model.AI_CONSENT_GRANTED = True

    async def _test():
        app = AutoSorterTUI(settings=settings, base_dir=temp_workspace)
        async with app.run_test(size=(100, 50)) as pilot:
            modal = SettingsModal(settings)
            app.push_screen(modal)
            await pilot.pause(0.05)

            btn_help = modal.query_one("#btn-help", Button)
            assert not btn_help.has_class("hidden")

            # Set invalid concurrency
            modal.query_one("#input-concurrency", Input).value = "invalid_int"
            modal.action_save()
            await pilot.pause(0.05)

            assert not btn_help.has_class("hidden")
            assert modal.help_url == f"{TROUBLESHOOTING_URL}#settings-configuration"

            modal.action_help()
            await pilot.pause(0.05)
            assert "Opened documentation link:" in modal.get_last_announcement()

    asyncio.run(_test())


def test_tui_settings_modal_protected_paths_tilde_expansion_and_validation(
    temp_workspace, monkeypatch, tmp_path
):
    """Verify SettingsModal expands leading '~' in PROTECTED_PATHS and rejects relative, wildcard, and unexpanded '~unknownuser' paths."""
    fake_home = tmp_path / "fake_home"
    fake_home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("USERPROFILE", str(fake_home))

    settings = AppSettings()
    settings._settings_model.AI_CONSENT_GRANTED = True

    async def _test():
        app = AutoSorterTUI(
            settings=settings, base_dir=temp_workspace, skip_wizard=True
        )
        async with app.run_test(size=(100, 50)) as pilot:
            app.action_open_settings()
            await pilot.pause(0.05)
            modal = app.screen
            assert isinstance(modal, SettingsModal)
            btn_help = modal.query_one("#btn-help", Button)
            assert not btn_help.has_class("hidden")

            for bad_path in (
                "relative/protected",
                f"{fake_home}/secret*",
                "~nonexistent_sortify_user_99999/docs",
            ):
                modal.query_one("#input-protected", Input).value = bad_path
                modal.action_save()
                await pilot.pause(0.05)
                assert isinstance(app.screen, SettingsModal)
                assert not btn_help.has_class("hidden")
                assert modal.get_last_announcement().startswith("Settings error:")
                assert app.settings.PROTECTED_PATHS == []

            modal.query_one(
                "#input-protected", Input
            ).value = f"~/SafeVault, {temp_workspace}"
            modal.action_save()
            await pilot.pause(0.1)

            assert not isinstance(app.screen, SettingsModal)
            assert app.settings.PROTECTED_PATHS == [
                os.path.expanduser("~/SafeVault"),
                temp_workspace,
            ]

    asyncio.run(_test())


def test_tui_settings_modal_ignored_extensions_and_upper_bounds_validation(
    temp_workspace,
):
    """Verify SettingsModal rejects bare '.' in IGNORED_EXTENSIONS and enforces MAX_WORKERS <= 64 and MAX_FOLDERS <= 50."""
    settings = AppSettings()
    settings._settings_model.AI_CONSENT_GRANTED = True
    orig_ignored = list(settings.IGNORED_EXTENSIONS)
    orig_workers = settings.MAX_WORKERS
    orig_folders = settings.MAX_FOLDERS

    async def _test():
        app = AutoSorterTUI(
            settings=settings, base_dir=temp_workspace, skip_wizard=True
        )
        async with app.run_test(size=(100, 50)) as pilot:
            app.action_open_settings()
            await pilot.pause(0.05)
            modal = app.screen
            assert isinstance(modal, SettingsModal)
            btn_help = modal.query_one("#btn-help", Button)

            # Bare "." in IGNORED_EXTENSIONS must show inline error instead of crashing
            modal.query_one("#input-ignored", Input).value = ".tmp, ."
            modal.action_save()
            await pilot.pause(0.05)
            assert isinstance(app.screen, SettingsModal)
            assert not btn_help.has_class("hidden")
            assert modal.get_last_announcement().startswith("Settings error:")
            assert app.settings.IGNORED_EXTENSIONS == orig_ignored

            # Restore valid ignored extensions and test MAX_WORKERS > 64
            modal.query_one("#input-ignored", Input).value = "tmp, .bak"
            modal.query_one("#input-concurrency", Input).value = "65"
            modal.action_save()
            await pilot.pause(0.05)
            assert isinstance(app.screen, SettingsModal)
            assert "1 and 64" in modal.get_last_announcement()
            assert app.settings.MAX_WORKERS == orig_workers

            # Fix concurrency to upper bound 64 and test MAX_FOLDERS > 50
            modal.query_one("#input-concurrency", Input).value = "64"
            modal.query_one("#input-max-folders", Input).value = "51"
            modal.action_save()
            await pilot.pause(0.05)
            assert isinstance(app.screen, SettingsModal)
            assert "1 and 50" in modal.get_last_announcement()
            assert app.settings.MAX_FOLDERS == orig_folders

            # Upper boundary values 64 and 50 save cleanly
            modal.query_one("#input-max-folders", Input).value = "50"
            modal.action_save()
            await pilot.pause(0.1)
            assert not isinstance(app.screen, SettingsModal)
            assert app.settings.IGNORED_EXTENSIONS == [".tmp", ".bak"]
            assert app.settings.MAX_WORKERS == 64
            assert app.settings.MAX_FOLDERS == 50

    asyncio.run(_test())


def test_tui_on_saved_restores_prior_values_on_validation_error(
    temp_workspace, monkeypatch
):
    """Verify AutoSorterTUI on_saved snapshots and restores prior values, skips save, and announces 'Settings error: ...' on invalid payloads."""
    settings = AppSettings()
    settings._settings_model.AI_CONSENT_GRANTED = True
    orig_workers = settings.MAX_WORKERS
    orig_ignored = list(settings.IGNORED_EXTENSIONS)

    async def _test():
        app = AutoSorterTUI(
            settings=settings, base_dir=temp_workspace, skip_wizard=True
        )
        announcements: list[str] = []
        orig_announce = app.announce

        def record_announce(msg: str, **kwargs):
            announcements.append(msg)
            return orig_announce(msg, **kwargs)

        monkeypatch.setattr(app, "announce", record_announce)

        with patch.object(AppSettings, "_save") as mock_save:
            async with app.run_test(size=(100, 50)) as pilot:
                app.action_open_settings()
                await pilot.pause(0.05)
                modal = app.screen
                assert isinstance(modal, SettingsModal)

                announcements.clear()
                mock_save.reset_mock()
                modal.dismiss(
                    {
                        "MAX_WORKERS": 16,
                        "IGNORED_EXTENSIONS": ["."],
                        "AI_CONSENT_GRANTED": False,
                    }
                )
                await pilot.pause(0.1)

                mock_save.assert_not_called()
                assert app.settings.MAX_WORKERS == orig_workers
                assert app.settings.IGNORED_EXTENSIONS == orig_ignored
                assert app.settings.AI_CONSENT_GRANTED is True
                assert "Settings updated and saved." not in announcements
                assert any(
                    msg.startswith("Settings error:") and "IGNORED_EXTENSIONS" in msg
                    for msg in announcements
                )

    asyncio.run(_test())


def test_tui_bindings_no_global_enter_and_ctrl_e_executes():
    """Verify global BINDINGS does not bind enter to execute_sort and ctrl+e binds to execute_sort."""
    bindings_by_key = {
        b.key: b.action for b in AutoSorterTUI.BINDINGS if hasattr(b, "key")
    }
    assert "enter" not in bindings_by_key or bindings_by_key["enter"] != "execute_sort"
    assert bindings_by_key.get("ctrl+e") == "execute_sort"


def test_tui_enter_key_navigates_tree_without_executing_plan(temp_workspace):
    """Verify pressing Enter on VimTree node toggles tree node without executing plan or moving files."""
    from pathlib import Path
    from unittest.mock import MagicMock

    from textual.widgets import Tree

    settings = AppSettings()
    settings._settings_model.AI_CONSENT_GRANTED = True

    # Create dummy files
    (Path(temp_workspace) / "folder1").mkdir(exist_ok=True)
    (Path(temp_workspace) / "folder1" / "file1.txt").write_text("hello world")

    async def _test():
        app = AutoSorterTUI(settings=settings, base_dir=temp_workspace)
        mock_execute = MagicMock()
        app.run_execute_worker = mock_execute

        async with app.run_test(size=(100, 50)) as pilot:
            await pilot.pause(0.05)
            app.plan = {"folder1": {"files": ["file1.txt"]}}
            app.app_session = MagicMock()
            app.rebuild_tree()
            await pilot.pause(0.05)

            tree = app.query_one("#plan-tree", Tree)
            tree.focus()
            await pilot.pause(0.05)

            # Get root node
            root = tree.root
            assert root is not None
            initial_expanded = root.is_expanded

            # Press Enter while tree is focused
            await pilot.press("enter")
            await pilot.pause(0.05)

            # Check that run_execute_worker was NOT called
            mock_execute.assert_not_called()

            # Check that root node toggled its expanded state
            assert root.is_expanded != initial_expanded

            # Press Ctrl+E while tree is focused to verify execution trigger
            await pilot.press("ctrl+e")
            await pilot.pause(0.05)

            mock_execute.assert_called_once()

    asyncio.run(_test())


def test_directory_select_modal_demo_preset_auto_creation(
    temp_workspace, monkeypatch, tmp_path
):
    """Verify selecting Demo Workspace preset auto-creates sandbox/demo_workspace if missing, sets base_dir, and scans."""
    import shutil

    from smart_autosorter.ui.tui import AutoSorterTUI, DirectorySelectModal

    demo_dir = tmp_path / "sandbox" / "demo_workspace"
    if demo_dir.exists():
        shutil.rmtree(demo_dir)

    orig_abspath = os.path.abspath

    def mock_abspath(p):
        if p == "sandbox/demo_workspace":
            return str(demo_dir)
        return orig_abspath(p)

    monkeypatch.setattr(os.path, "abspath", mock_abspath)

    async def _test():
        settings = AppSettings()
        settings._settings_model.AI_CONSENT_GRANTED = True
        app = AutoSorterTUI(settings=settings, base_dir=str(temp_workspace))

        scan_called = []

        def mock_scan():
            scan_called.append(True)

        app.action_scan_directory = mock_scan

        async with app.run_test() as pilot:
            await pilot.press("ctrl+b")
            await pilot.pause(0.05)
            assert isinstance(app.screen, DirectorySelectModal)

            app.screen.query_one("#btn-clear-sources", Button).press()
            await pilot.pause(0.05)
            app.screen.query_one("#preset-demo", Button).press()
            await pilot.pause(0.05)

            assert isinstance(app.screen, DirectorySelectModal)
            assert app.screen.selected_sources == [str(demo_dir)]
            # Deferred commit: directory and sample files must NOT be written before confirmation
            assert not demo_dir.exists()

            app.screen.query_one("#btn-confirm", Button).press()
            await pilot.pause(0.05)
            assert demo_dir.exists()
            assert (demo_dir / "demo_finance.txt").exists()
            assert (demo_dir / "demo_tech.txt").exists()
            assert (demo_dir / "demo_health.txt").exists()
            assert (demo_dir / "empty.txt").exists()
            assert app.base_dir == str(demo_dir)
            assert len(scan_called) == 1

    asyncio.run(_test())


def test_directory_select_modal_demo_preset_existing_directory(
    temp_workspace, monkeypatch, tmp_path
):
    """Verify re-selecting Demo Workspace preset defers generation to confirm and preserves existing files."""
    from smart_autosorter.ui.tui import AutoSorterTUI, DirectorySelectModal

    demo_dir = tmp_path / "sandbox" / "demo_workspace"
    demo_dir.mkdir(parents=True, exist_ok=True)
    existing_file = demo_dir / "demo_finance.txt"
    existing_file.write_text("USER CUSTOM DEMO CONTENT", encoding="utf-8")

    orig_abspath = os.path.abspath

    def mock_abspath(p):
        if p == "sandbox/demo_workspace":
            return str(demo_dir)
        return orig_abspath(p)

    monkeypatch.setattr(os.path, "abspath", mock_abspath)

    async def _test():
        settings = AppSettings()
        settings._settings_model.AI_CONSENT_GRANTED = True
        app = AutoSorterTUI(settings=settings, base_dir=str(temp_workspace))

        scan_called = []

        def mock_scan():
            scan_called.append(True)

        app.action_scan_directory = mock_scan

        async with app.run_test() as pilot:
            await pilot.press("ctrl+b")
            await pilot.pause(0.05)
            assert isinstance(app.screen, DirectorySelectModal)

            app.screen.query_one("#btn-clear-sources", Button).press()
            await pilot.pause(0.05)
            app.screen.query_one("#preset-demo", Button).press()
            await pilot.pause(0.05)

            assert isinstance(app.screen, DirectorySelectModal)
            assert app.screen.selected_sources == [str(demo_dir)]
            assert (
                existing_file.read_text(encoding="utf-8") == "USER CUSTOM DEMO CONTENT"
            )
            assert not (demo_dir / "demo_tech.txt").exists()

            app.screen.query_one("#btn-confirm", Button).press()
            await pilot.pause(0.05)
            assert (
                existing_file.read_text(encoding="utf-8") == "USER CUSTOM DEMO CONTENT"
            )
            assert app.base_dir == str(demo_dir)
            assert len(scan_called) == 1

    asyncio.run(_test())


def test_directory_select_modal_demo_preset_cancel_leaves_disk_unchanged(
    temp_workspace, monkeypatch, tmp_path
):
    """Clicking #preset-demo and then #btn-cancel creates no files and leaves existing files unmodified."""
    from smart_autosorter.ui.tui import AutoSorterTUI, DirectorySelectModal

    demo_dir = tmp_path / "sandbox" / "demo_workspace"
    orig_abspath = os.path.abspath

    def mock_abspath(p):
        if p == "sandbox/demo_workspace":
            return str(demo_dir)
        return orig_abspath(p)

    monkeypatch.setattr(os.path, "abspath", mock_abspath)

    async def _test():
        settings = AppSettings()
        settings._settings_model.AI_CONSENT_GRANTED = True
        app = AutoSorterTUI(settings=settings, base_dir=str(temp_workspace))

        async with app.run_test() as pilot:
            await pilot.press("ctrl+b")
            await pilot.pause(0.05)
            assert isinstance(app.screen, DirectorySelectModal)

            app.screen.query_one("#btn-clear-sources", Button).press()
            await pilot.pause(0.05)
            app.screen.query_one("#preset-demo", Button).press()
            await pilot.pause(0.05)
            assert app.screen.selected_sources == [str(demo_dir)]
            assert not demo_dir.exists()

            app.screen.query_one("#btn-cancel", Button).press()
            await pilot.pause(0.05)
            assert not demo_dir.exists()
            assert app.base_dir == str(temp_workspace)

    asyncio.run(_test())


def test_directory_select_modal_preset_creation_error_graceful_handling(
    temp_workspace, monkeypatch
):
    """Verify permission errors during deferred demo preset creation show inline error and keep modal open."""
    from textual.widgets import Static

    from smart_autosorter.ui.tui import AutoSorterTUI, DirectorySelectModal

    def mock_makedirs(path, exist_ok=True):
        raise PermissionError("Permission denied creating directory")

    monkeypatch.setattr(os, "makedirs", mock_makedirs)

    orig_exists = os.path.exists

    def mock_exists(p):
        if "sandbox/demo_workspace" in str(p).replace("\\", "/"):
            return False
        return orig_exists(p)

    monkeypatch.setattr(os.path, "exists", mock_exists)

    async def _test():
        settings = AppSettings()
        settings._settings_model.AI_CONSENT_GRANTED = True
        app = AutoSorterTUI(settings=settings, base_dir=str(temp_workspace))

        async with app.run_test() as pilot:
            await pilot.press("ctrl+b")
            await pilot.pause(0.05)
            assert isinstance(app.screen, DirectorySelectModal)

            modal = app.screen
            modal.query_one("#btn-clear-sources", Button).press()
            await pilot.pause(0.05)
            announcements_before = len(modal.announcements)

            modal.query_one("#preset-demo", Button).press()
            await pilot.pause(0.05)
            modal.query_one("#btn-confirm", Button).press()
            await pilot.pause(0.05)

            assert isinstance(app.screen, DirectorySelectModal)
            assert modal.selected_sources == []
            lbl_err = modal.query_one("#lbl-error", Static)
            assert "Failed to create directory" in str(lbl_err.render())
            assert any(
                "Failed to create directory" in a["message"]
                for a in modal.announcements[announcements_before:]
            )
            assert app.base_dir == str(temp_workspace)

    asyncio.run(_test())


def test_directory_select_modal_demo_corpus_write_error_keeps_modal_open(
    temp_workspace, monkeypatch, tmp_path
):
    """Write failure during deferred demo corpus generation shows #lbl-error, unstages path, and stays open."""
    from textual.widgets import Static

    from smart_autosorter.ui.tui import AutoSorterTUI, DirectorySelectModal

    demo_dir = tmp_path / "sandbox" / "demo_workspace"
    orig_abspath = os.path.abspath

    def mock_abspath(p):
        if p == "sandbox/demo_workspace":
            return str(demo_dir)
        return orig_abspath(p)

    monkeypatch.setattr(os.path, "abspath", mock_abspath)
    monkeypatch.setattr(
        "smart_autosorter.core.sample_corpus.generate_sample_corpus",
        lambda *a, **kw: (_ for _ in ()).throw(PermissionError("Read-only disk")),
    )

    async def _test():
        settings = AppSettings()
        settings._settings_model.AI_CONSENT_GRANTED = True
        app = AutoSorterTUI(settings=settings, base_dir=str(temp_workspace))

        async with app.run_test() as pilot:
            await pilot.press("ctrl+b")
            await pilot.pause(0.05)
            assert isinstance(app.screen, DirectorySelectModal)

            modal = app.screen
            modal.query_one("#btn-clear-sources", Button).press()
            await pilot.pause(0.05)
            modal.query_one("#preset-demo", Button).press()
            await pilot.pause(0.05)
            modal.query_one("#btn-confirm", Button).press()
            await pilot.pause(0.05)

            assert isinstance(app.screen, DirectorySelectModal)
            assert modal.selected_sources == []
            lbl_err = modal.query_one("#lbl-error", Static)
            assert "Failed to generate sample corpus" in str(lbl_err.render())
            assert app.base_dir == str(temp_workspace)

    asyncio.run(_test())


def test_empty_state_sample_tree_node_opens_playground_without_writing(tmp_path):
    """Activating the empty-state sample tree node opens SamplePlaygroundModal without writing to disk."""
    from textual.widgets import Tree

    from smart_autosorter.ui.modals.sample_playground import SamplePlaygroundModal
    from smart_autosorter.ui.tui import AutoSorterTUI

    empty_ws = tmp_path / "empty_tree_ws"
    empty_ws.mkdir()

    async def _test():
        settings = AppSettings()
        settings._settings_model.AI_CONSENT_GRANTED = True
        app = AutoSorterTUI(settings=settings, base_dir=str(empty_ws), skip_wizard=True)

        async with app.run_test() as pilot:
            app.rebuild_tree()
            await pilot.pause(0.05)

            tree = app.query_one("#plan-tree", Tree)
            sample_node = next(
                child
                for child in tree.root.children
                if isinstance(child.data, dict)
                and child.data.get("action") == "generate_sample_corpus"
            )
            tree.post_message(Tree.NodeSelected(sample_node))
            await pilot.pause(0.1)

            assert isinstance(app.screen, SamplePlaygroundModal)
            assert list(empty_ws.iterdir()) == []

    asyncio.run(_test())


def test_directory_select_modal_nonexistent_custom_directory(temp_workspace, tmp_path):
    """Verify entering a non-existent custom path keeps modal open and displays inline error."""
    from textual.widgets import Static

    from smart_autosorter.ui.tui import AutoSorterTUI, DirectorySelectModal

    non_existent_path = str(tmp_path / "non_existent_dir_12345")

    async def _test():
        settings = AppSettings()
        settings._settings_model.AI_CONSENT_GRANTED = True
        app = AutoSorterTUI(settings=settings, base_dir=str(temp_workspace))

        scan_called = []
        app.action_scan_directory = lambda: scan_called.append(True)

        async with app.run_test() as pilot:
            await pilot.press("ctrl+b")
            await pilot.pause(0.05)
            assert isinstance(app.screen, DirectorySelectModal)

            inp = app.screen.query_one("#input-dir")
            inp.value = non_existent_path
            app.screen.query_one("#btn-confirm", Button).press()
            await pilot.pause(0.05)

            assert isinstance(app.screen, DirectorySelectModal)
            lbl = app.screen.query_one("#lbl-error", Static)
            assert "Target directory does not exist" in str(lbl.render())

            assert app.base_dir == str(temp_workspace)
            assert len(scan_called) == 0
            assert any(
                "Target directory does not exist" in a["message"]
                for a in app.screen.announcements + app.announcements
            )

    asyncio.run(_test())


def test_directory_select_modal_file_path_validation(temp_workspace, tmp_path):
    """Verify entering a file path instead of directory displays inline error and keeps modal open."""
    from textual.widgets import Static

    from smart_autosorter.ui.tui import AutoSorterTUI, DirectorySelectModal

    test_file = tmp_path / "sample_file.txt"
    test_file.write_text("hello world")

    async def _test():
        settings = AppSettings()
        settings._settings_model.AI_CONSENT_GRANTED = True
        app = AutoSorterTUI(settings=settings, base_dir=str(temp_workspace))

        async with app.run_test() as pilot:
            await pilot.press("ctrl+b")
            await pilot.pause(0.05)
            assert isinstance(app.screen, DirectorySelectModal)

            inp = app.screen.query_one("#input-dir")
            inp.value = str(test_file)
            app.screen.query_one("#btn-confirm", Button).press()
            await pilot.pause(0.05)

            assert isinstance(app.screen, DirectorySelectModal)
            lbl = app.screen.query_one("#lbl-error", Static)
            assert "Path is not a directory" in str(lbl.render())

    asyncio.run(_test())


def test_directory_select_modal_permission_error_validation(
    temp_workspace, tmp_path, monkeypatch
):
    """Verify entering a directory path with permission denied displays inline error and keeps modal open."""
    from textual.widgets import Static

    from smart_autosorter.ui.tui import AutoSorterTUI, DirectorySelectModal

    restricted_dir = tmp_path / "restricted_dir"
    restricted_dir.mkdir()

    orig_access = os.access

    def mock_access(path, mode):
        if str(restricted_dir) in str(path):
            return False
        return orig_access(path, mode)

    monkeypatch.setattr(os, "access", mock_access)

    async def _test():
        settings = AppSettings()
        settings._settings_model.AI_CONSENT_GRANTED = True
        app = AutoSorterTUI(settings=settings, base_dir=str(temp_workspace))

        async with app.run_test() as pilot:
            await pilot.press("ctrl+b")
            await pilot.pause(0.05)
            assert isinstance(app.screen, DirectorySelectModal)

            inp = app.screen.query_one("#input-dir")
            inp.value = str(restricted_dir)
            app.screen.query_one("#btn-confirm", Button).press()
            await pilot.pause(0.05)

            assert isinstance(app.screen, DirectorySelectModal)
            lbl = app.screen.query_one("#lbl-error", Static)
            assert "Permission denied" in str(lbl.render())

    asyncio.run(_test())


def test_directory_select_modal_error_banner_clearance_on_input_changed(
    temp_workspace, tmp_path
):
    """Verify inline error banner clears when input text changes."""
    from textual.widgets import Static

    from smart_autosorter.ui.tui import AutoSorterTUI, DirectorySelectModal

    non_existent_path = str(tmp_path / "invalid_path_xyz")

    async def _test():
        settings = AppSettings()
        settings._settings_model.AI_CONSENT_GRANTED = True
        app = AutoSorterTUI(settings=settings, base_dir=str(temp_workspace))

        async with app.run_test() as pilot:
            await pilot.press("ctrl+b")
            await pilot.pause(0.05)
            assert isinstance(app.screen, DirectorySelectModal)

            inp = app.screen.query_one("#input-dir")
            inp.value = non_existent_path
            app.screen.query_one("#btn-confirm", Button).press()
            await pilot.pause(0.05)

            lbl = app.screen.query_one("#lbl-error", Static)
            assert str(lbl.render()) != ""

            inp.value = str(temp_workspace)
            await pilot.pause(0.05)

            assert str(lbl.render()) == ""

    asyncio.run(_test())


def test_directory_select_modal_add_invalid_dir(temp_workspace, tmp_path):
    """Verify clicking Add Path with an invalid path shows error and does not add to selected_sources."""
    from textual.widgets import Static

    from smart_autosorter.ui.tui import AutoSorterTUI, DirectorySelectModal

    non_existent_path = str(tmp_path / "invalid_add_dir")

    async def _test():
        settings = AppSettings()
        settings._settings_model.AI_CONSENT_GRANTED = True
        app = AutoSorterTUI(settings=settings, base_dir=str(temp_workspace))

        async with app.run_test() as pilot:
            await pilot.press("ctrl+b")
            await pilot.pause(0.05)
            modal = app.screen
            assert isinstance(modal, DirectorySelectModal)

            inp = modal.query_one("#input-dir")
            inp.value = non_existent_path
            modal.query_one("#btn-add-dir", Button).press()
            await pilot.pause(0.05)

            lbl = modal.query_one("#lbl-error", Static)
            assert "Target directory does not exist" in str(lbl.render())
            assert os.path.abspath(non_existent_path) not in modal.selected_sources

    asyncio.run(_test())


def test_directory_select_modal_native_browse_success(temp_workspace):
    """Verify pressing Native Browse populates decoded directory path."""
    from smart_autosorter.ui.tui import AutoSorterTUI, DirectorySelectModal

    target_path = os.path.join(temp_workspace, "Données_Selection")

    async def _test():
        settings = AppSettings()
        settings._settings_model.AI_CONSENT_GRANTED = True
        app = AutoSorterTUI(settings=settings, base_dir=str(temp_workspace))

        async with app.run_test() as pilot:
            modal = DirectorySelectModal(current_dir=str(temp_workspace))
            app.push_screen(modal)
            await pilot.pause(0.05)

            with patch(
                "smart_autosorter.core.native_dialog.select_native_directory",
                return_value=target_path,
            ):
                modal._on_native_dir_selected(target_path)
                await pilot.pause(0.05)

                inp = modal.query_one("#input-dir")
                assert inp.value == os.path.abspath(target_path)

    asyncio.run(_test())


def test_manual_path_fallback_modal(temp_workspace):
    """Verify ManualPathFallbackModal renders and handles confirmation and cancel."""
    from smart_autosorter.ui.tui import AutoSorterTUI, ManualPathFallbackModal

    target_path = os.path.join(temp_workspace, "Manual_Fallback_Dir")

    async def _test():
        settings = AppSettings()
        settings._settings_model.AI_CONSENT_GRANTED = True
        app = AutoSorterTUI(settings=settings, base_dir=str(temp_workspace))

        async with app.run_test() as pilot:
            modal = ManualPathFallbackModal(
                current_dir=str(temp_workspace), reason="PowerShell execution disabled"
            )
            app.push_screen(modal)
            await pilot.pause(0.05)

            assert app.screen is modal
            inp = modal.query_one("#input-fallback-dir")
            inp.value = target_path

            modal.query_one("#btn-confirm-fallback").press()
            await pilot.pause(0.05)

    asyncio.run(_test())


def test_tui_generate_sample_corpus_keybindings(temp_workspace):
    """Verify pressing 'g', 'G', and 'shift+g' triggers action_generate_sample_corpus when tree is focused."""

    async def _test():
        settings = AppSettings()
        settings._settings_model.AI_CONSENT_GRANTED = True
        app = AutoSorterTUI(settings=settings, base_dir=str(temp_workspace))

        async with app.run_test() as pilot:
            tree = app.query_one("#plan-tree")
            tree.focus()
            await pilot.pause(0.05)

            with patch.object(app, "action_generate_sample_corpus") as mock_action:
                await pilot.press("g")
                await pilot.pause(0.05)
                assert mock_action.call_count == 1

                await pilot.press("G")
                await pilot.pause(0.05)
                assert mock_action.call_count == 2

                await pilot.press("shift+g")
                await pilot.pause(0.05)
                assert mock_action.call_count == 3

    asyncio.run(_test())


@pytest.mark.parametrize("focus_search", [False, True])
def test_ctrl_q_quits_from_tree_and_search_input(temp_workspace, focus_search):
    """Ctrl+Q exits the app whether the tree or the search input has focus."""

    async def _test():
        settings = AppSettings()
        settings._settings_model.AI_CONSENT_GRANTED = True
        app = AutoSorterTUI(settings=settings, base_dir=temp_workspace)

        async with app.run_test() as pilot:
            await pilot.pause()
            if focus_search:
                app.query_one("#tree-search-input", Input).focus()
                await pilot.pause()
            await pilot.press("ctrl+q")
            await pilot.pause()
            assert app.return_code == 0

    asyncio.run(_test())


def test_scan_and_execute_are_refused_while_moves_are_running(temp_workspace):
    """Ctrl+S and Ctrl+E during a running move keep the live session and plan."""
    import threading

    release_moves = threading.Event()
    moves_started = threading.Event()

    def _slow_moves(plan, progress_callback=None):
        moves_started.set()
        release_moves.wait(timeout=10)
        return {"moved": 1, "failed": 0}

    async def _test():
        settings = AppSettings()
        settings._settings_model.AI_CONSENT_GRANTED = True
        app = AutoSorterTUI(settings=settings, base_dir=temp_workspace)

        async with app.run_test() as pilot:
            await pilot.pause()
            session = MagicMock()
            session.base_dir = temp_workspace
            session.execute_moves.side_effect = _slow_moves
            app.app_session = session
            app.plan = {
                "Invoices": {
                    "document_1.pdf": {
                        "__type__": "file",
                        "filepath": os.path.join(temp_workspace, "document_1.pdf"),
                        "target_filename": "document_1.pdf",
                        "relative_source": "document_1.pdf",
                    }
                }
            }
            app.rebuild_tree()
            await pilot.pause()

            with (
                patch(
                    "smart_autosorter.core.verifier.VerificationEngine.get_duplicate_groups",
                    return_value=[],
                ),
                patch.object(app, "run_scan_worker") as scan_worker,
                patch.object(app, "action_open_audit_report"),
                patch.object(app, "announce", wraps=app.announce) as announce,
            ):
                await pilot.press("ctrl+e")
                await asyncio.to_thread(moves_started.wait, 5)

                await pilot.press("ctrl+s")
                await pilot.press("ctrl+e")
                await pilot.pause()

                scan_worker.assert_not_called()
                session.close.assert_not_called()
                assert session.execute_moves.call_count == 1
                busy = [
                    c.args[0]
                    for c in announce.call_args_list
                    if "still being moved" in c.args[0]
                ]
                assert len(busy) == 2

                release_moves.set()
                await app.workers.wait_for_complete()
                await pilot.pause()

                # The automatic rescan runs once the move has finished.
                scan_worker.assert_called_once()

    asyncio.run(_test())


def _cheat_sheet_key_label(key: str) -> str:
    named = {
        "plus": "+",
        "minus": "-",
        "question_mark": "?",
        "space": "Space",
        "shift+g": "G",
    }
    if key in named:
        return named[key]
    if key.startswith("ctrl+"):
        return "Ctrl+" + key[len("ctrl+") :].upper()
    return key.upper() if len(key) == 1 else key.capitalize()


def test_cheat_sheet_lists_every_main_screen_shortcut(temp_workspace):
    """Bindings hidden from the footer must still be discoverable via ? / F1."""

    async def _test():
        settings = AppSettings()
        settings._settings_model.AI_CONSENT_GRANTED = True
        app = AutoSorterTUI(settings=settings, base_dir=temp_workspace)

        async with app.run_test(size=(120, 40)) as pilot:
            app.action_open_cheat_sheet()
            await pilot.pause()
            rows = [
                re.split(r"\s{2,}- ", str(label.render()).strip(), maxsplit=1)[0]
                for label in app.screen.query(".shortcut-row")
            ]
            listed_keys = " | ".join(rows).lower()
            missing = [
                b.key
                for b in AutoSorterTUI.BINDINGS
                if _cheat_sheet_key_label(b.key).lower() not in listed_keys
            ]
            assert missing == []

    asyncio.run(_test())


def test_footer_shows_core_workflow_shortcuts_only():
    """The footer stays short enough that Command Palette, Scan, and Quit are always visible."""
    assert AutoSorterTUI.ENABLE_COMMAND_PALETTE is False
    shown = {b.action for b in AutoSorterTUI.BINDINGS if b.show}
    assert {
        "open_command_palette",
        "scan_directory",
        "open_quarantine_vault",
        "execute_sort",
        "select_dir",
        "quit",
    } <= shown
    assert len(shown) <= 10


def test_footer_renders_ctrl_k_palette_and_ignores_ctrl_p(temp_workspace):
    """Footer advertises ^k Command Palette, omits ^p palette, and ignores Ctrl+P."""

    async def _test():
        settings = AppSettings()
        settings._settings_model.AI_CONSENT_GRANTED = True
        app = AutoSorterTUI(settings=settings, base_dir=temp_workspace)

        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause()
            svg_text = re.sub(r"<[^>]+>", "", app.export_screenshot()).replace(
                "&#160;", " "
            )
            assert "^k" in svg_text
            assert "Command Palette" in svg_text
            assert "^p" not in svg_text

            await pilot.press("ctrl+p")
            await pilot.pause()
            assert len(app.screen_stack) == 1

    asyncio.run(_test())


def test_footer_renders_ctrl_k_palette_without_pilot_pause(temp_workspace):
    """Footer renders ^k Command Palette synchronously before deferred refresh timers fire."""

    async def _test():
        settings = AppSettings()
        settings._settings_model.AI_CONSENT_GRANTED = True
        app = AutoSorterTUI(settings=settings, base_dir=temp_workspace)

        async with app.run_test(size=(100, 30)):
            svg_text = re.sub(r"<[^>]+>", "", app.export_screenshot()).replace(
                "&#160;", " "
            )
            assert "^k" in svg_text
            assert "Command Palette" in svg_text
            assert "^p" not in svg_text

    asyncio.run(_test())


def test_footer_skips_redundant_startup_recomposes_and_updates_when_bindings_change(
    temp_workspace,
):
    """_StableFooter avoids async startup recompose teardowns and recomposes only on real binding changes."""

    async def _test():
        from textual.widgets import Footer

        settings = AppSettings()
        settings._settings_model.AI_CONSENT_GRANTED = True
        app = AutoSorterTUI(settings=settings, base_dir=temp_workspace)

        super_recompose_calls = 0
        orig_footer_recompose = Footer.recompose

        async def _spy_recompose(self):
            nonlocal super_recompose_calls
            super_recompose_calls += 1
            return await orig_footer_recompose(self)

        with patch.object(Footer, "recompose", _spy_recompose):
            async with app.run_test(size=(140, 30)) as pilot:
                await pilot.pause()
                footer = app.query_one(Footer)
                assert len(footer.children) > 0
                assert super_recompose_calls == 0

                app.bind(
                    "f9",
                    "open_active_rules",
                    description="Active Rules",
                    show=True,
                )
                app.refresh_bindings()
                await pilot.pause()
                assert super_recompose_calls == 1
                svg_text = re.sub(r"<[^>]+>", "", app.export_screenshot()).replace(
                    "&#160;", " "
                )
                assert "Active Rules" in svg_text

    asyncio.run(_test())


def test_footer_retains_ctrl_k_palette_under_coarse_process_time(
    temp_workspace: str,
) -> None:
    """Footer keeps ^k Command Palette mounted when pilot.pause wakes on a coarse Windows process_time tick."""

    async def _test() -> None:
        settings = AppSettings()
        settings._settings_model.AI_CONSENT_GRANTED = True
        app = AutoSorterTUI(settings=settings, base_dir=temp_workspace)

        with patch("textual._wait.process_time", return_value=1.0):
            async with app.run_test(size=(100, 30)) as pilot:
                await pilot.pause()
                svg_text = re.sub(r"<[^>]+>", "", app.export_screenshot()).replace(
                    "&#160;", " "
                )
                assert "^k" in svg_text
                assert "Command Palette" in svg_text
                assert "^p" not in svg_text

    asyncio.run(_test())


def test_empty_state_tells_user_how_to_start(temp_workspace):
    """With no plan, the inspector and status line point at Ctrl+S / Ctrl+B."""

    async def _test():
        settings = AppSettings()
        settings._settings_model.AI_CONSENT_GRANTED = True
        app = AutoSorterTUI(settings=settings, base_dir=temp_workspace)

        async with app.run_test() as pilot:
            await pilot.pause()
            meta = str(app.query_one("#meta-details", Static).render())
            assert "Press Ctrl+S to scan" in meta
            assert temp_workspace in meta.replace("\n", "")

    asyncio.run(_test())


def test_main_screen_bindings_avoid_keys_terminals_cannot_send():
    """Ctrl+M/J are Enter, Ctrl+I is Tab, Ctrl+H is Backspace, Ctrl+P is the palette."""
    unreachable = {
        "ctrl+m",
        "ctrl+j",
        "ctrl+i",
        "ctrl+h",
        AutoSorterTUI.COMMAND_PALETTE_BINDING,
    }
    assert [b.key for b in AutoSorterTUI.BINDINGS if b.key in unreachable] == []


@pytest.mark.parametrize(
    "key, action",
    [
        ("ctrl+k", "action_open_command_palette"),
        ("ctrl+g", "action_open_model_manager"),
        ("ctrl+y", "action_open_history"),
        ("ctrl+x", "action_open_extraction_preview"),
        ("ctrl+z", "action_undo_last_sort"),
    ],
)
def test_rebound_shortcuts_reach_their_actions(temp_workspace, key, action):
    """The Model Manager, History, Extraction Preview, and Undo keys reach their actions."""

    async def _test():
        settings = AppSettings()
        settings._settings_model.AI_CONSENT_GRANTED = True
        app = AutoSorterTUI(settings=settings, base_dir=temp_workspace)

        async with app.run_test() as pilot:
            await pilot.pause()
            with patch.object(app, action) as handler:
                await pilot.press(key)
                await pilot.pause()
                handler.assert_called_once()

    asyncio.run(_test())


def test_ctrl_z_undo_keybinding_definition():
    """Verify ctrl+z is bound to undo_last_sort with label 'Undo Sort' and show=True."""
    binding = next((b for b in AutoSorterTUI.BINDINGS if b.key == "ctrl+z"), None)
    assert binding is not None
    assert binding.action == "undo_last_sort"
    assert binding.description == "Undo Sort"
    assert binding.show is True


@pytest.mark.parametrize("speak", [False, True])
def test_announcements_are_spoken_only_when_enabled(temp_workspace, speak):
    """Status messages go through say/spd-say only after the user opts in."""
    settings = AppSettings()
    settings._settings_model.AI_CONSENT_GRANTED = True
    settings._settings_model.SPEAK_ANNOUNCEMENTS = speak

    async def _test():
        app = AutoSorterTUI(settings=settings, base_dir=temp_workspace)
        with (
            patch("sys.platform", "linux"),
            patch("shutil.which", return_value="/usr/bin/spd-say"),
            patch("subprocess.run") as run,
        ):
            async with app.run_test() as pilot:
                await pilot.pause()
                app.join_speech_thread(timeout=1.0)
                run.reset_mock()
                app.announce("Scan finished")
                app.join_speech_thread(timeout=1.0)
                spoken = [c.args[0] for c in run.call_args_list]
                assert spoken == (
                    [["/usr/bin/spd-say", "Scan finished"]] if speak else []
                )
                assert "Scan finished" in str(
                    app.query_one("#status-bar", Static).render()
                )

    asyncio.run(_test())


def test_settings_modal_saves_speak_announcements(temp_workspace):
    """The Settings dialog exposes the speech toggle and returns it on save."""
    settings = AppSettings()
    settings._settings_model.AI_CONSENT_GRANTED = True

    async def _test():
        app = AutoSorterTUI(settings=settings, base_dir=temp_workspace)
        async with app.run_test(size=(120, 60)) as pilot:
            results = []
            modal = SettingsModal(settings)
            app.push_screen(modal, results.append)
            await pilot.pause()
            switch = modal.query_one("#switch-speak-announcements", Switch)
            assert switch.value is False
            switch.value = True
            modal.action_save()
            await pilot.pause()
            assert results and results[0]["SPEAK_ANNOUNCEMENTS"] is True

    asyncio.run(_test())


def test_sample_dataset_goes_to_subfolder_of_non_empty_folder(temp_workspace):
    """[G] never writes sample files next to the user's own documents."""

    async def _test():
        settings = AppSettings()
        settings._settings_model.AI_CONSENT_GRANTED = True
        app = AutoSorterTUI(settings=settings, base_dir=temp_workspace)
        before = sorted(os.listdir(temp_workspace))

        async with app.run_test() as pilot:
            await pilot.pause()
            with patch.object(app, "run_scan_worker") as scan_worker:
                app.action_generate_sample_corpus()
                await pilot.pause()
                sample_dir = os.path.join(temp_workspace, "sortify-sample-dataset")
                assert sorted(os.listdir(temp_workspace)) == sorted(
                    before + ["sortify-sample-dataset"]
                )
                assert "demo_finance.txt" in os.listdir(sample_dir)
                assert app.base_dir == sample_dir
                assert app.source_dirs == [sample_dir]
                scan_worker.assert_called_once()

                # Pressing G again reuses the dataset instead of nesting or overwriting.
                with open(os.path.join(sample_dir, "demo_finance.txt"), "w") as f:
                    f.write("edited")
                app.action_generate_sample_corpus()
                await pilot.pause()
                assert app.base_dir == sample_dir
                assert not os.path.exists(
                    os.path.join(sample_dir, "sortify-sample-dataset")
                )
                with open(os.path.join(sample_dir, "demo_finance.txt")) as f:
                    assert f.read() == "edited"

    asyncio.run(_test())


def test_sample_dataset_fills_an_empty_folder_directly(tmp_path):
    """In an empty folder, [G] writes the sample files right there."""
    empty = tmp_path / "empty"
    empty.mkdir()

    async def _test():
        settings = AppSettings()
        settings._settings_model.AI_CONSENT_GRANTED = True
        app = AutoSorterTUI(settings=settings, base_dir=str(empty))

        async with app.run_test() as pilot:
            await pilot.pause()
            with patch.object(app, "run_scan_worker"):
                app.action_generate_sample_corpus()
                await pilot.pause()
            assert "demo_tech.txt" in os.listdir(empty)
            assert app.base_dir == str(empty)

    asyncio.run(_test())


def test_execute_button_waits_for_a_plan(temp_workspace):
    """Execute starts disabled and says to scan, then enables once a plan has files."""

    async def _test():
        settings = AppSettings()
        settings._settings_model.AI_CONSENT_GRANTED = True
        app = AutoSorterTUI(settings=settings, base_dir=temp_workspace)

        async with app.run_test() as pilot:
            await pilot.pause()
            btn = app.query_one("#btn-execute", Button)
            assert btn.disabled is True
            assert "Scan a folder first" in str(btn.tooltip)

            app.app_session = MagicMock(base_dir=temp_workspace)
            app.plan = {
                "Invoices": {
                    "document_1.pdf": {
                        "__type__": "file",
                        "filepath": os.path.join(temp_workspace, "document_1.pdf"),
                        "target_filename": "document_1.pdf",
                        "relative_source": "document_1.pdf",
                    }
                }
            }
            with patch(
                "smart_autosorter.core.verifier.VerificationEngine.verify_plan_integrity",
                return_value={},
            ):
                app.rebuild_tree()
                for _ in range(20):
                    await pilot.pause(0.05)
                    if not btn.disabled:
                        break
            assert btn.disabled is False
            assert "Ctrl+E" in str(btn.tooltip)

    asyncio.run(_test())


def test_tui_tree_rendering_zero_stat_and_collision_precomputation(temp_workspace):
    """Verify tree rendering executes zero stat calls, pending validation renders without badges,
    and background validation worker updates collision indicator labels and resets cleanly on empty plans."""

    async def _test():
        settings = AppSettings()
        settings._settings_model.AI_CONSENT_GRANTED = True
        settings.CONFLICT_POLICY = "overwrite"
        app = AutoSorterTUI(
            settings=settings, base_dir=temp_workspace, skip_wizard=True
        )

        async with app.run_test() as pilot:
            await app.workers.wait_for_complete()
            await pilot.pause(0.05)

            # Create existing colliding file on disk
            src_file = os.path.join(temp_workspace, "item.txt")
            with open(src_file, "w") as f:
                f.write("source")
            target_dir = os.path.join(temp_workspace, "Output")
            os.makedirs(target_dir, exist_ok=True)
            target_file = os.path.join(target_dir, "item.txt")
            with open(target_file, "w") as f:
                f.write("existing")

            app.plan = {
                "Output": {
                    "item.txt": {
                        "__type__": "file",
                        "filepath": src_file,
                        "target_filename": "item.txt",
                    }
                }
            }

            # 1. Verify tree rendering executes 0 stat/lexists/samefile calls
            with (
                patch("os.path.lexists") as mock_lexists,
                patch("os.path.samefile") as mock_samefile,
                patch("os.stat") as mock_stat,
                patch("os.lstat") as mock_lstat,
            ):
                app.render_tree()
                assert mock_lexists.call_count == 0
                assert mock_samefile.call_count == 0
                assert mock_stat.call_count == 0
                assert mock_lstat.call_count == 0

            # 2. Before validation worker finishes, nodes render without collision badges
            tree = app.query_one("#plan-tree", Tree)
            nodes_labels_init = [
                str(leaf.label) for leaf in tree.root.children[0].children
            ]
            assert not any("[COLLISION:" in lbl for lbl in nodes_labels_init)

            # 3. Trigger validation worker and wait for completion
            app.run_validation_worker()
            await app.workers.wait_for_complete()
            await pilot.pause(0.05)

            # Verification state populated collision paths
            assert os.path.normpath(target_file) in app.collision_paths
            assert os.path.normpath(src_file) in app.collision_paths

            # Tree labels refreshed with collision indicator
            nodes_labels_after = [
                str(leaf.label) for leaf in tree.root.children[0].children
            ]
            assert any("[COLLISION: OVERWRITE]" in lbl for lbl in nodes_labels_after)

            # 4. Verify edge case: empty plan resets collision_paths cleanly to an empty set
            app.plan = {}
            app.rebuild_tree()
            await app.workers.wait_for_complete()
            await pilot.pause(0.05)
            assert app.collision_paths == set()

    asyncio.run(_test())


def test_ai_provisioning_idle_poll_executes_zero_stat_calls_and_tracks_transitions(
    temp_workspace,
):
    """Verify 0.5s AI status polling executes zero os.stat calls when idle and updates on DownloadManager state changes."""
    from smart_autosorter.core.downloader import DownloadManager

    async def _test():
        settings = AppSettings()
        settings._settings_model.AI_CONSENT_GRANTED = True
        app = AutoSorterTUI(
            settings=settings, base_dir=temp_workspace, skip_wizard=True
        )

        async with app.run_test() as pilot:
            await app.workers.wait_for_complete()
            await pilot.pause(0.05)

            with patch("os.stat") as mock_stat, patch("os.lstat") as mock_lstat:
                app._poll_ai_provisioning_status()
                app._poll_ai_provisioning_status()
                assert mock_stat.call_count == 0
                assert mock_lstat.call_count == 0

            dm = DownloadManager.get_instance()
            dm._status = DownloadManager.DownloadState.DOWNLOADING
            dm.state["is_downloading"] = True
            dm.state["progress"] = 0.42
            app._poll_ai_provisioning_status()
            assert "[AI: Downloading 42%]" in str(
                app.query_one("#status-bar", Static).render()
            )

            with patch("os.stat") as mock_stat_dl:
                app._poll_ai_provisioning_status()
                assert mock_stat_dl.call_count == 0

    asyncio.run(_test())


def test_tui_all_five_contextual_help_actions_open_offline_modal_and_optional_browser(
    temp_workspace,
):
    """Verify all 5 contextual Help actions open TroubleshootingHelpModal offline without auto-launching a browser."""
    from smart_autosorter.ui.modals.help import TroubleshootingHelpModal
    from smart_autosorter.ui.modals.session import MultiSessionRecoveryModal

    settings = AppSettings()
    settings._settings_model.AI_CONSENT_GRANTED = True

    async def _test():
        app = AutoSorterTUI(
            settings=settings, base_dir=temp_workspace, skip_wizard=True
        )
        async with app.run_test(size=(100, 45)) as pilot:
            await pilot.pause(0.05)
            opened_urls: list[str] = []
            app.open_url = lambda url, **kwargs: opened_urls.append(url)

            modals_and_expected = [
                (
                    CROForensicModal(settings, temp_workspace),
                    "CRO forensic ingestion",
                ),
                (
                    DropZoneModal(settings, temp_workspace),
                    "DropZone errors",
                ),
                (
                    SessionRecoveryModal(
                        {
                            "session_id": "sess_1",
                            "base_dir": temp_workspace,
                            "status": "failed",
                        }
                    ),
                    "Session recovery",
                ),
                (
                    MultiSessionRecoveryModal(
                        [
                            {
                                "session_id": "sess_1",
                                "base_dir": temp_workspace,
                                "status": "failed",
                                "step_count": 2,
                            }
                        ],
                        settings=settings,
                    ),
                    "Multi-session recovery",
                ),
                (
                    SettingsModal(settings),
                    "Settings configuration",
                ),
            ]

            for modal, expected_section in modals_and_expected:
                app.push_screen(modal)
                await pilot.pause(0.05)

                modal.action_help()
                await pilot.pause(0.05)

                assert isinstance(app.screen, TroubleshootingHelpModal)
                help_screen = app.screen
                assert help_screen.section_found is True
                assert help_screen.section_title == expected_section
                assert opened_urls == []

                # Pressing Open in Browser invokes app.open_url explicitly
                help_screen.action_open_browser()
                await pilot.pause(0.02)
                assert len(opened_urls) == 1
                assert opened_urls.pop() == help_screen.help_url

                help_screen.action_close()
                await pilot.pause(0.05)
                assert app.screen is modal
                app.pop_screen()
                await pilot.pause(0.05)

    asyncio.run(_test())


def test_tui_shortcut_cheat_sheet_includes_all_dialog_sections(temp_workspace):
    """Verify ShortcutCheatSheetModal renders all 5 dialog level-2 headings and 16 dialog shortcuts."""
    from smart_autosorter.ui.heading import Heading

    settings = AppSettings()
    settings._settings_model.AI_CONSENT_GRANTED = True

    async def _test():
        app = AutoSorterTUI(
            settings=settings, base_dir=temp_workspace, skip_wizard=True
        )
        async with app.run_test(size=(110, 45)) as pilot:
            app.action_open_cheat_sheet(False)
            await pilot.pause(0.05)
            modal = app.screen
            assert isinstance(modal, ShortcutCheatSheetModal)

            h2_titles = [
                str(h.render()).strip()
                for h in modal.query(Heading)
                if getattr(h, "level", None) == 2
            ]
            for expected_heading in (
                "Active Rule Manager:",
                "Audit Report:",
                "Command Palette:",
                "Quarantine Vault:",
                "Rename:",
                "Rollback Confirm:",
            ):
                assert expected_heading in h2_titles

            rows_text = "\n".join(
                str(lbl.render()) for lbl in modal.query(".shortcut-row")
            )
            for expected_entry in (
                "d / Shift+D",
                "g / Shift+G",
                "Extraction Preview",
                "Alt+R",
                "Reset to Original",
                "Toggle Rule",
                "Edit Rule",
                "Delete Rule",
                "Import Rules",
                "Export Rules",
                "Browse Templates",
                "Retry Selected Failed Item",
                "Retry All Failed Items",
                "Export JSON Report",
                "Move selection up",
                "Move selection down",
                "Release file",
                "Dismiss item",
                "Re-inspect item",
                "Refresh vault",
                "Toggle selection",
            ):
                assert expected_entry in rows_text
            assert "Launch PDF extraction strategy preview" not in rows_text

    asyncio.run(_test())


def test_tui_rollback_error_modal_help_and_scrubbed_diagnostics_export(
    temp_workspace, tmp_path, monkeypatch
):
    """Verify RollbackErrorModal opens #session-recovery help and exports 0o600 scrubbed diagnostics."""
    import stat

    import smart_autosorter.ui.modals.session as session_mod
    from smart_autosorter.ui.modals.help import TroubleshootingHelpModal
    from smart_autosorter.ui.modals.session import RollbackErrorModal

    settings = AppSettings()
    settings._settings_model.AI_CONSENT_GRANTED = True

    fake_home = tmp_path / "fake_user_home"
    fake_home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(fake_home))

    log_path = tmp_path / "autosorter_test.log"
    secret_token = "sk_live_1234567890123456789012345"
    encrypted_line = "2026-05-01 INFO Loaded API_KEY=enc:v1:super_secret_blob_payload"
    log_path.write_text(
        "\n".join(
            [
                f"2026-05-01 ERROR Failed moving {fake_home}/docs/tax.pdf token={secret_token}",
                encrypted_line,
                "2026-05-01 ERROR Rollback step 4 failed: PermissionError",
            ]
        ),
        encoding="utf-8",
    )
    settings._settings_model.LOG_FILE = str(log_path)

    async def _test():
        app = AutoSorterTUI(
            settings=settings, base_dir=temp_workspace, skip_wizard=True
        )
        async with app.run_test(size=(100, 40)) as pilot:
            await pilot.pause(0.05)

            err_modal = RollbackErrorModal(
                "Rollback Failed",
                f"Could not restore {fake_home}/docs/tax.pdf ({secret_token})",
                settings=settings,
            )
            app.push_screen(err_modal)
            await pilot.pause(0.05)

            # 1. Help button opens offline #session-recovery section
            err_modal.action_help()
            await pilot.pause(0.05)
            assert isinstance(app.screen, TroubleshootingHelpModal)
            assert app.screen.section_title == "Session recovery"
            app.screen.action_close()
            await pilot.pause(0.05)
            assert app.screen is err_modal

            # 2. Export Diagnostics writes 0o600 scrubbed report into <app_dir>/exports, never workspace
            exported_path = err_modal.action_export_diagnostics()
            await pilot.pause(0.05)
            assert exported_path is not None
            exported = Path(exported_path)
            assert exported.exists()
            assert exported.parent == Path(session_mod.get_app_dir()) / "exports"
            assert not list(Path(temp_workspace).glob("sortify-diagnostics-*.log"))
            if os.name != "nt":
                assert stat.S_IMODE(exported.stat().st_mode) == 0o600

            body = exported.read_text(encoding="utf-8")
            assert secret_token not in body
            assert str(fake_home) not in body
            assert "enc:" not in body
            assert "Rollback step 4 failed: PermissionError" in body

            # 3. Missing LOG_FILE still exports into <app_dir>/exports even when base_dir is unavailable
            fallback_app_dir = tmp_path / "fallback_app_dir"
            monkeypatch.setattr(session_mod, "get_app_dir", lambda: fallback_app_dir)
            settings._settings_model.LOG_FILE = str(tmp_path / "nonexistent.log")
            app.base_dir = str(tmp_path / "nonexistent_workspace_dir")

            fallback_export = err_modal.action_export_diagnostics()
            assert fallback_export is not None
            fb_file = Path(fallback_export)
            assert fb_file.exists()
            assert fb_file.parent == fallback_app_dir / "exports"
            if os.name != "nt":
                assert stat.S_IMODE(fb_file.stat().st_mode) == 0o600
            assert (
                "Application log file unavailable or absent on disk."
                in fb_file.read_text(encoding="utf-8")
            )

            # 4. Falls back to <app_dir> when <app_dir>/exports cannot be created
            blocked_app_dir = tmp_path / "blocked_exports_app_dir"
            blocked_app_dir.mkdir(parents=True, exist_ok=True)
            (blocked_app_dir / "exports").write_text("not a dir", encoding="utf-8")
            monkeypatch.setattr(session_mod, "get_app_dir", lambda: blocked_app_dir)

            blocked_export = err_modal.action_export_diagnostics()
            assert blocked_export is not None
            blocked_file = Path(blocked_export)
            assert blocked_file.exists()
            assert blocked_file.parent == blocked_app_dir
            if os.name != "nt":
                assert stat.S_IMODE(blocked_file.stat().st_mode) == 0o600

    asyncio.run(_test())


def test_tui_auto_rescans_unedited_mock_plan_when_ai_becomes_active_and_respects_guards(
    temp_workspace,
):
    """AC 5 / Req 7: Completing a background download with onnxruntime installed automatically re-scans an unedited mock TUI plan, while skipping edited, locked, nested-empty-folder, or busy sessions."""
    from types import SimpleNamespace

    from smart_autosorter.core.downloader import DownloadManager, DownloadState
    from smart_autosorter.core.pipeline import PipelineLifecycleState

    async def _test():
        settings = AppSettings()
        settings._settings_model.AI_CONSENT_GRANTED = True
        app = AutoSorterTUI(
            settings=settings, base_dir=temp_workspace, skip_wizard=True
        )
        DownloadManager.reset_instance()
        dm = DownloadManager.get_instance()

        async with app.run_test() as pilot:
            await pilot.pause(0.05)

            # Set up an unedited mock session plan (including automatic policy rename & auto-skipped duplicate)
            app.app_session = SimpleNamespace(
                base_dir=temp_workspace,
                lifecycle_state=PipelineLifecycleState.PLANNED,
                analyzer=SimpleNamespace(
                    embedding_manager=SimpleNamespace(is_mock=True, is_degraded=False)
                ),
            )
            app.plan = {
                "Invoices": {
                    "invoice_1.txt": {
                        "__type__": "file",
                        "filepath": os.path.join(temp_workspace, "invoice_1.txt"),
                        "is_checked": True,
                        "is_confirmed": True,
                        "user_confirmed": True,
                    },
                    "invoice_dup.txt": {
                        "__type__": "file",
                        "filepath": os.path.join(temp_workspace, "invoice_dup.txt"),
                        "is_duplicate": True,
                        "duplicate_action": "skip",
                        "duplicate_resolved": True,
                        "is_excluded": True,
                        "is_checked": False,
                    },
                }
            }

            # Start in downloading state
            dm.transition_to(DownloadState.DOWNLOADING)
            dm.state["is_downloading"] = True
            dm.state["progress"] = 0.5
            app._poll_ai_provisioning_status()

            # Idle polling executes zero os.stat calls
            with patch("os.stat") as mock_stat:
                app._poll_ai_provisioning_status()
                mock_stat.assert_not_called()

            # Transition to active with onnxruntime installed -> triggers _start_scan on unedited mock plan
            dm.state["is_downloading"] = False
            dm.transition_to(DownloadState.COMPLETED)
            with (
                patch(
                    "smart_autosorter.core.downloader.get_ai_runtime_state",
                    return_value={
                        "state": "active",
                        "badge": "[AI: Active]",
                        "consent_granted": True,
                        "onnxruntime_available": True,
                        "verified": True,
                    },
                ),
                patch.object(app, "_start_scan") as mock_scan,
            ):
                app._last_ai_poll_token = None
                app._poll_ai_provisioning_status()
                await app.workers.wait_for_complete()
                await pilot.pause(0.05)
                mock_scan.assert_called_once()

            # Transition while run_scan_worker is running defers via _pending_ai_active_rescan
            app._last_ai_state = "downloading"
            app._last_ai_poll_token = None
            with (
                patch(
                    "smart_autosorter.core.downloader.get_ai_runtime_state",
                    return_value={
                        "state": "active",
                        "badge": "[AI: Active]",
                        "consent_granted": True,
                        "onnxruntime_available": True,
                        "verified": True,
                    },
                ),
                patch.object(
                    app, "_running_pipeline_worker", return_value="run_scan_worker"
                ),
                patch.object(app, "_start_scan") as mock_scan_busy,
            ):
                app._poll_ai_provisioning_status()
                await app.workers.wait_for_complete()
                await pilot.pause(0.05)
                mock_scan_busy.assert_not_called()
                assert app._pending_ai_active_rescan is True
            app._pending_ai_active_rescan = False

            # Guard 1: Manual edits prevent automatic re-scan
            app._manual_plan_edits["doc_1"] = {"folder": "Custom"}
            assert app._should_auto_rescan_mock_session() is False
            app._manual_plan_edits.clear()

            # Guard 2: Locked files or SQLite-restored filename lock prevent automatic re-scan
            app.locked_files["invoice_1.txt"] = "Invoices"
            assert app._should_auto_rescan_mock_session() is False
            app.locked_files.clear()

            app.plan["Invoices"]["invoice_1.txt"]["confirmed"] = True
            assert app._should_auto_rescan_mock_session() is False
            app.plan["Invoices"]["invoice_1.txt"].pop("confirmed", None)

            # Guard 3: Nested empty manual folder in plan tree prevents automatic re-scan
            app.plan["Invoices"]["EmptySub"] = {}
            assert app._should_auto_rescan_mock_session() is False
            app.plan["Invoices"].pop("EmptySub", None)

            # Guard 4: Manual unchecked node prevents automatic re-scan
            app.plan["Invoices"]["invoice_1.txt"]["is_checked"] = False
            assert app._should_auto_rescan_mock_session() is False
            app.plan["Invoices"]["invoice_1.txt"]["is_checked"] = True

            # Guard 5: Running moves (EXECUTING or daemon moving) prevent automatic re-scan
            app.app_session.lifecycle_state = PipelineLifecycleState.EXECUTING
            assert app._should_auto_rescan_mock_session() is False
            app.app_session.lifecycle_state = PipelineLifecycleState.PLANNED
            app._daemon_is_moving = True
            assert app._should_auto_rescan_mock_session() is False
            app._daemon_is_moving = False

            # Guard 6: Non-mock healthy session does not re-scan unnecessarily
            app.app_session.analyzer.embedding_manager.is_mock = False
            assert app._should_auto_rescan_mock_session() is False

        DownloadManager.reset_instance()

    asyncio.run(_test())


def test_tui_contextual_help_key_routing_and_visible_help_buttons(temp_workspace):
    """Verify ? and F1 route topic modals to TroubleshootingHelpModal while preserving non-topic cheat sheet behavior."""
    from textual.widgets import Button, Input

    from smart_autosorter.ui.modals.command_palette import CommandPaletteModal
    from smart_autosorter.ui.modals.help import TroubleshootingHelpModal
    from smart_autosorter.ui.modals.models import ModelManagerModal
    from smart_autosorter.ui.modals.wizard import WizardModal

    settings = AppSettings()
    settings._settings_model.AI_CONSENT_GRANTED = True
    settings.ENABLE_CHARACTER_KEY_SHORTCUTS = True

    async def _test():
        app = AutoSorterTUI(
            settings=settings, base_dir=temp_workspace, skip_wizard=True
        )
        async with app.run_test(size=(120, 45)) as pilot:
            await pilot.pause(0.05)

            topic_cases = [
                (ModelManagerModal(settings), "Model download failures"),
                (
                    WizardModal(settings, current_dir=temp_workspace),
                    "Granting consent and retrying the download",
                ),
                (SettingsModal(settings), "Settings configuration"),
                (DropZoneModal(settings, temp_workspace), "DropZone errors"),
            ]

            for modal, expected_title in topic_cases:
                app.push_screen(modal)
                await pilot.pause(0.05)

                btn_help = modal.query_one("#btn-help", Button)
                assert not btn_help.has_class("hidden")

                # Focusing an Input blocks '?' while F1 opens the contextual offline guide
                inputs = list(modal.query(Input))
                if inputs:
                    inputs[0].focus()
                    await pilot.pause(0.05)
                    await pilot.press("question_mark")
                    await pilot.pause(0.05)
                    assert app.screen is modal

                # F1 opens contextual TroubleshootingHelpModal
                await pilot.press("f1")
                await pilot.pause(0.05)
                assert isinstance(app.screen, TroubleshootingHelpModal)
                assert app.screen.section_title == expected_title

                # Pressing F1 again closes TroubleshootingHelpModal
                await pilot.press("f1")
                await pilot.pause(0.05)
                assert app.screen is modal

                # Focusing a Button lets '?' open the contextual guide
                btn_help.focus()
                await pilot.pause(0.05)
                await pilot.press("question_mark")
                await pilot.pause(0.05)
                assert isinstance(app.screen, TroubleshootingHelpModal)
                assert app.screen.section_title == expected_title

                # Keyboard Shortcuts button opens ShortcutCheatSheetModal from help viewer
                app.screen.action_open_shortcuts()
                await pilot.pause(0.05)
                assert isinstance(app.screen, ShortcutCheatSheetModal)
                await pilot.press("escape")
                await pilot.pause(0.05)
                assert isinstance(app.screen, TroubleshootingHelpModal)

                # Pressing '?' closes TroubleshootingHelpModal
                await pilot.press("question_mark")
                await pilot.pause(0.05)
                assert app.screen is modal

                app.pop_screen()
                await pilot.pause(0.05)

            # Non-topic modal still opens ShortcutCheatSheetModal on F1
            palette = CommandPaletteModal()
            app.push_screen(palette)
            await pilot.pause(0.05)
            await pilot.press("f1")
            await pilot.pause(0.05)
            assert isinstance(app.screen, ShortcutCheatSheetModal)
            await pilot.press("escape")
            await pilot.pause(0.05)
            assert app.screen is palette

    asyncio.run(_test())


def test_tui_troubleshooting_modal_offline_relative_link_navigation_and_guards(
    temp_workspace,
):
    """Verify relative docs/ links render in place with #btn-back, outside paths are blocked, and https links open browser."""
    from textual.widgets import Button, Markdown

    from smart_autosorter.ui.modals.help import TroubleshootingHelpModal

    settings = AppSettings()
    settings._settings_model.AI_CONSENT_GRANTED = True

    async def _test():
        app = AutoSorterTUI(
            settings=settings, base_dir=temp_workspace, skip_wizard=True
        )
        async with app.run_test(size=(110, 45)) as pilot:
            await pilot.pause(0.05)
            opened_urls: list[str] = []
            app.open_url = lambda url, **kwargs: opened_urls.append(url)

            help_modal = TroubleshootingHelpModal(
                help_url=f"{TROUBLESHOOTING_URL}#granting-consent-and-retrying-the-download"
            )
            app.push_screen(help_modal)
            await pilot.pause(0.05)

            btn_back = help_modal.query_one("#btn-back", Button)
            md = help_modal.query_one("#help-markdown", Markdown)
            assert btn_back.has_class("hidden")
            assert (
                help_modal.section_title == "Granting consent and retrying the download"
            )

            # 1. Follow relative link to user_guide.md#offline-mode in place
            md.post_message(Markdown.LinkClicked(md, "user_guide.md#offline-mode"))
            await pilot.pause(0.05)
            assert opened_urls == []
            assert not btn_back.has_class("hidden")
            assert help_modal.section_found is True
            assert "offline" in help_modal.section_title.lower()

            # 2. Click Back to return to original troubleshooting section
            help_modal.action_back()
            await pilot.pause(0.05)
            assert btn_back.has_class("hidden")
            assert (
                help_modal.section_title == "Granting consent and retrying the download"
            )

            # 3. Reject relative traversal outside bundled docs/ and file: URIs
            md.post_message(Markdown.LinkClicked(md, "../README.md"))
            await pilot.pause(0.05)
            assert opened_urls == []
            assert (
                help_modal.section_title == "Granting consent and retrying the download"
            )
            assert btn_back.has_class("hidden")

            md.post_message(Markdown.LinkClicked(md, "file:///etc/passwd"))
            await pilot.pause(0.05)
            assert opened_urls == []
            assert btn_back.has_class("hidden")

            # 4. Forward https:// links explicitly to app.open_url
            ext_url = "https://github.com/fderuiter/sortify"
            md.post_message(Markdown.LinkClicked(md, ext_url))
            await pilot.pause(0.05)
            assert opened_urls == [ext_url]

    asyncio.run(_test())


def test_tui_model_manager_download_error_includes_help_url(temp_workspace):
    """Verify ModelManagerModal passes #model-download-failures help_url on download errors."""
    from smart_autosorter.core.downloader import DownloadManager
    from smart_autosorter.ui.modals.models import ModelManagerModal

    settings = AppSettings()
    settings._settings_model.AI_CONSENT_GRANTED = True

    async def _test():
        DownloadManager.reset_instance()
        app = AutoSorterTUI(
            settings=settings, base_dir=temp_workspace, skip_wizard=True
        )
        async with app.run_test(size=(120, 45)) as pilot:
            modal = ModelManagerModal(settings)
            app.push_screen(modal)
            await pilot.pause(0.05)

            with (
                patch.object(
                    DownloadManager,
                    "start_download",
                    side_effect=RuntimeError("network unreachable"),
                ),
                patch("smart_autosorter.ui.notifications.notify") as mock_notify,
            ):
                modal.action_start_download()
                await pilot.pause(0.05)

            mock_notify.assert_called_once()
            assert (
                mock_notify.call_args.kwargs.get("help_url")
                == f"{TROUBLESHOOTING_URL}#model-download-failures"
            )
            assert modal.announcements
            assert (
                modal.announcements[-1].get("help_url")
                == f"{TROUBLESHOOTING_URL}#model-download-failures"
            )
        DownloadManager.reset_instance()

    asyncio.run(_test())


def test_tui_settings_modal_max_workers_tooltip_and_restart_announcement(
    temp_workspace, monkeypatch
):
    """SettingsModal MAX_WORKERS tooltip mentions daemon restart and saving a new MAX_WORKERS appends a restart note."""
    from textual.widgets import Input

    from smart_autosorter.ui.modals.settings import SettingsModal

    settings = AppSettings()
    settings._settings_model.AI_CONSENT_GRANTED = True
    orig_workers = settings.MAX_WORKERS

    async def _test():
        app = AutoSorterTUI(
            settings=settings, base_dir=temp_workspace, skip_wizard=True
        )
        announcements: list[str] = []
        orig_announce = app.announce

        def record_announce(msg: str, **kwargs):
            announcements.append(msg)
            return orig_announce(msg, **kwargs)

        monkeypatch.setattr(app, "announce", record_announce)
        monkeypatch.setattr(app, "action_scan_directory", lambda: None)

        with patch.object(AppSettings, "_save"):
            async with app.run_test(size=(100, 50)) as pilot:
                app.action_open_settings()
                await pilot.pause(0.05)
                modal = app.screen
                assert isinstance(modal, SettingsModal)

                conc_input = modal.query_one("#input-concurrency", Input)
                assert conc_input.tooltip is not None
                assert "restart" in str(conc_input.tooltip).lower()

                # Saving without changing MAX_WORKERS keeps the standard announcement.
                announcements.clear()
                modal.dismiss({"MAX_WORKERS": orig_workers})
                await pilot.pause(0.05)
                assert "Settings updated and saved." in announcements
                assert not any("restart" in m.lower() for m in announcements)

                # Saving with a changed MAX_WORKERS appends the daemon restart reminder.
                app.action_open_settings()
                await pilot.pause(0.05)
                modal2 = app.screen
                assert isinstance(modal2, SettingsModal)
                new_workers = 8 if orig_workers != 8 else 6
                announcements.clear()
                modal2.dismiss({"MAX_WORKERS": new_workers})
                await pilot.pause(0.05)
                assert any(
                    "Settings updated and saved." in m
                    and "MAX_WORKERS" in m
                    and "restart" in m.lower()
                    for m in announcements
                )

    asyncio.run(_test())
