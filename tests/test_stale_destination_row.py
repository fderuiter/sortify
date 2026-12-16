"""A leftover DB row at a move's destination must not abort the sort (#724)."""

import os

import pytest

from smart_autosorter.core.cache import CacheManager
from smart_autosorter.core.db import Database
from smart_autosorter.core.db_worker import DBWorker
from smart_autosorter.core.history import HistoryManager
from smart_autosorter.core.mover import execute_moves

HistoryEnv = tuple[str, Database, CacheManager, HistoryManager, DBWorker]


@pytest.fixture
def env(test_history_env: HistoryEnv) -> tuple[str, Database, HistoryManager]:
    base_dir, db, _cache, history, _worker = test_history_env
    return base_dir, db, history


def _filepaths(db, base_dir):
    # Writes land on the worker thread; wait for them and read past the cache.
    db.worker.execute_write(lambda: None)
    db.invalidate_cache()
    return sorted(doc[0] for doc in db.get_all_documents(base_dir))


def test_update_document_path_replaces_stale_destination_row(env):
    base_dir, db, _ = env
    db.upsert_document(base_dir, "report.txt", "h1", "fresh report")
    db.upsert_document(base_dir, "Cat/report.txt", "h0", "stale report")

    db.update_document_path(base_dir, "report.txt", "Cat/report.txt")

    assert _filepaths(db, base_dir) == ["Cat/report.txt"]
    assert db.get_document(base_dir, "Cat/report.txt")["file_hash"] == "h1"


def test_sort_succeeds_with_stale_destination_row(env):
    base_dir, db, history = env
    for name in ("notes.txt", "report.txt"):
        with open(os.path.join(base_dir, name), "w", encoding="utf-8") as f:
            f.write(f"contents of {name}")
    db.upsert_document(base_dir, "notes.txt", "h2", "notes")
    db.upsert_document(base_dir, "report.txt", "h1", "report")
    db.upsert_document(base_dir, "Cat/report.txt", "h0", "stale")

    plan = {
        "Cat": {
            name: {
                "__type__": "file",
                "relative_source": f"../{name}",
                "target_filename": name,
            }
            for name in ("notes.txt", "report.txt")
        }
    }
    execute_moves(base_dir, plan, db, history)

    assert sorted(os.listdir(os.path.join(base_dir, "Cat"))) == [
        "notes.txt",
        "report.txt",
    ]
    assert _filepaths(db, base_dir) == ["Cat/notes.txt", "Cat/report.txt"]
    assert db.get_document(base_dir, "Cat/report.txt")["file_hash"] == "h1"


def test_update_without_source_row_keeps_destination_row(env):
    # A replayed update (e.g. during rollback) must not delete the row it targets.
    base_dir, db, _ = env
    db.upsert_document(base_dir, "report.txt", "h1", "report")

    db.update_document_path(base_dir, "Cat/report.txt", "report.txt")

    assert _filepaths(db, base_dir) == ["report.txt"]
