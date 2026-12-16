"""Sessions read and write the one app store (ADR 0008)."""

import time
from pathlib import Path

import pytest

from smart_autosorter.config import AppSettings
from smart_autosorter.core.db_conn import get_db_connection
from smart_autosorter.core.history import open_session_history
from smart_autosorter.core.pipeline import SortPipeline
from smart_autosorter.core.session import AppSession
from smart_autosorter.core.session_catalog import (
    find_abandoned_sessions,
    list_sessions,
    mark_session_abandoned,
)
from smart_autosorter.core.store import Store, open_store


@pytest.fixture
def store(tmp_path):
    return open_store(tmp_path / "app", legacy_session_root=tmp_path / "none")


@pytest.fixture
def session(tmp_path, store):
    src = tmp_path / "src"
    src.mkdir()
    (src / "finance_doc.txt").write_text("Finance, investment, and banking report.")
    (src / "tech_doc.txt").write_text("Software engineering, Python, algorithms.")
    (src / "health_doc.txt").write_text("Medical science, clinical trial, patient.")
    settings = AppSettings()
    settings.AI_CONSENT_GRANTED = False
    s = AppSession(settings, base_dir=str(src), store=store)
    try:
        yield s
    finally:
        s.close()


def test_session_managers_all_use_the_store(session, store):
    assert session.store is store
    assert (
        session.db.db_path
        == session.cache_manager.db_path
        == session.history_manager.db_path
        == str(store.path)
    )


def test_steps_are_logged_outside_any_sort_long_transaction(
    session, store, monkeypatch
):
    in_session = []
    record_intent = session.history_manager.moves.record_intent

    def spy(*args, **kwargs):
        in_session.append(
            session.db_worker.execute_write(
                lambda: get_db_connection(str(store.path)).in_transaction
            )
        )
        return record_intent(*args, **kwargs)

    monkeypatch.setattr(session.history_manager.moves, "record_intent", spy)

    plan, result = SortPipeline(session).run(dry_run=False)

    assert result.ok
    assert in_session and not any(in_session)
    sorted_dirs = [s for s in list_sessions(store) if s["base_dir"] == session.base_dir]
    assert len(sorted_dirs) == 1
    assert sorted_dirs[0]["history_db_path"] == str(store.path)


def test_undo_from_the_store_restores_a_sort(session, store):
    SortPipeline(session).run(dry_run=False)
    (sorted_session,) = list_sessions(store)

    with open_session_history(store) as history:
        history.rollback(sorted_session["session_id"])

    files = sorted(p.name for p in Path(session.base_dir).rglob("*") if p.is_file())
    assert files == ["finance_doc.txt", "health_doc.txt", "tech_doc.txt"]
    for name in files:
        assert (Path(session.base_dir) / name).is_file()


def _unfinished_session(store, base_dir):
    with open_session_history(store) as history:
        session_id = history.start_session(str(base_dir))
        seq = history.moves.record_intent(
            session_id, f"{base_dir}/a.txt", f"{base_dir}/Docs/a.txt"
        )
        history.moves.mark_done(session_id, seq, f"{base_dir}/Docs/a.txt")
    return session_id


@pytest.mark.real_abandoned_sessions
def test_an_unfinished_session_with_steps_is_abandoned(tmp_path, store):
    session_id = _unfinished_session(store, tmp_path)

    (entry,) = find_abandoned_sessions(store)

    assert entry["session_id"] == session_id
    assert entry["step_count"] == 1


@pytest.mark.real_abandoned_sessions
def test_a_session_marked_abandoned_is_not_offered_again(tmp_path, store):
    session_id = _unfinished_session(store, tmp_path)

    mark_session_abandoned(session_id, store)

    assert find_abandoned_sessions(store) == []


def test_list_sessions_executes_single_query(store):
    """Criterion 1: list_sessions executes one SQL statement with LEFT JOIN and GROUP BY."""
    conn = get_db_connection(str(store.path))
    with conn:
        # Session 1: 3 moves across 2 distinct source files
        conn.execute(
            "INSERT INTO sessions (session_id, timestamp, base_dir, status) VALUES (?, ?, ?, ?)",
            ("sess-1", 100.0, "/base1", "completed"),
        )
        conn.execute(
            "INSERT INTO moves (session_id, seq, src, dst, state) VALUES (?, 1, ?, ?, 'done')",
            ("sess-1", "/base1/a.txt", "/base1/dest/a.txt"),
        )
        conn.execute(
            "INSERT INTO moves (session_id, seq, src, dst, state) VALUES (?, 2, ?, ?, 'done')",
            ("sess-1", "/base1/b.txt", "/base1/dest/b.txt"),
        )
        conn.execute(
            "INSERT INTO moves (session_id, seq, src, dst, state) VALUES (?, 3, ?, ?, 'verified')",
            ("sess-1", "/base1/a.txt", "/base1/dest2/a.txt"),
        )

        # Session 2: 0 moves, 0 files (empty child records)
        conn.execute(
            "INSERT INTO sessions (session_id, timestamp, base_dir, status) VALUES (?, ?, ?, ?)",
            ("sess-2", 200.0, "/base2", "active"),
        )

    # Trace queries on the connection
    executed_queries = []
    conn.set_trace_callback(executed_queries.append)
    try:
        sessions = list_sessions(store)
    finally:
        conn.set_trace_callback(None)

    # Verify exactly ONE query was executed (Criterion 1 & Success metric)
    assert len(executed_queries) == 1
    assert "LEFT JOIN" in executed_queries[0]
    assert "GROUP BY" in executed_queries[0]

    # Verify ordering (newest timestamp first)
    assert len(sessions) == 2
    assert sessions[0]["session_id"] == "sess-2"
    assert sessions[0]["timestamp"] == 200.0
    assert sessions[0]["base_dir"] == "/base2"
    assert sessions[0]["status"] == "active"
    assert sessions[0]["step_count"] == 0
    assert sessions[0]["file_count"] == 0
    assert isinstance(sessions[0]["step_count"], int)
    assert isinstance(sessions[0]["file_count"], int)
    assert sessions[0]["history_db_path"] == str(store.path)

    assert sessions[1]["session_id"] == "sess-1"
    assert sessions[1]["timestamp"] == 100.0
    assert sessions[1]["base_dir"] == "/base1"
    assert sessions[1]["status"] == "completed"
    assert sessions[1]["step_count"] == 3
    assert sessions[1]["file_count"] == 2
    assert isinstance(sessions[1]["step_count"], int)
    assert isinstance(sessions[1]["file_count"], int)
    assert sessions[1]["history_db_path"] == str(store.path)


def test_list_sessions_benchmark_500_sessions(store):
    """Criterion 3: Benchmarks confirm that 500 session records load in under 10 ms."""
    conn = get_db_connection(str(store.path))
    with conn:
        for i in range(500):
            sid = f"perf-sess-{i:04d}"
            conn.execute(
                "INSERT INTO sessions (session_id, timestamp, base_dir, status) VALUES (?, ?, ?, ?)",
                (sid, float(i), f"/dir/{i}", "completed"),
            )
            # Add moves to every other session
            if i % 2 == 0:
                conn.execute(
                    "INSERT INTO moves (session_id, seq, src, dst, state) VALUES (?, 1, ?, ?, 'done')",
                    (sid, f"/dir/{i}/src.txt", f"/dir/{i}/dst.txt"),
                )

    # Warmup
    list_sessions(store)

    # Measure latency
    t0 = time.perf_counter()
    sessions = list_sessions(store)
    latency_ms = (time.perf_counter() - t0) * 1000.0

    assert len(sessions) == 500
    assert latency_ms < 10.0, f"Latency {latency_ms:.2f} ms exceeded 10.0 ms limit"


def test_list_sessions_legacy_database_missing_tables(tmp_path):
    """Maintain backward compatibility with older database files lacking child tables."""
    legacy_db_path = tmp_path / "legacy_app.db"
    conn = get_db_connection(str(legacy_db_path))
    with conn:
        conn.execute(
            "CREATE TABLE sessions (session_id TEXT PRIMARY KEY, timestamp REAL, base_dir TEXT, status TEXT)"
        )
        conn.execute(
            "INSERT INTO sessions (session_id, timestamp, base_dir, status) VALUES (?, ?, ?, ?)",
            ("leg-1", 50.0, "/legacy", "completed"),
        )

    store = Store(app_dir=tmp_path, path=legacy_db_path)
    sessions = list_sessions(store)
    assert len(sessions) == 1
    assert sessions[0]["session_id"] == "leg-1"
    assert sessions[0]["step_count"] == 0
    assert sessions[0]["file_count"] == 0


def test_list_sessions_revision_gate_tracks_mutations_and_isolates_copies(store):
    """Warm and mutated list_sessions calls each run one LEFT JOIN/GROUP BY query, isolate caller mutations, and ignore rolled-back transactions."""
    conn = get_db_connection(str(store.path))
    with conn:
        conn.execute(
            "INSERT INTO sessions (session_id, timestamp, base_dir, status) VALUES (?, ?, ?, ?)",
            ("s-1", 10.0, "/b1", "completed"),
        )
        conn.execute(
            "INSERT INTO moves (session_id, seq, src, dst, state) VALUES (?, 1, ?, ?, 'done')",
            ("s-1", "/b1/a.txt", "/b1/out/a.txt"),
        )

    first = list_sessions(store)
    assert len(first) == 1
    assert first[0]["step_count"] == 1
    assert first[0]["trashed_count"] == 0

    # Mutate returned dict in place and verify warm call returns uncorrupted copy via 1 query
    first[0]["step_count"] = 999
    traced_warm: list[str] = []
    conn.set_trace_callback(traced_warm.append)
    try:
        second = list_sessions(store)
    finally:
        conn.set_trace_callback(None)
    assert len(traced_warm) == 1
    assert "LEFT JOIN" in traced_warm[0]
    assert "GROUP BY" in traced_warm[0]
    assert second[0]["step_count"] == 1

    # Uncommitted transaction sees live state without poisoning cache after rollback
    conn.execute("BEGIN")
    conn.execute(
        "INSERT INTO sessions (session_id, timestamp, base_dir, status) VALUES (?, ?, ?, ?)",
        ("s-uncommitted", 20.0, "/b2", "active"),
    )
    in_tx = list_sessions(store)
    assert [row["session_id"] for row in in_tx] == ["s-uncommitted", "s-1"]
    conn.rollback()

    after_rollback = list_sessions(store)
    assert [row["session_id"] for row in after_rollback] == ["s-1"]

    # Raw SQL UPDATE/DELETE invalidates revision gate immediately
    with conn:
        conn.execute(
            "UPDATE moves SET state = 'exported_to_trash' WHERE session_id = 's-1' AND seq = 1"
        )
    updated = list_sessions(store)
    assert updated[0]["step_count"] == 0
    assert updated[0]["trashed_count"] == 1

    with conn:
        conn.execute("DELETE FROM moves WHERE session_id = 's-1'")
        conn.execute("DELETE FROM sessions WHERE session_id = 's-1'")
    assert list_sessions(store) == []
