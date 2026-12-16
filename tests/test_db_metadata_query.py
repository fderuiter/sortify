"""Tests for Database.get_all_document_metadata() and metadata-only caller paths."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from smart_autosorter.config import AppSettings
from smart_autosorter.core.analyzer import SortingPlan
from smart_autosorter.core.db import Database, DBWorker
from smart_autosorter.core.extractor import get_file_hash
from smart_autosorter.core.metadata import MetadataPass


def _make_db(
    tmp_path: Path, name: str = "meta_test.sqlite"
) -> tuple[Database, DBWorker]:
    worker = DBWorker()
    db = Database(tmp_path / name, worker)
    return db, worker


def _flush(worker: DBWorker) -> None:
    worker.execute_write(lambda: None)


def test_get_all_document_metadata_cold_single_and_multi_root_zero_decryption(
    tmp_path: Path,
) -> None:
    """Cold single-root and multi-root metadata queries return 4-tuples with zero decryptions."""
    db, worker = _make_db(tmp_path)
    root1 = str(tmp_path / "root1")
    root2 = str(tmp_path / "root2")
    try:
        db.upsert_documents(
            [
                (root1, "a.txt", "hash_a", "Encrypted body A" * 20),
                (root1, "sub/b.txt", "hash_b", "Encrypted body B" * 20),
                (root1, "rej.txt", "hash_rej", "Encrypted body Rej" * 20),
                (root2, "a.txt", "hash_a2", "Encrypted body A2" * 20),
                (root2, "c.txt", "hash_c", "Encrypted body C" * 20),
            ]
        )
        db.set_user_verified_target(root1, "hash_a", "Finance/Invoices")
        db.set_user_verified_target(root1, "hash_rej", "!Archives")
        db.set_user_verified_target(root2, "hash_a2", "Work/Reports")
        _flush(worker)

        # Ensure cache is cold
        db.invalidate_cache()
        assert db._cached_documents is None

        with patch.object(
            db.crypto, "decrypt_text", wraps=db.crypto.decrypt_text
        ) as spy_decrypt:
            single_all = db.get_all_document_metadata(root1)
            single_verified = db.get_all_document_metadata(root1, verified_only=True)
            multi_all = db.get_all_document_metadata(root1, source_dirs=[root1, root2])
            multi_verified = db.get_all_document_metadata(
                root1, source_dirs=[root1, root2], verified_only=True
            )

            assert spy_decrypt.call_count == 0
            # Cold metadata queries must NOT populate the decrypted document cache
            assert db._cached_documents is None

        assert set(single_all) == {
            ("a.txt", "hash_a", "Finance/Invoices", root1),
            ("sub/b.txt", "hash_b", None, root1),
            ("rej.txt", "hash_rej", "!Archives", root1),
        }
        assert set(single_verified) == {
            ("a.txt", "hash_a", "Finance/Invoices", root1),
            ("rej.txt", "hash_rej", "!Archives", root1),
        }
        assert set(multi_all) == {
            (f"{root1}::a.txt", "hash_a", "Finance/Invoices", root1),
            (f"{root1}::sub/b.txt", "hash_b", None, root1),
            (f"{root1}::rej.txt", "hash_rej", "!Archives", root1),
            (f"{root2}::a.txt", "hash_a2", "Work/Reports", root2),
            (f"{root2}::c.txt", "hash_c", None, root2),
        }
        assert set(multi_verified) == {
            (f"{root1}::a.txt", "hash_a", "Finance/Invoices", root1),
            (f"{root1}::rej.txt", "hash_rej", "!Archives", root1),
            (f"{root2}::a.txt", "hash_a2", "Work/Reports", root2),
        }
    finally:
        worker.stop()


def test_get_all_document_metadata_serves_warm_single_root_cache(
    tmp_path: Path,
) -> None:
    """When _cached_documents is populated for base_dir, single-root metadata reads from cache."""
    db, worker = _make_db(tmp_path)
    root1 = str(tmp_path / "root1")
    try:
        db.upsert_documents(
            [
                (root1, "doc1.txt", "h1", "Body 1"),
                (root1, "doc2.txt", "h2", "Body 2"),
            ]
        )
        db.set_user_verified_target(root1, "h1", "Legal")
        _flush(worker)

        # Warm the decrypted cache via get_all_documents
        _ = db.get_all_documents(root1)
        assert db._cached_base_dir == root1
        assert db._cached_documents is not None

        with (
            patch("smart_autosorter.core.db.get_db_connection") as mock_conn,
            patch.object(
                db.crypto, "decrypt_text", wraps=db.crypto.decrypt_text
            ) as spy_decrypt,
        ):
            all_meta = db.get_all_document_metadata(root1)
            verified_meta = db.get_all_document_metadata(root1, verified_only=True)
            targeted_meta = db.get_all_document_metadata(
                root1, target_paths=["doc2.txt"]
            )

            mock_conn.assert_not_called()
            assert spy_decrypt.call_count == 0

        assert set(all_meta) == {
            ("doc1.txt", "h1", "Legal", root1),
            ("doc2.txt", "h2", None, root1),
        }
        assert verified_meta == [("doc1.txt", "h1", "Legal", root1)]
        assert targeted_meta == [("doc2.txt", "h2", None, root1)]
    finally:
        worker.stop()


def test_get_all_document_metadata_target_paths_parity_and_chunking(
    tmp_path: Path,
) -> None:
    """target_paths filtering (empty, multi-root, >500 chunked) matches get_all_documents."""
    db, worker = _make_db(tmp_path)
    root1 = str(tmp_path / "r1")
    root2 = str(tmp_path / "r2")
    try:
        batch = [(root1, f"f_{i}.txt", f"h_{i}", f"text {i}") for i in range(520)]
        batch.append((root2, "f_1.txt", "h_r2_1", "text r2"))
        db.upsert_documents(batch)
        _flush(worker)
        db.invalidate_cache()

        assert db.get_all_document_metadata(root1, target_paths=[]) == []
        assert db.get_all_document_metadata("", source_dirs=None) == []

        with patch.object(
            db.crypto, "decrypt_text", wraps=db.crypto.decrypt_text
        ) as spy_decrypt:
            req_paths = [f"f_{i}.txt" for i in range(510)]
            meta_chunked = db.get_all_document_metadata(root1, target_paths=req_paths)
            meta_multi_target = db.get_all_document_metadata(
                root1,
                source_dirs=[root1, root2],
                target_paths=[f"{root2}::f_1.txt"],
            )
            assert spy_decrypt.call_count == 0

        assert len(meta_chunked) == 510
        assert meta_multi_target == [(f"{root2}::f_1.txt", "h_r2_1", None, root2)]

        # Verify key parity with get_all_documents
        full_multi_target = db.get_all_documents(
            root1,
            source_dirs=[root1, root2],
            target_paths=[f"{root2}::f_1.txt"],
        )
        assert [m[0] for m in meta_multi_target] == [d[0] for d in full_multi_target]
    finally:
        worker.stop()


def test_metadata_pass_run_zero_decryption_and_rejection_parity(
    tmp_path: Path,
) -> None:
    """MetadataPass.run executes zero decrypt_text calls and handles locks, ! rejections, and negative ratings."""
    db, worker = _make_db(tmp_path)
    ws = tmp_path / "ws"
    ws.mkdir()

    verified_file = ws / "verified_doc.txt"
    verified_file.write_text("verified content")
    ok_rule_file = ws / "invoice_ok.txt"
    ok_rule_file.write_text("ok invoice content")
    rej_bang_file = ws / "invoice_bang.txt"
    rej_bang_file.write_text("bang rejected content")
    rej_neg_file = ws / "invoice_neg.txt"
    rej_neg_file.write_text("neg rated content")
    plain_file = ws / "plain_doc.txt"
    plain_file.write_text("plain content")

    h_verified = get_file_hash(str(verified_file))
    h_ok = get_file_hash(str(ok_rule_file))
    h_bang = get_file_hash(str(rej_bang_file))
    h_neg = get_file_hash(str(rej_neg_file))
    h_plain = get_file_hash(str(plain_file))

    settings = AppSettings()
    settings.KEYWORD_RULES = {}
    settings.LEARNED_RULES = {"invoice": "Finance/Invoices"}
    settings.POLICIES = []

    try:
        db.upsert_documents(
            [
                (str(ws), "verified_doc.txt", h_verified, "Long text " * 50),
                (str(ws), "invoice_ok.txt", h_ok, "Long text " * 50),
                (str(ws), "invoice_bang.txt", h_bang, "Long text " * 50),
                (str(ws), "invoice_neg.txt", h_neg, "Long text " * 50),
                (str(ws), "plain_doc.txt", h_plain, "Long text " * 50),
            ]
        )
        db.set_user_verified_target(str(ws), h_verified, "Verified/Folder")
        db.set_user_verified_target(str(ws), h_bang, "!Finance/Invoices")
        db.set_user_verified_target(str(ws), h_neg, "Finance/Invoices")
        db.set_document_rating(str(ws), "invoice_neg.txt", "negative")
        _flush(worker)
        db.invalidate_cache()

        items = [
            "verified_doc.txt",
            "invoice_ok.txt",
            "invoice_bang.txt",
            "invoice_neg.txt",
            "plain_doc.txt",
        ]

        with patch.object(
            db.crypto, "decrypt_text", wraps=db.crypto.decrypt_text
        ) as spy_decrypt:
            bypassed_meta = MetadataPass.run(str(ws), items, settings, db)
            assert spy_decrypt.call_count == 0
            assert db._cached_documents is None

        # verified_doc.txt is bypassed via hash_to_target;
        # invoice_ok.txt is bypassed via LEARNED_RULES;
        # invoice_bang.txt and invoice_neg.txt are NOT bypassed because Finance/Invoices is rejected;
        # plain_doc.txt has no matching rule.
        assert bypassed_meta == ["verified_doc.txt", "invoice_ok.txt"]

        # Compare against legacy get_all_documents fallback wrapper to confirm exact parity
        class _LegacyDBAdapter:
            def get_all_documents(self, *args, **kwargs):
                return db.get_all_documents(*args, **kwargs)

            def get_all_document_ratings(self, *args, **kwargs):
                return db.get_all_document_ratings(*args, **kwargs)

            def upsert_documents(self, docs):
                return db.upsert_documents(docs)

            def _record_ephemeral_bypass(self, *args, **kwargs):
                return db._record_ephemeral_bypass(*args, **kwargs)

        bypassed_legacy = MetadataPass.run(str(ws), items, settings, _LegacyDBAdapter())
        assert bypassed_meta == bypassed_legacy
    finally:
        worker.stop()


def test_metadata_pass_run_multi_root_zero_decryption(tmp_path: Path) -> None:
    """Multi-root MetadataPass.run uses get_all_document_metadata with zero decryptions."""
    db, worker = _make_db(tmp_path)
    root1 = tmp_path / "r1"
    root2 = tmp_path / "r2"
    root1.mkdir()
    root2.mkdir()

    f1 = root1 / "doc.txt"
    f2 = root2 / "doc.txt"
    f1.write_text("root1 content")
    f2.write_text("root2 content")
    h1 = get_file_hash(str(f1))
    h2 = get_file_hash(str(f2))

    settings = AppSettings()
    settings.KEYWORD_RULES = {}
    settings.LEARNED_RULES = {}
    settings.POLICIES = []

    try:
        db.upsert_documents(
            [
                (str(root1), "doc.txt", h1, "Root 1 encrypted text"),
                (str(root2), "doc.txt", h2, "Root 2 encrypted text"),
            ]
        )
        db.set_user_verified_target(str(root2), h2, "Root2/Target")
        _flush(worker)
        db.invalidate_cache()

        items = [f"{root1}::doc.txt", f"{root2}::doc.txt"]
        with patch.object(
            db.crypto, "decrypt_text", wraps=db.crypto.decrypt_text
        ) as spy_decrypt:
            bypassed = MetadataPass.run(
                str(root1),
                items,
                settings,
                db,
                source_dirs=[str(root1), str(root2)],
            )
            assert spy_decrypt.call_count == 0

        assert bypassed == [f"{root2}::doc.txt"]
    finally:
        worker.stop()


@pytest.mark.parametrize("multi_root", [False, True])
def test_scan_worker_lock_lookup_zero_decryption_and_parity(
    tmp_path: Path, multi_root: bool
) -> None:
    """SortPipelineMixin.run_scan_worker populates locked_files with zero decrypt_text calls."""
    from smart_autosorter.ui.tui import AutoSorterTUI

    db, worker = _make_db(tmp_path)
    root1 = tmp_path / "ws1"
    root2 = tmp_path / "ws2"
    root1.mkdir()
    root2.mkdir()

    try:
        db.upsert_documents(
            [
                (str(root1), "locked.txt", "h_locked", "Body locked"),
                (str(root1), "rejected.txt", "h_rej", "Body rej"),
                (str(root1), "unlocked.txt", "h_un", "Body un"),
                (str(root1), "stale.txt", "h_stale", "Body stale"),
                (str(root2), "locked2.txt", "h_locked2", "Body locked2"),
            ]
        )
        db.set_user_verified_target(str(root1), "h_locked", "Finance/Locked")
        db.set_user_verified_target(str(root1), "h_rej", "!Finance/Rejected")
        db.set_user_verified_target(str(root1), "h_stale", "Old/NotInPlan")
        db.set_user_verified_target(str(root2), "h_locked2", "Work/Locked2")
        _flush(worker)
        db.invalidate_cache()

        if multi_root:
            source_dirs = [str(root1), str(root2)]
            key1 = f"{root1}::locked.txt"
            key_rej = f"{root1}::rejected.txt"
            key_un = f"{root1}::unlocked.txt"
            key2 = f"{root2}::locked2.txt"
            plan_dict = {
                "Finance/Locked": {
                    key1: {
                        "__type__": "file",
                        "filepath": key1,
                        "key": key1,
                        "source_path": str(root1 / "locked.txt"),
                    }
                },
                "Misc": {
                    key_rej: {
                        "__type__": "file",
                        "filepath": key_rej,
                        "key": key_rej,
                        "source_path": str(root1 / "rejected.txt"),
                    },
                    key_un: {
                        "__type__": "file",
                        "filepath": key_un,
                        "key": key_un,
                        "source_path": str(root1 / "unlocked.txt"),
                    },
                },
                "Work/Locked2": {
                    key2: {
                        "__type__": "file",
                        "filepath": key2,
                        "key": key2,
                        "source_path": str(root2 / "locked2.txt"),
                    }
                },
            }
            expected_locks = {
                key1: "Finance/Locked",
                key2: "Work/Locked2",
            }
            scanned = [key1, key_rej, key_un, key2]
        else:
            source_dirs = [str(root1)]
            plan_dict = {
                "Finance/Locked": {
                    "locked.txt": {
                        "__type__": "file",
                        "filepath": "locked.txt",
                        "key": "locked.txt",
                        "source_path": str(root1 / "locked.txt"),
                    }
                },
                "Misc": {
                    "rejected.txt": {
                        "__type__": "file",
                        "filepath": "rejected.txt",
                        "key": "rejected.txt",
                        "source_path": str(root1 / "rejected.txt"),
                    },
                    "unlocked.txt": {
                        "__type__": "file",
                        "filepath": "unlocked.txt",
                        "key": "unlocked.txt",
                        "source_path": str(root1 / "unlocked.txt"),
                    },
                },
            }
            expected_locks = {"locked.txt": "Finance/Locked"}
            scanned = ["locked.txt", "rejected.txt", "unlocked.txt"]

        settings_mock = MagicMock()
        app = AutoSorterTUI(settings=settings_mock)
        app.base_dir = str(root1)
        app.source_dirs = list(source_dirs)
        app.settings = MagicMock()

        mock_session = MagicMock()
        mock_session.db = db
        mock_session.cache_manager.load_manual_folders.return_value = set()
        mock_session.generate_sorting_plan.return_value = SortingPlan(plan=plan_dict)

        with (
            patch.object(
                db.crypto, "decrypt_text", wraps=db.crypto.decrypt_text
            ) as spy_decrypt,
            patch(
                "smart_autosorter.core.session.AppSession", return_value=mock_session
            ),
            patch(
                "smart_autosorter.core.scanner.get_files_from_sources",
                return_value=scanned,
            ),
            patch(
                "smart_autosorter.core.scanner.get_files_recursively",
                return_value=scanned,
            ),
            patch("smart_autosorter.core.metadata.MetadataPass.run", return_value=[]),
            patch(
                "smart_autosorter.core.extractor.build_corpus_generator",
                return_value=iter([]),
            ),
            patch.object(
                app,
                "call_from_thread",
                side_effect=lambda fn, *args, **kwargs: (
                    fn(*args, **kwargs) if callable(fn) else None
                ),
            ),
            patch.object(app, "announce"),
            patch.object(app, "rebuild_tree"),
        ):
            getattr(app.run_scan_worker, "__wrapped__")(app)
            assert spy_decrypt.call_count == 0

        assert app.locked_files == expected_locks
    finally:
        worker.stop()


def test_scan_worker_lock_lookup_legacy_db_fallback(tmp_path: Path) -> None:
    """SortPipelineMixin.run_scan_worker falls back to get_all_documents when get_all_document_metadata is absent."""
    from smart_autosorter.ui.tui import AutoSorterTUI

    root1 = tmp_path / "legacy_ws"
    root1.mkdir()

    class LegacyDB:
        def get_all_documents(self, base_dir, source_dirs=None):
            return [
                ("locked.txt", "body", "h1", "Finance/Locked"),
                ("rejected.txt", "body", "h2", "!Finance/Rejected"),
            ]

        def get_all_document_ratings(self, base_dir):
            return {}

    plan_dict = {
        "Finance/Locked": {
            "locked.txt": {
                "__type__": "file",
                "filepath": "locked.txt",
                "key": "locked.txt",
                "source_path": str(root1 / "locked.txt"),
            }
        },
        "Misc": {
            "rejected.txt": {
                "__type__": "file",
                "filepath": "rejected.txt",
                "key": "rejected.txt",
                "source_path": str(root1 / "rejected.txt"),
            }
        },
    }

    settings_mock = MagicMock()
    app = AutoSorterTUI(settings=settings_mock)
    app.base_dir = str(root1)
    app.source_dirs = [str(root1)]
    app.settings = MagicMock()

    mock_session = MagicMock()
    mock_session.db = LegacyDB()
    mock_session.cache_manager.load_manual_folders.return_value = set()
    mock_session.generate_sorting_plan.return_value = SortingPlan(plan=plan_dict)

    with (
        patch("smart_autosorter.core.session.AppSession", return_value=mock_session),
        patch(
            "smart_autosorter.core.scanner.get_files_from_sources",
            return_value=["locked.txt", "rejected.txt"],
        ),
        patch(
            "smart_autosorter.core.scanner.get_files_recursively",
            return_value=["locked.txt", "rejected.txt"],
        ),
        patch("smart_autosorter.core.metadata.MetadataPass.run", return_value=[]),
        patch(
            "smart_autosorter.core.extractor.build_corpus_generator",
            return_value=iter([]),
        ),
        patch.object(
            app,
            "call_from_thread",
            side_effect=lambda fn, *args, **kwargs: (
                fn(*args, **kwargs) if callable(fn) else None
            ),
        ),
        patch.object(app, "announce"),
        patch.object(app, "rebuild_tree"),
    ):
        getattr(app.run_scan_worker, "__wrapped__")(app)

    assert app.locked_files == {"locked.txt": "Finance/Locked"}
