from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from app.core.extractor import extract_file_text
from app.core.extractor_strategies import get_ocr_reader

_CONSENTED_SETTINGS = SimpleNamespace(AI_CONSENT_GRANTED=True)


@pytest.fixture(autouse=True)
def reset_ocr_reader():
    from app.core.model_registry import SharedModelRegistry

    registry = SharedModelRegistry.get_instance()
    registry.bind_settings(_CONSENTED_SETTINGS)
    registry.unload_model("easyocr")
    yield
    registry.unload_model("easyocr")
    registry.clear_cached_settings()


def test_extract_image_success(mocker):

    mock_image = MagicMock()
    mock_PIL = MagicMock()
    mock_PIL.Image.open.return_value = mock_image
    mocker.patch.dict("sys.modules", {"PIL": mock_PIL})

    mock_numpy = MagicMock()
    mock_numpy.array.return_value = "np_image"
    mocker.patch.dict("sys.modules", {"numpy": mock_numpy})

    mock_reader = MagicMock()
    mock_reader.readtext.return_value = [
        ([[0, 0], [10, 0], [10, 10], [0, 10]], "a screenshot of a dashboard", 0.99)
    ]
    mocker.patch(
        "app.core.extractor_strategies.get_ocr_reader", return_value=mock_reader
    )

    text = extract_file_text("dashboard.png", settings=_CONSENTED_SETTINGS)
    assert text == "a screenshot of a dashboard"
    mock_PIL.Image.open.assert_called_once_with("dashboard.png")
    mock_image.load.assert_called_once()
    mock_reader.readtext.assert_called_once_with("np_image")


def test_extract_image_corrupt(mocker):

    mock_PIL = MagicMock()
    mock_PIL.Image.open.side_effect = Exception("Corrupt image")
    mocker.patch.dict("sys.modules", {"PIL": mock_PIL})

    text = extract_file_text("corrupt.jpg", settings=_CONSENTED_SETTINGS)
    assert text == "[STATUS:ERROR: Corrupt Image File]"


def test_extract_image_model_offline(mocker):

    mock_image = MagicMock()
    mock_PIL = MagicMock()
    mock_PIL.Image.open.return_value = mock_image
    mocker.patch.dict("sys.modules", {"PIL": mock_PIL})

    mocker.patch("app.core.extractor_strategies.get_ocr_reader", return_value=None)

    text = extract_file_text("offline.jpeg", settings=_CONSENTED_SETTINGS)
    assert text == "[STATUS:ERROR: Vision Model Offline]"


def test_extract_pdf_visual_fallback(mocker):

    mocker.patch("builtins.open", mocker.mock_open())

    mock_pdf = mocker.patch("app.core.extractor_strategies.pypdf.PdfReader")
    mock_instance = mock_pdf.return_value
    mock_page = MagicMock()
    mock_page.extract_text.return_value = ""  # No digital text

    # Mock page images
    mock_img = MagicMock()
    mock_img.data = b"fake_image_data"
    mock_page.images = [mock_img]

    mock_instance.pages = [mock_page]

    mock_reader = MagicMock()
    mock_reader.readtext.return_value = [
        ([[0, 0], [10, 0], [10, 10], [0, 10]], "scanned contract page", 0.99)
    ]
    mocker.patch(
        "app.core.extractor_strategies.get_ocr_reader", return_value=mock_reader
    )

    mock_PIL = MagicMock()
    mock_PIL.Image.open.return_value = "pil_image"
    mocker.patch.dict("sys.modules", {"PIL": mock_PIL})

    mock_numpy = MagicMock()
    mock_numpy.array.return_value = "np_image"
    mocker.patch.dict("sys.modules", {"numpy": mock_numpy})

    text = extract_file_text("scanned.pdf", settings=_CONSENTED_SETTINGS)
    assert text == "scanned contract page"


def test_get_ocr_reader(mocker):
    from app.core.shared_registry import SharedModelRegistry

    mocker.patch.object(SharedModelRegistry, "get_thread_limit", return_value=2)

    mock_easyocr = MagicMock()
    mock_easyocr_reader = MagicMock(return_value="reader_instance")
    mock_easyocr.Reader = mock_easyocr_reader
    mocker.patch.dict("sys.modules", {"easyocr": mock_easyocr})

    mock_torch = MagicMock()
    mocker.patch.dict("sys.modules", {"torch": mock_torch})

    reader1 = get_ocr_reader()
    reader2 = get_ocr_reader()

    assert reader1 == "reader_instance"
    assert reader2 == "reader_instance"
    import os

    easyocr_path = os.environ.get("EASYOCR_MODULE_PATH")
    if easyocr_path:
        expected_dir = os.path.join(easyocr_path, "model")
    else:
        expected_dir = os.path.expanduser("~/.EasyOCR/model")

    mock_easyocr_reader.assert_called_once_with(
        ["en"],
        gpu=False,
        model_storage_directory=expected_dir,
        download_enabled=False,
    )
    mock_torch.set_num_threads.assert_called_once_with(2)


def test_extract_pdf_native_no_fallback(mocker):
    mocker.patch("builtins.open", mocker.mock_open())
    mock_pdf = mocker.patch("app.core.extractor_strategies.pypdf.PdfReader")
    mock_instance = mock_pdf.return_value
    mock_page = MagicMock()
    mock_page.extract_text.return_value = "This is some standard native PDF text"
    mock_instance.pages = [mock_page]

    mock_get_ocr = mocker.patch("app.core.extractor_strategies.get_ocr_reader")

    text = extract_file_text("native.pdf")
    assert text == "This is some standard native PDF text"
    mock_get_ocr.assert_not_called()


def test_extract_image_skipped_due_to_dimensions(mocker):
    mock_image = MagicMock()
    mock_image.size = (3500, 2000)
    mock_PIL = MagicMock()
    mock_PIL.Image.open.return_value = mock_image
    mocker.patch.dict("sys.modules", {"PIL": mock_PIL})

    mock_reader = MagicMock()
    mock_reader.readtext.return_value = [("box", "Extracted text", 0.9)]
    mocker.patch(
        "app.core.extractor_strategies.get_ocr_reader", return_value=mock_reader
    )

    text = extract_file_text("large_image.png", settings=_CONSENTED_SETTINGS)
    assert str(text) == "Extracted text"
    mock_reader.readtext.assert_called_once()


def test_extract_image_downscaled(mocker):
    mock_image = MagicMock()
    mock_image.size = (1500, 800)
    mock_resized = MagicMock()
    mock_image.resize.return_value = mock_resized
    mock_PIL = MagicMock()
    mock_PIL.Image.open.return_value = mock_image
    mocker.patch.dict("sys.modules", {"PIL": mock_PIL})

    mock_numpy = MagicMock()
    mock_numpy.array.return_value = "np_image"
    mocker.patch.dict("sys.modules", {"numpy": mock_numpy})

    mock_reader = MagicMock()
    mock_reader.readtext.return_value = [
        ([[0, 0], [10, 0], [10, 10], [0, 10]], "downscaled text", 0.99)
    ]
    mocker.patch(
        "app.core.extractor_strategies.get_ocr_reader", return_value=mock_reader
    )

    text = extract_file_text("medium_image.png", settings=_CONSENTED_SETTINGS)
    assert text == "downscaled text"
    mock_image.resize.assert_called_once()
    mock_numpy.array.assert_called_once_with(mock_resized)


def test_reset_ocr_reader_clears_shared_model_registry_cache():
    from app.core.model_registry import SharedModelRegistry

    registry = SharedModelRegistry.get_instance()
    assert "easyocr" not in registry._models
    assert "easyocr_info" not in registry._models
    registry._models["easyocr"] = "cached_reader"
    registry._models["easyocr_info"] = (["en"], False)
    registry.unload_model("easyocr")
    assert "easyocr" not in registry._models
    assert "easyocr_info" not in registry._models
