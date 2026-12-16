"""Regression tests for cancelled session lifecycle, undo selection, and HistoryModal filter."""

from __future__ import annotations

import argparse
import asyncio
import json
import time
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from textual.widgets import Button, DataTable, Select

from smart_autosorter.cli.undo_cli import execute_undo_command
from smart_autosorter.config import AppSettings
from smart_autosorter.core.db import DBWorker
from smart_autosorter.core.db_conn import clear_connection_cache, get_db_connection
from smart_autosorter.core.exceptions import InvalidStateTransitionError
from smart_autosorter.core.history import (
    ABANDONED,
    ACTIVE,
    CANCELLED,
    COMPLETED,
    FAILED_STATUS,
    PARTIALLY_ROLLED_BACK,
    ROLLED_BACK,
    SessionStateMachine,
)
from smart_autosorter.core.mover import AsyncMoveEngine, MoveEngineState
from smart_autosorter.core.pipeline import (
    DropBatchCoordinator,
    DropBatchGroupPlan,
    DropBatchPlan,
    DropBatchPlanItem,
    SortPipeline,
)
from smart_autosorter.core.session_catalog import (
    UNDOABLE_SESSION_STATUSES,
    UNFINISHED_STATUSES,
    find_abandoned_sessions,
    has_remaining_undo_moves,
    list_sessions,
    select_latest_undoable_session,
)
from smart_autosorter.core.store import open_store
from smart_autosorter.ui.modals.session import HistoryModal, RollbackConfirmModal
from smart_autosorter.ui.tui import AutoSorterTUI


@pytest.fixture
def isolated_store_env(tmp_path: Path):
    """Create an isolated SQLCipher store, DBWorker, HistoryManager, and workspace."""
    clear_connection_cache()
    app_dir = tmp_path / "app_store"
    app_dir.mkdir(parents=True, exist_ok=True)
    worker = DBWorker()
    store = open_store(app_dir=app_dir)
    database = store.database(worker)
    cache = store.cache(worker)
    history = store.history(database, cache)
    workspace = tmp_path / "workspace"
    workspace.mkdir(parents=True, exist_ok=True)

    yield {
        "tmp_path": tmp_path,
        "workspace": workspace,
        "store": store,
        "worker": worker,
        "db": database,
        "history": history,
        "db_path": str(store.path),
    }

    worker.stop()
    clear_connection_cache()


def test_cancelled_lifecycle_transitions_and_audit_metadata(
    isolated_store_env: dict[str, Any],
) -> None:
    """SessionStateMachine and HistoryManager.cancel_session validate transitions and log audit metadata."""
    sm = SessionStateMachine()
    assert sm.CANCELLED == "cancelled"

    for dst in (
        CANCELLED,
        ROLLED_BACK,
        PARTIALLY_ROLLED_BACK,
        FAILED_STATUS,
        ABANDONED,
    ):
        sm.validate_transition(CANCELLED, dst)
    sm.validate_transition(ACTIVE, CANCELLED)

    for invalid_dst in (ACTIVE, COMPLETED):
        with pytest.raises(InvalidStateTransitionError):
            sm.validate_transition(CANCELLED, invalid_dst)

    history = isolated_store_env["history"]
    workspace = str(isolated_store_env["workspace"])
    sid = history.start_session(workspace)
    history.cancel_session(sid, metadata={"reason": "user_cancelled", "moved_count": 2})

    conn = get_db_connection(isolated_store_env["db_path"])
    row = conn.execute(
        "SELECT status FROM sessions WHERE session_id = ?", (sid,)
    ).fetchone()
    assert row is not None
    assert row[0] == CANCELLED

    audit_row = conn.execute(
        "SELECT previous_status, new_status, metadata "
        "FROM session_lifecycle_audit WHERE session_id = ? ORDER BY id DESC LIMIT 1",
        (sid,),
    ).fetchone()
    assert audit_row is not None
    assert audit_row[0] == ACTIVE
    assert audit_row[1] == CANCELLED
    parsed_meta = json.loads(audit_row[2])
    assert parsed_meta["reason"] == "user_cancelled"
    assert parsed_meta["moved_count"] == 2


def test_mover_cancel_after_one_move_marks_session_cancelled(
    isolated_store_env: dict[str, Any],
) -> None:
    """Cancelling AsyncMoveEngine.execute after 1 moved file transitions session to cancelled with audit entry."""
    workspace: Path = isolated_store_env["workspace"]
    file_a = workspace / "a.txt"
    file_b = workspace / "b.txt"
    file_a.write_text("alpha", encoding="utf-8")
    file_b.write_text("beta", encoding="utf-8")

    plan: dict[str, Any] = {
        "Docs": {
            "a.txt": {"__type__": "file", "filepath": str(file_a)},
            "b.txt": {"__type__": "file", "filepath": str(file_b)},
        }
    }

    checks = 0

    def cancel_after_first_chunk() -> bool:
        nonlocal checks
        checks += 1
        # batch_size=1: return False before chunk 0 starts, True once chunk 0 completes.
        return checks >= 2

    engine = AsyncMoveEngine(max_workers=1)
    summary = engine.execute(
        str(workspace),
        plan,
        isolated_store_env["db"],
        history_manager=isolated_store_env["history"],
        batch_size=1,
        cancel_check=cancel_after_first_chunk,
    )

    assert summary["cancelled"] is True
    assert summary["state"] == MoveEngineState.CANCELLED
    sid = summary["session_id"]
    assert isinstance(sid, str) and sid
    assert summary["real_move_count"] >= 1

    conn = get_db_connection(isolated_store_env["db_path"])
    row = conn.execute(
        "SELECT status FROM sessions WHERE session_id = ?", (sid,)
    ).fetchone()
    assert row is not None
    assert row[0] == CANCELLED

    audit_rows = conn.execute(
        "SELECT new_status, metadata FROM session_lifecycle_audit WHERE session_id = ? ORDER BY id DESC",
        (sid,),
    ).fetchall()
    assert any(r[0] == CANCELLED for r in audit_rows)


def test_mover_cancel_after_zero_moves_marks_session_abandoned(
    isolated_store_env: dict[str, Any],
) -> None:
    """Cancelling AsyncMoveEngine.execute before any file moves marks the session abandoned."""
    workspace: Path = isolated_store_env["workspace"]
    file_a = workspace / "a.txt"
    file_a.write_text("alpha", encoding="utf-8")

    plan: dict[str, Any] = {
        "Docs": {
            "a.txt": {"__type__": "file", "filepath": str(file_a)},
        }
    }

    engine = AsyncMoveEngine(max_workers=1)
    summary = engine.execute(
        str(workspace),
        plan,
        isolated_store_env["db"],
        history_manager=isolated_store_env["history"],
        batch_size=1,
        cancel_check=lambda: True,
    )

    assert summary["cancelled"] is True
    assert summary["real_move_count"] == 0
    assert summary["session_id"] is None
    assert file_a.exists()

    conn = get_db_connection(isolated_store_env["db_path"])
    rows = conn.execute("SELECT status FROM sessions").fetchall()
    assert rows
    assert all(r[0] == ABANDONED for r in rows)


def test_batch_execution_cancel_calls_cancel_session_when_moves_recorded(
    isolated_store_env: dict[str, Any],
) -> None:
    """Multi-root batch execution calls cancel_session when cancelled=True and total_recorded > 0."""
    root1 = isolated_store_env["workspace"] / "root1"
    root2 = isolated_store_env["workspace"] / "root2"
    root1.mkdir()
    root2.mkdir()
    f1 = root1 / "one.txt"
    f2 = root2 / "two.txt"
    f1.write_text("one", encoding="utf-8")
    f2.write_text("two", encoding="utf-8")

    history = isolated_store_env["history"]
    db = isolated_store_env["db"]
    settings = AppSettings(
        filepath=str(isolated_store_env["tmp_path"] / "settings.json")
    )

    class _FakeSession:
        def __init__(self, base_dir: Path, should_cancel: bool) -> None:
            self.base_dir = str(base_dir)
            self.history_manager = history
            self.db = db
            self._should_cancel = should_cancel

        def execute_moves(
            self,
            plan: dict[str, Any],
            *,
            session_id: str | None = None,
            **kwargs: Any,
        ) -> dict[str, Any]:
            assert session_id is not None
            dst_path = str(Path(self.base_dir) / "Docs" / "one.txt")
            seq = history.moves.record_intent(session_id, str(f1), dst_path)
            history.moves.mark_done(session_id, seq, dst_path)
            return {
                "moves": 1,
                "cancelled": self._should_cancel,
                "audit_report": {"records": []},
            }

        def close(self) -> None:
            pass

    sess1 = _FakeSession(root1, should_cancel=True)
    sess2 = _FakeSession(root2, should_cancel=False)
    pipe1 = SortPipeline(sess1)
    pipe2 = SortPipeline(sess2)

    grp1 = DropBatchGroupPlan(
        source_root=str(root1),
        rel_files=["one.txt"],
        target_paths=["one.txt"],
        session=sess1,
        pipeline=pipe1,
        plan={"Docs": {"one.txt": {"__type__": "file", "filepath": str(f1)}}},
        re_rooted=False,
        was_dir=True,
    )
    grp2 = DropBatchGroupPlan(
        source_root=str(root2),
        rel_files=["two.txt"],
        target_paths=["two.txt"],
        session=sess2,
        pipeline=pipe2,
        plan={"Docs": {"two.txt": {"__type__": "file", "filepath": str(f2)}}},
        re_rooted=False,
        was_dir=True,
    )
    batch_plan = DropBatchPlan(
        validated_paths=[str(f1), str(f2)],
        issues=[],
        resolved_dest=None,
        groups=[grp1, grp2],
        items=[
            DropBatchPlanItem(
                item_id="1",
                queue_priority=0,
                source_root=str(root1),
                source_path=str(f1),
                dest_base_dir=str(root1),
                target_folder="Docs",
                target_filename="one.txt",
                dest_path=str(root1 / "Docs" / "one.txt"),
            ),
            DropBatchPlanItem(
                item_id="2",
                queue_priority=1,
                source_root=str(root2),
                source_path=str(f2),
                dest_base_dir=str(root2),
                target_folder="Docs",
                target_filename="two.txt",
                dest_path=str(root2 / "Docs" / "two.txt"),
            ),
        ],
    )

    coordinator = DropBatchCoordinator(settings)
    result = coordinator.execute_batch(batch_plan)
    assert result.cancelled is True
    assert result.session_id is not None

    conn = get_db_connection(isolated_store_env["db_path"])
    row = conn.execute(
        "SELECT status FROM sessions WHERE session_id = ?", (result.session_id,)
    ).fetchone()
    assert row is not None
    assert row[0] == CANCELLED


def test_session_catalog_cancelled_undoable_and_not_abandoned(
    isolated_store_env: dict[str, Any],
) -> None:
    """Cancelled sessions are undoable, excluded from find_abandoned_sessions, and non-undoable after rollback."""
    assert "cancelled" in UNDOABLE_SESSION_STATUSES
    assert "cancelled" not in UNFINISHED_STATUSES

    workspace: Path = isolated_store_env["workspace"]
    src_file = workspace / "doc.txt"
    dst_dir = workspace / "Docs"
    dst_dir.mkdir()
    dst_file = dst_dir / "doc.txt"
    dst_file.write_text("payload", encoding="utf-8")

    history = isolated_store_env["history"]
    store = isolated_store_env["store"]
    sid = history.start_session(str(workspace))
    seq = history.moves.record_intent(sid, str(src_file), str(dst_file))
    history.moves.mark_done(sid, seq, str(dst_file))
    history.moves.mark_verified(sid, seq)
    history.cancel_session(sid, metadata={"reason": "user_cancelled", "moved_count": 1})

    abandoned = find_abandoned_sessions(store=store)
    assert all(item["session_id"] != sid for item in abandoned)

    sessions = list_sessions(store=store)
    entry = next(s for s in sessions if s["session_id"] == sid)
    assert entry["status"] == CANCELLED
    assert has_remaining_undo_moves(entry, store=store) is True

    # Roll back the cancelled session and verify has_remaining_undo_moves becomes False
    history.rollback(sid)
    sessions_after = list_sessions(store=store)
    entry_after = next(s for s in sessions_after if s["session_id"] == sid)
    assert entry_after["status"] == ROLLED_BACK
    assert has_remaining_undo_moves(entry_after, store=store) is False


def test_latest_undo_selector_and_cli_prefer_newer_cancelled_over_older_completed(
    isolated_store_env: dict[str, Any],
    capsys: pytest.CaptureFixture[str],
) -> None:
    """select_latest_undoable_session and CLI undo --latest pick newer cancelled over older completed."""
    workspace: Path = isolated_store_env["workspace"]
    history = isolated_store_env["history"]
    store = isolated_store_env["store"]

    older_sid = history.start_session(str(workspace))
    old_dst = str(workspace / "Docs" / "old.txt")
    seq_old = history.moves.record_intent(
        older_sid, str(workspace / "old.txt"), old_dst
    )
    history.moves.mark_done(older_sid, seq_old, old_dst)
    history.moves.mark_verified(older_sid, seq_old)
    history.complete_session(older_sid)

    # Ensure strictly newer timestamp for the cancelled session
    time.sleep(0.02)
    newer_sid = history.start_session(str(workspace))
    new_dst = str(workspace / "Docs" / "new.txt")
    seq_new = history.moves.record_intent(
        newer_sid, str(workspace / "new.txt"), new_dst
    )
    history.moves.mark_done(newer_sid, seq_new, new_dst)
    history.moves.mark_verified(newer_sid, seq_new)
    history.cancel_session(newer_sid, metadata={"reason": "user_cancelled"})

    sessions = list_sessions(store=store)
    selected = select_latest_undoable_session(
        sessions, store=store, base_dir=str(workspace)
    )
    assert selected is not None
    assert selected["session_id"] == newer_sid

    args = argparse.Namespace(
        list=False,
        list_moves=True,
        dry_run=False,
        latest=True,
        session_id=None,
        export=None,
        format=None,
        ledger_db=None,
        json=True,
        step_ids=None,
        files=None,
        force=False,
        yes=True,
    )
    settings = AppSettings(
        filepath=str(isolated_store_env["tmp_path"] / "settings.json")
    )
    with (
        patch(
            "smart_autosorter.core.session_catalog.get_session_moves",
            return_value=[
                {"step_id": 1, "source_path": "new.txt", "target_path": "Docs/new.txt"}
            ],
        ),
        pytest.raises(SystemExit) as exit_info,
    ):
        execute_undo_command(
            args,
            settings,
            list_sessions_fn=lambda: list_sessions(store=store),
        )
    assert exit_info.value.code == 0
    out = capsys.readouterr().out
    payload = json.loads(out)
    assert payload["session_id"] == newer_sid


@pytest.mark.xdist_group(name="tui_snapshots_layout")
def test_tui_ctrl_z_selects_newer_cancelled_and_history_modal_filters_cancelled(
    tmp_path: Path,
) -> None:
    """TUI Ctrl+Z opens RollbackConfirmModal for newer cancelled session; HistoryModal filters Cancelled."""

    async def _run() -> None:
        settings = AppSettings(filepath=str(tmp_path / "settings.json"))
        settings._settings_model.AI_CONSENT_GRANTED = True
        app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path))

        sessions_fixture: list[dict[str, Any]] = [
            {
                "session_id": "cancelled-newest-1234",
                "timestamp": 2000.0,
                "base_dir": str(tmp_path),
                "status": "cancelled",
                "step_count": 2,
                "file_count": 2,
                "completed_move_count": 2,
                "trashed_count": 0,
            },
            {
                "session_id": "completed-older-5678",
                "timestamp": 1000.0,
                "base_dir": str(tmp_path),
                "status": "completed",
                "step_count": 3,
                "file_count": 3,
                "completed_move_count": 3,
                "trashed_count": 0,
            },
        ]

        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause()
            with (
                patch(
                    "smart_autosorter.core.session_catalog.list_sessions",
                    return_value=sessions_fixture,
                ),
                patch(
                    "smart_autosorter.core.session_catalog.get_session_moves",
                    return_value=[],
                ),
            ):
                app.action_undo_last_sort(force_disk_rollback=True)
                for _ in range(40):
                    await pilot.pause(0.05)
                    if isinstance(app.screen, RollbackConfirmModal):
                        break

                assert isinstance(app.screen, RollbackConfirmModal)
                assert app.screen.session_info["session_id"] == "cancelled-newest-1234"
                app.pop_screen()
                await pilot.pause()

                modal = HistoryModal(sessions=sessions_fixture)
                app.push_screen(modal)
                await pilot.pause()

                status_select = modal.query_one("#history-status-filter", Select)
                status_select.value = "cancelled"
                await pilot.pause()

                dt = modal.query_one("#history-sessions-table", DataTable)
                assert dt.row_count == 1
                assert len(modal.filtered_sessions) == 1
                assert (
                    modal.filtered_sessions[0]["session_id"] == "cancelled-newest-1234"
                )
                btn_undo = modal.query_one("#btn-rollback-session", Button)
                assert btn_undo.disabled is False

    asyncio.run(_run())
