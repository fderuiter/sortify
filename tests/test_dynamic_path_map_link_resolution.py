import os
import shutil

import pytest

from smart_autosorter.core.cache import CacheManager
from smart_autosorter.core.db import Database
from smart_autosorter.core.db_worker import DBWorker
from smart_autosorter.core.history import HistoryManager
from smart_autosorter.core.mover import (
    _update_path_map_entry,
    execute_moves,
    resolve_new_target,
)
from smart_autosorter.core.verifier import VerificationEngine, VirtualFilesystemTracker

pytestmark = pytest.mark.cross_platform

HistoryEnv = tuple[str, Database, CacheManager, HistoryManager, DBWorker]


def test_verifier_check_collisions_rename_policy(test_history_env: HistoryEnv):
    """Test that check_collisions allows duplicate target filenames without raising duplicate_target when conflict_policy='rename'."""
    base_dir, *_ = test_history_env
    src1 = os.path.join(base_dir, "dir1", "report.pdf")
    src2 = os.path.join(base_dir, "dir2", "report.pdf")
    plan = {
        "Documents": {
            "file1.pdf": {
                "__type__": "file",
                "source_path": src1,
                "relative_source": "dir1/report.pdf",
                "target_filename": "report.pdf",
            },
            "file2.pdf": {
                "__type__": "file",
                "source_path": src2,
                "relative_source": "dir2/report.pdf",
                "target_filename": "report.pdf",
            },
        }
    }
    tracker = VirtualFilesystemTracker()
    moves_list = VerificationEngine.get_moves(base_dir, plan)
    tracker.populate_from_moves(moves_list)

    collisions_rename = tracker.check_collisions(
        moves_list, base_dir, conflict_policy="rename"
    )
    dup_targets_rename = [
        c for c in collisions_rename if c.get("type") == "duplicate_target"
    ]
    assert dup_targets_rename == []

    collisions_skip = tracker.check_collisions(
        moves_list, base_dir, conflict_policy="skip"
    )
    dup_targets_skip = [
        c for c in collisions_skip if c.get("type") == "duplicate_target"
    ]
    assert len(dup_targets_skip) == 1


def test_update_path_map_entry_and_case_normalization():
    """Test path_map dynamic update and case-insensitive resolution."""
    path_map = {
        os.path.normcase(os.path.abspath("/base/src/doc.pdf")): os.path.abspath(
            "/base/Documents/doc.pdf"
        )
    }
    src = os.path.abspath("/base/src/doc.pdf")
    new_dest = os.path.abspath("/base/Documents/doc_1.pdf")
    _update_path_map_entry(path_map, src, new_dest)

    # Look up with different casing
    resolved = resolve_new_target(src.upper(), path_map)
    assert os.path.normcase(resolved) == os.path.normcase(new_dest)


def test_dynamic_rename_link_resolution_execution(test_history_env: HistoryEnv):
    """Test that a collision rename updates path_map dynamically and points symlink to suffixed destination."""
    base_dir, db, _, history_manager, _ = test_history_env
    dest_dir = os.path.join(base_dir, "Documents")
    os.makedirs(dest_dir, exist_ok=True)

    # Pre-create an existing file at destination to cause collision
    existing_dest_file = os.path.join(dest_dir, "report.pdf")
    with open(existing_dest_file, "w") as f:
        f.write("Existing file in dest")

    # Create source file
    src_file = os.path.join(base_dir, "report.pdf")
    with open(src_file, "w") as f:
        f.write("Source file content")

    # Create source symlink pointing to source file
    symlink_path = os.path.join(base_dir, "report_link.pdf")
    try:
        os.symlink(src_file, symlink_path)
    except (OSError, NotImplementedError):
        pytest.skip("Symlinks not supported on this platform/privilege level")

    plan = {
        "Documents": {
            "report.pdf": {
                "__type__": "file",
                "source_path": src_file,
                "relative_source": "report.pdf",
                "target_filename": "report.pdf",
            },
            "report_link.pdf": {
                "__type__": "file",
                "source_path": symlink_path,
                "relative_source": "report_link.pdf",
                "target_filename": "report_link.pdf",
            },
        }
    }

    # Verify plan integrity passes
    integrity = VerificationEngine.verify_plan_integrity(base_dir, plan)
    assert (integrity.get("invalid_renames") or []) == []

    # Execute moves
    summary = execute_moves(base_dir, plan, db=db, history_manager=history_manager)
    assert not summary.get("cancelled", False)

    # Destination report_1.pdf should exist
    expected_suffixed_target = os.path.join(dest_dir, "report_1.pdf")
    assert os.path.exists(expected_suffixed_target)

    # Destination symlink should exist and readlink should point to report_1.pdf
    dest_symlink = os.path.join(dest_dir, "report_link.pdf")
    assert os.path.lexists(dest_symlink)
    symlink_target = os.readlink(dest_symlink)
    assert "report_1.pdf" in symlink_target


def test_step_ledger_and_rollback_from_dynamically_suffixed_target(
    test_history_env: HistoryEnv,
):
    """Test move ledger recording and rollback from dynamically suffixed target paths."""
    base_dir, db, _, history_manager, _ = test_history_env
    dest_dir = os.path.join(base_dir, "Documents")
    os.makedirs(dest_dir, exist_ok=True)

    session_id = history_manager.start_session(base_dir)
    src_file = os.path.join(base_dir, "data.txt")
    with open(src_file, "w") as f:
        f.write("source data")

    suffixed_target = os.path.join(dest_dir, "data_1.txt")
    seq = history_manager.moves.record_intent(session_id, src_file, suffixed_target)
    # Perform move
    shutil.move(src_file, suffixed_target)
    history_manager.moves.mark_done(session_id, seq, suffixed_target)

    # Unwind session
    unwound = history_manager.unwind_session(session_id, db=db)
    assert unwound == 1
    assert os.path.exists(src_file)
    assert not os.path.exists(suffixed_target)
