from smart_autosorter.core.extractor import extract_file_text
from smart_autosorter.core.text_utils import sanitize_text


def test_sanitize_text_html_and_xml():
    """Verify that standard XML/HTML tags are stripped and semantic text is preserved."""
    raw_html = (
        "<div>Hello <b>World</b>! Welcome to <span>text sanitization</span>.</div>"
    )
    assert sanitize_text(raw_html) == "Hello World! Welcome to text sanitization."

    raw_xml = (
        "<note>\n<to>User</to>\n<from>System</from>\n<body>Action items</body>\n</note>"
    )
    assert sanitize_text(raw_xml) == "User\nSystem\nAction items"


def test_sanitize_text_florence_location_tokens():
    """Verify that Florence-2 location tokens like <loc_123> or <loc_1234> are removed."""
    raw = "The object is at <loc_120> <loc_85> <loc_300> <loc_420> on the desk."
    assert sanitize_text(raw) == "The object is at on the desk."

    raw_mixed = "<loc_1>First<loc_22>Second<loc_333>Third<loc_4444>Fourth"
    assert sanitize_text(raw_mixed) == "FirstSecondThirdFourth"


def test_sanitize_text_florence_task_tags():
    """Verify that task-specific Florence-2 tags are completely stripped."""
    raw = "<OD> Bounding boxes of objects: <loc_100> <loc_200>"
    assert sanitize_text(raw) == "Bounding boxes of objects:"

    raw_all = (
        "<CAPTION_TO_PHRASE_GROUNDING> A cat on a <OCR_WITH_REGION_AND_BOX> chair."
    )
    assert sanitize_text(raw_all) == "A cat on a chair."


def test_sanitize_text_coordinate_arrays():
    """Verify that numeric coordinate arrays (including nested or float lists) are stripped."""
    raw_simple = "Receipt totals [100, 200, 300, 400] were analyzed."
    assert sanitize_text(raw_simple) == "Receipt totals were analyzed."

    raw_nested = "Coordinates [[10.5, 20.3], [30.1, 40.2]] correspond to the box."
    assert sanitize_text(raw_nested) == "Coordinates correspond to the box."

    raw_with_brackets = "Some list of indices [1, 2, 3, 4, 5]"
    assert sanitize_text(raw_with_brackets) == "Some list of indices"


def test_sanitize_text_whitespace_normalization():
    """Verify that horizontal whitespaces are collapsed, and vertical whitespaces normalized."""
    raw = "Hello   World!   \t  This is   a   test."
    assert sanitize_text(raw) == "Hello World! This is a test."

    raw_newlines = "Paragraph 1\n\n\nParagraph 2\n\n   \nParagraph 3"
    assert sanitize_text(raw_newlines) == "Paragraph 1\nParagraph 2\nParagraph 3"


def test_sanitize_text_status_strings():
    """Verify that standard status messages starting with [STATUS: and ending with ] are untouched."""
    statuses = [
        "[STATUS:EMPTY]",
        "[STATUS:SKIPPED]",
        "[STATUS:UNSUPPORTED]",
        "[STATUS:FAILED]",
        "[STATUS:ENCRYPTED]",
    ]
    for status in statuses:
        assert sanitize_text(status) == status


def test_extractor_level_sanitization_integration(tmp_path):
    """Verify that extract_file_text sanitizes raw text at ingestion synchronously."""
    test_file = tmp_path / "mixed_markup.txt"
    # Write text containing HTML tags, Florence location tokens, and coordinate arrays
    content = (
        "<div>Invoice Details</div>\n"
        "Region: <loc_150> <loc_200>\n"
        "Bbox: [150, 200, 350, 400]\n"
        "Task: <OD>\n"
        "Status: Active"
    )
    test_file.write_text(content, encoding="utf-8")

    result = extract_file_text(str(test_file))

    # The result should have all markup elements stripped, and whitespaces normalized
    expected = "Invoice Details\nRegion:\nBbox:\nTask:\nStatus: Active"
    assert result == expected


def test_sanitize_text_refined_regex_and_truncated_tags():
    """Verify that standard mathematical inequalities are preserved, coordinate lists are stripped individually, and trailing truncated tags are removed."""
    # 1. Standard mathematical inequalities remain fully intact after sanitization
    inequality_1 = "a < b and c > d"
    assert sanitize_text(inequality_1) == "a < b and c > d"

    inequality_2 = "x < y and y > z"
    assert sanitize_text(inequality_2) == "x < y and y > z"

    inequality_no_spaces = "3<5 and 10>8"
    assert sanitize_text(inequality_no_spaces) == "3<5 and 10>8"

    # 2. Individual bracketed numeric coordinate sequences are cleanly removed, but plain text numbers separating them are preserved
    separated_coords = "Coordinates [100, 200] 5.0 [300, 400] on the screen."
    assert sanitize_text(separated_coords) == "Coordinates 5.0 on the screen."

    nested_separated_coords = "Coordinates [[10.5, 20.3], [30.1, 40.2]] 5.0 [[50.5, 60.3], [70.1, 80.2]] correspond to the boxes."
    assert (
        sanitize_text(nested_separated_coords)
        == "Coordinates 5.0 correspond to the boxes."
    )

    # 3. Incomplete tokens cut off at the end of the ingested text stream are identified and entirely removed
    truncated_1 = "The object is at <loc_120> <loc_85> <loc_30"
    assert sanitize_text(truncated_1) == "The object is at"

    truncated_2 = "The object is at <loc_120> <loc_85> <loc_"
    assert sanitize_text(truncated_2) == "The object is at"

    truncated_3 = "The object is at <loc_120> <loc_85> <"
    assert sanitize_text(truncated_3) == "The object is at"

    truncated_4 = "Incomplete VLM token here: <CAPTION_TO_"
    assert sanitize_text(truncated_4) == "Incomplete VLM token here:"

    truncated_5 = "Some random text with trailing incomplete tag: <OD"
    assert (
        sanitize_text(truncated_5) == "Some random text with trailing incomplete tag:"
    )

    truncated_6 = "Some random text with trailing incomplete html: </div"
    assert (
        sanitize_text(truncated_6) == "Some random text with trailing incomplete html:"
    )

    # 4. Trailing whitespace/newlines are handled properly during truncation removal
    truncated_with_spaces = "The object is at <loc_120> <loc_85> <loc_30   "
    assert sanitize_text(truncated_with_spaces) == "The object is at"

    truncated_with_newlines = "The object is at <loc_120> <loc_85> <loc_30\n\n"
    assert sanitize_text(truncated_with_newlines) == "The object is at"


def test_dense_vector_generation_sanitization():
    """Verify that generate_embedding strips vision prompt tags and coordinate tokens before embedding generation."""
    from smart_autosorter.core.semantic_embeddings import SemanticEmbeddingManager

    class MockDB:
        def get_model_metadata(self, key):
            return None

        def set_model_metadata(self, key, value):
            pass

    manager = SemanticEmbeddingManager(MockDB(), model_path=None)

    raw_text = "<OD> Medical report <loc_150> <loc_200> [100, 200, 300, 400] patient diagnosis blood pressure"
    clean_text = "Medical report patient diagnosis blood pressure"

    vec_raw = manager.generate_embedding(raw_text)
    vec_clean = manager.generate_embedding(clean_text)

    # Embeddings for raw text with prompt markup vs clean text must be identical
    assert vec_raw == vec_clean


def test_folder_keyword_generation_sanitization():
    """Verify that cluster keyword extraction produces titles free of task prompt tags and coordinate tokens."""
    from smart_autosorter.core.analyzer_strategies import RecursiveKMeansStrategy

    strategy = RecursiveKMeansStrategy()
    strategy.stop_words = set()
    strategy.max_features = 3

    docs_with_markup = [
        "<OD> Financial statement quarterly revenue report <loc_10> <loc_20> [10, 20, 30, 40]",
        "<OCR_WITH_REGION_AND_BOX> Financial statement quarterly profit balance <loc_100>",
        "Financial statement quarterly earnings statement <loc_500>",
    ]

    folder_name = strategy._get_cluster_keywords(docs_with_markup)

    # Ensure no vision tags, location tokens or coordinate numbers appear in folder title
    assert "<OD>" not in folder_name
    assert "<OCR" not in folder_name
    assert "loc_" not in folder_name.lower()
    assert "[" not in folder_name and "]" not in folder_name
    assert (
        "Financial" in folder_name
        or "Quarterly" in folder_name
        or "Statement" in folder_name
    )


def test_raw_payload_preservation():
    """Verify that raw extracted payloads retain original visual output markup and coordinate structures intact."""
    from smart_autosorter.core.offline_loader import Florence2VisualProcessor

    raw_florence_output = "Invoice <loc_100> <loc_200> <loc_300> <loc_400>"
    result = Florence2VisualProcessor.parse_and_sanitize(
        raw_florence_output, image_size=(1000, 1000)
    )

    # Raw payload MUST retain original uncleaned output and bounding box structures
    assert result["raw_output"] == raw_florence_output
    assert len(result["coordinates"]) == 1
    assert result["coordinates"][0]["box_2d_relative"] == [0.1, 0.2, 0.3, 0.4]
    # Sanitized text is generated separately in sanitized_text
    assert result["sanitized_text"] == "Invoice"
