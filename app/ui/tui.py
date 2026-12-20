"""Textual full-screen terminal interface with interactive tree and modal dialogs."""

import asyncio
import contextlib
import copy
import importlib
import inspect
import logging
import os
import re
import sys
import threading
import time
from collections import defaultdict
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, ClassVar

from rich.cells import cell_len
from textual import events, on, work
from textual._context import active_message_pump
from textual.app import App, ComposeResult, ScreenStackError
from textual.containers import Horizontal, Vertical
from textual.css.query import NoMatches, QueryError
from textual.dom import NoScreen
from textual.screen import ModalScreen, Screen
from textual.strip import Strip
from textual.widgets import (
    Button,
    Footer,
    Header,
    Input,
    Log,
    ProgressBar,
    Select,
    Static,
    Tree,
)
from textual.widgets import Switch as Switch
from textual.widgets._footer import FooterKey
from textual.widgets.tree import TreeNode

from app.core.exceptions import SortifyBaseError
from app.ui.a11y import A11yMixin
from app.ui.a11y import A11yViolation as A11yViolation
from app.ui.a11y import inspect_tui_component as inspect_tui_component
from app.ui.command_registry import (
    build_palette_commands,
    build_tui_bindings,
    get_compact_binding_description,
)
from app.ui.heading import Heading
from app.ui.layout import ResponsiveLayoutMixin
from app.ui.mixins.pipeline import EXECUTE_NEEDS_SCAN_TOOLTIP, SortPipelineMixin
from app.ui.mixins.selection import SelectionActionsMixin
from app.ui.mixins.tree_view import TreeViewMixin
from app.ui.protocols import TUIHostProtocol as TUIHostProtocol
from app.ui.tree_search import (
    handle_search_and_tree_key,
    handoff_search_to_tree,
    schedule_tree_search_filter,
)
from app.ui.widgets.density_slider import DensitySlider as DensitySlider
from app.ui.widgets.labeled_switch import LabeledSwitch as LabeledSwitch
from app.ui.widgets.path_diff import (
    _diff_highlight_paths as _diff_highlight_paths,
)
from app.ui.widgets.path_diff import (
    format_folder_path_comparison as format_folder_path_comparison,
)
from app.ui.widgets.path_diff import (
    format_side_by_side_path_comparison as format_side_by_side_path_comparison,
)
from app.ui.widgets.vim_tree import VimTree

if TYPE_CHECKING:
    from app.ui.modals.command_palette import (
        CommandPaletteModal as CommandPaletteModal,
    )
    from app.ui.modals.command_palette import (
        PaletteCommand as PaletteCommand,
    )
    from app.ui.modals.drop_zone import (
        DropPlanConfirmModal as DropPlanConfirmModal,
    )
    from app.ui.modals.drop_zone import DropZoneModal as DropZoneModal
    from app.ui.modals.edit import (
        DirectorySelectModal as DirectorySelectModal,
    )
    from app.ui.modals.edit import (
        DuplicateReviewModal as DuplicateReviewModal,
    )
    from app.ui.modals.edit import (
        FilteredExecutionConfirmModal as FilteredExecutionConfirmModal,
    )
    from app.ui.modals.edit import (
        InteractiveCollisionResolverModal as InteractiveCollisionResolverModal,
    )
    from app.ui.modals.edit import (
        ManualPathFallbackModal as ManualPathFallbackModal,
    )
    from app.ui.modals.edit import NewFolderModal as NewFolderModal
    from app.ui.modals.edit import ReassignModal as ReassignModal
    from app.ui.modals.edit import RenameModal as RenameModal
    from app.ui.modals.edit import (
        UnsavedWorkspaceSwitchModal as UnsavedWorkspaceSwitchModal,
    )
    from app.ui.modals.help import (
        ShortcutCheatSheetModal as ShortcutCheatSheetModal,
    )
    from app.ui.modals.help import (
        TroubleshootingHelpModal as TroubleshootingHelpModal,
    )
    from app.ui.modals.models import ModelManagerModal as ModelManagerModal
    from app.ui.modals.profile import (
        ProfileSwitcherModal as ProfileSwitcherModal,
    )
    from app.ui.modals.quarantine import (
        QuarantineVaultModal as QuarantineVaultModal,
    )
    from app.ui.modals.reports import AuditReportModal as AuditReportModal
    from app.ui.modals.reports import ExportReportModal as ExportReportModal
    from app.ui.modals.reports import (
        ExtractionPreviewModal as ExtractionPreviewModal,
    )
    from app.ui.modals.rules import (
        ActiveRuleManagerModal as ActiveRuleManagerModal,
    )
    from app.ui.modals.rules import ExportRulesModal as ExportRulesModal
    from app.ui.modals.rules import RuleImportModal as RuleImportModal
    from app.ui.modals.rules import (
        TemplateGalleryModal as TemplateGalleryModal,
    )
    from app.ui.modals.session import HistoryModal as HistoryModal
    from app.ui.modals.session import (
        MultiSessionRecoveryModal as MultiSessionRecoveryModal,
    )
    from app.ui.modals.session import (
        RollbackConfirmModal as RollbackConfirmModal,
    )
    from app.ui.modals.session import (
        RollbackErrorModal as RollbackErrorModal,
    )
    from app.ui.modals.session import (
        SessionRecoveryModal as SessionRecoveryModal,
    )
    from app.ui.modals.settings import (
        ConsentRevocationModal as ConsentRevocationModal,
    )
    from app.ui.modals.settings import (
        ScrubArtifactsModal as ScrubArtifactsModal,
    )
    from app.ui.modals.settings import SettingsModal as SettingsModal
    from app.ui.modals.settings import (
        _get_model_cache_footprint_mb as _get_model_cache_footprint_mb,
    )
    from app.ui.modals.settings import (
        _get_vector_count as _get_vector_count,
    )
    from app.ui.modals.wizard import WizardModal as WizardModal

logger = logging.getLogger(__name__)

_UI_QUERY_ERRORS: tuple[type[Exception], ...] = (
    NoMatches,
    QueryError,
    ScreenStackError,
    NoScreen,
    LookupError,
    RuntimeError,
)

_LAZY_MODAL_EXPORTS: dict[str, str] = {
    "CommandPaletteModal": "app.ui.modals.command_palette",
    "PaletteCommand": "app.ui.modals.command_palette",
    "DropPlanConfirmModal": "app.ui.modals.drop_zone",
    "DropZoneModal": "app.ui.modals.drop_zone",
    "DirectorySelectModal": "app.ui.modals.edit",
    "DuplicateReviewModal": "app.ui.modals.edit",
    "FilteredExecutionConfirmModal": "app.ui.modals.edit",
    "InteractiveCollisionResolverModal": "app.ui.modals.edit",
    "ManualPathFallbackModal": "app.ui.modals.edit",
    "NewFolderModal": "app.ui.modals.edit",
    "ReassignModal": "app.ui.modals.edit",
    "RenameModal": "app.ui.modals.edit",
    "UnsavedWorkspaceSwitchModal": "app.ui.modals.edit",
    "ShortcutCheatSheetModal": "app.ui.modals.help",
    "TroubleshootingHelpModal": "app.ui.modals.help",
    "ModelManagerModal": "app.ui.modals.models",
    "ProfileSwitcherModal": "app.ui.modals.profile",
    "QuarantineVaultModal": "app.ui.modals.quarantine",
    "AuditReportModal": "app.ui.modals.reports",
    "ExportReportModal": "app.ui.modals.reports",
    "ExtractionPreviewModal": "app.ui.modals.reports",
    "ActiveRuleManagerModal": "app.ui.modals.rules",
    "ExportRulesModal": "app.ui.modals.rules",
    "RuleImportModal": "app.ui.modals.rules",
    "TemplateGalleryModal": "app.ui.modals.rules",
    "HistoryModal": "app.ui.modals.session",
    "MultiSessionRecoveryModal": "app.ui.modals.session",
    "RollbackConfirmModal": "app.ui.modals.session",
    "RollbackErrorModal": "app.ui.modals.session",
    "SessionRecoveryModal": "app.ui.modals.session",
    "ConsentRevocationModal": "app.ui.modals.settings",
    "ScrubArtifactsModal": "app.ui.modals.settings",
    "SettingsModal": "app.ui.modals.settings",
    "_get_model_cache_footprint_mb": "app.ui.modals.settings",
    "_get_vector_count": "app.ui.modals.settings",
    "WizardModal": "app.ui.modals.wizard",
}


def __getattr__(name: str) -> Any:
    """Lazily expose modal classes and helpers for backward-compatible imports."""
    module_name = _LAZY_MODAL_EXPORTS.get(name)
    if module_name is not None:
        return getattr(importlib.import_module(module_name), name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def _is_screen_instance(screen: Any, module_name: str, class_name: str) -> bool:
    """Return True when screen is an instance of module_name.class_name without importing it."""
    mod = sys.modules.get(module_name)
    if mod is None:
        return False
    cls = getattr(mod, class_name, None)
    return isinstance(cls, type) and isinstance(screen, cls)


def _middle_truncate_path(path: str, max_len: int) -> str:
    """Middle-truncate a directory path with '...' so both prefix and leaf remain readable."""
    if len(path) <= max_len:
        return path
    if max_len <= 3:
        return path[:max_len]
    keep = max_len - 3
    head = keep // 2
    tail = keep - head
    return f"{path[:head]}...{path[-tail:]}" if tail > 0 else f"{path[:head]}..."


class _StableFooter(Footer):
    """Footer that composes bindings synchronously and skips no-op async recomposes."""

    _NARROW_WIDTH_BREAKPOINT: ClassVar[int] = 100
    _COMPACT_PRIORITY_TIERS: ClassVar[tuple[frozenset[str], ...]] = (
        frozenset({"ctrl+q"}),
        frozenset({"ctrl+k", "ctrl+s", "ctrl+b", "ctrl+f", "question_mark"}),
        frozenset({"ctrl+e", "ctrl+z", "ctrl+u"}),
    )

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.set_reactive(Footer._bindings_ready, True)
        self._rendered_bindings_sig: tuple[Any, ...] | None = None
        self._recompose_pending: bool = False
        self._tracked_active_screen: Screen[Any] | None = None
        self._viewport_width: int | None = None

    @classmethod
    def _compact_priority_rank(cls, key: str) -> int:
        for idx, tier in enumerate(cls._COMPACT_PRIORITY_TIERS):
            if key in tier:
                return idx
        return len(cls._COMPACT_PRIORITY_TIERS)

    @staticmethod
    def _compact_item_width(key_display: str, description: str) -> int:
        # In Footer.-compact / FooterKey.-compact:
        # key padding is 0, description left padding is 1, and FooterKey margin-right is 1.
        desc_width = (1 + cell_len(description)) if description else 0
        return cell_len(key_display) + desc_width + 1

    def _effective_budget_width(self) -> int:
        if self._viewport_width is not None and self._viewport_width > 0:
            return self._viewport_width
        if self.size.width > 0:
            return self.size.width
        with contextlib.suppress(LookupError, RuntimeError):
            if self.app.size.width > 0:
                return self.app.size.width
        return 80

    def sync_viewport(self, width: int) -> None:
        """Toggle compact mode and trigger recomposition when viewport width changes."""
        if width <= 0:
            return
        self._viewport_width = width
        should_be_compact = width < self._NARROW_WIDTH_BREAKPOINT
        if self.compact != should_be_compact:
            self.compact = should_be_compact
        self._request_recompose_if_changed()

    def _compute_bindings_sig(self) -> tuple[Any, ...] | None:
        if not self._bindings_ready:
            return None
        try:
            screen = self.screen
            app = self.app
        except (NoScreen, LookupError, RuntimeError):
            return None
        active_bindings = screen.active_bindings
        shown = tuple(
            (
                binding.key,
                app.get_key_display(binding),
                binding.description,
                binding.action,
                bool(enabled),
                tooltip or "",
                binding.group,
            )
            for (_, binding, enabled, tooltip) in active_bindings.values()
            if binding.show
        )
        palette_entry: tuple[Any, ...] | None = None
        if self.show_command_palette and app.ENABLE_COMMAND_PALETTE:
            raw_palette = active_bindings.get(app.COMMAND_PALETTE_BINDING)
            if raw_palette is not None:
                _, p_binding, p_enabled, _p_tooltip = raw_palette
                palette_entry = (
                    p_binding.key,
                    app.get_key_display(p_binding),
                    p_binding.description,
                    p_binding.action,
                    bool(p_enabled),
                    p_binding.tooltip or p_binding.description or "",
                )
        return (
            self.compact,
            self._effective_budget_width() if self.compact else None,
            self.combine_groups,
            self.show_command_palette,
            bool(app.ENABLE_COMMAND_PALETTE),
            shown,
            palette_entry,
        )

    def _compose_compact(self) -> ComposeResult:
        active_bindings = self.screen.active_bindings
        action_to_bindings: defaultdict[str, list[tuple[Any, bool, str]]] = defaultdict(
            list
        )
        for _, binding, enabled, tooltip in active_bindings.values():
            if binding.show:
                action_to_bindings[binding.action].append((binding, enabled, tooltip))

        budget = self._effective_budget_width()
        palette_spec: tuple[Any, bool, str, str, str] | None = None
        if self.show_command_palette and self.app.ENABLE_COMMAND_PALETTE:
            raw_palette = active_bindings.get(self.app.COMMAND_PALETTE_BINDING)
            if raw_palette is not None:
                _, p_binding, p_enabled, _p_tooltip = raw_palette
                p_key_display = self.app.get_key_display(p_binding)
                p_desc = get_compact_binding_description(
                    p_binding.key, p_binding.action, p_binding.description
                )
                p_tooltip = p_binding.tooltip or p_binding.description
                palette_spec = (p_binding, p_enabled, p_tooltip, p_key_display, p_desc)
                # Account for left border + compact key/description width.
                budget = max(
                    0, budget - (self._compact_item_width(p_key_display, p_desc) + 1)
                )

        candidates: list[tuple[int, Any, bool, str, str, str, int]] = []
        for idx, multi_bindings in enumerate(action_to_bindings.values()):
            binding, enabled, tooltip = multi_bindings[0]
            key_display = self.app.get_key_display(binding)
            compact_desc = get_compact_binding_description(
                binding.key, binding.action, binding.description
            )
            cost = self._compact_item_width(key_display, compact_desc)
            candidates.append(
                (idx, binding, enabled, tooltip, key_display, compact_desc, cost)
            )

        total_cost = sum(item[6] for item in candidates)
        if total_cost <= budget:
            selected = candidates
        else:
            prioritized = sorted(
                candidates,
                key=lambda item: (self._compact_priority_rank(item[1].key), item[0]),
            )
            chosen_indices: set[int] = set()
            used = 0
            for item in prioritized:
                cost = item[6]
                if used + cost <= budget or (
                    not chosen_indices and item[1].key == "ctrl+q"
                ):
                    chosen_indices.add(item[0])
                    used += cost
            selected = [item for item in candidates if item[0] in chosen_indices]

        self.styles.grid_size_columns = len(selected)
        for (
            _idx,
            binding,
            enabled,
            tooltip,
            key_display,
            compact_desc,
            _cost,
        ) in selected:
            yield FooterKey(
                binding.key,
                key_display,
                compact_desc,
                binding.action,
                disabled=not enabled,
                tooltip=tooltip or binding.description,
            ).data_bind(compact=Footer.compact)

        if palette_spec is not None:
            p_binding, p_enabled, p_tooltip, p_key_display, p_desc = palette_spec
            yield FooterKey(
                p_binding.key,
                p_key_display,
                p_desc,
                p_binding.action,
                classes="-command-palette",
                disabled=not p_enabled,
                tooltip=p_tooltip,
            ).data_bind(compact=Footer.compact)

    def compose(self) -> ComposeResult:
        if self._bindings_ready:
            self._rendered_bindings_sig = self._compute_bindings_sig()
        if self.compact and self._bindings_ready:
            yield from self._compose_compact()
            return
        yield from super().compose()

    def _request_recompose_if_changed(self) -> None:
        self._bindings_ready = True
        try:
            app = self.app
            _ = self.screen
        except (NoScreen, LookupError, RuntimeError):
            return
        if not app.app_focus or not self.is_attached:
            return
        new_sig = self._compute_bindings_sig()
        if (
            self.children
            and new_sig is not None
            and new_sig == self._rendered_bindings_sig
        ):
            return
        if not self._recompose_pending:
            self._recompose_pending = True
            self.call_after_refresh(self.recompose)

    def _sync_active_screen_subscription(
        self, active_screen: Screen[Any] | None
    ) -> None:
        try:
            own_screen = self.screen
        except (NoScreen, RuntimeError):
            own_screen = None
        if (
            self._tracked_active_screen is not None
            and self._tracked_active_screen is not own_screen
        ):
            self._tracked_active_screen.bindings_updated_signal.unsubscribe(self)
        self._tracked_active_screen = active_screen
        if active_screen is not None and active_screen is not own_screen:
            active_screen.bindings_updated_signal.subscribe(
                self, self._on_external_bindings_changed
            )

    def _on_active_screen_changed(self, active_screen: Screen[Any]) -> None:
        self._sync_active_screen_subscription(active_screen)
        self._request_recompose_if_changed()

    def _on_external_bindings_changed(self, _screen: Screen[Any]) -> None:
        self._request_recompose_if_changed()

    def on_mount(self) -> None:
        super().on_mount()
        self.app.screen_change_signal.subscribe(self, self._on_active_screen_changed)
        with contextlib.suppress(NoScreen, LookupError, RuntimeError):
            self._sync_active_screen_subscription(self.app.screen)
        with contextlib.suppress(LookupError, RuntimeError):
            if self.app.size.width > 0:
                self.sync_viewport(self.app.size.width)

    def on_unmount(self) -> None:
        self._sync_active_screen_subscription(None)
        with contextlib.suppress(LookupError, RuntimeError):
            self.app.screen_change_signal.unsubscribe(self)
        super().on_unmount()

    def bindings_changed(self, screen: Screen[Any]) -> None:
        try:
            current_screen = self.screen
        except (NoScreen, RuntimeError):
            return
        if screen is not current_screen:
            return
        self._request_recompose_if_changed()

    async def recompose(self) -> None:
        self._recompose_pending = False
        if not self.is_attached or self._pruning:
            return
        new_sig = self._compute_bindings_sig()
        if (
            self.children
            and new_sig is not None
            and new_sig == self._rendered_bindings_sig
        ):
            return
        token = active_message_pump.set(self)
        try:
            await super().recompose()
        finally:
            active_message_pump.reset(token)


class AlertBanner(Static):
    """Top-level alert surface shared by validation alerts and worker error recovery."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._message_text: str = ""

    def compose(self) -> ComposeResult:
        """Compose alert message text alongside optional recovery action buttons."""
        msg = Static("", id="alert-banner-message", markup=False)
        msg.tooltip = "Alert or runtime worker error summary"
        yield msg
        with Horizontal(id="alert-banner-actions"):
            btn_retry = Button("Retry", id="btn-alert-retry", variant="warning")
            btn_retry.tooltip = "Retry the failed scan or file move operation"
            yield btn_retry
            btn_dismiss = Button("Dismiss", id="btn-alert-dismiss", variant="default")
            btn_dismiss.tooltip = "Dismiss this error banner"
            yield btn_dismiss

    def update(self, content: Any = "", *, layout: bool = True) -> None:
        """Update the banner message text while preserving ``Static.render()`` semantics."""
        self._message_text = "" if content is None else str(content)
        with contextlib.suppress(NoMatches):
            self.query_one("#alert-banner-message", Static).update(self._message_text)
        if layout:
            self.refresh(layout=True)

    def render(self) -> str:
        """Return the active banner message text for accessibility and test queries."""
        return self._message_text

    def render_line(self, y: int) -> Strip:
        """Paint only the banner background so child widgets own visible text."""
        _ = y
        return Strip.blank(self.size.width, self.rich_style)

    def set_actions_visible(self, visible: bool, *, show_retry: bool = True) -> None:
        """Show or hide the Retry and Dismiss recovery buttons."""
        try:
            actions = self.query_one("#alert-banner-actions", Horizontal)
            actions.display = bool(visible)
        except NoMatches:
            return
        with contextlib.suppress(NoMatches):
            retry_btn = self.query_one("#btn-alert-retry", Button)
            retry_btn.display = bool(visible and show_retry)


class AutoSorterTUI(
    ResponsiveLayoutMixin,
    A11yMixin,
    SortPipelineMixin,
    SelectionActionsMixin,
    TreeViewMixin,
    App,
):
    """Textual full-screen interactive TUI application for Sortify."""

    TITLE = "Sortify - Terminal UI"
    SUB_TITLE = "Interactive Tree & Modal Controls"
    ENABLE_COMMAND_PALETTE = False
    _TUI_LOG_DEDUP_WINDOW_SECONDS: ClassVar[float] = 1.5
    _TUI_LOG_SEVERITY_PREFIX_RE: ClassVar[re.Pattern[str]] = re.compile(
        r"^(?:\[(?:INFO|WARNING|WARN|ERROR|POSITIVE|SUCCESS|NEGATIVE)\]\s*)+",
        re.IGNORECASE,
    )

    CHARACTER_ONLY_ACTIONS: ClassVar[frozenset[str]] = frozenset(
        {
            "exclude_selected",
            "include_selected",
            "reassign_selected",
            "visual_range_select",
            "toggle_select_all",
            "rate_positive",
            "rate_negative",
        }
    )
    CHARACTER_TRIGGERED_ACTIONS: ClassVar[frozenset[str]] = frozenset(
        {
            "toggle_daemon",
            "scan_subfolders",
            "open_selected_file",
            "reveal_selected_file",
            "generate_sample_corpus",
            "open_cheat_sheet",
            "explain_focused_file",
        }
    )

    BINDINGS = build_tui_bindings()

    CSS = """
    Screen {
        layout: vertical;
        background: $surface;
    }
    #app-title-heading {
        display: none;
    }
    #main-dual-pane {
        layout: horizontal;
        height: 1fr;
        width: 100%;
    }
    #main-dual-pane.narrow {
        layout: vertical;
    }
    #left-tree-pane {
        width: 50%;
        height: 100%;
        border: solid $primary;
        padding: 0;
    }
    #main-dual-pane.narrow #left-tree-pane {
        width: 100%;
        height: 9;
        min-height: 8;
    }
    #tree-search-input {
        width: 100%;
        height: auto;
        border: none;
        border-bottom: solid $primary;
        margin: 0;
    }
    #main-dual-pane.narrow #tree-search-input {
        height: 1;
        border: none;
        background: $boost;
    }
    #tree-summary-strip {
        layout: vertical;
        width: 100%;
        height: auto;
        background: $boost;
        border-bottom: solid $primary-darken-2;
        padding: 0 1;
        margin: 0;
    }
    #tree-summary-strip.wide-summary {
        layout: horizontal;
        height: 1;
    }
    #main-dual-pane.narrow #tree-summary-strip {
        layout: horizontal;
        height: 1;
        border-bottom: none;
        padding: 0;
    }
    #tree-summary-label {
        width: 100%;
        height: 1;
        color: $text-muted;
        content-align: left middle;
    }
    #tree-summary-strip.wide-summary #tree-summary-label,
    #main-dual-pane.narrow #tree-summary-label {
        width: 1fr;
    }
    #tree-summary-actions {
        layout: horizontal;
        width: 100%;
        height: 1;
    }
    #tree-summary-strip.wide-summary #tree-summary-actions,
    #main-dual-pane.narrow #tree-summary-actions {
        width: auto;
    }
    .tree-strip-btn {
        height: 1;
        min-height: 1;
        border: none;
        padding: 0 1;
        margin: 0 1 0 0;
        background: $surface-lighten-1;
        color: $text;
    }
    #btn-tree-clear-selection {
        min-width: 7;
    }
    #btn-tree-invert-selection {
        min-width: 8;
    }
    #btn-tree-collapse-all {
        min-width: 14;
    }
    #btn-tree-expand-all {
        min-width: 12;
        margin-right: 0;
    }
    #main-dual-pane.narrow .tree-strip-btn {
        padding: 0;
        margin: 0 0 0 1;
    }
    #main-dual-pane.narrow #btn-tree-clear-selection {
        min-width: 5;
    }
    #main-dual-pane.narrow #btn-tree-invert-selection {
        min-width: 6;
    }
    #main-dual-pane.narrow #btn-tree-collapse-all {
        min-width: 12;
    }
    #main-dual-pane.narrow #btn-tree-expand-all {
        min-width: 10;
    }
    #plan-tree {
        width: 100%;
        height: 1fr;
        min-height: 4;
        border: none;
        padding: 0;
    }
    #right-meta-pane {
        layout: vertical;
        width: 50%;
        height: 100%;
        border: solid $secondary;
        padding: 1 2;
        overflow-y: hidden;
    }
    .compact #right-meta-pane {
        padding: 0 1;
    }
    #main-dual-pane.narrow #right-meta-pane {
        width: 100%;
        height: 1fr;
        min-height: 9;
        padding: 0 1;
    }
    #right-meta-scroll {
        width: 100%;
        height: 1fr;
        overflow-y: auto;
    }
    .tui-log-area {
        height: auto;
        max-height: 10;
        min-height: 3;
        margin-top: 1;
        border: solid $secondary;
    }
    .compact .tui-log-area {
        margin-top: 0;
        max-height: 6;
    }
    #progress-row {
        layout: horizontal;
        width: 100%;
        height: 1;
        margin: 0;
        padding: 0;
        display: none;
    }
    #main-progress-bar {
        width: 1fr;
        height: 1;
        margin: 0;
        padding: 0;
    }
    #btn-cancel-operation {
        width: auto;
        min-width: 14;
        height: 1;
        min-height: 1;
        border: none;
        padding: 0 1;
        margin: 0 0 0 1;
    }
    .compact #btn-cancel-operation {
        min-width: 10;
        padding: 0 1;
    }
    #status-bar {
        height: 1;
        background: $primary-darken-2;
        color: $text;
        padding: 0 1;
    }
    .narrow #status-bar {
        height: auto;
        max-height: 2;
    }
    .meta-header {
        text-style: bold;
        color: $accent;
        margin-bottom: 1;
    }
    .meta-line {
        margin-bottom: 1;
    }
    Tree:focus, Static:focus, Log:focus, Input:focus {
        border: heavy $accent;
        text-style: bold;
    }
    #alert-banner {
        layout: horizontal;
        width: 100%;
        height: auto;
        min-height: 1;
        max-height: 4;
        overflow-y: auto;
        padding: 0 1;
        margin: 0;
        display: none;
    }
    .compact #alert-banner {
        max-height: 3;
    }
    #alert-banner-message {
        width: 1fr;
        height: auto;
    }
    #alert-banner-actions {
        layout: horizontal;
        width: auto;
        height: auto;
        display: none;
        margin: 0 0 0 1;
    }
    #alert-banner-actions Button {
        width: auto;
        min-width: 7;
        height: 1;
        min-height: 1;
        border: none;
        padding: 0 1;
        margin: 0 0 0 1;
    }
    .compact #alert-banner-actions Button {
        min-width: 6;
        padding: 0 1;
    }
    #alert-banner.alert-critical {
        background: $error-darken-2;
        color: $text;
        border: solid $error;
        text-style: bold;
        display: block;
    }
    #alert-banner.alert-critical #alert-banner-message {
        background: $error-darken-2;
    }
    #alert-banner.alert-warning {
        background: $warning-darken-2;
        color: $text;
        border: solid $warning;
        display: block;
    }
    #alert-banner.alert-warning #alert-banner-message {
        background: $warning-darken-2;
    }
    #btn-execute {
        margin-top: 1;
        width: 100%;
    }
    .compact #btn-execute {
        margin-top: 0;
    }
    #main-dual-pane.narrow #btn-execute {
        height: 1;
        min-height: 1;
        border: none;
        margin-top: 0;
    }
    #onboarding-cta-card {
        border: solid $accent;
        padding: 1 2;
        margin-bottom: 1;
        background: $surface;
        height: auto;
    }
    .compact #onboarding-cta-card {
        padding: 0 1;
        margin-bottom: 0;
    }
    .compact .meta-header {
        margin-bottom: 0;
    }
    #onboarding-guide-text {
        margin-bottom: 1;
    }
    .compact #onboarding-guide-text {
        margin-bottom: 0;
    }
    #onboarding-workspace-state {
        margin-bottom: 1;
        color: $accent;
        text-style: bold;
    }
    .compact #onboarding-workspace-state {
        margin-bottom: 0;
    }
    #onboarding-cta-buttons {
        layout: vertical;
        height: auto;
    }
    #onboarding-cta-buttons Button {
        width: 100%;
        margin-bottom: 1;
    }
    .compact #onboarding-cta-buttons Button {
        margin-bottom: 0;
    }
    #main-dual-pane.narrow #onboarding-cta-buttons Button {
        height: 1;
        min-height: 1;
        border: none;
        margin-bottom: 0;
    }
    #inspector-container {
        height: auto;
    }
    """

    def __init__(
        self,
        settings,
        base_dir: str | None = None,
        source_dirs: list[str] | None = None,
        skip_wizard: bool = False,
        non_interactive: bool = False,
        db: Any | None = None,
        open_dropzone: bool = False,
        initial_drop_paths: list[str] | None = None,
        initial_dest_dir: str | None = None,
    ):
        super().__init__()
        self.settings = settings
        self.db = db
        if source_dirs:
            self.source_dirs = [
                d if str(d).startswith("/") else os.path.abspath(d)
                for d in source_dirs
                if d
            ]
            self.base_dir = self.source_dirs[0] if self.source_dirs else ""
        elif base_dir and str(base_dir).startswith("/"):
            self.base_dir = str(base_dir)
            self.source_dirs = [self.base_dir]
        elif base_dir:
            self.base_dir = os.path.abspath(base_dir)
            self.source_dirs = [self.base_dir]
        else:
            self.base_dir = ""
            self.source_dirs = []
        self._active_folder_settings: Any = self.get_active_settings()
        self.skip_wizard = skip_wizard
        self.non_interactive = non_interactive
        self.open_dropzone = bool(open_dropzone)
        self.initial_drop_paths: list[str] = (
            list(initial_drop_paths) if initial_drop_paths else []
        )
        self.initial_dest_dir: str | None = initial_dest_dir
        self._last_drop_session_id: str | None = None
        self.plan: dict[str, Any] = {}
        self.locked_files: dict[str, str] = {}
        self._ratings_cache: dict[str, str] = {}
        self.app_session: Any | None = None
        self.pipeline: Any | None = None
        self.active_tree_node: TreeNode[Any] | None = None
        self.visual_select_active: bool = False
        self.visual_selected_nodes: list[TreeNode[Any]] = []
        self.selected_paths: set[str] = set()
        self.excluded_paths: set[str] = set()
        self._tree_expansion_memory: dict[str, bool] | None = {}
        self._last_rendered_expansion_snapshot: dict[str, bool] = {}
        self._wizard_dismissed_this_session: bool = False
        self.verification_result: dict[str, Any] = {}
        self.has_critical_errors: bool = False
        self.critical_error_paths: set[str] = set()
        self.warning_paths: set[str] = set()
        self.collision_paths: set[str] = set()
        self._daemon_state: str = "idle"
        self._daemon_health: str = "ok"
        self._daemon_degraded_reason: str | None = None
        self._daemon_unread_alerts: int = 0
        self._daemon_alert_ack_timestamp: str | None = None
        self._daemon_latest_alert_timestamp: str | None = None
        self._daemon_announced_alert_keys: set[tuple[str, str, str, str]] = set()
        self._daemon_is_moving: bool = False
        self._daemon_poll_in_flight: bool = False
        self._diagnostics_export_in_flight: bool = False
        self._pending_flush_trash: bool = False
        self._pending_ai_active_rescan: bool = False
        self._last_ai_badge: str | None = None
        self._last_ai_state: str | None = None
        self._last_ai_poll_token: tuple[Any, ...] | None = None
        self._pending_ai_poll_token: tuple[Any, ...] | None = None
        self._ai_poll_generation: int = 0
        self._explain_generation: int = 0
        self._explain_target_key: str | None = None
        self._manual_plan_edits: dict[str, dict[str, Any]] = {}
        self._manual_empty_folders: set[str] = set()
        from app.ui.staging_history import (
            PendingPersistenceQueue,
            StagingHistoryManager,
        )

        self._staging_history: StagingHistoryManager = StagingHistoryManager()
        self._pending_persistence: PendingPersistenceQueue = PendingPersistenceQueue()
        self._tree_filter_timer: Any = None
        self._tree_filter_pending: bool = False
        self._flushed_search_value: str | None = None
        self._recent_tui_log_entries: dict[str, float] = {}
        self._cancel_event: threading.Event = threading.Event()
        self._active_operation_kind: str | None = None
        self._pending_scan_operation_kind: str | None = None
        self._last_failed_operation: dict[str, Any] | None = None
        self._runtime_error_message: str | None = None
        self._audit_export_generation: int = 0
        self._undo_lookup_generation: int = 0

    def compose(self) -> ComposeResult:
        """Compose main dual-pane TUI layout."""
        yield Heading(self.TITLE or "", level=1, id="app-title-heading")
        yield Header(show_clock=True)
        with Horizontal(id="main-dual-pane"):
            with Vertical(id="left-tree-pane"):
                search_input = Input(
                    placeholder="Search tree nodes...",
                    id="tree-search-input",
                )
                search_input.tooltip = (
                    "Real-time search input field to filter preview tree nodes"
                )
                yield search_input
                with Horizontal(id="tree-summary-strip"):
                    summary_lbl = Static(
                        "Selection: 0 selected · Plan: 0 of 0 included",
                        id="tree-summary-label",
                        markup=False,
                    )
                    summary_lbl.tooltip = "Summary of transient edit selection count and included plan items"
                    yield summary_lbl
                    with Horizontal(id="tree-summary-actions"):
                        btn_clear = Button(
                            "Clear",
                            id="btn-tree-clear-selection",
                            classes="tree-strip-btn",
                        )
                        btn_clear.tooltip = (
                            "Clear active edit selection and visual range [Esc]"
                        )
                        yield btn_clear

                        btn_invert = Button(
                            "Invert",
                            id="btn-tree-invert-selection",
                            classes="tree-strip-btn",
                        )
                        btn_invert.tooltip = (
                            "Invert transient edit selection across visible files"
                        )
                        yield btn_invert

                        btn_collapse = Button(
                            "Collapse All",
                            id="btn-tree-collapse-all",
                            classes="tree-strip-btn",
                        )
                        btn_collapse.tooltip = (
                            "Collapse all destination folders in the plan tree"
                        )
                        yield btn_collapse

                        btn_expand = Button(
                            "Expand All",
                            id="btn-tree-expand-all",
                            classes="tree-strip-btn",
                        )
                        btn_expand.tooltip = (
                            "Expand all destination folders in the plan tree"
                        )
                        yield btn_expand
                tree = VimTree("Proposed Organization Plan", id="plan-tree")
                tree.tooltip = (
                    "Interactive tree view of proposed file organization plan"
                )
                yield tree
            with Vertical(id="right-meta-pane"):
                with Vertical(id="right-meta-scroll"):
                    with Vertical(id="onboarding-cta-card"):
                        yield Heading(
                            "Workspace Setup & Quick Actions",
                            level=2,
                            classes="meta-header",
                        )
                        yield Static(
                            "Welcome to Sortify. Select a workspace directory, run a scan, or load a sample dataset to get started.",
                            id="onboarding-guide-text",
                        )
                        initial_workspace_state = (
                            f"Active Workspace: {self.base_dir}"
                            if self.base_dir
                            else "Active Workspace: No directory selected"
                        )
                        yield Static(
                            initial_workspace_state, id="onboarding-workspace-state"
                        )
                        with Vertical(id="onboarding-cta-buttons"):
                            btn_select_dir = Button(
                                "Choose Directory [Ctrl+B]",
                                id="btn-cta-select-dir",
                                variant="primary",
                            )
                            btn_select_dir.tooltip = "Open directory selection dialog to choose workspace folder [Ctrl+B]"
                            yield btn_select_dir

                            btn_scan_dir = Button(
                                "Scan Directory [Ctrl+S]",
                                id="btn-cta-scan-dir",
                                variant="success",
                            )
                            btn_scan_dir.tooltip = "Initiate workspace scan to generate organization plan [Ctrl+S]"
                            yield btn_scan_dir

                            btn_sample_data = Button(
                                "Open Sample Playground \\[G]",
                                id="btn-cta-sample-data",
                                variant="default",
                            )
                            btn_sample_data.tooltip = (
                                "Open interactive Sample Playground to preview rules "
                                "and sample files [G]"
                            )
                            yield btn_sample_data
                    with Vertical(id="inspector-container"):
                        yield Heading(
                            "Side-by-Side Path Comparison",
                            level=2,
                            classes="meta-header",
                        )
                        path_comp = Static(
                            "Select a file or folder in the tree to compare source and target paths.",
                            id="path-comparison",
                        )
                        path_comp.tooltip = "Side-by-side split column view comparing source and destination target paths"
                        yield path_comp
                        yield Heading(
                            "Node Metadata Inspector", level=2, classes="meta-header"
                        )
                        meta_widget = Static(
                            "Select a node in the tree to inspect details.",
                            id="meta-details",
                        )
                        meta_widget.tooltip = "Metadata inspector panel displaying attributes of selected file or folder"
                        yield meta_widget
                    yield Heading("Live Execution Log", level=2, classes="meta-header")
                    tui_log = Log(id="tui-log", classes="tui-log-area")
                    tui_log.tooltip = "Live operation execution log output feed"
                    yield tui_log
                btn_exec = Button(
                    "Execute Plan [Ctrl+E]",
                    id="btn-execute",
                    variant="primary",
                    disabled=True,
                )
                btn_exec.tooltip = EXECUTE_NEEDS_SCAN_TOOLTIP
                yield btn_exec
        alert_banner = AlertBanner(id="alert-banner")
        alert_banner.tooltip = "Validation alert and worker error recovery banner"
        yield alert_banner
        with Horizontal(id="progress-row"):
            pb = ProgressBar(total=100, show_percentage=True, id="main-progress-bar")
            pb.tooltip = "Active operation background progress indicator"
            pb.display = False
            yield pb
            btn_cancel = Button(
                "Cancel \\[Esc]",
                id="btn-cancel-operation",
                variant="error",
            )
            btn_cancel.tooltip = "Cancel active scan or file move operation [Esc]"
            btn_cancel.display = False
            yield btn_cancel
        initial_status = (
            f"{self._get_ai_status_badge()} "
            f"{self._get_daemon_status_badge()} "
            f"{self._get_profile_status_badge()} "
            "Ready. Press [Ctrl+S] to Scan or [Ctrl+B] to select Directory."
        )
        sb = Static(
            initial_status,
            id="status-bar",
            markup=False,
        )
        sb.tooltip = "Application status and screen reader announcement bar"
        yield sb
        yield _StableFooter()

    def _normalize_tui_log_message(self, message: str) -> str:
        """Normalize severity prefixes and whitespace for TUI log deduplication."""
        stripped = self._TUI_LOG_SEVERITY_PREFIX_RE.sub("", message.strip()).strip()
        return " ".join(stripped.split())

    def _write_tui_log(self, message: str) -> bool:
        """Write a message to ``#tui-log`` unless an identical normalized entry was just logged."""
        normalized = self._normalize_tui_log_message(message)
        now = time.monotonic()
        window = self._TUI_LOG_DEDUP_WINDOW_SECONDS
        recent = getattr(self, "_recent_tui_log_entries", None)
        if recent is None:
            recent = {}
            self._recent_tui_log_entries = recent
        expired = [key for key, ts in recent.items() if now - ts >= window]
        for key in expired:
            del recent[key]
        last_ts = recent.get(normalized)
        if last_ts is not None and now - last_ts < window:
            return True
        try:
            log_w = self.query_one("#tui-log", Log)
            log_w.write_line(message)
        except _UI_QUERY_ERRORS:
            return False
        recent[normalized] = now
        return True

    def announce(
        self,
        message: str,
        priority: str = "polite",
        help_url: str | None = None,
    ) -> str:
        """Emit screen reader announcement and log to live execution log feed."""
        res = super().announce(message, priority=priority, help_url=help_url)
        display_msg = (
            f"{res} [Help: {help_url}]" if help_url and help_url not in res else res
        )
        self._write_tui_log(display_msg)
        return res

    def _show_progress_row(self, *, cancellable: bool = True) -> None:
        """Display the inline progress bar row and optional Cancel button."""
        with contextlib.suppress(NoMatches, ScreenStackError):
            row = self.query_one("#progress-row", Horizontal)
            row.display = True
        with contextlib.suppress(NoMatches, ScreenStackError):
            pb = self.query_one("#main-progress-bar", ProgressBar)
            pb.display = True
        with contextlib.suppress(NoMatches, ScreenStackError):
            btn_cancel = self.query_one("#btn-cancel-operation", Button)
            if not self._get_cancel_event().is_set():
                btn_cancel.label = "Cancel \\[Esc]"
                btn_cancel.disabled = False
            btn_cancel.display = bool(cancellable)

    def _set_cancel_button_cancelling(self) -> None:
        """Switch the inline Cancel button into its cancelling state."""
        with contextlib.suppress(NoMatches, ScreenStackError):
            btn_cancel = self.query_one("#btn-cancel-operation", Button)
            btn_cancel.label = "Cancelling..."
            btn_cancel.disabled = True
            btn_cancel.display = True

    def _handle_progress_update(
        self,
        update_or_prog: Any = 0.0,
        stage: str | None = None,
        unit_count: int | None = None,
        unit_type: str | None = None,
        **kwargs: Any,
    ) -> None:
        """Handle progress updates dispatched from worker threads to main UI thread."""
        try:
            with contextlib.suppress(NoMatches):
                self.query_one("#progress-row", Horizontal).display = True
            pb = self.query_one("#main-progress-bar", ProgressBar)
            pb.display = True
            if self._is_operation_cancellable():
                with contextlib.suppress(NoMatches):
                    self.query_one("#btn-cancel-operation", Button).display = True

            progress_val = 0.0
            stage_text = stage
            count_val = unit_count

            if hasattr(update_or_prog, "progress"):
                progress_val = getattr(update_or_prog, "progress", 0.0)
                if stage_text is None:
                    stage_text = getattr(update_or_prog, "stage", None)
                if count_val is None:
                    count_val = getattr(update_or_prog, "unit_count", None)
                if unit_type is None:
                    unit_type = getattr(update_or_prog, "unit_type", None)
            elif isinstance(update_or_prog, (int, float)):
                progress_val = float(update_or_prog)
            elif isinstance(update_or_prog, str):
                stage_text = update_or_prog

            # Convert 0.0-1.0 ratio to percentage (0.0-100.0) if needed
            if 0.0 <= progress_val <= 1.0:
                pct = progress_val * 100.0
            else:
                pct = progress_val

            pct = min(100.0, max(0.0, pct))
            pb.progress = pct

            if stage_text:
                status_msg = f"[{pct:.0f}%] {stage_text}"
                if count_val is not None:
                    u_type = unit_type or "items"
                    status_msg = f"[{pct:.0f}%] ({count_val} {u_type}) {stage_text}"
                self.update_status(status_msg)
                with contextlib.suppress(*_UI_QUERY_ERRORS):
                    log_w = self.query_one("#tui-log", Log)
                    log_w.write_line(status_msg)
        except (*_UI_QUERY_ERRORS, TypeError, ValueError, AttributeError) as e:
            logger.debug("Error handling progress update (%s)", type(e).__name__)

    def reset_progress_bar(self) -> None:
        """Reset progress bar to idle state and hide component."""
        with contextlib.suppress(
            NoMatches, ScreenStackError, LookupError, RuntimeError
        ):
            pb = self.query_one("#main-progress-bar", ProgressBar)
            pb.progress = 0.0
            pb.total = 100
            pb.display = False
        with contextlib.suppress(NoMatches, ScreenStackError):
            btn_cancel = self.query_one("#btn-cancel-operation", Button)
            btn_cancel.label = "Cancel \\[Esc]"
            btn_cancel.disabled = False
            btn_cancel.display = False
        with contextlib.suppress(NoMatches, ScreenStackError):
            self.query_one("#progress-row", Horizontal).display = False

    def _resolve_viewport_width(self) -> int:
        """Return the effective viewport width in columns, falling back to wide layout."""
        tracked = getattr(self, "_layout_viewport_width", None)
        if isinstance(tracked, int) and tracked > 0:
            return tracked
        size = getattr(self, "size", None)
        size_width = getattr(size, "width", 0)
        if isinstance(size_width, int) and size_width > 0:
            return size_width
        return 100

    def _is_narrow_viewport(self) -> bool:
        """Return True when the active viewport is below the 100-column narrow breakpoint."""
        return self._resolve_viewport_width() < 100

    def _update_layout(self, width: int, height: int | None = None) -> None:
        """Update container CSS classes based on viewport width and height breakpoints."""
        effective_height = self._resolve_viewport_height(height)
        is_compact = width <= 100 or effective_height <= 30
        is_narrow = width < 100
        was_narrow = getattr(self, "_layout_is_narrow", None)
        prev_width = getattr(self, "_layout_viewport_width", None)
        self._layout_is_narrow = is_narrow
        self._layout_viewport_width = width
        if is_compact:
            self.add_class("compact")
        else:
            self.remove_class("compact")
        if is_narrow:
            self.add_class("narrow")
        else:
            self.remove_class("narrow")
        try:
            dual_pane = self.query_one("#main-dual-pane")
            if is_narrow:
                dual_pane.add_class("narrow")
            else:
                dual_pane.remove_class("narrow")
            if is_compact:
                dual_pane.add_class("compact")
            else:
                dual_pane.remove_class("compact")
            strip_matches = self.query("#tree-summary-strip")
            if strip_matches:
                strip_w = strip_matches.first()
                if width >= 176:
                    strip_w.add_class("wide-summary")
                else:
                    strip_w.remove_class("wide-summary")
        except _UI_QUERY_ERRORS as err:
            logger.debug("Layout update skipped (%s)", type(err).__name__)
        with contextlib.suppress(
            NoMatches, ScreenStackError, LookupError, RuntimeError
        ):
            for footer in self.query(_StableFooter):
                footer.sync_viewport(width)
        if was_narrow != is_narrow or (is_narrow and prev_width != width):
            if getattr(self, "_showing_default_start_hint", False):
                self._current_status_text = f"Ready. {self._status_bar_start_hint()}"
            self.update_status()

    def _start_hint(self) -> str:
        """Tell a user with no plan yet which key starts the workflow."""
        if self.base_dir:
            return f"No plan yet. Press Ctrl+S to scan {self.base_dir}, or Ctrl+B to choose another folder."
        return "No plan yet. Press Ctrl+B to choose a folder to sort."

    def _status_bar_start_hint(self) -> str:
        """Return the onboarding start hint sized for the status bar width."""
        if self.base_dir and self._is_narrow_viewport():
            width = self._resolve_viewport_width()
            usable_width = max(40, width - 2)
            prefix = "No plan yet. Ctrl+S: scan "
            suffix = " | Ctrl+B: folder"
            # Reserve 7 chars for the "Ready. " prefix prepended in on_mount().
            max_dir_len = usable_width - 7 - len(prefix) - len(suffix)
            if max_dir_len >= 10:
                display_dir = _middle_truncate_path(str(self.base_dir), max_dir_len)
                return f"{prefix}{display_dir}{suffix}"
            return "No plan yet. Press Ctrl+S to scan or Ctrl+B for folder."
        return self._start_hint()

    def on_mount(self) -> None:
        """Mount event handler."""
        self._update_layout(self.size.width, self.size.height)
        with contextlib.suppress(ImportError, RuntimeError, AttributeError):
            from app.ui.notifications import NotificationManager

            NotificationManager.get_instance().register_tui(self)
        with contextlib.suppress(ImportError, RuntimeError, AttributeError, ValueError):
            from app.config import AppSettings

            AppSettings.add_observer("AI_CONSENT_GRANTED", self._on_ai_consent_changed)
            AppSettings.add_observer(
                "ENABLE_CHARACTER_KEY_SHORTCUTS",
                self._on_character_shortcuts_changed,
            )
        with contextlib.suppress(*_UI_QUERY_ERRORS):
            tree = self.query_one("#plan-tree", Tree)
            tree.show_root = True
            tree.root.expand()
            tree.focus()
        self._update_tree_summary_strip()
        self.announce(f"Ready. {self._status_bar_start_hint()}")
        self._showing_default_start_hint = True
        self._update_onboarding_cta_visibility()
        self.check_abandoned_sessions()
        self.set_interval(1.0, self._poll_daemon_status)
        self.set_interval(0.5, self._poll_ai_provisioning_status)
        self.run_worker(self._poll_daemon_status(), name="poll_daemon_startup")
        self._poll_ai_provisioning_status()

        if self.open_dropzone or self.initial_drop_paths:
            launch_dest = self.initial_dest_dir
            self.initial_dest_dir = None
            self.action_open_dropzone(
                initial_paths=self.initial_drop_paths,
                initial_dest_dir=launch_dest,
                force=True,
            )

        env_non_interactive = os.environ.get("NON_INTERACTIVE")
        is_non_interactive_env = bool(
            env_non_interactive
            and env_non_interactive.strip().lower() in ("1", "true", "yes", "on")
        )
        env_consent = os.environ.get("SORTIFY_AI_CONSENT")
        if env_consent is not None:
            env_consent_clean = env_consent.strip().lower()
            if env_consent_clean in ("1", "true", "yes", "on"):
                self.settings.AI_CONSENT_GRANTED = True
            elif env_consent_clean in ("0", "false", "no", "off"):
                self.settings.AI_CONSENT_GRANTED = False

        is_bypass = (
            self.skip_wizard
            or self.non_interactive
            or getattr(self.settings, "_skip_wizard", False)
            or getattr(self.settings, "_non_interactive", False)
            or is_non_interactive_env
        )

        _unset = object()
        if getattr(self.settings, "AI_CONSENT_GRANTED", _unset) is None:
            if is_bypass:
                self.settings.AI_CONSENT_GRANTED = False
                if hasattr(self.settings, "_save"):
                    with contextlib.suppress(OSError, RuntimeError, ValueError):
                        self.settings._save()
            elif not getattr(
                self, "_wizard_dismissed_this_session", False
            ) and not self._has_file_nodes(self.plan):

                def _auto_open_wizard() -> None:
                    if (
                        isinstance(self.screen, ModalScreen)
                        or len(self.screen_stack) > 1
                        or self._has_file_nodes(self.plan)
                    ):
                        return
                    self.action_open_wizard()

                self.call_after_refresh(_auto_open_wizard)

    def on_unmount(self) -> None:
        """Lifecycle hook called when application is unmounted."""
        with contextlib.suppress(ImportError, RuntimeError, AttributeError):
            from app.ui.notifications import NotificationManager

            NotificationManager.get_instance().unregister_tui(self)
        for setting_key, callback in (
            ("AI_CONSENT_GRANTED", self._on_ai_consent_changed),
            ("ENABLE_CHARACTER_KEY_SHORTCUTS", self._on_character_shortcuts_changed),
        ):
            with contextlib.suppress(
                ImportError, RuntimeError, AttributeError, ValueError
            ):
                from app.config import AppSettings

                AppSettings.remove_observer(setting_key, callback)

    @work
    async def check_abandoned_sessions(self) -> None:
        """Scan for abandoned sessions on startup and prompt for recovery if detected."""
        from app.core.db_conn import DB_ERRORS

        try:
            import asyncio

            from app.core.session_catalog import find_abandoned_sessions

            abandoned = await asyncio.to_thread(find_abandoned_sessions)
            if not abandoned:
                return

            if len(abandoned) == 1:
                session_info = abandoned[0]

                def on_recovery_choice(choice: str | None) -> None:
                    if not choice:
                        return
                    if choice == "resume":
                        self._do_recovery_resume(session_info)
                    elif choice == "rollback":
                        self._do_recovery_rollback(session_info)
                    elif choice == "clean":
                        self._do_recovery_clean(session_info)

                from app.ui.modals.session import SessionRecoveryModal

                self.push_screen(SessionRecoveryModal(session_info), on_recovery_choice)
            else:

                def on_multi_recovery_choice(choice: Any) -> None:
                    if not choice:
                        return
                    action = getattr(choice, "action", choice)
                    target_session = getattr(choice, "session", None)
                    handled = bool(getattr(choice, "handled", False))
                    if isinstance(choice, dict):
                        action = choice.get("action")
                        target_session = choice.get("session")
                        handled = bool(choice.get("handled", False))

                    if action == "clean_all":
                        sessions_to_clean = getattr(choice, "sessions", abandoned)
                        for sess in sessions_to_clean:
                            self._do_recovery_clean(sess)
                    elif action == "rollback_all":
                        from app.core.session_catalog import (
                            session_requires_conflict_review,
                        )

                        sessions_to_rollback = list(
                            getattr(choice, "sessions", abandoned)
                        )
                        skipped_conflicts = [
                            sess
                            for sess in sessions_to_rollback
                            if session_requires_conflict_review(sess)
                        ]
                        runnable = [
                            sess
                            for sess in sessions_to_rollback
                            if not session_requires_conflict_review(sess)
                        ]
                        if skipped_conflicts:
                            skipped_ids = ", ".join(
                                str(s.get("session_id") or "Unknown")
                                for s in skipped_conflicts
                            )
                            self.announce(
                                f"Skipped {len(skipped_conflicts)} conflicted session(s) requiring review: {skipped_ids}."
                            )
                        if runnable:
                            if "_do_recovery_rollback" in self.__dict__:
                                for sess in runnable:
                                    self._do_recovery_rollback(sess)
                                if self.base_dir:
                                    self.action_scan_directory()
                                    self.rebuild_tree()
                            else:
                                self._run_batch_recovery_rollback_worker(runnable)
                    elif action == "resume" and target_session:
                        self._do_recovery_resume(target_session)
                    elif action == "rollback" and target_session and not handled:
                        self._do_recovery_rollback(target_session)
                    elif action == "clean" and target_session:
                        self._do_recovery_clean(target_session)

                from app.ui.modals.session import MultiSessionRecoveryModal

                self.push_screen(
                    MultiSessionRecoveryModal(abandoned, settings=self.settings),
                    on_multi_recovery_choice,
                )
        except (
            OSError,
            ValueError,
            TypeError,
            RuntimeError,
            LookupError,
            ScreenStackError,
            NoScreen,
            SortifyBaseError,
            *DB_ERRORS,
        ) as e:
            logger.error(f"Error checking abandoned sessions: {e}")

    def _do_recovery_resume(self, session_info: dict[str, Any]) -> None:
        """Resume interrupted sorting operation under the original session_id."""
        import json

        from app.core.session import AppSession

        if (
            session_info.get("can_resume") is False
            or session_info.get("recovery_kind") == "incomplete_undo"
        ):
            conflict_note = session_info.get("conflict_summary") or (
                "Incomplete undo left conflicted or modified files in place."
            )
            self.announce(
                f"Cannot resume session '{session_info.get('session_id')}': {conflict_note} "
                "Choose Rollback or Clean instead."
            )
            return

        base_dir = session_info.get("base_dir") or self.base_dir
        if base_dir:
            self.base_dir = base_dir
            if not getattr(self, "source_dirs", None):
                self.source_dirs = [base_dir]

        self.app_session = AppSession(
            self.settings, self.base_dir, session_id=session_info.get("session_id")
        )

        plan_path = session_info.get("plan_path")
        if not plan_path and session_info.get("session_dir"):
            candidate = os.path.join(str(session_info["session_dir"]), "plan.json")
            if os.path.exists(candidate):
                plan_path = candidate

        if plan_path and os.path.exists(plan_path):
            try:
                with open(plan_path, encoding="utf-8") as f:
                    self.plan = json.load(f)
            except (OSError, json.JSONDecodeError, ValueError, TypeError):
                self.plan = self.app_session.generate_sorting_plan()
        else:
            self.plan = self.app_session.generate_sorting_plan()

        self.rebuild_tree()
        self.announce(
            f"Resuming session '{session_info.get('session_id')}'. Executing pending moves..."
        )
        self._pending_resume = True
        self.action_execute_sort()

    def _open_recovery_rollback_confirm(self, session_info: dict[str, Any]) -> None:
        """Open RollbackConfirmModal with Select Clean Only pre-applied for conflicted recovery."""
        raw_base = session_info.get("base_dir")
        if not self.base_dir and isinstance(raw_base, str) and raw_base:
            self.base_dir = raw_base

        def _handle_confirm_result(result: dict[str, Any] | None) -> None:
            if not result or not result.get("confirmed"):
                return
            sid = str(result.get("session_id") or session_info.get("session_id") or "")
            if not sid:
                return
            allow_missing = bool(
                result.get("allow_missing") or result.get("ignore_missing")
            )
            selected_step_ids = result.get("selected_step_ids")
            self.run_undo_worker(
                sid,
                ignore_missing=allow_missing,
                allow_missing=allow_missing,
                selected_step_ids=selected_step_ids,
            )

        from app.ui.modals.session import RollbackConfirmModal

        self.push_screen(
            RollbackConfirmModal(
                session_info=session_info,
                auto_select_clean_only=True,
            ),
            _handle_confirm_result,
        )

    def _do_recovery_rollback(self, session_info: dict[str, Any]) -> Any:
        """Rollback interrupted sorting operation asynchronously, routing conflicts to review."""
        from app.core.session_catalog import session_requires_conflict_review

        if session_requires_conflict_review(session_info):
            self._open_recovery_rollback_confirm(session_info)
            return None
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            from app.core.session_catalog import roll_back_abandoned_session

            info = {
                **session_info,
                "base_dir": session_info.get("base_dir") or self.base_dir,
            }
            outcome = roll_back_abandoned_session(self.settings, info)
            self._on_recovery_rollback_complete(session_info, outcome)
            return outcome
        return self._run_recovery_rollback_worker(dict(session_info))

    @work(thread=True, group="recovery_rollback")
    def _run_recovery_rollback_worker(self, session_info: dict[str, Any]) -> None:
        """Execute a single abandoned-session rollback on a background worker thread."""
        from app.core.session_catalog import roll_back_abandoned_session

        info = {
            **session_info,
            "base_dir": session_info.get("base_dir") or self.base_dir,
        }
        outcome = roll_back_abandoned_session(self.settings, info)
        call_from_thread = getattr(self, "call_from_thread", None)
        if callable(call_from_thread):
            call_from_thread(self._on_recovery_rollback_complete, session_info, outcome)
        else:
            self._on_recovery_rollback_complete(session_info, outcome)

    def _on_recovery_rollback_complete(
        self,
        session_info: dict[str, Any],
        outcome: Any,
    ) -> None:
        """Announce recovery rollback outcome and rescan on the main UI thread."""
        from app.core.path_utils import scrub_user_home_paths

        session_id = session_info.get("session_id")
        if bool(outcome):
            self.announce(f"Rolled back session '{session_id}'.")
        else:
            raw_reason = (
                getattr(outcome, "message", None) or "Rollback did not complete."
            )
            reason = scrub_user_home_paths(str(raw_reason))
            self.announce(
                f"Session recovery failed for '{session_id}': {reason} Session files and safety storage preserved."
            )

        if self.base_dir:
            self.action_scan_directory()

    @work(thread=True, group="recovery_rollback")
    def _run_batch_recovery_rollback_worker(
        self, sessions_to_rollback: list[dict[str, Any]]
    ) -> None:
        """Execute batch abandoned-session rollbacks on a background worker thread."""
        from app.core.session_catalog import roll_back_abandoned_session

        outcomes: list[tuple[dict[str, Any], Any]] = []
        for sess in sessions_to_rollback:
            info = {
                **sess,
                "base_dir": sess.get("base_dir") or self.base_dir,
            }
            outcomes.append((sess, roll_back_abandoned_session(self.settings, info)))

        call_from_thread = getattr(self, "call_from_thread", None)
        if callable(call_from_thread):
            call_from_thread(self._on_batch_recovery_rollback_complete, outcomes)
        else:
            self._on_batch_recovery_rollback_complete(outcomes)

    def _on_batch_recovery_rollback_complete(
        self, outcomes: list[tuple[dict[str, Any], Any]]
    ) -> None:
        """Announce batch recovery rollback outcomes and rescan on the main UI thread."""
        from app.core.path_utils import scrub_user_home_paths

        for sess, outcome in outcomes:
            sid = sess.get("session_id")
            if bool(outcome):
                self.announce(f"Rolled back session '{sid}'.")
            else:
                raw_reason = (
                    getattr(outcome, "message", None) or "Rollback did not complete."
                )
                reason = scrub_user_home_paths(str(raw_reason))
                self.announce(
                    f"Session recovery failed for '{sid}': {reason} Session files and safety storage preserved."
                )

        if self.base_dir:
            self.action_scan_directory()
            self.rebuild_tree()

    def _do_recovery_clean(self, session_info: dict[str, Any]) -> None:
        """Leave an abandoned session as it is and stop offering to recover it."""
        from app.core.session_catalog import forget_abandoned_session

        forget_abandoned_session(session_info)
        self.announce(f"Cleaned session files for '{session_info.get('session_id')}'.")

    def _get_daemon_status_badge(self) -> str:
        """Return visual watchdog daemon status badge string including health and unread alerts."""
        state = getattr(self, "_daemon_state", "idle")
        health = getattr(self, "_daemon_health", "ok")
        unread = int(getattr(self, "_daemon_unread_alerts", 0) or 0)
        if health == "degraded":
            base = "Daemon: Degraded"
        elif state == "active":
            base = "Daemon: Active"
        elif state == "paused":
            base = "Daemon: Paused"
        else:
            base = "Daemon: Idle"
        if unread > 0:
            suffix = "alert" if unread == 1 else "alerts"
            return f"[{base} | {unread} {suffix}]"
        return f"[{base}]"

    def _get_quarantine_status_badge(self) -> str:
        """Return visual quarantine held-file badge when active scan diagnostics detect holds."""
        scan_diag = (
            self._get_active_scan_diagnostics()
            if hasattr(self, "_get_active_scan_diagnostics")
            else {}
        )
        q_count = int((scan_diag or {}).get("quarantine_files") or 0)
        if q_count > 0:
            return f"[Quarantine: {q_count} held]"
        return ""

    def _get_depth_status_badge(self) -> str:
        """Return visual scan depth badge showing skipped subfolders or active recursive depth."""
        scan_diag = (
            self._get_active_scan_diagnostics()
            if hasattr(self, "_get_active_scan_diagnostics")
            else {}
        )
        skipped_dirs = int((scan_diag or {}).get("max_depth") or 0)
        raw_eff = (scan_diag or {}).get("effective_max_depth")
        if isinstance(raw_eff, int) and not isinstance(raw_eff, bool):
            eff_depth = raw_eff
        else:
            raw_cfg = getattr(self.settings, "SCAN_MAX_DEPTH", 0)
            eff_depth = (
                raw_cfg
                if isinstance(raw_cfg, int) and not isinstance(raw_cfg, bool)
                else 0
            )
        if skipped_dirs > 0:
            return f"[Depth {eff_depth}: {skipped_dirs} skipped]"
        if eff_depth > 0:
            return f"[Depth: {eff_depth}]"
        return ""

    def _collect_watched_poll_dirs(self) -> list[str]:
        """Collect deduplicated candidate directories for daemon status polling without stat calls."""
        from app.core.ipc import normalize_watch_path

        seen: set[str] = set()
        candidates: list[str] = []

        def _add(raw: Any) -> None:
            if not isinstance(raw, str) or not raw.strip():
                return
            norm = normalize_watch_path(raw)
            key = os.path.normcase(norm)
            if key not in seen:
                seen.add(key)
                candidates.append(norm)

        _add(getattr(self, "base_dir", None))
        for src in getattr(self, "source_dirs", None) or ():
            _add(src)
        watch_dirs = (
            getattr(self.settings, "WATCH_DIRECTORIES", None)
            if getattr(self, "settings", None) is not None
            else None
        )
        if isinstance(watch_dirs, (list, tuple, set)):
            for wdir in watch_dirs:
                _add(wdir)
        return candidates

    @staticmethod
    def _probe_daemon_folder_local(
        folder: str,
        ack_ts: str | None,
    ) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
        """Read unread journal alerts and check daemon PID liveness synchronously."""
        from app.core.ipc import (
            DaemonActivityJournal,
            is_process_alive,
            read_pid_file,
        )

        alerts = DaemonActivityJournal(folder).read_alerts(since_timestamp=ack_ts)
        pid_info = read_pid_file(folder)
        if not pid_info:
            return alerts, None
        pid = pid_info.get("pid", 0)
        if not pid or not is_process_alive(pid):
            return alerts, None
        return alerts, pid_info

    async def _poll_daemon_status(self) -> None:
        """Asynchronously poll centralized daemon lockfiles, health telemetry, and journal alerts."""
        if getattr(self, "_daemon_poll_in_flight", False):
            return
        self._daemon_poll_in_flight = True
        try:
            candidate_dirs = self._collect_watched_poll_dirs()
            new_state = "idle"
            new_health = "ok"
            degraded_reason: str | None = None
            is_moving = False
            has_active = False
            has_paused = False
            has_degraded = False
            unread_alerts: list[tuple[str, dict[str, Any]]] = []
            ack_ts = getattr(self, "_daemon_alert_ack_timestamp", None)

            if candidate_dirs:
                try:
                    import asyncio

                    from app.core.ipc import DaemonIPCClient

                    async def _poll_folder(folder: str) -> dict[str, Any]:
                        alerts, pid_info = await asyncio.to_thread(
                            self._probe_daemon_folder_local, folder, ack_ts
                        )
                        if not pid_info:
                            return {
                                "status": None,
                                "health": None,
                                "alerts": alerts,
                            }
                        client = DaemonIPCClient(folder)
                        client._prefetched_pid_info = pid_info
                        status_res, health_res = await asyncio.gather(
                            client.send_command("status", timeout=1.0),
                            client.send_command("health", timeout=1.0),
                            return_exceptions=True,
                        )
                        status_dict: dict[str, Any] | None = None
                        health_dict: dict[str, Any] | None = None
                        if isinstance(status_res, asyncio.CancelledError):
                            raise status_res
                        if isinstance(health_res, asyncio.CancelledError):
                            raise health_res
                        if isinstance(status_res, dict):
                            status_dict = status_res
                        elif isinstance(status_res, BaseException):
                            logger.debug(
                                f"Daemon status IPC polling error for {folder}: {status_res}"
                            )
                        if isinstance(health_res, dict):
                            health_dict = health_res
                        elif isinstance(health_res, BaseException):
                            logger.debug(
                                f"Daemon health IPC polling error for {folder}: {health_res}"
                            )
                        return {
                            "status": status_dict,
                            "health": health_dict,
                            "alerts": alerts,
                        }

                    results = await asyncio.gather(
                        *(_poll_folder(folder) for folder in candidate_dirs),
                        return_exceptions=True,
                    )
                    for folder, res in zip(candidate_dirs, results, strict=False):
                        if isinstance(res, BaseException):
                            if isinstance(res, asyncio.CancelledError):
                                raise res
                            logger.debug(
                                f"Daemon IPC polling error for {folder}: {res}"
                            )
                            continue
                        if not isinstance(res, dict):
                            continue

                        folder_alerts = res.get("alerts")
                        if isinstance(folder_alerts, list):
                            for entry in folder_alerts:
                                if isinstance(entry, dict):
                                    unread_alerts.append((folder, entry))

                        status_payload = res.get("status")
                        if isinstance(status_payload, dict):
                            if (
                                status_payload.get("is_paused") is True
                                or status_payload.get("status") == "paused"
                            ):
                                has_paused = True
                            elif (
                                status_payload.get("is_running") is True
                                or status_payload.get("status") == "running"
                            ):
                                has_active = True
                            if bool(status_payload.get("is_moving", False)):
                                is_moving = True

                        health_payload = res.get("health")
                        if isinstance(health_payload, dict):
                            raw_health = str(health_payload.get("status", "ok")).lower()
                            last_error = health_payload.get("last_error")
                            queue_full = bool(health_payload.get("queue_full", False))
                            if (
                                raw_health == "degraded"
                                or bool(last_error)
                                or queue_full
                            ):
                                has_degraded = True
                                if degraded_reason is None:
                                    if last_error:
                                        degraded_reason = str(last_error)
                                    elif queue_full:
                                        degraded_reason = "Event queue is full"
                                    else:
                                        degraded_reason = (
                                            "Background daemon reported degraded health"
                                        )
                except (
                    OSError,
                    TimeoutError,
                    ValueError,
                    RuntimeError,
                    KeyError,
                    TypeError,
                ) as e:
                    logger.debug("Daemon IPC polling error (%s)", type(e).__name__)

            if has_active:
                new_state = "active"
            elif has_paused:
                new_state = "paused"
            else:
                new_state = "idle"

            new_health = "degraded" if has_degraded else "ok"
            unread_count = len(unread_alerts)

            announced_keys = getattr(self, "_daemon_announced_alert_keys", None)
            if not isinstance(announced_keys, set):
                announced_keys = set()
                self._daemon_announced_alert_keys = announced_keys

            new_unannounced_alerts: list[tuple[str, dict[str, Any]]] = []
            latest_alert_ts = getattr(self, "_daemon_latest_alert_timestamp", None)
            for folder, entry in unread_alerts:
                ts = str(entry.get("timestamp") or "")
                if ts and (latest_alert_ts is None or ts > latest_alert_ts):
                    latest_alert_ts = ts
                alert_key = (
                    folder,
                    ts,
                    str(entry.get("outcome") or ""),
                    str(entry.get("file_path") or ""),
                )
                if alert_key not in announced_keys:
                    announced_keys.add(alert_key)
                    new_unannounced_alerts.append((folder, entry))
            if len(announced_keys) > 500:
                announced_keys.clear()
                for folder, entry in unread_alerts[-200:]:
                    announced_keys.add(
                        (
                            folder,
                            str(entry.get("timestamp") or ""),
                            str(entry.get("outcome") or ""),
                            str(entry.get("file_path") or ""),
                        )
                    )

            self._daemon_is_moving = is_moving
            prev_state = getattr(self, "_daemon_state", "idle")
            prev_health = getattr(self, "_daemon_health", "ok")
            prev_unread = int(getattr(self, "_daemon_unread_alerts", 0) or 0)
            self._daemon_state = new_state
            self._daemon_health = new_health
            self._daemon_degraded_reason = degraded_reason
            self._daemon_unread_alerts = unread_count
            self._daemon_latest_alert_timestamp = latest_alert_ts

            badge_changed = (
                prev_state != new_state
                or prev_health != new_health
                or prev_unread != unread_count
            )

            if not getattr(self, "_daemon_initialized", False):
                self._daemon_initialized = True
                self.update_status()
                if new_health == "degraded":
                    from app.ui.notifications import sanitize_notification_text

                    clean_reason = sanitize_notification_text(
                        degraded_reason or "Background daemon degraded."
                    )
                    degraded_msg = f"Watchdog daemon degraded: {clean_reason}"
                    self.announce(degraded_msg, priority="assertive")
                    if hasattr(self, "notify"):
                        self.notify(
                            degraded_msg,
                            title="Daemon Degraded",
                            severity="error",
                        )
                elif new_state == "active":
                    self.announce("Watchdog daemon active.", priority="assertive")
                elif new_state == "paused":
                    self.announce("Watchdog daemon paused.", priority="assertive")
            elif badge_changed:
                self.update_status()
                if prev_health != "degraded" and new_health == "degraded":
                    from app.ui.notifications import sanitize_notification_text

                    clean_reason = sanitize_notification_text(
                        degraded_reason or "Background daemon degraded."
                    )
                    degraded_msg = f"Watchdog daemon degraded: {clean_reason}"
                    self.announce(degraded_msg, priority="assertive")
                    if hasattr(self, "notify"):
                        self.notify(
                            degraded_msg,
                            title="Daemon Degraded",
                            severity="error",
                        )
                elif prev_state != new_state:
                    if new_state == "active":
                        self.announce("Watchdog daemon resumed.", priority="assertive")
                    elif new_state == "paused":
                        self.announce("Watchdog daemon paused.", priority="assertive")
                    elif new_state == "idle":
                        self.announce("Watchdog daemon idle.", priority="assertive")

            if new_unannounced_alerts:
                from app.ui.notifications import sanitize_notification_text

                if len(new_unannounced_alerts) == 1:
                    _folder, alert_entry = new_unannounced_alerts[0]
                    outcome = str(alert_entry.get("outcome") or "alert").lower()
                    file_name = (
                        os.path.basename(str(alert_entry.get("file_path") or ""))
                        or os.path.basename(_folder)
                        or "watched folder"
                    )
                    reason = sanitize_notification_text(
                        alert_entry.get("reason") or outcome
                    )
                    toast_msg = sanitize_notification_text(
                        f"Background daemon {outcome} ({file_name}): {reason}"
                    )
                    severity = "error" if outcome in ("error", "failed") else "warning"
                else:
                    q_count = sum(
                        1
                        for _, item in new_unannounced_alerts
                        if str(item.get("outcome") or "").lower() == "quarantined"
                    )
                    err_count = len(new_unannounced_alerts) - q_count
                    parts: list[str] = []
                    if q_count:
                        parts.append(f"{q_count} quarantined")
                    if err_count:
                        parts.append(f"{err_count} error(s)")
                    detail = ", ".join(parts) if parts else "alerts"
                    toast_msg = (
                        f"{len(new_unannounced_alerts)} new background daemon alerts "
                        f"({detail}). Press Ctrl+T to inspect."
                    )
                    severity = "error" if err_count > 0 else "warning"

                self.announce(toast_msg, priority="assertive")
                if hasattr(self, "notify"):
                    self.notify(
                        toast_msg,
                        title="Background Daemon Alert",
                        severity=severity,
                    )
        finally:
            self._daemon_poll_in_flight = False

    def _compute_ai_poll_token(self) -> tuple[Any, ...]:
        """Build an in-memory token of consent, ONNX readiness, and DownloadManager state without disk stat calls."""
        from app.ui.ai_runtime import compute_ai_poll_token

        return compute_ai_poll_token(self)

    def _should_auto_rescan_mock_session(self) -> bool:
        """Return True if an unedited mock/fallback plan can be safely upgraded with active AI embeddings."""
        from app.ui.ai_runtime import should_auto_rescan_mock_session

        return should_auto_rescan_mock_session(self)

    def _trigger_ai_active_rescan_if_eligible(
        self, *, runtime_state: dict[str, Any] | None = None
    ) -> None:
        """Re-scan an unedited mock session when verified AI weights and ONNX Runtime are active."""
        from app.ui.ai_runtime import trigger_ai_active_rescan_if_eligible

        trigger_ai_active_rescan_if_eligible(self, runtime_state=runtime_state)

    def _get_profile_status_badge(self) -> str:
        """Return visual status badge showing the active configuration profile."""
        from app.core.rule_scopes import resolve_profile_display_label

        label = resolve_profile_display_label(getattr(self, "settings", None))
        return f"[Profile: {label}]"

    def _get_ai_status_badge(self) -> str:
        """Return visual AI runtime status badge without blocking the Textual event loop."""
        from app.ui.ai_runtime import (
            _compute_in_memory_ai_state,
            get_model_inspection_coordinator,
        )

        fast_state = _compute_in_memory_ai_state(getattr(self, "settings", None))
        if fast_state is not None:
            state, badge = fast_state
            self._last_ai_state = state
            self._last_ai_badge = badge
            self._last_ai_poll_token = self._compute_ai_poll_token()
            return badge

        if self._last_ai_badge is None:
            cached = get_model_inspection_coordinator().get_cached_ai_runtime_state(
                getattr(self, "settings", None)
            )
            if cached is not None:
                badge = str(cached["badge"])
                self._last_ai_state = str(cached["state"])
                self._last_ai_badge = badge
                return badge

        if getattr(self, "is_mounted", False):
            poll_token = self._compute_ai_poll_token()
            if self._last_ai_badge is None or self._last_ai_poll_token != poll_token:
                self._poll_ai_provisioning_status()

        if self._last_ai_badge is not None:
            return self._last_ai_badge
        return "[AI: Fallback]"

    def _poll_ai_provisioning_status(self) -> None:
        """Poll background model download and verification state to refresh status bar badges."""
        try:
            from app.ui.ai_runtime import poll_ai_provisioning_status

            poll_ai_provisioning_status(self)
        except (
            OSError,
            ValueError,
            RuntimeError,
            ImportError,
            *_UI_QUERY_ERRORS,
        ) as exc:
            logger.debug("AI provisioning status poll error (%s)", type(exc).__name__)

    def _on_ai_consent_changed(self, value: Any = None) -> None:
        """Handle AI_CONSENT_GRANTED setting change notification."""
        self.update_status()
        consent_val = (
            value
            if value is not None
            else getattr(self.settings, "AI_CONSENT_GRANTED", None)
        )
        if consent_val is False or consent_val is None:
            try:
                from app.core.shared_registry import SharedModelRegistry

                SharedModelRegistry.get_instance().unload_all_models()
            except Exception as exc:
                logger.warning(
                    "Failed to unload in-memory AI models after consent revocation: %s",
                    exc,
                    exc_info=True,
                )
                err_msg = (
                    "AI processing disabled, but failed to unload in-memory AI models: "
                    f"{exc}"
                )
                self.announce(err_msg, priority="assertive")
                if hasattr(self, "notify"):
                    self.notify(err_msg, severity="error")
            else:
                self.announce(
                    "AI processing disabled. In-memory AI models unloaded instantly.",
                    priority="high",
                )
        elif consent_val is True:
            self.announce("AI processing enabled.", priority="high")

    def _on_character_shortcuts_changed(self, value: Any = None) -> None:
        """Handle ENABLE_CHARACTER_KEY_SHORTCUTS setting change notification."""
        self.update_status()
        with contextlib.suppress(*_UI_QUERY_ERRORS):
            self.refresh_bindings()

    def _sync_ctrl_z_binding_description(self) -> None:
        """Keep the active Ctrl+Z footer label aligned with staging undo availability."""
        history = getattr(self, "_staging_history", None)
        can_undo = bool(
            history is not None and hasattr(history, "can_undo") and history.can_undo()
        )
        desired = "Undo Edit" if can_undo else "Undo Sort"
        bindings_map = getattr(self, "_bindings", None)
        if bindings_map is None:
            return
        existing = bindings_map.key_to_bindings.get("ctrl+z")
        if not existing:
            return
        updated = [
            replace(binding, description=desired)
            if binding.action == "undo_last_sort" and binding.description != desired
            else binding
            for binding in existing
        ]
        if updated != existing:
            bindings_map.key_to_bindings["ctrl+z"] = updated

    def refresh_bindings(self) -> None:
        """Refresh active bindings after synchronizing dynamic footer descriptions."""
        self._sync_ctrl_z_binding_description()
        super().refresh_bindings()

    def _get_staged_edits_status_badge(self) -> str:
        """Return visual status badge for staged plan edits and redo availability."""
        history = getattr(self, "_staging_history", None)
        undo_count = int(getattr(history, "undo_count", 0) or 0)
        redo_count = int(getattr(history, "redo_count", 0) or 0)
        redo_suffix = f" | Redo: {redo_count}" if redo_count > 0 else ""
        if undo_count > 0:
            word = "edit" if undo_count == 1 else "edits"
            return f"[Staged: {undo_count} {word}{redo_suffix}]"
        pending = getattr(self, "_pending_persistence", None)
        has_pending = bool(
            (
                pending is not None
                and hasattr(pending, "has_pending")
                and pending.has_pending()
            )
            or getattr(self, "_manual_plan_edits", None)
            or getattr(self, "_manual_empty_folders", None)
        )
        if has_pending:
            return f"[Staged: pending{redo_suffix}]"
        if redo_count > 0:
            return f"[Redo: {redo_count}]"
        return ""

    def update_status(self, text: str | None = None) -> None:
        """Update status bar label with current message, truthful AI badge, daemon badge, and profile badge."""
        try:
            if text is not None:
                import re

                badge_token_re = re.compile(
                    r"^(?:\[AI:[^\]]+\]"
                    r"|\[Daemon:(?: Active| Paused| Idle)\]"
                    r"|\[Profile:[^\]]+\]"
                    r"|\[Quarantine:[^\]]+\]"
                    r"|\[Depth[^\]]*\]"
                    r"|\[Staged:[^\]]+\]"
                    r"|\[Redo:[^\]]+\])"
                )

                def _strip_leading_badges(value: str) -> tuple[str, bool]:
                    stripped = value.lstrip()
                    found = False
                    while True:
                        match = badge_token_re.match(stripped)
                        if not match:
                            break
                        found = True
                        stripped = stripped[match.end() :].lstrip()
                    return stripped, found

                lines = str(text).splitlines()
                while lines:
                    remainder, had_badge = _strip_leading_badges(lines[-1])
                    if had_badge and not remainder:
                        lines.pop()
                    else:
                        break
                clean_text, _ = _strip_leading_badges("\n".join(lines))
                self._current_status_text = clean_text
                self._showing_default_start_hint = False
            elif not hasattr(self, "_current_status_text"):
                self._current_status_text = (
                    "Ready. Press [Ctrl+S] to Scan or [Ctrl+B] to select Directory."
                )

            ai_badge = self._get_ai_status_badge()
            self._last_ai_badge = ai_badge
            daemon_badge = self._get_daemon_status_badge()
            profile_badge = self._get_profile_status_badge()
            quarantine_badge = self._get_quarantine_status_badge()
            depth_badge = self._get_depth_status_badge()
            staged_badge = self._get_staged_edits_status_badge()
            sb = self.query_one("#status-bar", Static)
            status_msg = getattr(self, "_current_status_text", "")
            if self._is_narrow_viewport():
                narrow_badges = " ".join(
                    b
                    for b in (
                        quarantine_badge,
                        staged_badge,
                        depth_badge,
                        ai_badge,
                        daemon_badge,
                        profile_badge,
                    )
                    if b
                )
                usable_width = (
                    sb.content_region.width
                    if sb.content_region.width > 0
                    else max(1, self._resolve_viewport_width() - 2)
                )
                if status_msg and narrow_badges:
                    if len(narrow_badges) + 1 + len(status_msg) > usable_width:
                        full_text = f"{status_msg}\n{narrow_badges}"
                    else:
                        full_text = f"{narrow_badges} {status_msg}"
                else:
                    full_text = status_msg or narrow_badges
            else:
                badges = " ".join(
                    b
                    for b in (
                        ai_badge,
                        daemon_badge,
                        profile_badge,
                        quarantine_badge,
                        depth_badge,
                        staged_badge,
                    )
                    if b
                )
                full_text = f"{badges} {status_msg}" if status_msg else badges
            sb.update(full_text)
        except _UI_QUERY_ERRORS:
            return

    def _update_onboarding_cta_visibility(self) -> None:
        """Update visibility of onboarding CTA card vs metadata inspectors based on workspace state."""
        try:
            cta_card = self.query_one("#onboarding-cta-card")
            inspector = self.query_one("#inspector-container")
            ws_state = self.query_one("#onboarding-workspace-state", Static)

            base_dir = getattr(self, "base_dir", "")
            base_dir_text = base_dir if base_dir else "No directory selected"
            ws_state.update(f"Active Workspace: {base_dir_text}")

            current_plan = getattr(self, "plan", {})
            has_plan_files = self._has_file_nodes(
                current_plan
            ) or self._has_folder_nodes(current_plan)
            active_node = getattr(self, "active_tree_node", None)
            has_selected_real_node = False
            if active_node and getattr(active_node, "data", None):
                data = active_node.data
                if isinstance(data, dict) and not data.get("is_empty_state"):
                    has_selected_real_node = True

            show_cta = not has_plan_files and not has_selected_real_node
            cta_card.display = show_cta
            inspector.display = not show_cta
        except _UI_QUERY_ERRORS as e:
            logger.debug(
                "Error updating onboarding CTA visibility (%s)", type(e).__name__
            )

    def _get_active_node(self) -> TreeNode[Any] | None:
        with contextlib.suppress(*_UI_QUERY_ERRORS):
            tree = self.query_one("#plan-tree", Tree)
            if tree.cursor_node and tree.cursor_node.data:
                return tree.cursor_node
            active_node = getattr(self, "active_tree_node", None)
            if active_node is not None and active_node.data:
                return active_node
        return None

    def _clear_manual_plan_edits(self) -> None:
        """Clear cached manual plan edits across workspace switches, sorts, and rollbacks."""
        self._manual_plan_edits.clear()
        self._manual_empty_folders.clear()
        self.selected_paths.clear()
        self.excluded_paths.clear()
        history = getattr(self, "_staging_history", None)
        if history is not None and hasattr(history, "clear"):
            history.clear()
        pending = getattr(self, "_pending_persistence", None)
        if pending is not None and hasattr(pending, "clear"):
            pending.clear()
        self.update_status()
        with contextlib.suppress(RuntimeError, LookupError):
            self.refresh_bindings()

    def _has_pending_staged_edits(self) -> bool:
        """Return True when unexecuted staged plan edits or deferred updates exist."""
        history = getattr(self, "_staging_history", None)
        pending = getattr(self, "_pending_persistence", None)
        return bool(
            (
                history is not None
                and hasattr(history, "can_undo")
                and history.can_undo()
            )
            or (
                pending is not None
                and hasattr(pending, "has_pending")
                and pending.has_pending()
            )
            or getattr(self, "_manual_plan_edits", None)
            or getattr(self, "_manual_empty_folders", None)
        )

    def _is_text_control_focused(self, allow_tree_search: bool = False) -> bool:
        """Check if a text input or selection control currently holds focus."""
        _ = allow_tree_search
        focused = self.focused
        if focused is None or not isinstance(focused, (Input, Select)):
            return False
        if getattr(focused, "id", None) == "palette-input":
            return False
        return True

    def _tree_has_focus(self) -> bool:
        """Return True if the plan tree widget currently holds active focus."""
        try:
            tree = self.query_one("#plan-tree", Tree)
            return bool(tree.has_focus)
        except _UI_QUERY_ERRORS:
            return False

    def check_action(self, action: str, parameters: tuple[object, ...]) -> bool | None:
        """Check whether an action is enabled before dispatching key bindings."""
        focused = self.focused
        if action == "open_command_palette":
            if _is_screen_instance(
                self.screen,
                "app.ui.modals.command_palette",
                "CommandPaletteModal",
            ):
                return False
            if (
                getattr(focused, "id", None) != "tree-search-input"
                and self._is_text_control_focused()
            ):
                return False

        if getattr(focused, "id", None) == "tree-search-input":
            if action in {
                "open_command_palette",
                "toggle_character_shortcuts",
                "focus_search",
                "quit",
            }:
                return super().check_action(action, parameters)
            if action == "open_cheat_sheet" and not (
                parameters and parameters[0] is True
            ):
                return super().check_action(action, parameters)
            return False

        if action == "cancel_active_operation":
            if isinstance(self.screen, ModalScreen):
                return False
            if self._is_text_control_focused():
                return False
            if not self._is_operation_cancellable():
                return False
            return super().check_action(action, parameters)

        if action == "toggle_selection":
            if not self._tree_has_focus():
                return False
            return super().check_action(action, parameters)

        if (
            self._is_character_gated_action(action, parameters)
            and action != "open_cheat_sheet"
            and not self._tree_has_focus()
        ):
            return False

        return super().check_action(action, parameters)

    # --- Actions ---

    def get_active_settings(self, *, fallback_to_global: bool = True) -> Any:
        """Return a folder-scoped settings view for ``base_dir`` when selected."""
        from app.config import resolve_scoped_settings

        if getattr(self, "base_dir", None):
            return resolve_scoped_settings(
                self.settings,
                self.base_dir,
                fallback_to_global=fallback_to_global,
            )
        return self.settings

    def _describe_manual_modifications(self) -> str:
        """Build a short human-readable summary of unsaved manual edits, folders, or locks."""
        parts: list[str] = []
        history = getattr(self, "_staging_history", None)
        n_staged = int(getattr(history, "undo_count", 0) or 0)
        if n_staged:
            parts.append(f"{n_staged} staged {'edit' if n_staged == 1 else 'edits'}")
        n_locks = len(getattr(self, "locked_files", {}) or {})
        if n_locks:
            parts.append(f"{n_locks} locked {'file' if n_locks == 1 else 'files'}")
        n_edits = len(getattr(self, "_manual_plan_edits", {}) or {})
        if n_edits and not n_staged:
            parts.append(f"{n_edits} manual plan {'edit' if n_edits == 1 else 'edits'}")
        n_folders = len(getattr(self, "_manual_empty_folders", set()) or set())
        if n_folders:
            parts.append(
                f"{n_folders} manual {'folder' if n_folders == 1 else 'folders'}"
            )
        pending = getattr(self, "_pending_persistence", None)
        if pending is not None:
            n_ratings = len(getattr(pending, "ratings", {}) or {})
            if n_ratings:
                parts.append(
                    f"{n_ratings} pending {'rating' if n_ratings == 1 else 'ratings'}"
                )
            n_rules = len(getattr(pending, "learned_rules", []) or [])
            if n_rules:
                parts.append(
                    f"{n_rules} pending learned {'rule' if n_rules == 1 else 'rules'}"
                )
        if not parts:
            return "unsaved manual plan modifications"
        return ", ".join(parts)

    def _apply_selected_workspace(
        self, valid_paths: list[str], prev_sources: list[str]
    ) -> None:
        """Apply confirmed workspace roots, resetting per-workspace state when roots change."""
        if valid_paths != prev_sources:
            self.locked_files.clear()
            self._ratings_cache.clear()
            self._clear_manual_plan_edits()
            self.has_critical_errors = False
            self.verification_result = {}
            self.critical_error_paths.clear()
            self.warning_paths.clear()
            self.collision_paths.clear()
        self.source_dirs = valid_paths
        self.base_dir = valid_paths[0]
        self._active_folder_settings = self.get_active_settings()
        self._update_onboarding_cta_visibility()
        self.update_status()
        self.run_worker(self._poll_daemon_status(), name="poll_daemon_on_dir_select")
        msg = f"Selected directory: {', '.join(self.source_dirs)}"
        self.announce(msg)
        self.action_scan_directory()

    def action_select_dir(self) -> None:
        """Open directory selection modal."""
        if self._is_text_control_focused(allow_tree_search=True):
            return

        def on_selected(path: str | list[str] | None) -> None:
            if not path:
                return
            paths = [path] if isinstance(path, str) else list(path)
            valid_paths: list[str] = []
            rejection_err: str | None = None
            for raw_p in paths:
                if not raw_p:
                    continue
                err = DirectorySelectModal._validate_directory_path(
                    raw_p, settings=self.settings
                )
                if err:
                    if rejection_err is None:
                        rejection_err = err
                    continue
                valid_paths.append(os.path.abspath(os.path.expanduser(raw_p)))
            if valid_paths:
                from app.ui.ai_runtime import plan_has_manual_modifications

                prev_sources = [
                    os.path.abspath(p) for p in getattr(self, "source_dirs", []) if p
                ]
                if (
                    valid_paths != prev_sources
                    and not getattr(self, "non_interactive", False)
                    and plan_has_manual_modifications(self)
                ):
                    summary = self._describe_manual_modifications()

                    def _on_confirm_switch(confirmed: bool | None) -> None:
                        if confirmed is True:
                            self._apply_selected_workspace(valid_paths, prev_sources)

                    from app.ui.modals.edit import UnsavedWorkspaceSwitchModal

                    self.push_screen(
                        UnsavedWorkspaceSwitchModal(
                            new_sources=valid_paths,
                            modification_summary=summary,
                        ),
                        _on_confirm_switch,
                    )
                    return

                self._apply_selected_workspace(valid_paths, prev_sources)
            else:
                from app.ui.notifications import notify

                err_msg = rejection_err or f"Target directory does not exist: {path}"
                self.announce(err_msg, priority="assertive")
                notify(err_msg, type="error")

        from app.ui.modals.edit import DirectorySelectModal

        self.push_screen(
            DirectorySelectModal(
                current_dir=self.base_dir,
                source_dirs=getattr(self, "source_dirs", None),
                settings=self.settings,
            ),
            on_selected,
        )

    def _collect_active_daemons(self) -> list[str]:
        """Return candidate watched directories that currently have a live daemon process."""
        candidate_dirs = self._collect_watched_poll_dirs()
        if not candidate_dirs:
            return []
        active: list[str] = []
        try:
            from app.core.ipc import is_process_alive, read_pid_file

            for folder in candidate_dirs:
                pid_info = read_pid_file(folder)
                if pid_info and is_process_alive(pid_info.get("pid", 0)):
                    active.append(folder)
        except Exception:
            logging.debug(
                "Could not inspect active daemons during profile switch",
                exc_info=True,
            )
        return active

    def _apply_switched_profile(self, target_filepath: str) -> None:
        """Flush outgoing settings, load target profile settings, rebind singletons, refresh status, and rescan."""
        from app.config import AppSettings
        from app.core.downloader import DownloadManager
        from app.core.model_registry import SharedModelRegistry
        from app.core.rule_scopes import resolve_profile_display_label

        old_settings = getattr(self, "settings", None)
        outgoing_label = resolve_profile_display_label(old_settings)
        active_daemons = self._collect_active_daemons()
        old_root = getattr(old_settings, "root_settings", old_settings)
        if old_root is not None and hasattr(old_root, "flush"):
            old_root.flush()

        existed = os.path.exists(target_filepath)
        new_settings = AppSettings(filepath=target_filepath)
        if not existed and hasattr(new_settings, "flush"):
            new_settings.flush()

        self.locked_files.clear()
        self._ratings_cache.clear()
        self._clear_manual_plan_edits()
        self.has_critical_errors = False
        self.verification_result = {}
        self.critical_error_paths.clear()
        self.warning_paths.clear()
        self.collision_paths.clear()

        self.settings = new_settings
        self.pipeline = None
        self._active_folder_settings = None
        self._last_ai_poll_token = None

        try:
            SharedModelRegistry.get_instance().rebind_settings(new_settings)
        except Exception:
            logging.debug(
                "Could not rebind SharedModelRegistry on profile switch",
                exc_info=True,
            )
        try:
            DownloadManager.get_instance().rebind_settings(new_settings)
        except Exception:
            logging.debug(
                "Could not rebind DownloadManager on profile switch",
                exc_info=True,
            )

        self.update_status()
        self._poll_ai_provisioning_status()
        self.run_worker(
            self._poll_daemon_status(), name="poll_daemon_on_profile_switch"
        )
        with contextlib.suppress(RuntimeError, LookupError):
            self.refresh_bindings()

        label = resolve_profile_display_label(self.settings)
        if active_daemons:
            daemon_warning = (
                f"Switched configuration profile to '{label}'. "
                f"Warning: {len(active_daemons)} active daemon(s) still use "
                f"'{outgoing_label}' until restarted in Daemon Manager."
            )
            self.announce(daemon_warning, priority="assertive")
            if hasattr(self, "notify"):
                self.notify(daemon_warning, severity="warning")
        else:
            self.announce(
                f"Switched configuration profile to '{label}'.", priority="assertive"
            )
        if getattr(self, "base_dir", None):
            self.action_scan_directory()

    def action_switch_profile(self) -> None:
        """Open configuration profile switcher modal and apply selected profile safely."""
        if self._is_text_control_focused(allow_tree_search=True):
            return

        from app.core.rule_scopes import resolve_profile_display_label
        from app.ui.modals.profile import OPEN_DAEMON_MANAGER_SENTINEL

        active_daemons = self._collect_active_daemons()

        def on_profile_selected(target_path: str | None) -> None:
            if not target_path:
                return
            if target_path == OPEN_DAEMON_MANAGER_SENTINEL:
                self.action_open_daemon_manager()
                return
            target_abs = os.path.abspath(os.path.expanduser(str(target_path)))
            curr_root = getattr(self.settings, "root_settings", self.settings)
            curr_fp = getattr(
                curr_root, "filepath", getattr(curr_root, "_filepath", None)
            )
            curr_abs = (
                os.path.abspath(os.path.expanduser(str(curr_fp))) if curr_fp else ""
            )
            if curr_abs and os.path.normcase(target_abs) == os.path.normcase(curr_abs):
                label = resolve_profile_display_label(self.settings)
                self.announce(f"Already using configuration profile '{label}'.")
                return

            from app.ui.ai_runtime import plan_has_manual_modifications

            if not getattr(
                self, "non_interactive", False
            ) and plan_has_manual_modifications(self):
                summary = self._describe_manual_modifications()
                target_label = resolve_profile_display_label(target_abs)

                def _on_confirm_switch(confirmed: bool | None) -> None:
                    if confirmed is True:
                        self._apply_switched_profile(target_abs)

                from app.ui.modals.edit import UnsavedWorkspaceSwitchModal

                self.push_screen(
                    UnsavedWorkspaceSwitchModal(
                        new_sources=[f"profile '{target_label}'"],
                        modification_summary=summary,
                        escape_label="Keep current profile",
                        mount_announcement=(
                            "Unsaved manual plan modifications detected. "
                            f"Confirm before switching to profile '{target_label}'."
                        ),
                        confirm_announcement=(
                            "Confirmed discarding unsaved plan edits and "
                            f"switching to profile '{target_label}'."
                        ),
                        cancel_announcement=(
                            "Cancelled profile switch; kept unsaved plan edits."
                        ),
                    ),
                    _on_confirm_switch,
                )
                return

            self._apply_switched_profile(target_abs)

        from app.ui.modals.profile import ProfileSwitcherModal

        self.push_screen(
            ProfileSwitcherModal(
                current_settings=self.settings,
                active_daemons=active_daemons,
            ),
            on_profile_selected,
        )

    def action_open_daemon_manager(self) -> None:
        """Open DaemonWatchManagerModal to add, start, pause, resume, stop, and remove watched folders."""
        if self._is_text_control_focused(allow_tree_search=True):
            return

        from app.ui.modals.daemon import DaemonWatchManagerModal

        def _on_dismiss(_res: dict[str, Any] | None = None) -> None:
            latest_ts = getattr(self, "_daemon_latest_alert_timestamp", None)
            if latest_ts:
                self._daemon_alert_ack_timestamp = latest_ts
            if getattr(self, "_daemon_unread_alerts", 0):
                self._daemon_unread_alerts = 0
                self.update_status()
            self.run_worker(self._poll_daemon_status(), exclusive=False)

        self.push_screen(
            DaemonWatchManagerModal(
                settings=self.settings,
                current_dir=getattr(self, "base_dir", None),
            ),
            _on_dismiss,
        )

    async def action_toggle_daemon(self, from_character: bool = False) -> None:
        """Toggle watchdog daemon pause / resume state."""
        if from_character:
            if not self._tree_has_focus() or not self._character_shortcuts_enabled():
                return
        if self._is_text_control_focused(allow_tree_search=True):
            return

        base_dir = getattr(self, "base_dir", None)
        if not base_dir or not os.path.exists(base_dir):
            msg = "No workspace folder selected for daemon monitoring."
            self.announce(msg, priority="assertive")
            if hasattr(self, "notify"):
                self.notify(msg, severity="warning")
            return

        from app.core.ipc import DaemonIPCClient, is_process_alive, read_pid_file

        pid_info = await asyncio.to_thread(read_pid_file, base_dir)
        if not pid_info or not is_process_alive(pid_info.get("pid", 0)):
            self._daemon_state = "idle"
            self.update_status()
            msg = (
                "No background watchdog daemon is running for this workspace. "
                "Press Ctrl+T to open the Daemon Manager."
            )
            self.announce(msg, priority="assertive")
            if hasattr(self, "notify"):
                self.notify(msg, severity="warning")
            return

        client = DaemonIPCClient(base_dir)
        try:
            current_state = getattr(self, "_daemon_state", "idle")
            if current_state == "paused":
                await client.send_command("resume", timeout=2.0)
                self._daemon_state = "active"
                self.update_status()
                msg = "Watchdog daemon resumed."
                self.announce(msg, priority="assertive")
                if hasattr(self, "notify"):
                    self.notify(msg)
            elif current_state == "active":
                await client.send_command("pause", timeout=2.0)
                self._daemon_state = "paused"
                self.update_status()
                msg = "Watchdog daemon paused."
                self.announce(msg, priority="assertive")
                if hasattr(self, "notify"):
                    self.notify(msg)
            else:
                status_res = await client.send_command("status", timeout=2.0)
                if (
                    status_res.get("is_paused") is True
                    or status_res.get("status") == "paused"
                ):
                    await client.send_command("resume", timeout=2.0)
                    self._daemon_state = "active"
                    self.update_status()
                    msg = "Watchdog daemon resumed."
                    self.announce(msg, priority="assertive")
                    if hasattr(self, "notify"):
                        self.notify(msg)
                else:
                    await client.send_command("pause", timeout=2.0)
                    self._daemon_state = "paused"
                    self.update_status()
                    msg = "Watchdog daemon paused."
                    self.announce(msg, priority="assertive")
                    if hasattr(self, "notify"):
                        self.notify(msg)
        except (
            OSError,
            TimeoutError,
            ValueError,
            RuntimeError,
            KeyError,
            TypeError,
        ) as e:
            logger.warning(f"Failed to communicate with daemon: {e}")
            err_msg = f"Failed to communicate with daemon: {e}"
            self.announce(err_msg, priority="assertive")
            if hasattr(self, "notify"):
                self.notify(err_msg, severity="error")

    def action_generate_sample_corpus(self, open_modal: bool = False) -> None:
        """Generate sample document corpus in active workspace directory, or launch interactive playground modal."""
        if self._is_text_control_focused():
            return

        target_dir = self._sample_dataset_dir(self.base_dir or os.getcwd())

        if open_modal:
            from app.ui.modals.sample_playground import SamplePlaygroundModal

            self.push_screen(
                SamplePlaygroundModal(self.settings, target_dir=target_dir)
            )
            return

        from app.core.sample_corpus import generate_sample_corpus

        try:
            try:
                generate_sample_corpus(target_dir, overwrite=False)
                self.announce(f"Generated sample dataset in {target_dir}.")
            except FileExistsError:
                self.announce(f"Using the existing sample dataset in {target_dir}.")
        except (OSError, ValueError, RuntimeError, SortifyBaseError) as exc:
            logger.error(f"Error generating sample dataset: {exc}")
            self.announce(f"Failed to generate sample dataset: {exc}")
            return
        self._clear_manual_plan_edits()
        self.base_dir = target_dir
        self.source_dirs = [target_dir]
        self.action_scan_directory()

    SAMPLE_DATASET_DIRNAME = "sortify-sample-dataset"

    def _sample_dataset_dir(self, folder: str) -> str:
        """Pick where [G] writes sample files without mixing them into user files.

        An empty folder (or the sample folder itself) is used as is; any other
        folder gets a dedicated ``sortify-sample-dataset`` subfolder.
        """
        from app.core.sample_corpus import resolve_sample_dataset_dir

        return resolve_sample_dataset_dir(folder)

    def action_open_settings(self) -> None:
        """Open settings modal screen."""
        if self._is_text_control_focused(allow_tree_search=True):
            return

        def on_saved(res: dict[str, Any] | None) -> None:
            if not res:
                return
            import copy

            from pydantic import ValidationError

            settings_keys_list = [
                "PROTECTED_PATHS",
                "IGNORED_DIRS",
                "IGNORED_EXTENSIONS",
                "PROTECT_PROJECT_DIRS",
                "RESPECT_SORTIFYIGNORE",
                "WATCH_DIRECTORIES",
                "MAX_WORKERS",
                "MAX_FOLDERS",
                "MAX_DEPTH",
                "MAX_FEATURES",
                "COHERENCE_THRESHOLD",
                "SNAPSHOT_RETENTION_DAYS",
                "MODEL_THREADS",
                "VISION_ENGINE",
                "OCR_LANGUAGES",
                "OCR_GPU_ENABLED",
                "VISUAL_TIMEOUT",
                "IMAGE_MAX_DIMENSION",
                "AUDIO_GPU_ENABLED",
                "AUDIO_MAX_WORKERS",
                "TABULAR_MAX_SHEETS",
                "TABULAR_MAX_ROWS",
                "TABULAR_MAX_CHARACTERS",
                "SORTING_STRATEGY",
                "AI_ASSISTED_NAMING",
                "CLINICAL_SMART_RENAMING",
                "CONTEXTUAL_RENAMING",
                "SPEAK_ANNOUNCEMENTS",
                "ENABLE_CHARACTER_KEY_SHORTCUTS",
                "PDF_TEXT_DENSITY_THRESHOLD",
                "CONFLICT_POLICY",
                "MOVE_ERROR_POLICY",
                "DUPLICATE_ACTION",
                "DETECT_ORIGINAL_BY",
                "CLEANUP_EMPTY_FOLDERS",
                "PRESERVE_HIERARCHY",
                "SCAN_MAX_DEPTH",
                "AUTO_QUARANTINE_RATINGS",
                "QUARANTINE_DIR_NAME",
                "RENAME_PATTERN",
                "AI_CONSENT_GRANTED",
            ]
            current_max_deb = float(getattr(self.settings, "MAX_DEBOUNCE_DELAY", 5.0))
            incoming_max_deb = res.get("MAX_DEBOUNCE_DELAY")
            if (
                isinstance(incoming_max_deb, (int, float))
                and float(incoming_max_deb) >= current_max_deb
            ):
                settings_keys_list.extend(["MAX_DEBOUNCE_DELAY", "DEBOUNCE_DELAY"])
            else:
                settings_keys_list.extend(["DEBOUNCE_DELAY", "MAX_DEBOUNCE_DELAY"])
            settings_keys = tuple(settings_keys_list)
            settings_obj: Any = self.settings
            prior_values: dict[str, Any] = {
                key: copy.deepcopy(getattr(settings_obj, key))
                for key in settings_keys
                if key in res and hasattr(settings_obj, key)
            }
            had_save_timer = getattr(settings_obj, "_save_timer", None) is not None
            prior_transient = copy.deepcopy(
                getattr(settings_obj, "_transient_values", None)
            )
            prior_env_keys = (
                set(getattr(settings_obj, "_env_sourced_keys", ()))
                if hasattr(settings_obj, "_env_sourced_keys")
                else None
            )
            prior_has_val_errors = getattr(
                settings_obj, "_has_validation_errors", False
            )
            prior_val_errors = copy.deepcopy(
                getattr(settings_obj, "_validation_errors", None)
            )

            validation_errors: list[str] = []
            model_obj = getattr(settings_obj, "_settings_model", None)
            prior_fields_set = (
                set(getattr(model_obj, "model_fields_set", set()) or set())
                if model_obj is not None
                else None
            )
            if model_obj is not None and hasattr(model_obj, "model_copy"):
                candidate_model = model_obj.model_copy(deep=True)
                for key in settings_keys:
                    if key not in res or not hasattr(candidate_model, key):
                        continue
                    try:
                        setattr(candidate_model, key, res[key])
                    except ValidationError as exc:
                        logger.warning(
                            "Settings validation failed for %s: %s",
                            key,
                            exc,
                            exc_info=True,
                        )
                        first_err = (
                            exc.errors()[0].get("msg", str(exc))
                            if exc.errors()
                            else str(exc)
                        )
                        validation_errors.append(f"{key}: {first_err}")
                    except ValueError as exc:
                        logger.warning(
                            "Settings validation failed for %s: %s",
                            key,
                            exc,
                            exc_info=True,
                        )
                        validation_errors.append(f"{key}: {exc}")

            applied_keys: list[str] = []
            if not validation_errors:
                for key in settings_keys:
                    if key not in res:
                        continue
                    if (
                        key == "AI_CONSENT_GRANTED"
                        and validation_errors
                        and isinstance(res[key], bool)
                    ):
                        continue
                    try:
                        setattr(self.settings, key, res[key])
                        applied_keys.append(key)
                    except ValidationError as exc:
                        logger.warning(
                            "Settings validation failed for %s: %s",
                            key,
                            exc,
                            exc_info=True,
                        )
                        first_err = (
                            exc.errors()[0].get("msg", str(exc))
                            if exc.errors()
                            else str(exc)
                        )
                        validation_errors.append(f"{key}: {first_err}")
                    except ValueError as exc:
                        logger.warning(
                            "Settings validation failed for %s: %s",
                            key,
                            exc,
                            exc_info=True,
                        )
                        validation_errors.append(f"{key}: {exc}")

            if validation_errors:
                notify_fn = getattr(settings_obj, "_notify_observers", None)
                for key in reversed(applied_keys):
                    if key not in prior_values:
                        continue
                    if model_obj is not None and hasattr(model_obj, key):
                        cur_val = getattr(model_obj, key, None)
                        setattr(model_obj, key, prior_values[key])
                        if cur_val != prior_values[key] and callable(notify_fn):
                            notify_fn(key, prior_values[key])
                    else:
                        setattr(self.settings, key, prior_values[key])

                if prior_transient is not None and hasattr(
                    settings_obj, "_transient_values"
                ):
                    settings_obj._transient_values = prior_transient
                if prior_env_keys is not None and hasattr(
                    settings_obj, "_env_sourced_keys"
                ):
                    settings_obj._env_sourced_keys = prior_env_keys
                if hasattr(settings_obj, "_has_validation_errors"):
                    settings_obj._has_validation_errors = prior_has_val_errors
                if prior_val_errors is not None and hasattr(
                    settings_obj, "_validation_errors"
                ):
                    settings_obj._validation_errors = prior_val_errors
                if (
                    prior_fields_set is not None
                    and model_obj is not None
                    and hasattr(model_obj, "model_fields_set")
                ):
                    model_obj.model_fields_set.clear()
                    model_obj.model_fields_set.update(prior_fields_set)
                if not had_save_timer:
                    pending_timer = getattr(settings_obj, "_save_timer", None)
                    if pending_timer is not None:
                        pending_timer.cancel()
                        settings_obj._save_timer = None
                    cancel_fn = getattr(settings_obj, "_cancel_file_timer", None)
                    filepath_val = getattr(settings_obj, "_filepath", None)
                    if callable(cancel_fn) and isinstance(filepath_val, str):
                        cancel_fn(filepath_val)

                err_msg = f"Settings error: Failed to save settings ({'; '.join(validation_errors)})."
                self.update_status()
                self.announce(err_msg, priority="assertive")
                if hasattr(self, "notify"):
                    self.notify(err_msg, severity="error")
                return

            if (
                "MOVE_ERROR_POLICY" in res
                and model_obj is not None
                and hasattr(model_obj, "model_fields_set")
            ):
                model_obj.model_fields_set.add("MOVE_ERROR_POLICY")

            if hasattr(self.settings, "_save"):
                self.settings._save()
            self.update_status()
            from app.config import DAEMON_RESTART_REQUIRED_KEYS

            restart_keys = [
                key
                for key in applied_keys
                if key in DAEMON_RESTART_REQUIRED_KEYS
                and key in prior_values
                and getattr(self.settings, key, None) != prior_values[key]
            ]
            if restart_keys:
                keys_str = ", ".join(restart_keys)
                self.announce(
                    f"Settings updated and saved. Restart any running daemon for {keys_str} changes to take effect."
                )
            else:
                self.announce("Settings updated and saved.")
            if self.base_dir:
                self.action_scan_directory()

        from app.ui.modals.settings import SettingsModal

        self.push_screen(SettingsModal(self.settings), on_saved)

    def action_open_extraction_preview(self) -> None:
        """Open document extraction preview modal for active or selected supported file [Ctrl+X]."""
        if self._is_text_control_focused(allow_tree_search=True):
            return

        from app.core.extractor_strategies import registry

        def _resolve_supported_path(
            raw_fp: Any, src_root: str | None = None
        ) -> str | None:
            if not raw_fp:
                return None
            fp_str = str(raw_fp)
            if "::" in fp_str and not os.path.exists(fp_str):
                s_root, rel_part = fp_str.split("::", 1)
                fp_str = os.path.join(s_root, rel_part)
            ext = os.path.splitext(fp_str)[1].lower()
            if not ext or not registry.is_supported(ext):
                return None
            if not os.path.isabs(fp_str):
                eff_root = src_root or self.base_dir
                if eff_root:
                    cand = os.path.join(eff_root, fp_str)
                    if os.path.exists(cand):
                        return cand
            return fp_str

        preview_path: str | None = None

        active_node = self._get_active_node()
        if active_node and active_node.data:
            data = active_node.data
            if data.get("is_file"):
                info_dict = (
                    data.get("info") if isinstance(data.get("info"), dict) else {}
                )
                fp = (
                    data.get("filepath")
                    or info_dict.get("src_path")
                    or info_dict.get("path")
                    or info_dict.get("source_path")
                    or data.get("key")
                )
                preview_path = _resolve_supported_path(
                    fp, src_root=info_dict.get("source_root")
                )

        if not preview_path:
            target_files = self._get_target_file_infos()
            for tf in target_files:
                fp = (
                    tf.get("src_path")
                    or tf.get("path")
                    or tf.get("filepath")
                    or tf.get("source_path")
                )
                resolved = _resolve_supported_path(fp, src_root=tf.get("source_root"))
                if resolved:
                    preview_path = resolved
                    break

        if not preview_path:
            self.announce(
                "Please select a supported document to preview extracted text [Ctrl+X]."
            )
            return

        def on_preview_closed(saved_val: int | None) -> None:
            if saved_val is not None:
                self.announce(
                    f"Updated extraction density threshold to {saved_val}. Rescanning workspace..."
                )
                if hasattr(self, "action_scan_directory"):
                    self.action_scan_directory()

        from app.ui.modals.reports import ExtractionPreviewModal

        self.push_screen(
            ExtractionPreviewModal(
                preview_path,
                self.settings,
                db=self.db,
                base_dir=self.base_dir,
            ),
            on_preview_closed,
        )

    def _resolve_external_launch_path(self) -> str | None:
        """Resolve a single file or folder path from the active node or first selected item."""

        def _normalize_path(raw_fp: Any, src_root: str | None = None) -> str | None:
            if not raw_fp:
                return None
            fp_str = str(raw_fp).strip()
            if not fp_str:
                return None
            if "::" in fp_str and not os.path.exists(fp_str):
                s_root, rel_part = fp_str.split("::", 1)
                fp_str = os.path.join(s_root, rel_part)
            if not os.path.isabs(fp_str):
                eff_root = src_root or self.base_dir
                if eff_root:
                    fp_str = os.path.join(eff_root, fp_str)
            return os.path.abspath(fp_str)

        active_node = self._get_active_node()
        if active_node and isinstance(active_node.data, dict):
            data = active_node.data
            if data.get("is_file"):
                info_dict = (
                    data.get("info") if isinstance(data.get("info"), dict) else {}
                )
                fp = (
                    data.get("filepath")
                    or info_dict.get("src_path")
                    or info_dict.get("path")
                    or info_dict.get("source_path")
                    or data.get("key")
                )
                resolved = _normalize_path(fp, src_root=info_dict.get("source_root"))
                if resolved:
                    return resolved
            elif not data.get("is_empty_state"):
                folder_fp = (
                    data.get("filepath") or data.get("folder") or data.get("key")
                )
                resolved = _normalize_path(folder_fp)
                if resolved:
                    return resolved

        target_files = self._get_target_file_infos()
        for tf in target_files:
            fp = (
                tf.get("src_path")
                or tf.get("path")
                or tf.get("filepath")
                or tf.get("source_path")
            )
            resolved = _normalize_path(fp, src_root=tf.get("source_root"))
            if resolved:
                return resolved

        if active_node is not None and not active_node.data and self.base_dir:
            return os.path.abspath(self.base_dir)

        return None

    def action_open_selected_file(self, from_character: bool = False) -> None:
        """Open the focused or first selected file/folder in its default OS application [o]."""
        if from_character:
            if not self._tree_has_focus() or not self._character_shortcuts_enabled():
                return
        if self._is_text_control_focused(allow_tree_search=True):
            return

        target_path = self._resolve_external_launch_path()
        if not target_path:
            self.announce("No file or folder selected to open.", priority="assertive")
            return

        from app.core.os_launcher import open_path_externally

        result = open_path_externally(target_path)
        self.announce(
            result.message,
            priority="polite" if result.ok else "assertive",
        )

    def action_reveal_selected_file(self, from_character: bool = False) -> None:
        """Reveal the focused or first selected file/folder in the system file manager [O]."""
        if from_character:
            if not self._tree_has_focus() or not self._character_shortcuts_enabled():
                return
        if self._is_text_control_focused(allow_tree_search=True):
            return

        target_path = self._resolve_external_launch_path()
        if not target_path:
            self.announce(
                "No file or folder selected to reveal in file manager.",
                priority="assertive",
            )
            return

        from app.core.os_launcher import reveal_path_in_file_manager

        result = reveal_path_in_file_manager(target_path)
        self.announce(
            result.message,
            priority="polite" if result.ok else "assertive",
        )

    def action_open_command_palette(self) -> None:
        """Open command palette overlay modal [Ctrl+K]."""
        focused_id = getattr(self.focused, "id", None)
        if focused_id != "tree-search-input" and self._is_text_control_focused():
            return

        def on_command_selected(cmd: "PaletteCommand | None") -> None:
            with contextlib.suppress(*_UI_QUERY_ERRORS):
                self.query_one("#plan-tree", Tree).focus()
            if not cmd or not cmd.action_name:
                return
            handler = getattr(self, cmd.action_name, None)
            if callable(handler):
                args = cmd.action_args
                kwargs = cmd.action_kwargs
                if inspect.iscoroutinefunction(handler):
                    self.run_worker(handler(*args, **kwargs))
                else:
                    res = handler(*args, **kwargs)
                    if inspect.iscoroutine(res):
                        self.run_worker(res)
            else:
                self.announce(
                    f"Action '{cmd.action_name}' is not supported.",
                    priority="assertive",
                )

        from app.ui.modals.command_palette import CommandPaletteModal

        self.push_screen(
            CommandPaletteModal(catalog=build_palette_commands(app=self)),
            on_command_selected,
        )

    def action_open_active_rules(self) -> None:
        """Open active rule manager modal screen [Ctrl+R]."""
        if self._is_text_control_focused(allow_tree_search=True):
            return

        def on_rules_closed(mutated: bool | None = None) -> None:
            with contextlib.suppress(*_UI_QUERY_ERRORS):
                self.query_one("#plan-tree", Tree).focus()
            if mutated:
                self.update_status()
                if self.base_dir:
                    self.action_scan_directory()

        from app.ui.modals.rules import ActiveRuleManagerModal

        focused_ctx = self._resolve_focused_file_explain_context()
        initial_test_file: str | None = None
        initial_plan_node_info: dict[str, Any] | None = None
        if focused_ctx is not None:
            initial_test_file = (
                str(focused_ctx.get("rel_path") or focused_ctx.get("key") or "").strip()
                or None
            )
            if focused_ctx.get("source_root") and initial_test_file:
                eff_base = str(self.base_dir or "")
                s_root = str(focused_ctx["source_root"])
                if eff_base and os.path.normpath(s_root) != os.path.normpath(eff_base):
                    initial_test_file = f"{s_root}::{initial_test_file}"
            raw_info = focused_ctx.get("info")
            if isinstance(raw_info, dict) and raw_info:
                initial_plan_node_info = dict(raw_info)

        self.push_screen(
            ActiveRuleManagerModal(
                self.get_active_settings(),
                initial_test_file=initial_test_file,
                initial_plan_node_info=initial_plan_node_info,
            ),
            on_rules_closed,
        )

    def action_open_template_gallery(self) -> None:
        """Open starter rule template gallery modal screen."""
        if self._is_text_control_focused(allow_tree_search=True):
            return

        def on_gallery_closed(_res: Any = None) -> None:
            with contextlib.suppress(*_UI_QUERY_ERRORS):
                self.query_one("#plan-tree", Tree).focus()

        from app.ui.modals.rules import TemplateGalleryModal

        self.push_screen(
            TemplateGalleryModal(self.get_active_settings()), on_gallery_closed
        )

    def action_export_rules(self) -> None:
        """Open active rule export modal screen."""
        if self._is_text_control_focused(allow_tree_search=True):
            return

        def on_export_closed(_res: Any = None) -> None:
            with contextlib.suppress(*_UI_QUERY_ERRORS):
                self.query_one("#plan-tree", Tree).focus()

        from app.ui.modals.rules import ExportRulesModal

        self.push_screen(ExportRulesModal(self.get_active_settings()), on_export_closed)

    def action_import_rules(self) -> None:
        """Open external rule import modal screen."""
        if self._is_text_control_focused(allow_tree_search=True):
            return

        def on_import_closed(result: Any = None) -> None:
            if result is not None:
                self.update_status()
                if self.base_dir:
                    self.action_scan_directory()
            with contextlib.suppress(*_UI_QUERY_ERRORS):
                self.query_one("#plan-tree", Tree).focus()

        from app.ui.modals.rules import RuleImportModal

        self.push_screen(RuleImportModal(self.get_active_settings()), on_import_closed)

    action_browse_rule_templates = action_open_template_gallery
    action_open_export_rules = action_export_rules
    action_open_rule_import = action_import_rules
    action_open_import_rules = action_import_rules

    def action_open_model_manager(self) -> None:
        """Open model manager modal screen."""
        if self._is_text_control_focused(allow_tree_search=True):
            return

        def on_model_manager_closed(result: dict[str, Any] | None = None) -> None:
            if isinstance(result, dict) and result.get("changed"):
                self.update_status()
                if self.base_dir:
                    self.action_scan_directory()

        from app.ui.modals.models import ModelManagerModal

        self.push_screen(ModelManagerModal(self.settings), on_model_manager_closed)

    def action_open_wizard(self) -> None:
        """Open model onboarding wizard modal screen."""
        if self._is_text_control_focused(allow_tree_search=True):
            return
        if _is_screen_instance(self.screen, "app.ui.modals.wizard", "WizardModal"):
            return
        from app.ui.modals.wizard import WizardModal

        self.push_screen(WizardModal(self.settings, current_dir=self.base_dir))

    def action_open_cro_forensic(self) -> None:
        """Open CRO multi-study forensic ingestion modal screen."""
        if self._is_text_control_focused(allow_tree_search=True):
            return
        from app.core.plugin_registry import PluginRegistry

        reg = PluginRegistry.get_instance()
        reg.load_plugins_from_settings(self.settings)
        view_cls = reg.get_tui_view("cro_forensic")
        if view_cls:
            self.push_screen(view_cls(self.settings, base_dir=self.base_dir))
        else:
            self.announce("CRO Forensic ingestion plugin is not enabled.")

    def action_open_cheat_sheet(self, from_character: bool | None = None) -> None:
        """Open keyboard shortcut cheat sheet modal screen."""
        if from_character is True:
            if (
                self._is_character_input_focused()
                or not self._character_shortcuts_enabled()
            ):
                return
        elif from_character is None:
            if self._is_text_control_focused(allow_tree_search=True):
                return
        if _is_screen_instance(
            self.screen, "app.ui.modals.help", "ShortcutCheatSheetModal"
        ):
            return
        from app.ui.modals.help import ShortcutCheatSheetModal

        self.push_screen(ShortcutCheatSheetModal())

    def action_open_troubleshooting_guide(self, anchor: str | None = None) -> None:
        """Open the offline searchable troubleshooting guide modal screen."""
        if _is_screen_instance(
            self.screen, "app.ui.modals.help", "TroubleshootingHelpModal"
        ):
            return
        from app.ui.modals.help import TroubleshootingHelpModal

        self.push_screen(TroubleshootingHelpModal(anchor=anchor))

    def action_run_diagnostics_doctor(self) -> None:
        """Open troubleshooting help with the Live System Health panel focused."""
        if _is_screen_instance(
            self.screen, "app.ui.modals.help", "TroubleshootingHelpModal"
        ):
            refresh_fn = getattr(self.screen, "action_refresh_health", None)
            if callable(refresh_fn):
                refresh_fn()
            return
        from app.ui.modals.help import TroubleshootingHelpModal

        self.push_screen(TroubleshootingHelpModal(focus_health=True))

    async def action_export_diagnostics(self) -> str | None:
        """Export scrubbed diagnostic logs to a secure ``0o600`` file."""
        if getattr(self, "_diagnostics_export_in_flight", False):
            return None
        self._diagnostics_export_in_flight = True
        try:
            from app.core.diagnostics import export_scrubbed_diagnostics

            extra_context: dict[str, Any] = {}
            if getattr(self, "base_dir", None):
                extra_context["base_dir"] = str(self.base_dir)
            result = await asyncio.to_thread(
                export_scrubbed_diagnostics,
                settings=self.settings,
                event_title="TUI Diagnostics Export",
                extra_context=extra_context or None,
            )
        except OSError as exc:
            err_msg = f"Failed to export diagnostics: {exc}"
            self.notify(err_msg, severity="error")
            self.announce(err_msg, priority="assertive")
            return None
        finally:
            self._diagnostics_export_in_flight = False
        msg = f"Exported scrubbed diagnostics: {result.output_path}"
        self.notify(msg, severity="information")
        self.announce(msg)
        return result.output_path

    def action_toggle_character_shortcuts(self) -> None:
        """Toggle single-character keyboard shortcuts preference [Ctrl+Alt+K]."""
        current = self._character_shortcuts_enabled()
        new_val = not current
        self.settings.ENABLE_CHARACTER_KEY_SHORTCUTS = new_val
        if hasattr(self.settings, "_save"):
            self.settings._save()
        state_str = "enabled" if new_val else "disabled"
        self.announce(f"Character key shortcuts {state_str}.", priority="polite")
        self.update_status()
        with contextlib.suppress(*_UI_QUERY_ERRORS):
            self.refresh_bindings()

    def action_open_dropzone(
        self,
        initial_paths: list[str] | None = None,
        force: bool = False,
        initial_dest_dir: str | None = None,
    ) -> None:
        """Open floating dropzone overlay modal screen."""
        if not force and self._is_text_control_focused(allow_tree_search=True):
            return

        def on_drop_done(res: dict[str, Any] | None) -> None:
            if not res:
                return
            if res.get("session_id"):
                self._last_drop_session_id = str(res["session_id"])
            cnt = int(res.get("processed_count", 0) or 0)
            failed_items = list(res.get("failed_items") or [])
            failed_files = int(
                res.get("failed_files", res.get("failed_count", len(failed_items))) or 0
            )
            if failed_files == 0 and failed_items:
                failed_files = len(failed_items)
            raw_status = res.get("status")
            if raw_status:
                status = str(raw_status).lower()
            elif failed_files > 0 and cnt == 0:
                status = "failed"
            elif failed_files > 0:
                status = "partial"
            else:
                status = "success"

            dest_used = res.get("destination_dir")
            if dest_used and not self.base_dir and os.path.isdir(dest_used):
                self.base_dir = dest_used
                if not self.source_dirs:
                    self.source_dirs = [dest_used]

            from app.ui.notifications import notify, sanitize_notification_text

            if status == "failed" or (failed_files > 0 and cnt == 0):
                msg = sanitize_notification_text(
                    f"DropZone triage failed: {failed_files} item(s) could not be moved."
                )
                notify(msg, type="error", caption="DropZone Failed")
                self.announce(msg, priority="assertive")
            elif status == "partial" or failed_files > 0:
                msg = sanitize_notification_text(
                    f"DropZone triage partially completed: {cnt} item(s) organized, "
                    f"{failed_files} item(s) failed."
                )
                notify(msg, type="warning", caption="DropZone Partial Failure")
                self.announce(msg, priority="assertive")
            else:
                self.announce(f"DropZone triage finished: {cnt} item(s) organized.")

            if cnt > 0:
                scan_dir = dest_used or self.base_dir
                if scan_dir and os.path.exists(scan_dir) and self.base_dir:
                    if os.path.normcase(os.path.abspath(scan_dir)) == os.path.normcase(
                        os.path.abspath(self.base_dir)
                    ):
                        self.action_scan_directory()

        from app.ui.modals.drop_zone import DropZoneModal

        self.push_screen(
            DropZoneModal(
                settings=self.settings,
                base_dir=self.base_dir,
                initial_paths=initial_paths,
                initial_dest_dir=initial_dest_dir,
            ),
            on_drop_done,
        )

    def action_export_simulation_report(self) -> None:
        """Trigger dry-run simulation report export modal screen."""
        if self._is_text_control_focused(allow_tree_search=True):
            return
        if not self.plan or not self.base_dir:
            self.announce("No plan available to export. Run [Ctrl+S] Scan first.")
            return

        default_out = str(Path(self.base_dir) / "simulation_report.html")

        def handle_export_modal_result(result: tuple[str, str] | None) -> None:
            if not result:
                return
            export_path, report_format = result
            try:
                from app.core.simulation_exporter import SimulationExporter

                conflict_pol = str(
                    getattr(self.settings, "CONFLICT_POLICY", "skip") or "skip"
                )
                exporter = SimulationExporter(
                    self.plan,
                    self.base_dir,
                    conflict_policy=conflict_pol,
                )
                if report_format == "json":
                    exporter.export_json(export_path)
                else:
                    exporter.export_html(export_path)

                self.announce(f"Simulation report exported to '{export_path}'.")
            except (
                OSError,
                ValueError,
                TypeError,
                RuntimeError,
                SortifyBaseError,
            ) as e:
                logger.error(f"Error exporting simulation report: {e}")
                self.announce(f"Export error: {e}")

        from app.ui.modals.reports import ExportReportModal

        self.push_screen(
            ExportReportModal(default_path=default_out, default_format="html"),
            handle_export_modal_result,
        )

    def action_export_report(self) -> None:
        """Alias for action_export_simulation_report."""
        self.action_export_simulation_report()

    def action_open_history(self) -> None:
        """Trigger session history view and audit log export modal screen."""
        if self._is_text_control_focused(allow_tree_search=True):
            return
        from app.ui.modals.session import HistoryModal

        modal = HistoryModal(base_dir=self.base_dir)

        def handle_history_modal_result(result: dict[str, Any] | None) -> None:
            if not result:
                return
            has_mutations = bool(result.get("has_mutations"))
            should_export = bool(
                result.get("session_id") and result.get("action") != "cancel"
            )

            if should_export:
                session_id = str(result["session_id"])
                fmt = str(result.get("format") or "csv")
                output_path = str(result.get("output_path") or "").strip()
                if not output_path:
                    from app.config import get_app_dir

                    output_path = str(
                        Path(get_app_dir()) / "exports" / f"audit_log.{fmt.lower()}"
                    )

                selected_base_dir: str | None = self.base_dir or None
                if not selected_base_dir and session_id not in ("none", "all"):
                    for sess_item in modal.sessions:
                        if sess_item.get("session_id") == session_id:
                            raw_bdir = sess_item.get("base_dir")
                            if raw_bdir:
                                selected_base_dir = str(raw_bdir)
                            break

                self._audit_export_generation += 1
                generation = self._audit_export_generation
                self.announce(
                    f"Exporting audit log ({fmt.upper()}) to '{output_path}'..."
                )
                self._run_audit_export_worker(
                    generation=generation,
                    output_path=output_path,
                    session_id=session_id
                    if session_id not in ("none", "all")
                    else None,
                    fmt=fmt,
                    selected_base_dir=selected_base_dir,
                )

            if has_mutations:
                self._rescan_after_undo_mutation()

        self.push_screen(
            modal,
            handle_history_modal_result,
        )

    @work(thread=True, exclusive=True, group="audit-export")
    def _run_audit_export_worker(
        self,
        *,
        generation: int,
        output_path: str,
        session_id: str | None,
        fmt: str,
        selected_base_dir: str | None,
    ) -> None:
        """Export session audit logs off the Textual event loop."""
        from app.core.db_conn import DB_ERRORS

        try:
            from app.core.services import acquire_services

            with acquire_services() as services:
                export_res = services.history.export_audit_log(
                    output_path=output_path,
                    session_id=session_id,
                    format=fmt,
                    base_dir=selected_base_dir,
                )
        except (
            OSError,
            ValueError,
            TypeError,
            RuntimeError,
            SortifyBaseError,
            *DB_ERRORS,
        ) as e:
            logger.error(f"Error exporting audit log from TUI: {e}")
            if not self.is_running:
                return
            with contextlib.suppress(
                RuntimeError, LookupError, ScreenStackError, NoScreen
            ):
                self.call_from_thread(self._on_audit_export_error, generation, str(e))
            return

        if not self.is_running:
            return
        cnt = int(export_res.get("count", 0))
        out_p = str(export_res.get("output_path", output_path))
        with contextlib.suppress(RuntimeError, LookupError, ScreenStackError, NoScreen):
            self.call_from_thread(
                self._on_audit_export_success, generation, fmt, out_p, cnt
            )

    def _on_audit_export_success(
        self,
        generation: int,
        fmt: str,
        out_path: str,
        count: int,
    ) -> None:
        """Report completed audit log export on the UI thread."""
        if not self.is_running or generation != self._audit_export_generation:
            return
        msg = f"Audit log exported ({fmt.upper()}) to '{out_path}' ({count} records)."
        self.announce(msg)
        from app.ui.notifications import notify

        notify(msg, type="info")

    def _on_audit_export_error(self, generation: int, error_text: str) -> None:
        """Report failed audit log export on the UI thread."""
        if not self.is_running or generation != self._audit_export_generation:
            return
        self.announce(f"Export error: {error_text}")
        from app.ui.notifications import notify

        notify(f"Export error: {error_text}", type="error")

    def action_undo_plan_edit(self) -> None:
        """Undo the most recent staged plan edit in memory without touching disk."""
        if self._is_text_control_focused(allow_tree_search=True):
            return
        if self._announce_if_busy("undo a staged plan edit"):
            return
        entry = self._staging_history.undo(self)
        if entry is None:
            self.announce("No staged plan edits to undo.")
            return
        msg = f"Undid {entry.description}."
        self._suppress_next_highlight_announce = True
        self.rebuild_tree(run_validation=True)
        self.update_status(msg)
        with contextlib.suppress(RuntimeError, LookupError):
            self.refresh_bindings()
        self.announce(msg)

    def action_redo_plan_edit(self) -> None:
        """Redo the most recently undone staged plan edit in memory."""
        if self._is_text_control_focused(allow_tree_search=True):
            return
        if self._announce_if_busy("redo a staged plan edit"):
            return
        entry = self._staging_history.redo(self)
        if entry is None:
            self.announce("No undone plan edits to redo.")
            return
        msg = f"Redid {entry.description}."
        self._suppress_next_highlight_announce = True
        self.rebuild_tree(run_validation=True)
        self.update_status(msg)
        with contextlib.suppress(RuntimeError, LookupError):
            self.refresh_bindings()
        self.announce(msg)

    def action_reset_plan_edits(self) -> None:
        """Prompt to discard all staged plan edits and refresh from a clean scan."""
        if self._is_text_control_focused(allow_tree_search=True):
            return
        if self._announce_if_busy("reset plan edits"):
            return
        from app.ui.ai_runtime import plan_has_manual_modifications

        if not self._has_pending_staged_edits() and not plan_has_manual_modifications(
            self
        ):
            self.announce("No staged plan edits to reset.")
            return

        summary = self._describe_manual_modifications()
        detail = (
            f"Resetting will discard {summary}, clear pending locks, ratings, and "
            "learned rules, and reload a clean sorting plan."
        )

        def _on_confirm_reset(confirmed: bool | None) -> None:
            if confirmed is not True:
                self.announce("Cancelled resetting plan edits.")
                return
            baseline_plan = (
                copy.deepcopy(self._staging_history.undo_stack[0].before.plan)
                if self._staging_history.undo_stack
                else None
            )
            self.locked_files.clear()
            self._ratings_cache.clear()
            self._clear_manual_plan_edits()
            from app.ui.mixins.selection import _persist_manual_folders_to_cache

            _persist_manual_folders_to_cache(self)
            source_dirs = getattr(self, "source_dirs", None) or (
                [self.base_dir] if self.base_dir else []
            )
            has_disk_dir = any(
                isinstance(d, str) and d and os.path.isdir(d) for d in source_dirs
            )
            if has_disk_dir:
                self.update_status("Reset all staged plan edits. Rescanning...")
                self.announce("Reset all staged plan edits. Rescanning...")
                self.action_scan_directory()
            elif baseline_plan is not None:
                self.plan = baseline_plan
                self.rebuild_tree(run_validation=True)
                self.update_status("Reset all staged plan edits.")
                self.announce("Reset all staged plan edits.")
            else:
                self.rebuild_tree(run_validation=True)
                self.update_status("Reset all staged plan edits.")
                self.announce("Reset all staged plan edits.")

        from app.ui.modals.edit import UnsavedWorkspaceSwitchModal

        self.push_screen(
            UnsavedWorkspaceSwitchModal(
                modification_summary=summary,
                title="Reset All Plan Edits?",
                detail=detail,
                cancel_label="Cancel",
                confirm_label="Reset Edits",
                escape_label="Cancel reset",
                mount_announcement="Confirm resetting all staged plan edits.",
                confirm_announcement="Confirmed resetting all staged plan edits.",
                cancel_announcement="Cancelled resetting plan edits; kept staged edits.",
            ),
            _on_confirm_reset,
        )

    def action_undo_last_sort(self, *, force_disk_rollback: bool = False) -> None:
        """Undo latest staged plan edit when staged edits exist, or roll back last completed sort."""
        if self._is_text_control_focused(allow_tree_search=True):
            return
        if not force_disk_rollback and self._staging_history.can_undo():
            self.action_undo_plan_edit()
            return
        self._undo_lookup_generation += 1
        generation = self._undo_lookup_generation
        active_base = (
            os.path.normcase(os.path.normpath(os.path.abspath(self.base_dir)))
            if self.base_dir
            else ""
        )
        last_drop_sid = getattr(self, "_last_drop_session_id", None)
        self._run_undo_lookup_worker(
            generation=generation,
            active_base=active_base,
            last_drop_sid=str(last_drop_sid) if last_drop_sid else None,
        )

    @work(thread=True, exclusive=True, group="undo-lookup")
    def _run_undo_lookup_worker(
        self,
        *,
        generation: int,
        active_base: str,
        last_drop_sid: str | None,
    ) -> None:
        """Resolve the latest undoable sort session off the UI thread."""
        from app.core.db_conn import DB_ERRORS
        from app.core.session_catalog import (
            list_sessions,
            select_latest_undoable_session,
        )

        target_sess: dict[str, Any] | None = None
        error_msg: str | None = None
        try:
            sessions = list_sessions()
            target_sess = select_latest_undoable_session(
                sessions,
                base_dir=active_base or None,
                preferred_session_id=last_drop_sid,
            )
        except (*DB_ERRORS, OSError, RuntimeError, ValueError, TypeError) as err:
            logger.error("Error looking up undoable sort session: %s", err)
            error_msg = str(err)

        if not self.is_running:
            return
        with contextlib.suppress(RuntimeError, LookupError, ScreenStackError, NoScreen):
            self.call_from_thread(
                self._apply_undo_lookup_result,
                generation,
                target_sess,
                error_msg,
            )

    def _apply_undo_lookup_result(
        self,
        generation: int,
        target_sess: dict[str, Any] | None,
        error_msg: str | None = None,
    ) -> None:
        """Present rollback confirmation or start trash-only undo on the UI thread."""
        if not self.is_running or generation != self._undo_lookup_generation:
            return
        if error_msg is not None:
            self.announce(f"Failed to check undo history: {error_msg}")
            return
        if not target_sess:
            self.announce("No completed sorting session available to undo.")
            return

        if (
            int(target_sess.get("step_count") or 0) <= 0
            and int(target_sess.get("trashed_count") or 0) > 0
        ):
            self.run_undo_worker(target_sess["session_id"])
            return

        def handle_confirm_result(result: dict[str, Any] | None) -> None:
            if not result or not result.get("confirmed"):
                return
            sid = result["session_id"]
            allow_missing = bool(
                result.get("allow_missing") or result.get("ignore_missing")
            )
            selected_step_ids = result.get("selected_step_ids")
            self.run_undo_worker(
                sid,
                ignore_missing=allow_missing,
                allow_missing=allow_missing,
                selected_step_ids=selected_step_ids,
            )

        from app.ui.modals.session import RollbackConfirmModal

        self.push_screen(
            RollbackConfirmModal(session_info=target_sess),
            handle_confirm_result,
        )

    @work(thread=True, group="undo")
    def run_undo_worker(
        self,
        session_id: str,
        ignore_missing: bool = False,
        selected_step_ids: list[Any] | None = None,
        *,
        allow_missing: bool = False,
    ) -> None:
        """Execute session rollback restoration asynchronously in background worker thread."""
        from app.core.db_conn import DB_ERRORS

        try:
            from app.core.pipeline import SortPipeline, parse_rollback_outcome

            effective_allow_missing = bool(allow_missing or ignore_missing)
            pipeline = self.pipeline
            if pipeline is None or pipeline.state.is_active:
                pipeline = SortPipeline(
                    self.app_session,
                    base_dir=self.base_dir,
                    settings=self.settings,
                )
                pipeline.add_state_change_hook(self._handle_pipeline_state_transition)
                pipeline.add_telemetry_hook(self._handle_pipeline_telemetry)
                self.pipeline = pipeline

            undo_result = pipeline.undo(
                session_id,
                ignore_missing=effective_allow_missing,
                allow_missing=effective_allow_missing,
                selected_step_ids=selected_step_ids,
            )
            outcome = parse_rollback_outcome(undo_result)
            if outcome.succeeded:
                if hasattr(self, "call_from_thread"):
                    self.call_from_thread(
                        self._on_undo_success,
                        session_id,
                        outcome.restored_count,
                        outcome.trashed_remaining,
                        outcome.missing_count,
                    )
                else:
                    self._on_undo_success(
                        session_id,
                        outcome.restored_count,
                        outcome.trashed_remaining,
                        outcome.missing_count,
                    )
            else:
                logger.error(
                    f"Error rolling back session {session_id}: {outcome.error_message}"
                )
                if hasattr(self, "call_from_thread"):
                    self.call_from_thread(self._on_undo_failure, session_id, outcome)
                else:
                    self._on_undo_failure(session_id, outcome)
        except (
            OSError,
            ValueError,
            TypeError,
            KeyError,
            RuntimeError,
            SortifyBaseError,
            *DB_ERRORS,
        ) as err:
            logger.error(f"Error rolling back session {session_id}: {err}")
            from app.core.pipeline import RollbackOutcome

            err_outcome = RollbackOutcome.from_exception(err)
            if hasattr(self, "call_from_thread"):
                self.call_from_thread(self._on_undo_failure, session_id, err_outcome)
            else:
                self._on_undo_failure(session_id, err_outcome)

    def _rescan_after_undo_mutation(self) -> None:
        """Clear manual plan edits and trigger a workspace scan when files changed on disk."""
        self._clear_manual_plan_edits()
        if not getattr(self, "source_dirs", None) and self.base_dir:
            self.source_dirs = [self.base_dir]
        if getattr(self, "source_dirs", None) and any(
            os.path.isdir(d) for d in self.source_dirs
        ):
            self._start_scan()

    def _on_undo_success(
        self,
        session_id: str,
        restored_count: int,
        trashed_remaining: int = 0,
        missing_count: int = 0,
    ) -> None:
        """Handle successful session rollback completion on main thread."""
        from app.core.plan_format import format_session_rollback_outcome

        msg, notif_type = format_session_rollback_outcome(
            session_id,
            restored_count,
            trashed_remaining,
            missing_count=missing_count,
        )
        self.announce(msg)
        with contextlib.suppress(
            ImportError, RuntimeError, OSError, AttributeError, *_UI_QUERY_ERRORS
        ):
            from app.ui.notifications import notify

            notify(msg, type=notif_type)
        self._rescan_after_undo_mutation()

    def _on_undo_failure(self, session_id: str, err: Any) -> None:
        """Handle session undo failure on main thread."""
        from app.core.pipeline import RollbackOutcome

        if isinstance(err, RollbackOutcome):
            display_error = err.format_failure_message()
            disk_mutated = err.disk_mutated
        else:
            display_error = str(err)
            disk_mutated = False

        msg = f"Undo failed for session {session_id[:8]}...: {display_error}"
        self.announce(msg)
        with contextlib.suppress(
            ImportError, RuntimeError, OSError, AttributeError, *_UI_QUERY_ERRORS
        ):
            from app.ui.notifications import notify

            notify(msg, type="error")

        if disk_mutated:
            self._rescan_after_undo_mutation()

        from app.ui.modals.session import RollbackConfirmModal, RollbackErrorModal

        outcome_obj = err if isinstance(err, RollbackOutcome) else None

        def _handle_undo_error_action(result: dict[str, Any] | None) -> None:
            if not result:
                return
            action = result.get("action")
            target_sid = str(result.get("session_id") or session_id)
            if action == "retry_skip_missing":
                self.announce(
                    f"Retrying undo skipping missing targets for session {target_sid[:8]}..."
                )
                self.run_undo_worker(
                    target_sid,
                    ignore_missing=True,
                    allow_missing=True,
                )
            elif action == "review_selective_undo":
                target_sess: dict[str, Any] = {
                    "session_id": target_sid,
                    "base_dir": self.base_dir or "",
                }
                with contextlib.suppress(OSError, ValueError, RuntimeError):
                    from app.core.session_catalog import list_sessions

                    for sess in list_sessions():
                        if str(sess.get("session_id") or "") == target_sid:
                            target_sess = dict(sess)
                            break

                def _handle_selective_confirm(
                    confirm_res: dict[str, Any] | None,
                ) -> None:
                    if not confirm_res or not confirm_res.get("confirmed"):
                        return
                    sid = str(confirm_res.get("session_id") or target_sid)
                    allow_missing = bool(
                        confirm_res.get("allow_missing")
                        or confirm_res.get("ignore_missing")
                    )
                    selected_step_ids = confirm_res.get("selected_step_ids")
                    self.run_undo_worker(
                        sid,
                        ignore_missing=allow_missing,
                        allow_missing=allow_missing,
                        selected_step_ids=selected_step_ids,
                    )

                self.push_screen(
                    RollbackConfirmModal(
                        session_info=target_sess, auto_select_clean_only=True
                    ),
                    _handle_selective_confirm,
                )

        self.push_screen(
            RollbackErrorModal(
                title="Undo Failed",
                error_message=display_error,
                settings=self.settings,
                session_id=session_id,
                outcome=outcome_obj,
            ),
            _handle_undo_error_action,
        )

    @on(Button.Pressed, "#btn-execute")
    def on_btn_execute_pressed(self) -> None:
        """Handle Execute Plan button press."""
        self.action_execute_sort()

    @on(Button.Pressed, "#btn-cancel-operation")
    def on_btn_cancel_operation_pressed(self) -> None:
        """Handle inline Cancel button press on the progress row."""
        self.action_cancel_active_operation()

    @on(Button.Pressed, "#btn-alert-retry")
    def on_btn_alert_retry_pressed(self) -> None:
        """Handle Retry button press on the error recovery banner."""
        self.action_retry_failed_operation()

    @on(Button.Pressed, "#btn-alert-dismiss")
    def on_btn_alert_dismiss_pressed(self) -> None:
        """Handle Dismiss button press on the error recovery banner."""
        self.action_dismiss_error_banner()

    def action_open_audit_report(
        self, audit_report: dict[str, Any] | None = None
    ) -> None:
        """Open the Audit Report Modal Screen from active plan or persisted MoveLedger."""
        if not audit_report and self.app_session and self.plan:
            from app.core.audit_reporter import resolve_audit_report

            audit_report = resolve_audit_report(
                audit_report,
                self.app_session.base_dir or ".",
                self.plan,
                session_id=getattr(self.app_session, "session_id", None),
            )

        if not audit_report:
            from app.core.audit_reporter import build_persisted_failed_audit_report

            active_history = (
                getattr(self.app_session, "history_manager", None)
                if self.app_session is not None
                else None
            )
            active_ledger = (
                getattr(active_history, "moves", None)
                if active_history is not None
                else None
            )
            audit_report = build_persisted_failed_audit_report(
                base_dir=self.base_dir
                or (self.app_session.base_dir if self.app_session else None),
                ledger=active_ledger,
            )

        if audit_report:
            from app.ui.modals.reports import AuditReportModal

            self.push_screen(AuditReportModal(audit_report, session=self.app_session))
        else:
            self.announce(
                "No audit report or unresolved failed moves available. Execute a sorting operation first."
            )

    def action_open_quarantine_vault(self) -> None:
        """Open the Quarantine Vault Modal Screen."""
        db = self.app_session.db if self.app_session else None
        base_dir = self.base_dir
        runtime_settings = getattr(self, "settings", None)

        def _on_vault_closed(changed: bool | None) -> None:
            if changed and getattr(self, "base_dir", None):
                self.action_scan_directory()

        from app.ui.modals.quarantine import QuarantineVaultModal

        self.push_screen(
            QuarantineVaultModal(
                db=db,
                base_dir=base_dir,
                policies=None,
                runtime_settings=runtime_settings,
            ),
            _on_vault_closed,
        )

    def action_open_review_queue(self) -> None:
        """Open the Review Queue Modal Screen for held ambiguous files."""
        db = self.app_session.db if self.app_session else None
        base_dir = self.base_dir
        runtime_settings = getattr(self, "settings", None)

        def _on_review_closed(changed: bool | None) -> None:
            if changed and getattr(self, "base_dir", None):
                self.action_scan_directory()

        from app.ui.modals.review_queue import ReviewQueueModal

        self.push_screen(
            ReviewQueueModal(
                db=db,
                base_dir=base_dir,
                runtime_settings=runtime_settings,
            ),
            _on_review_closed,
        )

    @on(Button.Pressed, "#btn-cta-select-dir")
    def on_btn_cta_select_dir_pressed(self) -> None:
        """Handle Choose Directory CTA button press."""
        self.action_select_dir()

    @on(Button.Pressed, "#btn-cta-scan-dir")
    def on_btn_cta_scan_dir_pressed(self) -> None:
        """Handle Scan Directory CTA button press."""
        self.action_scan_directory()

    @on(Button.Pressed, "#btn-cta-sample-data")
    def on_btn_cta_sample_data_pressed(self) -> None:
        """Handle Open Sample Playground CTA button press."""
        self.action_generate_sample_corpus(open_modal=True)

    @on(Button.Pressed, "#btn-tree-clear-selection")
    def on_btn_tree_clear_selection_pressed(self) -> None:
        """Handle Clear Selection summary strip button press."""
        self.action_clear_selection()
        tree_matches = self.query("#plan-tree")
        if tree_matches:
            tree_matches.first(Tree).focus()

    @on(Button.Pressed, "#btn-tree-invert-selection")
    def on_btn_tree_invert_selection_pressed(self) -> None:
        """Handle Invert Selection summary strip button press."""
        self.action_invert_selection()
        tree_matches = self.query("#plan-tree")
        if tree_matches:
            tree_matches.first(Tree).focus()

    @on(Button.Pressed, "#btn-tree-collapse-all")
    def on_btn_tree_collapse_all_pressed(self) -> None:
        """Handle Collapse All summary strip button press."""
        self.action_collapse_all()
        tree_matches = self.query("#plan-tree")
        if tree_matches:
            tree_matches.first(Tree).focus()

    @on(Button.Pressed, "#btn-tree-expand-all")
    def on_btn_tree_expand_all_pressed(self) -> None:
        """Handle Expand All summary strip button press."""
        self.action_expand_all()
        tree_matches = self.query("#plan-tree")
        if tree_matches:
            tree_matches.first(Tree).focus()

    # --- Tree Management & Event Handlers ---

    @on(Tree.NodeHighlighted, "#plan-tree")
    @on(Tree.NodeSelected, "#plan-tree")
    def on_node_selected(self, event: Tree.NodeSelected | Tree.NodeHighlighted) -> None:
        """Handle tree node selection or highlight to update metadata pane and screen reader announcement."""
        self.active_tree_node = event.node
        if event.node and getattr(event.node, "data", None):
            cdata = event.node.data
            if isinstance(cdata, dict):
                key = cdata.get("filepath") or cdata.get("folder") or cdata.get("key")
                if key:
                    self._last_cursor_key = key
        suppress_announce = bool(
            getattr(self, "_suppress_next_highlight_announce", False)
        )
        if suppress_announce:
            self._suppress_next_highlight_announce = False
        self._update_inspector(event.node, announce=not suppress_announce)
        self._update_onboarding_cta_visibility()
        if isinstance(event, Tree.NodeSelected) and event.node and event.node.data:
            if event.node.data.get("is_empty_state"):
                action = event.node.data.get("action")
                if action == "generate_sample_corpus":
                    self.action_generate_sample_corpus(open_modal=True)
                elif action == "scan_subfolders":
                    self.action_scan_subfolders()
                elif action == "open_quarantine_vault":
                    self.action_open_quarantine_vault()
                elif action == "open_settings":
                    self.action_open_settings()
                elif action == "select_dir":
                    self.action_select_dir()

    @on(Tree.NodeExpanded, "#plan-tree")
    @on(Tree.NodeCollapsed, "#plan-tree")
    def on_tree_node_expansion_changed(
        self, event: Tree.NodeExpanded | Tree.NodeCollapsed
    ) -> None:
        """Handle tree node expand/collapse to keep expansion state memory synchronized."""
        search_query = self._get_current_search_query()
        if not search_query and event.node and getattr(event.node, "data", None):
            cdata = event.node.data
            if isinstance(cdata, dict) and not cdata.get("is_file"):
                key = cdata.get("filepath") or cdata.get("folder") or cdata.get("key")
                if key:
                    if (
                        not hasattr(self, "_tree_expansion_memory")
                        or self._tree_expansion_memory is None
                    ):
                        self._tree_expansion_memory = {}
                    is_exp = isinstance(event, Tree.NodeExpanded)
                    self._tree_expansion_memory[key] = is_exp
                    if hasattr(
                        self, "_last_rendered_expansion_snapshot"
                    ) and isinstance(self._last_rendered_expansion_snapshot, dict):
                        self._last_rendered_expansion_snapshot[key] = is_exp

    @on(Input.Changed, "#tree-search-input")
    def on_tree_search_changed(self, event: Input.Changed) -> None:
        """Handle real-time search input field change to dynamically filter preview tree nodes."""
        schedule_tree_search_filter(self, event.value)

    @on(Input.Submitted, "#tree-search-input")
    def on_tree_search_submitted(self, event: Input.Submitted) -> None:
        """Move focus from ``#tree-search-input`` to ``#plan-tree`` on Enter while preserving filter."""
        event.stop()
        handoff_search_to_tree(self)

    def on_key(self, event: events.Key) -> None:
        """Handle global application key events."""
        try:
            if isinstance(self.screen, ModalScreen):
                return
            if (
                event.key in ("escape", "esc")
                and not self._is_text_control_focused()
                and self._is_operation_cancellable()
            ):
                self.action_cancel_active_operation()
                event.stop()
                event.prevent_default()
                return
            handle_search_and_tree_key(self, event)
        except (*_UI_QUERY_ERRORS, AttributeError) as err:
            logger.debug("Key handler skipped (%s)", type(err).__name__)

    def action_focus_search(self) -> None:
        """Focus the real-time tree filter search input bar."""
        with contextlib.suppress(*_UI_QUERY_ERRORS):
            inp = self.query_one("#tree-search-input", Input)
            inp.focus()
            inp.select_all()
            self.announce("Focused tree search input bar.")

    # --- Checkbox Selection & Bulk Action Handlers ---

    # --- Keyboard Action Hotkeys ---

    async def action_quit(self) -> None:
        """Quit application [Ctrl+Q], warning if unexecuted staged edits exist."""
        if (
            not getattr(self, "non_interactive", False)
            and self._has_pending_staged_edits()
        ):
            if _is_screen_instance(
                self.screen, "app.ui.modals.edit", "UnsavedWorkspaceSwitchModal"
            ):
                return
            summary = self._describe_manual_modifications()
            detail = (
                f"Quitting now will discard {summary}. "
                "Deferred locks, ratings, and learned rules will not persist unless "
                "you execute the plan first."
            )

            def _on_confirm_quit(confirmed: bool | None) -> None:
                if confirmed is True:
                    self.exit()

            from app.ui.modals.edit import UnsavedWorkspaceSwitchModal

            self.push_screen(
                UnsavedWorkspaceSwitchModal(
                    modification_summary=summary,
                    title="Quit With Unsaved Plan Edits?",
                    detail=detail,
                    cancel_label="Stay",
                    confirm_label="Discard & Quit",
                    escape_label="Stay in app",
                    mount_announcement=(
                        "Unsaved staged plan edits detected. Confirm before quitting."
                    ),
                    confirm_announcement=(
                        "Confirmed discarding unsaved plan edits and quitting."
                    ),
                    cancel_announcement="Cancelled quit; kept unsaved plan edits.",
                ),
                _on_confirm_quit,
            )
            return
        await super().action_quit()


if TYPE_CHECKING:

    def _verify_tui_host_protocol(host: AutoSorterTUI) -> TUIHostProtocol:
        return host


def run_tui(
    settings,
    base_dir: str | None = None,
    skip_wizard: bool = False,
    non_interactive: bool = False,
    open_dropzone: bool = False,
    initial_drop_paths: list[str] | None = None,
    initial_dest_dir: str | None = None,
) -> None:
    """Run the Textual full-screen terminal interface."""
    import shutil

    from app.core.path_utils import is_packaged

    if sys.platform == "win32" and is_packaged():
        if (
            sys.stdin is None
            or not hasattr(sys.stdin, "isatty")
            or not sys.stdin.isatty()
        ):
            from app.frozen_runtime import attach_console

            attach_console()

    if (
        sys.stdin is None
        or not hasattr(sys.stdin, "isatty")
        or not sys.stdin.isatty()
        or (hasattr(sys.stdout, "isatty") and not sys.stdout.isatty())
    ):
        if not os.environ.get("FORCE_TUI"):
            print(
                "Error: Textual TUI requires an interactive TTY terminal environment.",
                file=sys.stderr,
            )
            sys.exit(1)

    cols, lines = shutil.get_terminal_size((80, 24))
    if (cols < 80 or lines < 24) and not os.environ.get("IGNORE_TERMINAL_SIZE"):
        print(
            f"Error: Terminal dimensions ({cols}x{lines}) are below minimum requirement (80x24). "
            "Please resize your terminal window.",
            file=sys.stderr,
        )
        sys.exit(1)

    _start_multiprocessing_resource_tracker()

    app = AutoSorterTUI(
        settings=settings,
        base_dir=base_dir,
        skip_wizard=skip_wizard,
        non_interactive=non_interactive,
        open_dropzone=open_dropzone,
        initial_drop_paths=initial_drop_paths,
        initial_dest_dir=initial_dest_dir,
    )
    app.run()


def _start_multiprocessing_resource_tracker() -> None:
    """Start multiprocessing's resource tracker while stderr is still a real fd.

    The tracker starts lazily with the first spawned process and passes
    ``sys.stderr.fileno()`` to its child. Textual replaces ``sys.stderr``
    while running, so starting it later (when clustering spawns its worker)
    fails with ``ValueError: bad value(s) in fds_to_keep``.
    """
    if sys.platform == "win32":
        return
    try:
        from multiprocessing import resource_tracker

        resource_tracker.ensure_running()
    except (OSError, ValueError, RuntimeError, ImportError) as e:
        logger.warning(f"Could not start multiprocessing resource tracker: {e}")
