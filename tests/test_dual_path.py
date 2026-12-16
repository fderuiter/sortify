import os
import tempfile
from pathlib import Path
from unittest.mock import patch

import pytest

from smart_autosorter.config import AppSettings
from smart_autosorter.core.analyzer_strategies import GenerativeNamingStrategy
from smart_autosorter.core.db_conn import clear_connection_cache
from smart_autosorter.core.session import AppSession


@pytest.fixture
def mock_app_session_env():
    # We will use temp directories to simulate base_path and app_dir
    with tempfile.TemporaryDirectory() as base_temp:
        with tempfile.TemporaryDirectory() as app_temp:
            try:
                yield str(Path(base_temp).resolve()), str(Path(app_temp).resolve())
            finally:
                clear_connection_cache(only_current_and_inactive=False)


def test_session_dual_path_resolution_local_priority(mock_app_session_env):
    base_temp, app_temp = mock_app_session_env

    # Create offline_bundle/model with model.onnx in local path
    local_model = os.path.join(base_temp, "offline_bundle", "model")
    os.makedirs(local_model)
    Path(local_model, "model.onnx").write_bytes(b"onnx")

    # Create model in user app path
    user_model = os.path.join(app_temp, "model")
    os.makedirs(user_model)

    settings = AppSettings()
    settings.AI_CONSENT_GRANTED = True

    # Mock get_base_path and get_app_dir to control path resolution
    with patch("smart_autosorter.config.get_app_dir", return_value=Path(app_temp)):
        with patch(
            "smart_autosorter.core.path_utils.get_base_path", return_value=base_temp
        ):
            session = AppSession(settings, base_dir=base_temp)
            assert (
                Path(session.analyzer.model_path).resolve()
                == Path(local_model).resolve()
            )


def test_session_dual_path_resolution_user_fallback(mock_app_session_env):
    base_temp, app_temp = mock_app_session_env

    # Only create model in user app path
    user_model = os.path.join(app_temp, "model")
    os.makedirs(user_model)

    settings = AppSettings()
    settings.AI_CONSENT_GRANTED = True

    with patch("smart_autosorter.config.get_app_dir", return_value=Path(app_temp)):
        with patch(
            "smart_autosorter.core.path_utils.get_base_path", return_value=base_temp
        ):
            session = AppSession(settings, base_dir=base_temp)
            assert (
                Path(session.analyzer.model_path).resolve()
                == Path(user_model).resolve()
            )


def test_session_dual_path_resolution_no_model(mock_app_session_env):
    base_temp, app_temp = mock_app_session_env

    settings = AppSettings()
    settings.AI_CONSENT_GRANTED = True

    with patch("smart_autosorter.config.get_app_dir", return_value=Path(app_temp)):
        with patch(
            "smart_autosorter.core.path_utils.get_base_path", return_value=base_temp
        ):
            session = AppSession(settings, base_dir=base_temp)
            assert session.analyzer.model_path is None


def test_strategy_dual_path_resolution_local_priority(mock_app_session_env):
    base_temp, app_temp = mock_app_session_env

    local_model = os.path.join(base_temp, "offline_bundle", "model")
    os.makedirs(local_model)

    user_model = os.path.join(app_temp, "model")
    os.makedirs(user_model)

    with patch("smart_autosorter.config.get_app_dir", return_value=Path(app_temp)):
        with patch(
            "smart_autosorter.core.path_utils.get_base_path", return_value=base_temp
        ):
            strategy = GenerativeNamingStrategy()
            assert Path(strategy.model_path).resolve() == Path(local_model).resolve()


def test_strategy_dual_path_resolution_user_fallback(mock_app_session_env):
    base_temp, app_temp = mock_app_session_env

    user_model = os.path.join(app_temp, "model")
    os.makedirs(user_model)

    with patch("smart_autosorter.config.get_app_dir", return_value=Path(app_temp)):
        with patch(
            "smart_autosorter.core.path_utils.get_base_path", return_value=base_temp
        ):
            strategy = GenerativeNamingStrategy()
            assert Path(strategy.model_path).resolve() == Path(user_model).resolve()
