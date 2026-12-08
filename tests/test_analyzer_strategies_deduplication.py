"""Equivalence and regression tests for consolidated analyzer_strategies helpers."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from app.core.analyzer_strategies import (
    _NON_TEXT_MEDIA_EXTS,
    GenerativeNamingStrategy,
    RecursiveKMeansStrategy,
    _is_supported_text_filepath,
    _send_worker_ipc_response,
    _unpack_worker_ipc_payload,
    decrypt_ipc_payload,
)
from app.core.crypto import EphemeralSessionCrypto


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

        monkeypatch.setattr("app.config.get_app_dir", lambda: app_dir)
        monkeypatch.setattr("app.core.path_utils.get_meipass_dir", lambda: str(mei_dir))
        monkeypatch.setattr("app.core.path_utils.is_packaged", lambda: True)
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
                "app.core.downloader.find_first_gguf_file",
                return_value="/tmp/fake.gguf",
            ),
            patch(
                "app.core.downloader.validate_gguf_file",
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
                "app.core.downloader.find_first_gguf_file",
                return_value="/tmp/fake.gguf",
            ),
            patch("app.core.downloader.validate_gguf_file", return_value=(True, "ok")),
            patch("app.core.downloader.is_llama_cpp_available", return_value=False),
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
            "app.core.semantic_embeddings.SemanticEmbeddingManager",
            return_value=mock_mgr,
        ) as mock_cls:
            res1 = strategy._create_ready_embedding_manager(object())
            strategy.model_path = "/path/two"
            res2 = strategy._create_ready_embedding_manager(object())

        assert res1 is mock_mgr
        assert res2 is mock_mgr
        assert mock_cls.call_args_list[0].kwargs["model_path"] == "/path/one"
        assert mock_cls.call_args_list[1].kwargs["model_path"] == "/path/two"
