"""Thin Textual adapter for AI consent revocation prompts and notifications.

Delegates headless artifact scrubbing, model unloading, vector deletion, and
cache purging to ``app.core.consent`` while preserving ``ConsentRevocationModal``
prompts, notifications, and accessibility announcements.
"""

from __future__ import annotations

import contextlib
from collections.abc import Callable
from typing import Any

from app.core.consent import (
    disable_ai_consent_settings,
    get_model_cache_footprint_mb,
    get_vector_count,
    scrub_and_purge_ai_artifacts,
)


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

    from app.ui.modals.settings import ConsentRevocationModal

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
    """Delegate headless revocation cleanup to ``app.core.consent`` with Textual notifications.

    Returns ``True`` if asynchronous cache deletion was scheduled for a writable
    model directory, or ``False`` if the model directory is a read-only bundle
    or purging could not be scheduled.
    """
    app = getattr(screen, "app", None)
    app_db = db if db is not None else getattr(app, "db", None)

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

    result = scrub_and_purge_ai_artifacts(
        db=app_db,
        async_purge=True,
        on_purge_done=_on_purge_done,
    )

    if result.readonly_bundle:
        msg = (
            f"AI artifacts scrubbed; read-only bundled model directory "
            f"'{result.model_dir}' cannot be deleted."
        )
        with contextlib.suppress(ImportError, AttributeError, RuntimeError):
            from app.ui.notifications import notify

            notify(msg, type="warning")
        if hasattr(screen, "announce"):
            screen.announce(msg, priority="assertive")
        return False

    if result.error or not result.cache_purged:
        err_detail = result.error or "Unknown error scheduling model cache purge."
        msg = f"AI artifacts scrubbed, but model cache purge failed: {err_detail}"
        with contextlib.suppress(ImportError, AttributeError, RuntimeError):
            from app.ui.notifications import notify

            notify(msg, type="error")
        if hasattr(screen, "announce"):
            screen.announce(msg, priority="assertive")
        return False

    with contextlib.suppress(ImportError, AttributeError, RuntimeError):
        from app.ui.notifications import notify

        notify("AI artifacts scrubbed and model cache purging started.", type="info")
    if hasattr(screen, "announce"):
        screen.announce("AI artifacts scrubbed and model cache purging started.")
    return result.cache_purged


def revoke_ai_consent(
    screen: Any,
    settings: Any,
    *,
    db: Any = None,
    persist_settings: Callable[[], None] | None = None,
    on_purge_done: Callable[[bool, Exception | None], None] | None = None,
) -> bool:
    """Disable AI consent and AI assisted naming, persist settings, and scrub/purge artifacts."""
    disable_ai_consent_settings(settings, persist_settings=persist_settings)
    return execute_scrub_and_purge(screen, db=db, on_purge_done=on_purge_done)
