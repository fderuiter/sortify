"""Regression tests for ModalActionBar layout and ResponsiveModalScreen safe initial focus."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest
from textual.app import App, ComposeResult
from textual.containers import Vertical
from textual.widgets import Button, DataTable, Input, Label

from smart_autosorter.config import AppSettings
from smart_autosorter.ui.catalog import get_catalog_registry
from smart_autosorter.ui.layout import ModalActionBar, ModalBox, ResponsiveModalScreen
from smart_autosorter.ui.modals.daemon import DaemonWatchManagerModal
from smart_autosorter.ui.modals.edit import (
    DuplicateReviewModal,
    FilteredExecutionConfirmModal,
    InteractiveCollisionResolverModal,
    NewFolderModal,
    RenameModal,
)
from smart_autosorter.ui.modals.models import ModelManagerModal
from smart_autosorter.ui.modals.quarantine import QuarantineVaultModal
from smart_autosorter.ui.modals.reports import AuditReportModal
from smart_autosorter.ui.modals.sample_playground import SamplePlaygroundModal
from smart_autosorter.ui.modals.session import (
    MultiSessionRecoveryModal,
    RollbackConfirmModal,
    SessionRecoveryModal,
)


class _ModalHostApp(App[None]):
    """Minimal Textual host app for mounting modal screens in isolation."""

    def compose(self) -> ComposeResult:
        yield Label("Host")


class _ThreeZoneTestModal(ResponsiveModalScreen[str | None]):
    """Test modal exercising left, center, and right ModalActionBar slots."""

    SAFE_INITIAL_FOCUS = ("#tbl-items", "#btn-cancel")

    def __init__(self, *, with_rows: bool = False) -> None:
        super().__init__()
        self._with_rows = with_rows

    def compose(self) -> ComposeResult:
        with ModalBox(classes="modal-box"):
            with Vertical(classes="modal-body"):
                yield DataTable(id="tbl-items")
            yield ModalActionBar(
                left=[Button("Cancel", id="btn-cancel")],
                center=[Button("Inspect", id="btn-center")],
                right=[Button("Apply", id="btn-primary", variant="primary")],
            )

    def on_mount(self) -> None:
        super().on_mount()
        dt = self.query_one("#tbl-items", DataTable)
        dt.add_columns("Item")
        if self._with_rows:
            dt.add_row("Row 1")
        self._apply_safe_initial_focus()


def _is_visible(widget: Any) -> bool:
    return bool(
        widget.display
        and widget.region.width > 0
        and widget.region.height > 0
        and all(anc.display for anc in widget.ancestors)
    )


def _footer_buttons(modal: Any) -> list[Button]:
    """Return visible buttons inside the modal's footer action bar in DOM order."""
    bars = [
        bar
        for bar in modal.query(".modal-action-bar, .button-row, .quarantine-button-row")
        if not any("modal-body" in anc.classes for anc in bar.ancestors)
        and "batch-button-row" not in bar.classes
    ]
    if not bars:
        return []
    target_bar = bars[-1]
    return [b for b in target_bar.query(Button) if _is_visible(b)]


def _assert_leftmost_and_rightmost(
    modal: Any,
    left_id: str,
    right_id: str,
) -> None:
    """Assert left_id is the first visible footer button and right_id is last."""
    btns = _footer_buttons(modal)
    assert btns, f"No visible footer buttons found in {type(modal).__name__}"
    left_btn = modal.query_one(left_id, Button)
    right_btn = modal.query_one(right_id, Button)
    assert btns[0] is left_btn, (
        f"{type(modal).__name__}: expected {left_id} leftmost, got {[b.id for b in btns]}"
    )
    assert btns[-1] is right_btn, (
        f"{type(modal).__name__}: expected {right_id} rightmost, got {[b.id for b in btns]}"
    )
    if left_btn.region.y == right_btn.region.y:
        assert left_btn.region.x < right_btn.region.x, (
            f"{type(modal).__name__}: expected {left_id} x ({left_btn.region.x}) < "
            f"{right_id} x ({right_btn.region.x})"
        )


def test_modal_action_bar_slots_and_safe_focus_fallback() -> None:
    """ModalActionBar orders left/center/right slots and SAFE_INITIAL_FOCUS falls back on empty table."""

    async def _run() -> None:
        app = _ModalHostApp()
        async with app.run_test(size=(100, 30)) as pilot:
            # Empty table -> falls back to #btn-cancel
            m_empty = _ThreeZoneTestModal(with_rows=False)
            await app.push_screen(m_empty)
            await pilot.pause()

            assert m_empty.focused is m_empty.query_one("#btn-cancel", Button)
            btn_l = m_empty.query_one("#btn-cancel", Button)
            btn_c = m_empty.query_one("#btn-center", Button)
            btn_r = m_empty.query_one("#btn-primary", Button)
            assert btn_l.region.x < btn_c.region.x < btn_r.region.x
            app.pop_screen()
            await pilot.pause()

            # Non-empty table -> focuses #tbl-items
            m_rows = _ThreeZoneTestModal(with_rows=True)
            await app.push_screen(m_rows)
            await pilot.pause()
            assert m_rows.focused is m_rows.query_one("#tbl-items", DataTable)

    asyncio.run(_run())


def test_session_recovery_modal_shows_cancel_focuses_it_and_dismisses_on_enter() -> (
    None
):
    """SessionRecoveryModal shows #btn-cancel in both modes, focuses it, and dismisses with None on Enter."""

    async def _run() -> None:
        for can_resume in (True, False):
            app = _ModalHostApp()
            results: list[str | None] = []
            info = {
                "session_id": "sess_test_123",
                "base_dir": "/tmp/ws",
                "status": "in_progress" if can_resume else "partially_rolled_back",
                "can_resume": can_resume,
                "recovery_kind": "interrupted" if can_resume else "incomplete_undo",
                "conflict_summary": None if can_resume else "1 hash mismatch detected",
            }
            async with app.run_test(size=(100, 30)) as pilot:
                modal = SessionRecoveryModal(info)
                app.push_screen(modal, callback=results.append)
                await pilot.pause()

                btn_cancel = modal.query_one("#btn-cancel", Button)
                assert _is_visible(btn_cancel)
                assert modal.focused is btn_cancel

                # Verify two-zone ordering: Cancel & Help left of Clean/Rollback(/Resume)
                btn_help = modal.query_one("#btn-help", Button)
                btn_clean = modal.query_one("#btn-clean", Button)
                btn_rollback = modal.query_one("#btn-rollback", Button)
                assert btn_cancel.region.x < btn_help.region.x < btn_clean.region.x
                assert btn_clean.region.x < btn_rollback.region.x
                if can_resume:
                    btn_resume = modal.query_one("#btn-resume", Button)
                    assert _is_visible(btn_resume)
                    assert btn_rollback.region.x < btn_resume.region.x
                else:
                    btn_resume = modal.query_one("#btn-resume", Button)
                    assert btn_resume.disabled is True
                    assert btn_resume.display is False

                # Pressing Enter safely dismisses with None instead of mutating files
                await pilot.press("enter")
                await pilot.pause()
                assert results == [None]

    asyncio.run(_run())


def test_session_recovery_modal_narrow_and_compact_no_clipping() -> None:
    """SessionRecoveryModal action bar wraps cleanly without clipping at 80x24 and 58x24."""

    async def _run() -> None:
        info = {
            "session_id": "sess_narrow_1",
            "base_dir": "/tmp/ws",
            "status": "in_progress",
            "can_resume": True,
        }
        for viewport in ((80, 24), (58, 24)):
            app = _ModalHostApp()
            async with app.run_test(size=viewport) as pilot:
                modal = SessionRecoveryModal(info)
                await app.push_screen(modal)
                await pilot.pause()
                box = modal.query_one(".modal-box")
                for btn_id in (
                    "#btn-cancel",
                    "#btn-help",
                    "#btn-clean",
                    "#btn-rollback",
                    "#btn-resume",
                ):
                    btn = modal.query_one(btn_id, Button)
                    assert _is_visible(btn), f"{btn_id} invisible at {viewport}"
                    assert btn.region.x >= box.region.x
                    assert btn.region.right <= box.region.right
                    assert btn.region.bottom <= box.region.bottom

    asyncio.run(_run())


def test_multi_session_recovery_modal_safe_focus() -> None:
    """MultiSessionRecoveryModal focuses #sessions-table when rows exist and #btn-cancel when empty."""

    async def _run() -> None:
        app = _ModalHostApp()
        async with app.run_test(size=(100, 30)) as pilot:
            # With rows -> focuses #sessions-table
            sessions = [
                {
                    "session_id": "sess_a",
                    "base_dir": "/tmp/a",
                    "step_count": 3,
                    "status": "in_progress",
                },
                {
                    "session_id": "sess_b",
                    "base_dir": "/tmp/b",
                    "step_count": 2,
                    "status": "partially_rolled_back",
                    "recovery_kind": "incomplete_undo",
                    "can_resume": False,
                },
            ]
            modal_rows = MultiSessionRecoveryModal(sessions)
            await app.push_screen(modal_rows)
            await pilot.pause()
            assert modal_rows.focused is modal_rows.query_one(
                "#sessions-table", DataTable
            )
            assert modal_rows.focused is not modal_rows.query_one("#btn-resume", Button)
            assert modal_rows.focused is not modal_rows.query_one(
                "#btn-rollback", Button
            )
            _assert_leftmost_and_rightmost(modal_rows, "#btn-cancel", "#btn-resume")
            app.pop_screen()
            await pilot.pause()

            # Empty sessions -> focuses #btn-cancel
            modal_empty = MultiSessionRecoveryModal([])
            await app.push_screen(modal_empty)
            await pilot.pause()
            assert modal_empty.focused is modal_empty.query_one("#btn-cancel", Button)

    asyncio.run(_run())


def test_rollback_confirm_modal_focuses_cancel_clean_and_conflict(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """RollbackConfirmModal always focuses #btn-cancel-rollback for both clean and conflicting plans."""
    import smart_autosorter.core.session_catalog as sc

    clean_preview = {
        "steps": [
            {
                "step_id": 1,
                "status": "clean",
                "source_path": "/tmp/src/a.txt",
                "target_path": "/tmp/dst/a.txt",
                "restoration_path": "/tmp/src/a.txt",
            }
        ],
        "summary": {
            "total": 1,
            "clean": 1,
            "collision": 0,
            "missing_target": 0,
            "hash_mismatch": 0,
        },
    }
    conflict_preview = {
        "steps": [
            {
                "step_id": 1,
                "status": "hash_mismatch",
                "source_path": "/tmp/src/a.txt",
                "target_path": "/tmp/dst/a.txt",
                "restoration_path": "/tmp/src/a.txt",
            }
        ],
        "summary": {
            "total": 1,
            "clean": 0,
            "collision": 1,
            "missing_target": 0,
            "hash_mismatch": 1,
        },
    }

    async def _run() -> None:
        for preview in (clean_preview, conflict_preview):
            monkeypatch.setattr(
                sc, "preview_session_rollback", lambda *a, _p=preview, **kw: _p
            )
            app = _ModalHostApp()
            results: list[Any] = []
            async with app.run_test(size=(100, 30)) as pilot:
                modal = RollbackConfirmModal(
                    session_info={
                        "session_id": "sess_rb_1",
                        "base_dir": "/tmp/ws",
                        "step_count": 1,
                        "items": [
                            {
                                "step_id": 1,
                                "source_path": "/tmp/src/a.txt",
                                "target_path": "/tmp/dst/a.txt",
                            }
                        ],
                    },
                )
                app.push_screen(modal, callback=results.append)
                await pilot.pause()

                btn_cancel = modal.query_one("#btn-cancel-rollback", Button)
                btn_confirm = modal.query_one("#btn-confirm-rollback", Button)
                assert modal.focused is btn_cancel
                assert modal.focused is not btn_confirm
                _assert_leftmost_and_rightmost(
                    modal, "#btn-cancel-rollback", "#btn-confirm-rollback"
                )

                await pilot.press("enter")
                await pilot.pause()
                assert results == [None]

    asyncio.run(_run())


def test_filtered_execution_confirm_modal_focuses_cancel() -> None:
    """FilteredExecutionConfirmModal focuses Cancel in both visible>0 and visible==0 modes."""

    async def _run() -> None:
        for visible_count in (3, 0):
            app = _ModalHostApp()
            results: list[Any] = []
            async with app.run_test(size=(100, 30)) as pilot:
                modal = FilteredExecutionConfirmModal(
                    filter_query="invoice",
                    visible_included_count=visible_count,
                    hidden_included_count=4,
                    total_included_count=visible_count + 4,
                )
                app.push_screen(modal, callback=results.append)
                await pilot.pause()

                btn_cancel = modal.query_one("#btn-filtered-exec-cancel", Button)
                assert modal.focused is btn_cancel
                _assert_leftmost_and_rightmost(
                    modal, "#btn-filtered-exec-cancel", "#btn-filtered-exec-visible"
                )

                await pilot.press("enter")
                await pilot.pause()
                assert results == [None]

    asyncio.run(_run())


def test_all_seven_previously_inverted_modals_have_canonical_action_order(
    tmp_path: Path,
) -> None:
    """All seven previously inverted modals place Cancel/Close leftmost and primary actions rightmost."""
    settings = AppSettings()
    settings._settings_model.AI_CONSENT_GRANTED = True

    collision_groups = [
        {
            "group_id": "g1",
            "target_filename": "report.pdf",
            "target_dir": "Finance",
            "target_path": str(tmp_path / "Finance" / "report.pdf"),
            "default_action": "rename",
            "items": [
                {
                    "source_path": str(tmp_path / "report.pdf"),
                    "relative_source": "report.pdf",
                    "size_bytes": 100,
                }
            ],
        }
    ]
    dup_groups = [
        {
            "group_id": "d1",
            "target_filename": "dup.pdf",
            "target_dir": "Finance",
            "default_action": "trash_duplicates",
            "items": [
                {
                    "source_path": str(tmp_path / "dup1.pdf"),
                    "relative_source": "dup1.pdf",
                    "size_bytes": 100,
                },
                {
                    "source_path": str(tmp_path / "dup2.pdf"),
                    "relative_source": "dup2.pdf",
                    "size_bytes": 100,
                },
            ],
        }
    ]

    cases: list[tuple[Any, str, str]] = [
        (
            InteractiveCollisionResolverModal(collision_groups=collision_groups),
            "#btn-cancel-duplicates",
            "#btn-confirm-duplicates",
        ),
        (
            DuplicateReviewModal(duplicate_groups=dup_groups),
            "#btn-cancel-duplicates",
            "#btn-confirm-duplicates",
        ),
        (
            SamplePlaygroundModal(settings=settings, target_dir=str(tmp_path)),
            "#btn-close-playground",
            "#btn-commit-playground",
        ),
        (
            DaemonWatchManagerModal(settings=settings),
            "#btn-close",
            "#btn-daemon-start",
        ),
        (
            ModelManagerModal(settings=settings),
            "#btn-close",
            "#btn-start",
        ),
        (
            AuditReportModal(report_data={"base_dir": str(tmp_path), "records": []}),
            "#btn-close",
            "#btn-export-json",
        ),
        (
            QuarantineVaultModal(),
            "#btn-quarantine-close",
            "#btn-quarantine-release",
        ),
    ]

    async def _run() -> None:
        app = _ModalHostApp()
        async with app.run_test(size=(120, 36)) as pilot:
            for modal, left_id, right_id in cases:
                await app.push_screen(modal)
                await pilot.pause()
                _assert_leftmost_and_rightmost(modal, left_id, right_id)
                app.pop_screen()
                await pilot.pause()

    asyncio.run(_run())


def test_non_destructive_form_modals_keep_input_initial_focus() -> None:
    """Non-destructive form modals such as RenameModal and NewFolderModal still focus their text input."""

    async def _run() -> None:
        app = _ModalHostApp()
        async with app.run_test(size=(100, 30)) as pilot:
            rename_modal = RenameModal("notes.txt")
            await app.push_screen(rename_modal)
            await pilot.pause()
            assert isinstance(rename_modal.focused, Input)
            app.pop_screen()
            await pilot.pause()

            folder_modal = NewFolderModal()
            await app.push_screen(folder_modal)
            await pilot.pause()
            assert isinstance(folder_modal.focused, Input)

    asyncio.run(_run())


def test_catalog_modals_never_focus_destructive_buttons_and_keep_cancel_left() -> None:
    """Sweep all catalog modals to guard against destructive mount focus and inverted Cancel/Close order."""
    destructive_id_tokens = (
        "confirm-rollback",
        "confirm-delete",
        "confirm-drop",
        "confirm-duplicates",
        "filtered-exec-visible",
        "filtered-exec-full",
        "btn-resume",
        "btn-rollback",
        "btn-clean",
        "btn-delete",
        "btn-daemon-stop",
        "btn-daemon-remove",
        "btn-quarantine-dismiss",
        "btn-quarantine-release",
    )

    async def _run() -> None:
        settings = AppSettings()
        settings._settings_model.AI_CONSENT_GRANTED = True
        catalog_modals = [
            entry for entry in get_catalog_registry() if entry["category"] == "modal"
        ]
        assert catalog_modals

        app = _ModalHostApp()
        async with app.run_test(size=(120, 36)) as pilot:
            for entry in catalog_modals:
                modal = entry["factory"](settings)
                await app.push_screen(modal)
                await pilot.pause()

                focused = modal.focused
                if isinstance(focused, Button):
                    fid = focused.id or ""
                    assert focused.variant not in ("error", "warning"), (
                        f"{entry['id']} focused destructive button #{fid} (variant={focused.variant})"
                    )
                    assert not any(tok in fid for tok in destructive_id_tokens), (
                        f"{entry['id']} focused mutating button #{fid} on mount"
                    )

                btns = _footer_buttons(modal)
                if len(btns) >= 2:
                    cancel_indices = [
                        i
                        for i, b in enumerate(btns)
                        if (
                            "cancel" in (b.id or "").lower()
                            or "close" in (b.id or "").lower()
                            or "keep-editing" in (b.id or "").lower()
                        )
                        and "cancel-dl" not in (b.id or "").lower()
                        and "save-and-close" not in (b.id or "").lower()
                    ]
                    primary_indices = [
                        i
                        for i, b in enumerate(btns)
                        if b.variant in ("primary", "success", "error")
                        and i not in cancel_indices
                    ]
                    if cancel_indices and primary_indices:
                        assert max(cancel_indices) < max(primary_indices), (
                            f"{entry['id']}: Cancel/Close button should appear left of primary/destructive actions, "
                            f"got {[(b.id, b.variant) for b in btns]}"
                        )

                app.pop_screen()
                await pilot.pause()

    asyncio.run(_run())
