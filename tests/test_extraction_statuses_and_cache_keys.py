"""Tests for extraction statuses, composite cache keys, readiness views, and live previews."""

from __future__ import annotations

import argparse
import asyncio
import io
import json
import zipfile
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pypdf
import pypdf.errors
import pytest
from reportlab.pdfgen import canvas
from textual.widgets import DataTable, Input, Label, Static

from app.cli.model_cli import handle_model_command
from app.config import AppSettings, Settings
from app.core.env_helper import _ensure_sandbox_executable
from app.core.extractor import (
    ExtractionStatus,
    _read_preview_text_offline,
    compute_extraction_cache_key,
    extract_file_text,
    process_item_worker,
)
from app.core.extractor_strategies import (
    AudioExtractor,
    PdfExtractor,
    TxtExtractor,
)
from app.core.model_registry import (
    inspect_easyocr_runtime_state,
    inspect_whisper_runtime_state,
)
from app.core.plan_format import format_plan_tree
from app.ui.markup_utils import format_file_inspector_lines
from app.ui.modals.models import ModelManagerModal
from app.ui.modals.reports import ExtractionPreviewModal
from app.ui.tui import AutoSorterTUI
from app.ui.widgets.density_slider import DensitySlider


def _create_encrypted_pdf(path) -> str:
    """Create a real password-protected PDF file."""
    buf = io.BytesIO()
    c = canvas.Canvas(buf)
    c.drawString(72, 720, "Confidential quarterly statement content.")
    c.save()
    buf.seek(0)

    reader = pypdf.PdfReader(buf)
    writer = pypdf.PdfWriter()
    for page in reader.pages:
        writer.add_page(page)
    writer.encrypt("secret-password")

    with open(path, "wb") as f:
        writer.write(f)
    return str(path)


def _create_hybrid_pdf(path) -> str:
    """Create a 2-page PDF with 66 chars on page 1 and dense text on page 2."""
    buf = io.BytesIO()
    c = canvas.Canvas(buf)
    c.drawString(
        50,
        700,
        "Quarterly cover sheet memo for archive routing reference page one.",
    )
    c.showPage()
    c.drawString(
        50,
        700,
        "Approved vendor maintenance schedule and Q4 invoice totals for 2026. "
        "This page contains plenty of embedded digital text exceeding 200 characters "
        "so it stays in STANDARD extraction mode even when the density cutoff is raised.",
    )
    c.showPage()
    c.save()
    with open(path, "wb") as f:
        f.write(buf.getvalue())
    return str(path)


def _create_ole2_encrypted_office(path) -> str:
    """Create a minimal OLE2-wrapped encrypted Office payload."""
    ole2_magic = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
    payload = (
        ole2_magic
        + b"\x00" * 64
        + "EncryptionInfo".encode("utf-16-le")
        + b"\x00" * 16
        + "EncryptedPackage".encode("utf-16-le")
        + b"\x00" * 64
    )
    path.write_bytes(payload)
    return str(path)


def _create_encrypted_odt(path) -> str:
    """Create a minimal ODT ZIP archive with manifest encryption-data."""
    manifest = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<manifest:manifest xmlns:manifest="urn:oasis:names:tc:opendocument:xmlns:manifest:1.0">'
        '<manifest:file-entry manifest:full-path="content.xml">'
        "<manifest:encryption-data/>"
        "</manifest:file-entry>"
        "</manifest:manifest>"
    )
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("META-INF/manifest.xml", manifest)
        zf.writestr("content.xml", b"encrypted-bytes")
    return str(path)


# ---------------------------------------------------------------------------
# Requirement 1 & 5: Encrypted PDF / Office -> ENCRYPTED across stack
# ---------------------------------------------------------------------------


def test_encrypted_pdf_and_office_extractors_return_encrypted_status(tmp_path):
    """Encrypted PDFs and Office files propagate ExtractionStatus.ENCRYPTED."""
    enc_pdf = _create_encrypted_pdf(tmp_path / "statement_q4.pdf")
    enc_docx = _create_ole2_encrypted_office(tmp_path / "protected.docx")
    enc_xlsx = _create_ole2_encrypted_office(tmp_path / "protected.xlsx")
    enc_pptx = _create_ole2_encrypted_office(tmp_path / "protected.pptx")
    enc_odt = _create_encrypted_odt(tmp_path / "protected.odt")

    for file_path in (enc_pdf, enc_docx, enc_xlsx, enc_pptx, enc_odt):
        res = extract_file_text(file_path)
        assert res.status == ExtractionStatus.ENCRYPTED, file_path
        assert str(res) == "[STATUS:ENCRYPTED]"

        preview_text, preview_source = _read_preview_text_offline(file_path)
        assert preview_text == "[STATUS:ENCRYPTED]"
        assert preview_source == "status"

    with pytest.raises(pypdf.errors.FileNotDecryptedError):
        PdfExtractor().preview_pdf_density(enc_pdf, density_threshold=50)


def test_inspector_and_cli_plan_format_surface_encrypted_status():
    """File inspector and CLI plan formatter render ENCRYPTED extraction status."""
    inspector_lines = format_file_inspector_lines(
        key="statement_q4.pdf",
        path_display="statement_q4.pdf",
        folder="Miscellaneous",
        locked="No",
        rating="Unrated",
        info={
            "__type__": "file",
            "routed_by": "fallback",
            "extraction_status": "ENCRYPTED",
        },
    )
    joined = "\n".join(inspector_lines)
    assert "Extraction Status" in joined
    assert "ENCRYPTED" in joined

    plan = {
        "Miscellaneous": {
            "statement_q4.pdf": {
                "__type__": "file",
                "routed_by": "fallback",
                "match": "none",
                "extraction_status": "ENCRYPTED",
            }
        }
    }
    tree_lines, file_count, folder_count = format_plan_tree(plan)
    assert file_count == 1
    assert folder_count == 1
    assert any(
        "statement_q4.pdf" in line and "[EXTRACTION: ENCRYPTED]" in line
        for line in tree_lines
    )


# ---------------------------------------------------------------------------
# Requirement 2: Bounded plain-text extraction & truncation notices
# ---------------------------------------------------------------------------


def test_txt_extractor_enforces_character_and_row_budgets(tmp_path, caplog):
    """TxtExtractor stops at configured budgets and surfaces truncation notices."""
    long_line_txt = tmp_path / "huge_single_line.txt"
    long_line_txt.write_text("A" * 5000, encoding="utf-8")

    settings_chars = Settings(TABULAR_MAX_ROWS=1000, TABULAR_MAX_CHARACTERS=120)
    extractor = TxtExtractor()
    extracted = extractor.extract(str(long_line_txt), settings=settings_chars)
    assert len(extracted) <= 120
    assert extractor.truncated is True
    assert extractor.truncation_reason == "MAX_CHARACTERS_EXCEEDED"

    with caplog.at_level("WARNING"):
        res = extract_file_text(str(long_line_txt), settings=settings_chars)
    assert res.status == ExtractionStatus.SUCCESS
    assert res.truncated is True
    assert res.truncation_reason == "MAX_CHARACTERS_EXCEEDED"
    assert len(res.text) <= 120
    assert any("MAX_CHARACTERS_EXCEEDED" in rec.message for rec in caplog.records)

    preview_txt, _src = _read_preview_text_offline(
        str(long_line_txt), settings=settings_chars
    )
    assert "[Truncated: MAX_CHARACTERS_EXCEEDED]" in preview_txt

    many_rows_txt = tmp_path / "many_rows.txt"
    many_rows_txt.write_text("\n".join(f"row-{i}" for i in range(50)), encoding="utf-8")
    settings_rows = Settings(TABULAR_MAX_ROWS=5, TABULAR_MAX_CHARACTERS=50000)
    res_rows = extract_file_text(str(many_rows_txt), settings=settings_rows)
    assert res_rows.truncated is True
    assert res_rows.truncation_reason == "MAX_ROWS_EXCEEDED"


# ---------------------------------------------------------------------------
# Requirement 3: Missing Whisper CLI on Linux sandbox avoids exit code 127
# ---------------------------------------------------------------------------


def test_audio_extractor_missing_whisper_reports_missing_cli_not_127(
    tmp_path, monkeypatch
):
    """Missing whisper binary raises FileNotFoundError before unshare/sh exit 127."""
    with pytest.raises(FileNotFoundError):
        _ensure_sandbox_executable(["definitely_nonexistent_whisper_bin_xyz"])

    wav_file = tmp_path / "note.wav"
    wav_file.write_bytes(b"")  # 0-byte dummy WAV passes is_compliant_wav

    whisper_dir = tmp_path / "whisper_weights"
    whisper_dir.mkdir()
    (whisper_dir / "base.pt").write_bytes(b"weights")
    monkeypatch.setenv("WHISPER_MODEL_DIR", str(whisper_dir))

    settings = SimpleNamespace(
        AI_CONSENT_GRANTED=True,
        WHISPER_CMD="definitely_nonexistent_whisper_bin_xyz",
        AUDIO_GPU_ENABLED=False,
    )
    extractor = AudioExtractor()
    res = extractor.extract(str(wav_file), settings=settings)
    assert "not found" in res
    assert "uv tool install 'smart-autosorter[ml]'" in res
    assert "code 127" not in res

    # Defense-in-depth: even if a subprocess exits 127, map to missing CLI message
    mock_proc = MagicMock()
    mock_proc.stdout.readline.side_effect = [""]
    mock_proc.returncode = 127
    mock_proc.wait.return_value = 127
    with patch("app.core.env_helper.spawn_background_process", return_value=mock_proc):
        res_127 = extractor.extract(str(wav_file), settings=settings)
    assert "not found" in res_127
    assert "code 127" not in res_127

    # macOS darwin branch must also raise FileNotFoundError before sandbox-exec exits 71
    from app.core import env_helper

    with (
        patch.object(env_helper.sys, "platform", "darwin"),
        patch.object(env_helper, "SANDBOX_SUPPORTED", True),
        pytest.raises(FileNotFoundError),
    ):
        env_helper._prepare_background_process(
            ["definitely_nonexistent_whisper_bin_xyz", "-f", str(wav_file)],
            sandbox=True,
            kwargs={},
        )


# ---------------------------------------------------------------------------
# Requirement 4: EasyOCR and Whisper readiness in registry, CLI, and modal
# ---------------------------------------------------------------------------


def test_easyocr_and_whisper_readiness_and_model_cli_status(tmp_path, capsys):
    """Readiness helpers and `model status --json` expose EasyOCR and Whisper states."""
    empty_ocr_dir = tmp_path / "empty_ocr"
    empty_ocr_dir.mkdir()
    with (
        patch(
            "app.core.model_registry.resolve_easyocr_model_dir",
            return_value=str(empty_ocr_dir),
        ),
        patch("importlib.util.find_spec", return_value=None),
    ):
        ocr_state = inspect_easyocr_runtime_state()
    assert ocr_state["ready"] is False
    assert ocr_state["weights_present"] is False
    assert "uv tool install 'smart-autosorter[ml]'" in ocr_state["detail"]

    with patch("shutil.which", return_value=None):
        whisper_state = inspect_whisper_runtime_state()
    assert whisper_state["ready"] is False
    assert whisper_state["status"] == "MISSING_WHISPER_AND_FFMPEG"
    assert "uv tool install 'smart-autosorter[ml]'" in whisper_state["detail"]
    assert "ffmpeg" in whisper_state["detail"].lower()

    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    args = argparse.Namespace(
        model_command="status",
        json=True,
        quiet=False,
        model_dir=str(tmp_path / "onnx_models"),
    )
    with pytest.raises(SystemExit) as exc_info:
        handle_model_command(args, settings)
    assert exc_info.value.code == 0
    payload = json.loads(capsys.readouterr().out)
    assert "easyocr" in payload
    assert "whisper" in payload
    assert "detail" in payload["easyocr"]
    assert "detail" in payload["whisper"]


def test_model_manager_modal_displays_easyocr_and_whisper_status(tmp_path):
    """ModelManagerModal renders EasyOCR and Whisper readiness labels."""

    async def _test():
        settings = AppSettings(filepath=str(tmp_path / "settings.json"))
        settings._settings_model.AI_CONSENT_GRANTED = True
        app = AutoSorterTUI(settings=settings)
        async with app.run_test(size=(100, 35)) as pilot:
            modal = ModelManagerModal(settings=app.settings)
            app.push_screen(modal)
            await pilot.pause()
            await pilot.pause()

            ocr_lbl = str(modal.query_one("#lbl-ocr-status", Label).render())
            whisper_lbl = str(modal.query_one("#lbl-whisper-status", Label).render())
            assert "EasyOCR Status:" in ocr_lbl
            assert "Whisper Audio Status:" in whisper_lbl

    asyncio.run(_test())


# ---------------------------------------------------------------------------
# Requirement 6: Preview modal banners, OCR OFFLINE badges, live text, cancel
# ---------------------------------------------------------------------------


def test_preview_modal_offline_ocr_badges_live_text_and_encrypted_banner(tmp_path):
    """ExtractionPreviewModal shows warning banner, OCR OFFLINE badges, live text, and encrypted state."""

    async def _test():
        hybrid_pdf = _create_hybrid_pdf(tmp_path / "q4_vendor_summary.pdf")
        enc_pdf = _create_encrypted_pdf(tmp_path / "statement_q4.pdf")
        note_txt = tmp_path / "notes.txt"
        note_txt.write_text("Plain document body.", encoding="utf-8")

        settings = AppSettings(filepath=str(tmp_path / "settings.json"))
        settings._settings_model.AI_CONSENT_GRANTED = True
        settings.PDF_TEXT_DENSITY_THRESHOLD = 50

        app = AutoSorterTUI(settings=settings)
        offline_ocr = {
            "ready": False,
            "status": "WEIGHTS_MISSING",
            "package_available": True,
            "weights_present": False,
            "weight_files": [],
            "model_dir": str(tmp_path / ".EasyOCR/model"),
            "display_dir": "~/.EasyOCR/model",
            "languages": ["en"],
            "detail": "EasyOCR weights not found in ~/.EasyOCR/model.",
        }

        with patch(
            "app.core.model_registry.inspect_easyocr_runtime_state",
            return_value=offline_ocr,
        ):
            async with app.run_test(size=(100, 35)) as pilot:
                # 1. Hybrid PDF with offline EasyOCR
                modal = ExtractionPreviewModal(hybrid_pdf, app.settings)
                app.push_screen(modal)
                await pilot.pause()
                await pilot.pause()

                banner = modal.query_one("#preview-diagnostic-banner", Static)
                assert not banner.has_class("hidden")
                banner_txt = str(banner.render())
                assert "EasyOCR weights not found" in banner_txt
                assert "[Ctrl+G] Model Manager" in banner_txt

                # At threshold 50: Page 1 (66 chars) is STANDARD, Page 2 is STANDARD
                text_widget = modal.query_one("#preview-extracted-text", Static)
                initial_text = str(text_widget.render())
                assert "[Page 1 - Standard embedded text]" in initial_text

                # Raise slider to 200 -> Page 1 switches to OCR OFFLINE and live text updates!
                slider = modal.query_one("#preview-slider-threshold", DensitySlider)
                slider.value = 200
                await pilot.pause()
                await pilot.pause()

                table = modal.query_one("#preview-table", DataTable)
                row0 = table.get_row_at(0)
                assert "OCR OFFLINE" in str(row0[3])
                updated_text = str(text_widget.render())
                assert "OCR skipped because EasyOCR weights are offline" in updated_text
                summary = str(modal.query_one("#preview-summary-label", Label).render())
                assert "OCR Offline: 1" in summary

                await pilot.press("escape")
                await pilot.pause()

                # 2. Encrypted PDF -> ENCRYPTED banner & text
                enc_modal = ExtractionPreviewModal(enc_pdf, app.settings)
                app.push_screen(enc_modal)
                await pilot.pause()
                await pilot.pause()

                enc_banner = str(
                    enc_modal.query_one("#preview-diagnostic-banner", Static).render()
                )
                enc_body = str(
                    enc_modal.query_one("#preview-extracted-text", Static).render()
                )
                assert "ENCRYPTED" in enc_banner
                assert "ENCRYPTED" in enc_body

                await pilot.press("escape")
                await pilot.pause()

                # 3. Non-PDF cancel announcement
                txt_modal = ExtractionPreviewModal(str(note_txt), app.settings)
                announcements: list[str] = []

                def _record_announcement(
                    msg: str,
                    priority: str = "polite",
                    help_url: str | None = None,
                ) -> str:
                    del priority, help_url
                    announcements.append(msg)
                    return msg

                with patch.object(
                    txt_modal, "announce", side_effect=_record_announcement
                ):
                    app.push_screen(txt_modal)
                    await pilot.pause()
                    await pilot.click("#btn-preview-cancel")
                    await pilot.pause()
                assert any(
                    "Closed document extraction preview." in m for m in announcements
                )
                assert not any("Cancelled PDF" in m for m in announcements)

    asyncio.run(_test())


# ---------------------------------------------------------------------------
# Requirement 7: Composite cache keys & Save & Apply workspace rescan
# ---------------------------------------------------------------------------


def test_composite_cache_key_invalidates_stale_pdf_cache(tmp_path):
    """Changing PDF_TEXT_DENSITY_THRESHOLD or OCR readiness forces PDF re-extraction."""
    pdf_path = _create_hybrid_pdf(tmp_path / "cached.pdf")

    k_txt = compute_extraction_cache_key("abc123", ".txt", Settings())
    assert k_txt == "abc123"

    s_50 = Settings(PDF_TEXT_DENSITY_THRESHOLD=50)
    s_200 = Settings(PDF_TEXT_DENSITY_THRESHOLD=200)
    k_50_off = compute_extraction_cache_key("abc123", ".pdf", s_50, ocr_ready=False)
    k_200_off = compute_extraction_cache_key("abc123", ".pdf", s_200, ocr_ready=False)
    k_50_on = compute_extraction_cache_key("abc123", ".pdf", s_50, ocr_ready=True)
    assert k_50_off != k_200_off
    assert k_50_off != k_50_on

    # In-memory DB stub verifying process_item_worker re-extracts when threshold changes
    stored: dict[tuple[str, str], dict[str, str]] = {}

    class StubDB:
        def get_document(self, base_dir: str, rel_path: str):
            return stored.get((base_dir, rel_path))

        def upsert_document(
            self, base_dir: str, rel_path: str, file_hash: str, extracted_text: str
        ):
            stored[(base_dir, rel_path)] = {
                "file_hash": file_hash,
                "extracted_text": extracted_text,
            }

    db = StubDB()
    extract_calls = 0

    def _fake_extract(file_path, settings=None, progress_callback=None):
        nonlocal extract_calls
        extract_calls += 1
        thresh = getattr(settings, "PDF_TEXT_DENSITY_THRESHOLD", 50)
        return f"extracted-at-threshold-{thresh}"

    with patch("app.core.extractor.extract_file_text", side_effect=_fake_extract):
        _, txt1, hash1 = process_item_worker(
            str(tmp_path), "cached.pdf", lambda *a, **k: None, db, settings=s_50
        )
        assert extract_calls == 1
        assert txt1 == "extracted-at-threshold-50"

        # Same threshold -> cache hit (no new extraction)
        _, txt2, hash2 = process_item_worker(
            str(tmp_path), "cached.pdf", lambda *a, **k: None, db, settings=s_50
        )
        assert extract_calls == 1
        assert txt2 == txt1
        assert hash2 == hash1

        # Raised threshold -> composite key mismatch -> re-extracts!
        _, txt3, hash3 = process_item_worker(
            str(tmp_path), "cached.pdf", lambda *a, **k: None, db, settings=s_200
        )
        assert extract_calls == 2
        assert txt3 == "extracted-at-threshold-200"
        assert hash3 != hash1


def test_save_and_apply_in_preview_modal_triggers_workspace_rescan(tmp_path):
    """Clicking Save & Apply in ExtractionPreviewModal triggers action_scan_directory."""

    async def _test():
        ws = tmp_path / "ws"
        ws.mkdir()
        _create_hybrid_pdf(ws / "q4_vendor_summary.pdf")

        settings = AppSettings(filepath=str(tmp_path / "settings.json"))
        settings._settings_model.AI_CONSENT_GRANTED = True
        settings.PDF_TEXT_DENSITY_THRESHOLD = 50

        app = AutoSorterTUI(settings=settings, base_dir=str(ws))
        rescan_calls: list[int] = []
        app.action_scan_directory = lambda: rescan_calls.append(  # type: ignore[method-assign]
            app.settings.PDF_TEXT_DENSITY_THRESHOLD
        )

        async with app.run_test(size=(100, 35)) as pilot:
            app.plan = {
                "Finance": {
                    "q4_vendor_summary.pdf": {
                        "__type__": "file",
                        "source_root": str(ws),
                        "relative_source": "q4_vendor_summary.pdf",
                        "routed_by": "clustering",
                    }
                }
            }
            app.rebuild_tree(run_validation=False)
            await pilot.pause()

            await pilot.press("ctrl+x")
            await pilot.pause()
            await pilot.pause()
            assert isinstance(app.screen, ExtractionPreviewModal)

            inp = app.screen.query_one("#preview-input-threshold", Input)
            inp.value = "200"
            await pilot.pause()
            await pilot.click("#btn-preview-save")
            await pilot.pause()
            await pilot.pause()

            assert app.settings.PDF_TEXT_DENSITY_THRESHOLD == 200
            assert rescan_calls == [200]

    asyncio.run(_test())
