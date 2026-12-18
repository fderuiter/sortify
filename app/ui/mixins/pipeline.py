"""Scan, validation and execute workers that drive a sort from the TUI."""

import logging
import os
import threading
from typing import Any

from textual import work
from textual.app import ScreenStackError
from textual.css.query import NoMatches
from textual.widgets import Button, Input, Static

from app.ui.protocols import TUIHostProtocol

logger = logging.getLogger(__name__)

EXECUTE_NEEDS_SCAN_TOOLTIP = "Execution disabled: Scan a folder first [Ctrl+S]"


@work(name="run_validation_worker", group="validation", exclusive=True, thread=True)
def _start_validation_worker(host: TUIHostProtocol, epoch: int) -> None:
    """Verify plan integrity on a background thread for validation ``epoch``."""
    try:
        if int(getattr(host, "_validation_epoch", 0)) != epoch:
            return
        from app.core.path_utils import collect_empty_plan_folders
        from app.core.verifier import VerificationEngine

        exec_plan = host._get_executable_plan()
        has_exec_work = host._has_file_nodes(exec_plan) or bool(
            collect_empty_plan_folders(exec_plan)
        )
        if not host.plan or not has_exec_work:
            if int(getattr(host, "_validation_epoch", 0)) == epoch:
                host.call_from_thread(_apply_worker_validation_state, host, {}, epoch)
            return

        base_dir: str = (
            (host.app_session.base_dir if host.app_session else None)
            or host.base_dir
            or "."
        )
        conflict_policy = str(
            getattr(host.settings, "CONFLICT_POLICY", "rename")
        ).lower()
        normalized_plan = host._normalize_plan_for_verification(exec_plan, base_dir)
        result = VerificationEngine.verify_plan_integrity(
            base_dir, normalized_plan, conflict_policy=conflict_policy
        )
        if int(getattr(host, "_validation_epoch", 0)) == epoch:
            host.call_from_thread(_apply_worker_validation_state, host, result, epoch)
    except Exception as e:
        logger.error(f"Error running validation worker: {e}")


def _apply_worker_validation_state(
    host: TUIHostProtocol, result: dict[str, Any], epoch: int
) -> None:
    """Apply background worker validation result only if ``epoch`` is still current."""
    if int(getattr(host, "_validation_epoch", 0)) != epoch:
        return
    host._update_validation_state(result)


class SortPipelineMixin:
    """Run the scan, plan validation and move execution workers for the TUI."""

    def action_scan_directory(self: TUIHostProtocol) -> None:
        """Trigger directory scanning background worker."""
        if self._is_text_control_focused(allow_tree_search=True):
            return
        if not getattr(self, "source_dirs", None) and self.base_dir:
            self.source_dirs = [self.base_dir]
        if not getattr(self, "source_dirs", None) or not any(
            os.path.exists(d) for d in self.source_dirs
        ):
            self.action_select_dir()
            return
        if self._announce_if_busy("scan"):
            return
        self._start_scan()

    def action_scan_subfolders(
        self: TUIHostProtocol, from_character: bool = False
    ) -> None:
        """Promote Max Scan Depth to at least 5 for this session and rescan subfolders."""
        if from_character:
            tree_focus_fn = getattr(self, "_tree_has_focus", None)
            char_enabled_fn = getattr(self, "_character_shortcuts_enabled", None)
            if (callable(tree_focus_fn) and not tree_focus_fn()) or (
                callable(char_enabled_fn) and not char_enabled_fn()
            ):
                return
        if self._is_text_control_focused(allow_tree_search=True):
            return
        if not getattr(self, "source_dirs", None) and self.base_dir:
            self.source_dirs = [self.base_dir]
        if not getattr(self, "source_dirs", None) or not any(
            os.path.exists(d) for d in self.source_dirs
        ):
            self.action_select_dir()
            return
        if self._announce_if_busy("scan subfolders"):
            return

        raw_depth = getattr(self.settings, "SCAN_MAX_DEPTH", 0)
        curr_depth = (
            raw_depth
            if isinstance(raw_depth, int) and not isinstance(raw_depth, bool)
            else 0
        )
        target_depth = max(5, curr_depth)
        override_fn = getattr(self.settings, "override", None)
        if callable(override_fn):
            override_fn("SCAN_MAX_DEPTH", target_depth)
        else:
            setattr(self.settings, "SCAN_MAX_DEPTH", target_depth)
        get_active_fn = getattr(self, "get_active_settings", None)
        if callable(get_active_fn):
            setattr(self, "_active_folder_settings", get_active_fn())
        self.update_status()
        self._pending_scan_operation_kind = "scan_subfolders"
        self._clear_runtime_error_banner(restore_validation=True)
        self.announce(
            f"Scanning subfolders (Max Scan Depth {target_depth}): {', '.join(self.source_dirs)} ..."
        )
        self.run_scan_worker()

    def _start_scan(self: TUIHostProtocol) -> None:
        """Announce and launch the scan worker without the busy guard."""
        self._pending_scan_operation_kind = "scan"
        self._clear_runtime_error_banner(restore_validation=True)
        self.announce(f"Scanning directories: {', '.join(self.source_dirs)} ...")
        self.run_scan_worker()

    def _get_cancel_event(self: TUIHostProtocol) -> threading.Event:
        """Return the shared cancellation token for active background workers."""
        ev = getattr(self, "_cancel_event", None)
        if not isinstance(ev, threading.Event):
            ev = threading.Event()
            self._cancel_event = ev
        return ev

    def _reset_cancel_event(self: TUIHostProtocol) -> threading.Event:
        """Clear and return the shared cancellation token when a worker starts."""
        ev = self._get_cancel_event()
        ev.clear()
        return ev

    def _current_lifecycle_state(self: TUIHostProtocol) -> Any:
        """Return the active pipeline or session lifecycle state, if available."""
        pipeline = getattr(self, "pipeline", None)
        if pipeline is not None and hasattr(pipeline, "state"):
            return pipeline.state
        session = getattr(self, "app_session", None)
        if session is not None and hasattr(session, "lifecycle_state"):
            return session.lifecycle_state
        return None

    def _is_operation_cancellable(self: TUIHostProtocol) -> bool:
        """Return True when a scan or file move operation can be safely cancelled."""
        from app.core.pipeline import PipelineLifecycleState

        state = self._current_lifecycle_state()
        if state == PipelineLifecycleState.ROLLING_BACK:
            return False
        if state in (
            PipelineLifecycleState.PLANNING,
            PipelineLifecycleState.EXECUTING,
        ):
            return True
        return getattr(self, "_active_operation_kind", None) in (
            "scan",
            "scan_subfolders",
            "preflight",
            "execute",
        )

    def action_cancel_active_operation(self: TUIHostProtocol) -> None:
        """Request cancellation of an active scan or file move operation."""
        from app.core.pipeline import PipelineLifecycleState

        state = self._current_lifecycle_state()
        if state == PipelineLifecycleState.ROLLING_BACK:
            self.announce(
                "Cannot cancel while files are being rolled back for filesystem safety.",
                priority="assertive",
            )
            return

        if not self._is_operation_cancellable():
            self.announce("No active scan or move operation to cancel.")
            return

        cancel_event = self._get_cancel_event()
        if cancel_event.is_set():
            return

        cancel_event.set()
        self._set_cancel_button_cancelling()
        op_kind = getattr(self, "_active_operation_kind", None)
        if state == PipelineLifecycleState.EXECUTING or op_kind == "execute":
            status_msg = "Cancelling file moves..."
            announce_msg = "Cancelling file move execution..."
        elif op_kind == "preflight":
            status_msg = "Cancelling pre-flight checks..."
            announce_msg = "Cancelling pre-flight checks..."
        else:
            status_msg = "Cancelling scan..."
            announce_msg = "Cancelling directory scan..."
        self.update_status(status_msg)
        self.announce(announce_msg, priority="assertive")

    def _clear_runtime_error_banner(
        self: TUIHostProtocol, *, restore_validation: bool = True
    ) -> None:
        """Clear runtime worker error banner and optionally restore validation alerts."""
        had_runtime_error = bool(getattr(self, "_runtime_error_message", None))
        self._runtime_error_message = None
        self._last_failed_operation = None
        try:
            alert_banner = self.query_one("#alert-banner", Static)
            set_actions = getattr(alert_banner, "set_actions_visible", None)
            if callable(set_actions):
                set_actions(False)
            if not restore_validation:
                alert_banner.display = False
                alert_banner.remove_class("alert-critical")
                alert_banner.remove_class("alert-warning")
                alert_banner.update("")
        except (NoMatches, ScreenStackError, LookupError, RuntimeError) as err:
            logger.debug(f"Error clearing runtime alert banner: {err}")

        if restore_validation and had_runtime_error:
            self._update_validation_state(
                getattr(self, "verification_result", None) or {}
            )

    def action_dismiss_error_banner(self: TUIHostProtocol) -> None:
        """Dismiss the active runtime error banner and restore any validation alerts."""
        self._clear_runtime_error_banner(restore_validation=True)
        self.announce("Error banner dismissed.")

    def action_retry_failed_operation(self: TUIHostProtocol) -> None:
        """Clear the recovery banner and re-run the exact failed worker operation."""
        failed_op = getattr(self, "_last_failed_operation", None)
        if not isinstance(failed_op, dict) or not failed_op.get("kind"):
            self._clear_runtime_error_banner(restore_validation=True)
            return
        op_kind = str(failed_op["kind"])
        retry_kwargs = dict(failed_op.get("retry_kwargs") or {})
        self._clear_runtime_error_banner(restore_validation=False)
        if op_kind == "scan_subfolders":
            self.action_scan_subfolders(from_character=False)
        elif op_kind == "scan":
            self.action_scan_directory()
        elif op_kind == "preflight":
            if self._announce_if_busy("execute the plan"):
                return
            if not self.plan or not self.app_session:
                self.announce("No plan available to execute. Run [Ctrl+S] Scan first.")
                return
            SortPipelineMixin._continue_execute_sort(
                self, visible_only=bool(retry_kwargs.get("visible_only", False))
            )
        elif op_kind == "execute":
            if self._announce_if_busy("execute the plan"):
                return
            if not self.plan or not self.app_session:
                self.announce("No plan available to execute. Run [Ctrl+S] Scan first.")
                return
            if retry_kwargs:
                self.run_execute_worker(**retry_kwargs)
            else:
                self.action_execute_sort()

    def _apply_worker_failure_ui(
        self: TUIHostProtocol,
        operation_kind: str,
        summary_msg: str,
        retry_kwargs: dict[str, Any] | None = None,
    ) -> None:
        """Display sanitized error toast, critical recovery banner, and assertive announcement."""
        from app.ui.notifications import notify

        op_titles = {
            "scan": "Scan Failed",
            "scan_subfolders": "Subfolder Scan Failed",
            "preflight": "Pre-flight Checks Failed",
            "execute": "Execution Failed",
        }
        caption = op_titles.get(operation_kind, "Operation Failed")
        self._last_failed_operation = {
            "kind": operation_kind,
            "retry_kwargs": dict(retry_kwargs or {}),
        }
        self._runtime_error_message = summary_msg

        try:
            alert_banner = self.query_one("#alert-banner", Static)
            alert_banner.display = True
            alert_banner.remove_class("alert-warning")
            alert_banner.add_class("alert-critical")
            alert_banner.update(f"⛔ {summary_msg}")
            set_actions = getattr(alert_banner, "set_actions_visible", None)
            if callable(set_actions):
                set_actions(True, show_retry=True)
        except (NoMatches, ScreenStackError, LookupError, RuntimeError) as err:
            logger.debug(f"Error rendering worker failure alert banner: {err}")

        notify(summary_msg, type="error", caption=caption)
        self.update_status(summary_msg)
        self.announce(summary_msg, priority="assertive")

    def _handle_worker_failure(
        self: TUIHostProtocol,
        operation_kind: str,
        error: Exception,
        *,
        retry_kwargs: dict[str, Any] | None = None,
    ) -> None:
        """Handle uncaught worker exceptions uniformly across scan and execute workers."""
        from app.core.pipeline import (
            IllegalStateTransitionError,
            PipelineLifecycleState,
        )
        from app.ui.notifications import sanitize_notification_text

        pipeline = getattr(self, "pipeline", None)
        if (
            pipeline is not None
            and getattr(pipeline, "state", None) != PipelineLifecycleState.FAILED
        ):
            try:
                if getattr(pipeline, "state", None) == PipelineLifecycleState.CREATED:
                    pipeline.transition_to(PipelineLifecycleState.PLANNING)
                pipeline.transition_to(PipelineLifecycleState.FAILED)
            except (IllegalStateTransitionError, RuntimeError, ValueError) as trans_err:
                logger.debug(f"Could not transition pipeline to FAILED: {trans_err}")

        op_labels = {
            "scan": "Scan",
            "scan_subfolders": "Subfolder scan",
            "preflight": "Pre-flight checks",
            "execute": "Execution",
        }
        label = op_labels.get(operation_kind, "Operation")
        clean_err = sanitize_notification_text(error) or type(error).__name__
        summary_msg = f"{label} failed: {clean_err}"
        logger.error(f"Error in {operation_kind} worker: {clean_err}")
        self.call_from_thread(
            self._apply_worker_failure_ui,
            operation_kind,
            summary_msg,
            retry_kwargs,
        )

    def _running_pipeline_worker(self: TUIHostProtocol) -> str | None:
        """Return the name of a running scan or execute worker, if any."""
        if getattr(self, "_active_operation_kind", None) == "preflight":
            return "run_preflight_worker"
        pipeline = getattr(self, "pipeline", None)
        if pipeline is not None and hasattr(pipeline, "state"):
            from app.core.pipeline import PipelineLifecycleState

            if pipeline.state == PipelineLifecycleState.EXECUTING:
                return "run_execute_worker"
            if pipeline.state == PipelineLifecycleState.PLANNING:
                return "run_scan_worker"
            if pipeline.state == PipelineLifecycleState.ROLLING_BACK:
                return "run_execute_worker"
        session = getattr(self, "app_session", None)
        if session is not None and hasattr(session, "lifecycle_state"):
            from app.core.pipeline import PipelineLifecycleState

            if session.lifecycle_state == PipelineLifecycleState.EXECUTING:
                return "run_execute_worker"
            if session.lifecycle_state == PipelineLifecycleState.PLANNING:
                return "run_scan_worker"
            if session.lifecycle_state == PipelineLifecycleState.ROLLING_BACK:
                return "run_execute_worker"
        return None

    def _announce_if_busy(self: TUIHostProtocol, action: str) -> bool:
        """Refuse to start ``action`` while a scan or move is still running.

        Queries the pipeline lifecycle state rather than inspecting thread names.
        Also warns users or prevents conflicts when the watchdog daemon is active.
        """
        pipeline = getattr(self, "pipeline", None)
        session = getattr(self, "app_session", None)
        state = None
        if pipeline is not None and hasattr(pipeline, "state"):
            state = pipeline.state
        elif session is not None and hasattr(session, "lifecycle_state"):
            state = session.lifecycle_state

        if state is not None:
            from app.core.pipeline import PipelineLifecycleState

            if state == PipelineLifecycleState.EXECUTING:
                msg = (
                    f"Files are still being moved. Press Escape or click Cancel to stop, "
                    f"or wait for it to finish before you {action}."
                )
                self.announce(msg, priority="assertive")
                return True
            if state == PipelineLifecycleState.PLANNING:
                msg = (
                    f"A scan is still running. Press Escape or click Cancel to stop, "
                    f"or wait for it to finish before you {action}."
                )
                self.announce(msg, priority="assertive")
                return True
            if state == PipelineLifecycleState.ROLLING_BACK:
                msg = f"Files are currently being rolled back. Wait for it to finish before you {action}."
                self.announce(msg, priority="assertive")
                return True

        if getattr(self, "_active_operation_kind", None) == "preflight":
            msg = (
                f"Pre-flight checks are still running. Press Escape or click Cancel to stop, "
                f"or wait for them to finish before you {action}."
            )
            self.announce(msg, priority="assertive")
            return True

        if getattr(self, "_daemon_is_moving", False):
            msg = f"Watchdog daemon is currently moving files. Wait for it to finish or pause monitoring before you {action}."
            self.announce(msg, priority="assertive")
            return True

        return False

    def _handle_pipeline_state_transition(
        self: TUIHostProtocol,
        old_state: Any,
        new_state: Any,
        context: dict[str, Any] | None = None,
    ) -> None:
        """Track pipeline state transitions via registered event hook."""
        logger.debug(f"UI observed pipeline state change: {old_state} -> {new_state}")

    def _handle_pipeline_telemetry(
        self: TUIHostProtocol, event: str, payload: dict[str, Any]
    ) -> None:
        """Handle telemetry events broadcast by the pipeline."""
        logger.debug(f"UI observed pipeline telemetry: {event} {payload}")

    @work(exclusive=True, thread=True)
    def run_scan_worker(self: TUIHostProtocol) -> None:
        """Execute scan and plan generation in worker thread."""
        operation_kind = getattr(self, "_pending_scan_operation_kind", None) or "scan"
        self._pending_scan_operation_kind = None
        self._active_operation_kind = operation_kind
        cancel_event = self._reset_cancel_event()
        self.call_from_thread(self._clear_runtime_error_banner, restore_validation=True)
        self.call_from_thread(self._show_progress_row, cancellable=True)
        try:
            from app.core.session import AppSession

            if self.app_session:
                try:
                    self.app_session.close()
                except Exception:
                    pass

            s_dirs = getattr(self, "source_dirs", None) or (
                [self.base_dir] if self.base_dir else []
            )
            self.app_session = AppSession(
                self.settings,
                self.base_dir,
                source_dirs=getattr(self, "source_dirs", None),
            )

            from app.core.pipeline import (
                IllegalStateTransitionError,
                PipelineLifecycleState,
                SortPipeline,
            )

            self.pipeline = SortPipeline(
                self.app_session,
                base_dir=self.base_dir,
                settings=self.settings,
            )
            self.pipeline.add_state_change_hook(self._handle_pipeline_state_transition)
            self.pipeline.add_telemetry_hook(self._handle_pipeline_telemetry)

            def scan_progress_cb(
                update_or_prog: Any, stage: str | None = None, **kwargs: Any
            ) -> None:
                self.call_from_thread(
                    self._handle_progress_update, update_or_prog, stage, **kwargs
                )

            planned = self.pipeline.plan(
                progress_callback=scan_progress_cb,
                cancel_check=cancel_event.is_set,
            )
            if (
                planned is None
                or cancel_event.is_set()
                or self.pipeline.state == PipelineLifecycleState.CANCELLED
            ):
                if self.pipeline.state != PipelineLifecycleState.CANCELLED:
                    try:
                        self.pipeline.transition_to(PipelineLifecycleState.CANCELLED)
                    except (
                        IllegalStateTransitionError,
                        RuntimeError,
                        ValueError,
                    ) as trans_err:
                        logger.debug(
                            f"Could not transition cancelled scan pipeline: {trans_err}"
                        )
                cancel_msg = (
                    "Scan cancelled. Previous sorting plan preserved."
                    if self.plan
                    else "Scan cancelled."
                )
                self.call_from_thread(self.update_status, cancel_msg)
                self.call_from_thread(self.announce, cancel_msg, priority="assertive")
                return

            self.plan = planned
            files = self.pipeline.planned_items

            # Load locks & ratings for files actually present in the current plan
            try:
                from app.core.path_utils import safe_relpath

                plan_files = self._collect_file_nodes_from_dict(self.plan)
                active_plan_paths: set[str] = set()
                for pf in plan_files:
                    for cand in (
                        pf.get("source_path"),
                        pf.get("filepath"),
                        pf.get("key"),
                    ):
                        if isinstance(cand, str) and cand:
                            norm_c = cand.replace("\\", "/").lstrip("/")
                            active_plan_paths.add(norm_c)
                            if self.base_dir and os.path.isabs(cand):
                                rel_c = (
                                    safe_relpath(cand, self.base_dir)
                                    .replace("\\", "/")
                                    .lstrip("/")
                                )
                                if not rel_c.startswith(".."):
                                    active_plan_paths.add(rel_c)
                use_metadata_query = False
                docs = []
                meta_fn = getattr(
                    self.app_session.db, "get_all_document_metadata", None
                )
                if callable(meta_fn):
                    candidate_docs = meta_fn(
                        self.base_dir, source_dirs=s_dirs, verified_only=True
                    )
                    if isinstance(candidate_docs, (list, tuple)):
                        docs = candidate_docs
                        use_metadata_query = True
                if not use_metadata_query:
                    docs = self.app_session.db.get_all_documents(
                        self.base_dir, source_dirs=s_dirs
                    )
                for d in docs:
                    target = (
                        d[2]
                        if use_metadata_query and len(d) > 2
                        else (d[3] if not use_metadata_query and len(d) > 3 else None)
                    )
                    if target and not str(target).startswith("!"):
                        doc_path = str(d[0]).replace("\\", "/").lstrip("/")
                        if doc_path in active_plan_paths:
                            self.locked_files[d[0]] = target
            except Exception:
                pass

            try:
                self._ratings_cache = self.app_session.db.get_all_document_ratings(
                    self.base_dir
                )
            except Exception:
                pass

            try:
                from app.core.db_conn import DB_ERRORS

                loaded_manual: set[str] = set()
                for s_dir in s_dirs:
                    if s_dir:
                        loaded_manual.update(
                            self.app_session.cache_manager.load_manual_folders(
                                str(s_dir)
                            )
                        )
                if loaded_manual:
                    self._manual_empty_folders.update(loaded_manual)
            except (*DB_ERRORS, OSError, RuntimeError, ValueError, TypeError) as mf_err:
                logger.debug(f"Manual folder cache sync skipped: {mf_err}")

            self._reapply_manual_plan_edits()
            pending_queue = getattr(self, "_pending_persistence", None)
            if pending_queue is not None:
                pending_queue.reapply_to_host(self)

            def _finish_scan_tree_rebuild() -> None:
                if hasattr(self, "selected_paths") and self.selected_paths is not None:
                    self.selected_paths.clear()
                self.visual_select_active = False
                self.visual_selected_nodes = []
                self.rebuild_tree()
                if getattr(self, "_clear_exhausted_filter_after_scan", False):
                    setattr(self, "_clear_exhausted_filter_after_scan", False)
                    inp_matches = self.query("#tree-search-input")
                    if inp_matches:
                        inp = inp_matches.first(Input)
                        prev_query = inp.value.strip()
                        if prev_query:
                            remaining_visible = (
                                self._collect_visible_file_nodes_from_dict(
                                    self.plan, query=prev_query
                                )
                                if isinstance(self.plan, dict)
                                else []
                            )
                            if not remaining_visible:
                                timer = getattr(self, "_tree_filter_timer", None)
                                if timer is not None:
                                    timer.stop()
                                    setattr(self, "_tree_filter_timer", None)
                                setattr(self, "_tree_filter_pending", False)
                                setattr(self, "_flushed_search_value", "")
                                inp.value = ""
                                self.render_tree(search_query="")
                                remaining_total = (
                                    len(self._collect_file_nodes_from_dict(self.plan))
                                    if isinstance(self.plan, dict)
                                    else 0
                                )
                                self.announce(
                                    f"Cleared exhausted search filter '{prev_query}' "
                                    f"to show {remaining_total} remaining file(s)."
                                )

            self.call_from_thread(_finish_scan_tree_rebuild)
            model_status = getattr(self.plan, "model_status", "HEALTHY")
            invalid_locks = getattr(self.plan, "invalid_locks", {}) or {}
            if not invalid_locks and isinstance(self.plan, dict):
                invalid_locks = self.plan.get("invalid_locks", {}) or {}
            num_invalid = len(invalid_locks)

            if model_status == "DEGRADED_FALLBACK" or (
                isinstance(self.plan, dict)
                and self.plan.get("model_status") == "DEGRADED_FALLBACK"
            ):
                reason = (
                    getattr(self.plan, "degradation_reason", None)
                    or self.plan.get("degradation_reason")
                    or "Model unavailable"
                )
                rec_action = (
                    getattr(self.plan, "recovery_action", None)
                    or self.plan.get("recovery_action")
                    or "Re-download model bundle"
                )
                msg = f"Scan complete (DEGRADED FALLBACK MODE: {reason}. Suggested action: {rec_action}). Analyzed {len(files)} files."
                self.call_from_thread(
                    self.notify,
                    f"Sorting plan generated in degraded fallback mode: {reason}",
                    title=f"Suggested recovery action: {rec_action}",
                    severity="warning",
                )
            else:
                msg = f"Scan complete. Analyzed {len(files)} files into proposed plan."

            if num_invalid > 0:
                lock_str = (
                    "1 bad lock path was skipped"
                    if num_invalid == 1
                    else f"{num_invalid} bad lock paths were skipped"
                )
                msg += f" ({lock_str})."

            scan_diag = self._get_active_scan_diagnostics()
            q_held = int((scan_diag or {}).get("quarantine_files") or 0)
            if q_held > 0:
                q_word = "file" if q_held == 1 else "files"
                msg += f" {q_held} quarantined {q_word} held (Ctrl+U to review)."
            md_skipped = int((scan_diag or {}).get("max_depth") or 0)
            if md_skipped > 0:
                md_word = "subfolder" if md_skipped == 1 else "subfolders"
                md_files = int((scan_diag or {}).get("max_depth_files") or 0)
                md_capped = bool((scan_diag or {}).get("max_depth_files_capped", False))
                if md_files > 0 or md_capped:
                    if md_capped:
                        mf_str = f"{md_files}+ nested files"
                    else:
                        mf_word = "nested file" if md_files == 1 else "nested files"
                        mf_str = f"{md_files} {mf_word}"
                    msg += (
                        f" {md_skipped} {md_word} skipped "
                        f"({mf_str}; press [D] to scan subfolders)."
                    )
                else:
                    msg += f" {md_skipped} {md_word} skipped (press [D] to scan subfolders)."
            self.call_from_thread(self.announce, msg)
        except Exception as e:
            self._handle_worker_failure(operation_kind, e)
        finally:
            if getattr(self, "_active_operation_kind", None) == operation_kind:
                self._active_operation_kind = None
            self.call_from_thread(self.reset_progress_bar)
            if getattr(self, "_pending_ai_active_rescan", False):
                from app.ui.ai_runtime import trigger_ai_active_rescan_if_eligible

                self.call_from_thread(trigger_ai_active_rescan_if_eligible, self)

    def action_execute_sort(self: TUIHostProtocol) -> None:
        """Trigger sorting plan execution worker with pre-move duplicate cluster review."""
        is_resume = bool(getattr(self, "_pending_resume", False))
        if not is_resume and self._is_text_control_focused(allow_tree_search=True):
            return
        if not self.plan or not self.app_session:
            setattr(self, "_pending_resume", False)
            self.announce("No plan available to execute. Run [Ctrl+S] Scan first.")
            return
        if self._announce_if_busy("execute the plan"):
            setattr(self, "_pending_resume", False)
            return

        from app.core.path_utils import collect_empty_plan_folders

        exec_plan = self._get_executable_plan()
        if not self._has_file_nodes(exec_plan) and not collect_empty_plan_folders(
            exec_plan
        ):
            setattr(self, "_pending_resume", False)
            self.announce("No checked files in sorting plan to execute.")
            return

        if is_resume:
            self._pending_flush_trash = False
            self.run_execute_worker()
            return

        search_inputs = self.query("#tree-search-input")
        raw_filter_query = (
            search_inputs.first(Input).value.strip() if search_inputs else ""
        )
        if raw_filter_query:
            all_exec_files = self._collect_file_nodes_from_dict(exec_plan)
            visible_exec_plan = self._get_executable_plan(visible_only=True)
            visible_exec_files = self._collect_file_nodes_from_dict(visible_exec_plan)
            visible_ids = {id(f) for f in visible_exec_files}
            hidden_exec_files = [f for f in all_exec_files if id(f) not in visible_ids]
            if hidden_exec_files:
                hidden_folders = sorted(
                    {str(f.get("folder") or "Root") for f in hidden_exec_files}
                )

                def _on_filtered_confirm(choice: str | None) -> None:
                    if choice is None:
                        self.announce("Move execution cancelled.")
                        return
                    if choice == "visible":
                        vis_plan_now = self._get_executable_plan(visible_only=True)
                        if not self._has_file_nodes(
                            vis_plan_now
                        ) and not collect_empty_plan_folders(vis_plan_now):
                            self.announce(
                                "No visible included files to execute under active filter."
                            )
                            return
                        SortPipelineMixin._continue_execute_sort(
                            self, visible_only=True
                        )
                    elif choice == "full":
                        SortPipelineMixin._continue_execute_sort(
                            self, visible_only=False
                        )

                from app.ui.modals.edit import FilteredExecutionConfirmModal

                self.push_screen(
                    FilteredExecutionConfirmModal(
                        filter_query=raw_filter_query,
                        visible_included_count=len(visible_exec_files),
                        hidden_included_count=len(hidden_exec_files),
                        total_included_count=len(all_exec_files),
                        hidden_folders=hidden_folders,
                    ),
                    _on_filtered_confirm,
                )
                return

        SortPipelineMixin._continue_execute_sort(self, visible_only=False)

    def _continue_execute_sort(
        self: TUIHostProtocol, *, visible_only: bool = False
    ) -> None:
        """Continue plan execution after optional filtered-plan confirmation."""
        if not visible_only and getattr(self, "has_critical_errors", False):
            v_res = getattr(self, "verification_result", None) or {}
            collisions_list = v_res.get("collisions") or []
            has_structural_collision = any(
                c.get("type") in ("parent_directory_collision", "target_is_directory")
                for c in collisions_list
            )
            has_non_collision_critical = bool(
                v_res.get("circular_renames")
                or v_res.get("invalid_renames")
                or v_res.get("long_paths")
                or v_res.get("escaping_paths")
                or has_structural_collision
                or not collisions_list
            )
            if has_non_collision_critical:
                self.announce(
                    "Cannot execute plan: Critical validation errors exist (see Alert Banner)."
                )
                return

        self._pending_flush_trash = False
        self.run_preflight_worker(visible_only=visible_only, stage="initial")

    @work(exclusive=True, thread=True, group="preflight")
    def run_preflight_worker(
        self: TUIHostProtocol,
        *,
        visible_only: bool = False,
        stage: str = "initial",
        precomputed_raw_hashes: dict[str, str] | None = None,
    ) -> None:
        """Run pre-flight integrity, duplicate, and collision checks off the UI thread."""
        from app.core.path_utils import collect_empty_plan_folders
        from app.core.plan_format import count_plan_actions, normalize_duplicate_mode
        from app.core.verifier import VerificationEngine

        epoch = int(getattr(self, "_preflight_epoch", 0)) + 1
        setattr(self, "_preflight_epoch", epoch)
        self._active_operation_kind = "preflight"
        cancel_event = self._reset_cancel_event()
        retry_kwargs: dict[str, Any] = {"visible_only": visible_only}
        raw_hash_cache: dict[str, str] = (
            precomputed_raw_hashes if precomputed_raw_hashes is not None else {}
        )
        progress_cleaned = False

        def _cleanup_preflight_ui() -> None:
            nonlocal progress_cleaned
            if progress_cleaned:
                return
            progress_cleaned = True
            if getattr(self, "_active_operation_kind", None) == "preflight":
                self._active_operation_kind = None
            self.call_from_thread(self.reset_progress_bar)

        def _is_stale_or_cancelled() -> bool:
            return (
                cancel_event.is_set()
                or int(getattr(self, "_preflight_epoch", 0)) != epoch
            )

        def _report_preflight_progress(
            progress: float, label: str, *, unit_count: int | None = None
        ) -> None:
            if _is_stale_or_cancelled():
                return
            self.call_from_thread(
                self._handle_progress_update,
                progress,
                label,
                unit_count=unit_count,
                unit_type="files" if unit_count is not None else None,
            )

        def _finish_cancelled() -> None:
            _cleanup_preflight_ui()
            if int(getattr(self, "_preflight_epoch", 0)) != epoch:
                return
            cancel_msg = "Pre-flight checks cancelled. No files were moved."
            self.call_from_thread(self.update_status, cancel_msg)
            self.call_from_thread(self.announce, cancel_msg, priority="assertive")

        self.call_from_thread(self._clear_runtime_error_banner, restore_validation=True)
        self.call_from_thread(self._show_progress_row, cancellable=True)

        try:
            base_dir: str = (
                (self.app_session.base_dir if self.app_session else None)
                or self.base_dir
                or "."
            )
            raw_conflict_policy = (
                str(getattr(self.settings, "CONFLICT_POLICY", "rename") or "rename")
                .strip()
                .lower()
            )
            conflict_policy = (
                raw_conflict_policy
                if raw_conflict_policy in ("skip", "rename", "overwrite")
                else "rename"
            )
            detect_original_by = str(
                getattr(self.settings, "DETECT_ORIGINAL_BY", "first_seen")
                or "first_seen"
            )
            dup_mode = normalize_duplicate_mode(
                getattr(self.settings, "DUPLICATE_ACTION", "off")
            )

            if stage == "initial":
                exec_plan = self.call_from_thread(
                    self._get_executable_plan, visible_only=visible_only
                )
                if _is_stale_or_cancelled():
                    _finish_cancelled()
                    return

                if visible_only:
                    _report_preflight_progress(
                        0.1, "Verifying visible plan integrity..."
                    )
                    normalized_subset = self._normalize_plan_for_verification(
                        exec_plan, base_dir
                    )
                    subset_v_res = VerificationEngine.verify_plan_integrity(
                        base_dir, normalized_subset, conflict_policy=conflict_policy
                    )
                    if _is_stale_or_cancelled():
                        _finish_cancelled()
                        return
                    subset_collisions = subset_v_res.get("collisions") or []
                    subset_structural = any(
                        c.get("type")
                        in ("parent_directory_collision", "target_is_directory")
                        for c in subset_collisions
                    )
                    subset_blocking = bool(
                        subset_v_res.get("circular_renames")
                        or subset_v_res.get("invalid_renames")
                        or subset_v_res.get("long_paths")
                        or subset_v_res.get("escaping_paths")
                        or subset_structural
                    )
                    if subset_blocking:
                        _cleanup_preflight_ui()
                        self.call_from_thread(
                            self.announce,
                            "Cannot execute visible plan: Critical validation errors exist in visible files (see Alert Banner).",
                        )
                        return

                if dup_mode == "review":
                    _report_preflight_progress(0.25, "Checking for duplicate files...")
                    normalized_exec_plan = self._normalize_plan_for_verification(
                        exec_plan, base_dir
                    )

                    def _on_dup_progress(done: int, total: int) -> None:
                        frac = 0.25 + (0.4 * (done / total)) if total > 0 else 0.5
                        _report_preflight_progress(
                            frac,
                            f"Checking for duplicate files ({done}/{total})...",
                            unit_count=done,
                        )

                    duplicate_groups = VerificationEngine.get_duplicate_groups(
                        base_dir,
                        normalized_exec_plan,
                        detect_original_by=detect_original_by,
                        cancel_check=_is_stale_or_cancelled,
                        progress_callback=_on_dup_progress,
                        precomputed_raw_hashes=raw_hash_cache,
                    )
                    if _is_stale_or_cancelled():
                        _finish_cancelled()
                        return
                    if duplicate_groups:

                        def _open_duplicate_review() -> None:
                            if int(getattr(self, "_preflight_epoch", 0)) != epoch:
                                return

                            def handle_duplicate_modal_result(
                                selections: dict[str, Any] | None,
                            ) -> None:
                                if selections is None:
                                    self.announce(
                                        "Move execution cancelled during duplicate review."
                                    )
                                    return

                                action_map, primary_overrides = (
                                    VerificationEngine.extract_selection_payload(
                                        selections
                                    )
                                )
                                if any(val == "trash" for val in action_map.values()):
                                    self._pending_flush_trash = True

                                VerificationEngine.apply_deduplication_selections(
                                    base_dir,
                                    self.plan,
                                    action_map,
                                    groups=duplicate_groups,
                                    detect_original_by=detect_original_by,
                                    primary_overrides=primary_overrides or None,
                                )
                                self.run_preflight_worker(
                                    visible_only=visible_only,
                                    stage="collisions",
                                    precomputed_raw_hashes=raw_hash_cache,
                                )

                            from app.ui.modals.edit import DuplicateReviewModal

                            self.push_screen(
                                DuplicateReviewModal(duplicate_groups=duplicate_groups),
                                handle_duplicate_modal_result,
                            )

                        _cleanup_preflight_ui()
                        self.call_from_thread(_open_duplicate_review)
                        return

                elif dup_mode in ("skip", "stage", "trash"):
                    _report_preflight_progress(0.25, "Checking for duplicate files...")
                    normalized_exec_plan = self._normalize_plan_for_verification(
                        exec_plan, base_dir
                    )

                    def _on_auto_dup_progress(done: int, total: int) -> None:
                        frac = 0.25 + (0.4 * (done / total)) if total > 0 else 0.5
                        _report_preflight_progress(
                            frac,
                            f"Checking for duplicate files ({done}/{total})...",
                            unit_count=done,
                        )

                    unresolved_groups = VerificationEngine.get_duplicate_groups(
                        base_dir,
                        normalized_exec_plan,
                        detect_original_by=detect_original_by,
                        cancel_check=_is_stale_or_cancelled,
                        progress_callback=_on_auto_dup_progress,
                        precomputed_raw_hashes=raw_hash_cache,
                    )
                    if _is_stale_or_cancelled():
                        _finish_cancelled()
                        return
                    if unresolved_groups:
                        auto_choice = "keep" if dup_mode == "skip" else dup_mode
                        auto_selections = {
                            g["group_id"]: auto_choice for g in unresolved_groups
                        }
                        self.call_from_thread(
                            VerificationEngine.apply_deduplication_selections,
                            base_dir,
                            self.plan,
                            auto_selections,
                            groups=unresolved_groups,
                            detect_original_by=detect_original_by,
                        )
                    if dup_mode == "trash":
                        updated_exec = self.call_from_thread(
                            self._get_executable_plan, visible_only=visible_only
                        )
                        if count_plan_actions(updated_exec)["trashed"] > 0:
                            self._pending_flush_trash = True

            # Stage: collision checks (also runs directly after initial duplicate pass)
            refreshed_exec = self.call_from_thread(
                self._get_executable_plan, visible_only=visible_only
            )
            if _is_stale_or_cancelled():
                _finish_cancelled()
                return
            if not self._has_file_nodes(
                refreshed_exec
            ) and not collect_empty_plan_folders(refreshed_exec):
                _cleanup_preflight_ui()
                self.call_from_thread(
                    self.announce,
                    "No remaining checked files to execute after review.",
                )
                return

            _report_preflight_progress(0.7, "Checking for destination collisions...")
            normalized_refreshed = self._normalize_plan_for_verification(
                refreshed_exec, base_dir
            )

            def _on_col_progress(done: int, total: int) -> None:
                frac = 0.7 + (0.25 * (done / total)) if total > 0 else 0.85
                _report_preflight_progress(
                    frac,
                    f"Checking for destination collisions ({done}/{total})...",
                    unit_count=done,
                )

            collision_groups = VerificationEngine.get_collision_groups(
                base_dir,
                normalized_refreshed,
                conflict_policy=conflict_policy,
                cancel_check=_is_stale_or_cancelled,
                progress_callback=_on_col_progress,
                precomputed_raw_hashes=raw_hash_cache,
            )
            if _is_stale_or_cancelled():
                _finish_cancelled()
                return

            def _finalize_preflight() -> None:
                if int(getattr(self, "_preflight_epoch", 0)) != epoch:
                    return
                if collision_groups:

                    def handle_collision_modal_result(
                        col_selections: dict[str, Any] | None,
                    ) -> None:
                        if col_selections is None:
                            self.announce(
                                "Move execution cancelled during collision resolution."
                            )
                            return

                        VerificationEngine.apply_collision_selections(
                            base_dir,
                            self.plan,
                            col_selections,
                            groups=collision_groups,
                        )
                        final_plan = self._get_executable_plan(
                            visible_only=visible_only
                        )
                        self.announce(
                            "Executing file moves according to plan with collision resolution applied..."
                        )
                        self.run_execute_worker(
                            exec_plan_override=final_plan if visible_only else None,
                            clear_manual_edits=not visible_only,
                        )

                    from app.ui.modals.edit import InteractiveCollisionResolverModal

                    self.push_screen(
                        InteractiveCollisionResolverModal(
                            collision_groups=collision_groups,
                            conflict_policy=conflict_policy,
                        ),
                        handle_collision_modal_result,
                    )
                else:
                    self.announce("Executing file moves according to plan...")
                    self.run_execute_worker(
                        exec_plan_override=refreshed_exec if visible_only else None,
                        clear_manual_edits=not visible_only,
                    )

            _cleanup_preflight_ui()
            self.call_from_thread(_finalize_preflight)
        except Exception as e:
            self._handle_worker_failure("preflight", e, retry_kwargs=retry_kwargs)
        finally:
            _cleanup_preflight_ui()

    def _normalize_plan_for_verification(
        self: TUIHostProtocol, plan_dict: dict[str, Any], base_dir: str
    ) -> dict[str, Any]:
        """Ensure file nodes in plan dictionary have source_path and relative_source populated."""
        if not isinstance(plan_dict, dict):
            return plan_dict
        normalized: dict[str, Any] = {}
        for k, v in plan_dict.items():
            if isinstance(v, dict):
                if v.get("__type__") == "file":
                    item = dict(v)
                    fp = item.get("filepath")
                    if fp:
                        if not item.get("source_path"):
                            item["source_path"] = fp
                        if not item.get("relative_source") and base_dir:
                            try:
                                item["relative_source"] = os.path.relpath(fp, base_dir)
                            except ValueError:
                                item["relative_source"] = fp
                    normalized[k] = item
                else:
                    normalized[k] = self._normalize_plan_for_verification(v, base_dir)
            else:
                normalized[k] = v
        return normalized

    def _reapply_manual_plan_edits(self: TUIHostProtocol) -> None:
        """Reapply cached manual renames, folder reassignments, and exclusions after rescan."""
        from app.core.path_utils import _disambiguate_key, safe_relpath
        from app.ui.mixins.selection import (
            _make_manual_edit_key,
            _resolve_plan_folder_dict,
            _resolve_source_identity,
        )

        raw_plan: Any = self.plan
        plan_dict = (
            raw_plan.plan
            if hasattr(raw_plan, "plan") and isinstance(raw_plan.plan, dict)
            else raw_plan
        )
        if not isinstance(plan_dict, dict):
            return

        manual_folders = getattr(self, "_manual_empty_folders", set())
        for folder_name in list(manual_folders):
            if folder_name:
                created = _resolve_plan_folder_dict(plan_dict, folder_name, create=True)
                if created is None:
                    plan_dict[folder_name] = {}

        edits_map = getattr(self, "_manual_plan_edits", None)
        if not edits_map:
            return

        by_relpath: dict[str, dict[str, Any]] = {}
        for edit_val in edits_map.values():
            rel_p = edit_val.get("doc_relpath")
            if rel_p and rel_p not in by_relpath:
                by_relpath[rel_p] = edit_val

        collected: list[tuple[str, dict[str, Any], str, dict[str, Any]]] = []

        def _walk_plan(curr: dict[str, Any], folder_path: str = "") -> None:
            for k, v in list(curr.items()):
                if isinstance(v, dict):
                    if v.get("__type__") == "file":
                        collected.append((folder_path, curr, k, v))
                    else:
                        sub = f"{folder_path}/{k}" if folder_path else k
                        _walk_plan(v, sub)

        _walk_plan(plan_dict)

        matched_edit_keys: set[str] = set()
        matched_edit_ids: set[int] = set()
        for current_folder, container, key, file_info in collected:
            db_base, doc_relpath, abs_fp = _resolve_source_identity(
                self,
                file_key=key,
                filepath=file_info.get("filepath"),
                info=file_info,
            )
            if not doc_relpath:
                continue

            scoped_key = _make_manual_edit_key(db_base, doc_relpath)
            edit = edits_map.get(scoped_key) or by_relpath.get(doc_relpath)
            if not edit:
                continue
            matched_edit_keys.add(scoped_key)
            matched_edit_ids.add(id(edit))

            if doc_relpath and not file_info.get("source_path"):
                file_info["source_path"] = doc_relpath
            if abs_fp and not file_info.get("filepath"):
                file_info["filepath"] = abs_fp

            target_folder = current_folder
            if edit.get("folder") and not file_info.get("is_overridden"):
                target_folder = str(edit["folder"])

            manual_tf = edit.get("target_filename")
            dest_key = str(manual_tf) if manual_tf else key

            if target_folder != current_folder or dest_key != key:
                container.pop(key, None)
                dest_container = _resolve_plan_folder_dict(
                    plan_dict, target_folder, create=True
                )
                if dest_container is None:
                    plan_dict[target_folder] = {}
                    dest_container = plan_dict[target_folder]
                if (
                    dest_key in dest_container
                    and dest_container[dest_key] is not file_info
                ):
                    dest_key = _disambiguate_key(dest_container, dest_key, is_file=True)
                dest_container[dest_key] = file_info
                file_info["folder"] = target_folder
                if abs_fp and db_base:
                    dest_base = (
                        os.path.join(db_base, target_folder)
                        if target_folder
                        else db_base
                    )
                    file_info["relative_source"] = safe_relpath(
                        abs_fp, dest_base
                    ).replace("\\", "/")

            if manual_tf:
                file_info["target_filename"] = dest_key
                file_info["rename_source"] = str(edit.get("rename_source") or "Manual")
                file_info["confirmed"] = bool(edit.get("confirmed", True))
                self.locked_files[dest_key] = target_folder
            elif edit.get("reverted_target_name"):
                file_info.pop("target_filename", None)
                file_info.pop("rename_source", None)
                file_info.pop("confirmed", None)
                file_info.pop("is_confirmed", None)
                file_info.pop("user_confirmed", None)

            if "is_locked" in edit:
                is_locked_val = bool(edit["is_locked"])
                file_info["is_locked"] = is_locked_val
                if is_locked_val:
                    self.locked_files[doc_relpath] = target_folder
                else:
                    self.locked_files.pop(doc_relpath, None)

            if "is_excluded" in edit:
                file_info["is_excluded"] = bool(edit["is_excluded"])
            if "is_checked" in edit:
                file_info["is_checked"] = bool(edit["is_checked"])
            if file_info.get("is_excluded"):
                file_info["is_checked"] = False
                if hasattr(self, "excluded_paths") and self.excluded_paths is not None:
                    self.excluded_paths.add(scoped_key)
            elif (
                "is_excluded" in edit
                and hasattr(self, "excluded_paths")
                and self.excluded_paths is not None
            ):
                self.excluded_paths.discard(scoped_key)

        # Re-insert renamed files that were pruned as in-place no-ops before target_filename was applied
        for scoped_key, edit in list(edits_map.items()):
            if scoped_key in matched_edit_keys or id(edit) in matched_edit_ids:
                continue
            manual_tf = edit.get("target_filename")
            target_folder = str(edit.get("folder") or "")
            abs_fp = str(edit.get("abs_filepath") or "")
            doc_relpath = str(edit.get("doc_relpath") or "")
            db_base = str(edit.get("db_base_dir") or self.base_dir or "")
            if not (manual_tf and abs_fp and os.path.lexists(abs_fp)):
                continue
            planned_dst = os.path.normcase(
                os.path.normpath(
                    os.path.abspath(
                        os.path.join(
                            self.base_dir or db_base, target_folder, str(manual_tf)
                        )
                    )
                )
            )
            if planned_dst == os.path.normcase(
                os.path.normpath(os.path.abspath(abs_fp))
            ):
                continue
            dest_container = _resolve_plan_folder_dict(
                plan_dict, target_folder, create=True
            )
            if dest_container is None:
                plan_dict[target_folder] = {}
                dest_container = plan_dict[target_folder]
            dest_key = str(manual_tf)
            if dest_key in dest_container:
                dest_key = _disambiguate_key(dest_container, dest_key, is_file=True)
            dest_base = (
                os.path.join(db_base, target_folder) if target_folder else db_base
            )
            restored_node: dict[str, Any] = {
                "__type__": "file",
                "source_path": doc_relpath,
                "source_root": db_base,
                "filepath": abs_fp,
                "relative_source": safe_relpath(abs_fp, dest_base).replace("\\", "/")
                if db_base
                else doc_relpath,
                "target_filename": dest_key,
                "folder": target_folder,
                "is_locked": bool(edit.get("is_locked", True)),
                "confirmed": bool(edit.get("confirmed", True)),
                "is_excluded": bool(edit.get("is_excluded", False)),
                "is_checked": bool(
                    edit.get("is_checked", not edit.get("is_excluded", False))
                ),
            }
            dest_container[dest_key] = restored_node
            self.locked_files[dest_key] = target_folder
            if doc_relpath and restored_node["is_locked"]:
                self.locked_files[doc_relpath] = target_folder

        def _prune_empty_auto_folders(curr: dict[str, Any], prefix: str = "") -> None:
            for k, v in list(curr.items()):
                if isinstance(v, dict) and v.get("__type__") != "file":
                    full = f"{prefix}/{k}" if prefix else k
                    _prune_empty_auto_folders(v, full)
                    if not v and full not in manual_folders and k not in manual_folders:
                        curr.pop(k, None)

        _prune_empty_auto_folders(plan_dict)

    def run_validation_worker(self: TUIHostProtocol) -> Any:
        """Asynchronously verify plan integrity in background worker thread."""
        epoch = int(getattr(self, "_validation_epoch", 0)) + 1
        setattr(self, "_validation_epoch", epoch)
        return _start_validation_worker(self, epoch)

    def _update_validation_state(self: TUIHostProtocol, result: dict[str, Any]) -> None:
        """Update UI controls, alert banner, and tree highlights based on validation result."""
        epoch = int(getattr(self, "_validation_epoch", 0)) + 1
        setattr(self, "_validation_epoch", epoch)
        self.verification_result = result or {}

        collisions = result.get("collisions", [])
        recoverable_types = ("target_collision", "duplicate_target")
        critical_collisions = [
            c for c in collisions if c.get("type") not in recoverable_types
        ]
        recoverable_collisions = list(
            (result.get("recoverable_collisions") or [])
            if "recoverable_collisions" in result
            else [c for c in collisions if c.get("type") in recoverable_types]
        )
        circular = result.get("circular_renames", [])
        invalid = result.get("invalid_renames", [])
        long_paths = result.get("long_paths", [])
        escaping = result.get("escaping_paths", [])

        broken_links = result.get("broken_links", [])
        unconfirmed = result.get("unconfirmed_renames", [])

        has_critical = bool(
            result.get("has_critical_errors")
            if "has_critical_errors" in result
            else (critical_collisions or circular or invalid or long_paths or escaping)
        )
        has_warnings = bool(recoverable_collisions or broken_links or unconfirmed)

        self.has_critical_errors = has_critical

        # Build path sets for tree node highlighting
        crit_paths = set()
        for c in critical_collisions:
            if c.get("path"):
                crit_paths.add(os.path.normpath(c["path"]))
            if c.get("source"):
                crit_paths.add(os.path.normpath(c["source"]))
            for s in c.get("sources", []):
                crit_paths.add(os.path.normpath(s))
        for r in circular:
            if r.get("path"):
                crit_paths.add(os.path.normpath(r["path"]))
            for p in r.get("cycle", []):
                crit_paths.add(os.path.normpath(p))
        for inv in invalid:
            if inv.get("path"):
                crit_paths.add(os.path.normpath(inv["path"]))
            if inv.get("source"):
                crit_paths.add(os.path.normpath(inv["source"]))
        for lp in long_paths:
            if lp.get("path"):
                crit_paths.add(os.path.normpath(lp["path"]))
            if lp.get("source"):
                crit_paths.add(os.path.normpath(lp["source"]))
        for ep in escaping:
            if ep.get("path"):
                crit_paths.add(os.path.normpath(ep["path"]))
            if ep.get("source"):
                crit_paths.add(os.path.normpath(ep["source"]))

        warn_paths = set()
        for rc in recoverable_collisions:
            if rc.get("path"):
                warn_paths.add(os.path.normpath(rc["path"]))
            if rc.get("source"):
                warn_paths.add(os.path.normpath(rc["source"]))
            for s in rc.get("sources", []):
                warn_paths.add(os.path.normpath(s))
        for bl in broken_links:
            if bl.get("path"):
                warn_paths.add(os.path.normpath(bl["path"]))
        for unc in unconfirmed:
            if unc.get("path"):
                warn_paths.add(os.path.normpath(unc["path"]))
            if unc.get("source"):
                warn_paths.add(os.path.normpath(unc["source"]))

        collision_paths = set()
        for c in list(collisions) + list(recoverable_collisions):
            if c.get("path"):
                collision_paths.add(os.path.normpath(c["path"]))
            if c.get("source"):
                collision_paths.add(os.path.normpath(c["source"]))
            for s in c.get("sources", []):
                collision_paths.add(os.path.normpath(s))

        self.critical_error_paths = crit_paths
        self.warning_paths = warn_paths
        self.collision_paths = collision_paths

        # Update Execute Button
        try:
            from app.core.path_utils import collect_empty_plan_folders

            btn_exec = self.query_one("#btn-execute", Button)
            exec_plan = self._get_executable_plan()
            has_exec_work = self._has_file_nodes(exec_plan) or bool(
                collect_empty_plan_folders(exec_plan)
            )

            if has_critical or not has_exec_work:
                btn_exec.disabled = True
                if has_critical:
                    btn_exec.tooltip = "Execution disabled: Plan contains blocking critical validation errors"
                elif not self.plan:
                    btn_exec.tooltip = EXECUTE_NEEDS_SCAN_TOOLTIP
                else:
                    btn_exec.tooltip = (
                        "Execution disabled: No files selected to execute"
                    )
            else:
                btn_exec.disabled = False
                btn_exec.tooltip = "Execute file sorting plan [Ctrl+E]"
        except Exception:
            pass

        # Update Alert Banner (preserve active runtime worker error banner until dismissed)
        if not getattr(self, "_runtime_error_message", None):
            try:
                alert_banner = self.query_one("#alert-banner", Static)
                set_actions = getattr(alert_banner, "set_actions_visible", None)
                if callable(set_actions):
                    set_actions(False)
                if has_critical:
                    alert_banner.display = True
                    alert_banner.remove_class("alert-warning")
                    alert_banner.add_class("alert-critical")

                    msgs = []
                    if critical_collisions:
                        msgs.append(
                            "⛔ CRITICAL FILE COLLISION(S) / STRUCTURAL DIRECTORY COLLISION(S) DETECTED:"
                        )
                        for c in critical_collisions:
                            dst_p = c.get("path", "")
                            msgs.append(
                                f"  • Destination: {dst_p} ({c.get('message', 'Collision')})"
                            )
                    if circular:
                        msgs.append("⛔ CIRCULAR RENAMING DEPENDENCY DETECTED:")
                        for r in circular:
                            msgs.append(f"  • {r.get('message')}")
                    if invalid:
                        msgs.append("⛔ INVALID FILENAME / STRUCTURE:")
                        for inv in invalid:
                            msgs.append(f"  • {inv.get('message')}")
                    if long_paths:
                        msgs.append("⛔ EXCEEDS PATH LENGTH LIMIT:")
                        for lp in long_paths:
                            msgs.append(f"  • {lp.get('message')}")
                    if escaping:
                        msgs.append("⛔ PATH TRAVERSAL / ESCAPING TARGET DETECTED:")
                        for ep in escaping:
                            msgs.append(f"  • {ep.get('message')}")

                    alert_str = "\n".join(msgs)
                    alert_banner.update(alert_str)
                    self.announce(f"Alert Banner: {alert_str}")
                elif has_warnings:
                    alert_banner.display = True
                    alert_banner.remove_class("alert-critical")
                    alert_banner.add_class("alert-warning")

                    msgs = ["⚠️ NON-FATAL WARNING(S) REPORTED (Execution unblocked):"]
                    for rc in recoverable_collisions:
                        dst_p = rc.get("path", "")
                        msgs.append(
                            f"  • Recoverable collision at {dst_p} ({rc.get('message', 'Collision')} — resolve on [Ctrl+E])"
                        )
                    for bl in broken_links:
                        msgs.append(f"  • {bl.get('message')}")
                    for unc in unconfirmed:
                        msgs.append(f"  • {unc.get('message')}")

                    alert_str = "\n".join(msgs)
                    alert_banner.update(alert_str)
                else:
                    alert_banner.display = False
                    alert_banner.remove_class("alert-critical")
                    alert_banner.remove_class("alert-warning")
                    alert_banner.update("")
            except Exception as e:
                logger.debug(f"Error updating alert banner: {e}")

        # Update node styling in tree view
        self._apply_tree_node_styles()

    @work(exclusive=True, thread=True, group="execute")
    def run_execute_worker(
        self: TUIHostProtocol,
        exec_plan_override: dict[str, Any] | None = None,
        *,
        clear_manual_edits: bool = True,
    ) -> None:
        """Execute moves in worker thread."""
        self._active_operation_kind = "execute"
        cancel_event = self._reset_cancel_event()
        self.call_from_thread(self._clear_runtime_error_banner, restore_validation=True)
        self.call_from_thread(self._show_progress_row, cancellable=True)
        retry_kwargs: dict[str, Any] = {
            "exec_plan_override": exec_plan_override,
            "clear_manual_edits": clear_manual_edits,
        }
        try:

            def move_progress_cb(
                update_or_prog: Any, stage: str | None = None, **kwargs: Any
            ) -> None:
                self.call_from_thread(
                    self._handle_progress_update, update_or_prog, stage, **kwargs
                )

            exec_plan = (
                exec_plan_override
                if exec_plan_override is not None
                else self._get_executable_plan()
            )
            from app.core.pipeline import PipelineLifecycleState, SortPipeline

            if (
                not hasattr(self, "pipeline")
                or self.pipeline is None
                or getattr(self.pipeline, "session", None) != self.app_session
            ):
                self.pipeline = SortPipeline(self.app_session)
                self.pipeline.add_state_change_hook(
                    self._handle_pipeline_state_transition
                )
                self.pipeline.add_telemetry_hook(self._handle_pipeline_telemetry)

            if self.pipeline.state != PipelineLifecycleState.PLANNED:
                self.pipeline.transition_to(PipelineLifecycleState.PLANNED)

            flush_trash = bool(self._pending_flush_trash)
            self._pending_flush_trash = False
            resume_exec = bool(getattr(self, "_pending_resume", False))
            setattr(self, "_pending_resume", False)

            settings_model = getattr(self.settings, "_settings_model", None)
            fields_set = getattr(settings_model, "model_fields_set", set()) or set()
            configured_policy = getattr(self.settings, "MOVE_ERROR_POLICY", None)
            if "MOVE_ERROR_POLICY" in fields_set and configured_policy:
                effective_error_policy = str(configured_policy)
            elif (
                isinstance(configured_policy, str)
                and configured_policy.strip().lower() != "rollback"
            ):
                effective_error_policy = configured_policy
            else:
                effective_error_policy = "partial_commit"

            result = self.pipeline.execute(
                exec_plan,
                progress_callback=move_progress_cb,
                cancel_check=cancel_event.is_set,
                resume=resume_exec,
                flush_trash=flush_trash,
                flush_trashed_only=flush_trash,
                error_policy=effective_error_policy,
            )
            summary = result.summary
            is_cancelled = bool(
                getattr(result, "cancelled", False)
                or (isinstance(summary, dict) and summary.get("cancelled"))
            )
            if is_cancelled:
                moved_count = (
                    len(result.moved) + len(result.quarantined) + len(result.staged)
                )
                if moved_count == 0 and isinstance(summary, dict):
                    raw_moves = int(summary.get("moves") or summary.get("moved") or 0)
                    moved_count = max(0, raw_moves - len(result.trashed))
                if moved_count > 0 or len(result.trashed) > 0:
                    (
                        exec_keys,
                        exec_rels,
                        exec_abs,
                        exec_locks,
                        exec_excls,
                        exec_empty,
                        moved_relpath_map,
                        trashed_relpaths,
                    ) = SortPipelineMixin._collect_executed_plan_identities(
                        self, exec_plan, result, executed_only=True
                    )
                    pending_queue = getattr(self, "_pending_persistence", None)
                    if pending_queue is not None and pending_queue.has_pending():
                        pending_queue.flush_to_storage(
                            self,
                            executed_keys=exec_keys,
                            executed_relpaths=exec_rels,
                            executed_abs_paths=exec_abs,
                            executed_empty_folders=exec_empty,
                            moved_relpath_map=moved_relpath_map,
                            trashed_relpaths=trashed_relpaths,
                            flush_all=False,
                        )
                    SortPipelineMixin._prune_executed_plan_state(
                        self, exec_plan, result, executed_only=True
                    )
                    SortPipelineMixin._prune_executed_files_from_plan(
                        self,
                        pruned_relpaths=exec_rels,
                        pruned_abs_paths=exec_abs,
                        pruned_lock_keys=exec_locks,
                        pruned_excl_ids=exec_excls,
                    )
                    self.call_from_thread(self.rebuild_tree, run_validation=False)
                undo_hint = " [Ctrl+Z] Undo available." if moved_count > 0 else ""
                file_word = "file" if moved_count == 1 else "files"
                cancel_msg = (
                    f"Execution cancelled. {moved_count} {file_word} moved before stopping."
                    f"{undo_hint}"
                )
                self.call_from_thread(self.update_status, cancel_msg)
                self.call_from_thread(self.announce, cancel_msg, priority="assertive")
                return

            pending_queue = getattr(self, "_pending_persistence", None)
            if pending_queue is not None and pending_queue.has_pending():
                (
                    exec_keys,
                    exec_rels,
                    exec_abs,
                    _,
                    _,
                    exec_empty,
                    moved_relpath_map,
                    trashed_relpaths,
                ) = SortPipelineMixin._collect_executed_plan_identities(
                    self, exec_plan, result
                )
                if clear_manual_edits and not result.failed:
                    pending_queue.flush_to_storage(
                        self,
                        moved_relpath_map=moved_relpath_map,
                        trashed_relpaths=trashed_relpaths,
                        flush_all=True,
                    )
                else:
                    pending_queue.flush_to_storage(
                        self,
                        executed_keys=exec_keys,
                        executed_relpaths=exec_rels,
                        executed_abs_paths=exec_abs,
                        executed_empty_folders=exec_empty,
                        moved_relpath_map=moved_relpath_map,
                        trashed_relpaths=trashed_relpaths,
                        flush_all=False,
                    )

            if clear_manual_edits:
                self._clear_manual_plan_edits()
            else:
                SortPipelineMixin._prune_executed_plan_state(self, exec_plan, result)
                if hasattr(self, "selected_paths") and self.selected_paths is not None:
                    self.selected_paths.clear()
                setattr(self, "_clear_exhausted_filter_after_scan", True)
                self.call_from_thread(self.update_status)
            if result.failed:
                msg = (
                    f"Execution completed with {len(result.failed)} failed item(s). "
                    f"Verified moves preserved; retry available in verification report."
                )
            else:
                reversible_count = (
                    len(result.moved) + len(result.quarantined) + len(result.staged)
                )
                if (
                    reversible_count == 0
                    and isinstance(summary, dict)
                    and not (summary.get("audit_report") or {}).get("records")
                ):
                    raw_moves = int(summary.get("moves") or 0)
                    reversible_count = max(0, raw_moves - len(result.trashed))
                undo_hint = " [Ctrl+Z] Undo available." if reversible_count > 0 else ""
                held_items = list(getattr(result, "held", None) or [])
                held_hint = (
                    f" {len(held_items)} ambiguous file(s) held in place (Ctrl+Y to review)."
                    if held_items
                    else ""
                )
                msg = f"Execution completed successfully! {result.describe()}{held_hint}{undo_hint}"
            self.call_from_thread(self.announce, msg)
            from app.core.plan_format import format_trash_handoff_warning

            warn_msg = format_trash_handoff_warning(
                summary.get("trash_handoff") if isinstance(summary, dict) else None
            )
            if warn_msg:
                from app.ui.notifications import notify

                self.call_from_thread(self.announce, warn_msg)
                self.call_from_thread(lambda: notify(warn_msg, type="warning"))

            from app.core.audit_reporter import resolve_audit_report

            sess_base = self.app_session.base_dir if self.app_session else None
            base_dir: str = (
                sess_base
                if isinstance(sess_base, str) and sess_base
                else (self.base_dir or ".")
            )
            sess_id = (
                summary.get("session_id")
                if isinstance(summary, dict)
                else result.session_id
            )
            audit_report = resolve_audit_report(
                summary.get("audit_report") if isinstance(summary, dict) else None,
                base_dir,
                exec_plan,
                session_id=sess_id,
            )

            if audit_report:
                self.call_from_thread(self.action_open_audit_report, audit_report)
            # Rescan last: the scan worker replaces the AppSession this worker uses.
            self.call_from_thread(self._start_scan)
        except Exception as e:
            self._handle_worker_failure("execute", e, retry_kwargs=retry_kwargs)
        finally:
            if getattr(self, "_active_operation_kind", None) == "execute":
                self._active_operation_kind = None
            self.call_from_thread(self.reset_progress_bar)

    def _collect_executed_plan_identities(
        self: TUIHostProtocol,
        exec_plan: dict[str, Any],
        result: Any,
        *,
        executed_only: bool = False,
    ) -> tuple[
        set[str],
        set[str],
        set[str],
        set[str],
        set[str],
        set[str],
        dict[str, str],
        set[str],
    ]:
        """Collect normalized identities of successfully executed (non-failed, non-skipped) files."""
        from app.core.path_utils import collect_empty_plan_folders
        from app.ui.mixins.selection import (
            _make_manual_edit_key,
            _resolve_source_identity,
        )
        from app.ui.mixins.tree_view import resolve_file_selection_id

        failed_paths: set[str] = set()
        for item in getattr(result, "failed", None) or []:
            src = item[0] if isinstance(item, (tuple, list)) and item else item
            if isinstance(src, str) and src:
                failed_paths.add(os.path.normpath(src).replace("\\", "/").lstrip("/"))
        for src in getattr(result, "skipped", None) or []:
            if isinstance(src, str) and src:
                failed_paths.add(os.path.normpath(src).replace("\\", "/").lstrip("/"))

        moved_norm_paths: set[str] = set()
        moved_norm_case_paths: set[str] = set()
        trashed_norm_paths: set[str] = set()
        for attr in ("moved", "quarantined", "staged", "trashed"):
            for src in getattr(result, attr, None) or []:
                if isinstance(src, str) and src:
                    norm_src = os.path.normpath(src).replace("\\", "/").lstrip("/")
                    moved_norm_paths.add(norm_src)
                    moved_norm_case_paths.add(os.path.normcase(norm_src))
                    if attr == "trashed":
                        trashed_norm_paths.add(norm_src)

        exec_files = (
            self._collect_file_nodes_from_dict(exec_plan)
            if isinstance(exec_plan, dict)
            else []
        )
        pruned_edit_keys: set[str] = set()
        pruned_relpaths: set[str] = set(moved_norm_paths)
        pruned_abs_paths: set[str] = set()
        pruned_lock_keys: set[str] = set(moved_norm_paths)
        pruned_excl_ids: set[str] = set()
        moved_relpath_map: dict[str, str] = {}
        trashed_relpaths: set[str] = set(trashed_norm_paths)

        for fi in exec_files:
            file_key = str(fi.get("key") or fi.get("target_filename") or "")
            folder = str(fi.get("folder") or "")
            db_base, doc_relpath, abs_fp = _resolve_source_identity(
                self,
                file_key=file_key,
                filepath=fi.get("filepath"),
                info=fi,
            )
            norm_rel = doc_relpath.replace("\\", "/").lstrip("/") if doc_relpath else ""
            norm_abs = (
                os.path.normpath(abs_fp).replace("\\", "/").lstrip("/")
                if abs_fp
                else ""
            )
            if (norm_rel and norm_rel in failed_paths) or (
                norm_abs and norm_abs in failed_paths
            ):
                continue

            if executed_only:
                cand_norms: set[str] = set()
                if norm_rel:
                    cand_norms.add(norm_rel)
                if norm_abs:
                    cand_norms.add(norm_abs)
                for raw_cand in (fi.get("filepath"), fi.get("source_path")):
                    if isinstance(raw_cand, str) and raw_cand:
                        cand_norms.add(
                            os.path.normpath(raw_cand).replace("\\", "/").lstrip("/")
                        )
                if not any(
                    c in moved_norm_paths
                    or os.path.normcase(c) in moved_norm_case_paths
                    for c in cand_norms
                ):
                    continue

            if doc_relpath:
                pruned_edit_keys.add(_make_manual_edit_key(db_base, doc_relpath))
                pruned_relpaths.add(norm_rel)
                pruned_lock_keys.add(doc_relpath)
                pruned_lock_keys.add(norm_rel)
                if (norm_rel and norm_rel in trashed_norm_paths) or (
                    norm_abs and norm_abs in trashed_norm_paths
                ):
                    trashed_relpaths.add(norm_rel)
                else:
                    clean_folder = folder.replace("\\", "/").strip("/")
                    target_name = str(
                        fi.get("target_filename") or os.path.basename(doc_relpath)
                    )
                    if clean_folder and target_name:
                        moved_relpath_map[norm_rel] = f"{clean_folder}/{target_name}"
                    elif target_name:
                        moved_relpath_map[norm_rel] = target_name
            if abs_fp:
                norm_abs_case = os.path.normcase(os.path.normpath(abs_fp))
                pruned_abs_paths.add(norm_abs_case)
                pruned_lock_keys.add(abs_fp)
                pruned_excl_ids.add(os.path.normpath(abs_fp).replace("\\", "/"))
            for cand in (
                file_key,
                fi.get("target_filename"),
                fi.get("source_path"),
                fi.get("filepath"),
            ):
                if isinstance(cand, str) and cand:
                    pruned_lock_keys.add(cand)
            pid = resolve_file_selection_id(self, fi, file_key, folder)
            if pid:
                pruned_lock_keys.add(pid)
                pruned_excl_ids.add(pid)

        executed_empty_folders: set[str] = (
            set()
            if executed_only
            else (
                set(collect_empty_plan_folders(exec_plan))
                if isinstance(exec_plan, dict)
                else set()
            )
        )
        return (
            pruned_edit_keys,
            pruned_relpaths,
            pruned_abs_paths,
            pruned_lock_keys,
            pruned_excl_ids,
            executed_empty_folders,
            moved_relpath_map,
            trashed_relpaths,
        )

    def _prune_executed_files_from_plan(
        self: TUIHostProtocol,
        *,
        pruned_relpaths: set[str],
        pruned_abs_paths: set[str],
        pruned_lock_keys: set[str],
        pruned_excl_ids: set[str],
    ) -> None:
        """Remove executed file nodes from ``self.plan`` and ``selected_paths`` while keeping unmoved files."""
        from app.ui.mixins.selection import _resolve_source_identity
        from app.ui.mixins.tree_view import resolve_file_selection_id

        plan_dict = getattr(self, "plan", None)
        if not isinstance(plan_dict, dict):
            return

        pruned_rel_case = {os.path.normcase(p) for p in pruned_relpaths if p}
        manual_folders: set[str] = set(getattr(self, "_manual_empty_folders", set()))

        def _prune_subtree(curr: dict[str, Any], prefix: str = "") -> None:
            for k, v in list(curr.items()):
                if not isinstance(v, dict):
                    continue
                if v.get("__type__") == "file":
                    file_key = str(v.get("key") or k or "")
                    folder = str(v.get("folder") or prefix)
                    _, doc_relpath, abs_fp = _resolve_source_identity(
                        self,
                        file_key=file_key,
                        filepath=v.get("filepath"),
                        info=v,
                    )
                    norm_rel = (
                        doc_relpath.replace("\\", "/").lstrip("/")
                        if doc_relpath
                        else ""
                    )
                    norm_abs_case = (
                        os.path.normcase(os.path.normpath(abs_fp)) if abs_fp else ""
                    )
                    pid = resolve_file_selection_id(self, v, file_key, folder)
                    if (
                        (norm_rel and os.path.normcase(norm_rel) in pruned_rel_case)
                        or (norm_abs_case and norm_abs_case in pruned_abs_paths)
                        or (pid and pid in pruned_excl_ids)
                        or (
                            isinstance(v.get("filepath"), str)
                            and v["filepath"] in pruned_lock_keys
                        )
                    ):
                        curr.pop(k, None)
                else:
                    full = f"{prefix}/{k}" if prefix else k
                    _prune_subtree(v, full)
                    if not v and full not in manual_folders and k not in manual_folders:
                        curr.pop(k, None)

        _prune_subtree(plan_dict)

        selected = getattr(self, "selected_paths", None)
        if isinstance(selected, set):
            for sp in list(selected):
                norm_sp = str(sp).replace("\\", "/").lstrip("/")
                norm_sp_case = os.path.normcase(os.path.normpath(str(sp)))
                if (
                    sp in pruned_excl_ids
                    or sp in pruned_lock_keys
                    or os.path.normcase(norm_sp) in pruned_rel_case
                    or norm_sp_case in pruned_abs_paths
                ):
                    selected.discard(sp)

    def _prune_executed_plan_state(
        self: TUIHostProtocol,
        exec_plan: dict[str, Any],
        result: Any,
        *,
        executed_only: bool = False,
    ) -> None:
        """Prune moved files from manual edits, locks, and exclusions after a partial sort."""
        (
            pruned_edit_keys,
            pruned_relpaths,
            pruned_abs_paths,
            pruned_lock_keys,
            pruned_excl_ids,
            executed_empty_folders,
            _,
            _,
        ) = SortPipelineMixin._collect_executed_plan_identities(
            self, exec_plan, result, executed_only=executed_only
        )

        edits_map = getattr(self, "_manual_plan_edits", None)
        locked_map = getattr(self, "locked_files", None)
        excluded_set = getattr(self, "excluded_paths", None)
        manual_folders = getattr(self, "_manual_empty_folders", None)

        if isinstance(edits_map, dict):
            for k in list(edits_map.keys()):
                entry = edits_map.get(k) or {}
                e_rel = (
                    str(entry.get("doc_relpath") or "").replace("\\", "/").lstrip("/")
                )
                e_abs = str(entry.get("abs_filepath") or "")
                e_abs_norm = os.path.normcase(os.path.normpath(e_abs)) if e_abs else ""
                if (
                    k in pruned_edit_keys
                    or (e_rel and e_rel in pruned_relpaths)
                    or (e_abs_norm and e_abs_norm in pruned_abs_paths)
                ):
                    edits_map.pop(k, None)

        if isinstance(locked_map, dict):
            for k in list(locked_map.keys()):
                norm_k = str(k).replace("\\", "/").lstrip("/")
                if k in pruned_lock_keys or norm_k in pruned_relpaths:
                    locked_map.pop(k, None)

        if isinstance(excluded_set, set):
            for pid in list(excluded_set):
                norm_pid = str(pid).replace("\\", "/").lstrip("/")
                if (
                    pid in pruned_excl_ids
                    or pid in pruned_edit_keys
                    or norm_pid in pruned_relpaths
                ):
                    excluded_set.discard(pid)

        if isinstance(manual_folders, set):
            for empty_fld in executed_empty_folders:
                manual_folders.discard(empty_fld)

        pending_queue = getattr(self, "_pending_persistence", None)
        has_pending_queue = bool(
            pending_queue is not None and pending_queue.has_pending()
        )
        if not (
            edits_map
            or locked_map
            or excluded_set
            or manual_folders
            or has_pending_queue
        ):
            staging_history = getattr(self, "_staging_history", None)
            if staging_history is not None:
                staging_history.clear()
