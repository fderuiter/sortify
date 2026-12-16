"""Unit and Textual UI tests for single-pass hashing, pre-flight workers, and async DropZone flows."""

from __future__ import annotations

import os
import threading
import types
from pathlib import Path
from typing import Any, Literal, cast
from unittest import mock

import pytest
from textual.widgets import Button, Input

from app.config import AppSettings
from app.core.pipeline import (
    DropBatchCoordinator,
    DropBatchGroupPlan,
    DropBatchPlan,
    DropBatchPlanItem,
)
from app.core.resilient_file_ops import (
    _PREFIX_HASH_BYTES,
    _hash_file,
    _HashingCancelledError,
    group_byte_identical_files,
    same_file_content,
)
from app.core.session import AppSession
from app.core.verifier import VerificationEngine
from app.ui.modals.drop_zone import DropPlanConfirmModal, DropZoneModal
from app.ui.modals.edit import DuplicateReviewModal
from app.ui.tui import AutoSorterTUI


def test_single_pass_hashing_and_prefix_filter(tmp_path: Path) -> None:
    """Same-size files with different prefixes avoid full SHA-256; duplicates hash at most once."""
    payload_size = _PREFIX_HASH_BYTES + 4096
    dup_a = tmp_path / "dup_a.bin"
    dup_b = tmp_path / "dup_b.bin"
    diff_prefix = tmp_path / "diff_prefix.bin"

    dup_content = b"A" * payload_size
    dup_a.write_bytes(dup_content)
    dup_b.write_bytes(dup_content)
    diff_prefix.write_bytes(b"B" * payload_size)

    hash_calls: list[str] = []
    real_hash_file = _hash_file

    def _counting_hash_file(path: str, **kwargs: Any) -> str:
        hash_calls.append(os.path.normpath(os.path.abspath(path)))
        return real_hash_file(path, **kwargs)

    progress_events: list[tuple[int, int]] = []
    shared_cache: dict[str, str] = {}

    with mock.patch(
        "app.core.resilient_file_ops._hash_file", side_effect=_counting_hash_file
    ):
        clusters = group_byte_identical_files(
            [str(dup_a), str(dup_b), str(diff_prefix)],
            precomputed_raw_hashes=shared_cache,
            progress_callback=lambda done, total: progress_events.append((done, total)),
        )

    assert len(clusters) == 1
    assert set(clusters[0]["paths"]) == {str(dup_a), str(dup_b)}
    assert progress_events
    assert progress_events[-1][0] == progress_events[-1][1] == 3
    # diff_prefix was filtered out by prefix digest -> zero full SHA-256 calls for it
    assert os.path.normpath(os.path.abspath(str(diff_prefix))) not in hash_calls
    # Each true duplicate was full-hashed exactly once (never re-hashed by same_file_content)
    assert hash_calls.count(os.path.normpath(os.path.abspath(str(dup_a)))) == 1
    assert hash_calls.count(os.path.normpath(os.path.abspath(str(dup_b)))) == 1
    assert len(shared_cache) == 2


def test_verifier_reuses_raw_hashes_across_stationary_duplicate_and_collision_checks(
    tmp_path: Path,
) -> None:
    """get_duplicate_groups and get_collision_groups hash each same-size candidate at most once."""
    dest_dir = tmp_path / "Docs"
    dest_dir.mkdir()
    stationary = dest_dir / "report.pdf"
    src_a = tmp_path / "report_a.pdf"
    src_b = tmp_path / "report_b.pdf"

    content = b"PDF-CONTENT-" * 7000  # > 64 KiB
    stationary.write_bytes(content)
    src_a.write_bytes(content)
    src_b.write_bytes(content)

    plan = {
        "Docs": {
            "report.pdf": {
                "__type__": "file",
                "filepath": str(src_a),
                "source_path": str(src_a),
                "target_filename": "report.pdf",
                "is_checked": True,
            },
            "report_copy.pdf": {
                "__type__": "file",
                "filepath": str(src_b),
                "source_path": str(src_b),
                "target_filename": "report.pdf",
                "is_checked": True,
            },
        }
    }

    hash_calls: list[str] = []
    real_hash_file = _hash_file

    def _counting_hash_file(path: str, **kwargs: Any) -> str:
        hash_calls.append(os.path.normpath(os.path.abspath(path)))
        return real_hash_file(path, **kwargs)

    shared_cache: dict[str, str] = {}
    with mock.patch(
        "app.core.resilient_file_ops._hash_file", side_effect=_counting_hash_file
    ):
        dup_groups = VerificationEngine.get_duplicate_groups(
            str(tmp_path), plan, precomputed_raw_hashes=shared_cache
        )
        col_groups = VerificationEngine.get_collision_groups(
            str(tmp_path), plan, precomputed_raw_hashes=shared_cache
        )

    assert len(dup_groups) == 1
    assert col_groups == []
    for p in (stationary, src_a, src_b):
        norm = os.path.normpath(os.path.abspath(str(p)))
        assert hash_calls.count(norm) == 1


def test_hashing_and_verifier_cancel_check_hooks(tmp_path: Path) -> None:
    """cancel_check aborts _hash_file, same_file_content, group_byte_identical_files, and verifier methods."""
    f1 = tmp_path / "a.bin"
    f2 = tmp_path / "b.bin"
    f1.write_bytes(b"X" * 2048)
    f2.write_bytes(b"X" * 2048)

    with pytest.raises(_HashingCancelledError):
        _hash_file(str(f1), cancel_check=lambda: True)

    assert same_file_content(str(f1), str(f2), cancel_check=lambda: True) is False
    assert (
        group_byte_identical_files([str(f1), str(f2)], cancel_check=lambda: True) == []
    )

    plan = {
        "Docs": {
            "a.bin": {
                "__type__": "file",
                "filepath": str(f1),
                "source_path": str(f1),
                "target_filename": "same.bin",
                "is_checked": True,
            },
            "b.bin": {
                "__type__": "file",
                "filepath": str(f2),
                "source_path": str(f2),
                "target_filename": "same.bin",
                "is_checked": True,
            },
        }
    }
    assert (
        VerificationEngine.get_duplicate_groups(
            str(tmp_path), plan, cancel_check=lambda: True
        )
        == []
    )
    assert (
        VerificationEngine.get_collision_groups(
            str(tmp_path), plan, cancel_check=lambda: True
        )
        == []
    )


def test_legacy_spy_monkeypatches_for_same_file_content_and_raw_file_hash(
    tmp_path: Path,
) -> None:
    """2-arg same_file_content and 1-arg raw_file_hash spies work without TypeError."""
    from app.core import resilient_file_ops as rfo_mod

    dest_dir = tmp_path / "Docs"
    dest_dir.mkdir()
    stationary = dest_dir / "item.txt"
    src_a = tmp_path / "item_a.txt"
    src_b = tmp_path / "item_b.txt"
    payload = b"identical-legacy-spy-bytes"
    stationary.write_bytes(payload)
    src_a.write_bytes(payload)
    src_b.write_bytes(payload)

    plan = {
        "Docs": {
            "item_a.txt": {
                "__type__": "file",
                "filepath": str(src_a),
                "source_path": str(src_a),
                "target_filename": "item.txt",
                "is_checked": True,
            },
            "item_b.txt": {
                "__type__": "file",
                "filepath": str(src_b),
                "source_path": str(src_b),
                "target_filename": "item.txt",
                "is_checked": True,
            },
        }
    }

    orig_same = rfo_mod.same_file_content
    orig_raw = rfo_mod.raw_file_hash
    same_calls: list[tuple[str, str]] = []
    raw_calls: list[str] = []

    def legacy_same(a: str, b: str) -> bool:
        same_calls.append((a, b))
        return orig_same(a, b)

    def legacy_raw(path: str) -> str:
        raw_calls.append(path)
        return orig_raw(path)

    with (
        mock.patch.object(rfo_mod, "same_file_content", side_effect=legacy_same),
        mock.patch.object(rfo_mod, "raw_file_hash", side_effect=legacy_raw),
    ):
        clusters = group_byte_identical_files(
            [str(src_a), str(src_b)],
            cancel_check=lambda: False,
        )
        assert len(clusters) == 1
        assert len(raw_calls) == 2
        assert len(same_calls) == 1

        same_calls.clear()
        raw_calls.clear()
        dup_groups = VerificationEngine.get_duplicate_groups(
            str(tmp_path), plan, cancel_check=lambda: False
        )
        assert len(dup_groups) == 1
        assert same_calls
        assert raw_calls

        same_calls.clear()
        col_groups = VerificationEngine.get_collision_groups(
            str(tmp_path), plan, cancel_check=lambda: False
        )
        assert col_groups == []
        assert same_calls


@pytest.mark.anyio
async def test_preflight_worker_runs_off_ui_thread_and_supports_cancellation(
    tmp_path: Path,
) -> None:
    """SortPipelineMixin pre-flight runs on a worker thread, respects busy guards, and cancels cleanly."""
    src_a = tmp_path / "doc_a.txt"
    src_b = tmp_path / "doc_b.txt"
    src_a.write_text("identical-payload", encoding="utf-8")
    src_b.write_text("identical-payload", encoding="utf-8")

    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    settings._settings_model.AI_CONSENT_GRANTED = True
    settings._settings_model.DUPLICATE_ACTION = "review"
    app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path), skip_wizard=True)
    session = AppSession(settings, base_dir=str(tmp_path))
    app.app_session = session

    ui_thread_id = threading.get_ident()
    worker_thread_ids: list[int] = []
    started_event = threading.Event()
    allow_finish_event = threading.Event()
    cancelled_inside_check = False

    def _blocking_dup_groups(*args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        nonlocal cancelled_inside_check
        worker_thread_ids.append(threading.get_ident())
        cancel_check = kwargs.get("cancel_check")
        started_event.set()
        for _ in range(200):
            if callable(cancel_check) and cancel_check():
                cancelled_inside_check = True
                return []
            if allow_finish_event.wait(0.01):
                break
        return []

    try:
        async with app.run_test(size=(120, 36)) as pilot:
            app.plan = {
                "Docs": {
                    "doc_a.txt": {
                        "__type__": "file",
                        "filepath": str(src_a),
                        "source_path": str(src_a),
                        "target_filename": "doc_a.txt",
                        "is_checked": True,
                    },
                    "doc_b.txt": {
                        "__type__": "file",
                        "filepath": str(src_b),
                        "source_path": str(src_b),
                        "target_filename": "doc_b.txt",
                        "is_checked": True,
                    },
                }
            }
            app.rebuild_tree(run_validation=False)
            await pilot.pause(0.05)

            with (
                mock.patch.object(
                    VerificationEngine,
                    "get_duplicate_groups",
                    side_effect=_blocking_dup_groups,
                ),
                mock.patch.object(app, "run_execute_worker") as mock_exec,
            ):
                app.action_execute_sort()
                # Wait for worker thread to enter duplicate check
                for _ in range(100):
                    if started_event.is_set():
                        break
                    await pilot.pause(0.01)

                assert started_event.is_set()
                assert worker_thread_ids and worker_thread_ids[0] != ui_thread_id
                assert app._is_operation_cancellable() is True
                assert app._announce_if_busy("scan") is True

                # Cancel mid-preflight
                app.action_cancel_active_operation()
                await app.workers.wait_for_complete()
                await pilot.pause(0.05)

                assert cancelled_inside_check is True
                assert mock_exec.call_count == 0
                assert app._active_operation_kind is None
    finally:
        allow_finish_event.set()
        session.close()


@pytest.mark.anyio
@pytest.mark.parametrize("dup_mode", ["skip", "stage", "trash"])
async def test_preflight_worker_auto_duplicate_modes_off_ui_thread(
    tmp_path: Path, dup_mode: Literal["skip", "stage", "trash"]
) -> None:
    """DUPLICATE_ACTION in skip/stage/trash runs duplicate and collision checks off the UI thread."""
    src_a = tmp_path / "a.txt"
    src_b = tmp_path / "b.txt"
    src_a.write_text("same-bytes", encoding="utf-8")
    src_b.write_text("same-bytes", encoding="utf-8")

    settings = AppSettings(filepath=str(tmp_path / f"settings_{dup_mode}.json"))
    settings._settings_model.AI_CONSENT_GRANTED = True
    settings._settings_model.DUPLICATE_ACTION = dup_mode
    app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path), skip_wizard=True)
    session = AppSession(settings, base_dir=str(tmp_path))
    app.app_session = session

    ui_thread_id = threading.get_ident()
    dup_threads: list[int] = []
    col_threads: list[int] = []
    real_get_dup = VerificationEngine.get_duplicate_groups
    real_get_col = VerificationEngine.get_collision_groups

    def _track_dup(*args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        dup_threads.append(threading.get_ident())
        return real_get_dup(*args, **kwargs)

    def _track_col(*args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        col_threads.append(threading.get_ident())
        return real_get_col(*args, **kwargs)

    try:
        async with app.run_test(size=(120, 36)) as pilot:
            app.plan = {
                "Docs": {
                    "a.txt": {
                        "__type__": "file",
                        "filepath": str(src_a),
                        "source_path": str(src_a),
                        "target_filename": "a.txt",
                        "is_checked": True,
                    },
                    "b.txt": {
                        "__type__": "file",
                        "filepath": str(src_b),
                        "source_path": str(src_b),
                        "target_filename": "b.txt",
                        "is_checked": True,
                    },
                }
            }
            app.rebuild_tree(run_validation=False)
            await pilot.pause(0.05)

            with (
                mock.patch.object(
                    VerificationEngine, "get_duplicate_groups", side_effect=_track_dup
                ),
                mock.patch.object(
                    VerificationEngine, "get_collision_groups", side_effect=_track_col
                ),
                mock.patch.object(app, "run_execute_worker") as mock_exec,
            ):
                app.action_execute_sort()
                await app.workers.wait_for_complete()
                await pilot.pause(0.05)

                assert dup_threads and all(tid != ui_thread_id for tid in dup_threads)
                assert col_threads and all(tid != ui_thread_id for tid in col_threads)
                assert mock_exec.call_count == 1
    finally:
        session.close()


@pytest.mark.anyio
async def test_dropzone_trigger_triage_chains_async_staging_without_sync_call(
    tmp_path: Path,
) -> None:
    """trigger_drop_triage enqueues pasted folders onto _stage_paths_worker without _stage_items_sync."""
    drop_dir = tmp_path / "dropped_folder"
    drop_dir.mkdir()
    f1 = drop_dir / "invoice.pdf"
    f1.write_text("hello", encoding="utf-8")

    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    settings._settings_model.AI_CONSENT_GRANTED = True
    app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path), skip_wizard=True)
    drop_modal = DropZoneModal(settings=settings, base_dir=str(tmp_path))

    async with app.run_test(size=(120, 36)) as pilot:
        await app.push_screen(drop_modal)
        await pilot.pause(0.05)

        drop_modal.query_one("#input-drop-paths", Input).value = str(drop_dir)
        with (
            mock.patch.object(
                drop_modal,
                "_stage_items_sync",
                side_effect=AssertionError("_stage_items_sync must not be called"),
            ),
            mock.patch.object(drop_modal, "run_drop_worker") as mock_run_drop,
        ):
            drop_modal.trigger_drop_triage()
            await app.workers.wait_for_complete()
            await pilot.pause(0.05)

            assert mock_run_drop.call_count == 1
            called_paths = mock_run_drop.call_args.args[0]
            assert str(f1) in called_paths


@pytest.mark.anyio
async def test_dropzone_confirm_runs_duplicates_and_refresh_off_ui_thread(
    tmp_path: Path,
) -> None:
    """_confirm_pending_drop never calls get_duplicate_groups or refresh_verification on the UI thread."""
    p1 = tmp_path / "spec.pdf"
    p2 = tmp_path / "spec_copy.pdf"
    p1.write_bytes(b"duplicate-pdf-bytes")
    p2.write_bytes(b"duplicate-pdf-bytes")

    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    settings._settings_model.AI_CONSENT_GRANTED = True
    settings._settings_model.DUPLICATE_ACTION = "review"
    app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path), skip_wizard=True)
    drop_modal = DropZoneModal(settings=settings, base_dir=str(tmp_path))

    ui_thread_id = threading.get_ident()
    dup_threads: list[int] = []
    refresh_threads: list[int] = []
    real_get_dup = VerificationEngine.get_duplicate_groups

    def _track_dup(*args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        dup_threads.append(threading.get_ident())
        return real_get_dup(*args, **kwargs)

    plan = {
        "Docs": {
            "spec.pdf": {
                "__type__": "file",
                "node_type": "file",
                "filepath": str(p1),
                "source_path": str(p1),
                "relative_source": str(p1),
                "target_filename": "spec.pdf",
                "is_checked": True,
            },
            "spec_copy.pdf": {
                "__type__": "file",
                "node_type": "file",
                "filepath": str(p2),
                "source_path": str(p2),
                "relative_source": str(p2),
                "target_filename": "spec_copy.pdf",
                "is_checked": True,
            },
        }
    }

    fake_batch_plan = types.SimpleNamespace(
        resolved_dest=None,
        unified_plan=None,
        groups=[types.SimpleNamespace(source_root=str(tmp_path), plan=plan)],
        warnings=[],
        plan_lines=[],
        items=[],
        conflict_policy="rename",
    )

    class _TrackingCoordinator:
        def refresh_verification(self, bp: Any) -> Any:
            refresh_threads.append(threading.get_ident())
            return bp

        def close_batch(self, bp: Any) -> None:
            return None

    async with app.run_test(size=(120, 36)) as pilot:
        await app.push_screen(drop_modal)
        await pilot.pause(0.05)

        drop_modal._pending_batch_plan = fake_batch_plan
        drop_modal._coordinator = _TrackingCoordinator()
        drop_modal._pending_drop = [
            {
                "session": types.SimpleNamespace(
                    base_dir=str(tmp_path), close=lambda: None
                ),
                "plan": plan,
            }
        ]
        drop_modal._drop_duplicates_reviewed = False

        with mock.patch.object(
            VerificationEngine, "get_duplicate_groups", side_effect=_track_dup
        ):
            drop_modal._confirm_pending_drop()
            await app.workers.wait_for_complete()
            await pilot.pause(0.05)

            assert isinstance(app.screen, DuplicateReviewModal)
            assert dup_threads and all(tid != ui_thread_id for tid in dup_threads)
            dup_count_before_confirm = len(dup_threads)

            rev_modal = app.screen
            rev_modal.action_confirm()
            await app.workers.wait_for_complete()
            await pilot.pause(0.05)

            # Confirming duplicate review must reuse cached groups (zero extra get_duplicate_groups calls)
            assert len(dup_threads) == dup_count_before_confirm
            # Post-review refresh_verification must run off the UI thread
            assert refresh_threads and all(
                tid != ui_thread_id for tid in refresh_threads
            )
            assert isinstance(app.screen, DropPlanConfirmModal)


@pytest.mark.anyio
async def test_drop_plan_confirm_modal_caches_disk_folders_zero_scandir_on_toggles(
    tmp_path: Path,
) -> None:
    """DropPlanConfirmModal scans disk folders once on mount and runs zero os.scandir on toggles."""
    (tmp_path / "ExistingFolder").mkdir()
    (tmp_path / "ExistingFolder" / "SubFolder").mkdir()
    src_a = tmp_path / "alpha.txt"
    src_b = tmp_path / "beta.txt"
    src_a.write_text("a", encoding="utf-8")
    src_b.write_text("b", encoding="utf-8")

    item_a = DropBatchPlanItem(
        item_id="item_1",
        queue_priority=0,
        source_path=str(src_a),
        source_root=str(tmp_path),
        dest_base_dir=str(tmp_path),
        target_folder="Docs",
        target_filename="alpha.txt",
        dest_path=str(tmp_path / "Docs" / "alpha.txt"),
        node_ref={"__type__": "file", "filepath": str(src_a)},
        conflict_policy="rename",
    )
    item_b = DropBatchPlanItem(
        item_id="item_2",
        queue_priority=1,
        source_path=str(src_b),
        source_root=str(tmp_path),
        dest_base_dir=str(tmp_path),
        target_folder="Reports",
        target_filename="beta.txt",
        dest_path=str(tmp_path / "Reports" / "beta.txt"),
        node_ref={"__type__": "file", "filepath": str(src_b)},
        conflict_policy="rename",
    )
    group_plan = {
        "Docs": {
            "alpha.txt": {
                "__type__": "file",
                "filepath": str(src_a),
                "source_path": str(src_a),
                "target_filename": "alpha.txt",
            }
        },
        "Reports": {
            "beta.txt": {
                "__type__": "file",
                "filepath": str(src_b),
                "source_path": str(src_b),
                "target_filename": "beta.txt",
            }
        },
    }
    batch_plan = DropBatchPlan(
        validated_paths=[str(src_a), str(src_b)],
        issues=[],
        resolved_dest=str(tmp_path),
        groups=[
            DropBatchGroupPlan(
                source_root=str(tmp_path),
                rel_files=["alpha.txt", "beta.txt"],
                target_paths=[str(src_a), str(src_b)],
                session=types.SimpleNamespace(
                    base_dir=str(tmp_path), close=lambda: None
                ),
                pipeline=cast(Any, types.SimpleNamespace()),
                plan=group_plan,
            )
        ],
        items=[item_a, item_b],
        conflict_policy="rename",
    )
    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    settings._settings_model.AI_CONSENT_GRANTED = True
    coordinator = DropBatchCoordinator(settings)

    app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path), skip_wizard=True)
    modal = DropPlanConfirmModal(
        "Move 2 file(s)?",
        ["alpha.txt", "beta.txt"],
        batch_plan=batch_plan,
        coordinator=coordinator,
    )

    async with app.run_test(size=(120, 36)) as pilot:
        await app.push_screen(modal)
        await app.workers.wait_for_complete()
        await pilot.pause(0.05)

        # Async mount scan should have populated disk folders in cache
        assert "ExistingFolder" in modal._cached_disk_folders
        assert "ExistingFolder/SubFolder" in modal._cached_disk_folders

        # Now patch os.scandir and exercise keyboard toggles + policy changes
        with mock.patch(
            "app.ui.modals.drop_zone.os.scandir",
            side_effect=AssertionError("os.scandir must not be called during toggles"),
        ):
            modal.action_toggle_row_selection()
            await pilot.pause(0.02)
            modal.action_select_all_rows()
            await pilot.pause(0.02)
            modal.action_clear_row_selection()
            await pilot.pause(0.02)
            modal.action_toggle_exclude()
            await pilot.pause(0.02)
            modal.action_toggle_exclude()
            await pilot.pause(0.02)

            modal.action_cycle_conflict_policy()
            await pilot.pause(0.02)
            modal.query_one("#btn-policy-skip", Button).press()
            await pilot.pause(0.02)

            # Folder picker still contains both cached disk folders and in-memory target folders
            opts = modal._discover_destination_folder_options()
            opt_values = {val for _lbl, val in opts}
            assert "ExistingFolder" in opt_values
            assert "ExistingFolder/SubFolder" in opt_values
            assert "Docs" in opt_values
            assert "Reports" in opt_values

            modal.query_one("#btn-cancel-drop-plan", Button).press()
            await pilot.pause(0.02)
