"""Regression tests verifying TUI history, undo, and audit export run off the event loop."""

from __future__ import annotations

import asyncio
import hashlib
import os
import shutil
import threading
from pathlib import Path
from typing import Any

import pytest
from textual.widgets import Button, Input, Label, Select

from smart_autosorter.config import AppSettings
from smart_autosorter.core.history import HistoryManager, open_session_history
from smart_autosorter.core.session_catalog import (
    can_undo_session,
    has_remaining_undo_moves,
    list_sessions,
)
from smart_autosorter.core.store import open_store
from smart_autosorter.ui.modals.session import HistoryModal, RollbackConfirmModal
from smart_autosorter.ui.tui import AutoSorterTUI


def _seed_store_with_completed_session(app_dir: Path, tmp_path: Path) -> dict[str, Any]:
    """Seed an isolated store with one completed move session and one rolled_back session."""
    ws = tmp_path / "workspace"
    ws.mkdir(parents=True, exist_ok=True)
    docs_dir = ws / "Docs"
    docs_dir.mkdir(parents=True, exist_ok=True)

    orig_file = ws / "report.txt"
    orig_file.write_text("report payload", encoding="utf-8")
    digest = hashlib.sha256(orig_file.read_bytes()).hexdigest()
    moved_file = docs_dir / "report.txt"

    store = open_store(app_dir, legacy_session_root=tmp_path / "no_legacy")
    with open_session_history(store) as hm:
        sid_rolled = hm.start_session(str(ws))
        seq_old = hm.moves.record_intent(
            sid_rolled,
            str(ws / "old.txt"),
            str(docs_dir / "old.txt"),
        )
        hm.moves.mark_done(sid_rolled, seq_old, str(docs_dir / "old.txt"))
        hm.complete_session(sid_rolled)
        hm._transition_session_status(sid_rolled, "rolled_back")

        sid_done = hm.start_session(str(ws))
        seq_done = hm.moves.record_intent(
            sid_done,
            str(orig_file),
            str(moved_file),
            src_sha256=digest,
        )
        shutil.move(str(orig_file), str(moved_file))
        hm.moves.mark_done(sid_done, seq_done, str(moved_file))
        hm.complete_session(sid_done)

    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    settings.AI_CONSENT_GRANTED = False
    return {
        "store": store,
        "workspace": ws,
        "orig_file": orig_file,
        "moved_file": moved_file,
        "sid_done": sid_done,
        "sid_rolled": sid_rolled,
        "settings": settings,
    }


def test_session_summary_dicts_precomputed_completed_move_count_skips_disk_probes(
    isolated_app_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Precomputed completed_move_count lets can_undo_session and has_remaining_undo_moves avoid SQLite probes."""
    ws = tmp_path / "ws_counts"
    ws.mkdir()
    store = open_store(isolated_app_dir, legacy_session_root=tmp_path / "no_legacy")

    with open_session_history(store) as hm:
        sid_done = hm.start_session(str(ws))
        seq_d = hm.moves.record_intent(
            sid_done, str(ws / "a.txt"), str(ws / "Docs" / "a.txt")
        )
        hm.moves.mark_done(sid_done, seq_d, str(ws / "Docs" / "a.txt"))
        hm.complete_session(sid_done)

        sid_intent = hm.start_session(str(ws))
        hm.moves.record_intent(
            sid_intent, str(ws / "b.txt"), str(ws / "Docs" / "b.txt")
        )
        hm.complete_session(sid_intent)

    by_id = {s["session_id"]: s for s in list_sessions(store)}
    assert by_id[sid_done]["completed_move_count"] == 1
    assert by_id[sid_done]["step_count"] == 1
    assert by_id[sid_intent]["completed_move_count"] == 0
    assert by_id[sid_intent]["step_count"] == 1

    def _forbid_probe(*_args: Any, **_kwargs: Any) -> bool:
        raise AssertionError("Unexpected synchronous SQLite probe")

    monkeypatch.setattr(
        "smart_autosorter.core.session_catalog._session_has_moves_in_states",
        _forbid_probe,
    )

    assert can_undo_session(by_id[sid_done], store=store) is True
    assert has_remaining_undo_moves(by_id[sid_done], store=store) is True
    assert can_undo_session(by_id[sid_intent], store=store) is True
    assert has_remaining_undo_moves(by_id[sid_intent], store=store) is False

    # Fallback still triggers when callers pass dicts without completed_move_count
    fallback_calls: list[tuple[str, ...]] = []

    def _record_probe(
        _entry: dict[str, Any], states: tuple[str, ...], **_kwargs: Any
    ) -> bool:
        fallback_calls.append(states)
        return True

    monkeypatch.setattr(
        "smart_autosorter.core.session_catalog._session_has_moves_in_states",
        _record_probe,
    )
    stripped = dict(by_id[sid_done])
    stripped.pop("completed_move_count")
    assert can_undo_session(stripped, store=store) is True
    assert has_remaining_undo_moves(stripped, store=store) is True
    assert fallback_calls == [("done", "verified", "intent"), ("done", "verified")]


@pytest.mark.anyio
async def test_action_open_history_and_audit_export_run_off_event_loop_thread(
    isolated_app_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """action_open_history opens immediately and runs list_sessions and export_audit_log on worker threads."""
    env = _seed_store_with_completed_session(isolated_app_dir, tmp_path)
    ui_thread_id = threading.get_ident()

    list_threads: list[int] = []
    export_threads: list[int] = []
    list_started = threading.Event()
    allow_list_finish = threading.Event()

    real_list_sessions = list_sessions

    def _wrapped_list_sessions(store: Any = None) -> list[dict[str, Any]]:
        list_threads.append(threading.get_ident())
        list_started.set()
        allow_list_finish.wait(timeout=5.0)
        return real_list_sessions(store=store)

    real_export = HistoryManager.export_audit_log

    def _wrapped_export(
        self: HistoryManager, *args: Any, **kwargs: Any
    ) -> dict[str, Any]:
        export_threads.append(threading.get_ident())
        return real_export(self, *args, **kwargs)

    monkeypatch.setattr(
        "smart_autosorter.core.session_catalog.list_sessions", _wrapped_list_sessions
    )
    monkeypatch.setattr(HistoryManager, "export_audit_log", _wrapped_export)

    app = AutoSorterTUI(settings=env["settings"], base_dir=str(env["workspace"]))
    announced: list[str] = []
    orig_announce = app.announce

    def _track_announce(
        message: str,
        priority: str = "polite",
        help_url: str | None = None,
    ) -> str:
        announced.append(str(message))
        return orig_announce(message, priority=priority, help_url=help_url)

    monkeypatch.setattr(app, "announce", _track_announce)

    export_path = tmp_path / "offload_audit.json"
    async with app.run_test(size=(120, 36)) as pilot:
        app.action_open_history()
        await pilot.pause()

        # Modal opens immediately in loading state while list_sessions is blocked on worker thread
        modal = app.screen
        assert isinstance(modal, HistoryModal)
        assert await asyncio.to_thread(list_started.wait, 5.0)
        assert modal._sessions_loading is True
        assert "Loading session history" in str(
            modal.query_one("#lbl-session-details", Label).render()
        )

        allow_list_finish.set()
        await app.workers.wait_for_complete()
        await pilot.pause()

        assert list_threads and all(tid != ui_thread_id for tid in list_threads)
        assert modal._sessions_loading is False
        assert modal.selected_session_id == env["sid_done"]

        modal.query_one("#select-history-format", Select).value = "json"
        modal.query_one("#input-history-path", Input).value = str(export_path)
        await pilot.pause()
        modal.query_one("#btn-export", Button).press()
        await pilot.pause()
        await app.workers.wait_for_complete()
        await pilot.pause()

    assert export_threads and all(tid != ui_thread_id for tid in export_threads)
    assert export_path.exists()
    assert any("Exporting audit log" in m for m in announced)
    assert any("Audit log exported" in m for m in announced)


@pytest.mark.anyio
async def test_action_undo_last_sort_runs_disk_lookup_off_event_loop_thread(
    isolated_app_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """action_undo_last_sort runs disk session lookup on a worker thread, not the UI thread."""
    env = _seed_store_with_completed_session(isolated_app_dir, tmp_path)
    ui_thread_id = threading.get_ident()
    list_threads: list[int] = []

    real_list_sessions = list_sessions

    def _wrapped_list_sessions(store: Any = None) -> list[dict[str, Any]]:
        list_threads.append(threading.get_ident())
        return real_list_sessions(store=store)

    monkeypatch.setattr(
        "smart_autosorter.core.session_catalog.list_sessions", _wrapped_list_sessions
    )

    app = AutoSorterTUI(settings=env["settings"], base_dir=str(env["workspace"]))
    async with app.run_test(size=(120, 36)) as pilot:
        await pilot.pause()
        app.action_undo_last_sort()
        await pilot.pause()
        await app.workers.wait_for_complete()
        await pilot.pause()

        assert list_threads and all(tid != ui_thread_id for tid in list_threads)
        assert isinstance(app.screen, RollbackConfirmModal)


@pytest.mark.anyio
async def test_history_modal_row_highlight_runs_zero_sqlite_or_exists_probes(
    isolated_app_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """HistoryModal._update_selected_session_view executes zero SQLite queries or os.path.exists calls."""
    env = _seed_store_with_completed_session(isolated_app_dir, tmp_path)
    sessions = list_sessions(env["store"])
    assert len(sessions) == 2

    app = AutoSorterTUI(settings=env["settings"], base_dir=str(env["workspace"]))
    async with app.run_test(size=(120, 36)) as pilot:
        modal = HistoryModal(sessions=sessions, base_dir=str(env["workspace"]))
        # Pre-seed move cache so highlight only exercises _update_selected_session_view
        for s in sessions:
            modal._session_moves_cache[str(s["session_id"])] = []
        app.push_screen(modal)
        await pilot.pause()

        def _forbid_db(*_args: Any, **_kwargs: Any) -> Any:
            raise AssertionError("Row highlight must not open SQLite")

        def _forbid_exists(path: Any) -> bool:
            raise AssertionError(
                f"Row highlight must not call os.path.exists({path!r})"
            )

        monkeypatch.setattr(
            "smart_autosorter.core.db_conn.get_db_connection", _forbid_db
        )
        monkeypatch.setattr(os.path, "exists", _forbid_exists)

        assert modal.select_session(env["sid_rolled"])
        assert modal.query_one("#btn-rollback-session", Button).disabled is True
        assert modal.select_session(env["sid_done"])
        assert modal.query_one("#btn-rollback-session", Button).disabled is False


@pytest.mark.anyio
async def test_history_modal_rollback_reload_runs_on_worker_thread(
    isolated_app_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Post-rollback list_sessions refresh runs inside run_rollback_worker, not on the UI thread."""
    env = _seed_store_with_completed_session(isolated_app_dir, tmp_path)
    sessions = list_sessions(env["store"])
    ui_thread_id = threading.get_ident()
    list_threads: list[int] = []

    real_list_sessions = list_sessions

    def _wrapped_list_sessions(store: Any = None) -> list[dict[str, Any]]:
        list_threads.append(threading.get_ident())
        return real_list_sessions(store=store)

    app = AutoSorterTUI(settings=env["settings"], base_dir=str(env["workspace"]))
    async with app.run_test(size=(120, 36)) as pilot:
        modal = HistoryModal(sessions=sessions, base_dir=str(env["workspace"]))
        app.push_screen(modal)
        await pilot.pause()

        monkeypatch.setattr(
            "smart_autosorter.core.session_catalog.list_sessions",
            _wrapped_list_sessions,
        )

        modal._rollback_in_progress = True
        worker = modal.run_rollback_worker(env["sid_done"])
        await worker.wait()
        await pilot.pause()

        assert list_threads and all(tid != ui_thread_id for tid in list_threads)
        assert env["orig_file"].exists()
        assert not env["moved_file"].exists()
        assert modal.has_mutations is True
