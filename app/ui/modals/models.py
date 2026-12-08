"""Offline model manager dialog."""

import contextlib
import os

from textual import on
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.widgets import Button, Input, Label, ProgressBar, Select

from app.ui.heading import Heading
from app.ui.layout import ModalBox, ResponsiveModalScreen
from app.ui.notifications import TROUBLESHOOTING_URL


def _parse_trusted_hosts_csv(raw_value: str) -> list[str]:
    """Parse a comma- or whitespace-separated trusted mirror hosts string into a clean list."""
    parts: list[str] = []
    for token in raw_value.replace(";", ",").split(","):
        cleaned = token.strip()
        if cleaned and cleaned not in parts:
            parts.append(cleaned)
    return parts


class ModelManagerModal(ResponsiveModalScreen[None]):
    """Modal screen for interactive local ONNX model, mirror, advisory, and offline zip management."""

    HELP_URL = f"{TROUBLESHOOTING_URL}#model-download-failures"

    BINDINGS = [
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
    Button:focus, Input:focus, Select:focus {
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
        &.compact .button-row Button {
            height: 1;
            min-height: 1;
            border: none;
        }
    }
    """

    def __init__(self, settings=None):
        super().__init__()
        self.settings = settings
        self._prev_is_downloading = False
        self._prev_status_text = ""

    def _resolve_model_dir(self) -> str:
        """Resolve primary model directory path."""
        from app.core.downloader import resolve_default_model_dir

        return resolve_default_model_dir()

    def compose(self) -> ComposeResult:
        """Compose modal dialog children."""
        from app.core.downloader import DEFAULT_MODEL_URL
        from app.core.security_advisory import DEFAULT_ADVISORY_ENDPOINT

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
                            value=DEFAULT_MODEL_URL,
                            placeholder="https://models.corp.internal/.../onnx/model.onnx",
                            id="input-model-url",
                        )
                        inp_url.tooltip = "HTTPS model source URL on Hugging Face or an allowlisted mirror"
                        yield inp_url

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
                            id="input-proxy",
                        )
                        inp_proxy.tooltip = (
                            "HTTP/HTTPS proxy URL for model weight transfers"
                        )
                        yield inp_proxy

                        yield Label(
                            "Offline Bundle / Sidecar Zip Path:",
                            classes="input-caption",
                            markup=False,
                        )
                        inp_zip = Input(
                            value="",
                            placeholder="/path/to/offline_bundle.zip or smart-autosorter-models.zip",
                            id="input-offline-zip",
                        )
                        inp_zip.tooltip = "Optional path to offline_bundle.zip or smart-autosorter-models.zip to hydrate"
                        yield inp_zip

            with Horizontal(classes="button-row"):
                btn_start = Button("Start Download", id="btn-start", variant="primary")
                btn_start.tooltip = "Start downloading verified ONNX model weights"
                yield btn_start

                btn_cancel = Button("Cancel", id="btn-cancel-dl", variant="warning")
                btn_cancel.tooltip = "Cancel active model download thread"
                yield btn_cancel

                btn_retry = Button("Retry Download", id="btn-retry", variant="primary")
                btn_retry.tooltip = "Retry or restart model download"
                yield btn_retry

                btn_hydrate = Button(
                    "Hydrate Offline Zip", id="btn-hydrate", variant="default"
                )
                btn_hydrate.tooltip = "Extract and verify ONNX weights from an offline zip into canonical storage"
                yield btn_hydrate

                btn_delete = Button(
                    "Delete Tracked Weights", id="btn-delete", variant="error"
                )
                btn_delete.tooltip = "Unload in-memory models and delete only tracked ONNX weights (preserves untracked files)"
                yield btn_delete

                btn_help = Button("? Help", id="btn-help", variant="default")
                btn_help.tooltip = (
                    "Open offline troubleshooting guide for model download failures"
                )
                yield btn_help

                btn_close = Button("Close", id="btn-close", variant="default")
                btn_close.tooltip = "Close Model Management dialog"
                yield btn_close

    def on_mount(self) -> None:
        """Focus initial input, set polling timer, and announce modal launch."""
        super().on_mount()
        self.query_one("#input-proxy", Input).focus()
        self.announce("Opened Model Management dialog.")
        self._refresh_ui_state()
        self.set_interval(0.2, self._poll_download_status)

    def _apply_proxy(self) -> str:
        """Persist and apply proxy setting (kept for backward compatibility)."""
        p_val = self.query_one("#input-proxy", Input).value.strip()
        if self.settings:
            setattr(self.settings, "PROXY", p_val)
            if hasattr(self.settings, "_save"):
                with contextlib.suppress(Exception):
                    self.settings._save()
        from app.core.downloader import DownloadManager

        dm = DownloadManager.get_instance()
        dm.update_proxy(p_val)
        return p_val

    def _apply_provisioning_settings(self) -> tuple[str, str]:
        """Validate, persist, and apply mirror, advisory, and proxy controls."""
        from app.core.downloader import DEFAULT_MODEL_URL, DownloadManager
        from app.core.security_advisory import (
            DEFAULT_ADVISORY_ENDPOINT,
            SecurityAdvisoryClient,
        )

        model_url = (
            self.query_one("#input-model-url", Input).value.strip() or DEFAULT_MODEL_URL
        )
        trusted_hosts = _parse_trusted_hosts_csv(
            self.query_one("#input-trusted-hosts", Input).value
        )
        advisory_endpoint = (
            self.query_one("#input-advisory-endpoint", Input).value.strip()
            or DEFAULT_ADVISORY_ENDPOINT
        )
        raw_policy = self.query_one("#select-advisory-policy", Select).value
        policy_val = (
            str(raw_policy).strip().lower()
            if isinstance(raw_policy, str) and raw_policy.strip()
            else "strict"
        )
        if policy_val not in ("strict", "permissive"):
            policy_val = "strict"
        proxy_val = self.query_one("#input-proxy", Input).value.strip()

        if self.settings is not None:
            setattr(self.settings, "TRUSTED_MODEL_HOSTS", trusted_hosts)
            setattr(self.settings, "SECURITY_ADVISORY_ENDPOINT", advisory_endpoint)
            setattr(self.settings, "SECURITY_ADVISORY_FALLBACK_POLICY", policy_val)
            setattr(self.settings, "PROXY", proxy_val)
            if hasattr(self.settings, "_save"):
                with contextlib.suppress(Exception):
                    self.settings._save()

        dm = DownloadManager.get_instance()
        if self.settings is not None:
            dm._settings = self.settings
        dm.update_proxy(proxy_val)

        adv_client = SecurityAdvisoryClient.get_instance()
        if self.settings is not None:
            adv_client._settings = self.settings

        return model_url, proxy_val

    def _refresh_ui_state(self) -> None:
        """Update model file info labels, runtime guidance, and control button states."""
        from app.core.downloader import (
            DownloadManager,
            _get_tracked_onnx_filenames,
            _inspect_model_bundle,
            get_ai_runtime_state,
            inspect_generative_runtime_state,
            is_readonly_bundle_dir,
            verify_downloaded_model,
        )

        dm = DownloadManager.get_instance()

        model_dir = self._resolve_model_dir()
        readonly_bundle = is_readonly_bundle_dir(model_dir)
        runtime = get_ai_runtime_state(self.settings, model_dir=model_dir)
        gen_runtime = inspect_generative_runtime_state()
        onnx_available = bool(runtime.get("onnxruntime_available", False))
        onnx_file = os.path.join(model_dir, "model.onnx")
        tmp_file = os.path.join(model_dir, "model.onnx.tmp")

        lbl_status = self.query_one("#lbl-model-status", Label)
        lbl_path = self.query_one("#lbl-model-path", Label)
        lbl_scope_note = self.query_one("#lbl-model-scope-note", Label)
        lbl_size = self.query_one("#lbl-model-size", Label)
        lbl_hash = self.query_one("#lbl-model-hash", Label)
        lbl_ml = self.query_one("#lbl-ml-guidance", Label)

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
            lbl_ml.update("")
            lbl_ml.display = False
        else:
            lbl_ml.update(
                "ML extra absent: install 'smart-autosorter[ml]' (uv sync --extra ml); TF-IDF fallback active."
            )
            lbl_ml.display = True

        lbl_gguf_status = self.query_one("#lbl-gguf-status", Label)
        lbl_gguf_path = self.query_one("#lbl-gguf-path", Label)
        lbl_gguf_runtime = self.query_one("#lbl-gguf-runtime", Label)
        lbl_gguf_guidance = self.query_one("#lbl-gguf-guidance", Label)

        gen_status_code = str(gen_runtime.get("status") or "NOT_CONFIGURED")
        if gen_runtime.get("ready"):
            gguf_size_mb = float(gen_runtime.get("size_bytes", 0) or 0) / (1024 * 1024)
            lbl_gguf_status.update(
                f"GGUF Status: Ready ({gguf_size_mb:.2f} MB verified)"
            )
            lbl_gguf_guidance.update("")
            lbl_gguf_guidance.display = False
        elif gen_status_code == "MISSING_ML_EXTRA":
            lbl_gguf_status.update("GGUF Status: Weights Present (ML Extra Missing)")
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

        from app.core.model_registry import (
            inspect_easyocr_runtime_state,
            inspect_whisper_runtime_state,
        )

        ocr_state = inspect_easyocr_runtime_state(self.settings)
        whisper_state = inspect_whisper_runtime_state(self.settings)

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
            lbl_ocr_status.update("EasyOCR Status: Offline (ML Extra / Weights Absent)")
            lbl_ocr_guidance.update(str(ocr_state.get("detail") or ""))
            lbl_ocr_guidance.display = True

        lbl_whisper_status = self.query_one("#lbl-whisper-status", Label)
        lbl_whisper_guidance = self.query_one("#lbl-whisper-guidance", Label)
        if whisper_state.get("ready"):
            lbl_whisper_status.update("Whisper Audio Status: Ready (whisper + ffmpeg)")
            lbl_whisper_guidance.update("")
            lbl_whisper_guidance.display = False
        else:
            lbl_whisper_status.update(
                f"Whisper Audio Status: Unavailable ({whisper_state.get('status')})"
            )
            lbl_whisper_guidance.update(str(whisper_state.get("detail") or ""))
            lbl_whisper_guidance.display = True

        model_exists = os.path.exists(onnx_file) and os.path.getsize(onnx_file) > 0
        tmp_exists = os.path.exists(tmp_file)
        tracked_names = _get_tracked_onnx_filenames()
        has_tracked_or_tmp = False
        if os.path.isdir(model_dir):
            with contextlib.suppress(OSError):
                for entry in os.listdir(model_dir):
                    if entry in tracked_names or entry.endswith(".tmp"):
                        has_tracked_or_tmp = True
                        break

        if model_exists:
            total_bytes = float(runtime.get("size_bytes", 0) or 0)
            size_mb = total_bytes / (1024 * 1024)
            lbl_size.update(f"Size on Disk: {size_mb:.2f} MB")
            if verify_downloaded_model(model_dir):
                status_suffix = "" if onnx_available else " ([AI: Fallback])"
                lbl_status.update(f"Status: Downloaded & Present{status_suffix}")
                lbl_hash.update(
                    "Verification: Valid (7 of 7 Valid, Cryptographically Verified)"
                )
            else:
                bundle_state, bundle_detail = _inspect_model_bundle(model_dir)
                if bundle_state == "incomplete":
                    lbl_status.update("Status: Incomplete Bundle")
                    lbl_hash.update(
                        f"Verification: Incomplete Warning ({bundle_detail})"
                    )
                else:
                    lbl_status.update("Status: Downloaded (Unverified)")
                    lbl_hash.update("Verification: Corrupted or Unverified")
        elif tmp_exists:
            size_mb = os.path.getsize(tmp_file) / (1024 * 1024)
            lbl_size.update(f"Size on Disk: {size_mb:.2f} MB (Incomplete)")
            lbl_status.update("Status: Downloading / Incomplete")
            lbl_hash.update("Verification: Pending Finalization")
        else:
            lbl_size.update("Size on Disk: 0 MB")
            lbl_status.update("Status: Missing (Not Downloaded)")
            lbl_hash.update("Verification: N/A")

        is_dl = dm.state["is_downloading"]
        self.query_one("#btn-start", Button).disabled = is_dl
        self.query_one("#btn-cancel-dl", Button).disabled = not is_dl
        self.query_one("#btn-retry", Button).disabled = is_dl
        self.query_one("#btn-hydrate", Button).disabled = is_dl
        self.query_one("#btn-delete", Button).disabled = readonly_bundle or not (
            has_tracked_or_tmp or tmp_exists or is_dl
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
        from app.core.downloader import DownloadManager, DownloadState

        dm = DownloadManager.get_instance()

        is_dl = dm.state["is_downloading"]
        prog = float(dm.state["progress"])
        status_text = str(dm.state["status_text"] or "")
        err = dm.state["error"]
        succ = dm.state["success"]
        status = dm.state.get("status")

        pb = self.query_one("#progress-bar", ProgressBar)
        pb.progress = min(100.0, max(0.0, prog * 100.0))

        is_cancelled = (
            status == DownloadState.CANCELLED
            or "cancelled" in status_text.lower()
            or (
                getattr(dm, "cancel_event", None) is not None
                and dm.cancel_event.is_set()
            )
        )

        lbl_prog = self.query_one("#lbl-progress-status", Label)
        if is_cancelled:
            lbl_prog.update("Download cancelled.")
        elif err:
            lbl_prog.update(f"Error: {err}")
        elif succ:
            lbl_prog.update("Download complete!")
        else:
            lbl_prog.update(
                status_text if status_text else ("Downloading..." if is_dl else "Idle")
            )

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

        self._refresh_ui_state()
        self._refresh_app_status()

    @on(Button.Pressed, "#btn-start")
    def action_start_download(self) -> None:
        """Start background model weight download using configured mirror and advisory settings."""
        from app.core.downloader import DownloadManager, get_user_model_dir

        try:
            url, p_val = self._apply_provisioning_settings()
            dm = DownloadManager.get_instance()
            model_dir = get_user_model_dir()
            dm.start_download(url, model_dir, proxy=p_val, settings=self.settings)
            self._refresh_app_status()
            self.announce("Started model download.", priority="polite")
        except Exception as e:
            from app.ui.notifications import notify

            notify(f"Download error: {e}", type="error", help_url=self.HELP_URL)
            self.announce(
                f"Download error: {e}", priority="assertive", help_url=self.HELP_URL
            )

    @on(Button.Pressed, "#btn-cancel-dl")
    def action_cancel_download(self) -> None:
        """Cancel active model download thread."""
        from app.core.downloader import DownloadManager

        dm = DownloadManager.get_instance()
        dm.cancel_download()
        self._refresh_app_status()
        self.announce("Cancelled model download.", priority="polite")

    @on(Button.Pressed, "#btn-retry")
    def action_retry_download(self) -> None:
        """Retry model weight download operation."""
        from app.core.downloader import DownloadManager, get_user_model_dir

        try:
            url, p_val = self._apply_provisioning_settings()
            dm = DownloadManager.get_instance()
            if dm.state["is_downloading"]:
                dm.cancel_download()
            model_dir = get_user_model_dir()
            dm.start_download(url, model_dir, proxy=p_val, settings=self.settings)
            self._refresh_app_status()
            self.announce("Retrying model download.", priority="polite")
        except Exception as e:
            from app.ui.notifications import notify

            notify(f"Download error: {e}", type="error", help_url=self.HELP_URL)
            self.announce(
                f"Download error: {e}", priority="assertive", help_url=self.HELP_URL
            )

    @on(Button.Pressed, "#btn-hydrate")
    def action_hydrate_offline_zip(self) -> None:
        """Hydrate verified ONNX weights from an offline bundle or sidecar zip archive."""
        from app.core.offline_loader import OfflineModelLoader
        from app.ui.notifications import notify

        zip_path = self.query_one("#input-offline-zip", Input).value.strip() or None
        try:
            hydrated = OfflineModelLoader.hydrate_sidecar_models(
                sidecar_zip_path=zip_path
            )
            if hydrated:
                self._refresh_ui_state()
                self._refresh_app_status()
                msg = "Offline model archive hydrated and verified."
                notify(msg, type="info")
                self.announce(msg, priority="polite")
            else:
                msg = "No offline model zip archive found to hydrate."
                notify(msg, type="warning")
                self.announce(msg, priority="assertive")
        except Exception as e:
            msg = f"Offline zip hydration failed: {e}"
            notify(msg, type="error", help_url=self.HELP_URL)
            self.announce(msg, priority="assertive", help_url=self.HELP_URL)

    @on(Button.Pressed, "#btn-delete")
    def action_delete_model(self) -> None:
        """Asynchronously delete tracked local ONNX model files."""
        from app.core.downloader import DownloadManager, is_readonly_bundle_dir

        model_dir = self._resolve_model_dir()
        if is_readonly_bundle_dir(model_dir):
            from app.ui.notifications import notify

            msg = f"Cannot delete read-only bundled model directory: {model_dir}"
            notify(msg, type="warning")
            self.announce(msg, priority="assertive")
            return

        dm = DownloadManager.get_instance()

        def _on_done(success: bool, err: Exception | None):
            self._refresh_app_status()
            if success:
                self.announce("Model deleted successfully.", priority="polite")
            else:
                self.announce(f"Model deletion failed: {err}", priority="assertive")

        dm.delete_model_async(model_dir, on_done=_on_done)
        self.announce("Deleting model weights...", priority="polite")

    @on(Button.Pressed, "#btn-close")
    def action_close(self) -> None:
        """Close model management dialog."""
        self.announce("Closed Model Management dialog.")
        self.dismiss(None)

    action_cancel = action_close
