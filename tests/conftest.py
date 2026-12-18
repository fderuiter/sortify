import os
import sys
import tempfile
from collections.abc import Iterator
from pathlib import Path
from typing import TYPE_CHECKING, Any
from unittest.mock import patch

import keyring
import pytest
from keyring.backend import KeyringBackend

from app.core.db_conn import _connection_cache, clear_connection_cache

if TYPE_CHECKING:
    from app.core.cache import CacheManager
    from app.core.db import Database
    from app.core.db_worker import DBWorker
    from app.core.history import HistoryManager

os.environ.setdefault("PYTHON_KEYRING_BACKEND", "keyring.backends.fail.Keyring")

# Clear pre-loaded standard database modules to prevent library collision
for mod_name in list(sys.modules.keys()):
    if mod_name in (
        "sqlcipher3",
        "_sqlite3",
        "sqlite3",
        "pysqlcipher3",
    ) or mod_name.startswith(("sqlcipher3.", "sqlite3.", "pysqlcipher3.")):
        sys.modules.pop(mod_name, None)


class MemoryKeyring(KeyringBackend):
    priority = 1

    def __init__(self):
        self.passwords = {}

    def get_password(self, service, username):
        return self.passwords.get(service, {}).get(username)

    def set_password(self, service, username, password):
        self.passwords.setdefault(service, {})[username] = password

    def delete_password(self, service, username):
        if service in self.passwords and username in self.passwords[service]:
            del self.passwords[service][username]

    def clear(self) -> None:
        """Clear all stored in-memory credentials."""
        self.passwords.clear()


# Reuse an already-installed MemoryKeyring when tests/conftest.py is imported a
# second time under a different module name (e.g. ``from tests.conftest import ...``)
# so the autouse reset_shared_registry fixture and keyring.get_keyring() always
# point to the same backend instance.
_existing_keyring = getattr(keyring.core, "_keyring_backend", None)
if (
    _existing_keyring is not None
    and type(_existing_keyring).__name__ == "MemoryKeyring"
    and callable(getattr(_existing_keyring, "clear", None))
):
    _memory_keyring: Any = _existing_keyring
else:
    _memory_keyring = MemoryKeyring()
    keyring.set_keyring(_memory_keyring)


@pytest.fixture(autouse=True)
def sync_db_worker(request):
    """Ensure all database writes happen synchronously during tests to prevent race conditions on Windows.

    Mark a test ``real_db_worker`` to run it against the real asynchronous write queue.
    """
    from app.core.db_worker import DBWorker

    if request.node.get_closest_marker("real_db_worker"):
        yield
        return

    def sync_execute(self, func, *args, **kwargs):
        import threading

        if threading.current_thread() is getattr(self, "thread", None):
            return func(*args, **kwargs)
        return self.execute_write(func, *args, **kwargs)

    with patch.object(DBWorker, "execute_write_async", sync_execute):
        yield


@pytest.fixture
def session_db(tmp_path: Path) -> Iterator["Database"]:
    """A real Database on a unified Store, so quarantine staging hits real tables."""
    from app.core.db_worker import DBWorker
    from app.core.store import open_store

    worker = DBWorker()

    def _build():
        store = open_store(
            tmp_path / "session_store", legacy_session_root=tmp_path / "none"
        )
        return store.database(worker)

    try:
        yield worker.execute_write(_build)
    finally:
        worker.stop(stop_embeddings=False)


@pytest.fixture(autouse=True)
def inline_clustering(request, monkeypatch):
    """Cluster in-process so tests can patch and inspect strategy state.

    Mark a test ``subprocess_clustering`` to run the spawned child-process path.
    """
    if request.node.get_closest_marker("subprocess_clustering"):
        return
    from app.core.analyzer_strategies import RecursiveKMeansStrategy

    monkeypatch.setattr(RecursiveKMeansStrategy, "run_in_subprocess", False)


@pytest.fixture(autouse=True)
def suppress_abandoned_sessions(request, monkeypatch):
    """Suppress startup abandoned-session scanning so TUI tests do not pop recovery modals.

    Mark a test ``real_abandoned_sessions`` to run unmocked startup recovery discovery.
    """
    if request.node.get_closest_marker("real_abandoned_sessions"):
        return
    import app.core.session_catalog

    monkeypatch.setattr(
        app.core.session_catalog, "find_abandoned_sessions", lambda *a, **k: []
    )


def _reset_test_registries() -> None:
    """Reset PluginRegistry and SharedModelRegistry singletons for isolated tests."""
    from app.core.plugin_registry import PluginRegistry
    from app.core.shared_registry import SharedModelRegistry

    PluginRegistry.reset_instance()
    reg = getattr(SharedModelRegistry, "_instance", None)
    if reg is not None:
        try:
            reg.unload_all_models()
        except Exception:
            pass
        reg._cached_settings = None
    SharedModelRegistry._instance = None


@pytest.fixture
def isolated_app_dir(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[Path]:
    """Isolate AUTOSORTER_APP_DIR, keyring, config cache, and registries per test."""
    import app.config

    _reset_test_registries()
    reset_app_settings_observers()
    monkeypatch.setenv("AUTOSORTER_APP_DIR", str(tmp_path))
    monkeypatch.setenv("PYTHON_KEYRING_BACKEND", "keyring.backends.fail.Keyring")

    def _get_isolated_app_dir() -> Path:
        env_dir = os.environ.get("AUTOSORTER_APP_DIR")
        if env_dir:
            return Path(env_dir).resolve()
        return tmp_path

    monkeypatch.setattr(app.config, "get_app_dir", _get_isolated_app_dir)

    for key in list(os.environ.keys()):
        if key.startswith("AUTOSORTER_") and key != "AUTOSORTER_APP_DIR":
            monkeypatch.delenv(key, raising=False)

    if hasattr(app.config, "settings"):
        monkeypatch.delattr(app.config, "settings", raising=False)

    yield tmp_path

    _reset_test_registries()


@pytest.fixture
def isolated_tui_env(isolated_app_dir: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Isolate full TUI state: app dir, synchronous settings save, deterministic terminal colors, and steady cursor."""
    from textual.widgets import Input

    import app.config

    monkeypatch.setattr(
        app.config.AppSettings, "_trigger_save", lambda self: self._save()
    )
    monkeypatch.setenv("FORCE_COLOR", "1")
    monkeypatch.setenv("COLORTERM", "truecolor")
    monkeypatch.setenv("TERM", "xterm-256color")
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.setattr(Input, "cursor_blink", False)
    return isolated_app_dir


@pytest.fixture(autouse=True)
def embedding_test_defaults(monkeypatch):
    """Keep test processes/threads at normal priority and skip model checks on stand-in models."""
    from app.core import daemon, semantic_embeddings

    monkeypatch.setattr(daemon, "LOWER_PROCESS_PRIORITY", False)
    monkeypatch.setattr(semantic_embeddings, "LOWER_THREAD_PRIORITY", False)
    monkeypatch.setattr(
        semantic_embeddings.SemanticEmbeddingManager, "validate_on_init", False
    )


@pytest.fixture(autouse=True)
def cleanup_db_connections():
    """Ensure embedding workers are stopped after each test before registry teardown closes connections."""
    yield
    try:
        from app.core.semantic_embeddings import SemanticEmbeddingManager

        SemanticEmbeddingManager.stop_all()
    except Exception:
        pass


_CACHED_APP_SETTINGS_REFS: tuple[Any, Any] | None = None


def reset_app_settings_observers() -> None:
    """Reset class-level AppSettings observers while preserving core AI consent cleanup."""
    global _CACHED_APP_SETTINGS_REFS
    if _CACHED_APP_SETTINGS_REFS is None:
        from app.config import AppSettings, _on_ai_consent_changed_core

        _CACHED_APP_SETTINGS_REFS = (AppSettings, _on_ai_consent_changed_core)
    settings_cls, consent_cb = _CACHED_APP_SETTINGS_REFS

    with settings_cls._class_observer_lock:
        settings_cls._class_observers.clear()
    settings_cls.add_observer("AI_CONSENT_GRANTED", consent_cb)


@pytest.fixture(autouse=True)
def reset_shared_registry():
    """Reset singletons (SharedModelRegistry, SharedWorkerPool, DownloadManager) and AppSettings observers before and after each test to prevent test pollution."""
    import shutil

    from app.config import AppSettings, get_app_dir
    from app.core.downloader import _VERIFICATION_CACHE, DownloadManager
    from app.core.network_guard import _thread_local
    from app.core.shared_registry import SharedModelRegistry, SharedWorkerPool

    def _cleanup_test_app_dir(*, clear_cache: bool = True):
        AppSettings._cancel_all_file_timers()
        if DownloadManager._instance is not None:
            try:
                DownloadManager._instance.cancel_download()
                thread = DownloadManager._instance.current_thread
                if thread is not None and thread.is_alive():
                    thread.join(timeout=1.0)
            except Exception:
                pass
        _VERIFICATION_CACHE.clear()
        try:
            from app.core.semantic_embeddings import SemanticEmbeddingManager

            SemanticEmbeddingManager.stop_all()
        except Exception:
            pass
        # Some older UI tests do not close their AppSession. Drain managed
        # services before deleting their stores, just as other singletons reset.
        from app.core import services

        had_services = bool(services._services)
        for graph in list(services._services.values()):
            graph.worker.stop(stop_embeddings=False)
        services._services.clear()
        if clear_cache or had_services or _connection_cache:
            clear_connection_cache(only_current_and_inactive=False)
        try:
            app_dir = get_app_dir()
            for filename in (
                "settings.json",
                "sortify.db",
                "sortify.db-wal",
                "sortify.db-shm",
                "rollback_journal.json",
                "transaction_ledger.db",
                "transaction_ledger.db-wal",
                "transaction_ledger.db-shm",
            ):
                target = app_dir / filename
                if target.exists():
                    target.unlink()
            for dirname in ("sessions", "model"):
                sub_dir = app_dir / dirname
                if sub_dir.exists():
                    shutil.rmtree(sub_dir, ignore_errors=True)
        except Exception:
            pass

    def _cleanup_root_log_filters() -> None:
        import logging

        from app.log_filter import LogScrubbingFilter

        root_logger = logging.getLogger()
        for flt in list(root_logger.filters):
            if isinstance(flt, LogScrubbingFilter):
                root_logger.removeFilter(flt)
        for handler in list(root_logger.handlers):
            for flt in list(handler.filters):
                if isinstance(flt, LogScrubbingFilter):
                    handler.removeFilter(flt)

    def _reset_cli_parser_state() -> None:
        main_mod = sys.modules.get("app.main")
        if main_mod is not None:
            parser_cls = getattr(main_mod, "SortifyArgumentParser", None)
            if parser_cls is not None:
                parser_cls._active_cli_args = None

    def _reset_optional_registries() -> None:
        strategies_mod = sys.modules.get("app.core.analyzer_strategies")
        if strategies_mod is not None:
            registry = getattr(strategies_mod, "clustering_registry", None)
            if registry is not None:
                registry.reset()

        plugin_mod = sys.modules.get("app.core.plugin_registry")
        if plugin_mod is not None:
            plugin_cls = getattr(plugin_mod, "PluginRegistry", None)
            if plugin_cls is not None:
                plugin_cls.reset_instance()

        notif_mod = sys.modules.get("app.ui.notifications")
        if notif_mod is not None:
            notif_cls = getattr(notif_mod, "NotificationManager", None)
            if notif_cls is not None:
                notif_cls.reset_instance()

        advisory_mod = sys.modules.get("app.core.security_advisory")
        if advisory_mod is not None:
            advisory_cls = getattr(advisory_mod, "SecurityAdvisoryClient", None)
            if advisory_cls is not None:
                advisory_cls.reset_instance()

        worker_pool_mod = sys.modules.get("app.core.worker_pool")
        if worker_pool_mod is not None:
            guard_cls = getattr(worker_pool_mod, "AudioConcurrencyGuard", None)
            if guard_cls is not None:
                guard_cls.reset_instance()

        link_mod = sys.modules.get("app.core.link_manager")
        if link_mod is not None:
            link_cls = getattr(link_mod, "LinkManager", None)
            if link_cls is not None:
                link_cls.clear()

        ai_runtime_mod = sys.modules.get("app.ui.ai_runtime")
        if ai_runtime_mod is not None:
            reset_coordinator = getattr(
                ai_runtime_mod, "reset_model_inspection_coordinator", None
            )
            if callable(reset_coordinator):
                reset_coordinator()

        _memory_keyring.clear()
        active_keyring = getattr(keyring.core, "_keyring_backend", None)
        if active_keyring is not _memory_keyring:
            clear_fn = getattr(active_keyring, "clear", None)
            if callable(clear_fn):
                clear_fn()
            keyring.set_keyring(_memory_keyring)

    _cleanup_test_app_dir(clear_cache=False)
    _cleanup_root_log_filters()
    _reset_cli_parser_state()
    _reset_optional_registries()
    reset_app_settings_observers()
    DownloadManager.reset_instance()
    SharedModelRegistry._instance = None
    _thread_local.sandboxed = False
    _thread_local.reason = ""
    if SharedWorkerPool._instance is not None:
        try:
            SharedWorkerPool._instance.shutdown(wait=False)
        except Exception:
            pass
        SharedWorkerPool._instance = None
    yield
    _cleanup_test_app_dir(clear_cache=True)
    _cleanup_root_log_filters()
    _reset_cli_parser_state()
    _reset_optional_registries()
    reset_app_settings_observers()
    DownloadManager.reset_instance()
    SharedModelRegistry._instance = None
    _thread_local.sandboxed = False
    _thread_local.reason = ""
    if SharedWorkerPool._instance is not None:
        try:
            SharedWorkerPool._instance.shutdown(wait=False)
        except Exception:
            pass
        SharedWorkerPool._instance = None


@pytest.fixture(autouse=True)
def block_live_external_downloads(monkeypatch):
    """Prevent unmocked DownloadManager calls in unit tests from downloading remote model weights."""
    import urllib.request

    from app.core.downloader import DownloadError, DownloadManager

    orig_get_opener = DownloadManager.get_opener

    def _guarded_get_opener(self, proxy: str | None = None):
        opener = orig_get_opener(self, proxy)
        if type(opener) is urllib.request.OpenerDirector:

            def _blocked_open(fullurl, data=None, timeout=None):
                raise DownloadError("External model download blocked in unit tests")

            opener.open = _blocked_open
        return opener

    monkeypatch.setattr(DownloadManager, "get_opener", _guarded_get_opener)


@pytest.fixture(scope="session", autouse=True)
def isolate_test_environment(monkeypatch_session):
    from app.core.resilient_file_ops import resilient_rmtree

    temp_dir = tempfile.mkdtemp(prefix="test_autosorter_appdir_")
    monkeypatch_session.setenv("AUTOSORTER_APP_DIR", temp_dir)

    def mock_get_app_dir():
        app_dir = os.environ.get("AUTOSORTER_APP_DIR")
        if app_dir:
            return Path(app_dir).resolve()
        return Path(temp_dir).resolve()

    import app.config

    monkeypatch_session.setattr(app.config, "get_app_dir", mock_get_app_dir)

    yield

    resilient_rmtree(temp_dir, ignore_errors=True)


@pytest.fixture(autouse=True)
def isolate_user_home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("APPDATA", str(tmp_path))


@pytest.fixture(scope="session")
def monkeypatch_session():
    from _pytest.monkeypatch import MonkeyPatch

    mpatch = MonkeyPatch()
    yield mpatch
    mpatch.undo()


@pytest.fixture
def test_history_env(
    tmp_path: Path,
) -> Iterator[tuple[str, "Database", "CacheManager", "HistoryManager", "DBWorker"]]:
    """Consolidated test environment helper for history, database, and cache sharing one Store."""
    import os

    from app.core.db_worker import DBWorker
    from app.core.store import open_store

    base_dir = str(tmp_path / "test_base")
    os.makedirs(base_dir, exist_ok=True)

    db_worker = DBWorker()

    def _build():
        store = open_store(tmp_path / "store", legacy_session_root=tmp_path / "none")
        database = store.database(db_worker)
        cache_mgr = store.cache(db_worker)
        history_mgr = store.history(database, cache_mgr)
        return database, cache_mgr, history_mgr

    try:
        db, cache, history_manager = db_worker.execute_write(_build)
        yield base_dir, db, cache, history_manager, db_worker
    finally:
        db_worker.stop(stop_embeddings=False)


@pytest.fixture
def socket_mock(monkeypatch):
    """Replace the real socket connect calls behind the network guard with mocks.

    The guard's sandbox check still runs, so tests can assert both that blocked
    hosts raise and that allowed hosts reach the (mocked) real connect.
    """
    from unittest.mock import MagicMock

    from app.core import network_guard

    network_guard.install()
    mock_connect = MagicMock()
    mock_connect_ex = MagicMock()
    monkeypatch.setattr(network_guard, "_real_connect", mock_connect)
    monkeypatch.setattr(network_guard, "_real_connect_ex", mock_connect_ex)

    yield mock_connect, mock_connect_ex


def pytest_addoption(parser: pytest.Parser) -> None:
    """Register optional deterministic CI test-sharding CLI options."""
    group = parser.getgroup("sharding", "Deterministic group-aware test sharding")
    group.addoption(
        "--shard-index",
        action="store",
        type=int,
        default=None,
        help="1-based shard index to execute (requires --shard-count).",
    )
    group.addoption(
        "--shard-count",
        action="store",
        type=int,
        default=None,
        help="Total number of shards (requires --shard-index).",
    )
    group.addoption(
        "--shard-durations-file",
        action="store",
        type=str,
        default=None,
        help="Optional JSON file mapping sharding bucket keys to recorded durations in seconds.",
    )


@pytest.hookimpl(trylast=True)
def pytest_collection_modifyitems(
    config: pytest.Config,
    items: list[pytest.Item],
) -> None:
    """Filter collected items to the requested shard after mark/keyword filtering."""
    from tests._sharding import (
        load_shard_durations,
        select_shard_items,
        validate_shard_options,
    )

    raw_index = config.getoption("--shard-index")
    raw_count = config.getoption("--shard-count")
    try:
        validated = validate_shard_options(raw_index, raw_count)
    except ValueError as exc:
        raise pytest.UsageError(str(exc)) from exc

    if validated is None:
        return

    durations_file = config.getoption("--shard-durations-file")
    bucket_durations = None
    if durations_file:
        try:
            bucket_durations = load_shard_durations(durations_file)
        except (OSError, ValueError) as exc:
            raise pytest.UsageError(
                f"Failed to load --shard-durations-file {durations_file!r}: {exc}"
            ) from exc

    shard_index, shard_count = validated
    selected, deselected = select_shard_items(
        items,
        shard_index,
        shard_count,
        bucket_durations=bucket_durations,
    )
    if deselected:
        config.hook.pytest_deselected(items=deselected)
    items[:] = selected


def _scrub_failure_text(text: str) -> str:
    """Scrub secret patterns from failure tracebacks before persisting or logging."""
    try:
        from app.core.text_utils import sanitize_secret_patterns

        return sanitize_secret_patterns(text, replacement="[REDACTED]")
    except Exception:
        return text


def pytest_runtest_logreport(report):
    """Intercept pytest failures across all phases and output them as GitHub Actions error annotations to capture raw tracebacks."""
    if report.failed:
        import sys

        tb = _scrub_failure_text(str(report.longrepr))
        safe_nodeid = _scrub_failure_text(str(report.nodeid))
        message = f"Test Failed ({report.when}): {safe_nodeid}\n\n{tb}"

        # Write to pytest_failures.txt
        try:
            with open("pytest_failures.txt", "a", encoding="utf-8") as f:
                f.write(f"=== [{report.when}] {safe_nodeid} ===\n{tb}\n\n")
        except Exception:
            pass

        # Write to uncaptured stdout to bypass pytest buffering.
        # GitHub Actions truncates annotation messages at ~4 KB; when a long
        # traceback exceeds that budget, keep the tail so the failing line and
        # AssertionError summary remain visible.
        try:
            max_annotation_chars = 3600
            header = f"Test Failed ({report.when}): {safe_nodeid}\n\n"
            if len(header) + len(tb) > max_annotation_chars:
                ellipsis_prefix = "...[truncated]...\n"
                tail_budget = max(
                    256, max_annotation_chars - len(header) - len(ellipsis_prefix)
                )
                annotation_message = f"{header}{ellipsis_prefix}{tb[-tail_budget:]}"
            else:
                annotation_message = message
            message_escaped = annotation_message.replace("\r", "").replace("\n", "%0A")
            out_line = f"\n::error:: {message_escaped}\n"
            enc = getattr(sys.__stdout__, "encoding", None) or "utf-8"
            safe_line = out_line.encode(enc, errors="replace").decode(
                enc, errors="replace"
            )
            sys.__stdout__.write(safe_line)
            sys.__stdout__.flush()
        except Exception:
            pass


async def settle_tui(
    app: Any,
    pilot: Any,
    *,
    delay: float | None = None,
    passes: int = 2,
) -> None:
    """Await Textual background workers and flush queued UI and call_after_refresh callbacks."""
    await pilot.pause(delay)
    for _ in range(max(1, passes)):
        workers = getattr(app, "workers", None)
        if workers is not None:
            await workers.wait_for_complete()
        await pilot.pause()
