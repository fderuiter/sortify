"""Tests for the persistent warm clustering worker and idle eviction lifecycle."""

from __future__ import annotations

import concurrent.futures
import os
import time
from typing import Any, cast

import psutil
import pytest

from smart_autosorter.core.analyzer import IncrementalAnalyzer, SortingPlan
from smart_autosorter.core.analyzer_strategies import (
    RecursiveKMeansStrategy,
    clustering_registry,
)
from smart_autosorter.core.crypto import EphemeralSessionCrypto
from smart_autosorter.core.shared_registry import SharedModelRegistry

pytestmark = [pytest.mark.slow, pytest.mark.ml, pytest.mark.subprocess_clustering]


def _sample_docs() -> tuple[list[str], list[str], list[list[float] | None]]:
    filenames = ["doc1.txt", "doc2.txt", "doc3.txt", "doc4.txt"]
    documents = [
        "pizza restaurant dinner mozzarella pepperoni",
        "consulting services python web application development",
        "restaurant wings delivery pizza mozzarella",
        "python backend consulting application django development",
    ]
    vectors: list[list[float] | None] = [
        [0.1, 0.2, 0.3],
        [0.9, 0.8, 0.7],
        [0.12, 0.22, 0.32],
        [0.88, 0.78, 0.68],
    ]
    return filenames, documents, vectors


def _wait_for_pid_exit(pid: int, timeout: float = 3.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not psutil.pid_exists(pid):
            return True
        try:
            proc = psutil.Process(pid)
            if proc.status() == psutil.STATUS_ZOMBIE:
                return True
        except psutil.NoSuchProcess:
            return True
        time.sleep(0.05)
    return not psutil.pid_exists(pid)


def test_warm_worker_lazy_spawn():
    """Instantiating RecursiveKMeansStrategy must not spawn a child process."""
    strategy = RecursiveKMeansStrategy()
    assert getattr(strategy, "_worker_controller", None) is None
    # Unloading before any call is a safe no-op.
    strategy.unload()


def test_warm_worker_reuses_same_child_pid():
    """Two consecutive generate_plan calls must reuse the same child PID and match inline output."""
    filenames, documents, vectors = _sample_docs()
    strategy = RecursiveKMeansStrategy()
    try:
        plan1, err1 = strategy.generate_plan(
            filenames=filenames,
            documents=documents,
            max_folders=2,
            stop_words={"the", "and"},
            pre_fetched_vectors=vectors,
        )
        controller = strategy._get_worker_controller()
        pid1 = controller.worker_pid
        assert pid1 is not None
        assert pid1 != os.getpid()

        plan2, err2 = strategy.generate_plan(
            filenames=filenames,
            documents=documents,
            max_folders=2,
            stop_words={"the", "and"},
            pre_fetched_vectors=vectors,
        )
        pid2 = controller.worker_pid
        assert pid2 == pid1, f"Expected warm worker PID reuse ({pid1}), got {pid2}"

        inline_strategy = RecursiveKMeansStrategy()
        plan_inline, err_inline = inline_strategy._generate_plan_inline(
            filenames=filenames,
            documents=documents,
            max_folders=2,
            stop_words={"the", "and"},
            pre_fetched_vectors=vectors,
        )
        assert isinstance(plan1, SortingPlan)
        assert isinstance(plan2, SortingPlan)
        assert plan1 == plan_inline
        assert plan2 == plan_inline
        assert err1 == pytest.approx(err_inline)
        assert err2 == pytest.approx(err_inline)
        assert strategy.pre_fetched_corpus is None
    finally:
        strategy.unload()


def test_warm_worker_cancellation_kills_active_worker_and_recovers():
    """cancel_check returning True kills the active worker within 2s and next call succeeds on a fresh PID."""
    filenames, documents, vectors = _sample_docs()
    strategy = RecursiveKMeansStrategy()
    try:
        # Warm up the persistent worker first.
        plan_warm, _ = strategy.generate_plan(
            filenames=filenames,
            documents=documents,
            max_folders=2,
            stop_words={"the"},
            pre_fetched_vectors=vectors,
        )
        assert isinstance(plan_warm, SortingPlan)
        controller = strategy._get_worker_controller()
        pid_before = controller.worker_pid
        assert pid_before is not None

        # Trigger cancellation on the first poll after sending a larger clustering job.
        large_filenames = [f"file_{i}.txt" for i in range(400)]
        large_docs = [
            f"topic {i % 5} document text sample words alpha beta gamma {i}"
            for i in range(400)
        ]
        checks = {"count": 0}

        def cancel_after_dispatch() -> bool:
            checks["count"] += 1
            return checks["count"] >= 2

        t0 = time.monotonic()
        # Route the 400-doc job through the persistent worker (bypassing the inline
        # NumPy fast path whose default threshold is 2,000 lexical documents).
        cancelled_plan, cancelled_err = strategy.generate_plan(
            filenames=large_filenames,
            documents=large_docs,
            max_folders=4,
            stop_words={"the"},
            pre_fetched_vectors=[None] * len(large_docs),
            cancel_check=cancel_after_dispatch,
        )
        elapsed = time.monotonic() - t0

        assert cancelled_plan == {}
        assert cancelled_err == 0.0
        assert elapsed < 2.0
        assert controller.worker_pid is None
        assert _wait_for_pid_exit(pid_before, timeout=2.0)

        # Next call must transparently spawn a fresh worker PID and succeed.
        plan_after, err_after = strategy.generate_plan(
            filenames=filenames,
            documents=documents,
            max_folders=2,
            stop_words={"the"},
            pre_fetched_vectors=vectors,
        )
        pid_after = controller.worker_pid
        assert isinstance(plan_after, SortingPlan)
        assert err_after >= 0.0
        assert pid_after is not None
        assert pid_after != pid_before
        assert pid_after != os.getpid()
    finally:
        strategy.unload()


def test_incremental_analyzer_terminate_stops_warm_worker():
    """IncrementalAnalyzer.terminate() must invoke strategy.unload() and exit the worker cleanly."""
    filenames, documents, vectors = _sample_docs()
    strategy = clustering_registry.get_strategy("default")
    assert isinstance(strategy, RecursiveKMeansStrategy)
    try:
        strategy.generate_plan(
            filenames=filenames,
            documents=documents,
            max_folders=2,
            stop_words={"the"},
            pre_fetched_vectors=vectors,
        )
        controller = strategy._get_worker_controller()
        pid = controller.worker_pid
        assert pid is not None

        analyzer = IncrementalAnalyzer.__new__(IncrementalAnalyzer)
        analyzer._terminated = False
        analyzer.embedding_manager = cast(Any, None)
        analyzer.strategy_name = "default"
        analyzer.terminate()

        assert controller.worker_pid is None
        assert _wait_for_pid_exit(pid, timeout=3.0)
    finally:
        strategy.unload()


def test_warm_worker_idle_timeout_evicts_worker():
    """An idle worker must be evicted after worker_idle_timeout and respawn on the next call."""
    filenames, documents, vectors = _sample_docs()
    strategy = RecursiveKMeansStrategy()
    strategy.worker_idle_timeout = 0.4
    try:
        strategy.generate_plan(
            filenames=filenames,
            documents=documents,
            max_folders=2,
            stop_words={"the"},
            pre_fetched_vectors=vectors,
        )
        controller = strategy._get_worker_controller()
        pid1 = controller.worker_pid
        assert pid1 is not None

        # Wait for the idle timer to evict the worker cleanly.
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline and controller.worker_pid is not None:
            time.sleep(0.05)

        assert controller.worker_pid is None
        assert _wait_for_pid_exit(pid1, timeout=3.0)

        # Subsequent call spawns a fresh worker cleanly.
        plan2, _ = strategy.generate_plan(
            filenames=filenames,
            documents=documents,
            max_folders=2,
            stop_words={"the"},
            pre_fetched_vectors=vectors,
        )
        pid2 = controller.worker_pid
        assert isinstance(plan2, SortingPlan)
        assert pid2 is not None
        assert pid2 != pid1
    finally:
        strategy.unload()


def test_warm_worker_max_requests_rotates_worker():
    """Reaching worker_max_requests must cleanly evict the worker so the next call spawns a fresh PID."""
    filenames, documents, vectors = _sample_docs()
    strategy = RecursiveKMeansStrategy()
    strategy.worker_max_requests = 2
    try:
        strategy.generate_plan(
            filenames=filenames,
            documents=documents,
            max_folders=2,
            stop_words={"the"},
            pre_fetched_vectors=vectors,
        )
        controller = strategy._get_worker_controller()
        pid1 = controller.worker_pid
        assert pid1 is not None

        # 2nd request hits the cap and evicts the worker on completion.
        strategy.generate_plan(
            filenames=filenames,
            documents=documents,
            max_folders=2,
            stop_words={"the"},
            pre_fetched_vectors=vectors,
        )
        assert controller.worker_pid is None
        assert _wait_for_pid_exit(pid1, timeout=3.0)

        # 3rd request spawns a new worker PID.
        strategy.generate_plan(
            filenames=filenames,
            documents=documents,
            max_folders=2,
            stop_words={"the"},
            pre_fetched_vectors=vectors,
        )
        pid3 = controller.worker_pid
        assert pid3 is not None
        assert pid3 != pid1
    finally:
        strategy.unload()


def test_warm_worker_restarts_on_thread_limit_change(monkeypatch: pytest.MonkeyPatch):
    """Changing the global thread_limit must replace the warm worker with a new process."""
    filenames, documents, vectors = _sample_docs()
    registry = SharedModelRegistry.get_instance()
    current_limit = {"value": 1}
    monkeypatch.setattr(registry, "get_thread_limit", lambda: current_limit["value"])

    strategy = RecursiveKMeansStrategy()
    try:
        strategy.generate_plan(
            filenames=filenames,
            documents=documents,
            max_folders=2,
            stop_words={"the"},
            pre_fetched_vectors=vectors,
        )
        controller = strategy._get_worker_controller()
        pid1 = controller.worker_pid
        assert pid1 is not None

        current_limit["value"] = 2
        strategy.generate_plan(
            filenames=filenames,
            documents=documents,
            max_folders=2,
            stop_words={"the"},
            pre_fetched_vectors=vectors,
        )
        pid2 = controller.worker_pid
        assert pid2 is not None
        assert pid2 != pid1
        assert _wait_for_pid_exit(pid1, timeout=3.0)
    finally:
        strategy.unload()


def test_warm_worker_recovers_after_crash():
    """If the warm worker crashes externally, the next call recovers on a fresh PID."""
    filenames, documents, vectors = _sample_docs()
    strategy = RecursiveKMeansStrategy()
    try:
        strategy.generate_plan(
            filenames=filenames,
            documents=documents,
            max_folders=2,
            stop_words={"the"},
            pre_fetched_vectors=vectors,
        )
        controller = strategy._get_worker_controller()
        pid1 = controller.worker_pid
        assert pid1 is not None

        # Simulate an unexpected worker crash.
        psutil.Process(pid1).kill()
        assert _wait_for_pid_exit(pid1, timeout=3.0)

        plan2, err2 = strategy.generate_plan(
            filenames=filenames,
            documents=documents,
            max_folders=2,
            stop_words={"the"},
            pre_fetched_vectors=vectors,
        )
        pid2 = controller.worker_pid
        assert isinstance(plan2, SortingPlan)
        assert err2 >= 0.0
        assert pid2 is not None
        assert pid2 != pid1
    finally:
        strategy.unload()


def test_warm_worker_serializes_concurrent_calls():
    """Concurrent generate_plan calls across threads must serialize safely on one warm worker."""
    filenames, documents, vectors = _sample_docs()
    strategy = RecursiveKMeansStrategy()
    try:
        # Warm up first so all threads contend on the same active worker.
        strategy.generate_plan(
            filenames=filenames,
            documents=documents,
            max_folders=2,
            stop_words={"the"},
            pre_fetched_vectors=vectors,
        )
        controller = strategy._get_worker_controller()
        initial_pid = controller.worker_pid
        assert initial_pid is not None

        def _worker_call(idx: int) -> tuple[Any, float]:
            tagged_files = [f"t{idx}_{f}" for f in filenames]
            return strategy.generate_plan(
                filenames=tagged_files,
                documents=documents,
                max_folders=2,
                stop_words={"the"},
                pre_fetched_vectors=vectors,
            )

        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            futures = [pool.submit(_worker_call, i) for i in range(4)]
            results = [f.result(timeout=30.0) for f in futures]

        for plan, err in results:
            assert isinstance(plan, SortingPlan)
            assert err >= 0.0
        assert controller.worker_pid == initial_pid
    finally:
        strategy.unload()


def test_warm_worker_uses_fresh_per_request_encryption_key(
    monkeypatch: pytest.MonkeyPatch,
):
    """Each warm request must generate and purge a fresh EphemeralSessionCrypto key."""
    filenames, documents, vectors = _sample_docs()
    created_keys: list[bytes] = []
    purged_count = {"value": 0}

    orig_init = EphemeralSessionCrypto.__init__
    orig_purge = EphemeralSessionCrypto.purge

    def _tracking_init(self: Any, session_key: bytes | str | None = None) -> None:
        orig_init(self, session_key=session_key)
        if isinstance(self.session_key, bytes):
            created_keys.append(self.session_key)

    def _tracking_purge(self: Any) -> None:
        purged_count["value"] += 1
        orig_purge(self)

    monkeypatch.setattr(EphemeralSessionCrypto, "__init__", _tracking_init)
    monkeypatch.setattr(EphemeralSessionCrypto, "purge", _tracking_purge)

    strategy = RecursiveKMeansStrategy()
    try:
        strategy.generate_plan(
            filenames=filenames,
            documents=documents,
            max_folders=2,
            stop_words={"the"},
            pre_fetched_vectors=vectors,
        )
        # 1 transport key + 1 request key on cold start; request key purged immediately.
        assert len(created_keys) == 2
        assert purged_count["value"] == 1

        strategy.generate_plan(
            filenames=filenames,
            documents=documents,
            max_folders=2,
            stop_words={"the"},
            pre_fetched_vectors=vectors,
        )
        # Warm call reuses transport key and generates a brand-new per-request key.
        assert len(created_keys) == 3
        assert len(set(created_keys)) == 3
        assert purged_count["value"] == 2
    finally:
        strategy.unload()
        # Unload purges the worker's transport key too.
        assert purged_count["value"] == 3
