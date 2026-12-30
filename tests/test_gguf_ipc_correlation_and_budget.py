"""Regression tests for GGUF IPC correlation, worker recycling, and prompt token budgets."""

import queue
import sys
import threading
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import MagicMock, patch

import pytest

from app.core.analyzer_strategies import (
    GenerativeNamingStrategy,
    _estimate_prompt_tokens,
    gguf_worker_main,
)
from app.core.crypto import (
    EphemeralSessionCrypto,
    decrypt_ipc_payload,
    encrypt_ipc_payload,
)
from app.core.model_registry import SharedModelRegistry


@pytest.fixture(autouse=True)
def _bind_consented_settings():
    registry = SharedModelRegistry.get_instance()
    registry.bind_settings(SimpleNamespace(AI_CONSENT_GRANTED=True, MODEL_THREADS=2))
    registry.record_model_health("generative_naming", status="HEALTHY")
    yield
    registry.record_model_health("generative_naming", status="HEALTHY")
    registry.clear_cached_settings()


def test_gguf_worker_echoes_request_id_on_success_and_error_plaintext_and_encrypted():
    """Verify gguf_worker_main echoes request_id on success and error frames (plaintext & encrypted)."""
    crypto = EphemeralSessionCrypto()
    session_key = crypto.session_key
    assert session_key is not None

    for use_encryption in (False, True):
        input_q: queue.Queue = queue.Queue()
        output_q: queue.Queue = queue.Queue()

        task_ok = {"request_id": "req-ok-1", "prompt": "Short prompt", "max_tokens": 10}
        task_err = {
            "request_id": "req-err-2",
            "prompt": "Trigger failure",
            "max_tokens": 10,
        }
        task_grammar_err = {
            "request_id": "req-gram-3",
            "prompt": "Bad grammar",
            "max_tokens": 10,
            "grammar": "broken_grammar",
        }

        def _wrap(payload):
            if use_encryption:
                return encrypt_ipc_payload(payload, session_key)
            return payload

        def _unwrap(raw):
            if use_encryption and isinstance(raw, bytes):
                return decrypt_ipc_payload(raw, session_key)
            return raw

        mock_llm = MagicMock()

        def _llm_side_effect(prompt, **kwargs):
            if "Trigger failure" in prompt:
                raise RuntimeError("boom during generation")
            return {"choices": [{"text": "Invoice Archive"}]}

        mock_llm.side_effect = _llm_side_effect
        mock_llama_module = MagicMock()
        mock_llama_module.Llama = MagicMock(return_value=mock_llm)
        mock_llama_module.LlamaGrammar.from_string.side_effect = ValueError("bad gbnf")

        input_q.put(_wrap(task_ok))
        input_q.put(_wrap(task_err))
        input_q.put(_wrap(task_grammar_err))
        input_q.put(None)

        with patch.dict(sys.modules, {"llama_cpp": mock_llama_module}):
            with patch("os.walk", return_value=[("/dummy", [], ["model.gguf"])]):
                gguf_worker_main(
                    "/dummy",
                    input_q,
                    output_q,
                    n_threads=1,
                    session_key=session_key if use_encryption else None,
                )

        assert output_q.get() == {"status": "ready"}

        res_ok = _unwrap(output_q.get())
        assert res_ok == {"text": "Invoice Archive", "request_id": "req-ok-1"}

        res_err = _unwrap(output_q.get())
        assert res_err["request_id"] == "req-err-2"
        assert "Generation failed: boom during generation" in res_err["error"]

        res_gram = _unwrap(output_q.get())
        assert res_gram["request_id"] == "req-gram-3"
        assert "Grammar compilation failed" in res_gram["error"]


def test_run_prompt_discards_stale_request_id_and_returns_matching_response():
    """Verify _run_prompt discards mismatched request_id frames while deadline remains."""
    crypto = EphemeralSessionCrypto()
    session_key = crypto.session_key
    assert session_key is not None

    strategy = GenerativeNamingStrategy()
    strategy._gguf_active = True
    strategy._gguf_failed = False
    strategy._gguf_session_key = session_key
    strategy._gguf_process = MagicMock()
    strategy._gguf_process.is_alive.return_value = True

    input_q: queue.Queue = queue.Queue()
    output_q: queue.Queue = queue.Queue()
    strategy._gguf_input_queue = cast(Any, input_q)
    strategy._gguf_output_queue = cast(Any, output_q)

    # Pre-seed a stale response from an earlier request
    output_q.put(
        encrypt_ipc_payload(
            {"request_id": "stale-req-0", "text": "Wrong Stale Folder"},
            session_key,
        )
    )

    def _responder():
        raw_task = input_q.get(timeout=2.0)
        task = decrypt_ipc_payload(raw_task, session_key)
        output_q.put(
            encrypt_ipc_payload(
                {"request_id": task["request_id"], "text": "Matched Fresh Folder"},
                session_key,
            )
        )

    worker_thread = threading.Thread(target=_responder, daemon=True)
    worker_thread.start()

    result = strategy._run_prompt("Documents: quarterly balance sheet", 15)
    worker_thread.join(timeout=2.0)

    assert result == "Matched Fresh Folder"
    assert strategy._gguf_active is True


def test_timeout_tears_down_worker_and_never_leaks_delayed_name_into_next_clusters(
    tmp_path,
):
    """Regression: request 1 timeout tears down worker and never leaks its delayed name into requests 2 and 3."""
    gguf_file = tmp_path / "model.gguf"
    gguf_file.write_bytes(b"GGUF\x00\x00\x00\x00")

    strategy = GenerativeNamingStrategy(model_path=str(tmp_path))
    strategy._max_gguf_restarts = 2

    worker_instances: list[dict] = []

    class _FakeQueue:
        def __init__(self):
            self.q: queue.Queue = queue.Queue()
            self.closed = False
            self.cancelled_join = False

        def put(self, item):
            self.q.put(item)

        def get_nowait(self):
            return self.q.get_nowait()

        def cancel_join_thread(self):
            self.cancelled_join = True

        def close(self):
            self.closed = True

    class _FakeProcess:
        def __init__(self, target: Any = None, args: tuple[Any, ...] = ()):
            self.target = target
            self.args = args
            self.terminated = False
            self.closed = False
            self._alive = True

        def start(self):
            input_q, output_q = self.args[1], self.args[2]
            session_key = self.args[4]
            worker_id = len(worker_instances) + 1
            worker_instances.append(
                {
                    "id": worker_id,
                    "proc": self,
                    "input_q": input_q,
                    "output_q": output_q,
                    "session_key": session_key,
                }
            )
            output_q.put({"status": "ready"})

        def is_alive(self):
            return self._alive and not self.terminated

        def terminate(self):
            self.terminated = True
            self._alive = False

        def join(self, timeout=None):
            return None

        def kill(self):
            self._alive = False

        def close(self):
            self.closed = True

    call_index = 0

    def _fake_queue_get(q, timeout=8.0):
        nonlocal call_index
        # Ready handshake comes directly from the fake queue
        try:
            item = q.get_nowait()
            if isinstance(item, dict) and item.get("status") == "ready":
                return item
        except queue.Empty:
            pass

        call_index += 1
        active_worker = worker_instances[-1]
        raw_task = active_worker["input_q"].q.get_nowait()
        task = decrypt_ipc_payload(raw_task, active_worker["session_key"])
        req_id = task["request_id"]

        if call_index == 1:
            # Simulate request 1 timing out while the old worker later pushes a delayed answer
            active_worker["output_q"].put(
                encrypt_ipc_payload(
                    {"request_id": req_id, "text": "Delayed Request One Folder"},
                    active_worker["session_key"],
                )
            )
            raise queue.Empty

        if "medical" in task["prompt"].lower():
            folder = "Medical Records"
        elif "travel" in task["prompt"].lower():
            folder = "Travel Itineraries"
        else:
            folder = "General Archive"
        return encrypt_ipc_payload(
            {"request_id": req_id, "text": folder},
            active_worker["session_key"],
        )

    with (
        patch.object(strategy, "_verify_gguf_weights_and_runtime", return_value=True),
        patch(
            "app.core.analyzer_strategies.multiprocessing.Queue",
            side_effect=_FakeQueue,
        ),
        patch(
            "app.core.analyzer_strategies.multiprocessing.Process",
            side_effect=_FakeProcess,
        ),
        patch(
            "app.core.analyzer_strategies.cooperative_queue_get",
            side_effect=_fake_queue_get,
        ),
    ):
        # Request 1 times out -> worker torn down, queues closed, TF-IDF fallback returned
        name_1 = strategy._get_cluster_keywords(
            ["quarterly tax ledger audit report", "annual tax ledger summary"]
        )
        assert name_1 != "Delayed Request One Folder"
        assert strategy._gguf_active is False
        assert strategy._gguf_input_queue is None
        assert strategy._gguf_output_queue is None
        assert strategy._gguf_process is None
        assert len(worker_instances) == 1
        assert worker_instances[0]["proc"].terminated is True
        assert worker_instances[0]["input_q"].closed is True
        assert worker_instances[0]["output_q"].closed is True

        # Request 2 respawns a fresh worker and receives its own accurate folder name
        name_2 = strategy._get_cluster_keywords(
            ["medical lab blood test results", "medical clinic patient chart"]
        )
        assert name_2 == "Medical Records"
        assert len(worker_instances) == 2
        assert strategy._gguf_active is True

        # Request 3 reuses the healthy respawned worker and receives its own accurate folder name
        name_3 = strategy._get_cluster_keywords(
            ["travel flight boarding pass", "travel hotel reservation itinerary"]
        )
        assert name_3 == "Travel Itineraries"
        assert len(worker_instances) == 2


def test_corrupted_frame_triggers_worker_teardown():
    """Verify corrupted/malformed IPC frames tear down the GGUF worker."""
    strategy = GenerativeNamingStrategy()
    strategy._gguf_active = True
    strategy._gguf_failed = False
    mock_proc = MagicMock()
    mock_proc.is_alive.return_value = True
    mock_in_q = MagicMock()
    mock_out_q = MagicMock()
    strategy._gguf_process = mock_proc
    strategy._gguf_input_queue = mock_in_q
    strategy._gguf_output_queue = mock_out_q

    with patch(
        "app.core.analyzer_strategies.cooperative_queue_get",
        return_value="corrupted-non-dict-frame",
    ):
        with pytest.raises(RuntimeError, match="Generative naming worker failure"):
            strategy._run_prompt("Test prompt", 15)

    assert strategy._gguf_active is False
    assert strategy._gguf_process is None
    assert strategy._gguf_input_queue is None
    assert strategy._gguf_output_queue is None
    mock_proc.terminate.assert_called_once()
    mock_in_q.close.assert_called_once()
    mock_out_q.close.assert_called_once()


def test_bounded_respawn_exhaustion_degrades_to_tfidf_with_degraded_fallback(tmp_path):
    """Verify repeated timeouts respawn up to the cap, then degrade to TF-IDF with DEGRADED_FALLBACK."""
    gguf_file = tmp_path / "model.gguf"
    gguf_file.write_bytes(b"GGUF\x00\x00\x00\x00")

    strategy = GenerativeNamingStrategy(model_path=str(tmp_path))
    strategy._max_gguf_restarts = 2
    spawn_count = 0

    class _FakeQueue:
        def __init__(self):
            self.items = []

        def put(self, item):
            self.items.append(item)

        def get_nowait(self):
            if self.items:
                return self.items.pop(0)
            raise queue.Empty

        def cancel_join_thread(self):
            return None

        def close(self):
            return None

    class _FakeProcess:
        def __init__(self, target: Any = None, args: tuple[Any, ...] = ()):
            self.args = args
            self._alive = True

        def start(self):
            nonlocal spawn_count
            spawn_count += 1
            self.args[2].put({"status": "ready"})

        def is_alive(self):
            return self._alive

        def terminate(self):
            self._alive = False

        def join(self, timeout=None):
            return None

        def kill(self):
            self._alive = False

        def close(self):
            return None

    def _always_timeout_after_ready(q, timeout=8.0):
        try:
            item = q.get_nowait()
            if isinstance(item, dict) and item.get("status") == "ready":
                return item
        except queue.Empty:
            pass
        raise queue.Empty

    with (
        patch.object(strategy, "_verify_gguf_weights_and_runtime", return_value=True),
        patch(
            "app.core.analyzer_strategies.multiprocessing.Queue",
            side_effect=_FakeQueue,
        ),
        patch(
            "app.core.analyzer_strategies.multiprocessing.Process",
            side_effect=_FakeProcess,
        ),
        patch(
            "app.core.analyzer_strategies.cooperative_queue_get",
            side_effect=_always_timeout_after_ready,
        ),
        patch.object(strategy, "_iter_generative_bundle_paths", return_value=[]),
    ):
        # Attempt 1 (initial spawn) -> timeout, restart 1/2 allowed
        res1 = strategy._get_cluster_keywords(
            ["quarterly budget spreadsheet", "budget revenue forecast"]
        )
        assert isinstance(res1, str) and res1
        assert spawn_count == 1
        assert strategy._gguf_failed is False

        # Attempt 2 (respawn 1) -> timeout, restart 2/2 allowed
        res2 = strategy._get_cluster_keywords(
            ["quarterly budget spreadsheet", "budget revenue forecast"]
        )
        assert isinstance(res2, str) and res2
        assert spawn_count == 2
        assert strategy._gguf_failed is False

        # Attempt 3 (respawn 2) -> timeout, cap exhausted -> DEGRADED_FALLBACK
        res3 = strategy._get_cluster_keywords(
            ["quarterly budget spreadsheet", "budget revenue forecast"]
        )
        assert isinstance(res3, str) and res3
        assert spawn_count == 3
        assert strategy._gguf_failed is True
        assert strategy._gguf_active is False
        assert strategy.is_degraded is True
        assert strategy.degradation_state == "DEGRADED_FALLBACK"
        health = SharedModelRegistry.get_instance().get_model_health(
            "generative_naming"
        )
        assert health["status"] == "DEGRADED_FALLBACK"

        # Attempt 4 does NOT spawn another worker; stays in deterministic TF-IDF fallback
        res4 = strategy._get_cluster_keywords(
            ["quarterly budget spreadsheet", "budget revenue forecast"]
        )
        assert isinstance(res4, str) and res4
        assert spawn_count == 3


def test_format_few_shot_context_caps_folder_name_length():
    """Verify _format_few_shot_context caps excessively long folder_name values."""
    huge_folder_name = "Finance/" + ("VeryLongSegment" * 30)
    examples = [
        ({"text": "Quarterly earnings report", "target_path": huge_folder_name}, 0.9)
    ]

    formatted = GenerativeNamingStrategy._format_few_shot_context(
        examples, folder_key="target_path"
    )
    folder_line = [
        line for line in formatted.splitlines() if line.startswith("Folder Name: ")
    ][0]
    rendered_name = folder_line.removeprefix("Folder Name: ")
    assert len(rendered_name) <= 120
    assert rendered_name.startswith("Finance/VeryLongSegment")


def test_utf8_byte_aware_timeout_scaling_for_cjk_prompt():
    """Verify multi-byte CJK prompts get UTF-8 byte-aware timeout scaling in _run_prompt."""
    strategy = GenerativeNamingStrategy()
    strategy._gguf_active = True
    strategy._gguf_failed = False
    strategy._gguf_process = MagicMock()
    strategy._gguf_process.is_alive.return_value = True
    strategy._gguf_input_queue = MagicMock()
    strategy._gguf_output_queue = MagicMock()

    cjk_prompt = "財" * 200  # 200 chars, 600 UTF-8 bytes
    assert _estimate_prompt_tokens(cjk_prompt) == 600

    with patch("app.core.analyzer_strategies.cooperative_queue_get") as mock_get:
        mock_get.return_value = {"text": "財務報告"}
        res = strategy._run_prompt(cjk_prompt, 15)
        assert res == "財務報告"
        # 8.0 + 600 / 20.0 = 38.0s (old len // 4 would have been 10.5s)
        assert mock_get.call_args.kwargs["timeout"] == 38.0


def test_gguf_worker_budgets_large_cjk_few_shot_prompt_within_n_ctx_2048():
    """Regression: a ~3,207-char / ~8,207 UTF-8 byte CJK few-shot prompt fits within n_ctx=2048."""
    # Construct a realistic 3-example CJK few-shot prompt + 1,000-char CJK cluster text
    # (~3,207 chars / ~8,207 UTF-8 bytes)
    examples = [
        (
            {
                "text": "財務報告書四半期決算" * 50,  # 500 CJK chars (1500 UTF-8 bytes)
                "target_path": "財務報告書",
            },
            0.9,
        )
        for _ in range(3)
    ]
    few_shot_context = GenerativeNamingStrategy._format_few_shot_context(examples)
    doc_text = "税務申告書控除明細表" * 100  # 1,000 CJK chars (3000 UTF-8 bytes)
    prompt = (
        f"{few_shot_context}"
        "Now, generate a short, descriptive natural language folder name (1 to 4 words) "
        "for a folder containing these documents. Do not use hyphens. Return only the name.\n"
        f"Documents: {doc_text}\n"
        "Folder Name:"
    )
    assert len(prompt) >= 2700
    assert len(prompt.encode("utf-8")) >= 7500

    # Mode A: Stub with real byte-level llm.tokenize (1 token per UTF-8 byte) enforcing n_ctx=2048
    class _TokenizingStubLlama:
        def __init__(self, model_path, n_ctx=2048, verbose=False, n_threads=1):
            self.n_ctx = n_ctx
            self.seen_prompts: list[str] = []

        def tokenize(self, data: bytes):
            return list(data)

        def __call__(self, prompt_text, max_tokens=15, **kwargs):
            self.seen_prompts.append(prompt_text)
            n_prompt_tokens = len(self.tokenize(prompt_text.encode("utf-8")))
            if n_prompt_tokens + max_tokens > self.n_ctx:
                raise ValueError(
                    f"Requested tokens ({n_prompt_tokens + max_tokens}) exceed context window of {self.n_ctx}"
                )
            return {"choices": [{"text": "税務申告書"}]}

    # Mode B: Stub without tokenize (exercises deterministic UTF-8 byte fallback)
    class _FallbackStubLlama:
        def __init__(self, model_path, n_ctx=2048, verbose=False, n_threads=1):
            self.n_ctx = n_ctx
            self.seen_prompts: list[str] = []

        def __call__(self, prompt_text, max_tokens=15, **kwargs):
            self.seen_prompts.append(prompt_text)
            n_prompt_tokens = _estimate_prompt_tokens(prompt_text)
            if n_prompt_tokens + max_tokens > self.n_ctx:
                raise ValueError(
                    f"Requested tokens ({n_prompt_tokens + max_tokens}) exceed context window of {self.n_ctx}"
                )
            return {"choices": [{"text": "税務申告書"}]}

    for stub_cls in (_TokenizingStubLlama, _FallbackStubLlama):
        created_instances: list = []

        def _factory(*args, _cls=stub_cls, _bucket=created_instances, **kwargs):
            inst = _cls(*args, **kwargs)
            _bucket.append(inst)
            return inst

        input_q: queue.Queue = queue.Queue()
        output_q: queue.Queue = queue.Queue()
        input_q.put({"request_id": "cjk-budget-1", "prompt": prompt, "max_tokens": 15})
        input_q.put(None)

        mock_llama_module = MagicMock()
        mock_llama_module.Llama = _factory

        with patch.dict(sys.modules, {"llama_cpp": mock_llama_module}):
            with patch("os.walk", return_value=[("/dummy", [], ["model.gguf"])]):
                gguf_worker_main("/dummy", input_q, output_q, n_threads=1)

        assert output_q.get() == {"status": "ready"}
        result = output_q.get()
        assert result == {"text": "税務申告書", "request_id": "cjk-budget-1"}
        assert len(created_instances) == 1
        assert created_instances[0].n_ctx == 2048
        sent_prompt = created_instances[0].seen_prompts[0]
        assert sent_prompt.endswith("\nFolder Name:")
        if stub_cls is _TokenizingStubLlama:
            assert len(sent_prompt.encode("utf-8")) <= 2048 - 15
        else:
            assert _estimate_prompt_tokens(sent_prompt) <= 2048 - 15
