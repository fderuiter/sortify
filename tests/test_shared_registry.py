import hashlib
import socket
from unittest.mock import MagicMock, patch

import pytest

from smart_autosorter.core.shared_registry import (
    SharedModelRegistry,
    SharedWorkerPool,
)


def test_shared_model_registry_singleton():
    """Assert that get_instance always returns the same centralized model registry."""
    reg1 = SharedModelRegistry.get_instance()
    reg2 = SharedModelRegistry.get_instance()
    assert reg1 is reg2


def test_shared_model_registry_defer_loading():
    """Verify that model loading is deferred until explicitly requested."""
    # Reset registry instance for a clean test
    SharedModelRegistry._instance = None
    registry = SharedModelRegistry.get_instance()

    # Ensure no model weights/pipelines are in _models initially
    assert "generative_naming" not in registry._models
    assert "easyocr" not in registry._models


def test_shared_model_registry_integrity_check(tmp_path):
    """Test SHA-256 integrity checks on loaded models."""
    import sys
    from unittest.mock import MagicMock, patch

    mock_tokenizer = MagicMock()
    mock_model = MagicMock()
    mock_pipeline = MagicMock()
    mock_quantize = MagicMock()

    mock_transformers = MagicMock()
    mock_transformers.AutoTokenizer.from_pretrained.return_value = mock_tokenizer
    mock_transformers.AutoModelForSeq2SeqLM.from_pretrained.return_value = mock_model
    mock_transformers.pipeline.return_value = mock_pipeline

    mock_torch = MagicMock()
    mock_torch.quantization.quantize_dynamic.return_value = mock_quantize

    with (
        patch.dict(
            sys.modules, {"transformers": mock_transformers, "torch": mock_torch}
        ),
    ):
        SharedModelRegistry._instance = None
        registry = SharedModelRegistry.get_instance()

        model_dir = tmp_path / "dummy_model"
        model_dir.mkdir()
        config_file = model_dir / "config.json"
        config_content = b'{"model_type": "t5"}'
        config_file.write_bytes(config_content)

        # Compute expected SHA-256
        config_hash = hashlib.sha256(config_content).hexdigest()

        # Case 1: Register expected hash, matches actual -> should load successfully
        registry.register_expected_hashes(
            "generative_naming", {"config.json": config_hash}
        )

        gen, task, tok = registry.get_generative_model(str(model_dir))
        assert gen is not None
        # Verify we cached the model in registry
        assert "generative_naming" in registry._models

        # Case 2: Register expected hash, mismatch -> should raise ValueError and prevent execution
        SharedModelRegistry._instance = None
        registry = SharedModelRegistry.get_instance()
        registry.register_expected_hashes(
            "generative_naming", {"config.json": "wrong_hash"}
        )

        with pytest.raises(ValueError, match="Integrity check failed"):
            registry.get_generative_model(str(model_dir))


def test_shared_worker_pool_singleton():
    """Assert that get_instance always returns the same global worker pool."""
    SharedWorkerPool._instance = None
    pool1 = SharedWorkerPool.get_instance(max_workers=3)
    pool2 = SharedWorkerPool.get_instance(max_workers=5)
    assert pool1 is pool2
    assert pool1.max_workers == 3  # Initial creation max_workers respected


def test_shared_worker_pool_offline_enforcement():
    """Assert that tasks submitted to the global pool are blocked from external connections."""
    pool = SharedWorkerPool.get_instance()

    def task_trying_to_connect():
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            s.connect(("8.8.8.8", 53))
        finally:
            s.close()

    future = pool.submit(task_trying_to_connect)
    with pytest.raises(
        PermissionError, match="External network connections are blocked"
    ):
        future.result()

    def task_trying_to_connect_ex():
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            s.connect_ex(("8.8.8.8", 53))
        finally:
            s.close()

    future_ex = pool.submit(task_trying_to_connect_ex)
    with pytest.raises(
        PermissionError, match="External network connections are blocked"
    ):
        future_ex.result()


def test_session_db_and_cache_isolation():
    """Assert routing tasks preserves session-specific database and settings references."""
    pool = SharedWorkerPool.get_instance()

    def process_task(db_instance, settings_instance):
        return db_instance.get_id(), settings_instance.get_val()

    mock_db_1 = MagicMock()
    mock_db_1.get_id.return_value = "session_1_db"
    mock_settings_1 = MagicMock()
    mock_settings_1.get_val.return_value = "session_1_settings"

    mock_db_2 = MagicMock()
    mock_db_2.get_id.return_value = "session_2_db"
    mock_settings_2 = MagicMock()
    mock_settings_2.get_val.return_value = "session_2_settings"

    fut1 = pool.submit(process_task, mock_db_1, mock_settings_1)
    fut2 = pool.submit(process_task, mock_db_2, mock_settings_2)

    assert fut1.result() == ("session_1_db", "session_1_settings")
    assert fut2.result() == ("session_2_db", "session_2_settings")


def test_socket_sandbox_blocking_of_external_and_allow_localhost(socket_mock):
    """Verify that socket sandboxing blocks external domains while allowing localhost/loopback."""
    from smart_autosorter.core.shared_registry import (
        apply_global_socket_sandbox,
        block_external_network,
        safe_connect,
        safe_connect_ex,
    )

    mock_connect, mock_connect_ex = socket_mock

    apply_global_socket_sandbox()

    # Try connecting to external domain
    with pytest.raises(
        PermissionError, match="External network connections are blocked"
    ):
        with block_external_network():
            s = socket.socket()
            try:
                safe_connect(s, ("8.8.8.8", 80))
            finally:
                s.close()

    with pytest.raises(
        PermissionError, match="External network connections are blocked"
    ):
        with block_external_network():
            s = socket.socket()
            try:
                safe_connect_ex(s, ("8.8.8.8", 80))
            finally:
                s.close()

    # Try connecting to localhost
    with block_external_network():
        s1 = socket.socket()
        try:
            safe_connect(s1, ("127.0.0.1", 8080))
            mock_connect.assert_called_once_with(s1, ("127.0.0.1", 8080))
        finally:
            s1.close()

    with block_external_network():
        s2 = socket.socket()
        try:
            safe_connect_ex(s2, ("localhost", 8080))
            mock_connect_ex.assert_called_once_with(s2, ("localhost", 8080))
        finally:
            s2.close()


def test_socket_sandbox_inactive_allows_external_connections(socket_mock):
    """Verify that when block_external_network is not active, external connections are allowed."""
    from smart_autosorter.core.shared_registry import safe_connect, safe_connect_ex

    mock_connect, mock_connect_ex = socket_mock

    s1 = socket.socket()
    try:
        safe_connect(s1, ("8.8.8.8", 80))
        mock_connect.assert_called_once_with(s1, ("8.8.8.8", 80))
    finally:
        s1.close()

    s2 = socket.socket()
    try:
        safe_connect_ex(s2, ("8.8.8.8", 80))
        mock_connect_ex.assert_called_once_with(s2, ("8.8.8.8", 80))
    finally:
        s2.close()


def test_socket_sandbox_case_insensitivity_and_local_suffixes(socket_mock):
    """Verify that the socket sandbox is case-insensitive and permits .local/.localhost suffixes."""
    from smart_autosorter.core.shared_registry import (
        _is_local_address,
        block_external_network,
        safe_connect,
        safe_connect_ex,
    )

    mock_connect, mock_connect_ex = socket_mock

    # Test cases for local addresses (various cases and suffixes)
    assert _is_local_address("LOCALHOST") is True
    assert _is_local_address("LocalHost") is True
    assert _is_local_address("my-pc.local") is True
    assert _is_local_address("MY-PC.LOCAL") is True
    assert _is_local_address("my-server.localhost") is True

    # Test case-insensitivity in safe_connect within active sandbox
    with block_external_network():
        s1 = socket.socket()
        try:
            safe_connect(s1, ("LOCALHOST", 8080))
            mock_connect.assert_called_once_with(s1, ("LOCALHOST", 8080))
        finally:
            s1.close()

        s2 = socket.socket()
        try:
            safe_connect_ex(s2, ("my-machine.local", 8080))
            mock_connect_ex.assert_called_once_with(s2, ("my-machine.local", 8080))
        finally:
            s2.close()


def test_check_ai_status_corrupt_or_missing(tmp_path, monkeypatch):
    """Verify check_ai_status correctly warns when models are corrupt/missing."""
    monkeypatch.setenv("AUTOSORTER_APP_DIR", str(tmp_path))
    from smart_autosorter.config import AppSettings
    from smart_autosorter.core.verifier import check_ai_status

    settings = AppSettings()
    settings.AI_CONSENT_GRANTED = True
    settings.AI_ASSISTED_NAMING = True

    # Case 1: missing/uninstalled dependencies -> mock is_ml_available returning False
    with patch("smart_autosorter.core.verifier.is_ml_available", return_value=False):
        is_healthy, warn_msg = check_ai_status(settings)
        assert not is_healthy
        assert "dependencies" in warn_msg

    # Case 2: ML is available but files are missing
    with (
        patch("smart_autosorter.core.verifier.is_ml_available", return_value=True),
        patch("smart_autosorter.core.verifier.os.path.exists", return_value=False),
    ):
        is_healthy, warn_msg = check_ai_status(settings)
        assert not is_healthy
        assert "weights are missing or corrupt" in warn_msg


def test_is_local_address_dynamic_resolution():
    """Verify that _is_local_address dynamically resolves hostname to identify local IP."""
    from smart_autosorter.core.shared_registry import _is_local_address

    # Mock getaddrinfo to return a private IP for a custom local hostname
    with patch(
        "socket.getaddrinfo",
        return_value=[(None, None, None, None, ("192.168.1.100", 0))],
    ):
        assert _is_local_address("custom-local-host") is True

    # Mock getaddrinfo to return an external public IP
    with patch(
        "socket.getaddrinfo", return_value=[(None, None, None, None, ("8.8.8.8", 0))]
    ):
        assert _is_local_address("custom-external-host") is False


def test_is_local_address_bypasses_dns_when_sandboxed():
    """Verify that _is_local_address completely bypasses getaddrinfo calls when sandboxed."""
    from smart_autosorter.core.shared_registry import (
        _is_local_address,
        block_external_network,
    )

    with patch("socket.getaddrinfo") as mock_getaddrinfo:
        with block_external_network(reason="test offline bypass"):
            res = _is_local_address("custom-external-host")
            # When sandboxed, it should immediately return False without querying DNS
            assert res is False
            mock_getaddrinfo.assert_not_called()


def test_onnx_thread_limits_application(monkeypatch):
    """Verify that ONNX InferenceSession applies intra-op and inter-op thread limits dynamically."""
    import sys

    mock_ort = MagicMock()
    mock_sess_options = MagicMock()
    mock_ort.SessionOptions.return_value = mock_sess_options

    class DummyInferenceSession:
        def __init__(self, model_path, sess_options=None, *args, **kwargs):
            self.model_path = model_path
            self.sess_options = sess_options

    mock_ort.InferenceSession = DummyInferenceSession
    monkeypatch.setitem(sys.modules, "onnxruntime", mock_ort)

    SharedModelRegistry._instance = None
    registry = SharedModelRegistry.get_instance()
    registry.apply_onnx_thread_limits()

    sess_opts = mock_ort.SessionOptions()

    # Case 1: default settings (MODEL_THREADS = 2)
    registry._cached_settings = None  # read the patched settings afresh
    with patch("smart_autosorter.config.AppSettings") as mock_settings_cls:
        mock_settings = MagicMock()
        mock_settings.MODEL_THREADS = 2
        mock_settings_cls.return_value = mock_settings

        session = mock_ort.InferenceSession("some_model.onnx", sess_opts)
        assert sess_opts.intra_op_num_threads == 2
        assert sess_opts.inter_op_num_threads == 2

    # Case 2: custom settings (MODEL_THREADS = 4)
    registry._cached_settings = None  # read the patched settings afresh
    with patch("smart_autosorter.config.AppSettings") as mock_settings_cls:
        mock_settings = MagicMock()
        mock_settings.MODEL_THREADS = 4
        mock_settings_cls.return_value = mock_settings

        session = mock_ort.InferenceSession("some_model.onnx", sess_opts)
        assert sess_opts.intra_op_num_threads == 4
        assert sess_opts.inter_op_num_threads == 4

    # Case 3: out-of-bounds fallback (MODEL_THREADS = 100 -> fallback to 2)
    registry._cached_settings = None  # read the patched settings afresh
    with patch("smart_autosorter.config.AppSettings") as mock_settings_cls:
        mock_settings = MagicMock()
        mock_settings.MODEL_THREADS = 100
        mock_settings_cls.return_value = mock_settings

        session = mock_ort.InferenceSession("some_model.onnx", sess_opts)
        assert sess_opts.intra_op_num_threads == 2
        assert sess_opts.inter_op_num_threads == 2


def test_pytorch_thread_limits_selection(monkeypatch):
    """Verify PyTorch model loads use the configured dynamic thread limit."""
    import sys

    mock_easyocr = MagicMock()
    mock_torch = MagicMock()

    monkeypatch.setitem(sys.modules, "easyocr", mock_easyocr)
    monkeypatch.setitem(sys.modules, "torch", mock_torch)

    SharedModelRegistry._instance = None
    registry = SharedModelRegistry.get_instance()

    # Case 1: default settings (MODEL_THREADS = 2)
    registry._cached_settings = None  # read the patched settings afresh
    with patch("smart_autosorter.config.AppSettings") as mock_settings_cls:
        mock_settings = MagicMock()
        mock_settings.MODEL_THREADS = 2
        mock_settings_cls.return_value = mock_settings

        registry.get_ocr_reader()
        mock_torch.set_num_threads.assert_any_call(2)

    # Case 2: custom settings (MODEL_THREADS = 4)
    registry._cached_settings = None  # read the patched settings afresh
    with patch("smart_autosorter.config.AppSettings") as mock_settings_cls:
        mock_settings = MagicMock()
        mock_settings.MODEL_THREADS = 4
        mock_settings_cls.return_value = mock_settings

        registry._models.pop("easyocr", None)
        registry.get_ocr_reader()
        mock_torch.set_num_threads.assert_any_call(4)


def test_no_dns_during_import():
    """Verify that no DNS or hostname resolution runs during the module import phase."""
    import subprocess
    import sys

    cmd = [
        sys.executable,
        "-c",
        "import socket, unittest.mock as mock; "
        "socket.gethostname = mock.MagicMock(side_effect=RuntimeError('socket.gethostname should not be called at import time')); "
        "import smart_autosorter.core.shared_registry",
    ]
    res = subprocess.run(cmd, capture_output=True, text=True)
    assert res.returncode == 0, f"Import triggered DNS / socket call:\n{res.stderr}"


def test_sandbox_address_resolution_blocks_external():
    """Verify that name resolution functions raise standard socket address errors on external domains inside sandbox."""
    from smart_autosorter.core.shared_registry import block_external_network

    with block_external_network():
        # 1. getaddrinfo
        with pytest.raises(socket.gaierror) as excinfo:
            socket.getaddrinfo("external-domain.com", 80)
        assert excinfo.value.errno == getattr(socket, "EAI_NONAME", -2)

        # 2. gethostbyname
        with pytest.raises(socket.gaierror) as excinfo:
            socket.gethostbyname("external-domain.com")
        assert excinfo.value.errno == getattr(socket, "EAI_NONAME", -2)

        # 3. gethostbyname_ex
        with pytest.raises(socket.gaierror) as excinfo:
            socket.gethostbyname_ex("external-domain.com")
        assert excinfo.value.errno == getattr(socket, "EAI_NONAME", -2)

        # 4. gethostbyaddr
        with pytest.raises(socket.herror) as excinfo:
            socket.gethostbyaddr("8.8.8.8")
        assert excinfo.value.args[0] == 1

        # 5. getnameinfo
        with pytest.raises(socket.gaierror) as excinfo:
            socket.getnameinfo(("8.8.8.8", 80), 0)
        assert excinfo.value.errno == getattr(socket, "EAI_NONAME", -2)

        # 6. getfqdn returns the original domain name immediately without query
        assert socket.getfqdn("external-domain.com") == "external-domain.com"


def test_sandbox_address_resolution_allows_local():
    """Verify that localhost and loopback queries are unblocked inside sandboxed execution."""
    from smart_autosorter.core.shared_registry import block_external_network

    mock_gai = MagicMock(
        return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 80))]
    )
    mock_ghn = MagicMock(return_value="127.0.0.1")
    mock_ghne = MagicMock(return_value=("localhost", [], ["127.0.0.1"]))
    mock_gha = MagicMock(return_value=("localhost", [], ["127.0.0.1"]))
    mock_gni = MagicMock(return_value=("localhost", "http"))
    mock_gfq = MagicMock(return_value="localhost")

    with (
        patch("smart_autosorter.core.network_guard._real_getaddrinfo", mock_gai),
        patch("smart_autosorter.core.network_guard._real_gethostbyname", mock_ghn),
        patch("smart_autosorter.core.network_guard._real_gethostbyname_ex", mock_ghne),
        patch("smart_autosorter.core.network_guard._real_gethostbyaddr", mock_gha),
        patch("smart_autosorter.core.network_guard._real_getnameinfo", mock_gni),
        patch("smart_autosorter.core.network_guard._real_getfqdn", mock_gfq),
        block_external_network(),
    ):
        # 1. getaddrinfo
        res1 = socket.getaddrinfo("localhost", 80)
        assert res1 == [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 80))]
        mock_gai.assert_called_once_with("localhost", 80)

        # 2. gethostbyname
        res2 = socket.gethostbyname("127.0.0.1")
        assert res2 == "127.0.0.1"
        mock_ghn.assert_called_once_with("127.0.0.1")

        # 3. gethostbyname_ex
        res3 = socket.gethostbyname_ex("localhost")
        assert res3 == ("localhost", [], ["127.0.0.1"])
        mock_ghne.assert_called_once_with("localhost")

        # 4. gethostbyaddr
        res4 = socket.gethostbyaddr("127.0.0.1")
        assert res4 == ("localhost", [], ["127.0.0.1"])
        mock_gha.assert_called_once_with("127.0.0.1")

        # 5. getnameinfo
        res5 = socket.getnameinfo(("127.0.0.1", 80), 0)
        assert res5 == ("localhost", "http")
        mock_gni.assert_called_once_with(("127.0.0.1", 80), 0)

        # 6. getfqdn
        res6 = socket.getfqdn("localhost")
        assert res6 == "localhost"
        mock_gfq.assert_called_once_with("localhost")


def test_sandbox_address_resolution_inactive_allows_all():
    """Verify that external lookups are permitted and call original methods when block is inactive."""
    from smart_autosorter.core.network_guard import install

    install()
    mock_gai = MagicMock(return_value=[])
    mock_ghn = MagicMock(return_value="93.184.216.34")

    with (
        patch("smart_autosorter.core.network_guard._real_getaddrinfo", mock_gai),
        patch("smart_autosorter.core.network_guard._real_gethostbyname", mock_ghn),
    ):
        res1 = socket.getaddrinfo("example.com", 80)
        assert res1 == []
        mock_gai.assert_called_once_with("example.com", 80)

        res2 = socket.gethostbyname("example.com")
        assert res2 == "93.184.216.34"
        mock_ghn.assert_called_once_with("example.com")


def test_import_does_not_patch_socket():
    """Importing core modules leaves the stdlib socket functions untouched."""
    import subprocess
    import sys

    cmd = [
        sys.executable,
        "-c",
        "import socket; real = socket.getaddrinfo, socket.socket.connect; "
        "import smart_autosorter.core.shared_registry, smart_autosorter.core.network_guard; "
        "assert (socket.getaddrinfo, socket.socket.connect) == real",
    ]
    res = subprocess.run(cmd, capture_output=True, text=True)
    assert res.returncode == 0, res.stderr


def test_network_guard_install_is_idempotent():
    """Installing twice keeps the wrappers and uninstall restores the originals."""
    from smart_autosorter.core import network_guard

    was_installed = network_guard.is_installed()
    network_guard.install()
    network_guard.install()
    assert socket.getaddrinfo is network_guard.safe_getaddrinfo
    assert socket.socket.connect is network_guard.safe_connect
    network_guard.uninstall()
    try:
        assert socket.getaddrinfo is network_guard._real_getaddrinfo
        assert socket.socket.connect is network_guard._real_connect
    finally:
        if was_installed:
            network_guard.install()


def test_hardware_helpers():
    """Test environment helper hardware check functions."""
    import sys

    from smart_autosorter.core.env_helper import is_cuda_available, is_mps_available

    mock_torch = MagicMock()
    with patch.dict(sys.modules, {"torch": mock_torch}):
        mock_torch.cuda.is_available.return_value = True
        assert is_cuda_available() is True

        mock_torch.cuda.is_available.return_value = False
        assert is_cuda_available() is False

        mock_torch.backends.mps.is_available.return_value = True
        assert is_mps_available() is True

        mock_torch.backends.mps.is_available.return_value = False
        assert is_mps_available() is False


def test_get_ocr_reader_dynamic_config(monkeypatch):
    """Test that get_ocr_reader reloads and uses the custom language and GPU settings."""
    import sys

    mock_easyocr = MagicMock()
    mock_torch = MagicMock()

    monkeypatch.setitem(sys.modules, "easyocr", mock_easyocr)
    monkeypatch.setitem(sys.modules, "torch", mock_torch)

    SharedModelRegistry._instance = None
    registry = SharedModelRegistry.get_instance()

    # Dynamic settings test
    with patch("smart_autosorter.config.AppSettings") as mock_settings_cls:
        mock_settings = MagicMock()
        mock_settings.OCR_LANGUAGES = "en,de"
        mock_settings.OCR_GPU_ENABLED = True
        mock_settings_cls.return_value = mock_settings

        with (
            patch(
                "smart_autosorter.core.env_helper.is_cuda_available", return_value=True
            ),
            patch(
                "smart_autosorter.core.env_helper.is_mps_available", return_value=False
            ),
        ):
            registry.get_ocr_reader()

            # Ensure Reader called with ["en", "de"] and gpu=True
            from unittest.mock import ANY

            mock_easyocr.Reader.assert_any_call(
                ["en", "de"],
                gpu=True,
                model_storage_directory=ANY,
                download_enabled=False,
            )


def test_get_ocr_reader_fallback(monkeypatch):
    """Test that get_ocr_reader falls back to 'en' and cpu if initialization fails."""
    import sys

    mock_easyocr = MagicMock()
    mock_torch = MagicMock()

    # Make first initialization raise an exception (e.g. invalid language)
    mock_easyocr.Reader.side_effect = [Exception("Init failed"), MagicMock()]

    monkeypatch.setitem(sys.modules, "easyocr", mock_easyocr)
    monkeypatch.setitem(sys.modules, "torch", mock_torch)

    SharedModelRegistry._instance = None
    registry = SharedModelRegistry.get_instance()

    with patch("smart_autosorter.config.AppSettings") as mock_settings_cls:
        mock_settings = MagicMock()
        mock_settings.OCR_LANGUAGES = "unsupported_lang"
        mock_settings.OCR_GPU_ENABLED = True
        mock_settings_cls.return_value = mock_settings

        registry.get_ocr_reader()

        # It should try once with the configured unsupported language, fail,
        # and then initialize with "en" and gpu=False
        from unittest.mock import ANY

        assert mock_easyocr.Reader.call_count == 2
        mock_easyocr.Reader.assert_any_call(
            ["en"],
            gpu=False,
            model_storage_directory=ANY,
            download_enabled=False,
        )


def test_check_ai_status_local_offline_bundle(tmp_path, monkeypatch):
    """Verify that check_ai_status and get_ocr_reader can locate and verify easyocr and model files in the offline_bundle directory."""
    monkeypatch.setenv("AUTOSORTER_APP_DIR", str(tmp_path))
    from smart_autosorter.config import AppSettings
    from smart_autosorter.core.shared_registry import SharedModelRegistry
    from smart_autosorter.core.verifier import check_ai_status

    settings = AppSettings()
    settings.AI_CONSENT_GRANTED = True
    settings.AI_ASSISTED_NAMING = True

    # Setup directories
    base_dir = tmp_path
    offline_bundle_dir = base_dir / "offline_bundle"
    model_dir = offline_bundle_dir / "model"
    easyocr_dir = offline_bundle_dir / "easyocr"

    model_dir.mkdir(parents=True)
    easyocr_dir.mkdir(parents=True)

    # Create empty dummy files to satisfy path existence checks
    (model_dir / "config.json").write_text("{}", encoding="utf-8")
    (easyocr_dir / "craft_mlt_25k.pth").write_text("", encoding="utf-8")
    (easyocr_dir / "english_g2.pth").write_text("", encoding="utf-8")

    # Mock get_base_path to point to our tmp_path base_dir
    monkeypatch.setattr(
        "smart_autosorter.core.path_utils.get_base_path",
        lambda *args, **kwargs: str(base_dir),
    )
    monkeypatch.setattr("os.getcwd", lambda: str(base_dir))

    import sys

    mock_easyocr = MagicMock()
    mock_torch = MagicMock()

    monkeypatch.setitem(sys.modules, "easyocr", mock_easyocr)
    monkeypatch.setitem(sys.modules, "torch", mock_torch)

    # Mock is_ml_available to True
    with (
        patch("smart_autosorter.core.verifier.is_ml_available", return_value=True),
        patch(
            "smart_autosorter.core.shared_registry.SharedModelRegistry.verify_integrity",
            return_value=True,
        ) as mock_verify,
    ):
        is_healthy, warn_msg = check_ai_status(settings)
        # Should be healthy, with no warning/error message
        assert is_healthy is True
        assert warn_msg is None

        # Verify that get_ocr_reader also correctly resolves the directory
        import sys

        registry = SharedModelRegistry.get_instance()
        mock_easyocr = MagicMock()
        monkeypatch.setitem(sys.modules, "easyocr", mock_easyocr)
        registry.get_ocr_reader()
        _, kwargs = mock_easyocr.Reader.call_args
        assert "offline_bundle" in kwargs.get("model_storage_directory", "")
        assert "easyocr" in kwargs.get("model_storage_directory", "")


def test_fast_path_read_does_not_block_on_global_lock():
    """Verify pre-cached models are retrieved on fast path without waiting for registry._lock."""
    import threading
    import time

    SharedModelRegistry._instance = None
    registry = SharedModelRegistry.get_instance()

    # Pre-populate registry._models
    mock_onnx = MagicMock()
    mock_ocr = MagicMock()
    mock_gen = (MagicMock(), "task", MagicMock())
    registry._models["onnx_path/to/model.onnx"] = mock_onnx
    registry._models["easyocr"] = mock_ocr
    registry._models["easyocr_info"] = (["en"], False)
    registry._models["generative_naming"] = mock_gen

    # Acquire registry._lock in a separate thread and hold it
    lock_acquired = threading.Event()
    release_lock = threading.Event()

    def hold_global_lock():
        with registry._lock:
            lock_acquired.set()
            release_lock.wait(timeout=2.0)

    t = threading.Thread(target=hold_global_lock)
    t.start()
    assert lock_acquired.wait(timeout=1.0)

    try:
        start_time = time.time()
        res_onnx = registry.get_onnx_session("path/to/model.onnx")
        res_ocr = registry.get_ocr_reader()
        res_gen = registry.get_generative_model("dummy_path")
        elapsed = time.time() - start_time

        assert res_onnx is mock_onnx
        assert res_ocr is mock_ocr
        assert res_gen is mock_gen
        assert elapsed < 0.5, (
            f"Fast path getter blocked on global lock! Elapsed: {elapsed}s"
        )
    finally:
        release_lock.set()
        t.join()


def test_verify_integrity_runs_outside_global_lock(tmp_path):
    """Verify file hashing in verify_integrity executes without holding registry._lock."""
    SharedModelRegistry._instance = None
    registry = SharedModelRegistry.get_instance()

    test_file = tmp_path / "model.bin"
    test_content = b"fake model weights data"
    test_file.write_bytes(test_content)
    file_hash = hashlib.sha256(test_content).hexdigest()

    registry.register_expected_hashes("test_model", {"model.bin": file_hash})

    lock_state_during_hash = None

    from smart_autosorter.core import resilient_file_ops

    orig_hash_fn = resilient_file_ops.resilient_file_hash

    def mock_file_hash(path):
        nonlocal lock_state_during_hash
        lock_state_during_hash = registry._lock.acquire(blocking=False)
        if lock_state_during_hash:
            registry._lock.release()
        return orig_hash_fn(path)

    with patch(
        "smart_autosorter.core.resilient_file_ops.resilient_file_hash",
        side_effect=mock_file_hash,
    ):
        assert registry.verify_integrity("test_model", str(tmp_path)) is True

    assert lock_state_during_hash is True, (
        "global registry lock was held during file hashing!"
    )


def test_parallel_model_initialization():
    """Verify initializations of different model instances proceed in parallel with per-model locks."""
    import threading
    import time

    SharedModelRegistry._instance = None
    registry = SharedModelRegistry.get_instance()

    def init_jev():
        time.sleep(0.2)
        return MagicMock()

    with (
        patch(
            "smart_autosorter.core.jev_classifier.JevClassifierEngine",
            side_effect=init_jev,
        ),
        patch(
            "smart_autosorter.core.offline_loader.Florence2VisualProcessor"
        ) as mock_florence_cls,
    ):
        mock_proc = MagicMock()
        mock_proc.load.side_effect = lambda: time.sleep(0.01)
        mock_florence_cls.return_value = mock_proc

        t_a = threading.Thread(target=registry.get_jev_classifier)
        t_b = threading.Thread(target=registry.get_florence_processor)

        t_a.start()
        time.sleep(0.05)
        t_b.start()

        t_b.join()
        b_done_time = time.time()
        t_a.join()
        a_done_time = time.time()

        assert b_done_time < a_done_time
        assert registry.is_model_loaded("jev_classifier")
        assert registry.is_model_loaded("florence-2")


def test_per_model_lock_cleanup_on_unload():
    """Verify unloading models cleans up per-model locks in _per_model_locks."""
    SharedModelRegistry._instance = None
    registry = SharedModelRegistry.get_instance()

    with patch(
        "smart_autosorter.core.jev_classifier.JevClassifierEngine",
        return_value=MagicMock(),
    ):
        registry.get_jev_classifier()
        assert "jev_classifier" in registry._models
        assert "jev_classifier" in registry._per_model_locks

        unloaded = registry.unload_model("jev_classifier")
        assert unloaded is True
        assert "jev_classifier" not in registry._models
        assert "jev_classifier" not in registry._per_model_locks

        # Test unload_all_models
        registry.get_jev_classifier()
        assert "jev_classifier" in registry._per_model_locks
        registry.unload_all_models()
        assert len(registry._models) == 0
        assert len(registry._per_model_locks) == 0


def test_encapsulated_expected_hash_lookups():
    """Verify encapsulated expected hash lookup methods on SharedModelRegistry."""
    SharedModelRegistry._instance = None
    registry = SharedModelRegistry.get_instance()

    registry.register_expected_hashes(
        "cat_a", {"file1.bin": "hash_a1", "common.txt": "hash_common_a"}
    )
    registry.register_expected_hashes(
        "cat_b", {"file2.bin": "hash_b2", "common.txt": "hash_common_b"}
    )

    # Test get_expected_hashes()
    all_hashes = registry.get_expected_hashes()
    assert "cat_a" in all_hashes and "cat_b" in all_hashes
    assert all_hashes["cat_a"]["file1.bin"] == "hash_a1"

    cat_a_hashes = registry.get_expected_hashes("cat_a")
    assert cat_a_hashes == {"file1.bin": "hash_a1", "common.txt": "hash_common_a"}

    nonexistent_hashes = registry.get_expected_hashes("nonexistent")
    assert nonexistent_hashes == {}

    # Test get_expected_hashes_for_file()
    assert registry.get_expected_hashes_for_file("file1.bin") == ["hash_a1"]
    assert registry.get_expected_hashes_for_file("file2.bin") == ["hash_b2"]
    common_hashes = registry.get_expected_hashes_for_file("common.txt")
    assert "hash_common_a" in common_hashes and "hash_common_b" in common_hashes
    assert len(common_hashes) == 2
    assert registry.get_expected_hashes_for_file("missing.bin") == []

    # Test get_expected_hash()
    assert registry.get_expected_hash("file1.bin") == "hash_a1"
    assert registry.get_expected_hash("common.txt", category="cat_a") == "hash_common_a"
    assert registry.get_expected_hash("common.txt", category="cat_b") == "hash_common_b"
    assert registry.get_expected_hash("missing.bin") is None

    # Test has_expected_hash_for_file()
    assert registry.has_expected_hash_for_file("file1.bin") is True
    assert registry.has_expected_hash_for_file("missing.bin") is False


def test_cached_file_hash_reuses_digest_invalidates_on_change_and_honors_patch(
    tmp_path,
):
    """Verify _get_cached_file_hash caches by path/size/mtime/callable and invalidates on disk edits."""
    import os

    from smart_autosorter.core import resilient_file_ops

    SharedModelRegistry._instance = None
    registry = SharedModelRegistry.get_instance()

    weight_file = tmp_path / "model.onnx"
    weight_file.write_bytes(b"initial-weights")

    orig_hash = resilient_file_ops.resilient_file_hash
    calls: list[str] = []

    def counting_hash(path: str) -> str:
        calls.append(path)
        return orig_hash(path)

    with patch(
        "smart_autosorter.core.resilient_file_ops.resilient_file_hash",
        side_effect=counting_hash,
    ):
        digest1 = registry._get_cached_file_hash(str(weight_file))
        digest2 = registry._get_cached_file_hash(str(weight_file))
        assert digest1 == digest2
        assert len(calls) == 1

        # Changing mtime invalidates cache
        st = os.stat(weight_file)
        os.utime(weight_file, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))
        digest3 = registry._get_cached_file_hash(str(weight_file))
        assert digest3 == digest1
        assert len(calls) == 2

        # Changing size/content invalidates cache
        weight_file.write_bytes(b"updated-model-weights-content")
        digest4 = registry._get_cached_file_hash(str(weight_file))
        assert digest4 != digest1
        assert len(calls) == 3

    # Distinct patched callable reference must not return stale cached digest
    with patch(
        "smart_autosorter.core.resilient_file_ops.resilient_file_hash",
        return_value="patched-digest-value",
    ):
        assert (
            registry._get_cached_file_hash(str(weight_file)) == "patched-digest-value"
        )


def test_probe_onnx_output_dimensions_validates_rank_and_unloads_invalid():
    """Verify _probe_onnx_output_dimensions returns valid dimensions and unloads invalid sessions."""
    import sys

    SharedModelRegistry._instance = None
    registry = SharedModelRegistry.get_instance()

    good_session = MagicMock()
    good_out = MagicMock()
    good_out.shape = [1, 16, 384]
    good_session.get_outputs.return_value = [good_out]

    mock_ort = MagicMock()
    mock_ort.InferenceSession.return_value = good_session
    with patch.dict(sys.modules, {"onnxruntime": mock_ort}):
        dims = registry._probe_onnx_output_dimensions("good.onnx")
        assert dims == 384
        assert "onnx_good.onnx" in registry._models

    bad_session = MagicMock()
    bad_out = MagicMock()
    bad_out.shape = [384]  # Invalid 1D output
    bad_session.get_outputs.return_value = [bad_out]
    mock_ort.InferenceSession.return_value = bad_session

    with patch.dict(sys.modules, {"onnxruntime": mock_ort}):
        with pytest.raises(ValueError, match="at least 2D"):
            registry._probe_onnx_output_dimensions("bad.onnx")
        assert "onnx_bad.onnx" not in registry._models
