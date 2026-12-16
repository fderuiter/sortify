"""Unit tests for PluginRegistry, dynamic plugin loading, and fallback isolation."""

import logging

import pytest

from smart_autosorter.config import AppSettings
from smart_autosorter.core.analyzer_strategies import clustering_registry
from smart_autosorter.core.plugin_registry import PluginRegistry


def test_plugin_registry_singleton():
    """Verify PluginRegistry behaves as a thread-safe singleton."""
    reg1 = PluginRegistry.get_instance()
    reg2 = PluginRegistry.get_instance()
    assert reg1 is reg2


def test_quarantine_scan_hook_registration_and_trigger():
    """Verify quarantine scan hooks execute and handle errors in isolation."""
    registry = PluginRegistry.get_instance()
    executed = []

    def mock_hook_1(orig_path, text, base_dir):
        executed.append("hook1")

    def failing_hook(orig_path, text, base_dir):
        raise RuntimeError("Simulated plugin crash")

    def mock_hook_2(orig_path, text, base_dir):
        executed.append("hook2")

    registry.register_quarantine_scan_hook(mock_hook_1)
    registry.register_quarantine_scan_hook(failing_hook)
    registry.register_quarantine_scan_hook(mock_hook_2)

    # Triggering should run hook1 and hook2 safely despite failing_hook throwing an exception
    registry.trigger_quarantine_scan("test.txt", "some text", "/tmp")

    assert executed == ["hook1", "hook2"]


def test_load_clinical_compliance_plugin():
    """Verify loading clinical compliance plugin registers strategies, hooks, and views."""
    registry = PluginRegistry.get_instance()
    success = registry.load_plugin("clinical_compliance")
    assert success is True

    # Check strategies registered in ClusteringRegistry
    strat_tmf = clustering_registry.get_strategy("clinical_tmf")
    assert strat_tmf is not None

    strat_isf = clustering_registry.get_strategy("clinical_isf")
    assert strat_isf is not None

    # Check TUI strategy options
    tui_options = registry.get_tui_strategy_options()
    assert ("Clinical TMF", "clinical_tmf") in tui_options
    assert ("Clinical ISF", "clinical_isf") in tui_options

    # Check TUI view
    view_cls = registry.get_tui_view("cro_forensic")
    assert view_cls is not None


def test_load_missing_plugin_graceful_fallback(caplog):
    """Verify loading a non-existent plugin logs a warning and fails gracefully without raising."""
    registry = PluginRegistry.get_instance()
    with caplog.at_level(logging.WARNING):
        success = registry.load_plugin("non_existent_plugin_xyz")
        assert success is False

    assert "Could not load plugin 'non_existent_plugin_xyz'" in caplog.text


def test_load_plugins_from_settings():
    """Verify load_plugins_from_settings loads plugins listed in settings."""
    settings = AppSettings()
    settings._settings_model.PLUGINS = ["clinical_compliance"]

    registry = PluginRegistry.get_instance()
    registry.load_plugins_from_settings(settings)

    assert registry.get_tui_view("cro_forensic") is not None


def test_default_isolation_when_no_plugin_active():
    """Verify default operation when no plugin is active has no clinical strategies or hooks."""
    registry = PluginRegistry.get_instance()
    assert len(registry.get_tui_strategy_options()) == 0
    assert registry.get_tui_view("cro_forensic") is None


def test_disallowed_stdlib_module_rejection_no_import(mocker, caplog):
    """Verify raw stdlib module names like os/sys/subprocess fail safely and NEVER invoke importlib.import_module on raw name."""
    import importlib

    registry = PluginRegistry.get_instance()
    spy_import = mocker.spy(importlib, "import_module")

    with caplog.at_level(logging.WARNING):
        for raw_mod in ["os", "sys", "subprocess", "math", "shutil"]:
            success = registry.load_plugin(raw_mod)
            assert success is False

    imported_args = [call.args[0] for call in spy_import.call_args_list]
    for forbidden in ["os", "sys", "subprocess", "math", "shutil"]:
        assert forbidden not in imported_args


def test_unprefixed_module_path_rejection(mocker, caplog):
    """Verify un-prefixed arbitrary module paths outside allowed prefixes are rejected without raw import."""
    import importlib

    registry = PluginRegistry.get_instance()
    spy_import = mocker.spy(importlib, "import_module")

    with caplog.at_level(logging.WARNING):
        success = registry.load_plugin("some_external_package.some_module")
        assert success is False

    imported_args = [call.args[0] for call in spy_import.call_args_list]
    assert "some_external_package.some_module" not in imported_args
    assert "smart_autosorter.plugins.some_external_package.some_module" in imported_args


def test_config_validation_rejects_disallowed_plugins():
    """Verify Settings model rejects raw stdlib or un-prefixed module paths in PLUGINS configuration."""
    from pydantic import ValidationError

    from smart_autosorter.config import Settings

    for bad_plugin in ["os", "sys", "subprocess", "some_external_pkg.mod"]:
        with pytest.raises(ValidationError):
            Settings(PLUGINS=[bad_plugin])


def test_valid_plugins_in_settings():
    """Verify Settings accepts valid plugin names and prefixed module paths."""
    from smart_autosorter.config import Settings

    s1 = Settings(PLUGINS=["clinical_compliance"])
    assert s1.PLUGINS == ["clinical_compliance"]

    s2 = Settings(PLUGINS=["smart_autosorter.plugins.clinical_compliance"])
    assert s2.PLUGINS == ["smart_autosorter.plugins.clinical_compliance"]

    s3 = Settings(PLUGINS=["sortify_plugin_external"])
    assert s3.PLUGINS == ["sortify_plugin_external"]


def test_app_settings_graceful_handling_of_invalid_plugins_config(tmp_path, caplog):
    """Verify AppSettings handling invalid plugin in settings file logs warning and resets to default PLUGINS."""
    settings_file = tmp_path / "settings.json"
    settings_file.write_text('{"PLUGINS": ["os"]}', encoding="utf-8")

    with caplog.at_level(logging.WARNING):
        app_settings = AppSettings(filepath=str(settings_file))
        assert app_settings.PLUGINS == []

    assert (
        "Invalid PLUGINS in config" in caplog.text
        or "Forbidden plugin module path" in caplog.text
    )


def test_load_plugins_from_settings_defers_heavy_clinical_imports():
    """Verify load_plugins_from_settings leaves heavy clinical/analyzer modules unloaded."""
    import json
    import subprocess
    import sys

    probe = """
import json
import sys
from smart_autosorter.core.plugin_registry import PluginRegistry

reg = PluginRegistry.get_instance()
reg.load_plugins_from_settings()

heavy_modules = [
    "smart_autosorter.core.analyzer",
    "smart_autosorter.core.analyzer_strategies",
    "smart_autosorter.plugins.clinical_compliance.clinical_strategy",
    "smart_autosorter.plugins.clinical_compliance.tui_views",
]
payload = {
    "loaded": {m: (m in sys.modules) for m in heavy_modules},
    "options": reg.get_tui_strategy_options(),
    "switches": [sw.get("key") for sw in reg.get_tui_switches()],
}
print(json.dumps(payload))
"""
    proc = subprocess.run(
        [sys.executable, "-c", probe],
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    )
    data = json.loads(proc.stdout)
    assert data["loaded"] == {
        "smart_autosorter.core.analyzer": False,
        "smart_autosorter.core.analyzer_strategies": False,
        "smart_autosorter.plugins.clinical_compliance.clinical_strategy": False,
        "smart_autosorter.plugins.clinical_compliance.tui_views": False,
    }
    assert ["Clinical TMF", "clinical_tmf"] in data["options"]
    assert ["Clinical ISF", "clinical_isf"] in data["options"]
    assert "CLINICAL_SMART_RENAMING" in data["switches"]


def test_lazy_clinical_strategies_and_view_resolve_and_cache_on_first_access():
    """Verify clinical strategies and CRO modal resolve lazily and cache on first access."""
    from smart_autosorter.core.plugin_registry import _LazyPluginFactory
    from smart_autosorter.plugins.clinical_compliance.clinical_strategy import (
        ClinicalTMFStrategy,
    )
    from smart_autosorter.plugins.clinical_compliance.tui_views import CROForensicModal

    clustering_registry.reset()
    registry = PluginRegistry.get_instance()
    assert registry.load_plugin("clinical_compliance") is True

    assert isinstance(
        registry._clustering_strategies["clinical_tmf"], _LazyPluginFactory
    )
    assert isinstance(
        registry._clustering_strategies["clinical_isf"], _LazyPluginFactory
    )
    assert isinstance(registry._tui_views["cro_forensic"], _LazyPluginFactory)

    tmf_first = clustering_registry.get_strategy("clinical_tmf")
    tmf_second = clustering_registry.get_strategy("clinical_tmf")
    assert isinstance(tmf_first, ClinicalTMFStrategy)
    assert tmf_first.mode == "tmf"
    assert tmf_first is tmf_second
    assert registry.get_clustering_strategy("clinical_tmf") is tmf_first

    isf_first = clustering_registry.get_strategy("clinical_isf")
    isf_second = clustering_registry.get_strategy("clinical_isf")
    assert isinstance(isf_first, ClinicalTMFStrategy)
    assert isf_first.mode == "isf"
    assert isf_first is isf_second
    assert registry.get_clustering_strategy("clinical_isf") is isf_first

    view_first = registry.get_tui_view("cro_forensic")
    view_second = registry.get_tui_view("cro_forensic")
    assert view_first is CROForensicModal
    assert view_first is view_second


def test_lazy_factory_thread_safe_single_instantiation():
    """Verify concurrent threads resolving a lazy factory instantiate it exactly once."""
    import threading
    import time

    from smart_autosorter.core.plugin_registry import _LazyPluginFactory

    registry = PluginRegistry.get_instance()
    strat_calls = 0
    view_calls = 0
    num_threads = 6
    barrier = threading.Barrier(num_threads)

    def make_strategy():
        nonlocal strat_calls
        strat_calls += 1
        time.sleep(0.02)
        return object()

    def make_view():
        nonlocal view_calls
        view_calls += 1
        time.sleep(0.02)
        return type("LazyModal", (), {})

    registry.register_clustering_strategy(
        "lazy_concurrent_strat", _LazyPluginFactory(make_strategy)
    )
    registry.register_tui_view("lazy_concurrent_view", _LazyPluginFactory(make_view))

    strat_results: list[object | None] = [None] * num_threads
    view_results: list[object | None] = [None] * num_threads

    def worker(idx: int) -> None:
        barrier.wait()
        strat_results[idx] = registry.get_clustering_strategy("lazy_concurrent_strat")
        view_results[idx] = registry.get_tui_view("lazy_concurrent_view")

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(num_threads)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)

    assert strat_calls == 1
    assert view_calls == 1
    assert all(r is strat_results[0] and r is not None for r in strat_results)
    assert all(r is view_results[0] and r is not None for r in view_results)


def test_lazy_factory_error_isolation_does_not_cache_broken_sentinel(caplog):
    """Verify a failing lazy factory logs an error, returns None, and does not cache a sentinel."""
    from smart_autosorter.core.plugin_registry import _LazyPluginFactory

    registry = PluginRegistry.get_instance()
    strat_attempts = 0
    view_attempts = 0
    resolved_strat = object()
    resolved_view = type("RecoveredModal", (), {})

    def flaky_strategy():
        nonlocal strat_attempts
        strat_attempts += 1
        if strat_attempts == 1:
            raise RuntimeError("transient strategy import failure")
        return resolved_strat

    def flaky_view():
        nonlocal view_attempts
        view_attempts += 1
        if view_attempts == 1:
            raise ImportError("transient modal import failure")
        return resolved_view

    registry.register_clustering_strategy(
        "flaky_strat", _LazyPluginFactory(flaky_strategy)
    )
    registry.register_tui_view("flaky_view", _LazyPluginFactory(flaky_view))

    with caplog.at_level(logging.ERROR):
        assert registry.get_clustering_strategy("flaky_strat") is None
        assert registry.get_tui_view("flaky_view") is None

    assert "Failed resolving lazy clustering strategy 'flaky_strat'" in caplog.text
    assert "Failed resolving lazy TUI view 'flaky_view'" in caplog.text

    # Because no broken sentinel was cached, a subsequent call retries and caches the result
    assert registry.get_clustering_strategy("flaky_strat") is resolved_strat
    assert registry.get_clustering_strategy("flaky_strat") is resolved_strat
    assert strat_attempts == 2

    assert registry.get_tui_view("flaky_view") is resolved_view
    assert registry.get_tui_view("flaky_view") is resolved_view
    assert view_attempts == 2


def test_concrete_registration_passthrough_without_invoking():
    """Verify concrete classes and callable instances are returned unchanged without calling them."""
    registry = PluginRegistry.get_instance()

    class ConcreteModal:
        def __init__(self):
            raise AssertionError("ConcreteModal must not be instantiated by registry")

    class CallableStrategy:
        def __call__(self):
            raise AssertionError("CallableStrategy must not be invoked as a factory")

    concrete_strategy = CallableStrategy()
    registry.register_tui_view("third_party_modal", ConcreteModal)
    registry.register_clustering_strategy("third_party_strat", concrete_strategy)

    assert registry.get_tui_view("third_party_modal") is ConcreteModal
    assert registry.get_clustering_strategy("third_party_strat") is concrete_strategy
