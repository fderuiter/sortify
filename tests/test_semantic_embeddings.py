import shutil
import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

import pytest

from app.core.db import Database
from app.core.db_worker import DBWorker
from app.core.semantic_embeddings import SemanticEmbeddingManager

pytestmark = [pytest.mark.slow, pytest.mark.ml]


@pytest.fixture
def temp_dir():
    dir_path = tempfile.mkdtemp()
    yield Path(dir_path)
    from app.core.db_conn import clear_connection_cache

    clear_connection_cache()
    shutil.rmtree(dir_path, ignore_errors=True)


@pytest.fixture
def db_worker():
    worker = DBWorker()
    yield worker
    worker.stop()


@pytest.fixture
def db(temp_dir, db_worker):
    database = Database(temp_dir / "test.db", db_worker)
    yield database
    from app.core.db_conn import clear_connection_cache

    clear_connection_cache()


def test_metadata_recording_on_launch(db):
    """Requirement 1: System records model dimensions and profile info in the metadata store on launch."""
    # Initialize embedding manager
    manager = SemanticEmbeddingManager(db, model_path=None)

    # Verify that dimensions and signature were recorded in model_metadata table
    stored_sig = db.get_model_metadata("active_model_signature")
    stored_dim = db.get_model_metadata("active_model_dimensions")
    stored_ver = db.get_model_metadata("active_model_version")

    assert stored_sig == manager.signature
    assert int(stored_dim) == manager.dimensions
    assert stored_ver == manager.version


def test_decoupled_vector_storage(db):
    """Requirement 2: Vector records are stored in a decoupled relation and do not load during standard decryption queries."""
    # Add a document to standard documents table
    db.upsert_document(
        base_dir="/base",
        filepath="doc1.txt",
        file_hash="hash1",
        extracted_text="Some text content here",
    )

    # Insert a vector for this document
    db.upsert_document_vectors("/base", [("doc1.txt", [0.1, 0.2, 0.3])])

    # Perform a standard decryption query (get_all_documents)
    docs = db.get_all_documents("/base")

    # The standard documents query must not load vector data into active memory
    assert len(docs) == 1
    assert docs[0][0] == "doc1.txt"
    assert docs[0][1] == "Some text content here"
    # Ensure vector field is not present in standard document entities
    assert (
        len(docs[0]) == 4
    )  # (filepath, extracted_text, file_hash, user_verified_target_path)

    # Check that vector is retrieved decoupled / separately
    vector = db.get_document_vector("/base", "doc1.txt")
    assert vector == [0.1, 0.2, 0.3]


def test_swapping_model_triggers_purge_and_reconstruction(db, temp_dir):
    """Requirement 3 & 4: Swapping ONNX model triggers lazy, incremental background recovery without full database purge."""
    manager = SemanticEmbeddingManager(db, model_path=None)

    # Populate vector records
    db.upsert_document(
        base_dir=str(temp_dir),
        filepath="doc1.txt",
        file_hash="hash1",
        extracted_text="First doc",
    )
    db.upsert_document_vectors(
        str(temp_dir), [("doc1.txt", [0.5] * manager.dimensions)]
    )

    # Verify we have vectors stored
    stored_vector = db.get_document_vector(str(temp_dir), "doc1.txt")
    assert stored_vector is not None

    # Now, let's simulate swapping the model by instantiating a manager with different active properties
    # Let's patch get_active_model_properties to return new properties (different signature and dimensions)
    with patch(
        "app.core.semantic_embeddings.get_active_model_properties"
    ) as mock_props:
        mock_props.return_value = ("new_onnx_sig_hash", 128, "2.0.0")

        # Initialize new manager, which triggers verify_active_model on startup
        new_manager = SemanticEmbeddingManager(db, model_path=None)

        # Outdated vector records must NOT be purged immediately on startup,
        # but default reads for the new active model signature must exclude them.
        assert db.get_document_vectors_count() == 1
        assert db.get_document_vector(str(temp_dir), "doc1.txt") is None
        legacy_vector = db.get_document_vector(
            str(temp_dir), "doc1.txt", active_model_signature=manager.signature
        )
        assert legacy_vector == [0.5] * manager.dimensions

        # Verify new active metadata is updated
        assert db.get_model_metadata("active_model_signature") == "new_onnx_sig_hash"
        assert int(db.get_model_metadata("active_model_dimensions")) == 128
        assert db.get_model_metadata("active_model_version") == "2.0.0"

        # Verify that get_documents_missing_vectors returns the outdated document for lazy regeneration
        missing = db.get_documents_missing_vectors(
            str(temp_dir), active_model_signature="new_onnx_sig_hash"
        )
        assert len(missing) == 1
        assert missing[0][0] == "doc1.txt"


def test_background_reconstruction_spawns(db, temp_dir):
    """Requirement 4: Background thread is automatically spawned to reconstruct missing embeddings."""
    manager = SemanticEmbeddingManager(db, model_path=None)

    try:
        # Put a document missing vector
        db.upsert_document(
            base_dir=str(temp_dir),
            filepath="doc1.txt",
            file_hash="hash1",
            extracted_text="Content to vectorise",
        )

        # Ensure no vector is present
        assert db.get_document_vector(str(temp_dir), "doc1.txt") is None

        # Trigger reconstruction
        manager.trigger_reconstruction(str(temp_dir))

        # Verify background task is non-blocking and eventually finishes generating the vector
        timeout = 30.0
        start_time = time.time()
        while time.time() - start_time < timeout:
            v = db.get_document_vector(str(temp_dir), "doc1.txt")
            if v is not None:
                break
            time.sleep(0.1)

        v = db.get_document_vector(str(temp_dir), "doc1.txt")
        assert v is not None
        assert len(v) == manager.dimensions

        # Wait for the background thread to finish completely before ending the test
        while manager.is_reconstruction_active():
            time.sleep(0.1)
    finally:
        manager.stop()


def test_graceful_fallback_during_reconstruction(db, temp_dir):
    """Requirement 5: Document sorting/similarity requests completed during background reconstruction fall back gracefully to text similarity."""
    from app.core.analyzer import IncrementalAnalyzer

    analyzer = IncrementalAnalyzer(
        max_folders=5, stop_words={"the"}, db=db, model_path=None
    )

    try:
        # Set background reconstruction to active
        with patch.object(
            analyzer.embedding_manager, "is_reconstruction_active", return_value=True
        ):
            # We also patch standard TF-IDF similarity calculation to verify it gets called
            from sklearn.feature_extraction.text import TfidfTransformer

            with patch(
                "sklearn.feature_extraction.text.TfidfTransformer.transform",
                side_effect=TfidfTransformer.transform,
                autospec=True,
            ) as mock_tfidf_transform:
                # Prepare some documents
                db.upsert_documents(
                    [
                        (
                            str(temp_dir),
                            "doc1.txt",
                            "hash1",
                            "Historical document content",
                        ),
                        (
                            str(temp_dir),
                            "doc2.txt",
                            "hash2",
                            "New document content to sort",
                        ),
                    ]
                )
                db.set_user_verified_target(str(temp_dir), "hash1", "FolderA")

                # Try generating sorting plan during reconstruction
                plan = analyzer.generate_sorting_plan(str(temp_dir))

                # It must fall back gracefully to text similarity (TF-IDF transformer is called)
                assert mock_tfidf_transform.called
    finally:
        analyzer.close()


def test_memory_throttling_and_low_priority_thread(db, temp_dir):
    """Constraints & Guardrails: Loading document texts for vector updates must be throttled (<= 50 records at once), and run on low priority."""
    manager = SemanticEmbeddingManager(db, model_path=None)

    called_limits = []
    original_get_docs = db.get_documents_missing_vectors

    def spied_get_docs(*args, **kwargs):
        limit = kwargs.get("limit")
        if limit is None and len(args) > 1:
            limit = args[1]
        called_limits.append(limit)
        return original_get_docs(*args, **kwargs)

    db.get_documents_missing_vectors = spied_get_docs
    try:
        # Trigger reconstruction
        manager.trigger_reconstruction(str(temp_dir))

        # Wait for thread to finish
        while manager.is_reconstruction_active():
            time.sleep(0.1)

        # get_documents_missing_vectors must have been called with limit=50 to prevent memory exhaustion
        assert 50 in called_limits
    finally:
        db.get_documents_missing_vectors = original_get_docs
        manager.stop()


def test_real_onnx_inference_pipeline_math(db, temp_dir):
    """Verify that the local ONNX inference pipeline correctly executes tokenization,
    retrieves ONNX sessions with thread limits, performs correct mean pooling with attention mask,
    and returns a mathematically correct L2-normalized vector.
    """
    import sys
    from unittest.mock import MagicMock, patch

    import numpy as np

    # Set up a mock tokenizer
    mock_tokenizer = MagicMock()
    mock_inputs = {
        "input_ids": np.array([[101, 102, 103]], dtype=np.int64),
        "attention_mask": np.array([[1, 1, 0]], dtype=np.int64),
    }
    mock_tokenizer.return_value = mock_inputs

    mock_transformers = MagicMock()
    mock_transformers.AutoTokenizer.from_pretrained.return_value = mock_tokenizer

    # Set up a mock ONNX session
    mock_session = MagicMock()
    # Mock node inputs
    input_node_ids = MagicMock()
    input_node_ids.name = "input_ids"
    input_node_mask = MagicMock()
    input_node_mask.name = "attention_mask"
    mock_session.get_inputs.return_value = [input_node_ids, input_node_mask]

    # Mock output embeddings: token embeddings shape [1, 3, 2]
    # first token: [1.0, 2.0], second token: [3.0, 4.0], third token (masked): [5.0, 6.0]
    token_embeddings = np.array(
        [[[1.0, 2.0], [3.0, 4.0], [5.0, 6.0]]], dtype=np.float32
    )
    mock_session.run.return_value = [token_embeddings]

    # Create dummy model dir with a mock onnx file
    model_dir = temp_dir / "mock_model_dir"
    model_dir.mkdir()
    onnx_file = model_dir / "model.onnx"
    onnx_file.write_text("dummy onnx content")

    # Patch AutoTokenizer via sys.modules and get_onnx_session
    with (
        patch.dict(sys.modules, {"transformers": mock_transformers}),
        patch(
            "app.core.shared_registry.SharedModelRegistry.get_onnx_session",
            return_value=mock_session,
        ) as mock_get_sess,
        patch("app.core.semantic_embeddings.get_active_model_properties") as mock_props,
    ):
        mock_props.return_value = ("mock_sig_hash", 2, "1.0.0")

        # Initialize manager with the local path
        manager = SemanticEmbeddingManager(db, model_path=str(model_dir))

        assert manager.is_model_valid is True
        assert manager.dimensions == 2

        # Generate embedding
        embedding = manager.generate_embedding("Test document text")

        # Verify AutoTokenizer was loaded with local_files_only=True
        mock_transformers.AutoTokenizer.from_pretrained.assert_called_once_with(
            str(model_dir), local_files_only=True
        )

        # Verify get_onnx_session was called on the correct onnx file
        mock_get_sess.assert_called_once_with(str(onnx_file))

        # Check the mathematical result of mean pooling & L2 normalization:
        # Mean Pooled = ([1.0, 2.0]*1 + [3.0, 4.0]*1 + [5.0, 6.0]*0) / 2 = [2.0, 3.0]
        # L2 norm of [2, 3] = sqrt(4 + 9) = sqrt(13)
        # Normalized = [2 / sqrt(13), 3 / sqrt(13)]
        expected_norm = np.linalg.norm([2.0, 3.0])
        expected_vector = [2.0 / expected_norm, 3.0 / expected_norm]

        assert len(embedding) == 2
        np.testing.assert_allclose(embedding, expected_vector, rtol=1e-5)


def test_real_onnx_pipeline_unrelated_and_similar_matching(db, temp_dir):
    """Verify that similar documents receive high similarity scores and unrelated receive low scores
    using actual simulated high-fidelity model vectors.
    """
    import sys
    from unittest.mock import MagicMock, patch

    import numpy as np

    # Set up dummy model path
    model_dir = temp_dir / "mock_model_dir"
    model_dir.mkdir()
    onnx_file = model_dir / "model.onnx"
    onnx_file.write_text("dummy onnx content")

    mock_tokenizer = MagicMock()
    mock_session = MagicMock()

    # Input nodes
    input_node = MagicMock()
    input_node.name = "input_ids"
    mock_session.get_inputs.return_value = [input_node]

    # We will simulate high-fidelity semantic representations
    # text_to_embedding maps mock texts to custom token embeddings
    # Similar texts get similar vectors, unrelated get orthogonal/opposite vectors
    def mock_tokenize_side_effect(text, *args, **kwargs):
        # Return a simple input dictionary
        return {"input_ids": np.array([[101]], dtype=np.int64)}

    mock_tokenizer.side_effect = mock_tokenize_side_effect

    mock_transformers = MagicMock()
    mock_transformers.AutoTokenizer.from_pretrained.return_value = mock_tokenizer

    # Define high-fidelity outputs depending on input texts
    # We will use patch to observe what text was passed or simulate based on simple state
    text_embeddings_db = {
        "contract agreement apple": np.array(
            [[[1.0, 0.0]]], dtype=np.float32
        ),  # apples vector
        "contract agreement fruits": np.array(
            [[[0.9, 0.1]]], dtype=np.float32
        ),  # very close to apples
        "space exploration galaxy": np.array(
            [[[0.0, 1.0]]], dtype=np.float32
        ),  # orthogonal vector
    }

    last_text_called = []

    # Wrapper to capture text passed to generate_embedding
    original_generate = SemanticEmbeddingManager.generate_embedding

    with (
        patch.dict(sys.modules, {"transformers": mock_transformers}),
        patch(
            "app.core.shared_registry.SharedModelRegistry.get_onnx_session",
            return_value=mock_session,
        ),
        patch("app.core.semantic_embeddings.get_active_model_properties") as mock_props,
    ):
        mock_props.return_value = ("mock_sig_hash", 2, "1.0.0")
        manager = SemanticEmbeddingManager(db, model_path=str(model_dir))

        def custom_generate(text):
            # Capture what text was passed, and return the matching simulated semantic embedding
            last_text_called.append(text)
            for k, v in text_embeddings_db.items():
                if text == k:
                    # Mock the run outputs for this text
                    mock_session.run.return_value = [v]
                    break
            return original_generate(manager, text)

        with patch.object(manager, "generate_embedding", side_effect=custom_generate):
            v_apple = manager.generate_embedding("contract agreement apple")
            v_fruits = manager.generate_embedding("contract agreement fruits")
            v_galaxy = manager.generate_embedding("space exploration galaxy")

            # Calculate cosine similarities (since they are L2 normalized, dot product is cosine similarity)
            sim_apple_fruits = np.dot(v_apple, v_fruits)
            sim_apple_galaxy = np.dot(v_apple, v_galaxy)

            # Similar documents receive high similarity scores (should be close to 0.9)
            assert sim_apple_fruits > 0.8
            # Unrelated documents receive low similarity scores (should be close to 0.0)
            assert sim_apple_galaxy < 0.2


def test_real_onnx_pipeline_graceful_fallback(db, temp_dir):
    """Verify that when any part of the real ONNX initialization or inference fails,
    the manager raises ModelValidationError and stops semantic operations instead of silent dummy fallback.
    """
    import sys
    from unittest.mock import patch

    # Set up model path but make tokenizer fail
    model_dir = temp_dir / "faulty_model_dir"
    model_dir.mkdir()
    onnx_file = model_dir / "model.onnx"
    onnx_file.write_text("dummy onnx content")

    with (
        patch.dict(sys.modules, {"transformers": None}),
        patch("app.core.semantic_embeddings.get_active_model_properties") as mock_props,
    ):
        mock_props.return_value = ("faulty_sig_hash", 384, "1.0.0")

        # When model_path is specified, initializing SemanticEmbeddingManager with a faulty setup must raise ModelValidationError
        from app.core.semantic_embeddings import ModelValidationError

        with pytest.raises(ModelValidationError):
            manager = SemanticEmbeddingManager(
                db, model_path=str(model_dir), force_validation=True
            )


def test_vector_field_level_encryption_raw_db(db, temp_dir):
    """Verify that vector data is stored as encrypted string in SQLite, but decrypted by get_document_vector."""
    # Write a vector using the API
    db.upsert_document_vectors("/base", [("doc_test.txt", [0.1, 0.2, 0.3, 0.4])])

    # Direct DB select to verify it is NOT plain text (not parseable as plain JSON)
    from app.core.db_conn import get_db_connection

    conn = get_db_connection(db.db_path)
    with conn:
        cursor = conn.execute(
            "SELECT vector FROM document_vectors WHERE filepath = 'doc_test.txt'"
        )
        row = cursor.fetchone()
        assert row is not None
        raw_val = row[0]
        # It must be a string and not parseable as a plain JSON list directly
        assert isinstance(raw_val, str)
        import json

        with pytest.raises((ValueError, TypeError, json.JSONDecodeError)):
            json.loads(raw_val)

        # Decrypt it using db's crypto to verify it is encrypted with session key
        decrypted_raw = db.crypto.decrypt_text(raw_val)
        decrypted_list = json.loads(decrypted_raw)
        assert decrypted_list == [0.1, 0.2, 0.3, 0.4]

    # Retrieval using get_document_vector should automatically decrypt and parse it
    retrieved_vector = db.get_document_vector("/base", "doc_test.txt")
    assert retrieved_vector == [0.1, 0.2, 0.3, 0.4]


def test_vector_unencrypted_purge_on_startup(temp_dir, db_worker):
    """Verify that upgrading from prior schema version purges plaintext JSON vectors while preserving encrypted vectors."""
    import json

    from app.core.db import MAIN_DB_MIGRATIONS
    from app.core.db_conn import clear_connection_cache, get_db_connection
    from app.core.migrations import schema_version
    from app.core.store import STORE_MIGRATIONS, open_store

    db_file = temp_dir / "migration_test.db"

    # Create a properly encrypted SQLCipher database first and store a valid encrypted vector
    database = Database(db_file, db_worker)
    database.upsert_document_vectors("/base", [("doc_encrypted.txt", [0.1, 0.2, 0.3])])
    db_worker.execute_write(lambda: None)

    # Simulate a pre-migration v8 standalone database with unencrypted str and bytes JSON vectors
    conn = get_db_connection(str(db_file))
    with conn:
        conn.execute(
            "INSERT INTO document_vectors (base_dir, filepath, vector) VALUES (?, ?, ?)",
            ("/base", "doc_insecure_str.txt", json.dumps([0.5, 0.6, 0.7])),
        )
        conn.execute(
            "INSERT INTO document_vectors (base_dir, filepath, vector) VALUES (?, ?, ?)",
            ("/base", "doc_insecure_bytes.txt", json.dumps([0.8, 0.9]).encode("utf-8")),
        )
        conn.execute("PRAGMA user_version = 8")
    clear_connection_cache()

    # Reopen standalone Database: triggers v8 -> v9 migration
    database_new = Database(db_file, db_worker)

    # Plaintext vectors must be purged, while the encrypted vector remains intact
    assert database_new.get_document_vector("/base", "doc_insecure_str.txt") is None
    assert database_new.get_document_vector("/base", "doc_insecure_bytes.txt") is None
    assert database_new.get_document_vector("/base", "doc_encrypted.txt") == [
        0.1,
        0.2,
        0.3,
    ]

    conn2 = get_db_connection(str(db_file))
    with conn2:
        assert schema_version(conn2) == MAIN_DB_MIGRATIONS[-1].version
        assert schema_version(conn2) >= 9
        cursor = conn2.execute("SELECT filepath FROM document_vectors")
        assert [row[0] for row in cursor.fetchall()] == ["doc_encrypted.txt"]
    clear_connection_cache()

    # Also verify app store v7 -> v8 upgrade purges plaintext JSON vectors
    store_dir = temp_dir / "app_store_dir"
    store = open_store(store_dir, legacy_session_root=temp_dir / "no_legacy")
    store_db = store.database(db_worker)
    store_db.upsert_document_vectors("/base", [("store_encrypted.txt", [0.4, 0.5])])
    db_worker.execute_write(lambda: None)

    store_conn = get_db_connection(str(store.path))
    with store_conn:
        store_conn.execute(
            "INSERT INTO document_vectors (base_dir, filepath, vector) VALUES (?, ?, ?)",
            ("/base", "store_plaintext.txt", "  [1.0, 2.0]  "),
        )
        store_conn.execute("PRAGMA user_version = 7")
    clear_connection_cache()

    store_reopened = open_store(store_dir, legacy_session_root=temp_dir / "no_legacy")
    store_db_reopened = store_reopened.database(db_worker)
    assert store_db_reopened.get_document_vector("/base", "store_plaintext.txt") is None
    assert store_db_reopened.get_document_vector("/base", "store_encrypted.txt") == [
        0.4,
        0.5,
    ]

    store_conn2 = get_db_connection(str(store_reopened.path))
    with store_conn2:
        assert schema_version(store_conn2) == STORE_MIGRATIONS[-1].version
        assert schema_version(store_conn2) >= 8
        rows = store_conn2.execute("SELECT filepath FROM document_vectors").fetchall()
        assert [row[0] for row in rows] == ["store_encrypted.txt"]
    clear_connection_cache()


def test_global_model_properties_cache_and_thread_safety(temp_dir):
    """Verify that:
    1. Repeated status queries perform exactly zero disk reads/hash checks if model file remains unchanged.
    2. Modifying the model file on disk instantly forces full re-validation of model properties and updates the cache.
    3. Concurrent threads accessing model properties do not deadlock or cause write races.
    """
    import os
    import threading
    from unittest.mock import patch

    from app.core.semantic_embeddings import (
        _model_properties_cache,
        _model_properties_cache_lock,
        get_active_model_properties,
    )

    # 1. Setup a dummy ONNX model file
    model_dir = temp_dir / "test_cache_model"
    model_dir.mkdir()
    onnx_file = model_dir / "model.onnx"
    onnx_file.write_text("fake onnx file content")

    # Clear cache before testing to ensure a clean state
    with _model_properties_cache_lock:
        _model_properties_cache.clear()

    # We mock 'open' to track how many times the file's contents are read
    open_count = 0
    original_open = open

    def mock_open_fn(file, *args, **kwargs):
        nonlocal open_count
        if str(file) == str(onnx_file):
            open_count += 1
        return original_open(file, *args, **kwargs)

    with patch("builtins.open", side_effect=mock_open_fn):
        # First call: should be a cache miss. File is opened, SHA-256 computed.
        props1 = get_active_model_properties(str(model_dir))
        assert (
            props1.is_valid is False
        )  # valid is false because it's not a real ONNX file, but that's fine
        assert open_count == 1

        # Second call: should be a cache hit. Open should not be called again!
        props2 = get_active_model_properties(str(model_dir))
        assert props2 == props1
        assert open_count == 1

        # 2. Invalidation upon modification
        # Change the modification time on disk
        current_mtime = os.path.getmtime(str(onnx_file))
        new_mtime = current_mtime + 5.0
        os.utime(str(onnx_file), (new_mtime, new_mtime))

        # Third call: should be a cache miss due to mtime change.
        props3 = get_active_model_properties(str(model_dir))
        assert open_count == 2
        assert props3 == props1

        # Fourth call: should be a cache hit again.
        props4 = get_active_model_properties(str(model_dir))
        assert props4 == props3
        assert open_count == 2

    # 3. Concurrent access test to ensure thread-safety and no deadlocks
    # We will spawn multiple threads that call get_active_model_properties concurrently on the same path
    results = []

    def worker():
        for _ in range(50):
            res = get_active_model_properties(str(model_dir))
            results.append(res)

    threads = []
    for _ in range(10):
        t = threading.Thread(target=worker)
        threads.append(t)
        t.start()

    for t in threads:
        t.join()

    # All threads should have successfully finished, and results should all match
    assert len(results) == 500
    for res in results:
        assert res == props3


def test_strict_model_signature_validation_fails_for_unregistered_hash(db, temp_dir):
    """Verify that startup validation successfully blocks model initialization if the model file does not match the expected SHA-256 signature."""
    from app.core.semantic_embeddings import ModelValidationError

    model_dir = temp_dir / "unregistered_model_dir"
    model_dir.mkdir()
    onnx_file = model_dir / "model.onnx"
    onnx_file.write_text("invalid or unregistered onnx content")

    # Tokenizer files exist to satisfy tokenizer check
    (model_dir / "vocab.txt").write_text("vocab content")
    (model_dir / "tokenizer_config.json").write_text("config content")

    # Let's mock the ONNX Session and dimensions to satisfy dimension check
    from unittest.mock import MagicMock, patch

    mock_session = MagicMock()
    input_node = MagicMock()
    input_node.name = "input_ids"
    mock_session.get_inputs.return_value = [input_node]
    out_node = MagicMock()
    out_node.shape = [1, 3, 384]
    mock_session.get_outputs.return_value = [out_node]

    with patch(
        "app.core.shared_registry.SharedModelRegistry.get_onnx_session",
        return_value=mock_session,
    ):
        # Initializing manager with force_validation=True should raise ModelValidationError due to signature mismatch
        with pytest.raises(ModelValidationError) as exc_info:
            SemanticEmbeddingManager(
                db, model_path=str(model_dir), force_validation=True
            )
        assert "Model SHA-256 signature mismatch or unrecognized" in str(exc_info.value)


def test_tokenizer_files_missing_raises_validation_error(db, temp_dir):
    """Verify that startup validation fails if required tokenizer files are missing."""
    from app.core.semantic_embeddings import ModelValidationError

    model_dir = temp_dir / "missing_tokenizer_model_dir"
    model_dir.mkdir()
    onnx_file = model_dir / "model.onnx"

    # Write registered model.onnx hash content to pass signature check
    from app.core.hashes_registry import HASHES

    expected_hash = HASHES["model_download"]["model.onnx"]
    from unittest.mock import MagicMock, patch

    mock_sha256 = MagicMock()
    mock_sha256().hexdigest.return_value = expected_hash

    # Leave vocab.txt or tokenizer_config.json missing
    onnx_file.write_text("dummy onnx content")

    with patch(
        "app.core.resilient_file_ops.resilient_file_hash", return_value=expected_hash
    ):
        # Initializing should raise ModelValidationError because required tokenizer files are missing
        with pytest.raises(ModelValidationError) as exc_info:
            SemanticEmbeddingManager(
                db, model_path=str(model_dir), force_validation=True
            )
        assert "Required tokenizer file is missing" in str(exc_info.value)


def test_fast_path_bypass_verification(db, temp_dir):
    """Verify that empty, None, and whitespace-only inputs return deterministic vectors of length self.dimensions without invoking the tokenizer or model execution."""
    import math
    import sys
    from unittest.mock import MagicMock, patch

    # Create dummy model dir with a mock onnx file
    model_dir = temp_dir / "mock_model_dir"
    model_dir.mkdir()
    onnx_file = model_dir / "model.onnx"
    onnx_file.write_text("dummy onnx content")

    # Create mock structures that would fail or raise errors if invoked
    # to prove tokenizer/model are never invoked
    mock_transformers = MagicMock()
    mock_transformers.AutoTokenizer.from_pretrained.side_effect = AssertionError(
        "Tokenizer should not be invoked for fast-path!"
    )

    with (
        patch.dict(sys.modules, {"transformers": mock_transformers}),
        patch(
            "app.core.shared_registry.SharedModelRegistry.get_onnx_session"
        ) as mock_get_sess,
        patch("app.core.semantic_embeddings.get_active_model_properties") as mock_props,
    ):
        mock_props.return_value = ("mock_sig_hash", 128, "1.0.0")
        mock_get_sess.side_effect = AssertionError(
            "ONNX session should not be retrieved for fast-path!"
        )

        manager = SemanticEmbeddingManager(db, model_path=str(model_dir))
        assert manager.dimensions == 128

        # Test cases for fast-path inputs
        test_inputs = [None, "", "   ", "\n\t", " \n \t "]

        for inp in test_inputs:
            vector = manager.generate_embedding(inp)
            assert len(vector) == 128
            # Check no NaN or Inf values
            assert all(math.isfinite(x) for x in vector)
            # Check L2 norm equals 1.0
            norm = math.sqrt(sum(x * x for x in vector))
            assert math.isclose(norm, 1.0, abs_tol=1e-5)
            # Check deterministic behavior
            vector_again = manager.generate_embedding(inp)
            assert vector == vector_again

        # Test that different whitespace inputs return identical unit-normalized vectors
        v_empty = manager.generate_embedding("")
        v_space = manager.generate_embedding("   ")
        v_newline = manager.generate_embedding("\n")

        assert len(v_empty) == 128
        assert len(v_space) == 128
        assert len(v_newline) == 128
        assert v_empty == v_space == v_newline


def test_unit_normalization_and_whitespace_equivalence_for_fallback_embeddings(db):
    """Verify that fallback vectors for empty/whitespace inputs are unit-normalized (L2 norm = 1.0) and produce identical representations."""
    import math

    from app.core.semantic_embeddings import SemanticEmbeddingManager

    manager = SemanticEmbeddingManager(db, model_path=None)

    whitespace_variants = ["", "   ", "\t\n\r", " \t \n ", None]
    vectors = [manager.generate_embedding(inp) for inp in whitespace_variants]

    # 1. Verify 100% vector magnitude parity (L2 norm = 1.0)
    for vec in vectors:
        assert len(vec) == manager.dimensions
        norm = math.sqrt(sum(x * x for x in vec))
        assert math.isclose(norm, 1.0, abs_tol=1e-5)

    # 2. Verify 100% vector equivalence across varying whitespace-only input strings
    first_vec = vectors[0]
    for vec in vectors[1:]:
        assert vec == first_vec

    # 3. Verify whitespace cleaning on non-empty inputs
    v1 = manager.generate_embedding("hello world")
    v2 = manager.generate_embedding(" hello   \n\t world ")
    assert v1 == v2
    assert math.isclose(math.sqrt(sum(x * x for x in v1)), 1.0, abs_tol=1e-5)


def test_fully_masked_inputs_safety(db, temp_dir):
    """Verify that fully masked token sequences do not trigger division-by-zero errors in the pooling calculations and return non-NaN, non-Inf vectors."""
    import math
    import sys
    from unittest.mock import MagicMock, patch

    import numpy as np

    # Set up a mock tokenizer that returns all-zero attention masks (fully masked)
    mock_tokenizer = MagicMock()
    mock_inputs = {
        "input_ids": np.array([[101, 102, 103]], dtype=np.int64),
        "attention_mask": np.array([[0, 0, 0]], dtype=np.int64),  # Fully masked!
    }
    mock_tokenizer.return_value = mock_inputs

    mock_transformers = MagicMock()
    mock_transformers.AutoTokenizer.from_pretrained.return_value = mock_tokenizer

    # Set up a mock ONNX session
    mock_session = MagicMock()
    input_node_ids = MagicMock()
    input_node_ids.name = "input_ids"
    input_node_mask = MagicMock()
    input_node_mask.name = "attention_mask"
    mock_session.get_inputs.return_value = [input_node_ids, input_node_mask]

    # Mock output token embeddings: shape [1, 3, 4]
    token_embeddings = np.array(
        [[[0.1, 0.2, 0.3, 0.4], [0.5, 0.6, 0.7, 0.8], [0.9, 1.0, 1.1, 1.2]]],
        dtype=np.float32,
    )
    mock_session.run.return_value = [token_embeddings]

    # Create dummy model dir with a mock onnx file
    model_dir = temp_dir / "mock_model_dir"
    model_dir.mkdir()
    onnx_file = model_dir / "model.onnx"
    onnx_file.write_text("dummy onnx content")

    with (
        patch.dict(sys.modules, {"transformers": mock_transformers}),
        patch(
            "app.core.shared_registry.SharedModelRegistry.get_onnx_session",
            return_value=mock_session,
        ),
        patch("app.core.semantic_embeddings.get_active_model_properties") as mock_props,
    ):
        mock_props.return_value = ("mock_sig_hash", 4, "1.0.0")

        manager = SemanticEmbeddingManager(db, model_path=str(model_dir))
        assert manager.dimensions == 4

        # This should NOT crash with division by zero or produce NaNs/Infs
        embedding = manager.generate_embedding("Fully masked input text")

        assert len(embedding) == 4
        assert all(math.isfinite(x) for x in embedding)
        # Ensure no NaN/Inf
        for val in embedding:
            assert not math.isnan(val)
            assert not math.isinf(val)


def test_batch_retrieval_and_caching_priority(db, temp_dir):
    """Test Unified Batch Embedding Manager capabilities:
    1. Retrieve document vector embeddings in batches across multiple files.
    2. Large requests (>50 elements) processed in sequential chunks of 50.
    3. Prioritize local thread-locked decrypted document cache over database file loads.
    4. Automatically reconstruct missing/invalid dimension vectors on-the-fly.
    """
    manager = SemanticEmbeddingManager(db, model_path=None)

    # Let's populate DB with 60 documents
    docs_to_insert = []
    filepaths = []
    for i in range(60):
        fp = f"doc_{i}.txt"
        filepaths.append(fp)
        docs_to_insert.append(
            (str(temp_dir), fp, f"hash_{i}", f"Content of document number {i}")
        )
    db.upsert_documents(docs_to_insert)

    # Initially, no vectors are generated
    # Now let's call get_vectors_batch on all 60 files.
    # It should:
    # - Detect missing vectors.
    # - Warm up / populate cache in self.db._cached_documents.
    # - Read from decrypted document cache first.
    # - Generate embeddings on-the-fly.
    # - Save them to database.
    # - Return dictionary mapping normalized filepath to vector of correct dimension.

    # We spy on get_documents_by_filepaths to check cache priority vs disk reads.
    called_disk_loads = []
    original_get_docs_by_fp = db.get_documents_by_filepaths

    def spied_get_docs_by_fp(base_dir, filepaths_list):
        called_disk_loads.append(len(filepaths_list))
        return original_get_docs_by_fp(base_dir, filepaths_list)

    db.get_documents_by_filepaths = spied_get_docs_by_fp

    try:
        # Check cache is populated/valid
        db._populate_cache_if_needed(str(temp_dir))
        assert db._cached_documents is not None

        # Retrieve vectors batch
        results = manager.get_vectors_batch(str(temp_dir), filepaths)

        # Assert correct count of results
        assert len(results) == 60
        for fp in filepaths:
            vec = results[fp]
            assert manager.validate_vector_dimension(vec)

        # Since all texts were in the cache, get_documents_by_filepaths should NOT have been called!
        assert len(called_disk_loads) == 0

        # Now invalidate cache to simulate what happens when we must read from disk
        db.invalidate_cache()
        # Delete vectors for a chunk (e.g., first 3) to force reconstruction from disk
        from app.core.db_conn import get_db_connection

        conn = get_db_connection(db.db_path)
        with conn:
            conn.execute(
                "DELETE FROM document_vectors WHERE filepath IN ('doc_0.txt', 'doc_1.txt', 'doc_2.txt')"
            )

        # Force cache-miss state for the texts to test get_documents_by_filepaths fallback
        with db._cache_lock:
            db._cached_base_dir = str(temp_dir)
            db._cached_documents = []

        # Call get_vectors_batch again
        # Since cache is empty, it should hit get_documents_by_filepaths to load missing ones from disk
        results2 = manager.get_vectors_batch(str(temp_dir), filepaths)
        assert len(results2) == 60
        # doc_0, doc_1, doc_2 should have been loaded from disk
        assert len(called_disk_loads) > 0
    finally:
        db.get_documents_by_filepaths = original_get_docs_by_fp


def test_adaptive_onnx_compatibility(db, temp_dir):
    """Test dynamic type-casting and missing node synthesis in the embedding manager.

    Verifies:
    1. Input token arrays are cast to the target type requested by the model (e.g., int32, float32, etc.).
    2. Missing auxiliary nodes (like 'token_type_ids' or 'attention_mask') are generated dynamically
       matching the exact dimensions of current token inputs and populated with defaults.
    """
    import sys
    from unittest.mock import MagicMock, patch

    import numpy as np

    from app.core.semantic_embeddings import SemanticEmbeddingManager

    # Set up mock tokenizer returning standard int64 input_ids but missing other keys
    mock_tokenizer = MagicMock()
    mock_inputs = {
        "input_ids": np.array([[101, 102, 103]], dtype=np.int64),
    }
    mock_tokenizer.return_value = mock_inputs

    mock_transformers = MagicMock()
    mock_transformers.AutoTokenizer.from_pretrained.return_value = mock_tokenizer

    # Mock ONNX session requesting:
    # 1. 'input_ids' as tensor(int32) (requires down-casting from int64)
    # 2. 'attention_mask' as tensor(int32) (missing from inputs, should be synthesized as ones)
    # 3. 'token_type_ids' as tensor(int64) (missing from inputs, should be synthesized as zeros)
    node_input_ids = MagicMock()
    node_input_ids.name = "input_ids"
    node_input_ids.type = "tensor(int32)"

    node_attention_mask = MagicMock()
    node_attention_mask.name = "attention_mask"
    node_attention_mask.type = "tensor(int32)"

    node_token_type_ids = MagicMock()
    node_token_type_ids.name = "token_type_ids"
    node_token_type_ids.type = "tensor(int64)"

    mock_session = MagicMock()
    mock_session.get_inputs.return_value = [
        node_input_ids,
        node_attention_mask,
        node_token_type_ids,
    ]

    # Mock outputs
    token_embeddings = np.array(
        [[[0.1, 0.2], [0.3, 0.4], [0.5, 0.6]]], dtype=np.float32
    )
    mock_session.run.return_value = [token_embeddings]

    # Dummy model path
    model_dir = temp_dir / "mock_compatibility_model_dir"
    model_dir.mkdir()
    onnx_file = model_dir / "model.onnx"
    onnx_file.write_text("dummy compatibility onnx content")

    with (
        patch.dict(sys.modules, {"transformers": mock_transformers}),
        patch(
            "app.core.shared_registry.SharedModelRegistry.get_onnx_session",
            return_value=mock_session,
        ),
        patch("app.core.semantic_embeddings.get_active_model_properties") as mock_props,
    ):
        mock_props.return_value = ("mock_compat_sig", 2, "1.0.0")

        manager = SemanticEmbeddingManager(db, model_path=str(model_dir))

        # This execution must succeed without crashes
        embedding = manager.generate_embedding("Test text")

        # Let's inspect the inputs passed to mock_session.run
        assert mock_session.run.called
        run_args = mock_session.run.call_args
        # run_args[0] is (None, session_inputs)
        session_inputs = run_args[0][1]

        # Check 'input_ids' was cast to int32
        assert "input_ids" in session_inputs
        assert session_inputs["input_ids"].dtype == np.int32
        np.testing.assert_array_equal(
            session_inputs["input_ids"], np.array([[101, 102, 103]], dtype=np.int32)
        )

        # Check 'attention_mask' was synthesized as ones and cast to int32
        assert "attention_mask" in session_inputs
        assert session_inputs["attention_mask"].dtype == np.int32
        np.testing.assert_array_equal(
            session_inputs["attention_mask"], np.array([[1, 1, 1]], dtype=np.int32)
        )

        # Check 'token_type_ids' was synthesized as zeros and cast to int64
        assert "token_type_ids" in session_inputs
        assert session_inputs["token_type_ids"].dtype == np.int64
        np.testing.assert_array_equal(
            session_inputs["token_type_ids"], np.array([[0, 0, 0]], dtype=np.int64)
        )

        # Check returned vector is valid
        assert len(embedding) == 2


def test_onnx_central_registry_session_routing_and_unloading(db, temp_dir):
    """Verify that property extraction and asset validation route session loading
    through SharedModelRegistry.get_onnx_session and that unload_all_models clears them.
    """
    pytest.importorskip("onnxruntime")
    from types import SimpleNamespace
    from unittest.mock import MagicMock, patch

    from app.core.semantic_embeddings import get_active_model_properties
    from app.core.shared_registry import SharedModelRegistry

    model_dir = temp_dir / "routing_model_dir"
    model_dir.mkdir()
    onnx_file = model_dir / "model.onnx"
    onnx_file.write_text("dummy onnx content")
    (model_dir / "vocab.txt").write_text("vocab content")
    (model_dir / "tokenizer_config.json").write_text("config content")

    registry = SharedModelRegistry.get_instance()
    registry.unload_all_models()
    registry.bind_settings(SimpleNamespace(AI_CONSENT_GRANTED=True, MODEL_THREADS=2))

    mock_session = MagicMock()
    out_node = MagicMock()
    out_node.shape = [1, 3, 384]
    mock_session.get_outputs.return_value = [out_node]

    # Patch InferenceSession inside SharedModelRegistry.get_onnx_session via sys.modules
    mock_ort = MagicMock()
    mock_ort.InferenceSession.return_value = mock_session
    try:
        with patch.dict(sys.modules, {"onnxruntime": mock_ort}):
            # 1. Property extraction uses central registry
            props = get_active_model_properties(str(model_dir))
            assert props[1] == 384
            expected_key = f"onnx_{onnx_file}"
            assert expected_key in registry._models
            assert registry.is_model_loaded("onnx") is True

            # 2. Asset validation uses central registry (reuses or loads into registry)
            from app.core.hashes_registry import HASHES

            expected_hash = HASHES["model_download"]["model.onnx"]
            with patch(
                "app.core.resilient_file_ops.resilient_file_hash",
                return_value=expected_hash,
            ):
                SemanticEmbeddingManager(
                    db, model_path=str(model_dir), force_validation=True
                )
                assert expected_key in registry._models

            # 3. Calling unload_all_models clears session references
            registry.unload_all_models()
            assert expected_key not in registry._models
            assert registry.is_model_loaded("onnx") is False
    finally:
        registry.clear_cached_settings()


def test_malformed_model_validation_failure_cleans_up_registry(db, temp_dir):
    """Verify that when asset validation fails during session initialization or shape inspection,
    any created session key is safely unloaded from SharedModelRegistry.
    """
    pytest.importorskip("onnxruntime")
    from types import SimpleNamespace
    from unittest.mock import MagicMock, patch

    from app.core.semantic_embeddings import ModelValidationError
    from app.core.shared_registry import SharedModelRegistry

    model_dir = temp_dir / "malformed_model_dir"
    model_dir.mkdir()
    onnx_file = model_dir / "model.onnx"
    onnx_file.write_text("malformed onnx content")
    (model_dir / "vocab.txt").write_text("vocab content")
    (model_dir / "tokenizer_config.json").write_text("config content")

    registry = SharedModelRegistry.get_instance()
    registry.unload_all_models()
    registry.bind_settings(SimpleNamespace(AI_CONSENT_GRANTED=True, MODEL_THREADS=2))

    # Mock session returning incompatible 1D shape
    mock_session = MagicMock()
    out_node = MagicMock()
    out_node.shape = [1]  # Incompatible shape (< 2D)
    mock_session.get_outputs.return_value = [out_node]

    from app.core.hashes_registry import HASHES

    expected_hash = HASHES["model_download"]["model.onnx"]
    expected_key = f"onnx_{onnx_file}"

    mock_ort = MagicMock()
    mock_ort.InferenceSession.return_value = mock_session

    try:
        with (
            patch.dict(sys.modules, {"onnxruntime": mock_ort}),
            patch(
                "app.core.resilient_file_ops.resilient_file_hash",
                return_value=expected_hash,
            ),
        ):
            with pytest.raises(ModelValidationError):
                SemanticEmbeddingManager(
                    db, model_path=str(model_dir), force_validation=True
                )

            # Confirm registry cleaned up the session key
            assert expected_key not in registry._models
    finally:
        registry.clear_cached_settings()


def test_session_startup_missing_vocab_and_missing_onnxruntime_degrades_to_tfidf(
    temp_dir, monkeypatch, caplog
):
    """Starting AppSession with consented model files when vocab.txt is missing or onnxruntime is absent logs a degraded warning and completes TF-IDF sorting without crashing."""
    import logging
    import sys
    from unittest.mock import patch

    from app.config import AppSettings
    from app.core.hashes_registry import HASHES
    from app.core.semantic_embeddings import SemanticEmbeddingManager
    from app.core.session import AppSession
    from app.core.shared_registry import SharedModelRegistry

    monkeypatch.setattr(SemanticEmbeddingManager, "validate_on_init", True)

    app_dir = temp_dir / "autosorter_app"
    model_dir = app_dir / "model"
    model_dir.mkdir(parents=True)
    monkeypatch.setenv("AUTOSORTER_APP_DIR", str(app_dir))

    # Prepare sample workspace files to sort
    workspace = temp_dir / "workspace_docs"
    workspace.mkdir()
    doc_files = [
        ("invoice_q1.txt", "quarterly finance invoice payment tax balance receipt"),
        ("invoice_q2.txt", "annual finance invoice billing payment ledger tax"),
        ("biology_lab.txt", "cellular biology mitosis genetics experiment microscope"),
        ("biology_notes.txt", "molecular biology dna rna protein synthesis lab"),
    ]
    item_paths: list[str] = []
    for fname, text in doc_files:
        fpath = workspace / fname
        fpath.write_text(text, encoding="utf-8")
        item_paths.append(str(fpath))

    settings = AppSettings(filepath=str(temp_dir / "settings.json"))
    settings._settings_model.AI_CONSENT_GRANTED = True

    expected_onnx_hash = HASHES["model_download"]["model.onnx"]
    (model_dir / "model.onnx").write_bytes(b"consented-onnx-placeholder")
    (model_dir / "config.json").write_text('{"model_type": "bert"}', encoding="utf-8")

    # Scenario 1: vocab.txt missing -> logs degraded warning, records RE_DOWNLOAD_MODEL, completes TF-IDF plan
    caplog.set_level(logging.WARNING)
    caplog.clear()
    with patch(
        "app.core.resilient_file_ops.resilient_file_hash",
        return_value=expected_onnx_hash,
    ):
        session = AppSession(settings, base_dir=str(workspace))
        try:
            assert session.analyzer.model_path is None
            health = SharedModelRegistry.get_instance().get_model_health(
                "onnx_embeddings"
            )
            assert health["status"] == "DEGRADED_FALLBACK"
            assert health["suggested_recovery_action"] == "RE_DOWNLOAD_MODEL"
            assert any(
                "falling back to TF-IDF" in rec.message for rec in caplog.records
            )

            from app.core.extractor import build_corpus_generator

            ingested: dict[str, dict[str, str]] = {}
            for chunk in build_corpus_generator(
                str(workspace),
                item_paths,
                lambda *_args, **_kwargs: None,
                max_workers=1,
                db=session.db,
                sequential=True,
                cancel_check=lambda: False,
                settings=session.settings,
            ):
                ingested.update(chunk)
            assert len(ingested) == 4
            session.partial_fit(ingested)
            plan = session.generate_sorting_plan()
            assert plan is not None
            assert len(plan) > 0
        finally:
            session.close()

    # Scenario 2: tokenizer files present, onnxruntime absent -> logs degraded warning, records INSTALL_ML_EXTRA, completes TF-IDF plan
    (model_dir / "vocab.txt").write_text("[PAD]\n[UNK]\n", encoding="utf-8")
    (model_dir / "tokenizer_config.json").write_text("{}", encoding="utf-8")
    caplog.clear()
    with (
        patch.dict(sys.modules, {"onnxruntime": None}),
        patch(
            "app.core.resilient_file_ops.resilient_file_hash",
            return_value=expected_onnx_hash,
        ),
    ):
        session2 = AppSession(settings, base_dir=str(workspace))
        try:
            assert session2.analyzer.model_path is None
            health2 = SharedModelRegistry.get_instance().get_model_health(
                "onnx_embeddings"
            )
            assert health2["status"] == "DEGRADED_FALLBACK"
            assert health2["suggested_recovery_action"] == "INSTALL_ML_EXTRA"
            assert any(
                "falling back to TF-IDF" in rec.message for rec in caplog.records
            )
            session2.partial_fit(ingested)
            plan2 = session2.generate_sorting_plan()
            assert plan2 is not None
            assert len(plan2) > 0
        finally:
            session2.close()


def test_cold_init_walks_and_hashes_onnx_once(db, temp_dir):
    """Cold SemanticEmbeddingManager.__init__ walks model_path once and hashes model.onnx once."""
    import os
    from unittest.mock import MagicMock, patch

    from app.core.hashes_registry import HASHES
    from app.core.semantic_embeddings import (
        _model_properties_cache,
        _model_properties_cache_lock,
    )
    from app.core.shared_registry import SharedModelRegistry

    model_dir = temp_dir / "cold_single_pass_model"
    model_dir.mkdir()
    onnx_file = model_dir / "model.onnx"
    onnx_file.write_bytes(b"cold-init-onnx-bytes")
    (model_dir / "vocab.txt").write_text("[PAD]\n", encoding="utf-8")
    (model_dir / "tokenizer_config.json").write_text("{}", encoding="utf-8")

    expected_hash = HASHES["model_download"]["model.onnx"]
    registry = SharedModelRegistry.get_instance()
    registry.unload_all_models()
    with _model_properties_cache_lock:
        _model_properties_cache.clear()

    mock_session = MagicMock()
    out_node = MagicMock()
    out_node.shape = [1, 4, 384]
    mock_session.get_outputs.return_value = [out_node]
    mock_ort = MagicMock()
    mock_ort.InferenceSession.return_value = mock_session

    walk_calls = 0
    real_walk = os.walk

    def counting_walk(path, *args, **kwargs):
        nonlocal walk_calls
        if str(path) == str(model_dir):
            walk_calls += 1
        return real_walk(path, *args, **kwargs)

    hash_calls = 0

    def counting_hash(path):
        nonlocal hash_calls
        if str(path) == str(onnx_file):
            hash_calls += 1
        return expected_hash

    from types import SimpleNamespace

    from app.core.shared_registry import SharedModelRegistry

    registry = SharedModelRegistry.get_instance()
    registry.bind_settings(SimpleNamespace(AI_CONSENT_GRANTED=True, MODEL_THREADS=2))
    try:
        with (
            patch.dict(sys.modules, {"onnxruntime": mock_ort}),
            patch("os.walk", side_effect=counting_walk),
            patch(
                "app.core.resilient_file_ops.resilient_file_hash",
                side_effect=counting_hash,
            ),
        ):
            manager = SemanticEmbeddingManager(
                db, model_path=str(model_dir), force_validation=True
            )
            assert manager.is_model_valid is True
            assert manager.dimensions == 384
            assert walk_calls == 1
            assert hash_calls == 1
    finally:
        registry.clear_cached_settings()


def test_runtime_inference_failure_marks_invalid_and_skips_batch_retries(db, temp_dir):
    """Runtime ONNX error marks is_model_valid False so a 25-doc batch runs 1 attempt instead of 25."""
    from unittest.mock import MagicMock, patch

    from app.core.shared_registry import SharedModelRegistry

    model_dir = temp_dir / "runtime_fail_model"
    model_dir.mkdir()
    (model_dir / "model.onnx").write_bytes(b"runtime-fail-onnx")

    registry = SharedModelRegistry.get_instance()
    registry.unload_all_models()

    manager = SemanticEmbeddingManager(
        db, model_path=str(model_dir), bypass_validation=True
    )
    manager.is_model_valid = True
    manager.is_degraded = False

    registry._models[f"tokenizer_{model_dir}"] = lambda text, **kw: {
        "input_ids": [[1, 2, 3]],
        "attention_mask": [[1, 1, 1]],
    }

    mock_session = MagicMock()
    mock_session.get_inputs.return_value = []
    mock_session.run.side_effect = RuntimeError("ONNX runtime execution error")

    filepaths = [f"/docs/doc_{i}.txt" for i in range(25)]
    for fp in filepaths:
        db.upsert_document(
            str(temp_dir), fp, f"Document content for {fp}", f"hash_{fp}"
        )

    with patch.object(registry, "get_onnx_session", return_value=mock_session):
        vectors = manager.get_vectors_batch(str(temp_dir), filepaths, regenerate=True)

    assert manager.is_model_valid is False
    assert manager.is_degraded is True
    assert manager.degradation_state == "DEGRADED_FALLBACK"
    assert mock_session.run.call_count == 1
    assert vectors == {}


def test_missing_onnxruntime_after_weight_error_preserves_re_download_model(
    db, temp_dir, monkeypatch
):
    """Missing onnxruntime after a prior weight validation error preserves RE_DOWNLOAD_MODEL."""
    import importlib.util

    from app.core.shared_registry import SharedModelRegistry

    model_dir = temp_dir / "weight_error_model"
    model_dir.mkdir()
    (model_dir / "model.onnx").write_bytes(b"corrupted-weight-bytes")

    manager = SemanticEmbeddingManager(
        db, model_path=str(model_dir), bypass_validation=True
    )
    manager.is_model_valid = False
    manager.is_degraded = False
    manager.validation_error_message = (
        "Model SHA-256 signature mismatch or unrecognized."
    )
    manager.suggested_recovery_action = "RE_DOWNLOAD_MODEL"

    real_find_spec = importlib.util.find_spec
    monkeypatch.setattr(
        importlib.util,
        "find_spec",
        lambda name, pkg=None: (
            None if name == "onnxruntime" else real_find_spec(name, pkg)
        ),
    )

    vec = manager.generate_embedding("Quarterly financial invoice")
    assert len(vec) == manager.dimensions
    assert manager.suggested_recovery_action == "RE_DOWNLOAD_MODEL"
    health = SharedModelRegistry.get_instance().get_model_health("onnx_embeddings")
    assert health["status"] == "DEGRADED_FALLBACK"
    assert health["suggested_recovery_action"] == "RE_DOWNLOAD_MODEL"


def test_get_documents_missing_vectors_keyset_pagination_and_offset_compat(db):
    """Verify multi-batch keyset pagination returns ordered non-overlapping batches and preserves offset compatibility."""
    base_dir = "/base_keyset"
    all_paths = [f"doc_{i:03d}.txt" for i in range(125)]
    # Insert in reverse order to ensure ORDER BY d.filepath ASC is enforced
    db.upsert_documents(
        [
            (base_dir, fp, f"hash_{fp}", f"Content for {fp}")
            for fp in reversed(all_paths)
        ]
    )

    # Mark some docs as already up-to-date and some as outdated
    up_to_date = {f"doc_{i:03d}.txt" for i in range(0, 125, 10)}
    outdated = {f"doc_{i:03d}.txt" for i in range(5, 125, 10)}
    db.upsert_document_vectors(
        base_dir,
        [(fp, [0.1, 0.2]) for fp in sorted(up_to_date)],
        model_signature="sig_v2",
    )
    db.upsert_document_vectors(
        base_dir,
        [(fp, [0.3, 0.4]) for fp in sorted(outdated)],
        model_signature="sig_v1",
    )

    expected_missing = [fp for fp in all_paths if fp not in up_to_date]

    # Paginate with keyset cursor in batches of 30
    collected: list[str] = []
    cursor: str | None = None
    batch_sizes: list[int] = []
    while True:
        batch = db.get_documents_missing_vectors(
            base_dir,
            limit=30,
            offset=0,
            active_model_signature="sig_v2",
            after_filepath=cursor,
        )
        if not batch:
            break
        batch_paths = [fp for fp, _ in batch]
        assert batch_paths == sorted(batch_paths)
        collected.extend(batch_paths)
        batch_sizes.append(len(batch))
        cursor = batch_paths[-1]

    assert collected == expected_missing
    assert len(collected) == len(set(collected))
    assert batch_sizes == [30, 30, 30, 22]

    # Verify existing offset pagination remains compatible when after_filepath is omitted
    offset_page = db.get_documents_missing_vectors(
        base_dir,
        limit=5,
        offset=10,
        active_model_signature="sig_v2",
    )
    assert [fp for fp, _ in offset_page] == expected_missing[10:15]


def test_get_documents_missing_vectors_empty_string_cursor(db):
    """Verify after_filepath='' applies d.filepath > '' (checking is not None, not truthiness)."""
    base_dir = "/base_empty_cursor"
    db.upsert_documents(
        [
            (base_dir, "", "hash_empty", "Empty filepath doc"),
            (base_dir, "a.txt", "hash_a", "Doc A"),
            (base_dir, "b.txt", "hash_b", "Doc B"),
        ]
    )

    without_cursor = db.get_documents_missing_vectors(
        base_dir, active_model_signature="sig_v1", after_filepath=None
    )
    assert [fp for fp, _ in without_cursor] == ["", "a.txt", "b.txt"]

    with_empty_cursor = db.get_documents_missing_vectors(
        base_dir, active_model_signature="sig_v1", after_filepath=""
    )
    assert [fp for fp, _ in with_empty_cursor] == ["a.txt", "b.txt"]


def test_reconstruction_multi_batch_keyset_cursor_advancement(db, temp_dir):
    """Verify _run_reconstruction advances after_filepath across multiple 50-doc batches."""
    base_dir = str(temp_dir)
    manager = SemanticEmbeddingManager(db, model_path=None)

    all_paths = [f"doc_{i:03d}.txt" for i in range(115)]
    db.upsert_documents(
        [(base_dir, fp, f"hash_{fp}", f"Text for {fp}") for fp in reversed(all_paths)]
    )

    recorded_cursors: list[str | None] = []
    original_get_missing = db.get_documents_missing_vectors

    def spied_get_missing(*args, **kwargs):
        recorded_cursors.append(kwargs.get("after_filepath"))
        return original_get_missing(*args, **kwargs)

    db.get_documents_missing_vectors = spied_get_missing
    try:
        with patch("app.core.semantic_embeddings.time.sleep"):
            manager._run_reconstruction(base_dir)
    finally:
        db.get_documents_missing_vectors = original_get_missing
        manager.stop()

    assert recorded_cursors == [None, "doc_049.txt", "doc_099.txt", "doc_114.txt"]
    assert (
        db.get_documents_missing_vectors(
            base_dir, limit=50, active_model_signature=manager.signature
        )
        == []
    )
    assert db.get_document_vector(base_dir, "doc_000.txt") is not None
    assert db.get_document_vector(base_dir, "doc_114.txt") is not None


def test_reconstruction_cooperative_stop_mid_pass_preserves_uncommitted_batch(
    db, temp_dir
):
    """Verify cooperative stop mid-batch exits without committing or skipping the stopped batch."""
    base_dir = str(temp_dir)
    manager = SemanticEmbeddingManager(db, model_path=None)

    all_paths = [f"doc_{i:03d}.txt" for i in range(110)]
    db.upsert_documents(
        [(base_dir, fp, f"hash_{fp}", f"Text for {fp}") for fp in all_paths]
    )

    recorded_cursors: list[str | None] = []
    original_get_missing = db.get_documents_missing_vectors
    original_generate = manager.generate_embedding
    embed_calls = 0

    def spied_get_missing(*args, **kwargs):
        recorded_cursors.append(kwargs.get("after_filepath"))
        return original_get_missing(*args, **kwargs)

    def stopping_generate(text):
        nonlocal embed_calls
        embed_calls += 1
        if embed_calls == 60:
            with manager._lock:
                manager._stop_requested = True
        return original_generate(text)

    db.get_documents_missing_vectors = spied_get_missing
    try:
        with (
            patch("app.core.semantic_embeddings.time.sleep"),
            patch.object(manager, "generate_embedding", side_effect=stopping_generate),
        ):
            manager._run_reconstruction(base_dir)

        # Batch 1 (0..49) committed; batch 2 stopped mid-way so nothing from 50..109 committed
        assert recorded_cursors == [None, "doc_049.txt"]
        assert db.get_document_vector(base_dir, "doc_049.txt") is not None
        assert db.get_document_vector(base_dir, "doc_050.txt") is None
        assert db.get_document_vector(base_dir, "doc_109.txt") is None

        # A subsequent reconstruction pass picks up all remaining 60 docs cleanly
        with manager._lock:
            manager._stop_requested = False
        recorded_cursors.clear()
        with patch("app.core.semantic_embeddings.time.sleep"):
            manager._run_reconstruction(base_dir)

        assert recorded_cursors == [None, "doc_099.txt", "doc_109.txt"]
        assert (
            db.get_documents_missing_vectors(
                base_dir, limit=50, active_model_signature=manager.signature
            )
            == []
        )
    finally:
        db.get_documents_missing_vectors = original_get_missing
        manager.stop()


def test_get_documents_missing_vectors_explain_query_plan_uses_primary_key_seek(db):
    """Verify EXPLAIN QUERY PLAN seeks on the (base_dir, filepath) primary key without temp sorting."""
    from app.core.db_conn import get_db_connection

    base_dir = "/base_plan"
    db.upsert_documents(
        [(base_dir, f"doc_{i:04d}.txt", f"h_{i}", f"text {i}") for i in range(200)]
    )
    db.upsert_document_vectors(
        base_dir,
        [(f"doc_{i:04d}.txt", [0.1, 0.2]) for i in range(100)],
        model_signature="sig_v1",
    )

    conn = get_db_connection(db.db_path)
    with conn:
        plan_with_cursor = [
            row[3]
            for row in conn.execute(
                """
                EXPLAIN QUERY PLAN
                SELECT d.filepath, d.extracted_text
                FROM documents d
                LEFT JOIN document_vectors v ON d.base_dir = v.base_dir AND d.filepath = v.filepath
                WHERE d.base_dir = ? AND d.filepath > ?
                  AND (v.vector IS NULL OR v.model_signature IS NULL OR v.model_signature != ?)
                ORDER BY d.filepath ASC
                LIMIT ? OFFSET ?
                """,
                (base_dir, "doc_0099.txt", "sig_v1", 50, 0),
            ).fetchall()
        ]
        plan_without_cursor = [
            row[3]
            for row in conn.execute(
                """
                EXPLAIN QUERY PLAN
                SELECT d.filepath, d.extracted_text
                FROM documents d
                LEFT JOIN document_vectors v ON d.base_dir = v.base_dir AND d.filepath = v.filepath
                WHERE d.base_dir = ?
                  AND (v.vector IS NULL OR v.model_signature IS NULL OR v.model_signature != ?)
                ORDER BY d.filepath ASC
                LIMIT ? OFFSET ?
                """,
                (base_dir, "sig_v1", 50, 0),
            ).fetchall()
        ]

    cursor_plan_text = "\n".join(plan_with_cursor)
    no_cursor_plan_text = "\n".join(plan_without_cursor)

    assert "sqlite_autoindex_documents_1" in cursor_plan_text
    assert "base_dir=? AND filepath>?" in cursor_plan_text
    assert "idx_documents_file_hash" not in cursor_plan_text
    assert "TEMP B-TREE" not in cursor_plan_text

    assert "sqlite_autoindex_documents_1" in no_cursor_plan_text
    assert "idx_documents_file_hash" not in no_cursor_plan_text
    assert "TEMP B-TREE" not in no_cursor_plan_text


def test_generate_embeddings_batch_matches_single_embedding_and_caches_specs(
    db, temp_dir
):
    """Verify generate_embeddings_batch matches generate_embedding within 1e-5 cosine similarity across mixed inputs."""
    from unittest.mock import MagicMock, patch

    import numpy as np

    model_dir = temp_dir / "batch_model_dir"
    model_dir.mkdir()
    onnx_file = model_dir / "model.onnx"
    onnx_file.write_text("dummy onnx content")

    # Deterministic token-level embedding table keyed by token id
    token_table = {
        1: np.array([1.0, 0.2, -0.3, 0.4], dtype=np.float32),
        2: np.array([0.3, 1.0, 0.5, -0.2], dtype=np.float32),
        3: np.array([-0.4, 0.6, 1.0, 0.1], dtype=np.float32),
        4: np.array([0.2, -0.5, 0.3, 1.0], dtype=np.float32),
    }

    def _tokenize(text_or_texts, padding=True, truncation=True, return_tensors="np"):
        assert padding is True
        assert truncation is True
        assert return_tensors == "np"
        items = (
            [text_or_texts] if isinstance(text_or_texts, str) else list(text_or_texts)
        )
        encoded = []
        for item in items:
            words = item.split()
            ids = [((sum(ord(c) for c in w) % 4) + 1) for w in words] or [1]
            encoded.append(ids)
        max_len = max(len(seq) for seq in encoded)
        input_ids = np.zeros((len(encoded), max_len), dtype=np.int64)
        attention_mask = np.zeros((len(encoded), max_len), dtype=np.int64)
        for row_i, seq in enumerate(encoded):
            input_ids[row_i, : len(seq)] = seq
            attention_mask[row_i, : len(seq)] = 1
        return {"input_ids": input_ids, "attention_mask": attention_mask}

    def _session_run(_outputs, feed_dict):
        input_ids = feed_dict["input_ids"]
        batch_sz, seq_len = input_ids.shape
        out = np.zeros((batch_sz, seq_len, 4), dtype=np.float32)
        for b in range(batch_sz):
            for s in range(seq_len):
                tid = int(input_ids[b, s])
                # Non-zero garbage on padded positions (tid==0) to verify attention_mask zeros them out
                out[b, s] = token_table.get(
                    tid, np.array([99.0, -99.0, 50.0, -50.0], dtype=np.float32)
                )
        return [out]

    mock_tokenizer = MagicMock(side_effect=_tokenize)
    mock_transformers = MagicMock()
    mock_transformers.AutoTokenizer.from_pretrained.return_value = mock_tokenizer

    input_node_ids = MagicMock()
    input_node_ids.name = "input_ids"
    input_node_ids.type = "tensor(int64)"
    input_node_mask = MagicMock()
    input_node_mask.name = "attention_mask"
    input_node_mask.type = "tensor(int64)"

    mock_session = MagicMock()
    mock_session.get_inputs.return_value = [input_node_ids, input_node_mask]
    mock_session.run.side_effect = _session_run

    mixed_texts: list[str | None] = [
        "",
        "tax",
        "   \t\n ",
        "quarterly tax assessment summary",
        None,
        "comprehensive annual corporate financial statement audit report " * 6,
    ]

    with (
        patch.dict(sys.modules, {"transformers": mock_transformers}),
        patch(
            "app.core.shared_registry.SharedModelRegistry.get_onnx_session",
            return_value=mock_session,
        ),
        patch("app.core.semantic_embeddings.get_active_model_properties") as mock_props,
    ):
        mock_props.return_value = ("batch_sig_hash", 4, "1.0.0")
        manager = SemanticEmbeddingManager(db, model_path=str(model_dir))

        # 3 non-empty strings with batch_size=2 => 2 ONNX session.run() calls
        batch_vectors = manager.generate_embeddings_batch(mixed_texts, batch_size=2)
        assert len(batch_vectors) == len(mixed_texts)
        assert mock_session.run.call_count == 2
        # Input node specs cached once per session
        assert mock_session.get_inputs.call_count == 1

        # Compare every entry against single-string generate_embedding()
        single_vectors = [manager.generate_embedding(t) for t in mixed_texts]
        for idx, (b_vec, s_vec) in enumerate(
            zip(batch_vectors, single_vectors, strict=True)
        ):
            cos_sim = float(np.dot(b_vec, s_vec))
            assert abs(1.0 - cos_sim) < 1e-5, (
                f"Vector mismatch at index {idx}: cosine similarity={cos_sim}"
            )
            np.testing.assert_allclose(b_vec, s_vec, atol=1e-5)

        # All-blank input triggers 0 additional ONNX calls
        calls_before = mock_session.run.call_count
        blank_vecs = manager.generate_embeddings_batch(["", "   ", None])
        assert len(blank_vecs) == 3
        assert mock_session.run.call_count == calls_before
        assert manager.generate_embeddings_batch([]) == []


def test_generate_embeddings_batch_dynamic_batch_fallback_without_degradation(
    db, temp_dir
):
    """If ONNX rejects batch_size > 1 at runtime, fall back to generate_embedding() without marking degraded."""
    from unittest.mock import MagicMock, patch

    import numpy as np

    model_dir = temp_dir / "static_batch_model_dir"
    model_dir.mkdir()
    onnx_file = model_dir / "model.onnx"
    onnx_file.write_text("dummy onnx content")

    def _tokenize(text_or_texts, padding=True, truncation=True, return_tensors="np"):
        items = (
            [text_or_texts] if isinstance(text_or_texts, str) else list(text_or_texts)
        )
        ids = np.ones((len(items), 2), dtype=np.int64)
        mask = np.ones((len(items), 2), dtype=np.int64)
        return {"input_ids": ids, "attention_mask": mask}

    def _static_batch_run(_outputs, feed_dict):
        batch_sz = feed_dict["input_ids"].shape[0]
        if batch_sz > 1:
            raise RuntimeError("Got invalid dimensions for input: expected 1")
        return [np.array([[[1.0, 2.0], [3.0, 4.0]]], dtype=np.float32)]

    mock_tokenizer = MagicMock(side_effect=_tokenize)
    mock_transformers = MagicMock()
    mock_transformers.AutoTokenizer.from_pretrained.return_value = mock_tokenizer

    input_node_ids = MagicMock()
    input_node_ids.name = "input_ids"
    input_node_ids.type = "tensor(int64)"
    input_node_mask = MagicMock()
    input_node_mask.name = "attention_mask"
    input_node_mask.type = "tensor(int64)"

    mock_session = MagicMock()
    mock_session.get_inputs.return_value = [input_node_ids, input_node_mask]
    mock_session.run.side_effect = _static_batch_run

    with (
        patch.dict(sys.modules, {"transformers": mock_transformers}),
        patch(
            "app.core.shared_registry.SharedModelRegistry.get_onnx_session",
            return_value=mock_session,
        ),
        patch("app.core.semantic_embeddings.get_active_model_properties") as mock_props,
    ):
        mock_props.return_value = ("static_sig_hash", 2, "1.0.0")
        manager = SemanticEmbeddingManager(
            db, model_path=str(model_dir), force_validation=False
        )

        vecs = manager.generate_embeddings_batch(["alpha", "beta", "gamma"])
        assert len(vecs) == 3
        assert manager.is_degraded is False
        assert manager.is_model_valid is True
        expected = manager.generate_embedding("alpha")
        for vec in vecs:
            np.testing.assert_allclose(vec, expected, atol=1e-5)


def test_generate_embeddings_batch_force_validation_raises_on_fatal_error(db, temp_dir):
    """Verify generate_embeddings_batch records degraded fallback and raises ModelValidationError under force_validation."""
    from unittest.mock import MagicMock, patch

    from app.core.semantic_embeddings import ModelValidationError

    model_dir = temp_dir / "fatal_batch_model_dir"
    model_dir.mkdir()
    onnx_file = model_dir / "model.onnx"
    onnx_file.write_text("dummy onnx content")

    mock_tokenizer = MagicMock(side_effect=RuntimeError("corrupt tokenizer"))
    mock_transformers = MagicMock()
    mock_transformers.AutoTokenizer.from_pretrained.return_value = mock_tokenizer
    mock_session = MagicMock()

    with (
        patch.dict(sys.modules, {"transformers": mock_transformers}),
        patch(
            "app.core.shared_registry.SharedModelRegistry.get_onnx_session",
            return_value=mock_session,
        ),
        patch("app.core.semantic_embeddings.get_active_model_properties") as mock_props,
    ):
        mock_props.return_value = ("fatal_sig_hash", 4, "1.0.0")
        manager = SemanticEmbeddingManager(
            db,
            model_path=str(model_dir),
            bypass_validation=True,
            force_validation=True,
        )

        with pytest.raises(ModelValidationError):
            manager.generate_embeddings_batch(["alpha", "beta"])
        assert manager.is_degraded is True
        assert manager.is_model_valid is False


@pytest.mark.parametrize("consent_value", [False, None])
def test_generate_embeddings_batch_enforces_fail_closed_ai_consent_before_tokenizer_load(
    db, temp_dir, consent_value
):
    """Fail-closed AI consent blocks generate_embeddings_batch before loading or caching AutoTokenizer."""
    from types import SimpleNamespace
    from unittest.mock import MagicMock, patch

    from app.core.semantic_embeddings import ModelValidationError
    from app.core.shared_registry import SharedModelRegistry

    model_dir = temp_dir / f"consent_blocked_model_{consent_value}"
    model_dir.mkdir()
    onnx_file = model_dir / "model.onnx"
    onnx_file.write_text("dummy onnx content")

    registry = SharedModelRegistry.get_instance()
    registry.unload_all_models()
    registry.bind_settings(
        SimpleNamespace(AI_CONSENT_GRANTED=consent_value, MODEL_THREADS=2)
    )

    mock_transformers = MagicMock()
    tokenizer_key = f"tokenizer_{model_dir}"

    try:
        with (
            patch.dict(sys.modules, {"transformers": mock_transformers}),
            patch(
                "app.core.semantic_embeddings.get_active_model_properties",
                return_value=("consent_sig_hash", 4, "1.0.0"),
            ),
        ):
            # 1. Default mode: degrades cleanly to deterministic fallback without loading tokenizer
            manager = SemanticEmbeddingManager(
                db,
                model_path=str(model_dir),
                bypass_validation=True,
                force_validation=False,
            )
            vectors = manager.generate_embeddings_batch(["alpha", "beta"])
            assert len(vectors) == 2
            assert all(len(v) == 4 for v in vectors)
            assert manager.is_degraded is True
            assert manager.is_model_valid is False
            mock_transformers.AutoTokenizer.from_pretrained.assert_not_called()
            assert tokenizer_key not in registry._models

            # 2. Strict force_validation mode: raises ModelValidationError chained from PermissionError
            strict_manager = SemanticEmbeddingManager(
                db,
                model_path=str(model_dir),
                bypass_validation=True,
                force_validation=True,
            )
            with pytest.raises(ModelValidationError) as exc_info:
                strict_manager.generate_embeddings_batch(["alpha", "beta"])
            assert isinstance(exc_info.value.__cause__, PermissionError)
            mock_transformers.AutoTokenizer.from_pretrained.assert_not_called()
            assert tokenizer_key not in registry._models
    finally:
        registry.unload_all_models()
        registry.clear_cached_settings()


def test_get_vectors_batch_cold_cache_performs_single_targeted_decryption(
    db, temp_dir, monkeypatch
):
    """Cold-cache get_vectors_batch with M=1 executes 1 targeted decryption and never populates full cache."""
    base_dir = str(temp_dir)
    docs = [
        (base_dir, f"doc_{i:04d}.txt", f"hash_{i}", f"Body {i}") for i in range(250)
    ]
    db.upsert_documents(docs)
    db.invalidate_cache()
    assert db._cached_documents is None

    manager = SemanticEmbeddingManager(db, model_path=None)

    def _forbid_full_populate(_base_dir):
        raise AssertionError("_populate_cache_if_needed must not be called")

    monkeypatch.setattr(db, "_populate_cache_if_needed", _forbid_full_populate)

    decrypt_calls = 0
    real_decrypt = db.crypto.decrypt_text

    def _counting_decrypt(token):
        nonlocal decrypt_calls
        decrypt_calls += 1
        return real_decrypt(token)

    monkeypatch.setattr(db.crypto, "decrypt_text", _counting_decrypt)

    vectors = manager.get_vectors_batch(base_dir, ["doc_0042.txt"], regenerate=True)

    assert "doc_0042.txt" in vectors
    assert manager.validate_vector_dimension(vectors["doc_0042.txt"])
    assert decrypt_calls == 1
    assert db._cached_documents is None

    persisted = db.get_document_vectors_batch(
        base_dir, ["doc_0042.txt"], active_model_signature=manager.signature
    )
    assert "doc_0042.txt" in persisted


def test_get_vectors_batch_warm_cache_uses_targeted_get_without_iter_or_values(
    db, temp_dir, monkeypatch
):
    """Warm-cache get_vectors_batch reads only M missing keys via .get() without __iter__ or .values()."""
    from app.core.cache import BoundedMemoryCache

    base_dir = str(temp_dir)
    docs = [
        (base_dir, f"doc_{i:04d}.txt", f"hash_{i}", f"Warm {i}") for i in range(200)
    ]
    db.upsert_documents(docs)
    db._populate_cache_if_needed(base_dir)
    assert isinstance(db._cached_documents, BoundedMemoryCache)

    get_keys: list[str] = []
    real_get = db._cached_documents.get

    def _tracking_get(key, default=None):
        get_keys.append(key)
        return real_get(key, default)

    def _forbid_iter(_self=None):
        raise AssertionError("BoundedMemoryCache.__iter__ must not be called")

    def _forbid_values():
        raise AssertionError("BoundedMemoryCache.values must not be called")

    monkeypatch.setattr(db._cached_documents, "get", _tracking_get)
    monkeypatch.setattr(db._cached_documents, "values", _forbid_values)
    monkeypatch.setattr(BoundedMemoryCache, "__iter__", _forbid_iter)

    disk_calls: list[list[str]] = []
    real_get_by_fps = db.get_documents_by_filepaths

    def _spy_get_by_fps(bdir, fps):
        disk_calls.append(list(fps))
        return real_get_by_fps(bdir, fps)

    monkeypatch.setattr(db, "get_documents_by_filepaths", _spy_get_by_fps)

    manager = SemanticEmbeddingManager(db, model_path=None)
    requested = ["doc_0007.txt", "doc_0123.txt"]
    vectors = manager.get_vectors_batch(base_dir, requested, regenerate=True)

    assert set(vectors.keys()) == set(requested)
    assert get_keys == requested
    assert disk_calls == []


def test_get_vectors_batch_batches_50_missing_vectors_in_two_onnx_calls(
    db, temp_dir, monkeypatch
):
    """M=50 missing vectors invoke ONNX inference in 2 batched calls (batch_size=32) and upsert all 50."""
    from unittest.mock import MagicMock, patch

    import numpy as np

    from app.core.shared_registry import SharedModelRegistry

    base_dir = str(temp_dir)
    filepaths = [f"doc_{i:03d}.txt" for i in range(50)]
    db.upsert_documents(
        [
            (base_dir, fp, f"hash_{i}", f"Quarterly financial report {i}")
            for i, fp in enumerate(filepaths)
        ]
    )
    db.invalidate_cache()

    model_dir = temp_dir / "batched_50_model"
    model_dir.mkdir()
    (model_dir / "model.onnx").write_bytes(b"batched-50-onnx")

    registry = SharedModelRegistry.get_instance()
    registry.unload_all_models()

    batch_sizes_seen: list[int] = []

    def _tokenize(text_or_texts, padding=True, truncation=True, return_tensors="np"):
        items = (
            [text_or_texts] if isinstance(text_or_texts, str) else list(text_or_texts)
        )
        ids = np.ones((len(items), 3), dtype=np.int64)
        mask = np.ones((len(items), 3), dtype=np.int64)
        return {"input_ids": ids, "attention_mask": mask}

    def _session_run(_outputs, feed_dict):
        batch_sz, seq_len = feed_dict["input_ids"].shape
        batch_sizes_seen.append(batch_sz)
        out = np.ones((batch_sz, seq_len, 4), dtype=np.float32)
        return [out]

    input_ids_node = MagicMock()
    input_ids_node.name = "input_ids"
    input_ids_node.type = "tensor(int64)"
    mask_node = MagicMock()
    mask_node.name = "attention_mask"
    mask_node.type = "tensor(int64)"

    mock_session = MagicMock()
    mock_session.get_inputs.return_value = [input_ids_node, mask_node]
    mock_session.run.side_effect = _session_run

    registry._models[f"tokenizer_{model_dir}"] = _tokenize

    upsert_calls: list[tuple[int, str | None]] = []
    real_upsert = db.upsert_document_vectors

    def _spy_upsert(bdir, items, model_signature=None):
        upsert_calls.append((len(items), model_signature))
        return real_upsert(bdir, items, model_signature=model_signature)

    monkeypatch.setattr(db, "upsert_document_vectors", _spy_upsert)

    try:
        with (
            patch(
                "app.core.semantic_embeddings.get_active_model_properties",
                return_value=("sig_batch_50", 4, "1.0.0"),
            ),
            patch.object(registry, "get_onnx_session", return_value=mock_session),
        ):
            manager = SemanticEmbeddingManager(
                db, model_path=str(model_dir), bypass_validation=True
            )
            manager.is_model_valid = True
            manager.is_degraded = False

            vectors = manager.get_vectors_batch(base_dir, filepaths, regenerate=True)

        assert len(vectors) == 50
        assert all(manager.validate_vector_dimension(v) for v in vectors.values())
        assert mock_session.run.call_count == 2
        assert batch_sizes_seen == [32, 18]
        assert upsert_calls == [(50, "sig_batch_50")]
        stored = db.get_document_vectors_batch(
            base_dir, filepaths, active_model_signature="sig_batch_50"
        )
        assert len(stored) == 50
    finally:
        registry.unload_all_models()


def test_get_vectors_batch_onnx_runtime_error_persists_nothing_and_skips_when_degraded(
    db, temp_dir, monkeypatch
):
    """ONNX runtime failure marks degraded with no retries, persists no fallback vectors, and skips later calls."""
    from unittest.mock import MagicMock, patch

    import numpy as np

    from app.core.shared_registry import SharedModelRegistry

    base_dir = str(temp_dir)
    filepaths = [f"doc_{i:02d}.txt" for i in range(10)]
    db.upsert_documents(
        [(base_dir, fp, f"hash_{i}", f"Content {i}") for i, fp in enumerate(filepaths)]
    )
    db.invalidate_cache()

    model_dir = temp_dir / "degrade_no_persist_model"
    model_dir.mkdir()
    (model_dir / "model.onnx").write_bytes(b"degrade-onnx")

    registry = SharedModelRegistry.get_instance()
    registry.unload_all_models()
    registry._models[f"tokenizer_{model_dir}"] = lambda texts, **kw: {
        "input_ids": np.ones((len(texts), 3), dtype=np.int64),
        "attention_mask": np.ones((len(texts), 3), dtype=np.int64),
    }

    mock_session = MagicMock()
    mock_session.get_inputs.return_value = []
    mock_session.run.side_effect = RuntimeError("ONNX runtime execution error")

    try:
        with (
            patch(
                "app.core.semantic_embeddings.get_active_model_properties",
                return_value=("sig_degrade", 4, "1.0.0"),
            ),
            patch.object(registry, "get_onnx_session", return_value=mock_session),
        ):
            manager = SemanticEmbeddingManager(
                db, model_path=str(model_dir), bypass_validation=True
            )
            manager.is_model_valid = True
            manager.is_degraded = False

            vectors = manager.get_vectors_batch(base_dir, filepaths, regenerate=True)

            assert vectors == {}
            assert manager.is_degraded is True
            assert manager.is_model_valid is False
            assert mock_session.run.call_count == 1
            assert db.get_document_vectors_count() == 0

            # Subsequent call while already degraded must skip text fetching and ONNX inference
            def _forbid_disk_fetch(_bdir, _fps):
                raise AssertionError(
                    "get_documents_by_filepaths must be skipped when degraded"
                )

            monkeypatch.setattr(db, "get_documents_by_filepaths", _forbid_disk_fetch)
            vectors_again = manager.get_vectors_batch(
                base_dir, filepaths, regenerate=True
            )
            assert vectors_again == {}
            assert mock_session.run.call_count == 1
    finally:
        registry.unload_all_models()
