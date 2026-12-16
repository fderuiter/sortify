"""Tests for HistoryModal master-detail timeline, move search, rescan wiring, and empty rollback guard."""

import asyncio
import json
import sqlite3
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest
from textual.widgets import Button, DataTable, Input, Select

from smart_autosorter.config import AppSettings
from smart_autosorter.core.db_conn import get_db_connection
from smart_autosorter.core.history import open_session_history
from smart_autosorter.core.moves import (
    list_session_moves_readonly,
    search_moves_by_path,
)
from smart_autosorter.core.session_catalog import list_sessions
from smart_autosorter.core.store import open_store
from smart_autosorter.ui.heading import Heading
from smart_autosorter.ui.modals.session import HistoryModal, RollbackConfirmModal
from smart_autosorter.ui.tui import AutoSorterTUI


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


def test_search_moves_by_path_chunked_session_ids_over_500(tmp_path: Path) -> None:
    """search_moves_by_path chunks >500 session_ids safely across canonical moves and legacy ledgers."""
    db_path = tmp_path / "chunked.db"
    conn = sqlite3.connect(str(db_path))
    with conn:
        conn.execute(
            "CREATE TABLE sessions (session_id TEXT PRIMARY KEY, timestamp REAL, base_dir TEXT, status TEXT)"
        )
        conn.execute(
            "CREATE TABLE moves ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT NOT NULL, seq INTEGER NOT NULL, "
            "src TEXT NOT NULL, dst TEXT NOT NULL, src_sha256 TEXT, size INTEGER, displaced TEXT, "
            "state TEXT NOT NULL, error TEXT, created_at REAL, updated_at REAL, "
            "UNIQUE (session_id, seq))"
        )
        conn.execute(
            "CREATE TABLE step_ledger ("
            "step_id INTEGER PRIMARY KEY, session_id TEXT, source_path TEXT, "
            "target_path TEXT, file_hash TEXT, timestamp REAL)"
        )
        conn.execute(
            "CREATE TABLE transaction_ledger ("
            "id INTEGER PRIMARY KEY, session_id TEXT, base_dir TEXT, source_path TEXT, "
            "destination_path TEXT, step_number INTEGER, file_hash TEXT, timestamp REAL)"
        )
        all_sids: list[str] = []
        for idx in range(560):
            sid = f"sess_{idx:04d}"
            all_sids.append(sid)
            conn.execute(
                "INSERT INTO sessions VALUES (?, ?, '/ws', 'completed')",
                (sid, 1700000000.0 + idx),
            )
            if idx in (10, 520):
                conn.execute(
                    "INSERT INTO moves (session_id, seq, src, dst, state) VALUES (?, ?, ?, ?, 'done')",
                    (sid, 1, f"/ws/other_{idx}.pdf", f"/ws/Misc/other_{idx}.pdf"),
                )
                conn.execute(
                    "INSERT INTO moves (session_id, seq, src, dst, state) VALUES (?, ?, ?, ?, 'done')",
                    (
                        sid,
                        2,
                        f"/ws/report_{idx}.pdf",
                        f"/ws/Reports/target_{idx}.pdf",
                    ),
                )
            elif idx in (15, 525):
                conn.execute(
                    "INSERT INTO step_ledger VALUES (?, ?, ?, ?, 'h1', 1700000000.0)",
                    (idx * 10 + 1, sid, "/ws/skip.txt", "/ws/Skip/skip.txt"),
                )
                conn.execute(
                    "INSERT INTO step_ledger VALUES (?, ?, ?, ?, 'h2', 1700000001.0)",
                    (
                        idx * 10 + 2,
                        sid,
                        f"/ws/legacy_{idx}.txt",
                        f"/ws/Reports/target_{idx}.txt",
                    ),
                )
            elif idx in (20, 530):
                conn.execute(
                    "INSERT INTO transaction_ledger VALUES (?, ?, '/ws', ?, ?, 1, 'h3', 1700000000.0)",
                    (idx * 10 + 1, sid, "skip.txt", "Skip/skip.txt"),
                )
                conn.execute(
                    "INSERT INTO transaction_ledger VALUES (?, ?, '/ws', ?, ?, 2, 'h4', 1700000001.0)",
                    (
                        idx * 10 + 2,
                        sid,
                        f"tx_{idx}.txt",
                        f"Reports/target_{idx}.txt",
                    ),
                )
            elif idx < 515:
                conn.execute(
                    "INSERT INTO moves (session_id, seq, src, dst, state) VALUES (?, 1, '/ws/noise.bin', '/ws/Noise/noise.bin', 'done')",
                    (sid,),
                )
    conn.close()

    hits = search_moves_by_path(str(db_path), "TARGET_", session_ids=all_sids)
    assert set(hits.keys()) == {
        "sess_0010",
        "sess_0015",
        "sess_0020",
        "sess_0520",
        "sess_0525",
        "sess_0530",
    }
    # Canonical and legacy matches preserve 1-based step_id when step 1 did not match
    for sid in (
        "sess_0010",
        "sess_0015",
        "sess_0020",
        "sess_0520",
        "sess_0525",
        "sess_0530",
    ):
        assert len(hits[sid]) == 1
        assert hits[sid][0]["step_id"] == 2

    # Empty session_ids and snapshot-only session_ids return {} cleanly
    assert search_moves_by_path(str(db_path), "target", session_ids=[]) == {}


def test_search_moves_by_path_unicode_backslash_and_snapshot_filtering(
    tmp_path: Path,
) -> None:
    """Non-ASCII Unicode case-folding, backslash normalization, and undo_snapshot exclusion work with and without session_ids."""
    db_path = tmp_path / "unicode.db"
    conn = sqlite3.connect(str(db_path))
    with conn:
        conn.execute(
            "CREATE TABLE sessions (session_id TEXT PRIMARY KEY, timestamp REAL, base_dir TEXT, status TEXT)"
        )
        conn.execute(
            "CREATE TABLE moves ("
            "session_id TEXT NOT NULL, seq INTEGER NOT NULL, "
            "src TEXT NOT NULL, dst TEXT NOT NULL, src_sha256 TEXT, size INTEGER, displaced TEXT, "
            "state TEXT NOT NULL, error TEXT, created_at REAL, updated_at REAL, "
            "UNIQUE (session_id, seq))"
        )
        conn.execute(
            "INSERT INTO sessions VALUES ('s_uni', 1.0, 'C:\\ws', 'completed')"
        )
        conn.execute(
            "INSERT INTO sessions VALUES ('s_snap', 2.0, 'C:\\ws', 'undo_snapshot')"
        )
        conn.execute(
            "INSERT INTO moves VALUES ('s_uni', 1, 'C:\\ws\\other.pdf', 'C:\\ws\\Misc\\other.pdf', NULL, 10, NULL, 'done', NULL, 1.0, 1.0)"
        )
        conn.execute(
            "INSERT INTO moves VALUES ('s_uni', 2, 'C:\\ws\\Café\\ÜBER_Rechnung.pdf', 'C:\\ws\\Büro\\ÜBER_Rechnung.pdf', NULL, 20, NULL, 'verified', NULL, 1.0, 1.0)"
        )
        conn.execute(
            "INSERT INTO moves VALUES ('s_snap', 1, 'C:\\ws\\Café\\ÜBER_hidden.pdf', 'C:\\ws\\Hidden\\ÜBER_hidden.pdf', NULL, 30, NULL, 'done', NULL, 2.0, 2.0)"
        )
    conn.close()

    # Non-ASCII query with mixed case and forward slash against backslash-stored Windows paths
    all_hits = search_moves_by_path(str(db_path), "café/über_rechnung")
    assert list(all_hits.keys()) == ["s_uni"]
    assert len(all_hits["s_uni"]) == 1
    assert all_hits["s_uni"][0]["step_id"] == 2

    scoped_hits = search_moves_by_path(
        str(db_path), "CAFÉ\\über", session_ids=["s_uni", "s_snap"]
    )
    assert list(scoped_hits.keys()) == ["s_uni"]
    assert len(scoped_hits["s_uni"]) == 1

    # Snapshot-only session_ids returns {} early
    assert search_moves_by_path(str(db_path), "über", session_ids=["s_snap"]) == {}

    # Excluding snapshots disabled still returns snapshot session
    with_snap = search_moves_by_path(
        str(db_path),
        "über",
        session_ids=["s_snap"],
        exclude_snapshot_sessions=False,
    )
    assert list(with_snap.keys()) == ["s_snap"]


def test_search_moves_by_path_legacy_precedence_and_step_ids(tmp_path: Path) -> None:
    """step_ledger takes precedence over transaction_ledger and preserves 1-based step_id and status mapping."""
    db_path = tmp_path / "legacy_precedence.db"
    conn = sqlite3.connect(str(db_path))
    with conn:
        conn.execute(
            "CREATE TABLE sessions (session_id TEXT PRIMARY KEY, timestamp REAL, base_dir TEXT, status TEXT)"
        )
        conn.execute(
            "CREATE TABLE step_ledger ("
            "step_id INTEGER PRIMARY KEY, session_id TEXT, source_path TEXT, "
            "target_path TEXT, file_hash TEXT, timestamp REAL)"
        )
        conn.execute(
            "CREATE TABLE transaction_ledger ("
            "id INTEGER PRIMARY KEY, session_id TEXT, base_dir TEXT, source_path TEXT, "
            "dest_path TEXT, file_hash TEXT, status TEXT, created_at REAL, updated_at REAL)"
        )
        conn.execute(
            "INSERT INTO sessions VALUES ('s_both_match', 1.0, '/ws', 'completed')"
        )
        conn.execute(
            "INSERT INTO sessions VALUES ('s_step_blocks_tx', 2.0, '/ws', 'completed')"
        )
        conn.execute("INSERT INTO sessions VALUES ('s_tx_only', 3.0, '/ws', 'active')")
        conn.execute(
            "INSERT INTO sessions VALUES ('s_snap', 4.0, '/ws', 'undo_snapshot')"
        )

        # s_both_match: present in both step_ledger and transaction_ledger -> step_ledger wins
        conn.execute(
            "INSERT INTO step_ledger VALUES (10, 's_both_match', '/ws/unrelated.txt', '/ws/Other/unrelated.txt', 'h0', 1.0)"
        )
        conn.execute(
            "INSERT INTO step_ledger VALUES (20, 's_both_match', '/ws/invoice_step.pdf', '/ws/Docs/invoice_step.pdf', 'h1', 1.0)"
        )
        conn.execute(
            "INSERT INTO transaction_ledger VALUES (1, 's_both_match', '/ws', 'invoice_tx.pdf', 'Docs/invoice_tx.pdf', 'h2', 'COMPLETED', 1.0, 1.0)"
        )

        # s_step_blocks_tx: step_ledger has non-matching row, transaction_ledger has matching row -> must NOT fall through
        conn.execute(
            "INSERT INTO step_ledger VALUES (30, 's_step_blocks_tx', '/ws/other.txt', '/ws/Other/other.txt', 'h3', 2.0)"
        )
        conn.execute(
            "INSERT INTO transaction_ledger VALUES (2, 's_step_blocks_tx', '/ws', 'invoice_leaked.pdf', 'Docs/invoice_leaked.pdf', 'h4', 'COMPLETED', 2.0, 2.0)"
        )

        # s_tx_only: sidecar transaction_ledger with relative paths, INTENT alias, and step 1 non-match
        conn.execute(
            "INSERT INTO transaction_ledger VALUES (3, 's_tx_only', '/ws', 'first.txt', 'Misc/first.txt', 'h5', 'COMPLETED', 3.0, 3.0)"
        )
        conn.execute(
            "INSERT INTO transaction_ledger VALUES (4, 's_tx_only', '/ws', 'invoice_sidecar.pdf', 'Finance/invoice_sidecar.pdf', 'h6', 'INTENT', 3.0, 3.0)"
        )

        # s_snap: undo_snapshot in legacy table must be excluded
        conn.execute(
            "INSERT INTO step_ledger VALUES (40, 's_snap', '/ws/invoice_snap.pdf', '/ws/Hidden/invoice_snap.pdf', 'h7', 4.0)"
        )
    conn.close()

    for sids in (None, ["s_both_match", "s_step_blocks_tx", "s_tx_only", "s_snap"]):
        hits = search_moves_by_path(str(db_path), "invoice", session_ids=sids)
        assert set(hits.keys()) == {"s_both_match", "s_tx_only"}
        assert len(hits["s_both_match"]) == 1
        assert hits["s_both_match"][0]["step_id"] == 2
        assert hits["s_both_match"][0]["source_path"] == "/ws/invoice_step.pdf"
        assert len(hits["s_tx_only"]) == 1
        assert hits["s_tx_only"][0]["step_id"] == 2
        assert hits["s_tx_only"][0]["status"] == "intent"
        assert hits["s_tx_only"][0]["target_path"].endswith(
            "Finance/invoice_sidecar.pdf"
        )


def test_search_moves_by_path_constant_queries_and_index_plan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """50 empty sessions in a migrated store run O(1) SQL statements and use sqlite_autoindex_moves_1."""
    app_dir = tmp_path / "app_data"
    app_dir.mkdir(parents=True, exist_ok=True)
    ws = tmp_path / "workspace"
    ws.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("AUTOSORTER_APP_DIR", str(app_dir))

    store = open_store(app_dir, legacy_session_root=tmp_path / "no_legacy")
    all_sids: list[str] = []
    with open_session_history(store) as hm:
        s_with_move = hm.start_session(str(ws))
        all_sids.append(s_with_move)
        seq = hm.moves.record_intent(
            s_with_move,
            str(ws / "alpha_target.pdf"),
            str(ws / "Docs" / "alpha_target.pdf"),
        )
        hm.moves.mark_done(s_with_move, seq, str(ws / "Docs" / "alpha_target.pdf"))
        hm.complete_session(s_with_move)

        for _ in range(50):
            empty_sid = hm.start_session(str(ws))
            hm.complete_session(empty_sid)
            all_sids.append(empty_sid)

    db_path = str(store.path)
    conn = get_db_connection(db_path)

    traced_all: list[str] = []
    conn.set_trace_callback(traced_all.append)
    try:
        hits_all = search_moves_by_path(db_path, "alpha_target")
    finally:
        conn.set_trace_callback(None)

    assert list(hits_all.keys()) == [s_with_move]
    assert len(traced_all) <= 10, (
        f"Expected O(1) SQL statements, got {len(traced_all)}: {traced_all}"
    )

    traced_scoped: list[str] = []
    conn.set_trace_callback(traced_scoped.append)
    try:
        hits_scoped = search_moves_by_path(
            db_path, "alpha_target", session_ids=all_sids
        )
    finally:
        conn.set_trace_callback(None)

    assert list(hits_scoped.keys()) == [s_with_move]
    assert len(traced_scoped) <= 10, (
        f"Expected O(1) SQL statements, got {len(traced_scoped)}: {traced_scoped}"
    )

    # Verify SQLite uses sqlite_autoindex_moves_1 when session_id filter is pushed down
    plan_rows = conn.execute(
        "EXPLAIN QUERY PLAN "
        "SELECT session_id, seq, src, dst, src_sha256, size, displaced, state, error, created_at, updated_at "
        "FROM moves WHERE session_id IN (?) "
        "AND (INSTR(LOWER(REPLACE(src, '\\', '/')), ?) > 0 "
        "OR INSTR(LOWER(REPLACE(dst, '\\', '/')), ?) > 0) "
        "ORDER BY session_id ASC, seq ASC",
        (s_with_move, "alpha_target", "alpha_target"),
    ).fetchall()
    plan_text = " ".join(str(row[-1]) for row in plan_rows)
    assert "sqlite_autoindex_moves_1" in plan_text


def test_search_moves_by_path_missing_tables_and_malformed_legacy_schema(
    tmp_path: Path,
) -> None:
    """Missing moves/sessions/legacy tables or malformed step_ledger schemas are handled cleanly via DB_ERRORS."""
    # Database with no tables at all
    empty_db = tmp_path / "empty.db"
    sqlite3.connect(str(empty_db)).close()
    assert search_moves_by_path(str(empty_db), "invoice") == {}
    assert search_moves_by_path(str(empty_db), "invoice", session_ids=["s1"]) == {}

    # Malformed step_ledger (missing source_path/original_path) falls through cleanly to transaction_ledger
    malformed_db = tmp_path / "malformed.db"
    conn = sqlite3.connect(str(malformed_db))
    with conn:
        conn.execute(
            "CREATE TABLE step_ledger (step_id INTEGER PRIMARY KEY, session_id TEXT, target_path TEXT)"
        )
        conn.execute("INSERT INTO step_ledger VALUES (1, 's1', '/ws/target.pdf')")
        conn.execute(
            "CREATE TABLE transaction_ledger ("
            "id INTEGER PRIMARY KEY, session_id TEXT, source_path TEXT, destination_path TEXT)"
        )
        conn.execute(
            "INSERT INTO transaction_ledger VALUES (1, 's1', '/ws/fallback_invoice.pdf', '/ws/Docs/fallback_invoice.pdf')"
        )
    conn.close()

    hits = search_moves_by_path(str(malformed_db), "fallback_invoice")
    assert list(hits.keys()) == ["s1"]
    assert hits["s1"][0]["step_id"] == 1
