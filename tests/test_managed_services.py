"""Real-writer tests for shared service ownership and exception cleanup."""

import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from smart_autosorter.core.services import acquire_services
from smart_autosorter.core.store import Store

pytestmark = pytest.mark.real_db_worker


def test_overlapping_leases_share_writer_and_release_independently(tmp_path):
    store = Store(tmp_path, tmp_path / "sortify.db")
    with acquire_services(store) as first:
        worker = first.worker
        with acquire_services(
            Store(tmp_path, tmp_path / "sub" / ".." / "sortify.db")
        ) as second:
            assert first.db is second.db
            assert first.history is second.history
            assert first.worker is second.worker
            assert first.db.db_path == first.history.db_path == first.cache.db_path
        assert worker.thread.is_alive()
        assert worker.execute_write(lambda: 42) == 42
    assert not worker.thread.is_alive()
    first.close()


def test_concurrent_consumers_acquire_one_writer(tmp_path):
    store = Store(tmp_path, tmp_path / "sortify.db")
    barrier = threading.Barrier(4)

    def use_store(_):
        with acquire_services(store) as lease:
            barrier.wait(timeout=10)
            identity = id(lease.worker)
            assert (
                lease.worker.execute_write(lambda: threading.current_thread())
                is lease.worker.thread
            )
            barrier.wait(timeout=10)
            return identity

    with ThreadPoolExecutor(max_workers=4) as pool:
        assert len(set(pool.map(use_store, range(4)))) == 1


def test_failure_and_system_exit_release_leases(tmp_path):
    store = Store(tmp_path, tmp_path / "sortify.db")
    with acquire_services(store) as parent:
        with pytest.raises(SystemExit):
            with acquire_services(store):
                raise SystemExit(1)
        assert parent.worker.execute_write(lambda: "still active") == "still active"
    with acquire_services(store) as reopened:
        assert reopened.worker is not parent.worker


def test_custom_paths_are_distinct_and_queues_drain(tmp_path):
    completed = []
    custom_db = tmp_path / "one.db"
    sorted_dir = tmp_path / "sorted"
    sorted_dir.mkdir()
    with acquire_services(db_path=custom_db) as one:
        worker = one.worker
        assert one.history is not None
        assert one.cache is not None
        assert one.db.db_path == one.history.db_path == one.cache.db_path
        sid = one.history.start_session(str(sorted_dir))
        seq = one.history.moves.record_intent(
            sid, "/src/a.txt", "/dst/a.txt", src_sha256="abc123"
        )
        one.history.moves.mark_done(sid, seq, "/dst/a.txt")
        with acquire_services(db_path=tmp_path / "two.db") as two:
            assert one.worker is not two.worker
            assert two.history is not None
        one.worker.execute_write_async(lambda: completed.append("written"))
    assert completed == ["written"]
    assert not worker.thread.is_alive()


def test_failed_construction_does_not_poison_registry(tmp_path, monkeypatch):
    store = Store(tmp_path, tmp_path / "sortify.db")
    real = Store.database

    def fail(self, worker):
        raise ValueError("schema construction failed")

    monkeypatch.setattr(Store, "database", fail)
    with pytest.raises(ValueError, match="schema construction failed"):
        acquire_services(store)
    monkeypatch.setattr(Store, "database", real)
    with acquire_services(store) as lease:
        assert lease.worker.thread.is_alive()


def test_reopening_waits_for_the_previous_writer_to_drain(tmp_path):
    store = Store(tmp_path, tmp_path / "sortify.db")
    first = acquire_services(store)
    entered = threading.Event()
    finish = threading.Event()

    def pending_write():
        entered.set()
        assert finish.wait(timeout=10)

    first.worker.execute_write_async(pending_write)
    assert entered.wait(timeout=10)
    with ThreadPoolExecutor(max_workers=2) as pool:
        closing = pool.submit(first.close)
        # Wait for close to enqueue the drain marker, not an arbitrary sleep.
        from smart_autosorter.core import services

        with services._condition:
            services._condition.wait_for(lambda: first._services.closing, timeout=10)
        opening = pool.submit(acquire_services, store)
        finish.set()
        closing.result(timeout=10)
        with opening.result(timeout=10) as reopened:
            assert not first.worker.thread.is_alive()
            assert reopened.worker is not first.worker


def test_live_session_and_history_export_share_services(tmp_path):
    from smart_autosorter.config import AppSettings
    from smart_autosorter.core.history import open_session_history
    from smart_autosorter.core.session import AppSession

    store = Store(tmp_path, tmp_path / "sortify.db")
    settings = AppSettings(str(tmp_path / "settings.json"))
    session = AppSession(settings, str(tmp_path), store=store)
    try:
        with open_session_history(store) as history:
            assert history is session.history_manager
            assert history.db.worker is session.db_worker
        assert session.db_worker.execute_write(lambda: True)
    finally:
        session.close()


def test_acquire_services_opens_standalone_main_database(tmp_path):
    from smart_autosorter.core.db import Database
    from smart_autosorter.core.db_conn import get_db_connection
    from smart_autosorter.core.db_worker import DBWorker
    from smart_autosorter.core.migrations import StoreTooNewError

    standalone_db = tmp_path / "standalone.db"
    setup_worker = DBWorker()
    try:
        Database(standalone_db, setup_worker)
    finally:
        setup_worker.stop(stop_embeddings=False)

    with acquire_services(db_path=standalone_db) as lease:
        assert lease.db is not None
        assert lease.cache is not None
        assert lease.history is not None
        sid = lease.history.start_session(str(tmp_path))
        assert sid

    with acquire_services(db_path=standalone_db) as reopened:
        assert reopened.history is not None
        assert reopened.db is not None

    future_db = tmp_path / "future.db"
    conn = get_db_connection(str(future_db))
    with conn:
        conn.execute("PRAGMA user_version = 99")
    with pytest.raises(StoreTooNewError):
        acquire_services(db_path=future_db)


def test_cold_acquire_services_runs_migrate_once_and_preserves_store_too_new(
    tmp_path, monkeypatch
):
    from smart_autosorter import config as config_mod
    from smart_autosorter.core import cache as cache_mod
    from smart_autosorter.core import db as db_mod
    from smart_autosorter.core import history as history_mod
    from smart_autosorter.core import migrations as migrations_mod
    from smart_autosorter.core import store as store_mod
    from smart_autosorter.core.db import Database
    from smart_autosorter.core.db_conn import get_db_connection
    from smart_autosorter.core.db_worker import DBWorker
    from smart_autosorter.core.migrations import StoreTooNewError
    from smart_autosorter.core.store import STORE_MIGRATIONS, open_store

    calls = 0
    real_migrate = migrations_mod.migrate

    def counting_migrate(*args, **kwargs):
        nonlocal calls
        calls += 1
        return real_migrate(*args, **kwargs)

    for mod in (migrations_mod, store_mod, db_mod, cache_mod, history_mod):
        monkeypatch.setattr(mod, "migrate", counting_migrate)

    app_dir = tmp_path / "app"
    monkeypatch.setattr(config_mod, "get_app_dir", lambda: app_dir)
    with acquire_services() as lease:
        store_path = lease.store.path
    assert calls == 1

    calls = 0
    with acquire_services(db_path=tmp_path / "custom" / "custom.db"):
        pass
    assert calls == 1

    # Outside acquire_services, _migration_scope is inactive and StoreTooNewError still fires.
    conn = get_db_connection(str(store_path))
    with conn:
        conn.execute(f"PRAGMA user_version = {STORE_MIGRATIONS[-1].version + 1}")
    with pytest.raises(StoreTooNewError):
        open_store(app_dir, legacy_session_root=tmp_path / "none")
    worker = DBWorker()
    try:
        with pytest.raises(StoreTooNewError):
            Database(store_path, worker, migrations=STORE_MIGRATIONS)
    finally:
        worker.stop(stop_embeddings=False)


def test_concurrent_acquire_services_for_unrelated_dbs_do_not_block(
    tmp_path, monkeypatch
):
    dir_a = tmp_path / "a"
    dir_b = tmp_path / "b"
    dir_a.mkdir()
    dir_b.mkdir()
    store_a = Store(dir_a, dir_a / "sortify.db")
    store_b = Store(dir_b, dir_b / "sortify.db")

    entered_a = threading.Event()
    release_a = threading.Event()
    real_database = Store.database

    def slow_database(self, worker):
        if self.path == store_a.path.resolve():
            entered_a.set()
            assert release_a.wait(timeout=10)
        return real_database(self, worker)

    monkeypatch.setattr(Store, "database", slow_database)

    with ThreadPoolExecutor(max_workers=1) as pool:
        future_a = pool.submit(acquire_services, store_a)
        assert entered_a.wait(timeout=10)

        # Unrelated DB must acquire without waiting for store_a's build to finish.
        with acquire_services(store_b) as lease_b:
            assert lease_b.worker.execute_write(lambda: "ok") == "ok"
            assert not future_a.done()

        release_a.set()
        with future_a.result(timeout=10) as lease_a:
            assert lease_a.worker.thread.is_alive()


def test_base_exception_during_init_unblocks_waiters_and_cleans_initializing(
    tmp_path, monkeypatch
):
    from smart_autosorter.core import services
    from smart_autosorter.core.db_worker import DBWorker

    store = Store(tmp_path, tmp_path / "sortify.db")
    entered_first = threading.Event()
    waiter_started = threading.Event()
    real_execute_write = DBWorker.execute_write
    attempts = 0

    class _SyntheticBaseError(BaseException):
        pass

    def flaky_execute_write(self, func, *args, **kwargs):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            entered_first.set()
            assert waiter_started.wait(timeout=10)
            raise _SyntheticBaseError("simulated abort")
        return real_execute_write(self, func, *args, **kwargs)

    monkeypatch.setattr(DBWorker, "execute_write", flaky_execute_write)

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(acquire_services, store)
        assert entered_first.wait(timeout=10)

        second = pool.submit(acquire_services, store)
        waiter_started.set()

        with pytest.raises(_SyntheticBaseError, match="simulated abort"):
            first.result(timeout=10)

        with second.result(timeout=10) as lease:
            assert lease.worker.thread.is_alive()

    assert not services._initializing
