import asyncio
import os
import threading
import time
from unittest import mock

import pytest
from watchdog.events import FileCreatedEvent, FileModifiedEvent, FileMovedEvent

from smart_autosorter.config import AppSettings, Settings
from smart_autosorter.core.daemon import (
    ContinuousWatchdogDaemon,
    DaemonFolderHandler,
    DaemonState,
    FileChangeEvent,
)
from smart_autosorter.core.scanner import (
    DEFAULT_IGNORED_EXTENSIONS,
    ScanFilter,
    get_files_recursively,
    has_active_companion_file,
)


class DummySettings:
    """Mock configuration for testing."""

    def __init__(self):
        self.DEBOUNCE_DELAY = 0.6
        self.MAX_DEBOUNCE_DELAY = 5.0
        self.IGNORED_EXTENSIONS = list(DEFAULT_IGNORED_EXTENSIONS)
        self.LOG_FILE = "test.log"
        self.CONFLICT_POLICY = "rename"
        self.MAX_FOLDERS = 10
        self.STOP_WORDS = set()

    def load(self):
        pass


def test_settings_debounce_and_ignored_extensions_defaults():
    """Verify that Settings defines expected defaults for transient filtering and debounce."""
    settings = Settings()
    assert settings.DEBOUNCE_DELAY == 0.6
    assert settings.MAX_DEBOUNCE_DELAY == 5.0
    expected_exts = [
        ".crdownload",
        ".tmp",
        ".download",
        ".part",
        ".partial",
        ".opdownload",
        ".aria2",
        ".!qb",
    ]
    assert settings.IGNORED_EXTENSIONS == expected_exts
    assert list(DEFAULT_IGNORED_EXTENSIONS) == expected_exts


def test_settings_debounce_configurability(tmp_path):
    """Verify debounce properties are configurable via user settings."""
    filepath = tmp_path / "settings.json"
    app_settings = AppSettings(filepath=str(filepath))

    # Test assignment and persistence
    app_settings.DEBOUNCE_DELAY = 1.5
    app_settings.MAX_DEBOUNCE_DELAY = 10.0
    app_settings.IGNORED_EXTENSIONS = [".crdownload", ".tmp", ".custom_tmp"]

    assert app_settings.DEBOUNCE_DELAY == 1.5
    assert app_settings.MAX_DEBOUNCE_DELAY == 10.0
    assert app_settings.IGNORED_EXTENSIONS == [".crdownload", ".tmp", ".custom_tmp"]

    # Save immediately to flush debounced save timer
    app_settings._save()

    # Reload from file to verify serialization/deserialization
    app_settings.load()
    assert app_settings.DEBOUNCE_DELAY == 1.5
    assert app_settings.MAX_DEBOUNCE_DELAY == 10.0
    assert app_settings.IGNORED_EXTENSIONS == [".crdownload", ".tmp", ".custom_tmp"]


def test_watchdog_filters_out_transient_files(tmp_path):
    """Verify that the system filters out .crdownload and .tmp files from triggering events."""
    settings = DummySettings()
    daemon = ContinuousWatchdogDaemon(settings, str(tmp_path))

    # Basic defaults across browsers and download managers
    assert daemon.should_ignore_path("file.tmp") is True
    assert daemon.should_ignore_path("document.crdownload") is True
    assert daemon.should_ignore_path("archive.download") is True
    assert daemon.should_ignore_path("firefox.pdf.part") is True
    assert daemon.should_ignore_path("edge_transfer.partial") is True
    assert daemon.should_ignore_path("opera_file.opdownload") is True
    assert daemon.should_ignore_path("linux_iso.aria2") is True
    assert daemon.should_ignore_path("torrent_payload.!qb") is True
    assert daemon.should_ignore_path("~$quarterly_budget.xlsx") is True
    assert daemon.should_ignore_path(".~lock.proposal.odt#") is True
    assert daemon.should_ignore_path("Archive.zip.download/Info.plist") is True
    assert daemon.should_ignore_path("valid_file.txt") is False

    # Check case-insensitivity
    assert daemon.should_ignore_path("UPPERCASE.TMP") is True
    assert daemon.should_ignore_path("large_archive.CRDOWNLOAD") is True

    # Custom extensions configurability check
    settings.IGNORED_EXTENSIONS = [".partial", ".temp"]
    assert daemon.should_ignore_path("file.tmp") is False
    assert daemon.should_ignore_path("file.partial") is True
    assert daemon.should_ignore_path("file.temp") is True


def test_sorting_run_initiates_at_max_debounce_limit(tmp_path):
    """Verify a sorting run successfully initiates exactly 5.0 seconds after the first event

    during a continuous stream of events.
    """
    settings = DummySettings()
    daemon = ContinuousWatchdogDaemon(settings, str(tmp_path))
    daemon.state = DaemonState.RUNNING

    # We mock time.time and threading.Timer to simulate continuous write traffic
    mock_time = 1000.0
    timer_calls = []

    def mock_timer_init(delay, target, args=None, kwargs=None):
        timer_calls.append((delay, target, args))
        # Return a mock timer that can be cancelled
        m = mock.MagicMock()
        return m

    with (
        mock.patch("time.time", return_value=mock_time) as patch_time,
        mock.patch("threading.Timer", side_effect=mock_timer_init),
    ):
        # 1. First event at t=0.0
        # Should start tracking first event time and schedule debounce timer with DEBOUNCE_DELAY (0.6)
        daemon.trigger_recalculation()
        assert daemon._first_event_time == 1000.0
        assert len(timer_calls) == 1
        assert timer_calls[-1][0] == 0.6  # delay

        # 2. Continuous events at intervals.
        # Event at t=1.0. Elapsed = 1.0. Max delay = 5.0 - 1.0 = 4.0. delay = min(0.6, 4.0) = 0.6.
        patch_time.return_value = 1001.0
        daemon.trigger_recalculation()
        assert daemon._first_event_time == 1000.0
        assert len(timer_calls) == 2
        assert timer_calls[-1][0] == 0.6

        # Event at t=4.5. Elapsed = 4.5. Max delay = 5.0 - 4.5 = 0.5. delay = min(0.6, 0.5) = 0.5.
        patch_time.return_value = 1004.5
        daemon.trigger_recalculation()
        assert daemon._first_event_time == 1000.0
        assert len(timer_calls) == 3
        assert timer_calls[-1][0] == pytest.approx(0.5)

        # Event at t=4.9. Elapsed = 4.9. Max delay = 5.0 - 4.9 = 0.1. delay = min(0.6, 0.1) = 0.1.
        patch_time.return_value = 1004.9
        daemon.trigger_recalculation()
        assert daemon._first_event_time == 1000.0
        assert len(timer_calls) == 4
        assert timer_calls[-1][0] == pytest.approx(0.1)

        # Event at t=5.0. Elapsed = 5.0. Max delay = 0.0. Elapsed >= MAX_DEBOUNCE_DELAY.
        # Should return early without scheduling any more timers (allowing the t=4.9 timer to execute).
        patch_time.return_value = 1005.0
        daemon.trigger_recalculation()
        assert daemon._first_event_time == 1000.0
        assert len(timer_calls) == 4  # No new timer call!


def test_scanning_stage_filters_out_transient_files(tmp_path):
    """Verify that files found during sorting scan are filtered using should_ignore_path."""
    settings = DummySettings()
    daemon = ContinuousWatchdogDaemon(settings, str(tmp_path))
    daemon.state = DaemonState.RUNNING

    # Mock AppSession and its methods to check that the daemon executes the flow correctly
    mock_app_session_class = mock.MagicMock()
    mock_app_session_inst = mock.MagicMock()
    mock_app_session_class.return_value = mock_app_session_inst

    # Return a mix of valid files and temporary browser files
    scanned_files = [
        str(tmp_path / "document.pdf"),
        str(tmp_path / "invoice.txt"),
        str(tmp_path / "downloading.crdownload"),
        str(tmp_path / "temp_file.tmp"),
    ]

    with (
        mock.patch("smart_autosorter.core.daemon.AppSession", mock_app_session_class),
        mock.patch(
            "smart_autosorter.core.daemon.get_files_recursively",
            return_value=scanned_files,
        ) as mock_scan,
        mock.patch(
            "smart_autosorter.core.metadata.MetadataPass.run", return_value=[]
        ) as mock_meta_run,
    ):
        mock_app_session_inst.generate_sorting_plan.return_value = {}

        # Run the sorting sync manually
        cancel_event = threading.Event()
        daemon._run_sorting_sync(cancel_event)

        # Verify scan was executed for directory
        mock_scan.assert_called_with(str(tmp_path))
        assert mock_scan.call_count >= 1
        assert mock_meta_run.call_count >= 1
        for call in mock_meta_run.call_args_list:
            filtered_items = call.args[1]
            assert len(filtered_items) == 2
            assert all(not f.endswith((".crdownload", ".tmp")) for f in filtered_items)


def test_direct_timer_callback_execution_at_max_debounce_limit(tmp_path):
    """Verify timer callbacks execute directly when max debounce threshold is hit during continuous activity."""
    settings = DummySettings()
    daemon = ContinuousWatchdogDaemon(settings, str(tmp_path))
    daemon.state = DaemonState.RUNNING

    mock_time = 1000.0
    timer_calls = []

    def mock_timer_init(delay, target, args=None, kwargs=None):
        timer_calls.append((delay, target, args))
        m = mock.MagicMock()
        return m

    with (
        mock.patch("time.time", return_value=mock_time) as patch_time,
        mock.patch("threading.Timer", side_effect=mock_timer_init),
        mock.patch.object(daemon, "_spawn_sorting_process") as mock_spawn_proc,
    ):
        # 1. Start continuous event sequence
        daemon.trigger_recalculation()  # t=0.0
        assert len(timer_calls) == 1
        first_token = timer_calls[0][2][0]

        # 2. Intermediate event before max delay
        patch_time.return_value = 1002.0
        daemon.trigger_recalculation()
        assert len(timer_calls) == 2
        second_token = timer_calls[1][2][0]

        # First token should be canceled
        assert first_token.is_set() is True
        assert second_token.is_set() is False

        # If first_token callback is invoked directly, it should abort due to cancellation
        daemon._schedule_run(first_token)
        mock_spawn_proc.assert_not_called()

        # 3. Reach max debounce delay at t=5.0
        patch_time.return_value = 1005.0
        daemon.trigger_recalculation()
        assert len(timer_calls) == 2  # No new timer scheduled

        # Second token should NOT be canceled!
        assert second_token.is_set() is False

        # Directly invoke the scheduled callback with second_token
        daemon._schedule_run(second_token)

        # Verify background sorting run was launched with second_token and _first_event_time was reset
        assert mock_spawn_proc.called
        assert daemon._first_event_time is None

        # 4. Subsequent event after max delay limit triggers a fresh timer schedule
        patch_time.return_value = 1006.0
        daemon.trigger_recalculation()
        assert len(timer_calls) == 3
        third_token = timer_calls[2][2][0]
        assert daemon._first_event_time == 1006.0
        assert third_token.is_set() is False


def test_observer_thread_non_blocking_during_events(tmp_path):
    """Verify file system observer events process without acquiring blocking locks."""
    settings = DummySettings()
    daemon = ContinuousWatchdogDaemon(settings, str(tmp_path))
    daemon.state = DaemonState.RUNNING

    daemon._event_queue = asyncio.Queue()
    handler = DaemonFolderHandler(daemon)
    event = mock.MagicMock()
    event.src_path = str(tmp_path / "test.txt")

    # Fire event through observer handler
    handler.on_any_event(event)

    assert daemon._event_queue.qsize() == 1
    daemon.stop()


def test_scan_filter_blocks_safari_bundles_and_locks_without_hiding_tmp_root(tmp_path):
    """Verify ScanFilter blocks *.download/ bundles and ~$* locks even at depth >= 1 while keeping /tmp/foo.tmp/ roots valid."""
    from smart_autosorter.core.mover import execute_moves
    from smart_autosorter.core.pipeline import SortPipeline, validate_drop_paths
    from smart_autosorter.core.session import AppSession

    ws = tmp_path / "foo.tmp"
    ws.mkdir()

    valid_doc = ws / "invoice_2026.txt"
    valid_doc.write_text("Invoice total 450", encoding="utf-8")

    # Transient downloads and lock files
    (ws / "ubuntu.iso.part").write_text("incomplete", encoding="utf-8")
    (ws / "installer.opdownload").write_text("incomplete", encoding="utf-8")
    (ws / "movie.mkv.!qb").write_text("incomplete", encoding="utf-8")
    (ws / "archive.tar.aria2").write_text("control", encoding="utf-8")
    office_lock = ws / "~$invoice_2026.docx"
    office_lock.write_text("owner lock", encoding="utf-8")
    libre_lock = ws / ".~lock.sheet.ods#"
    libre_lock.write_text("libre lock", encoding="utf-8")

    # Safari *.download/ package directory containing payload + plist
    safari_bundle = ws / "Report.pdf.download"
    safari_bundle.mkdir()
    (safari_bundle / "Info.plist").write_text("<plist/>", encoding="utf-8")
    safari_inner = safari_bundle / "Report.pdf"
    safari_inner.write_text("%PDF-partial", encoding="utf-8")

    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    settings.SCAN_MAX_DEPTH = 3
    settings.KEYWORD_RULES = {"invoice": "Invoices", "report": "Reports"}

    sf = ScanFilter.from_settings(
        settings=settings, base_dir=str(ws), include_hidden=True, max_depth=3
    )
    assert sf.has_ignored_extension(str(ws), base_dir=str(ws)) is False
    assert sf.has_ignored_extension(str(valid_doc), base_dir=str(ws)) is False
    assert sf.has_ignored_extension(str(safari_inner), base_dir=str(ws)) is True
    assert sf.is_transient_lock(str(office_lock), base_dir=str(ws)) is True
    assert sf.is_transient_lock(str(libre_lock), base_dir=str(ws)) is True

    discovered = get_files_recursively(
        str(ws), include_hidden=True, max_depth=3, settings=settings, scan_filter=sf
    )
    assert discovered == ["invoice_2026.txt"]
    diag = sf.diagnostics.to_dict()
    assert diag["ignored_extension"] == 5
    assert diag["transient_lock"] == 2

    # validate_drop_paths rejects transient locks and .download bundles
    valid_drops, issues = validate_drop_paths(
        [str(valid_doc), str(office_lock), str(safari_bundle)],
        settings=settings,
    )
    assert valid_drops == [str(valid_doc)]
    assert {iss.detail for iss in issues} == {"transient_lock", "ignored_extension"}

    # Batch SortPipeline and execute_moves leave bundle & locks untouched inside foo.tmp
    session = AppSession(settings, str(ws))
    try:
        move_res = execute_moves(
            str(ws),
            {
                "Bypass": {
                    "~$invoice_2026.docx": {
                        "__type__": "file",
                        "relative_source": "~$invoice_2026.docx",
                    },
                    "Report.pdf": {
                        "__type__": "file",
                        "relative_source": "Report.pdf.download/Report.pdf",
                    },
                }
            },
            session.db,
            session.history_manager,
            runtime_settings=settings,
        )
        assert move_res.ok
        assert not (ws / "Bypass").exists()
        assert office_lock.is_file()
        assert safari_inner.is_file()

        pipeline = SortPipeline(session, base_dir=str(ws), settings=settings)
        plan = pipeline.plan()
        pipeline.execute(plan)
        assert (ws / "Invoices" / "invoice_2026.txt").is_file()
        assert safari_inner.is_file()
        assert office_lock.is_file()
    finally:
        session.close()


def test_has_active_companion_file_detection(tmp_path):
    """Verify 0-byte placeholders and locked documents wait for .part, .crdownload, and ~$* companions."""
    # Standalone 0-byte file has no companion
    standalone_zero = tmp_path / "empty_placeholder.txt"
    standalone_zero.write_bytes(b"")
    assert has_active_companion_file(standalone_zero) is False

    # Firefox 0-byte placeholder + .part or tokenized .part
    ff_target = tmp_path / "statement.pdf"
    ff_target.write_bytes(b"")
    ff_part = tmp_path / "statement.x9a1b2.pdf.part"
    ff_part.write_bytes(b"partial pdf")
    assert has_active_companion_file(ff_target) is True
    ff_part.unlink()
    assert has_active_companion_file(ff_target) is False

    # 0-byte placeholder + stem .crdownload
    cr_sidecar = tmp_path / "statement.crdownload"
    cr_sidecar.write_bytes(b"partial")
    assert has_active_companion_file(ff_target) is True
    cr_sidecar.unlink()

    # Non-empty Office document with Word ~$ stem-sliced owner lock
    word_doc = tmp_path / "quarterly_report.docx"
    word_doc.write_bytes(b"PK\x03\x04docxcontent")
    word_lock = tmp_path / "~$arterly_report.docx"
    word_lock.write_bytes(b"lock")
    assert has_active_companion_file(word_doc) is True
    word_lock.unlink()
    assert has_active_companion_file(word_doc) is False

    # Non-empty file does NOT false-positive on an unrelated <stem>.tmp sibling
    notes = tmp_path / "notes.txt"
    notes.write_text("completed notes", encoding="utf-8")
    unrelated_tmp = tmp_path / "notes.tmp"
    unrelated_tmp.write_text("scratch", encoding="utf-8")
    assert has_active_companion_file(notes) is False


def _make_live_daemon_settings(tmp_path, monkeypatch) -> AppSettings:
    app_dir = tmp_path / "app_dir"
    app_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("AUTOSORTER_APP_DIR", str(app_dir))
    cfg = AppSettings(filepath=str(app_dir / "settings.json"))
    cfg.AI_CONSENT_GRANTED = False
    cfg.DEBOUNCE_DELAY = 0.06
    cfg.MAX_DEBOUNCE_DELAY = 0.35
    cfg.DEDUP_WINDOW = 0.05
    cfg.RECONCILIATION_INTERVAL = 60.0
    cfg.KEYWORD_RULES = {"invoice": "Invoices"}
    cfg._save()
    return cfg


def test_daemon_defers_open_zero_byte_stream_and_sorts_closed_zero_byte_file(
    tmp_path, monkeypatch
):
    """Open 0-byte streams stay in place until written and closed; closed 0-byte files proceed after DEBOUNCE_DELAY."""
    from smart_autosorter.core.db_conn import clear_connection_cache

    settings = _make_live_daemon_settings(tmp_path, monkeypatch)
    ws = tmp_path / "watched_downloads"
    ws.mkdir()

    daemon = ContinuousWatchdogDaemon(settings, str(ws))
    try:
        daemon.start()
        handler = DaemonFolderHandler(daemon)

        stream_path = ws / "invoice_open_stream.txt"
        fh = open(stream_path, "wb")
        try:
            handler.on_any_event(FileCreatedEvent(str(stream_path)))
            time.sleep(0.22)
            # Still open at 0 bytes -> must NOT be moved prematurely
            assert stream_path.is_file()
            assert not (ws / "Invoices" / "invoice_open_stream.txt").exists()

            fh.write(b"Invoice #4040 streaming payload")
            fh.flush()
            handler.on_any_event(FileModifiedEvent(str(stream_path)))
            time.sleep(0.18)
            # Still held open by writer -> must remain untouched
            assert stream_path.is_file()
            assert not (ws / "Invoices" / "invoice_open_stream.txt").exists()
        finally:
            fh.close()

        # Also drop a legitimate closed 0-byte file with no writer and no companion
        empty_legit = ws / "invoice_empty_marker.txt"
        empty_legit.write_bytes(b"")
        handler.on_any_event(FileCreatedEvent(str(empty_legit)))

        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline:
            if (ws / "Invoices" / "invoice_open_stream.txt").is_file() and (
                ws / "Invoices" / "invoice_empty_marker.txt"
            ).is_file():
                break
            time.sleep(0.05)

        moved_stream = ws / "Invoices" / "invoice_open_stream.txt"
        assert moved_stream.is_file()
        assert moved_stream.read_bytes() == b"Invoice #4040 streaming payload"
        assert (ws / "Invoices" / "invoice_empty_marker.txt").is_file()
        assert (ws / "Invoices" / "invoice_empty_marker.txt").read_bytes() == b""
    finally:
        daemon.stop()
        clear_connection_cache(only_current_and_inactive=False)


def test_daemon_firefox_part_rename_and_safari_bundle_and_office_lock(
    tmp_path, monkeypatch
):
    """Firefox .part renames, Office ~$* locks, and Safari *.download/ bundles sort cleanly only after completion."""
    from smart_autosorter.core.db_conn import clear_connection_cache

    settings = _make_live_daemon_settings(tmp_path, monkeypatch)
    settings.DEDUP_WINDOW = 2.0
    settings._save()

    ws = tmp_path / "browser_downloads"
    ws.mkdir()

    daemon = ContinuousWatchdogDaemon(settings, str(ws))
    try:
        daemon.start()
        handler = DaemonFolderHandler(daemon)

        # 1. Firefox pattern: 0-byte placeholder + .part active stream
        ff_final = ws / "invoice_firefox.txt"
        ff_part = ws / "invoice_firefox.txt.part"
        ff_final.write_bytes(b"")
        ff_part.write_text("Firefox completed invoice payload", encoding="utf-8")

        handler.on_any_event(FileCreatedEvent(str(ff_final)))
        handler.on_any_event(FileModifiedEvent(str(ff_part)))

        # 2. Safari *.download/ bundle while active
        safari_bundle = ws / "invoice_safari.txt.download"
        safari_bundle.mkdir()
        safari_payload = safari_bundle / "invoice_safari.txt"
        safari_payload.write_text("Safari unbundled invoice", encoding="utf-8")
        handler.on_any_event(FileCreatedEvent(str(safari_payload)))

        # 3. Office document held by ~$ lock file
        locked_doc = ws / "invoice_word.txt"
        lock_sidecar = ws / "~$invoice_word.txt"
        lock_sidecar.write_text("lock owner", encoding="utf-8")
        locked_doc.write_text("Word edited invoice", encoding="utf-8")
        handler.on_any_event(FileCreatedEvent(str(lock_sidecar)))
        handler.on_any_event(FileCreatedEvent(str(locked_doc)))

        time.sleep(0.22)
        assert ff_final.is_file() and ff_final.stat().st_size == 0
        assert ff_part.is_file()
        assert safari_payload.is_file()
        assert locked_doc.is_file()
        assert lock_sidecar.is_file()
        assert not (ws / "Invoices").exists()

        # Firefox finishes: atomic rename .part -> final emits FileMovedEvent inside DEDUP_WINDOW
        os.replace(ff_part, ff_final)
        handler.on_any_event(FileMovedEvent(str(ff_part), str(ff_final)))

        # Safari finishes: moves payload out of *.download/ bundle and removes bundle dir
        safari_final = ws / "invoice_safari.txt"
        os.replace(safari_payload, safari_final)
        safari_bundle.rmdir()
        handler.on_any_event(FileMovedEvent(str(safari_payload), str(safari_final)))

        # Office closes: removes ~$ lock file
        lock_sidecar.unlink()

        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline:
            if (
                (ws / "Invoices" / "invoice_firefox.txt").is_file()
                and (ws / "Invoices" / "invoice_safari.txt").is_file()
                and (ws / "Invoices" / "invoice_word.txt").is_file()
            ):
                break
            time.sleep(0.05)

        assert (ws / "Invoices" / "invoice_firefox.txt").read_text(
            encoding="utf-8"
        ) == "Firefox completed invoice payload"
        assert (ws / "Invoices" / "invoice_safari.txt").read_text(
            encoding="utf-8"
        ) == "Safari unbundled invoice"
        assert (ws / "Invoices" / "invoice_word.txt").read_text(
            encoding="utf-8"
        ) == "Word edited invoice"
    finally:
        daemon.stop()
        clear_connection_cache(only_current_and_inactive=False)


@pytest.mark.anyio
async def test_stat_instability_and_capped_quiescence_retries(tmp_path, monkeypatch):
    """Stat instability and capped loop.call_later retries prevent premature moves and endless loops."""
    from smart_autosorter.core.db_conn import clear_connection_cache

    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    settings.DEBOUNCE_DELAY = 0.05
    settings.MAX_DEBOUNCE_DELAY = 0.15
    daemon = ContinuousWatchdogDaemon(settings, str(tmp_path))
    daemon.state = DaemonState.RUNNING
    daemon._event_queue = asyncio.PriorityQueue()
    daemon.MAX_QUIESCENCE_RETRIES = 2

    growing_file = tmp_path / "growing_cross_user.bin"
    growing_file.write_bytes(b"chunk0")

    stat_counter = 0

    def _changing_stat(_path: str):
        nonlocal stat_counter
        stat_counter += 1
        return (stat_counter * 1024, stat_counter * 1000, 999)

    triage_calls: list[str] = []

    async def _record_triage(abs_p: str, cancel_token=None):
        triage_calls.append(abs_p)

    try:
        monkeypatch.setattr(daemon, "_stat_file_signature", _changing_stat)
        monkeypatch.setattr(daemon, "_is_file_actively_written", lambda _p: False)
        monkeypatch.setattr(daemon, "_triage_file_path", _record_triage)

        loop = asyncio.get_running_loop()
        scheduled_delays: list[float] = []
        orig_call_later = loop.call_later

        def _spy_call_later(delay, callback, *args, **kwargs):
            if getattr(callback, "__name__", "") == "_requeue":
                scheduled_delays.append(delay)
            return orig_call_later(delay, callback, *args, **kwargs)

        monkeypatch.setattr(loop, "call_later", _spy_call_later)

        # Retry 1: stat keeps changing -> deferred via loop.call_later, not triaged
        await daemon._process_single_event(
            FileChangeEvent("created", str(growing_file))
        )
        assert triage_calls == []
        assert len(scheduled_delays) == 1

        # Retry 2: still changing -> deferred via loop.call_later (hits cap of 2)
        await daemon._process_single_event(
            FileChangeEvent("modified", str(growing_file))
        )
        assert triage_calls == []
        assert len(scheduled_delays) == 2

        # Attempt 3: exceeds MAX_QUIESCENCE_RETRIES (2) -> stops re-queueing without moving
        await daemon._process_single_event(
            FileChangeEvent("modified", str(growing_file))
        )
        assert triage_calls == []
        assert len(scheduled_delays) == 2
        assert growing_file.is_file()
    finally:
        daemon.stop()
        clear_connection_cache(only_current_and_inactive=False)
