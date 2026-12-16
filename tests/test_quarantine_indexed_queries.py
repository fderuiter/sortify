"""Regression tests for indexed quarantine queries and batched move-ledger sync."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from smart_autosorter.core.db_conn import get_db_connection
from smart_autosorter.core.db_worker import DBWorker
from smart_autosorter.core.quarantine_interceptor import (
    QuarantineInterceptorService,
    _is_content_approved_for_release,
)
from smart_autosorter.core.store import open_store


@pytest.fixture
def store_db(tmp_path: Path):
    """Yield a migrated app store Database and worker."""
    store = open_store(
        app_dir=tmp_path / "app_data",
        legacy_session_root=tmp_path / "no_legacy",
    )
    worker = DBWorker()
    db = store.database(worker)
    try:
        yield store, db, worker
    finally:
        worker.stop()


def test_explain_query_plan_uses_indexes_without_table_scans_or_temp_btree(
    store_db, tmp_path: Path
):
    """EXPLAIN QUERY PLAN confirms index seeks with no table scans or temp B-tree sorts."""
    store, db, _worker = store_db
    ws = tmp_path / "Workspace"
    ws.mkdir()

    # Seed enough rows so the SQLite query planner evaluates index selectivity realistically
    conn = get_db_connection(str(store.path))
    with conn:
        qr_rows = [
            (
                f"job_{i}",
                str(ws),
                str(ws).replace("\\", "/").lower(),
                f"file_{i}.txt",
                f".quarantine/file_{i}.txt",
                f"fhash_{i}",
                f"ahash_{i}" if i % 5 == 0 else None,
                "RELEASED" if i % 5 == 0 else "STAGED",
                "release" if i % 5 == 0 else "quarantine",
                json.dumps(
                    [{"status": "RELEASED", "approved_file_hash": f"ahash_{i}"}]
                ),
                float(i),
                float(i),
            )
            for i in range(200)
        ]
        conn.executemany(
            """
            INSERT INTO quarantine_records (
                job_id, base_dir, base_dir_norm, original_filepath, staged_filepath,
                file_hash, approved_file_hash, status, policy_action, audit_log,
                created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            qr_rows,
        )
        move_rows = [
            (
                "sess_1",
                i,
                str(ws / f"src_{i}.txt"),
                str(ws / ".quarantine" / f"file_{i}.txt"),
                "done" if i % 2 == 0 else "verified",
                float(i),
                float(i),
            )
            for i in range(200)
        ]
        conn.executemany(
            """
            INSERT INTO moves (session_id, seq, src, dst, state, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            move_rows,
        )

    queries = [
        (
            "release_file_hash",
            """
            SELECT 1 FROM quarantine_records
            WHERE file_hash = ?
              AND UPPER(status) = 'RELEASED'
              AND LOWER(policy_action) = 'release'
            LIMIT 1
            """,
            ("fhash_10",),
        ),
        (
            "release_approved_hash",
            """
            SELECT 1 FROM quarantine_records
            WHERE approved_file_hash = ?
              AND UPPER(status) = 'RELEASED'
              AND LOWER(policy_action) = 'release'
            LIMIT 1
            """,
            ("ahash_10",),
        ),
        (
            "release_null_fallback",
            """
            SELECT audit_log FROM quarantine_records
            WHERE approved_file_hash IS NULL
              AND UPPER(status) = 'RELEASED'
              AND LOWER(policy_action) = 'release'
            """,
            (),
        ),
        (
            "base_dir_with_status",
            """
            SELECT job_id, base_dir, original_filepath, staged_filepath, file_hash,
                   status, policy_action, audit_log, created_at, updated_at, error_message
            FROM quarantine_records
            WHERE base_dir_norm = ?
              AND status COLLATE NOCASE = ?
            ORDER BY created_at ASC
            """,
            (str(ws).replace("\\", "/").lower(), "STAGED"),
        ),
        (
            "base_dir_without_status",
            """
            SELECT job_id, base_dir, original_filepath, staged_filepath, file_hash,
                   status, policy_action, audit_log, created_at, updated_at, error_message
            FROM quarantine_records
            WHERE base_dir_norm = ?
            ORDER BY created_at ASC
            """,
            (str(ws).replace("\\", "/").lower(),),
        ),
        (
            "base_dir_null_fallback",
            """
            SELECT job_id, base_dir, original_filepath, staged_filepath, file_hash,
                   status, policy_action, audit_log, created_at, updated_at, error_message
            FROM quarantine_records
            WHERE base_dir_norm IS NULL
            ORDER BY created_at ASC
            """,
            (),
        ),
        (
            "moves_dst_in",
            """
            SELECT session_id, seq, src, dst, state
            FROM moves
            WHERE LOWER(dst) IN (?, ?)
              AND state IN ('done', 'verified')
            """,
            (
                str(ws / ".quarantine" / "file_1.txt").lower(),
                str(ws / ".quarantine" / "file_2.txt").lower(),
            ),
        ),
    ]

    for label, sql, params in queries:
        plan_lines = [
            str(row[3])
            for row in conn.execute(f"EXPLAIN QUERY PLAN {sql}", params).fetchall()
        ]
        joined = " | ".join(plan_lines)
        assert "SCAN quarantine_records" not in joined, f"{label}: {joined}"
        assert "SCAN moves" not in joined, f"{label}: {joined}"
        assert "USE TEMP B-TREE FOR ORDER BY" not in joined, f"{label}: {joined}"
        assert "USING INDEX" in joined, f"{label}: {joined}"

    # Verify the actual Database helper returns expected results
    assert db._has_approved_release_hash("fhash_10") is True
    assert db._has_approved_release_hash("ahash_10") is True
    assert db._has_approved_release_hash("missing_hash") is False


def test_release_approval_equivalence_and_fallbacks(store_db, tmp_path: Path):
    """Verify exact release-approval semantics across indexed, NULL-fallback, and mock DB paths."""
    store, db, _worker = store_db
    ws = str(tmp_path / "ws")

    # 1. RELEASED + release via audit_log approved_file_hash (different from file_hash)
    db.stage_quarantine_record(
        job_id="q_rel_audit",
        base_dir=ws,
        original_filepath="a.txt",
        staged_filepath=".quarantine/a.txt",
        file_hash="orig_hash_a",
        policy_action="quarantine",
    )
    db.update_quarantine_status(
        job_id="q_rel_audit",
        status="RELEASED",
        policy_action="release",
        audit_entry={"approved_file_hash": "approved_hash_a"},
    )
    assert _is_content_approved_for_release(db, ws, file_hash="orig_hash_a") is True
    assert _is_content_approved_for_release(db, ws, file_hash="approved_hash_a") is True
    assert _is_content_approved_for_release(db, ws, file_hash="unrelated_hash") is False

    # 2. RELEASED + session_undo must NOT approve release
    db.stage_quarantine_record(
        job_id="q_undo",
        base_dir=ws,
        original_filepath="b.txt",
        staged_filepath=".quarantine/b.txt",
        file_hash="undo_hash",
        policy_action="quarantine",
    )
    db.update_quarantine_status(
        job_id="q_undo",
        status="RELEASED",
        policy_action="session_undo",
    )
    assert _is_content_approved_for_release(db, ws, file_hash="undo_hash") is False

    # 3. STAGED + release must NOT approve release
    db.stage_quarantine_record(
        job_id="q_staged",
        base_dir=ws,
        original_filepath="c.txt",
        staged_filepath=".quarantine/c.txt",
        file_hash="staged_hash",
        policy_action="release",
    )
    assert _is_content_approved_for_release(db, ws, file_hash="staged_hash") is False

    # 4. Direct SQL insert leaving approved_file_hash IS NULL still resolves via narrow fallback
    conn = get_db_connection(str(store.path))
    with conn:
        conn.execute(
            """
            INSERT INTO quarantine_records (
                job_id, base_dir, original_filepath, staged_filepath,
                file_hash, status, policy_action, audit_log, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, 'RELEASED', 'release', ?, 1.0, 1.0)
            """,
            (
                "q_direct_sql",
                ws,
                "legacy.txt",
                ".quarantine/legacy.txt",
                "legacy_orig_hash",
                json.dumps([{"approved_file_hash": "legacy_approved_hash"}]),
            ),
        )
    assert (
        _is_content_approved_for_release(db, ws, file_hash="legacy_approved_hash")
        is True
    )

    # 5. Mock DB fallback preserves existing test double behavior
    mock_db = MagicMock()
    mock_db.get_all_quarantine_records.return_value = [
        {
            "status": "RELEASED",
            "policy_action": "release",
            "file_hash": "mock_hash",
            "audit_log": [],
        }
    ]
    assert _is_content_approved_for_release(mock_db, ws, file_hash="mock_hash") is True
    assert (
        _is_content_approved_for_release(mock_db, ws, file_hash="other_hash") is False
    )


def test_base_dir_query_equivalence_case_slashes_miss_and_null_fallback(
    store_db, tmp_path: Path
):
    """Verify indexed base_dir queries preserve case-folding, slashes, ordering, misses, and NULL fallback."""
    store, db, _worker = store_db
    ws = tmp_path / "MixedCaseDir"
    ws.mkdir()

    db.stage_quarantine_record(
        job_id="q1",
        base_dir=str(ws),
        original_filepath="f1.txt",
        staged_filepath=".quarantine/f1.txt",
        file_hash="h1",
    )
    time.sleep(0.005)
    db.stage_quarantine_record(
        job_id="q2",
        base_dir=str(ws) + os.sep,
        original_filepath="f2.txt",
        staged_filepath=".quarantine/f2.txt",
        file_hash="h2",
    )
    db.update_quarantine_status(job_id="q2", status="DISMISSED")

    # Direct SQL insert with base_dir_norm IS NULL and Windows-style mixed slashes
    conn = get_db_connection(str(store.path))
    with conn:
        conn.execute(
            """
            INSERT INTO quarantine_records (
                job_id, base_dir, original_filepath, staged_filepath,
                file_hash, status, policy_action, audit_log, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, 'STAGED', 'quarantine', '[]', 0.5, 0.5)
            """,
            (
                "q0_null_norm",
                str(ws).upper() + "/",
                "f0.txt",
                ".quarantine/f0.txt",
                "h0",
            ),
        )
        conn.execute(
            """
            INSERT INTO quarantine_records (
                job_id, base_dir, base_dir_norm, original_filepath, staged_filepath,
                file_hash, status, policy_action, audit_log, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, 'STAGED', 'quarantine', '[]', 10.0, 10.0)
            """,
            (
                "q_win",
                "C:\\Users\\Alice\\Docs\\",
                "c:/users/alice/docs",
                "win.txt",
                ".quarantine/win.txt",
                "hw",
            ),
        )

    # Case-folded + trailing slash lookup returns all 3 in created_at ASC order
    recs = db.get_quarantine_records_by_base_dir(str(ws).lower() + "/")
    assert [r["job_id"] for r in recs] == ["q0_null_norm", "q1", "q2"]

    # Case-insensitive status filter
    staged_recs = db.get_quarantine_records_by_base_dir(
        str(ws).upper(), status="staged"
    )
    assert [r["job_id"] for r in staged_recs] == ["q0_null_norm", "q1"]

    dismissed_recs = db.get_quarantine_records_by_base_dir(
        str(ws).lower(), status="dismissed"
    )
    assert [r["job_id"] for r in dismissed_recs] == ["q2"]

    # Cross-platform Windows drive path matching
    win_recs = db.get_quarantine_records_by_base_dir("c:/users/alice/docs")
    assert [r["job_id"] for r in win_recs] == ["q_win"]

    # Empty-directory miss returns empty list
    empty_dir = tmp_path / "EmptyDir"
    empty_dir.mkdir()
    assert db.get_quarantine_records_by_base_dir(str(empty_dir)) == []


def test_batch_release_and_dismiss_sync_move_ledger_in_single_transaction(
    store_db, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Batch release and dismiss synchronize moves in one write transaction and one cache invalidation."""
    store, db, worker = store_db
    ws = tmp_path / "batch_ws"
    q_dir = ws / ".sortify_quarantine"
    q_dir.mkdir(parents=True)

    interceptor = QuarantineInterceptorService(db=db)

    # --- Batch release of 4 files ---
    release_ids: list[str] = []
    conn = get_db_connection(str(store.path))
    for i in range(4):
        staged_file = q_dir / f"rel_{i}.txt"
        staged_file.write_text(f"release payload {i}", encoding="utf-8")
        job_id = f"job_rel_{i}"
        db.stage_quarantine_record(
            job_id=job_id,
            base_dir=str(ws),
            original_filepath=f"rel_{i}.txt",
            staged_filepath=str(staged_file),
            file_hash=f"rel_hash_{i}",
        )
        release_ids.append(job_id)
        with conn:
            conn.execute(
                """
                INSERT INTO moves (session_id, seq, src, dst, state, created_at, updated_at)
                VALUES (?, ?, ?, ?, 'done', 1.0, 1.0)
                """,
                ("sess_rel", i + 1, str(ws / f"orig_rel_{i}.txt"), str(staged_file)),
            )

    orig_execute_write = worker.execute_write
    sync_write_calls = 0

    def counting_execute_write(fn, *args, **kwargs):
        nonlocal sync_write_calls
        if getattr(fn, "__qualname__", "").startswith(
            "QuarantineInterceptorService._sync_move_ledger_for_quarantine_actions."
        ):
            sync_write_calls += 1
        return orig_execute_write(fn, *args, **kwargs)

    invalidate_calls = 0
    orig_invalidate = getattr(db, "invalidate_cache", None)

    def counting_invalidate(*args, **kwargs):
        nonlocal invalidate_calls
        invalidate_calls += 1
        if callable(orig_invalidate):
            return orig_invalidate(*args, **kwargs)
        return None

    monkeypatch.setattr(worker, "execute_write", counting_execute_write)
    monkeypatch.setattr(db, "invalidate_cache", counting_invalidate, raising=False)

    rel_results = interceptor.release_quarantine_batch(release_ids)
    assert all(r["status"] == "RELEASED" for r in rel_results)
    assert sync_write_calls == 1
    assert invalidate_calls == 1

    # Verify every move row dst was updated to the released destination
    move_dsts = dict(
        conn.execute(
            "SELECT seq, dst FROM moves WHERE session_id = 'sess_rel'"
        ).fetchall()
    )
    for i in range(4):
        assert Path(move_dsts[i + 1]).name == f"rel_{i}.txt"
        assert Path(move_dsts[i + 1]).parent == ws

    # --- Batch dismiss (trash) of 3 files ---
    trash_ids: list[str] = []
    for i in range(3):
        staged_file = q_dir / f"trash_{i}.txt"
        staged_file.write_text(f"trash payload {i}", encoding="utf-8")
        job_id = f"job_trash_{i}"
        db.stage_quarantine_record(
            job_id=job_id,
            base_dir=str(ws),
            original_filepath=f"trash_{i}.txt",
            staged_filepath=str(staged_file),
            file_hash=f"trash_hash_{i}",
        )
        trash_ids.append(job_id)
        with conn:
            conn.execute(
                """
                INSERT INTO moves (session_id, seq, src, dst, state, created_at, updated_at)
                VALUES (?, ?, ?, ?, 'verified', 2.0, 2.0)
                """,
                ("sess_trash", i + 1, str(ws / f"trash_{i}.txt"), str(staged_file)),
            )

    sync_write_calls = 0
    invalidate_calls = 0
    dismiss_results = interceptor.dismiss_quarantine_batch(
        trash_ids,
        disposition="trash",
        trash_fn=lambda p: os.remove(p),
    )
    assert all(r["status"] == "DISMISSED" for r in dismiss_results)
    assert sync_write_calls == 1
    assert invalidate_calls == 1

    trash_states = [
        row[0]
        for row in conn.execute(
            "SELECT state FROM moves WHERE session_id = 'sess_trash'"
        ).fetchall()
    ]
    assert trash_states == ["exported_to_trash"] * 3
