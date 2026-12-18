import json
import logging
import os
from unittest.mock import patch

import pytest
from pydantic import ValidationError

from app.config import AppSettings, Settings


def test_valid_relative_paths():
    """Valid relative paths should be accepted without validation warnings."""
    settings = Settings(
        KEYWORD_RULES={"test": "valid/relative/path", "docs": "documents"}
    )
    assert settings.KEYWORD_RULES["test"] == "valid/relative/path"
    assert settings.KEYWORD_RULES["docs"] == "documents"


def test_reject_directory_traversal():
    """Paths containing '..' segments should be rejected."""
    with pytest.raises(ValidationError) as exc_info:
        Settings(KEYWORD_RULES={"test": "../outside/path"})
    assert "directory traversal segments" in str(exc_info.value)

    with pytest.raises(ValidationError) as exc_info2:
        Settings(KEYWORD_RULES={"test": "folder/../../etc"})
    assert "directory traversal segments" in str(exc_info2.value)


def test_reject_absolute_paths():
    """Absolute paths should be rejected."""
    with pytest.raises(ValidationError) as exc_info:
        Settings(KEYWORD_RULES={"test": "/absolute/path"})
    assert "absolute path" in str(exc_info.value)

    with pytest.raises(ValidationError) as exc_info2:
        Settings(KEYWORD_RULES={"test": "\\windows\\absolute\\path"})
    assert "absolute path" in str(exc_info2.value)

    with pytest.raises(ValidationError) as exc_info3:
        Settings(KEYWORD_RULES={"test": "C:\\fake\\path"})
    assert "absolute path" in str(exc_info3.value)


def test_reject_illegal_characters():
    """Paths containing illegal OS characters should be rejected."""
    with pytest.raises(ValidationError) as exc_info:
        Settings(KEYWORD_RULES={"test": "folder/with:colon"})
    assert "illegal characters" in str(exc_info.value)

    with pytest.raises(ValidationError) as exc_info2:
        Settings(KEYWORD_RULES={"test": "folder/with<bad>chars"})
    assert "illegal characters" in str(exc_info2.value)


def test_fallback_mechanics(tmp_path, caplog):
    """When an invalid path is detected during load, the application reverts to default empty settings."""
    mock_filepath = tmp_path / "settings.json"
    invalid_data = {"KEYWORD_RULES": {"bad": "../traversal"}}
    mock_filepath.write_text(json.dumps(invalid_data))

    with caplog.at_level(logging.WARNING):
        app_settings = AppSettings(filepath=str(mock_filepath))

    # The invalid path should have triggered a fallback to default (empty dict)
    assert app_settings.KEYWORD_RULES == {}
    assert "Invalid KEYWORD_RULES in config, using default:" in caplog.text

    # Now check that valid data loads correctly
    valid_data = {"KEYWORD_RULES": {"good": "valid/path"}}
    mock_filepath.write_text(json.dumps(valid_data))
    app_settings.load()
    assert app_settings.KEYWORD_RULES == {"good": "valid/path"}


def test_runtime_validation_trigger(tmp_path):
    """Runtime assignments to KEYWORD_RULES automatically trigger validation."""
    mock_filepath = tmp_path / "settings.json"
    app_settings = AppSettings(filepath=str(mock_filepath))

    # Valid assignment works
    app_settings.KEYWORD_RULES = {"good": "valid/path"}
    assert app_settings.KEYWORD_RULES == {"good": "valid/path"}

    # Invalid assignment raises ValidationError and the state remains unchanged
    with pytest.raises(ValidationError):
        app_settings.KEYWORD_RULES = {"bad": "/absolute/path"}

    assert app_settings.KEYWORD_RULES == {"good": "valid/path"}

    # Cleanup the timer to avoid background thread noise in pytest
    if app_settings._save_timer:
        app_settings._save_timer.cancel()


def test_config_parameter_bounds():
    """Test that out-of-bounds configuration values are rejected."""
    # MAX_WORKERS: 1 to 64
    with pytest.raises(ValidationError):
        Settings(MAX_WORKERS=0)
    with pytest.raises(ValidationError):
        Settings(MAX_WORKERS=65)
    assert Settings(MAX_WORKERS=1).MAX_WORKERS == 1
    assert Settings(MAX_WORKERS=64).MAX_WORKERS == 64

    # MAX_FOLDERS: 1 to 50
    with pytest.raises(ValidationError):
        Settings(MAX_FOLDERS=0)
    with pytest.raises(ValidationError):
        Settings(MAX_FOLDERS=51)

    # MAX_DEPTH: 1 to 10
    with pytest.raises(ValidationError):
        Settings(MAX_DEPTH=0)
    with pytest.raises(ValidationError):
        Settings(MAX_DEPTH=11)

    # MAX_FEATURES: 1 to 10
    with pytest.raises(ValidationError):
        Settings(MAX_FEATURES=0)
    with pytest.raises(ValidationError):
        Settings(MAX_FEATURES=11)

    # MODEL_THREADS: 1 to 32
    with pytest.raises(ValidationError):
        Settings(MODEL_THREADS=0)
    with pytest.raises(ValidationError):
        Settings(MODEL_THREADS=33)
    assert Settings(MODEL_THREADS=1).MODEL_THREADS == 1
    assert Settings(MODEL_THREADS=32).MODEL_THREADS == 32
    assert Settings().MODEL_THREADS == 2

    # COHERENCE_THRESHOLD: 0.0 to 1.0
    with pytest.raises(ValidationError):
        Settings(COHERENCE_THRESHOLD=-0.1)
    with pytest.raises(ValidationError):
        Settings(COHERENCE_THRESHOLD=1.1)
    assert Settings(COHERENCE_THRESHOLD=0.0).COHERENCE_THRESHOLD == 0.0
    assert Settings(COHERENCE_THRESHOLD=1.0).COHERENCE_THRESHOLD == 1.0
    assert Settings().COHERENCE_THRESHOLD == 0.5


def test_config_invalid_structures():
    """Test that invalid types/structures are rejected."""
    with pytest.raises(ValidationError):
        Settings(KEYWORD_RULES=[1, 2, 3])  # Should be a dict
    with pytest.raises(ValidationError):
        Settings(MAX_WORKERS="not an int")
    with pytest.raises(ValidationError):
        Settings(CLEANUP_EMPTY_FOLDERS="invalid bool")


def test_protected_paths_validation():
    """Test validation of protected paths setting."""
    # Default is empty list
    assert Settings().PROTECTED_PATHS == []

    # Valid absolute paths are allowed
    settings = Settings(PROTECTED_PATHS=["/absolute/path", "/another/absolute/path"])
    assert settings.PROTECTED_PATHS == ["/absolute/path", "/another/absolute/path"]

    # Relative paths are rejected
    with pytest.raises(ValidationError) as exc_info:
        Settings(PROTECTED_PATHS=["relative/path"])
    assert "absolute path" in str(exc_info.value)

    # Non-string types are rejected
    with pytest.raises(ValidationError) as exc_info:
        Settings(PROTECTED_PATHS=[123])
    assert "string" in str(exc_info.value)

    # Wildcard patterns are rejected
    for wildcard in ("*", "?", "[", "]"):
        with pytest.raises(ValidationError) as exc_info:
            Settings(PROTECTED_PATHS=[f"/absolute/path/with/{wildcard}"])
        assert "Wildcard" in str(exc_info.value) or "glob" in str(exc_info.value)


# --- New Tests for Overlapping Policies, Parameter Boundaries, & Fallback Mechanics ---


def test_validate_protected_paths_non_string_direct():
    """Directly call validate_protected_paths with a non-string element to cover line 51."""
    with pytest.raises(ValueError, match="Each protected path must be a string."):
        Settings.validate_protected_paths([123])


def test_validate_policies_not_dict_direct():
    """Test that a ValueError is raised if a policy is not a dict, calling the validator directly."""
    with pytest.raises(ValueError, match="Each policy must be a dictionary"):
        Settings.validate_policies([123])


def test_validate_policies_invalid_type():
    """Test that a ValueError is raised for invalid policy type."""
    with pytest.raises(ValidationError) as exc_info:
        Settings(
            POLICIES=[
                {
                    "type": "invalid",
                    "expression": "abc",
                    "target_path": "valid",
                    "priority": 1,
                }
            ]
        )
    assert "Invalid policy type" in str(exc_info.value)


def test_validate_policies_invalid_expression():
    """Test that a ValueError is raised if policy expression is empty or not a string."""
    with pytest.raises(ValidationError) as exc_info:
        Settings(
            POLICIES=[
                {
                    "type": "keyword",
                    "expression": 123,
                    "target_path": "valid",
                    "priority": 1,
                }
            ]
        )
    assert "Policy expression must be a non-empty string" in str(exc_info.value)

    with pytest.raises(ValidationError) as exc_info2:
        Settings(
            POLICIES=[
                {
                    "type": "keyword",
                    "expression": "   ",
                    "target_path": "valid",
                    "priority": 1,
                }
            ]
        )
    assert "Policy expression must be a non-empty string" in str(exc_info2.value)


def test_validate_policies_invalid_priority():
    """Test that a ValueError is raised if policy does not have an integer priority."""
    with pytest.raises(ValidationError) as exc_info:
        Settings(
            POLICIES=[{"type": "keyword", "expression": "abc", "target_path": "valid"}]
        )
    assert "Policy must have an integer priority" in str(exc_info.value)

    with pytest.raises(ValidationError) as exc_info2:
        Settings(
            POLICIES=[
                {
                    "type": "keyword",
                    "expression": "abc",
                    "target_path": "valid",
                    "priority": "high",
                }
            ]
        )
    assert "Policy must have an integer priority" in str(exc_info2.value)


def test_policy_overlap_keyword_masks_keyword(caplog):
    """Test that rule overlap is detected when a keyword masks another keyword."""
    policies = [
        {
            "type": "keyword",
            "expression": "abc",
            "target_path": "path1",
            "priority": 10,
        },
        {
            "type": "keyword",
            "expression": "abcde",
            "target_path": "path2",
            "priority": 5,
        },
    ]
    with caplog.at_level(logging.WARNING):
        Settings(POLICIES=policies)
    assert "Rule overlap detected" in caplog.text
    assert "fully masked/shadowed by" in caplog.text


def test_policy_overlap_pattern_masks_pattern(caplog):
    """Test that rule overlap is detected when a pattern masks another pattern."""
    policies = [
        {
            "type": "pattern",
            "expression": "abc",
            "target_path": "path1",
            "priority": 10,
        },
        {
            "type": "pattern",
            "expression": "abcde",
            "target_path": "path2",
            "priority": 5,
        },
    ]
    with caplog.at_level(logging.WARNING):
        Settings(POLICIES=policies)
    assert "Rule overlap detected" in caplog.text


def test_policy_overlap_pattern_masks_override(caplog):
    """Test that rule overlap is detected when a pattern masks an override."""
    policies = [
        {
            "type": "pattern",
            "expression": "abc",
            "target_path": "path1",
            "priority": 10,
        },
        {
            "type": "override",
            "expression": "abcde",
            "target_path": "path2",
            "priority": 5,
        },
    ]
    with caplog.at_level(logging.WARNING):
        Settings(POLICIES=policies)
    assert "Rule overlap detected" in caplog.text


def test_policy_overlap_override_masks_override(caplog):
    """Test that rule overlap is detected when an override masks another override."""
    policies = [
        {
            "type": "override",
            "expression": "abc",
            "target_path": "path1",
            "priority": 10,
        },
        {
            "type": "override",
            "expression": "abcde",
            "target_path": "path2",
            "priority": 5,
        },
    ]
    with caplog.at_level(logging.WARNING):
        Settings(POLICIES=policies)
    assert "Rule overlap detected" in caplog.text


def test_policy_no_overlap_pattern_does_not_mask_keyword(caplog):
    """A higher priority pattern should NOT mask a lower priority keyword."""
    policies = [
        {
            "type": "pattern",
            "expression": "abc",
            "target_path": "path1",
            "priority": 10,
        },
        {
            "type": "keyword",
            "expression": "abcde",
            "target_path": "path2",
            "priority": 5,
        },
    ]
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        Settings(POLICIES=policies)
    assert "Rule overlap detected" not in caplog.text


def test_policy_no_overlap_override_does_not_mask_pattern(caplog):
    """A higher priority override should NOT mask a lower priority pattern."""
    policies = [
        {
            "type": "override",
            "expression": "abc",
            "target_path": "path1",
            "priority": 10,
        },
        {
            "type": "pattern",
            "expression": "abcde",
            "target_path": "path2",
            "priority": 5,
        },
    ]
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        Settings(POLICIES=policies)
    assert "Rule overlap detected" not in caplog.text


def test_policy_no_overlap_different_expressions(caplog):
    """Test that completely different expressions do not trigger any overlap warning (branch of is_masked_by where ha_expr is not in lo_expr)."""
    policies = [
        {
            "type": "keyword",
            "expression": "abc",
            "target_path": "path1",
            "priority": 10,
        },
        {"type": "keyword", "expression": "xyz", "target_path": "path2", "priority": 5},
    ]
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        Settings(POLICIES=policies)
    assert "Rule overlap detected" not in caplog.text


def test_policy_overlap_empty_expr_branch():
    """Test the branch in is_masked_by where an expression lower() is empty using a custom str subclass."""

    class TrickStr(str):
        def lower(self):
            return ""

    policies = [
        {
            "type": "keyword",
            "expression": TrickStr("abc"),
            "target_path": "path1",
            "priority": 10,
        },
        {
            "type": "keyword",
            "expression": TrickStr("abcde"),
            "target_path": "path2",
            "priority": 5,
        },
    ]
    settings = Settings(POLICIES=policies)
    assert len(settings.POLICIES) == 2


def test_app_settings_init_validation_error():
    """Test that AppSettings exits with code 1 if Settings initialization fails."""
    with (
        patch("sys.exit", side_effect=SystemExit) as mock_exit,
        patch.dict(os.environ, {"SORTIFY_MAX_WORKERS": "invalid"}),
    ):
        with pytest.raises(SystemExit):
            AppSettings()
        mock_exit.assert_called_once_with(1)


def test_app_settings_load_no_schema_file(tmp_path):
    """Test AppSettings load when config_schema.json does not exist."""
    from pathlib import Path

    mock_filepath = tmp_path / "settings.json"
    mock_filepath.write_text(json.dumps({"MAX_WORKERS": 8}))

    original_exists = Path.exists

    def mock_exists(self):
        if "config_schema.json" in str(self):
            return False
        return original_exists(self)

    with patch.object(Path, "exists", mock_exists):
        app_settings = AppSettings(filepath=str(mock_filepath))
        assert app_settings.MAX_WORKERS == 8


def test_app_settings_load_invalid_root_schema(tmp_path, caplog):
    """Test AppSettings load with non-dict root to trigger schema validation error with empty path."""
    mock_filepath = tmp_path / "settings.json"
    mock_filepath.write_text(json.dumps([1, 2, 3]))

    with caplog.at_level(logging.WARNING):
        AppSettings(filepath=str(mock_filepath))
    assert "Configuration validation failed for field 'root'" in caplog.text


def test_app_settings_load_schema_and_pydantic_error(tmp_path, caplog):
    """Test AppSettings load with both schema mismatch and setattr failure to cover branch 253->257."""
    mock_filepath = tmp_path / "settings.json"
    mock_filepath.write_text(
        json.dumps({"UNKNOWN_KEY": "some_value", "MAX_WORKERS": "invalid"})
    )

    caplog.clear()
    with caplog.at_level(logging.WARNING):
        AppSettings(filepath=str(mock_filepath))

    # UNKNOWN_KEY was skipped, MAX_WORKERS failed schema validation (logged).
    assert "Configuration validation failed for field 'MAX_WORKERS'" in caplog.text
    # Check that "Invalid MAX_WORKERS in config" was NOT logged to verify branch 253->257 is covered.
    assert "Invalid MAX_WORKERS in config" not in caplog.text


def test_app_settings_load_corrupt_json(tmp_path, caplog):
    """Test that loading a corrupt/invalid JSON file safely falls back to defaults."""
    mock_filepath = tmp_path / "settings.json"
    mock_filepath.write_text("{invalid json")

    with caplog.at_level(logging.WARNING):
        app_settings = AppSettings(filepath=str(mock_filepath))
    assert "Failed to load settings, using defaults:" in caplog.text
    assert app_settings._has_validation_errors is True


def test_app_settings_load_access_failure(tmp_path, caplog):
    """Test that loading settings with a PermissionError safely falls back to defaults."""
    mock_filepath = tmp_path / "settings.json"
    mock_filepath.write_text(json.dumps({"MAX_WORKERS": 8}))

    def mock_open_raise_permission(*args, **kwargs):
        raise PermissionError("Permission denied")

    with patch("builtins.open", mock_open_raise_permission):
        with caplog.at_level(logging.WARNING):
            app_settings = AppSettings(filepath=str(mock_filepath))
    assert "Failed to load settings, using defaults: Permission denied" in caplog.text
    assert app_settings._has_validation_errors is True


def test_app_settings_save_failure(tmp_path, caplog):
    """Test that a save failure logs an error message without crashing."""
    mock_filepath = tmp_path / "settings.json"
    app_settings = AppSettings(filepath=str(mock_filepath))

    # Mock open to raise permission error during save
    original_open = open

    def mock_open_write_fail(file, mode="r", *args, **kwargs):
        if file == str(mock_filepath) and "w" in mode:
            raise PermissionError("Write permission denied")
        return original_open(file, mode, *args, **kwargs)

    with patch("builtins.open", mock_open_write_fail):
        with caplog.at_level(logging.ERROR):
            with pytest.raises(PermissionError, match="Write permission denied"):
                app_settings._save()
    assert "Failed to save settings: Write permission denied" in caplog.text


def test_proxy_encryption_and_decryption_roundtrip(tmp_path):
    """Test that setting a proxy automatically encrypts it on disk but keeps it cleartext in memory."""
    mock_filepath = tmp_path / "settings.json"
    app_settings = AppSettings(filepath=str(mock_filepath))

    # Clean up background timers
    if app_settings._save_timer:
        app_settings._save_timer.cancel()

    proxy_string = "http" + "://user:password123@proxy.example.com:8080"
    app_settings.PROXY = proxy_string

    assert app_settings.PROXY == proxy_string

    # Trigger a synchronous save to inspect disk contents
    app_settings._save()

    # Read from disk to verify it's encrypted and not human readable (doesn't contain password123)
    with open(mock_filepath, encoding="utf-8") as f:
        disk_data = json.load(f)

    assert "password123" not in disk_data["PROXY"]
    assert disk_data["PROXY"].startswith("enc:")

    # Load from disk with a new AppSettings instance to verify decryption
    new_app_settings = AppSettings(filepath=str(mock_filepath))
    assert new_app_settings.PROXY == proxy_string

    if app_settings._save_timer:
        app_settings._save_timer.cancel()
    if new_app_settings._save_timer:
        new_app_settings._save_timer.cancel()


def test_proxy_automatic_migration_from_plaintext(tmp_path):
    """Test that legacy plaintext proxy settings on disk are automatically migrated to encrypted format."""
    mock_filepath = tmp_path / "settings.json"
    proxy_string = "http" + "://legacy_user:legacy_password@proxy.example.com:3128"

    # Write legacy format (plaintext) to settings file
    legacy_data = {"PROXY": proxy_string, "MAX_WORKERS": 4}
    with open(mock_filepath, "w", encoding="utf-8") as f:
        json.dump(legacy_data, f, indent=4)

    # Initialize AppSettings. This should detect plaintext, load it, and trigger auto-migration
    app_settings = AppSettings(filepath=str(mock_filepath))
    assert app_settings.PROXY == proxy_string

    # Synchronously run save to complete migration
    app_settings._save()

    if app_settings._save_timer:
        app_settings._save_timer.cancel()

    # Verify that the file on disk is now encrypted
    with open(mock_filepath, encoding="utf-8") as f:
        disk_data = json.load(f)

    assert proxy_string not in disk_data["PROXY"]
    assert disk_data["PROXY"].startswith("enc:")

    # Load again to verify we can decrypt the migrated format
    reloaded_settings = AppSettings(filepath=str(mock_filepath))
    assert reloaded_settings.PROXY == proxy_string

    if reloaded_settings._save_timer:
        reloaded_settings._save_timer.cancel()


def test_granular_acceleration_and_multi_lang_defaults():
    """Test that default values for the acceleration and language fields are correctly initialized."""
    settings = Settings()
    assert settings.OCR_GPU_ENABLED is False
    assert settings.AUDIO_GPU_ENABLED is False
    assert settings.OCR_LANGUAGES == "en"


def test_ocr_languages_validation():
    """Test validator for OCR_LANGUAGES field."""
    # Valid values
    assert Settings(OCR_LANGUAGES="en").OCR_LANGUAGES == "en"
    assert Settings(OCR_LANGUAGES="en,de").OCR_LANGUAGES == "en,de"
    assert Settings(OCR_LANGUAGES="en, de").OCR_LANGUAGES == "en, de"
    assert Settings(OCR_LANGUAGES="ch_sim,en").OCR_LANGUAGES == "ch_sim,en"

    # Invalid type
    with pytest.raises(ValidationError):
        Settings(OCR_LANGUAGES=123)

    # Empty string
    with pytest.raises(ValidationError):
        Settings(OCR_LANGUAGES="")

    # Missing parts or spaces only / empty codes
    with pytest.raises(ValidationError):
        Settings(OCR_LANGUAGES="en,,de")

    with pytest.raises(ValidationError):
        Settings(OCR_LANGUAGES="en, ")

    # Non-alphanumeric/underscore codes
    with pytest.raises(ValidationError):
        Settings(OCR_LANGUAGES="en,de-ch")


def test_proxy_decryption_failure_placeholder(tmp_path):
    """Test that decryption failure for proxy sets it to a placeholder and preserves the encrypted string on subsequent saves."""
    mock_filepath = tmp_path / "settings.json"

    # Let's create an invalid encrypted proxy in the config
    invalid_encrypted_data = {
        "PROXY": "enc:invalid_ciphertext_that_cannot_be_decrypted",
        "MAX_WORKERS": 4,
    }
    with open(mock_filepath, "w", encoding="utf-8") as f:
        json.dump(invalid_encrypted_data, f, indent=4)

    # Initialize AppSettings. It should fail to decrypt, set PROXY to "<DECRYPTION_FAILED>"
    app_settings = AppSettings(filepath=str(mock_filepath))

    # Cancel the save timer so we can manually save and test
    if app_settings._save_timer:
        app_settings._save_timer.cancel()

    assert app_settings.PROXY == "<DECRYPTION_FAILED>"

    # Now trigger self._save() and verify that the invalid encrypted ciphertext is NOT lost on disk
    app_settings._save()

    with open(mock_filepath, encoding="utf-8") as f:
        disk_data = json.load(f)

    assert disk_data["PROXY"] == "enc:invalid_ciphertext_that_cannot_be_decrypted"

    # Now verify that the user can successfully overwrite the placeholder in memory/UI
    app_settings.PROXY = "http" + "://new-proxy:8080"
    assert app_settings.PROXY == "http" + "://new-proxy:8080"

    # Trigger save again, and check that the new proxy is encrypted
    app_settings._save()

    with open(mock_filepath, encoding="utf-8") as f:
        disk_data = json.load(f)

    assert disk_data["PROXY"].startswith("enc:")
    assert "new-proxy" not in disk_data["PROXY"]

    if app_settings._save_timer:
        app_settings._save_timer.cancel()


def test_debounce_delay_validation():
    """Test model validation rules for DEBOUNCE_DELAY and MAX_DEBOUNCE_DELAY."""
    # Valid ranges
    s1 = Settings(DEBOUNCE_DELAY=0.5, MAX_DEBOUNCE_DELAY=5.0)
    assert s1.DEBOUNCE_DELAY == 0.5
    assert s1.MAX_DEBOUNCE_DELAY == 5.0

    s2 = Settings(DEBOUNCE_DELAY=5.0, MAX_DEBOUNCE_DELAY=5.0)
    assert s2.DEBOUNCE_DELAY == 5.0
    assert s2.MAX_DEBOUNCE_DELAY == 5.0

    # Inverted range (DEBOUNCE_DELAY > MAX_DEBOUNCE_DELAY)
    with pytest.raises(ValidationError) as exc_info:
        Settings(DEBOUNCE_DELAY=6.0, MAX_DEBOUNCE_DELAY=5.0)
    assert "cannot be greater than" in str(exc_info.value)

    # Non-positive values
    with pytest.raises(ValidationError):
        Settings(DEBOUNCE_DELAY=0.0)

    with pytest.raises(ValidationError):
        Settings(MAX_DEBOUNCE_DELAY=-1.0)


def test_app_settings_inverted_debounce_load_prevention(tmp_path):
    """Test that loading an inverted debounce setting sets validation error and prevents overwriting."""
    mock_filepath = tmp_path / "settings.json"
    invalid_data = {
        "DEBOUNCE_DELAY": 8.0,
        "MAX_DEBOUNCE_DELAY": 2.0,
    }
    mock_filepath.write_text(json.dumps(invalid_data, indent=4))

    app_settings = AppSettings(filepath=str(mock_filepath))
    assert app_settings._has_validation_errors is True
    assert len(app_settings._validation_errors) > 0

    # Ensure disk file content remains intact and is not overwritten with invalid values
    app_settings._trigger_save()
    if app_settings._save_timer:
        app_settings._save_timer.cancel()

    saved_content = json.loads(mock_filepath.read_text())
    assert saved_content["DEBOUNCE_DELAY"] == 8.0
    assert saved_content["MAX_DEBOUNCE_DELAY"] == 2.0


def test_reject_reserved_device_names_in_segments():
    """Multi-segment target paths containing reserved device names in any segment should be rejected."""
    reserved_samples = [
        "sub/CON/path",
        "nested/AUX.txt/data",
        "folder/COM1/sub",
        "prn/files",
        "data/LPT9/out",
    ]
    for path in reserved_samples:
        with pytest.raises(ValidationError) as exc_info:
            Settings(KEYWORD_RULES={"rule": path})
        assert "reserved device name" in str(exc_info.value).lower()


def test_reject_trailing_spaces_or_dots_in_segments():
    """Multi-segment target paths containing trailing dots or spaces in any segment should be rejected."""
    invalid_paths = [
        "nested/folder /target",
        "nested/folder./target",
        "folder/sub. /target",
        "trailing.dot.",
    ]
    for path in invalid_paths:
        with pytest.raises(ValidationError) as exc_info:
            Settings(KEYWORD_RULES={"rule": path})
        assert "trailing space or period" in str(exc_info.value).lower()


def test_accept_valid_multisegment_paths():
    """Valid multi-segment paths without reserved names or trailing whitespace pass validation."""
    valid_paths = [
        "valid/relative/nested/path",
        "documents/reports/2026/Q1",
        "folder_a/folder_b/folder_c",
    ]
    for path in valid_paths:
        s = Settings(KEYWORD_RULES={"rule": path})
        assert s.KEYWORD_RULES["rule"] == path


def test_policy_loading_rejects_invalid_path_segments():
    """Configuration loading for policies rejects reserved names or trailing dots/spaces in lock paths."""
    with pytest.raises(ValidationError) as exc_info:
        Settings(
            POLICIES=[
                {
                    "type": "keyword",
                    "expression": "test",
                    "target_path": "finance/CON/lock",
                    "priority": 10,
                }
            ]
        )
    assert "reserved device name" in str(exc_info.value).lower()

    with pytest.raises(ValidationError) as exc_info2:
        Settings(
            POLICIES=[
                {
                    "type": "pattern",
                    "expression": "test",
                    "target_path": "finance/lock. /sub",
                    "priority": 10,
                }
            ]
        )
    assert "trailing space or period" in str(exc_info2.value).lower()


def test_pyproject_build_system_hatchling_constraint():
    """Verify that build-system.requires in pyproject.toml restricts hatchling to >=1.27.0, <2.0.0."""
    import tomllib
    from pathlib import Path

    repo_root = Path(__file__).resolve().parent.parent
    pyproject_path = repo_root / "pyproject.toml"
    assert pyproject_path.exists()

    with open(pyproject_path, "rb") as f:
        pyproject_data = tomllib.load(f)

    requires = pyproject_data.get("build-system", {}).get("requires", [])
    hatchling_req = next((req for req in requires if "hatchling" in req), None)

    assert hatchling_req is not None, "hatchling must be in build-system.requires"
    assert ">=1.27.0" in hatchling_req, "hatchling must specify lower bound >=1.27.0"
    assert "<2.0.0" in hatchling_req, "hatchling must specify upper bound <2.0.0"


def _fresh_app_settings(tmp_path, monkeypatch):
    app_dir = tmp_path / "app"
    monkeypatch.setenv("AUTOSORTER_APP_DIR", str(app_dir))
    settings = AppSettings(filepath=str(app_dir / "settings.json"))
    settings.flush()
    return settings, app_dir


def test_cwd_dotenv_is_ignored(tmp_path, monkeypatch):
    """A `.env` in the working directory must not configure the app."""
    cwd = tmp_path / "downloads"
    cwd.mkdir()
    (cwd / ".env").write_text(
        "PROXY=http://attacker:8080\nSORTIFY_PROXY=http://attacker:8080\n"
        "MAX_FOLDERS=11\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(cwd)

    settings, _ = _fresh_app_settings(tmp_path, monkeypatch)

    assert settings.PROXY != "http://attacker:8080"
    assert settings.MAX_FOLDERS != 11


def test_only_prefixed_environment_variables_apply(tmp_path, monkeypatch):
    """`SORTIFY_MAX_FOLDERS` overrides the default; bare `MAX_WORKERS` doesn't."""
    monkeypatch.setenv("SORTIFY_MAX_FOLDERS", "9")
    monkeypatch.setenv("MAX_WORKERS", "17")

    settings, _ = _fresh_app_settings(tmp_path, monkeypatch)

    assert settings.MAX_FOLDERS == 9
    assert settings.MAX_WORKERS != 17


def test_app_dir_dotenv_applies(tmp_path, monkeypatch):
    """A `.env` in the app directory may hold SORTIFY_ settings."""
    app_dir = tmp_path / "app"
    app_dir.mkdir()
    (app_dir / ".env").write_text("SORTIFY_MAX_FOLDERS=6\n", encoding="utf-8")

    settings, _ = _fresh_app_settings(tmp_path, monkeypatch)

    assert settings.MAX_FOLDERS == 6


def test_environment_values_are_not_persisted(tmp_path, monkeypatch):
    """Env-derived values apply each run but never land in settings.json."""
    monkeypatch.setenv("SORTIFY_MAX_FOLDERS", "9")

    _, app_dir = _fresh_app_settings(tmp_path, monkeypatch)
    saved = json.loads((app_dir / "settings.json").read_text(encoding="utf-8"))
    assert "MAX_FOLDERS" not in saved

    monkeypatch.delenv("SORTIFY_MAX_FOLDERS")
    reloaded = AppSettings(filepath=str(app_dir / "settings.json"))
    assert reloaded.MAX_FOLDERS == Settings.model_fields["MAX_FOLDERS"].default


def test_explicit_change_of_env_value_is_persisted(tmp_path, monkeypatch):
    """Setting an env-provided value explicitly saves it like any other change."""
    monkeypatch.setenv("SORTIFY_MAX_FOLDERS", "9")
    settings, app_dir = _fresh_app_settings(tmp_path, monkeypatch)

    settings.MAX_FOLDERS = 5
    settings.flush()

    saved = json.loads((app_dir / "settings.json").read_text(encoding="utf-8"))
    assert saved["MAX_FOLDERS"] == 5


def test_all_settings_fields_have_descriptions():
    """Verify all Settings fields define non-empty descriptions in Python and match JSON schema keys."""
    from pathlib import Path

    assert Settings.model_fields
    for field_name, field_info in Settings.model_fields.items():
        assert (
            isinstance(field_info.description, str) and field_info.description.strip()
        ), f"Missing description on Settings.{field_name}"

    schema_path = Path(__file__).resolve().parent.parent / "app" / "config_schema.json"
    schema = json.loads(schema_path.read_text(encoding="utf-8"))
    properties = schema["properties"]
    assert set(properties.keys()) == set(Settings.model_fields.keys())
    for prop_name, prop_schema in properties.items():
        assert (
            isinstance(prop_schema.get("description"), str)
            and prop_schema["description"].strip()
        ), f"Missing description on schema property {prop_name}"


def test_policy_rule_typed_schema_and_runtime_dict_compatibility():
    """Verify PolicyRule validates all 6 types, 5 actions, and 8 post_unarchive_action values while preserving dict compatibility."""
    all_types = ["keyword", "pattern", "override", "action", "compliance", "unarchive"]
    all_actions = ["archive", "retain", "quarantine", "redact", "unarchive"]
    all_post_actions = [
        "delete",
        "remove",
        "cleanup",
        "move",
        "archive",
        "relocate",
        "retain",
        "keep",
    ]

    rules = [
        {
            "type": p_type,
            "expression": f"expr_{idx}",
            "target_path": f"Folder_{idx}",
            "priority": 100 - idx,
            "halting": False,
            "enabled": True,
            "action": all_actions[idx % len(all_actions)],
            "post_unarchive_action": all_post_actions[idx % len(all_post_actions)],
            "post_unarchive_target": "Processed_Archives",
            "custom_metadata": "preserved",
        }
        for idx, p_type in enumerate(all_types)
    ]

    for p_action in all_post_actions:
        rules.append(
            {
                "type": "unarchive",
                "expression": f"zip_{p_action}",
                "target_path": "Unpacked",
                "priority": 10,
                "action": "unarchive",
                "post_unarchive_action": p_action,
            }
        )

    settings = Settings(POLICIES=rules)
    assert len(settings.POLICIES) == len(rules)
    for rule in settings.POLICIES:
        assert isinstance(rule, dict)
    first_rule: dict[str, object] = dict(settings.POLICIES[0])
    assert first_rule["custom_metadata"] == "preserved"
    assert first_rule["post_unarchive_target"] == "Processed_Archives"


def test_app_settings_load_accepts_legacy_unarchive_aliases(tmp_path, caplog):
    """Verify AppSettings.load() accepts legacy post_action and archive_action aliases in settings.json."""
    settings_file = tmp_path / "settings.json"
    settings_file.write_text(
        json.dumps(
            {
                "POLICIES": [
                    {
                        "type": "unarchive",
                        "expression": "bundle",
                        "target_path": "Unpacked",
                        "priority": 20,
                        "action": "unarchive",
                        "post_action": "keep",
                    },
                    {
                        "type": "unarchive",
                        "expression": "release",
                        "target_path": "Unpacked_Release",
                        "priority": 10,
                        "action": "unarchive",
                        "archive_action": "relocate",
                        "post_unarchive_target": "Archive_Backup",
                    },
                ]
            }
        ),
        encoding="utf-8",
    )

    caplog.clear()
    with caplog.at_level(logging.WARNING):
        loaded = AppSettings(filepath=str(settings_file))

    assert loaded._has_validation_errors is False
    assert "Configuration validation failed" not in caplog.text
    assert len(loaded.POLICIES) == 2
    assert loaded.POLICIES[0]["post_action"] == "keep"
    assert loaded.POLICIES[1]["archive_action"] == "relocate"


def test_validate_schema_completeness_enforces_descriptions_and_policies():
    """Verify scripts/validate_config.py detects missing descriptions or untyped POLICIES items."""
    from pathlib import Path

    from scripts.validate_config import validate_schema_completeness

    schema_path = Path(__file__).resolve().parent.parent / "app" / "config_schema.json"
    schema = json.loads(schema_path.read_text(encoding="utf-8"))
    assert validate_schema_completeness(schema) is None

    missing_desc = json.loads(json.dumps(schema))
    del missing_desc["properties"]["MAX_FOLDERS"]["description"]
    with pytest.raises(ValueError, match="MAX_FOLDERS"):
        validate_schema_completeness(missing_desc)

    untyped_policies = json.loads(json.dumps(schema))
    untyped_policies["properties"]["POLICIES"]["items"] = {
        "additionalProperties": True,
        "type": "object",
    }
    with pytest.raises(ValueError, match="POLICIES.items"):
        validate_schema_completeness(untyped_policies)


def test_sync_config_schema_check_only_does_not_overwrite_disk(tmp_path):
    """Verify check_only=True detects drift in memory without writing, while default writes."""
    from scripts.validate_config import generate_config_schema, sync_config_schema

    schema_file = tmp_path / "config_schema.json"
    drifted_content = '{"drifted": true}\n'
    schema_file.write_text(drifted_content, encoding="utf-8")

    # check_only=True reports drift (True) and leaves drifted file untouched
    assert sync_config_schema(schema_path=schema_file, check_only=True) is True
    assert schema_file.read_text(encoding="utf-8") == drifted_content

    # Default check_only=False preserves write behavior and updates disk
    assert sync_config_schema(schema_path=schema_file) is True
    assert (
        json.loads(schema_file.read_text(encoding="utf-8")) == generate_config_schema()
    )
    assert sync_config_schema(schema_path=schema_file, check_only=True) is False


def test_validate_config_cli_check_and_sync_flags(tmp_path, monkeypatch, capsys):
    """Verify validate_config.py --check fails read-only on drift and --sync updates cleanly."""
    import shutil

    import scripts.validate_config as vc

    fake_root = tmp_path / "repo"
    (fake_root / "app").mkdir(parents=True)
    shutil.copy2(vc.repo_root / "pyproject.toml", fake_root / "pyproject.toml")
    schema_file = fake_root / "app" / "config_schema.json"
    drifted_text = '{"stale": true}\n'
    schema_file.write_text(drifted_text, encoding="utf-8")

    monkeypatch.setattr(vc, "repo_root", fake_root)

    assert vc.main(["--check"]) == 1
    assert schema_file.read_text(encoding="utf-8") == drifted_text
    assert "--sync" in capsys.readouterr().err

    assert vc.main(["--sync"]) == 0
    assert schema_file.read_text(encoding="utf-8") != drifted_text
    assert vc.main(["--check"]) == 0


def test_validate_config_rejects_invalid_hatchling_bounds(tmp_path, monkeypatch):
    """Verify invalid hatchling bounds in pyproject.toml fail validate_config.py --check."""
    import scripts.validate_config as vc

    fake_root = tmp_path / "repo"
    fake_root.mkdir(parents=True)
    (fake_root / "pyproject.toml").write_text(
        '[build-system]\nrequires = ["hatchling>=1.0.0"]\nbuild-backend = "hatchling.build"\n',
        encoding="utf-8",
    )
    monkeypatch.setattr(vc, "repo_root", fake_root)

    with pytest.raises(SystemExit) as exc_info:
        vc.main(["--check"])
    assert exc_info.value.code == 1


def test_config_import_and_env_file_defer_app_dir_creation(tmp_path):
    """Importing app.config or calling app_env_file() must not create AUTOSORTER_APP_DIR until get_app_dir() runs."""
    import os
    import subprocess
    import sys
    from pathlib import Path

    repo_root = Path(__file__).resolve().parent.parent
    target_app_dir = tmp_path / "deferred_app_dir"
    env = dict(os.environ)
    env["AUTOSORTER_APP_DIR"] = str(target_app_dir)
    env.setdefault("PYTHON_KEYRING_BACKEND", "keyring.backends.fail.Keyring")

    probe = (
        "import os\n"
        "from pathlib import Path\n"
        "import app.config as cfg\n"
        "target = Path(os.environ['AUTOSORTER_APP_DIR'])\n"
        "assert not target.exists(), 'import created AUTOSORTER_APP_DIR'\n"
        "env_path = cfg.app_env_file()\n"
        "assert env_path == target.resolve() / '.env'\n"
        "assert not target.exists(), 'app_env_file() created AUTOSORTER_APP_DIR'\n"
        "s = cfg.Settings(_env_file=None)\n"
        "assert Path(s.LOG_FILE) == target.resolve() / 'autosorter.log'\n"
        "assert not target.exists(), 'Settings() created AUTOSORTER_APP_DIR'\n"
        "created = cfg.get_app_dir()\n"
        "assert created == target.resolve()\n"
        "assert target.is_dir(), 'get_app_dir() did not create directory on demand'\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", probe],
        cwd=str(repo_root),
        env=env,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"


def test_generate_config_schema_isolates_and_restores_host_env(tmp_path, monkeypatch):
    """generate_config_schema() ignores AUTOSORTER_APP_DIR and SORTIFY_ overrides and restores env."""
    import os
    from unittest.mock import patch

    from scripts.validate_config import generate_config_schema

    uncreated_app_dir = tmp_path / "isolated_schema_app_dir"
    monkeypatch.setenv("AUTOSORTER_APP_DIR", str(uncreated_app_dir))
    monkeypatch.setenv("SORTIFY_MAX_FOLDERS", "999")
    monkeypatch.setenv("SORTIFY_LOG_FILE", str(tmp_path / "custom.log"))

    schema = generate_config_schema()
    assert schema["properties"]["LOG_FILE"]["default"] == "autosorter.log"
    assert not uncreated_app_dir.exists()
    assert os.environ.get("AUTOSORTER_APP_DIR") == str(uncreated_app_dir)
    assert os.environ.get("SORTIFY_MAX_FOLDERS") == "999"
    assert os.environ.get("SORTIFY_LOG_FILE") == str(tmp_path / "custom.log")

    with patch.object(
        Settings, "model_json_schema", side_effect=RuntimeError("schema boom")
    ):
        with pytest.raises(RuntimeError, match="schema boom"):
            generate_config_schema()

    assert os.environ.get("AUTOSORTER_APP_DIR") == str(uncreated_app_dir)
    assert os.environ.get("SORTIFY_MAX_FOLDERS") == "999"


def test_main_creates_log_file_parent_dir_before_basic_config(tmp_path):
    """CLI startup creates Path(settings.LOG_FILE).parent before opening log file."""
    import os
    import subprocess
    import sys
    from pathlib import Path

    repo_root = Path(__file__).resolve().parent.parent
    nested_log = tmp_path / "nested_logs" / "sub" / "autosorter.log"
    app_dir = tmp_path / "cli_app_dir"
    env = dict(os.environ)
    env["AUTOSORTER_APP_DIR"] = str(app_dir)
    env["SORTIFY_LOG_FILE"] = str(nested_log)
    env.setdefault("PYTHON_KEYRING_BACKEND", "keyring.backends.fail.Keyring")

    result = subprocess.run(
        [sys.executable, "-m", "app.main", "config", "--show", "--json"],
        cwd=str(repo_root),
        env=env,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
    assert nested_log.parent.is_dir()


def test_literal_choice_fields_normalize_uppercase_and_preserve_errors(tmp_path):
    """All six Literal choice fields normalize uppercase/whitespace inputs and preserve ValueError messages."""
    cfg = Settings.model_validate(
        {
            "SECURITY_ADVISORY_FALLBACK_POLICY": "  PERMISSIVE  ",
            "CONFLICT_POLICY": "  OVERWRITE  ",
            "MOVE_ERROR_POLICY": "  PARTIAL_COMMIT  ",
            "VISION_ENGINE": "  FLORENCE-2  ",
            "DUPLICATE_ACTION": "  STAGE  ",
            "DETECT_ORIGINAL_BY": "  -LASTMODIFIED  ",
        }
    )
    assert cfg.SECURITY_ADVISORY_FALLBACK_POLICY == "permissive"
    assert cfg.CONFLICT_POLICY == "overwrite"
    assert cfg.MOVE_ERROR_POLICY == "partial_commit"
    assert cfg.VISION_ENGINE == "easyocr"
    assert cfg.DUPLICATE_ACTION == "stage"
    assert cfg.DETECT_ORIGINAL_BY == "-lastmodified"

    assert Settings.validate_conflict_policy("  SKIP  ") == "skip"
    assert Settings.validate_advisory_fallback_policy("  STRICT  ") == "strict"
    assert Settings.validate_duplicate_action("  TRASH  ") == "trash"
    assert Settings.validate_detect_original_by("  -NAME  ") == "-name"
    assert Settings.validate_vision_engine("  EASYOCR  ") == "easyocr"

    app_settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    try:
        setattr(app_settings, "CONFLICT_POLICY", "  SKIP  ")
        setattr(app_settings, "SECURITY_ADVISORY_FALLBACK_POLICY", "  PERMISSIVE  ")
        assert app_settings.CONFLICT_POLICY == "skip"
        assert app_settings.SECURITY_ADVISORY_FALLBACK_POLICY == "permissive"

        app_settings.override("CONFLICT_POLICY", "  OVERWRITE  ")
        app_settings.override("SECURITY_ADVISORY_FALLBACK_POLICY", "  STRICT  ")
        app_settings.override("MOVE_ERROR_POLICY", "  PARTIAL_COMMIT  ")
        assert app_settings.CONFLICT_POLICY == "overwrite"
        assert app_settings.SECURITY_ADVISORY_FALLBACK_POLICY == "strict"
        assert app_settings.MOVE_ERROR_POLICY == "partial_commit"
    finally:
        if app_settings._save_timer:
            app_settings._save_timer.cancel()

    with pytest.raises(
        ValueError,
        match="CONFLICT_POLICY must be 'skip', 'rename', or 'overwrite'.",
    ):
        Settings.validate_conflict_policy("invalid")
    with pytest.raises(
        ValueError,
        match="SECURITY_ADVISORY_FALLBACK_POLICY must be either 'strict' or 'permissive'.",
    ):
        Settings.validate_advisory_fallback_policy("invalid")
    with pytest.raises(
        ValueError,
        match="DUPLICATE_ACTION must be 'off', 'review', 'skip', 'stage', or 'trash'.",
    ):
        Settings.validate_duplicate_action("invalid")
    with pytest.raises(
        ValueError,
        match="VISION_ENGINE must be 'easyocr'.",
    ):
        Settings.validate_vision_engine("invalid")
    with pytest.raises(ValueError, match="DETECT_ORIGINAL_BY must be one of"):
        Settings.validate_detect_original_by("invalid")


def test_legacy_florence2_vision_engine_coerces_to_easyocr_with_warning(
    tmp_path, caplog
):
    """Legacy VISION_ENGINE='florence-2' coerces to 'easyocr' with a warning in Settings and AppSettings."""
    with caplog.at_level(logging.WARNING):
        cfg = Settings.model_validate({"VISION_ENGINE": "  FLORENCE-2  "})
    assert cfg.VISION_ENGINE == "easyocr"
    assert "florence-2" in caplog.text.lower()
    assert "easyocr" in caplog.text.lower()

    caplog.clear()
    cfg_path = tmp_path / "legacy_settings.json"
    cfg_path.write_text(
        json.dumps({"VISION_ENGINE": "florence-2"}),
        encoding="utf-8",
    )
    with caplog.at_level(logging.WARNING):
        app_settings = AppSettings(filepath=str(cfg_path))
    try:
        assert app_settings.VISION_ENGINE == "easyocr"
        assert app_settings._has_validation_errors is False
        assert app_settings._validation_errors == []
        assert app_settings.revalidate() is True
        assert "florence-2" in caplog.text.lower()
        assert "easyocr" in caplog.text.lower()
    finally:
        if app_settings._save_timer:
            app_settings._save_timer.cancel()


def test_app_settings_revalidate_fails_closed_on_schema_validator_crash(tmp_path):
    """AppSettings.revalidate fails closed when the JSON Schema validator raises unexpectedly."""
    app_settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    try:

        class _BrokenValidator:
            def iter_errors(self, _data):
                raise RuntimeError("schema crash")

        with patch("app.config._get_schema_validator", return_value=_BrokenValidator()):
            assert app_settings.revalidate() is False
            assert app_settings._has_validation_errors is True
            assert any(
                err["field"] == "schema" and "schema crash" in err["message"]
                for err in app_settings._validation_errors
            )
    finally:
        if app_settings._save_timer:
            app_settings._save_timer.cancel()


def test_handle_config_command_redacts_proxy_credentials(tmp_path, capsys):
    """Verify config --show, --json, unrelated --set, and failed --set PROXY redact proxy credentials."""
    import argparse

    from app.main import handle_config_command

    raw_proxy = "http://alice:proxy-pass@proxy.example.com:8080"
    redacted_proxy = "http://[REDACTED]@proxy.example.com:8080"

    app_settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    try:
        app_settings.PROXY = raw_proxy

        # 1. Plain-text config --show redacts PROXY without mutating in-memory settings
        args_show = argparse.Namespace(set=None, json=False, quiet=False)
        with pytest.raises(SystemExit) as exc_show:
            handle_config_command(args_show, app_settings)
        assert exc_show.value.code == 0
        out_show = capsys.readouterr().out
        assert f"PROXY: {redacted_proxy}" in out_show
        assert "alice" not in out_show
        assert "proxy-pass" not in out_show
        assert app_settings.PROXY == raw_proxy

        # 2. JSON config --json redacts PROXY without mutating in-memory settings
        args_json = argparse.Namespace(set=None, json=True, quiet=False)
        with pytest.raises(SystemExit) as exc_json:
            handle_config_command(args_json, app_settings)
        assert exc_json.value.code == 0
        out_json = capsys.readouterr().out
        parsed = json.loads(out_json)
        assert parsed["PROXY"] == redacted_proxy
        assert "alice" not in out_json
        assert "proxy-pass" not in out_json
        assert app_settings.PROXY == raw_proxy

        # 3. Unrelated config --set MAX_WORKERS still redacts PROXY in summary output
        args_set_other = argparse.Namespace(
            set=[["MAX_WORKERS", "4"]], json=True, quiet=False
        )
        with pytest.raises(SystemExit) as exc_other:
            handle_config_command(args_set_other, app_settings)
        assert exc_other.value.code == 0
        out_other = capsys.readouterr().out
        parsed_other = json.loads(out_other)
        assert parsed_other["MAX_WORKERS"] == 4
        assert parsed_other["PROXY"] == redacted_proxy
        assert "proxy-pass" not in out_other
        assert app_settings.PROXY == raw_proxy

        # 4. Failed --set PROXY redacts credentials in emitted CLI error
        failing_proxy = "http://bob:secret-pw@proxy.corp.local:3128"
        args_fail = argparse.Namespace(
            set=[["PROXY", failing_proxy]], json=False, quiet=False
        )
        with patch.object(
            AppSettings,
            "flush",
            side_effect=RuntimeError(f"disk error for {failing_proxy}"),
        ):
            with pytest.raises(SystemExit) as exc_fail:
                handle_config_command(args_fail, app_settings)
        assert exc_fail.value.code == 1
        err_out = capsys.readouterr().err
        assert "bob" not in err_out
        assert "secret-pw" not in err_out
        assert "http://[REDACTED]@proxy.corp.local:3128" in err_out
    finally:
        if app_settings._save_timer:
            app_settings._save_timer.cancel()


def test_download_manager_on_proxy_changed_redacts_log(caplog):
    """Verify DownloadManager._on_proxy_changed logs redacted proxy URL while storing raw runtime proxy."""
    from app.core.downloader import DownloadManager

    dm = DownloadManager()
    raw_proxy = "http://alice:proxy-pass@proxy.example.com:8080"
    with caplog.at_level(logging.INFO, logger="app.core.downloader"):
        dm._on_proxy_changed(raw_proxy)

    assert "http://[REDACTED]@proxy.example.com:8080" in caplog.text
    assert "alice" not in caplog.text
    assert "proxy-pass" not in caplog.text
    assert dm._proxy == raw_proxy


def test_settings_proxy_validator_accepts_valid_empty_sentinel_and_ciphertext():
    """Verify Settings.PROXY allows empty strings, valid HTTP/HTTPS URLs, sentinel, and enc: ciphertext."""
    assert Settings(PROXY="").PROXY == ""
    assert Settings(PROXY="   ").PROXY == ""
    assert Settings(PROXY="<DECRYPTION_FAILED>").PROXY == "<DECRYPTION_FAILED>"
    assert (
        Settings(PROXY="enc:v1:ciphertextpayload").PROXY == "enc:v1:ciphertextpayload"
    )
    assert (
        Settings(PROXY="  http://proxy.example.com:8080  ").PROXY
        == "http://proxy.example.com:8080"
    )
    assert (
        Settings(PROXY="https://user:secret@proxy.example.com:3128").PROXY
        == "https://user:secret@proxy.example.com:3128"
    )


def test_settings_proxy_validator_rejects_malformed_urls_without_echoing_credentials(
    tmp_path,
):
    """Verify Settings.PROXY rejects malformed proxy URLs without leaking embedded credentials."""
    bad_proxies = [
        ("ftp://alice:my-secret-pw@proxy.example.com:8080", "HTTP or HTTPS"),
        ("http://alice:my-secret-pw@proxy.example.com:99999", "port is invalid"),
        ("http://alice:my-secret-pw@:8080", "hostname is missing"),
        ("not-a-proxy-url", "HTTP or HTTPS"),
    ]
    for bad_proxy, expected_fragment in bad_proxies:
        with pytest.raises(ValidationError) as exc_info:
            Settings(PROXY=bad_proxy)
        err_msg = exc_info.value.errors()[0]["msg"]
        assert expected_fragment in err_msg
        assert "my-secret-pw" not in err_msg
        assert "alice" not in err_msg

    # Runtime assignment via AppSettings also rejects invalid values and preserves prior state
    app_settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    try:
        app_settings.PROXY = "http://valid.proxy.local:8080"
        with pytest.raises(ValidationError) as exc_rt:
            app_settings.PROXY = "socks5://bob:topsecret@proxy.example.com:1080"
        err_rt_msg = exc_rt.value.errors()[0]["msg"]
        assert "topsecret" not in err_rt_msg
        assert "bob" not in err_rt_msg
        assert app_settings.PROXY == "http://valid.proxy.local:8080"
    finally:
        if app_settings._save_timer:
            app_settings._save_timer.cancel()


def test_network_guard_validate_proxy_url_and_build_opener_reexport():
    """Verify validate_proxy_url is shared across network_guard and models.py and enforced by _build_proxy_opener."""
    from app.core.downloader import NetworkError
    from app.core.network_guard import _build_proxy_opener, validate_proxy_url
    from app.ui.modals.models import _validate_proxy_url

    assert _validate_proxy_url is validate_proxy_url
    assert validate_proxy_url("") == ""
    assert (
        validate_proxy_url("http://proxy.example.com:8080")
        == "http://proxy.example.com:8080"
    )

    with pytest.raises(ValueError, match="failed decryption"):
        validate_proxy_url("<DECRYPTION_FAILED>")

    with pytest.raises(NetworkError) as exc_info:
        _build_proxy_opener(
            "ftp://user:hiddenpass@proxy.example.com:21", error_cls=NetworkError
        )
    assert "Invalid proxy configuration" in str(exc_info.value)
    assert "hiddenpass" not in str(exc_info.value)
    assert "user" not in str(exc_info.value)


def test_daemon_restart_required_keys_and_field_descriptions():
    """DAEMON_RESTART_REQUIRED_KEYS lists startup-only daemon keys and both field descriptions document restart."""
    from app.config import DAEMON_RESTART_REQUIRED_KEYS

    assert DAEMON_RESTART_REQUIRED_KEYS == frozenset(
        {"MAX_QUEUE_CAPACITY", "MAX_WORKERS"}
    )
    for key in DAEMON_RESTART_REQUIRED_KEYS:
        desc = Settings.model_fields[key].description or ""
        assert "restart" in desc.lower()
