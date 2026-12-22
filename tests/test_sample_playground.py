"""Tests for Interactive Onboarding Sample Playground Modal & Live Rule Simulation Engine."""

import asyncio
import os
import time

import pytest
from textual.widgets import Button, Checkbox, DataTable, OptionList, Static

from app.config import AppSettings
from app.core.sample_corpus import (
    SAMPLE_DATASET_DIRNAME,
    get_sample_corpus_items,
    resolve_sample_dataset_dir,
    simulate_corpus_classification,
)
from app.ui.modals.sample_playground import SamplePlaygroundModal
from app.ui.modals.wizard import WizardModal
from app.ui.tui import AutoSorterTUI

pytestmark = pytest.mark.xdist_group(name="tui_onboarding_models")


async def _wait_for_playground_mounted(
    app: AutoSorterTUI, pilot, *, max_steps: int = 60
) -> SamplePlaygroundModal:
    """Wait until SamplePlaygroundModal is active and its DOM widgets are mounted."""
    for _ in range(max_steps):
        await pilot.pause(0.05)
        if (
            isinstance(app.screen, SamplePlaygroundModal)
            and app.screen.query("#chk-playground-stage-disabled")
            and app.screen.query("#btn-commit-playground")
        ):
            return app.screen
    assert isinstance(app.screen, SamplePlaygroundModal)
    return app.screen


def test_get_sample_corpus_items():
    """Verify get_sample_corpus_items returns in-memory sample files covering all starter packs."""
    items = get_sample_corpus_items()
    assert isinstance(items, dict)
    assert len(items) == 11
    assert "demo_finance.txt" in items
    assert "demo_tech.txt" in items
    assert "demo_health.txt" in items
    assert "demo_legal.txt" in items
    assert "demo_personal.txt" in items
    assert "demo_hr.txt" in items
    assert "demo_downloads_audio.txt" in items
    assert "demo_dev_release.patch" in items
    assert "Screenshot_2026-02-14.txt" in items
    assert "demo_setup_bundle.txt" in items
    assert "empty.txt" in items
    assert "finance" in items["demo_finance.txt"].lower()


def test_simulate_corpus_classification_performance_and_accuracy():
    """Verify simulate_corpus_classification executes in <50ms per doc and reflects template pack rules."""
    settings = AppSettings()

    start_time = time.perf_counter()
    preds = simulate_corpus_classification(
        selected_packs=["financial_tax", "medical_health"],
        settings=settings,
    )
    elapsed_ms = (time.perf_counter() - start_time) * 1000

    # Metric 2: Live rule simulation executes in under 50ms per document
    assert elapsed_ms < 50.0

    assert len(preds) == 11
    assert "demo_finance.txt" in preds
    assert "demo_tech.txt" in preds
    assert "demo_health.txt" in preds
    assert "demo_legal.txt" in preds
    assert "demo_personal.txt" in preds
    assert "demo_hr.txt" in preds
    assert "demo_downloads_audio.txt" in preds
    assert "demo_dev_release.patch" in preds
    assert "Screenshot_2026-02-14.txt" in preds
    assert "demo_setup_bundle.txt" in preds
    assert "empty.txt" in preds

    # Check predictions structure
    fin_pred = preds["demo_finance.txt"]
    assert "filename" in fin_pred
    assert "category" in fin_pred
    assert "target_path" in fin_pred
    assert "confidence" in fin_pred
    assert "matched_rule" in fin_pred


def test_sample_playground_modal_ui_and_commit(tmp_path):
    """Verify SamplePlaygroundModal renders preview, toggles packs, and commits files to workspace disk."""

    async def _test():
        settings = AppSettings()
        target_workspace = str(tmp_path / "playground_workspace")
        os.makedirs(target_workspace, exist_ok=True)

        app = AutoSorterTUI(
            settings=settings, base_dir=target_workspace, skip_wizard=True
        )
        async with app.run_test() as pilot:
            modal = SamplePlaygroundModal(settings, target_dir=target_workspace)
            app.push_screen(modal)
            await pilot.pause(0.05)

            # Audit a11y compliance
            audit_res = modal.audit_a11y_compliance()
            assert audit_res["compliant"] is True
            assert audit_res["violations_count"] == 0

            # Verify document list displays all items
            doc_list = modal.query_one("#playground-doc-list", OptionList)
            assert doc_list.option_count == 11

            # Verify doc preview box displays initial content
            preview = modal.query_one("#playground-doc-preview", Static)
            assert "finance" in str(preview.render()).lower()

            # Verify prediction matrix table is populated
            matrix = modal.query_one("#playground-prediction-matrix", DataTable)
            assert matrix.row_count == 11

            # Verify clustering explanation note is displayed
            clustering_note = modal.query_one("#playground-clustering-note", Static)
            clustering_text = str(clustering_note.render())
            assert "Auto-Clustered" in clustering_text
            assert "TF-IDF" in clustering_text

            # Toggle a starter pack checkbox
            chk_med = modal.query_one("#chk-playground-pack-medical_health", Checkbox)
            chk_med.value = not chk_med.value
            await pilot.pause(0.05)

            # Ensure files are NOT created on disk prior to explicit commit (Guardrail 1)
            assert not os.path.exists(
                os.path.join(target_workspace, "demo_finance.txt")
            )

            # Press Commit Sandbox to Workspace button
            btn_commit = modal.query_one("#btn-commit-playground", Button)
            btn_commit.press()
            await pilot.pause(0.1)

            # Verify files exist on disk after commit
            assert os.path.exists(os.path.join(target_workspace, "demo_finance.txt"))
            assert os.path.exists(os.path.join(target_workspace, "demo_tech.txt"))

    asyncio.run(_test())


def test_each_builtin_starter_pack_changes_playground_prediction_row(tmp_path):
    """Toggling each of the six built-in starter packs updates at least one row in the prediction table."""
    from app.core.rule_templates import get_starter_templates

    async def _test():
        settings = AppSettings(filepath=str(tmp_path / "settings.json"))
        workspace = str(tmp_path / "starter_packs_ws")
        os.makedirs(workspace, exist_ok=True)

        app = AutoSorterTUI(settings=settings, base_dir=workspace, skip_wizard=True)
        async with app.run_test() as pilot:
            modal = SamplePlaygroundModal(
                settings,
                target_dir=workspace,
                initial_selected_packs=[],
            )
            app.push_screen(modal)
            await pilot.pause(0.05)

            matrix = modal.query_one("#playground-prediction-matrix", DataTable)

            def _snapshot_rows() -> list[tuple[str, ...]]:
                return [
                    tuple(str(cell) for cell in matrix.get_row_at(idx))
                    for idx in range(matrix.row_count)
                ]

            baseline_rows = _snapshot_rows()
            builtin_packs = [t.id for t in get_starter_templates()]
            assert len(builtin_packs) == 10

            for pack_id in builtin_packs:
                chk = modal.query_one(f"#chk-playground-pack-{pack_id}", Checkbox)
                chk.value = True
                await pilot.pause(0.05)
                toggled_rows = _snapshot_rows()
                assert toggled_rows != baseline_rows, (
                    f"Toggling starter pack '{pack_id}' did not change any prediction row"
                )
                chk.value = False
                await pilot.pause(0.05)
                assert _snapshot_rows() == baseline_rows

    asyncio.run(_test())


def test_sample_playground_syncs_packs_and_folder_with_wizard_without_stale_overwrite(
    tmp_path,
):
    """Committing in SamplePlaygroundModal synchronizes folder and starter packs back to WizardModal."""
    from textual.widgets import Input

    async def _test():
        settings = AppSettings(filepath=str(tmp_path / "settings.json"))
        initial_ws = str(tmp_path / "initial_ws")
        chosen_ws = str(tmp_path / "custom_playground_ws")
        os.makedirs(initial_ws, exist_ok=True)

        app = AutoSorterTUI(settings=settings, base_dir=initial_ws, skip_wizard=True)
        async with app.run_test() as pilot:
            wizard = WizardModal(settings)
            app.push_screen(wizard)
            await pilot.pause(0.05)

            # Set target folder in wizard and launch playground
            wizard.query_one("#input-dir", Input).value = chosen_ws
            wizard.query_one("#btn-open-playground", Button).press()
            pg = await _wait_for_playground_mounted(app, pilot)
            pg.query_one("#chk-playground-pack-legal_contracts", Checkbox).value = True
            pg.query_one("#chk-playground-pack-office_hr", Checkbox).value = True
            await pilot.pause(0.05)

            pg.query_one("#btn-commit-playground", Button).press()
            await pilot.pause(0.1)

            # Back on WizardModal: verify starter packs, staging mode, and folder were synced
            assert isinstance(app.screen, WizardModal)
            assert wizard.query_one("#input-dir", Input).value == os.path.abspath(
                chosen_ws
            )
            assert (
                wizard.query_one("#chk-template-legal_contracts", Checkbox).value
                is True
            )
            assert wizard.query_one("#chk-template-office_hr", Checkbox).value is True
            assert (
                wizard.query_one("#chk-wizard-stage-disabled", Checkbox).value is False
            )

            # Finishing wizard afterward must NOT overwrite playground rules or folder with stale values
            wizard.query_one("#btn-finish", Button).press()
            await pilot.pause(0.1)

            assert app.base_dir == os.path.abspath(chosen_ws)
            scoped = settings.for_folder(app.base_dir)
            active_targets = set(scoped.KEYWORD_RULES.values())
            assert "Legal/Contracts" in active_targets
            assert "HR/Resumes" in active_targets

    asyncio.run(_test())


def test_wizard_modal_playground_button(tmp_path):
    """Verify WizardModal displays interactive playground action button and opens modal."""

    async def _test():
        settings = AppSettings()
        workspace = str(tmp_path / "wizard_workspace")
        os.makedirs(workspace, exist_ok=True)

        app = AutoSorterTUI(settings=settings, base_dir=workspace)
        async with app.run_test() as pilot:
            modal = WizardModal(settings)
            app.push_screen(modal)
            await pilot.pause(0.05)

            btn_pg = modal.query_one("#btn-open-playground", Button)
            assert btn_pg is not None
            btn_pg.press()
            await pilot.pause(0.1)

            # Current active screen should now be SamplePlaygroundModal
            assert isinstance(app.screen, SamplePlaygroundModal)

    asyncio.run(_test())


def test_tui_shortcut_g_launches_playground(tmp_path):
    """Verify pressing [G] key in TUI opens SamplePlaygroundModal instead of silently writing files."""

    async def _test():
        settings = AppSettings()
        workspace = str(tmp_path / "tui_g_workspace")
        os.makedirs(workspace, exist_ok=True)

        app = AutoSorterTUI(settings=settings, base_dir=workspace, skip_wizard=True)
        async with app.run_test() as pilot:
            await pilot.pause(0.05)

            # Press 'g' shortcut
            await pilot.press("g")
            await pilot.pause(0.1)

            # Active screen should be SamplePlaygroundModal
            assert isinstance(app.screen, SamplePlaygroundModal)

    asyncio.run(_test())


def test_simulate_corpus_classification_stage_disabled_flag():
    """Verify simulate_corpus_classification returns staged vs active rule state per document."""
    settings = AppSettings()
    settings.KEYWORD_RULES = {}
    settings.POLICIES = []

    staged = simulate_corpus_classification(
        selected_packs=["financial_tax"],
        settings=settings,
        stage_disabled=True,
    )
    active = simulate_corpus_classification(
        selected_packs=["financial_tax"],
        settings=settings,
        stage_disabled=False,
    )

    assert staged["demo_finance.txt"]["from_selected_pack"] is True
    assert staged["demo_finance.txt"]["staged_disabled"] is True
    assert staged["demo_finance.txt"]["rule_state"] == "staged"

    assert active["demo_finance.txt"]["from_selected_pack"] is True
    assert active["demo_finance.txt"]["staged_disabled"] is False
    assert active["demo_finance.txt"]["rule_state"] == "active"

    # Unmatched non-empty and empty docs are not marked staged or active
    assert staged["demo_tech.txt"]["from_selected_pack"] is False
    assert staged["demo_tech.txt"]["staged_disabled"] is False
    assert staged["demo_tech.txt"]["category"] == "Auto-Clustered"
    assert staged["demo_tech.txt"]["target_path"] == "Auto-Clustered/demo_tech.txt"
    assert staged["demo_tech.txt"]["confidence"] == 0.0
    assert staged["demo_tech.txt"]["matched_rule"] == "Clustering (on scan)"
    assert staged["demo_tech.txt"]["rule_state"] == "none"

    assert staged["empty.txt"]["category"] == "Miscellaneous"
    assert staged["empty.txt"]["target_path"] == "Miscellaneous/empty.txt"
    assert staged["empty.txt"]["confidence"] == 0.0
    assert staged["empty.txt"]["matched_rule"] == "Fallback (empty)"
    assert staged["empty.txt"]["rule_state"] == "none"
    assert staged["empty.txt"]["staged_disabled"] is False


def test_simulate_corpus_classification_truthful_unmatched_and_no_semantic_heuristics():
    """Verify simulate_corpus_classification never fabricates Semantic (...) paths for unmatched files."""
    empty_preds = simulate_corpus_classification(selected_packs=[])
    assert len(empty_preds) == 11
    for fn, pred in empty_preds.items():
        assert not str(pred["matched_rule"]).startswith("Semantic (")
        if fn == "empty.txt":
            assert pred["category"] == "Miscellaneous"
            assert pred["target_path"] == "Miscellaneous/empty.txt"
            assert pred["confidence"] == 0.0
            assert pred["matched_rule"] == "Fallback (empty)"
            assert pred["rule_state"] == "none"
        else:
            assert pred["category"] == "Auto-Clustered"
            assert pred["target_path"] == f"Auto-Clustered/{fn}"
            assert pred["confidence"] == 0.0
            assert pred["matched_rule"] == "Clustering (on scan)"
            assert pred["rule_state"] == "none"

    default_preds = simulate_corpus_classification(
        selected_packs=["financial_tax", "personal_admin"]
    )
    assert default_preds["demo_finance.txt"]["from_selected_pack"] is True
    assert default_preds["demo_finance.txt"]["confidence"] > 0.0
    assert default_preds["demo_personal.txt"]["from_selected_pack"] is True
    assert default_preds["demo_personal.txt"]["confidence"] > 0.0

    for fn, pred in default_preds.items():
        assert not str(pred["matched_rule"]).startswith("Semantic (")
        assert not str(pred["target_path"]).startswith("Technology/Notes")
        assert not str(pred["target_path"]).startswith("Medical/Records")

    assert default_preds["demo_tech.txt"]["category"] == "Auto-Clustered"
    assert default_preds["demo_tech.txt"]["matched_rule"] == "Clustering (on scan)"
    assert default_preds["demo_health.txt"]["category"] == "Auto-Clustered"
    assert default_preds["demo_health.txt"]["matched_rule"] == "Clustering (on scan)"


def test_sample_playground_stage_disabled_toggle_updates_matrix_and_note(tmp_path):
    """Toggling #chk-playground-stage-disabled immediately updates [Staged] indicators and note."""

    async def _test():
        settings = AppSettings(filepath=str(tmp_path / "settings.json"))
        settings.KEYWORD_RULES = {}
        settings.POLICIES = []
        workspace = str(tmp_path / "stage_toggle_ws")
        os.makedirs(workspace, exist_ok=True)

        app = AutoSorterTUI(settings=settings, base_dir=workspace, skip_wizard=True)
        async with app.run_test() as pilot:
            modal = SamplePlaygroundModal(
                settings,
                target_dir=workspace,
                initial_selected_packs=["financial_tax"],
            )
            app.push_screen(modal)
            await pilot.pause(0.05)

            matrix = modal.query_one("#playground-prediction-matrix", DataTable)
            note = modal.query_one("#playground-stage-note", Static)
            chk_stage = modal.query_one("#chk-playground-stage-disabled", Checkbox)

            def _finance_rule_cell() -> str:
                row = matrix.get_row("demo_finance.txt")
                return str(row[-1])

            assert chk_stage.value is True
            assert note.display is True
            assert "Active Rule Manager" in str(note.render())
            assert _finance_rule_cell().startswith("[Staged] ")

            # Uncheck staging -> matrix switches immediately to active preview and note hides
            chk_stage.value = False
            await pilot.pause(0.05)
            assert note.display is False
            assert not _finance_rule_cell().startswith("[Staged] ")

            # Re-check staging -> [Staged] indicator and note return immediately
            chk_stage.value = True
            await pilot.pause(0.05)
            assert note.display is True
            assert _finance_rule_cell().startswith("[Staged] ")

    asyncio.run(_test())


@pytest.mark.parametrize(
    "failure_target",
    ["generate_sample_corpus", "apply_starter_templates", "settings_save"],
)
def test_sample_playground_commit_errors_keep_modal_open_and_skip_scan(
    tmp_path, monkeypatch, failure_target
):
    """Commit failures show inline error and toast, keep SamplePlaygroundModal open, and skip scan."""
    from unittest.mock import patch

    async def _test():
        settings = AppSettings(filepath=str(tmp_path / "settings.json"))
        initial_ws = str(tmp_path / "initial_ws")
        target_ws = str(tmp_path / "target_ws")
        os.makedirs(initial_ws, exist_ok=True)
        os.makedirs(target_ws, exist_ok=True)

        app = AutoSorterTUI(settings=settings, base_dir=initial_ws, skip_wizard=True)
        scan_called: list[bool] = []
        toasts: list[tuple[str, str]] = []

        def _fake_notify(message: str, **kwargs):
            toasts.append((str(message), str(kwargs.get("severity", "information"))))

        if failure_target == "generate_sample_corpus":
            monkeypatch.setattr(
                "app.core.sample_corpus.generate_sample_corpus",
                lambda *a, **kw: (_ for _ in ()).throw(
                    PermissionError("Disk write denied")
                ),
            )
        elif failure_target == "apply_starter_templates":
            monkeypatch.setattr(
                "app.core.rule_templates.apply_starter_templates",
                lambda *a, **kw: (_ for _ in ()).throw(
                    RuntimeError("Template apply failed")
                ),
            )
        elif failure_target == "settings_save":
            monkeypatch.setattr(AppSettings, "_trigger_save", lambda self: None)
            monkeypatch.setattr(
                AppSettings,
                "_save",
                lambda self: (_ for _ in ()).throw(OSError("Settings write failed")),
            )

        async with app.run_test() as pilot:
            with (
                patch.object(
                    app,
                    "action_scan_directory",
                    side_effect=lambda: scan_called.append(True),
                ),
                patch.object(app, "notify", side_effect=_fake_notify),
            ):
                modal = SamplePlaygroundModal(
                    settings,
                    target_dir=target_ws,
                    initial_selected_packs=["financial_tax"],
                )
                app.push_screen(modal)
                await pilot.pause(0.05)

                modal.query_one("#btn-commit-playground", Button).press()
                await pilot.pause(0.1)

                assert isinstance(app.screen, SamplePlaygroundModal)
                err_banner = modal.query_one("#lbl-error", Static)
                assert err_banner.display is True
                assert "Failed to commit sample workspace" in str(err_banner.render())
                assert any(sev == "error" for _, sev in toasts)
                assert app.base_dir == initial_ws
                assert len(scan_called) == 0

    asyncio.run(_test())


def test_resolve_sample_dataset_dir_cases(tmp_path, monkeypatch):
    """Verify resolve_sample_dataset_dir isolates non-empty folders and preserves special paths."""
    from app.demo import get_demo_workspace_dir

    empty_dir = tmp_path / "empty_dir"
    empty_dir.mkdir()
    assert resolve_sample_dataset_dir(str(empty_dir)) == str(empty_dir)

    missing_dir = tmp_path / "does_not_exist"
    assert resolve_sample_dataset_dir(str(missing_dir)) == str(missing_dir)

    non_empty_dir = tmp_path / "user_docs"
    non_empty_dir.mkdir()
    (non_empty_dir / "existing.txt").write_text("keep me", encoding="utf-8")
    assert resolve_sample_dataset_dir(str(non_empty_dir)) == os.path.join(
        str(non_empty_dir), SAMPLE_DATASET_DIRNAME
    )

    sample_dir = non_empty_dir / SAMPLE_DATASET_DIRNAME
    sample_dir.mkdir()
    (sample_dir / "demo_finance.txt").write_text("sample", encoding="utf-8")
    assert resolve_sample_dataset_dir(str(sample_dir)) == str(sample_dir)

    legacy_demo_dir = tmp_path / "sandbox" / "demo_workspace"
    legacy_demo_dir.mkdir(parents=True)
    (legacy_demo_dir / "existing.txt").write_text("demo", encoding="utf-8")
    assert resolve_sample_dataset_dir(str(legacy_demo_dir)) == str(legacy_demo_dir)

    app_dir = tmp_path / "app_state"
    monkeypatch.setenv("AUTOSORTER_APP_DIR", str(app_dir))
    app_demo_dir = get_demo_workspace_dir()
    app_demo_dir.mkdir(parents=True)
    (app_demo_dir / "existing.txt").write_text("app demo", encoding="utf-8")
    assert resolve_sample_dataset_dir(str(app_demo_dir)) == str(app_demo_dir)


def test_sample_playground_commit_isolates_non_empty_folder_and_reuses_existing(
    tmp_path,
):
    """Committing from a non-empty folder isolates sample files into sortify-sample-dataset."""
    from textual.widgets import Input

    async def _test():
        settings = AppSettings(filepath=str(tmp_path / "settings.json"))
        user_dir = tmp_path / "user_folder"
        user_dir.mkdir()
        existing_file = user_dir / "personal_notes.txt"
        existing_file.write_text("important user content", encoding="utf-8")

        app = AutoSorterTUI(settings=settings, base_dir=str(user_dir), skip_wizard=True)
        async with app.run_test() as pilot:
            wizard = WizardModal(settings, current_dir=str(user_dir))
            app.push_screen(wizard)
            await pilot.pause(0.05)

            wizard.query_one("#input-dir", Input).value = str(user_dir)
            wizard.query_one("#btn-open-playground", Button).press()
            pg = await _wait_for_playground_mounted(app, pilot)
            pg.query_one("#btn-commit-playground", Button).press()
            await pilot.pause(0.1)

            expected_sample_dir = os.path.abspath(
                os.path.join(str(user_dir), SAMPLE_DATASET_DIRNAME)
            )
            # Sample files must NOT be written into the user's non-empty root
            assert not (user_dir / "demo_finance.txt").exists()
            assert existing_file.read_text(encoding="utf-8") == "important user content"
            # Sample files live inside sortify-sample-dataset and wizard/app sync to it
            assert os.path.exists(os.path.join(expected_sample_dir, "demo_finance.txt"))
            assert app.base_dir == expected_sample_dir
            assert isinstance(app.screen, WizardModal)
            assert wizard.query_one("#input-dir", Input).value == expected_sample_dir

            # Re-committing against the same non-empty folder reuses existing sample folder safely
            wizard.query_one("#input-dir", Input).value = str(user_dir)
            wizard.query_one("#btn-open-playground", Button).press()
            pg = await _wait_for_playground_mounted(app, pilot)
            pg.query_one("#btn-commit-playground", Button).press()
            await pilot.pause(0.1)
            assert app.base_dir == expected_sample_dir
            assert not (user_dir / "demo_finance.txt").exists()

    asyncio.run(_test())


@pytest.mark.parametrize("stage_disabled", [False, True])
def test_wizard_playground_preserves_staging_state(tmp_path, stage_disabled):
    """Opening SamplePlaygroundModal from WizardModal preserves stage_disabled=False and True."""

    async def _test():
        settings = AppSettings(filepath=str(tmp_path / "settings.json"))
        workspace = tmp_path / f"stage_{stage_disabled}_ws"
        workspace.mkdir()

        app = AutoSorterTUI(
            settings=settings, base_dir=str(workspace), skip_wizard=True
        )
        async with app.run_test() as pilot:
            wizard = WizardModal(settings, current_dir=str(workspace))
            app.push_screen(wizard)
            await pilot.pause(0.05)

            wizard.query_one(
                "#chk-wizard-stage-disabled", Checkbox
            ).value = stage_disabled
            await pilot.pause(0.05)

            wizard.query_one("#btn-open-playground", Button).press()
            pg = await _wait_for_playground_mounted(app, pilot)
            assert (
                pg.query_one("#chk-playground-stage-disabled", Checkbox).value
                is stage_disabled
            )

            # Toggling a pack syncs back without flipping wizard staging state
            pg.query_one("#chk-playground-pack-legal_contracts", Checkbox).value = True
            await pilot.pause(0.05)
            await pilot.press("escape")
            await pilot.pause(0.1)

            assert isinstance(app.screen, WizardModal)
            assert (
                wizard.query_one("#chk-wizard-stage-disabled", Checkbox).value
                is stage_disabled
            )

    asyncio.run(_test())


def test_wizard_clean_profile_loads_default_playground_packs_and_escape_leaves_wizard_clean(
    tmp_path,
):
    """Clean wizard profile opens playground with default preview packs; Escape makes no changes."""

    async def _test():
        settings = AppSettings(filepath=str(tmp_path / "settings.json"))
        workspace = tmp_path / "clean_wizard_ws"
        workspace.mkdir()

        app = AutoSorterTUI(
            settings=settings, base_dir=str(workspace), skip_wizard=True
        )
        async with app.run_test() as pilot:
            wizard = WizardModal(settings, current_dir=str(workspace))
            app.push_screen(wizard)
            await pilot.pause(0.05)

            assert wizard._get_selected_pack_ids() == []

            wizard.query_one("#btn-open-playground", Button).press()
            pg = await _wait_for_playground_mounted(app, pilot)
            assert set(pg._get_selected_pack_ids()) == {
                "financial_tax",
                "personal_admin",
            }
            assert (
                pg.query_one("#chk-playground-stage-disabled", Checkbox).value is False
            )

            # Closing with Escape without toggling or committing leaves wizard clean and writes no files
            await pilot.press("escape")
            await pilot.pause(0.1)

            assert isinstance(app.screen, WizardModal)
            assert wizard._get_selected_pack_ids() == []
            assert list(workspace.iterdir()) == []

    asyncio.run(_test())
