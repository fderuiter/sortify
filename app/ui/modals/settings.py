"""Settings dialog and its scrub-artifacts and consent-revocation confirmations."""

import contextlib
import logging
import math
import os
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

from app.ui.heading import Heading
from app.ui.layout import ModalBox, ResponsiveModalScreen
from app.ui.modals.models import ModelManagerModal
from app.ui.modals.rules import TemplateGalleryModal
from app.ui.notifications import TROUBLESHOOTING_URL
from app.ui.widgets.density_slider import DensitySlider
from app.ui.widgets.labeled_switch import LabeledSwitch

logger = logging.getLogger(__name__)


def _is_select_blank(value: object) -> bool:
    """Return True when a Textual Select value is unset or blank."""
    return value is None or value == Select.BLANK or value == Select.NULL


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
    try:
        if db is not None and hasattr(db, "get_document_vectors_count"):
            return db.get_document_vectors_count()
        from app.core.services import acquire_services

        with acquire_services() as services:
            return services.db.get_document_vectors_count()
    except Exception:
        pass
    return 0


def _get_model_cache_footprint_mb() -> float:
    """Return tracked ONNX model cache size on disk in MB."""
    try:
        from app.core.downloader import inspect_local_model_bundle

        bundle = inspect_local_model_bundle()
        return float(bundle.get("size_bytes", 0) or 0) / (1024 * 1024)
    except Exception:
        pass
    return 0.0


class _ArtifactConfirmModal(ResponsiveModalScreen[bool]):
    """Private base confirmation modal for AI artifact scrubbing dialogs."""

    MODAL_TITLE: str = ""
    WARNING_TEXT: str = ""
    CANCEL_LABEL: str = "Cancel"
    CANCEL_BUTTON_ID: str = "btn-cancel"
    CONFIRM_LABEL: str = "Confirm"
    CONFIRM_BUTTON_ID: str = "btn-confirm"

    BINDINGS = [
        Binding("escape", "cancel", "Cancel dialog", show=True),
        Binding("question_mark", "open_help_overlay(True)", "Help", show=False),
        Binding("f1", "open_help_overlay(False)", "Help", show=False),
    ]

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


class SettingsModal(ResponsiveModalScreen[dict[str, Any] | None]):
    """Modal dialog for modifying application settings."""

    AUTO_FOCUS = None
    HELP_URL = f"{TROUBLESHOOTING_URL}#settings-configuration"

    BINDINGS = [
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
        self._preserve_hierarchy_promoted_depth: bool = False
        self._syncing_scan_depth_promotion: bool = False
        self._pending_programmatic_scan_depths: list[str] = []
        self._scan_depth_edited_by_user: bool = False
        self._syncing_strategy_select: bool = False
        self._remembered_ai_assisted_val: bool = bool(
            getattr(settings, "AI_ASSISTED_NAMING", False)
        )
        self._generative_ready: bool = False
        self._generative_state: dict[str, Any] = {}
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
                    inp_conc.tooltip = "Worker concurrency thread limit for processing"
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
                            with Vertical(classes="settings-field-col"):
                                yield Label(
                                    "Max Depth (1-10):",
                                    classes="field-label",
                                )
                                max_depth_str = str(
                                    getattr(self.settings, "MAX_DEPTH", 5)
                                )
                                inp_max_depth = Input(
                                    value=max_depth_str,
                                    placeholder="5",
                                    id="input-max-depth",
                                )
                                inp_max_depth.tooltip = (
                                    "Maximum directory recursion depth for "
                                    "hierarchical clustering (1 to 10)"
                                )
                                yield inp_max_depth
                            with Vertical(classes="settings-field-col"):
                                yield Label(
                                    "Max Terms (1-10):",
                                    classes="field-label",
                                )
                                max_feat_str = str(
                                    getattr(self.settings, "MAX_FEATURES", 3)
                                )
                                inp_max_feat = Input(
                                    value=max_feat_str,
                                    placeholder="3",
                                    id="input-max-features",
                                )
                                inp_max_feat.tooltip = (
                                    "Maximum TF-IDF keyword terms combined when "
                                    "naming generated cluster folders (1 to 10)"
                                )
                                yield inp_max_feat
                            with Vertical(classes="settings-field-col-last"):
                                yield Label(
                                    "Coherence (0-1):",
                                    classes="field-label",
                                )
                                coh_str = str(
                                    getattr(self.settings, "COHERENCE_THRESHOLD", 0.5)
                                )
                                inp_coh = Input(
                                    value=coh_str,
                                    placeholder="0.5",
                                    id="input-coherence-threshold",
                                )
                                inp_coh.tooltip = (
                                    "Minimum semantic similarity coherence score "
                                    "(0.0 to 1.0) required to form a topic cluster"
                                )
                                yield inp_coh

                with TabPane(
                    "AI & Privacy Settings",
                    id="tab-ai-privacy",
                    classes="modal-body",
                ):
                    from app.core.downloader import (
                        get_ai_runtime_state,
                        inspect_generative_runtime_state,
                    )
                    from app.core.plugin_registry import PluginRegistry

                    onnx_state = get_ai_runtime_state(self.settings)
                    gen_state = inspect_generative_runtime_state(settings=self.settings)
                    self._generative_state = gen_state
                    self._generative_ready = bool(gen_state.get("ready", False))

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
                        "Generative AI (Local GGUF)"
                        if self._generative_ready
                        else "Generative AI (Unavailable — Local GGUF Setup Required)"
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
                    onnx_txt, gguf_txt, gguf_guidance_txt = (
                        self._format_ai_readiness_texts(onnx_state, gen_state)
                    )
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
                            with Vertical(classes="settings-field-col"):
                                yield Label(
                                    "Visual Timeout (seconds):",
                                    classes="field-label",
                                )
                                vis_timeout_str = str(
                                    getattr(self.settings, "VISUAL_TIMEOUT", 30)
                                )
                                inp_vis_timeout = Input(
                                    value=vis_timeout_str,
                                    placeholder="30",
                                    id="input-visual-timeout",
                                )
                                inp_vis_timeout.tooltip = (
                                    "Per-file timeout in seconds (> 0) for OCR "
                                    "and vision model extraction"
                                )
                                yield inp_vis_timeout
                            with Vertical(classes="settings-field-col-last"):
                                yield Label(
                                    "Image Max Dimension (px):",
                                    classes="field-label",
                                )
                                img_max_dim_str = str(
                                    getattr(self.settings, "IMAGE_MAX_DIMENSION", 1000)
                                )
                                inp_img_max_dim = Input(
                                    value=img_max_dim_str,
                                    placeholder="1000",
                                    id="input-image-max-dimension",
                                )
                                inp_img_max_dim.tooltip = (
                                    "Maximum width or height in pixels (> 0) "
                                    "before downscaling images for OCR/vision"
                                )
                                yield inp_img_max_dim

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
                            with Vertical(classes="settings-field-col"):
                                yield Label("Max Sheets:", classes="field-label")
                                tab_sheets_str = str(
                                    getattr(self.settings, "TABULAR_MAX_SHEETS", 10)
                                )
                                inp_tab_sheets = Input(
                                    value=tab_sheets_str,
                                    placeholder="10",
                                    id="input-tabular-max-sheets",
                                )
                                inp_tab_sheets.tooltip = (
                                    "Maximum workbook sheets (> 0) sampled per "
                                    "spreadsheet during tabular extraction"
                                )
                                yield inp_tab_sheets
                            with Vertical(classes="settings-field-col"):
                                yield Label("Max Rows:", classes="field-label")
                                tab_rows_str = str(
                                    getattr(self.settings, "TABULAR_MAX_ROWS", 10000)
                                )
                                inp_tab_rows = Input(
                                    value=tab_rows_str,
                                    placeholder="10000",
                                    id="input-tabular-max-rows",
                                )
                                inp_tab_rows.tooltip = (
                                    "Maximum rows (> 0) read per sheet or CSV "
                                    "during tabular extraction"
                                )
                                yield inp_tab_rows
                            with Vertical(classes="settings-field-col-last"):
                                yield Label("Max Characters:", classes="field-label")
                                tab_chars_str = str(
                                    getattr(
                                        self.settings, "TABULAR_MAX_CHARACTERS", 50000
                                    )
                                )
                                inp_tab_chars = Input(
                                    value=tab_chars_str,
                                    placeholder="50000",
                                    id="input-tabular-max-characters",
                                )
                                inp_tab_chars.tooltip = (
                                    "Maximum total extracted characters (> 0) "
                                    "retained per tabular document"
                                )
                                yield inp_tab_chars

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
        """Disable or enable the 'generative' option inside #select-strategy's OptionList."""
        from textual.widgets._select import SelectOverlay

        try:
            sel = self.query_one("#select-strategy", Select)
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

    def _refresh_ai_readiness_ui(self) -> None:
        """Re-evaluate ONNX and GGUF readiness and synchronize labels and strategy gate."""
        from app.core.downloader import (
            get_ai_runtime_state,
            inspect_generative_runtime_state,
        )

        onnx_state = get_ai_runtime_state(self.settings)
        gen_state = inspect_generative_runtime_state(settings=self.settings)
        self._generative_state = gen_state
        self._generative_ready = bool(gen_state.get("ready", False))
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

    def on_mount(self) -> None:
        """Focus initial input field on mount and emit announcement."""
        super().on_mount()
        self._apply_generative_select_gate()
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
        from app.config import resolve_scoped_settings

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
        from app.ui.modals.rules import ActiveRuleManagerModal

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

    @on(Switch.Changed, "#switch-preserve-hierarchy")
    def _on_preserve_hierarchy_changed(self, event: Switch.Changed) -> None:
        """Promote Max Scan Depth from 0 to 5 when Preserve Folder Hierarchy is toggled on."""
        self._clear_settings_error()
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
        self._clear_settings_error()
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
            self._syncing_strategy_select = True
            try:
                cast(Select[str], event.select).value = self._last_valid_strategy
            finally:
                self._syncing_strategy_select = False
            msg = (
                "Generative AI is unavailable: open Model Manager to set GENERATIVE_MODEL_PATH "
                "to a valid local .gguf model and install 'smart-autosorter[ml]'."
            )
            from app.ui.notifications import notify

            notify(msg, type="warning")
            if hasattr(self, "announce"):
                self.announce(msg, priority="assertive")
            return
        self._last_valid_strategy = selected_val

    @on(Switch.Changed, "#switch-ai-consent")
    def on_ai_consent_changed(self, event: Switch.Changed) -> None:
        """Prompt user confirmation when AI consent switch is toggled off."""
        if event.value:
            self._staged_consent_revocation = False
            self._set_ai_assisted_switch_enabled(
                True, value=self._remembered_ai_assisted_val
            )
            return

        self._set_ai_assisted_switch_enabled(False, value=False)

        db_inst = getattr(self.app, "db", None) if hasattr(self, "app") else None
        v_count = _get_vector_count(db_inst)
        footprint_mb = _get_model_cache_footprint_mb()

        def _on_revoke_modal_result(confirmed: bool | None) -> None:
            if confirmed:
                self._staged_consent_revocation = True
                self._set_ai_assisted_switch_enabled(False, value=False)
                if hasattr(self, "announce"):
                    self.announce(
                        "AI consent revocation staged; save settings to apply.",
                        priority="polite",
                    )
            else:
                self._staged_consent_revocation = False
                event.switch.value = True

        if hasattr(self, "app") and self.app and self.is_current:
            self.app.push_screen(
                ConsentRevocationModal(v_count, footprint_mb),
                _on_revoke_modal_result,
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
        """Execute memory model unload, database vector clearing, and background model cache purging."""
        try:
            from app.core.shared_registry import SharedModelRegistry

            SharedModelRegistry.get_instance().unload_all_models()
        except Exception:
            pass

        try:
            app_db = getattr(self.app, "db", None) if hasattr(self, "app") else None
            if app_db is not None:
                app_db.clear_all_document_vectors()
        except Exception:
            pass

        try:
            from app.core.db import Database

            Database.scrub_all_vectors()
        except Exception:
            pass

        try:
            from app.core.downloader import (
                DownloadManager,
                is_readonly_bundle_dir,
                resolve_default_model_dir,
            )

            model_dir = resolve_default_model_dir()
            if is_readonly_bundle_dir(model_dir):
                msg = (
                    f"AI artifacts scrubbed; read-only bundled model directory "
                    f"'{model_dir}' cannot be deleted."
                )
                with contextlib.suppress(ImportError, AttributeError, RuntimeError):
                    from app.ui.notifications import notify

                    notify(msg, type="warning")
                if hasattr(self, "announce"):
                    self.announce(msg, priority="assertive")
                return

            dm = DownloadManager.get_instance()

            def _on_purge_done(success: bool, err: Exception | None):
                if success:
                    if hasattr(self, "announce"):
                        self.announce(
                            "AI artifacts scrubbed and model cache purged successfully.",
                            priority="polite",
                        )
                else:
                    if hasattr(self, "announce"):
                        self.announce(
                            f"Model cache purge failed: {err}", priority="assertive"
                        )

            dm.delete_model_async(model_dir, on_done=_on_purge_done)
        except Exception as e:
            logger.error(f"Error purging model cache: {e}")

        try:
            from app.ui.notifications import notify

            notify(
                "AI artifacts scrubbed and model cache purging started.", type="info"
            )
        except Exception:
            pass
        if hasattr(self, "announce"):
            self.announce("AI artifacts scrubbed and model cache purging started.")

    def _clear_settings_error(self) -> None:
        """Clear and hide inline settings validation error banner."""
        with contextlib.suppress(NoMatches, LookupError, AttributeError):
            err_lbl = self.query_one("#lbl-settings-error", Static)
            err_lbl.update("")
            err_lbl.add_class("hidden")

    def _report_settings_error(self, message: str) -> None:
        """Show inline validation error, contextual Help button, and screen-reader announcement."""
        help_url = f"{TROUBLESHOOTING_URL}#settings-configuration"
        self._show_help_button(help_url)
        from app.ui.notifications import notify

        err_msg = f"Settings error: {message}"
        with contextlib.suppress(NoMatches, LookupError, AttributeError):
            err_lbl = self.query_one("#lbl-settings-error", Static)
            err_lbl.update(err_msg)
            err_lbl.remove_class("hidden")
        notify(err_msg, type="error", help_url=help_url)
        self.announce(err_msg, help_url=help_url)

    @on(Button.Pressed, "#btn-save")
    def action_save(self) -> None:
        """Save settings and dismiss modal."""
        from app.config import Settings

        p_str = self.query_one("#input-protected", Input).value
        raw_p_list = [p.strip() for p in p_str.split(",") if p.strip()]
        expanded_p_list = [
            os.path.expanduser(p) if p.startswith("~") else p for p in raw_p_list
        ]
        try:
            p_list = Settings.validate_protected_paths(expanded_p_list)
        except ValueError as e:
            self._report_settings_error(str(e))
            return

        i_str = self.query_one("#input-ignored", Input).value
        raw_i_list = [i.strip() for i in i_str.split(",") if i.strip()]
        try:
            i_list = Settings.validate_ignored_extensions(raw_i_list)
        except ValueError as e:
            self._report_settings_error(str(e))
            return

        try:
            ign_dirs_raw = self.query_one("#input-ignored-dirs", Input).value
            raw_ign_dirs = [d.strip() for d in ign_dirs_raw.split(",") if d.strip()]
        except (NoMatches, LookupError, AttributeError):
            existing_ign_dirs = getattr(self.settings, "IGNORED_DIRS", []) or []
            raw_ign_dirs = [str(d) for d in existing_ign_dirs if d]
        try:
            ign_dirs_list = Settings.validate_ignored_dirs(raw_ign_dirs)
        except ValueError as e:
            self._report_settings_error(str(e))
            return

        try:
            protect_project_dirs = bool(
                self.query_one("#switch-protect-project-dirs", Switch).value
            )
        except (NoMatches, LookupError, AttributeError):
            protect_project_dirs = bool(
                getattr(self.settings, "PROTECT_PROJECT_DIRS", True)
            )
        try:
            respect_sortifyignore = bool(
                self.query_one("#switch-respect-sortifyignore", Switch).value
            )
        except (NoMatches, LookupError, AttributeError):
            respect_sortifyignore = bool(
                getattr(self.settings, "RESPECT_SORTIFYIGNORE", True)
            )

        try:
            conc_val = self.query_one("#input-concurrency", Input).value.strip()
            conc = int(conc_val)
            if not (1 <= conc <= 64):
                raise ValueError("Worker concurrency must be between 1 and 64.")
        except ValueError as e:
            self._report_settings_error(str(e))
            return

        try:
            max_f_val = self.query_one("#input-max-folders", Input).value.strip()
            max_f = int(max_f_val)
            if not (1 <= max_f <= 50):
                raise ValueError("Max folders must be between 1 and 50.")
        except ValueError as e:
            self._report_settings_error(str(e))
            return

        try:
            density_val_str = self.query_one(
                "#input-pdf-density-threshold", Input
            ).value.strip()
            pdf_density = int(density_val_str)
            if pdf_density < 0:
                raise ValueError("PDF text density threshold must be non-negative.")
        except ValueError as e:
            self._report_settings_error(str(e))
            return

        strat = _read_select_value(
            self.query_one("#select-strategy", Select), "default"
        )
        if strat == "generative" and not self._generative_ready:
            self._report_settings_error(
                "Generative AI requires valid local GGUF weights configured via Model Manager "
                "(GENERATIVE_MODEL_PATH) and optional ML extras ('smart-autosorter[ml]')."
            )
            return

        try:
            clin_renaming = self.query_one("#switch-clinical-renaming", Switch).value
        except Exception:
            clin_renaming = bool(
                getattr(self.settings, "CLINICAL_SMART_RENAMING", False)
            )
        try:
            ctx_renaming = self.query_one("#switch-contextual-renaming", Switch).value
        except Exception:
            ctx_renaming = bool(getattr(self.settings, "CONTEXTUAL_RENAMING", False))
        try:
            speak = self.query_one("#switch-speak-announcements", Switch).value
        except Exception:
            speak = bool(getattr(self.settings, "SPEAK_ANNOUNCEMENTS", False))
        try:
            char_shortcuts = self.query_one(
                "#switch-character-key-shortcuts", Switch
            ).value
        except Exception:
            char_shortcuts = bool(
                getattr(self.settings, "ENABLE_CHARACTER_KEY_SHORTCUTS", True)
            )
        try:
            ai_consent = self.query_one("#switch-ai-consent", Switch).value
        except Exception:
            ai_consent = bool(getattr(self.settings, "AI_CONSENT_GRANTED", False))

        try:
            conflict_pol = _read_select_value(
                self.query_one("#select-conflict-policy", Select), "rename"
            )
        except Exception:
            conflict_pol = getattr(self.settings, "CONFLICT_POLICY", "rename")

        try:
            duplicate_action = _read_select_value(
                self.query_one("#select-duplicate-action", Select),
                str(getattr(self.settings, "DUPLICATE_ACTION", "off") or "off"),
            )
        except Exception:
            duplicate_action = str(
                getattr(self.settings, "DUPLICATE_ACTION", "off") or "off"
            )

        try:
            detect_original_by = _read_select_value(
                self.query_one("#select-detect-original-by", Select),
                str(
                    getattr(self.settings, "DETECT_ORIGINAL_BY", "first_seen")
                    or "first_seen"
                ),
            )
        except Exception:
            detect_original_by = str(
                getattr(self.settings, "DETECT_ORIGINAL_BY", "first_seen")
                or "first_seen"
            )

        try:
            q_dir_raw = self.query_one("#input-quarantine-dir", Input).value.strip()
        except Exception:
            q_dir_raw = getattr(
                self.settings, "QUARANTINE_DIR_NAME", "_Compliance_Quarantine"
            )
        q_dir_str = q_dir_raw or "_Compliance_Quarantine"
        from app.core.path_utils import validate_target_path

        try:
            if any(ch in q_dir_str for ch in ("*", "?", "[", "]")):
                raise ValueError(
                    "Wildcard characters are not allowed in quarantine folder name."
                )
            validate_target_path(q_dir_str, keyword="QUARANTINE_DIR_NAME")
        except ValueError as e:
            self._report_settings_error(f"Invalid quarantine folder name: {e}")
            return

        existing_ratings = [
            str(r).upper()
            for r in (getattr(self.settings, "AUTO_QUARANTINE_RATINGS", []) or [])
            if r and str(r).upper() not in ("CRITICAL", "HIGH")
        ]
        try:
            q_crit = self.query_one("#switch-quarantine-critical", Switch).value
        except Exception:
            q_crit = "CRITICAL" in {
                str(r).upper()
                for r in (getattr(self.settings, "AUTO_QUARANTINE_RATINGS", []) or [])
            }
        try:
            q_high = self.query_one("#switch-quarantine-high", Switch).value
        except Exception:
            q_high = "HIGH" in {
                str(r).upper()
                for r in (getattr(self.settings, "AUTO_QUARANTINE_RATINGS", []) or [])
            }
        auto_quarantine_ratings: list[str] = []
        if q_crit:
            auto_quarantine_ratings.append("CRITICAL")
        if q_high:
            auto_quarantine_ratings.append("HIGH")
        for extra_r in existing_ratings:
            if extra_r not in auto_quarantine_ratings:
                auto_quarantine_ratings.append(extra_r)

        try:
            cleanup_empty = self.query_one(
                "#switch-cleanup-empty-folders", Switch
            ).value
        except Exception:
            cleanup_empty = bool(getattr(self.settings, "CLEANUP_EMPTY_FOLDERS", True))
        try:
            preserve_hier = self.query_one("#switch-preserve-hierarchy", Switch).value
        except Exception:
            preserve_hier = bool(getattr(self.settings, "PRESERVE_HIERARCHY", False))

        try:
            scan_depth_str = self.query_one(
                "#input-scan-max-depth", Input
            ).value.strip()
        except (NoMatches, LookupError, AttributeError):
            scan_depth_str = str(getattr(self.settings, "SCAN_MAX_DEPTH", 0))
        try:
            scan_max_depth = int(scan_depth_str)
            if not (0 <= scan_max_depth <= 20):
                raise ValueError("Max Scan Depth must be between 0 and 20.")
        except ValueError:
            self._report_settings_error(
                f"Invalid Max Scan Depth '{scan_depth_str}'. "
                "Expected an integer from 0 to 20."
            )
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
                    "Max Scan Depth must be at least 1 when Preserve Folder Hierarchy is enabled."
                )
                with contextlib.suppress(NoMatches, LookupError, AttributeError):
                    self.query_one("#input-scan-max-depth", Input).focus()
                return

        try:
            rename_pat_raw = self.query_one(
                "#input-rename-pattern", Input
            ).value.strip()
        except Exception:
            rename_pat_raw = str(getattr(self.settings, "RENAME_PATTERN", "") or "")
        if rename_pat_raw:
            from app.core.path_utils import ILLEGAL_PATH_CHARS_SET

            if (
                "/" in rename_pat_raw
                or "\\" in rename_pat_raw
                or ".." in rename_pat_raw
                or "\x00" in rename_pat_raw
                or any(ch in ILLEGAL_PATH_CHARS_SET for ch in rename_pat_raw)
            ):
                self._report_settings_error(
                    "Default rename template cannot contain path separators, '..', "
                    "null bytes, or illegal filename characters."
                )
                return

        if not ai_consent and (
            self._staged_consent_revocation
            or getattr(self.settings, "AI_CONSENT_GRANTED", None) is True
        ):
            self._staged_consent_revocation = False
            self._execute_scrub_and_purge()

        try:
            sw_ai_assisted_val = bool(
                self.query_one("#switch-ai-assisted-naming", Switch).value
            )
        except (NoMatches, LookupError, AttributeError):
            sw_ai_assisted_val = bool(
                getattr(self.settings, "AI_ASSISTED_NAMING", False)
            )

        ai_assisted_naming = bool(ai_consent and sw_ai_assisted_val)

        try:
            watch_raw = self.query_one("#input-watch-directories", Input).value.strip()
        except (NoMatches, LookupError, AttributeError):
            existing_watch = getattr(self.settings, "WATCH_DIRECTORIES", []) or []
            watch_raw = ", ".join(existing_watch)
        watch_list: list[str] = []
        if watch_raw:
            seen_watch: set[str] = set()
            for item in watch_raw.split(","):
                cleaned = item.strip()
                if not cleaned:
                    continue
                if any(ch in cleaned for ch in ("*", "?", "[", "]")):
                    self._report_settings_error(
                        f"Wildcard characters are not allowed in watched directory: '{cleaned}'"
                    )
                    return
                expanded = os.path.expanduser(cleaned)
                if not os.path.isabs(expanded):
                    self._report_settings_error(
                        f"Watched directory must be an absolute path: '{cleaned}'"
                    )
                    return
                norm_w = os.path.abspath(expanded)
                w_key = os.path.normcase(norm_w)
                if w_key not in seen_watch:
                    seen_watch.add(w_key)
                    watch_list.append(norm_w)

        try:
            debounce_str = self.query_one("#input-debounce-delay", Input).value.strip()
        except (NoMatches, LookupError, AttributeError):
            debounce_str = str(getattr(self.settings, "DEBOUNCE_DELAY", 0.6))
        try:
            max_debounce_str = self.query_one(
                "#input-max-debounce-delay", Input
            ).value.strip()
        except (NoMatches, LookupError, AttributeError):
            max_debounce_str = str(getattr(self.settings, "MAX_DEBOUNCE_DELAY", 5.0))
        try:
            debounce_delay = float(debounce_str)
            max_debounce_delay = float(max_debounce_str)
            if debounce_delay <= 0.0 or max_debounce_delay <= 0.0:
                raise ValueError("Debounce delays must be greater than 0.")
            if debounce_delay > max_debounce_delay:
                raise ValueError("Debounce delay cannot exceed Max Debounce delay.")
        except ValueError as err:
            self._report_settings_error(f"Invalid daemon debounce timing: {err}")
            return

        try:
            move_error_policy = _read_select_value(
                self.query_one("#select-move-error-policy", Select),
                str(
                    getattr(self.settings, "MOVE_ERROR_POLICY", "rollback")
                    or "rollback"
                ),
            )
        except (NoMatches, LookupError, AttributeError):
            move_error_policy = str(
                getattr(self.settings, "MOVE_ERROR_POLICY", "rollback") or "rollback"
            )
        move_error_policy = move_error_policy.strip().lower()
        if move_error_policy not in ("rollback", "partial_commit"):
            self._report_settings_error(
                "Move Error Policy must be 'rollback' or 'partial_commit'."
            )
            return

        try:
            retention_str = self.query_one(
                "#input-snapshot-retention-days", Input
            ).value.strip()
        except (NoMatches, LookupError, AttributeError):
            retention_str = str(getattr(self.settings, "SNAPSHOT_RETENTION_DAYS", 30))
        try:
            snapshot_retention_days = int(retention_str)
            if snapshot_retention_days <= 0:
                raise ValueError("Snapshot Retention Days must be greater than 0.")
        except ValueError:
            self._report_settings_error(
                "Snapshot Retention Days must be an integer greater than 0."
            )
            return

        try:
            max_depth_str = self.query_one("#input-max-depth", Input).value.strip()
        except (NoMatches, LookupError, AttributeError):
            max_depth_str = str(getattr(self.settings, "MAX_DEPTH", 5))
        try:
            max_depth = int(max_depth_str)
            if not (1 <= max_depth <= 10):
                raise ValueError("Max Clustering Depth must be between 1 and 10.")
        except ValueError:
            self._report_settings_error(
                "Max Clustering Depth must be an integer between 1 and 10."
            )
            return

        try:
            max_features_str = self.query_one(
                "#input-max-features", Input
            ).value.strip()
        except (NoMatches, LookupError, AttributeError):
            max_features_str = str(getattr(self.settings, "MAX_FEATURES", 3))
        try:
            max_features = int(max_features_str)
            if not (1 <= max_features <= 10):
                raise ValueError("Max Folder Name Terms must be between 1 and 10.")
        except ValueError:
            self._report_settings_error(
                "Max Folder Name Terms must be an integer between 1 and 10."
            )
            return

        try:
            coherence_str = self.query_one(
                "#input-coherence-threshold", Input
            ).value.strip()
        except (NoMatches, LookupError, AttributeError):
            coherence_str = str(getattr(self.settings, "COHERENCE_THRESHOLD", 0.5))
        try:
            coherence_threshold = float(coherence_str)
            if not math.isfinite(coherence_threshold) or not (
                0.0 <= coherence_threshold <= 1.0
            ):
                raise ValueError("Coherence Threshold must be between 0.0 and 1.0.")
        except ValueError:
            self._report_settings_error(
                "Coherence Threshold must be a number between 0.0 and 1.0."
            )
            return

        try:
            model_threads_str = self.query_one(
                "#input-model-threads", Input
            ).value.strip()
        except (NoMatches, LookupError, AttributeError):
            model_threads_str = str(getattr(self.settings, "MODEL_THREADS", 2))
        try:
            model_threads = int(model_threads_str)
            if not (1 <= model_threads <= 32):
                raise ValueError("Model Inference Threads must be between 1 and 32.")
        except ValueError:
            self._report_settings_error(
                "Model Inference Threads must be an integer between 1 and 32."
            )
            return

        try:
            vision_engine_raw = _read_select_value(
                self.query_one("#select-vision-engine", Select),
                str(getattr(self.settings, "VISION_ENGINE", "easyocr") or "easyocr"),
            )
        except (NoMatches, LookupError, AttributeError):
            vision_engine_raw = str(
                getattr(self.settings, "VISION_ENGINE", "easyocr") or "easyocr"
            )
        try:
            vision_engine = Settings.validate_vision_engine(vision_engine_raw)
        except ValueError as err:
            self._report_settings_error(str(err))
            return

        try:
            ocr_languages_raw = self.query_one(
                "#input-ocr-languages", Input
            ).value.strip()
        except (NoMatches, LookupError, AttributeError):
            ocr_languages_raw = str(getattr(self.settings, "OCR_LANGUAGES", "en"))
        try:
            ocr_languages = Settings.validate_ocr_languages(ocr_languages_raw)
        except ValueError as err:
            self._report_settings_error(str(err))
            return

        try:
            ocr_gpu_enabled = bool(
                self.query_one("#switch-ocr-gpu-enabled", Switch).value
            )
        except (NoMatches, LookupError, AttributeError):
            ocr_gpu_enabled = bool(getattr(self.settings, "OCR_GPU_ENABLED", False))

        try:
            visual_timeout_str = self.query_one(
                "#input-visual-timeout", Input
            ).value.strip()
        except (NoMatches, LookupError, AttributeError):
            visual_timeout_str = str(getattr(self.settings, "VISUAL_TIMEOUT", 30))
        try:
            visual_timeout = int(visual_timeout_str)
            if visual_timeout <= 0:
                raise ValueError("Visual Timeout must be greater than 0.")
        except ValueError:
            self._report_settings_error(
                "Visual Timeout must be an integer greater than 0."
            )
            return

        try:
            image_max_dim_str = self.query_one(
                "#input-image-max-dimension", Input
            ).value.strip()
        except (NoMatches, LookupError, AttributeError):
            image_max_dim_str = str(getattr(self.settings, "IMAGE_MAX_DIMENSION", 1000))
        try:
            image_max_dimension = int(image_max_dim_str)
            if image_max_dimension <= 0:
                raise ValueError("Image Max Dimension must be greater than 0.")
        except ValueError:
            self._report_settings_error(
                "Image Max Dimension must be an integer greater than 0."
            )
            return

        try:
            audio_gpu_enabled = bool(
                self.query_one("#switch-audio-gpu-enabled", Switch).value
            )
        except (NoMatches, LookupError, AttributeError):
            audio_gpu_enabled = bool(getattr(self.settings, "AUDIO_GPU_ENABLED", False))

        try:
            audio_workers_str = self.query_one(
                "#input-audio-max-workers", Input
            ).value.strip()
        except (NoMatches, LookupError, AttributeError):
            audio_workers_str = str(getattr(self.settings, "AUDIO_MAX_WORKERS", 2))
        try:
            audio_max_workers = int(audio_workers_str)
            if not (1 <= audio_max_workers <= 64):
                raise ValueError("Audio Max Workers must be between 1 and 64.")
        except ValueError:
            self._report_settings_error(
                "Audio Max Workers must be an integer between 1 and 64."
            )
            return

        try:
            tab_sheets_str = self.query_one(
                "#input-tabular-max-sheets", Input
            ).value.strip()
        except (NoMatches, LookupError, AttributeError):
            tab_sheets_str = str(getattr(self.settings, "TABULAR_MAX_SHEETS", 10))
        try:
            tabular_max_sheets = int(tab_sheets_str)
            if tabular_max_sheets <= 0:
                raise ValueError("Tabular Max Sheets must be greater than 0.")
        except ValueError:
            self._report_settings_error(
                "Tabular Max Sheets must be an integer greater than 0."
            )
            return

        try:
            tab_rows_str = self.query_one(
                "#input-tabular-max-rows", Input
            ).value.strip()
        except (NoMatches, LookupError, AttributeError):
            tab_rows_str = str(getattr(self.settings, "TABULAR_MAX_ROWS", 10000))
        try:
            tabular_max_rows = int(tab_rows_str)
            if tabular_max_rows <= 0:
                raise ValueError("Tabular Max Rows must be greater than 0.")
        except ValueError:
            self._report_settings_error(
                "Tabular Max Rows must be an integer greater than 0."
            )
            return

        try:
            tab_chars_str = self.query_one(
                "#input-tabular-max-characters", Input
            ).value.strip()
        except (NoMatches, LookupError, AttributeError):
            tab_chars_str = str(getattr(self.settings, "TABULAR_MAX_CHARACTERS", 50000))
        try:
            tabular_max_characters = int(tab_chars_str)
            if tabular_max_characters <= 0:
                raise ValueError("Tabular Max Characters must be greater than 0.")
        except ValueError:
            self._report_settings_error(
                "Tabular Max Characters must be an integer greater than 0."
            )
            return

        self._clear_settings_error()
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
        self.announce("Saved application settings.")
        self.dismiss(res)

    @on(Button.Pressed, "#btn-cancel")
    def action_cancel(self) -> None:
        """Cancel settings modification."""
        self._staged_consent_revocation = False
        self.announce("Cancelled settings modification.")
        self.dismiss(None)

    @on(Button.Pressed, "#btn-model-mgr")
    def action_open_model_manager(self) -> None:
        """Open model manager modal."""
        if hasattr(self, "app") and self.app:
            self.app.push_screen(
                ModelManagerModal(self.settings),
                lambda _res=None: self._refresh_ai_readiness_ui(),
            )
