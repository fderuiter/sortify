import shutil

import pytest
from textual.widgets import Button, Checkbox, DataTable, Input, Label

from smart_autosorter.config import AppSettings
from smart_autosorter.core.db_worker import DBWorker
from smart_autosorter.core.pipeline import SortPipeline
from smart_autosorter.core.store import open_store
from smart_autosorter.ui.modals.session import RollbackConfirmModal
from smart_autosorter.ui.tui import AutoSorterTUI

pytestmark = pytest.mark.xdist_group(name="tui_recovery_quarantine")


async def wait_for_rows(pilot, table: DataTable, expected: int) -> None:
    """Pause until filter handlers repopulate the table.

    The Changed message hops from the widget to the modal, so one pause
    is not always enough on a slow runner.
    """
    for _ in range(40):
        if table.row_count == expected:
            return
        await pilot.pause(0.05)
    assert table.row_count == expected


async def wait_for_count(pilot, label: Label, expected_substr: str) -> None:
    """Pause until selection count label updates."""
    for _ in range(40):
        if expected_substr in str(label.render()):
            return
        await pilot.pause(0.05)
    assert expected_substr in str(label.render())


@pytest.fixture
def selective_env(isolated_app_dir, tmp_path):
    """Fixture providing a test environment with a sorting session of 3 files."""
    base_dir = tmp_path / "workspace"
    base_dir.mkdir()

    file1 = base_dir / "file1.txt"
    file2 = base_dir / "file2.txt"
    file3 = base_dir / "file3.txt"
    file1.write_text("file 1 content")
    file2.write_text("file 2 content")
    file3.write_text("file 3 content")

    store = open_store(isolated_app_dir, legacy_session_root=tmp_path / "none")
    db_worker = DBWorker()
    autosorter_db = store.database(db_worker)
    history_mgr = store.history(autosorter_db, store.cache(db_worker))

    session_id = history_mgr.start_session(str(base_dir))

    target_dir = base_dir / "Sorted"
    target_dir.mkdir()

    target1 = target_dir / "file1.txt"
    target2 = target_dir / "file2.txt"
    target3 = target_dir / "file3.txt"

    import hashlib

    def _record_and_move(src_p, dst_p):
        data = src_p.read_bytes()
        seq = history_mgr.moves.record_intent(
            session_id,
            str(src_p),
            str(dst_p),
            src_sha256=hashlib.sha256(data).hexdigest(),
            size=len(data),
        )
        shutil.move(str(src_p), str(dst_p))
        history_mgr.moves.mark_done(session_id, seq, str(dst_p))
        return seq

    step1 = _record_and_move(file1, target1)
    step2 = _record_and_move(file2, target2)
    step3 = _record_and_move(file3, target3)
    history_mgr.complete_session(session_id)

    yield {
        "tmp_path": tmp_path,
        "base_dir": base_dir,
        "target_dir": target_dir,
        "file1": file1,
        "file2": file2,
        "file3": file3,
        "target1": target1,
        "target2": target2,
        "target3": target3,
        "session_id": session_id,
        "step1": step1,
        "step2": step2,
        "step3": step3,
        "history_mgr": history_mgr,
        "store": store,
        "db_worker": db_worker,
    }

    db_worker.stop(stop_embeddings=False)


def test_get_session_moves(selective_env):
    history_mgr = selective_env["history_mgr"]
    session_id = selective_env["session_id"]

    moves = history_mgr.get_session_moves(session_id)
    assert len(moves) == 3
    step_ids = [m["step_id"] for m in moves]
    assert selective_env["step1"] in step_ids
    assert selective_env["step2"] in step_ids
    assert selective_env["step3"] in step_ids

    for m in moves:
        assert "source_path" in m
        assert "target_path" in m
        assert "status" in m


def test_selective_rollback_execution_and_status(selective_env):
    history_mgr = selective_env["history_mgr"]
    session_id = selective_env["session_id"]
    step1 = selective_env["step1"]
    step2 = selective_env["step2"]
    step3 = selective_env["step3"]

    file1 = selective_env["file1"]
    file2 = selective_env["file2"]
    file3 = selective_env["file3"]
    target1 = selective_env["target1"]
    target2 = selective_env["target2"]
    target3 = selective_env["target3"]

    # Revert only step1
    restored = history_mgr.rollback(session_id, selected_step_ids=[step1])
    assert restored == 1

    # file1 restored, file2/file3 still in target
    assert file1.exists()
    assert not target1.exists()
    assert not file2.exists()
    assert target2.exists()
    assert not file3.exists()
    assert target3.exists()

    # Session status is partially_rolled_back
    sessions = history_mgr.get_sessions()
    sess = next(s for s in sessions if s["session_id"] == session_id)
    assert sess["status"] == "partially_rolled_back"

    # Remaining moves list contains step2 and step3
    remaining_moves = history_mgr.get_session_moves(session_id)
    assert len(remaining_moves) == 2
    rem_ids = [m["step_id"] for m in remaining_moves]
    assert step2 in rem_ids
    assert step3 in rem_ids

    # Revert remaining steps
    restored2 = history_mgr.rollback(session_id, selected_step_ids=[step2, step3])
    assert restored2 == 2

    assert file2.exists()
    assert not target2.exists()
    assert file3.exists()
    assert not target3.exists()

    sessions = history_mgr.get_sessions()
    sess = next(s for s in sessions if s["session_id"] == session_id)
    assert sess["status"] == "rolled_back"


def test_selective_rollback_takes_no_pre_undo_snapshot(selective_env):
    history_mgr = selective_env["history_mgr"]
    session_id = selective_env["session_id"]
    step1 = selective_env["step1"]

    before_sessions = len(history_mgr.get_sessions())
    history_mgr.rollback(session_id, selected_step_ids=[step1])
    after_sessions = len(history_mgr.get_sessions())

    assert after_sessions == before_sessions


def test_sort_pipeline_undo_selective(selective_env):
    store = selective_env["store"]
    db_worker = selective_env["db_worker"]
    session_id = selective_env["session_id"]
    step1 = selective_env["step1"]

    class DummySession:
        def __init__(self, history):
            self.history_manager = history
            self.settings = AppSettings()

    pipeline = SortPipeline(session=DummySession(selective_env["history_mgr"]))
    res = pipeline.undo(session_id, selected_step_ids=[step1])

    assert res.summary["restored"] == 1
    assert selective_env["file1"].exists()


@pytest.mark.anyio
async def test_rollback_confirm_modal_ui(selective_env):
    session_id = selective_env["session_id"]
    history_mgr = selective_env["history_mgr"]

    session_info = {
        "session_id": session_id,
        "base_dir": str(selective_env["base_dir"]),
        "timestamp": 1234567890,
        "items": history_mgr.get_session_moves(session_id),
    }

    app = AutoSorterTUI(settings=AppSettings())
    async with app.run_test() as pilot:
        modal = RollbackConfirmModal(session_info=session_info)
        app.push_screen(modal)
        await pilot.pause()

        dt = modal.query_one("#rollback-items-table", DataTable)
        assert dt.row_count == 3

        count_lbl = modal.query_one("#lbl-selection-count", Label)
        assert "3 / 3" in str(count_lbl.render())

        # Test search filter
        search_inp = modal.query_one("#rollback-search-input", Input)
        search_inp.value = "file1"
        await wait_for_rows(pilot, dt, 1)

        # Test Deselect All on filtered item
        modal.query_one("#btn-deselect-all", Button).press()
        await wait_for_count(pilot, count_lbl, "2 / 3")

        # Clear search filter
        search_inp.value = ""
        await wait_for_rows(pilot, dt, 3)

        # Select All
        modal.query_one("#btn-select-all", Button).press()
        await wait_for_count(pilot, count_lbl, "3 / 3")

        # Invert Selection
        modal.query_one("#btn-invert-selection", Button).press()
        await wait_for_count(pilot, count_lbl, "0 / 3")


def test_preview_rollback_simulation(selective_env):
    """Test HistoryManager.preview_rollback classifies step statuses without disk side-effects."""
    history_mgr = selective_env["history_mgr"]
    session_id = selective_env["session_id"]
    file1 = selective_env["file1"]
    file2 = selective_env["file2"]
    file3 = selective_env["file3"]
    target1 = selective_env["target1"]
    target2 = selective_env["target2"]

    file2.write_text("file 2 content")
    file3.write_text("different file 3 content")

    target1_mtime = target1.stat().st_mtime
    target2_mtime = target2.stat().st_mtime

    res = history_mgr.preview_rollback(session_id)

    assert target1.stat().st_mtime == target1_mtime
    assert target2.stat().st_mtime == target2_mtime
    assert file2.read_text() == "file 2 content"
    assert file3.read_text() == "different file 3 content"

    assert res["session_id"] == session_id
    assert res["total_operations"] == 3
    assert res["summary"]["clean"] == 1
    assert res["summary"]["identical_exists"] == 1
    assert res["summary"]["collision"] == 1
    assert res["summary"]["missing_target"] == 0
    assert res["has_collisions"] is True

    steps_by_id = {s["step_id"]: s for s in res["steps"]}
    s1 = steps_by_id[selective_env["step1"]]
    s2 = steps_by_id[selective_env["step2"]]
    s3 = steps_by_id[selective_env["step3"]]

    assert s1["status"] == "CLEAN"
    assert s1["collision"] is False
    assert s1["restoration_path"] == str(file1)

    assert s2["status"] == "IDENTICAL_EXISTS"
    assert s2["collision"] is False
    assert s2["restoration_path"] == str(file2)

    assert s3["status"] == "COLLISION"
    assert s3["collision"] is True
    assert s3["restoration_path"] != str(file3)
    assert "file3" in s3["restoration_path"]


def test_preview_rollback_missing_target(selective_env):
    """Test preview_rollback categorizes missing target files as MISSING_TARGET."""
    history_mgr = selective_env["history_mgr"]
    session_id = selective_env["session_id"]
    target1 = selective_env["target1"]

    target1.unlink()

    res = history_mgr.preview_rollback(session_id)

    assert res["summary"]["missing_target"] == 1
    assert res["has_missing"] is True

    steps_by_id = {s["step_id"]: s for s in res["steps"]}
    s1 = steps_by_id[selective_env["step1"]]
    assert s1["status"] == "MISSING_TARGET"


def test_preview_rollback_subset_step_filtering(selective_env):
    """Test preview_rollback filters analyzed steps when selected_step_ids is provided."""
    history_mgr = selective_env["history_mgr"]
    session_id = selective_env["session_id"]
    step1 = selective_env["step1"]

    res = history_mgr.preview_rollback(session_id, selected_step_ids=[step1])

    assert res["total_operations"] == 1
    assert len(res["steps"]) == 1
    assert res["steps"][0]["step_id"] == step1


@pytest.mark.anyio
async def test_two_stage_rollback_confirm_modal_workflow(selective_env):
    """Test consolidated RollbackConfirmModal upfront pre-flight review, summary badges, and execution."""
    session_id = selective_env["session_id"]
    history_mgr = selective_env["history_mgr"]
    file3 = selective_env["file3"]
    file3.write_text("different file 3 content")

    session_info = {
        "session_id": session_id,
        "base_dir": str(selective_env["base_dir"]),
        "timestamp": 1234567890,
        "items": history_mgr.get_session_moves(session_id),
    }

    app = AutoSorterTUI(settings=AppSettings())
    async with app.run_test() as pilot:
        dismiss_result = None

        def handle_dismiss(result):
            nonlocal dismiss_result
            dismiss_result = result

        modal = RollbackConfirmModal(session_info=session_info)
        app.push_screen(modal, handle_dismiss)
        await pilot.pause()

        assert not modal.query("#stage-2-container")
        assert not modal.query("#btn-preview-dryrun")

        lbl_collisions = modal.query_one("#lbl-summary-collisions", Label)
        assert "Collisions: 1" in str(lbl_collisions.render())

        items_table = modal.query_one("#rollback-items-table", DataTable)
        await wait_for_rows(pilot, items_table, 3)

        chk_allow = modal.query_one("#chk-ignore-missing", Checkbox)
        assert chk_allow.value is False

        btn_execute = modal.query_one("#btn-confirm-rollback", Button)
        btn_execute.press()
        await pilot.pause()

        assert dismiss_result is not None
        assert dismiss_result["confirmed"] is True
        assert dismiss_result["session_id"] == session_id
        assert dismiss_result["allow_missing"] is False


@pytest.mark.anyio
async def test_rollback_confirm_modal_action_toggle_current_row(
    selective_env: dict[str, object],
) -> None:
    """Verify RollbackConfirmModal.action_toggle_current_row toggles row checkbox via Coordinate."""
    from textual.coordinate import Coordinate

    session_id = str(selective_env["session_id"])
    history_mgr = selective_env["history_mgr"]
    assert hasattr(history_mgr, "get_session_moves")
    moves = history_mgr.get_session_moves(session_id)

    session_info: dict[str, object] = {
        "session_id": session_id,
        "base_dir": str(selective_env["base_dir"]),
        "timestamp": 1234567890,
        "items": moves,
    }

    app = AutoSorterTUI(settings=AppSettings())
    async with app.run_test() as pilot:
        modal = RollbackConfirmModal(session_info=session_info)
        app.push_screen(modal)
        await pilot.pause()

        dt = modal.query_one("#rollback-items-table", DataTable)
        await wait_for_rows(pilot, dt, 3)
        dt.focus()
        await pilot.pause()

        assert len(modal.selected_step_ids) == 3
        assert str(dt.get_cell_at(Coordinate(0, 0))) == "[X]"

        modal.action_toggle_current_row()
        await pilot.pause()
        assert len(modal.selected_step_ids) == 2
        assert str(dt.get_cell_at(Coordinate(0, 0))) == "[ ]"

        modal.action_toggle_current_row()
        await pilot.pause()
        assert len(modal.selected_step_ids) == 3
        assert str(dt.get_cell_at(Coordinate(0, 0))) == "[X]"


@pytest.mark.anyio
async def test_rollback_search_skips_preview_session_rollback(
    selective_env, monkeypatch
):
    """Typing in #rollback-search-input filters table rows without invoking preview_session_rollback."""
    from smart_autosorter.core import session_catalog

    session_id = selective_env["session_id"]
    history_mgr = selective_env["history_mgr"]
    real_preview = session_catalog.preview_session_rollback
    call_count = 0

    def spy_preview(*args, **kwargs):
        nonlocal call_count
        call_count += 1
        return real_preview(*args, **kwargs)

    monkeypatch.setattr(session_catalog, "preview_session_rollback", spy_preview)

    session_info = {
        "session_id": session_id,
        "base_dir": str(selective_env["base_dir"]),
        "timestamp": 1234567890,
        "items": history_mgr.get_session_moves(session_id),
    }

    app = AutoSorterTUI(settings=AppSettings())
    async with app.run_test() as pilot:
        modal = RollbackConfirmModal(session_info=session_info)
        app.push_screen(modal)
        await pilot.pause()
        await app.workers.wait_for_complete()
        await pilot.pause()

        dt = modal.query_one("#rollback-items-table", DataTable)
        await wait_for_rows(pilot, dt, 3)
        initial_calls = call_count
        assert initial_calls >= 1

        search_inp = modal.query_one("#rollback-search-input", Input)
        search_inp.value = "file1"
        await wait_for_rows(pilot, dt, 1)

        search_inp.value = "file2"
        await wait_for_rows(pilot, dt, 1)

        search_inp.value = ""
        await wait_for_rows(pilot, dt, 3)

        assert call_count == initial_calls


@pytest.mark.anyio
async def test_rollback_empty_selection_disables_confirm_and_blocks_action_confirm(
    selective_env,
):
    """Zero selection disables #btn-confirm-rollback and action_confirm blocks empty or loading undo."""
    session_id = selective_env["session_id"]
    history_mgr = selective_env["history_mgr"]

    session_info = {
        "session_id": session_id,
        "base_dir": str(selective_env["base_dir"]),
        "timestamp": 1234567890,
        "items": history_mgr.get_session_moves(session_id),
    }

    app = AutoSorterTUI(settings=AppSettings())
    async with app.run_test() as pilot:
        dismiss_result = None

        def handle_dismiss(result):
            nonlocal dismiss_result
            dismiss_result = result

        modal = RollbackConfirmModal(session_info=session_info)
        app.push_screen(modal, handle_dismiss)
        await pilot.pause()
        await app.workers.wait_for_complete()
        await pilot.pause()

        btn_confirm = modal.query_one("#btn-confirm-rollback", Button)
        count_lbl = modal.query_one("#lbl-selection-count", Label)
        assert btn_confirm.disabled is False

        # Deselect all items -> confirm button disabled and action_confirm blocked
        modal.query_one("#btn-deselect-all", Button).press()
        await wait_for_count(pilot, count_lbl, "0 / 3")
        assert btn_confirm.disabled is True
        assert "Select at least one step" in str(btn_confirm.tooltip)

        modal.action_confirm()
        await pilot.pause()
        assert dismiss_result is None
        assert app.screen is modal

        # Re-selecting an item re-enables confirm button
        modal.query_one("#btn-select-all", Button).press()
        await wait_for_count(pilot, count_lbl, "3 / 3")
        assert btn_confirm.disabled is False

        # While pre-flight is loading, action_confirm must also return early
        modal._preflight_loading = True
        modal.action_confirm()
        await pilot.pause()
        assert dismiss_result is None
        assert app.screen is modal


@pytest.mark.anyio
async def test_rollback_plain_status_badges_and_search_matching(selective_env):
    """Pre-flight status badges display plain labels and search matches both labels and raw keys."""
    from textual.coordinate import Coordinate

    assert "Modified" in RollbackConfirmModal._format_status_badge("HASH_MISMATCH")
    assert "Collision" in RollbackConfirmModal._format_status_badge("COLLISION")
    assert "Missing" in RollbackConfirmModal._format_status_badge("MISSING_TARGET")
    assert "Identical" in RollbackConfirmModal._format_status_badge("IDENTICAL_EXISTS")
    assert "Ready" in RollbackConfirmModal._format_status_badge("CLEAN")

    session_id = selective_env["session_id"]
    history_mgr = selective_env["history_mgr"]

    # Create mixed pre-flight states:
    # file1 -> HASH_MISMATCH (Modified), file2 -> MISSING_TARGET (Missing), file3 -> COLLISION (Collision)
    selective_env["target1"].write_text("tampered content")
    selective_env["target2"].unlink()
    selective_env["file3"].write_text("different blocking content")

    session_info = {
        "session_id": session_id,
        "base_dir": str(selective_env["base_dir"]),
        "timestamp": 1234567890,
        "items": history_mgr.get_session_moves(session_id),
    }

    app = AutoSorterTUI(settings=AppSettings())
    async with app.run_test() as pilot:
        modal = RollbackConfirmModal(session_info=session_info)
        app.push_screen(modal)
        await pilot.pause()
        await app.workers.wait_for_complete()
        await pilot.pause()

        dt = modal.query_one("#rollback-items-table", DataTable)
        await wait_for_rows(pilot, dt, 3)

        rendered_badges = [str(dt.get_cell_at(Coordinate(r, 2))) for r in range(3)]
        joined_badges = " ".join(rendered_badges)
        assert "Modified" in joined_badges
        assert "Missing" in joined_badges
        assert "Collision" in joined_badges
        assert "HASH_MISMATCH" not in joined_badges
        assert "MISSING_TARGET" not in joined_badges

        search_inp = modal.query_one("#rollback-search-input", Input)
        # Match by plain-language label
        search_inp.value = "Modified"
        await wait_for_rows(pilot, dt, 1)
        assert "Modified" in str(dt.get_cell_at(Coordinate(0, 2)))

        # Match by raw uppercase status key
        search_inp.value = "MISSING_TARGET"
        await pilot.pause(0.25)
        await wait_for_rows(pilot, dt, 1)
        assert "Missing" in str(dt.get_cell_at(Coordinate(0, 2)))


@pytest.mark.anyio
async def test_rollback_trash_only_session_keeps_confirm_enabled():
    """Trash-only sessions with empty all_items keep #btn-confirm-rollback enabled after pre-flight."""
    session_info = {
        "session_id": "sess_trash_only_confirm",
        "base_dir": "/tmp/workspace",
        "timestamp": 1700000000,
        "step_count": 0,
        "trashed_count": 2,
        "items": [],
    }

    app = AutoSorterTUI(settings=AppSettings())
    async with app.run_test() as pilot:
        dismiss_result = None

        def handle_dismiss(result):
            nonlocal dismiss_result
            dismiss_result = result

        modal = RollbackConfirmModal(session_info=session_info)
        app.push_screen(modal, handle_dismiss)
        await pilot.pause()
        await app.workers.wait_for_complete()
        await pilot.pause()

        btn_confirm = modal.query_one("#btn-confirm-rollback", Button)
        assert btn_confirm.disabled is False

        btn_confirm.press()
        await pilot.pause()
        assert dismiss_result is not None
        assert dismiss_result["confirmed"] is True


@pytest.mark.anyio
async def test_rollback_stale_preflight_generation_is_ignored(selective_env):
    """Outdated pre-flight worker results with stale generation tokens are discarded."""
    session_id = selective_env["session_id"]
    history_mgr = selective_env["history_mgr"]

    session_info = {
        "session_id": session_id,
        "base_dir": str(selective_env["base_dir"]),
        "timestamp": 1234567890,
        "items": history_mgr.get_session_moves(session_id),
    }

    app = AutoSorterTUI(settings=AppSettings())
    async with app.run_test() as pilot:
        modal = RollbackConfirmModal(session_info=session_info)
        app.push_screen(modal)
        await pilot.pause()
        await app.workers.wait_for_complete()
        await pilot.pause()

        original_preview = dict(modal._step_preview_by_id)
        stale_gen = modal._preflight_generation - 1

        modal._apply_preflight_result(
            generation=stale_gen,
            loaded_items=[],
            step_map={},
            history_error="stale error",
            load_moves=True,
            is_initial_load=False,
        )

        assert modal.history_error is None
        assert modal._step_preview_by_id == original_preview
        assert len(modal.all_items) == 3


@pytest.mark.anyio
async def test_rollback_preflight_worker_unmount_and_pruning_race_safe(
    selective_env, monkeypatch
):
    """Completing pre-flight while RollbackConfirmModal is pruning or unmounted must not raise NoMatches."""
    import threading

    import smart_autosorter.core.session_catalog as sc

    session_id = selective_env["session_id"]
    history_mgr = selective_env["history_mgr"]
    session_info = {
        "session_id": session_id,
        "base_dir": str(selective_env["base_dir"]),
        "timestamp": 1234567890,
        "items": history_mgr.get_session_moves(session_id),
    }

    started = threading.Event()
    release = threading.Event()
    orig_preview = sc.preview_session_rollback

    def _slow_preview(*args, **kwargs):
        started.set()
        release.wait(timeout=5.0)
        return orig_preview(*args, **kwargs)

    monkeypatch.setattr(sc, "preview_session_rollback", _slow_preview)

    app = AutoSorterTUI(settings=AppSettings())
    async with app.run_test() as pilot:
        modal = RollbackConfirmModal(session_info=session_info)
        app.push_screen(modal)
        await pilot.pause()

        assert started.wait(timeout=5.0)
        gen = modal._preflight_generation

        # Simulate mid-pruning state (is_mounted still True, _pruning True)
        modal._pruning = True
        modal._apply_preflight_result(
            generation=gen,
            loaded_items=[],
            step_map={},
            history_error=None,
            load_moves=False,
            is_initial_load=True,
        )
        modal._pruning = False

        # Pop the modal while the background worker is still blocked, then release it
        app.pop_screen()
        await pilot.pause()
        release.set()
        await app.workers.wait_for_complete()
        await pilot.pause()

        # Calling _apply_preflight_result after unmount must also return safely
        modal._apply_preflight_result(
            generation=gen,
            loaded_items=[],
            step_map={},
            history_error=None,
            load_moves=False,
            is_initial_load=True,
        )
