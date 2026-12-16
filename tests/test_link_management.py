import os
import sys
from unittest.mock import ANY, MagicMock, patch

import pytest

from smart_autosorter.core.cache import CacheManager
from smart_autosorter.core.db import Database
from smart_autosorter.core.db_worker import DBWorker
from smart_autosorter.core.history import HistoryManager
from smart_autosorter.core.link_manager import LinkManager
from smart_autosorter.core.mover import _resolve_pending_links, execute_moves
from smart_autosorter.core.scanner import get_files_recursively

pytestmark = pytest.mark.cross_platform

HistoryEnv = tuple[str, Database, CacheManager, HistoryManager, DBWorker]


try:
    import pylnk3
except ImportError:
    pylnk3 = None


def is_same_path(p1: str, p2: str) -> bool:
    if p1 is None or p2 is None:
        return p1 == p2
    return os.path.normcase(os.path.abspath(p1)) == os.path.normcase(
        os.path.abspath(p2)
    )


def test_relative_symlink_update(test_history_env: HistoryEnv):
    if sys.platform == "win32":
        pytest.skip("Windows requires admin privileges to create symlinks")
    # Setup
    base_dir, db, _, history_manager, _ = test_history_env

    # Create target file
    target_dir = os.path.join(base_dir, "target_dir")
    os.makedirs(target_dir)
    target_file = os.path.join(target_dir, "data.txt")
    with open(target_file, "w") as f:
        f.write("content")

    # Create relative symlink in root
    symlink_path = os.path.join(base_dir, "link.txt")
    os.symlink("target_dir/data.txt", symlink_path)

    # Scan files to register links
    get_files_recursively(base_dir)
    assert LinkManager.get_link_info(symlink_path) is not None

    # We want to move link.txt into deeper_dir/link.txt
    plan = {
        "deeper_dir": {
            "link.txt": {
                "__type__": "file",
                "relative_source": "../link.txt",
                "status": "Pending Move",
                "source_path": "link.txt",
                "target_filename": "link.txt",
            }
        },
        "target_dir": {
            "data.txt": {
                "__type__": "file",
                "relative_source": "data.txt",
            }
        },
    }

    execute_moves(base_dir, plan, db, history_manager)

    # Verify link was moved and updated
    new_symlink_path = os.path.join(base_dir, "deeper_dir", "link.txt")
    assert os.path.exists(new_symlink_path)
    assert os.path.islink(new_symlink_path)

    # Check new target
    new_target = os.readlink(new_symlink_path)
    assert new_target == os.path.join("..", "target_dir", "data.txt")


def test_windows_shortcut_update_mocked(test_history_env: HistoryEnv):
    # Setup
    base_dir, db, _, history_manager, _ = test_history_env

    # Create target file
    target_dir = os.path.join(base_dir, "target_dir")
    os.makedirs(target_dir)
    target_file = os.path.join(target_dir, "app.exe")
    with open(target_file, "w") as f:
        f.write("exe content")

    # Do NOT create dummy .lnk file on disk to satisfy constraint:
    # "Tests must not write physical .lnk files to the filesystem"
    shortcut_path = os.path.join(base_dir, "app.lnk")

    # Mock pylnk3
    mock_pylnk3 = MagicMock()
    mock_parsed = MagicMock()
    mock_parsed.path = os.path.join(target_dir, "app.exe")
    mock_parsed.arguments = "--headless"
    mock_parsed.description = "Test App"
    mock_parsed.icon = "app.ico"
    mock_parsed.icon_index = 2
    mock_parsed.work_dir = "C:\\"
    mock_parsed.window_mode = 3

    mock_pylnk3.parse.return_value = mock_parsed
    mock_pylnk3.for_file.side_effect = lambda *a, **k: open(k["lnk_name"], "w").close()

    original_exists = os.path.exists
    original_remove = os.remove

    with (
        patch("smart_autosorter.core.link_manager.pylnk3", mock_pylnk3),
        patch("smart_autosorter.core.mover.pylnk3", mock_pylnk3),
        patch("smart_autosorter.core.mover.os.path.exists") as mock_exists,
        patch("smart_autosorter.core.mover.os.path.lexists") as mock_lexists,
        patch("smart_autosorter.core.mover.os.remove") as mock_remove,
        patch(
            "smart_autosorter.core.resilient_file_ops.resilient_move",
            side_effect=lambda src, dst: dst,
        ) as mock_move,
    ):
        # Make os.path.exists return True for our mocked shortcut and fallback to real os.path.exists for others
        def side_effect_exists(path):
            if is_same_path(path, shortcut_path) or ".shadow_" in str(path):
                return True
            return original_exists(path)

        mock_exists.side_effect = side_effect_exists
        mock_lexists.side_effect = side_effect_exists

        # Make os.remove do nothing for our mocked shortcut, fallback to real os.remove for others
        def side_effect_remove(path):
            if is_same_path(path, shortcut_path) or ".shadow_" in str(path):
                return
            original_remove(path)

        mock_remove.side_effect = side_effect_remove

        # 1. Register link
        LinkManager.register_link(base_dir, "app.lnk")
        info = LinkManager.get_link_info(shortcut_path)
        assert info is not None
        assert info["type"] == "lnk"
        assert info["target"] == os.path.join(target_dir, "app.exe")

        # 2. Plan move for shortcut to a subfolder
        plan = {
            "subfolder": {
                "app.lnk": {
                    "__type__": "file",
                    "relative_source": "../app.lnk",
                    "status": "Pending Move",
                    "source_path": "app.lnk",
                    "target_filename": "app.lnk",
                }
            },
            "target_dir": {
                "app.exe": {
                    "__type__": "file",
                    "relative_source": "app.exe",
                }
            },
        }

        # 3. Execute move
        execute_moves(base_dir, plan, db, history_manager)

        print("MOCK CALLED WITH:", mock_pylnk3.for_file.call_args)
        print("MOVE CALLED WITH:", mock_move.call_args)

        # 4. Assertions

        # Verify parsed was called on source
        mock_pylnk3.parse.assert_called_with(shortcut_path)

        # Verify for_file was called with original properties and new target
        # Note: we aren't moving the target in this test, so it should use the same target
        mock_pylnk3.for_file.assert_called_with(
            os.path.join(base_dir, "target_dir", "app.exe"),
            lnk_name=ANY,
            arguments="--headless",
            description="Test App",
            icon_file="app.ico",
            icon_index=2,
            work_dir="C:\\",
            window_mode=3,
        )

        # Mover expects to delete the original source file because moved_as_link = True
        # In actual code, for_file creates dest_path. Here it's mocked, so we just check source_path is deleted
        mock_remove.assert_any_call(shortcut_path)


def test_windows_shortcut_update_in_place_mocked(test_history_env: HistoryEnv):
    # Setup
    base_dir, db, _, history_manager, _ = test_history_env

    # Create target file and move it
    target_dir = os.path.join(base_dir, "target_dir")
    new_target_dir = os.path.join(base_dir, "new_target_dir")
    os.makedirs(target_dir)
    os.makedirs(new_target_dir)

    target_file = os.path.join(target_dir, "app.exe")
    with open(target_file, "w") as f:
        f.write("exe content")

    shortcut_path = os.path.join(base_dir, "app.lnk")

    mock_pylnk3 = MagicMock()
    mock_parsed = MagicMock()
    mock_parsed.path = os.path.join(target_dir, "app.exe")
    mock_parsed.arguments = None
    mock_parsed.description = None
    mock_parsed.icon = None
    mock_parsed.icon_index = 0
    mock_parsed.work_dir = None
    mock_parsed.window_mode = None
    mock_pylnk3.parse.return_value = mock_parsed
    mock_pylnk3.for_file.side_effect = lambda *a, **k: open(k["lnk_name"], "w").close()

    original_exists = os.path.exists
    original_remove = os.remove

    with (
        patch("smart_autosorter.core.link_manager.pylnk3", mock_pylnk3),
        patch("smart_autosorter.core.mover.pylnk3", mock_pylnk3),
        patch("smart_autosorter.core.mover.os.path.exists") as mock_exists,
        patch("smart_autosorter.core.mover.os.path.lexists") as mock_lexists,
        patch("smart_autosorter.core.mover.os.path.samefile") as mock_samefile,
        patch(
            "smart_autosorter.core.resilient_file_ops.resilient_move",
            side_effect=lambda src, dst: dst,
        ),
        patch("smart_autosorter.core.mover.os.remove") as mock_remove,
    ):

        def side_effect_exists(path):
            if is_same_path(path, shortcut_path) or ".shadow_" in str(path):
                return True
            return original_exists(path)

        mock_exists.side_effect = side_effect_exists
        mock_lexists.side_effect = side_effect_exists

        def side_effect_samefile(f1, f2):
            if is_same_path(f1, shortcut_path) and is_same_path(f2, shortcut_path):
                return True
            if not original_exists(f1) or not original_exists(f2):
                return False
            return os.path.samefile(f1, f2)

        mock_samefile.side_effect = side_effect_samefile

        def side_effect_remove(path):
            if is_same_path(path, shortcut_path) or ".shadow_" in str(path):
                return
            original_remove(path)

        mock_remove.side_effect = side_effect_remove

        LinkManager.register_link(base_dir, "app.lnk")

        # The shortcut stays in place, but its target moves
        plan = {
            "app.lnk": {
                "__type__": "file",
                "relative_source": "app.lnk",
                "status": "Already Sorted",
                "source_path": "app.lnk",
                "target_filename": "app.lnk",
            },
            "new_target_dir": {
                "target_dir/app.exe": {
                    "__type__": "file",
                    "relative_source": "../target_dir/app.exe",
                    "status": "Pending Move",
                    "source_path": "target_dir/app.exe",
                    "target_filename": "app.exe",
                }
            },
        }

        # When moving in place, the original file is deleted *before* for_file is called,
        # so we need to be careful that our mock doesn't fail. The real `for_file` would recreate it.
        # However, the script checks if dest_path != source_path at the end to delete the original.

        execute_moves(base_dir, plan, db, history_manager)

        # verify that for_file was called with the new target path
        mock_pylnk3.for_file.assert_called_with(
            os.path.join(base_dir, "new_target_dir", "app.exe"),
            lnk_name=ANY,
            arguments=None,
            description=None,
            icon_file=None,
            icon_index=0,
            work_dir=None,
            window_mode=None,
        )


def test_windows_shortcut_update_exception(test_history_env: HistoryEnv, caplog):
    # Setup
    base_dir, db, _, history_manager, _ = test_history_env
    target_dir = os.path.join(base_dir, "target_dir")
    os.makedirs(target_dir)
    target_file = os.path.join(target_dir, "app.exe")
    with open(target_file, "w") as f:
        f.write("content")

    shortcut_path = os.path.join(base_dir, "app.lnk")

    mock_pylnk3 = MagicMock()
    mock_parsed = MagicMock()
    mock_parsed.path = os.path.join(target_dir, "app.exe")
    mock_pylnk3.parse.return_value = mock_parsed
    mock_pylnk3.for_file.side_effect = lambda *a, **k: open(k["lnk_name"], "w").close()

    # Simulate for_file throwing an exception
    mock_pylnk3.for_file.side_effect = Exception("Mocked Windows shortcut exception")

    original_exists = os.path.exists
    original_remove = os.remove

    with (
        patch("smart_autosorter.core.link_manager.pylnk3", mock_pylnk3),
        patch("smart_autosorter.core.mover.pylnk3", mock_pylnk3),
        patch("smart_autosorter.core.mover.os.path.exists") as mock_exists,
        patch("smart_autosorter.core.mover.os.path.lexists") as mock_lexists,
        patch("smart_autosorter.core.mover.os.path.samefile") as mock_samefile,
        patch(
            "smart_autosorter.core.resilient_file_ops.resilient_move",
            side_effect=lambda src, dst: dst,
        ),
        patch("smart_autosorter.core.mover.os.remove") as mock_remove,
    ):

        def side_effect_exists(path):
            if is_same_path(path, shortcut_path) or ".shadow_" in str(path):
                return True
            return original_exists(path)

        mock_exists.side_effect = side_effect_exists
        mock_lexists.side_effect = side_effect_exists

        def side_effect_samefile(f1, f2):
            if is_same_path(f1, shortcut_path) and is_same_path(f2, shortcut_path):
                return True
            if not original_exists(f1) or not original_exists(f2):
                return False
            return os.path.samefile(f1, f2)

        mock_samefile.side_effect = side_effect_samefile

        def side_effect_remove(path):
            if is_same_path(path, shortcut_path) or ".shadow_" in str(path):
                return
            original_remove(path)

        mock_remove.side_effect = side_effect_remove

        LinkManager.register_link(base_dir, "app.lnk")

        plan = {
            "subfolder": {
                "app.lnk": {
                    "__type__": "file",
                    "relative_source": "../app.lnk",
                    "status": "Pending Move",
                    "source_path": "app.lnk",
                    "target_filename": "app.lnk",
                }
            }
        }

        with pytest.raises(Exception):
            execute_moves(base_dir, plan, db, history_manager)

        assert "Failed to atomically update Windows shortcut" in caplog.text
        assert "Mocked Windows shortcut exception" in caplog.text


def test_symlink_rollback_cleans_up_shadow_and_distinct_dest(tmp_path, caplog):
    if sys.platform == "win32":
        pytest.skip("Windows requires admin privileges to create symlinks")

    target_file = tmp_path / "target.txt"
    target_file.write_text("data", encoding="utf-8")

    source_link = tmp_path / "source_link.txt"
    os.symlink(str(target_file), source_link)

    dest_dir = tmp_path / "dest_dir"
    dest_dir.mkdir()
    dest_link = dest_dir / "dest_link.txt"
    os.symlink(str(target_file), dest_link)

    pending_links = [
        {
            "source_path": str(source_link),
            "dest_path": str(dest_link),
            "link_info": {"type": "symlink", "target": str(target_file)},
        }
    ]

    with (
        patch(
            "smart_autosorter.core.mover._safe_replace_link",
            side_effect=OSError("simulated symlink replace failure"),
        ),
        pytest.raises(OSError, match="simulated symlink replace failure"),
    ):
        _resolve_pending_links(pending_links, {})

    assert not os.path.lexists(dest_link)
    assert os.path.lexists(source_link)
    assert not any(".shadow_" in p.name for p in dest_dir.iterdir())
    assert f"Failed to atomically update symlink {dest_link}" in caplog.text


def test_symlink_rollback_preserves_in_place_dest(tmp_path, caplog):
    if sys.platform == "win32":
        pytest.skip("Windows requires admin privileges to create symlinks")

    old_target = tmp_path / "old_target.txt"
    new_target = tmp_path / "new_target.txt"
    old_target.write_text("data", encoding="utf-8")
    new_target.write_text("data", encoding="utf-8")

    link_path = tmp_path / "in_place_link.txt"
    os.symlink(str(old_target), link_path)

    path_map = {
        os.path.normcase(os.path.abspath(str(old_target))): os.path.abspath(
            str(new_target)
        )
    }
    pending_links = [
        {
            "source_path": str(link_path),
            "dest_path": str(link_path),
            "link_info": {"type": "symlink", "target": str(old_target)},
        }
    ]

    with (
        patch(
            "smart_autosorter.core.mover._safe_replace_link",
            side_effect=OSError("simulated in-place symlink failure"),
        ),
        pytest.raises(OSError, match="simulated in-place symlink failure"),
    ):
        _resolve_pending_links(pending_links, path_map)

    assert os.path.lexists(link_path)
    assert not any(".shadow_" in p.name for p in tmp_path.iterdir())
    assert f"Failed to atomically update symlink {link_path}" in caplog.text


def test_windows_shortcut_parse_and_replace_rollback_cleans_up_distinct_dest(
    tmp_path, caplog
):
    target_file = tmp_path / "app.exe"
    target_file.write_text("exe", encoding="utf-8")

    source_lnk = str(tmp_path / "source.lnk")
    dest_dir = tmp_path / "moved"
    dest_dir.mkdir()
    dest_lnk = str(dest_dir / "dest.lnk")

    pending_links = [
        {
            "source_path": source_lnk,
            "dest_path": dest_lnk,
            "link_info": {"type": "lnk", "target": str(target_file)},
        }
    ]

    # 1. pylnk3.parse failure must trigger rollback and log exact shortcut label
    mock_pylnk3_parse_fail = MagicMock()
    mock_pylnk3_parse_fail.parse.side_effect = ValueError("corrupt shortcut")

    original_exists = os.path.exists

    def exists_for_parse_fail(path):
        if is_same_path(path, source_lnk) or is_same_path(path, dest_lnk):
            return True
        return original_exists(path)

    removed_on_parse_fail: list[str] = []
    with (
        patch("smart_autosorter.core.mover.pylnk3", mock_pylnk3_parse_fail),
        patch(
            "smart_autosorter.core.mover.os.path.exists",
            side_effect=exists_for_parse_fail,
        ),
        patch(
            "smart_autosorter.core.mover.os.path.lexists",
            side_effect=exists_for_parse_fail,
        ),
        patch(
            "smart_autosorter.core.resilient_file_ops.resilient_remove",
            side_effect=removed_on_parse_fail.append,
        ),
        pytest.raises(ValueError, match="corrupt shortcut"),
    ):
        _resolve_pending_links(pending_links, {})

    assert removed_on_parse_fail == [dest_lnk]
    assert f"Failed to atomically update Windows shortcut {dest_lnk}" in caplog.text

    # 2. _safe_replace_link failure must clean up both shadow_name and distinct dest_path
    caplog.clear()
    created_shadows: list[str] = []
    mock_pylnk3_replace_fail = MagicMock()
    mock_pylnk3_replace_fail.parse.return_value = None
    mock_pylnk3_replace_fail.for_file.side_effect = lambda *a, **k: (
        created_shadows.append(k["lnk_name"])
    )

    def exists_for_replace_fail(path):
        if (
            is_same_path(path, source_lnk)
            or is_same_path(path, dest_lnk)
            or str(path) in created_shadows
        ):
            return True
        return original_exists(path)

    removed_on_replace_fail: list[str] = []
    with (
        patch("smart_autosorter.core.mover.pylnk3", mock_pylnk3_replace_fail),
        patch(
            "smart_autosorter.core.mover.os.path.exists",
            side_effect=exists_for_replace_fail,
        ),
        patch(
            "smart_autosorter.core.mover.os.path.lexists",
            side_effect=exists_for_replace_fail,
        ),
        patch(
            "smart_autosorter.core.mover._safe_replace_link",
            side_effect=OSError("simulated shortcut replace failure"),
        ),
        patch(
            "smart_autosorter.core.resilient_file_ops.resilient_remove",
            side_effect=removed_on_replace_fail.append,
        ),
        pytest.raises(OSError, match="simulated shortcut replace failure"),
    ):
        _resolve_pending_links(pending_links, {})

    assert len(created_shadows) == 1
    assert removed_on_replace_fail == [created_shadows[0], dest_lnk]
    assert f"Failed to atomically update Windows shortcut {dest_lnk}" in caplog.text
