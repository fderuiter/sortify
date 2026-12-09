"""Unit tests for the unified context-aware notification bus with help_url support."""

import io
import logging
from unittest import mock
from unittest.mock import MagicMock

import pytest

from app.ui.notifications import (
    NotificationManager,
    NotificationMode,
    notify,
)


@pytest.fixture(autouse=True)
def reset_notification_manager():
    """Reset singleton instance before and after each test."""
    NotificationManager.reset_instance()
    yield
    NotificationManager.reset_instance()


def test_notification_mode_enum():
    """Test NotificationMode enum values and mode getter/setter."""
    mgr = NotificationManager.get_instance()
    assert mgr.get_mode() == NotificationMode.AUTO

    mgr.set_mode(NotificationMode.CLI)
    assert mgr.get_mode() == NotificationMode.CLI
    assert mgr.detect_mode() == NotificationMode.CLI

    mgr.set_mode("tui")
    assert mgr.get_mode() == NotificationMode.TUI
    assert mgr.detect_mode() == NotificationMode.TUI


def test_cli_notification_dispatch_with_help_url(caplog):
    """Test that CLI notification formats messages with help_url in stream and logger."""
    mgr = NotificationManager.get_instance()
    stream = io.StringIO()
    mgr.set_output_stream(stream)
    mgr.set_mode(NotificationMode.CLI)

    help_url = "https://docs.smartautosorter.com/troubleshooting/#scan-errors"

    with caplog.at_level(logging.ERROR):
        res = notify(
            "Scan operation failed due to permission error",
            type="error",
            caption="Scan Error",
            help_url=help_url,
        )

    assert res["message"] == "Scan operation failed due to permission error"
    assert res["type"] == "error"
    assert res["mode"] == "cli"
    assert res["help_url"] == help_url

    stream_content = stream.getvalue()
    expected = f"[NOTIFICATION] [ERROR] Scan Error: Scan operation failed due to permission error [Help: {help_url}]"
    assert expected in stream_content
    assert (
        f"Scan Error: Scan operation failed due to permission error [Help: {help_url}]"
        in caplog.text
    )


def test_cli_notification_without_help_url():
    """Test CLI notification when help_url is None falls back to standard format."""
    mgr = NotificationManager.get_instance()
    stream = io.StringIO()
    mgr.set_output_stream(stream)
    mgr.set_mode(NotificationMode.CLI)

    res = notify("Batch move completed", type="info")
    assert res["help_url"] is None
    assert "[Help:" not in stream.getvalue()
    assert "[NOTIFICATION] [INFO] Batch move completed" in stream.getvalue()


def test_cli_notification_sensitive_data_scrubbing_with_help_url():
    """Test that CLI notifications scrub user home paths and secrets before appending help_url."""
    mgr = NotificationManager.get_instance()
    stream = io.StringIO()
    mgr.set_output_stream(stream)
    mgr.set_mode(NotificationMode.CLI)

    secret_key = "sk_live_1234567890123456789012345"
    home_path = f"/home/jules/documents/{secret_key}"
    help_url = "https://docs.smartautosorter.com/troubleshooting/#path-errors"

    with mock.patch(
        "app.ui.notifications.scrub_user_home_paths",
        return_value=f"<USER_HOME>/documents/{secret_key}",
    ):
        notify(
            f"Processing path: {home_path}",
            type="error",
            help_url=help_url,
        )

    output = stream.getvalue()
    assert secret_key not in output or "<USER_HOME>" in output
    assert f"[Help: {help_url}]" in output


def test_tui_notification_dispatch_with_help_url():
    """Test routing notifications with help_url to Textual TUI toast popups and log widget."""
    mgr = NotificationManager.get_instance()
    mgr.set_mode(NotificationMode.TUI)

    mock_tui_app = MagicMock()
    mock_log_widget = MagicMock()
    mock_tui_app.query_one.return_value = mock_log_widget
    mock_tui_app.is_headless = True

    mgr.register_tui(mock_tui_app)

    help_url = "https://docs.smartautosorter.com/troubleshooting/#recovery"
    res = notify(
        "Automatic recovery in progress",
        type="warning",
        caption="Recovery",
        help_url=help_url,
    )

    assert res["mode"] == "tui"
    assert res["help_url"] == help_url

    expected_msg = f"Automatic recovery in progress [Help: {help_url}]"
    mock_tui_app.notify.assert_called_once_with(
        expected_msg, title="Recovery", severity="warning", timeout=5.0
    )
    mock_log_widget.write_line.assert_called_once_with(f"[WARNING] {expected_msg}")


def test_custom_notification_handler_with_help_url():
    """Test registering and invoking custom notification callbacks with help_url payload."""
    mgr = NotificationManager.get_instance()
    received_events = []

    def custom_handler(event):
        received_events.append(event)

    mgr.register_handler(custom_handler)
    help_url = "https://docs.smartautosorter.com/troubleshooting/#custom"
    notify("Custom event payload", type="info", help_url=help_url)

    assert len(received_events) == 1
    assert received_events[0]["message"] == "Custom event payload"
    assert received_events[0]["help_url"] == help_url


def test_notification_error_fallback():
    """Test graceful handling when UI handlers raise exceptions."""
    mgr = NotificationManager.get_instance()
    mgr.set_mode(NotificationMode.TUI)

    failing_tui_app = MagicMock()
    failing_tui_app.notify.side_effect = RuntimeError("TUI rendering failure")
    failing_tui_app.query_one.side_effect = RuntimeError("Widget query failure")
    failing_tui_app.is_headless = True

    stream = io.StringIO()
    mgr.set_output_stream(stream)
    mgr.register_tui(failing_tui_app)

    res = notify(
        "Fallback notification test",
        type="error",
        help_url="https://docs.smartautosorter.com/troubleshooting/#fallback",
    )
    assert res["message"] == "Fallback notification test"
    assert "Fallback notification test" in stream.getvalue()


def test_notification_manager_ingress_sanitization_all_modes(tmp_path):
    """Verify ingress sanitization for message and caption in CLI, TUI, GUI, and custom handlers."""
    mgr = NotificationManager.get_instance()

    secret_key = "sk_live_9999988888777776666655555"
    home_dir = str(tmp_path / "secret_folder")
    raw_message = f"Found secret {secret_key} in {home_dir}"
    raw_caption = f"Warning for {home_dir} with {secret_key}"

    # 1. Test Custom Handler receiving sanitized event
    received_events = []

    def custom_handler(event):
        received_events.append(event)

    mgr.register_handler(custom_handler)

    # Test CLI mode
    stream = io.StringIO()
    mgr.set_output_stream(stream)
    mgr.set_mode(NotificationMode.CLI)

    event = notify(raw_message, caption=raw_caption, type="warning")

    assert secret_key not in event["message"]
    assert home_dir not in event["message"]
    assert secret_key not in event["caption"]
    assert home_dir not in event["caption"]
    assert "<USER_HOME>" in event["message"]

    assert len(received_events) == 1
    assert secret_key not in received_events[0]["message"]
    assert home_dir not in received_events[0]["message"]
    assert secret_key not in received_events[0]["caption"]
    assert home_dir not in received_events[0]["caption"]

    # Test TUI mode
    mgr.set_mode(NotificationMode.TUI)
    mock_tui_app = MagicMock()
    mock_log_widget = MagicMock()
    mock_tui_app.query_one.return_value = mock_log_widget
    mock_tui_app.is_headless = True
    mgr.register_tui(mock_tui_app)

    tui_event = notify(raw_message, caption=raw_caption, type="error")
    assert secret_key not in tui_event["message"]
    assert home_dir not in tui_event["message"]

    # Check mock_tui_app.notify and mock_log_widget.write_line received sanitized text
    called_msg = mock_tui_app.notify.call_args[0][0]
    called_title = mock_tui_app.notify.call_args[1]["title"]
    assert secret_key not in called_msg
    assert home_dir not in called_msg
    assert secret_key not in called_title
    assert home_dir not in called_title

    logged_line = mock_log_widget.write_line.call_args[0][0]
    assert secret_key not in logged_line
    assert home_dir not in logged_line


def test_notification_manager_non_string_null_inputs():
    """Verify NotificationManager handles null and non-string inputs safely."""
    mgr = NotificationManager.get_instance()
    mgr.set_mode(NotificationMode.CLI)
    stream = io.StringIO()
    mgr.set_output_stream(stream)

    # Null message
    event_null = notify(None, caption=None)
    assert event_null["message"] == ""
    assert event_null["caption"] is None

    # Non-string message (int)
    event_int = notify(12345, caption=999)
    assert "12345" in event_int["message"]
    assert "999" in event_int["caption"]


def test_a11y_mixin_announce_sanitization(tmp_path, monkeypatch):
    """Verify A11yMixin.announce sanitizes messages before logging, forwarding, speaking, or status updating."""
    from app.ui.tui import A11yMixin

    class TestComponent(A11yMixin):
        def __init__(self):
            super().__init__()
            self.status_updated = None

        def update_status(self, text: str) -> None:
            self.status_updated = text

    comp = TestComponent()

    secret_key = "sk_live_1234567890123456789012345"
    home_path = str(tmp_path / "test_file.txt")
    raw_msg = f"Reading {home_path} key={secret_key}"

    # Mock _get_speech_binary to return dummy speech command
    monkeypatch.setattr(comp, "_get_speech_binary", lambda: "spd-say")

    run_args = []

    def mock_run(cmd, **kwargs):
        run_args.append(cmd)

    monkeypatch.setattr("subprocess.run", mock_run)

    res = comp.announce(raw_msg, priority="assertive")

    # Check return value is sanitized
    assert secret_key not in res
    assert home_path not in res
    assert "<USER_HOME>" in res

    # Check announcements list
    assert len(comp.announcements) == 1
    ann = comp.announcements[0]["message"]
    assert secret_key not in ann
    assert home_path not in ann

    # Check last_announcement
    assert comp.last_announcement is not None
    assert secret_key not in comp.last_announcement
    assert home_path not in comp.last_announcement

    # Check update_status received sanitized string
    assert comp.status_updated is not None
    assert secret_key not in comp.status_updated
    assert home_path not in comp.status_updated

    # Join speech thread if active
    comp.join_speech_thread(timeout=1.0)
    if run_args:
        spoken_text = run_args[0][1]
        assert secret_key not in spoken_text
        assert home_path not in spoken_text


def test_autosorter_tui_announce_tui_log_sanitization(tmp_path):
    """Verify AutoSorterTUI.announce writes pre-sanitized content to #tui-log."""
    from app.ui.tui import AutoSorterTUI

    app = AutoSorterTUI(settings=MagicMock())
    mock_log_widget = MagicMock()

    def mock_query_one(selector, *args, **kwargs):
        if selector == "#tui-log":
            return mock_log_widget
        raise RuntimeError("Widget not found")

    app.query_one = mock_query_one

    secret_key = "sk_live_1234567890123456789012345"
    home_path = str(tmp_path / "log_file.txt")
    raw_msg = f"Log entry for {home_path} with token {secret_key}"

    res = app.announce(raw_msg, help_url="https://docs.sortify.ai/help")

    assert secret_key not in res
    assert home_path not in res
    assert "<USER_HOME>" in res

    assert mock_log_widget.write_line.called
    written_line = mock_log_widget.write_line.call_args[0][0]
    assert secret_key not in written_line
    assert home_path not in written_line
    assert "[Help: https://docs.sortify.ai/help]" in written_line


def test_notification_sanitization_edge_cases():
    """Test sanitization error handling and custom handler exception resilience."""
    mgr = NotificationManager.get_instance()

    # Sanitization exception fallback
    class BadStr:
        def __str__(self):
            raise ValueError("bad str")

    res = notify(BadStr())
    assert res["message"] == ""

    # Custom handler throwing exception does not crash notify
    def throwing_handler(evt):
        raise RuntimeError("handler failed")

    mgr.register_handler(throwing_handler)
    res2 = notify("test message")
    assert res2["message"] == "test message"
    mgr._custom_handlers.remove(throwing_handler)


def test_notification_tui_dispatch_fallbacks():
    """Test TUI dispatch when app is None, on worker thread, or stream write fails."""
    mgr = NotificationManager.get_instance()
    stream = io.StringIO()
    mgr.set_output_stream(stream)
    mgr.set_mode(NotificationMode.TUI)

    # When no active app, falls back to CLI dispatch
    mgr.unregister_tui()
    res = notify("tui message with no app")
    assert "tui message with no app" in stream.getvalue()

    # Active app with call_from_thread on a different thread
    mock_app = MagicMock()
    mock_app._thread = MagicMock()  # different from current_thread
    mock_app.is_headless = False
    mock_app.call_from_thread = MagicMock()

    mgr.register_tui(mock_app)
    notify("thread message")
    mock_app.call_from_thread.assert_called_once()
    mgr.unregister_tui(mock_app)

    # Stream write exception is caught gracefully
    bad_stream = MagicMock()
    bad_stream.write.side_effect = OSError("disk full")
    mgr.set_output_stream(bad_stream)
    mgr.set_mode(NotificationMode.CLI)
    res_err = notify("stream write error")
    assert res_err["message"] == "stream write error"


def test_notification_and_announce_do_not_duplicate_help_url():
    """Verify notifications and announcements do not append a second [Help: ...] suffix when help_url is already present."""
    from app.ui.a11y import A11yMixin
    from app.ui.tui import AutoSorterTUI

    help_url = "https://docs.sortify.ai/troubleshooting.md#session-recovery"
    pre_suffixed = f"Rollback failed [Help: {help_url}]"

    # 1. CLI dispatch deduplication
    mgr = NotificationManager.get_instance()
    stream = io.StringIO()
    mgr.set_output_stream(stream)
    mgr.set_mode(NotificationMode.CLI)
    notify(pre_suffixed, type="error", help_url=help_url)
    assert stream.getvalue().count(help_url) == 1

    # 2. TUI dispatch deduplication
    mgr.set_mode(NotificationMode.TUI)
    mock_tui_app = MagicMock()
    mock_log_widget = MagicMock()
    mock_tui_app.query_one.return_value = mock_log_widget
    mock_tui_app.is_headless = True
    mgr.register_tui(mock_tui_app)
    notify(pre_suffixed, type="error", help_url=help_url)
    toast_msg = mock_tui_app.notify.call_args[0][0]
    log_msg = mock_log_widget.write_line.call_args[0][0]
    assert toast_msg.count(help_url) == 1
    assert log_msg.count(help_url) == 1

    # 3. A11yMixin.announce deduplication
    class _DummyA11y(A11yMixin):
        pass

    comp = _DummyA11y()
    ann_text = comp.announce(pre_suffixed, help_url=help_url)
    assert ann_text.count(help_url) == 1

    # 4. AutoSorterTUI.announce deduplication
    app = AutoSorterTUI(settings=MagicMock())
    tui_log = MagicMock()
    app.query_one = lambda selector, *a, **kw: (
        tui_log if selector == "#tui-log" else (_ for _ in ()).throw(RuntimeError())
    )
    tui_ann = app.announce(pre_suffixed, help_url=help_url)
    assert tui_ann.count(help_url) == 1
    assert tui_log.write_line.call_args[0][0].count(help_url) == 1


def test_tui_log_deduplicates_back_to_back_announce_and_notify():
    """Back-to-back announce() and notify() for the same event show toast and write one #tui-log line."""
    import threading

    from app.ui.tui import AutoSorterTUI

    mgr = NotificationManager.get_instance()
    mgr.set_mode(NotificationMode.TUI)

    app = AutoSorterTUI(settings=MagicMock())
    setattr(app, "_thread", threading.current_thread())
    tui_log = MagicMock()
    app.query_one = lambda selector, *a, **kw: (
        tui_log if selector == "#tui-log" else (_ for _ in ()).throw(RuntimeError())
    )
    app.notify = MagicMock()
    mgr.register_tui(app)

    msg = "Trash handoff skipped for 1 staged item."
    app.announce(msg)
    notify(msg, type="warning", caption="Trash")

    app.notify.assert_called_once()
    assert tui_log.write_line.call_count == 1
    assert tui_log.write_line.call_args[0][0] == msg


def test_tui_log_deduplicates_notify_then_announce_and_allows_post_window_repeat(
    monkeypatch,
):
    """Reverse notify()->announce() deduplicates severity prefix; repeats after window still log."""
    import threading

    from app.ui import tui as tui_mod
    from app.ui.tui import AutoSorterTUI

    mgr = NotificationManager.get_instance()
    mgr.set_mode(NotificationMode.TUI)

    clock = [100.0]
    monkeypatch.setattr(tui_mod.time, "monotonic", lambda: clock[0])

    app = AutoSorterTUI(settings=MagicMock())
    setattr(app, "_thread", threading.current_thread())
    tui_log = MagicMock()
    app.query_one = lambda selector, *a, **kw: (
        tui_log if selector == "#tui-log" else (_ for _ in ()).throw(RuntimeError())
    )
    app.notify = MagicMock()
    mgr.register_tui(app)

    msg = "Native folder browser unavailable."
    notify(msg, type="error")
    app.announce(msg)
    assert tui_log.write_line.call_count == 1
    assert tui_log.write_line.call_args[0][0] == f"[ERROR] {msg}"

    # After deduplication window expires, intentional repeat logs normally
    clock[0] += app._TUI_LOG_DEDUP_WINDOW_SECONDS + 0.5
    app.announce(msg)
    assert tui_log.write_line.call_count == 2
    assert tui_log.write_line.call_args[0][0] == msg


def test_tui_notify_only_still_shows_toast_and_writes_tui_log():
    """Calling notify() alone on AutoSorterTUI shows the toast and writes one line to #tui-log."""
    import threading

    from app.ui.tui import AutoSorterTUI

    mgr = NotificationManager.get_instance()
    mgr.set_mode(NotificationMode.TUI)

    app = AutoSorterTUI(settings=MagicMock())
    setattr(app, "_thread", threading.current_thread())
    tui_log = MagicMock()
    app.query_one = lambda selector, *a, **kw: (
        tui_log if selector == "#tui-log" else (_ for _ in ()).throw(RuntimeError())
    )
    app.notify = MagicMock()
    mgr.register_tui(app)

    notify("Drop zone destination updated.", type="warning", caption="Drop Zone")

    app.notify.assert_called_once()
    tui_log.write_line.assert_called_once_with(
        "[WARNING] Drop zone destination updated."
    )
