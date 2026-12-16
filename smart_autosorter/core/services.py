"""Managed app-store services with one writer owner per process and store path.

Consumers hold a lease, not ownership of the shared worker. The final lease
drains and stops that worker without stopping process-wide models or pools.
"""

import os
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from smart_autosorter.core.db_worker import DBWorker
from smart_autosorter.core.migrations import _migration_scope
from smart_autosorter.core.store import STORE_FILENAME, Store, open_store

_condition = threading.Condition(threading.RLock())


@dataclass
class _Services:
    store: Store
    worker: DBWorker
    db: Any
    cache: Any
    history: Any
    users: int = 0
    closing: bool = False


_services: dict[str, _Services] = {}
_initializing: set[str] = set()


class ServiceLease:
    """A context-managed claim on store services; close is idempotent."""

    def __init__(self, key: str, services: _Services):
        self._key = key
        self._services = services
        self._closed = False

    @property
    def store(self) -> Store:
        """Return the canonical store owned by this lease."""
        return self._services.store

    @property
    def worker(self) -> DBWorker:
        """Return the shared writer; consumers must not stop it directly."""
        return self._services.worker

    @property
    def db(self) -> Any:
        """Return the managed document database."""
        return self._services.db

    @property
    def cache(self) -> Any:
        """Return the managed directory cache."""
        return self._services.cache

    @property
    def history(self) -> Any:
        """Return the managed history manager."""
        return self._services.history

    def __enter__(self):
        """Enter an active lease."""
        if self._closed:
            raise RuntimeError("Store service lease is closed")
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        """Release services even when a command raises or exits."""
        self.close()

    def close(self) -> None:
        """Release this claim and drain the writer after the final consumer."""
        with _condition:
            if self._closed:
                return
            graph = self._services
            if graph.users == 1 and threading.current_thread() is graph.worker.thread:
                raise RuntimeError(
                    "The final store lease must close outside its writer"
                )
            self._closed = True
            graph.users -= 1
            if graph.users:
                return
            graph.closing = True
            _condition.notify_all()
        # Do not hold the registry lock while waiting for queued work. New
        # consumers wait for this path's old writer to finish before opening it.
        try:
            graph.worker.stop(stop_embeddings=False)
        finally:
            with _condition:
                del _services[self._key]
                _condition.notify_all()


def acquire_services(
    store: Store | None = None, *, db_path: str | Path | None = None
) -> ServiceLease:
    """Acquire services for the app store or an explicit standalone database.

    An explicit db_path preserves the quarantine CLI's custom-database option.
    Store initialization and manager construction run on the managed writer.
    """
    if store is not None and db_path is not None:
        raise ValueError("Pass a store or a custom database path, not both")
    if store is None and db_path is None:
        from smart_autosorter.config import get_app_dir

        path = get_app_dir() / STORE_FILENAME
    elif db_path is not None:
        path = Path(db_path)
    else:
        assert store is not None
        path = store.path
    path = Path(os.path.normcase(str(Path(path).expanduser().resolve())))
    key = str(path)
    with _condition:
        while key in _initializing or (key in _services and _services[key].closing):
            _condition.wait()
        graph = _services.get(key)
        if graph is not None:
            if db_path is None and graph.history is None:
                raise ValueError("This database is already open as a standalone store")
            graph.users += 1
            return ServiceLease(key, graph)
        _initializing.add(key)

    worker: DBWorker | None = None
    try:
        worker = DBWorker()
        active_worker = worker

        def build() -> _Services:
            with _migration_scope():
                if db_path is not None:
                    from smart_autosorter.core.cache import CacheManager
                    from smart_autosorter.core.db import MAIN_DB_MIGRATIONS, Database
                    from smart_autosorter.core.db_conn import get_db_connection
                    from smart_autosorter.core.history import HistoryManager
                    from smart_autosorter.core.ledger import (
                        _create_key_audit_ledger_schema,
                    )
                    from smart_autosorter.core.migrations import schema_version
                    from smart_autosorter.core.moves import (
                        migrate_moves_exported_to_trash,
                    )
                    from smart_autosorter.core.store import (
                        STORE_MIGRATIONS,
                        _store_initial,
                    )

                    path.parent.mkdir(parents=True, exist_ok=True)
                    conn = get_db_connection(str(path))
                    current_ver = schema_version(conn)
                    custom_store = Store(path.parent, path)
                    if (
                        STORE_MIGRATIONS[-1].version
                        < current_ver
                        <= MAIN_DB_MIGRATIONS[-1].version
                    ):
                        with conn:
                            _store_initial(conn)
                            migrate_moves_exported_to_trash(conn)
                            _create_key_audit_ledger_schema(conn)
                        db = Database(
                            path, active_worker, migrations=MAIN_DB_MIGRATIONS
                        )
                        cache = CacheManager(
                            str(path), active_worker, migrations=MAIN_DB_MIGRATIONS
                        )
                        history = HistoryManager(
                            db,
                            cache,
                            db_path=str(path),
                            migrations=MAIN_DB_MIGRATIONS,
                        )
                        return _Services(
                            custom_store, active_worker, db, cache, history
                        )
                    with conn:
                        _store_initial(conn)
                    db = custom_store.database(active_worker)
                    cache = custom_store.cache(active_worker)
                    return _Services(
                        custom_store,
                        active_worker,
                        db,
                        cache,
                        custom_store.history(db, cache),
                    )
                canonical = store or open_store(path.parent)
                if canonical.path != path:
                    canonical = Store(canonical.app_dir, path)
                db = canonical.database(active_worker)
                cache = canonical.cache(active_worker)
                return _Services(
                    canonical,
                    active_worker,
                    db,
                    cache,
                    canonical.history(db, cache),
                )

        graph = active_worker.execute_write(build)
    except BaseException:
        try:
            if worker is not None:
                worker.stop(stop_embeddings=False)
        finally:
            with _condition:
                _initializing.discard(key)
                _condition.notify_all()
        raise

    with _condition:
        _services[key] = graph
        graph.users += 1
        _initializing.discard(key)
        _condition.notify_all()
        return ServiceLease(key, graph)
