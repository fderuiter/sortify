"""Tests for Key Audit Ledger in sidecar SQLite database."""

import time
from unittest.mock import patch

import pytest

from smart_autosorter.core.crypto import CryptoManager, SessionCrypto
from smart_autosorter.core.db_conn import get_db_connection
from smart_autosorter.core.ledger import KeyAuditLedger, sanitize_audit_metadata
from smart_autosorter.core.text_utils import contains_secrets
from tests.synthetic_secrets import make_symbol_password


def test_key_audit_ledger_schema(tmp_path):
    """Verify that key_audit_ledger table is initialized with required schema columns and indices."""
    ledger_path = str(tmp_path / "transaction_ledger.db")

    # Initialize ledger DB
    KeyAuditLedger(ledger_path)

    conn = get_db_connection(ledger_path)
    cursor = conn.cursor()
    cursor.execute("PRAGMA table_info(key_audit_ledger)")
    columns = {row[1]: row[2] for row in cursor.fetchall()}

    expected_columns = {
        "event_id": "TEXT",
        "event_type": "TEXT",
        "db_path_hash": "TEXT",
        "session_id": "TEXT",
        "status": "TEXT",
        "created_at": "REAL",
        "metadata_json": "TEXT",
    }

    for col_name, col_type in expected_columns.items():
        assert col_name in columns, f"Missing column {col_name} in key_audit_ledger"
        assert columns[col_name].upper() == col_type, f"Column {col_name} type mismatch"

    cursor.execute("SELECT name FROM sqlite_master WHERE type='index'")
    indices = {row[0] for row in cursor.fetchall()}

    assert "idx_key_audit_session" in indices
    assert "idx_key_audit_event_type" in indices
    assert "idx_key_audit_db_hash" in indices
    assert "idx_key_audit_created_at" in indices


def test_rotate_database_key_audit_recording(tmp_path):
    """Verify that CryptoManager.rotate_database_key records a KEY_ROTATION audit entry."""
    db_path = tmp_path / "app_data.db"
    key_path = tmp_path / "secret.key"
    ledger_path = str(tmp_path / "transaction_ledger.db")

    # Create dummy database
    conn = get_db_connection(str(db_path))
    with conn:
        conn.execute("CREATE TABLE test (id INT)")

    # Initialize session crypto
    session_crypto = SessionCrypto(key_path, db_path)
    session_crypto.get_cipher()

    with patch(
        "smart_autosorter.core.ledger.get_default_ledger_path", return_value=ledger_path
    ):
        new_key = CryptoManager.rotate_database_key(
            db_path,
            key_path,
            session_id="session_rot_101",
            actor="admin_user",
            caller_metadata={"policy": "compliance_q3"},
        )
        assert new_key is not None

        ledger = KeyAuditLedger(ledger_path)
        events = ledger.get_key_audit_events(session_id="session_rot_101")

        assert len(events) >= 1
        event = events[0]
        assert event["event_type"] == "KEY_ROTATION"
        assert event["status"] == "SUCCESS"
        assert event["db_path_hash"] == CryptoManager.derive_db_hash(db_path)
        assert event["session_id"] == "session_rot_101"
        assert event["metadata"]["actor"] == "admin_user"
        assert event["metadata"]["policy"] == "compliance_q3"


def test_key_rotation_failure_audit_recording(tmp_path):
    """Verify that key rotation failures write a KEY_ROTATION entry with FAILED status."""
    db_path = tmp_path / "protected_db.db"
    key_path = tmp_path / "secret.key"
    ledger_path = str(tmp_path / "transaction_ledger.db")

    crypto = SessionCrypto(key_path, db_path)
    crypto.get_cipher()

    with patch(
        "smart_autosorter.core.ledger.get_default_ledger_path", return_value=ledger_path
    ):
        with patch(
            "cryptography.fernet.Fernet.generate_key",
            side_effect=ValueError("Crypto entropy exhaustion"),
        ):
            with pytest.raises(ValueError, match="Crypto entropy exhaustion"):
                crypto.rotate_key(
                    session_id="failed_rot_session",
                    actor="automated_agent",
                    caller_metadata={"trigger": "schedule"},
                )

        ledger = KeyAuditLedger(ledger_path)
        events = ledger.get_key_audit_events(session_id="failed_rot_session")

        assert len(events) == 1
        event = events[0]
        assert event["event_type"] == "KEY_ROTATION"
        assert event["status"] == "FAILED"
        assert "Crypto entropy exhaustion" in event["metadata"]["error"]


def test_get_raw_key_export_audit_recording(tmp_path):
    """Verify executing SessionCrypto.get_raw_key emits a KEY_EXPORT audit entry."""
    db_path = tmp_path / "backup_target.db"
    key_path = tmp_path / "secret.key"
    ledger_path = str(tmp_path / "transaction_ledger.db")

    crypto = SessionCrypto(key_path, db_path)
    crypto.get_cipher()

    with patch(
        "smart_autosorter.core.ledger.get_default_ledger_path", return_value=ledger_path
    ):
        raw_key = crypto.get_raw_key(
            session_id="export_session_202",
            actor="backup_service",
            caller_context={"reason": "offline_disaster_recovery"},
        )
        assert raw_key is not None

        ledger = KeyAuditLedger(ledger_path)
        events = ledger.get_key_audit_events(session_id="export_session_202")

        assert len(events) >= 1
        export_event = events[0]
        assert export_event["event_type"] == "KEY_EXPORT"
        assert export_event["status"] == "SUCCESS"
        assert export_event["db_path_hash"] == CryptoManager.derive_db_hash(db_path)
        assert export_event["metadata"]["actor"] == "backup_service"
        assert export_event["metadata"]["reason"] == "offline_disaster_recovery"


def test_audit_records_contain_no_plain_text_keys_or_secrets(tmp_path):
    """Verify automated sanitization ensures no plain-text cryptographic keys appear in ledger DB files."""
    db_path = tmp_path / "sensitive_db.db"
    key_path = tmp_path / "secret.key"
    ledger_path = str(tmp_path / "transaction_ledger.db")

    crypto = SessionCrypto(key_path, db_path)
    raw_key = crypto.get_raw_key()

    sensitive_caller_metadata = {
        "raw_key": raw_key,
        "fernet_key": "gAAAAABk1234567890abcdefsecretkeybytes==",
        "password": make_symbol_password("SuperSecret", "Passphrase123!"),
        "auth_token": "ghp_123456789012345678901234567890123456",
        "safe_note": "Regular non-sensitive operational note",
    }

    with patch(
        "smart_autosorter.core.ledger.get_default_ledger_path", return_value=ledger_path
    ):
        crypto.rotate_key(
            session_id="sanitization_session",
            actor="admin",
            caller_metadata=sensitive_caller_metadata,
        )

        ledger = KeyAuditLedger(ledger_path)
        events = ledger.get_key_audit_events(session_id="sanitization_session")
        assert len(events) == 1
        meta = events[0]["metadata"]

        # Sensitive keys must be redacted
        assert meta["raw_key"] == "[REDACTED]"
        assert meta["fernet_key"] == "[REDACTED]"
        assert meta["password"] == "[REDACTED]"
        assert meta["auth_token"] == "[REDACTED]"
        assert meta["safe_note"] == "Regular non-sensitive operational note"

        # Inspect raw database metadata text
        conn = get_db_connection(ledger_path)
        cursor = conn.cursor()
        cursor.execute("SELECT metadata_json FROM key_audit_ledger")
        db_rows = cursor.fetchall()

        for (meta_str,) in db_rows:
            assert raw_key not in meta_str
            assert "SuperSecretPassphrase123!" not in meta_str
            assert "ghp_" not in meta_str
            assert not contains_secrets(meta_str)


def test_sanitize_audit_metadata_unit():
    """Unit test for metadata sanitization helper."""
    input_meta = {
        "User_Key": "secret123",
        "API_SECRET": "sk_live_123456789012345678901234",
        "nested": {
            "token": "bearer_token_xyz",
            "normal_field": "hello world",
        },
        "list_field": ["ghp_123456789012345678901234567890123456", "clean_value"],
        "key_path": "/path/to/key.key",
    }

    sanitized = sanitize_audit_metadata(input_meta)
    assert sanitized["User_Key"] == "[REDACTED]"
    assert sanitized["API_SECRET"] == "[REDACTED]"
    assert sanitized["nested"]["token"] == "[REDACTED]"
    assert sanitized["nested"]["normal_field"] == "hello world"
    assert sanitized["list_field"][0] == "[REDACTED]"
    assert sanitized["list_field"][1] == "clean_value"
    assert sanitized["key_path"] == "/path/to/key.key"
    assert sanitize_audit_metadata({"items": [{"secret": "abc"}, 42], "count": 2}) == {
        "items": [{"secret": "[REDACTED]"}, 42],
        "count": 2,
    }
    assert sanitize_audit_metadata("ghp_123456789012345678901234567890123456") == {
        "details": "[REDACTED]"
    }
    assert sanitize_audit_metadata(12345) == {}


def test_query_key_audit_events_filtering(tmp_path):
    """Verify historical event querying by session_id, event_type, db_path, and time range."""
    ledger_path = str(tmp_path / "transaction_ledger.db")
    ledger = KeyAuditLedger(ledger_path)

    hash1 = CryptoManager.derive_db_hash("/db/path1.db")
    hash2 = CryptoManager.derive_db_hash("/db/path2.db")

    t0 = time.time() - 100.0
    t1 = time.time() - 50.0
    t2 = time.time()

    ledger.log_key_audit(
        "KEY_ROTATION", hash1, session_id="s1", status="SUCCESS", created_at=t0
    )
    ledger.log_key_audit(
        "KEY_EXPORT", hash1, session_id="s1", status="SUCCESS", created_at=t1
    )
    ledger.log_key_audit(
        "KEY_ROTATION", hash2, session_id="s2", status="FAILED", created_at=t2
    )

    # Filter by event_type
    rotations = ledger.get_key_audit_events(event_type="KEY_ROTATION")
    assert len(rotations) == 2
    assert all(r["event_type"] == "KEY_ROTATION" for r in rotations)

    # Filter by db_path_hash
    p1_events = ledger.get_key_audit_events(db_path_hash=hash1)
    assert len(p1_events) == 2

    # Filter by db_path
    p2_events = ledger.get_key_audit_events(db_path="/db/path2.db")
    assert len(p2_events) == 1
    assert p2_events[0]["session_id"] == "s2"

    # Filter by time range
    time_filtered = ledger.get_key_audit_events(start_time=t0 - 1, end_time=t1 + 1)
    assert len(time_filtered) == 2


def test_audit_logging_failure_graceful_handling(tmp_path):
    """Verify failure in log_key_audit does not interrupt cryptographic operations."""
    db_path = tmp_path / "test.db"
    key_path = tmp_path / "secret.key"

    crypto = SessionCrypto(key_path, db_path)

    with patch(
        "smart_autosorter.core.ledger.KeyAuditLedger.log_key_audit",
        side_effect=RuntimeError("Sidecar DB disk full"),
    ):
        raw_key = crypto.get_raw_key()
        assert raw_key is not None

        new_key = crypto.rotate_key()
        assert new_key is not None


def test_default_ledger_unifies_into_sortify_db_without_sidecar_or_retired_table(
    tmp_path, monkeypatch
):
    """open_store() creates only sortify.db, buffers self KEY_EXPORT without recursion, and omits sidecar probes."""
    from pathlib import Path

    from smart_autosorter.core import db_conn
    from smart_autosorter.core import store as store_mod
    from smart_autosorter.core.db_conn import clear_connection_cache
    from smart_autosorter.core.ledger import get_default_ledger_path
    from smart_autosorter.core.path_utils import resolve_db_crypto
    from smart_autosorter.core.store import open_store

    app_dir = tmp_path / "app_unified"
    keys_dir = tmp_path / "keys_unified"
    monkeypatch.setenv("AUTOSORTER_APP_DIR", str(app_dir))
    monkeypatch.setenv("SORTIFY_KEYS_DIR", str(keys_dir))
    clear_connection_cache(only_current_and_inactive=False)

    assert Path(get_default_ledger_path()) == app_dir / "sortify.db"

    opened_paths: list[str] = []
    real_open_conn = db_conn._open_connection

    def _spy_open(db_path_arg: str, abs_path_arg: str, cache_key_arg):
        opened_paths.append(Path(abs_path_arg).name)
        return real_open_conn(db_path_arg, abs_path_arg, cache_key_arg)

    sidecar_probes: list[Path] = []
    real_has_sidecar = store_mod._has_sidecar_moves

    def _spy_sidecar(p: Path) -> bool:
        sidecar_probes.append(p)
        return real_has_sidecar(p)

    monkeypatch.setattr(db_conn, "_open_connection", _spy_open)
    monkeypatch.setattr(store_mod, "_has_sidecar_moves", _spy_sidecar)

    store = open_store(app_dir, legacy_session_root=tmp_path / "none")
    assert store.path.exists()
    assert not (app_dir / "transaction_ledger.db").exists()
    db_files = [p.name for p in app_dir.glob("*.db")]
    assert db_files == ["sortify.db"]
    assert opened_paths == ["sortify.db"]
    assert sidecar_probes == []

    conn = get_db_connection(str(store.path))
    tables = {
        r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }
    assert "key_audit_ledger" in tables

    # Standalone KeyAuditLedger also never creates retired transaction_ledger
    standalone_path = tmp_path / "standalone_audit.db"
    standalone = KeyAuditLedger(str(standalone_path))
    standalone_tables = {
        r[0]
        for r in get_db_connection(str(standalone_path)).execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        )
    }
    assert "key_audit_ledger" in standalone_tables
    assert "transaction_ledger" not in standalone_tables
    assert standalone.get_key_audit_events() == []

    # Self-referential KEY_EXPORT buffered while sortify.db opened is persisted once
    ledger = KeyAuditLedger()
    events = ledger.get_key_audit_events(event_type="KEY_EXPORT", db_path=store.path)
    assert len(events) == 1
    assert events[0]["status"] == "SUCCESS"

    # Subsequent KEY_EXPORT with a new session_id while sortify.db is cached writes directly
    resolve_db_crypto(store.path).get_raw_key(session_id="live_cached_export")
    live_exports = ledger.get_key_audit_events(
        session_id="live_cached_export", event_type="KEY_EXPORT"
    )
    assert len(live_exports) == 1

    # Trash handoff audit records also persist into unified sortify.db
    trash_evt = ledger.log_trash_handoff(
        "trash_sess",
        "/tmp/staged/dup.txt",
        original_source="/tmp/src/dup.txt",
        sha256="abcd1234",
        reason="duplicate_verified",
        db_path=str(store.path),
    )
    assert trash_evt.startswith("audit:")
    assert len(ledger.get_key_audit_events(session_id="trash_sess")) == 1

    # Rotating sortify.db's own key persists KEY_ROTATION directly onto sortify.db on disk
    resolve_db_crypto(store.path).rotate_key(session_id="self_rot_sess")
    rot_rows = (
        get_db_connection(str(store.path))
        .execute(
            "SELECT event_type, status FROM key_audit_ledger WHERE session_id = 'self_rot_sess'"
        )
        .fetchall()
    )
    assert rot_rows == [("KEY_ROTATION", "SUCCESS")]
    assert not (app_dir / "transaction_ledger.db").exists()


def test_migration_6_imports_sidecar_key_audit_rows(tmp_path, monkeypatch):
    """Migration 6 creates key_audit_ledger in sortify.db and imports sidecar transaction_ledger.db audit rows."""
    import contextlib

    from smart_autosorter.core import db_conn
    from smart_autosorter.core.db_conn import clear_connection_cache, escape_pragma_key
    from smart_autosorter.core.path_utils import resolve_db_crypto
    from smart_autosorter.core.store import STORE_MIGRATIONS, open_store

    app_dir = tmp_path / "app_mig6"
    app_dir.mkdir()
    keys_dir = tmp_path / "keys_mig6"
    monkeypatch.setenv("AUTOSORTER_APP_DIR", str(app_dir))
    monkeypatch.setenv("SORTIFY_KEYS_DIR", str(keys_dir))
    clear_connection_cache(only_current_and_inactive=False)

    # Build a v5 legacy passphrase-encrypted sortify.db (without key_audit_ledger)
    store_path = app_dir / "sortify.db"
    store_crypto = resolve_db_crypto(store_path)
    store_crypto.get_cipher()
    store_raw = store_crypto.get_raw_key()
    assert store_raw is not None

    with contextlib.closing(
        db_conn.sqlite3.connect(str(store_path), check_same_thread=False)
    ) as raw_store:
        if db_conn.HAS_SQLCIPHER:
            raw_store.execute(f"PRAGMA key = '{escape_pragma_key(store_raw)}'")
            raw_store.execute("PRAGMA kdf_iter = 256000")
        for mig in STORE_MIGRATIONS[:5]:
            mig.apply(raw_store)
        raw_store.execute("PRAGMA user_version = 5")
        raw_store.commit()

    # Build a legacy passphrase-encrypted sidecar transaction_ledger.db with audit events
    sidecar_path = app_dir / "transaction_ledger.db"
    sidecar_crypto = resolve_db_crypto(sidecar_path)
    sidecar_crypto.get_cipher()
    sidecar_raw = sidecar_crypto.get_raw_key()
    assert sidecar_raw is not None

    with contextlib.closing(
        db_conn.sqlite3.connect(str(sidecar_path), check_same_thread=False)
    ) as raw_sidecar:
        if db_conn.HAS_SQLCIPHER:
            raw_sidecar.execute(f"PRAGMA key = '{escape_pragma_key(sidecar_raw)}'")
            raw_sidecar.execute("PRAGMA kdf_iter = 256000")
        raw_sidecar.execute(
            """
            CREATE TABLE key_audit_ledger (
                event_id TEXT PRIMARY KEY,
                event_type TEXT NOT NULL,
                db_path_hash TEXT NOT NULL,
                session_id TEXT,
                status TEXT NOT NULL,
                created_at REAL NOT NULL,
                metadata_json TEXT
            )
            """
        )
        raw_sidecar.execute(
            """
            INSERT INTO key_audit_ledger
                (event_id, event_type, db_path_hash, session_id, status, created_at, metadata_json)
            VALUES
                ('legacy-evt-1', 'KEY_EXPORT', 'deadbeef01', 'legacy_s1', 'SUCCESS', 1700000001.0, '{"actor":"cli"}'),
                ('legacy-evt-2', 'KEY_ROTATION', 'deadbeef01', 'legacy_s1', 'SUCCESS', 1700000002.0, '{"actor":"admin"}')
            """
        )
        raw_sidecar.commit()

    clear_connection_cache(only_current_and_inactive=False)
    store = open_store(app_dir, legacy_session_root=tmp_path / "none")
    conn = get_db_connection(str(store.path))
    assert (
        conn.execute("PRAGMA user_version").fetchone()[0]
        == STORE_MIGRATIONS[-1].version
    )

    ledger = KeyAuditLedger(str(store.path))
    imported = ledger.get_key_audit_events(session_id="legacy_s1")
    assert {e["event_id"] for e in imported} == {"legacy-evt-1", "legacy-evt-2"}

    # Re-opening store is idempotent and does not duplicate imported audit events
    open_store(app_dir, legacy_session_root=tmp_path / "none")
    assert len(ledger.get_key_audit_events(session_id="legacy_s1")) == 2


def test_sequential_acquire_services_reuses_session_crypto_without_duplicate_key_export(
    tmp_path, monkeypatch
):
    """Sequential acquire_services() leases retain cached SessionCrypto after DBWorker.stop()."""
    from smart_autosorter.core.db_conn import clear_connection_cache
    from smart_autosorter.core.path_utils import resolve_db_crypto
    from smart_autosorter.core.services import acquire_services
    from smart_autosorter.core.store import open_store

    app_dir = tmp_path / "app_leases"
    keys_dir = tmp_path / "keys_leases"
    monkeypatch.setenv("AUTOSORTER_APP_DIR", str(app_dir))
    monkeypatch.setenv("SORTIFY_KEYS_DIR", str(keys_dir))
    clear_connection_cache(only_current_and_inactive=False)

    store = open_store(app_dir, legacy_session_root=tmp_path / "none")
    crypto_initial = resolve_db_crypto(store.path)

    with acquire_services(store) as lease1:
        assert lease1.db is not None
        assert resolve_db_crypto(store.path) is crypto_initial

    # Lease 1 closed and stopped DBWorker (which ran clear_connection_cache(only_current_and_inactive=True))
    assert resolve_db_crypto(store.path) is crypto_initial

    with acquire_services(store) as lease2:
        assert lease2.history is not None
        assert resolve_db_crypto(store.path) is crypto_initial

    ledger = KeyAuditLedger(str(store.path))
    exports = ledger.get_key_audit_events(event_type="KEY_EXPORT", db_path=store.path)
    assert len(exports) == 1
