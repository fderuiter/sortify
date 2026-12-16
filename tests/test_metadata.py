from unittest.mock import MagicMock, patch

from smart_autosorter.core.metadata import (
    MetadataPass,
    _evaluate_metadata_policy_tier,
    _evaluate_post_sensitivity_tiers,
    _sort_and_partition_policies,
    evaluate_static_file_routing,
)


def test_metadata_pass_empty_base_dir():
    assert MetadataPass.run(None, ["file1.txt"], None, None, None, None) == []
    assert MetadataPass.run("", ["file1.txt"], None, None, None, None) == []


def test_metadata_pass_cancel_check():
    settings = MagicMock()
    settings.KEYWORD_RULES = {}
    settings.LEARNED_RULES = {}
    db = MagicMock()
    db.get_all_documents.return_value = []

    cancel_check = MagicMock(return_value=True)

    # Even with items, cancel_check should break the loop instantly
    res = MetadataPass.run("/some/dir", ["file1.txt"], settings, db, None, cancel_check)
    assert res == []
    cancel_check.assert_called_once()


def test_metadata_pass_not_a_file(tmp_path):
    settings = MagicMock()
    settings.KEYWORD_RULES = {}
    settings.LEARNED_RULES = {}
    db = MagicMock()
    db.get_all_documents.return_value = []

    # "subdir" is a directory, not a file
    subdir = tmp_path / "subdir"
    subdir.mkdir()

    res = MetadataPass.run(str(tmp_path), ["subdir"], settings, db, None, None)
    assert res == []


def test_metadata_pass_access_error(tmp_path):
    settings = MagicMock()
    settings.KEYWORD_RULES = {}
    settings.LEARNED_RULES = {}
    db = MagicMock()
    db.get_all_documents.return_value = []

    file_path = tmp_path / "locked.txt"
    file_path.touch()

    # We mock 'open' to raise PermissionError when trying to open the file
    def mock_open_err(file, mode="r", *args, **kwargs):
        if "locked.txt" in str(file):
            raise PermissionError("Permission denied")
        return open(file, mode, *args, **kwargs)

    with patch("builtins.open", side_effect=mock_open_err):
        with patch("logging.warning") as mock_warn:
            res = MetadataPass.run(
                str(tmp_path), ["locked.txt"], settings, db, None, None
            )
            assert res == []
            mock_warn.assert_called_once()
            assert "locked.txt" in mock_warn.call_args[0][0]


def test_metadata_pass_cache_bypass(tmp_path):
    settings = MagicMock()
    settings.KEYWORD_RULES = {}
    settings.LEARNED_RULES = {}
    db = MagicMock()
    # d format: (filepath, decrypted_text, file_hash, user_verified_target_path)
    db.get_all_documents.return_value = [
        ("file1.txt", "some text", "hash123", "/dest/folder")
    ]

    file1 = tmp_path / "file1.txt"
    file1.touch()

    callback = MagicMock()

    with patch("smart_autosorter.core.metadata.get_file_hash", return_value="hash123"):
        res = MetadataPass.run(
            str(tmp_path), ["file1.txt"], settings, db, callback, None
        )
        assert res == ["file1.txt"]
        callback.assert_called_once()
        db.upsert_documents.assert_not_called()
        db._record_ephemeral_bypass.assert_called_once()


def test_metadata_pass_keyword_rule(tmp_path):
    settings = MagicMock()
    settings.KEYWORD_RULES = {"invoice": "/dest/invoices"}
    settings.LEARNED_RULES = {}
    db = MagicMock()
    db.get_all_documents.return_value = []

    file1 = tmp_path / "my_invoice_2026.pdf"
    file1.touch()

    with patch("smart_autosorter.core.metadata.get_file_hash", return_value="hash456"):
        res = MetadataPass.run(
            str(tmp_path), ["my_invoice_2026.pdf"], settings, db, None, None
        )
        assert res == ["my_invoice_2026.pdf"]
        db.upsert_documents.assert_not_called()
        db._record_ephemeral_bypass.assert_called_once()


def test_metadata_pass_keyword_rule_with_empty_keyword(tmp_path):
    settings = MagicMock()
    settings.KEYWORD_RULES = {" ": "/dest/somewhere", "invoice": "/dest/invoices"}
    settings.LEARNED_RULES = {}
    db = MagicMock()
    db.get_all_documents.return_value = []

    file1 = tmp_path / "my_invoice_2026.pdf"
    file1.touch()

    with patch("smart_autosorter.core.metadata.get_file_hash", return_value="hash456"):
        res = MetadataPass.run(
            str(tmp_path), ["my_invoice_2026.pdf"], settings, db, None, None
        )
        assert res == ["my_invoice_2026.pdf"]


def test_metadata_pass_learned_rule(tmp_path):
    settings = MagicMock()
    settings.KEYWORD_RULES = {}
    settings.LEARNED_RULES = {"receipt": "/dest/receipts"}
    db = MagicMock()
    db.get_all_documents.return_value = []

    file1 = tmp_path / "super_receipt.png"
    file1.touch()

    with patch("smart_autosorter.core.metadata.get_file_hash", return_value="hash789"):
        res = MetadataPass.run(
            str(tmp_path), ["super_receipt.png"], settings, db, None, None
        )
        assert res == ["super_receipt.png"]
        db.upsert_documents.assert_not_called()
        db._record_ephemeral_bypass.assert_called_once()


def test_metadata_pass_learned_rule_with_empty_keyword(tmp_path):
    settings = MagicMock()
    settings.KEYWORD_RULES = {}
    settings.LEARNED_RULES = {"   ": "/dest/somewhere", "receipt": "/dest/receipts"}
    db = MagicMock()
    db.get_all_documents.return_value = []

    file1 = tmp_path / "super_receipt.png"
    file1.touch()

    with patch("smart_autosorter.core.metadata.get_file_hash", return_value="hash789"):
        res = MetadataPass.run(
            str(tmp_path), ["super_receipt.png"], settings, db, None, None
        )
        assert res == ["super_receipt.png"]


def test_metadata_pass_no_match(tmp_path):
    settings = MagicMock()
    settings.KEYWORD_RULES = {"invoice": "/dest/invoices"}
    settings.LEARNED_RULES = {"receipt": "/dest/receipts"}
    db = MagicMock()
    db.get_all_documents.return_value = []

    file1 = tmp_path / "unrelated.txt"
    file1.touch()

    with patch("smart_autosorter.core.metadata.get_file_hash", return_value="hashabc"):
        res = MetadataPass.run(
            str(tmp_path), ["unrelated.txt"], settings, db, None, None
        )
        assert res == []
        db.upsert_documents.assert_not_called()


def test_metadata_pass_no_settings_attributes(tmp_path):
    settings = object()  # Has no KEYWORD_RULES or LEARNED_RULES attributes
    db = MagicMock()
    db.get_all_documents.return_value = []

    file1 = tmp_path / "unrelated.txt"
    file1.touch()

    with patch("smart_autosorter.core.metadata.get_file_hash", return_value="hashabc"):
        res = MetadataPass.run(
            str(tmp_path), ["unrelated.txt"], settings, db, None, None
        )
        assert res == []


def test_metadata_pass_invalid_db_records(tmp_path):
    settings = MagicMock()
    settings.KEYWORD_RULES = {}
    settings.LEARNED_RULES = {}
    db = MagicMock()
    # Tuples of different invalid formats to test resilience/conditions
    db.get_all_documents.return_value = [
        ("file1.txt", "text"),  # len < 4
        ("file1.txt", "text", "", "/dest"),  # missing file_hash
        ("file1.txt", "text", "hash123", None),  # missing target path
    ]

    file1 = tmp_path / "file1.txt"
    file1.touch()

    with patch("smart_autosorter.core.metadata.get_file_hash", return_value="hash123"):
        res = MetadataPass.run(str(tmp_path), ["file1.txt"], settings, db, None, None)
        # Should not be bypassed because none of the invalid records should map hash123
        assert res == []


def test_metadata_pass_policy_override_match(tmp_path):
    settings = MagicMock()
    settings.KEYWORD_RULES = {}
    settings.LEARNED_RULES = {}
    settings.POLICIES = [
        {
            "type": "override",
            "expression": "SpecialPath",
            "target_path": "/dest/override_special",
            "priority": 10,
        }
    ]
    db = MagicMock()
    db.get_all_documents.return_value = []

    sub_dir = tmp_path / "SpecialPath"
    sub_dir.mkdir()
    file1 = sub_dir / "unrelated_name.txt"
    file1.touch()

    with patch("smart_autosorter.core.metadata.get_file_hash", return_value="hash_ovr"):
        res = MetadataPass.run(
            str(sub_dir), ["unrelated_name.txt"], settings, db, None, None
        )
        assert res == ["unrelated_name.txt"]
        db.set_user_verified_target_path.assert_not_called()


def test_metadata_pass_policy_pattern_match(tmp_path):
    settings = MagicMock()
    settings.KEYWORD_RULES = {}
    settings.LEARNED_RULES = {}
    settings.POLICIES = [
        {
            "type": "pattern",
            "expression": "invoice",
            "target_path": "/dest/pattern_invoice",
            "priority": 5,
        }
    ]
    db = MagicMock()
    db.get_all_documents.return_value = []

    file1 = tmp_path / "my_invoice_abc.pdf"
    file1.touch()

    with patch("smart_autosorter.core.metadata.get_file_hash", return_value="hash_pat"):
        res = MetadataPass.run(
            str(tmp_path), ["my_invoice_abc.pdf"], settings, db, None, None
        )
        assert res == ["my_invoice_abc.pdf"]
        db.set_user_verified_target_path.assert_not_called()


def test_metadata_pass_policy_priority_ordering(tmp_path):
    settings = MagicMock()
    settings.KEYWORD_RULES = {}
    settings.LEARNED_RULES = {}
    settings.POLICIES = [
        {
            "type": "pattern",
            "expression": "test",
            "target_path": "/dest/low_priority",
            "priority": 1,
        },
        {
            "type": "pattern",
            "expression": "test",
            "target_path": "/dest/high_priority",
            "priority": 100,
        },
    ]
    db = MagicMock()
    db.get_all_documents.return_value = []

    file1 = tmp_path / "test_file.txt"
    file1.touch()

    with patch(
        "smart_autosorter.core.metadata.get_file_hash", return_value="hash_prio"
    ):
        res = MetadataPass.run(
            str(tmp_path), ["test_file.txt"], settings, db, None, None
        )
        assert res == ["test_file.txt"]
        db.set_user_verified_target_path.assert_not_called()


def test_metadata_pass_policy_keyword_halts_lower_rules(tmp_path):
    settings = MagicMock()
    settings.KEYWORD_RULES = {"unrelated": "/dest/standard_rules"}
    settings.LEARNED_RULES = {"unrelated": "/dest/learned_rules"}
    settings.POLICIES = [
        {
            "type": "keyword",
            "expression": "confidential",
            "target_path": "/dest/confidential_docs",
            "priority": 10,
            "halting": True,
        },
        {
            "type": "pattern",
            "expression": "unrelated",
            "target_path": "/dest/lower_priority_policy",
            "priority": 5,
        },
    ]
    db = MagicMock()
    db.get_all_documents.return_value = []

    file1 = tmp_path / "unrelated.txt"
    file1.touch()

    with patch(
        "smart_autosorter.core.metadata.get_file_hash", return_value="hash_halt"
    ):
        res = MetadataPass.run(
            str(tmp_path), ["unrelated.txt"], settings, db, None, None
        )
        assert res == []
        db.set_user_verified_target_path.assert_not_called()


def test_metadata_pass_policy_cascades_by_default(tmp_path):
    settings = MagicMock()
    settings.KEYWORD_RULES = {"unrelated": "/dest/standard_rules"}
    settings.LEARNED_RULES = {"unrelated": "/dest/learned_rules"}
    settings.POLICIES = [
        {
            "type": "keyword",
            "expression": "confidential",
            "target_path": "/dest/confidential_docs",
            "priority": 10,
            "halting": False,
        },
        {
            "type": "pattern",
            "expression": "unrelated",
            "target_path": "/dest/lower_priority_policy",
            "priority": 5,
        },
    ]
    db = MagicMock()
    db.get_all_documents.return_value = []

    file1 = tmp_path / "unrelated.txt"
    file1.touch()

    with patch(
        "smart_autosorter.core.metadata.get_file_hash", return_value="hash_cascade"
    ):
        res = MetadataPass.run(
            str(tmp_path), ["unrelated.txt"], settings, db, None, None
        )
        # Should cascade and match on the lower priority policy
        assert res == ["unrelated.txt"]
        db.set_user_verified_target_path.assert_not_called()


def test_metadata_pass_policy_wildcard_extension_and_unarchive(tmp_path):
    settings = MagicMock()
    settings.KEYWORD_RULES = {}
    settings.LEARNED_RULES = {}
    settings.POLICIES = [
        {
            "type": "pattern",
            "expression": "*.txt",
            "target_path": "Disabled/Notes",
            "priority": 95,
            "enabled": False,
        },
        {
            "type": "pattern",
            "expression": ".pdf",
            "target_path": "Documents/PDFs",
            "priority": 80,
        },
        {
            "type": "pattern",
            "expression": "scan_[0-9][0-9].txt",
            "target_path": "Scans/Notes",
            "priority": 75,
        },
        {
            "type": "unarchive",
            "expression": "release_*.zip",
            "target_path": "Archives/Extracted",
            "action": "unarchive",
            "priority": 85,
        },
    ]
    db = MagicMock()
    db.get_all_documents.return_value = []

    files = [
        "report.PDF",
        "report.pdf.txt",
        "scan_07.txt",
        "scan_7.txt",
        "release_v2.zip",
    ]
    for fname in files:
        (tmp_path / fname).touch()

    with patch(
        "smart_autosorter.core.metadata.get_file_hash", side_effect=lambda p: f"h_{p}"
    ):
        res = MetadataPass.run(str(tmp_path), files, settings, db, None, None)

    # report.PDF matches .pdf, scan_07.txt matches scan_[0-9][0-9].txt, release_v2.zip matches unarchive
    # report.pdf.txt has disabled *.txt policy and does NOT match trailing .pdf; scan_7.txt does NOT match ??
    assert set(res) == {"report.PDF", "scan_07.txt", "release_v2.zip"}


def test_shared_post_sensitivity_helpers_and_static_routing_parity(tmp_path):
    settings = MagicMock()
    settings.AUTO_QUARANTINE_RATINGS = []
    settings.EXTENSION_CATEGORIES = {}
    settings.LEARNED_RULES = {
        "acme retainer": "Clients/Acme",
        "rejected vendor": "Vendors/Blocked",
    }
    settings.KEYWORD_RULES = {
        "bodyonly": "Content/Deferred",
        "receipt": "Finance/Receipts",
    }
    settings.POLICIES = [
        {
            "type": "pattern",
            "expression": "post_*.bin",
            "target_path": "Policies/Post85",
            "priority": 85,
            "enabled": True,
        },
        {
            "type": "pattern",
            "expression": "top_*.txt",
            "target_path": "Policies/Top95",
            "priority": 95,
            "enabled": True,
        },
        {
            "type": "pattern",
            "expression": "*secret*",
            "action": "quarantine",
            "target_path": "_Compliance_Quarantine",
            "priority": 40,
            "enabled": True,
        },
    ]

    sorted_pols, pre_pols, post_pols = _sort_and_partition_policies(settings)
    assert [p["priority"] for p in sorted_pols] == [95, 85, 40]
    assert [p["priority"] for p in pre_pols] == [95, 40]
    assert [p["priority"] for p in post_pols] == [85]

    files = [
        "top_acme_retainer.txt",
        "acme_retainer_secret.txt",
        "post_acme_retainer.bin",
        "post_plain.bin",
        "rejected_vendor_receipt.bin",
        "note_receipt.txt",
        "Screenshot_2026-12-07.png",
        "bundle.zip",
    ]
    for name in files:
        (tmp_path / name).write_bytes(b"sample")

    m_pol, m_tgt, m_act, halted, deferred = _evaluate_metadata_policy_tier(
        pre_pols,
        str(tmp_path / "acme_retainer_secret.txt"),
        "[STATUS:STATIC]",
        is_supported=True,
    )
    assert (m_pol, m_tgt, m_act, halted, deferred) == (
        True,
        "_Compliance_Quarantine",
        "quarantine",
        False,
        False,
    )

    # Verify evaluate_static_file_routing across every tier
    assert evaluate_static_file_routing(
        str(tmp_path / "top_acme_retainer.txt"), settings
    ) == ("Policies/Top95", False, False)
    assert evaluate_static_file_routing(
        str(tmp_path / "acme_retainer_secret.txt"), settings
    ) == ("_Compliance_Quarantine", True, False)
    assert evaluate_static_file_routing(
        str(tmp_path / "post_acme_retainer.bin"), settings
    ) == ("Clients/Acme", False, False)
    assert evaluate_static_file_routing(str(tmp_path / "post_plain.bin"), settings) == (
        "Policies/Post85",
        False,
        False,
    )
    # Supported .txt defers when earlier KEYWORD_RULES entry ("bodyonly") fails filename match
    assert evaluate_static_file_routing(
        str(tmp_path / "note_receipt.txt"), settings
    ) == (None, False, True)
    # DropZone mode (defer_content_inspection=False) does not halt on unmatched content keyword
    assert evaluate_static_file_routing(
        str(tmp_path / "note_receipt.txt"),
        settings,
        defer_content_inspection=False,
    ) == ("Finance/Receipts", False, False)
    assert evaluate_static_file_routing(
        str(tmp_path / "Screenshot_2026-12-07.png"),
        settings,
        defer_content_inspection=False,
    ) == ("Screenshots", False, False)
    assert evaluate_static_file_routing(str(tmp_path / "bundle.zip"), settings) == (
        "Archives",
        False,
        False,
    )

    # Verify rejected target fallthrough in _evaluate_post_sensitivity_tiers and MetadataPass.run
    tier, tgt, rule_k, t_halt, t_defer = _evaluate_post_sensitivity_tiers(
        str(tmp_path / "rejected_vendor_receipt.bin"),
        "rejected_vendor_receipt.bin",
        settings,
        skip_empty_target=True,
        is_target_rejected=lambda cand: "blocked" in str(cand).lower(),
    )
    assert (tier, tgt, rule_k, t_halt, t_defer) == (
        "keyword",
        "Finance/Receipts",
        "receipt",
        False,
        False,
    )

    db = MagicMock()
    db.get_all_documents.return_value = [
        ("rejected_vendor_receipt.bin", "", "h_rej", "!Vendors/Blocked"),
    ]
    db.get_all_document_ratings.return_value = {}
    with patch(
        "smart_autosorter.core.metadata.get_file_hash", side_effect=lambda p: f"h_{p}"
    ):
        bypassed = MetadataPass.run(str(tmp_path), files, settings, db, None, None)

    # Both supported .txt and OCR-capable .png defer when earlier KEYWORD_RULES ("bodyonly") fails filename match
    assert set(bypassed) == set(files) - {
        "note_receipt.txt",
        "Screenshot_2026-12-07.png",
    }

    # Without active content/compliance barriers, Screenshot_*.png bypasses via screenshot extension category while plain .png does not
    (tmp_path / "plain_photo.png").write_bytes(b"sample")
    settings.POLICIES = []
    settings.KEYWORD_RULES = {}
    with patch(
        "smart_autosorter.core.metadata.get_file_hash", side_effect=lambda p: f"h_{p}"
    ):
        img_bypassed = MetadataPass.run(
            str(tmp_path),
            ["Screenshot_2026-12-07.png", "plain_photo.png"],
            settings,
            db,
            None,
            None,
        )
    assert img_bypassed == ["Screenshot_2026-12-07.png"]


def test_metadata_pass_reuses_single_os_stat_across_policy_tiers(tmp_path, monkeypatch):
    """Verify MetadataPass.run and _evaluate_metadata_policy_tier share one _LazyFileAttributes across pre/post metadata tiers."""
    import os

    import smart_autosorter.core.policy_engine as pe
    from smart_autosorter.config import AppSettings
    from smart_autosorter.core.metadata import _evaluate_metadata_policy_tier

    sample = tmp_path / "report.bin"
    sample.write_bytes(b"a" * 4096)

    pre_pols = [
        {
            "type": "size",
            "expression": "> 50MB",
            "target_path": "PreHuge",
            "priority": 95,
            "precedence": "pre_learned",
        },
        {
            "type": "age",
            "expression": "> 3650d",
            "target_path": "PreAncient",
            "priority": 90,
            "precedence": "pre_learned",
        },
    ]
    post_pols = [
        {
            "type": "size",
            "expression": "< 10B",
            "target_path": "PostTiny",
            "priority": 80,
            "precedence": "post_learned",
        },
        {
            "type": "size",
            "expression": ">= 1KB",
            "target_path": "PostMatched",
            "priority": 70,
            "precedence": "post_learned",
        },
    ]

    real_stat = os.stat
    stat_calls = 0

    def _counting_stat(path, *args, **kwargs):
        nonlocal stat_calls
        if str(path) == str(sample):
            stat_calls += 1
        return real_stat(path, *args, **kwargs)

    monkeypatch.setattr(pe.os, "stat", _counting_stat)

    # Direct _evaluate_metadata_policy_tier reuses one _LazyFileAttributes across rules in a tier
    matched, target, _action, halted, deferred = _evaluate_metadata_policy_tier(
        post_pols,
        str(sample),
        "[STATUS:UNSUPPORTED]",
        is_supported=False,
    )
    assert (matched, target, halted, deferred) == (True, "PostMatched", False, False)
    assert stat_calls == 1

    # MetadataPass.run reuses one _LazyFileAttributes across both pre_pols and post_pols
    stat_calls = 0
    seen_attrs_ids: list[int] = []
    orig_match_policy = pe.PolicyEngine.match_policy

    def _recording_match_policy(*args, **kwargs):
        attrs_arg = kwargs.get("_attrs")
        if attrs_arg is not None:
            seen_attrs_ids.append(id(attrs_arg))
        return orig_match_policy(*args, **kwargs)

    monkeypatch.setattr(pe.PolicyEngine, "match_policy", _recording_match_policy)

    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    settings.POLICIES = [*pre_pols, *post_pols]
    settings.LEARNED_RULES = {}
    settings.KEYWORD_RULES = {}
    settings.EXTENSION_CATEGORIES = {}

    db = MagicMock()
    db.get_all_documents.return_value = []
    db.get_all_document_ratings.return_value = {}

    with patch(
        "smart_autosorter.core.metadata.get_file_hash", side_effect=lambda p: f"h_{p}"
    ):
        bypassed = MetadataPass.run(
            str(tmp_path), ["report.bin"], settings, db, None, None
        )

    assert bypassed == ["report.bin"]
    assert len(seen_attrs_ids) == 4
    assert len(set(seen_attrs_ids)) == 1
    # 1 os.stat from MetadataPass.run's os.path.isfile guard + 1 shared across all 4 metadata rules
    assert stat_calls == 2


def test_snapshot_scoped_post_tier_rules_fallbacks():
    """Verify _snapshot_scoped_post_tier_rules preserves None, missing, and non-dict fallbacks."""
    from types import SimpleNamespace

    from smart_autosorter.core.metadata import (
        _evaluate_post_sensitivity_tiers,
        _snapshot_scoped_post_tier_rules,
    )

    assert _snapshot_scoped_post_tier_rules(None) is None

    empty_snap = _snapshot_scoped_post_tier_rules(SimpleNamespace())
    assert empty_snap is not None
    assert empty_snap.LEARNED_RULES == {}
    assert empty_snap.KEYWORD_RULES == {}
    assert empty_snap.EXTENSION_CATEGORIES == {}

    non_dict_snap = _snapshot_scoped_post_tier_rules(
        SimpleNamespace(
            LEARNED_RULES=None,
            KEYWORD_RULES=["not-a-dict"],
            EXTENSION_CATEGORIES="invalid",
        )
    )
    assert non_dict_snap is not None
    assert non_dict_snap.LEARNED_RULES is None
    assert non_dict_snap.KEYWORD_RULES == ["not-a-dict"]
    assert non_dict_snap.EXTENSION_CATEGORIES == "invalid"

    tier, target, payload, halted, deferred = _evaluate_post_sensitivity_tiers(
        "notes.zzz",
        "notes.zzz",
        non_dict_snap,
    )
    assert (tier, target, payload, halted, deferred) == (None, None, None, False, False)


def test_metadata_pass_caches_scoped_rule_snapshots_per_root(tmp_path, monkeypatch):
    """Verify MetadataPass.run resolves scoped rule tables and deep-copies EXTENSION_CATEGORIES once per unique root."""
    import smart_autosorter.core.rule_scopes as rs
    from smart_autosorter.config import AppSettings
    from smart_autosorter.core.rule_scopes import ScopedSettingsView

    root_a = tmp_path / "root_a"
    root_b = tmp_path / "root_b"
    root_a.mkdir()
    root_b.mkdir()

    items_single_root: list[str] = []
    items_multi_root: list[str] = []
    for i in range(6):
        fa = root_a / f"unmatched_a_{i}.zzz"
        fb = root_b / f"unmatched_b_{i}.zzz"
        fa.write_bytes(b"a")
        fb.write_bytes(b"b")
        items_single_root.append(fa.name)
        items_multi_root.append(f"{root_a}::{fa.name}")
        items_multi_root.append(f"{root_b}::{fb.name}")

    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    settings.POLICIES = []
    settings.LEARNED_RULES = {"alpha": "LearnedA"}
    settings.KEYWORD_RULES = {"beta": "KeywordB"}
    settings.EXTENSION_CATEGORIES = {"CustomExt": [".custom"]}
    settings.FOLDER_RULE_SCOPES = {}

    db = MagicMock()
    db.get_all_document_metadata.return_value = []
    db.get_all_documents.return_value = []
    db.get_all_document_ratings.return_value = {}

    read_tables: list[str] = []
    deepcopy_calls = 0
    orig_read = ScopedSettingsView._read_scoped_rule_table
    orig_deepcopy = rs.copy.deepcopy

    def _counting_read(self, name: str):
        read_tables.append(name)
        return orig_read(self, name)

    def _counting_deepcopy(obj, memo=None):
        nonlocal deepcopy_calls
        deepcopy_calls += 1
        return orig_deepcopy(obj, memo)

    monkeypatch.setattr(ScopedSettingsView, "_read_scoped_rule_table", _counting_read)
    monkeypatch.setattr(rs.copy, "deepcopy", _counting_deepcopy)

    # Single root with 6 files: at most 4 table reads and 1 deepcopy
    MetadataPass.run(str(root_a), items_single_root, settings, db, None, None)
    assert len(read_tables) == 4
    assert set(read_tables) == {
        "POLICIES",
        "LEARNED_RULES",
        "KEYWORD_RULES",
        "EXTENSION_CATEGORIES",
    }
    assert deepcopy_calls == 1

    # Two unique roots with 6 files each (12 files total): at most 8 table reads and 2 deepcopies
    read_tables.clear()
    deepcopy_calls = 0
    MetadataPass.run(
        str(root_a),
        items_multi_root,
        settings,
        db,
        None,
        None,
        source_dirs=[str(root_a), str(root_b)],
    )
    assert len(read_tables) == 8
    assert deepcopy_calls == 2


def test_metadata_pass_scoped_snapshot_equivalence_and_freshness(tmp_path):
    """Verify scoped snapshot routing matches live ScopedSettingsView precedence across roots and reflects later edits."""
    from smart_autosorter.config import AppSettings
    from smart_autosorter.core.metadata import (
        _evaluate_post_sensitivity_tiers,
        _snapshot_scoped_post_tier_rules,
    )
    from smart_autosorter.core.rule_scopes import (
        normalize_folder_scope_key,
        resolve_scoped_settings,
    )

    root_a = tmp_path / "root_a"
    root_b = tmp_path / "root_b"
    root_a.mkdir()
    root_b.mkdir()

    # Supported (.txt) files only bypass on rule match; unsupported (.exta) tests extension categories
    files_spec = [
        "learned_match.txt",  # hits LEARNED_RULES (overridden in root_a, disabled in root_b)
        "policy_match.txt",  # hits post-learned POLICY (precedes KEYWORD_RULES)
        "kw_match.txt",  # hits KEYWORD_RULES (disabled in root_a, active in root_b)
        "ext_match.exta",  # hits EXTENSION_CATEGORIES (overridden in root_a, global in root_b)
    ]
    items: list[str] = []
    for root in (root_a, root_b):
        for fname in files_spec:
            (root / fname).write_bytes(b"payload")
            items.append(f"{root}::{fname}")

    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    settings.LEARNED_RULES = {"learned_match": "GlobalLearned"}
    settings.POLICIES = [
        {
            "type": "pattern",
            "expression": "*policy_match*",
            "target_path": "GlobalPostPolicy",
            "priority": 70,
            "precedence": "post_learned",
        }
    ]
    settings.KEYWORD_RULES = {
        "kw_match": "GlobalKeyword",
        "policy_match": "KeywordLowerThanPolicy",
    }
    settings.EXTENSION_CATEGORIES = {"GlobalExt": [".exta"]}
    settings.FOLDER_RULE_SCOPES = {
        normalize_folder_scope_key(str(root_a)): {
            "LEARNED_RULES": {"learned_match": "RootALearned"},
            "DISABLED_KEYWORD_RULES": {"kw_match": "GlobalKeyword"},
            "DISABLED_EXTENSION_CATEGORIES": {"GlobalExt": [".exta"]},
            "EXTENSION_CATEGORIES": {"RootAExt": [".exta"]},
        },
        normalize_folder_scope_key(str(root_b)): {
            "DISABLED_LEARNED_RULES": {"learned_match": "GlobalLearned"},
        },
    }

    # Direct equivalence between live ScopedSettingsView and _snapshot_scoped_post_tier_rules
    for root in (root_a, root_b):
        live_view = resolve_scoped_settings(
            settings, str(root), fallback_to_global=True
        )
        snap = _snapshot_scoped_post_tier_rules(live_view)
        for fname in files_spec:
            fpath = str(root / fname)
            live_res = _evaluate_post_sensitivity_tiers(fpath, fname.lower(), live_view)
            snap_res = _evaluate_post_sensitivity_tiers(fpath, fname.lower(), snap)
            assert snap_res == live_res

    db = MagicMock()
    db.get_all_document_metadata.return_value = []
    db.get_all_documents.return_value = []
    db.get_all_document_ratings.return_value = {}

    with patch(
        "smart_autosorter.core.metadata.get_file_hash", side_effect=lambda p: f"h_{p}"
    ):
        bypassed = MetadataPass.run(
            str(root_a),
            items,
            settings,
            db,
            None,
            None,
            source_dirs=[str(root_a), str(root_b)],
        )

    assert set(bypassed) == {
        f"{root_a}::learned_match.txt",
        f"{root_a}::policy_match.txt",
        f"{root_a}::ext_match.exta",
        f"{root_b}::policy_match.txt",
        f"{root_b}::kw_match.txt",
        f"{root_b}::ext_match.exta",
    }
    # root_a disabled kw_match and root_b disabled learned_match
    assert f"{root_a}::kw_match.txt" not in bypassed
    assert f"{root_b}::learned_match.txt" not in bypassed
    # ext_match.exta matched EXTENSION_CATEGORIES in both roots so no unsupported upsert occurred
    db.upsert_documents.assert_not_called()

    # Verify later settings edits are observed on a subsequent MetadataPass.run call
    settings.KEYWORD_RULES = {
        "learned_match": "FallbackKeyword",
        "kw_match": "GlobalKeyword",
        "policy_match": "KeywordLowerThanPolicy",
    }
    with patch(
        "smart_autosorter.core.metadata.get_file_hash", side_effect=lambda p: f"h_{p}"
    ):
        bypassed_after_edit = MetadataPass.run(
            str(root_b),
            ["learned_match.txt"],
            settings,
            db,
            None,
            None,
        )
    assert bypassed_after_edit == ["learned_match.txt"]
