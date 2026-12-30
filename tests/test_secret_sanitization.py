import time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from app.core.analyzer_strategies import GenerativeNamingStrategy
from app.core.model_registry import SharedModelRegistry
from app.core.policy_engine import PolicyEngine
from app.core.quarantine_interceptor import scrub_pii_from_text
from app.core.text_utils import (
    contains_secrets,
    sanitize_secret_patterns,
)


@pytest.fixture(autouse=True)
def _bind_consented_settings():
    registry = SharedModelRegistry.get_instance()
    registry.bind_settings(SimpleNamespace(AI_CONSENT_GRANTED=True, MODEL_THREADS=2))
    yield
    registry.clear_cached_settings()


def test_contains_secrets_and_sanitization_formats():
    """Verify secret pattern detection and sanitization across API keys, JWTs, Bearer tokens, private keys, SSNs, credit cards, and high-entropy tokens."""
    secrets = [
        "sk_live_51Nxabc123XYZ4567890abcdef",
        "ghp_1234567890abcdef1234567890abcdef123456",
        "AKIAIOSFODNN7EXAMPLE",
        "Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIxMjM0NTY3ODkwIiwibmFtZSI6IkpvaG4gRG9lIiwiaWF0IjoxNTE2MjM5MDIyfQ.SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c",
        "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIxMjM0NTY3ODkwIiwibmFtZSI6IkpvaG4gRG9lIiwiaWF0IjoxNTE2MjM5MDIyfQ.SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c",
        "-----BEGIN PRIVATE KEY-----\nMIIEvgIBADANBgkqhkiG9w0BAQEFAASCBKgwggSkAgEAAoIBAQC...\n-----END PRIVATE KEY-----",
        "123-45-6789",
        "4532 1234 5678 9012",
        "a8F93b12C4d5E6f7A8b9C0d1e2f3a4b5",
    ]

    for secret in secrets:
        assert contains_secrets(secret) is True, f"Failed to detect secret in: {secret}"
        sanitized = sanitize_secret_patterns(secret)
        assert not contains_secrets(sanitized), (
            f"Sanitized text still contains secret: {sanitized}"
        )


def test_generative_naming_strategy_secret_scrubbing_and_fallback():
    """Verify GenerativeNamingStrategy._get_cluster_keywords scrubs secret patterns and falls back to TF-IDF when title length < 2."""
    strategy = GenerativeNamingStrategy()
    strategy._model_initialized = True
    strategy.generator = MagicMock()
    strategy.stop_words = {"the", "and"}
    strategy.max_features = 3

    docs = [
        "Financial report for fiscal year 2026",
        "Quarterly earnings and tax summaries",
    ]

    # 1. Full secret title -> scrubbed to < 2 chars -> triggers fallback to TF-IDF super()._get_cluster_keywords(docs)
    with patch.object(
        strategy, "_run_prompt", return_value="sk_live_51Nxabc123XYZ4567890abcdef"
    ):
        folder_name = strategy._get_cluster_keywords(docs)
        # Should fall back to TF-IDF keywords
        assert folder_name != "sk_live_51Nxabc123XYZ4567890abcdef"
        assert not contains_secrets(folder_name)
        assert len(folder_name) >= 2

    # 2. Mixed title containing secret + legitimate words -> secret scrubbed, remaining words preserved
    with patch.object(
        strategy,
        "_run_prompt",
        return_value="Project ghp_1234567890abcdef1234567890abcdef123456 Reports",
    ):
        folder_name = strategy._get_cluster_keywords(docs)
        assert folder_name == "Project Reports"
        assert not contains_secrets(folder_name)

    # 3. AWS Key title -> scrubbed to < 2 chars -> fallback
    with patch.object(strategy, "_run_prompt", return_value="AKIAIOSFODNN7EXAMPLE"):
        folder_name = strategy._get_cluster_keywords(docs)
        assert not contains_secrets(folder_name)
        assert folder_name != "AKIAIOSFODNN7EXAMPLE"


def test_quarantine_interceptor_secret_redaction():
    """Verify scrub_pii_from_text in quarantine_interceptor redacts credentials using [REDACTED_SECRET]."""
    raw_doc = "API Key: sk_live_51Nxabc123XYZ4567890abcdef\nSSN: 123-45-6789"
    scrubbed = scrub_pii_from_text(raw_doc)

    assert "sk_live_" not in scrubbed
    assert "[REDACTED_SECRET]" in scrubbed
    assert "[REDACTED_SSN]" in scrubbed


def test_policy_engine_secret_matching():
    """Verify PolicyEngine reuses shared secret detection logic."""
    doc_with_secret = "Configuration file containing Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIxMjM0NTY3ODkwIiwibmFtZSI6IkpvaG4gRG9lIiwiaWF0IjoxNTE2MjM5MDIyfQ.SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c"
    doc_clean = "Standard project documentation without credentials"

    assert PolicyEngine.contains_secrets(doc_with_secret) is True
    assert PolicyEngine.contains_secrets(doc_clean) is False

    policies = [
        {
            "type": "secret",
            "expression": "secret",
            "target_path": "Quarantine/Secrets",
            "priority": 100,
        }
    ]

    rule_match = PolicyEngine.evaluate_policies(
        "config.env", doc_with_secret, None, policies
    )
    assert rule_match is not None
    assert rule_match.target_path == "Quarantine/Secrets"

    rule_no_match = PolicyEngine.evaluate_policies(
        "readme.md", doc_clean, None, policies
    )
    assert rule_no_match is None


def test_secret_sanitization_performance():
    """Verify pattern matching logic runs in under 5ms per title."""
    candidate_titles = [
        "Project sk_live_51Nxabc123XYZ4567890abcdef Reports",
        "Quarterly Financial Statements 2026",
        "ghp_1234567890abcdef1234567890abcdef123456 Notes",
        "Medical Records Phase 3",
        "AKIAIOSFODNN7EXAMPLE Data",
    ] * 20  # 100 titles

    start_time = time.perf_counter()
    for title in candidate_titles:
        _ = sanitize_secret_patterns(title)
    elapsed_ms = (time.perf_counter() - start_time) * 1000.0

    avg_ms = elapsed_ms / len(candidate_titles)
    assert avg_ms < 5.0, f"Average execution time {avg_ms:.3f}ms exceeded 5ms limit"


def test_legitimate_vocabulary_preserved():
    """Verify legitimate folder names and English vocabulary are preserved intact."""
    legitimate_titles = [
        "Quarterly Financial Statements",
        "Project Alpha Documentation 2026",
        "Clinical Trial Phase 3 Data",
        "Human Resources Payroll Summaries",
    ]

    for title in legitimate_titles:
        assert contains_secrets(title) is False
        assert sanitize_secret_patterns(title) == title


def test_sanitize_name_removes_secrets_and_preserves_extensions():
    """Verify sanitize_name removes Stripe, GitHub, AWS, Mailgun, Bearer, JWT, and private key strings from input names while preserving valid file extensions."""
    from app.core.path_utils import sanitize_name

    test_cases = [
        ("Invoice_sk_live_51Nxabc123XYZ4567890abcdef_2026.pdf", "Invoice_2026.pdf"),
        ("sk_live_51Nxabc123XYZ4567890abcdef.pdf", "Unnamed_safe.pdf"),
        (
            "Project_ghp_1234567890abcdef1234567890abcdef123456_Notes.txt",
            "Project_Notes.txt",
        ),
        ("AKIAIOSFODNN7EXAMPLE.docx", "Unnamed_safe.docx"),
        (
            "Mailgun_key-12345678901234567890123456789012_Config.json",
            "Mailgun_Config.json",
        ),
        (
            "Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIxMjM0NTY3ODkwIiwibmFtZSI6IkpvaG4gRG9lIiwiaWF0IjoxNTE2MjM5MDIyfQ.SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c.pdf",
            "Unnamed_safe.pdf",
        ),
        (
            "-----BEGIN PRIVATE KEY-----\nMIIEvgIBADANBgkqhkiG9w0BAQEFAASCBKgwggSkAgEAAoIBAQC...\n-----END PRIVATE KEY-----",
            "Unnamed_safe",
        ),
    ]

    for raw, expected in test_cases:
        result = sanitize_name(raw)
        assert result == expected, f"Expected '{expected}' for '{raw}', got '{result}'"
        assert not contains_secrets(result), (
            f"Sanitized result '{result}' still contains secrets!"
        )


def test_sanitize_folder_key_removes_secrets_from_path_segments():
    """Verify _sanitize_folder_key_with_base removes secret tokens from folder path segments and returns safe folder keys."""
    from app.core.path_utils import _sanitize_folder_key_with_base

    raw_key1 = "Folder/sk_live_51Nxabc123XYZ4567890abcdef/Documents"
    safe_key1, transformed1 = _sanitize_folder_key_with_base(raw_key1)
    assert transformed1 is True
    assert "sk_live_" not in safe_key1
    assert "Folder" in safe_key1
    assert "Documents" in safe_key1

    raw_win_key = r"Folder\sk_live_51Nxabc123XYZ4567890abcdef\Documents"
    safe_win_key, transformed_win = _sanitize_folder_key_with_base(raw_win_key)
    assert transformed_win is True
    assert "sk_live_" not in safe_win_key
    assert "Folder" in safe_win_key
    assert "Documents" in safe_win_key

    raw_key2 = "ghp_1234567890abcdef1234567890abcdef123456"
    safe_key2, transformed2 = _sanitize_folder_key_with_base(raw_key2)
    assert transformed2 is True
    assert safe_key2 == "Unnamed_safe"
    assert not contains_secrets(safe_key2)


def test_sanitize_plan_sanitizes_leaf_filenames_and_target_filenames():
    """Verify _sanitize_plan_with_base sanitizes leaf node filenames and target filename fields in sorting plans."""
    from app.core.path_utils import _sanitize_plan_with_base

    plan = {
        "sk_live_51Nxabc123XYZ4567890abcdef": {
            "__type__": "directory",
            "doc_sk_live_51Nxabc123XYZ4567890abcdef.pdf": {
                "__type__": "file",
                "target_filename": "doc_sk_live_51Nxabc123XYZ4567890abcdef.pdf",
            },
            "AKIAIOSFODNN7EXAMPLE.docx": None,
        }
    }

    sanitized, warnings = _sanitize_plan_with_base(plan)

    assert "Unnamed_safe" in sanitized
    dir_content = sanitized["Unnamed_safe"]
    assert "doc.pdf" in dir_content
    assert dir_content["doc.pdf"]["target_filename"] == "doc.pdf"
    assert dir_content["doc.pdf"].get("confirmed") is True
    assert "Unnamed_safe.docx" in dir_content
    assert len(warnings) > 0


def test_verification_engine_plan_integrity_with_secrets():
    """Verify VerificationEngine.verify_plan_integrity succeeds on plans containing secret target filenames."""
    from app.core.verifier import VerificationEngine

    plan = {
        "Folder": {
            "doc_sk_live_51Nxabc123XYZ4567890abcdef.pdf": {
                "__type__": "file",
                "relative_source": "doc_sk_live_51Nxabc123XYZ4567890abcdef.pdf",
                "target_filename": "doc_sk_live_51Nxabc123XYZ4567890abcdef.pdf",
            }
        }
    }

    result = VerificationEngine.verify_plan_integrity("/base/dir", plan)
    assert result["success"] is True
    assert "Folder" in result["plan"]
    assert "doc.pdf" in result["plan"]["Folder"]

    win_plan = {
        "Folder": {
            r"doc_sk_live_51Nxabc123XYZ4567890abcdef.pdf": {
                "__type__": "file",
                "relative_source": r"Folder\doc_sk_live_51Nxabc123XYZ4567890abcdef.pdf",
                "target_filename": r"Folder\doc_sk_live_51Nxabc123XYZ4567890abcdef.pdf",
            }
        }
    }

    win_result = VerificationEngine.verify_plan_integrity(r"C:\base\dir", win_plan)
    assert win_result["success"] is True
    assert "Folder" in win_result["plan"]
    assert "doc.pdf" in win_result["plan"]["Folder"]
    assert win_result["plan"]["Folder"]["doc.pdf"]["target_filename"] == "doc.pdf"


def test_contextual_file_renamer_scrubs_secrets():
    """Verify ContextExtractor and FileRenamerEngine scrub secret tokens from document text and keywords."""
    from app.core.file_renamer import ContextExtractor, FileRenamerEngine

    text_with_secrets = "API key: sk_live_51Nxabc123XYZ4567890abcdef AWS: AKIAIOSFODNN7EXAMPLE Financial Quarter Report 2026"
    keywords = ContextExtractor.extract_keywords_tfidf(text_with_secrets)
    for kw in keywords:
        assert not contains_secrets(kw)

    renamer = FileRenamerEngine()
    plan = {"Docs": {"scan001.pdf": None}}
    updated = renamer.process_sorting_plan(
        plan, {"scan001.pdf": text_with_secrets}, base_dir=""
    )
    new_fn = updated["Docs"]["scan001.pdf"]["target_filename"]
    assert not contains_secrets(new_fn)
    assert "sk_live_" not in new_fn
    assert "AKIA" not in new_fn


def test_high_entropy_subtoken_preserves_surrounding_segments():
    """Verify delimiter-separated compound words scrub high-entropy sub-tokens without erasing surrounding words."""
    from app.core.path_utils import sanitize_name

    compound = "Project_a8F93b12C4d5E6f7A8b9C0d1e2f3a4b5_Notes"
    scrubbed = sanitize_secret_patterns(compound)
    assert not contains_secrets(scrubbed)
    assert "Project" in scrubbed
    assert "Notes" in scrubbed

    redacted = sanitize_secret_patterns(compound, replacement="[REDACTED]")
    assert redacted == "Project_[REDACTED]_Notes"

    pure_compound = "a8F93b12C4d5E6f7A8b9C0d1e2f3a4b5_b9G04c23D5e6F7a8B9c0D1e2f3a4b5c6"
    assert sanitize_secret_patterns(pure_compound) == ""

    assert (
        sanitize_name("Project_a8F93b12C4d5E6f7A8b9C0d1e2f3a4b5_Notes.pdf")
        == "Project_Notes.pdf"
    )


def test_macos_tmpdir_high_entropy_base_dir_preserved(tmp_path):
    """Verify macOS-style high-entropy TMPDIR segments in base_dir or existing directories are preserved."""
    from app.core.path_utils import _sanitize_folder_key_with_base
    from app.core.verifier import VerificationEngine

    # 1. Virtual macOS base_dir passed to VerificationEngine.verify_plan_integrity
    macos_base = "/private/var/folders/24/8k48jl6d249rn9qfxwsl6xvm0000gn/T/tmpia0iqzuq"
    dest_folder = f"{macos_base}/Investment-Finance"
    secret_dest = f"{macos_base}/sk_live_51Nxabc123XYZ4567890abcdef/Docs"
    pure_secret_dest = f"{macos_base}/sk_live_51Nxabc123XYZ4567890abcdef"
    plan = {
        dest_folder: {
            "finance_doc.txt": {
                "__type__": "file",
                "relative_source": "finance_doc.txt",
                "target_filename": "finance_doc.txt",
            }
        },
        secret_dest: {
            "notes.txt": {
                "__type__": "file",
                "relative_source": "notes.txt",
                "target_filename": "notes.txt",
            }
        },
        pure_secret_dest: {
            "secret_only.txt": {
                "__type__": "file",
                "relative_source": "secret_only.txt",
                "target_filename": "secret_only.txt",
            }
        },
    }

    result = VerificationEngine.verify_plan_integrity(macos_base, plan)
    assert result["success"] is True, f"Unexpected verification warnings: {result}"
    assert dest_folder in result["plan"]
    assert f"{macos_base}/Docs" in result["plan"]
    assert f"{macos_base}/Unnamed_safe" in result["plan"]

    # 2. Existing local directory with high-entropy OS temp segment called via _sanitize_folder_key_with_base directly
    existing_tmp = (
        tmp_path / "var" / "folders" / "24" / "8k48jl6d249rn9qfxwsl6xvm0000gn" / "T"
    )
    existing_tmp.mkdir(parents=True)
    raw_target = str(existing_tmp / "Sorted_Output")
    safe_target, transformed = _sanitize_folder_key_with_base(raw_target)
    assert safe_target == raw_target
    assert transformed is False

    # 3. UNC shares and reserved OS names in absolute path segments
    unc_key, unc_trans = _sanitize_folder_key_with_base(
        r"\\server\share\sk_live_51Nxabc123XYZ4567890abcdef\Docs"
    )
    assert unc_key == r"\\server\share\Docs"
    assert unc_trans is True

    short_unc, _ = _sanitize_folder_key_with_base(r"\\server")
    assert short_unc == r"\\server"

    reserved_abs, res_trans = _sanitize_folder_key_with_base("/Volumes/Backup/CON.txt")
    assert reserved_abs == "/Volumes/Backup/CON_safe.txt"
    assert res_trans is True


def test_redact_proxy_url_credentials_and_edge_cases():
    """Verify redact_proxy_url masks embedded credentials while handling edge cases without raising."""
    from app.core.text_utils import redact_proxy_url

    assert (
        redact_proxy_url("http://alice:proxy-pass@proxy.example.com:8080")
        == "http://[REDACTED]@proxy.example.com:8080"
    )
    assert (
        redact_proxy_url("https://alice@proxy.example.com:8443/path?x=1")
        == "https://[REDACTED]@proxy.example.com:8443/path?x=1"
    )
    assert (
        redact_proxy_url("http://alice:p%40ss%3Aword@proxy.example.com:8080")
        == "http://[REDACTED]@proxy.example.com:8080"
    )
    assert (
        redact_proxy_url("http://alice:p@ss@proxy.example.com:8080")
        == "http://[REDACTED]@proxy.example.com:8080"
    )
    assert (
        redact_proxy_url("http://user:pass@[::1]:8080")
        == "http://[REDACTED]@[::1]:8080"
    )
    assert (
        redact_proxy_url("http://proxy.example.com:8080")
        == "http://proxy.example.com:8080"
    )
    assert redact_proxy_url("") == ""
    assert redact_proxy_url("   ") == ""
    assert redact_proxy_url("<DECRYPTION_FAILED>") == "<DECRYPTION_FAILED>"
    assert redact_proxy_url("enc:ciphertext_payload") == "[REDACTED]"
    # Malformed IPv6 URL and scheme-less userinfo do not raise and still redact
    malformed = redact_proxy_url("http://user:pass@[::1")
    assert "user" not in malformed
    assert "pass" not in malformed
    assert "[REDACTED]@" in malformed
    schemeless = redact_proxy_url("user:pass@proxy.example.com:8080")
    assert schemeless == "[REDACTED]@proxy.example.com:8080"


def test_url_userinfo_secret_detection_sanitization_and_log_scrubbing():
    """Verify URL userinfo is detected/scrubbed in text_utils and LogScrubbingFilter while preserving emails."""
    import logging

    from app.log_filter import LogScrubbingFilter, scrub_diagnostic_text

    proxy_with_creds = "http://alice:proxy-pass@proxy.example.com:8080"
    ipv6_proxy = "http://user:pass@[::1]:8080"
    unauth_proxy = "http://proxy.example.com:8080"
    email_text = "Contact alice@example.com for support regarding https://example.com/users/alice@example.com"

    assert contains_secrets(proxy_with_creds) is True
    assert contains_secrets(ipv6_proxy) is True
    assert contains_secrets(unauth_proxy) is False
    assert contains_secrets(email_text) is False

    scrubbed = sanitize_secret_patterns(f"Using proxy {proxy_with_creds} now")
    assert scrubbed == "Using proxy http://[REDACTED]@proxy.example.com:8080 now"
    assert contains_secrets(scrubbed) is False

    scrubbed_custom = sanitize_secret_patterns(
        proxy_with_creds, replacement="[REDACTED_SECRET]"
    )
    assert scrubbed_custom == "http://[REDACTED_SECRET]@proxy.example.com:8080"
    assert contains_secrets(scrubbed_custom) is False

    assert sanitize_secret_patterns(email_text) == email_text
    assert sanitize_secret_patterns(unauth_proxy) == unauth_proxy

    # LogScrubbingFilter and scrub_diagnostic_text automatically redact URL credentials
    diag = scrub_diagnostic_text(f"Proxy changed to {proxy_with_creds}")
    assert "alice" not in diag
    assert "proxy-pass" not in diag
    assert "http://[REDACTED_SECRET]@proxy.example.com:8080" in diag

    log_filter = LogScrubbingFilter(home_dir="/home/tester")
    record = logging.LogRecord(
        name="test",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg="Proxy configured: %s",
        args=(proxy_with_creds,),
        exc_info=None,
    )
    assert log_filter.filter(record) is True
    formatted = record.getMessage()
    assert "alice" not in formatted
    assert "proxy-pass" not in formatted
    assert "http://[REDACTED_SECRET]@proxy.example.com:8080" in formatted
