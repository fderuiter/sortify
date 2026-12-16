import os
from unittest.mock import patch

import pytest

from smart_autosorter.core.cache import CacheManager
from smart_autosorter.core.db import Database
from smart_autosorter.core.db_worker import DBWorker
from smart_autosorter.core.history import HistoryManager
from smart_autosorter.core.mover import execute_moves

HistoryEnv = tuple[str, Database, CacheManager, HistoryManager, DBWorker]


@pytest.fixture
def test_env(test_history_env: HistoryEnv) -> HistoryEnv:
    base_dir, db, cache, history_manager, db_worker = test_history_env

    # Create dummy files to move
    file1 = os.path.join(base_dir, "file1.txt")
    with open(file1, "w") as f:
        f.write("content 1")
    db.upsert_document(base_dir, "file1.txt", "hash1", "text1")

    return base_dir, db, cache, history_manager, db_worker


def test_automatic_rollback_on_failed_move(test_env):
    """Verify that a physical move failure triggers automatic rollback and database state recovery."""
    base_dir, db, cache, history_manager, db_worker = test_env

    # We want to move file1.txt to folder/file1.txt
    plan = {
        "folder": {
            "file1.txt": {
                "__type__": "file",
                "relative_source": "../file1.txt",
                "status": "To Be Sorted",
            }
        }
    }

    # Make the mover's file move fail
    def mock_move(src, dst):
        raise OSError("Intentional permission error on file write")

    with patch(
        "smart_autosorter.core.resilient_file_ops.resilient_move", side_effect=mock_move
    ):
        with pytest.raises(OSError, match="Intentional permission error on file write"):
            execute_moves(base_dir, plan, db, history_manager)

    # Acceptance Criteria Check:
    # 1. file1.txt should still exist in original location
    original_path = os.path.join(base_dir, "file1.txt")
    assert os.path.exists(original_path)

    # 2. Database paths must match the pre-move snapshot paths exactly after rollback
    doc = db.get_document(base_dir, "file1.txt")
    assert doc is not None
    assert doc["file_hash"] == "hash1"
