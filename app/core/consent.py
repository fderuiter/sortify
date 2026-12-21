"""UI-agnostic core AI consent gate and unified revocation service.

Provides the strict fail-closed consent predicate (requiring ``AI_CONSENT_GRANTED is True``)
and headless artifact cleanup (download cancellation, model unloading, SQLite vector
scrubbing, and synchronous or asynchronous writable model cache purging).

This module intentionally has zero dependency on Textual or ``app.ui``.
"""

from __future__ import annotations

import contextlib
import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class RevocationResult:
    """Outcome summary returned by headless AI artifact scrubbing and purging."""

    cancelled_download: bool = False
    stopped_embeddings: bool = False
    unloaded_models: bool = False
    scrubbed_vectors: bool = False
    cache_purged: bool = False
    readonly_bundle: bool = False
    model_dir: str = ""
    error: str | None = None


def is_ai_consent_granted(settings: Any) -> bool:
    """Return ``True`` only when AI consent is explicitly granted (fail-closed)."""
    if settings is None:
        return False
    return getattr(settings, "AI_CONSENT_GRANTED", None) is True


def get_vector_count(db: Any = None) -> int:
    """Return stored document vector count from the active or default database."""
    try:
        if db is not None and hasattr(db, "get_document_vectors_count"):
            return int(db.get_document_vectors_count())
        from app.config import get_app_dir
        from app.core.store import STORE_FILENAME

        if not (get_app_dir() / STORE_FILENAME).exists():
            return 0

        from app.core.services import acquire_services

        with acquire_services() as services:
            return int(services.db.get_document_vectors_count())
    except (OSError, RuntimeError, ValueError, TypeError, AttributeError):
        logger.debug("Could not read document vector count", exc_info=True)
    return 0


def get_model_cache_footprint_mb() -> float:
    """Return tracked ONNX model cache size on disk in megabytes."""
    try:
        from app.core.downloader import inspect_local_model_bundle

        bundle = inspect_local_model_bundle()
        return float(bundle.get("size_bytes", 0) or 0) / (1024 * 1024)
    except (OSError, RuntimeError, ValueError, TypeError, AttributeError):
        logger.debug("Could not inspect model cache footprint", exc_info=True)
    return 0.0


def disable_ai_consent_settings(
    settings: Any,
    *,
    persist_settings: Callable[[], None] | None = None,
) -> None:
    """Disable AI consent and AI-assisted naming on ``settings`` and persist changes."""
    if settings is None:
        return

    settings.AI_CONSENT_GRANTED = False
    settings.AI_ASSISTED_NAMING = False

    if persist_settings is not None:
        persist_settings()
        return

    if hasattr(settings, "flush"):
        with contextlib.suppress(OSError, RuntimeError, AttributeError):
            settings.flush()
    if hasattr(settings, "_save"):
        with contextlib.suppress(OSError, RuntimeError, AttributeError):
            settings._save()


def scrub_and_purge_ai_artifacts(
    *,
    db: Any = None,
    async_purge: bool = True,
    on_purge_done: Callable[[bool, Exception | None], None] | None = None,
) -> RevocationResult:
    """Cancel downloads, unload models, scrub SQLite vectors, and purge writable caches.

    Parameters
    ----------
    db : Any, optional
        Active database instance whose vectors should also be cleared directly.
    async_purge : bool, default=True
        When ``True``, schedules asynchronous model cache deletion via
        ``DownloadManager.delete_model_async``. When ``False``, removes writable
        tracked model weights synchronously via ``remove_local_model_bundle``.
    on_purge_done : callable, optional
        Callback receiving ``(success: bool, error: Exception | None)`` once cache
        purging finishes.

    Returns
    -------
    RevocationResult
        Structured summary of cleanup steps performed.
    """
    from app.core.downloader import (
        DownloadError,
        DownloadManager,
        is_readonly_bundle_dir,
        remove_local_model_bundle,
        resolve_default_model_dir,
    )

    result = RevocationResult()

    dm: Any = None
    try:
        dm = DownloadManager.get_instance()
        dm.cancel_download()
        result.cancelled_download = True
    except (RuntimeError, OSError, AttributeError):
        logger.debug("Could not cancel active model download", exc_info=True)

    try:
        from app.core.semantic_embeddings import SemanticEmbeddingManager

        SemanticEmbeddingManager.stop_all()
        result.stopped_embeddings = True
    except (ImportError, RuntimeError, OSError, AttributeError):
        logger.debug("Could not stop semantic embedding managers", exc_info=True)

    try:
        from app.core.model_registry import SharedModelRegistry

        SharedModelRegistry.get_instance().unload_all_models()
        result.unloaded_models = True
    except (RuntimeError, OSError, AttributeError):
        logger.debug("Could not unload in-memory models", exc_info=True)

    try:
        if db is not None and hasattr(db, "clear_all_document_vectors"):
            db.clear_all_document_vectors()
            result.scrubbed_vectors = True
    except (RuntimeError, OSError, AttributeError):
        logger.debug("Could not clear active DB document vectors", exc_info=True)

    try:
        from app.core.db import Database

        Database.scrub_all_vectors()
        result.scrubbed_vectors = True
    except (RuntimeError, OSError, AttributeError):
        logger.debug("Could not scrub database vectors", exc_info=True)

    try:
        model_dir = resolve_default_model_dir()
        result.model_dir = model_dir
        if is_readonly_bundle_dir(model_dir):
            result.readonly_bundle = True
            return result

        if async_purge:
            if dm is None:
                dm = DownloadManager.get_instance()
            dm.delete_model_async(model_dir, on_done=on_purge_done)
            result.cache_purged = True
        else:
            remove_local_model_bundle(model_dir=model_dir)
            result.cache_purged = True
            if on_purge_done is not None:
                on_purge_done(True, None)
    except (RuntimeError, OSError, AttributeError, DownloadError) as err:
        logger.error("Error purging model cache: %s", err)
        result.error = str(err)
        if not async_purge and on_purge_done is not None:
            on_purge_done(False, err)

    return result


def revoke_ai_consent_core(
    settings: Any,
    *,
    db: Any = None,
    persist_settings: Callable[[], None] | None = None,
    async_purge: bool = True,
    on_purge_done: Callable[[bool, Exception | None], None] | None = None,
) -> RevocationResult:
    """Disable AI consent and naming, persist settings, and scrub/purge AI artifacts."""
    disable_ai_consent_settings(settings, persist_settings=persist_settings)
    return scrub_and_purge_ai_artifacts(
        db=db,
        async_purge=async_purge,
        on_purge_done=on_purge_done,
    )
