"""Unit, TUI, and CLI tests for shared diagnostics service, searchable help, and CLI export/doctor."""

from __future__ import annotations

import asyncio
import json
import os
import stat
from pathlib import Path
from typing import Any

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
            exported_path = modal.action_export_diagnostics()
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
            out_path = modal.action_export_diagnostics()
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

            exported_path = app.action_export_diagnostics()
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
            out_path = modal.action_export_diagnostics()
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
    assert set(doc_data["checks"].keys()) == {"log", "config", "database", "model"}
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
