"""Regression tests for clearing batch selections and reconciling filtered sorts."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from textual.widgets import Button, Input, Static

from smart_autosorter.config import AppSettings
from smart_autosorter.ui.modals.edit import (
    DirectorySelectModal,
    FilteredExecutionConfirmModal,
    ReassignModal,
    RenameModal,
    UnsavedWorkspaceSwitchModal,
)
from smart_autosorter.ui.tui import AutoSorterTUI
from smart_autosorter.ui.widgets.vim_tree import VimTree


def _make_settings(tmp_path: Path, **overrides: Any) -> AppSettings:
    defaults: dict[str, Any] = {
        "AI_CONSENT_GRANTED": False,
        "CONTEXTUAL_RENAMING": False,
        "DUPLICATE_ACTION": "off",
        "CONFLICT_POLICY": "rename",
    }
    defaults.update(overrides)
    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    for key, val in defaults.items():
        setattr(settings._settings_model, key, val)
    return settings


async def _wait_for_idle(app: AutoSorterTUI, pilot: Any, max_steps: int = 200) -> None:
    await pilot.pause()
    for _ in range(max_steps):
        active = [
            w
            for w in list(app.workers)
            if w.name
            in {"run_scan_worker", "run_execute_worker", "run_validation_worker"}
            and not w.is_finished
        ]
        if not active and app._running_pipeline_worker() is None:
            break
        for w in active:
            await w.wait()
        await pilot.pause(0.05)
    await pilot.pause(0.05)


async def _set_search_query(app: AutoSorterTUI, pilot: Any, query: str) -> None:
    search_input = app.query_one("#tree-search-input", Input)
    search_input.value = query
    app.render_tree(search_query=query)
    await pilot.pause(0.05)


def _find_node(root: Any, predicate: Any) -> Any:
    stack = [root]
    while stack:
        node = stack.pop()
        if node is not root and predicate(node):
            return node
        stack.extend(reversed(list(getattr(node, "children", []))))
    return None


def _build_plan(ws: Path) -> dict[str, Any]:
    files = [
        ("Finance", "inv_01.pdf", "Invoice 01"),
        ("Finance", "inv_02.pdf", "Invoice 02"),
        ("Documents", "contract.docx", "Service contract"),
        ("Documents", "notes.txt", "Meeting notes"),
    ]
    plan: dict[str, Any] = {}
    for folder, fname, content in files:
        fpath = ws / fname
        fpath.write_text(content, encoding="utf-8")
        plan.setdefault(folder, {})[fname] = {
            "__type__": "file",
            "filepath": str(fpath),
            "source_path": fname,
            "relative_source": f"../{fname}",
            "target_filename": fname,
            "folder": folder,
            "is_checked": True,
            "is_excluded": False,
        }
    return plan


def test_batch_edits_auto_clear_selection_and_cancel_preserves_selection(
    tmp_path: Path,
) -> None:
    """Req 1 & AC 1-2: x, i, r, Ctrl+L, F2, +, - clear selected_paths on completion; modal cancel keeps selection."""
    ws = tmp_path / "ws"
    ws.mkdir()
    settings = _make_settings(tmp_path)

    async def _run() -> None:
        app = AutoSorterTUI(base_dir=str(ws), settings=settings, skip_wizard=True)
        app.plan = _build_plan(ws)

        async with app.run_test(size=(120, 36)) as pilot:
            app.rebuild_tree(run_validation=False)
            await pilot.pause(0.05)
            tree = app.query_one("#plan-tree", VimTree)
            tree.focus()

            async def _select_file(key: str) -> None:
                node = _find_node(
                    tree.root,
                    lambda n: isinstance(n.data, dict) and n.data.get("key") == key,
                )
                assert node is not None
                tree.select_node(node)
                tree.move_cursor(node)
                app.active_tree_node = node
                await pilot.pause(0.02)
                await pilot.press("space")
                await pilot.pause(0.02)

            # 1. 'x' clears selection and leaves [ ] marker
            await _select_file("inv_01.pdf")
            assert len(app.selected_paths) == 1
            await pilot.press("x")
            await pilot.pause(0.05)
            assert app.selected_paths == set()
            inv1_node = _find_node(
                tree.root,
                lambda n: (
                    isinstance(n.data, dict) and n.data.get("key") == "inv_01.pdf"
                ),
            )
            assert inv1_node is not None
            assert str(inv1_node.label).startswith("[ ] [EXCLUDED]")

            # 2. 'i' clears selection
            await _select_file("inv_01.pdf")
            assert len(app.selected_paths) == 1
            await pilot.press("i")
            await pilot.pause(0.05)
            assert app.selected_paths == set()

            # 3. 'Ctrl+L' clears selection
            await _select_file("inv_01.pdf")
            assert len(app.selected_paths) == 1
            await pilot.press("ctrl+l")
            await pilot.pause(0.05)
            assert app.selected_paths == set()

            # 4. '+' and '-' clear selection
            await _select_file("inv_02.pdf")
            assert len(app.selected_paths) == 1
            await pilot.press("+")
            await pilot.pause(0.05)
            assert app.selected_paths == set()

            await _select_file("inv_02.pdf")
            assert len(app.selected_paths) == 1
            await pilot.press("-")
            await pilot.pause(0.05)
            assert app.selected_paths == set()

            # 5. ReassignModal cancel preserves selection; confirm clears selection
            await _select_file("contract.docx")
            assert len(app.selected_paths) == 1
            await pilot.press("r")
            await pilot.pause(0.05)
            assert isinstance(app.screen, ReassignModal)
            await pilot.press("escape")
            await pilot.pause(0.05)
            assert len(app.selected_paths) == 1

            await pilot.press("r")
            await pilot.pause(0.05)
            assert isinstance(app.screen, ReassignModal)
            app.screen.query_one("#input-target-folder", Input).value = "Legal"
            await pilot.pause(0.02)
            app.screen.action_confirm()
            await pilot.pause(0.05)
            assert app.selected_paths == set()
            assert "contract.docx" in app.plan["Legal"]

            # 6. RenameModal cancel preserves selection; confirm clears selection
            await _select_file("notes.txt")
            assert len(app.selected_paths) == 1
            await pilot.press("f2")
            await pilot.pause(0.05)
            assert isinstance(app.screen, RenameModal)
            await pilot.press("escape")
            await pilot.pause(0.05)
            assert len(app.selected_paths) == 1

            await pilot.press("f2")
            await pilot.pause(0.05)
            assert isinstance(app.screen, RenameModal)
            app.screen.query_one("#input-name", Input).value = "notes_renamed"
            await pilot.pause(0.02)
            app.screen.action_confirm()
            await pilot.pause(0.05)
            assert app.selected_paths == set()
            assert "notes_renamed.txt" in app.plan["Documents"]

    asyncio.run(_run())


def test_f2_prioritizes_focused_unselected_folder_over_other_selected_file(
    tmp_path: Path,
) -> None:
    """Req 2: Pressing F2 on an unselected folder renames that folder instead of an earlier selected file."""
    ws = tmp_path / "ws"
    ws.mkdir()
    settings = _make_settings(tmp_path)

    async def _run() -> None:
        app = AutoSorterTUI(base_dir=str(ws), settings=settings, skip_wizard=True)
        app.plan = _build_plan(ws)

        async with app.run_test(size=(120, 36)) as pilot:
            app.rebuild_tree(run_validation=False)
            await pilot.pause(0.05)
            tree = app.query_one("#plan-tree", VimTree)
            tree.focus()

            # Select a file in Finance
            inv1 = _find_node(
                tree.root,
                lambda n: (
                    isinstance(n.data, dict) and n.data.get("key") == "inv_01.pdf"
                ),
            )
            assert inv1 is not None
            tree.select_node(inv1)
            tree.move_cursor(inv1)
            app.active_tree_node = inv1
            await pilot.press("space")
            await pilot.pause(0.02)
            assert len(app.selected_paths) == 1

            # Focus unselected folder Documents and press F2
            docs_folder = _find_node(
                tree.root,
                lambda n: (
                    isinstance(n.data, dict)
                    and not n.data.get("is_file")
                    and n.data.get("folder") == "Documents"
                ),
            )
            assert docs_folder is not None
            tree.select_node(docs_folder)
            tree.move_cursor(docs_folder)
            app.active_tree_node = docs_folder
            await pilot.pause(0.02)

            await pilot.press("f2")
            await pilot.pause(0.05)
            assert isinstance(app.screen, RenameModal)
            assert app.screen.is_folder is True
            assert app.screen.category == "Documents"

            app.screen.query_one("#input-name", Input).value = "Records"
            await pilot.pause(0.02)
            app.screen.action_confirm()
            await pilot.pause(0.05)

            assert "Records" in app.plan
            assert "Documents" not in app.plan
            assert app.selected_paths == set()

    asyncio.run(_run())


def test_escape_three_step_order_and_clear_button_compact_layout(
    tmp_path: Path,
) -> None:
    """Req 3 & 4 & AC 3: Escape cancels visual -> selected_paths -> search; Clear button resets and fits 80x24."""
    ws = tmp_path / "ws"
    ws.mkdir()
    settings = _make_settings(tmp_path)

    async def _run() -> None:
        app = AutoSorterTUI(base_dir=str(ws), settings=settings, skip_wizard=True)
        app.plan = _build_plan(ws)
        announced: list[str] = []
        orig_announce = app.announce

        def _capture_announce(message: str, *args: Any, **kwargs: Any) -> str:
            announced.append(message)
            return orig_announce(message, *args, **kwargs)

        app.announce = _capture_announce  # type: ignore[method-assign]

        async with app.run_test(size=(80, 24)) as pilot:
            app.rebuild_tree(run_validation=False)
            await pilot.pause(0.05)

            # Verify 80x24 compact/narrow height budget for #tree-summary-strip and Clear button
            strip = app.query_one("#tree-summary-strip")
            clear_btn = app.query_one("#btn-tree-clear-selection", Button)
            assert strip.region.height == 1
            assert clear_btn.region.height == 1
            assert clear_btn.content_region.width >= len("Clear")
            assert clear_btn.region.right <= strip.region.right

            tree = app.query_one("#plan-tree", VimTree)
            search_input = app.query_one("#tree-search-input", Input)
            await _set_search_query(app, pilot, "inv")
            tree.focus()

            inv1 = _find_node(
                tree.root,
                lambda n: (
                    isinstance(n.data, dict) and n.data.get("key") == "inv_01.pdf"
                ),
            )
            assert inv1 is not None
            tree.select_node(inv1)
            tree.move_cursor(inv1)
            app.active_tree_node = inv1
            await pilot.press("space")
            await pilot.press("v")
            await pilot.pause(0.02)

            assert app.visual_select_active is True
            assert len(app.selected_paths) == 1
            assert search_input.value == "inv"

            # Step 1: Escape cancels visual mode
            await pilot.press("escape")
            await pilot.pause(0.05)
            assert app.visual_select_active is False
            assert len(app.selected_paths) == 1
            assert search_input.value == "inv"

            # Step 2: Escape clears selected_paths
            await pilot.press("escape")
            await pilot.pause(0.05)
            assert app.selected_paths == set()
            assert search_input.value == "inv"

            # Step 3: Escape clears #tree-search-input
            await pilot.press("escape")
            await pilot.pause(0.05)
            assert search_input.value == ""
            assert any("Cleared tree search filter" in m for m in announced)

            # Clear button resets both selected_paths and visual_select_active in one click
            inv1_after = _find_node(
                tree.root,
                lambda n: (
                    isinstance(n.data, dict) and n.data.get("key") == "inv_01.pdf"
                ),
            )
            assert inv1_after is not None
            tree.select_node(inv1_after)
            tree.move_cursor(inv1_after)
            app.active_tree_node = inv1_after
            await pilot.press("space")
            await pilot.press("v")
            await pilot.pause(0.02)
            assert len(app.selected_paths) == 1
            assert app.visual_select_active is True

            await pilot.click("#btn-tree-clear-selection")
            await pilot.pause(0.05)
            assert app.selected_paths == set()
            assert app.visual_select_active is False
            assert tree.has_focus

    asyncio.run(_run())


def test_shift_down_then_shift_up_deselects_files_and_folder_children(
    tmp_path: Path,
) -> None:
    """Req 5 & AC 4: Shift+Down then Shift+Up shrinks selection back to prior boundary."""
    ws = tmp_path / "ws"
    ws.mkdir()
    settings = _make_settings(tmp_path)

    async def _run() -> None:
        app = AutoSorterTUI(base_dir=str(ws), settings=settings, skip_wizard=True)
        app.plan = _build_plan(ws)

        async with app.run_test(size=(120, 36)) as pilot:
            app.rebuild_tree(run_validation=False)
            await pilot.pause(0.05)
            tree = app.query_one("#plan-tree", VimTree)
            tree.focus()

            # Start on contract.docx (first file in Documents, which precedes Finance alphabetically)
            doc1 = _find_node(
                tree.root,
                lambda n: (
                    isinstance(n.data, dict) and n.data.get("key") == "contract.docx"
                ),
            )
            assert doc1 is not None
            tree.select_node(doc1)
            tree.move_cursor(doc1)
            app.active_tree_node = doc1
            await pilot.pause(0.02)

            # Shift+Down to notes.txt -> 2 files selected
            await pilot.press("shift+down")
            await pilot.pause(0.02)
            assert len(app.selected_paths) == 2

            # Shift+Down onto Finance folder -> adds Finance children (4 files total)
            await pilot.press("shift+down")
            await pilot.pause(0.02)
            assert len(app.selected_paths) == 4

            # Shift+Up back to notes.txt -> drops Finance children (back to 2 files)
            await pilot.press("shift+up")
            await pilot.pause(0.02)
            assert len(app.selected_paths) == 2
            assert app.plan["Finance"]["inv_01.pdf"].get("is_selected") is False
            assert app.plan["Finance"]["inv_02.pdf"].get("is_selected") is False

            # Shift+Up back to contract.docx -> back to 1 file
            await pilot.press("shift+up")
            await pilot.pause(0.02)
            assert len(app.selected_paths) == 1
            assert app.plan["Documents"]["notes.txt"].get("is_selected") is False

    asyncio.run(_run())


def test_mixed_folder_badge_and_visible_summary_counts(tmp_path: Path) -> None:
    """Req 6 & AC 5: Mixed inclusion folder displays [~] and #tree-summary-label shows visible/total counts."""
    ws = tmp_path / "ws"
    ws.mkdir()
    settings = _make_settings(tmp_path)

    async def _run() -> None:
        app = AutoSorterTUI(base_dir=str(ws), settings=settings, skip_wizard=True)
        app.plan = _build_plan(ws)

        async with app.run_test(size=(120, 36)) as pilot:
            app.rebuild_tree(run_validation=False)
            await pilot.pause(0.05)
            tree = app.query_one("#plan-tree", VimTree)
            tree.focus()

            # Initially Finance has 2/2 included -> [✓]
            fin_node = _find_node(
                tree.root,
                lambda n: (
                    isinstance(n.data, dict)
                    and not n.data.get("is_file")
                    and n.data.get("folder") == "Finance"
                ),
            )
            assert fin_node is not None
            assert "[✓]" in str(fin_node.label)

            # Exclude inv_01.pdf -> Finance has 1/2 included -> [~]
            inv1 = _find_node(
                tree.root,
                lambda n: (
                    isinstance(n.data, dict) and n.data.get("key") == "inv_01.pdf"
                ),
            )
            assert inv1 is not None
            tree.select_node(inv1)
            tree.move_cursor(inv1)
            app.active_tree_node = inv1
            await pilot.press("x")
            await pilot.pause(0.05)

            fin_mixed = _find_node(
                tree.root,
                lambda n: (
                    isinstance(n.data, dict)
                    and not n.data.get("is_file")
                    and n.data.get("folder") == "Finance"
                ),
            )
            assert fin_mixed is not None
            assert "[~]" in str(fin_mixed.label)

            # Refresh markers in place preserves [~]
            app.refresh_tree_selection_markers()
            await pilot.pause(0.02)
            assert "[~]" in str(fin_mixed.label)

            # Active search filter shows visible and total counts in #tree-summary-label
            await _set_search_query(app, pilot, "inv")
            summary_text = str(app.query_one("#tree-summary-label", Static).render())
            assert "Visible: 2/4 (1 inc)" in summary_text
            assert "Plan: 3/4 inc" in summary_text

    asyncio.run(_run())


def test_filtered_exec_modal_disables_zero_visible_and_focuses_full(
    tmp_path: Path,
) -> None:
    """Req 7 & AC 6: FilteredExecutionConfirmModal with 0 visible files disables visible button and focuses full."""
    ws = tmp_path / "ws"
    ws.mkdir()
    settings = _make_settings(tmp_path)

    async def _run() -> None:
        app = AutoSorterTUI(base_dir=str(ws), settings=settings, skip_wizard=True)
        announced: list[str] = []
        orig_announce = app.announce

        def _capture_announce(message: str, *args: Any, **kwargs: Any) -> str:
            announced.append(message)
            return orig_announce(message, *args, **kwargs)

        app.announce = _capture_announce  # type: ignore[method-assign]

        async with app.run_test(size=(120, 36)) as pilot:
            modal = FilteredExecutionConfirmModal(
                filter_query="zzz_no_match",
                visible_included_count=0,
                hidden_included_count=3,
                total_included_count=3,
                hidden_folders=["Finance", "Documents"],
            )
            app.push_screen(modal)
            await pilot.pause(0.05)

            btn_cancel = modal.query_one("#btn-filtered-exec-cancel", Button)
            btn_vis = modal.query_one("#btn-filtered-exec-visible", Button)
            btn_full = modal.query_one("#btn-filtered-exec-full", Button)
            assert btn_vis.disabled is True
            assert btn_cancel.has_focus is True
            assert btn_full.has_focus is False
            assert btn_full.variant == "primary"
            assert any("Execute Visible Only is disabled" in m for m in announced)

    asyncio.run(_run())


def test_visible_only_validation_ignores_hidden_critical_errors(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """Req 8: Critical validation errors on hidden files do not block Execute Visible Only."""
    monkeypatch.setenv("AUTOSORTER_APP_DIR", str(tmp_path / "app_dir"))
    ws = tmp_path / "ws"
    ws.mkdir()
    good_file = ws / "inv_good.txt"
    bad_file = ws / "hidden_bad.txt"
    good_file.write_text("Quarterly invoice", encoding="utf-8")
    bad_file.write_text("Bad file", encoding="utf-8")

    settings = _make_settings(
        tmp_path,
        KEYWORD_RULES={"invoice": "Invoices"},
    )

    async def _run() -> None:
        app = AutoSorterTUI(base_dir=str(ws), settings=settings, skip_wizard=True)
        try:
            async with app.run_test(size=(120, 36)) as pilot:
                app.action_scan_directory()
                await _wait_for_idle(app, pilot)

                # Inject an invalid-rename critical error on the hidden file
                app.plan["BrokenFolder"] = {
                    "hidden_bad.txt": {
                        "__type__": "file",
                        "filepath": str(bad_file),
                        "source_path": "hidden_bad.txt",
                        "target_filename": "bad<name>.txt",
                        "folder": "BrokenFolder",
                        "is_checked": True,
                        "is_excluded": False,
                    }
                }
                # Remove hidden_bad.txt from any other folder in plan
                for folder_k, folder_v in list(app.plan.items()):
                    if folder_k != "BrokenFolder" and isinstance(folder_v, dict):
                        folder_v.pop("hidden_bad.txt", None)

                app.rebuild_tree(run_validation=True)
                await _wait_for_idle(app, pilot)
                assert app.has_critical_errors is True

                # Filter to 'inv_good' so the broken file is hidden
                await _set_search_query(app, pilot, "inv_good")
                app.query_one("#plan-tree", VimTree).focus()
                await pilot.pause(0.02)

                # Ctrl+E opens FilteredExecutionConfirmModal even though full plan has critical errors
                await pilot.press("ctrl+e")
                await pilot.pause(0.05)
                assert isinstance(app.screen, FilteredExecutionConfirmModal)

                # Execute Visible Only succeeds because visible subset is valid
                await pilot.click("#btn-filtered-exec-visible")
                for _ in range(100):
                    await pilot.pause(0.05)
                    if (ws / "Invoices" / "inv_good.txt").exists():
                        break
                await _wait_for_idle(app, pilot)
                assert (ws / "Invoices" / "inv_good.txt").exists()
                assert bad_file.exists()
        finally:
            if app.app_session is not None:
                app.app_session.close()

    asyncio.run(_run())


def test_partial_sort_prunes_moved_edits_preserves_hidden_clears_exhausted_filter_and_ctrl_b(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """Req 9 & 10 & AC 7: Partial sort prunes moved edits, preserves hidden edits, clears exhausted filter, and avoids false Ctrl+B warning."""
    monkeypatch.setenv("AUTOSORTER_APP_DIR", str(tmp_path / "app_dir"))
    ws = tmp_path / "ws_partial"
    ws.mkdir()
    inv1 = ws / "inv_01.txt"
    notes = ws / "family_notes.txt"
    inv1.write_text("Quarterly billing invoice 01", encoding="utf-8")
    notes.write_text("Personal family notes draft", encoding="utf-8")

    settings = _make_settings(
        tmp_path,
        KEYWORD_RULES={
            "invoice": "Invoices",
            "notes": "Notes",
        },
    )

    async def _run_preserve_hidden() -> None:
        app = AutoSorterTUI(base_dir=str(ws), settings=settings, skip_wizard=True)
        try:
            async with app.run_test(size=(120, 36)) as pilot:
                app.action_scan_directory()
                await _wait_for_idle(app, pilot)
                tree = app.query_one("#plan-tree", VimTree)
                tree.focus()

                # Manually lock inv_01.txt AND exclude family_notes.txt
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
                await pilot.press("ctrl+l")
                await pilot.pause(0.05)

                notes_node = _find_node(
                    tree.root,
                    lambda n: (
                        isinstance(n.data, dict)
                        and n.data.get("key") == "family_notes.txt"
                    ),
                )
                assert notes_node is not None
                tree.select_node(notes_node)
                tree.move_cursor(notes_node)
                app.active_tree_node = notes_node
                await pilot.press("x")
                await pilot.pause(0.05)

                # Include a second unedited hidden file so FilteredExecutionConfirmModal triggers
                extra = ws / "extra_notes.txt"
                extra.write_text("Another notes file", encoding="utf-8")
                app.action_scan_directory()
                await _wait_for_idle(app, pilot)

                # Filter to 'inv' and Execute Visible Only
                await _set_search_query(app, pilot, "inv")
                tree.focus()
                await pilot.press("ctrl+e")
                await pilot.pause(0.05)
                assert isinstance(app.screen, FilteredExecutionConfirmModal)
                await pilot.click("#btn-filtered-exec-visible")
                for _ in range(100):
                    await pilot.pause(0.05)
                    if (ws / "Invoices" / "inv_01.txt").exists():
                        break
                await _wait_for_idle(app, pilot)

                # 1. Exhausted search filter 'inv' was auto-cleared on rescan
                assert app.query_one("#tree-search-input", Input).value == ""
                # 2. Moved file inv_01.txt was pruned from _manual_plan_edits and locked_files
                assert not any("inv_01.txt" in k for k in app._manual_plan_edits)
                assert not any("inv_01.txt" in k for k in app.locked_files)
                # 3. Hidden unmoved file family_notes.txt preserved its exclusion!
                assert app.plan["Notes"]["family_notes.txt"]["is_excluded"] is True
                assert any("family_notes.txt" in k for k in app._manual_plan_edits)
        finally:
            if app.app_session is not None:
                app.app_session.close()

    asyncio.run(_run_preserve_hidden())

    # Part 2: Workspace where ONLY the moved visible file had a lock -> Ctrl+B opens DirectorySelectModal without false UnsavedWorkspaceSwitchModal
    ws_clean = tmp_path / "ws_clean_switch"
    ws_clean.mkdir()
    ws_other = tmp_path / "ws_other"
    ws_other.mkdir()
    (ws_clean / "inv_only.txt").write_text(
        "Quarterly billing invoice", encoding="utf-8"
    )
    (ws_clean / "plain_notes.txt").write_text("Personal family notes", encoding="utf-8")

    async def _run_clean_switch() -> None:
        app = AutoSorterTUI(base_dir=str(ws_clean), settings=settings, skip_wizard=True)
        try:
            async with app.run_test(size=(120, 36)) as pilot:
                app.action_scan_directory()
                await _wait_for_idle(app, pilot)
                tree = app.query_one("#plan-tree", VimTree)
                tree.focus()

                # Lock inv_only.txt (no edits on plain_notes.txt)
                inv_node = _find_node(
                    tree.root,
                    lambda n: (
                        isinstance(n.data, dict) and n.data.get("key") == "inv_only.txt"
                    ),
                )
                assert inv_node is not None
                tree.select_node(inv_node)
                tree.move_cursor(inv_node)
                app.active_tree_node = inv_node
                await pilot.press("ctrl+l")
                await pilot.pause(0.05)

                # Filter to 'inv_only' and run Execute Visible Only
                await _set_search_query(app, pilot, "inv_only")
                tree.focus()
                await pilot.press("ctrl+e")
                await pilot.pause(0.05)
                assert isinstance(app.screen, FilteredExecutionConfirmModal)
                await pilot.click("#btn-filtered-exec-visible")
                for _ in range(100):
                    await pilot.pause(0.05)
                    if (ws_clean / "Invoices" / "inv_only.txt").exists():
                        break
                await _wait_for_idle(app, pilot)

                # Exhausted filter cleared and zero stale locks/edits remain
                assert app.query_one("#tree-search-input", Input).value == ""
                assert app._manual_plan_edits == {}
                assert app.locked_files == {}

                # Dismiss post-sort AuditReportModal if shown, then press Ctrl+B
                if (
                    not isinstance(app.screen, DirectorySelectModal)
                    and len(app.screen_stack) > 1
                ):
                    await pilot.press("escape")
                    await pilot.pause(0.05)

                # Ctrl+B opens DirectorySelectModal and selecting ws_other switches directly without UnsavedWorkspaceSwitchModal
                tree.focus()
                await pilot.press("ctrl+b")
                await pilot.pause(0.05)
                assert isinstance(app.screen, DirectorySelectModal)
                app.screen.dismiss(str(ws_other))
                await pilot.pause(0.1)
                assert not isinstance(app.screen, UnsavedWorkspaceSwitchModal)
                assert Path(app.base_dir).resolve() == ws_other.resolve()
        finally:
            if app.app_session is not None:
                app.app_session.close()

    asyncio.run(_run_clean_switch())
