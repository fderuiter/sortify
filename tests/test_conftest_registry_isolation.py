"""Tests for centralized global registry resets in tests/conftest.py and TreeViewMixin isolation."""

from typing import Any
from unittest.mock import MagicMock

import keyring

from smart_autosorter.core.analyzer_strategies import (
    ClusteringRegistry,
    clustering_registry,
)
from smart_autosorter.core.link_manager import LinkManager
from smart_autosorter.core.plugin_registry import PluginRegistry
from smart_autosorter.core.security_advisory import (
    SecurityAdvisoryClient,
    SecurityAdvisoryResult,
)
from smart_autosorter.core.worker_pool import AudioConcurrencyGuard
from smart_autosorter.ui.mixins.tree_view import TreeViewMixin
from smart_autosorter.ui.notifications import NotificationManager, NotificationMode


def test_memory_keyring_clear_removes_passwords() -> None:
    """MemoryKeyring.clear() removes all stored credentials."""
    kr: Any = type(keyring.get_keyring())()
    kr.set_password("svc", "user", "secret")
    assert kr.get_password("svc", "user") == "secret"

    kr.clear()
    assert kr.passwords == {}
    assert kr.get_password("svc", "user") is None


def test_clustering_registry_reset_clears_strategies() -> None:
    """ClusteringRegistry.reset() clears all registered and cached strategies."""
    registry = ClusteringRegistry()
    dummy = MagicMock()
    registry.register("custom", dummy)
    assert registry.get_strategy("custom") is dummy

    registry.reset()
    assert registry._strategies == {}
    assert registry.get_strategy("custom") is None


def test_tree_view_mixin_expansion_memory_is_isolated_per_instance() -> None:
    """TreeViewMixin subclasses without AutoSorterTUI.__init__ receive isolated expansion dicts."""

    class _DummyTreeHost(TreeViewMixin):
        def __init__(self) -> None:
            self.plan = {"FolderA": {"a.txt": {"__type__": "file"}}}

        def query(self, *args, **kwargs):
            return []

    assert TreeViewMixin._tree_expansion_memory is None

    host_a: Any = _DummyTreeHost()
    host_b: Any = _DummyTreeHost()

    assert host_a._tree_expansion_memory is None
    assert host_b._tree_expansion_memory is None

    host_a._set_all_folders_expanded(True)
    assert host_a._tree_expansion_memory == {"FolderA": True}
    assert host_b._tree_expansion_memory is None
    assert TreeViewMixin._tree_expansion_memory is None

    host_b._set_all_folders_expanded(False)
    assert host_b._tree_expansion_memory == {"FolderA": False}
    assert host_a._tree_expansion_memory == {"FolderA": True}
    assert host_a._tree_expansion_memory is not host_b._tree_expansion_memory


def _assert_all_seven_globals_clean_and_mutate(tag: str) -> None:
    """Verify all seven process-wide globals start clean, then mutate each one."""
    # 1. clustering_registry
    assert clustering_registry._strategies == {}
    clustering_registry.register(f"custom_{tag}", MagicMock())

    # 2. PluginRegistry
    plugin_reg = PluginRegistry.get_instance()
    assert plugin_reg._quarantine_scan_hooks == []
    plugin_reg.register_quarantine_scan_hook(lambda *a, **k: None)

    # 3. NotificationManager
    notif_mgr = NotificationManager.get_instance()
    assert notif_mgr.get_mode() == NotificationMode.AUTO
    assert notif_mgr._custom_handlers == []
    notif_mgr.set_mode(NotificationMode.CLI)
    notif_mgr.register_handler(lambda evt: None)

    # 4. SecurityAdvisoryClient
    advisory = SecurityAdvisoryClient.get_instance()
    assert advisory.get_cached_advisory(f"repo/{tag}", None) is None
    assert advisory.get_cached_advisory("repo/shared", None) is None
    advisory.cache_advisory(
        "repo/shared",
        None,
        SecurityAdvisoryResult(has_advisory=True, details=f"leaked-{tag}"),
    )

    # 5. AudioConcurrencyGuard
    guard = AudioConcurrencyGuard.get_instance()
    assert guard.limit == 2
    AudioConcurrencyGuard.get_instance(limit=7)
    assert AudioConcurrencyGuard.get_instance().limit == 7

    # 6. LinkManager._registry
    assert len(LinkManager._registry) == 0
    LinkManager._registry[f"/tmp/link_{tag}"] = {"type": "symlink", "target": "t"}

    # 7. _memory_keyring
    assert keyring.get_password("sortify-isolation-test", "shared-user") is None
    keyring.set_password("sortify-isolation-test", "shared-user", f"secret-{tag}")


def test_importing_tests_conftest_preserves_canonical_memory_keyring() -> None:
    """Importing tests.conftest must not swap out the active MemoryKeyring cleared by fixtures."""
    active_before = keyring.get_keyring()

    import tests.conftest as tests_conftest_mod

    assert tests_conftest_mod._memory_keyring is active_before
    assert keyring.get_keyring() is active_before


def test_global_registry_isolation_alpha() -> None:
    """First sequential mutator verifies clean state before mutating all seven globals."""
    _assert_all_seven_globals_clean_and_mutate("alpha")


def test_global_registry_isolation_beta() -> None:
    """Second sequential mutator verifies no state leaked from alpha (and vice versa when reversed)."""
    _assert_all_seven_globals_clean_and_mutate("beta")
