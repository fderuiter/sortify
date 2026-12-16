"""Equivalence and regression tests for consolidated analyzer_strategies helpers."""

from __future__ import annotations

import os
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

import smart_autosorter.core.analyzer_strategies as analyzer_strategies
from smart_autosorter.core.analyzer_strategies import (
    _NON_TEXT_MEDIA_EXTS,
    GenerativeNamingStrategy,
    RecursiveKMeansStrategy,
    _configure_worker_runtime,
    _execute_worker_clustering_request,
    _is_supported_text_filepath,
    _send_worker_ipc_response,
    _unpack_worker_ipc_payload,
    decrypt_ipc_payload,
    encrypt_ipc_payload,
    recursive_kmeans_worker_main,
)
from smart_autosorter.core.crypto import EphemeralSessionCrypto, VectorBuffer
from smart_autosorter.core.domain_contracts import CorpusPreFetchBatchModel


class TestWorkerIPCHelpers:
    def test_unpack_worker_ipc_payload_normalizes_stop_words_and_defaults(self):
        unpacked = _unpack_worker_ipc_payload(
            {
                "filenames": ["a.txt", "b.txt"],
                "documents": ["alpha", "beta"],
                "max_folders": 3,
                "stop_words": ["the", "and"],
                "has_model_path": True,
                "model_path": "/tmp/model.gguf",
            }
        )
        assert unpacked["filenames"] == ["a.txt", "b.txt"]
        assert unpacked["documents"] == ["alpha", "beta"]
        assert unpacked["max_folders"] == 3
        assert unpacked["stop_words"] == {"the", "and"}
        assert unpacked["max_depth"] == 5
        assert unpacked["max_features"] == 3
        assert unpacked["strategy_class_name"] == "RecursiveKMeansStrategy"
        assert unpacked["has_model_path"] is True
        assert unpacked["worker_model_path"] == "/tmp/model.gguf"
        assert unpacked["pre_fetched_corpus"] is None

    def test_unpack_worker_ipc_payload_handles_tuple_and_none_stop_words(self):
        unpacked_tuple = _unpack_worker_ipc_payload(
            {
                "filenames": ["a.txt"],
                "documents": ["doc"],
                "max_folders": 2,
                "stop_words": ("a", "b"),
            }
        )
        assert unpacked_tuple["stop_words"] == {"a", "b"}

        unpacked_none = _unpack_worker_ipc_payload(
            {
                "filenames": ["a.txt"],
                "documents": ["doc"],
                "max_folders": 2,
                "stop_words": None,
            }
        )
        assert unpacked_none["stop_words"] == set()

    def test_send_worker_ipc_response_pipe_encrypted_and_closes(self):
        crypto = EphemeralSessionCrypto()
        sent: list[bytes] = []
        closed = False

        class DummyConn:
            def send_bytes(self, raw: bytes) -> None:
                sent.append(raw)

            def close(self) -> None:
                nonlocal closed
                closed = True

        _send_worker_ipc_response(
            {"status": "success", "value": 42},
            conn=DummyConn(),
            key=crypto.session_key,
            suppress_send_errors=False,
        )
        assert closed is True
        assert len(sent) == 1
        assert crypto.session_key is not None
        assert decrypt_ipc_payload(sent[0], crypto.session_key) == {
            "status": "success",
            "value": 42,
        }

    def test_send_worker_ipc_response_respects_suppress_send_errors(self):
        class BrokenConn:
            def __init__(self) -> None:
                self.close_called = False

            def send(self, _data: object) -> None:
                raise RuntimeError("pipe broken")

            def close(self) -> None:
                self.close_called = True
                raise OSError("already closed")

        conn_raise = BrokenConn()
        with pytest.raises(RuntimeError, match="pipe broken"):
            _send_worker_ipc_response(
                {"status": "success"},
                conn=conn_raise,
                suppress_send_errors=False,
            )

        conn_suppress = BrokenConn()
        _send_worker_ipc_response(
            {"status": "error", "message": "boom"},
            conn=conn_suppress,
            suppress_send_errors=True,
        )
        assert conn_suppress.close_called is True

    def test_send_worker_ipc_response_queue_encrypted_and_plain(self):
        crypto = EphemeralSessionCrypto()
        items: list[object] = []

        class DummyQueue:
            def put(self, item: object) -> None:
                items.append(item)

        q = DummyQueue()
        _send_worker_ipc_response(
            {"status": "success"}, out_q=q, key=crypto.session_key
        )
        _send_worker_ipc_response({"status": "ok"}, out_q=q, key=None)

        assert isinstance(items[0], bytes)
        assert crypto.session_key is not None
        assert decrypt_ipc_payload(items[0], crypto.session_key) == {
            "status": "success"
        }
        assert items[1] == {"status": "ok"}

    def test_configure_worker_runtime_sets_env_torch_and_priority(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        for var in (
            "OMP_NUM_THREADS",
            "MKL_NUM_THREADS",
            "OPENBLAS_NUM_THREADS",
            "VECLIB_MAXIMUM_THREADS",
            "NUMEXPR_NUM_THREADS",
        ):
            monkeypatch.delenv(var, raising=False)

        torch_calls: list[int] = []
        fake_torch = SimpleNamespace(set_num_threads=lambda n: torch_calls.append(n))
        monkeypatch.setitem(sys.modules, "torch", fake_torch)

        priority_calls: list[bool] = []
        monkeypatch.setattr(
            "smart_autosorter.core.semantic_embeddings.set_low_priority",
            lambda: priority_calls.append(True),
        )

        configured = _configure_worker_runtime(3)

        assert configured == 3
        for var in (
            "OMP_NUM_THREADS",
            "MKL_NUM_THREADS",
            "OPENBLAS_NUM_THREADS",
            "VECLIB_MAXIMUM_THREADS",
            "NUMEXPR_NUM_THREADS",
        ):
            assert os.environ[var] == "3"
        assert torch_calls == [3]
        assert priority_calls == [True]

    def test_configure_worker_runtime_resolves_registry_and_falls_back(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        monkeypatch.setattr(
            "smart_autosorter.core.semantic_embeddings.set_low_priority", lambda: None
        )

        fake_registry = SimpleNamespace(get_thread_limit=lambda: 4)
        monkeypatch.setattr(
            "smart_autosorter.core.shared_registry.SharedModelRegistry.get_instance",
            classmethod(lambda cls: fake_registry),
        )
        assert _configure_worker_runtime(None) == 4
        assert os.environ["OMP_NUM_THREADS"] == "4"

        def _raise_runtime(_cls: Any) -> Any:
            raise RuntimeError("registry unavailable")

        monkeypatch.setattr(
            "smart_autosorter.core.shared_registry.SharedModelRegistry.get_instance",
            classmethod(_raise_runtime),
        )
        assert _configure_worker_runtime(None) == 2
        assert os.environ["OMP_NUM_THREADS"] == "2"

    def test_execute_worker_clustering_request_zeros_buffers_and_unloads_non_default(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        captured_buffers: list[VectorBuffer] = []
        captured_state: dict[str, Any] = {}
        unload_calls: list[bool] = []

        class FakeNonDefaultStrategy:
            def __init__(self) -> None:
                self.db: Any = "should-be-cleared"
                self.base_dir: Any = "should-be-cleared"
                self.pre_fetched_corpus: Any = None
                self.model_path: Any = None
                self.stop_words: set[str] = set()
                self.max_folders: int = 0
                self.max_depth: int = 0
                self.max_features: int = 0
                self._error: float = 0.0
                self._vector_map: dict[str, Any] = {}
                self.is_degraded: bool = True
                self.degradation_state: str = "DEGRADED"
                self.degradation_reason: str | None = "fallback"
                self.suggested_recovery_action: str | None = "RETRY"

            def _cluster_recursive(
                self, filenames: list[str], documents: list[str], depth: int = 1
            ) -> dict[str, Any]:
                captured_state["db"] = self.db
                captured_state["base_dir"] = self.base_dir
                captured_state["model_path"] = self.model_path
                captured_state["corpus"] = self.pre_fetched_corpus
                captured_state["stop_words"] = self.stop_words
                captured_state["depth"] = depth
                for vb in self._vector_map.values():
                    if isinstance(vb, VectorBuffer):
                        captured_buffers.append(vb)
                self._error = 0.25
                return {"Cluster": dict(zip(filenames, documents))}

            def unload(self) -> None:
                unload_calls.append(True)

        monkeypatch.setattr(
            analyzer_strategies,
            "FakeNonDefaultStrategy",
            FakeNonDefaultStrategy,
            raising=False,
        )

        corpus = CorpusPreFetchBatchModel(historical_samples=[], centroids={})
        res = _execute_worker_clustering_request(
            {
                "filenames": ["a.txt", "b.txt"],
                "documents": ["alpha", "beta"],
                "max_folders": 2,
                "stop_words": ["the"],
                "max_depth": 4,
                "max_features": 2,
                "pre_fetched_vectors": [[0.1, 0.2], [0.3, 0.4]],
                "strategy_class_name": "FakeNonDefaultStrategy",
                "has_model_path": True,
                "model_path": "/tmp/custom.gguf",
                "pre_fetched_corpus": corpus,
            }
        )

        assert res == {
            "status": "success",
            "plan": {"Cluster": {"a.txt": "alpha", "b.txt": "beta"}},
            "error": 0.25,
            "is_degraded": True,
            "degradation_state": "DEGRADED",
            "degradation_reason": "fallback",
            "suggested_recovery_action": "RETRY",
        }
        assert captured_state["db"] is None
        assert captured_state["base_dir"] is None
        assert captured_state["model_path"] == "/tmp/custom.gguf"
        assert captured_state["corpus"] is corpus
        assert captured_state["stop_words"] == {"the"}
        assert captured_state["depth"] == 1
        assert len(captured_buffers) == 2
        assert all(len(vb) == 0 for vb in captured_buffers)
        assert unload_calls == [True]

    def test_execute_worker_clustering_request_cleans_up_on_error(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        captured_buffers: list[VectorBuffer] = []
        unload_calls: list[bool] = []

        class FailingStrategy:
            def __init__(self) -> None:
                self.db: Any = None
                self.base_dir: Any = None
                self.pre_fetched_corpus: Any = None
                self.stop_words: set[str] = set()
                self.max_folders: int = 0
                self.max_depth: int = 0
                self.max_features: int = 0
                self._error: float = 0.0
                self._vector_map: dict[str, Any] = {}

            def _cluster_recursive(
                self, _filenames: list[str], _documents: list[str], depth: int = 1
            ) -> dict[str, Any]:
                for vb in self._vector_map.values():
                    if isinstance(vb, VectorBuffer):
                        captured_buffers.append(vb)
                raise RuntimeError("clustering boom")

            def unload(self) -> None:
                unload_calls.append(True)

        monkeypatch.setattr(
            analyzer_strategies,
            "FailingStrategy",
            FailingStrategy,
            raising=False,
        )

        with pytest.raises(RuntimeError, match="clustering boom"):
            _execute_worker_clustering_request(
                {
                    "filenames": ["a.txt"],
                    "documents": ["alpha"],
                    "max_folders": 2,
                    "pre_fetched_vectors": [[0.5, 0.6]],
                    "strategy_class_name": "FailingStrategy",
                }
            )

        assert len(captured_buffers) == 1
        assert len(captured_buffers[0]) == 0
        assert unload_calls == [True]

    def test_recursive_kmeans_worker_main_one_shot_pipe_delegates_to_helpers(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        crypto = EphemeralSessionCrypto()
        assert crypto.session_key is not None
        payload = {
            "filenames": ["a.txt"],
            "documents": ["alpha"],
            "max_folders": 2,
            "thread_limit": 3,
        }
        encrypted_in = encrypt_ipc_payload(payload, crypto.session_key)

        sent: list[bytes] = []
        closed = False

        class DummyPipe:
            def recv_bytes(self) -> bytes:
                return encrypted_in

            def send_bytes(self, raw: bytes) -> None:
                sent.append(raw)

            def close(self) -> None:
                nonlocal closed
                closed = True

        runtime_calls: list[int | None] = []
        exec_calls: list[dict[str, Any]] = []
        exit_codes: list[int] = []

        monkeypatch.setattr(
            analyzer_strategies,
            "_configure_worker_runtime",
            lambda limit: runtime_calls.append(limit) or 3,
        )
        monkeypatch.setattr(
            analyzer_strategies,
            "_execute_worker_clustering_request",
            lambda req: (
                exec_calls.append(req)
                or {"status": "success", "plan": {"A": {}}, "error": 0.0}
            ),
        )
        monkeypatch.setattr(os, "_exit", lambda code: exit_codes.append(code))

        recursive_kmeans_worker_main(DummyPipe(), crypto.session_key)

        assert runtime_calls == [3]
        assert exec_calls == [payload]
        assert closed is True
        assert exit_codes == [0]
        assert len(sent) == 1
        assert decrypt_ipc_payload(sent[0], crypto.session_key) == {
            "status": "success",
            "plan": {"A": {}},
            "error": 0.0,
        }

    def test_recursive_kmeans_worker_main_one_shot_pipe_recv_error_sends_exact_message(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        crypto = EphemeralSessionCrypto()
        assert crypto.session_key is not None
        sent: list[bytes] = []
        exit_codes: list[int] = []

        class BrokenRecvPipe:
            def recv_bytes(self) -> bytes:
                raise EOFError("pipe closed early")

            def send_bytes(self, raw: bytes) -> None:
                sent.append(raw)

            def close(self) -> None:
                pass

        monkeypatch.setattr(os, "_exit", lambda code: exit_codes.append(code))

        recursive_kmeans_worker_main(BrokenRecvPipe(), crypto.session_key)

        assert len(sent) == 1
        assert decrypt_ipc_payload(sent[0], crypto.session_key) == {
            "status": "error",
            "message": "Failed receiving IPC payload: pipe closed early",
        }
        assert 0 in exit_codes

    def test_recursive_kmeans_worker_main_one_shot_queue_delegates_to_helpers(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        crypto = EphemeralSessionCrypto()
        assert crypto.session_key is not None
        payload = {
            "filenames": ["a.txt"],
            "documents": ["alpha"],
            "max_folders": 2,
            "thread_limit": 2,
        }
        encrypted_in = encrypt_ipc_payload(payload, crypto.session_key)

        class DummyInQueue:
            def get(self) -> bytes:
                return encrypted_in

        out_items: list[Any] = []
        out_closed = False
        out_joined = False

        class DummyOutQueue:
            def put(self, item: Any) -> None:
                out_items.append(item)

            def close(self) -> None:
                nonlocal out_closed
                out_closed = True

            def join_thread(self) -> None:
                nonlocal out_joined
                out_joined = True

        runtime_calls: list[int | None] = []
        exec_calls: list[dict[str, Any]] = []
        exit_codes: list[int] = []

        monkeypatch.setattr(
            analyzer_strategies,
            "_configure_worker_runtime",
            lambda limit: runtime_calls.append(limit) or 2,
        )
        monkeypatch.setattr(
            analyzer_strategies,
            "_execute_worker_clustering_request",
            lambda req: (
                exec_calls.append(req)
                or {"status": "success", "plan": {"Q": {}}, "error": 0.0}
            ),
        )
        monkeypatch.setattr(os, "_exit", lambda code: exit_codes.append(code))

        recursive_kmeans_worker_main(
            DummyInQueue(), DummyOutQueue(), crypto.session_key
        )

        assert runtime_calls == [2]
        assert exec_calls == [payload]
        assert out_closed is True
        assert out_joined is True
        assert exit_codes == [0]
        assert len(out_items) == 1
        assert isinstance(out_items[0], bytes)
        assert decrypt_ipc_payload(out_items[0], crypto.session_key) == {
            "status": "success",
            "plan": {"Q": {}},
            "error": 0.0,
        }

    def test_recursive_kmeans_worker_main_direct_call_zeros_buffers_and_unloads(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        captured_buffers: list[VectorBuffer] = []
        unload_calls: list[bool] = []
        runtime_calls: list[int | None] = []
        exit_codes: list[int] = []

        class DirectCallStrategy:
            def __init__(self) -> None:
                self.db: Any = None
                self.base_dir: Any = None
                self.pre_fetched_corpus: Any = None
                self.stop_words: set[str] = set()
                self.max_folders: int = 0
                self.max_depth: int = 0
                self.max_features: int = 0
                self._error: float = 0.0
                self._vector_map: dict[str, Any] = {}

            def _cluster_recursive(
                self, filenames: list[str], _documents: list[str], depth: int = 1
            ) -> dict[str, Any]:
                for vb in self._vector_map.values():
                    if isinstance(vb, VectorBuffer):
                        captured_buffers.append(vb)
                return {"Direct": dict.fromkeys(filenames, depth)}

            def unload(self) -> None:
                unload_calls.append(True)

        out_items: list[Any] = []

        class DummyOutQueue:
            def put(self, item: Any) -> None:
                out_items.append(item)

            def close(self) -> None:
                pass

            def join_thread(self) -> None:
                pass

        monkeypatch.setattr(
            analyzer_strategies,
            "DirectCallStrategy",
            DirectCallStrategy,
            raising=False,
        )
        monkeypatch.setattr(
            analyzer_strategies,
            "_configure_worker_runtime",
            lambda limit: runtime_calls.append(limit) or 1,
        )
        monkeypatch.setattr(os, "_exit", lambda code: exit_codes.append(code))

        corpus = CorpusPreFetchBatchModel(historical_samples=[], centroids={})
        recursive_kmeans_worker_main(
            ["a.txt"],
            ["alpha"],
            2,
            stop_words={"the"},
            max_depth=3,
            max_features=2,
            pre_fetched_vectors=[[0.7, 0.8]],
            output_queue=DummyOutQueue(),
            strategy_class_name="DirectCallStrategy",
            thread_limit=1,
            pre_fetched_corpus=corpus,
        )

        assert runtime_calls == [1]
        assert exit_codes == []
        assert len(captured_buffers) == 1
        assert len(captured_buffers[0]) == 0
        assert unload_calls == [True]
        assert len(out_items) == 1
        assert out_items[0]["status"] == "success"
        assert out_items[0]["plan"] == {"Direct": {"a.txt": 1}}


class TestRecursiveKMeansHelpers:
    def test_score_cluster_tfidf_terms_keywords_and_top_terms_equivalence(self):
        strategy = RecursiveKMeansStrategy()
        strategy.stop_words = {"the", "and"}
        strategy.max_features = 5

        docs = [
            "quarterly invoice budget report",
            "annual invoice budget statement",
            "[STATUS: SKIPPED]",
        ]
        keywords = strategy._get_cluster_keywords(docs)
        top_terms = strategy._get_cluster_top_terms(docs, top_n=2)

        assert keywords != "Miscellaneous"
        assert "-" in keywords
        assert all(part[0].isupper() for part in keywords.split("-"))
        assert len(top_terms.split(", ")) == 2

    def test_score_cluster_tfidf_terms_skips_status_docs_only_for_top_terms(self):
        strategy = RecursiveKMeansStrategy()
        strategy.stop_words = set()
        strategy.max_features = 5

        status_only = ["[STATUS: UNSUPPORTED]"]
        assert strategy._get_cluster_top_terms(status_only) == ""
        assert strategy._get_cluster_keywords([]) == "Miscellaneous"

    def test_populate_cluster_leaf_nodes(self):
        strategy = RecursiveKMeansStrategy()
        strategy.stop_words = set()
        strategy.max_features = 3

        target: dict = {}
        strategy._populate_cluster_leaf_nodes(
            target,
            ["a.txt", "b.txt"],
            ["tax invoice receipt", "tax invoice payment"],
        )
        assert set(target.keys()) == {"a.txt", "b.txt"}
        for fname in ("a.txt", "b.txt"):
            entry = target[fname]
            assert entry["__type__"] == "file"
            assert entry["relative_source"] == fname
            assert entry["source_path"] == fname
            assert entry["routed_by"] == "clustering"
            assert entry["match"] != "none"


class TestGGUFLifecycleHelpers:
    def test_teardown_gguf_worker_guards_minimal_stubs(self):
        class MinimalProcess:
            def is_alive(self) -> bool:
                return True

        class MinimalQueue:
            pass

        strategy: Any = GenerativeNamingStrategy()
        strategy._gguf_active = True
        strategy._gguf_session_crypto = EphemeralSessionCrypto()
        strategy._gguf_session_key = b"secret"
        strategy._gguf_input_queue = MinimalQueue()
        strategy._gguf_output_queue = MinimalQueue()
        strategy._gguf_process = MinimalProcess()

        strategy._teardown_gguf_worker(clear_session_keys=True, log_failures=True)

        assert strategy._gguf_active is False
        assert strategy._gguf_session_crypto is None
        assert strategy._gguf_session_key is None
        assert strategy._gguf_input_queue is None
        assert strategy._gguf_output_queue is None
        assert strategy._gguf_process is None

    def test_teardown_gguf_worker_preserves_session_keys_when_disabled(self):
        strategy: Any = GenerativeNamingStrategy()
        crypto_sentinel = EphemeralSessionCrypto()
        strategy._gguf_active = True
        strategy._gguf_session_crypto = crypto_sentinel
        strategy._gguf_session_key = b"key-sentinel"
        proc = MagicMock()
        proc.is_alive.return_value = True
        in_q = MagicMock()
        out_q = MagicMock()
        strategy._gguf_process = proc
        strategy._gguf_input_queue = in_q
        strategy._gguf_output_queue = out_q

        strategy._teardown_gguf_worker(clear_session_keys=False)

        in_q.cancel_join_thread.assert_called_once()
        in_q.close.assert_called_once()
        out_q.cancel_join_thread.assert_called_once()
        out_q.close.assert_called_once()
        proc.terminate.assert_called_once()
        proc.kill.assert_called_once()
        proc.close.assert_called_once()
        assert strategy._gguf_session_crypto is crypto_sentinel
        assert strategy._gguf_session_key == b"key-sentinel"

    def test_iter_generative_bundle_paths_ordering_and_flags(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        app_dir = tmp_path / "appdir"
        mei_dir = tmp_path / "meipass"
        exe_dir = tmp_path / "dist"
        exe_file = exe_dir / "sortify"

        monkeypatch.setattr("smart_autosorter.config.get_app_dir", lambda: app_dir)
        monkeypatch.setattr(
            "smart_autosorter.core.path_utils.get_meipass_dir", lambda: str(mei_dir)
        )
        monkeypatch.setattr(
            "smart_autosorter.core.path_utils.is_packaged", lambda: True
        )
        monkeypatch.setattr("sys.executable", str(exe_file))

        paths_with_bundles = GenerativeNamingStrategy._iter_generative_bundle_paths(
            include_model_bundles=True,
            use_executable_when_packaged=True,
        )
        assert paths_with_bundles[0] == os.path.join(
            str(mei_dir), "offline_bundle", "generative_naming"
        )
        assert paths_with_bundles[1] == os.path.join(
            str(exe_dir), "offline_bundle", "generative_naming"
        )
        assert paths_with_bundles[2] == str(app_dir / "generative_naming")
        assert paths_with_bundles[3] == str(app_dir / "models" / "generative_naming")
        assert paths_with_bundles[4] == os.path.join(
            str(mei_dir), "offline_bundle", "model"
        )
        assert paths_with_bundles[5] == os.path.join(
            str(exe_dir), "offline_bundle", "model"
        )
        assert paths_with_bundles[6] == str(app_dir / "model")

        paths_no_bundles = GenerativeNamingStrategy._iter_generative_bundle_paths(
            include_model_bundles=False,
            use_executable_when_packaged=True,
        )
        assert len(paths_no_bundles) == 4

    def test_verify_gguf_weights_and_runtime_modes(self):
        strategy = GenerativeNamingStrategy()
        strategy.model_path = "/tmp/fake.gguf"

        with (
            patch(
                "smart_autosorter.core.downloader.find_first_gguf_file",
                return_value="/tmp/fake.gguf",
            ),
            patch(
                "smart_autosorter.core.downloader.validate_gguf_file",
                return_value=(False, "corrupt header"),
            ),
        ):
            assert (
                strategy._verify_gguf_weights_and_runtime(
                    check_integrity=False, raise_on_invalid=False
                )
                is False
            )
            assert strategy.is_degraded is True
            assert strategy.suggested_recovery_action == "CONFIGURE_GENERATIVE_MODEL"

            with pytest.raises(ValueError, match="corrupt header"):
                strategy._verify_gguf_weights_and_runtime(
                    check_integrity=False, raise_on_invalid=True
                )

        strategy._reset_degradation_state()
        strategy._gguf_failed = False
        with (
            patch(
                "smart_autosorter.core.downloader.find_first_gguf_file",
                return_value="/tmp/fake.gguf",
            ),
            patch(
                "smart_autosorter.core.downloader.validate_gguf_file",
                return_value=(True, "ok"),
            ),
            patch(
                "smart_autosorter.core.downloader.is_llama_cpp_available",
                return_value=False,
            ),
        ):
            assert (
                strategy._verify_gguf_weights_and_runtime(
                    check_integrity=False, raise_on_invalid=True
                )
                is False
            )
            assert strategy._gguf_failed is True
            assert strategy.suggested_recovery_action == "INSTALL_ML_EXTRA"


class TestEmbeddingAndExemplarHelpers:
    def test_is_supported_text_filepath_filters_media_and_unsupported(self):
        class FakeRegistry:
            def is_supported(self, ext: str) -> bool:
                return ext in {".txt", ".pdf", ".png"}

        reg = FakeRegistry()
        assert ".png" in _NON_TEXT_MEDIA_EXTS
        assert _is_supported_text_filepath("notes/report.txt", reg) is True
        assert _is_supported_text_filepath("notes/REPORT.PDF", reg) is True
        assert _is_supported_text_filepath("images/photo.png", reg) is False
        assert _is_supported_text_filepath("archive/data.bin", reg) is False
        assert _is_supported_text_filepath("", reg) is False

    def test_filter_cluster_documents_sanitize_modes(self):
        docs = ["[STATUS: SKIPPED]", "   ", "Budget report 2026"]
        assert GenerativeNamingStrategy._filter_cluster_documents(
            docs, sanitize=False
        ) == ["Budget report 2026"]
        assert GenerativeNamingStrategy._filter_cluster_documents(
            docs, sanitize=True
        ) == ["Budget report 2026"]

        only_status = ["[STATUS: SKIPPED]"]
        assert (
            GenerativeNamingStrategy._filter_cluster_documents(
                only_status, sanitize=False
            )
            == only_status
        )
        assert GenerativeNamingStrategy._filter_cluster_documents(
            only_status, sanitize=True
        ) == ["[STATUS: SKIPPED]"]

    def test_rank_tfidf_historical_examples_and_format_few_shot_context(self):
        strategy = GenerativeNamingStrategy()
        strategy.stop_words = {"the", "and"}

        historical = [
            {"text": "quarterly tax invoice receipt", "target_path": "Finance/Taxes"},
            {"text": "garden planting watering schedule", "target_path": "Home/Garden"},
        ]
        ranked = strategy._rank_tfidf_historical_examples(
            historical, ["annual tax invoice receipt"]
        )
        assert len(ranked) == 1
        assert ranked[0][0]["target_path"] == "Finance/Taxes"

        formatted = GenerativeNamingStrategy._format_few_shot_context(
            ranked, fallback_to_basename=False, folder_key="target_path"
        )
        assert "Example 1:" in formatted
        assert "Folder Name: Finance/Taxes" in formatted

        basename_formatted = GenerativeNamingStrategy._format_few_shot_context(
            [
                (
                    {
                        "filepath": "dir/annual_summary.txt",
                        "user_verified_target_path": "Finance",
                        "text": "",
                    },
                    0.9,
                )
            ],
            fallback_to_basename=True,
            folder_key="user_verified_target_path",
        )
        assert "Document: annual_summary.txt" in basename_formatted
        assert "Folder Name: Finance" in basename_formatted

    def test_sanitize_or_fallback_folder_name(self):
        strategy = GenerativeNamingStrategy()
        strategy.stop_words = set()
        strategy.max_features = 3

        assert (
            strategy._sanitize_or_fallback_folder_name(
                "Quarterly Reports!!!", ["quarterly financial report"]
            )
            == "Quarterly Reports"
        )
        # Too-short candidate falls back to TF-IDF keywords
        fallback = strategy._sanitize_or_fallback_folder_name(
            "a", ["quarterly financial report"]
        )
        assert fallback != "a"
        assert len(fallback) >= 2

    def test_create_ready_embedding_manager_re_reads_model_path(self):
        strategy = GenerativeNamingStrategy()
        strategy.model_path = "/path/one"

        mock_mgr = MagicMock()
        mock_mgr.is_mock = False
        mock_mgr.is_reconstruction_active.return_value = False

        with patch(
            "smart_autosorter.core.semantic_embeddings.SemanticEmbeddingManager",
            return_value=mock_mgr,
        ) as mock_cls:
            res1 = strategy._create_ready_embedding_manager(object())
            strategy.model_path = "/path/two"
            res2 = strategy._create_ready_embedding_manager(object())

        assert res1 is mock_mgr
        assert res2 is mock_mgr
        assert mock_cls.call_args_list[0].kwargs["model_path"] == "/path/one"
        assert mock_cls.call_args_list[1].kwargs["model_path"] == "/path/two"


class TestSmallBatchClusteringHardening:
    def test_dedup_nested_labels_collapses_token_swapped_and_grandparent_repeats(self):
        file_leaf = {
            "__type__": "file",
            "relative_source": "doc.txt",
            "source_path": "doc.txt",
            "routed_by": "clustering",
            "match": "renewal",
        }
        nested = {
            "Includes-Annual": {
                "Renewal-Plan": {
                    "Annual-Includes": {
                        "Plan-Renewal": {
                            "doc.txt": file_leaf,
                        }
                    }
                }
            }
        }
        deduped = RecursiveKMeansStrategy._dedup_nested_labels(
            "Annual-Includes", nested
        )
        assert deduped == {"Renewal-Plan": {"doc.txt": file_leaf}}

    def test_cluster_recursive_respects_minimum_split_threshold(self):
        strategy = RecursiveKMeansStrategy()
        strategy.max_folders = 3
        strategy.max_depth = 5
        strategy.max_features = 3
        strategy.stop_words = set()
        strategy._error = 0.0

        assert strategy.MIN_RECURSIVE_SPLIT_DOCS >= 6

        five_fns = [f"doc_{i}.txt" for i in range(5)]
        five_docs = [
            "invoice ledger payment tax",
            "invoice receipt tax accounting",
            "kernel compiler assembly memory",
            "kernel driver syscall memory",
            "medical clinic patient prescription",
        ]
        # Below MIN_RECURSIVE_SPLIT_DOCS at depth >= 2, must stop recursing (flat leaves)
        flat_plan = strategy._cluster_recursive(five_fns, five_docs, depth=2)
        assert set(flat_plan.keys()) == set(five_fns)
        assert all(
            isinstance(v, dict) and v.get("__type__") == "file"
            for v in flat_plan.values()
        )

        # At MIN_RECURSIVE_SPLIT_DOCS (6 docs) with depth < max_depth, splitting is permitted
        six_fns = [*five_fns, "doc_5.txt"]
        six_docs = [*five_docs, "medical hospital surgery prescription"]
        split_plan = strategy._cluster_recursive(six_fns, six_docs, depth=2)
        assert any(
            isinstance(v, dict) and v.get("__type__") != "file"
            for v in split_plan.values()
        )

    def test_nine_doc_short_text_corpus_has_no_repeated_ancestors_or_glue_stop_words(
        self,
    ):
        from smart_autosorter.config import Settings

        default_stop_words = Settings.model_fields["STOP_WORDS"].default
        for required_stop in (
            "includes",
            "between",
            "annual",
            "monthly",
            "quarterly",
            "notes",
            "summary",
            "review",
        ):
            assert required_stop in default_stop_words

        filenames = [f"sample_{i}.txt" for i in range(9)]
        documents = [
            "Annual summary includes vendor invoice ledger between quarterly review notes",
            "Monthly review notes includes tax withholding invoice summary between cycles",
            "Quarterly summary includes payroll ledger reconciliation review notes",
            "Annual notes includes patient pharmacy prescription between clinic review",
            "Monthly summary includes radiology diagnosis prescription review notes",
            "Quarterly notes includes hospital cardiology clinic review summary",
            "Annual review includes kubernetes container deployment between notes",
            "Monthly notes includes docker pipeline telemetry summary review",
            "Quarterly summary includes terraform cluster infrastructure review notes",
        ]

        strategy = RecursiveKMeansStrategy()
        strategy.run_in_subprocess = False
        plan, _error = strategy.generate_plan(
            filenames=filenames,
            documents=documents,
            max_folders=4,
            stop_words=set(default_stop_words),
            max_depth=5,
            max_features=3,
        )
        plan_dict = plan.plan if hasattr(plan, "plan") else plan

        banned_tokens = {
            "includes",
            "between",
            "annual",
            "monthly",
            "quarterly",
            "notes",
            "summary",
            "review",
        }
        seen_leaves: set[str] = set()

        def _walk(
            node: dict[str, Any],
            ancestors: list[str],
            ancestor_tokens: list[frozenset[str]],
        ) -> None:
            for key, value in node.items():
                if isinstance(value, dict) and value.get("__type__") == "file":
                    seen_leaves.add(key)
                    continue
                assert isinstance(value, dict)
                norm_key = key.strip().lower()
                tokens = RecursiveKMeansStrategy._normalize_label_tokens(key)
                assert norm_key not in ancestors, (
                    f"Repeated ancestor label '{key}' under {ancestors}"
                )
                assert tokens not in ancestor_tokens, (
                    f"Token-swapped ancestor label '{key}' under {ancestors}"
                )
                assert not (tokens & banned_tokens), (
                    f"Generic stop word leaked into folder label '{key}'"
                )
                _walk(value, [*ancestors, norm_key], [*ancestor_tokens, tokens])

        _walk(plan_dict, [], [])
        assert seen_leaves == set(filenames)
