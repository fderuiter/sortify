"""Unit tests for cooperative extraction deadlines, subprocess termination, and cancellation."""

import io
import os
import subprocess
import sys
import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from PIL import Image
from pydantic import ValidationError
from reportlab.pdfgen import canvas

from app.config import AppSettings, Settings
from app.core.extractor import (
    ExtractionStatus,
    build_corpus_generator,
    extract_file_text,
)
from app.core.extractor_strategies import (
    AudioExtractor,
    ImageExtractor,
    PdfExtractor,
    extract_text_from_image,
)
from app.core.shared_registry import AudioConcurrencyGuard


def _setup_whisper_weights(tmp_path, monkeypatch) -> None:
    whisper_dir = tmp_path / "whisper_weights"
    whisper_dir.mkdir(exist_ok=True)
    (whisper_dir / "base.pt").write_bytes(b"weights")
    monkeypatch.setenv("WHISPER_MODEL_DIR", str(whisper_dir))


def test_audio_timeout_setting_default_and_validation(tmp_path):
    """AUDIO_TIMEOUT has a positive integer default and rejects non-positive values."""
    default_settings = Settings()
    assert isinstance(default_settings.AUDIO_TIMEOUT, int)
    assert default_settings.AUDIO_TIMEOUT > 0

    with pytest.raises(ValidationError):
        Settings(AUDIO_TIMEOUT=0)
    with pytest.raises(ValidationError):
        Settings(AUDIO_TIMEOUT=-10)

    valid = Settings(AUDIO_TIMEOUT=45, VISUAL_TIMEOUT=15)
    assert valid.AUDIO_TIMEOUT == 45
    assert valid.VISUAL_TIMEOUT == 15

    app_settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    assert app_settings.AUDIO_TIMEOUT == default_settings.AUDIO_TIMEOUT
    app_settings.AUDIO_TIMEOUT = 60
    assert app_settings.AUDIO_TIMEOUT == 60


def test_ffmpeg_timeout_terminates_process_and_cleans_temp_wav(tmp_path, monkeypatch):
    """A hung ffmpeg transcode is terminated/killed on timeout, cleans up temp WAV, and returns [STATUS:TIMEOUT]."""
    _setup_whisper_weights(tmp_path, monkeypatch)
    mp3_file = tmp_path / "hung.mp3"
    mp3_file.write_bytes(b"fake mp3 bytes")

    captured_temp_paths: list[str] = []
    mock_proc = MagicMock()
    mock_proc.communicate.side_effect = subprocess.TimeoutExpired(
        cmd=["ffmpeg"], timeout=0.05
    )
    mock_proc.wait.side_effect = [
        subprocess.TimeoutExpired(cmd=["ffmpeg"], timeout=0.1),
        0,
    ]

    def fake_spawn(cmd, **kwargs):
        captured_temp_paths.append(cmd[-1])
        return mock_proc

    extractor = AudioExtractor()
    settings = SimpleNamespace(AI_CONSENT_GRANTED=True, AUDIO_TIMEOUT=0.15)
    guard = AudioConcurrencyGuard.get_instance(limit=2)

    with (
        patch("shutil.which", return_value="/usr/bin/ffmpeg"),
        patch("app.core.env_helper.spawn_background_process", side_effect=fake_spawn),
    ):
        result = extractor.extract(str(mp3_file), settings=settings)

    assert result == "[STATUS:TIMEOUT]"
    mock_proc.terminate.assert_called_once()
    mock_proc.kill.assert_called_once()
    assert len(captured_temp_paths) == 1
    assert not os.path.exists(captured_temp_paths[0])
    assert guard.active_count == 0


def test_ffmpeg_cancellation_terminates_process_and_cleans_temp_wav(
    tmp_path, monkeypatch
):
    """Cancelling during ffmpeg transcode terminates ffmpeg, cleans temp WAV, and returns [STATUS:CANCELLED]."""
    _setup_whisper_weights(tmp_path, monkeypatch)
    mp3_file = tmp_path / "cancel.mp3"
    mp3_file.write_bytes(b"fake mp3 bytes")

    captured_temp_paths: list[str] = []
    cancel_flag = False
    mock_proc = MagicMock()

    def slow_communicate(timeout=None):
        nonlocal cancel_flag
        cancel_flag = True
        raise subprocess.TimeoutExpired(cmd=["ffmpeg"], timeout=timeout or 0.05)

    mock_proc.communicate.side_effect = slow_communicate
    mock_proc.wait.return_value = 0

    def fake_spawn(cmd, **kwargs):
        captured_temp_paths.append(cmd[-1])
        return mock_proc

    extractor = AudioExtractor()
    settings = SimpleNamespace(AI_CONSENT_GRANTED=True, AUDIO_TIMEOUT=30)

    with (
        patch("shutil.which", return_value="/usr/bin/ffmpeg"),
        patch("app.core.env_helper.spawn_background_process", side_effect=fake_spawn),
    ):
        result = extractor.extract(
            str(mp3_file), settings=settings, cancel_check=lambda: cancel_flag
        )

    assert result == "[STATUS:CANCELLED]"
    mock_proc.terminate.assert_called_once()
    assert len(captured_temp_paths) == 1
    assert not os.path.exists(captured_temp_paths[0])


def test_whisper_timeout_terminates_subprocess_and_releases_guard(
    tmp_path, monkeypatch
):
    """A hung Whisper subprocess terminates on AUDIO_TIMEOUT, releases AudioConcurrencyGuard, and returns [STATUS:TIMEOUT]."""
    _setup_whisper_weights(tmp_path, monkeypatch)
    dummy_wav = tmp_path / "hung.wav"
    dummy_wav.touch()

    hung_script = tmp_path / "hung_whisper.py"
    hung_script.write_text(
        "import time\n"
        "print('[00:00.000 --> 00:01.000] Partial line', flush=True)\n"
        "time.sleep(30)\n",
        encoding="utf-8",
    )

    from app.core.env_helper import spawn_background_process as real_spawn

    spawned_procs: list[subprocess.Popen] = []

    def unsandboxed_spawn(cmd, *args, **kwargs):
        kwargs["sandbox"] = False
        proc = real_spawn(cmd, *args, **kwargs)
        spawned_procs.append(proc)
        return proc

    guard = AudioConcurrencyGuard.get_instance(limit=1)
    assert guard.active_count == 0

    extractor = AudioExtractor()
    settings = SimpleNamespace(
        AI_CONSENT_GRANTED=True,
        AUDIO_TIMEOUT=0.25,
        AUDIO_MAX_WORKERS=1,
        WHISPER_CMD=[sys.executable, "-u", str(hung_script)],
    )

    start = time.monotonic()
    with patch(
        "app.core.env_helper.spawn_background_process", side_effect=unsandboxed_spawn
    ):
        result = extractor.extract(str(dummy_wav), settings=settings)
    elapsed = time.monotonic() - start

    assert result == "[STATUS:TIMEOUT]"
    assert elapsed < 5.0
    assert guard.active_count == 0
    assert len(spawned_procs) == 1
    assert spawned_procs[0].poll() is not None


def test_whisper_wait_timeout_terminates_subprocess_and_releases_guard(
    tmp_path, monkeypatch
):
    """A Whisper process that closes stdout but stalls in wait() is terminated on deadline."""
    _setup_whisper_weights(tmp_path, monkeypatch)
    dummy_wav = tmp_path / "hung_wait.wav"
    dummy_wav.touch()

    mock_proc = MagicMock()
    mock_proc.stdout.readline.side_effect = [""]
    mock_proc.wait.side_effect = subprocess.TimeoutExpired(
        cmd=["whisper"], timeout=0.05
    )

    guard = AudioConcurrencyGuard.get_instance(limit=1)
    extractor = AudioExtractor()
    settings = SimpleNamespace(
        AI_CONSENT_GRANTED=True, AUDIO_TIMEOUT=0.15, AUDIO_MAX_WORKERS=1
    )

    with patch("app.core.env_helper.spawn_background_process", return_value=mock_proc):
        result = extractor.extract(str(dummy_wav), settings=settings)

    assert result == "[STATUS:TIMEOUT]"
    mock_proc.terminate.assert_called_once()
    mock_proc.kill.assert_called_once()
    assert guard.active_count == 0


def _create_multipage_scanned_pdf(pdf_path, num_pages: int = 4) -> None:
    buf = io.BytesIO()
    c = canvas.Canvas(buf)
    for idx in range(num_pages):
        c.drawString(50, 750, f"P{idx + 1}")
        c.showPage()
    c.save()
    pdf_path.write_bytes(buf.getvalue())


def test_multipage_pdf_ocr_stops_between_pages_on_deadline(tmp_path):
    """Multi-page scanned PDF stops between pages when VISUAL_TIMEOUT deadline expires."""
    pdf_path = tmp_path / "scanned_multipage.pdf"
    _create_multipage_scanned_pdf(pdf_path, num_pages=4)

    extractor = PdfExtractor()
    settings = Settings(
        PDF_TEXT_DENSITY_THRESHOLD=50,
        AI_CONSENT_GRANTED=True,
        VISUAL_TIMEOUT=30,
    )

    pages_ocr_called = 0
    rendered = Image.new("RGB", (100, 100), color="white")
    deadline = time.monotonic() + 0.15

    def slow_ocr(*args, **kwargs):
        nonlocal pages_ocr_called
        pages_ocr_called += 1
        time.sleep(0.2)
        return f"OCR page {pages_ocr_called}"

    with (
        patch.object(extractor, "_rasterize_page_to_pil", return_value=rendered),
        patch(
            "app.core.extractor_strategies.extract_text_from_image",
            side_effect=slow_ocr,
        ),
    ):
        result = extractor.extract(str(pdf_path), settings=settings, deadline=deadline)

    assert result == "[STATUS:TIMEOUT]"
    assert pages_ocr_called == 1


def test_multipage_pdf_ocr_stops_between_pages_on_cancel(tmp_path):
    """Multi-page scanned PDF stops between pages when cancel_check triggers."""
    pdf_path = tmp_path / "scanned_cancel.pdf"
    _create_multipage_scanned_pdf(pdf_path, num_pages=4)

    extractor = PdfExtractor()
    settings = Settings(
        PDF_TEXT_DENSITY_THRESHOLD=50,
        AI_CONSENT_GRANTED=True,
        VISUAL_TIMEOUT=30,
    )

    pages_ocr_called = 0
    cancelled = False
    rendered = Image.new("RGB", (100, 100), color="white")

    def ocr_then_cancel(*args, **kwargs):
        nonlocal pages_ocr_called, cancelled
        pages_ocr_called += 1
        cancelled = True
        return f"OCR page {pages_ocr_called}"

    with (
        patch.object(extractor, "_rasterize_page_to_pil", return_value=rendered),
        patch(
            "app.core.extractor_strategies.extract_text_from_image",
            side_effect=ocr_then_cancel,
        ),
    ):
        result = extractor.extract(
            str(pdf_path), settings=settings, cancel_check=lambda: cancelled
        )

    assert result == "[STATUS:CANCELLED]"
    assert pages_ocr_called == 1


def test_image_extractor_and_extract_text_from_image_respect_deadline_and_cancel(
    tmp_path,
):
    """ImageExtractor and extract_text_from_image abort before model init and before readtext."""
    img_path = tmp_path / "sample.png"
    Image.new("RGB", (64, 64), color="white").save(img_path)

    settings = Settings(AI_CONSENT_GRANTED=True, VISUAL_TIMEOUT=30)
    extractor = ImageExtractor()

    with patch("app.core.extractor_strategies.get_ocr_reader") as mock_get_reader:
        assert (
            extractor.extract(
                str(img_path), settings=settings, deadline=time.monotonic() - 1.0
            )
            == "[STATUS:TIMEOUT]"
        )
        assert (
            extractor.extract(
                str(img_path), settings=settings, cancel_check=lambda: True
            )
            == "[STATUS:CANCELLED]"
        )
        mock_get_reader.assert_not_called()

    # Cancel right after model init, before reader.readtext
    cancelled_after_init = False
    mock_reader = MagicMock()

    def init_then_cancel(settings=None):
        nonlocal cancelled_after_init
        cancelled_after_init = True
        return mock_reader

    with patch(
        "app.core.extractor_strategies.get_ocr_reader", side_effect=init_then_cancel
    ):
        res = extract_text_from_image(
            Image.new("RGB", (64, 64), color="white"),
            settings=settings,
            cancel_check=lambda: cancelled_after_init,
        )

    assert res == "[STATUS:CANCELLED]"
    mock_reader.readtext.assert_not_called()


def test_extract_file_text_backward_compatible_with_legacy_extractor_double(tmp_path):
    """extract_file_text works with custom extractor doubles that omit cancel_check and deadline."""
    doc_path = tmp_path / "custom.txt"
    doc_path.write_text("hello", encoding="utf-8")

    class LegacyDouble:
        def extract(self, file_path: str) -> str:
            return f"legacy:{os.path.basename(file_path)}"

    with patch(
        "app.core.extractor.registry.get_extractor", return_value=LegacyDouble()
    ):
        result = extract_file_text(
            str(doc_path),
            cancel_check=lambda: False,
            deadline=time.monotonic() + 10.0,
        )

    assert result.status == ExtractionStatus.SUCCESS
    assert result.text == "legacy:custom.txt"


def test_sequential_build_corpus_generator_enforces_timeout_and_signals_cancel(caplog):
    """Sequential mode enforces per-item timeouts, signals cancel_check, and continues the batch."""
    settings = SimpleNamespace(VISUAL_TIMEOUT=0.2, AUDIO_TIMEOUT=0.2)
    mock_db = MagicMock()
    mock_db.get_document.return_value = None

    slow_cancelled = threading.Event()
    slow_exited = threading.Event()

    def fake_worker(
        base_dir,
        item,
        progress_callback,
        db,
        settings=None,
        precomputed_hash=None,
        ocr_ready=None,
        cancel_check=None,
        deadline=None,
    ):
        if item == "a_slow.png":
            # Wait until cancel_check signals or fail-safe expires
            end = time.monotonic() + 3.0
            while time.monotonic() < end:
                if cancel_check and cancel_check():
                    slow_cancelled.set()
                    break
                time.sleep(0.02)
            slow_exited.set()
            return item, "[STATUS:CANCELLED]", ""
        return item, "Fast sequential content", "fast_hash"

    with patch("app.core.extractor.process_item_worker", side_effect=fake_worker):
        chunks = list(
            build_corpus_generator(
                base_dir="/base",
                items_to_sort=["a_slow.png", "b_fast.png"],
                progress_callback=MagicMock(),
                max_workers=2,
                db=mock_db,
                chunk_size=10,
                sequential=True,
                settings=settings,
            )
        )

    assert len(chunks) == 1
    chunk = chunks[0]
    assert chunk["a_slow.png"]["text"] == "[STATUS:TIMEOUT]"
    assert chunk["b_fast.png"]["text"] == "b_fast.png Fast sequential content"
    assert slow_cancelled.wait(timeout=2.0)
    assert slow_exited.wait(timeout=2.0)


def test_pooled_build_corpus_generator_signals_per_item_cancel_on_timeout():
    """Pooled mode signals the per-item cancel event when future.result(timeout=...) raises TimeoutError."""
    settings = SimpleNamespace(VISUAL_TIMEOUT=0.2, AUDIO_TIMEOUT=0.2)
    mock_db = MagicMock()
    mock_db.get_document.return_value = None

    slow_cancelled = threading.Event()
    slow_exited = threading.Event()
    received_deadlines: dict[str, float | None] = {}

    def fake_worker(
        base_dir,
        item,
        progress_callback,
        db,
        settings=None,
        precomputed_hash=None,
        ocr_ready=None,
        cancel_check=None,
        deadline=None,
    ):
        received_deadlines[item] = deadline
        if item == "a_slow.mp3":
            end = time.monotonic() + 3.0
            while time.monotonic() < end:
                if cancel_check and cancel_check():
                    slow_cancelled.set()
                    break
                time.sleep(0.02)
            slow_exited.set()
            return item, "[STATUS:CANCELLED]", ""
        return item, "Fast pooled content", "fast_hash"

    with patch("app.core.extractor.process_item_worker", side_effect=fake_worker):
        chunks = list(
            build_corpus_generator(
                base_dir="/base",
                items_to_sort=["a_slow.mp3", "b_fast.txt"],
                progress_callback=MagicMock(),
                max_workers=2,
                db=mock_db,
                chunk_size=10,
                sequential=False,
                settings=settings,
            )
        )

    assert len(chunks) == 1
    chunk = chunks[0]
    assert chunk["a_slow.mp3"]["text"] == "[STATUS:TIMEOUT]"
    assert chunk["b_fast.txt"]["text"] == "b_fast.txt Fast pooled content"
    assert received_deadlines["a_slow.mp3"] is not None
    assert received_deadlines["b_fast.txt"] is not None
    assert slow_cancelled.wait(timeout=2.0)
    assert slow_exited.wait(timeout=2.0)
