"""Settings dialog and its scrub-artifacts and consent-revocation confirmations."""

import contextlib
import logging
import math
import os
import time
from typing import Any, cast

from textual import on
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.css.query import NoMatches
from textual.widgets import (
    Button,
    Input,
    Label,
    Select,
    Static,
    Switch,
    TabbedContent,
    TabPane,
)

from smart_autosorter.ui.heading import Heading
from smart_autosorter.ui.layout import ModalBox, ResponsiveModalScreen
from smart_autosorter.ui.modals.models import ModelManagerModal
from smart_autosorter.ui.modals.rules import TemplateGalleryModal
from smart_autosorter.ui.notifications import TROUBLESHOOTING_URL
from smart_autosorter.ui.widgets.density_slider import DensitySlider
from smart_autosorter.ui.widgets.labeled_switch import LabeledSwitch

logger = logging.getLogger(__name__)

_MISSING = object()
_GEN_STRATEGY_READY_LABEL = "Generative AI (Local GGUF)"
_GEN_STRATEGY_UNAVAILABLE_LABEL = (
    "Generative AI (Unavailable — Local GGUF Setup Required)"
)

_SETTING_KEY_TO_WIDGET_ID: dict[str, str] = {
    "PROTECTED_PATHS": "#input-protected",
    "IGNORED_DIRS": "#input-ignored-dirs",
    "IGNORED_EXTENSIONS": "#input-ignored",
    "PROTECT_PROJECT_DIRS": "#switch-protect-project-dirs",
    "RESPECT_SORTIFYIGNORE": "#switch-respect-sortifyignore",
    "WATCH_DIRECTORIES": "#input-watch-directories",
    "DEBOUNCE_DELAY": "#input-debounce-delay",
    "MAX_DEBOUNCE_DELAY": "#input-max-debounce-delay",
    "MAX_WORKERS": "#input-concurrency",
    "MAX_FOLDERS": "#input-max-folders",
    "MAX_DEPTH": "#input-max-depth",
    "MAX_FEATURES": "#input-max-features",
    "COHERENCE_THRESHOLD": "#input-coherence-threshold",
    "SNAPSHOT_RETENTION_DAYS": "#input-snapshot-retention-days",
    "MODEL_THREADS": "#input-model-threads",
    "VISION_ENGINE": "#select-vision-engine",
    "OCR_LANGUAGES": "#input-ocr-languages",
    "OCR_GPU_ENABLED": "#switch-ocr-gpu-enabled",
    "VISUAL_TIMEOUT": "#input-visual-timeout",
    "IMAGE_MAX_DIMENSION": "#input-image-max-dimension",
    "PDF_TEXT_DENSITY_THRESHOLD": "#input-pdf-density-threshold",
    "AUDIO_GPU_ENABLED": "#switch-audio-gpu-enabled",
    "AUDIO_MAX_WORKERS": "#input-audio-max-workers",
    "TABULAR_MAX_SHEETS": "#input-tabular-max-sheets",
    "TABULAR_MAX_ROWS": "#input-tabular-max-rows",
    "TABULAR_MAX_CHARACTERS": "#input-tabular-max-characters",
    "CONFLICT_POLICY": "#select-conflict-policy",
    "MOVE_ERROR_POLICY": "#select-move-error-policy",
    "DUPLICATE_ACTION": "#select-duplicate-action",
    "DETECT_ORIGINAL_BY": "#select-detect-original-by",
    "SORTING_STRATEGY": "#select-strategy",
    "AI_ASSISTED_NAMING": "#switch-ai-assisted-naming",
    "CLINICAL_SMART_RENAMING": "#switch-clinical-renaming",
    "CONTEXTUAL_RENAMING": "#switch-contextual-renaming",
    "RENAME_PATTERN": "#input-rename-pattern",
    "AI_CONSENT_GRANTED": "#switch-ai-consent",
    "SPEAK_ANNOUNCEMENTS": "#switch-speak-announcements",
    "ENABLE_CHARACTER_KEY_SHORTCUTS": ("#switch-character-key-shortcuts"),
    "CLEANUP_EMPTY_FOLDERS": "#switch-cleanup-empty-folders",
    "PRESERVE_HIERARCHY": "#switch-preserve-hierarchy",
    "SCAN_MAX_DEPTH": "#input-scan-max-depth",
    "AUTO_QUARANTINE_RATINGS": "#switch-quarantine-critical",
    "QUARANTINE_DIR_NAME": "#input-quarantine-dir",
}


def _is_select_blank(value: object) -> bool:
    """Return True when a Textual Select value is unset or blank."""
    return value is None or value == Select.NULL


def _read_select_value(sel: Select[Any], default: str) -> str:
    """Read string value from Select, falling back to pre-mount initial value or default."""
    from textual.widgets._select import SelectOverlay

    raw_val: Any = sel.value
    if not _is_select_blank(raw_val):
        return str(raw_val)
    with contextlib.suppress(NoMatches, LookupError, AttributeError):
        if sel.query_one(SelectOverlay).option_count == 0:
            init_val: Any = getattr(sel, "_value", Select.NULL)
            if not _is_select_blank(init_val):
                return str(init_val)
    return default


def _get_vector_count(db=None) -> int:
    """Return stored document vector count from database."""
    from smart_autosorter.ui.modals.consent_coordinator import get_vector_count

    return get_vector_count(db)


def _get_model_cache_footprint_mb() -> float:
    """Return tracked ONNX model cache size on disk in MB."""
    from smart_autosorter.ui.modals.consent_coordinator import (
        get_model_cache_footprint_mb,
    )

    return get_model_cache_footprint_mb()


class _ConfirmDialogModal(ResponsiveModalScreen[bool]):
    """Private base confirmation modal providing shared Esc/confirm/cancel dispatch."""

    CANCEL_BUTTON_ID: str = "btn-cancel"
    CONFIRM_BUTTON_ID: str = "btn-confirm"

    BINDINGS = [
        Binding("escape", "cancel", "Cancel dialog", show=True),
        Binding("question_mark", "open_help_overlay(True)", "Help", show=False),
        Binding("f1", "open_help_overlay(False)", "Help", show=False),
    ]

    @on(Button.Pressed)
    def _on_button_pressed(self, event: Button.Pressed) -> None:
        """Dispatch confirm or cancel action based on configured button IDs."""
        if event.button.id == self.CONFIRM_BUTTON_ID:
            self.action_confirm()
        elif event.button.id == self.CANCEL_BUTTON_ID:
            self.action_cancel()

    def action_confirm(self) -> None:
        """Confirm action and dismiss modal with True."""
        self.dismiss(True)

    def action_cancel(self) -> None:
        """Cancel action and dismiss modal with False."""
        self.dismiss(False)


class _ArtifactConfirmModal(_ConfirmDialogModal):
    """Private base confirmation modal for AI artifact scrubbing dialogs."""

    MODAL_TITLE: str = ""
    WARNING_TEXT: str = ""
    CANCEL_LABEL: str = "Cancel"
    CONFIRM_LABEL: str = "Confirm"

    MODAL_CSS = """
    .info-label {
        margin-top: 1;
        color: $text;
    }
    .warning-label {
        margin-top: 1;
        margin-bottom: 1;
        color: $warning;
        text-style: bold;
    }
    .button-row {
        min-height: 3;
    }
    .button-row Button {
        margin-left: 1;
    }
    ScrubArtifactsModal, ConsentRevocationModal {
        &.compact .info-label {
            margin-top: 0;
        }
        &.compact .warning-label {
            margin-top: 0;
            margin-bottom: 0;
        }
        &.narrow .button-row {
            layout: grid;
            grid-size: 1;
            grid-columns: 1fr;
        }
        &.narrow .button-row Button {
            width: 100%;
            min-width: 0;
            margin-left: 0;
        }
    }
    """

    def __init__(self, vector_count: int, cache_size_mb: float):
        super().__init__()
        self.vector_count = vector_count
        self.cache_size_mb = cache_size_mb

    def compose(self) -> ComposeResult:
        """Compose modal layout with footprint labels, warning text, and action buttons."""
        with ModalBox(classes="modal-box"):
            with Vertical(classes="modal-body"):
                yield Heading(self.MODAL_TITLE, level=1, classes="modal-title")
                yield Label(
                    f"Stored Document Vectors: {self.vector_count} records",
                    classes="info-label",
                    id="lbl-vector-count",
                )
                yield Label(
                    f"Model Cache Footprint: {self.cache_size_mb:.2f} MB",
                    classes="info-label",
                    id="lbl-cache-size",
                )
                yield Label(self.WARNING_TEXT, classes="warning-label")
            with Horizontal(classes="button-row"):
                yield Button(
                    self.CANCEL_LABEL, id=self.CANCEL_BUTTON_ID, variant="default"
                )
                yield Button(
                    self.CONFIRM_LABEL, id=self.CONFIRM_BUTTON_ID, variant="error"
                )


class ScrubArtifactsModal(_ArtifactConfirmModal):
    """Modal dialog for confirming manual scrubbing of AI vector database rows and model cache files."""

    MODAL_TITLE = "Scrub AI Artifacts Confirmation"
    WARNING_TEXT = (
        "Warning: This operation will permanently remove all stored document vector embeddings "
        "from the SQLite database and purge local model cache files from disk. "
        "Are you sure you want to scrub AI artifacts?"
    )
    CANCEL_LABEL = "Cancel"
    CANCEL_BUTTON_ID = "btn-cancel-scrub"
    CONFIRM_LABEL = "Scrub AI Artifacts"
    CONFIRM_BUTTON_ID = "btn-confirm-scrub"


class ConsentRevocationModal(_ArtifactConfirmModal):
    """Modal dialog for confirming revocation of AI consent and cascading artifact scrubbing."""

    MODAL_TITLE = "Confirm AI Consent Revocation"
    WARNING_TEXT = (
        "Revoking AI consent will disable AI features, unload models from memory, "
        "scrub stored document vectors from SQLite tables, and purge model cache files from disk. "
        "Do you wish to proceed?"
    )
    CANCEL_LABEL = "Keep Consent Active"
    CANCEL_BUTTON_ID = "btn-cancel-revoke"
    CONFIRM_LABEL = "Revoke Consent & Scrub Data"
    CONFIRM_BUTTON_ID = "btn-confirm-revoke"


class UnsavedSettingsModal(ResponsiveModalScreen[str]):
    """Confirmation dialog shown when dismissing SettingsModal with unsaved edits."""

    BINDINGS = [
        Binding("escape", "cancel", "Keep editing", show=True),
        Binding("question_mark", "open_help_overlay(True)", "Help", show=False),
        Binding("f1", "open_help_overlay(False)", "Help", show=False),
    ]

    MODAL_CSS = """
    UnsavedSettingsModal .modal-box {
        border: thick $warning;
        max-width: 74;
        height: auto;
    }
    UnsavedSettingsModal .modal-body {
        height: auto;
    }
    UnsavedSettingsModal .modal-title {
        color: $warning;
    }
    .unsaved-info-label {
        width: 100%;
        height: auto;
        margin-top: 1;
        color: $text;
    }
    .unsaved-warning-label {
        width: 100%;
        height: auto;
        margin-top: 1;
        margin-bottom: 1;
        color: $warning;
        text-style: bold;
    }
    UnsavedSettingsModal .button-row {
        dock: none;
        layout: grid;
        grid-size: 3;
        grid-columns: 1fr 1fr 1fr;
        grid-gutter: 0 1;
        min-height: 3;
    }
    UnsavedSettingsModal .button-row Button {
        width: 100%;
        min-width: 0;
        margin: 0;
    }
    Button:focus {
        border: heavy $accent;
        text-style: bold;
    }
    UnsavedSettingsModal {
        &.compact .unsaved-info-label {
            margin-top: 0;
        }
        &.compact .unsaved-warning-label {
            margin-top: 0;
            margin-bottom: 0;
        }
        &.compact .button-row Button {
            height: 1;
            min-height: 1;
            border: none;
            padding: 0;
        }
        &.narrow .button-row {
            layout: grid;
            grid-size: 1;
            grid-columns: 1fr;
        }
        &.narrow .button-row Button {
            width: 100%;
            min-width: 0;
            margin: 0;
        }
    }
    """

    def compose(self) -> ComposeResult:
        """Compose unsaved-changes confirmation modal."""
        with ModalBox(classes="modal-box"):
            with Vertical(classes="modal-body"):
                yield Heading(
                    "Unsaved Settings Changes", level=1, classes="modal-title"
                )
                yield Static(
                    "You have unsaved edits in Application Settings. "
                    "Saved changes made in Model Manager are already applied.",
                    classes="unsaved-info-label",
                    id="lbl-unsaved-info",
                    markup=False,
                )
                yield Static(
                    "Choose Save & Close to apply them, Discard Changes to close without saving, "
                    "or Keep Editing to stay in Application Settings.",
                    classes="unsaved-warning-label",
                    id="lbl-unsaved-warning",
                    markup=False,
                )
            with Horizontal(classes="button-row"):
                yield Button(
                    "Keep Editing",
                    id="btn-keep-editing",
                    variant="default",
                )
                yield Button(
                    "Discard Changes",
                    id="btn-discard-changes",
                    variant="error",
                )
                yield Button(
                    "Save & Close",
                    id="btn-save-and-close",
                    variant="primary",
                )

    def on_mount(self) -> None:
        """Focus Keep Editing and announce unsaved settings changes."""
        super().on_mount()
        with contextlib.suppress(NoMatches, LookupError, AttributeError):
            self.query_one("#btn-keep-editing", Button).focus()
        self.announce(
            "Unsaved settings changes. Choose Save & Close, Discard Changes, or Keep Editing.",
            priority="assertive",
        )

    _BUTTON_DECISIONS = {
        "btn-keep-editing": "keep",
        "btn-discard-changes": "discard",
        "btn-save-and-close": "save",
    }

    @on(Button.Pressed)
    def _on_button_pressed(self, event: Button.Pressed) -> None:
        """Dismiss with the decision matching the pressed button."""
        decision = self._BUTTON_DECISIONS.get(event.button.id or "")
        if decision is not None:
            self.dismiss(decision)

    def action_cancel(self) -> None:
        """Return to SettingsModal with edits intact."""
        self.dismiss(self._BUTTON_DECISIONS["btn-keep-editing"])


class SettingsModal(ResponsiveModalScreen[dict[str, Any] | None]):
    """Modal dialog for modifying application settings."""

    AUTO_FOCUS = None
    HELP_URL = f"{TROUBLESHOOTING_URL}#settings-configuration"

    BINDINGS = [
        Binding("ctrl+s", "save", "Save settings", show=True),
        Binding("escape", "cancel", "Cancel dialog", show=True),
        Binding("question_mark", "open_help_overlay(True)", "Help", show=False),
        Binding("f1", "open_help_overlay(False)", "Help", show=False),
    ]

    MODAL_CSS = """
    .field-label {
        margin-top: 1;
        color: $text;
        text-style: bold;
    }
    .setting-hint {
        width: 100%;
        color: $text-muted;
        margin-bottom: 1;
    }
    .settings-error {
        width: 100%;
        height: auto;
        color: $error;
        text-style: bold;
    }
    .settings-error.hidden {
        display: none;
    }
    .switch-row {
        margin-top: 1;
        margin-bottom: 1;
        height: 3;
        align: left middle;
    }
    .button-row {
        layout: grid;
        grid-size: 4;
        grid-columns: 1fr 1fr 1fr 1fr;
        grid-gutter: 0 1;
        min-height: 3;
    }
    .button-row Button {
        width: 100%;
        min-width: 0;
    }
    Button:focus, Input:focus, Select:focus, Switch:focus {
        border: heavy $accent;
        text-style: bold;
    }
    SettingsModal {
        &.compact .field-label {
            margin-top: 0;
        }
        &.compact .switch-row {
            margin-top: 0;
            margin-bottom: 0;
        }
        &.narrow .button-row {
            grid-size: 2;
        }
    }
    SettingsModal TabbedContent {
        height: 1fr;
        min-height: 0;
    }
    SettingsModal ContentSwitcher {
        height: 1fr;
        min-height: 0;
    }
    SettingsModal TabPane {
        height: 1fr;
        min-height: 0;
        padding: 0;
        overflow-y: auto;
    }
    .readiness-panel {
        height: auto;
        width: 100%;
        padding: 0 1;
        margin-bottom: 1;
        border: round $primary;
    }
    .readiness-row {
        width: 100%;
        color: $text;
    }
    .readiness-guidance {
        width: 100%;
        color: $warning;
    }
    .readiness-sync {
        width: 100%;
        color: $accent;
        margin-top: 1;
    }
    SettingsModal.compact .readiness-panel {
        padding: 0;
        margin-bottom: 0;
        border: none;
    }
    .settings-section {
        height: auto;
        width: 100%;
        padding: 0 1;
        margin-top: 1;
        margin-bottom: 1;
        border: round $primary;
    }
    .settings-row {
        width: 100%;
        height: auto;
    }
    .settings-field-col {
        width: 1fr;
        height: auto;
        margin-right: 1;
    }
    .settings-field-col-last {
        width: 1fr;
        height: auto;
        margin-right: 0;
    }
    SettingsModal.compact .settings-section {
        padding: 0;
        margin-top: 0;
        margin-bottom: 0;
    }
    SettingsModal.narrow .settings-row {
        layout: vertical;
        height: auto;
    }
    SettingsModal.narrow .settings-field-col,
    SettingsModal.narrow .settings-field-col-last {
        width: 100%;
        margin-right: 0;
    }
    """

    def __init__(self, settings):
        super().__init__()
        self.settings = settings
        self.help_url = f"{TROUBLESHOOTING_URL}#settings-configuration"
        self._announced_switch_values: dict[str, bool] = {}
        self._staged_consent_revocation: bool = False
        self._ai_assisted_naming_touched: bool = False
        self._syncing_ai_switches: bool = False
        self._pending_programmatic_ai_switch_values: list[bool] = []
        self._pending_programmatic_consent_switch_values: list[bool] = []
        self._baseline_snapshot: dict[str, Any] = {}
        self._preserve_hierarchy_promoted_depth: bool = False
        self._syncing_scan_depth_promotion: bool = False
        self._pending_programmatic_scan_depths: list[str] = []
        self._scan_depth_edited_by_user: bool = False
        self._syncing_strategy_select: bool = False
        self._pending_programmatic_strategy_values: list[str] = []
        self._last_error_reported_at: float = 0.0
        self._remembered_ai_assisted_val: bool = bool(
            getattr(settings, "AI_ASSISTED_NAMING", False)
        )
        self._generative_ready: bool = False
        self._generative_state: dict[str, Any] = {}
        self._ai_readiness_generation: int = 0
        initial_strat = str(
            getattr(settings, "SORTING_STRATEGY", "default") or "default"
        )
        self._last_valid_strategy: str = (
            "default" if initial_strat == "generative" else initial_strat
        )

    def query_one(self, selector: Any, expect_type: Any = None) -> Any:
        """Query one widget, aliasing alternative switch IDs."""
        if selector in (
            "#switch-enable-character-key-shortcuts",
            "#switch-character-shortcuts",
        ):
            selector = "#switch-character-key-shortcuts"
        elif selector in (
            "#switch-cleanup",
            "#switch-cleanup-folders",
            "#switch-cleanup-empty-directories",
            "#switch-empty-directory-cleanup",
            "#switch-clean-up-empty-folders",
        ):
            selector = "#switch-cleanup-empty-folders"
        elif selector in (
            "#switch-preserve",
            "#switch-preserve-folder-hierarchy",
            "#switch-folder-hierarchy-preservation",
            "#switch-preserve-directory-hierarchy",
            "#switch-hierarchy",
        ):
            selector = "#switch-preserve-hierarchy"
        elif selector in (
            "#switch-ai-assisted",
            "#switch-assisted-naming",
        ):
            selector = "#switch-ai-assisted-naming"
        return super().query_one(selector, expect_type=expect_type)

    def compose(self) -> ComposeResult:
        """Compose modal dialog children."""
        with ModalBox(classes="modal-box"):
            yield Heading(
                "Application Settings [Ctrl+O]",
                level=1,
                classes="modal-title",
                id="modal-title",
            )
            with TabbedContent(initial="tab-general", id="settings-tabbed-content"):
                with TabPane(
                    "General Settings", id="tab-general", classes="modal-body"
                ):
                    yield Label(
                        "Protected Directories (comma-separated):",
                        classes="field-label",
                    )
                    prot = getattr(self.settings, "PROTECTED_PATHS", [])
                    prot_str = (
                        ", ".join(prot)
                        if isinstance(prot, (list, tuple, set))
                        else str(prot)
                    )
                    inp_prot = Input(
                        value=prot_str,
                        placeholder="/path/1, /path/2",
                        id="input-protected",
                    )
                    inp_prot.tooltip = "Comma-separated protected directories exempt from automated moves"
                    yield inp_prot

                    yield Label(
                        "Ignored Directories (comma-separated):",
                        classes="field-label",
                    )
                    ign_dirs = getattr(self.settings, "IGNORED_DIRS", [])
                    ign_dirs_str = (
                        ", ".join(ign_dirs)
                        if isinstance(ign_dirs, (list, tuple, set))
                        else str(ign_dirs)
                    )
                    inp_ign_dirs = Input(
                        value=ign_dirs_str,
                        placeholder="vendor/, build*/",
                        id="input-ignored-dirs",
                    )
                    inp_ign_dirs.tooltip = (
                        "Comma-separated relative directory names or glob patterns "
                        "excluded from scanning"
                    )
                    yield inp_ign_dirs

                    yield Label(
                        "Ignored Extensions (comma-separated):",
                        classes="field-label",
                    )
                    ign = getattr(self.settings, "IGNORED_EXTENSIONS", [])
                    ign_str = (
                        ", ".join(ign)
                        if isinstance(ign, (list, tuple, set))
                        else str(ign)
                    )
                    inp_ign = Input(
                        value=ign_str,
                        placeholder=".tmp, .bak, .log",
                        id="input-ignored",
                    )
                    inp_ign.tooltip = (
                        "Comma-separated file extensions to ignore during scanning"
                    )
                    yield inp_ign

                    yield LabeledSwitch(
                        label="Protect Code Repositories (.git, pyproject.toml)",
                        value=bool(
                            getattr(self.settings, "PROTECT_PROJECT_DIRS", True)
                        ),
                        switch_id="switch-protect-project-dirs",
                        tooltip="Skip and protect code repositories containing project sentinels (.git, pyproject.toml, package.json, Cargo.toml, go.mod)",
                    )

                    yield LabeledSwitch(
                        label="Honor .sortifyignore Files",
                        value=bool(
                            getattr(self.settings, "RESPECT_SORTIFYIGNORE", True)
                        ),
                        switch_id="switch-respect-sortifyignore",
                        tooltip="Load and honor per-folder .sortifyignore exclusion manifests",
                    )

                    yield Label("Max Folders:", classes="field-label")
                    max_f_str = str(getattr(self.settings, "MAX_FOLDERS", 12))
                    inp_max_f = Input(
                        value=max_f_str, placeholder="12", id="input-max-folders"
                    )
                    inp_max_f.tooltip = (
                        "Maximum subdirectories generated during sorting"
                    )
                    yield inp_max_f

                    yield Label("Worker Concurrency (Threads):", classes="field-label")
                    conc_str = str(getattr(self.settings, "MAX_WORKERS", 4))
                    inp_conc = Input(
                        value=conc_str, placeholder="4", id="input-concurrency"
                    )
                    inp_conc.tooltip = (
                        "Worker concurrency thread limit for processing "
                        "(restart any running daemon for changes to take effect)"
                    )
                    yield inp_conc

                    yield Label("Conflict Policy:", classes="field-label")
                    conflict_pol = getattr(self.settings, "CONFLICT_POLICY", "rename")
                    conflict_options = [
                        ("Overwrite", "overwrite"),
                        ("Auto-Rename", "rename"),
                        ("Skip", "skip"),
                    ]
                    sel_conflict = Select(
                        options=conflict_options,
                        value=conflict_pol,
                        id="select-conflict-policy",
                    )
                    sel_conflict.tooltip = "Select collision handling strategy for conflicting target files"
                    yield sel_conflict

                    yield Label("Move Error Policy:", classes="field-label")
                    move_err_raw = str(
                        getattr(self.settings, "MOVE_ERROR_POLICY", "rollback")
                        or "rollback"
                    ).lower()
                    move_err_options = [
                        ("Rollback (atomic undo on error)", "rollback"),
                        ("Partial Commit (keep verified moves)", "partial_commit"),
                    ]
                    valid_move_errs = {val for _lbl, val in move_err_options}
                    move_err_val = (
                        move_err_raw if move_err_raw in valid_move_errs else "rollback"
                    )
                    sel_move_err = Select(
                        options=move_err_options,
                        value=move_err_val,
                        allow_blank=False,
                        id="select-move-error-policy",
                    )
                    sel_move_err.tooltip = (
                        "Select failure handling policy during file moves: "
                        "rollback entire batch or keep verified moves"
                    )
                    setattr(
                        sel_move_err,
                        "aria_label",
                        "File move error handling policy",
                    )
                    yield sel_move_err

                    yield Heading("Duplicate Handling:", level=2, classes="field-label")
                    dup_act_raw = str(
                        getattr(self.settings, "DUPLICATE_ACTION", "off") or "off"
                    ).lower()
                    dup_options = [
                        ("Off (ignore byte-identical duplicates)", "off"),
                        ("Interactive Review (confirm before execution)", "review"),
                        ("Skip Redundant Copies (keep original only)", "skip"),
                        ("Stage Copies for Undo (.sortify_duplicates)", "stage"),
                        ("Trash Copies (two-step staging)", "trash"),
                    ]
                    valid_dup_acts = {val for _lbl, val in dup_options}
                    dup_act_val = (
                        dup_act_raw if dup_act_raw in valid_dup_acts else "off"
                    )
                    sel_dup = Select(
                        dup_options,
                        value=dup_act_val,
                        allow_blank=False,
                        id="select-duplicate-action",
                    )
                    sel_dup.tooltip = (
                        "Select how byte-identical duplicate files are handled"
                    )
                    setattr(
                        sel_dup,
                        "aria_label",
                        "Byte-identical duplicate handling mode",
                    )
                    yield sel_dup

                    yield Heading(
                        "Original Selection Criterion:",
                        level=2,
                        classes="field-label",
                    )
                    det_orig_raw = str(
                        getattr(self.settings, "DETECT_ORIGINAL_BY", "first_seen")
                        or "first_seen"
                    ).lower()
                    det_orig_options = [
                        ("First Seen (discovery order)", "first_seen"),
                        ("Last Seen (reverse discovery order)", "-first_seen"),
                        ("Filename (A -> Z)", "name"),
                        ("Filename (Z -> A)", "-name"),
                        ("Oldest Created Timestamp", "created"),
                        ("Newest Created Timestamp", "-created"),
                        ("Oldest Modified Timestamp", "lastmodified"),
                        ("Newest Modified Timestamp", "-lastmodified"),
                    ]
                    valid_det_orig = {val for _lbl, val in det_orig_options}
                    det_orig_val = (
                        det_orig_raw if det_orig_raw in valid_det_orig else "first_seen"
                    )
                    sel_det_orig = Select(
                        det_orig_options,
                        value=det_orig_val,
                        allow_blank=False,
                        id="select-detect-original-by",
                    )
                    sel_det_orig.tooltip = "Select tie-breaker criterion for choosing the surviving original file"
                    setattr(
                        sel_det_orig,
                        "aria_label",
                        "Surviving original selection criterion",
                    )
                    yield sel_det_orig

                    yield LabeledSwitch(
                        label="Cleanup Empty Folders",
                        value=bool(
                            getattr(self.settings, "CLEANUP_EMPTY_FOLDERS", True)
                        ),
                        switch_id="switch-cleanup-empty-folders",
                        tooltip="Automatically prune empty source directories after moving organized files",
                    )

                    yield LabeledSwitch(
                        label="Preserve Folder Hierarchy",
                        value=bool(getattr(self.settings, "PRESERVE_HIERARCHY", False)),
                        switch_id="switch-preserve-hierarchy",
                        tooltip="Maintain source directory levels and folder structure during classification",
                    )

                    yield Label(
                        "Max Scan Depth (0 = top-level only):",
                        classes="field-label",
                    )
                    initial_scan_depth = str(
                        getattr(self.settings, "SCAN_MAX_DEPTH", 0)
                    )
                    self._pending_programmatic_scan_depths = (
                        [initial_scan_depth] if initial_scan_depth else []
                    )
                    inp_scan_depth = Input(
                        value=initial_scan_depth,
                        id="input-scan-max-depth",
                    )
                    inp_scan_depth.tooltip = (
                        "Maximum subfolder depth to scan (0 keeps subfolders untouched)"
                    )
                    yield inp_scan_depth

                    yield Label(
                        "Snapshot Retention Days (> 0):",
                        classes="field-label",
                    )
                    retention_str = str(
                        getattr(self.settings, "SNAPSHOT_RETENTION_DAYS", 30)
                    )
                    inp_retention = Input(
                        value=retention_str,
                        placeholder="30",
                        id="input-snapshot-retention-days",
                    )
                    inp_retention.tooltip = (
                        "Number of days (> 0) to retain sorting session history "
                        "and rollback snapshots before pruning"
                    )
                    yield inp_retention

                    clustering_section = Vertical(
                        classes="settings-section", id="section-clustering-limits"
                    )
                    clustering_section.border_title = "Clustering Limits"
                    with clustering_section:
                        with Horizontal(classes="settings-row"):
                            yield self._compose_numeric_field_col(
                                label="Max Depth (1-10):",
                                setting_attr="MAX_DEPTH",
                                default=5,
                                placeholder="5",
                                input_id="input-max-depth",
                                tooltip=(
                                    "Maximum directory recursion depth for "
                                    "hierarchical clustering (1 to 10)"
                                ),
                            )
                            yield self._compose_numeric_field_col(
                                label="Max Terms (1-10):",
                                setting_attr="MAX_FEATURES",
                                default=3,
                                placeholder="3",
                                input_id="input-max-features",
                                tooltip=(
                                    "Maximum TF-IDF keyword terms combined when "
                                    "naming generated cluster folders (1 to 10)"
                                ),
                            )
                            yield self._compose_numeric_field_col(
                                label="Coherence (0-1):",
                                setting_attr="COHERENCE_THRESHOLD",
                                default=0.5,
                                placeholder="0.5",
                                input_id="input-coherence-threshold",
                                tooltip=(
                                    "Minimum semantic similarity coherence score "
                                    "(0.0 to 1.0) required to form a topic cluster"
                                ),
                                is_last=True,
                            )

                with TabPane(
                    "AI & Privacy Settings",
                    id="tab-ai-privacy",
                    classes="modal-body",
                ):
                    from smart_autosorter.core.plugin_registry import PluginRegistry
                    from smart_autosorter.ui.ai_runtime import (
                        get_model_inspection_coordinator,
                    )

                    coordinator = get_model_inspection_coordinator()
                    cached_onnx = coordinator.get_cached_ai_runtime_state(self.settings)
                    cached_gen = coordinator.get_cached_generative_runtime_state(
                        self.settings
                    )
                    self._generative_state = dict(cached_gen) if cached_gen else {}
                    self._generative_ready = bool(
                        cached_gen.get("ready", False) if cached_gen else False
                    )

                    strat = str(
                        getattr(self.settings, "SORTING_STRATEGY", "default")
                        or "default"
                    )
                    if self._generative_ready and strat == "generative":
                        self._last_valid_strategy = "generative"
                    elif strat != "generative":
                        self._last_valid_strategy = strat
                    else:
                        self._last_valid_strategy = "default"

                    gen_option_label = (
                        _GEN_STRATEGY_READY_LABEL
                        if self._generative_ready
                        else _GEN_STRATEGY_UNAVAILABLE_LABEL
                    )
                    yield Heading("Sorting Strategy:", level=2, classes="field-label")
                    options = [
                        ("Standard Semantic", "default"),
                        (gen_option_label, "generative"),
                    ]

                    reg = PluginRegistry.get_instance()
                    reg.load_plugins_from_settings(self.settings)
                    options.extend(reg.get_tui_strategy_options())
                    if not any(opt[1] == strat for opt in options):
                        options.append((f"Extension ({strat})", strat))
                    sel_strat = Select(
                        options=options, value=strat, id="select-strategy"
                    )
                    sel_strat.tooltip = (
                        "Select sorting strategy engine for document classification"
                    )
                    yield sel_strat

                    yield Heading(
                        "Local AI Capability Readiness:",
                        level=2,
                        classes="field-label",
                    )
                    if cached_onnx is not None and cached_gen is not None:
                        onnx_txt, gguf_txt, gguf_guidance_txt = (
                            self._format_ai_readiness_texts(cached_onnx, cached_gen)
                        )
                    else:
                        onnx_txt = "ONNX Embeddings: Checking..."
                        gguf_txt = "Generative AI (GGUF): Checking..."
                        gguf_guidance_txt = ""
                    with Vertical(classes="readiness-panel", id="ai-readiness-panel"):
                        yield Label(
                            onnx_txt,
                            id="lbl-onnx-readiness",
                            classes="readiness-row",
                            markup=False,
                        )
                        yield Label(
                            gguf_txt,
                            id="lbl-gguf-readiness",
                            classes="readiness-row",
                            markup=False,
                        )
                        lbl_guidance = Label(
                            gguf_guidance_txt,
                            id="lbl-gguf-setup-guidance",
                            classes="readiness-guidance",
                            markup=False,
                        )
                        lbl_guidance.display = bool(gguf_guidance_txt)
                        yield lbl_guidance
                        lbl_sync = Label(
                            "",
                            id="lbl-model-manager-sync",
                            classes="readiness-sync",
                            markup=False,
                        )
                        lbl_sync.display = False
                        yield lbl_sync

                    yield Label(
                        "Model Inference Threads (1-32):",
                        classes="field-label",
                    )
                    model_threads_str = str(getattr(self.settings, "MODEL_THREADS", 2))
                    inp_model_threads = Input(
                        value=model_threads_str,
                        placeholder="2",
                        id="input-model-threads",
                    )
                    inp_model_threads.tooltip = (
                        "Number of CPU threads allocated per local ML/ONNX/GGUF "
                        "model inference worker (1 to 32)"
                    )
                    yield inp_model_threads

                    yield Heading(
                        "Compliance & Renaming Toggles:",
                        level=2,
                        classes="field-label",
                    )
                    for sw_cfg in reg.get_tui_switches():
                        sw_key = sw_cfg.get("key", "")
                        sw_id = sw_cfg.get("id", f"switch-{sw_key.lower()}")
                        sw_lbl = sw_cfg.get("label", f" {sw_key}")
                        sw_tip = sw_cfg.get("tooltip", "")
                        sw_val = bool(getattr(self.settings, sw_key, False))
                        yield LabeledSwitch(
                            label=sw_lbl,
                            value=sw_val,
                            switch_id=sw_id,
                            tooltip=sw_tip,
                        )

                    ai_consent_val = bool(
                        getattr(self.settings, "AI_CONSENT_GRANTED", False)
                    )
                    ai_assisted_val = bool(
                        ai_consent_val
                        and getattr(self.settings, "AI_ASSISTED_NAMING", False)
                    )

                    yield LabeledSwitch(
                        label="AI Consent Granted",
                        value=ai_consent_val,
                        switch_id="switch-ai-consent",
                        tooltip="Toggle AI consent for semantic document classification and processing",
                    )

                    yield LabeledSwitch(
                        label="AI Assisted Naming",
                        value=ai_assisted_val,
                        switch_id="switch-ai-assisted-naming",
                        disabled=not ai_consent_val,
                        tooltip="Rank semantic file keyphrases via local ONNX embeddings independently of Sorting Strategy (requires AI Consent Granted)",
                    )

                    yield LabeledSwitch(
                        label="AI Contextual Renaming",
                        value=bool(
                            getattr(self.settings, "CONTEXTUAL_RENAMING", False)
                        ),
                        switch_id="switch-contextual-renaming",
                        tooltip="Replace generic scan stems (e.g. scan_01) with document keywords while keeping descriptive stems intact unless {keywords} is in template",
                    )

                    yield Label(
                        "Default Rename Template:",
                        classes="field-label",
                    )
                    yield Label(
                        "Applies standalone with literal {stem}/{original}; enable AI Contextual Renaming or add {keywords} to insert document terms.",
                        classes="setting-hint",
                        id="lbl-rename-template-hint",
                    )
                    ren_pat_val = str(
                        getattr(self.settings, "RENAME_PATTERN", "") or ""
                    )
                    inp_ren_pat = Input(
                        value=ren_pat_val,
                        placeholder="e.g. {date}_{stem}{extension} or {date}_{keywords}_{stem}",
                        id="input-rename-pattern",
                    )
                    inp_ren_pat.tooltip = "Standalone rename template supporting literal {stem}/{original}, extracted {keywords}, {date}, {year}, {month}, {day}, {category}, {seq}, and {extension}"
                    yield inp_ren_pat

                    current_auto_ratings = {
                        str(r).upper()
                        for r in (
                            getattr(self.settings, "AUTO_QUARANTINE_RATINGS", []) or []
                        )
                        if r
                    }
                    yield LabeledSwitch(
                        label="Auto-Quarantine CRITICAL Sensitivity",
                        value="CRITICAL" in current_auto_ratings,
                        switch_id="switch-quarantine-critical",
                        tooltip="Automatically hold CRITICAL sensitivity documents in compliance quarantine during sorting and daemon monitoring",
                    )

                    yield LabeledSwitch(
                        label="Auto-Quarantine HIGH Sensitivity",
                        value="HIGH" in current_auto_ratings,
                        switch_id="switch-quarantine-high",
                        tooltip="Automatically hold HIGH sensitivity documents in compliance quarantine during sorting and daemon monitoring",
                    )

                    yield Label(
                        "Compliance Quarantine Folder Name:",
                        classes="field-label",
                    )
                    q_dir_val = (
                        getattr(
                            self.settings,
                            "QUARANTINE_DIR_NAME",
                            "_Compliance_Quarantine",
                        )
                        or "_Compliance_Quarantine"
                    )
                    inp_qdir = Input(
                        value=str(q_dir_val),
                        placeholder="_Compliance_Quarantine",
                        id="input-quarantine-dir",
                    )
                    inp_qdir.tooltip = "Workspace subfolder name used when staging held compliance files"
                    yield inp_qdir

                    yield LabeledSwitch(
                        label="Speak Status Messages Aloud",
                        value=bool(
                            getattr(self.settings, "SPEAK_ANNOUNCEMENTS", False)
                        ),
                        switch_id="switch-speak-announcements",
                        tooltip="Read each status message aloud with the system speech command (say / spd-say)",
                    )

                    yield LabeledSwitch(
                        label="Single-Character Shortcuts",
                        value=bool(
                            getattr(
                                self.settings,
                                "ENABLE_CHARACTER_KEY_SHORTCUTS",
                                True,
                            )
                        ),
                        switch_id="switch-character-key-shortcuts",
                        tooltip="Enable single-character keyboard shortcuts in the plan tree (WCAG 2.1.4)",
                    )

                    btn_scrub = Button(
                        "Scrub AI Artifacts",
                        id="btn-scrub-artifacts",
                        variant="warning",
                    )
                    btn_scrub.tooltip = "Report vector count and cache footprint, and scrub stored vectors and model files"
                    yield btn_scrub

                    btn_templates = Button(
                        "Starter Rule Template Gallery",
                        id="btn-open-templates",
                        variant="primary",
                    )
                    btn_templates.tooltip = (
                        "View and apply pre-configured starter rule template packs"
                    )
                    yield btn_templates

                    btn_active_rules = Button(
                        "Active Rule Manager",
                        id="btn-open-rules",
                        variant="primary",
                    )
                    btn_active_rules.tooltip = "Inspect, add, edit, toggle, and delete active rules and policies"
                    yield btn_active_rules

                with TabPane(
                    "Extraction & OCR",
                    id="tab-extraction",
                    classes="modal-body",
                ):
                    vision_section = Vertical(
                        classes="settings-section", id="section-vision-ocr"
                    )
                    vision_section.border_title = "Vision & OCR"
                    with vision_section:
                        with Horizontal(classes="settings-row"):
                            with Vertical(classes="settings-field-col"):
                                yield Label("Vision Engine:", classes="field-label")
                                vision_eng_raw = str(
                                    getattr(self.settings, "VISION_ENGINE", "easyocr")
                                    or "easyocr"
                                ).lower()
                                vision_options = [
                                    ("EasyOCR", "easyocr"),
                                    ("Florence-2", "florence-2"),
                                ]
                                valid_vision = {val for _lbl, val in vision_options}
                                vision_eng_val = (
                                    vision_eng_raw
                                    if vision_eng_raw in valid_vision
                                    else "easyocr"
                                )
                                sel_vision = Select(
                                    options=vision_options,
                                    value=vision_eng_val,
                                    allow_blank=False,
                                    id="select-vision-engine",
                                )
                                sel_vision.tooltip = (
                                    "Visual text and caption extraction backend "
                                    "(EasyOCR or Florence-2)"
                                )
                                setattr(
                                    sel_vision,
                                    "aria_label",
                                    "Visual extraction engine",
                                )
                                yield sel_vision
                            with Vertical(classes="settings-field-col-last"):
                                yield Label("OCR Languages:", classes="field-label")
                                ocr_langs_val = str(
                                    getattr(self.settings, "OCR_LANGUAGES", "en")
                                    or "en"
                                )
                                inp_ocr_langs = Input(
                                    value=ocr_langs_val,
                                    placeholder="en, fr, de",
                                    id="input-ocr-languages",
                                )
                                inp_ocr_langs.tooltip = (
                                    "Comma-separated OCR language codes "
                                    "(alphanumeric and underscores, e.g. en,fr,de)"
                                )
                                yield inp_ocr_langs

                        yield LabeledSwitch(
                            label="Enable OCR GPU Acceleration",
                            value=bool(
                                getattr(self.settings, "OCR_GPU_ENABLED", False)
                            ),
                            switch_id="switch-ocr-gpu-enabled",
                            tooltip="Enable GPU hardware acceleration for EasyOCR and vision extraction when available",
                        )

                        with Horizontal(classes="settings-row"):
                            yield self._compose_numeric_field_col(
                                label="Visual Timeout (seconds):",
                                setting_attr="VISUAL_TIMEOUT",
                                default=30,
                                placeholder="30",
                                input_id="input-visual-timeout",
                                tooltip=(
                                    "Per-file timeout in seconds (> 0) for OCR "
                                    "and vision model extraction"
                                ),
                            )
                            yield self._compose_numeric_field_col(
                                label="Image Max Dimension (px):",
                                setting_attr="IMAGE_MAX_DIMENSION",
                                default=1000,
                                placeholder="1000",
                                input_id="input-image-max-dimension",
                                tooltip=(
                                    "Maximum width or height in pixels (> 0) "
                                    "before downscaling images for OCR/vision"
                                ),
                                is_last=True,
                            )

                        yield Label(
                            "PDF Text Density Threshold (chars/page):",
                            classes="field-label",
                        )
                        density_val = getattr(
                            self.settings, "PDF_TEXT_DENSITY_THRESHOLD", 50
                        )
                        inp_density = Input(
                            value=str(density_val),
                            placeholder="50",
                            id="input-pdf-density-threshold",
                        )
                        inp_density.tooltip = "Pages with fewer embedded characters trigger EasyOCR rasterization fallback"
                        yield inp_density

                        slider_density = DensitySlider(
                            value=int(density_val),
                            min_value=0,
                            max_value=500,
                            step=5,
                            id="slider-pdf-density-threshold",
                        )
                        slider_density.tooltip = (
                            "Adjust PDF text density threshold slider"
                        )
                        yield slider_density

                    audio_section = Vertical(
                        classes="settings-section", id="section-audio-transcription"
                    )
                    audio_section.border_title = "Audio Transcription"
                    with audio_section:
                        yield LabeledSwitch(
                            label="Enable Audio GPU Acceleration",
                            value=bool(
                                getattr(self.settings, "AUDIO_GPU_ENABLED", False)
                            ),
                            switch_id="switch-audio-gpu-enabled",
                            tooltip="Enable GPU hardware acceleration for Whisper audio transcription",
                        )
                        yield Label(
                            "Audio Max Workers (1-64):",
                            classes="field-label",
                        )
                        audio_workers_str = str(
                            getattr(self.settings, "AUDIO_MAX_WORKERS", 2)
                        )
                        inp_audio_workers = Input(
                            value=audio_workers_str,
                            placeholder="2",
                            id="input-audio-max-workers",
                        )
                        inp_audio_workers.tooltip = (
                            "Maximum concurrent worker processes for audio "
                            "transcription (1 to 64)"
                        )
                        yield inp_audio_workers

                    tabular_section = Vertical(
                        classes="settings-section", id="section-tabular-limits"
                    )
                    tabular_section.border_title = "Tabular Extraction Limits"
                    with tabular_section:
                        with Horizontal(classes="settings-row"):
                            yield self._compose_numeric_field_col(
                                label="Max Sheets:",
                                setting_attr="TABULAR_MAX_SHEETS",
                                default=10,
                                placeholder="10",
                                input_id="input-tabular-max-sheets",
                                tooltip=(
                                    "Maximum workbook sheets (> 0) sampled per "
                                    "spreadsheet during tabular extraction"
                                ),
                            )
                            yield self._compose_numeric_field_col(
                                label="Max Rows:",
                                setting_attr="TABULAR_MAX_ROWS",
                                default=10000,
                                placeholder="10000",
                                input_id="input-tabular-max-rows",
                                tooltip=(
                                    "Maximum rows (> 0) read per sheet or CSV "
                                    "during tabular extraction"
                                ),
                            )
                            yield self._compose_numeric_field_col(
                                label="Max Characters:",
                                setting_attr="TABULAR_MAX_CHARACTERS",
                                default=50000,
                                placeholder="50000",
                                input_id="input-tabular-max-characters",
                                tooltip=(
                                    "Maximum total extracted characters (> 0) "
                                    "retained per tabular document"
                                ),
                                is_last=True,
                            )

                with TabPane(
                    "Watchers",
                    id="tab-daemon",
                    classes="modal-body",
                ):
                    yield Label(
                        "Watched Directories (comma-separated):",
                        classes="field-label",
                    )
                    watch_dirs = getattr(self.settings, "WATCH_DIRECTORIES", [])
                    watch_dirs_str = (
                        ", ".join(watch_dirs)
                        if isinstance(watch_dirs, (list, tuple, set))
                        else str(watch_dirs or "")
                    )
                    inp_watch_dirs = Input(
                        value=watch_dirs_str,
                        placeholder="/path/to/Downloads, /path/to/Inbox",
                        id="input-watch-directories",
                    )
                    inp_watch_dirs.tooltip = "Comma-separated absolute directories monitored by background watchdog daemons"
                    yield inp_watch_dirs

                    yield Label(
                        "Daemon Debounce Delay (seconds):",
                        classes="field-label",
                    )
                    debounce_val = getattr(self.settings, "DEBOUNCE_DELAY", 0.6)
                    inp_debounce = Input(
                        value=str(debounce_val),
                        placeholder="0.6",
                        id="input-debounce-delay",
                    )
                    inp_debounce.tooltip = "Initial wait time in seconds (> 0 and <= Max Debounce) before processing file events"
                    yield inp_debounce

                    yield Label(
                        "Daemon Max Debounce Delay (seconds):",
                        classes="field-label",
                    )
                    max_debounce_val = getattr(self.settings, "MAX_DEBOUNCE_DELAY", 5.0)
                    inp_max_debounce = Input(
                        value=str(max_debounce_val),
                        placeholder="5.0",
                        id="input-max-debounce-delay",
                    )
                    inp_max_debounce.tooltip = "Maximum ceiling in seconds (>= Debounce Delay) during continuous bursts"
                    yield inp_max_debounce

            yield Static(
                "",
                id="lbl-settings-error",
                classes="settings-error hidden",
                markup=False,
            )
            with Horizontal(classes="button-row"):
                btn_cancel = Button("Cancel", id="btn-cancel", variant="default")
                btn_cancel.tooltip = "Cancel settings modification and close dialog"
                yield btn_cancel
                btn_model_mgr = Button(
                    "Model Manager", id="btn-model-mgr", variant="primary"
                )
                btn_model_mgr.tooltip = (
                    "Open dedicated interactive model management modal"
                )
                yield btn_model_mgr
                btn_help = Button("Help", id="btn-help", variant="warning")
                btn_help.tooltip = "Open settings configuration troubleshooting guide"
                yield btn_help
                btn_save = Button("Save Settings", id="btn-save", variant="primary")
                btn_save.tooltip = "Save modified application settings"
                yield btn_save

    def _format_ai_readiness_texts(
        self, onnx_state: dict[str, Any], gen_state: dict[str, Any]
    ) -> tuple[str, str, str]:
        """Format ONNX and GGUF readiness summary and setup guidance strings."""
        onnx_verified = bool(onnx_state.get("verified", False))
        onnx_rt = bool(onnx_state.get("onnxruntime_available", False))
        if onnx_verified and onnx_rt:
            onnx_txt = (
                "ONNX Embeddings: Ready (powers Standard Semantic & AI Assisted Naming)"
            )
        elif onnx_verified and not onnx_rt:
            onnx_txt = "ONNX Embeddings: Weights present, missing 'smart-autosorter[ml]' runtime"
        else:
            onnx_txt = "ONNX Embeddings: Not downloaded (use Model Manager; TF-IDF fallback active)"

        gen_status = str(gen_state.get("status") or "NOT_CONFIGURED")
        if gen_state.get("ready"):
            gguf_name = os.path.basename(
                str(
                    gen_state.get("gguf_file")
                    or gen_state.get("model_path")
                    or "model.gguf"
                )
            )
            gguf_txt = f"Generative AI (GGUF): Ready ({gguf_name} + llama_cpp)"
            guidance_txt = ""
        elif gen_status == "MISSING_ML_EXTRA":
            gguf_txt = "Generative AI (GGUF): Disabled — llama-cpp-python missing"
            guidance_txt = (
                "Generative AI setup: local GGUF found via Model Manager "
                "(GENERATIVE_MODEL_PATH), but llama_cpp is missing. "
                "Install 'smart-autosorter[ml]' (uv sync --extra ml)."
            )
        elif gen_status == "INVALID_WEIGHTS":
            gguf_txt = "Generative AI (GGUF): Disabled — invalid local GGUF weights"
            guidance_txt = (
                f"{gen_state.get('detail') or 'Invalid GGUF weights.'} "
                "Open Model Manager to set GENERATIVE_MODEL_PATH to a valid .gguf file "
                "and install 'smart-autosorter[ml]'."
            )
        else:
            gguf_txt = (
                "Generative AI (GGUF): Disabled — local GGUF weights not configured"
            )
            guidance_txt = (
                "Generative AI setup: open Model Manager to set GENERATIVE_MODEL_PATH "
                "to a local .gguf file and install 'smart-autosorter[ml]' (uv sync --extra ml)."
            )
        return onnx_txt, gguf_txt, guidance_txt

    def _apply_generative_select_gate(self) -> None:
        """Refresh generative option label and enable/disable it in #select-strategy."""
        from textual.widgets._select import SelectOverlay

        try:
            sel = self.query_one("#select-strategy", Select)
            overlay = sel.query_one(SelectOverlay)
            expected_label = (
                _GEN_STRATEGY_READY_LABEL
                if self._generative_ready
                else _GEN_STRATEGY_UNAVAILABLE_LABEL
            )
            raw_options = list(getattr(sel, "_options", []))
            needs_label_refresh = any(
                val == "generative" and str(prompt) != expected_label
                for prompt, val in raw_options
            )
            if needs_label_refresh:
                current_val = sel.value
                rebuilt_options: list[tuple[Any, Any]] = []
                for prompt, val in raw_options:
                    if _is_select_blank(val):
                        continue
                    if val == "generative":
                        rebuilt_options.append((expected_label, val))
                    else:
                        rebuilt_options.append((prompt, val))
                target_val: Any = (
                    current_val
                    if not _is_select_blank(current_val)
                    and any(val == current_val for _p, val in rebuilt_options)
                    else self._last_valid_strategy
                )
                prevent_ctx = (
                    sel.prevent(Select.Changed)
                    if hasattr(sel, "prevent")
                    else contextlib.nullcontext()
                )
                self._syncing_strategy_select = True
                try:
                    with prevent_ctx:
                        sel.set_options(rebuilt_options)
                        if any(val == target_val for _p, val in rebuilt_options):
                            sel.value = target_val
                finally:
                    self._syncing_strategy_select = False
                overlay = sel.query_one(SelectOverlay)

            for idx, (_prompt, val) in enumerate(getattr(sel, "_options", [])):
                if val == "generative":
                    if self._generative_ready:
                        overlay.enable_option_at_index(idx)
                    else:
                        overlay.disable_option_at_index(idx)
                    break
        except (NoMatches, LookupError, AttributeError, IndexError):
            return

    def _apply_ai_readiness_states(
        self, onnx_state: dict[str, Any], gen_state: dict[str, Any]
    ) -> None:
        """Apply fetched ONNX and GGUF readiness states to widgets on the main loop."""
        if not self.is_mounted:
            return
        self._generative_state = gen_state
        self._generative_ready = bool(gen_state.get("ready", False))
        if self._generative_ready:
            strat = str(
                getattr(self.settings, "SORTING_STRATEGY", "default") or "default"
            )
            if strat == "generative":
                self._last_valid_strategy = "generative"
        onnx_txt, gguf_txt, guidance_txt = self._format_ai_readiness_texts(
            onnx_state, gen_state
        )
        try:
            self.query_one("#lbl-onnx-readiness", Label).update(onnx_txt)
            self.query_one("#lbl-gguf-readiness", Label).update(gguf_txt)
            lbl_guidance = self.query_one("#lbl-gguf-setup-guidance", Label)
            lbl_guidance.update(guidance_txt)
            lbl_guidance.display = bool(guidance_txt)
        except (NoMatches, LookupError, AttributeError):
            pass
        self._apply_generative_select_gate()

    async def _load_ai_readiness_async(
        self, generation: int, *, force: bool = False
    ) -> None:
        """Off-thread worker coroutine that refreshes ONNX and GGUF readiness."""
        import asyncio

        from smart_autosorter.ui.ai_runtime import get_model_inspection_coordinator

        coordinator = get_model_inspection_coordinator()
        try:
            onnx_state, gen_state = await asyncio.gather(
                coordinator.get_ai_runtime_state(self.settings, force=force),
                coordinator.inspect_generative_runtime_state(
                    self.settings, force=force
                ),
            )
        except (OSError, RuntimeError, ValueError, TypeError, AttributeError, KeyError):
            return
        if not self.is_mounted or generation != self._ai_readiness_generation:
            return
        self._apply_ai_readiness_states(onnx_state, gen_state)

    def _refresh_ai_readiness_ui(self, *, force: bool = False) -> None:
        """Schedule off-thread ONNX and GGUF readiness refresh and synchronize strategy gate."""
        from functools import partial

        from smart_autosorter.ui.ai_runtime import get_model_inspection_coordinator

        if not self.is_attached:
            return
        coordinator = get_model_inspection_coordinator()
        generation = coordinator.next_generation()
        self._ai_readiness_generation = generation
        try:
            self.run_worker(
                partial(self._load_ai_readiness_async, generation, force=force),
                name="settings_ai_readiness",
                group="settings_ai_readiness",
                exclusive=False,
            )
        except (RuntimeError, LookupError, AttributeError):
            return

    def on_mount(self) -> None:
        """Focus initial input field on mount and emit announcement."""
        super().on_mount()
        self._apply_generative_select_gate()
        self._refresh_ai_readiness_ui()
        self._baseline_snapshot = self._capture_settings_snapshot()
        self.query_one("#input-protected", Input).focus(scroll_visible=False)
        self.query_one(".modal-box", ModalBox).scroll_home(
            animate=False, immediate=True
        )
        for sw_id in (
            "#switch-character-key-shortcuts",
            "#switch-quarantine-critical",
            "#switch-quarantine-high",
            "#switch-ocr-gpu-enabled",
            "#switch-audio-gpu-enabled",
        ):
            try:
                sw = self.query_one(sw_id, Switch)
                self._announced_switch_values[sw_id] = bool(sw.value)
                self.watch(
                    sw,
                    "value",
                    lambda val, sid=sw_id: self._announce_switch_toggle(sid, bool(val)),
                    init=False,
                )
            except Exception:
                pass
        self.announce("Opened application settings dialog.")

    def _announce_switch_toggle(self, switch_id: str, value: bool) -> None:
        """Emit deduplicated accessibility announcement when a settings switch changes."""
        if self._announced_switch_values.get(switch_id) == value:
            return
        self._announced_switch_values[switch_id] = value
        state_str = "enabled" if value else "disabled"
        if not hasattr(self, "announce"):
            return
        if switch_id == "#switch-character-key-shortcuts":
            self.announce(f"Character key shortcuts {state_str}.", priority="polite")
        elif switch_id == "#switch-quarantine-critical":
            self.announce(
                f"Automatic CRITICAL sensitivity quarantine {state_str}.",
                priority="polite",
            )
        elif switch_id == "#switch-quarantine-high":
            self.announce(
                f"Automatic HIGH sensitivity quarantine {state_str}.",
                priority="polite",
            )
        elif switch_id == "#switch-ocr-gpu-enabled":
            self.announce(
                f"OCR GPU acceleration {state_str}.",
                priority="polite",
            )
        elif switch_id == "#switch-audio-gpu-enabled":
            self.announce(
                f"Audio GPU acceleration {state_str}.",
                priority="polite",
            )

    def _get_scoped_rule_settings(self) -> Any:
        """Resolve folder-scoped settings for rule dialogs when a workspace folder is active."""
        from smart_autosorter.config import resolve_scoped_settings

        get_active_fn = (
            getattr(self.app, "get_active_settings", None)
            if hasattr(self, "app") and self.app
            else None
        )
        if callable(get_active_fn):
            return get_active_fn()
        base_dir = (
            getattr(self.app, "base_dir", None)
            if hasattr(self, "app") and self.app
            else None
        )
        return resolve_scoped_settings(self.settings, base_dir, fallback_to_global=True)

    @on(Button.Pressed, "#btn-open-templates")
    def action_open_templates(self) -> None:
        """Open starter rule template gallery modal."""
        self.app.push_screen(TemplateGalleryModal(self._get_scoped_rule_settings()))

    @on(Button.Pressed, "#btn-open-rules")
    def action_open_active_rules(self) -> None:
        """Open active rule manager modal."""
        from smart_autosorter.ui.modals.rules import ActiveRuleManagerModal

        def on_rules_closed(mutated: bool | None = None) -> None:
            if mutated:
                update_fn = getattr(self.app, "update_status", None)
                if callable(update_fn):
                    update_fn()
                if getattr(self.app, "base_dir", None):
                    scan_fn = getattr(self.app, "action_scan_directory", None)
                    if callable(scan_fn):
                        scan_fn()

        self.app.push_screen(
            ActiveRuleManagerModal(self._get_scoped_rule_settings()), on_rules_closed
        )

    @on(DensitySlider.Changed, "#slider-pdf-density-threshold")
    def _on_density_slider_changed(self, event: DensitySlider.Changed) -> None:
        try:
            inp = self.query_one("#input-pdf-density-threshold", Input)
            if inp.value != str(event.value):
                inp.value = str(event.value)
        except Exception:
            pass

    @on(Input.Changed, "#input-pdf-density-threshold")
    def _on_density_input_changed(self, event: Input.Changed) -> None:
        try:
            val = int(event.value.strip())
            slider = self.query_one("#slider-pdf-density-threshold", DensitySlider)
            if slider.value != val and slider.min_value <= val <= slider.max_value:
                slider.value = val
        except Exception:
            pass

    @on(Button.Pressed, "#btn-scrub-artifacts")
    def action_scrub_artifacts(self) -> None:
        """Open Scrub AI Artifacts confirmation modal."""
        db_inst = getattr(self.app, "db", None) if hasattr(self, "app") else None
        v_count = _get_vector_count(db_inst)
        footprint_mb = _get_model_cache_footprint_mb()

        def _on_scrub_modal_result(confirmed: bool | None) -> None:
            if confirmed:
                self._execute_scrub_and_purge()

        if hasattr(self, "app") and self.app:
            self.app.push_screen(
                ScrubArtifactsModal(v_count, footprint_mb), _on_scrub_modal_result
            )

    def _set_ai_assisted_switch_enabled(
        self, enabled: bool, value: bool | None = None
    ) -> None:
        """Synchronize disabled and value state on #switch-ai-assisted-naming and its row."""
        try:
            sw = self.query_one("#switch-ai-assisted-naming", Switch)
        except (NoMatches, LookupError, AttributeError):
            return
        self._syncing_ai_switches = True
        try:
            sw.disabled = not enabled
            if sw.parent is not None and isinstance(sw.parent, LabeledSwitch):
                sw.parent.disabled = not enabled
            if value is not None:
                if bool(sw.value) != bool(value):
                    self._pending_programmatic_ai_switch_values.append(bool(value))
                sw.value = value
        finally:
            self._syncing_ai_switches = False

    def _set_programmatic_scan_depth(self, inp_depth: Input, new_value: str) -> None:
        """Assign Max Scan Depth programmatically without marking it as a user edit."""
        if inp_depth.value == new_value:
            return
        self._pending_programmatic_scan_depths.append(new_value)
        self._syncing_scan_depth_promotion = True
        try:
            inp_depth.value = new_value
        finally:
            self._syncing_scan_depth_promotion = False

    @on(Input.Changed)
    def _on_any_input_changed(self, event: Input.Changed) -> None:
        """Clear stale validation error when the user edits any Input control."""
        if self._syncing_scan_depth_promotion:
            return
        if (
            event.input.id == "input-scan-max-depth"
            and self._pending_programmatic_scan_depths
            and event.value == self._pending_programmatic_scan_depths[0]
        ):
            return
        event_time = getattr(event, "time", None)
        if (
            isinstance(event_time, (int, float))
            and event_time < self._last_error_reported_at
        ):
            return
        self._clear_settings_error()

    @on(Select.Changed)
    def _on_any_select_changed(self, event: Select.Changed) -> None:
        """Clear stale validation error when the user changes any Select control."""
        if self._syncing_strategy_select:
            return
        if (
            event.select.id == "select-strategy"
            and self._pending_programmatic_strategy_values
            and event.value == self._pending_programmatic_strategy_values[0]
        ):
            self._pending_programmatic_strategy_values.pop(0)
            return
        event_time = getattr(event, "time", None)
        if (
            isinstance(event_time, (int, float))
            and event_time < self._last_error_reported_at
        ):
            return
        self._clear_settings_error()

    @on(Switch.Changed)
    def _on_any_switch_changed(self, event: Switch.Changed) -> None:
        """Clear stale validation error when the user toggles any Switch control."""
        if self._syncing_ai_switches:
            return
        if (
            event.switch.id == "switch-ai-assisted-naming"
            and self._pending_programmatic_ai_switch_values
            and bool(event.value) == self._pending_programmatic_ai_switch_values[0]
        ):
            self._pending_programmatic_ai_switch_values.pop(0)
            return
        if (
            event.switch.id == "switch-ai-consent"
            and self._pending_programmatic_consent_switch_values
            and bool(event.value) == self._pending_programmatic_consent_switch_values[0]
        ):
            return
        event_time = getattr(event, "time", None)
        if (
            isinstance(event_time, (int, float))
            and event_time < self._last_error_reported_at
        ):
            return
        self._clear_settings_error()

    @on(Switch.Changed, "#switch-preserve-hierarchy")
    def _on_preserve_hierarchy_changed(self, event: Switch.Changed) -> None:
        """Promote Max Scan Depth from 0 to 5 when Preserve Folder Hierarchy is toggled on."""
        if not event.value:
            return
        try:
            inp_depth = self.query_one("#input-scan-max-depth", Input)
        except (NoMatches, LookupError, AttributeError):
            return
        if inp_depth.value.strip() == "0":
            self._set_programmatic_scan_depth(inp_depth, "5")
            self._preserve_hierarchy_promoted_depth = True
            self.announce(
                "Max Scan Depth promoted from 0 to 5 for Preserve Folder Hierarchy."
            )

    @on(Input.Changed, "#input-scan-max-depth")
    def _on_scan_max_depth_changed(self, event: Input.Changed) -> None:
        """Track explicit user edits to Max Scan Depth."""
        if self._syncing_scan_depth_promotion:
            return
        if (
            self._pending_programmatic_scan_depths
            and event.value == self._pending_programmatic_scan_depths[0]
        ):
            self._pending_programmatic_scan_depths.pop(0)
            return
        self._scan_depth_edited_by_user = True

    @on(Switch.Changed, "#switch-ai-assisted-naming")
    def on_ai_assisted_naming_changed(self, event: Switch.Changed) -> None:
        """Record explicit user toggles on AI Assisted Naming."""
        if self._syncing_ai_switches:
            return
        self._ai_assisted_naming_touched = True
        self._remembered_ai_assisted_val = bool(event.value)
        state_str = "enabled" if event.value else "disabled"
        if hasattr(self, "announce"):
            self.announce(f"AI assisted naming {state_str}.", priority="polite")

    @on(Select.Changed, "#select-strategy")
    def on_strategy_changed(self, event: Select.Changed) -> None:
        """Enforce local GGUF readiness gate on Generative AI without mutating AI Assisted Naming."""
        if self._syncing_strategy_select:
            return
        selected_val = "default" if _is_select_blank(event.value) else str(event.value)
        if selected_val == "generative" and not self._generative_ready:
            if event.select.value != self._last_valid_strategy:
                self._pending_programmatic_strategy_values.append(
                    self._last_valid_strategy
                )
            self._syncing_strategy_select = True
            try:
                cast(Select[str], event.select).value = self._last_valid_strategy
            finally:
                self._syncing_strategy_select = False
            msg = (
                "Generative AI is unavailable: open Model Manager to set GENERATIVE_MODEL_PATH "
                "to a valid local .gguf model and install 'smart-autosorter[ml]'."
            )
            from smart_autosorter.ui.notifications import notify

            notify(msg, type="warning")
            if hasattr(self, "announce"):
                self.announce(msg, priority="assertive")
            return
        self._last_valid_strategy = selected_val

    @on(Switch.Changed, "#switch-ai-consent")
    def on_ai_consent_changed(self, event: Switch.Changed) -> None:
        """Prompt user confirmation when AI consent switch is toggled off."""
        if self._syncing_ai_switches:
            return
        if (
            self._pending_programmatic_consent_switch_values
            and bool(event.value) == self._pending_programmatic_consent_switch_values[0]
        ):
            self._pending_programmatic_consent_switch_values.pop(0)
            return
        if event.value:
            self._staged_consent_revocation = False
            self._set_ai_assisted_switch_enabled(
                True, value=self._remembered_ai_assisted_val
            )
            return

        self._set_ai_assisted_switch_enabled(False, value=False)

        from smart_autosorter.ui.modals.consent_coordinator import (
            prompt_consent_revocation,
        )

        def _on_confirm() -> None:
            self._staged_consent_revocation = True
            self._set_ai_assisted_switch_enabled(False, value=False)
            if hasattr(self, "announce"):
                self.announce(
                    "AI consent revocation staged; save settings to apply.",
                    priority="polite",
                )

        def _on_cancel() -> None:
            self._staged_consent_revocation = False
            event.switch.value = True

        prompt_consent_revocation(
            self,
            on_confirm=_on_confirm,
            on_cancel=_on_cancel,
        )

    @on(Switch.Changed, "#switch-character-key-shortcuts")
    def on_character_shortcuts_changed(self, event: Switch.Changed) -> None:
        """Announce shortcut status update when single-character shortcuts switch is toggled."""
        self._announce_switch_toggle(
            "#switch-character-key-shortcuts", bool(event.value)
        )

    @on(Switch.Changed, "#switch-quarantine-critical")
    def on_quarantine_critical_changed(self, event: Switch.Changed) -> None:
        """Announce status update when CRITICAL sensitivity auto-quarantine switch is toggled."""
        self._announce_switch_toggle("#switch-quarantine-critical", bool(event.value))

    @on(Switch.Changed, "#switch-quarantine-high")
    def on_quarantine_high_changed(self, event: Switch.Changed) -> None:
        """Announce status update when HIGH sensitivity auto-quarantine switch is toggled."""
        self._announce_switch_toggle("#switch-quarantine-high", bool(event.value))

    def _execute_scrub_and_purge(self) -> None:
        """Execute download cancellation, model unload, vector scrubbing, and cache purging."""
        from smart_autosorter.ui.modals.consent_coordinator import (
            execute_scrub_and_purge,
        )

        execute_scrub_and_purge(self)

    def _clear_settings_error(self) -> None:
        """Clear and hide inline settings validation error banner."""
        with contextlib.suppress(NoMatches, LookupError, AttributeError):
            err_lbl = self.query_one("#lbl-settings-error", Static)
            err_lbl.update("")
            err_lbl.add_class("hidden")

    def _compose_numeric_field_col(
        self,
        *,
        label: str,
        setting_attr: str,
        default: int | float,
        placeholder: str,
        input_id: str,
        tooltip: str,
        is_last: bool = False,
    ) -> Vertical:
        """Build a labeled numeric Input column for horizontal settings rows."""
        col_class = "settings-field-col-last" if is_last else "settings-field-col"
        inp = Input(
            value=str(getattr(self.settings, setting_attr, default)),
            placeholder=placeholder,
            id=input_id,
        )
        inp.tooltip = tooltip
        return Vertical(
            Label(label, classes="field-label"),
            inp,
            classes=col_class,
        )

    def _read_switch_value(
        self,
        selector: str,
        setting_attr: str | None = None,
        *,
        default: bool = False,
    ) -> bool:
        """Read a Switch widget boolean value, falling back to settings or default."""
        try:
            return bool(self.query_one(selector, Switch).value)
        except (NoMatches, LookupError, AttributeError):
            if setting_attr is not None:
                return bool(getattr(self.settings, setting_attr, default))
            return bool(default)

    def _read_select_setting(
        self,
        selector: str,
        setting_attr: str,
        default: str,
    ) -> str:
        """Read a Select widget string value, falling back to settings or default."""
        fallback = str(getattr(self.settings, setting_attr, default) or default)
        try:
            return _read_select_value(self.query_one(selector, Select), fallback)
        except (NoMatches, LookupError, AttributeError):
            return fallback

    def _read_input_text(
        self,
        selector: str,
        setting_attr: str | None = None,
        *,
        default: str = "",
        strip: bool = True,
    ) -> str:
        """Read an Input widget text value, falling back to settings or default."""
        try:
            raw = self.query_one(selector, Input).value
        except (NoMatches, LookupError, AttributeError):
            if setting_attr is not None:
                raw_attr = getattr(self.settings, setting_attr, default)
                raw = default if raw_attr is None else str(raw_attr)
            else:
                raw = default
        return raw.strip() if strip else raw

    def _parse_int_setting(
        self,
        selector: str,
        setting_attr: str,
        *,
        default: int,
        error_message: str,
        min_value: int | None = None,
        max_value: int | None = None,
    ) -> int | None:
        """Read, parse, and validate a bounded integer Input setting."""
        raw = self._read_input_text(selector, setting_attr, default=str(default))
        try:
            val = int(raw)
        except ValueError:
            self._report_settings_error(
                error_message.replace("{value}", raw), widget_id=selector
            )
            return None
        if (min_value is not None and val < min_value) or (
            max_value is not None and val > max_value
        ):
            self._report_settings_error(
                error_message.replace("{value}", raw), widget_id=selector
            )
            return None
        return val

    def _parse_float_setting(
        self,
        selector: str,
        setting_attr: str,
        *,
        default: float,
        error_message: str,
        min_value: float | None = None,
        max_value: float | None = None,
        exclusive_min: bool = False,
    ) -> float | None:
        """Read, parse, and validate a finite bounded float Input setting."""
        raw = self._read_input_text(selector, setting_attr, default=str(default))
        try:
            val = float(raw)
        except ValueError:
            self._report_settings_error(
                error_message.replace("{value}", raw), widget_id=selector
            )
            return None
        if not math.isfinite(val):
            self._report_settings_error(
                error_message.replace("{value}", raw), widget_id=selector
            )
            return None
        if min_value is not None and (
            val <= min_value if exclusive_min else val < min_value
        ):
            self._report_settings_error(
                error_message.replace("{value}", raw), widget_id=selector
            )
            return None
        if max_value is not None and val > max_value:
            self._report_settings_error(
                error_message.replace("{value}", raw), widget_id=selector
            )
            return None
        return val

    def _report_settings_error(
        self, message: str, widget_id: str | None = None
    ) -> None:
        """Show inline validation error, focus invalid control/tab, and announce."""
        self._last_error_reported_at = time.monotonic()
        help_url = f"{TROUBLESHOOTING_URL}#settings-configuration"
        self._show_help_button(help_url)
        from smart_autosorter.ui.notifications import notify

        err_msg = f"Settings error: {message}"
        with contextlib.suppress(NoMatches, LookupError, AttributeError):
            err_lbl = self.query_one("#lbl-settings-error", Static)
            err_lbl.update(err_msg)
            err_lbl.remove_class("hidden")
        if widget_id:
            selector = widget_id if widget_id.startswith("#") else f"#{widget_id}"
            with contextlib.suppress(NoMatches, LookupError, AttributeError):
                target = self.query_one(selector)
                pane: TabPane | None = None
                parent = getattr(target, "parent", None)
                while parent is not None:
                    if isinstance(parent, TabPane):
                        pane = parent
                        break
                    parent = getattr(parent, "parent", None)
                if pane is not None and pane.id:
                    with contextlib.suppress(NoMatches, LookupError, AttributeError):
                        tabs = self.query_one("#settings-tabbed-content", TabbedContent)
                        if tabs.active != pane.id:
                            tabs.active = pane.id
                scroll_fn = getattr(target, "scroll_visible", None)
                if callable(scroll_fn):
                    scroll_fn(animate=False)
                focus_fn = getattr(target, "focus", None)
                if callable(focus_fn):
                    focus_fn()
        notify(err_msg, type="error", help_url=help_url)
        self.announce(err_msg, help_url=help_url)

    def _dry_run_settings_model(
        self, payload: dict[str, Any]
    ) -> tuple[str, str | None] | None:
        """Dry-run payload against a deep copy of ``self.settings._settings_model``.

        Returns ``(error_message, widget_id)`` when model validation fails, or
        ``None`` when validation succeeds (or no Pydantic model is attached).
        """
        model_obj = getattr(self.settings, "_settings_model", None)
        model_copy_fn = getattr(model_obj, "model_copy", None)
        if model_obj is None or not callable(model_copy_fn):
            return None

        from pydantic import ValidationError

        candidate_model = model_copy_fn(deep=True)
        ordered_keys = [
            key
            for key in payload
            if key not in ("DEBOUNCE_DELAY", "MAX_DEBOUNCE_DELAY")
        ]
        current_max_deb = float(getattr(candidate_model, "MAX_DEBOUNCE_DELAY", 5.0))
        incoming_max_deb = payload.get("MAX_DEBOUNCE_DELAY")
        if (
            isinstance(incoming_max_deb, (int, float))
            and float(incoming_max_deb) >= current_max_deb
        ):
            debounce_order = ("MAX_DEBOUNCE_DELAY", "DEBOUNCE_DELAY")
        else:
            debounce_order = ("DEBOUNCE_DELAY", "MAX_DEBOUNCE_DELAY")
        for deb_key in debounce_order:
            if deb_key in payload:
                ordered_keys.append(deb_key)

        for key in ordered_keys:
            if getattr(candidate_model, key, _MISSING) is _MISSING:
                continue
            try:
                setattr(candidate_model, key, payload[key])
            except ValidationError as exc:
                first_err = (
                    exc.errors()[0].get("msg", str(exc)) if exc.errors() else str(exc)
                )
                return f"{key}: {first_err}", _SETTING_KEY_TO_WIDGET_ID.get(key)
            except ValueError as exc:
                return f"{key}: {exc}", _SETTING_KEY_TO_WIDGET_ID.get(key)
        return None

    @on(Input.Submitted)
    @on(Button.Pressed, "#btn-save")
    def action_save(self) -> None:
        """Save settings and dismiss modal."""
        from smart_autosorter.config import Settings

        p_str = self._read_input_text(
            "#input-protected",
            default=", ".join(
                str(p)
                for p in (getattr(self.settings, "PROTECTED_PATHS", []) or [])
                if p
            ),
            strip=False,
        )
        raw_p_list = [p.strip() for p in p_str.split(",") if p.strip()]
        expanded_p_list = [
            os.path.expanduser(p) if p.startswith("~") else p for p in raw_p_list
        ]
        try:
            p_list = Settings.validate_protected_paths(expanded_p_list)
        except ValueError as e:
            self._report_settings_error(str(e), widget_id="#input-protected")
            return

        i_str = self._read_input_text(
            "#input-ignored",
            default=", ".join(
                str(i)
                for i in (getattr(self.settings, "IGNORED_EXTENSIONS", []) or [])
                if i
            ),
            strip=False,
        )
        raw_i_list = [i.strip() for i in i_str.split(",") if i.strip()]
        try:
            i_list = Settings.validate_ignored_extensions(raw_i_list)
        except ValueError as e:
            self._report_settings_error(str(e), widget_id="#input-ignored")
            return

        ign_dirs_raw = self._read_input_text(
            "#input-ignored-dirs",
            default=", ".join(
                str(d) for d in (getattr(self.settings, "IGNORED_DIRS", []) or []) if d
            ),
            strip=False,
        )
        raw_ign_dirs = [d.strip() for d in ign_dirs_raw.split(",") if d.strip()]
        try:
            ign_dirs_list = Settings.validate_ignored_dirs(raw_ign_dirs)
        except ValueError as e:
            self._report_settings_error(str(e), widget_id="#input-ignored-dirs")
            return

        protect_project_dirs = self._read_switch_value(
            "#switch-protect-project-dirs", "PROTECT_PROJECT_DIRS", default=True
        )
        respect_sortifyignore = self._read_switch_value(
            "#switch-respect-sortifyignore", "RESPECT_SORTIFYIGNORE", default=True
        )

        conc = self._parse_int_setting(
            "#input-concurrency",
            "MAX_WORKERS",
            default=4,
            min_value=1,
            max_value=64,
            error_message="Worker concurrency must be between 1 and 64.",
        )
        if conc is None:
            return

        max_f = self._parse_int_setting(
            "#input-max-folders",
            "MAX_FOLDERS",
            default=12,
            min_value=1,
            max_value=50,
            error_message="Max folders must be between 1 and 50.",
        )
        if max_f is None:
            return

        pdf_density = self._parse_int_setting(
            "#input-pdf-density-threshold",
            "PDF_TEXT_DENSITY_THRESHOLD",
            default=50,
            min_value=0,
            error_message="PDF text density threshold must be non-negative.",
        )
        if pdf_density is None:
            return

        strat = self._read_select_setting(
            "#select-strategy", "SORTING_STRATEGY", "default"
        )
        if strat == "generative" and not self._generative_ready:
            self._report_settings_error(
                "Generative AI requires valid local GGUF weights configured via Model Manager "
                "(GENERATIVE_MODEL_PATH) and optional ML extras ('smart-autosorter[ml]').",
                widget_id="#select-strategy",
            )
            return

        clin_renaming = self._read_switch_value(
            "#switch-clinical-renaming", "CLINICAL_SMART_RENAMING", default=False
        )
        ctx_renaming = self._read_switch_value(
            "#switch-contextual-renaming", "CONTEXTUAL_RENAMING", default=False
        )
        speak = self._read_switch_value(
            "#switch-speak-announcements", "SPEAK_ANNOUNCEMENTS", default=False
        )
        char_shortcuts = self._read_switch_value(
            "#switch-character-key-shortcuts",
            "ENABLE_CHARACTER_KEY_SHORTCUTS",
            default=True,
        )
        ai_consent = self._read_switch_value(
            "#switch-ai-consent", "AI_CONSENT_GRANTED", default=False
        )

        conflict_pol = self._read_select_setting(
            "#select-conflict-policy", "CONFLICT_POLICY", "rename"
        )
        duplicate_action = self._read_select_setting(
            "#select-duplicate-action", "DUPLICATE_ACTION", "off"
        )
        detect_original_by = self._read_select_setting(
            "#select-detect-original-by", "DETECT_ORIGINAL_BY", "first_seen"
        )

        q_dir_raw = self._read_input_text(
            "#input-quarantine-dir",
            "QUARANTINE_DIR_NAME",
            default="_Compliance_Quarantine",
        )
        q_dir_str = q_dir_raw or "_Compliance_Quarantine"
        from smart_autosorter.core.path_utils import validate_target_path

        try:
            if any(ch in q_dir_str for ch in ("*", "?", "[", "]")):
                raise ValueError(
                    "Wildcard characters are not allowed in quarantine folder name."
                )
            validate_target_path(q_dir_str, keyword="QUARANTINE_DIR_NAME")
        except ValueError as e:
            self._report_settings_error(
                f"Invalid quarantine folder name: {e}",
                widget_id="#input-quarantine-dir",
            )
            return

        existing_ratings_upper = {
            str(r).upper()
            for r in (getattr(self.settings, "AUTO_QUARANTINE_RATINGS", []) or [])
            if r
        }
        existing_ratings = [
            str(r).upper()
            for r in (getattr(self.settings, "AUTO_QUARANTINE_RATINGS", []) or [])
            if r and str(r).upper() not in ("CRITICAL", "HIGH")
        ]
        q_crit = self._read_switch_value(
            "#switch-quarantine-critical",
            default="CRITICAL" in existing_ratings_upper,
        )
        q_high = self._read_switch_value(
            "#switch-quarantine-high",
            default="HIGH" in existing_ratings_upper,
        )
        auto_quarantine_ratings: list[str] = []
        if q_crit:
            auto_quarantine_ratings.append("CRITICAL")
        if q_high:
            auto_quarantine_ratings.append("HIGH")
        for extra_r in existing_ratings:
            if extra_r not in auto_quarantine_ratings:
                auto_quarantine_ratings.append(extra_r)

        cleanup_empty = self._read_switch_value(
            "#switch-cleanup-empty-folders", "CLEANUP_EMPTY_FOLDERS", default=True
        )
        preserve_hier = self._read_switch_value(
            "#switch-preserve-hierarchy", "PRESERVE_HIERARCHY", default=False
        )

        scan_max_depth = self._parse_int_setting(
            "#input-scan-max-depth",
            "SCAN_MAX_DEPTH",
            default=0,
            min_value=0,
            max_value=20,
            error_message=(
                "Invalid Max Scan Depth '{value}'. Expected an integer from 0 to 20."
            ),
        )
        if scan_max_depth is None:
            return

        if preserve_hier and scan_max_depth == 0:
            was_previously_enabled = bool(
                getattr(self.settings, "PRESERVE_HIERARCHY", False)
            )
            if (
                not was_previously_enabled
                and not self._preserve_hierarchy_promoted_depth
                and not self._scan_depth_edited_by_user
            ):
                scan_max_depth = 5
                self._preserve_hierarchy_promoted_depth = True
                with contextlib.suppress(NoMatches, LookupError, AttributeError):
                    self._set_programmatic_scan_depth(
                        self.query_one("#input-scan-max-depth", Input), "5"
                    )
            else:
                self._report_settings_error(
                    "Max Scan Depth must be at least 1 when Preserve Folder Hierarchy is enabled.",
                    widget_id="#input-scan-max-depth",
                )
                return

        rename_pat_raw = self._read_input_text(
            "#input-rename-pattern", "RENAME_PATTERN", default=""
        )
        if rename_pat_raw:
            from smart_autosorter.core.path_utils import ILLEGAL_PATH_CHARS_SET

            if (
                "/" in rename_pat_raw
                or "\\" in rename_pat_raw
                or ".." in rename_pat_raw
                or "\x00" in rename_pat_raw
                or any(ch in ILLEGAL_PATH_CHARS_SET for ch in rename_pat_raw)
            ):
                self._report_settings_error(
                    "Default rename template cannot contain path separators, '..', "
                    "null bytes, or illegal filename characters.",
                    widget_id="#input-rename-pattern",
                )
                return

        sw_ai_assisted_val = self._read_switch_value(
            "#switch-ai-assisted-naming", "AI_ASSISTED_NAMING", default=False
        )

        ai_assisted_naming = bool(ai_consent and sw_ai_assisted_val)

        existing_watch = getattr(self.settings, "WATCH_DIRECTORIES", []) or []
        watch_raw = self._read_input_text(
            "#input-watch-directories",
            default=", ".join(existing_watch),
        )
        watch_list: list[str] = []
        if watch_raw:
            seen_watch: set[str] = set()
            for item in watch_raw.split(","):
                cleaned = item.strip()
                if not cleaned:
                    continue
                if any(ch in cleaned for ch in ("*", "?", "[", "]")):
                    self._report_settings_error(
                        f"Wildcard characters are not allowed in watched directory: '{cleaned}'",
                        widget_id="#input-watch-directories",
                    )
                    return
                expanded = os.path.expanduser(cleaned)
                if not os.path.isabs(expanded):
                    self._report_settings_error(
                        f"Watched directory must be an absolute path: '{cleaned}'",
                        widget_id="#input-watch-directories",
                    )
                    return
                norm_w = os.path.abspath(expanded)
                w_key = os.path.normcase(norm_w)
                if w_key not in seen_watch:
                    seen_watch.add(w_key)
                    watch_list.append(norm_w)

        debounce_delay = self._parse_float_setting(
            "#input-debounce-delay",
            "DEBOUNCE_DELAY",
            default=0.6,
            min_value=0.0,
            exclusive_min=True,
            error_message="Invalid daemon debounce timing: Debounce delays must be greater than 0.",
        )
        if debounce_delay is None:
            return

        max_debounce_delay = self._parse_float_setting(
            "#input-max-debounce-delay",
            "MAX_DEBOUNCE_DELAY",
            default=5.0,
            min_value=0.0,
            exclusive_min=True,
            error_message="Invalid daemon debounce timing: Debounce delays must be greater than 0.",
        )
        if max_debounce_delay is None:
            return

        if debounce_delay > max_debounce_delay:
            self._report_settings_error(
                "Invalid daemon debounce timing: Debounce delay cannot exceed Max Debounce delay.",
                widget_id="#input-debounce-delay",
            )
            return

        move_error_policy = (
            self._read_select_setting(
                "#select-move-error-policy", "MOVE_ERROR_POLICY", "rollback"
            )
            .strip()
            .lower()
        )
        if move_error_policy not in ("rollback", "partial_commit"):
            self._report_settings_error(
                "Move Error Policy must be 'rollback' or 'partial_commit'.",
                widget_id="#select-move-error-policy",
            )
            return

        snapshot_retention_days = self._parse_int_setting(
            "#input-snapshot-retention-days",
            "SNAPSHOT_RETENTION_DAYS",
            default=30,
            min_value=1,
            error_message="Snapshot Retention Days must be an integer greater than 0.",
        )
        if snapshot_retention_days is None:
            return

        max_depth = self._parse_int_setting(
            "#input-max-depth",
            "MAX_DEPTH",
            default=5,
            min_value=1,
            max_value=10,
            error_message="Max Clustering Depth must be an integer between 1 and 10.",
        )
        if max_depth is None:
            return

        max_features = self._parse_int_setting(
            "#input-max-features",
            "MAX_FEATURES",
            default=3,
            min_value=1,
            max_value=10,
            error_message="Max Folder Name Terms must be an integer between 1 and 10.",
        )
        if max_features is None:
            return

        coherence_threshold = self._parse_float_setting(
            "#input-coherence-threshold",
            "COHERENCE_THRESHOLD",
            default=0.5,
            min_value=0.0,
            max_value=1.0,
            error_message="Coherence Threshold must be a number between 0.0 and 1.0.",
        )
        if coherence_threshold is None:
            return

        model_threads = self._parse_int_setting(
            "#input-model-threads",
            "MODEL_THREADS",
            default=2,
            min_value=1,
            max_value=32,
            error_message="Model Inference Threads must be an integer between 1 and 32.",
        )
        if model_threads is None:
            return

        vision_engine_raw = self._read_select_setting(
            "#select-vision-engine", "VISION_ENGINE", "easyocr"
        )
        try:
            vision_engine = Settings.validate_vision_engine(vision_engine_raw)
        except ValueError as err:
            self._report_settings_error(str(err), widget_id="#select-vision-engine")
            return

        ocr_languages_raw = self._read_input_text(
            "#input-ocr-languages", "OCR_LANGUAGES", default="en"
        )
        try:
            ocr_languages = Settings.validate_ocr_languages(ocr_languages_raw)
        except ValueError as err:
            self._report_settings_error(str(err), widget_id="#input-ocr-languages")
            return

        ocr_gpu_enabled = self._read_switch_value(
            "#switch-ocr-gpu-enabled", "OCR_GPU_ENABLED", default=False
        )

        visual_timeout = self._parse_int_setting(
            "#input-visual-timeout",
            "VISUAL_TIMEOUT",
            default=30,
            min_value=1,
            error_message="Visual Timeout must be an integer greater than 0.",
        )
        if visual_timeout is None:
            return

        image_max_dimension = self._parse_int_setting(
            "#input-image-max-dimension",
            "IMAGE_MAX_DIMENSION",
            default=1000,
            min_value=1,
            error_message="Image Max Dimension must be an integer greater than 0.",
        )
        if image_max_dimension is None:
            return

        audio_gpu_enabled = self._read_switch_value(
            "#switch-audio-gpu-enabled", "AUDIO_GPU_ENABLED", default=False
        )

        audio_max_workers = self._parse_int_setting(
            "#input-audio-max-workers",
            "AUDIO_MAX_WORKERS",
            default=2,
            min_value=1,
            max_value=64,
            error_message="Audio Max Workers must be an integer between 1 and 64.",
        )
        if audio_max_workers is None:
            return

        tabular_max_sheets = self._parse_int_setting(
            "#input-tabular-max-sheets",
            "TABULAR_MAX_SHEETS",
            default=10,
            min_value=1,
            error_message="Tabular Max Sheets must be an integer greater than 0.",
        )
        if tabular_max_sheets is None:
            return

        tabular_max_rows = self._parse_int_setting(
            "#input-tabular-max-rows",
            "TABULAR_MAX_ROWS",
            default=10000,
            min_value=1,
            error_message="Tabular Max Rows must be an integer greater than 0.",
        )
        if tabular_max_rows is None:
            return

        tabular_max_characters = self._parse_int_setting(
            "#input-tabular-max-characters",
            "TABULAR_MAX_CHARACTERS",
            default=50000,
            min_value=1,
            error_message="Tabular Max Characters must be an integer greater than 0.",
        )
        if tabular_max_characters is None:
            return

        res = {
            "PROTECTED_PATHS": p_list,
            "IGNORED_DIRS": ign_dirs_list,
            "IGNORED_EXTENSIONS": i_list,
            "PROTECT_PROJECT_DIRS": protect_project_dirs,
            "RESPECT_SORTIFYIGNORE": respect_sortifyignore,
            "WATCH_DIRECTORIES": watch_list,
            "DEBOUNCE_DELAY": debounce_delay,
            "MAX_DEBOUNCE_DELAY": max_debounce_delay,
            "MAX_WORKERS": conc,
            "MAX_FOLDERS": max_f,
            "MAX_DEPTH": max_depth,
            "MAX_FEATURES": max_features,
            "COHERENCE_THRESHOLD": coherence_threshold,
            "SNAPSHOT_RETENTION_DAYS": snapshot_retention_days,
            "MODEL_THREADS": model_threads,
            "VISION_ENGINE": vision_engine,
            "OCR_LANGUAGES": ocr_languages,
            "OCR_GPU_ENABLED": ocr_gpu_enabled,
            "VISUAL_TIMEOUT": visual_timeout,
            "IMAGE_MAX_DIMENSION": image_max_dimension,
            "PDF_TEXT_DENSITY_THRESHOLD": pdf_density,
            "AUDIO_GPU_ENABLED": audio_gpu_enabled,
            "AUDIO_MAX_WORKERS": audio_max_workers,
            "TABULAR_MAX_SHEETS": tabular_max_sheets,
            "TABULAR_MAX_ROWS": tabular_max_rows,
            "TABULAR_MAX_CHARACTERS": tabular_max_characters,
            "CONFLICT_POLICY": conflict_pol,
            "MOVE_ERROR_POLICY": move_error_policy,
            "DUPLICATE_ACTION": duplicate_action,
            "DETECT_ORIGINAL_BY": detect_original_by,
            "SORTING_STRATEGY": strat,
            "AI_ASSISTED_NAMING": ai_assisted_naming,
            "CLINICAL_SMART_RENAMING": clin_renaming,
            "CONTEXTUAL_RENAMING": ctx_renaming,
            "RENAME_PATTERN": rename_pat_raw,
            "AI_CONSENT_GRANTED": ai_consent,
            "SPEAK_ANNOUNCEMENTS": speak,
            "ENABLE_CHARACTER_KEY_SHORTCUTS": char_shortcuts,
            "CLEANUP_EMPTY_FOLDERS": cleanup_empty,
            "PRESERVE_HIERARCHY": preserve_hier,
            "SCAN_MAX_DEPTH": scan_max_depth,
            "AUTO_QUARANTINE_RATINGS": auto_quarantine_ratings,
            "QUARANTINE_DIR_NAME": q_dir_str,
        }

        dry_run_err = self._dry_run_settings_model(res)
        if dry_run_err is not None:
            err_msg, widget_id = dry_run_err
            self._report_settings_error(err_msg, widget_id=widget_id)
            return

        if not ai_consent and (
            self._staged_consent_revocation
            or getattr(self.settings, "AI_CONSENT_GRANTED", None) is True
        ):
            self._staged_consent_revocation = False
            self._execute_scrub_and_purge()

        self._clear_settings_error()
        self.announce("Saved application settings.")
        self.dismiss(res)

    def _snapshot_setting_value(self, key: str, selector: str) -> Any:
        """Read current UI widget state for a single setting key."""
        if key == "AUTO_QUARANTINE_RATINGS":
            crit = self._read_switch_value("#switch-quarantine-critical", default=False)
            high = self._read_switch_value("#switch-quarantine-high", default=False)
            return (crit, high)
        widget = self.query_one(selector)
        if isinstance(widget, Switch):
            return bool(widget.value)
        if isinstance(widget, Select):
            return _read_select_value(widget, "")
        if isinstance(widget, Input):
            return widget.value
        return getattr(widget, "value", None)

    def _capture_settings_snapshot(
        self, keys: tuple[str, ...] | list[str] | None = None
    ) -> dict[str, Any]:
        """Capture current widget values for all tracked settings (or a subset)."""
        target_keys = (
            keys if keys is not None else tuple(_SETTING_KEY_TO_WIDGET_ID.keys())
        )
        snapshot: dict[str, Any] = {}
        for key in target_keys:
            selector = _SETTING_KEY_TO_WIDGET_ID.get(key)
            if not selector:
                continue
            with contextlib.suppress(NoMatches, LookupError, AttributeError):
                snapshot[key] = self._snapshot_setting_value(key, selector)
        return snapshot

    def _has_unsaved_changes(self) -> bool:
        """Return True when any tracked setting widget differs from the baseline snapshot."""
        if not self._baseline_snapshot:
            return False
        current = self._capture_settings_snapshot(list(self._baseline_snapshot.keys()))
        return any(
            current.get(key) != baseline_val
            for key, baseline_val in self._baseline_snapshot.items()
            if key in current
        )

    def _dismiss_cancelled(self) -> None:
        """Clear staged consent revocation and dismiss SettingsModal with None."""
        self._staged_consent_revocation = False
        self.announce("Cancelled settings modification.")
        self.dismiss(None)

    def _sync_from_model_manager(self, result: dict[str, Any] | None = None) -> None:
        """Synchronize AI consent, assisted naming, readiness, and strategy state after ModelManagerModal closes."""
        ai_consent = bool(getattr(self.settings, "AI_CONSENT_GRANTED", False))
        ai_assisted = bool(
            ai_consent and getattr(self.settings, "AI_ASSISTED_NAMING", False)
        )
        prev_ready = self._generative_ready
        consent_changed = False
        assisted_changed = False

        self._staged_consent_revocation = False
        self._remembered_ai_assisted_val = bool(
            getattr(self.settings, "AI_ASSISTED_NAMING", False)
        )

        with contextlib.suppress(NoMatches, LookupError, AttributeError):
            sw_consent = self.query_one("#switch-ai-consent", Switch)
            consent_changed = bool(sw_consent.value) != ai_consent
            if consent_changed:
                has_prevent = hasattr(sw_consent, "prevent")
                prevent_ctx = (
                    sw_consent.prevent(Switch.Changed)
                    if has_prevent
                    else contextlib.nullcontext()
                )
                self._syncing_ai_switches = True
                try:
                    if not has_prevent:
                        self._pending_programmatic_consent_switch_values.append(
                            ai_consent
                        )
                    with prevent_ctx:
                        sw_consent.value = ai_consent
                finally:
                    self._syncing_ai_switches = False

        with contextlib.suppress(NoMatches, LookupError, AttributeError):
            sw_assisted = self.query_one("#switch-ai-assisted-naming", Switch)
            assisted_changed = bool(sw_assisted.value) != ai_assisted or bool(
                sw_assisted.disabled
            ) != (not ai_consent)
        self._set_ai_assisted_switch_enabled(ai_consent, value=ai_assisted)

        self._refresh_ai_readiness_ui(force=True)
        readiness_changed = self._generative_ready != prev_ready

        mm_changed = bool(isinstance(result, dict) and result.get("changed"))
        any_changed = (
            mm_changed or consent_changed or assisted_changed or readiness_changed
        )
        sync_msg = (
            "Synced from Model Manager: AI consent and model readiness updated."
            if any_changed
            else "Synced from Model Manager: AI consent and model readiness synced."
        )
        with contextlib.suppress(NoMatches, LookupError, AttributeError):
            lbl_sync = self.query_one("#lbl-model-manager-sync", Label)
            lbl_sync.update(sync_msg)
            lbl_sync.display = True

        synced_keys = ["AI_CONSENT_GRANTED", "AI_ASSISTED_NAMING"]
        if isinstance(result, dict):
            raw_fields = result.get("fields")
            if isinstance(raw_fields, (list, tuple, set)):
                for field_name in raw_fields:
                    if (
                        isinstance(field_name, str)
                        and field_name in _SETTING_KEY_TO_WIDGET_ID
                        and field_name not in synced_keys
                    ):
                        synced_keys.append(field_name)
        if self._baseline_snapshot:
            self._baseline_snapshot.update(self._capture_settings_snapshot(synced_keys))

        if any_changed and hasattr(self, "announce"):
            self.announce(sync_msg, priority="polite")

    @on(Button.Pressed, "#btn-cancel")
    def action_cancel(self) -> None:
        """Cancel settings modification, prompting confirmation if edits are unsaved."""
        if not self._has_unsaved_changes() or not (hasattr(self, "app") and self.app):
            self._dismiss_cancelled()
            return

        def _on_unsaved_decision(decision: str | None) -> None:
            if decision == "discard":
                self._dismiss_cancelled()
                return
            if decision == "save":
                self.action_save()
                return
            if hasattr(self, "announce"):
                self.announce(
                    "Returned to application settings with edits intact.",
                    priority="polite",
                )

        self.app.push_screen(UnsavedSettingsModal(), _on_unsaved_decision)

    @on(Button.Pressed, "#btn-model-mgr")
    def action_open_model_manager(self) -> None:
        """Open model manager modal."""
        if hasattr(self, "app") and self.app:
            self.app.push_screen(
                ModelManagerModal(self.settings),
                self._sync_from_model_manager,
            )
