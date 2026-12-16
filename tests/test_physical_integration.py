import os
from pathlib import Path

import pytest

from smart_autosorter.core.cache import CacheManager
from smart_autosorter.core.db import Database
from smart_autosorter.core.db_worker import DBWorker
from smart_autosorter.core.history import HistoryManager
from smart_autosorter.core.mover import execute_moves

pytestmark = [pytest.mark.slow, pytest.mark.integration]

HistoryEnv = tuple[str, Database, CacheManager, HistoryManager, DBWorker]


def test_physical_move(test_history_env: HistoryEnv):
    """Test that files are physically relocated from local source to local destination."""
    base_dir, db, _, history_manager, _ = test_history_env
    work_dir = Path(base_dir)
    source_file = work_dir / "source.txt"
    source_file.write_text("hello")

    plan = {
        "target_folder": {
            "source.txt": {
                "__type__": "file",
                "relative_source": "../source.txt",
                "target_filename": "source.txt",
            }
        }
    }

    execute_moves(base_dir, plan, db, history_manager)

    assert not os.path.exists(source_file)
    assert os.path.exists(work_dir / "target_folder" / "source.txt")
    assert (work_dir / "target_folder" / "source.txt").read_text() == "hello"


def test_naming_collision_resolution(test_history_env: HistoryEnv):
    """Test that naming collisions create files with numeric suffixes."""
    base_dir, db, _, history_manager, _ = test_history_env
    work_dir = Path(base_dir)
    # Create the source file
    source_file = work_dir / "source.txt"
    source_file.write_text("new content")

    # Create an existing file in the target folder with the same name
    target_folder = work_dir / "target_folder"
    target_folder.mkdir()
    target_file = target_folder / "source.txt"
    target_file.write_text("existing content")

    plan = {
        "target_folder": {
            "source.txt": {
                "__type__": "file",
                "relative_source": "../source.txt",
                "target_filename": "source.txt",
            }
        }
    }

    execute_moves(base_dir, plan, db, history_manager)

    # Both files should exist in the target folder
    assert target_file.read_text() == "existing content"

    # The new file should have a suffix
    suffixed_file = target_folder / "source_1.txt"
    assert suffixed_file.exists()
    assert suffixed_file.read_text() == "new content"

    # The source file should be gone
    assert not source_file.exists()


def test_empty_source_folder_cleanup(test_history_env: HistoryEnv):
    """Test that empty source folders are recursively deleted after moving."""
    base_dir, db, _, history_manager, _ = test_history_env
    work_dir = Path(base_dir)
    nested_dir = work_dir / "a" / "b" / "c"
    nested_dir.mkdir(parents=True)

    source_file = nested_dir / "move_me.txt"
    source_file.write_text("content")

    # Ensure source directories exist before move
    assert nested_dir.exists()

    plan = {
        "target_folder": {
            "a/b/c/move_me.txt": {
                "__type__": "file",
                "relative_source": "../a/b/c/move_me.txt",
                "target_filename": "move_me.txt",
            }
        },
        "a_dir": {
            "__type__": "directory",
            "source_path": str(work_dir / "a"),
            "status": "To Be Deleted",
        },
        "b_dir": {
            "__type__": "directory",
            "source_path": str(work_dir / "a" / "b"),
            "status": "To Be Deleted",
        },
        "c_dir": {
            "__type__": "directory",
            "source_path": str(work_dir / "a" / "b" / "c"),
            "status": "To Be Deleted",
        },
    }

    summary = execute_moves(base_dir, plan, db, history_manager)

    # The target file should exist
    assert (work_dir / "target_folder" / "move_me.txt").exists()

    # The source directories should be deleted
    assert not (work_dir / "a" / "b" / "c").exists()
    assert not (work_dir / "a" / "b").exists()
    assert not (work_dir / "a").exists()

    # Expect 3 deleted folders
    assert summary["deleted_folders"] == 3
