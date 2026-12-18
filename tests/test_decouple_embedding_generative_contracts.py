"""Regression tests for decoupling ONNX embedding and generative model contracts."""

from __future__ import annotations

import hashlib
import importlib.machinery
import importlib.util
import struct
import sys
import types
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from app.config import AppSettings
from app.core.analyzer import IncrementalAnalyzer
from app.core.analyzer_strategies import GenerativeNamingStrategy, clustering_registry
from app.core.db import Database
from app.core.db_conn import clear_connection_cache
from app.core.db_worker import DBWorker
from app.core.downloader import (
    _VERIFICATION_CACHE,
    DownloadManager,
    get_ai_runtime_state,
)
from app.core.exceptions import HashVerificationError
from app.core.hashes_registry import HASHES
from app.core.model_registry import SharedModelRegistry
from app.core.semantic_embeddings import SemanticEmbeddingManager
from app.core.session import AppSession
from app.core.verifier import check_ai_status


def _write_valid_gguf(path: Path, version: int = 3) -> Path:
    """Write a minimal structurally valid GGUF file whose hash differs from pinned digests."""
    payload = b"GGUF" + struct.pack("<IQQ", version, 1, 2) + b"custom-gguf-payload"
    path.write_bytes(payload)
    return path


def _create_valid_onnx_bundle(bundle_dir: Path) -> tuple[Path, dict[str, str]]:
    """Create a complete ONNX embedding bundle and return (dir, sha256_map)."""
    bundle_dir.mkdir(parents=True, exist_ok=True)
    payloads = {
        "config.json": b'{"model_type": "bert", "hidden_size": 384}',
        "model.onnx": b"valid-onnx-model-bytes",
        "special_tokens_map.json": b'{"cls_token": "[CLS]"}',
        "tokenizer.json": b'{"version": "1.0"}',
        "tokenizer_config.json": b'{"do_lower_case": true}',
        "version.txt": b"1.0.0",
        "vocab.txt": b"[PAD]\n[UNK]\n[CLS]\n[SEP]\n",
    }
    hashes: dict[str, str] = {}
    for fname, content in payloads.items():
        (bundle_dir / fname).write_bytes(content)
        hashes[fname] = hashlib.sha256(content).hexdigest()
    return bundle_dir, hashes


@pytest.fixture
def isolated_db(tmp_path: Path):
    """Create an isolated SQLite database backed by a dedicated DBWorker."""
    worker = DBWorker()
    db = Database(tmp_path / "contracts.db", worker)
    yield db
    worker.stop()
    clear_connection_cache()


def test_generative_session_preserves_onnx_health_and_active_badge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC 1: SORTING_STRATEGY='generative' with valid .gguf + ONNX keeps onnx_embeddings HEALTHY and [AI: Active]."""
    app_dir = tmp_path / "app_dir"
    onnx_dir, onnx_hashes = _create_valid_onnx_bundle(app_dir / "model")
    gguf_file = _write_valid_gguf(tmp_path / "custom.gguf")
    workspace = tmp_path / "workspace"
    workspace.mkdir()

    monkeypatch.setenv("AUTOSORTER_APP_DIR", str(app_dir))
    monkeypatch.delenv("GENERATIVE_NAMING_PATH", raising=False)
    monkeypatch.setattr(SemanticEmbeddingManager, "validate_on_init", True)

    SharedModelRegistry._instance = None
    registry = SharedModelRegistry.get_instance()
    registry.register_expected_hashes("model_download", onnx_hashes)
    registry.record_model_health("onnx_embeddings", status="HEALTHY")
    monkeypatch.setitem(HASHES, "model_download", dict(onnx_hashes))
    _VERIFICATION_CACHE.clear()
    DownloadManager.reset_instance()

    real_find_spec = importlib.util.find_spec
    monkeypatch.setattr(
        importlib.util,
        "find_spec",
        lambda name, pkg=None: (
            importlib.machinery.ModuleSpec("onnxruntime", loader=None)
            if name == "onnxruntime"
            else real_find_spec(name, pkg)
        ),
    )

    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    settings.AI_CONSENT_GRANTED = True
    settings.SORTING_STRATEGY = "generative"
    settings.GENERATIVE_MODEL_PATH = str(gguf_file)

    with patch.object(registry, "_probe_onnx_output_dimensions", return_value=384):
        session = AppSession(settings, base_dir=str(workspace))
        try:
            gen_strat = clustering_registry.get_strategy("generative")
            assert isinstance(gen_strat, GenerativeNamingStrategy)
            assert gen_strat.model_path == str(gguf_file.resolve())
            assert gen_strat.embedding_model_path == str(onnx_dir)

            emb_mgr = gen_strat._create_ready_embedding_manager(session.db)
            assert emb_mgr is not None
            assert emb_mgr.is_mock is False
            assert emb_mgr.is_degraded is False
            assert emb_mgr.model_path == str(onnx_dir)

            assert registry.get_model_health("onnx_embeddings")["status"] == "HEALTHY"

            runtime_state = get_ai_runtime_state(settings=settings)
            assert runtime_state["state"] == "active"
            assert runtime_state["badge"] == "[AI: Active]"
        finally:
            session.close()
            SharedModelRegistry._instance = None
            DownloadManager.reset_instance()
            _VERIFICATION_CACHE.clear()


def test_all_four_strategy_embedding_call_sites_use_onnx_path_not_gguf(
    isolated_db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC 2: All four semantic embedding call sites in GenerativeNamingStrategy pass ONNX dir, never self.model_path (.gguf)."""
    from app.core.domain_contracts import validate_corpus_prefetch_batch

    onnx_dir = tmp_path / "onnx_bundle"
    onnx_dir.mkdir()
    gguf_file = _write_valid_gguf(tmp_path / "local.gguf")
    monkeypatch.setenv("AUTOSORTER_APP_DIR", str(tmp_path / "empty_app"))

    SharedModelRegistry._instance = None
    registry = SharedModelRegistry.get_instance()
    registry.bind_settings(SimpleNamespace(AI_CONSENT_GRANTED=True, MODEL_THREADS=2))

    strategy = GenerativeNamingStrategy(model_path=str(gguf_file))
    strategy.embedding_model_path = str(onnx_dir)
    strategy.set_db_context(isolated_db, str(tmp_path))
    strategy._model_initialized = True
    strategy.generator = MagicMock()

    seen_model_paths: list[str | None] = []

    class _StubEmbeddingManager:
        is_mock = False
        is_degraded = False
        dimensions = 3

        def __init__(self, db, model_path=None, **_kwargs):
            seen_model_paths.append(model_path)
            self.model_path = model_path

        def is_reconstruction_active(self) -> bool:
            return False

        def get_vectors_batch(self, base_dir, filenames, regenerate=False):
            return {fn: [1.0, 0.0, 0.0] for fn in filenames}

        def get_embedding(self, text):
            return [1.0, 0.0, 0.0]

        def validate_vector_dimension(self, vec) -> bool:
            return len(vec) == 3

    try:
        with (
            patch(
                "app.core.semantic_embeddings.SemanticEmbeddingManager",
                _StubEmbeddingManager,
            ),
            patch.object(strategy, "_run_prompt", return_value="Quarterly Reports"),
            patch.object(strategy, "_validate_generative_runtime_before_plan"),
            patch(
                "app.core.analyzer_strategies.RecursiveKMeansStrategy.generate_plan",
                return_value=({"Group": {"a.txt": None, "b.txt": None}}, {}),
            ),
        ):
            # Call site 1: generate_plan coherence splitting
            strategy.generate_plan(
                ["a.txt", "b.txt"],
                ["alpha report", "beta report"],
                max_folders=5,
                stop_words=set(),
                max_depth=3,
                max_features=3,
            )

            # Call sites 2 & 4: _get_cluster_keywords with DB (coherence routing + DB few-shot)
            strategy.pre_fetched_corpus = None
            strategy._get_cluster_keywords(["alpha report", "beta report"])

            # Call sites 3 & 4 (pre-fetched): _get_cluster_keywords with pre_fetched_corpus
            strategy.pre_fetched_corpus = validate_corpus_prefetch_batch(
                {
                    "model_metadata": {
                        "active_model_signature": "sig",
                        "active_model_dimensions": "3",
                        "active_model_version": "1.0.0",
                    },
                    "examples": [],
                }
            )
            strategy._get_cluster_keywords(["alpha report", "beta report"])

        assert len(seen_model_paths) == 5
        assert all(p == str(onnx_dir) for p in seen_model_paths)
        assert str(gguf_file) not in seen_model_paths
    finally:
        SharedModelRegistry._instance = None


def test_resolve_default_model_path_excludes_onnx_model_directories(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Req 1: _resolve_default_model_path does not scan ONNX 'model' directories as generative bundles."""
    app_dir = tmp_path / "app_dir"
    _create_valid_onnx_bundle(app_dir / "model")
    monkeypatch.setenv("AUTOSORTER_APP_DIR", str(app_dir))
    monkeypatch.delenv("GENERATIVE_NAMING_PATH", raising=False)
    monkeypatch.setattr(
        "app.core.path_utils.get_base_path", lambda *_a, **_k: str(tmp_path / "install")
    )
    monkeypatch.setattr("app.core.path_utils.get_meipass_dir", lambda: None)

    assert GenerativeNamingStrategy._resolve_default_model_path() is None


def test_semantic_embedding_manager_gguf_path_does_not_poison_onnx_health(
    isolated_db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC 3: SemanticEmbeddingManager(db, model_path='/path/to/custom.gguf') preserves HEALTHY onnx_embeddings."""
    app_dir = tmp_path / "app_dir"
    _create_valid_onnx_bundle(app_dir / "model")
    gguf_file = _write_valid_gguf(tmp_path / "custom.gguf")
    monkeypatch.setenv("AUTOSORTER_APP_DIR", str(app_dir))
    monkeypatch.setattr(SemanticEmbeddingManager, "validate_on_init", True)

    SharedModelRegistry._instance = None
    registry = SharedModelRegistry.get_instance()
    registry.record_model_health("onnx_embeddings", status="HEALTHY")

    try:
        # Both existing and non-existent .gguf paths must leave global onnx_embeddings HEALTHY
        mgr_existing = SemanticEmbeddingManager(isolated_db, model_path=str(gguf_file))
        assert mgr_existing.is_degraded is True
        assert registry.get_model_health("onnx_embeddings")["status"] == "HEALTHY"

        mgr_missing = SemanticEmbeddingManager(
            isolated_db, model_path="/path/to/custom.gguf"
        )
        assert mgr_missing.is_degraded is True
        assert registry.get_model_health("onnx_embeddings")["status"] == "HEALTHY"

        # A random non-active directory must also not poison global health when active ONNX dir exists
        other_dir = tmp_path / "unrelated_dir"
        other_dir.mkdir()
        mgr_other = SemanticEmbeddingManager(isolated_db, model_path=str(other_dir))
        assert mgr_other.is_degraded is True
        assert registry.get_model_health("onnx_embeddings")["status"] == "HEALTHY"
    finally:
        SharedModelRegistry._instance = None


def test_check_ai_status_verifies_onnx_against_model_download_not_generative_hashes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC 4: check_ai_status with valid ONNX weights and AI_ASSISTED_NAMING=True verifies 'model_download' and succeeds."""
    app_dir = tmp_path / "app_dir"
    onnx_dir, onnx_hashes = _create_valid_onnx_bundle(app_dir / "model")

    easyocr_dir = tmp_path / "easyocr"
    easyocr_dir.mkdir()
    craft_bytes = b"craft-weights"
    lang_bytes = b"lang-weights"
    (easyocr_dir / "craft_mlt_25k.pth").write_bytes(craft_bytes)
    (easyocr_dir / "english_g2.pth").write_bytes(lang_bytes)

    monkeypatch.setenv("AUTOSORTER_APP_DIR", str(app_dir))
    monkeypatch.setenv("EASYOCR_MODULE_PATH", str(tmp_path))
    monkeypatch.setattr(
        "app.core.path_utils.get_base_path", lambda *_a, **_k: str(tmp_path / "install")
    )
    monkeypatch.setattr("app.core.path_utils.get_meipass_dir", lambda: None)

    # easyocr expects <EASYOCR_MODULE_PATH>/model
    easyocr_model_dir = tmp_path / "model"
    easyocr_model_dir.mkdir()
    (easyocr_model_dir / "craft_mlt_25k.pth").write_bytes(craft_bytes)
    (easyocr_model_dir / "english_g2.pth").write_bytes(lang_bytes)

    SharedModelRegistry._instance = None
    registry = SharedModelRegistry.get_instance()
    registry.register_expected_hashes("model_download", onnx_hashes)
    registry.register_expected_hashes(
        "easyocr",
        {
            "craft_mlt_25k.pth": hashlib.sha256(craft_bytes).hexdigest(),
            "english_g2.pth": hashlib.sha256(lang_bytes).hexdigest(),
        },
    )
    registry.register_expected_hashes("florence-2", {})

    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    settings.AI_CONSENT_GRANTED = True
    settings.AI_ASSISTED_NAMING = True
    settings.SORTING_STRATEGY = "default"

    try:
        with (
            patch("app.core.verifier.is_ml_available", return_value=True),
            patch.object(
                registry, "verify_integrity", wraps=registry.verify_integrity
            ) as spy_verify,
        ):
            is_healthy, warn_msg = check_ai_status(settings)
            assert is_healthy is True
            assert warn_msg is None
            verified_calls = [
                (call.args[0], call.args[1]) for call in spy_verify.call_args_list
            ]
            assert ("model_download", str(onnx_dir)) in verified_calls
            assert all(call[0] != "generative_naming" for call in verified_calls)

        # When SORTING_STRATEGY='generative', generative readiness is checked separately via inspect_generative_runtime_state
        gguf_file = _write_valid_gguf(tmp_path / "local.gguf")
        settings.SORTING_STRATEGY = "generative"
        settings.GENERATIVE_MODEL_PATH = str(gguf_file)
        with (
            patch("app.core.verifier.is_ml_available", return_value=True),
            patch("app.core.downloader.is_llama_cpp_available", return_value=True),
        ):
            is_healthy_gen, warn_gen = check_ai_status(settings)
            assert is_healthy_gen is True
            assert warn_gen is None

        settings.GENERATIVE_MODEL_PATH = str(tmp_path / "missing.gguf")
        with (
            patch("app.core.verifier.is_ml_available", return_value=True),
            patch("app.core.downloader.is_llama_cpp_available", return_value=True),
        ):
            is_healthy_missing, warn_missing = check_ai_status(settings)
            assert is_healthy_missing is False
            assert warn_missing is not None
            assert "generative model integrity check failed" in warn_missing.lower()
    finally:
        SharedModelRegistry._instance = None


def test_get_generative_model_rejects_gguf_and_loads_pytorch_without_model_gguf(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC 5: get_generative_model rejects .gguf with a clear contract error and loads valid PyTorch bundle without model.gguf."""
    gguf_file = _write_valid_gguf(tmp_path / "custom.gguf")
    pytorch_dir = tmp_path / "pytorch_bundle"
    pytorch_dir.mkdir()
    config_bytes = b'{"model_type": "t5"}'
    (pytorch_dir / "config.json").write_bytes(config_bytes)
    config_hash = hashlib.sha256(config_bytes).hexdigest()

    SharedModelRegistry._instance = None
    registry = SharedModelRegistry.get_instance()
    registry.bind_settings(SimpleNamespace(AI_CONSENT_GRANTED=True, MODEL_THREADS=2))
    # Register both config.json and model.gguf (mirroring HASHES["generative_naming"])
    registry.register_expected_hashes(
        "generative_naming",
        {
            "config.json": config_hash,
            "model.gguf": "a" * 64,
        },
    )

    try:
        # 1. Rejects .gguf file with clear ValueError (NOT HashVerificationError against config.json)
        with pytest.raises(ValueError, match="not GGUF files") as exc_info:
            registry.get_generative_model(str(gguf_file))
        assert not isinstance(exc_info.value, HashVerificationError)

        # 2. Loads valid PyTorch directory without requiring model.gguf
        mock_torch = types.SimpleNamespace(
            set_num_threads=MagicMock(),
            nn=types.SimpleNamespace(Linear=object),
            qint8="qint8",
            quantization=types.SimpleNamespace(quantize_dynamic=lambda m, *_a, **_k: m),
        )
        mock_transformers = types.SimpleNamespace(
            AutoTokenizer=types.SimpleNamespace(
                from_pretrained=MagicMock(return_value="tok")
            ),
            AutoModelForSeq2SeqLM=types.SimpleNamespace(
                from_pretrained=MagicMock(return_value="model")
            ),
            AutoModelForCausalLM=types.SimpleNamespace(from_pretrained=MagicMock()),
            pipeline=MagicMock(return_value="gen_pipeline"),
        )
        with patch.dict(
            sys.modules, {"torch": mock_torch, "transformers": mock_transformers}
        ):
            gen, task, tok = registry.get_generative_model(str(pytorch_dir))
            assert gen == "gen_pipeline"
            assert task == "text2text-generation"
            assert tok == "tok"
    finally:
        SharedModelRegistry._instance = None


def test_empty_file_generative_plan_delegates_to_structural_gguf_validation(
    isolated_db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Req 3: Empty-file generative plan delegates to _validate_generative_runtime_before_plan for custom .gguf."""
    gguf_file = _write_valid_gguf(tmp_path / "custom.gguf")
    workspace = tmp_path / "empty_ws"
    workspace.mkdir()

    SharedModelRegistry._instance = None
    registry = SharedModelRegistry.get_instance()
    registry.bind_settings(SimpleNamespace(AI_CONSENT_GRANTED=True, MODEL_THREADS=2))

    gen_strat = clustering_registry.get_strategy("generative")
    assert isinstance(gen_strat, GenerativeNamingStrategy)
    prev_model_path = gen_strat.model_path
    prev_custom = getattr(gen_strat, "_custom_generative_path", False)

    try:
        gen_strat.model_path = str(gguf_file)
        setattr(gen_strat, "_custom_generative_path", True)
        gen_strat._model_initialized = False
        gen_strat._generator = None
        gen_strat._gguf_active = False

        analyzer = IncrementalAnalyzer(
            5, set(), isolated_db, strategy_name="generative", model_path=None
        )
        with patch("app.core.downloader.is_llama_cpp_available", return_value=True):
            plan = analyzer.generate_sorting_plan(base_dir=str(workspace))

        assert plan.model_status == "HEALTHY"
        assert gen_strat.is_degraded is False
    finally:
        gen_strat.model_path = prev_model_path
        setattr(gen_strat, "_custom_generative_path", prev_custom)
        SharedModelRegistry._instance = None
