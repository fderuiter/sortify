"""Interactive Onboarding Sample Playground Modal with Live Rule Matrix."""

import contextlib
import logging
import os
from collections.abc import Callable
from typing import Any

from textual import on
from textual.app import AppError, ComposeResult, ScreenError
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.css.query import NoMatches, QueryError
from textual.widgets import Button, Checkbox, DataTable, Label, OptionList, Static
from textual.widgets.option_list import Option

from app.core.exceptions import SortifyBaseError
from app.core.rule_templates import get_starter_templates
from app.core.sample_corpus import (
    commit_sample_workspace,
    get_sample_corpus_items,
    resolve_sample_dataset_dir,
    simulate_corpus_classification,
)
from app.ui.heading import Heading
from app.ui.layout import ModalActionBar, ModalBox, ResponsiveModalScreen

logger = logging.getLogger(__name__)


class SamplePlaygroundModal(ResponsiveModalScreen[None]):
    """Modal screen for interactive onboarding sample playground with live rule simulation."""

    BINDINGS = [
        Binding("escape", "cancel", "Close playground", show=True),
        Binding("question_mark", "open_help_overlay(True)", "Help", show=False),
        Binding("f1", "open_help_overlay(False)", "Help", show=False),
    ]

    MODAL_CSS = """
    .modal-box {
        width: 92%;
        max-width: 100;
        min-width: 40;
        max-height: 92%;
    }
    .field-label {
        margin-top: 1;
        color: $text;
        text-style: bold;
    }
    .playground-panes {
        width: 100%;
        height: auto;
        min-height: 12;
        margin-top: 1;
        margin-bottom: 1;
    }
    .left-pane {
        width: 45%;
        height: auto;
        padding-right: 1;
    }
    .right-pane {
        width: 55%;
        height: auto;
        padding-left: 1;
    }
    #playground-doc-list {
        height: 8;
        min-height: 5;
        border: solid $accent;
        margin-bottom: 1;
    }
    #playground-doc-preview {
        height: 6;
        min-height: 4;
        border: solid $primary;
        padding: 0 1;
        background: $surface;
        overflow-y: auto;
    }
    #playground-prediction-matrix {
        height: 10;
        min-height: 7;
        border: solid $accent;
        margin-top: 1;
        margin-bottom: 1;
    }
    .stage-note {
        color: $warning;
        height: auto;
        margin-bottom: 1;
    }
    .clustering-note {
        color: $text-muted;
        height: auto;
        margin-bottom: 1;
    }
    .error-banner {
        color: $error;
        text-style: bold;
        height: auto;
        margin-bottom: 1;
    }
    .button-row {
        min-height: 3;
    }
    .button-row Button {
        margin-left: 1;
    }
    Button:focus, Checkbox:focus, OptionList:focus, DataTable:focus {
        border: heavy $accent;
        text-style: bold;
    }
    SamplePlaygroundModal {
        &.compact .field-label {
            margin-top: 0;
        }
        &.compact .playground-panes {
            margin-top: 0;
            margin-bottom: 0;
            min-height: 0;
        }
        &.narrow .playground-panes {
            layout: vertical;
        }
        &.narrow .left-pane, &.narrow .right-pane {
            width: 100%;
            padding: 0;
        }
        &.compact #playground-doc-list {
            height: 6;
            margin-bottom: 0;
        }
        &.compact #playground-doc-preview {
            height: 4;
            min-height: 3;
        }
        &.compact #playground-prediction-matrix {
            height: 6;
            min-height: 6;
            margin-top: 0;
            margin-bottom: 0;
        }
        &.compact .stage-note, &.compact .clustering-note, &.compact .error-banner {
            margin-bottom: 0;
        }
        &.narrow .button-row Button {
            margin-left: 0;
            min-width: 0;
            padding: 0 1;
        }
    }
    """

    def __init__(
        self,
        settings: Any,
        target_dir: str | None = None,
        initial_selected_packs: list[str] | None = None,
        on_sync: Callable[[dict[str, Any]], None] | None = None,
        initial_stage_disabled: bool = True,
    ):
        super().__init__()
        self.settings = settings
        self.target_dir = target_dir or getattr(self.app, "base_dir", "") or os.getcwd()
        self.sample_items = get_sample_corpus_items()
        self.selected_file: str = "demo_finance.txt"
        self._predictions: dict[str, dict[str, Any]] = {}
        self._initial_selected_packs = (
            list(initial_selected_packs)
            if initial_selected_packs is not None
            else ["financial_tax", "personal_admin"]
        )
        self._initial_stage_disabled = bool(initial_stage_disabled)
        self._on_sync = on_sync
        self._last_simulation_state: tuple[tuple[str, ...], bool] | None = None

    @staticmethod
    def _ensure_matrix_columns(matrix: DataTable) -> None:
        """Configure prediction matrix columns idempotently."""
        matrix.cursor_type = "row"
        if not matrix.columns:
            matrix.add_column("Document", key="doc")
            matrix.add_column("Category", key="cat")
            matrix.add_column("Target Path", key="target")
            matrix.add_column("Confidence", key="conf")
            matrix.add_column("Matched Rule", key="rule")

    @staticmethod
    def _format_stage_note_text(stage_disabled: bool) -> str:
        """Return inline explanation text for staged-disabled rule preview mode."""
        if stage_disabled:
            return (
                "Note: [Staged] pack matches start disabled on commit. "
                "Enable them later in Active Rule Manager."
            )
        return ""

    def _update_stage_note(self, stage_disabled: bool) -> None:
        """Update inline staged-rule note visibility and text."""
        with contextlib.suppress(NoMatches):
            note = self.query_one("#playground-stage-note", Static)
            note.update(self._format_stage_note_text(stage_disabled))
            note.display = bool(stage_disabled)

    def _show_error(self, message: str) -> None:
        """Display inline error banner, emit error toast, and announce assertively."""
        with contextlib.suppress(NoMatches):
            banner = self.query_one("#lbl-error", Static)
            banner.update(message)
            banner.display = True
        self.announce(message, priority="assertive")
        notify_fn = getattr(self.app, "notify", None)
        if callable(notify_fn):
            notify_fn(message, severity="error")

    def _clear_error(self) -> None:
        """Clear and hide inline error banner."""
        with contextlib.suppress(NoMatches):
            banner = self.query_one("#lbl-error", Static)
            banner.update("")
            banner.display = False

    def _populate_matrix_for_packs(
        self,
        matrix: DataTable,
        selected_packs: list[str],
        *,
        stage_disabled: bool | None = None,
        force: bool = False,
    ) -> None:
        """Compute simulation predictions for selected_packs and populate matrix rows."""
        from app.config import resolve_scoped_settings

        eff_stage_disabled = (
            self._is_stage_disabled()
            if stage_disabled is None
            else bool(stage_disabled)
        )
        state = (tuple(selected_packs), eff_stage_disabled)
        self._ensure_matrix_columns(matrix)
        if not force and self._last_simulation_state == state and matrix.row_count > 0:
            return
        scoped_settings = resolve_scoped_settings(
            self.settings, self.target_dir, fallback_to_global=True
        )
        self._predictions = simulate_corpus_classification(
            selected_packs=selected_packs,
            settings=scoped_settings,
            stage_disabled=eff_stage_disabled,
        )
        matrix.clear()
        for fn, pred in self._predictions.items():
            conf_str = f"{int(pred.get('confidence', 0) * 100)}%"
            matched_rule = str(pred.get("matched_rule", "None"))
            if pred.get("staged_disabled") and matched_rule != "None":
                matched_rule = f"[Staged] {matched_rule}"
            matrix.add_row(
                pred.get("filename", fn),
                pred.get("category", "Uncategorized"),
                pred.get("target_path", ""),
                conf_str,
                matched_rule,
                key=fn,
            )
        self._last_simulation_state = state

    def compose(self) -> ComposeResult:
        """Compose playground modal dialog UI widgets."""
        with ModalBox(classes="modal-box"):
            with Vertical(classes="modal-body"):
                yield Heading(
                    "Interactive Sample Playground",
                    level=1,
                    classes="modal-title",
                    id="modal-title",
                )
                yield Label(
                    "Select a sample document and toggle starter rule packs to preview live classification prediction matrix without altering disk files."
                )
                err_banner = Static(
                    "", id="lbl-error", classes="error-banner", markup=False
                )
                err_banner.display = False
                yield err_banner

                with Horizontal(classes="playground-panes"):
                    # Left Pane: Sample Document Selection & Content Preview
                    with Vertical(classes="left-pane"):
                        yield Label("Sample Corpus Documents:", classes="field-label")
                        opts = [Option(fn, id=fn) for fn in self.sample_items.keys()]
                        doc_list = OptionList(*opts, id="playground-doc-list")
                        doc_list.tooltip = (
                            "Select a sample document to inspect its text content"
                        )
                        yield doc_list

                        yield Label("Document Text Preview:", classes="field-label")
                        initial_content = self.sample_items.get(self.selected_file, "")
                        initial_preview = (
                            initial_content
                            if initial_content
                            else "[italic gray](Empty document)[/italic gray]"
                        )
                        yield Static(initial_preview, id="playground-doc-preview")

                    # Right Pane: Starter Template Packs & Live Prediction Matrix
                    with Vertical(classes="right-pane"):
                        yield Label(
                            "Starter Rule Template Packs:", classes="field-label"
                        )
                        chk_stage_pg = Checkbox(
                            "Stage committed starter rules disabled for review",
                            value=self._initial_stage_disabled,
                            id="chk-playground-stage-disabled",
                        )
                        chk_stage_pg.tooltip = "Stage committed starter template rules disabled until reviewed in Active Rule Manager"
                        self._watch_toggle_control(
                            chk_stage_pg, self.on_pack_checkbox_changed
                        )
                        yield chk_stage_pg
                        stage_note = Static(
                            self._format_stage_note_text(self._initial_stage_disabled),
                            id="playground-stage-note",
                            classes="stage-note",
                            markup=False,
                        )
                        stage_note.display = self._initial_stage_disabled
                        yield stage_note
                        initial_set = set(self._initial_selected_packs)
                        ordered_initial_packs: list[str] = []
                        for pack in get_starter_templates():
                            is_default = pack.id in initial_set
                            if is_default:
                                ordered_initial_packs.append(pack.id)
                            chk = Checkbox(
                                f"{pack.icon} {pack.title}",
                                value=is_default,
                                id=f"chk-playground-pack-{pack.id}",
                            )
                            chk.tooltip = pack.description
                            self._watch_toggle_control(
                                chk, self.on_pack_checkbox_changed
                            )
                            yield chk

                        yield Label(
                            "Live Classification Prediction Matrix:",
                            classes="field-label",
                        )
                        matrix = DataTable(id="playground-prediction-matrix")
                        matrix.tooltip = "Live classification results for each sample document across selected starter packs"
                        self._populate_matrix_for_packs(
                            matrix,
                            ordered_initial_packs,
                            stage_disabled=self._initial_stage_disabled,
                            force=True,
                        )
                        yield matrix
                        yield Static(
                            "Auto-Clustered items receive TF-IDF or AI cluster folders on scan.",
                            id="playground-clustering-note",
                            classes="clustering-note",
                            markup=False,
                        )

            btn_close = Button(
                "Close Playground",
                id="btn-close-playground",
                variant="default",
            )
            btn_close.tooltip = (
                "Close sample playground without writing sample files to disk"
            )
            btn_commit = Button(
                "Commit Sandbox to Workspace",
                id="btn-commit-playground",
                variant="primary",
            )
            btn_commit.tooltip = "Save selected starter packs and write sample documents into the target workspace"
            yield ModalActionBar(left=[btn_close], right=[btn_commit])

    def on_mount(self) -> None:
        """Set up prediction matrix columns, focus doc list, and evaluate predictions."""
        super().on_mount()

        with contextlib.suppress(NoMatches):
            self._refresh_simulation()
            self._update_doc_preview(self.selected_file)

        with contextlib.suppress(QueryError, AppError, ScreenError, RuntimeError):
            self.query_one("#playground-doc-list", OptionList).focus()

        self.announce("Opened interactive sample playground modal.")

    def _get_selected_pack_ids(self) -> list[str]:
        """Return list of pack IDs currently checked in the playground."""
        selected_packs = []
        for pack in get_starter_templates():
            with contextlib.suppress(QueryError, AttributeError):
                chk = self.query_one(f"#chk-playground-pack-{pack.id}", Checkbox)
                if chk.value:
                    selected_packs.append(pack.id)
        return selected_packs

    def _refresh_simulation(self, *, force: bool = False) -> None:
        """Re-evaluate rule simulation and update prediction matrix table."""
        selected_packs = self._get_selected_pack_ids()
        stage_disabled = self._is_stage_disabled()
        matrix = self.query_one("#playground-prediction-matrix", DataTable)
        self._populate_matrix_for_packs(
            matrix, selected_packs, stage_disabled=stage_disabled, force=force
        )
        self._update_stage_note(stage_disabled)

    def _update_doc_preview(self, filename: str) -> None:
        """Update text preview box for selected sample document."""
        self.selected_file = filename
        preview = self.query_one("#playground-doc-preview", Static)
        content = self.sample_items.get(filename, "")
        if not content:
            preview.update("[italic gray](Empty document)[/italic gray]")
        else:
            preview.update(content)

    @on(OptionList.OptionHighlighted, "#playground-doc-list")
    @on(OptionList.OptionSelected, "#playground-doc-list")
    def on_doc_option_event(
        self, event: OptionList.OptionHighlighted | OptionList.OptionSelected
    ) -> None:
        """Update document preview on OptionList highlight or selection."""
        if event.option and event.option.id:
            fn = str(event.option.id)
            self._update_doc_preview(fn)
            self.announce(f"Selected sample document {fn}.")

    def _is_stage_disabled(self) -> bool:
        """Return True when committed starter pack rules should be staged disabled."""
        try:
            return bool(
                self.query_one("#chk-playground-stage-disabled", Checkbox).value
            )
        except NoMatches:
            return self._initial_stage_disabled

    def _notify_sync(self, *, committed: bool) -> None:
        """Invoke optional synchronization callback with current playground state."""
        if callable(self._on_sync):
            try:
                self._on_sync(
                    {
                        "selected_packs": self._get_selected_pack_ids(),
                        "stage_disabled": self._is_stage_disabled(),
                        "committed": committed,
                        "target_dir": self.target_dir,
                    }
                )
            except (
                QueryError,
                AppError,
                ScreenError,
                RuntimeError,
                ValueError,
                TypeError,
                AttributeError,
                LookupError,
            ) as exc:
                logger.debug(
                    "SamplePlaygroundModal sync callback error (%s)",
                    type(exc).__name__,
                )

    @on(Checkbox.Changed)
    def on_pack_checkbox_changed(self, event: Checkbox.Changed) -> None:
        """Refresh predictions live when starter rule template pack checkbox is toggled."""
        if self._should_skip_bubbled_toggle_event(event):
            return
        chk_id = (
            getattr(event.checkbox, "id", None)
            or getattr(event.control, "id", None)
            or ""
        )
        value = bool(event.value)
        if chk_id == "chk-playground-stage-disabled":
            self._clear_error()
            with contextlib.suppress(NoMatches):
                self._refresh_simulation()
            self._notify_sync(committed=False)
            mode = "disabled for review" if value else "enabled immediately"
            self.announce(f"Starter rule staging mode set to {mode}.")
            return
        if chk_id.startswith("chk-playground-pack-"):
            pack_id = chk_id[len("chk-playground-pack-") :]
            self._clear_error()
            with contextlib.suppress(NoMatches):
                self._refresh_simulation()
            self._notify_sync(committed=False)
            state = "enabled" if value else "disabled"
            self.announce(f"Starter template pack {pack_id} {state}.")

    @on(Button.Pressed, "#btn-commit-playground")
    def action_commit(self) -> None:
        """Apply chosen starter template packs and commit sample documents to workspace disk."""
        selected_packs = self._get_selected_pack_ids()
        stage_disabled = self._is_stage_disabled()
        commit_dir = resolve_sample_dataset_dir(self.target_dir)
        self._clear_error()

        try:
            result = commit_sample_workspace(
                commit_dir,
                self.settings,
                selected_packs,
                stage_disabled=stage_disabled,
                generate_files=True,
                save_settings=True,
            )
        except (SortifyBaseError, OSError, ValueError, TypeError, RuntimeError) as exc:
            logger.error(f"Failed to commit sample workspace: {exc}")
            self._show_error(f"Failed to commit sample workspace: {exc}")
            return

        self.target_dir = result.target_dir

        if result.reused_existing_files:
            self.announce(f"Using the existing sample dataset in {result.target_dir}.")
        else:
            self.announce(
                f"Committed sample documents to workspace '{result.target_dir}'."
            )

        clear_edits = getattr(self.app, "_clear_manual_plan_edits", None)
        if callable(clear_edits):
            clear_edits()
        if hasattr(self.app, "base_dir"):
            setattr(self.app, "base_dir", result.target_dir)
        if hasattr(self.app, "source_dirs"):
            setattr(self.app, "source_dirs", [result.target_dir])
        update_cta = getattr(self.app, "_update_onboarding_cta_visibility", None)
        if callable(update_cta):
            with contextlib.suppress(
                QueryError, AppError, ScreenError, RuntimeError, AttributeError
            ):
                update_cta()
        with contextlib.suppress(
            QueryError, AppError, ScreenError, RuntimeError, AttributeError
        ):
            ws_state = self.app.query_one("#onboarding-workspace-state", Static)
            ws_state.update(f"Active Workspace: {result.target_dir}")
        self._notify_sync(committed=True)
        notify_fn = getattr(self.app, "notify", None)
        if callable(notify_fn):
            notify_fn("Sample corpus committed to workspace.", severity="information")

        app_ref = self.app
        was_wizard_underneath = len(app_ref.screen_stack) > 2
        self.dismiss(None)
        scan_fn = getattr(app_ref, "action_scan_directory", None)
        if not was_wizard_underneath and callable(scan_fn):
            scan_fn()

    @on(Button.Pressed, "#btn-close-playground")
    def action_cancel(self) -> None:
        """Close interactive playground without modifying disk files."""
        self.announce("Closed interactive sample playground modal.")
        self.dismiss(None)
