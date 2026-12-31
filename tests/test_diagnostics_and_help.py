"""Unit, TUI, and CLI tests for shared diagnostics service, searchable help, and CLI export/doctor."""

from __future__ import annotations

import asyncio
import json
import os
import stat
import threading
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from textual.widgets import Button, Input, Select

from app.config import AppSettings
from app.core.audit_reporter import generate_audit_report
from app.core.diagnostics import (
    build_scrubbed_diagnostics_payload,
    collect_doctor_report,
    export_scrubbed_diagnostics,
    write_secure_diagnostic_file,
)
from app.ui.command_registry import COMMAND_REGISTRY
from app.ui.modals.help import (
    TroubleshootingHelpModal,
    list_troubleshooting_topics,
)
from app.ui.modals.reports import AuditReportModal
from app.ui.modals.session import RollbackErrorModal
from app.ui.notifications import TROUBLESHOOTING_URL
from app.ui.tui import AutoSorterTUI
from tests.cli_harness import run_cli
from tests.conftest import settle_tui
from tests.synthetic_secrets import make_github_pat, make_stripe_key

pytestmark = pytest.mark.xdist_group(name="tui_recovery_quarantine")


def test_core_diagnostics_redaction_and_context(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """Shared diagnostics service scrubs home paths, secrets, and excludes enc: lines."""
    fake_home = tmp_path / "fake_home_user"
    fake_home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(fake_home))

    stripe_secret = make_stripe_key()
    gh_secret = make_github_pat()
    log_path = tmp_path / "autosorter.log"
    log_path.write_text(
        "\n".join(
            [
                f"2026-05-01 INFO Scanning {fake_home}/Documents/report.pdf",
                f"2026-05-01 ERROR Auth failed token={stripe_secret} pat={gh_secret}",
                "2026-05-01 DEBUG Loaded secret=enc:v1:encrypted_payload_must_not_appear",
                "2026-05-01 WARNING Safe diagnostic line preserved",
            ]
        ),
        encoding="utf-8",
    )

    settings = AppSettings()
    settings._settings_model.LOG_FILE = str(log_path)

    payload, log_loaded = build_scrubbed_diagnostics_payload(
        settings=settings,
        event_title=f"Audit error in {fake_home}/Inbox",
        error_summary=(
            f"Failed moving {fake_home}/Inbox/a.pdf ({stripe_secret})\n"
            "key=enc:v1:should_be_dropped\n"
            "Permission denied on target"
        ),
        audit_failure_counts={
            "total_files": 5,
            "mismatch_fail_count": 2,
            "move_fail_count": 1,
        },
        extra_context={
            "session_id": "sess_42",
            "base_dir": str(fake_home / "Inbox"),
            "encrypted_field": "enc:v1:never_emit",
        },
        home_dir=str(fake_home),
    )

    assert log_loaded is True
    assert str(fake_home) not in payload
    assert stripe_secret not in payload
    assert gh_secret not in payload
    assert "enc:" not in payload
    assert "Safe diagnostic line preserved" in payload
    assert "Permission denied on target" in payload
    assert "mismatch_fail_count: 2" in payload
    assert "move_fail_count: 1" in payload
    assert "session_id: sess_42" in payload


def test_core_diagnostics_0o600_and_fallback_chain(tmp_path: Path) -> None:
    """Secure file writer enforces 0o600 permissions and falls back exports -> app_dir -> temp."""
    # 1. Primary: <app_dir>/exports
    app_dir = tmp_path / "app_dir_primary"
    out_primary = Path(write_secure_diagnostic_file("hello", app_dir=app_dir))
    assert out_primary.exists()
    assert out_primary.parent == app_dir / "exports"
    if os.name != "nt":
        assert stat.S_IMODE(out_primary.stat().st_mode) == 0o600

    # 2. Fallback to <app_dir> when <app_dir>/exports is blocked by a regular file
    app_dir_fb = tmp_path / "app_dir_fallback"
    app_dir_fb.mkdir(parents=True, exist_ok=True)
    (app_dir_fb / "exports").write_text("blocker", encoding="utf-8")
    out_fb = Path(write_secure_diagnostic_file("fallback", app_dir=app_dir_fb))
    assert out_fb.exists()
    assert out_fb.parent == app_dir_fb
    if os.name != "nt":
        assert stat.S_IMODE(out_fb.stat().st_mode) == 0o600

    # 3. Fallback to system temp file when app_dir itself is blocked by a regular file
    app_dir_file = tmp_path / "app_dir_is_a_file"
    app_dir_file.write_text("blocker", encoding="utf-8")
    out_tmp = Path(write_secure_diagnostic_file("temp-fallback", app_dir=app_dir_file))
    try:
        assert out_tmp.exists()
        assert out_tmp.name.startswith("sortify-diagnostics-")
        if os.name != "nt":
            assert stat.S_IMODE(out_tmp.stat().st_mode) == 0o600
    finally:
        out_tmp.unlink(missing_ok=True)

    # 4. Explicit output path override
    explicit = tmp_path / "nested" / "custom-diag.log"
    result = export_scrubbed_diagnostics(output_path=explicit, event_title="Custom")
    assert Path(result.output_path) == explicit
    assert explicit.exists()
    if os.name != "nt":
        assert stat.S_IMODE(explicit.stat().st_mode) == 0o600


def test_troubleshooting_topics_index_covers_all_headings() -> None:
    """Offline topic parser extracts all 6 ## sections and 5 ### subsections from docs/troubleshooting.md."""
    topics = list_troubleshooting_topics()
    h2_topics = [t for t in topics if t.level == 2]
    h3_topics = [t for t in topics if t.level == 3]

    assert len(h2_topics) == 6
    assert len(h3_topics) == 5
    assert len(topics) == 11
    anchors = {t.anchor for t in topics}
    assert "model-download-failures" in anchors
    assert "network-errors" in anchors
    assert "session-recovery" in anchors
    assert "multi-session-recovery" in anchors
    assert "dropzone-errors" in anchors
    assert "cro-forensic-ingestion" in anchors


def test_troubleshooting_help_modal_search_topic_nav_and_export(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """TroubleshootingHelpModal supports live / search, focus guard, topic selector, announcements, and export."""
    fake_home = tmp_path / "help_home"
    fake_home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(fake_home))

    secret = make_stripe_key()
    log_path = tmp_path / "help_diag.log"
    log_path.write_text(
        f"2026-05-01 ERROR {fake_home}/file.pdf token={secret}\n"
        "2026-05-01 DEBUG enc:v1:hidden_key\n"
        "2026-05-01 INFO Help diagnostic marker\n",
        encoding="utf-8",
    )

    settings = AppSettings()
    settings._settings_model.AI_CONSENT_GRANTED = True
    settings._settings_model.LOG_FILE = str(log_path)

    async def _test() -> None:
        app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path), skip_wizard=True)
        async with app.run_test(size=(100, 32)) as pilot:
            await pilot.pause(0.05)
            modal = TroubleshootingHelpModal(anchor="session-recovery")
            app.push_screen(modal)
            await pilot.pause(0.05)

            assert isinstance(app.screen, TroubleshootingHelpModal)
            search_input = modal.query_one("#help-search-input", Input)
            topic_select = modal.query_one("#help-topic-select", Select)
            assert len(modal._all_topics) == 11
            assert topic_select.value == "session-recovery"

            # Pressing / outside input focuses search input
            await pilot.press("slash")
            await pilot.pause(0.05)
            assert search_input.has_focus

            # Typing / inside search input inserts '/' rather than hijacking focus
            await pilot.press("slash")
            await pilot.pause(0.05)
            assert search_input.value == "/"
            assert search_input.has_focus

            # Live filter for "dropzone" narrows topics and announces match count
            search_input.value = "dropzone"
            await pilot.pause(0.1)
            assert len(modal._filtered_topics) >= 1
            assert any(t.anchor == "dropzone-errors" for t in modal._filtered_topics)
            last_ann = modal.get_last_announcement() or ""
            assert "matching troubleshooting topic(s) found." in last_ann

            # Clear search restores all 11 topics
            search_input.value = ""
            await pilot.pause(0.1)
            assert len(modal._filtered_topics) == 11

            # Topic selector switches section
            topic_select.value = "cro-forensic-ingestion"
            await pilot.pause(0.1)
            assert modal.section_anchor == "cro-forensic-ingestion"
            assert "CRO" in modal.section_title

            # Export Diagnostics button writes 0o600 scrubbed file
            exported_path = await modal.action_export_diagnostics()
            assert exported_path is not None
            exported = Path(exported_path)
            assert exported.exists()
            if os.name != "nt":
                assert stat.S_IMODE(exported.stat().st_mode) == 0o600
            body = exported.read_text(encoding="utf-8")
            assert str(fake_home) not in body
            assert secret not in body
            assert "enc:" not in body
            assert "Help diagnostic marker" in body

    asyncio.run(_test())


def test_audit_report_modal_help_and_export_diagnostics(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """AuditReportModal defines HELP_URL, opens help via ?/F1/button, and exports failure diagnostics."""
    assert AuditReportModal.HELP_URL == f"{TROUBLESHOOTING_URL}#session-recovery"

    fake_home = tmp_path / "audit_home"
    fake_home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(fake_home))

    secret = make_github_pat()
    log_path = tmp_path / "audit_diag.log"
    log_path.write_text(
        f"2026-05-01 ERROR Move failed in {fake_home}/Docs secret={secret}\n"
        "2026-05-01 INFO enc:v1:encrypted_line_excluded\n"
        "2026-05-01 ERROR Verification mismatch logged\n",
        encoding="utf-8",
    )

    records = [
        {
            "source_path": str(fake_home / "Docs" / "ok.pdf"),
            "destination_path": str(fake_home / "Docs" / "Sorted" / "ok.pdf"),
            "pre_hash": "aaaa1111",
            "post_hash": "aaaa1111",
        },
        {
            "source_path": str(fake_home / "Docs" / "bad.pdf"),
            "destination_path": str(fake_home / "Docs" / "Sorted" / "bad.pdf"),
            "pre_hash": "bbbb1111",
            "post_hash": "cccc2222",
            "error": f"Hash mismatch for {fake_home}/Docs/bad.pdf ({secret})",
        },
    ]
    report_data = generate_audit_report(str(fake_home / "Docs"), records)

    settings = AppSettings()
    settings._settings_model.AI_CONSENT_GRANTED = True
    settings._settings_model.LOG_FILE = str(log_path)

    async def _test() -> None:
        app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path), skip_wizard=True)
        async with app.run_test(size=(100, 32)) as pilot:
            await pilot.pause(0.05)
            modal = AuditReportModal(report_data=report_data)
            app.push_screen(modal)
            await pilot.pause(0.05)

            # Help button exists and opens TroubleshootingHelpModal
            assert modal.query_one("#btn-help", Button) is not None
            assert modal.query_one("#btn-export-diagnostics", Button) is not None

            # F1 routes via action_open_help_overlay to TroubleshootingHelpModal
            await pilot.press("f1")
            await pilot.pause(0.05)
            assert isinstance(app.screen, TroubleshootingHelpModal)
            assert app.screen.section_anchor == "session-recovery"
            app.screen.action_close()
            await pilot.pause(0.05)
            assert app.screen is modal

            # ? routes to TroubleshootingHelpModal when outside text input
            modal.query_one("#btn-close", Button).focus()
            await pilot.pause(0.05)
            await pilot.press("question_mark")
            await pilot.pause(0.05)
            assert isinstance(app.screen, TroubleshootingHelpModal)
            app.screen.action_close()
            await pilot.pause(0.05)
            assert app.screen is modal

            # Export Diagnostics writes 0o600 scrubbed report with audit failure summary
            out_path = await modal.action_export_diagnostics()
            assert out_path is not None
            exported = Path(out_path)
            assert exported.exists()
            if os.name != "nt":
                assert stat.S_IMODE(exported.stat().st_mode) == 0o600
            body = exported.read_text(encoding="utf-8")
            assert str(fake_home) not in body
            assert secret not in body
            assert "enc:" not in body
            assert "Post-Sort Verification Audit" in body
            assert "mismatch_fail_count: 1" in body
            assert "Verification mismatch logged" in body

    asyncio.run(_test())


def test_command_registry_and_tui_handlers_for_help_and_diagnostics(
    tmp_path: Path,
) -> None:
    """COMMAND_REGISTRY exposes Open Troubleshooting Guide and Export Diagnostics wired to TUI."""
    by_id = {cmd.id: cmd for cmd in COMMAND_REGISTRY}
    assert "open_troubleshooting_guide" in by_id
    assert by_id["open_troubleshooting_guide"].title == "Open Troubleshooting Guide"
    assert (
        by_id["open_troubleshooting_guide"].action_name
        == "action_open_troubleshooting_guide"
    )
    assert "export_diagnostics" in by_id
    assert by_id["export_diagnostics"].title == "Export Diagnostics"
    assert by_id["export_diagnostics"].action_name == "action_export_diagnostics"

    settings = AppSettings()
    settings._settings_model.AI_CONSENT_GRANTED = True

    async def _test() -> None:
        app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path), skip_wizard=True)
        async with app.run_test(size=(100, 32)) as pilot:
            await pilot.pause(0.05)

            app.action_open_troubleshooting_guide()
            await pilot.pause(0.05)
            assert isinstance(app.screen, TroubleshootingHelpModal)
            app.screen.action_close()
            await pilot.pause(0.05)

            exported_path = await app.action_export_diagnostics()
            assert exported_path is not None
            exported = Path(exported_path)
            assert exported.exists()
            if os.name != "nt":
                assert stat.S_IMODE(exported.stat().st_mode) == 0o600

    asyncio.run(_test())


def test_rollback_error_modal_uses_shared_diagnostics_service(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """RollbackErrorModal delegates to app.core.diagnostics and preserves payload/permissions."""
    import app.core.diagnostics as diag_mod

    called: dict[str, Any] = {}
    orig_build = diag_mod.build_scrubbed_diagnostics_payload

    def spy_build(*args: Any, **kwargs: Any) -> tuple[str, bool]:
        called["kwargs"] = kwargs
        return orig_build(*args, **kwargs)

    monkeypatch.setattr(diag_mod, "build_scrubbed_diagnostics_payload", spy_build)

    settings = AppSettings()
    settings._settings_model.AI_CONSENT_GRANTED = True
    modal = RollbackErrorModal("Undo Failed", "Permission denied", settings=settings)

    async def _test() -> None:
        app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path), skip_wizard=True)
        async with app.run_test(size=(100, 32)) as pilot:
            await pilot.pause(0.05)
            app.push_screen(modal)
            await pilot.pause(0.05)
            out_path = await modal.action_export_diagnostics()
            assert out_path is not None
            assert Path(out_path).exists()
            assert called.get("kwargs", {}).get("event_title") == "Undo Failed"

    asyncio.run(_test())


def test_cli_diagnostics_export_and_doctor(tmp_path: Path, monkeypatch: Any) -> None:
    """CLI `diagnostics export` and `diagnostics doctor` work with --output and --json without leaking secrets."""
    fake_home = tmp_path / "cli_home"
    fake_home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(fake_home))

    secret = make_stripe_key()
    log_path = fake_home / "cli_autosorter.log"
    log_path.write_text(
        f"2026-05-01 INFO Home path {fake_home}/work secret={secret}\n"
        "2026-05-01 DEBUG enc:v1:secret_blob\n"
        "2026-05-01 INFO CLI marker line\n",
        encoding="utf-8",
    )
    settings_file = fake_home / "settings.json"
    settings_file.write_text(
        json.dumps(
            {
                "LOG_FILE": str(log_path),
                "PROXY": f"http://user:{secret}@proxy.example.com:8080",
                "AI_CONSENT_GRANTED": False,
            }
        ),
        encoding="utf-8",
    )

    out_file = tmp_path / "cli_export.log"
    code, stdout, stderr = run_cli(
        [
            "diagnostics",
            "export",
            "--settings-file",
            str(settings_file),
            "--output",
            str(out_file),
            "--json",
        ],
        catch_exceptions=True,
        patch_stdin=False,
    )
    assert code == 0, f"stderr={stderr}"
    export_data = json.loads(stdout)
    assert export_data["status"] == "ok"
    assert Path(export_data["output_path"]) == out_file
    assert out_file.exists()
    if os.name != "nt":
        assert stat.S_IMODE(out_file.stat().st_mode) == 0o600
    body = out_file.read_text(encoding="utf-8")
    assert str(fake_home) not in body
    assert secret not in body
    assert "enc:" not in body
    assert "CLI marker line" in body

    # Doctor --json
    code_doc, stdout_doc, stderr_doc = run_cli(
        [
            "diagnostics",
            "doctor",
            "--settings-file",
            str(settings_file),
            "--json",
        ],
        catch_exceptions=True,
        patch_stdin=False,
    )
    assert code_doc == 0, f"stderr={stderr_doc}"
    assert str(fake_home) not in stdout_doc
    assert secret not in stdout_doc
    assert "enc:" not in stdout_doc
    doc_data = json.loads(stdout_doc)
    assert doc_data["status"] in ("ok", "degraded")
    expected_check_keys = {
        "log",
        "config",
        "database",
        "model",
        "generative_naming",
        "easyocr",
        "whisper",
    }
    assert set(doc_data["checks"].keys()) == expected_check_keys
    for check_key in expected_check_keys:
        remediation = doc_data["checks"][check_key]["remediation"]
        assert isinstance(remediation, dict)
        assert isinstance(remediation["summary"], str) and remediation["summary"]
        assert "cli_command" in remediation
        assert remediation["tui_action"] in (
            None,
            "open_model_manager",
            "open_settings",
            "open_active_rules",
        )
        assert isinstance(remediation["anchor"], str) and remediation["anchor"]
    assert doc_data["checks"]["log"]["exists"] is True
    assert doc_data["checks"]["config"]["exists"] is True
    assert doc_data["checks"]["config"]["proxy_configured"] is True

    # Direct collect_doctor_report also scrubs home paths
    settings_obj = AppSettings(filepath=str(settings_file))
    direct_report = collect_doctor_report(
        settings=settings_obj, home_dir=str(fake_home)
    )
    serialized = json.dumps(direct_report)
    assert str(fake_home) not in serialized
    assert secret not in serialized
    assert "enc:" not in serialized


def _extract_log_excerpt(payload: str) -> str:
    """Return the application log excerpt section from a diagnostics payload."""
    marker = "--- Application Log Excerpt ---\n"
    assert marker in payload
    return payload.split(marker, 1)[1]


def test_tail_reader_byte_identical_to_full_file_slicing(tmp_path: Path) -> None:
    """Reverse-chunk tail reader matches full-file slicing on small, UTF-8, CRLF, and large logs."""
    from app.core.diagnostics import _read_tail_lines

    # 1. Empty file
    empty_log = tmp_path / "empty.log"
    empty_log.write_bytes(b"")
    assert _read_tail_lines(empty_log, 10) == []
    payload, loaded = build_scrubbed_diagnostics_payload(
        log_file=empty_log, max_log_lines=10
    )
    assert loaded is True
    assert _extract_log_excerpt(payload) == ""

    # 2. Small files: fewer lines, exact match, more lines, with and without trailing newline
    for suffix in ("\n", ""):
        small_log = tmp_path / f"small_{len(suffix)}.log"
        lines = [f"2026-05-01 INFO line-{i}" for i in range(7)]
        small_log.write_text("\n".join(lines) + suffix, encoding="utf-8")
        for max_lines in (1, 3, 7, 15):
            assert (
                _read_tail_lines(small_log, max_lines, chunk_size=16)
                == (lines[-max_lines:])
            )
            payload_tail, loaded_tail = build_scrubbed_diagnostics_payload(
                log_file=small_log, max_log_lines=max_lines
            )
            assert loaded_tail is True
            assert _extract_log_excerpt(payload_tail) == (
                "\n".join(lines[-max_lines:]) + "\n"
            )

    # 3. Multi-byte UTF-8 characters spanning chunk boundaries (both small chunk_size and >64 KiB)
    utf8_log = tmp_path / "utf8_boundary.log"
    utf8_lines = [
        f"2026-05-01 INFO idx={i:04d} 日本語🚀café€_payload_{'é' * 37}"
        for i in range(1500)
    ]
    utf8_log.write_text("\n".join(utf8_lines) + "\n", encoding="utf-8")
    assert utf8_log.stat().st_size > 128 * 1024
    for chunk_size in (13, 64, 65536):
        assert _read_tail_lines(utf8_log, 25, chunk_size=chunk_size) == utf8_lines[-25:]
    payload_utf8, loaded_utf8 = build_scrubbed_diagnostics_payload(
        log_file=utf8_log, max_log_lines=50
    )
    assert loaded_utf8 is True
    assert _extract_log_excerpt(payload_utf8) == "\n".join(utf8_lines[-50:]) + "\n"

    # 4. CRLF line endings including chunk boundaries splitting \r and \n
    crlf_log = tmp_path / "crlf.log"
    crlf_lines = [f"2026-05-01 WARNING win-line-{i:04d} payload" for i in range(200)]
    crlf_log.write_bytes(("\r\n".join(crlf_lines) + "\r\n").encode("utf-8"))
    for chunk_size in (7, 19, 64, 65536):
        assert _read_tail_lines(crlf_log, 30, chunk_size=chunk_size) == crlf_lines[-30:]
    payload_crlf, loaded_crlf = build_scrubbed_diagnostics_payload(
        log_file=crlf_log, max_log_lines=30
    )
    assert loaded_crlf is True
    assert _extract_log_excerpt(payload_crlf) == "\n".join(crlf_lines[-30:]) + "\n"


def test_tail_reader_preserves_full_file_when_max_log_lines_non_positive(
    tmp_path: Path,
) -> None:
    """Passing max_log_lines <= 0 preserves full-file log reading."""
    log_path = tmp_path / "full_read.log"
    all_lines = [f"2026-05-01 INFO entry-{i}" for i in range(25)]
    log_path.write_text("\n".join(all_lines) + "\n", encoding="utf-8")

    for non_positive in (0, -1):
        payload, loaded = build_scrubbed_diagnostics_payload(
            log_file=log_path, max_log_lines=non_positive
        )
        assert loaded is True
        assert _extract_log_excerpt(payload) == "\n".join(all_lines) + "\n"


def test_tail_reader_caps_newline_free_corrupted_log_at_4mib(tmp_path: Path) -> None:
    """Newline-free corrupted logs stop at the 4 MiB cap and decode safely with replacement chars."""
    from app.core.diagnostics import _TAIL_READ_MAX_BYTES, _read_tail_lines

    corrupted_log = tmp_path / "newline_free.log"
    # 5 MiB without any newlines, plus invalid UTF-8 bytes inside the tail window
    prefix = b"Z" * (1024 * 1024)
    tail_body = b"B" * (_TAIL_READ_MAX_BYTES - 16) + b"\xff\xfeTAIL_END_MARK!"
    corrupted_log.write_bytes(prefix + tail_body)
    assert corrupted_log.stat().st_size == 5 * 1024 * 1024

    lines = _read_tail_lines(corrupted_log, 500)
    assert len(lines) == 1
    assert len(lines[0].encode("utf-8")) <= _TAIL_READ_MAX_BYTES + 16
    assert "\ufffd" in lines[0]
    assert lines[0].endswith("TAIL_END_MARK!")
    assert "Z" not in lines[0]

    payload, loaded = build_scrubbed_diagnostics_payload(
        log_file=corrupted_log, max_log_lines=500
    )
    assert loaded is True
    assert "TAIL_END_MARK!" in payload


def test_diagnostics_payload_seeks_tail_without_reading_full_large_log(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression test: diagnostics export seeks to the tail instead of reading an entire large log."""
    large_log = tmp_path / "large.log"
    line_template = "2026-05-01 INFO [worker.py:42] Processed document batch item {:06d} successfully.\n"
    total_lines = 80_000  # ~6.4 MiB
    with large_log.open("w", encoding="utf-8") as fh:
        for i in range(total_lines):
            fh.write(line_template.format(i))
    file_size = large_log.stat().st_size
    assert file_size > 5 * 1024 * 1024

    bytes_read_total = 0
    orig_open = Path.open

    class _CountingBinaryReader:
        def __init__(self, wrapped: Any) -> None:
            self._wrapped = wrapped

        def read(self, size: int = -1) -> bytes:
            nonlocal bytes_read_total
            data = self._wrapped.read(size)
            bytes_read_total += len(data)
            return data

        def __getattr__(self, name: str) -> Any:
            return getattr(self._wrapped, name)

        def __enter__(self) -> _CountingBinaryReader:
            return self

        def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> Any:
            return self._wrapped.__exit__(exc_type, exc, tb)

    def _spy_open(self: Path, mode: str = "r", *args: Any, **kwargs: Any) -> Any:
        fh = orig_open(self, mode, *args, **kwargs)
        if self == large_log and "b" in mode:
            return _CountingBinaryReader(fh)
        return fh

    monkeypatch.setattr(Path, "open", _spy_open)

    payload, loaded = build_scrubbed_diagnostics_payload(
        log_file=large_log, max_log_lines=500
    )
    assert loaded is True
    # Must read only the tail chunks, far less than the full >5 MiB file
    assert 0 < bytes_read_total < 512 * 1024
    assert bytes_read_total < file_size // 10

    excerpt_lines = _extract_log_excerpt(payload).splitlines()
    assert len(excerpt_lines) == 500
    assert f"{total_lines - 500:06d}" in excerpt_lines[0]
    assert f"{total_lines - 1:06d}" in excerpt_lines[-1]


def test_rotating_file_handler_configuration_rollover_guard_and_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """main.py attaches a UTF-8 RotatingFileHandler (10 MiB, 3 backups), tolerates rollover OSError, and closes on exit."""
    import logging
    import logging.handlers
    from types import SimpleNamespace

    from app.main import (
        _LOG_BACKUP_COUNT,
        _LOG_MAX_BYTES,
        _close_tracked_log_handlers,
        _configure_settings_and_logging,
        _SafeRotatingFileHandler,
    )

    app_dir = tmp_path / "rot_app_dir"
    keys_dir = tmp_path / "rot_keys_dir"
    app_dir.mkdir()
    monkeypatch.setenv("AUTOSORTER_APP_DIR", str(app_dir))
    monkeypatch.setenv("SORTIFY_KEYS_DIR", str(keys_dir))

    tracked_handlers: list[logging.Handler] = []
    tracked_filters: list[tuple[logging.Filterer, logging.Filter]] = []
    args = SimpleNamespace(
        max_workers=None,
        max_folders=None,
        max_depth=None,
        max_features=None,
        contextual_renaming=None,
        preserve_hierarchy=None,
        cleanup_empty_folders=None,
        conflict_policy=None,
        sorting_strategy=None,
        coherence_threshold=None,
        vision_engine=None,
        ocr_languages=None,
        ocr_gpu_enabled=None,
        audio_gpu_enabled=None,
        audio_max_workers=None,
        accept_ai_consent=False,
        decline_ai_consent=False,
        non_interactive=True,
        skip_wizard=True,
    )

    loaded_settings = None
    try:
        loaded_settings = _configure_settings_and_logging(
            args,
            tracked_handlers=tracked_handlers,
            tracked_filters=tracked_filters,
        )
        expected_log = os.path.normcase(os.path.abspath(loaded_settings.LOG_FILE))
        matching = [
            h
            for h in tracked_handlers
            if isinstance(h, logging.FileHandler)
            and os.path.normcase(os.path.abspath(getattr(h, "baseFilename", "")))
            == expected_log
        ]
        assert len(matching) == 1
        handler = matching[0]
        assert isinstance(handler, logging.handlers.RotatingFileHandler)
        assert isinstance(handler, logging.FileHandler)
        assert handler.encoding == "utf-8"
        assert handler.maxBytes == _LOG_MAX_BYTES == 10 * 1024 * 1024
        assert handler.backupCount == _LOG_BACKUP_COUNT == 3
    finally:
        if loaded_settings is not None and loaded_settings._save_timer is not None:
            loaded_settings._save_timer.cancel()
        _close_tracked_log_handlers(tracked_handlers, tracked_filters)

    # Verify handler was detached and closed on cleanup
    assert all(h not in logging.getLogger().handlers for h in tracked_handlers)
    assert all(getattr(h, "stream", None) is None for h in tracked_handlers)

    # Verify rollover caps backups at backupCount=3 and tolerates concurrent Windows OSError
    rot_log = tmp_path / "rollover_test.log"
    safe_handler = _SafeRotatingFileHandler(
        str(rot_log), maxBytes=128, backupCount=3, encoding="utf-8"
    )
    safe_handler.setFormatter(logging.Formatter("%(message)s"))
    try:
        for i in range(20):
            rec = logging.LogRecord(
                name="test",
                level=logging.INFO,
                pathname=__file__,
                lineno=1,
                msg=f"entry-{i:02d}-" + ("x" * 60),
                args=(),
                exc_info=None,
            )
            safe_handler.emit(rec)
        assert (tmp_path / "rollover_test.log.1").exists()
        assert (tmp_path / "rollover_test.log.3").exists()
        assert not (tmp_path / "rollover_test.log.4").exists()

        # Simulate Windows concurrent-process PermissionError during rollover
        def _locked_rotate(source: str, dest: str) -> None:
            raise PermissionError("file in use by another process")

        monkeypatch.setattr(safe_handler, "rotate", _locked_rotate)
        locked_rec = logging.LogRecord(
            name="test",
            level=logging.INFO,
            pathname=__file__,
            lineno=1,
            msg="after-locked-rollover-" + ("y" * 140),
            args=(),
            exc_info=None,
        )
        safe_handler.emit(locked_rec)
        assert safe_handler.stream is not None
        safe_handler.flush()
        assert "after-locked-rollover-" in rot_log.read_text(encoding="utf-8")
    finally:
        safe_handler.close()


def test_daemon_ignores_rotated_autosorter_log_backups(tmp_path: Path) -> None:
    """Daemon ignore rules continue to ignore autosorter.log and rotated backups .1 through .3."""
    from app.core.daemon import ContinuousWatchdogDaemon

    daemon = ContinuousWatchdogDaemon.__new__(ContinuousWatchdogDaemon)
    daemon.settings = AppSettings()
    daemon.base_dir = str(tmp_path)

    for name in (
        "autosorter.log",
        "autosorter.log.1",
        "autosorter.log.2",
        "autosorter.log.3",
    ):
        assert daemon._should_ignore_path_with_filter(str(tmp_path / name)) is True


def test_tui_diagnostics_export_oserror_guards_across_all_handlers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """All four TUI diagnostics handlers catch OSError cleanly without crashing or overwriting last path."""
    import app.core.diagnostics as diag_mod

    def _raise_export_error(*_args: Any, **_kwargs: Any) -> Any:
        raise OSError("disk full")

    monkeypatch.setattr(diag_mod, "export_scrubbed_diagnostics", _raise_export_error)
    monkeypatch.setattr(diag_mod, "write_secure_diagnostic_file", _raise_export_error)

    settings = AppSettings()
    settings._settings_model.AI_CONSENT_GRANTED = True
    report_data = generate_audit_report(str(tmp_path), [])

    async def _test() -> None:
        app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path), skip_wizard=True)
        async with app.run_test(size=(100, 32)) as pilot:
            await settle_tui(app, pilot)

            # 1. AutoSorterTUI.action_export_diagnostics
            with (
                patch.object(app, "notify") as mock_app_notify,
                patch.object(app, "announce") as mock_app_announce,
            ):
                res = await app.action_export_diagnostics()
                assert res is None
                assert app.is_running
                mock_app_notify.assert_called_once()
                assert mock_app_notify.call_args.kwargs.get("severity") == "error"
                assert "disk full" in str(mock_app_notify.call_args.args[0])
                mock_app_announce.assert_called_once()
                assert mock_app_announce.call_args.kwargs.get("priority") == "assertive"
                assert "disk full" in str(mock_app_announce.call_args.args[0])

            # 2. TroubleshootingHelpModal.action_export_diagnostics
            help_modal = TroubleshootingHelpModal()
            help_modal.last_exported_diagnostics_path = "/previous/help.log"
            app.push_screen(help_modal)
            await settle_tui(app, pilot)
            with (
                patch("app.ui.modals.help.notify") as mock_help_notify,
                patch.object(help_modal, "announce") as mock_help_announce,
            ):
                res_help = await help_modal.action_export_diagnostics()
                assert res_help is None
                assert help_modal.last_exported_diagnostics_path == "/previous/help.log"
                mock_help_notify.assert_called_once()
                assert mock_help_notify.call_args.kwargs.get("type") == "error"
                assert "disk full" in str(mock_help_notify.call_args.args[0])
                mock_help_announce.assert_called_once()
                assert (
                    mock_help_announce.call_args.kwargs.get("priority") == "assertive"
                )
            help_modal.action_close()
            await settle_tui(app, pilot)

            # 3. AuditReportModal.action_export_diagnostics
            report_modal = AuditReportModal(report_data=report_data)
            report_modal.last_exported_diagnostics_path = "/previous/audit.log"
            app.push_screen(report_modal)
            await settle_tui(app, pilot)
            with (
                patch.object(report_modal, "notify") as mock_rep_notify,
                patch.object(report_modal, "announce") as mock_rep_announce,
            ):
                res_rep = await report_modal.action_export_diagnostics()
                assert res_rep is None
                assert (
                    report_modal.last_exported_diagnostics_path == "/previous/audit.log"
                )
                mock_rep_notify.assert_called_once()
                assert mock_rep_notify.call_args.kwargs.get("severity") == "error"
                assert "disk full" in str(mock_rep_notify.call_args.args[0])
                mock_rep_announce.assert_called_once()
                assert mock_rep_announce.call_args.kwargs.get("priority") == "assertive"
            report_modal.action_cancel()
            await settle_tui(app, pilot)

            # 4. RollbackErrorModal.action_export_diagnostics
            err_modal = RollbackErrorModal(
                "Undo Failed", "Permission denied", settings=settings
            )
            err_modal.last_exported_diagnostics_path = "/previous/rollback.log"
            app.push_screen(err_modal)
            await settle_tui(app, pilot)
            with (
                patch("app.ui.modals.session.notify") as mock_sess_notify,
                patch.object(err_modal, "announce") as mock_sess_announce,
            ):
                res_sess = await err_modal.action_export_diagnostics()
                assert res_sess is None
                assert (
                    err_modal.last_exported_diagnostics_path == "/previous/rollback.log"
                )
                mock_sess_notify.assert_called_once()
                assert mock_sess_notify.call_args.kwargs.get("type") == "error"
                assert "disk full" in str(mock_sess_notify.call_args.args[0])
                mock_sess_announce.assert_called_once()
                assert (
                    mock_sess_announce.call_args.kwargs.get("priority") == "assertive"
                )

    asyncio.run(_test())


def test_tui_diagnostics_export_offloads_off_thread_and_deduplicates_in_flight(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """TUI diagnostics export runs off the UI event loop thread and suppresses duplicate in-flight writes."""
    import app.core.diagnostics as diag_mod

    started = threading.Event()
    release = threading.Event()
    observed_threads: list[int] = []
    out_file = tmp_path / "diag.log"

    def _slow_export(*_args: Any, **_kwargs: Any) -> diag_mod.DiagnosticExportResult:
        observed_threads.append(threading.get_ident())
        started.set()
        release.wait(timeout=5.0)
        return diag_mod.DiagnosticExportResult(
            output_path=str(out_file),
            log_loaded=True,
            bytes_written=42,
        )

    monkeypatch.setattr(diag_mod, "export_scrubbed_diagnostics", _slow_export)

    settings = AppSettings()
    settings._settings_model.AI_CONSENT_GRANTED = True

    async def _test() -> None:
        ui_thread_id = threading.get_ident()
        app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path), skip_wizard=True)
        async with app.run_test(size=(100, 32)) as pilot:
            await settle_tui(app, pilot)

            first_task = asyncio.create_task(app.action_export_diagnostics())
            assert await asyncio.to_thread(started.wait, 5.0)

            # Concurrent second invocation is ignored while the first is in flight
            duplicate_result = await app.action_export_diagnostics()
            assert duplicate_result is None
            assert len(observed_threads) == 1

            release.set()
            first_result = await first_task
            assert first_result == str(out_file)
            assert observed_threads[0] != ui_thread_id

            # Subsequent invocation after completion executes normally
            started.clear()
            second_result = await app.action_export_diagnostics()
            assert second_result == str(out_file)
            assert len(observed_threads) == 2
            assert observed_threads[1] != ui_thread_id

    asyncio.run(_test())


def test_collect_doctor_report_probes_remediation_strict_and_redaction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """collect_doctor_report probes all 7 runtimes, supports strict mode, and scrubs secrets in new fields."""
    import app.core.downloader as dl_mod
    import app.core.model_registry as reg_mod

    fake_home = tmp_path / "doctor_home"
    fake_home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(fake_home))

    secret = make_stripe_key()
    log_path = fake_home / "autosorter.log"
    log_path.write_text("2026-05-01 INFO ok\n", encoding="utf-8")
    settings_file = fake_home / "settings.json"
    settings_file.write_text(
        json.dumps(
            {
                "LOG_FILE": str(log_path),
                "PROXY": f"http://alice:{secret}@proxy.internal:8080",
            }
        ),
        encoding="utf-8",
    )
    settings = AppSettings(filepath=str(settings_file))

    monkeypatch.setattr(
        dl_mod,
        "get_ai_runtime_state",
        lambda **_kw: {
            "state": "fallback",
            "badge": "Fallback",
            "verified": False,
            "bundle_status": "missing",
            "onnxruntime_available": False,
            "model_dir": str(fake_home / "models" / "onnx"),
            "size_bytes": 0,
            "detail": f"Missing model at {fake_home}/models/onnx proxy=http://u:{secret}@p:8080",
        },
    )
    monkeypatch.setattr(
        dl_mod,
        "inspect_generative_runtime_state",
        lambda **_kw: {
            "ready": False,
            "status": "NOT_CONFIGURED",
            "gguf_valid": False,
            "llama_cpp_available": False,
            "source": "settings",
            "model_path": str(fake_home / "gguf" / "model.gguf"),
            "configured_path": "enc:v1:encrypted_gguf_path",
            "gguf_file": None,
            "size_bytes": 0,
            "recovery_action": "CONFIGURE_GENERATIVE_MODEL",
            "detail": f"Not configured at {fake_home}/gguf/model.gguf",
        },
    )
    monkeypatch.setattr(
        reg_mod,
        "inspect_easyocr_runtime_state",
        lambda **_kw: {
            "ready": False,
            "status": "MISSING_ML_EXTRA",
            "package_available": False,
            "weights_present": False,
            "model_dir": str(fake_home / ".EasyOCR" / "model"),
            "display_dir": str(fake_home / ".EasyOCR" / "model"),
            "configured_dir": str(fake_home / "custom_ocr"),
            "source": "settings",
            "languages": ["en"],
            "detail": f"EasyOCR missing in {fake_home}/custom_ocr token={secret}",
        },
    )
    monkeypatch.setattr(
        reg_mod,
        "inspect_whisper_runtime_state",
        lambda **_kw: {
            "ready": False,
            "status": "MISSING_WHISPER_AND_FFMPEG",
            "whisper_available": False,
            "ffmpeg_available": False,
            "whisper_path": str(fake_home / "bin" / "whisper"),
            "configured_whisper_cmd": "enc:v1:whisper_secret",
            "ffmpeg_path": None,
            "configured_ffmpeg_path": str(fake_home / "bin" / "ffmpeg"),
            "detail": f"Whisper missing at {fake_home}/bin/whisper",
        },
    )

    # Non-strict: optional AI fallback/missing does NOT mark overall status degraded
    report = collect_doctor_report(settings=settings, home_dir=str(fake_home))
    assert report["status"] == "ok"
    assert set(report["checks"].keys()) == {
        "log",
        "config",
        "database",
        "model",
        "generative_naming",
        "easyocr",
        "whisper",
    }
    assert report["checks"]["model"]["status"] == "fallback"
    assert report["checks"]["generative_naming"]["status"] == "missing"
    assert report["checks"]["easyocr"]["status"] == "fallback"
    assert report["checks"]["whisper"]["status"] == "missing"

    # Every check has a valid structured remediation object
    for check in report["checks"].values():
        rem = check["remediation"]
        assert set(rem.keys()) == {"summary", "cli_command", "tui_action", "anchor"}
        assert rem["summary"]
        assert rem["anchor"]

    # Redaction across all new check and remediation fields
    serialized = json.dumps(report)
    assert str(fake_home) not in serialized
    assert secret not in serialized
    assert "enc:" not in serialized
    assert report["checks"]["generative_naming"]["configured_path"] == "[REDACTED]"
    assert report["checks"]["whisper"]["configured_whisper_cmd"] == "[REDACTED]"

    # Strict: missing/fallback optional AI runtimes mark report degraded
    strict_report = collect_doctor_report(
        settings=settings, home_dir=str(fake_home), strict=True
    )
    assert strict_report["status"] == "degraded"

    # Strict returns ok when all 4 AI runtimes are ready
    monkeypatch.setattr(
        dl_mod,
        "get_ai_runtime_state",
        lambda **_kw: {
            "state": "ready",
            "badge": "Ready",
            "verified": True,
            "bundle_status": "verified",
            "onnxruntime_available": True,
            "model_dir": str(fake_home / "models"),
            "size_bytes": 100,
            "detail": "Ready",
        },
    )
    monkeypatch.setattr(
        dl_mod,
        "inspect_generative_runtime_state",
        lambda **_kw: {
            "ready": True,
            "status": "READY",
            "gguf_valid": True,
            "llama_cpp_available": True,
            "source": "settings",
            "model_path": str(fake_home / "m.gguf"),
            "configured_path": "",
            "gguf_file": str(fake_home / "m.gguf"),
            "size_bytes": 100,
            "recovery_action": None,
            "detail": "Ready",
        },
    )
    monkeypatch.setattr(
        reg_mod,
        "inspect_easyocr_runtime_state",
        lambda **_kw: {
            "ready": True,
            "status": "READY",
            "package_available": True,
            "weights_present": True,
            "model_dir": str(fake_home / "ocr"),
            "display_dir": "~/.EasyOCR/model",
            "configured_dir": "",
            "source": "default",
            "languages": ["en"],
            "detail": "Ready",
        },
    )
    monkeypatch.setattr(
        reg_mod,
        "inspect_whisper_runtime_state",
        lambda **_kw: {
            "ready": True,
            "status": "READY",
            "whisper_available": True,
            "ffmpeg_available": True,
            "whisper_path": "/usr/bin/whisper",
            "configured_whisper_cmd": "",
            "ffmpeg_path": "/usr/bin/ffmpeg",
            "configured_ffmpeg_path": "",
            "detail": "Ready",
        },
    )
    strict_ready_report = collect_doctor_report(
        settings=settings, home_dir=str(fake_home), strict=True
    )
    assert strict_ready_report["status"] == "ok"


def test_cli_diagnostics_doctor_text_output_strict_and_exit_codes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """CLI `diagnostics doctor` displays AI runtimes/hints, supports --strict, and exits 1 when degraded."""
    import app.core.diagnostics as diag_mod

    settings_file = tmp_path / "settings.json"
    settings_file.write_text("{}", encoding="utf-8")

    # 1. Text output shows AI runtimes + remediation hints and exits 0 when ok
    code_ok, stdout_ok, stderr_ok = run_cli(
        ["diagnostics", "doctor", "--settings-file", str(settings_file)],
        catch_exceptions=True,
        patch_stdin=False,
    )
    assert code_ok == 0, f"stderr={stderr_ok}"
    assert "Diagnostics Doctor Status: ok" in stdout_ok
    assert "Generative:" in stdout_ok
    assert "EasyOCR:" in stdout_ok
    assert "Whisper:" in stdout_ok
    assert "Hint:" in stdout_ok

    # 2. --strict exits 1 when optional AI runtimes are not ready
    code_strict, stdout_strict, stderr_strict = run_cli(
        [
            "diagnostics",
            "doctor",
            "--strict",
            "--settings-file",
            str(settings_file),
            "--json",
        ],
        catch_exceptions=True,
        patch_stdin=False,
    )
    assert code_strict == 1, f"stderr={stderr_strict}"
    strict_data = json.loads(stdout_strict)
    assert strict_data["status"] == "degraded"

    # 3. Hard error in a probe causes degraded status and exit code 1 even without --strict
    def _degraded_report(**_kw: Any) -> dict[str, Any]:
        return {
            "status": "degraded",
            "generated_at": "2026-05-01T00:00:00Z",
            "checks": {
                "log": {
                    "status": "error",
                    "path": "~/autosorter.log",
                    "remediation": {
                        "summary": "Fix log permissions.",
                        "cli_command": None,
                        "tui_action": "open_settings",
                        "anchor": "settings-configuration",
                    },
                },
                "config": {
                    "status": "ok",
                    "path": "~/settings.json",
                    "remediation": {
                        "summary": "OK",
                        "cli_command": None,
                        "tui_action": "open_settings",
                        "anchor": "settings-configuration",
                    },
                },
                "database": {
                    "status": "ok",
                    "path": "~/sortify.db",
                    "remediation": {
                        "summary": "OK",
                        "cli_command": None,
                        "tui_action": "open_active_rules",
                        "anchor": "session-recovery",
                    },
                },
                "model": {
                    "status": "ok",
                    "ai_state": "ready",
                    "verified": True,
                    "remediation": {
                        "summary": "OK",
                        "cli_command": None,
                        "tui_action": "open_model_manager",
                        "anchor": "model-download-failures",
                    },
                },
                "generative_naming": {
                    "status": "ok",
                    "runtime_status": "READY",
                    "llama_cpp_available": True,
                    "remediation": {
                        "summary": "OK",
                        "cli_command": None,
                        "tui_action": "open_model_manager",
                        "anchor": "model-download-failures",
                    },
                },
                "easyocr": {
                    "status": "ok",
                    "runtime_status": "READY",
                    "weights_present": True,
                    "remediation": {
                        "summary": "OK",
                        "cli_command": None,
                        "tui_action": "open_model_manager",
                        "anchor": "model-download-failures",
                    },
                },
                "whisper": {
                    "status": "ok",
                    "runtime_status": "READY",
                    "ffmpeg_available": True,
                    "remediation": {
                        "summary": "OK",
                        "cli_command": None,
                        "tui_action": "open_model_manager",
                        "anchor": "settings-configuration",
                    },
                },
            },
        }

    monkeypatch.setattr(diag_mod, "collect_doctor_report", _degraded_report)
    code_err, stdout_err, stderr_err = run_cli(
        ["diagnostics", "doctor", "--settings-file", str(settings_file)],
        catch_exceptions=True,
        patch_stdin=False,
    )
    assert code_err == 1, f"stderr={stderr_err}"
    assert "Diagnostics Doctor Status: degraded" in stdout_err
    assert "Fix log permissions." in stdout_err


def test_troubleshooting_help_modal_live_health_and_remediation_navigation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """TroubleshootingHelpModal loads live doctor health off-thread and navigates remediation buttons."""
    from textual.widgets import Label, Static

    import app.core.diagnostics as diag_mod
    from app.ui.modals.models import ModelManagerModal
    from app.ui.modals.rules import ActiveRuleManagerModal
    from app.ui.modals.settings import SettingsModal

    observed_threads: list[int] = []

    def _fake_doctor_report(**_kw: Any) -> dict[str, Any]:
        observed_threads.append(threading.get_ident())
        return {
            "status": "ok",
            "generated_at": "2026-05-01T00:00:00Z",
            "checks": {
                "log": {
                    "status": "ok",
                    "remediation": {
                        "summary": "Log OK",
                        "cli_command": None,
                        "tui_action": None,
                        "anchor": "session-recovery",
                    },
                },
                "config": {
                    "status": "missing",
                    "remediation": {
                        "summary": "Open Settings to save config.",
                        "cli_command": None,
                        "tui_action": "open_settings",
                        "anchor": "settings-configuration",
                    },
                },
                "database": {
                    "status": "missing",
                    "remediation": {
                        "summary": "Open Active Rules to manage rules.",
                        "cli_command": None,
                        "tui_action": "open_active_rules",
                        "anchor": "session-recovery",
                    },
                },
                "model": {
                    "status": "fallback",
                    "remediation": {
                        "summary": "Open Model Manager to download weights.",
                        "cli_command": "smart-autosorter model download",
                        "tui_action": "open_model_manager",
                        "anchor": "model-download-failures",
                    },
                },
                "generative_naming": {
                    "status": "missing",
                    "remediation": {
                        "summary": "Configure GGUF in Model Manager.",
                        "cli_command": None,
                        "tui_action": "open_model_manager",
                        "anchor": "model-download-failures",
                    },
                },
                "easyocr": {
                    "status": "fallback",
                    "remediation": {
                        "summary": "Install ml extra for EasyOCR.",
                        "cli_command": "uv tool install 'smart-autosorter[ml]'",
                        "tui_action": "open_model_manager",
                        "anchor": "model-download-failures",
                    },
                },
                "whisper": {
                    "status": "missing",
                    "remediation": {
                        "summary": "Configure whisper and ffmpeg.",
                        "cli_command": "uv tool install 'smart-autosorter[ml]'",
                        "tui_action": "open_model_manager",
                        "anchor": "settings-configuration",
                    },
                },
            },
        }

    monkeypatch.setattr(diag_mod, "collect_doctor_report", _fake_doctor_report)

    settings = AppSettings()
    settings._settings_model.AI_CONSENT_GRANTED = True

    async def _test() -> None:
        ui_thread_id = threading.get_ident()
        app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path), skip_wizard=True)
        async with app.run_test(size=(80, 24)) as pilot:
            await settle_tui(app, pilot)

            # Open via run_diagnostics_doctor action -> focuses Live System Health
            app.action_run_diagnostics_doctor()
            await settle_tui(app, pilot)
            assert isinstance(app.screen, TroubleshootingHelpModal)
            modal = app.screen
            assert modal.query_one("#btn-refresh-health", Button).has_focus
            assert observed_threads and observed_threads[0] != ui_thread_id

            summary_text = str(modal.query_one("#help-health-summary", Label).render())
            details_text = str(modal.query_one("#help-health-details", Static).render())
            assert "Live System Health: OK" in summary_text
            assert "GGUF: missing" in details_text
            assert "EasyOCR: fallback" in details_text
            assert "Whisper: missing" in details_text

            # Refresh re-runs doctor probe off-thread
            modal.action_refresh_health()
            await settle_tui(app, pilot)
            assert len(observed_threads) >= 2
            assert observed_threads[-1] != ui_thread_id

            # Keyboard shortcuts (/ search and Escape close) still work on narrow layout
            await pilot.press("slash")
            await settle_tui(app, pilot)
            assert modal.query_one("#help-search-input", Input).has_focus

            # Remediation buttons navigate to ModelManagerModal, SettingsModal, ActiveRuleManagerModal
            targets: list[tuple[str, type[Any]]] = [
                ("#btn-remediate-model-manager", ModelManagerModal),
                ("#btn-remediate-settings", SettingsModal),
                ("#btn-remediate-active-rules", ActiveRuleManagerModal),
            ]
            for btn_selector, expected_modal_cls in targets:
                if not isinstance(app.screen, TroubleshootingHelpModal):
                    app.action_run_diagnostics_doctor()
                    await settle_tui(app, pilot)
                assert isinstance(app.screen, TroubleshootingHelpModal)
                rem_btn = app.screen.query_one(btn_selector, Button)
                assert not rem_btn.has_class("hidden")
                rem_btn.press()
                await settle_tui(app, pilot)
                assert isinstance(app.screen, expected_modal_cls)
                app.pop_screen()
                await settle_tui(app, pilot)

    asyncio.run(_test())


def test_command_registry_exposes_run_diagnostics_doctor(tmp_path: Path) -> None:
    """COMMAND_REGISTRY registers run_diagnostics_doctor under Help and palette launches it."""
    by_id = {cmd.id: cmd for cmd in COMMAND_REGISTRY}
    assert "run_diagnostics_doctor" in by_id
    cmd = by_id["run_diagnostics_doctor"]
    assert cmd.category == "Help"
    assert cmd.action_name == "action_run_diagnostics_doctor"

    settings = AppSettings()
    settings._settings_model.AI_CONSENT_GRANTED = True

    async def _test() -> None:
        app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path), skip_wizard=True)
        async with app.run_test(size=(100, 32)) as pilot:
            await settle_tui(app, pilot)
            app.action_open_command_palette()
            await settle_tui(app, pilot)
            await pilot.press(*"doctor")
            await settle_tui(app, pilot)
            await pilot.press("enter")
            await settle_tui(app, pilot)
            assert isinstance(app.screen, TroubleshootingHelpModal)
            assert app.screen.query_one("#btn-refresh-health", Button).has_focus

    asyncio.run(_test())


def test_diagnostics_export_and_doctor_redact_all_pii_phi_categories(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """Diagnostic bundle export and doctor report redact all 7 PII/PHI categories, secrets, enc:, and home paths."""
    import app.core.downloader as dl_mod

    fake_home = tmp_path / "jdoe_home"
    fake_home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(fake_home))

    stripe_secret = make_stripe_key()
    log_path = tmp_path / "pii_diag.log"
    log_path.write_text(
        "\n".join(
            [
                f"2026-05-01 INFO Scanning {fake_home}/records/chart.pdf",
                "2026-05-01 ERROR Email jane.doe@clinic.org Phone (555) 234-5678 SSN 123-45-6789",
                "2026-05-01 ERROR Patient Name: Jane Doe MRN: 98765432 DOB: 04/12/1985 Diagnosis: Type 2 diabetes mellitus",
                f"2026-05-01 ERROR Auth token={stripe_secret}",
                "2026-05-01 DEBUG secret=enc:v1:must_be_dropped",
                "2026-05-01 INFO Clean marker line preserved",
            ]
        ),
        encoding="utf-8",
    )

    settings = AppSettings()
    settings._settings_model.LOG_FILE = str(log_path)

    out_file = tmp_path / "exports" / "scrubbed_pii_diag.log"
    result = export_scrubbed_diagnostics(
        settings=settings,
        output_path=out_file,
        event_title="Patient Name: Jane Doe failed intake",
        error_summary=(
            f"Path: {fake_home}/records/chart.pdf\n"
            "Contact: jane.doe@clinic.org / (555) 234-5678 / SSN 123-45-6789\n"
            "MRN: 98765432 DOB: 04/12/1985 Diagnosis: Type 2 diabetes mellitus\n"
            "credential=enc:v1:dropped_summary_line"
        ),
        extra_context={
            "patient_note": "Patient Name: Jane Doe MRN: 98765432",
            "source_path": str(fake_home / "records" / "chart.pdf"),
            "encrypted": "enc:v1:dropped_context",
        },
        home_dir=str(fake_home),
    )

    assert result.log_loaded is True
    assert out_file.exists()
    if os.name != "nt":
        assert stat.S_IMODE(out_file.stat().st_mode) == 0o600

    body = out_file.read_text(encoding="utf-8")
    sensitive_tokens = (
        str(fake_home),
        "jane.doe@clinic.org",
        "234-5678",
        "123-45-6789",
        "Jane Doe",
        "98765432",
        "04/12/1985",
        "diabetes",
        stripe_secret,
        "enc:",
        "must_be_dropped",
    )
    for token in sensitive_tokens:
        assert token not in body

    assert "<USER_HOME>" in body
    assert "[REDACTED_EMAIL]" in body
    assert "[REDACTED_PHONE]" in body
    assert "[REDACTED_SSN]" in body
    assert "[REDACTED_PHI]" in body
    assert "[REDACTED_SECRET]" in body
    assert "Clean marker line preserved" in body

    # Doctor report also scrubs PII/PHI embedded in diagnostic probe details
    monkeypatch.setattr(
        dl_mod,
        "get_ai_runtime_state",
        lambda **_kw: {
            "state": "fallback",
            "badge": "Fallback",
            "verified": False,
            "bundle_status": "missing",
            "onnxruntime_available": False,
            "model_dir": str(fake_home / "models"),
            "size_bytes": 0,
            "detail": (
                f"Failed loading {fake_home}/models for Patient Name: Jane Doe "
                f"email jane.doe@clinic.org phone (555) 234-5678 SSN 123-45-6789 "
                f"token={stripe_secret} MRN: 98765432 DOB: 04/12/1985 "
                f"Diagnosis: Type 2 diabetes mellitus"
            ),
        },
    )
    doctor_report = collect_doctor_report(settings=settings, home_dir=str(fake_home))
    serialized_doctor = json.dumps(doctor_report)
    for token in sensitive_tokens:
        assert token not in serialized_doctor
    assert "[REDACTED_EMAIL]" in serialized_doctor
    assert "[REDACTED_PHONE]" in serialized_doctor
    assert "[REDACTED_SSN]" in serialized_doctor
    assert "[REDACTED_PHI]" in serialized_doctor
    assert "[REDACTED_SECRET]" in serialized_doctor
