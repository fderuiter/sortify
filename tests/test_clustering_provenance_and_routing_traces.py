"""Unit and async TUI tests for clustering provenance and inline routing traces."""

from __future__ import annotations

from typing import Any
from unittest.mock import patch

import pytest
from textual.widgets import Select, Static, Tree

from app.config import AppSettings
from app.core.analyzer import _validate_sorting_plan_nodes
from app.core.analyzer_strategies import (
    GenerativeNamingStrategy,
    RecursiveKMeansStrategy,
)
from app.core.domain_contracts import SortingPlanNodeModel
from app.core.metadata import (
    FileRoutingExplanation,
    NonRulePlacementSummary,
    PolicyClauseTrace,
    RuleMatchCandidate,
    explain_file_routing,
)
from app.ui.markup_utils import (
    format_clustering_backend_label,
    format_file_inspector_lines,
    format_routing_explanation_lines,
)
from app.ui.modals.rules import ActiveRuleManagerModal
from app.ui.tui import AutoSorterTUI
from tests.conftest import settle_tui

pytestmark = pytest.mark.xdist_group(name="tui_tree_filters")


def _collect_leaf_dicts(plan: Any) -> dict[str, dict[str, Any]]:
    """Recursively collect file leaf dicts from a plan or SortingPlan."""
    raw = plan.plan if hasattr(plan, "plan") and isinstance(plan.plan, dict) else plan
    leaves: dict[str, dict[str, Any]] = {}
    if not isinstance(raw, dict):
        return leaves
    for k, v in raw.items():
        model_dump = getattr(v, "model_dump", None)
        if callable(model_dump):
            d = dict(model_dump(by_alias=True, exclude_none=True))
            if d.get("__type__") == "file" or d.get("routed_by"):
                leaves[k] = d
            else:
                leaves.update(_collect_leaf_dicts(d))
        elif isinstance(v, dict):
            if v.get("__type__") == "file" or v.get("routed_by"):
                leaves[k] = v
            else:
                leaves.update(_collect_leaf_dicts(v))
    return leaves


# ---------------------------------------------------------------------------
# 1. Clustering provenance & domain contract tests
# ---------------------------------------------------------------------------


def test_recursive_kmeans_records_onnx_and_missing_vector_provenance():
    """Dense pre_fetched_vectors tag leaves with onnx_embeddings and flag missing vectors."""
    strat = RecursiveKMeansStrategy()
    strat.run_in_subprocess = False
    filenames = ["a.txt", "b.txt", "c.txt", "d.txt"]
    docs = [
        "budget forecast quarterly revenue",
        "budget quarterly expense ledger",
        "gardening soil compost tomato",
        "gardening seeds fertilizer mulch",
    ]
    vectors: list[list[float] | None] = [
        [1.0, 0.0, 0.0, 0.0],
        [0.95, 0.05, 0.0, 0.0],
        [0.0, 0.0, 1.0, 0.0],
        None,
    ]
    plan, _err = strat.generate_plan(
        filenames,
        docs,
        max_folders=2,
        stop_words=set(),
        max_depth=2,
        pre_fetched_vectors=vectors,
    )
    leaves = _collect_leaf_dicts(plan)
    assert set(leaves.keys()) == set(filenames)
    for fname in ("a.txt", "b.txt", "c.txt"):
        assert leaves[fname]["clustering_backend"] == "onnx_embeddings"
        assert leaves[fname].get("fallback_reason") is None
    assert leaves["d.txt"]["clustering_backend"] == "onnx_embeddings"
    assert "Missing embedding vector" in str(leaves["d.txt"].get("fallback_reason", ""))


def test_recursive_kmeans_records_tfidf_fallback_provenance():
    """Absent or all-None vectors tag leaves with tfidf_fallback and a fallback_reason."""
    strat = RecursiveKMeansStrategy()
    strat.run_in_subprocess = False
    filenames = ["a.txt", "b.txt", "c.txt", "d.txt"]
    docs = [
        "budget forecast quarterly revenue",
        "budget quarterly expense ledger",
        "gardening soil compost tomato",
        "gardening seeds fertilizer mulch",
    ]
    plan, _err = strat.generate_plan(
        filenames,
        docs,
        max_folders=2,
        stop_words=set(),
        max_depth=2,
        pre_fetched_vectors=None,
    )
    leaves = _collect_leaf_dicts(plan)
    assert set(leaves.keys()) == set(filenames)
    for fname in filenames:
        assert leaves[fname]["clustering_backend"] == "tfidf_fallback"
        assert leaves[fname].get("fallback_reason")


def test_generative_strategy_propagates_degraded_fallback_reason():
    """GenerativeNamingStrategy._record_degraded_fallback propagates into leaf metadata."""
    strat = GenerativeNamingStrategy(model_path="/nonexistent/missing_model.gguf")
    strat.run_in_subprocess = False
    strat.threshold = 0.0
    filenames = ["doc1.txt", "doc2.txt", "doc3.txt", "doc4.txt"]
    docs = [
        "quarterly invoice ledger accounting",
        "quarterly invoice payment ledger",
        "garden botany flower seeds",
        "garden compost soil seeds",
    ]
    plan, _err = strat.generate_plan(
        filenames,
        docs,
        max_folders=2,
        stop_words=set(),
        max_depth=2,
        pre_fetched_vectors=None,
    )
    leaves = _collect_leaf_dicts(plan)
    assert set(leaves.keys()) == set(filenames)
    for fname in filenames:
        assert leaves[fname]["clustering_backend"] == "tfidf_fallback"
        reason = str(leaves[fname].get("fallback_reason") or "")
        assert "missing_model.gguf" in reason or "not configured" in reason.lower()


def test_sorting_plan_node_model_backward_compatibility_and_validation():
    """SortingPlanNodeModel accepts legacy payloads without provenance and preserves new fields."""
    legacy = SortingPlanNodeModel.model_validate(
        {"__type__": "file", "routed_by": "clustering", "match": "finance, budget"}
    )
    assert legacy.clustering_backend is None
    assert legacy.fallback_reason is None

    enriched = SortingPlanNodeModel.model_validate(
        {
            "__type__": "file",
            "routed_by": "clustering",
            "match": "finance, budget",
            "clustering_backend": "tfidf_fallback",
            "fallback_reason": "No ONNX embedding vectors available",
        }
    )
    assert enriched.clustering_backend == "tfidf_fallback"
    assert enriched.fallback_reason == "No ONNX embedding vectors available"

    validated = _validate_sorting_plan_nodes(
        {
            "Finance": {
                "report.txt": {
                    "__type__": "file",
                    "routed_by": "clustering",
                    "clustering_backend": "onnx_embeddings",
                    "fallback_reason": "Missing embedding vector",
                }
            }
        }
    )
    leaf = validated["Finance"]["report.txt"]
    assert leaf.clustering_backend == "onnx_embeddings"
    assert leaf.fallback_reason == "Missing embedding vector"


# ---------------------------------------------------------------------------
# 2. Markup formatting & escaping tests
# ---------------------------------------------------------------------------


def test_format_file_inspector_lines_renders_clustering_provenance_escaped():
    """format_file_inspector_lines renders Clustering Mode and escaped Fallback Reason."""
    assert format_clustering_backend_label("onnx_embeddings") == "ONNX Embeddings"
    assert format_clustering_backend_label("tfidf_fallback") == "TF-IDF Fallback"

    lines = format_file_inspector_lines(
        key="notes.txt",
        path_display="/tmp/notes.txt",
        folder="Work",
        locked="No",
        rating="None",
        info={
            "routed_by": "clustering",
            "match": "budget, [Q4]",
            "clustering_backend": "tfidf_fallback",
            "fallback_reason": "Model [missing] on disk",
        },
    )
    joined = "\n".join(lines)
    assert "Clustering Mode:" in joined
    assert "TF-IDF Fallback" in joined
    assert "Fallback Reason:" in joined
    assert r"Model \[missing] on disk" in joined


def test_format_routing_explanation_lines_escapes_dynamic_values():
    """format_routing_explanation_lines formats rule match, halt, shadowed, and non-rule summaries."""
    matched_exp = FileRoutingExplanation(
        file_path="invoice.pdf",
        scope="global",
        matched=True,
        winning_tier="keyword",
        winning_rule=RuleMatchCandidate(
            tier="keyword",
            rule_kind="keyword",
            rule_label="inv[2026]",
            target_path="Finance/[2026]",
            priority=80,
        ),
        target_path="Finance/[2026]",
        clauses=[
            PolicyClauseTrace(
                node_type="clause",
                field="name",
                operator="contains",
                expected="inv[2026]",
                negate=False,
                raw_matched=True,
                matched=True,
                observed="invoice_[2026].pdf",
            )
        ],
        shadowed_matches=[
            RuleMatchCandidate(
                tier="extension_category",
                rule_kind="extension",
                rule_label=".pdf",
                target_path="Documents",
                priority=50,
            )
        ],
    )
    matched_text = "\n".join(format_routing_explanation_lines(matched_exp))
    assert "Winning Tier:" in matched_text
    assert r"inv\[2026]" in matched_text
    assert "✓ name contains" in matched_text
    assert "Shadowed Rule:" in matched_text

    non_rule_exp = FileRoutingExplanation(
        file_path="misc.txt",
        scope="global",
        matched=False,
        non_rule_summary=NonRulePlacementSummary(
            routed_by="clustering",
            cluster_keywords="alpha, [beta]",
            clustering_backend="tfidf_fallback",
            fallback_reason="No [ONNX] model",
        ),
    )
    non_rule_text = "\n".join(format_routing_explanation_lines(non_rule_exp))
    assert "Non-Rule Routing:" in non_rule_text
    assert "Content Clustering" in non_rule_text
    assert r"alpha, \[beta]" in non_rule_text
    assert "TF-IDF Fallback" in non_rule_text
    assert r"No \[ONNX] model" in non_rule_text


# ---------------------------------------------------------------------------
# 3. explain_file_routing with plan_node_info tests
# ---------------------------------------------------------------------------


def test_explain_file_routing_populates_non_rule_summary_from_plan_node_info(tmp_path):
    """explain_file_routing populates non_rule_summary for non-rule files and omits it when matched."""
    settings = AppSettings()
    settings._settings_model.POLICIES = []
    settings._settings_model.KEYWORD_RULES = {"invoice": "Finance"}
    settings._settings_model.LEARNED_RULES = {}
    settings._settings_model.EXTENSION_CATEGORIES = {}

    clustered_file = tmp_path / "random_notes.customext"
    clustered_file.write_text("quarterly planning notes", encoding="utf-8")

    exp_cluster = explain_file_routing(
        "random_notes.customext",
        settings,
        abs_file_path=str(clustered_file),
        base_dir=str(tmp_path),
        include_default_extension_categories=False,
        plan_node_info={
            "routed_by": "clustering",
            "match": "planning, quarterly",
            "clustering_backend": "tfidf_fallback",
            "fallback_reason": "No ONNX embedding vectors available",
        },
    )
    assert exp_cluster.matched is False
    assert exp_cluster.non_rule_summary is not None
    assert exp_cluster.non_rule_summary.routed_by == "clustering"
    assert exp_cluster.non_rule_summary.cluster_keywords == "planning, quarterly"
    assert exp_cluster.non_rule_summary.clustering_backend == "tfidf_fallback"
    assert (
        exp_cluster.non_rule_summary.fallback_reason
        == "No ONNX embedding vectors available"
    )
    serialized = exp_cluster.to_dict()
    assert serialized["non_rule_summary"]["clustering_backend"] == "tfidf_fallback"

    # Historical / similarity / fallback placements
    exp_hist = explain_file_routing(
        "random_notes.customext",
        settings,
        abs_file_path=str(clustered_file),
        base_dir=str(tmp_path),
        include_default_extension_categories=False,
        plan_node_info={
            "routed_by": "historical",
            "match": "user assignment",
        },
    )
    assert exp_hist.matched is False
    assert exp_hist.non_rule_summary is not None
    assert exp_hist.non_rule_summary.routed_by == "historical"
    assert exp_hist.non_rule_summary.match == "user assignment"

    # Matched rule omits non_rule_summary
    inv_file = tmp_path / "invoice_jan.txt"
    inv_file.write_text("invoice amount due", encoding="utf-8")
    exp_rule = explain_file_routing(
        "invoice_jan.txt",
        settings,
        abs_file_path=str(inv_file),
        base_dir=str(tmp_path),
        plan_node_info={
            "routed_by": "clustering",
            "clustering_backend": "onnx_embeddings",
        },
    )
    assert exp_rule.matched is True
    assert exp_rule.non_rule_summary is None


# ---------------------------------------------------------------------------
# 4. Async TUI tests (inline trace, stale cancellation, Ctrl+R handoff)
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_tui_inspector_and_inline_explain_clustered_and_rule_files(tmp_path):
    """Selecting a clustered file shows provenance without disk explain; pressing 'e' runs inline trace."""
    clustered_f = tmp_path / "notes_misc.customext"
    clustered_f.write_text("alpha beta gamma", encoding="utf-8")
    rule_f = tmp_path / "invoice_2026.txt"
    rule_f.write_text("invoice payment", encoding="utf-8")

    settings = AppSettings()
    settings._settings_model.AI_CONSENT_GRANTED = True
    settings._settings_model.KEYWORD_RULES = {"invoice": "Finance"}
    settings._settings_model.EXTENSION_CATEGORIES = {}
    settings._settings_model.POLICIES = []

    app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path), skip_wizard=True)
    app.plan = {
        "Finance": {
            "invoice_2026.txt": {
                "__type__": "file",
                "source_path": "invoice_2026.txt",
                "source_root": str(tmp_path),
                "routed_by": "keyword",
                "match": "invoice",
            }
        },
        "Topic-Notes": {
            "notes_misc.customext": {
                "__type__": "file",
                "source_path": "notes_misc.customext",
                "source_root": str(tmp_path),
                "routed_by": "clustering",
                "match": "alpha, beta",
                "clustering_backend": "tfidf_fallback",
                "fallback_reason": "No ONNX embedding vectors available",
            }
        },
    }

    async with app.run_test() as pilot:
        await settle_tui(app, pilot)
        app.rebuild_tree(run_validation=False)
        await settle_tui(app, pilot)

        tree = app.query_one("#plan-tree", Tree)
        file_nodes: dict[str, Any] = {}

        def _walk(node: Any) -> None:
            data = getattr(node, "data", None)
            if isinstance(data, dict) and data.get("is_file"):
                file_nodes[str(data.get("key"))] = node
            for ch in node.children:
                _walk(ch)

        _walk(tree.root)
        assert "notes_misc.customext" in file_nodes
        assert "invoice_2026.txt" in file_nodes

        # 1. Selecting clustered node displays Clustering Mode + Fallback Reason without calling explain_file_routing
        with patch("app.core.metadata.explain_file_routing") as mock_explain:
            app.active_tree_node = file_nodes["notes_misc.customext"]
            tree.move_cursor(file_nodes["notes_misc.customext"])
            inspector_text = app._update_inspector(
                file_nodes["notes_misc.customext"], announce=False
            )
            await settle_tui(app, pilot)
            mock_explain.assert_not_called()

        assert "Clustering Mode:" in inspector_text
        assert "TF-IDF Fallback" in inspector_text
        assert "Fallback Reason:" in inspector_text

        # 2. Triggering explain_focused_file on clustered node renders non-rule provenance inline
        app.action_explain_focused_file()
        await settle_tui(app, pilot)
        meta_w = app.query_one("#meta-details", Static)
        rendered_cluster = str(meta_w.render())
        assert "Routing Trace" in rendered_cluster
        assert "Content Clustering" in rendered_cluster
        assert "TF-IDF Fallback" in rendered_cluster
        assert "alpha, beta" in rendered_cluster

        # 3. Triggering explain_focused_file on rule-matched node renders winning tier + clauses inline
        app.active_tree_node = file_nodes["invoice_2026.txt"]
        tree.move_cursor(file_nodes["invoice_2026.txt"])
        app._update_inspector(file_nodes["invoice_2026.txt"], announce=False)
        await settle_tui(app, pilot)

        app.action_explain_focused_file()
        await settle_tui(app, pilot)
        rendered_rule = str(meta_w.render())
        assert "Routing Trace" in rendered_rule
        assert "Winning Tier:" in rendered_rule
        assert "invoice" in rendered_rule
        assert "✓" in rendered_rule

        # 4. Stale generation does not overwrite newly selected node
        stale_gen = app._explain_generation
        app._update_inspector(file_nodes["notes_misc.customext"], announce=False)
        assert app._explain_generation > stale_gen
        stale_ctx = app._resolve_focused_file_explain_context()
        assert stale_ctx is not None
        app._apply_focused_file_explanation(
            stale_ctx,
            FileRoutingExplanation(
                file_path="stale.txt",
                scope="global",
                matched=True,
                winning_tier="keyword",
                winning_rule=RuleMatchCandidate(
                    tier="keyword",
                    rule_kind="keyword",
                    rule_label="STALE_SENTINEL",
                    target_path="Stale",
                    priority=80,
                ),
            ),
            stale_gen,
        )
        assert "STALE_SENTINEL" not in str(meta_w.render())


@pytest.mark.anyio
async def test_tui_ctrl_r_handoff_preselects_focused_file_and_shows_non_rule_trace(
    tmp_path,
):
    """Opening ActiveRuleManagerModal from a focused clustered file pre-selects it and shows provenance."""
    clustered_f = tmp_path / "cluster_doc.customext"
    clustered_f.write_text("alpha beta gamma", encoding="utf-8")

    settings = AppSettings()
    settings._settings_model.AI_CONSENT_GRANTED = True
    settings._settings_model.KEYWORD_RULES = {}
    settings._settings_model.EXTENSION_CATEGORIES = {}
    settings._settings_model.POLICIES = []

    app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path), skip_wizard=True)
    app.plan = {
        "Topic-Alpha": {
            "cluster_doc.customext": {
                "__type__": "file",
                "source_path": "cluster_doc.customext",
                "source_root": str(tmp_path),
                "routed_by": "clustering",
                "match": "alpha, gamma",
                "clustering_backend": "tfidf_fallback",
                "fallback_reason": "No ONNX embedding vectors available",
            }
        }
    }

    async with app.run_test() as pilot:
        await settle_tui(app, pilot)
        app.rebuild_tree(run_validation=False)
        await settle_tui(app, pilot)

        tree = app.query_one("#plan-tree", Tree)
        target_node = None

        def _find(node: Any) -> None:
            nonlocal target_node
            data = getattr(node, "data", None)
            if isinstance(data, dict) and data.get("key") == "cluster_doc.customext":
                target_node = node
                return
            for ch in node.children:
                _find(ch)

        _find(tree.root)
        assert target_node is not None
        app.active_tree_node = target_node
        tree.move_cursor(target_node)
        await settle_tui(app, pilot)

        app.action_open_active_rules()
        await settle_tui(app, pilot, passes=4)

        assert isinstance(app.screen, ActiveRuleManagerModal)
        modal = app.screen
        sel = modal.query_one("#select-test-file", Select)
        assert sel.value is not Select.NULL
        assert "cluster_doc.customext" in str(sel.value)

        trace_w = modal.query_one("#rule-detail-trace", Static)
        trace_text = str(trace_w.render())
        assert "Content Clustering" in trace_text
        assert "TF-IDF Fallback" in trace_text
        assert "alpha, gamma" in trace_text
        assert "No ONNX embedding vectors available" in trace_text

        # Close modal, clear focus to root, and verify Ctrl+R leaves #select-test-file unselected
        modal.dismiss(False)
        await settle_tui(app, pilot)
        app.active_tree_node = tree.root
        tree.move_cursor(tree.root)
        await settle_tui(app, pilot)

        app.action_open_active_rules()
        await settle_tui(app, pilot, passes=4)
        assert isinstance(app.screen, ActiveRuleManagerModal)
        sel2 = app.screen.query_one("#select-test-file", Select)
        assert sel2.value is Select.NULL


@pytest.mark.anyio
async def test_explain_focused_file_respects_character_shortcut_gate(tmp_path):
    """'e' shortcut is gated by ENABLE_CHARACTER_KEY_SHORTCUTS while Command Palette invocation still works."""
    clustered_f = tmp_path / "gated_doc.customext"
    clustered_f.write_text("alpha beta", encoding="utf-8")

    settings = AppSettings()
    settings._settings_model.AI_CONSENT_GRANTED = True
    settings._settings_model.ENABLE_CHARACTER_KEY_SHORTCUTS = False
    settings._settings_model.KEYWORD_RULES = {}
    settings._settings_model.EXTENSION_CATEGORIES = {}
    settings._settings_model.POLICIES = []

    app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path), skip_wizard=True)
    app.plan = {
        "Topic-Alpha": {
            "gated_doc.customext": {
                "__type__": "file",
                "source_path": "gated_doc.customext",
                "source_root": str(tmp_path),
                "routed_by": "clustering",
                "match": "alpha, beta",
                "clustering_backend": "tfidf_fallback",
            }
        }
    }

    async with app.run_test() as pilot:
        await settle_tui(app, pilot)
        app.rebuild_tree(run_validation=False)
        await settle_tui(app, pilot)

        audit = app.audit_a11y_compliance()
        assert audit["compliant"] is True

        tree = app.query_one("#plan-tree", Tree)
        tree.focus()
        target_node = None

        def _find(node: Any) -> None:
            nonlocal target_node
            data = getattr(node, "data", None)
            if isinstance(data, dict) and data.get("key") == "gated_doc.customext":
                target_node = node
                return
            for ch in node.children:
                _find(ch)

        _find(tree.root)
        assert target_node is not None
        app.active_tree_node = target_node
        tree.move_cursor(target_node)
        app._update_inspector(target_node, announce=False)
        await settle_tui(app, pilot)

        # Character-triggered invocation is gated when ENABLE_CHARACTER_KEY_SHORTCUTS is False
        assert app.check_action("explain_focused_file", (True,)) is False
        gen_before = app._explain_generation
        app.action_explain_focused_file(from_character=True)
        await settle_tui(app, pilot)
        assert app._explain_generation == gen_before
        meta_w = app.query_one("#meta-details", Static)
        assert "Routing Trace" not in str(meta_w.render())

        # Direct/Command Palette invocation (from_character=False) still runs
        assert app.check_action("explain_focused_file", ()) is True
        app.action_explain_focused_file(from_character=False)
        await settle_tui(app, pilot)
        assert "Routing Trace" in str(meta_w.render())
