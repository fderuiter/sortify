"""Tests for transactional staging undo/redo, deferred persistence, plan reset, and batch rename preview."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest
from textual.widgets import Input, OptionList, Static, Tree

from smart_autosorter.config import AppSettings
from smart_autosorter.core.session import AppSession
from smart_autosorter.ui.modals.command_palette import DEFAULT_COMMAND_CATALOG
from smart_autosorter.ui.modals.edit import (
    FilteredExecutionConfirmModal,
    RenameModal,
    UnsavedWorkspaceSwitchModal,
)
from smart_autosorter.ui.modals.session import RollbackConfirmModal
from smart_autosorter.ui.staging_history import (
    DEFAULT_MAX_STAGING_HISTORY,
    PendingPersistenceQueue,
    StagingHistoryManager,
    StagingSnapshot,
)
from smart_autosorter.ui.tui import AutoSorterTUI
from smart_autosorter.ui.widgets.vim_tree import VimTree

pytestmark = [
    pytest.mark.xdist_group(name="tui_modals_rules"),
    pytest.mark.usefixtures("isolated_app_dir"),
]


def _make_settings(tmp_path: Path, **overrides: Any) -> AppSettings:
    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    settings.AI_CONSENT_GRANTED = False
    settings.AUTO_QUARANTINE_RATINGS = []
    settings.CONTEXTUAL_RENAMING = False
    for key, val in overrides.items():
        setattr(settings, key, val)
    return settings


def _find_node(node: Any, predicate: Any) -> Any:
    if predicate(node):
        return node
    for child in getattr(node, "children", ()):
        found = _find_node(child, predicate)
        if found is not None:
            return found
    return None


async def _wait_for_idle(app: AutoSorterTUI, pilot: Any, max_ticks: int = 120) -> None:
    for _ in range(max_ticks):
        await pilot.pause(0.05)
        if not getattr(app, "is_scanning", False) and not app.workers:
            await pilot.pause(0.05)
            return


def _verified_target_map(session: AppSession, base_dir: str) -> dict[str, str | None]:
    return {
        str(doc[0]).replace("\\", "/"): doc[3]
        for doc in session.db.get_all_documents(base_dir)
        if len(doc) > 3
    }


def _dummy_snapshot(tag: str) -> StagingSnapshot:
    return StagingSnapshot(
        plan={"Folder": {f"{tag}.txt": {"__type__": "file"}}},
        manual_plan_edits={},
        manual_empty_folders=set(),
        excluded_paths=set(),
        locked_files={},
        ratings_cache={},
        selected_paths=set(),
        pending_persistence=PendingPersistenceQueue(),
    )


def test_staging_history_manager_bounded_100_and_redo_clears_on_new_edit() -> None:
    """StagingHistoryManager enforces 100-entry bound and clears redo stack on new edit."""

    class _DummyHost:
        plan: dict[str, Any] = {}
        _manual_plan_edits: dict[str, Any] = {}
        _manual_empty_folders: set[str] = set()
        excluded_paths: set[str] = set()
        locked_files: dict[str, str] = {}
        _ratings_cache: dict[str, str] = {}
        selected_paths: set[str] = set()
        _pending_persistence: PendingPersistenceQueue = PendingPersistenceQueue()

    host = _DummyHost()
    mgr = StagingHistoryManager()
    assert mgr.max_entries == DEFAULT_MAX_STAGING_HISTORY == 100
    assert not mgr.can_undo()
    assert not mgr.can_redo()

    for idx in range(120):
        mgr.record(
            action="rename",
            description=f"edit #{idx}",
            before=_dummy_snapshot(f"before_{idx}"),
            after=_dummy_snapshot(f"after_{idx}"),
        )

    assert mgr.undo_count == 100
    assert mgr.redo_count == 0

    # Undo twice
    entry_119 = mgr.undo(host)
    entry_118 = mgr.undo(host)
    assert entry_119 is not None and entry_119.description == "edit #119"
    assert entry_118 is not None and entry_118.description == "edit #118"
    assert mgr.undo_count == 98
    assert mgr.redo_count == 2

    # Redo once
    redone = mgr.redo(host)
    assert redone is not None and redone.description == "edit #118"
    assert mgr.undo_count == 99
    assert mgr.redo_count == 1

    # Recording a new edit after undo clears the redo stack
    mgr.record(
        action="lock",
        description="new branch edit",
        before=_dummy_snapshot("branch_before"),
        after=_dummy_snapshot("branch_after"),
    )
    assert mgr.undo_count == 100
    assert mgr.redo_count == 0
    assert not mgr.can_redo()
    latest = mgr.undo(host)
    assert latest is not None and latest.description == "new branch edit"


def test_undo_and_redo_across_all_staging_actions_and_zero_residual_persistence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """All 9 staging actions support undo/redo and defer persistence with zero residual DB/settings writes."""
    ws = tmp_path / "ws_all_actions"
    ws.mkdir()
    f_inv = ws / "invoice_acme.pdf"
    f_rec = ws / "receipt_beta.pdf"
    f_note = ws / "notes_personal.txt"
    for fp in (f_inv, f_rec, f_note):
        fp.write_text(f"content of {fp.name}", encoding="utf-8")

    settings = _make_settings(tmp_path)
    session = AppSession(settings, base_dir=str(ws), source_dirs=[str(ws)])
    for fp in (f_inv, f_rec, f_note):
        session.db.upsert_document(str(ws), fp.name, f"hash_{fp.name}", fp.name)

    async def _run() -> None:
        app = AutoSorterTUI(base_dir=str(ws), settings=settings, skip_wizard=True)
        app.app_session = session
        app.plan = {
            "Invoices": {
                "invoice_acme.pdf": {
                    "__type__": "file",
                    "source_path": "invoice_acme.pdf",
                    "filepath": str(f_inv),
                    "target_filename": "invoice_acme.pdf",
                    "folder": "Invoices",
                    "is_checked": False,
                    "is_excluded": False,
                },
                "receipt_beta.pdf": {
                    "__type__": "file",
                    "source_path": "receipt_beta.pdf",
                    "filepath": str(f_rec),
                    "target_filename": "receipt_beta.pdf",
                    "folder": "Invoices",
                    "is_checked": False,
                    "is_excluded": False,
                },
            },
            "Notes": {
                "notes_personal.txt": {
                    "__type__": "file",
                    "source_path": "notes_personal.txt",
                    "filepath": str(f_note),
                    "target_filename": "notes_personal.txt",
                    "folder": "Notes",
                    "is_checked": False,
                    "is_excluded": False,
                }
            },
        }

        async with app.run_test(size=(120, 38)) as pilot:
            app.rebuild_tree(run_validation=False)
            await pilot.pause()
            tree = app.query_one("#plan-tree", Tree)

            def _select_file(key: str) -> None:
                node = _find_node(
                    tree.root,
                    lambda n: (
                        isinstance(n.data, dict)
                        and n.data.get("is_file")
                        and n.data.get("key") == key
                    ),
                )
                assert node is not None, f"Missing file node {key}"
                tree.select_node(node)
                tree.move_cursor(node)
                app.active_tree_node = node

            def _select_folder(folder_path: str) -> None:
                node = _find_node(
                    tree.root,
                    lambda n: (
                        isinstance(n.data, dict)
                        and not n.data.get("is_file")
                        and n.data.get("folder") == folder_path
                    ),
                )
                assert node is not None, f"Missing folder node {folder_path}"
                tree.select_node(node)
                tree.move_cursor(node)
                app.active_tree_node = node

            # 1. Reassign invoice_acme.pdf -> Billing (with learned rule)
            _select_file("invoice_acme.pdf")
            await pilot.pause()
            monkeypatch.setattr(
                app,
                "push_screen",
                lambda _scr, cb=None: cb("Billing") if cb else None,
            )
            app.action_reassign_selected()
            await pilot.pause()
            assert "invoice_acme.pdf" in app.plan["Billing"]
            assert app._staging_history.undo_count == 1
            assert "[Staged: 1 edit]" in str(
                app.query_one("#status-bar", Static).render()
            )

            # 2. Single file rename invoice_acme.pdf -> acme_q1.pdf
            _select_file("invoice_acme.pdf")
            await pilot.pause()
            monkeypatch.setattr(
                app,
                "push_screen",
                lambda _scr, cb=None: cb("acme_q1.pdf") if cb else None,
            )
            app.action_rename_node()
            await pilot.pause()
            assert "acme_q1.pdf" in app.plan["Billing"]
            assert app._staging_history.undo_count == 2

            # 3. Lock toggle on receipt_beta.pdf
            _select_file("receipt_beta.pdf")
            await pilot.pause()
            app.action_toggle_lock()
            await pilot.pause()
            assert "receipt_beta.pdf" in app.locked_files
            assert app._staging_history.undo_count == 3

            # 4. Exclude notes_personal.txt
            _select_file("notes_personal.txt")
            await pilot.pause()
            app.action_exclude_selected()
            await pilot.pause()
            assert app.plan["Notes"]["notes_personal.txt"]["is_excluded"] is True
            assert app._staging_history.undo_count == 4

            # 5. Include notes_personal.txt
            _select_file("notes_personal.txt")
            await pilot.pause()
            app.action_include_selected()
            await pilot.pause()
            assert app.plan["Notes"]["notes_personal.txt"]["is_excluded"] is False
            assert app._staging_history.undo_count == 5

            # 6. Rating change on notes_personal.txt
            _select_file("notes_personal.txt")
            await pilot.pause()
            app._set_rating_for_selected("positive")
            await pilot.pause()
            assert app.plan["Notes"]["notes_personal.txt"]["rating"] == "positive"
            assert app._staging_history.undo_count == 6

            # 7. New folder Archive/2025
            monkeypatch.setattr(
                app,
                "push_screen",
                lambda _scr, cb=None: cb("Archive/2025") if cb else None,
            )
            app.action_new_folder()
            await pilot.pause()
            assert "Archive/2025" in app._manual_empty_folders
            assert app._staging_history.undo_count == 7

            # 8. Folder rename Billing -> ClientBilling
            _select_folder("Billing")
            await pilot.pause()
            monkeypatch.setattr(
                app,
                "push_screen",
                lambda _scr, cb=None: cb("ClientBilling") if cb else None,
            )
            app.action_rename_node()
            await pilot.pause()
            assert "Billing" not in app.plan
            assert "acme_q1.pdf" in app.plan["ClientBilling"]
            assert app._staging_history.undo_count == 8

            # 9. Folder merge ClientBilling -> Invoices
            _select_folder("ClientBilling")
            await pilot.pause()
            monkeypatch.setattr(
                app,
                "push_screen",
                lambda _scr, cb=None: cb("Invoices") if cb else None,
            )
            app.action_rename_node()
            await pilot.pause()
            assert "ClientBilling" not in app.plan
            assert "acme_q1.pdf" in app.plan["Invoices"]
            assert "receipt_beta.pdf" in app.plan["Invoices"]
            assert app._staging_history.undo_count == 9

            # 10. Batch rename both files in Invoices
            app.selected_paths = {
                str(f_inv).replace("\\", "/"),
                str(f_rec).replace("\\", "/"),
            }
            _select_file("acme_q1.pdf")
            await pilot.pause()
            monkeypatch.setattr(
                app,
                "push_screen",
                lambda _scr, cb=None: cb("batch_{seq}") if cb else None,
            )
            app.action_rename_node()
            await pilot.pause()
            assert app._staging_history.undo_count == 10
            assert "[Staged: 10 edits]" in str(
                app.query_one("#status-bar", Static).render()
            )

            # Verify ZERO eager writes occurred to SQLite, settings, or CacheManager
            assert all(
                v is None for v in _verified_target_map(session, str(ws)).values()
            )
            assert session.db.get_all_document_ratings(str(ws)) == {}
            assert settings.LEARNED_RULES == {}
            assert session.cache_manager.load_manual_folders(str(ws)) == set()

            # Undo ALL 10 actions one by one
            for expected_remaining in range(9, -1, -1):
                app.action_undo_plan_edit()
                await pilot.pause()
                assert app._staging_history.undo_count == expected_remaining

            # Back to pristine initial plan with zero pending persistence
            assert "invoice_acme.pdf" in app.plan["Invoices"]
            assert "receipt_beta.pdf" in app.plan["Invoices"]
            assert "notes_personal.txt" in app.plan["Notes"]
            assert app._manual_plan_edits == {}
            assert app._manual_empty_folders == set()
            assert app.locked_files == {}
            assert app.excluded_paths == set()
            assert not app._pending_persistence.has_pending()
            assert "[Staged:" not in str(app.query_one("#status-bar", Static).render())

            # Redo ALL 10 actions cleanly
            for expected_count in range(1, 11):
                app.action_redo_plan_edit()
                await pilot.pause()
                assert app._staging_history.undo_count == expected_count

            assert "Archive/2025" in app._manual_empty_folders
            assert app.plan["Notes"]["notes_personal.txt"]["rating"] == "positive"
            assert "[Staged: 10 edits]" in str(
                app.query_one("#status-bar", Static).render()
            )

    try:
        asyncio.run(_run())
    finally:
        session.close()


def test_context_aware_ctrl_z_and_command_palette_entries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ctrl+Z undoes staged edits first without disk rollback, then falls back to RollbackConfirmModal."""
    titles = {cmd.title for cmd in DEFAULT_COMMAND_CATALOG}
    assert {
        "Undo Plan Edit",
        "Redo Plan Edit",
        "Reset Plan Edits",
        "Undo Last Sort",
    }.issubset(titles)

    ws = tmp_path / "ws_ctrl_z"
    ws.mkdir()
    src_file = ws / "report.txt"
    src_file.write_text("quarterly report", encoding="utf-8")

    settings = _make_settings(tmp_path)
    session = AppSession(settings, base_dir=str(ws), source_dirs=[str(ws)])
    # Seed a completed disk sort transaction in history_manager
    sid = session.history_manager.start_session(str(ws))
    dest_dir = ws / "Reports"
    dest_dir.mkdir(exist_ok=True)
    dest_path = dest_dir / "report.txt"
    dest_path.write_text("quarterly report", encoding="utf-8")
    seq = session.history_manager.moves.record_intent(
        sid, str(src_file), str(dest_path), src_sha256="deadbeef"
    )
    session.history_manager.moves.mark_done(sid, seq, str(dest_path))
    session.history_manager.complete_session(sid)

    async def _run() -> None:
        app = AutoSorterTUI(base_dir=str(ws), settings=settings, skip_wizard=True)
        app.app_session = session
        app.plan = {
            "Reports": {
                "report.txt": {
                    "__type__": "file",
                    "source_path": "report.txt",
                    "filepath": str(src_file),
                    "target_filename": "report.txt",
                    "folder": "Reports",
                    "is_checked": False,
                    "is_excluded": False,
                }
            }
        }

        async with app.run_test(size=(120, 36)) as pilot:
            app.rebuild_tree(run_validation=False)
            await pilot.pause()
            tree = app.query_one("#plan-tree", Tree)
            node = _find_node(
                tree.root,
                lambda n: (
                    isinstance(n.data, dict) and n.data.get("key") == "report.txt"
                ),
            )
            assert node is not None
            tree.select_node(node)
            tree.move_cursor(node)
            app.active_tree_node = node

            # Stage a lock edit
            app.action_toggle_lock()
            await pilot.pause()
            assert app._staging_history.undo_count == 1

            # Explicit Command Palette "Undo Last Sort" opens RollbackConfirmModal even with staged edits
            app.action_undo_last_sort(force_disk_rollback=True)
            await pilot.pause()
            assert isinstance(app.screen, RollbackConfirmModal)
            await pilot.press("escape")
            await pilot.pause()

            # Context-aware Ctrl+Z undoes staged edit WITHOUT opening RollbackConfirmModal or touching disk
            rollback_called = False

            def _fail_rollback(*_a: Any, **_kw: Any) -> None:
                nonlocal rollback_called
                rollback_called = True

            monkeypatch.setattr(session.history_manager, "rollback", _fail_rollback)
            await pilot.press("ctrl+z")
            await pilot.pause()
            assert not isinstance(app.screen, RollbackConfirmModal)
            assert rollback_called is False
            assert dest_path.exists()
            assert app._staging_history.undo_count == 0
            assert "report.txt" not in app.locked_files
            assert "Undid " in str(app.query_one("#status-bar", Static).render())

            # Second Ctrl+Z with empty staging undo stack opens RollbackConfirmModal
            await pilot.press("ctrl+z")
            await pilot.pause()
            assert isinstance(app.screen, RollbackConfirmModal)

    try:
        asyncio.run(_run())
    finally:
        session.close()


def test_reset_plan_edits_and_rescan_preserves_staging_history(
    tmp_path: Path,
) -> None:
    """Rescan preserves staging history without duplicating entries; Reset Plan Edits clears all edits."""
    ws = tmp_path / "ws_reset_rescan"
    ws.mkdir()
    (ws / "inv_01.txt").write_text("Acme invoice billing", encoding="utf-8")
    (ws / "notes_01.txt").write_text("Personal family notes", encoding="utf-8")

    settings = _make_settings(
        tmp_path,
        KEYWORD_RULES={"invoice": "Invoices", "notes": "Notes"},
    )

    async def _run() -> None:
        app = AutoSorterTUI(base_dir=str(ws), settings=settings, skip_wizard=True)
        try:
            async with app.run_test(size=(120, 36)) as pilot:
                app.action_scan_directory()
                await _wait_for_idle(app, pilot)
                tree = app.query_one("#plan-tree", VimTree)

                # Edit 1: lock inv_01.txt
                inv_node = _find_node(
                    tree.root,
                    lambda n: (
                        isinstance(n.data, dict) and n.data.get("key") == "inv_01.txt"
                    ),
                )
                assert inv_node is not None
                tree.select_node(inv_node)
                tree.move_cursor(inv_node)
                app.active_tree_node = inv_node
                app.action_toggle_lock()
                await pilot.pause()

                # Edit 2: exclude notes_01.txt
                notes_node = _find_node(
                    tree.root,
                    lambda n: (
                        isinstance(n.data, dict) and n.data.get("key") == "notes_01.txt"
                    ),
                )
                assert notes_node is not None
                tree.select_node(notes_node)
                tree.move_cursor(notes_node)
                app.active_tree_node = notes_node
                app.action_exclude_selected()
                await pilot.pause()

                assert app._staging_history.undo_count == 2

                # Rescan (Ctrl+S): reapplies active edits without clearing or duplicating history
                app.action_scan_directory()
                await _wait_for_idle(app, pilot)
                assert app._staging_history.undo_count == 2
                assert "inv_01.txt" in app.locked_files
                assert app.plan["Notes"]["notes_01.txt"]["is_excluded"] is True

                # Reset Plan Edits: cancel keeps edits intact
                app.action_reset_plan_edits()
                await pilot.pause()
                assert isinstance(app.screen, UnsavedWorkspaceSwitchModal)
                await pilot.click("#btn-cancel-switch")
                await pilot.pause()
                assert app._staging_history.undo_count == 2

                # Reset Plan Edits: confirm clears all staging state and rescans cleanly
                app.action_reset_plan_edits()
                await pilot.pause()
                assert isinstance(app.screen, UnsavedWorkspaceSwitchModal)
                await pilot.click("#btn-confirm-switch")
                await _wait_for_idle(app, pilot)

                assert app._staging_history.undo_count == 0
                assert app._staging_history.redo_count == 0
                assert app._manual_plan_edits == {}
                assert app.locked_files == {}
                assert app.excluded_paths == set()
                assert not app._pending_persistence.has_pending()
                assert (
                    app.plan["Notes"]["notes_01.txt"].get("is_excluded", False) is False
                )
                assert "[Staged:" not in str(
                    app.query_one("#status-bar", Static).render()
                )
        finally:
            if app.app_session is not None:
                app.app_session.close()

    asyncio.run(_run())


def test_partial_and_full_execution_deferred_persistence_flush(tmp_path: Path) -> None:
    """Partial execution flushes only executed files' persistence updates; full execution flushes the rest."""
    ws = tmp_path / "ws_partial_flush"
    ws.mkdir()
    (ws / "inv_01.txt").write_text("Quarterly invoice statement", encoding="utf-8")
    (ws / "notes_01.txt").write_text("Personal family notes", encoding="utf-8")

    settings = _make_settings(
        tmp_path,
        KEYWORD_RULES={"invoice": "Invoices", "notes": "Notes"},
    )

    async def _run() -> None:
        app = AutoSorterTUI(base_dir=str(ws), settings=settings, skip_wizard=True)
        try:
            async with app.run_test(size=(120, 36)) as pilot:
                app.action_scan_directory()
                await _wait_for_idle(app, pilot)
                tree = app.query_one("#plan-tree", VimTree)

                # Rate inv_01.txt positive and lock it
                inv_node = _find_node(
                    tree.root,
                    lambda n: (
                        isinstance(n.data, dict) and n.data.get("key") == "inv_01.txt"
                    ),
                )
                assert inv_node is not None
                tree.select_node(inv_node)
                tree.move_cursor(inv_node)
                app.active_tree_node = inv_node
                app.action_toggle_lock()
                await pilot.pause()
                app._set_rating_for_selected("positive")
                await pilot.pause()

                # Rate notes_01.txt positive and lock it
                notes_node = _find_node(
                    tree.root,
                    lambda n: (
                        isinstance(n.data, dict) and n.data.get("key") == "notes_01.txt"
                    ),
                )
                assert notes_node is not None
                tree.select_node(notes_node)
                tree.move_cursor(notes_node)
                app.active_tree_node = notes_node
                app.action_toggle_lock()
                await pilot.pause()
                app._set_rating_for_selected("positive")
                await pilot.pause()

                assert app.app_session is not None
                # Nothing written to SQLite yet
                assert app.app_session.db.get_all_document_ratings(str(ws)) == {}

                # Filter to 'inv_01' and execute visible only (partial execution)
                search_inp = app.query_one("#tree-search-input", Input)
                search_inp.value = "inv_01"
                await pilot.pause(0.1)
                tree.focus()
                await pilot.press("ctrl+e")
                await pilot.pause(0.1)
                assert isinstance(app.screen, FilteredExecutionConfirmModal)
                await pilot.click("#btn-filtered-exec-visible")
                for _ in range(100):
                    await pilot.pause(0.05)
                    if (ws / "Invoices" / "inv_01.txt").exists():
                        break
                await _wait_for_idle(app, pilot)

                # inv_01.txt rating flushed under its post-move path; notes_01.txt still queued!
                ratings_after_partial = app.app_session.db.get_all_document_ratings(
                    str(ws)
                )
                assert ratings_after_partial.get("Invoices/inv_01.txt") == "positive"
                assert "notes_01.txt" not in ratings_after_partial
                assert any(
                    r.get("doc_relpath") == "notes_01.txt"
                    for r in app._pending_persistence.ratings.values()
                )

                # Dismiss audit report modal if open, then run full execution for notes_01.txt
                if len(app.screen_stack) > 1:
                    await pilot.press("escape")
                    await pilot.pause(0.05)
                app.action_execute_sort()
                for _ in range(100):
                    await pilot.pause(0.05)
                    if (ws / "Notes" / "notes_01.txt").exists():
                        break
                await _wait_for_idle(app, pilot)

                ratings_after_full = app.app_session.db.get_all_document_ratings(
                    str(ws)
                )
                assert ratings_after_full.get("Notes/notes_01.txt") == "positive"
                assert not app._pending_persistence.has_pending()
                assert app._staging_history.undo_count == 0
        finally:
            if app.app_session is not None:
                app.app_session.close()

    asyncio.run(_run())


def test_quit_warning_and_sample_corpus_clear_staging_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Quit warns when staged edits exist; sample corpus load clears staging history."""
    ws = tmp_path / "ws_quit"
    ws.mkdir()
    f1 = ws / "doc.txt"
    f1.write_text("sample doc", encoding="utf-8")
    settings = _make_settings(tmp_path)

    async def _run() -> None:
        app = AutoSorterTUI(base_dir=str(ws), settings=settings, skip_wizard=True)
        app.plan = {
            "Docs": {
                "doc.txt": {
                    "__type__": "file",
                    "source_path": "doc.txt",
                    "filepath": str(f1),
                    "target_filename": "doc.txt",
                    "folder": "Docs",
                    "is_checked": False,
                    "is_excluded": False,
                }
            }
        }
        async with app.run_test(size=(120, 36)) as pilot:
            app.rebuild_tree(run_validation=False)
            await pilot.pause()
            tree = app.query_one("#plan-tree", Tree)
            node = _find_node(
                tree.root,
                lambda n: isinstance(n.data, dict) and n.data.get("key") == "doc.txt",
            )
            assert node is not None
            tree.select_node(node)
            tree.move_cursor(node)
            app.active_tree_node = node

            # Stage an edit
            app.action_exclude_selected()
            await pilot.pause()
            assert app._staging_history.undo_count == 1

            # Quit prompts UnsavedWorkspaceSwitchModal; cancelling keeps app running
            await app.action_quit()
            await pilot.pause()
            assert isinstance(app.screen, UnsavedWorkspaceSwitchModal)
            await pilot.click("#btn-cancel-switch")
            await pilot.pause()
            assert not isinstance(app.screen, UnsavedWorkspaceSwitchModal)

            # Sample corpus generation clears staging history unconditionally
            monkeypatch.setattr(app, "_start_scan", lambda: None)
            sample_dir = tmp_path / "sample_ws"
            sample_dir.mkdir()
            monkeypatch.setattr(
                "smart_autosorter.core.sample_corpus.generate_sample_corpus",
                lambda *_a, **_kw: str(sample_dir),
            )
            app.action_generate_sample_corpus()
            await pilot.pause()
            assert app._staging_history.undo_count == 0
            assert not app._pending_persistence.has_pending()

    asyncio.run(_run())


def test_rename_modal_scrollable_batch_preview_and_collision_highlighting(
    tmp_path: Path,
) -> None:
    """RenameModal batch preview lists all affected files without truncation and highlights collisions."""
    ws = tmp_path / "ws_batch_preview"
    ws.mkdir()
    files: list[dict[str, Any]] = []
    folder_plan: dict[str, Any] = {}
    for idx in range(1, 11):
        fname = f"scan_{idx:02d}.pdf"
        fp = ws / fname
        fp.write_text(f"document {idx}", encoding="utf-8")
        info = {
            "__type__": "file",
            "key": fname,
            "source_path": fname,
            "filepath": str(fp),
            "target_filename": fname,
            "folder": "Invoices",
            "file_date": "2026-03-15",
        }
        files.append(info)
        folder_plan[fname] = info

    plan: dict[str, Any] = {"Invoices": folder_plan}

    async def _run() -> None:
        app = AutoSorterTUI(
            base_dir=str(ws),
            settings=_make_settings(tmp_path),
            skip_wizard=True,
        )
        app.plan = plan
        async with app.run_test(size=(100, 34)) as pilot:
            modal = RenameModal(
                title="Batch Rename 10 Files",
                current_name="Batch_{seq}",
                files=files,
                category="Invoices",
                plan=plan,
                base_dir=str(ws),
                seq=1,
            )
            app.push_screen(modal)
            await pilot.pause()

            preview_list = modal.query_one("#batch-preview-list", OptionList)
            summary_lbl = modal.query_one("#label-preview", Static)
            warn_lbl = modal.query_one("#warning-collision", Static)

            # All 10 files appear in the scrollable list (zero "...and N more" truncation)
            assert preview_list.option_count == 10
            rendered_prompts = [
                str(preview_list.get_option_at_index(i).prompt)
                for i in range(preview_list.option_count)
            ]
            assert any(
                "scan_01.pdf" in p and "Batch_01.pdf" in p for p in rendered_prompts
            )
            assert any(
                "scan_10.pdf" in p and "Batch_10.pdf" in p for p in rendered_prompts
            )
            assert "10 files" in str(summary_lbl.render())
            assert str(warn_lbl.render()) == ""

            # Enter a constant pattern causing naming collisions across all 10 files
            inp = modal.query_one("#input-name", Input)
            inp.value = "Same_Name"
            await pilot.pause()

            colliding_prompts = [
                str(preview_list.get_option_at_index(i).prompt)
                for i in range(preview_list.option_count)
            ]
            assert preview_list.option_count == 10
            assert all("[COLLISION]" in p for p in colliding_prompts)
            assert "Collision" in str(warn_lbl.render())
            assert "collision" in str(summary_lbl.render()).lower()

            # Verify compact 80x24 viewport responsiveness
            await pilot.resize_terminal(80, 24)
            await pilot.pause()
            assert modal.has_class("compact")
            btn_confirm = modal.query_one("#btn-confirm")
            assert btn_confirm.region.right <= 80
            assert btn_confirm.region.bottom <= 24

            modal.dismiss(None)
            await pilot.pause()

    asyncio.run(_run())


def test_staging_shortcuts_redo_reset_footer_and_status_badge(tmp_path: Path) -> None:
    """Ctrl+Z footer label, status bar redo count, Ctrl+Shift+Z / Ctrl+Alt+Z redo, and Ctrl+Alt+R reset work end-to-end."""
    ws = tmp_path / "ws_staging_shortcuts"
    ws.mkdir()
    f1 = ws / "inv_01.txt"
    f2 = ws / "notes_01.txt"
    f1.write_text("Acme invoice billing", encoding="utf-8")
    f2.write_text("Personal family notes", encoding="utf-8")

    settings = _make_settings(
        tmp_path,
        KEYWORD_RULES={"invoice": "Invoices", "notes": "Notes"},
    )

    async def _run() -> None:
        app = AutoSorterTUI(base_dir=str(ws), settings=settings, skip_wizard=True)
        try:
            async with app.run_test(size=(120, 36)) as pilot:
                app.action_scan_directory()
                await _wait_for_idle(app, pilot)
                tree = app.query_one("#plan-tree", VimTree)
                tree.focus()
                await pilot.pause()

                # Initially Ctrl+Z advertises Undo Sort and Ctrl+Y belongs to open_history
                assert app.screen.active_bindings["ctrl+z"].binding.description == (
                    "Undo Sort"
                )
                assert app.screen.active_bindings["ctrl+y"].binding.action == (
                    "open_history"
                )

                # Stage Edit 1: lock inv_01.txt
                inv_node = _find_node(
                    tree.root,
                    lambda n: (
                        isinstance(n.data, dict) and n.data.get("key") == "inv_01.txt"
                    ),
                )
                assert inv_node is not None
                tree.select_node(inv_node)
                tree.move_cursor(inv_node)
                app.active_tree_node = inv_node
                app.action_toggle_lock()
                await pilot.pause()

                # Stage Edit 2: exclude notes_01.txt
                notes_node = _find_node(
                    tree.root,
                    lambda n: (
                        isinstance(n.data, dict) and n.data.get("key") == "notes_01.txt"
                    ),
                )
                assert notes_node is not None
                tree.select_node(notes_node)
                tree.move_cursor(notes_node)
                app.active_tree_node = notes_node
                app.action_exclude_selected()
                await pilot.pause()

                assert app._staging_history.undo_count == 2
                assert app.screen.active_bindings["ctrl+z"].binding.description == (
                    "Undo Edit"
                )
                status_text = str(app.query_one("#status-bar", Static).render())
                assert "[Staged: 2 edits]" in status_text

                # Undo once with Ctrl+Z -> [Staged: 1 edit | Redo: 1], footer remains Undo Edit
                tree.focus()
                await pilot.press("ctrl+z")
                await pilot.pause()
                assert app._staging_history.undo_count == 1
                assert app._staging_history.redo_count == 1
                assert app.screen.active_bindings["ctrl+z"].binding.description == (
                    "Undo Edit"
                )
                status_text = str(app.query_one("#status-bar", Static).render())
                assert "[Staged: 1 edit | Redo: 1]" in status_text

                # Redo with Ctrl+Shift+Z -> back to 2 staged edits, redo cleared
                await pilot.press("ctrl+shift+z")
                await pilot.pause()
                assert app._staging_history.undo_count == 2
                assert app._staging_history.redo_count == 0
                status_text = str(app.query_one("#status-bar", Static).render())
                assert "[Staged: 2 edits]" in status_text
                assert "Redo:" not in status_text

                # Undo both edits -> undo_count == 0, redo_count == 2, footer reverts to Undo Sort, badge shows [Redo: 2]
                await pilot.press("ctrl+z")
                await pilot.pause()
                await pilot.press("ctrl+z")
                await pilot.pause()
                assert app._staging_history.undo_count == 0
                assert app._staging_history.redo_count == 2
                assert app.screen.active_bindings["ctrl+z"].binding.description == (
                    "Undo Sort"
                )
                status_text = str(app.query_one("#status-bar", Static).render())
                assert "[Redo: 2]" in status_text
                assert "[Staged:" not in status_text

                # While text search input is focused, Ctrl+Alt+Z and Ctrl+Alt+R are ignored
                search_inp = app.query_one("#tree-search-input", Input)
                search_inp.focus()
                await pilot.pause()
                await pilot.press("ctrl+alt+z")
                await pilot.pause()
                assert app._staging_history.undo_count == 0
                assert app._staging_history.redo_count == 2
                await pilot.press("ctrl+alt+r")
                await pilot.pause()
                assert not isinstance(app.screen, UnsavedWorkspaceSwitchModal)

                # Refocus tree -> Ctrl+Alt+Z fallback redoes the edit and switches footer back to Undo Edit
                tree.focus()
                await pilot.pause()
                await pilot.press("ctrl+alt+z")
                await pilot.pause()
                assert app._staging_history.undo_count == 1
                assert app._staging_history.redo_count == 1
                assert app.screen.active_bindings["ctrl+z"].binding.description == (
                    "Undo Edit"
                )
                status_text = str(app.query_one("#status-bar", Static).render())
                assert "[Staged: 1 edit | Redo: 1]" in status_text

                # Ctrl+Alt+R opens reset confirmation modal with action-specific Escape label
                await pilot.press("ctrl+alt+r")
                await pilot.pause()
                assert isinstance(app.screen, UnsavedWorkspaceSwitchModal)
                assert app.screen.active_bindings["escape"].binding.description == (
                    "Cancel reset"
                )
                await pilot.click("#btn-confirm-switch")
                await _wait_for_idle(app, pilot)
                assert app._staging_history.undo_count == 0
                assert app._staging_history.redo_count == 0
                assert app.screen.active_bindings["ctrl+z"].binding.description == (
                    "Undo Sort"
                )
                status_text = str(app.query_one("#status-bar", Static).render())
                assert "[Staged:" not in status_text
                assert "[Redo:" not in status_text
        finally:
            if app.app_session is not None:
                app.app_session.close()

    asyncio.run(_run())


def test_cheat_sheet_lists_staging_undo_redo_and_reset(tmp_path: Path) -> None:
    """ShortcutCheatSheetModal lists undo_plan_edit, redo_plan_edit, and reset_plan_edits under Navigation & Tree Controls."""
    from smart_autosorter.ui.command_registry import build_cheat_sheet_sections
    from smart_autosorter.ui.modals.help import ShortcutCheatSheetModal

    sections_by_title = dict(build_cheat_sheet_sections())
    nav_entries = sections_by_title["Navigation & Tree Controls"]
    nav_shortcuts = {entry.shortcut for entry in nav_entries}
    assert "Ctrl+Z" in nav_shortcuts
    assert "Ctrl+Shift+Z / Ctrl+Alt+Z" in nav_shortcuts
    assert "Ctrl+Alt+R" in nav_shortcuts

    ws = tmp_path / "ws_cheat_sheet_staging"
    ws.mkdir()
    settings = _make_settings(tmp_path)

    async def _run() -> None:
        app = AutoSorterTUI(base_dir=str(ws), settings=settings, skip_wizard=True)
        async with app.run_test(size=(120, 40)) as pilot:
            app.action_open_cheat_sheet()
            await pilot.pause()
            assert isinstance(app.screen, ShortcutCheatSheetModal)
            rows = [str(lbl.render()) for lbl in app.screen.query(".shortcut-row")]
            assert any(
                "Ctrl+Z" in row and "Undo latest staged plan edit" in row
                for row in rows
            )
            assert any(
                "Ctrl+Shift+Z / Ctrl+Alt+Z" in row and "Redo" in row for row in rows
            )
            assert any("Ctrl+Alt+R" in row and "Discard" in row for row in rows)

    asyncio.run(_run())


def test_unsaved_workspace_switch_modal_context_specific_copy(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """UnsavedWorkspaceSwitchModal keeps workspace-switch defaults and accepts action-specific Escape labels & announcements."""
    ws = tmp_path / "ws_modal_copy"
    ws.mkdir()
    f1 = ws / "doc.txt"
    f1.write_text("sample doc", encoding="utf-8")
    settings = _make_settings(tmp_path)

    def _capture_announcements(target: Any, bucket: list[str]) -> None:
        def _record(
            message: str,
            priority: str = "polite",
            help_url: str | None = None,
        ) -> str:
            bucket.append(message)
            return message

        monkeypatch.setattr(target, "announce", _record)

    async def _run() -> None:
        app = AutoSorterTUI(base_dir=str(ws), settings=settings, skip_wizard=True)
        app.plan = {
            "Docs": {
                "doc.txt": {
                    "__type__": "file",
                    "source_path": "doc.txt",
                    "filepath": str(f1),
                    "target_filename": "doc.txt",
                    "folder": "Docs",
                    "is_checked": False,
                    "is_excluded": False,
                }
            }
        }
        async with app.run_test(size=(120, 36)) as pilot:
            app.rebuild_tree(run_validation=False)
            await pilot.pause()
            tree = app.query_one("#plan-tree", Tree)
            node = _find_node(
                tree.root,
                lambda n: isinstance(n.data, dict) and n.data.get("key") == "doc.txt",
            )
            assert node is not None
            tree.select_node(node)
            tree.move_cursor(node)
            app.active_tree_node = node

            # 1. Default workspace-switch modal remains backward compatible
            default_announcements: list[str] = []
            default_modal = UnsavedWorkspaceSwitchModal(
                new_sources=[str(tmp_path / "other")],
                modification_summary="1 staged edit",
            )
            _capture_announcements(default_modal, default_announcements)
            app.push_screen(default_modal)
            await pilot.pause()
            assert default_modal.active_bindings["escape"].binding.description == (
                "Keep current workspace"
            )
            assert any("switching workspaces" in m for m in default_announcements)
            await pilot.press("escape")
            await pilot.pause()
            assert any("Cancelled workspace switch" in m for m in default_announcements)

            # Stage an edit so reset, quit, and profile switch open confirmation modals
            app.action_exclude_selected()
            await pilot.pause()

            # 2. Reset modal copy
            app.action_reset_plan_edits()
            await pilot.pause()
            reset_modal = app.screen
            assert isinstance(reset_modal, UnsavedWorkspaceSwitchModal)
            assert reset_modal.active_bindings["escape"].binding.description == (
                "Cancel reset"
            )
            assert "resetting all staged plan edits" in reset_modal.mount_announcement
            assert "resetting all staged plan edits" in reset_modal.confirm_announcement
            assert "Cancelled resetting plan edits" in reset_modal.cancel_announcement
            reset_announcements: list[str] = []
            _capture_announcements(reset_modal, reset_announcements)
            await pilot.press("escape")
            await pilot.pause()
            assert any(
                "Cancelled resetting plan edits" in m for m in reset_announcements
            )

            # 3. Quit modal copy
            await app.action_quit()
            await pilot.pause()
            quit_modal = app.screen
            assert isinstance(quit_modal, UnsavedWorkspaceSwitchModal)
            assert quit_modal.active_bindings["escape"].binding.description == (
                "Stay in app"
            )
            assert "before quitting" in quit_modal.mount_announcement
            assert "quitting" in quit_modal.confirm_announcement
            assert "Cancelled quit" in quit_modal.cancel_announcement
            quit_announcements: list[str] = []
            _capture_announcements(quit_modal, quit_announcements)
            await pilot.press("escape")
            await pilot.pause()
            assert any("Cancelled quit" in m for m in quit_announcements)

            # 4. Profile switch modal copy
            from smart_autosorter.ui.modals.profile import ProfileSwitcherModal

            other_profile = tmp_path / "work_profile.json"
            other_profile.write_text("{}", encoding="utf-8")
            app.action_switch_profile()
            await pilot.pause()
            assert isinstance(app.screen, ProfileSwitcherModal)
            app.screen.dismiss(str(other_profile))
            await pilot.pause()
            profile_modal = app.screen
            assert isinstance(profile_modal, UnsavedWorkspaceSwitchModal)
            assert profile_modal.active_bindings["escape"].binding.description == (
                "Keep current profile"
            )
            assert "switching to profile" in profile_modal.mount_announcement
            assert "switching to profile" in profile_modal.confirm_announcement
            assert "Cancelled profile switch" in profile_modal.cancel_announcement
            profile_announcements: list[str] = []
            _capture_announcements(profile_modal, profile_announcements)
            await pilot.press("escape")
            await pilot.pause()
            assert any("Cancelled profile switch" in m for m in profile_announcements)

    asyncio.run(_run())
