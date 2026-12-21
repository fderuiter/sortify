"""Thin Textual adapter for AI consent revocation prompts and notifications.

Delegates headless artifact scrubbing, model unloading, vector deletion, and
cache purging to ``app.core.consent`` while preserving ``ConsentRevocationModal``
prompts, notifications, and accessibility announcements.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Callable
from typing import Any

from app.core.consent import (
    disable_ai_consent_settings,
    get_vector_count,
    scrub_and_purge_ai_artifacts,
)
from app.core.consent import (
    get_model_cache_footprint_mb as get_model_cache_footprint_mb,
)

logger = logging.getLogger(__name__)


async def _inspect_model_cache_footprint_mb() -> float:
    """Return tracked ONNX model cache size in MB off the UI event loop."""
    try:
        from app.ui.ai_runtime import get_model_inspection_coordinator

        bundle = await get_model_inspection_coordinator().inspect_local_model_bundle()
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
    prior_consent: bool = True,
    on_no_artifacts: Callable[[], None] | None = None,
) -> bool:
    """Schedule off-thread inspection and push ``ConsentRevocationModal`` when ready.

    When ``prior_consent`` is ``False``, ``on_no_artifacts`` is provided, and neither
    stored document vectors nor local model cache files exist, ``on_no_artifacts``
    is invoked instead of pushing ``ConsentRevocationModal``.

    Returns ``True`` when the inspection worker was scheduled, ``False`` otherwise.
    """
    app = getattr(screen, "app", None)
    if (
        app is None
        or not getattr(app, "is_running", True)
        or not getattr(screen, "is_current", True)
    ):
        return False

    run_worker = getattr(screen, "run_worker", None)
    if not callable(run_worker):
        return False

    db_inst = db if db is not None else getattr(app, "db", None)

    def _on_modal_result(confirmed: bool | None) -> None:
        if confirmed:
            on_confirm()
        else:
            on_cancel()

    async def _inspect_and_push() -> None:
        v_count, footprint_mb = await asyncio.gather(
            asyncio.to_thread(get_vector_count, db_inst),
            _inspect_model_cache_footprint_mb(),
        )
        if not getattr(app, "is_running", True) or not getattr(
            screen, "is_current", True
        ):
            return

        if (
            not prior_consent
            and v_count <= 0
            and footprint_mb <= 0.0
            and on_no_artifacts is not None
        ):
            on_no_artifacts()
            return

        from app.ui.modals.settings import ConsentRevocationModal

        app.push_screen(
            ConsentRevocationModal(v_count, footprint_mb),
            _on_modal_result,
        )

    try:
        run_worker(
            _inspect_and_push,
            name="consent_revocation_inspect",
            group="consent_revocation_inspect",
            exclusive=True,
        )
    except (RuntimeError, LookupError, AttributeError):
        return False
    return True


def prompt_consent_revocation_if_needed(
    screen: Any,
    *,
    prior_consent: bool,
    on_confirm: Callable[[], None],
    on_cancel: Callable[[], None],
    on_no_artifacts: Callable[[], None],
    db: Any = None,
) -> bool:
    """Inspect local AI artifacts once off the UI thread and prompt only when needed.

    Displays ``ConsentRevocationModal`` when ``prior_consent`` is ``True`` or local
    document vectors / cached model weights exist; otherwise runs ``on_no_artifacts``
    directly without blocking the Textual UI thread.
    """
    return prompt_consent_revocation(
        screen,
        on_confirm=on_confirm,
        on_cancel=on_cancel,
        db=db,
        prior_consent=prior_consent,
        on_no_artifacts=on_no_artifacts,
    )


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
