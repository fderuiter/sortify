"""Shared AI consent revocation and artifact scrubbing coordinator.

Unifies the confirmation prompt, active download cancellation, in-memory model
unloading, SQLite vector scrubbing, and background model cache purging across
``SettingsModal`` and ``ModelManagerModal``.
"""

from __future__ import annotations

import contextlib
import logging
from collections.abc import Callable
from typing import Any

logger = logging.getLogger(__name__)


def get_vector_count(db: Any = None) -> int:
    """Return stored document vector count from the active or default database."""
    try:
        if db is not None and hasattr(db, "get_document_vectors_count"):
            return int(db.get_document_vectors_count())
        from smart_autosorter.core.services import acquire_services

        with acquire_services() as services:
            return int(services.db.get_document_vectors_count())
    except (OSError, RuntimeError, ValueError, TypeError, AttributeError):
        logger.debug("Could not read document vector count", exc_info=True)
    return 0


def get_model_cache_footprint_mb() -> float:
    """Return tracked ONNX model cache size on disk in megabytes."""
    try:
        from smart_autosorter.core.downloader import inspect_local_model_bundle

        bundle = inspect_local_model_bundle()
        return float(bundle.get("size_bytes", 0) or 0) / (1024 * 1024)
    except (OSError, RuntimeError, ValueError, TypeError, AttributeError):
        logger.debug("Could not inspect model cache footprint", exc_info=True)
    return 0.0


def prompt_consent_revocation(
    screen: Any,
    *,
    on_confirm: Callable[[], None],
    on_cancel: Callable[[], None],
    db: Any = None,
) -> bool:
    """Push ``ConsentRevocationModal`` with live vector count and cache footprint.

    Returns ``True`` when the confirmation screen was pushed, ``False`` otherwise.
    """
    app = getattr(screen, "app", None)
    if app is None or not getattr(screen, "is_current", True):
        return False

    from smart_autosorter.ui.modals.settings import ConsentRevocationModal

    db_inst = db if db is not None else getattr(app, "db", None)
    v_count = get_vector_count(db_inst)
    footprint_mb = get_model_cache_footprint_mb()

    def _on_modal_result(confirmed: bool | None) -> None:
        if confirmed:
            on_confirm()
        else:
            on_cancel()

    app.push_screen(
        ConsentRevocationModal(v_count, footprint_mb),
        _on_modal_result,
    )
    return True


def execute_scrub_and_purge(
    screen: Any,
    *,
    db: Any = None,
    on_purge_done: Callable[[bool, Exception | None], None] | None = None,
) -> bool:
    """Cancel active downloads, unload models, scrub vectors, and purge writable caches.

    Returns ``True`` if asynchronous cache deletion was scheduled for a writable
    model directory, or ``False`` if the model directory is a read-only bundle
    or purging could not be scheduled.
    """
    from smart_autosorter.core.downloader import (
        DownloadManager,
        is_readonly_bundle_dir,
        resolve_default_model_dir,
    )

    dm: Any = None
    try:
        dm = DownloadManager.get_instance()
        dm.cancel_download()
    except (RuntimeError, OSError, AttributeError):
        logger.debug("Could not cancel active model download", exc_info=True)

    try:
        from smart_autosorter.core.model_registry import SharedModelRegistry

        SharedModelRegistry.get_instance().unload_all_models()
    except (RuntimeError, OSError, AttributeError):
        logger.debug("Could not unload in-memory models", exc_info=True)

    try:
        app = getattr(screen, "app", None)
        app_db = db if db is not None else getattr(app, "db", None)
        if app_db is not None and hasattr(app_db, "clear_all_document_vectors"):
            app_db.clear_all_document_vectors()
    except (RuntimeError, OSError, AttributeError):
        logger.debug("Could not clear active DB document vectors", exc_info=True)

    try:
        from smart_autosorter.core.db import Database

        Database.scrub_all_vectors()
    except (RuntimeError, OSError, AttributeError):
        logger.debug("Could not scrub database vectors", exc_info=True)

    scheduled_purge = False
    try:
        model_dir = resolve_default_model_dir()
        if is_readonly_bundle_dir(model_dir):
            msg = (
                f"AI artifacts scrubbed; read-only bundled model directory "
                f"'{model_dir}' cannot be deleted."
            )
            with contextlib.suppress(ImportError, AttributeError, RuntimeError):
                from smart_autosorter.ui.notifications import notify

                notify(msg, type="warning")
            if hasattr(screen, "announce"):
                screen.announce(msg, priority="assertive")
            return False

        if dm is None:
            dm = DownloadManager.get_instance()

        def _on_purge_done(success: bool, err: Exception | None) -> None:
            if success:
                if hasattr(screen, "announce"):
                    screen.announce(
                        "AI artifacts scrubbed and model cache purged successfully.",
                        priority="polite",
                    )
            else:
                if hasattr(screen, "announce"):
                    screen.announce(
                        f"Model cache purge failed: {err}", priority="assertive"
                    )
            if on_purge_done is not None:
                on_purge_done(success, err)

        dm.delete_model_async(model_dir, on_done=_on_purge_done)
        scheduled_purge = True
    except (RuntimeError, OSError, AttributeError) as err:
        logger.error("Error purging model cache: %s", err)

    with contextlib.suppress(ImportError, AttributeError, RuntimeError):
        from smart_autosorter.ui.notifications import notify

        notify("AI artifacts scrubbed and model cache purging started.", type="info")
    if hasattr(screen, "announce"):
        screen.announce("AI artifacts scrubbed and model cache purging started.")
    return scheduled_purge


def revoke_ai_consent(
    screen: Any,
    settings: Any,
    *,
    db: Any = None,
    persist_settings: Callable[[], None] | None = None,
    on_purge_done: Callable[[bool, Exception | None], None] | None = None,
) -> bool:
    """Disable AI consent and AI assisted naming, persist settings, and scrub/purge artifacts."""
    if settings is not None:
        settings.AI_CONSENT_GRANTED = False
        settings.AI_ASSISTED_NAMING = False
        if persist_settings is not None:
            persist_settings()
        else:
            if hasattr(settings, "flush"):
                with contextlib.suppress(OSError, RuntimeError, AttributeError):
                    settings.flush()
            if hasattr(settings, "_save"):
                with contextlib.suppress(OSError, RuntimeError, AttributeError):
                    settings._save()
    return execute_scrub_and_purge(screen, db=db, on_purge_done=on_purge_done)
