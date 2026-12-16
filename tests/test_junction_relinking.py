import os
import sys
from unittest.mock import MagicMock, patch

import pytest

from smart_autosorter.core.cache import CacheManager
from smart_autosorter.core.db import Database
from smart_autosorter.core.db_worker import DBWorker
from smart_autosorter.core.history import HistoryManager
from smart_autosorter.core.link_manager import LinkManager
from smart_autosorter.core.mover import (
    _create_junction,
    _resolve_pending_links,
    execute_moves,
    resolve_new_target,
)
from smart_autosorter.core.path_utils import is_junction_entry, is_junction_path
from smart_autosorter.core.resilient_file_ops import resilient_remove, resilient_rmtree
from smart_autosorter.core.scanner import get_files_recursively

pytestmark = pytest.mark.cross_platform

HistoryEnv = tuple[str, Database, CacheManager, HistoryManager, DBWorker]


def test_is_junction_utilities(tmp_path):
    target = tmp_path / "target_folder"
    target.mkdir()
    junc = tmp_path / "junc_folder"
    _create_junction(str(target), str(junc))

    orig_isjunction = os.path.isjunction
    # On non-Windows, _create_junction creates a directory symlink.
    # We patch os.path.isjunction to simulate junction behavior if running on Linux.
    with patch(
        "os.path.isjunction",
        side_effect=lambda p: (
            str(p) == str(junc) or (sys.platform == "win32" and orig_isjunction(p))
        ),
    ):
        assert is_junction_path(str(junc))
        assert not is_junction_path(str(target))

        mock_entry = MagicMock()
        mock_entry.is_junction.return_value = True
        assert is_junction_entry(mock_entry)


def test_scanner_detects_junction_without_recursing(tmp_path):
    base_dir = str(tmp_path)
    target_dir = os.path.join(base_dir, "target_dir")
    os.makedirs(target_dir, exist_ok=True)

    file1 = os.path.join(target_dir, "doc1.txt")
    with open(file1, "w") as f:
        f.write("content 1")

    junc_path = os.path.join(base_dir, "junc_dir")
    _create_junction(target_dir, junc_path)

    # Patch os.path.isjunction & is_junction_entry to ensure junc_dir is treated as junction on all platforms
    def mock_isjunction(path):
        return os.path.abspath(path) == os.path.abspath(junc_path)

    with (
        patch(
            "smart_autosorter.core.scanner.is_junction_entry",
            side_effect=lambda e: getattr(e, "name", "") == "junc_dir",
        ),
        patch(
            "smart_autosorter.core.link_manager.is_junction_path",
            side_effect=mock_isjunction,
        ),
    ):
        files = get_files_recursively(base_dir)

        # Scanner should find target_dir/doc1.txt and junc_dir (link entry), but NOT junc_dir/doc1.txt
        assert "junc_dir" in files
        assert "target_dir/doc1.txt" in [f.replace("\\", "/") for f in files]
        assert "junc_dir/doc1.txt" not in [f.replace("\\", "/") for f in files]

        info = LinkManager.get_link_info(os.path.abspath(junc_path))
        assert info is not None
        assert info["type"] == "junction"
        assert os.path.normpath(info["target"]) == os.path.normpath(target_dir)


def test_relocate_target_directory_updates_junction(test_history_env: HistoryEnv):
    base_dir, db, _, history_manager, _ = test_history_env
    target_dir = os.path.join(base_dir, "target_dir")
    os.makedirs(target_dir, exist_ok=True)

    target_file = os.path.join(target_dir, "data.txt")
    with open(target_file, "w") as f:
        f.write("junction data")

    junc_path = os.path.join(base_dir, "junc_dir")
    _create_junction(target_dir, junc_path)

    def mock_isjunction(path):
        p = os.path.abspath(path)
        return p in (
            os.path.abspath(junc_path),
            os.path.abspath(os.path.join(base_dir, "sorted", "target_dir")),
        )

    with (
        patch(
            "smart_autosorter.core.scanner.is_junction_entry",
            side_effect=lambda e: getattr(e, "name", "") == "junc_dir",
        ),
        patch(
            "smart_autosorter.core.link_manager.is_junction_path",
            side_effect=mock_isjunction,
        ),
        patch(
            "smart_autosorter.core.mover.is_junction_path", side_effect=mock_isjunction
        ),
    ):
        get_files_recursively(base_dir)

        plan = {
            "sorted": {
                "target_dir": {
                    "data.txt": {
                        "__type__": "file",
                        "relative_source": "../../target_dir/data.txt",
                        "status": "Pending Move",
                        "source_path": "target_dir/data.txt",
                        "target_filename": "data.txt",
                    }
                }
            },
            "junc_dir": {
                "__type__": "file",
                "relative_source": "junc_dir",
            },
        }

        execute_moves(base_dir, plan, db, history_manager)

        new_target_dir = os.path.join(base_dir, "sorted", "target_dir")
        assert os.path.exists(os.path.join(new_target_dir, "data.txt"))

        # Check junction was updated to point to new_target_dir
        if sys.platform == "win32":
            read_target = os.readlink(junc_path)
            if read_target.startswith(("\\\\?\\", "\\??\\")):
                read_target = read_target[4:]
            assert os.path.normpath(read_target) == os.path.normpath(new_target_dir)


def test_safe_replace_link_fallback_on_oserror(tmp_path):
    """Verify _safe_replace_link falls back to resilient deletion when os.replace raises OSError."""
    from smart_autosorter.core.mover import _safe_replace_link

    target1 = tmp_path / "target1"
    target1.mkdir()
    target2 = tmp_path / "target2"
    target2.mkdir()

    junc_path = tmp_path / "test_junc"
    _create_junction(str(target1), str(junc_path))

    shadow_path = tmp_path / "shadow_junc"
    _create_junction(str(target2), str(shadow_path))

    orig_replace = os.replace
    calls = []

    def mock_replace(src, dst):
        calls.append((src, dst))
        if len(calls) == 1:
            raise OSError(183, "Cannot create a file when that file already exists")
        return orig_replace(src, dst)

    with patch("os.replace", side_effect=mock_replace):
        _safe_replace_link(str(shadow_path), str(junc_path))

    assert len(calls) == 2
    assert os.path.exists(junc_path)
    assert not os.path.exists(shadow_path)


def test_directory_cleanup_deletes_junction_without_modifying_target_files(tmp_path):
    base_dir = str(tmp_path)
    target_dir = os.path.join(base_dir, "target_dir")
    os.makedirs(target_dir, exist_ok=True)

    target_file = os.path.join(target_dir, "important.txt")
    with open(target_file, "w") as f:
        f.write("DO NOT DELETE")

    cleanup_folder = os.path.join(base_dir, "folder_to_clean")
    os.makedirs(cleanup_folder, exist_ok=True)

    junc_path = os.path.join(cleanup_folder, "target_link")
    _create_junction(target_dir, junc_path)

    def mock_isjunction(path):
        return os.path.abspath(path) == os.path.abspath(junc_path)

    with (
        patch(
            "smart_autosorter.core.mover.is_junction_path", side_effect=mock_isjunction
        ),
        patch(
            "smart_autosorter.core.resilient_file_ops.is_junction_path",
            side_effect=mock_isjunction,
        ),
    ):
        # Delete the junction directly
        resilient_remove(junc_path)

        assert not os.path.lexists(junc_path)
        # Verify target directory and files are completely intact!
        assert os.path.exists(target_dir)
        assert os.path.exists(target_file)
        with open(target_file) as f:
            assert f.read() == "DO NOT DELETE"


def test_resilient_rmtree_on_junction_removes_link_only(tmp_path):
    base_dir = str(tmp_path)
    target_dir = os.path.join(base_dir, "real_target")
    os.makedirs(target_dir, exist_ok=True)

    target_file = os.path.join(target_dir, "keep_me.txt")
    with open(target_file, "w") as f:
        f.write("safe")

    junc_path = os.path.join(base_dir, "junc_point")
    _create_junction(target_dir, junc_path)

    def mock_isjunction(path):
        return os.path.abspath(path) == os.path.abspath(junc_path)

    with patch(
        "smart_autosorter.core.resilient_file_ops.is_junction_path",
        side_effect=mock_isjunction,
    ):
        resilient_rmtree(junc_path)

        assert not os.path.lexists(junc_path)
        assert os.path.exists(target_file)


def test_resolve_new_target_logic():
    path_map = {
        os.path.normcase(
            os.path.abspath("/base/target_dir/file1.txt")
        ): os.path.abspath("/base/sorted/target_dir/file1.txt")
    }

    resolved = resolve_new_target("/base/target_dir", path_map)
    assert os.path.normpath(resolved) == os.path.normpath(
        os.path.abspath("/base/sorted/target_dir")
    )


def test_relocate_target_directory_handles_osreplace_error(
    test_history_env: HistoryEnv,
):
    base_dir, db, _, history_manager, _ = test_history_env
    target_dir = os.path.join(base_dir, "target_dir")
    os.makedirs(target_dir, exist_ok=True)

    target_file = os.path.join(target_dir, "data.txt")
    with open(target_file, "w") as f:
        f.write("junction data")

    junc_path = os.path.join(base_dir, "junc_dir")
    _create_junction(target_dir, junc_path)

    orig_replace = os.replace
    replace_calls = 0

    def mock_replace(src, dst):
        nonlocal replace_calls
        replace_calls += 1
        if replace_calls == 1:
            raise OSError("WinError 5 Access Denied")
        return orig_replace(src, dst)

    def mock_isjunction(path):
        p = os.path.abspath(path)
        return p in (
            os.path.abspath(junc_path),
            os.path.abspath(os.path.join(base_dir, "sorted", "target_dir")),
        )

    with (
        patch(
            "smart_autosorter.core.scanner.is_junction_entry",
            side_effect=lambda e: getattr(e, "name", "") == "junc_dir",
        ),
        patch(
            "smart_autosorter.core.link_manager.is_junction_path",
            side_effect=mock_isjunction,
        ),
        patch(
            "smart_autosorter.core.mover.is_junction_path", side_effect=mock_isjunction
        ),
        patch("os.replace", side_effect=mock_replace),
    ):
        get_files_recursively(base_dir)

        plan = {
            "sorted": {
                "target_dir": {
                    "data.txt": {
                        "__type__": "file",
                        "relative_source": "../../target_dir/data.txt",
                        "status": "Pending Move",
                        "source_path": "target_dir/data.txt",
                        "target_filename": "data.txt",
                    }
                }
            },
            "junc_dir": {
                "__type__": "file",
                "relative_source": "junc_dir",
            },
        }

        execute_moves(base_dir, plan, db, history_manager)
        assert replace_calls >= 2


def test_junction_rollback_cleans_up_shadow_via_is_junction_path_and_distinct_dest(
    tmp_path, caplog
):
    target_dir = tmp_path / "target_dir"
    target_dir.mkdir()
    source_junc = str(tmp_path / "source_junc")
    dest_dir = tmp_path / "moved"
    dest_dir.mkdir()
    dest_junc = str(dest_dir / "dest_junc")

    created_shadows: list[str] = []

    def fake_create_junction(_target: str, shadow: str) -> None:
        created_shadows.append(shadow)

    orig_lexists = os.path.lexists

    def mock_lexists(path: str) -> bool:
        if str(path) in created_shadows:
            return False
        if os.path.abspath(str(path)) in (
            os.path.abspath(source_junc),
            os.path.abspath(dest_junc),
        ):
            return True
        return orig_lexists(path)

    removed_paths: list[str] = []
    pending_links = [
        {
            "source_path": source_junc,
            "dest_path": dest_junc,
            "link_info": {"type": "junction", "target": str(target_dir)},
        }
    ]

    with (
        patch(
            "smart_autosorter.core.mover._create_junction",
            side_effect=fake_create_junction,
        ),
        patch("smart_autosorter.core.mover.os.path.lexists", side_effect=mock_lexists),
        patch(
            "smart_autosorter.core.mover.is_junction_path",
            side_effect=lambda p: str(p) in created_shadows,
        ),
        patch(
            "smart_autosorter.core.mover._safe_replace_link",
            side_effect=OSError("simulated junction replace failure"),
        ),
        patch(
            "smart_autosorter.core.resilient_file_ops.resilient_remove",
            side_effect=removed_paths.append,
        ),
        pytest.raises(OSError, match="simulated junction replace failure"),
    ):
        _resolve_pending_links(pending_links, {})

    assert len(created_shadows) == 1
    assert removed_paths == [created_shadows[0], dest_junc]
    assert f"Failed to atomically update junction {dest_junc}" in caplog.text


def test_junction_validation_failure_logs_and_rolls_back_distinct_dest(
    tmp_path, caplog
):
    target_dir = tmp_path / "target_dir"
    target_dir.mkdir()
    source_junc = tmp_path / "source_junc"
    _create_junction(str(target_dir), str(source_junc))

    dest_dir = tmp_path / "moved"
    dest_dir.mkdir()
    dest_junc = dest_dir / "dest_junc"
    _create_junction(str(target_dir), str(dest_junc))

    pending_links = [
        {
            "source_path": str(source_junc),
            "dest_path": str(dest_junc),
            "link_info": {"type": "junction", "target": str(target_dir)},
        }
    ]

    with (
        patch("smart_autosorter.core.mover._create_junction", return_value=None),
        patch("smart_autosorter.core.mover.is_junction_path", return_value=False),
        pytest.raises(RuntimeError, match="Shadow junction creation failed validation"),
    ):
        _resolve_pending_links(pending_links, {})

    assert not os.path.lexists(dest_junc)
    assert os.path.lexists(source_junc)
    assert f"Failed to atomically update junction {dest_junc}" in caplog.text


def test_junction_rollback_preserves_in_place_dest(tmp_path, caplog):
    old_target = tmp_path / "old_target"
    new_target = tmp_path / "new_target"
    old_target.mkdir()
    new_target.mkdir()

    junc_path = tmp_path / "in_place_junc"
    _create_junction(str(old_target), str(junc_path))

    path_map = {
        os.path.normcase(os.path.abspath(str(old_target))): os.path.abspath(
            str(new_target)
        )
    }
    pending_links = [
        {
            "source_path": str(junc_path),
            "dest_path": str(junc_path),
            "link_info": {"type": "junction", "target": str(old_target)},
        }
    ]

    with (
        patch(
            "smart_autosorter.core.mover._safe_replace_link",
            side_effect=OSError("simulated in-place junction failure"),
        ),
        pytest.raises(OSError, match="simulated in-place junction failure"),
    ):
        _resolve_pending_links(pending_links, path_map)

    assert os.path.lexists(junc_path)
    assert not any(".shadow_" in p.name for p in tmp_path.iterdir())
    assert f"Failed to atomically update junction {junc_path}" in caplog.text
