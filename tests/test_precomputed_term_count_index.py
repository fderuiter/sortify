"""Regression tests for single-pass sanitization and precomputed term-count subset TF-IDF."""

from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock, patch

import numpy as np
import pytest
from sklearn.feature_extraction.text import TfidfVectorizer

from smart_autosorter.core import analyzer_strategies, text_utils
from smart_autosorter.core.analyzer import SortingPlan
from smart_autosorter.core.analyzer_strategies import (
    GenerativeNamingStrategy,
    RecursiveKMeansStrategy,
    _DocumentTermCountIndex,
    _execute_worker_clustering_request,
    _numpy_tfidf_fit_transform,
)
from tests.synthetic_secrets import make_stripe_key


def _make_multilevel_corpus(n_docs: int = 48) -> tuple[list[str], list[str]]:
    """Build a deterministic multi-topic corpus that triggers multi-level recursive splits."""
    topics = [
        "finance quarterly invoice ledger payroll audit tax statement",
        "engineering python compiler runtime memory allocator benchmark",
        "medical clinical patient diagnosis cardiology prescription chart",
        "legal contract agreement indemnity arbitration compliance clause",
    ]
    subtopics = [
        "alpha summary draft review",
        "beta archive final signed",
        "gamma appendix metrics table",
    ]
    filenames = [f"doc_{i:03d}.txt" for i in range(n_docs)]
    documents = [
        f"{topics[i % len(topics)]} {subtopics[(i // len(topics)) % len(subtopics)]} item{i}"
        for i in range(n_docs)
    ]
    return filenames, documents


def _collect_leaves(node: Any) -> dict[str, dict[str, Any]]:
    """Extract all leaf file metadata dicts from a SortingPlan or nested plan dict."""
    curr = node.plan if isinstance(node, SortingPlan) else node
    leaves: dict[str, dict[str, Any]] = {}
    for key, val in curr.items():
        if isinstance(val, dict) and val.get("__type__") == "file":
            leaves[key] = val
        elif isinstance(val, dict):
            leaves.update(_collect_leaves(val))
    return leaves


@pytest.mark.parametrize("use_numpy_fast_path", [False, True])
def test_multilevel_clustering_sanitizes_once_per_doc_and_avoids_tfidf_refits(
    monkeypatch: pytest.MonkeyPatch,
    use_numpy_fast_path: bool,
) -> None:
    """Multi-level clustering calls sanitize_text & sanitize_secret_patterns <= 1x/doc and avoids TF-IDF refits."""
    filenames, documents = _make_multilevel_corpus(48)
    stop_words = {"the", "and", "for", "with"}

    sanitize_text_calls = 0
    doc_secret_calls = 0
    orig_sanitize_text = text_utils.sanitize_text
    orig_sanitize_secret = text_utils.sanitize_secret_patterns
    doc_set = set(documents)

    def _counting_sanitize_text(text: str) -> str:
        nonlocal sanitize_text_calls
        sanitize_text_calls += 1
        return orig_sanitize_text(text)

    def _counting_sanitize_secret(text: str, replacement: str = "") -> str:
        nonlocal doc_secret_calls
        if text in doc_set:
            doc_secret_calls += 1
        return orig_sanitize_secret(text, replacement=replacement)

    monkeypatch.setattr(analyzer_strategies, "sanitize_text", _counting_sanitize_text)
    monkeypatch.setattr(text_utils, "sanitize_text", _counting_sanitize_text)
    monkeypatch.setattr(
        text_utils, "sanitize_secret_patterns", _counting_sanitize_secret
    )

    strategy = RecursiveKMeansStrategy()
    strategy.run_in_subprocess = False

    with (
        patch.object(
            TfidfVectorizer,
            "fit_transform",
            wraps=TfidfVectorizer.fit_transform,
            autospec=True,
        ) as spy_sklearn_fit,
        patch(
            "smart_autosorter.core.analyzer_strategies._numpy_tfidf_fit_transform",
            wraps=_numpy_tfidf_fit_transform,
        ) as spy_numpy_fit,
    ):
        plan, error = strategy._generate_plan_inline(
            filenames=filenames,
            documents=documents,
            max_folders=4,
            stop_words=stop_words,
            max_depth=4,
            max_features=3,
            use_numpy_fast_path=use_numpy_fast_path,
        )

    assert isinstance(plan, SortingPlan)
    assert error >= 0.0
    assert set(_collect_leaves(plan).keys()) == set(filenames)
    assert sanitize_text_calls == len(documents)
    assert doc_secret_calls == len(documents)
    assert spy_sklearn_fit.call_count == 0
    assert spy_numpy_fit.call_count == 0
    assert getattr(strategy, "_term_count_index", None) is None


def test_worker_entrypoint_sanitizes_once_and_clears_buffers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """_execute_worker_clustering_request sanitizes once per doc, avoids TF-IDF refits, and clears buffers."""
    filenames, documents = _make_multilevel_corpus(36)
    sanitize_text_calls = 0
    doc_secret_calls = 0
    orig_sanitize_text = text_utils.sanitize_text
    orig_sanitize_secret = text_utils.sanitize_secret_patterns
    doc_set = set(documents)

    def _counting_sanitize_text(text: str) -> str:
        nonlocal sanitize_text_calls
        sanitize_text_calls += 1
        return orig_sanitize_text(text)

    def _counting_sanitize_secret(text: str, replacement: str = "") -> str:
        nonlocal doc_secret_calls
        if text in doc_set:
            doc_secret_calls += 1
        return orig_sanitize_secret(text, replacement=replacement)

    monkeypatch.setattr(analyzer_strategies, "sanitize_text", _counting_sanitize_text)
    monkeypatch.setattr(text_utils, "sanitize_text", _counting_sanitize_text)
    monkeypatch.setattr(
        text_utils, "sanitize_secret_patterns", _counting_sanitize_secret
    )

    built_indices: list[_DocumentTermCountIndex] = []
    orig_build = _DocumentTermCountIndex.build

    def _capturing_build(
        cls: type[_DocumentTermCountIndex], *args: Any, **kwargs: Any
    ) -> _DocumentTermCountIndex:
        idx = orig_build(*args, **kwargs)
        built_indices.append(idx)
        return idx

    monkeypatch.setattr(_DocumentTermCountIndex, "build", classmethod(_capturing_build))

    payload = {
        "filenames": filenames,
        "documents": documents,
        "max_folders": 4,
        "stop_words": ["the", "and"],
        "max_depth": 4,
        "max_features": 3,
        "pre_fetched_vectors": None,
        "strategy_class_name": "RecursiveKMeansStrategy",
        "pre_fetched_corpus": None,
        "has_model_path": False,
        "model_path": None,
    }

    with (
        patch.object(
            TfidfVectorizer,
            "fit_transform",
            wraps=TfidfVectorizer.fit_transform,
            autospec=True,
        ) as spy_sklearn_fit,
        patch(
            "smart_autosorter.core.analyzer_strategies._numpy_tfidf_fit_transform",
            wraps=_numpy_tfidf_fit_transform,
        ) as spy_numpy_fit,
    ):
        result = _execute_worker_clustering_request(payload)

    assert result["status"] == "success"
    assert set(_collect_leaves(result["plan"]).keys()) == set(filenames)
    assert sanitize_text_calls == len(documents)
    assert doc_secret_calls == len(documents)
    assert spy_sklearn_fit.call_count == 0
    assert spy_numpy_fit.call_count == 0
    assert len(built_indices) == 1
    assert built_indices[0].vocab == []
    assert built_indices[0].doc_term_items == []
    assert built_indices[0].is_status_doc == []
    assert built_indices[0].has_nonempty_text == []


def test_subset_tfidf_matrix_and_scoring_math_parity() -> None:
    """_DocumentTermCountIndex matches TfidfVectorizer and _numpy_tfidf_fit_transform exactly."""
    docs = [
        "zebra apple mango banana",
        "apple banana cherry",
        "cherry date elderberry",
        "[STATUS:EMPTY]",
        "",
    ]
    stop_words = {"date"}
    index = _DocumentTermCountIndex.build(docs, stop_words=stop_words)
    try:
        subset = [0, 1, 2, 4]
        subset_docs = [docs[i] for i in subset]

        sparse_X, sparse_names = index.build_subset_tfidf_matrix(
            subset, max_features=4, sparse=True
        )
        dense_X, dense_names = index.build_subset_tfidf_matrix(
            subset, max_features=4, sparse=False
        )
        numpy_X, numpy_names = _numpy_tfidf_fit_transform(
            subset_docs, stop_words=stop_words, max_features=4
        )
        vec = TfidfVectorizer(stop_words=list(stop_words), max_features=4)
        sklearn_X = vec.fit_transform(subset_docs)
        sklearn_names = list(vec.get_feature_names_out())

        assert sparse_names == dense_names == numpy_names == sklearn_names
        np.testing.assert_allclose(sparse_X.toarray(), sklearn_X.toarray(), atol=1e-12)
        np.testing.assert_allclose(dense_X, sklearn_X.toarray(), atol=1e-12)
        np.testing.assert_allclose(dense_X, numpy_X, atol=1e-12)

        # Verify [STATUS:...] handling matches skip_status_docs semantics
        status_subset = [3, 4]
        assert (
            index.score_subset_terms(
                status_subset,
                max_features=3,
                top_n=4,
                skip_status_docs=True,
                require_positive_score=True,
            )
            == []
        )
        status_keywords = index.score_subset_terms(
            status_subset,
            max_features=3,
            top_n=2,
            skip_status_docs=False,
            require_positive_score=False,
        )
        assert set(status_keywords) == {"status", "empty"}
    finally:
        index.clear()


def test_worker_and_inline_parity_status_docs_and_secret_redaction() -> None:
    """Worker and inline paths preserve status-doc handling, secret redaction, and leaf parity."""
    filenames = [
        "fin1.txt",
        "fin2.txt",
        "fin3.txt",
        "sec1.txt",
        "sec2.txt",
        "status1.txt",
    ]
    secret_token = make_stripe_key()
    documents = [
        "quarterly invoice ledger revenue budget",
        "annual invoice tax statement ledger",
        "monthly budget payroll invoice audit",
        f"deployment config {secret_token} <div><loc_120> [10, 20, 30, 40] kubernetes cluster",
        f"service secrets {secret_token} kubernetes helm deployment",
        "[STATUS:EMPTY]",
    ]
    stop_words = {"the", "and"}

    strategy_worker = RecursiveKMeansStrategy()
    strategy_worker.run_in_subprocess = False
    plan_worker, err_worker = strategy_worker._generate_plan_inline(
        filenames=filenames,
        documents=documents,
        max_folders=2,
        stop_words=stop_words,
        max_depth=3,
        max_features=3,
        use_numpy_fast_path=False,
    )

    strategy_inline = RecursiveKMeansStrategy()
    strategy_inline.run_in_subprocess = False
    plan_inline, err_inline = strategy_inline._generate_plan_inline(
        filenames=filenames,
        documents=documents,
        max_folders=2,
        stop_words=stop_words,
        max_depth=3,
        max_features=3,
        use_numpy_fast_path=True,
    )

    for plan, err in ((plan_worker, err_worker), (plan_inline, err_inline)):
        assert isinstance(plan, SortingPlan)
        assert err >= 0.0
        leaves = _collect_leaves(plan)
        assert set(leaves.keys()) == set(filenames)
        serialized = str(plan.plan)
        assert secret_token not in serialized
        assert "sk_live_" not in serialized
        assert "<loc_120>" not in serialized
        assert "<div>" not in serialized

    # Status-only cluster: _get_cluster_top_terms skips status docs -> match="none",
    # while _get_cluster_keywords retains status token behavior.
    status_only_filenames = ["empty_1.txt", "empty_2.txt"]
    status_only_docs = ["[STATUS:EMPTY]", "[STATUS:SKIPPED]"]
    for use_numpy in (False, True):
        st = RecursiveKMeansStrategy()
        st.run_in_subprocess = False
        plan_status, _ = st._generate_plan_inline(
            filenames=status_only_filenames,
            documents=status_only_docs,
            max_folders=2,
            stop_words=set(),
            max_depth=3,
            max_features=3,
            use_numpy_fast_path=use_numpy,
        )
        leaves = _collect_leaves(plan_status)
        assert leaves["empty_1.txt"]["match"] == "none"
        assert leaves["empty_2.txt"]["match"] == "none"


def test_leaf_and_unsplittable_subset_scoring_reuses_cache() -> None:
    """Folder keywords and leaf top terms on the same non-status subset share one scoring pass."""
    filenames = ["a.txt", "b.txt", "c.txt", "d.txt"]
    documents = [
        "invoice billing payment",
        "invoice billing payment",
        "invoice billing payment",
        "invoice billing payment",
    ]
    index = _DocumentTermCountIndex.build(documents, stop_words=set())
    try:
        with patch.object(
            _DocumentTermCountIndex,
            "_select_subset_features",
            wraps=_DocumentTermCountIndex._select_subset_features,
            autospec=True,
        ) as spy_select:
            kw = index.score_subset_terms(
                [0, 1, 2, 3],
                max_features=3,
                top_n=2,
                skip_status_docs=False,
                require_positive_score=False,
            )
            top = index.score_subset_terms(
                [0, 1, 2, 3],
                max_features=3,
                top_n=4,
                skip_status_docs=True,
                require_positive_score=True,
            )
        assert len(kw) == 2
        assert len(top) == 3
        assert spy_select.call_count == 1
    finally:
        index.clear()


def test_direct_method_calls_backward_compatible_outside_generate_plan() -> None:
    """Direct calls to _get_cluster_keywords/_get_cluster_top_terms/_populate_cluster_leaf_nodes/_cluster_recursive work without an active index."""
    strategy = RecursiveKMeansStrategy()
    strategy.stop_words = {"the", "and"}
    strategy.max_folders = 2
    strategy.max_depth = 3
    strategy.max_features = 3
    strategy._error = 0.0

    docs = [
        "invoice billing payment",
        "invoice accounting ledger",
        "medical patient record",
        "medical diagnosis chart",
    ]
    fns = ["a.txt", "b.txt", "c.txt", "d.txt"]

    assert getattr(strategy, "_term_count_index", None) is None
    assert strategy._get_cluster_keywords(docs[:2]) != "Miscellaneous"
    assert "invoice" in strategy._get_cluster_top_terms(docs[:2])

    target: dict[str, Any] = {}
    strategy._populate_cluster_leaf_nodes(target, fns[:2], docs[:2])
    assert target["a.txt"]["routed_by"] == "clustering"
    assert target["a.txt"]["match"] != "none"

    plan = strategy._cluster_recursive(fns, docs, depth=1)
    assert set(_collect_leaves(plan).keys()) == set(fns)


def test_generative_naming_strategy_compatibility_with_shared_index() -> None:
    """GenerativeNamingStrategy inherits recursive splits with the shared index and falls back cleanly."""
    strategy = GenerativeNamingStrategy()
    strategy.run_in_subprocess = False
    strategy._model_initialized = True
    strategy._generator = MagicMock()

    filenames, documents = _make_multilevel_corpus(12)
    with patch.object(strategy, "_run_prompt", return_value=make_stripe_key()):
        plan, error = strategy.generate_plan(
            filenames=filenames,
            documents=documents,
            max_folders=2,
            stop_words={"the", "and"},
            max_depth=3,
            max_features=3,
        )

    assert isinstance(plan, SortingPlan)
    assert error >= 0.0
    assert set(_collect_leaves(plan).keys()) == set(filenames)
    assert "sk_live_" not in str(plan.plan)
    assert getattr(strategy, "_term_count_index", None) is None


def test_buffers_cleared_on_exception_and_cancellation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Per-run term-count buffers are cleared both when clustering raises and when cancelled."""
    filenames, documents = _make_multilevel_corpus(16)
    built_indices: list[_DocumentTermCountIndex] = []
    orig_build = _DocumentTermCountIndex.build

    def _capturing_build(
        cls: type[_DocumentTermCountIndex], *args: Any, **kwargs: Any
    ) -> _DocumentTermCountIndex:
        idx = orig_build(*args, **kwargs)
        built_indices.append(idx)
        return idx

    monkeypatch.setattr(_DocumentTermCountIndex, "build", classmethod(_capturing_build))

    # 1. Exception during _cluster_recursive still clears index in finally
    strategy = RecursiveKMeansStrategy()
    strategy.run_in_subprocess = False

    def _boom(*args: Any, **kwargs: Any) -> dict[str, Any]:
        raise RuntimeError("forced clustering failure")

    monkeypatch.setattr(strategy, "_cluster_recursive", _boom)
    with pytest.raises(RuntimeError, match="forced clustering failure"):
        strategy._generate_plan_inline(
            filenames=filenames,
            documents=documents,
            max_folders=2,
            stop_words={"the"},
            use_numpy_fast_path=True,
        )

    assert getattr(strategy, "_term_count_index", None) is None
    assert len(built_indices) == 1
    assert built_indices[0].vocab == []
    assert built_indices[0].doc_term_items == []

    # 2. Cooperative cancellation during preprocessing returns ({}, 0.0) and leaves no active index
    strategy2 = RecursiveKMeansStrategy()
    strategy2.run_in_subprocess = False
    calls = {"n": 0}

    def _cancel_on_second_poll() -> bool:
        calls["n"] += 1
        return calls["n"] >= 2

    plan, error = strategy2._generate_plan_inline(
        filenames=filenames,
        documents=documents,
        max_folders=2,
        stop_words={"the"},
        cancel_check=_cancel_on_second_poll,
        use_numpy_fast_path=True,
    )
    assert plan == {}
    assert error == 0.0
    assert getattr(strategy2, "_term_count_index", None) is None
