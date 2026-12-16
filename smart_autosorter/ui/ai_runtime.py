"""TUI AI runtime polling and safe mock-session auto-rescan helpers."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import weakref
from collections.abc import Callable
from typing import Any

import smart_autosorter.core.downloader as _downloader
import smart_autosorter.core.model_registry as _model_registry
from smart_autosorter.core.path_utils import (
    _is_plan_leaf_node,
    collect_empty_plan_folders,
)
from smart_autosorter.core.shared_registry import SharedModelRegistry

logger = logging.getLogger(__name__)


def _env_dir_fingerprint() -> tuple[str, ...]:
    """Return lightweight environment variables that can redirect model directories."""
    return (
        os.environ.get("SORTIFY_APP_DIR", ""),
        os.environ.get("XDG_DATA_HOME", ""),
        os.environ.get("LOCALAPPDATA", ""),
        os.environ.get("HOME", ""),
        os.environ.get("GENERATIVE_NAMING_PATH", ""),
    )


def _settings_str(settings: Any, attr: str) -> str:
    """Safely extract a string setting value without touching disk."""
    if settings is None:
        return ""
    val = getattr(settings, attr, "")
    return str(val or "")


def collect_model_dir_metadata(model_dir: str) -> dict[str, Any]:
    """Collect ONNX model directory metadata off-thread (readonly flag, file sizes, tracked entries)."""
    readonly_bundle = bool(_downloader.is_readonly_bundle_dir(model_dir))
    onnx_file = os.path.join(model_dir, "model.onnx")
    tmp_file = os.path.join(model_dir, "model.onnx.tmp")

    model_exists = False
    with contextlib.suppress(OSError):
        model_exists = os.path.exists(onnx_file) and os.path.getsize(onnx_file) > 0

    tmp_exists = False
    tmp_size_bytes = 0
    with contextlib.suppress(OSError):
        if os.path.exists(tmp_file):
            tmp_exists = True
            tmp_size_bytes = int(os.path.getsize(tmp_file))

    tracked_names = _downloader._get_tracked_onnx_filenames()
    has_tracked_or_tmp = False
    if os.path.isdir(model_dir):
        with contextlib.suppress(OSError):
            for entry in os.listdir(model_dir):
                if entry in tracked_names or entry.endswith(".tmp"):
                    has_tracked_or_tmp = True
                    break

    return {
        "model_dir": model_dir,
        "readonly_bundle": readonly_bundle,
        "model_exists": model_exists,
        "tmp_exists": tmp_exists,
        "tmp_size_bytes": tmp_size_bytes,
        "has_tracked_or_tmp": has_tracked_or_tmp,
    }


class ModelInspectionCoordinator:
    """Shared async coordinator that offloads synchronous model inspections to worker threads.

    Deduplicates concurrent requests for the same inspection key on the active event loop
    and issues monotonic generation tokens so stale worker completions never overwrite
    newer UI state.
    """

    def __init__(self) -> None:
        self._generation: int = 0
        self._in_flight_by_loop: weakref.WeakKeyDictionary[
            asyncio.AbstractEventLoop, dict[tuple[Any, ...], asyncio.Task[Any]]
        ] = weakref.WeakKeyDictionary()
        self._cache: dict[tuple[Any, ...], dict[str, Any]] = {}
        self._force_nonce: int = 0

    def next_generation(self) -> int:
        """Return a strictly increasing generation token for caller staleness checks."""
        self._generation += 1
        return self._generation

    def clear_cache(self) -> None:
        """Clear in-memory preview cache entries."""
        self._cache.clear()

    def _loop_tasks(self) -> dict[tuple[Any, ...], asyncio.Task[Any]]:
        loop = asyncio.get_running_loop()
        tasks = self._in_flight_by_loop.get(loop)
        if tasks is None:
            tasks = {}
            self._in_flight_by_loop[loop] = tasks
        return tasks

    @staticmethod
    def _ai_runtime_key(
        settings: Any = None, model_dir: str | None = None
    ) -> tuple[Any, ...]:
        consent = getattr(settings, "AI_CONSENT_GRANTED", None) is True
        onnx_ready = _downloader.is_onnxruntime_available()
        reg = SharedModelRegistry._instance
        onnx_health = (
            str(reg.get_model_health("onnx_embeddings").get("status", ""))
            if reg is not None
            else ""
        )
        if onnx_health == "UNINITIALIZED":
            onnx_health = ""
        dm = _downloader.DownloadManager._instance
        dm_sig: tuple[Any, ...]
        if dm is None:
            dm_sig = ("IDLE", False, 0, "")
        else:
            raw_progress = float(dm.state.get("progress", 0.0) or 0.0)
            pct = int(round(min(100.0, max(0.0, raw_progress * 100.0))))
            dm_sig = (
                str(dm.status),
                bool(dm.state.get("is_downloading", False)),
                pct,
                str(dm.state.get("error") or ""),
            )
        return (
            "ai_runtime",
            consent,
            onnx_ready,
            onnx_health,
            model_dir or "",
            dm_sig,
            _env_dir_fingerprint(),
        )

    @staticmethod
    def _local_bundle_key(model_dir: str | None = None) -> tuple[Any, ...]:
        dm = _downloader.DownloadManager._instance
        dm_sig: tuple[Any, ...]
        if dm is None:
            dm_sig = ("IDLE", False, 0, "")
        else:
            raw_progress = float(dm.state.get("progress", 0.0) or 0.0)
            pct = int(round(min(100.0, max(0.0, raw_progress * 100.0))))
            dm_sig = (
                str(dm.status),
                bool(dm.state.get("is_downloading", False)),
                pct,
                str(dm.state.get("error") or ""),
            )
        return (
            "local_bundle",
            model_dir or "",
            _downloader.is_onnxruntime_available(),
            dm_sig,
            _env_dir_fingerprint(),
        )

    @staticmethod
    def _generative_key(settings: Any = None) -> tuple[Any, ...]:
        return (
            "generative",
            _settings_str(settings, "GENERATIVE_MODEL_PATH"),
            _env_dir_fingerprint(),
        )

    @staticmethod
    def _easyocr_key(settings: Any = None) -> tuple[Any, ...]:
        return (
            "easyocr",
            _settings_str(settings, "EASYOCR_MODEL_DIR"),
            _env_dir_fingerprint(),
        )

    @staticmethod
    def _whisper_key(settings: Any = None) -> tuple[Any, ...]:
        return (
            "whisper",
            _settings_str(settings, "WHISPER_CMD"),
            _settings_str(settings, "FFMPEG_PATH"),
            _env_dir_fingerprint(),
        )

    def get_cached_ai_runtime_state(
        self, settings: Any = None, model_dir: str | None = None
    ) -> dict[str, Any] | None:
        """Return last cached ``get_ai_runtime_state`` dict for instant UI compose, if any."""
        cached = self._cache.get(self._ai_runtime_key(settings, model_dir))
        return dict(cached) if cached is not None else None

    def get_cached_local_model_bundle(
        self, model_dir: str | None = None
    ) -> dict[str, Any] | None:
        """Return last cached ``inspect_local_model_bundle`` dict for instant UI compose, if any."""
        cached = self._cache.get(self._local_bundle_key(model_dir))
        return dict(cached) if cached is not None else None

    def get_cached_generative_runtime_state(
        self, settings: Any = None
    ) -> dict[str, Any] | None:
        """Return last cached ``inspect_generative_runtime_state`` dict for instant UI compose, if any."""
        cached = self._cache.get(self._generative_key(settings))
        return dict(cached) if cached is not None else None

    async def _run_deduped(
        self,
        cache_key: tuple[Any, ...],
        fn: Callable[..., dict[str, Any]],
        *args: Any,
        force: bool = False,
        **kwargs: Any,
    ) -> dict[str, Any]:
        tasks = self._loop_tasks()
        if force:
            self._force_nonce += 1
            inflight_key: tuple[Any, ...] = (cache_key, self._force_nonce)
        else:
            inflight_key = cache_key

        existing = tasks.get(inflight_key)
        if existing is not None and not existing.done():
            result = await asyncio.shield(existing)
            return dict(result)

        async def _worker() -> dict[str, Any]:
            return await asyncio.to_thread(fn, *args, **kwargs)

        task: asyncio.Task[dict[str, Any]] = asyncio.create_task(_worker())
        tasks[inflight_key] = task

        def _cleanup(done_task: asyncio.Task[Any]) -> None:
            if tasks.get(inflight_key) is done_task:
                tasks.pop(inflight_key, None)

        task.add_done_callback(_cleanup)
        result = await asyncio.shield(task)
        if isinstance(result, dict):
            self._cache[cache_key] = dict(result)
            return dict(result)
        return result

    async def get_ai_runtime_state(
        self,
        settings: Any = None,
        model_dir: str | None = None,
        *,
        force: bool = False,
    ) -> dict[str, Any]:
        """Run ``get_ai_runtime_state`` off-thread with concurrent request deduplication."""
        key = self._ai_runtime_key(settings, model_dir)
        return await self._run_deduped(
            key,
            _downloader.get_ai_runtime_state,
            settings,
            model_dir=model_dir,
            force=force,
        )

    async def inspect_local_model_bundle(
        self,
        model_dir: str | None = None,
        *,
        force: bool = False,
    ) -> dict[str, Any]:
        """Run ``inspect_local_model_bundle`` off-thread with concurrent request deduplication."""
        key = self._local_bundle_key(model_dir)
        return await self._run_deduped(
            key,
            _downloader.inspect_local_model_bundle,
            model_dir=model_dir,
            force=force,
        )

    async def inspect_generative_runtime_state(
        self,
        settings: Any = None,
        *,
        force: bool = False,
    ) -> dict[str, Any]:
        """Run ``inspect_generative_runtime_state`` off-thread with concurrent request deduplication."""
        key = self._generative_key(settings)
        return await self._run_deduped(
            key,
            _downloader.inspect_generative_runtime_state,
            settings=settings,
            force=force,
        )

    async def inspect_easyocr_runtime_state(
        self,
        settings: Any = None,
        *,
        force: bool = False,
    ) -> dict[str, Any]:
        """Run ``inspect_easyocr_runtime_state`` off-thread with concurrent request deduplication."""
        key = self._easyocr_key(settings)
        return await self._run_deduped(
            key,
            _model_registry.inspect_easyocr_runtime_state,
            settings,
            force=force,
        )

    async def inspect_whisper_runtime_state(
        self,
        settings: Any = None,
        *,
        force: bool = False,
    ) -> dict[str, Any]:
        """Run ``inspect_whisper_runtime_state`` off-thread with concurrent request deduplication."""
        key = self._whisper_key(settings)
        return await self._run_deduped(
            key,
            _model_registry.inspect_whisper_runtime_state,
            settings,
            force=force,
        )


_inspection_coordinator: ModelInspectionCoordinator | None = None


def get_model_inspection_coordinator() -> ModelInspectionCoordinator:
    """Return the shared TUI ``ModelInspectionCoordinator`` singleton."""
    global _inspection_coordinator
    if _inspection_coordinator is None:
        _inspection_coordinator = ModelInspectionCoordinator()
    return _inspection_coordinator


def reset_model_inspection_coordinator() -> None:
    """Reset the shared TUI ``ModelInspectionCoordinator`` singleton (primarily for tests)."""
    global _inspection_coordinator
    _inspection_coordinator = None


def compute_ai_poll_token(host: Any) -> tuple[Any, ...]:
    """Build an in-memory token of consent, ONNX readiness, and DownloadManager state without disk stat calls."""
    consent = getattr(host.settings, "AI_CONSENT_GRANTED", None) is True
    onnx_ready = _downloader.is_onnxruntime_available()
    reg = SharedModelRegistry._instance
    onnx_health = (
        str(reg.get_model_health("onnx_embeddings").get("status", ""))
        if reg is not None
        else ""
    )
    if onnx_health == "UNINITIALIZED":
        onnx_health = ""
    dm = _downloader.DownloadManager._instance
    if dm is None:
        return (consent, onnx_ready, onnx_health, "IDLE", False, 0, "")
    is_downloading = bool(dm.state.get("is_downloading", False))
    raw_progress = float(dm.state.get("progress", 0.0) or 0.0)
    pct = int(round(min(100.0, max(0.0, raw_progress * 100.0))))
    err = str(dm.state.get("error") or "")
    return (
        consent,
        onnx_ready,
        onnx_health,
        str(dm.status),
        is_downloading,
        pct,
        err,
    )


def _is_leaf_file_entry(node: dict[str, Any]) -> bool:
    """Return True when ``node`` represents a leaf file or directory-cleanup entry in a sorting plan."""
    if _is_plan_leaf_node(node):
        return node.get("__type__") == "file"
    if node.get("node_type") == "file":
        return True
    if node.get("node_type") == "directory":
        return False
    return any(
        key in node
        for key in (
            "relative_source",
            "target_filename",
            "source_path",
            "filepath",
            "original_path",
        )
    )


def plan_has_manual_modifications(host: Any) -> bool:
    """Return True if the current plan has manual edits, empty folders, locks, or manual exclusions."""
    staging_history = getattr(host, "_staging_history", None)
    pending_persistence = getattr(host, "_pending_persistence", None)
    if (
        bool(getattr(host, "_manual_plan_edits", None))
        or bool(getattr(host, "_manual_empty_folders", None))
        or bool(getattr(host, "locked_files", None))
        or (
            staging_history is not None
            and hasattr(staging_history, "can_undo")
            and bool(staging_history.can_undo())
        )
        or (
            pending_persistence is not None
            and hasattr(pending_persistence, "has_pending")
            and bool(pending_persistence.has_pending())
        )
    ):
        return True

    raw_plan = getattr(host, "plan", None)
    plan_tree = getattr(raw_plan, "plan_tree", None)
    if plan_tree is None:
        plan_tree = getattr(raw_plan, "nodes", None)
    if plan_tree is None:
        plan_tree = getattr(raw_plan, "plan", raw_plan)
    if not isinstance(plan_tree, dict):
        return False

    if collect_empty_plan_folders(plan_tree):
        return True

    def _has_node_override(tree: dict[str, Any]) -> bool:
        for name, node in tree.items():
            if str(name).startswith("__") or not isinstance(node, dict):
                continue
            if _is_leaf_file_entry(node):
                is_auto_skipped_duplicate = (
                    bool(node.get("is_duplicate"))
                    and node.get("duplicate_action") == "skip"
                    and bool(node.get("duplicate_resolved"))
                )
                has_manual_exclusion = (
                    bool(node.get("is_excluded")) or node.get("is_checked") is False
                ) and not is_auto_skipped_duplicate
                if (
                    bool(node.get("is_locked"))
                    or bool(node.get("locked"))
                    or bool(node.get("confirmed"))
                    or bool(node.get("destination_override"))
                    or bool(node.get("is_overridden"))
                    or bool(node.get("manual_edit"))
                    or bool(node.get("excluded"))
                    or has_manual_exclusion
                ):
                    return True
            elif not _is_plan_leaf_node(node) and _has_node_override(node):
                return True
        return False

    return _has_node_override(plan_tree)


def is_mock_or_degraded_session(host: Any) -> bool:
    """Return True when an existing scan session or plan used mock/TF-IDF fallback embeddings."""
    session = getattr(host, "app_session", None)
    plan = getattr(host, "plan", {})
    has_files = (
        bool(host._has_file_nodes(plan))
        if hasattr(host, "_has_file_nodes")
        else bool(plan)
    )
    if session is None and not has_files:
        return False
    if session is not None:
        if getattr(session, "is_mock", False):
            return True
        analyzer = getattr(session, "analyzer", None)
        emb = getattr(analyzer, "embedding_manager", None)
        if emb is not None:
            if getattr(emb, "is_mock", False) or getattr(emb, "is_degraded", False):
                return True
            return False

    from smart_autosorter.core.shared_registry import SharedModelRegistry

    registry = SharedModelRegistry._instance
    if registry is not None:
        onnx_health = registry.get_model_health("onnx_embeddings")
        if onnx_health.get("status") in ("DEGRADED_FALLBACK", "FAILED"):
            return True
        gen_health = registry.get_model_health("generative_naming")
        if gen_health.get("status") in ("DEGRADED_FALLBACK", "FAILED"):
            return False

    recovery_action = getattr(plan, "recovery_action", None)
    if recovery_action is None and isinstance(plan, dict):
        recovery_action = plan.get("recovery_action")
    if recovery_action == "CONFIGURE_GENERATIVE_MODEL":
        return False

    model_status = getattr(plan, "model_status", None)
    if model_status is None and isinstance(plan, dict):
        model_status = plan.get("model_status")
    return model_status == "DEGRADED_FALLBACK"


def should_auto_rescan_mock_session(host: Any) -> bool:
    """Return True if an unedited mock/fallback plan can be safely upgraded with active AI embeddings."""
    base_dir = getattr(host, "base_dir", None)
    s_dirs = getattr(host, "source_dirs", None) or ([base_dir] if base_dir else [])
    if not s_dirs or not any(os.path.exists(d) for d in s_dirs):
        return False
    if host._running_pipeline_worker() is not None or getattr(
        host, "_daemon_is_moving", False
    ):
        return False
    if not is_mock_or_degraded_session(host):
        return False
    return not plan_has_manual_modifications(host)


def _compute_in_memory_ai_state(settings: Any) -> tuple[str, str] | None:
    """Return ``(state, badge)`` when determinable purely in memory without disk I/O."""
    consent = getattr(settings, "AI_CONSENT_GRANTED", None) if settings else None
    if consent is not True:
        return ("disabled", "[AI: Disabled]")
    dm = _downloader.DownloadManager._instance
    if dm is not None and bool(dm.state.get("is_downloading", False)):
        raw_progress = float(dm.state.get("progress", 0.0) or 0.0)
        pct = int(round(min(100.0, max(0.0, raw_progress * 100.0))))
        badge = f"[AI: Downloading {pct}%]" if pct > 0 else "[AI: Downloading]"
        return ("downloading", badge)
    return None


def trigger_ai_active_rescan_if_eligible(
    host: Any, *, runtime_state: dict[str, Any] | None = None
) -> None:
    """Re-scan an unedited mock session when verified AI weights and ONNX Runtime are active."""
    host._pending_ai_active_rescan = False
    state = (
        runtime_state
        if runtime_state is not None
        else _downloader.get_ai_runtime_state(host.settings)
    )
    if state.get("state") != "active":
        return
    base_dir = getattr(host, "base_dir", None)
    if not getattr(host, "source_dirs", None) and base_dir:
        host.source_dirs = [base_dir]
    if should_auto_rescan_mock_session(host):
        host.announce(
            "Upgrading unedited sorting plan with verified AI embeddings...",
            priority="polite",
        )
        host._start_scan()


def _apply_ai_runtime_poll_result(
    host: Any,
    runtime: dict[str, Any],
    *,
    prev_badge: str | None,
    prev_state: str | None,
) -> None:
    """Apply a fetched AI runtime state dict to ``host`` on the main event loop."""
    new_badge = str(runtime["badge"])
    new_state = str(runtime["state"])
    host._last_ai_badge = new_badge
    host._last_ai_state = new_state
    host._last_ai_poll_token = host._compute_ai_poll_token()
    host._pending_ai_poll_token = None

    if prev_badge is None or prev_badge != new_badge:
        host.update_status()

    if prev_state is not None and prev_state != "active" and new_state == "active":
        if prev_state == "downloading":
            host.announce(
                "AI model weights verified and active.",
                priority="polite",
            )
        if host._running_pipeline_worker() == "run_scan_worker":
            host._pending_ai_active_rescan = True
        else:
            trigger_fn = getattr(host, "_trigger_ai_active_rescan_if_eligible", None)
            if callable(trigger_fn):
                try:
                    trigger_fn(runtime_state=runtime)
                except TypeError:
                    trigger_fn()
            else:
                trigger_ai_active_rescan_if_eligible(host, runtime_state=runtime)
    elif (
        prev_state == "downloading" and new_state == "fallback" and runtime.get("error")
    ):
        host.announce(
            f"AI model download failed ({runtime['error']}). Using local keyword fallback.",
            priority="assertive",
        )


async def poll_ai_provisioning_status_async(
    host: Any,
    *,
    generation: int | None = None,
    poll_token: tuple[Any, ...] | None = None,
) -> None:
    """Off-thread worker coroutine that refreshes AI provisioning status for ``host``."""
    try:
        coordinator = get_model_inspection_coordinator()
        if generation is None:
            generation = coordinator.next_generation()
            host._ai_poll_generation = generation
        prev_badge = getattr(host, "_last_ai_badge", None)
        prev_state = getattr(host, "_last_ai_state", None)
        runtime = await coordinator.get_ai_runtime_state(host.settings, force=False)
        if generation != getattr(host, "_ai_poll_generation", generation):
            return
        if hasattr(host, "is_running") and not getattr(host, "is_running", True):
            return
        _apply_ai_runtime_poll_result(
            host,
            runtime,
            prev_badge=prev_badge,
            prev_state=prev_state,
        )
    except asyncio.CancelledError:
        if getattr(host, "_pending_ai_poll_token", None) == poll_token:
            host._pending_ai_poll_token = None
        raise
    except (
        OSError,
        RuntimeError,
        ValueError,
        TypeError,
        AttributeError,
        KeyError,
    ) as exc:
        if getattr(host, "_pending_ai_poll_token", None) == poll_token:
            host._pending_ai_poll_token = None
        logger.debug("AI provisioning status async poll error: %s", exc)


def poll_ai_provisioning_status(host: Any) -> None:
    """Poll background model download and verification state to refresh status bar badges."""
    try:
        poll_token = host._compute_ai_poll_token()
        if (
            getattr(host, "_last_ai_badge", None) is not None
            and getattr(host, "_last_ai_poll_token", None) == poll_token
        ):
            return
        if getattr(host, "_pending_ai_poll_token", None) == poll_token:
            return

        fast_state = _compute_in_memory_ai_state(getattr(host, "settings", None))
        if fast_state is not None:
            new_state, new_badge = fast_state
            prev_badge = getattr(host, "_last_ai_badge", None)
            prev_state = getattr(host, "_last_ai_state", None)
            coordinator = get_model_inspection_coordinator()
            host._ai_poll_generation = coordinator.next_generation()
            _apply_ai_runtime_poll_result(
                host,
                {"state": new_state, "badge": new_badge},
                prev_badge=prev_badge,
                prev_state=prev_state,
            )
            return

        run_worker = getattr(host, "run_worker", None)
        if callable(run_worker):
            from functools import partial

            coordinator = get_model_inspection_coordinator()
            generation = coordinator.next_generation()
            host._ai_poll_generation = generation
            host._pending_ai_poll_token = poll_token
            try:
                run_worker(
                    partial(
                        poll_ai_provisioning_status_async,
                        host,
                        generation=generation,
                        poll_token=poll_token,
                    ),
                    name="poll_ai_provisioning",
                    group="poll_ai_provisioning",
                    exclusive=False,
                )
            except (RuntimeError, LookupError, AttributeError):
                if getattr(host, "_pending_ai_poll_token", None) == poll_token:
                    host._pending_ai_poll_token = None
            return

        prev_badge = getattr(host, "_last_ai_badge", None)
        prev_state = getattr(host, "_last_ai_state", None)
        runtime = _downloader.get_ai_runtime_state(host.settings)
        _apply_ai_runtime_poll_result(
            host,
            runtime,
            prev_badge=prev_badge,
            prev_state=prev_state,
        )
    except (
        OSError,
        RuntimeError,
        ValueError,
        TypeError,
        AttributeError,
        KeyError,
    ) as exc:
        logger.debug("AI provisioning status poll error: %s", exc)
