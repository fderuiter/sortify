"""Automated geometry and mouse hit-test suite for responsive TUI scroll containers and sticky footers."""

from __future__ import annotations

import asyncio
import time
from pathlib import Path
from typing import Any

import pytest
from textual.app import App, ComposeResult
from textual.containers import Horizontal, Vertical
from textual.geometry import Spacing
from textual.widgets import (
    Button,
    DataTable,
    Footer,
    Input,
    Label,
    Log,
    Select,
    Static,
    TabbedContent,
    Tree,
)
from textual.widgets._footer import FooterKey
from textual.worker import WorkerState

from app.config import AppSettings
from app.plugins.clinical_compliance.tui_views import CROForensicModal
from app.ui.catalog import get_catalog_registry
from app.ui.layout import ModalBox
from app.ui.modals.drop_zone import DropPlanConfirmModal
from app.ui.modals.edit import (
    DirectorySelectModal,
    InteractiveCollisionResolverModal,
    ManualPathFallbackModal,
)
from app.ui.modals.reports import (
    AuditReportModal,
    ExtractionPreviewModal,
)
from app.ui.modals.rules import (
    DeleteRuleConfirmModal,
    RuleImportModal,
)
from app.ui.modals.sample_playground import SamplePlaygroundModal
from app.ui.modals.session import (
    HistoryModal,
    RollbackConfirmModal,
    RollbackErrorModal,
)
from app.ui.modals.settings import (
    SettingsModal,
)
from app.ui.modals.wizard import WizardModal
from app.ui.staging_history import capture_staging_snapshot
from app.ui.tui import AutoSorterTUI

pytestmark = [
    pytest.mark.xdist_group(name="tui_snapshots_layout"),
    pytest.mark.usefixtures("isolated_tui_env"),
]


class _ModalHostApp(App[None]):
    """Lightweight host application for mounting modals under controlled viewport sizes."""

    def __init__(self, settings: Any, base_dir: str) -> None:
        super().__init__()
        self.settings = settings
        self.base_dir = base_dir


def _is_visible(widget: Any) -> bool:
    """Return True if widget and all its ancestors are displayed and not marked hidden."""
    return all(
        anc.display and "hidden" not in anc.classes
        for anc in widget.ancestors_with_self
    )


def _find_modal_box(modal: Any) -> Any:
    """Return the outer bordered container of a modal screen."""
    for selector in (
        ".modal-frame",
        ".modal-box",
        ".audit-modal-box",
        ".quarantine-modal-box",
        ".dropzone-box",
        ".preview-modal-box",
        ".error-box",
        ".palette-box",
    ):
        matches = modal.query(selector)
        if matches:
            return matches.first()
    raise AssertionError(f"No outer modal box found for {type(modal).__name__}")


def _assert_button_visible_and_hittestable(
    screen: Any,
    btn: Button,
    container_region: Any,
    *,
    check_hit_test: bool = True,
) -> None:
    """Assert button renders its full label inside container_region and passes center-point hit-test."""
    label_text = btn.label.plain
    assert btn.content_region.width >= len(label_text), (
        f"Button #{btn.id} ({label_text!r}) clipped: "
        f"content_width={btn.content_region.width} < {len(label_text)} (region={btn.region})"
    )
    r = btn.region
    assert r.width > 0 and r.height > 0, f"Button #{btn.id} has empty region {r}"
    assert (
        r.x >= container_region.x
        and r.right <= container_region.right
        and r.y >= container_region.y
        and r.bottom <= container_region.bottom
    ), f"Button #{btn.id} region {r} overflows container {container_region}"

    if check_hit_test:
        cx = r.x + r.width // 2
        cy = r.y + r.height // 2
        hit, _ = screen.get_widget_at(cx, cy)
        assert hit is btn or btn in hit.ancestors_with_self, (
            f"Center-point hit-test failed for #{btn.id} at ({cx}, {cy}): hit {hit!r}"
        )


def _assert_datatable_min_rows(table: DataTable, min_rows: int = 3) -> None:
    """Assert DataTable reserves space for its column header plus at least min_rows data rows."""
    header_rows = 1 if table.show_header else 0
    avail_rows = table.content_region.height - header_rows
    assert avail_rows >= min_rows, (
        f"DataTable #{table.id} only shows {avail_rows} rows "
        f"(expected >= {min_rows}, content_region={table.content_region})"
    )


async def _wait_for_modal_settled(
    host: App[Any],
    modal: Any,
    pilot: Any,
    *,
    timeout: float = 15.0,
) -> None:
    """Wait deterministically for modal workers, busy locks, and loading covers to settle."""
    deadline = time.monotonic() + timeout
    await pilot.pause()
    while time.monotonic() < deadline:
        active_workers = [w for w in host.workers if not w.is_finished]
        running_workers = [w for w in active_workers if w.state != WorkerState.PENDING]
        if running_workers:
            await asyncio.gather(
                *(w.wait() for w in running_workers),
                return_exceptions=True,
            )
            await pilot.pause()
            continue
        if active_workers:
            await asyncio.sleep(0.02)
            await pilot.pause()
            continue
        is_busy = bool(getattr(modal, "is_busy", False))
        has_loading = any(
            getattr(w, "loading", False) for w in modal.query("*")
        ) or bool(list(modal.query("LoadingIndicator")))
        if not is_busy and not has_loading:
            await pilot.pause()
            return
        await asyncio.sleep(0.02)
        await pilot.pause()


def test_responsive_compact_and_narrow_breakpoints(tmp_path: Path) -> None:
    """Verify compact (width <= 100 or height <= 30) and dual-pane narrow (width < 100) breakpoints."""

    async def _run() -> None:
        settings = AppSettings()
        settings._settings_model.AI_CONSENT_GRANTED = True
        app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path))

        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            dual_pane = app.query_one("#main-dual-pane")
            left_pane = app.query_one("#left-tree-pane")
            right_pane = app.query_one("#right-meta-pane")

            # 80x24 -> compact active, dual-pane stacked vertically (narrow)
            assert "compact" in app.classes
            assert "narrow" in dual_pane.classes
            assert left_pane.region.y < right_pane.region.y

            # 100x30 -> compact active, but width >= 100 preserves side-by-side workspace!
            await pilot.resize_terminal(100, 30)
            await pilot.pause()
            assert "compact" in app.classes
            assert "narrow" not in dual_pane.classes
            assert left_pane.region.x < right_pane.region.x
            assert left_pane.region.y == right_pane.region.y

            # 90x40 -> compact active via width <= 100, dual-pane stacked vertically
            await pilot.resize_terminal(90, 40)
            await pilot.pause()
            assert "compact" in app.classes
            assert "narrow" in dual_pane.classes

            # 120x28 -> compact active via height <= 30, dual-pane side-by-side
            await pilot.resize_terminal(120, 28)
            await pilot.pause()
            assert "compact" in app.classes
            assert "narrow" not in dual_pane.classes

            # 120x35 -> neither compact nor narrow
            await pilot.resize_terminal(120, 35)
            await pilot.pause()
            assert "compact" not in app.classes
            assert "narrow" not in dual_pane.classes

    asyncio.run(_run())


def test_narrow_status_bar_wraps_action_feedback_and_orders_badges(
    tmp_path: Path,
) -> None:
    """Verify #status-bar wraps cleanly on 80x24 across 3, 5, and 6 badges and restores at 100x30."""

    async def _run() -> None:
        long_dir = (
            tmp_path
            / "deeply_nested_workspace_directory_name"
            / "quarterly_financial_documents"
        )
        long_dir.mkdir(parents=True, exist_ok=True)
        settings = AppSettings()
        settings._settings_model.AI_CONSENT_GRANTED = True
        app = AutoSorterTUI(settings=settings, base_dir=str(long_dir), skip_wizard=True)

        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            sb = app.query_one("#status-bar", Static)
            dual_pane = app.query_one("#main-dual-pane")
            footer = app.query_one(Footer)

            # Default onboarding hint fits in 78 columns without cutting shortcut labels,
            # while #meta-details preserves the full prose start hint.
            assert "narrow" in app.classes
            initial_lines = str(sb.render()).splitlines()
            assert len(initial_lines) == 2
            assert len(initial_lines[0]) <= sb.content_region.width <= 78
            assert "Ctrl+S" in initial_lines[0]
            assert "Ctrl+B" in initial_lines[0]
            meta_text = str(app.query_one("#meta-details", Static).render())
            assert "Press Ctrl+S to scan" in meta_text
            assert sb.region.height <= 2
            assert sb.region.y >= dual_pane.region.bottom
            assert sb.region.bottom <= footer.region.y

            action_msg = "Undid Reassign 2 files to Finance/Invoices."

            # 1) 3 baseline badges (AI, Daemon, Profile)
            app.update_status(action_msg)
            await pilot.pause()
            rendered_3 = str(sb.render())
            lines_3 = rendered_3.splitlines()
            assert lines_3[0] == action_msg
            assert len(lines_3[0]) <= sb.content_region.width
            assert "[Daemon: Idle]" in rendered_3
            assert "[Profile: Default]" in rendered_3
            assert sb.region.height <= 2
            assert sb.region.y >= dual_pane.region.bottom
            assert sb.region.bottom <= footer.region.y

            # 2) 5 active badges (AI, Daemon, Profile, Depth, Staged)
            app.pipeline = type(
                "_DiagPipeline",
                (),
                {"scan_diagnostics": {"max_depth": 2, "effective_max_depth": 1}},
            )()
            snap = capture_staging_snapshot(app)
            app._staging_history.record(
                "reassign",
                "Reassign 1 file to Finance",
                snap,
                snap,
            )
            app.update_status(action_msg)
            await pilot.pause()
            rendered_5 = str(sb.render())
            lines_5 = rendered_5.splitlines()
            assert lines_5[0] == action_msg
            assert len(lines_5[0]) <= sb.content_region.width
            assert "[Staged: 1 edit]" in lines_5[1]
            assert "[Depth 1: 2 skipped]" in lines_5[1]
            assert "[Daemon: Idle]" in lines_5[1]
            assert "[Profile: Default]" in lines_5[1]
            assert lines_5[1].index("[Staged: 1 edit]") < lines_5[1].index("[AI:")
            assert lines_5[1].index("[Depth 1: 2 skipped]") < lines_5[1].index("[AI:")
            assert sb.region.height <= 2
            assert sb.region.y >= dual_pane.region.bottom
            assert sb.region.bottom <= footer.region.y

            # 3) 6 active badges (AI, Daemon, Profile, Quarantine, Depth, Staged)
            app.pipeline.scan_diagnostics = {
                "quarantine_files": 2,
                "max_depth": 2,
                "effective_max_depth": 1,
            }
            app.update_status(action_msg)
            await pilot.pause()
            rendered_6 = str(sb.render())
            lines_6 = rendered_6.splitlines()
            assert lines_6[0] == action_msg
            assert len(lines_6[0]) <= sb.content_region.width
            for expected_badge in (
                "[Quarantine: 2 held]",
                "[Staged: 1 edit]",
                "[Depth 1: 2 skipped]",
                "[AI:",
                "[Daemon: Idle]",
                "[Profile: Default]",
            ):
                assert expected_badge in lines_6[1]
            # Operational alerts precede baseline telemetry on row 2.
            assert lines_6[1].index("[Quarantine: 2 held]") < lines_6[1].index(
                "[Staged: 1 edit]"
            )
            assert lines_6[1].index("[Staged: 1 edit]") < lines_6[1].index(
                "[Depth 1: 2 skipped]"
            )
            assert lines_6[1].index("[Depth 1: 2 skipped]") < lines_6[1].index("[AI:")
            assert sb.region.height <= 2
            assert sb.region.y >= dual_pane.region.bottom
            assert sb.region.bottom <= footer.region.y

            # Re-passing a two-line narrow status string into update_status() must not duplicate badges.
            app.update_status(rendered_6)
            await pilot.pause()
            dedup_6 = str(sb.render())
            assert dedup_6 == rendered_6
            assert dedup_6.count("[Quarantine: 2 held]") == 1
            assert dedup_6.count("[Depth 1: 2 skipped]") == 1
            assert dedup_6.count("[Staged: 1 edit]") == 1

            # Resize to 100x30 -> single-row status bar with full badge prefix order restored.
            await pilot.resize_terminal(100, 30)
            await pilot.pause()
            assert "narrow" not in app.classes
            assert sb.region.height == 1
            rendered_wide = str(sb.render())
            assert "\n" not in rendered_wide
            assert rendered_wide.index("[AI:") < rendered_wide.index("[Daemon: Idle]")
            assert rendered_wide.index("[Daemon: Idle]") < rendered_wide.index(
                "[Profile: Default]"
            )
            assert rendered_wide.index("[Profile: Default]") < rendered_wide.index(
                "[Quarantine: 2 held]"
            )
            assert rendered_wide.endswith(action_msg)

    asyncio.run(_run())


@pytest.mark.cross_platform
def test_narrow_compact_footer_fits_and_restores_on_resize(tmp_path: Path) -> None:
    """Verify _StableFooter uses compact labels within 80 cols at 80x24 and restores at 100x30."""
    from tests.conftest import settle_tui

    async def _run() -> None:
        settings = AppSettings()
        settings._settings_model.AI_CONSENT_GRANTED = True
        app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path), skip_wizard=True)

        async with app.run_test(size=(80, 24)) as pilot:
            await settle_tui(app, pilot)
            footer = app.query_one(Footer)

            assert footer.compact is True
            assert footer.virtual_size.width <= 80

            compact_keys = {fk.key: fk for fk in footer.query(FooterKey)}
            for required_key in ("ctrl+q", "ctrl+b", "ctrl+f", "question_mark"):
                assert required_key in compact_keys
            assert compact_keys["ctrl+q"].description == "Quit"
            assert compact_keys["ctrl+k"].description == "Palette"
            assert compact_keys["ctrl+e"].description == "Run"
            assert compact_keys["ctrl+z"].description == "Undo"
            assert compact_keys["ctrl+b"].description == "Dir"
            assert compact_keys["ctrl+f"].description == "Find"
            assert compact_keys["question_mark"].description == "Help"
            for fk in compact_keys.values():
                assert fk.region.width > 0
                assert fk.region.right <= 80, (
                    f"FooterKey {fk.key!r} ({fk.description!r}) overflows 80 cols: {fk.region}"
                )

            # Resize to 100x30 -> full multi-word labels restored, compact is False.
            await pilot.resize_terminal(100, 30)
            await settle_tui(app, pilot)
            assert footer.compact is False
            wide_keys = {fk.key: fk for fk in footer.query(FooterKey)}
            assert wide_keys["ctrl+k"].description == "Command Palette"
            assert wide_keys["ctrl+e"].description == "Execute Plan"
            assert wide_keys["ctrl+z"].description == "Undo Sort"
            assert wide_keys["ctrl+b"].description == "Browse Dir"
            assert wide_keys["ctrl+f"].description == "Search Tree"
            assert wide_keys["question_mark"].description == "Help"

            # Resize back to 80x24 -> compact mode re-engaged immediately.
            await pilot.resize_terminal(80, 24)
            await settle_tui(app, pilot)
            assert footer.compact is True
            assert footer.virtual_size.width <= 80
            recompacted = {fk.key: fk for fk in footer.query(FooterKey)}
            for required_key in ("ctrl+q", "ctrl+b", "ctrl+f", "question_mark"):
                assert required_key in recompacted
                assert recompacted[required_key].region.right <= 80

    asyncio.run(_run())


def test_modal_box_scroll_delegation() -> None:
    """Verify ModalBox delegates scroll_to_widget and scroll_home to inner .modal-body."""

    class _ScrollProbeApp(App[None]):
        CSS = """
        .modal-box { height: 8; overflow-y: hidden; border: solid green; }
        .modal-body { height: 100%; overflow-y: auto; }
        .button-row { dock: bottom; height: 1; }
        """

        def compose(self) -> ComposeResult:
            with ModalBox(classes="modal-box", id="probe-box"):
                with Vertical(classes="modal-body", id="probe-body"):
                    for idx in range(15):
                        yield Label(f"Item line {idx}", id=f"lbl-{idx}")
                with Horizontal(classes="button-row"):
                    yield Button("OK", id="btn-ok")

    async def _run() -> None:
        app = _ScrollProbeApp()
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            box = app.query_one("#probe-box", ModalBox)
            body = app.query_one("#probe-body", Vertical)
            target = app.query_one("#lbl-14", Label)

            box.scroll_to_widget(target, animate=False)
            assert body.scroll_y > 0
            await pilot.pause()
            assert body.scroll_y > 0

            box.scroll_home(animate=False)
            assert body.scroll_y == 0
            await pilot.pause()
            assert body.scroll_y == 0

            # Deferred focus scroll_to_center queued before an explicit un-animated
            # scroll_home/scroll_to_widget must not overwrite the explicit scroll.
            app.screen.call_after_refresh(
                lambda: app.screen.scroll_to_center(target, origin_visible=True)
            )
            box.scroll_home(animate=False)
            await pilot.pause()
            assert body.scroll_y == 0

    asyncio.run(_run())


@pytest.mark.parametrize("viewport", [(80, 24), (100, 30)])
def test_main_screen_onboarding_and_sticky_execute_geometry(
    viewport: tuple[int, int], tmp_path: Path
) -> None:
    """Verify onboarding CTA buttons and sticky Execute button stay visible and hit-testable."""

    async def _run() -> None:
        settings = AppSettings()
        settings._settings_model.AI_CONSENT_GRANTED = True
        app = AutoSorterTUI(settings=settings)

        async with app.run_test(size=viewport) as pilot:
            await pilot.pause()
            right_pane = app.query_one("#right-meta-pane")
            meta_scroll = app.query_one("#right-meta-scroll")
            btn_select = app.query_one("#btn-cta-select-dir", Button)
            btn_scan = app.query_one("#btn-cta-scan-dir", Button)
            btn_sample = app.query_one("#btn-cta-sample-data", Button)
            btn_exec = app.query_one("#btn-execute", Button)

            assert btn_sample.label.plain == "Open Sample Playground [G]"
            assert btn_exec.label.plain == "Execute Plan [Ctrl+E]"

            for btn in (btn_select, btn_scan, btn_sample, btn_exec):
                _assert_button_visible_and_hittestable(
                    app.screen, btn, right_pane.region
                )
                _assert_button_visible_and_hittestable(
                    app.screen, btn, app.screen.region
                )

            exec_region_before = btn_exec.region

            # Flood log widget inside #right-meta-scroll and scroll down; #btn-execute must stay pinned
            log_widget = app.query_one("#tui-log", Log)
            for idx in range(30):
                log_widget.write_line(
                    f"Log message {idx}: verifying sticky footer behavior"
                )
            await pilot.pause()

            meta_scroll.scroll_end(animate=False)
            await pilot.pause()

            assert btn_exec.region == exec_region_before
            _assert_button_visible_and_hittestable(
                app.screen, btn_exec, right_pane.region
            )

    asyncio.run(_run())


def test_main_screen_alert_banner_scroll_cap_at_80x24(tmp_path: Path) -> None:
    """Verify multi-line #alert-banner caps height and scrolls at 80x24 while preserving >= 4 tree rows."""

    async def _run() -> None:
        settings = AppSettings()
        settings._settings_model.AI_CONSENT_GRANTED = True
        app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path))

        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            app.plan = {
                "Finance": {
                    f"invoice_{i}.pdf": {
                        "__type__": "file",
                        "filepath": f"{tmp_path}/invoice_{i}.pdf",
                        "target_filename": "duplicate.pdf",
                        "confidence": 0.91,
                        "category": "Finance",
                    }
                    for i in range(6)
                }
            }
            app.rebuild_tree()
            validation_result = {
                "success": False,
                "has_critical_errors": True,
                "collisions": [
                    {
                        "type": "duplicate_destination",
                        "target": f"{tmp_path}/Finance/duplicate_{i}.pdf",
                        "sources": [
                            f"{tmp_path}/src_a_{i}.pdf",
                            f"{tmp_path}/src_b_{i}.pdf",
                        ],
                        "message": f"Multiple files collide at destination Finance/duplicate_{i}.pdf",
                    }
                    for i in range(6)
                ],
                "circular_renames": [],
                "broken_links": [],
                "unreadable_files": [],
            }
            app._update_validation_state(validation_result)
            await pilot.pause()

            banner = app.query_one("#alert-banner")
            tree = app.query_one("#plan-tree", Tree)
            btn_exec = app.query_one("#btn-execute", Button)

            assert banner.display is True
            assert banner.region.height <= 3
            assert banner.max_scroll_y > 0
            assert tree.content_region.height >= 4
            _assert_button_visible_and_hittestable(
                app.screen, btn_exec, app.screen.region
            )

    asyncio.run(_run())


@pytest.mark.parametrize("viewport", [(80, 24), (100, 30)])
def test_rule_import_modal_geometry_and_sticky_footer(
    viewport: tuple[int, int], tmp_path: Path
) -> None:
    """Verify RuleImportModal Parse File button, >= 3 preview rows, and sticky footer hit-tests."""

    async def _run() -> None:
        import json

        settings = AppSettings()
        settings._settings_model.KEYWORD_RULES = {"invoice": "OldFinance"}
        rules_json = tmp_path / "import_rules.json"
        rules_json.write_text(
            json.dumps(
                {
                    "source": "Sortify",
                    "keyword_rules": {
                        "invoice": "Finance/Invoices",
                        "receipt": "Finance/Receipts",
                        "contract": "Legal/Contracts",
                        "nda": "Legal/NDA",
                    },
                    "policies": [
                        {
                            "type": "keyword",
                            "expression": "tax",
                            "target_path": "Finance/Tax",
                            "priority": 80,
                        },
                        {
                            "type": "keyword",
                            "expression": "audit",
                            "target_path": "Compliance/Audit",
                            "priority": 85,
                        },
                        {
                            "type": "keyword",
                            "expression": "payroll",
                            "target_path": "HR/Payroll",
                            "priority": 75,
                        },
                    ],
                }
            ),
            encoding="utf-8",
        )

        host = _ModalHostApp(settings=settings, base_dir=str(tmp_path))
        async with host.run_test(size=viewport) as pilot:
            modal = RuleImportModal(settings=settings)
            await host.push_screen(modal)
            await pilot.pause()

            box = _find_modal_box(modal)
            inp_path = modal.query_one("#input-rule-file-path", Input)
            btn_parse = modal.query_one("#btn-parse-rule-file", Button)

            # Parse File button sits horizontally beside input with full label
            assert btn_parse.label.plain == "Parse File"
            assert inp_path.region.y == btn_parse.region.y
            assert btn_parse.region.x >= inp_path.region.right
            _assert_button_visible_and_hittestable(modal, btn_parse, box.region)

            # Trigger real rule parsing to populate preview DataTables inside tabs
            inp_path.value = str(rules_json)
            modal.action_parse_file()
            await pilot.pause()

            from textual.widgets import TabbedContent

            tabs = modal.query_one("#tabs-rule-preview", TabbedContent)
            assert tabs.active == "tab-import-conflicts"

            for pane_id, dt_id in (
                ("tab-import-conflicts", "#dt-rule-conflicts"),
                ("tab-import-keywords", "#dt-imported-keywords"),
                ("tab-import-policies", "#dt-imported-policies"),
                ("tab-import-extensions", "#dt-imported-extensions"),
                ("tab-import-scopes", "#dt-imported-scopes"),
            ):
                tabs.active = pane_id
                await pilot.pause()
                dt = modal.query_one(dt_id, DataTable)
                _assert_datatable_min_rows(dt, min_rows=3)

            btn_close = modal.query_one("#btn-close-importer", Button)
            btn_merge = modal.query_one("#btn-merge-imported-rules", Button)
            _assert_button_visible_and_hittestable(modal, btn_close, box.region)
            _assert_button_visible_and_hittestable(modal, btn_merge, box.region)

            # Clicking Cancel/Close button via mouse center dismisses without scrolling
            await pilot.click(
                offset=(
                    btn_close.region.x + btn_close.region.width // 2,
                    btn_close.region.y + btn_close.region.height // 2,
                )
            )
            await pilot.pause()
            assert host.screen is not modal

    asyncio.run(_run())


@pytest.mark.parametrize("viewport", [(80, 24), (100, 30)])
def test_rollback_and_audit_report_modals_geometry(
    viewport: tuple[int, int], tmp_path: Path
) -> None:
    """Verify RollbackConfirmModal (Stage 1 & 2) and AuditReportModal summary cards, tables, and footers."""

    async def _run() -> None:
        settings = AppSettings()
        session_info = {
            "session_id": "sess-geo-01",
            "items": [
                {
                    "step_id": i,
                    "source_path": f"{tmp_path}/src_{i}.pdf",
                    "target_path": f"{tmp_path}/dst_{i}.pdf",
                    "operation_type": "move",
                    "status": "completed",
                }
                for i in range(1, 8)
            ],
        }

        host = _ModalHostApp(settings=settings, base_dir=str(tmp_path))
        async with host.run_test(size=viewport) as pilot:
            # 1. Consolidated RollbackConfirmModal pre-flight view
            rb_modal = RollbackConfirmModal(session_info)
            await host.push_screen(rb_modal)
            await _wait_for_modal_settled(host, rb_modal, pilot)

            rb_box = _find_modal_box(rb_modal)
            for stat_id in (
                "#lbl-selection-count",
                "#lbl-summary-total",
                "#lbl-summary-clean",
                "#lbl-summary-hash-mismatches",
                "#lbl-summary-collisions",
                "#lbl-summary-missing",
            ):
                stat_lbl = rb_modal.query_one(stat_id, Label)
                assert stat_lbl.region.width > 0
                assert (
                    stat_lbl.region.x >= rb_box.region.x
                    and stat_lbl.region.right <= rb_box.region.right
                )

            _assert_datatable_min_rows(
                rb_modal.query_one("#rollback-items-table", DataTable), min_rows=3
            )
            for btn_id in (
                "#btn-cancel-rollback",
                "#btn-confirm-rollback",
            ):
                _assert_button_visible_and_hittestable(
                    rb_modal, rb_modal.query_one(btn_id, Button), rb_box.region
                )

            btn_cancel_rb = rb_modal.query_one("#btn-cancel-rollback", Button)
            await pilot.click(
                offset=(
                    btn_cancel_rb.region.x + btn_cancel_rb.region.width // 2,
                    btn_cancel_rb.region.y + btn_cancel_rb.region.height // 2,
                )
            )
            await pilot.pause()
            assert host.screen is not rb_modal

            # 2. AuditReportModal across tabs (including Dead-Letter Queue)
            report_data = {
                "base_dir": str(tmp_path),
                "total_files": 14,
                "verified_pass_count": 11,
                "mismatch_fail_count": 2,
                "skipped_count": 1,
                "unverified_count": 0,
                "dead_letter_count": 3,
                "dead_letter_items": [
                    {
                        "entry_id": f"sess-1:{i}",
                        "session_id": "sess-1",
                        "filename": f"dead_{i}.pdf",
                        "source_path": f"{tmp_path}/src/dead_{i}.pdf",
                        "destination_path": f"{tmp_path}/dst/dead_{i}.pdf",
                        "error": "Source missing",
                        "failure_code": "MISSING_SOURCE",
                        "failure_category": "Missing Source",
                        "remediation": "Restore file and reset.",
                        "retry_count": 3,
                        "is_dead_letter": True,
                    }
                    for i in range(3)
                ],
                "records": [
                    {
                        "filename": f"doc_{i}.pdf",
                        "source_path": f"{tmp_path}/src/doc_{i}.pdf",
                        "target_path": f"{tmp_path}/dst/doc_{i}.pdf",
                        "status": "VERIFIED_PASS" if i < 5 else "MISMATCH_FAIL",
                    }
                    for i in range(7)
                ],
            }
            audit_modal = AuditReportModal(report_data=report_data)
            await host.push_screen(audit_modal)
            await pilot.pause()

            audit_box = _find_modal_box(audit_modal)
            for card in audit_modal.query(".stat-card"):
                assert card.region.width > 0
                assert (
                    card.region.x >= audit_box.region.x
                    and card.region.right <= audit_box.region.right
                )

            _assert_datatable_min_rows(
                audit_modal.query_one("#failed-items-table", DataTable), min_rows=3
            )

            tabs = audit_modal.query_one("#audit-tabs", TabbedContent)
            tabs.query_one("Tabs").focus()
            await pilot.press("left")
            await pilot.pause(0.2)
            _assert_datatable_min_rows(
                audit_modal.query_one("#audit-table", DataTable), min_rows=3
            )

            tabs.active = "tab-dead-letter-queue"
            await pilot.pause(0.2)
            _assert_datatable_min_rows(
                audit_modal.query_one("#dead-letter-table", DataTable), min_rows=3
            )
            for dl_btn_id in (
                "#btn-reset-dead-letter-selected",
                "#btn-reset-dead-letter-all",
            ):
                _assert_button_visible_and_hittestable(
                    audit_modal,
                    audit_modal.query_one(dl_btn_id, Button),
                    audit_box.region,
                )

            for btn_id in (
                "#btn-retry-selected",
                "#btn-retry-all",
                "#btn-export-json",
                "#btn-export-csv",
                "#btn-close",
            ):
                _assert_button_visible_and_hittestable(
                    audit_modal, audit_modal.query_one(btn_id, Button), audit_box.region
                )

            btn_close_audit = audit_modal.query_one("#btn-close", Button)
            await pilot.click(
                offset=(
                    btn_close_audit.region.x + btn_close_audit.region.width // 2,
                    btn_close_audit.region.y + btn_close_audit.region.height // 2,
                )
            )
            await pilot.pause()
            assert host.screen is not audit_modal

    asyncio.run(_run())


@pytest.mark.parametrize("viewport", [(80, 24), (58, 24)])
def test_all_modals_button_labels_tables_and_sticky_footers(
    viewport: tuple[int, int], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify all 32 catalog modals at 80x24 and 58x24 for compact padding, button hit-visibility, narrow stacking, and ModalBox._body_scroll_target()."""
    from app.core.extractor_strategies import PdfExtractor

    monkeypatch.setattr(
        PdfExtractor,
        "preview_pdf_density",
        lambda self, path, density_threshold=50: [
            {"page_index": i, "char_count": 120 * i, "has_vector": i % 2 == 0}
            for i in range(1, 6)
        ],
    )

    async def _run() -> None:
        settings = AppSettings()
        settings._settings_model.AI_CONSENT_GRANTED = True
        sample_pdf = tmp_path / "sample.pdf"
        sample_pdf.write_bytes(b"%PDF-1.4\n%%EOF\n")

        catalog_modals = [
            entry for entry in get_catalog_registry() if entry["category"] == "modal"
        ]
        assert len(catalog_modals) == 39

        rich_overrides: dict[str, Any] = {
            "extraction_preview_modal": lambda: ExtractionPreviewModal(
                str(sample_pdf), settings=settings
            ),
            "rollback_confirm_modal": lambda: RollbackConfirmModal(
                {
                    "session_id": "sess-geo-01",
                    "items": [
                        {
                            "step_id": i,
                            "source_path": f"{tmp_path}/src_{i}.pdf",
                            "target_path": f"{tmp_path}/dst_{i}.pdf",
                            "operation_type": "move",
                            "status": "completed",
                        }
                        for i in range(1, 6)
                    ],
                }
            ),
            "rollback_error_modal": lambda: RollbackErrorModal(
                "Rollback Failed", "Error detail line\n" * 16
            ),
            "history_modal": lambda: HistoryModal(
                sessions=[
                    {
                        "session_id": f"h-{i}",
                        "created_at": "2026-01-01",
                        "base_dir": str(tmp_path),
                        "total_files": 5,
                        "status": "completed",
                    }
                    for i in range(5)
                ],
                base_dir=str(tmp_path),
            ),
            "audit_report_modal": lambda: AuditReportModal(
                report_data={
                    "base_dir": str(tmp_path),
                    "total_files": 7,
                    "verified_pass_count": 5,
                    "mismatch_fail_count": 2,
                    "skipped_count": 0,
                    "unverified_count": 0,
                    "records": [
                        {
                            "filename": f"doc_{i}.pdf",
                            "source_path": f"{tmp_path}/src/doc_{i}.pdf",
                            "target_path": f"{tmp_path}/dst/doc_{i}.pdf",
                            "status": "VERIFIED_PASS" if i < 5 else "MISMATCH_FAIL",
                        }
                        for i in range(7)
                    ],
                }
            ),
            "drop_plan_confirm_modal": lambda: DropPlanConfirmModal(
                "Move 6 files", [f"doc_{i}.pdf -> Finance/" for i in range(14)]
            ),
            "directory_select_modal": lambda: DirectorySelectModal(
                current_dir=str(tmp_path)
            ),
            "manual_path_fallback_modal": lambda: ManualPathFallbackModal(
                current_dir=str(tmp_path), reason="Native dialog unavailable"
            ),
            "wizard_modal": lambda: WizardModal(
                settings=settings, current_dir=str(tmp_path)
            ),
            "sample_playground_modal": lambda: SamplePlaygroundModal(
                settings=settings, target_dir=str(tmp_path)
            ),
            "cro_forensic_modal": lambda: CROForensicModal(
                settings=settings, base_dir=str(tmp_path)
            ),
        }

        modal_factories: list[tuple[str, Any]] = [
            (
                entry["id"],
                rich_overrides.get(
                    entry["id"],
                    lambda e=entry: e["factory"](settings=settings),
                ),
            )
            for entry in catalog_modals
        ]
        modal_factories.append(
            ("delete_rule_confirm_modal", lambda: DeleteRuleConfirmModal("invoice.*"))
        )

        for modal_id, factory in modal_factories:
            host = _ModalHostApp(settings=settings, base_dir=str(tmp_path))
            async with host.run_test(size=viewport) as pilot:
                modal = factory()
                name = type(modal).__name__
                await host.push_screen(modal)
                if name == "QuarantineVaultModal":
                    await _wait_for_modal_settled(host, modal, pilot)
                else:
                    await pilot.pause()

                if name in ("DropZoneModal", "CROForensicModal"):
                    help_btns = modal.query("#btn-help")
                    if help_btns:
                        help_btns.first().remove_class("hidden")
                        await pilot.pause()

                box = _find_modal_box(modal)
                assert box.styles.padding == Spacing(0, 1, 0, 1), (
                    f"{viewport} {name} ({modal_id}) expected compact padding Spacing(0, 1, 0, 1), "
                    f"got {box.styles.padding}"
                )

                bodies = list(modal.query(".modal-body"))
                if bodies:
                    assert isinstance(box, ModalBox), (
                        f"{viewport} {name} expected ModalBox outer container, got {box!r}"
                    )
                    assert box.max_scroll_y == 0, (
                        f"{viewport} {name} ModalBox overflowed with max_scroll_y={box.max_scroll_y}"
                    )
                    scroll_target = box._body_scroll_target()
                    assert scroll_target is not None, (
                        f"{viewport} {name} ModalBox._body_scroll_target() returned None"
                    )
                else:
                    assert modal_id == "command_palette_modal"

                # DuplicateReviewModal & InteractiveCollisionResolverModal: dropdown must stay above pinned footer
                if modal_id in ("duplicate_review_modal", "collision_resolver_modal"):
                    sel_id = (
                        "#select-action-dup_1"
                        if modal_id == "duplicate_review_modal"
                        else "#select-action-group_1"
                    )
                    action_sel = modal.query_one(sel_id, Select)
                    button_row = modal.query_one(".button-row")
                    if isinstance(box, ModalBox):
                        body_target = box._body_scroll_target(action_sel)
                        if body_target is not None:
                            assert body_target.region.bottom <= button_row.region.y, (
                                f"{viewport} {name} .modal-body ({body_target.region}) overlaps .button-row ({button_row.region})"
                            )
                        box.scroll_to_widget(action_sel, animate=False)
                        await pilot.pause()
                    assert action_sel.region.bottom <= button_row.region.y, (
                        f"{viewport} {name} {sel_id} ({action_sel.region}) overlaps .button-row ({button_row.region})"
                    )

                # First check pinned footer buttons (and all DropZoneModal buttons) WITHOUT scrolling
                for btn in modal.query(Button):
                    if not _is_visible(btn):
                        continue
                    in_pinned_footer = any(
                        "button-row" in anc.classes
                        or "modal-footer" in anc.classes
                        or "quarantine-button-row" in anc.classes
                        for anc in btn.ancestors_with_self
                    ) and not any("modal-body" in anc.classes for anc in btn.ancestors)
                    if in_pinned_footer or name == "DropZoneModal":
                        _assert_button_visible_and_hittestable(modal, btn, box.region)

                # Next check EVERY visible button across the modal (scrolling scrollable .modal-body controls into view)
                for btn in modal.query(Button):
                    if not _is_visible(btn):
                        continue
                    in_body = any("modal-body" in anc.classes for anc in btn.ancestors)
                    if (
                        in_body
                        and name != "DropZoneModal"
                        and isinstance(box, ModalBox)
                    ):
                        box.scroll_to_widget(btn, animate=False)
                        await pilot.pause()
                    _assert_button_visible_and_hittestable(modal, btn, box.region)

                if bodies and isinstance(box, ModalBox):
                    box.scroll_home(animate=False)
                    await pilot.pause()
                    target_after = box._body_scroll_target()
                    assert target_after is not None and target_after.scroll_y == 0

                # Narrow (58x24) vertical split-pane stacking and 3->2 column button grid reflow
                if viewport == (58, 24):
                    if name == "DropZoneModal":
                        dt_stage = modal.query_one("#dropzone-staging-table", DataTable)
                        meta_prev = modal.query_one("#dropzone-metadata-preview")
                        assert dt_stage.region.y < meta_prev.region.y
                        q_btns = [
                            b
                            for b in modal.query(".queue-row Button")
                            if _is_visible(b)
                        ]
                        assert len(q_btns) == 5
                        assert q_btns[0].region.x < q_btns[1].region.x
                        assert q_btns[2].region.y > q_btns[0].region.y
                    elif name == "QuarantineVaultModal":
                        t_pane = modal.query_one("#quarantine-table-pane")
                        d_pane = modal.query_one("#quarantine-detail-pane")
                        assert t_pane.region.y < d_pane.region.y
                        q_cells = [
                            w
                            for w in modal.query_one(".quarantine-button-row").children
                            if _is_visible(w)
                        ]
                        assert len(q_cells) == 6
                        assert q_cells[0].region.x < q_cells[1].region.x
                        assert q_cells[2].region.y > q_cells[0].region.y
                    elif name == "SamplePlaygroundModal":
                        l_pane = modal.query_one(".left-pane")
                        r_pane = modal.query_one(".right-pane")
                        assert l_pane.region.y < r_pane.region.y
                    elif name in ("SettingsModal", "ModelManagerModal"):
                        f_btns = [
                            b
                            for b in modal.query(".button-row Button")
                            if _is_visible(b)
                        ]
                        assert len(f_btns) >= 3
                        assert f_btns[0].region.x < f_btns[1].region.x
                        assert f_btns[2].region.y > f_btns[0].region.y

                for dt in modal.query(DataTable):
                    if not _is_visible(dt):
                        continue
                    _assert_datatable_min_rows(dt, min_rows=3)

    asyncio.run(_run())


def test_settings_modal_tab_scroll_home_forwarding(tmp_path: Path) -> None:
    """Verify SettingsModal keeps ModalBox.max_scroll_y == 0 and forwards scroll_home across TabPanes at 80x24 and 58x24."""

    async def _run() -> None:
        settings = AppSettings()
        settings._settings_model.AI_CONSENT_GRANTED = True
        for viewport in ((80, 24), (58, 24)):
            host = _ModalHostApp(settings=settings, base_dir=str(tmp_path))
            async with host.run_test(size=viewport) as pilot:
                modal = SettingsModal(settings=settings)
                await host.push_screen(modal)
                await pilot.pause()

                box = modal.query_one(".modal-box", ModalBox)
                assert box.max_scroll_y == 0
                active_pane = box._body_scroll_target()
                assert active_pane is not None
                assert active_pane.id == "tab-general"

                # Scroll down the active TabPane and verify ModalBox.scroll_home resets it to 0
                active_pane.scroll_end(animate=False)
                await pilot.pause()
                assert active_pane.max_scroll_y > 0
                assert active_pane.scroll_y > 0
                assert box.max_scroll_y == 0

                box.scroll_home(animate=False)
                await pilot.pause()
                assert active_pane.scroll_y == 0

    asyncio.run(_run())


def test_cro_forensic_and_migrated_modals_resize_breakpoints(tmp_path: Path) -> None:
    """Verify CROForensicModal preserves compact on 120x28 resize and migrated modals apply breakpoints."""

    async def _run() -> None:
        settings = AppSettings()
        host = _ModalHostApp(settings=settings, base_dir=str(tmp_path))
        async with host.run_test(size=(120, 40)) as pilot:
            cro_modal = CROForensicModal(settings=settings, base_dir=str(tmp_path))
            await host.push_screen(cro_modal)
            await pilot.pause()
            assert "compact" not in cro_modal.classes
            assert "narrow" not in cro_modal.classes

            # Height-only resize to 120x28 must set compact without self.size.height overwriting it
            await pilot.resize_terminal(120, 28)
            await pilot.pause()
            assert "compact" in cro_modal.classes
            assert "narrow" not in cro_modal.classes

            await pilot.resize_terminal(76, 24)
            await pilot.pause()
            assert "compact" in cro_modal.classes
            assert "narrow" in cro_modal.classes
            host.pop_screen()
            await pilot.pause()

            # DropPlanConfirmModal and RollbackErrorModal gain ResponsiveModalScreen classes
            for modal in (
                DropPlanConfirmModal("Move 2 files", ["a.pdf -> Finance/"]),
                RollbackErrorModal("Rollback Failed", "Details"),
            ):
                await host.push_screen(modal)
                await pilot.pause()
                assert "compact" in modal.classes
                assert "narrow" in modal.classes
                host.pop_screen()
                await pilot.pause()

            # InteractiveCollisionResolverModal uses NARROW_WIDTH_BREAKPOINT = 60
            await pilot.resize_terminal(70, 40)
            await pilot.pause()
            collision_modal = InteractiveCollisionResolverModal(duplicate_groups=[])
            await host.push_screen(collision_modal)
            await pilot.pause()
            assert "narrow" not in collision_modal.classes
            assert "compact" in collision_modal.classes

            await pilot.resize_terminal(58, 40)
            await pilot.pause()
            assert "narrow" in collision_modal.classes

    asyncio.run(_run())
