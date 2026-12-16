"""Offline model manager dialog."""

import contextlib
import urllib.parse
from pathlib import Path
from typing import Any

from textual import on, work
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.css.query import NoMatches
from textual.widgets import (
    Button,
    Checkbox,
    Input,
    Label,
    ProgressBar,
    Select,
    Static,
    Switch,
)

from smart_autosorter.core.network_guard import (
    validate_proxy_url as _validate_proxy_url,
)
from smart_autosorter.ui.heading import Heading
from smart_autosorter.ui.layout import ModalActionBar, ModalBox, ResponsiveModalScreen
from smart_autosorter.ui.notifications import TROUBLESHOOTING_URL
from smart_autosorter.ui.widgets.labeled_switch import LabeledSwitch

_WHISPER_STATUS_LABELS: dict[str, str] = {
    "MISSING_WHISPER_AND_FFMPEG": "Whisper and FFmpeg missing",
    "MISSING_WHISPER": "Whisper CLI missing",
    "MISSING_FFMPEG": "FFmpeg missing",
}

_PATH_FIELD_SELECTORS: dict[str, str] = {
    "GENERATIVE_MODEL_PATH": "#input-gguf-path",
    "EASYOCR_MODEL_DIR": "#input-easyocr-dir",
    "WHISPER_CMD": "#input-whisper-cmd",
    "FFMPEG_PATH": "#input-ffmpeg-path",
}

_PROVISIONING_FIELD_SELECTORS: dict[str, str] = {
    "MODEL_URL": "#input-model-url",
    "TRUSTED_MODEL_HOSTS": "#input-trusted-hosts",
    "SECURITY_ADVISORY_ENDPOINT": "#input-advisory-endpoint",
    "SECURITY_ADVISORY_FALLBACK_POLICY": "#select-advisory-policy",
    "PROXY": "#input-proxy",
}

_TRACKED_CONFIG_SELECTORS: dict[str, str] = {
    "AI_CONSENT_GRANTED": "#switch-ai-consent",
    **_PATH_FIELD_SELECTORS,
    **_PROVISIONING_FIELD_SELECTORS,
}

_BROWSE_PATH_CONFIGS: dict[str, dict[str, Any]] = {
    "btn-browse-gguf": {
        "input_id": "#input-gguf-path",
        "label_id": "#lbl-gguf-validation",
        "mode": "file",
        "title": "Select Local GGUF Model File",
        "extensions": (".gguf",),
        "item_label": "GGUF model file",
    },
    "btn-browse-easyocr": {
        "input_id": "#input-easyocr-dir",
        "label_id": "#lbl-easyocr-validation",
        "mode": "directory",
        "title": "Select EasyOCR Weights Directory",
        "extensions": (),
        "item_label": "EasyOCR weights directory",
    },
    "btn-browse-whisper": {
        "input_id": "#input-whisper-cmd",
        "label_id": "#lbl-whisper-validation",
        "mode": "file",
        "title": "Select Whisper CLI Binary",
        "extensions": (),
        "item_label": "Whisper binary",
    },
    "btn-browse-ffmpeg": {
        "input_id": "#input-ffmpeg-path",
        "label_id": "#lbl-ffmpeg-validation",
        "mode": "file",
        "title": "Select FFmpeg Binary",
        "extensions": (),
        "item_label": "FFmpeg binary",
    },
    "btn-browse-offline-zip": {
        "input_id": "#input-offline-zip",
        "label_id": "#lbl-offline-zip-validation",
        "mode": "file",
        "title": "Select Offline Model Zip Archive",
        "extensions": (".zip",),
        "item_label": "offline model zip",
    },
}


class UnsavedModelManagerModal(ResponsiveModalScreen[str]):
    """Confirmation dialog shown when closing ModelManagerModal with unsaved edits."""

    BINDINGS = [
        Binding("escape", "cancel", "Keep editing", show=True),
        Binding("question_mark", "open_help_overlay(True)", "Help", show=False),
        Binding("f1", "open_help_overlay(False)", "Help", show=False),
    ]

    MODAL_CSS = """
    UnsavedModelManagerModal .modal-box {
        border: thick $warning;
        max-width: 74;
        height: auto;
    }
    UnsavedModelManagerModal .modal-body {
        height: auto;
    }
    UnsavedModelManagerModal .modal-title {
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
    UnsavedModelManagerModal .button-row {
        dock: none;
        layout: grid;
        grid-size: 3;
        grid-columns: 1fr 1fr 1fr;
        grid-gutter: 0 1;
        min-height: 3;
    }
    UnsavedModelManagerModal .button-row Button {
        width: 100%;
        min-width: 0;
        margin: 0;
    }
    Button:focus {
        border: heavy $accent;
        text-style: bold;
    }
    UnsavedModelManagerModal {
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
        """Compose unsaved model manager changes confirmation modal."""
        with ModalBox(classes="modal-box"):
            with Vertical(classes="modal-body"):
                yield Heading(
                    "Unsaved Model Manager Changes",
                    level=1,
                    classes="modal-title",
                )
                yield Static(
                    "You have unsaved model path, provisioning, or AI consent edits in Model Manager.",
                    classes="unsaved-info-label",
                    id="lbl-unsaved-model-info",
                    markup=False,
                )
                yield Static(
                    "Choose Save & Close to apply them, Discard Changes to close without saving, "
                    "or Keep Editing to stay in Model Manager.",
                    classes="unsaved-warning-label",
                    id="lbl-unsaved-model-warning",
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
        """Focus Keep Editing and announce unsaved model manager changes."""
        super().on_mount()
        with contextlib.suppress(NoMatches, LookupError, AttributeError):
            self.query_one("#btn-keep-editing", Button).focus()
        self.announce(
            "Unsaved model manager changes. Choose Save & Close, Discard Changes, or Keep Editing.",
            priority="assertive",
        )

    @on(Button.Pressed, "#btn-save-and-close")
    def action_save_and_close(self) -> None:
        """Confirm saving pending changes and closing ModelManagerModal."""
        self.dismiss("save")

    @on(Button.Pressed, "#btn-discard-changes")
    def action_discard_changes(self) -> None:
        """Confirm discarding pending changes and closing ModelManagerModal."""
        self.dismiss("discard")

    @on(Button.Pressed, "#btn-keep-editing")
    def action_cancel(self) -> None:
        """Return to ModelManagerModal with edits intact."""
        self.dismiss("keep")


def _parse_trusted_hosts_csv(raw_value: str) -> list[str]:
    """Parse a comma- or whitespace-separated trusted mirror hosts string into a clean list."""
    parts: list[str] = []
    for token in raw_value.replace(";", ",").split(","):
        cleaned = token.strip()
        if cleaned and cleaned not in parts:
            parts.append(cleaned)
    return parts


def _validate_trusted_host_token(token: str) -> str:
    """Validate a single trusted mirror hostname token."""
    from smart_autosorter.core.downloader import DownloadError, _validate_url

    cleaned = token.strip().lower().rstrip(".")
    if not cleaned:
        raise ValueError("Trusted host cannot be empty.")
    if "://" in cleaned or any(
        ch in cleaned for ch in ("/", "?", "#", "@", ":", " ", "\t", "\r", "\n")
    ):
        raise ValueError(
            f"Trusted host '{token}' must be a bare hostname without scheme, port, or path."
        )
    if cleaned.startswith(".") or ".." in cleaned:
        raise ValueError(f"Invalid trusted host: {token}")
    try:
        probe_url = urllib.parse.urlunsplit(("https", cleaned, "", "", ""))
        _validate_url(probe_url, trusted_hosts=[cleaned])
    except DownloadError as exc:
        raise ValueError(str(exc)) from exc
    return cleaned


class ModelManagerModal(ResponsiveModalScreen[dict[str, Any] | None]):
    """Modal screen for interactive local ONNX model, mirror, advisory, and offline zip management."""

    HELP_URL = f"{TROUBLESHOOTING_URL}#model-download-failures"

    BINDINGS = [
        Binding("ctrl+s", "save_all_settings", "Save settings", show=True),
        Binding("escape", "cancel", "Close dialog", show=True),
        Binding("question_mark", "open_help_overlay(True)", "Help", show=False),
        Binding("f1", "open_help_overlay(False)", "Help", show=False),
    ]

    MODAL_CSS = """
    .modal-box {
        padding: 0 1;
        width: 96%;
        max-width: 112;
        max-height: 92%;
    }
    .modal-title {
        margin-bottom: 0;
    }
    .modal-body {
        height: 1fr;
        min-height: 6;
        overflow-y: auto;
    }
    .model-columns {
        layout: horizontal;
        height: auto;
        width: 100%;
    }
    .model-pane {
        width: 1fr;
        height: auto;
        padding-right: 1;
    }
    .model-pane-right {
        width: 1fr;
        height: auto;
        padding-left: 1;
        border-left: solid $surface-lighten-2;
    }
    .field-label {
        margin-top: 0;
        color: $text;
        text-style: bold;
    }
    .input-caption {
        margin-top: 0;
        color: $text-muted;
        width: 100%;
    }
    .info-label {
        margin-top: 0;
        width: 100%;
        color: $text;
    }
    .path-label {
        margin-top: 0;
        width: 100%;
        max-height: 1;
        overflow: hidden;
        text-overflow: ellipsis;
        color: $text;
    }
    .notice-label {
        margin-top: 0;
        width: 100%;
        color: $text-muted;
    }
    .guidance-label {
        margin-top: 0;
        width: 100%;
        color: $warning;
    }
    .validation-label {
        margin-top: 0;
        width: 100%;
        color: $error;
    }
    .validation-ok {
        color: $success;
    }
    .validation-warn {
        color: $warning;
    }
    .path-input-row {
        layout: horizontal;
        height: auto;
        width: 100%;
    }
    .path-input-row Input {
        width: 1fr;
    }
    .path-browse-btn {
        width: auto;
        min-width: 10;
        margin-left: 1;
    }
    #row-ai-consent {
        margin-top: 0;
        margin-bottom: 0;
        height: auto;
    }
    #chk-prefetch-without-runtime {
        margin-top: 0;
        margin-bottom: 0;
        width: 100%;
    }
    .button-row {
        layout: grid;
        grid-size: 3;
        grid-columns: 1fr 1fr 1fr;
        grid-gutter: 0 1;
        height: auto;
        margin-top: 1;
    }
    .button-row Button {
        width: 100%;
        min-width: 0;
        margin: 0;
    }
    Button:focus, Input:focus, Select:focus, Switch:focus, Checkbox:focus {
        border: heavy $accent;
        text-style: bold;
    }
    ModelManagerModal {
        &.narrow .model-columns,
        &.compact .model-columns {
            layout: vertical;
        }
        &.narrow .model-pane,
        &.compact .model-pane {
            width: 100%;
            padding-right: 0;
        }
        &.narrow .model-pane-right,
        &.compact .model-pane-right {
            width: 100%;
            padding-left: 0;
            border-left: none;
            margin-top: 1;
        }
        &.compact .button-row {
            margin-top: 0;
        }
        &.narrow .button-row {
            grid-size: 2;
            grid-columns: 1fr 1fr;
        }
        &.narrow .path-input-row {
            layout: vertical;
        }
        &.narrow .path-browse-btn {
            width: 100%;
            margin-left: 0;
        }
        &.compact .button-row Button {
            height: 1;
            min-height: 1;
            border: none;
            padding: 0;
        }
    }
    """

    _BUSY_ACTION_SELECTORS: tuple[str, ...] = (
        "#btn-start",
        "#btn-retry",
        "#btn-hydrate",
        "#btn-delete",
    )

    def __init__(self, settings=None):
        super().__init__()
        self.settings = settings
        self._prev_is_downloading = False
        self._prev_status_text = ""
        self._last_block_reason = ""
        self._runtime_config_changed = False
        self._changed_fields: set[str] = set()
        self._pending_consent_switch_reverts = 0
        self._staged_consent_revocation = False
        self._last_poll_snapshot: tuple[Any, ...] | None = None
        self._last_lifecycle_snapshot: tuple[Any, ...] | None = None
        self._active_busy_token: dict[str, Any] | None = None
        self._baseline_snapshot: dict[str, Any] = {}
        self._ui_refresh_generation: int = 0

    def _resolve_model_dir(self) -> str:
        """Resolve primary model directory path."""
        from smart_autosorter.core.downloader import resolve_default_model_dir

        return resolve_default_model_dir()

    def compose(self) -> ComposeResult:
        """Compose modal dialog children."""
        from smart_autosorter.core.downloader import DEFAULT_MODEL_URL
        from smart_autosorter.core.security_advisory import DEFAULT_ADVISORY_ENDPOINT

        model_url_val = (
            str(
                getattr(self.settings, "MODEL_URL", DEFAULT_MODEL_URL)
                or DEFAULT_MODEL_URL
            )
            if self.settings
            else DEFAULT_MODEL_URL
        )
        proxy_val = (
            str(getattr(self.settings, "PROXY", "") or "") if self.settings else ""
        )
        trusted_hosts_list = (
            list(getattr(self.settings, "TRUSTED_MODEL_HOSTS", []) or [])
            if self.settings
            else []
        )
        trusted_hosts_val = ", ".join(
            str(h) for h in trusted_hosts_list if str(h).strip()
        )
        advisory_endpoint_val = (
            str(
                getattr(
                    self.settings,
                    "SECURITY_ADVISORY_ENDPOINT",
                    DEFAULT_ADVISORY_ENDPOINT,
                )
                or DEFAULT_ADVISORY_ENDPOINT
            )
            if self.settings
            else DEFAULT_ADVISORY_ENDPOINT
        )
        raw_policy = (
            str(
                getattr(self.settings, "SECURITY_ADVISORY_FALLBACK_POLICY", "strict")
                or "strict"
            )
            .strip()
            .lower()
            if self.settings
            else "strict"
        )
        policy_val = raw_policy if raw_policy in ("strict", "permissive") else "strict"
        consent_granted = (
            getattr(self.settings, "AI_CONSENT_GRANTED", None) is True
            if self.settings is not None
            else False
        )
        gguf_path_val = (
            str(getattr(self.settings, "GENERATIVE_MODEL_PATH", "") or "")
            if self.settings is not None
            else ""
        )
        easyocr_dir_val = (
            str(getattr(self.settings, "EASYOCR_MODEL_DIR", "") or "")
            if self.settings is not None
            else ""
        )
        whisper_cmd_val = (
            str(getattr(self.settings, "WHISPER_CMD", "") or "")
            if self.settings is not None
            and isinstance(getattr(self.settings, "WHISPER_CMD", ""), str)
            else ""
        )
        ffmpeg_path_val = (
            str(getattr(self.settings, "FFMPEG_PATH", "") or "")
            if self.settings is not None
            else ""
        )

        with ModalBox(classes="modal-box"):
            yield Heading(
                "Interactive Model Management",
                level=1,
                classes="modal-title",
                id="modal-title",
            )

            with VerticalScroll(classes="modal-body"):
                with Horizontal(classes="model-columns"):
                    with Vertical(id="col-model-cache", classes="model-pane"):
                        yield Heading(
                            "ONNX Semantic Embeddings:",
                            level=2,
                            classes="field-label",
                        )
                        yield LabeledSwitch(
                            label="Enable Local AI Consent",
                            value=consent_granted,
                            switch_id="switch-ai-consent",
                            tooltip=(
                                "Grant or revoke local AI consent for ONNX model downloads "
                                "and on-device semantic vector indexing"
                            ),
                            id="row-ai-consent",
                        )
                        yield Label(
                            "Status: Checking...",
                            id="lbl-model-status",
                            classes="info-label",
                            markup=False,
                        )
                        yield Label(
                            "Location: Checking...",
                            id="lbl-model-path",
                            classes="path-label",
                            markup=False,
                        )
                        yield Label(
                            "Notice: Local working ./model directories safely ignored",
                            id="lbl-model-scope-note",
                            classes="notice-label",
                            markup=False,
                        )
                        yield Label(
                            "Size on Disk: 0 MB",
                            id="lbl-model-size",
                            classes="info-label",
                            markup=False,
                        )
                        yield Label(
                            "Verification: Checking...",
                            id="lbl-model-hash",
                            classes="info-label",
                            markup=False,
                        )
                        yield Label(
                            "Tracked Registry: model.onnx, tokenizer.json, config.json (+4 manifests)",
                            id="lbl-tracked-files",
                            classes="notice-label",
                            markup=False,
                        )
                        yield Label(
                            "",
                            id="lbl-ml-guidance",
                            classes="guidance-label",
                            markup=False,
                        )
                        chk_prefetch = Checkbox(
                            "Prefetch ONNX weights without onnxruntime (offline pre-staging)",
                            value=False,
                            id="chk-prefetch-without-runtime",
                        )
                        chk_prefetch.tooltip = (
                            "Allow downloading ONNX weights even when optional 'onnxruntime' "
                            "is not installed (for offline staging)"
                        )
                        yield chk_prefetch

                        yield Heading(
                            "Generative Folder Naming (Local GGUF):",
                            level=2,
                            classes="field-label",
                        )
                        yield Label(
                            "GGUF Status: Checking...",
                            id="lbl-gguf-status",
                            classes="info-label",
                            markup=False,
                        )
                        yield Label(
                            "GGUF Location: Checking...",
                            id="lbl-gguf-path",
                            classes="path-label",
                            markup=False,
                        )
                        yield Label(
                            "llama.cpp Runtime: Checking...",
                            id="lbl-gguf-runtime",
                            classes="info-label",
                            markup=False,
                        )
                        yield Label(
                            "",
                            id="lbl-gguf-guidance",
                            classes="guidance-label",
                            markup=False,
                        )
                        yield Label(
                            "Local GGUF Model File or Directory:",
                            classes="input-caption",
                            markup=False,
                        )
                        with Horizontal(classes="path-input-row"):
                            inp_gguf = Input(
                                value=gguf_path_val,
                                placeholder="/path/to/model.gguf (overrides GENERATIVE_NAMING_PATH)",
                                id="input-gguf-path",
                            )
                            inp_gguf.tooltip = "Persisted local .gguf file or directory path for generative folder naming"
                            yield inp_gguf
                            btn_browse_gguf = Button(
                                "Browse",
                                id="btn-browse-gguf",
                                variant="default",
                                classes="path-browse-btn",
                            )
                            btn_browse_gguf.tooltip = "Browse for a local .gguf model file using the native file dialog"
                            yield btn_browse_gguf
                        yield Label(
                            "",
                            id="lbl-gguf-validation",
                            classes="validation-label",
                            markup=False,
                        )

                        yield Heading(
                            "OCR & Audio Extraction Engines (Local Setup):",
                            level=2,
                            classes="field-label",
                        )
                        yield Label(
                            "EasyOCR Status: Checking...",
                            id="lbl-ocr-status",
                            classes="info-label",
                            markup=False,
                        )
                        yield Label(
                            "",
                            id="lbl-ocr-guidance",
                            classes="guidance-label",
                            markup=False,
                        )
                        yield Label(
                            "EasyOCR Offline Weights Directory (.pth):",
                            classes="input-caption",
                            markup=False,
                        )
                        with Horizontal(classes="path-input-row"):
                            inp_ocr = Input(
                                value=easyocr_dir_val,
                                placeholder="/path/to/easyocr/model (overrides EASYOCR_MODULE_PATH)",
                                id="input-easyocr-dir",
                            )
                            inp_ocr.tooltip = "Persisted local directory containing pre-downloaded EasyOCR .pth weights"
                            yield inp_ocr
                            btn_browse_ocr = Button(
                                "Browse",
                                id="btn-browse-easyocr",
                                variant="default",
                                classes="path-browse-btn",
                            )
                            btn_browse_ocr.tooltip = "Browse for a local EasyOCR weights directory using the native folder dialog"
                            yield btn_browse_ocr
                        yield Label(
                            "",
                            id="lbl-easyocr-validation",
                            classes="validation-label",
                            markup=False,
                        )
                        yield Label(
                            "Whisper Audio Status: Checking...",
                            id="lbl-whisper-status",
                            classes="info-label",
                            markup=False,
                        )
                        yield Label(
                            "",
                            id="lbl-whisper-guidance",
                            classes="guidance-label",
                            markup=False,
                        )
                        yield Label(
                            "Whisper CLI Command or Binary Path:",
                            classes="input-caption",
                            markup=False,
                        )
                        with Horizontal(classes="path-input-row"):
                            inp_whisper = Input(
                                value=whisper_cmd_val,
                                placeholder="whisper or /usr/local/bin/whisper",
                                id="input-whisper-cmd",
                            )
                            inp_whisper.tooltip = "Persisted Whisper CLI command or executable path (defaults to 'whisper' on PATH)"
                            yield inp_whisper
                            btn_browse_whisper = Button(
                                "Browse",
                                id="btn-browse-whisper",
                                variant="default",
                                classes="path-browse-btn",
                            )
                            btn_browse_whisper.tooltip = "Browse for the Whisper CLI binary using the native file dialog"
                            yield btn_browse_whisper
                        yield Label(
                            "",
                            id="lbl-whisper-validation",
                            classes="validation-label",
                            markup=False,
                        )
                        yield Label(
                            "FFmpeg Binary Path:",
                            classes="input-caption",
                            markup=False,
                        )
                        with Horizontal(classes="path-input-row"):
                            inp_ffmpeg = Input(
                                value=ffmpeg_path_val,
                                placeholder="ffmpeg or /usr/local/bin/ffmpeg",
                                id="input-ffmpeg-path",
                            )
                            inp_ffmpeg.tooltip = "Persisted FFmpeg binary path for audio transcoding (defaults to 'ffmpeg' on PATH)"
                            yield inp_ffmpeg
                            btn_browse_ffmpeg = Button(
                                "Browse",
                                id="btn-browse-ffmpeg",
                                variant="default",
                                classes="path-browse-btn",
                            )
                            btn_browse_ffmpeg.tooltip = "Browse for the FFmpeg binary using the native file dialog"
                            yield btn_browse_ffmpeg
                        yield Label(
                            "",
                            id="lbl-ffmpeg-validation",
                            classes="validation-label",
                            markup=False,
                        )

                        yield Heading(
                            "Download Progress & Throughput:",
                            level=2,
                            classes="field-label",
                        )
                        pb = ProgressBar(
                            total=100, show_percentage=True, id="progress-bar"
                        )
                        pb.tooltip = "Active model download percentage progress"
                        yield pb

                        lbl_progress = Label(
                            "Idle",
                            id="lbl-progress-status",
                            classes="info-label",
                            markup=False,
                        )
                        lbl_progress.tooltip = (
                            "Current download stage and throughput metrics"
                        )
                        yield lbl_progress

                    with Vertical(
                        id="col-mirror-provisioning", classes="model-pane-right"
                    ):
                        yield Heading(
                            "Mirror & Advisory Provisioning:",
                            level=2,
                            classes="field-label",
                        )

                        yield Label(
                            "Model Source URL:",
                            classes="input-caption",
                            markup=False,
                        )
                        inp_url = Input(
                            value=model_url_val,
                            placeholder="https://models.corp.internal/.../onnx/model.onnx",
                            id="input-model-url",
                        )
                        inp_url.tooltip = "HTTPS model source URL on Hugging Face or an allowlisted mirror"
                        yield inp_url
                        yield Label(
                            "",
                            id="lbl-model-url-validation",
                            classes="validation-label",
                            markup=False,
                        )

                        yield Label(
                            "Trusted Mirror Hosts (comma-separated):",
                            classes="input-caption",
                            markup=False,
                        )
                        inp_hosts = Input(
                            value=trusted_hosts_val,
                            placeholder="models.corp.internal, artifacts.corp.internal",
                            id="input-trusted-hosts",
                        )
                        inp_hosts.tooltip = "Allowlisted HTTPS mirror hostnames (IP literals and loopback blocked)"
                        yield inp_hosts
                        yield Label(
                            "",
                            id="lbl-trusted-hosts-validation",
                            classes="validation-label",
                            markup=False,
                        )

                        yield Label(
                            "Security Advisory Endpoint:",
                            classes="input-caption",
                            markup=False,
                        )
                        inp_adv = Input(
                            value=advisory_endpoint_val,
                            placeholder="https://huggingface.co/api/models",
                            id="input-advisory-endpoint",
                        )
                        inp_adv.tooltip = "HTTPS security advisory endpoint (skipped on HF for allowlisted mirrors unless overridden)"
                        yield inp_adv
                        yield Label(
                            "",
                            id="lbl-advisory-endpoint-validation",
                            classes="validation-label",
                            markup=False,
                        )

                        yield Label(
                            "Advisory Fallback Policy:",
                            classes="input-caption",
                            markup=False,
                        )
                        sel_policy = Select(
                            options=[
                                (
                                    "Strict (Skip Hugging Face for Trusted Mirrors)",
                                    "strict",
                                ),
                                (
                                    "Permissive (Continue on Advisory Timeout)",
                                    "permissive",
                                ),
                            ],
                            value=policy_val,
                            allow_blank=False,
                            id="select-advisory-policy",
                        )
                        sel_policy.tooltip = "Security advisory fallback enforcement policy when endpoint is unreachable"
                        yield sel_policy

                        yield Label(
                            "Network Proxy URL:",
                            classes="input-caption",
                            markup=False,
                        )
                        inp_proxy = Input(
                            value=proxy_val,
                            placeholder="http://proxy.example.com:8080",
                            password=True,
                            id="input-proxy",
                        )
                        inp_proxy.tooltip = (
                            "HTTP/HTTPS proxy URL for model weight transfers"
                        )
                        yield inp_proxy
                        yield Label(
                            "",
                            id="lbl-proxy-validation",
                            classes="validation-label",
                            markup=False,
                        )
                        yield Label(
                            "",
                            id="lbl-provisioning-status",
                            classes="validation-label",
                            markup=False,
                        )

                        yield Label(
                            "Offline Bundle / Sidecar Zip Path:",
                            classes="input-caption",
                            markup=False,
                        )
                        with Horizontal(classes="path-input-row"):
                            inp_zip = Input(
                                value="",
                                placeholder="/path/to/offline_bundle.zip or smart-autosorter-models.zip",
                                id="input-offline-zip",
                            )
                            inp_zip.tooltip = "Optional path to offline_bundle.zip or smart-autosorter-models.zip to hydrate"
                            yield inp_zip
                            btn_browse_zip = Button(
                                "Browse",
                                id="btn-browse-offline-zip",
                                variant="default",
                                classes="path-browse-btn",
                            )
                            btn_browse_zip.tooltip = "Browse for an offline model zip archive using the native file dialog"
                            yield btn_browse_zip
                        yield Label(
                            "",
                            id="lbl-offline-zip-validation",
                            classes="validation-label",
                            markup=False,
                        )

            btn_close = Button("Close", id="btn-close", variant="default")
            btn_close.tooltip = "Close Model Management dialog"

            btn_help = Button("? Help", id="btn-help", variant="default")
            btn_help.tooltip = (
                "Open offline troubleshooting guide for model download failures"
            )

            btn_save_settings = Button(
                "Save Settings", id="btn-save-settings", variant="primary"
            )
            btn_save_settings.tooltip = "Validate and persist model paths, provisioning settings, and AI consent (Ctrl+S)"

            btn_hydrate = Button(
                "Hydrate Offline Zip", id="btn-hydrate", variant="default"
            )
            btn_hydrate.tooltip = "Extract and verify ONNX weights from an offline zip into canonical storage"

            btn_cancel = Button("Stop Download", id="btn-cancel-dl", variant="warning")
            btn_cancel.tooltip = "Stop active model download thread"

            btn_delete = Button(
                "Delete Tracked Weights", id="btn-delete", variant="error"
            )
            btn_delete.tooltip = "Unload in-memory models and delete only tracked ONNX weights (preserves untracked files)"

            btn_retry = Button("Retry Download", id="btn-retry", variant="primary")
            btn_retry.tooltip = "Retry or restart model download"

            btn_start = Button("Start Download", id="btn-start", variant="primary")
            btn_start.tooltip = "Start downloading verified ONNX model weights"

            yield ModalActionBar(
                left=[btn_close, btn_help],
                center=[btn_save_settings, btn_hydrate, btn_cancel, btn_delete],
                right=[btn_retry, btn_start],
                grid=True,
            )

    def on_mount(self) -> None:
        """Focus primary AI consent or download control, start polling, and announce launch."""
        super().on_mount()
        for val_id in (
            "#lbl-gguf-validation",
            "#lbl-easyocr-validation",
            "#lbl-whisper-validation",
            "#lbl-ffmpeg-validation",
            "#lbl-model-url-validation",
            "#lbl-trusted-hosts-validation",
            "#lbl-advisory-endpoint-validation",
            "#lbl-proxy-validation",
            "#lbl-provisioning-status",
            "#lbl-offline-zip-validation",
        ):
            self.query_one(val_id, Label).display = False
        self._refresh_ui_state()
        self._baseline_snapshot = self._capture_config_snapshot()
        consent_granted = (
            getattr(self.settings, "AI_CONSENT_GRANTED", None) is True
            if self.settings is not None
            else bool(self.query_one("#switch-ai-consent", Switch).value)
        )
        btn_start = self.query_one("#btn-start", Button)
        if not consent_granted or btn_start.disabled:
            self.query_one("#switch-ai-consent", Switch).focus()
        else:
            btn_start.focus()
        self.announce("Opened Model Management dialog.")
        self._last_poll_snapshot = self._snapshot_download_state()
        self._last_lifecycle_snapshot = self._extract_lifecycle_snapshot(
            self._last_poll_snapshot
        )
        self.set_interval(0.2, self._poll_download_status)

    def _persist_settings_now(self) -> None:
        """Persist settings immediately to disk if supported."""
        if self.settings is None:
            return
        if hasattr(self.settings, "flush"):
            with contextlib.suppress(Exception):
                self.settings.flush()
        if hasattr(self.settings, "_save"):
            with contextlib.suppress(Exception):
                self.settings._save()

    @on(Switch.Changed, "#switch-ai-consent")
    def _on_ai_consent_toggled(self, event: Switch.Changed) -> None:
        """Stage AI consent changes in memory until saved (or download starts)."""
        enabled = bool(event.value)
        if enabled and self._pending_consent_switch_reverts > 0:
            self._pending_consent_switch_reverts -= 1
            return
        self._last_block_reason = ""

        if enabled:
            self._staged_consent_revocation = False
            self.announce(
                "AI consent enabled; save settings to apply.", priority="polite"
            )
            return

        from smart_autosorter.ui.modals.consent_coordinator import (
            prompt_consent_revocation,
        )

        def _on_confirm_revoke() -> None:
            self._staged_consent_revocation = True
            self.announce(
                "AI consent revocation staged; save settings to apply.",
                priority="polite",
            )

        def _on_cancel_revoke() -> None:
            self._staged_consent_revocation = False
            self._pending_consent_switch_reverts += 1
            event.switch.value = True

        pushed = prompt_consent_revocation(
            self,
            on_confirm=_on_confirm_revoke,
            on_cancel=_on_cancel_revoke,
        )
        if not pushed:
            _on_cancel_revoke()

    def _commit_staged_ai_consent(self) -> bool:
        """Commit staged AI consent enablement or revocation to settings and artifacts."""
        try:
            switch_consent = bool(self.query_one("#switch-ai-consent", Switch).value)
        except (NoMatches, LookupError, AttributeError):
            return False

        prior_consent = (
            getattr(self.settings, "AI_CONSENT_GRANTED", None) is True
            if self.settings is not None
            else bool(self._baseline_snapshot.get("AI_CONSENT_GRANTED", False))
        )

        if not switch_consent and (self._staged_consent_revocation or prior_consent):
            from smart_autosorter.ui.modals.consent_coordinator import revoke_ai_consent

            def _on_purge_done(_success: bool, _err: Exception | None) -> None:
                with contextlib.suppress(AttributeError, RuntimeError):
                    self._refresh_app_status()

            revoke_ai_consent(
                self,
                self.settings,
                persist_settings=self._persist_settings_now,
                on_purge_done=_on_purge_done,
            )
            self._staged_consent_revocation = False
            self._runtime_config_changed = True
            self._changed_fields.add("AI_CONSENT_GRANTED")
            self._changed_fields.add("AI_ASSISTED_NAMING")
            if self._baseline_snapshot:
                self._baseline_snapshot["AI_CONSENT_GRANTED"] = False
            return True

        if switch_consent and not prior_consent:
            if self.settings is not None:
                setattr(self.settings, "AI_CONSENT_GRANTED", True)
                self._persist_settings_now()
            self._staged_consent_revocation = False
            self._runtime_config_changed = True
            self._changed_fields.add("AI_CONSENT_GRANTED")
            if self._baseline_snapshot:
                self._baseline_snapshot["AI_CONSENT_GRANTED"] = True
            return True

        self._staged_consent_revocation = False
        return False

    @on(
        Button.Pressed,
        "#btn-browse-gguf, #btn-browse-easyocr, #btn-browse-whisper, "
        "#btn-browse-ffmpeg, #btn-browse-offline-zip",
    )
    def action_browse_local_path(self, event: Button.Pressed) -> None:
        """Launch native file or directory picker for a local path input."""
        btn_id = event.button.id or ""
        cfg = _BROWSE_PATH_CONFIGS.get(btn_id)
        if cfg is None:
            return
        initial_dir: str | None = None
        with contextlib.suppress(NoMatches, LookupError, AttributeError, OSError):
            raw_val = self.query_one(cfg["input_id"], Input).value.strip()
            if raw_val:
                cand = Path(raw_val).expanduser()
                parent = cand if cand.is_dir() else cand.parent
                if parent.exists():
                    initial_dir = str(parent)
        if not initial_dir:
            with contextlib.suppress(
                RuntimeError, AttributeError, LookupError, OSError
            ):
                base_dir = getattr(self.app, "base_dir", None)
                if base_dir and Path(str(base_dir)).exists():
                    initial_dir = str(base_dir)
        self._browse_local_path_worker(btn_id, initial_dir)

    @work(thread=True)
    def _browse_local_path_worker(self, btn_id: str, initial_dir: str | None) -> None:
        """Run native file or directory selection off the Textual main thread."""
        from smart_autosorter.core.native_dialog import (
            NativeDialogError,
            select_native_directory,
            select_native_file,
        )

        cfg = _BROWSE_PATH_CONFIGS.get(btn_id)
        if cfg is None:
            return
        try:
            if cfg["mode"] == "directory":
                selected = select_native_directory(initial_dir)
            else:
                selected = select_native_file(
                    initial_dir=initial_dir,
                    title=cfg["title"],
                    extensions=cfg["extensions"],
                )
        except (NativeDialogError, OSError, RuntimeError, ValueError) as exc:
            self.dispatch_to_ui(self._on_local_path_browse_failed, btn_id, str(exc))
            return

        if selected:
            self.dispatch_to_ui(self._on_local_path_selected, btn_id, selected)
        else:
            item_label = str(cfg["item_label"])
            self.dispatch_to_ui(
                self.announce,
                f"{item_label[0].upper()}{item_label[1:]} selection cancelled.",
                priority="polite",
            )

    def _on_local_path_selected(self, btn_id: str, selected_path: str) -> None:
        """Populate the target input with the path chosen in the native dialog."""
        if not self.is_mounted:
            return
        cfg = _BROWSE_PATH_CONFIGS.get(btn_id)
        if cfg is None:
            return
        with contextlib.suppress(NoMatches, LookupError, AttributeError):
            self.query_one(cfg["input_id"], Input).value = selected_path
            self._set_validation_label(cfg["label_id"], "", level="ok")
        self.announce(
            f"Selected {cfg['item_label']}: {selected_path}",
            priority="polite",
        )

    def _on_local_path_browse_failed(self, btn_id: str, reason: str) -> None:
        """Show an inline warning and focus the manual input when native picker fails."""
        if not self.is_mounted:
            return
        cfg = _BROWSE_PATH_CONFIGS.get(btn_id)
        if cfg is None:
            return
        msg = (
            f"Native picker unavailable ({reason}); "
            f"enter {cfg['item_label']} path manually."
        )
        with contextlib.suppress(NoMatches, LookupError, AttributeError):
            self._set_validation_label(cfg["label_id"], msg, level="warn")
            self.query_one(cfg["input_id"], Input).focus()
        self.announce(msg, priority="assertive")

    @on(Checkbox.Changed, "#chk-prefetch-without-runtime")
    def _on_prefetch_toggled(self, _event: Checkbox.Changed) -> None:
        """Clear prior blocked-download status when prefetch override changes."""
        self._last_block_reason = ""

    def _set_validation_label(
        self, label_id: str, message: str, *, level: str = "error"
    ) -> None:
        """Update an inline validation label with appropriate visibility and style."""
        lbl = self.query_one(label_id, Label)
        lbl.remove_class("validation-ok", "validation-warn")
        if level == "ok":
            lbl.add_class("validation-ok")
        elif level == "warn":
            lbl.add_class("validation-warn")
        lbl.update(message)
        lbl.display = bool(message)

    def _snapshot_widget_value(self, selector: str) -> Any:
        """Read a normalized snapshot value for a tracked persisted control."""
        widget = self.query_one(selector)
        if isinstance(widget, Switch):
            return bool(widget.value)
        if isinstance(widget, Select):
            raw = widget.value
            return "" if (raw is Select.BLANK or raw is None) else str(raw)
        if isinstance(widget, Input):
            return widget.value
        return getattr(widget, "value", None)

    def _capture_config_snapshot(
        self, keys: tuple[str, ...] | list[str] | None = None
    ) -> dict[str, Any]:
        """Capture current widget values for all tracked persisted controls (or a subset)."""
        target_keys = (
            keys if keys is not None else tuple(_TRACKED_CONFIG_SELECTORS.keys())
        )
        snapshot: dict[str, Any] = {}
        for key in target_keys:
            selector = _TRACKED_CONFIG_SELECTORS.get(key)
            if not selector:
                continue
            with contextlib.suppress(NoMatches, LookupError, AttributeError):
                snapshot[key] = self._snapshot_widget_value(selector)
        return snapshot

    def _has_unsaved_changes(
        self, keys: tuple[str, ...] | list[str] | None = None
    ) -> bool:
        """Return True when any tracked persisted control differs from the baseline snapshot."""
        if not self._baseline_snapshot:
            return False
        target_keys = (
            list(keys) if keys is not None else list(self._baseline_snapshot.keys())
        )
        current = self._capture_config_snapshot(target_keys)
        return any(
            current.get(key) != self._baseline_snapshot[key]
            for key in target_keys
            if key in current and key in self._baseline_snapshot
        )

    @on(Input.Submitted, "#input-gguf-path")
    @on(Input.Submitted, "#input-easyocr-dir")
    @on(Input.Submitted, "#input-whisper-cmd")
    @on(Input.Submitted, "#input-ffmpeg-path")
    @on(Input.Submitted, "#input-model-url")
    @on(Input.Submitted, "#input-trusted-hosts")
    @on(Input.Submitted, "#input-advisory-endpoint")
    @on(Input.Submitted, "#input-proxy")
    @on(Button.Pressed, "#btn-save-settings")
    def action_save_all_settings(self) -> None:
        """Validate and persist local model paths, provisioning fields, and staged AI consent."""
        self._save_all_settings()

    def _validate_model_paths(self) -> tuple[dict[str, str], list[str]]:
        """Validate local GGUF, EasyOCR, Whisper, and FFmpeg path inputs and update inline labels."""
        from pydantic import ValidationError

        from smart_autosorter.config import Settings

        field_specs = (
            ("GENERATIVE_MODEL_PATH", "#input-gguf-path", "#lbl-gguf-validation"),
            ("EASYOCR_MODEL_DIR", "#input-easyocr-dir", "#lbl-easyocr-validation"),
            ("WHISPER_CMD", "#input-whisper-cmd", "#lbl-whisper-validation"),
            ("FFMPEG_PATH", "#input-ffmpeg-path", "#lbl-ffmpeg-validation"),
        )

        validated: dict[str, str] = {}
        errors: list[str] = []

        for field_name, input_id, label_id in field_specs:
            raw_val = self.query_one(input_id, Input).value
            try:
                probe = Settings.model_validate({field_name: raw_val})
                validated[field_name] = str(getattr(probe, field_name))
                self._set_validation_label(label_id, "", level="ok")
            except (ValidationError, ValueError) as exc:
                err_msg = str(exc)
                if isinstance(exc, ValidationError) and exc.errors():
                    err_msg = str(exc.errors()[0].get("msg", err_msg))
                self._set_validation_label(
                    label_id, f"Invalid: {err_msg}", level="error"
                )
                errors.append(f"{field_name}: {err_msg}")

        return validated, errors

    def _validate_provisioning_settings(self) -> tuple[dict[str, Any], list[str]]:
        """Validate mirror URL, trusted hosts, advisory endpoint, policy, and proxy inputs."""
        from smart_autosorter.core.downloader import (
            DEFAULT_MODEL_URL,
            DownloadError,
            _validate_url,
        )
        from smart_autosorter.core.exceptions import ModelVerificationError
        from smart_autosorter.core.security_advisory import (
            DEFAULT_ADVISORY_ENDPOINT,
            _validate_advisory_url,
        )

        self._set_validation_label("#lbl-provisioning-status", "", level="ok")

        raw_hosts = _parse_trusted_hosts_csv(
            self.query_one("#input-trusted-hosts", Input).value
        )
        trusted_hosts: list[str] = []
        host_errors: list[str] = []
        for token in raw_hosts:
            try:
                trusted_hosts.append(_validate_trusted_host_token(token))
            except ValueError as exc:
                host_errors.append(str(exc))

        errors: list[str] = []
        if host_errors:
            host_err = "; ".join(host_errors)
            self._set_validation_label(
                "#lbl-trusted-hosts-validation", f"Invalid: {host_err}", level="error"
            )
            errors.append(f"TRUSTED_MODEL_HOSTS: {host_err}")
        else:
            self._set_validation_label("#lbl-trusted-hosts-validation", "", level="ok")

        model_url = (
            self.query_one("#input-model-url", Input).value.strip() or DEFAULT_MODEL_URL
        )
        try:
            _validate_url(model_url, trusted_hosts=trusted_hosts)
            self._set_validation_label("#lbl-model-url-validation", "", level="ok")
        except (DownloadError, ValueError) as exc:
            err_msg = str(exc)
            self._set_validation_label(
                "#lbl-model-url-validation", f"Invalid: {err_msg}", level="error"
            )
            errors.append(f"MODEL_URL: {err_msg}")

        advisory_endpoint = (
            self.query_one("#input-advisory-endpoint", Input).value.strip()
            or DEFAULT_ADVISORY_ENDPOINT
        )
        try:
            _validate_advisory_url(advisory_endpoint, trusted_hosts=trusted_hosts)
            self._set_validation_label(
                "#lbl-advisory-endpoint-validation", "", level="ok"
            )
        except (ModelVerificationError, ValueError) as exc:
            err_msg = str(exc)
            self._set_validation_label(
                "#lbl-advisory-endpoint-validation",
                f"Invalid: {err_msg}",
                level="error",
            )
            errors.append(f"SECURITY_ADVISORY_ENDPOINT: {err_msg}")

        raw_policy = self.query_one("#select-advisory-policy", Select).value
        policy_val = (
            str(raw_policy).strip().lower()
            if isinstance(raw_policy, str) and raw_policy.strip()
            else ""
        )
        if policy_val not in ("strict", "permissive"):
            errors.append(
                "SECURITY_ADVISORY_FALLBACK_POLICY: Must be 'strict' or 'permissive'."
            )

        raw_proxy = self.query_one("#input-proxy", Input).value
        proxy_val = ""
        try:
            proxy_val = _validate_proxy_url(raw_proxy)
            self._set_validation_label("#lbl-proxy-validation", "", level="ok")
        except ValueError as exc:
            err_msg = str(exc)
            self._set_validation_label(
                "#lbl-proxy-validation", f"Invalid: {err_msg}", level="error"
            )
            errors.append(f"PROXY: {err_msg}")

        new_values: dict[str, Any] = {
            "MODEL_URL": model_url,
            "TRUSTED_MODEL_HOSTS": trusted_hosts,
            "SECURITY_ADVISORY_ENDPOINT": advisory_endpoint,
            "SECURITY_ADVISORY_FALLBACK_POLICY": policy_val,
            "PROXY": proxy_val,
        }
        return new_values, errors

    def _persist_provisioning_values(
        self,
        new_values: dict[str, Any],
        *,
        announce_success: bool = False,
    ) -> tuple[str, str] | None:
        """Persist already-validated provisioning values with rollback on save error."""
        from smart_autosorter.core.downloader import DownloadManager
        from smart_autosorter.core.security_advisory import SecurityAdvisoryClient
        from smart_autosorter.core.text_utils import (
            redact_proxy_url,
            sanitize_secret_patterns,
        )
        from smart_autosorter.ui.notifications import notify

        changed_provisioning_fields: set[str] = set()
        prior_values: dict[str, Any] = {}

        if self.settings is not None:
            for field_name, new_val in new_values.items():
                prior_val = getattr(self.settings, field_name, None)
                prior_values[field_name] = (
                    list(prior_val) if isinstance(prior_val, list) else prior_val
                )
                if prior_values[field_name] != new_val:
                    changed_provisioning_fields.add(field_name)
                setattr(self.settings, field_name, new_val)

            save_fn = getattr(self.settings, "_save", None)
            if callable(save_fn):
                try:
                    save_fn()
                except (OSError, ValueError, RuntimeError) as exc:
                    settings_model = getattr(self.settings, "_settings_model", None)
                    for field_name, prior_val in prior_values.items():
                        if prior_val is None:
                            continue
                        if settings_model is not None:
                            setattr(settings_model, field_name, prior_val)
                        else:
                            setattr(self.settings, field_name, prior_val)
                    safe_err = sanitize_secret_patterns(
                        redact_proxy_url(str(exc)), replacement="[REDACTED]"
                    )
                    err_msg = f"Failed to save provisioning settings: {safe_err}"
                    self._set_validation_label(
                        "#lbl-provisioning-status", err_msg, level="error"
                    )
                    notify(err_msg, type="error")
                    self.announce(err_msg, priority="assertive")
                    return None
        else:
            changed_provisioning_fields.update(new_values.keys())

        if changed_provisioning_fields:
            self._runtime_config_changed = True
            self._changed_fields.update(changed_provisioning_fields)

        adv_client = SecurityAdvisoryClient.get_instance()
        if self.settings is not None:
            adv_client._settings = self.settings

        dm = DownloadManager.get_instance()
        if self.settings is not None:
            dm._settings = self.settings
        proxy_val = str(new_values["PROXY"])
        dm.update_proxy(proxy_val)

        if self._baseline_snapshot:
            self._baseline_snapshot.update(
                self._capture_config_snapshot(
                    tuple(_PROVISIONING_FIELD_SELECTORS.keys())
                )
            )

        if announce_success:
            msg = "Saved provisioning settings."
            self._set_validation_label("#lbl-provisioning-status", msg, level="ok")
            notify(msg, type="info")
            self.announce(msg, priority="polite")

        return str(new_values["MODEL_URL"]), proxy_val

    def _apply_provisioning_settings(
        self, *, announce_success: bool = False
    ) -> tuple[str, str] | None:
        """Validate, persist, and apply mirror, advisory, proxy, and model URL controls."""
        from smart_autosorter.ui.notifications import notify

        new_values, errors = self._validate_provisioning_settings()
        if errors:
            summary = f"Invalid provisioning setting(s): {'; '.join(errors)}"
            self._set_validation_label(
                "#lbl-provisioning-status", summary, level="error"
            )
            notify(summary, type="error")
            self.announce(summary, priority="assertive")
            return None
        return self._persist_provisioning_values(
            new_values, announce_success=announce_success
        )

    def _save_all_settings(self) -> bool:
        """Validate and persist local paths, provisioning settings, and staged AI consent together."""
        from smart_autosorter.ui.notifications import notify

        validated_paths, path_errors = self._validate_model_paths()
        provisioning_values, provisioning_errors = (
            self._validate_provisioning_settings()
        )

        if provisioning_errors:
            prov_summary = (
                f"Invalid provisioning setting(s): {'; '.join(provisioning_errors)}"
            )
            self._set_validation_label(
                "#lbl-provisioning-status", prov_summary, level="error"
            )

        all_errors = [*path_errors, *provisioning_errors]
        if all_errors:
            summary = f"Invalid model manager setting(s): {'; '.join(all_errors)}"
            notify(summary, type="error")
            self.announce(summary, priority="assertive")
            return False

        persisted_prov = self._persist_provisioning_values(
            provisioning_values, announce_success=False
        )
        if persisted_prov is None:
            return False

        changed_path_fields: set[str] = set()
        if self.settings is not None:
            for field_name, cleaned_val in validated_paths.items():
                prior_val = getattr(self.settings, field_name, None)
                prior_str = (
                    str(prior_val or "")
                    if not isinstance(prior_val, list)
                    else str(prior_val)
                )
                if prior_str != cleaned_val:
                    changed_path_fields.add(field_name)
                setattr(self.settings, field_name, cleaned_val)
            self._persist_settings_now()
        else:
            changed_path_fields.update(k for k, v in validated_paths.items() if v)

        if changed_path_fields:
            self._runtime_config_changed = True
            self._changed_fields.update(changed_path_fields)
            from smart_autosorter.core.model_registry import SharedModelRegistry

            registry = SharedModelRegistry.get_instance()
            if "EASYOCR_MODEL_DIR" in changed_path_fields:
                registry.clear_cached_settings()
                registry.unload_model("easyocr")
            if "GENERATIVE_MODEL_PATH" in changed_path_fields:
                registry.clear_cached_settings()
                registry.unload_model("generative_naming")

        self._commit_staged_ai_consent()

        self._refresh_ui_state(force=True, post_save_validated=validated_paths)
        self._refresh_app_status()

        if self._baseline_snapshot:
            self._baseline_snapshot.update(self._capture_config_snapshot())

        msg = "Saved model manager settings."
        self._set_validation_label("#lbl-provisioning-status", msg, level="ok")
        notify(msg, type="info")
        self.announce(msg, priority="polite")
        return True

    def _apply_post_save_path_validation_labels(
        self,
        validated: dict[str, str],
        gen_state: dict[str, Any],
        ocr_state: dict[str, Any],
        whisper_state: dict[str, Any],
    ) -> None:
        """Populate post-save inline validation labels from off-thread runtime states."""
        if not self.is_mounted:
            return
        try:
            if validated.get("GENERATIVE_MODEL_PATH"):
                if gen_state.get("ready"):
                    self._set_validation_label(
                        "#lbl-gguf-validation", "Saved — GGUF ready.", level="ok"
                    )
                elif gen_state.get("gguf_valid"):
                    self._set_validation_label(
                        "#lbl-gguf-validation",
                        "Saved — valid GGUF found (install 'smart-autosorter[ml]' for llama.cpp).",
                        level="warn",
                    )
                else:
                    self._set_validation_label(
                        "#lbl-gguf-validation",
                        f"Saved — {gen_state.get('detail', 'GGUF path not ready.')}",
                        level="warn",
                    )

            if validated.get("EASYOCR_MODEL_DIR"):
                if ocr_state.get("ready"):
                    self._set_validation_label(
                        "#lbl-easyocr-validation", "Saved — EasyOCR ready.", level="ok"
                    )
                elif ocr_state.get("weights_present"):
                    self._set_validation_label(
                        "#lbl-easyocr-validation",
                        "Saved — .pth weights found (install 'smart-autosorter[ml]' for easyocr).",
                        level="warn",
                    )
                else:
                    self._set_validation_label(
                        "#lbl-easyocr-validation",
                        "Saved — no .pth weights found in directory yet.",
                        level="warn",
                    )

            if validated.get("WHISPER_CMD"):
                if whisper_state.get("whisper_available"):
                    self._set_validation_label(
                        "#lbl-whisper-validation",
                        "Saved — Whisper binary found.",
                        level="ok",
                    )
                else:
                    self._set_validation_label(
                        "#lbl-whisper-validation",
                        "Saved — Whisper binary not found or not executable.",
                        level="warn",
                    )
            if validated.get("FFMPEG_PATH"):
                if whisper_state.get("ffmpeg_available"):
                    self._set_validation_label(
                        "#lbl-ffmpeg-validation",
                        "Saved — FFmpeg binary found.",
                        level="ok",
                    )
                else:
                    self._set_validation_label(
                        "#lbl-ffmpeg-validation",
                        "Saved — FFmpeg binary not found or not executable.",
                        level="warn",
                    )
        except (NoMatches, LookupError, AttributeError):
            return

    def _apply_ui_state(
        self,
        *,
        model_dir: str,
        runtime: dict[str, Any],
        gen_runtime: dict[str, Any],
        ocr_state: dict[str, Any],
        whisper_state: dict[str, Any],
        dir_meta: dict[str, Any],
        post_save_validated: dict[str, str] | None = None,
    ) -> None:
        """Apply off-thread inspection results to modal widgets on the main loop."""
        from smart_autosorter.core.downloader import DownloadManager

        if not self.is_mounted:
            return

        dm = DownloadManager.get_instance()
        readonly_bundle = bool(dir_meta.get("readonly_bundle", False))
        onnx_available = bool(runtime.get("onnxruntime_available", False))
        consent_granted = bool(runtime.get("consent_granted", False))
        model_exists = bool(dir_meta.get("model_exists", False))
        tmp_exists = bool(dir_meta.get("tmp_exists", False))
        tmp_size_bytes = int(dir_meta.get("tmp_size_bytes", 0) or 0)
        has_tracked_or_tmp = bool(dir_meta.get("has_tracked_or_tmp", False))

        try:
            lbl_status = self.query_one("#lbl-model-status", Label)
            lbl_path = self.query_one("#lbl-model-path", Label)
            lbl_scope_note = self.query_one("#lbl-model-scope-note", Label)
            lbl_size = self.query_one("#lbl-model-size", Label)
            lbl_hash = self.query_one("#lbl-model-hash", Label)
            lbl_ml = self.query_one("#lbl-ml-guidance", Label)
            chk_prefetch = self.query_one("#chk-prefetch-without-runtime", Checkbox)

            readonly_tag = " [READ-ONLY BUNDLE]" if readonly_bundle else ""
            lbl_path.update(f"Location: {model_dir}{readonly_tag}")
            if readonly_bundle:
                lbl_scope_note.update(
                    "Notice: Read-only packaged/offline bundle (deletion disabled); working ./model ignored"
                )
            else:
                lbl_scope_note.update(
                    "Notice: Local working ./model directories safely ignored"
                )

            if onnx_available:
                if not consent_granted:
                    lbl_ml.update(
                        "AI consent is disabled ([AI: Disabled]). Enable 'Enable Local AI Consent' above to download or use ONNX vectors."
                    )
                    lbl_ml.display = True
                else:
                    lbl_ml.update("")
                    lbl_ml.display = False
                chk_prefetch.display = False
            else:
                lbl_ml.update(
                    "ML extra absent: install 'smart-autosorter[ml]' (uv sync --extra ml); TF-IDF fallback active."
                )
                lbl_ml.display = True
                chk_prefetch.display = True

            lbl_gguf_status = self.query_one("#lbl-gguf-status", Label)
            lbl_gguf_path = self.query_one("#lbl-gguf-path", Label)
            lbl_gguf_runtime = self.query_one("#lbl-gguf-runtime", Label)
            lbl_gguf_guidance = self.query_one("#lbl-gguf-guidance", Label)

            gen_status_code = str(gen_runtime.get("status") or "NOT_CONFIGURED")
            if gen_runtime.get("ready"):
                gguf_size_mb = float(gen_runtime.get("size_bytes", 0) or 0) / (
                    1024 * 1024
                )
                lbl_gguf_status.update(
                    f"GGUF Status: Ready ({gguf_size_mb:.2f} MB verified)"
                )
                lbl_gguf_guidance.update("")
                lbl_gguf_guidance.display = False
            elif gen_status_code == "MISSING_ML_EXTRA":
                lbl_gguf_status.update(
                    "GGUF Status: Weights Present (ML Extra Missing)"
                )
                lbl_gguf_guidance.update(str(gen_runtime.get("detail") or ""))
                lbl_gguf_guidance.display = True
            elif gen_status_code == "INVALID_WEIGHTS":
                lbl_gguf_status.update("GGUF Status: Invalid GGUF Weights")
                lbl_gguf_guidance.update(str(gen_runtime.get("detail") or ""))
                lbl_gguf_guidance.display = True
            else:
                lbl_gguf_status.update("GGUF Status: Not Configured (Local Setup Only)")
                lbl_gguf_guidance.update(str(gen_runtime.get("detail") or ""))
                lbl_gguf_guidance.display = True

            gguf_loc = (
                gen_runtime.get("gguf_file")
                or gen_runtime.get("model_path")
                or "Unconfigured"
            )
            lbl_gguf_path.update(f"GGUF Location: {gguf_loc}")
            lbl_gguf_runtime.update(
                "llama.cpp Runtime: Available"
                if gen_runtime.get("llama_cpp_available")
                else "llama.cpp Runtime: Not installed ('smart-autosorter[ml]')"
            )

            lbl_ocr_status = self.query_one("#lbl-ocr-status", Label)
            lbl_ocr_guidance = self.query_one("#lbl-ocr-guidance", Label)
            if ocr_state.get("ready"):
                lbl_ocr_status.update(
                    f"EasyOCR Status: Ready ({ocr_state.get('display_dir')})"
                )
                lbl_ocr_guidance.update("")
                lbl_ocr_guidance.display = False
            elif ocr_state.get("status") == "WEIGHTS_MISSING":
                lbl_ocr_status.update(
                    f"EasyOCR Status: Weights Missing ({ocr_state.get('display_dir')})"
                )
                lbl_ocr_guidance.update(str(ocr_state.get("detail") or ""))
                lbl_ocr_guidance.display = True
            else:
                lbl_ocr_status.update(
                    "EasyOCR Status: Offline (ML Extra / Weights Absent)"
                )
                lbl_ocr_guidance.update(str(ocr_state.get("detail") or ""))
                lbl_ocr_guidance.display = True

            lbl_whisper_status = self.query_one("#lbl-whisper-status", Label)
            lbl_whisper_guidance = self.query_one("#lbl-whisper-guidance", Label)
            if whisper_state.get("ready"):
                lbl_whisper_status.update(
                    "Whisper Audio Status: Ready (whisper + ffmpeg)"
                )
                lbl_whisper_guidance.update("")
                lbl_whisper_guidance.display = False
            else:
                whisper_status_code = str(whisper_state.get("status") or "")
                whisper_label = _WHISPER_STATUS_LABELS.get(
                    whisper_status_code, "Unavailable"
                )
                lbl_whisper_status.update(f"Whisper Audio Status: {whisper_label}")
                lbl_whisper_guidance.update(str(whisper_state.get("detail") or ""))
                lbl_whisper_guidance.display = True

            if model_exists:
                total_bytes = float(runtime.get("size_bytes", 0) or 0)
                size_mb = total_bytes / (1024 * 1024)
                lbl_size.update(f"Size on Disk: {size_mb:.2f} MB")
                verified = bool(runtime.get("verified", False))
                bundle_state = str(runtime.get("disk_bundle_status") or "")
                bundle_detail = str(runtime.get("detail") or "")
                if verified:
                    status_suffix = "" if onnx_available else " ([AI: Fallback])"
                    lbl_status.update(f"Status: Downloaded & Present{status_suffix}")
                    lbl_hash.update(
                        "Verification: Valid (7 of 7 Valid, Cryptographically Verified)"
                    )
                elif bundle_state == "incomplete":
                    lbl_status.update("Status: Incomplete Bundle")
                    lbl_hash.update(
                        f"Verification: Incomplete Warning ({bundle_detail})"
                    )
                else:
                    lbl_status.update("Status: Downloaded (Unverified)")
                    lbl_hash.update("Verification: Corrupted or Unverified")
            elif tmp_exists:
                size_mb = tmp_size_bytes / (1024 * 1024)
                lbl_size.update(f"Size on Disk: {size_mb:.2f} MB (Incomplete)")
                lbl_status.update("Status: Downloading / Incomplete")
                lbl_hash.update("Verification: Pending Finalization")
            else:
                lbl_size.update("Size on Disk: 0 MB")
                lbl_status.update("Status: Missing (Not Downloaded)")
                lbl_hash.update("Verification: N/A")

            is_dl = dm.state["is_downloading"]
            is_local_busy = self.is_busy
            self.query_one("#btn-start", Button).disabled = is_dl or is_local_busy
            self.query_one("#btn-cancel-dl", Button).disabled = not is_dl
            self.query_one("#btn-retry", Button).disabled = is_dl or is_local_busy
            self.query_one("#btn-hydrate", Button).disabled = is_dl or is_local_busy
            self.query_one("#btn-delete", Button).disabled = (
                is_local_busy
                or readonly_bundle
                or not (has_tracked_or_tmp or tmp_exists or is_dl)
            )
        except (NoMatches, LookupError, AttributeError):
            return

        if post_save_validated is not None:
            self._apply_post_save_path_validation_labels(
                post_save_validated, gen_runtime, ocr_state, whisper_state
            )

    async def _refresh_ui_state_async(
        self,
        generation: int,
        *,
        force: bool = False,
        post_save_validated: dict[str, str] | None = None,
    ) -> None:
        """Gather runtime states and directory metadata off-thread and apply UI updates."""
        import asyncio

        from smart_autosorter.ui.ai_runtime import (
            collect_model_dir_metadata,
            get_model_inspection_coordinator,
        )

        coordinator = get_model_inspection_coordinator()
        try:
            model_dir = await asyncio.to_thread(self._resolve_model_dir)
            (
                runtime,
                gen_runtime,
                ocr_state,
                whisper_state,
                dir_meta,
            ) = await asyncio.gather(
                coordinator.get_ai_runtime_state(self.settings, force=force),
                coordinator.inspect_generative_runtime_state(
                    self.settings, force=force
                ),
                coordinator.inspect_easyocr_runtime_state(self.settings, force=force),
                coordinator.inspect_whisper_runtime_state(self.settings, force=force),
                asyncio.to_thread(collect_model_dir_metadata, model_dir),
            )
        except (OSError, RuntimeError, ValueError, TypeError, AttributeError, KeyError):
            return
        if not self.is_mounted or generation != self._ui_refresh_generation:
            return
        self._apply_ui_state(
            model_dir=model_dir,
            runtime=runtime,
            gen_runtime=gen_runtime,
            ocr_state=ocr_state,
            whisper_state=whisper_state,
            dir_meta=dir_meta,
            post_save_validated=post_save_validated,
        )

    def _refresh_ui_state(
        self,
        *,
        force: bool = False,
        post_save_validated: dict[str, str] | None = None,
    ) -> None:
        """Schedule off-thread refresh of model file info labels, runtime guidance, and buttons."""
        from functools import partial

        from smart_autosorter.ui.ai_runtime import get_model_inspection_coordinator

        if not self.is_attached:
            return
        coordinator = get_model_inspection_coordinator()
        generation = coordinator.next_generation()
        self._ui_refresh_generation = generation
        try:
            self.run_worker(
                partial(
                    self._refresh_ui_state_async,
                    generation,
                    force=force,
                    post_save_validated=post_save_validated,
                ),
                name="model_manager_refresh",
                group="model_manager_refresh",
                exclusive=False,
            )
        except (RuntimeError, LookupError, AttributeError):
            return

    def _snapshot_download_state(self) -> tuple[Any, ...]:
        """Build a lightweight change-detection signature of the current download state."""
        from smart_autosorter.core.downloader import DownloadManager, DownloadState

        dm = DownloadManager.get_instance()
        is_dl = bool(dm.state["is_downloading"])
        prog = float(dm.state["progress"])
        status_text = str(dm.state["status_text"] or "")
        err = dm.state["error"]
        succ = bool(dm.state["success"])
        status = dm.state.get("status")
        is_cancelled = (
            status == DownloadState.CANCELLED
            or "cancelled" in status_text.lower()
            or (
                getattr(dm, "cancel_event", None) is not None
                and dm.cancel_event.is_set()
            )
        )
        return (
            is_dl,
            round(prog, 4),
            status_text,
            str(err) if err is not None else None,
            succ,
            status,
            is_cancelled,
            self._last_block_reason,
        )

    @staticmethod
    def _extract_lifecycle_snapshot(
        poll_snapshot: tuple[Any, ...],
    ) -> tuple[Any, ...]:
        """Extract lifecycle fields from a poll snapshot, excluding progress and status text."""
        return (
            poll_snapshot[0],
            poll_snapshot[3],
            poll_snapshot[4],
            poll_snapshot[5],
            poll_snapshot[6],
            poll_snapshot[7],
        )

    def _refresh_app_status(self) -> None:
        """Refresh parent application status bar badge if supported."""
        update_fn = getattr(self.app, "update_status", None)
        if callable(update_fn):
            try:
                update_fn()
            except (AttributeError, RuntimeError):
                return

    def _poll_download_status(self) -> None:
        """Periodic non-blocking timer callback to poll download status."""
        from smart_autosorter.core.downloader import DownloadManager, DownloadState

        dm = DownloadManager.get_instance()

        is_dl = bool(dm.state["is_downloading"])
        prog = float(dm.state["progress"])
        status_text = str(dm.state["status_text"] or "")
        err = dm.state["error"]
        succ = bool(dm.state["success"])
        status = dm.state.get("status")
        is_cancelled = (
            status == DownloadState.CANCELLED
            or "cancelled" in status_text.lower()
            or (
                getattr(dm, "cancel_event", None) is not None
                and dm.cancel_event.is_set()
            )
        )

        err_str = str(err) if err is not None else None
        poll_snapshot = (
            is_dl,
            round(prog, 4),
            status_text,
            err_str,
            succ,
            status,
            is_cancelled,
            self._last_block_reason,
        )
        if poll_snapshot == self._last_poll_snapshot:
            return
        self._last_poll_snapshot = poll_snapshot
        lifecycle_snapshot = self._extract_lifecycle_snapshot(poll_snapshot)
        lifecycle_changed = lifecycle_snapshot != self._last_lifecycle_snapshot
        self._last_lifecycle_snapshot = lifecycle_snapshot

        pb = self.query_one("#progress-bar", ProgressBar)
        pb.progress = min(100.0, max(0.0, prog * 100.0))

        if not (self.is_busy and not is_dl):
            lbl_prog = self.query_one("#lbl-progress-status", Label)
            if is_cancelled:
                lbl_prog.update("Download cancelled.")
            elif err:
                lbl_prog.update(f"Error: {err}")
            elif succ:
                lbl_prog.update("Download complete!")
            elif is_dl:
                lbl_prog.update(status_text or "Downloading...")
            elif self._last_block_reason and status_text in ("", "Idle"):
                lbl_prog.update(self._last_block_reason)
            else:
                lbl_prog.update(status_text or "Idle")

        if self._prev_is_downloading and not is_dl:
            if is_cancelled:
                self.announce("Model download cancelled.", priority="polite")
            elif succ:
                self.announce(
                    "Model download completed successfully.", priority="polite"
                )
            elif err:
                self.announce(
                    f"Model download failed: {err}",
                    priority="assertive",
                    help_url=self.HELP_URL,
                )

        self._prev_is_downloading = is_dl
        self._prev_status_text = status_text

        if lifecycle_changed:
            self._refresh_ui_state(force=True)
            self._refresh_app_status()

    def _check_download_prerequisites(self) -> tuple[bool, str]:
        """Verify AI consent and ONNX runtime (or explicit prefetch override) before downloading."""
        from smart_autosorter.core.downloader import is_onnxruntime_available

        consent_granted = bool(self.query_one("#switch-ai-consent", Switch).value)
        if not consent_granted:
            return (
                False,
                "Download blocked: AI consent is disabled. Enable 'Enable Local AI Consent' "
                "in this dialog first.",
            )
        prefetch_override = bool(
            self.query_one("#chk-prefetch-without-runtime", Checkbox).value
        )
        if not is_onnxruntime_available() and not prefetch_override:
            return (
                False,
                "Download skipped: optional 'onnxruntime' is not installed. Install "
                "'smart-autosorter[ml]' (uv sync --extra ml) or check 'Prefetch ONNX weights "
                "without onnxruntime' to pre-stage weights.",
            )
        if self._commit_staged_ai_consent():
            self._refresh_ui_state(force=True)
            self._refresh_app_status()
        return True, ""

    @on(Button.Pressed, "#btn-start")
    def action_start_download(self) -> None:
        """Start background model weight download using configured mirror and advisory settings."""
        from smart_autosorter.core.downloader import DownloadManager, get_user_model_dir
        from smart_autosorter.ui.notifications import notify

        ready_to_dl, block_reason = self._check_download_prerequisites()
        if not ready_to_dl:
            self._last_block_reason = block_reason
            self.query_one("#lbl-progress-status", Label).update(block_reason)
            notify(block_reason, type="warning", help_url=self.HELP_URL)
            self.announce(block_reason, priority="assertive", help_url=self.HELP_URL)
            return

        self._last_block_reason = ""
        try:
            applied = self._apply_provisioning_settings()
            if applied is None:
                return
            url, p_val = applied
            dm = DownloadManager.get_instance()
            model_dir = get_user_model_dir()
            dm.start_download(url, model_dir, proxy=p_val, settings=self.settings)
            self._refresh_app_status()
            self.announce("Started model download.", priority="polite")
        except Exception as e:
            notify(f"Download error: {e}", type="error", help_url=self.HELP_URL)
            self.announce(
                f"Download error: {e}", priority="assertive", help_url=self.HELP_URL
            )

    @on(Button.Pressed, "#btn-cancel-dl")
    def action_cancel_download(self) -> None:
        """Cancel active model download thread."""
        from smart_autosorter.core.downloader import DownloadManager

        dm = DownloadManager.get_instance()
        dm.cancel_download()
        self._refresh_app_status()
        self.announce("Cancelled model download.", priority="polite")

    @on(Button.Pressed, "#btn-retry")
    def action_retry_download(self) -> None:
        """Retry model weight download operation."""
        from smart_autosorter.core.downloader import DownloadManager, get_user_model_dir
        from smart_autosorter.ui.notifications import notify

        ready_to_dl, block_reason = self._check_download_prerequisites()
        if not ready_to_dl:
            self._last_block_reason = block_reason
            self.query_one("#lbl-progress-status", Label).update(block_reason)
            notify(block_reason, type="warning", help_url=self.HELP_URL)
            self.announce(block_reason, priority="assertive", help_url=self.HELP_URL)
            return

        self._last_block_reason = ""
        try:
            applied = self._apply_provisioning_settings()
            if applied is None:
                return
            url, p_val = applied
            dm = DownloadManager.get_instance()
            if dm.state["is_downloading"]:
                dm.cancel_download()
            model_dir = get_user_model_dir()
            dm.start_download(url, model_dir, proxy=p_val, settings=self.settings)
            self._refresh_app_status()
            self.announce("Retrying model download.", priority="polite")
        except Exception as e:
            notify(f"Download error: {e}", type="error", help_url=self.HELP_URL)
            self.announce(
                f"Download error: {e}", priority="assertive", help_url=self.HELP_URL
            )

    @on(Input.Submitted, "#input-offline-zip")
    @on(Button.Pressed, "#btn-hydrate")
    def action_hydrate_offline_zip(self) -> None:
        """Hydrate verified ONNX weights from an offline bundle or sidecar zip archive."""
        if self.is_busy:
            return
        zip_path = self.query_one("#input-offline-zip", Input).value.strip() or None
        self._active_busy_token = self.set_busy(
            True,
            message="Hydrating offline model archive...",
            disable_selectors=self._BUSY_ACTION_SELECTORS,
            banner_selector="#lbl-progress-status",
            toggle_banner_visibility=False,
            announce_message="Hydrating offline model archive...",
        )
        self._hydrate_offline_zip_worker(zip_path)

    def _update_hydration_progress(
        self, progress: float, stage: str | None = None
    ) -> None:
        """Apply offline zip hydration progress on the Textual main thread."""
        if not self.is_mounted:
            return
        pb = self.query_one("#progress-bar", ProgressBar)
        pb.progress = min(100.0, max(0.0, float(progress) * 100.0))
        lbl_prog = self.query_one("#lbl-progress-status", Label)
        lbl_prog.update(stage or "Hydrating offline model archive...")

    @work(thread=True, exclusive=True)
    def _hydrate_offline_zip_worker(self, zip_path: str | None) -> None:
        """Run offline zip extraction and verification off the UI thread."""
        from smart_autosorter.core.offline_loader import OfflineModelLoader

        def _on_progress(progress: float, stage: str | None = None) -> None:
            self.dispatch_to_ui(self._update_hydration_progress, progress, stage)

        try:
            hydrated = OfflineModelLoader.hydrate_sidecar_models(
                sidecar_zip_path=zip_path,
                progress_callback=_on_progress,
            )
            self.dispatch_to_ui(self._finish_hydrate_offline_zip, hydrated, None)
        except Exception as e:
            self.dispatch_to_ui(self._finish_hydrate_offline_zip, False, e)

    def _finish_hydrate_offline_zip(
        self, hydrated: bool, err: Exception | None
    ) -> None:
        """Finalize offline zip hydration on the Textual main thread."""
        from smart_autosorter.ui.notifications import notify

        token = self._active_busy_token
        self._active_busy_token = None
        self.set_busy(
            False,
            disable_selectors=self._BUSY_ACTION_SELECTORS,
            banner_selector="#lbl-progress-status",
            toggle_banner_visibility=False,
            token=token,
        )
        lbl_prog = self.query_one("#lbl-progress-status", Label)
        if err is not None:
            msg = f"Offline zip hydration failed: {err}"
            lbl_prog.update(msg)
            self._refresh_ui_state(force=True)
            notify(msg, type="error", help_url=self.HELP_URL)
            self.announce(msg, priority="assertive", help_url=self.HELP_URL)
        elif hydrated:
            msg = "Offline model archive hydrated and verified."
            self.query_one("#progress-bar", ProgressBar).progress = 100.0
            lbl_prog.update(msg)
            self._refresh_ui_state(force=True)
            self._refresh_app_status()
            notify(msg, type="info")
            self.announce(msg, priority="polite")
        else:
            msg = "No offline model zip archive found to hydrate."
            lbl_prog.update(msg)
            self._refresh_ui_state(force=True)
            notify(msg, type="warning")
            self.announce(msg, priority="assertive")

    @on(Button.Pressed, "#btn-delete")
    def action_delete_model(self) -> None:
        """Asynchronously delete tracked local ONNX model files."""
        from smart_autosorter.core.downloader import (
            DownloadManager,
            is_readonly_bundle_dir,
        )

        if self.is_busy:
            return

        model_dir = self._resolve_model_dir()
        if is_readonly_bundle_dir(model_dir):
            from smart_autosorter.ui.notifications import notify

            msg = f"Cannot delete read-only bundled model directory: {model_dir}"
            notify(msg, type="warning")
            self.announce(msg, priority="assertive")
            return

        dm = DownloadManager.get_instance()
        token = self.set_busy(
            True,
            message="Deleting model weights...",
            disable_selectors=self._BUSY_ACTION_SELECTORS,
            banner_selector="#lbl-progress-status",
            toggle_banner_visibility=False,
            announce_message="Deleting model weights...",
        )
        self._active_busy_token = token

        def _on_done(success: bool, err: Exception | None) -> None:
            self.dispatch_to_ui(self._finish_delete_model, success, err, token)

        try:
            dm.delete_model_async(model_dir, on_done=_on_done)
        except (OSError, RuntimeError, ValueError) as exc:
            self._finish_delete_model(False, exc, token)

    def _finish_delete_model(
        self,
        success: bool,
        err: Exception | None,
        token: dict[str, Any] | None = None,
    ) -> None:
        """Finalize model deletion on the Textual main thread."""
        if token is not None and token is self._active_busy_token:
            self._active_busy_token = None
        self.set_busy(
            False,
            disable_selectors=self._BUSY_ACTION_SELECTORS,
            banner_selector="#lbl-progress-status",
            toggle_banner_visibility=False,
            token=token,
        )
        self._last_poll_snapshot = self._snapshot_download_state()
        self._last_lifecycle_snapshot = self._extract_lifecycle_snapshot(
            self._last_poll_snapshot
        )
        self._refresh_ui_state(force=True)
        self._refresh_app_status()
        lbl_prog = self.query_one("#lbl-progress-status", Label)
        if success:
            lbl_prog.update("Model deleted.")
            self.announce("Model deleted successfully.", priority="polite")
        else:
            lbl_prog.update(f"Model deletion failed: {err}")
            self.announce(f"Model deletion failed: {err}", priority="assertive")

    def _dismiss_modal(self) -> None:
        """Dismiss ModelManagerModal and report whether runtime configuration changed."""
        self.announce("Closed Model Management dialog.")
        self.dismiss(
            {
                "changed": self._runtime_config_changed,
                "fields": sorted(self._changed_fields),
            }
        )

    @on(Button.Pressed, "#btn-close")
    def action_close(self) -> None:
        """Close model management dialog, prompting confirmation if edits are unsaved."""
        try:
            active_app = self.app
        except (RuntimeError, AttributeError, LookupError):
            active_app = None

        if not self._has_unsaved_changes() or active_app is None:
            self._dismiss_modal()
            return

        def _on_unsaved_decision(decision: str | None) -> None:
            if decision == "discard":
                self._dismiss_modal()
                return
            if decision == "save":
                if self._save_all_settings():
                    self._dismiss_modal()
                return
            if hasattr(self, "announce"):
                self.announce(
                    "Returned to Model Management dialog with edits intact.",
                    priority="polite",
                )

        active_app.push_screen(UnsavedModelManagerModal(), _on_unsaved_decision)

    action_cancel = action_close
