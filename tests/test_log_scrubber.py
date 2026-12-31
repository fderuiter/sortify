import io
import logging
from pathlib import Path

import pytest

from app.log_filter import LogScrubbingFilter


@pytest.fixture
def memory_log():
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(logging.Formatter("%(message)s"))
    logger = logging.getLogger("test_scrub")
    logger.setLevel(logging.DEBUG)
    # Clear existing handlers
    logger.handlers = []
    logger.addHandler(handler)

    # Add filter to handler
    home_dir = str(Path.home())
    filter_instance = LogScrubbingFilter(home_dir)
    handler.addFilter(filter_instance)

    return logger, stream


def test_scrub_message(memory_log):
    logger, stream = memory_log
    home = Path.home()
    logger.error(f"Error accessing {home}/secret/file.txt")
    assert "<USER_HOME>/secret/file.txt" in stream.getvalue()
    assert str(home) not in stream.getvalue()


def test_scrub_args(memory_log):
    logger, stream = memory_log
    home = Path.home()
    logger.error("Error with file %s", f"{home}/other/doc.pdf")
    assert "<USER_HOME>/other/doc.pdf" in stream.getvalue()
    assert str(home) not in stream.getvalue()


def test_scrub_path_object_args(memory_log):
    logger, stream = memory_log
    home = Path.home()
    file_path = home / "downloads" / "test.zip"
    logger.error("Failed path %s", file_path)
    output = stream.getvalue()
    assert "<USER_HOME>" in output
    assert "test.zip" in output
    assert str(home) not in output


def test_scrub_exception(memory_log):
    logger, stream = memory_log
    home = Path.home()
    try:
        raise ValueError(f"Bad path {home}/some/error")
    except ValueError:
        logger.error("An exception occurred", exc_info=True)

    output = stream.getvalue()
    assert "An exception occurred" in output
    assert "<USER_HOME>/some/error" in output
    assert str(home) not in output


def test_retain_relative_paths(memory_log):
    logger, stream = memory_log
    logger.error("Missing relative file ./docs/manual.pdf")
    assert "./docs/manual.pdf" in stream.getvalue()


def test_filter_encrypted_credentials(memory_log):
    logger, stream = memory_log
    logger.error("Normal log message about starting the service")
    logger.error("Failed to connect with proxy: enc:U2VjcmV0Q3JlZGVudGlhbHM=")

    output = stream.getvalue()
    assert "Normal log message about starting the service" in output
    assert "Failed to connect with proxy" not in output
    assert "enc:U2VjcmV0Q3JlZGVudGlhbHM=" not in output


def test_scrub_diagnostic_text_user_home_paths():
    from app.log_filter import scrub_diagnostic_text

    home = str(Path.home())
    text = f"Error occurred at {home}/config/app.json and {home.replace('/', '\\')}\\data\\db.sqlite"
    scrubbed = scrub_diagnostic_text(text)
    assert home not in scrubbed
    assert "<USER_HOME>/config/app.json" in scrubbed
    assert "<USER_HOME>\\data\\db.sqlite" in scrubbed


def test_scrub_diagnostic_text_sensitive_credentials():
    from app.log_filter import scrub_diagnostic_text

    raw_text = "Connect error: proxy=enc:U2VjcmV0VG9rZW4xMjM= password=super_secret Bearer eyJhbGciOiJIUzI1NiI="
    scrubbed = scrub_diagnostic_text(raw_text)

    assert "enc:" not in scrubbed
    assert "U2VjcmV0VG9rZW4xMjM=" not in scrubbed
    assert "super_secret" not in scrubbed
    assert "[REDACTED_SECRET]" in scrubbed


def test_write_smoke_test_error_scrubs_diagnostic_file(tmp_path, monkeypatch):
    from app.main import write_smoke_test_error

    home = str(Path.home())
    diag_file = tmp_path / "smoke_test_error.txt"

    monkeypatch.chdir(tmp_path)
    err_msg = f"Startup failure at {home}/secrets with credential enc:MySecretTokenPass"

    try:
        raise ValueError(f"Traceback error in {home}/app/main.py")
    except ValueError:
        write_smoke_test_error(err_msg, include_traceback=True)

    assert diag_file.exists()
    content = diag_file.read_text(encoding="utf-8")

    assert home not in content
    assert "enc:" not in content
    assert "MySecretTokenPass" not in content
    assert "<USER_HOME>/secrets" in content
    assert "<USER_HOME>/app/main.py" in content


def test_write_smoke_test_error_fallback_scrubs_diagnostic_file(tmp_path, monkeypatch):
    from app.main import write_smoke_test_error

    home = Path.home()
    fallback_dir = tmp_path / "fallback_config"
    fallback_dir.mkdir()
    fallback_file = fallback_dir / "smoke_test_error.txt"

    original_open = open

    def restricted_open(file, mode="r", *args, **kwargs):
        filepath = str(file)
        if "smoke_test_error.txt" in filepath and str(fallback_dir) not in filepath:
            raise PermissionError("Access denied to primary location")
        return original_open(file, mode, *args, **kwargs)

    monkeypatch.setattr("builtins.open", restricted_open)
    monkeypatch.setattr("app.config.get_app_dir", lambda: fallback_dir)

    err_msg = f"Failed with {home}/user_data and enc:SecretFallbackKey123"
    write_smoke_test_error(err_msg, include_traceback=False)

    assert fallback_file.exists()
    content = fallback_file.read_text(encoding="utf-8")

    assert str(home) not in content
    assert "enc:" not in content
    assert "SecretFallbackKey123" not in content
    assert "<USER_HOME>/user_data" in content


def test_write_smoke_test_error_sys_temp_fallback_scrubs_diagnostic_file(
    tmp_path, monkeypatch
):
    from app.main import write_smoke_test_error

    home = Path.home()

    def restricted_open(file, mode="r", *args, **kwargs):
        filepath = str(file)
        if "smoke_test_error.txt" in filepath:
            raise PermissionError("Access denied to primary and home location")
        return open(file, mode, *args, **kwargs)

    monkeypatch.setattr("builtins.open", restricted_open)
    monkeypatch.setattr("tempfile.gettempdir", lambda: str(tmp_path))

    err_msg = (
        f"Sys temp failure with {home}/sensitive_data and enc:SecretSysTempToken999"
    )
    write_smoke_test_error(err_msg, include_traceback=False)

    created_files = list(tmp_path.glob("smoke_test_error_*.txt"))
    assert len(created_files) == 1
    content = created_files[0].read_text(encoding="utf-8")

    assert str(home) not in content
    assert "enc:" not in content
    assert "SecretSysTempToken999" not in content
    assert "<USER_HOME>/sensitive_data" in content


def test_scrub_user_home_paths_win32_short_paths(monkeypatch):
    from app.core.path_utils import scrub_user_home_paths

    monkeypatch.setenv("USERPROFILE", r"C:\USERS\RUNNER~1")
    raw_text = r"Error at C:\USERS\RUNNER~1\AppData\Local\Temp\file.log"
    scrubbed = scrub_user_home_paths(raw_text)
    assert scrubbed == r"Error at <USER_HOME>\AppData\Local\Temp\file.log"


def test_scrub_user_home_paths_env_var_aliases(monkeypatch):
    from app.core.path_utils import scrub_user_home_paths

    monkeypatch.setenv("HOMEDRIVE", "D:")
    monkeypatch.setenv("HOMEPATH", r"\Users\CustomUser")

    raw_text = (
        r"Logs saved in D:\Users\CustomUser\logs\app.log and \Users\CustomUser\data.csv"
    )
    scrubbed = scrub_user_home_paths(raw_text)
    assert r"D:\Users\CustomUser" not in scrubbed
    assert r"\Users\CustomUser" not in scrubbed
    assert (
        scrubbed == r"Logs saved in <USER_HOME>\logs\app.log and <USER_HOME>\data.csv"
    )


def test_scrub_user_home_paths_edge_cases():
    from app.core.path_utils import scrub_user_home_paths

    assert scrub_user_home_paths(None) is None
    assert scrub_user_home_paths("") == ""
    assert scrub_user_home_paths(12345) == 12345

    root_text = "Root path / or \\ or C:\\ should not be scrubbed."
    assert scrub_user_home_paths(root_text) == root_text


def test_scrubbing_parity_between_logging_and_prompt(monkeypatch):
    from app.core.analyzer_strategies import _scrub_user_home_paths
    from app.core.path_utils import scrub_user_home_paths
    from app.log_filter import scrub_diagnostic_text

    monkeypatch.setenv("USERPROFILE", r"C:\Users\TestUser")
    monkeypatch.setenv("HOME", r"/home/testuser")

    sample_win = r"Failed to load C:\Users\TestUser\documents\report.pdf"
    sample_posix = r"Failed to load /home/testuser/documents/report.pdf"

    log_win = scrub_diagnostic_text(sample_win)
    prompt_win = _scrub_user_home_paths(sample_win)
    util_win = scrub_user_home_paths(sample_win)

    assert (
        log_win
        == prompt_win
        == util_win
        == r"Failed to load <USER_HOME>\documents\report.pdf"
    )

    log_posix = scrub_diagnostic_text(sample_posix)
    prompt_posix = _scrub_user_home_paths(sample_posix)
    util_posix = scrub_user_home_paths(sample_posix)

    assert (
        log_posix
        == prompt_posix
        == util_posix
        == r"Failed to load <USER_HOME>/documents/report.pdf"
    )


def test_scrub_user_home_paths_caching():
    from app.core.path_utils import _get_compiled_home_patterns, scrub_user_home_paths

    _get_compiled_home_patterns.cache_clear()
    info_start = _get_compiled_home_patterns.cache_info()
    assert info_start.hits == 0

    text = "Accessing /custom/home/user/data.txt"
    res1 = scrub_user_home_paths(text, home_dir="/custom/home/user")
    info_after_1 = _get_compiled_home_patterns.cache_info()
    assert info_after_1.misses >= 1

    hits_before = info_after_1.hits
    res2 = scrub_user_home_paths(text, home_dir="/custom/home/user")
    info_after_2 = _get_compiled_home_patterns.cache_info()
    assert info_after_2.hits == hits_before + 1
    assert res1 == res2 == "Accessing <USER_HOME>/data.txt"


def test_cli_main_does_not_leak_log_scrubbing_filters_onto_root_logger(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Repeated in-process CLI main() runs detach LogScrubbingFilter instances on exit."""
    from types import SimpleNamespace
    from unittest.mock import patch

    from app.main import (
        _close_tracked_log_handlers,
        _configure_settings_and_logging,
        main,
    )

    ws = tmp_path / "cli_ws"
    ws.mkdir()
    (ws / "note.txt").write_text("sample note", encoding="utf-8")
    settings_path = tmp_path / "cli_settings.json"

    root_logger = logging.getLogger()
    sentinel_handler = logging.NullHandler()
    root_logger.addHandler(sentinel_handler)
    try:
        for _ in range(5):
            with (
                patch(
                    "sys.argv",
                    [
                        "sortify",
                        "--settings-file",
                        str(settings_path),
                        "scan",
                        str(ws),
                        "--json",
                    ],
                ),
                pytest.raises(SystemExit),
            ):
                main()

        assert not any(isinstance(f, LogScrubbingFilter) for f in root_logger.filters)
        assert not any(
            isinstance(f, LogScrubbingFilter) for f in sentinel_handler.filters
        )

        # Direct calls without tracked_filters remain idempotent rather than stacking duplicates
        tracked_handlers: list[logging.Handler] = []
        tracked_filters: list[tuple[logging.Filterer, logging.Filter]] = []
        args = SimpleNamespace(
            settings_file=str(settings_path),
            profile=None,
            max_workers=None,
            max_folders=None,
            max_depth=None,
            max_features=None,
            contextual_renaming=None,
            preserve_hierarchy=None,
            cleanup_empty_folders=None,
            conflict_policy=None,
            sorting_strategy=None,
            coherence_threshold=None,
            vision_engine=None,
            ocr_languages=None,
            ocr_gpu_enabled=None,
            audio_gpu_enabled=None,
            audio_max_workers=None,
            accept_ai_consent=False,
            decline_ai_consent=False,
            non_interactive=True,
            skip_wizard=True,
        )
        try:
            _configure_settings_and_logging(
                args,
                tracked_handlers=tracked_handlers,
                tracked_filters=tracked_filters,
            )
            _configure_settings_and_logging(
                args,
                tracked_handlers=tracked_handlers,
                tracked_filters=tracked_filters,
            )
            assert (
                sum(isinstance(f, LogScrubbingFilter) for f in root_logger.filters) == 1
            )
            assert (
                sum(isinstance(f, LogScrubbingFilter) for f in sentinel_handler.filters)
                == 1
            )
        finally:
            _close_tracked_log_handlers(tracked_handlers, tracked_filters)
    finally:
        root_logger.removeHandler(sentinel_handler)


def test_scrub_diagnostic_text_redacts_all_pii_phi_categories_and_preserves_newlines():
    from app.log_filter import scrub_diagnostic_text
    from tests.synthetic_secrets import make_stripe_key

    stripe_key = make_stripe_key()
    fake_home = "/home/jdoe"
    raw_lines = [
        f"Path: {fake_home}/records/intake.pdf",
        "Email: jane.doe@clinic.org",
        "Phone: (555) 234-5678",
        "SSN: 123-45-6789",
        "Patient Name: Jane Doe",
        "MRN: 98765432",
        "DOB: 04/12/1985",
        "Diagnosis: Type 2 diabetes mellitus",
        f"Secret: token={stripe_key}",
    ]
    scrubbed = scrub_diagnostic_text("\n".join(raw_lines), home_dir=fake_home)

    # Newline structure is preserved
    assert len(scrubbed.splitlines()) == len(raw_lines)

    # Zero plaintext leaks across home path, secret, and all 7 PII/PHI categories
    for sensitive in (
        fake_home,
        "jane.doe@clinic.org",
        "555",
        "234-5678",
        "123-45-6789",
        "Jane Doe",
        "98765432",
        "04/12/1985",
        "diabetes",
        stripe_key,
    ):
        assert sensitive not in scrubbed

    # Typed placeholders are emitted
    assert "<USER_HOME>/records/intake.pdf" in scrubbed
    assert "[REDACTED_EMAIL]" in scrubbed
    assert "[REDACTED_PHONE]" in scrubbed
    assert "[REDACTED_SSN]" in scrubbed
    assert "[REDACTED_PHI]" in scrubbed
    assert "[REDACTED_SECRET]" in scrubbed


def test_log_scrubbing_filter_redacts_all_pii_phi_is_idempotent_and_exception_safe():
    from tests.synthetic_secrets import make_github_pat

    gh_pat = make_github_pat()
    fake_home = "/home/jdoe"
    log_filter = LogScrubbingFilter(fake_home)

    # Standard record with PII/PHI across message, args, and exception
    try:
        raise RuntimeError(
            f"Patient Name: Jane Doe MRN: 98765432 DOB: 04/12/1985 Diagnosis: hypertension at {fake_home}/chart.pdf"
        )
    except RuntimeError:
        import sys

        exc_info = sys.exc_info()

    record = logging.LogRecord(
        name="test_pii",
        level=logging.ERROR,
        pathname=__file__,
        lineno=1,
        msg="Failed for %s (email jane.doe@clinic.org, phone (555) 234-5678, SSN 123-45-6789)",
        args=(f"{fake_home}/intake.pdf token={gh_pat}",),
        exc_info=exc_info,
    )

    assert log_filter.filter(record) is True
    first_msg = record.getMessage()
    first_exc = record.exc_text or ""

    # Idempotent on repeated calls
    assert log_filter.filter(record) is True
    assert record.getMessage() == first_msg
    assert (record.exc_text or "") == first_exc

    combined = f"{first_msg}\n{first_exc}"
    for sensitive in (
        fake_home,
        "jane.doe@clinic.org",
        "234-5678",
        "123-45-6789",
        "Jane Doe",
        "98765432",
        "04/12/1985",
        "hypertension",
        gh_pat,
    ):
        assert sensitive not in combined

    assert "[REDACTED_EMAIL]" in first_msg
    assert "[REDACTED_PHONE]" in first_msg
    assert "[REDACTED_SSN]" in first_msg
    assert "[REDACTED_SECRET]" in first_msg
    assert "[REDACTED_PHI]" in first_exc
    assert "<USER_HOME>" in combined

    # Malformed record with mismatched format args must never raise
    malformed = logging.LogRecord(
        name="test_malformed",
        level=logging.ERROR,
        pathname=__file__,
        lineno=1,
        msg="Broken format %d %s for jane.doe@clinic.org",
        args=("not-an-int",),
        exc_info=None,
    )
    assert log_filter.filter(malformed) is True
    assert "jane.doe@clinic.org" not in str(malformed.msg)
    assert "[REDACTED_EMAIL]" in str(malformed.msg)


def test_write_smoke_test_error_redacts_pii_phi(tmp_path, monkeypatch):
    from app.main import write_smoke_test_error
    from tests.synthetic_secrets import make_stripe_key

    home = str(Path.home())
    stripe_key = make_stripe_key()
    diag_file = tmp_path / "smoke_test_error.txt"
    monkeypatch.chdir(tmp_path)

    err_msg = (
        f"Crash at {home}/intake.pdf\n"
        "Email: jane.doe@clinic.org Phone: (555) 234-5678 SSN: 123-45-6789\n"
        "Patient Name: Jane Doe MRN: 98765432 DOB: 04/12/1985 Diagnosis: Type 2 diabetes mellitus\n"
        f"Key: token={stripe_key}"
    )
    write_smoke_test_error(err_msg, include_traceback=False)

    assert diag_file.exists()
    content = diag_file.read_text(encoding="utf-8")
    for sensitive in (
        home,
        "jane.doe@clinic.org",
        "234-5678",
        "123-45-6789",
        "Jane Doe",
        "98765432",
        "04/12/1985",
        "diabetes",
        stripe_key,
    ):
        assert sensitive not in content
    assert "<USER_HOME>/intake.pdf" in content
    assert "[REDACTED_EMAIL]" in content
    assert "[REDACTED_PHONE]" in content
    assert "[REDACTED_SSN]" in content
    assert "[REDACTED_PHI]" in content
    assert "[REDACTED_SECRET]" in content
