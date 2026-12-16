"""Automated test suite for integrated destination override and inline collision detection."""

import asyncio
import os
import time

from textual.widgets import Input, Label, Select

from smart_autosorter.config import AppSettings
from smart_autosorter.core.path_utils import (
    _is_absolute_path,
    _sanitize_folder_key_with_base,
    _sanitize_plan_with_base,
)
from smart_autosorter.core.verifier import VerificationEngine
from smart_autosorter.ui.modals.edit import ReassignModal, RenameModal, RenameResult
from smart_autosorter.ui.tui import AutoSorterTUI


def test_rename_result_properties():
    """Verify RenameResult preserves string semantics and stores destination override."""
    res = RenameResult("new_file.txt", destination_override="/Volumes/Backup")
    assert isinstance(res, str)
    assert res == "new_file.txt"
    assert res.name == "new_file.txt"
    assert res.destination_override == "/Volumes/Backup"
    assert res.to_tuple() == ("new_file.txt", "/Volumes/Backup")


def test_is_absolute_path_detection():
    """Verify _is_absolute_path recognizes POSIX roots, Windows drives, and UNC shares."""
    assert _is_absolute_path("/var/log") is True
    assert _is_absolute_path("/Volumes/External/Backup") is True
    assert _is_absolute_path("C:\\Users\\Sortify") is True
    assert _is_absolute_path("D:/Drive/Archive") is True
    assert _is_absolute_path(r"\\server\share\folder") is True

    assert _is_absolute_path("relative/folder") is False
    assert _is_absolute_path("Subfolder") is False
    assert _is_absolute_path("") is False
    assert _is_absolute_path(None) is False


def test_sanitize_folder_key_preserves_absolute_paths():
    """Verify _sanitize_folder_key_with_base accepts and preserves validated absolute paths."""
    posix_path = "/Volumes/External/Backup_2026"
    safe_posix, transformed = _sanitize_folder_key_with_base(posix_path)
    assert safe_posix == posix_path
    assert transformed is False

    win_path = r"D:\External\Backup_2026"
    safe_win, transformed_win = _sanitize_folder_key_with_base(win_path)
    assert safe_win == win_path
    assert transformed_win is False

    # Traversal segments in absolute path must be stripped
    traversal_path = "/Volumes/Backup/../etc/passwd"
    safe_traversal, trans_trav = _sanitize_folder_key_with_base(traversal_path)
    assert trans_trav is True
    assert ".." not in safe_traversal
    assert safe_traversal == "/Volumes/Backup/etc/passwd"


def test_sanitize_plan_preserves_absolute_destination_keys():
    """Verify _sanitize_plan_with_base preserves absolute destination directories without flattening."""
    raw_plan = {
        "/Volumes/Backup/Finance": {
            "invoice.pdf": {
                "__type__": "file",
                "target_filename": "invoice.pdf",
                "relative_source": "invoice.pdf",
            }
        },
        r"D:\Archive\Reports": {
            "report.docx": {
                "__type__": "file",
                "target_filename": "report.docx",
                "relative_source": "report.docx",
            }
        },
    }
    sanitized, warnings = _sanitize_plan_with_base(raw_plan)
    assert "/Volumes/Backup/Finance" in sanitized
    assert r"D:\Archive\Reports" in sanitized
    assert "invoice.pdf" in sanitized["/Volumes/Backup/Finance"]
    assert "report.docx" in sanitized[r"D:\Archive\Reports"]


def test_verifier_get_moves_handles_absolute_destination_paths(tmp_path):
    """Verify VerificationEngine.get_moves handles absolute destination directories correctly."""
    base_dir = str(tmp_path)
    plan = {
        "/Volumes/ExternalDrive/Backup": {
            "data.csv": {
                "__type__": "file",
                "target_filename": "data.csv",
                "relative_source": "data.csv",
            }
        },
        "LocalCategory": {
            "remote.pdf": {
                "__type__": "file",
                "target_filename": "remote.pdf",
                "relative_source": "remote.pdf",
                "destination_override": "/mnt/external/remote.pdf",
            }
        },
    }
    moves = VerificationEngine.get_moves(base_dir, plan)
    moves_map = {key: dst for key, src, dst in moves}

    assert moves_map["data.csv"] == os.path.normpath(
        "/Volumes/ExternalDrive/Backup/data.csv"
    )
    assert moves_map["remote.pdf"] == os.path.normpath(
        "/mnt/external/remote.pdf/remote.pdf"
    )


def test_rename_modal_collision_detection_and_latency():
    """Verify RenameModal flags live collisions across staging plan within 50ms."""
    plan = {
        "Documents": {
            "existing.txt": {
                "__type__": "file",
                "filepath": "/workspace/existing.txt",
                "target_filename": "existing.txt",
            }
        }
    }
    modal = RenameModal(
        title="Rename File: doc.txt",
        current_name="doc",
        extension=".txt",
        category="Documents",
        plan=plan,
        base_dir="/workspace",
        source_path="/workspace/doc.txt",
    )

    # Initial state: no collision
    t0 = time.perf_counter()
    blocked, msg = modal._check_collision_and_update_ui()
    dt_ms = (time.perf_counter() - t0) * 1000
    assert dt_ms < 50, f"Collision check took {dt_ms:.2f}ms (>50ms requirement)"
    assert blocked is False
    assert msg is None

    # Collision when changing name to existing.txt
    modal.query_one = lambda selector, *args: (
        type("Inp", (), {"value": "existing"})()
        if selector == "#input-name"
        else type("Inp", (), {"value": ""})()
    )
    t0 = time.perf_counter()
    blocked, msg = modal._check_collision_and_update_ui()
    dt_ms = (time.perf_counter() - t0) * 1000
    assert dt_ms < 50
    assert blocked is False
    assert msg is not None
    assert "Collision detected" in msg
    assert "existing.txt" in msg

    # Security error on directory traversal
    modal.query_one = lambda selector, *args: (
        type("Inp", (), {"value": "../malicious"})()
        if selector == "#input-name"
        else type("Inp", (), {"value": ""})()
    )
    blocked, msg = modal._check_collision_and_update_ui()
    assert blocked is True
    assert "Directory traversal" in msg


def test_reassign_modal_collision_detection_and_latency():
    """Verify ReassignModal flags duplicate filenames in candidate target folder within 50ms."""
    plan = {
        "Archive": {
            "file1.pdf": {
                "__type__": "file",
                "filepath": "/workspace/Archive/file1.pdf",
                "target_filename": "file1.pdf",
            }
        }
    }
    target_files = [
        {
            "key": "file1.pdf",
            "target_filename": "file1.pdf",
            "filepath": "/workspace/Inbox/file1.pdf",
        }
    ]
    modal = ReassignModal(
        existing_folders=["Archive", "Drafts"],
        count=1,
        plan=plan,
        base_dir="/workspace",
        target_files=target_files,
    )

    modal.query_one = lambda selector, *args: (
        type("Inp", (), {"value": "Archive"})()
        if selector == "#input-target-folder"
        else type("Sel", (), {"value": Select.NULL})()
    )

    t0 = time.perf_counter()
    blocked, msg = modal._check_collision_and_update_ui()
    dt_ms = (time.perf_counter() - t0) * 1000
    assert dt_ms < 50, f"Collision check took {dt_ms:.2f}ms (>50ms requirement)"
    assert blocked is False
    assert msg is not None
    assert "Collision detected" in msg
    assert "file1.pdf" in msg


def test_reassign_files_disambiguates_duplicate_names(tmp_path):
    """Verify reassigning files to a folder with identical filenames creates disambiguated keys."""
    temp_workspace = str(tmp_path)

    async def _test():
        settings = AppSettings()
        settings._settings_model.AI_CONSENT_GRANTED = True
        app = AutoSorterTUI(settings=settings, base_dir=temp_workspace)

        async with app.run_test() as pilot:
            file_a_path = os.path.join(temp_workspace, "Inbox", "data.csv")
            file_b_path = os.path.join(temp_workspace, "Archive", "data.csv")
            app.plan = {
                "Inbox": {
                    "data.csv": {
                        "__type__": "file",
                        "filepath": file_a_path,
                        "target_filename": "data.csv",
                        "folder": "Inbox",
                        "is_checked": True,
                    }
                },
                "Archive": {
                    "data.csv": {
                        "__type__": "file",
                        "filepath": file_b_path,
                        "target_filename": "data.csv",
                        "folder": "Archive",
                        "is_checked": False,
                    }
                },
            }
            app.rebuild_tree()

            # Select file in Inbox
            tree = app.query_one("#plan-tree")
            # Navigate to child node of Inbox
            inbox_node = [n for n in tree.root.children if "Inbox" in str(n.label)][0]
            inbox_file_node = inbox_node.children[0]
            app.active_tree_node = inbox_file_node

            app.action_reassign_selected()
            await pilot.pause(0.1)

            modal = app.screen
            assert isinstance(modal, ReassignModal)

            # Reassign to Archive
            inp = modal.query_one("#input-target-folder", Input)
            inp.value = "Archive"
            await pilot.pause(0.1)

            # Verify collision warning was displayed inline
            warn_lbl = modal.query_one("#warning-collision", Label)
            assert "Collision detected" in str(warn_lbl.render())

            await pilot.press("enter")
            await pilot.pause(0.1)

            # Both files must exist in Archive without clobbering!
            archive_files = app.plan["Archive"]
            assert len(archive_files) == 2
            assert "data.csv" in archive_files
            assert "data_1.csv" in archive_files
            assert archive_files["data_1.csv"]["target_filename"] == "data_1.csv"
            assert "data.csv" not in app.plan.get("Inbox", {})

    asyncio.run(_test())


def test_rename_folder_merges_recursively_without_clobbering(tmp_path):
    """Verify renaming a folder to an existing folder merges dictionary entries in self.plan."""
    temp_workspace = str(tmp_path)

    async def _test():
        settings = AppSettings()
        settings._settings_model.AI_CONSENT_GRANTED = True
        app = AutoSorterTUI(settings=settings, base_dir=temp_workspace)

        async with app.run_test() as pilot:
            file1_path = os.path.join(temp_workspace, "FolderA", "doc.txt")
            file2_path = os.path.join(temp_workspace, "FolderB", "doc.txt")
            file3_path = os.path.join(temp_workspace, "FolderB", "notes.pdf")

            app.plan = {
                "FolderA": {
                    "doc.txt": {
                        "__type__": "file",
                        "filepath": file1_path,
                        "target_filename": "doc.txt",
                        "folder": "FolderA",
                    }
                },
                "FolderB": {
                    "doc.txt": {
                        "__type__": "file",
                        "filepath": file2_path,
                        "target_filename": "doc.txt",
                        "folder": "FolderB",
                    },
                    "notes.pdf": {
                        "__type__": "file",
                        "filepath": file3_path,
                        "target_filename": "notes.pdf",
                        "folder": "FolderB",
                    },
                },
            }
            app.rebuild_tree()

            tree = app.query_one("#plan-tree")
            folder_a_node = [
                n for n in tree.root.children if "FolderA" in str(n.label)
            ][0]
            app.active_tree_node = folder_a_node

            app.action_rename_node()
            await pilot.pause(0.1)

            modal = app.screen
            assert isinstance(modal, RenameModal)

            # Rename FolderA -> FolderB
            inp = modal.query_one("#input-name", Input)
            inp.value = "FolderB"
            await pilot.pause(0.1)

            # Check collision warning
            warn_lbl = modal.query_one("#warning-collision", Label)
            assert "Folder 'FolderB' already exists" in str(warn_lbl.render())

            await pilot.press("enter")
            await pilot.pause(0.1)

            # FolderA is merged into FolderB
            assert "FolderA" not in app.plan
            folder_b_contents = app.plan["FolderB"]
            # Total 3 files: original doc.txt, disambiguated doc_1.txt, and notes.pdf
            assert len(folder_b_contents) == 3
            assert "doc.txt" in folder_b_contents
            assert "doc_1.txt" in folder_b_contents
            assert "notes.pdf" in folder_b_contents

    asyncio.run(_test())


def test_rename_file_with_destination_override_external_path(tmp_path):
    """Verify external destination overrides are blocked inline while in-workspace absolute paths normalize."""
    temp_workspace = str(tmp_path)

    async def _test():
        settings = AppSettings()
        settings._settings_model.AI_CONSENT_GRANTED = True
        app = AutoSorterTUI(settings=settings, base_dir=temp_workspace)

        async with app.run_test() as pilot:
            file_path = os.path.join(temp_workspace, "Inbox", "scan.pdf")
            app.plan = {
                "Inbox": {
                    "scan.pdf": {
                        "__type__": "file",
                        "filepath": file_path,
                        "target_filename": "scan.pdf",
                        "folder": "Inbox",
                    }
                }
            }
            app.rebuild_tree()

            tree = app.query_one("#plan-tree")
            inbox_node = [n for n in tree.root.children if "Inbox" in str(n.label)][0]
            scan_file_node = inbox_node.children[0]
            app.active_tree_node = scan_file_node

            app.action_rename_node()
            await pilot.pause(0.1)

            modal = app.screen
            assert isinstance(modal, RenameModal)

            # 1. External destination path is blocked inline and keeps modal open
            name_inp = modal.query_one("#input-name", Input)
            name_inp.value = "document_final"
            dest_inp = modal.query_one("#input-destination", Input)
            dest_inp.value = "/Volumes/Backup/External"
            await pilot.pause(0.1)

            warn_lbl = modal.query_one("#warning-collision", Label)
            assert warn_lbl.has_class("modal-error")
            assert "Ctrl+B" in str(warn_lbl.render())

            await pilot.press("enter")
            await pilot.pause(0.1)
            assert app.screen is modal
            assert "scan.pdf" in app.plan.get("Inbox", {})

            # 2. Absolute path inside active workspace normalizes to relative subfolder
            in_ws_dest = os.path.join(temp_workspace, "Backup", "Archive")
            dest_inp.value = in_ws_dest
            await pilot.pause(0.1)

            await pilot.press("enter")
            await pilot.pause(0.1)

            assert "scan.pdf" not in app.plan.get("Inbox", {})
            staged = app.plan["Backup"]["Archive"]["document_final.pdf"]
            assert staged["target_filename"] == "document_final.pdf"
            assert staged["folder"] == "Backup/Archive"

    asyncio.run(_test())


def test_reassign_modal_blank_select_null_resolves_empty(monkeypatch):
    """Verify ReassignModal treats Select.NULL as blank instead of literal 'Select.NULL'."""
    modal = ReassignModal(
        existing_folders=["Archive", "Drafts"],
        count=1,
        plan={},
        base_dir="/workspace",
        target_files=[
            {
                "key": "file1.pdf",
                "target_filename": "file1.pdf",
                "filepath": "/workspace/Inbox/file1.pdf",
            }
        ],
    )

    monkeypatch.setattr(
        modal,
        "query_one",
        lambda selector, *args: (
            type("Inp", (), {"value": ""})()
            if selector == "#input-target-folder"
            else type("Sel", (), {"value": Select.NULL})()
        ),
    )

    assert modal._resolve_current_target_value() == ""
    assert modal._check_collision_and_update_ui() == (False, None)

    # Non-null folder selection still resolves when manual input is empty
    monkeypatch.setattr(
        modal,
        "query_one",
        lambda selector, *args: (
            type("Inp", (), {"value": ""})()
            if selector == "#input-target-folder"
            else type("Sel", (), {"value": "Archive"})()
        ),
    )
    assert modal._resolve_current_target_value() == "Archive"


def test_settings_is_select_blank_semantics():
    """Verify settings._is_select_blank matches only None and Select.NULL, not False or 0."""
    from smart_autosorter.ui.modals.settings import _is_select_blank

    assert _is_select_blank(Select.NULL) is True
    assert _is_select_blank(None) is True
    assert _is_select_blank(False) is False
    assert _is_select_blank(0) is False
    assert _is_select_blank("stage") is False


def _build_batch_entries(
    tmp_path, count: int, *, folder: str = "Invoices", create_on_disk: bool = True
) -> tuple[list[dict[str, object]], dict[str, dict[str, object]]]:
    """Create batch file entries and matching plan folder dictionary for RenameModal tests."""
    folder_dir = tmp_path / folder
    if create_on_disk:
        folder_dir.mkdir(parents=True, exist_ok=True)
    files: list[dict[str, object]] = []
    folder_plan: dict[str, dict[str, object]] = {}
    for idx in range(1, count + 1):
        fname = f"doc_{idx:03d}.pdf"
        fp = folder_dir / fname
        if create_on_disk:
            fp.write_text(f"payload {idx}", encoding="utf-8")
        info: dict[str, object] = {
            "__type__": "file",
            "key": fname,
            "source_path": str(fp),
            "filepath": str(fp),
            "target_filename": fname,
            "folder": folder,
            "file_date": "2026-03-15",
        }
        files.append(info)
        folder_plan[fname] = info
    return files, folder_plan


def test_rename_modal_single_pass_metadata_extraction_and_cache_invalidation(
    tmp_path, monkeypatch
):
    """Verify batch metadata is extracted once per modal session and invalidated if self.files changes."""
    from textual.widgets import OptionList

    files, folder_plan = _build_batch_entries(tmp_path, 12)
    plan = {"Invoices": folder_plan}
    extract_calls = 0
    orig_extract = RenameModal._extract_file_metadata

    def _counting_extract(self, f, seq):
        nonlocal extract_calls
        extract_calls += 1
        return orig_extract(self, f, seq)

    monkeypatch.setattr(RenameModal, "_extract_file_metadata", _counting_extract)

    async def _run():
        settings = AppSettings()
        settings._settings_model.AI_CONSENT_GRANTED = True
        app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path), skip_wizard=True)
        app.plan = plan
        async with app.run_test(size=(100, 34)) as pilot:
            modal = RenameModal(
                title="Batch Rename 12 Files",
                current_name="Batch_{seq}",
                files=files,
                category="Invoices",
                plan=plan,
                base_dir=str(tmp_path),
                seq=1,
            )
            dismissed: list[object] = []
            app.push_screen(modal, callback=dismissed.append)
            await pilot.pause()

            assert extract_calls == 12
            preview_list = modal.query_one("#batch-preview-list", OptionList)
            assert preview_list.option_count == 12

            name_inp = modal.query_one("#input-name", Input)
            dest_inp = modal.query_one("#input-destination", Input)
            for pat in ("Invoice_{seq}", "Report_{seq}", "Final_{seq}"):
                name_inp.value = pat
                await pilot.pause()
            dest_inp.value = "Archive/2026"
            await pilot.pause()

            # Zero additional metadata extractions across keystrokes and destination edits
            assert extract_calls == 12

            modal.action_confirm()
            await pilot.pause()
            assert extract_calls == 12
            assert len(dismissed) == 1
            res = dismissed[0]
            assert isinstance(res, RenameResult)
            assert res.batch_items is not None
            assert len(res.batch_items) == 12
            assert res.batch_items[0]["new_name"] == "Final_01.pdf"

    asyncio.run(_run())

    # Standalone cache invalidation when self.files length or identity changes
    extract_calls = 0
    standalone = RenameModal(
        title="Standalone",
        current_name="Item_{seq}",
        files=files[:3],
        category="Invoices",
        plan=plan,
        base_dir=str(tmp_path),
    )
    assert len(standalone.get_batch_previews("Item_{seq}")) == 3
    assert extract_calls == 3
    assert len(standalone.get_batch_preview_entries("Item_{seq}")) == 3
    assert extract_calls == 3

    assert standalone.files is not None
    standalone.files.append(files[3])
    assert len(standalone.get_batch_previews("Item_{seq}")) == 4
    assert extract_calls == 7


def test_rename_modal_batch_preview_collision_parity_and_same_file_detection(
    tmp_path, monkeypatch
):
    """Verify duplicate/plan/disk parity, same-file fast-path + symlink samefile, and confirm disk refresh."""
    from textual.widgets import OptionList

    files, folder_plan = _build_batch_entries(tmp_path, 3, folder="Invoices")
    # Add a non-batch plan sibling
    folder_plan["sibling.pdf"] = {
        "__type__": "file",
        "key": "sibling.pdf",
        "filepath": str(tmp_path / "Invoices" / "sibling.pdf"),
        "target_filename": "sibling.pdf",
        "folder": "Invoices",
    }
    # Add an existing non-plan file on disk
    disk_blocker = tmp_path / "Invoices" / "on_disk_01.pdf"
    disk_blocker.write_text("existing", encoding="utf-8")

    plan = {"Invoices": folder_plan}

    # 1. Same normalized path skips os.path.samefile and reports no disk collision
    samefile_calls = 0
    real_samefile = os.path.samefile

    def _spy_samefile(p1, p2):
        nonlocal samefile_calls
        samefile_calls += 1
        return real_samefile(p1, p2)

    monkeypatch.setattr(os.path, "samefile", _spy_samefile)

    modal = RenameModal(
        title="Batch Same-File",
        current_name="{original}",
        files=files,
        category="Invoices",
        plan=plan,
        base_dir=str(tmp_path),
        seq=1,
    )
    entries = modal.get_batch_preview_entries("{original}")
    assert all(not e["has_collision"] for e in entries)
    assert samefile_calls == 0

    # 2. Hardlink/symlink at a different normalized path invokes os.path.samefile and avoids false collision
    alt_dir = tmp_path / "AliasFolder"
    alt_dir.mkdir()
    src_file = tmp_path / "Invoices" / "doc_001.pdf"
    alias_path = alt_dir / "doc_001.pdf"
    os.link(src_file, alias_path)
    entries_alias = modal.get_batch_preview_entries(
        "{original}", dest_override="AliasFolder"
    )
    assert entries_alias[0]["has_collision"] is False
    assert samefile_calls >= 1

    # 3. Missing directory caches empty snapshot without error
    entries_missing = modal.get_batch_preview_entries(
        "clean_{seq}", dest_override="DoesNotExist"
    )
    assert all(not e["has_collision"] for e in entries_missing)

    # 4. Parity across duplicate, plan, disk, and confirm-time disk cache invalidation
    async def _run():
        settings = AppSettings()
        settings._settings_model.AI_CONSENT_GRANTED = True
        app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path), skip_wizard=True)
        app.plan = plan
        async with app.run_test(size=(100, 34)) as pilot:
            ui_modal = RenameModal(
                title="Batch Parity",
                current_name="unique_{seq}",
                files=files,
                category="Invoices",
                plan=plan,
                base_dir=str(tmp_path),
                seq=1,
            )
            app.push_screen(ui_modal)
            await pilot.pause()

            name_inp = ui_modal.query_one("#input-name", Input)
            warn_lbl = ui_modal.query_one("#warning-collision", Label)
            preview_list = ui_modal.query_one("#batch-preview-list", OptionList)
            assert str(warn_lbl.render()) == ""

            # Intra-batch duplicate
            name_inp.value = "same_target"
            await pilot.pause()
            assert "Multiple files resolve to duplicate name" in str(warn_lbl.render())
            assert all(
                "[COLLISION]" in str(preview_list.get_option_at_index(i).prompt)
                for i in range(preview_list.option_count)
            )

            # Plan sibling collision (doc_001 -> sibling.pdf via constant name + unique? Use seq with sibling_01)
            folder_plan["plan_01.pdf"] = {
                "__type__": "file",
                "key": "plan_01.pdf",
                "filepath": str(tmp_path / "Invoices" / "plan_01.pdf"),
                "target_filename": "plan_01.pdf",
                "folder": "Invoices",
            }
            ui_modal._plan_sibling_cache.clear()
            name_inp.value = "plan_{seq}"
            await pilot.pause()
            assert "already exists in 'Invoices'" in str(warn_lbl.render())
            assert "[COLLISION]" in str(preview_list.get_option_at_index(0).prompt)
            assert "[COLLISION]" not in str(preview_list.get_option_at_index(1).prompt)

            # Disk collision
            name_inp.value = "on_disk_{seq}"
            await pilot.pause()
            assert "exists on disk at destination" in str(warn_lbl.render())
            assert "[COLLISION]" in str(preview_list.get_option_at_index(0).prompt)

            # Newly created disk file detected after action_confirm clears disk snapshot cache
            name_inp.value = "fresh_{seq}"
            await pilot.pause()
            assert str(warn_lbl.render()) == ""
            (tmp_path / "Invoices" / "fresh_01.pdf").write_text(
                "created later", encoding="utf-8"
            )
            # Cached snapshot still does not see fresh_01.pdf until cache is cleared
            assert not ui_modal.get_batch_preview_entries("fresh_{seq}")[0][
                "has_collision"
            ]
            # Confirm clears _disk_dir_cache and re-checks synchronously
            ui_modal._disk_dir_cache.clear()
            blocked, msg = ui_modal._check_collision_and_update_ui()
            assert blocked is False
            assert msg is not None and "exists on disk at destination" in msg

            ui_modal.dismiss(None)
            await pilot.pause()

    asyncio.run(_run())


def test_rename_modal_large_batch_debounce_and_confirm_flush(tmp_path, monkeypatch):
    """Verify batches > 50 files debounce keystrokes and flush validation synchronously on confirm."""
    import smart_autosorter.ui.modals.edit as edit_modals

    assert edit_modals._BATCH_PREVIEW_DEBOUNCE_SECONDS > 0
    # Use a wide debounce window so CPU load under parallel xdist + coverage
    # cannot fire the real Textual timer before action_confirm() cancels it.
    monkeypatch.setattr(edit_modals, "_BATCH_PREVIEW_DEBOUNCE_SECONDS", 5.0)

    files, folder_plan = _build_batch_entries(
        tmp_path, 60, folder="Bulk", create_on_disk=False
    )
    plan = {"Bulk": folder_plan}

    async def _run():
        settings = AppSettings()
        settings._settings_model.AI_CONSENT_GRANTED = True
        app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path), skip_wizard=True)
        app.plan = plan
        async with app.run_test(size=(100, 34)) as pilot:
            modal = RenameModal(
                title="Bulk Rename 60 Files",
                current_name="Item_{seq}",
                files=files,
                category="Bulk",
                plan=plan,
                base_dir=str(tmp_path),
                seq=1,
            )
            dismissed: list[object] = []
            app.push_screen(modal, callback=dismissed.append)
            await pilot.pause()

            name_inp = modal.query_one("#input-name", Input)
            warn_lbl = modal.query_one("#warning-collision", Label)

            # Typing an invalid locked-extension change schedules debounce timer (> 50 files)
            name_inp.value = "Changed_{seq}.txt"
            await pilot.pause()
            assert modal._batch_refresh_timer is not None
            assert not warn_lbl.has_class("modal-error")

            # Confirming before the debounce timer fires cancels timer and synchronously blocks
            modal.action_confirm()
            await pilot.pause()
            assert modal._batch_refresh_timer is None
            assert app.screen is modal
            assert not dismissed
            assert warn_lbl.has_class("modal-error")
            assert "locked" in str(warn_lbl.render()).lower()

            # Typing a valid pattern and confirming immediately cancels timer and succeeds
            name_inp.value = "Valid_{seq}"
            await pilot.pause()
            assert modal._batch_refresh_timer is not None

            modal.action_confirm()
            await pilot.pause()
            assert modal._batch_refresh_timer is None
            assert len(dismissed) == 1
            res = dismissed[0]
            assert isinstance(res, RenameResult)
            assert res.batch_items is not None
            assert len(res.batch_items) == 60
            assert res.batch_items[0]["new_name"] == "Valid_01.pdf"
            assert res.batch_items[59]["new_name"] == "Valid_60.pdf"

    asyncio.run(_run())


def test_rename_modal_500_files_500_siblings_keystroke_latency_under_50ms(
    tmp_path, monkeypatch
):
    """Verify RenameModal keystrokes and unified refresh stay under 50ms with 500 files and 500 siblings."""
    files, folder_plan = _build_batch_entries(
        tmp_path, 500, folder="ScaleFolder", create_on_disk=False
    )
    scale_dir = tmp_path / "ScaleFolder"
    scale_dir.mkdir(parents=True, exist_ok=True)
    # Create a few real files on disk and 500 non-batch siblings in the plan
    for idx in range(1, 501):
        sib_name = f"sibling_{idx:03d}.pdf"
        folder_plan[sib_name] = {
            "__type__": "file",
            "key": sib_name,
            "filepath": str(scale_dir / sib_name),
            "target_filename": sib_name,
            "folder": "ScaleFolder",
        }
    plan = {"ScaleFolder": folder_plan}

    extract_calls = 0
    orig_extract = RenameModal._extract_file_metadata

    def _counting_extract(self, f, seq):
        nonlocal extract_calls
        extract_calls += 1
        return orig_extract(self, f, seq)

    scandir_calls = 0
    real_scandir = os.scandir

    def _counting_scandir(path="."):
        nonlocal scandir_calls
        scandir_calls += 1
        return real_scandir(path)

    monkeypatch.setattr(RenameModal, "_extract_file_metadata", _counting_extract)
    monkeypatch.setattr(os, "scandir", _counting_scandir)

    async def _run():
        settings = AppSettings()
        settings._settings_model.AI_CONSENT_GRANTED = True
        app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path), skip_wizard=True)
        app.plan = plan
        async with app.run_test(size=(100, 34)) as pilot:
            modal = RenameModal(
                title="Scale Batch 500 Files",
                current_name="Batch_{seq}",
                files=files,
                category="ScaleFolder",
                plan=plan,
                base_dir=str(tmp_path),
                seq=1,
            )
            app.push_screen(modal)
            await pilot.pause()

            assert extract_calls == 500
            assert scandir_calls == 1

            # Measure debounced keystroke handler latency (must be < 50ms)
            name_inp = modal.query_one("#input-name", Input)
            name_inp.value = "Invoice_{seq}"
            t0 = time.perf_counter()
            modal.on_input_changed(Input.Changed(name_inp, "Invoice_{seq}"))
            keystroke_ms = (time.perf_counter() - t0) * 1000
            assert keystroke_ms < 50, (
                f"500-file keystroke handler took {keystroke_ms:.2f}ms (>= 50ms)"
            )
            assert modal._batch_refresh_timer is not None

            # Measure single-pass preview + collision evaluation latency (must be < 50ms)
            t1 = time.perf_counter()
            entries = modal.get_batch_preview_entries("Invoice_{seq}")
            blocked, msg = modal._check_collision_and_update_ui(batch_entries=entries)
            eval_ms = (time.perf_counter() - t1) * 1000
            assert len(entries) == 500
            assert blocked is False
            assert msg is None
            assert eval_ms < 50, (
                f"500-file/500-sibling preview+collision evaluation took {eval_ms:.2f}ms (>= 50ms)"
            )

            # Wait for debounce timer to fire and confirm OptionList updated in bulk
            deadline = time.monotonic() + 2.0
            while (
                modal._batch_refresh_timer is not None and time.monotonic() < deadline
            ):
                await pilot.pause(0.05)
            await pilot.pause()
            assert modal._batch_refresh_timer is None
            from textual.widgets import OptionList

            preview_list = modal.query_one("#batch-preview-list", OptionList)
            assert preview_list.option_count == 500
            assert "Invoice_01.pdf" in str(preview_list.get_option_at_index(0).prompt)
            assert "Invoice_500.pdf" in str(
                preview_list.get_option_at_index(499).prompt
            )

            # Confirm cache prevented any repeated metadata extraction or directory rescans
            assert extract_calls == 500
            assert scandir_calls == 1

            modal.action_cancel()
            await pilot.pause()

    asyncio.run(_run())
