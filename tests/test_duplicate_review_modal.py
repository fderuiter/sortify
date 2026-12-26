"""Unit and integration tests for interactive duplicate review modal and resolution engine."""

import os
from unittest import mock

import pytest
from textual.widgets import Button, Select

from app.config import AppSettings
from app.core.verifier import VerificationEngine
from app.ui.tui import AutoSorterTUI, DuplicateReviewModal


def test_get_duplicate_groups_single_and_multi_collisions(tmp_path):
    """Test separation of distinct-file target collisions and byte-identical duplicate clusters."""
    base_dir = str(tmp_path)
    file1 = tmp_path / "doc1.pdf"
    file2 = tmp_path / "doc2.pdf"
    file1.write_text("content 1")
    file2.write_text("content 2")

    plan = {
        "doc1.pdf": {
            "node_type": "file",
            "relative_source": "doc1.pdf",
            "target_filename": "report.pdf",
            "is_checked": True,
        },
        "doc2.pdf": {
            "node_type": "file",
            "relative_source": "doc2.pdf",
            "target_filename": "report.pdf",
            "is_checked": True,
        },
    }

    assert VerificationEngine.get_duplicate_groups(base_dir, plan) == []
    groups = VerificationEngine.get_collision_groups(base_dir, plan)
    assert len(groups) == 1
    group = groups[0]
    assert group["target_filename"] == "report.pdf"
    assert len(group["items"]) == 2
    assert group["items"][0]["source_path"] == os.path.normpath(str(file1))
    assert group["items"][1]["source_path"] == os.path.normpath(str(file2))

    # Byte-identical files with different names group into get_duplicate_groups
    file2.write_text("content 1")
    plan["doc2.pdf"]["target_filename"] = "report_copy.pdf"
    dup_groups = VerificationEngine.get_duplicate_groups(base_dir, plan)
    assert len(dup_groups) == 1
    assert len(dup_groups[0]["items"]) == 2


def test_apply_deduplication_selections_rename(tmp_path):
    """Test applying 'rename' action auto-numbers duplicate target filenames."""
    base_dir = str(tmp_path)
    file1 = tmp_path / "doc1.pdf"
    file2 = tmp_path / "doc2.pdf"
    file1.write_text("content 1")
    file2.write_text("content 2")

    plan = {
        "doc1.pdf": {
            "node_type": "file",
            "relative_source": "doc1.pdf",
            "target_filename": "report.pdf",
            "is_checked": True,
        },
        "doc2.pdf": {
            "node_type": "file",
            "relative_source": "doc2.pdf",
            "target_filename": "report.pdf",
            "is_checked": True,
        },
    }

    groups = VerificationEngine.get_collision_groups(base_dir, plan)
    assert len(groups) == 1
    gid = groups[0]["group_id"]

    selections = {gid: "rename"}
    updated_plan = VerificationEngine.apply_deduplication_selections(
        base_dir, plan, selections
    )

    assert updated_plan["doc1.pdf"]["target_filename"] == "report.pdf"
    assert updated_plan["doc2.pdf"]["target_filename"] == "report_1.pdf"
    assert updated_plan["doc1.pdf"].get("confirmed") is True
    assert updated_plan["doc2.pdf"].get("confirmed") is True


def test_apply_deduplication_selections_skip(tmp_path):
    """Test applying 'skip' action marks duplicate nodes as excluded."""
    base_dir = str(tmp_path)
    file1 = tmp_path / "doc1.pdf"
    file2 = tmp_path / "doc2.pdf"
    file1.write_text("content 1")
    file2.write_text("content 2")

    plan = {
        "doc1.pdf": {
            "node_type": "file",
            "relative_source": "doc1.pdf",
            "target_filename": "report.pdf",
            "is_checked": True,
        },
        "doc2.pdf": {
            "node_type": "file",
            "relative_source": "doc2.pdf",
            "target_filename": "report.pdf",
            "is_checked": True,
        },
    }

    groups = VerificationEngine.get_collision_groups(base_dir, plan)
    assert len(groups) == 1
    gid = groups[0]["group_id"]

    selections = {gid: "skip"}
    updated_plan = VerificationEngine.apply_deduplication_selections(
        base_dir, plan, selections
    )

    assert updated_plan["doc1.pdf"].get("is_excluded") is True
    assert updated_plan["doc2.pdf"].get("is_excluded") is True
    assert updated_plan["doc1.pdf"].get("is_checked") is False
    assert updated_plan["doc2.pdf"].get("is_checked") is False


def test_apply_deduplication_selections_keep(tmp_path):
    """Test applying 'keep' action retains primary target and excludes secondary source."""
    base_dir = str(tmp_path)
    file1 = tmp_path / "doc1.pdf"
    file2 = tmp_path / "doc2.pdf"
    file1.write_text("content 1")
    file2.write_text("content 2")

    plan = {
        "doc1.pdf": {
            "node_type": "file",
            "relative_source": "doc1.pdf",
            "target_filename": "report.pdf",
            "is_checked": True,
        },
        "doc2.pdf": {
            "node_type": "file",
            "relative_source": "doc2.pdf",
            "target_filename": "report.pdf",
            "is_checked": True,
        },
    }

    groups = VerificationEngine.get_collision_groups(base_dir, plan)
    assert len(groups) == 1
    gid = groups[0]["group_id"]

    selections = {gid: "keep"}
    updated_plan = VerificationEngine.apply_deduplication_selections(
        base_dir, plan, selections
    )

    assert updated_plan["doc1.pdf"]["target_filename"] == "report.pdf"
    assert updated_plan["doc1.pdf"].get("confirmed") is True
    assert updated_plan["doc2.pdf"].get("is_excluded") is True
    assert updated_plan["doc2.pdf"].get("is_checked") is False


@pytest.mark.anyio
async def test_duplicate_review_modal_pilot():
    """Test DuplicateReviewModal composition, rendering, and action confirm in TUI pilot."""
    groups = [
        {
            "group_id": "group_1",
            "target_path": "/tmp/output/report.pdf",
            "target_filename": "report.pdf",
            "target_dir": "/tmp/output",
            "existing_file_on_disk": False,
            "items": [
                {
                    "node_key": "doc1.pdf",
                    "source_path": "/tmp/doc1.pdf",
                    "relative_source": "doc1.pdf",
                },
                {
                    "node_key": "doc2.pdf",
                    "source_path": "/tmp/doc2.pdf",
                    "relative_source": "doc2.pdf",
                },
            ],
            "default_action": "rename",
        }
    ]

    modal = DuplicateReviewModal(duplicate_groups=groups)
    settings = AppSettings()
    settings._settings_model.AI_CONSENT_GRANTED = True
    app = AutoSorterTUI(settings=settings)

    async with app.run_test() as pilot:
        await app.push_screen(modal)
        await pilot.pause()

        assert modal.user_selections["group_1"] == "rename"
        # Confirm modal
        modal.action_confirm()
        await pilot.pause()
        assert modal.user_selections == {"group_1": "rename"}


@pytest.mark.anyio
async def test_tui_action_execute_sort_intercepts_duplicates(tmp_path):
    """Test AutoSorterTUI.action_execute_sort intercepts byte duplicates with DuplicateReviewModal."""
    base_dir = str(tmp_path)
    file1 = tmp_path / "doc1.pdf"
    file2 = tmp_path / "doc2.pdf"
    file1.write_text("identical byte payload")
    file2.write_text("identical byte payload")

    plan = {
        "doc1.pdf": {
            "node_type": "file",
            "relative_source": "doc1.pdf",
            "target_filename": "report.pdf",
            "is_checked": True,
        },
        "doc2.pdf": {
            "node_type": "file",
            "relative_source": "doc2.pdf",
            "target_filename": "report (1).pdf",
            "is_checked": True,
        },
    }

    settings = AppSettings()
    settings._settings_model.AI_CONSENT_GRANTED = True
    settings.override("DUPLICATE_ACTION", "review")
    app = AutoSorterTUI(settings=settings)

    mock_session = mock.MagicMock()
    mock_session.base_dir = base_dir
    app.app_session = mock_session
    app.plan = plan

    async with app.run_test() as pilot:
        with mock.patch.object(app, "run_execute_worker") as mock_worker:
            app.action_execute_sort()
            await app.workers.wait_for_complete()
            await pilot.pause()

            # Verify DuplicateReviewModal screen is top screen for byte-identical copies
            assert isinstance(app.screen, DuplicateReviewModal)
            modal = app.screen
            assert len(modal.duplicate_groups) == 1

            # Confirm modal (default action 'stage')
            modal.action_confirm()
            await pilot.pause()
            await app.workers.wait_for_complete()
            await pilot.pause()

            assert plan["doc1.pdf"]["target_filename"] == "report.pdf"
            assert plan["doc2.pdf"]["duplicate_action"] == "stage"
            mock_worker.assert_called_once()


@pytest.mark.cross_platform
@pytest.mark.anyio
async def test_tui_action_execute_sort_opens_collision_resolver_for_distinct_files(
    tmp_path,
):
    """Distinct files sharing target_filename open InteractiveCollisionResolverModal instead of DuplicateReviewModal."""
    from app.ui.modals.edit import InteractiveCollisionResolverModal
    from tests.conftest import settle_tui

    base_dir = str(tmp_path)
    file1 = tmp_path / "doc1.pdf"
    file2 = tmp_path / "doc2.pdf"
    file1.write_text("content 1")
    file2.write_text("content 2")

    plan = {
        "doc1.pdf": {
            "node_type": "file",
            "relative_source": "doc1.pdf",
            "target_filename": "report.pdf",
            "is_checked": True,
        },
        "doc2.pdf": {
            "node_type": "file",
            "relative_source": "doc2.pdf",
            "target_filename": "report.pdf",
            "is_checked": True,
        },
    }

    settings = AppSettings()
    settings._settings_model.AI_CONSENT_GRANTED = True
    app = AutoSorterTUI(settings=settings)

    mock_session = mock.MagicMock()
    mock_session.base_dir = base_dir
    app.app_session = mock_session
    app.plan = plan

    async with app.run_test() as pilot:
        with mock.patch.object(app, "run_execute_worker") as mock_worker:
            app.action_execute_sort()
            await settle_tui(app, pilot)

            assert isinstance(app.screen, InteractiveCollisionResolverModal)
            assert not isinstance(app.screen, DuplicateReviewModal)
            modal = app.screen
            assert len(modal.duplicate_groups) == 1

            modal.action_confirm()
            await settle_tui(app, pilot)

            assert plan["doc1.pdf"]["target_filename"] == "report.pdf"
            assert plan["doc2.pdf"]["target_filename"] == "report_1.pdf"
            mock_worker.assert_called_once()


@pytest.mark.anyio
async def test_duplicate_review_modal_batch_apply_all_skip():
    """Test batch action bar applies chosen resolution action to all duplicate groups."""
    groups = [
        {
            "group_id": "group_1",
            "target_filename": "report1.pdf",
            "target_dir": "/tmp/output",
            "items": [{"source_path": "/tmp/a.pdf"}, {"source_path": "/tmp/b.pdf"}],
            "default_action": "rename",
        },
        {
            "group_id": "group_2",
            "target_filename": "report2.pdf",
            "target_dir": "/tmp/output",
            "items": [{"source_path": "/tmp/c.pdf"}, {"source_path": "/tmp/d.pdf"}],
            "default_action": "rename",
        },
        {
            "group_id": "group_3",
            "target_filename": "report3.pdf",
            "target_dir": "/tmp/output",
            "items": [{"source_path": "/tmp/e.pdf"}, {"source_path": "/tmp/f.pdf"}],
            "default_action": "rename",
        },
    ]

    modal = DuplicateReviewModal(duplicate_groups=groups)
    settings = AppSettings()
    settings._settings_model.AI_CONSENT_GRANTED = True
    app = AutoSorterTUI(settings=settings)

    async with app.run_test() as pilot:
        await app.push_screen(modal)
        await pilot.pause()

        # Initial default selections
        assert modal.user_selections == {
            "group_1": "rename",
            "group_2": "rename",
            "group_3": "rename",
        }

        # Select 'skip' in batch action dropdown and press 'Apply to All'
        batch_select = modal.query_one("#batch-action-select", Select)
        batch_select.value = "skip"
        await pilot.pause()

        apply_btn = modal.query_one("#btn-apply-all", Button)
        await pilot.click("#btn-apply-all")
        await pilot.pause()

        # Verify all group dropdowns and user_selections state updated to 'skip'
        assert modal.user_selections == {
            "group_1": "skip",
            "group_2": "skip",
            "group_3": "skip",
        }
        for gid in ["group_1", "group_2", "group_3"]:
            assert modal.query_one(f"#select-action-{gid}", Select).value == "skip"


@pytest.mark.anyio
async def test_duplicate_review_modal_batch_apply_with_individual_override():
    """Test batch action application followed by individual group dropdown override."""
    groups = [
        {
            "group_id": "group_1",
            "target_filename": "report1.pdf",
            "target_dir": "/tmp/output",
            "items": [{"source_path": "/tmp/a.pdf"}, {"source_path": "/tmp/b.pdf"}],
            "default_action": "rename",
        },
        {
            "group_id": "group_2",
            "target_filename": "report2.pdf",
            "target_dir": "/tmp/output",
            "items": [{"source_path": "/tmp/c.pdf"}, {"source_path": "/tmp/d.pdf"}],
            "default_action": "rename",
        },
    ]

    modal = DuplicateReviewModal(duplicate_groups=groups)
    settings = AppSettings()
    settings._settings_model.AI_CONSENT_GRANTED = True
    app = AutoSorterTUI(settings=settings)

    async with app.run_test() as pilot:
        await app.push_screen(modal)
        await pilot.pause()

        # Apply 'keep' to all
        modal.query_one("#batch-action-select", Select).value = "keep"
        await pilot.click("#btn-apply-all")
        await pilot.pause()

        assert modal.user_selections == {"group_1": "keep", "group_2": "keep"}

        # Override group_2 to 'skip'
        modal.query_one("#select-action-group_2", Select).value = "skip"
        await pilot.pause()

        # Verify group_1 remains 'keep' while group_2 is 'skip'
        assert modal.user_selections == {"group_1": "keep", "group_2": "skip"}

        # Confirm modal
        modal.action_confirm()
        await pilot.pause()
        assert modal.user_selections == {"group_1": "keep", "group_2": "skip"}


def test_apply_deduplication_selections_overwrite_and_keep_both(tmp_path):
    """Test 'overwrite' (disk-only single-winner guard) and 'keep_both' resolution actions in VerificationEngine."""
    base_dir = str(tmp_path)
    file1 = tmp_path / "doc1.pdf"
    file2 = tmp_path / "doc2.pdf"
    file1.write_text("content 1")
    file2.write_text("content 2")

    plan = {
        "doc1.pdf": {
            "node_type": "file",
            "relative_source": "doc1.pdf",
            "target_filename": "report.pdf",
            "is_checked": True,
        },
        "doc2.pdf": {
            "node_type": "file",
            "relative_source": "doc2.pdf",
            "target_filename": "report.pdf",
            "is_checked": True,
        },
    }

    groups = VerificationEngine.get_collision_groups(base_dir, plan)
    gid = groups[0]["group_id"]

    # Incoming-only overwrite guard: never flags multiple incoming items for overwrite
    selections_overwrite = {gid: "overwrite"}
    plan_overwrite = VerificationEngine.apply_deduplication_selections(
        base_dir, plan, selections_overwrite
    )
    assert plan_overwrite["doc1.pdf"].get("overwrite") is False
    assert plan_overwrite["doc1.pdf"].get("allow_overwrite") is False
    assert plan_overwrite["doc1.pdf"].get("conflict_policy") == "rename"
    assert plan_overwrite["doc2.pdf"].get("overwrite") is False
    assert plan_overwrite["doc2.pdf"].get("allow_overwrite") is False
    assert plan_overwrite["doc2.pdf"].get("conflict_policy") == "rename"
    assert plan_overwrite["doc2.pdf"]["target_filename"] == "report_1.pdf"

    # Disk collision overwrite: primary incoming item gets overwrite=True, secondary is auto-renamed
    disk_dir = tmp_path / "Existing"
    disk_dir.mkdir()
    (disk_dir / "report.pdf").write_text("existing disk content")
    disk_plan = {
        "Existing": {
            "doc1.pdf": {
                "node_type": "file",
                "relative_source": "doc1.pdf",
                "target_filename": "report.pdf",
                "is_checked": True,
            },
            "doc2.pdf": {
                "node_type": "file",
                "relative_source": "doc2.pdf",
                "target_filename": "report.pdf",
                "is_checked": True,
            },
        }
    }
    disk_groups = VerificationEngine.get_collision_groups(base_dir, disk_plan)
    VerificationEngine.apply_deduplication_selections(
        base_dir, disk_plan, {disk_groups[0]["group_id"]: "overwrite"}
    )
    assert disk_plan["Existing"]["doc1.pdf"].get("overwrite") is True
    assert disk_plan["Existing"]["doc1.pdf"].get("allow_overwrite") is True
    assert disk_plan["Existing"]["doc2.pdf"].get("overwrite") is False
    assert disk_plan["Existing"]["doc2.pdf"].get("allow_overwrite") is False
    assert disk_plan["Existing"]["doc2.pdf"].get("conflict_policy") == "rename"
    assert disk_plan["Existing"]["doc2.pdf"]["target_filename"] == "report_1.pdf"

    # Test keep_both
    plan_kb_src = {
        "doc1.pdf": {
            "node_type": "file",
            "relative_source": "doc1.pdf",
            "target_filename": "report.pdf",
            "is_checked": True,
        },
        "doc2.pdf": {
            "node_type": "file",
            "relative_source": "doc2.pdf",
            "target_filename": "report.pdf",
            "is_checked": True,
        },
    }
    kb_groups = VerificationEngine.get_collision_groups(base_dir, plan_kb_src)
    selections_keep_both = {kb_groups[0]["group_id"]: "keep_both"}
    plan_keep_both = VerificationEngine.apply_deduplication_selections(
        base_dir, plan_kb_src, selections_keep_both
    )
    assert plan_keep_both["doc1.pdf"]["target_filename"] != "report.pdf"
    assert "report.pdf" in plan_keep_both["doc1.pdf"]["target_filename"]
    assert plan_keep_both["doc1.pdf"].get("conflict_policy") == "rename"
    assert plan_keep_both["doc1.pdf"].get("overwrite") is False
    assert plan_keep_both["doc1.pdf"].get("allow_overwrite") is False
    assert plan_keep_both["doc2.pdf"].get("conflict_policy") == "rename"
    assert plan_keep_both["doc2.pdf"].get("overwrite") is False
    assert plan_keep_both["doc2.pdf"].get("allow_overwrite") is False
    assert plan_keep_both["doc1.pdf"].get("confirmed") is True
    assert plan_keep_both["doc2.pdf"].get("confirmed") is True


def test_verifier_categorizes_destination_collisions_as_recoverable_and_structural_as_critical(
    tmp_path,
):
    """Test that file destination collisions report as recoverable_collisions (non-critical) while directory collisions stay critical."""
    base_dir = str(tmp_path)
    f1 = tmp_path / "a.txt"
    f2 = tmp_path / "b.txt"
    f1.write_text("hello")
    f2.write_text("world")

    plan = {
        "a.txt": {
            "node_type": "file",
            "relative_source": "a.txt",
            "target_filename": "out.txt",
            "is_checked": True,
            "confirmed": True,
        },
        "b.txt": {
            "node_type": "file",
            "relative_source": "b.txt",
            "target_filename": "out.txt",
            "is_checked": True,
            "confirmed": True,
        },
    }

    result = VerificationEngine.verify_plan_integrity(base_dir, plan)
    assert len(result["collisions"]) > 0
    assert len(result["recoverable_collisions"]) > 0
    assert result["recoverable_collisions"][0]["type"] == "duplicate_target"
    assert result["has_critical_errors"] is False
    assert VerificationEngine.is_critical_error(result) is False

    # Structural collision (file targeting an existing directory) remains a critical error
    existing_dir = tmp_path / "ExistingDir"
    existing_dir.mkdir()
    structural_plan = {
        "a.txt": {
            "node_type": "file",
            "relative_source": "a.txt",
            "target_filename": "ExistingDir",
            "is_checked": True,
            "confirmed": True,
        }
    }
    structural_result = VerificationEngine.verify_plan_integrity(
        base_dir, structural_plan
    )
    assert structural_result["has_critical_errors"] is True
    assert VerificationEngine.is_critical_error(structural_result) is True


@pytest.mark.anyio
async def test_interactive_collision_resolver_modal_imports_and_batch_apply():
    """InteractiveCollisionResolverModal restricts overwrite to disk-collision groups and announces unchanged incoming-only groups."""
    from app.ui.modals.edit import InteractiveCollisionResolverModal

    groups = [
        {
            "group_id": "group_1",
            "target_filename": "report1.pdf",
            "target_dir": "/tmp/output",
            "existing_file_on_disk": True,
            "items": [{"source_path": "/tmp/a.pdf"}],
            "default_action": "rename",
        },
        {
            "group_id": "group_2",
            "target_filename": "report2.pdf",
            "target_dir": "/tmp/output",
            "existing_file_on_disk": False,
            "items": [{"source_path": "/tmp/c.pdf"}, {"source_path": "/tmp/d.pdf"}],
            "default_action": "rename",
        },
    ]

    modal = InteractiveCollisionResolverModal(duplicate_groups=groups)
    settings = AppSettings()
    settings._settings_model.AI_CONSENT_GRANTED = True
    app = AutoSorterTUI(settings=settings)
    announcements: list[str] = []

    def _record_announce(
        message: str, priority: str = "polite", help_url: str | None = None
    ) -> str:
        announcements.append(str(message))
        return str(message)

    async with app.run_test() as pilot:
        with mock.patch.object(modal, "announce", side_effect=_record_announce):
            await app.push_screen(modal)
            await pilot.pause()

            disk_sel = modal.query_one("#select-action-group_1", Select)
            inc_sel = modal.query_one("#select-action-group_2", Select)
            assert "overwrite" in [val for _, val in disk_sel._options]
            assert "overwrite" not in [val for _, val in inc_sel._options]

            modal.query_one("#batch-action-select", Select).value = "overwrite"
            await pilot.click("#btn-apply-all")
            await pilot.pause()

            assert modal.user_selections == {
                "group_1": "overwrite",
                "group_2": "rename",
            }
            assert disk_sel.value == "overwrite"
            assert inc_sel.value == "rename"
            assert any("1 incoming-only group unchanged" in m for m in announcements)


def test_action_execute_sort_normalizes_nested_exec_plan_before_duplicate_and_collision_modals(
    tmp_path,
):
    """Nested TUI plan nodes with filepath only (no relative_source) keep #btn-execute enabled and normalize cleanly in action_execute_sort."""
    import asyncio

    from textual.widgets import Button

    from app.core.session import AppSession
    from app.ui.modals.edit import InteractiveCollisionResolverModal

    src_file = tmp_path / "draft_report.txt"
    src_file.write_text("new draft bytes")
    existing_dir = tmp_path / "Finance" / "2025" / "Q1"
    existing_dir.mkdir(parents=True)
    existing_file = existing_dir / "final.txt"
    existing_file.write_text("older target bytes")

    async def _test():
        settings = AppSettings(filepath=str(tmp_path / "settings.json"))
        settings._settings_model.AI_CONSENT_GRANTED = True
        settings._settings_model.CONFLICT_POLICY = "overwrite"
        app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path), skip_wizard=True)
        session = AppSession(settings, base_dir=str(tmp_path))
        app.app_session = session
        try:
            async with app.run_test() as pilot:
                # Deeply nested plan entry with only filepath (no relative_source / source_path)
                app.plan = {
                    "Finance": {
                        "2025": {
                            "Q1": {
                                "draft_report.txt": {
                                    "__type__": "file",
                                    "filepath": str(src_file),
                                    "target_filename": "final.txt",
                                    "confirmed": True,
                                }
                            }
                        }
                    }
                }
                app.rebuild_tree()
                await app.workers.wait_for_complete()
                await pilot.pause(0.05)

                btn_exec = app.query_one("#btn-execute", Button)
                assert app.has_critical_errors is False
                assert btn_exec.disabled is False

                app.action_execute_sort()
                await app.workers.wait_for_complete()
                await pilot.pause(0.05)
                assert isinstance(app.screen, InteractiveCollisionResolverModal)
        finally:
            session.close()

    asyncio.run(_test())


def test_collision_and_duplicate_groups_include_size_and_mtime(tmp_path):
    """get_collision_groups and get_duplicate_groups populate size and mtime for incoming and disk files."""
    base_dir = str(tmp_path)
    incoming_a = tmp_path / "incoming_a.txt"
    incoming_a.write_text("alpha payload")
    os.utime(incoming_a, (1_700_000_100, 1_700_000_100))

    dest_dir = tmp_path / "Archive"
    dest_dir.mkdir()
    existing_disk = dest_dir / "target.txt"
    existing_disk.write_text("existing disk payload 12345")
    os.utime(existing_disk, (1_700_000_200, 1_700_000_200))

    col_plan = {
        "Archive": {
            "incoming_a.txt": {
                "__type__": "file",
                "filepath": str(incoming_a),
                "relative_source": "incoming_a.txt",
                "target_filename": "target.txt",
                "is_checked": True,
            }
        }
    }
    col_groups = VerificationEngine.get_collision_groups(base_dir, col_plan)
    assert len(col_groups) == 1
    cg = col_groups[0]
    assert cg["existing_file_on_disk"] is True
    assert cg["existing_file_size"] == existing_disk.stat().st_size
    assert cg["existing_file_mtime"] == pytest.approx(1_700_000_200.0, abs=1.0)
    assert len(cg["items"]) == 1
    assert cg["items"][0]["byte_size"] == incoming_a.stat().st_size
    assert cg["items"][0]["mtime"] == pytest.approx(1_700_000_100.0, abs=1.0)

    # Duplicate groups include mtime on members and stationary disk original
    dup_a = tmp_path / "dup_a.txt"
    dup_b = tmp_path / "dup_b.txt"
    dup_a.write_bytes(b"identical-dup-content")
    dup_b.write_bytes(b"identical-dup-content")
    os.utime(dup_a, (1_700_000_300, 1_700_000_300))
    os.utime(dup_b, (1_700_000_400, 1_700_000_400))

    dup_plan = {
        "dup_a.txt": {
            "__type__": "file",
            "filepath": str(dup_a),
            "relative_source": "dup_a.txt",
            "target_filename": "dup_a.txt",
            "is_checked": True,
        },
        "dup_b.txt": {
            "__type__": "file",
            "filepath": str(dup_b),
            "relative_source": "dup_b.txt",
            "target_filename": "dup_b.txt",
            "is_checked": True,
        },
    }
    dup_groups = VerificationEngine.get_duplicate_groups(base_dir, dup_plan)
    assert len(dup_groups) == 1
    mtimes = {
        os.path.basename(it["source_path"]): it["mtime"]
        for it in dup_groups[0]["items"]
    }
    assert mtimes["dup_a.txt"] == pytest.approx(1_700_000_300.0, abs=1.0)
    assert mtimes["dup_b.txt"] == pytest.approx(1_700_000_400.0, abs=1.0)


@pytest.mark.parametrize("action", ["stage", "trash", "keep"])
def test_apply_deduplication_selections_respects_primary_overrides(tmp_path, action):
    """Per-cluster original override marks the chosen copy as is_duplicate_primary=True and applies cleanup to others."""
    base_dir = str(tmp_path)
    f1 = tmp_path / "copy_first.txt"
    f2 = tmp_path / "copy_second.txt"
    f1.write_bytes(b"same-bytes-for-override")
    f2.write_bytes(b"same-bytes-for-override")

    plan = {
        "copy_first.txt": {
            "__type__": "file",
            "filepath": str(f1),
            "relative_source": "copy_first.txt",
            "target_filename": "copy_first.txt",
            "is_checked": True,
        },
        "copy_second.txt": {
            "__type__": "file",
            "filepath": str(f2),
            "relative_source": "copy_second.txt",
            "target_filename": "copy_second.txt",
            "is_checked": True,
        },
    }

    groups = VerificationEngine.get_duplicate_groups(
        base_dir, plan, detect_original_by="first_seen"
    )
    assert len(groups) == 1
    gid = groups[0]["group_id"]
    assert groups[0]["primary_source_path"] == os.path.normpath(str(f1))

    # Override surviving original to copy_second.txt using structured payload
    VerificationEngine.apply_deduplication_selections(
        base_dir,
        plan,
        {"actions": {gid: action}, "primary_overrides": {gid: str(f2)}},
        groups=groups,
    )

    assert plan["copy_second.txt"]["is_duplicate_primary"] is True
    assert plan["copy_second.txt"]["is_duplicate"] is False
    assert plan["copy_second.txt"]["duplicate_action"] is None
    assert plan["copy_second.txt"]["confirmed"] is True

    assert plan["copy_first.txt"]["is_duplicate_primary"] is False
    assert plan["copy_first.txt"]["is_duplicate"] is True
    assert plan["copy_first.txt"]["duplicate_of"] == os.path.normpath(str(f2))
    expected_dup_action = "skip" if action == "keep" else action
    assert plan["copy_first.txt"]["duplicate_action"] == expected_dup_action


@pytest.mark.anyio
async def test_collision_modal_disk_entry_brackets_and_overwrite_warning(tmp_path):
    """InteractiveCollisionResolverModal renders [Existing on Disk], accurate wording, escaped brackets, and overwrite warnings."""
    from textual.widgets import Label

    from app.ui.modals.edit import InteractiveCollisionResolverModal

    src = tmp_path / "draft [v2].txt"
    src.write_text("new draft text")
    os.utime(src, (1_700_000_100, 1_700_000_100))

    dest_dir = tmp_path / "Reports [2026]"
    dest_dir.mkdir()
    existing = dest_dir / "summary [final].txt"
    existing.write_text("older existing disk file content")
    os.utime(existing, (1_700_000_200, 1_700_000_200))

    plan = {
        "Reports [2026]": {
            "draft [v2].txt": {
                "__type__": "file",
                "filepath": str(src),
                "relative_source": "draft [v2].txt",
                "target_filename": "summary [final].txt",
                "is_checked": True,
            }
        }
    }
    groups = VerificationEngine.get_collision_groups(str(tmp_path), plan)
    assert len(groups) == 1
    gid = groups[0]["group_id"]

    modal = InteractiveCollisionResolverModal(collision_groups=groups)
    settings = AppSettings()
    settings._settings_model.AI_CONSENT_GRANTED = True
    app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path))

    announcements: list[str] = []

    def _record_announce(
        message: str, priority: str = "polite", help_url: str | None = None
    ) -> str:
        announcements.append(str(message))
        return str(message)

    async with app.run_test(size=(100, 32)) as pilot:
        with mock.patch.object(modal, "announce", side_effect=_record_announce):
            await app.push_screen(modal)
            await pilot.pause()

            # Verify [Existing on Disk - Primary] row renders path, size, and formatted mtime
            disk_lbl = modal.query_one(f"#lbl-disk-{gid}", Label)
            disk_text = str(disk_lbl.render())
            assert "[Existing on Disk - Primary]" in disk_text
            assert "summary [final].txt" in disk_text
            assert "modified " in disk_text
            assert "Unknown" not in disk_text
            incoming_lbl = modal.query_one(f"#lbl-item-{gid}-0", Label)
            assert "[Incoming]" in str(incoming_lbl.render())
            assert len(modal.query(f"#select-original-{gid}")) == 0

            # Verify misleading wording is replaced
            card_labels = [
                str(lbl.render()) for lbl in modal.query(f"#card-{gid} Label")
            ]
            assert not any(
                "Colliding distinct source files (1):" in t for t in card_labels
            )
            assert any(
                "Destination file already exists on disk (1 incoming file):" in t
                for t in card_labels
            )

            # Overwrite warning starts hidden
            warn_lbl = modal.query_one("#lbl-overwrite-warning", Label)
            assert "hidden" in warn_lbl.classes

            # Selecting overwrite reveals warning banner, drops Primary from disk badge, and emits announcement
            modal.query_one(f"#select-action-{gid}", Select).value = "overwrite"
            await pilot.pause()
            assert "hidden" not in warn_lbl.classes
            assert "[Existing on Disk]" in str(disk_lbl.render())
            assert "Primary" not in str(disk_lbl.render())
            assert any("Overwriting replaces" in msg for msg in announcements)

            # Switching back to rename hides warning banner and restores [Existing on Disk - Primary]
            modal.query_one(f"#select-action-{gid}", Select).value = "rename"
            await pilot.pause()
            assert "hidden" in warn_lbl.classes
            assert "[Existing on Disk - Primary]" in str(disk_lbl.render())


@pytest.mark.cross_platform
@pytest.mark.anyio
async def test_duplicate_modal_mtime_original_selector_and_pipeline_override(tmp_path):
    """DuplicateReviewModal renders mtimes, updates [Original]/[Duplicate] live, and passes overrides through pipeline."""
    from textual.widgets import Label

    from tests.conftest import settle_tui

    f1 = tmp_path / "alpha.txt"
    f2 = tmp_path / "beta.txt"
    f1.write_text("identical duplicate document content")
    f2.write_text("identical duplicate document content")
    os.utime(f1, (1_700_000_100, 1_700_000_100))
    os.utime(f2, (1_700_000_500, 1_700_000_500))

    plan = {
        "alpha.txt": {
            "__type__": "file",
            "filepath": str(f1),
            "relative_source": "alpha.txt",
            "target_filename": "alpha.txt",
            "is_checked": True,
        },
        "beta.txt": {
            "__type__": "file",
            "filepath": str(f2),
            "relative_source": "beta.txt",
            "target_filename": "beta.txt",
            "is_checked": True,
        },
    }

    settings = AppSettings()
    settings._settings_model.AI_CONSENT_GRANTED = True
    settings.override("DUPLICATE_ACTION", "review")
    settings.override("DETECT_ORIGINAL_BY", "first_seen")
    app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path))
    mock_session = mock.MagicMock()
    mock_session.base_dir = str(tmp_path)
    app.app_session = mock_session
    app.plan = plan

    async with app.run_test(size=(100, 32)) as pilot:
        with mock.patch.object(app, "run_execute_worker") as mock_worker:
            app.action_execute_sort()
            await settle_tui(app, pilot)

            assert isinstance(app.screen, DuplicateReviewModal)
            modal = app.screen
            gid = modal.duplicate_groups[0]["group_id"]

            lbl0 = modal.query_one(f"#lbl-item-{gid}-0", Label)
            lbl1 = modal.query_one(f"#lbl-item-{gid}-1", Label)
            assert "[Original]" in str(lbl0.render())
            assert "modified " in str(lbl0.render())
            assert "[Duplicate]" in str(lbl1.render())
            assert "modified " in str(lbl1.render())

            # Switch surviving original to beta.txt and select trash
            orig_sel = modal.query_one(f"#select-original-{gid}", Select)
            orig_sel.value = os.path.normpath(str(f2))
            modal.query_one(f"#select-action-{gid}", Select).value = "trash"
            await settle_tui(app, pilot)

            assert "[Duplicate]" in str(lbl0.render())
            assert "[Original]" in str(lbl1.render())
            assert modal.primary_overrides == {gid: os.path.normpath(str(f2))}

            modal.action_confirm()
            await settle_tui(app, pilot)

            assert plan["beta.txt"]["is_duplicate_primary"] is True
            assert plan["beta.txt"]["duplicate_action"] is None
            assert plan["alpha.txt"]["is_duplicate_primary"] is False
            assert plan["alpha.txt"]["duplicate_action"] == "trash"
            assert app._pending_flush_trash is True
            mock_worker.assert_called_once()


@pytest.mark.anyio
async def test_review_modals_preview_read_only_and_no_rescan(tmp_path):
    """Preview button in review modals opens read-only ExtractionPreviewModal and never triggers action_scan_directory."""
    from textual.widgets import Static

    from app.ui.modals.edit import InteractiveCollisionResolverModal
    from app.ui.modals.reports import ExtractionPreviewModal

    src = tmp_path / "incoming.txt"
    src.write_text("Sanitized preview body for incoming source file.")
    dest = tmp_path / "existing.txt"
    dest.write_text("Sanitized preview body for existing disk file.")
    bin_file = tmp_path / "blob.bin"
    bin_file.write_bytes(b"\x00\x01\x02\x03\xff\xfe")

    groups = [
        {
            "group_id": "group_1",
            "group_kind": "collision",
            "target_path": str(dest),
            "target_filename": "existing.txt",
            "target_dir": str(tmp_path),
            "existing_file_on_disk": True,
            "items": [
                {
                    "node_key": "incoming.txt",
                    "source_path": str(src),
                    "relative_source": "incoming.txt",
                },
                {
                    "node_key": "blob.bin",
                    "source_path": str(bin_file),
                    "relative_source": "blob.bin",
                },
            ],
            "default_action": "rename",
        }
    ]

    modal = InteractiveCollisionResolverModal(collision_groups=groups)
    settings = AppSettings()
    settings._settings_model.AI_CONSENT_GRANTED = True
    app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path))

    async with app.run_test(size=(100, 32)) as pilot:
        with mock.patch.object(app, "action_scan_directory") as mock_rescan:
            await app.push_screen(modal)
            await pilot.pause()

            # Preview existing disk file
            disk_btn = modal.query_one("#btn-preview-disk-group_1", Button)
            disk_btn.press()
            await pilot.pause()

            assert isinstance(app.screen, ExtractionPreviewModal)
            preview = app.screen
            assert preview.read_only is True
            assert len(preview.query("#btn-preview-save")) == 0
            preview_text = str(
                preview.query_one("#preview-extracted-text", Static).render()
            )
            assert "existing disk file" in preview_text

            preview.action_cancel()
            await pilot.pause()
            assert app.screen is modal
            mock_rescan.assert_not_called()

            # Preview binary file gracefully without crashing
            bin_btn = modal.query_one("#btn-preview-src-group_1-1", Button)
            bin_btn.press()
            await pilot.pause()
            assert isinstance(app.screen, ExtractionPreviewModal)
            app.screen.action_cancel()
            await pilot.pause()
            assert app.screen is modal
            mock_rescan.assert_not_called()


@pytest.mark.anyio
async def test_group_modal_live_filter_preserves_hidden_selections():
    """Filtering hides non-matching cards, updates count, scopes Apply to Visible, and preserves hidden selections."""
    from textual.widgets import Input, Label

    groups = [
        {
            "group_id": "dup_1",
            "target_filename": "invoice_q1.pdf",
            "target_dir": "/workspace/Finance",
            "items": [
                {
                    "source_path": "/workspace/a/inv1.pdf",
                    "relative_source": "a/inv1.pdf",
                },
                {
                    "source_path": "/workspace/b/inv1.pdf",
                    "relative_source": "b/inv1.pdf",
                },
            ],
            "default_action": "stage",
        },
        {
            "group_id": "dup_2",
            "target_filename": "vacation_photo.jpg",
            "target_dir": "/workspace/Photos",
            "items": [
                {"source_path": "/workspace/a/pic.jpg", "relative_source": "a/pic.jpg"},
                {"source_path": "/workspace/b/pic.jpg", "relative_source": "b/pic.jpg"},
            ],
            "default_action": "stage",
        },
    ]

    modal = DuplicateReviewModal(duplicate_groups=groups)
    settings = AppSettings()
    settings._settings_model.AI_CONSENT_GRANTED = True
    app = AutoSorterTUI(settings=settings)

    async with app.run_test(size=(100, 32)) as pilot:
        await app.push_screen(modal)
        await pilot.pause()

        # Choose 'keep' on dup_2 before filtering it out
        modal.query_one("#select-action-dup_2", Select).value = "keep"
        await pilot.pause()
        assert modal.user_selections == {"dup_1": "stage", "dup_2": "keep"}

        # Filter to Finance / invoice
        flt = modal.query_one("#group-filter-input", Input)
        flt.value = "finance"
        await pilot.pause()

        assert "hidden" not in modal.query_one("#card-dup_1").classes
        assert "hidden" in modal.query_one("#card-dup_2").classes
        assert "Showing 1 of 2" in str(
            modal.query_one("#lbl-filter-count", Label).render()
        )
        assert modal.user_selections["dup_2"] == "keep"

        # Apply 'skip' to visible only -> dup_1 updates, hidden dup_2 stays 'keep'
        modal.query_one("#batch-action-select", Select).value = "skip"
        modal.query_one("#btn-apply-all", Button).press()
        await pilot.pause()
        assert modal.user_selections == {"dup_1": "skip", "dup_2": "keep"}

        # Clearing filter restores all cards and keeps both selections
        flt.value = ""
        await pilot.pause()
        assert "hidden" not in modal.query_one("#card-dup_1").classes
        assert "hidden" not in modal.query_one("#card-dup_2").classes
        assert "Showing 2 of 2" in str(
            modal.query_one("#lbl-filter-count", Label).render()
        )
        assert modal.user_selections == {"dup_1": "skip", "dup_2": "keep"}


@pytest.mark.parametrize("policy", ["skip", "rename", "overwrite"])
def test_get_collision_groups_conflict_policy_and_primary_flags(tmp_path, policy):
    """get_collision_groups propagates conflict_policy to default_action and sets primary metadata."""
    base_dir = str(tmp_path)
    f1 = tmp_path / "doc1.txt"
    f2 = tmp_path / "doc2.txt"
    f1.write_text("distinct content A")
    f2.write_text("distinct content B")

    multi_plan = {
        "doc1.txt": {
            "__type__": "file",
            "filepath": str(f1),
            "relative_source": "doc1.txt",
            "target_filename": "shared.txt",
            "is_checked": True,
        },
        "doc2.txt": {
            "__type__": "file",
            "filepath": str(f2),
            "relative_source": "doc2.txt",
            "target_filename": "shared.txt",
            "is_checked": True,
        },
    }
    groups = VerificationEngine.get_collision_groups(
        base_dir, multi_plan, conflict_policy=policy
    )
    assert len(groups) == 1
    grp = groups[0]
    expected_incoming_default = "rename" if policy == "overwrite" else policy
    assert grp["default_action"] == expected_incoming_default
    assert grp["existing_file_on_disk"] is False
    assert grp["primary_source_path"] == os.path.normpath(str(f1))
    assert grp["items"][0]["is_primary"] is True
    assert grp["items"][1]["is_primary"] is False

    # Existing disk file remains primary and incoming items have is_primary=False
    dest_dir = tmp_path / "Existing"
    dest_dir.mkdir()
    existing_disk = dest_dir / "shared.txt"
    existing_disk.write_text("existing disk content")
    disk_plan = {
        "Existing": {
            "doc1.txt": {
                "__type__": "file",
                "filepath": str(f1),
                "relative_source": "doc1.txt",
                "target_filename": "shared.txt",
                "is_checked": True,
            }
        }
    }
    disk_groups = VerificationEngine.get_collision_groups(
        base_dir, disk_plan, conflict_policy=policy
    )
    assert len(disk_groups) == 1
    dgrp = disk_groups[0]
    assert dgrp["default_action"] == policy
    assert dgrp["existing_file_on_disk"] is True
    assert dgrp["primary_source_path"] == os.path.normpath(str(existing_disk))
    assert dgrp["items"][0]["is_primary"] is False


def test_apply_collision_selections_primary_overrides_keep_and_rename(tmp_path):
    """apply_collision_selections honors primary_overrides under keep and rename and preserves disk primary."""
    base_dir = str(tmp_path)
    f1 = tmp_path / "first.txt"
    f2 = tmp_path / "second.txt"
    f1.write_text("distinct payload 1")
    f2.write_text("distinct payload 2")

    def _make_plan():
        return {
            "first.txt": {
                "__type__": "file",
                "filepath": str(f1),
                "relative_source": "first.txt",
                "target_filename": "target.txt",
                "is_checked": True,
            },
            "second.txt": {
                "__type__": "file",
                "filepath": str(f2),
                "relative_source": "second.txt",
                "target_filename": "target.txt",
                "is_checked": True,
            },
        }

    # 1. keep with item 1 selected as primary retains item 1 and excludes item 0
    keep_plan = _make_plan()
    keep_groups = VerificationEngine.get_collision_groups(base_dir, keep_plan)
    gid = keep_groups[0]["group_id"]
    VerificationEngine.apply_collision_selections(
        base_dir,
        keep_plan,
        {"actions": {gid: "keep"}, "primary_overrides": {gid: str(f2)}},
        groups=keep_groups,
    )
    assert keep_plan["second.txt"]["confirmed"] is True
    assert keep_plan["second.txt"]["is_excluded"] is False
    assert keep_plan["second.txt"]["target_filename"] == "target.txt"
    assert keep_plan["first.txt"]["is_excluded"] is True
    assert keep_plan["first.txt"]["is_checked"] is False

    # 2. rename with item 1 selected as primary keeps item 1 at base target and suffixes item 0
    rename_plan = _make_plan()
    rename_groups = VerificationEngine.get_collision_groups(base_dir, rename_plan)
    gid_r = rename_groups[0]["group_id"]
    VerificationEngine.apply_collision_selections(
        base_dir,
        rename_plan,
        {"actions": {gid_r: "rename"}, "primary_overrides": {gid_r: str(f2)}},
        groups=rename_groups,
    )
    assert rename_plan["second.txt"]["target_filename"] == "target.txt"
    assert rename_plan["first.txt"]["target_filename"] == "target_1.txt"
    assert rename_plan["second.txt"]["confirmed"] is True
    assert rename_plan["first.txt"]["confirmed"] is True

    # 3. Existing disk file keeps all incoming files excluded under keep
    dest_dir = tmp_path / "Archive"
    dest_dir.mkdir()
    existing = dest_dir / "target.txt"
    existing.write_text("already on disk")
    disk_plan = {
        "Archive": {
            "first.txt": {
                "__type__": "file",
                "filepath": str(f1),
                "relative_source": "first.txt",
                "target_filename": "target.txt",
                "is_checked": True,
            },
            "second.txt": {
                "__type__": "file",
                "filepath": str(f2),
                "relative_source": "second.txt",
                "target_filename": "target.txt",
                "is_checked": True,
            },
        }
    }
    disk_groups = VerificationEngine.get_collision_groups(base_dir, disk_plan)
    gid_d = disk_groups[0]["group_id"]
    VerificationEngine.apply_collision_selections(
        base_dir,
        disk_plan,
        {"actions": {gid_d: "keep"}, "primary_overrides": {gid_d: str(f2)}},
        groups=disk_groups,
    )
    assert disk_plan["Archive"]["first.txt"]["is_excluded"] is True
    assert disk_plan["Archive"]["second.txt"]["is_excluded"] is True


@pytest.mark.cross_platform
@pytest.mark.anyio
@pytest.mark.parametrize("policy", ["skip", "rename", "overwrite"])
async def test_collision_modal_initializes_from_conflict_policy_and_warning(
    tmp_path, policy
):
    """_continue_with_collision_check seeds batch and per-group selectors from CONFLICT_POLICY and shows overwrite warning immediately."""
    from textual.widgets import Label

    from app.ui.modals.edit import InteractiveCollisionResolverModal
    from tests.conftest import settle_tui

    f1 = tmp_path / "a.txt"
    f2 = tmp_path / "b.txt"
    f1.write_text("distinct content 1")
    f2.write_text("distinct content 2")

    plan = {
        "a.txt": {
            "__type__": "file",
            "filepath": str(f1),
            "relative_source": "a.txt",
            "target_filename": "merged.txt",
            "is_checked": True,
        },
        "b.txt": {
            "__type__": "file",
            "filepath": str(f2),
            "relative_source": "b.txt",
            "target_filename": "merged.txt",
            "is_checked": True,
        },
    }

    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    settings._settings_model.AI_CONSENT_GRANTED = True
    settings._settings_model.CONFLICT_POLICY = policy
    app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path), skip_wizard=True)
    mock_session = mock.MagicMock()
    mock_session.base_dir = str(tmp_path)
    app.app_session = mock_session
    app.plan = plan

    async with app.run_test(size=(100, 32)) as pilot:
        with mock.patch.object(app, "run_execute_worker") as mock_worker:
            app.action_execute_sort()
            await settle_tui(app, pilot)

            assert isinstance(app.screen, InteractiveCollisionResolverModal)
            modal = app.screen
            gid = modal.collision_groups[0]["group_id"]

            expected_action = "rename" if policy == "overwrite" else policy
            action_sel = modal.query_one(f"#select-action-{gid}", Select)
            assert "overwrite" not in [val for _, val in action_sel._options]
            assert (
                modal.query_one("#batch-action-select", Select).value == expected_action
            )
            assert action_sel.value == expected_action

            warn_lbl = modal.query_one("#lbl-overwrite-warning", Label)
            primary_sel = modal.query_one(f"#select-original-{gid}", Select)
            lbl0_text = str(modal.query_one(f"#lbl-item-{gid}-0", Label).render())
            lbl1_text = str(modal.query_one(f"#lbl-item-{gid}-1", Label).render())
            # Incoming-only groups never default to overwrite, so overwrite warning stays hidden
            assert "hidden" in warn_lbl.classes

            if expected_action == "rename":
                assert primary_sel.disabled is False
                assert "hidden" not in primary_sel.classes
                assert "[Primary]" in lbl0_text
                assert "[Colliding]" in lbl1_text
            else:
                assert primary_sel.disabled is True
                assert "hidden" in primary_sel.classes
                assert "[Primary]" not in lbl0_text
                assert "[Primary]" not in lbl1_text
                assert "[Colliding]" in lbl0_text
                assert "[Colliding]" in lbl1_text

            modal.action_confirm()
            await settle_tui(app, pilot)
            mock_worker.assert_called_once()

            if expected_action == "skip":
                assert plan["a.txt"]["is_excluded"] is True
                assert plan["b.txt"]["is_excluded"] is True
            else:
                assert plan["a.txt"]["target_filename"] == "merged.txt"
                assert plan["b.txt"]["target_filename"] == "merged_1.txt"
                assert plan["a.txt"]["conflict_policy"] == "rename"
                assert plan["b.txt"]["conflict_policy"] == "rename"
                assert plan["a.txt"]["overwrite"] is False
                assert plan["b.txt"]["overwrite"] is False


@pytest.mark.anyio
@pytest.mark.parametrize("chosen_action", ["keep", "rename"])
async def test_collision_modal_primary_picker_updates_badges_and_applies_override(
    tmp_path, chosen_action
):
    """Multi-source collision modal renders [Primary]/[Colliding], updates badges live on picker change, and applies override."""
    from textual.widgets import Label

    from app.ui.modals.edit import InteractiveCollisionResolverModal

    f1 = tmp_path / "alpha.txt"
    f2 = tmp_path / "beta.txt"
    f1.write_text("distinct alpha document")
    f2.write_text("distinct beta document")

    plan = {
        "alpha.txt": {
            "__type__": "file",
            "filepath": str(f1),
            "relative_source": "alpha.txt",
            "target_filename": "report.txt",
            "is_checked": True,
        },
        "beta.txt": {
            "__type__": "file",
            "filepath": str(f2),
            "relative_source": "beta.txt",
            "target_filename": "report.txt",
            "is_checked": True,
        },
    }

    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    settings._settings_model.AI_CONSENT_GRANTED = True
    settings._settings_model.CONFLICT_POLICY = "rename"
    app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path), skip_wizard=True)
    mock_session = mock.MagicMock()
    mock_session.base_dir = str(tmp_path)
    app.app_session = mock_session
    app.plan = plan

    async with app.run_test(size=(100, 32)) as pilot:
        with mock.patch.object(app, "run_execute_worker") as mock_worker:
            app.action_execute_sort()
            await app.workers.wait_for_complete()
            await pilot.pause()

            assert isinstance(app.screen, InteractiveCollisionResolverModal)
            modal = app.screen
            gid = modal.collision_groups[0]["group_id"]

            lbl0 = modal.query_one(f"#lbl-item-{gid}-0", Label)
            lbl1 = modal.query_one(f"#lbl-item-{gid}-1", Label)
            assert "[Primary]" in str(lbl0.render())
            assert "[Colliding]" in str(lbl1.render())

            # Pick beta.txt (item 1) as primary
            primary_sel = modal.query_one(f"#select-original-{gid}", Select)
            primary_sel.value = os.path.normpath(str(f2))
            modal.query_one(f"#select-action-{gid}", Select).value = chosen_action
            await pilot.pause()

            assert "[Colliding]" in str(lbl0.render())
            assert "[Primary]" in str(lbl1.render())
            assert modal.primary_overrides == {gid: os.path.normpath(str(f2))}

            modal.action_confirm()
            await pilot.pause()
            mock_worker.assert_called_once()

            if chosen_action == "keep":
                assert plan["beta.txt"]["confirmed"] is True
                assert plan["beta.txt"]["is_excluded"] is False
                assert plan["beta.txt"]["target_filename"] == "report.txt"
                assert plan["alpha.txt"]["is_excluded"] is True
            else:
                assert plan["beta.txt"]["target_filename"] == "report.txt"
                assert plan["alpha.txt"]["target_filename"] == "report_1.txt"
                assert plan["beta.txt"]["confirmed"] is True
                assert plan["alpha.txt"]["confirmed"] is True


@pytest.mark.cross_platform
@pytest.mark.anyio
async def test_collision_modal_overwrite_preselected_action_switching_multi_source_and_disk(
    tmp_path,
):
    """Overwrite preselection hides/disables primary picker and badges; switching Overwrite/Keep/Rename updates roles live."""
    from textual.widgets import Label

    from app.ui.modals.edit import InteractiveCollisionResolverModal
    from tests.conftest import settle_tui

    # 1. Multi-source collision with CONFLICT_POLICY="overwrite"
    f1 = tmp_path / "src_one.txt"
    f2 = tmp_path / "src_two.txt"
    f1.write_text("distinct content one")
    f2.write_text("distinct content two")

    multi_plan = {
        "src_one.txt": {
            "__type__": "file",
            "filepath": str(f1),
            "relative_source": "src_one.txt",
            "target_filename": "shared.txt",
            "is_checked": True,
        },
        "src_two.txt": {
            "__type__": "file",
            "filepath": str(f2),
            "relative_source": "src_two.txt",
            "target_filename": "shared.txt",
            "is_checked": True,
        },
    }

    settings = AppSettings(filepath=str(tmp_path / "settings.json"))
    settings._settings_model.AI_CONSENT_GRANTED = True
    settings._settings_model.CONFLICT_POLICY = "overwrite"
    app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path), skip_wizard=True)
    mock_session = mock.MagicMock()
    mock_session.base_dir = str(tmp_path)
    app.app_session = mock_session
    app.plan = multi_plan

    async with app.run_test(size=(100, 32)) as pilot:
        with mock.patch.object(app, "run_execute_worker") as mock_worker:
            app.action_execute_sort()
            await settle_tui(app, pilot)

            assert isinstance(app.screen, InteractiveCollisionResolverModal)
            modal = app.screen
            gid = modal.collision_groups[0]["group_id"]

            action_sel = modal.query_one(f"#select-action-{gid}", Select)
            primary_sel = modal.query_one(f"#select-original-{gid}", Select)
            lbl0 = modal.query_one(f"#lbl-item-{gid}-0", Label)
            lbl1 = modal.query_one(f"#lbl-item-{gid}-1", Label)
            warn_lbl = modal.query_one("#lbl-overwrite-warning", Label)

            # Incoming-only group omits overwrite and defaults safely to Rename with primary picker enabled
            assert "overwrite" not in [val for _, val in action_sel._options]
            assert action_sel.value == "rename"
            assert "hidden" in warn_lbl.classes
            assert primary_sel.disabled is False
            assert "hidden" not in primary_sel.classes
            assert "[Primary]" in str(lbl0.render())
            assert "[Colliding]" in str(lbl1.render())

            # Switch to Skip: picker disabled & hidden, no [Primary] badge
            action_sel.value = "skip"
            await settle_tui(app, pilot)
            assert "hidden" in warn_lbl.classes
            assert primary_sel.disabled is True
            assert "hidden" in primary_sel.classes
            assert "[Primary]" not in str(lbl0.render())
            assert "[Primary]" not in str(lbl1.render())
            assert "[Colliding]" in str(lbl0.render())
            assert "[Colliding]" in str(lbl1.render())

            # Switch to Keep: picker enabled & visible, item 0 marked [Primary]
            action_sel.value = "keep"
            await settle_tui(app, pilot)
            assert "hidden" in warn_lbl.classes
            assert primary_sel.disabled is False
            assert "hidden" not in primary_sel.classes
            assert "[Primary]" in str(lbl0.render())
            assert "[Colliding]" in str(lbl1.render())

            # Change primary to item 1, then switch to Rename: picker stays enabled & item 1 stays [Primary]
            primary_sel.value = os.path.normpath(str(f2))
            await settle_tui(app, pilot)
            assert "[Colliding]" in str(lbl0.render())
            assert "[Primary]" in str(lbl1.render())

            action_sel.value = "rename"
            await settle_tui(app, pilot)
            assert primary_sel.disabled is False
            assert "hidden" not in primary_sel.classes
            assert "[Colliding]" in str(lbl0.render())
            assert "[Primary]" in str(lbl1.render())

            # Confirming under Rename preserves primary item 1 and auto-renames item 0 safely
            modal.action_confirm()
            await settle_tui(app, pilot)
            mock_worker.assert_called_once()
            assert multi_plan["src_two.txt"]["target_filename"] == "shared.txt"
            assert multi_plan["src_one.txt"]["target_filename"] == "shared_1.txt"
            assert multi_plan["src_one.txt"]["overwrite"] is False
            assert multi_plan["src_two.txt"]["overwrite"] is False
            assert multi_plan["src_one.txt"]["conflict_policy"] == "rename"
            assert multi_plan["src_two.txt"]["conflict_policy"] == "rename"

    # 2. Existing-disk collision with CONFLICT_POLICY="overwrite"
    dest_dir = tmp_path / "Existing"
    dest_dir.mkdir()
    existing_disk = dest_dir / "shared.txt"
    existing_disk.write_text("existing destination content")

    disk_plan = {
        "Existing": {
            "src_one.txt": {
                "__type__": "file",
                "filepath": str(f1),
                "relative_source": "src_one.txt",
                "target_filename": "shared.txt",
                "is_checked": True,
            }
        }
    }

    app_disk = AutoSorterTUI(
        settings=settings, base_dir=str(tmp_path), skip_wizard=True
    )
    app_disk.app_session = mock_session
    app_disk.plan = disk_plan

    async with app_disk.run_test(size=(100, 32)) as pilot:
        with mock.patch.object(app_disk, "run_execute_worker") as mock_worker_disk:
            app_disk.action_execute_sort()
            await settle_tui(app_disk, pilot)

            assert isinstance(app_disk.screen, InteractiveCollisionResolverModal)
            modal = app_disk.screen
            gid = modal.collision_groups[0]["group_id"]

            action_sel = modal.query_one(f"#select-action-{gid}", Select)
            disk_lbl = modal.query_one(f"#lbl-disk-{gid}", Label)
            incoming_lbl = modal.query_one(f"#lbl-item-{gid}-0", Label)
            warn_lbl = modal.query_one("#lbl-overwrite-warning", Label)

            # Preselected Overwrite: disk row does NOT claim Primary, no primary picker
            assert action_sel.value == "overwrite"
            assert "hidden" not in warn_lbl.classes
            assert len(modal.query(f"#select-original-{gid}")) == 0
            assert "[Existing on Disk]" in str(disk_lbl.render())
            assert "Primary" not in str(disk_lbl.render())
            assert "[Incoming]" in str(incoming_lbl.render())

            # Switch to Keep: disk row becomes [Existing on Disk - Primary]
            action_sel.value = "keep"
            await settle_tui(app_disk, pilot)
            assert "hidden" in warn_lbl.classes
            assert "[Existing on Disk - Primary]" in str(disk_lbl.render())

            # Switch to Rename: disk row stays [Existing on Disk - Primary]
            action_sel.value = "rename"
            await settle_tui(app_disk, pilot)
            assert "[Existing on Disk - Primary]" in str(disk_lbl.render())

            # Batch Apply to All -> Overwrite updates disk row back to [Existing on Disk]
            modal.query_one("#batch-action-select", Select).value = "overwrite"
            modal.query_one("#btn-apply-all", Button).press()
            await settle_tui(app_disk, pilot)
            assert "hidden" not in warn_lbl.classes
            assert "[Existing on Disk]" in str(disk_lbl.render())
            assert "Primary" not in str(disk_lbl.render())

            modal.action_confirm()
            await settle_tui(app_disk, pilot)
            mock_worker_disk.assert_called_once()
            assert disk_plan["Existing"]["src_one.txt"]["overwrite"] is True


@pytest.mark.anyio
async def test_collision_modal_multi_incoming_disk_overwrite_winner_selection(tmp_path):
    """Multi-incoming disk-collision groups mount #select-original-{gid} in overwrite winner mode and execute with the chosen winner."""
    from textual.widgets import Label

    from app.ui.modals.edit import InteractiveCollisionResolverModal
    from tests.conftest import settle_tui

    f_a = tmp_path / "incoming_a.pdf"
    f_b = tmp_path / "incoming_b.pdf"
    f_a.write_text("incoming A content")
    f_b.write_text("incoming B content")
    os.utime(f_a, (1_700_000_100, 1_700_000_100))
    os.utime(f_b, (1_700_000_200, 1_700_000_200))

    dest_dir = tmp_path / "Reports"
    dest_dir.mkdir()
    existing_disk = dest_dir / "report.pdf"
    existing_disk.write_text("existing report on disk")
    os.utime(existing_disk, (1_700_000_050, 1_700_000_050))

    plan = {
        "Reports": {
            "incoming_a.pdf": {
                "__type__": "file",
                "filepath": str(f_a),
                "relative_source": "incoming_a.pdf",
                "target_filename": "report.pdf",
                "is_checked": True,
            },
            "incoming_b.pdf": {
                "__type__": "file",
                "filepath": str(f_b),
                "relative_source": "incoming_b.pdf",
                "target_filename": "report.pdf",
                "is_checked": True,
            },
        }
    }

    settings = AppSettings()
    settings._settings_model.AI_CONSENT_GRANTED = True
    settings._settings_model.CONFLICT_POLICY = "overwrite"

    mock_session = mock.MagicMock()
    mock_session.session_id = "test-session-multi-disk-overwrite"
    mock_session.base_dir = str(tmp_path)

    app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path), skip_wizard=True)
    app.app_session = mock_session
    app.plan = plan

    announcements: list[str] = []

    def _record_announce(
        message: str, priority: str = "polite", help_url: str | None = None
    ) -> str:
        announcements.append(str(message))
        return str(message)

    async with app.run_test(size=(100, 32)) as pilot:
        with mock.patch.object(app, "run_execute_worker") as mock_worker:
            app.action_execute_sort()
            await settle_tui(app, pilot)

            assert isinstance(app.screen, InteractiveCollisionResolverModal)
            modal = app.screen
            gid = modal.collision_groups[0]["group_id"]

            action_sel = modal.query_one(f"#select-action-{gid}", Select)
            orig_sel = modal.query_one(f"#select-original-{gid}", Select)
            disk_lbl = modal.query_one(f"#lbl-disk-{gid}", Label)
            lbl0 = modal.query_one(f"#lbl-item-{gid}-0", Label)
            lbl1 = modal.query_one(f"#lbl-item-{gid}-1", Label)

            # Mounted with overwrite preselected: selector visible & enabled with overwrite metadata
            assert action_sel.value == "overwrite"
            assert orig_sel.disabled is False
            assert "hidden" not in orig_sel.classes
            option_labels = [str(label) for label, _ in orig_sel._options]
            assert all(lbl.startswith("Overwrite With:") for lbl in option_labels)
            assert "overwrite" in str(orig_sel.tooltip).lower()
            assert "report.pdf" in str(orig_sel.tooltip)
            assert "Overwrite winner" in str(getattr(orig_sel, "aria_label", ""))
            assert modal.selected_originals[gid] == str(f_a)
            assert modal._initial_originals[gid] == str(f_a)

            # Initial badges under overwrite: [Existing on Disk], [Overwrite Winner], [Auto-Renamed]
            assert "[Existing on Disk]" in str(disk_lbl.render())
            assert "Primary" not in str(disk_lbl.render())
            assert "[Overwrite Winner]" in str(lbl0.render())
            assert "[Auto-Renamed]" in str(lbl1.render())

            # Selecting incoming_b.pdf updates badges immediately and emits announcement
            with mock.patch.object(modal, "announce", side_effect=_record_announce):
                orig_sel.value = str(f_b)
                await settle_tui(app, pilot)

            assert "[Existing on Disk]" in str(disk_lbl.render())
            assert "Primary" not in str(disk_lbl.render())
            assert "[Auto-Renamed]" in str(lbl0.render())
            assert "[Overwrite Winner]" in str(lbl1.render())
            assert modal.primary_overrides.get(gid) == str(f_b)
            assert any(
                "Selected overwrite winner for collision target: incoming_b.pdf" in msg
                for msg in announcements
            )

            # Switching to non-overwrite actions hides & disables selector and restores [Incoming]
            for non_overwrite, disk_is_primary in (
                ("rename", True),
                ("keep", True),
                ("skip", False),
                ("keep_both", False),
            ):
                action_sel.value = non_overwrite
                await settle_tui(app, pilot)
                assert orig_sel.disabled is True
                assert "hidden" in orig_sel.classes
                assert "[Incoming]" in str(lbl0.render())
                assert "[Incoming]" in str(lbl1.render())
                if disk_is_primary:
                    assert "[Existing on Disk - Primary]" in str(disk_lbl.render())
                else:
                    assert "[Existing on Disk]" in str(disk_lbl.render())
                    assert "Primary" not in str(disk_lbl.render())

            # Switching back to overwrite restores selector and chosen winner badges
            action_sel.value = "overwrite"
            await settle_tui(app, pilot)
            assert orig_sel.disabled is False
            assert "hidden" not in orig_sel.classes
            assert orig_sel.value == str(f_b)
            assert "[Existing on Disk]" in str(disk_lbl.render())
            assert "Primary" not in str(disk_lbl.render())
            assert "[Auto-Renamed]" in str(lbl0.render())
            assert "[Overwrite Winner]" in str(lbl1.render())

            # Confirming passes primary_overrides and executes overwrite on incoming_b.pdf
            modal.action_confirm()
            await settle_tui(app, pilot)
            mock_worker.assert_called_once()
            assert plan["Reports"]["incoming_b.pdf"]["overwrite"] is True
            assert plan["Reports"]["incoming_b.pdf"]["allow_overwrite"] is True
            assert plan["Reports"]["incoming_b.pdf"]["conflict_policy"] == "overwrite"
            assert plan["Reports"]["incoming_b.pdf"]["target_filename"] == "report.pdf"
            assert plan["Reports"]["incoming_a.pdf"]["overwrite"] is False
            assert plan["Reports"]["incoming_a.pdf"]["allow_overwrite"] is False
            assert plan["Reports"]["incoming_a.pdf"]["conflict_policy"] == "rename"
            assert (
                plan["Reports"]["incoming_a.pdf"]["target_filename"] == "report_1.pdf"
            )


@pytest.mark.anyio
async def test_collision_modal_multi_incoming_disk_overwrite_batch_apply_and_viewports(
    tmp_path,
):
    """Batch Apply to All / Apply to Visible toggles multi-incoming disk overwrite selectors and fits compact/narrow viewports."""
    from textual.widgets import Button, Input, Label

    from app.ui.modals.edit import InteractiveCollisionResolverModal
    from tests.conftest import settle_tui

    groups = [
        {
            "group_id": "disk_multi_1",
            "target_filename": "report.pdf",
            "target_dir": str(tmp_path / "Reports"),
            "target_path": str(tmp_path / "Reports" / "report.pdf"),
            "existing_file_on_disk": True,
            "default_action": "rename",
            "items": [
                {
                    "node_key": "a.pdf",
                    "source_path": str(tmp_path / "a.pdf"),
                    "relative_source": "a.pdf",
                },
                {
                    "node_key": "b.pdf",
                    "source_path": str(tmp_path / "b.pdf"),
                    "relative_source": "b.pdf",
                },
            ],
        },
        {
            "group_id": "disk_multi_2",
            "target_filename": "budget.pdf",
            "target_dir": str(tmp_path / "Finance"),
            "target_path": str(tmp_path / "Finance" / "budget.pdf"),
            "existing_file_on_disk": True,
            "default_action": "rename",
            "items": [
                {
                    "node_key": "c.pdf",
                    "source_path": str(tmp_path / "c.pdf"),
                    "relative_source": "c.pdf",
                },
                {
                    "node_key": "d.pdf",
                    "source_path": str(tmp_path / "d.pdf"),
                    "relative_source": "d.pdf",
                },
            ],
        },
        {
            "group_id": "disk_single",
            "target_filename": "notes.txt",
            "target_dir": str(tmp_path / "Notes"),
            "target_path": str(tmp_path / "Notes" / "notes.txt"),
            "existing_file_on_disk": True,
            "default_action": "rename",
            "items": [
                {
                    "node_key": "n.txt",
                    "source_path": str(tmp_path / "n.txt"),
                    "relative_source": "n.txt",
                },
            ],
        },
    ]

    settings = AppSettings()
    settings._settings_model.AI_CONSENT_GRANTED = True
    app = AutoSorterTUI(settings=settings, base_dir=str(tmp_path), skip_wizard=True)
    dismissed: list[object] = []

    async with app.run_test(size=(80, 24)) as pilot:
        modal = InteractiveCollisionResolverModal(collision_groups=groups)
        await app.push_screen(modal, dismissed.append)
        await settle_tui(app, pilot)

        sel1 = modal.query_one("#select-original-disk_multi_1", Select)
        sel2 = modal.query_one("#select-original-disk_multi_2", Select)
        assert len(modal.query("#select-original-disk_single")) == 0
        assert sel1.disabled is True
        assert "hidden" in sel1.classes
        assert sel2.disabled is True
        assert "hidden" in sel2.classes

        # Apply to All -> overwrite reveals selectors and updates badges on multi-incoming groups
        modal.query_one("#batch-action-select", Select).value = "overwrite"
        modal.query_one("#btn-apply-all", Button).press()
        await settle_tui(app, pilot)

        assert sel1.disabled is False
        assert "hidden" not in sel1.classes
        assert sel2.disabled is False
        assert "hidden" not in sel2.classes
        assert len(modal.query("#select-original-disk_single")) == 0
        assert "[Overwrite Winner]" in str(
            modal.query_one("#lbl-item-disk_multi_1-0", Label).render()
        )
        assert "[Auto-Renamed]" in str(
            modal.query_one("#lbl-item-disk_multi_1-1", Label).render()
        )
        assert "[Overwrite Winner]" in str(
            modal.query_one("#lbl-item-disk_multi_2-0", Label).render()
        )
        assert "[Incoming]" in str(
            modal.query_one("#lbl-item-disk_single-0", Label).render()
        )

        # Pick non-default winner on group 1, then filter to group 1 and Apply to Visible -> rename
        sel1.value = str(tmp_path / "b.pdf")
        await settle_tui(app, pilot)
        assert modal.primary_overrides.get("disk_multi_1") == str(tmp_path / "b.pdf")

        modal.query_one("#group-filter-input", Input).value = "report.pdf"
        await settle_tui(app, pilot)
        modal.query_one("#batch-action-select", Select).value = "rename"
        modal.query_one("#btn-apply-all", Button).press()
        await settle_tui(app, pilot)

        # Group 1 reverted to rename (hidden selector + [Incoming]), Group 2 remains overwrite
        assert sel1.disabled is True
        assert "hidden" in sel1.classes
        assert "[Existing on Disk - Primary]" in str(
            modal.query_one("#lbl-disk-disk_multi_1", Label).render()
        )
        assert "[Incoming]" in str(
            modal.query_one("#lbl-item-disk_multi_1-0", Label).render()
        )
        assert sel2.disabled is False
        assert "hidden" not in sel2.classes

        # Confirming while group 1 is rename drops stale override from dismissed payload
        modal.action_confirm()
        await settle_tui(app, pilot)
        assert len(dismissed) == 1
        assert dismissed[0] == {
            "disk_multi_1": "rename",
            "disk_multi_2": "overwrite",
            "disk_single": "overwrite",
        }

    # Verify responsive geometry at compact (80x24) and narrow (58x24) with overwrite selector visible
    for viewport in ((80, 24), (58, 24)):
        app_geo = AutoSorterTUI(
            settings=settings, base_dir=str(tmp_path), skip_wizard=True
        )
        single_multi_group = [
            {
                **groups[0],
                "default_action": "overwrite",
            }
        ]
        async with app_geo.run_test(size=viewport) as pilot:
            geo_modal = InteractiveCollisionResolverModal(
                collision_groups=single_multi_group
            )
            await app_geo.push_screen(geo_modal)
            await settle_tui(app_geo, pilot)

            orig_sel = geo_modal.query_one("#select-original-disk_multi_1", Select)
            assert orig_sel.disabled is False
            assert "hidden" not in orig_sel.classes
            assert orig_sel.region.width > 0
            assert orig_sel.region.height > 0
            assert orig_sel.region.right <= viewport[0]


def test_verifier_disk_collision_overwrite_winner_and_stale_overrides(tmp_path):
    """VerificationEngine honors primary_overrides for disk collisions only under overwrite and ignores stale overrides otherwise."""
    f_a = tmp_path / "incoming_a.pdf"
    f_b = tmp_path / "incoming_b.pdf"
    f_a.write_text("content A")
    f_b.write_text("content B")

    dest_dir = tmp_path / "Reports"
    dest_dir.mkdir()
    existing = dest_dir / "report.pdf"
    existing.write_text("existing disk content")

    def _make_plan():
        return {
            "Reports": {
                "incoming_a.pdf": {
                    "__type__": "file",
                    "filepath": str(f_a),
                    "relative_source": "incoming_a.pdf",
                    "target_filename": "report.pdf",
                    "is_checked": True,
                },
                "incoming_b.pdf": {
                    "__type__": "file",
                    "filepath": str(f_b),
                    "relative_source": "incoming_b.pdf",
                    "target_filename": "report.pdf",
                    "is_checked": True,
                },
            }
        }

    # 1. Overwrite with explicit winner override -> incoming_b overwrites, incoming_a auto-renames
    plan_ow = _make_plan()
    groups = VerificationEngine.get_collision_groups(str(tmp_path), plan_ow)
    assert len(groups) == 1
    gid = groups[0]["group_id"]
    VerificationEngine.apply_deduplication_selections(
        str(tmp_path),
        plan_ow,
        {
            "actions": {gid: "overwrite"},
            "primary_overrides": {gid: str(f_b)},
        },
        groups=groups,
    )
    assert plan_ow["Reports"]["incoming_b.pdf"]["overwrite"] is True
    assert plan_ow["Reports"]["incoming_b.pdf"]["allow_overwrite"] is True
    assert plan_ow["Reports"]["incoming_b.pdf"]["conflict_policy"] == "overwrite"
    assert plan_ow["Reports"]["incoming_b.pdf"]["target_filename"] == "report.pdf"
    assert plan_ow["Reports"]["incoming_a.pdf"]["overwrite"] is False
    assert plan_ow["Reports"]["incoming_a.pdf"]["allow_overwrite"] is False
    assert plan_ow["Reports"]["incoming_a.pdf"]["conflict_policy"] == "rename"
    assert plan_ow["Reports"]["incoming_a.pdf"]["target_filename"] == "report_1.pdf"

    # 2. Overwrite with invalid override -> falls back to index 0 (incoming_a)
    plan_fallback = _make_plan()
    VerificationEngine.apply_deduplication_selections(
        str(tmp_path),
        plan_fallback,
        {
            "actions": {gid: "overwrite"},
            "primary_overrides": {gid: str(tmp_path / "nonexistent.pdf")},
        },
        groups=groups,
    )
    assert plan_fallback["Reports"]["incoming_a.pdf"]["overwrite"] is True
    assert plan_fallback["Reports"]["incoming_a.pdf"]["allow_overwrite"] is True
    assert plan_fallback["Reports"]["incoming_a.pdf"]["conflict_policy"] == "overwrite"
    assert plan_fallback["Reports"]["incoming_b.pdf"]["overwrite"] is False
    assert plan_fallback["Reports"]["incoming_b.pdf"]["allow_overwrite"] is False
    assert plan_fallback["Reports"]["incoming_b.pdf"]["conflict_policy"] == "rename"
    assert (
        plan_fallback["Reports"]["incoming_b.pdf"]["target_filename"] == "report_1.pdf"
    )

    # 3. Rename with stale override -> disk remains primary, both incoming files auto-renamed
    plan_rename = _make_plan()
    VerificationEngine.apply_deduplication_selections(
        str(tmp_path),
        plan_rename,
        {
            "actions": {gid: "rename"},
            "primary_overrides": {gid: str(f_b)},
        },
        groups=groups,
    )
    assert plan_rename["Reports"]["incoming_a.pdf"]["overwrite"] is False
    assert plan_rename["Reports"]["incoming_b.pdf"]["overwrite"] is False
    assert plan_rename["Reports"]["incoming_a.pdf"]["target_filename"] == "report_1.pdf"
    assert plan_rename["Reports"]["incoming_b.pdf"]["target_filename"] == "report_2.pdf"

    # 4. Keep with stale override -> disk remains primary, both incoming files skipped
    plan_keep = _make_plan()
    VerificationEngine.apply_deduplication_selections(
        str(tmp_path),
        plan_keep,
        {
            "actions": {gid: "keep"},
            "primary_overrides": {gid: str(f_b)},
        },
        groups=groups,
    )
    assert plan_keep["Reports"]["incoming_a.pdf"]["is_excluded"] is True
    assert plan_keep["Reports"]["incoming_b.pdf"]["is_excluded"] is True
    assert plan_keep["Reports"]["incoming_a.pdf"]["status"] == "Skipped"
    assert plan_keep["Reports"]["incoming_b.pdf"]["status"] == "Skipped"

    # 5. Disk-backed duplicate cluster with stale override under stage/trash -> disk remains primary
    for dup_action in ("stage", "trash"):
        plan_dup = _make_plan()
        dup_groups = [
            {
                **groups[0],
                "group_id": "dup_disk_1",
                "group_kind": "duplicate",
                "primary_source_path": str(existing),
            }
        ]
        VerificationEngine.apply_deduplication_selections(
            str(tmp_path),
            plan_dup,
            {
                "actions": {"dup_disk_1": dup_action},
                "primary_overrides": {"dup_disk_1": str(f_b)},
            },
            groups=dup_groups,
        )
        for key in ("incoming_a.pdf", "incoming_b.pdf"):
            assert plan_dup["Reports"][key]["is_duplicate"] is True
            assert plan_dup["Reports"][key]["is_duplicate_primary"] is False
            assert plan_dup["Reports"][key]["duplicate_of"] == str(existing)
            assert plan_dup["Reports"][key]["duplicate_action"] == dup_action
