"""Unit, parity, and regression tests for CompiledPolicyRule and CompiledPolicySet."""

import dataclasses
import datetime
import json
import os
import sqlite3
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from smart_autosorter.config import PolicyRule
from smart_autosorter.core.analyzer import IncrementalAnalyzer
from smart_autosorter.core.history import HistoryManager
from smart_autosorter.core.metadata import MetadataPass, _evaluate_metadata_policy_tier
from smart_autosorter.core.policy_engine import (
    CompiledPolicyRule,
    CompiledPolicySet,
    PolicyEngine,
    PolicyEvaluationResult,
    _LazyFileAttributes,
)
from tests.synthetic_secrets import make_stripe_key


class _SpyLazyAttrs(_LazyFileAttributes):
    """Spy subclass tracking os.stat and EXIF extraction calls."""

    def __init__(self, disk_path: str | None) -> None:
        super().__init__(disk_path)
        self.stat_calls = 0
        self.exif_calls = 0

    def get_stat(self):
        self.stat_calls += 1
        return super().get_stat()

    def get_embedded_date(self):
        self.exif_calls += 1
        return super().get_embedded_date()


def test_compiled_policy_immutability_and_raw_dict_isolation() -> None:
    """CompiledPolicyRule and CompiledPolicySet are immutable and isolated from raw dict mutations."""
    raw_rule: dict = {
        "type": "pattern",
        "expression": "invoice",
        "match_mode": "all",
        "conditions": [
            {"field": "name", "operator": "contains", "value": "invoice"},
            {"field": "extension", "operator": "equals", "value": ".pdf"},
        ],
        "target_path": "Finance/Invoices",
        "priority": 85,
        "halting": False,
        "enabled": True,
    }
    compiled_rule = PolicyEngine.compile_rule(raw_rule)
    assert isinstance(compiled_rule, CompiledPolicyRule)
    assert PolicyEngine.compile_rule(compiled_rule) is compiled_rule
    assert compiled_rule.raw_rule is raw_rule

    compiled_set = PolicyEngine.compile_policies([raw_rule])
    assert isinstance(compiled_set, CompiledPolicySet)
    assert PolicyEngine.compile_policies(compiled_set) is compiled_set
    assert len(compiled_set) == 1
    assert bool(compiled_set) is True
    assert compiled_set[0] is compiled_set.rules[0]

    with pytest.raises(dataclasses.FrozenInstanceError):
        setattr(compiled_rule, "enabled", False)
    with pytest.raises(dataclasses.FrozenInstanceError):
        setattr(compiled_set, "is_sorted", False)

    # Mutate original dict after compilation; compiled rule matching must not change.
    raw_rule["conditions"][0]["value"] = "something_completely_different"
    raw_rule["enabled"] = False
    assert (
        PolicyEngine.match_policy(
            compiled_rule, "Q1_Invoice.pdf", "", "[STATUS:STATIC]"
        )
        is True
    )
    assert compiled_rule.enabled is True


def test_compiled_rule_parity_across_simple_and_compound_rules(tmp_path: Path) -> None:
    """Compiled rules match raw rules identically across all rule types and compound trees."""
    now = datetime.datetime(2026, 6, 15, 12, 0, 0)
    big_old_pdf = tmp_path / "Invoice_2025_Secret.pdf"
    big_old_pdf.write_bytes(b"x" * 4096)
    old_ts = datetime.datetime(2025, 11, 1, 9, 0, 0).timestamp()
    os.utime(big_old_pdf, (old_ts, old_ts))

    small_txt = tmp_path / "notes.txt"
    small_txt.write_text("short memo", encoding="utf-8")
    recent_ts = datetime.datetime(2026, 6, 14, 12, 0, 0).timestamp()
    os.utime(small_txt, (recent_ts, recent_ts))

    rules: list[dict] = [
        {
            "type": "pattern",
            "expression": "*.pdf",
            "target_path": "PDFs",
            "priority": 50,
        },
        {
            "type": "pattern",
            "expression": ".PDF",
            "case_sensitive": True,
            "target_path": "CapsPDF",
            "priority": 50,
        },
        {
            "type": "pattern",
            "expression": "Invoice",
            "case_sensitive": True,
            "target_path": "Inv",
            "priority": 50,
        },
        {
            "type": "pattern",
            "expression": r"^Invoice_\d{4}",
            "regex": True,
            "target_path": "ReInv",
            "priority": 50,
        },
        {
            "type": "pattern",
            "expression": "   ",
            "regex": True,
            "target_path": "Empty",
            "priority": 50,
        },
        {
            "type": "keyword",
            "expression": "confidential",
            "target_path": "Conf",
            "priority": 60,
        },
        {
            "type": "keyword",
            "expression": "confidential",
            "negate": True,
            "target_path": "NonConf",
            "priority": 60,
        },
        {
            "type": "override",
            "expression": "finance/2025",
            "target_path": "Override",
            "priority": 70,
        },
        {
            "type": "override",
            "expression": r"finance/\d{4}",
            "regex": True,
            "target_path": "OverrideRe",
            "priority": 70,
        },
        {
            "type": "unarchive",
            "expression": "*.zip",
            "action": "unarchive",
            "priority": 80,
        },
        {"type": "duplicate", "expression": "*", "action": "trash", "priority": 75},
        {
            "type": "duplicate",
            "expression": "Invoice",
            "action": "trash",
            "priority": 75,
        },
        {
            "type": "secret",
            "expression": "secret",
            "action": "quarantine",
            "priority": 95,
        },
        {"type": "size", "expression": "> 2KB", "target_path": "Big", "priority": 65},
        {
            "type": "size",
            "expression": "not-a-size",
            "target_path": "BadSize",
            "priority": 65,
        },
        {"type": "age", "expression": "> 30d", "target_path": "Old", "priority": 65},
        {
            "type": "modified_date",
            "expression": "< 2026-01-01",
            "target_path": "OldMod",
            "priority": 65,
        },
        {
            "type": "pattern",
            "expression": "compound_text_and_meta",
            "match_mode": "all",
            "conditions": [
                {"field": "extension", "operator": "regex", "value": r"\.pdf$"},
                {"field": "name", "operator": "glob", "value": "invoice_*"},
                {
                    "match_mode": "any",
                    "conditions": [
                        {"field": "size", "operator": "metadata", "value": "> 2KB"},
                        {"field": "age", "operator": "metadata", "value": "> 365d"},
                    ],
                },
                {
                    "field": "modified_date",
                    "operator": "metadata",
                    "value": ">= 2026-01-01",
                    "negate": True,
                },
            ],
            "target_path": "Archive/LargeOldPDFs",
            "priority": 85,
        },
        {
            "type": "pattern",
            "expression": "compound_content_negated",
            "match_mode": "none",
            "conditions": [
                {"field": "content", "operator": "contains", "value": "confidential"},
                {"field": "any_text", "operator": "starts_with", "value": "secret"},
            ],
            "target_path": "Public",
            "priority": 80,
        },
        {
            "type": "pattern",
            "expression": "ext_ops",
            "match_mode": "any",
            "conditions": [
                {"field": "extension", "operator": "glob", "value": "*.pd?"},
                {"field": "extension", "operator": "starts_with", "value": ".tx"},
                {"field": "extension", "operator": "ends_with", "value": "df"},
            ],
            "target_path": "ExtMatch",
            "priority": 40,
        },
    ]

    cases = [
        (
            f"root::finance/2025/{big_old_pdf.name}",
            f"This document is CONFIDENTIAL and contains {make_stripe_key('123456789012345678901234')}",
            None,
            str(big_old_pdf),
            True,
        ),
        (
            f"root::finance/2025/{big_old_pdf.name}",
            "",
            "[STATUS:STATIC]",
            str(big_old_pdf),
            False,
        ),
        (
            str(small_txt),
            "plain notes without keywords",
            None,
            str(small_txt),
            False,
        ),
        (
            str(small_txt),
            "",
            "[STATUS:UNSUPPORTED]",
            str(small_txt),
            False,
        ),
    ]

    for raw in rules:
        compiled = PolicyEngine.compile_rule(raw)
        assert PolicyEngine.rule_inspects_content(
            compiled
        ) is PolicyEngine.rule_inspects_content(raw)
        for fp, doc_text, status, abs_fp, is_dup in cases:
            raw_hit = PolicyEngine.match_policy(
                raw,
                fp,
                doc_text,
                status,
                abs_file_path=abs_fp,
                now=now,
                is_duplicate=is_dup,
            )
            comp_hit = PolicyEngine.match_policy(
                compiled,
                fp,
                doc_text,
                status,
                abs_file_path=abs_fp,
                now=now,
                is_duplicate=is_dup,
            )
            assert comp_hit is raw_hit, (
                f"Parity mismatch for rule {raw!r} on {fp!r} ({status!r})"
            )

            raw_exp = PolicyEngine.explain_policy(
                raw,
                fp,
                doc_text,
                status,
                abs_file_path=abs_fp,
                now=now,
                is_duplicate=is_dup,
            )
            comp_exp = PolicyEngine.explain_policy(
                compiled,
                fp,
                doc_text,
                status,
                abs_file_path=abs_fp,
                now=now,
                is_duplicate=is_dup,
            )
            assert comp_exp.to_dict() == raw_exp.to_dict()


def test_compiled_compound_metadata_lazy_short_circuit(tmp_path: Path) -> None:
    """Failing earlier text clause in a compiled compound rule must not trigger stat or EXIF."""
    now = datetime.datetime(2026, 6, 15, 12, 0, 0)
    txt_file = tmp_path / "memo.txt"
    txt_file.write_text("hello", encoding="utf-8")
    pdf_file = tmp_path / "invoice.pdf"
    pdf_file.write_bytes(b"x" * 4096)

    compiled_rule = PolicyEngine.compile_rule(
        {
            "type": "pattern",
            "expression": "pdf + size + exif",
            "match_mode": "all",
            "conditions": [
                {"field": "extension", "operator": "equals", "value": "pdf"},
                {"field": "size", "operator": "metadata", "value": "> 1KB"},
                {"field": "exif_date", "operator": "metadata", "value": "2025"},
            ],
            "target_path": "Archive",
            "priority": 75,
        }
    )

    spy_skip = _SpyLazyAttrs(str(txt_file))
    assert (
        PolicyEngine.match_policy(
            compiled_rule,
            "memo.txt",
            "",
            None,
            abs_file_path=str(txt_file),
            now=now,
            _attrs=spy_skip,
        )
        is False
    )
    assert spy_skip.stat_calls == 0
    assert spy_skip.exif_calls == 0

    spy_hit = _SpyLazyAttrs(str(pdf_file))
    PolicyEngine.match_policy(
        compiled_rule,
        "invoice.pdf",
        "",
        None,
        abs_file_path=str(pdf_file),
        now=now,
        _attrs=spy_hit,
    )
    assert spy_hit.stat_calls >= 1


def test_evaluate_policies_parity_halt_defer_and_extra_fields(tmp_path: Path) -> None:
    """CompiledPolicySet matches raw policies on halt, static defer, disabled rules, and result extras."""
    sample_pdf = tmp_path / "report_2026.pdf"
    sample_pdf.write_bytes(b"a" * 2048)

    raw_dict_rules: list[dict] = [
        {
            "type": "pattern",
            "expression": "(a+)+$",  # Invalid ReDoS regex, but disabled -> must be skipped safely
            "regex": True,
            "enabled": False,
            "priority": 100,
            "target_path": "Disabled",
        },
        {
            "type": "keyword",
            "expression": "secret_body_token",
            "target_path": "Sensitive",
            "priority": 90,
            "halting": False,
        },
        {
            "type": "pattern",
            "expression": "*.pdf",
            "target_path": "PDFs",
            "priority": 50,
            "rename_pattern": "{date}_{stem}{ext}",
            "post_unarchive_action": "archive",
            "custom_extra": "kept_verbatim",
        },
    ]
    compiled_set = PolicyEngine.compile_policies(raw_dict_rules)

    # 1. Static pass: unmatched content-inspecting rule at priority 90 halts fallback
    raw_out = PolicyEngine.evaluate_policies(
        "report_2026.pdf",
        "",
        "[STATUS:STATIC]",
        raw_dict_rules,
        return_halting=True,
        abs_file_path=str(sample_pdf),
    )
    comp_out = PolicyEngine.evaluate_policies(
        "report_2026.pdf",
        "",
        "[STATUS:STATIC]",
        compiled_set,
        return_halting=True,
        abs_file_path=str(sample_pdf),
    )
    assert isinstance(raw_out, tuple) and isinstance(comp_out, tuple)
    raw_res, raw_halt = raw_out
    comp_res, comp_halt = comp_out
    assert comp_res is None and raw_res is None
    assert comp_halt is True and raw_halt is True

    # 2. Extracted text pass without keyword: matches priority-50 pattern rule with identical extra keys
    raw_out2 = PolicyEngine.evaluate_policies(
        "report_2026.pdf",
        "quarterly summary",
        None,
        raw_dict_rules,
        return_halting=True,
        abs_file_path=str(sample_pdf),
    )
    comp_out2 = PolicyEngine.evaluate_policies(
        "report_2026.pdf",
        "quarterly summary",
        None,
        compiled_set,
        return_halting=True,
        abs_file_path=str(sample_pdf),
    )
    assert isinstance(raw_out2, tuple) and isinstance(comp_out2, tuple)
    raw_res2, raw_halt2 = raw_out2
    comp_res2, comp_halt2 = comp_out2
    assert isinstance(raw_res2, PolicyEvaluationResult)
    assert isinstance(comp_res2, PolicyEvaluationResult)
    assert comp_halt2 is raw_halt2 is False
    assert comp_res2.model_dump() == raw_res2.model_dump()
    assert comp_res2["custom_extra"] == "kept_verbatim"
    assert comp_res2["post_unarchive_action"] == "archive"
    assert comp_res2.rename_pattern == "{date}_{stem}{ext}"

    # 3. Pydantic PolicyRule model parity
    model_rule = PolicyRule(
        type="pattern",
        expression="*.pdf",
        target_path="ModelPDFs",
        priority=60,
        rename_pattern="{stem}_renamed{ext}",
    )
    compiled_model_set = PolicyEngine.compile_policies([model_rule])
    raw_m = PolicyEngine.evaluate_policies(
        "report_2026.pdf",
        "",
        "[STATUS:STATIC]",
        [model_rule],
        abs_file_path=str(sample_pdf),
    )
    comp_m = PolicyEngine.evaluate_policies(
        "report_2026.pdf",
        "",
        "[STATUS:STATIC]",
        compiled_model_set,
        abs_file_path=str(sample_pdf),
    )
    assert isinstance(raw_m, PolicyEvaluationResult)
    assert isinstance(comp_m, PolicyEvaluationResult)
    assert comp_m.model_dump() == raw_m.model_dump()


def test_regression_no_per_file_json_dumps_or_condition_walks(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """CompiledPolicySet evaluation and MetadataPass.run must never call json.dumps or _conditions_inspect_content per file."""
    compound_rules = [
        {
            "type": "pattern",
            "expression": f"rule_{idx}",
            "match_mode": "all",
            "conditions": [
                {"field": "extension", "operator": "equals", "value": "pdf"},
                {"field": "name", "operator": "contains", "value": f"token_{idx}"},
            ],
            "target_path": f"Folder_{idx}",
            "priority": 80 - idx,
            "enabled": True,
        }
        for idx in range(15)
    ]

    json_dumps_calls = 0
    inspect_content_calls = 0
    rule_inspect_calls = 0

    orig_json_dumps = json.dumps
    orig_cond_inspect = getattr(PolicyEngine._conditions_inspect_content, "__func__")
    orig_rule_inspect = getattr(PolicyEngine.rule_inspects_content, "__func__")

    def _spy_json_dumps(*args, **kwargs):
        nonlocal json_dumps_calls
        json_dumps_calls += 1
        return orig_json_dumps(*args, **kwargs)

    def _spy_cond_inspect(cls, *args, **kwargs):
        nonlocal inspect_content_calls
        inspect_content_calls += 1
        return orig_cond_inspect(cls, *args, **kwargs)

    def _spy_rule_inspect(cls, *args, **kwargs):
        nonlocal rule_inspect_calls
        rule_inspect_calls += 1
        return orig_rule_inspect(cls, *args, **kwargs)

    compiled_set = PolicyEngine.compile_policies(compound_rules)

    monkeypatch.setattr(json, "dumps", _spy_json_dumps)
    monkeypatch.setattr(
        PolicyEngine, "_conditions_inspect_content", classmethod(_spy_cond_inspect)
    )
    monkeypatch.setattr(
        PolicyEngine, "rule_inspects_content", classmethod(_spy_rule_inspect)
    )

    # Evaluate 100 files across 15 compound rules in static and text passes
    for i in range(100):
        PolicyEngine.evaluate_policies(
            f"doc_{i}.pdf",
            "",
            "[STATUS:STATIC]",
            compiled_set,
            return_halting=True,
        )
        PolicyEngine.evaluate_policies(
            f"doc_{i}.pdf",
            "extracted body text",
            None,
            compiled_set,
            return_halting=True,
        )

    assert json_dumps_calls == 0
    assert inspect_content_calls == 0
    assert rule_inspect_calls == 0

    # Also verify _evaluate_metadata_policy_tier and MetadataPass.run do zero per-file calls
    file_paths: list[str] = []
    for i in range(10):
        f = tmp_path / f"sample_{i}.pdf"
        f.write_bytes(b"%PDF-1.4\n")
        file_paths.append(f.name)

    for fn in file_paths:
        _evaluate_metadata_policy_tier(
            compiled_set,
            str(tmp_path / fn),
            "[STATUS:STATIC]",
            is_supported=True,
        )

    settings = SimpleNamespace(
        POLICIES=compound_rules,
        LEARNED_RULES={},
        KEYWORD_RULES={},
        EXTENSION_CATEGORIES={},
        AUTO_QUARANTINE_RATINGS=[],
        RULE_SCOPES={},
    )
    MetadataPass.run(
        str(tmp_path),
        file_paths,
        settings=settings,
        db=None,
    )

    assert json_dumps_calls == 0
    assert inspect_content_calls == 0
    assert rule_inspect_calls == 0


def test_history_pruning_compiles_retention_rules_once(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """HistoryManager._prune_snapshots compiles retain/archive rules once per prune pass."""
    db_path = tmp_path / "history.db"
    conn = sqlite3.connect(str(db_path))
    conn.execute(
        "CREATE TABLE sessions (session_id TEXT PRIMARY KEY, timestamp REAL, base_dir TEXT, status TEXT)"
    )
    conn.execute("CREATE TABLE moves (session_id TEXT, src TEXT, dst TEXT)")
    for legacy_tbl in (
        "snapshot_files",
        "snapshot_cache",
        "snapshot_documents",
        "step_ledger",
    ):
        conn.execute(f"CREATE TABLE {legacy_tbl} (session_id TEXT)")

    old_ts = time.time() - (60 * 86400.0)
    for idx in range(4):
        sid = f"old-session-{idx}"
        conn.execute(
            "INSERT INTO sessions VALUES (?, ?, ?, 'completed')",
            (sid, old_ts, str(tmp_path)),
        )
        fname = "keep_me.pdf" if idx == 1 else f"drop_{idx}.txt"
        conn.execute(
            "INSERT INTO moves VALUES (?, ?, ?)",
            (sid, str(tmp_path / fname), str(tmp_path / "Sorted" / fname)),
        )
    conn.commit()

    policies = [
        {
            "type": "pattern",
            "expression": "keep_me.pdf",
            "action": "retain",
            "match_mode": "all",
            "conditions": [
                {"field": "name", "operator": "contains", "value": "keep_me"}
            ],
        },
        {
            "type": "pattern",
            "expression": "*.bak",
            "action": "archive",
        },
        {
            "type": "pattern",
            "expression": "*.tmp",
            "action": "trash",  # Not retain/archive -> should not be compiled
        },
    ]

    compile_calls = 0
    orig_compile_rule = getattr(PolicyEngine.compile_rule, "__func__")

    def _spy_compile_rule(cls, rule):
        nonlocal compile_calls
        compile_calls += 1
        return orig_compile_rule(cls, rule)

    monkeypatch.setattr(PolicyEngine, "compile_rule", classmethod(_spy_compile_rule))

    hm = HistoryManager.__new__(HistoryManager)
    hm.db_path = str(db_path)
    hm._prune_snapshots(conn, retention_days=30, policies=policies)
    conn.commit()

    remaining = {
        row[0] for row in conn.execute("SELECT session_id FROM sessions").fetchall()
    }
    conn.close()

    assert remaining == {"old-session-1"}
    # Only the 2 retain/archive rules were compiled, once each across all 4 sessions and 8 paths
    assert compile_calls == 2


def test_lazy_file_attributes_reuses_eval_context() -> None:
    """_LazyFileAttributes.get_eval_context caches parsed path fields per file."""
    attrs = _LazyFileAttributes("/tmp/example/Invoice_2026.PDF")
    doc_text = "Quarterly Invoice Body"
    ctx1 = attrs.get_eval_context("root::sub/Invoice_2026.PDF", doc_text, None)
    ctx2 = attrs.get_eval_context("root::sub/Invoice_2026.PDF", doc_text, None)
    assert ctx1 is ctx2
    assert ctx1.basename_raw == "Invoice_2026.PDF"
    assert ctx1.fn_only == "invoice_2026.pdf"
    assert ctx1.ext_bare == "PDF"
    assert ctx1.ext_bare_lower == "pdf"
    assert ctx1.path_norm == "sub/Invoice_2026.PDF"
    assert ctx1.full_path_norm == "root::sub/Invoice_2026.PDF"


def test_analyzer_generate_sorting_plan_compiles_tiers_once(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """IncrementalAnalyzer.generate_sorting_plan compiles pre/post tiers once per scope."""
    policies = [
        {
            "type": "pattern",
            "expression": "invoice_compound",
            "match_mode": "all",
            "conditions": [
                {"field": "extension", "operator": "equals", "value": "pdf"},
                {"field": "name", "operator": "contains", "value": "invoice"},
            ],
            "target_path": "Finance/Invoices",
            "priority": 95,
        },
        {
            "type": "pattern",
            "expression": "notes_compound",
            "match_mode": "all",
            "conditions": [
                {"field": "extension", "operator": "equals", "value": "txt"},
                {"field": "content", "operator": "contains", "value": "meeting"},
            ],
            "target_path": "Notes/Meetings",
            "priority": 40,
        },
    ]

    docs = []
    for i in range(6):
        inv = tmp_path / f"invoice_{i}.pdf"
        inv.write_bytes(b"%PDF-1.4\n")
        docs.append((inv.name, "invoice body", f"h_inv_{i}", None))
        note = tmp_path / f"note_{i}.txt"
        note.write_text("meeting agenda", encoding="utf-8")
        docs.append((note.name, "meeting agenda", f"h_note_{i}", None))

    settings = SimpleNamespace(
        POLICIES=policies,
        LEARNED_RULES={},
        KEYWORD_RULES={},
        EXTENSION_CATEGORIES={},
        AUTO_QUARANTINE_RATINGS=[],
        RULE_SCOPES={},
        DUPLICATE_ACTION="off",
        DETECT_ORIGINAL_BY="first_seen",
        QUARANTINE_DIR_NAME="_Compliance_Quarantine",
    )

    class _StubDB:
        def get_all_documents(self, base_dir, *args, **kwargs):
            return list(docs)

        def get_all_document_ratings(self, base_dir):
            return {}

        def get_user_verified_target_names(self, base_dir, source_dirs=None):
            return {}

        def get_model_metadata(self, key: str):
            return None

        def set_model_metadata(self, key: str, value: str):
            return None

    compile_policies_calls = 0
    orig_compile_policies = getattr(PolicyEngine.compile_policies, "__func__")

    def _spy_compile_policies(cls, *args, **kwargs):
        nonlocal compile_policies_calls
        compile_policies_calls += 1
        return orig_compile_policies(cls, *args, **kwargs)

    monkeypatch.setattr(
        PolicyEngine, "compile_policies", classmethod(_spy_compile_policies)
    )

    analyzer = IncrementalAnalyzer(max_folders=5, stop_words=set(), db=_StubDB())
    plan = analyzer.generate_sorting_plan(str(tmp_path), runtime_settings=settings)

    # 2 tiers (pre + post) compiled once for the single root scope across all 12 documents
    assert compile_policies_calls == 2
    assert "Finance" in plan and "Invoices" in plan["Finance"]
    assert "Notes" in plan and "Meetings" in plan["Notes"]
    for i in range(6):
        assert f"invoice_{i}.pdf" in plan["Finance"]["Invoices"]
        assert f"note_{i}.txt" in plan["Notes"]["Meetings"]
