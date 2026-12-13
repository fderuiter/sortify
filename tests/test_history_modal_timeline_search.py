"""Tests for HistoryModal master-detail timeline, move search, rescan wiring, and empty rollback guard."""

import asyncio
import json
import sqlite3
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest
from textual.widgets import Button, DataTable, Input, Select

from app.config import AppSettings
from app.core.db_conn import get_db_connection
from app.core.history import open_session_history
from app.core.moves import list_session_moves_readonly, search_moves_by_path
from app.core.session_catalog import list_sessions
from app.core.store import open_store
from app.ui.heading import Heading
from app.ui.modals.session import HistoryModal, RollbackConfirmModal
from app.ui.tui import AutoSorterTUI


def _seed_multi_session_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> dict[str, Any]:
    """Create an isolated store with completed, rolled_back, abandoned, trashed, and undo_snapshot sessions."""
    app_dir = tmp_path / "app_data"
    app_dir.mkdir(parents=True, exist_ok=True)
    ws = tmp_path / "workspace"
    ws.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("AUTOSORTER_APP_DIR", str(app_dir))

    store = open_store(app_dir, legacy_session_root=tmp_path / "no_legacy")
    docs_dir = ws / "Docs"
    docs_dir.mkdir(parents=True, exist_ok=True)
    target_invoice = docs_dir / "invoice_2026.pdf"
    target_invoice.write_bytes(b"invoice-bytes-2026")
    src_invoice = ws / "invoice_2026.pdf"

    with open_session_history(store) as hm:
        # Session 1 (older, rolled_back)
        s_rolled = hm.start_session(str(ws))
        seq_r1 = hm.moves.record_intent(
            s_rolled,
            str(ws / "old_contract.pdf"),
            str(ws / "Legal" / "old_contract.pdf"),
        )
        hm.moves.mark_done(s_rolled, seq_r1, str(ws / "Legal" / "old_contract.pdf"))
        hm.complete_session(s_rolled)
        hm.state_machine.transition(s_rolled, "rolled_back")

        # Session 2 (abandoned with failed + intent rows)
        s_abandoned = hm.start_session(str(ws))
        seq_a1 = hm.moves.record_intent(
            s_abandoned,
            str(ws / "abandoned_receipt.pdf"),
            str(ws / "Finance" / "abandoned_receipt.pdf"),
        )
        hm.moves.mark_failed(s_abandoned, seq_a1, "FAILED_CONFLICT: destination exists")
        hm.state_machine.transition(s_abandoned, "abandoned")

        # Session 3 (newest completed, with real files on disk + 1 exported_to_trash)
        s_completed = hm.start_session(str(ws))
        seq_c1 = hm.moves.record_intent(
            s_completed,
            str(src_invoice),
            str(target_invoice),
        )
        hm.moves.mark_done(s_completed, seq_c1, str(target_invoice))
        hm.moves.mark_verified(s_completed, seq_c1)

        seq_c2 = hm.moves.record_intent(
            s_completed,
            str(ws / "invoice_2026_dup.pdf"),
            str(ws / ".trash" / "invoice_2026_dup.pdf"),
        )
        hm.moves.mark_done(
            s_completed, seq_c2, str(ws / ".trash" / "invoice_2026_dup.pdf")
        )
        hm.moves.mark_exported_to_trash(s_completed, seq_c2)
        hm.complete_session(s_completed)

        # Session 4 (internal undo_snapshot - must never appear in HistoryModal or search)
        s_snap = hm.start_session(str(ws))
        seq_sn = hm.moves.record_intent(
            s_snap,
            str(ws / "invoice_snapshot_hidden.pdf"),
            str(ws / "Hidden" / "invoice_snapshot_hidden.pdf"),
        )
        hm.moves.mark_done(
            s_snap, seq_sn, str(ws / "Hidden" / "invoice_snapshot_hidden.pdf")
        )

    conn = get_db_connection(str(store.path))
    with conn:
        conn.execute(
            "UPDATE sessions SET status = 'undo_snapshot', timestamp = ? WHERE session_id = ?",
            (1700009999.0, s_snap),
        )
        conn.execute(
            "UPDATE sessions SET timestamp = ? WHERE session_id = ?",
            (1700001000.0, s_rolled),
        )
        conn.execute(
            "UPDATE sessions SET timestamp = ? WHERE session_id = ?",
            (1700002000.0, s_abandoned),
        )
        conn.execute(
            "UPDATE sessions SET timestamp = ? WHERE session_id = ?",
            (1700003000.0, s_completed),
        )

    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    settings.AI_CONSENT_GRANTED = False

    return {
        "store": store,
        "db_path": str(store.path),
        "workspace": ws,
        "settings": settings,
        "s_rolled": s_rolled,
        "s_abandoned": s_abandoned,
        "s_completed": s_completed,
        "s_snap": s_snap,
        "src_invoice": src_invoice,
        "target_invoice": target_invoice,
    }


def test_search_moves_by_path_canonical_and_legacy_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """search_moves_by_path matches src/dst case-insensitively, excludes undo_snapshot, and falls back to legacy step_ledger."""
    env = _seed_multi_session_store(tmp_path, monkeypatch)
    db_path = env["db_path"]

    # Case-insensitive match on canonical moves table; undo_snapshot must be excluded
    hits = search_moves_by_path(db_path, "INVOICE_2026")
    assert list(hits.keys()) == [env["s_completed"]]
    assert len(hits[env["s_completed"]]) == 2
    assert env["s_snap"] not in hits

    # Match on dst directory fragment for rolled_back session
    legal_hits = search_moves_by_path(db_path, "legal/old_contract")
    assert list(legal_hits.keys()) == [env["s_rolled"]]

    # Legacy step_ledger fallback for a session with no canonical moves rows
    legacy_db = tmp_path / "legacy.db"
    conn = sqlite3.connect(str(legacy_db))
    with conn:
        conn.execute(
            "CREATE TABLE sessions (session_id TEXT PRIMARY KEY, timestamp REAL, base_dir TEXT, status TEXT)"
        )
        conn.execute(
            "CREATE TABLE step_ledger (step_id INTEGER PRIMARY KEY, session_id TEXT, source_path TEXT, target_path TEXT, file_hash TEXT, timestamp REAL)"
        )
        conn.execute(
            "INSERT INTO sessions VALUES ('legacy_sess_1', 1700000001.0, '/legacy', 'completed')"
        )
        conn.execute(
            "INSERT INTO step_ledger VALUES (1, 'legacy_sess_1', '/legacy/tax_2025.pdf', '/legacy/Finance/tax_2025.pdf', 'abc', 1700000001.0)"
        )
    conn.close()

    legacy_hits = search_moves_by_path(str(legacy_db), "TAX_2025")
    assert list(legacy_hits.keys()) == ["legacy_sess_1"]
    assert legacy_hits["legacy_sess_1"][0]["source_path"] == "/legacy/tax_2025.pdf"

    legacy_rows = list_session_moves_readonly(str(legacy_db), "legacy_sess_1")
    assert len(legacy_rows) == 1
    assert legacy_rows[0]["target_path"] == "/legacy/Finance/tax_2025.pdf"

    # Windows backslash paths stored in SQLite must still match forward-slash queries
    win_db = tmp_path / "win_paths.db"
    wconn = sqlite3.connect(str(win_db))
    with wconn:
        wconn.execute(
            "CREATE TABLE sessions (session_id TEXT PRIMARY KEY, timestamp REAL, base_dir TEXT, status TEXT)"
        )
        wconn.execute(
            "CREATE TABLE moves (session_id TEXT, seq INTEGER, src TEXT, dst TEXT, src_sha256 TEXT, size INTEGER, displaced TEXT, state TEXT, error TEXT, created_at REAL, updated_at REAL)"
        )
        wconn.execute(
            "INSERT INTO sessions VALUES ('win_sess_1', 1700000002.0, 'C:\\ws', 'rolled_back')"
        )
        wconn.execute(
            "INSERT INTO moves VALUES ('win_sess_1', 1, 'C:\\ws\\old_contract.pdf', 'C:\\ws\\Legal\\old_contract.pdf', 'abc', 12, NULL, 'done', NULL, 1700000002.0, 1700000002.0)"
        )
    wconn.close()

    win_hits = search_moves_by_path(str(win_db), "legal/old_contract")
    assert list(win_hits.keys()) == ["win_sess_1"]
    win_hits_bs = search_moves_by_path(str(win_db), r"legal\old_contract")
    assert list(win_hits_bs.keys()) == ["win_sess_1"]

    # Rich markup rendering must not crash when a backslash precedes a highlight tag
    from rich.text import Text

    rendered = HistoryModal._format_highlighted_path(
        r"Legal\old_contract.pdf", "", "old_contract"
    )
    parsed = Text.from_markup(rendered)
    assert parsed.plain == r"Legal\old_contract.pdf"
    assert any(span.style == "bold black on yellow" for span in parsed.spans)

    rendered_slash = HistoryModal._format_highlighted_path(
        r"Legal\old_contract.pdf", "", "legal/old_contract"
    )
    parsed_slash = Text.from_markup(rendered_slash)
    assert parsed_slash.plain == r"Legal\old_contract.pdf"
    assert any(span.style == "bold black on yellow" for span in parsed_slash.spans)


def test_unwind_session_empty_selected_step_ids_preserves_status(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """HistoryManager.unwind_session() with selected_step_ids=[] returns 0 without changing session status."""
    env = _seed_multi_session_store(tmp_path, monkeypatch)
    with open_session_history(env["store"]) as hm:
        restored = hm.unwind_session(env["s_completed"], selected_step_ids=[])
        assert restored == 0

    conn = get_db_connection(env["db_path"])
    row = conn.execute(
        "SELECT status FROM sessions WHERE session_id = ?", (env["s_completed"],)
    ).fetchone()
    assert row is not None
    assert row[0] == "completed"
    # File on disk remains untouched
    assert env["target_invoice"].exists()
    assert not env["src_invoice"].exists()


@pytest.mark.anyio
async def test_history_modal_timeline_defaults_and_readonly_move_inspection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """HistoryModal shows timestamped timeline, auto-selects newest session, and inspects rolled_back/abandoned/trashed moves."""
    env = _seed_multi_session_store(tmp_path, monkeypatch)
    sessions = list_sessions(env["store"])
    app = AutoSorterTUI(settings=env["settings"], base_dir=str(env["workspace"]))

    async with app.run_test(size=(120, 36)) as pilot:
        modal = HistoryModal(sessions=sessions, base_dir=str(env["workspace"]))
        app.push_screen(modal)
        await pilot.pause()
        await app.workers.wait_for_complete()
        await pilot.pause()

        # Newest non-snapshot session is selected by default; undo_snapshot is excluded
        assert modal.selected_session_id == env["s_completed"]
        assert [s["session_id"] for s in modal.sessions] == [
            env["s_completed"],
            env["s_abandoned"],
            env["s_rolled"],
        ]

        dt_sessions = modal.query_one("#history-sessions-table", DataTable)
        assert dt_sessions.row_count == 3

        btn_undo = modal.query_one("#btn-rollback-session", Button)
        assert btn_undo.disabled is False

        # Completed session shows both verified move and exported_to_trash row
        dt_moves = modal.query_one("#history-moves-table", DataTable)
        assert dt_moves.row_count == 2

        # Selecting rolled_back session shows its recorded move while Undo stays disabled
        assert modal.select_session(env["s_rolled"])
        await pilot.pause()
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert btn_undo.disabled is True
        assert dt_moves.row_count == 1

        # Selecting abandoned session shows its failed move while Undo stays disabled
        assert modal.select_session(env["s_abandoned"])
        await pilot.pause()
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert btn_undo.disabled is True
        assert dt_moves.row_count == 1


@pytest.mark.anyio
async def test_history_modal_search_filters_timeline_and_highlights_moves(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Typing in #history-search-input runs background move search, filters timeline, and highlights matching rows."""
    env = _seed_multi_session_store(tmp_path, monkeypatch)
    sessions = list_sessions(env["store"])
    app = AutoSorterTUI(settings=env["settings"], base_dir=str(env["workspace"]))

    async with app.run_test(size=(120, 36)) as pilot:
        modal = HistoryModal(sessions=sessions, base_dir=str(env["workspace"]))
        app.push_screen(modal)
        await pilot.pause()
        await app.workers.wait_for_complete()
        await pilot.pause()

        # Search for filename present only in the rolled_back session
        search_inp = modal.query_one("#history-search-input", Input)
        search_inp.value = "old_contract"
        await asyncio.sleep(0.25)
        await pilot.pause()
        await app.workers.wait_for_complete()
        await pilot.pause()

        dt_sessions = modal.query_one("#history-sessions-table", DataTable)
        assert dt_sessions.row_count == 1
        assert modal.selected_session_id == env["s_rolled"]

        header = modal.query_one("#history-moves-header", Heading)
        assert "1 of 1 matching 'old_contract'" in str(header.render())

        # Clear search -> all 3 non-snapshot sessions return
        search_inp.value = ""
        await asyncio.sleep(0.25)
        await pilot.pause()
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert dt_sessions.row_count == 3

        # Status filter narrows timeline to abandoned sessions only
        status_sel = modal.query_one("#history-status-filter", Select)
        status_sel.value = "abandoned"
        await pilot.pause()
        assert dt_sessions.row_count == 1
        assert modal.selected_session_id == env["s_abandoned"]


@pytest.mark.anyio
async def test_history_modal_export_all_sessions_scope(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Selecting 'All Sessions' export scope exports aggregate audit log across all non-snapshot sessions."""
    env = _seed_multi_session_store(tmp_path, monkeypatch)
    app = AutoSorterTUI(settings=env["settings"], base_dir=str(env["workspace"]))
    export_file = tmp_path / "all_sessions_audit.json"

    async with app.run_test(size=(120, 36)) as pilot:
        app.action_open_history()
        await pilot.pause()
        modal = app.screen
        assert isinstance(modal, HistoryModal)

        modal.query_one("#select-history-export-scope", Select).value = "all"
        modal.query_one("#select-history-format", Select).value = "json"
        modal.query_one("#input-history-path", Input).value = str(export_file)
        await pilot.pause()

        modal.query_one("#btn-export", Button).press()
        await pilot.pause()

    assert export_file.exists()
    payload = json.loads(export_file.read_text(encoding="utf-8"))
    exported_sids = {s["session_id"] for s in payload["sessions"]}
    assert env["s_completed"] in exported_sids
    assert env["s_rolled"] in exported_sids
    assert env["s_abandoned"] in exported_sids
    assert env["s_snap"] not in exported_sids


@pytest.mark.anyio
async def test_history_modal_undo_sets_has_mutations_filters_snapshots_and_triggers_rescan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Undoing inside HistoryModal filters undo_snapshot on reload, sets has_mutations, and triggers workspace rescan on close."""
    env = _seed_multi_session_store(tmp_path, monkeypatch)
    app = AutoSorterTUI(settings=env["settings"], base_dir=str(env["workspace"]))

    clear_spy = MagicMock()
    scan_spy = MagicMock()
    monkeypatch.setattr(app, "_clear_manual_plan_edits", clear_spy)
    monkeypatch.setattr(app, "_start_scan", scan_spy)

    async with app.run_test(size=(120, 36)) as pilot:
        # 1. Open and cancel without mutations -> no rescan
        app.action_open_history()
        await pilot.pause()
        modal_no_mut = app.screen
        assert isinstance(modal_no_mut, HistoryModal)
        await pilot.press("escape")
        await pilot.pause()
        assert clear_spy.call_count == 0
        assert scan_spy.call_count == 0

        # 2. Open, undo completed session, verify undo_snapshot filtered on reload, then Escape -> rescan triggered
        app.action_open_history()
        await pilot.pause()
        await app.workers.wait_for_complete()
        await pilot.pause()
        modal = app.screen
        assert isinstance(modal, HistoryModal)
        assert modal.selected_session_id == env["s_completed"]
        assert modal.has_mutations is False

        modal.query_one("#btn-rollback-session", Button).press()
        for _ in range(40):
            if isinstance(app.screen, RollbackConfirmModal):
                break
            await pilot.pause(0.05)
        confirm = app.screen
        assert isinstance(confirm, RollbackConfirmModal)

        # Wait for modal mount and pre-flight worker to enable confirm button
        await pilot.pause()
        await app.workers.wait_for_complete()
        await pilot.pause()
        btn_confirm = confirm.query_one("#btn-confirm-rollback", Button)
        assert btn_confirm.disabled is False

        # Verify deselecting all steps disables #btn-confirm-rollback
        confirm.action_deselect_all()
        await pilot.pause()
        assert btn_confirm.disabled is True
        confirm.action_confirm()
        await pilot.pause()
        assert app.screen is confirm

        # Re-select all and confirm rollback
        confirm.action_select_all()
        await pilot.pause()
        assert btn_confirm.disabled is False
        btn_confirm.press()

        await pilot.pause()
        await app.workers.wait_for_complete()
        await pilot.pause()

        assert app.screen is modal
        assert modal.has_mutations is True
        # undo_snapshot must still be excluded after reload
        assert all(
            str(s.get("status") or "").lower() != "undo_snapshot"
            for s in modal.sessions
        )
        assert env["s_snap"] not in {s["session_id"] for s in modal.sessions}
        # File restored on disk
        assert env["src_invoice"].exists()
        assert not env["target_invoice"].exists()

        # Pressing Escape dismisses with has_mutations=True -> clears edits & starts scan
        await pilot.press("escape")
        await pilot.pause()
        assert clear_spy.call_count == 1
        assert scan_spy.call_count == 1
