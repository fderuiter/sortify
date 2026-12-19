"""Structural host protocol shared by AutoSorterTUI and its UI behaviour mixins."""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any, Literal, Protocol, TypeVar, overload

from textual.app import AwaitMount, ScreenResultCallbackType, ScreenResultType
from textual.css.query import DOMQuery
from textual.notifications import SeverityLevel
from textual.screen import Screen
from textual.widget import Widget
from textual.widgets import Tree
from textual.widgets.tree import TreeNode

if TYPE_CHECKING:
    from app.ui.mixins.tree_view import PathLookupIndex

_QueryType = TypeVar("_QueryType", bound=Widget)
_CallThreadReturnType = TypeVar("_CallThreadReturnType")


class TUIHostProtocol(Protocol):
    """Structural interface of ``AutoSorterTUI`` consumed by TUI behaviour mixins."""

    settings: Any
    db: Any | None
    base_dir: str
    source_dirs: list[str]
    plan: dict[str, Any]
    locked_files: dict[str, str]
    _ratings_cache: dict[str, str]
    app_session: Any | None
    pipeline: Any | None
    active_tree_node: TreeNode[Any] | None
    selected_paths: set[str]
    excluded_paths: set[str]
    visual_select_active: bool
    visual_selected_nodes: list[TreeNode[Any]]
    _wizard_dismissed_this_session: bool
    verification_result: dict[str, Any]
    has_critical_errors: bool
    critical_error_paths: set[str]
    warning_paths: set[str]
    collision_paths: set[str]
    _daemon_state: str
    _daemon_health: str
    _daemon_degraded_reason: str | None
    _daemon_unread_alerts: int
    _daemon_is_moving: bool
    _tree_expansion_memory: dict[str, bool] | None
    _last_cursor_key: str | None
    _pending_flush_trash: bool
    initial_dest_dir: str | None
    _last_drop_session_id: str | None
    _manual_plan_edits: dict[str, dict[str, Any]]
    _manual_empty_folders: set[str]
    _staging_history: Any
    _pending_persistence: Any
    _cancel_event: threading.Event
    _active_operation_kind: str | None
    _pending_scan_operation_kind: str | None
    _last_failed_operation: dict[str, Any] | None
    _runtime_error_message: str | None
    _explain_generation: int
    _explain_target_key: str | None

    @overload
    def query_one(self, selector: str) -> Widget: ...

    @overload
    def query_one(self, selector: type[_QueryType]) -> _QueryType: ...

    @overload
    def query_one(self, selector: str, expect_type: type[_QueryType]) -> _QueryType: ...

    @overload
    def query(self, selector: str | None = None) -> DOMQuery[Widget]: ...

    @overload
    def query(self, selector: type[_QueryType]) -> DOMQuery[_QueryType]: ...

    @overload
    def push_screen(
        self,
        screen: Screen[ScreenResultType] | str,
        callback: ScreenResultCallbackType[ScreenResultType] | None = None,
        wait_for_dismiss: Literal[False] = False,
        *,
        mode: str | None = None,
    ) -> AwaitMount: ...

    @overload
    def push_screen(
        self,
        screen: Screen[ScreenResultType] | str,
        callback: ScreenResultCallbackType[ScreenResultType] | None = None,
        wait_for_dismiss: Literal[True] = True,
        *,
        mode: str | None = None,
    ) -> asyncio.Future[ScreenResultType]: ...

    def call_from_thread(
        self,
        callback: Callable[
            ..., _CallThreadReturnType | Awaitable[_CallThreadReturnType]
        ],
        *args: Any,
        **kwargs: Any,
    ) -> _CallThreadReturnType:
        """Schedule ``callback`` on the main Textual event loop from a worker thread."""
        ...

    def notify(
        self,
        message: str,
        *,
        title: str = "",
        severity: SeverityLevel = "information",
        timeout: float | None = None,
        markup: bool = True,
    ) -> None:
        """Display a transient notification toast in the TUI."""
        ...

    def announce(
        self,
        message: str,
        priority: str = "polite",
        help_url: str | None = None,
    ) -> str:
        """Emit screen reader announcement and write to the TUI execution log."""
        ...

    def update_status(self, text: str | None = None) -> None:
        """Update the TUI status bar text and badges."""
        ...

    def reset_progress_bar(self) -> None:
        """Reset and hide the main progress bar."""
        ...

    def _show_progress_row(self, *, cancellable: bool = True) -> None:
        """Show the progress row and optional inline Cancel button."""
        ...

    def _set_cancel_button_cancelling(self) -> None:
        """Update inline Cancel button to indicate cancellation is in progress."""
        ...

    def _handle_progress_update(
        self,
        update_or_prog: Any = 0.0,
        stage: str | None = None,
        unit_count: int | None = None,
        unit_type: str | None = None,
        **kwargs: Any,
    ) -> None:
        """Dispatch worker progress updates onto the main UI progress widgets."""
        ...

    def _start_hint(self) -> str:
        """Return onboarding hint text when no plan is loaded."""
        ...

    def _update_onboarding_cta_visibility(self) -> None:
        """Toggle visibility between the onboarding CTA card and inspector pane."""
        ...

    def _get_active_node(self) -> TreeNode[Any] | None:
        """Return the currently highlighted or active plan tree node."""
        ...

    def _is_text_control_focused(self, allow_tree_search: bool = False) -> bool:
        """Return True if an Input or Select control holds active focus."""
        ...

    def _clear_manual_plan_edits(self) -> None:
        """Clear cached manual plan edits and manually created folders."""
        ...

    def _has_pending_staged_edits(self) -> bool:
        """Return True when unexecuted staged plan edits or deferred updates exist."""
        ...

    def action_undo_plan_edit(self) -> None:
        """Undo the most recent staged plan edit in memory."""
        ...

    def action_redo_plan_edit(self) -> None:
        """Redo the most recently undone staged plan edit in memory."""
        ...

    def action_reset_plan_edits(self) -> None:
        """Prompt to discard all staged plan edits and refresh from a clean scan."""
        ...

    def _reapply_manual_plan_edits(self) -> None:
        """Reapply cached manual edits onto the active sorting plan after a rescan."""
        ...

    def _get_active_scan_diagnostics(self) -> dict[str, Any]:
        """Return structured scan exclusion diagnostics for the most recent workspace scan."""
        ...

    def action_select_dir(self) -> None:
        """Open the workspace directory selection modal."""
        ...

    def action_open_audit_report(
        self, audit_report: dict[str, Any] | None = None
    ) -> None:
        """Open the post-move audit report modal."""
        ...

    # --- SortPipelineMixin methods ---

    def action_scan_directory(self) -> None:
        """Validate workspace selection and trigger a directory scan."""
        ...

    def action_scan_subfolders(self, from_character: bool = False) -> None:
        """Promote Max Scan Depth for this session and rescan nested subfolders."""
        ...

    def _start_scan(self) -> None:
        """Announce and launch the background scan worker."""
        ...

    def _running_pipeline_worker(self) -> str | None:
        """Return the name of an active scan or execution worker, if any."""
        ...

    def _announce_if_busy(self, action: str) -> bool:
        """Announce and return True if a pipeline or daemon operation is active."""
        ...

    def _handle_pipeline_state_transition(
        self, old_state: Any, new_state: Any, context: dict[str, Any] | None = None
    ) -> None:
        """Record pipeline lifecycle state transitions."""
        ...

    def _handle_pipeline_telemetry(self, event: str, payload: dict[str, Any]) -> None:
        """Record telemetry events emitted by the sort pipeline."""
        ...

    def run_scan_worker(self) -> Any:
        """Launch background directory scan and plan generation worker."""
        ...

    def action_execute_sort(self) -> None:
        """Validate plan and execute scheduled file moves."""
        ...

    def _normalize_plan_for_verification(
        self, plan_dict: dict[str, Any], base_dir: str
    ) -> dict[str, Any]:
        """Populate source path fields across plan file entries before verification."""
        ...

    def run_validation_worker(self) -> Any:
        """Launch background plan integrity validation worker."""
        ...

    def _update_validation_state(self, result: dict[str, Any]) -> None:
        """Apply verification errors and warnings to UI banners and tree styles."""
        ...

    def run_preflight_worker(
        self,
        *,
        visible_only: bool = False,
        stage: str = "initial",
        precomputed_raw_hashes: dict[str, str] | None = None,
    ) -> Any:
        """Launch background pre-flight verification, duplicate, and collision check worker."""
        ...

    def run_execute_worker(
        self,
        exec_plan_override: dict[str, Any] | None = None,
        *,
        clear_manual_edits: bool = True,
    ) -> Any:
        """Launch background file relocation worker."""
        ...

    def _get_cancel_event(self) -> threading.Event:
        """Return the shared worker cancellation event."""
        ...

    def _reset_cancel_event(self) -> threading.Event:
        """Reset and return the shared worker cancellation event."""
        ...

    def _current_lifecycle_state(self) -> Any:
        """Return the active pipeline or session lifecycle state, if available."""
        ...

    def _is_operation_cancellable(self) -> bool:
        """Return True when a cancellable scan or move worker is active."""
        ...

    def action_cancel_active_operation(self) -> None:
        """Request cancellation of the active scan or move operation."""
        ...

    def action_retry_failed_operation(self) -> None:
        """Retry the last failed scan or move operation."""
        ...

    def action_dismiss_error_banner(self) -> None:
        """Dismiss the active runtime error recovery banner."""
        ...

    def _clear_runtime_error_banner(self, *, restore_validation: bool = True) -> None:
        """Clear runtime worker error state and optionally restore validation alerts."""
        ...

    def _handle_worker_failure(
        self,
        operation_kind: str,
        error: Exception,
        *,
        retry_kwargs: dict[str, Any] | None = None,
    ) -> None:
        """Transition pipeline to FAILED and dispatch sanitized error toast and banner."""
        ...

    def _apply_worker_failure_ui(
        self,
        operation_kind: str,
        summary_msg: str,
        retry_kwargs: dict[str, Any] | None = None,
    ) -> None:
        """Render runtime error toast, recovery banner, and assertive announcement on UI thread."""
        ...

    # --- SelectionActionsMixin methods ---

    def register_visual_selected_node(self, node: TreeNode[Any]) -> None:
        """Append ``node`` to the active visual selection range."""
        ...

    def extend_shift_range_selection(
        self,
        anchor_node: TreeNode[Any] | None,
        target_node: TreeNode[Any] | None,
    ) -> None:
        """Select scoped file items across ``anchor_node`` and ``target_node`` via Shift+Arrow."""
        ...

    def action_visual_range_select(self) -> None:
        """Toggle visual range selection mode."""
        ...

    def action_toggle_selection(self) -> None:
        """Toggle transient edit selection on the active node or visual selection."""
        ...

    def action_invert_selection(self) -> None:
        """Invert transient edit selection across visible file items."""
        ...

    def _get_target_file_infos(self) -> list[dict[str, Any]]:
        """Return selected file info dicts or fall back to the focused node."""
        ...

    def action_exclude_selected(self) -> None:
        """Exclude selected or focused file items from the sorting plan."""
        ...

    def action_include_selected(self) -> None:
        """Include selected or focused file items in the sorting plan."""
        ...

    def action_reassign_selected(self) -> None:
        """Open reassignment modal for selected or focused file items."""
        ...

    def action_toggle_select_all(self) -> None:
        """Select or deselect all visible file items in the sorting plan."""
        ...

    def _get_executable_plan(
        self,
        plan_dict: dict[str, Any] | None = None,
        _prefix: str = "",
        *,
        visible_only: bool = False,
    ) -> dict[str, Any]:
        """Filter ``plan_dict`` down to included, non-excluded file entries and manual folders."""
        ...

    def action_toggle_lock(self) -> None:
        """Lock or unlock the active file node's target folder assignment."""
        ...

    def _get_checked_file_keys(self) -> list[str]:
        """Return keys of all checked, non-excluded file nodes."""
        ...

    def _get_checked_file_entries(self) -> list[dict[str, Any]]:
        """Return metadata entries for all checked, non-excluded file nodes."""
        ...

    def action_rename_node(self) -> None:
        """Rename the active folder/file node or batch-rename checked files."""
        ...

    def action_new_folder(self) -> None:
        """Prompt to create a new folder category in the sorting plan."""
        ...

    def action_rate_positive(self) -> None:
        """Apply positive rating feedback to the active file node."""
        ...

    def action_rate_negative(self) -> None:
        """Apply negative rating feedback to the active file node."""
        ...

    def _set_rating_for_selected(self, rating: str) -> None:
        """Persist rating feedback for the active file node."""
        ...

    # --- TreeViewMixin methods ---

    def _build_path_lookup_index(self, paths: Any | None = None) -> PathLookupIndex:
        """Pre-index path and basename variants for O(1) membership checks."""
        ...

    def _capture_tree_state(self, tree: Tree[Any], search_query: str = "") -> None:
        """Capture folder expansion state and cursor location prior to tree reset."""
        ...

    def _restore_tree_state(self, tree: Tree[Any], search_query: str = "") -> None:
        """Restore folder expansion state and cursor location after tree render."""
        ...

    def _apply_tree_node_styles(self) -> None:
        """Refresh error, warning, and collision badges on rendered tree nodes."""
        ...

    def _has_file_nodes(self, plan_dict: dict[str, Any]) -> bool:
        """Return True if ``plan_dict`` contains at least one file entry."""
        ...

    def _has_folder_nodes(self, plan_dict: dict[str, Any]) -> bool:
        """Return True if ``plan_dict`` contains at least one folder category dictionary."""
        ...

    def _get_current_search_query(self) -> str:
        """Return the active lowercased search filter string."""
        ...

    def _build_matching_node_ids(
        self, plan_dict: dict[str, Any], query: str, current_folder: str = ""
    ) -> set[int]:
        """Collect object IDs of plan nodes matching ``query``."""
        ...

    def render_tree(self, search_query: str | None = None) -> None:
        """Render the plan tree widget without triggering background validation."""
        ...

    def rebuild_tree(
        self, search_query: str | None = None, run_validation: bool = True
    ) -> None:
        """Re-render the plan tree widget and optionally run integrity validation."""
        ...

    def _collect_file_nodes_from_dict(self, d: dict[str, Any]) -> list[dict[str, Any]]:
        """Recursively collect file info dicts under ``d``."""
        ...

    def _collect_visible_file_nodes_from_dict(
        self,
        node_dict: dict[str, Any],
        current_folder: str = "",
        query: str = "",
        parent_folder_matches: bool = False,
        matching_ids: set[int] | None = None,
    ) -> list[dict[str, Any]]:
        """Collect file info dicts visible under the active search query."""
        ...

    def _node_matches_query(
        self, key: str, val: dict[str, Any], current_folder: str, query: str
    ) -> bool:
        """Return True if ``val`` or any descendant matches ``query``."""
        ...

    def _build_tree_nodes(
        self,
        node_dict: dict[str, Any],
        parent_item: TreeNode[Any],
        current_folder: str,
        query: str = "",
        parent_folder_matches: bool = False,
        matching_ids: set[int] | None = None,
        crit_index: tuple[set[str], set[str]] | None = None,
        warn_index: tuple[set[str], set[str]] | None = None,
        collision_index: tuple[set[str], set[str]] | None = None,
    ) -> int:
        """Recursively populate ``parent_item`` from ``node_dict``."""
        ...

    def _update_inspector(self, node_or_data: Any = None, announce: bool = True) -> str:
        """Update the metadata inspector and side-by-side path comparison panes."""
        ...

    def _update_tree_summary_strip(self) -> None:
        """Refresh the selection and plan inclusion counts in the summary strip above the tree."""
        ...

    def refresh_tree_selection_markers(self) -> None:
        """Update tree row selection/inclusion markers and summary strip in place."""
        ...

    def action_collapse_all(self) -> None:
        """Collapse all destination folder nodes in the plan tree."""
        ...

    def action_expand_all(self) -> None:
        """Expand all destination folder nodes in the plan tree."""
        ...

    def _tree_has_focus(self) -> bool:
        """Return True if the plan tree widget currently holds active focus."""
        ...

    def _character_shortcuts_enabled(self) -> bool:
        """Return True if single-character keyboard shortcuts are enabled."""
        ...

    def _cancel_pending_file_explanation(self) -> int:
        """Cancel any in-flight inline routing explanation worker and bump generation."""
        ...

    def action_explain_focused_file(self, from_character: bool = False) -> None:
        """Run an async offline routing explanation for the focused plan file inline."""
        ...
