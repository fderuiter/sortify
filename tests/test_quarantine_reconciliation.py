"""End-to-end reconciliation tests for quarantine actions, guarded release, scoped re-inspection, and session undo."""

import argparse
import asyncio
import json
import os
import stat
import sys
from types import SimpleNamespace
from unittest import mock

import pytest
from textual.widgets import Button, DataTable, Input, RadioSet, Static

from smart_autosorter.cli.quarantine_cli import handle_quarantine_command
from smart_autosorter.config import AppSettings
from smart_autosorter.core.db_conn import clear_connection_cache
from smart_autosorter.core.domain_contracts import validate_quarantine_transition
from smart_autosorter.core.pipeline import SortPipeline
from smart_autosorter.core.quarantine_interceptor import (
    QuarantineInterceptorService,
    _is_content_approved_for_release,
)
from smart_autosorter.core.resilient_file_ops import resilient_file_hash
from smart_autosorter.core.services import acquire_services
from smart_autosorter.ui.modals.quarantine import (
    QuarantineDismissConfirmModal,
    QuarantineVaultModal,
)
from smart_autosorter.ui.tui import AutoSorterTUI

pytestmark = pytest.mark.xdist_group(name="tui_recovery_quarantine")


@pytest.fixture
def env(tmp_path):
    """Create isolated DB, CacheManager, HistoryManager, and workspace root."""
    clear_connection_cache(only_current_and_inactive=False)
    db_path = str(tmp_path / "sortify.db")
    workspace = tmp_path / "workspace"
    workspace.mkdir(parents=True, exist_ok=True)
    with acquire_services(db_path=db_path) as services:
        yield {
            "tmp_path": tmp_path,
            "workspace": workspace,
            "db_path": db_path,
            "services": services,
            "worker": services.worker,
            "db": services.db,
            "cache": services.cache,
            "history": services.history,
        }
    clear_connection_cache(only_current_and_inactive=False)


def _create_quarantined_mover_session(env, rel_path: str = "Clinics/2025/note.pdf"):
    """Simulate a completed sort session that moved a sensitive file to _Compliance_Quarantine."""
    workspace = env["workspace"]
    db = env["db"]
    history = env["history"]

    orig_path = workspace / rel_path
    orig_path.parent.mkdir(parents=True, exist_ok=True)
    orig_path.write_text("Sensitive clinical record for Subject 404", encoding="utf-8")
    file_hash = resilient_file_hash(str(orig_path))
    file_size = orig_path.stat().st_size

    q_dir = workspace / "_Compliance_Quarantine"
    q_dir.mkdir(parents=True, exist_ok=True)
    q_path = q_dir / os.path.basename(rel_path)
    os.replace(orig_path, q_path)

    session_id = "sess_quarantine_sync_01"
    history.start_session(str(workspace), session_id)
    seq = history.moves.record_intent(
        session_id,
        str(orig_path),
        str(q_path),
        src_sha256=file_hash,
        size=file_size,
    )
    history.moves.mark_done(session_id, seq, str(q_path))
    history.moves.mark_verified(session_id, seq)
    history.complete_session(session_id)

    job_id = "qjob_mover_sync01"
    db.stage_quarantine_record(
        job_id=job_id,
        base_dir=str(workspace),
        original_filepath=rel_path,
        staged_filepath=str(q_path),
        file_hash=file_hash,
        policy_action="sensitivity_hold",
    )
    db.update_quarantine_status(job_id=job_id, status="IN_INSPECTION")
    db.update_quarantine_status(
        job_id=job_id,
        status="QUARANTINED",
        policy_action="sensitivity_hold",
    )
    return session_id, job_id, orig_path, q_path, file_hash


def test_tui_vault_focus_search_dismiss_confirm_and_rescan_on_close(env):
    """Opening vault focuses table, / focuses search, d opens dismiss confirm modal, and closing rescans."""
    db = env["db"]
    workspace = env["workspace"]
    src_file = workspace / "Clinics" / "2025" / "intake.txt"
    src_file.parent.mkdir(parents=True, exist_ok=True)
    src_file.write_text("patient intake notes", encoding="utf-8")

    service = QuarantineInterceptorService(db=db)
    staged = service.stage_incoming_file(
        source_path=str(src_file),
        base_dir=str(workspace),
        original_relative_path="Clinics/2025/intake.txt",
        policy_action="quarantine",
    )
    # Remove source file as daemon does after quarantine hold
    os.remove(src_file)
    job_id = staged["job_id"]
    staged_path = staged["staged_filepath"]

    async def _test():
        settings = AppSettings()
        settings._settings_model.AI_CONSENT_GRANTED = True
        app = AutoSorterTUI(settings=settings)
        app.base_dir = str(workspace)
        app.app_session = mock.MagicMock(db=db)
        rescan_mock = mock.MagicMock()
        app.action_scan_directory = rescan_mock

        async with app.run_test() as pilot:
            await pilot.pause()
            app.action_open_quarantine_vault()
            await pilot.pause()
            await app.workers.wait_for_complete()
            await pilot.pause()

            assert isinstance(app.screen, QuarantineVaultModal)
            vault = app.screen
            # 1. Table is focused on mount
            assert app.focused is vault.query_one("#quarantine-table", DataTable)

            # 2. Pressing '/' focuses search input
            await pilot.press("slash")
            await pilot.pause()
            assert app.focused is vault.query_one("#quarantine-search-input", Input)

            # Move focus back to table and press 'd' -> opens confirmation modal
            vault.query_one("#quarantine-table", DataTable).focus()
            await pilot.pause()
            await pilot.press("d")
            await pilot.pause()
            assert isinstance(app.screen, QuarantineDismissConfirmModal)

            # Cancel first: record and staged file stay intact
            confirm_modal = app.screen
            a11y_result = confirm_modal.audit_a11y_compliance()
            assert (
                a11y_result.get("violations") == [] or "violations" not in a11y_result
            )
            confirm_modal.query_one("#btn-dismiss-cancel", Button).press()
            await pilot.pause()
            assert isinstance(app.screen, QuarantineVaultModal)
            assert db.get_quarantine_record(job_id)["status"] == "STAGED"
            assert os.path.exists(staged_path)

            # Open dismiss confirmation again and confirm default restore
            await pilot.press("d")
            await pilot.pause()
            assert isinstance(app.screen, QuarantineDismissConfirmModal)
            rset = app.screen.query_one("#dismiss-strategy-radioset", RadioSet)
            assert rset.pressed_index == 0
            app.screen.query_one("#btn-dismiss-confirm", Button).press()
            await pilot.pause()
            await app.workers.wait_for_complete()
            await pilot.pause()

            assert db.get_quarantine_record(job_id)["status"] == "DISMISSED"
            assert not os.path.exists(staged_path)
            assert src_file.exists()

            # Inline batch summary banner shows destination path
            summary = vault.query_one("#quarantine-batch-summary", Static)
            summary_text = str(getattr(summary, "content", summary))
            assert "Batch Dismiss Complete" in summary_text
            assert str(src_file) in summary_text

            # Closing vault after mutation triggers TUI rescan
            await pilot.press("escape")
            await pilot.pause()
            rescan_mock.assert_called_once()

    asyncio.run(_test())


def test_cli_dismiss_restore_trash_and_confirmation_guard(env, capsys):
    """CLI quarantine dismiss supports --restore-source, --trash --yes, and requires --yes for --trash."""
    db = env["db"]
    workspace = env["workspace"]
    service = QuarantineInterceptorService(db=db)

    # 1. Restore disposition removes staged copy after daemon deleted source
    f1 = workspace / "Clinics" / "2025" / "doc1.txt"
    f1.parent.mkdir(parents=True, exist_ok=True)
    f1.write_text("doc 1", encoding="utf-8")
    s1 = service.stage_incoming_file(
        str(f1), str(workspace), original_relative_path="Clinics/2025/doc1.txt"
    )
    os.remove(f1)

    args_restore = argparse.Namespace(
        subcommand="quarantine",
        quarantine_command="dismiss",
        job_ids_pos=[s1["job_id"]],
        job_ids=None,
        job_id=None,
        restore_source=True,
        trash=False,
        yes=True,
        db_path=env["db_path"],
        quiet=True,
        json=True,
    )
    with pytest.raises(SystemExit) as exc:
        handle_quarantine_command(args_restore, AppSettings())
    assert exc.value.code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "success"
    assert payload["disposition"] == "restore"
    assert not os.path.exists(s1["staged_filepath"])
    assert f1.exists()

    # 2. --trash without --yes in JSON mode exits with code 2
    f2 = workspace / "doc2.txt"
    f2.write_text("doc 2", encoding="utf-8")
    s2 = service.stage_incoming_file(str(f2), str(workspace))
    os.remove(f2)

    args_trash_no_yes = argparse.Namespace(
        subcommand="quarantine",
        quarantine_command="dismiss",
        job_ids_pos=[s2["job_id"]],
        job_ids=None,
        job_id=None,
        restore_source=False,
        trash=True,
        yes=False,
        db_path=env["db_path"],
        quiet=True,
        json=True,
    )
    with pytest.raises(SystemExit) as exc:
        handle_quarantine_command(args_trash_no_yes, AppSettings())
    assert exc.value.code == 2
    assert os.path.exists(s2["staged_filepath"])
    capsys.readouterr()

    # 3. --trash --yes removes staged copy via send_to_os_trash
    trashed_calls: list[str] = []

    def _fake_trash(path: str) -> None:
        trashed_calls.append(path)
        os.remove(path)

    with mock.patch("send2trash.send2trash", side_effect=_fake_trash):
        args_trash_yes = argparse.Namespace(
            subcommand="quarantine",
            quarantine_command="dismiss",
            job_ids_pos=[s2["job_id"]],
            job_ids=None,
            job_id=None,
            restore_source=False,
            trash=True,
            yes=True,
            db_path=env["db_path"],
            quiet=True,
            json=True,
        )
        with pytest.raises(SystemExit) as exc:
            handle_quarantine_command(args_trash_yes, AppSettings())
        assert exc.value.code == 0
    payload_trash = json.loads(capsys.readouterr().out)
    assert payload_trash["disposition"] == "trash"
    assert len(trashed_calls) == 1
    assert not os.path.exists(s2["staged_filepath"])
    assert not f2.exists()


def test_reinspect_clears_stale_quarantine_policy_and_evaluates_folder_scopes(env):
    """Re-inspection clears stale quarantine action when policies are deleted and honors FOLDER_RULE_SCOPES."""
    db = env["db"]
    workspace = env["workspace"]
    doc = workspace / "report.txt"
    doc.write_text("Routine quarterly status summary", encoding="utf-8")

    # Stage & quarantine under an active keyword policy
    hold_policy = [
        {
            "type": "keyword",
            "expression": "quarterly",
            "action": "quarantine",
            "priority": 100,
        }
    ]
    svc_hold = QuarantineInterceptorService(db=db, policies=hold_policy)
    staged = svc_hold.stage_incoming_file(str(doc), str(workspace))
    os.remove(doc)
    res_hold = svc_hold.process_quarantine_job(staged["job_id"])
    assert res_hold["status"] == "QUARANTINED"
    assert res_hold["policy_action"] == "quarantine"

    # Delete all quarantine policies and re-inspect: stale policy_action must NOT re-quarantine
    svc_empty = QuarantineInterceptorService(db=db, policies=[])
    res_clear = svc_empty.process_quarantine_job(staged["job_id"])
    assert res_clear["status"] == "RELEASED"
    assert res_clear["policy_action"] == "release"
    assert doc.exists()

    # Folder-scoped rule evaluation via runtime_settings (FOLDER_RULE_SCOPES)
    doc2 = workspace / "scoped.txt"
    doc2.write_text("Contains scoped_secret_token marker", encoding="utf-8")
    staged2 = svc_empty.stage_incoming_file(str(doc2), str(workspace))
    os.remove(doc2)

    settings = AppSettings()
    settings._settings_model.POLICIES = []
    settings._settings_model.FOLDER_RULE_SCOPES = {
        str(workspace): {
            "POLICIES": [
                {
                    "type": "keyword",
                    "expression": "scoped_secret_token",
                    "action": "quarantine",
                    "target_path": "_Compliance_Quarantine",
                    "priority": 100,
                }
            ],
        }
    }
    svc_scoped = QuarantineInterceptorService(db=db, runtime_settings=settings)
    res_scoped = svc_scoped.process_quarantine_job(staged2["job_id"])
    assert res_scoped["status"] == "QUARANTINED"
    assert res_scoped["policy_action"] == "quarantine"


def test_archived_and_unarchived_transition_to_in_inspection(env):
    """ARCHIVED and UNARCHIVED records transition through IN_INSPECTION cleanly during re-inspection."""
    validate_quarantine_transition("ARCHIVED", "IN_INSPECTION")
    validate_quarantine_transition("UNARCHIVED", "IN_INSPECTION")

    db = env["db"]
    workspace = env["workspace"]
    for initial_state in ("ARCHIVED", "UNARCHIVED"):
        f = workspace / f"{initial_state.lower()}.txt"
        f.write_text("re-inspectable content", encoding="utf-8")
        svc = QuarantineInterceptorService(db=db, policies=[])
        staged = svc.stage_incoming_file(str(f), str(workspace))
        job_id = staged["job_id"]
        db.update_quarantine_status(job_id=job_id, status="IN_INSPECTION")
        db.update_quarantine_status(job_id=job_id, status=initial_state)

        res = svc.process_quarantine_job(job_id)
        assert res["status"] == "RELEASED"


def test_guarded_release_preserves_subpath_permissions_conflict_and_protected_paths(
    env,
):
    """Default release preserves nested subfolders, restores 0o644 mode, honors CONFLICT_POLICY, and blocks PROTECTED_PATHS."""
    db = env["db"]
    workspace = env["workspace"]

    nested = workspace / "Clinics" / "2025" / "note.pdf"
    nested.parent.mkdir(parents=True, exist_ok=True)
    nested.write_text("clinical note bytes", encoding="utf-8")
    if sys.platform != "win32":
        os.chmod(nested, 0o644)

    settings = AppSettings()
    settings._settings_model.CONFLICT_POLICY = "skip"
    settings._settings_model.PROTECTED_PATHS = [str(workspace / "ProtectedZone")]

    svc = QuarantineInterceptorService(db=db, runtime_settings=settings)
    staged = svc.stage_incoming_file(
        source_path=str(nested),
        base_dir=str(workspace),
        original_relative_path="Clinics/2025/note.pdf",
    )
    os.remove(nested)

    # 1. Default release restores nested subfolder and 0o644 permissions
    res = svc.release_quarantine_batch([staged["job_id"]])
    assert len(res) == 1
    assert res[0]["status"] == "RELEASED"
    assert os.path.normpath(res[0]["destination"]) == os.path.normpath(str(nested))
    assert nested.exists()
    if sys.platform != "win32":
        assert stat.S_IMODE(os.stat(nested).st_mode) == 0o644

    # 2. CONFLICT_POLICY=skip blocks overwriting existing destination
    staged_conflict = svc.stage_incoming_file(
        source_path=str(nested),
        base_dir=str(workspace),
        original_relative_path="Clinics/2025/note.pdf",
    )
    res_skip = svc.release_quarantine_batch([staged_conflict["job_id"]])
    assert res_skip[0]["status"] == "FAILED"
    assert "skip" in res_skip[0]["error"].lower()

    # 3. PROTECTED_PATHS blocks releasing into a protected folder
    prot_file = workspace / "ProtectedZone" / "secret.pdf"
    prot_file.parent.mkdir(parents=True, exist_ok=True)
    prot_file.write_text("protected file", encoding="utf-8")
    staged_prot = svc.stage_incoming_file(
        source_path=str(prot_file),
        base_dir=str(workspace),
        original_relative_path="ProtectedZone/secret.pdf",
    )
    os.remove(prot_file)
    res_prot = svc.release_quarantine_batch([staged_prot["job_id"]])
    assert res_prot[0]["status"] == "FAILED"
    assert "protected" in res_prot[0]["error"].lower()
    assert not prot_file.exists()


def test_release_then_session_undo_finishes_cleanly(env):
    """Releasing a mover-quarantined file and then undoing the sort session yields rolled_back with missing_count=0."""
    session_id, job_id, orig_path, q_path, _file_hash = (
        _create_quarantined_mover_session(env)
    )
    svc = QuarantineInterceptorService(db=env["db"])
    rel = svc.release_quarantine_batch([job_id])
    assert rel[0]["status"] == "RELEASED"
    assert orig_path.exists()
    assert not q_path.exists()

    pipeline = SortPipeline(
        session=SimpleNamespace(
            history_manager=env["history"], db=env["db"], cache=env["cache"]
        ),
        base_dir=str(env["workspace"]),
    )
    undo_res = pipeline.undo(session_id)
    assert undo_res.rollback_completed is True
    assert undo_res.summary.get("session_status") == "rolled_back"
    assert undo_res.summary.get("missing_count", 0) == 0
    assert orig_path.exists()


def test_session_undo_then_vault_check_updates_quarantine_records(env):
    """Undoing a sort session with _Compliance_Quarantine moves updates matching vault rows so release does not fail."""
    session_id, job_id, orig_path, q_path, file_hash = (
        _create_quarantined_mover_session(env)
    )

    pipeline = SortPipeline(
        session=SimpleNamespace(
            history_manager=env["history"], db=env["db"], cache=env["cache"]
        ),
        base_dir=str(env["workspace"]),
    )
    undo_res = pipeline.undo(session_id)
    assert undo_res.rollback_completed is True
    assert undo_res.summary.get("session_status") == "rolled_back"
    assert orig_path.exists()
    assert not q_path.exists()

    # Vault row is no longer QUARANTINED and does not falsely grant user-approved release exemption
    rec = env["db"].get_quarantine_record(job_id)
    assert rec is not None
    assert rec["status"] == "RELEASED"
    assert rec["policy_action"] == "session_undo"
    assert (
        _is_content_approved_for_release(
            env["db"], base_dir=str(env["workspace"]), file_hash=file_hash
        )
        is False
    )

    # Subsequent release call is idempotent and does not fail with MANUAL_REVIEW_REQUIRED
    svc = QuarantineInterceptorService(db=env["db"])
    rel = svc.release_quarantine_batch([job_id])
    assert rel[0]["status"] == "RELEASED"
    assert env["db"].get_quarantine_record(job_id)["status"] == "RELEASED"


def test_dismiss_trash_then_session_undo_finishes_cleanly(env):
    """Dismissing a mover-quarantined file to OS Trash and then undoing the sort session yields rolled_back cleanly."""
    session_id, job_id, orig_path, q_path, _file_hash = (
        _create_quarantined_mover_session(env)
    )
    trashed: list[str] = []

    def _fake_trash(path: str) -> None:
        trashed.append(path)
        os.remove(path)

    svc = QuarantineInterceptorService(db=env["db"])
    res = svc.dismiss_quarantine_batch(
        [job_id], disposition="trash", trash_fn=_fake_trash
    )
    assert res[0]["status"] == "DISMISSED"
    assert len(trashed) == 1
    assert not q_path.exists()
    assert not orig_path.exists()

    pipeline = SortPipeline(
        session=SimpleNamespace(
            history_manager=env["history"], db=env["db"], cache=env["cache"]
        ),
        base_dir=str(env["workspace"]),
    )
    undo_res = pipeline.undo(session_id)
    assert undo_res.rollback_completed is True
    assert undo_res.summary.get("session_status") == "rolled_back"
    assert undo_res.summary.get("missing_count", 0) == 0
