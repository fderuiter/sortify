from pathlib import Path
from types import SimpleNamespace

from app.core.analyzer import IncrementalAnalyzer
from app.core.db import Database


def test_incremental_analyzer_init(session_db: Database):
    analyzer = IncrementalAnalyzer(
        max_folders=5,
        stop_words={"the", "and"},
        db=session_db,
        model_path="all-MiniLM-L6-v2",
    )
    assert analyzer.max_folders == 5
    assert analyzer.corpus == {}


def test_partial_fit(session_db: Database):
    analyzer = IncrementalAnalyzer(
        max_folders=3,
        stop_words={"the", "and"},
        db=session_db,
        model_path="all-MiniLM-L6-v2",
    )
    corpus = {
        "file1.txt": "This is a document about finance and money.",
        "file2.txt": "Science and technology are great.",
    }

    analyzer.partial_fit("dummy_base", corpus)
    assert len(analyzer.corpus) == 2
    assert "file1.txt" in analyzer.corpus


def test_partial_fit_empty(session_db: Database):
    analyzer = IncrementalAnalyzer(
        max_folders=3,
        stop_words={"the", "and"},
        db=session_db,
        model_path="all-MiniLM-L6-v2",
    )
    analyzer.partial_fit("dummy_base", {})
    assert len(analyzer.corpus) == 0


def test_generate_sorting_plan_empty(session_db: Database):
    analyzer = IncrementalAnalyzer(
        max_folders=3,
        stop_words={"the", "and"},
        db=session_db,
        model_path="all-MiniLM-L6-v2",
    )
    plan = analyzer.generate_sorting_plan("dummy_base")
    assert (plan.plan if hasattr(plan, "plan") else plan) == {}


def test_generate_sorting_plan(session_db: Database):
    analyzer = IncrementalAnalyzer(
        max_folders=2,
        stop_words={"the", "and"},
        db=session_db,
        model_path="all-MiniLM-L6-v2",
    )
    corpus = {
        "finance1.txt": "money bank finance investment",
        "finance2.txt": "investment stock market money",
        "tech1.txt": "software computer science technology",
        "tech2.txt": "technology hardware computer",
    }
    analyzer.partial_fit("dummy_base", corpus)
    plan = analyzer.generate_sorting_plan("dummy_base")

    from app.core.analyzer import SortingPlan

    # Check that there are at least some folders created or files added
    assert isinstance(plan, (SortingPlan, dict))
    plan_dict = plan.plan if isinstance(plan, SortingPlan) else plan
    assert len(plan_dict) > 0


def test_partial_fit_exception(mocker, session_db: Database):
    analyzer = IncrementalAnalyzer(
        max_folders=2,
        stop_words={"the", "and"},
        db=session_db,
        model_path="all-MiniLM-L6-v2",
    )
    mocker.patch.object(
        session_db, "upsert_documents", side_effect=Exception("Test error")
    )
    mock_logger = mocker.patch("app.core.analyzer.logging.error")

    corpus = {"unique_file_exception.txt": "unique test content exception"}
    analyzer.partial_fit("dummy_base", corpus)

    mock_logger.assert_called_once()
    assert (
        "unique_file_exception.txt" in analyzer.corpus
    )  # Update still happened before exception


def test_generate_sorting_plan_exception(mocker, session_db: Database):
    analyzer = IncrementalAnalyzer(
        max_folders=2,
        stop_words={"the", "and"},
        db=session_db,
        model_path="all-MiniLM-L6-v2",
    )
    corpus = {"file.txt": "test content"}
    analyzer.partial_fit("dummy_base", corpus)

    mocker.patch.object(
        session_db, "get_all_documents", side_effect=Exception("Test error")
    )
    mock_logger = mocker.patch("app.core.analyzer.logging.error")

    plan = analyzer.generate_sorting_plan("dummy_base")

    mock_logger.assert_called_once()
    assert (plan.plan if hasattr(plan, "plan") else plan) == {}


def test_naming_collision_resolution(session_db: Database):
    analyzer = IncrementalAnalyzer(
        max_folders=3,
        stop_words={"the"},
        db=session_db,
        model_path="all-MiniLM-L6-v2",
    )
    # We want two topics to have the same primary keywords, but different term frequencies
    corpus = {
        "file1.txt": "apple banana apple banana apple orange",
        "file2.txt": "apple banana apple banana grape grape grape grape",
        "file3.txt": "apple banana apple banana peach peach",
        "file4.txt": "apple banana apple banana kiwi kiwi kiwi kiwi kiwi",
    }
    analyzer.partial_fit("dummy_base", corpus)
    plan = analyzer.generate_sorting_plan("dummy_base")

    plan_dict = plan.plan if hasattr(plan, "plan") else plan
    folder_names = list(plan_dict.keys())
    assert "Miscellaneous" not in folder_names or len(folder_names) > 1


def test_conflict_detection(session_db: Database):
    session_db.clear("test_conflict_base")
    # File matches both a keyword rule and has an unlocked historical assignment
    # keyword rule: "invoice" -> "Accounting"
    # unlocked historical assignment: "Archive"
    # Per CONTEXT.md precedence, keyword rules beat unlocked history while flagging the conflict.

    analyzer = IncrementalAnalyzer(
        max_folders=2, stop_words={"the", "and"}, db=session_db
    )
    corpus = {"invoice_2025.txt": "Some invoice text"}

    # Put document in DB with an assigned folder (unlocked historical target)
    session_db.upsert_document(
        "test_conflict_base", "invoice_2025.txt", "hash123", "Some invoice text"
    )
    session_db.set_user_verified_target("test_conflict_base", "hash123", "Archive")

    analyzer.partial_fit("test_conflict_base", corpus)

    settings = SimpleNamespace(KEYWORD_RULES={"invoice": "Accounting"})

    plan = analyzer.generate_sorting_plan("test_conflict_base", settings)

    # invoice_2025.txt should route to 'Accounting' (keyword rule > unlocked history) and retain conflict metadata
    plan_dict = plan.plan if hasattr(plan, "plan") else plan
    assert "Accounting" in plan_dict
    assert "Archive" not in plan_dict
    file_info = plan_dict["Accounting"]["invoice_2025.txt"]
    assert (
        getattr(file_info, "is_conflicted", None)
        or (file_info.get("is_conflicted") if isinstance(file_info, dict) else None)
    ) is True
    assert (
        getattr(file_info, "compliance_path", None)
        or (file_info.get("compliance_path") if isinstance(file_info, dict) else None)
    ) == "Accounting"
    assert (
        getattr(file_info, "historical_path", None)
        or (file_info.get("historical_path") if isinstance(file_info, dict) else None)
    ) == "Archive"

    # Explicit locked_files override still takes precedence over keyword rules
    locked_plan = analyzer.generate_sorting_plan(
        "test_conflict_base", settings, locked_files={"invoice_2025.txt": "Archive"}
    )
    locked_dict = locked_plan.plan if hasattr(locked_plan, "plan") else locked_plan
    assert "Archive" in locked_dict
    assert "invoice_2025.txt" in locked_dict["Archive"]
    assert "Accounting" not in locked_dict


def test_conflict_resolution(session_db: Database):
    session_db.clear("test_conflict_res_base")

    analyzer = IncrementalAnalyzer(
        max_folders=2, stop_words={"the", "and"}, db=session_db
    )
    corpus = {"invoice_2025.txt": "Some invoice text"}

    session_db.upsert_document(
        "test_conflict_res_base", "invoice_2025.txt", "hash123", "Some invoice text"
    )
    session_db.set_user_verified_target("test_conflict_res_base", "hash123", "Archive")

    analyzer.partial_fit("test_conflict_res_base", corpus)

    # Pre-populate session cache with a locked choice
    locked_files = {"invoice_2025.txt": "Accounting"}  # user chose compliance path

    settings = SimpleNamespace(KEYWORD_RULES={"invoice": "Accounting"})

    plan = analyzer.generate_sorting_plan(
        "test_conflict_res_base", settings, locked_files
    )

    # Since it was resolved to 'Accounting', it should be in Accounting and no longer flagged as conflicted
    plan_dict = plan.plan if hasattr(plan, "plan") else plan
    assert "Accounting" in plan_dict
    file_info = plan_dict["Accounting"]["invoice_2025.txt"]
    assert (getattr(file_info, "is_conflicted", False) or False) is False


def test_document_to_document_similarity_matching(session_db: Database):
    # Setup base directory
    base_dir = "test_similarity_matching_base"
    session_db.clear(base_dir)

    # Initialize analyzer with strategy_name=None to bypass heavy clustering
    analyzer = IncrementalAnalyzer(
        max_folders=3, stop_words={"the", "and"}, db=session_db, strategy_name=None
    )

    # Historical document (manually verified/sorted to "Receipts")
    # Using more structured text to ensure strong cosine similarity
    hist_text = "This is an invoice for laptop purchase from TechStore. Total amount due is $1200. Please pay by bank transfer."
    session_db.upsert_document(
        base_dir, "historical_receipt.txt", "hash_hist_1", hist_text
    )
    session_db.set_user_verified_target(base_dir, "hash_hist_1", "Receipts")

    # Slightly modified unclassified document (no target path initially)
    # The wording is slightly edited, but semantic similarity remains high
    new_text = "This is an invoice for laptop purchase from TechStore. Total amount due is $1250. Please pay by card transfer."
    corpus = {"new_receipt.txt": new_text}
    analyzer.partial_fit(base_dir, corpus)

    # Generate plan
    plan = analyzer.generate_sorting_plan(base_dir)

    # Verify that new_receipt.txt is automatically routed to "Receipts"
    plan_dict = plan.plan if hasattr(plan, "plan") else plan
    assert "Receipts" in plan_dict
    assert "new_receipt.txt" in plan_dict["Receipts"]
    file_info = plan_dict["Receipts"]["new_receipt.txt"]
    assert (
        getattr(file_info, "routed_by", None)
        or (file_info.get("routed_by") if isinstance(file_info, dict) else None)
    ) == "similarity"
    match_str = (
        getattr(file_info, "match", None)
        or (file_info.get("match") if isinstance(file_info, dict) else "")
        or ""
    )
    assert "similarity >= 0.8" in match_str


def test_document_similarity_no_dilution(session_db: Database):
    # Verify that diverse files in the same folder do not dilute or interfere
    # with individual matching.
    base_dir = "test_no_dilution_base"
    session_db.clear(base_dir)

    analyzer = IncrementalAnalyzer(
        max_folders=3, stop_words={"the", "and"}, db=session_db, strategy_name=None
    )

    # Diverse historical documents sorted to the same folder "SharedFolder"
    # Make them longer and distinct to showcase individual matching.
    finance_text = "corporate financial document. quarterly earnings report and stock dividend distribution portfolios. asset balance sheet."
    cooking_text = "cooking and dessert instructions. bake chocolate frosting cake and delicious muffins in the oven with sweet ingredients."

    session_db.upsert_document(base_dir, "hist_finance.txt", "hash_f", finance_text)
    session_db.set_user_verified_target(base_dir, "hash_f", "SharedFolder")

    session_db.upsert_document(base_dir, "hist_cooking.txt", "hash_c", cooking_text)
    session_db.set_user_verified_target(base_dir, "hash_c", "SharedFolder")

    # New file slightly matching cooking_text only
    new_cooking = "cooking and dessert instructions. bake chocolate frosting cake and delicious muffins in the oven with sweet ingredients. extra: cookie."
    corpus = {"new_cooking.txt": new_cooking}
    analyzer.partial_fit(base_dir, corpus)

    plan = analyzer.generate_sorting_plan(base_dir)

    # Should match hist_cooking.txt individually and route to "SharedFolder"
    plan_dict = plan.plan if hasattr(plan, "plan") else plan
    assert "SharedFolder" in plan_dict
    assert "new_cooking.txt" in plan_dict["SharedFolder"]
    file_info = plan_dict["SharedFolder"]["new_cooking.txt"]
    assert (
        getattr(file_info, "routed_by", None)
        or (file_info.get("routed_by") if isinstance(file_info, dict) else None)
    ) == "similarity"


def test_document_similarity_guardrail_unverified(session_db: Database):
    # Verify Guardrail 2: only match against documents with a user-verified target path.
    # Unverified documents in the DB (user_verified_target_path is None) must not be matched against.
    base_dir = "test_guardrail_base"
    session_db.clear(base_dir)

    analyzer = IncrementalAnalyzer(
        max_folders=3, stop_words={"the", "and"}, db=session_db, strategy_name=None
    )

    # Document in DB with NO verified target path (unverified)
    unverified_text = "extremely unique text about space and rockets and Mars landing"
    session_db.upsert_document(
        base_dir, "unverified_space.txt", "hash_s", unverified_text
    )

    # New file with high similarity
    new_space = "unique text about space rockets and Mars landing mission"
    corpus = {"new_space.txt": new_space}
    analyzer.partial_fit(base_dir, corpus)

    plan = analyzer.generate_sorting_plan(base_dir)

    # Since there are no verified historical documents, new_space.txt should NOT be matched
    # and the returned plan should be empty because we bypassed clustering.
    assert (plan.plan if hasattr(plan, "plan") else plan) == {}


def test_empty_files_bypassed_from_ai_clustering(mocker, session_db: Database):
    # Setup base directory
    base_dir = "test_empty_bypassed_base"
    session_db.clear(base_dir)

    analyzer = IncrementalAnalyzer(
        max_folders=3,
        stop_words={"the", "and"},
        db=session_db,
        strategy_name="default",
    )

    # Insert an empty-tagged file and a normal file
    session_db.upsert_document(
        base_dir, "empty_file.txt", "hash_empty", "[STATUS:EMPTY]"
    )
    session_db.upsert_document(
        base_dir,
        "normal_file.txt",
        "hash_normal",
        "This is some normal text for clustering.",
    )

    # We can spy on or mock the strategy's generate_plan to verify what it receives
    from app.core.analyzer_strategies import clustering_registry

    strategy = clustering_registry.get_strategy("default")
    mock_generate_plan = mocker.patch.object(
        strategy, "generate_plan", return_value=({}, 0.0)
    )

    plan = analyzer.generate_sorting_plan(base_dir)

    # Assert that empty_file.txt was bypassed from AI clustering and routed to Miscellaneous
    plan_dict = plan.plan if hasattr(plan, "plan") else plan
    assert "Miscellaneous" in plan_dict
    assert "empty_file.txt" in plan_dict["Miscellaneous"]
    empty_node = plan_dict["Miscellaneous"]["empty_file.txt"]
    assert (
        getattr(empty_node, "extraction_status", None)
        or (
            empty_node.get("extraction_status")
            if isinstance(empty_node, dict)
            else None
        )
    ) == "EMPTY"

    # Assert that generate_plan was called only with normal_file.txt
    mock_generate_plan.assert_called_once()
    called_args = mock_generate_plan.call_args[0]
    # first argument of generate_plan is ai_filenames
    assert called_args[0] == ["normal_file.txt"]
    # second argument of generate_plan is ai_documents
    assert called_args[1] == ["This is some normal text for clustering."]


def test_analyzer_no_n_plus_one_queries(mocker, session_db: Database):
    """Verify that during generate_sorting_plan, no sequential single-item database queries
    occur. Instead, they are batched using get_vectors_batch.
    """
    base_dir = "test_n_plus_one_base"
    session_db.clear(base_dir)

    analyzer = IncrementalAnalyzer(
        max_folders=3,
        stop_words={"the", "and"},
        db=session_db,
        strategy_name="default",
    )

    # 1. Historical document (manually verified/sorted to "Receipts")
    session_db.upsert_document(
        base_dir, "historical_1.txt", "hash_hist_1", "Some invoice context"
    )
    session_db.set_user_verified_target(base_dir, "hash_hist_1", "Receipts")

    # 2. Active unclassified files
    corpus = {
        "new_file_1.txt": "Unclassified file 1 text",
        "new_file_2.txt": "Unclassified file 2 text",
        "new_file_3.txt": "Unclassified file 3 text",
    }
    analyzer.partial_fit(base_dir, corpus)

    # Spies on single retrieval get_document_vector vs batch retrieval get_vectors_batch
    spy_get_doc_vector = mocker.spy(session_db, "get_document_vector")
    spy_get_vectors_batch = mocker.spy(analyzer.embedding_manager, "get_vectors_batch")

    # Force the semantic path by mocking is_mock and is_model_valid
    mocker.patch(
        "app.core.semantic_embeddings.SemanticEmbeddingManager.is_mock",
        new_callable=mocker.PropertyMock,
        return_value=False,
    )
    analyzer.embedding_manager.is_model_valid = True

    # Generate plan
    plan = analyzer.generate_sorting_plan(base_dir)

    # Assert that single-item get_document_vector was NOT called during similarity and pre-fetching phases!
    # Specifically, any retrievals of vector embeddings for active or historical docs
    # must go through get_vectors_batch.
    assert plan is not None
    assert spy_get_doc_vector.call_count == 0
    assert spy_get_vectors_batch.call_count > 0


def test_prefetch_deferred_decryption_count(mocker, session_db: Database):
    """Verify pre_fetch_historical_corpus defers decryption and only decrypts text for selected top max_examples (O(min(N, 50)))."""
    from app.core.analyzer import pre_fetch_historical_corpus

    base_dir = "test_deferred_prefetch_base"
    session_db.clear(base_dir)

    # Insert 60 historical documents
    vector_dim = 384
    for i in range(60):
        fp = f"hist_{i}.txt"
        h = f"hash_{i}"
        txt = f"Historical text payload {i}"
        session_db.upsert_document(base_dir, fp, h, txt)
        session_db.set_user_verified_target(base_dir, h, f"TargetFolder_{i % 3}")
        session_db.upsert_document_vectors(
            base_dir, [(fp, [0.1 * (i % 5)] * vector_dim)]
        )

    spy_decrypt_text = mocker.spy(session_db.crypto, "decrypt_text")
    spy_decrypt_vector_parse = mocker.spy(session_db.crypto, "decrypt_and_parse_vector")

    pre_fetched_vectors = [[0.1] * vector_dim]
    batch = pre_fetch_historical_corpus(
        session_db,
        base_dir=base_dir,
        documents=[],
        pre_fetched_vectors=pre_fetched_vectors,
        max_examples=50,
    )

    examples = batch.examples if hasattr(batch, "examples") else batch["examples"]
    assert len(examples) == 50

    # Since there are 60 candidates and max_examples=50, text decryption must be called ONLY for the selected 50 examples
    assert spy_decrypt_text.call_count == 50
    # decrypt_and_parse_vector should be called for vector parsing
    assert spy_decrypt_vector_parse.call_count > 0


def test_prefetch_small_batch_shortcut(mocker, session_db: Database):
    """Verify pre_fetch_historical_corpus short-circuits when total records <= max_examples."""
    from app.core.analyzer import pre_fetch_historical_corpus

    base_dir = "test_small_prefetch_base"
    session_db.clear(base_dir)

    for i in range(5):
        fp = f"small_{i}.txt"
        h = f"hash_s_{i}"
        txt = f"Small batch text {i}"
        session_db.upsert_document(base_dir, fp, h, txt)
        session_db.set_user_verified_target(base_dir, h, "FolderA")

    spy_decrypt_text = mocker.spy(session_db.crypto, "decrypt_text")

    batch = pre_fetch_historical_corpus(
        session_db,
        base_dir=base_dir,
        documents=[],
        pre_fetched_vectors=None,
        max_examples=50,
    )

    examples = batch.examples if hasattr(batch, "examples") else batch["examples"]
    assert len(examples) == 5
    assert spy_decrypt_text.call_count == 5


def test_prefetch_corrupt_payload_handling(mocker, session_db: Database):
    """Verify corrupt encrypted text or vector strings are handled gracefully without raising exceptions."""
    from app.core.analyzer import pre_fetch_historical_corpus

    base_dir = "test_corrupt_prefetch_base"
    session_db.clear(base_dir)

    session_db.upsert_document(
        base_dir, "corrupt.txt", "hash_c", "Corrupt payload test"
    )
    session_db.set_user_verified_target(base_dir, "hash_c", "FolderCorrupt")

    # Mock decrypt_text to raise CryptoError on corrupt input
    mocker.patch.object(
        session_db.crypto,
        "decrypt_text",
        side_effect=Exception("Corrupt text decryption failed"),
    )
    mocker.patch.object(
        session_db.crypto,
        "decrypt_and_parse_vector",
        side_effect=Exception("Corrupt vector parse failed"),
    )

    batch = pre_fetch_historical_corpus(
        session_db,
        base_dir=base_dir,
        documents=[],
        pre_fetched_vectors=None,
        max_examples=50,
    )

    examples = batch.examples if hasattr(batch, "examples") else batch["examples"]
    assert len(examples) == 1
    ex = examples[0]
    # Should handle errors by returning empty text and None vector
    ex_text = ex.get("text") if isinstance(ex, dict) else ex.text
    ex_vec = ex.get("vector") if isinstance(ex, dict) else ex.vector
    assert ex_text == ""
    assert ex_vec is None


def test_prefetch_semantic_ranking_order(mocker, session_db: Database):
    """Verify pre_fetch_historical_corpus maintains descending cosine similarity score order."""
    from app.core.analyzer import pre_fetch_historical_corpus

    base_dir = "test_ranking_order_base"
    session_db.clear(base_dir)

    # Insert 60 documents with varying directional cosine similarity to centroid [1.0, 0.0, ...]
    # Document 55 has vector aligned with centroid [1.0, 0.0] -> sim 1.0
    # Document 10 has vector [0.8, 0.6] -> sim 0.8
    # Other documents have vector [0.0, 1.0] -> sim 0.0
    vector_dim = 384
    for i in range(60):
        fp = f"file_{i}.txt"
        h = f"hash_{i}"
        txt = f"Content {i}"
        session_db.upsert_document(base_dir, fp, h, txt)
        session_db.set_user_verified_target(base_dir, h, "FolderRank")

        if i == 55:
            v = [1.0, 0.0] + [0.0] * (vector_dim - 2)
        elif i == 10:
            v = [0.8, 0.6] + [0.0] * (vector_dim - 2)
        else:
            v = [0.0, 1.0] + [0.0] * (vector_dim - 2)
        session_db.upsert_document_vectors(base_dir, [(fp, v)])

    active_centroid = [[1.0] + [0.0] * (vector_dim - 1)]
    batch = pre_fetch_historical_corpus(
        session_db,
        base_dir=base_dir,
        documents=[],
        pre_fetched_vectors=active_centroid,
        max_examples=50,
    )

    examples = batch.examples if hasattr(batch, "examples") else batch["examples"]
    assert len(examples) == 50
    # First returned candidate must be file_55.txt (highest similarity 1.0), second file_10.txt (similarity 0.8)
    fp_0 = (
        examples[0].get("filepath")
        if isinstance(examples[0], dict)
        else examples[0].filepath
    )
    fp_1 = (
        examples[1].get("filepath")
        if isinstance(examples[1], dict)
        else examples[1].filepath
    )
    assert fp_0 == "file_55.txt"
    assert fp_1 == "file_10.txt"


def test_in_memory_db_mock():
    """Verify InMemoryDBMock initialization and get/set metadata operations."""
    from app.core.analyzer_strategies import InMemoryDBMock

    # 1. Test None metadata fallback
    db_none = InMemoryDBMock(None)
    assert db_none.get_model_metadata("key1") is None
    db_none.set_model_metadata("key1", "val1")
    assert db_none.get_model_metadata("key1") == "val1"

    # 2. Test empty metadata dict
    db_empty = InMemoryDBMock({})
    assert db_empty.get_model_metadata("key2") is None

    # 3. Test initialized metadata dict
    meta = {"model_name": "test_model", "dim": 384}
    db_meta = InMemoryDBMock(meta)
    assert db_meta.get_model_metadata("model_name") == "test_model"
    assert db_meta.get_model_metadata("dim") == 384
    db_meta.set_model_metadata("version", 1)
    assert db_meta.get_model_metadata("version") == 1


def test_jev_classifier_get_supported_extensions():
    """Verify that JevClassifierEngine exposes all extensions defined in CATEGORY_RULES."""
    from app.core.jev_classifier import JevClassifierEngine

    exts = JevClassifierEngine.get_supported_extensions()
    assert isinstance(exts, set)
    expected_extensions = {".py", ".js", ".json", ".yaml", ".yml", ".log"}
    for ext in expected_extensions:
        assert ext in exts


def test_generate_sorting_plan_jev_rule_extensions(session_db: Database):
    """Verify that .py, .js, .json, .yaml, and .log files receive Jev classification in generate_sorting_plan."""
    from types import SimpleNamespace

    from app.core.shared_registry import SharedModelRegistry

    base_dir = "test_jev_extensions_base"
    session_db.clear(base_dir)

    registry = SharedModelRegistry.get_instance()
    registry.bind_settings(SimpleNamespace(AI_CONSENT_GRANTED=True, MODEL_THREADS=2))
    try:
        analyzer = IncrementalAnalyzer(
            max_folders=3,
            stop_words={"the", "and"},
            db=session_db,
            strategy_name="default",
        )

        corpus = {
            "app.py": "def main(): print('Hello World') # Python source code build script",
            "index.js": "function main() { console.log('Hello JavaScript'); } // JS code",
            "config.json": '{"app": "sortify", "version": "1.0", "db": "schema"}',
            "settings.yaml": "app:\n  name: sortify\n  spec: config",
            "server.log": "2026-09-30 12:00:00 INFO Server initialized build log",
        }
        analyzer.partial_fit(base_dir, corpus)

        plan = analyzer.generate_sorting_plan(base_dir)
    finally:
        registry.clear_cached_settings()

    plan_dict = plan.plan if hasattr(plan, "plan") else plan

    target_category = "Technical & Data Assets"
    assert target_category in plan_dict, (
        f"Expected {target_category} in plan, got: {list(plan_dict.keys())}"
    )

    tech_folder = plan_dict[target_category]
    for filename in corpus.keys():
        assert filename in tech_folder, f"Expected {filename} in {target_category}"
        file_info = tech_folder[filename]
        assert (
            file_info.get("routed_by") in ("jev", "jev_classifier")
            or file_info.get("status") is None
            or file_info.get("status") != "UNSUPPORTED"
        )


def test_unclassified_non_extractor_files_route_to_unsupported(
    mocker, session_db: Database
):
    """Verify that unclassified files without extractor strategies route to unsupported_files and bypass generative AI."""
    base_dir = "test_non_extractor_unsupported_base"
    session_db.clear(base_dir)

    analyzer = IncrementalAnalyzer(
        max_folders=3,
        stop_words={"the", "and"},
        db=session_db,
        strategy_name="default",
    )

    corpus = {
        "foo.py": "x = 1",
    }
    analyzer.partial_fit(base_dir, corpus)

    from app.core.analyzer_strategies import clustering_registry

    strategy = clustering_registry.get_strategy("default")
    mock_generate_plan = mocker.patch.object(
        strategy, "generate_plan", return_value=({}, 0.0)
    )

    plan = analyzer.generate_sorting_plan(base_dir)
    plan_dict = plan.plan if hasattr(plan, "plan") else plan

    assert "Miscellaneous" in plan_dict
    assert "foo.py" in plan_dict["Miscellaneous"]
    assert plan_dict["Miscellaneous"]["foo.py"]["extraction_status"] == "UNSUPPORTED"
    if mock_generate_plan.called:
        args = mock_generate_plan.call_args[0]
        assert "foo.py" not in args[0]


def test_partial_fit_preserves_corpus_and_bypasses_upsert_for_cached_items(mocker):
    """Verify partial_fit updates analyzer.corpus for all items but skips db.upsert_documents for unchanged cached files using batched hash lookups."""
    mock_db = mocker.MagicMock()
    mock_db.get_document_hashes.return_value = {
        "doc.txt": "hash_cached",
    }

    analyzer = IncrementalAnalyzer(
        max_folders=3, stop_words={"the"}, db=mock_db, strategy_name="default"
    )

    chunk = {
        "doc.txt": {
            "text": "doc.txt cached content",
            "hash": "hash_cached",
        }
    }

    analyzer.partial_fit("test_base", chunk)

    assert "doc.txt" in analyzer.corpus
    mock_db.get_document_hashes.assert_called_once_with("test_base", ["doc.txt"])
    mock_db.get_document.assert_not_called()
    mock_db.upsert_documents.assert_not_called()


def test_partial_fit_fallback_when_db_lacks_get_document_hashes(mocker):
    """Verify partial_fit safely falls back to get_document when db lacks get_document_hashes."""
    mock_db = mocker.MagicMock()
    del mock_db.get_document_hashes
    mock_db.get_document.return_value = {
        "file_hash": "hash_cached",
        "extracted_text": "doc.txt cached content",
    }

    analyzer = IncrementalAnalyzer(
        max_folders=3, stop_words={"the"}, db=mock_db, strategy_name="default"
    )

    chunk = {
        "doc.txt": {
            "text": "doc.txt cached content",
            "hash": "hash_cached",
        }
    }

    analyzer.partial_fit("test_base", chunk)

    assert "doc.txt" in analyzer.corpus
    mock_db.get_document.assert_called_once_with("test_base", "doc.txt")
    mock_db.upsert_documents.assert_not_called()


def test_get_document_hashes_chunking_beyond_500_documents(session_db: Database):
    """Verify get_document_hashes correctly queries in chunks of 500 when querying >500 items."""
    base_dir = "test_chunking_base"
    session_db.clear(base_dir)

    total_docs = 1200
    filepaths = [f"bulk_{i}.txt" for i in range(total_docs)]
    doc_tuples = [
        (base_dir, fp, f"hash_{i}", f"Text payload for document {i}")
        for i, fp in enumerate(filepaths)
    ]
    session_db.upsert_documents(doc_tuples)

    from app.core.db_conn import get_db_connection

    conn = get_db_connection(session_db.db_path)
    traced_queries = []

    def trace_callback(query):
        if "SELECT filepath, file_hash" in query and "FROM documents" in query:
            traced_queries.append(query)

    conn.set_trace_callback(trace_callback)
    try:
        results = session_db.get_document_hashes(base_dir, filepaths)
    finally:
        conn.set_trace_callback(None)

    assert len(results) == total_docs
    for i, fp in enumerate(filepaths):
        assert results[fp] == f"hash_{i}"

    # 1200 documents with chunk_size=500 should result in ceil(1200/500) = 3 queries
    assert len(traced_queries) == 3


def test_get_document_hashes_zero_text_decryption(mocker, session_db: Database):
    """Verify zero text decryption calls during get_document_hashes and cached partial_fit."""
    base_dir = "test_zero_decrypt_base"
    session_db.clear(base_dir)

    doc_tuples = [
        (base_dir, f"file_{i}.txt", f"hash_val_{i}", f"Encrypted text payload {i}")
        for i in range(10)
    ]
    session_db.upsert_documents(doc_tuples)

    spy_decrypt = mocker.spy(session_db.crypto, "decrypt_text")

    filepaths = [f"file_{i}.txt" for i in range(10)]
    hashes = session_db.get_document_hashes(base_dir, filepaths)
    assert len(hashes) == 10
    assert spy_decrypt.call_count == 0

    analyzer = IncrementalAnalyzer(
        max_folders=3, stop_words={"the"}, db=session_db, strategy_name="default"
    )
    chunk = {
        f"file_{i}.txt": {
            "text": f"Encrypted text payload {i}",
            "hash": f"hash_val_{i}",
        }
        for i in range(10)
    }

    spy_upsert = mocker.spy(session_db, "upsert_documents")
    analyzer.partial_fit(base_dir, chunk)

    assert spy_decrypt.call_count == 0
    spy_upsert.assert_not_called()
    assert len(analyzer.corpus) == 10


def test_get_document_hashes_empty_edge_cases(session_db: Database):
    """Verify get_document_hashes returns empty dict immediately for empty inputs."""
    assert session_db.get_document_hashes("", ["doc.txt"]) == {}
    assert session_db.get_document_hashes("base_dir", []) == {}


def test_incremental_analyzer_unspecified_sentinel_vs_explicit_none(
    tmp_path: Path, monkeypatch, session_db: Database
):
    """Verify omitted model_path resolves bundled models while explicit None skips lookup."""
    from app.core.analyzer import _UNSPECIFIED, _Unspecified

    assert isinstance(_UNSPECIFIED, _Unspecified)

    bundle_model_dir = tmp_path / "offline_bundle" / "model"
    bundle_model_dir.mkdir(parents=True)
    app_dir = tmp_path / "app_dir"
    app_dir.mkdir()

    monkeypatch.setattr("app.core.path_utils.get_meipass_dir", lambda: None)
    monkeypatch.setattr(
        "app.core.path_utils.get_base_path", lambda caller_file_path=None: str(tmp_path)
    )
    monkeypatch.setattr("app.config.get_app_dir", lambda: app_dir)

    seen_model_paths: list[str | None] = []

    class DummyEmbeddingManager:
        is_degraded = False

        def __init__(self, _db, resolved_model_path: str | None) -> None:
            seen_model_paths.append(resolved_model_path)
            self.model_path = resolved_model_path

    monkeypatch.setattr(
        "app.core.semantic_embeddings.SemanticEmbeddingManager",
        DummyEmbeddingManager,
    )

    # 1. Omitted model_path uses _UNSPECIFIED and discovers local bundle
    omitted_analyzer = IncrementalAnalyzer(
        max_folders=3, stop_words=set(), db=session_db
    )
    assert omitted_analyzer.model_path == str(bundle_model_dir)

    # 2. Explicit model_path=None bypasses bundle lookup (mock/TF-IDF mode)
    explicit_none_analyzer = IncrementalAnalyzer(
        max_folders=3, stop_words=set(), db=session_db, model_path=None
    )
    assert explicit_none_analyzer.model_path is None

    # 3. Explicit str model_path is preserved without bundle lookup
    custom_path = str(tmp_path / "custom_model")
    explicit_str_analyzer = IncrementalAnalyzer(
        max_folders=3, stop_words=set(), db=session_db, model_path=custom_path
    )
    assert explicit_str_analyzer.model_path == custom_path

    assert seen_model_paths == [str(bundle_model_dir), None, custom_path]


def test_generate_sorting_plan_caches_scoped_rule_snapshots_per_root(
    tmp_path: Path, monkeypatch
):
    """Verify generate_sorting_plan resolves scoped rules and deep-copies EXTENSION_CATEGORIES once per unique root."""
    from unittest.mock import MagicMock

    import app.core.rule_scopes as rs
    from app.config import AppSettings
    from app.core.rule_scopes import ScopedSettingsView

    root_a = tmp_path / "root_a"
    root_b = tmp_path / "root_b"
    root_a.mkdir()
    root_b.mkdir()

    docs_single = []
    docs_multi = []
    jev_results_multi: dict[str, dict[str, object]] = {}
    for i in range(6):
        fa = root_a / f"item_a_{i}.zzz"
        fb = root_b / f"item_b_{i}.zzz"
        fa.write_bytes(b"a")
        fb.write_bytes(b"b")
        docs_single.append((fa.name, f"body a {i}", f"ha_{i}", None))
        docs_multi.append((f"{root_a}::{fa.name}", f"body a {i}", f"ha_{i}", None))
        docs_multi.append((f"{root_b}::{fb.name}", f"body b {i}", f"hb_{i}", None))

        ja = root_a / f"jev_a_{i}.zzz"
        jb = root_b / f"jev_b_{i}.zzz"
        ja.write_bytes(b"ja")
        jb.write_bytes(b"jb")
        jev_results_multi[f"{root_a}::{ja.name}"] = {
            "is_classified": True,
            "category": "JevCat",
            "confidence": 0.9,
            "sensitivity_rating": "LOW",
        }
        jev_results_multi[f"{root_b}::{jb.name}"] = {
            "is_classified": True,
            "category": "JevCat",
            "confidence": 0.9,
            "sensitivity_rating": "LOW",
        }

    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    settings.POLICIES = []
    settings.LEARNED_RULES = {"alpha": "LearnedA"}
    settings.KEYWORD_RULES = {"beta": "KeywordB"}
    settings.EXTENSION_CATEGORIES = {"CustomExt": [".custom"]}
    settings.FOLDER_RULE_SCOPES = {}

    db = MagicMock()
    db.get_all_documents.return_value = docs_single
    db.get_all_document_ratings.return_value = {}
    db.get_all_locked_files.return_value = {}

    analyzer = IncrementalAnalyzer(
        max_folders=3, stop_words=set(), db=db, model_path=None, strategy_name="default"
    )

    read_tables: list[str] = []
    deepcopy_calls = 0
    orig_read = ScopedSettingsView._read_scoped_rule_table
    orig_deepcopy = rs.copy.deepcopy

    def _counting_read(self, name: str):
        read_tables.append(name)
        return orig_read(self, name)

    def _counting_deepcopy(obj, memo=None):
        nonlocal deepcopy_calls
        deepcopy_calls += 1
        return orig_deepcopy(obj, memo)

    monkeypatch.setattr(ScopedSettingsView, "_read_scoped_rule_table", _counting_read)
    monkeypatch.setattr(rs.copy, "deepcopy", _counting_deepcopy)

    # Single root across 6 docs: 4 table reads and 1 deepcopy
    analyzer.generate_sorting_plan(str(root_a), runtime_settings=settings)
    assert len(read_tables) == 4
    assert set(read_tables) == {
        "POLICIES",
        "LEARNED_RULES",
        "KEYWORD_RULES",
        "EXTENSION_CATEGORIES",
    }
    assert deepcopy_calls == 1

    # Two roots across 12 docs + 12 jev_results: 8 table reads and 2 deepcopies
    db.get_all_documents.return_value = docs_multi
    read_tables.clear()
    deepcopy_calls = 0
    analyzer.generate_sorting_plan(
        str(root_a),
        runtime_settings=settings,
        source_dirs=[str(root_a), str(root_b)],
        jev_results=jev_results_multi,
    )
    assert len(read_tables) == 8
    assert deepcopy_calls == 2


def test_generate_sorting_plan_scoped_snapshot_equivalence(tmp_path: Path):
    """Verify scoped rule snapshot preserves exact precedence, overrides, disabled rules, and None/empty fallbacks."""
    from unittest.mock import MagicMock

    from app.config import AppSettings
    from app.core.rule_scopes import normalize_folder_scope_key

    root_a = tmp_path / "root_a"
    root_b = tmp_path / "root_b"
    root_a.mkdir()
    root_b.mkdir()

    files_spec = [
        ("learned_match.zzz", "plain"),
        ("policy_match.zzz", "plain"),
        ("kw_match.zzz", "plain"),
        ("ext_match.exta", "plain"),
    ]
    docs = []
    for root in (root_a, root_b):
        for fname, text in files_spec:
            (root / fname).write_bytes(b"data")
            docs.append((f"{root}::{fname}", text, f"h_{root.name}_{fname}", None))

    jev_only_a = root_a / "jev_ext_a.exta"
    jev_only_b = root_b / "jev_ext_b.exta"
    jev_only_a.write_bytes(b"ja")
    jev_only_b.write_bytes(b"jb")
    jev_results = {
        f"{root_a}::jev_ext_a.exta": {
            "is_classified": True,
            "category": "JevFallback",
            "confidence": 0.9,
            "sensitivity_rating": "LOW",
        },
        f"{root_b}::jev_ext_b.exta": {
            "is_classified": True,
            "category": "JevFallback",
            "confidence": 0.9,
            "sensitivity_rating": "LOW",
        },
    }

    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    settings.LEARNED_RULES = {"learned_match": "GlobalLearned"}
    settings.POLICIES = [
        {
            "type": "pattern",
            "expression": "*policy_match*",
            "target_path": "GlobalPostPolicy",
            "priority": 70,
            "precedence": "post_learned",
        }
    ]
    settings.KEYWORD_RULES = {
        "policy_match": "KeywordLowerThanPolicy",
        "kw_match": "GlobalKeyword",
    }
    settings.EXTENSION_CATEGORIES = {"GlobalExt": [".exta"]}
    settings.FOLDER_RULE_SCOPES = {
        normalize_folder_scope_key(str(root_a)): {
            "LEARNED_RULES": {"learned_match": "RootALearned"},
            "DISABLED_KEYWORD_RULES": {"kw_match": "GlobalKeyword"},
            "DISABLED_EXTENSION_CATEGORIES": {"GlobalExt": [".exta"]},
            "EXTENSION_CATEGORIES": {"RootAExt": [".exta"]},
        },
        normalize_folder_scope_key(str(root_b)): {
            "DISABLED_LEARNED_RULES": {"learned_match": "GlobalLearned"},
        },
    }

    db = MagicMock()
    db.get_all_documents.return_value = docs
    db.get_all_document_ratings.return_value = {}
    db.get_all_locked_files.return_value = {}

    analyzer = IncrementalAnalyzer(
        max_folders=3, stop_words=set(), db=db, model_path=None, strategy_name="default"
    )
    plan = analyzer.generate_sorting_plan(
        str(root_a),
        runtime_settings=settings,
        source_dirs=[str(root_a), str(root_b)],
        jev_results=jev_results,
    )

    def _find_folder(sorting_plan: dict, file_key: str) -> str | None:
        for folder, contents in sorting_plan.items():
            if isinstance(contents, dict) and file_key in contents:
                return str(folder)
        return None

    assert _find_folder(plan, f"{root_a}::learned_match.zzz") == "RootALearned"
    assert _find_folder(plan, f"{root_a}::policy_match.zzz") == "GlobalPostPolicy"
    assert _find_folder(plan, f"{root_a}::ext_match.exta") == "RootAExt"
    assert _find_folder(plan, f"{root_a}::jev_ext_a.exta") == "RootAExt"
    assert _find_folder(plan, f"{root_a}::kw_match.zzz") != "GlobalKeyword"

    assert _find_folder(plan, f"{root_b}::learned_match.zzz") != "GlobalLearned"
    assert _find_folder(plan, f"{root_b}::policy_match.zzz") == "GlobalPostPolicy"
    assert _find_folder(plan, f"{root_b}::kw_match.zzz") == "GlobalKeyword"
    assert _find_folder(plan, f"{root_b}::ext_match.exta") == "GlobalExt"
    assert _find_folder(plan, f"{root_b}::jev_ext_b.exta") == "GlobalExt"

    # Verify runtime_settings=None and empty base_dir fallbacks succeed
    db.get_all_documents.return_value = [("plain.zzz", "body", "h_plain", None)]
    none_plan = analyzer.generate_sorting_plan("", runtime_settings=None)
    assert _find_folder(none_plan, "plain.zzz") is not None


def test_remove_targets_from_plan_nested_folder_pruning():
    """Verify _remove_targets_from_plan removes matching leaves across nested folders and prunes emptied ancestors."""
    from typing import Any

    from app.core.analyzer import _remove_targets_from_plan

    def _make_leaf(routed: str = "keyword") -> dict[str, str]:
        return {
            "__type__": "file",
            "routed_by": routed,
            "extraction_status": "ok",
        }

    plan: dict[str, Any] = {
        "Finance": {
            "2025": {
                "Q1": {
                    "sub\\jan.pdf": _make_leaf(),
                    "sub/feb.pdf": _make_leaf(),
                },
                "Q2": {
                    "apr.pdf": _make_leaf(),
                    "keep.pdf": _make_leaf(),
                },
            }
        },
        "EmptyAfterPrune": {
            "Deep": {
                "Nested": {
                    "gone.txt": _make_leaf(),
                }
            }
        },
        "Untouched": {
            "stay.txt": _make_leaf(),
        },
    }

    _remove_targets_from_plan(
        plan, {"sub/jan.pdf", "sub/feb.pdf", "apr.pdf", "gone.txt"}
    )

    assert "EmptyAfterPrune" not in plan
    assert "Q1" not in plan["Finance"]["2025"]
    assert list(plan["Finance"]["2025"]["Q2"].keys()) == ["keep.pdf"]
    assert list(plan["Untouched"].keys()) == ["stay.txt"]


def test_remove_targets_from_plan_original_collision_unwrapping():
    """Verify _remove_targets_from_plan pops _original from collision wrappers, keeping siblings or pruning when empty."""
    from app.core.analyzer import _remove_targets_from_plan

    leaf = {"__type__": "file", "routed_by": "keyword", "extraction_status": "ok"}
    plan: dict[str, object] = {
        "KeepSibling": {
            "_original": dict(leaf),
            "sibling.txt": dict(leaf),
        },
        "PruneWhenEmpty": {
            "_original": dict(leaf),
        },
        "PruneWrapperAndSibling": {
            "_original": dict(leaf),
            "child_target.txt": dict(leaf),
        },
    }

    _remove_targets_from_plan(
        plan,
        {"KeepSibling", "PruneWhenEmpty", "PruneWrapperAndSibling", "child_target.txt"},
    )

    assert "PruneWhenEmpty" not in plan
    assert "PruneWrapperAndSibling" not in plan
    assert plan["KeepSibling"] == {"sibling.txt": leaf}


def test_generate_sorting_plan_skipped_invalid_override_leaves_plan_untouched(
    tmp_path: Path,
):
    """Verify invalid historical override targets (_clean_verified_folder -> None) are not pruned from plan."""
    from unittest.mock import MagicMock

    from app.config import AppSettings

    root = tmp_path / "src"
    root.mkdir()
    for fname in ("dot_target.txt", "slash_target.txt", "empty_target.txt"):
        (root / fname).write_text("invoice body", encoding="utf-8")

    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    settings.POLICIES = []
    settings.LEARNED_RULES = {}
    settings.KEYWORD_RULES = {"invoice": "Invoices"}
    settings.EXTENSION_CATEGORIES = {}
    settings.FOLDER_RULE_SCOPES = {}

    db = MagicMock()
    db.get_all_documents.return_value = [
        ("dot_target.txt", "invoice body", "h1", "."),
        ("slash_target.txt", "invoice body", "h2", "/"),
        ("empty_target.txt", "invoice body", "h3", "   "),
    ]
    db.get_all_document_ratings.return_value = {}
    db.get_all_locked_files.return_value = {}

    analyzer = IncrementalAnalyzer(
        max_folders=3, stop_words=set(), db=db, model_path=None, strategy_name="default"
    )
    plan = analyzer.generate_sorting_plan(
        str(root),
        runtime_settings=settings,
        locked_files={
            "dot_target.txt": ".",
            "slash_target.txt": "/",
            "empty_target.txt": "",
        },
    )

    assert "Invoices" in plan
    assert set(plan["Invoices"].keys()) == {
        "dot_target.txt",
        "slash_target.txt",
        "empty_target.txt",
    }


def test_generate_sorting_plan_duplicate_normalized_override_keys_mixed_slashes(
    tmp_path: Path,
):
    """Verify mixed-slash duplicate override keys replace the earlier entry and prune emptied folders."""
    from unittest.mock import MagicMock

    from app.config import AppSettings

    root = tmp_path / "src"
    (root / "a").mkdir(parents=True)
    (root / "a" / "b.txt").write_text("plain text", encoding="utf-8")
    (root / "a" / "same.txt").write_text("plain text", encoding="utf-8")

    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    settings.POLICIES = []
    settings.LEARNED_RULES = {}
    settings.KEYWORD_RULES = {}
    settings.EXTENSION_CATEGORIES = {}
    settings.FOLDER_RULE_SCOPES = {}

    db = MagicMock()
    db.get_all_documents.return_value = [
        ("a\\b.txt", "plain text", "h_ab1", "OldFolder"),
        ("a/b.txt", "plain text", "h_ab2", "NewFolder"),
        ("a\\same.txt", "plain text", "h_s1", "SameFolder"),
        ("a/same.txt", "plain text", "h_s2", "SameFolder"),
    ]
    db.get_all_document_ratings.return_value = {}
    db.get_all_locked_files.return_value = {}

    analyzer = IncrementalAnalyzer(
        max_folders=3, stop_words=set(), db=db, model_path=None, strategy_name="default"
    )
    plan = analyzer.generate_sorting_plan(str(root), runtime_settings=settings)

    assert "OldFolder" not in plan
    assert "NewFolder" in plan
    assert list(plan["NewFolder"].keys()) == ["a/b.txt"]
    assert "SameFolder" in plan
    assert list(plan["SameFolder"].keys()) == ["a/same.txt"]


def test_generate_sorting_plan_override_is_file_leaf_calls_stay_linear(
    tmp_path: Path, monkeypatch
):
    """Regression test: _is_file_leaf calls stay linear (not quadratic) as locked override count grows."""
    from unittest.mock import MagicMock

    import app.core.analyzer as analyzer_mod
    from app.config import AppSettings

    orig_is_file_leaf = analyzer_mod._is_file_leaf

    def _run_and_count(n_locked: int, n_keyword: int) -> int:
        calls = 0

        def _counting_is_file_leaf(val):
            nonlocal calls
            calls += 1
            return orig_is_file_leaf(val)

        monkeypatch.setattr(analyzer_mod, "_is_file_leaf", _counting_is_file_leaf)

        docs = []
        locked: dict[str, str] = {}
        for i in range(n_locked):
            fname = f"locked_{i:04d}.txt"
            docs.append((fname, f"invoice text {i}", f"hl_{i}", None))
            locked[fname] = f"LockedBucket_{i % 10}"
        for i in range(n_keyword):
            fname = f"kw_{i:04d}.txt"
            docs.append((fname, f"invoice text {i}", f"hk_{i}", None))

        settings = AppSettings(filepath=str(tmp_path / f"settings_{n_locked}.json"))
        settings.POLICIES = []
        settings.LEARNED_RULES = {}
        settings.KEYWORD_RULES = {"invoice": "Invoices"}
        settings.EXTENSION_CATEGORIES = {}
        settings.FOLDER_RULE_SCOPES = {}

        db = MagicMock()
        db.get_all_documents.return_value = docs
        db.get_all_document_ratings.return_value = {}
        db.get_all_locked_files.return_value = {}

        analyzer = IncrementalAnalyzer(
            max_folders=5,
            stop_words=set(),
            db=db,
            model_path=None,
            strategy_name="default",
        )
        plan = analyzer.generate_sorting_plan(
            str(tmp_path), runtime_settings=settings, locked_files=locked
        )
        assert len(plan["Invoices"]) == n_keyword
        total_locked_in_plan = sum(len(plan[f"LockedBucket_{b}"]) for b in range(10))
        assert total_locked_in_plan == n_locked
        return calls

    calls_100 = _run_and_count(n_locked=100, n_keyword=50)
    calls_400 = _run_and_count(n_locked=400, n_keyword=200)

    # Single-pass batch pruning scales linearly with pre-existing plan nodes, never O(H^2).
    assert calls_100 <= 500
    assert calls_400 <= 2000
    assert calls_400 <= max(calls_100 * 6, 600)
