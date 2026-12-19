"""Dynamic plugin registry managing domain extension package loading and lifecycle hooks."""

import importlib
import logging
import sys
import threading
from collections.abc import Callable
from typing import Any

logger = logging.getLogger(__name__)


ALLOWED_PLUGIN_PREFIXES: tuple[str, ...] = ("app.plugins.", "sortify_plugin_")


class _LazyPluginFactory:
    """Internal wrapper marking a callable as a lazy plugin object factory.

    Distinguishes deferred loaders from concrete classes or instances
    registered directly by plugins.
    """

    __slots__ = ("_factory",)

    def __init__(self, factory: Callable[[], Any]) -> None:
        """Initialize the lazy factory wrapper with a zero-argument loader."""
        self._factory = factory

    def resolve(self) -> Any:
        """Invoke the underlying factory callable and return the resolved object."""
        return self._factory()


def _get_plugin_candidates(plugin_name_or_module: str) -> list[str]:
    """Resolve candidate module import paths for a plugin in order of priority.

    Evaluates scoped namespaces (app.plugins.<name>) before raw paths, and enforces
    prefix guards to prevent loading unauthorized or standard library modules.
    """
    raw_name = plugin_name_or_module.strip()
    if not raw_name:
        return []

    raw_candidates: list[str] = []

    if raw_name.startswith("app.plugins."):
        raw_candidates.append(raw_name)
        if not raw_name.endswith(".plugin"):
            raw_candidates.append(f"{raw_name}.plugin")
    elif raw_name.startswith("sortify_plugin_"):
        raw_candidates.append(f"app.plugins.{raw_name}")
        if not raw_name.endswith(".plugin"):
            raw_candidates.append(f"app.plugins.{raw_name}.plugin")
        raw_candidates.append(raw_name)
        if not raw_name.endswith(".plugin"):
            raw_candidates.append(f"{raw_name}.plugin")
    else:
        raw_candidates.append(f"app.plugins.{raw_name}")
        if not raw_name.endswith(".plugin"):
            raw_candidates.append(f"app.plugins.{raw_name}.plugin")

    valid_candidates: list[str] = []
    for cand in raw_candidates:
        if cand.startswith(ALLOWED_PLUGIN_PREFIXES) and cand not in valid_candidates:
            valid_candidates.append(cand)

    return valid_candidates


class PluginRegistry:
    """Registry for discovering, registering, and triggering dynamic extension plugin hooks."""

    _instance: "PluginRegistry | None" = None
    _lock = threading.Lock()

    def __init__(self):
        self._quarantine_scan_hooks: list[Callable] = []
        self._clustering_strategies: dict[str, Any] = {}
        self._tui_strategy_options: list[tuple[str, str]] = []
        self._tui_views: dict[str, Any] = {}
        self._tui_switches: list[dict[str, Any]] = []
        self._loaded_plugins: set[str] = set()
        self._resolve_lock = threading.RLock()

    @classmethod
    def get_instance(cls) -> "PluginRegistry":
        """Retrieve thread-safe singleton instance of PluginRegistry."""
        if cls._instance is None:
            with cls._lock:
                if cls._instance is None:
                    cls._instance = cls()
        return cls._instance

    @classmethod
    def reset_instance(cls) -> None:
        """Reset singleton instance (primarily for testing and context isolation)."""
        with cls._lock:
            cls._instance = cls()

    # --- Lifecycle Hook Registration ---

    def register_quarantine_scan_hook(self, hook_fn: Callable) -> None:
        """Register a callback hook for quarantine scan lifecycle event."""
        if callable(hook_fn) and hook_fn not in self._quarantine_scan_hooks:
            self._quarantine_scan_hooks.append(hook_fn)

    def has_quarantine_scan_hooks(self) -> bool:
        """Return True when at least one quarantine scan hook is registered."""
        return bool(self._quarantine_scan_hooks)

    def trigger_quarantine_scan(
        self, orig_rel_path: str, extracted_text: str, base_dir: str
    ) -> None:
        """Execute all registered quarantine scan hooks with error isolation."""
        for hook in list(self._quarantine_scan_hooks):
            try:
                hook(orig_rel_path, extracted_text, base_dir)
            except Exception as e:
                logger.warning(
                    f"Plugin quarantine scan hook '{getattr(hook, '__name__', str(hook))}' failed: {e}",
                    exc_info=True,
                )

    def _resolve_lazy_entry(
        self, store: dict[str, Any], key: str, kind: str
    ) -> Any | None:
        """Resolve and cache a lazy factory entry thread-safely without caching failures."""
        entry = store.get(key)
        if not isinstance(entry, _LazyPluginFactory):
            return entry
        with self._resolve_lock:
            entry = store.get(key)
            if not isinstance(entry, _LazyPluginFactory):
                return entry
            try:
                resolved = entry.resolve()
            except Exception as e:
                logger.error(
                    f"Failed resolving lazy {kind} '{key}': {e}",
                    exc_info=True,
                )
                return None
            store[key] = resolved
            return resolved

    def register_clustering_strategy(self, name: str, strategy: Any) -> None:
        """Register a clustering strategy supplied by a plugin."""
        self._clustering_strategies[name] = strategy
        if isinstance(strategy, _LazyPluginFactory):
            return
        analyzer_mod = sys.modules.get("app.core.analyzer_strategies")
        if analyzer_mod is None:
            return
        try:
            clustering_registry = getattr(analyzer_mod, "clustering_registry", None)
            if clustering_registry is not None:
                clustering_registry.register(name, strategy)
        except Exception as e:
            logger.debug(
                f"Note: Could not automatically register strategy into ClusteringRegistry: {e}",
                exc_info=True,
            )

    def get_clustering_strategy(self, name: str) -> Any | None:
        """Retrieve a plugin-supplied clustering strategy by name."""
        if name not in self._clustering_strategies and name.startswith("clinical"):
            with self._resolve_lock:
                if name not in self._clustering_strategies:
                    self.load_plugin("clinical_compliance")
        return self._resolve_lazy_entry(
            self._clustering_strategies, name, "clustering strategy"
        )

    def register_tui_strategy_options(self, options: list[tuple[str, str]]) -> None:
        """Register dropdown strategy options for TUI Settings modal."""
        for opt in options:
            if opt not in self._tui_strategy_options:
                self._tui_strategy_options.append(opt)

    def get_tui_strategy_options(self) -> list[tuple[str, str]]:
        """Retrieve all plugin-registered TUI strategy options."""
        return list(self._tui_strategy_options)

    def register_tui_view(self, view_name: str, view_component: Any) -> None:
        """Register a TUI modal or screen component class."""
        self._tui_views[view_name] = view_component

    def get_tui_view(self, view_name: str) -> Any | None:
        """Retrieve registered TUI view component by name."""
        return self._resolve_lazy_entry(self._tui_views, view_name, "TUI view")

    def register_tui_switch(self, switch_config: dict[str, Any]) -> None:
        """Register a settings switch configuration for TUI Settings modal."""
        if switch_config not in self._tui_switches:
            self._tui_switches.append(switch_config)

    def get_tui_switches(self) -> list[dict[str, Any]]:
        """Retrieve all plugin-registered TUI setting switches."""
        return list(self._tui_switches)

    # --- Plugin Discovery & Loading ---

    def load_plugin(self, plugin_name_or_module: str) -> bool:
        """Load a single plugin by module path or name.

        Fails gracefully with descriptive logs if plugin module is missing or fails initialization.
        """
        if not plugin_name_or_module or not isinstance(plugin_name_or_module, str):
            logger.warning("Invalid or empty plugin identifier supplied.")
            return False

        if plugin_name_or_module in self._loaded_plugins:
            return True

        module_candidates = _get_plugin_candidates(plugin_name_or_module)
        if not module_candidates:
            logger.warning(
                f"Could not load plugin '{plugin_name_or_module}': forbidden or invalid plugin module path."
            )
            return False

        mod = None
        loaded_mod_name = None
        for cand in module_candidates:
            try:
                mod = importlib.import_module(cand)
                loaded_mod_name = cand
                break
            except ModuleNotFoundError:
                continue
            except Exception as e:
                logger.error(
                    f"Failed loading plugin candidate module '{cand}': {e}",
                    exc_info=True,
                )
                return False

        if mod is None:
            logger.warning(
                f"Could not load plugin '{plugin_name_or_module}': plugin files not found."
            )
            return False

        register_fn = getattr(mod, "register_plugin", None)
        if callable(register_fn):
            try:
                register_fn(self)
                self._loaded_plugins.add(plugin_name_or_module)
                if loaded_mod_name:
                    self._loaded_plugins.add(loaded_mod_name)
                logger.info(
                    f"Successfully registered plugin '{plugin_name_or_module}'."
                )
                return True
            except Exception as e:
                logger.error(
                    f"Error executing register_plugin() for plugin '{plugin_name_or_module}': {e}",
                    exc_info=True,
                )
                return False

        logger.warning(
            f"Plugin module '{loaded_mod_name}' does not export 'register_plugin(registry)' function."
        )
        return False

    def load_plugins_from_settings(self, settings: Any = None) -> None:
        """Discover and load plugins according to settings or active strategy configuration."""
        if settings is not None:
            plugin_list = getattr(settings, "PLUGINS", None) or []
            if isinstance(plugin_list, (list, tuple, set)):
                for p in plugin_list:
                    if p:
                        self.load_plugin(str(p))

            strat = getattr(settings, "SORTING_STRATEGY", "") or ""
            clin_renaming = bool(getattr(settings, "CLINICAL_SMART_RENAMING", False))
            if strat.startswith("clinical") or clin_renaming:
                self.load_plugin("clinical_compliance")

        # Ensure default clinical_compliance plugin is loaded if present
        self.load_plugin("clinical_compliance")
