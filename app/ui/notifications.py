"""Unified context-aware notification bus for Textual TUI and CLI runtime environments."""

import logging
import shutil
import sys
import threading
from collections.abc import Callable
from enum import StrEnum
from typing import Any

from app.core.path_utils import scrub_user_home_paths
from app.core.text_utils import sanitize_secret_patterns

logger = logging.getLogger(__name__)

# Help buttons link to sections of docs/troubleshooting.md. There is no hosted
# docs site, so they open the page on GitHub, which renders heading anchors.
TROUBLESHOOTING_URL = (
    "https://github.com/fderuiter/sortify/blob/main/docs/troubleshooting.md"
)


class NotificationMode(StrEnum):
    """Runtime environment modes for notification dispatching."""

    AUTO = "auto"
    TUI = "tui"
    CLI = "cli"
    DESKTOP = "desktop"


def _sanitize_notification_text(val: Any) -> str | None:
    """Scrub secrets and user home paths safely from notification text."""
    if val is None:
        return None
    try:
        s = str(val)
        if not s:
            return ""
        return sanitize_secret_patterns(scrub_user_home_paths(s))
    except Exception:
        logger.debug("Notification text sanitization failed", exc_info=True)
        try:
            return str(val)
        except Exception:
            logger.debug("Notification text could not be stringified", exc_info=True)
            return ""


def sanitize_notification_text(val: Any) -> str:
    """Return a sanitized string safe for TUI toasts, alerts, and announcements."""
    return _sanitize_notification_text(val) or ""


class NotificationManager:
    """Central dispatcher for environment-aware notifications."""

    _instance: "NotificationManager | None" = None
    _lock = threading.RLock()

    def __init__(self):
        self._mode: NotificationMode = NotificationMode.AUTO
        self._active_tui_app: Any | None = None
        self._output_stream = sys.stderr
        self._custom_handlers: list[Callable[..., Any]] = []

    @classmethod
    def get_instance(cls) -> "NotificationManager":
        """Retrieve the singleton NotificationManager instance."""
        if cls._instance is None:
            with cls._lock:
                if cls._instance is None:
                    cls._instance = cls()
        return cls._instance

    @classmethod
    def reset_instance(cls):
        """Reset singleton instance (useful for unit tests)."""
        with cls._lock:
            cls._instance = None

    def set_mode(self, mode: NotificationMode | str) -> None:
        """Set active notification mode explicitly."""
        if isinstance(mode, str):
            mode = NotificationMode(mode.lower())
        self._mode = mode

    def get_mode(self) -> NotificationMode:
        """Get currently configured notification mode."""
        return self._mode

    def register_tui(self, app: Any) -> None:
        """Register active Textual TUI app instance."""
        self._active_tui_app = app

    def unregister_tui(self, app: Any = None) -> None:
        """Unregister active Textual TUI app instance."""
        if app is None or self._active_tui_app is app:
            self._active_tui_app = None

    def set_output_stream(self, stream: Any) -> None:
        """Set output stream for CLI/terminal notifications (defaults to sys.stderr)."""
        self._output_stream = stream

    def register_handler(self, handler: Callable[..., Any]) -> None:
        """Register a custom notification handler callback."""
        if handler not in self._custom_handlers:
            self._custom_handlers.append(handler)

    def detect_mode(self) -> NotificationMode:
        """Detect current active runtime environment mode."""
        if self._mode != NotificationMode.AUTO:
            return self._mode

        tui_app = self._get_active_tui_app()
        if tui_app is not None:
            return NotificationMode.TUI

        return NotificationMode.CLI

    def _get_active_tui_app(self) -> Any | None:
        if self._active_tui_app is not None:
            return self._active_tui_app
        try:
            from textual._context import active_app

            app = active_app.get(None)
            if app is not None:
                return app
        except ImportError:
            logger.debug("Textual active_app context unavailable", exc_info=True)
        return None

    def notify(
        self,
        message: Any,
        type: str = "info",
        caption: str | None = None,
        timeout: int | None = None,
        help_url: str | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        """Dispatch a notification based on the active runtime environment mode.

        Args:
            message: Message text or object to display.
            type: Notification type ('info', 'positive', 'negative', 'warning', 'error').
            caption: Optional subtitle or secondary text.
            timeout: Display timeout in milliseconds or seconds.
            help_url: Optional troubleshooting link for contextual help.
            **kwargs: Additional parameters passed to target UI handler.

        Returns
        -------
            Dict containing event summary details.
        """
        msg_str = _sanitize_notification_text(message) or ""
        caption_str = _sanitize_notification_text(caption)
        mode = self.detect_mode()

        event = {
            "message": msg_str,
            "type": type,
            "caption": caption_str,
            "timeout": timeout,
            "help_url": help_url,
            "mode": mode.value,
            "kwargs": kwargs,
        }

        # Dispatch to custom handlers first
        for handler in list(self._custom_handlers):
            try:
                handler(event)
            except Exception as e:
                logger.debug(
                    f"Error in custom notification handler: {e}", exc_info=True
                )

        if mode == NotificationMode.DESKTOP:
            desktop_result = self._dispatch_desktop(
                msg_str,
                type=type,
                caption=caption_str,
                **kwargs,
            )
            event["desktop"] = {
                "dispatched": desktop_result.dispatched,
                "reason": desktop_result.reason,
            }
        elif mode == NotificationMode.TUI:
            self._dispatch_tui(
                msg_str,
                type=type,
                caption=caption_str,
                timeout=timeout,
                help_url=help_url,
                **kwargs,
            )
            if kwargs.get("desktop"):
                desktop_result = self._dispatch_desktop(
                    msg_str,
                    type=type,
                    caption=caption_str,
                    **kwargs,
                )
                event["desktop"] = {
                    "dispatched": desktop_result.dispatched,
                    "reason": desktop_result.reason,
                }
        else:
            self._dispatch_cli(
                msg_str, type=type, caption=caption_str, help_url=help_url, **kwargs
            )
            if kwargs.get("desktop"):
                desktop_result = self._dispatch_desktop(
                    msg_str,
                    type=type,
                    caption=caption_str,
                    **kwargs,
                )
                event["desktop"] = {
                    "dispatched": desktop_result.dispatched,
                    "reason": desktop_result.reason,
                }

        return event

    def notify_desktop(
        self,
        message: Any,
        *,
        type: str = "warning",
        caption: str | None = None,
        settings: Any | None = None,
        folder: str | None = None,
        event_type: str | None = None,
        async_dispatch: bool = True,
    ) -> dict[str, Any]:
        """Dispatch a sanitized OS desktop notification through the unified notification bus."""
        msg_str = _sanitize_notification_text(message) or ""
        caption_str = _sanitize_notification_text(caption)
        result = self._dispatch_desktop(
            msg_str,
            type=type,
            caption=caption_str,
            settings=settings,
            folder=folder,
            event_type=event_type,
            async_dispatch=async_dispatch,
        )
        return {
            "message": result.message,
            "type": type,
            "caption": result.title,
            "mode": NotificationMode.DESKTOP.value,
            "dispatched": result.dispatched,
            "reason": result.reason,
        }

    def _dispatch_desktop(
        self,
        message: str,
        type: str = "warning",
        caption: str | None = None,
        **kwargs: Any,
    ) -> Any:
        from app.core.os_launcher import dispatch_desktop_notification

        title = caption or "Sortify"
        return dispatch_desktop_notification(
            title,
            message,
            severity=type,
            settings=kwargs.get("settings"),
            folder=kwargs.get("folder"),
            event_type=kwargs.get("event_type"),
            async_dispatch=bool(kwargs.get("async_dispatch", True)),
            rate_limiter=kwargs.get("rate_limiter"),
            cooldown_seconds=kwargs.get("cooldown_seconds"),
            platform=kwargs.get("platform"),
            env=kwargs.get("env"),
            which_fn=kwargs.get("which_fn") or shutil.which,
            runner=kwargs.get("runner"),
        )

    def _dispatch_tui(
        self,
        message: str,
        type: str = "info",
        caption: str | None = None,
        timeout: int | None = None,
        help_url: str | None = None,
        **kwargs: Any,
    ) -> None:
        tui_app = self._get_active_tui_app()
        if tui_app is None:
            self._dispatch_cli(
                message, type=type, caption=caption, help_url=help_url, **kwargs
            )
            return

        type_lower = (type or "info").lower()
        if type_lower in ("positive", "success"):
            severity = "information"
        elif type_lower in ("negative", "error"):
            severity = "error"
        elif type_lower in ("warning", "warn"):
            severity = "warning"
        else:
            severity = "information"

        title = caption or "Notification"
        toast_timeout = (
            float(timeout / 1000.0) if timeout and timeout > 100 else (timeout or 5)
        )

        display_msg = (
            f"{message} [Help: {help_url}]"
            if help_url and help_url not in message
            else message
        )

        def _do_notify():
            toast_ok = False
            try:
                tui_app.notify(
                    display_msg,
                    title=title,
                    severity=severity,
                    timeout=toast_timeout,
                )
                toast_ok = True
            except Exception as ex:
                logger.debug(f"Textual toast notification failed: {ex}", exc_info=True)

            log_ok = False
            try:
                log_line = f"[{type.upper()}] {display_msg}"
                if callable(getattr(tui_app.__class__, "_write_tui_log", None)):
                    log_ok = bool(tui_app._write_tui_log(log_line))
                else:
                    from textual.widgets import Log

                    log_widget = tui_app.query_one("#tui-log", Log)
                    log_widget.write_line(log_line)
                    log_ok = True
            except Exception:
                logger.debug("TUI log widget dispatch failed", exc_info=True)

            if not toast_ok and not log_ok:
                raise RuntimeError("Both TUI toast and log widget dispatch failed")

        try:
            if threading.current_thread() is getattr(
                tui_app, "_thread", None
            ) or getattr(tui_app, "is_headless", False):
                _do_notify()
            elif hasattr(tui_app, "call_from_thread"):
                tui_app.call_from_thread(_do_notify)
            else:
                _do_notify()
        except Exception as ex:
            logger.debug(f"TUI dispatch failed: {ex}", exc_info=True)
            self._dispatch_cli(
                message, type=type, caption=caption, help_url=help_url, **kwargs
            )

    def _dispatch_cli(
        self,
        message: str,
        type: str = "info",
        caption: str | None = None,
        help_url: str | None = None,
        **kwargs: Any,
    ) -> None:
        clean_msg = sanitize_secret_patterns(scrub_user_home_paths(message))
        full_msg = f"{caption}: {clean_msg}" if caption else clean_msg
        if help_url and help_url not in full_msg:
            full_msg = f"{full_msg} [Help: {help_url}]"

        tag = (type or "info").upper()
        formatted = f"[NOTIFICATION] [{tag}] {full_msg}\n"

        if tag in ("NEGATIVE", "ERROR"):
            logger.error(full_msg)
        elif tag in ("WARNING", "WARN"):
            logger.warning(full_msg)
        else:
            logger.info(full_msg)

        try:
            if self._output_stream and hasattr(self._output_stream, "write"):
                self._output_stream.write(formatted)
                if hasattr(self._output_stream, "flush"):
                    self._output_stream.flush()
        except Exception as e:
            logger.debug(f"Failed writing notification to stream: {e}", exc_info=True)


def notify(
    message: Any,
    type: str = "info",
    caption: str | None = None,
    timeout: int | None = None,
    help_url: str | None = None,
    **kwargs: Any,
) -> dict[str, Any]:
    """Top-level convenience function for sending notifications."""
    return NotificationManager.get_instance().notify(
        message,
        type=type,
        caption=caption,
        timeout=timeout,
        help_url=help_url,
        **kwargs,
    )
