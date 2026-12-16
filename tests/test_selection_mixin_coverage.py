"""Unit and integration tests for SelectionActionsMixin in smart_autosorter/ui/mixins/selection.py."""

import pytest
from textual.widgets import Tree

from smart_autosorter.config import AppSettings
from smart_autosorter.ui.tui import AutoSorterTUI


@pytest.fixture
def sample_tui_app(isolated_app_dir, tmp_path):
    settings = AppSettings()
    app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path))
    app.plan = {
        "Finance": {
            "invoice1.pdf": {
                "__type__": "file",
                "filepath": str(tmp_path / "invoice1.pdf"),
                "target_filename": "invoice1.pdf",
                "is_checked": True,
                "is_excluded": False,
                "is_locked": False,
                "folder": "Finance",
            },
            "invoice2.pdf": {
                "__type__": "file",
                "filepath": str(tmp_path / "invoice2.pdf"),
                "target_filename": "invoice2.pdf",
                "is_checked": True,
                "is_excluded": False,
                "is_locked": False,
                "folder": "Finance",
            },
        },
        "Legal": {
            "contract.docx": {
                "__type__": "file",
                "filepath": str(tmp_path / "contract.docx"),
                "target_filename": "contract.docx",
                "is_checked": False,
                "is_excluded": True,
                "is_locked": False,
                "folder": "Legal",
            }
        },
    }
    return app


@pytest.mark.anyio
async def test_selection_visual_range_toggle(sample_tui_app):
    app = sample_tui_app
    async with app.run_test() as pilot:
        await pilot.pause(0.05)
        tree = app.query_one("#plan-tree", Tree)
        tree.focus()

        # Toggle visual range select on
        assert app.visual_select_active is False
        app.action_visual_range_select()
        assert app.visual_select_active is True

        # Register nodes into visual selection
        if tree.root.children:
            child = tree.root.children[0]
            app.register_visual_selected_node(child)
            assert child in app.visual_selected_nodes
            # Registering again should not duplicate
            app.register_visual_selected_node(child)
            assert app.visual_selected_nodes.count(child) == 1

        # Toggle visual range select off
        app.action_visual_range_select()
        assert app.visual_select_active is False


@pytest.mark.anyio
async def test_selection_exclude_and_include(sample_tui_app):
    app = sample_tui_app
    async with app.run_test() as pilot:
        await pilot.pause(0.05)
        # Select all first
        app.action_toggle_select_all()

        # Exclude selected
        app.action_exclude_selected()
        for f in ["invoice1.pdf", "invoice2.pdf"]:
            assert app.plan["Finance"][f]["is_excluded"] is True
            assert app.plan["Finance"][f]["is_checked"] is False

        # Include selected
        # Mark one checked to include
        app.plan["Finance"]["invoice1.pdf"]["is_checked"] = True
        app.action_include_selected()
        assert app.plan["Finance"]["invoice1.pdf"]["is_excluded"] is False
        assert app.plan["Finance"]["invoice1.pdf"]["is_checked"] is True


@pytest.mark.anyio
async def test_selection_toggle_lock(sample_tui_app):
    app = sample_tui_app
    async with app.run_test() as pilot:
        await pilot.pause(0.05)
        tree = app.query_one("#plan-tree", Tree)

        # Find a file node
        def find_file_node(node):
            if node.data and node.data.get("is_file"):
                return node
            for child in node.children:
                found = find_file_node(child)
                if found:
                    return found
            return None

        file_node = find_file_node(tree.root)
        if file_node:
            app.active_tree_node = file_node
            assert file_node.data.get("is_locked") is False
            app.action_toggle_lock()
            assert file_node.data.get("is_locked") is True
            app.action_toggle_lock()
            assert file_node.data.get("is_locked") is False


@pytest.mark.anyio
async def test_selection_ratings(sample_tui_app):
    app = sample_tui_app
    async with app.run_test() as pilot:
        await pilot.pause(0.05)
        tree = app.query_one("#plan-tree", Tree)

        def find_file_node(node):
            if node.data and node.data.get("is_file"):
                return node
            for child in node.children:
                found = find_file_node(child)
                if found:
                    return found
            return None

        file_node = find_file_node(tree.root)
        if file_node:
            app.active_tree_node = file_node
            app.action_rate_positive()
            assert file_node.data.get("rating") == "positive"
            app.action_rate_negative()
            assert file_node.data.get("rating") == "negative"
            # Setting again toggles to None
            app.action_rate_negative()
            assert file_node.data.get("rating") is None


@pytest.mark.anyio
async def test_action_toggle_selection_visual_and_single(sample_tui_app):
    app = sample_tui_app
    async with app.run_test() as pilot:
        await pilot.pause(0.05)
        tree = app.query_one("#plan-tree", Tree)

        def find_file_node(node):
            if node.data and node.data.get("is_file"):
                return node
            for child in node.children:
                found = find_file_node(child)
                if found:
                    return found
            return None

        file_node = find_file_node(tree.root)
        if file_node:
            app.active_tree_node = file_node
            # Toggle single file
            app.action_toggle_selection()
            # Toggle visual selected nodes
            app.visual_select_active = True
            app.visual_selected_nodes = [file_node]
            app.action_toggle_selection()
            assert app.visual_select_active is False
            assert len(app.visual_selected_nodes) == 0


@pytest.mark.anyio
async def test_action_toggle_select_all_with_query(sample_tui_app):
    app = sample_tui_app
    async with app.run_test() as pilot:
        await pilot.pause(0.05)
        # Without search query
        app.action_toggle_select_all()
        # With search query matching files
        search_inp = app.query_one("#tree-search-input")
        search_inp.value = "invoice"
        app.action_toggle_select_all()
        # With query matching nothing
        search_inp.value = "nonexistent_term_xyz"
        app.action_toggle_select_all()


@pytest.mark.anyio
async def test_executable_plan_filtering(sample_tui_app):
    app = sample_tui_app
    async with app.run_test() as pilot:
        await pilot.pause(0.05)
        app.plan["Finance"]["invoice1.pdf"]["is_checked"] = True
        app.plan["Finance"]["invoice1.pdf"]["is_excluded"] = False
        app.plan["Finance"]["invoice2.pdf"]["is_checked"] = False
        app.plan["Legal"]["contract.docx"]["is_excluded"] = True

        exec_plan = app._get_executable_plan()
        assert "Finance" in exec_plan
        assert "invoice1.pdf" in exec_plan["Finance"]
        assert "invoice2.pdf" not in exec_plan["Finance"]
        assert "Legal" not in exec_plan or len(exec_plan["Legal"]) == 0

        checked_keys = app._get_checked_file_keys()
        assert len(checked_keys) >= 1


def test_build_info_key_index_matches_find_key_for_info():
    from smart_autosorter.ui.mixins.selection import (
        _build_info_key_index,
        _find_key_for_info,
    )

    root_file = {"__type__": "file", "target_filename": "root.pdf"}
    nested_file = {"__type__": "file", "target_filename": "nested.pdf"}
    shared_file = {"__type__": "file", "target_filename": "shared.pdf"}
    plan = {
        "root.pdf": root_file,
        "Finance": {
            "2026": {
                "nested.pdf": nested_file,
                "first.pdf": shared_file,
            }
        },
        "Legal": {
            "second.pdf": shared_file,
        },
    }

    index = _build_info_key_index(plan)
    for node in (root_file, nested_file, shared_file):
        assert index.get(id(node), ("", "")) == _find_key_for_info(plan, node)

    assert index[id(root_file)] == ("", "root.pdf")
    assert index[id(nested_file)] == ("Finance/2026", "nested.pdf")
    # First-match order is preserved when the same object appears twice.
    assert index[id(shared_file)] == ("Finance/2026", "first.pdf")
    assert _build_info_key_index(None) == {}


@pytest.mark.anyio
async def test_selection_loops_do_not_call_find_key_for_info(
    sample_tui_app, monkeypatch
):
    from smart_autosorter.ui.mixins import selection as selection_mod

    def _forbid_find_key_for_info(*_args, **_kwargs):
        raise AssertionError("_find_key_for_info must not be called in selection loops")

    monkeypatch.setattr(selection_mod, "_find_key_for_info", _forbid_find_key_for_info)

    app = sample_tui_app
    async with app.run_test() as pilot:
        app.rebuild_tree(run_validation=False)
        await pilot.pause(0.05)
        tree = app.query_one("#plan-tree", Tree)

        def find_nodes(node):
            folders = []
            files = []
            if node.data and not node.data.get("is_empty_state"):
                if node.data.get("is_file"):
                    files.append(node)
                else:
                    folders.append(node)
            for child in node.children:
                f_sub, file_sub = find_nodes(child)
                folders.extend(f_sub)
                files.extend(file_sub)
            return folders, files

        folder_nodes, file_nodes = find_nodes(tree.root)
        assert file_nodes

        # Select all & invert selection
        app.action_toggle_select_all()
        assert len(app.selected_paths) == 3
        app.action_invert_selection()
        assert len(app.selected_paths) == 0

        # Toggle single file selection
        app.active_tree_node = file_nodes[0]
        app.action_toggle_selection()
        assert len(app.selected_paths) == 1

        # Shift range selection across two nodes
        if len(file_nodes) >= 2:
            app.extend_shift_range_selection(file_nodes[0], file_nodes[1])
            assert len(app.selected_paths) >= 2

        # Visual range commit & resolve target file infos
        app.visual_select_active = True
        app.visual_selected_nodes = [file_nodes[0]]
        committed = app._commit_visual_range_selection()
        assert len(committed) == 1
        targets = app._resolve_target_file_infos()
        assert len(targets) >= 1

        # Exclude & include selected
        app.action_toggle_select_all()
        app.action_exclude_selected()
        assert app.plan["Finance"]["invoice1.pdf"]["is_excluded"] is True
        app.action_toggle_select_all()
        app.action_include_selected()
        assert app.plan["Finance"]["invoice1.pdf"]["is_excluded"] is False

        # Lock toggle & rating
        app.action_toggle_select_all()
        app.action_toggle_lock()
        assert app.plan["Finance"]["invoice1.pdf"]["is_locked"] is True
        app.action_rate_positive()
        assert app.plan["Finance"]["invoice1.pdf"]["rating"] == "positive"

        # Rename node folder-selected-child check
        if folder_nodes:
            app.active_tree_node = folder_nodes[0]
            app.action_toggle_select_all()
            opened_modals = []
            monkeypatch.setattr(
                app,
                "push_screen",
                lambda screen, *_a, **_kw: opened_modals.append(screen),
            )
            app.action_rename_node()
            assert opened_modals


def test_unenriched_file_dicts_fallback_to_plan_index(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from smart_autosorter.ui.mixins import selection as selection_mod

    monkeypatch.setenv("AUTOSORTER_APP_DIR", str(tmp_path))
    monkeypatch.setattr(
        "smart_autosorter.core.session_catalog.find_abandoned_sessions", lambda: []
    )

    def _forbid_find_key_for_info(*_args, **_kwargs):
        raise AssertionError("_find_key_for_info must not be called")

    monkeypatch.setattr(selection_mod, "_find_key_for_info", _forbid_find_key_for_info)

    settings = AppSettings()
    app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path))
    # Unenriched file dict without "key" or "filepath" so selection ID depends on plan index fallback
    fi_a = {"__type__": "file", "target_filename": "unenriched_a.pdf"}
    fi_b = {"__type__": "file", "target_filename": "unenriched_b.pdf"}
    app.plan = {
        "Finance": {
            "unenriched_a.pdf": fi_a,
            "unenriched_b.pdf": fi_b,
        }
    }
    monkeypatch.setattr(app, "rebuild_tree", lambda **_kw: None)
    monkeypatch.setattr(app, "refresh_tree_selection_markers", lambda: None)
    monkeypatch.setattr(app, "announce", lambda _msg: None)
    monkeypatch.setattr(app, "_is_text_control_focused", lambda **_kw: False)
    monkeypatch.setattr(app, "_get_current_search_query", lambda: "")
    monkeypatch.setattr(app, "query", lambda _sel: [])

    node_a = SimpleNamespace(data={"is_file": True, "info": fi_a})
    node_b = SimpleNamespace(data={"is_file": True, "info": fi_b})
    monkeypatch.setattr(app, "_get_active_node", lambda: node_a)

    expected_a = (tmp_path / "unenriched_a.pdf").as_posix()
    expected_b = (tmp_path / "unenriched_b.pdf").as_posix()

    # action_toggle_selection should resolve "unenriched_a.pdf" via lazy index
    app.action_toggle_selection()
    assert expected_a in app.selected_paths
    assert fi_a["is_selected"] is True

    # _commit_visual_range_selection should resolve "unenriched_b.pdf" via lazy index
    app.visual_select_active = True
    app.visual_selected_nodes = [node_b]
    committed = app._commit_visual_range_selection()
    assert committed == [fi_b]
    assert expected_b in app.selected_paths

    # extend_shift_range_selection should resolve both via lazy index
    app.selected_paths.clear()
    app.extend_shift_range_selection(node_a, node_b)
    assert expected_a in app.selected_paths
    assert expected_b in app.selected_paths


def test_plan_first_precedence_in_toggle_lock_and_rate_selected(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from smart_autosorter.ui.mixins import selection as selection_mod

    monkeypatch.setenv("AUTOSORTER_APP_DIR", str(tmp_path))
    monkeypatch.setattr(
        "smart_autosorter.core.session_catalog.find_abandoned_sessions", lambda: []
    )

    settings = AppSettings()
    app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path))

    # Simulate a moved/disambiguated file whose in-dict key/folder are stale
    moved_info = {
        "__type__": "file",
        "key": "stale_name.pdf",
        "folder": "StaleFolder",
        "filepath": str(tmp_path / "actual_name.pdf"),
        "target_filename": "actual_name.pdf",
        "is_checked": True,
        "is_excluded": False,
        "is_locked": False,
    }
    app.plan = {
        "ActualFolder": {
            "actual_name.pdf": moved_info,
        }
    }
    monkeypatch.setattr(app, "rebuild_tree", lambda **_kw: None)
    monkeypatch.setattr(app, "announce", lambda _msg: None)
    monkeypatch.setattr(app, "_is_text_control_focused", lambda **_kw: False)
    monkeypatch.setattr(app, "_get_current_search_query", lambda: "")

    file_node = SimpleNamespace(
        data={
            "is_file": True,
            "info": moved_info,
            "key": "stale_name.pdf",
            "folder": "StaleFolder",
            "filepath": str(tmp_path / "actual_name.pdf"),
            "is_locked": False,
        }
    )
    monkeypatch.setattr(app, "_get_active_node", lambda: file_node)

    # action_toggle_lock should prefer plan's actual key and folder over stale fi["key"]/fi["folder"]
    recorded_edits = []
    orig_record = selection_mod._record_manual_edit

    def _capture_record(*args, **kwargs):
        recorded_edits.append(kwargs)
        return orig_record(*args, **kwargs)

    monkeypatch.setattr(selection_mod, "_record_manual_edit", _capture_record)

    app.action_toggle_lock()
    assert moved_info["is_locked"] is True
    assert "actual_name.pdf" in app.locked_files
    assert "stale_name.pdf" not in app.locked_files
    assert recorded_edits and recorded_edits[-1].get("folder") == "ActualFolder"

    # _rate_selected should also prefer plan's actual folder over stale fi["folder"]
    app.action_rate_positive()
    assert moved_info["rating"] == "positive"
    assert recorded_edits[-1].get("folder") == "ActualFolder"
