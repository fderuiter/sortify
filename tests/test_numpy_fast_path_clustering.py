"""Unit and parity tests for the inline pure-NumPy TF-IDF and KMeans fast path."""

from __future__ import annotations

import json
import subprocess
import sys
from typing import Any

import numpy as np
import pytest

from app.core.analyzer import SortingPlan
from app.core.analyzer_strategies import (
    GenerativeNamingStrategy,
    RecursiveKMeansStrategy,
    _numpy_kmeans_fit_predict,
    _numpy_tfidf_fit_transform,
)
from app.core.path_utils import sanitize_name
from app.core.sample_corpus import SAMPLE_CORPUS_ITEMS


def _collect_leaves_and_folders(
    node: dict[str, Any],
    *,
    parent_name: str | None = None,
) -> tuple[dict[str, dict[str, Any]], list[tuple[str | None, str]]]:
    """Recursively collect file leaf entries and (parent, folder) pairs from a plan."""
    leaves: dict[str, dict[str, Any]] = {}
    folders: list[tuple[str | None, str]] = []
    for key, value in node.items():
        if isinstance(value, dict) and value.get("__type__") == "file":
            leaves[key] = value
        elif isinstance(value, dict):
            folders.append((parent_name, key))
            sub_leaves, sub_folders = _collect_leaves_and_folders(
                value, parent_name=key
            )
            leaves.update(sub_leaves)
            folders.extend(sub_folders)
    return leaves, folders


def test_small_lexical_batch_does_not_import_sklearn_or_spawn_child() -> None:
    """Running RecursiveKMeansStrategy.generate_plan() on a small lexical batch avoids sklearn/scipy/pandas imports and child spawns."""
    probe_code = """
import json
import multiprocessing
import sys

from app.core.analyzer_strategies import RecursiveKMeansStrategy
from app.core.sample_corpus import SAMPLE_CORPUS_ITEMS

spawn_calls = []
orig_get_context = multiprocessing.get_context

def _forbid_get_context(*args, **kwargs):
    spawn_calls.append((args, kwargs))
    return orig_get_context(*args, **kwargs)

multiprocessing.get_context = _forbid_get_context

strategy = RecursiveKMeansStrategy()
assert strategy.run_in_subprocess is True

filenames = list(SAMPLE_CORPUS_ITEMS.keys())
documents = list(SAMPLE_CORPUS_ITEMS.values())
plan, error = strategy.generate_plan(
    filenames=filenames,
    documents=documents,
    max_folders=5,
    stop_words={"the", "and", "for", "with", "from"},
    max_depth=3,
    max_features=3,
    pre_fetched_vectors=None,
)

result = {
    "sklearn_imported": "sklearn" in sys.modules,
    "scipy_imported": "scipy" in sys.modules,
    "pandas_imported": "pandas" in sys.modules,
    "numpy_imported": "numpy" in sys.modules,
    "spawn_calls": len(spawn_calls),
    "worker_controller_created": getattr(strategy, "_worker_controller", None) is not None,
    "error": float(error),
    "top_folders": list(plan.plan.keys()) if hasattr(plan, "plan") else list(plan.keys()),
}
print(json.dumps(result))
"""
    proc = subprocess.run(
        [sys.executable, "-c", probe_code],
        capture_output=True,
        text=True,
        check=True,
    )
    payload = json.loads(proc.stdout.strip().splitlines()[-1])

    assert payload["sklearn_imported"] is False
    assert payload["scipy_imported"] is False
    assert payload["pandas_imported"] is False
    assert payload["numpy_imported"] is True
    assert payload["spawn_calls"] == 0
    assert payload["worker_controller_created"] is False
    assert payload["error"] >= 0.0
    assert len(payload["top_folders"]) >= 1


def test_numpy_fast_path_bypasses_worker_controller_for_small_lexical_batch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Small lexical batches (pre_fetched_vectors=None) run inline without calling worker controller."""
    strategy = RecursiveKMeansStrategy()
    strategy.run_in_subprocess = True

    def _fail_controller() -> Any:
        raise AssertionError(
            "Worker controller must not be invoked on small lexical batch"
        )

    monkeypatch.setattr(strategy, "_get_worker_controller", _fail_controller)

    filenames = ["fin1.txt", "fin2.txt", "tech1.txt", "tech2.txt"]
    documents = [
        "quarterly invoice budget finance report",
        "annual invoice budget statement finance",
        "python compiler algorithm software code",
        "python software architecture compiler system",
    ]

    plan_none, err_none = strategy.generate_plan(
        filenames=filenames,
        documents=documents,
        max_folders=2,
        stop_words={"the", "and"},
        pre_fetched_vectors=None,
    )

    assert isinstance(plan_none, SortingPlan)
    assert err_none >= 0.0


def test_numpy_fast_path_is_deterministic_with_fixed_seed() -> None:
    """Repeated runs on the same lexical batch return identical SortingPlan and inertia."""
    strategy = RecursiveKMeansStrategy()
    strategy.run_in_subprocess = True

    filenames = list(SAMPLE_CORPUS_ITEMS.keys())
    documents = list(SAMPLE_CORPUS_ITEMS.values())
    stop_words = {"the", "and", "for", "with", "from"}

    plan_1, err_1 = strategy.generate_plan(
        filenames=filenames,
        documents=documents,
        max_folders=5,
        stop_words=stop_words,
        max_depth=4,
        max_features=3,
    )
    plan_2, err_2 = strategy.generate_plan(
        filenames=filenames,
        documents=documents,
        max_folders=5,
        stop_words=stop_words,
        max_depth=4,
        max_features=3,
    )

    assert isinstance(plan_1, SortingPlan)
    assert isinstance(plan_2, SortingPlan)
    assert plan_1 == plan_2
    assert err_1 == pytest.approx(err_2)


def test_numpy_fast_path_demo_corpus_parity_and_sanitization() -> None:
    """Demo corpus clustering produces valid SortingPlan, sanitized folders, clustering metadata, and non-empty match terms."""
    strategy = RecursiveKMeansStrategy()
    strategy.run_in_subprocess = True

    filenames = list(SAMPLE_CORPUS_ITEMS.keys())
    documents = list(SAMPLE_CORPUS_ITEMS.values())

    plan, error = strategy.generate_plan(
        filenames=filenames,
        documents=documents,
        max_folders=5,
        stop_words={"the", "and", "for", "with", "from", "in", "of"},
        max_depth=5,
        max_features=3,
    )

    assert isinstance(plan, SortingPlan)
    assert error >= 0.0

    leaves, folders = _collect_leaves_and_folders(plan.plan)
    assert set(leaves.keys()) == set(filenames)
    assert len(folders) >= 1

    for parent, folder_name in folders:
        assert folder_name == sanitize_name(folder_name)
        if parent is not None:
            assert folder_name.strip().lower() != parent.strip().lower()

    non_empty_match_count = 0
    for fname, leaf in leaves.items():
        assert leaf["__type__"] == "file"
        assert leaf["relative_source"] == fname
        assert leaf["source_path"] == fname
        assert leaf["routed_by"] == "clustering"
        assert isinstance(leaf["match"], str)
        assert len(leaf["match"]) > 0
        if SAMPLE_CORPUS_ITEMS[fname].strip():
            assert leaf["match"] != "none"
            non_empty_match_count += 1

    assert non_empty_match_count == sum(
        1 for content in SAMPLE_CORPUS_ITEMS.values() if content.strip()
    )


def test_numpy_fast_path_scrubs_secrets_from_folder_names_and_leaf_matches() -> None:
    """Secret patterns in documents are scrubbed by sanitize_secret_patterns on the NumPy fast path."""
    synthetic_key = "sk" + "_live_" + "51Nxabc123XYZ4567890abcdef"
    strategy = RecursiveKMeansStrategy()
    strategy.run_in_subprocess = True

    filenames = ["a.txt", "b.txt", "c.txt", "d.txt"]
    documents = [
        f"billing invoice payment {synthetic_key}",
        f"billing receipt invoice {synthetic_key}",
        "engineering architecture compiler design",
        "engineering compiler architecture code",
    ]

    plan, _ = strategy.generate_plan(
        filenames=filenames,
        documents=documents,
        max_folders=2,
        stop_words={"the"},
        max_depth=3,
        max_features=3,
    )
    assert isinstance(plan, SortingPlan)
    serialized = json.dumps(plan.plan)
    assert synthetic_key not in serialized
    assert "51Nxabc123XYZ4567890abcdef" not in serialized


def test_numpy_fast_path_respects_cancel_check_between_depth_steps() -> None:
    """cancel_check returning True between recursive depth steps aborts inline clustering and returns empty plan."""
    strategy = RecursiveKMeansStrategy()
    strategy.run_in_subprocess = True

    filenames = [f"doc_{i}.txt" for i in range(12)]
    documents = [
        f"finance invoice tax budget report topic{i % 4} item{i}"
        if i % 2 == 0
        else f"software python compiler kernel module topic{i % 4} item{i}"
        for i in range(12)
    ]

    checks = {"calls": 0}

    def _cancel_after_root() -> bool:
        checks["calls"] += 1
        return checks["calls"] >= 3

    plan, error = strategy.generate_plan(
        filenames=filenames,
        documents=documents,
        max_folders=3,
        stop_words={"the"},
        max_depth=5,
        cancel_check=_cancel_after_root,
    )

    assert plan == {}
    assert error == 0.0
    assert checks["calls"] >= 3


def test_large_batch_dense_vectors_and_generative_strategy_route_to_subprocess_worker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Batches above threshold, dense pre_fetched_vectors, and GenerativeNamingStrategy must still use _PersistentClusteringWorkerController."""
    controller_calls: list[dict[str, Any]] = []

    class _FakeController:
        def execute(
            self,
            payload: dict[str, Any],
            *,
            thread_limit: int | None = None,
            cancel_check: Any = None,
            idle_timeout: float = 30.0,
            max_requests: int = 100,
        ) -> tuple[bool, dict[str, Any]]:
            controller_calls.append(payload)
            leaves = {
                fname: {
                    "__type__": "file",
                    "relative_source": fname,
                    "source_path": fname,
                    "routed_by": "clustering",
                    "match": "worker",
                }
                for fname in payload["filenames"]
            }
            return False, {
                "status": "success",
                "plan": {"Worker": leaves},
                "error": 0.0,
            }

    fake_controller = _FakeController()

    # 1. Above small-batch threshold -> subprocess controller
    strategy = RecursiveKMeansStrategy()
    strategy.run_in_subprocess = True
    strategy.inline_fast_path_max_docs = 3
    monkeypatch.setattr(strategy, "_get_worker_controller", lambda: fake_controller)

    plan_large, _ = strategy.generate_plan(
        filenames=["a.txt", "b.txt", "c.txt", "d.txt"],
        documents=["alpha one", "alpha two", "beta one", "beta two"],
        max_folders=2,
        stop_words=set(),
    )
    assert isinstance(plan_large, SortingPlan)
    assert len(controller_calls) == 1

    # 2. Explicit pre_fetched_vectors (dense or all-None semantic fallback) -> subprocess controller
    strategy.inline_fast_path_max_docs = 250
    plan_dense, _ = strategy.generate_plan(
        filenames=["a.txt", "b.txt", "c.txt"],
        documents=["alpha one", "alpha two", "beta one"],
        max_folders=2,
        stop_words=set(),
        pre_fetched_vectors=[[0.1, 0.2], [0.1, 0.3], [0.9, 0.8]],
    )
    assert isinstance(plan_dense, SortingPlan)
    assert len(controller_calls) == 2

    plan_all_null, _ = strategy.generate_plan(
        filenames=["a.txt", "b.txt", "c.txt"],
        documents=["alpha one", "alpha two", "beta one"],
        max_folders=2,
        stop_words=set(),
        pre_fetched_vectors=[None, None, None],
    )
    assert isinstance(plan_all_null, SortingPlan)
    assert len(controller_calls) == 3

    # 3. GenerativeNamingStrategy even on small lexical batch -> subprocess controller
    gen_strategy = GenerativeNamingStrategy()
    gen_strategy.run_in_subprocess = True
    gen_strategy._model_initialized = True
    monkeypatch.setattr(gen_strategy, "_get_worker_controller", lambda: fake_controller)
    monkeypatch.setattr(gen_strategy, "_refresh_implicit_model_path", lambda: None)

    plan_gen, _ = gen_strategy.generate_plan(
        filenames=["a.txt", "b.txt", "c.txt"],
        documents=["alpha one", "alpha two", "beta one"],
        max_folders=2,
        stop_words=set(),
    )
    assert isinstance(plan_gen, (SortingPlan, dict))
    assert len(controller_calls) == 4
    assert controller_calls[3]["strategy_class_name"] == "GenerativeNamingStrategy"


def test_numpy_tfidf_and_kmeans_edge_cases() -> None:
    """Direct unit checks for _numpy_tfidf_fit_transform and _numpy_kmeans_fit_predict."""
    with pytest.raises(ValueError, match="empty vocabulary"):
        _numpy_tfidf_fit_transform(["the and", ""], stop_words={"the", "and"})

    X, feature_names = _numpy_tfidf_fit_transform(
        [
            "Finance invoice invoice budget",
            "Budget finance tax",
            "Python compiler code",
        ],
        stop_words={"the"},
        max_features=3,
    )
    assert len(feature_names) == 3
    assert feature_names == sorted(feature_names)
    norms = np.linalg.norm(X, axis=1)
    assert np.allclose(norms[norms > 0], 1.0)

    identical = np.ones((4, 3), dtype=np.float64)
    labels, inertia = _numpy_kmeans_fit_predict(identical, 2, random_state=42)
    assert len(set(labels.tolist())) == 1
    assert inertia == pytest.approx(0.0)
