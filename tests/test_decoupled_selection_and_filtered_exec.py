"""Acceptance and regression tests for decoupled edit selection vs. plan inclusion."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from textual.widgets import Button, Input, Static, Tree

from app.config import AppSettings
from app.ui.modals.command_palette import DEFAULT_COMMAND_CATALOG
from app.ui.modals.edit import (
    FilteredExecutionConfirmModal,
    ReassignModal,
    RenameModal,
)
from app.ui.tui import AutoSorterTUI
from app.ui.widgets.vim_tree import VimTree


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


def _collect_visible_file_names(tree: Tree[Any]) -> set[str]:
    names: set[str] = set()
    stack = [tree.root]
    while stack:
        node = stack.pop()
        data = getattr(node, "data", None)
        if isinstance(data, dict) and data.get("is_file"):
            info = data.get("info")
            if isinstance(info, dict):
                names.add(str(info.get("target_filename") or data.get("key") or ""))
            else:
                names.add(str(data.get("key") or ""))
        stack.extend(list(getattr(node, "children", [])))
    return names


def _build_seven_file_plan(ws: Path) -> dict[str, Any]:
    files = [
        ("Finance", "inv_01.pdf", "Invoice 01"),
        ("Finance", "inv_02.pdf", "Invoice 02"),
        ("Finance", "receipt.png", "Receipt image"),
        ("Documents", "contract.docx", "Service contract"),
        ("Documents", "notes.txt", "Meeting notes"),
        ("Media", "photo.jpg", "Team photo"),
        ("Archives", "archive.zip", "Backup bundle"),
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


def test_ac1_scan_7_files_marks_7_of_7_included_and_0_of_7_selected(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """AC 1: Scanning a 7-file workspace marks 7/7 files as included for Ctrl+E and 0/7 selected for edits."""
    monkeypatch.setenv("AUTOSORTER_APP_DIR", str(tmp_path / "app_dir"))
    ws = tmp_path / "workspace"
    ws.mkdir()
    filenames = [
        "inv_01.txt",
        "inv_02.txt",
        "contract.txt",
        "notes.md",
        "summary.csv",
        "report.json",
        "readme.log",
    ]
    for idx, fname in enumerate(filenames, start=1):
        (ws / fname).write_text(
            f"Sample workspace document {idx}: quarterly billing statement",
            encoding="utf-8",
        )

    settings = _make_settings(
        tmp_path,
        KEYWORD_RULES={"billing": "Finance/Billing"},
    )

    async def _run() -> None:
        app = AutoSorterTUI(base_dir=str(ws), settings=settings, skip_wizard=True)
        try:
            async with app.run_test(size=(120, 36)) as pilot:
                app.action_scan_directory()
                await _wait_for_idle(app, pilot)

                all_files = app._collect_file_nodes_from_dict(app.plan)
                assert len(all_files) == 7
                assert all(fi.get("is_checked") is True for fi in all_files)
                assert all(fi.get("is_excluded", False) is False for fi in all_files)
                assert all(fi.get("is_selected", False) is False for fi in all_files)
                assert app.selected_paths == set()
                assert app.excluded_paths == set()

                summary_text = str(
                    app.query_one("#tree-summary-label", Static).render()
                )
                assert "Selection: 0 selected" in summary_text
                assert "Plan: 7 of 7 included" in summary_text

                exec_files = app._collect_file_nodes_from_dict(
                    app._get_executable_plan()
                )
                assert len(exec_files) == 7
        finally:
            if app.app_session is not None:
                app.app_session.close()

    asyncio.run(_run())


def test_ac2_single_focused_file_f2_r_x_with_zero_selected_updates_only_focused_file(
    tmp_path: Path,
) -> None:
    """AC 2: Pressing F2, r, or x on one file with zero selected items updates only that file (1/7), leaving 6/7 included."""
    ws = tmp_path / "ws"
    ws.mkdir()
    settings = _make_settings(tmp_path)

    async def _run() -> None:
        app = AutoSorterTUI(base_dir=str(ws), settings=settings, skip_wizard=True)
        app.plan = _build_seven_file_plan(ws)

        async with app.run_test(size=(120, 36)) as pilot:
            app.rebuild_tree(run_validation=False)
            await pilot.pause(0.05)
            tree = app.query_one("#plan-tree", VimTree)
            tree.focus()

            # 1. F2 on focused file with 0 selected -> single-file RenameModal
            inv_node = _find_node(
                tree.root,
                lambda n: (
                    isinstance(n.data, dict) and n.data.get("key") == "inv_01.pdf"
                ),
            )
            assert inv_node is not None
            tree.select_node(inv_node)
            app.active_tree_node = inv_node
            await pilot.pause(0.02)

            await pilot.press("f2")
            await pilot.pause(0.05)
            assert isinstance(app.screen, RenameModal)
            rename_modal = app.screen
            assert rename_modal.files is None
            rename_modal.query_one("#input-name", Input).value = "inv_01_renamed"
            await pilot.pause(0.02)
            rename_modal.action_confirm()
            await pilot.pause(0.05)

            assert "inv_01_renamed.pdf" in app.plan["Finance"]
            assert "inv_02.pdf" in app.plan["Finance"]
            assert app.selected_paths == set()

            # 2. 'r' on focused file with 0 selected -> moves only 1/7 file
            notes_node = _find_node(
                tree.root,
                lambda n: isinstance(n.data, dict) and n.data.get("key") == "notes.txt",
            )
            assert notes_node is not None
            tree.select_node(notes_node)
            app.active_tree_node = notes_node
            await pilot.pause(0.02)

            await pilot.press("r")
            await pilot.pause(0.05)
            assert isinstance(app.screen, ReassignModal)
            reassign_modal = app.screen
            reassign_modal.query_one("#input-target-folder", Input).value = "Legal"
            await pilot.pause(0.02)
            reassign_modal.action_confirm()
            await pilot.pause(0.05)

            assert "notes.txt" in app.plan["Legal"]
            assert "contract.docx" in app.plan["Documents"]

            # 3. 'x' on focused file with 0 selected -> excludes only 1/7 file, leaving 6/7 included
            archive_node = _find_node(
                tree.root,
                lambda n: (
                    isinstance(n.data, dict) and n.data.get("key") == "archive.zip"
                ),
            )
            assert archive_node is not None
            tree.select_node(archive_node)
            app.active_tree_node = archive_node
            await pilot.pause(0.02)

            await pilot.press("x")
            await pilot.pause(0.05)

            all_files = app._collect_file_nodes_from_dict(app.plan)
            included_files = [
                fi for fi in all_files if not fi.get("is_excluded", False)
            ]
            assert len(included_files) == 6
            assert app.plan["Archives"]["archive.zip"]["is_excluded"] is True
            assert app.selected_paths == set()

            summary_text = str(app.query_one("#tree-summary-label", Static).render())
            assert "Selection: 0 selected" in summary_text
            assert "Plan: 6 of 7 included" in summary_text

            updated_archive_node = _find_node(
                tree.root,
                lambda n: (
                    isinstance(n.data, dict) and n.data.get("key") == "archive.zip"
                ),
            )
            assert updated_archive_node is not None
            assert "[ ] [EXCLUDED]" in str(updated_archive_node.label)

    asyncio.run(_run())


def test_ac3_multi_select_space_visual_and_shift_arrows_target_only_two_files(
    tmp_path: Path,
) -> None:
    """AC 3: Selecting two files with Space or v + Down or Shift+Down causes r and F2 to target only those 2 files."""
    ws = tmp_path / "ws"
    ws.mkdir()
    settings = _make_settings(tmp_path)

    async def _run() -> None:
        app = AutoSorterTUI(base_dir=str(ws), settings=settings, skip_wizard=True)
        app.plan = _build_seven_file_plan(ws)

        async with app.run_test(size=(120, 36)) as pilot:
            app.rebuild_tree(run_validation=False)
            await pilot.pause(0.05)
            tree = app.query_one("#plan-tree", VimTree)
            tree.focus()

            # Part A: Space selection of 2 files -> F2 targets 2 files
            inv1 = _find_node(
                tree.root,
                lambda n: (
                    isinstance(n.data, dict) and n.data.get("key") == "inv_01.pdf"
                ),
            )
            inv2 = _find_node(
                tree.root,
                lambda n: (
                    isinstance(n.data, dict) and n.data.get("key") == "inv_02.pdf"
                ),
            )
            assert inv1 is not None and inv2 is not None
            tree.select_node(inv1)
            app.active_tree_node = inv1
            await pilot.pause(0.02)
            await pilot.press("space")
            await pilot.pause(0.02)

            inv2_after = _find_node(
                tree.root,
                lambda n: (
                    isinstance(n.data, dict) and n.data.get("key") == "inv_02.pdf"
                ),
            )
            assert inv2_after is not None
            tree.select_node(inv2_after)
            app.active_tree_node = inv2_after
            await pilot.pause(0.02)
            await pilot.press("space")
            await pilot.pause(0.02)

            assert len(app.selected_paths) == 2
            summary_text = str(app.query_one("#tree-summary-label", Static).render())
            assert "Selection: 2 selected" in summary_text
            assert "Plan: 7 of 7 included" in summary_text

            await pilot.press("f2")
            await pilot.pause(0.05)
            assert isinstance(app.screen, RenameModal)
            assert app.screen.files is not None
            assert len(app.screen.files) == 2
            await pilot.press("escape")
            await pilot.pause(0.05)

            # Clear persistent selection with 'a' twice (select all 7 -> deselect all 7)
            await pilot.press("a")
            await pilot.pause(0.02)
            await pilot.press("a")
            await pilot.pause(0.02)
            assert len(app.selected_paths) == 0

            # Part B: 'v' + Down arrow visual range across 2 files -> F2 targets 2 files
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

            await pilot.press("v")
            await pilot.pause(0.02)
            await pilot.press("down")
            await pilot.pause(0.02)
            assert app.visual_select_active is True
            assert len(app.visual_selected_nodes) == 2

            await pilot.press("f2")
            await pilot.pause(0.05)
            assert isinstance(app.screen, RenameModal)
            assert app.screen.files is not None
            assert len(app.screen.files) == 2
            await pilot.press("escape")
            await pilot.pause(0.05)
            assert app.visual_select_active is False

            # Clear committed selection before testing Shift+Down / Shift+Up
            tree.focus()
            app.selected_paths.clear()
            app.refresh_tree_selection_markers()
            await pilot.pause(0.02)
            assert len(app.selected_paths) == 0

            # Part C: Shift+Down extends selection without pressing 'v' first -> 'r' reassigns only those 2 files
            fin1 = _find_node(
                tree.root,
                lambda n: (
                    isinstance(n.data, dict) and n.data.get("key") == "inv_01.pdf"
                ),
            )
            assert fin1 is not None
            tree.select_node(fin1)
            tree.move_cursor(fin1)
            app.active_tree_node = fin1
            await pilot.pause(0.02)

            await pilot.press("shift+down")
            await pilot.pause(0.02)
            assert len(app.selected_paths) == 2

            await pilot.press("r")
            await pilot.pause(0.05)
            assert isinstance(app.screen, ReassignModal)
            app.screen.query_one("#input-target-folder", Input).value = "Accounting"
            await pilot.pause(0.02)
            app.screen.action_confirm()
            await pilot.pause(0.05)

            assert set(app.plan["Accounting"].keys()) == {"inv_01.pdf", "inv_02.pdf"}
            assert set(app.plan["Finance"].keys()) == {"receipt.png"}

            # Part D: Shift+Up also extends selection upward across adjacent files
            app.selected_paths.clear()
            app.refresh_tree_selection_markers()
            notes_n = _find_node(
                tree.root,
                lambda n: isinstance(n.data, dict) and n.data.get("key") == "notes.txt",
            )
            assert notes_n is not None
            tree.focus()
            tree.select_node(notes_n)
            tree.move_cursor(notes_n)
            app.active_tree_node = notes_n
            await pilot.pause(0.02)
            await pilot.press("shift+up")
            await pilot.pause(0.02)
            assert len(app.selected_paths) == 2

    asyncio.run(_run())


def test_ac4_folder_lock_rating_summary_buttons_command_palette_and_shortcuts_toggle(
    tmp_path: Path,
) -> None:
    """AC 4 & Req 5: Ctrl+L, +, - on folder update all visible files in folder; Invert/Collapse/Expand work via buttons & Command Palette."""
    ws = tmp_path / "ws"
    ws.mkdir()
    settings = _make_settings(tmp_path)

    for name in ("q1_inv.pdf", "q1_tax.pdf", "q2_inv.pdf", "misc.txt"):
        (ws / name).write_text(name, encoding="utf-8")

    async def _run() -> None:
        app = AutoSorterTUI(base_dir=str(ws), settings=settings, skip_wizard=True)
        app.plan = {
            "Finance": {
                "Q1": {
                    "q1_inv.pdf": {
                        "__type__": "file",
                        "filepath": str(ws / "q1_inv.pdf"),
                        "source_path": "q1_inv.pdf",
                        "target_filename": "q1_inv.pdf",
                        "folder": "Finance/Q1",
                        "is_checked": True,
                        "is_excluded": False,
                    },
                    "q1_tax.pdf": {
                        "__type__": "file",
                        "filepath": str(ws / "q1_tax.pdf"),
                        "source_path": "q1_tax.pdf",
                        "target_filename": "q1_tax.pdf",
                        "folder": "Finance/Q1",
                        "is_checked": True,
                        "is_excluded": False,
                    },
                },
                "Q2": {
                    "q2_inv.pdf": {
                        "__type__": "file",
                        "filepath": str(ws / "q2_inv.pdf"),
                        "source_path": "q2_inv.pdf",
                        "target_filename": "q2_inv.pdf",
                        "folder": "Finance/Q2",
                        "is_checked": True,
                        "is_excluded": False,
                    },
                },
            },
            "Misc": {
                "misc.txt": {
                    "__type__": "file",
                    "filepath": str(ws / "misc.txt"),
                    "source_path": "misc.txt",
                    "target_filename": "misc.txt",
                    "folder": "Misc",
                    "is_checked": True,
                    "is_excluded": False,
                },
            },
        }

        async with app.run_test(size=(120, 36)) as pilot:
            app.rebuild_tree(run_validation=False)
            await pilot.pause(0.05)
            tree = app.query_one("#plan-tree", VimTree)
            tree.focus()

            finance_node = _find_node(
                tree.root,
                lambda n: (
                    isinstance(n.data, dict)
                    and not n.data.get("is_file")
                    and n.data.get("folder") == "Finance"
                ),
            )
            assert finance_node is not None
            tree.select_node(finance_node)
            app.active_tree_node = finance_node
            await pilot.pause(0.02)

            # Ctrl+L on Finance folder locks all 3 nested files recursively, leaving Misc unlocked
            await pilot.press("ctrl+l")
            await pilot.pause(0.05)
            assert app.plan["Finance"]["Q1"]["q1_inv.pdf"]["is_locked"] is True
            assert app.plan["Finance"]["Q1"]["q1_tax.pdf"]["is_locked"] is True
            assert app.plan["Finance"]["Q2"]["q2_inv.pdf"]["is_locked"] is True
            assert app.plan["Misc"]["misc.txt"].get("is_locked", False) is False

            # Rating '+' and '-' on Finance folder while filtered to 'inv' only rates visible matching files
            await _set_search_query(app, pilot, "inv")
            tree.focus()
            finance_filtered = _find_node(
                tree.root,
                lambda n: (
                    isinstance(n.data, dict)
                    and not n.data.get("is_file")
                    and n.data.get("folder") == "Finance"
                ),
            )
            assert finance_filtered is not None
            tree.select_node(finance_filtered)
            app.active_tree_node = finance_filtered
            await pilot.pause(0.02)

            await pilot.press("+")
            await pilot.pause(0.05)
            assert app.plan["Finance"]["Q1"]["q1_inv.pdf"]["rating"] == "positive"
            assert app.plan["Finance"]["Q2"]["q2_inv.pdf"]["rating"] == "positive"
            assert app.plan["Finance"]["Q1"]["q1_tax.pdf"].get("rating") is None

            finance_filtered_2 = _find_node(
                tree.root,
                lambda n: (
                    isinstance(n.data, dict)
                    and not n.data.get("is_file")
                    and n.data.get("folder") == "Finance"
                ),
            )
            assert finance_filtered_2 is not None
            tree.select_node(finance_filtered_2)
            app.active_tree_node = finance_filtered_2
            await pilot.press("-")
            await pilot.pause(0.05)
            assert app.plan["Finance"]["Q1"]["q1_inv.pdf"]["rating"] == "negative"
            assert app.plan["Finance"]["Q2"]["q2_inv.pdf"]["rating"] == "negative"

            # Clear filter
            await _set_search_query(app, pilot, "")

            # Verify Command Palette catalog entries exist
            catalog_actions = {entry.action_name for entry in DEFAULT_COMMAND_CATALOG}
            assert "action_invert_selection" in catalog_actions
            assert "action_collapse_all" in catalog_actions
            assert "action_expand_all" in catalog_actions

            # Select Misc (1 file), then click Invert button -> selects the 3 Finance files instead
            misc_node = _find_node(
                tree.root,
                lambda n: isinstance(n.data, dict) and n.data.get("key") == "misc.txt",
            )
            assert misc_node is not None
            app.active_tree_node = misc_node
            app.action_toggle_selection()
            await pilot.pause(0.02)
            assert len(app.selected_paths) == 1

            await pilot.click("#btn-tree-invert-selection")
            await pilot.pause(0.05)
            assert len(app.selected_paths) == 3
            assert app.plan["Misc"]["misc.txt"]["is_selected"] is False
            assert app.plan["Finance"]["Q1"]["q1_inv.pdf"]["is_selected"] is True

            # Collapse All & Expand All preserve state in _tree_expansion_memory across rebuild_tree
            await pilot.click("#btn-tree-collapse-all")
            await pilot.pause(0.05)
            assert all(not ch.is_expanded for ch in tree.root.children)
            app.rebuild_tree(run_validation=False)
            await pilot.pause(0.05)
            assert all(not ch.is_expanded for ch in tree.root.children)

            await pilot.click("#btn-tree-expand-all")
            await pilot.pause(0.05)
            assert all(ch.is_expanded for ch in tree.root.children)

            # Verify ENABLE_CHARACTER_KEY_SHORTCUTS = False blocks character keys while keeping buttons/Command Palette active
            app.settings._settings_model.ENABLE_CHARACTER_KEY_SHORTCUTS = False
            tree.focus()
            prev_selected = set(app.selected_paths)
            await pilot.press("a")
            await pilot.pause(0.02)
            assert app.selected_paths == prev_selected

            await pilot.press("ctrl+k")
            await pilot.pause(0.05)
            app.screen.query_one("#palette-input", Input).value = "Invert Selection"
            await pilot.pause(0.05)
            await pilot.press("enter")
            await pilot.pause(0.05)
            assert len(app.selected_paths) == 1
            assert app.query_one("#btn-tree-invert-selection", Button) is not None

    asyncio.run(_run())


def test_ac5_rich_tree_search_badges_prefixes_negation_and_or_queries(
    tmp_path: Path,
) -> None:
    """AC 5: Searching #tree-search-input for status/routing badges, prefixes, ! negation, and | OR returns matching nodes."""
    ws = tmp_path / "ws"
    ws.mkdir()
    settings = _make_settings(tmp_path)

    file_specs = [
        ("Alpha", "locked_inv.pdf", {"is_locked": True, "routed_by": "keyword"}),
        ("Beta", "ext_bundle.zip", {"routed_by": "extension_category"}),
        ("Gamma", "cluster_notes.docx", {"routed_by": "clustering"}),
        ("Delta", "fallback_misc.txt", {"routed_by": "fallback"}),
        ("Epsilon", "warn_broken.pdf", {"routed_by": "learned"}),
        ("Zeta", "dup_report.pdf", {"routed_by": "learned"}),
        (
            "Eta",
            "skipped_img.png",
            {"is_excluded": True, "is_checked": False, "routed_by": "learned"},
        ),
    ]
    plan: dict[str, Any] = {}
    warn_abs_path = ""
    dup_target_abs = str((ws / "Zeta" / "dup_report.pdf").resolve()).replace("\\", "/")

    for folder, fname, extra in file_specs:
        fpath = ws / fname
        fpath.write_text(fname, encoding="utf-8")
        if fname == "warn_broken.pdf":
            warn_abs_path = str(fpath.resolve()).replace("\\", "/")
        info: dict[str, Any] = {
            "__type__": "file",
            "filepath": str(fpath),
            "source_path": fname,
            "target_filename": fname,
            "folder": folder,
            "is_checked": True,
            "is_excluded": False,
        }
        info.update(extra)
        plan.setdefault(folder, {})[fname] = info

    async def _run() -> None:
        app = AutoSorterTUI(base_dir=str(ws), settings=settings, skip_wizard=True)
        app.plan = plan
        app.warning_paths = {warn_abs_path}
        app.collision_paths = {dup_target_abs}

        async with app.run_test(size=(120, 36)) as pilot:
            app.rebuild_tree(run_validation=False)
            await pilot.pause(0.05)
            tree = app.query_one("#plan-tree", VimTree)

            expected_queries: list[tuple[str, set[str]]] = [
                ("locked", {"locked_inv.pdf"}),
                ("keyword", {"locked_inv.pdf"}),
                ("ext", {"ext_bundle.zip"}),
                ("cluster", {"cluster_notes.docx"}),
                ("fallback", {"fallback_misc.txt"}),
                ("warn", {"warn_broken.pdf"}),
                ("collision", {"dup_report.pdf"}),
                ("route:fallback", {"fallback_misc.txt"}),
                ("status:collision", {"dup_report.pdf"}),
                (
                    "route:fallback | status:collision",
                    {"fallback_misc.txt", "dup_report.pdf"},
                ),
                ("ext:pdf", {"locked_inv.pdf", "warn_broken.pdf", "dup_report.pdf"}),
                ("status:excluded", {"skipped_img.png"}),
                ("keyword | route:fallback", {"locked_inv.pdf", "fallback_misc.txt"}),
                (
                    "!locked",
                    {
                        "ext_bundle.zip",
                        "cluster_notes.docx",
                        "fallback_misc.txt",
                        "warn_broken.pdf",
                        "dup_report.pdf",
                        "skipped_img.png",
                    },
                ),
            ]

            for query, expected_names in expected_queries:
                await _set_search_query(app, pilot, query)
                visible_names = _collect_visible_file_names(tree)
                assert visible_names == expected_names, (
                    f"Query {query!r} returned {visible_names}, expected {expected_names}"
                )

    asyncio.run(_run())


def test_ac6_ctrl_e_filtered_execution_confirm_modal_visible_only_vs_full_plan(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """AC 6: Pressing Ctrl+E while #tree-search-input hides included files opens FilteredExecutionConfirmModal, and Execute Visible Only moves only visible included files."""
    monkeypatch.setenv("AUTOSORTER_APP_DIR", str(tmp_path / "app_dir"))
    ws = tmp_path / "workspace"
    ws.mkdir()

    inv1 = ws / "inv_01.txt"
    inv2 = ws / "inv_02.txt"
    notes = ws / "family_notes.txt"
    inv1.write_text("Quarterly billing invoice 01", encoding="utf-8")
    inv2.write_text("Quarterly billing invoice 02", encoding="utf-8")
    notes.write_text("Personal family notes draft", encoding="utf-8")

    settings = _make_settings(
        tmp_path,
        KEYWORD_RULES={
            "invoice": "Invoices",
            "notes": "Notes",
        },
    )

    async def _run_visible_only() -> None:
        app = AutoSorterTUI(base_dir=str(ws), settings=settings, skip_wizard=True)
        try:
            async with app.run_test(size=(120, 36)) as pilot:
                app.action_scan_directory()
                await _wait_for_idle(app, pilot)

                # Filter to 'inv' so family_notes.txt (included) is hidden
                await _set_search_query(app, pilot, "inv")
                app.query_one("#plan-tree", VimTree).focus()
                await pilot.pause(0.02)

                # 1. Press Ctrl+E -> FilteredExecutionConfirmModal opens; Cancel moves nothing
                await pilot.press("ctrl+e")
                await pilot.pause(0.05)
                assert isinstance(app.screen, FilteredExecutionConfirmModal)
                assert app.screen.visible_included_count == 2
                assert app.screen.hidden_included_count == 1
                assert app.screen.total_included_count == 3

                await pilot.click("#btn-filtered-exec-cancel")
                await pilot.pause(0.05)
                assert not isinstance(app.screen, FilteredExecutionConfirmModal)
                assert inv1.exists() and inv2.exists() and notes.exists()

                # 2. Press Ctrl+E again -> Execute Visible Only moves ONLY inv_01.txt & inv_02.txt
                await pilot.press("ctrl+e")
                await pilot.pause(0.05)
                assert isinstance(app.screen, FilteredExecutionConfirmModal)
                await pilot.click("#btn-filtered-exec-visible")
                for _ in range(100):
                    await pilot.pause(0.05)
                    if (ws / "Invoices" / "inv_01.txt").exists() and (
                        ws / "Invoices" / "inv_02.txt"
                    ).exists():
                        break
                await _wait_for_idle(app, pilot)

                assert (ws / "Invoices" / "inv_01.txt").exists()
                assert (ws / "Invoices" / "inv_02.txt").exists()
                assert not inv1.exists()
                assert not inv2.exists()
                # Hidden included file remains untouched at its original root location!
                assert notes.exists()
                assert not (ws / "Notes" / "family_notes.txt").exists()
        finally:
            if app.app_session is not None:
                app.app_session.close()

    asyncio.run(_run_visible_only())

    # 3. Verify 'Execute Full Plan' moves both visible and hidden included files
    ws_full = tmp_path / "workspace_full"
    ws_full.mkdir()
    f_vis = ws_full / "inv_full.txt"
    f_hid = ws_full / "notes_full.txt"
    f_vis.write_text("Quarterly billing invoice full", encoding="utf-8")
    f_hid.write_text("Personal family notes full", encoding="utf-8")

    async def _run_full_plan() -> None:
        app = AutoSorterTUI(base_dir=str(ws_full), settings=settings, skip_wizard=True)
        try:
            async with app.run_test(size=(120, 36)) as pilot:
                app.action_scan_directory()
                await _wait_for_idle(app, pilot)

                await _set_search_query(app, pilot, "inv")
                app.query_one("#plan-tree", VimTree).focus()
                await pilot.press("ctrl+e")
                await pilot.pause(0.05)
                assert isinstance(app.screen, FilteredExecutionConfirmModal)
                await pilot.click("#btn-filtered-exec-full")
                for _ in range(100):
                    await pilot.pause(0.05)
                    if (ws_full / "Invoices" / "inv_full.txt").exists() and (
                        ws_full / "Notes" / "notes_full.txt"
                    ).exists():
                        break
                await _wait_for_idle(app, pilot)

                assert (ws_full / "Invoices" / "inv_full.txt").exists()
                assert (ws_full / "Notes" / "notes_full.txt").exists()
        finally:
            if app.app_session is not None:
                app.app_session.close()

    asyncio.run(_run_full_plan())


def _collect_all_tree_nodes(root: Any) -> list[Any]:
    nodes: list[Any] = []
    stack = list(reversed(list(getattr(root, "children", []))))
    while stack:
        node = stack.pop()
        nodes.append(node)
        stack.extend(reversed(list(getattr(node, "children", []))))
    return nodes


def _build_depth4_plan(ws: Path, count: int = 32) -> dict[str, Any]:
    plan: dict[str, Any] = {}
    for idx in range(count):
        d1 = f"L1_{idx % 2}"
        d2 = f"L2_{(idx // 2) % 2}"
        d3 = f"L3_{(idx // 4) % 2}"
        d4 = f"L4_{(idx // 8) % 2}"
        folder = f"{d1}/{d2}/{d3}/{d4}"
        fname = f"doc_{idx:04d}.pdf"
        fpath = ws / fname
        plan.setdefault(d1, {}).setdefault(d2, {}).setdefault(d3, {}).setdefault(
            d4, {}
        )[fname] = {
            "__type__": "file",
            "filepath": str(fpath),
            "source_path": fname,
            "target_filename": fname,
            "folder": folder,
            "is_checked": True,
            "is_excluded": False,
        }
    return plan


def test_selection_actions_preserve_tree_nodes_and_skip_rebuild(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """Space, A, and invert preserve TreeNode identities, skip rebuild/render, and guard unchanged labels."""
    from rich.text import Text

    ws = tmp_path / "ws_inplace"
    ws.mkdir()
    settings = _make_settings(tmp_path)

    async def _run() -> None:
        app = AutoSorterTUI(base_dir=str(ws), settings=settings, skip_wizard=True)
        try:
            app.plan = _build_seven_file_plan(ws)
            crit_path = str(ws / "inv_01.pdf")
            warn_path = str(ws / "inv_02.pdf")
            app.critical_error_paths = {crit_path}
            app.warning_paths = {warn_path}

            async with app.run_test(size=(120, 36)) as pilot:
                app.rebuild_tree(run_validation=False)
                await pilot.pause(0.05)
                tree = app.query_one("#plan-tree", VimTree)
                tree.focus()

                initial_nodes = _collect_all_tree_nodes(tree.root)
                initial_node_ids = [id(n) for n in initial_nodes]

                inv1_node = _find_node(
                    tree.root,
                    lambda n: (
                        isinstance(n.data, dict) and n.data.get("key") == "inv_01.pdf"
                    ),
                )
                inv2_node = _find_node(
                    tree.root,
                    lambda n: (
                        isinstance(n.data, dict) and n.data.get("key") == "inv_02.pdf"
                    ),
                )
                photo_node = _find_node(
                    tree.root,
                    lambda n: (
                        isinstance(n.data, dict) and n.data.get("key") == "photo.jpg"
                    ),
                )
                media_folder = _find_node(
                    tree.root,
                    lambda n: (
                        isinstance(n.data, dict)
                        and not n.data.get("is_file")
                        and n.data.get("key") == "Media"
                    ),
                )
                assert inv1_node is not None
                assert inv2_node is not None
                assert photo_node is not None
                assert media_folder is not None

                assert isinstance(inv1_node.label, Text)
                inv1_initial_style = inv1_node.label.style
                inv1_initial_spans = list(inv1_node.label.spans)
                photo_initial_label = photo_node.label
                media_initial_label = media_folder.label

                def _forbid_rebuild(*_args: Any, **_kwargs: Any) -> None:
                    raise AssertionError("rebuild_tree must not be called")

                def _forbid_render(*_args: Any, **_kwargs: Any) -> None:
                    raise AssertionError("render_tree must not be called")

                monkeypatch.setattr(app, "rebuild_tree", _forbid_rebuild)
                monkeypatch.setattr(app, "render_tree", _forbid_render)

                # 1. Space (action_toggle_selection) on critical file preserves node identities,
                #    unchanged sibling/folder label instances, and Rich Text style/spans.
                app.active_tree_node = inv1_node
                app.action_toggle_selection()
                await pilot.pause(0.02)

                assert [id(n) for n in _collect_all_tree_nodes(tree.root)] == (
                    initial_node_ids
                )
                assert inv1_node.data["is_selected"] is True
                assert isinstance(inv1_node.label, Text)
                assert inv1_node.label.plain.startswith("[●] [✓] ")
                assert inv1_node.label.style == inv1_initial_style
                assert list(inv1_node.label.spans) == inv1_initial_spans
                assert photo_node.label is photo_initial_label
                assert media_folder.label is media_initial_label
                assert (
                    str(app.query_one("#tree-summary-label", Static).render())
                    == "Selection: 1 selected · Plan: 7 of 7 included"
                )

                # 2. Invert selection -> 6 of 7 selected, no rebuild
                app.action_invert_selection()
                await pilot.pause(0.02)
                assert [id(n) for n in _collect_all_tree_nodes(tree.root)] == (
                    initial_node_ids
                )
                assert inv1_node.data["is_selected"] is False
                assert inv2_node.data["is_selected"] is True
                assert (
                    str(app.query_one("#tree-summary-label", Static).render())
                    == "Selection: 6 selected · Plan: 7 of 7 included"
                )

                # 3. Select all (A) -> 7 of 7, then Deselect all (A) -> 0 of 7, no rebuild
                app.action_toggle_select_all()
                await pilot.pause(0.02)
                assert [id(n) for n in _collect_all_tree_nodes(tree.root)] == (
                    initial_node_ids
                )
                assert (
                    str(app.query_one("#tree-summary-label", Static).render())
                    == "Selection: 7 selected · Plan: 7 of 7 included"
                )

                app.action_toggle_select_all()
                await pilot.pause(0.02)
                assert [id(n) for n in _collect_all_tree_nodes(tree.root)] == (
                    initial_node_ids
                )
                assert (
                    str(app.query_one("#tree-summary-label", Static).render())
                    == "Selection: 0 selected · Plan: 7 of 7 included"
                )

                # 4. Shift range selection & clear selection update summary strip in place
                app.extend_shift_range_selection(inv1_node, inv2_node)
                await pilot.pause(0.02)
                assert (
                    str(app.query_one("#tree-summary-label", Static).render())
                    == "Selection: 2 selected · Plan: 7 of 7 included"
                )
                app.action_clear_selection()
                await pilot.pause(0.02)
                assert (
                    str(app.query_one("#tree-summary-label", Static).render())
                    == "Selection: 0 selected · Plan: 7 of 7 included"
                )
        finally:
            if app.app_session is not None:
                app.app_session.close()

    asyncio.run(_run())


def test_refresh_tree_selection_markers_single_pass_depth4_and_filtered_summary(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """refresh_tree_selection_markers performs 0 full-plan rescans during incremental refreshes."""
    from app.ui.mixins.tree_view import TreeViewMixin

    ws = tmp_path / "ws_depth4"
    ws.mkdir()
    settings = _make_settings(tmp_path)
    num_files = 32

    async def _run() -> None:
        app = AutoSorterTUI(base_dir=str(ws), settings=settings, skip_wizard=True)
        try:
            app.plan = _build_depth4_plan(ws, count=num_files)

            async with app.run_test(size=(120, 36)) as pilot:
                app.rebuild_tree(run_validation=False)
                await pilot.pause(0.05)
                tree = app.query_one("#plan-tree", VimTree)
                tree.focus()

                orig_collect = TreeViewMixin._collect_file_nodes_from_dict
                orig_enrich = TreeViewMixin._enrich_file_info_in_place
                orig_precompute = TreeViewMixin._precompute_tree_render_stats
                orig_matching = TreeViewMixin._build_matching_node_ids
                collect_calls = 0
                enrich_visits = 0
                precompute_calls = 0
                matching_calls = 0

                def _counting_collect(
                    host: Any, *args: Any, **kwargs: Any
                ) -> list[dict[str, Any]]:
                    nonlocal collect_calls
                    collect_calls += 1
                    return orig_collect(host, *args, **kwargs)

                def _counting_enrich(host: Any, *args: Any, **kwargs: Any) -> None:
                    nonlocal enrich_visits
                    enrich_visits += 1
                    orig_enrich(host, *args, **kwargs)

                def _counting_precompute(host: Any, *args: Any, **kwargs: Any) -> Any:
                    nonlocal precompute_calls
                    precompute_calls += 1
                    return orig_precompute(host, *args, **kwargs)

                def _counting_matching(
                    host: Any, *args: Any, **kwargs: Any
                ) -> set[int]:
                    nonlocal matching_calls
                    matching_calls += 1
                    return orig_matching(host, *args, **kwargs)

                monkeypatch.setattr(
                    TreeViewMixin, "_collect_file_nodes_from_dict", _counting_collect
                )
                monkeypatch.setattr(
                    TreeViewMixin, "_enrich_file_info_in_place", _counting_enrich
                )
                monkeypatch.setattr(
                    TreeViewMixin,
                    "_precompute_tree_render_stats",
                    _counting_precompute,
                )
                monkeypatch.setattr(
                    TreeViewMixin, "_build_matching_node_ids", _counting_matching
                )

                # Select first file via Space and verify 0 full-plan rescans
                first_file = _find_node(
                    tree.root,
                    lambda n: (
                        isinstance(n.data, dict) and n.data.get("key") == "doc_0000.pdf"
                    ),
                )
                assert first_file is not None
                app.active_tree_node = first_file
                collect_calls = 0
                enrich_visits = 0
                precompute_calls = 0
                matching_calls = 0

                app.action_toggle_selection()
                await pilot.pause(0.02)

                assert collect_calls == 0
                assert enrich_visits == 0
                assert precompute_calls == 0
                assert matching_calls == 0
                assert str(first_file.label).startswith("[●] [✓] ")
                assert (
                    str(app.query_one("#tree-summary-label", Static).render())
                    == f"Selection: 1 selected · Plan: {num_files} of {num_files} included"
                )

                # Verify folder badge propagation at top level (partial selection [◐])
                l1_0 = _find_node(
                    tree.root,
                    lambda n: (
                        isinstance(n.data, dict)
                        and not n.data.get("is_file")
                        and n.data.get("key") == "L1_0"
                    ),
                )
                l1_1 = _find_node(
                    tree.root,
                    lambda n: (
                        isinstance(n.data, dict)
                        and not n.data.get("is_file")
                        and n.data.get("key") == "L1_1"
                    ),
                )
                assert l1_0 is not None and str(l1_0.label).startswith("[◐] [✓] ")
                assert l1_1 is not None and str(l1_1.label).startswith("[ ] [✓] ")

                # Now filter the tree with a search query ('doc_000' matches doc_0000..doc_0009 = 10 files)
                await _set_search_query(app, pilot, "doc_000")
                for _ in range(20):
                    if not getattr(app, "_tree_filter_pending", False):
                        break
                    await pilot.pause(0.05)
                filtered_nodes = _collect_all_tree_nodes(tree.root)
                filtered_node_ids = [id(n) for n in filtered_nodes]

                def _forbid_rebuild(*_args: Any, **_kwargs: Any) -> None:
                    raise AssertionError("rebuild_tree must not be called")

                def _forbid_render(*_args: Any, **_kwargs: Any) -> None:
                    raise AssertionError("render_tree must not be called")

                monkeypatch.setattr(app, "rebuild_tree", _forbid_rebuild)
                monkeypatch.setattr(app, "render_tree", _forbid_render)

                # Measure refresh_tree_selection_markers directly under active query
                collect_calls = 0
                enrich_visits = 0
                precompute_calls = 0
                matching_calls = 0
                app.refresh_tree_selection_markers()
                await pilot.pause(0.02)

                assert collect_calls == 0
                assert enrich_visits == 0
                assert precompute_calls == 0
                assert matching_calls == 0
                assert (
                    str(app.query_one("#tree-summary-label", Static).render())
                    == f"Sel: 1 · Visible: 10/{num_files} (10 inc) · Plan: {num_files}/{num_files} inc"
                )

                # Filtered Space toggle also runs incrementally with zero full-plan rescans
                filtered_doc1 = _find_node(
                    tree.root,
                    lambda n: (
                        isinstance(n.data, dict) and n.data.get("key") == "doc_0001.pdf"
                    ),
                )
                assert filtered_doc1 is not None
                app.active_tree_node = filtered_doc1
                collect_calls = 0
                enrich_visits = 0
                precompute_calls = 0
                matching_calls = 0
                app.action_toggle_selection()
                await pilot.pause(0.02)

                assert collect_calls == 0
                assert enrich_visits == 0
                assert precompute_calls == 0
                assert matching_calls == 0
                assert str(filtered_doc1.label).startswith("[●] [✓] ")
                assert (
                    str(app.query_one("#tree-summary-label", Static).render())
                    == f"Sel: 2 · Visible: 10/{num_files} (10 inc) · Plan: {num_files}/{num_files} inc"
                )

                # Select all visible under query (A): 10 visible selected, TreeNodes preserved
                app.action_toggle_select_all()
                await pilot.pause(0.02)
                assert [id(n) for n in _collect_all_tree_nodes(tree.root)] == (
                    filtered_node_ids
                )
                assert (
                    str(app.query_one("#tree-summary-label", Static).render())
                    == f"Sel: 10 · Visible: 10/{num_files} (10 inc) · Plan: {num_files}/{num_files} inc"
                )

                # Invert visible under query: 0 visible selected, TreeNodes preserved
                app.action_invert_selection()
                await pilot.pause(0.02)
                assert [id(n) for n in _collect_all_tree_nodes(tree.root)] == (
                    filtered_node_ids
                )
                assert (
                    str(app.query_one("#tree-summary-label", Static).render())
                    == f"Sel: 0 · Visible: 10/{num_files} (10 inc) · Plan: {num_files}/{num_files} inc"
                )
        finally:
            if app.app_session is not None:
                app.app_session.close()

    asyncio.run(_run())


def test_incremental_shift_range_and_vim_visual_selection_no_full_rescan(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """Shift+Down/Up and Vim visual j/k update markers incrementally without full-plan scans."""
    from app.ui.mixins.tree_view import TreeViewMixin

    ws = tmp_path / "ws_shift_visual"
    ws.mkdir()
    settings = _make_settings(tmp_path)
    num_files = 32

    async def _run() -> None:
        app = AutoSorterTUI(base_dir=str(ws), settings=settings, skip_wizard=True)
        try:
            app.plan = _build_depth4_plan(ws, count=num_files)

            async with app.run_test(size=(120, 36)) as pilot:
                app.rebuild_tree(run_validation=False)
                await pilot.pause(0.05)
                tree = app.query_one("#plan-tree", VimTree)
                tree.focus()

                orig_collect = TreeViewMixin._collect_file_nodes_from_dict
                orig_precompute = TreeViewMixin._precompute_tree_render_stats
                orig_matching = TreeViewMixin._build_matching_node_ids
                orig_tree_refresh = tree.refresh
                collect_calls = 0
                precompute_calls = 0
                matching_calls = 0
                refresh_calls = 0

                def _counting_collect(
                    host: Any, *args: Any, **kwargs: Any
                ) -> list[dict[str, Any]]:
                    nonlocal collect_calls
                    collect_calls += 1
                    return orig_collect(host, *args, **kwargs)

                def _counting_precompute(host: Any, *args: Any, **kwargs: Any) -> Any:
                    nonlocal precompute_calls
                    precompute_calls += 1
                    return orig_precompute(host, *args, **kwargs)

                def _counting_matching(
                    host: Any, *args: Any, **kwargs: Any
                ) -> set[int]:
                    nonlocal matching_calls
                    matching_calls += 1
                    return orig_matching(host, *args, **kwargs)

                def _counting_refresh(*args: Any, **kwargs: Any) -> Any:
                    nonlocal refresh_calls
                    refresh_calls += 1
                    return orig_tree_refresh(*args, **kwargs)

                monkeypatch.setattr(
                    TreeViewMixin, "_collect_file_nodes_from_dict", _counting_collect
                )
                monkeypatch.setattr(
                    TreeViewMixin,
                    "_precompute_tree_render_stats",
                    _counting_precompute,
                )
                monkeypatch.setattr(
                    TreeViewMixin, "_build_matching_node_ids", _counting_matching
                )
                monkeypatch.setattr(tree, "refresh", _counting_refresh)

                doc0 = _find_node(
                    tree.root,
                    lambda n: (
                        isinstance(n.data, dict) and n.data.get("key") == "doc_0000.pdf"
                    ),
                )
                doc_sibling = _find_node(
                    tree.root,
                    lambda n: (
                        isinstance(n.data, dict) and n.data.get("key") == "doc_0016.pdf"
                    ),
                )
                assert doc0 is not None and doc_sibling is not None
                tree.select_node(doc0)
                tree.move_cursor(doc0)
                app.active_tree_node = doc0
                await pilot.pause(0.02)

                # Shift+Down extends selection from doc0 to adjacent sibling doc_0016 with zero full-plan scans
                collect_calls = 0
                precompute_calls = 0
                matching_calls = 0
                await pilot.press("shift+down")
                await pilot.pause(0.02)
                assert len(app.selected_paths) == 2
                assert collect_calls == 0
                assert precompute_calls == 0
                assert matching_calls == 0
                assert str(doc0.label).startswith("[●] [✓] ")
                assert str(doc_sibling.label).startswith("[●] [✓] ")
                assert (
                    str(app.query_one("#tree-summary-label", Static).render())
                    == f"Selection: 2 selected · Plan: {num_files} of {num_files} included"
                )

                # Shift+Up shrinks selection back to doc0 with zero full-plan scans
                await pilot.press("shift+up")
                await pilot.pause(0.02)
                assert len(app.selected_paths) == 1
                assert collect_calls == 0
                assert precompute_calls == 0
                assert matching_calls == 0
                assert str(doc0.label).startswith("[●] [✓] ")
                assert str(doc_sibling.label).startswith("[ ] [✓] ")

                # No-op refresh_tree_selection_markers skips tree.refresh()
                refresh_calls = 0
                app.refresh_tree_selection_markers()
                assert refresh_calls == 0

                # Visual mode on already-selected doc0 counts doc0 only once, then j adds doc_sibling
                await pilot.press("v")
                await pilot.pause(0.02)
                assert (
                    str(app.query_one("#tree-summary-label", Static).render())
                    == f"Selection: 1 selected · Plan: {num_files} of {num_files} included"
                )
                await pilot.press("j")
                await pilot.pause(0.02)
                assert collect_calls == 0
                assert precompute_calls == 0
                assert matching_calls == 0
                assert str(doc0.label).startswith("[●] [✓] ")
                assert str(doc_sibling.label).startswith("[●] [✓] ")
                assert (
                    str(app.query_one("#tree-summary-label", Static).render())
                    == f"Selection: 2 selected · Plan: {num_files} of {num_files} included"
                )

                # Moving up with k keeps both in visual_selected_nodes without double-counting
                await pilot.press("k")
                await pilot.pause(0.02)
                assert (
                    str(app.query_one("#tree-summary-label", Static).render())
                    == f"Selection: 2 selected · Plan: {num_files} of {num_files} included"
                )
        finally:
            if app.app_session is not None:
                app.app_session.close()

    asyncio.run(_run())


def test_refresh_tree_selection_markers_stale_cache_and_status_selected_fallback(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """Cache falls back cleanly on excluded_paths mutation, is_excluded mutation, plan swap, and status:selected."""
    from app.ui.mixins.tree_view import TreeViewMixin, resolve_file_selection_id

    ws = tmp_path / "ws_fallback"
    ws.mkdir()
    settings = _make_settings(tmp_path)
    num_files = 8

    async def _run() -> None:
        app = AutoSorterTUI(base_dir=str(ws), settings=settings, skip_wizard=True)
        try:
            app.plan = _build_depth4_plan(ws, count=num_files)

            async with app.run_test(size=(120, 36)) as pilot:
                app.rebuild_tree(run_validation=False)
                await pilot.pause(0.05)
                tree = app.query_one("#plan-tree", VimTree)

                orig_precompute = TreeViewMixin._precompute_tree_render_stats
                orig_matching = TreeViewMixin._build_matching_node_ids
                precompute_calls = 0
                matching_calls = 0

                def _counting_precompute(host: Any, *args: Any, **kwargs: Any) -> Any:
                    nonlocal precompute_calls
                    precompute_calls += 1
                    return orig_precompute(host, *args, **kwargs)

                def _counting_matching(
                    host: Any, *args: Any, **kwargs: Any
                ) -> set[int]:
                    nonlocal matching_calls
                    matching_calls += 1
                    return orig_matching(host, *args, **kwargs)

                monkeypatch.setattr(
                    TreeViewMixin,
                    "_precompute_tree_render_stats",
                    _counting_precompute,
                )
                monkeypatch.setattr(
                    TreeViewMixin, "_build_matching_node_ids", _counting_matching
                )

                doc0 = _find_node(
                    tree.root,
                    lambda n: (
                        isinstance(n.data, dict) and n.data.get("key") == "doc_0000.pdf"
                    ),
                )
                assert doc0 is not None
                info0 = doc0.data["info"]
                pid0 = resolve_file_selection_id(
                    app, info0, "doc_0000.pdf", str(info0.get("folder") or "")
                )

                # 1. Mutating excluded_paths directly invalidates cache and runs full pass
                precompute_calls = 0
                info0["is_excluded"] = True
                app.excluded_paths.add(pid0)
                app.refresh_tree_selection_markers()
                assert precompute_calls == 1
                assert "[EXCLUDED]" in str(doc0.label)
                assert (
                    str(app.query_one("#tree-summary-label", Static).render())
                    == f"Selection: 0 selected · Plan: {num_files - 1} of {num_files} included"
                )

                # 2. Subsequent Space toggle uses the refreshed cache incrementally (0 rescans)
                precompute_calls = 0
                app.active_tree_node = doc0
                app.action_toggle_selection()
                assert precompute_calls == 0
                assert str(doc0.label).startswith("[●] [EXCLUDED] ")

                # 3. Selection-dependent query ('status:selected') forces full pass so visible_counts stay accurate
                await _set_search_query(app, pilot, "status:selected")
                for _ in range(20):
                    if not getattr(app, "_tree_filter_pending", False):
                        break
                    await pilot.pause(0.05)
                assert (
                    str(app.query_one("#tree-summary-label", Static).render())
                    == f"Sel: 1 · Visible: 1/{num_files} (0 inc) · Plan: {num_files - 1}/{num_files} inc"
                )

                precompute_calls = 0
                matching_calls = 0
                app.selected_paths.clear()
                info0["is_selected"] = False
                app.refresh_tree_selection_markers()
                assert precompute_calls == 1
                assert matching_calls == 1
                assert (
                    str(app.query_one("#tree-summary-label", Static).render())
                    == f"Sel: 0 · Visible: 0/{num_files} (0 inc) · Plan: {num_files - 1}/{num_files} inc"
                )

                # 4. Replacing app.plan without render_tree misses cache and falls back cleanly
                await _set_search_query(app, pilot, "")
                for _ in range(20):
                    if not getattr(app, "_tree_filter_pending", False):
                        break
                    await pilot.pause(0.05)
                precompute_calls = 0
                app.plan = _build_depth4_plan(ws, count=4)
                app.refresh_tree_selection_markers()
                assert precompute_calls == 1
                assert (
                    str(app.query_one("#tree-summary-label", Static).render())
                    == "Selection: 0 selected · Plan: 4 of 4 included"
                )
        finally:
            if app.app_session is not None:
                app.app_session.close()

    asyncio.run(_run())
