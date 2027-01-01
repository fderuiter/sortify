"""Unit and integration tests for batch quarantine operations across core service, CLI, and TUI modal."""

import argparse
import asyncio
import json
import os
import shutil
import tempfile

import pytest

from app.cli.quarantine_cli import handle_quarantine_command
from app.config import AppSettings
from app.core.db import Database
from app.core.db_conn import clear_connection_cache
from app.core.db_worker import DBWorker
from app.core.quarantine_interceptor import QuarantineInterceptorService
from app.ui.modals.quarantine import QuarantineVaultModal
from app.ui.tui import AutoSorterTUI


@pytest.fixture
def test_db_and_dir():
    """Create a temporary database and base directory for quarantine batch testing."""
    with tempfile.TemporaryDirectory() as tmp_dir:
        db_path = os.path.join(tmp_dir, "test_quarantine.db")
        worker = DBWorker()
        db = Database(db_path, worker)
        try:
            yield db, tmp_dir
        finally:
            if hasattr(db, "close"):
                db.close()
            worker.stop(stop_embeddings=False)
            clear_connection_cache(only_current_and_inactive=False)


def stage_dummy_file(
    service: QuarantineInterceptorService, base_dir: str, filename: str
) -> str:
    """Helper to create and stage a dummy file for quarantine testing."""
    src_path = os.path.join(base_dir, filename)
    with open(src_path, "w", encoding="utf-8") as f:
        f.write(f"Dummy content for {filename}\n")
    info = service.stage_incoming_file(source_path=src_path, base_dir=base_dir)
    return info["job_id"]


def test_process_quarantine_batch(test_db_and_dir):
    """Test process_quarantine_batch with multiple items, duplicates, and partial failure isolation."""
    db, tmp_dir = test_db_and_dir
    service = QuarantineInterceptorService(db=db)

    job1 = stage_dummy_file(service, tmp_dir, "file1.txt")
    job2 = stage_dummy_file(service, tmp_dir, "file2.txt")
    invalid_job = "qjob_non_existent_999"

    # Batch with valid jobs, duplicates, and invalid job
    job_ids = [job1, job2, job1, invalid_job]
    results = service.process_quarantine_batch(job_ids)

    # Deduped result count: job1, job2, invalid_job -> 3 unique items
    assert len(results) == 3

    statuses = {r["job_id"]: r.get("status") for r in results}
    assert statuses[job1] in (
        "QUARANTINED",
        "CLEARED",
        "RELEASED",
        "MANUAL_REVIEW_REQUIRED",
    )
    assert statuses[job2] in (
        "QUARANTINED",
        "CLEARED",
        "RELEASED",
        "MANUAL_REVIEW_REQUIRED",
    )
    assert statuses[invalid_job] in ("FAILED", "DEAD_LETTER_QUEUE")


def test_release_quarantine_batch(test_db_and_dir):
    """Test release_quarantine_batch releasing multiple staged files to target directory."""
    db, tmp_dir = test_db_and_dir
    service = QuarantineInterceptorService(db=db)

    job1 = stage_dummy_file(service, tmp_dir, "doc1.pdf")
    job2 = stage_dummy_file(service, tmp_dir, "doc2.pdf")
    out_dir = os.path.join(tmp_dir, "released_output")

    results = service.release_quarantine_batch([job1, job2], dest_dir=out_dir)

    assert len(results) == 2
    for res in results:
        assert res["status"] == "RELEASED"
        dest = res["destination"]
        assert os.path.exists(dest)

    rec1 = db.get_quarantine_record(job1)
    rec2 = db.get_quarantine_record(job2)
    assert rec1["status"] == "RELEASED"
    assert rec2["status"] == "RELEASED"


def test_dismiss_quarantine_batch(test_db_and_dir):
    """Test dismiss_quarantine_batch marking items DISMISSED and clearing staged copies."""
    db, tmp_dir = test_db_and_dir
    service = QuarantineInterceptorService(db=db)

    job1 = stage_dummy_file(service, tmp_dir, "dismiss1.txt")
    job2 = stage_dummy_file(service, tmp_dir, "dismiss2.txt")

    rec1_before = db.get_quarantine_record(job1)
    staged_path1 = rec1_before["staged_filepath"]

    results = service.dismiss_quarantine_batch([job1, job2])

    assert len(results) == 2
    for res in results:
        assert res["status"] == "DISMISSED"

    rec1_after = db.get_quarantine_record(job1)
    rec2_after = db.get_quarantine_record(job2)
    assert rec1_after["status"] == "DISMISSED"
    assert rec2_after["status"] == "DISMISSED"
    # Staged copy is cleared (not left stranded) while original file stays intact
    assert not os.path.exists(staged_path1)
    assert os.path.exists(os.path.join(tmp_dir, "dismiss1.txt"))

    # Re-dismissing should indicate already dismissed
    re_dismiss = service.dismiss_quarantine_batch([job1])
    assert re_dismiss[0]["status"] == "DISMISSED"
    assert "already dismissed" in re_dismiss[0]["details"].lower()


def test_cli_quarantine_batch_commands(test_db_and_dir, capsys):
    """Test CLI process, release, and dismiss subcommands with batch positional/option inputs."""
    db, tmp_dir = test_db_and_dir
    service = QuarantineInterceptorService(db=db)

    job1 = stage_dummy_file(service, tmp_dir, "cli1.txt")
    job2 = stage_dummy_file(service, tmp_dir, "cli2.txt")

    # CLI process batch
    args_proc = argparse.Namespace(
        subcommand="quarantine",
        quarantine_command="process",
        job_ids_pos=[job1, job2],
        job_ids=None,
        job_id=None,
        timeout=30.0,
        db_path=db.db_path,
        quiet=True,
        json=True,
    )

    with pytest.raises(SystemExit) as exc_info:
        handle_quarantine_command(args_proc, None)
    assert exc_info.value.code == 0

    captured = capsys.readouterr()
    output_data = json.loads(captured.out)
    assert output_data["status"] == "success"
    assert output_data["count"] == 2

    # CLI release batch
    out_dir = os.path.join(tmp_dir, "cli_release_out")
    args_rel = argparse.Namespace(
        subcommand="quarantine",
        quarantine_command="release",
        job_ids_pos=None,
        job_ids=f"{job1},{job2}",
        dest_dir=out_dir,
        db_path=db.db_path,
        quiet=True,
        json=True,
    )

    with pytest.raises(SystemExit) as exc_info:
        handle_quarantine_command(args_rel, None)
    assert exc_info.value.code == 0

    captured = capsys.readouterr()
    output_data = json.loads(captured.out)
    assert output_data["status"] == "success"
    assert output_data["count"] == 2

    # CLI dismiss batch
    job3 = stage_dummy_file(service, tmp_dir, "cli3.txt")
    args_dis = argparse.Namespace(
        subcommand="quarantine",
        quarantine_command="dismiss",
        job_ids_pos=[job3],
        job_ids=None,
        db_path=db.db_path,
        quiet=True,
        json=True,
    )

    with pytest.raises(SystemExit) as exc_info:
        handle_quarantine_command(args_dis, None)
    assert exc_info.value.code == 0

    rec3 = db.get_quarantine_record(job3)
    assert rec3["status"] == "DISMISSED"


def test_cli_quarantine_release_flags(test_db_and_dir, capsys):
    """Test CLI release with --conflict-policy and --allow-external-dest flags."""
    db, tmp_dir = test_db_and_dir
    service = QuarantineInterceptorService(db=db)

    # 1. External destination rejection without --allow-external-dest
    ext_dir = os.path.join(tempfile.gettempdir(), f"sortify_ext_{os.getpid()}")
    os.makedirs(ext_dir, exist_ok=True)
    try:
        job_ext = stage_dummy_file(service, tmp_dir, "ext1.txt")
        args_ext_fail = argparse.Namespace(
            subcommand="quarantine",
            quarantine_command="release",
            job_ids_pos=[job_ext],
            job_ids=None,
            job_id=None,
            dest_dir=ext_dir,
            conflict_policy="rename",
            allow_external_dest=False,
            db_path=db.db_path,
            quiet=True,
            json=True,
        )
        with pytest.raises(SystemExit) as exc:
            handle_quarantine_command(args_ext_fail, None)
        assert exc.value.code == 1

        captured = capsys.readouterr()
        out = json.loads(captured.out)
        assert out["status"] == "failed"

        # 2. External destination success with --allow-external-dest
        args_ext_ok = argparse.Namespace(
            subcommand="quarantine",
            quarantine_command="release",
            job_ids_pos=[job_ext],
            job_ids=None,
            job_id=None,
            dest_dir=ext_dir,
            conflict_policy="rename",
            allow_external_dest=True,
            yes=True,
            db_path=db.db_path,
            quiet=True,
            json=True,
        )
        with pytest.raises(SystemExit) as exc:
            handle_quarantine_command(args_ext_ok, None)
        assert exc.value.code == 0

        captured = capsys.readouterr()
        out = json.loads(captured.out)
        assert out["status"] == "success"

        # 3. Conflict policy 'skip' collision fails via CLI
        job_skip = stage_dummy_file(service, tmp_dir, "collision.txt")
        dest_folder = os.path.join(tmp_dir, "cli_collision_dest")
        os.makedirs(dest_folder, exist_ok=True)
        with open(os.path.join(dest_folder, "collision.txt"), "w") as f:
            f.write("existing")

        args_skip = argparse.Namespace(
            subcommand="quarantine",
            quarantine_command="release",
            job_ids_pos=[job_skip],
            job_ids=None,
            job_id=None,
            dest_dir=dest_folder,
            conflict_policy="skip",
            allow_external_dest=False,
            yes=True,
            db_path=db.db_path,
            quiet=True,
            json=True,
        )
        with pytest.raises(SystemExit) as exc:
            handle_quarantine_command(args_skip, None)
        assert exc.value.code == 1

        captured = capsys.readouterr()
        out = json.loads(captured.out)
        assert out["status"] == "failed"

        # 4. Conflict policy 'overwrite' replaces and succeeds via CLI
        args_overwrite = argparse.Namespace(
            subcommand="quarantine",
            quarantine_command="release",
            job_ids_pos=[job_skip],
            job_ids=None,
            job_id=None,
            dest_dir=dest_folder,
            conflict_policy="overwrite",
            allow_external_dest=False,
            yes=True,
            db_path=db.db_path,
            quiet=True,
            json=True,
        )
        with pytest.raises(SystemExit) as exc:
            handle_quarantine_command(args_overwrite, None)
        assert exc.value.code == 0

        captured = capsys.readouterr()
        out = json.loads(captured.out)
        assert out["status"] == "success"
    finally:
        shutil.rmtree(ext_dir, ignore_errors=True)


def test_quarantine_vault_modal_multi_selection(test_db_and_dir):
    """Test QuarantineVaultModal multi-selection, select-all, and selection state tracking."""
    db, tmp_dir = test_db_and_dir
    service = QuarantineInterceptorService(db=db)

    job1 = stage_dummy_file(service, tmp_dir, "ui1.txt")
    job2 = stage_dummy_file(service, tmp_dir, "ui2.txt")

    async def _test():
        modal = QuarantineVaultModal(db=db, base_dir=tmp_dir)
        settings = AppSettings()
        settings._settings_model.AI_CONSENT_GRANTED = True
        app = AutoSorterTUI(settings=settings)

        async with app.run_test() as pilot:
            await app.push_screen(modal)
            await pilot.pause()
            await app.workers.wait_for_complete()
            await pilot.pause()

            table = modal.query_one("#quarantine-table")
            assert table.row_count == 2

            # Select All check
            select_all_chk = modal.query_one("#chk-select-all")
            select_all_chk.value = True
            await pilot.pause()

            assert len(modal.selected_job_ids) == 2
            assert job1 in modal.selected_job_ids
            assert job2 in modal.selected_job_ids

            # Deselect All check
            select_all_chk.value = False
            await pilot.pause()

            assert len(modal.selected_job_ids) == 0

            # Toggle single row selection
            modal.selected_job_ids.add(job1)
            modal._update_selection_count_label()
            await pilot.pause()

            count_lbl = modal.query_one("#lbl-selection-count")
            assert "Selected: 1/2" in str(count_lbl.render())

    asyncio.run(_test())


def test_quarantine_batch_chunked_commits_prefetch_and_scanfilter_caching(
    test_db_and_dir, monkeypatch
):
    """200-item batches use bounded 50-item commits, bulk prefetch, and 1 ScanFilter per base_dir."""
    from app.core.scanner import ScanFilter

    db, tmp_dir = test_db_and_dir
    service = QuarantineInterceptorService(db=db)

    base_a = os.path.join(tmp_dir, "ws_a")
    base_b = os.path.join(tmp_dir, "ws_b")
    os.makedirs(base_a, exist_ok=True)
    os.makedirs(base_b, exist_ok=True)

    release_ids: list[str] = []
    for idx in range(200):
        base = base_a if idx < 100 else base_b
        q_dir = os.path.join(base, ".sortify_quarantine")
        os.makedirs(q_dir, exist_ok=True)
        staged = os.path.join(q_dir, f"rel_{idx}.txt")
        with open(staged, "w", encoding="utf-8") as fh:
            fh.write(f"release body {idx}\n")
        jid = f"qjob_rel_{idx:03d}"
        db.stage_quarantine_record(
            job_id=jid,
            base_dir=base,
            original_filepath=f"rel_{idx}.txt",
            staged_filepath=staged,
            file_hash=f"rel_hash_{idx:03d}",
        )
        release_ids.append(jid)

    write_calls = 0
    orig_execute_write = db.worker.execute_write

    def counting_execute_write(fn, *args, **kwargs):
        nonlocal write_calls
        write_calls += 1
        return orig_execute_write(fn, *args, **kwargs)

    per_item_read_calls = 0
    orig_get_record = Database.get_quarantine_record

    def counting_get_record(self, job_id):
        nonlocal per_item_read_calls
        per_item_read_calls += 1
        return orig_get_record(self, job_id)

    scan_filter_builds = 0
    orig_from_settings = ScanFilter.from_settings

    def counting_from_settings(cls, *args, **kwargs):
        nonlocal scan_filter_builds
        scan_filter_builds += 1
        return orig_from_settings(*args, **kwargs)

    monkeypatch.setattr(db.worker, "execute_write", counting_execute_write)
    monkeypatch.setattr(Database, "get_quarantine_record", counting_get_record)
    monkeypatch.setattr(
        ScanFilter, "from_settings", classmethod(counting_from_settings)
    )

    rel_results = service.release_quarantine_batch(release_ids)
    assert len(rel_results) == 200
    assert all(r["status"] == "RELEASED" for r in rel_results)
    assert write_calls == 4
    assert per_item_read_calls == 0
    assert scan_filter_builds == 2

    # Spot-check DB state and files
    assert os.path.exists(os.path.join(base_a, "rel_0.txt"))
    assert os.path.exists(os.path.join(base_b, "rel_199.txt"))
    rec_first = orig_get_record(db, release_ids[0])
    assert rec_first is not None
    assert rec_first["status"] == "RELEASED"
    assert rec_first["policy_action"] == "release"

    # --- 200-item dismiss (restore) in 1 base_dir ---
    restore_ids: list[str] = []
    q_dir_a = os.path.join(base_a, ".sortify_quarantine")
    for idx in range(200):
        staged = os.path.join(q_dir_a, f"rst_{idx}.txt")
        with open(staged, "w", encoding="utf-8") as fh:
            fh.write(f"restore body {idx}\n")
        jid = f"qjob_rst_{idx:03d}"
        db.stage_quarantine_record(
            job_id=jid,
            base_dir=base_a,
            original_filepath=f"rst_{idx}.txt",
            staged_filepath=staged,
            file_hash=f"rst_hash_{idx:03d}",
        )
        restore_ids.append(jid)

    write_calls = 0
    per_item_read_calls = 0
    scan_filter_builds = 0
    rst_results = service.dismiss_quarantine_batch(restore_ids, disposition="restore")
    assert len(rst_results) == 200
    assert all(r["status"] == "DISMISSED" for r in rst_results)
    assert write_calls == 4
    assert per_item_read_calls == 0
    assert scan_filter_builds == 1

    # --- 200-item dismiss (trash) in 1 base_dir ---
    trash_ids: list[str] = []
    for idx in range(200):
        staged = os.path.join(q_dir_a, f"tr_{idx}.txt")
        with open(staged, "w", encoding="utf-8") as fh:
            fh.write(f"trash body {idx}\n")
        jid = f"qjob_tr_{idx:03d}"
        db.stage_quarantine_record(
            job_id=jid,
            base_dir=base_a,
            original_filepath=f"tr_{idx}.txt",
            staged_filepath=staged,
            file_hash=f"tr_hash_{idx:03d}",
        )
        trash_ids.append(jid)

    write_calls = 0
    per_item_read_calls = 0
    tr_results = service.dismiss_quarantine_batch(
        trash_ids, disposition="trash", trash_fn=lambda p: os.remove(p)
    )
    assert len(tr_results) == 200
    assert all(r["status"] == "DISMISSED" for r in tr_results)
    assert write_calls == 4
    assert per_item_read_calls == 0


def test_quarantine_batch_chunk_commit_failure_rolls_back_relocations_and_backups(
    test_db_and_dir, monkeypatch
):
    """When a chunk DB commit fails, prior chunks stay committed and the failed chunk rolls back files and overwrite backups."""
    db, tmp_dir = test_db_and_dir
    service = QuarantineInterceptorService(db=db)
    q_dir = os.path.join(tmp_dir, ".sortify_quarantine")
    os.makedirs(q_dir, exist_ok=True)

    # 60 items -> chunk 1 has 50 items, chunk 2 has 10 items
    job_ids: list[str] = []
    staged_paths: dict[str, str] = {}
    dest_paths: dict[str, str] = {}
    for idx in range(60):
        staged = os.path.join(q_dir, f"rb_{idx}.txt")
        with open(staged, "w", encoding="utf-8") as fh:
            fh.write(f"new staged content {idx}\n")
        dest = os.path.join(tmp_dir, f"rb_{idx}.txt")
        if idx >= 50:
            # Pre-existing destination file so overwrite creates a displaced backup
            with open(dest, "w", encoding="utf-8") as fh:
                fh.write(f"original displaced content {idx}\n")
        jid = f"qjob_rb_{idx:03d}"
        db.stage_quarantine_record(
            job_id=jid,
            base_dir=tmp_dir,
            original_filepath=f"rb_{idx}.txt",
            staged_filepath=staged,
            file_hash=f"rb_hash_{idx:03d}",
        )
        job_ids.append(jid)
        staged_paths[jid] = staged
        dest_paths[jid] = dest

    orig_execute_write = db.worker.execute_write
    commit_attempt = 0

    def fail_second_chunk(fn, *args, **kwargs):
        nonlocal commit_attempt
        commit_attempt += 1
        if commit_attempt == 2:
            raise RuntimeError("Simulated chunk 2 commit failure")
        return orig_execute_write(fn, *args, **kwargs)

    monkeypatch.setattr(db.worker, "execute_write", fail_second_chunk)

    results = service.release_quarantine_batch(job_ids, conflict_policy="overwrite")
    assert len(results) == 60
    assert commit_attempt == 2

    # Chunk 1 (0..49) remains committed and relocated
    for idx in range(50):
        jid = job_ids[idx]
        assert results[idx]["status"] == "RELEASED"
        assert os.path.exists(dest_paths[jid])
        assert not os.path.exists(staged_paths[jid])
        rec = db.get_quarantine_record(jid)
        assert rec is not None and rec["status"] == "RELEASED"

    # Chunk 2 (50..59) failed and rolled back both relocated files and displaced overwrite backups
    for idx in range(50, 60):
        jid = job_ids[idx]
        assert results[idx]["status"] == "FAILED"
        assert "Simulated chunk 2 commit failure" in results[idx]["error"]
        assert os.path.exists(staged_paths[jid])
        with open(staged_paths[jid], encoding="utf-8") as fh:
            assert fh.read() == f"new staged content {idx}\n"
        assert os.path.exists(dest_paths[jid])
        with open(dest_paths[jid], encoding="utf-8") as fh:
            assert fh.read() == f"original displaced content {idx}\n"
        rec = db.get_quarantine_record(jid)
        assert rec is not None and rec["status"] == "STAGED"

    # Also verify dismiss_quarantine_batch(restore) rollback (overwrite backup + same-content staged copy preserved)
    monkeypatch.setattr(db.worker, "execute_write", orig_execute_write)
    dism_staged_ow = os.path.join(q_dir, "dism_ow.txt")
    with open(dism_staged_ow, "w", encoding="utf-8") as fh:
        fh.write("staged overwrite content\n")
    dism_dest_ow = os.path.join(tmp_dir, "dism_ow.txt")
    with open(dism_dest_ow, "w", encoding="utf-8") as fh:
        fh.write("existing dest content\n")
    db.stage_quarantine_record(
        job_id="qjob_dism_ow",
        base_dir=tmp_dir,
        original_filepath="dism_ow.txt",
        staged_filepath=dism_staged_ow,
        file_hash="hash_dism_ow",
    )

    dism_staged_same = os.path.join(q_dir, "dism_same.txt")
    dism_dest_same = os.path.join(tmp_dir, "dism_same.txt")
    for p in (dism_staged_same, dism_dest_same):
        with open(p, "w", encoding="utf-8") as fh:
            fh.write("identical content\n")
    db.stage_quarantine_record(
        job_id="qjob_dism_same",
        base_dir=tmp_dir,
        original_filepath="dism_same.txt",
        staged_filepath=dism_staged_same,
        file_hash="hash_dism_same",
    )

    def fail_always(fn, *args, **kwargs):
        raise RuntimeError("Simulated dismiss commit failure")

    monkeypatch.setattr(db.worker, "execute_write", fail_always)
    dism_results = service.dismiss_quarantine_batch(
        ["qjob_dism_ow", "qjob_dism_same"],
        disposition="restore",
        conflict_policy="overwrite",
    )
    assert all(r["status"] == "FAILED" for r in dism_results)
    assert os.path.exists(dism_staged_ow)
    with open(dism_dest_ow, encoding="utf-8") as fh:
        assert fh.read() == "existing dest content\n"
    # Same-content staged duplicate must NOT be deleted when commit fails
    assert os.path.exists(dism_staged_same)
    assert os.path.exists(dism_dest_same)


def test_quarantine_batch_falls_back_when_db_methods_overridden(
    test_db_and_dir, monkeypatch
):
    """Overridden get_quarantine_record / update_quarantine_status fall back to per-item calls."""
    db, tmp_dir = test_db_and_dir
    service = QuarantineInterceptorService(db=db)
    job1 = stage_dummy_file(service, tmp_dir, "fb1.txt")
    job2 = stage_dummy_file(service, tmp_dir, "fb2.txt")

    read_calls: list[str] = []
    update_calls: list[str] = []
    orig_read = db.get_quarantine_record
    orig_update = db.update_quarantine_status

    def custom_read(job_id: str):
        read_calls.append(job_id)
        return orig_read(job_id)

    def custom_update(job_id: str, *args, **kwargs):
        update_calls.append(job_id)
        return orig_update(job_id, *args, **kwargs)

    monkeypatch.setattr(db, "get_quarantine_record", custom_read)
    monkeypatch.setattr(db, "update_quarantine_status", custom_update)

    res = service.release_quarantine_batch([job1])
    assert res[0]["status"] == "RELEASED"
    assert read_calls == [job1]
    assert update_calls == [job1]

    read_calls.clear()
    update_calls.clear()
    res_dism = service.dismiss_quarantine_batch([job2], disposition="restore")
    assert res_dism[0]["status"] == "DISMISSED"
    assert read_calls == [job2]
    assert update_calls == [job2]


def test_private_batch_helpers_direct_branches(test_db_and_dir, monkeypatch):
    """Direct unit tests for _run_quarantine_batch, _prepare_batch_record, and _check_protected_destination."""
    db, tmp_dir = test_db_and_dir
    service = QuarantineInterceptorService(db=db)

    # 1. _run_quarantine_batch deduplicates IDs, isolates failures, and invokes on_error
    seen: list[str] = []
    errors_seen: list[tuple[str, str]] = []

    def handler(jid: str) -> dict[str, str]:
        seen.append(jid)
        if jid == "bad":
            raise RuntimeError("boom")
        return {"job_id": jid, "status": "OK"}

    batch_res = service._run_quarantine_batch(
        ["ok1", "bad", "ok1", "ok2"],
        action_label="test",
        handler=handler,
        on_error=lambda jid, exc: errors_seen.append((jid, str(exc))),
    )
    assert seen == ["ok1", "bad", "ok2"]
    assert errors_seen == [("bad", "boom")]
    assert batch_res == [
        {"job_id": "ok1", "status": "OK"},
        {"job_id": "bad", "status": "FAILED", "error": "boom"},
        {"job_id": "ok2", "status": "OK"},
    ]

    # 2. _prepare_batch_record handles missing, target, conflicting, and fallback filename
    prepared, early = service._prepare_batch_record(
        "qjob_missing",
        prefetched_records={},
        target_status="RELEASED",
        already_details="already released",
        conflicting_status="DISMISSED",
        conflict_error="cannot release dismissed",
        fallback_filename="released_file",
    )
    assert prepared is None
    assert early == {
        "job_id": "qjob_missing",
        "status": "FAILED",
        "error": "Quarantine record not found for job ID 'qjob_missing'",
    }

    # 3. _check_protected_destination works without caches (uncached path)
    dest_file = os.path.join(tmp_dir, "secret.txt")
    monkeypatch.setattr(service, "_is_protected_destination", lambda _d, _b: True)
    protected = service._check_protected_destination(
        job_id="qjob_prot",
        candidate_dest=dest_file,
        effective_base=tmp_dir,
        action_name="Release",
    )
    assert protected == {
        "job_id": "qjob_prot",
        "status": "FAILED",
        "error": f"Release destination '{dest_file}' is inside a protected path (PROTECTED_PATHS)",
    }

    monkeypatch.setattr(service, "_is_protected_destination", lambda _d, _b: False)
    assert (
        service._check_protected_destination(
            job_id="qjob_prot",
            candidate_dest=dest_file,
            effective_base=tmp_dir,
            action_name="Release",
        )
        is None
    )


def test_batch_exception_manual_review_only_on_release_and_non_batch_dismiss_restore(
    test_db_and_dir, monkeypatch
):
    """Release marks MANUAL_REVIEW_REQUIRED on uncaught errors; dismiss does not; non-batch dismiss relocates."""
    db, tmp_dir = test_db_and_dir
    service = QuarantineInterceptorService(db=db)

    # Release uncaught exception in batch-commit mode -> MANUAL_REVIEW_REQUIRED
    job_rel_batch = stage_dummy_file(service, tmp_dir, "err_rel_batch.txt")
    monkeypatch.setattr(
        service,
        "_relocate_for_batch_chunk",
        lambda **_kwargs: (_ for _ in ()).throw(RuntimeError("relocate boom")),
    )
    rel_res = service.release_quarantine_batch([job_rel_batch])
    assert rel_res == [
        {"job_id": job_rel_batch, "status": "FAILED", "error": "relocate boom"}
    ]
    rec_rel = db.get_quarantine_record(job_rel_batch)
    assert rec_rel is not None
    assert rec_rel["status"] == "MANUAL_REVIEW_REQUIRED"

    # Dismiss uncaught exception -> FAILED without MANUAL_REVIEW_REQUIRED
    job_dism_err = stage_dummy_file(service, tmp_dir, "err_dism.txt")
    os.remove(os.path.join(tmp_dir, "err_dism.txt"))
    dism_res = service.dismiss_quarantine_batch([job_dism_err], disposition="restore")
    assert dism_res == [
        {"job_id": job_dism_err, "status": "FAILED", "error": "relocate boom"}
    ]
    rec_dism = db.get_quarantine_record(job_dism_err)
    assert rec_dism is not None
    assert rec_dism["status"] == "STAGED"

    # Non-batch-commit dismiss restore when original file is absent -> relocates staged file
    monkeypatch.undo()
    job_dism_reloc = stage_dummy_file(service, tmp_dir, "dism_reloc.txt")
    orig_path = os.path.join(tmp_dir, "dism_reloc.txt")
    os.remove(orig_path)
    orig_update = db.update_quarantine_status
    monkeypatch.setattr(
        db, "update_quarantine_status", lambda *a, **kw: orig_update(*a, **kw)
    )
    reloc_res = service.dismiss_quarantine_batch(
        [job_dism_reloc], disposition="restore"
    )
    assert reloc_res[0]["status"] == "DISMISSED"
    assert reloc_res[0]["disposition"] == "restore"
    assert os.path.exists(orig_path)


def test_relocate_for_batch_chunk_restores_displaced_backup_on_move_error(
    tmp_path, monkeypatch
):
    """_relocate_for_batch_chunk restores displaced backup and re-raises on staged move failure."""
    import app.core.quarantine_interceptor as qi_mod

    base_dir = tmp_path / "base"
    staged_dir = base_dir / "_Quarantine_Staging"
    base_dir.mkdir()
    staged_dir.mkdir()

    staged_file = staged_dir / "item.txt"
    staged_file.write_text("new_staged", encoding="utf-8")
    dest_file = base_dir / "item.txt"
    dest_file.write_text("original_dest", encoding="utf-8")

    real_move = qi_mod.resilient_move
    move_calls = 0

    def fail_second_move(src: str, dst: str) -> str:
        nonlocal move_calls
        move_calls += 1
        if move_calls == 2:
            raise OSError("simulated staged move failure")
        return real_move(src, dst)

    monkeypatch.setattr(qi_mod, "resilient_move", fail_second_move)

    with pytest.raises(OSError, match="simulated staged move failure"):
        QuarantineInterceptorService._relocate_for_batch_chunk(
            job_id="qjob_chunk_err",
            staged_path=str(staged_file),
            candidate_dest=str(dest_file),
            target_parent=str(base_dir),
            effective_base=str(base_dir),
            conflict_policy="overwrite",
        )

    assert move_calls == 3
    assert staged_file.read_text(encoding="utf-8") == "new_staged"
    assert dest_file.read_text(encoding="utf-8") == "original_dest"


def test_rollback_chunk_relocations_continues_when_backup_restore_fails(
    tmp_path, monkeypatch
):
    """_rollback_chunk_relocations suppresses backup restore errors and restores remaining entries."""
    import app.core.quarantine_interceptor as qi_mod

    backup_a = tmp_path / "backup_a.txt"
    dest_a = tmp_path / "dest_a.txt"
    backup_a.write_text("orig_a", encoding="utf-8")

    backup_b = tmp_path / "backup_b.txt"
    dest_b = tmp_path / "dest_b.txt"
    backup_b.write_text("orig_b", encoding="utf-8")

    real_move = qi_mod.resilient_move

    def fail_for_b(src: str, dst: str) -> str:
        if src == str(backup_b):
            raise OSError("cannot restore b")
        return real_move(src, dst)

    monkeypatch.setattr(qi_mod, "resilient_move", fail_for_b)

    QuarantineInterceptorService._rollback_chunk_relocations(
        [
            {
                "staged_path": None,
                "actual_dest": str(dest_a),
                "moved": False,
                "displaced_backup": str(backup_a),
                "dest_file_path": str(dest_a),
            },
            {
                "staged_path": None,
                "actual_dest": str(dest_b),
                "moved": False,
                "displaced_backup": str(backup_b),
                "dest_file_path": str(dest_b),
            },
        ]
    )

    assert not dest_b.exists()
    assert backup_b.exists()
    assert dest_a.read_text(encoding="utf-8") == "orig_a"
    assert not backup_a.exists()
